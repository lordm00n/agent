"""共享工作区的文件版本追踪与 Redis 分布式写锁(spec §5)。

每个主 Run 与每个 SubAgent 各持一份 FileVersionTracker;
所有经 read/write/edit 及 codemode 工具代理的修改均通过 FileGuard 走同一锁与全量字节 SHA-256 校验。
"""

import asyncio
import contextvars
import hashlib
import logging
import os
import posixpath
from contextlib import asynccontextmanager
from dataclasses import dataclass

from redis.exceptions import LockError, RedisError

from server.sandbox.workspace import Workspace

logger = logging.getLogger(__name__)

_FILE_LOCK_TTL = 15.0
_FILE_LOCK_ACQUIRE_TIMEOUT = 10.0

# codemode 脚本运行期间绑定独立克隆的 tracker,防止脚本内读写替父模型刷新基线
current_file_tracker: contextvars.ContextVar["FileVersionTracker | None"] = contextvars.ContextVar(
    "current_file_tracker", default=None
)


class FileVersionError(ValueError):
    """带稳定错误码的文件并发/版本保护错误,直接进入工具错误围栏回传模型。"""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class FileObservation:
    exists: bool
    sha256: str = ""
    total_lines: int = 0
    read_ranges: tuple[tuple[int, int], ...] = ()
    lossless: bool = True

    def covers_all(self) -> bool:
        if not self.exists:
            return False
        if self.total_lines <= 0:
            return True
        return self.covers_range(1, self.total_lines)

    def covers_range(self, start: int, end: int) -> bool:
        if not self.exists or start > end:
            return False
        return any(lo <= start and end <= hi for lo, hi in self.read_ranges)


