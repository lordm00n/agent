"""用可观察的 SDK 客户端验证缓存淘汰、运行期借用和后台工具的生命周期。"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from opensandbox import Sandbox

from server.agent.runner import RunManager
from server.agent.tasks import BackgroundTaskManager
from server.db import agents
from server.llm.openai_client import Finish
from server.sandbox.manager import SandboxHandle, SandboxManager
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import load_settings
from server.tools.dispatcher import Tool


def _manager(tmp_path, capacity=1):
    async def factory(sid, path, provider_id, metadata):
        workspace = SandboxWorkspace(LocalWorkspaceBackend(tmp_path / sid))
        client = AsyncMock()
        client.is_healthy.return_value = True
        return SandboxHandle(sid, provider_id or f"remote-{sid}", path, workspace, client)

    settings = replace(load_settings(), sandbox_host_root=str(tmp_path), sandbox_handle_cache_size=capacity)
    return SandboxManager(settings, sandbox_factory=factory)


# 超限时按最近使用顺序淘汰;显式释放和停机均只关客户端,不销毁远端。
async def test_lru_release_and_shutdown(tmp_path):
    manager = _manager(tmp_path, capacity=2)
    a, b = await manager.ensure("a"), await manager.ensure("b")
    assert await manager.ensure("a") is a
    c = await manager.ensure("c")
    b.sandbox.close.assert_awaited_once()
    a.sandbox.close.assert_not_called()
    assert len(manager._handles) == 2
    await manager.release("a")
    a.sandbox.close.assert_awaited_once()
    await manager.close()
    c.sandbox.close.assert_awaited_once()
    for handle in (a, b, c):
        handle.sandbox.kill.assert_not_called()


# 空闲超时后释放客户端;仍在借用的工作区不计空闲,归还后重新计时。
async def test_idle_expiry_ignores_active_leases(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr("server.sandbox.manager.monotonic", lambda: now)
    manager = _manager(tmp_path, capacity=4)
    a, b = await manager.ensure("a"), await manager.ensure("b")
    async with a.lease():
        now += 301
        await manager.ensure("c")
        b.sandbox.close.assert_awaited_once()
        a.sandbox.close.assert_not_called()
    await manager.ensure("d")
    a.sandbox.close.assert_not_called()
    now += 301
    await manager.ensure("e")
    a.sandbox.close.assert_awaited_once()


# DB 已换 provider 时不复用健康旧缓存;旧后台任务退出才关旧客户端。
async def test_new_db_provider_wins_while_old_client_in_use(tmp_path):
    manager = _manager(tmp_path)
    old = await manager.ensure("s", provider_sandbox_id="old")
    async with old.lease():
        new = await manager.ensure("s", provider_sandbox_id="new")
        assert new.provider_sandbox_id == "new"
        old.sandbox.is_healthy.assert_not_called()
        old.sandbox.close.assert_not_called()
    old.sandbox.close.assert_awaited_once()
    old.sandbox.kill.assert_not_called()
    assert await manager.ensure("s", provider_sandbox_id="new") is new


@pytest.mark.parametrize("cancel", [False, True])
# 重连后探活失败或被取消时关掉临时客户端,取消不触发重建。
async def test_reconnect_disposes_unusable_client(tmp_path, monkeypatch, cancel):
    settings = replace(load_settings(), open_sandbox_domain="sandbox.example", sandbox_host_root=str(tmp_path))
    old = AsyncMock(id="old")
    old.is_healthy.side_effect = asyncio.CancelledError if cancel else OSError("unavailable")
    monkeypatch.setattr(Sandbox, "connect", AsyncMock(return_value=old))
    create = AsyncMock(return_value=AsyncMock(id="new"))
    monkeypatch.setattr(Sandbox, "create", create)
    manager = SandboxManager(settings)
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await manager.ensure("s", provider_sandbox_id="old")
        create.assert_not_called()
    else:
        assert (await manager.ensure("s", provider_sandbox_id="old")).provider_sandbox_id == "new"
    old.close.assert_awaited_once()
    old.kill.assert_not_called()


# 探活等待期间并发淘汰不能关掉正在探活的客户端或返回已关闭句柄。
async def test_eviction_during_health_check(tmp_path):
    manager = _manager(tmp_path)
    handle = await manager.ensure("a")
    entered, resume = asyncio.Event(), asyncio.Event()

    async def check():
        entered.set()
        return await resume.wait()

    handle.sandbox.is_healthy.side_effect = check
    check_task = asyncio.create_task(manager.ensure("a"))
    await asyncio.wait_for(entered.wait(), 1)
    await manager.ensure("b")
    resume.set()
    assert await check_task is handle
    handle.sandbox.close.assert_not_called()
    assert len(manager._handles) == 1


# 前台 run 归还工作区后,已移交的后台工具继续独占其引用,停机淘汰也不能提前关客户端。
async def test_run_and_background_tool_lease(session_factory, tmp_path):
    resume, started, finish_tool = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class LLM:
        async def stream(self, messages, tools):
            started.set()
            await resume.wait()
            yield Finish(reason="stop")

    async with session_factory() as s:
        agent = await agents.create_agent(s, "bot")
    manager = _manager(tmp_path)
    tm = BackgroundTaskManager(session_factory)
    rm = RunManager(session_factory, LLM(), sandbox_manager=manager, task_manager=tm)
    tm.bind_wakeup(AsyncMock(return_value=None))  # 本例只关注工具移交,不再发起下一轮
    sid, rid = await rm.start_run("u", agent.id, None, "hi")
    await asyncio.wait_for(started.wait(), 2)
    handle = manager._handles[sid]
    registry = rm._runs[rid].registry
    registry.register(Tool("slow", "slow", {}, lambda _: finish_tool.wait(), backgroundable=True, background_timeout=0))
    try:
        await manager.ensure("other")
        handle.sandbox.close.assert_not_called()
        assert "backgrounded" in await registry.execute("slow", {}, tool_call_id="call")
        resume.set()
        await rm._runs[rid].task
        await rm.shutdown()
        handle.sandbox.close.assert_not_called()
    finally:
        resume.set()
        finish_tool.set()
        await tm.wait_all_idle()
    handle.sandbox.close.assert_awaited_once()
    handle.sandbox.kill.assert_not_called()


# 准备工作区后、登记 run 前客户端断开,取消路径应归还引用且不残留活跃 run。
async def test_cancel_before_registration_releases_lease(session_factory, tmp_path, monkeypatch):
    async with session_factory() as s:
        agent = await agents.create_agent(s, "bot")
    manager = _manager(tmp_path)
    rm = RunManager(session_factory, object(), sandbox_manager=manager)
    entered = asyncio.Event()

    async def hold(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(rm._hooks, "emit", hold)
    start = asyncio.create_task(rm.start_run("u", agent.id, None, "hi"))
    await asyncio.wait_for(entered.wait(), 2)
    [handle] = manager._handles.values()
    try:
        await manager.ensure("other")
        handle.sandbox.close.assert_not_called()
    finally:
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
    handle.sandbox.close.assert_awaited_once()
    assert not rm._runs
