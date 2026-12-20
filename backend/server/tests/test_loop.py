"""agent loop 核心测试:用 FakeLLM 驱动,不依赖真实 API。"""

import asyncio
from contextlib import aclosing
import json

import pytest

from server.agent.context import ToolCall
from server.agent.events import DoneEvent, ErrorEvent, TextDeltaEvent, ToolEndEvent, ToolStartEvent
from server.agent.loop import agent_loop
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.tools.registry import Tool, ToolRegistry


def _ping_registry() -> ToolRegistry:
    """最小测试注册表:一个无状态 ping 工具,解耦 loop 测试与内置工具清单。"""
    reg = ToolRegistry()
    reg.register(
        Tool(
            name="ping",
            description="ping",
            parameters={"type": "object", "properties": {}, "required": []},
            fn=lambda args: "pong",
            execution_mode="parallel",
        )
    )
    return reg


class FakeLLM:
    """按脚本回放的假模型:每调用一次 stream 消耗一轮事件。

    同时记录每次调用收到的 messages 快照,供断言循环回填是否正确。
    """

    def __init__(self, turns: list[list]):
        self._turns = list(turns)
        self.requests = []  # [(messages 快照, tools)]

    async def stream(self, messages, tools):
        self.requests.append((list(messages), tools))
        for event in self._turns.pop(0):
            yield event


def _tool_call_events(call_id="call_1", name="ping", args="{}", finish="tool_calls"):
    """一轮标准的工具调用流:首分片带 id/name,后续分片是 arguments 片段。"""
    return [
        ToolCallDelta(index=0, id=call_id, name=name, args_fragment=""),
        ToolCallDelta(index=0, id=None, name=None, args_fragment=args),
        Finish(reason=finish),
    ]


async def _collect(gen):
    return [e async for e in gen]


# 场景 1:模型直接回答,没有工具调用 —— 只产出 text_delta + done,
# done 里带完整消息(客户端下次请求原样传回)
async def test_plain_text_round_trips():
    llm = FakeLLM([[TextDelta("你好"), Finish(reason="stop")]])
    messages = [{"role": "user", "content": "hi"}]
    events = await _collect(agent_loop(messages, llm, _ping_registry()))
    # DoneEvent 不再回传全量历史;历史就地累积在入参 messages 里
    assert events == [TextDeltaEvent(content="你好"), DoneEvent()]
    assert messages == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "你好"},
    ]


# 场景 2:完整工具回合 —— 第一轮工具调用(参数分片拼接),
# 第二轮模型拿到工具结果后给出最终回答
async def test_tool_call_round():
    llm = FakeLLM([
        _tool_call_events(),
        [TextDelta("pong"), Finish(reason="stop")],
    ])
    messages = [{"role": "user", "content": "ping"}]
    events = await _collect(agent_loop(messages, llm, _ping_registry()))

    kinds = [type(e) for e in events]
    assert kinds == [ToolStartEvent, ToolEndEvent, TextDeltaEvent, DoneEvent]
    # 工具开始事件携带解析后的参数
    assert events[0].name == "ping"
    assert events[0].args == {}
    # 工具结果事件携带执行输出
    assert "result" in events[1].result

    # 第二次请求的历史必须包含:assistant(带 tool_calls)+ tool result,
    # 否则 OpenAI API 会拒绝(缺 tool 消息)
    second_request = llm.requests[1][0]
    assert second_request[1]["role"] == "assistant"
    assert second_request[1]["tool_calls"][0]["function"]["name"] == "ping"
    assert second_request[2]["role"] == "tool"
    assert second_request[2]["tool_call_id"] == "call_1"

    # 最终历史共 4 条(就地累积在入参 messages 里)
    assert len(messages) == 4


# 场景 3:多个工具调用并行 —— 事件按模型给出的顺序回填
async def test_multiple_tool_calls():
    llm = FakeLLM([
        [
            ToolCallDelta(index=0, id="c1", name="ping", args_fragment=""),
            ToolCallDelta(index=1, id="c2", name="ping", args_fragment=""),
            Finish(reason="tool_calls"),
        ],
        [Finish(reason="stop")],
    ])
    messages = [{"role": "user", "content": "x"}]
    events = await _collect(agent_loop(messages, llm, _ping_registry()))
    starts = [e for e in events if isinstance(e, ToolStartEvent)]
    assert [s.id for s in starts] == ["c1", "c2"]
    # 两个 tool result 都进了历史,末尾是第二轮的最终 assistant 回复
    final = messages
    assert [m["role"] for m in final] == ["user", "assistant", "tool", "tool", "assistant"]


