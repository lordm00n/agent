"""A2A SSE 客户端封装:基于官方 a2a-sdk CompatJsonRpcTransport 走 message/stream,首帧回调 contextId,取消时发 tasks/cancel。"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable

import httpx
from a2a.client.client import ClientCallContext
from a2a.compat.v0_3.jsonrpc_transport import CompatJsonRpcTransport
from a2a.types import CancelTaskRequest, Message, Part, Role, SendMessageRequest, TaskState
from google.protobuf.struct_pb2 import Struct

from server.telemetry import inject_trace_headers, record_a2a_attrs

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0)


def _extract_parts_text(parts) -> str:
    return "".join(p.text for p in parts if p.text)


def _task_state_name(state: int) -> str:
    if state == TaskState.TASK_STATE_COMPLETED:
        return "completed"
    if state == TaskState.TASK_STATE_FAILED:
        return "failed"
    if state == TaskState.TASK_STATE_CANCELED:
        return "canceled"
    return "working"


async def stream_agent_task(
    *,
    endpoint_url: str,
    bearer_token: str,
    prompt: str,
    context_id: str | None = None,
    metadata: dict | None = None,
    on_task_started: Callable[[str, str], Awaitable[None]] | None = None,
    httpx_client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> dict:
    """向目标 A2A 端点发起 message/stream SSE 调用,实时触发首帧回调,并在被取消时联动 tasks/cancel。"""
    meta_struct = Struct()
    if metadata:
        meta_struct.update({k: v for k, v in metadata.items() if v is not None})

    msg = Message(
        message_id=uuid.uuid4().hex,
        role=Role.ROLE_USER,
        parts=[Part(text=prompt)],
        context_id=context_id or "",
        metadata=meta_struct if metadata else None,
    )
    req = SendMessageRequest(message=msg)
    call_headers = inject_trace_headers({"Authorization": f"Bearer {bearer_token}"})
    call_ctx = ClientCallContext(service_parameters=call_headers)
    record_a2a_attrs(
        method="message/stream",
        message_id=msg.message_id,
        call_depth=(metadata or {}).get("call_depth"),
    )

    client = httpx_client_factory() if httpx_client_factory is not None else httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT)
    transport = CompatJsonRpcTransport(client, agent_card=None, url=endpoint_url, is_shared_httpx=True)

    resolved_context_id = context_id or ""
    resolved_task_id = ""
    notified = False
    chunks: list[str] = []
    final_status = "completed"
    error_message: str | None = None

    async def _maybe_notify(cid: str, tid: str) -> None:
        nonlocal notified, resolved_context_id, resolved_task_id
        if cid:
            resolved_context_id = cid
        if tid:
            resolved_task_id = tid
        if not notified and resolved_context_id and resolved_task_id:
            notified = True
            if on_task_started is not None:
                await on_task_started(resolved_context_id, resolved_task_id)

    try:
        async for event in transport.send_message_streaming(req, context=call_ctx):
            kind = event.WhichOneof("payload")
            if kind == "task":
                t = event.task
                await _maybe_notify(t.context_id, t.id)
                for art in t.artifacts:
                    text = _extract_parts_text(art.parts)
                    if text:
                        chunks.append(text)
                state = _task_state_name(t.status.state)
                if state != "working":
                    final_status = state
                    if state == "failed" and t.status.HasField("message"):
                        error_message = _extract_parts_text(t.status.message.parts) or error_message
            elif kind == "artifact_update":
                au = event.artifact_update
                await _maybe_notify(au.context_id, au.task_id)
                text = _extract_parts_text(au.artifact.parts)
                if text:
                    chunks.append(text)
            elif kind == "status_update":
                su = event.status_update
                await _maybe_notify(su.context_id, su.task_id)
                state = _task_state_name(su.status.state)
                if state != "working":
                    final_status = state
                    if state == "failed" and su.status.HasField("message"):
                        error_message = _extract_parts_text(su.status.message.parts) or error_message
            elif kind == "message":
                text = _extract_parts_text(event.message.parts)
                if text:
                    chunks.append(text)
    except asyncio.CancelledError:
        if resolved_task_id:
            try:
                await asyncio.shield(
                    asyncio.wait_for(
                        transport.cancel_task(CancelTaskRequest(id=resolved_task_id), context=call_ctx),
                        timeout=5.0,
                    )
                )
            except Exception:
                logger.warning("A2A tasks/cancel failed for task %s", resolved_task_id, exc_info=True)
        raise
    finally:
        record_a2a_attrs(task_id=resolved_task_id or None, state=final_status)
        await client.aclose()

    return {
        "status": final_status,
        "context_id": resolved_context_id,
        "task_id": resolved_task_id,
        "output": "".join(chunks),
        "error": error_message,
    }
