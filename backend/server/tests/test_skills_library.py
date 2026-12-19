"""skills/library:中央库导入、草稿、发布与绑定校验。

对象存储用本地实现,DB 用 conftest 的内存库;每用例注释说明意图。
"""

import asyncio
import io
import zipfile

import pytest
from sqlalchemy.exc import OperationalError

from server.db import skills as store
from server.skills import library
from server.storage.base import StorageError
from server.storage.local import LocalObjectStorage


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path, content in files.items():
            zf.writestr(path, content)
    return buf.getvalue()


def _skill_zip(name="demo", desc="Demo.", body="do it", extra=None) -> bytes:
    files = {f"{name}/SKILL.md": f"---\nname: {name}\ndescription: {desc}\n---\n{body}"}
    files.update(extra or {})
    return _zip(files)


# 多 skill ZIP 导入:每个 SKILL.md 目录生成一个 skill + v1,artifact key 以 agent/skills/ 开头
async def test_import_multi_skill_zip(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    data = _zip({
        "a/SKILL.md": "---\nname: alpha\ndescription: A.\n---\nbody a",
        "b/SKILL.md": "---\nname: beta\ndescription: B.\n---\nbody b",
        "b/refs.txt": "ref",
    })
    async with session_factory() as s:
        results = await library.import_zip(s, storage, data, user_id="u1")
    assert {skill.name for skill, _v, _c in results} == {"alpha", "beta"}
    assert all(v.version_no == 1 and v.artifact_key.startswith("agent/skills/") for _s, v, _c in results)
    assert all(created for _s, _v, created in results)


# 跨秒在另一实例重传同内容:压缩包时间戳不能导致多生成一个版本。
async def test_import_same_content_idempotent(session_factory, tmp_path, monkeypatch):
    storage = LocalObjectStorage(tmp_path / "obj")
    data = _skill_zip()
    async with session_factory() as s:
        first = await library.import_zip(s, storage, data)
        monkeypatch.setattr("time.time", lambda: 1_000_000_000)
        second = await library.import_zip(s, storage, data)
        versions = await store.list_versions(s, first[0][0].id)
    assert second[0][2] is False and second[0][1].id == first[0][1].id
    assert len(versions) == 1


# 同名首次导入与后续版本并发:同内容只建一次,不同内容版本号连续,旧读视图也能拿到最新号。
async def test_concurrent_imports(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")

    async def upload(body):
        async with session_factory() as s:
            await store.list_skills(s)  # 模拟鉴权已建立 MySQL REPEATABLE READ 快照
            [(skill, version, created)] = await library.import_zip(s, storage, _skill_zip(body=body))
            return skill.id, version.version_no, created

    results = await asyncio.gather(*(upload(body) for body in ("a", "a", "b", "c")))
    assert len({sid for sid, _, _ in results}) == 1
    assert sorted(no for _, no, created in results if created) == [1, 2, 3]
    assert results[0][:2] == results[1][:2]


# 同一 ZIP 第二个对象上传失败:整批回滚,第一个 Skill 也不能显示为已发布。
async def test_import_storage_failure_rolls_back_batch(session_factory, tmp_path, monkeypatch):
    storage = LocalObjectStorage(tmp_path / "obj")
    put = storage.put
    data = _zip({f"{n}/SKILL.md": f"---\nname: {n}\ndescription: test\n---\n" for n in ("a", "b")})

    async def fail_second(key, content):
        if await storage.list("agent/skills/"):
            raise StorageError("upload failed")
        await put(key, content)

    monkeypatch.setattr(storage, "put", fail_second)
    async with session_factory() as s:
        with pytest.raises(StorageError):
            await library.import_zip(s, storage, data)
        assert await store.list_skills(s) == []


# 坏包整批拒绝:一个 skill 缺 description 时全批失败,好 skill 也不落库,并指出文件
async def test_import_bad_skill_rejects_whole_batch(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    data = _zip({
        "good/SKILL.md": "---\nname: good\ndescription: G.\n---\nbody",
        "bad/SKILL.md": "---\nname: bad\n---\nbody",
    })
    async with session_factory() as s:
        with pytest.raises(ValueError, match="bad/SKILL.md"):
            await library.import_zip(s, storage, data)
        assert await store.list_skills(s) == []


# ZIP 路径逃逸(../)被拒:不写任何对象
async def test_import_unsafe_path_rejected(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    data = _zip({"../evil/SKILL.md": "---\nname: evil\ndescription: E.\n---\nbody"})
    async with session_factory() as s:
        with pytest.raises(ValueError):
            await library.import_zip(s, storage, data)


# 草稿隔离:编辑草稿不改变已发布版本文件;revision 不符返回冲突
async def test_draft_edit_isolated_and_revision_conflict(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, v1, _)] = await library.import_zip(s, storage, _skill_zip(body="v1 body"))
        draft = await library.create_draft(s, storage, skill.id)
        with pytest.raises(library.RevisionConflict):
            await library.save_draft_file(s, storage, skill.id, "SKILL.md", b"x", revision=99)
        await library.save_draft_file(s, storage, skill.id, "SKILL.md", "---\nname: demo\ndescription: Demo.\n---\nv2 body".encode(), revision=draft.revision)
        published_files = await library.get_version_files(storage, v1)
    assert published_files["SKILL.md"].decode().endswith("v1 body")


# ZIP 中的路径别名归一到相同对象时整批拒绝,不能发布无法物化为草稿的版本。
async def test_import_rejects_storage_key_aliases(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        data = _skill_zip(extra={"demo/a/b.txt": "one", "demo/a/./b.txt": "two"})
        with pytest.raises(ValueError, match="重复"):
            await library.import_zip(s, storage, data)
        assert await store.list_skills(s) == []
        assert not await storage.list("agent/skills")


# 不同 Skill 首次建草稿可能在间隙锁上死锁;只对已回滚的 1213 整体重试一次。
async def test_create_draft_retries_mysql_deadlock_once(session_factory, tmp_path, monkeypatch):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, _, _)] = await library.import_zip(s, storage, _skill_zip())
        flush = s.flush
        attempts = 0

        async def deadlock_once():
            nonlocal attempts
            attempts += 1
            await flush()
            if attempts == 1:
                raise OperationalError("INSERT", {}, Exception(1213, "deadlock"))

        monkeypatch.setattr(s, "flush", deadlock_once)
        draft = await library.create_draft(s, storage, skill.id)
        assert attempts == 2 and (await store.get_draft(s, skill.id)).id == draft.id


# 两个实例同时物化同一个 Skill:两个调用都成功且返回同一份草稿。
async def test_concurrent_create_draft(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, _, _)] = await library.import_zip(s, storage, _skill_zip())

    async def create():
        async with session_factory() as s:
            await store.get_draft(s, skill.id)
            return await library.create_draft(s, storage, skill.id)

    first, second = await asyncio.gather(create(), create())
    assert first.id == second.id and first.revision == second.revision == 1


# 同一 revision 同时保存和删除:只能一方成功,失败方不能污染胜出的文件或在途读者的旧快照。
async def test_concurrent_save_and_delete(session_factory, tmp_path, monkeypatch):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, _, _)] = await library.import_zip(s, storage, _skill_zip(extra={"demo/old.txt": "old"}))
        before = await library.create_draft(s, storage, skill.id)
    barrier = asyncio.Barrier(2)
    read = library._draft_files

    async def read_together(*args):
        files = await read(*args)
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return files

    async with session_factory() as a, session_factory() as b:
        monkeypatch.setattr(library, "_draft_files", read_together)
        saved, deleted = await asyncio.gather(
            library.save_draft_file(a, storage, skill.id, "new.txt", b"new", 1),
            library.delete_draft_file(b, storage, skill.id, "old.txt", 1),
            return_exceptions=True,
        )
    assert sum(isinstance(r, library.RevisionConflict) for r in (saved, deleted)) == 1
    async with session_factory() as s:
        current = await store.get_draft(s, skill.id)
        assert current.revision == 2 and current.storage_prefix != before.storage_prefix
        old = await read(storage, before)
        assert old["old.txt"] == b"old" and "new.txt" not in old
        expected = {"SKILL.md": old["SKILL.md"]} if isinstance(saved, Exception) else old | {"new.txt": b"new"}
        assert await read(storage, current) == expected


