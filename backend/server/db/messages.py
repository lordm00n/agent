"""messages 表存取层(store):单条消息的 dict ↔ 行转换与逐条读写。

消息只有 user/assistant/tool 三种形态且很稳定,故结构化拆列而非整包 JSON;
role 不变量在此校验,写错直接 ValueError —— DB 只存真实发生过的正式消息。
"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import Message


def _to_row(message: dict, session_id: str, run_id: str, seq: int, usage_tokens: int | None = None) -> Message:
    role = message.get("role")
    content = message.get("content")
    tool_calls = message.get("tool_calls")
    tool_call_id = message.get("tool_call_id")
    subtype = message.get("subtype")
    if subtype is not None and (role != "user" or subtype not in ("context", "task_result")):
        raise ValueError(f"invalid subtype {subtype!r} for role {role!r}: {message!r}")
    if role == "user":
        ok = isinstance(content, str) and bool(content) and tool_calls is None and tool_call_id is None
    elif role == "assistant":
        ok = (content is None or isinstance(content, str)) and tool_call_id is None
        ok = ok and (tool_calls is None or (isinstance(tool_calls, list) and bool(tool_calls)))
    elif role == "tool":
        ok = isinstance(content, str) and bool(content) and isinstance(tool_call_id, str) and bool(tool_call_id) and tool_calls is None
    else:
        ok = False
    if usage_tokens is not None and (
        role != "assistant" or not isinstance(usage_tokens, int) or isinstance(usage_tokens, bool) or usage_tokens <= 0
    ):
        raise ValueError(f"usage_tokens only allowed on assistant messages: {usage_tokens!r}")
    if not ok:
        raise ValueError(f"invalid message shape for role {role!r}: {message!r}")
    return Message(
        id=Message.new_id(), session_id=session_id, run_id=run_id, seq=seq,
        role=role, subtype=subtype, content=content, tool_calls=tool_calls, tool_call_id=tool_call_id,
        usage_tokens=usage_tokens,
    )


def message_to_dict(row: Message) -> dict:
    """行 → 发往 LLM 的消息 dict(只带该 role 该有的字段,与内存中的消息同形)。"""
    if row.role == "user":
        message = {"role": "user", "content": row.content}
        if row.subtype:
            message["subtype"] = row.subtype
        return message
    if row.role == "tool":
        return {"role": "tool", "tool_call_id": row.tool_call_id, "content": row.content}
    message: dict = {"role": "assistant", "content": row.content}
    if row.tool_calls:
        message["tool_calls"] = row.tool_calls
    return message


async def stage_message(session: AsyncSession, session_id: str, run_id: str, message: dict, usage_tokens: int | None = None) -> Message:
    """在调用方事务内追加一行(只 flush 不 commit),供建 run 时与 run 行同事务落库。"""
    max_seq = await session.scalar(select(func.max(Message.seq)).where(Message.session_id == session_id))
    row = _to_row(message, session_id, run_id, (max_seq or 0) + 1, usage_tokens=usage_tokens)
    session.add(row)
    await session.flush()
    return row


async def append_message(session: AsyncSession, session_id: str, run_id: str, message: dict, usage_tokens: int | None = None) -> Message:
    """逐条落库:独立事务,commit 成功才返回 —— 返回即正式历史。"""
    row = await stage_message(session, session_id, run_id, message, usage_tokens=usage_tokens)
    await session.commit()
    return row


async def list_session_messages(session: AsyncSession, session_id: str) -> list[Message]:
    result = await session.execute(
        select(Message).where(Message.session_id == session_id).order_by(Message.seq)
    )
    return list(result.scalars())


def messages_by_run(rows: list[Message]) -> dict[str, list[dict]]:
    """按 run 分组为消息 dict 列表,组内保持 seq 顺序(入参已按 seq 排序)。"""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row.run_id, []).append(message_to_dict(row))
    return grouped
