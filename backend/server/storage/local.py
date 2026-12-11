"""本地文件实现:供测试与离线开发;接口与 S3 实现一致。"""

import asyncio
from pathlib import Path

from .base import StorageError, normalize_key


class LocalObjectStorage:
    def __init__(self, root: str | Path, prefix: str = "agent/"):
        self._root = Path(root)
        self.prefix = prefix if prefix.endswith("/") else prefix + "/"

    def full_key(self, logical: str) -> str:
        if logical.startswith(self.prefix):
            return normalize_key(logical, self.prefix)
        logical = logical.lstrip("/")
        if ".." in Path(logical).parts:
            raise StorageError(f"invalid logical key: {logical!r}")
        return normalize_key(f"{self.prefix}{logical}", self.prefix)

    def _path(self, key: str) -> Path:
        normalized = normalize_key(key, self.prefix)
        path = (self._root / normalized).resolve()
        root = self._root.resolve()
        if root != path and root not in path.parents:
            raise StorageError(f"storage key escapes root: {key!r}")
        return path

    async def put(self, key: str, data: bytes) -> None:
        def _write():
            path = self._path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        await asyncio.to_thread(_write)

    async def get(self, key: str) -> bytes:
        def _read():
            path = self._path(key)
            if not path.is_file():
                raise StorageError(f"object not found: {key}")
            return path.read_bytes()
        return await asyncio.to_thread(_read)

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(lambda: self._path(key).is_file())

    async def delete(self, key: str) -> None:
        def _delete():
            path = self._path(key)
            if path.is_file():
                path.unlink()
        await asyncio.to_thread(_delete)

    async def list(self, prefix_key: str) -> list[str]:
        def _list():
            # prefix_key 可为目录前缀(以 / 结尾或完整 key 前缀)
            base = (self._root / prefix_key.strip("/")).resolve()
            if not base.exists():
                return []
            root = self._root.resolve()
            out = []
            files = [base] if base.is_file() else sorted(base.rglob("*"))
            for p in files:
                if p.is_file():
                    out.append(str(p.relative_to(root)).replace("\\", "/"))
            return out
        return await asyncio.to_thread(_list)
