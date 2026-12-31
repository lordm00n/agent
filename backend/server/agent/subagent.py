"""SubAgent 运行时:基于隐藏子会话(trigger=subagent)复跑 agent_loop,复用 messages/compactions/RunStream。"""

import asyncio
import logging
from collections.abc import Sequence
from contextlib import aclosing, asynccontextmanager, nullcontext

from server.agent.context import system_message
from server.agent.events import (
    CancelledEvent,
    DoneEvent,
    ErrorEvent,
    TextDeltaEvent,
    ToolEndEvent,
    ToolStartEvent,
)
from server.agent.loop import agent_loop
from server.agent.run_context import RunContext, history_view
from server.agent.run_state import RunState
from server.agent.run_stream import RunStream
from server.db import sessions as session_store
from server.db import tasks as task_store
from server.db.messages import RunInactive
from server.db.session_lock import SessionGone
from server.skills.loader import SkillCatalog
from server.skills.prompt import render_skills_section
from server.telemetry import trace_subagent
from server.tools.builtin import available_subagent_tool_names, build_registry
from server.tools.dispatcher import ExecutionContext
from server.tools.file_versions import FileVersionTracker

logger = logging.getLogger(__name__)

SUBAGENT_MAX_TURNS = 20
SUBAGENT_MAX_CONCURRENT = 4
SUBAGENT_MAX_PER_RUN = 8
SUBAGENT_MAX_OUTPUT_CHARS = 32_000


class _SubRunRevoked(Exception):
    """子 Run 已被其他实例回收或终局,属主须立刻停止写入。"""


