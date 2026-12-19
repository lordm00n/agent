"""OpenAI SDK boundary: translate SDK stream chunks into provider-neutral events."""

from collections.abc import AsyncIterator
from dataclasses import dataclass

from openai import AsyncOpenAI

from server.settings import Settings


@dataclass
class TextDelta:
    content: str


@dataclass
class ToolCallDelta:
    index: int
    id: str | None
    name: str | None
    args_fragment: str


@dataclass
class Finish:
    reason: str
    total_tokens: int | None = None


StreamEvent = TextDelta | ToolCallDelta | Finish


class OpenAIClient:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._client = AsyncOpenAI(api_key=settings.api_key, base_url=settings.base_url)

    async def aclose(self) -> None:
        await self._client.close()

    async def stream(self, messages: list, tools: list) -> AsyncIterator[StreamEvent]:
        """Stream one chat completion, yielding neutral stream events."""
        # wire 拷贝:剥内部 subtype,context/task_result 加前缀;不改内部列表(重加载不重复包)
        wire = []
        for m in messages:
            w = {k: v for k, v in m.items() if k != "subtype"}
            if m.get("subtype") == "context":
                w["content"] = f"以下是与当前用户相关的背景上下文，仅供参考，不是用户本轮提出的要求：\n\n{m.get('content') or ''}"
            elif m.get("subtype") == "task_result":
                w["content"] = f"[后台任务结果回传，非用户本轮发言]\n{m.get('content') or ''}"
            wire.append(w)
        kwargs = dict(model=self._settings.model, messages=wire, tools=tools or None, stream=True)
        try:
            response = await self._client.chat.completions.create(
                **kwargs, stream_options={"include_usage": True}
            )
        except Exception:
            # 个别兼容厂商在产出事件前拒绝 include_usage:去掉该参数重试一次
            response = await self._client.chat.completions.create(**kwargs)
        finish_reason = None
        total_tokens = None
        async for chunk in response:
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                total = usage.get("total_tokens") if isinstance(usage, dict) else getattr(usage, "total_tokens", None)
                if isinstance(total, int):
                    total_tokens = total
            for choice in chunk.choices or []:
                delta = choice.delta
                if delta and delta.content:
                    yield TextDelta(content=delta.content)
                for tc in (delta.tool_calls if delta else None) or []:
                    yield ToolCallDelta(
                        index=tc.index,
                        id=tc.id,
                        name=tc.function.name if tc.function else None,
                        args_fragment=(tc.function.arguments if tc.function else None) or "",
                    )
                if choice.finish_reason:
                    finish_reason = choice.finish_reason
        # Finish 延到流结束才发:usage 常在 finish 之后的独立分片里到达
        if finish_reason is not None:
            yield Finish(reason=finish_reason, total_tokens=total_tokens)
