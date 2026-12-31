/*
会话状态纯函数(session-persistence spec §5/§8):组件只渲染,状态转换全在这里,可直接单测。
entries 有两个来源且只在终局对齐:进行中由带 seq 的 SSE 事件增量构建(applyEvent),
已落库的由 run 历史重建(entriesFromRuns);历史权威在后端,前端不再持有 apiMessages。
*/

import type {
  Agent,
  BackgroundTask,
  BackgroundTaskStatus,
  CascadeCancelSummary,
  Conversation,
  Entry,
  ImageAttachment,
  ModelOption,
  RunRecord,
  RunStatus,
  SessionMode,
  SessionSseEvent,
  SseEvent,
  TaskResultItem,
  ToolMeta,
  ToolStatus,
} from './types'

export interface ConversationGroup {
  key: string
  mode: SessionMode
  workspaceDir: string | null
  label: string
  conversations: Conversation[]
}

let seq = 0
/** 前端本地 id,不复用后端 id(除 tool entry 必须用后端 tool_call id 回填)。 */
const nextId = () => `e${++seq}`

export function createConversation(
  agentId: string,
  opts?: { mode?: SessionMode; workspaceDir?: string | null },
): Conversation {
  const now = Date.now()
  const mode: SessionMode = opts?.mode ?? 'sandbox'
  return {
    id: crypto.randomUUID(),
    agentId,
    title: null,
    mode,
    workspaceDir: mode === 'local' ? (opts?.workspaceDir ?? null) : null,
    createdAt: now,
    updatedAt: now,
    entries: [],
    phase: 'idle',
    isDraft: true,
    loaded: true,
    runStatus: null,
    activeRunId: null,
    lastSeq: 0,
    compacting: false,
    backgroundTasks: [],
    runningTaskCount: 0,
    streamingWakeup: false,
  }
}

/** 判断模型是否声明支持 image 视觉输入模态。 */
export function modelSupportsImage(model: ModelOption | null | undefined): boolean {
  return Boolean(model?.input_modalities?.includes('image'))
}

export interface ParsedViewImageResult {
  source?: string
  url?: string
  path?: string
  attachment_id?: string
  mode?: string
  vision_model?: string
  is_gif?: boolean
  duration_sec?: number
  selected_frames?: number
  analysis?: string
}

/** 解析 view_image 工具结果 JSON(兼容 {result:{...}} 与直接结果对象)。 */
export function parseViewImageResult(result?: string): ParsedViewImageResult | null {
  if (!result) return null
  try {
    const parsed = JSON.parse(result)
    const inner = parsed?.result && typeof parsed.result === 'object' ? parsed.result : parsed
    if (inner && typeof inner === 'object') return inner as ParsedViewImageResult
  } catch {
    // 非 JSON 忽略
  }
  return null
}

/** 格式化模型上下文窗口 token 数为简洁人类可读文案(如 1M 上下文 / 128K 上下文)。 */
export function formatContextWindow(tokens: number | null | undefined): string | null {
  if (!tokens || tokens <= 0) return null
  if (tokens >= 1_000_000) {
    const m = tokens % 1_000_000 === 0 ? String(tokens / 1_000_000) : (tokens / 1_000_000).toFixed(1)
    return `${m}M 上下文`
  }
  if (tokens >= 1_000) {
    const k = tokens % 1_000 === 0 ? String(tokens / 1_000) : String(Math.round(tokens / 1_000))
    return `${k}K 上下文`
  }
  return `${tokens} 上下文`
}

/** 提取绝对路径的末尾目录名,根目录返回 /。 */
export function dirBasename(path: string): string {
  const trimmed = path.replace(/\/+$/, '')
  if (!trimmed) return '/'
  const idx = trimmed.lastIndexOf('/')
  return idx === -1 ? trimmed : trimmed.slice(idx + 1)
}

/** 对话列表筛选(设计规范 IXHHM / aieba §3):Agent 下拉与关键词取交集(AND),
 * 关键词按对话标题(无标题回退「新对话」)与 Agent 名称不区分大小写匹配,结果按 updatedAt 降序。 */
