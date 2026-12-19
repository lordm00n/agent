"""auth API 测试:register / login / logout / me + 受保护路由的 401、503 语义。"""

import httpx
import pytest

from server.api.app import create_app
from server.auth.jwt import parse_token
from server.settings import Settings

SECRET = "test-secret-0123456789abcdef0123456789"


class FakeSessions:
    """内存白名单,接口与 RedisSessionStore 相同;fail=True 模拟 Redis 故障。"""

    def __init__(self):
        self.active: dict[str, str] = {}
        self.fail = False

    async def grant(self, jti, user_id, ttl):
        if self.fail:
            raise RuntimeError("redis down")
        self.active[jti] = user_id

    async def is_active(self, jti) -> bool:
        if self.fail:
            raise RuntimeError("redis down")
        return jti in self.active

    async def revoke(self, jti):
        if self.fail:
            raise RuntimeError("redis down")
        self.active.pop(jti, None)


def _settings():
    return Settings(
        api_key="sk-test",
        base_url=None,
        model="test",
        workspace_root="/tmp",
        database_url="sqlite+aiosqlite://",
        jwt_secret=SECRET,
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )


@pytest.fixture
def sessions():
    return FakeSessions()


@pytest.fixture
async def client(session_factory, sessions):
    """带 Fake 白名单的 ASGI client;auth 路由走真实依赖。"""
    app = create_app(session_factory=session_factory, settings=_settings(), sessions_store=sessions)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _register(client, username="alice", password="password123"):
    return await client.post("/api/v1/auth/register", json={"username": username, "password": password})


# 注册:建用户并自动登录 —— 返回 token + user,且 jti 已进白名单
async def test_register_auto_login(client, sessions):
    resp = await _register(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["user"]["username"] == "alice"
    payload = parse_token(SECRET, body["access_token"])
    assert await sessions.is_active(payload["jti"])


# 注册:重复用户名 → 409(唯一约束被 store 吞成 None,路由转 409)
async def test_register_duplicate_409(client):
    assert (await _register(client)).status_code == 200
    resp = await _register(client)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "username already exists"


# 注册:弱口令 / 短用户名 → 422(schema 硬校验,不建用户)
@pytest.mark.parametrize("payload", [
    {"username": "ab", "password": "password123"},
    {"username": "alice", "password": "short"},
])
async def test_register_validation_422(client, payload):
    resp = await client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 422


# 登录:错误凭证 → 401 统一文案(不区分“用户不存在/密码错”)
async def test_login_wrong_credentials_401(client):
    await _register(client, "alice")
    resp = await client.post("/api/v1/auth/login", json={"username": "alice", "password": "wrong-password"})
    assert resp.status_code == 401
    assert resp.json()["detail"] == "invalid credentials"


# 登录:正确凭证 → 200 token + user;与注册返回结构一致
async def test_login_ok(client, sessions):
    await _register(client, "alice")
    resp = await client.post("/api/v1/auth/login", json={"username": "alice", "password": "password123"})
    assert resp.status_code == 200
    payload = parse_token(SECRET, resp.json()["access_token"])
    assert await sessions.is_active(payload["jti"])
    assert resp.json()["user"]["username"] == "alice"


# me:带合法 token 返回当前用户;不带 token → 401
async def test_me_requires_token(client):
    token = (await _register(client)).json()["access_token"]
    ok = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200
    assert ok.json()["username"] == "alice"
    assert (await client.get("/api/v1/auth/me")).status_code == 401


# 受保护路由:未登录访问 agents → 401(既有 CRUD 全部挂 get_current_user)
async def test_agents_requires_token(client):
    resp = await client.get("/api/v1/agents")
    assert resp.status_code == 401


# 登出:204 幂等;旧 token 立即失效(me 与受保护路由都 401)—— 白名单生效
async def test_logout_revokes_token(client, sessions):
    token = (await _register(client)).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert (await client.post("/api/v1/auth/logout", headers=headers)).status_code == 204
    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 401
    assert (await client.get("/api/v1/agents", headers=headers)).status_code == 401
    # 无 token 登出同样 204:不泄露会话状态
    assert (await client.post("/api/v1/auth/logout")).status_code == 204


# Redis 故障:合法 token 但白名单查不到状态 → 503(fail closed,绝不静默放行)
async def test_redis_down_503(client, sessions):
    token = (await _register(client)).json()["access_token"]
    sessions.fail = True
    resp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 503
    assert resp.json()["detail"] == "session store unavailable"
