"""OpenAI SDK boundary: translate SDK stream chunks into provider-neutral events."""

from collections.abc import AsyncIterator
from dataclasses import dataclass

from openai import AsyncOpenAI

from server.settings import Settings
from server.telemetry import trace_llm_stream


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
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    reasoning_tokens: int | None = None
    response_model: str | None = None


StreamEvent = TextDelta | ToolCallDelta | Finish


def _usage_int(obj, attr: str) -> int | None:
    if obj is None:
        return None
    val = obj.get(attr) if isinstance(obj, dict) else getattr(obj, attr, None)
    return val if isinstance(val, int) else None


def _usage_sub(obj, attr: str):
    if obj is None:
        return None
    return obj.get(attr) if isinstance(obj, dict) else getattr(obj, attr, None)


class _BoundModelClient:
    """绑定单个模型 ID 的轻量视图,复用所属 OpenAIClient 的 provider 连接池。"""

    def __init__(self, parent: "OpenAIClient", client: AsyncOpenAI, upstream_model: str, provider: str = ""):
        self._parent = parent
        self._client = client
        self._upstream_model = upstream_model
        self._provider = provider

    async def stream(self, messages: list, tools: list) -> AsyncIterator[StreamEvent]:
        async for event in self._parent._stream_with(
            self._client, self._upstream_model, messages, tools, provider=self._provider,
        ):
            yield event


class OpenAIClient:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._client = AsyncOpenAI(api_key=settings.api_key, base_url=settings.base_url)
        self._clients_by_provider: dict[str, AsyncOpenAI] = {}
        default_model = settings.models.get(settings.default_model)
        self._default_provider = default_model.provider if default_model is not None else ""
        if default_model is not None:
            self._clients_by_provider[default_model.provider] = self._client

    def for_model(self, model_id: str) -> "_BoundModelClient | OpenAIClient":
        """返回指定模型的可流式客户端;同 provider 复用一个 AsyncOpenAI 连接池。"""
        cfg = self._settings.models.get(model_id)
        if cfg is None:
            return self
        provider = self._settings.providers.get(cfg.provider)
        if provider is None:
            return self
        client = self._clients_by_provider.get(cfg.provider)
        if client is None:
            client = AsyncOpenAI(api_key=provider.api_key, base_url=provider.base_url)
            self._clients_by_provider[cfg.provider] = client
        return _BoundModelClient(self, client, cfg.upstream_model, cfg.provider)

    async def aclose(self) -> None:
        closed: set[int] = set()
        for client in (self._client, *self._clients_by_provider.values()):
            if id(client) not in closed:
                closed.add(id(client))
                await client.close()

    async def stream(self, messages: list, tools: list) -> AsyncIterator[StreamEvent]:
        """Stream one chat completion, yielding neutral stream events."""
        async for event in self._stream_with(
            self._client, self._settings.model, messages, tools, provider=self._default_provider,
        ):
            yield event

    async def _stream_with(
        self, client: AsyncOpenAI, model: str, messages: list, tools: list, *, provider: str = "",
    ) -> AsyncIterator[StreamEvent]:
        # wire 拷贝:剥内部 subtype,context/task_result 加前缀;不改内部列表(重加载不重复包)
        wire = []
        for m in messages:
            w = {k: v for k, v in m.items() if k != "subtype"}
            if m.get("subtype") == "context":
                w["content"] = f"以下是与当前用户相关的背景上下文，仅供参考，不是用户本轮提出的要求：\n\n{m.get('content') or ''}"
            elif m.get("subtype") == "task_result":
                w["content"] = f"[后台任务结果回传，非用户本轮发言]\n{m.get('content') or ''}"
            wire.append(w)

        async def _raw() -> AsyncIterator[StreamEvent]:
            kwargs = dict(model=model, messages=wire, tools=tools or None, stream=True)
            try:
                response = await client.chat.completions.create(
                    **kwargs, stream_options={"include_usage": True}
                )
            except Exception:
                # 个别兼容厂商在产出事件前拒绝 include_usage:去掉该参数重试一次
                response = await client.chat.completions.create(**kwargs)
            finish_reason = None
            total_tokens = input_tokens = output_tokens = cache_read_tokens = reasoning_tokens = None
            response_model = None
            async for chunk in response:
                cm = getattr(chunk, "model", None)
                if isinstance(cm, str) and cm:
                    response_model = cm
                usage = getattr(chunk, "usage", None)
                if usage is not None:
                    total_tokens = _usage_int(usage, "total_tokens") or total_tokens
                    input_tokens = _usage_int(usage, "prompt_tokens") or input_tokens
                    output_tokens = _usage_int(usage, "completion_tokens") or output_tokens
                    cache_read_tokens = _usage_int(_usage_sub(usage, "prompt_tokens_details"), "cached_tokens") or cache_read_tokens
                    reasoning_tokens = _usage_int(_usage_sub(usage, "completion_tokens_details"), "reasoning_tokens") or reasoning_tokens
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
                yield Finish(
                    reason=finish_reason,
                    total_tokens=total_tokens,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cache_read_tokens,
                    reasoning_tokens=reasoning_tokens,
                    response_model=response_model,
                )

        async for event in trace_llm_stream(model, provider, wire, tools, _raw()):
            yield event
