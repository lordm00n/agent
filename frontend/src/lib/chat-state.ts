/*
会话状态纯函数(session-persistence spec §5/§8):组件只渲染,状态转换全在这里,可直接单测。
entries 有两个来源且只在终局对齐:进行中由带 seq 的 SSE 事件增量构建(applyEvent),
已落库的由 run 历史重建(entriesFromRuns);历史权威在后端,前端不再持有 apiMessages。
*/

import type {
  Agent,
  Conversation,
  Entry,
  RunRecord,
  RunStatus,
  SessionMode,
  SseEvent,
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
  }
}

/** 提取绝对路径的末尾目录名,根目录返回 /。 */
export function dirBasename(path: string): string {
  const trimmed = path.replace(/\/+$/, '')
  if (!trimmed) return '/'
  const idx = trimmed.lastIndexOf('/')
  return idx === -1 ? trimmed : trimmed.slice(idx + 1)
}

/** 按运行环境分组:固定首位 Sandbox,其后依次为各本地项目目录。
 * 筛选单 Agent 时其配置的空目录也显示为空分组;历史会话指向被移除目录时保留分组。 */
export function groupConversations(
  conversations: Conversation[],
  opts: { agentFilter: string; agents: Agent[] | null },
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

  if (opts.agentFilter !== 'all' && opts.agents) {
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

  const groups: ConversationGroup[] = [
    { key: 'sandbox', mode: 'sandbox', workspaceDir: null, label: 'Sandbox', conversations: sandboxConvs },
  ]
  for (const dir of orderedDirs) {
    groups.push({
      key: `local:${dir}`,
      mode: 'local',
      workspaceDir: dir,
      label: dirBasename(dir),
      conversations: localByDir.get(dir) ?? [],
    })
  }
  return groups
}

/** 发送前置校验:Local 模式未选目录时禁用发送并给用户明确提示。 */
export function canSendInConversation(conv: Conversation | null): { ok: boolean; reason?: string } {
  if (!conv) return { ok: false, reason: '请先新建或选择一个对话' }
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

/** 终局收尾共用:running 卡片置 interrupted 并追加 notice。 */
function finishEntries(entries: Entry[], tone: 'error' | 'stopped', content: string): Entry[] {
  const next = entries.map((e) =>
    e.kind === 'tool' && e.status === 'running' ? { ...e, status: 'interrupted' as const } : e,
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
      if (last?.kind === 'assistant') {
        entries[entries.length - 1] = { ...last, content: last.content + event.content }
      } else {
        entries.push({ kind: 'assistant', id: nextId(), content: event.content })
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
    case 'tool_end': {
      const i = entries.findIndex((e) => e.kind === 'tool' && e.id === event.id)
      if (i !== -1) {
        const tool = entries[i] as Extract<Entry, { kind: 'tool' }>
        entries[i] = {
          ...tool,
          result: event.result,
          status: tool.status === 'running' ? toolStatusFromResult(event.result) : tool.status,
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
      next.updatedAt = Date.now()
      break
    }
    case 'error': {
      next.compacting = false
      next.phase = 'interrupted'
      next.runStatus = 'failed'
      next.activeRunId = null
      next.entries = finishEntries(entries, 'error', event.message)
      break
    }
    case 'cancelled': {
      next.compacting = false
      next.phase = 'interrupted'
      next.runStatus = 'cancelled'
      next.activeRunId = null
      next.entries = finishEntries(entries, 'stopped', '已停止生成')
      break
    }
  }
  return next
}

const RUN_NOTICE: Record<Exclude<RunStatus, 'completed' | 'running'>, { tone: 'error' | 'stopped'; fallback: string }> = {
  failed: { tone: 'error', fallback: '生成失败' },
  cancelled: { tone: 'stopped', fallback: '已取消' },
  interrupted: { tone: 'error', fallback: '已中断(服务重启)' },
}

/** 从落库的 run 历史重建 entries:用户气泡用 prompt 原文;已落库的 messages 跳过首条 user
 * 还原 assistant 文本与工具卡片(未完成 run 同样渲染);未完成 run 末尾再跟状态 notice。
 * running 的 run 只画 prompt —— 其内容由 SSE 重放重建,避免与详情重复。 */
export function entriesFromRuns(runs: RunRecord[]): Entry[] {
  const entries: Entry[] = []
  for (const run of runs) {
    entries.push({ kind: 'user', id: `${run.id}:user`, content: run.prompt })
    if (run.status !== 'running' && run.messages) {
      for (const msg of run.messages.slice(1)) {
        // hook 注入的背景上下文不渲染成气泡:显式跳过,不靠"只渲染 assistant/tool"顺带忽略
        if (msg.subtype === 'context') continue
        if (msg.role === 'assistant') {
          if (msg.content) {
            entries.push({ kind: 'assistant', id: `${run.id}:a${entries.length}`, content: msg.content })
          }
          for (const tc of msg.tool_calls ?? []) {
            let args: Record<string, unknown> = {}
            try {
              args = JSON.parse(tc.function.arguments) as Record<string, unknown>
            } catch {
              // 参数 JSON 损坏时以空对象建卡,结果仍可看
            }
            entries.push({ kind: 'tool', id: tc.id, name: tc.function.name, args, status: 'running' })
          }
        } else if (msg.role === 'tool') {
          const i = entries.findIndex((e) => e.kind === 'tool' && e.id === msg.tool_call_id)
          if (i !== -1) {
            const tool = entries[i] as Extract<Entry, { kind: 'tool' }>
            const result = msg.content ?? ''
            entries[i] = { ...tool, result, status: toolStatusFromResult(result) }
          }
        }
      }
      // 没等到结果的卡片不应停在 running:completed 兜底 success,未完成置 interrupted
      const settled = run.status === 'completed' ? 'success' : 'interrupted'
      for (const [i, e] of entries.entries()) {
        if (e.kind === 'tool' && e.status === 'running') entries[i] = { ...e, status: settled }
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
