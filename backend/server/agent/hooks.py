"""进程内 hook 契约与分发:仅内置代码注册,分发串行、超时、fail-open(不吞 CancelledError)。"""

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal, overload

from server.agent.context import context_message

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 5.0


class HookEvent(StrEnum):
    BEFORE_SESSION_START = "before_session_start"
    RUN_DONE = "run_done"


class ContextPosition(StrEnum):
    BEFORE_USER = "before_user"
    AFTER_USER = "after_user"


class BeforeSessionStartContext:
    """新 session 首个 run 的注入上下文:只增不改,锚点是首条 user 消息(按对象身份)。"""

    def __init__(self, *, user_id: str, agent_id: str, session_id: str, prompt: str, messages: list):
        self.user_id = user_id
        self.agent_id = agent_id
        self.session_id = session_id
        self.prompt = prompt
        self._messages = messages
        self._anchor = next((m for m in messages if m.get("role") == "user"), None)
        self._after_count = 0

    @property
    def messages(self) -> tuple:
        """只读实时视图:tuple + 每 dict 浅拷贝,改快照不影响真实列表,能看到先前 handler 的添加。"""
        return tuple(dict(m) for m in self._messages)

    def add_context(self, content: str, position: ContextPosition = ContextPosition.BEFORE_USER) -> None:
        if not isinstance(content, str) or not content:
            raise ValueError("context content must be a non-empty str")
        if not isinstance(position, ContextPosition):
            raise ValueError(f"invalid context position: {position!r}")
        message = context_message(content)
        if self._anchor is None:
            self._messages.append(message)
            return
        index = next(i for i, m in enumerate(self._messages) if m is self._anchor)
        if position is ContextPosition.BEFORE_USER:
            self._messages.insert(index, message)  # 每次插锚点正前,多次调用自然保序
        else:
            self._messages.insert(index + 1 + self._after_count, message)
            self._after_count += 1


@dataclass
class RunDoneContext:
    user_id: str
    agent_id: str
    session_id: str
    run_id: str
    status: Literal["completed", "failed", "cancelled", "interrupted"]
    error: str | None
    prompt: str
    messages: tuple = field(default=())

    def __post_init__(self):
        # 结束时快照:tuple + 浅拷贝,约定只读,改它不影响原列表
        self.messages = tuple(dict(m) for m in self.messages)


class HookRegistry:
    """注册表:on 注册期校验,emit 按注册序串行分发快照,单 handler 超时/异常只记日志跳过。"""

    def __init__(self):
        self._handlers: dict[HookEvent, list] = {event: [] for event in HookEvent}

    @overload
    def on(self, event: Literal[HookEvent.BEFORE_SESSION_START], handler: Callable[[BeforeSessionStartContext], Awaitable[None]], timeout: float | None = None) -> Callable[[], None]: ...
    @overload
    def on(self, event: Literal[HookEvent.RUN_DONE], handler: Callable[[RunDoneContext], Awaitable[None]], timeout: float | None = None) -> Callable[[], None]: ...

    def on(self, event, handler, timeout=None):
        if not isinstance(event, HookEvent):
            raise TypeError(f"event must be HookEvent, got {event!r}")
        if not callable(handler) or not inspect.iscoroutinefunction(handler):
            raise TypeError(f"handler must be an async callable, got {handler!r}")
        entry = (handler, DEFAULT_TIMEOUT if timeout is None else timeout)
        self._handlers[event].append(entry)

        def off() -> None:
            try:
                self._handlers[event].remove(entry)
            except ValueError:
                pass

        return off

    async def emit(self, event: HookEvent, ctx) -> None:
        """分发永不抛异常(除 CancelledError):失败是内部故障,只记日志,不拖垮 session/run。"""
        if not isinstance(event, HookEvent):
            raise TypeError(f"event must be HookEvent, got {event!r}")
        for handler, timeout in list(self._handlers[event]):
            try:
                await asyncio.wait_for(handler(ctx), timeout=timeout)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("hook handler %r failed for %s", handler, event.value)
