"""agent/compaction.py 纯逻辑测试:估算、片段切点、序列化与锚点核算。"""

from datetime import datetime, timedelta

from server.agent.compaction import (
    build_summary_messages,
    choose_boundary,
    estimate_context_tokens,
    estimate_message,
    estimate_text,
    serialize_conversation,
    split_blocks,
    summary_message,
)


def _tool_assistant(call_id="c1", content=None):
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "tool", "arguments": "{}"}}],
    }


# 估算:ASCII 按 4 字 1 token、非 ASCII 按 1 字 1 token,向上取整
def test_estimate_text_ascii_and_non_ascii():
    assert estimate_text("") == 0
    assert estimate_text("abcd") == 1
    assert estimate_text("abcde") == 2
    assert estimate_text("中文") == 2
    assert estimate_text("ab中文") == 3


# 消息估算包含 tool_calls 的名称与参数 JSON,不只算正文
def test_estimate_message_includes_tool_calls():
    assert estimate_message(_tool_assistant()) == 2  # "tool" + "{}" 共 6 个 ASCII 字符
    assert estimate_message({"role": "tool", "tool_call_id": "c1", "content": "abcd"}) == 1


# 片段只在 user 或带 tool_calls 的 assistant 处开头,tool 结果与后续普通回答归同一片段
def test_split_blocks_keeps_pairs_together():
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        _tool_assistant(),
        {"role": "tool", "tool_call_id": "c1", "content": "r"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "q2"},
    ]
    blocks = split_blocks(messages)
    assert [[m["role"] for m in block] for block in blocks] == [
        ["user", "assistant"],
        ["assistant", "tool", "assistant"],
        ["user"],
    ]


# 切点:从最新片段回累,累计达到 keep_recent_tokens 即整段保留,boundary 落在保留段首条 seq-1
def test_choose_boundary_accumulates_whole_blocks():
    messages = [
        {"role": "user", "content": "a" * 12},
        {"role": "assistant", "content": "b" * 12},
        {"role": "user", "content": "c" * 12},
        {"role": "assistant", "content": "d" * 12},
        {"role": "user", "content": "e" * 12},
    ]
    seqs = [1, 2, 3, 4, 5]
    assert choose_boundary(messages, seqs, keep_recent_tokens=4, current_boundary=0) == 2
    assert choose_boundary(messages, seqs, keep_recent_tokens=4, current_boundary=2) is None


# 无可压前缀:全部片段都被保留时返回 None,不为了凑数拆片段
def test_choose_boundary_none_when_all_retained():
    messages = [{"role": "user", "content": "a" * 40}, {"role": "assistant", "content": "b" * 40}]
    assert choose_boundary(messages, [1, 2], keep_recent_tokens=100, current_boundary=0) is None


# 序列化:tool 结果截断到 2000 字并附标记,避免摘要请求自身膨胀
def test_serialize_conversation_truncates_tool_results():
    text = serialize_conversation([
        {"role": "user", "content": "q"},
        _tool_assistant(),
        {"role": "tool", "tool_call_id": "c1", "content": "x" * 2005},
    ])
    assert "[User]: q" in text and "[Assistant tool calls]:" in text
    assert "x" * 2000 in text and "x" * 2001 not in text
    assert "[... 5 more characters truncated]" in text


# 序列化:context 消息标为 [Context],不冒充用户原话
def test_serialize_conversation_marks_context():
    text = serialize_conversation([
        {"role": "user", "subtype": "context", "content": "背景"},
        {"role": "user", "content": "q"},
    ])
    assert "[Context]: 背景" in text
    assert "[User]: 背景" not in text
    assert "[User]: q" in text


# 摘要提示:固定模板;增量更新时上一版摘要进 previous-summary,新段被序列化
def test_build_summary_messages_template_and_previous():
    messages = build_summary_messages("OLD SUMMARY", [{"role": "user", "content": "hello"}])
    assert messages[0]["role"] == "system"
    prompt = messages[1]["content"]
    assert "<previous-summary>\nOLD SUMMARY\n</previous-summary>" in prompt
    assert "[User]: hello" in prompt
    for header in ("## Goal", "## Progress", "## Key Decisions", "## Next Steps", "## Critical Context"):
        assert header in prompt


# 摘要在上下文中是一条带包装语的 user 消息,不冒充新请求
def test_summary_message_is_wrapped_user_message():
    msg = summary_message("## Goal\nx")
    assert msg["role"] == "user" and "不要把它当作新的用户请求" in msg["content"]
    assert msg["content"].endswith("## Goal\nx")


# 锚点核算:有效锚点用真实 usage + 其后增量估算;锚点不晚于 compaction 时作废走全量估算
def test_estimate_context_tokens_anchor_and_expiry():
    messages = [
        {"role": "system", "content": "aaaa"},
        {"role": "user", "content": "aaaa"},
        {"role": "assistant", "content": "aaaa"},
        {"role": "user", "content": "aaaa"},
    ]
    seqs = [None, 1, 2, 3]
    anchor_time = datetime(2026, 10, 30, 12, 0, 0)
    usage = {2: (100, anchor_time)}
    assert estimate_context_tokens(messages, seqs, usage, compaction_created_at=anchor_time - timedelta(seconds=1)) == 101
    assert estimate_context_tokens(messages, seqs, usage, compaction_created_at=anchor_time, extra_tokens=10) == 14
