"""A2A 协议 HTTP 路由:AgentCard 发现端点 + JSON-RPC 2.0(含 SSE 流式)端点。"""

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from server.a2a.card import build_agent_card
from server.a2a.protocol import (
    A2AProtocolError,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    handle_message_send,
    handle_tasks_cancel,
    handle_tasks_get,
    jsonrpc_error,
    start_message_stream,
)
from server.api.deps import get_a2a_user
from server.db import agents as agent_store
from server.db import skills as skill_store
from server.db.models import User
from server.telemetry import extract_trace_context

router = APIRouter(prefix="/a2a/agents")


@router.get("/{agent_id}/.well-known/agent-card.json")
async def get_agent_card(
    agent_id: str,
    request: Request,
    _user: User = Depends(get_a2a_user),
):
    async with request.app.state.session_factory() as session:
        agent = await agent_store.get_agent(session, agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="agent not found")
        bindings = await skill_store.list_agent_skills(session, agent_id)
    card = build_agent_card(agent, bindings, base_url=request.app.state.settings.resolved_a2a_base_url)
    return JSONResponse(content=card.model_dump(by_alias=True, exclude_none=True, mode="json"))


@router.post("/{agent_id}")
async def handle_jsonrpc(
    agent_id: str,
    request: Request,
    user: User = Depends(get_a2a_user),
) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(content=jsonrpc_error(None, ERR_INVALID_REQUEST, "invalid JSON body"))
    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        return JSONResponse(content=jsonrpc_error(body.get("id") if isinstance(body, dict) else None, ERR_INVALID_REQUEST, "invalid JSON-RPC 2.0 request"))

    req_id = body.get("id")
    method = body["method"]
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    settings = request.app.state.settings
    session_factory = request.app.state.session_factory
    run_manager = request.app.state.run_manager

    parent_trace_ctx = extract_trace_context(request.headers)
    try:
        if method == "message/stream":
            stream = await start_message_stream(
                req_id=req_id,
                run_manager=run_manager,
                user_id=user.id,
                agent_id=agent_id,
                params=params,
                max_depth=settings.a2a_max_depth,
                parent_trace_ctx=parent_trace_ctx,
            )
            return StreamingResponse(
                stream,
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache, no-store, no-transform",
                    "X-Accel-Buffering": "no",
                },
            )
        if method == "message/send":
            payload = await handle_message_send(
                req_id=req_id,
                session_factory=session_factory,
                run_manager=run_manager,
                user_id=user.id,
                agent_id=agent_id,
                params=params,
                max_depth=settings.a2a_max_depth,
                parent_trace_ctx=parent_trace_ctx,
            )
            return JSONResponse(content=payload)
        if method == "tasks/get":
            payload = await handle_tasks_get(
                req_id=req_id,
                session_factory=session_factory,
                user_id=user.id,
                agent_id=agent_id,
                params=params,
            )
            return JSONResponse(content=payload)
        if method == "tasks/cancel":
            payload = await handle_tasks_cancel(
                req_id=req_id,
                session_factory=session_factory,
                run_manager=run_manager,
                user_id=user.id,
                agent_id=agent_id,
                params=params,
            )
            return JSONResponse(content=payload)
        return JSONResponse(content=jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"method not found: {method}"))
    except A2AProtocolError as exc:
        return JSONResponse(content=jsonrpc_error(req_id, exc.code, exc.message))
