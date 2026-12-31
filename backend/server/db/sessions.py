"""sessions/runs 表存取层(store):唯一碰 SQL 的地方,session 由调用方传入。"""

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.db import attachments as att_store
from server.db import messages as msg_store
from server.db import sandboxes as sandbox_store
from server.db import tasks as task_store
from server.db.models import Agent, ChatSession, Compaction, Message, Run
from server.db.session_lock import SessionBusy, SessionGone, retry_lock_conflicts, session_write


def _attach_refs_to_user_msg(initial_messages: list, refs: list[dict]) -> None:
    if not refs:
        return
    for msg in reversed(initial_messages):
        if msg.get("role") == "user" and not msg.get("subtype"):
            msg["attachments"] = refs
            return


async def create_session_and_run(
    session: AsyncSession,
    user_id: str,
    agent_id: str,
    title: str,
    prompt: str,
    initial_messages: list,
    session_id: str | None = None,
    mode: str = "sandbox",
    workspace_dir: str | None = None,
    *,
    model: str | None = None,
    trigger: str = "user",
    parent_session_id: str | None = None,
    parent_agent_id: str | None = None,
    run_id: str | None = None,
    owner_instance_id: str = "",
    seqs_out: list[int] | None = None,
    bind_attachment_ids: list[str] | None = None,
    attachments_out: list[dict] | None = None,
):
    """同事务建 session + 首个 run(seq=1, running) + 绑定附件 + 初始消息(按序逐条)。

    prompt 存用户原文(展示/标题),initial_messages 是实际发 LLM 的初始消息
    (新 session 时可含 hook 注入的 context 与首条 user)。
    session_id/run_id 可由调用方预生成(run 前要先按它 ensure 沙箱或组装 registry,见 runner)。
    传入 seqs_out 时在 commit 后回填新建消息的 seq,免去提交后再查库。
    """
    sess = ChatSession(
        id=session_id or ChatSession.new_id(),
        user_id=user_id,
        agent_id=agent_id,
        title=title,
        mode=mode,
        workspace_dir=workspace_dir,
        meta={"model": model} if model else None,
        trigger=trigger,
        parent_session_id=parent_session_id,
        parent_agent_id=parent_agent_id,
    )
    run = Run(
        id=run_id or Run.new_id(),
        session_id=sess.id,
        seq=1,
        trigger=trigger,
        prompt=prompt,
        status="running",
        owner_instance_id=owner_instance_id,
    )
    session.add_all([sess, run])
    await session.flush()
    bound_refs: list[dict] = []
    if bind_attachment_ids:
        try:
            bound_refs = await att_store.stage_bind_attachments(session, user_id, sess.id, bind_attachment_ids)
        except Exception:
            await session.rollback()
            raise
        _attach_refs_to_user_msg(initial_messages, bound_refs)
    staged_seqs = await msg_store.stage_initial_messages(session, sess.id, run.id, initial_messages, new_session=True)
    await session.commit()
    if seqs_out is not None:
        seqs_out.extend(staged_seqs)
    if attachments_out is not None:
        attachments_out.extend(bound_refs)
    return sess, run


async def create_run(
    session: AsyncSession,
    sess: ChatSession,
    prompt: str,
    initial_messages: list,
    *,
    model: str | None = None,
    trigger: str = "user",
    deliver_task_ids: list[str] | None = None,
    run_id: str | None = None,
    owner_instance_id: str = "",
    seqs_out: list[int] | None = None,
    bind_attachment_ids: list[str] | None = None,
    attachments_out: list[dict] | None = None,
) -> Run:
    """在已有 session 下建 run(run seq 取最大值 +1),同事务原子绑定附件、写初始消息并标记已投递任务。"""
    bound_refs: list[dict] = []
    async with session_write(session, sess.id, sess.user_id):
        # 预检与待投递任务查询可能早已建立旧快照;锁后用当前读复核并取号。
        if await has_running_run(session, sess.id, for_update=True):
            raise SessionBusy("Session already has a running run; wait for it to finish and retry.")
        if model:
            locked_sess = await session.get(ChatSession, sess.id)
            if locked_sess is not None:
                prev_meta = dict(locked_sess.meta or {})
                if prev_meta.get("model") != model:
                    prev_meta["model"] = model
                    locked_sess.meta = prev_meta
                    sess.meta = prev_meta
        last = await session.scalar(
            select(Run.seq).where(Run.session_id == sess.id)
            .order_by(Run.seq.desc()).limit(1).with_for_update()
        )
        run = Run(
            id=run_id or Run.new_id(),
            session_id=sess.id,
            seq=(last or 0) + 1,
            trigger=trigger,
            prompt=prompt,
            status="running",
            owner_instance_id=owner_instance_id,
        )
        session.add(run)
        await session.flush()
        if bind_attachment_ids:
            bound_refs = await att_store.stage_bind_attachments(session, sess.user_id, sess.id, bind_attachment_ids)
            _attach_refs_to_user_msg(initial_messages, bound_refs)
        staged_seqs = await msg_store.stage_initial_messages(session, sess.id, run.id, initial_messages)
        if deliver_task_ids and not await task_store.stage_mark_delivered(session, sess.id, deliver_task_ids, run.id):
            raise SessionBusy("Task results changed; refresh the session and retry.")
    if seqs_out is not None:
        seqs_out.extend(staged_seqs)
    if attachments_out is not None:
        attachments_out.extend(bound_refs)
    return run


