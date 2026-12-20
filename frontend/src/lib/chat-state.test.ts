/*
chat-state.ts 单测:验证带 seq 的 SSE 事件 → 会话状态应用规则(session-persistence spec §5/§8):
text_delta 追加/新开 assistant、tool_start 顺序建卡、tool_end 按 id 回填(并行乱序不重排)、
{"error":...} 结果判定失败、seq 去重、done/cancelled/error 终局,以及从 run 历史重建 entries、
标题派生(码点截 10)与相对时间格式。
*/

import { expect, it } from 'vitest'

import {
  applyEvent,
  applySessionEvent,
  canSendInConversation,
  createConversation,
  deriveTitle,
  dirBasename,
  entriesFromRuns,
  filterConversations,
  formatDurationMs,
  formatRelativeTime,
  formatTaskResultSummary,
  groupConversations,
  resolveAgentForNew,
} from './chat-state'
import type { BackgroundTask, Conversation, RunRecord } from './types'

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

// 场景 17:tool_end 携带 status="backgrounded" —— 卡片标 background=true、记 taskId 且保持 running(不误判 success)
it('keeps backgrounded tool card running with background flag and taskId', () => {
  let c = conv()
  c = applyEvent(c, { type: 'tool_start', seq: 1, id: 'call_bg', name: 'bash', args: { command: 'pytest' } })
  c = applyEvent(c, {
    type: 'tool_end',
    seq: 2,
    id: 'call_bg',
    result: JSON.stringify({ status: 'backgrounded', task_id: 'task_1', tool: 'bash', message: 'running' }),
  })
  expect(c.entries[0]).toMatchObject({
    kind: 'tool',
    id: 'call_bg',
    status: 'running',
    background: true,
    taskId: 'task_1',
  })
})

// 场景 18:会话级 SSE 事件(task_started/finished/cancelled)更新任务列表、运行中计数并原地刷新 ToolCallCard 终局态
it('updates background tasks, runningTaskCount and tool card status on session events', () => {
  let c = conv()
  c = applyEvent(c, { type: 'tool_start', seq: 1, id: 'call_1', name: 'bash', args: { command: 'pytest' } })
  c = applyEvent(c, {
    type: 'tool_end',
    seq: 2,
    id: 'call_1',
    result: JSON.stringify({ status: 'backgrounded', task_id: 't1', tool: 'bash' }),
  })
  const baseTask: BackgroundTask = {
    id: 't1',
    session_id: c.id,
    origin_run_id: 'r1',
    tool_call_id: 'call_1',
    tool_name: 'bash',
    args: { command: 'pytest' },
    status: 'running',
    result: null,
    error: null,
    wakeup_run_id: null,
    notice_delivered: false,
    created_at: '2026-12-12T10:00:00Z',
    finished_at: null,
  }
  c = applySessionEvent(c, { type: 'task_started', task: baseTask })
  expect(c.runningTaskCount).toBe(1)
  expect(c.backgroundTasks).toHaveLength(1)

  // 完成 -> 卡片原地刷新为 success + 终局 result,运行中计数归零
  c = applySessionEvent(c, {
    type: 'task_finished',
    task: { ...baseTask, status: 'completed', result: '{"exit_code":0}', finished_at: '2026-12-12T10:00:38Z' },
  })
  expect(c.runningTaskCount).toBe(0)
  expect(c.entries[0]).toMatchObject({ kind: 'tool', status: 'success', background: true, result: '{"exit_code":0}' })

  // 取消 -> 卡片原地刷新为 cancelled
  c = applySessionEvent(c, {
    type: 'task_cancelled',
    task: { ...baseTask, status: 'cancelled', error: 'cancelled by user' },
  })
  expect(c.entries[0]).toMatchObject({ kind: 'tool', status: 'cancelled', background: true })
})

