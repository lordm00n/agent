"""Configuration from config.toml with ${ENV} interpolation (backed by os.environ / .env)."""

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from dotenv import load_dotenv

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TOKEN_TTL_SECS = 7200
DEFAULT_COMPACTION_RESERVE_TOKENS = 16384
DEFAULT_COMPACTION_KEEP_RECENT_TOKENS = 20000
DEFAULT_MYSQL_POOL_OPTIONS: dict[str, int | bool] = {
    "pool_pre_ping": True,
    "pool_recycle": 1800,
    "pool_size": 5,
    "max_overflow": 10,
}

_ENV_REF_RE = re.compile(r"\$\$\{|\$\{([^}]*)\}")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_TOP_SECTIONS = frozenset({"server", "database", "redis", "auth", "llm", "sandbox", "s3", "a2a", "tools", "telemetry"})
_SERVER_KEYS = frozenset({"host", "port", "enable_local_mode", "workspace_root"})
_DATABASE_KEYS = frozenset({"url", "pool_pre_ping", "pool_recycle", "pool_size", "max_overflow"})
_REDIS_KEYS = frozenset({"url"})
_AUTH_KEYS = frozenset({"jwt_secret", "token_ttl_secs"})
_LLM_KEYS = frozenset({"default_model", "vision_model", "compaction_defaults", "providers", "models"})
_COMPACTION_DEFAULT_KEYS = frozenset({"reserve_tokens", "keep_recent_tokens"})
_PROVIDER_KEYS = frozenset({"base_url", "api_key"})
_MODEL_KEYS = frozenset({
    "provider", "upstream_model", "context_window", "reserve_tokens", "keep_recent_tokens",
    "input_modalities", "supports_tools",
})
_ALLOWED_MODALITIES = frozenset({"text", "image"})
_SANDBOX_KEYS = frozenset({
    "local_simulation", "domain", "api_key", "image", "host_root",
    "workspace_root", "idle_timeout_seconds", "handle_cache_size", "handle_idle_seconds",
})
_S3_KEYS = frozenset({"endpoint_url", "region", "bucket", "prefix", "access_key", "secret_key"})
_A2A_KEYS = frozenset({"base_url", "max_depth"})
_TOOLS_KEYS = frozenset({"tavily"})
_TAVILY_KEYS = frozenset({"api_key"})
_TELEMETRY_KEYS = frozenset({
    "enabled", "otlp_endpoint", "api_key", "workspace", "project_name", "environment",
    "service_name", "service_namespace", "service_version", "attribute_mode",
    "capture_content", "max_attr_chars", "export_batch_size", "a2a_trust_incoming_trace",
})


@dataclass(frozen=True)
class CompactionProfile:
    """单个模型的上下文压缩档案:窗口上限与预留/保留量。"""

    context_window: int
    reserve_tokens: int
    keep_recent_tokens: int


@dataclass(frozen=True)
class ProviderConfig:
    """单个 OpenAI 兼容模型提供商的连接配置。"""

    id: str
    api_key: str
    base_url: str | None = None


@dataclass(frozen=True)
class ModelConfig:
    """单个模型的声明及其压缩档案与输入/工具能力。"""

    id: str
    provider: str
    upstream_model: str
    compaction_profile: CompactionProfile | None = None
    input_modalities: tuple[str, ...] = ("text",)
    supports_tools: bool = True

    @property
    def supports_image(self) -> bool:
        return "image" in self.input_modalities


@dataclass(frozen=True)
class TelemetryConfig:
    """OpenTelemetry / Opik 导出配置;默认关闭(no-op)。"""

    enabled: bool = False
    otlp_endpoint: str = ""
    api_key: str = ""
    workspace: str = ""
    project_name: str = "agent"
    environment: str = "dev"
    service_name: str = "agent-backend"
    service_namespace: str = "agent"
    service_version: str = ""
    attribute_mode: str = "opik"
    capture_content: bool = True
    max_attr_chars: int = 32768
    export_batch_size: int = 128
    a2a_trust_incoming_trace: bool = True

    def __post_init__(self):
        if self.attribute_mode not in ("opik", "otel"):
            raise ValueError("telemetry.attribute_mode must be 'opik' or 'otel'")
        if self.max_attr_chars < 64:
            raise ValueError("telemetry.max_attr_chars must be >= 64")
        if self.export_batch_size < 1:
            raise ValueError("telemetry.export_batch_size must be >= 1")


