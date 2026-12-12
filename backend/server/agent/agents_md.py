"""AGENTS.md 生命周期:发布到对象存储、run 开始注入沙箱、run 结束回写。

对象存储是真源,DB 的 agents_md_hash 是指针,沙箱 /workspace/AGENTS.md 是可改
工作副本;同步按内容哈希在 run 边界结算,不拦截工具调用。key 哈希寻址:
agents/{agent_id}/{sha256}/AGENTS.md,先传对象后切指针。
"""

import hashlib
import json
import logging

from server.db import agents as agent_store
from server.storage.base import StorageError

logger = logging.getLogger(__name__)

MAX_CHARS = 32_000
FILE = "AGENTS.md"
MARKER = ".agents/.managed-agents-md.json"
CONFLICT = "AGENTS.md.conflict"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def agents_md_key(storage, agent_id: str, content_hash: str) -> str:
    return storage.full_key(f"agents/{agent_id}/{content_hash}/AGENTS.md")


async def publish_agents_md(storage, agent_id: str, content: str) -> str:
    """校验并上传正文(哈希寻址,已存在跳过),返回 content_hash;不碰 DB 指针。"""
    if storage is None:
        raise StorageError("object storage is not configured")
    if len(content) > MAX_CHARS:
        raise ValueError(f"AGENTS.md exceeds {MAX_CHARS} characters")
    data = content.encode("utf-8")
    content_hash = _sha(data)
    key = agents_md_key(storage, agent_id, content_hash)
    if not await storage.exists(key):
        await storage.put(key, data)
    return content_hash


async def fetch_agents_md(storage, agent_id: str, content_hash: str) -> str:
    """按 hash 下载正文;空 hash 返回空串,哈希不符或坏 UTF-8 抛 StorageError。"""
    if not content_hash:
        return ""
    if storage is None:
        raise StorageError("object storage is not configured")
    data = await storage.get(agents_md_key(storage, agent_id, content_hash))
    if _sha(data) != content_hash:
        raise StorageError(f"AGENTS.md hash mismatch for agent {agent_id}")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise StorageError(f"AGENTS.md is not valid UTF-8 for agent {agent_id}") from e


async def delete_agents_md_object(storage, agent_id: str, content_hash: str) -> None:
    if storage is not None and content_hash:
        await storage.delete(agents_md_key(storage, agent_id, content_hash))


async def _read_marker(workspace) -> str | None:
    """marker 里记的已同步 hash;缺失/损坏/属主不符返回 None(视为未受管)。"""
    if not await workspace.exists(MARKER):
        return None
    try:
        data = json.loads(await workspace.read_text(MARKER))
        return data["content_hash"] if isinstance(data, dict) and isinstance(data.get("content_hash"), str) else None
    except Exception:
        return None


async def _write_marker(workspace, content_hash: str) -> None:
    await workspace.write_text(MARKER, json.dumps({"content_hash": content_hash}))


async def _local_bytes(workspace) -> bytes | None:
    return await workspace.read_bytes(FILE) if await workspace.exists(FILE) else None


async def _remote_hash(session_factory, agent_id: str) -> str:
    async with session_factory() as s:
        agent = await agent_store.get_agent(s, agent_id)
    return agent.agents_md_hash if agent else ""


async def _cas(session_factory, agent_id: str, expected: str, new: str) -> bool:
    async with session_factory() as s:
        return await agent_store.set_agents_md_hash(s, agent_id, expected, new)


async def _align_to_winner(workspace, storage, session_factory, agent_id: str) -> str:
    """冲突收尾:沙箱对齐 DB 当前胜出版(无胜出则删本地与 marker),返回胜出 hash。"""
    winner = await _remote_hash(session_factory, agent_id)
    if not winner:
        if await workspace.exists(FILE):
            await workspace.delete_file(FILE)
        if await workspace.exists(MARKER):
            await workspace.delete_file(MARKER)
        return ""
    await workspace.write_text(FILE, await fetch_agents_md(storage, agent_id, winner))
    await _write_marker(workspace, winner)
    return winner


