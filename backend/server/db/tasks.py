"""background_tasks 表存取层(store):任务 CRUD、未投递查询、启动中断清扫。"""

from dataclasses import dataclass

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import Agent, BackgroundTask, ChatSession, Message, Run
from server.db.session_lock import SessionBusy, session_write


SUBAGENT_MAX_FOLLOWUPS = 5


class SubagentQuotaExceeded(Exception):
    """子任务并发、单轮累计或单 SubAgent 追问次数超限。"""


class SubagentNotFound(Exception):
    """目标 SubAgent 不存在或不属于当前父会话。"""


class SubagentBusy(Exception):
    """目标 SubAgent 仍在运行中,拒绝并发追问。"""


@dataclass(frozen=True)
class SubagentRegistration:
    """一次 sub_agent 派发/追问在父行锁事务内落库后的完整关联句柄。"""

    task: BackgroundTask
    subagent_id: str
    sub_run_id: str
    name: str
    turn: int
    tools: tuple[str, ...] | None = None
    skills: tuple[str, ...] | None = None


def _meta_str_tuple(meta: dict, key: str) -> tuple[str, ...] | None:
    val = meta.get(key)
    return tuple(val) if isinstance(val, list) else None


async def create_subagent_task_locked(
    session: AsyncSession,
    *,
    task_id: str,
    session_id: str,
    user_id: str,
    agent_id: str,
    origin_run_id: str,
    tool_call_id: str,
    args: dict,
    meta: dict,
    owner_instance_id: str = "",
    subagent_id: str | None = None,
    sub_run_id: str | None = None,
    tools: list[str] | None = None,
    skills: list[str] | None = None,
    max_concurrent: int = 4,
    max_per_run: int = 8,
    max_followups: int = SUBAGENT_MAX_FOLLOWUPS,
) -> SubagentRegistration:
    """在父→子会话行锁内核验父 Run、额度与子状态,同事务建隐藏子会话/子 Run/首条 user 消息与父 BackgroundTask。"""
    async with session_write(session, session_id, user_id):
        existing = await session.get(BackgroundTask, task_id, populate_existing=True)
        if existing is not None:
            if (
                existing.session_id == session_id
                and existing.origin_run_id == origin_run_id
                and existing.tool_call_id == tool_call_id
            ):
                ex_meta = existing.meta or {}
                ex_subagent_id = str(ex_meta.get("subagent_id") or existing.id)
                ex_sub_sess = await session.get(ChatSession, ex_subagent_id)
                ex_sess_meta = (ex_sub_sess.meta or {}) if ex_sub_sess is not None else {}
                return SubagentRegistration(
                    task=existing,
                    subagent_id=ex_subagent_id,
                    sub_run_id=str(ex_meta.get("subagent_run_id") or ""),
                    name=str(existing.args.get("name") or ex_meta.get("name") or "SubAgent"),
                    turn=int(ex_meta.get("turn") or 1),
                    tools=_meta_str_tuple(ex_sess_meta, "tools"),
                    skills=_meta_str_tuple(ex_sess_meta, "skills"),
                )
            raise SessionBusy("subagent task id conflict")

        run_row = (
            await session.execute(
                select(Run.status, Run.owner_instance_id)
                .where(Run.id == origin_run_id, Run.session_id == session_id)
                .with_for_update()
            )
        ).one_or_none()
        if run_row is None or run_row.status != "running":
            raise SessionBusy("父任务已结束或已停止，无法派生新的子任务。")
        if owner_instance_id and run_row.owner_instance_id and run_row.owner_instance_id != owner_instance_id:
            raise SessionBusy("父任务执行权已转移，无法派生新的子任务。")

        running_count = int(
            await session.scalar(
                select(func.count(BackgroundTask.id)).where(
                    BackgroundTask.session_id == session_id,
                    BackgroundTask.tool_name == "sub_agent",
                    BackgroundTask.status == "running",
                )
            )
            or 0
        )
        if running_count >= max_concurrent:
            raise SubagentQuotaExceeded(
                f"已有 {running_count} 个子任务在运行（上限 {max_concurrent} 个），请等待其中一个结束后再派生。"
            )

        per_run_count = int(
            await session.scalar(
                select(func.count(BackgroundTask.id)).where(
                    BackgroundTask.session_id == session_id,
                    BackgroundTask.origin_run_id == origin_run_id,
                    BackgroundTask.tool_name == "sub_agent",
                )
            )
            or 0
        )
        if per_run_count >= max_per_run:
            raise SubagentQuotaExceeded(
                f"本轮已累计派生 {per_run_count} 个子任务（上限 {max_per_run} 个），请基于已有结果完成当前工作。"
            )

        task_prompt = str(args["task"])
        resolved_sub_run_id = sub_run_id or Run.new_id()
        if subagent_id:
            # 锁序固定为 父会话 -> 子会话(与 delete_session 一致)
            sub_sess = await session.scalar(
                select(ChatSession).where(ChatSession.id == subagent_id).with_for_update()
            )
            if (
                sub_sess is None
                or sub_sess.user_id != user_id
                or sub_sess.parent_session_id != session_id
                or sub_sess.trigger != "subagent"
            ):
                raise SubagentNotFound("未找到对应的 SubAgent，请检查 subagent_id 或新建 SubAgent。")
            active_child = await session.scalar(
                select(Run.id)
                .where(Run.session_id == subagent_id, Run.status == "running")
                .limit(1)
                .with_for_update()
            )
            if active_child is not None:
                raise SubagentBusy("该 SubAgent 仍在运行中，请等待其完成后再追问。")
            last_run_seq = int(
                await session.scalar(
                    select(Run.seq)
                    .where(Run.session_id == subagent_id)
                    .order_by(Run.seq.desc())
                    .limit(1)
                    .with_for_update()
                )
                or 0
            )
            if last_run_seq >= 1 + max_followups:
                raise SubagentQuotaExceeded(
                    f"该 SubAgent 已达到最大追问次数（{max_followups} 次），请基于已有结果汇总或新建 SubAgent。"
                )
            resolved_subagent_id = subagent_id
            resolved_name = sub_sess.title or "SubAgent"
            turn = last_run_seq + 1
            prev_meta = dict(sub_sess.meta or {})
            resolved_tools = list(tools) if tools is not None else (
                list(prev_meta["tools"]) if isinstance(prev_meta.get("tools"), list) else None
            )
            resolved_skills = list(skills) if skills is not None else (
                list(prev_meta["skills"]) if isinstance(prev_meta.get("skills"), list) else None
            )
            if tools is not None or skills is not None:
                if tools is not None:
                    prev_meta["tools"] = list(tools)
                if skills is not None:
                    prev_meta["skills"] = list(skills)
                sub_sess.meta = prev_meta
            last_msg_seq = int(
                await session.scalar(
                    select(Message.seq)
                    .where(Message.session_id == subagent_id)
                    .order_by(Message.seq.desc())
                    .limit(1)
                    .with_for_update()
                )
                or 0
            )
            next_msg_seq = last_msg_seq + 1
        else:
            parent_sess = await session.get(ChatSession, session_id)
            resolved_subagent_id = task_id
            resolved_name = str(args["name"])
            turn = 1
            next_msg_seq = 1
            resolved_tools = list(tools) if tools is not None else None
            resolved_skills = list(skills) if skills is not None else None
            session_meta: dict = {}
            if resolved_tools is not None:
                session_meta["tools"] = resolved_tools
            if resolved_skills is not None:
                session_meta["skills"] = resolved_skills
            session.add(
                ChatSession(
                    id=resolved_subagent_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    title=resolved_name,
                    mode=parent_sess.mode if parent_sess is not None else "sandbox",
                    workspace_dir=parent_sess.workspace_dir if parent_sess is not None else None,
                    trigger="subagent",
                    parent_session_id=session_id,
                    parent_agent_id=agent_id,
                    meta=session_meta or None,
                )
            )
            await session.flush()

        session.add(
            Run(
                id=resolved_sub_run_id,
                session_id=resolved_subagent_id,
                seq=turn,
                trigger="subagent",
                prompt=task_prompt,
                status="running",
                owner_instance_id=owner_instance_id,
            )
        )
        await session.flush()
        session.add(
            Message(
                id=Message.new_id(),
                session_id=resolved_subagent_id,
                run_id=resolved_sub_run_id,
                seq=next_msg_seq,
                role="user",
                content=task_prompt,
            )
        )

        stored_args: dict = {"name": resolved_name, "task": task_prompt}
        if subagent_id:
            stored_args["subagent_id"] = resolved_subagent_id
        if tools is not None:
            stored_args["tools"] = list(tools)
        if skills is not None:
            stored_args["skills"] = list(skills)
        stored_meta = {
            **meta,
            "task_id": task_id,
            "subagent_id": resolved_subagent_id,
            "subagent_run_id": resolved_sub_run_id,
            "turn": turn,
            "name": resolved_name,
        }
        row = BackgroundTask(
            id=task_id,
            session_id=session_id,
            user_id=user_id,
            agent_id=agent_id,
            origin_run_id=origin_run_id,
            tool_call_id=tool_call_id,
            tool_name="sub_agent",
            args=stored_args,
            meta=stored_meta,
            status="running",
            owner_instance_id=owner_instance_id,
            notice_delivered=False,
        )
        session.add(row)
        await session.flush()
    await session.refresh(row)
    return SubagentRegistration(
        task=row,
        subagent_id=resolved_subagent_id,
        sub_run_id=resolved_sub_run_id,
        name=resolved_name,
        turn=turn,
        tools=tuple(resolved_tools) if resolved_tools is not None else None,
        skills=tuple(resolved_skills) if resolved_skills is not None else None,
    )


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


