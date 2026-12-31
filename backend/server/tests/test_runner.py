"""agent/runner.py 测试:后台执行、事件编号/重放、断开不影响、cancel 与终局落库。"""

import asyncio

import pytest

from server.agent.hooks import ContextPosition, HookEvent, HookRegistry
from server.agent.runner import RunConflict, RunManager, RunNotFound, RunSetupFailed, derive_title
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import messages as msg_store
from server.db import sessions as store
from server.db import users as user_store
from server.db import compactions as comp_store
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.sandbox.manager import local_sandbox_manager
from server.settings import CompactionProfile
from server.tools.builtin import default_registry
from server.tools.registry import Tool, ToolRegistry


class FakeLLM:
    """按脚本回放:每调用一次 stream 消耗一轮,并记录收到的 messages。"""

    def __init__(self, turns):
        self._turns = list(turns)
        self.requests = []

    async def stream(self, messages, tools):
        self.requests.append(list(messages))
        for event in self._turns.pop(0):
            yield event


class GatedLLM:
    """先吐一个增量再挂起,等 gate 放行才吐完 —— 模拟长耗时生成。"""

    def __init__(self):
        self.gate = asyncio.Event()
        self.requests = []

    async def stream(self, messages, tools):
        self.requests.append(list(messages))
        yield TextDelta("a")
        await self.gate.wait()
        yield TextDelta("b")
        yield Finish(reason="stop")


class GatedSandboxManager:
    """门控假沙箱:arm 后第一次 ensure 卡住(可设为放行后抛错),其余直接委托本地沙箱。"""

    def __init__(self, root):
        self._inner = local_sandbox_manager(None, root)
        self.calls: list[str] = []
        self.first_entered = asyncio.Event()
        self.release_first = asyncio.Event()
        self.release_first.set()
        self._armed = False
        self._armed_calls = 0
        self._fail_first = False

    def arm(self, *, fail_first: bool = False):
        self._armed = True
        self._armed_calls = 0
        self._fail_first = fail_first
        self.first_entered.clear()
        self.release_first.clear()

    async def ensure(self, session_id, user_id="", agent_id="", provider_sandbox_id=None):
        self.calls.append(session_id)
        if self._armed:
            self._armed_calls += 1
            if self._armed_calls == 1:
                self.first_entered.set()
                await self.release_first.wait()
                if self._fail_first:
                    raise RuntimeError("sandbox boom")
        return await self._inner.ensure(session_id, user_id, agent_id, provider_sandbox_id)


class CompactionLLM(FakeLLM):
    """区分摘要调用与正常请求的假模型:摘要命中 summarization system prompt。"""

    def __init__(self, turns, summaries, summary_finish="stop"):
        super().__init__(turns)
        self._summaries = list(summaries)
        self._summary_finish = summary_finish
        self.summary_requests = []

    async def stream(self, messages, tools):
        first = messages[0].get("content") if messages else None
        if isinstance(first, str) and "context summarization" in first:
            self.summary_requests.append(list(messages))
            yield TextDelta(self._summaries.pop(0) if self._summaries else "")
            yield Finish(reason=self._summary_finish)
            return
        self.requests.append(list(messages))
        for event in self._turns.pop(0):
            yield event


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch, patch_config, tmp_path):
    """HOME 指向空目录:隔离 user root ~/.agents/skills,不受本机真实 skill 干扰。"""
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))
    patch_config({"server": {"enable_local_mode": True}})


async def _setup(session_factory, llm, tmp_path, registry=None, compaction_profile=None, hooks=None, sandbox_manager=None):
    async with session_factory() as s:
        user = await user_store.create_user(s, "runner-user", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
    manager = RunManager(
        session_factory=session_factory, llm=llm,
        registry=registry if registry is not None else default_registry("/tmp"), workspace_root=str(tmp_path),
        model="test-model", compaction_profile=compaction_profile, hooks=hooks, sandbox_manager=sandbox_manager,
    )
    return user, agent, manager


async def _collect(agen):
    return [item async for item in agen]


async def _wait_status(session_factory, run_id, status="completed"):
    for _ in range(100):
        async with session_factory() as s:
            run = await store.get_run(s, run_id)
        if run is not None and run.status == status:
            return run
        await asyncio.sleep(0.01)
    raise AssertionError(f"run {run_id} did not reach {status}")


# 标题派生:折叠空白后按 Unicode 码点截前 10 字,emoji 不被劈半
def test_derive_title_truncates_by_code_point():
    assert derive_title("  读取  配置文件\n并解释更多内容 ") == "读取 配置文件 并解"
    assert derive_title("😀" * 12) == "😀" * 10
    assert derive_title("   ") == ""


# 基本路径:start_run 建 session+run,订阅拿到带 seq 的事件,done 后增量落库(不含 system 前缀)
async def test_start_run_completes_and_persists(session_factory, tmp_path):
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="hello world foo")
    events = await _collect(manager.subscribe(run_id, 0))
    assert [(seq, e.type if hasattr(e, "type") else type(e).__name__) for seq, e in events]
    assert [seq for seq, _ in events] == [1, 2]
    assert events[0][1].content == "hi" and type(events[1][1]).__name__ == "DoneEvent"
    run = await _wait_status(session_factory, run_id)
    # 消息逐条落在 messages 表(runs 不再存消息),seq 会话内递增
    async with session_factory() as s:
        rows = await msg_store.list_session_messages(s, session_id)
    assert [msg_store.message_to_dict(r) for r in rows] == [
        {"role": "user", "content": "hello world foo"},
        {"role": "assistant", "content": "hi"},
    ]
    async with session_factory() as s:
        sess = await store.get_owned_session(s, user.id, session_id)
    assert sess.title == "hello worl"
    # 无 AGENTS.md 且无 skills 时不注入 system 前缀,首条即 user
    assert llm.requests[0][0] == {"role": "user", "content": "hello world foo"}


# 第二轮上下文由后端拼装:只含第一轮 completed 的消息增量 + 新 user
async def test_second_run_context_from_completed_history(session_factory, tmp_path):
    llm = FakeLLM([
        [TextDelta("first"), Finish(reason="stop")],
        [TextDelta("second"), Finish(reason="stop")],
    ])
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    session_id, run1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    await _collect(manager.subscribe(run1, 0))
    await _wait_status(session_factory, run1)
    _, run2 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2")
    await _collect(manager.subscribe(run2, 0))
    await _wait_status(session_factory, run2)
    assert llm.requests[1] == [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "first"},
        {"role": "user", "content": "q2"},
    ]


