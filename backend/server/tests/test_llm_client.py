"""llm 模块:openai SDK 封装,把 SDK chunk 翻译成统一流事件。"""

import asyncio
from contextlib import aclosing
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from server.llm.openai_client import Finish, OpenAIClient, TextDelta, ToolCallDelta
from server.settings import Settings

SETTINGS = Settings(
    api_key="sk-test",
    base_url=None,
    model="gpt-4o-mini",
    workspace_root="/tmp",
    database_url="sqlite+aiosqlite://",
    jwt_secret="test-secret",
    redis_url="redis://localhost:6379/0",
    token_ttl_secs=7200,
    sandbox_local_simulation=True,
)


class FakeStream:
    """模拟 AsyncStream:直接喂预先构造的 chunk 列表。"""

    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False
        self.consumed = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def __aiter__(self):
        for c in self._chunks:
            self.consumed += 1
            yield c


def _chunk(delta, finish_reason=None, usage=None):
    """构造一个 chat.completions 流式 chunk(choices 只取一个)。"""
    return NS(choices=[NS(delta=delta, finish_reason=finish_reason)], usage=usage)


def _text_chunk(content, finish_reason=None):
    return _chunk(NS(content=content, tool_calls=None), finish_reason)


def _tool_chunk(tc, finish_reason=None):
    return _chunk(NS(content=None, tool_calls=tc), finish_reason)


def _fake_create(chunks):
    """返回一个与 SDK create 同签名的协程函数。"""

    async def create(**kw):
        return FakeStream(chunks)

    return create


# 预读队列满时取消:既不能读完整条长流,也不能等 GC 才关 SDK 响应/归还连接。
async def test_closing_burst_releases_sdk_response_under_backpressure(monkeypatch):
    from server.agent.loop import agent_loop
    from server.tools.registry import ToolRegistry

    client = OpenAIClient(SETTINGS)
    response = FakeStream([_text_chunk("x")] * 1000)
    monkeypatch.setattr(client._client.chat.completions, "create", AsyncMock(return_value=response))
    try:
        async with aclosing(agent_loop([], client, ToolRegistry())) as stream:
            assert (await anext(stream)).content == "x"
            assert response.consumed == 1  # 即使 SDK 已缓冲整批,也得先把首段交给写端
            await asyncio.sleep(0)
            assert 1 < response.consumed < 1000
        assert response.closed
    finally:
        await client.aclose()


# 文本增量:SDK 的 delta.content 映射为 TextDelta 事件,
# 结束时收到 Finish(reason=finish_reason)
async def test_text_delta_passes_through(monkeypatch):
    client = OpenAIClient(SETTINGS)
    monkeypatch.setattr(
        client._client.chat.completions,
        "create",
        _fake_create([_text_chunk("hel"), _text_chunk("lo"), _text_chunk(None, "stop")]),
    )
    events = [e async for e in client.stream([{"role": "user", "content": "hi"}], [])]
    assert events == [TextDelta(content="hel"), TextDelta(content="lo"), Finish(reason="stop")]


# 工具调用增量:SDK 每个分片只带部分字段
# (首个分片带 id/name,后续分片只带 arguments 片段),必须原样透传 index
async def test_tool_call_deltas_pass_through(monkeypatch):
    client = OpenAIClient(SETTINGS)
    first = NS(index=0, id="call_1", function=NS(name="get_current_time", arguments=""))
    second = NS(index=0, id=None, function=NS(name=None, arguments='{"tz": '))
    chunks = [
        _tool_chunk([first]),
        _tool_chunk([second]),
        _tool_chunk(None, "tool_calls"),
    ]
    monkeypatch.setattr(
        client._client.chat.completions,
        "create",
        _fake_create(chunks),
    )
    events = [e async for e in client.stream([{"role": "user", "content": "hi"}], [])]
    assert events[0] == ToolCallDelta(index=0, id="call_1", name="get_current_time", args_fragment="")
    assert events[1] == ToolCallDelta(index=0, id=None, name=None, args_fragment='{"tz": ')
    assert events[-1] == Finish(reason="tool_calls")