// 场景 19:wakeup_run_started 进入唤醒流式态,后续 assistant 回复带 wakeup=true,done 后清除标记
it('marks streaming wakeup assistant replies and clears wakeup flag on done', () => {
  let c = conv()
  c = applySessionEvent(c, { type: 'wakeup_run_started', session_id: c.id, run_id: 'run_wake' })
  expect(c.phase).toBe('streaming')
  expect(c.activeRunId).toBe('run_wake')
  expect(c.streamingWakeup).toBe(true)

  c = applyEvent(c, { type: 'text_delta', seq: 1, content: 'pytest 已完成' })
  expect(c.entries[0]).toMatchObject({ kind: 'assistant', content: 'pytest 已完成', wakeup: true })
  c = applyEvent(c, { type: 'done', seq: 2, status: 'completed' })
  expect(c.streamingWakeup).toBe(false)
})

// 场景 20:entriesFromRuns 渲染 task_result 分隔条(非用户气泡)、保留运行中后台卡片、标注唤醒回复与静默前置顺序
it('rebuilds task_result dividers, background tool states, and wakeup replies from run history', () => {
  const bgTasks: BackgroundTask[] = [
    {
      id: 't_run', session_id: 's1', origin_run_id: 'r1', tool_call_id: 'c_run',
      tool_name: 'bash', args: { command: 'pytest' }, status: 'running',
      result: null, error: null, wakeup_run_id: null, notice_delivered: false,
      created_at: '2026-12-12T10:00:00Z', finished_at: null,
    },
    {
      id: 't_cancel', session_id: 's1', origin_run_id: 'r1', tool_call_id: 'c_cancel',
      tool_name: 'codemode', args: { code: 'x' }, status: 'cancelled',
      result: null, error: 'cancelled by user', wakeup_run_id: 'r2', notice_delivered: true,
      created_at: '2026-12-12T10:00:00Z', finished_at: '2026-12-12T10:00:09Z',
    },
  ]
  const runs: RunRecord[] = [
    {
      id: 'r1', session_id: 's1', seq: 1, trigger: 'user', prompt: '跑测试和分析', status: 'completed', error: null,
      created_at: '', finished_at: '',
      messages: [
        { role: 'user', content: '跑测试和分析' },
        {
          role: 'assistant', content: null,
          tool_calls: [
            { id: 'c_run', type: 'function', function: { name: 'bash', arguments: '{"command":"pytest"}' } },
            { id: 'c_cancel', type: 'function', function: { name: 'codemode', arguments: '{"code":"x"}' } },
          ],
        },
        { role: 'tool', tool_call_id: 'c_run', content: JSON.stringify({ status: 'backgrounded', task_id: 't_run', tool: 'bash' }) },
        { role: 'tool', tool_call_id: 'c_cancel', content: JSON.stringify({ status: 'backgrounded', task_id: 't_cancel', tool: 'codemode' }) },
        { role: 'assistant', content: '都转后台了' },
      ],
    },
    {
      id: 'r2', session_id: 's1', seq: 2, trigger: 'user', prompt: '分析不跑了', status: 'completed', error: null,
      created_at: '', finished_at: '',
      messages: [
        { role: 'user', subtype: 'task_result', content: JSON.stringify({ tasks: [{ task_id: 't_cancel', tool: 'codemode', tool_call_id: 'c_cancel', status: 'cancelled' }] }) },
        { role: 'user', content: '分析不跑了' },
        { role: 'assistant', content: '明白' },
      ],
    },
    {
      id: 'r3', session_id: 's1', seq: 3, trigger: 'task_wakeup', prompt: '', status: 'completed', error: null,
      created_at: '', finished_at: '',
      messages: [
        { role: 'user', subtype: 'task_result', content: JSON.stringify({ tasks: [{ task_id: 't_done', tool: 'bash', tool_call_id: 'c_done', status: 'completed', duration_ms: 38000 }] }) },
        { role: 'assistant', content: 'pytest 已完成' },
      ],
    },
  ]

  const entries = entriesFromRuns(runs, bgTasks)
  expect(entries.map((e) => e.kind)).toEqual([
    'user', 'tool', 'tool', 'assistant',
    'task_result', 'user', 'assistant',
    'task_result', 'assistant',
  ])
  // r1 已 completed,但后台仍在跑的 c_run 必须维持 running + background=true,c_cancel 显 cancelled
  expect(entries[1]).toMatchObject({ kind: 'tool', id: 'c_run', status: 'running', background: true })
  expect(entries[2]).toMatchObject({ kind: 'tool', id: 'c_cancel', status: 'cancelled', background: true })
  // r2 静默前置 task_result(wakeup=false) 在用户气泡之前
  expect(entries[4]).toMatchObject({ kind: 'task_result', wakeup: false })
  expect(entries[5]).toMatchObject({ kind: 'user', content: '分析不跑了' })
  // r3 唤醒 run 无空用户气泡,task_result(wakeup=true) + assistant(wakeup=true)
  expect(entries[7]).toMatchObject({ kind: 'task_result', wakeup: true })
  expect(entries[8]).toMatchObject({ kind: 'assistant', content: 'pytest 已完成', wakeup: true })
})

