"""agents 表的存取层(store):唯一碰 SQL 的地方,模块级 async 函数,session 由调用方传入。"""

import sqlite3

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import Agent, AgentLocalDir

# 默认 agent 用固定 id,seed 幂等 + 客户端可硬编码依赖
DEFAULT_AGENT_ID = "00000000-0000-0000-0000-000000000001"


async def create_agent(session: AsyncSession, name: str, agents_md_hash: str = "", agent_id: str | None = None) -> Agent:
    agent = Agent(id=agent_id or Agent.new_id(), name=name, agents_md_hash=agents_md_hash)
    session.add(agent)
    await session.commit()
    return agent


async def set_agents_md_hash(session: AsyncSession, agent_id: str, expected_hash: str, new_hash: str) -> bool:
    """CAS 切 AGENTS.md 指针:当前 hash 仍为 expected 才更新;返回是否命中。"""
    from sqlalchemy import update

    result = await session.execute(
        update(Agent).where(Agent.id == agent_id, Agent.agents_md_hash == expected_hash).values(agents_md_hash=new_hash)
    )
    await session.commit()
    return result.rowcount == 1


async def get_agent(session: AsyncSession, agent_id: str) -> Agent | None:
    return await session.get(Agent, agent_id)


async def list_agents(session: AsyncSession) -> list[Agent]:
    result = await session.execute(select(Agent).order_by(Agent.created_at, Agent.id))
    return list(result.scalars())


async def update_agent(session: AsyncSession, agent_id: str, **fields) -> Agent | None:
    """只改传入的字段;找不到返回 None。"""
    agent = await get_agent(session, agent_id)
    if agent is None:
        return None
    for key, value in fields.items():
        setattr(agent, key, value)
    await session.commit()
    return agent


async def list_local_dirs(session: AsyncSession, agent_id: str) -> list[str]:
    result = await session.execute(
        select(AgentLocalDir.path)
        .where(AgentLocalDir.agent_id == agent_id)
        .order_by(AgentLocalDir.position, AgentLocalDir.id)
    )
    return list(result.scalars())


async def replace_local_dirs(session: AsyncSession, agent_id: str, paths: list[str]) -> None:
    await session.execute(delete(AgentLocalDir).where(AgentLocalDir.agent_id == agent_id))
    for idx, path in enumerate(paths):
        session.add(AgentLocalDir(id=AgentLocalDir.new_id(), agent_id=agent_id, path=path, position=idx))
    await session.commit()


async def delete_agent(session: AsyncSession, agent_id: str) -> bool:
    agent = await get_agent(session, agent_id)
    if agent is None:
        return False
    await session.execute(delete(AgentLocalDir).where(AgentLocalDir.agent_id == agent_id))
    await session.delete(agent)
    await session.commit()
    return True


async def seed_default(session: AsyncSession) -> None:
    """若无 is_default 记录则补一条;幂等且容忍多实例同时启动的主键竞态。"""
    # SQLite 只报告 agents.id 而不带冲突值,先隔离调用方的待写入行。
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise
    agent = await get_agent(session, DEFAULT_AGENT_ID)
    if agent is not None:
        return
    session.add(Agent(id=DEFAULT_AGENT_ID, name="Default", is_default=True))
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        # MySQL 可能返回 PRIMARY 或 agents.PRIMARY;不能把其他唯一键或非空失败当作并发成功。
        err = exc.orig
        duplicate_id = (
            getattr(err, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY
            and str(err) == "UNIQUE constraint failed: agents.id"
        ) or (
            len(err.args) >= 2 and err.args[0] == 1062
            and f"'{DEFAULT_AGENT_ID}'" in str(err.args[1])
            and str(err.args[1]).endswith(("'PRIMARY'", "'agents.PRIMARY'"))
        )
        if not duplicate_id or await get_agent(session, DEFAULT_AGENT_ID) is None:
            raise
