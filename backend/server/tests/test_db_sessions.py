"""db/sessions.py store 测试:sessions/runs 两表、标题在 runner 测、此处只测存取契约。"""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.db import messages as msg_store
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


# 建 session+首个 run:seq 从 1 开始,run 为 running;prompt 存原文,首条 user 消息同事务落 messages 表(展开后文本)
async def test_create_session_and_run(session):
    sess, run = await store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="标题", prompt="  原文  ", initial_messages=[{"role": "user", "content": "展开后"}]
    )
    assert sess.user_id == "u1" and sess.agent_id == "a1" and sess.title == "标题"
    assert run.session_id == sess.id and run.seq == 1
    assert run.status == "running" and run.prompt == "  原文  "
    rows = await msg_store.list_session_messages(session, sess.id)
    assert [msg_store.message_to_dict(r) for r in rows] == [{"role": "user", "content": "展开后"}]


# 多条初始消息按序落库、seq 递增:context 在 user 前落库,与插入序一致
async def test_create_session_and_run_multiple_initial_messages(session):
    sess, run = await store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t", prompt="q",
        initial_messages=[
            {"role": "user", "subtype": "context", "content": "背景"},
            {"role": "user", "content": "q"},
        ],
    )
    rows = await msg_store.list_session_messages(session, sess.id)
    assert [r.seq for r in rows] == [1, 2]
    assert [msg_store.message_to_dict(r) for r in rows] == [
        {"role": "user", "subtype": "context", "content": "背景"},
        {"role": "user", "content": "q"},
    ]


# 同 session 后续 run 的 seq 递增;归属过滤:他人取不到 session/run
async def test_run_seq_and_ownership(session):
    sess, run1 = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q1", initial_messages=[{"role": "user", "content": "q1"}])
    run2 = await store.create_run(session, sess, prompt="q2", initial_messages=[{"role": "user", "content": "q2"}])
    assert (run1.seq, run2.seq) == (1, 2)
    assert await store.get_owned_session(session, "u2", sess.id) is None
    assert await store.get_owned_session(session, "u1", sess.id) is not None
    got_run, got_sess = await store.get_owned_run(session, "u1", run1.id)
    assert got_run.id == run1.id and got_sess.id == sess.id
    assert await store.get_owned_run(session, "u2", run1.id) is None


# 终局第一终局者胜:第二次 finish 返回 False 且不覆盖 status(finish_run 只翻状态,不再写消息)
async def test_finish_first_terminal_wins(session):
    sess, run = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q", initial_messages=[{"role": "user", "content": "q"}])
    assert await store.finish_run(session, run.id, "completed") is True
    assert await store.finish_run(session, run.id, "cancelled") is False
    runs = await store.list_runs(session, sess.id)
    assert runs[0].status == "completed" and runs[0].finished_at is not None


# has_running_run:有 running 返回 True,全部终局后 False
async def test_has_running_run(session):
    sess, run1 = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q1", initial_messages=[{"role": "user", "content": "q1"}])
    assert await store.has_running_run(session, sess.id) is True
    await store.finish_run(session, run1.id, "failed", error="boom")
    assert await store.has_running_run(session, sess.id) is False


# 列表摘要:按 updated_at 倒序,带最新 run 状态、active_run_id(仅 running)与 running_task_count
async def test_list_sessions_summary(session):
    sess, run = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q", initial_messages=[{"role": "user", "content": "q"}])
    rows = await store.list_sessions(session, "u1")
    assert len(rows) == 1
    s, latest, active_id, running_tasks = rows[0]
    assert s.id == sess.id and latest.status == "running" and active_id == run.id and running_tasks == 0
    await store.finish_run(session, run.id, "completed")
    rows = await store.list_sessions(session, "u1")
    assert rows[0][1].status == "completed" and rows[0][2] is None
    assert await store.list_sessions(session, "u2") == []


# 按实例与按 ID 清扫:只中断目标实例/指定 ID 的 running 行,不动已终局和其他健康实例
async def test_interrupt_runs_scoped_by_instance_and_ids(session):
    sess1, run1 = await store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t1", prompt="q1",
        initial_messages=[{"role": "user", "content": "q1"}], owner_instance_id="node-a",
    )
    sess2, run2 = await store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t2", prompt="q2",
        initial_messages=[{"role": "user", "content": "q2"}], owner_instance_id="node-b",
    )
    _, run3 = await store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t3", prompt="q3",
        initial_messages=[{"role": "user", "content": "q3"}], owner_instance_id="node-a",
    )
    await store.finish_run(session, run3.id, "completed")

    owners = dict(await store.list_running_run_owners(session))
    assert owners == {run1.id: "node-a", run2.id: "node-b"}

    assert await store.interrupt_instance_runs(session, "node-a") == 1
    assert (await store.get_run(session, run1.id)).status == "interrupted"
    assert (await store.get_run(session, run2.id)).status == "running"
    assert (await store.get_run(session, run3.id)).status == "completed"

    assert await store.interrupt_runs_by_ids(session, [run2.id], error="instance lost") == 1
    r2 = await store.get_run(session, run2.id)
    assert r2.status == "interrupted" and r2.error == "instance lost" and r2.finished_at is not None


# 删除:删 session 连带 messages 与 runs;他人删不掉返回 False
async def test_delete_session(session):
    sess, _run = await store.create_session_and_run(session, user_id="u1", agent_id="a1", title="t", prompt="q", initial_messages=[{"role": "user", "content": "q"}])
    assert await store.delete_session(session, "u2", sess.id) is False
    assert await store.delete_session(session, "u1", sess.id) is True
    assert await store.list_runs(session, sess.id) == []
    assert await msg_store.list_session_messages(session, sess.id) == []
    assert await store.get_owned_session(session, "u1", sess.id) is None
