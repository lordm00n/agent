"""Agent CRUD 路由:parse → store → respond,不碰 SQL。"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.deps import get_current_user, get_session
from server.api.schemas.agents import AgentCreate, AgentOut, AgentUpdate
from server.api.schemas.skills import SkillBindingOut
from server.db import agents as store
from server.db import skills as skill_store

router = APIRouter(prefix="/api/v1/agents", dependencies=[Depends(get_current_user)])


async def _out(session: AsyncSession, agent) -> AgentOut:
    bindings = await skill_store.list_agent_skills(session, agent.id)
    return AgentOut(
        id=agent.id, name=agent.name, system_prompt=agent.system_prompt, is_default=agent.is_default,
        skills=[
            SkillBindingOut(skill_id=skill.id, name=skill.name, description=skill.description,
                            version_id=version.id, version_no=version.version_no, content_hash=version.content_hash)
            for _b, skill, version in bindings
        ],
    )


async def _apply_skills(session: AsyncSession, agent_id: str, skills) -> None:
    try:
        await skill_store.replace_agent_skills(session, agent_id, [s.model_dump() for s in skills])
        await session.commit()
    except ValueError as e:
        await session.rollback()
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.post("", status_code=201, response_model=AgentOut)
async def create_agent(req: AgentCreate, session: AsyncSession = Depends(get_session)):
    if req.skills:
        try:
            await skill_store.validate_bindings(session, [s.model_dump() for s in req.skills])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
    agent = await store.create_agent(session, req.name, req.system_prompt)
    if req.skills:
        await _apply_skills(session, agent.id, req.skills)
    return await _out(session, agent)


@router.get("", response_model=list[AgentOut])
async def list_agents(session: AsyncSession = Depends(get_session)):
    return [await _out(session, a) for a in await store.list_agents(session)]


@router.get("/{agent_id}", response_model=AgentOut)
async def get_agent(agent_id: str, session: AsyncSession = Depends(get_session)):
    agent = await store.get_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    return await _out(session, agent)


@router.patch("/{agent_id}", response_model=AgentOut)
async def patch_agent(agent_id: str, req: AgentUpdate, session: AsyncSession = Depends(get_session)):
    fields = req.model_dump(exclude_unset=True)
    skills = fields.pop("skills", None)
    if skills is not None:
        try:
            await skill_store.validate_bindings(session, skills)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
    agent = await store.update_agent(session, agent_id, **fields) if fields else await store.get_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    if skills is not None:
        await _apply_skills(session, agent_id, req.skills or [])
    return await _out(session, agent)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: str, session: AsyncSession = Depends(get_session)):
    # 绑定行随 agent 一并清理(侧表,无 FK 到 agents)
    from sqlalchemy import delete as sql_delete
    from server.db.models import AgentSkill
    await session.execute(sql_delete(AgentSkill).where(AgentSkill.agent_id == agent_id))
    await session.commit()
    if not await store.delete_agent(session, agent_id):
        raise HTTPException(status_code=404, detail="agent not found")