async def get_owned_session(session: AsyncSession, user_id: str, session_id: str) -> ChatSession | None:
    sess = await session.get(ChatSession, session_id)
    return sess if sess is not None and sess.user_id == user_id else None


async def get_run(session: AsyncSession, run_id: str) -> Run | None:
    return await session.get(Run, run_id, populate_existing=True)


async def lock_run_owner(session: AsyncSession, run_id: str):
    """流式发布只需属主和状态;共享锁一直持有到 XADD 完成。"""
    result = await session.execute(
        select(Run.status, Run.owner_instance_id).where(Run.id == run_id).with_for_update(read=True)
    )
    return result.one_or_none()


async def get_owned_run(session: AsyncSession, user_id: str, run_id: str):
    """返回 (run, session);不存在或不属于该用户返回 None(路由统一 404)。"""
    run = await get_run(session, run_id)
    if run is None:
        return None
    sess = await session.get(ChatSession, run.session_id)
    if sess is None or sess.user_id != user_id:
        return None
    return run, sess


async def list_runs(session: AsyncSession, session_id: str) -> list[Run]:
    result = await session.execute(select(Run).where(Run.session_id == session_id).order_by(Run.seq))
    return list(result.scalars())


async def resolve_session_origins(session: AsyncSession, sessions: list[ChatSession]) -> dict[str, dict]:
    """批量解析 A2A 子会话的主会话标题、存在性与主 Agent 名称(避免 N+1 查询)。"""
    a2a_sessions = [s for s in sessions if s.trigger == "a2a"]
    if not a2a_sessions:
        return {}
    parent_sids = {s.parent_session_id for s in a2a_sessions if s.parent_session_id}
    parent_aids = {s.parent_agent_id for s in a2a_sessions if s.parent_agent_id}
    parent_titles: dict[str, str] = {}
    if parent_sids:
        rows = (
            await session.execute(select(ChatSession.id, ChatSession.title).where(ChatSession.id.in_(parent_sids)))
        ).all()
        parent_titles = {sid: title for sid, title in rows}
    parent_agents: dict[str, str] = {}
    if parent_aids:
        rows = (await session.execute(select(Agent.id, Agent.name).where(Agent.id.in_(parent_aids)))).all()
        parent_agents = {aid: name for aid, name in rows}
    origins: dict[str, dict] = {}
    for s in a2a_sessions:
        exists = bool(s.parent_session_id and s.parent_session_id in parent_titles)
        origins[s.id] = {
            "parent_agent_name": parent_agents.get(s.parent_agent_id) if s.parent_agent_id else None,
            "parent_session_title": parent_titles.get(s.parent_session_id) if exists else None,
            "parent_session_exists": exists,
        }
    return origins


async def list_sessions(session: AsyncSession, user_id: str, agent_id: str | None = None):
    """返回 [(session, latest_run, active_run_id, running_task_count)],按 updated_at 倒序(排除隐藏 subagent 子会话)。"""
    # 走 (session_id, seq) 的末项,避免每个会话单独取回全部历史 prompt。
    latest_id = (
        select(Run.id).where(Run.session_id == ChatSession.id)
        .order_by(Run.seq.desc()).limit(1).correlate(ChatSession).scalar_subquery()
    )
    stmt = (
        select(ChatSession, Run).outerjoin(Run, Run.id == latest_id)
        .where(ChatSession.user_id == user_id, ChatSession.trigger != "subagent")
    )
    if agent_id:
        stmt = stmt.where(ChatSession.agent_id == agent_id)
    result = await session.execute(stmt.order_by(ChatSession.updated_at.desc(), ChatSession.id))
    sessions = result.all()
    running_counts = await task_store.count_running_by_session(session, [s.id for s, _ in sessions])
    rows = []
    for sess, latest in sessions:
        active_id = latest.id if latest is not None and latest.status == "running" else None
        rows.append((sess, latest, active_id, running_counts.get(sess.id, 0)))
    return rows


