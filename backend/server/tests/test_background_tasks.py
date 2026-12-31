"""通用后台工具与唤醒引擎测试:DB/消息契约、5s转后台、白名单隔离、子进程清理、唤醒合并、取消/重启静默回执与HTTP/SSE。"""

import asyncio
import json
import os
import signal
from unittest.mock import AsyncMock

import httpx
import pytest
from fakeredis import FakeAsyncRedis
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.agent.context import backgrounded_placeholder, task_result_message
from server.db import messages as msg_store
from server.db import sessions as session_store
from server.db import tasks as task_store
from server.db.base import init_db
from server.llm.openai_client import OpenAIClient
from server.settings import Settings
from server.tests.task_redis import TaskRedis


@pytest.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


# 空闲唤醒的工作区准备与 task_finished 通知重叠;同一 watcher 仍先发完成再发唤醒。
async def test_wakeup_overlaps_finish_notification(session_factory, monkeypatch):
    from server.agent.tasks import BackgroundTaskManager

    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def wakeup(sid):
        entered.set()
        return "wake"

    async def emit(sid, notification):
        if notification["type"] == "task_finished":
            await release.wait()
        sent.append(notification["type"])

    tm = BackgroundTaskManager(session_factory, wakeup_fn=wakeup)
    monkeypatch.setattr(tm, "_emit", emit)
    async with session_factory() as s:
        sess, run = await session_store.create_session_and_run(s, "u", "a", "t", "q", [])
        await session_store.finish_run(s, run.id, "completed")
    tid = await tm.adopt(
        coro_task=asyncio.create_task(asyncio.sleep(0, result={})), session_id=sess.id,
        user_id="u", agent_id="a", origin_run_id=run.id, tool_call_id="c", tool_name="bash", args={},
    )
    watcher = tm._live[tid].watcher_task
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert sent == ["task_started"]
    finally:
        release.set()
        await watcher
    assert sent == ["task_started", "task_finished", "wakeup_run_started"]


# 空闲且无可唤醒任务不争 Redis 租约;被停父轮的子结果静默,普通失败才唤醒并带上普通静默回执。
async def test_idle_skips_empty_wakeup_and_preserves_eligibility(session_factory):
    from server.agent.tasks import BackgroundTaskManager

    wake = AsyncMock(return_value=None)
    tm = BackgroundTaskManager(session_factory, wakeup_fn=wake)
    async with session_factory() as s:
        chat, run = await session_store.create_session_and_run(s, "u", "a", "t", "q", [])
        await session_store.finish_run(s, run.id, "cancelled")

        async def add(name, status):
            row = await task_store.create_task(
                s, session_id=chat.id, user_id="u", agent_id="a", origin_run_id=run.id,
                tool_call_id=name, tool_name=name, args={},
            )
            await task_store.finish_task(s, row.id, status=status)
            return row.id

        await tm.on_session_idle(chat.id)
        await add("sub_agent", "completed")
        silent = await add("bash", "interrupted")
        await tm.on_session_idle(chat.id)
        wake.assert_not_awaited()
        failed = await add("codemode", "failed")
        await tm.on_session_idle(chat.id)
        wake.assert_awaited_once_with(chat.id)
        assert {r.id for r in await task_store.list_wakeup_eligible_tasks(s, chat.id)} == {silent, failed}


@pytest.mark.parametrize("remote", [False, True])
# 安全点无任务只读一次且仍校验属主;有回执则同事务认领,直接广播提交快照,不再逐个查库。
async def test_busy_delivery_uses_committed_snapshots(session_factory, monkeypatch, remote):
    from server.agent.run_context import RunContext
    from server.agent.run_state import RunState
    from server.agent.runner import RunManager
    from server.agent.tasks import BackgroundTaskManager
    from server.db.messages import RunInactive

    redis = FakeAsyncRedis() if remote else None
    tm = BackgroundTaskManager(session_factory, redis_client=redis)
    rm = RunManager(session_factory, object(), task_manager=tm)
    async with session_factory() as s:
        sess, run = await session_store.create_session_and_run(s, "u", "a", "t", "q", [], owner_instance_id="owner")
    state = RunState(run.id, sess.id, "u")
    ctx = RunContext(
        state, session_factory=session_factory, llm=None, model="m", registry=None, profile=None,
        run_write=rm._run_write, publish=rm._stream.publish, owner_instance_id="owner", task_manager=tm,
    )
    engine = session_factory.kw["bind"].sync_engine
    monkeypatch.setattr(engine.dialect, "update_returning", False)
    queries = []

    def record(conn, cursor, statement, *args):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        await ctx.before_request(state.messages)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(queries) == 1 and "owner_instance_id" in queries[0]
    async with session_factory() as s:
        with pytest.raises(RunInactive):
            await msg_store.deliver_task_results_in_tx(
                s, session_id=sess.id, run_id=run.id, owner_instance_id="stale", pack_messages=None,
            )
        for i in range(3):
            row = await task_store.create_task(
                s, session_id=sess.id, user_id="u", agent_id="a", origin_run_id=run.id,
                tool_call_id=str(i), tool_name="bash", args={},
            )
            await task_store.finish_task(s, row.id, status="completed", result=str(i))
    monkeypatch.setattr(task_store, "get_task", AsyncMock(side_effect=AssertionError("N+1")))
    async with tm.session_events(sess.id) as events:
        first = asyncio.create_task(anext(events))
        await ctx.before_request(state.messages)
        async with asyncio.timeout(1):
            notices = [await first, await anext(events), await anext(events)]
    assert all(e["type"] == "task_updated" and e["task"]["notice_delivered"] for e in notices)
    assert all(e["task"]["wakeup_run_id"] == run.id for e in notices)
    await ctx.before_request(state.messages)
    assert len(state.messages) == 1
    assert [t["task_id"] for t in json.loads(state.messages[0]["content"])["tasks"]] == [
        e["task"]["id"] for e in notices
    ]
    if redis is not None:
        await redis.aclose()


