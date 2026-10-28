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
)


class FakeStream:
    """模拟 AsyncStream:直接喂预先构造的 chunk 列表。"""

    def __init__(self, chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for c in self._chunks:
            yield c


def _chunk(delta, finish_reason=None):
    """构造一个 chat.completions 流式 chunk(choices 只取一个)。"""
    return NS(choices=[NS(delta=delta, finish_reason=finish_reason)])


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
