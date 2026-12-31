/*
SessionManager(session-persistence spec §8):对话页唯一状态入口,ChatPage 只拼布局。
管四件事:后端 session 列表(状态 icon 以后端 run 状态为准)、未落库的本地草稿
(首发时从响应头 X-Session-Id/X-Run-Id 原地绑定为真实 session)、session 详情缓存
(打开时拉详情并按 run 历史重建 entries)、运行中 run 的订阅表(按 run_id 存
AbortController,只断本地订阅不代表取消;停止走 cancel 接口)。
*/

import { useCallback, useEffect, useRef, useState } from 'react'

import {
  cancelBackgroundTask,
  cancelRun,
  deleteSession,
  fetchAgents,
  fetchModels,
  fetchSessionDetail,
  fetchSessions,
  startRun,
  subscribeRunEvents,
  subscribeSessionEvents,
} from '@/lib/api'
import {
  applyEvent,
  applySessionEvent,
  canSendInConversation,
  createConversation,
  deriveTitle,
  entriesForDetail,
  formatCascadeCancelNotice,
  resolveAgentForNew,
} from '@/lib/chat-state'
import { CHAT_PATH, chatSessionPath, type NavigateFn } from '@/lib/routes'
import type {
  Agent,
  Conversation,
  ImageAttachment,
  ModelOption,
  RunRecord,
  SessionMode,
  SessionSummary,
  SseEvent,
} from '@/lib/types'

const TERMINAL = new Set(['done', 'error', 'cancelled'])
const isTerminal = (e: SseEvent) => TERMINAL.has(e.type)
const RUN_SUBSCRIPTION_DELAYS = [0, 250, 750, 1500]

