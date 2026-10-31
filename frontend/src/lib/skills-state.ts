/*
Skills 页纯逻辑:列表搜索、SKILL.md 前端预校验、Agent 绑定选择。
绑定只在前端攒成 [{skill_id, version_id}],随 Agent 保存一并提交;
版本锁定语义(发布不自动升级)在后端,此处只负责选/删/改版本。
*/

import type { SkillBindingInput, SkillFile, SkillSummary } from './types'

export type FileTreeNode =
  | { kind: 'file'; name: string; path: string; file: SkillFile }
  | { kind: 'folder'; name: string; path: string; children: FileTreeNode[] }

/** 把后端平铺的相对路径组装成文件夹树;节点顺序按路径首次出现,名称只取本级。 */
export function buildFileTree(files: SkillFile[]): FileTreeNode[] {
  const root: FileTreeNode[] = []
  for (const file of files) {
    const parts = file.path.split('/').filter(Boolean)
    let children = root
    let prefix = ''
    parts.forEach((part, i) => {
      prefix = prefix ? `${prefix}/${part}` : part
      if (i === parts.length - 1) {
        children.push({ kind: 'file', name: part, path: file.path, file })
      } else {
        let folder = children.find(
          (n): n is Extract<FileTreeNode, { kind: 'folder' }> => n.kind === 'folder' && n.name === part,
        )
        if (!folder) {
          folder = { kind: 'folder', name: part, path: prefix, children: [] }
          children.push(folder)
        }
        children = folder.children
      }
    })
  }
  return root
}

/** 搜索:名称与描述不区分大小写子串匹配,空查询原样返回。 */
export function filterSkills(skills: SkillSummary[], query: string): SkillSummary[] {
  const q = query.trim().toLowerCase()
  if (!q) return skills
  return skills.filter(
    (s) => s.name.toLowerCase().includes(q) || s.description.toLowerCase().includes(q),
  )
}

/** 未被绑定的可添加 skill(已绑定的不再出现在添加列表里)。 */
export function unboundSkills(
  skills: SkillSummary[],
  bindings: SkillBindingInput[],
): SkillSummary[] {
  const bound = new Set(bindings.map((b) => b.skill_id))
  return skills.filter((s) => !bound.has(s.id) && s.latest_version !== null)
}

/** 添加绑定:默认绑最新版本;已绑或无版本时原样返回。 */
export function addBinding(
  bindings: SkillBindingInput[],
  skill: SkillSummary,
): SkillBindingInput[] {
  if (!skill.latest_version || bindings.some((b) => b.skill_id === skill.id)) return bindings
  return [...bindings, { skill_id: skill.id, version_id: skill.latest_version.id }]
}

/** 移除一个绑定。 */
export function removeBinding(
  bindings: SkillBindingInput[],
  skillId: string,
): SkillBindingInput[] {
  return bindings.filter((b) => b.skill_id !== skillId)
}

/** 把某个绑定切换到指定版本(显式升级/降级,保存后下个 run 生效)。 */
export function setBindingVersion(
  bindings: SkillBindingInput[],
  skillId: string,
  versionId: string,
): SkillBindingInput[] {
  return bindings.map((b) => (b.skill_id === skillId ? { ...b, version_id: versionId } : b))
}

const NAME_RE = /^[a-z0-9-]+$/

/** SKILL.md 前端预校验(保存/发布前即时反馈;后端严格校验是最终防线)。 */
export function validateSkillMarkdown(content: string): string | null {
  if (!content.startsWith('---')) return 'SKILL.md 缺少 frontmatter(--- 包裹的 name/description)'
  const end = content.indexOf('\n---', 3)
  if (end === -1) return 'SKILL.md frontmatter 未闭合'
  const fields: Record<string, string> = {}
  for (const line of content.slice(3, end).split('\n')) {
    const idx = line.indexOf(':')
    if (idx > 0) fields[line.slice(0, idx).trim()] = line.slice(idx + 1).trim()
  }
  if (!fields.description) return 'SKILL.md 缺少 description'
  const name = fields.name ?? ''
  if (!NAME_RE.test(name) || name.startsWith('-') || name.endsWith('-') || name.includes('--') || name.length > 64)
    return `skill 名称不合法:${name || '(空)'}`
  return null
}

/** 短 hash 展示:a91f… 取前 4 位。 */
export function shortHash(hash: string): string {
  return hash ? hash.slice(0, 4) : '—'
}

/** ISO 时间 → 「10月28日」;空/非法返回占位。 */
export function formatMonthDay(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : `${d.getMonth() + 1}月${d.getDate()}日`
}
