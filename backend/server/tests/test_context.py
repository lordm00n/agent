"""context 模块:构造发往 Chat Completions API 的消息。"""

import json

from server.agent.context import ToolCall, assistant_message, context_message, repair_run_messages, tool_result_message, user_message


# 用户消息:最简形状 {role, content}
def test_user_message():
    assert user_message("hi") == {"role": "user", "content": "hi"}


# context 注入消息:role=user 协议轴 + subtype=context 来源轴,两轴正交
def test_context_message():
    assert context_message("背景") == {"role": "user", "subtype": "context", "content": "背景"}


# assistant 消息带工具调用时,arguments 必须是 JSON 字符串(OpenAI API 约定),
# 而内部 ToolCall.args 是 dict —— 这个 helper 负责转换
def test_assistant_message_serializes_tool_call_args():
    tc = ToolCall(id="call_1", name="get_current_time", args={})
    msg = assistant_message("thinking", [tc])
    assert msg["role"] == "assistant"
    assert msg["content"] == "thinking"
    api_tc = msg["tool_calls"][0]
    assert api_tc["id"] == "call_1"
    assert api_tc["type"] == "function"
    assert api_tc["function"]["name"] == "get_current_time"
    assert api_tc["function"]["arguments"] == "{}"


# assistant 消息无工具调用时,tool_calls 字段不应出现
def test_assistant_message_without_tool_calls():
    msg = assistant_message("hello", [])
    assert msg == {"role": "assistant", "content": "hello"}


# 工具结果消息:{role: tool, tool_call_id, content} —— content 必须是字符串
def test_tool_result_message():
    msg = tool_result_message("call_1", "result text")
    assert msg == {"role": "tool", "tool_call_id": "call_1", "content": "result text"}


def _assistant_with_calls(*call_ids):
    return assistant_message(None, [ToolCall(id=c, name="t", args={}) for c in call_ids])


# 未完成 run 修补:真实结果保留,缺失结果按原始调用顺序补对应状态的占位,且占位不伪装业务数据
def test_repair_fills_missing_tool_results_in_call_order():
    messages = [
        user_message("q"),
        _assistant_with_calls("c1", "c2", "c3"),
        tool_result_message("c2", "real"),
    ]
    repaired = repair_run_messages(messages, "cancelled")
    assert repaired[1] == messages[1]
    assert [m["tool_call_id"] for m in repaired[2:]] == ["c1", "c2", "c3"]
    assert repaired[3] == tool_result_message("c2", "real")
    placeholder = json.loads(repaired[2]["content"])
    assert placeholder["status"] == "cancelled" and "cancelled" in placeholder["error"]


# completed 的工具链完整时原样返回;completed 却缺结果属于损坏,整体跳过返回 None
def test_repair_completed_integrity():
    complete = [user_message("q"), _assistant_with_calls("c1"), tool_result_message("c1", "r"), assistant_message("done", [])]
    assert repair_run_messages(complete, "completed") == complete
    broken = [user_message("q"), _assistant_with_calls("c1")]
    assert repair_run_messages(broken, "completed") is None


# 孤儿 tool 消息(找不到所属 assistant 调用)属于损坏:整体跳过,不能把坏协议发给模型
def test_repair_orphan_tool_result_is_damaged():
    messages = [user_message("q"), tool_result_message("ghost", "r")]
    assert repair_run_messages(messages, "failed") is None
