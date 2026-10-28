"""Redis 会话白名单:jwt:session:<jti> 存在才会话有效;TTL 即会话寿命。"""

from redis.asyncio import Redis, from_url

_KEY_PREFIX = "jwt:session:"


class RedisSessionStore:
    """三方法接口;测试用等价内存 Fake 替换,不连真 Redis。"""

    def __init__(self, client: Redis):
        self._client = client

    @classmethod
    def from_url(cls, url: str) -> "RedisSessionStore":
        return cls(from_url(url))

    async def grant(self, jti: str, user_id: str, ttl: int) -> None:
        """登录/注册:写入白名单,过期时间 = token 剩余寿命。"""
        await self._client.set(_KEY_PREFIX + jti, user_id, ex=ttl)

    async def is_active(self, jti: str) -> bool:
        """每请求:EXISTS;Redis 异常向上抛,由 deps 转 503。"""
        return await self._client.exists(_KEY_PREFIX + jti) == 1

    async def revoke(self, jti: str) -> None:
        """登出:删除白名单,token 立即失效。"""
        await self._client.delete(_KEY_PREFIX + jti)
