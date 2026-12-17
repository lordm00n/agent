"""Skills 中央库:导入 ZIP、草稿编辑、发布新版本(spec §4/§7)。

权威分工:DB 管元数据/关系,对象存储管文件本体。对象先落稳并复核、DB 后记账;
已发布版本不可变,发布不自动升级任何 Agent。校验严格:任一 skill 不合法整批拒绝。
"""

import gzip
import hashlib
import io
import json
import tarfile
import zipfile
from datetime import datetime, timezone

from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.exc import StaleDataError

from server.db import skills as store
from server.db.models import Skill, SkillDraft, SkillVersion
from server.db.writes import committing
from server.storage.base import StorageError, put_verified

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


def build_manifest(files: dict[str, bytes], parsed: ParsedSkill | None) -> dict:
    entries = [
        {"path": p, "size": len(files[p]), "sha256": _sha(files[p])}
        for p in sorted(files)
    ]
    return {"name": parsed.name if parsed else "", "description": parsed.description if parsed else "", "files": entries}


def manifest_hash_of(manifest: dict) -> str:
    return _sha(json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode())


def build_artifact(files: dict[str, bytes]) -> bytes:
    """规范化 tar.gz:文件按路径排序、mtime/属主清零 —— 同内容同字节,哈希可复核。"""
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar,
    ):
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
        # 与 storage.normalize_key 保持一致,不能让两份清单条目写进同一个 key。
        name = "/".join(p for p in name.split("/") if p not in ("", "."))
        if not name or name.startswith("__MACOSX/") or name.rsplit("/", 1)[-1].startswith("."):
            continue
        if name in files:
            raise ValueError(f"ZIP 内文件路径重复：{name}。请移除重复文件后重试。")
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
    prepared = {}
    for root, files in group_skills(all_files):
        fallback = root.rsplit("/", 1)[-1] if root else ""
        try:
            parsed = validate_files(files, fallback_name=fallback)
        except ValueError as e:
            where = f"{root}/SKILL.md" if root else "SKILL.md"
            raise ValueError(f"{where}: {e}") from e
        if parsed.name in prepared:
            raise ValueError(f"duplicate skill name in zip: {parsed.name}")
        prepared[parsed.name] = build_manifest(files, parsed), build_artifact(files)

    results = {}
    async with committing(session):
        # 整批按名字固定顺序锁定,避免两个 ZIP 以相反顺序抢锁。响应仍按包内原顺序。
        for name in sorted(prepared):
            skill, new = await store.lock_import_skill(session, name, user_id)
            latest = None if new else await store.latest_version(session, skill.id, lock=True)
            version, created = await _stage_version(session, storage, skill, latest, *prepared[name], user_id)
            await _snapshot(session, skill, version)
            results[name] = (skill, version, created)
    return [results[name] for name in prepared]


async def _snapshot(session, *rows):
    """在释放锁前取服务器默认值并固定响应,避免 commit 后误返回下一位编辑者的 revision。"""
    await session.flush()
    for row in rows:
        await session.refresh(row, with_for_update=True)
        session.expunge(row)


async def _stage_version(session, storage, skill: Skill, latest, manifest, artifact, user_id):
    """调用方已锁 Skill 并当前读 latest。先传唯一对象,失败或回滚不影响任何已发布版。"""
    content_hash = _sha(artifact)
    if latest:
        # 历史 artifact 的 gzip 头含打包时刻;同一清单仍视为原版本。
        if latest.manifest == manifest:
            return latest, False
        existing = await store.get_version_by_hash(session, skill.id, content_hash)
        if existing:
            return existing, False
    version = SkillVersion(
        id=SkillVersion.new_id(), skill_id=skill.id, version_no=latest.version_no + 1 if latest else 1,
        content_hash=content_hash, manifest=manifest,
        file_count=len(manifest["files"]), size_bytes=len(artifact), published_by=user_id,
    )
    version.artifact_key = storage.full_key(f"skills/{skill.id}/versions/{version.id}/artifact.tar.gz")
    await put_verified(storage, version.artifact_key, artifact)
    skill.name = manifest["name"]
    skill.description = manifest["description"]
    return store.stage_version(session, version), True


async def get_version_files(storage, version: SkillVersion) -> dict[str, bytes]:
    data = await storage.get(version.artifact_key)
    if _sha(data) != version.content_hash:
        raise StorageError(f"artifact hash mismatch: {version.id}")
    return unpack_artifact(data)


async def _draft_files(storage, draft: SkillDraft) -> dict[str, bytes]:
    # 以已提交清单为准,不依赖 S3 LIST 可见性;缺文件或内容不符时不能以残缺快照覆盖整份草稿。
    files = {}
    for entry in draft.manifest["files"]:
        path = entry["path"]
        data = await storage.get(f"{draft.storage_prefix}/{path}")
        if _sha(data) != entry["sha256"]:
            raise StorageError(f"draft file hash mismatch: {draft.id}/{path}")
        files[path] = data
    return files


async def _put_snapshot(storage, skill_id, files):
    # 每次尝试独占一个前缀,不能只用 revision:竞争者可能基于同一 revision 同时上传。
    prefix = storage.full_key(f"skills/{skill_id}/drafts/{SkillDraft.new_id()}/files")
    for path, data in files.items():
        _safe_rel_path(path)  # 存量版本也可能含未归一化的路径
        await put_verified(storage, f"{prefix}/{path}", data)
    return prefix


