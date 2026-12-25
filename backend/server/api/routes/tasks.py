"""background_tasks 与 sub_agent 只读详情/SSE 路由:协议层 —— 仅做鉴权、状态码与 schema 转换。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from server.agent.tasks import TaskNotFound
from server.api.deps import get_current_user
from server.api.schemas.tasks import BackgroundTaskOut, SubagentDetailOut
from server.db import subagent_events as subagent_event_store
from server.db import tasks as task_store
from server.db.models import User

router = APIRouter(prefix="/api/v1", dependencies=[Depends(get_current_user)])

_HEARTBEAT_SECS = 15
_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-store, no-transform",
    "X-Accel-Buffering": "no",
}


async def _owned_subagent_task(request: Request, user_id: str, task_id: str):
    async with request.app.state.session_factory() as s:
        row = await task_store.get_owned_task(s, user_id, task_id)
    if row is None or row.tool_name != "sub_agent":
        raise HTTPException(status_code=404, detail="subagent task not found")
    return row


@router.post("/tasks/{task_id}/cancel", response_model=BackgroundTaskOut)
async def cancel_task(
    task_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    try:
        row = await request.app.state.task_manager.cancel_task(user_id=user.id, task_id=task_id)
    except TaskNotFound:
        raise HTTPException(status_code=404, detail="background task not found") from None
    return BackgroundTaskOut.model_validate(row)


@router.get("/tasks/{task_id}/subagent", response_model=SubagentDetailOut)
async def get_subagent_detail(
    task_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    user: User = Depends(get_current_user),
):
    task = await _owned_subagent_task(request, user.id, task_id)
    async with request.app.state.session_factory() as s:
        rows, has_more = await subagent_event_store.list_events(s, task.id, after_seq=after_seq, limit=limit)
    events = [subagent_event_store.serialize_event(r) for r in rows]
    next_seq = events[-1]["seq"] if events else after_seq
    return SubagentDetailOut(
        task=BackgroundTaskOut.model_validate(task),
        events=events,
        next_seq=next_seq,
        has_more=has_more,
    )


async def _subagent_sse_stream(agen: AsyncIterator[dict]) -> AsyncIterator[str]:
    async with aclosing(agen) as stream:
        it = stream.__aiter__()
        pending: asyncio.Task | None = None
        try:
            while True:
                if pending is None:
                    pending = asyncio.create_task(it.__anext__())
                done, _ = await asyncio.wait({pending}, timeout=_HEARTBEAT_SECS)
                if not done:
                    yield ": ping\n\n"
                    continue
                task = pending
                pending = None
                try:
                    event = task.result()
                except StopAsyncIteration:
                    return
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                try:
                    await pending
                except BaseException:
                    pass


@router.get("/tasks/{task_id}/subagent/events")
async def subscribe_subagent_events(
    task_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
) -> StreamingResponse:
    # 鉴权后立即释放 DB 连接,不跨 SSE 持连接
    await _owned_subagent_task(request, user.id, task_id)
    agen = request.app.state.task_manager.subscribe_subagent_events(task_id, after_seq=after_seq)
    return StreamingResponse(_subagent_sse_stream(agen), media_type="text/event-stream", headers=_SSE_HEADERS)
