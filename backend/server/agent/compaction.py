"""上下文压缩纯逻辑:token 估算、片段切点、摘要序列化与提示词。

与 Pi 对齐:Provider 真实 usage 作锚点,锚点之后与无锚点时用本地估算兜底;
切点只落完整片段开头,绝不拆 tool_calls 与其结果。
"""

import json
import math

TOOL_RESULT_MAX_CHARS = 2000
IMAGE_TOKEN_ESTIMATE = 1000

SUMMARY_SYSTEM_PROMPT = (
    "You are a context summarization assistant. Your task is to read a conversation "
    "between a user and an AI assistant, then produce a structured summary following "
    "the exact format specified. Do NOT continue the conversation. Do NOT respond to "
    "any questions in the conversation. ONLY output the structured summary."
)

_SUMMARY_TEMPLATE = """## Goal
[What is the user trying to accomplish? Can be multiple items if the session covers different tasks.]

## Constraints & Preferences
- [Any constraints, preferences, or requirements mentioned by user]
- [Or "(none)" if none were mentioned]

## Progress
### Done
- [x] [Completed tasks/changes]

### In Progress
- [ ] [Current work]

### Blocked
- [Issues preventing progress, if any]

## Key Decisions
- **[Decision]**: [Brief rationale]

## Next Steps
1. [Ordered list of what should happen next]

## Critical Context
- [Any data, examples, or references needed to continue]
- [Or "(none)" if not applicable]

Keep each section concise. Preserve exact file paths, function names, and error messages."""


def estimate_text(text: str) -> int:
    """本地估算:ASCII 按 4 字 1 token,非 ASCII 按 1 字 1 token(Pi 的 /4 对中文严重低估)。"""
    if not text:
        return 0
    ascii_chars = len(text) if text.isascii() else len(text.encode("ascii", errors="ignore"))
    return math.ceil(ascii_chars / 4) + (len(text) - ascii_chars)


def estimate_message(message: dict) -> int:
    """单条消息估算:正文 + tool_calls 的 name 与 arguments JSON + 在窗图片固定估算。"""
    content = message.get("content")
    tokens = estimate_text(content if isinstance(content, str) else "")
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        tokens += estimate_text(str(fn.get("name") or ""))
        args = fn.get("arguments")
        tokens += estimate_text(args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False))
    attachments = message.get("attachments")
    if isinstance(attachments, list):
        tokens += len(attachments) * IMAGE_TOKEN_ESTIMATE
    return tokens


def _is_block_start(message: dict) -> bool:
    return message.get("role") == "user" or (
        message.get("role") == "assistant" and bool(message.get("tool_calls"))
    )


def split_blocks(messages: list) -> list[list]:
    """按片段开头切分:user 或带 tool_calls 的 assistant 开新片段,其余消息归前一片段。"""
    blocks: list[list] = []
    for message in messages:
        if _is_block_start(message) or not blocks:
            blocks.append([message])
        else:
            blocks[-1].append(message)
    return blocks


def choose_boundary(messages: list, seqs: list, keep_recent_tokens: int, current_boundary: int) -> int | None:
    """片段级回累选新 boundary:从最新片段往前整段累加,累计达到 keep 即停。

    返回保留段首条真实消息的 seq - 1;无可压前缀(全保留或不大于 current_boundary)返回 None。
    """
    blocks: list[list[tuple[dict, int | None]]] = []
    for message, seq in zip(messages, seqs):
        if _is_block_start(message) or not blocks:
            blocks.append([(message, seq)])
        else:
            blocks[-1].append((message, seq))
    accumulated = 0
    for block in reversed(blocks):
        accumulated += sum(estimate_message(m) for m, _s in block)
        if accumulated >= keep_recent_tokens:
            first_seq = next((s for _m, s in block if s is not None), None)
            if first_seq is None:
                return None
            boundary = first_seq - 1
            return boundary if boundary > current_boundary else None
    return None