def _merge_ranges(ranges: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    cleaned = sorted((lo, hi) for lo, hi in ranges if lo <= hi)
    if not cleaned:
        return ()
    merged = [cleaned[0]]
    for lo, hi in cleaned[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return tuple(merged)


def _merge_obs(prev: FileObservation | None, incoming: FileObservation) -> FileObservation:
    if (
        prev is not None
        and prev.exists
        and incoming.exists
        and prev.sha256 == incoming.sha256
        and prev.total_lines == incoming.total_lines
        and prev.lossless == incoming.lossless
    ):
        ranges = _merge_ranges([*prev.read_ranges, *incoming.read_ranges])
        return FileObservation(
            exists=True,
            sha256=incoming.sha256,
            total_lines=incoming.total_lines,
            read_ranges=ranges,
            lossless=incoming.lossless,
        )
    return incoming


class FileVersionTracker:
    """单执行者视角的文件已读版本基线;支持工具批内暂存,批末统一提交给下一轮模型。"""

    def __init__(self, initial: dict[str, FileObservation] | None = None):
        self._committed: dict[str, FileObservation] = dict(initial) if initial else {}
        self._staged: dict[str, FileObservation] = {}
        self._batching = False

    def get(self, key: str) -> FileObservation | None:
        return self._committed.get(key)

    def begin_batch(self) -> None:
        self._batching = True

    def end_batch(self) -> None:
        for key, obs in self._staged.items():
            self._committed[key] = _merge_obs(self._committed.get(key), obs)
        self._staged.clear()
        self._batching = False

    def _put(self, key: str, obs: FileObservation) -> None:
        target = self._staged if self._batching else self._committed
        target[key] = _merge_obs(target.get(key), obs)

    def record_read(
        self,
        key: str,
        *,
        sha256: str,
        total_lines: int,
        start_line: int,
        end_line: int,
        lossless: bool,
    ) -> None:
        ranges = ((start_line, end_line),) if total_lines > 0 and start_line <= end_line else ()
        self._put(
            key,
            FileObservation(
                exists=True,
                sha256=sha256,
                total_lines=total_lines,
                read_ranges=ranges,
                lossless=lossless,
            ),
        )

    def record_missing(self, key: str) -> None:
        self._put(key, FileObservation(exists=False))

    def record_written(self, key: str, *, sha256: str, total_lines: int, ranges: tuple[tuple[int, int], ...]) -> None:
        # 写入成功后推进当前执行者自身基线(批内放 staged,批外直接进 committed)
        self._put(
            key,
            FileObservation(
                exists=True,
                sha256=sha256,
                total_lines=total_lines,
                read_ranges=_merge_ranges(list(ranges)),
                lossless=True,
            ),
        )

    def fork(self) -> "FileVersionTracker":
        """给 codemode 脚本克隆当前已提交快照;脚本内读写立即可见且不污染父基线。"""
        return FileVersionTracker(self._committed)


def canonical_file_key(workspace: Workspace, resolved_path: str, lock_scope: str = "") -> str:
    if workspace.mode == "local":
        if os.path.exists(resolved_path) or os.path.islink(resolved_path):
            return f"local:{os.path.realpath(resolved_path)}"
        parent = os.path.realpath(os.path.dirname(resolved_path))
        return f"local:{os.path.join(parent, os.path.basename(resolved_path))}"
    scope = lock_scope or f"ws:{id(workspace)}"
    return f"sandbox:{scope}:{posixpath.normpath(resolved_path)}"


async def _renew_lock(lock, deadline: asyncio.Timeout) -> None:
    loop = asyncio.get_running_loop()
    try:
        while True:
            await asyncio.sleep(lock.timeout / 3)
            started = loop.time()
            await lock.reacquire()
            deadline.reschedule(started + lock.timeout)
    except (RedisError, LockError, OSError):
        logger.warning("file lock renewal failed for %s", lock.name, exc_info=True)
        deadline.reschedule(loop.time())


async def _release_lock(lock, renewer: asyncio.Task) -> None:
    renewer.cancel()
    await asyncio.gather(renewer, return_exceptions=True)
    try:
        async with asyncio.timeout(2):
            await lock.release()
    except (RedisError, LockError, OSError):
        logger.warning("file lock release failed for %s", lock.name, exc_info=True)


@asynccontextmanager
async def file_write_lock(redis_client, lock_key: str, ttl: float = _FILE_LOCK_TTL):
    """按规范文件目标键获取可续期 Redis 分布式互斥锁;Redis 故障 fail-closed 拒写。"""
    if redis_client is None:
        yield
        return
    digest = hashlib.sha256(lock_key.encode("utf-8")).hexdigest()
    try:
        lock = redis_client.lock(f"lock:file:{digest}", timeout=ttl, thread_local=False)
        async with asyncio.timeout(_FILE_LOCK_ACQUIRE_TIMEOUT):
            acquired = await lock.acquire()
        if not acquired:
            raise FileVersionError("FILE_LOCK_UNAVAILABLE", "无法获取文件写锁，未写入，请稍后重试。")
    except FileVersionError:
        raise
    except (RedisError, LockError, TimeoutError, OSError) as exc:
        logger.warning("failed to acquire file write lock for %s", lock_key, exc_info=True)
        raise FileVersionError("FILE_LOCK_UNAVAILABLE", "文件写锁服务暂不可用，未写入，请稍后重试。") from exc

    try:
        async with asyncio.timeout(ttl) as deadline:
            renewer = asyncio.create_task(_renew_lock(lock, deadline))
            yield
    except TimeoutError as exc:
        raise FileVersionError("FILE_LOCK_UNAVAILABLE", "文件写锁租期已失效，请重新 read 确认内容后再试。") from exc
    finally:
        await asyncio.shield(_release_lock(lock, renewer))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decode_bytes(raw: bytes) -> tuple[str, bool]:
    try:
        return raw.decode("utf-8"), True
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), False


def _line_span(full_text: str, idx: int, matched: str) -> tuple[int, int]:
    start_line = full_text[:idx].count("\n") + 1
    body = matched[:-1] if matched.endswith("\n") and len(matched) > 1 else matched
    end_line = start_line + body.count("\n")
    return start_line, end_line


async def _read_current_bytes(workspace: Workspace, resolved: str) -> bytes | None:
    if not await workspace.exists(resolved):
        return None
    try:
        return await workspace.read_bytes(resolved)
    except FileNotFoundError:
        return None


class FileGuard:
    """绑定到一个执行者的文件读写守卫:版本追踪私有,写锁跨实例共享。"""

    def __init__(
        self,
        workspace: Workspace,
        tracker: FileVersionTracker,
        *,
        redis_client=None,
        lock_scope: str = "",
    ):
        self.workspace = workspace
        self._tracker = tracker
        self._redis = redis_client
        self._lock_scope = lock_scope

    @property
    def tracker(self) -> FileVersionTracker:
        return current_file_tracker.get() or self._tracker

    def _key(self, resolved: str) -> str:
        return canonical_file_key(self.workspace, resolved, self._lock_scope)

    async def read(self, path: str, *, offset: int, limit: int, max_lines: int) -> dict:
        resolved = self.workspace.resolve(path)
        key = self._key(resolved)
        raw = await _read_current_bytes(self.workspace, resolved)
        if raw is None:
            self.tracker.record_missing(key)
            raise FileNotFoundError(f"file not found: {resolved}")
        text, lossless = _decode_bytes(raw)
        lines = text.splitlines(keepends=True)
        total_lines = len(lines)
        start = max(offset, 1)
        cap = min(max(limit, 1), max_lines)
        window = lines[start - 1: start - 1 + cap]
        end = start + len(window) - 1 if window else 0
        truncated = total_lines > start - 1 + cap
        self.tracker.record_read(
            key,
            sha256=_sha256(raw),
            total_lines=total_lines,
            start_line=start,
            end_line=end,
            lossless=lossless,
        )
        return {"path": resolved, "content": "".join(window), "truncated": truncated}

    async def write(self, path: str, content: str) -> dict:
        resolved = self.workspace.resolve(path)
        key = self._key(resolved)
        obs = self.tracker.get(key)
        new_bytes = content.encode("utf-8")

        async with file_write_lock(self._redis, key):
            current = await _read_current_bytes(self.workspace, resolved)
            if current is not None:
                if obs is None:
                    raise FileVersionError(
                        "READ_REQUIRED",
                        f"{path} 已存在但当前未读取，未写入。请先 read 文件内容后再决定是否覆盖。",
                    )
                if not obs.exists:
                    raise FileVersionError(
                        "FILE_CHANGED",
                        f"{path} 已被其他执行者创建，未写入。请先 read 最新内容后再判断。",
                    )
                if not obs.lossless:
                    raise FileVersionError(
                        "UNSAFE_DECODE",
                        f"{path} 包含无法无损解码的字节，禁止以文本直接覆盖。",
                    )
                if _sha256(current) != obs.sha256:
                    raise FileVersionError(
                        "FILE_CHANGED",
                        f"{path} 在上次读取后已被其他执行者修改，未写入。请重新 read 最新内容，保留已有修改后再重试。",
                    )
                if not obs.covers_all():
                    raise FileVersionError(
                        "PARTIAL_READ",
                        f"仅读取了 {path} 的部分内容，整文件 write 前请补读同一版本的全部内容，或改用 edit 局部修改。",
                    )
            else:
                if obs is not None and obs.exists:
                    raise FileVersionError(
                        "FILE_DELETED",
                        f"{path} 在读取后已被删除，未写入。请先 read 确认当前状态后再决定是否重新创建。",
                    )

            await self.workspace.write_bytes(resolved, new_bytes)
            new_total = len(content.splitlines(keepends=True))
            full_ranges = ((1, new_total),) if new_total > 0 else ()
            self.tracker.record_written(key, sha256=_sha256(new_bytes), total_lines=new_total, ranges=full_ranges)
            return {"path": resolved, "bytes_written": len(new_bytes)}

    async def edit(self, path: str, old_text: str, new_text: str) -> dict:
        if not old_text:
            raise ValueError("old_text must not be empty")
        resolved = self.workspace.resolve(path)
        key = self._key(resolved)
        obs = self.tracker.get(key)

        async with file_write_lock(self._redis, key):
            current = await _read_current_bytes(self.workspace, resolved)
            if current is None:
                if obs is not None and obs.exists:
                    raise FileVersionError(
                        "FILE_DELETED",
                        f"{path} 在读取后已被删除，未写入。请重新 read 确认后再决定后续操作。",
                    )
                raise FileNotFoundError(f"file not found: {resolved}")

            if obs is None or not obs.exists:
                raise FileVersionError(
                    "READ_REQUIRED",
                    f"{path} 尚未读取，未写入。请先 read 文件内容后再使用 edit。",
                )
            if not obs.lossless:
                raise FileVersionError(
                    "UNSAFE_DECODE",
                    f"{path} 包含无法无损解码的字节，禁止以文本编辑。",
                )
            if _sha256(current) != obs.sha256:
                raise FileVersionError(
                    "FILE_CHANGED",
                    f"{path} 在上次读取后已被其他执行者修改，未写入。请重新 read 最新内容，保留已有修改后再重试。",
                )

            text, lossless = _decode_bytes(current)
            if not lossless:
                raise FileVersionError("UNSAFE_DECODE", f"{path} 包含无法无损解码的字节，禁止以文本编辑。")

            count = text.count(old_text)
            if count == 0:
                raise ValueError(f"old_text not found in {resolved}")
            if count > 1:
                raise ValueError(
                    f"old_text appears {count} times in {resolved}; "
                    "include more surrounding lines to make it unique"
                )

            idx = text.index(old_text)
            start_line, end_line = _line_span(text, idx, old_text)
            if not obs.covers_all() and not obs.covers_range(start_line, end_line):
                raise FileVersionError(
                    "PARTIAL_READ",
                    f"目标片段位于未读取的行({start_line}..{end_line})，请先 read 该区域后再 edit。",
                )

            updated = text.replace(old_text, new_text, 1)
            new_bytes = updated.encode("utf-8")
            await self.workspace.write_bytes(resolved, new_bytes)
            new_total = len(updated.splitlines(keepends=True))
            if obs.covers_all():
                new_ranges = ((1, new_total),) if new_total > 0 else ()
            else:
                _, new_end = _line_span(updated, idx, new_text) if new_text else (start_line, start_line)
                new_ranges = ((start_line, min(new_end, new_total)),) if new_total > 0 else ()
            self.tracker.record_written(key, sha256=_sha256(new_bytes), total_lines=new_total, ranges=new_ranges)
            return {"path": resolved, "applied": True}
