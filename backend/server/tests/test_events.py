"""agent 模块:SSE 事件类型。"""

from server.agent.events import (
    DoneEvent,
    ErrorEvent,
    TextDeltaEvent,
    ToolEndEvent,
    ToolStartEvent,
    to_sse,
)


# 文本增量事件序列化:to_dict 携带 type 字段,客户端按 type 分发
# 中文内容不应被转义成 \uXXXX,SSE 里要保留 UTF-8 原文
def test_text_delta_to_sse():
    line = to_sse(TextDeltaEvent(content="你好"))
    assert line == 'data: {"type": "text_delta", "content": "你好"}\n\n'


# 工具开始事件:携带 id / name / 已解析的参数对象
def test_tool_start_to_sse():
    line = to_sse(ToolStartEvent(id="call_1", name="get_current_time", args={}))
    assert '"name": "get_current_time"' in line
    assert line.endswith("\n\n")


# 工具结束事件:携带工具输出(字符串)
def test_tool_end_to_sse():
    line = to_sse(ToolEndEvent(id="call_1", result="2026-10-24T03:32:00Z"))
    assert '"type": "tool_end"' in line


# done 事件:携带完整消息列表,客户端下次请求原样传回
def test_done_to_sse():
    messages = [{"role": "user", "content": "hi"}]
    line = to_sse(DoneEvent(messages=messages))
    assert '"type": "done"' in line
    assert '"role": "user"' in line


# error 事件:循环内的致命错误用它终止流
def test_error_to_sse():
    line = to_sse(ErrorEvent(message="max turns exceeded"))
    assert '"type": "error"' in line
    assert '"max turns exceeded"' in line