// 场景 21:task_result 回执分隔条四态文案与 MM:SS 计时格式化(对齐 PFSwB 设计规范)
it('formats task_result divider copy across all four states and MM:SS durations', () => {
  expect(formatDurationMs(38_000)).toBe('00:38')
  expect(formatDurationMs(72_000)).toBe('01:12')

  const singleDone = formatTaskResultSummary(
    [{ task_id: '1', tool: 'bash', tool_call_id: 'c1', status: 'completed', duration_ms: 38_000 }],
    true,
  )
  expect(singleDone).toMatchObject({ icon: 'check', text: '后台任务已完成 · bash (00:38) · 已自动唤醒 Agent' })

  const merged = formatTaskResultSummary(
    [
      { task_id: '1', tool: 'bash', tool_call_id: 'c1', status: 'completed' },
      { task_id: '2', tool: 'codemode', tool_call_id: 'c2', status: 'failed' },
    ],
    true,
  )
  expect(merged.text).toBe('2 个后台任务已结束（1 成功 · 1 失败）· 已合并唤醒 Agent')

  const cancelled = formatTaskResultSummary(
    [{ task_id: '1', tool: 'codemode', tool_call_id: 'c1', status: 'cancelled' }],
    false,
  )
  expect(cancelled).toMatchObject({
    icon: 'cancelled',
    muted: true,
    text: '后台任务已手动终止 · codemode · 已同步至本轮上下文',
  })

  const interrupted = formatTaskResultSummary(
    [{ task_id: '1', tool: 'bash', tool_call_id: 'c1', status: 'interrupted' }],
    false,
  )
  expect(interrupted).toMatchObject({
    icon: 'interrupted',
    muted: true,
    text: '服务重启中断后台任务 · bash · 已同步至本轮上下文',
  })
})

// 场景 22:单一事实源 —— 只要 background_tasks 存在匹配 tool_call_id 的记录,状态与结果始终以 background_tasks 为准(不受 messages.content 文案或缺失影响)
it('uses background_tasks as the single source of truth for matching tool_call_id', () => {
  const bgTasks: BackgroundTask[] = [
    {
      id: 't_ok',
      session_id: 's1',
      origin_run_id: 'r1',
      tool_call_id: 'c_1',
      tool_name: 'bash',
      args: { command: 'sleep 6 && echo hi' },
      status: 'completed',
      result: '{"exit_code":0,"output":"hi\\n"}',
      error: null,
      wakeup_run_id: 'r2',
      notice_delivered: true,
      created_at: '2026-12-12T10:00:00Z',
      finished_at: '2026-12-12T10:00:06Z',
    },
    {
      id: 't_no_msg',
      session_id: 's1',
      origin_run_id: 'r1',
      tool_call_id: 'c_2',
      tool_name: 'bash',
      args: { command: 'sleep 6' },
      status: 'running',
      result: null,
      error: null,
      wakeup_run_id: null,
      notice_delivered: false,
      created_at: '2026-12-12T10:00:00Z',
      finished_at: null,
    },
  ]
  const runs: RunRecord[] = [
    {
      id: 'r1',
      session_id: 's1',
      seq: 1,
      trigger: 'user',
      prompt: '跑一下',
      status: 'cancelled',
      error: null,
      created_at: '',
      finished_at: '',
      messages: [
        { role: 'user', content: '跑一下' },
        {
          role: 'assistant',
          content: null,
          tool_calls: [
            { id: 'c_1', type: 'function', function: { name: 'bash', arguments: '{"command":"sleep 6 && echo hi"}' } },
            { id: 'c_2', type: 'function', function: { name: 'bash', arguments: '{"command":"sleep 6"}' } },
          ],
        },
        // 即使 messages.content 不是 backgrounded 占位(例如历史脏数据 error),也必须以 background_tasks.status/result 为准
        { role: 'tool', tool_call_id: 'c_1', content: '{"error": "legacy error"}' },
        // c_2 甚至没有 role=tool 消息,仍应由 background_tasks 驱动为 background + running
      ],
    },
  ]

  const entries = entriesFromRuns(runs, bgTasks)
  expect(entries[1]).toMatchObject({
    kind: 'tool',
    id: 'c_1',
    background: true,
    taskId: 't_ok',
    status: 'success',
    result: '{"exit_code":0,"output":"hi\\n"}',
  })
  expect(entries[2]).toMatchObject({
    kind: 'tool',
    id: 'c_2',
    background: true,
    taskId: 't_no_msg',
    status: 'running',
  })
})

