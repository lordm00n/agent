"""agent 模块:SSE 事件类型与带 seq 的序列化(spec §5)。"""

from server.agent.events import (
    CancelledEvent,
    DoneEvent,
    ErrorEvent,
    TextDeltaEvent,
    ToolEndEvent,
    ToolStartEvent,
    to_sse,
)


# 文本增量事件:携带 seq 与 type,客户端按 seq 去重;中文保留 UTF-8 原文不转义
def test_text_delta_to_sse():
    line = to_sse(TextDeltaEvent(content="你好"), 3)
    assert line == 'data: {"type": "text_delta", "seq": 3, "content": "你好"}\n\n'


# 工具开始事件:携带 seq/id/name/已解析参数对象
def test_tool_start_to_sse():
    line = to_sse(ToolStartEvent(id="call_1", name="get_current_time", args={}), 1)
    assert '"seq": 1' in line and '"name": "get_current_time"' in line
    assert line.endswith("\n\n")


# 工具结束事件:携带 seq 与工具输出字符串
def test_tool_end_to_sse():
    line = to_sse(ToolEndEvent(id="call_1", result="2026-10-24T03:32:00Z"), 2)
    assert '"type": "tool_end"' in line and '"seq": 2' in line


# done 事件已瘦身:只带 seq/status,不再外泄全量 messages(仅 Runner 落库用)
def test_done_to_sse_is_slim():
    line = to_sse(DoneEvent(messages=[{"role": "user", "content": "hi"}]), 5)
    assert '"type": "done"' in line and '"status": "completed"' in line
    assert '"messages"' not in line and '"role"' not in line


# error 事件:携带 seq 与 message 终止流
def test_error_to_sse():
    line = to_sse(ErrorEvent(message="max turns exceeded"), 4)
    assert '"type": "error"' in line and '"max turns exceeded"' in line


# cancelled 事件:用户显式取消的终局,与 error 区分
def test_cancelled_to_sse():
    line = to_sse(CancelledEvent(), 6)
    assert line == 'data: {"type": "cancelled", "seq": 6}\n\n'
