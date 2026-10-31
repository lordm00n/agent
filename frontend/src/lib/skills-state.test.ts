/*
skills-state.ts 单测:搜索过滤、绑定增删改(默认绑最新、重复不加)、
SKILL.md 预校验三类问题、hash/日期展示格式。
*/

import { expect, it } from 'vitest'

import {
  addBinding,
  buildFileTree,
  filterSkills,
  formatMonthDay,
  removeBinding,
  setBindingVersion,
  shortHash,
  unboundSkills,
  validateSkillMarkdown,
} from './skills-state'
import type { SkillSummary } from './types'

const skill = (id: string, name: string, versionId: string | null): SkillSummary => ({
  id,
  name,
  description: `${name} desc`,
  status: 'active',
  latest_version: versionId
    ? { id: versionId, skill_id: id, version_no: 1, content_hash: 'abcdef', file_count: 1, size_bytes: 10, published_at: null }
    : null,
  binding_count: 0,
  has_draft: false,
  updated_at: null,
})

// 场景 1:搜索按名称/描述子串过滤,空查询原样返回
it('filters skills by name or description', () => {
  const skills = [skill('1', 'pdf-tools', 'v1'), skill('2', 'sql-helper', 'v2')]
  expect(filterSkills(skills, '')).toBe(skills)
  expect(filterSkills(skills, 'PDF').map((s) => s.id)).toEqual(['1'])
  expect(filterSkills(skills, 'helper desc').map((s) => s.id)).toEqual(['2'])
})

// 场景 2:添加绑定默认锁最新版本;已绑不重复添加;无版本不可添加也不出现在候选里
it('adds binding at latest version and dedupes', () => {
  const a = skill('1', 'pdf-tools', 'v1')
  const noVer = skill('3', 'empty', null)
  const once = addBinding([], a)
  expect(once).toEqual([{ skill_id: '1', version_id: 'v1' }])
  expect(addBinding(once, a)).toBe(once)
  expect(addBinding([], noVer)).toEqual([])
  expect(unboundSkills([a, noVer], once)).toEqual([])
})

// 场景 3:改绑版本与移除绑定只影响目标 skill
it('updates and removes a single binding', () => {
  const bindings = [
    { skill_id: '1', version_id: 'v1' },
    { skill_id: '2', version_id: 'v9' },
  ]
  expect(setBindingVersion(bindings, '1', 'v3')[0].version_id).toBe('v3')
  expect(removeBinding(bindings, '2')).toEqual([{ skill_id: '1', version_id: 'v1' }])
})

// 场景 4:SKILL.md 预校验 —— 合法通过;缺 description、坏 name、无 frontmatter 分别报问题
it('validates SKILL.md frontmatter', () => {
  expect(validateSkillMarkdown('---\nname: demo\ndescription: D.\n---\nbody')).toBeNull()
  expect(validateSkillMarkdown('no header')).toMatch(/frontmatter/)
  expect(validateSkillMarkdown('---\nname: demo\n---\nbody')).toMatch(/description/)
  expect(validateSkillMarkdown('---\nname: Bad--Name\ndescription: D.\n---\nbody')).toMatch(/不合法/)
})

// 场景 5:文件路径按目录组装成树 —— 同目录文件归到一个文件夹节点,节点只显示本级名称,文件保留完整路径
it('builds a folder tree from flat paths', () => {
    const file = (path: string) => ({ path, size: 1, sha256: '', is_text: true, content: '' })
    const tree = buildFileTree([
      file('SKILL.md'),
      file('references/pdf-layout.md'),
      file('references/examples.md'),
      file('scripts/extract.py'),
    ])
    expect(tree.map((n) => [n.kind, n.name])).toEqual([
      ['file', 'SKILL.md'],
      ['folder', 'references'],
      ['folder', 'scripts'],
    ])
    const refs = tree[1]
    expect(refs.kind).toBe('folder')
    if (refs.kind === 'folder') {
      expect(refs.path).toBe('references')
      expect(refs.children.map((n) => [n.name, n.path])).toEqual([
        ['pdf-layout.md', 'references/pdf-layout.md'],
        ['examples.md', 'references/examples.md'],
      ])
    }
})

// 场景 6:展示格式 —— hash 取前 4 位,日期转「M月d日」,空值占位
it('formats hash and month-day', () => {
  expect(shortHash('a91fbc')).toBe('a91f')
  expect(formatMonthDay('2026-10-28T00:00:00')).toBe('10月28日')
  expect(formatMonthDay(null)).toBe('—')
})
