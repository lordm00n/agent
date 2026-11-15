"""agent/hooks.py 测试:注册校验、串行分发、fail-open/超时、add_context 位置与只读视图。"""

import asyncio

import pytest

from server.agent.context import system_message, user_message
from server.agent.hooks import (
    BeforeSessionStartContext,
    ContextPosition,
    HookEvent,
    HookRegistry,
    RunDoneContext,
)


def _before_ctx(messages):
    return BeforeSessionStartContext(
        user_id="u1", agent_id="a1", session_id="s1", prompt="q", messages=messages
    )


# 注册非法 event / 非 async handler 在 on() 当场 TypeError,不拖到分发时
def test_on_rejects_invalid_event_and_handler():
    registry = HookRegistry()
    with pytest.raises(TypeError):
        registry.on("before_session_start", lambda ctx: None)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        registry.on(HookEvent.BEFORE_SESSION_START, lambda ctx: None)  # 非 async


# 同事件按注册序串行:后者能看到前者的 add_context 结果;注销后不再分发
async def test_handlers_run_in_order_and_see_prior_additions():
    registry = HookRegistry()
    seen = []

    async def first(ctx):
        seen.append("first")
        ctx.add_context("背景一")

    async def second(ctx):
        seen.append([m.get("content") for m in ctx.messages])
        ctx.add_context("背景二")

    off_first = registry.on(HookEvent.BEFORE_SESSION_START, first)
    registry.on(HookEvent.BEFORE_SESSION_START, second)
    messages = [user_message("q")]
    await registry.emit(HookEvent.BEFORE_SESSION_START, _before_ctx(messages))
    assert seen[0] == "first"
    assert "背景一" in seen[1]
    assert [m["content"] for m in messages] == ["背景一", "背景二", "q"]

    off_first()
    seen.clear()
    messages2 = [user_message("q2")]
    await registry.emit(HookEvent.BEFORE_SESSION_START, _before_ctx(messages2))
    assert seen and seen[0] != "first"  # 只剩 second 跑


# handler 抛异常只跳过它,其余 handler 照常,emit 永不抛
async def test_handler_exception_is_fail_open(caplog):
    registry = HookRegistry()
    ran = []

    async def bad(ctx):
        raise RuntimeError("handler boom")

    async def good(ctx):
        ran.append(True)

    registry.on(HookEvent.RUN_DONE, bad)
    registry.on(HookEvent.RUN_DONE, good)
    ctx = RunDoneContext(
        user_id="u1", agent_id="a1", session_id="s1", run_id="r1",
        status="completed", error=None, prompt="q", messages=[user_message("q")],
    )
    await registry.emit(HookEvent.RUN_DONE, ctx)
    assert ran == [True]


# 超时与异常同等处理:超时前已 add_context 的内容保留,后续 handler 照常
async def test_handler_timeout_keeps_prior_additions_and_continues():
    registry = HookRegistry()
    ran = []

    async def slow(ctx):
        ctx.add_context("已添加")
        await asyncio.sleep(10)

    async def good(ctx):
        ran.append(True)

    registry.on(HookEvent.BEFORE_SESSION_START, slow, timeout=0.05)
    registry.on(HookEvent.BEFORE_SESSION_START, good)
    messages = [user_message("q")]
    await registry.emit(HookEvent.BEFORE_SESSION_START, _before_ctx(messages))
    assert [m["content"] for m in messages] == ["已添加", "q"]
    assert ran == [True]


# CancelledError 不吞:emit 被取消时向上传播,不被 fail-open 掩盖
async def test_emit_does_not_swallow_cancellation():
    registry = HookRegistry()

    async def slow(ctx):
        await asyncio.sleep(10)

    registry.on(HookEvent.BEFORE_SESSION_START, slow)
    task = asyncio.create_task(
        registry.emit(HookEvent.BEFORE_SESSION_START, _before_ctx([user_message("q")]))
    )
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# add_context 落点:BEFORE_USER/AFTER_USER 锚定首条 user,同锚点多次保序,system 与 user 原文不变
def test_add_context_positions_and_order():
    messages = [system_message("sys"), user_message("q")]
    ctx = _before_ctx(messages)
    ctx.add_context("前一")
    ctx.add_context("前二")
    ctx.add_context("后一", position=ContextPosition.AFTER_USER)
    ctx.add_context("后二", position=ContextPosition.AFTER_USER)
    assert messages == [
        {"role": "system", "content": "sys"},
        {"role": "user", "subtype": "context", "content": "前一"},
        {"role": "user", "subtype": "context", "content": "前二"},
        {"role": "user", "content": "q"},
        {"role": "user", "subtype": "context", "content": "后一"},
        {"role": "user", "subtype": "context", "content": "后二"},
    ]


# add_context 内容必须非空 str,否则当场 ValueError 且不改列表
def test_add_context_rejects_empty_content():
    messages = [user_message("q")]
    ctx = _before_ctx(messages)
    for bad in ("", None, 123):
        with pytest.raises(ValueError):
            ctx.add_context(bad)  # type: ignore[arg-type]
    assert messages == [{"role": "user", "content": "q"}]


# 只读视图:改返回的快照(dict 浅拷贝)不影响真实列表;无 system 时视图只有 user,handler 须容忍
def test_messages_view_is_readonly_snapshot():
    messages = [user_message("q")]
    ctx = _before_ctx(messages)
    view = ctx.messages
    assert isinstance(view, tuple)
    view[0]["content"] = "被改"
    assert messages[0]["content"] == "q"
    assert [m["role"] for m in ctx.messages] == ["user"]


# run_done 快照:构造时浅拷贝,改 ctx 里的 dict 不影响结束时原列表
def test_run_done_messages_snapshot_is_copied():
    original = [user_message("q")]
    ctx = RunDoneContext(
        user_id="u1", agent_id="a1", session_id="s1", run_id="r1",
        status="failed", error="boom", prompt="q", messages=original,
    )
    ctx.messages[0]["content"] = "被改"
    assert original[0]["content"] == "q"
    assert isinstance(ctx.messages, tuple)
