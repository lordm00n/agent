"""db/compactions.py store 测试:检查点只追加、取最新、boundary 单调。"""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.db import compactions as comp_store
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


async def _session_with_run(session):
    return await session_store.create_session_and_run(
        session, user_id="u1", agent_id="a1", title="t", prompt="q", initial_messages=[{"role": "user", "content": "q"}]
    )


# 检查点只追加:latest 取 boundary 最大的一行,历史行保留可审计
async def test_append_and_latest(session):
    sess, _run = await _session_with_run(session)
    first = await comp_store.append_compaction(session, sess.id, boundary_seq=2, summary="s1", tokens_before=100, model="m1")
    second = await comp_store.append_compaction(session, sess.id, boundary_seq=5, summary="s2", tokens_before=80, model="m1")
    latest = await comp_store.latest_compaction(session, sess.id)
    assert latest.id == second.id and latest.boundary_seq == 5 and latest.summary == "s2"
    assert first.boundary_seq == 2


# boundary 必须单调递增:等于或小于现有最大值直接 ValueError,不写新行
async def test_append_rejects_non_increasing_boundary(session):
    sess, _run = await _session_with_run(session)
    await comp_store.append_compaction(session, sess.id, boundary_seq=3, summary="s1", tokens_before=10, model="m")
    for boundary in (3, 2):
        with pytest.raises(ValueError):
            await comp_store.append_compaction(session, sess.id, boundary_seq=boundary, summary="s", tokens_before=1, model="m")
    assert (await comp_store.latest_compaction(session, sess.id)).boundary_seq == 3


# 删会话连带清理 compactions,不留孤儿检查点
async def test_delete_session_clears_compactions(session):
    sess, _run = await _session_with_run(session)
    await comp_store.append_compaction(session, sess.id, boundary_seq=1, summary="s", tokens_before=1, model="m")
    assert await session_store.delete_session(session, "u1", sess.id) is True
    assert await comp_store.latest_compaction(session, sess.id) is None
