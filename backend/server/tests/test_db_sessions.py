"""db/sessions.py store 测试:sessions/runs 两表、标题在 runner 测、此处只测存取契约。"""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.db import sessions as store
from server.db.base import init_db


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


# 建 session+首个 run:seq 从 1 开始,run 为 running,prompt 原文保留
async def test_create_session_and_run(session):
    sess, run = await store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="标题", prompt="  原文  "
    )
    assert sess.user_id == "u1" and sess.agent_id == "a1" and sess.title == "标题"
    assert run.session_id == sess.id and run.seq == 1
    assert run.status == "running" and run.prompt == "  原文  " and run.messages is None


# 同 session 后续 run 的 seq 递增;归属过滤:他人取不到 session/run
async def test_run_seq_and_ownership(session):
    sess, run1 = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q1")
    run2 = await store.create_run(session, sess, prompt="q2")
    assert (run1.seq, run2.seq) == (1, 2)
    assert await store.get_owned_session(session, "u2", sess.id) is None
    assert await store.get_owned_session(session, "u1", sess.id) is not None
    got_run, got_sess = await store.get_owned_run(session, "u1", run1.id)
    assert got_run.id == run1.id and got_sess.id == sess.id
    assert await store.get_owned_run(session, "u2", run1.id) is None


# 终局第一终局者胜:第二次 finish 返回 False 且不覆盖 messages/status
async def test_finish_first_terminal_wins(session):
    sess, run = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q")
    msgs = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]
    assert await store.finish_run(session, run.id, "completed", messages=msgs) is True
    assert await store.finish_run(session, run.id, "cancelled") is False
    runs = await store.list_runs(session, sess.id)
    assert runs[0].status == "completed" and runs[0].messages == msgs and runs[0].finished_at is not None


# 上下文拼装只含 completed 的 run,按 seq 顺序拼接;未完成 run 不进上下文
async def test_completed_messages_only_completed(session):
    sess, run1 = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q1")
    await store.finish_run(session, run1.id, "completed", messages=[{"role": "user", "content": "q1"}])
    run2 = await store.create_run(session, sess, prompt="q2")
    await store.finish_run(session, run2.id, "failed", error="boom")
    run3 = await store.create_run(session, sess, prompt="q3")
    await store.finish_run(session, run3.id, "completed", messages=[{"role": "user", "content": "q3"}])
    assert await store.completed_messages(session, sess.id) == [
        {"role": "user", "content": "q1"},
        {"role": "user", "content": "q3"},
    ]
    assert await store.has_running_run(session, sess.id) is False


# 列表摘要:按 updated_at 倒序,带最新 run 状态与 active_run_id(仅 running)
async def test_list_sessions_summary(session):
    sess, run = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q")
    rows = await store.list_sessions(session, "u1")
    assert len(rows) == 1
    s, latest, active_id = rows[0]
    assert s.id == sess.id and latest.status == "running" and active_id == run.id
    await store.finish_run(session, run.id, "completed", messages=[])
    rows = await store.list_sessions(session, "u1")
    assert rows[0][1].status == "completed" and rows[0][2] is None
    assert await store.list_sessions(session, "u2") == []


# 启动清扫:遗留 running 全部标 interrupted 并写 finished_at,已终局的不动
async def test_interrupt_stale_runs(session):
    sess, run = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q")
    _, run2 = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t2", prompt="q2")
    await store.finish_run(session, run2.id, "completed", messages=[])
    assert await store.interrupt_stale_runs(session) == 1
    runs = await store.list_runs(session, sess.id)
    assert runs[0].status == "interrupted" and runs[0].finished_at is not None


# 删除:删 session 连带 runs;他人删不掉返回 False
async def test_delete_session(session):
    sess, _run = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q")
    assert await store.delete_session(session, "u2", sess.id) is False
    assert await store.delete_session(session, "u1", sess.id) is True
    assert await store.list_runs(session, sess.id) == []
    assert await store.get_owned_session(session, "u1", sess.id) is None
