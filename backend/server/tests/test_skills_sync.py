"""skills/sync + runner 接线:run 前注入、解绑清理、失败不建正式记录。"""

import asyncio
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event

from server.agent.run_start import RunSetup
from server.agent.runner import RunManager, RunSetupFailed
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import sandboxes
from server.db import sessions as session_store
from server.db import skills as skill_store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta
from server.sandbox.manager import local_sandbox_manager
from server.sandbox.workspace import (
    LocalWorkspaceBackend,
    OpenSandboxBackend,
    SandboxWorkspace,
)
from server.skills import library
from server.skills.loader import scan_workspace_catalog
from server.skills.sync import sync_skills
from server.storage.local import LocalObjectStorage


class _CountingStorage(LocalObjectStorage):
    """记录 get 次数,验证无变化同步不重复下载。"""

    def __init__(self, root):
        super().__init__(root)
        self.gets = 0

    async def get(self, key):
        self.gets += 1
        return await super().get(key)


def _zip_of(name, body):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{name}/SKILL.md", f"---\nname: {name}\ndescription: {name} desc.\n---\n{body}")
        zf.writestr(f"{name}/refs.txt", "reference")
    return buf.getvalue()


async def _import(session_factory, storage, name="demo", body="do it"):
    async with session_factory() as s:
        [(skill, version, _)] = await library.import_zip(s, storage, _zip_of(name, body))
    return skill, version


def _ws(tmp_path):
    return SandboxWorkspace(LocalWorkspaceBackend(tmp_path / "ws"), root="/workspace")


