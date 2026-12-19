"""llm 模块:openai SDK 封装,把 SDK chunk 翻译成统一流事件。"""

from types import SimpleNamespace as NS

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

    async def __aiter__(self):
        for c in self._chunks:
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
