/*
SubAgent 右侧只读对话悬浮块(对齐 DESIGN.md 极简平铺白底、1px 细线、12px 卡片圆角、胶囊按钮):
覆盖在主对话右侧、不占布局列、不跳转 Session、不提供子输入框。
按 subagent_id 聚合展示多轮委派与追问历史(复用 entriesFromRuns + subscribeRunEvents),支持按 SubAgent 去重切换、
新追问到达自动接流、上翻不抢滚动、Esc 关闭、加载/断线重试与单独终止。
*/

import { useEffect, useMemo, useRef, useState } from 'react'
import {
  Check,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  CloudOff,
  Eye,
  GitFork,
  LoaderCircle,
  Lock,
  MessageCircle,
  OctagonPause,
  Square,
  TriangleAlert,
  WifiOff,
  X,
} from 'lucide-react'

import { MarkdownContent } from '@/components/MarkdownContent'
import { fetchSubagentDetail, subscribeRunEvents } from '@/lib/api'
import {
  applyEvent,
  entriesFromRuns,
  formatDurationMs,
  formatElapsed,
  isCascadeCancelled,
  subagentKey,
} from '@/lib/chat-state'
import type {
  BackgroundTask,
  BackgroundTaskStatus,
  Conversation,
  Entry,
  SseEvent,
  SubagentDetailResponse,
} from '@/lib/types'
import { cn } from '@/lib/utils'
import { ToolCallCard } from './ToolCallCard'

interface SubAgentGroup {
  subagentId: string
  name: string
  latestTask: BackgroundTask
  turnCount: number
}

function groupSubagentTasks(tasks: BackgroundTask[]): SubAgentGroup[] {
  const groups: SubAgentGroup[] = []
  const byKey = new Map<string, SubAgentGroup>()
  for (const t of tasks) {
    const key = subagentKey(t)
    const name =
      (typeof t.args?.name === 'string' && t.args.name.trim()) ||
      (typeof t.meta?.name === 'string' && t.meta.name.trim()) ||
      'SubAgent'
    const existing = byKey.get(key)
    if (existing) {
      const prevTurn = typeof existing.latestTask.meta?.turn === 'number' ? existing.latestTask.meta.turn : 1
      const curTurn = typeof t.meta?.turn === 'number' ? t.meta.turn : 1
      if (curTurn >= prevTurn) existing.latestTask = t
      existing.turnCount += 1
      if (name && name !== 'SubAgent') existing.name = name
    } else {
      const g: SubAgentGroup = { subagentId: key, name, latestTask: t, turnCount: 1 }
      byKey.set(key, g)
      groups.push(g)
    }
  }
  return groups
}

function statusMeta(status: BackgroundTaskStatus) {
  switch (status) {
    case 'running':
      return { label: '运行中', icon: <LoaderCircle className="size-3 animate-spin text-foreground" />, cls: 'text-foreground' }
    case 'completed':
      return { label: '已完成', icon: <Check className="size-3 text-green-600" />, cls: 'text-neutral-600' }
    case 'failed':
      return { label: '失败', icon: <X className="size-3 text-destructive" />, cls: 'text-destructive' }
    case 'cancelled':
      return { label: '已终止', icon: <OctagonPause className="size-3 text-neutral-500" />, cls: 'text-neutral-500' }
    case 'interrupted':
      return { label: '已中断', icon: <TriangleAlert className="size-3 text-neutral-500" />, cls: 'text-neutral-500' }
  }
}

function makePanelState(detail: SubagentDetailResponse): Conversation {
  return {
    id: detail.subagent_id,
    agentId: '',
    title: detail.name,
    mode: 'sandbox',
    workspaceDir: null,
    createdAt: 0,
    updatedAt: 0,
    entries: entriesFromRuns(detail.runs),
    phase: detail.active_run_id ? 'streaming' : 'idle',
    isDraft: false,
    loaded: true,
    runStatus: detail.active_run_id ? 'running' : detail.task.status,
    activeRunId: detail.active_run_id,
    lastSeq: 0,
    compacting: false,
    backgroundTasks: [],
    runningTaskCount: 0,
  }
}

