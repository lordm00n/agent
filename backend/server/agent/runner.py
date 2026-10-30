"""RunManager:把 agent_loop 的执行从 HTTP 请求上摘下来(spec §4/§7)。

Runner 管「活着的 run」:每个活跃 run 一份 RunState(后台 task + 带 seq 的
事件缓冲 + 订阅游标),DB 管「死去的 run」(终局落库后注册表即移除)。
订阅者断开只注销自己的游标,不影响后台 task;刷新后按 after_seq 重放。
"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from server.agent import compaction as comp
from server.agent.context import repair_run_messages, system_message
from server.agent.events import (
    AgentEvent,
    CancelledEvent,
    CompactionEndEvent,
    CompactionStartEvent,
    DoneEvent,
    ErrorEvent,
)
from server.agent.loop import agent_loop
from server.db import agents as agent_store
from server.db import compactions as comp_store
from server.db import messages as msg_store
from server.db import sessions as store
from server.llm.openai_client import Finish, TextDelta
from server.skills.expand import expand_skill_commands
from server.skills.loader import default_roots, load_catalog
from server.skills.prompt import render_skills_section

logger = logging.getLogger(__name__)


class RunNotFound(Exception):
    """agent/session/run 不存在或不属于该用户 —— 路由统一转 404。"""


class RunConflict(Exception):
    """同一 session 已有 running 的 run —— 路由转 409。"""


def derive_title(prompt: str) -> str:
    """标题:折叠空白后按 Unicode 码点截前 10 字(Python str 切片即码点,emoji 不劈半)。"""
    return re.sub(r"\s+", " ", prompt).strip()[:10]


@dataclass
class RunState:
    run_id: str
    session_id: str
    user_id: str
    buffer: list = field(default_factory=list)  # [(seq, event)],seq 从 1 递增
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    finish_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task | None = None
    finished: bool = False
    final_status: str | None = None
    seqs: list = field(default_factory=list)  # 与 loop 的 messages 平行:真实消息的 DB seq,system/摘要/占位为 None
    boundary_seq: int = 0
    summary: str | None = None
    compaction_created_at: object = None


class RunManager:
    """进程内单例(挂 app.state);多 worker 部署即失效,spec 已明确单进程假设。"""

    def __init__(self, session_factory, llm, registry, workspace_root: str, model: str = "gpt-4o-mini", compaction_profile=None):
        self._factory = session_factory
        self._llm = llm
        self._registry = registry
        self._workspace_root = workspace_root
        self._model = model
        self._compaction_profile = compaction_profile
        self._runs: dict[str, RunState] = {}
        self._active_by_session: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def start_run(self, user_id: str, agent_id: str, session_id: str | None, content: str):
        """校验归属/串行 → 建 run + 首条 user 消息 → 拼上下文 → 后台 task 启动。返回 (session_id, run_id)。"""
        # skills 每 run 重扫;展开结果是首条 user 消息的落库内容,必须先于建行事务算好
        catalog = load_catalog(*default_roots(self._workspace_root))
        expanded = expand_skill_commands(content, catalog)
        async with self._lock:
            async with self._factory() as s:
                agent = await agent_store.get_agent(s, agent_id)
                if agent is None:
                    raise RunNotFound("agent not found")
                system_prompt = agent.system_prompt
                if session_id is not None:
                    sess = await store.get_owned_session(s, user_id, session_id)
                    if sess is None or sess.agent_id != agent_id:
                        raise RunNotFound("session not found")
                    if session_id in self._active_by_session or await store.has_running_run(s, session_id):
                        raise RunConflict("session already has a running run")
                    history, history_seqs, latest = await self._history_view(s, session_id)
                    run = await store.create_run(s, sess, prompt=content, user_content=expanded)
                    out_session_id = sess.id
                else:
                    history, history_seqs, latest = [], [], None
                    sess, run = await store.create_session_and_run(
                        s, user_id=user_id, agent_id=agent_id,
                        title=derive_title(content), prompt=content, user_content=expanded,
                    )
                    out_session_id = sess.id
                rows = await msg_store.list_session_messages(s, out_session_id)
                current_seq = rows[-1].seq  # 刚落库的首条 user 消息

            system = system_prompt
            skills_section = render_skills_section(catalog)
            if skills_section:
                system = f"{system}\n\n{skills_section}" if system else skills_section
            prefix = [system_message(system)] if system else []
            messages = prefix + history + [{"role": "user", "content": expanded}]
            seqs = [None] * len(prefix) + history_seqs + [current_seq]

            state = RunState(run_id=run.id, session_id=out_session_id, user_id=user_id)
            if latest is not None:
                state.boundary_seq = latest.boundary_seq
                state.summary = latest.summary
                state.compaction_created_at = latest.created_at
            self._runs[run.id] = state
            self._active_by_session[out_session_id] = run.id
            state.task = asyncio.create_task(self._execute(state, messages, seqs))
            return out_session_id, run.id

    async def _history_view(self, s, session_id: str):
        """拼历史视图:最新检查点之后的已落库消息按 run 分组修补。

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

    async def _persist_message(self, state: RunState, message: dict, usage_tokens=None) -> None:
        """loop 的 on_message 回调:逐条独立事务落库并回填 seq;失败包装成 persistence 错误上抛。"""
        try:
            async with self._factory() as s:
                row = await msg_store.append_message(
                    s, state.session_id, state.run_id, message, usage_tokens=usage_tokens
                )
            state.seqs.append(row.seq)
        except Exception as e:
            logger.exception("message persistence failed for run %s", state.run_id)
            raise RuntimeError(f"message persistence failed: {e}") from e

    async def _before_request(self, state: RunState, messages: list) -> None:
        """loop 的 before_request 回调:超阈值时摘要旧段、写检查点、就地改写上下文。"""
        profile = self._compaction_profile
        if profile is None:
            return
        prefix_len = 1 if messages and messages[0].get("role") == "system" else 0
        retained_start = prefix_len + (1 if state.summary is not None else 0)
        async with self._factory() as s:
            rows = await msg_store.list_session_messages(s, state.session_id)
        usage_by_seq = {r.seq: (r.usage_tokens, r.created_at) for r in rows if r.usage_tokens}
        tools_tokens = comp.estimate_text(json.dumps(self._registry.schemas(), ensure_ascii=False))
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
            segment = [
                msg_store.message_to_dict(r) for r in rows if state.boundary_seq < r.seq <= candidate
            ]
            summary = await self._generate_summary(state.summary, segment)
            async with self._factory() as s:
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

    async def subscribe(self, run_id: str, after_seq: int = 0) -> AsyncIterator[tuple[int, AgentEvent]]:
        """按游标订阅:先重放 buffer 中 seq > after_seq,再转实时;已终局且不在册则合成终局事件。"""
        state = self._runs.get(run_id)
        if state is None:
            async with self._factory() as s:
                run = await store.get_run(s, run_id)
            if run is None:
                raise RunNotFound("run not found")
            yield after_seq + 1, self._synthetic(run)
            return
        cursor = after_seq  # 已读事件数;buffer 下标 = seq - 1
        while True:
            async with state.condition:
                while len(state.buffer) <= cursor and not state.finished:
                    await state.condition.wait()
                if len(state.buffer) <= cursor:
                    return  # 已终局且读完尾部
                seq, event = state.buffer[cursor]
                cursor += 1
            yield seq, event

    async def cancel(self, user_id: str, run_id: str) -> str:
        """取消运行中的 run 并等终局落定;已终局幂等返回当前状态(第一终局者胜)。"""
        async with self._factory() as s:
            owned = await store.get_owned_run(s, user_id, run_id)
            if owned is None:
                raise RunNotFound("run not found")
            db_status = owned[0].status
        state = self._runs.get(run_id)
        if state is None:
            return db_status
        if state.task is not None and not state.task.done():
            state.task.cancel()
            try:
                await state.task
            except asyncio.CancelledError:
                pass  # task 包装层一般已吞掉,这里兜底
        async with self._factory() as s:
            run = await store.get_run(s, run_id)
        return run.status if run is not None else db_status

    # 删除 session 前的收尾与 cancel 同语义,单独命名供路由表达意图
    async def cancel_and_wait(self, user_id: str, run_id: str) -> str:
        return await self.cancel(user_id, run_id)

    async def _execute(self, state: RunState, messages: list, seqs: list) -> None:
        """后台 task 主体:消费 agent_loop(消息经回调逐条落库),编号入缓冲;终局只翻状态再广播。"""
        state.seqs = list(seqs)
        try:
            async for event in agent_loop(
                messages, self._llm, self._registry,
                on_message=lambda message, usage_tokens=None: self._persist_message(state, message, usage_tokens),
                before_request=lambda msgs: self._before_request(state, msgs),
            ):
                if isinstance(event, DoneEvent):
                    await self._finish_and_publish(state, "completed", event)
                    return
                if isinstance(event, ErrorEvent):
                    await self._finish_and_publish(state, "failed", event, error=event.message)
                    return
                await self._publish(state, event)
        except asyncio.CancelledError:
            # CancelledError 是 BaseException,不会被 loop 的 except Exception 吞掉;
            # 在此按 cancelled 终局,落库 await 安全(取消只投递一次)。吞掉异常让 task 正常结束。
            await self._finish_and_publish(state, "cancelled", CancelledEvent())
        except Exception as e:  # agent_loop 通常已把异常转 ErrorEvent,这里是最后防线
            await self._finish_and_publish(
                state, "failed", ErrorEvent(message=f"agent loop failed: {e}"), error=str(e)
            )

    async def _publish(self, state: RunState, event: AgentEvent) -> None:
        async with state.condition:
            state.buffer.append((len(state.buffer) + 1, event))
            state.condition.notify_all()

    async def _finish_and_publish(self, state: RunState, status: str, event: AgentEvent, error=None) -> None:
        """终局:per-run 锁串行化 + store 条件更新(仅状态),第一终局者胜;落后从注册表移除。"""
        async with state.finish_lock:
            if state.finished:
                return
            async with self._factory() as s:
                won = await store.finish_run(s, state.run_id, status, error=error)
                if not won:
                    run = await store.get_run(s, state.run_id)
                    if run is not None:
                        status = run.status
            state.finished = True
            state.final_status = status
            await self._publish(state, event)
            # 已连接的订阅者持有 state 引用仍能读完尾部;新订阅走 DB 合成终局
            self._runs.pop(state.run_id, None)
            if self._active_by_session.get(state.session_id) == state.run_id:
                self._active_by_session.pop(state.session_id, None)

    @staticmethod
    def _synthetic(run) -> AgentEvent:
        """已终局 run 的合成终局事件(重订阅时用,seq 由调用方给 after_seq+1)。"""
        if run.status == "completed":
            return DoneEvent()
        if run.status == "cancelled":
            return CancelledEvent()
        return ErrorEvent(message=run.error or run.status)