@dataclass(frozen=True)
class Settings:
    api_key: str
    base_url: str | None
    model: str
    workspace_root: str
    database_url: str
    jwt_secret: str
    redis_url: str
    token_ttl_secs: int
    compaction_profile: CompactionProfile | None = None
    # 多模型配置表(当前运行时先从 default_model 解析 api_key/base_url/model/compaction_profile)
    default_model: str = ""
    vision_model: str = ""
    input_modalities: tuple[str, ...] = ("text",)
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    models: dict[str, ModelConfig] = field(default_factory=dict)
    # MySQL 连接池(每进程一池)
    db_pool_pre_ping: bool = True
    db_pool_recycle: int = 1800
    db_pool_size: int = 5
    db_max_overflow: int = 10
    # OpenSandbox:session 沙箱连接与固定镜像(见 opensandbox-skills spec §7)
    # 沙箱模拟和直接访问本机项目的 Local 模式分别显式开启。
    sandbox_local_simulation: bool = False
    local_mode_enabled: bool = False
    open_sandbox_domain: str = ""
    open_sandbox_api_key: str = ""
    sandbox_image: str = "python:3.13-slim"  # 须带 python3(codemode)且有 bash/find(既有工具)
    sandbox_host_root: str = "/data/opensandbox"
    sandbox_workspace_root: str = "/workspace"
    sandbox_idle_timeout_seconds: int = 1800
    sandbox_handle_cache_size: int = 128
    sandbox_handle_idle_seconds: int = 300
    # S3 兼容对象存储(私有空间):AK/SK 只在后端,走 SigV4 鉴权
    s3_endpoint_url: str = ""
    s3_region: str = ""
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_bucket: str = ""
    s3_prefix: str = "agent/"
    server_host: str = "127.0.0.1"
    server_port: int = 8000
    a2a_base_url: str = ""
    a2a_max_depth: int = 3
    tavily_api_key: str = ""
    web_blocked_urls: tuple[str, ...] = ()
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)

    @property
    def resolved_a2a_base_url(self) -> str:
        return (self.a2a_base_url.strip() or f"http://{self.server_host}:{self.server_port}").rstrip("/")

    @property
    def mysql_pool_options(self) -> dict[str, int | bool]:
        return {
            "pool_pre_ping": self.db_pool_pre_ping,
            "pool_recycle": self.db_pool_recycle,
            "pool_size": self.db_pool_size,
            "max_overflow": self.db_max_overflow,
        }

    def __post_init__(self):
        if not (1 <= self.server_port <= 65535):
            raise ValueError("server.port must be 1..65535")
        if self.default_model and self.models:
            dcfg = self.models.get(self.default_model)
            if dcfg is not None and not dcfg.supports_tools:
                raise ValueError(f"llm.default_model {self.default_model!r} must have supports_tools = true")
        if self.vision_model and self.models:
            vcfg = self.models.get(self.vision_model)
            if vcfg is None or not vcfg.supports_image:
                raise ValueError(
                    f"llm.vision_model {self.vision_model!r} must reference a model in [llm.models] with 'image' in input_modalities"
                )
        if self.token_ttl_secs <= 0:
            raise ValueError("auth.token_ttl_secs must be >= 1")
        if self.db_pool_recycle <= 0:
            raise ValueError("database.pool_recycle must be >= 1")
        if self.db_pool_size <= 0:
            raise ValueError("database.pool_size must be >= 1")
        if self.db_max_overflow < 0:
            raise ValueError("database.max_overflow must be >= 0")
        if self.a2a_max_depth <= 0:
            raise ValueError("a2a.max_depth must be >= 1")
        if self.sandbox_idle_timeout_seconds <= 0:
            raise ValueError("sandbox.idle_timeout_seconds must be >= 1")
        if self.sandbox_handle_cache_size <= 0:
            raise ValueError("sandbox.handle_cache_size must be >= 1")
        if self.sandbox_handle_idle_seconds <= 0:
            raise ValueError("sandbox.handle_idle_seconds must be >= 1")
        if self.sandbox_local_simulation:
            return
        if not self.open_sandbox_domain.strip():
            raise ValueError("请配置 sandbox.domain；仅在可信开发环境中可设 sandbox.local_simulation = true")
        # 路径属于 OpenSandbox 主机和容器,不能在 Agent 上 resolve、探测或建目录。
        for name, value in (
            ("sandbox.host_root", self.sandbox_host_root),
            ("sandbox.workspace_root", self.sandbox_workspace_root),
        ):
            path = PurePosixPath(value)
            if path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts or any(c in value for c in "\\:\x00"):
                raise ValueError(f"{name} 必须是非根的 POSIX 绝对路径，不能包含 ..、反斜杠、冒号或空字符")