async def update_running_task_meta(session: AsyncSession, task_id: str, meta: dict) -> BackgroundTask | None:
    """仅当任务仍在 running 时更新 meta(防终局后迟到动作覆写)。"""
    res = await session.execute(
        update(BackgroundTask)
        .where(BackgroundTask.id == task_id, BackgroundTask.status == "running")
        .values(meta=meta)
    )
    await session.commit()
    return await get_task(session, task_id) if res.rowcount == 1 else None


async def get_latest_subagent_task(
    session: AsyncSession, session_id: str, subagent_id: str
) -> BackgroundTask | None:
    """查父会话内某个 subagent_id 最新一轮的 BackgroundTask(按单调递增 turn 排序,免疫同秒 created_at 碰撞)。"""
    rows = await list_session_tasks(session, session_id)
    matched = [
        row
        for row in rows
        if row.tool_name == "sub_agent" and ((row.meta or {}).get("subagent_id") or row.id) == subagent_id
    ]
    if not matched:
        return None
    return max(matched, key=lambda r: (int((r.meta or {}).get("turn") or 0), r.created_at, r.id))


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


async def list_run_tasks(session: AsyncSession, session_id: str, origin_run_id: str) -> list[BackgroundTask]:
    """查询单次父 Run 派生的全部后台任务(含 sub_agent 及普通后台工具)。"""
    rows = await session.scalars(
        select(BackgroundTask)
        .where(BackgroundTask.session_id == session_id, BackgroundTask.origin_run_id == origin_run_id)
        .order_by(BackgroundTask.created_at, BackgroundTask.id)
    )
    return list(rows)


