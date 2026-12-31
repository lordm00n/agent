"""AGENTS.md 生命周期:发布到对象存储、run 开始注入沙箱、run 结束回写。

对象存储是真源,DB 的 agents_md_hash 是指针,沙箱 /workspace/AGENTS.md 是可改
工作副本;同步按内容哈希在 run 边界结算,不拦截工具调用。key 哈希寻址:
agents/{agent_id}/{sha256}/AGENTS.md,先传对象后切指针。旧 hash 可能仍有在途读者,
也可能被再次引用,仅允许停写、排空后按 DB 引用延迟回收。
"""

import asyncio
import hashlib
import json
import logging

from server.db import agents as agent_store
from server.storage.base import StorageError, put_verified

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
    if not await storage.exists(key) or await storage.get(key) != data:
        await put_verified(storage, key, data)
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


async def _read_marker(workspace) -> str | None:
    """marker 里记的已同步 hash;缺失/损坏/属主不符返回 None(视为未受管)。"""
    try:
        data = json.loads(await workspace.read_text(MARKER))
        return data["content_hash"] if isinstance(data, dict) and isinstance(data.get("content_hash"), str) else None
    except json.JSONDecodeError:
        return None


async def _local_snapshot(workspace) -> tuple[str | None, bytes | None]:
    present = await workspace.existing(MARKER, FILE)
    async with asyncio.TaskGroup() as tg:
        marker = tg.create_task(_read_marker(workspace)) if MARKER in present else None
        local = tg.create_task(workspace.read_bytes(FILE)) if FILE in present else None
    return marker.result() if marker else None, local.result() if local else None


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


async def sync_down(workspace, storage, session_factory, agent_id: str) -> tuple[str, str, str]:
    """返回 (正文, 本地基线, 同步时的 DB 指针);不能再读一次把后来的远端编辑当成本轮基线。"""
    async with asyncio.TaskGroup() as tg:
        pointer = tg.create_task(_remote_hash(session_factory, agent_id))
        snapshot = tg.create_task(_local_snapshot(workspace))
    remote = pointer.result()
    marker, local = snapshot.result()
    local_hash = _sha(local) if local is not None else None

    if local is not None and marker is not None and local_hash not in (marker, remote):
        # 脏副本:补交后本地可能被胜出版覆盖,统一按补交结果重读
        remote = await sync_up(workspace, storage, session_factory, agent_id, marker, remote)
        local = await _local_bytes(workspace)
        if local is None:
            return "", remote, remote
        try:
            return local.decode("utf-8"), _sha(local), remote
        except UnicodeDecodeError:
            return "", _sha(local), remote

    if not remote:
        if marker is not None:
            # 远端已清空,上面已处理过脏副本;不要把受管旧版当成项目自带文件。
            if local is not None:
                await workspace.delete_file(FILE)
            await workspace.delete_file(MARKER)
            return "", "", ""
        if local is None:
            logger.info("AGENTS.md not found for agent %s: not configured on agent and absent in workspace", agent_id)
            return "", "", ""
        try:
            return local.decode("utf-8"), local_hash, ""
        except UnicodeDecodeError:
            return "", local_hash, ""
    if local_hash == remote:
        if marker != remote:
            await _write_marker(workspace, remote)
        return local.decode("utf-8"), remote, remote
    if local is not None and marker is None:
        # 未受管同名项目文件:不覆盖,prompt 用远端正文
        logger.warning("AGENTS.md for agent %s shadowed by unmanaged workspace file", agent_id)
        return await fetch_agents_md(storage, agent_id, remote), remote, remote
    text = await fetch_agents_md(storage, agent_id, remote)
    await workspace.write_text(FILE, text)
    await _write_marker(workspace, remote)
    return text, remote, remote


async def sync_up(workspace, storage, session_factory, agent_id: str, base_hash: str, remote_hash: str) -> str:
    """把沙箱相对 base 的改动回写;返回最终 DB 指针。上传失败留脏待下轮补交。"""
    marker, local = await _local_snapshot(workspace)

    if local is None:
        if marker is None or not remote_hash:
            return remote_hash  # 未受管/无远端:删除与本地无关,不碰指针
        try:
            if await _cas(session_factory, agent_id, base_hash, ""):
                await workspace.delete_file(MARKER)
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
        # marker 可被另一实例刷新,不能据此推进 CAS 基线。补交时 sync_down 已把原 marker 作 base 传入。
        expected = base_hash if marker is not None else remote_hash
        won = await _cas(session_factory, agent_id, expected, new_hash)
    except Exception:
        logger.exception("agents_md pointer update failed for agent %s", agent_id)
        return remote_hash
    if not won:
        logger.warning("AGENTS.md conflict for agent %s; local copy saved to %s", agent_id, CONFLICT)
        try:
            await workspace.write_text(CONFLICT, text)
        except Exception:
            logger.exception("failed to save AGENTS.md conflict copy for agent %s", agent_id)
            raise  # 未保住冲突副本时禁止用胜出版覆盖本地修改
        return await _align_to_winner(workspace, storage, session_factory, agent_id)
    await _write_marker(workspace, new_hash)
    return new_hash
