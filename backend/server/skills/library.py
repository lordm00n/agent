"""Skills 中央库:导入 ZIP、草稿编辑、发布新版本(spec §4/§7)。

权威分工:DB 管元数据/关系,对象存储管文件本体。对象先落稳并复核、DB 后记账;
已发布版本不可变,发布不自动升级任何 Agent。校验严格:任一 skill 不合法整批拒绝。
"""

import hashlib
import io
import json
import tarfile
import zipfile
from datetime import datetime, timezone

from server.db import skills as store
from server.db.models import Skill, SkillDraft, SkillVersion
from server.storage.base import StorageError

from .loader import Skill as ParsedSkill
from .loader import parse_skill_text, validate_skill_text

MAX_ZIP_BYTES = 20 * 1024 * 1024
TEXT_SUFFIXES = {".md", ".txt", ".py", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".sh", ".csv", ".html", ".css"}


class RevisionConflict(Exception):
    """草稿 revision 不符 —— 路由转 409。"""


class PublishConflict(Exception):
    """发布前置条件不满足(无变更 / base 已非最新)—— 路由转 409。"""


def is_text_path(path: str) -> bool:
    lower = path.lower()
    return any(lower.endswith(s) for s in TEXT_SUFFIXES) or lower.rsplit("/", 1)[-1] in {"SKILL.md", "LICENSE"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_manifest(files: dict[str, bytes], parsed: ParsedSkill) -> dict:
    entries = [
        {"path": p, "size": len(files[p]), "sha256": _sha(files[p])}
        for p in sorted(files)
    ]
    return {"name": parsed.name, "description": parsed.description, "files": entries}


def manifest_hash_of(manifest: dict) -> str:
    return _sha(json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode())


def build_artifact(files: dict[str, bytes]) -> bytes:
    """规范化 tar.gz:文件按路径排序、mtime/属主清零 —— 同内容同字节,哈希可复核。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(files):
            data = files[path]
            info = tarfile.TarInfo(name=path)
            info.size = len(data)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def unpack_artifact(data: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            name = member.name.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ValueError(f"unsafe path in artifact: {member.name!r}")
            extracted = tar.extractfile(member)
            if extracted is not None:
                files[name] = extracted.read()
    return files


def validate_files(files: dict[str, bytes], fallback_name: str = "") -> ParsedSkill:
    """严格校验一组 skill 文件:必须含可解析的 SKILL.md。"""
    if "SKILL.md" not in files:
        raise ValueError("skill is missing SKILL.md")
    try:
        text = files["SKILL.md"].decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError("SKILL.md is not valid UTF-8") from e
    return validate_skill_text(text, fallback_name=fallback_name)


def _safe_zip_entries(data: bytes) -> dict[str, bytes]:
    if len(data) > MAX_ZIP_BYTES:
        raise ValueError(f"zip too large: {len(data)} bytes (max {MAX_ZIP_BYTES})")
    files: dict[str, bytes] = {}
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise ValueError("uploaded file is not a valid ZIP") from e
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if info.is_dir() or not name or name.startswith("/") or ".." in name.split("/"):
            if info.is_dir():
                continue
            raise ValueError(f"unsafe path in zip: {info.filename!r}")
        if name.startswith("__MACOSX/") or name.rsplit("/", 1)[-1].startswith("."):
            continue
        files[name] = zf.read(info)
    if not files:
        raise ValueError("zip contains no files")
    return files


def group_skills(files: dict[str, bytes]) -> list[tuple[str, dict[str, bytes]]]:
    """把扁平文件表按 SKILL.md 所在目录分组;含 SKILL.md 的目录即 skill 根,不再深入。"""
    skill_md_dirs = sorted(
        {p.rsplit("/", 1)[0] if "/" in p else "" for p in files if p.rsplit("/", 1)[-1] == "SKILL.md"},
        key=lambda d: (d.count("/"), d),
    )
    roots: list[str] = []
    for d in skill_md_dirs:
        if any(d == r or d.startswith(r + "/") for r in roots if r):
            continue
        if "" in roots and d != "":
            continue
        roots.append(d)
    if not roots:
        raise ValueError("no SKILL.md found in zip")
    groups = []
    for root in roots:
        prefix = f"{root}/" if root else ""
        owned = {
            p[len(prefix):]: data
            for p, data in files.items()
            if p.startswith(prefix) and p[len(prefix):]
        }
        groups.append((root, owned))
    return groups


async def import_zip(session, storage, data: bytes, user_id: str | None = None):
    """导入 ZIP(可含多个 skill):先整批严格校验,再逐个上传对象并记账。

    返回 [(Skill, SkillVersion, created_new_version)]。同名同 hash 再传幂等。
    """
    all_files = _safe_zip_entries(data)
    prepared = []
    seen_names: set[str] = set()
    for root, files in group_skills(all_files):
        fallback = root.rsplit("/", 1)[-1] if root else ""
        try:
            parsed = validate_files(files, fallback_name=fallback)
        except ValueError as e:
            where = f"{root}/SKILL.md" if root else "SKILL.md"
            raise ValueError(f"{where}: {e}") from e
        if parsed.name in seen_names:
            raise ValueError(f"duplicate skill name in zip: {parsed.name}")
        seen_names.add(parsed.name)
        artifact = build_artifact(files)
        prepared.append((parsed, files, artifact, _sha(artifact)))

    results = []
    for parsed, files, artifact, content_hash in prepared:
        skill = await store.get_skill_by_name(session, parsed.name)
        if skill is not None:
            existing = await store.get_version_by_hash(session, skill.id, content_hash)
            if existing is not None:
                results.append((skill, existing, False))
                continue
        if skill is None:
            skill = Skill(id=Skill.new_id(), name=parsed.name, description=parsed.description, status="active", created_by=user_id)
            store.stage_skill(session, skill)
            await session.flush()
        version = SkillVersion(
            id=SkillVersion.new_id(), skill_id=skill.id,
            version_no=await store.next_version_no(session, skill.id),
            content_hash=content_hash, artifact_key="",
            manifest=build_manifest(files, parsed),
            file_count=len(files), size_bytes=len(artifact), published_by=user_id,
        )
        version.artifact_key = storage.full_key(f"skills/{skill.id}/versions/{version.id}/artifact.tar.gz")
        # 对象先落稳(put 内部 stat 复核),DB 后记账;DB 失败只留孤儿对象
        await storage.put(version.artifact_key, artifact)
        if not await storage.exists(version.artifact_key):
            raise StorageError(f"artifact upload verification failed: {version.artifact_key}")
        skill.description = parsed.description
        skill.name = parsed.name
        store.stage_version(session, version)
        await session.commit()
        # commit 后服务器默认字段(created_at/updated_at/published_at)在无 RETURNING 的
        # 方言(MySQL)上处于过期状态;路由组装响应时同步访问会触发懒加载报 500(数据其实已落库)。
        # 在此显式 refresh,让返回的 ORM 对象可安全读属性。
        await session.refresh(skill)
        await session.refresh(version)
        results.append((skill, version, True))
    return results


async def get_version_files(storage, version: SkillVersion) -> dict[str, bytes]:
    return unpack_artifact(await storage.get(version.artifact_key))


async def _draft_files(storage, draft: SkillDraft) -> dict[str, bytes]:
    keys = await storage.list(draft.storage_prefix)
    files: dict[str, bytes] = {}
    for key in keys:
        rel = key[len(draft.storage_prefix):].lstrip("/")
        if rel:
            files[rel] = await storage.get(key)
    return files


async def create_draft(session, storage, skill_id: str) -> SkillDraft:
    """建草稿:物化当前最新版本文件到 draft 前缀;已有草稿直接返回。"""
    skill = await store.get_skill(session, skill_id)
    if skill is None:
        raise ValueError("skill not found")
    existing = await store.get_draft(session, skill_id)
    if existing is not None:
        return existing
    latest = await store.latest_version(session, skill_id)
    if latest is None:
        raise ValueError("skill has no published version")
    draft = SkillDraft(
        id=SkillDraft.new_id(), skill_id=skill_id, base_version_id=latest.id,
        storage_prefix="", manifest={}, content_hash=latest.content_hash, revision=1,
    )
    draft.storage_prefix = storage.full_key(f"skills/{skill_id}/drafts/{draft.id}/files")
    files = await get_version_files(storage, latest)
    for path in sorted(files):
        await storage.put(f"{draft.storage_prefix}/{path}", files[path])
    parsed = validate_files(files, fallback_name=skill.name)
    draft.manifest = build_manifest(files, parsed)
    store.stage_draft(session, draft)
    await session.commit()
    await session.refresh(draft)  # 同 import_zip:commit 后 refresh,防路由读 updated_at 时懒加载
    return draft


async def _require_draft(session, skill_id: str) -> SkillDraft:
    draft = await store.get_draft(session, skill_id)
    if draft is None:
        raise ValueError("skill has no draft; create one first")
    return draft


def _check_revision(draft: SkillDraft, revision: int) -> None:
    if revision != draft.revision:
        raise RevisionConflict(f"draft revision conflict: expected {draft.revision}, got {revision}")


def _safe_rel_path(path: str) -> str:
    name = path.replace("\\", "/").lstrip("/")
    if not name or ".." in name.split("/"):
        raise ValueError(f"invalid file path: {path!r}")
    return name


async def _refresh_draft_manifest(session, storage, draft: SkillDraft) -> SkillDraft:
    files = await _draft_files(storage, draft)
    parsed = parse_skill_text(files.get("SKILL.md", b"").decode("utf-8", errors="replace")) if "SKILL.md" in files else None
    if parsed is not None:
        draft.manifest = build_manifest(files, parsed)
    else:
        draft.manifest = {"name": "", "description": "", "files": [{"path": p, "size": len(files[p]), "sha256": _sha(files[p])} for p in sorted(files)]}
    draft.content_hash = _sha(build_artifact(files)) if files else ""
    draft.revision += 1
    draft.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    await session.commit()
    await session.refresh(draft)  # 同上:commit 后 refresh 再返回
    return draft


async def save_draft_file(session, storage, skill_id: str, path: str, content: bytes, revision: int) -> SkillDraft:
    draft = await _require_draft(session, skill_id)
    _check_revision(draft, revision)
    rel = _safe_rel_path(path)
    await storage.put(f"{draft.storage_prefix}/{rel}", content)
    return await _refresh_draft_manifest(session, storage, draft)


async def delete_draft_file(session, storage, skill_id: str, path: str, revision: int) -> SkillDraft:
    draft = await _require_draft(session, skill_id)
    _check_revision(draft, revision)
    rel = _safe_rel_path(path)
    await storage.delete(f"{draft.storage_prefix}/{rel}")
    return await _refresh_draft_manifest(session, storage, draft)


async def get_draft_files(storage, skill_id: str, draft: SkillDraft) -> dict[str, bytes]:
    return await _draft_files(storage, draft)


async def publish(session, storage, skill_id: str, user_id: str | None = None) -> SkillVersion:
    """发布草稿为下一版本:校验 → 与 base 相同/base 已非最新拒绝 → 对象落稳 → DB 记账 → 删草稿行。"""
    skill = await store.get_skill(session, skill_id)
    if skill is None:
        raise ValueError("skill not found")
    draft = await _require_draft(session, skill_id)
    latest = await store.latest_version(session, skill_id)
    if latest is None or draft.base_version_id != latest.id:
        raise PublishConflict("draft base is no longer the latest version")
    files = await _draft_files(storage, draft)
    parsed = validate_files(files, fallback_name=skill.name)
    artifact = build_artifact(files)
    content_hash = _sha(artifact)
    if content_hash == latest.content_hash:
        raise PublishConflict("draft has no changes compared with the base version")
    if parsed.name != skill.name:
        clash = await store.get_skill_by_name(session, parsed.name)
        if clash is not None and clash.id != skill.id:
            raise PublishConflict(f"skill name already exists: {parsed.name}")
    version = SkillVersion(
        id=SkillVersion.new_id(), skill_id=skill.id,
        version_no=await store.next_version_no(session, skill.id),
        content_hash=content_hash, artifact_key="",
        manifest=build_manifest(files, parsed),
        file_count=len(files), size_bytes=len(artifact), published_by=user_id,
    )
    version.artifact_key = storage.full_key(f"skills/{skill.id}/versions/{version.id}/artifact.tar.gz")
    await storage.put(version.artifact_key, artifact)
    if not await storage.exists(version.artifact_key):
        raise StorageError(f"artifact upload verification failed: {version.artifact_key}")
    skill.name = parsed.name
    skill.description = parsed.description
    store.stage_version(session, version)
    prefix = draft.storage_prefix
    await store.delete_draft_row(session, draft)
    await session.commit()
    await session.refresh(version)  # 路由要读 published_at 等服务器默认字段,commit 后先 refresh
    # 草稿对象异步清理语义:同步尽力删,失败成孤儿可再清理,不回滚已发布版
    for key in await storage.list(prefix):
        try:
            await storage.delete(key)
        except Exception:
            pass
    return version
