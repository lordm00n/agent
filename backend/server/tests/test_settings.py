"""settings 模块:config.toml + ${ENV} 插值与校验。"""

import os
from pathlib import Path

import pytest

from server.settings import CompactionProfile, ModelConfig, ProviderConfig, Settings, load_settings


# 正常路径:完整 config.toml 配合环境变量插值,正确组装多 provider/模型与默认模型字段
def test_load_settings_full_toml(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "mysql+asyncmy://u:p@localhost/agent")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("JWT_SECRET", "jwt-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or")
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[server]
host = "0.0.0.0"
port = 9000
workspace_root = "/tmp/ws"

[database]
url = "${DATABASE_URL}"

[redis]
url = "${REDIS_URL}"

[auth]
jwt_secret = "${JWT_SECRET}"

[llm]
default_model = "fast"

[llm.compaction_defaults]
reserve_tokens = 100
keep_recent_tokens = 200

[llm.providers.openai]
base_url = "https://opencode.ai/zen/v1"
api_key = "${OPENAI_API_KEY}"

[llm.providers.openrouter]
base_url = "https://openrouter.ai/api/v1"
api_key = "${OPENROUTER_API_KEY}"

[llm.models.fast]
provider = "openai"
upstream_model = "gpt-5-nano"
context_window = 1000
reserve_tokens = 30

[llm.models."nvidia/nemotron:free"]
provider = "openrouter"
context_window = 1000000

[sandbox]
local_simulation = true
""",
        encoding="utf-8",
    )
    s = load_settings(cfg)
    assert s.api_key == "sk-openai"
    assert s.base_url == "https://opencode.ai/zen/v1"
    assert s.model == "gpt-5-nano"
    assert s.default_model == "fast"
    assert s.compaction_profile == CompactionProfile(1000, 30, 200)
    assert s.workspace_root == "/tmp/ws"
    assert s.server_host == "0.0.0.0"
    assert s.server_port == 9000
    assert s.providers == {
        "openai": ProviderConfig("openai", "sk-openai", "https://opencode.ai/zen/v1"),
        "openrouter": ProviderConfig("openrouter", "sk-or", "https://openrouter.ai/api/v1"),
    }
    assert s.models["nvidia/nemotron:free"] == ModelConfig(
        id="nvidia/nemotron:free",
        provider="openrouter",
        upstream_model="nvidia/nemotron:free",
        compaction_profile=CompactionProfile(1000000, 100, 200),
    )


# 缺省值:未写 server/s3/a2a/tools 及 base_url/context_window 时使用合理默认值,压缩关闭
def test_load_settings_defaults():
    s = load_settings()
    assert s.base_url is None
    assert s.model == "gpt-4o-mini"
    assert s.compaction_profile is None
    assert s.workspace_root == os.getcwd()
    assert s.token_ttl_secs == 7200
    assert s.server_host == "127.0.0.1"
    assert s.server_port == 8000
    assert s.db_pool_pre_ping is True
    assert s.db_pool_size == 5


# 环境变量插值:支持局部拼接、${VAR:-default} 缺省回退、$${ 字面量转义,且值含引号不会破坏 TOML
def test_env_interpolation_features(monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_VAR", "example.com")
    monkeypatch.setenv("TRICKY_SECRET", 'a"b\\c\nd')
    monkeypatch.delenv("OPT_VAR", raising=False)
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[database]
url = "${DATABASE_URL}"

[redis]
url = "${REDIS_URL}"

[auth]
jwt_secret = "${TRICKY_SECRET}"

[llm]
default_model = "m"
[llm.providers.p]
base_url = "https://${HOST_VAR}/v1"
api_key = "$${LITERAL}"
[llm.models.m]
provider = "p"

[sandbox]
local_simulation = true

[tools.tavily]
api_key = "${OPT_VAR:-fallback-key}"
""",
        encoding="utf-8",
    )
    s = load_settings(cfg)
    assert s.jwt_secret == 'a"b\\c\nd'
    assert s.base_url == "https://example.com/v1"
    assert s.api_key == "${LITERAL}"
    assert s.tavily_api_key == "fallback-key"