export function filterConversations(
  conversations: Conversation[],
  opts: {
    agentFilter: string
    searchQuery: string
    agentName: (agentId: string) => string
  },
): Conversation[] {
  const q = opts.searchQuery.trim().toLowerCase()
  return conversations
    .filter((c) => {
      if (opts.agentFilter !== 'all' && c.agentId !== opts.agentFilter) return false
      if (!q) return true
      const title = (c.title?.trim() || '新对话').toLowerCase()
      const agent = opts.agentName(c.agentId).toLowerCase()
      return title.includes(q) || agent.includes(q)
    })
    .sort((a, b) => b.updatedAt - a.updatedAt)
}

/** 按运行环境分组:固定首位 Sandbox,其后依次为各本地项目目录。
 * 筛选单 Agent 时其配置的空目录也显示为空分组;历史会话指向被移除目录时保留分组;
 * 搜索激活时(hideEmptyGroups=true)仅展示有命中对话的分组。 */
export function groupConversations(
  conversations: Conversation[],
  opts: { agentFilter: string; agents: Agent[] | null; hideEmptyGroups?: boolean },
): ConversationGroup[] {
  const sandboxConvs: Conversation[] = []
  const localByDir = new Map<string, Conversation[]>()
  const orderedDirs: string[] = []

  const ensureDir = (dir: string) => {
    if (!localByDir.has(dir)) {
      localByDir.set(dir, [])
      orderedDirs.push(dir)
    }
  }

  if (!opts.hideEmptyGroups && opts.agentFilter !== 'all' && opts.agents) {
    const selected = opts.agents.find((a) => a.id === opts.agentFilter)
    for (const dir of selected?.local_dirs ?? []) ensureDir(dir)
  }

  for (const conv of conversations) {
    if (conv.mode === 'local' && conv.workspaceDir) {
      ensureDir(conv.workspaceDir)
      localByDir.get(conv.workspaceDir)!.push(conv)
    } else if (conv.mode === 'sandbox') {
      sandboxConvs.push(conv)
    } else {
      // 未选目录的 Local 草稿先暂列在 Sandbox 分组旁或等待用户选目录(仍可通过 activeId 访问)
      sandboxConvs.push(conv)
    }
  }

  const groups: ConversationGroup[] = []
  if (!opts.hideEmptyGroups || sandboxConvs.length > 0) {
    groups.push({
      key: 'sandbox',
      mode: 'sandbox',
      workspaceDir: null,
      label: 'Sandbox',
      conversations: sandboxConvs,
    })
  }
  for (const dir of orderedDirs) {
    const list = localByDir.get(dir) ?? []
    if (opts.hideEmptyGroups && list.length === 0) continue
    groups.push({
      key: `local:${dir}`,
      mode: 'local',
      workspaceDir: dir,
      label: dirBasename(dir),
      conversations: list,
    })
  }
  return groups
}

/** 发送前置校验:Local 模式未选目录时禁用发送并给用户明确提示。 */
export function canSendInConversation(conv: Conversation | null): { ok: boolean; reason?: string } {
  if (!conv) return { ok: false, reason: '请先新建或选择一个对话' }
  if (conv.phase === 'interrupted' && conv.activeRunId) {
    return { ok: false, reason: '尚未确认生成已结束，请重新打开会话恢复进度' }
  }
  if (conv.mode === 'local' && !conv.workspaceDir) {
    return { ok: false, reason: '请先在下方选择本地项目目录后再发送' }
  }
  return { ok: true }
}

/** 标题:折叠空白后按 Unicode 码点截前 10 字(与后端 derive_title 同规则);空消息返回 null。 */
export function deriveTitle(text: string): string | null {
  const collapsed = text.replace(/\s+/g, ' ').trim()
  if (!collapsed) return null
  return [...collapsed].slice(0, 10).join('')
}

/** 新建会话归属 Agent:筛选为具体 Agent 用之;「全部」归默认 Agent(无默认取第一条)。 */
export function resolveAgentForNew(filter: string, agents: Agent[]): string | null {
  if (filter !== 'all') return filter
  const def = agents.find((a) => a.is_default) ?? agents[0]
  return def ? def.id : null
}

/** 工具失败围栏语义:结果是含 error 字段的 JSON 字符串 → error,否则 success。 */
function toolStatusFromResult(result: string): ToolStatus {
  try {
    const parsed = JSON.parse(result)
    if (parsed && typeof parsed === 'object' && 'error' in parsed) return 'error'
  } catch {
    // 非 JSON 结果一律按成功 —— 后端围栏把失败藏在字符串里
  }
  return 'success'
}

