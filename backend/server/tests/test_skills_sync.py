"""skills/sync + runner 接线:run 前注入、解绑清理、失败不建正式记录。"""

import io
import zipfile

import pytest

from server.agent.runner import RunManager, RunSetupFailed
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import sessions as session_store
from server.db import skills as skill_store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta
from server.sandbox.manager import local_sandbox_manager
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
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
