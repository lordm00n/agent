/*
后端 API 客户端:Agent CRUD + sessions/runs 契约(session-persistence spec §5)。
SSE 消费用 fetch + ReadableStream(POST 不能用 EventSource):文本缓冲区按 \n\n 切帧、
逐帧 JSON.parse,半帧跨 chunk 缓冲;心跳注释行天然被忽略。后端无 CORS,开发期走 Vite proxy。
*/

import { authedFetch } from './auth'

import type {
  Agent,
  BackgroundTask,
  ImageAttachment,
  LocalDirectoriesResponse,
  ModelsResponse,
  RunStatusResult,
  SessionDetail,
  SessionMode,
  SessionSseEvent,
  SessionSummary,
  SkillBindingInput,
  SkillDetail,
  SkillDraft,
  SkillFiles,
  SkillSummary,
  SkillVersion,
  SseEvent,
  SubagentDetailResponse,
} from './types'

export async function fetchAgents(): Promise<Agent[]> {
  const res = await authedFetch('/api/v1/agents')
  if (!res.ok) throw new Error(`加载 Agent 列表失败(${res.status})`)
  return res.json()
}

/** GET /api/v1/models:后端 config.toml 暴露的可选模型清单(不含 api_key / base_url)。 */
export async function fetchModels(): Promise<ModelsResponse> {
  const res = await authedFetch('/api/v1/models')
  if (!res.ok) throw new Error(await errorMessage(res))
  const data = await res.json()
  if (!data || !Array.isArray(data.models) || typeof data.default_model !== 'string') {
    throw new Error('模型列表响应格式异常')
  }
  return data as ModelsResponse
}

