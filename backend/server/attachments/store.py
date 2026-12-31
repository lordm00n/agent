"""图片附件 S3 存取与进程内有界 LRU 缓存(生产只面向 ObjectStorage,不做本地磁盘回退)。"""

import asyncio
import base64
from collections import OrderedDict
import uuid

from server.attachments.image_ops import extract_gif_keyframes
from server.storage.base import ObjectStorage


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
        self._gif_wire_cache: OrderedDict[str, list[tuple[str, str | None]]] = OrderedDict()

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
        encoded = base64.b64encode(data).decode("ascii")
        return f"data:{media_type};base64,{encoded}"

    async def get_wire_frames(self, ref: dict) -> list[tuple[str, str | None]]:
        """将附件引用转为可直发 VLM 的 [(data_url, label), ...];GIF 自动拆为静态 PNG 关键帧。"""
        storage_key = ref["storage_key"]
        media_type = ref.get("media_type", "image/png")
        if media_type != "image/gif":
            data_url = await self.get_data_url(storage_key, media_type)
            return [(data_url, ref.get("label"))]
        cached_frames = self._gif_wire_cache.get(storage_key)
        if cached_frames is not None:
            self._gif_wire_cache.move_to_end(storage_key)
            return cached_frames
        raw = await self.get_bytes(storage_key)
        keyframes, _ = await asyncio.to_thread(extract_gif_keyframes, raw)
        wire_frames = [
            (f"data:{f.media_type};base64,{base64.b64encode(f.data).decode('ascii')}", f.label)
            for f in keyframes
        ]
        self._gif_wire_cache[storage_key] = wire_frames
        while len(self._gif_wire_cache) > self._max_entries:
            self._gif_wire_cache.popitem(last=False)
        return wire_frames