# before_session_start 只在新 session 触发一次:注入落库(role=user/subtype=context,按序 seq 递增),第二个 run 不再触发且历史含注入
async def test_before_session_start_injects_once_and_persists(session_factory, tmp_path):
    hooks = HookRegistry()
    calls = []

    async def inject(ctx):
        calls.append(ctx.session_id)
        ctx.add_context("背景", position=ContextPosition.AFTER_USER)

    hooks.on(HookEvent.BEFORE_SESSION_START, inject)
    llm = FakeLLM([
        [TextDelta("first"), Finish(reason="stop")],
        [TextDelta("second"), Finish(reason="stop")],
    ])
    user, agent, manager = await _setup(session_factory, llm, tmp_path, hooks=hooks)
    session_id, run1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    await _collect(manager.subscribe(run1, 0))
    await _wait_status(session_factory, run1)
    async with session_factory() as s:
        rows = await msg_store.list_session_messages(s, session_id)
    assert [msg_store.message_to_dict(r) for r in rows[:2]] == [
        {"role": "user", "content": "q1"},
        {"role": "user", "subtype": "context", "content": "背景"},
    ]
    assert [r.seq for r in rows[:2]] == [1, 2]
    _, run2 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2")
    await _collect(manager.subscribe(run2, 0))
    await _wait_status(session_factory, run2)
    assert calls == [session_id]  # 只触发一次
    assert {"role": "user", "subtype": "context", "content": "背景"} in llm.requests[1]


# before_session_start handler 抛错 fail-open:session 照常建成、run 照常完成
async def test_before_session_start_handler_failure_does_not_block(session_factory, tmp_path):
    hooks = HookRegistry()

    async def bad(ctx):
        raise RuntimeError("boom")

    hooks.on(HookEvent.BEFORE_SESSION_START, bad)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    user, agent, manager = await _setup(session_factory, llm, tmp_path, hooks=hooks)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    await _collect(manager.subscribe(run_id, 0))
    run = await _wait_status(session_factory, run_id)
    assert run.status == "completed"


# run_done completed:只触发一次,ctx 带 ids/status/prompt 与结束时消息快照
async def test_run_done_completed_ctx(session_factory, tmp_path):
    hooks = HookRegistry()
    seen = []

    async def record(ctx):
        seen.append(ctx)

    hooks.on(HookEvent.RUN_DONE, record)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    user, agent, manager = await _setup(session_factory, llm, tmp_path, hooks=hooks)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    await _collect(manager.subscribe(run_id, 0))
    await _wait_status(session_factory, run_id)
    assert len(seen) == 1
    ctx = seen[0]
    assert (ctx.user_id, ctx.agent_id, ctx.session_id, ctx.run_id) == (user.id, agent.id, session_id, run_id)
    assert ctx.status == "completed" and ctx.error is None and ctx.prompt == "q1"
    assert [m.get("content") for m in ctx.messages] == ["q1", "hi"]


# run_done failed:status/error 进 ctx,handler 抛错不改变 DB 终局
async def test_run_done_failed_and_handler_error_keeps_terminal(session_factory, tmp_path):
    hooks = HookRegistry()
    seen = []

    async def record(ctx):
        seen.append(ctx)
        raise RuntimeError("handler boom")

    hooks.on(HookEvent.RUN_DONE, record)

    class FailLLM:
        async def stream(self, messages, tools):
            raise RuntimeError("llm boom")
            yield  # pragma: no cover

    user, agent, manager = await _setup(session_factory, FailLLM(), tmp_path, hooks=hooks)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    await _collect(manager.subscribe(run_id, 0))
    run = await _wait_status(session_factory, run_id, "failed")
    assert len(seen) == 1 and seen[0].status == "failed" and "llm boom" in (seen[0].error or "")
    assert run.status == "failed"


# run_done cancelled:取消终局同样触发,快照为中断时部分列表
async def test_run_done_cancelled(session_factory, tmp_path):
    hooks = HookRegistry()
    seen = []

    async def record(ctx):
        seen.append(ctx)

    hooks.on(HookEvent.RUN_DONE, record)
    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path, hooks=hooks)
    _, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    agen = manager.subscribe(run_id, 0)
    await anext(agen)
    assert await manager.cancel(user_id=user.id, run_id=run_id) == "cancelled"
    await agen.aclose()
    assert len(seen) == 1 and seen[0].status == "cancelled" and seen[0].prompt == "q"


# 订阅断开不影响后台任务:after_seq 重订阅先重放未读事件再转实时,不重不漏
async def test_disconnect_and_replay_after_seq(session_factory, tmp_path):
    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    _, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    agen = manager.subscribe(run_id, 0)
    seq, event = await anext(agen)
    assert (seq, event.content) == (1, "a")
    await agen.aclose()  # 模拟刷新:订阅断了,任务应继续
    replay = manager.subscribe(run_id, after_seq=1)
    llm.gate.set()
    events = await _collect(replay)
    assert [seq for seq, _ in events] == [2, 3]
    assert events[0][1].content == "b"
    await _wait_status(session_factory, run_id)


# cancel:运行中取消落 cancelled;终局后再订阅只收到合成的 cancelled 终局事件
async def test_cancel_running_run(session_factory, tmp_path):
    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    _, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    agen = manager.subscribe(run_id, 0)
    await anext(agen)
    status = await manager.cancel(user_id=user.id, run_id=run_id)
    assert status == "cancelled"
    run = await _wait_status(session_factory, run_id, "cancelled")
    # 已落库的首条 user 消息保留;未输出完的文本不落库
    async with session_factory() as s:
        rows = await msg_store.list_session_messages(s, run.session_id)
    assert [msg_store.message_to_dict(r) for r in rows] == [{"role": "user", "content": "q"}]
    events = await _collect(manager.subscribe(run_id, after_seq=1))
    assert len(events) == 1 and type(events[0][1]).__name__ == "CancelledEvent"
    await agen.aclose()


