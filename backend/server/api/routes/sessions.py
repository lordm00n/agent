"""sessions/runs 路由:协议层 —— 参数校验、状态码、响应头、SSE 转发(spec §5)。

执行与终局编排在 agent/runner.RunManager,SQL 在 db/sessions store,本文件不写规则。
"""

import asyncio
import json
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from server.agent.events import to_sse
from server.agent.runner import RunBadRequest, RunConflict, RunNotFound, RunSetupFailed
from server.agent.tasks import TaskUnavailable
from server.api.deps import get_current_user, get_session
from server.api.schemas.sessions import (
    CreateRunIn,
    RunOut,
    RunStatusOut,
    SessionDetailOut,
    SessionSummaryOut,
)
from server.api.schemas.tasks import BackgroundTaskOut
from server.db import messages as msg_store
from server.db import sessions as store
from server.db import tasks as task_store
from server.db.models import User

router = APIRouter(prefix="/api/v1", dependencies=[Depends(get_current_user)])

_HEARTBEAT_SECS = 15


def _sse_response(stream: AsyncIterator[str], headers: dict[str, str] | None = None) -> StreamingResponse:
    return StreamingResponse(stream, media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-store, no-transform",
        "X-Accel-Buffering": "no",
        **(headers or {}),
    })


async def _sse_stream(request: Request, run_id: str, after_seq: int) -> AsyncIterator[str]:
    """把 RunManager 订阅转成 SSE 文本;等待超时发注释心跳,防中间层断连。"""
    manager = request.app.state.run_manager
    agen = manager.subscribe(run_id, after_seq)
    pending = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(anext(agen))
            done, _ = await asyncio.wait({pending}, timeout=_HEARTBEAT_SECS)
            if not done:
                yield ": ping\n\n"
                continue
            task, pending = pending, None
            try:
                seq, event = task.result()
            except StopAsyncIteration:
                return
            except (RunSetupFailed, RunNotFound) as exc:
                # 传输故障不是 run 终局,不分配 seq,重连沿用客户端最后一个真实游标。
                retryable = isinstance(exc, RunSetupFailed)
                message = str(exc) if retryable else "会话已删除，请刷新列表。"
                notice = {"type": "stream_error", "message": message, "retryable": retryable}
                yield f"event: stream_error\ndata: {json.dumps(notice, ensure_ascii=False)}\n\n"
                return
            yield to_sse(event, seq)
    finally:
        # 先等 pending 的 anext 真正停下再关生成器,否则 aclose 会撞 already running
        if pending is not None:
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, StopAsyncIteration, RunSetupFailed, RunNotFound):
                pass
        await agen.aclose()


async def _session_sse_stream(agen: AsyncIterator[dict]) -> AsyncIterator[str]:
    """把会话级后台任务事件流转成 SSE 文本;等待超时发注释心跳。"""
    pending = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(anext(agen))
            done, _ = await asyncio.wait({pending}, timeout=_HEARTBEAT_SECS)
            if not done:
                yield ": ping\n\n"
                continue
            task, pending = pending, None
            try:
                event = task.result()
            except (StopAsyncIteration, TaskUnavailable):
                # 响应头已发,结束流让客户端重连;连接前的故障由异常处理器返回 503。
                return
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    finally:
        if pending is not None:
            pending.cancel()
            try:
                await pending
            except (asyncio.CancelledError, StopAsyncIteration, TaskUnavailable):
                pass
        await agen.aclose()


async def _wait_disconnect(request: Request) -> None:
    """挂起等待 ASGI http.disconnect 事件,供准备阶段感知客户端主动 abort。"""
    # 请求体已读完,直接等 receive;避免 is_disconnected 的 CancelScope 吞掉快速返回/失败时的取消。
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