# 同步注入:绑定版本文件落到 .agents/skills,manifest 写好,扫描能发现 skill 与 resource
async def test_sync_injects_bound_skill(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    skill, version = await _import(session_factory, storage)
    ws = _ws(tmp_path)
    manifest = await sync_skills(ws, storage, [(skill, version)])
    assert manifest["skills"]["demo"]["version_id"] == version.id
    assert await ws.read_text(".agents/skills/.managed-skills.json")
    catalog = await scan_workspace_catalog(ws)
    assert catalog.by_name("demo").body == "do it"
    assert await ws.read_text(".agents/skills/demo/refs.txt") == "reference"


# 解绑后下个 run 受管目录被删;未受管的手工 skill 文件保留
async def test_sync_unbind_removes_managed_keeps_manual(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    skill, version = await _import(session_factory, storage)
    ws = _ws(tmp_path)
    await sync_skills(ws, storage, [(skill, version)])
    await ws.write_text(".agents/skills/manual/SKILL.md", "---\nname: manual\ndescription: M.\n---\nkeep")
    await sync_skills(ws, storage, [])
    assert await ws.exists(".agents/skills/demo/SKILL.md") is False
    assert await ws.exists(".agents/skills/manual/SKILL.md") is True


# manifest 无变化时跳过下载:第二次同步不再调用 storage.get
async def test_sync_no_change_skips_download(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    skill, version = await _import(session_factory, storage)
    storage.gets = 0
    ws = _ws(tmp_path)
    await sync_skills(ws, storage, [(skill, version)])
    first_gets = storage.gets
    await sync_skills(ws, storage, [(skill, version)])
    assert first_gets > 0 and storage.gets == first_gets


# artifact 哈希与清单不符:同步抛错,不写 manifest(半成品不算数)
async def test_sync_hash_mismatch_fails_without_manifest(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    skill, version = await _import(session_factory, storage)
    await storage.put(version.artifact_key, b"tampered")
    ws = _ws(tmp_path)
    with pytest.raises(ValueError, match="hash mismatch"):
        await sync_skills(ws, storage, [(skill, version)])
    assert await ws.exists(".agents/skills/.managed-skills.json") is False


# 冷沙箱:同一 Skill 的文件一次批传、整目录就位后才写清单;任一批失败不能发布半成品。
async def test_remote_skill_stages_one_batch_before_publishing(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    pair = await _import(session_factory, storage)
    files = AsyncMock()
    ws = SandboxWorkspace(OpenSandboxBackend(SimpleNamespace(files=files)))
    ws.exists = AsyncMock(return_value=False)
    await sync_skills(ws, storage, [pair])
    root = "/workspace/.agents/skills"
    writes = files.write_files.await_args_list
    assert len(writes) == 1
    assert [e.path for e in writes[0].args[0]] == [
        f"{root}/.staging-demo/SKILL.md", f"{root}/.staging-demo/refs.txt",
    ]
    [move] = files.move_files.await_args.args[0]
    assert (move.src, move.dest) == (f"{root}/.staging-demo", f"{root}/demo")
    assert files.write_file.await_args.args[0] == f"{root}/.managed-skills.json"
    files.reset_mock()
    files.write_files.side_effect = OSError("upload failed")
    with pytest.raises(OSError, match="upload failed"):
        await sync_skills(ws, storage, [pair])
    files.move_files.assert_not_called()
    files.write_file.assert_not_called()


# 并发安装中单个下载被取消,即使同批其他 Skill 成功也不能写出整批已安装的清单。
async def test_cancelled_skill_does_not_publish_manifest(session_factory, tmp_path, monkeypatch):
    storage = LocalObjectStorage(tmp_path / "obj")
    pairs = [await _import(session_factory, storage, name) for name in ("first", "second")]
    get = storage.get

    async def download(key):
        if key == pairs[1][1].artifact_key:
            raise asyncio.CancelledError
        return await get(key)

    monkeypatch.setattr(storage, "get", download)
    ws = _ws(tmp_path)
    with pytest.raises(asyncio.CancelledError):
        await sync_skills(ws, storage, pairs)
    assert not await ws.exists(".agents/skills/.managed-skills.json")


# 热沙箱:每轮仍读真实 SKILL.md;并发有界且同名按路径而非网络返回顺序取胜。
async def test_catalog_reads_overlap_in_path_order(tmp_path):
    ws = _ws(tmp_path)
    paths = [f".agents/skills/{i:02}/SKILL.md" for i in range(16)]
    ws.list_files = AsyncMock(return_value=list(reversed(paths)))
    active = peak = 0

    async def read(path):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return f"---\nname: dup\ndescription: {path}\n---\n"

    ws.read_text = read
    [skill] = (await scan_workspace_catalog(ws)).skills
    assert skill.description == ws.resolve(paths[0])
    assert 1 < peak <= 8


# 启动快照:编排目标及技能摘要批量加载,按各自绑定顺序,无技能目标不能丢。
async def test_run_setup_batches_target_skills(session_factory, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    pairs = [await _import(session_factory, storage, name) for name in ("z", "a")]
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, "main")
        targets = [await agent_store.create_agent(s, f"child{i}") for i in range(6)]
        await agent_store.replace_orchestrations(s, agent.id, [t.id for t in targets])
        await skill_store.replace_agent_skills(
            s, targets[1].id, [{"skill_id": k.id, "version_id": v.id} for k, v in pairs],
        )
        await s.commit()
        setup = RunSetup("sid", "u", agent.id, "sandbox", None)
        queries = []

        def record(conn, cursor, statement, *args):
            queries.append(statement)

        engine = session_factory.kw["bind"].sync_engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            await setup.load(s, "")
        finally:
            event.remove(engine, "before_cursor_execute", record)
    assert [t["id"] for t in setup.orchestration_targets] == [t.id for t in targets]
    assert [k["name"] for k in setup.orchestration_targets[1]["skills"]] == ["z", "a"]
    assert not setup.orchestration_targets[0]["skills"]
    assert len(queries) <= 3


class _FakeLLM:
    async def stream(self, messages, tools):
        yield TextDelta("hi")
        yield Finish(reason="stop")


# 沙箱 ensure 失败:start_run 抛 RunSetupFailed,不建 session/run、不调模型
async def test_runner_sandbox_failure_creates_no_records(session_factory, tmp_path):
    class FailingManager:
        async def ensure(self, *a, **k):
            raise RuntimeError("opensandbox unreachable")

    async with session_factory() as s:
        user = await user_store.create_user(s, "u", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
    llm = _FakeLLM()
    manager = RunManager(session_factory=session_factory, llm=llm, workspace_root=str(tmp_path), sandbox_manager=FailingManager())
    with pytest.raises(RunSetupFailed):
        await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="hi")
    async with session_factory() as s:
        assert await session_store.list_sessions(s, user.id) == []


# Skills 和 AGENTS.md 同时准备;任何一路失败要收完另一支再归还句柄,不提交孤立的绑定/镜像。
async def test_parallel_preparation_drains_failed_start(session_factory, tmp_path, monkeypatch):
    entered, drained = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            drained.set()

    async def fail(*args):
        await asyncio.wait_for(entered.wait(), 1)
        raise OSError("scan failed")

    monkeypatch.setattr("server.agent.run_start.sync_agents_md_down", hold)
    monkeypatch.setattr("server.agent.run_start.scan_workspace_catalog", fail)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
    sandbox = local_sandbox_manager(None, str(tmp_path))
    manager = RunManager(session_factory, _FakeLLM(), sandbox_manager=sandbox, storage=LocalObjectStorage(tmp_path / "obj"))
    with pytest.raises(RunSetupFailed):
        await manager.start_run("u", agent.id, None, "hello")
    [handle] = sandbox._handles.values()
    assert drained.is_set() and handle.users == 0
    async with session_factory() as s:
        assert not await session_store.list_sessions(s, "u")
        assert await sandboxes.get_binding(s, handle.session_id) is None
        assert await sandboxes.get_skill_state(s, handle.session_id) is None


# 侧表和新会话同事务提交:沙箱绑定唯一键冲突须回滚并保留可重试的启动错误,不能误删其他会话的绑定。
async def test_sandbox_binding_conflict_rolls_back_start(session_factory, tmp_path):
    sandbox = local_sandbox_manager(None, str(tmp_path))
    manager = RunManager(session_factory, _FakeLLM(), sandbox_manager=sandbox)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
        await sandboxes.upsert_binding(s, "other", "v", agent.id, "occupied", "/other")
    ensure = sandbox.ensure

    async def conflict(*args):
        handle = await ensure(*args)
        handle.provider_sandbox_id = "occupied"
        return handle

    sandbox.ensure = conflict
    with pytest.raises(RunSetupFailed, match="重试"):
        await manager.start_run("u", agent.id, None, "hello")
    async with session_factory() as s:
        assert not await session_store.list_sessions(s, "u")
        assert (await sandboxes.get_binding(s, "other")).user_id == "v"
    assert not manager._runs and all(handle.users == 0 for handle in sandbox._handles.values())


# 绑定同步进沙箱后,skill 工具可经 per-run registry 读正文与围栏内 resource
async def test_runner_skill_tool_reads_synced_skill(session_factory, tmp_path):
    import json as _json

    storage = LocalObjectStorage(tmp_path / "obj")
    skill, version = await _import(session_factory, storage)
    async with session_factory() as s:
        user = await user_store.create_user(s, "u2", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
        await skill_store.replace_agent_skills(s, agent.id, [{"skill_id": skill.id, "version_id": version.id}])
        await s.commit()
    manager = RunManager(
        session_factory=session_factory, llm=_FakeLLM(), workspace_root=str(tmp_path),
        sandbox_manager=local_sandbox_manager(None, str(tmp_path / "mounts")), storage=storage,
    )
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="hi")
    [item async for item in manager.subscribe(run_id, 0)]
    registry = manager._runs.get(run_id)  # 已终局不在册:从沙箱目录直接验证物化结果
    handle_ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path / "mounts" / session_id), root="/workspace")
    catalog = await scan_workspace_catalog(handle_ws)
    assert catalog.by_name("demo") is not None
    from server.tools.builtin import build_registry
    reg = build_registry(handle_ws, catalog)
    result = _json.loads(await reg.execute("skill", {"name": "demo", "resource": "refs.txt"}))
    assert result["result"]["content"] == "reference"
    assert result["result"]["skill_root"] == "/workspace/.agents/skills/demo"