# 事务内三次锁冲突耗尽后,属主保留收尾任务,恢复时只广播一次真实终局
async def test_finish_lock_exhaustion_retries_until_confirmed(session_factory, tmp_path, monkeypatch, caplog):
    from sqlalchemy.exc import OperationalError

    from server.db import session_lock

    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    _, rid = await manager.start_run(user.id, agent.id, None, "q")
    stream = manager.subscribe(rid)
    await anext(stream)
    lock = session_lock.lock_session
    calls = 0

    async def block_finish(*args):
        nonlocal calls
        calls += 1
        if 2 <= calls <= 4:  # 首次是正常写入定稿消息,随后一轮终局事务持续受阻
            raise OperationalError("lock", {}, Exception(1205, "timeout"))
        return await lock(*args)

    monkeypatch.setattr(session_lock, "lock_session", block_finish)
    llm.gate.set()
    events = await asyncio.wait_for(_collect(stream), 3)
    assert calls == 5
    assert [type(event).__name__ for _, event in events] == ["TextDeltaEvent", "DoneEvent"]
    assert rid in caplog.text
    async with session_factory() as s:
        assert (await store.get_run(s, rid)).status == "completed"


# 同 session 已有 running 时再发 → RunConflict;跨 session 不受影响
async def test_same_session_conflict(session_factory, tmp_path):
    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    with pytest.raises(RunConflict):
        await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2")
    await manager.cancel(user_id=user.id, run_id=run_id)


# agent 不存在 / 用他人 session 续发 → RunNotFound(路由统一转 404)
async def test_start_run_not_found(session_factory, tmp_path):
    llm = FakeLLM([[TextDelta("x"), Finish(reason="stop")]])
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    with pytest.raises(RunNotFound):
        await manager.start_run(user_id=user.id, agent_id="nope", session_id=None, content="q")
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    await _collect(manager.subscribe(run_id, 0))
    with pytest.raises(RunNotFound):
        await manager.start_run(user_id="other-user", agent_id=agent.id, session_id=session_id, content="q2")


# LLM 异常 → run 落 failed;已落库的 user 消息仍进后续上下文(未定稿的 assistant 文本不进)
async def test_failed_run_persisted_messages_in_context(session_factory, tmp_path):
    class FailOnce:
        def __init__(self):
            self.requests = []
            self.calls = 0

        async def stream(self, messages, tools):
            self.requests.append(list(messages))
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom")
            yield TextDelta("ok")
            yield Finish(reason="stop")

    llm = FailOnce()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    session_id, run1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    events = await _collect(manager.subscribe(run1, 0))
    assert type(events[-1][1]).__name__ == "ErrorEvent"
    run = await _wait_status(session_factory, run1, "failed")
    assert "boom" in (run.error or "")
    _, run2 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2")
    await _collect(manager.subscribe(run2, 0))
    assert llm.requests[1] == [
        {"role": "user", "content": "q1"},
        {"role": "user", "content": "q2"},
    ]


# 消息落库失败 → run 立即 failed 且指明 persistence;此前已落库的 user 保留,其后不再产生消息
async def test_persistence_failure_fails_run(session_factory, tmp_path, monkeypatch):
    async def failing_append(session, session_id, run_id, message, usage_tokens=None, *, owner_instance_id=None):
        raise RuntimeError("db down")

    monkeypatch.setattr(msg_store, "append_message", failing_append)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    events = await _collect(manager.subscribe(run_id, 0))
    assert type(events[-1][1]).__name__ == "ErrorEvent"
    run = await _wait_status(session_factory, run_id, "failed")
    assert "persistence" in (run.error or "") and "db down" in (run.error or "")
    async with session_factory() as s:
        rows = await msg_store.list_session_messages(s, session_id)
    assert [msg_store.message_to_dict(r) for r in rows] == [{"role": "user", "content": "q"}]
    assert len(llm.requests) == 1


