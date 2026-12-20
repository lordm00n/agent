"""FastAPI dependencies."""

from collections.abc import AsyncIterator

from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from server.auth.jwt import parse_token
from server.db import users as user_store
from server.db.models import User


async def require_local_mode(request: Request) -> None:
    if not request.app.state.settings.local_mode_enabled:
        raise HTTPException(status_code=403, detail="当前部署已禁用 Local 模式。请使用沙箱，或联系管理员启用本地目录。")


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """每请求一个 session,来自 app.state.session_factory。"""
    async with request.app.state.session_factory() as session:
        yield session


async def get_current_user(request: Request) -> User:
    """鉴权依赖:Bearer 验签 → Redis 白名单 → db 载入用户。
    无效/过期/已登出 → 401;Redis 故障 → 503(fail closed)。"""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="invalid token")
    settings = request.app.state.settings
    try:
        payload = parse_token(settings.jwt_secret, auth.removeprefix("Bearer "))
    except Exception:
        raise HTTPException(status_code=401, detail="invalid token") from None
    try:
        active = await request.app.state.sessions.is_active(payload["jti"])
    except Exception:
        # fail closed:查不到白名单状态宁可拒绝服务,绝不放行
        raise HTTPException(status_code=503, detail="session store unavailable") from None
    if not active:
        raise HTTPException(status_code=401, detail="invalid token")
    # 鉴权完立即归还连接;POST 准备 run 时还要从同一个池取连接。
    async with request.app.state.session_factory() as session:
        user = await user_store.get_user(session, payload["sub"])
    if user is None:
        raise HTTPException(status_code=401, detail="invalid token")
    return user


async def get_a2a_user(request: Request) -> User:
    """A2A 端点鉴权:接受站内短时效 typ='a2a' Bearer JWT(无需 Redis 登录白名单),也兼容普通登录 JWT。"""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="invalid token")
    settings = request.app.state.settings
    try:
        payload = parse_token(settings.jwt_secret, auth.removeprefix("Bearer "))
    except Exception:
        raise HTTPException(status_code=401, detail="invalid token") from None
    if payload.get("typ") != "a2a":
        try:
            active = await request.app.state.sessions.is_active(payload["jti"])
        except Exception:
            raise HTTPException(status_code=503, detail="session store unavailable") from None
        if not active:
            raise HTTPException(status_code=401, detail="invalid token")
    async with request.app.state.session_factory() as session:
        user = await user_store.get_user(session, payload["sub"])
    if user is None:
        raise HTTPException(status_code=401, detail="invalid token")
    return user