# 场景 1:background_tasks CRUD、终局流转、未投递查询、批量标记与运行中计数
async def test_db_tasks_lifecycle_and_delivery(db_session):
    sess, run1 = await session_store.create_session_and_run(
        db_session, user_id="u1", agent_id="a1", title="t", prompt="q",
        initial_messages=[{"role": "user", "content": "q"}],
    )
    t1 = await task_store.create_task(
        db_session, session_id=sess.id, user_id="u1", agent_id="a1",
        origin_run_id=run1.id, tool_call_id="c1", tool_name="bash", args={"command": "sleep 10"},
    )
    t2 = await task_store.create_task(
        db_session, session_id=sess.id, user_id="u1", agent_id="a1",
        origin_run_id=run1.id, tool_call_id="c2", tool_name="codemode", args={"code": "pass"},
    )
    assert t1.status == "running" and t1.notice_delivered is False
    assert await task_store.count_running_by_session(db_session, [sess.id]) == {sess.id: 2}
    assert await task_store.get_owned_task(db_session, "u2", t1.id) is None
    assert (await task_store.get_owned_task(db_session, "u1", t1.id)).id == t1.id

    # t1 完成,t2 仍在跑 -> 未投递列表只含 t1;第一终局者胜(二次 finish 无效)
    done_t1 = await task_store.finish_task(db_session, t1.id, status="completed", result='{"exit_code": 0}')
    assert done_t1 is not None and done_t1.status == "completed" and done_t1.finished_at is not None
    assert await task_store.finish_task(db_session, t1.id, status="failed", error="late") is None
    assert await task_store.count_running_by_session(db_session, [sess.id]) == {sess.id: 1}
    undelivered = await task_store.list_undelivered_terminal_tasks(db_session, sess.id)
    assert [t.id for t in undelivered] == [t1.id]

    # 标记已投递后不再出现在未投递列表
    await session_store.finish_run(db_session, run1.id, "completed")
    run2 = await session_store.create_run(
        db_session, sess, prompt="", initial_messages=[task_result_message(undelivered)],
        trigger="task_wakeup", deliver_task_ids=[t1.id],
    )
    assert run2.trigger == "task_wakeup"
    assert await task_store.list_undelivered_terminal_tasks(db_session, sess.id) == []
    refreshed = await task_store.get_task(db_session, t1.id)
    assert refreshed.notice_delivered is True and refreshed.wakeup_run_id == run2.id

    # 按 ID 回收失联任务:仅目标 running 任务置 interrupted 且保持未投递
    assert await task_store.interrupt_tasks_by_ids(db_session, [t2.id], error="instance lost") == 1
    refreshed_t2 = await task_store.get_task(db_session, t2.id)
    assert refreshed_t2.status == "interrupted" and refreshed_t2.error == "instance lost"
    assert refreshed_t2.notice_delivered is False

    # 另一实例带着旧查询结果迟到,即使赢家已终局,也不能重复投递或留下半个 run
    await session_store.finish_run(db_session, run2.id, "completed")
    sid, tid, delivered_by = sess.id, t1.id, run2.id
    seqs = []
    with pytest.raises(session_store.SessionBusy, match="retry"):
        await session_store.create_run(
            db_session, sess, prompt="", initial_messages=[task_result_message(undelivered)],
            trigger="task_wakeup", deliver_task_ids=[tid], seqs_out=seqs,
        )
    assert seqs == []
    assert len(await session_store.list_runs(db_session, sid)) == 2
    assert len(await msg_store.list_session_messages(db_session, sid)) == 2
    assert (await task_store.get_task(db_session, tid)).wakeup_run_id == delivered_by


# 场景 2:删 session 同事务清理 background_tasks,且 list_sessions 聚合 running_task_count
async def test_db_sessions_running_count_and_delete_cleanup(db_session):
    sess, run = await session_store.create_session_and_run(
        db_session, user_id="u1", agent_id="a1", title="t", prompt="q",
        initial_messages=[{"role": "user", "content": "q"}],
    )
    await task_store.create_task(
        db_session, session_id=sess.id, user_id="u1", agent_id="a1",
        origin_run_id=run.id, tool_call_id="c1", tool_name="bash", args={"command": "sleep 9"},
    )
    rows = await session_store.list_sessions(db_session, "u1")
    assert len(rows) == 1 and rows[0][3] == 1
    assert await session_store.delete_session(db_session, "u1", sess.id) is True
    assert await task_store.list_session_tasks(db_session, sess.id) == []


# 场景 3:重复初始化只创建缺失表,旧 runs 表既不补列也不改数据
async def test_init_db_leaves_existing_runs_untouched():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.execute(text(
            "CREATE TABLE runs (id VARCHAR(36) PRIMARY KEY, session_id VARCHAR(36) NOT NULL, "
            "seq INTEGER NOT NULL, prompt TEXT NOT NULL, status VARCHAR(32) NOT NULL, "
            "error TEXT, created_at DATETIME, finished_at DATETIME)"
        ))
        await conn.execute(text(
            "INSERT INTO runs (id, session_id, seq, prompt, status) VALUES ('r1', 's1', 1, 'hi', 'completed')"
        ))
    await init_db(engine)
    await init_db(engine)  # 二次调用幂等不报错
    async with engine.begin() as conn:
        columns = await conn.execute(text("PRAGMA table_info(runs)"))
        assert "trigger" not in {row.name for row in columns}
        assert await conn.scalar(text("SELECT prompt FROM runs WHERE id = 'r1'")) == "hi"
        assert await conn.scalar(text("SELECT count(*) FROM background_tasks")) == 0
    await engine.dispose()


# 场景 4:messages 表允许 role=user 携带 subtype=task_result 往返,且拒绝非 user 携带
async def test_message_subtype_task_result_round_trip(db_session):
    sess, run = await session_store.create_session_and_run(
        db_session, user_id="u1", agent_id="a1", title="t", prompt="q",
        initial_messages=[{"role": "user", "subtype": "task_result", "content": '{"tasks":[]}'}],
    )
    rows = await msg_store.list_session_messages(db_session, sess.id)
    assert msg_store.message_to_dict(rows[0]) == {
        "role": "user", "subtype": "task_result", "content": '{"tasks":[]}',
    }
    with pytest.raises(ValueError):
        await msg_store.append_message(db_session, sess.id, run.id, {
            "role": "assistant", "subtype": "task_result", "content": "x",
        })


# 场景 5:OpenAI 出口剥离 subtype=task_result 并加非用户发言前缀,不修改调用方原消息列表
async def test_openai_client_strips_task_result_subtype_and_prefixes():
    from server.tests.test_llm_client import FakeStream

    captured = {}

    class _FakeCompletions:
        async def create(self, **kwargs):
            captured["messages"] = kwargs["messages"]
            return FakeStream([])

    settings = Settings(
        api_key="sk-test", base_url=None, model="test", workspace_root="/tmp",
        database_url="sqlite+aiosqlite://", jwt_secret="s", redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )
    client = OpenAIClient(settings)
    client._client.chat.completions = _FakeCompletions()

    payload = json.dumps({"tasks": [{"task_id": "t1", "tool": "bash", "status": "completed"}]})
    original = [{"role": "user", "subtype": "task_result", "content": payload}]
    async for _ in client.stream(original, []):
        pass

    assert "subtype" not in captured["messages"][0]
    assert captured["messages"][0]["content"] == f"[后台任务结果回传，非用户本轮发言]\n{payload}"
    # 原始内存消息未被就地改写
    assert original[0]["subtype"] == "task_result"
    assert original[0]["content"] == payload
    placeholder = backgrounded_placeholder("t1", "bash")
    assert placeholder["status"] == "backgrounded"
    assert "end your turn" in placeholder["message"].lower()
    assert "sleep" in placeholder["message"].lower()