# 场景 4:参数 JSON 解析失败 —— 不炸循环,给模型回填 error 结果让它重试
async def test_invalid_tool_args_return_error():
    llm = FakeLLM([
        _tool_call_events(args="not-json"),
        [Finish(reason="stop")],
    ])
    events = await _collect(agent_loop([{"role": "user", "content": "x"}], llm, _ping_registry()))
    tool_end = events[1]
    assert "error" in tool_end.result
    # 模型第二次请求能看到该 error
    assert "error" in llm.requests[1][0][2]["content"]


# 场景 5:finish_reason=length(输出被 max_tokens 截断)——
# 该消息里的工具调用一律不执行,全部回填错误结果(pi #6285 的教训)
async def test_length_truncated_tool_calls_not_executed():
    llm = FakeLLM([
        _tool_call_events(finish="length"),
        [Finish(reason="stop")],
    ])
    events = await _collect(agent_loop([{"role": "user", "content": "x"}], llm, _ping_registry()))
    tool_end = events[1]
    # 工具结果是一条说明截断的 error,且模型在下一轮可以重试
    assert "truncated" in tool_end.result


# 场景 6:max turns 保险丝 —— 模型无限要工具时循环必须能终止
async def test_max_turns_fuse():
    endless = [_tool_call_events() for _ in range(100)]
    llm = FakeLLM(endless)
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, _ping_registry(), max_turns=3)
    )
    assert isinstance(events[-1], ErrorEvent)
    assert "max turns" in events[-1].message


# 场景 7:模型流中途抛异常(llm 层错误)—— 循环产出 error 事件终止,不吐半截 done
async def test_llm_error_yields_error_event():
    class ExplodingLLM:
        async def stream(self, messages, tools):
            yield TextDelta("par")
            raise RuntimeError("provider down")

    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], ExplodingLLM(), _ping_registry())
    )
    assert isinstance(events[-1], ErrorEvent)


# ---- 并发执行(场景 8-12)----


def _tracking_registry(specs: dict[str, tuple[str, float]]):
    """构造记录并发度的测试工具。specs: name → (execution_mode, sleep秒)。

    每个工具执行时 tracker["active"] +1,sleep 后 -1;tracker["max_active"]
    记录峰值 —— 串行执行时峰值恒为 1,真并发时为 2,以此断言执行方式
    (不依赖墙钟时间,避免 CI 抖动)。
    """
    tracker = {"active": 0, "max_active": 0}
    reg = ToolRegistry()
    for name, (mode, delay) in specs.items():
        async def fn(args, _name=name, _delay=delay):
            tracker["active"] += 1
            tracker["max_active"] = max(tracker["max_active"], tracker["active"])
            await asyncio.sleep(_delay)
            tracker["active"] -= 1
            return _name

        reg.register(Tool(
            name=name,
            description=name,
            parameters={"type": "object", "properties": {}, "required": []},
            fn=fn,
            execution_mode=mode,
        ))
    return reg, tracker


def _two_call_turn(name1="t1", name2="t2"):
    """一轮包含两个工具调用的模型流(index 0/1 各一个)。"""
    return [
        ToolCallDelta(index=0, id="c1", name=name1, args_fragment=""),
        ToolCallDelta(index=1, id="c2", name=name2, args_fragment=""),
        ToolCallDelta(index=0, id=None, name=None, args_fragment="{}"),
        ToolCallDelta(index=1, id=None, name=None, args_fragment="{}"),
        Finish(reason="tool_calls"),
    ]


# 场景 8:全 parallel 批 —— 并发执行(峰值并发度 2);
# ToolEnd 按完成顺序(c2 快先出),但历史中的 tool 消息仍按批内原始顺序 c1, c2
async def test_parallel_batch_runs_concurrently():
    reg, tracker = _tracking_registry({"t1": ("parallel", 0.1), "t2": ("parallel", 0.01)})
    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    messages = [{"role": "user", "content": "x"}]
    events = await _collect(agent_loop(messages, llm, reg))

    assert tracker["max_active"] == 2
    # ToolStart 按批内顺序全部先发出
    starts = [e for e in events if isinstance(e, ToolStartEvent)]
    assert [s.id for s in starts] == ["c1", "c2"]
    # ToolEnd 按完成顺序:t2 更快,先出 c2
    ends = [e for e in events if isinstance(e, ToolEndEvent)]
    assert [e.id for e in ends] == ["c2", "c1"]
    # 历史中的 tool 消息顺序与 tool_calls 一致(部分模型对顺序敏感)
    tool_msgs = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2"]