async def list_run_tasks_to_stop(session: AsyncSession, session_id: str, origin_run_id: str) -> list[BackgroundTask]:
    """查询单次父 Run 派生的所有需要停止的存活/待确认任务。"""
    rows = await session.scalars(
        select(BackgroundTask).where(
            BackgroundTask.session_id == session_id,
            BackgroundTask.origin_run_id == origin_run_id,
            BackgroundTask.status.in_(("running", "interrupted")),
        )
    )
    return list(rows)


def _undelivered(session_id: str):
    return select(BackgroundTask).where(
        BackgroundTask.session_id == session_id,
        BackgroundTask.notice_delivered.is_(False),
    )


def pending_results(session_id: str):
    return _undelivered(session_id).where(BackgroundTask.status.in_(("completed", "failed")))


async def list_undelivered_task_results(
    session: AsyncSession, session_id: str, *, current: bool = False,
) -> list[BackgroundTask]:
    """忙时安全点专用:不含 cancelled/interrupted 静默终局。"""
    stmt = pending_results(session_id).order_by(BackgroundTask.finished_at, BackgroundTask.id)
    rows = await session.scalars(stmt.with_for_update().execution_options(populate_existing=True) if current else stmt)
    return list(rows)


def _wakeup_candidates(session_id: str):
    # 普通工具的静默终局可随其他结果一起交付;子任务还要排除已取消的父 Run。
    cancelled_parent = select(Run.id).where(
        Run.id == BackgroundTask.origin_run_id, Run.status == "cancelled",
    ).exists()
    return _undelivered(session_id).where(
        BackgroundTask.status != "running",
        or_(
            BackgroundTask.tool_name != "sub_agent",
            and_(BackgroundTask.status.in_(("completed", "failed")), ~cancelled_parent),
        ),
    )


def _has_wakeup(session_id: str):
    return _wakeup_candidates(session_id).where(BackgroundTask.status.in_(("completed", "failed"))).exists()


async def has_wakeup(session: AsyncSession, session_id: str) -> bool:
    return bool(await session.scalar(select(_has_wakeup(session_id))))


async def wakeup_context(session: AsyncSession, session_id: str):
    """租约下预检只读启动信息,大字段 result 留到真正领取时再取。"""
    running = select(Run.id).where(Run.session_id == session_id, Run.status == "running").exists()
    result = await session.execute(
        select(ChatSession, Agent.agents_md_hash).join(Agent, Agent.id == ChatSession.agent_id)
        .where(ChatSession.id == session_id, ~running, _has_wakeup(session_id))
    )
    return result.one_or_none()


async def list_wakeup_eligible_tasks(
    session: AsyncSession, session_id: str, *, current: bool = False,
) -> list[BackgroundTask]:
    stmt = _wakeup_candidates(session_id).order_by(BackgroundTask.finished_at, BackgroundTask.id)
    return list(await session.scalars(stmt.with_for_update() if current else stmt))


async def list_sessions_with_pending_subagent_wakeups(session: AsyncSession, limit: int = 50) -> list[str]:
    """漏唤醒补偿巡检:走 idx_bg_pending_tool 找存在未投递 completed/failed 子任务的会话。"""
    rows = await session.scalars(
        select(BackgroundTask.session_id)
        .where(
            BackgroundTask.tool_name == "sub_agent",
            BackgroundTask.notice_delivered.is_(False),
            BackgroundTask.status.in_(("completed", "failed")),
        )
        .distinct()
        .limit(limit)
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
        _undelivered(session_id).where(BackgroundTask.status != "running")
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
