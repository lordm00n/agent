"""skills/library:中央库导入、草稿、发布与绑定校验。

对象存储用本地实现,DB 用 conftest 的内存库;每用例注释说明意图。
"""

import io
import zipfile

import pytest

from server.db import skills as store
from server.skills import library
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


# 同内容再传幂等:不生成新版本,返回已有版本且 created=False
async def test_import_same_content_idempotent(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    data = _skill_zip()
    async with session_factory() as s:
        first = await library.import_zip(s, storage, data)
        second = await library.import_zip(s, storage, data)
        versions = await store.list_versions(s, first[0][0].id)
    assert second[0][2] is False and second[0][1].id == first[0][1].id
    assert len(versions) == 1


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
        await library.import_zip(s, storage, _skill_zip(body="changed elsewhere"))
        with pytest.raises(library.PublishConflict):
            await library.publish(s, storage, skill.id)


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