/** 提取 SubAgent 稳定身份(同 subagent_id 跨多轮追问归为一组,缺省退回 task.id)。 */
export function subagentKey(task: BackgroundTask): string {
  return (typeof task.meta?.subagent_id === 'string' && task.meta.subagent_id) || task.id
}

/** 识别转后台占位 JSON:status === "backgrounded" 且带 task_id。 */
export function parseBackgroundedResult(result: string | undefined): { taskId: string; tool?: string } | null {
  if (!result) return null
  try {
    const parsed = JSON.parse(result)
    const obj = parsed?.status === 'backgrounded' ? parsed : parsed?.result?.status === 'backgrounded' ? parsed.result : null
    if (obj && typeof obj.task_id === 'string') {
      return { taskId: obj.task_id, tool: typeof obj.tool === 'string' ? obj.tool : undefined }
    }
  } catch {
    // 非 JSON 忽略
  }
  return null
}

/** BackgroundTask 状态 → ToolCallCard 五态映射。 */
export function toolStatusFromTask(status: BackgroundTaskStatus): ToolStatus {
  switch (status) {
    case 'running':
      return 'running'
    case 'completed':
      return 'success'
    case 'failed':
      return 'error'
    case 'cancelled':
      return 'cancelled'
    case 'interrupted':
      return 'interrupted'
  }
}

function parseTaskResultContent(content: string | null | undefined): TaskResultItem[] {
  if (!content) return []
  try {
    const parsed = JSON.parse(content)
    if (Array.isArray(parsed?.tasks)) return parsed.tasks as TaskResultItem[]
  } catch {
    // 解析失败返回空数组,不炸渲染
  }
  return []
}

/** 从工具结果 JSON 中提取 A2A 结构化元数据(兼容前景成功 result.{context_id,...} 与前景失败 error.meta)。 */
export function extractToolMeta(result: string | undefined): ToolMeta | null {
  if (!result) return null
  try {
    const parsed = JSON.parse(result)
    if (!parsed || typeof parsed !== 'object') return null
    if (parsed.meta && typeof parsed.meta === 'object') {
      return parsed.meta as ToolMeta
    }
    const inner = parsed.result && typeof parsed.result === 'object' ? parsed.result : parsed
    if (
      typeof inner.context_id === 'string' ||
      typeof inner.target_agent_id === 'string' ||
      typeof inner.target_agent_name === 'string' ||
      typeof inner.task_id === 'string'
    ) {
      return {
        target_agent_id: typeof inner.target_agent_id === 'string' ? inner.target_agent_id : undefined,
        target_agent_name: typeof inner.target_agent_name === 'string' ? inner.target_agent_name : undefined,
        context_id: typeof inner.context_id === 'string' ? inner.context_id : undefined,
        task_id: typeof inner.task_id === 'string' ? inner.task_id : undefined,
      }
    }
  } catch {
    // 非 JSON 忽略
  }
  return null
}

function mergeToolMeta(...metas: (ToolMeta | null | undefined)[]): ToolMeta | undefined {
  const merged: Record<string, unknown> = {}
  let bestActionSeq = -1
  for (const m of metas) {
    if (!m) continue
    const incomingSeq = typeof m.last_action_seq === 'number' ? m.last_action_seq : -1
    for (const [k, v] of Object.entries(m)) {
      if (v === undefined || v === null || v === '') continue
      if (k === 'last_action' || k === 'last_action_seq') {
        if (incomingSeq >= bestActionSeq) {
          merged[k] = v
        }
        continue
      }
      merged[k] = v
    }
    if (incomingSeq >= bestActionSeq) bestActionSeq = incomingSeq
  }
  return Object.keys(merged).length > 0 ? (merged as ToolMeta) : undefined
}

/** 判断某条后台任务/工具是否因显式停止父 Run 而被级联取消。 */
export function isCascadeCancelled(errorOrResult?: string | null): boolean {
  if (!errorOrResult) return false
  if (errorOrResult.includes('cancelled with parent run')) return true
  try {
    const parsed = JSON.parse(errorOrResult)
    return typeof parsed?.error === 'string' && parsed.error.includes('cancelled with parent run')
  } catch {
    return false
  }
}

