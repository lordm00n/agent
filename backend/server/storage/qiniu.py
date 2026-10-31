"""七牛实现:AK/SK 只在后端;上传后 stat 复核,下载走公共空间直拼 URL。

SDK 为同步调用,统一 asyncio.to_thread 包装,不阻塞事件循环(spec §6/§11)。
"""

import asyncio
import urllib.request

from .base import StorageError, normalize_key


class QiniuObjectStorage:
    def __init__(self, access_key: str, secret_key: str, bucket: str, prefix: str = "agent/", download_domain: str = ""):
        if not access_key or not secret_key:
            raise StorageError("Qiniu storage is not configured: QINIU_ACCESS_KEY / QINIU_SECRET_KEY is missing")
        self._ak = access_key
        self._sk = secret_key
        self._bucket = bucket
        self.prefix = prefix if prefix.endswith("/") else prefix + "/"
        self._domain = download_domain.rstrip("/")

    def full_key(self, logical: str) -> str:
        if logical.startswith(self.prefix):
            return normalize_key(logical, self.prefix)
        logical = logical.lstrip("/")
        if ".." in logical.split("/"):
            raise StorageError(f"invalid logical key: {logical!r}")
        return normalize_key(f"{self.prefix}{logical}", self.prefix)

    def _auth(self):
        if not self._ak or not self._sk:
            raise StorageError("Qiniu storage is not configured: QINIU_ACCESS_KEY / QINIU_SECRET_KEY is missing")
        try:
            from qiniu import Auth
        except ImportError as e:  # pragma: no cover
            raise StorageError("qiniu SDK is not installed") from e
        return Auth(self._ak, self._sk)

    async def put(self, key: str, data: bytes) -> None:
        key = normalize_key(key, self.prefix)

        def _put():
            from qiniu import BucketManager, put_data
            auth = self._auth()
            token = auth.upload_token(self._bucket, key, 3600)
            ret, info = put_data(token, key, data)
            if info.status_code != 200:
                raise StorageError(f"qiniu upload failed for {key}: {info.status_code}")
            # stat 复核:对象先落稳,调用方才记账
            manager = BucketManager(auth)
            stat, sinfo = manager.stat(self._bucket, key)
            if sinfo.status_code != 200 or stat is None:
                raise StorageError(f"qiniu stat verification failed for {key}")
        await asyncio.to_thread(_put)

    async def get(self, key: str) -> bytes:
        if not self._ak or not self._sk:
            raise StorageError("Qiniu storage is not configured: QINIU_ACCESS_KEY / QINIU_SECRET_KEY is missing")
        key = normalize_key(key, self.prefix)
        if not self._domain:
            raise StorageError("Qiniu download domain is not configured: QINIU_DOWNLOAD_DOMAIN")
        url = f"http://{self._domain}/{key}"

        def _get():
            with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - 公共空间直拼 URL
                return resp.read()
        try:
            return await asyncio.to_thread(_get)
        except Exception as e:
            raise StorageError(f"qiniu download failed for {key}: {e}") from e

    async def exists(self, key: str) -> bool:
        key = normalize_key(key, self.prefix)

        def _exists():
            from qiniu import BucketManager
            manager = BucketManager(self._auth())
            _stat, info = manager.stat(self._bucket, key)
            return info.status_code == 200
        return await asyncio.to_thread(_exists)

    async def delete(self, key: str) -> None:
        key = normalize_key(key, self.prefix)

        def _delete():
            from qiniu import BucketManager
            manager = BucketManager(self._auth())
            _ret, info = manager.delete(self._bucket, key)
            if info.status_code not in (200, 612):
                raise StorageError(f"qiniu delete failed for {key}: {info.status_code}")
        await asyncio.to_thread(_delete)

    async def list(self, prefix_key: str) -> list[str]:
        def _list():
            from qiniu import BucketManager
            manager = BucketManager(self._auth())
            # SDK 7.x 的 list 只返回 (ret, eof, info) 三元组,ret 是含 items 的 dict
            ret, _eof, info = manager.list(self._bucket, prefix=prefix_key, limit=1000)
            if info.status_code != 200:
                raise StorageError(f"qiniu list failed: {info.status_code}")
            return [it["key"] for it in (ret or {}).get("items", [])]
        return await asyncio.to_thread(_list)
