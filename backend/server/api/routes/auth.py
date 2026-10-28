"""auth 路由:register / login / logout / me,协议层,不含领域规则。"""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.deps import get_current_user, get_session
from server.api.schemas.auth import LoginIn, RegisterIn, TokenOut, UserOut
from server.auth.jwt import issue_token, parse_token
from server.auth.password import hash_password, verify_password
from server.db import users as store
from server.db.models import User

router = APIRouter(prefix="/api/v1/auth")


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth.removeprefix("Bearer ") if auth.startswith("Bearer ") else ""


async def _issue_session(request: Request, user: User) -> TokenOut:
    """签发 token + 写白名单;Redis 故障 → 503(fail closed)。"""
    settings = request.app.state.settings
    token = issue_token(settings.jwt_secret, user.id, settings.token_ttl_secs)
    jti = parse_token(settings.jwt_secret, token)["jti"]
    try:
        await request.app.state.sessions.grant(jti, user.id, settings.token_ttl_secs)
    except Exception:
        raise HTTPException(status_code=503, detail="session store unavailable") from None
    return TokenOut(access_token=token, user=UserOut.model_validate(user))


@router.post("/register", response_model=TokenOut)
async def register(
    req: RegisterIn, request: Request, session: AsyncSession = Depends(get_session)
) -> TokenOut:
    """建用户并自动登录;唯一冲突由 store 吞 IntegrityError 后转 409。"""
    user = await store.create_user(session, req.username, hash_password(req.password))
    if user is None:
        raise HTTPException(status_code=409, detail="username already exists")
    return await _issue_session(request, user)


@router.post("/login", response_model=TokenOut)
async def login(
    req: LoginIn, request: Request, session: AsyncSession = Depends(get_session)
) -> TokenOut:
    """凭证校验;错误统一 401,不区分用户不存在/密码错。"""
    user = await store.get_by_username(session, req.username)
    if user is None or not verify_password(req.password, user.password_hash):
        raise HTTPException(status_code=401, detail="invalid credentials")
    return await _issue_session(request, user)


@router.post("/logout", status_code=204)
async def logout(request: Request) -> None:
    """撤销当前 token;无/坏 token 也 204(幂等,不泄露会话状态)。"""
    token = _bearer(request)
    if not token:
        return
    try:
        jti = parse_token(request.app.state.settings.jwt_secret, token)["jti"]
    except Exception:
        return
    try:
        await request.app.state.sessions.revoke(jti)
    except Exception:
        raise HTTPException(status_code=503, detail="session store unavailable") from None


@router.get("/me", response_model=UserOut)
async def me(user: User = Depends(get_current_user)) -> User:
    return user