# 场景 6:5 秒边界 —— 超时内完成走原同步路径不落库;超阈值原地转后台、立即释放 sequential 锁、返回标准占位
async def test_dispatcher_timeout_boundary_and_lock_release(session_factory):
    from server.agent.tasks import BackgroundTaskManager
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    tm = BackgroundTaskManager(session_factory)
    gate = asyncio.Event()
    ctx = ExecutionContext(user_id="u1", agent_id="a1", session_id="s1", run_id="r1", task_manager=tm)
    disp = ToolDispatcher(ctx)
    reg = ToolRegistry(disp)

    async def fast_tool(_args):
        await asyncio.sleep(0.01)
        return {"ok": True}

    async def slow_tool(_args):
        await gate.wait()
        return {"done": 42}

    disp.register(Tool(name="fast", description="f", parameters={"type": "object"}, fn=fast_tool, backgroundable=True, background_timeout=0.1))
    disp.register(Tool(name="slow", description="s", parameters={"type": "object"}, fn=slow_tool, execution_mode="sequential", backgroundable=True, background_timeout=0.05))
    disp.register(Tool(name="other_seq", description="o", parameters={"type": "object"}, fn=lambda _a: "unlocked", execution_mode="sequential"))

    # 同步快路径:不写 background_tasks
    fast_out = json.loads(await reg.execute("fast", {}, tool_call_id="call_fast"))
    assert fast_out == {"result": {"ok": True}}
    async with session_factory() as s:
        assert await task_store.list_session_tasks(s, "s1") == []

    # 超时原地转后台:立即返回标准 backgrounded 占位且退出 sequential 锁
    slow_out = json.loads(await reg.execute("slow", {"x": 1}, tool_call_id="call_slow"))
    assert slow_out["status"] == "backgrounded"
    assert slow_out["tool"] == "slow"
    assert "task_id" in slow_out
    # 若 sequential 锁未释放这里会死锁超时
    other_out = json.loads(await asyncio.wait_for(reg.execute("other_seq", {}, tool_call_id="call_o"), timeout=0.5))
    assert other_out == {"result": "unlocked"}

    # 放行后台任务,原协程无缝跑完落库 completed
    gate.set()
    await tm.wait_all_idle(timeout=2.0)
    async with session_factory() as s:
        row = await task_store.get_task(s, slow_out["task_id"])
    assert row is not None and row.status == "completed" and json.loads(row.result) == {"done": 42}


# 场景 7:白名单隔离 —— 仅 bash/codemode 开启 backgroundable;read/write/edit/skill 与 codemode 嵌套永不转后台
async def test_whitelist_and_codemode_nesting_never_background(session_factory, tmp_path):
    from server.agent.tasks import BackgroundTaskManager
    from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
    from server.tools.builtin import build_registry
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher

    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg = build_registry(ws)
    assert reg.dispatcher.tools["bash"].backgroundable is True
    assert reg.dispatcher.tools["bash"].background_timeout == 15.0
    assert reg.dispatcher.tools["codemode"].backgroundable is True
    assert reg.dispatcher.tools["codemode"].background_timeout == 15.0
    for name in ("read", "write", "edit", "skill"):
        assert reg.dispatcher.tools[name].backgroundable is False

    tm = BackgroundTaskManager(session_factory)
    disp = ToolDispatcher(ExecutionContext(user_id="u1", agent_id="a1", session_id="s1", run_id="r1", task_manager=tm))

    async def slow_bash(_args):
        await asyncio.sleep(0.08)
        return {"exit_code": 0}

    disp.register(Tool(name="bash", description="b", parameters={"type": "object"}, fn=slow_bash, backgroundable=True, background_timeout=0.02))
    # source="codemode" 嵌套调用即使超 background_timeout 也同步跑完,不入库
    outcome = await disp.dispatch("bash", {}, tool_call_id="nested", source="codemode")
    assert outcome.ok is True and outcome.value == {"exit_code": 0} and not outcome.backgrounded
    async with session_factory() as s:
        assert await task_store.list_session_tasks(s, "s1") == []


# 场景 8:取消 LocalWorkspace 与 LocalWorkspaceBackend 的 bash 子进程时连带杀死整个进程组(无孤儿 sleep)
async def test_cancel_kills_process_group(tmp_path):
    from server.local.workspace import LocalWorkspace
    from server.sandbox.workspace import LocalWorkspaceBackend

    for label, runner in (
        ("local", LocalWorkspace(str(tmp_path))),
        ("sandbox_local", LocalWorkspaceBackend(tmp_path)),
    ):
        pid_file = tmp_path / f"{label}.pid"
        cmd = f"sleep 30 & echo $! > {pid_file}; wait"
        task = asyncio.create_task(runner.run(cmd, timeout_seconds=30))
        for _ in range(100):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            await asyncio.sleep(0.02)
        child_pid = int(pid_file.read_text().strip())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 进程组已被 SIGKILL 杀掉,短暂等待后子进程必须不存在
        alive = True
        for _ in range(50):
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            await asyncio.sleep(0.02)
        if alive:
            os.kill(child_pid, signal.SIGKILL)
        assert not alive, f"{label} left orphan child pid {child_pid}"


# 场景 9:前 5 秒取消主 run 同步停工具;转后台后取消主 run 不影响后台任务继续完成
async def test_pre_vs_post_background_run_cancel(session_factory):
    from server.agent.tasks import BackgroundTaskManager
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher

    tm = BackgroundTaskManager(session_factory)
    cancelled_in_pre = False
    pre_started = asyncio.Event()

    async def pre_tool(_args):
        nonlocal cancelled_in_pre
        pre_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled_in_pre = True
            raise

    disp = ToolDispatcher(ExecutionContext(user_id="u1", agent_id="a1", session_id="s1", run_id="r1", task_manager=tm))
    disp.register(Tool(name="pre", description="p", parameters={"type": "object"}, fn=pre_tool, backgroundable=True, background_timeout=5.0))
    call_task = asyncio.create_task(disp.dispatch("pre", {}, tool_call_id="c_pre"))
    await pre_started.wait()
    call_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call_task
    assert cancelled_in_pre is True
    async with session_factory() as s:
        assert await task_store.list_session_tasks(s, "s1") == []

    # 转后台后取消外层协程/主 run:后台任务不受影响照常完成
    gate = asyncio.Event()

    async def bg_tool(_args):
        await gate.wait()
        return {"survived": True}

    disp.register(Tool(name="bg", description="b", parameters={"type": "object"}, fn=bg_tool, backgroundable=True, background_timeout=0.03))
    outcome = await disp.dispatch("bg", {}, tool_call_id="c_bg")
    assert outcome.backgrounded is True
    bg_task_id = outcome.value["task_id"]
    gate.set()
    await tm.wait_all_idle(timeout=2.0)
    async with session_factory() as s:
        row = await task_store.get_task(s, bg_task_id)
    assert row is not None and row.status == "completed" and json.loads(row.result) == {"survived": True}


