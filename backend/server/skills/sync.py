"""Run 前注入同步:把 Agent 绑定的已发布版本物化到 session 沙箱。

期望清单来自 agent_skills;沙箱内 .agents/skills/.managed-skills.json 是实际
状态真源,DB 的 session_skill_states 只是镜像。只删除上次受管且已解绑的目录,
未受管的手工文件保留;受管条目无变化时跳过下载与写入(spec §4.1)。
"""

import hashlib
import json

from .library import build_artifact, unpack_artifact
from .loader import MANIFEST_NAME, SKILLS_REL_ROOT


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def desired_manifest(bindings) -> dict:
    """bindings: [(Skill, SkillVersion)] → 期望受管清单(按 name 排序的规范结构)。"""
    skills = {}
    for skill, version in bindings:
        skills[skill.name] = {
            "skill_id": skill.id,
            "version_id": version.id,
            "version_no": version.version_no,
            "content_hash": version.content_hash,
            "artifact_key": version.artifact_key,
            "files": list((version.manifest or {}).get("files", [])),
        }
    return {"skills": {k: skills[k] for k in sorted(skills)}}


def manifest_hash(manifest: dict) -> str:
    return _sha(json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode())


async def _read_managed(workspace) -> dict:
    path = f"{SKILLS_REL_ROOT}/{MANIFEST_NAME}"
    if not await workspace.exists(path):
        return {"skills": {}}
    try:
        raw = await workspace.read_text(path)
        data = json.loads(raw)
        return data if isinstance(data, dict) and isinstance(data.get("skills"), dict) else {"skills": {}}
    except Exception:
        return {"skills": {}}


async def sync_skills(workspace, storage, bindings) -> dict:
    """同步受管 skills 到沙箱;失败抛异常(调用方据此让 run 在建正式记录前失败)。"""
    desired = desired_manifest(bindings)
    current = await _read_managed(workspace)
    if manifest_hash(current) == manifest_hash(desired):
        return desired  # 无变化:跳过下载与写入
    current_skills = current.get("skills", {})
    # 删已解绑的受管目录;未受管的手工目录不在清单里,不碰
    for name in sorted(set(current_skills) - set(desired["skills"])):
        await workspace.delete_dir(f"{SKILLS_REL_ROOT}/{name}")
    for name, entry in desired["skills"].items():
        if current_skills.get(name) == entry:
            continue  # 该 skill 未变,跳过
        artifact = await storage.get(entry["artifact_key"])
        if _sha(artifact) != entry["content_hash"]:
            raise ValueError(f"artifact hash mismatch for skill {name}")
        files = unpack_artifact(artifact)
        expected = {f["path"]: f for f in entry.get("files", [])}
        if expected:
            if set(files) != set(expected):
                raise ValueError(f"artifact files mismatch manifest for skill {name}")
            for path, meta in expected.items():
                if _sha(files[path]) != meta.get("sha256"):
                    raise ValueError(f"file hash mismatch for skill {name}: {path}")
        # staging 写入 → 替换目标目录 → 最后才更新清单,半成品不算数
        staging = f"{SKILLS_REL_ROOT}/.staging-{name}"
        target = f"{SKILLS_REL_ROOT}/{name}"
        await workspace.delete_dir(staging)
        for path in sorted(files):
            await workspace.write_bytes(f"{staging}/{path}", files[path])
        await workspace.delete_dir(target)
        for path in sorted(files):
            await workspace.move(f"{staging}/{path}", f"{target}/{path}")
        await workspace.delete_dir(staging)
    await workspace.write_text(
        f"{SKILLS_REL_ROOT}/{MANIFEST_NAME}",
        json.dumps(desired, ensure_ascii=False, sort_keys=True, indent=2),
    )
    return desired
