"""SSE chat 路由:按 agent 区分,system prompt 从库里读出注入历史头部。"""

from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from server.agent.context import system_message
from server.agent.events import DoneEvent, to_sse
from server.agent.loop import agent_loop
from server.api.deps import get_session
from server.api.schemas.chat import ChatRequest
from server.db import agents as store

router = APIRouter(prefix="/api/v1/agents")


@router.post("/{agent_id}/chat")
async def chat(
    agent_id: str,
    req: ChatRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """SSE 流。agent 不存在直接 404;system prompt 注入历史头部,
    done 事件里剥掉 —— 客户端回传的 messages 保持纯对话历史。"""
    agent = await store.get_agent(session, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="agent not found")
    prefix = [system_message(agent.system_prompt)] if agent.system_prompt else []
    llm = request.app.state.llm
    registry = request.app.state.registry

    async def gen() -> AsyncIterator[str]:
        async for event in agent_loop(prefix + list(req.messages), llm, registry):
            if prefix and isinstance(event, DoneEvent):
                event = DoneEvent(messages=event.messages[len(prefix) :])
            yield to_sse(event)

    return StreamingResponse(gen(), media_type="text/event-stream")
