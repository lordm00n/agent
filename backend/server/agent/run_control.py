"""Run 停止协议:属主监听、取消确认和实例停机。取消路径不取会话锁,避免与删除互等。"""

import asyncio
import json
import logging

from redis.exceptions import RedisError

from server.agent.events import CancelledEvent, ErrorEvent
from server.agent.run_state import RunNotFound, RunSetupFailed, RunState
from server.db import sessions as store

logger = logging.getLogger(__name__)

_CANCEL_UNCONFIRMED = "尚未确认生成已停止，请刷新会话后重试。"


class RunControl:
    def __init__(self, session_factory, redis_client, instance_id: str, runs: dict[str, RunState], finish):
        self._factory = session_factory
        self._redis = redis_client
        self._instance_id = instance_id
        self._runs = runs
        self._finish = finish
        self._cancel_listener: asyncio.Task | None = None
        self.shutting_down = False

    async def start(self) -> None:
        if self._redis is not None and self._cancel_listener is None:
            self._cancel_listener = asyncio.create_task(self._listen_for_cancels())

    async def _listen_for_cancels(self) -> None:
        while not self.shutting_down:
            try:
                async with self._redis.pubsub() as sub:
                    await sub.subscribe(f"run:cancel:{self._instance_id}")
                    async for msg in sub.listen():
                        if msg["type"] != "message":
                            continue
                        command = json.loads(msg["data"])
                        state = self._runs.get(command["run_id"])
                        if state and state.user_id == command["user_id"]:
                            self.request_cancel(state, command["suppress_idle_wakeup"])
            except Exception:
                logger.warning("run cancel listener disconnected; retrying", exc_info=True)
                await asyncio.sleep(1)

    def request_cancel(self, state: RunState, suppress_idle_wakeup: bool) -> asyncio.Task:
        state.suppress_idle_wakeup |= suppress_idle_wakeup
        if state.cancel_task is None:
            if state.task is not None and state.finish_task is None and not state.writing:
                state.task.cancel()
            # 不阻塞其他 run 的指令;请求端断连也必须完成收尾。
            state.cancel_task = asyncio.create_task(self._wait_for_cancel(state))
        return state.cancel_task

    async def _wait_for_cancel(self, state: RunState) -> None:
        try:
            if state.task is not None:
                await asyncio.gather(state.task, return_exceptions=True)
            if state.finish_task is not None:
                await asyncio.shield(state.finish_task)
            elif not state.finished:
                # _execute 在进入 try 之前被取消时,由持有句柄的属主补做终局。
                await self._finish(state, "cancelled", CancelledEvent())
        except Exception:
            logger.exception("failed to finalize cancelled run %s", state.run_id)

    async def cancel_and_wait(self, user_id: str, run_id: str, *, suppress_idle_wakeup: bool, timeout: float) -> str:
        """本地只取消一次,远端按属主重发,直至 DB 确认终局。"""
        try:
            async with asyncio.timeout(timeout):
                while True:
                    state = self._runs.get(run_id)
                    if state is not None:
                        if state.user_id != user_id:
                            raise RunNotFound("run not found")
                        await asyncio.shield(self.request_cancel(state, suppress_idle_wakeup))
                        if state.final_status:
                            return state.final_status
                    async with self._factory() as s:
                        owned = await store.get_owned_run(s, user_id, run_id)
                    if owned is None:
                        raise RunNotFound("run not found")
                    run, _ = owned
                    if run.status != "running":
                        return run.status
                    if self._redis is None or not run.owner_instance_id:
                        raise RunSetupFailed(_CANCEL_UNCONFIRMED)
                    # Pub/Sub 不是回执。覆盖监听重连、DB commit 到本地注册的短窗口。
                    await self._redis.publish(f"run:cancel:{run.owner_instance_id}", json.dumps({
                        "run_id": run.id, "user_id": user_id, "suppress_idle_wakeup": suppress_idle_wakeup,
                    }))
                    await asyncio.sleep(0.1)
        except (RedisError, OSError) as exc:
            logger.warning("run cancellation unconfirmed for %s", run_id, exc_info=True)
            raise RunSetupFailed(_CANCEL_UNCONFIRMED) from exc

    async def shutdown(self, starting: set[asyncio.Future], timeout: float) -> None:
        """拒接新 run → 等在途注册 → 取消本机活跃 run 并等收尾 → DB 兜底清本实例残留。"""
        self.shutting_down = True
        if starting:
            _, pending = await asyncio.wait(starting.copy(), timeout=timeout)
            if pending:
                logger.warning("timed out waiting for %d in-flight run starts", len(pending))
        if self._cancel_listener is not None:
            self._cancel_listener.cancel()
            await asyncio.gather(self._cancel_listener, return_exceptions=True)
            self._cancel_listener = None
        states = list(self._runs.values())
        for state in states:
            state.suppress_idle_wakeup = True
            state.shutdown_requested = True
            if state.task is not None and not state.task.done() and not state.writing:
                state.task.cancel()
        tasks = [s.task for s in states if s.task is not None]
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("timed out waiting for %d active runs to stop on shutdown", len(tasks))
        finish_tasks = [s.finish_task for s in states if s.finish_task is not None and not s.finish_task.done()]
        if finish_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*finish_tasks, return_exceptions=True), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("timed out waiting for %d run finish tasks on shutdown", len(finish_tasks))
        unfinished = [s for s in states if not s.finished]
        if unfinished:
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        *(
                            self._finish(
                                s, "interrupted", ErrorEvent(message="server shutdown"), error="server shutdown"
                            )
                            for s in unfinished
                        ),
                        return_exceptions=True,
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                logger.warning("timed out finalizing %d unfinished runs on shutdown", len(unfinished))
        if self._instance_id:
            try:
                async with self._factory() as s:
                    await store.interrupt_instance_runs(s, self._instance_id, error="server shutdown")
            except Exception:
                logger.exception("failed to sweep own running runs on shutdown for %s", self._instance_id)
