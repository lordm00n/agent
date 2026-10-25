"""settings 模块:环境变量 / .env 配置加载。"""

import os

import pytest

from server.settings import Settings, load_settings


# 测试必须与本地 backend/.env 隔离:load_dotenv 会把 .env 的值注入
# os.environ,把 monkeypatch 删掉的变量重新填回来,导致断言失效。
# 这里统一禁用 dotenv 加载,测试只看 monkeypatch 设置的环境变量。
@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch):
    monkeypatch.setattr("server.settings.load_dotenv", lambda *a, **kw: False)


# 正常路径:三个环境变量都提供时,原样读取
# (base_url 为空表示走 OpenAI 官方默认地址)
def test_load_settings_reads_env_vars(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://opencode.ai/zen/v1")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5-nano")
    monkeypatch.setenv("WORKSPACE_ROOT", "/tmp/ws")
    s = load_settings()
    assert s == Settings(
        api_key="sk-test", base_url="https://opencode.ai/zen/v1", model="gpt-5-nano", workspace_root="/tmp/ws"
    )


# base_url 不设置时应为 None —— openai SDK 收到 None 时用官方地址
# model 不设置时使用默认值,免得本地开发必须配全三个变量
def test_load_settings_defaults(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    s = load_settings()
    assert s.base_url is None
    assert s.model == "gpt-4o-mini"
    assert s.workspace_root == os.getcwd()


# 缺 API key 必须立刻报错,而不是等到第一次调模型时才神秘失败
def test_load_settings_missing_key_raises(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    try:
        load_settings()
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "OPENAI_API_KEY" in str(e)
