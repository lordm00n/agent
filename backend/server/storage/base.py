"""对象存储抽象:所有 key 必须落在配置前缀内(agent/),拒绝绝对路径与 `..` 越界。

DB 只存完整 key(不存 URL);实际后端 key 由实现按前缀拼装/校验。
"""

from typing import Protocol, runtime_checkable


class StorageError(RuntimeError):
    """存储未配置或后端操作失败的统一错误。"""


def normalize_key(key: str, prefix: str = "agent/") -> str:
    """校验并返回完整 key:必须以 prefix 开头、无 `..`/空段/反斜杠逃逸。"""
    prefix = prefix if prefix.endswith("/") else prefix + "/"
    if not key or key.startswith("/") or "\\" in key:
        raise StorageError(f"invalid storage key: {key!r}")
    parts = [p for p in key.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise StorageError(f"storage key escapes prefix: {key!r}")
    normalized = "/".join(parts)
    if not normalized.startswith(prefix.rstrip("/")) and normalized != prefix.rstrip("/"):
        raise StorageError(f"storage key must start with {prefix!r}: {key!r}")
    # 前缀本身之后必须还有实际路径
    if normalized == prefix.rstrip("/"):
        raise StorageError(f"invalid storage key: {key!r}")
    if not normalized.startswith(prefix):
        raise StorageError(f"storage key must start with {prefix!r}: {key!r}")
    return normalized


@runtime_checkable
class ObjectStorage(Protocol):
    prefix: str

    def full_key(self, logical: str) -> str:
        """逻辑路径(skills/<id>/...) → 完整 key(强制拼前缀)。"""
        ...

    async def put(self, key: str, data: bytes) -> None: ...
    async def get(self, key: str) -> bytes: ...
    async def exists(self, key: str) -> bool: ...
    async def delete(self, key: str) -> None: ...
    async def list(self, prefix_key: str) -> list[str]: ...


async def put_verified(storage: ObjectStorage, key: str, data: bytes) -> None:
    """切换 DB 指针前读回核对;仅检查对象存在不能识别短写。"""
    await storage.put(key, data)
    if await storage.get(key) != data:
        raise StorageError(f"object upload verification failed: {key}")
