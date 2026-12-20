"""agents 表的存取层(store):唯一碰 SQL 的地方,模块级 async 函数,session 由调用方传入。"""

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import Agent, AgentLocalDir, AgentOrchestration, AgentSkill
from server.db.writes import lock_parent

# 默认 agent 用固定 id,seed 幂等 + 客户端可硬编码依赖
DEFAULT_AGENT_ID = "00000000-0000-0000-0000-000000000001"


async def create_agent(
    session: AsyncSession, name: str, agents_md_hash: str = "", agent_id: str | None = None, *, commit=True,
) -> Agent:
    agent = Agent(id=agent_id or Agent.new_id(), name=name, agents_md_hash=agents_md_hash)
    session.add(agent)
    await session.flush()
    if commit:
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


async def lock_agent(session: AsyncSession, agent_id: str) -> Agent | None:
    return await lock_parent(session, Agent, agent_id)


async def list_agents(session: AsyncSession) -> list[Agent]:
    result = await session.execute(select(Agent).order_by(Agent.created_at, Agent.id))
    return list(result.scalars())


async def update_agent(session: AsyncSession, agent_id: str, **fields) -> Agent | None:
    """只改传入的字段;找不到返回 None。"""
    agent = await lock_agent(session, agent_id)
    if agent is None:
        return None
    for key, value in fields.items():
        setattr(agent, key, value)
    await session.commit()
    return agent


async def list_local_dirs(session: AsyncSession, agent_id: str, *, current=False) -> list[str]:
    stmt = (
        select(AgentLocalDir.path)
        .where(AgentLocalDir.agent_id == agent_id)
        .order_by(AgentLocalDir.position, AgentLocalDir.id)
    )
    result = await session.execute(stmt.with_for_update(read=True) if current else stmt)
    return list(result.scalars())


async def replace_local_dirs(session: AsyncSession, agent_id: str, paths: list[str], *, commit=True) -> None:
    if await lock_agent(session, agent_id) is None:
        raise ValueError("agent not found")
    await session.execute(delete(AgentLocalDir).where(AgentLocalDir.agent_id == agent_id))
    for idx, path in enumerate(paths):
        session.add(AgentLocalDir(id=AgentLocalDir.new_id(), agent_id=agent_id, path=path, position=idx))
    if commit:
        await session.commit()


async def list_orchestration_targets(session: AsyncSession, agent_id: str, *, current=False) -> list[Agent]:
    stmt = (
        select(Agent)
        .join(AgentOrchestration, AgentOrchestration.target_agent_id == Agent.id)
        .where(AgentOrchestration.agent_id == agent_id)
        .order_by(AgentOrchestration.position, AgentOrchestration.target_agent_id)
    )
    result = await session.execute(stmt.with_for_update(read=True) if current else stmt)
    return list(result.scalars())


async def replace_orchestrations(
    session: AsyncSession, agent_id: str, target_agent_ids: list[str], *, commit=True,
) -> None:
    """锁主 Agent 父行后整表替换编排目标:保序去重、禁自选、校验全部目标存在。"""
    if await lock_agent(session, agent_id) is None:
        raise ValueError("agent not found")
    deduped = list(dict.fromkeys(tid.strip() for tid in target_agent_ids if tid.strip()))
    if agent_id in deduped:
        raise ValueError("不能将自身设为编排目标")
    if deduped:
        existing = set(
            (await session.execute(select(Agent.id).where(Agent.id.in_(deduped)))).scalars()
        )
        missing = [tid for tid in deduped if tid not in existing]
        if missing:
            raise ValueError(f"编排目标 Agent 不存在: {', '.join(missing)}")
    await session.execute(delete(AgentOrchestration).where(AgentOrchestration.agent_id == agent_id))
    for idx, target_id in enumerate(deduped):
        session.add(AgentOrchestration(agent_id=agent_id, target_agent_id=target_id, position=idx))
    if commit:
        await session.commit()


async def delete_agent(session: AsyncSession, agent_id: str) -> bool:
    agent = await lock_agent(session, agent_id)
    if agent is None:
        return False
    await session.execute(delete(AgentSkill).where(AgentSkill.agent_id == agent_id))
    await session.execute(delete(AgentLocalDir).where(AgentLocalDir.agent_id == agent_id))
    await session.execute(
        delete(AgentOrchestration).where(
            or_(AgentOrchestration.agent_id == agent_id, AgentOrchestration.target_agent_id == agent_id)
        )
    )
    await session.delete(agent)
    await session.commit()
    return True


async def seed_default(session: AsyncSession) -> None:
    """若无 is_default 记录则补一条;幂等且容忍多实例同时启动的主键竞态。"""
    # 先刷出调用方待写入行,避免将其约束错误误判为默认行并发冲突。
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise
    if await get_agent(session, DEFAULT_AGENT_ID) is not None:
        return
    session.add(Agent(id=DEFAULT_AGENT_ID, name="Default", is_default=True))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        if await get_agent(session, DEFAULT_AGENT_ID) is None:
            raise
