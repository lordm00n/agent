"""每个用例独立的 Redis 替身:订阅确认、广播、断线和连接释放。"""

import asyncio
from contextlib import AbstractAsyncContextManager

from fakeredis import FakeAsyncRedis


class TaskRedis(FakeAsyncRedis):
    """仅替换需要精确注入断线的 Pub/Sub;心跳、锁和事件流使用共享的 Redis 模拟实现。"""

    def __init__(self):
        super().__init__()
        self.channels = {}
        self.offline = False

    def pubsub(self):
        return _Subscription(self)

    async def publish(self, channel, data):
        if self.offline:
            raise ConnectionError("offline")
        queues = self.channels.get(channel, ())
        for q in queues:
            q.put_nowait({"type": "message", "channel": channel.encode(), "data": data.encode()})
        return len(queues)


class _Subscription(AbstractAsyncContextManager):
    def __init__(self, redis):
        self.redis = redis
        self.queue = asyncio.Queue()
        self.channel = None

    async def subscribe(self, channel):
        if self.redis.offline:
            raise ConnectionError("offline")
        self.channel = channel
        self.redis.channels.setdefault(channel, set()).add(self.queue)
        self.queue.put_nowait({"type": "subscribe", "channel": channel.encode(), "data": 1})

    async def get_message(self, timeout=None):
        msg = await self.queue.get()
        if isinstance(msg, Exception):
            raise msg
        return msg

    async def listen(self):
        while self.channel:
            yield await self.get_message()

    async def __aexit__(self, *args):
        await self.aclose()

    async def aclose(self):
        if self.channel:
            queues = self.redis.channels[self.channel]
            queues.remove(self.queue)
            if not queues:
                del self.redis.channels[self.channel]
