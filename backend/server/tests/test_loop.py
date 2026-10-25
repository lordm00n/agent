"""agent loop 核心测试:用 FakeLLM 驱动,不依赖真实 API。"""

import json

from server.agent.context import ToolCall
from server.agent.events import DoneEvent, ErrorEvent, TextDeltaEvent, ToolEndEvent, ToolStartEvent
from server.agent.loop import agent_loop
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.tools.builtin import default_registry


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


def _tool_call_events(call_id="call_1", name="get_current_time", args="{}", finish="tool_calls"):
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
    events = await _collect(agent_loop(messages, llm, default_registry("/tmp")))
    assert events == [
        TextDeltaEvent(content="你好"),
        DoneEvent(messages=[
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "你好"},
        ]),
    ]


# 场景 2:完整工具回合 —— 第一轮工具调用(参数分片拼接),
# 第二轮模型拿到工具结果后给出最终回答
async def test_tool_call_round():
    llm = FakeLLM([
        _tool_call_events(),
        [TextDelta("it is noon"), Finish(reason="stop")],
    ])
    messages = [{"role": "user", "content": "what time is it"}]
    events = await _collect(agent_loop(messages, llm, default_registry("/tmp")))

    kinds = [type(e) for e in events]
    assert kinds == [ToolStartEvent, ToolEndEvent, TextDeltaEvent, DoneEvent]
    # 工具开始事件携带解析后的参数
    assert events[0].name == "get_current_time"
    assert events[0].args == {}
    # 工具结果事件携带执行输出
    assert "result" in events[1].result

    # 第二次请求的历史必须包含:assistant(带 tool_calls)+ tool result,
    # 否则 OpenAI API 会拒绝(缺 tool 消息)
    second_request = llm.requests[1][0]
    assert second_request[1]["role"] == "assistant"
    assert second_request[1]["tool_calls"][0]["function"]["name"] == "get_current_time"
    assert second_request[2]["role"] == "tool"
    assert second_request[2]["tool_call_id"] == "call_1"

    # done 的最终历史共 4 条
    assert len(events[-1].messages) == 4


# 场景 3:多个工具调用并行 —— 事件按模型给出的顺序回填
async def test_multiple_tool_calls():
    llm = FakeLLM([
        [
            ToolCallDelta(index=0, id="c1", name="get_current_time", args_fragment=""),
            ToolCallDelta(index=1, id="c2", name="get_current_time", args_fragment=""),
            Finish(reason="tool_calls"),
        ],
        [Finish(reason="stop")],
    ])
    events = await _collect(agent_loop([{"role": "user", "content": "x"}], llm, default_registry("/tmp")))
    starts = [e for e in events if isinstance(e, ToolStartEvent)]
    assert [s.id for s in starts] == ["c1", "c2"]
    # 两个 tool result 都进了历史,末尾是第二轮的最终 assistant 回复
    final = events[-1].messages
    assert [m["role"] for m in final] == ["user", "assistant", "tool", "tool", "assistant"]


# 场景 4:参数 JSON 解析失败 —— 不炸循环,给模型回填 error 结果让它重试
async def test_invalid_tool_args_return_error():
    llm = FakeLLM([
        _tool_call_events(args="not-json"),
        [Finish(reason="stop")],
    ])
    events = await _collect(agent_loop([{"role": "user", "content": "x"}], llm, default_registry("/tmp")))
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
    events = await _collect(agent_loop([{"role": "user", "content": "x"}], llm, default_registry("/tmp")))
    tool_end = events[1]
    # 工具结果是一条说明截断的 error,且模型在下一轮可以重试
    assert "truncated" in tool_end.result


# 场景 6:max turns 保险丝 —— 模型无限要工具时循环必须能终止
async def test_max_turns_fuse():
    endless = [_tool_call_events() for _ in range(100)]
    llm = FakeLLM(endless)
    events = await _collect(
        agent_loop([{"role": "user", "content": "x"}], llm, default_registry("/tmp"), max_turns=3)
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
        agent_loop([{"role": "user", "content": "x"}], ExplodingLLM(), default_registry("/tmp"))
    )
    assert isinstance(events[-1], ErrorEvent)