export function SubAgentPanel({
  taskId,
  tasks,
  onSelectTask,
  onClose,
  onCancelTask,
  fetchDetail = fetchSubagentDetail,
  subscribeEvents = subscribeRunEvents,
}: {
  taskId: string
  tasks: BackgroundTask[]
  onSelectTask: (taskId: string) => void
  onClose: () => void
  onCancelTask: (taskId: string) => Promise<void>
  fetchDetail?: (taskId: string, opts?: { signal?: AbortSignal }) => Promise<SubagentDetailResponse>
  subscribeEvents?: (
    runId: string,
    afterSeq: number,
    onEvent: (ev: SseEvent) => void,
    signal?: AbortSignal,
  ) => Promise<void>
}) {
  const [detail, setDetail] = useState<SubagentDetailResponse | null>(null)
  const [panelState, setPanelState] = useState<Conversation | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<{ status?: number; message: string } | null>(null)
  const [disconnected, setDisconnected] = useState(false)
  const [switcherOpen, setSwitcherOpen] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [cancelError, setCancelError] = useState<string | null>(null)
  const [reloadNonce, setReloadNonce] = useState(0)
  const [nowMs, setNowMs] = useState(() => Date.now())

  const scrollRef = useRef<HTMLDivElement | null>(null)
  const stickBottomRef = useRef(true)

  const groups = useMemo(() => groupSubagentTasks(tasks), [tasks])
  const currentGroup = useMemo(() => {
    const matchedTask = tasks.find((t) => t.id === taskId)
    const key = matchedTask ? subagentKey(matchedTask) : taskId
    return groups.find((g) => g.subagentId === key) ?? null
  }, [groups, tasks, taskId])

  // 面板始终追踪同一 SubAgent 的最新一轮任务(新追问到达时自动拉新详情并接流)
  const targetTaskId = currentGroup?.latestTask.id ?? taskId
  const task = currentGroup?.latestTask ?? detail?.task ?? null
  const status: BackgroundTaskStatus =
    task?.status ??
    (panelState?.runStatus === 'running'
      ? 'running'
      : panelState?.runStatus ?? 'running')

  useEffect(() => {
    if (status !== 'running') return
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [status])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  useEffect(() => {
    const ac = new AbortController()
    let active = true

    void (async () => {
      try {
        const res = await fetchDetail(targetTaskId, { signal: ac.signal })
        if (!active) return
        setDetail(res)
        setPanelState(makePanelState(res))
        setLoadError(null)
        setDisconnected(false)
        setLoading(false)

        if (res.active_run_id) {
          try {
            await subscribeEvents(
              res.active_run_id,
              0,
              (ev) => {
                if (!active) return
                setDisconnected(false)
                setPanelState((prev) => (prev ? applyEvent(prev, ev) : prev))
              },
              ac.signal,
            )
          } catch (err) {
            if (!active || ac.signal.aborted) return
            if (err instanceof Error && err.name === 'AbortError') return
            setDisconnected(true)
          }
        }
      } catch (err) {
        if (!active || ac.signal.aborted) return
        if (err instanceof Error && err.name === 'AbortError') return
        const e = err as Error & { status?: number }
        setLoading(false)
        setLoadError({ status: e.status, message: e.message || '未能加载对话，请检查网络后重试。' })
      }
    })()

    return () => {
      active = false
      ac.abort()
    }
  }, [targetTaskId, reloadNonce, fetchDetail, subscribeEvents])

  const entries: Entry[] = panelState?.entries ?? []

  useEffect(() => {
    const el = scrollRef.current
    if (!el || !stickBottomRef.current) return
    el.scrollTop = el.scrollHeight
  }, [entries.length])

  const handleScroll = () => {
    const el = scrollRef.current
    if (!el) return
    stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48
  }

  const handleCancel = async () => {
    const cancelId = task?.id ?? targetTaskId
    if (cancelling || status !== 'running') return
    setCancelling(true)
    setCancelError(null)
    try {
      await onCancelTask(cancelId)
    } catch (err) {
      const msg = err instanceof Error ? err.message : '尚未确认任务已停止，请检查状态后重试。'
      setCancelError(msg)
    } finally {
      setCancelling(false)
    }
  }

  const taskName =
    detail?.name ||
    currentGroup?.name ||
    (typeof task?.args?.name === 'string' && task.args.name.trim()) ||
    'SubAgent'
  const turnCount = detail?.runs.length ?? currentGroup?.turnCount ?? 1
  const st = statusMeta(status)
  const durationText = task
    ? task.status !== 'running' && task.finished_at
      ? formatDurationMs(Math.max(0, Date.parse(task.finished_at) - Date.parse(task.created_at)))
      : formatElapsed(task.created_at, nowMs)
    : '00:00'
  const hasMultiple = groups.length > 1
  const cascadeCancelled = status === 'cancelled' && isCascadeCancelled(task?.error)

  // 计算每条 user 气泡是第几轮(首轮标「委派任务」,后续标「追问 #N」)
  let userTurnIndex = 0
  const lastEntry = entries[entries.length - 1]
  const waitingForReply = status === 'running' && (!lastEntry || lastEntry.kind === 'user')

  return (
    <aside
      aria-label={`SubAgent 对话浮层：${taskName}`}
      data-testid="subagent-panel"
      className="absolute top-[72px] right-4 bottom-4 z-30 flex w-[448px] max-w-[calc(100%-32px)] flex-col overflow-hidden rounded-xl border border-neutral-300 bg-card"
    >
      {/* 顶栏:身份、按 SubAgent 去重的切换下拉、轮次与实时状态耗时、关闭按钮 */}
      <div className="relative flex shrink-0 items-center gap-3 border-b px-5 py-4">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-full bg-neutral-900 text-white">
          <GitFork className="size-4" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-1.5">
            {hasMultiple ? (
              <button
                type="button"
                aria-label="切换子任务"
                aria-expanded={switcherOpen}
                onClick={() => setSwitcherOpen((v) => !v)}
                className="inline-flex min-w-0 items-center gap-1 text-left text-base font-semibold text-foreground hover:opacity-80"
              >
                <span className="truncate">{taskName}</span>
                {switcherOpen ? <ChevronUp className="size-4 shrink-0" /> : <ChevronDown className="size-4 shrink-0" />}
              </button>
            ) : (
              <span className="truncate text-base font-semibold text-foreground">{taskName}</span>
            )}
            <span className="shrink-0 rounded-full border border-border px-2 py-0.5 font-mono text-[11px] font-medium text-neutral-600">
              SubAgent
            </span>
            {turnCount > 1 && (
              <span className="shrink-0 rounded-full border border-border bg-muted px-2 py-0.5 text-[11px] font-medium text-neutral-600">
                {turnCount} 轮
              </span>
            )}
          </div>
          <div className="mt-0.5 flex items-center gap-1.5 text-xs">
            <span className={cn('inline-flex items-center gap-1 font-medium', st.cls)}>
              {st.icon}
              {st.label}
            </span>
            <span className="text-neutral-300">·</span>
            <span className="font-mono text-muted-foreground">{durationText}</span>
          </div>
        </div>
        <button
          type="button"
          aria-label="关闭 SubAgent 浮层"
          onClick={onClose}
          className="flex size-9 shrink-0 items-center justify-center rounded-full bg-muted text-neutral-600 transition-colors hover:text-foreground"
        >
          <X className="size-4" />
        </button>

        {switcherOpen && hasMultiple && (
          <div className="absolute top-full left-5 z-40 mt-1.5 w-[300px] rounded-xl border border-neutral-300 bg-card p-1.5">
            {groups.map((item) => {
              const itemSt = statusMeta(item.latestTask.status)
              const active = item.subagentId === (currentGroup?.subagentId ?? detail?.subagent_id)
              const itemPrompt =
                (typeof item.latestTask.args.task === 'string' && item.latestTask.args.task.trim()) || ''
              return (
                <button
                  key={item.subagentId}
                  type="button"
                  data-testid="subagent-switcher-item"
                  onClick={() => {
                    setSwitcherOpen(false)
                    onSelectTask(item.latestTask.id)
                  }}
                  className={cn(
                    'flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-left transition-colors',
                    active ? 'bg-muted' : 'hover:bg-muted/60',
                  )}
                >
                  <span className="shrink-0">{itemSt.icon}</span>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate text-[13px] font-semibold text-foreground">{item.name}</span>
                      {item.turnCount > 1 && (
                        <span className="shrink-0 rounded-full border border-border bg-card px-1.5 py-0 text-[10px] font-medium text-neutral-600">
                          {item.turnCount} 轮
                        </span>
                      )}
                    </div>
                    <div className="truncate text-xs text-muted-foreground">
                      {itemPrompt ? `${itemPrompt.slice(0, 24)} · ` : ''}
                      {itemSt.label}
                    </div>
                  </div>
                  {active && <Check className="size-3.5 shrink-0 text-foreground" />}
                </button>
              )
            })}
          </div>
        )}
      </div>

      {/* 正文只读多轮时间线 */}
      <div ref={scrollRef} onScroll={handleScroll} className="min-h-0 flex-1 space-y-5 overflow-y-auto px-5 py-5">
        {loading && (
          <div className="space-y-2.5 rounded-xl border bg-muted p-4">
            <div className="flex items-center gap-2 text-[13px] text-muted-foreground">
              <LoaderCircle className="size-4 animate-spin text-foreground" />
              <span>正在加载对话…</span>
            </div>
            <div className="h-2.5 w-3/4 rounded-full bg-border" />
            <div className="h-2.5 w-1/2 rounded-full bg-border" />
          </div>
        )}

        {!loading && loadError && (
          <div role="alert" className="flex items-center gap-2.5 rounded-xl border bg-muted p-4">
            {loadError.status === 404 ? (
              <Lock className="size-4 shrink-0 text-neutral-600" />
            ) : (
              <CloudOff className="size-4 shrink-0 text-destructive" />
            )}
            <p className="min-w-0 flex-1 text-[13px] text-neutral-700">
              {loadError.status === 404 ? '记录已删除或你没有查看权限。' : loadError.message}
            </p>
            {loadError.status === 404 ? (
              <button
                type="button"
                onClick={onClose}
                className="shrink-0 rounded-full border border-neutral-300 bg-card px-3.5 py-1.5 text-xs font-medium text-foreground hover:border-foreground"
              >
                关闭
              </button>
            ) : (
              <button
                type="button"
                onClick={() => setReloadNonce((n) => n + 1)}
                className="shrink-0 rounded-full border border-neutral-300 bg-card px-3.5 py-1.5 text-xs font-medium text-foreground hover:border-foreground"
              >
                重试
              </button>
            )}
          </div>
        )}

        {!loading &&
          !loadError &&
          entries.map((entry, idx) => {
            if (entry.kind === 'user') {
              userTurnIndex += 1
              const label = userTurnIndex === 1 ? '委派任务' : `追问 #${userTurnIndex - 1}`
              return (
                <div key={entry.id} className="flex flex-col items-end gap-1.5">
                  <span className="text-xs text-muted-foreground">{label}</span>
                  <div className="max-w-[88%] rounded-2xl rounded-br-[4px] bg-foreground px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap text-card">
                    {entry.content}
                  </div>
                </div>
              )
            }
            if (entry.kind === 'assistant') {
              if (!entry.content.trim()) return null
              return (
                <div key={entry.id} className="flex items-start gap-2.5">
                  <span className="flex size-6.5 shrink-0 items-center justify-center rounded-full border border-border bg-muted text-foreground">
                    <GitFork className="size-3.5" />
                  </span>
                  <div className="min-w-0 flex-1 space-y-1.5">
                    <div className="text-[13px] font-semibold text-foreground">{taskName}</div>
                    <MarkdownContent
                      content={entry.content}
                      streaming={status === 'running' && idx === entries.length - 1}
                      className="text-neutral-700"
                    />
                  </div>
                </div>
              )
            }
            if (entry.kind === 'tool') {
              return (
                <div key={entry.id} className="pl-9">
                  <ToolCallCard
                    name={entry.name}
                    args={entry.args}
                    result={entry.result}
                    status={entry.status}
                  />
                </div>
              )
            }
            if (entry.kind === 'notice') {
              return (
                <div
                  key={entry.id}
                  className={cn(
                    'flex items-center gap-2 rounded-xl border px-3.5 py-2.5 text-xs',
                    entry.tone === 'error'
                      ? 'border-destructive/30 bg-destructive/5 text-destructive'
                      : 'bg-muted text-neutral-600',
                  )}
                >
                  {entry.tone === 'error' ? (
                    <CircleAlert className="size-3.5 shrink-0" />
                  ) : (
                    <OctagonPause className="size-3.5 shrink-0" />
                  )}
                  <span>{entry.content}</span>
                </div>
              )
            }
            return null
          })}

        {!loading && !loadError && panelState?.compacting && (
          <div className="flex items-center gap-2 rounded-xl border bg-muted px-3.5 py-2.5 text-xs text-muted-foreground">
            <LoaderCircle className="size-3.5 animate-spin text-foreground" />
            <span>正在整理上下文摘要…</span>
          </div>
        )}

        {!loading && !loadError && waitingForReply && (
          <div className="flex items-center gap-2 rounded-xl border bg-muted p-4 text-[13px] text-neutral-600">
            <MessageCircle className="size-4 shrink-0" />
            <span>{turnCount > 1 ? '已发出追问，正在等待回复。' : '已分配任务，正在等待第一条回复。'}</span>
          </div>
        )}

        {status === 'cancelled' && cascadeCancelled && (
          <div className="flex items-center gap-2 rounded-xl border bg-muted px-3.5 py-2.5 text-xs text-neutral-600">
            <OctagonPause className="size-3.5 shrink-0" />
            <span>随主任务停止已级联终止，之前的记录仍可查看。</span>
          </div>
        )}

        {disconnected && status === 'running' && (
          <div role="alert" className="flex items-center gap-2.5 rounded-xl border bg-muted p-3.5">
            <WifiOff className="size-4 shrink-0 text-neutral-600" />
            <span className="min-w-0 flex-1 text-xs text-neutral-700">
              连接已断开，已显示的记录不会丢失。
            </span>
            <button
              type="button"
              onClick={() => setReloadNonce((n) => n + 1)}
              className="shrink-0 rounded-full border border-neutral-300 bg-card px-3 py-1 text-xs font-medium text-foreground hover:border-foreground"
            >
              重新连接
            </button>
          </div>
        )}

        {cancelError && (
          <div role="alert" className="flex items-center gap-2.5 rounded-xl border border-destructive/30 bg-destructive/5 p-3.5">
            <CircleAlert className="size-4 shrink-0 text-destructive" />
            <span className="min-w-0 flex-1 text-xs text-destructive">{cancelError}</span>
            <button
              type="button"
              onClick={() => void handleCancel()}
              className="shrink-0 rounded-full border border-neutral-300 bg-card px-3 py-1 text-xs font-medium text-foreground hover:border-foreground"
            >
              重试终止
            </button>
          </div>
        )}
      </div>

      {/* 底栏:只读提示 + 运行时单独终止按钮(绝无子输入框) */}
      <div className="flex h-16 shrink-0 items-center gap-2 border-t px-5">
        <Eye className="size-4 shrink-0 text-muted-foreground" />
        <span className="text-xs text-muted-foreground">
          {status === 'running' ? '只读 · 关闭不会终止任务' : '只读 · 历史记录'}
        </span>
        <span className="flex-1" />
        {status === 'running' ? (
          <button
            type="button"
            disabled={cancelling}
            onClick={() => void handleCancel()}
            className={cn(
              'inline-flex h-9 shrink-0 items-center gap-1.5 rounded-full border px-4 text-[13px] font-medium transition-colors',
              cancelling
                ? 'cursor-not-allowed border-border bg-muted text-muted-foreground'
                : 'border-neutral-300 bg-card text-foreground hover:border-foreground',
            )}
          >
            {cancelling ? (
              <>
                <LoaderCircle className="size-3.5 animate-spin" />
                终止中…
              </>
            ) : (
              <>
                <Square className="size-3 fill-current text-neutral-600" />
                终止子任务
              </>
            )}
          </button>
        ) : (
          <span className="text-xs text-muted-foreground">{st.label}</span>
        )}
      </div>
    </aside>
  )
}
