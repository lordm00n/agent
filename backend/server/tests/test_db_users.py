"""users 表 store 测试:create / 唯一用户名冲突 / 按用户名与 id 查询。"""

from server.auth.password import hash_password
from server.db import users as store


# 创建:返回 User,username 原样落库,id 由服务端生成
async def test_create_user(session_factory):
    async with session_factory() as s:
        user = await store.create_user(s, "alice", hash_password("password123"))
    assert user.id
    assert user.username == "alice"


# 唯一约束:重复用户名 create 返回 None(不抛 IntegrityError),路由据此回 409
async def test_duplicate_username_returns_none(session_factory):
    async with session_factory() as s:
        first = await store.create_user(s, "alice", hash_password("password123"))
        dup = await store.create_user(s, "alice", hash_password("other-password"))
    assert first is not None
    assert dup is None


# 按用户名查:能找到刚创建的用户;不存在返回 None
async def test_get_by_username(session_factory):
    async with session_factory() as s:
        created = await store.create_user(s, "alice", hash_password("password123"))
        got = await store.get_by_username(s, "alice")
        none = await store.get_by_username(s, "bob")
    assert got.id == created.id
    assert none is None


# 按 id 查:登录后 get_current_user 用 sub(user id) 载入用户
async def test_get_user_by_id(session_factory):
    async with session_factory() as s:
        created = await store.create_user(s, "alice", hash_password("password123"))
        got = await store.get_user(s, created.id)
    assert got.username == "alice"