/** 根据后端 cancel_run 返回的 cascade_cancel 摘要生成会话提示文案(全取消 / 部分未停止 / 停止前已完成)。 */
export function formatCascadeCancelNotice(
  cascade: CascadeCancelSummary | null | undefined,
): { tone: 'stopped' | 'error'; content: string } | null {
  if (!cascade) return null
  const { cancelled, unstopped, already_terminal: alreadyTerminal } = cascade
  const fmtNames = (items: { label: string }[]) =>
    items
      .slice(0, 4)
      .map((i) => i.label)
      .join('、') + (items.length > 4 ? ` 等 ${items.length} 项` : '')

  if (unstopped.length > 0) {
    const parts: string[] = ['已停止生成']
    if (cancelled.length > 0) parts.push(`已终止 ${cancelled.length} 个任务`)
    parts.push(`另有 ${unstopped.length} 个未能确认停止（${fmtNames(unstopped)}），请在后台任务栏查看或重试终止`)
    return { tone: 'error', content: parts.join('；') }
  }
  if (cancelled.length > 0 && alreadyTerminal.length > 0) {
    return {
      tone: 'stopped',
      content: `已停止生成；已级联终止 ${cancelled.length} 个任务（${fmtNames(cancelled)}），另有 ${alreadyTerminal.length} 个在停止前已完成`,
    }
  }
  if (cancelled.length > 0) {
    return {
      tone: 'stopped',
      content: `已停止生成，并已级联终止本轮 ${cancelled.length} 个任务（${fmtNames(cancelled)}）`,
    }
  }
  return null
}

/** 以 background_tasks 为单一事实源覆写 ToolCallCard 状态与结果(运行中保留占位,终局展示 result/error)。 */
function overlayBackgroundTask(
  tool: Extract<Entry, { kind: 'tool' }>,
  task: BackgroundTask,
  fallbackResult?: string,
): Extract<Entry, { kind: 'tool' }> {
  const finalResult =
    task.result ??
    (task.error ? JSON.stringify({ error: task.error }) : (fallbackResult ?? tool.result))
  return {
    ...tool,
    background: true,
    taskId: task.id,
    status: toolStatusFromTask(task.status),
    result: finalResult,
    meta: mergeToolMeta(tool.meta, extractToolMeta(finalResult), task.meta),
  }
}

/** 终局收尾共用:非后台运行中卡片置 interrupted 并追加 notice。 */
function finishEntries(entries: Entry[], tone: 'error' | 'stopped', content: string): Entry[] {
  const next = entries.map((e) =>
    e.kind === 'tool' && e.status === 'running' && !e.background
      ? { ...e, status: 'interrupted' as const }
      : e,
  )
  next.push({ kind: 'notice', id: nextId(), tone, content })
  return next
}

