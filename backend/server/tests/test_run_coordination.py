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
from server.agent.events import CancelledEvent, DoneEvent, ErrorEvent, TextDeltaEvent, ToolStartEvent
from server.api.app import create_app
from server.api.deps import get_current_user
from server.api.routes.sessions import _sse_stream
from server.db import agents, messages, sessions, tasks
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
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


# 快流不能逐 token 往返 DB/Redis;首个非空片和慢流尾片无需后继片,重放与异常前内容逐字一致。
async def test_burst_deltas_flush_before_stall_and_error(nodes, monkeypatch):
    a, b, agent_id, _ = nodes
    first, tail, fail = asyncio.Event(), asyncio.Event(), asyncio.Event()
    burst = "一二三\n" * 64

    async def stream(*args):
        yield TextDelta("首段")
        await first.wait()
        for ch in burst:
            yield TextDelta(ch)
        await tail.wait()
        yield TextDelta("尾")
        await fail.wait()
        yield TextDelta("仍可见")
        raise RuntimeError("model disconnected")

    monkeypatch.setattr(a.state.llm, "stream", stream)
    _, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    remote = b.state.run_manager
    events = remote.subscribe(rid)
    async with asyncio.timeout(3):
        assert await anext(events) == (1, TextDeltaEvent("首段"))
        first.set()
        text = ""
        while len(text) < len(burst):
            seq, ev = await anext(events)
            text += ev.content
        assert text == burst and seq < 32
        tail.set()
        assert await anext(events) == (seq + 1, TextDeltaEvent("尾"))
        fail.set()
        rest = [entry async for entry in events]
    assert rest[0] == (seq + 2, TextDeltaEvent("仍可见"))
    assert isinstance(rest[1][1], ErrorEvent)
    replay = await _collect(remote.subscribe(rid, after_seq=1))
    assert [s for s, _ in replay] == list(range(2, seq + 4))
    assert "".join(ev.content for _, ev in replay[:-1]) == burst + "尾仍可见"


# 读模型可领先,执行工具不能领先;首帧之后失去属主时不再发后续文本或启动工具,且回收模型读协程。
async def test_buffered_model_stops_before_tools_on_revocation(nodes, session_factory, monkeypatch):
    a, _, agent_id, _ = nodes
    rm = a.state.run_manager
    closed = asyncio.Event()
    called = AsyncMock(return_value={"ok": True})

    async def stream(*args):
        try:
            yield TextDelta("first")
            await a.state.llm.gate.wait()
            yield TextDelta("second")
            yield ToolCallDelta(0, "tool", "write", "{}")
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(a.state.llm, "stream", stream)
    _, rid = await rm.start_run("u", agent_id, None, "q")
    state = rm._runs[rid]
    monkeypatch.setattr(state.registry, "execute_with_attachments", called)
    sub = rm.subscribe(rid)
    assert await asyncio.wait_for(anext(sub), 2) == (1, TextDeltaEvent("first"))
    async with session_factory() as s:
        await sessions.interrupt_runs_by_ids(s, [rid])
    a.state.llm.gate.set()
    await asyncio.wait_for(state.task, 2)
    assert closed.is_set()
    called.assert_not_called()
    assert not any(isinstance(ev, (TextDeltaEvent, ToolStartEvent)) for _, ev in await _collect(sub))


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


@pytest.mark.parametrize("delete", [False, True])
# 回收后旧属主恢复时不能再发增量、写消息或伪造 done;部分流的合成终局有稳定游标
async def test_reaped_owner_stops_publishing(nodes, session_factory, delete):
    a, b, agent_id, _ = nodes
    sid, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    state = a.state.run_manager._runs[rid]
    stream = b.state.run_manager.subscribe(rid)
    assert await asyncio.wait_for(anext(stream), 2) == (1, TextDeltaEvent("a"))
    async with session_factory() as s:
        await sessions.interrupt_runs_by_ids(s, [rid])
    assert await _collect(stream) == [(2, ErrorEvent("instance lost"))]
    if delete:
        await b.state.run_manager.delete_session("u", sid)
    a.state.llm.gate.set()
    await asyncio.wait_for(state.task, 2)
    async with session_factory() as s:
        assert len(await messages.list_session_messages(s, sid)) == (0 if delete else 1)
    assert await a.state.redis.xlen(f"run:events:{rid}") == 1
    if not delete:
        assert await _collect(b.state.run_manager.subscribe(rid, 2)) == []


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
    assert error["type"] == "stream_error" and "seq" not in error and "重试" in error["message"]
    async with session_factory() as s:
        assert (await sessions.get_run(s, rid)).status == "running"
    a.state.llm.gate.set()
    await asyncio.wait_for(state.task, 2)
    terminal, = _parse_sse((await client.get(f"runs/{rid}/events?after_seq=2")).text)
    assert terminal == {"type": "done", "seq": 3, "status": "completed"}


