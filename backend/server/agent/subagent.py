"""SubAgent 运行时:独立上下文执行 agent_loop、可见事件落库与 Redis Stream、短动作摘要与资源释放。"""

import asyncio
import json
import logging
import time
from contextlib import nullcontext

from server.agent.context import system_message, user_message
from server.agent.events import DoneEvent, ErrorEvent, TextDeltaEvent, ToolEndEvent, ToolStartEvent
from server.agent.loop import agent_loop
from server.db import subagent_events as event_store
from server.skills.loader import SkillCatalog
from server.skills.prompt import render_skills_section
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext
from server.tools.file_versions import FileVersionTracker

logger = logging.getLogger(__name__)

SUBAGENT_MAX_TURNS = 20
SUBAGENT_MAX_CONCURRENT = 4
SUBAGENT_MAX_PER_RUN = 8
SUBAGENT_MAX_OUTPUT_CHARS = 32_000
SUBAGENT_MAX_TOOL_RESULT_CHARS = 16_000
SUBAGENT_STREAM_TTL = 3600
_TEXT_FLUSH_INTERVAL = 0.15
_TEXT_FLUSH_CHARS = 512


def subagent_stream_key(task_id: str) -> str:
    return f"subagent:events:{task_id}"


def _build_subagent_system_prompt(name: str, agents_md_text: str, catalog: SkillCatalog | None) -> str:
    role_block = (
        f"# 角色与边界（临时 SubAgent：{name}）\n"
        "你是主 Agent 派生的临时 SubAgent，拥有独立对话上下文，与父 Agent 共享同一工作区。\n"
        "- 请直接、独立完成分配给你的任务，不要向用户反问。\n"
        "- 修改文件优先使用 `read`、`write`、`edit`；若遇到 `FILE_CHANGED` 冲突，必须先重新 `read` 最新内容再判断如何合并，绝不通过 shell 强行覆盖。\n"
        "- 完成后给出清晰、自包含的最终答复（主 Agent 只会收到你的最终答复，看不到中间步骤）。"
    )
    sections = [x for x in (agents_md_text, render_skills_section(catalog) if catalog else "", role_block) if x]
    return "\n\n".join(sections)


def _format_last_action(tool_name: str, args: dict) -> str:
    path = args.get("path")
    if isinstance(path, str) and path.strip():
        short = path.strip().rsplit("/", 1)[-1][:48]
        if tool_name == "read":
            return f"正在读取 {short}"
        if tool_name == "edit":
            return f"正在修改 {short}"
        if tool_name == "write":
            return f"正在写入 {short}"
    if tool_name == "bash":
        return "正在执行命令"
    if tool_name == "codemode":
        return "正在运行脚本"
    if tool_name == "skill":
        sname = args.get("name")
        if isinstance(sname, str) and sname.strip():
            return f"正在加载技能 {sname.strip()[:32]}"
        return "正在加载技能"
    return f"正在调用 {tool_name}"


def _sanitize_tool_args(args: dict) -> dict:
    clean: dict = {}
    for k, v in (args or {}).items():
        if isinstance(v, str) and len(v) > 4000:
            clean[k] = v[:4000] + "…[truncated]"
        else:
            clean[k] = v
    return clean


