"""agent/agents_md.py 测试:发布/注入/回写/冲突 + runner 接线(run 边界双向同步)。"""

import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.agent.agents_md import fetch_agents_md, publish_agents_md, sync_down, sync_up
from server.agent.runner import RunManager
from server.db import agents as agent_store
from server.db import sessions as session_store
from server.db import users as user_store
from server.auth.password import hash_password
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.sandbox.workspace import LocalWorkspaceBackend, OpenSandboxBackend, SandboxWorkspace
from server.storage.base import StorageError
from server.storage.local import LocalObjectStorage


class _CountingStorage(LocalObjectStorage):
    """记录 put/get 次数,验证无变化不重复上传下载。"""

    def __init__(self, root):
        super().__init__(root)
        self.puts = 0
        self.gets = 0
        self.fail_put = False

    async def put(self, key, data):
        self.puts += 1
        if self.fail_put:
            raise StorageError("boom")
        return await super().put(key, data)

    async def get(self, key):
        self.gets += 1
        return await super().get(key)


def _ws(tmp_path, name="ws"):
    return SandboxWorkspace(LocalWorkspaceBackend(tmp_path / name), root="/workspace")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


async def _agent(session_factory, content=None, storage=None):
    """建 agent;给了 content 就发布 AGENTS.md 并把 hash 指针写进 DB。"""
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
    if content is not None:
        h = await publish_agents_md(storage, agent.id, content)
        async with session_factory() as s:
            await agent_store.update_agent(s, agent.id, agents_md_hash=h)
        agent.agents_md_hash = h
    return agent


async def _db_hash(session_factory, agent_id):
    async with session_factory() as s:
        return (await agent_store.get_agent(s, agent_id)).agents_md_hash


# 发布与读回:hash 为正文 sha256,对象哈希寻址落盘,fetch 校验后返回原文
async def test_publish_and_fetch_roundtrip(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory)
    h = await publish_agents_md(storage, agent.id, "# Rules\nbe nice")
    assert h == _sha("# Rules\nbe nice")
    assert await fetch_agents_md(storage, agent.id, h) == "# Rules\nbe nice"
    keys = await storage.list("agent/agents")
    assert keys == [f"agent/agents/{agent.id}/{h}/AGENTS.md"]


# 发布校验:超过 32k 字符拒绝,不落对象
async def test_publish_rejects_oversize(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory)
    with pytest.raises(ValueError):
        await publish_agents_md(storage, agent.id, "x" * 32001)
    assert storage.puts == 0


