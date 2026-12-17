"""db/agents.py store 测试:SQLite async 内存库直测持久化逻辑,不连 MySQL、不起 HTTP。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.db import agents as store
from server.db.base import init_db
from server.db.models import Agent


@pytest.fixture
async def session():
    """内存 SQLite + StaticPool:整个测试共用同一个连接,建表后各用例共享会话。"""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


# 创建后按 id 取回,字段原样往返(uuid 由服务端生成);agents_md_hash 缺省为空串
async def test_create_and_get_roundtrip(session):
    agent = await store.create_agent(session, name="writer")
    got = await store.get_agent(session, agent.id)
    assert got is not None
    assert got.name == "writer"
    assert got.agents_md_hash == ""
    assert got.is_default is False


# get 不存在的 id 返回 None(而不是抛异常),由路由层决定转 404
async def test_get_missing_returns_none(session):
    assert await store.get_agent(session, "no-such-id") is None


# list 返回全部记录(排序由 created_at+id 决定,同一秒内创建的顺序不作保证,
# 所以这里比对集合而不是序列 —— 意图是'不丢记录',不是'保序')
async def test_list_returns_all(session):
    await store.create_agent(session, name="a")
    await store.create_agent(session, name="b")
    names = [a.name for a in await store.list_agents(session)]
    assert sorted(names) == ["a", "b"]


# update 只改传入的字段,没传的保持不变
async def test_update_changes_only_given_fields(session):
    agent = await store.create_agent(session, name="old", agents_md_hash="keep")
    updated = await store.update_agent(session, agent.id, name="new")
    assert updated.name == "new"
    assert updated.agents_md_hash == "keep"


# set_agents_md_hash:CAS 命中才切指针;期望值已过期返回 False 且指针不变
async def test_set_agents_md_hash_cas(session):
    agent = await store.create_agent(session, name="a", agents_md_hash="h1")
    assert await store.set_agents_md_hash(session, agent.id, "h1", "h2") is True
    assert (await store.get_agent(session, agent.id)).agents_md_hash == "h2"
    assert await store.set_agents_md_hash(session, agent.id, "h1", "h3") is False
    assert (await store.get_agent(session, agent.id)).agents_md_hash == "h2"


# update 不存在的 id 返回 None
async def test_update_missing_returns_none(session):
    assert await store.update_agent(session, "no-such-id", name="x") is None


# delete 后 get 不到;重复 delete 返回 False
async def test_delete(session):
    agent = await store.create_agent(session, name="a")
    assert await store.delete_agent(session, agent.id) is True
    assert await store.get_agent(session, agent.id) is None
    assert await store.delete_agent(session, agent.id) is False


# seed:空库时创建一条固定 id 的默认 agent
async def test_seed_creates_default_on_empty_db(session):
    await store.seed_default(session)
    default = await store.get_agent(session, store.DEFAULT_AGENT_ID)
    assert default is not None
    assert default.is_default is True


# seed 幂等:已有默认记录时再 seed 不产生第二条
async def test_seed_is_idempotent(session):
    await store.seed_default(session)
    await store.seed_default(session)
    all_agents = await store.list_agents(session)
    defaults = [a for a in all_agents if a.is_default]
    assert len(defaults) == 1


# 两个实例都读到空库后同时插入默认主键,败者也正常返回且不覆盖赢家
async def test_seed_concurrent_insert(session_factory, monkeypatch):
    get_agent = store.get_agent
    barrier = asyncio.Barrier(2)

    async def read_together(session, agent_id):
        agent = await get_agent(session, agent_id)
        if agent is None:
            await asyncio.wait_for(barrier.wait(), 3)
        return agent

    monkeypatch.setattr(store, "get_agent", read_together)
    async with session_factory() as first, session_factory() as second:
        await asyncio.gather(store.seed_default(first), store.seed_default(second))
        agents = await store.list_agents(first)
        assert [(a.id, a.is_default) for a in agents] == [(store.DEFAULT_AGENT_ID, True)]


# seed 提交遇到非默认主键的完整性错误时回滚并报错,不能假装启动成功
async def test_seed_propagates_unrelated_integrity_error(session):
    with session.no_autoflush:
        session.add(Agent(id=Agent.new_id(), name=None))
        with pytest.raises(IntegrityError, match="NOT NULL"):
            await store.seed_default(session)
    assert await store.list_agents(session) == []


# SQLite 不报告冲突主键的值;即使别的实例已 seed,也不能吞掉本事务其他 agent 的主键冲突
async def test_seed_distinguishes_pending_sqlite_duplicate(session, monkeypatch):
    await store.create_agent(session, "original", agent_id="other")
    winner = Agent(id=store.DEFAULT_AGENT_ID, name="Default", is_default=True)
    monkeypatch.setattr(store, "get_agent", AsyncMock(side_effect=[None, winner]))
    with session.no_autoflush:
        session.add(Agent(id="other", name="duplicate"))
        with pytest.raises(IntegrityError, match="agents.id"):
            await store.seed_default(session)
    assert [a.name for a in await store.list_agents(session)] == ["original"]


@pytest.mark.parametrize(("value", "key"), [("other", "PRIMARY"), (store.DEFAULT_AGENT_ID, "agents.name")])
# 即使回查发现默认行已存在,MySQL 1062 若来自别的主键值或唯一索引也要向上抛出
async def test_seed_rejects_other_mysql_duplicates(session, monkeypatch, value, key):
    winner = Agent(id=store.DEFAULT_AGENT_ID, name="Default", is_default=True)
    monkeypatch.setattr(store, "get_agent", AsyncMock(side_effect=[None, winner]))
    err = IntegrityError("insert", {}, Exception(1062, f"Duplicate entry '{value}' for key '{key}'"))
    monkeypatch.setattr(session, "commit", AsyncMock(side_effect=err))
    with pytest.raises(IntegrityError):
        await store.seed_default(session)
