/*
Agents 页纯逻辑:列表搜索过滤与表单校验(信任边界:名称必填、长度上限)。
校验上限对齐 helper 文案(名称 ≤50、AGENTS.md ≤32000)。
*/

import type { Agent } from './types'

/** 搜索:名称与 ID 不区分大小写子串匹配,空查询原样返回。 */
export function filterAgents(agents: Agent[], query: string): Agent[] {
  const q = query.trim().toLowerCase()
  if (!q) return agents
  return agents.filter(
    (a) => a.name.toLowerCase().includes(q) || a.id.toLowerCase().includes(q),
  )
}

/** 表单校验:名称必填(trim 后非空)且 ≤50 字符,AGENTS.md ≤32000;无错返回空对象。 */
export function validateAgentForm(
  name: string,
  agentsMd: string,
): { name?: string; agentsMd?: string } {
  const errors: { name?: string; agentsMd?: string } = {}
  const trimmed = name.trim()
  if (!trimmed) errors.name = '名称必填'
  else if (trimmed.length > 50) errors.name = '最多 50 个字符'
  if (agentsMd.length > 32000) errors.agentsMd = '最多 32000 个字符'
  return errors
}

/** 本地目录路径前端校验:强制非空且以 / 开头的绝对路径(不接受相对路径与 ~)。 */
export function validateLocalDirInput(raw: string): string | null {
  const trimmed = raw.trim()
  if (!trimmed) return '请输入绝对路径'
  if (trimmed.startsWith('~') || !trimmed.startsWith('/')) {
    return '请输入以 / 开头的绝对路径（不支持相对路径或 ~）'
  }
  return null
}

function normalizeDirPath(raw: string): string {
  const trimmed = raw.trim()
  if (trimmed === '/') return '/'
  return trimmed.replace(/\/+$/, '')
}

/** 添加本地项目目录:去除多余尾斜杠并保序去重。 */
export function addLocalDir(dirs: string[], path: string): string[] {
  const normalized = normalizeDirPath(path)
  if (!normalized || dirs.includes(normalized)) return dirs
  return [...dirs, normalized]
}

/** 移除指定本地项目目录。 */
export function removeLocalDir(dirs: string[], path: string): string[] {
  return dirs.filter((d) => d !== path)
}

/** 可选编排目标过滤:自动排除当前 Agent 自身与已选目标。 */
export function selectableOrchestrationAgents(
  allAgents: Agent[],
  currentAgentId: string | undefined,
  selectedIds: string[],
): Agent[] {
  const picked = new Set(selectedIds)
  return allAgents.filter((a) => a.id !== currentAgentId && !picked.has(a.id))
}

/** 添加编排目标:禁止自选并保序去重。 */
export function addOrchestrationTarget(
  selectedIds: string[],
  targetId: string,
  currentAgentId?: string,
): string[] {
  if (!targetId || targetId === currentAgentId || selectedIds.includes(targetId)) return selectedIds
  return [...selectedIds, targetId]
}

/** 移除指定编排目标。 */
export function removeOrchestrationTarget(selectedIds: string[], targetId: string): string[] {
  return selectedIds.filter((id) => id !== targetId)
}
