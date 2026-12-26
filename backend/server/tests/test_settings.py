"""settings 模块:环境变量 / .env 配置加载。"""

import os

import pytest

from server.settings import CompactionProfile, Settings, load_settings


def _required_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("JWT_SECRET", "jwt-test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")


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
        sandbox_local_simulation=True,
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


# 模型档案:模型级 reserve 覆盖默认值,keep 未覆盖时用 defaults
def test_load_settings_compaction_profile_merges_defaults(monkeypatch, tmp_path):
    _required_env(monkeypatch)
    profile = tmp_path / "profiles.toml"
    profile.write_text(
        '[defaults]\nreserve_tokens = 100\nkeep_recent_tokens = 200\n'
        '[models."test-model"]\ncontext_window = 1000\nreserve_tokens = 30\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setenv("MODEL_PROFILES_PATH", str(profile))
    assert load_settings().compaction_profile == CompactionProfile(1000, 30, 200)


# 未知模型不在档案中:不猜窗口,profile 为 None(压缩关闭),其余配置照常加载
def test_load_settings_unknown_model_has_no_profile(monkeypatch, tmp_path):
    _required_env(monkeypatch)
    profile = tmp_path / "profiles.toml"
    profile.write_text('[models."other"]\ncontext_window = 1000\n', encoding="utf-8")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setenv("MODEL_PROFILES_PATH", str(profile))
    assert load_settings().compaction_profile is None


# 档案文件缺失或 TOML 非法:profile 为 None,服务不因压缩配置启动失败
def test_load_settings_bad_profile_file_has_no_profile(monkeypatch, tmp_path):
    _required_env(monkeypatch)
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("MODEL_PROFILES_PATH", str(tmp_path / "missing.toml"))
    assert load_settings().compaction_profile is None
    bad = tmp_path / "bad.toml"
    bad.write_text("not = [valid", encoding="utf-8")
    monkeypatch.setenv("MODEL_PROFILES_PATH", str(bad))
    assert load_settings().compaction_profile is None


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


# S3 对象存储配置:默认留空不硬编码真实 bucket/域名,设置环境变量后原样读取
def test_load_settings_s3_config(monkeypatch):
    _required_env(monkeypatch)
    s_default = load_settings()
    assert s_default.s3_endpoint_url == ""
    assert s_default.s3_region == ""
    assert s_default.s3_access_key == ""
    assert s_default.s3_secret_key == ""
    assert s_default.s3_bucket == ""
    assert s_default.s3_prefix == "agent/"

    monkeypatch.setenv("S3_ENDPOINT_URL", "https://s3.cn-south-1.qiniucs.com")
    monkeypatch.setenv("S3_REGION", "cn-south-1")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak-test")
    monkeypatch.setenv("S3_SECRET_KEY", "sk-test")
    monkeypatch.setenv("S3_BUCKET", "test-bucket")
    monkeypatch.setenv("S3_PREFIX", "custom/")
    s = load_settings()
    assert s.s3_endpoint_url == "https://s3.cn-south-1.qiniucs.com"
    assert s.s3_region == "cn-south-1"
    assert s.s3_access_key == "ak-test"
    assert s.s3_secret_key == "sk-test"
    assert s.s3_bucket == "test-bucket"
    assert s.s3_prefix == "custom/"


# A2A 编排配置:默认 a2a_base_url 为空(解析为 server_host:server_port),a2a_max_depth 默认 3 且拒绝非正数
def test_load_settings_a2a_config(monkeypatch):
    _required_env(monkeypatch)
    monkeypatch.delenv("A2A_BASE_URL", raising=False)
    monkeypatch.delenv("A2A_MAX_DEPTH", raising=False)
    s = load_settings()
    assert s.a2a_base_url == ""
    assert s.resolved_a2a_base_url == "http://127.0.0.1:8000"
    assert s.a2a_max_depth == 3

    monkeypatch.setenv("A2A_BASE_URL", "http://agent-svc:9000/")
    monkeypatch.setenv("A2A_MAX_DEPTH", "5")
    s2 = load_settings()
    assert s2.resolved_a2a_base_url == "http://agent-svc:9000"
    assert s2.a2a_max_depth == 5

    monkeypatch.setenv("A2A_MAX_DEPTH", "0")
    with pytest.raises(ValueError, match="A2A_MAX_DEPTH"):
        load_settings()


# Tavily Web Search Key:默认留空(不注册 web_search),设置后去除首尾空白原样读取
def test_load_settings_tavily_api_key(monkeypatch):
    _required_env(monkeypatch)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    assert load_settings().tavily_api_key == ""

    monkeypatch.setenv("TAVILY_API_KEY", "  tvly-dev-secret  ")
    assert load_settings().tavily_api_key == "tvly-dev-secret"