// 场景 23:filterConversations —— 按标题(无标题回退「新对话」)与 Agent 名称不区分大小写过滤,且与 agentFilter 取交集(AND)并按 updatedAt 降序
it('filters conversations by search query (title or agent name) combined with agentFilter', () => {
  const names: Record<string, string> = { a1: '代码审查员', a2: '翻译官' }
  const agentName = (id: string) => names[id] ?? '未知 Agent'
  const c1 = { ...createConversation('a1'), title: '审查 Agent Loop 并发逻辑', updatedAt: 100 }
  const c2 = { ...createConversation('a1'), title: '权限边界梳理', updatedAt: 300 }
  const c3 = { ...createConversation('a2'), title: 'README 英文翻译', updatedAt: 200 }
  const c4 = { ...createConversation('a2'), title: null, updatedAt: 400 }

  // 仅关键词:大小写不敏感匹配标题
  expect(
    filterConversations([c1, c2, c3, c4], { agentFilter: 'all', searchQuery: 'agent loop', agentName }).map((c) => c.id),
  ).toEqual([c1.id])

  // 按 Agent 名称搜索并保持 updatedAt 降序
  expect(
    filterConversations([c1, c2, c3, c4], { agentFilter: 'all', searchQuery: '审查员', agentName }).map((c) => c.id),
  ).toEqual([c2.id, c1.id])

  // 无标题会话可被「新对话」命中
  expect(
    filterConversations([c1, c2, c3, c4], { agentFilter: 'all', searchQuery: '新对话', agentName }).map((c) => c.id),
  ).toEqual([c4.id])

  // 搜索词与 Agent 筛选取交集(AND)
  expect(
    filterConversations([c1, c2, c3, c4], { agentFilter: 'a1', searchQuery: '并发', agentName }).map((c) => c.id),
  ).toEqual([c1.id])
  expect(
    filterConversations([c1, c2, c3, c4], { agentFilter: 'a2', searchQuery: '并发', agentName }),
  ).toEqual([])
})

// 场景 24:groupConversations 开启 hideEmptyGroups —— 搜索态仅保留有命中会话的分组,不展示空 Sandbox 与空本地目录
it('hides empty Sandbox and configured local directory groups when hideEmptyGroups is true', () => {
  const agents = [
    { id: 'a1', name: '代码审查员', agents_md_hash: '', is_default: true, local_dirs: ['/work/agent', '/work/empty'] },
  ]
  const cLoc = createConversation('a1', { mode: 'local', workspaceDir: '/work/agent' })
  const groups = groupConversations([cLoc], { agentFilter: 'a1', agents, hideEmptyGroups: true })
  expect(groups.map((g) => g.key)).toEqual(['local:/work/agent'])
  expect(groups[0].conversations).toEqual([cLoc])
})