# 必填环境变量未设置或为空:启动立即报错并指明配置路径与变量名(Fail-Fast)
@pytest.mark.parametrize("missing", ["OPENAI_API_KEY", "DATABASE_URL", "JWT_SECRET", "REDIS_URL"])
def test_missing_required_env_var_raises(monkeypatch, missing):
    monkeypatch.delenv(missing, raising=False)
    with pytest.raises(ValueError, match=missing):
        load_settings()

    monkeypatch.setenv(missing, "")
    with pytest.raises(ValueError, match=missing):
        load_settings()


# 配置文件不存在或 TOML 语法非法:直接抛 ValueError 阻止启动
def test_missing_or_invalid_toml_raises(tmp_path):
    with pytest.raises(ValueError, match="Config file not found"):
        load_settings(tmp_path / "missing.toml")

    bad = tmp_path / "bad.toml"
    bad.write_text("not = [valid", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid TOML"):
        load_settings(bad)


# 拼错配置键(未知 key):启动直接报错,防止 typo 悄悄失效
def test_unknown_config_key_raises(patch_config):
    patch_config({"server": {"prot": 8080}})
    with pytest.raises(ValueError, match="prot"):
        load_settings()


# 模型引用不存在的 provider 或 default_model 未在 models 中声明:启动即报错
def test_invalid_llm_references_raise(patch_config):
    patch_config({"llm": {"default_model": "nonexistent"}})
    with pytest.raises(ValueError, match="default_model"):
        load_settings()

    patch_config({"llm": {"default_model": "gpt-4o-mini", "models": {"gpt-4o-mini": {"provider": "ghost"}}}})
    with pytest.raises(ValueError, match="ghost"):
        load_settings()


# 压缩档案校验:reserve_tokens >= context_window 或未写 context_window 却写 reserve_tokens 均报错
def test_invalid_compaction_profile_raises(patch_config):
    patch_config({"llm": {"models": {"gpt-4o-mini": {"provider": "openai", "context_window": 100, "reserve_tokens": 100}}}})
    with pytest.raises(ValueError, match="reserve_tokens"):
        load_settings()

    patch_config({"llm": {"models": {"gpt-4o-mini": {"provider": "openai", "context_window": None, "reserve_tokens": 100}}}})
    with pytest.raises(ValueError, match="context_window"):
        load_settings()


# S3 对象存储配置:默认留空不硬编码真实 bucket/域名,配置后原样读取并支持 ${VAR:-} 可选密钥
def test_load_settings_s3_config(monkeypatch, patch_config):
    s_default = load_settings()
    assert s_default.s3_endpoint_url == ""
    assert s_default.s3_region == ""
    assert s_default.s3_access_key == ""
    assert s_default.s3_secret_key == ""
    assert s_default.s3_bucket == ""
    assert s_default.s3_prefix == "agent/"

    monkeypatch.setenv("S3_ACCESS_KEY", "ak-test")
    monkeypatch.setenv("S3_SECRET_KEY", "sk-test")
    patch_config({
        "s3": {
            "endpoint_url": "https://s3.cn-south-1.qiniucs.com",
            "region": "cn-south-1",
            "access_key": "${S3_ACCESS_KEY:-}",
            "secret_key": "${S3_SECRET_KEY:-}",
            "bucket": "test-bucket",
            "prefix": "custom/",
        },
    })
    s = load_settings()
    assert s.s3_endpoint_url == "https://s3.cn-south-1.qiniucs.com"
    assert s.s3_region == "cn-south-1"
    assert s.s3_access_key == "ak-test"
    assert s.s3_secret_key == "sk-test"
    assert s.s3_bucket == "test-bucket"
    assert s.s3_prefix == "custom/"


# A2A 编排配置:默认 base_url 解析为 server_host:server_port,max_depth 默认 3 且拒绝非正数
def test_load_settings_a2a_config(patch_config):
    s = load_settings()
    assert s.a2a_base_url == ""
    assert s.resolved_a2a_base_url == "http://127.0.0.1:8000"
    assert s.a2a_max_depth == 3

    patch_config({"a2a": {"base_url": "http://agent-svc:9000/", "max_depth": 5}})
    s2 = load_settings()
    assert s2.resolved_a2a_base_url == "http://agent-svc:9000"
    assert s2.a2a_max_depth == 5

    patch_config({"a2a": {"max_depth": 0}})
    with pytest.raises(ValueError, match="a2a.max_depth"):
        load_settings()


# Tavily Web Search Key:默认留空(不注册 web_search),设置后去除首尾空白原样读取
def test_load_settings_tavily_api_key(monkeypatch, patch_config):
    patch_config({"tools": {"tavily": {"api_key": "${TAVILY_API_KEY:-}"}}})
    assert load_settings().tavily_api_key == ""

    monkeypatch.setenv("TAVILY_API_KEY", "  tvly-dev-secret  ")
    assert load_settings().tavily_api_key == "tvly-dev-secret"


# 遥测 [telemetry] 配置:缺省关闭且具合理默认值,完整配置与环境变量插值正确解析,非法枚举/阈值报错
def test_load_settings_telemetry_config(monkeypatch, patch_config):
    s = load_settings()
    assert s.telemetry.enabled is False
    assert s.telemetry.otlp_endpoint == ""
    assert s.telemetry.project_name == "agent"
    assert s.telemetry.environment == "dev"
    assert s.telemetry.service_name == "agent-backend"
    assert s.telemetry.service_namespace == "agent"
    assert s.telemetry.attribute_mode == "opik"
    assert s.telemetry.capture_content is True
    assert s.telemetry.max_attr_chars == 32768
    assert s.telemetry.export_batch_size == 128
    assert s.telemetry.a2a_trust_incoming_trace is True

    monkeypatch.setenv("OPIK_OTLP_ENDPOINT", "https://www.comet.com/opik/api/v1/private/otel/v1/traces")
    monkeypatch.setenv("OPIK_API_KEY", "opik-secret-key")
    monkeypatch.setenv("OPIK_WORKSPACE", "my-ws")
    patch_config({
        "telemetry": {
            "enabled": True,
            "otlp_endpoint": "${OPIK_OTLP_ENDPOINT}",
            "api_key": "${OPIK_API_KEY}",
            "workspace": "${OPIK_WORKSPACE}",
            "project_name": "superagent",
            "environment": "prod",
            "service_name": "agent-api",
            "service_namespace": "dsh",
            "service_version": "1.2.3",
            "attribute_mode": "otel",
            "capture_content": False,
            "max_attr_chars": 4096,
            "export_batch_size": 64,
            "a2a_trust_incoming_trace": False,
        }
    })
    s2 = load_settings()
    assert s2.telemetry.enabled is True
    assert s2.telemetry.otlp_endpoint == "https://www.comet.com/opik/api/v1/private/otel/v1/traces"
    assert s2.telemetry.api_key == "opik-secret-key"
    assert s2.telemetry.workspace == "my-ws"
    assert s2.telemetry.project_name == "superagent"
    assert s2.telemetry.environment == "prod"
    assert s2.telemetry.service_name == "agent-api"
    assert s2.telemetry.service_namespace == "dsh"
    assert s2.telemetry.service_version == "1.2.3"
    assert s2.telemetry.attribute_mode == "otel"
    assert s2.telemetry.capture_content is False
    assert s2.telemetry.max_attr_chars == 4096
    assert s2.telemetry.export_batch_size == 64
    assert s2.telemetry.a2a_trust_incoming_trace is False

    patch_config({"telemetry": {"attribute_mode": "invalid"}})
    with pytest.raises(ValueError, match="telemetry.attribute_mode"):
        load_settings()

    patch_config({"telemetry": {"attribute_mode": "opik", "max_attr_chars": 10}})
    with pytest.raises(ValueError, match="telemetry.max_attr_chars"):
        load_settings()

    patch_config({"telemetry": {"max_attr_chars": 1024, "export_batch_size": 0}})
    with pytest.raises(ValueError, match="telemetry.export_batch_size"):
        load_settings()


# 仓库自带的 config.example.toml 模板本身必须能配合 4 个必填环境变量直接通过加载校验
def test_config_example_toml_is_valid():
    example = Path(__file__).resolve().parents[2] / "config.example.toml"
    s = load_settings(example)
    assert s.model == "gpt-4o-mini"
    assert s.compaction_profile == CompactionProfile(128000, 16384, 20000)
    assert s.open_sandbox_domain == "localhost:8080"
    assert s.tavily_api_key == ""
    assert s.telemetry.enabled is False


# 多模态配置:input_modalities 缺省 ("text",),合法组合 ["text", "image"] 与 vision_model 正确解析,非法模态或纯文本 vision_model 启动即报错
def test_llm_input_modalities_and_vision_model_validation(patch_config):
    # 缺省仅有 text 模态,无 vision_model
    s_default = load_settings()
    assert s_default.models["gpt-4o-mini"].input_modalities == ("text",)
    assert s_default.vision_model == ""

    # 声明支持 image 与有效 vision_model
    patch_config({
        "llm": {
            "default_model": "deepseek-reasoner",
            "vision_model": "gpt-4o-mini",
            "models": {
                "gpt-4o-mini": {"provider": "openai", "input_modalities": ["text", "image"]},
                "deepseek-reasoner": {"provider": "openai"},
            },
        },
    })
    s = load_settings()
    assert s.models["gpt-4o-mini"].input_modalities == ("text", "image")
    assert s.models["deepseek-reasoner"].input_modalities == ("text",)
    assert s.vision_model == "gpt-4o-mini"

    # vision_model 指向不含 image 模态的模型 → 启动即报错
    patch_config({"llm": {"vision_model": "deepseek-reasoner"}})
    with pytest.raises(ValueError, match="vision_model"):
        load_settings()

    # vision_model 指向不存在的模型 → 启动即报错
    patch_config({"llm": {"vision_model": "missing-vision"}})
    with pytest.raises(ValueError, match="vision_model"):
        load_settings()

    # input_modalities 含未知模态或缺失 text → 启动即报错
    patch_config({
        "llm": {
            "vision_model": None,
            "models": {"gpt-4o-mini": {"provider": "openai", "input_modalities": ["text", "audio"]}},
        },
    })
    with pytest.raises(ValueError, match="input_modalities"):
        load_settings()

    patch_config({
        "llm": {
            "models": {"gpt-4o-mini": {"provider": "openai", "input_modalities": ["image"]}},
        },
    })
    with pytest.raises(ValueError, match="input_modalities"):
        load_settings()


# supports_tools=false 模型允许作 vision_model 兜底,但不能作 default_model(启动 fail-fast)
def test_supports_tools_validation_for_default_and_vision_model(patch_config):
    patch_config({
        "llm": {
            "default_model": "gpt-4o-mini",
            "vision_model": "vl-only",
            "models": {
                "gpt-4o-mini": {"provider": "openai"},
                "vl-only": {
                    "provider": "openai",
                    "input_modalities": ["text", "image"],
                    "supports_tools": False,
                },
            },
        },
    })
    s = load_settings()
    assert s.models["gpt-4o-mini"].supports_tools is True
    assert s.models["vl-only"].supports_tools is False
    assert s.vision_model == "vl-only"

    patch_config({"llm": {"default_model": "vl-only"}})
    with pytest.raises(ValueError, match="supports_tools"):
        load_settings()
