"""agent/runner.py 测试:后台执行、事件编号/重放、断开不影响、cancel 与终局落库。"""

import asyncio

import pytest

from server.agent.runner import RunConflict, RunManager, RunNotFound, derive_title
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import sessions as store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta
from server.tools.builtin import default_registry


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


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch, tmp_path):
    """HOME 指向空目录:隔离 user root ~/.agents/skills,不受本机真实 skill 干扰。"""
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))


async def _setup(session_factory, llm, tmp_path, system_prompt=""):
    async with session_factory() as s:
        user = await user_store.create_user(s, "runner-user", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot", system_prompt=system_prompt)
    manager = RunManager(
        session_factory=session_factory, llm=llm,
        registry=default_registry("/tmp"), workspace_root=str(tmp_path),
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
    user, agent, manager = await _setup(session_factory, llm, tmp_path, system_prompt="you write")
    session_id, run_id = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=None, content="hello world foo")
    events = await _collect(manager.subscribe(run_id, 0))
    assert [(seq, e.type if hasattr(e, "type") else type(e).__name__) for seq, e in events]
    assert [seq for seq, _ in events] == [1, 2]
    assert events[0][1].content == "hi" and type(events[1][1]).__name__ == "DoneEvent"
    run = await _wait_status(session_factory, run_id)
    assert run.messages == [
        {"role": "user", "content": "hello world foo"},
        {"role": "assistant", "content": "hi"},
    ]
    async with session_factory() as s:
        sess = await store.get_owned_session(s, user.id, session_id)
    assert sess.title == "hello worl"
    assert llm.requests[0][0] == {"role": "system", "content": "you write"}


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
    assert run.messages is None
    events = await _collect(manager.subscribe(run_id, after_seq=1))
    assert len(events) == 1 and type(events[0][1]).__name__ == "CancelledEvent"
    await agen.aclose()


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


# LLM 异常 → run 落 failed 且不进后续上下文(messages 为空)
async def test_failed_run_not_in_context(session_factory, tmp_path):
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
    assert run.messages is None and "boom" in (run.error or "")
    _, run2 = await manager.start_run(user_id=user.id, agent_id=agent.id, session_id=session_id, content="q2")
    await _collect(manager.subscribe(run2, 0))
    assert llm.requests[1] == [{"role": "user", "content": "q2"}]
