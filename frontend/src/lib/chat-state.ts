/*
会话状态纯函数(spec §3 的 applyEvent 规则表):组件只渲染,状态转换全在这里,可直接单测。
双份数据:apiMessages 只认 done 快照(请求历史),entries 只服务渲染,两者只在 done 边界对齐。
*/

import type { Agent, Conversation, Entry, SseEvent, ToolStatus } from './types'

let seq = 0
/** 前端本地 id,不复用后端 id(除 tool entry 必须用后端 tool_call id 回填)。 */
const nextId = () => `e${++seq}`

export function createConversation(agentId: string): Conversation {
  const now = Date.now()
  return {
    id: crypto.randomUUID(),
    agentId,
    title: null,
    createdAt: now,
    updatedAt: now,
    apiMessages: [],
    entries: [],
    phase: 'idle',
  }
}

/** 首条用户消息折叠空白后作标题;空消息返回 null(列表显示「新对话」)。 */
export function deriveTitle(text: string): string | null {
  const collapsed = text.replace(/\s+/g, ' ').trim()
  return collapsed || null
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
    // 非 JSON 结果一律按成功 —— 后端围栏把失败藏在字符串里,见 spec §8 取舍
  }
  return 'success'
}

/** SSE 事件 → 新会话对象(不改动入参)。 */
export function applyEvent(conv: Conversation, event: SseEvent): Conversation {
  const next: Conversation = { ...conv, entries: [...conv.entries] }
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
    case 'done': {
      next.apiMessages = event.messages
      next.phase = 'idle'
      next.updatedAt = Date.now()
      break
    }
    case 'error': {
      next.phase = 'interrupted'
      for (const [i, e] of entries.entries()) {
        if (e.kind === 'tool' && e.status === 'running') {
          entries[i] = { ...e, status: 'interrupted' }
        }
      }
      entries.push({ kind: 'notice', id: nextId(), tone: 'error', content: event.message })
      break
    }
  }
  return next
}

/** 中断收尾(用户点「停止」或本地异常):与 error 事件同路径,tone 由调用方定;apiMessages 不动。 */
export function interruptConversation(
  conv: Conversation,
  tone: 'error' | 'stopped',
  content: string,
): Conversation {
  const entries = conv.entries.map((e) =>
    e.kind === 'tool' && e.status === 'running' ? { ...e, status: 'interrupted' as const } : e,
  )
  return {
    ...conv,
    entries: [...entries, { kind: 'notice', id: nextId(), tone, content }],
    phase: 'interrupted',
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