# 注入:沙箱无文件时下载远端版,写入根目录与 marker,返回正文与 base_hash
async def test_sync_down_injects_remote(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# v1", storage)
    ws = _ws(tmp_path)
    text, base, remote = await sync_down(ws, storage, session_factory, agent.id)
    assert (text, base, remote) == ("# v1", agent.agents_md_hash, agent.agents_md_hash)
    assert await ws.read_text("AGENTS.md") == "# v1"
    assert await ws.exists(".agents/.managed-agents-md.json")


# 注入:本地已与远端一致时跳过下载,直接读沙箱副本
async def test_sync_down_skips_download_when_local_matches(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# v1", storage)
    ws = _ws(tmp_path)
    await sync_down(ws, storage, session_factory, agent.id)
    storage.gets = 0
    text, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    assert (text, base) == ("# v1", agent.agents_md_hash)
    assert storage.gets == 0


# 回写前只用一次远端命令探测 marker 和正文;探测失败或响应不完整绝不能误判为删除。
async def test_remote_agents_snapshot_probes_once_and_fails_closed(session_factory):
    backend = OpenSandboxBackend(SimpleNamespace())
    ws = SandboxWorkspace(backend, root="/my project")
    backend.run = AsyncMock(return_value=(0, "0\n0"))
    assert await sync_up(ws, None, session_factory, "a", "", "") == ""
    backend.run.assert_awaited_once()
    command = backend.run.await_args.args[0]
    assert "'/my project/AGENTS.md'" in command and "'/my project/.agents/.managed-agents-md.json'" in command
    for result in ((1, ""), (0, "1")):
        backend.run.return_value = result
        with pytest.raises(OSError):
            await sync_up(ws, None, session_factory, "a", "", "")


# 注入:远端为空且本地有未受管项目文件时,本地作 prompt 但不自动上传
async def test_sync_down_uses_unmanaged_local_without_upload(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory)
    ws = _ws(tmp_path)
    await ws.write_text("AGENTS.md", "# project")
    text, base, remote = await sync_down(ws, storage, session_factory, agent.id)
    assert text == "# project"
    assert remote == ""
    assert base == _sha("# project")
    assert storage.puts == 0
    assert await _db_hash(session_factory, agent.id) == ""


# 注入:远端非空且本地有未受管同名文件时,不覆盖本地,prompt 仍用远端正文
async def test_sync_down_does_not_overwrite_unmanaged_local(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# remote", storage)
    ws = _ws(tmp_path)
    await ws.write_text("AGENTS.md", "# project")
    text, _, _ = await sync_down(ws, storage, session_factory, agent.id)
    assert text == "# remote"
    assert await ws.read_text("AGENTS.md") == "# project"


# 回写:run 中改了 AGENTS.md,结束时上传新对象并 CAS 切 DB 指针,marker 对齐
async def test_sync_up_uploads_edit(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# v1", storage)
    ws = _ws(tmp_path)
    _, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    await ws.write_text("AGENTS.md", "# v2")
    final = await sync_up(ws, storage, session_factory, agent.id, base, agent.agents_md_hash)
    assert final == _sha("# v2")
    assert await _db_hash(session_factory, agent.id) == _sha("# v2")
    assert await fetch_agents_md(storage, agent.id, final) == "# v2"
    assert await fetch_agents_md(storage, agent.id, base) == "# v1"


# 回写:内容没变时零上传,返回原指针
async def test_sync_up_no_change_no_put(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# v1", storage)
    ws = _ws(tmp_path)
    _, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    storage.puts = 0
    final = await sync_up(ws, storage, session_factory, agent.id, base, agent.agents_md_hash)
    assert final == agent.agents_md_hash
    assert storage.puts == 0


# 回写:agent 删掉文件,结束时 DB 指针置空、marker 删除
async def test_sync_up_agent_deletion_clears_pointer(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# v1", storage)
    ws = _ws(tmp_path)
    _, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    await ws.delete_file("AGENTS.md")
    final = await sync_up(ws, storage, session_factory, agent.id, base, agent.agents_md_hash)
    assert final == ""
    assert await _db_hash(session_factory, agent.id) == ""
    assert not await ws.exists(".agents/.managed-agents-md.json")
    assert await fetch_agents_md(storage, agent.id, base) == "# v1"


# 回写:原先没有 AGENTS.md,agent 在沙箱新建后被采纳
async def test_sync_up_adopts_new_file(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory)
    ws = _ws(tmp_path)
    _, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    await ws.write_text("AGENTS.md", "# born in sandbox")
    final = await sync_up(ws, storage, session_factory, agent.id, base, "")
    assert final == _sha("# born in sandbox")
    assert await _db_hash(session_factory, agent.id) == final


# 回写冲突:run 期间详情页先切了新版,agent 的改动不覆盖远端,另存 conflict 并对齐胜出版
async def test_sync_up_conflict_preserves_local_copy(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# v1", storage)
    ws = _ws(tmp_path)
    _, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    winner = await publish_agents_md(storage, agent.id, "# from page")
    async with session_factory() as s:
        await agent_store.update_agent(s, agent.id, agents_md_hash=winner)
    await ws.write_text("AGENTS.md", "# from agent")
    final = await sync_up(ws, storage, session_factory, agent.id, base, agent.agents_md_hash)
    assert final == winner
    assert await _db_hash(session_factory, agent.id) == winner
    assert await ws.read_text("AGENTS.md") == "# from page"
    assert await ws.read_text("AGENTS.md.conflict") == "# from agent"


@pytest.mark.parametrize("deleted", [False, True])
# 另一实例下行新版并替换 marker 后,旧 run 的修改或删除仍只能按自己最初下行的 hash 做 CAS。
async def test_sync_up_uses_run_base_even_if_marker_changes(session_factory, tmp_path, deleted):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "first", storage)
    ws = _ws(tmp_path)
    _, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    winner = await publish_agents_md(storage, agent.id, "winner")
    async with session_factory() as s:
        await agent_store.update_agent(s, agent.id, agents_md_hash=winner)
    await sync_down(ws, storage, session_factory, agent.id)
    if deleted:
        await ws.delete_file("AGENTS.md")
    else:
        await ws.write_text("AGENTS.md", "stale")
    assert await sync_up(ws, storage, session_factory, agent.id, base, winner) == winner
    assert await _db_hash(session_factory, agent.id) == winner
    assert await ws.read_text("AGENTS.md") == "winner"


# 回写失败不丢改动:PUT 失败时指针不动,下个 run 的 sync_down 补交成功
async def test_failed_sync_up_is_retried_on_next_sync_down(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "# v1", storage)
    ws = _ws(tmp_path)
    _, base, _ = await sync_down(ws, storage, session_factory, agent.id)
    await ws.write_text("AGENTS.md", "# v2")
    storage.fail_put = True
    final = await sync_up(ws, storage, session_factory, agent.id, base, agent.agents_md_hash)
    assert final == agent.agents_md_hash
    assert await _db_hash(session_factory, agent.id) == agent.agents_md_hash
    storage.fail_put = False
    text, base2, remote = await sync_down(ws, storage, session_factory, agent.id)
    assert (text, base2, remote) == ("# v2", _sha("# v2"), _sha("# v2"))
    assert await _db_hash(session_factory, agent.id) == _sha("# v2")


# 脏副本补交时远端已更新:只能以本地原始 marker 为 CAS 条件,不能覆盖新版。
async def test_dirty_retry_respects_original_hash(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "first", storage)
    ws = _ws(tmp_path)
    await sync_down(ws, storage, session_factory, agent.id)
    await ws.write_text("AGENTS.md", "dirty")
    winner = await publish_agents_md(storage, agent.id, "winner")
    async with session_factory() as s:
        await agent_store.update_agent(s, agent.id, agents_md_hash=winner)
    assert await sync_down(ws, storage, session_factory, agent.id) == ("winner", winner, winner)
    assert await ws.read_text("AGENTS.md.conflict") == "dirty"
    assert await _db_hash(session_factory, agent.id) == winner


# 另一实例清空指针后,不再把受管旧版注入下一轮,但在途请求仍能按原 hash 读取对象。
async def test_remote_clear_retires_only_managed_copy(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    agent = await _agent(session_factory, "old", storage)
    ws = _ws(tmp_path)
    await sync_down(ws, storage, session_factory, agent.id)
    async with session_factory() as s:
        await agent_store.set_agents_md_hash(s, agent.id, agent.agents_md_hash, "")
    assert await sync_down(ws, storage, session_factory, agent.id) == ("", "", "")
    assert not await ws.exists("AGENTS.md")
    assert await fetch_agents_md(storage, agent.id, agent.agents_md_hash) == "old"


class FakeLLM:
    """按脚本回放的假模型;记录每次收到的 messages。"""

    def __init__(self, turns):
        self._turns = list(turns)
        self.requests = []

    async def stream(self, messages, tools):
        self.requests.append(list(messages))
        for event in self._turns.pop(0):
            yield event


async def _wait_status(session_factory, run_id, status="completed"):
    for _ in range(100):
        async with session_factory() as s:
            run = await session_store.get_run(s, run_id)
        if run is not None and run.status == status:
            return run
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} did not reach {status}")


async def _runner_setup(session_factory, llm, tmp_path, storage, content=None):
    async with session_factory() as s:
        user = await user_store.create_user(s, "runner-user", hash_password("password123"))
    agent = await _agent(session_factory, content, storage)
    manager = RunManager(
        session_factory=session_factory, llm=llm, workspace_root=str(tmp_path),
        model="test-model", storage=storage,
    )
    return user, agent, manager


# runner 集成:run 启动把 AGENTS.md 注入沙箱根目录并拼成首条 system
async def test_runner_injects_agents_md_into_sandbox_and_system(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    user, agent, manager = await _runner_setup(session_factory, llm, tmp_path, storage, "# agent rules")
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="hello")
    [item async for item in manager.subscribe(run_id, 0)]
    await _wait_status(session_factory, run_id)
    assert llm.requests[0][0] == {"role": "system", "content": "# agent rules"}
    host_file = tmp_path / ".sandbox-sessions" / session_id / "AGENTS.md"
    assert host_file.read_text() == "# agent rules"


# runner 集成:agent 先 read 再经 write 工具改 AGENTS.md,run 结束后回写落库
async def test_runner_writes_back_agent_edit(session_factory, tmp_path):
    storage = _CountingStorage(tmp_path / "obj")
    llm = FakeLLM([
        [ToolCallDelta(index=0, id="c0", name="read", args_fragment='{"path": "AGENTS.md"}'), Finish(reason="tool_calls")],
        [ToolCallDelta(index=0, id="c1", name="write", args_fragment='{"path": "AGENTS.md", "content": "# edited"}'), Finish(reason="tool_calls")],
        [TextDelta("done"), Finish(reason="stop")],
    ])
    user, agent, manager = await _runner_setup(session_factory, llm, tmp_path, storage, "# v1")
    _session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="edit it")
    [item async for item in manager.subscribe(run_id, 0)]
    await _wait_status(session_factory, run_id)
    new_hash = await _db_hash(session_factory, agent.id)
    assert new_hash == _sha("# edited")
    assert await fetch_agents_md(storage, agent.id, new_hash) == "# edited"


# 缺失日志:未配置 AGENTS.md 且沙箱无文件时打印说明原因的 INFO;已配置仅首次注入前无文件时不打印
async def test_sync_down_logs_missing_reason_only_when_unconfigured(session_factory, tmp_path, caplog):
    import logging
    storage = _CountingStorage(tmp_path / "obj")

    unconfigured = await _agent(session_factory)
    with caplog.at_level(logging.INFO, logger="server.agent.agents_md"):
        assert await sync_down(_ws(tmp_path, "ws1"), storage, session_factory, unconfigured.id) == ("", "", "")
    assert any("AGENTS.md not found" in r.message and "not configured" in r.message for r in caplog.records)

    caplog.clear()
    configured = await _agent(session_factory, "# configured", storage)
    with caplog.at_level(logging.INFO, logger="server.agent.agents_md"):
        text, _, _ = await sync_down(_ws(tmp_path, "ws2"), storage, session_factory, configured.id)
    assert text == "# configured"
    assert not any("not found" in r.message for r in caplog.records)