/** SSE 事件 → 新会话对象(不改动入参);seq <= lastSeq 的重放重复事件直接丢弃。 */
export function applyEvent(conv: Conversation, event: SseEvent): Conversation {
  if (event.seq <= conv.lastSeq) return conv
  const next: Conversation = { ...conv, entries: [...conv.entries], lastSeq: event.seq }
  const entries = next.entries
  const last = entries[entries.length - 1]

  switch (event.type) {
    case 'text_delta': {
      if (last?.kind === 'assistant' && entries.length !== conv.wakeupEntryStart) {
        entries[entries.length - 1] = { ...last, content: last.content + event.content }
      } else if (event.content.trim()) {
        entries.push({
          kind: 'assistant',
          id: nextId(),
          content: event.content,
          ...(conv.streamingWakeup ? { wakeup: true } : {}),
        })
      }
      break
    }
    case 'tool_start': {
      entries.push({
        kind: 'tool',
        id: event.id,
        name: event.name,
        args: event.args,
        status: 'running',
      })
      break
    }
    case 'tool_meta': {
      const i = entries.findIndex((e) => e.kind === 'tool' && e.id === event.id)
      if (i !== -1) {
        const tool = entries[i] as Extract<Entry, { kind: 'tool' }>
        const nextMeta = mergeToolMeta(tool.meta, event.meta)
        const taskId =
          tool.taskId ??
          (typeof nextMeta?.task_id === 'string'
            ? nextMeta.task_id
            : typeof nextMeta?.subagent_id === 'string'
              ? nextMeta.subagent_id
              : undefined)
        entries[i] = { ...tool, taskId, meta: nextMeta }
      }
      break
    }
    case 'task_result': {
      if (event.tasks.length > 0) {
        const incomingIds = new Set(event.tasks.map((t) => t.task_id))
        const alreadyPresent = entries.some(
          (e) =>
            e.kind === 'task_result' &&
            e.tasks.length === incomingIds.size &&
            e.tasks.every((t) => incomingIds.has(t.task_id)),
        )
        if (!alreadyPresent) {
          entries.push({
            kind: 'task_result',
            id: nextId(),
            tasks: event.tasks,
            wakeup: Boolean(event.wakeup),
          })
        }
      }
      break
    }
    case 'tool_end': {
      const i = entries.findIndex((e) => e.kind === 'tool' && e.id === event.id)
      if (i !== -1) {
        const tool = entries[i] as Extract<Entry, { kind: 'tool' }>
        const bg = parseBackgroundedResult(event.result)
        const linked = conv.backgroundTasks.find(
          (t) => t.tool_call_id === event.id || (bg && t.id === bg.taskId),
        )
        if (linked) {
          entries[i] = overlayBackgroundTask(tool, linked, event.result)
        } else if (bg) {
          entries[i] = {
            ...tool,
            result: event.result,
            status: 'running',
            background: true,
            taskId: bg.taskId,
          }
        } else {
          entries[i] = {
            ...tool,
            result: event.result,
            status: tool.status === 'running' ? toolStatusFromResult(event.result) : tool.status,
            meta: mergeToolMeta(tool.meta, extractToolMeta(event.result)),
            ...(event.attachments?.length ? { attachments: event.attachments } : {}),
          }
        }
      }
      break
    }
    case 'compaction_start': {
      next.compacting = true
      break
    }
    case 'compaction_end': {
      next.compacting = false
      break
    }
    case 'done': {
      next.compacting = false
      next.phase = 'idle'
      next.runStatus = 'completed'
      next.activeRunId = null
      next.streamingWakeup = false
      next.updatedAt = Date.now()
      break
    }
    case 'error': {
      next.compacting = false
      next.phase = 'interrupted'
      next.runStatus = 'failed'
      next.activeRunId = null
      next.streamingWakeup = false
      next.entries = finishEntries(entries, 'error', event.message)
      break
    }
    case 'cancelled': {
      next.compacting = false
      next.phase = 'interrupted'
      next.runStatus = 'cancelled'
      next.activeRunId = null
      next.streamingWakeup = false
      next.entries = finishEntries(entries, 'stopped', '已停止生成')
      break
    }
  }
  if (!next.streamingWakeup) next.wakeupEntryStart = undefined
  return next
}

/** 会话级 SSE 事件 → 更新 backgroundTasks / runningTaskCount / 对应 ToolCallCard 原地状态与唤醒流式态。 */
export function applySessionEvent(conv: Conversation, event: SessionSseEvent): Conversation {
  if (event.type === 'wakeup_run_started') {
    if (conv.streamingWakeup && conv.activeRunId === event.run_id) return conv
    return {
      ...conv,
      activeRunId: event.run_id,
      phase: 'streaming',
      runStatus: 'running',
      streamingWakeup: true,
      wakeupEntryStart: conv.entries.length,
      compacting: false,
      lastSeq: 0,
    }
  }
  const task = event.task
  const idx = conv.backgroundTasks.findIndex((t) => t.id === task.id)
  const mergedTask: BackgroundTask =
    idx === -1
      ? task
      : (() => {
          const prev = conv.backgroundTasks[idx]
          // 拒绝终局回退到 running、拒绝已投递回退到未投递、拒绝旧 last_action_seq 覆盖新动作
          const status = prev.status !== 'running' && task.status === 'running' ? prev.status : task.status
          return {
            ...task,
            status,
            notice_delivered: prev.notice_delivered || task.notice_delivered,
            meta: mergeToolMeta(prev.meta, task.meta) ?? null,
          }
        })()
  const nextTasks =
    idx === -1
      ? [...conv.backgroundTasks, mergedTask]
      : conv.backgroundTasks.map((t, i) => (i === idx ? mergedTask : t))
  const nextRunningCount = nextTasks.filter((t) => t.status === 'running').length
  const nextEntries = conv.entries.map((e) => {
    if (e.kind !== 'tool') return e
    if (e.taskId !== mergedTask.id && e.id !== mergedTask.tool_call_id) return e
    return overlayBackgroundTask(e, mergedTask)
  })
  return {
    ...conv,
    backgroundTasks: nextTasks,
    runningTaskCount: nextRunningCount,
    entries: nextEntries,
  }
}

