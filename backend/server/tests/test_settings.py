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


# 正常路径:全部环境变量都提供时,原样读取
# (base_url 为空表示走 OpenAI 官方默认地址)
def test_load_settings_reads_env_vars(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://opencode.ai/zen/v1")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5-nano")
    monkeypatch.setenv("WORKSPACE_ROOT", "/tmp/ws")
    monkeypatch.setenv("DATABASE_URL", "mysql+asyncmy://u:p@localhost/agent")
    monkeypatch.setenv("JWT_SECRET", "jwt-test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    s = load_settings()
    assert s == Settings(
        api_key="sk-test",
        base_url="https://opencode.ai/zen/v1",
        model="gpt-5-nano",
        workspace_root="/tmp/ws",
        database_url="mysql+asyncmy://u:p@localhost/agent",
        jwt_secret="jwt-test",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
    )


# 可选项缺省:base_url=None(走官方地址)、model 用默认、workspace 用 cwd
# DATABASE_URL 是必填项,缺了必须启动即报错
# (缺 OPENAI_API_KEY 的报错在下一个测试覆盖)
def test_load_settings_defaults(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("JWT_SECRET", "jwt-test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.delenv("WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("TOKEN_TTL_SECS", raising=False)
    s = load_settings()
    assert s.base_url is None
    assert s.model == "gpt-4o-mini"
    assert s.workspace_root == os.getcwd()
    assert s.token_ttl_secs == 7200


# 缺必填项必须立刻报错,而不是等到第一次用到时才神秘失败
@pytest.mark.parametrize("missing", ["OPENAI_API_KEY", "DATABASE_URL", "JWT_SECRET", "REDIS_URL"])
def test_load_settings_missing_required_raises(monkeypatch, missing):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("JWT_SECRET", "jwt-test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.delenv(missing, raising=False)
    try:
        load_settings()
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert missing in str(e)