@pytest.mark.parametrize("deleting", [True, False])
# 对象已写但提交失败:删除与保存都保留上一个 revision 的完整内容,同一会话可继续读取。
async def test_failed_draft_commit_preserves_files(session_factory, tmp_path, monkeypatch, deleting):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, _, _)] = await library.import_zip(s, storage, _skill_zip())
        sid = skill.id
        draft = await library.create_draft(s, storage, sid)
        original = await library.get_draft_files(storage, sid, draft)

        async def fail_commit():
            await s.flush()
            raise RuntimeError("commit failed")

        monkeypatch.setattr(s, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="commit failed"):
            if deleting:
                await library.delete_draft_file(s, storage, sid, "SKILL.md", 1)
            else:
                await library.save_draft_file(s, storage, sid, "SKILL.md", b"new", 1)
        current = await store.get_draft(s, sid)
        assert current.revision == 1
        assert await library.get_draft_files(storage, sid, current) == original


# 并发发布只有一次成功,旧的草稿快照对发布前已开始的读请求仍然可读。
async def test_concurrent_publish(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, _, _)] = await library.import_zip(s, storage, _skill_zip())
        await library.create_draft(s, storage, skill.id)
        draft = await library.save_draft_file(s, storage, skill.id, "new.txt", b"x", 1)

    async def publish():
        async with session_factory() as s:
            await store.get_draft(s, skill.id)
            return await library.publish(s, storage, skill.id)

    results = await asyncio.gather(publish(), publish(), return_exceptions=True)
    assert sum(isinstance(r, library.PublishConflict) for r in results) == 1
    assert [r.version_no for r in results if not isinstance(r, Exception)] == [2]
    assert (await library.get_draft_files(storage, skill.id, draft))["new.txt"] == b"x"