# 场景 9:混合批整批降级 —— 批内含任一 sequential 工具时,所有调用串行执行
async def test_mixed_batch_degrades_to_sequential():
    reg, tracker = _tracking_registry({"t1": ("parallel", 0.05), "t2": ("sequential", 0.05)})
    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    events = await _collect(agent_loop([{"role": "user", "content": "x"}], llm, reg))

    assert tracker["max_active"] == 1
    # 串行路径下 ToolStart/ToolEnd 严格交替且按批内顺序
    lifecycle = [e for e in events if isinstance(e, (ToolStartEvent, ToolEndEvent))]
    assert [type(e) for e in lifecycle] == [ToolStartEvent, ToolEndEvent, ToolStartEvent, ToolEndEvent]
    assert [e.id for e in lifecycle] == ["c1", "c1", "c2", "c2"]


# 场景 10:全局 sequential 开关 —— tool_execution="sequential" 时全 parallel 批也串行
async def test_global_sequential_mode_forces_serial():
    reg, tracker = _tracking_registry({"t1": ("parallel", 0.05), "t2": ("parallel", 0.05)})
    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, reg, tool_execution="sequential")
    )
    assert tracker["max_active"] == 1


# 场景 11:并发批错误隔离 —— 一个工具抛异常,其余正常完成;
# 异常调用回填 error JSON(registry 围栏),循环不中断走到 done
async def test_parallel_batch_error_isolation():
    reg, _tracker = _tracking_registry({"t2": ("parallel", 0.01)})

    async def boom(args):
        raise ValueError("kaboom")

    reg.register(Tool(
        name="t1",
        description="always fails",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=boom,
        execution_mode="parallel",
    ))
    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    messages = [{"role": "user", "content": "x"}]
    events = await _collect(agent_loop(messages, llm, reg))

    assert isinstance(events[-1], DoneEvent)
    tool_msgs = [m for m in messages if m["role"] == "tool"]
    assert "error" in tool_msgs[0]["content"]  # c1 = t1 失败
    assert "t2" in tool_msgs[1]["content"]  # c2 = t2 正常


# 场景 12:并发批中的未知工具 —— 按 parallel 处理不炸循环,registry 兜底成 error
async def test_parallel_batch_unknown_tool_returns_error():
    reg, _tracker = _tracking_registry({"t2": ("parallel", 0.01)})
    llm = FakeLLM([_two_call_turn(name1="ghost"), [Finish(reason="stop")]])
    messages = [{"role": "user", "content": "x"}]
    events = await _collect(agent_loop(messages, llm, reg))

    assert isinstance(events[-1], DoneEvent)
    tool_msgs = [m for m in messages if m["role"] == "tool"]
    assert "unknown tool" in tool_msgs[0]["content"]


# ---- on_message 逐条落库回调(场景 13-15)----


# 场景 13:assistant 定稿先于工具执行上报;tool 结果整批结束后按原始调用顺序上报(完成顺序相反也不变)
async def test_on_message_order_assistant_before_tools_and_results_in_call_order():
    reg, _tracker = _tracking_registry({"t1": ("parallel", 0.05), "t2": ("parallel", 0.01)})
    persisted = []

    async def on_message(message, usage_tokens=None):
        persisted.append(message)

    llm = FakeLLM([_two_call_turn(), [TextDelta("done"), Finish(reason="stop")]])
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, reg, on_message=on_message)
    )
    assert isinstance(events[-1], DoneEvent)
    assert [m["role"] for m in persisted] == ["assistant", "tool", "tool", "assistant"]
    assert [m["tool_call_id"] for m in persisted if m["role"] == "tool"] == ["c1", "c2"]


# 场景 14:assistant 落库失败 —— 立即停:工具不执行、模型不再被调用,产出 error 事件
async def test_on_message_failure_on_assistant_stops_before_tools():
    reg, tracker = _tracking_registry({"t1": ("parallel", 0.01), "t2": ("parallel", 0.01)})

    async def failing(message, usage_tokens=None):
        raise RuntimeError("db down")

    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, reg, on_message=failing)
    )
    assert isinstance(events[-1], ErrorEvent) and "db down" in events[-1].message
    assert tracker["max_active"] == 0 and len(llm.requests) == 1


# 场景 15:tool 结果落库中途失败 —— 已上报的保留,循环立即停,不再发起下一轮模型请求
async def test_on_message_failure_mid_tool_batch_stops_loop():
    reg, _tracker = _tracking_registry({"t1": ("parallel", 0.01), "t2": ("parallel", 0.01)})
    persisted = []

    async def fail_on_second_tool(message, usage_tokens=None):
        if message["role"] == "tool" and message["tool_call_id"] == "c2":
            raise RuntimeError("db down")
        persisted.append(message)

    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, reg, on_message=fail_on_second_tool)
    )
    assert isinstance(events[-1], ErrorEvent)
    assert [m["role"] for m in persisted] == ["assistant", "tool"]
    assert len(llm.requests) == 1