/** 唤醒的详情与订阅并行:用 DB 补回历史和开头的回执,保留已到达的本轮流,按任务 ID 去重。 */
export function entriesForDetail(runs: RunRecord[], tasks: BackgroundTask[], live?: Conversation): Entry[] {
  if (!live) return entriesFromRuns(runs, tasks)
  if (live.wakeupEntryStart === undefined) return live.entries
  const tail = live.entries.slice(live.wakeupEntryStart)
  const seen = new Set(tail.flatMap((e) => e.kind === 'task_result' ? e.tasks.map((t) => t.task_id) : []))
  const history = entriesFromRuns(runs, tasks).filter(
    (e) => e.kind !== 'task_result' || !e.tasks.every((t) => seen.has(t.task_id)),
  )
  return [...history, ...tail]
}

const RUN_NOTICE: Record<Exclude<RunStatus, 'completed' | 'running'>, { tone: 'error' | 'stopped'; fallback: string }> = {
  failed: { tone: 'error', fallback: '生成失败' },
  cancelled: { tone: 'stopped', fallback: '已取消' },
  interrupted: { tone: 'error', fallback: '已中断(服务重启)' },
}

/** 从落库的 run 历史与 backgroundTasks 重建 entries:
 * - subtype="task_result" 渲染为回执分隔条(绝不画用户气泡)
 * - trigger="task_wakeup" 的 run 不画用户气泡,assistant 带 wakeup 标记
 * - backgrounded 工具卡片结合 backgroundTasks 呈现五态(含 run 已结束但后台仍在跑的 running 态) */
