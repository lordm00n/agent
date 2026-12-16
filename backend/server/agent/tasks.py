"""BackgroundTaskManager:通用后台工具任务运行态注册表、终止、会话级 SSE 与唤醒调度。"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

from server.db import tasks as task_store
from server.db.models import BackgroundTask

logger = logging.getLogger(__name__)


class TaskNotFound(Exception):
    """后台任务不存在或不属于当前用户 —— 路由统一转 404。"""


@dataclass
class BackgroundTaskHandle:
    task_id: str
    session_id: str
    user_id: str
    coro_task: asyncio.Task
    watcher_task: asyncio.Task | None = None
    cancel_requested: bool = False
    suppress_wakeup: bool = False


def serialize_task(row: BackgroundTask) -> dict:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "origin_run_id": row.origin_run_id,
        "tool_call_id": row.tool_call_id,
        "tool_name": row.tool_name,
        "args": row.args,
        "status": row.status,
        "result": row.result,
        "error": row.error,
        "wakeup_run_id": row.wakeup_run_id,
        "notice_delivered": row.notice_delivered,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
    }


class BackgroundTaskManager:
    """进程内单例(挂 app.state):_live 仅持 running 任务防 GC 回收,终局落库后立刻移除。"""

    def __init__(self, session_factory, wakeup_fn: Callable[[str], Awaitable[str | None]] | None = None, *, instance_id: str = ""):
        self._factory = session_factory
        self._wakeup_fn = wakeup_fn
        self._instance_id = instance_id
        self._shutting_down = False
        self._live: dict[str, BackgroundTaskHandle] = {}
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        # ponytail: 进程内单锁串行化任务落库写操作,避免并发 adopt/finish 撞 SQLite StaticPool 事务交错
        self._db_lock = asyncio.Lock()

    def bind_wakeup(self, wakeup_fn: Callable[[str], Awaitable[str | None]]) -> None:
        self._wakeup_fn = wakeup_fn

    async def adopt(
        self,
        *,
        coro_task: asyncio.Task,
        session_id: str,
        user_id: str,
        agent_id: str,
        origin_run_id: str,
        tool_call_id: str,
        tool_name: str,
        args: dict,
    ) -> str:
        """接管超时未完的工具协程:落库 running → 注册 _live → 挂 watcher → 推 task_started。"""
        async with self._db_lock:
            async with self._factory() as s:
                row = await task_store.create_task(
                    s,
                    session_id=session_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    origin_run_id=origin_run_id,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    args=args,
                    owner_instance_id=self._instance_id,
                )
                task_id = row.id
                task_payload = serialize_task(row)
        handle = BackgroundTaskHandle(
            task_id=task_id,
            session_id=session_id,
            user_id=user_id,
            coro_task=coro_task,
        )
        self._live[task_id] = handle
        handle.watcher_task = asyncio.create_task(self._watch(handle))
        self._emit(session_id, {"type": "task_started", "task": task_payload})
        return task_id

    async def _watch(self, handle: BackgroundTaskHandle) -> None:
        status = "completed"
        result_json: str | None = None
        error: str | None = None
        task_payload: dict | None = None
        try:
            try:
                value = await handle.coro_task
                result_json = json.dumps(value, ensure_ascii=False)
            except asyncio.CancelledError:
                if handle.cancel_requested:
                    status = "cancelled"
                    error = "cancelled by user"
                else:
                    status = "interrupted"
                    error = "server shutdown"
            except Exception as e:
                status = "failed"
                error = str(e)

            async with self._db_lock:
                async with self._factory() as s:
                    row = await task_store.finish_task(
                        s, handle.task_id, status=status, result=result_json, error=error
                    )
                    if row is not None:
                        task_payload = serialize_task(row)
        finally:
            self._live.pop(handle.task_id, None)

        if task_payload is None:
            return
        if status == "cancelled":
            self._emit(handle.session_id, {"type": "task_cancelled", "task": task_payload})
            return
        if status == "interrupted":
            return
        self._emit(handle.session_id, {"type": "task_finished", "task": task_payload})
        if not handle.suppress_wakeup:
            await self._try_wakeup(handle.session_id)

    async def _try_wakeup(self, session_id: str) -> str | None:
        if self._shutting_down or self._wakeup_fn is None:
            return None
        try:
            run_id = await self._wakeup_fn(session_id)
        except Exception:
            logger.exception("wakeup run failed to start for session %s", session_id)
            return None
        if run_id:
            self._emit(session_id, {"type": "wakeup_run_started", "session_id": session_id, "run_id": run_id})
        return run_id

    async def on_session_idle(self, session_id: str) -> None:
        """当前 run 终局并释放会话后回调:如有积压的 completed/failed 未投递任务,合并唤醒一次。"""
        await self._try_wakeup(session_id)

    async def cancel_task(self, user_id: str, task_id: str) -> BackgroundTask:
        """幂等终止后台任务:非本人 404;running 取消协程并等终局落库,已终局直接返回现状。"""
        async with self._factory() as s:
            row = await task_store.get_owned_task(s, user_id, task_id)
        if row is None:
            raise TaskNotFound("background task not found")
        if row.status != "running":
            return row
        handle = self._live.get(task_id)
        if handle is not None:
            handle.cancel_requested = True
            handle.coro_task.cancel()
            if handle.watcher_task is not None:
                try:
                    await handle.watcher_task
                except BaseException:
                    pass
        else:
            # 进程内无句柄但 DB 仍为 running(兜底):直接翻 cancelled
            task_payload: dict | None = None
            session_id_out = row.session_id
            async with self._factory() as s:
                finished = await task_store.finish_task(
                    s, task_id, status="cancelled", error="cancelled by user"
                )
                if finished is not None:
                    task_payload = serialize_task(finished)
            if task_payload is not None:
                self._emit(session_id_out, {"type": "task_cancelled", "task": task_payload})
        async with self._factory() as s:
            updated = await task_store.get_task(s, task_id)
        return updated or row

    async def cancel_session_tasks(self, session_id: str) -> None:
        """删 session 前先停并等待该 session 全部 running 后台任务(不触发唤醒)。"""
        handles = [h for h in list(self._live.values()) if h.session_id == session_id]
        for h in handles:
            h.suppress_wakeup = True
            h.cancel_requested = True
            h.coro_task.cancel()
        watchers = [h.watcher_task for h in handles if h.watcher_task is not None]
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)

    async def shutdown(self, timeout: float = 10.0) -> None:
        """应用关停:取消全部活跃后台任务并等待子进程清理完成(标 interrupted,不唤醒),DB 兜底清本实例残留。"""
        self._shutting_down = True
        handles = list(self._live.values())
        for h in handles:
            h.suppress_wakeup = True
            if not h.coro_task.done():
                h.cancel_requested = False
                h.coro_task.cancel()
        watchers = [h.watcher_task for h in handles if h.watcher_task is not None]
        if watchers:
            try:
                await asyncio.wait_for(asyncio.gather(*watchers, return_exceptions=True), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("timed out waiting for %d background tasks to stop on shutdown", len(watchers))
        if self._instance_id:
            try:
                async with self._factory() as s:
                    await task_store.interrupt_instance_tasks(s, self._instance_id, error="server shutdown")
            except Exception:
                logger.exception("failed to sweep own running tasks on shutdown for %s", self._instance_id)

    async def wait_all_idle(self, timeout: float = 5.0) -> None:
        """测试辅助:等待当前所有活跃后台任务 watcher 落库完成。"""
        watchers = [h.watcher_task for h in list(self._live.values()) if h.watcher_task is not None]
        if watchers:
            await asyncio.wait_for(asyncio.gather(*watchers, return_exceptions=True), timeout=timeout)

    def _emit(self, session_id: str, event: dict) -> None:
        for q in list(self._subscribers.get(session_id) or ()):
            q.put_nowait(event)

    async def subscribe_session(self, session_id: str) -> AsyncIterator[dict]:
        q: asyncio.Queue = asyncio.Queue()
        self._subscribers.setdefault(session_id, set()).add(q)
        try:
            while True:
                yield await q.get()
        finally:
            subs = self._subscribers.get(session_id)
            if subs is not None:
                subs.discard(q)
                if not subs:
                    self._subscribers.pop(session_id, None)
