"""Agent CRUD 路由:parse → store → respond,不碰 SQL。AGENTS.md 正文经对象存储发布/读回。"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from server.agent.agents_md import delete_agents_md_object, fetch_agents_md, publish_agents_md
from server.api.deps import get_current_user, get_session, require_local_mode
from server.api.schemas.agents import AgentCreate, AgentOut, AgentUpdate
from server.api.schemas.skills import SkillBindingOut
from server.db import agents as store
from server.db import skills as skill_store
from server.db.models import Agent
from server.local.directories import validate_local_dirs
from server.storage.base import StorageError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/agents", dependencies=[Depends(get_current_user)])


def _storage(request: Request, required: bool = True):
    storage = getattr(request.app.state, "storage", None)
    if storage is None and required:
        raise HTTPException(status_code=503, detail="object storage is not configured")
    return storage


async def _out(session: AsyncSession, agent, agents_md: str | None = None) -> AgentOut:
    bindings = await skill_store.list_agent_skills(session, agent.id)
    local_dirs = await store.list_local_dirs(session, agent.id)
    return AgentOut(
        id=agent.id, name=agent.name, agents_md_hash=agent.agents_md_hash, agents_md=agents_md,
        is_default=agent.is_default,
        skills=[
            SkillBindingOut(skill_id=skill.id, name=skill.name, description=skill.description,
                            version_id=version.id, version_no=version.version_no, content_hash=version.content_hash)
            for _b, skill, version in bindings
        ],
        local_dirs=local_dirs,
    )


async def _apply_skills(session: AsyncSession, agent_id: str, skills) -> None:
    try:
        await skill_store.replace_agent_skills(session, agent_id, [s.model_dump() for s in skills])
        await session.commit()
    except ValueError as e:
        await session.rollback()
        raise HTTPException(status_code=400, detail=str(e)) from None


@router.post("", status_code=201, response_model=AgentOut)
async def create_agent(req: AgentCreate, request: Request, session: AsyncSession = Depends(get_session)):
    if req.skills:
        try:
            await skill_store.validate_bindings(session, [s.model_dump() for s in req.skills])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
    if req.local_dirs:
        await require_local_mode(request)
    try:
        local_dirs = validate_local_dirs(req.local_dirs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    # 先发布对象再建行:对象哈希寻址,建行失败只留无害孤儿;反序会留下指向空对象的指针
    agent_id = Agent.new_id()
    agents_md_hash = ""
    if req.agents_md:
        try:
            agents_md_hash = await publish_agents_md(_storage(request), agent_id, req.agents_md)
        except (ValueError, StorageError) as e:
            raise HTTPException(status_code=503, detail=str(e)) from None
    agent = await store.create_agent(session, req.name, agents_md_hash=agents_md_hash, agent_id=agent_id)
    if req.skills:
        await _apply_skills(session, agent.id, req.skills)
    if local_dirs:
        await store.replace_local_dirs(session, agent.id, local_dirs)
    return await _out(session, agent, agents_md=req.agents_md or None)


@router.get("", response_model=list[AgentOut])
async def list_agents(session: AsyncSession = Depends(get_session)):
    return [await _out(session, a) for a in await store.list_agents(session)]


@router.get("/{agent_id}", response_model=AgentOut)
async def get_agent(agent_id: str, request: Request, session: AsyncSession = Depends(get_session)):
    agent = await store.get_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    agents_md = None
    if agent.agents_md_hash:
        try:
            agents_md = await fetch_agents_md(_storage(request), agent.id, agent.agents_md_hash)
        except StorageError as e:
            raise HTTPException(status_code=503, detail=str(e)) from None
    return await _out(session, agent, agents_md=agents_md)


@router.patch("/{agent_id}", response_model=AgentOut)
async def patch_agent(agent_id: str, req: AgentUpdate, request: Request, session: AsyncSession = Depends(get_session)):
    existing = await store.get_agent(session, agent_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="agent not found")
    fields = req.model_dump(exclude_unset=True)
    skills = fields.pop("skills", None)
    agents_md = fields.pop("agents_md", None)
    raw_local_dirs = fields.pop("local_dirs", None)
    if skills is not None:
        try:
            await skill_store.validate_bindings(session, skills)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
    local_dirs = None
    if raw_local_dirs and not request.app.state.settings.local_mode_enabled:
        # 编辑页会原样提交已有目录;允许改其他字段,但不探测宿主机。
        if raw_local_dirs != await store.list_local_dirs(session, agent_id):
            await require_local_mode(request)
        raw_local_dirs = None
    if raw_local_dirs is not None:
        try:
            local_dirs = validate_local_dirs(raw_local_dirs)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from None
    old_hash = existing.agents_md_hash
    new_hash = old_hash
    if agents_md is not None:
        if agents_md:
            try:
                new_hash = await publish_agents_md(_storage(request), agent_id, agents_md)
            except (ValueError, StorageError) as e:
                raise HTTPException(status_code=503, detail=str(e)) from None
        else:
            new_hash = ""
        fields["agents_md_hash"] = new_hash
    agent = await store.update_agent(session, agent_id, **fields) if fields else existing
    if skills is not None:
        await _apply_skills(session, agent_id, req.skills or [])
    if local_dirs is not None:
        await store.replace_local_dirs(session, agent_id, local_dirs)
    if agents_md is not None and old_hash and old_hash != new_hash:
        try:
            await delete_agents_md_object(_storage(request, required=False), agent_id, old_hash)
        except Exception:
            logger.warning("failed to delete old AGENTS.md object for agent %s", agent_id, exc_info=True)
    if agents_md is None and new_hash:
        try:
            agents_md = await fetch_agents_md(_storage(request), agent_id, new_hash)
        except StorageError as e:
            raise HTTPException(status_code=503, detail=str(e)) from None
    return await _out(session, agent, agents_md=agents_md)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: str, request: Request, session: AsyncSession = Depends(get_session)):
    agent = await store.get_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    if agent.agents_md_hash:
        try:
            await delete_agents_md_object(_storage(request), agent_id, agent.agents_md_hash)
        except StorageError as e:
            raise HTTPException(status_code=503, detail=str(e)) from None
    # 绑定行随 agent 一并清理(侧表,无 FK 到 agents)
    from sqlalchemy import delete as sql_delete
    from server.db.models import AgentSkill
    await session.execute(sql_delete(AgentSkill).where(AgentSkill.agent_id == agent_id))
    await session.commit()
    if not await store.delete_agent(session, agent_id):
        raise HTTPException(status_code=404, detail="agent not found")
