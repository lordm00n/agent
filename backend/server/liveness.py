"""多实例存活性与僵尸任务回收:实例心跳 + Redis NX 锁 + Reaper 巡检。

每个实例启动时登记唯一 instance_id 并周期性刷新 Redis 心跳 key(TTL);
Reaper 通过 Redis SET NX EX 锁保证全集群同一轮只有 1 个实例扫库,
仅回收失联实例(心跳已过期)或历史无属主(owner_instance_id='')的 running 记录,
Redis 不可用时 fail-safe 跳过本轮,绝不误杀存活实例的任务。
"""

import asyncio
import logging
import os
import socket
import uuid

from server.db import sessions as session_store
from server.db import tasks as task_store

logger = logging.getLogger(__name__)

ALIVE_KEY_PREFIX = "instance:alive:"
REAPER_LOCK_KEY = "reaper:lock"
DEFAULT_HEARTBEAT_INTERVAL = 10.0
DEFAULT_HEARTBEAT_TTL = 30
DEFAULT_REAPER_INTERVAL = 30.0
DEFAULT_REAPER_LOCK_TTL = 25


def alive_key(instance_id: str) -> str:
    return f"{ALIVE_KEY_PREFIX}{instance_id}"


def generate_instance_id(prefix: str | None = None) -> str:
    """生成进程级唯一实例 ID(≤64 字符):带随机后缀,防同 Pod/同机重启复用旧心跳。"""
    base = (prefix or os.environ.get("INSTANCE_ID") or socket.gethostname() or "node").strip()
    return f"{base[:55]}-{uuid.uuid4().hex[:8]}"


class InstanceLiveness:
    """进程内单例(挂 app.state):维护本实例 Redis 心跳与集群 Reaper 后台巡检。"""

    def __init__(
        self,
        *,
        session_factory,
        redis_client,
        instance_id: str | None = None,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        heartbeat_ttl: int = DEFAULT_HEARTBEAT_TTL,
        reaper_interval: float = DEFAULT_REAPER_INTERVAL,
        reaper_lock_ttl: int = DEFAULT_REAPER_LOCK_TTL,
        wakeup_fn=None,
    ):
        self._factory = session_factory
        self._redis = redis_client
        self.instance_id = instance_id or generate_instance_id()
        self._heartbeat_interval = heartbeat_interval
        self._heartbeat_ttl = heartbeat_ttl
        self._reaper_interval = reaper_interval
        self._reaper_lock_ttl = reaper_lock_ttl
        self._wakeup_fn = wakeup_fn
        self._heartbeat_task: asyncio.Task | None = None
        self._reaper_task: asyncio.Task | None = None
        self._stopping = False

    def bind_wakeup(self, wakeup_fn) -> None:
        self._wakeup_fn = wakeup_fn

    async def beat_once(self) -> bool:
        try:
            await self._redis.set(alive_key(self.instance_id), "1", ex=self._heartbeat_ttl)
            return True
        except Exception:
            logger.warning("instance heartbeat failed for %s", self.instance_id, exc_info=True)
            return False

    async def reap_once(self) -> tuple[int, int]:
        """单轮巡检:抢 Redis NX 锁 → 查 running 属主 → 批量校验心跳 → 仅回收失联实例记录。"""
        try:
            acquired = await self._redis.set(
                REAPER_LOCK_KEY, self.instance_id, nx=True, ex=self._reaper_lock_ttl
            )
        except Exception:
            logger.warning("reaper failed to acquire redis lock; skipping cycle", exc_info=True)
            return 0, 0
        if not acquired:
            return 0, 0

        try:
            async with self._factory() as s:
                running_runs = await session_store.list_running_run_owners(s)
                running_tasks = await task_store.list_running_task_owners(s)
        except Exception:
            logger.exception("reaper failed to query running rows; skipping cycle")
            return 0, 0

        if not running_runs and not running_tasks:
            await self._compensate_pending_wakeups()
            return 0, 0

        owners = sorted({owner for _, owner in (*running_runs, *running_tasks) if owner})
        alive: set[str] = set()
        if owners:
            try:
                values = await self._redis.mget([alive_key(o) for o in owners])
            except Exception:
                # fail-safe: 无法确认其他实例存活状态时绝不误杀
                logger.warning("reaper failed to check instance heartbeats in redis; skipping cycle", exc_info=True)
                return 0, 0
            alive = {o for o, v in zip(owners, values) if v is not None}
        if not self._stopping:
            alive.add(self.instance_id)

        stale_run_ids = [rid for rid, owner in running_runs if not owner or owner not in alive]
        stale_task_ids = [tid for tid, owner in running_tasks if not owner or owner not in alive]
        reaped_runs = 0
        reaped_tasks = 0
        if stale_run_ids or stale_task_ids:
            try:
                async with self._factory() as s:
                    if stale_run_ids:
                        reaped_runs = await session_store.interrupt_runs_by_ids(s, stale_run_ids, error="instance lost")
                    if stale_task_ids:
                        reaped_tasks = await task_store.interrupt_tasks_by_ids(s, stale_task_ids, error="instance lost")
            except Exception:
                logger.exception("reaper failed to interrupt stale rows")
                return reaped_runs, reaped_tasks

            if reaped_runs or reaped_tasks:
                logger.warning(
                    "reaper (%s) interrupted stale rows from lost instances: runs=%d tasks=%d",
                    self.instance_id, reaped_runs, reaped_tasks,
                )
        await self._compensate_pending_wakeups()
        return reaped_runs, reaped_tasks

    async def _compensate_pending_wakeups(self) -> None:
        """漏唤醒补偿:释放查询连接后,对存在未投递 completed/failed 子任务的空闲会话补发唤醒。"""
        if self._stopping or self._wakeup_fn is None:
            return
        try:
            async with self._factory() as s:
                session_ids = await task_store.list_sessions_with_pending_subagent_wakeups(s, limit=50)
        except Exception:
            logger.warning("reaper failed to query pending subagent wakeups", exc_info=True)
            return
        for sid in session_ids:
            if self._stopping:
                return
            try:
                await self._wakeup_fn(sid)
            except Exception:
                logger.warning("reaper failed to compensate wakeup for session %s", sid, exc_info=True)

    async def _heartbeat_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._heartbeat_interval)
                await self.beat_once()
        except asyncio.CancelledError:
            return

    async def _reaper_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._reaper_interval)
                await self.reap_once()
        except asyncio.CancelledError:
            return

    async def start(self) -> None:
        self._stopping = False
        await self.beat_once()
        if self._heartbeat_task is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop())

    async def stop_reaper(self) -> None:
        task = self._reaper_task
        self._reaper_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def stop(self) -> None:
        self._stopping = True
        await self.stop_reaper()
        task = self._heartbeat_task
        self._heartbeat_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        try:
            await self._redis.delete(alive_key(self.instance_id))
        except Exception:
            logger.warning("failed to delete instance heartbeat key for %s", self.instance_id, exc_info=True)
