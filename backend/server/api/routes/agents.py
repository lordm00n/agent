"""Agent CRUD 路由:parse → store → respond,不碰 SQL。AGENTS.md 正文经对象存储发布/读回。"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from server.agent.agents_md import fetch_agents_md, publish_agents_md
from server.api.deps import get_current_user, get_session, require_local_mode
from server.api.library_errors import library_errors
from server.api.schemas.agents import AgentCreate, AgentOut, AgentUpdate, OrchestrationTargetOut
from server.api.schemas.skills import SkillBindingOut
from server.db import agents as store
from server.db import skills as skill_store
from server.db.models import Agent
from server.db.writes import committing
from server.local.directories import validate_local_dirs

router = APIRouter(prefix="/api/v1/agents", dependencies=[Depends(get_current_user)])


def _storage(request: Request):
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        raise HTTPException(status_code=503, detail="文件存储尚未配置，请联系管理员配置后重试。")
    return storage


async def _out(session: AsyncSession, agent, agents_md: str | None = None, *, current=False) -> AgentOut:
    bindings = await skill_store.list_agent_skills(session, agent.id, current=current)
    local_dirs = await store.list_local_dirs(session, agent.id, current=current)
    targets = await store.list_orchestration_targets(session, agent.id, current=current)
    return AgentOut(
        id=agent.id, name=agent.name, agents_md_hash=agent.agents_md_hash, agents_md=agents_md,
        is_default=agent.is_default,
        skills=[
            SkillBindingOut(skill_id=skill.id, name=skill.name, description=skill.description,
                            version_id=version.id, version_no=version.version_no, content_hash=version.content_hash)
            for _b, skill, version in bindings
        ],
        local_dirs=local_dirs,
        orchestration_targets=[OrchestrationTargetOut(agent_id=t.id, name=t.name) for t in targets],
    )


@router.post("", status_code=201, response_model=AgentOut)
async def create_agent(req: AgentCreate, request: Request, session: AsyncSession = Depends(get_session)):
    if req.local_dirs:
        await require_local_mode(request)
    with library_errors():
        local_dirs = validate_local_dirs(req.local_dirs)
        agent_id = Agent.new_id()
        md_hash = await publish_agents_md(_storage(request), agent_id, req.agents_md) if req.agents_md else ""
        async with committing(session):
            agent = await store.create_agent(session, req.name, md_hash, agent_id, commit=False)
            if req.skills:
                await skill_store.replace_agent_skills(session, agent_id, [s.model_dump() for s in req.skills])
            if local_dirs:
                await store.replace_local_dirs(session, agent_id, local_dirs, commit=False)
            if req.orchestration_targets:
                await store.replace_orchestrations(session, agent_id, req.orchestration_targets, commit=False)
            return await _out(session, agent, agents_md=req.agents_md or None, current=True)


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
        with library_errors():
            agents_md = await fetch_agents_md(_storage(request), agent.id, agent.agents_md_hash)
    return await _out(session, agent, agents_md=agents_md)


async def _lock_for_edit(session, agent_id, expected_revision):
    agent = await store.lock_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    if expected_revision is not None:
        current = await _out(session, agent, current=True)
        if current.revision != expected_revision:
            raise HTTPException(status_code=409, detail="Agent 配置已更新，请先复制本地修改，再刷新核对后重试。")
    return agent


@router.patch("/{agent_id}", response_model=AgentOut)
async def patch_agent(agent_id: str, req: AgentUpdate, request: Request, session: AsyncSession = Depends(get_session)):
    with library_errors():
        async with committing(session):
            agent = await _lock_for_edit(session, agent_id, req.expected_revision)
            local_dirs = req.local_dirs
            if local_dirs and not request.app.state.settings.local_mode_enabled:
                # 编辑页会原样提交已有目录;在主行锁内核对当前值,不探测宿主机。
                if local_dirs != await store.list_local_dirs(session, agent_id, current=True):
                    await require_local_mode(request)
                local_dirs = None
            if req.name is not None:
                agent.name = req.name
            agents_md = req.agents_md
            if agents_md is not None:
                agent.agents_md_hash = await publish_agents_md(_storage(request), agent_id, agents_md) if agents_md else ""
            elif agent.agents_md_hash:
                agents_md = await fetch_agents_md(_storage(request), agent_id, agent.agents_md_hash)
            if req.skills is not None:
                await skill_store.replace_agent_skills(session, agent_id, [s.model_dump() for s in req.skills])
            if local_dirs is not None:
                await store.replace_local_dirs(session, agent_id, validate_local_dirs(local_dirs), commit=False)
            if req.orchestration_targets is not None:
                await store.replace_orchestrations(session, agent_id, req.orchestration_targets, commit=False)
            return await _out(session, agent, agents_md=agents_md, current=True)


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: str, expected_revision: str | None = None, session: AsyncSession = Depends(get_session)):
    with library_errors():
        if expected_revision is not None:
            await _lock_for_edit(session, agent_id, expected_revision)
        if not await store.delete_agent(session, agent_id):
            raise HTTPException(status_code=404, detail="agent not found")