def _truncate_for_summary(text: str) -> str:
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text
    return text[:TOOL_RESULT_MAX_CHARS] + f"\n\n[... {len(text) - TOOL_RESULT_MAX_CHARS} more characters truncated]"


def serialize_conversation(messages: list) -> str:
    """把消息拍平成纯文本喂摘要模型,避免它把旧对话当成要继续的对话。"""
    parts: list[str] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "user" and msg.get("subtype") == "context":
            if isinstance(content, str) and content:
                parts.append(f"[Context]: {content}")
        elif role == "user":
            atts = msg.get("attachments") if isinstance(msg.get("attachments"), list) else None
            att_note = f" [Images: {', '.join(str(a.get('id', '')) for a in atts)}]" if atts else ""
            text = content if isinstance(content, str) else ""
            if text or att_note:
                parts.append(f"[User]: {(text + att_note).strip()}")
        elif role == "assistant":
            if isinstance(content, str) and content:
                parts.append(f"[Assistant]: {content}")
            calls = []
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                calls.append(f"{fn.get('name')}({fn.get('arguments') or ''})")
            if calls:
                parts.append(f"[Assistant tool calls]: {'; '.join(calls)}")
        elif role == "tool":
            if isinstance(content, str) and content:
                parts.append(f"[Tool result]: {_truncate_for_summary(content)}")
    return "\n\n".join(parts)


def build_summary_messages(previous_summary: str | None, messages: list) -> list:
    """构造摘要请求:system 限定只输出摘要,user 放上一版摘要(增量更新)+ 新段序列化文本。"""
    conversation = serialize_conversation(messages)
    if previous_summary:
        prompt = (
            "The messages below are NEW conversation messages to incorporate into the existing "
            "summary provided in <previous-summary> tags. Update the existing structured summary "
            "with new information. RULES:\n"
            "- PRESERVE all existing information from the previous summary\n"
            "- ADD new progress, decisions, and context from the new messages\n"
            "- UPDATE the Progress section: move items from \"In Progress\" to \"Done\" when completed\n"
            "- UPDATE \"Next Steps\" based on what was accomplished\n"
            "- PRESERVE exact file paths, function names, and error messages\n\n"
            f"<previous-summary>\n{previous_summary}\n</previous-summary>\n\n"
            f"{conversation}\n\nUse this EXACT format:\n\n{_SUMMARY_TEMPLATE}"
        )
    else:
        prompt = (
            "The messages below are a conversation to summarize. Create a structured context "
            "checkpoint summary that another LLM will use to continue the work.\n\n"
            f"{conversation}\n\nUse this EXACT format:\n\n{_SUMMARY_TEMPLATE}"
        )
    return [
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]


def summary_message(summary: str) -> dict:
    """摘要在上下文中的形态:一条带包装语的 user 消息,不冒充新的用户请求。"""
    return {
        "role": "user",
        "content": "以下是先前对话的上下文摘要，仅供延续工作，不要把它当作新的用户请求：\n\n" + summary,
    }


def estimate_context_tokens(messages: list, seqs: list, usage_by_seq: dict, compaction_created_at=None, extra_tokens: int = 0) -> int:
    """估算待发送上下文 token。

    有效锚点(保留段内最新带 usage 的 assistant,且晚于最新 compaction):
    锚点 usage 已含当时的 system/tools/历史,直接加锚点之后消息的估算。
    无有效锚点:全部消息本地估算 + extra_tokens(如 tools schema,消息里没有的开销)。
    """
    anchor_index = -1
    anchor_tokens = 0
    for i, seq in enumerate(seqs):
        if seq is None or seq not in usage_by_seq:
            continue
        tokens, created_at = usage_by_seq[seq]
        if not tokens:
            continue
        if compaction_created_at is not None and not (created_at and created_at > compaction_created_at):
            continue
        anchor_index, anchor_tokens = i, tokens
    if anchor_index >= 0:
        return anchor_tokens + sum(estimate_message(m) for m in messages[anchor_index + 1:])
    return sum(estimate_message(m) for m in messages) + extra_tokens
