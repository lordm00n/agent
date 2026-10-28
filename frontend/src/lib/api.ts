/*
后端 API 客户端:Agent CRUD + fetchAgents 列表;streamChat 用 fetch POST 消费 SSE
(POST 不能用 EventSource),文本缓冲区按 \n\n 切帧、逐帧 JSON.parse,
半帧跨 chunk 缓冲不解析。后端无 CORS,开发期走 Vite proxy /api → 127.0.0.1:8000。
*/

import { authedFetch } from './auth'

import type { Agent, SseEvent } from './types'

export async function fetchAgents(): Promise<Agent[]> {
  const res = await authedFetch('/api/v1/agents')
  if (!res.ok) throw new Error(`加载 Agent 列表失败(${res.status})`)
  return res.json()
}

/** 单帧 → 事件;data: 前缀剥离,坏帧/注释行返回 null(容错不中断流)。 */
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

/**
 * POST /api/v1/agents/{id}/chat 并流式回调事件。
 * 流开始前 HTTP 错误(agent 不存在等)抛错,message 取后端 {detail}。
 */
export async function streamChat(
  agentId: string,
  messages: unknown[],
  onEvent: (event: SseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await authedFetch(`/api/v1/agents/${agentId}/chat`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ messages }),
    signal,
  })
  if (!res.ok) throw new Error(await errorMessage(res))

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
