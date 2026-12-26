"""Configuration from environment variables / .env."""

import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TOKEN_TTL_SECS = 7200


def _bounded_int(name: str, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    try:
        value = int(os.environ.get(name) or default)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if value < minimum or (maximum is not None and value > maximum):
        bounds = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{name} must be {bounds}")
    return value


def mysql_pool_options() -> dict[str, int | bool]:
    """只在创建 MySQL engine 时读取;不允许 0 大小或负 overflow 变成无限连接。"""
    ping = (os.environ.get("DB_POOL_PRE_PING") or "true").strip().lower()
    if ping not in {"true", "false", "1", "0"}:
        raise ValueError("DB_POOL_PRE_PING must be true, false, 1 or 0")
    return {
        "pool_pre_ping": ping in {"true", "1"},
        "pool_recycle": _bounded_int("DB_POOL_RECYCLE", 1800),
        "pool_size": _bounded_int("DB_POOL_SIZE", 5),
        "max_overflow": _bounded_int("DB_MAX_OVERFLOW", 10, minimum=0),
    }


@dataclass(frozen=True)
class CompactionProfile:
    """单个模型的上下文压缩档案:窗口上限与预留/保留量。"""

    context_window: int
    reserve_tokens: int
    keep_recent_tokens: int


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

    @property
    def resolved_a2a_base_url(self) -> str:
        return (self.a2a_base_url.strip() or f"http://{self.server_host}:{self.server_port}").rstrip("/")

    def __post_init__(self):
        if self.a2a_max_depth <= 0:
            raise ValueError("A2A_MAX_DEPTH must be positive")
        if self.sandbox_handle_cache_size <= 0:
            raise ValueError("SANDBOX_HANDLE_CACHE_SIZE must be positive")
        if self.sandbox_handle_idle_seconds <= 0:
            raise ValueError("SANDBOX_HANDLE_IDLE_SECONDS must be positive")
        if self.sandbox_local_simulation:
            return
        if not self.open_sandbox_domain.strip():
            raise ValueError("请配置 OPEN_SANDBOX_DOMAIN；仅在可信开发环境中可设 SANDBOX_LOCAL_SIMULATION=true")
        # 路径属于 OpenSandbox 主机和容器,不能在 Agent 上 resolve、探测或建目录。
        for name, value in (
            ("SANDBOX_HOST_ROOT", self.sandbox_host_root),
            ("SANDBOX_WORKSPACE_ROOT", self.sandbox_workspace_root),
        ):
            path = PurePosixPath(value)
            if path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts or any(c in value for c in "\\:\x00"):
                raise ValueError(f"{name} 必须是非根的 POSIX 绝对路径，不能包含 ..、反斜杠、冒号或空字符")


def _env_bool(name: str) -> bool:
    match os.environ.get(name, "false").strip().lower():
        case "true" | "1" | "yes" | "on":
            return True
        case "false" | "0" | "no" | "off":
            return False
        case _:
            raise ValueError(f"{name} must be true or false")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError as e:
        raise ValueError(f"{name} must be an integer") from e


def _positive_int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _load_compaction_profile(model: str) -> CompactionProfile | None:
    """从 TOML 档案按模型名查压缩档案;缺失/非法/未知模型返回 None(关闭压缩)。"""
    default_path = Path(__file__).resolve().parent.parent / "model_profiles.toml"
    path = Path(os.environ.get("MODEL_PROFILES_PATH") or default_path)
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
        defaults = data.get("defaults") or {}
        entry = (data.get("models") or {}).get(model)
        if not isinstance(entry, dict):
            raise ValueError(f"model {model!r} not in profiles")
        profile = CompactionProfile(
            context_window=_positive_int(entry.get("context_window")),
            reserve_tokens=_positive_int(entry.get("reserve_tokens", defaults.get("reserve_tokens"))),
            keep_recent_tokens=_positive_int(entry.get("keep_recent_tokens", defaults.get("keep_recent_tokens"))),
        )
        if None in (profile.context_window, profile.reserve_tokens, profile.keep_recent_tokens):
            raise ValueError("profile values must be positive integers")
        if profile.reserve_tokens >= profile.context_window:
            raise ValueError("reserve_tokens must be smaller than context_window")
        return profile
    except Exception as e:
        logger.warning("compaction disabled: cannot load profile for model %r from %s: %s", model, path, e)
        return None


def load_settings() -> Settings:
    """Load settings from env vars; backend/.env fills in unset ones."""
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY is not set (put it in backend/.env)")
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise ValueError("DATABASE_URL is not set (put it in backend/.env)")
    jwt_secret = os.environ.get("JWT_SECRET")
    if not jwt_secret:
        raise ValueError("JWT_SECRET is not set (put it in backend/.env)")
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        raise ValueError("REDIS_URL is not set (put it in backend/.env)")
    model = os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL
    return Settings(
        api_key=api_key,
        base_url=os.environ.get("OPENAI_BASE_URL") or None,
        model=model,
        workspace_root=os.environ.get("WORKSPACE_ROOT") or os.getcwd(),
        database_url=database_url,
        jwt_secret=jwt_secret,
        redis_url=redis_url,
        token_ttl_secs=int(os.environ.get("TOKEN_TTL_SECS") or DEFAULT_TOKEN_TTL_SECS),
        compaction_profile=_load_compaction_profile(model),
        sandbox_local_simulation=_env_bool("SANDBOX_LOCAL_SIMULATION"),
        local_mode_enabled=_env_bool("ENABLE_LOCAL_MODE"),
        open_sandbox_domain=os.environ.get("OPEN_SANDBOX_DOMAIN", "").strip(),
        open_sandbox_api_key=os.environ.get("OPEN_SANDBOX_API_KEY") or "",
        sandbox_image=os.environ.get("SANDBOX_IMAGE") or "python:3.13-slim",
        sandbox_host_root=os.environ.get("SANDBOX_HOST_ROOT", Settings.sandbox_host_root),
        sandbox_workspace_root=os.environ.get("SANDBOX_WORKSPACE_ROOT", Settings.sandbox_workspace_root),
        sandbox_idle_timeout_seconds=int(os.environ.get("SANDBOX_IDLE_TIMEOUT_SECONDS") or 1800),
        sandbox_handle_cache_size=_env_int("SANDBOX_HANDLE_CACHE_SIZE", Settings.sandbox_handle_cache_size),
        sandbox_handle_idle_seconds=_env_int("SANDBOX_HANDLE_IDLE_SECONDS", Settings.sandbox_handle_idle_seconds),
        s3_endpoint_url=os.environ.get("S3_ENDPOINT_URL") or "",
        s3_region=os.environ.get("S3_REGION") or "",
        s3_access_key=os.environ.get("S3_ACCESS_KEY") or "",
        s3_secret_key=os.environ.get("S3_SECRET_KEY") or "",
        s3_bucket=os.environ.get("S3_BUCKET") or "",
        s3_prefix=os.environ.get("S3_PREFIX") or "agent/",
        server_host=os.environ.get("SERVER_HOST", "").strip() or Settings.server_host,
        server_port=_bounded_int("SERVER_PORT", Settings.server_port, maximum=65535),
        a2a_base_url=os.environ.get("A2A_BASE_URL", "").strip(),
        a2a_max_depth=_bounded_int("A2A_MAX_DEPTH", Settings.a2a_max_depth),
        tavily_api_key=os.environ.get("TAVILY_API_KEY", "").strip(),
    )
