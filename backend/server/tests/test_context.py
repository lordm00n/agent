"""context 模块:构造发往 Chat Completions API 的消息。"""

from server.agent.context import ToolCall, assistant_message, tool_result_message, user_message


# 用户消息:最简形状 {role, content}
def test_user_message():
    assert user_message("hi") == {"role": "user", "content": "hi"}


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
