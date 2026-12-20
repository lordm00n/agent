"""background_tasks 表存取层(store):任务 CRUD、未投递查询、启动中断清扫。"""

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
    meta: dict | None = None,
    task_id: str | None = None,
    owner_instance_id: str = "",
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
        meta=meta,
        status="running",
        owner_instance_id=owner_instance_id,
        notice_delivered=False,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def update_task_meta(session: AsyncSession, task_id: str, meta: dict) -> BackgroundTask | None:
    res = await session.execute(update(BackgroundTask).where(BackgroundTask.id == task_id).values(meta=meta))
    await session.commit()
    return await get_task(session, task_id) if res.rowcount == 1 else None


async def get_task(session: AsyncSession, task_id: str) -> BackgroundTask | None:
    return await session.get(BackgroundTask, task_id, populate_existing=True)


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


async def list_session_tasks_to_stop(session: AsyncSession, session_id: str) -> list[BackgroundTask]:
    """心跳失联时 Reaper 能标记 interrupted,却不能确认工具协程已经退出。"""
    rows = await session.scalars(
        select(BackgroundTask).where(
            BackgroundTask.session_id == session_id, BackgroundTask.status.in_(("running", "interrupted"))
        )
    )
    return list(rows)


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
    """第一终局者胜:条件 UPDATE(CAS)仅允许 running 进终局,防止完成/取消/Reaper 并发覆写。"""
    res = await session.execute(
        update(BackgroundTask)
        .where(BackgroundTask.id == task_id, BackgroundTask.status == "running")
        .values(status=status, result=result, error=error, finished_at=func.now())
    )
    if res.rowcount != 1:
        await session.commit()
        return None
    await session.commit()
    return await get_task(session, task_id)


async def list_undelivered_terminal_tasks(session: AsyncSession, session_id: str) -> list[BackgroundTask]:
    result = await session.execute(
        select(BackgroundTask)
        .where(
            BackgroundTask.session_id == session_id,
            BackgroundTask.status != "running",
            BackgroundTask.notice_delivered.is_(False),
        )
        .order_by(BackgroundTask.finished_at, BackgroundTask.id)
    )
    return list(result.scalars())


async def stage_mark_delivered(session: AsyncSession, session_id: str, task_ids: list[str], wakeup_run_id: str) -> bool:
    """只认仍未投递的终局任务;任一项已变化,由建 run 事务整体回滚。"""
    result = await session.execute(
        update(BackgroundTask)
        .where(
            BackgroundTask.id.in_(task_ids),
            BackgroundTask.session_id == session_id,
            BackgroundTask.status != "running",
            BackgroundTask.notice_delivered.is_(False),
        )
        .values(notice_delivered=True, wakeup_run_id=wakeup_run_id)
    )
    return result.rowcount == len(task_ids)


async def list_running_task_owners(session: AsyncSession) -> list[tuple[str, str]]:
    """Reaper 巡检用:走 (status, owner_instance_id) 覆盖索引读所有 running 任务属主。"""
    result = await session.execute(
        select(BackgroundTask.id, BackgroundTask.owner_instance_id).where(BackgroundTask.status == "running")
    )
    return [(row[0], row[1]) for row in result.all()]


async def interrupt_tasks_by_ids(
    session: AsyncSession,
    task_ids: list[str],
    *,
    error: str = "instance lost",
) -> int:
    """Reaper 回收失联实例的 running 任务:保留 notice_delivered=False 待下次静默带入。"""
    if not task_ids:
        return 0
    now = await session.scalar(select(func.now()))
    res = await session.execute(
        update(BackgroundTask)
        .where(BackgroundTask.id.in_(task_ids), BackgroundTask.status == "running")
        .values(status="interrupted", error=error, notice_delivered=False, finished_at=now)
    )
    await session.commit()
    return int(res.rowcount or 0)


async def interrupt_instance_tasks(
    session: AsyncSession,
    owner_instance_id: str,
    *,
    error: str = "server shutdown",
) -> int:
    """优雅停机兜底:仅清理当前实例名下残余 running 任务,绝不触碰其他健康实例。"""
    if not owner_instance_id:
        return 0
    now = await session.scalar(select(func.now()))
    res = await session.execute(
        update(BackgroundTask)
        .where(BackgroundTask.status == "running", BackgroundTask.owner_instance_id == owner_instance_id)
        .values(status="interrupted", error=error, notice_delivered=False, finished_at=now)
    )
    await session.commit()
    return int(res.rowcount or 0)


async def stage_delete_session_tasks(session: AsyncSession, session_id: str) -> None:
    await session.execute(delete(BackgroundTask).where(BackgroundTask.session_id == session_id))