# 场景 10:空闲会话后台完成自动触发 task_wakeup run;忙会话下多条终局任务排队合并为 1 次唤醒
async def test_wakeup_idle_and_busy_merge(session_factory, tmp_path):
    from server.agent.runner import RunManager
    from server.agent.tasks import BackgroundTaskManager
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    class ScriptedLLM:
        def __init__(self, turns, hold_turn: int | None = None):
            self._turns = list(turns)
            self.requests = []
            self.hold_turn = hold_turn
            self.hold_entered = asyncio.Event()
            self.hold_release = asyncio.Event()

        async def stream(self, messages, tools):
            idx = len(self.requests)
            self.requests.append(list(messages))
            if self.hold_turn == idx:
                self.hold_entered.set()
                await self.hold_release.wait()
            for ev in self._turns.pop(0):
                yield ev

    async with session_factory() as s:
        user = await user_store.create_user(s, "u", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")

    tm = BackgroundTaskManager(session_factory)
    g1, g2 = asyncio.Event(), asyncio.Event()

    async def slow_ok(_args):
        await g1.wait()
        return {"exit_code": 0, "output": "passed"}

    async def slow_fail(_args):
        await g2.wait()
        raise RuntimeError("build failed")

    # Turn 0: 调 slow_ok -> backgrounded -> Turn 1: 回复已转后台 -> (run1 completed)
    # Turn 2: 唤醒 run2 -> 回复结果
    llm1 = ScriptedLLM([
        [ToolCallDelta(0, "call_1", "slow_ok", "{}"), Finish("tool_calls")],
        [TextDelta("已在后台运行"), Finish("stop")],
        [TextDelta("收到后台测试通过"), Finish("stop")],
    ])
    disp_ctx = {"session_id": "", "run_id": ""}

    def _make_reg_for_session(sid: str):
        disp = ToolDispatcher(ExecutionContext(user_id=user.id, agent_id=agent.id, session_id=sid, run_id="r", task_manager=tm))
        disp.register(Tool(name="slow_ok", description="ok", parameters={"type": "object"}, fn=slow_ok, backgroundable=True, background_timeout=0.03))
        disp.register(Tool(name="slow_fail", description="fail", parameters={"type": "object"}, fn=slow_fail, backgroundable=True, background_timeout=0.03))
        return ToolRegistry(disp)

    # 先验证空闲唤醒(通过自定义 registry factory 绑定 session_id)
    fixed_sid = "sess-idle-1"
    rm = RunManager(session_factory=session_factory, llm=llm1, registry=_make_reg_for_session(fixed_sid), workspace_root=str(tmp_path), task_manager=tm)
    # 预建 session 方便固定 registry 里的 session_id 一致
    async with session_factory() as s:
        sess, _ = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, session_id=fixed_sid, title="t", prompt="init",
            initial_messages=[{"role": "user", "content": "init"}],
        )
        await session_store.finish_run(s, (await session_store.list_runs(s, fixed_sid))[0].id, "completed")

    sid, run1_id = await rm.start_run(user.id, agent.id, fixed_sid, "跑测试")
    async for _ in rm.subscribe(run1_id):
        pass

    # run1 结束后会话空闲,放行 slow_ok -> 自动启动 task_wakeup run
    g1.set()
    for _ in range(100):
        async with session_factory() as s:
            runs = await session_store.list_runs(s, sid)
        if len(runs) == 3 and runs[-1].status == "completed":
            break
        await asyncio.sleep(0.02)
    assert len(runs) == 3
    assert runs[-1].trigger == "task_wakeup" and runs[-1].status == "completed"
    # 唤醒 run 看到的最后一条 user 消息是 subtype=task_result
    assert llm1.requests[-1][-1]["subtype"] == "task_result"
    payload = json.loads(llm1.requests[-1][-1]["content"])
    assert payload["tasks"][0]["status"] == "completed"

    # 再验证忙会话合并:两任务在 run 忙时先后结束 -> 空闲后合并为 1 条 task_result、只唤醒 1 次
    g1.clear()
    g2.clear()
    fixed_sid2 = "sess-busy-2"
    llm2 = ScriptedLLM([
        # Turn 0 (run_a): 同时发起 slow_ok + slow_fail,均转后台 -> Turn 1: 结束 run_a
        [
            ToolCallDelta(0, "c_ok", "slow_ok", "{}"),
            ToolCallDelta(1, "c_fail", "slow_fail", "{}"),
            Finish("tool_calls"),
        ],
        [TextDelta("都转后台了"), Finish("stop")],
        # Turn 2 (run_b, 用户发第二条消息,卡在 hold_turn=2): 期间两个后台任务同时结束
        [TextDelta("收到第二条"), Finish("stop")],
        # Turn 3 (run_wakeup): 只唤醒一次,合并两条任务结果
        [TextDelta("两条结果都汇总了"), Finish("stop")],
    ], hold_turn=2)
    tm2 = BackgroundTaskManager(session_factory)
    disp2 = ToolDispatcher(ExecutionContext(user_id=user.id, agent_id=agent.id, session_id=fixed_sid2, run_id="r", task_manager=tm2))
    disp2.register(Tool(name="slow_ok", description="ok", parameters={"type": "object"}, fn=slow_ok, execution_mode="parallel", backgroundable=True, background_timeout=0.03))
    disp2.register(Tool(name="slow_fail", description="fail", parameters={"type": "object"}, fn=slow_fail, execution_mode="parallel", backgroundable=True, background_timeout=0.03))
    rm2 = RunManager(session_factory=session_factory, llm=llm2, registry=ToolRegistry(disp2), workspace_root=str(tmp_path), task_manager=tm2)

    async with session_factory() as s:
        await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, session_id=fixed_sid2, title="t", prompt="init",
            initial_messages=[{"role": "user", "content": "init"}],
        )
        await session_store.finish_run(s, (await session_store.list_runs(s, fixed_sid2))[0].id, "completed")

    _, run_a = await rm2.start_run(user.id, agent.id, fixed_sid2, "同时跑两个")
    async for _ in rm2.subscribe(run_a):
        pass

    # 用户继续发消息(会话正忙,卡在 hold_turn=2)
    _, run_b = await rm2.start_run(user.id, agent.id, fixed_sid2, "我先聊别的")
    await llm2.hold_entered.wait()

    # 忙期间两任务一成一败
    g1.set()
    g2.set()
    await tm2.wait_all_idle(timeout=2.0)

    # 放行 run_b -> 空闲后自动合并唤醒 1 次
    llm2.hold_release.set()
    for _ in range(100):
        async with session_factory() as s:
            runs2 = await session_store.list_runs(s, fixed_sid2)
        if len(runs2) == 4 and runs2[-1].status == "completed":
            break
        await asyncio.sleep(0.02)

    assert len(runs2) == 4
    assert runs2[-1].trigger == "task_wakeup"
    merged_tasks = json.loads(llm2.requests[-1][-1]["content"])["tasks"]
    assert len(merged_tasks) == 2
    assert {t["status"] for t in merged_tasks} == {"completed", "failed"}