@pytest.mark.parametrize("delete", [False, True])
# A 准备后验租刚通过就失锁,B 已续聊或删除;A 写事务仍须重新校验,不产生双 running 或孤儿
async def test_lease_lost_after_prepare_check(nodes, session_factory, monkeypatch, delete):
    a, b, agent_id, _ = nodes
    owner, other = a.state.run_manager, b.state.run_manager
    sid = await _idle_session(session_factory, agent_id)
    check = owner._check_lease
    replaced = False

    async def lose_after_check(lease):
        nonlocal replaced
        await check(lease)
        if not replaced:
            replaced = True
            await b.state.redis.delete(f"lock:session:{sid}")
            if delete:
                await other.delete_session("u", sid)
            else:
                await other.start_run("u", agent_id, sid, "winner")

    monkeypatch.setattr(owner, "_check_lease", lose_after_check)
    with pytest.raises((runner.RunConflict, runner.RunNotFound, runner.RunSetupFailed)):
        await owner.start_run("u", agent_id, sid, "stale")
    async with session_factory() as s:
        running = [r.prompt for r in await sessions.list_runs(s, sid) if r.status == "running"]
        assert running == ([] if delete else ["winner"])


# Redis 属主校验不能先锁 run 再等会话,否则和终局/删除的锁顺序相反
async def test_message_owner_check_locks_session_first(nodes, session_factory):
    from sqlalchemy import event
    from sqlalchemy.dialects import mysql
    from sqlalchemy.orm import Session

    a, _, agent_id, _ = nodes
    manager = a.state.run_manager
    _, rid = await manager.start_run("u", agent_id, None, "q")
    state = manager._runs[rid]
    sub = manager.subscribe(rid)
    await asyncio.wait_for(anext(sub), 2)
    await sub.aclose()
    queries = {}

    def record(execution):
        if execution.session.get_bind() is session_factory.kw["bind"].sync_engine:
            sql = " ".join(str(execution.statement.compile(dialect=mysql.dialect())).split())
            queries.setdefault(execution.session, []).append(sql)

    event.listen(Session, "do_orm_execute", record)
    try:
        a.state.llm.gate.set()
        await asyncio.wait_for(state.task, 3)
    finally:
        event.remove(Session, "do_orm_execute", record)
    writes = next(sql for sql in queries.values() if any("SELECT messages.seq " in q for q in sql))
    assert "FROM sessions" in writes[0] and "FOR UPDATE" in writes[0]
    assert any("FROM runs" in q and "owner_instance_id" in q for q in writes)


@pytest.mark.parametrize("reaped", [True, False])
# 最后一个 token 后被回收或换属主:写消息时必须同时复核状态和属主,也不能发布假终局
async def test_message_fenced_after_last_delta(nodes, session_factory, monkeypatch, reaped):
    a, b, agent_id, _ = nodes

    async def stream(*args):
        yield TextDelta("partial")
        await a.state.llm.gate.wait()
        yield Finish("stop")

    monkeypatch.setattr(a.state.llm, "stream", stream)
    sid, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    state = a.state.run_manager._runs[rid]
    sub = b.state.run_manager.subscribe(rid)
    await asyncio.wait_for(anext(sub), 2)
    await sub.aclose()
    async with session_factory() as s:
        if reaped:
            await sessions.interrupt_runs_by_ids(s, [rid])
        else:
            run = await sessions.get_run(s, rid)
            run.owner_instance_id = "b"
            await s.commit()
    a.state.llm.gate.set()
    await asyncio.wait_for(state.task, 2)
    async with session_factory() as s:
        assert [m.role for m in await messages.list_session_messages(s, sid)] == ["user"]
        assert (await sessions.get_run(s, rid)).status == ("interrupted" if reaped else "running")
    assert await a.state.redis.xlen(f"run:events:{rid}") == 1