/** GET /api/v1/agents/{id}:详情含 AGENTS.md 正文(列表不回填正文,编辑页单查)。 */
export async function fetchAgent(id: string): Promise<Agent> {
  const res = await authedFetch(`/api/v1/agents/${id}`)
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

type SseFrame =
  | SseEvent
  | SessionSseEvent
  | { type: 'stream_error'; message: string; retryable?: boolean }

/** 单帧 → 事件;data: 前缀剥离,坏帧/注释行(心跳)返回 null(容错不中断流)。 */
export function parseSseFrame(frame: string): SseFrame | null {
  const line = frame.split('\n').find((l) => l.startsWith('data: '))
  if (!line) return null
  try {
    return JSON.parse(line.slice('data: '.length)) as SseFrame
  } catch {
    return null
  }
}

/** 消费一块字节流文本:完整帧解析为事件,半帧留缓冲。 */
export function consumeSseChunk(buffer: string): { events: SseFrame[]; rest: string } {
  const events: SseFrame[] = []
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
async function readSse<T>(res: Response, onEvent: (event: T) => void): Promise<void> {
  const reader = res.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const { events, rest } = consumeSseChunk(buffer)
    buffer = rest
    for (const event of events) {
      if (event.type === 'stream_error') throw new Error(event.message)
      onEvent(event as T)
    }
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
  opts?: {
    mode?: SessionMode
    workspaceDir?: string | null
    model?: string
    attachmentIds?: string[]
    onStart?: (sessionId: string, runId: string) => void
    signal?: AbortSignal
  },
): Promise<{ sessionId: string; runId: string }> {
  const body: {
    content: string
    session_id?: string
    mode?: SessionMode
    workspace_dir?: string
    model?: string
    attachment_ids?: string[]
  } = { content }
  if (sessionId !== null) body.session_id = sessionId
  if (opts?.mode) body.mode = opts.mode
  if (opts?.workspaceDir) body.workspace_dir = opts.workspaceDir
  if (opts?.model) body.model = opts.model
  if (opts?.attachmentIds?.length) body.attachment_ids = opts.attachmentIds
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
export async function fetchSessionDetail(id: string, signal?: AbortSignal): Promise<SessionDetail> {
  const res = await authedFetch(`/api/v1/sessions/${id}`, { signal })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /api/v1/runs/{id}/cancel:显式停止(断订阅不等于停止,停止必须走这里)。 */
export async function cancelRun(runId: string): Promise<RunStatusResult> {
  const res = await authedFetch(`/api/v1/runs/${runId}/cancel`, { method: 'POST' })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /api/v1/tasks/{taskId}/cancel:手动终止后台任务(幂等,失败抛后端 detail)。 */
export async function cancelBackgroundTask(taskId: string): Promise<BackgroundTask> {
  const res = await authedFetch(`/api/v1/tasks/${taskId}/cancel`, { method: 'POST' })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** GET /api/v1/tasks/{taskId}/subagent:获取 SubAgent 完整多轮 runs/messages 详情(复用主会话结构)。 */
export async function fetchSubagentDetail(
  taskId: string,
  opts?: { signal?: AbortSignal },
): Promise<SubagentDetailResponse> {
  const res = await authedFetch(`/api/v1/tasks/${taskId}/subagent`, {
    method: 'GET',
    signal: opts?.signal,
  })
  if (!res.ok) {
    const err = new Error(await errorMessage(res)) as Error & { status?: number }
    err.status = res.status
    throw err
  }
  return res.json()
}

/** GET /api/v1/sessions/{sessionId}/events:会话级后台任务与自动唤醒 SSE 订阅。 */
export async function subscribeSessionEvents(
  sessionId: string,
  onEvent: (event: SessionSseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await authedFetch(`/api/v1/sessions/${sessionId}/events`, {
    method: 'GET',
    signal,
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  await readSse<SessionSseEvent>(res, onEvent)
}

/** DELETE /api/v1/sessions/{id}:后端会先取消其 running 的 run 再删行。 */
export async function deleteSession(id: string): Promise<void> {
  const res = await authedFetch(`/api/v1/sessions/${id}`, { method: 'DELETE' })
  if (!res.ok) throw new Error(await errorMessage(res))
}

/** GET /api/v1/local/directories:只读浏览本机子目录(path 为空默认返回 Home)。 */
export async function fetchLocalDirectories(
  path?: string,
  showHidden = false,
): Promise<LocalDirectoriesResponse> {
  const params = new URLSearchParams()
  if (path) params.set('path', path)
  if (showHidden) params.set('show_hidden', 'true')
  const qs = params.toString()
  const res = await authedFetch(`/api/v1/local/directories${qs ? `?${qs}` : ''}`)
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /api/v1/agents 创建 Agent;skills/local_dirs/orchestration_targets 有配置才带(随保存一并提交)。 */
export async function createAgent(
  name: string,
  agentsMd: string,
  skills: SkillBindingInput[] = [],
  localDirs: string[] = [],
  orchestrationTargets: string[] = [],
): Promise<Agent> {
  const payload: {
    name: string
    agents_md: string
    skills?: SkillBindingInput[]
    local_dirs?: string[]
    orchestration_targets?: string[]
  } = {
    name,
    agents_md: agentsMd,
  }
  if (skills.length) payload.skills = skills
  if (localDirs.length) payload.local_dirs = localDirs
  if (orchestrationTargets.length) payload.orchestration_targets = orchestrationTargets
  const res = await authedFetch('/api/v1/agents', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** PATCH /api/v1/agents/{id};请求体只含传入字段(后端 exclude_unset 语义)。 */
export async function updateAgent(
  id: string,
  fields: {
    name?: string
    agents_md?: string
    expected_revision?: string
    skills?: SkillBindingInput[]
    local_dirs?: string[]
    orchestration_targets?: string[]
  },
): Promise<Agent> {
  const res = await authedFetch(`/api/v1/agents/${id}`, {
    method: 'PATCH',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(fields),
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** GET /api/v1/skills:中央库列表(含最新版本与绑定数)。 */
export async function fetchSkills(): Promise<SkillSummary[]> {
  const res = await authedFetch('/api/v1/skills')
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** GET /api/v1/skills/{id}:详情聚合(版本历史、绑定 Agents、草稿摘要)。 */
export async function fetchSkill(id: string): Promise<SkillDetail> {
  const res = await authedFetch(`/api/v1/skills/${id}`)
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** GET /api/v1/skills/{id}/files:指定版本或草稿的文件与文本内容。 */
export async function fetchSkillFiles(
  id: string,
  opts?: { versionId?: string; draft?: boolean },
): Promise<SkillFiles> {
  const params = new URLSearchParams()
  if (opts?.draft) params.set('draft', 'true')
  if (opts?.versionId) params.set('version_id', opts.versionId)
  const qs = params.toString()
  const res = await authedFetch(`/api/v1/skills/${id}/files${qs ? `?${qs}` : ''}`)
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /api/v1/skills/uploads:multipart ZIP 导入,任一 skill 校验失败整批 400。 */
export async function uploadSkillZip(
  file: File,
): Promise<{ skill: SkillSummary; version: SkillVersion; created: boolean }[]> {
  const form = new FormData()
  form.append('file', file)
  const res = await authedFetch('/api/v1/skills/uploads', { method: 'POST', body: form })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /api/v1/skills/{id}/draft:建草稿(物化最新版本文件,已有草稿幂等返回)。 */
export async function createSkillDraft(id: string): Promise<SkillDraft> {
  const res = await authedFetch(`/api/v1/skills/${id}/draft`, { method: 'POST' })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** PUT 草稿文件:revision 乐观锁,不符后端返回 409(detail 直接展示)。 */
export async function saveSkillDraftFile(
  id: string,
  path: string,
  content: string,
  revision: number,
  draftId: string,
): Promise<SkillDraft> {
  const res = await authedFetch(`/api/v1/skills/${id}/draft/files/${path}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ content, revision, draft_id: draftId }),
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /api/v1/skills/{id}/publish:发布草稿为下一版本;无变更返回 409。 */
export async function publishSkill(id: string, draftId: string, revision: number): Promise<SkillVersion> {
  const params = new URLSearchParams({ draft_id: draftId, revision: String(revision) })
  const res = await authedFetch(`/api/v1/skills/${id}/publish?${params}`, { method: 'POST' })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** 放弃已确认的草稿;服务端拒绝删除其他实例刚更新或重新创建的草稿。 */
export async function discardSkillDraft(id: string, draftId: string, revision: number): Promise<void> {
  const params = new URLSearchParams({ draft_id: draftId, revision: String(revision) })
  const res = await authedFetch(`/api/v1/skills/${id}/draft?${params}`, { method: 'DELETE' })
  if (!res.ok) throw new Error(await errorMessage(res))
}

/** DELETE /api/v1/agents/{id};成功 204 无响应体。 */
export async function deleteAgent(id: string, revision?: string): Promise<void> {
  const query = revision ? `?expected_revision=${encodeURIComponent(revision)}` : ''
  const res = await authedFetch(`/api/v1/agents/${id}${query}`, { method: 'DELETE' })
  if (!res.ok) throw new Error(await errorMessage(res))
}

/** POST /api/v1/attachments/images:上传图片(PNG/JPEG/WebP/GIF,上限 10MB)至 S3 并返回元数据。 */
export async function uploadImageAttachment(
  file: File,
  opts?: { signal?: AbortSignal },
): Promise<ImageAttachment> {
  const form = new FormData()
  form.append('file', file)
  const res = await authedFetch('/api/v1/attachments/images', {
    method: 'POST',
    body: form,
    signal: opts?.signal,
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  const data = (await res.json()) as ImageAttachment & { attachment_id?: string }
  return {
    id: data.id ?? data.attachment_id ?? '',
    media_type: data.media_type,
    width: data.width,
    height: data.height,
    byte_size: data.byte_size,
    preview_url: data.preview_url,
    filename: file.name,
  }
}

// 按 attachment_id 缓存经 Bearer JWT 拉取的 ObjectURL,避免消息重渲染与灯箱重复请求 S3
const attachmentUrlCache = new Map<string, Promise<string>>()
const resolvedObjectUrls = new Map<string, string>()

/** GET /api/v1/attachments/{id}:带 Bearer JWT 拉取图片字节并转 ObjectURL 缓存;失败清缓存支持重试。 */
export function fetchAttachmentObjectUrl(attachmentId: string): Promise<string> {
  const existing = attachmentUrlCache.get(attachmentId)
  if (existing) return existing
  const promise = (async () => {
    const res = await authedFetch(`/api/v1/attachments/${attachmentId}`)
    if (!res.ok) throw new Error(await errorMessage(res))
    const blob = await res.blob()
    const url = URL.createObjectURL(blob)
    resolvedObjectUrls.set(attachmentId, url)
    return url
  })().catch((err) => {
    attachmentUrlCache.delete(attachmentId)
    throw err
  })
  attachmentUrlCache.set(attachmentId, promise)
  return promise
}

/** 清理缓存的 ObjectURL(登出或单测隔离用)。 */
export function clearAttachmentCache(): void {
  for (const url of resolvedObjectUrls.values()) {
    URL.revokeObjectURL(url)
  }
  resolvedObjectUrls.clear()
  attachmentUrlCache.clear()
}
