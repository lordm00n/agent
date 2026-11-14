"""db/agents.py store 测试:SQLite async 内存库直测持久化逻辑,不连 MySQL、不起 HTTP。"""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.db import agents as store
from server.db.base import init_db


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
