/* 前端数据模型与后端契约类型(session-persistence spec §5/§8)。历史权威在后端:
Conversation 只是列表/详情/订阅的本地视图,entries 由 run 历史重建或 SSE 增量构建。 */

export interface User {
  id: string
  username: string
}

export interface AuthResponse {
  access_token: string
  user: User
}

export type SessionMode = 'sandbox' | 'local'

export interface LocalDirectoryEntry {
  name: string
  path: string
}

export interface LocalDirectoriesResponse {
  current: string
  parent: string | null
  directories: LocalDirectoryEntry[]
}

export interface OrchestrationTarget {
  agent_id: string
  name: string
}

export interface Agent {
  id: string
  name: string
  revision?: string
  agents_md_hash: string
  agents_md?: string | null // 正文仅详情/创建/更新响应有;列表为 null
  is_default: boolean
  skills?: SkillBinding[]
  local_dirs?: string[]
  orchestration_targets?: OrchestrationTarget[]
}

/** Agent 绑定的 Skill 版本(AgentOut.skills)。 */
export interface SkillBinding {
  skill_id: string
  name: string
  description: string
  version_id: string
  version_no: number
  content_hash: string
}

/** 保存 Agent 时提交的绑定(只带 skill/version id)。 */
export interface SkillBindingInput {
  skill_id: string
  version_id: string
}

export interface SkillVersion {
  id: string
  skill_id: string
  version_no: number
  content_hash: string
  file_count: number
  size_bytes: number
  published_at: string | null
}

export interface SkillDraft {
  id: string
  skill_id: string
  base_version_id: string | null
  revision: number
  content_hash: string
  updated_at: string | null
}

export interface BoundAgent {
  agent_id: string
  agent_name: string
  version_id: string
  version_no: number
}

export interface SkillSummary {
  id: string
  name: string
  description: string
  status: string
  latest_version: SkillVersion | null
  binding_count: number
  has_draft: boolean
  updated_at: string | null
}

export interface SkillDetail extends SkillSummary {
  versions: SkillVersion[]
  bindings: BoundAgent[]
  draft: SkillDraft | null
}

export interface SkillFile {
  path: string
  size: number
  sha256: string
  is_text: boolean
  content: string | null
}

export interface SkillFiles {
  source: 'version' | 'draft'
  version_id: string | null
  draft_revision: number | null
  files: SkillFile[]
}

export type ToolStatus = 'running' | 'success' | 'error' | 'cancelled' | 'interrupted'

export type BackgroundTaskStatus = 'running' | 'completed' | 'failed' | 'cancelled' | 'interrupted'

export interface ToolMeta {
  target_agent_id?: string
  target_agent_name?: string
  context_id?: string
  task_id?: string
  subagent_id?: string
  last_action?: string
  last_action_seq?: number
  [key: string]: unknown
}

export interface BackgroundTask {
  id: string
  session_id: string
  origin_run_id: string
  tool_call_id: string
  tool_name: string
  args: Record<string, unknown>
  meta?: ToolMeta | null
  status: BackgroundTaskStatus
  result: string | null
  error: string | null
  wakeup_run_id: string | null
  notice_delivered: boolean
  created_at: string
  finished_at: string | null
}

export interface TaskResultItem {
  task_id: string
  subagent_id?: string
  tool: string
  tool_call_id: string
  status: BackgroundTaskStatus
  label?: string | null
  result?: string | null
  error?: string | null
  duration_ms?: number | null
}

export type Entry =
  | { kind: 'user'; id: string; content: string }
  | { kind: 'assistant'; id: string; content: string; wakeup?: boolean }
  | {
      kind: 'tool'
      id: string
      name: string
      args: Record<string, unknown>
      result?: string
      status: ToolStatus
      background?: boolean
      taskId?: string
      meta?: ToolMeta | null
    }
  | { kind: 'task_result'; id: string; tasks: TaskResultItem[]; wakeup: boolean }
  | { kind: 'notice'; id: string; tone: 'error' | 'stopped'; content: string }

export type RunStatus = 'running' | 'completed' | 'failed' | 'cancelled' | 'interrupted'
export type RunTrigger = 'user' | 'task_wakeup' | 'a2a'
export type SessionTrigger = 'user' | 'a2a'

