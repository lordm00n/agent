"""subagent_events 表存取层(store):仅追加子任务可见对话、按游标分页读取与删会话级联清理。"""

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import BackgroundTask, SubagentEvent
from server.db.session_lock import SessionBusy, session_write

KIND_TEXT = 1
KIND_TOOL_START = 2
KIND_TOOL_END = 3


class TaskInactive(SessionBusy):
    """子任务已终局、被删除或被其他实例回收,拒绝迟写事件。"""


def serialize_event(row: SubagentEvent) -> dict:
    """将数据库事件行序列化为对外只读事件 JSON(含任务内 seq 游标)。"""
    if row.kind == KIND_TEXT:
        return {"seq": row.seq, "type": "text_delta", "content": row.content or ""}
    if row.kind == KIND_TOOL_START:
        return {
            "seq": row.seq,
            "type": "tool_start",
            "id": row.tool_call_id or "",
            "name": row.tool_name or "",
            "args": row.args if isinstance(row.args, dict) else {},
        }
    return {
        "seq": row.seq,
        "type": "tool_end",
        "id": row.tool_call_id or "",
        "result": row.content or "",
    }


def _build_row(task_id: str, seq: int, item: dict) -> SubagentEvent:
    kind = item["kind"]
    if kind == KIND_TEXT:
        content = item.get("content")
        if not isinstance(content, str):
            raise ValueError("text_delta event requires string content")
        return SubagentEvent(task_id=task_id, seq=seq, kind=KIND_TEXT, content=content)
    if kind == KIND_TOOL_START:
        call_id = item.get("tool_call_id")
        tool_name = item.get("tool_name")
        args = item.get("args")
        if not isinstance(call_id, str) or not call_id or not isinstance(tool_name, str) or not tool_name:
            raise ValueError("tool_start event requires tool_call_id and tool_name")
        if not isinstance(args, dict):
            raise ValueError("tool_start event requires dict args")
        return SubagentEvent(
            task_id=task_id, seq=seq, kind=KIND_TOOL_START,
            tool_call_id=call_id, tool_name=tool_name, args=args,
        )
    if kind == KIND_TOOL_END:
        call_id = item.get("tool_call_id")
        content = item.get("content")
        if not isinstance(call_id, str) or not call_id or not isinstance(content, str):
            raise ValueError("tool_end event requires tool_call_id and string content")
        return SubagentEvent(
            task_id=task_id, seq=seq, kind=KIND_TOOL_END,
            tool_call_id=call_id, content=content,
        )
    raise ValueError(f"unknown subagent event kind: {kind!r}")


async def append_events(
    session: AsyncSession,
    *,
    session_id: str,
    task_id: str,
    owner_instance_id: str,
    events: list[dict],
    meta: dict | None = None,
) -> list[SubagentEvent]:
    """在父会话行锁内校验任务仍属主 running,按序递增 seq 批量追加可见事件并按需同步 meta。"""
    if not events and meta is None:
        return []
    rows: list[SubagentEvent] = []
    async with session_write(session, session_id):
        task = await session.scalar(
            select(BackgroundTask)
            .where(BackgroundTask.id == task_id, BackgroundTask.session_id == session_id)
            .with_for_update()
        )
        if task is None or task.status != "running":
            raise TaskInactive("subagent task is no longer running")
        if owner_instance_id and task.owner_instance_id != owner_instance_id:
            raise TaskInactive("subagent task owner revoked")
        if events:
            last = await session.scalar(
                select(SubagentEvent.seq)
                .where(SubagentEvent.task_id == task_id)
                .order_by(SubagentEvent.seq.desc())
                .limit(1)
                .with_for_update()
            )
            next_seq = (last or 0) + 1
            for offset, item in enumerate(events):
                rows.append(_build_row(task_id, next_seq + offset, item))
            session.add_all(rows)
        if meta is not None and task.meta != meta:
            await session.execute(
                update(BackgroundTask)
                .where(BackgroundTask.id == task_id, BackgroundTask.status == "running")
                .values(meta=meta)
            )
    return rows


async def list_events(
    session: AsyncSession,
    task_id: str,
    *,
    after_seq: int = 0,
    limit: int = 100,
) -> tuple[list[SubagentEvent], bool]:
    cap = max(1, min(limit, 500))
    result = await session.execute(
        select(SubagentEvent)
        .where(SubagentEvent.task_id == task_id, SubagentEvent.seq > after_seq)
        .order_by(SubagentEvent.seq.asc())
        .limit(cap + 1)
    )
    rows = list(result.scalars())
    has_more = len(rows) > cap
    return rows[:cap], has_more


async def last_seq(session: AsyncSession, task_id: str) -> int:
    val = await session.scalar(
        select(SubagentEvent.seq)
        .where(SubagentEvent.task_id == task_id)
        .order_by(SubagentEvent.seq.desc())
        .limit(1)
    )
    return int(val or 0)


async def stage_delete_session_subagent_events(session: AsyncSession, session_id: str) -> None:
    """在删会话事务中先于 background_tasks 清理本会话所有子任务事件。"""
    task_ids = list(
        await session.scalars(select(BackgroundTask.id).where(BackgroundTask.session_id == session_id))
    )
    if task_ids:
        await session.execute(delete(SubagentEvent).where(SubagentEvent.task_id.in_(task_ids)))
