"""两台实例共用临时 SQLite 和同一份内存 Pub/Sub,任务协程各自独立。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from server.agent import tasks
from server.api.app import create_app
from server.api.deps import get_current_user
from server.db import sessions
from server.db import tasks as store
from server.liveness import alive_key
from server.tests.task_redis import TaskRedis


@pytest.fixture
async def pair(session_factory):
    redis = TaskRedis()
    apps = [
        create_app(llm=object(), session_factory=session_factory, instance_id=node, redis_client=redis)
        for node in ("a", "b")
    ]
    for app in apps:
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="u")
    async with session_factory() as s:
        _, run = await sessions.create_session_and_run(
            s, user_id="u", agent_id="agent", session_id="s", title="t", prompt="hi", initial_messages=[],
        )
        await sessions.finish_run(s, run.id, "completed")
    async with apps[0].router.lifespan_context(apps[0]), apps[1].router.lifespan_context(apps[1]):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=apps[1]), base_url="http://test") as client:
            yield apps[0].state.task_manager, apps[1].state.task_manager, redis, client
    assert not redis.channels


async def _adopt(manager, coro, sid="s"):
    job = asyncio.create_task(coro)
    task_id = await manager.adopt(
        coro_task=job, session_id=sid, user_id="u", agent_id="agent", origin_run_id="r",
        tool_call_id="call", tool_name="bash", args={"command": "测试"},
    )
    return task_id, job


# 跨实例取消必须验权、等属主完成清理再返回终局,重复请求不能二次打断清理。
async def test_remote_cancel_waits_for_cleanup_and_is_idempotent(pair, session_factory):
    a, b, _, client = pair
    cleaning, release = asyncio.Event(), asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    task_id, job = await _adopt(a, work())
    with pytest.raises(tasks.TaskNotFound):
        await b.cancel_task("other", task_id)
    assert not job.cancelling()
    url = f"/api/v1/tasks/{task_id}/cancel"
    requests = [asyncio.create_task(client.post(url)) for _ in range(2)]
    try:
        await asyncio.wait_for(cleaning.wait(), 1)
        async with session_factory() as s:
            assert (await store.get_task(s, task_id)).status == "running"
        assert not any(r.done() for r in requests)
    finally:
        release.set()
        results = await asyncio.gather(*requests)
    assert job.cancelled() and job.cancelling() == 1
    assert all(r.json()["status"] == "cancelled" for r in results)
    assert (await client.post(url)).json()["status"] == "cancelled"


# 删会话同时停止本机、远端任务,等全部清理后再删库;取消被工具捕获也不得唤醒或误停其他会话。
async def test_delete_waits_for_all_owners_without_wakeup(pair, session_factory):
    a, b, _, client = pair
    wakeup = AsyncMock(return_value=None)
    a.bind_wakeup(wakeup)
    b.bind_wakeup(wakeup)
    cleaning, release = asyncio.Event(), asyncio.Event()

    async def slow_cleanup():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            return "stopped"

    _, other = await _adopt(a, asyncio.Event().wait(), sid="other")
    _, remote = await _adopt(a, slow_cleanup())
    _, local = await _adopt(b, asyncio.Event().wait())
    deleting = asyncio.create_task(client.delete("/api/v1/sessions/s"))
    try:
        await asyncio.wait_for(cleaning.wait(), 1)
        assert not deleting.done()
        async with session_factory() as s:
            assert await sessions.get_owned_session(s, "u", "s")
        _, late = await _adopt(a, asyncio.Event().wait())
    finally:
        release.set()
        response = await deleting
    assert response.status_code == 204
    assert remote.done() and local.cancelled() and late.cancelled() and not other.done()
    wakeup.assert_not_awaited()
    async with session_factory() as s:
        assert not await store.list_session_tasks(s, "s")
        assert not await sessions.get_owned_session(s, "u", "s")


@pytest.mark.parametrize("owner", ["a", "b", "gone", ""])
# 无句柄时不论属主是本机、远端、失联还是历史空值,都不能伪造终局或继续删除。
async def test_missing_handle_fails_closed(pair, session_factory, owner, monkeypatch):
    _, _, _, client = pair
    monkeypatch.setattr(tasks, "_CANCEL_TIMEOUT", 0.12)
    async with session_factory() as s:
        row = await store.create_task(
            s, session_id="s", user_id="u", agent_id="a", origin_run_id="r", tool_call_id="call",
            tool_name="bash", args={}, owner_instance_id=owner,
        )
    async with asyncio.timeout(2):
        for response in (await client.post(f"/api/v1/tasks/{row.id}/cancel"), await client.delete("/api/v1/sessions/s")):
            assert response.status_code == 503 and "重试" in response.json()["detail"]
    async with session_factory() as s:
        assert await sessions.get_owned_session(s, "u", "s")
        assert (await store.get_task(s, row.id)).status == "running"


# Redis 不可用时取消、删除、建立 SSE 均明确提示重试,恢复后能真的停止任务。
async def test_redis_outage_preserves_session_and_allows_retry(pair, session_factory):
    a, _, redis, client = pair
    task_id, job = await _adopt(a, asyncio.Event().wait())
    redis.offline = True
    async with asyncio.timeout(2):
        for response in (
            await client.post(f"/api/v1/tasks/{task_id}/cancel"),
            await client.delete("/api/v1/sessions/s"),
            await client.get("/api/v1/sessions/s/events"),
        ):
            assert response.status_code == 503 and "重试" in response.json()["detail"]
    assert not job.done()
    async with session_factory() as s:
        assert await sessions.get_owned_session(s, "u", "s")
        assert (await store.get_task(s, task_id)).status == "running"
    redis.offline = False
    assert (await client.delete("/api/v1/sessions/s")).status_code == 204
    assert job.cancelled()


# 不配 Redis 的单机模式同样有界等待;超时不能把正在清理的 watcher 一起取消。
async def test_local_cancel_timeout_preserves_watcher(session_factory, monkeypatch):
    manager = tasks.BackgroundTaskManager(session_factory)
    release = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            await release.wait()

    task_id, job = await _adopt(manager, work())
    monkeypatch.setattr(tasks, "_CANCEL_TIMEOUT", 0.15)
    try:
        with pytest.raises(tasks.TaskUnavailable):
            await asyncio.wait_for(manager.cancel_task("u", task_id), 1)
        assert not job.done()
    finally:
        release.set()
        await manager.wait_all_idle()
    assert (await manager.cancel_task("u", task_id)).status == "cancelled"


# 同一会话两地各收到一次四类事件、按序且隔离其他会话;订阅主动关闭必须释放连接。
async def test_cross_instance_session_events(pair):
    a, b, redis, _ = pair
    a.bind_wakeup(AsyncMock(return_value="wake"))
    gate = asyncio.Event()

    async def collect(manager):
        stream = manager.subscribe_session("s")
        try:
            return [await anext(stream) for _ in range(5)]
        finally:
            await stream.aclose()

    async with asyncio.timeout(2):
        readers = [asyncio.create_task(collect(m)) for m in (a, b)]
        while len(redis.channels.get("session:events:s", ())) != 2:
            await asyncio.sleep(0.001)
        await _adopt(a, asyncio.Event().wait(), sid="other")
        first, _ = await _adopt(a, gate.wait())
        second, _ = await _adopt(a, asyncio.Event().wait())
        await b.cancel_task("u", second)
        gate.set()
        local, remote = await asyncio.gather(*readers)
    assert remote == local
    assert [e["type"] for e in remote] == [
        "task_started", "task_started", "task_cancelled", "task_finished", "wakeup_run_started",
    ]
    assert [e["task"]["id"] for e in remote[:-1]] == [first, second, second, first]
    assert remote[-1]["run_id"] == "wake"
    assert "session:events:s" not in redis.channels


# 已发送响应头后 Redis 读失败应结束 SSE 并释放订阅;取消监听断线也能重连处理重发指令。
async def test_subscription_disconnect_and_recovery(pair):
    a, b, redis, client = pair
    async with asyncio.timeout(3):
        response = asyncio.create_task(client.get("/api/v1/sessions/s/events"))
        while "session:events:s" not in redis.channels:
            await asyncio.sleep(0.001)
        async with b.session_events("s") as probe:
            task_id, job = await _adopt(a, asyncio.Event().wait())
            assert (await anext(probe))["type"] == "task_started"
        for channel in ("session:events:s", "task:cancel:a"):
            for queue in redis.channels[channel]:
                queue.put_nowait(ConnectionError("disconnected"))
        result = await response
        assert result.status_code == 200 and "task_started" in result.text
        assert "session:events:s" not in redis.channels
        assert (await b.cancel_task("u", task_id)).status == "cancelled"
        assert job.cancelled()


# 取消指令晚于自然完成时保留 CAS 胜出的结果;错用户、错会话的指令不生效。
async def test_cancel_races_natural_completion(pair, monkeypatch):
    a, b, redis, _ = pair
    gate = asyncio.Event()
    task_id, job = await _adopt(a, gate.wait())
    wakeup = AsyncMock(return_value=None)
    a.bind_wakeup(wakeup)
    publish = redis.publish

    async def delayed_cancel(channel, data):
        if channel == "task:cancel:a":
            invalid = [[task_id, "other", "s", False], [task_id, "u", "other", False]]
            assert await publish(channel, json.dumps({"tasks": invalid, "deleting": False})) == 1
            await asyncio.sleep(0)
            assert not job.cancelling()
            gate.set()
            await a.wait_all_idle()
        return await publish(channel, data)

    monkeypatch.setattr(redis, "publish", delayed_cancel)
    result = await b.cancel_task("u", task_id)
    assert result.status == "completed" and json.loads(result.result) is True
    wakeup.assert_awaited_once_with("s")


# 接管刚提交 running、尚未挂 watcher 时主 run 被取消,仍要停止工具并收尾,不能永久卡住删除。
async def test_cancel_during_adopt_after_commit(pair, session_factory, monkeypatch):
    a, b, _, _ = pair
    committed, release = asyncio.Event(), asyncio.Event()
    create = store.create_task

    async def paused_create(*args, **kwargs):
        row = await create(*args, **kwargs)
        committed.set()
        await release.wait()
        return row

    monkeypatch.setattr(store, "create_task", paused_create)
    monkeypatch.setattr(tasks, "_CANCEL_TIMEOUT", 0.5)
    job = asyncio.create_task(asyncio.Event().wait())
    adopting = asyncio.create_task(a.adopt(
        coro_task=job, session_id="s", user_id="u", agent_id="agent", origin_run_id="r",
        tool_call_id="call", tool_name="bash", args={},
    ))
    await asyncio.wait_for(committed.wait(), 1)
    adopting.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await adopting
    job.cancel()  # dispatcher 的接管失败路径。
    await b.cancel_session_tasks("s")
    async with session_factory() as s:
        assert job.cancelled() and not await store.count_running_by_session(s, ["s"])


# 本机接管尚未提交时开始删除,不能因工具已退出就提前放行、让 running 行晚于会话删除才提交。
async def test_delete_waits_for_local_adoption_to_commit(pair, session_factory, monkeypatch):
    _, b, _, _ = pair
    creating, release = asyncio.Event(), asyncio.Event()
    create = store.create_task

    async def paused_create(*args, **kwargs):
        creating.set()
        await release.wait()
        return await create(*args, **kwargs)

    monkeypatch.setattr(store, "create_task", paused_create)
    adopting = asyncio.create_task(_adopt(b, asyncio.Event().wait()))
    await asyncio.wait_for(creating.wait(), 1)
    draining = asyncio.create_task(b.cancel_session_tasks("s"))
    try:
        done, _ = await asyncio.wait({draining}, timeout=0.15)
        assert not done
    finally:
        release.set()
        _, job = await adopting
        await draining
    async with session_factory() as s:
        assert job.cancelled() and not await store.count_running_by_session(s, ["s"])


# 心跳恢复后即使 Reaper 已写 interrupted,本机和远端工具都必须实际停完才允许删除。
async def test_delete_reaped_live_tasks_needs_owner_confirmation(pair, session_factory, monkeypatch):
    a, b, _, client = pair
    hold = asyncio.Event()

    async def cleanup():
        try:
            await asyncio.Event().wait()
        finally:
            await hold.wait()

    remote_id, remote = await _adopt(a, cleanup())
    local_id, local = await _adopt(b, asyncio.Event().wait())
    async with session_factory() as s:
        await store.interrupt_tasks_by_ids(s, [remote_id, local_id])
    monkeypatch.setattr(tasks, "_CANCEL_TIMEOUT", 0.35)
    try:
        response = await client.delete("/api/v1/sessions/s")
        assert response.status_code == 503
        assert remote.cancelling() and not remote.done() and local.cancelled()
        async with session_factory() as s:
            assert await sessions.get_owned_session(s, "u", "s")
            assert (await store.get_task(s, remote_id)).status == "interrupted"
    finally:
        hold.set()
    assert (await client.delete("/api/v1/sessions/s")).status_code == 204
    assert remote.cancelled()


# 已回收实例仍活着但丢失订阅时不得认定已停止;确认不再存活的历史属主不阻塞删除。
async def test_reaped_and_unreachable_owner(pair, session_factory, monkeypatch):
    _, _, redis, client = pair
    async with session_factory() as s:
        row = await store.create_task(
            s, session_id="s", user_id="u", agent_id="a", origin_run_id="r",
            tool_call_id="call", tool_name="bash", args={}, owner_instance_id="recovered",
        )
        await store.interrupt_tasks_by_ids(s, [row.id])
    monkeypatch.setattr(tasks, "_CANCEL_TIMEOUT", 0.2)
    await redis.set(alive_key("recovered"), "1")
    assert (await client.delete("/api/v1/sessions/s")).status_code == 503
    await redis.delete(alive_key("recovered"))
    assert (await client.delete("/api/v1/sessions/s")).status_code == 204


# 接管 commit 后读取失败必须停止原工具、补偿 running 行,同时向调用方报告原错误。
async def test_adopt_refresh_failure_after_commit(pair, session_factory, monkeypatch):
    a, _, _, _ = pair
    create = store.create_task

    async def fail_after_commit(*args, **kwargs):
        await create(*args, **kwargs)
        raise OperationalError("refresh", None, ConnectionError())

    monkeypatch.setattr(store, "create_task", fail_after_commit)
    stopped = asyncio.Event()

    async def work():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(OperationalError):
        await _adopt(a, work())
    await a.wait_all_idle()
    async with session_factory() as s:
        assert stopped.is_set()
        assert not await store.count_running_by_session(s, ["s"])


# 终局写入短暂失败时保留收尾状态自动重试,不能让已停止的任务永远显示 running。
async def test_finish_write_retries_without_restarting_work(pair, monkeypatch):
    a, b, _, _ = pair
    task_id, job = await _adopt(a, asyncio.Event().wait())
    finish = store.finish_task
    attempts = 0

    async def fail_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OperationalError("finish", None, ConnectionError())
        return await finish(*args, **kwargs)

    monkeypatch.setattr(store, "finish_task", fail_once)
    monkeypatch.setattr(tasks, "_CANCEL_TIMEOUT", 1)
    assert (await b.cancel_task("u", task_id)).status == "cancelled"
    assert attempts == 2 and job.cancelling() == 1


@pytest.mark.parametrize("deleting", [False, True])
# 工具已结束但 CAS 尚未提交:手动取消不能阻止自然完成的唤醒,删除则必须抑制。
async def test_cancel_during_finish_preserves_only_normal_wakeup(pair, monkeypatch, deleting):
    a, b, _, _ = pair
    wakeup = AsyncMock(return_value=None)
    a.bind_wakeup(wakeup)
    finishing, release = asyncio.Event(), asyncio.Event()
    finish = store.finish_task
    requested = asyncio.Event()
    stop = tasks.BackgroundTaskHandle.stop

    def observed_stop(handle, **kwargs):
        stop(handle, **kwargs)
        requested.set()

    async def paused_finish(*args, **kwargs):
        finishing.set()
        await release.wait()
        return await finish(*args, **kwargs)

    monkeypatch.setattr(store, "finish_task", paused_finish)
    monkeypatch.setattr(tasks.BackgroundTaskHandle, "stop", observed_stop)
    task_id, _ = await _adopt(a, asyncio.sleep(0, result="done"))
    await asyncio.wait_for(finishing.wait(), 1)
    operation = asyncio.create_task(b.cancel_session_tasks("s") if deleting else b.cancel_task("u", task_id))
    try:
        await asyncio.wait_for(requested.wait(), 1)
        assert not operation.done()
    finally:
        release.set()
    result = await operation
    if deleting:
        wakeup.assert_not_awaited()
    else:
        assert result.status == "completed"
        wakeup.assert_awaited_once_with("s")


# 工具吞掉 CancelledError 并返回清理结果,仍须发 cancelled 事件,不得留下可唤醒的 completed 行。
async def test_cancel_swallowed_by_tool_is_still_cancelled(pair):
    a, b, _, _ = pair

    async def work():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "cleaned up"

    async with asyncio.timeout(2), b.session_events("s") as events:
        task_id, _ = await _adopt(a, work())
        assert (await anext(events))["type"] == "task_started"
        row = await b.cancel_task("u", task_id)
        assert row.status == "cancelled" and row.result is None
        assert (await anext(events))["type"] == "task_cancelled"