export function useSessionManager(
  tabActive: boolean,
  opts?: {
    sessionId?: string
    onNavigate?: NavigateFn
  },
) {
  const routeSessionId = opts?.sessionId
  const onNavigate = opts?.onNavigate
  const [agents, setAgents] = useState<Agent[] | null>(null)
  const [models, setModels] = useState<ModelOption[] | null>(null)
  const [defaultModel, setDefaultModel] = useState<string | null>(null)
  const [visionModel, setVisionModel] = useState<string | null>(null)
  const [modelsError, setModelsError] = useState<string | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [conversations, setConversations] = useState<Conversation[]>([])
  const [activeId, setActiveId] = useState<string | null>(null)
  const [agentFilter, setAgentFilter] = useState('all')
  const [stoppingIds, setStoppingIds] = useState<Record<string, boolean>>({})
  const [navigationError, setNavigationError] = useState<string | null>(null)
  // 订阅表与 run 登记不进渲染状态:runId → 本地订阅 controller;sessionId → 当前 runId;
  // startControllers 仅存尚未拿到 X-Run-Id 的发起中请求,支持准备阶段点停止立即中止
  const subs = useRef(new Map<string, AbortController>())
  const runBySession = useRef(new Map<string, string>())
  const startControllers = useRef(new Map<string, AbortController>())
  const inFlightDetail = useRef(new Map<string, Promise<RunRecord | null | undefined>>())
  const activeIdRef = useRef<string | null>(null)
  const activeSessionIdRef = useRef<string | null>(null)
  const conversationsRef = useRef<Conversation[]>(conversations)
  const tabActiveRef = useRef(tabActive)
  const routeSessionIdRef = useRef(routeSessionId)
  const onNavigateRef = useRef(onNavigate)
  const navTokenRef = useRef(0)
  const prevRouteSessionIdRef = useRef<string | undefined>(routeSessionId)
  const wasTabActiveRef = useRef(tabActive)
  const booted = useRef(false)

  const active = conversations.find((c) => c.id === activeId) ?? null
  const activeSessionId = active && !active.isDraft ? active.id : null

  useEffect(() => {
    const streams = subs.current
    const runs = runBySession.current
    const details = inFlightDetail.current
    return () => {
      for (const controller of streams.values()) controller.abort()
      streams.clear()
      runs.clear()
      details.clear()
    }
  }, [])

  useEffect(() => {
    conversationsRef.current = conversations
    activeIdRef.current = activeId
    activeSessionIdRef.current = activeSessionId
    tabActiveRef.current = tabActive
    routeSessionIdRef.current = routeSessionId
    onNavigateRef.current = onNavigate
  }, [conversations, activeId, activeSessionId, tabActive, routeSessionId, onNavigate])

  const loadModels = useCallback(async () => {
    try {
      const res = await fetchModels()
      setModels(res.models)
      setDefaultModel(res.default_model)
      setVisionModel(res.vision_model ?? null)
      setModelsError(null)
    } catch (err) {
      setModelsError(err instanceof Error ? err.message : '无法加载可用模型列表')
    }
  }, [])

  const syncUrl = useCallback((path: string, replace = false) => {
    if (!tabActiveRef.current) return
    onNavigateRef.current?.(path, replace ? { replace: true } : undefined)
  }, [])

  const update = useCallback((id: string, fn: (c: Conversation) => Conversation) => {
    setConversations((prev) => prev.map((c) => (c.id === id ? fn(c) : c)))
  }, [])

  /** 拉后端列表并合并:草稿不动,已有 session 保留 entries/phase,只更新摘要字段。 */
  const refreshList = useCallback(async (): Promise<SessionSummary[]> => {
    const summaries = await fetchSessions()
    setConversations((prev) => {
      const drafts = prev.filter((c) => c.isDraft)
      const byId = new Map(prev.filter((c) => !c.isDraft).map((c) => [c.id, c]))
      const merged = summaries.map((s) => {
        const old = byId.get(s.id)
        // 上轮终局触发的列表请求可能在唤醒后才返回,不能把正在接收的下一轮重置为空闲。
        if (old?.activeRunId && old.activeRunId !== s.active_run_id && subs.current.has(old.activeRunId)) {
          return old
        }
        if (!old) {
          return {
            id: s.id,
            agentId: s.agent_id,
            title: s.title,
            mode: s.mode ?? 'sandbox',
            workspaceDir: s.workspace_dir ?? null,
            model: s.model ?? null,
            trigger: s.trigger ?? 'user',
            parentSessionId: s.parent_session_id ?? null,
            parentAgentId: s.parent_agent_id ?? null,
            parentAgentName: s.parent_agent_name ?? null,
            parentSessionTitle: s.parent_session_title ?? null,
            parentSessionExists: s.parent_session_exists ?? null,
            createdAt: Date.parse(s.created_at),
            updatedAt: Date.parse(s.updated_at),
            entries: [],
            phase: s.latest_run_status === 'running' ? ('streaming' as const) : ('idle' as const),
            isDraft: false,
            loaded: false,
            runStatus: s.latest_run_status,
            activeRunId: s.active_run_id,
            lastSeq: 0,
            compacting: false,
            backgroundTasks: [],
            runningTaskCount: s.running_task_count ?? 0,
            streamingWakeup: false,
          }
        }
        return {
          ...old,
          agentId: s.agent_id,
          title: s.title,
          mode: s.mode ?? old.mode,
          workspaceDir: s.workspace_dir !== undefined ? s.workspace_dir : old.workspaceDir,
          model: old.model ?? s.model ?? null,
          trigger: s.trigger ?? old.trigger,
          parentSessionId: s.parent_session_id !== undefined ? s.parent_session_id : old.parentSessionId,
          parentAgentId: s.parent_agent_id !== undefined ? s.parent_agent_id : old.parentAgentId,
          parentAgentName: s.parent_agent_name !== undefined ? s.parent_agent_name : old.parentAgentName,
          parentSessionTitle: s.parent_session_title !== undefined ? s.parent_session_title : old.parentSessionTitle,
          parentSessionExists: s.parent_session_exists !== undefined ? s.parent_session_exists : old.parentSessionExists,
          updatedAt: Date.parse(s.updated_at),
          runStatus: s.latest_run_status,
          activeRunId: s.active_run_id,
          runningTaskCount: s.running_task_count ?? old.runningTaskCount,
          // 本地还在流式但后端已终局(终局事件没赶上):按后端状态收尾
          phase:
            old.phase === 'streaming' && s.latest_run_status !== 'running'
              ? s.latest_run_status === 'completed'
                ? ('idle' as const)
                : ('interrupted' as const)
              : old.phase,
        }
      })
      return [...drafts, ...merged]
    })
    return summaries
  }, [])

  /** 拉详情并按 run 历史重建 entries;同会话并发请求去重,本地正流式订阅同一 run 时保留实时 entries 不被清空。 */
  const loadDetail = useCallback(
    async (sessionId: string, fresh = false): Promise<RunRecord | null | undefined> => {
      const existing = inFlightDetail.current.get(sessionId)
      if (existing && !fresh) return existing
      const signal = fresh ? AbortSignal.timeout(10_000) : undefined
      const req: Promise<RunRecord | null | undefined> = fetchSessionDetail(sessionId, signal).then((detail) => {
        if (inFlightDetail.current.get(sessionId) !== req) return null
        const latest = detail.runs[detail.runs.length - 1]
        const running = latest?.status === 'running'
        const bgTasks = detail.background_tasks ?? []
        const streamingSameRun = Boolean(
          running && (subs.current.has(latest.id) || startControllers.current.has(sessionId)),
        )
        update(sessionId, (c) => ({
          ...c,
          agentId: detail.agent_id,
          title: detail.title,
          mode: detail.mode ?? c.mode,
          workspaceDir: detail.workspace_dir !== undefined ? detail.workspace_dir : c.workspaceDir,
          model: c.model ?? detail.model ?? null,
          trigger: detail.trigger ?? c.trigger,
          parentSessionId: detail.parent_session_id !== undefined ? detail.parent_session_id : c.parentSessionId,
          parentAgentId: detail.parent_agent_id !== undefined ? detail.parent_agent_id : c.parentAgentId,
          parentAgentName: detail.parent_agent_name !== undefined ? detail.parent_agent_name : c.parentAgentName,
          parentSessionTitle: detail.parent_session_title !== undefined ? detail.parent_session_title : c.parentSessionTitle,
          parentSessionExists: detail.parent_session_exists !== undefined ? detail.parent_session_exists : c.parentSessionExists,
          entries: entriesForDetail(detail.runs, bgTasks, streamingSameRun ? c : undefined),
          wakeupEntryStart: undefined,
          backgroundTasks: bgTasks,
          runningTaskCount: bgTasks.filter((t) => t.status === 'running').length,
          loaded: true,
          runStatus: latest?.status ?? null,
          activeRunId: running ? latest.id : null,
          streamingWakeup: running && latest?.trigger === 'task_wakeup',
          // 重建新 running run 时 seq 从头计;复用已有本地流订阅时保留当前游标
          lastSeq: running && !streamingSameRun ? 0 : c.lastSeq,
          phase: running
            ? 'streaming'
            : latest?.status === 'completed' || !latest
              ? 'idle'
              : 'interrupted',
        }))
        return latest ?? null
      }, () => inFlightDetail.current.get(sessionId) === req ? undefined : null).finally(() => {
        if (inFlightDetail.current.get(sessionId) === req) inFlightDetail.current.delete(sessionId)
      })
      inFlightDetail.current.set(sessionId, req)
      return req
    },
    [update],
  )

  const onRunEvent = useCallback((sessionId: string, runId: string, event: SseEvent) => {
    if (runBySession.current.get(sessionId) !== runId) return
    update(sessionId, (c) => c.activeRunId === runId ? applyEvent(c, event) : c)
    if (event.type === 'tool_meta') void refreshList()
    if (isTerminal(event)) {
      runBySession.current.delete(sessionId)
      void refreshList()
      void loadDetail(sessionId, true)
    }
  }, [loadDetail, refreshList, update])

  /** 只重订 GET,不重发 POST。断流后保留订阅登记直到查库完成,避免 running 快照覆盖已显示的增量。 */
  const subscribe = useCallback(
    function follow(sessionId: string, runId: string, afterSeq = 0) {
      if (subs.current.has(runId)) return
      const controller = new AbortController()
      subs.current.set(runId, controller)
      runBySession.current.set(sessionId, runId)
      const current = () => !controller.signal.aborted && runBySession.current.get(sessionId) === runId
      void (async () => {
        try {
          for (const delay of RUN_SUBSCRIPTION_DELAYS) {
            if (delay) await new Promise((resolve) => setTimeout(resolve, delay))
            if (!current()) return
            try {
              await subscribeRunEvents(runId, afterSeq, (event) => {
                if (!current() || event.seq <= afterSeq) return
                afterSeq = event.seq
                onRunEvent(sessionId, runId, event)
              }, controller.signal)
            } catch (err) {
              if (err instanceof Error && err.name === 'AbortError') return
              // 网络异常与无终局 EOF 共用恢复路径;传输错误不占用 seq。
            }
            if (!current()) return
            const latest = await loadDetail(sessionId, true)
            if (!current()) return
            if (latest === undefined) continue
            if (latest?.status !== 'running') return
            if (latest.id !== runId) {
              follow(sessionId, latest.id)
              return
            }
          }
          update(sessionId, (c) => c.activeRunId !== runId ? c : {
            ...c, phase: 'interrupted', runStatus: null, compacting: false,
            entries: [...c.entries, {
              kind: 'notice', id: crypto.randomUUID(), tone: 'error',
              content: '生成进度连接已断开，任务可能仍在运行。请检查网络，重新打开会话恢复进度。',
            }],
          })
        } finally {
          if (subs.current.get(runId) === controller) subs.current.delete(runId)
          if (runBySession.current.get(sessionId) === runId) runBySession.current.delete(sessionId)
        }
      })()
    },
    [loadDetail, onRunEvent, update],
  )

  /** 打开 session:先按 DB 重建 entries,最新 run 在跑则挂重放订阅续看;返回 latest(undefined 表示加载失败/已删)。 */
  const openSession = useCallback(
    async (sessionId: string) => {
      const latest = await loadDetail(sessionId)
      if (latest?.status === 'running') subscribe(sessionId, latest.id)
      return latest
    },
    [loadDetail, subscribe],
  )

  const loadInitial = useCallback(async () => {
    const token = ++navTokenRef.current
    void loadModels()
    try {
      const list = await fetchAgents()
      setAgents(list)
      setLoadError(null)
      const summaries = await refreshList()
      if (navTokenRef.current !== token) return
      const desiredId = routeSessionIdRef.current

      // 初始落点只定一次;后续切回 Chat Tab 时按当前 URL 会话(或已选非草稿会话)回 DB 同步最新状态
      if (booted.current) {
        const targetId = desiredId ?? activeSessionIdRef.current
        if (!targetId) return
        const found = summaries.find((s) => s.id === targetId)
        if (found) {
          setAgentFilter((cur) => (cur !== 'all' && found.agent_id !== cur ? 'all' : cur))
          if (activeIdRef.current !== targetId) {
            activeIdRef.current = targetId
            setActiveId(targetId)
          }
          if (!desiredId) syncUrl(chatSessionPath(targetId), true)
          void openSession(targetId)
          return
        }
        setNavigationError('目标会话不存在或已被删除。')
        if (summaries.length > 0) {
          activeIdRef.current = summaries[0].id
          setActiveId(summaries[0].id)
          syncUrl(chatSessionPath(summaries[0].id), true)
          void openSession(summaries[0].id)
        } else {
          const def = list.find((a) => a.is_default) ?? list[0]
          if (def) {
            const draft = createConversation(def.id)
            setConversations((prev) => [draft, ...prev])
            activeIdRef.current = draft.id
            setActiveId(draft.id)
          } else {
            activeIdRef.current = null
            setActiveId(null)
          }
          syncUrl(CHAT_PATH, true)
        }
        return
      }

      booted.current = true
      if (desiredId) {
        const found = summaries.find((s) => s.id === desiredId)
        if (found) {
          activeIdRef.current = desiredId
          setActiveId(desiredId)
          const res = await openSession(desiredId)
          if (navTokenRef.current !== token) return
          if (res === undefined) {
            setNavigationError('目标会话不存在或已被删除。')
            void refreshList()
          }
          return
        }
        setNavigationError('目标会话不存在或已被删除。')
      }

      if (summaries.length > 0) {
        activeIdRef.current = summaries[0].id
        setActiveId(summaries[0].id)
        syncUrl(chatSessionPath(summaries[0].id), true)
        void openSession(summaries[0].id)
      } else {
        const def = list.find((a) => a.is_default) ?? list[0]
        if (def) {
          const draft = createConversation(def.id)
          setConversations((prev) => [draft, ...prev])
          activeIdRef.current = draft.id
          setActiveId(draft.id)
        }
        if (desiredId) syncUrl(CHAT_PATH, true)
      }
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '加载失败')
    }
  }, [loadModels, openSession, refreshList, syncUrl])

  useEffect(() => {
    if (tabActive) {
      // Tab 激活时拉后端数据,loadInitial 的 setState 均在 await 之后,非同步级联渲染
      // eslint-disable-next-line react/set-state-in-effect
      void loadInitial()
    }
  }, [tabActive, loadInitial])

  const agentName = useCallback(
    (id: string) => agents?.find((a) => a.id === id)?.name ?? '未知 Agent',
    [agents],
  )

  const selectSession = (id: string) => {
    ++navTokenRef.current
    setNavigationError(null)
    activeIdRef.current = id
    setActiveId(id)
    const conv = conversations.find((c) => c.id === id)
    if (conv?.isDraft) {
      syncUrl(CHAT_PATH)
      return
    }
    syncUrl(chatSessionPath(id))
    // 切回已加载过的非草稿会话也必须回 DB 对齐:离开期间其会话级 SSE 已断开,后台任务与唤醒 run 可能已推进
    if (conv && !conv.isDraft) void openSession(id)
  }

  /** 按 sessionId 打开目标会话:本地尚未收录时先刷新列表,若被 Agent 筛选隐藏则切回「全部 Agent」,
   * 目标已删除或不可达时给出明确提示。供 A2A 双向跳转与浏览器前进/后退(popstate)共用。 */
  const openSessionById = useCallback(
    async (
      sessionId: string,
      opts: { pushUrl: boolean; fallbackOnMissing?: boolean },
    ) => {
      const token = ++navTokenRef.current
      setNavigationError(null)

      const fallbackToValid = (summaries?: SessionSummary[]) => {
        if (!opts.fallbackOnMissing) return
        const currentValid =
          activeIdRef.current && activeIdRef.current !== sessionId
            ? conversationsRef.current.find((c) => c.id === activeIdRef.current)
            : null
        if (currentValid) {
          syncUrl(currentValid.isDraft ? CHAT_PATH : chatSessionPath(currentValid.id), true)
          return
        }
        const nextId =
          summaries?.find((s) => s.id !== sessionId)?.id ??
          conversationsRef.current.find((c) => !c.isDraft && c.id !== sessionId)?.id
        if (nextId) {
          activeIdRef.current = nextId
          setActiveId(nextId)
          syncUrl(chatSessionPath(nextId), true)
          void openSession(nextId)
        } else {
          const existingDraft = conversationsRef.current.find((c) => c.isDraft)
          if (existingDraft) {
            activeIdRef.current = existingDraft.id
            setActiveId(existingDraft.id)
          } else {
            activeIdRef.current = null
            setActiveId(null)
          }
          syncUrl(CHAT_PATH, true)
        }
      }

      const target = conversationsRef.current.find((c) => c.id === sessionId)
      if (!target) {
        try {
          const summaries = await refreshList()
          if (navTokenRef.current !== token) return
          const found = summaries.find((s) => s.id === sessionId)
          if (!found) {
            setNavigationError('目标会话不存在或已被删除，无法跳转。')
            fallbackToValid(summaries)
            return
          }
          setAgentFilter((cur) => (cur !== 'all' && found.agent_id !== cur ? 'all' : cur))
          activeIdRef.current = sessionId
          setActiveId(sessionId)
          if (opts.pushUrl) syncUrl(chatSessionPath(sessionId))
          const res = await openSession(sessionId)
          if (navTokenRef.current !== token) return
          if (res === undefined) {
            setNavigationError('目标会话不存在或已被删除，无法跳转。')
            const latestSummaries = await refreshList().catch(() => undefined)
            if (navTokenRef.current !== token) return
            fallbackToValid(latestSummaries)
          }
          return
        } catch {
          if (navTokenRef.current !== token) return
          setNavigationError('加载目标会话失败，请检查网络后重试。')
          return
        }
      }

      setAgentFilter((cur) => (cur !== 'all' && target.agentId !== cur ? 'all' : cur))
      activeIdRef.current = sessionId
      setActiveId(sessionId)
      if (opts.pushUrl) syncUrl(target.isDraft ? CHAT_PATH : chatSessionPath(sessionId))
      if (!target.isDraft) {
        const res = await openSession(sessionId)
        if (navTokenRef.current !== token) return
        if (res === undefined) {
          setNavigationError('目标会话不存在或已被删除，无法跳转。')
          const latestSummaries = await refreshList().catch(() => undefined)
          if (navTokenRef.current !== token) return
          fallbackToValid(latestSummaries)
        }
      }
    },
    [openSession, refreshList, syncUrl],
  )

  /** 双向跳转目标会话(A2A 卡片跳子会话 / 来源标签跳回主会话),同时把目标会话 id 推入 URL。 */
  const openLinkedSession = useCallback(
    (sessionId: string) => openSessionById(sessionId, { pushUrl: true }),
    [openSessionById],
  )

  // 浏览器前进/后退(popstate)或 Chat Tab 内 URL 在 /chat ↔ /chat/:id 间切换时同步选中会话
  useEffect(() => {
    const prevRouteSessionId = prevRouteSessionIdRef.current
    const wasTabActive = wasTabActiveRef.current
    prevRouteSessionIdRef.current = routeSessionId
    wasTabActiveRef.current = tabActive

    // Tab 刚切回时由 loadInitial 统一按最新 routeSessionId 同步,这里不重复拉取
    if (!tabActive || !wasTabActive || !booted.current) return

    if (routeSessionId) {
      if (routeSessionId === activeIdRef.current) return
      void openSessionById(routeSessionId, { pushUrl: false, fallbackOnMissing: true })
      return
    }

    if (prevRouteSessionId === undefined) return
    const curActive = activeIdRef.current
      ? conversationsRef.current.find((c) => c.id === activeIdRef.current)
      : null
    if (curActive?.isDraft) return
    const draft = conversationsRef.current.find((c) => c.isDraft)
    if (draft) {
      ++navTokenRef.current
      setNavigationError(null)
      activeIdRef.current = draft.id
      setActiveId(draft.id)
      return
    }
    const first = conversationsRef.current.find((c) => !c.isDraft)
    if (first) {
      ++navTokenRef.current
      setNavigationError(null)
      activeIdRef.current = first.id
      setActiveId(first.id)
      syncUrl(chatSessionPath(first.id), true)
      void openSession(first.id)
    }
  }, [tabActive, routeSessionId, openSession, openSessionById, syncUrl])

  const newConversation = (opts?: { mode?: SessionMode; workspaceDir?: string | null }) => {
    if (!agents) return
    let agentId = resolveAgentForNew(agentFilter, agents)
    if (agentFilter === 'all' && opts?.mode === 'local' && opts.workspaceDir) {
      const owner = agents.find((a) => (a.local_dirs ?? []).includes(opts.workspaceDir!))
      if (owner) agentId = owner.id
    }
    if (!agentId) return
    ++navTokenRef.current
    setNavigationError(null)
    const draft = createConversation(agentId, opts)
    setConversations((prev) => [draft, ...prev])
    activeIdRef.current = draft.id
    setActiveId(draft.id)
    syncUrl(CHAT_PATH)
  }

  const updateDraftEnvironment = (mode: SessionMode, workspaceDir: string | null) => {
    if (!activeId) return
    update(activeId, (c) => {
      if (!c.isDraft) return c
      return {
        ...c,
        mode,
        workspaceDir: mode === 'local' ? workspaceDir : null,
      }
    })
  }

  const selectModel = (modelId: string) => {
    if (!activeId) return
    update(activeId, (c) => {
      if (c.phase === 'streaming') return c
      return { ...c, model: modelId }
    })
  }

  // 解析当前会话实际生效的模型与「历史模型已下线」轻提示(遵循模型选择交互状态规范)
  const resolveConversationModel = (conv: Conversation | null) => {
    const stored = conv?.model ?? null
    if (models !== null && models.length > 0) {
      const available = new Set(models.map((item) => item.id))
      if (stored && available.has(stored)) {
        return { selectedModel: stored, retiredModelNotice: null as string | null }
      }
      const fallback = defaultModel && available.has(defaultModel) ? defaultModel : models[0].id
      if (stored && !available.has(stored)) {
        return {
          selectedModel: fallback,
          retiredModelNotice: `原模型 ${stored} 已下线，已切换为默认模型`,
        }
      }
      return { selectedModel: fallback, retiredModelNotice: null as string | null }
    }
    return { selectedModel: stored ?? defaultModel, retiredModelNotice: null as string | null }
  }

  const { selectedModel, retiredModelNotice } = resolveConversationModel(active)

  const send = (text: string, attachments?: ImageAttachment[]) => {
    const conv = conversations.find((c) => c.id === activeId)
    if (!conv || conv.phase === 'streaming') return
    if (!canSendInConversation(conv).ok) return
    const hasAttachments = Boolean(attachments && attachments.length > 0)
    if (!text.trim() && !hasAttachments) return
    const resolved = resolveConversationModel(conv).selectedModel
    const localId = conv.id
    let boundId = conv.id // 草稿在 onStart 时换成真实 session id,后续事件按新 id 写回
    let boundRunId: string | undefined
    let lastSeq = 0
    const startController = new AbortController()
    startControllers.current.set(localId, startController)
    update(localId, (c) => ({
      ...c,
      title: c.title ?? deriveTitle(text) ?? (hasAttachments ? '图片消息' : null),
      model: resolved ?? c.model,
      updatedAt: Date.now(),
      phase: 'streaming',
      runStatus: 'running',
      lastSeq: 0, // 新 run 的 seq 从 1 重新计
      entries: [
        ...c.entries,
        {
          kind: 'user',
          id: crypto.randomUUID(),
          content: text,
          ...(hasAttachments ? { attachments } : {}),
        },
      ],
    }))
    void (async () => {
      try {
        await startRun(
          conv.agentId,
          conv.isDraft ? null : conv.id,
          text,
          (event) => {
            if (!boundRunId || event.seq <= lastSeq) return
            lastSeq = event.seq
            onRunEvent(boundId, boundRunId, event)
          },
          {
            mode: conv.isDraft ? conv.mode : undefined,
            workspaceDir: conv.isDraft && conv.mode === 'local' ? conv.workspaceDir : undefined,
            model: resolved ?? undefined,
            attachmentIds: hasAttachments ? attachments!.map((a) => a.id) : undefined,
            signal: startController.signal,
            onStart: (sessionId, runId) => {
              boundId = sessionId
              boundRunId = runId
              startControllers.current.delete(localId)
              inFlightDetail.current.delete(sessionId)
              runBySession.current.set(sessionId, runId)
              subs.current.set(runId, startController)
              setConversations((prev) =>
                prev.map((c) =>
                  c.id === localId
                    ? { ...c, id: sessionId, isDraft: false, loaded: true, activeRunId: runId }
                    : c,
                ),
              )
              if (activeIdRef.current === localId) {
                activeIdRef.current = sessionId
                setActiveId(sessionId)
                // 草稿首发拿到真实 sessionId 后原地写入 URL(replace),刷新/分享可直达且不留空 /chat 历史
                syncUrl(chatSessionPath(sessionId), true)
              } else {
                setActiveId((cur) => (cur === localId ? sessionId : cur))
              }
            },
          },
        )
      } catch (err) {
        if (boundRunId) return // 已建 Run 的传输异常由 finally 从游标恢复
        if (err instanceof Error && err.name === 'AbortError') {
          // 准备阶段(拿到 X-Run-Id 前)用户点击停止
          update(boundId, (c) => ({
            ...c,
            phase: 'interrupted',
            runStatus: c.isDraft ? null : 'cancelled',
            activeRunId: null,
            entries: [
              ...c.entries,
              { kind: 'notice', id: crypto.randomUUID(), tone: 'stopped' as const, content: '已停止生成' },
            ],
          }))
          void refreshList()
          return
        }
        // 流开始前的 HTTP 错误(400 未配置目录 / 404 agent 已删 / 409 并发 / 503 目录缺失):notice 明示,不吞错
        const message = err instanceof Error ? err.message : '请求失败'
        update(boundId, (c) => ({
          ...c,
          phase: 'interrupted',
          runStatus: null,
          entries: [
            ...c.entries,
            { kind: 'notice', id: crypto.randomUUID(), tone: 'error' as const, content: message },
          ],
        }))
        void refreshList()
      } finally {
        if (boundRunId && subs.current.get(boundRunId) === startController) {
          subs.current.delete(boundRunId)
          if (!startController.signal.aborted && runBySession.current.get(boundId) === boundRunId) {
            subscribe(boundId, boundRunId, lastSeq)
          }
        }
        if (startControllers.current.get(localId) === startController) startControllers.current.delete(localId)
      }
    })()
  }

  const stop = () => {
    const conv = conversations.find((c) => c.id === activeId)
    if (!conv || stoppingIds[conv.id]) return
    const runId = conv.activeRunId ?? runBySession.current.get(conv.id)
    if (!runId) {
      // 尚未拿到 X-Run-Id(沙箱/工作区准备中):中止发起中的 POST 请求;无句柄时回 DB 对齐
      const controller = startControllers.current.get(conv.id)
      if (controller) {
        controller.abort()
      } else {
        void refreshList()
        if (!conv.isDraft) void loadDetail(conv.id)
      }
      return
    }
    const targetId = conv.id
    const isDraft = conv.isDraft
    setStoppingIds((prev) => ({ ...prev, [targetId]: true }))
    // 停止走显式 cancel 接口;SSE 若已丢失终局事件则按 cancel 返回与 DB 兜底收敛,并展示级联取消摘要提示
    void cancelRun(runId)
      .then((res) => {
        const cascadeNotice = formatCascadeCancelNotice(res.cascade_cancel)
        const syncDetail = !isDraft ? loadDetail(targetId) : Promise.resolve()
        if (res.status !== 'running' && runBySession.current.get(targetId) === runId) {
          runBySession.current.delete(targetId)
        }
        void refreshList()
        void syncDetail.then(() => {
          if (!cascadeNotice) return
          update(targetId, (c) => {
            const entries = [...c.entries]
            const last = entries[entries.length - 1]
            // 替换尾部的普通停止/取消 notice 为带级联明细的明确提示,否则追加一条
            if (last?.kind === 'notice' && last.tone === 'stopped') {
              entries[entries.length - 1] = { ...last, tone: cascadeNotice.tone, content: cascadeNotice.content }
            } else {
              entries.push({ kind: 'notice', id: crypto.randomUUID(), tone: cascadeNotice.tone, content: cascadeNotice.content })
            }
            return { ...c, entries }
          })
        })
      })
      .catch((err) => {
        const message = err instanceof Error ? err.message : '尚未确认生成已停止，请刷新会话后重试。'
        update(targetId, (c) => ({
          ...c,
          entries: [
            ...c.entries,
            { kind: 'notice', id: crypto.randomUUID(), tone: 'error', content: message },
          ],
        }))
        void refreshList()
        if (!isDraft) void loadDetail(targetId)
      })
      .finally(() => {
        setStoppingIds((prev) => {
          if (!(targetId in prev)) return prev
          const next = { ...prev }
          delete next[targetId]
          return next
        })
      })
  }

  const removeConversation = (id: string) => {
    const target = conversations.find((c) => c.id === id)
    if (!target) return
    startControllers.current.get(id)?.abort()
    startControllers.current.delete(id)
    const runId = target.activeRunId ?? runBySession.current.get(id)
    if (runId) {
      subs.current.get(runId)?.abort() // 只断本地订阅;后端 run 由 DELETE 接口取消
      subs.current.delete(runId)
      runBySession.current.delete(id)
    }
    const idx = conversations.findIndex((c) => c.id === id)
    const rest = conversations.filter((c) => c.id !== id)
    setConversations(rest)
    if (!target.isDraft) {
      void deleteSession(id)
        .catch((err) => {
          // 取消可能只完成了一部分。先恢复列表项,即使仍离线也能看到原因并重试。
          const deleteError =
            err instanceof Error && !(err instanceof TypeError)
              ? `删除失败：${err.message}`
              : '未确认对话已删除，请检查网络后重试'
          setConversations((prev) =>
            prev.some((c) => c.id === id)
              ? prev.map((c) => (c.id === id ? { ...c, deleteError } : c))
              : [...prev, { ...target, loaded: false, deleteError }],
          )
        })
        .then(() => refreshList())
        .catch(() => setLoadError('对话列表刷新失败，请检查网络后重试'))
    }
    if (activeId !== id) return
    ++navTokenRef.current
    if (rest.length > 0) {
      const next = rest[Math.min(idx, rest.length - 1)]
      activeIdRef.current = next.id
      setActiveId(next.id)
      syncUrl(next.isDraft ? CHAT_PATH : chatSessionPath(next.id), true)
      if (!next.isDraft) void openSession(next.id)
    } else {
      const agentId = agents ? resolveAgentForNew(agentFilter, agents) : null
      if (agentId) {
        const draft = createConversation(agentId)
        setConversations([draft])
        activeIdRef.current = draft.id
        setActiveId(draft.id)
      } else {
        activeIdRef.current = null
        setActiveId(null)
      }
      syncUrl(CHAT_PATH, true)
    }
  }

  // 为当前打开的非草稿会话维持轻量会话级 SSE,实时接收后台任务变更与免刷新自动唤醒
  useEffect(() => {
    if (!tabActive || !activeSessionId) return
    const controller = new AbortController()
    let stopped = false
    let reconnected = false

    const connect = async () => {
      while (!stopped && !controller.signal.aborted) {
        try {
          if (reconnected) {
            // SSE 断线重连后立即回 DB 对齐,补齐断连窗口错过的 task_finished / wakeup_run_started
            void openSession(activeSessionId)
          }
          await subscribeSessionEvents(
            activeSessionId,
            (event) => {
              if (stopped) return
              if (event.type === 'wakeup_run_started') {
                const previous = runBySession.current.get(activeSessionId)
                if (previous === event.run_id) return
                if (previous) subs.current.get(previous)?.abort()
                // 不复用旧轮的在途详情。立即从 seq=0 订阅,详情只负责补回执与历史。
                inFlightDetail.current.delete(activeSessionId)
                update(activeSessionId, (c) => applySessionEvent(c, event))
                subscribe(activeSessionId, event.run_id)
                void openSession(activeSessionId).then((latest) => {
                  if (!stopped && latest === undefined) setNavigationError('唤醒详情加载失败，请重新打开会话查看任务回执。')
                })
                return
              }
              const current = conversationsRef.current.find((c) => c.id === activeSessionId)
              const missingToolCard = !current?.entries.some(
                (e) => e.kind === 'tool' && (e.id === event.task.tool_call_id || e.taskId === event.task.id),
              )
              update(activeSessionId, (c) => applySessionEvent(c, event))
              if (missingToolCard) void openSession(activeSessionId)
              // 任务数和卡片已就地更新;只有 A2A 可能在列表中新增可跳转的子会话。
              if (event.task.tool_name === 'a2a_call_agent') void refreshList()
            },
            controller.signal,
          )
          reconnected = true
        } catch (err) {
          if (stopped || controller.signal.aborted || (err instanceof Error && err.name === 'AbortError')) {
            return
          }
          reconnected = true
          // 网络抖动时短暂退避重连
          await new Promise((r) => setTimeout(r, 1500))
        }
      }
    }
    void connect()
    return () => {
      stopped = true
      controller.abort()
    }
  }, [tabActive, activeSessionId, openSession, refreshList, subscribe, update])

  const cancelTask = useCallback(
    async (taskId: string) => {
      const updated = await cancelBackgroundTask(taskId)
      update(updated.session_id, (c) =>
        applySessionEvent(c, { type: 'task_cancelled', task: updated }),
      )
      void refreshList()
    },
    [refreshList, update],
  )

  const visible = conversations
    .filter((c) => agentFilter === 'all' || c.agentId === agentFilter)
    .sort((a, b) => b.updatedAt - a.updatedAt)

  return {
    agents,
    agentsError: loadError,
    onRetry: loadInitial,
    models,
    defaultModel,
    visionModel,
    selectedModel,
    modelsError,
    retiredModelNotice,
    onModelChange: selectModel,
    onRetryModels: loadModels,
    agentFilter,
    onFilterChange: setAgentFilter,
    conversations: visible,
    active,
    activeId,
    agentName,
    onSelect: selectSession,
    onOpenLinkedSession: openLinkedSession,
    navigationError,
    onClearNavigationError: () => setNavigationError(null),
    onNew: newConversation,
    onDraftEnvChange: updateDraftEnvironment,
    onDelete: removeConversation,
    onSend: send,
    onStop: stop,
    stoppingIds,
    onCancelTask: cancelTask,
  }
}