def _expand_str(text: str, key_path: str) -> str:
    """在 TOML 解析后的字符串值中展开 ${VAR} / ${VAR:-default},并支持 $${ 转义。"""
    def replace(match: re.Match[str]) -> str:
        if match.group(0) == "$${":
            return "${"
        expr = match.group(1)
        if ":-" in expr:
            name, default = expr.split(":-", 1)
            has_default = True
        else:
            name, default, has_default = expr, "", False
        if not _ENV_NAME_RE.fullmatch(name):
            raise ValueError(f"{key_path} has invalid env var reference: {match.group(0)!r}")
        value = os.environ.get(name)
        if value:
            return value
        if has_default:
            return default
        raise ValueError(f"{key_path} references unset or empty env var {name}")

    return _ENV_REF_RE.sub(replace, text)


def _expand_tree(value: Any, path: str = "") -> Any:
    if isinstance(value, dict):
        return {k: _expand_tree(v, f"{path}.{k}" if path else str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_tree(v, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, str):
        return _expand_str(value, path)
    return value


def _check_table(value: Any, section: str, *, allowed: frozenset[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"[{section}] must be a table")
    if allowed is not None:
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(f"Unknown config key(s) in [{section}]: {', '.join(sorted(unknown))}")
    return value


def _table(
    parent: dict[str, Any],
    key: str,
    section: str,
    *,
    required: bool = False,
    allowed: frozenset[str] | None = None,
) -> dict[str, Any]:
    if key not in parent:
        if required:
            raise ValueError(f"Missing required section [{section}]")
        return {}
    return _check_table(parent[key], section, allowed=allowed)


def _req_str(table: dict[str, Any], key: str, path: str) -> str:
    value = table.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} must be a non-empty string")
    return value.strip()


def _opt_str(table: dict[str, Any], key: str, path: str, default: str = "") -> str:
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, str):
        raise ValueError(f"{path} must be a string")
    return value.strip()


def _opt_bool(table: dict[str, Any], key: str, path: str, default: bool = False) -> bool:
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, bool):
        raise ValueError(f"{path} must be a boolean")
    return value


def _opt_int(
    table: dict[str, Any],
    key: str,
    path: str,
    default: int,
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> int:
    if key not in table:
        return default
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{path} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        bounds = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{path} must be {bounds}")
    return value


def _parse_modalities(table: dict[str, Any], path: str) -> tuple[str, ...]:
    if "input_modalities" not in table:
        return ("text",)
    raw = table["input_modalities"]
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) for x in raw):
        raise ValueError(f"{path} must be a non-empty list of strings")
    cleaned = tuple(dict.fromkeys(x.strip().lower() for x in raw))
    invalid = [x for x in cleaned if x not in _ALLOWED_MODALITIES]
    if invalid or "text" not in cleaned:
        raise ValueError(f"{path} must contain 'text' and only allow 'text'/'image'")
    return cleaned


