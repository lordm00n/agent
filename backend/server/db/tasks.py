"""background_tasks 表存取层(store):任务 CRUD、未投递查询、启动中断清扫。"""

from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import BackgroundTask


async def create_task(
    session: AsyncSession,
    *,
    session_id: str,
    user_id: str,
    agent_id: str,
    origin_run_id: str,
    tool_call_id: str,
    tool_name: str,
    args: dict,
    task_id: str | None = None,
) -> BackgroundTask:
    row = BackgroundTask(
        id=task_id or BackgroundTask.new_id(),
        session_id=session_id,
        user_id=user_id,
        agent_id=agent_id,
        origin_run_id=origin_run_id,
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        args=args,
        status="running",
        notice_delivered=False,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def get_task(session: AsyncSession, task_id: str) -> BackgroundTask | None:
    return await session.get(BackgroundTask, task_id)


async def get_owned_task(session: AsyncSession, user_id: str, task_id: str) -> BackgroundTask | None:
    row = await session.get(BackgroundTask, task_id)
    return row if row is not None and row.user_id == user_id else None


async def list_session_tasks(session: AsyncSession, session_id: str) -> list[BackgroundTask]:
    result = await session.execute(
        select(BackgroundTask)
        .where(BackgroundTask.session_id == session_id)
        .order_by(BackgroundTask.created_at, BackgroundTask.id)
    )
    return list(result.scalars())


async def count_running_by_session(session: AsyncSession, session_ids: list[str]) -> dict[str, int]:
    if not session_ids:
        return {}
    result = await session.execute(
        select(BackgroundTask.session_id, func.count(BackgroundTask.id))
        .where(BackgroundTask.session_id.in_(session_ids), BackgroundTask.status == "running")
        .group_by(BackgroundTask.session_id)
    )
    return {sid: int(cnt) for sid, cnt in result.all()}


async def finish_task(
    session: AsyncSession,
    task_id: str,
    *,
    status: str,
    result: str | None = None,
    error: str | None = None,
) -> BackgroundTask | None:
    """第一终局者胜:仅 running 可进终局,防止完成与取消竞态覆写。"""
    row = await session.get(BackgroundTask, task_id)
    if row is None or row.status != "running":
        return None
    row.status = status
    row.result = result
    row.error = error
    row.finished_at = datetime.now()
    await session.commit()
    return row


async def list_undelivered_terminal_tasks(session: AsyncSession, session_id: str) -> list[BackgroundTask]:
    result = await session.execute(
        select(BackgroundTask)
        .where(
            BackgroundTask.session_id == session_id,
            BackgroundTask.status != "running",
            BackgroundTask.notice_delivered.is_(False),
        )
        .order_by(BackgroundTask.created_at, BackgroundTask.id)
    )
    return list(result.scalars())


async def stage_mark_delivered(session: AsyncSession, task_ids: list[str], wakeup_run_id: str) -> None:
    """在调用方事务内标记已投递(只 flush 不 commit),与建 run 同事务提交。"""
    if not task_ids:
        return
    await session.execute(
        update(BackgroundTask)
        .where(BackgroundTask.id.in_(task_ids))
        .values(notice_delivered=True, wakeup_run_id=wakeup_run_id)
    )
    await session.flush()


async def interrupt_stale_tasks(session: AsyncSession) -> int:
    """启动清扫:服务重启后残余 running 统一翻 interrupted,保留 notice_delivered=False 待下次静默带入。"""
    result = await session.execute(select(BackgroundTask).where(BackgroundTask.status == "running"))
    stale = list(result.scalars())
    now = datetime.now()
    for row in stale:
        row.status = "interrupted"
        row.error = "server restarted"
        row.notice_delivered = False
        row.finished_at = now
    await session.commit()
    return len(stale)


async def stage_delete_session_tasks(session: AsyncSession, session_id: str) -> None:
    await session.execute(delete(BackgroundTask).where(BackgroundTask.session_id == session_id))