# 场景 10b:通用后台工具(codemode)在父 Run 忙时完成 —— 下一轮 before_request 立即注入 task_result,不再等到 Run 结束才唤醒
async def test_busy_run_delivers_finished_general_background_task_before_next_turn(session_factory, tmp_path):
    from server.agent.events import TaskResultEvent
    from server.agent.runner import RunManager
    from server.agent.tasks import BackgroundTaskManager
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    async with session_factory() as s:
        user = await user_store.create_user(s, "u_busy_gen", hash_password("pw"))
        agent = await agent_store.create_agent(s, name="a_busy_gen")

    gate = asyncio.Event()
    finished = asyncio.Event()

    async def slow_codemode(_args):
        await gate.wait()
        return {"status": "completed", "output": "cid=4192"}

    async def quick_side_tool(_args):
        # 在父 Run 执行其他工具期间,后台 codemode 跑完并落库 completed
        gate.set()
        await finished.wait()
        return {"note": "side work done"}

    class ThreeTurnLLM:
        def __init__(self):
            self.requests = []
            self._turn = 0

        async def stream(self, messages, _tools):
            self.requests.append([dict(m) for m in messages])
            turn = self._turn
            self._turn += 1
            if turn == 0:
                yield ToolCallDelta(0, "c_cm", "codemode", "{}")
                yield Finish("tool_calls")
            elif turn == 1:
                yield ToolCallDelta(0, "c_side", "side", "{}")
                yield Finish("tool_calls")
            else:
                yield TextDelta("拿到了 4192")
                yield Finish("stop")

    llm = ThreeTurnLLM()
    fixed_sid = "sess-busy-general"
    tm = BackgroundTaskManager(session_factory)
    disp = ToolDispatcher(ExecutionContext(user_id=user.id, agent_id=agent.id, session_id=fixed_sid, run_id="r", task_manager=tm))
    disp.register(Tool(name="codemode", description="cm", parameters={"type": "object"}, fn=slow_codemode, execution_mode="parallel", backgroundable=True, background_timeout=0.03))
    disp.register(Tool(name="side", description="side", parameters={"type": "object"}, fn=quick_side_tool, execution_mode="parallel"))
    rm = RunManager(session_factory=session_factory, llm=llm, registry=ToolRegistry(disp), workspace_root=str(tmp_path), task_manager=tm)

    async def _wait_bg_terminal():
        for _ in range(100):
            async with session_factory() as s:
                rows = await task_store.list_session_tasks(s, fixed_sid)
            if rows and rows[0].status == "completed":
                finished.set()
                return
            await asyncio.sleep(0.01)

    async with session_factory() as s:
        await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, session_id=fixed_sid, title="t", prompt="init",
            initial_messages=[{"role": "user", "content": "init"}],
        )
        await session_store.finish_run(s, (await session_store.list_runs(s, fixed_sid))[0].id, "completed")

    watcher = asyncio.create_task(_wait_bg_terminal())
    _, run_id = await rm.start_run(user.id, agent.id, fixed_sid, "查 PubChem")
    events = [ev async for _, ev in rm.subscribe(run_id)]
    await watcher
    await tm.wait_all_idle(timeout=2.0)

    # 第 3 轮(turn 2)在同一个 Run 内直接收到了 codemode 的 task_result,无额外 task_wakeup run
    assert len(llm.requests) == 3
    last_msg = llm.requests[2][-1]
    assert last_msg["role"] == "user" and last_msg["subtype"] == "task_result"
    items = json.loads(last_msg["content"])["tasks"]
    assert len(items) == 1 and items[0]["tool"] == "codemode" and items[0]["status"] == "completed"
    assert any(isinstance(ev, TaskResultEvent) and ev.wakeup is False for ev in events)
    async with session_factory() as s:
        runs = await session_store.list_runs(s, fixed_sid)
    assert len(runs) == 2  # init + 当前 run,未多余唤醒


# 场景 11:手动终止与服务重启中断均不主动唤醒,且在用户下次发消息时同事务前置静默回执且仅投递一次
async def test_manual_cancel_and_restart_silent_receipt_once(session_factory, tmp_path):
    from server.agent.runner import RunManager
    from server.agent.tasks import BackgroundTaskManager
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    class SimpleLLM:
        def __init__(self, turns):
            self._turns = list(turns)
            self.requests = []

        async def stream(self, messages, tools):
            self.requests.append(list(messages))
            for ev in self._turns.pop(0):
                yield ev

    async with session_factory() as s:
        user = await user_store.create_user(s, "u2", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
        sess, init_run = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, session_id="sess-silent", title="t", prompt="init",
            initial_messages=[{"role": "user", "content": "init"}],
        )
        await session_store.finish_run(s, init_run.id, "completed")

    tm = BackgroundTaskManager(session_factory)
    gate = asyncio.Event()

    async def endless(_args):
        await gate.wait()
        return {"never": True}

    disp = ToolDispatcher(ExecutionContext(user_id=user.id, agent_id=agent.id, session_id=sess.id, run_id="r", task_manager=tm))
    disp.register(Tool(name="endless", description="e", parameters={"type": "object"}, fn=endless, backgroundable=True, background_timeout=0.03))

    llm = SimpleLLM([
        [ToolCallDelta(0, "c_end", "endless", "{}"), Finish("tool_calls")],
        [TextDelta("转后台了"), Finish("stop")],
        [TextDelta("收到你取消的消息"), Finish("stop")],
        [TextDelta("下一轮不再重复回执"), Finish("stop")],
    ])
    rm = RunManager(session_factory=session_factory, llm=llm, registry=ToolRegistry(disp), workspace_root=str(tmp_path), task_manager=tm)

    _, r1 = await rm.start_run(user.id, agent.id, sess.id, "启动长任务")
    async for _ in rm.subscribe(r1):
        pass

    async with session_factory() as s:
        tasks = await task_store.list_session_tasks(s, sess.id)
    assert len(tasks) == 1 and tasks[0].status == "running"

    # 手动终止 + 再模拟一条重启中断的残留任务:两者均不主动唤醒
    cancelled = await tm.cancel_task(user.id, tasks[0].id)
    assert cancelled.status == "cancelled" and cancelled.notice_delivered is False
    async with session_factory() as s:
        stale = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=r1, tool_call_id="c_stale", tool_name="bash", args={"command": "sleep 99"},
            owner_instance_id="node-dead",
        )
        assert await task_store.interrupt_tasks_by_ids(s, [stale.id], error="instance lost") == 1
    await asyncio.sleep(0.08)
    async with session_factory() as s:
        assert len(await session_store.list_runs(s, sess.id)) == 2  # 未产生唤醒 run

    # 用户下次发消息:同事务前置两条静默回执(cancelled + interrupted)
    _, r2 = await rm.start_run(user.id, agent.id, sess.id, "继续聊")
    async for _ in rm.subscribe(r2):
        pass
    sent_to_llm = llm.requests[2]
    assert sent_to_llm[-2]["subtype"] == "task_result"
    assert sent_to_llm[-1] == {"role": "user", "content": "继续聊"}
    delivered = json.loads(sent_to_llm[-2]["content"])["tasks"]
    assert {t["status"] for t in delivered} == {"cancelled", "interrupted"}

    # 再发一轮消息:回执已标记 notice_delivered=True,绝不重复带入
    _, r3 = await rm.start_run(user.id, agent.id, sess.id, "再来一句")
    async for _ in rm.subscribe(r3):
        pass
    assert llm.requests[3][-1] == {"role": "user", "content": "再来一句"}
    assert llm.requests[3][-2]["role"] == "assistant"