def _parse_llm(raw: dict[str, Any]) -> tuple[str, str, dict[str, ProviderConfig], dict[str, ModelConfig]]:
    llm = _table(raw, "llm", "llm", required=True, allowed=_LLM_KEYS)
    default_model = _req_str(llm, "default_model", "llm.default_model")
    vision_model = _opt_str(llm, "vision_model", "llm.vision_model")

    compaction = _table(llm, "compaction_defaults", "llm.compaction_defaults", allowed=_COMPACTION_DEFAULT_KEYS)
    default_reserve = _opt_int(
        compaction, "reserve_tokens", "llm.compaction_defaults.reserve_tokens", DEFAULT_COMPACTION_RESERVE_TOKENS,
    )
    default_keep = _opt_int(
        compaction, "keep_recent_tokens", "llm.compaction_defaults.keep_recent_tokens", DEFAULT_COMPACTION_KEEP_RECENT_TOKENS,
    )

    providers_raw = _table(llm, "providers", "llm.providers", required=True)
    if not providers_raw:
        raise ValueError("[llm.providers] must define at least one provider")
    providers: dict[str, ProviderConfig] = {}
    for pid, pdata in providers_raw.items():
        ptable = _check_table(pdata, f"llm.providers.{pid}", allowed=_PROVIDER_KEYS)
        providers[pid] = ProviderConfig(
            id=pid,
            api_key=_req_str(ptable, "api_key", f"llm.providers.{pid}.api_key"),
            base_url=_opt_str(ptable, "base_url", f"llm.providers.{pid}.base_url") or None,
        )

    models_raw = _table(llm, "models", "llm.models", required=True)
    if not models_raw:
        raise ValueError("[llm.models] must define at least one model")
    models: dict[str, ModelConfig] = {}
    for mid, mdata in models_raw.items():
        mtable = _check_table(mdata, f"llm.models.{mid}", allowed=_MODEL_KEYS)
        provider_id = _req_str(mtable, "provider", f"llm.models.{mid}.provider")
        if provider_id not in providers:
            raise ValueError(f"llm.models.{mid}.provider references unknown provider {provider_id!r}")
        upstream_model = _opt_str(mtable, "upstream_model", f"llm.models.{mid}.upstream_model") or mid
        modalities = _parse_modalities(mtable, f"llm.models.{mid}.input_modalities")
        supports_tools = _opt_bool(mtable, "supports_tools", f"llm.models.{mid}.supports_tools", True)
        if "context_window" in mtable:
            context_window = _opt_int(mtable, "context_window", f"llm.models.{mid}.context_window", 0, minimum=1)
            reserve = _opt_int(mtable, "reserve_tokens", f"llm.models.{mid}.reserve_tokens", default_reserve, minimum=1)
            keep = _opt_int(mtable, "keep_recent_tokens", f"llm.models.{mid}.keep_recent_tokens", default_keep, minimum=1)
            if reserve >= context_window:
                raise ValueError(f"llm.models.{mid}.reserve_tokens must be smaller than context_window")
            profile: CompactionProfile | None = CompactionProfile(context_window, reserve, keep)
        else:
            if "reserve_tokens" in mtable or "keep_recent_tokens" in mtable:
                raise ValueError(f"llm.models.{mid} sets compaction tokens without context_window")
            profile = None
        models[mid] = ModelConfig(
            id=mid, provider=provider_id, upstream_model=upstream_model,
            compaction_profile=profile, input_modalities=modalities, supports_tools=supports_tools,
        )

    if default_model not in models:
        raise ValueError(f"llm.default_model {default_model!r} is not defined in [llm.models]")
    if not models[default_model].supports_tools:
        raise ValueError(f"llm.default_model {default_model!r} must have supports_tools = true")
    if vision_model:
        vcfg = models.get(vision_model)
        if vcfg is None or not vcfg.supports_image:
            raise ValueError(
                f"llm.vision_model {vision_model!r} must reference a model in [llm.models] with 'image' in input_modalities"
            )
    return default_model, vision_model, providers, models


