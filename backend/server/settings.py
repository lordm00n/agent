"""Configuration from environment variables / .env."""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_TOKEN_TTL_SECS = 7200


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
    return Settings(
        api_key=api_key,
        base_url=os.environ.get("OPENAI_BASE_URL") or None,
        model=os.environ.get("OPENAI_MODEL") or DEFAULT_MODEL,
        workspace_root=os.environ.get("WORKSPACE_ROOT") or os.getcwd(),
        database_url=database_url,
        jwt_secret=jwt_secret,
        redis_url=redis_url,
        token_ttl_secs=int(os.environ.get("TOKEN_TTL_SECS") or DEFAULT_TOKEN_TTL_SECS),
    )
