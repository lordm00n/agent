"""api 层测试:POST /api/v1/chat 的 SSE 响应,经 ASGITransport 直连,不起真实端口。"""

import json

import httpx
import pytest

from server.api.app import create_app
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta


@pytest.fixture(autouse=True)
def _fake_api_key(monkeypatch):
    """create_app 会加载 settings;测试没有真实 key,给个假的。"""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")


class FakeLLM:
    """按脚本回放的假模型,同 test_loop。"""

    def __init__(self, turns):
        self._turns = list(turns)

    async def stream(self, messages, tools):
        for event in self._turns.pop(0):
            yield event


async def _post(llm, body):
    app = create_app(llm=llm)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post("/api/v1/chat", json=body)


def _parse_sse(text) -> list[dict]:
    """把 SSE 文本解析回事件 dict 列表。"""
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


# 基本路径:纯文本回复 —— 200、SSE content-type、事件顺序 text_delta → done
async def test_chat_streams_sse():
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    resp = await _post(llm, {"messages": [{"role": "user", "content": "hello"}]})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(resp.text)
    assert events[0] == {"type": "text_delta", "content": "hi"}
    assert events[-1]["type"] == "done"
    assert events[-1]["messages"][0]["role"] == "user"


# 工具回合:tool_start / tool_end 事件也按顺序出现在 SSE 流里
async def test_chat_streams_tool_events():
    llm = FakeLLM(
        [
            [ToolCallDelta(index=0, id="c1", name="get_current_time", args_fragment=""), Finish(reason="tool_calls")],
            [TextDelta("done"), Finish(reason="stop")],
        ]
    )
    resp = await _post(llm, {"messages": [{"role": "user", "content": "time?"}]})
    kinds = [e["type"] for e in _parse_sse(resp.text)]
    assert kinds == ["tool_start", "tool_end", "text_delta", "done"]


# 请求体缺 messages 字段:pydantic 校验拒绝,返回 422(还没碰 LLM)
async def test_chat_rejects_missing_messages():
    resp = await _post(FakeLLM([[Finish(reason="stop")]]), {})
    assert resp.status_code == 422


# 请求体里 messages 不是列表:同样 422
async def test_chat_rejects_bad_messages_type():
    resp = await _post(FakeLLM([[Finish(reason="stop")]]), {"messages": "not-a-list"})
    assert resp.status_code == 422