# 首帧事务中收到取消时应等写入释放行锁,不能打断游标清理或让取消终局越过首帧
async def test_cancel_during_first_event_transaction(nodes, monkeypatch):
    a, b, agent_id, _ = nodes
    owner = a.state.run_manager
    entered, release = asyncio.Event(), asyncio.Event()
    check = owner._require_owner

    async def pause(s, state):
        await check(s, state)
        entered.set()
        await release.wait()

    monkeypatch.setattr(owner, "_require_owner", pause)
    _, rid = await owner.start_run("u", agent_id, None, "q")
    await asyncio.wait_for(entered.wait(), 2)
    cancel = asyncio.create_task(owner.cancel("u", rid))
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.wait_for(cancel, 2) == "cancelled"
    assert await _collect(b.state.run_manager.subscribe(rid)) == [(1, TextDeltaEvent("a")), (2, CancelledEvent())]


# 终局 CAS 暂时不可用:取消先超时提示重试,恢复后同一收尾任务应能成功,不永久锁死会话
async def test_cancel_retries_failed_terminal_commit(nodes, session_factory, monkeypatch):
    a, _, agent_id, client = nodes
    sid, rid = await a.state.run_manager.start_run("u", agent_id, None, "q")
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_CANCEL_TIMEOUT", 0.2)
        patch.setattr(sessions, "finish_run", AsyncMock(side_effect=RuntimeError("DB unavailable")))
        assert (await client.post(f"runs/{rid}/cancel")).status_code == 503
        assert rid in a.state.run_manager._runs
    response = await asyncio.wait_for(client.post(f"runs/{rid}/cancel"), 2)
    assert response.json()["status"] == "cancelled"
    async with session_factory() as s:
        assert not await sessions.has_running_run(s, sid)


# 草稿断连先停本机协程,重取锁瞬断可补偿删除;若会话已有新一轮则不能误删
async def test_discard_draft_retries_without_deleting_followup(nodes, session_factory, monkeypatch):
    a, b, agent_id, _ = nodes
    owner = a.state.run_manager
    sid, rid = await owner.start_run("u", agent_id, None, "q")
    state = owner._runs[rid]
    original = a.state.redis.set

    async def fail_lock(*args, **kwargs):
        assert state.task.done()
        monkeypatch.setattr(a.state.redis, "set", original)
        raise RedisUnavailable("temporary")

    monkeypatch.setattr(a.state.redis, "set", fail_lock)
    await asyncio.wait_for(owner.discard_start("u", sid, rid, draft=True), 3)
    async with session_factory() as s:
        assert await sessions.get_owned_session(s, "u", sid) is None
    sid, rid = await owner.start_run("u", agent_id, None, "q")
    await owner.cancel("u", rid)
    _, next_id = await b.state.run_manager.start_run("u", agent_id, sid, "next")
    await owner.discard_start("u", sid, rid, draft=True)
    async with session_factory() as s:
        assert (await sessions.get_run(s, next_id)).status == "running"


# commit 后、注册前停机:shutdown 必须等在途启动补偿,不再注册执行协程
async def test_shutdown_during_registration(nodes, session_factory, monkeypatch):
    a, _, agent_id, _ = nodes
    owner = a.state.run_manager
    created, release = asyncio.Event(), asyncio.Event()
    create = sessions.create_session_and_run

    async def pause(*args, **kwargs):
        pair = await create(*args, **kwargs)
        created.set()
        await release.wait()
        return pair

    monkeypatch.setattr(sessions, "create_session_and_run", pause)
    start = asyncio.create_task(owner.start_run("u", agent_id, None, "q"))
    await asyncio.wait_for(created.wait(), 2)
    stop = asyncio.create_task(owner.shutdown())
    await asyncio.sleep(0.05)
    waiting = not stop.done()
    release.set()
    result, _ = await asyncio.wait_for(asyncio.gather(start, stop, return_exceptions=True), 3)
    assert waiting and isinstance(result, runner.RunSetupFailed)
    assert not owner._runs
    async with session_factory() as s:
        assert not await sessions.list_sessions(s, "u")
