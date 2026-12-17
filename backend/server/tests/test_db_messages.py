"""db/messages.py store 测试:逐条消息的 seq 分配、role 不变量、分组读取。"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.db import messages as msg_store
from server.db import sessions as session_store
from server.db.base import init_db


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


# seq 在会话内全局递增(跨 run 不重置),且三种 role 的 dict 能原样往返
async def test_append_assigns_global_seq_and_round_trips(session):
    sess, run1 = await session_store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t", prompt="q1", initial_messages=[{"role": "user", "content": "q1 expanded"}]
    )
    await msg_store.append_message(session, sess.id, run1.id, {
        "role": "assistant", "content": None,
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
    })
    await msg_store.append_message(session, sess.id, run1.id, {"role": "tool", "tool_call_id": "c1", "content": "res"})
    await session_store.finish_run(session, run1.id, "completed")
    run2 = await session_store.create_run(session, sess, prompt="q2", initial_messages=[{"role": "user", "content": "q2"}])

    rows = await msg_store.list_session_messages(session, sess.id)
    assert [r.seq for r in rows] == [1, 2, 3, 4]
    assert [r.run_id for r in rows] == [run1.id, run1.id, run1.id, run2.id]
    assert [msg_store.message_to_dict(r) for r in rows] == [
        {"role": "user", "content": "q1 expanded"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "res"},
        {"role": "user", "content": "q2"},
    ]
    grouped = msg_store.messages_by_run(rows)
    assert list(grouped) == [run1.id, run2.id]
    assert len(grouped[run1.id]) == 3 and len(grouped[run2.id]) == 1


# 失联实例恢复后迟到的旧 run、其他会话的 run 都不能向当前会话追加消息或占号
async def test_append_requires_current_running_run(session_factory):
    async with session_factory() as s:
        sess, old = await session_store.create_session_and_run(s, "u", "a", "t", "q", [])
        _, foreign = await session_store.create_session_and_run(s, "u", "a", "t", "q", [])
        await session_store.interrupt_runs_by_ids(s, [old.id])
        current = await session_store.create_run(s, sess, "next", [])
    msg = {"role": "assistant", "content": "reply"}
    async with session_factory() as s:
        for rid in (old.id, foreign.id, "missing"):
            with pytest.raises(session_store.SessionBusy, match="refresh"):
                await msg_store.append_message(s, sess.id, rid, msg)
        assert (await msg_store.append_message(s, sess.id, current.id, msg)).seq == 1


# 多个已读过相同历史的连接并行追加,每条消息只写一次且会话内序号连续
async def test_concurrent_appends_allocate_distinct_seqs(session_factory):
    async with session_factory() as s:
        sess, run = await session_store.create_session_and_run(s, "u", "a", "t", "q", [])

    barrier = asyncio.Barrier(4)

    async def append(index):
        async with session_factory() as s:
            assert await msg_store.list_session_messages(s, sess.id) == []
            await asyncio.wait_for(barrier.wait(), 3)
            return await msg_store.append_message(s, sess.id, run.id, {"role": "assistant", "content": str(index)})

    results = await asyncio.gather(*(append(i) for i in range(4)), return_exceptions=True)
    assert not [r for r in results if isinstance(r, BaseException)]
    async with session_factory() as s:
        rows = await msg_store.list_session_messages(s, sess.id)
        assert [r.seq for r in rows] == [1, 2, 3, 4]
        assert {r.content for r in rows} == {"0", "1", "2", "3"}


# usage_tokens 只随 assistant 落库(Provider 真实总量),且不进发给 LLM 的 message dict
async def test_append_stores_usage_tokens_for_assistant_only(session):
    sess, run = await session_store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t", prompt="q", initial_messages=[{"role": "user", "content": "q"}]
    )
    await msg_store.append_message(session, sess.id, run.id, {"role": "assistant", "content": "a"}, usage_tokens=123)
    rows = await msg_store.list_session_messages(session, sess.id)
    assert rows[-1].usage_tokens == 123
    assert msg_store.message_to_dict(rows[-1]) == {"role": "assistant", "content": "a"}
    with pytest.raises(ValueError):
        await msg_store.append_message(session, sess.id, run.id, {"role": "user", "content": "x"}, usage_tokens=1)


# subtype 往返:context 只随 user 落库并在 dict 中带出;普通消息不带 subtype 键,形状不变
async def test_subtype_context_round_trips(session):
    sess, run = await session_store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t", prompt="q",
        initial_messages=[
            {"role": "user", "subtype": "context", "content": "背景"},
            {"role": "user", "content": "q"},
        ],
    )
    rows = await msg_store.list_session_messages(session, sess.id)
    assert [msg_store.message_to_dict(r) for r in rows] == [
        {"role": "user", "subtype": "context", "content": "背景"},
        {"role": "user", "content": "q"},
    ]


# subtype 非法组合被拒:未知值、非 user 携带 subtype 都 ValueError,不落库
async def test_subtype_rejects_invalid_combinations(session):
    sess, run = await session_store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t", prompt="q", initial_messages=[{"role": "user", "content": "q"}]
    )
    bad = [
        {"role": "user", "subtype": "other", "content": "x"},
        {"role": "assistant", "subtype": "context", "content": "x"},
        {"role": "tool", "subtype": "context", "tool_call_id": "c1", "content": "x"},
    ]
    for message in bad:
        with pytest.raises(ValueError):
            await msg_store.append_message(session, sess.id, run.id, message)
    rows = await msg_store.list_session_messages(session, sess.id)
    assert len(rows) == 1


# role 不变量:字段缺失/多余直接 ValueError,不落库(role 形态稳定,不做宽容转换)
async def test_append_rejects_invalid_role_shapes(session):
    sess, run = await session_store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t", prompt="q", initial_messages=[{"role": "user", "content": "q"}]
    )
    bad = [
        {"role": "user", "content": ""},
        {"role": "user", "content": "x", "tool_call_id": "c1"},
        {"role": "tool", "content": "x"},
        {"role": "tool", "tool_call_id": "c1", "content": ""},
        {"role": "assistant", "content": "x", "tool_call_id": "c1"},
        {"role": "system", "content": "x"},
    ]
    for message in bad:
        with pytest.raises(ValueError):
            await msg_store.append_message(session, sess.id, run.id, message)
    rows = await msg_store.list_session_messages(session, sess.id)
    assert len(rows) == 1  # 只有建 run 时同事务写的那条 user
