"""OpenAI SDK boundary: translate SDK stream chunks into provider-neutral events."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import dataclass

from openai import AsyncOpenAI

from server.settings import Settings
from server.telemetry import trace_llm_stream

logger = logging.getLogger(__name__)
MAX_INLINE_IMAGES = 8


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

    def __init__(
        self,
        parent: "OpenAIClient",
        client: AsyncOpenAI,
        upstream_model: str,
        provider: str = "",
        input_modalities: tuple[str, ...] = ("text",),
    ):
        self._parent = parent
        self._client = client
        self._upstream_model = upstream_model
        self._provider = provider
        self._input_modalities = input_modalities

    @property
    def supports_image(self) -> bool:
        return "image" in self._input_modalities

    def for_model(self, model_id: str) -> "_BoundModelClient | OpenAIClient":
        """支持从已绑定单模型的客户端切换到其他模型(如 view_image 切至 vision_model)。"""
        return self._parent.for_model(model_id)

    def stream(
        self, messages: list, tools: list, *, max_tokens: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        return self._parent._stream_with(
            self._client,
            self._upstream_model,
            messages,
            tools,
            provider=self._provider,
            supports_image=self.supports_image,
            max_tokens=max_tokens,
        )


def _placeholder_line(ref: dict) -> str:
    aid = ref.get("id", "unknown")
    mt = ref.get("media_type", "image")
    w, h = ref.get("width"), ref.get("height")
    dims = f", {w}x{h}" if w and h else ""
    return f"[Image attachment: id={aid}, {mt}{dims}]"


async def _project_wire_messages(
    messages: list,
    *,
    supports_image: bool,
    attachment_store,
    max_inline_images: int = MAX_INLINE_IMAGES,
) -> list[dict]:
    """wire 投影:剥 subtype/attachments,视觉模型并发读 S3 转 image_url(tool 图批尾补合成 user),纯文本转确定性占位。"""
    # 从后向前找满窗口即停。键不存在表示窗外,None 表示在窗但读取失败。
    loaded: dict[tuple[int, int], list[tuple[str, str | None]] | None] = {}
    if supports_image and attachment_store is not None and max_inline_images > 0:
        for mi in reversed(range(len(messages))):
            m = messages[mi]
            if m.get("role") not in ("user", "tool") or not isinstance(m.get("attachments"), list):
                continue
            for ai in reversed(range(len(m["attachments"]))):
                loaded[mi, ai] = None
                if len(loaded) == max_inline_images:
                    break
            if len(loaded) == max_inline_images:
                break

        async def _load(slot: tuple[int, int]):
            ref = messages[slot[0]]["attachments"][slot[1]]
            try:
                loaded[slot] = await attachment_store.get_wire_frames(ref)
            except Exception:
                logger.warning("failed to load attachment %s for LLM wire", ref.get("id"), exc_info=True)

        if len(loaded) == 1:
            await _load(next(iter(loaded)))
        elif loaded:
            await asyncio.gather(*(_load(s) for s in reversed(loaded)))

    wire: list[dict] = []
    pending_tool_parts: list[dict] = []

    def _flush_tool_images() -> None:
        if pending_tool_parts:
            wire.append({"role": "user", "content": list(pending_tool_parts)})
            pending_tool_parts.clear()

    for mi, m in enumerate(messages):
        role = m.get("role")
        if role != "tool":
            _flush_tool_images()
        w = {k: v for k, v in m.items() if k not in ("subtype", "attachments")}
        atts = m.get("attachments") if isinstance(m.get("attachments"), list) else None

        if m.get("subtype") == "context":
            w["content"] = f"以下是与当前用户相关的背景上下文，仅供参考，不是用户本轮提出的要求：\n\n{m.get('content') or ''}"
            wire.append(w)
            continue
        if m.get("subtype") == "task_result":
            w["content"] = f"[后台任务结果回传，非用户本轮发言]\n{m.get('content') or ''}"
            wire.append(w)
            continue

        if role == "user" and atts:
            text = m.get("content") or ""
            if not supports_image:
                placeholders = "\n".join(_placeholder_line(ref) for ref in atts)
                w["content"] = f"{text}\n{placeholders}" if text else placeholders
            else:
                parts: list[dict] = []
                if text:
                    parts.append({"type": "text", "text": text})
                for ai, ref in enumerate(atts):
                    slot = (mi, ai)
                    if slot not in loaded:
                        parts.append({"type": "text", "text": f"[Image omitted: id={ref.get('id', 'unknown')}]"})
                        continue
                    frames = loaded.get(slot)
                    if not frames:
                        parts.append({"type": "text", "text": f"[Image unavailable: id={ref.get('id', 'unknown')}]"})
                        continue
                    for data_url, label in frames:
                        if label:
                            parts.append({"type": "text", "text": label})
                        parts.append({"type": "image_url", "image_url": {"url": data_url}})
                w["content"] = parts
            wire.append(w)
            continue

        wire.append(w)
        if role == "tool" and atts and supports_image:
            for ai, ref in enumerate(atts):
                slot = (mi, ai)
                if slot not in loaded:
                    pending_tool_parts.append({"type": "text", "text": f"[Image omitted: id={ref.get('id', 'unknown')}]"})
                    continue
                frames = loaded.get(slot)
                if not frames:
                    pending_tool_parts.append({"type": "text", "text": f"[Image unavailable: id={ref.get('id', 'unknown')}]"})
                    continue
                for data_url, label in frames:
                    if label:
                        pending_tool_parts.append({"type": "text", "text": label})
                    pending_tool_parts.append({"type": "image_url", "image_url": {"url": data_url}})

    _flush_tool_images()
    return wire


class OpenAIClient:
    def __init__(self, settings: Settings, *, attachment_store=None):
        self._settings = settings
        self._attachment_store = attachment_store
        self._client = AsyncOpenAI(api_key=settings.api_key, base_url=settings.base_url)
        self._clients_by_provider: dict[str, AsyncOpenAI] = {}
        default_model = settings.models.get(settings.default_model)
        self._default_provider = default_model.provider if default_model is not None else ""
        self._default_modalities = (
            default_model.input_modalities if default_model is not None else settings.input_modalities
        )
        if default_model is not None:
            self._clients_by_provider[default_model.provider] = self._client

    @property
    def supports_image(self) -> bool:
        return "image" in self._default_modalities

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
        return _BoundModelClient(self, client, cfg.upstream_model, cfg.provider, cfg.input_modalities)

    async def aclose(self) -> None:
        closed: set[int] = set()
        for client in (self._client, *self._clients_by_provider.values()):
            if id(client) not in closed:
                closed.add(id(client))
                await client.close()

    def stream(
        self, messages: list, tools: list, *, max_tokens: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream one chat completion, yielding neutral stream events."""
        return self._stream_with(
            self._client,
            self._settings.model,
            messages,
            tools,
            provider=self._default_provider,
            supports_image=self.supports_image,
            max_tokens=max_tokens,
        )

    async def _stream_with(
        self,
        client: AsyncOpenAI,
        model: str,
        messages: list,
        tools: list,
        *,
        provider: str = "",
        supports_image: bool = False,
        max_tokens: int | None = None,
    ) -> AsyncIterator[StreamEvent]:
        wire = await _project_wire_messages(
            messages, supports_image=supports_image, attachment_store=self._attachment_store,
        )

        async def _raw() -> AsyncIterator[StreamEvent]:
            kwargs: dict = dict(model=model, messages=wire, stream=True)
            if tools:
                kwargs["tools"] = tools
            if max_tokens is not None:
                kwargs["max_tokens"] = max_tokens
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
            async with response:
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

        # 下游可能在 yield 处因队列背压而取消,在同一个任务内关闭 trace 与 SDK 响应。
        async with aclosing(_raw()) as raw, aclosing(trace_llm_stream(model, provider, wire, tools, raw)) as traced:
            async for event in traced:
                yield event