# ---- before_request / usage(场景 16-18)----


# 场景 16:before_request 在每次模型请求前执行且可就地改写上下文;工具轮次之间也会再次执行
async def test_before_request_runs_before_each_model_call():
    seen = []

    async def before_request(messages):
        seen.append([m["role"] for m in messages])

    llm = FakeLLM([_tool_call_events(), [TextDelta("done"), Finish(reason="stop")]])
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, _ping_registry(), before_request=before_request)
    )
    assert isinstance(events[-1], DoneEvent)
    assert seen == [["user"], ["user", "assistant", "tool"]]
    assert len(llm.requests) == 2


# 场景 17:before_request 失败(压缩失败)—— 不再请求模型,产出含原因的 error 事件
async def test_before_request_failure_stops_before_model_call():
    async def failing(messages):
        raise RuntimeError("compaction failed: boom")

    llm = FakeLLM([[TextDelta("x"), Finish(reason="stop")]])
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, _ping_registry(), before_request=failing)
    )
    assert isinstance(events[-1], ErrorEvent) and "compaction failed: boom" in events[-1].message
    assert llm.requests == []


# 场景 18:Finish 的 total_tokens 随 assistant 定稿传给 on_message;tool 消息恒为 None
async def test_on_message_receives_usage_tokens():
    seen = []

    async def on_message(message, usage_tokens=None):
        seen.append((message["role"], usage_tokens))

    llm = FakeLLM([
        _tool_call_events()[:-1] + [Finish(reason="tool_calls", total_tokens=50)],
        [TextDelta("done"), Finish(reason="stop", total_tokens=60)],
    ])
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, _ping_registry(), on_message=on_message)
    )
    assert isinstance(events[-1], DoneEvent)
    assert seen == [("assistant", 50), ("tool", None), ("assistant", 60)]


# 场景 19:并发批执行中被取消 —— 外层任务 cancel 必须传播给所有运行中的并发工具,不留孤儿任务
async def test_parallel_batch_cancel_propagates_to_all_tools():
    started = {"t1": asyncio.Event(), "t2": asyncio.Event()}
    cancelled = set()
    finished = set()
    reg = ToolRegistry()

    for name in ("t1", "t2"):
        async def fn(args, _name=name):
            started[_name].set()
            try:
                await asyncio.sleep(5)
                finished.add(_name)
                return _name
            except asyncio.CancelledError:
                cancelled.add(_name)
                raise

        reg.register(Tool(
            name=name,
            description=name,
            parameters={"type": "object", "properties": {}, "required": []},
            fn=fn,
            execution_mode="parallel",
        ))

    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    task = asyncio.create_task(_collect(agent_loop([{"role": "user", "content": "x"}], llm, reg)))
    await asyncio.gather(started["t1"].wait(), started["t2"].wait())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled == {"t1", "t2"}
    assert finished == set()


# 场景 20:并发批消费方提前关闭生成器 —— 尚未完成的并发工具必须立刻被取消
async def test_parallel_batch_early_close_cancels_remaining_tools():
    slow_started = asyncio.Event()
    slow_cancelled = False
    reg = ToolRegistry()

    async def fast(args):
        await slow_started.wait()
        return "fast"

    async def slow(args):
        nonlocal slow_cancelled
        slow_started.set()
        try:
            await asyncio.sleep(5)
            return "slow"
        except asyncio.CancelledError:
            slow_cancelled = True
            raise

    reg.register(Tool(
        name="t1", description="fast",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=fast, execution_mode="parallel",
    ))
    reg.register(Tool(
        name="t2", description="slow",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=slow, execution_mode="parallel",
    ))

    llm = FakeLLM([_two_call_turn(), [Finish(reason="stop")]])
    async with aclosing(agent_loop([{"role": "user", "content": "x"}], llm, reg)) as stream:
        async for event in stream:
            if isinstance(event, ToolEndEvent):
                break
    assert slow_cancelled is True


# 场景 21:工具调用前模型只输出空白字符(如 "\n\n")时,落库 assistant.content 归 None,不留空白消息
async def test_whitespace_only_assistant_text_before_tool_call_stored_as_none():
    llm = FakeLLM([
        [TextDelta("\n\n  "), *_tool_call_events()],
        [TextDelta("完成"), Finish(reason="stop")],
    ])
    messages = [{"role": "user", "content": "x"}]
    events = await _collect(agent_loop(messages, llm, _ping_registry()))
    assert isinstance(events[-1], DoneEvent)
    assert messages[1]["role"] == "assistant"
    assert messages[1]["content"] is None