@router.post("/agents/{agent_id}/runs")
async def start_run(
    agent_id: str,
    req: CreateRunIn,
    request: Request,
    user: User = Depends(get_current_user),
) -> Response:
    manager = request.app.state.run_manager
    start_task = asyncio.create_task(
        manager.start_run(
            user_id=user.id,
            agent_id=agent_id,
            session_id=req.session_id,
            content=req.content,
            mode=req.mode,
            workspace_dir=req.workspace_dir,
            model=req.model,
            attachment_ids=req.attachment_ids or None,
        )
    )
    disconnect_task = asyncio.create_task(_wait_disconnect(request))
    disconnected = False
    try:
        done, _ = await asyncio.wait(
            {start_task, disconnect_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        disconnected = disconnect_task in done
    finally:
        if not disconnect_task.done():
            disconnect_task.cancel()
            try:
                await disconnect_task
            except asyncio.CancelledError:
                pass
        if not disconnected and not start_task.done():
            start_task.cancel()
            try:
                await start_task
            except (asyncio.CancelledError, Exception):
                pass

    if not disconnected and await request.is_disconnected():
        disconnected = True

    if disconnected:
        # 响应头尚未发出客户端就已断开(准备阶段点停止):中止 start_run;
        # 若竞态下已建出 run,新建草稿会话直接删掉避免留幽灵 session,已有会话则取消该 run。
        if not start_task.done():
            start_task.cancel()
        try:
            session_id, run_id = await start_task
        except (asyncio.CancelledError, Exception):
            return Response(status_code=499)
        await manager.discard_start(user.id, session_id, run_id, draft=req.session_id is None)
        return Response(status_code=499)

    try:
        session_id, run_id = start_task.result()
    except RunBadRequest as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    except RunNotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from None
    except RunConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except RunSetupFailed as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    return _sse_response(
        _sse_stream(request, run_id, 0),
        headers={"X-Session-Id": session_id, "X-Run-Id": run_id},
    )


@router.get("/sessions", response_model=list[SessionSummaryOut])
async def list_sessions(
    agent_id: str | None = None,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    rows = await store.list_sessions(session, user.id, agent_id)
    origins = await store.resolve_session_origins(session, [sess for sess, *_ in rows])
    return [
        SessionSummaryOut(
            id=sess.id, agent_id=sess.agent_id, title=sess.title,
            mode=sess.mode, workspace_dir=sess.workspace_dir,
            model=(sess.meta or {}).get("model"),
            trigger=sess.trigger,
            parent_session_id=sess.parent_session_id,
            parent_agent_id=sess.parent_agent_id,
            **(origins.get(sess.id) or {}),
            created_at=sess.created_at, updated_at=sess.updated_at,
            latest_run_status=latest.status if latest is not None else None,
            active_run_id=active_id,
            running_task_count=running_tasks,
        )
        for sess, latest, active_id, running_tasks in rows
    ]


@router.get("/sessions/{session_id}", response_model=SessionDetailOut)
async def get_session_detail(
    session_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    sess = await store.get_owned_session(session, user.id, session_id)
    if sess is None or sess.trigger == "subagent":
        raise HTTPException(status_code=404, detail="session not found")
    runs = await store.list_runs(session, session_id)
    # 消息在 messages 表:按 run 分组组装回 runs[].messages(全部状态都带已落库消息)
    grouped = msg_store.messages_by_run(await msg_store.list_session_messages(session, session_id))
    bg_tasks = await task_store.list_session_tasks(session, session_id)
    origins = await store.resolve_session_origins(session, [sess])
    return SessionDetailOut(
        id=sess.id, agent_id=sess.agent_id, title=sess.title,
        mode=sess.mode, workspace_dir=sess.workspace_dir,
        model=(sess.meta or {}).get("model"),
        trigger=sess.trigger,
        parent_session_id=sess.parent_session_id,
        parent_agent_id=sess.parent_agent_id,
        **(origins.get(sess.id) or {}),
        created_at=sess.created_at, updated_at=sess.updated_at,
        runs=[
            RunOut(
                id=r.id, session_id=r.session_id, seq=r.seq, trigger=r.trigger, prompt=r.prompt,
                messages=grouped.get(r.id, []), status=r.status, error=r.error,
                created_at=r.created_at, finished_at=r.finished_at,
            )
            for r in runs
        ],
        background_tasks=[BackgroundTaskOut.model_validate(t) for t in bg_tasks],
    )


async def _session_events(
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    if await store.get_owned_session(session, user.id, session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    await session.close()  # SSE 长连接期间不占用数据库连接。
    async with request.app.state.task_manager.session_events(session_id) as events:
        yield events


@router.get("/sessions/{session_id}/events")
async def subscribe_session_events(events: AsyncIterator[dict] = Depends(_session_events)) -> StreamingResponse:
    return _sse_response(_session_sse_stream(events))


@router.get("/runs/{run_id}/events")
async def subscribe_events(
    run_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0, le=2**63 - 1),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session, scope="function"),
) -> StreamingResponse:
    owned = await store.get_owned_run(session, user.id, run_id)
    if owned is None:
        raise HTTPException(status_code=404, detail="run not found")
    await session.close()  # 阻塞订阅期间不能占用 DB 连接,否则属主可能拿不到连接写终局
    return _sse_response(_sse_stream(request, owned[0].id, after_seq))


@router.post("/runs/{run_id}/cancel", response_model=RunStatusOut, response_model_exclude_none=True)
async def cancel_run(
    run_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    # manager 查询或写入终局也需要连接,先释放归属查询的连接。
    async with request.app.state.session_factory() as session:
        owned = await store.get_owned_run(session, user.id, run_id)
        if owned is None or owned[1].trigger == "subagent":
            raise HTTPException(status_code=404, detail="run not found")
        run_id, session_id = owned[0].id, owned[0].session_id
    try:
        status, cascade = await request.app.state.run_manager.cancel_with_details(user_id=user.id, run_id=run_id)
    except RunNotFound:
        raise HTTPException(status_code=404, detail="run not found") from None
    except RunSetupFailed as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
    return RunStatusOut(id=run_id, session_id=session_id, status=status, cascade_cancel=cascade)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(
    session_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> None:
    try:
        await request.app.state.run_manager.delete_session(user_id=user.id, session_id=session_id)
    except RunNotFound:
        raise HTTPException(status_code=404, detail="session not found") from None
    except (RunConflict, store.SessionBusy) as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except RunSetupFailed as e:
        raise HTTPException(status_code=503, detail=str(e)) from None