def _build_subagent_system_prompt(name: str, agents_md_text: str, catalog: SkillCatalog | None) -> str:
    role_block = (
        f"# 角色与边界（临时 SubAgent：{name}）\n"
        "你是主 Agent 派生的 SubAgent，拥有跨追问延续的独立对话上下文，与父 Agent 共享同一工作区。\n"
        "- 请直接、独立完成分配或追问给你的任务，不要向用户反问。\n"
        "- 每次新一轮追问开始时共享工作区可能已被其他执行者改动；修改文件优先使用 `read`、`write`、`edit`，遇到 `FILE_CHANGED` 冲突必须重新 `read` 再合并，绝不通过 shell 强行覆盖。\n"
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


async def run_subagent(
    *,
    task_id: str,
    subagent_id: str,
    sub_run_id: str,
    name: str,
    turn: int,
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
    model: str = "",
    compaction_profile=None,
    allowed_tools: Sequence[str] | None = None,
    allowed_skills: Sequence[str] | None = None,
    register_state=None,
    unregister_state=None,
    is_cancelled=None,
    on_meta_updated=None,
) -> dict:
    """运行单轮 SubAgent:加载历史(含未闭合工具修补) → 跑 agent_loop(消息落 messages + 流推 RunStream) → 同步终局。"""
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
    effective_tools: set[str] | None = set(allowed_tools) if allowed_tools is not None else None
    if allowed_skills is not None:
        allowed_skill_set = set(allowed_skills)
        effective_catalog: SkillCatalog | None = (
            SkillCatalog(skills=[s for s in catalog.skills if s.name in allowed_skill_set])
            if catalog is not None
            else SkillCatalog(skills=[])
        )
        if allowed_skills:
            if effective_tools is not None:
                effective_tools.add("skill")
        elif effective_tools is None:
            effective_tools = set(available_subagent_tool_names(settings)) - {"skill"}
    elif effective_tools is not None and "skill" not in effective_tools:
        effective_catalog = SkillCatalog(skills=[])
    else:
        effective_catalog = catalog

    child_registry = build_registry(workspace, effective_catalog, child_ctx, allowed_tools=effective_tools)
    sys_prompt = _build_subagent_system_prompt(name, agents_md_text, effective_catalog)

    async with session_factory() as s:
        history, history_seqs, latest = await history_view(s, subagent_id)
    messages: list[dict] = [system_message(sys_prompt), *history]
    seqs: list[int | None] = [None, *history_seqs]

    state = RunState(
        run_id=sub_run_id,
        session_id=subagent_id,
        user_id=user_id,
        agent_id=agent_id,
        trigger="subagent",
        messages=messages,
        seqs=seqs,
        boundary_seq=latest.boundary_seq if latest is not None else 0,
        summary=latest.summary if latest is not None else None,
        compaction_created_at=latest.created_at if latest is not None else None,
        registry=child_registry,
    )

    owner_for_write = owner_instance_id if redis_client is not None else None

    @asynccontextmanager
    async def _sub_run_write(st: RunState, *, message: bool = False):
        st.writing = True
        try:
            async with session_factory() as s:
                if not st.finished and not message:
                    row = await session_store.lock_run_owner(s, st.run_id)
                    if (
                        row is None
                        or row.status != "running"
                        or (owner_for_write and row.owner_instance_id != owner_for_write)
                    ):
                        raise RunInactive(row.status if row else None)
                yield s
        except (RunInactive, SessionGone) as exc:
            if isinstance(exc, RunInactive):
                st.final_status = exc.status
            raise _SubRunRevoked() from exc
        finally:
            st.writing = False

    run_stream = RunStream(session_factory, redis_client, _sub_run_write)
    sub_ctx = RunContext(
        state,
        session_factory=session_factory,
        llm=llm,
        model=model or getattr(settings, "model", ""),
        registry=child_registry,
        profile=compaction_profile,
        run_write=_sub_run_write,
        publish=run_stream.publish,
        owner_instance_id=owner_for_write,
        task_manager=None,
    )

    base_meta = {
        "task_id": task_id,
        "subagent_id": subagent_id,
        "subagent_run_id": sub_run_id,
        "turn": turn,
        "name": name,
    }
    last_action = "已派发"
    last_action_seq = 0

    async def _update_action(action: str) -> None:
        nonlocal last_action, last_action_seq
        if action == last_action:
            return
        last_action = action
        last_action_seq += 1
        meta = {**base_meta, "last_action": last_action, "last_action_seq": last_action_seq}
        try:
            async with session_factory() as s:
                updated = await task_store.update_running_task_meta(s, task_id, meta)
            if updated is not None and on_meta_updated is not None:
                await on_meta_updated([updated])
        except Exception:
            logger.warning("failed to update subagent last_action for %s", task_id, exc_info=True)

    async def _finish_sub_run(status: str, terminal_ev, error: str | None = None) -> None:
        if state.finished:
            return
        async def _commit():
            async with session_factory() as s:
                won = await session_store.finish_run(s, sub_run_id, status, error=error)
            state.finished = True
            if won:
                try:
                    await run_stream.publish(state, terminal_ev)
                except Exception:
                    logger.warning("failed to publish terminal event for subagent run %s", sub_run_id, exc_info=True)
        await asyncio.shield(asyncio.create_task(_commit()))

    if register_state is not None:
        register_state(state)
    lease_cm = sandbox_handle.lease() if sandbox_handle is not None else nullcontext()
    with trace_subagent(
        name=name, subagent_id=subagent_id, sub_run_id=sub_run_id,
        task_id=task_id, turn=turn, agent_id=agent_id,
    ) as sub_trace:
        try:
            async with lease_cm:
                async with aclosing(
                    agent_loop(
                        state.messages,
                        llm,
                        child_registry,
                        max_turns=SUBAGENT_MAX_TURNS,
                        on_message=sub_ctx.persist_message,
                        before_request=sub_ctx.before_request,
                    )
                ) as stream:
                    async for ev in stream:
                        if isinstance(ev, TextDeltaEvent):
                            await run_stream.publish(state, ev)
                            if ev.content and last_action == "已派发":
                                await _update_action("正在生成回复")
                        elif isinstance(ev, ToolStartEvent):
                            await run_stream.publish(state, ev)
                            await _update_action(_format_last_action(ev.name, ev.args))
                        elif isinstance(ev, ToolEndEvent):
                            await run_stream.publish(state, ev)
                        elif isinstance(ev, ErrorEvent):
                            sub_trace.finish(error=ev.message)
                            await _finish_sub_run("failed", ev, error=ev.message)
                            raise RuntimeError(ev.message)
                        elif isinstance(ev, DoneEvent):
                            raw_output = _extract_final_output(state.messages)
                            if not raw_output:
                                msg = "子任务结束时未返回有效答复"
                                sub_trace.finish(error=msg)
                                await _finish_sub_run("failed", ErrorEvent(message=msg), error=msg)
                                raise RuntimeError(msg)
                            await _finish_sub_run("completed", ev)
                            output, truncated = _truncate_text(raw_output, SUBAGENT_MAX_OUTPUT_CHARS)
                            sub_trace.finish(output)
                            return {
                                "subagent_id": subagent_id,
                                "output": output,
                                "truncated": truncated,
                            }
                        else:
                            await run_stream.publish(state, ev)
            msg = "子任务异常提前终止"
            sub_trace.finish(error=msg)
            await _finish_sub_run("failed", ErrorEvent(message=msg), error=msg)
            raise RuntimeError(msg)
        except _SubRunRevoked:
            state.finished = True
            sub_trace.finish(error="subagent run revoked")
            raise RuntimeError("subagent run revoked") from None
        except asyncio.CancelledError:
            if is_cancelled is not None and is_cancelled():
                await _finish_sub_run("cancelled", CancelledEvent())
            else:
                await _finish_sub_run("interrupted", ErrorEvent(message="server shutdown"), error="server shutdown")
            raise
        except Exception as exc:
            sub_trace.finish(error=str(exc))
            if not state.finished:
                await _finish_sub_run("failed", ErrorEvent(message=str(exc)), error=str(exc))
            raise
        finally:
            if unregister_state is not None:
                unregister_state(sub_run_id)