# 取消在工具执行中发生:assistant 已落库、tool 结果未落库;下个 run 上下文中缺失结果被 cancelled 占位补齐(占位不落库)
async def test_cancelled_run_tool_placeholder_in_next_context(session_factory, tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated_tool(args):
        started.set()
        await release.wait()
        return "late"

    registry = ToolRegistry()
    registry.register(Tool(
        name="gated_tool", description="waits",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=gated_tool, execution_mode="parallel",
    ))
    llm = FakeLLM([
        [ToolCallDelta(index=0, id="c1", name="gated_tool", args_fragment="{}"), Finish(reason="tool_calls")],
        [TextDelta("after"), Finish(reason="stop")],
    ])
    user, agent, manager = await _setup(session_factory, llm, tmp_path, registry=registry)
    session_id, run1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    agen = manager.subscribe(run1, 0)
    await anext(agen)  # tool_start
    await asyncio.wait_for(started.wait(), timeout=2)
    assert await manager.cancel(user_id=user.id, run_id=run1) == "cancelled"
    release.set()
    await agen.aclose()
    _, run2 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2")
    await _collect(manager.subscribe(run2, 0))
    await _wait_status(session_factory, run2)
    second = llm.requests[1]
    assert [m["role"] for m in second] == ["user", "assistant", "tool", "user"]
    assert second[1]["tool_calls"][0]["function"]["name"] == "gated_tool"
    assert '"status": "cancelled"' in second[2]["content"]
    # 占位只在上下文里:DB 中该 run 只有 user + assistant 两条
    async with session_factory() as s:
        rows = await msg_store.list_session_messages(s, session_id)
    assert [r.role for r in rows if r.run_id == run1] == ["user", "assistant"]


_TINY_PROFILE = CompactionProfile(context_window=50, reserve_tokens=40, keep_recent_tokens=6)


async def _run_and_wait(manager, session_factory, user, agent, session_id, content):
    session_id, run_id = await manager.start_run(
        user_id=user.id, agent_id=agent.id, session_id=session_id, content=content
    )
    events = await _collect(manager.subscribe(run_id, 0))
    await _wait_status(session_factory, run_id)
    return session_id, run_id, events


# 续聊只取检查点后的正文,预算检查不再读一遍全部消息;损坏的未来检查点仍回退到原历史。
async def test_history_reads_only_retained_bodies_once(session_factory, tmp_path):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from server.agent.run_context import history_view
    from server.db.models import Message

    llm = FakeLLM([[TextDelta("ok"), Finish("stop")]])
    user, agent, manager = await _setup(
        session_factory, llm, tmp_path, registry=ToolRegistry(),
        compaction_profile=CompactionProfile(context_window=4096, reserve_tokens=100, keep_recent_tokens=50),
    )
    async with session_factory() as s:
        chat, run = await store.create_session_and_run(
            s, user.id, agent.id, "t", "first", [{"role": "user", "content": "first"}],
        )
        await msg_store.append_message(s, chat.id, run.id, {"role": "assistant", "content": "old"}, 42)
        await store.finish_run(s, run.id, "completed")
        await comp_store.append_compaction(s, chat.id, 2, "summary", 42, "test")
        second = await store.create_run(s, chat, "second", [{"role": "user", "content": "second"}])
        await msg_store.append_message(s, chat.id, second.id, {"role": "assistant", "content": "kept"}, 50)
        await store.finish_run(s, second.id, "completed")

    loaded = []

    def record(session, row):
        if isinstance(row, Message) and row.session_id == chat.id:
            loaded.append(row.seq)

    event.listen(Session, "loaded_as_persistent", record)
    try:
        _, rid = await manager.start_run(user.id, agent.id, chat.id, "third")
        await _collect(manager.subscribe(rid))
    finally:
        event.remove(Session, "loaded_as_persistent", record)
    assert [m["content"] for m in llm.requests[0][1:]] == ["second", "kept", "third"]
    assert loaded == [3, 4]
    async with session_factory() as s:
        await comp_store.append_compaction(s, chat.id, 999, "bad", 100, "test")
        history, seqs, checkpoint = await history_view(s, chat.id)
    assert checkpoint is None and history[0]["content"] == "first" and seqs == list(range(1, 7))


# 跨 run 长历史触发压缩:模型只收到摘要+保留片段,原始消息全量保留;再压一次只增量新段且 boundary 单调递增
async def test_compaction_across_runs_and_incremental_second_time(session_factory, tmp_path):
    llm = CompactionLLM(
        turns=[
            [TextDelta("b" * 12), Finish(reason="stop")],
            [TextDelta("d" * 12), Finish(reason="stop")],
            [TextDelta("f" * 12), Finish(reason="stop")],
            [TextDelta("h" * 12), Finish(reason="stop")],
        ],
        summaries=["SUMMARY-1", "SUMMARY-2"],
    )
    user, agent, manager = await _setup(
        session_factory, llm, tmp_path, registry=ToolRegistry(), compaction_profile=_TINY_PROFILE
    )
    session_id, _r1, _ = await _run_and_wait(manager, session_factory, user, agent, None, "a" * 12)
    session_id, _r2, _ = await _run_and_wait(manager, session_factory, user, agent, session_id, "c" * 12)
    session_id, _r3, events3 = await _run_and_wait(manager, session_factory, user, agent, session_id, "e" * 12)

    assert [type(e).__name__ for _seq, e in events3] == [
        "CompactionStartEvent", "CompactionEndEvent", "TextDeltaEvent", "DoneEvent",
    ]
    third = llm.requests[2]
    assert "SUMMARY-1" in third[0]["content"] and "不要把它当作新的用户请求" in third[0]["content"]
    assert [m["content"] for m in third[1:]] == ["c" * 12, "d" * 12, "e" * 12]
    first_summary_prompt = llm.summary_requests[0][1]["content"]
    assert "a" * 12 in first_summary_prompt and "c" * 12 not in first_summary_prompt

    session_id, _r4, _ = await _run_and_wait(manager, session_factory, user, agent, session_id, "g" * 12)
    second_summary_prompt = llm.summary_requests[1][1]["content"]
    assert "<previous-summary>" in second_summary_prompt and "SUMMARY-1" in second_summary_prompt
    assert "c" * 12 in second_summary_prompt and "a" * 12 not in second_summary_prompt
    fourth = llm.requests[3]
    assert "SUMMARY-2" in fourth[0]["content"]
    assert [m["content"] for m in fourth[1:]] == ["e" * 12, "f" * 12, "g" * 12]

    async with session_factory() as s:
        rows = await msg_store.list_session_messages(s, session_id)
        first = await comp_store.latest_compaction(s, session_id)
    assert len(rows) == 8 and [r.seq for r in rows] == list(range(1, 9))
    assert first.boundary_seq == 4


# 单 run 内工具结果膨胀:第二轮请求前触发压缩,保留段中 tool call 与结果成对不拆
async def test_compaction_inside_single_run_keeps_tool_pair(session_factory, tmp_path):
    registry = ToolRegistry()
    registry.register(Tool(
        name="big", description="big result",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda args: "x" * 200, execution_mode="parallel",
    ))
    llm = CompactionLLM(
        turns=[
            [ToolCallDelta(index=0, id="c1", name="big", args_fragment="{}"), Finish(reason="tool_calls")],
            [TextDelta("done"), Finish(reason="stop")],
        ],
        summaries=["SUMMARY"],
    )
    profile = CompactionProfile(context_window=100, reserve_tokens=20, keep_recent_tokens=10)
    user, agent, manager = await _setup(session_factory, llm, tmp_path, registry=registry, compaction_profile=profile)
    session_id, run_id, _events = await _run_and_wait(manager, session_factory, user, agent, None, "q")
    second = llm.requests[1]
    assert "SUMMARY" in second[0]["content"]
    assert [m["role"] for m in second[1:]] == ["assistant", "tool"]
    assert second[1]["tool_calls"][0]["id"] == "c1" and second[2]["tool_call_id"] == "c1"
    async with session_factory() as s:
        latest = await comp_store.latest_compaction(s, session_id)
    assert latest.boundary_seq == 1


# 摘要被 length 截断:run 标 failed 且含 compaction failed,不写检查点,原始消息不变
async def test_compaction_summary_length_fails_run_without_checkpoint(session_factory, tmp_path):
    llm = CompactionLLM(
        turns=[
            [TextDelta("b" * 12), Finish(reason="stop")],
            [TextDelta("d" * 12), Finish(reason="stop")],
        ],
        summaries=["partial"], summary_finish="length",
    )
    user, agent, manager = await _setup(
        session_factory, llm, tmp_path, registry=ToolRegistry(), compaction_profile=_TINY_PROFILE
    )
    session_id, _r1, _ = await _run_and_wait(manager, session_factory, user, agent, None, "a" * 12)
    session_id, _r2, _ = await _run_and_wait(manager, session_factory, user, agent, session_id, "c" * 12)
    session_id, run3 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="e" * 12)
    events = await _collect(manager.subscribe(run3, 0))
    assert type(events[-1][1]).__name__ == "ErrorEvent"
    run = await _wait_status(session_factory, run3, "failed")
    assert "compaction failed" in (run.error or "")
    async with session_factory() as s:
        assert await comp_store.latest_compaction(s, session_id) is None
        rows = await msg_store.list_session_messages(s, session_id)
    assert len(rows) == 5  # 第三轮 user 已落库,其后不再产生消息


