/* 前端数据模型与后端契约类型(spec §3)。apiMessages 是 done 回传的原始 JSON,原样保存原样发送,前端不解释内部结构。 */

export interface User {
  id: string
  username: string
}

export interface AuthResponse {
  access_token: string
  user: User
}

export interface Agent {
  id: string
  name: string
  system_prompt: string
  is_default: boolean
}

export type ToolStatus = 'running' | 'success' | 'error' | 'interrupted'

export type Entry =
  | { kind: 'user'; id: string; content: string }
  | { kind: 'assistant'; id: string; content: string }
  | {
      kind: 'tool'
      id: string
      name: string
      args: Record<string, unknown>
      result?: string
      status: ToolStatus
    }
  | { kind: 'notice'; id: string; tone: 'error' | 'stopped'; content: string }

export interface Conversation {
  id: string
  agentId: string
  title: string | null
  createdAt: number
  updatedAt: number
  apiMessages: unknown[]
  entries: Entry[]
  phase: 'idle' | 'streaming' | 'interrupted'
}

export type SseEvent =
  | { type: 'text_delta'; content: string }
  | { type: 'tool_start'; id: string; name: string; args: Record<string, unknown> }
  | { type: 'tool_end'; id: string; result: string }
  | { type: 'done'; messages: unknown[] }
  | { type: 'error'; message: string }