/** GET /sessions 的列表摘要;latest_run_status/active_run_id/running_task_count 驱动状态与后台徽标。 */
export interface SessionSummary {
  id: string
  agent_id: string
  title: string
  mode?: SessionMode
  workspace_dir?: string | null
  trigger?: SessionTrigger
  parent_session_id?: string | null
  parent_agent_id?: string | null
  parent_agent_name?: string | null
  parent_session_title?: string | null
  parent_session_exists?: boolean | null
  created_at: string
  updated_at: string
  latest_run_status: RunStatus | null
  active_run_id: string | null
  running_task_count?: number
}

/** run 已落库的原始消息(OpenAI 形态),全部状态都带;前端只读它重建 entries。 */
export interface ChatMessage {
  role: string
  subtype?: string
  content?: string | null
  tool_calls?: {
    id: string
    type: string
    function: { name: string; arguments: string }
  }[]
  tool_call_id?: string
}

export interface RunRecord {
  id: string
  session_id: string
  seq: number
  trigger?: RunTrigger
  prompt: string
  messages: ChatMessage[] | null
  status: RunStatus
  error: string | null
  created_at: string
  finished_at: string | null
}

export interface SessionDetail {
  id: string
  agent_id: string
  title: string
  mode?: SessionMode
  workspace_dir?: string | null
  trigger?: SessionTrigger
  parent_session_id?: string | null
  parent_agent_id?: string | null
  parent_agent_name?: string | null
  parent_session_title?: string | null
  parent_session_exists?: boolean | null
  created_at: string
  updated_at: string
  runs: RunRecord[]
  background_tasks?: BackgroundTask[]
}

export interface CascadeCancelItem {
  id: string
  tool_name: string
  label: string
  status: string
  reason?: string | null
}

export interface CascadeCancelSummary {
  cancelled: CascadeCancelItem[]
  unstopped: CascadeCancelItem[]
  already_terminal: CascadeCancelItem[]
}

export interface RunStatusResult {
  id: string
  session_id: string
  status: RunStatus
  cascade_cancel?: CascadeCancelSummary | null
}

export type SubagentEventItem =
  | { seq: number; type: 'text_delta'; content: string }
  | { seq: number; type: 'tool_start'; id: string; name: string; args: Record<string, unknown> }
  | { seq: number; type: 'tool_end'; id: string; result: string }
  | { type: 'task_terminal'; status: BackgroundTaskStatus | 'deleted'; last_seq: number }
  | { type: 'stream_error'; message: string }

export interface SubagentDetailResponse {
  task: BackgroundTask
  events: Extract<SubagentEventItem, { seq: number }>[]
  next_seq: number
  has_more: boolean
}

/** 本地视图:草稿(isDraft,未落库)与后端 session 共用一形,entries 只服务渲染。 */
export interface Conversation {
  id: string
  agentId: string
  title: string | null
  mode: SessionMode
  workspaceDir: string | null
  trigger?: SessionTrigger
  parentSessionId?: string | null
  parentAgentId?: string | null
  parentAgentName?: string | null
  parentSessionTitle?: string | null
  parentSessionExists?: boolean | null
  createdAt: number
  updatedAt: number
  entries: Entry[]
  phase: 'idle' | 'streaming' | 'interrupted'
  isDraft: boolean
  loaded: boolean // 详情是否已拉取(草稿恒 true)
  runStatus: RunStatus | null // 最新 run 的后端状态,列表 icon 以此为准
  activeRunId: string | null
  lastSeq: number // 已应用的最大 SSE seq,重放去重用
  compacting: boolean // 正在压缩上下文(临时提示,不进 entries/历史)
  backgroundTasks: BackgroundTask[]
  runningTaskCount: number
  streamingWakeup?: boolean
  deleteError?: string
}

export type SessionSseEvent =
  | { type: 'task_started'; task: BackgroundTask }
  | { type: 'task_updated'; task: BackgroundTask }
  | { type: 'task_finished'; task: BackgroundTask }
  | { type: 'task_cancelled'; task: BackgroundTask }
  | { type: 'wakeup_run_started'; session_id: string; run_id: string }

export type SseEvent =
  | { type: 'text_delta'; seq: number; content: string }
  | { type: 'tool_start'; seq: number; id: string; name: string; args: Record<string, unknown> }
  | { type: 'tool_end'; seq: number; id: string; result: string }
  | { type: 'tool_meta'; seq: number; id: string; meta: ToolMeta }
  | { type: 'task_result'; seq: number; tasks: TaskResultItem[]; wakeup: boolean }
  | { type: 'compaction_start'; seq: number }
  | { type: 'compaction_end'; seq: number }
  | { type: 'done'; seq: number; status: 'completed' }
  | { type: 'error'; seq: number; message: string }
  | { type: 'cancelled'; seq: number }
