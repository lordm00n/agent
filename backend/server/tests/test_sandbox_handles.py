"""用可观察的 SDK 客户端验证缓存淘汰、运行期借用和后台工具的生命周期。"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from fakeredis import FakeAsyncRedis
from opensandbox import Sandbox

from server.agent.runner import RunManager, RunSetupFailed
from server.agent.tasks import BackgroundTaskManager
from server.db import agents, sandboxes, sessions, tasks
from server.llm.openai_client import Finish
from server.sandbox.manager import SandboxHandle, SandboxManager, SandboxUnavailable
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import load_settings
from server.skills.loader import scan_workspace_catalog
from server.tests.test_api_sessions import GatedLLM
from server.tools.dispatcher import Tool


@pytest.fixture(autouse=True)
def _remote(patch_config):
    patch_config({"sandbox": {"local_simulation": False, "domain": "sandbox.example"}})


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


# SDK connect 默认完成 readiness;首次重连不要重复 ping,后续缓存复用仍须验活。
async def test_reconnect_uses_sdk_readiness_once(monkeypatch):
    connected = AsyncMock(id="old")
    connect = AsyncMock(return_value=connected)
    monkeypatch.setattr(Sandbox, "connect", connect)
    manager = SandboxManager(load_settings())
    handle = await manager.ensure("s", provider_sandbox_id="old")
    assert not connect.await_args.kwargs.get("skip_health_check")
    connected.is_healthy.assert_not_called()
    assert await manager.ensure("s", provider_sandbox_id="old") is handle
    connected.is_healthy.assert_awaited_once()
    await manager.close()
    connected.close.assert_awaited_once()


@pytest.mark.parametrize("cancel", [False, True])
# 真 SDK 重连探活失败或取消时释放临时 transport,取消不触发重建。
async def test_reconnect_disposes_unusable_client(tmp_path, monkeypatch, cancel):
    from opensandbox.config import ConnectionConfig

    settings = replace(load_settings(), sandbox_host_root=str(tmp_path))
    factory = Mock()
    factory.create_sandbox_service.return_value.get_sandbox_endpoint = AsyncMock()
    monkeypatch.setattr("opensandbox.sandbox.AdapterFactory", Mock(return_value=factory))
    probe = AsyncMock(side_effect=asyncio.CancelledError if cancel else OSError("unavailable"))
    monkeypatch.setattr(Sandbox, "_check_ready", probe)
    close = AsyncMock()
    monkeypatch.setattr(ConnectionConfig, "close_transport_if_owned", close)
    create = AsyncMock(return_value=AsyncMock(id="new"))
    monkeypatch.setattr(Sandbox, "create", create)
    manager = SandboxManager(settings)
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await manager.ensure("s", provider_sandbox_id="old")
        create.assert_not_called()
    else:
        assert (await manager.ensure("s", provider_sandbox_id="old")).provider_sandbox_id == "new"
    probe.assert_awaited_once()
    close.assert_awaited_once()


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


# Redis 会话锁在注册后即可释放,但工作区必须持续借用直到旧属主发现执行权已被收回。
async def test_revoked_run_releases_evicted_workspace(session_factory, tmp_path):
    async with session_factory() as s:
        agent = await agents.create_agent(s, "bot")
    manager = _manager(tmp_path)
    llm = GatedLLM()
    async with FakeAsyncRedis() as redis:
        rm = RunManager(session_factory, llm, sandbox_manager=manager, redis_client=redis, instance_id="a")
        sid, rid = await rm.start_run("u", agent.id, None, "hi")
        task = rm._runs[rid].task
        handle = manager._handles[sid]
        try:
            async with asyncio.timeout(3):
                stream = rm.subscribe(rid)
                await anext(stream)
                await stream.aclose()
                assert not await redis.exists(f"lock:session:{sid}")
                await manager.ensure("other")
                handle.sandbox.close.assert_not_called()
                async with session_factory() as s:
                    await sessions.interrupt_runs_by_ids(s, [rid])
                llm.gate.set()
                await task
                handle.sandbox.close.assert_awaited_once()
                handle.sandbox.kill.assert_not_called()
        finally:
            llm.gate.set()
            await rm.shutdown()


async def _pending_session(session_factory):
    async with session_factory() as s:
        agent = await agents.create_agent(s, "bot")
        sess, run = await sessions.create_session_and_run(
            s, user_id="u", agent_id=agent.id, title="old", prompt="q", initial_messages=[],
        )
        await sessions.finish_run(s, run.id, "completed")
        task = await tasks.create_task(
            s, session_id=sess.id, user_id="u", agent_id=agent.id, origin_run_id=run.id,
            tool_call_id="c", tool_name="bash", args={},
        )
        await tasks.finish_task(s, task.id, status="completed", result="{}")
    return sess


@pytest.mark.parametrize("wakeup", [False, True])
@pytest.mark.parametrize("source_changed", [False, True])
# 挂载源或目标改变后,续聊和后台唤醒都必须新建挂载,不能重连或复用仍健康的旧客户端。
async def test_mount_migration_forces_new_provider(session_factory, tmp_path, wakeup, source_changed, patch_config):
    patch_config({"sandbox": {"workspace_root": "/workspace/"}})
    sess = await _pending_session(session_factory)
    manager = _manager(tmp_path)
    host = f"/previous/sessions/{sess.id}" if source_changed else manager.host_path_for(sess.id)
    async with session_factory() as s:
        await sandboxes.upsert_binding(
            s, sess.id, "u", sess.agent_id, "old", host, "/workspace" if source_changed else "/previous",
        )
    if wakeup:
        previous = await manager.ensure(sess.id, provider_sandbox_id="old")

    class LLM:
        async def stream(self, messages, tools):
            yield Finish(reason="stop")

    rm = RunManager(session_factory, LLM(), sandbox_manager=manager)
    if wakeup:
        rid = await rm.start_wakeup_run(sess.id)
    else:
        _, rid = await rm.start_run("u", sess.agent_id, sess.id, "continue")
    await rm._runs[rid].task
    async with session_factory() as s:
        binding = await sandboxes.get_binding(s, sess.id)
        assert binding.provider_sandbox_id == f"remote-{sess.id}"
        assert binding.host_path == manager.host_path_for(sess.id)
        assert manager.matches_mount(binding)
    if wakeup:
        previous.sandbox.close.assert_awaited_once()
        previous.sandbox.kill.assert_not_called()


@pytest.mark.parametrize("wakeup", [False, True])
# 工作区扫描与停机重叠时,取消在途启动并归还借用,不调用模型、不消费待投递回执。
async def test_shutdown_aborts_workspace_preparation(session_factory, tmp_path, monkeypatch, wakeup):
    sess = await _pending_session(session_factory)
    manager = _manager(tmp_path)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def scan(workspace):
        entered.set()
        await resume.wait()
        return await scan_workspace_catalog(workspace)

    monkeypatch.setattr("server.agent.run_start.scan_workspace_catalog", scan)
    tm = BackgroundTaskManager(session_factory)
    llm = Mock()
    rm = RunManager(session_factory, llm, sandbox_manager=manager, task_manager=tm)
    start = asyncio.create_task(
        rm.start_wakeup_run(sess.id) if wakeup else rm.start_run("u", sess.agent_id, sess.id, "continue")
    )
    await asyncio.wait_for(entered.wait(), 2)
    handle = manager._handles[sess.id]
    await rm.shutdown(timeout=1)
    await tm.shutdown(timeout=1)
    resume.set()
    if wakeup:
        assert await start is None
    else:
        with pytest.raises(RunSetupFailed):
            await start
    assert not rm._runs
    handle.sandbox.close.assert_awaited_once()
    llm.stream.assert_not_called()
    async with session_factory() as s:
        assert len(await sessions.list_runs(s, sess.id)) == 1
        assert len(await tasks.list_undelivered_terminal_tasks(s, sess.id)) == 1


@pytest.mark.parametrize("stage", ["cached", "reconnect"])
# 缓存探活或重连失败时若管理器已关闭,不得再向服务端请求创建沙箱。
async def test_close_blocks_late_remote_creation(tmp_path, monkeypatch, stage):
    manager = SandboxManager(replace(load_settings(), sandbox_host_root=str(tmp_path)))
    create = AsyncMock(return_value=AsyncMock(id="new"))
    monkeypatch.setattr(Sandbox, "create", create)

    async def stop(*args, **kwargs):
        await manager.close()
        raise OSError("offline")

    if stage == "cached":
        cached = await manager.ensure("s")
        cached.sandbox.is_healthy.side_effect = stop
        create.reset_mock()
    else:
        monkeypatch.setattr(Sandbox, "connect", stop)
    with pytest.raises(SandboxUnavailable, match="关闭"):
        await manager.ensure("s", provider_sandbox_id="old" if stage == "reconnect" else None)
    create.assert_not_called()
