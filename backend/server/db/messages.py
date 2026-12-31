"""messages 表存取层(store):单条消息的 dict ↔ 行转换与逐条读写。

消息只有 user/assistant/tool 三种形态且很稳定,故结构化拆列而非整包 JSON;
role 不变量在此校验,写错直接 ValueError —— DB 只存真实发生过的正式消息。
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db import tasks as task_store
from server.db.models import BackgroundTask, Message, Run
from server.db.session_lock import SessionBusy, session_write


class RunInactive(SessionBusy):
    """本轮已结束、被删除或被其他实例接管。"""

    def __init__(self, status: str | None):
        super().__init__("This run is no longer active; refresh the session to see the latest messages.")
        self.status = status


def _to_row(message: dict, session_id: str, run_id: str, usage_tokens: int | None = None) -> Message:
    role = message.get("role")
    content = message.get("content")
    tool_calls = message.get("tool_calls")
    tool_call_id = message.get("tool_call_id")
    subtype = message.get("subtype")
    attachments = message.get("attachments")
    if subtype is not None and (role != "user" or subtype not in ("context", "task_result")):
        raise ValueError(f"invalid subtype {subtype!r} for role {role!r}: {message!r}")
    if attachments is not None:
        if (
            role not in ("user", "tool")
            or subtype is not None
            or not isinstance(attachments, list)
            or not attachments
            or not all(isinstance(a, dict) and isinstance(a.get("id"), str) and isinstance(a.get("storage_key"), str) for a in attachments)
        ):
            raise ValueError(f"invalid attachments on role {role!r}: {attachments!r}")
    if role == "user":
        has_content = isinstance(content, str) and (bool(content) or bool(attachments))
        ok = has_content and tool_calls is None and tool_call_id is None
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
        id=Message.new_id(), session_id=session_id, run_id=run_id,
        role=role, subtype=subtype, content=content, tool_calls=tool_calls, tool_call_id=tool_call_id,
        attachments=attachments, usage_tokens=usage_tokens,
    )


def message_to_dict(row: Message) -> dict:
    """行 → 发往 LLM 的消息 dict(只带该 role 该有的字段,与内存中的消息同形)。"""
    if row.role == "user":
        message: dict = {"role": "user", "content": row.content}
        if row.subtype:
            message["subtype"] = row.subtype
        if row.attachments:
            message["attachments"] = row.attachments
        return message
    if row.role == "tool":
        message = {"role": "tool", "tool_call_id": row.tool_call_id, "content": row.content}
        if row.attachments:
            message["attachments"] = row.attachments
        return message
    message = {"role": "assistant", "content": row.content}
    if row.tool_calls:
        message["tool_calls"] = row.tool_calls
    return message


async def _next_seq(session: AsyncSession, session_id: str) -> int:
    # 调用方可能已有 REPEATABLE READ 快照,拿到会话锁后仍须当前读。
    last = await session.scalar(
        select(Message.seq).where(Message.session_id == session_id)
        .order_by(Message.seq.desc()).limit(1).with_for_update()
    )
    return (last or 0) + 1


async def stage_initial_messages(
    session: AsyncSession, session_id: str, run_id: str, messages: list, *, new_session: bool = False,
) -> list[int]:
    """仅供已插入或已锁定会话的建 run 事务调用;整批只分配一次序号。"""
    if not messages:
        return []
    start = 1 if new_session else await _next_seq(session, session_id)
    rows = [_to_row(msg, session_id, run_id) for msg in messages]
    for seq, row in enumerate(rows, start):
        row.seq = seq
    session.add_all(rows)
    return [row.seq for row in rows]


def _require_active(run, owner_instance_id: str | None) -> None:
    if run is None or run.status != "running":
        raise RunInactive(run.status if run else None)
    if owner_instance_id is not None and run.owner_instance_id != owner_instance_id:
        raise RunInactive(None)


async def append_message(
    session: AsyncSession, session_id: str, run_id: str, message: dict, usage_tokens: int | None = None,
    *, owner_instance_id: str | None = None,
) -> Message:
    """逐条落库:独立事务,commit 成功才返回 —— 返回即正式历史。"""
    row = _to_row(message, session_id, run_id, usage_tokens)
    async with session_write(session, session_id):
        # 被 Reaper 回收的旧实例即使恢复,也不能把迟到的消息写进新一轮历史。
        result = await session.execute(
            select(Run.status, Run.owner_instance_id).where(Run.id == run_id, Run.session_id == session_id)
            .with_for_update()
        )
        _require_active(result.one_or_none(), owner_instance_id)
        row.seq = await _next_seq(session, session_id)
        session.add(row)
    return row


async def deliver_task_results_in_tx(
    session: AsyncSession,
    *,
    session_id: str,
    run_id: str,
    owner_instance_id: str | None = None,
    pack_messages,
) -> tuple[list[Message], list[BackgroundTask]]:
    """忙时安全点原子领取:按 sessions → Run → background_tasks → messages 锁序同事务落回执并标已投递。"""
    written: list[Message] = []
    run_query = select(Run.status, Run.owner_instance_id).where(Run.id == run_id, Run.session_id == session_id)
    if not session.in_transaction():
        # 仅在新快照下走空路径。命中时仍须先锁父行,再当前读复验属主和任务,不拿预检结果写库。
        probe = (await session.execute(
            run_query.add_columns(task_store.pending_results(session_id).exists().label("pending"))
        )).one_or_none()
        _require_active(probe, owner_instance_id)
        if not probe.pending:
            return [], []
    async with session_write(session, session_id):
        result = await session.execute(run_query.with_for_update())
        _require_active(result.one_or_none(), owner_instance_id)
        claimed = await task_store.list_undelivered_task_results(session, session_id, current=True)
        if not claimed:
            return [], []

        packed_dicts = pack_messages(claimed)
        start_seq = await _next_seq(session, session_id)
        for offset, msg_dict in enumerate(packed_dicts):
            row = _to_row(msg_dict, session_id, run_id)
            row.seq = start_seq + offset
            written.append(row)
        session.add_all(written)
        ok = await task_store.stage_mark_delivered(session, session_id, [t.id for t in claimed], run_id)
        if not ok:
            raise SessionBusy("Background task results changed; retry delivery.")
    return written, claimed


async def history_rows(session: AsyncSession, session_id: str, after_seq: int):
    """按轮次读取保留段与修补所需状态。空尾段也要区分合法末尾和越界检查点。"""
    rows = (await session.execute(
        select(Message, Run.status).join(Run, Run.id == Message.run_id)
        .where(Message.session_id == session_id, Run.session_id == session_id, Message.seq > after_seq)
        .order_by(Run.seq, Message.seq)
    )).all()
    if after_seq and not rows and not await session.scalar(
        select(Message.id).where(Message.session_id == session_id, Message.seq == after_seq)
    ):
        return None
    return rows


async def usage_by_seq(session: AsyncSession, session_id: str, after_seq: int) -> dict:
    rows = await session.execute(
        select(Message.seq, Message.usage_tokens, Message.created_at)
        .where(Message.session_id == session_id, Message.seq > after_seq, Message.usage_tokens.is_not(None))
    )
    return {seq: (tokens, created_at) for seq, tokens, created_at in rows}


async def list_session_messages(
    session: AsyncSession, session_id: str, *, after_seq: int = 0, through_seq: int | None = None,
) -> list[Message]:
    stmt = select(Message).where(Message.session_id == session_id, Message.seq > after_seq)
    if through_seq is not None:
        stmt = stmt.where(Message.seq <= through_seq)
    result = await session.execute(stmt.order_by(Message.seq))
    return list(result.scalars())


def messages_by_run(rows: list[Message]) -> dict[str, list[dict]]:
    """按 run 分组为消息 dict 列表,组内保持 seq 顺序(入参已按 seq 排序)。"""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row.run_id, []).append(message_to_dict(row))
    return grouped
