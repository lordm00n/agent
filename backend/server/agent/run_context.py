"""Run 的消息视图:恢复历史,逐条持久化,按模型上下文预算生成检查点。"""

import json
import logging

from server.agent import compaction as comp
from server.agent.context import pack_task_result_messages, repair_run_messages, task_result_item
from server.agent.events import CompactionEndEvent, CompactionStartEvent, TaskResultEvent
from server.agent.run_state import RunState
from server.db import compactions as comp_store
from server.db import messages as msg_store
from server.db import sessions as store
from server.llm.openai_client import Finish, TextDelta
from server.telemetry import trace_compaction

logger = logging.getLogger(__name__)


async def history_view(s, session_id: str):
    """最新检查点之后的已落库消息按 run 分组修补。

    返回 (messages, seqs, latest_compaction);摘要以一条 user 消息置于最前,
    修补占位与摘要的 seq 为 None,真实消息带各自 DB seq 供压缩对齐。
    """
    rows = await msg_store.list_session_messages(s, session_id)
    runs = await store.list_runs(s, session_id)
    latest = await comp_store.latest_compaction(s, session_id)
    boundary = 0
    if latest is not None:
        if latest.boundary_seq > (rows[-1].seq if rows else 0):
            logger.warning("ignore compaction %s: boundary beyond history in session %s", latest.id, session_id)
            latest = None
        else:
            boundary = latest.boundary_seq
    history: list = []
    seqs: list = []
    for run in runs:
        run_rows = [r for r in rows if r.run_id == run.id and r.seq > boundary]
        if not run_rows:
            continue
        dicts = [msg_store.message_to_dict(r) for r in run_rows]
        repaired = repair_run_messages(dicts, run.status)
        if repaired is None:
            logger.warning("skip damaged run %s in session %s context", run.id, session_id)
            continue
        seq_by_obj = {id(d): r.seq for d, r in zip(dicts, run_rows)}
        history.extend(repaired)
        seqs.extend(seq_by_obj.get(id(m)) for m in repaired)
    if latest is not None:
        history = [comp.summary_message(latest.summary)] + history
        seqs = [None] + seqs
    return history, seqs, latest


class RunContext:
    """单次 agent_loop 的两个消息回调,共享同一份 RunState 和属主写保护。"""

    def __init__(
        self, state: RunState, *, session_factory, llm, model, registry, profile, run_write, publish,
        owner_instance_id, task_manager=None,
    ):
        self._state = state
        self._factory = session_factory
        self._llm = llm
        self._model = model
        self._registry = registry
        self._profile = profile
        self._run_write = run_write
        self._publish = publish
        self._owner_instance_id = owner_instance_id
        self._task_manager = task_manager

    async def persist_message(self, message: dict, usage_tokens=None) -> None:
        """逐条独立事务落库并回填 seq;失败包装成 persistence 错误上抛。"""
        state = self._state
        try:
            async with self._run_write(state, message=True) as s:
                row = await msg_store.append_message(
                    s, state.session_id, state.run_id, message, usage_tokens=usage_tokens,
                    owner_instance_id=self._owner_instance_id,
                )
            state.seqs.append(row.seq)
        except Exception as e:
            logger.exception("message persistence failed for run %s", state.run_id)
            raise RuntimeError(f"message persistence failed: {e}") from e

    async def _deliver_pending_subagent_results(self, messages: list) -> None:
        """忙时安全点(每次 client.stream 前):同事务领取已完成/失败的 sub_agent 结果并注入上下文。"""
        state = self._state
        if state.trigger in ("a2a", "subagent"):
            return
        async with self._run_write(state, message=True) as s:
            rows, claimed = await msg_store.deliver_subagent_results_in_tx(
                s,
                session_id=state.session_id,
                run_id=state.run_id,
                owner_instance_id=self._owner_instance_id,
                pack_messages=pack_task_result_messages,
            )
        if not rows:
            return
        for row in rows:
            messages.append(msg_store.message_to_dict(row))
            state.seqs.append(row.seq)
        await self._publish(
            state,
            TaskResultEvent(tasks=[task_result_item(t) for t in claimed], wakeup=False),
        )
        if self._task_manager is not None:
            for t in claimed:
                await self._task_manager.notify_task_updated(t.id)

    async def before_request(self, messages: list) -> None:
        """先在安全点领取已终局 SubAgent 回执,再按阈值做上下文压缩。"""
        await self._deliver_pending_subagent_results(messages)
        state = self._state
        profile = self._profile
        if profile is None:
            return
        prefix_len = 1 if messages and messages[0].get("role") == "system" else 0
        retained_start = prefix_len + (1 if state.summary is not None else 0)
        async with self._factory() as s:
            rows = await msg_store.list_session_messages(s, state.session_id)
        usage_by_seq = {r.seq: (r.usage_tokens, r.created_at) for r in rows if r.usage_tokens}
        registry = self._registry
        tools_tokens = comp.estimate_text(json.dumps(registry.schemas(), ensure_ascii=False)) if registry is not None else 0
        tokens = comp.estimate_context_tokens(
            messages, state.seqs, usage_by_seq,
            compaction_created_at=state.compaction_created_at, extra_tokens=tools_tokens,
        )
        if tokens <= profile.context_window - profile.reserve_tokens:
            return
        candidate = comp.choose_boundary(
            messages[retained_start:], state.seqs[retained_start:],
            profile.keep_recent_tokens, state.boundary_seq,
        )
        if candidate is None:
            return
        await self._publish(state, CompactionStartEvent())
        try:
            with trace_compaction(
                session_id=state.session_id, run_id=state.run_id, tokens_before=tokens, boundary_seq=candidate,
            ):
                segment = [
                    msg_store.message_to_dict(r) for r in rows if state.boundary_seq < r.seq <= candidate
                ]
                summary = await self._generate_summary(state.summary, segment)
                async with self._run_write(state) as s:
                    row = await comp_store.append_compaction(
                        s, state.session_id, boundary_seq=candidate, summary=summary,
                        tokens_before=tokens, model=self._model,
                    )
        except Exception as e:
            logger.exception("compaction failed for run %s", state.run_id)
            raise RuntimeError(f"compaction failed: {e}") from e
        retained_messages = messages[retained_start:]
        retained_seqs = state.seqs[retained_start:]
        cut = next(i for i, seq in enumerate(retained_seqs) if seq is not None and seq > candidate)
        messages[:] = messages[:prefix_len] + [comp.summary_message(summary)] + retained_messages[cut:]
        state.seqs[:] = state.seqs[:prefix_len] + [None] + retained_seqs[cut:]
        state.boundary_seq = candidate
        state.summary = summary
        state.compaction_created_at = row.created_at
        await self._publish(state, CompactionEndEvent())

    async def _generate_summary(self, previous_summary, segment: list) -> str:
        """直调当前模型生成摘要(不走 agent_loop,避免递归触发 before_request)。"""
        parts: list[str] = []
        finish_reason = None
        async for event in self._llm.stream(comp.build_summary_messages(previous_summary, segment), []):
            if isinstance(event, TextDelta):
                parts.append(event.content)
            elif isinstance(event, Finish):
                finish_reason = event.reason
        if finish_reason == "length":
            raise ValueError("summary generation hit the token cap and is incomplete")
        summary = "".join(parts).strip()
        if not summary:
            raise ValueError("summary generation returned empty text")
        return summary
