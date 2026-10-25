"""agents 表的存取层(store):唯一碰 SQL 的地方,模块级 async 函数,session 由调用方传入。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import Agent

# 默认 agent 用固定 id,seed 幂等 + 客户端可硬编码依赖
DEFAULT_AGENT_ID = "00000000-0000-0000-0000-000000000001"


async def create_agent(session: AsyncSession, name: str, system_prompt: str = "") -> Agent:
    agent = Agent(id=Agent.new_id(), name=name, system_prompt=system_prompt)
    session.add(agent)
    await session.commit()
    return agent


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


async def delete_agent(session: AsyncSession, agent_id: str) -> bool:
    agent = await get_agent(session, agent_id)
    if agent is None:
        return False
    await session.delete(agent)
    await session.commit()
    return True


async def seed_default(session: AsyncSession) -> None:
    """若无 is_default 记录则补一条;幂等,应用每次启动都调用。"""
    agent = await get_agent(session, DEFAULT_AGENT_ID)
    if agent is not None:
        return
    session.add(Agent(id=DEFAULT_AGENT_ID, name="Default", system_prompt="", is_default=True))
    await session.commit()