# 场景 12:HTTP 摘要/详情接口返回 running_task_count、background_tasks 与 runs[].trigger;cancel 验权与幂等
async def test_api_sessions_and_cancel_task(session_factory, tmp_path):
    from server.api.app import create_app
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.llm.openai_client import Finish, TextDelta
    from server.tests.helpers import auth_bypass

    class DummyLLM:
        async def stream(self, messages, tools):
            yield TextDelta("ok")
            yield Finish("stop")

    settings = Settings(
        api_key="sk-test", base_url=None, model="test", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0", token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )
    app = create_app(llm=DummyLLM(), session_factory=session_factory, settings=settings, redis_client=TaskRedis())
    user = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
        other = await user_store.create_user(s, "other-u", hash_password("password123"))
        sess, run = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="t", prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}],
        )
        await session_store.finish_run(s, run.id, "completed")
        other_sess, other_run = await session_store.create_session_and_run(
            s, user_id=other.id, agent_id=agent.id, title="o", prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}],
        )
        other_task = await task_store.create_task(
            s, session_id=other_sess.id, user_id=other.id, agent_id=agent.id,
            origin_run_id=other_run.id, tool_call_id="c_o", tool_name="bash", args={"command": "sleep 9"},
        )

    gate = asyncio.Event()

    async def running_coro():
        await gate.wait()
        return {"ok": True}

    task_id = await app.state.task_manager.adopt(
        coro_task=asyncio.create_task(running_coro()),
        session_id=sess.id, user_id=user.id, agent_id=agent.id,
        origin_run_id=run.id, tool_call_id="c_1", tool_name="bash", args={"command": "pytest"},
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 列表含 running_task_count=1
        summaries = (await client.get("/api/v1/sessions")).json()
        assert summaries[0]["id"] == sess.id and summaries[0]["running_task_count"] == 1

        # 详情含 background_tasks 与 runs[].trigger
        detail = (await client.get(f"/api/v1/sessions/{sess.id}")).json()
        assert detail["runs"][0]["trigger"] == "user"
        assert len(detail["background_tasks"]) == 1
        assert detail["background_tasks"][0]["id"] == task_id
        assert detail["background_tasks"][0]["status"] == "running"

        # 越权与不存在任务返回 404
        assert (await client.post(f"/api/v1/tasks/{other_task.id}/cancel")).status_code == 404
        assert (await client.post("/api/v1/tasks/nonexistent/cancel")).status_code == 404

        # 本人取消成功并幂等返回 cancelled
        r1 = await client.post(f"/api/v1/tasks/{task_id}/cancel")
        assert r1.status_code == 200 and r1.json()["status"] == "cancelled"
        r2 = await client.post(f"/api/v1/tasks/{task_id}/cancel")
        assert r2.status_code == 200 and r2.json()["status"] == "cancelled"

        # 取消后 running_task_count 归零
        summaries2 = (await client.get("/api/v1/sessions")).json()
        assert summaries2[0]["running_task_count"] == 0


# 场景 13:会话级 SSE 推送 task_started / task_finished / task_cancelled / wakeup_run_started,越权返回 404
async def test_session_events_sse_and_auth(session_factory, tmp_path):
    from server.api.app import create_app
    from server.api.routes.sessions import _session_sse_stream
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.llm.openai_client import Finish, TextDelta
    from server.tests.helpers import auth_bypass

    class DummyLLM:
        async def stream(self, messages, tools):
            yield TextDelta("已总结")
            yield Finish("stop")

    settings = Settings(
        api_key="sk-test", base_url=None, model="test", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0", token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )
    app = create_app(llm=DummyLLM(), session_factory=session_factory, settings=settings, redis_client=TaskRedis())
    user = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
        other = await user_store.create_user(s, "other-sse", hash_password("password123"))
        sess, run = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="t", prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}],
        )
        await session_store.finish_run(s, run.id, "completed")
        other_sess, _ = await session_store.create_session_and_run(
            s, user_id=other.id, agent_id=agent.id, title="o", prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}],
        )

    # 非本人访问会话级 SSE 返回 404
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"/api/v1/sessions/{other_sess.id}/events")).status_code == 404

    # 订阅会话 SSE 收集 task_started -> task_finished -> wakeup_run_started 与 task_cancelled
    received: list[dict] = []

    stream = _session_sse_stream(app.state.task_manager.subscribe_session(sess.id))

    async def _collect():
        async for chunk in stream:
            if chunk.startswith("data: "):
                received.append(json.loads(chunk.removeprefix("data: ").strip()))
                if len(received) >= 5:
                    return

    collector = asyncio.create_task(_collect())
    await asyncio.sleep(0.02)

    gate1, gate2 = asyncio.Event(), asyncio.Event()

    async def job1():
        await gate1.wait()
        return {"exit_code": 0}

    async def job2():
        await gate2.wait()
        return {"never": True}

    t1 = await app.state.task_manager.adopt(
        coro_task=asyncio.create_task(job1()),
        session_id=sess.id, user_id=user.id, agent_id=agent.id,
        origin_run_id=run.id, tool_call_id="c1", tool_name="bash", args={"command": "echo 1"},
    )
    t2 = await app.state.task_manager.adopt(
        coro_task=asyncio.create_task(job2()),
        session_id=sess.id, user_id=user.id, agent_id=agent.id,
        origin_run_id=run.id, tool_call_id="c2", tool_name="bash", args={"command": "sleep 99"},
    )
    await app.state.task_manager.cancel_task(user.id, t2)
    gate1.set()
    await asyncio.wait_for(collector, timeout=3.0)
    await stream.aclose()
    # 此用例未启动 lifespan;唤醒事件不代表 run 已结束,销毁临时库前先停掉它。
    await app.state.run_manager.shutdown()

    types = [e["type"] for e in received]
    assert types.count("task_started") == 2
    assert "task_cancelled" in types
    assert "task_finished" in types
    assert "wakeup_run_started" in types


# 场景 14:DELETE session 先停止并等待 running 后台任务,再清空 background_tasks 表且不触发唤醒
async def test_delete_session_cancels_running_background_tasks(session_factory, tmp_path):
    from server.api.app import create_app
    from server.db import agents as agent_store
    from server.llm.openai_client import Finish, TextDelta
    from server.tests.helpers import auth_bypass

    class DummyLLM:
        async def stream(self, messages, tools):
            yield TextDelta("ok")
            yield Finish("stop")

    settings = Settings(
        api_key="sk-test", base_url=None, model="test", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0", token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )
    app = create_app(llm=DummyLLM(), session_factory=session_factory, settings=settings, redis_client=TaskRedis())
    user = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
        sess, run = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="t", prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}],
        )
        await session_store.finish_run(s, run.id, "completed")

    cancelled_flag = False

    async def forever():
        nonlocal cancelled_flag
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled_flag = True
            raise

    await app.state.task_manager.adopt(
        coro_task=asyncio.create_task(forever()),
        session_id=sess.id, user_id=user.id, agent_id=agent.id,
        origin_run_id=run.id, tool_call_id="c_del", tool_name="bash", args={"command": "sleep 30"},
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/v1/sessions/{sess.id}")
        assert resp.status_code == 204
    assert cancelled_flag is True
    assert app.state.task_manager._live == {}
    async with session_factory() as s:
        assert await task_store.list_session_tasks(s, sess.id) == []


# 场景 15:App lifespan 启动不误杀其他实例的 running 任务,关停优雅取消本实例活跃任务并标 interrupted
async def test_app_lifespan_preserves_other_instances_and_gracefully_shuts_down(session_factory, tmp_path):
    from server.api.app import create_app
    from server.db import agents as agent_store
    from server.llm.openai_client import Finish, TextDelta
    from server.tests.helpers import auth_bypass

    class DummyLLM:
        async def stream(self, messages, tools):
            yield TextDelta("ok")
            yield Finish("stop")

    fake_redis = TaskRedis()
    settings = Settings(
        api_key="sk-test", base_url=None, model="test", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0", token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )
    app = create_app(
        llm=DummyLLM(), session_factory=session_factory, settings=settings,
        redis_client=fake_redis, instance_id="node-self",
    )
    user = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
        sess, run = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="t", prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}],
            owner_instance_id="node-other",
        )
        other_task = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c_other", tool_name="bash", args={"command": "sleep 99"},
            owner_instance_id="node-other",
        )

    shutdown_cancelled = False

    async def live_job():
        nonlocal shutdown_cancelled
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            shutdown_cancelled = True
            raise

    async with app.router.lifespan_context(app):
        # 启动时不得全表清扫:其他实例名下的 running 任务必须保持 running
        async with session_factory() as s:
            row = await task_store.get_task(s, other_task.id)
        assert row is not None and row.status == "running"

        live_id = await app.state.task_manager.adopt(
            coro_task=asyncio.create_task(live_job()),
            session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c_live", tool_name="bash", args={"command": "sleep 30"},
        )

    # 关停后仅本实例活跃后台任务被取消并标为 interrupted,其他实例的任务不受影响
    assert shutdown_cancelled is True
    async with session_factory() as s:
        live_row = await task_store.get_task(s, live_id)
        other_row = await task_store.get_task(s, other_task.id)
    assert live_row is not None and live_row.status == "interrupted" and live_row.owner_instance_id == "node-self"
    assert other_row is not None and other_row.status == "running"


