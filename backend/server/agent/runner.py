"""RunManager:把 agent_loop 的执行从 HTTP 请求上摘下来(spec §4/§7)。

Runner 管「活着的 run」:每个活跃 run 一份 RunState(后台 task + 带 seq 的
事件缓冲 + 订阅游标),DB 管「死去的 run」(终局落库后注册表即移除)。
订阅者断开只注销自己的游标,不影响后台 task;刷新后按 after_seq 重放。
"""

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from server.agent.context import repair_run_messages, system_message
from server.agent.events import AgentEvent, CancelledEvent, DoneEvent, ErrorEvent
from server.agent.loop import agent_loop
from server.db import agents as agent_store
from server.db import messages as msg_store
from server.db import sessions as store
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


class RunManager:
    """进程内单例(挂 app.state);多 worker 部署即失效,spec 已明确单进程假设。"""

    def __init__(self, session_factory, llm, registry, workspace_root: str):
        self._factory = session_factory
        self._llm = llm
        self._registry = registry
        self._workspace_root = workspace_root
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
                    history = await self._history_messages(s, session_id)
                    run = await store.create_run(s, sess, prompt=content, user_content=expanded)
                    out_session_id = sess.id
                else:
                    history = []
                    sess, run = await store.create_session_and_run(
                        s, user_id=user_id, agent_id=agent_id,
                        title=derive_title(content), prompt=content, user_content=expanded,
                    )
                    out_session_id = sess.id

            system = system_prompt
            skills_section = render_skills_section(catalog)
            if skills_section:
                system = f"{system}\n\n{skills_section}" if system else skills_section
            prefix = [system_message(system)] if system else []
            messages = prefix + history + [{"role": "user", "content": expanded}]

            state = RunState(run_id=run.id, session_id=out_session_id, user_id=user_id)
            self._runs[run.id] = state
            self._active_by_session[out_session_id] = run.id
            state.task = asyncio.create_task(self._execute(state, messages))
            return out_session_id, run.id

    async def _history_messages(self, s, session_id: str) -> list:
        """拼历史视图:全部已落库消息按 run 分组修补;损坏的 run 整体跳过并记日志。"""
        runs = await store.list_runs(s, session_id)
        grouped = msg_store.messages_by_run(await msg_store.list_session_messages(s, session_id))
        history: list = []
        for run in runs:
            run_messages = grouped.get(run.id)
            if not run_messages:
                continue
            repaired = repair_run_messages(run_messages, run.status)
            if repaired is None:
                logger.warning("skip damaged run %s in session %s context", run.id, session_id)
                continue
            history.extend(repaired)
        return history

    async def _persist_message(self, state: RunState, message: dict) -> None:
        """loop 的 on_message 回调:逐条独立事务落库;失败包装成 persistence 错误上抛。"""
        try:
            async with self._factory() as s:
                await msg_store.append_message(s, state.session_id, state.run_id, message)
        except Exception as e:
            logger.exception("message persistence failed for run %s", state.run_id)
            raise RuntimeError(f"message persistence failed: {e}") from e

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

    async def _execute(self, state: RunState, messages: list) -> None:
        """后台 task 主体:消费 agent_loop(消息经回调逐条落库),编号入缓冲;终局只翻状态再广播。"""
        try:
            async for event in agent_loop(
                messages, self._llm, self._registry,
                on_message=lambda message: self._persist_message(state, message),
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
