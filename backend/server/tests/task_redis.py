"""每个用例独立的 Redis 替身:订阅确认、广播、断线和连接释放。"""

import asyncio


class TaskRedis:
    def __init__(self):
        self.channels = {}
        self.kv = {}
        self.offline = False

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def mget(self, keys):
        return [self.kv.get(key) for key in keys]

    async def delete(self, key):
        return int(self.kv.pop(key, None) is not None)

    def pubsub(self):
        return _Subscription(self)

    async def publish(self, channel, data):
        if self.offline:
            raise ConnectionError("offline")
        queues = self.channels.get(channel, ())
        for q in queues:
            q.put_nowait({"type": "message", "channel": channel.encode(), "data": data.encode()})
        return len(queues)


class _Subscription:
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

    async def aclose(self):
        if self.channel:
            queues = self.redis.channels[self.channel]
            queues.remove(self.queue)
            if not queues:
                del self.redis.channels[self.channel]
