/*
后端 API 客户端:Agent CRUD + sessions/runs 契约(session-persistence spec §5)。
SSE 消费用 fetch + ReadableStream(POST 不能用 EventSource):文本缓冲区按 \n\n 切帧、
逐帧 JSON.parse,半帧跨 chunk 缓冲;心跳注释行天然被忽略。后端无 CORS,开发期走 Vite proxy。
*/

import { authedFetch } from './auth'

import type {
  Agent,
  RunStatusResult,
  SessionDetail,
  SessionSummary,
  SseEvent,
} from './types'

export async function fetchAgents(): Promise<Agent[]> {
  const res = await authedFetch('/api/v1/agents')
  if (!res.ok) throw new Error(`加载 Agent 列表失败(${res.status})`)
  return res.json()
}

/** 单帧 → 事件;data: 前缀剥离,坏帧/注释行(心跳)返回 null(容错不中断流)。 */
export function parseSseFrame(frame: string): SseEvent | null {
  const line = frame.split('\n').find((l) => l.startsWith('data: '))
  if (!line) return null
  try {
    return JSON.parse(line.slice('data: '.length)) as SseEvent
  } catch {
    return null
  }
}

/** 消费一块字节流文本:完整帧解析为事件,半帧留缓冲。 */
export function consumeSseChunk(buffer: string): { events: SseEvent[]; rest: string } {
  const events: SseEvent[] = []
  let rest = buffer
  for (;;) {
    const idx = rest.indexOf('\n\n')
    if (idx === -1) break
    const event = parseSseFrame(rest.slice(0, idx))
    if (event) events.push(event)
    rest = rest.slice(idx + 2)
  }
  return { events, rest }
}

/** 后端错误统一 {detail: ...}(HTTPException),取不到用状态码兜底。 */
async function errorMessage(res: Response): Promise<string> {
  const body = await res.json().catch(() => null)
  return body?.detail ?? `请求失败(${res.status})`
}

/** 流式消费一个已 ok 的 SSE 响应:逐帧回调事件,直到服务端关闭。 */
async function readSse(res: Response, onEvent: (event: SseEvent) => void): Promise<void> {
  const reader = res.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const { events, rest } = consumeSseChunk(buffer)
    buffer = rest
    for (const event of events) onEvent(event)
  }
}

/**
 * POST /api/v1/agents/{agentId}/runs 发起一次 run 并流式回调事件。
 * session/run id 在流开始时即从响应头读到(onStart 先于任何事件回调),
 * 返回值同样携带两者。流开始前 HTTP 错误(404/409/422)抛错带后端 detail。
 */
export async function startRun(
  agentId: string,
  sessionId: string | null,
  content: string,
  onEvent: (event: SseEvent) => void,
  opts?: { onStart?: (sessionId: string, runId: string) => void; signal?: AbortSignal },
): Promise<{ sessionId: string; runId: string }> {
  const body: { content: string; session_id?: string } = { content }
  if (sessionId !== null) body.session_id = sessionId
  const res = await authedFetch(`/api/v1/agents/${agentId}/runs`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
    signal: opts?.signal,
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  const ids = {
    sessionId: res.headers.get('x-session-id') ?? '',
    runId: res.headers.get('x-run-id') ?? '',
  }
  opts?.onStart?.(ids.sessionId, ids.runId)
  await readSse(res, onEvent)
  return ids
}

/** GET /api/v1/runs/{runId}/events?after_seq= :刷新/重开后的重订阅(先重放后实时)。 */
export async function subscribeRunEvents(
  runId: string,
  afterSeq: number,
  onEvent: (event: SseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await authedFetch(`/api/v1/runs/${runId}/events?after_seq=${afterSeq}`, {
    method: 'GET',
    signal,
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  await readSse(res, onEvent)
}

/** GET /api/v1/sessions:当前用户的 session 摘要(可选按 agent 过滤)。 */
export async function fetchSessions(agentId?: string): Promise<SessionSummary[]> {
  const path = agentId ? `/api/v1/sessions?agent_id=${agentId}` : '/api/v1/sessions'
  const res = await authedFetch(path)
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** GET /api/v1/sessions/{id}:session + 全部 run(历史重建数据源)。 */
export async function fetchSessionDetail(id: string): Promise<SessionDetail> {
  const res = await authedFetch(`/api/v1/sessions/${id}`)
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /api/v1/runs/{id}/cancel:显式停止(断订阅不等于停止,停止必须走这里)。 */
export async function cancelRun(runId: string): Promise<RunStatusResult> {
  const res = await authedFetch(`/api/v1/runs/${runId}/cancel`, { method: 'POST' })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** DELETE /api/v1/sessions/{id}:后端会先取消其 running 的 run 再删行。 */
export async function deleteSession(id: string): Promise<void> {
  const res = await authedFetch(`/api/v1/sessions/${id}`, { method: 'DELETE' })
  if (!res.ok) throw new Error(await errorMessage(res))
}

/** POST /api/v1/agents 创建 Agent;name 必填、提示词可空。 */
export async function createAgent(name: string, systemPrompt: string): Promise<Agent> {
  const res = await authedFetch('/api/v1/agents', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ name, system_prompt: systemPrompt }),
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** PATCH /api/v1/agents/{id};请求体只含传入字段(后端 exclude_unset 语义)。 */
export async function updateAgent(
  id: string,
  fields: { name?: string; system_prompt?: string },
): Promise<Agent> {
  const res = await authedFetch(`/api/v1/agents/${id}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(fields),
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** DELETE /api/v1/agents/{id};成功 204 无响应体。 */
export async function deleteAgent(id: string): Promise<void> {
  const res = await authedFetch(`/api/v1/agents/${id}`, { method: 'DELETE' })
  if (!res.ok) throw new Error(await errorMessage(res))
}