// 场景 25:tool_meta 事件实时回填 A2A 首帧 context_id;task_updated 增量刷新后台任务 meta 并透传到工具卡片
it('merges tool_meta and task_updated metadata onto a2a_call_agent tool entries', () => {
  let c = conv()
  c = applyEvent(c, {
    type: 'tool_start',
    seq: 1,
    id: 'call_a2a',
    name: 'a2a_call_agent',
    args: { target_agent_id: 'a2', task: '审查 loop.py' },
  })
  c = applyEvent(c, {
    type: 'tool_meta',
    seq: 2,
    id: 'call_a2a',
    meta: {
      target_agent_id: 'a2',
      target_agent_name: '代码审查专家',
      context_id: 'child-s1',
      task_id: 'child-r1',
    },
  })
  expect(c.entries[0]).toMatchObject({
    kind: 'tool',
    id: 'call_a2a',
    status: 'running',
    meta: {
      target_agent_id: 'a2',
      target_agent_name: '代码审查专家',
      context_id: 'child-s1',
      task_id: 'child-r1',
    },
  })

  // 会话级 task_updated 也能增量更新后台任务 meta 与卡片 meta
  const task: BackgroundTask = {
    id: 'bg-a2a',
    session_id: c.id,
    origin_run_id: 'r1',
    tool_call_id: 'call_a2a',
    tool_name: 'a2a_call_agent',
    args: { target_agent_id: 'a2', task: '审查 loop.py' },
    meta: null,
    status: 'running',
    result: null,
    error: null,
    wakeup_run_id: null,
    notice_delivered: false,
    created_at: '2026-12-20T10:00:00Z',
    finished_at: null,
  }
  c = applySessionEvent(c, { type: 'task_started', task })
  c = applySessionEvent(c, {
    type: 'task_updated',
    task: {
      ...task,
      meta: {
        target_agent_id: 'a2',
        target_agent_name: '代码审查专家',
        context_id: 'child-s2',
        task_id: 'child-r2',
      },
    },
  })
  expect(c.backgroundTasks[0].meta?.context_id).toBe('child-s2')
  expect(c.entries[0]).toMatchObject({
    kind: 'tool',
    background: true,
    meta: { context_id: 'child-s2', task_id: 'child-r2' },
  })
})

// 场景 26:entriesFromRuns 还原 A2A 工具卡片的 meta(后台任务 meta + 前景成功/失败结果内置 meta)
it('restores A2A tool metadata from background_tasks and foreground tool results', () => {
  const runs: RunRecord[] = [
    {
      id: 'r1',
      session_id: 's1',
      seq: 1,
      trigger: 'user',
      prompt: '并行编排',
      status: 'completed',
      error: null,
      created_at: '',
      finished_at: '',
      messages: [
        { role: 'user', content: '并行编排' },
        {
          role: 'assistant',
          content: null,
          tool_calls: [
            { id: 'c_ok', type: 'function', function: { name: 'a2a_call_agent', arguments: '{"target_agent_id":"a2","task":"起草文档"}' } },
            { id: 'c_err', type: 'function', function: { name: 'a2a_call_agent', arguments: '{"target_agent_id":"a3","task":"SQL审计"}' } },
          ],
        },
        {
          role: 'tool',
          tool_call_id: 'c_ok',
          content: JSON.stringify({
            result: {
              status: 'completed',
              target_agent_id: 'a2',
              target_agent_name: '文档撰写助手',
              context_id: 'child-doc',
              task_id: 'run-doc',
              summary: '已完成 · 输出 4 节摘要',
              output: '正文',
            },
          }),
        },
        {
          role: 'tool',
          tool_call_id: 'c_err',
          content: JSON.stringify({
            error: 'sandbox timeout (503)',
            meta: {
              target_agent_id: 'a3',
              target_agent_name: 'SQL 审计助手',
              context_id: 'child-sql',
              task_id: 'run-sql',
            },
          }),
        },
      ],
    },
  ]
  const entries = entriesFromRuns(runs)
  expect(entries[1]).toMatchObject({
    kind: 'tool',
    id: 'c_ok',
    status: 'success',
    meta: { target_agent_name: '文档撰写助手', context_id: 'child-doc' },
  })
  expect(entries[2]).toMatchObject({
    kind: 'tool',
    id: 'c_err',
    status: 'error',
    meta: { target_agent_name: 'SQL 审计助手', context_id: 'child-sql' },
  })
})