# 不同 session 并行启动:第一个卡在 ensure 时,第二个能进入 ensure 并完成启动;放行后两者都成功且 session 不同,锁表清空
# 执行期用 GatedLLM 错开落库:内存库单连接不支持两个 run 后台并发写,本用例只验证启动期并行
async def test_start_run_different_sessions_run_in_parallel(session_factory, tmp_path):
    llm = GatedLLM()
    gated = GatedSandboxManager(str(tmp_path / "mounts"))
    user, agent, manager = await _setup(session_factory, llm, tmp_path, sandbox_manager=gated)
    gated.arm()
    first = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1"))
    await asyncio.wait_for(gated.first_entered.wait(), timeout=2)
    second = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q2"))
    session2, run2 = await asyncio.wait_for(second, timeout=2)
    assert not first.done()
    gated.release_first.set()
    session1, run1 = await asyncio.wait_for(first, timeout=2)
    assert session1 != session2
    assert set(gated.calls) == {session1, session2}
    assert manager._start_locks == {} and manager._start_lock_refs == {}
    assert await manager.cancel(user_id=user.id, run_id=run1) == "cancelled"
    llm.gate.set()
    await _collect(manager.subscribe(run2, 0))
    await _wait_status(session_factory, run2)


# 同 session 串行启动:第一个卡在 ensure 时第二个不进 ensure;放行后第一个成功、第二个得 RunConflict,ensure 只调用一次,锁表清空
async def test_start_run_same_session_serializes_on_ensure(session_factory, tmp_path):
    llm = GatedLLM()
    gated = GatedSandboxManager(str(tmp_path / "mounts"))
    user, agent, manager = await _setup(session_factory, llm, tmp_path, sandbox_manager=gated)
    session_id, run0 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q0")
    llm.gate.set()
    await _collect(manager.subscribe(run0, 0))
    await _wait_status(session_factory, run0)
    llm.gate.clear()
    gated.calls.clear()
    gated.arm()
    first = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q1"))
    await asyncio.wait_for(gated.first_entered.wait(), timeout=2)
    second = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2"))
    await asyncio.sleep(0.1)
    assert gated.calls == [session_id] and not second.done()
    gated.release_first.set()
    _, run1 = await asyncio.wait_for(first, timeout=2)
    with pytest.raises(RunConflict):
        await asyncio.wait_for(second, timeout=2)
    assert gated.calls == [session_id]
    assert manager._start_locks == {} and manager._start_lock_refs == {}
    assert await manager.cancel(user_id=user.id, run_id=run1) == "cancelled"


# 同 session 失败接手:第一个 ensure 抛错得 RunSetupFailed,等待中的第二个随后拿到锁完整重试并成功,锁表清空
async def test_start_run_same_session_waiter_retries_after_setup_failure(session_factory, tmp_path):
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")], [TextDelta("hi"), Finish(reason="stop")]])
    gated = GatedSandboxManager(str(tmp_path / "mounts"))
    user, agent, manager = await _setup(session_factory, llm, tmp_path, sandbox_manager=gated)
    session_id, run0 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q0")
    await _collect(manager.subscribe(run0, 0))
    await _wait_status(session_factory, run0)
    gated.calls.clear()
    gated.arm(fail_first=True)
    first = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q1"))
    await asyncio.wait_for(gated.first_entered.wait(), timeout=2)
    second = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2"))
    await asyncio.sleep(0.1)
    assert gated.calls == [session_id] and not second.done()
    gated.release_first.set()
    with pytest.raises(RunSetupFailed):
        await asyncio.wait_for(first, timeout=2)
    session2, run2 = await asyncio.wait_for(second, timeout=2)
    assert session2 == session_id
    assert gated.calls == [session_id, session_id]
    await _collect(manager.subscribe(run2, 0))
    await _wait_status(session_factory, run2)
    assert manager._start_locks == {} and manager._start_lock_refs == {}