async def sync_down(workspace, storage, session_factory, agent_id: str) -> tuple[str, str]:
    """注入沙箱并返回 (prompt 正文, base_hash);脏本地(上次回写失败)先补交。"""
    remote = await _remote_hash(session_factory, agent_id)
    marker = await _read_marker(workspace)
    local = await _local_bytes(workspace)
    local_hash = _sha(local) if local is not None else None

    if local is not None and marker is not None and local_hash not in (marker, remote):
        # 脏副本:补交后本地可能被胜出版覆盖,统一按补交结果重读
        await sync_up(workspace, storage, session_factory, agent_id, marker, remote)
        local = await _local_bytes(workspace)
        if local is None:
            return "", await _remote_hash(session_factory, agent_id)
        try:
            return local.decode("utf-8"), _sha(local)
        except UnicodeDecodeError:
            return "", _sha(local)

    if not remote:
        if local is None:
            logger.info("AGENTS.md not found for agent %s: not configured on agent and absent in workspace", agent_id)
            return "", ""
        try:
            return local.decode("utf-8"), local_hash
        except UnicodeDecodeError:
            return "", local_hash
    if local_hash == remote:
        if marker != remote:
            await _write_marker(workspace, remote)
        return local.decode("utf-8"), remote
    if local is not None and marker is None:
        # 未受管同名项目文件:不覆盖,prompt 用远端正文
        logger.warning("AGENTS.md for agent %s shadowed by unmanaged workspace file", agent_id)
        return await fetch_agents_md(storage, agent_id, remote), remote
    text = await fetch_agents_md(storage, agent_id, remote)
    await workspace.write_text(FILE, text)
    await _write_marker(workspace, remote)
    return text, remote


async def sync_up(workspace, storage, session_factory, agent_id: str, base_hash: str, remote_hash: str) -> str:
    """把沙箱相对 base 的改动回写;返回最终 DB 指针。失败不抛:留脏待下轮补交。"""
    marker = await _read_marker(workspace)
    local = await _local_bytes(workspace)

    if local is None:
        if marker is None or not remote_hash:
            return remote_hash  # 未受管/无远端:删除与本地无关,不碰指针
        try:
            if await _cas(session_factory, agent_id, remote_hash, ""):
                await workspace.delete_file(MARKER)
                try:
                    await delete_agents_md_object(storage, agent_id, remote_hash)
                except Exception:
                    logger.warning("failed to delete old AGENTS.md object for agent %s", agent_id, exc_info=True)
                return ""
        except Exception:
            logger.exception("agents_md clear failed for agent %s", agent_id)
            return remote_hash
        return await _align_to_winner(workspace, storage, session_factory, agent_id)

    local_hash = _sha(local)
    if local_hash == base_hash:
        return remote_hash
    if marker is None and remote_hash:
        return remote_hash  # 未受管项目文件(遮蔽或已对齐),编辑归项目,不采纳
    try:
        text = local.decode("utf-8")
        if len(text) > MAX_CHARS:
            raise ValueError(f"AGENTS.md exceeds {MAX_CHARS} characters")
        new_hash = await publish_agents_md(storage, agent_id, text)
    except Exception:
        logger.exception("agents_md upload failed for agent %s; keeping local dirty copy", agent_id)
        return remote_hash
    try:
        won = await _cas(session_factory, agent_id, remote_hash, new_hash)
    except Exception:
        logger.exception("agents_md pointer update failed for agent %s", agent_id)
        return remote_hash
    if not won:
        logger.warning("AGENTS.md conflict for agent %s; local copy saved to %s", agent_id, CONFLICT)
        try:
            await workspace.write_text(CONFLICT, text)
        except Exception:
            logger.exception("failed to save AGENTS.md conflict copy for agent %s", agent_id)
        return await _align_to_winner(workspace, storage, session_factory, agent_id)
    await _write_marker(workspace, new_hash)
    if remote_hash and remote_hash != new_hash:
        try:
            await delete_agents_md_object(storage, agent_id, remote_hash)
        except Exception:
            logger.warning("failed to delete old AGENTS.md object for agent %s", agent_id, exc_info=True)
    return new_hash