export function entriesFromRuns(runs: RunRecord[], backgroundTasks: BackgroundTask[] = []): Entry[] {
  const taskById = new Map(backgroundTasks.map((t) => [t.id, t]))
  const taskByCallId = new Map(backgroundTasks.map((t) => [t.tool_call_id, t]))
  const entries: Entry[] = []

  for (const run of runs) {
    const isWakeup = run.trigger === 'task_wakeup'
    const msgs = run.messages ?? []
    let bodyStart = 0

    let userAttachments: ImageAttachment[] | undefined
    // 提取 run 开头的 context(跳过)与前置 task_result(画分隔条),用户 run 随后画 prompt 气泡与用户图片
    while (bodyStart < msgs.length) {
      const m = msgs[bodyStart]
      if (m.role === 'user' && m.subtype === 'context') {
        bodyStart++
        continue
      }
      if (m.role === 'user' && m.subtype === 'task_result') {
        const items = parseTaskResultContent(m.content)
        if (items.length > 0) {
          entries.push({ kind: 'task_result', id: `${run.id}:tr${bodyStart}`, tasks: items, wakeup: isWakeup })
        }
        bodyStart++
        continue
      }
      if (!isWakeup && m.role === 'user' && !m.subtype) {
        if (Array.isArray(m.attachments) && m.attachments.length > 0) {
          userAttachments = m.attachments
        }
        bodyStart++
      }
      break
    }

    if (!isWakeup) {
      entries.push({
        kind: 'user',
        id: `${run.id}:user`,
        content: run.prompt,
        ...(userAttachments ? { attachments: userAttachments } : {}),
      })
    }

    const runEntryStart = entries.length
    if (run.status !== 'running' && msgs.length > bodyStart) {
      for (const msg of msgs.slice(bodyStart)) {
        if (msg.subtype === 'context') continue
        if (msg.role === 'user' && msg.subtype === 'task_result') {
          const items = parseTaskResultContent(msg.content)
          if (items.length > 0) {
            // 中途注入的 task_result 永远不标 wakeup=true(只有 task_wakeup run 开头的首批回执才标唤醒)
            entries.push({ kind: 'task_result', id: `${run.id}:tr${entries.length}`, tasks: items, wakeup: false })
          }
          continue
        }
        if (msg.role === 'assistant') {
          if (msg.content && msg.content.trim()) {
            entries.push({
              kind: 'assistant',
              id: `${run.id}:a${entries.length}`,
              content: msg.content,
              ...(isWakeup ? { wakeup: true } : {}),
            })
          }
          for (const tc of msg.tool_calls ?? []) {
            let args: Record<string, unknown> = {}
            try {
              args = JSON.parse(tc.function.arguments) as Record<string, unknown>
            } catch {
              // 参数 JSON 损坏时以空对象建卡,结果仍可看
            }
            const baseTool: Extract<Entry, { kind: 'tool' }> = {
              kind: 'tool',
              id: tc.id,
              name: tc.function.name,
              args,
              status: 'running',
            }
            const linked = taskByCallId.get(tc.id)
            entries.push(linked ? overlayBackgroundTask(baseTool, linked) : baseTool)
          }
        } else if (msg.role === 'tool') {
          const i = entries.findIndex((e) => e.kind === 'tool' && e.id === msg.tool_call_id)
          if (i !== -1) {
            const tool = entries[i] as Extract<Entry, { kind: 'tool' }>
            const result = msg.content ?? ''
            const bg = parseBackgroundedResult(result)
            const linked = taskByCallId.get(tool.id) ?? (bg ? taskById.get(bg.taskId) : undefined)
            if (linked) {
              entries[i] = overlayBackgroundTask(tool, linked, result)
            } else if (bg) {
              entries[i] = {
                ...tool,
                background: true,
                taskId: bg.taskId,
                status: 'running',
                result,
              }
            } else {
              entries[i] = {
                ...tool,
                result,
                status: toolStatusFromResult(result),
                meta: mergeToolMeta(tool.meta, extractToolMeta(result)),
                ...(Array.isArray(msg.attachments) && msg.attachments.length > 0
                  ? { attachments: msg.attachments }
                  : {}),
              }
            }
          }
        }
      }
      // 没等到结果的普通卡片不应停在 running;仍在后台执行的 background 卡片保持 running
      const settled = run.status === 'completed' ? 'success' : 'interrupted'
      for (let i = runEntryStart; i < entries.length; i++) {
        const e = entries[i]
        if (e.kind === 'tool' && e.status === 'running' && !e.background) {
          entries[i] = { ...e, status: settled }
        }
      }
    }
    if (run.status === 'failed' || run.status === 'cancelled' || run.status === 'interrupted') {
      const notice = RUN_NOTICE[run.status]
      entries.push({
        kind: 'notice',
        id: `${run.id}:notice`,
        tone: notice.tone,
        content: run.error || notice.fallback,
      })
    }
  }
  return entries
}

/** 毫秒时长格式化为 MM:SS(如 00:38 / 01:12)。 */
export function formatDurationMs(ms: number): string {
  const totalSecs = Math.max(0, Math.floor(ms / 1000))
  const mins = Math.floor(totalSecs / 60)
  const secs = totalSecs % 60
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
}

/** 根据 created_at ISO 字符串计算实时已运行耗时 MM:SS。 */
export function formatElapsed(createdAtIso: string, nowMs = Date.now()): string {
  const started = Date.parse(createdAtIso)
  if (Number.isNaN(started)) return '00:00'
  return formatDurationMs(Math.max(0, nowMs - started))
}

/** 后台任务栏可见项:运行中任务 + 尚未投递唤醒的已完成/失败任务(已终局但会话已 failed 且空闲时不滞留)。 */
export function visibleBackgroundBarTasks(
  tasks: BackgroundTask[],
  runStatus: RunStatus | null,
  phase: Conversation['phase'] = 'idle',
): BackgroundTask[] {
  const showPending = phase === 'streaming' || runStatus !== 'failed'
  return tasks.filter(
    (t) =>
      t.status === 'running' ||
      (showPending && (t.status === 'completed' || t.status === 'failed') && !t.notice_delivered),
  )
}