# 场景 16:MySQL 无 INSERT RETURNING 时,server_default 字段(created_at)在 commit 后不抛 DetachedInstanceError
async def test_adopt_and_watch_no_detached_instance_error():
    from sqlalchemy import inspect as sa_inspect
    from server.agent.tasks import BackgroundTaskManager

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    await init_db(engine)
    # 关闭 insert_returning 精确复现 MySQL 行为:INSERT 不带 RETURNING,server_default 列不会内联回填
    engine.dialect.insert_returning = False
    mysql_like_factory = async_sessionmaker(engine, expire_on_commit=False)
    tm = BackgroundTaskManager(mysql_like_factory)

    async with mysql_like_factory() as s:
        sess, run = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="t", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}],
        )
        sess_id, run_id = sess.id, run.id

    events: list[dict] = []

    async def _collect():
        async for ev in tm.subscribe_session(sess_id):
            events.append(ev)
            if ev["type"] == "task_finished":
                return

    collector = asyncio.create_task(_collect())
    await asyncio.sleep(0.01)

    gate = asyncio.Event()

    async def job():
        await gate.wait()
        return {"ok": True}

    task_id = await tm.adopt(
        coro_task=asyncio.create_task(job()),
        session_id=sess_id, user_id="u1", agent_id="a1",
        origin_run_id=run_id, tool_call_id="c_mysql", tool_name="bash", args={"command": "sleep 6"},
    )
    gate.set()
    await asyncio.wait_for(collector, timeout=2.0)
    await tm.wait_all_idle(timeout=2.0)

    assert [e["type"] for e in events] == ["task_started", "task_finished"]
    assert events[0]["task"]["id"] == task_id and events[0]["task"]["created_at"] is not None
    assert events[1]["task"]["status"] == "completed"

    # create_task 返回的行在 session 内已完成加载,无未加载 server_default 列
    async with mysql_like_factory() as s:
        row = await task_store.create_task(
            s, session_id=sess_id, user_id="u1", agent_id="a1",
            origin_run_id=run_id, tool_call_id="c_ref", tool_name="bash", args={},
        )
        assert not sa_inspect(row).unloaded
    await engine.dispose()


# 场景 17:adopt 接管失败时 dispatcher 必须同步取消工具协程,防止幽灵任务泄漏到后台继续跑
async def test_adopt_failure_cancels_coro_task():
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher

    class BrokenTaskManager:
        async def adopt(self, **_kwargs):
            raise RuntimeError("db unavailable")

    cancelled = False

    async def slow(_args):
        nonlocal cancelled
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled = True
            raise

    disp = ToolDispatcher(ExecutionContext(
        user_id="u1", agent_id="a1", session_id="s1", run_id="r1", task_manager=BrokenTaskManager(),
    ))
    disp.register(Tool(name="bash", description="b", parameters={"type": "object"}, fn=slow, backgroundable=True, background_timeout=0.02))
    outcome = await disp.dispatch("bash", {}, tool_call_id="c_err")
    assert outcome.ok is False and "db unavailable" in outcome.error
    assert cancelled is True


# 场景 18:取消正在跑 parallel+backgroundable 工具的 Run —— 取消必须透传进工具,且超过阈值后不得幽灵 adopt
async def test_cancel_run_stops_parallel_backgroundable_tool_before_adopt(session_factory, tmp_path, monkeypatch):
    from server.agent import runner as runner_mod
    from server.agent.runner import RunManager
    from server.agent.tasks import BackgroundTaskManager
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.llm.openai_client import Finish, ToolCallDelta
    from server.tools.dispatcher import Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    async with session_factory() as s:
        user = await user_store.create_user(s, "cancel_par", hash_password("pw"))
        agent = await agent_store.create_agent(s, name="A")

    tm = BackgroundTaskManager(session_factory)
    started = asyncio.Event()
    cancelled = False

    async def slow_codemode(_args):
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(5)
            return "done"
        except asyncio.CancelledError:
            cancelled = True
            raise

    # 模拟 codemode 契约:execution_mode="parallel" + backgroundable=True
    class ParallelToolLLM:
        async def stream(self, messages, tools):
            yield ToolCallDelta(index=0, id="c_cm", name="codemode", args_fragment="")
            yield ToolCallDelta(index=0, id=None, name=None, args_fragment="{}")
            yield Finish(reason="tool_calls")

    def fake_build_registry(_workspace, _catalog, ctx):
        disp = ToolDispatcher(ctx)
        disp.register(Tool(
            name="codemode", description="cm", parameters={"type": "object"},
            fn=slow_codemode, execution_mode="parallel", backgroundable=True, background_timeout=0.08,
        ))
        return ToolRegistry(disp)

    monkeypatch.setattr(runner_mod, "build_registry", fake_build_registry)
    mgr = RunManager(session_factory, ParallelToolLLM(), workspace_root=str(tmp_path), task_manager=tm)
    sid, rid = await mgr.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="run cm")

    await asyncio.wait_for(started.wait(), timeout=2.0)
    status = await mgr.cancel(user.id, rid)
    assert status == "cancelled"
    assert cancelled is True

    # 等过 background_timeout 确认没有孤儿任务触发 adopt 写入幽灵后台任务
    await asyncio.sleep(0.15)
    async with session_factory() as s:
        assert await task_store.list_session_tasks(s, sid) == []
    await tm.shutdown()


