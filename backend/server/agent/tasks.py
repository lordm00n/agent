"""BackgroundTaskManager:通用后台工具任务运行态注册表、终止、会话级 SSE 与唤醒调度。"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from itertools import batched

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from server.agent.context import _task_label
from server.agent.subagent import (
    SUBAGENT_MAX_CONCURRENT,
    SUBAGENT_MAX_PER_RUN,
    run_subagent,
)
from server.db import tasks as task_store
from server.db.models import BackgroundTask, Run
from server.liveness import alive_key

logger = logging.getLogger(__name__)
_CANCEL_TIMEOUT = 5.0
_REDIS_TIMEOUT = 2.0


class TaskNotFound(Exception):
    """后台任务不存在或不属于当前用户 —— 路由统一转 404。"""


class TaskUnavailable(Exception):
    """无法确认后台任务状态,调用方不得继续删除会话。"""


@asynccontextmanager
async def _cancel_deadline():
    try:
        async with asyncio.timeout(_CANCEL_TIMEOUT):
            yield
    except (OSError, RedisError, SQLAlchemyError) as exc:
        logger.warning("could not confirm background task cancellation", exc_info=True)
        raise TaskUnavailable("暂时无法确认后台任务已停止，请稍后重试") from exc


@dataclass
class BackgroundTaskHandle:
    task_id: str
    session_id: str
    user_id: str
    coro_task: asyncio.Task
    origin_run_id: str = ""
    tool_name: str = ""
    watcher_task: asyncio.Task | None = None
    cancel_requested: bool = False
    cancel_reason: str = "cancelled by user"
    suppress_wakeup: bool = False

    def stop(self, *, deleting: bool, reason: str | None = None) -> None:
        # 手动取消晚于自然完成时保留唤醒;删会话或级联停父 Run 则不能唤醒。
        self.suppress_wakeup |= deleting
        if not self.cancel_requested:
            if reason:
                self.cancel_reason = reason
            self.cancel_requested = self.coro_task.cancel()


def serialize_task(row: BackgroundTask) -> dict:
    return {
        "id": row.id,
        "session_id": row.session_id,
        "origin_run_id": row.origin_run_id,
        "tool_call_id": row.tool_call_id,
        "tool_name": row.tool_name,
        "args": row.args,
        "meta": row.meta,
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

    def __init__(
        self, session_factory, wakeup_fn: Callable[[str], Awaitable[str | None]] | None = None,
        *, instance_id: str = "", redis_client=None,
    ):
        self._factory = session_factory
        self._wakeup_fn = wakeup_fn
        self._instance_id = instance_id
        self._redis = redis_client
        self._cancel_listener: asyncio.Task | None = None
        self._shutting_down = False
        self._live: dict[str, BackgroundTaskHandle] = {}
        self._subscribers: dict[str, set[asyncio.Queue]] = {}
        self._subagent_model: str = ""
        self._subagent_compaction_profile = None
        self._register_subagent_state = None
        self._unregister_subagent_state = None
        # ponytail: 进程内单锁串行化任务落库写操作,避免并发 adopt/finish 撞 SQLite StaticPool 事务交错
        self._db_lock = asyncio.Lock()

    def bind_wakeup(self, wakeup_fn: Callable[[str], Awaitable[str | None]]) -> None:
        self._wakeup_fn = wakeup_fn

    def bind_subagent_runtime(
        self,
        *,
        model: str = "",
        compaction_profile=None,
        register_state=None,
        unregister_state=None,
    ) -> None:
        """注入 RunManager 的模型、压缩档案与本地子 Run 订阅注册表。"""
        self._subagent_model = model
        self._subagent_compaction_profile = compaction_profile
        self._register_subagent_state = register_state
        self._unregister_subagent_state = unregister_state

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
        meta: dict | None = None,
    ) -> str:
        """接管超时未完的工具协程:登记句柄 → 落库 running → 挂 watcher 顺序推送事件。"""
        task_id = BackgroundTask.new_id()
        handle = BackgroundTaskHandle(
            task_id=task_id,
            session_id=session_id,
            user_id=user_id,
            coro_task=coro_task,
            origin_run_id=origin_run_id,
            tool_name=tool_name,
        )
        # 先登记再提交,不能让远端在 commit 与 refresh 之间误以为本机没有活任务。
        self._live[task_id] = handle
        if self._redis is not None and self._instance_id and self._cancel_listener is None:
            self._cancel_listener = asyncio.create_task(self._listen_for_cancels())
        try:
            async with self._db_lock, self._factory() as s:
                row = await task_store.create_task(
                    s, task_id=task_id, session_id=session_id, user_id=user_id, agent_id=agent_id,
                    origin_run_id=origin_run_id, tool_call_id=tool_call_id, tool_name=tool_name,
                    args=args, meta=meta, owner_instance_id=self._instance_id,
                )
                task_payload = serialize_task(row)
        except (asyncio.CancelledError, Exception):
            # commit 可能已成功。停止工具,由独立 watcher 重试补偿,不让调用方等待 DB 恢复。
            handle.stop(deleting=True)
            handle.watcher_task = asyncio.create_task(self._watch(handle, None))
            await asyncio.gather(coro_task, return_exceptions=True)
            raise
        handle.watcher_task = asyncio.create_task(self._watch(handle, task_payload))
        return task_id

    async def launch_subagent(
        self,
        *,
        session_id: str,
        user_id: str,
        agent_id: str,
        origin_run_id: str,
        tool_call_id: str,
        name: str | None,
        task_prompt: str,
        mode: str,
        workspace,
        sandbox_handle,
        llm,
        agents_md_text: str,
        catalog,
        settings,
        subagent_id: str | None = None,
        tools: list[str] | None = None,
        skills: list[str] | None = None,
    ) -> tuple[str, dict]:
        """专用立即后台登记:父→子会话行锁校验额度与状态 → 同事务建子会话/子 Run/首条消息与任务 → 开闸异步执行。"""
        task_id = BackgroundTask.new_id()
        sub_run_id = Run.new_id()
        initial_meta = {"last_action": "已派发", "last_action_seq": 0}
        gate = asyncio.Event()
        reg_holder: list[task_store.SubagentRegistration] = []

        async def _run_gated() -> dict:
            await gate.wait()
            reg = reg_holder[0]
            return await run_subagent(
                task_id=task_id,
                subagent_id=reg.subagent_id,
                sub_run_id=reg.sub_run_id,
                name=reg.name,
                turn=reg.turn,
                session_id=session_id,
                user_id=user_id,
                agent_id=agent_id,
                origin_run_id=origin_run_id,
                mode=mode,
                workspace=workspace,
                sandbox_handle=sandbox_handle,
                llm=llm,
                agents_md_text=agents_md_text,
                catalog=catalog,
                settings=settings,
                session_factory=self._factory,
                redis_client=self._redis,
                owner_instance_id=self._instance_id,
                model=self._subagent_model or getattr(settings, "model", ""),
                compaction_profile=self._subagent_compaction_profile,
                allowed_tools=reg.tools,
                allowed_skills=reg.skills,
                register_state=self._register_subagent_state,
                unregister_state=self._unregister_subagent_state,
                is_cancelled=lambda: handle.cancel_requested,
                on_meta_updated=self.notify_task_updates,
            )

        coro_task = asyncio.create_task(_run_gated())
        handle = BackgroundTaskHandle(
            task_id=task_id,
            session_id=session_id,
            user_id=user_id,
            coro_task=coro_task,
            origin_run_id=origin_run_id,
            tool_name="sub_agent",
        )
        self._live[task_id] = handle
        if self._redis is not None and self._instance_id and self._cancel_listener is None:
            self._cancel_listener = asyncio.create_task(self._listen_for_cancels())
        try:
            async with self._db_lock, self._factory() as s:
                reg = await task_store.create_subagent_task_locked(
                    s,
                    task_id=task_id,
                    session_id=session_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    origin_run_id=origin_run_id,
                    tool_call_id=tool_call_id,
                    args={"name": name or "", "task": task_prompt},
                    meta=initial_meta,
                    owner_instance_id=self._instance_id,
                    subagent_id=subagent_id,
                    sub_run_id=sub_run_id,
                    tools=tools,
                    skills=skills,
                    max_concurrent=SUBAGENT_MAX_CONCURRENT,
                    max_per_run=SUBAGENT_MAX_PER_RUN,
                )
                reg_holder.append(reg)
                task_payload = serialize_task(reg.task)
                final_meta = dict(reg.task.meta or {})
        except BaseException:
            self._live.pop(task_id, None)
            coro_task.cancel()
            await asyncio.gather(coro_task, return_exceptions=True)
            raise
        handle.watcher_task = asyncio.create_task(self._watch(handle, task_payload))
        gate.set()
        return task_id, final_meta

    async def notify_task_updates(self, rows: list[BackgroundTask]) -> None:
        """复用刚提交的子动作/投递快照。按原顺序发布,一批只等一次 Redis 往返。"""
        for group in batched(rows, 32):
            if self._redis is None or len(group) == 1:
                for row in group:
                    await self._emit(row.session_id, {"type": "task_updated", "task": serialize_task(row)})
                continue
            try:
                async with asyncio.timeout(_REDIS_TIMEOUT), self._redis.pipeline(transaction=False) as pipe:
                    for row in group:
                        event = {"type": "task_updated", "task": serialize_task(row)}
                        pipe.publish(f"session:events:{row.session_id}", json.dumps(event, ensure_ascii=False))
                    await pipe.execute()
            except (RedisError, OSError):
                logger.warning("failed to publish task updates for %s", group[0].session_id, exc_info=True)

    async def update_meta(self, task_id: str, meta: dict) -> dict | None:
        """持久化后台任务运行期结构化元数据(如 A2A 首帧 contextId),并推 task_updated 会话事件。"""
        async with self._db_lock, self._factory() as s:
            row = await task_store.update_task_meta(s, task_id, meta)
        if row is None:
            return None
        payload = serialize_task(row)
        await self._emit(row.session_id, {"type": "task_updated", "task": payload})
        return payload

    async def _watch(self, handle: BackgroundTaskHandle, started: dict | None) -> None:
        status = "completed"
        result_json: str | None = None
        error: str | None = None
        task_payload: dict | None = None
        try:
            # 由同一个 watcher 顺序发布,即使工具在接管时已结束也不会先收到终局。
            if started is not None:
                await self._emit(handle.session_id, {"type": "task_started", "task": started})
            try:
                value = await handle.coro_task
                result_json = json.dumps(value, ensure_ascii=False)
            except asyncio.CancelledError:
                status = "interrupted"
                error = "server shutdown"
            except Exception as e:
                status = "failed"
                error = str(e)
            # 工具可能捕获取消后返回清理结果。已接受取消就不能再产生可唤醒的 completed/failed。
            if handle.cancel_requested:
                status, result_json, error = "cancelled", None, handle.cancel_reason
            task_payload = await self._finish(handle.task_id, status, result_json, error)
        finally:
            self._live.pop(handle.task_id, None)

        if task_payload is None:
            return
        if status == "cancelled":
            await self._emit(handle.session_id, {"type": "task_cancelled", "task": task_payload})
            return
        if status == "interrupted":
            return
        finished = {"type": "task_finished", "task": task_payload}
        if handle.suppress_wakeup:
            await self._emit(handle.session_id, finished)
        else:
            await self._try_wakeup(handle.session_id, finished=finished)

    async def _finish(self, task_id: str, status: str, result: str | None, error: str | None) -> dict | None:
        """工具只执行一次。写库断线时保留结果并退避重试,不占用其他任务的写锁。"""
        delay = 0
        while True:
            try:
                async with self._db_lock, self._factory() as s:
                    row = await task_store.finish_task(s, task_id, status=status, result=result, error=error)
                    if row is None and delay:
                        # 上一次可能已 commit,只是读取结果失败。Reaper 抢先写入的终局不广播。
                        row = await task_store.get_task(s, task_id)
                    return serialize_task(row) if row is not None and row.status == status else None
            except (OSError, SQLAlchemyError):
                logger.warning("failed to persist background task %s; retrying", task_id, exc_info=True)
                if self._shutting_down:
                    return None
                delay = min(2 * delay, 2) if delay else 0.1
                await asyncio.sleep(delay)

    async def _try_wakeup(self, session_id: str, *, finished: dict | None = None) -> str | None:
        # 完成已落库,通知和准备可以重叠;wakeup_run_started 仍在 task_finished 之后。
        async with asyncio.TaskGroup() as tg:
            if finished is not None:
                tg.create_task(self._emit(session_id, finished))
            if self._shutting_down or self._wakeup_fn is None:
                return None
            try:
                if finished is None:
                    # 普通 Run 结束绝大多数没有积压,无需争抢下一轮的会话租约。
                    async with self._factory() as s:
                        if not await task_store.has_wakeup(s, session_id):
                            return None
                run_id = await self._wakeup_fn(session_id)
            except Exception:
                logger.exception("wakeup run failed to start for session %s", session_id)
                return None
        if run_id:
            await self._emit(session_id, {"type": "wakeup_run_started", "session_id": session_id, "run_id": run_id})
        return run_id

    async def on_session_idle(self, session_id: str) -> None:
        """当前 run 终局并释放会话后回调:如有积压的 completed/failed 未投递任务,合并唤醒一次。"""
        await self._try_wakeup(session_id)

    async def cancel_task(self, user_id: str, task_id: str) -> BackgroundTask:
        """只信任新事务读出的终局,不把发出取消指令当作已停止。"""
        async with _cancel_deadline():
            while True:
                async with self._factory() as s:
                    row = await task_store.get_owned_task(s, user_id, task_id)
                if row is None:
                    raise TaskNotFound("background task not found")
                if row.status not in ("running", "interrupted"):
                    return row
                if not await self._stop_pending([row], deleting=False):
                    return row
                await asyncio.sleep(0.1)

    async def cancel_run_tasks(self, session_id: str, origin_run_id: str) -> dict:
        """显式停止父 Run 时级联取消本轮派生的全部存活后台任务(含 sub_agent/bash/codemode/a2a),返回明细摘要。"""
        reason = "cancelled with parent run"
        async with self._factory() as s:
            initial_rows = await task_store.list_run_tasks(s, session_id, origin_run_id)
        if not initial_rows and not any(
            h.session_id == session_id and h.origin_run_id == origin_run_id for h in self._live.values()
        ):
            return {"cancelled": [], "unstopped": [], "already_terminal": []}

        pre_terminal_ids = {r.id for r in initial_rows if r.status in ("completed", "failed")}
        target_ids = {r.id for r in initial_rows if r.status in ("running", "interrupted")}
        unstopped_reason: str | None = None

        try:
            async with asyncio.timeout(_CANCEL_TIMEOUT):
                while True:
                    for handle in list(self._live.values()):
                        if handle.session_id == session_id and handle.origin_run_id == origin_run_id:
                            target_ids.add(handle.task_id)
                            handle.stop(deleting=True, reason=reason)
                    async with self._factory() as s:
                        rows = await task_store.list_run_tasks_to_stop(s, session_id, origin_run_id)
                    for r in rows:
                        target_ids.add(r.id)
                    pending = await self._stop_pending(rows, deleting=True, reason=reason)
                    has_local = any(
                        h.session_id == session_id and h.origin_run_id == origin_run_id for h in self._live.values()
                    )
                    if not pending and not has_local:
                        break
                    await asyncio.sleep(0.1)
        except TimeoutError:
            unstopped_reason = "取消确认超时，请稍后在后台任务栏查看或重试终止"
        except (TaskUnavailable, OSError, RedisError, SQLAlchemyError) as exc:
            unstopped_reason = str(exc) or "暂时无法确认后台任务已停止，请稍后重试"

        async with self._factory() as s:
            final_rows = await task_store.list_run_tasks(s, session_id, origin_run_id)

        def _entry(row: BackgroundTask, *, extra_reason: str | None = None) -> dict:
            item = {
                "id": row.id,
                "tool_name": row.tool_name,
                "label": _task_label(row) or row.tool_name,
                "status": row.status,
            }
            if extra_reason:
                item["reason"] = extra_reason
            return item

        cancelled: list[dict] = []
        unstopped: list[dict] = []
        already_terminal: list[dict] = []
        for row in final_rows:
            if row.id in pre_terminal_ids:
                already_terminal.append(_entry(row))
            elif row.id in target_ids:
                if row.status == "cancelled":
                    cancelled.append(_entry(row))
                elif row.status in ("completed", "failed"):
                    already_terminal.append(_entry(row))
                else:
                    unstopped.append(_entry(row, extra_reason=unstopped_reason or "尚未确认停止"))
        return {"cancelled": cancelled, "unstopped": unstopped, "already_terminal": already_terminal}

    async def cancel_session_tasks(self, session_id: str) -> None:
        """RunManager 持会话锁并已停 run;每轮重查以覆盖正在接管的任务。"""
        async with _cancel_deadline():
            while True:
                for handle in self._live.values():
                    if handle.session_id == session_id:
                        handle.stop(deleting=True)
                async with self._factory() as s:
                    rows = await task_store.list_session_tasks_to_stop(s, session_id)
                pending = await self._stop_pending(rows, deleting=True)
                # 工具已退出也可能还在提交接管事务。不能先删会话、再落下一条孤立的 running。
                if not pending and not any(h.session_id == session_id for h in self._live.values()):
                    return
                await asyncio.sleep(0.1)

    def _stop_local(
        self, task_id: str, user_id: str, session_id: str, *, deleting: bool, reason: str | None = None
    ) -> bool:
        handle = self._live.get(task_id)
        if handle is None:
            return True
        if (handle.user_id, handle.session_id) != (user_id, session_id):
            return False
        handle.stop(deleting=deleting, reason=reason)
        return handle.coro_task.done()

    async def _stop_pending(
        self, rows: list[BackgroundTask], *, deleting: bool, reason: str | None = None
    ) -> bool:
        """running 等 DB 终局;已被回收但属主恢复在线的任务还要等本人确认工具退出。"""
        pending = False
        by_owner: dict[str, list] = {}
        for row in rows:
            pending |= row.status == "running"
            owner = row.owner_instance_id
            if owner == self._instance_id:
                pending |= not self._stop_local(row.id, row.user_id, row.session_id, deleting=deleting, reason=reason)
            elif owner:
                by_owner.setdefault(owner, []).append([row.id, row.user_id, row.session_id, row.status == "interrupted"])

        # Pub/Sub 可能丢包或先于属主建立订阅。重发是幂等的,超时交给调用方重试。
        for owner, targets in by_owner.items():
            if self._redis is None:
                raise TaskUnavailable("暂时无法联系后台任务所在的服务，请稍后重试")
            payload: dict = {"deleting": deleting, "tasks": targets}
            if reason:
                payload["reason"] = reason
            command = json.dumps(payload)
            receivers = await self._redis.publish(f"task:cancel:{owner}", command)
            checks = [f"task:stopped:{owner}:{tid}" for tid, _, _, confirm in targets if confirm]
            if checks:
                alive, *acks = await self._redis.mget([alive_key(owner), *checks])
                if receivers or alive is not None:
                    pending |= None in acks
        return pending

    async def _listen_for_cancels(self) -> None:
        while not self._shutting_down:
            try:
                async with self._subscription(f"task:cancel:{self._instance_id}") as messages:
                    async for command in messages:
                        reason = command.get("reason")
                        for tid, uid, sid, confirm in command["tasks"]:
                            stopped = self._stop_local(
                                tid, uid, sid, deleting=command["deleting"], reason=reason
                            )
                            if confirm and stopped:
                                async with asyncio.timeout(_REDIS_TIMEOUT):
                                    await self._redis.set(f"task:stopped:{self._instance_id}:{tid}", "1", ex=15)
            except Exception:
                logger.warning("background task cancel subscription lost; retrying", exc_info=True)
                await asyncio.sleep(0.5)

    async def shutdown(self, timeout: float = 10.0) -> None:
        """应用关停:取消全部活跃后台任务并等待子进程清理完成(标 interrupted,不唤醒),DB 兜底清本实例残留。"""
        self._shutting_down = True
        if self._cancel_listener is not None:
            self._cancel_listener.cancel()
            await asyncio.gather(self._cancel_listener, return_exceptions=True)
            self._cancel_listener = None
        handles = list(self._live.values())
        for h in handles:
            h.suppress_wakeup = True
            if not h.coro_task.done() and not h.cancel_requested:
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

    async def _emit(self, session_id: str, event: dict) -> None:
        if self._redis is not None:
            try:
                async with asyncio.timeout(_REDIS_TIMEOUT):
                    await self._redis.publish(f"session:events:{session_id}", json.dumps(event, ensure_ascii=False))
            except Exception:
                # 事件是实时通知,详情可从 DB 重载;发布故障不能阻止落库、清理或唤醒。
                logger.warning("failed to publish %s for session %s", event["type"], session_id, exc_info=True)
            return
        for q in list(self._subscribers.get(session_id) or ()):
            q.put_nowait(event)

    @asynccontextmanager
    async def _subscription(self, channel: str):
        async with aclosing(self._redis.pubsub()) as pubsub:
            try:
                async with asyncio.timeout(_REDIS_TIMEOUT):
                    await pubsub.subscribe(channel)
                    # subscribe 只发送命令;确认服务端已完成订阅后才能返回 SSE 响应头。
                    ack = await pubsub.get_message(timeout=None)
                    if not ack or ack["type"] != "subscribe":
                        raise ConnectionError("missing subscription acknowledgement")
            except (OSError, RedisError) as exc:
                logger.warning("failed to subscribe to %s", channel, exc_info=True)
                raise TaskUnavailable("暂时无法接收后台任务通知，请稍后重试") from exc
            yield self._messages(pubsub)

    async def _messages(self, pubsub) -> AsyncIterator:
        try:
            while True:
                msg = await pubsub.get_message(timeout=15)
                if msg is None:
                    async with asyncio.timeout(_REDIS_TIMEOUT):
                        await pubsub.ping()
                        msg = await pubsub.get_message(timeout=None)
                if msg and msg["type"] == "message":
                    yield json.loads(msg["data"])
        except (OSError, RedisError, ValueError) as exc:
            logger.warning("background task subscription lost", exc_info=True)
            raise TaskUnavailable("后台任务通知连接已断开，请重试") from exc

    @asynccontextmanager
    async def session_events(self, session_id: str):
        if self._redis is None:
            async with aclosing(self._local_events(session_id)) as events:
                yield events
            return
        async with self._subscription(f"session:events:{session_id}") as events:
            yield events

    async def subscribe_session(self, session_id: str) -> AsyncIterator[dict]:
        async with self.session_events(session_id) as events:
            async for event in events:
                yield event

    async def _local_events(self, session_id: str) -> AsyncIterator[dict]:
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
