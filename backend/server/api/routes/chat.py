"""SSE chat 路由:按 agent 区分,system prompt 从库里读出注入历史头部。"""

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from server.agent.context import system_message
from server.agent.events import DoneEvent, to_sse
from server.agent.loop import agent_loop
from server.api.deps import get_current_user, get_session
from server.api.schemas.chat import ChatRequest
from server.db import agents as store
from server.skills.expand import expand_skill_commands
from server.skills.loader import default_roots, load_catalog
from server.skills.prompt import render_skills_section

router = APIRouter(prefix="/api/v1/agents", dependencies=[Depends(get_current_user)])


@router.post("/{agent_id}/chat")
async def chat(
    agent_id: str,
    req: ChatRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """SSE 流。agent 不存在直接 404;system prompt(含 skills 段)注入历史头部,
    done 事件里剥掉 —— 客户端回传的 messages 保持纯对话历史。
    最后一条 user 消息里的 /skill:name 在此展开(显式通道,spec §5.3)。"""
    agent = await store.get_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")

    # skills 是易碎品:每请求重扫,不进客户端历史(剥除见 DoneEvent 处理)
    catalog = load_catalog(*default_roots(request.app.state.workspace_root))
    system = agent.system_prompt
    skills_section = render_skills_section(catalog)
    if skills_section:
        system = f"{system}\n\n{skills_section}" if system else skills_section
    prefix = [system_message(system)] if system else []

    # 拷贝消息,不改动请求体;只展开最后一条 user(历史消息已展开,天然幂等)
    messages = [dict(m) for m in req.messages]
    if messages and messages[-1]["role"] == "user":
        messages[-1]["content"] = expand_skill_commands(messages[-1]["content"], catalog)

    llm = request.app.state.llm
    registry = request.app.state.registry

    async def gen() -> AsyncIterator[str]:
        async for event in agent_loop(prefix + messages, llm, registry):
            if prefix and isinstance(event, DoneEvent):
                event = DoneEvent(messages=event.messages[len(prefix) :])
            yield to_sse(event)

    return StreamingResponse(gen(), media_type="text/event-stream")
