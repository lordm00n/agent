/*
chat-state.ts 单测:验证带 seq 的 SSE 事件 → 会话状态应用规则(session-persistence spec §5/§8):
text_delta 追加/新开 assistant、tool_start 顺序建卡、tool_end 按 id 回填(并行乱序不重排)、
{"error":...} 结果判定失败、seq 去重、done/cancelled/error 终局,以及从 run 历史重建 entries、
标题派生(码点截 10)与相对时间格式。
*/

import { expect, it } from 'vitest'

import {
  applyEvent,
  canSendInConversation,
  createConversation,
  deriveTitle,
  dirBasename,
  entriesFromRuns,
  formatRelativeTime,
  groupConversations,
  resolveAgentForNew,
} from './chat-state'
import type { Conversation, RunRecord } from './types'

const conv = (): Conversation => createConversation('agt_1')

// 场景 1:text_delta 依次追加到同一条 assistant;首条前无打开条目时新建
it('appends text deltas to one assistant entry', () => {
  let c = conv()
  c = applyEvent(c, { type: 'text_delta', seq: 1, content: '你' })
  c = applyEvent(c, { type: 'text_delta', seq: 2, content: '好' })
  expect(c.entries).toHaveLength(1)
  expect(c.entries[0]).toMatchObject({ kind: 'assistant', content: '你好' })
})

// 场景 2:tool_start 后再来的文本必须另起一条 assistant(文本-工具-文本交替)
it('starts a new assistant entry after a tool_start', () => {
  let c = conv()
  c = applyEvent(c, { type: 'text_delta', seq: 1, content: '看下文件' })
  c = applyEvent(c, { type: 'tool_start', seq: 2, id: 't1', name: 'read_file', args: { p: 'x' } })
  c = applyEvent(c, { type: 'text_delta', seq: 3, content: '结果是' })
  const kinds = c.entries.map((e) => e.kind)
  expect(kinds).toEqual(['assistant', 'tool', 'assistant'])
})

// 场景 3:并行 tool_end 乱序到达 —— 卡片保持 tool_start 顺序,按 id 各自回填不重排
it('fills tool results by id regardless of arrival order', () => {
  let c = conv()
  c = applyEvent(c, { type: 'tool_start', seq: 1, id: 'a', name: 'run_a', args: {} })
  c = applyEvent(c, { type: 'tool_start', seq: 2, id: 'b', name: 'run_b', args: {} })
  c = applyEvent(c, { type: 'tool_end', seq: 3, id: 'b', result: '"b done"' })
  c = applyEvent(c, { type: 'tool_end', seq: 4, id: 'a', result: '"a done"' })

  expect(c.entries.map((e) => (e.kind === 'tool' ? e.id : null))).toEqual(['a', 'b'])
  const [ta, tb] = c.entries as Extract<Conversation['entries'][number], { kind: 'tool' }>[]
  expect(ta.result).toBe('"a done"')
  expect(tb.result).toBe('"b done"')
  expect(ta.status).toBe('success')
  expect(tb.status).toBe('success')
})

// 场景 4:工具失败围栏语义 —— 结果是 '{"error": ...}' 的字符串 → 卡片状态 error;非 JSON 结果一律按成功
it('marks tool error only when result JSON contains an error field', () => {
  let c = conv()
  c = applyEvent(c, { type: 'tool_start', seq: 1, id: 't', name: 'read_file', args: {} })
  c = applyEvent(c, { type: 'tool_end', seq: 2, id: 't', result: '{"error": "file not found"}' })
  expect(c.entries[0]).toMatchObject({ kind: 'tool', status: 'error' })

  let ok = conv()
  ok = applyEvent(ok, { type: 'tool_start', seq: 1, id: 't', name: 'run', args: {} })
  ok = applyEvent(ok, { type: 'tool_end', seq: 2, id: 't', result: 'plain text, not json' })
  expect(ok.entries[0]).toMatchObject({ kind: 'tool', status: 'success' })
})