// 场景 27:纯空白 text_delta 与历史纯空白 assistant.content 不生成空白回复行(防止工具卡片间出现空头像行)
it('ignores whitespace-only assistant text in both streaming and history rebuild', () => {
  let c = conv()
  c = applyEvent(c, { type: 'text_delta', seq: 1, content: '\n\n  ' })
  c = applyEvent(c, { type: 'tool_start', seq: 2, id: 't1', name: 'bash', args: { command: 'ls' } })
  c = applyEvent(c, { type: 'tool_end', seq: 3, id: 't1', result: '{"result":"ok"}' })
  c = applyEvent(c, { type: 'text_delta', seq: 4, content: '你好' })
  c = applyEvent(c, { type: 'text_delta', seq: 5, content: ' ' })
  c = applyEvent(c, { type: 'text_delta', seq: 6, content: '世界' })
  expect(c.entries.map((e) => e.kind)).toEqual(['tool', 'assistant'])
  expect(c.entries[1]).toMatchObject({ kind: 'assistant', content: '你好 世界' })

  const runs: RunRecord[] = [
    {
      id: 'r1',
      session_id: 's1',
      seq: 1,
      trigger: 'a2a',
      prompt: '查一下',
      status: 'completed',
      error: null,
      created_at: '',
      finished_at: '',
      messages: [
        { role: 'user', content: '查一下' },
        {
          role: 'assistant',
          content: '\n\n',
          tool_calls: [{ id: 'c1', type: 'function', function: { name: 'bash', arguments: '{"command":"ls"}' } }],
        },
        { role: 'tool', tool_call_id: 'c1', content: '{"result":"ok"}' },
        { role: 'assistant', content: '   ' },
        { role: 'assistant', content: '真正结论' },
      ],
    },
  ]
  const rebuilt = entriesFromRuns(runs)
  expect(rebuilt.map((e) => e.kind)).toEqual(['user', 'tool', 'assistant'])
  expect(rebuilt[2]).toMatchObject({ kind: 'assistant', content: '真正结论' })
})

// 场景 28:formatTaskResultSummary 展示具体任务 label,且 visibleBackgroundBarTasks 保留待唤醒终局任务直到投递完成
it('includes task labels in task_result divider and keeps pending-wakeup tasks visible in bar', async () => {
  const { visibleBackgroundBarTasks } = await import('./chat-state')

  const labeledSingle = formatTaskResultSummary(
    [{ task_id: '1', tool: 'a2a_call_agent', tool_call_id: 'c1', status: 'completed', label: '代码审查专家', duration_ms: 12_000 }],
    true,
  )
  expect(labeledSingle.text).toBe('后台任务已完成 · a2a_call_agent (代码审查专家) (00:12) · 已自动唤醒 Agent')

  const labeledMulti = formatTaskResultSummary(
    [
      { task_id: '1', tool: 'a2a_call_agent', tool_call_id: 'c1', status: 'completed', label: '文档撰写助手' },
      { task_id: '2', tool: 'bash', tool_call_id: 'c2', status: 'completed', label: 'pytest -q' },
    ],
    true,
  )
  expect(labeledMulti.text).toBe('2 个后台任务已结束（2 成功：文档撰写助手、pytest -q）· 已合并唤醒 Agent')

  const base: BackgroundTask = {
    id: 't1', session_id: 's1', origin_run_id: 'r1', tool_call_id: 'c1', tool_name: 'bash',
    args: { command: 'sleep 5' }, status: 'running', result: null, error: null,
    wakeup_run_id: null, notice_delivered: false, created_at: '2026-12-20T10:00:00Z', finished_at: null,
  }
  const tasks: BackgroundTask[] = [
    base,
    { ...base, id: 't2', status: 'completed', notice_delivered: false },
    { ...base, id: 't3', status: 'completed', notice_delivered: true },
    { ...base, id: 't4', status: 'cancelled', notice_delivered: false },
  ]
  // 运行中 + 未投递 completed 保留;已投递和 cancelled 不再显示
  expect(visibleBackgroundBarTasks(tasks, 'running').map((t) => t.id)).toEqual(['t1', 't2'])
  // 会话已 failed 且空闲时,只保留仍在 running 的任务(不滞留永远不会自动唤醒的提示)
  expect(visibleBackgroundBarTasks([tasks[1]], 'failed', 'interrupted')).toEqual([])
})