async def create_draft(session, storage, skill_id: str) -> SkillDraft:
    """建草稿:物化当前最新版本文件到 draft 前缀;已有草稿直接返回。"""
    try:
        return await _create_draft_once(session, storage, skill_id)
    except OperationalError as e:
        # 不同 Skill 首次插入可能命中同一间隙;仅对 InnoDB 已回滚的死锁重跑一次。
        if not e.orig.args or e.orig.args[0] != 1213:
            raise
        return await _create_draft_once(session, storage, skill_id)


async def _create_draft_once(session, storage, skill_id: str) -> SkillDraft:
    async with committing(session):
        skill = await store.lock_skill(session, skill_id)
        if skill is None:
            raise ValueError("skill not found")
        draft = await store.get_draft(session, skill_id, lock=True)
        if draft is None:
            latest = await store.latest_version(session, skill_id, lock=True)
            if latest is None:
                raise ValueError("skill has no published version")
            files = await get_version_files(storage, latest)
            parsed = validate_files(files, fallback_name=skill.name)
            draft = SkillDraft(
                id=SkillDraft.new_id(), skill_id=skill_id, base_version_id=latest.id,
                storage_prefix=await _put_snapshot(storage, skill_id, files),
                manifest=build_manifest(files, parsed), content_hash=latest.content_hash,
            )
            store.stage_draft(session, draft)
        await _snapshot(session, draft)
    return draft


_DRAFT_CONFLICT = "草稿已更改或发布。请先复制本地修改，再刷新页面核对后重试。"


async def discard_draft(session, skill_id: str, draft_id: str, revision: int) -> None:
    """只移除用户确认过的那份草稿,快照与其他旧对象一起延迟回收。"""
    async with committing(session):
        if await store.lock_skill(session, skill_id) is None:
            raise ValueError("skill not found")
        draft = await store.get_draft(session, skill_id, lock=True)
        if draft is None or draft.id != draft_id or draft.revision != revision:
            raise RevisionConflict(_DRAFT_CONFLICT)
        await store.delete_draft_row(session, draft)


def _safe_rel_path(path: str) -> str:
    name = path.replace("\\", "/").lstrip("/")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise ValueError(f"invalid file path: {path!r}")
    return name


async def _edit_draft(session, storage, skill_id, path, content: bytes | None, revision, draft_id):
    draft = await store.get_draft(session, skill_id)
    if draft is None or draft.revision != revision or (draft_id is not None and draft.id != draft_id):
        raise RevisionConflict(_DRAFT_CONFLICT)
    rel = _safe_rel_path(path)
    files = await _draft_files(storage, draft)
    if content is None:
        if rel not in files:
            raise ValueError("草稿中没有该文件，请刷新后重试。")
        del files[rel]
    else:
        files[rel] = content
    prefix = await _put_snapshot(storage, skill_id, files)
    parsed = parse_skill_text(files.get("SKILL.md", b"").decode("utf-8", errors="replace"))
    draft.content_hash = _sha(build_artifact(files)) if files else ""
    draft.manifest = build_manifest(files, parsed)
    draft.storage_prefix = prefix
    draft.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        async with committing(session):
            await _snapshot(session, draft)  # flush 用 SkillDraft.version_id_col 做 CAS
    except StaleDataError as e:
        raise RevisionConflict(_DRAFT_CONFLICT) from e
    return draft


async def save_draft_file(session, storage, skill_id: str, path: str, content: bytes, revision: int, draft_id=None) -> SkillDraft:
    return await _edit_draft(session, storage, skill_id, path, content, revision, draft_id)


async def delete_draft_file(session, storage, skill_id: str, path: str, revision: int, draft_id=None) -> SkillDraft:
    return await _edit_draft(session, storage, skill_id, path, None, revision, draft_id)


async def get_draft_files(storage, skill_id: str, draft: SkillDraft) -> dict[str, bytes]:
    return await _draft_files(storage, draft)


async def publish(session, storage, skill_id: str, user_id: str | None = None, *, draft_id=None, revision=None) -> SkillVersion:
    """与导入共用 Skill 锁;按 Skill → draft 顺序当前读,版本与草稿删除一次提交。"""
    async with committing(session):
        skill = await store.lock_skill(session, skill_id)
        if skill is None:
            raise ValueError("skill not found")
        draft = await store.get_draft(session, skill_id, lock=True)
        if (draft is None or (draft_id is not None and draft.id != draft_id)
                or (revision is not None and draft.revision != revision)):
            raise PublishConflict(_DRAFT_CONFLICT)
        latest = await store.latest_version(session, skill_id, lock=True)
        if latest is None or draft.base_version_id != latest.id:
            raise PublishConflict("草稿基于旧版本，请先复制需要保留的修改，刷新后放弃旧草稿，再基于最新版本编辑。")
        files = await _draft_files(storage, draft)
        parsed = validate_files(files, fallback_name=skill.name)
        if parsed.name != skill.name and await store.get_skill_by_name(session, parsed.name):
            raise PublishConflict(f"Skill 名称「{parsed.name}」已被使用，请更换名称后重试。")
        version, created = await _stage_version(
            session, storage, skill, latest, build_manifest(files, parsed), build_artifact(files), user_id,
        )
        if not created:
            raise PublishConflict("相同内容已发布，请修改草稿后再发布，或直接使用已有版本。")
        await store.delete_draft_row(session, draft)
        await _snapshot(session, version)
    return version
