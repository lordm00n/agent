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