// 场景 5:seq 去重 —— 重放与实时交界处重复事件(seq <= lastSeq)直接丢弃,不重复追加
it('drops events with seq not greater than lastSeq', () => {
  let c = conv()
  c = applyEvent(c, { type: 'text_delta', seq: 1, content: '你' })
  const again = applyEvent(c, { type: 'text_delta', seq: 1, content: '你' })
  expect(again).toBe(c)
  c = applyEvent(c, { type: 'text_delta', seq: 2, content: '好' })
  expect(c.entries[0]).toMatchObject({ kind: 'assistant', content: '你好' })
  expect(c.lastSeq).toBe(2)
})

// 场景 6:done(已瘦身)—— phase 归 idle、runStatus 落 completed、entries 保持已渲染内容,不再有 apiMessages
it('done returns to idle with completed status', () => {
  let c = conv()
  c = applyEvent(c, { type: 'text_delta', seq: 1, content: '回复' })
  c = applyEvent(c, { type: 'done', seq: 2, status: 'completed' })
  expect(c.phase).toBe('idle')
  expect(c.runStatus).toBe('completed')
  expect(c.entries).toHaveLength(1)
  expect('apiMessages' in c).toBe(false)
})

// 场景 7:error 事件 —— phase 转 interrupted、running 卡片置 interrupted、追加错误 notice、已生成内容保留
it('error event interrupts running tools and appends a notice', () => {
  let c = conv()
  c = applyEvent(c, { type: 'text_delta', seq: 1, content: '半截' })
  c = applyEvent(c, { type: 'tool_start', seq: 2, id: 't', name: 'run', args: {} })
  c = applyEvent(c, { type: 'error', seq: 3, message: '模型超时' })

  expect(c.phase).toBe('interrupted')
  expect(c.runStatus).toBe('failed')
  expect(c.entries[0]).toMatchObject({ kind: 'assistant', content: '半截' })
  expect(c.entries[1]).toMatchObject({ kind: 'tool', status: 'interrupted' })
  expect(c.entries[2]).toMatchObject({ kind: 'notice', tone: 'error', content: '模型超时' })
})

// 场景 8:cancelled 事件 —— 与 error 同样收尾但 tone 为 stopped、runStatus 为 cancelled(用户显式停止)
it('cancelled event finishes with a stopped notice', () => {
  let c = conv()
  c = applyEvent(c, { type: 'text_delta', seq: 1, content: '半截回复' })
  c = applyEvent(c, { type: 'tool_start', seq: 2, id: 't', name: 'run', args: {} })
  c = applyEvent(c, { type: 'cancelled', seq: 3 })

  expect(c.phase).toBe('interrupted')
  expect(c.runStatus).toBe('cancelled')
  expect(c.entries[1]).toMatchObject({ kind: 'tool', status: 'interrupted' })
  expect(c.entries[2]).toMatchObject({ kind: 'notice', tone: 'stopped' })
})

// 场景 9:从 run 历史重建 entries —— completed 用 prompt 渲染用户气泡、messages 还原文本与工具卡片;
// 未完成 run 同样渲染已落库的消息(跳过首条 user),末尾再跟状态 notice
it('rebuilds entries from run history', () => {
  const runs: RunRecord[] = [
    {
      id: 'r1', session_id: 's1', seq: 1, prompt: '查时间', status: 'completed', error: null,
      created_at: '', finished_at: '',
      messages: [
        { role: 'user', content: '查时间' },
        { role: 'assistant', content: null, tool_calls: [{ id: 'c1', type: 'function', function: { name: 'get_current_time', arguments: '{}' } }] },
        { role: 'tool', tool_call_id: 'c1', content: '"2026-10-28"' },
        { role: 'assistant', content: '现在是 2026-10-28' },
      ],
    },
    {
      id: 'r2', session_id: 's1', seq: 2, prompt: '再查', status: 'failed', error: 'boom',
      created_at: '', finished_at: '',
      messages: [
        { role: 'user', content: '再查' },
        { role: 'assistant', content: '先查一下' },
      ],
    },
  ]
  const entries = entriesFromRuns(runs)
  expect(entries.map((e) => e.kind)).toEqual(['user', 'tool', 'assistant', 'user', 'assistant', 'notice'])
  expect(entries[1]).toMatchObject({ kind: 'tool', name: 'get_current_time', status: 'success', result: '"2026-10-28"' })
  expect(entries[2]).toMatchObject({ kind: 'assistant', content: '现在是 2026-10-28' })
  expect(entries[4]).toMatchObject({ kind: 'assistant', content: '先查一下' })
  expect(entries[5]).toMatchObject({ kind: 'notice', tone: 'error', content: 'boom' })
})

