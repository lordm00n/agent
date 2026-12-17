"""探针与停机的等待上限:驱动在取消时的清理也可能阻塞。"""

import asyncio
import logging
from collections.abc import Coroutine

logger = logging.getLogger(__name__)


def _report_late_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.warning("operation failed after cancellation: %s", type(error).__name__)


async def bounded(operation: Coroutine, seconds: float) -> None:
    # wait_for 会继续等到被取消的协程退出,无法保证调用方按期返回。
    task = asyncio.create_task(operation)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if not done:
            raise TimeoutError
        task.result()
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(_report_late_failure)