# usage 分片(通常是 choices 为空的最后一片)透传为 Finish.total_tokens,供压缩做锚点
async def test_usage_chunk_becomes_finish_total_tokens(monkeypatch):
    client = OpenAIClient(SETTINGS)
    chunks = [_text_chunk("hi"), _text_chunk(None, "stop"), NS(choices=[], usage=NS(total_tokens=42))]
    monkeypatch.setattr(client._client.chat.completions, "create", _fake_create(chunks))
    events = [e async for e in client.stream([{"role": "user", "content": "hi"}], [])]
    assert events == [TextDelta(content="hi"), Finish(reason="stop", total_tokens=42)]


# 厂商不回 usage 时 Finish.total_tokens 为 None,上层自然降级估算,不报错(既有断言以默认值覆盖)
# create 在产出任何事件前拒绝 include_usage:以不带该参数重试一次,请求不打挂
async def test_create_rejects_include_usage_retries_without_it(monkeypatch):
    client = OpenAIClient(SETTINGS)
    calls = []

    async def create(**kw):
        calls.append(kw)
        if "stream_options" in kw:
            raise RuntimeError("stream_options unsupported")
        return FakeStream([_text_chunk(None, "stop")])

    monkeypatch.setattr(client._client.chat.completions, "create", create)
    events = [e async for e in client.stream([{"role": "user", "content": "hi"}], [])]
    assert events == [Finish(reason="stop")]
    assert len(calls) == 2 and "stream_options" not in calls[1]


# 出口 wire 拷贝:剥 subtype、context 包背景文案,内部列表不被改、普通消息原样
async def test_stream_strips_subtype_and_wraps_context(monkeypatch):
    client = OpenAIClient(SETTINGS)
    captured = {}

    async def create(**kw):
        captured.update(kw)
        return FakeStream([_text_chunk(None, "stop")])

    monkeypatch.setattr(client._client.chat.completions, "create", create)
    internal = [
        {"role": "user", "subtype": "context", "content": "背景原文"},
        {"role": "user", "content": "hi"},
    ]
    _ = [e async for e in client.stream(internal, [])]
    assert captured["messages"] == [
        {"role": "user", "content": "以下是与当前用户相关的背景上下文，仅供参考，不是用户本轮提出的要求：\n\n背景原文"},
        {"role": "user", "content": "hi"},
    ]
    assert internal[0] == {"role": "user", "subtype": "context", "content": "背景原文"}


# create 收到的参数:messages 与 tools 原样传入,stream 恒为 True
async def test_create_receives_messages_and_tools(monkeypatch):
    client = OpenAIClient(SETTINGS)
    captured = {}

    async def create(**kw):
        captured.update(kw)
        return FakeStream([_text_chunk(None, "stop")])

    monkeypatch.setattr(client._client.chat.completions, "create", create)
    tools = [{"type": "function", "function": {"name": "x"}}]
    _ = [e async for e in client.stream([{"role": "user", "content": "hi"}], tools)]
    assert captured["model"] == "gpt-4o-mini"
    assert captured["messages"] == [{"role": "user", "content": "hi"}]
    assert captured["tools"] == tools
    assert captured["stream"] is True
    assert captured["stream_options"] == {"include_usage": True}


# 空 tools 列表不向 SDK 传 tools=None(避免序列化为 "tools": null 被兼容网关 400 拒绝)
async def test_stream_omits_tools_when_empty(monkeypatch):
    client = OpenAIClient(SETTINGS)
    captured = {}

    async def create(**kw):
        captured.update(kw)
        return FakeStream([_text_chunk("ok", "stop")])

    monkeypatch.setattr(client._client.chat.completions, "create", create)
    _ = [e async for e in client.stream([{"role": "user", "content": "hi"}], [])]
    assert "tools" not in captured