// 场景 9a2:详情重建显式跳过 subtype=context 注入消息,不渲染背景气泡,只留 prompt 与回复
it('skips context subtype messages when rebuilding entries', () => {
  const runs: RunRecord[] = [
    {
      id: 'r1', session_id: 's1', seq: 1, prompt: '查', status: 'completed', error: null,
      created_at: '', finished_at: '',
      messages: [
        { role: 'user', subtype: 'context', content: '背景前' },
        { role: 'user', content: '查' },
        { role: 'user', subtype: 'context', content: '背景后' },
        { role: 'assistant', content: '答' },
      ],
    },
  ]
  const entries = entriesFromRuns(runs)
  expect(entries.map((e) => e.kind)).toEqual(['user', 'assistant'])
  expect(entries[0]).toMatchObject({ kind: 'user', content: '查' })
  expect(entries[1]).toMatchObject({ kind: 'assistant', content: '答' })
})

// 场景 9b:已取消 run 中没有结果的工具卡片置 interrupted(不是 success),其后跟 stopped 提示
it('rebuilds cancelled run with interrupted tool card and notice', () => {
  const runs: RunRecord[] = [
    {
      id: 'r1', session_id: 's1', seq: 1, prompt: '查', status: 'cancelled', error: null,
      created_at: '', finished_at: '',
      messages: [
        { role: 'user', content: '查' },
        { role: 'assistant', content: null, tool_calls: [{ id: 'c1', type: 'function', function: { name: 'read_file', arguments: '{}' } }] },
      ],
    },
  ]
  const entries = entriesFromRuns(runs)
  expect(entries.map((e) => e.kind)).toEqual(['user', 'tool', 'notice'])
  expect(entries[1]).toMatchObject({ kind: 'tool', name: 'read_file', status: 'interrupted' })
  expect(entries[2]).toMatchObject({ kind: 'notice', tone: 'stopped' })
})

// 场景 9c:compaction 临时提示 —— start 置 compacting,end 与任一终局清除;不产生 entry,重放重复事件不重复置位
it('tracks compaction start/end as a transient flag', () => {
  let c = conv()
  expect(c.compacting).toBe(false)
  c = applyEvent(c, { type: 'compaction_start', seq: 1 })
  expect(c.compacting).toBe(true)
  expect(c.entries).toHaveLength(0)
  expect(applyEvent(c, { type: 'compaction_start', seq: 1 })).toBe(c)
  c = applyEvent(c, { type: 'compaction_end', seq: 2 })
  expect(c.compacting).toBe(false)
  c = applyEvent(c, { type: 'compaction_start', seq: 3 })
  c = applyEvent(c, { type: 'done', seq: 4, status: 'completed' })
  expect(c.compacting).toBe(false)
})

// 场景 10:标题派生 —— 折叠空白后按 Unicode 码点截前 10 字(与后端同规则,emoji 不劈半);空消息为 null
it('derives title truncated to 10 code points, null when blank', () => {
  expect(deriveTitle('  读取  配置文件\n并解释更多 ')).toBe('读取 配置文件 并解')
  expect(deriveTitle('😀'.repeat(12))).toBe('😀'.repeat(10))
  expect(deriveTitle('   \n ')).toBeNull()
})

// 场景 11:resolveAgentForNew —— 选「全部」归默认 Agent(无默认取第一条),选具体 Agent 归该 Agent
it('resolves agent for new conversation by filter', () => {
  const agents = [
    { id: 'a1', name: 'A', agents_md_hash: '', is_default: false },
    { id: 'a2', name: 'B', agents_md_hash: '', is_default: true },
  ]
  expect(resolveAgentForNew('all', agents)).toBe('a2')
  expect(resolveAgentForNew('a1', agents)).toBe('a1')
  expect(resolveAgentForNew('all', [agents[0]])).toBe('a1')
})