# 等锁时被取消:引用归还但不误删仍被持有者占用的锁;持有者完成后锁表清空
async def test_start_run_waiter_cancelled_releases_lock_ref(session_factory, tmp_path):
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")], [TextDelta("hi"), Finish(reason="stop")]])
    gated = GatedSandboxManager(str(tmp_path / "mounts"))
    user, agent, manager = await _setup(session_factory, llm, tmp_path, sandbox_manager=gated)
    session_id, run0 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q0")
    await _collect(manager.subscribe(run0, 0))
    await _wait_status(session_factory, run0)
    gated.calls.clear()
    gated.arm()
    first = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q1"))
    await asyncio.wait_for(gated.first_entered.wait(), timeout=2)
    second = asyncio.create_task(manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2"))
    await asyncio.sleep(0.1)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    assert manager._start_lock_refs == {session_id: 1} and session_id in manager._start_locks
    gated.release_first.set()
    _, run1 = await asyncio.wait_for(first, timeout=2)
    await _collect(manager.subscribe(run1, 0))
    await _wait_status(session_factory, run1)
    assert manager._start_locks == {} and manager._start_lock_refs == {}


# 同进程 Sandbox(含 Mock)与 Local Session 共存互不干扰;Local 不写 sandbox_bindings / session_skill_states
async def test_sandbox_and_local_coexist_in_same_runner(session_factory, tmp_path):
    import os
    from server.db import sandboxes as sandbox_store

    project = tmp_path / "my-project"
    project.mkdir()
    (project / "hello.txt").write_text("from-local", encoding="utf-8")

    llm = FakeLLM([
        [TextDelta("sbx ok"), Finish(reason="stop")],
        [
            ToolCallDelta(index=0, id="c1", name="read", args_fragment='{"path":"hello.txt"}'),
            Finish(reason="tool_calls"),
        ],
        [TextDelta("local ok"), Finish(reason="stop")],
    ])
    async with session_factory() as s:
        user = await user_store.create_user(s, "coexist-user", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
        await agent_store.replace_local_dirs(s, agent.id, [os.path.realpath(str(project))])

    manager = RunManager(
        session_factory=session_factory,
        llm=llm,
        registry=None,
        workspace_root=str(tmp_path),
        model="test-model",
    )

    sbx_sid, sbx_rid = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="in sbx")
    await _collect(manager.subscribe(sbx_rid, 0))
    await _wait_status(session_factory, sbx_rid)

    loc_sid, loc_rid = await manager.start_run(
        user_id=user.id, agent_id=agent.id, session_id=None, content="in local",
        mode="local", workspace_dir=str(project),
    )
    await _collect(manager.subscribe(loc_rid, 0))
    await _wait_status(session_factory, loc_rid)

    async with session_factory() as s:
        assert await sandbox_store.get_binding(s, sbx_sid) is not None
        assert await sandbox_store.get_binding(s, loc_sid) is None
        assert await sandbox_store.get_skill_state(s, loc_sid) is None
        loc_sess = await store.get_owned_session(s, user.id, loc_sid)
        assert loc_sess.mode == "local" and loc_sess.workspace_dir == os.path.realpath(str(project))
    # Local run 读到了本地项目里的 hello.txt
    assert any("from-local" in str(m.get("content", "")) for m in llm.requests[-1])


# Local 模式只读 <cwd>/AGENTS.md(不碰对象存储、运行中修改不回写),缺失时不报错;双根 skills 项目覆盖 home;允许多 Session 同目录
async def test_local_run_agents_md_readonly_skills_and_shared_dir(session_factory, tmp_path, monkeypatch):
    import os
    from server.storage.local import LocalObjectStorage

    project = tmp_path / "proj"
    project.mkdir()
    (project / "AGENTS.md").write_text("# local rules", encoding="utf-8")
    fake_home = tmp_path / "home"
    (project / ".agents" / "skills" / "dup").mkdir(parents=True)
    (project / ".agents" / "skills" / "dup" / "SKILL.md").write_text("---\nname: dup\ndescription: from-proj\n---\nP")
    (fake_home / ".agents" / "skills" / "dup").mkdir(parents=True)
    (fake_home / ".agents" / "skills" / "dup" / "SKILL.md").write_text("---\nname: dup\ndescription: from-home\n---\nH")
    (fake_home / ".agents" / "skills" / "home-skill").mkdir(parents=True)
    (fake_home / ".agents" / "skills" / "home-skill" / "SKILL.md").write_text("---\nname: home-skill\ndescription: home-desc\n---\nU")
    monkeypatch.setenv("HOME", str(fake_home))

    storage = LocalObjectStorage(tmp_path / "obj")
    llm = FakeLLM([
        [
            ToolCallDelta(index=0, id="c0", name="read", args_fragment='{"path":"AGENTS.md"}'),
            Finish(reason="tool_calls"),
        ],
        [
            ToolCallDelta(index=0, id="c1", name="write", args_fragment='{"path":"AGENTS.md","content":"# edited"}'),
            Finish(reason="tool_calls"),
        ],
        [TextDelta("done1"), Finish(reason="stop")],
        [TextDelta("done2"), Finish(reason="stop")],
    ])
    async with session_factory() as s:
        user = await user_store.create_user(s, "local-user", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot", agents_md_hash="remote-should-not-touch")
        await agent_store.replace_local_dirs(s, agent.id, [os.path.realpath(str(project))])

    manager = RunManager(
        session_factory=session_factory, llm=llm, registry=None,
        workspace_root=str(tmp_path), model="test-model", storage=storage,
    )
    sid1, rid1 = await manager.start_run(
        user_id=user.id, agent_id=agent.id, session_id=None, content="edit",
        mode="local", workspace_dir=str(project),
    )
    await _collect(manager.subscribe(rid1, 0))
    await _wait_status(session_factory, rid1)

    # system prompt 含项目 AGENTS.md 与双根 skills(项目覆盖 home)
    sys_content = llm.requests[0][0]["content"]
    assert "# local rules" in sys_content
    assert "from-proj" in sys_content and "from-home" not in sys_content
    assert "home-skill" in sys_content
    # run 结束不回写对象存储,DB agents_md_hash 保持原样
    async with session_factory() as s:
        refreshed = await agent_store.get_agent(s, agent.id)
    assert refreshed.agents_md_hash == "remote-should-not-touch"
    assert not list((tmp_path / "obj").rglob("*"))

    # 删除 AGENTS.md 后同目录再建第二个 Local Session:不报错且允许共享目录
    (project / "AGENTS.md").unlink()
    sid2, rid2 = await manager.start_run(
        user_id=user.id, agent_id=agent.id, session_id=None, content="second",
        mode="local", workspace_dir=str(project),
    )
    await _collect(manager.subscribe(rid2, 0))
    await _wait_status(session_factory, rid2)
    assert sid1 != sid2


# Local Session 续聊时项目目录已被删除 → RunSetupFailed(路由转 503)
async def test_local_run_missing_directory_raises_setup_failed(session_factory, tmp_path):
    import os
    import shutil

    project = tmp_path / "gone-soon"
    project.mkdir()
    llm = FakeLLM([[TextDelta("ok"), Finish(reason="stop")]])
    async with session_factory() as s:
        user = await user_store.create_user(s, "gone-user", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
        await agent_store.replace_local_dirs(s, agent.id, [os.path.realpath(str(project))])

    manager = RunManager(
        session_factory=session_factory, llm=llm, registry=None,
        workspace_root=str(tmp_path), model="test-model",
    )
    sid, rid = await manager.start_run(
        user_id=user.id, agent_id=agent.id, session_id=None, content="hi",
        mode="local", workspace_dir=str(project),
    )
    await _collect(manager.subscribe(rid, 0))
    await _wait_status(session_factory, rid)

    shutil.rmtree(project)
    with pytest.raises(RunSetupFailed):
        await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=sid, content="again")


# 并发多次 cancel(含收尾期间二次到达)不打断 _finish_and_publish:全返回 cancelled、落库并广播终局且清注册表
async def test_concurrent_cancel_does_not_leave_zombie_running(session_factory, tmp_path, monkeypatch):
    from server.agent import runner as runner_mod

    sync_entered = asyncio.Event()
    release_sync = asyncio.Event()

    async def slow_sync_up(*args, **kwargs):
        sync_entered.set()
        await release_sync.wait()
        return ""

    monkeypatch.setattr(runner_mod, "sync_agents_md_up", slow_sync_up)

    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    sub = manager.subscribe(run_id, 0)
    await anext(sub)

    c1 = asyncio.create_task(manager.cancel(user_id=user.id, run_id=run_id))
    await sync_entered.wait()  # 第 1 次 cancel 已进入 _finish_and_publish
    c2 = asyncio.create_task(manager.cancel(user_id=user.id, run_id=run_id))
    c3 = asyncio.create_task(manager.cancel(user_id=user.id, run_id=run_id))
    await asyncio.sleep(0)
    release_sync.set()

    statuses = await asyncio.gather(c1, c2, c3)
    assert statuses == ["cancelled", "cancelled", "cancelled"]
    assert run_id not in manager._runs
    assert session_id not in manager._active_by_session
    tail = await _collect(sub)
    assert [type(ev).__name__ for _, ev in tail] == ["CancelledEvent"]
    async with session_factory() as s:
        run = await store.get_run(s, run_id)
    assert run is not None and run.status == "cancelled"


# cancel 调用方中途断开(被取消)时 shield 保护收尾不被打断,run 仍正常落 cancelled 并广播终局
async def test_cancel_caller_disconnect_does_not_abort_finish(session_factory, tmp_path, monkeypatch):
    from server.agent import runner as runner_mod

    sync_entered = asyncio.Event()
    release_sync = asyncio.Event()

    async def slow_sync_up(*args, **kwargs):
        sync_entered.set()
        await release_sync.wait()
        return ""

    monkeypatch.setattr(runner_mod, "sync_agents_md_up", slow_sync_up)

    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    _, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    sub = manager.subscribe(run_id, 0)
    await anext(sub)

    caller = asyncio.create_task(manager.cancel(user_id=user.id, run_id=run_id))
    await sync_entered.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    release_sync.set()
    tail = await _collect(sub)
    assert [type(ev).__name__ for _, ev in tail] == ["CancelledEvent"]
    run = await _wait_status(session_factory, run_id, "cancelled")
    assert run.status == "cancelled" and run_id not in manager._runs


# start_run 后立刻 cancel(甚至在 _execute 进入 try 之前)仍兜底落 cancelled,不残留僵尸 RunState
async def test_immediate_cancel_before_execute_starts(session_factory, tmp_path):
    llm = GatedLLM()
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    status = await manager.cancel(user_id=user.id, run_id=run_id)
    assert status == "cancelled"
    assert run_id not in manager._runs
    assert session_id not in manager._active_by_session
    async with session_factory() as s:
        run = await store.get_run(s, run_id)
    assert run is not None and run.status == "cancelled"


# delete_session 撞上 start_run 正在 _prepare_workspace:按 session_id 互斥等待后取消新 run 并删净,不留孤儿记录
async def test_delete_session_waits_for_inflight_start_run_no_orphans(session_factory, tmp_path):
    sandbox = GatedSandboxManager(str(tmp_path / "sbx"))
    llm = FakeLLM([[TextDelta("r1"), Finish(reason="stop")]])
    async with session_factory() as s:
        user = await user_store.create_user(s, "del-race-u", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
    manager = RunManager(
        session_factory=session_factory, llm=llm, registry=default_registry(str(tmp_path)),
        workspace_root=str(tmp_path), model="test-model", sandbox_manager=sandbox,
    )
    sid, rid1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="first")
    await _collect(manager.subscribe(rid1, 0))
    await _wait_status(session_factory, rid1)

    # 第二轮 start_run 卡在 ensure(尚未写 DB runs 表),此时并发 delete_session
    manager._llm = GatedLLM()
    sandbox.arm()
    start_task = asyncio.create_task(
        manager.start_run(user_id=user.id, agent_id=agent.id, session_id=sid, content="second")
    )
    await sandbox.first_entered.wait()
    del_task = asyncio.create_task(manager.delete_session(user.id, sid))
    await asyncio.sleep(0)
    assert not del_task.done()  # 必须被 _start_locks 挡住,不能抢先删表

    sandbox.release_first.set()
    _, rid2 = await start_task
    await asyncio.wait_for(del_task, timeout=3.0)

    assert rid2 not in manager._runs
    assert sid not in manager._active_by_session
    async with session_factory() as s:
        assert await store.get_owned_session(s, user.id, sid) is None
        assert await store.list_runs(s, sid) == []
        assert await msg_store.list_session_messages(s, sid) == []


@pytest.mark.parametrize("failures", [1, 3])
# 唤醒投递遇死锁应重读重试且只投递一次;连续失败时停止重试、记录异常并保留回执
async def test_wakeup_retries_transient_lock_conflict(session_factory, tmp_path, monkeypatch, caplog, failures):
    from sqlalchemy.exc import OperationalError

    from server.agent.tasks import BackgroundTaskManager
    from server.db import tasks as task_store

    user, agent, manager = await _setup(session_factory, FakeLLM([[TextDelta("ok"), Finish("stop")]]), tmp_path)
    async with session_factory() as s:
        sess, run = await store.create_session_and_run(s, user.id, agent.id, "t", "q", [])
        await store.finish_run(s, run.id, "completed")
        task = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c", tool_name="bash", args={},
        )
        await task_store.finish_task(s, task.id, status="completed", result="ok")

    deliver = task_store.stage_mark_delivered
    attempts = 0

    async def flaky_delivery(*args):
        nonlocal attempts
        attempts += 1
        if attempts <= failures:
            raise OperationalError("delivery", {}, Exception(1213, "deadlock"))
        return await deliver(*args)

    monkeypatch.setattr(task_store, "stage_mark_delivered", flaky_delivery)
    tm = BackgroundTaskManager(session_factory, wakeup_fn=manager.start_wakeup_run)
    await tm.on_session_idle(sess.id)
    async with session_factory() as s:
        runs = await store.list_runs(s, sess.id)
        saved = await task_store.get_task(s, task.id)
    if failures == 1:
        assert attempts == 2 and len(runs) == 2
        assert saved.wakeup_run_id == runs[-1].id
        await _collect(manager.subscribe(runs[-1].id))
    else:
        assert attempts == 3 and len(runs) == 1
        assert not saved.notice_delivered
        assert "wakeup run failed" in caplog.text


# delete_session 持锁期间后台任务恰好正常完成:抑制唤醒避免 AB-BA 死锁,且不残留活跃 run/任务
async def test_delete_session_while_bg_task_finishing_does_not_deadlock(session_factory, tmp_path, monkeypatch):
    from server.agent.tasks import BackgroundTaskManager
    from server.db import tasks as task_store

    tm = BackgroundTaskManager(session_factory=session_factory)
    llm = FakeLLM([[TextDelta("r1"), Finish(reason="stop")], [TextDelta("wake"), Finish(reason="stop")]])
    async with session_factory() as s:
        user = await user_store.create_user(s, "del-bg-u", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
    manager = RunManager(
        session_factory=session_factory, llm=llm, registry=default_registry(str(tmp_path)),
        workspace_root=str(tmp_path), model="test-model", task_manager=tm,
    )
    sid, rid1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="first")
    await _collect(manager.subscribe(rid1, 0))
    await _wait_status(session_factory, rid1)

    # 让后台任务的 coro_task 正常完成,但把 watcher 卡在 finish_task 写库阶段(仍在 _live 中)
    in_finish = asyncio.Event()
    release_finish = asyncio.Event()
    orig_finish = task_store.finish_task

    async def slow_finish_task(*args, **kwargs):
        in_finish.set()
        await release_finish.wait()
        return await orig_finish(*args, **kwargs)

    monkeypatch.setattr(task_store, "finish_task", slow_finish_task)

    async def quick_job():
        return {"ok": True}

    await tm.adopt(
        coro_task=asyncio.create_task(quick_job()),
        session_id=sid, user_id=user.id, agent_id=agent.id,
        origin_run_id=rid1, tool_call_id="c1", tool_name="bash", args={"command": "echo hi"},
    )
    await in_finish.wait()

    del_task = asyncio.create_task(manager.delete_session(user.id, sid))
    await asyncio.sleep(0)
    release_finish.set()
    await asyncio.wait_for(del_task, timeout=3.0)

    assert tm._live == {}
    assert manager._runs == {}
    assert manager._active_by_session == {}
    async with session_factory() as s:
        assert await store.get_owned_session(s, user.id, sid) is None
        assert await store.list_runs(s, sid) == []
        assert await task_store.list_session_tasks(s, sid) == []


# 并发两次 delete_session 按 session_id 串行:一次成功、一次抛 RunNotFound(路由转 404)
async def test_concurrent_delete_session_second_raises_not_found(session_factory, tmp_path):
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    sid, rid = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q")
    await _collect(manager.subscribe(rid, 0))
    await _wait_status(session_factory, rid)

    results = await asyncio.gather(
        manager.delete_session(user.id, sid),
        manager.delete_session(user.id, sid),
        return_exceptions=True,
    )
    assert results.count(None) == 1
    assert sum(isinstance(r, RunNotFound) for r in results) == 1


# 场景:build_registry 在落库前组装,组装抛错时 DB 不写入僵尸 running 行,后续发消息不报 409
async def test_start_run_build_registry_failure_leaves_no_zombie_run(session_factory, tmp_path, monkeypatch):
    from server.agent import runner as runner_mod

    llm = FakeLLM([[TextDelta("ok"), Finish(reason="stop")]])
    user, agent, _ = await _setup(session_factory, llm, tmp_path)
    # 生产路径(registry=None)会走 build_registry
    manager = RunManager(session_factory, llm, workspace_root=str(tmp_path))

    # 先建一个已完成会话,便于观察在已有会话上建 run 失败时是否留僵尸行
    sid, rid1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="first")
    await _collect(manager.subscribe(rid1, 0))
    await _wait_status(session_factory, rid1)

    def boom(*_args, **_kwargs):
        raise RuntimeError("registry broken")

    monkeypatch.setattr(runner_mod, "build_registry", boom)
    with pytest.raises(RuntimeError, match="registry broken"):
        await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=sid, content="second")

    async with session_factory() as s:
        assert await store.has_running_run(s, sid) is False
        assert len(await store.list_runs(s, sid)) == 1


