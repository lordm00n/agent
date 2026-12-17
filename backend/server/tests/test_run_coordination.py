"""两个真实 app、独立 Redis 客户端和协程注册表,共享临时 SQLite 与同一个 Redis 后端。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from redis.asyncio.lock import Lock
from redis.exceptions import ConnectionError as RedisUnavailable

from server.agent import runner
from server.agent.events import CancelledEvent, DoneEvent, ErrorEvent, TextDeltaEvent
from server.api.app import create_app
from server.api.deps import get_current_user
from server.api.routes.sessions import _sse_stream
from server.db import agents, sessions, tasks
from server.tests.test_api_sessions import GatedLLM, _parse_sse, _run_asgi_post, _settings
from server.tests.test_runner import GatedSandboxManager


@pytest.fixture
async def nodes(session_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    server = FakeServer()
    async with session_factory() as s:
        agent = await agents.create_agent(s, name="bot")

    def app(name):
        node = create_app(
            llm=GatedLLM(), session_factory=session_factory, settings=_settings(tmp_path),
            instance_id=name, redis_client=FakeAsyncRedis(server=server, decode_responses=name == "b"),
            sandbox_manager=GatedSandboxManager(str(tmp_path / "sandbox")),
        )
        node.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u")
        return node

    a, b = app("a"), app("b")
    async with a.router.lifespan_context(a), b.router.lifespan_context(b):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=b), base_url="http://test/api/v1/") as client:
            yield a, b, agent.id, client
    await a.state.redis.aclose()
    await b.state.redis.aclose()


async def _collect(stream):
    async with asyncio.timeout(3):
        return [item async for item in stream]


# A 发布的事件在 B 上先重放再阻塞读取;断开只取消订阅,终局后游标不重不漏,过期才从 DB 补终局
async def test_remote_replay_live_disconnect_and_expiry(nodes):
    a, b, agent_id, _ = nodes
    _, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    remote = b.state.run_manager
    stream = _sse_stream(SimpleNamespace(app=b), rid, 0)
    assert '"content": "a"' in await asyncio.wait_for(anext(stream), 2)
    pending = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.05)
    assert not pending.done()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert 0 < await b.state.redis.ttl(f"run:events:{rid}")
    replay = asyncio.create_task(_collect(remote.subscribe(rid, after_seq=1)))
    await asyncio.sleep(0.05)
    assert not replay.done()
    a.state.llm.gate.set()
    assert await replay == [(2, TextDeltaEvent("b")), (3, DoneEvent())]
    assert await _collect(remote.subscribe(rid, 2)) == [(3, DoneEvent())]
    assert await _collect(remote.subscribe(rid, 3)) == []
    assert await b.state.redis.delete(f"run:events:{rid}") == 1
    assert await _collect(remote.subscribe(rid, 8)) == [(9, DoneEvent())]


# 未发首帧的 running 不得合成错误;属主失联且无终局帧时,阻塞订阅通过 reaper 写入的终局退出
async def test_reaper_without_stream(nodes, session_factory):
    _, b, agent_id, _ = nodes
    async with session_factory() as s:
        _, run = await sessions.create_session_and_run(s, "u", agent_id, "t", "q", [], owner_instance_id="gone")
    sub = asyncio.create_task(_collect(b.state.run_manager.subscribe(run.id)))
    await asyncio.sleep(0.05)
    assert not sub.done()
    assert await b.state.liveness.reap_once() == (1, 0)
    assert await sub == [(1, ErrorEvent("instance lost"))]


# 用户越权读流、取消、删除均被拒绝;本人从 B 取消须等 A 的协程退出并完成落库
async def test_remote_cancel_waits_for_owner(nodes, session_factory, monkeypatch):
    a, b, agent_id, client = nodes
    sid, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    state = a.state.run_manager._runs[rid]
    stream = a.state.run_manager.subscribe(rid)
    await asyncio.wait_for(anext(stream), 2)
    await stream.aclose()
    b.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="other")
    assert (await client.get(f"runs/{rid}/events")).status_code == 404
    assert (await client.post(f"runs/{rid}/cancel")).status_code == 404
    assert (await client.delete(f"sessions/{sid}")).status_code == 404
    assert state.cancel_task is None
    b.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u")
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_sync(*args):
        entered.set()
        await release.wait()

    monkeypatch.setattr(runner, "sync_agents_md_up", slow_sync)
    stop = asyncio.create_task(client.post(f"runs/{rid}/cancel"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not stop.done()
        async with session_factory() as s:
            assert (await sessions.get_run(s, rid)).status == "running"
    finally:
        release.set()
    assert (await asyncio.wait_for(stop, 2)).json()["status"] == "cancelled"
    await asyncio.wait_for(state.task, 2)
    assert await _collect(b.state.run_manager.subscribe(rid, 1)) == [(2, CancelledEvent())]
    assert (await client.post(f"runs/{rid}/cancel")).json()["status"] == "cancelled"


# 取消指令丢失时返回可重试 503,不伪造终局或删会话;重试删除明确抑制属主的空闲唤醒
async def test_lost_command_retry_delete_suppresses_wakeup(nodes, session_factory, monkeypatch):
    a, b, agent_id, client = nodes
    sid, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    state = a.state.run_manager._runs[rid]
    idle = AsyncMock()
    monkeypatch.setattr(a.state.task_manager, "on_session_idle", idle)
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_CANCEL_TIMEOUT", 0.2, raising=False)
        patch.setattr(b.state.redis, "publish", AsyncMock(return_value=1))
        stop = await client.post(f"runs/{rid}/cancel")
        delete = await client.delete(f"sessions/{sid}")
        for response in (stop, delete):
            assert response.status_code == 503 and "重试" in response.json()["detail"]
    async with session_factory() as s:
        assert (await sessions.get_run(s, rid)).status == "running"
    assert (await client.delete(f"sessions/{sid}")).status_code == 204
    await asyncio.wait_for(state.task, 2)
    assert state.suppress_idle_wakeup
    idle.assert_not_called()
    async with session_factory() as s:
        assert await sessions.list_runs(s, sid) == []


# reaper 已抢先写入 interrupted 时,属主收尾不能把完成或取消作为最终事件发布
async def test_terminal_cas_loser_publishes_actual_status(nodes, session_factory):
    a, b, agent_id, _ = nodes
    _, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    state = a.state.run_manager._runs[rid]
    async with session_factory() as s:
        await sessions.interrupt_runs_by_ids(s, [rid])
    a.state.llm.gate.set()
    await asyncio.wait_for(state.task, 2)
    assert (await _collect(b.state.run_manager.subscribe(rid)))[-1] == (3, ErrorEvent("instance lost"))


async def _idle_session(factory, agent_id):
    async with factory() as s:
        session, run = await sessions.create_session_and_run(s, "u", agent_id, "t", "q", [])
        await sessions.finish_run(s, run.id, "completed")
        task = await tasks.create_task(
            s, session_id=session.id, user_id="u", agent_id=agent_id, origin_run_id=run.id,
            tool_call_id="c1", tool_name="bash", args={},
        )
        await tasks.finish_task(s, task.id, status="completed")
        return session.id


@pytest.mark.parametrize("action", ["start", "wakeup", "delete"])
# 准备超过原租期时仍续租;另一实例的续聊、唤醒、删除都必须等前者注册完成后再判断
async def test_session_lease_renews_during_prepare(nodes, session_factory, monkeypatch, action):
    a, b, agent_id, _ = nodes
    sid = await _idle_session(session_factory, agent_id)
    monkeypatch.setattr(runner, "_SESSION_LEASE_SECONDS", 0.3, raising=False)
    owner, remote = a.state.run_manager, b.state.run_manager
    sandbox = owner._sandbox_manager
    sandbox.arm()
    first = asyncio.create_task(owner.start_run("u", agent_id, sid, "first"))
    await asyncio.wait_for(sandbox.first_entered.wait(), 2)
    second = asyncio.create_task({
        "start": lambda: remote.start_run("u", agent_id, sid, "second"),
        "wakeup": lambda: remote.start_wakeup_run(sid),
        "delete": lambda: remote.delete_session("u", sid),
    }[action]())
    await asyncio.sleep(0.55)
    if second.done() or remote._sandbox_manager.calls:
        first.cancel()
        second.cancel()
        await asyncio.gather(first, second, return_exceptions=True)
        pytest.fail("另一实例在准备阶段绕过了互斥锁")
    sandbox.release_first.set()
    _, rid = await asyncio.wait_for(first, 2)
    if action == "start":
        with pytest.raises(runner.RunConflict):
            await asyncio.wait_for(second, 2)
    else:
        assert await asyncio.wait_for(second, 2) is None
    async with session_factory() as s:
        run = await sessions.get_run(s, rid)
        assert run is None if action == "delete" else run.status == "running"


# 准备中取消或异常必须释放锁;租约被替换时旧持有者既不可写 run 也不可误删新锁
async def test_session_lease_cleanup_and_token_loss(nodes, session_factory):
    a, b, agent_id, _ = nodes
    sid = await _idle_session(session_factory, agent_id)
    owner = a.state.run_manager
    sandbox = owner._sandbox_manager
    key = f"lock:session:{sid}"
    for cause in ("cancel", "fail", "lost"):
        sandbox.arm(fail_first=cause == "fail")
        start = asyncio.create_task(owner.start_wakeup_run(sid))
        await asyncio.wait_for(sandbox.first_entered.wait(), 2)
        if cause == "cancel":
            start.cancel()
        if cause == "lost":
            await b.state.redis.set(key, "new", ex=20)
        sandbox.release_first.set()
        with pytest.raises(asyncio.CancelledError if cause == "cancel" else runner.RunSetupFailed):
            await asyncio.wait_for(start, 2)
        assert await b.state.redis.get(key) == ("new" if cause == "lost" else None)
    async with session_factory() as s:
        assert not await sessions.has_running_run(s, sid)


# 断连恰在注册成功后、解锁返回前,仍需清理未交付的新会话和执行协程
async def test_disconnect_during_lease_release(nodes, session_factory, monkeypatch):
    a, _, agent_id, _ = nodes
    disconnect = asyncio.Event()
    release = Lock.release

    async def disconnect_on_unlock(lock):
        await release(lock)
        disconnect.set()
        await asyncio.sleep(0.05)

    monkeypatch.setattr(Lock, "release", disconnect_on_unlock)
    async with asyncio.timeout(3):
        assert await _run_asgi_post(a, f"/api/v1/agents/{agent_id}/runs", {"content": "q"}, disconnect) == 499
    async with session_factory() as s:
        assert not await sessions.list_sessions(s, "u")
    assert not a.state.run_manager._runs


# Redis 故障时不允许绕过互斥或假报停止;流断开提示重试,已确认终局仍可读到真实状态
async def test_redis_outage_is_recoverable(nodes, session_factory, monkeypatch):
    a, b, agent_id, client = nodes
    sid, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    state = a.state.run_manager._runs[rid]
    for method in ("set", "publish", "xread"):
        monkeypatch.setattr(b.state.redis, method, AsyncMock(side_effect=RedisUnavailable("unavailable")))
    async with asyncio.timeout(3):
        for response in (
            await client.post(f"agents/{agent_id}/runs", json={"content": "q2", "session_id": sid}),
            await client.post(f"runs/{rid}/cancel"),
            await client.delete(f"sessions/{sid}"),
        ):
            assert response.status_code == 503 and "重试" in response.json()["detail"]
        error, = _parse_sse((await client.get(f"runs/{rid}/events")).text)
    assert "重试" in error["message"]
    async with session_factory() as s:
        assert (await sessions.get_run(s, rid)).status == "running"
    a.state.llm.gate.set()
    await asyncio.wait_for(state.task, 2)
    terminal, = _parse_sse((await client.get(f"runs/{rid}/events?after_seq=2")).text)
    assert terminal == {"type": "done", "seq": 3, "status": "completed"}