async def has_running_run(session: AsyncSession, session_id: str, *, for_update: bool = False) -> bool:
    stmt = select(Run.id).where(Run.session_id == session_id, Run.status == "running").limit(1)
    found = await session.scalar(stmt.with_for_update() if for_update else stmt)
    return found is not None


@retry_lock_conflicts
async def finish_run(session: AsyncSession, run_id: str, status: str, error=None) -> bool:
    """终局更新(第一终局者胜):条件 UPDATE(CAS)仅允许 running 进终局;同事务刷 session.updated_at。
    只翻状态 —— 消息已逐条落在 messages 表,这里不再写内容。"""
    # 只读不可变的关联 ID,锁顺序与建 run 和删除一致,避免 runs → sessions 反向等待。
    session_id = await session.scalar(select(Run.session_id).where(Run.id == run_id))
    if session_id is None:
        await session.commit()
        return False
    try:
        async with session_write(session, session_id):
            res = await session.execute(
                update(Run)
                .where(Run.id == run_id, Run.status == "running")
                .values(status=status, error=error, finished_at=func.now())
            )
            if res.rowcount != 1:
                return False
            # 复用终局时间,避免两条 UPDATE 跨秒或 Python 回绑补微秒影响同秒排序。
            finished_at = select(Run.finished_at).where(Run.id == run_id).scalar_subquery()
            await session.execute(
                update(ChatSession).where(ChatSession.id == session_id).values(updated_at=finished_at)
            )
            # SQL 表达式会使已加载的时间列过期;只回填调用方持有的对象,避免异步懒加载。
            for model, key, field in ((Run, run_id, "finished_at"), (ChatSession, session_id, "updated_at")):
                cached = session.identity_map.get(session.identity_key(model, key))
                if cached is not None:
                    await session.refresh(cached, ["created_at", field])
    except SessionGone:
        return False
    return True


async def list_running_run_owners(session: AsyncSession) -> list[tuple[str, str]]:
    """Reaper 巡检用:走 (status, owner_instance_id) 覆盖索引读所有 running run 的属主。"""
    result = await session.execute(select(Run.id, Run.owner_instance_id).where(Run.status == "running"))
    return [(row[0], row[1]) for row in result.all()]


async def interrupt_runs_by_ids(
    session: AsyncSession,
    run_ids: list[str],
    *,
    error: str = "instance lost",
) -> int:
    """Reaper 回收失联实例的 running run:条件 UPDATE 防覆写刚刚正常结束的 run。"""
    if not run_ids:
        return 0
    now = await session.scalar(select(func.now()))
    res = await session.execute(
        update(Run)
        .where(Run.id.in_(run_ids), Run.status == "running")
        .values(status="interrupted", error=error, finished_at=now)
    )
    await session.commit()
    return int(res.rowcount or 0)


async def interrupt_instance_runs(
    session: AsyncSession,
    owner_instance_id: str,
    *,
    error: str = "server shutdown",
) -> int:
    """优雅停机兜底:仅清理当前实例名下残余 running run,绝不触碰其他健康实例。"""
    if not owner_instance_id:
        return 0
    now = await session.scalar(select(func.now()))
    res = await session.execute(
        update(Run)
        .where(Run.status == "running", Run.owner_instance_id == owner_instance_id)
        .values(status="interrupted", error=error, finished_at=now)
    )
    await session.commit()
    return int(res.rowcount or 0)


async def delete_session(session: AsyncSession, user_id: str, session_id: str) -> bool:
    if await get_owned_session(session, user_id, session_id) is None:
        return False
    try:
        async with session_write(session, session_id, user_id):
            # 锁序统一为 父会话 -> 子会话(按 id 升序),与追问登记一致,杜绝死锁
            child_ids = list(
                await session.scalars(
                    select(ChatSession.id)
                    .where(ChatSession.parent_session_id == session_id, ChatSession.trigger == "subagent")
                    .order_by(ChatSession.id)
                    .with_for_update()
                )
            )
            all_ids = [session_id, *child_ids]
            await sandbox_store.delete_session_records(session, session_id)
            await task_store.stage_delete_session_tasks(session, session_id)
            await att_store.stage_delete_session_attachments(session, all_ids)
            await session.execute(delete(Compaction).where(Compaction.session_id.in_(all_ids)))
            await session.execute(delete(Message).where(Message.session_id.in_(all_ids)))
            await session.execute(delete(Run).where(Run.session_id.in_(all_ids)))
            await session.execute(delete(ChatSession).where(ChatSession.id.in_(all_ids)))
    except SessionGone:
        return False
    return True