def _truncate_text(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n[output truncated]", True


def _extract_final_output(messages: list[dict]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "assistant" and not msg.get("tool_calls"):
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


async def _publish_stream(redis_client, task_id: str, rows: list) -> None:
    if redis_client is None or not rows:
        return
    key = subagent_stream_key(task_id)
    try:
        async with redis_client.pipeline(transaction=True) as pipe:
            for row in rows:
                payload = json.dumps(event_store.serialize_event(row), ensure_ascii=False)
                pipe.xadd(key, {"event": payload}, id=f"{row.seq}-0")
            pipe.expire(key, SUBAGENT_STREAM_TTL)
            async with asyncio.timeout(3):
                await pipe.execute()
    except Exception:
        logger.warning("failed to publish subagent stream events for %s", task_id, exc_info=True)


async def run_subagent(
    *,
    task_id: str,
    name: str,
    task_prompt: str,
    session_id: str,
    user_id: str,
    agent_id: str,
    origin_run_id: str,
    mode: str,
    workspace,
    sandbox_handle,
    llm,
    agents_md_text: str,
    catalog: SkillCatalog | None,
    settings,
    session_factory,
    redis_client,
    owner_instance_id: str,
    on_meta_updated=None,
) -> dict:
    """运行单个临时 SubAgent:独立上下文 + 受限工具集 + 增量可见事件持久化。"""
    child_ctx = ExecutionContext(
        user_id=user_id,
        agent_id=agent_id,
        session_id=session_id,
        run_id=origin_run_id,
        mode=mode,
        trigger="subagent",
        is_subagent=True,
        workspace=workspace,
        task_manager=None,  # 子实例内部工具禁止再脱离生命周期转后台
        sandbox_handle=None,
        orchestration_targets=(),
        settings=settings,
        redis_client=redis_client,
        file_tracker=FileVersionTracker(),
    )
    child_registry = build_registry(workspace, catalog, child_ctx)
    sys_prompt = _build_subagent_system_prompt(name, agents_md_text, catalog)
    messages: list[dict] = [system_message(sys_prompt), user_message(task_prompt)]

    text_buf: list[str] = []
    text_buf_len = 0
    last_flush = time.monotonic()
    last_action = "正在分析"
    last_action_seq = 0

    async def _flush(extra_events: list[dict] | None = None, *, new_action: str | None = None) -> None:
        nonlocal text_buf, text_buf_len, last_flush, last_action, last_action_seq
        batch: list[dict] = []
        if text_buf:
            batch.append({"kind": event_store.KIND_TEXT, "content": "".join(text_buf)})
            text_buf = []
            text_buf_len = 0
        if extra_events:
            batch.extend(extra_events)
        last_flush = time.monotonic()
        if not batch and new_action is None:
            return
        meta_to_write = None
        if new_action is not None and new_action != last_action:
            last_action = new_action
            last_action_seq += 1
            meta_to_write = {
                "subagent_id": task_id,
                "last_action": last_action,
                "last_action_seq": last_action_seq,
            }
        async with session_factory() as s:
            rows = await event_store.append_events(
                s,
                session_id=session_id,
                task_id=task_id,
                owner_instance_id=owner_instance_id,
                events=batch,
                meta=meta_to_write,
            )
        await _publish_stream(redis_client, task_id, rows)
        if meta_to_write is not None and on_meta_updated is not None:
            await on_meta_updated(task_id, meta_to_write)

    lease_cm = sandbox_handle.lease() if sandbox_handle is not None else nullcontext()
    async with lease_cm:
        async for ev in agent_loop(messages, llm, child_registry, max_turns=SUBAGENT_MAX_TURNS):
            if isinstance(ev, TextDeltaEvent):
                if ev.content:
                    text_buf.append(ev.content)
                    text_buf_len += len(ev.content)
                    if text_buf_len >= _TEXT_FLUSH_CHARS or (time.monotonic() - last_flush) >= _TEXT_FLUSH_INTERVAL:
                        await _flush(new_action="正在生成回复" if last_action == "已派发" else None)
            elif isinstance(ev, ToolStartEvent):
                action = _format_last_action(ev.name, ev.args)
                await _flush(
                    [{
                        "kind": event_store.KIND_TOOL_START,
                        "tool_call_id": ev.id,
                        "tool_name": ev.name,
                        "args": _sanitize_tool_args(ev.args),
                    }],
                    new_action=action,
                )
            elif isinstance(ev, ToolEndEvent):
                result_str, _ = _truncate_text(ev.result, SUBAGENT_MAX_TOOL_RESULT_CHARS)
                await _flush([{
                    "kind": event_store.KIND_TOOL_END,
                    "tool_call_id": ev.id,
                    "content": result_str,
                }])
            elif isinstance(ev, ErrorEvent):
                await _flush()
                raise RuntimeError(ev.message)
            elif isinstance(ev, DoneEvent):
                await _flush()
                raw_output = _extract_final_output(messages)
                if not raw_output:
                    raise RuntimeError("子任务结束时未返回有效答复")
                output, truncated = _truncate_text(raw_output, SUBAGENT_MAX_OUTPUT_CHARS)
                return {
                    "subagent_id": task_id,
                    "output": output,
                    "truncated": truncated,
                }
        await _flush()
        raise RuntimeError("子任务异常提前终止")