// 场景 12:相对时间格式 —— 刚刚/N 分钟前/N 小时前/昨天/N 天前/回退日期
it('formats relative time by distance', () => {
  const now = new Date('2026-10-28T12:00:00').getTime()
  const t = (iso: string) => new Date(iso).getTime()
  expect(formatRelativeTime(t('2026-10-28T11:59:30'), now)).toBe('刚刚')
  expect(formatRelativeTime(t('2026-10-28T11:45:00'), now)).toBe('15 分钟前')
  expect(formatRelativeTime(t('2026-10-28T09:00:00'), now)).toBe('3 小时前')
  expect(formatRelativeTime(t('2026-10-27T09:00:00'), now)).toBe('昨天')
  expect(formatRelativeTime(t('2026-10-24T12:00:00'), now)).toBe('4 天前')
  expect(formatRelativeTime(t('2026-09-01T12:00:00'), now)).toBe('2026-09-01')
})

// 场景 13:创建草稿的初始状态 —— 未落库(isDraft)、默认 sandbox、可预填 local 与目录
it('creates a blank draft conversation with optional local mode', () => {
  const c = createConversation('agt_1')
  expect(c).toMatchObject({
    agentId: 'agt_1',
    title: null,
    mode: 'sandbox',
    workspaceDir: null,
    entries: [],
    phase: 'idle',
    isDraft: true,
    lastSeq: 0,
  })
  const localDraft = createConversation('agt_1', { mode: 'local', workspaceDir: '/Users/dev/repo' })
  expect(localDraft.mode).toBe('local')
  expect(localDraft.workspaceDir).toBe('/Users/dev/repo')
})

// 场景 14:dirBasename —— 提取目录显示名,兼容尾部斜杠与根目录
it('extracts display basename from absolute directory path', () => {
  expect(dirBasename('/Users/dev/projects/agent')).toBe('agent')
  expect(dirBasename('/Users/dev/projects/agent/')).toBe('agent')
  expect(dirBasename('/')).toBe('/')
})

// 场景 15:会话分组 —— 固定先 Sandbox 再各本地目录;单 Agent 筛选时已配置空目录保留为空分组,被移除目录的历史会话仍保留分组
it('groups conversations into Sandbox and local directory sections', () => {
  const agents = [
    { id: 'a1', name: 'Bot', agents_md_hash: '', is_default: true, local_dirs: ['/work/proj-a', '/work/empty-dir'] },
  ]
  const cSbx = createConversation('a1')
  const cLocA = createConversation('a1', { mode: 'local', workspaceDir: '/work/proj-a' })
  const cLocOld = createConversation('a1', { mode: 'local', workspaceDir: '/work/removed-dir' })

  const groups = groupConversations([cSbx, cLocA, cLocOld], { agentFilter: 'a1', agents })
  expect(groups.map((g) => g.key)).toEqual(['sandbox', 'local:/work/proj-a', 'local:/work/empty-dir', 'local:/work/removed-dir'])
  expect(groups[0].conversations).toEqual([cSbx])
  expect(groups[1].conversations).toEqual([cLocA])
  expect(groups[2].conversations).toEqual([])
  expect(groups[3].conversations).toEqual([cLocOld])
})

// 场景 16:发送前置校验 —— Sandbox 可直发,Local 未选目录禁止发送并给出明确提示,选定目录后放行
it('validates whether active conversation can send messages', () => {
  expect(canSendInConversation(null).ok).toBe(false)
  expect(canSendInConversation(createConversation('a1'))).toEqual({ ok: true })
  const localNoDir = createConversation('a1', { mode: 'local', workspaceDir: null })
  expect(canSendInConversation(localNoDir).ok).toBe(false)
  expect(canSendInConversation(localNoDir).reason).toContain('目录')
  const localWithDir = createConversation('a1', { mode: 'local', workspaceDir: '/work/proj' })
  expect(canSendInConversation(localWithDir)).toEqual({ ok: true })
})
