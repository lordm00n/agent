"""图片附件 S3 存取与进程内有界 LRU 缓存(生产只面向 ObjectStorage,不做本地磁盘回退)。"""

import asyncio
import base64
import uuid
from collections import OrderedDict
from weakref import WeakValueDictionary

from server.attachments.image_ops import extract_gif_keyframes
from server.storage.base import ObjectStorage


def _data_url(data: bytes, media_type: str) -> str:
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"


def _gif_urls(raw: bytes) -> list[tuple[str, str | None]]:
    frames, _ = extract_gif_keyframes(raw)
    return [(_data_url(f.data, f.media_type), f.label) for f in frames]


class AttachmentStore:
    """不可变 S3 图片附件读写 + 进程内有界 LRU(按条目数与字节数双重封顶)。"""

    def __init__(
        self,
        storage: ObjectStorage,
        *,
        max_entries: int = 64,
        max_cache_bytes: int = 32 * 1024 * 1024,
    ):
        self._storage = storage
        self._max_entries = max(1, max_entries)
        self._max_cache_bytes = max(1024, max_cache_bytes)
        self._bytes_cache: OrderedDict[str, bytes] = OrderedDict()
        self._bytes_total = 0
        self._wire_cache: OrderedDict[tuple[str, str], list[tuple[str, str | None]]] = OrderedDict()
        self._wire_total = 0
        self._wire_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._uploads = asyncio.Semaphore(4)

    def _cache_get(self, key: str) -> bytes | None:
        val = self._bytes_cache.get(key)
        if val is not None:
            self._bytes_cache.move_to_end(key)
        return val

    def _cache_put(self, key: str, data: bytes) -> None:
        if len(data) > self._max_cache_bytes:
            return
        old = self._bytes_cache.pop(key, None)
        if old is not None:
            self._bytes_total -= len(old)
        self._bytes_cache[key] = data
        self._bytes_total += len(data)
        while len(self._bytes_cache) > self._max_entries or self._bytes_total > self._max_cache_bytes:
            _, evicted = self._bytes_cache.popitem(last=False)
            self._bytes_total -= len(evicted)

    async def put_image(self, data: bytes, *, ext: str, attachment_id: str | None = None) -> tuple[str, str]:
        """写入不可变对象 attachments/{id}.{ext};返回 (attachment_id, storage_key)。"""
        aid = attachment_id or str(uuid.uuid4())
        clean_ext = ext.lstrip(".").lower()
        key = self._storage.full_key(f"attachments/{aid}.{clean_ext}")
        async with self._uploads:
            await self._storage.put(key, data)
        self._cache_put(key, data)
        return aid, key

    async def get_bytes(self, storage_key: str) -> bytes:
        cached = self._cache_get(storage_key)
        if cached is not None:
            return cached
        data = await self._storage.get(storage_key)
        self._cache_put(storage_key, data)
        return data

    async def get_data_url(self, storage_key: str, media_type: str) -> str:
        data = await self.get_bytes(storage_key)
        return await asyncio.to_thread(_data_url, data, media_type)

    async def get_wire_frames(self, ref: dict) -> list[tuple[str, str | None]]:
        """将附件引用转为可直发 VLM 的 [(data_url, label), ...];GIF 自动拆为静态 PNG 关键帧。"""
        storage_key = ref["storage_key"]
        media_type = ref.get("media_type", "image/png")
        key = (storage_key, media_type)
        # 同一不可变对象在窗口内可以出现多次。只合并相同键的冷读,不阻塞其他图片。
        async with self._wire_locks.setdefault(key, asyncio.Lock()):
            frames = self._wire_cache.get(key)
            if frames is not None:
                self._wire_cache.move_to_end(key)
            else:
                if media_type == "image/gif":
                    frames = await asyncio.to_thread(_gif_urls, await self.get_bytes(storage_key))
                else:
                    frames = [(await self.get_data_url(storage_key, media_type), None)]
                size = sum(len(url) for url, _ in frames)
                if size <= self._max_cache_bytes:
                    self._wire_cache[key] = frames
                    self._wire_total += size
                    while len(self._wire_cache) > self._max_entries or self._wire_total > self._max_cache_bytes:
                        _, evicted = self._wire_cache.popitem(last=False)
                        self._wire_total -= sum(len(url) for url, _ in evicted)
        # 静态帧的时间戳属于本次引用,不属于对象。
        return list(frames) if media_type == "image/gif" else [(frames[0][0], ref.get("label"))]