def load_settings(config_path: str | Path | None = None) -> Settings:
    """Load settings from config.toml; backend/.env fills unset env vars for ${VAR} references."""
    backend_dir = Path(__file__).resolve().parent.parent
    load_dotenv(backend_dir / ".env")
    resolved_path = Path(config_path or os.environ.get("AGENT_CONFIG_PATH") or (backend_dir / "config.toml"))
    if not resolved_path.is_file():
        raise ValueError(
            f"Config file not found: {resolved_path} "
            "(copy backend/config.example.toml to backend/config.toml or set AGENT_CONFIG_PATH)"
        )
    try:
        with resolved_path.open("rb") as f:
            parsed = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"Invalid TOML in {resolved_path}: {e}") from None

    _check_table(parsed, "root", allowed=_TOP_SECTIONS)
    data = _expand_tree(parsed)

    server = _table(data, "server", "server", allowed=_SERVER_KEYS)
    database = _table(data, "database", "database", required=True, allowed=_DATABASE_KEYS)
    redis = _table(data, "redis", "redis", required=True, allowed=_REDIS_KEYS)
    auth = _table(data, "auth", "auth", required=True, allowed=_AUTH_KEYS)
    sandbox = _table(data, "sandbox", "sandbox", allowed=_SANDBOX_KEYS)
    s3 = _table(data, "s3", "s3", allowed=_S3_KEYS)
    a2a = _table(data, "a2a", "a2a", allowed=_A2A_KEYS)
    tools = _table(data, "tools", "tools", allowed=_TOOLS_KEYS)
    tavily = _table(tools, "tavily", "tools.tavily", allowed=_TAVILY_KEYS)
    tel = _table(data, "telemetry", "telemetry", allowed=_TELEMETRY_KEYS)

    default_model_id, vision_model_id, providers, models = _parse_llm(data)
    active_model = models[default_model_id]
    active_provider = providers[active_model.provider]

    telemetry = TelemetryConfig(
        enabled=_opt_bool(tel, "enabled", "telemetry.enabled", False),
        otlp_endpoint=_opt_str(tel, "otlp_endpoint", "telemetry.otlp_endpoint"),
        api_key=_opt_str(tel, "api_key", "telemetry.api_key"),
        workspace=_opt_str(tel, "workspace", "telemetry.workspace"),
        project_name=_opt_str(tel, "project_name", "telemetry.project_name", "agent") or "agent",
        environment=_opt_str(tel, "environment", "telemetry.environment", "dev") or "dev",
        service_name=_opt_str(tel, "service_name", "telemetry.service_name", "agent-backend") or "agent-backend",
        service_namespace=_opt_str(tel, "service_namespace", "telemetry.service_namespace", "agent") or "agent",
        service_version=_opt_str(tel, "service_version", "telemetry.service_version"),
        attribute_mode=_opt_str(tel, "attribute_mode", "telemetry.attribute_mode", "opik") or "opik",
        capture_content=_opt_bool(tel, "capture_content", "telemetry.capture_content", True),
        max_attr_chars=_opt_int(tel, "max_attr_chars", "telemetry.max_attr_chars", 32768, minimum=64),
        export_batch_size=_opt_int(tel, "export_batch_size", "telemetry.export_batch_size", 128, minimum=1),
        a2a_trust_incoming_trace=_opt_bool(
            tel, "a2a_trust_incoming_trace", "telemetry.a2a_trust_incoming_trace", True,
        ),
    )

    return Settings(
        api_key=active_provider.api_key,
        base_url=active_provider.base_url,
        model=active_model.upstream_model,
        workspace_root=_opt_str(server, "workspace_root", "server.workspace_root") or os.getcwd(),
        database_url=_req_str(database, "url", "database.url"),
        jwt_secret=_req_str(auth, "jwt_secret", "auth.jwt_secret"),
        redis_url=_req_str(redis, "url", "redis.url"),
        token_ttl_secs=_opt_int(auth, "token_ttl_secs", "auth.token_ttl_secs", DEFAULT_TOKEN_TTL_SECS),
        compaction_profile=active_model.compaction_profile,
        default_model=default_model_id,
        vision_model=vision_model_id,
        input_modalities=active_model.input_modalities,
        providers=providers,
        models=models,
        db_pool_pre_ping=_opt_bool(database, "pool_pre_ping", "database.pool_pre_ping", True),
        db_pool_recycle=_opt_int(database, "pool_recycle", "database.pool_recycle", 1800),
        db_pool_size=_opt_int(database, "pool_size", "database.pool_size", 5),
        db_max_overflow=_opt_int(database, "max_overflow", "database.max_overflow", 10, minimum=0),
        sandbox_local_simulation=_opt_bool(sandbox, "local_simulation", "sandbox.local_simulation", False),
        local_mode_enabled=_opt_bool(server, "enable_local_mode", "server.enable_local_mode", False),
        open_sandbox_domain=_opt_str(sandbox, "domain", "sandbox.domain"),
        open_sandbox_api_key=_opt_str(sandbox, "api_key", "sandbox.api_key"),
        sandbox_image=_opt_str(sandbox, "image", "sandbox.image") or "python:3.13-slim",
        sandbox_host_root=_opt_str(sandbox, "host_root", "sandbox.host_root", Settings.sandbox_host_root),
        sandbox_workspace_root=_opt_str(sandbox, "workspace_root", "sandbox.workspace_root", Settings.sandbox_workspace_root),
        sandbox_idle_timeout_seconds=_opt_int(
            sandbox, "idle_timeout_seconds", "sandbox.idle_timeout_seconds", Settings.sandbox_idle_timeout_seconds,
        ),
        sandbox_handle_cache_size=_opt_int(
            sandbox, "handle_cache_size", "sandbox.handle_cache_size", Settings.sandbox_handle_cache_size,
        ),
        sandbox_handle_idle_seconds=_opt_int(
            sandbox, "handle_idle_seconds", "sandbox.handle_idle_seconds", Settings.sandbox_handle_idle_seconds,
        ),
        s3_endpoint_url=_opt_str(s3, "endpoint_url", "s3.endpoint_url"),
        s3_region=_opt_str(s3, "region", "s3.region"),
        s3_access_key=_opt_str(s3, "access_key", "s3.access_key"),
        s3_secret_key=_opt_str(s3, "secret_key", "s3.secret_key"),
        s3_bucket=_opt_str(s3, "bucket", "s3.bucket"),
        s3_prefix=_opt_str(s3, "prefix", "s3.prefix", "agent/") or "agent/",
        server_host=_opt_str(server, "host", "server.host") or Settings.server_host,
        server_port=_opt_int(server, "port", "server.port", Settings.server_port, minimum=1, maximum=65535),
        a2a_base_url=_opt_str(a2a, "base_url", "a2a.base_url"),
        a2a_max_depth=_opt_int(a2a, "max_depth", "a2a.max_depth", Settings.a2a_max_depth),
        tavily_api_key=_opt_str(tavily, "api_key", "tools.tavily.api_key"),
        telemetry=telemetry,
    )
