"""测试辅助:把 app 切到「已登录」语境(auth 自身的测试不使用)。"""

from server.api.deps import get_current_user
from server.auth.password import hash_password
from server.db import users as user_store


async def auth_bypass(app, session_factory):
    """建真实用户并覆盖 get_current_user;受保护路由因此放行。"""
    async with session_factory() as s:
        user = await user_store.create_user(s, "tester", hash_password("password123"))
    app.dependency_overrides[get_current_user] = lambda: user
    return user