/** 后台任务回执分隔条四态文案与图标语义(对齐设计规范 PFSwB / jfezy)。 */
export function formatTaskResultSummary(
  tasks: TaskResultItem[],
  wakeup: boolean,
  agentName?: string,
): { icon: 'check' | 'error' | 'cancelled' | 'interrupted'; text: string; muted: boolean } {
  const suffix = wakeup ? '已自动唤醒 Agent' : '已同步至本轮上下文'
  if (tasks.length === 1) {
    const t = tasks[0]
    if (t.tool === 'sub_agent') {
      const name = t.label?.trim() || '子任务'
      const wakeTarget = agentName?.trim() || 'Agent'
      const subSuffix = wakeup ? `已自动唤醒 ${wakeTarget}` : '结果已送达本轮对话'
      if (t.status === 'completed') {
        return { icon: 'check', text: `${name}已完成 · ${subSuffix}`, muted: false }
      }
      if (t.status === 'failed') {
        return { icon: 'error', text: `${name}失败 · ${subSuffix}`, muted: false }
      }
      if (t.status === 'cancelled') {
        return { icon: 'cancelled', text: `${name}已终止 · 已同步至本轮对话`, muted: true }
      }
      return { icon: 'interrupted', text: `${name}已中断 · 已同步至本轮对话`, muted: true }
    }
    const toolName = t.label ? `${t.tool} (${t.label})` : t.tool
    const dur = typeof t.duration_ms === 'number' ? ` (${formatDurationMs(t.duration_ms)})` : ''
    if (t.status === 'completed') {
      return { icon: 'check', text: `后台任务已完成 · ${toolName}${dur} · ${suffix}`, muted: false }
    }
    if (t.status === 'failed') {
      return { icon: 'error', text: `后台任务失败 · ${toolName}${dur} · ${suffix}`, muted: false }
    }
    if (t.status === 'cancelled') {
      const cancelHead = isCascadeCancelled(t.error) ? '后台任务随主任务停止已级联终止' : '后台任务已手动终止'
      return { icon: 'cancelled', text: `${cancelHead} · ${toolName} · 已同步至本轮上下文`, muted: true }
    }
    return { icon: 'interrupted', text: `服务重启中断后台任务 · ${toolName} · 已同步至本轮上下文`, muted: true }
  }

  const counts = { completed: 0, failed: 0, cancelled: 0, interrupted: 0 }
  for (const t of tasks) {
    if (t.status in counts) counts[t.status as keyof typeof counts]++
  }
  const parts: string[] = []
  if (counts.completed) parts.push(`${counts.completed} 成功`)
  if (counts.failed) parts.push(`${counts.failed} 失败`)
  if (counts.cancelled) parts.push(`${counts.cancelled} 已终止`)
  if (counts.interrupted) parts.push(`${counts.interrupted} 已中断`)
  const labels = tasks.map((t) => t.label?.trim()).filter((x): x is string => Boolean(x))
  const detail = labels.length > 0 ? `${parts.join(' · ')}：${labels.join('、')}` : parts.join(' · ')
  const multiSuffix = wakeup ? '已合并唤醒 Agent' : '已同步至本轮上下文'
  const hasSuccess = counts.completed > 0
  const hasFailed = counts.failed > 0
  const icon = hasSuccess ? 'check' : hasFailed ? 'error' : counts.cancelled > 0 ? 'cancelled' : 'interrupted'
  const muted = !hasSuccess && !hasFailed
  return {
    icon,
    text: `${tasks.length} 个后台任务已结束（${detail}）· ${multiSuffix}`,
    muted,
  }
}

/** 相对时间:刚刚 / N 分钟前 / N 小时前 / 昨天 / N 天前 / 回退日期。 */
export function formatRelativeTime(ts: number, now = Date.now()): string {
  const diff = Math.max(0, now - ts)
  const MIN = 60_000
  const HOUR = 60 * MIN
  const DAY = 24 * HOUR
  if (diff < MIN) return '刚刚'
  if (diff < HOUR) return `${Math.floor(diff / MIN)} 分钟前`
  if (diff < DAY) return `${Math.floor(diff / HOUR)} 小时前`
  const days = Math.floor(diff / DAY)
  if (days === 1) return '昨天'
  if (days < 30) return `${days} 天前`
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}
