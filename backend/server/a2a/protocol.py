"""A2A JSON-RPC(message/send, message/stream, tasks/get, tasks/cancel) ↔ RunManager 桥接。"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from a2a.compat.v0_3 import types as v03

from server.agent.events import CancelledEvent, DoneEvent, ErrorEvent, TextDeltaEvent
from server.agent.run_state import RunBadRequest, RunConflict, RunNotFound, RunSetupFailed
from server.db import messages as msg_store
from server.db import sessions as session_store
from server.db.models import Run

_HEARTBEAT_SECS = 15

# JSON-RPC 2.0 & A2A 标准错误码
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_TASK_NOT_FOUND = -32001
ERR_SESSION_CONFLICT = -32002


class A2AProtocolError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def jsonrpc_ok(req_id: Any, result: Any) -> dict:
    payload = result.model_dump(by_alias=True, exclude_none=True, mode="json") if hasattr(result, "model_dump") else result
    return {"jsonrpc": "2.0", "id": req_id, "result": payload}


def jsonrpc_error(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def run_status_to_task_state(status: str) -> v03.TaskState:
    match status:
        case "running":
            return v03.TaskState.working
        case "completed":
            return v03.TaskState.completed
        case "failed":
            return v03.TaskState.failed
        case "cancelled" | "interrupted":
            return v03.TaskState.canceled
        case _:
            return v03.TaskState.unknown


def _status_message(text: str | None) -> v03.Message | None:
    if not text:
        return None
    return v03.Message(
        message_id="status",
        role=v03.Role.agent,
        parts=[v03.Part(root=v03.TextPart(text=text))],
    )


def build_task(run: Run, assistant_text: str = "") -> v03.Task:
    artifacts = None
    if assistant_text:
        artifacts = [
            v03.Artifact(
                artifact_id=f"{run.id}-output",
                parts=[v03.Part(root=v03.TextPart(text=assistant_text))],
            )
        ]
    return v03.Task(
        id=run.id,
        context_id=run.session_id,
        status=v03.TaskStatus(
            state=run_status_to_task_state(run.status),
            message=_status_message(run.error),
        ),
        artifacts=artifacts,
    )


def parse_send_params(params: dict, *, max_depth: int) -> tuple[str, str | None, int, str | None, str | None]:
    """解析 message/send 与 message/stream 参数,返回 (prompt, context_id, call_depth, parent_session_id, parent_agent_id)。"""
    raw_msg = params.get("message")
    if not isinstance(raw_msg, dict):
        raise A2AProtocolError(ERR_INVALID_PARAMS, "params.message is required")
    try:
        msg = v03.Message.model_validate(raw_msg)
    except Exception as exc:
        raise A2AProtocolError(ERR_INVALID_PARAMS, f"invalid message: {exc}") from None

    texts: list[str] = []
    for part in msg.parts:
        root = part.root
        if isinstance(root, v03.TextPart) and root.text:
            texts.append(root.text)
    prompt = "\n".join(texts).strip()
    if not prompt:
        raise A2AProtocolError(ERR_INVALID_PARAMS, "message must contain non-empty text part")

    meta = dict(params.get("metadata") or {})
    if isinstance(msg.metadata, dict):
        meta.update(msg.metadata)
    try:
        call_depth = int(meta.get("call_depth") or 0)
    except (TypeError, ValueError):
        raise A2AProtocolError(ERR_INVALID_PARAMS, "metadata.call_depth must be an integer") from None
    if call_depth < 0:
        raise A2AProtocolError(ERR_INVALID_PARAMS, "metadata.call_depth must be non-negative")
    if call_depth > max_depth:
        raise A2AProtocolError(
            ERR_INVALID_PARAMS,
            f"A2A 编排调用深度超过上限（depth={call_depth}, max={max_depth}），已拒绝以防循环编排。",
        )
    parent_session_id = meta.get("parent_session_id")
    parent_agent_id = meta.get("parent_agent_id")
    context_id = msg.context_id or None
    return (
        prompt,
        context_id,
        call_depth,
        str(parent_session_id) if parent_session_id else None,
        str(parent_agent_id) if parent_agent_id else None,
    )


async def _start_a2a_run(
    run_manager,
    *,
    user_id: str,
    agent_id: str,
    params: dict,
    max_depth: int,
    parent_trace_ctx: object = None,
) -> tuple[str, str]:
    prompt, context_id, call_depth, parent_session_id, parent_agent_id = parse_send_params(params, max_depth=max_depth)
    try:
        return await run_manager.start_run(
            user_id=user_id,
            agent_id=agent_id,
            session_id=context_id,
            content=prompt,
            mode="sandbox",
            trigger="a2a",
            parent_session_id=parent_session_id,
            parent_agent_id=parent_agent_id,
            call_depth=call_depth,
            parent_trace_ctx=parent_trace_ctx,
        )
    except RunBadRequest as exc:
        raise A2AProtocolError(ERR_INVALID_PARAMS, str(exc)) from None
    except RunNotFound as exc:
        raise A2AProtocolError(ERR_TASK_NOT_FOUND, str(exc)) from None
    except RunConflict as exc:
        raise A2AProtocolError(ERR_SESSION_CONFLICT, str(exc)) from None
    except RunSetupFailed as exc:
        raise A2AProtocolError(ERR_INTERNAL, str(exc)) from None


async def _load_run_output(session_factory, run_id: str, session_id: str) -> str:
    async with session_factory() as s:
        grouped = msg_store.messages_by_run(await msg_store.list_session_messages(s, session_id))
    parts = [
        m["content"]
        for m in grouped.get(run_id, [])
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"]
    ]
    return "\n".join(parts)


async def handle_message_send(
    *,
    req_id: Any,
    session_factory,
    run_manager,
    user_id: str,
    agent_id: str,
    params: dict,
    max_depth: int,
    parent_trace_ctx: object = None,
) -> dict:
    session_id, run_id = await _start_a2a_run(
        run_manager, user_id=user_id, agent_id=agent_id, params=params, max_depth=max_depth,
        parent_trace_ctx=parent_trace_ctx,
    )
    chunks: list[str] = []
    async for _seq, event in run_manager.subscribe(run_id, 0):
        if isinstance(event, TextDeltaEvent):
            chunks.append(event.content)
    async with session_factory() as s:
        run = await session_store.get_run(s, run_id)
    if run is None:
        raise A2AProtocolError(ERR_TASK_NOT_FOUND, "task not found")
    output = "".join(chunks) or await _load_run_output(session_factory, run_id, session_id)
    return jsonrpc_ok(req_id, build_task(run, output))


async def start_message_stream(
    *,
    req_id: Any,
    run_manager,
    user_id: str,
    agent_id: str,
    params: dict,
    max_depth: int,
    parent_trace_ctx: object = None,
) -> AsyncIterator[str]:
    """鉴权与建 run 完成后立刻释放 DB 连接,再返回 SSE 异步生成器;首帧固定下发 Task(working, contextId)。"""
    session_id, run_id = await _start_a2a_run(
        run_manager, user_id=user_id, agent_id=agent_id, params=params, max_depth=max_depth,
        parent_trace_ctx=parent_trace_ctx,
    )

    def _sse(result: Any) -> str:
        return f"data: {json.dumps(jsonrpc_ok(req_id, result), ensure_ascii=False)}\n\n"

    async def _stream() -> AsyncIterator[str]:
        # 第 1 帧立刻下发 Task(id=run_id, contextId=session_id, state=working),主会话卡片即刻可跳转
        yield _sse(
            v03.Task(
                id=run_id,
                context_id=session_id,
                status=v03.TaskStatus(state=v03.TaskState.working),
            )
        )
        agen = run_manager.subscribe(run_id, 0)
        pending = None
        terminal_sent = False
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
                    _seq, event = task.result()
                except StopAsyncIteration:
                    break
                except (RunSetupFailed, RunNotFound) as exc:
                    terminal_sent = True
                    yield _sse(
                        v03.TaskStatusUpdateEvent(
                            task_id=run_id,
                            context_id=session_id,
                            status=v03.TaskStatus(state=v03.TaskState.failed, message=_status_message(str(exc))),
                            final=True,
                        )
                    )
                    return

                if isinstance(event, TextDeltaEvent):
                    yield _sse(
                        v03.TaskArtifactUpdateEvent(
                            task_id=run_id,
                            context_id=session_id,
                            artifact=v03.Artifact(
                                artifact_id=f"{run_id}-output",
                                parts=[v03.Part(root=v03.TextPart(text=event.content))],
                            ),
                            append=True,
                        )
                    )
                elif isinstance(event, DoneEvent):
                    terminal_sent = True
                    yield _sse(
                        v03.TaskStatusUpdateEvent(
                            task_id=run_id,
                            context_id=session_id,
                            status=v03.TaskStatus(state=v03.TaskState.completed),
                            final=True,
                        )
                    )
                    return
                elif isinstance(event, ErrorEvent):
                    terminal_sent = True
                    yield _sse(
                        v03.TaskStatusUpdateEvent(
                            task_id=run_id,
                            context_id=session_id,
                            status=v03.TaskStatus(state=v03.TaskState.failed, message=_status_message(event.message)),
                            final=True,
                        )
                    )
                    return
                elif isinstance(event, CancelledEvent):
                    terminal_sent = True
                    yield _sse(
                        v03.TaskStatusUpdateEvent(
                            task_id=run_id,
                            context_id=session_id,
                            status=v03.TaskStatus(state=v03.TaskState.canceled),
                            final=True,
                        )
                    )
                    return
            if not terminal_sent:
                yield _sse(
                    v03.TaskStatusUpdateEvent(
                        task_id=run_id,
                        context_id=session_id,
                        status=v03.TaskStatus(state=v03.TaskState.completed),
                        final=True,
                    )
                )
        finally:
            if pending is not None:
                pending.cancel()
                try:
                    await pending
                except (asyncio.CancelledError, StopAsyncIteration, RunSetupFailed, RunNotFound):
                    pass
            await agen.aclose()

    return _stream()


async def handle_tasks_get(
    *,
    req_id: Any,
    session_factory,
    user_id: str,
    agent_id: str,
    params: dict,
) -> dict:
    task_id = params.get("id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise A2AProtocolError(ERR_INVALID_PARAMS, "params.id is required")
    async with session_factory() as s:
        owned = await session_store.get_owned_run(s, user_id, task_id)
    if owned is None or owned[1].agent_id != agent_id:
        raise A2AProtocolError(ERR_TASK_NOT_FOUND, "task not found")
    run, sess = owned
    output = await _load_run_output(session_factory, run.id, sess.id)
    return jsonrpc_ok(req_id, build_task(run, output))


async def handle_tasks_cancel(
    *,
    req_id: Any,
    session_factory,
    run_manager,
    user_id: str,
    agent_id: str,
    params: dict,
) -> dict:
    task_id = params.get("id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise A2AProtocolError(ERR_INVALID_PARAMS, "params.id is required")
    # 归属校验完立刻释放 DB 连接,再交由 RunManager 跨实例取消并等待真实终局
    async with session_factory() as s:
        owned = await session_store.get_owned_run(s, user_id, task_id)
    if owned is None or owned[1].agent_id != agent_id:
        raise A2AProtocolError(ERR_TASK_NOT_FOUND, "task not found")
    try:
        await run_manager.cancel_and_wait(user_id=user_id, run_id=task_id)
    except RunNotFound:
        raise A2AProtocolError(ERR_TASK_NOT_FOUND, "task not found") from None
    except RunSetupFailed as exc:
        raise A2AProtocolError(ERR_INTERNAL, str(exc)) from None
    async with session_factory() as s:
        run = await session_store.get_run(s, task_id)
    if run is None:
        raise A2AProtocolError(ERR_TASK_NOT_FOUND, "task not found")
    output = await _load_run_output(session_factory, run.id, run.session_id)
    return jsonrpc_ok(req_id, build_task(run, output))
