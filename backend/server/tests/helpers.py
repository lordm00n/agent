"""测试辅助:把 app 切到「已登录」语境(auth 自身的测试不使用)。"""

from server.api.deps import get_current_user
from server.auth.password import hash_password
from server.db import users as user_store
from server.storage.base import StorageError, normalize_key


class MemoryObjectStorage:
    """测试/评测用纯内存 ObjectStorage 替身(不触磁盘与真实 S3)。"""

    def __init__(self, prefix: str = "agent/"):
        self.prefix = prefix if prefix.endswith("/") else prefix + "/"
        self.objects: dict[str, bytes] = {}
        self.get_count = 0

    def full_key(self, logical: str) -> str:
        if logical.startswith(self.prefix):
            return normalize_key(logical, self.prefix)
        logical = logical.lstrip("/")
        if ".." in logical.split("/"):
            raise StorageError(f"invalid logical key: {logical!r}")
        return normalize_key(f"{self.prefix}{logical}", self.prefix)

    async def put(self, key: str, data: bytes) -> None:
        self.objects[normalize_key(key, self.prefix)] = bytes(data)

    async def get(self, key: str) -> bytes:
        k = normalize_key(key, self.prefix)
        if k not in self.objects:
            raise StorageError(f"not found: {k}")
        self.get_count += 1
        return self.objects[k]

    async def exists(self, key: str) -> bool:
        return normalize_key(key, self.prefix) in self.objects

    async def delete(self, key: str) -> None:
        self.objects.pop(normalize_key(key, self.prefix), None)

    async def list(self, prefix_key: str) -> list[str]:
        return [k for k in sorted(self.objects) if k.startswith(prefix_key)]


async def auth_bypass(app, session_factory):
    """建真实用户并覆盖 get_current_user;受保护路由因此放行。"""
    async with session_factory() as s:
        user = await user_store.create_user(s, "tester", hash_password("password123"))
    app.dependency_overrides[get_current_user] = lambda: user
    return user