# 发布生成下一版本且旧版本不可变;已绑定 Agent 不自动升级到新版本
async def test_publish_creates_immutable_next_version(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, v1, _)] = await library.import_zip(s, storage, _skill_zip(body="v1 body"))
        from server.db import agents as agent_store
        agent = await agent_store.create_agent(s, name="bot")
        await store.replace_agent_skills(s, agent.id, [{"skill_id": skill.id, "version_id": v1.id}])
        await s.commit()
        draft = await library.create_draft(s, storage, skill.id)
        await library.save_draft_file(s, storage, skill.id, "SKILL.md", "---\nname: demo\ndescription: Demo2.\n---\nv2 body".encode(), revision=draft.revision)
        v2 = await library.publish(s, storage, skill.id)
        assert v2.version_no == 2
        assert (await library.get_version_files(storage, v1))["SKILL.md"].decode().endswith("v1 body")
        bindings = await store.list_agent_skills(s, agent.id)
        assert bindings[0][2].id == v1.id  # 仍锁定 v1
        assert await store.get_draft(s, skill.id) is None


# 发布无变更被拒;草稿 base 已非最新(期间导入了新版本)也被拒
async def test_publish_rejects_no_change_and_stale_base(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, _v1, _)] = await library.import_zip(s, storage, _skill_zip(body="v1"))
        await library.create_draft(s, storage, skill.id)
        with pytest.raises(library.PublishConflict):
            await library.publish(s, storage, skill.id)
        await library.save_draft_file(s, storage, skill.id, "other.txt", b"x", 1)
        await store.latest_version(s, skill.id)
        async with session_factory() as other:
            await library.import_zip(other, storage, _skill_zip(body="changed elsewhere"))
        with pytest.raises(library.PublishConflict):
            await library.publish(s, storage, skill.id)
        assert (await store.get_draft(s, skill.id)).revision == 2


# 发布改名遇到同名 Skill:返回可恢复的冲突而非数据库异常,保留原草稿与版本。
async def test_publish_rename_conflict_keeps_draft(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        [(skill, _, _)] = await library.import_zip(s, storage, _skill_zip())
        await library.import_zip(s, storage, _skill_zip(name="taken"))
        draft = await library.create_draft(s, storage, skill.id)
        text = b"---\nname: taken\ndescription: other\n---\n"
        await library.save_draft_file(s, storage, skill.id, "SKILL.md", text, 1)
        with pytest.raises(library.PublishConflict, match="taken"):
            await library.publish(s, storage, skill.id)
        assert (await store.get_draft(s, skill.id)).id == draft.id
        assert (await store.latest_version(s, skill.id)).version_no == 1


# 绑定校验:version 不属于该 skill 或 skill 不存在时拒绝,不落绑定行
async def test_binding_validation_rejects_mismatched_version(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    async with session_factory() as s:
        results = await library.import_zip(s, storage, _zip({
            "a/SKILL.md": "---\nname: alpha\ndescription: A.\n---\na",
            "b/SKILL.md": "---\nname: beta\ndescription: B.\n---\nb",
        }))
        (a, av, _), (b, _bv, _) = results[0], results[1]
        # id 先存普通字符串:rollback 后 ORM 属性会被过期,再读 av.id 会触发懒加载
        beta_id, alpha_version_id = b.id, av.id
        with pytest.raises(ValueError):
            await store.replace_agent_skills(s, "agent-1", [{"skill_id": beta_id, "version_id": alpha_version_id}])
        await s.rollback()
        with pytest.raises(ValueError):
            await store.replace_agent_skills(s, "agent-1", [{"skill_id": "nope", "version_id": alpha_version_id}])
