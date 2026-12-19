"""Run 事件发布和按游标订阅。Redis 负责重放,DB 负责确认缺失的终局。"""

import asyncio
import logging
from collections.abc import AsyncIterator

from redis.exceptions import RedisError

from server.agent.events import (
    AgentEvent,
    CancelledEvent,
    DoneEvent,
    ErrorEvent,
    decode_event,
    encode_event,
)
from server.agent.run_state import RunNotFound, RunSetupFailed, RunState
from server.db import sessions as store

logger = logging.getLogger(__name__)

_EVENT_TTL_SECONDS = 3600
_STREAM_UNAVAILABLE = "暂时无法获取生成进度，请刷新会话重试。"
_TERMINAL = (DoneEvent, CancelledEvent, ErrorEvent)


def terminal_event(run) -> AgentEvent:
    """由已落库的真实终局补帧,绝不把 running 当成错误。"""
    if run.status == "running":
        raise RunSetupFailed(_STREAM_UNAVAILABLE)
    if run.status == "completed":
        return DoneEvent()
    if run.status == "cancelled":
        return CancelledEvent()
    return ErrorEvent(message=run.error or run.status)


class RunStream:
    def __init__(self, session_factory, redis_client, run_write):
        self._factory = session_factory
        self._redis = redis_client
        self._run_write = run_write

    async def publish(self, state: RunState, event: AgentEvent) -> None:
        if self._redis is not None:
            key = f"run:events:{state.run_id}"
            try:
                async with self._run_write(state), self._redis.pipeline(transaction=True) as pipe:
                    state.event_seq += 1
                    pipe.xadd(key, {"event": encode_event(event)}, id=f"{state.event_seq}-0")
                    pipe.expire(key, _EVENT_TTL_SECONDS)
                    async with asyncio.timeout(3):
                        await pipe.execute()
            except (RedisError, OSError) as exc:
                logger.warning("run stream publish failed for %s", state.run_id, exc_info=True)
                if not state.finished:  # 终局已在 DB,读端会补发
                    raise RunSetupFailed(_STREAM_UNAVAILABLE) from exc
            return
        async with state.condition:
            state.buffer.append((len(state.buffer) + 1, event))
            state.condition.notify_all()

    def subscribe(
        self, run_id: str, after_seq: int, runs: dict[str, RunState],
    ) -> AsyncIterator[tuple[int, AgentEvent]]:
        if self._redis is not None:
            return self._read_stream(run_id, after_seq)
        return self._read_local(run_id, after_seq, runs.get(run_id))

    async def _read_local(
        self, run_id: str, after_seq: int, state: RunState | None,
    ) -> AsyncIterator[tuple[int, AgentEvent]]:
        if state is None:
            async with self._factory() as s:
                run = await store.get_run(s, run_id)
            if run is None:
                raise RunNotFound("run not found")
            yield after_seq + 1, terminal_event(run)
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

    async def _read_stream(self, run_id: str, cursor: int) -> AsyncIterator[tuple[int, AgentEvent]]:
        key = f"run:events:{run_id}"
        while True:
            try:
                # XREAD 本身会先返回游标后的存量,没有数据才阻塞;有限等待以发现 reaper 写入的终局。
                rows = await self._redis.xread({key: f"{cursor}-0"}, count=128, block=1000)
                if rows:
                    for entry_id, fields in rows[0][1]:
                        cursor = int(entry_id[:-2])  # 写入 ID 固定为 seq-0,兼容 bytes/str
                        event = decode_event(next(iter(fields.values())))
                        yield cursor, event
                        if isinstance(event, _TERMINAL):
                            return
                    continue
                async with self._factory() as s:
                    run = await store.get_run(s, run_id)
                if run is None:
                    raise RunNotFound("run not found")
                if run.status == "running":
                    continue
                # BLOCK 超时到查库间可能刚好写入尾部;已读过终局也不能重复合成。
                tail = await self._redis.xrevrange(key, count=1)
                if tail:
                    entry_id, fields = tail[0]
                    last_seq = int(entry_id[:-2])
                    if last_seq > cursor:
                        continue
                    if last_seq < cursor or isinstance(decode_event(next(iter(fields.values()))), _TERMINAL):
                        return
                yield cursor + 1, terminal_event(run)
                return
            except (RedisError, OSError, KeyError, TypeError, ValueError) as exc:
                logger.warning("run stream read failed for %s", run_id, exc_info=True)
                async with self._factory() as s:
                    run = await store.get_run(s, run_id)
                if run is not None and run.status != "running":
                    yield cursor + 1, terminal_event(run)
                    return
                raise RunSetupFailed(_STREAM_UNAVAILABLE) from exc
