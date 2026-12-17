"""会话写租约:只覆盖准备到注册、或停任务到删库,不覆盖模型运行期。"""

import asyncio
import logging
from contextlib import asynccontextmanager

from redis.exceptions import LockError, RedisError

logger = logging.getLogger(__name__)


async def _renew(lock, deadline: asyncio.Timeout) -> None:
    loop = asyncio.get_running_loop()
    try:
        while True:
            await asyncio.sleep(lock.timeout / 3)
            started = loop.time()
            await lock.reacquire()
            deadline.reschedule(started + lock.timeout)
    except (RedisError, OSError):
        logger.warning("session lease renewal failed for %s", lock.name, exc_info=True)
        deadline.reschedule(loop.time())  # 失去租约,中止持锁方正在进行的准备


async def _release(lock, renewer: asyncio.Task) -> None:
    renewer.cancel()
    await asyncio.gather(renewer, return_exceptions=True)
    try:
        # redis-py 使用 Lua 比较 token 后才 DEL,不能删除接替者的锁。
        async with asyncio.timeout(2):
            await lock.release()
    except (RedisError, OSError):
        # 临界区可能已提交,不能让解锁失败把成功变成可重复提交的错误;剩余租期到期自动释放。
        logger.warning("session lease release failed for %s", lock.name, exc_info=True)


@asynccontextmanager
async def session_lease(redis, session_id: str, ttl: float):
    lock = redis.lock(f"lock:session:{session_id}", timeout=ttl, thread_local=False)
    async with asyncio.timeout(10):
        if not await lock.acquire():
            raise LockError("session lock unavailable")
    try:
        async with asyncio.timeout(ttl) as deadline:
            renewer = asyncio.create_task(_renew(lock, deadline))
            yield lock
    finally:
        await asyncio.shield(_release(lock, renewer))
