"""Configuration from environment variables / .env."""

import logging
import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TOKEN_TTL_SECS = 7200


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
    # 仅单机开发允许未配置 OpenSandbox 时在 workspace 下模拟挂载
    multi_instance: bool = False
    enable_local_mode: bool | None = None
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

    @property
    def local_mode_enabled(self) -> bool:
        return not self.multi_instance if self.enable_local_mode is None else self.enable_local_mode

    def __post_init__(self):
        if self.sandbox_handle_cache_size <= 0:
            raise ValueError("SANDBOX_HANDLE_CACHE_SIZE must be positive")
        if self.sandbox_handle_idle_seconds <= 0:
            raise ValueError("SANDBOX_HANDLE_IDLE_SECONDS must be positive")
        if not self.multi_instance:
            return
        if not self.open_sandbox_domain.strip():
            raise ValueError("MULTI_INSTANCE requires OPEN_SANDBOX_DOMAIN; local fallback is disabled")
        root = Path(self.sandbox_host_root)
        error = "SANDBOX_HOST_ROOT 必须是预先挂载的可读写共享目录，请检查 NFS/PVC 和目录权限"
        try:
            if not root.is_absolute() or ".." in root.parts or root.resolve() == Path("/"):
                raise ValueError(error)
            # 不创建根目录;探测真实的建目录/删除权限。跨节点是否同卷由部署者保证。
            sessions = root / "sessions"
            if sessions.is_symlink() or not os.access(root, os.R_OK | os.W_OK | os.X_OK):
                raise ValueError(error)
            with tempfile.TemporaryDirectory(dir=sessions if sessions.exists() else root):
                pass
        except OSError as e:
            raise ValueError(error) from e


def _env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    match raw.strip().lower():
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
    multi_instance = _env_bool("MULTI_INSTANCE") is True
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
        multi_instance=multi_instance,
        enable_local_mode=_env_bool("ENABLE_LOCAL_MODE"),
        open_sandbox_domain=os.environ.get("OPEN_SANDBOX_DOMAIN", "").strip(),
        open_sandbox_api_key=os.environ.get("OPEN_SANDBOX_API_KEY") or "",
        sandbox_image=os.environ.get("SANDBOX_IMAGE") or "python:3.13-slim",
        sandbox_host_root=os.environ.get("SANDBOX_HOST_ROOT") or ("" if multi_instance else "/data/opensandbox"),
        sandbox_workspace_root=os.environ.get("SANDBOX_WORKSPACE_ROOT") or "/workspace",
        sandbox_idle_timeout_seconds=int(os.environ.get("SANDBOX_IDLE_TIMEOUT_SECONDS") or 1800),
        sandbox_handle_cache_size=_env_int("SANDBOX_HANDLE_CACHE_SIZE", Settings.sandbox_handle_cache_size),
        sandbox_handle_idle_seconds=_env_int("SANDBOX_HANDLE_IDLE_SECONDS", Settings.sandbox_handle_idle_seconds),
        s3_endpoint_url=os.environ.get("S3_ENDPOINT_URL") or "",
        s3_region=os.environ.get("S3_REGION") or "",
        s3_access_key=os.environ.get("S3_ACCESS_KEY") or "",
        s3_secret_key=os.environ.get("S3_SECRET_KEY") or "",
        s3_bucket=os.environ.get("S3_BUCKET") or "",
        s3_prefix=os.environ.get("S3_PREFIX") or "agent/",
    )