# 场景:commit 之后、注册 _runs 之前若发生异常或取消,补偿把该 run 翻为 failed,不锁死会话
async def test_start_run_registration_failure_marks_committed_run_failed(session_factory, tmp_path, monkeypatch):
    llm = FakeLLM([
        [TextDelta("first"), Finish(reason="stop")],
        [TextDelta("recovered"), Finish(reason="stop")],
    ])
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    sid, rid1 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="q1")
    await _collect(manager.subscribe(rid1, 0))
    await _wait_status(session_factory, rid1)

    orig_register = manager._register_and_launch

    def fail_once(**_kwargs):
        raise asyncio.CancelledError("aborted before register")

    monkeypatch.setattr(manager, "_register_and_launch", fail_once)
    with pytest.raises(asyncio.CancelledError):
        await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=sid, content="q2")

    async with session_factory() as s:
        assert await store.has_running_run(s, sid) is False
        runs = await store.list_runs(s, sid)
        assert len(runs) == 2 and runs[-1].status == "failed"

    # 会话未锁死,恢复后可正常启动新 run
    monkeypatch.setattr(manager, "_register_and_launch", orig_register)
    _, rid3 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=sid, content="q3")
    await _collect(manager.subscribe(rid3, 0))
    assert (await _wait_status(session_factory, rid3)).status == "completed"