# 场景 19:background_tasks.meta 支持创建写入、update_task_meta 增量更新与 serialize_task 透传
async def test_background_task_meta_roundtrip(db_session):
    from server.agent.tasks import serialize_task

    sess, run = await session_store.create_session_and_run(
        db_session, user_id="u1", agent_id="a1", title="t", prompt="q",
        initial_messages=[{"role": "user", "content": "q"}],
    )
    meta = {
        "target_agent_id": "a2",
        "target_agent_name": "代码审查专家",
        "context_id": "child-sess-1",
        "task_id": "child-run-1",
    }
    t = await task_store.create_task(
        db_session, session_id=sess.id, user_id="u1", agent_id="a1",
        origin_run_id=run.id, tool_call_id="c1", tool_name="a2a_call_agent",
        args={"target_agent_id": "a2", "task": "review"}, meta=meta,
    )
    assert t.meta == meta
    assert serialize_task(t)["meta"] == meta

    updated_meta = {**meta, "context_id": "child-sess-2"}
    updated = await task_store.update_task_meta(db_session, t.id, updated_meta)
    assert updated is not None and updated.meta == updated_meta


# 场景 20:触发 max turns 上限时自动取消会话内运行中的 BackgroundTask,且不因已终局后台任务再次唤醒 Agent
async def test_max_turns_exceeded_cancels_background_tasks_and_suppresses_wakeup(session_factory, tmp_path, monkeypatch):
    from server.agent import loop as loop_mod
    from server.agent.runner import RunManager
    from server.agent.tasks import BackgroundTaskManager
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.llm.openai_client import Finish, ToolCallDelta
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    # 把默认 max_turns 压小到 3 轮快速触发上限保险丝
    orig_loop = loop_mod.agent_loop
    monkeypatch.setattr(
        "server.agent.runner.agent_loop",
        lambda *a, **kw: orig_loop(*a, max_turns=3, **kw),
    )

    async with session_factory() as s:
        user = await user_store.create_user(s, "max-turns-u", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
        sess, init_run = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, session_id="sess-max-turns", title="t", prompt="init",
            initial_messages=[{"role": "user", "content": "init"}],
        )
        await session_store.finish_run(s, init_run.id, "completed")

    tm = BackgroundTaskManager(session_factory)
    bg_started = asyncio.Event()
    quick_finished = asyncio.Event()
    bg_cancelled = False

    async def endless_bg(_args):
        nonlocal bg_cancelled
        bg_started.set()
        try:
            await asyncio.sleep(30)
            return {"never": True}
        except asyncio.CancelledError:
            bg_cancelled = True
            raise

    release_quick = asyncio.Event()

    async def quick_bg(_args):
        await release_quick.wait()
        quick_finished.set()
        return {"ok": True}

    class RunawayLLM:
        def __init__(self):
            self.calls = 0

        async def stream(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                # 第 1 轮派发一个会先于 max_turns 完成的后台任务 + 一个持续运行的长后台任务
                yield ToolCallDelta(0, "c_quick", "quick_bg", "{}")
                yield ToolCallDelta(1, "c_endless", "endless_bg", "{}")
                yield Finish("tool_calls")
            else:
                if self.calls == 3:
                    # 在最后一轮(已过本轮 before_request)放行 quick_bg 落库 completed,验证 max_turns 失败后不会被 on_session_idle 唤醒
                    release_quick.set()
                    await quick_finished.wait()
                    await asyncio.sleep(0.05)
                # 后续轮次持续调工具直到撞穿 max_turns=3
                yield ToolCallDelta(0, f"c_loop_{self.calls}", "noop", "{}")
                yield Finish("tool_calls")

    disp = ToolDispatcher(ExecutionContext(
        user_id=user.id, agent_id=agent.id, session_id=sess.id, run_id="r", task_manager=tm,
    ))
    disp.register(Tool(name="quick_bg", description="q", parameters={"type": "object"}, fn=quick_bg, execution_mode="parallel", backgroundable=True, background_timeout=0.02))
    disp.register(Tool(name="endless_bg", description="e", parameters={"type": "object"}, fn=endless_bg, execution_mode="parallel", backgroundable=True, background_timeout=0.02))
    disp.register(Tool(name="noop", description="n", parameters={"type": "object"}, fn=lambda _a: "ok", execution_mode="parallel"))

    llm = RunawayLLM()
    rm = RunManager(session_factory=session_factory, llm=llm, registry=ToolRegistry(disp), workspace_root=str(tmp_path), task_manager=tm)

    _, r_fail = await rm.start_run(user.id, agent.id, sess.id, "开始死循环")
    async for _ in rm.subscribe(r_fail):
        pass

    # 等待一小段时间确认不会再产生 task_wakeup run
    await asyncio.sleep(0.15)
    assert bg_cancelled is True
    async with session_factory() as s:
        runs = await session_store.list_runs(s, sess.id)
        tasks = await task_store.list_session_tasks(s, sess.id)
    assert len(runs) == 2  # init_run + r_fail,绝无第 3 条 task_wakeup run
    assert runs[-1].status == "failed" and "max turns" in (runs[-1].error or "")
    by_name = {t.tool_name: t for t in tasks}
    assert by_name["quick_bg"].status == "completed" and by_name["quick_bg"].notice_delivered is False
    assert by_name["endless_bg"].status == "cancelled"
    await tm.shutdown()


# 场景 21:未投递终局任务按 finished_at(而非 created_at)排序,且 task_result_message 带可读 label 区分同名任务
async def test_undelivered_tasks_ordered_by_finished_at_with_labels(db_session):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import update as sa_update
    from server.db.models import BackgroundTask

    sess, run = await session_store.create_session_and_run(
        db_session, user_id="u1", agent_id="a1", title="t", prompt="q",
        initial_messages=[{"role": "user", "content": "q"}],
    )
    t_first_created = await task_store.create_task(
        db_session, session_id=sess.id, user_id="u1", agent_id="a1",
        origin_run_id=run.id, tool_call_id="c1", tool_name="bash",
        args={"command": "pytest -q server/tests/test_loop.py"},
    )
    t_second_created = await task_store.create_task(
        db_session, session_id=sess.id, user_id="u1", agent_id="a1",
        origin_run_id=run.id, tool_call_id="c2", tool_name="a2a_call_agent",
        args={"target_agent_id": "a2", "task": "审查并发锁"},
        meta={"target_agent_id": "a2", "target_agent_name": "代码审查专家", "context_id": "s2", "task_id": "r2"},
    )

    # 后创建的 t_second_created 先完成,先创建的 t_first_created 后完成
    t0 = datetime(2026, 12, 20, 10, 0, 0)
    await task_store.finish_task(db_session, t_second_created.id, status="completed", result='{"ok":true}')
    await task_store.finish_task(db_session, t_first_created.id, status="completed", result='{"exit_code":0}')
    await db_session.execute(
        sa_update(BackgroundTask)
        .where(BackgroundTask.id == t_first_created.id)
        .values(created_at=t0 - timedelta(seconds=10), finished_at=t0 + timedelta(seconds=5))
    )
    await db_session.execute(
        sa_update(BackgroundTask)
        .where(BackgroundTask.id == t_second_created.id)
        .values(created_at=t0 - timedelta(seconds=5), finished_at=t0)
    )
    await db_session.commit()

    ordered = await task_store.list_undelivered_terminal_tasks(db_session, sess.id)
    assert [t.id for t in ordered] == [t_second_created.id, t_first_created.id]

    payload = json.loads(task_result_message(ordered)["content"])["tasks"]
    assert payload[0]["label"] == "代码审查专家"
    assert payload[1]["label"].startswith("pytest -q")





