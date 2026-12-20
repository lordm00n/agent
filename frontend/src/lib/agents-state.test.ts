/*
agents-state.ts 单测:列表搜索过滤与表单校验(信任边界)。
校验上限对齐 helper 文案:名称必填 ≤50,AGENTS.md ≤32000。
*/

import { expect, it } from 'vitest'

import {
  addLocalDir,
  filterAgents,
  removeLocalDir,
  validateAgentForm,
  validateLocalDirInput,
} from './agents-state'
import type { Agent } from './types'

const agents: Agent[] = [
  { id: 'agt_transl03', name: '翻译官', agents_md_hash: 'h1', is_default: false },
  { id: 'agt_default_01', name: '通用助手', agents_md_hash: '', is_default: true },
]

// 场景 1:空查询(含纯空白)不做过滤,原样返回全部
it('filterAgents returns all for blank query', () => {
  expect(filterAgents(agents, '')).toEqual(agents)
  expect(filterAgents(agents, '   ')).toEqual(agents)
})

// 场景 2:按名称或 ID 子串命中,大小写不敏感
it('filterAgents matches name or id case-insensitively', () => {
  expect(filterAgents(agents, '翻译')).toEqual([agents[0]])
  expect(filterAgents(agents, 'AGT_DEFAULT')).toEqual([agents[1]])
  expect(filterAgents(agents, '通用')).toEqual([agents[1]])
  expect(filterAgents(agents, '不存在')).toEqual([])
})

// 场景 3:名称必填 —— 空与纯空白都拒绝(后端 min_length=1 的前端对应)
it('validateAgentForm rejects blank names', () => {
  expect(validateAgentForm('', '').name).toBe('名称必填')
  expect(validateAgentForm('  ', '').name).toBe('名称必填')
})

// 场景 4:长度上限 —— 名称 50、AGENTS.md 32000,超限给出与 helper 文案一致的错误
it('validateAgentForm enforces length limits', () => {
  expect(validateAgentForm('a'.repeat(51), '').name).toBe('最多 50 个字符')
  expect(validateAgentForm('a', 'b'.repeat(32001)).agentsMd).toBe('最多 32000 个字符')
})

// 场景 5:合法表单返回空对象(无错误)
it('validateAgentForm passes valid input', () => {
  expect(validateAgentForm('翻译官', '你负责翻译')).toEqual({})
})

// 场景 6:本地目录输入校验 —— 拒绝空串、相对路径与 ~ 路径,接受以 / 开头的绝对路径
it('validateLocalDirInput requires an absolute path without tilde', () => {
  expect(validateLocalDirInput('')).toBeTruthy()
  expect(validateLocalDirInput('   ')).toBeTruthy()
  expect(validateLocalDirInput('relative/path')).toBeTruthy()
  expect(validateLocalDirInput('~/projects/app')).toBeTruthy()
  expect(validateLocalDirInput('/Users/dev/app')).toBeNull()
})

// 场景 7:本地目录增删 —— 规范化尾部斜杠并保序去重,支持按路径移除
it('addLocalDir deduplicates preserving order and removeLocalDir removes target', () => {
  let dirs = addLocalDir([], '/Users/dev/app/')
  dirs = addLocalDir(dirs, '/Users/dev/other')
  dirs = addLocalDir(dirs, '/Users/dev/app')
  expect(dirs).toEqual(['/Users/dev/app', '/Users/dev/other'])
  expect(addLocalDir([], '/')).toEqual(['/'])
  expect(removeLocalDir(dirs, '/Users/dev/app')).toEqual(['/Users/dev/other'])
})

// 场景 8:编排目标增删与候选过滤 —— 自动排除当前 Agent 自身与已选目标,支持保序去重添加与移除
it('manages orchestration target selection while excluding self and duplicates', async () => {
  const { addOrchestrationTarget, removeOrchestrationTarget, selectableOrchestrationAgents } = await import(
    './agents-state'
  )
  const pool: Agent[] = [
    { id: 'a_self', name: '通用助手', agents_md_hash: '', is_default: true },
    { id: 'a_rev', name: '代码审查专家', agents_md_hash: '', is_default: false },
    { id: 'a_doc', name: '文档撰写助手', agents_md_hash: '', is_default: false },
  ]
  expect(selectableOrchestrationAgents(pool, 'a_self', []).map((a) => a.id)).toEqual(['a_rev', 'a_doc'])
  let selected = addOrchestrationTarget([], 'a_self', 'a_self')
  expect(selected).toEqual([])
  selected = addOrchestrationTarget(selected, 'a_rev', 'a_self')
  selected = addOrchestrationTarget(selected, 'a_rev', 'a_self')
  expect(selected).toEqual(['a_rev'])
  expect(selectableOrchestrationAgents(pool, 'a_self', selected).map((a) => a.id)).toEqual(['a_doc'])
  expect(removeOrchestrationTarget(selected, 'a_rev')).toEqual([])
})
