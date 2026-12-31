"""模型列表接口与按轮次切换模型:GET /api/v1/models、POST runs 指定/切换模型、非法模型拒收、多 provider 客户端复用。"""

from unittest.mock import AsyncMock

import httpx
import pytest

from server.api.app import create_app
from server.db import agents as agent_store
from server.llm.openai_client import Finish, OpenAIClient, TextDelta
from server.settings import load_settings
from server.tests.helpers import auth_bypass


class _MultiModelFakeLLM:
    """记录每次调用选中的 model_id 与上下文,用于断言按轮次路由到正确模型。"""

    def __init__(self, chosen: list[str]):
        self._chosen = chosen
        self._bound = "default"

    def for_model(self, model_id: str):
        clone = _MultiModelFakeLLM(self._chosen)
        clone._bound = model_id
        return clone

    async def stream(self, messages, tools):
        self._chosen.append(self._bound)
        yield TextDelta(content=f"from:{self._bound}")
        yield Finish(reason="stop")


# GET /api/v1/models:未登录 401;登录后返回安全元信息,严禁泄露 api_key 或 base_url
async def test_list_models_requires_auth_and_hides_secrets(session_factory, monkeypatch, patch_config):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-secret-or")
    patch_config({
        "llm": {
            "default_model": "Xing4.1-Preview",
            "providers": {
                "openai": None,
                "teleai": {"base_url": "https://api-maas.teleai.com.cn/v1", "api_key": "${OPENAI_API_KEY}"},
                "openrouter": {"base_url": "https://openrouter.ai/api/v1", "api_key": "${OPENROUTER_API_KEY}"},
            },
            "models": {
                "gpt-4o-mini": None,
                "Xing4.1-Preview": {"provider": "teleai", "context_window": 1000000, "input_modalities": ["text", "image"]},
                "fast": {"provider": "openrouter", "upstream_model": "nvidia/nemotron:free", "context_window": 128000},
            },
            "vision_model": "Xing4.1-Preview",
        },
    })
    app = create_app(session_factory=session_factory, llm=_MultiModelFakeLLM([]))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anon:
        assert (await anon.get("/api/v1/models")).status_code == 401

    await auth_bypass(app, session_factory)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/models")
        assert resp.status_code == 200
        body = resp.json()
        assert body["default_model"] == "Xing4.1-Preview"
        assert body["vision_model"] == "Xing4.1-Preview"
        assert body["models"] == [
            {
                "id": "Xing4.1-Preview",
                "provider": "teleai",
                "context_window": 1000000,
                "is_default": True,
                "input_modalities": ["text", "image"],
            },
            {
                "id": "fast",
                "provider": "openrouter",
                "context_window": 128000,
                "is_default": False,
                "input_modalities": ["text"],
            },
        ]
        assert "sk-secret-or" not in resp.text and "sk-test" not in resp.text and "teleai.com.cn" not in resp.text


# 按轮次选模型与切换模型:首轮指定模型 A,次轮切到模型 B,会话列表与详情均回显最新所选模型
async def test_run_selects_and_switches_model_per_turn(session_factory, monkeypatch, patch_config):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    patch_config({
        "llm": {
            "default_model": "m-default",
            "providers": {
                "p1": {"api_key": "${OPENAI_API_KEY}"},
                "p2": {"api_key": "${OPENROUTER_API_KEY}"},
            },
            "models": {
                "m-default": {"provider": "p1", "context_window": 100000},
                "m-alt": {"provider": "p2", "context_window": 200000},
            },
        },
    })
    chosen: list[str] = []
    app = create_app(session_factory=session_factory, llm=_MultiModelFakeLLM(chosen))
    await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, "bot")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "hi", "model": "m-alt"})
        assert r1.status_code == 200
        sid = r1.headers["x-session-id"]
        assert chosen == ["m-alt"]

        detail1 = (await client.get(f"/api/v1/sessions/{sid}")).json()
        assert detail1["model"] == "m-alt"

        r2 = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"session_id": sid, "content": "switch", "model": "m-default"},
        )
        assert r2.status_code == 200
        assert chosen == ["m-alt", "m-default"]

        sessions = (await client.get("/api/v1/sessions")).json()
        assert sessions[0]["model"] == "m-default"
        detail2 = (await client.get(f"/api/v1/sessions/{sid}")).json()
        assert detail2["model"] == "m-default"


# 提交未知模型 ID:立即返 400 明确提示,不建幽灵会话
async def test_unknown_model_returns_400_without_creating_session(session_factory):
    app = create_app(session_factory=session_factory, llm=_MultiModelFakeLLM([]))
    await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, "bot")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "hi", "model": "no-such-model"})
        assert resp.status_code == 400
        assert "no-such-model" in resp.json()["detail"]
        assert (await client.get("/api/v1/sessions")).json() == []


# OpenAIClient 多 provider 复用:同一 provider 共享连接池,不同 provider 各自建池且 aclose 全数关闭
async def test_openai_client_caches_provider_clients_and_closes_all(monkeypatch, patch_config):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    patch_config({
        "llm": {
            "default_model": "m1",
            "providers": {
                "p1": {"base_url": "https://p1.example/v1", "api_key": "${OPENAI_API_KEY}"},
                "p2": {"base_url": "https://p2.example/v1", "api_key": "${OPENROUTER_API_KEY}"},
            },
            "models": {
                "m1": {"provider": "p1"},
                "m2": {"provider": "p2", "upstream_model": "upstream-m2"},
                "m3": {"provider": "p2", "upstream_model": "upstream-m3"},
            },
        },
    })
    created: list[tuple[dict, AsyncMock]] = []

    def fake_async_openai(**kw):
        mock = AsyncMock()
        created.append((kw, mock))
        return mock

    monkeypatch.setattr("server.llm.openai_client.AsyncOpenAI", fake_async_openai)
    client = OpenAIClient(load_settings())
    assert len(created) == 1
    b2 = client.for_model("m2")
    b3 = client.for_model("m3")
    # m2 和 m3 共用 p2,总共只创建 2 个 AsyncOpenAI 实例
    assert len(created) == 2
    assert created[1][0] == {"api_key": "sk-or", "base_url": "https://p2.example/v1"}
    assert b2._upstream_model == "upstream-m2"
    assert b3._upstream_model == "upstream-m3"
    await client.aclose()
    for _, mock in created:
        mock.close.assert_awaited_once()


# supports_tools=false 模型:对 GET /api/v1/models 隐藏(不混入主模型下拉),POST /runs 显式指定返 400,但 vision_model 仍照常返回
async def test_non_tool_model_hidden_from_list_and_rejected_for_chat_run(session_factory, patch_config):
    patch_config({
        "llm": {
            "default_model": "main-text",
            "vision_model": "vl-only",
            "models": {
                "gpt-4o-mini": None,
                "main-text": {"provider": "openai", "context_window": 128000},
                "vl-only": {
                    "provider": "openai",
                    "input_modalities": ["text", "image"],
                    "supports_tools": False,
                },
            },
        },
    })
    app = create_app(session_factory=session_factory, llm=_MultiModelFakeLLM([]))
    await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, "bot")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/api/v1/models")
        assert res.status_code == 200
        body = res.json()
        assert body["default_model"] == "main-text"
        assert body["vision_model"] == "vl-only"
        assert [m["id"] for m in body["models"]] == ["main-text"]

        bad = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "hi", "model": "vl-only"})
        assert bad.status_code == 400
        assert "vl-only" in bad.json()["detail"]
