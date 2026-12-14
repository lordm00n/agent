"""sessions/runs 表存取层(store):唯一碰 SQL 的地方,session 由调用方传入。"""

from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db import messages as msg_store
from server.db import sandboxes as sandbox_store
from server.db import tasks as task_store
from server.db.models import ChatSession, Compaction, Message, Run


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
    run_id: str | None = None,
    seqs_out: list[int] | None = None,
):
    """同事务建 session + 首个 run(seq=1, running) + 初始消息(按序逐条)。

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
    )
    run = Run(id=run_id or Run.new_id(), session_id=sess.id, seq=1, prompt=prompt, status="running")
    session.add_all([sess, run])
    await session.flush()
    staged_seqs: list[int] = []
    for message in initial_messages:
        row = await msg_store.stage_message(session, sess.id, run.id, message)
        staged_seqs.append(row.seq)
    await session.commit()
    if seqs_out is not None:
        seqs_out.extend(staged_seqs)
    return sess, run


async def create_run(
    session: AsyncSession,
    sess: ChatSession,
    prompt: str,
    initial_messages: list,
    *,
    trigger: str = "user",
    deliver_task_ids: list[str] | None = None,
    run_id: str | None = None,
    seqs_out: list[int] | None = None,
) -> Run:
    """在已有 session 下建 run(run seq 取最大值 +1),同事务按序写初始消息并标记已投递任务。"""
    max_seq = await session.scalar(select(func.max(Run.seq)).where(Run.session_id == sess.id))
    run = Run(id=run_id or Run.new_id(), session_id=sess.id, seq=(max_seq or 0) + 1, trigger=trigger, prompt=prompt, status="running")
    session.add(run)
    await session.flush()
    staged_seqs: list[int] = []
    for message in initial_messages:
        row = await msg_store.stage_message(session, sess.id, run.id, message)
        staged_seqs.append(row.seq)
    if deliver_task_ids:
        await task_store.stage_mark_delivered(session, deliver_task_ids, run.id)
    await session.commit()
    if seqs_out is not None:
        seqs_out.extend(staged_seqs)
    return run


async def get_owned_session(session: AsyncSession, user_id: str, session_id: str) -> ChatSession | None:
    sess = await session.get(ChatSession, session_id)
    return sess if sess is not None and sess.user_id == user_id else None


async def get_run(session: AsyncSession, run_id: str) -> Run | None:
    return await session.get(Run, run_id)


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


async def list_sessions(session: AsyncSession, user_id: str, agent_id: str | None = None):
    """返回 [(session, latest_run, active_run_id, running_task_count)],按 updated_at 倒序。"""
    stmt = select(ChatSession).where(ChatSession.user_id == user_id)
    if agent_id:
        stmt = stmt.where(ChatSession.agent_id == agent_id)
    result = await session.execute(stmt.order_by(ChatSession.updated_at.desc(), ChatSession.id))
    sessions = list(result.scalars())
    running_counts = await task_store.count_running_by_session(session, [s.id for s in sessions])
    rows = []
    for sess in sessions:
        runs = await list_runs(session, sess.id)
        latest = runs[-1] if runs else None
        active_id = latest.id if latest is not None and latest.status == "running" else None
        rows.append((sess, latest, active_id, running_counts.get(sess.id, 0)))
    return rows


async def has_running_run(session: AsyncSession, session_id: str) -> bool:
    found = await session.scalar(
        select(Run.id).where(Run.session_id == session_id, Run.status == "running").limit(1)
    )
    return found is not None


async def finish_run(session: AsyncSession, run_id: str, status: str, error=None) -> bool:
    """终局更新(第一终局者胜):仅 running 可进终局;同事务刷 session.updated_at。
    只翻状态 —— 消息已逐条落在 messages 表,这里不再写内容。
    进程内终局由 Runner 的 per-run 锁串行化,此处状态检查为第二道防线。"""
    run = await get_run(session, run_id)
    if run is None or run.status != "running":
        return False
    run.status = status
    run.error = error
    run.finished_at = datetime.now()
    sess = await session.get(ChatSession, run.session_id)
    if sess is not None:
        sess.updated_at = datetime.now()
    await session.commit()
    return True


async def interrupt_stale_runs(session: AsyncSession) -> int:
    """启动清扫:遗留 running 全部标 interrupted(A1:进程重启不续跑)。"""
    result = await session.execute(select(Run).where(Run.status == "running"))
    stale = list(result.scalars())
    for run in stale:
        run.status = "interrupted"
        run.error = "server restarted"
        run.finished_at = datetime.now()
    await session.commit()
    return len(stale)


async def delete_session(session: AsyncSession, user_id: str, session_id: str) -> bool:
    sess = await get_owned_session(session, user_id, session_id)
    if sess is None:
        return False
    await sandbox_store.delete_session_records(session, session_id)
    await task_store.stage_delete_session_tasks(session, session_id)
    await session.execute(delete(Compaction).where(Compaction.session_id == session_id))
    await session.execute(delete(Message).where(Message.session_id == session_id))
    await session.execute(delete(Run).where(Run.session_id == session_id))
    await session.execute(delete(ChatSession).where(ChatSession.id == session_id))
    await session.commit()
    return True
