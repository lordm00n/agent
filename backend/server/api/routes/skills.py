"""Skills 库路由:协议层 —— 上传/列表/详情/文件/草稿/发布,规则在 skills/library。"""

import hashlib

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from server.api.deps import get_current_user, get_session
from server.api.library_errors import library_errors
from server.api.schemas.skills import (
    BoundAgentOut,
    DraftFileIn,
    SkillDetailOut,
    SkillDraftOut,
    SkillFileOut,
    SkillFilesOut,
    SkillSummaryOut,
    SkillVersionOut,
)
from server.db import agents as agent_store
from server.db import skills as store
from server.db.models import User
from server.skills import library

router = APIRouter(prefix="/api/v1/skills", dependencies=[Depends(get_current_user)])


def _storage(request: Request):
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        raise HTTPException(status_code=503, detail="文件存储尚未配置，请联系管理员配置后重试。")
    return storage


def _version_out(v) -> SkillVersionOut:
    return SkillVersionOut(id=v.id, skill_id=v.skill_id, version_no=v.version_no, content_hash=v.content_hash,
                           file_count=v.file_count, size_bytes=v.size_bytes, published_at=v.published_at)


async def _summary(session: AsyncSession, skill) -> SkillSummaryOut:
    latest = await store.latest_version(session, skill.id)
    counts = await store.count_bindings_by_skill(session)
    draft = await store.get_draft(session, skill.id)
    return SkillSummaryOut(
        id=skill.id, name=skill.name, description=skill.description, status=skill.status,
        latest_version=_version_out(latest) if latest else None,
        binding_count=counts.get(skill.id, 0), has_draft=draft is not None, updated_at=skill.updated_at,
    )


@router.post("/uploads")
async def upload_skills(request: Request, file: UploadFile, user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session)):
    storage = _storage(request)
    data = await file.read()
    with library_errors():
        results = await library.import_zip(session, storage, data, user_id=user.id)
        return [{"skill": (await _summary(session, skill)).model_dump(mode="json"), "version": _version_out(version).model_dump(mode="json"), "created": created} for skill, version, created in results]


@router.get("", response_model=list[SkillSummaryOut])
async def list_skills(session: AsyncSession = Depends(get_session)):
    return [await _summary(session, s) for s in await store.list_skills(session)]


@router.get("/{skill_id}", response_model=SkillDetailOut)
async def get_skill(skill_id: str, session: AsyncSession = Depends(get_session)):
    skill = await store.get_skill(session, skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail="skill not found")
    summary = await _summary(session, skill)
    versions = await store.list_versions(session, skill_id)
    bindings = []
    for binding, version in await store.list_bindings_for_skill(session, skill_id):
        agent = await agent_store.get_agent(session, binding.agent_id)
        bindings.append(BoundAgentOut(agent_id=binding.agent_id, agent_name=agent.name if agent else "", version_id=version.id, version_no=version.version_no))
    draft = await store.get_draft(session, skill_id)
    return SkillDetailOut(
        **summary.model_dump(), versions=[_version_out(v) for v in versions], bindings=bindings,
        draft=SkillDraftOut(id=draft.id, skill_id=draft.skill_id, base_version_id=draft.base_version_id, revision=draft.revision, content_hash=draft.content_hash, updated_at=draft.updated_at) if draft else None,
    )


@router.get("/{skill_id}/files", response_model=SkillFilesOut)
async def get_skill_files(skill_id: str, request: Request, version_id: str | None = None, draft: bool = False, session: AsyncSession = Depends(get_session)):
    storage = _storage(request)
    skill = await store.get_skill(session, skill_id)
    if skill is None:
        raise HTTPException(status_code=404, detail="skill not found")
    with library_errors():
        if draft:
            d = await store.get_draft(session, skill_id)
            if d is None:
                raise HTTPException(status_code=404, detail="draft not found")
            files = await library.get_draft_files(storage, skill_id, d)
            manifest_files = {f["path"]: f for f in (d.manifest or {}).get("files", [])}
            return SkillFilesOut(source="draft", draft_revision=d.revision, files=[_file_out(p, files[p], manifest_files.get(p, {})) for p in sorted(files)])
        version = await store.get_version(session, version_id) if version_id else await store.latest_version(session, skill_id)
        if version is None or version.skill_id != skill_id:
            raise HTTPException(status_code=404, detail="skill version not found")
        files = await library.get_version_files(storage, version)
        manifest_files = {f["path"]: f for f in (version.manifest or {}).get("files", [])}
        return SkillFilesOut(source="version", version_id=version.id, files=[_file_out(p, files[p], manifest_files.get(p, {})) for p in sorted(files)])


def _file_out(path: str, data: bytes, meta: dict) -> SkillFileOut:
    is_text = library.is_text_path(path)
    content = data.decode("utf-8", errors="replace") if is_text else None
    return SkillFileOut(path=path, size=len(data), sha256=meta.get("sha256") or hashlib.sha256(data).hexdigest(), is_text=is_text, content=content)


@router.post("/{skill_id}/draft", response_model=SkillDraftOut)
async def create_draft(skill_id: str, request: Request, session: AsyncSession = Depends(get_session)):
    storage = _storage(request)
    with library_errors():
        d = await library.create_draft(session, storage, skill_id)
    return SkillDraftOut(id=d.id, skill_id=d.skill_id, base_version_id=d.base_version_id, revision=d.revision, content_hash=d.content_hash, updated_at=d.updated_at)


@router.delete("/{skill_id}/draft", status_code=204)
async def discard_draft(
    skill_id: str, draft_id: str, revision: int = Query(ge=1), session: AsyncSession = Depends(get_session),
):
    with library_errors():
        await library.discard_draft(session, skill_id, draft_id, revision)


@router.put("/{skill_id}/draft/files/{path:path}", response_model=SkillDraftOut)
async def save_draft_file(skill_id: str, path: str, req: DraftFileIn, request: Request, session: AsyncSession = Depends(get_session)):
    storage = _storage(request)
    with library_errors():
        d = await library.save_draft_file(session, storage, skill_id, path, req.content.encode("utf-8"), req.revision, req.draft_id)
    return SkillDraftOut(id=d.id, skill_id=d.skill_id, base_version_id=d.base_version_id, revision=d.revision, content_hash=d.content_hash, updated_at=d.updated_at)


@router.delete("/{skill_id}/draft/files/{path:path}", response_model=SkillDraftOut)
async def delete_draft_file(
    skill_id: str, path: str, request: Request, revision: int = Query(ge=1),
    draft_id: str | None = None, session: AsyncSession = Depends(get_session),
):
    storage = _storage(request)
    with library_errors():
        d = await library.delete_draft_file(session, storage, skill_id, path, revision, draft_id)
    return SkillDraftOut(id=d.id, skill_id=d.skill_id, base_version_id=d.base_version_id, revision=d.revision, content_hash=d.content_hash, updated_at=d.updated_at)


@router.post("/{skill_id}/publish", response_model=SkillVersionOut)
async def publish(
    skill_id: str, request: Request, draft_id: str | None = None, revision: int | None = Query(None, ge=1),
    user: User = Depends(get_current_user), session: AsyncSession = Depends(get_session),
):
    storage = _storage(request)
    with library_errors():
        version = await library.publish(session, storage, skill_id, user_id=user.id, draft_id=draft_id, revision=revision)
    return _version_out(version)
