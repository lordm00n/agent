"""Agent CRUD 路由:parse → store → respond,不碰 SQL。"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.deps import get_current_user, get_session
from server.api.schemas.agents import AgentCreate, AgentOut, AgentUpdate
from server.db import agents as store

router = APIRouter(prefix="/api/v1/agents", dependencies=[Depends(get_current_user)])


@router.post("", status_code=201, response_model=AgentOut)
async def create_agent(req: AgentCreate, session: AsyncSession = Depends(get_session)):
    return await store.create_agent(session, req.name, req.system_prompt)


@router.get("", response_model=list[AgentOut])
async def list_agents(session: AsyncSession = Depends(get_session)):
    return await store.list_agents(session)


@router.get("/{agent_id}", response_model=AgentOut)
async def get_agent(agent_id: str, session: AsyncSession = Depends(get_session)):
    agent = await store.get_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    return agent


@router.patch("/{agent_id}", response_model=AgentOut)
async def patch_agent(agent_id: str, req: AgentUpdate, session: AsyncSession = Depends(get_session)):
    fields = req.model_dump(exclude_unset=True)
    agent = await store.update_agent(session, agent_id, **fields)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    return agent


@router.delete("/{agent_id}", status_code=204)
async def delete_agent(agent_id: str, session: AsyncSession = Depends(get_session)):
    if not await store.delete_agent(session, agent_id):
        raise HTTPException(status_code=404, detail="agent not found")