# 没有句柄和属主不能判定为僵尸:取消提示重试,仅由 reaper 认定失联并解锁会话
async def test_cancel_does_not_finish_ownerless_run(session_factory, tmp_path):
    llm = FakeLLM([[TextDelta("after"), Finish(reason="stop")]])
    user, agent, manager = await _setup(session_factory, llm, tmp_path)
    async with session_factory() as s:
        sess, zombie = await store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="z", prompt="stuck",
            initial_messages=[{"role": "user", "content": "stuck"}],
        )

    assert zombie.id not in manager._runs
    # 取消前会话因僵尸 running 行处于 409 冲突状态
    with pytest.raises(RunConflict):
        await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=sess.id, content="next")

    with pytest.raises(RunSetupFailed, match="重试"):
        await manager.cancel(user.id, zombie.id)
    async with session_factory() as s:
        row = await store.get_run(s, zombie.id)
        assert row is not None and row.status == "running"
        assert await store.interrupt_runs_by_ids(s, [zombie.id]) == 1

    # 解锁后同一会话可正常发起新 run
    _, rid2 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=sess.id, content="next")
    await _collect(manager.subscribe(rid2, 0))
    assert (await _wait_status(session_factory, rid2)).status == "completed"


# system_prefix 拼装日志:有内容时打印完整系统提示词(含 AGENTS.md 与 skills 段),为空时打印 <empty>
def test_system_prefix_logs_assembled_prompt(caplog):
    import logging
    from server.agent.run_start import PreparedWorkspace
    from server.skills.loader import Skill, SkillCatalog

    catalog = SkillCatalog([Skill(name="demo", description="Demo skill", body="body", root="/ws/.agents/skills/demo")])
    with caplog.at_level(logging.INFO, logger="server.agent.run_start"):
        PreparedWorkspace(workspace=None, catalog=catalog, agents_md_text="# rules").system_prefix()
        PreparedWorkspace(workspace=None, catalog=SkillCatalog([]), agents_md_text="").system_prefix()

    msgs = [r.getMessage() for r in caplog.records if "assembled system prompt" in r.getMessage()]
    assert len(msgs) == 2
    assert "# rules" in msgs[0] and "- demo: Demo skill" in msgs[0]
    assert "<empty>" in msgs[1]