# 细分 usage 与 response_model:解析 prompt/completion/cached/reasoning token 并透传到 Finish 与 LLM Span
async def test_stream_extracts_detailed_usage_and_emits_llm_span(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from server.settings import TelemetryConfig
    from server.telemetry import configure_telemetry, shutdown_telemetry

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    handle = configure_telemetry(
        TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces"),
        tracer_provider=provider,
    )
    try:
        client = OpenAIClient(SETTINGS)
        usage = NS(
            total_tokens=150,
            prompt_tokens=100,
            completion_tokens=50,
            prompt_tokens_details=NS(cached_tokens=30),
            completion_tokens_details=NS(reasoning_tokens=12),
        )
        chunks = [
            NS(model="gpt-4o-mini-2026", choices=[NS(delta=NS(content="ok", tool_calls=None), finish_reason=None)], usage=None),
            NS(model="gpt-4o-mini-2026", choices=[NS(delta=NS(content=None, tool_calls=None), finish_reason="stop")], usage=None),
            NS(model="gpt-4o-mini-2026", choices=[], usage=usage),
        ]
        monkeypatch.setattr(client._client.chat.completions, "create", _fake_create(chunks))
        events = [e async for e in client.stream([{"role": "user", "content": "hi"}], [])]
    finally:
        shutdown_telemetry(handle)

    assert events[-1] == Finish(
        reason="stop",
        total_tokens=150,
        input_tokens=100,
        output_tokens=50,
        cache_read_tokens=30,
        reasoning_tokens=12,
        response_model="gpt-4o-mini-2026",
    )
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == "chat gpt-4o-mini"
    assert spans[0].attributes["gen_ai.usage.input_tokens"] == 100
    assert spans[0].attributes["gen_ai.usage.output_tokens"] == 50
    assert spans[0].attributes["gen_ai.usage.cache_read.input_tokens"] == 30
    assert spans[0].attributes["gen_ai.usage.reasoning.output_tokens"] == 12
    assert spans[0].attributes["gen_ai.response.model"] == "gpt-4o-mini-2026"
    assert spans[0].attributes["gen_ai.response.time_to_first_chunk"] >= 0.0


# 视觉模型多模态投影:user 附件转 image_url,并行 tool 批结束后紧跟合成 role=user(不改原列表),且 OTel Span 脱敏 base64
async def test_vision_model_projects_user_and_tool_attachments_and_strips_telemetry(monkeypatch):
    import io
    from PIL import Image
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from server.attachments.store import AttachmentStore
    from server.settings import ModelConfig, ProviderConfig, TelemetryConfig
    from server.telemetry import configure_telemetry, shutdown_telemetry
    from server.tests.helpers import MemoryObjectStorage

    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage)
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), (10, 20, 30)).save(buf, format="PNG")
    png = buf.getvalue()
    _, k1 = await att_store_obj.put_image(png, ext="png", attachment_id="u1")
    _, k2 = await att_store_obj.put_image(png, ext="png", attachment_id="t1")

    settings = Settings(
        api_key="sk-test",
        base_url=None,
        model="gpt-4o",
        default_model="gpt-4o",
        input_modalities=("text", "image"),
        providers={"openai": ProviderConfig("openai", "sk-test", None)},
        models={"gpt-4o": ModelConfig("gpt-4o", "openai", "gpt-4o", input_modalities=("text", "image"))},
        workspace_root="/tmp",
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    handle = configure_telemetry(
        TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces"),
        tracer_provider=provider,
    )
    captured = {}

    async def create(**kw):
        captured.update(kw)
        return FakeStream([_text_chunk("done", "stop")])

    try:
        client = OpenAIClient(settings, attachment_store=att_store_obj)
        monkeypatch.setattr(client._client.chat.completions, "create", create)
        internal = [
            {
                "role": "user",
                "content": "看下这张图",
                "attachments": [{"id": "u1", "storage_key": k1, "media_type": "image/png", "width": 32, "height": 24}],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {"id": "c1", "type": "function", "function": {"name": "view_image", "arguments": "{}"}},
                    {"id": "c2", "type": "function", "function": {"name": "read", "arguments": "{}"}},
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": '{"result": {"mode": "image_url"}}',
                "attachments": [
                    {"id": "t1", "storage_key": k2, "media_type": "image/png", "width": 32, "height": 24, "label": "Frame 1/1 (t=0.0s)"}
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": '{"result": "ok"}'},
        ]
        _ = [e async for e in client.stream(internal, [])]
    finally:
        shutdown_telemetry(handle)

    wire = captured["messages"]
    # user 消息转为多模态 content 数组
    assert wire[0]["role"] == "user"
    assert isinstance(wire[0]["content"], list)
    assert wire[0]["content"][0] == {"type": "text", "text": "看下这张图"}
    assert wire[0]["content"][1]["type"] == "image_url"
    assert wire[0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "attachments" not in wire[0]

    # 连续两条 role=tool 原样保持顺序(剥 attachments),整批之后才追加合成 role=user
    assert wire[2] == {"role": "tool", "tool_call_id": "c1", "content": '{"result": {"mode": "image_url"}}'}
    assert wire[3] == {"role": "tool", "tool_call_id": "c2", "content": '{"result": "ok"}'}
    assert wire[4]["role"] == "user"
    assert any(p.get("type") == "image_url" and p["image_url"]["url"].startswith("data:image/png;base64,") for p in wire[4]["content"])
    assert any(p.get("type") == "text" and "Frame 1/1 (t=0.0s)" in p["text"] for p in wire[4]["content"])

    # 内部列表不被改写
    assert internal[0]["content"] == "看下这张图" and "attachments" in internal[0]

    # OTel Span 绝不包含 base64 data URL
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span_input = spans[0].attributes.get("input", "")
    assert "data:image/" not in span_input
    assert "[image]" in span_input


# 纯文本模型投影与超窗卸载:text-only 模型全转为带 attachment_id 的占位文本不发 image_url;视觉模型超出 MAX_INLINE_IMAGES 旧图降级占位
async def test_text_only_placeholder_and_max_inline_images_eviction(monkeypatch):
    import io
    from PIL import Image
    from server.attachments.store import AttachmentStore
    from server.settings import ModelConfig, ProviderConfig
    from server.tests.helpers import MemoryObjectStorage

    storage = MemoryObjectStorage()
    att_store_obj = AttachmentStore(storage)
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (0, 0, 0)).save(buf, format="PNG")
    png = buf.getvalue()
    refs = []
    for i in range(10):
        _, key = await att_store_obj.put_image(png, ext="png", attachment_id=f"img-{i}")
        refs.append({"id": f"img-{i}", "storage_key": key, "media_type": "image/png", "width": 16, "height": 16})

    settings = Settings(
        api_key="sk-test",
        base_url=None,
        model="deepseek",
        default_model="deepseek",
        input_modalities=("text",),
        providers={"p": ProviderConfig("p", "sk-test", None)},
        models={
            "deepseek": ModelConfig("deepseek", "p", "deepseek", input_modalities=("text",)),
            "vision": ModelConfig("vision", "p", "vision", input_modalities=("text", "image")),
        },
        workspace_root="/tmp",
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )
    client = OpenAIClient(settings, attachment_store=att_store_obj)
    captured = {}

    async def create(**kw):
        captured["messages"] = kw["messages"]
        return FakeStream([_text_chunk("ok", "stop")])

    monkeypatch.setattr(client._client.chat.completions, "create", create)

    # 1) 纯文本模型:占位文本包含 attachment_id,不含任何 image_url
    msgs_text = [{"role": "user", "content": "", "attachments": [refs[0]]}]
    _ = [e async for e in client.stream(msgs_text, [])]
    assert isinstance(captured["messages"][0]["content"], str)
    assert "img-0" in captured["messages"][0]["content"]
    assert "image_url" not in str(captured["messages"])

    # 2) 视觉模型:10 张历史图仅保留最新 8 张为 image_url,最老 2 张降级为 [Image omitted: id=...]
    vision_bound = client.for_model("vision")
    msgs_many = [{"role": "user", "content": f"m{i}", "attachments": [refs[i]]} for i in range(10)]
    _ = [e async for e in vision_bound.stream(msgs_many, [])]
    wire = captured["messages"]
    assert any("Image omitted: id=img-0" in str(p) for p in wire[0]["content"])
    assert any("Image omitted: id=img-1" in str(p) for p in wire[1]["content"])
    for idx in range(2, 10):
        assert any(p.get("type") == "image_url" for p in wire[idx]["content"])


# 压缩估算:含图片附件的消息按每张图计入固定估算 token,摘要序列化保留附件引用 ID
def test_compaction_accounts_for_image_attachments():
    from server.agent.compaction import IMAGE_TOKEN_ESTIMATE, estimate_message, serialize_conversation

    plain = {"role": "user", "content": "hi"}
    with_two = {
        "role": "user",
        "content": "hi",
        "attachments": [
            {"id": "a1", "storage_key": "agent/attachments/a1.png", "media_type": "image/png", "width": 100, "height": 100},
            {"id": "a2", "storage_key": "agent/attachments/a2.png", "media_type": "image/png", "width": 100, "height": 100},
        ],
    }
    assert estimate_message(with_two) == estimate_message(plain) + 2 * IMAGE_TOKEN_ESTIMATE
    summary_text = serialize_conversation([{"role": "user", "content": "", "attachments": with_two["attachments"]}])
    assert "a1" in summary_text and "a2" in summary_text
