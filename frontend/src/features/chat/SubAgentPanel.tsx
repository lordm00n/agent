/*
SubAgent 右侧只读对话悬浮块(对齐设计组件 ghrpq 与画板 s1hLf / g1ppK):
覆盖在主对话右侧、不占布局列、不跳转 Session、不提供子输入框。
支持同会话多子任务切换、实时增量订阅与历史回放、上翻不抢滚动、Esc 关闭、加载/断线重试与单独终止。
*/

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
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
import { fetchSubagentDetail, subscribeSubagentEvents } from '@/lib/api'
import { formatDurationMs, formatElapsed, isCascadeCancelled } from '@/lib/chat-state'
import type {
  BackgroundTask,
  BackgroundTaskStatus,
  SubagentDetailResponse,
  SubagentEventItem,
  ToolStatus,
} from '@/lib/types'
import { cn } from '@/lib/utils'
import { ToolCallCard } from './ToolCallCard'

type TimelineItem =
  | { kind: 'text'; key: string; content: string }
  | { kind: 'tool'; key: string; id: string; name: string; args: Record<string, unknown>; result?: string; status: ToolStatus }

function buildTimeline(
  events: Extract<SubagentEventItem, { seq: number }>[],
  terminalStatus: BackgroundTaskStatus | 'deleted' | null,
): TimelineItem[] {
  const items: TimelineItem[] = []
  const toolIndex = new Map<string, number>()

  for (const ev of events) {
    if (ev.type === 'text_delta') {
      const last = items[items.length - 1]
      if (last && last.kind === 'text') {
        last.content += ev.content
      } else {
        items.push({ kind: 'text', key: `t-${ev.seq}`, content: ev.content })
      }
    } else if (ev.type === 'tool_start') {
      toolIndex.set(ev.id, items.length)
      items.push({
        kind: 'tool',
        key: `tool-${ev.seq}-${ev.id}`,
        id: ev.id,
        name: ev.name,
        args: ev.args,
        status: 'running',
      })
    } else if (ev.type === 'tool_end') {
      const idx = toolIndex.get(ev.id)
      if (idx !== undefined) {
        const cur = items[idx]
        if (cur.kind === 'tool') {
          let st: ToolStatus = 'success'
          try {
            const p = JSON.parse(ev.result)
            if (p && typeof p === 'object' && typeof p.error === 'string') st = 'error'
          } catch {
            // 忽略非 JSON
          }
          items[idx] = { ...cur, result: ev.result, status: st }
        }
      }
    }
  }

  // 任务已终局但仍有未闭合工具时,标为未完成(不永远转圈)
  if (terminalStatus && terminalStatus !== 'running') {
    const settled: ToolStatus = terminalStatus === 'cancelled' ? 'cancelled' : 'interrupted'
    for (let i = 0; i < items.length; i++) {
      const it = items[i]
      if (it.kind === 'tool' && it.status === 'running') {
        items[i] = { ...it, status: settled }
      }
    }
  }
  return items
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

export function SubAgentPanel({
  taskId,
  tasks,
  onSelectTask,
  onClose,
  onCancelTask,
  fetchDetail = fetchSubagentDetail,
  subscribeEvents = subscribeSubagentEvents,
}: {
  taskId: string
  tasks: BackgroundTask[]
  onSelectTask: (taskId: string) => void
  onClose: () => void
  onCancelTask: (taskId: string) => Promise<void>
  fetchDetail?: (taskId: string, opts?: { afterSeq?: number; limit?: number; signal?: AbortSignal }) => Promise<SubagentDetailResponse>
  subscribeEvents?: (taskId: string, afterSeq: number, onEvent: (ev: SubagentEventItem) => void, signal?: AbortSignal) => Promise<void>
}) {
  const [loadedTask, setLoadedTask] = useState<BackgroundTask | null>(null)
  const [events, setEvents] = useState<Extract<SubagentEventItem, { seq: number }>[]>([])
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
  const lastSeqRef = useRef(0)

  const liveFromList = useMemo(() => tasks.find((t) => t.id === taskId) ?? null, [tasks, taskId])
  const task = liveFromList ?? loadedTask
  const status: BackgroundTaskStatus = task?.status ?? 'running'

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

  const appendEvents = useCallback((incoming: Extract<SubagentEventItem, { seq: number }>[]) => {
    if (incoming.length === 0) return
    setEvents((prev) => {
      const seen = new Set(prev.map((e) => e.seq))
      const fresh = incoming.filter((e) => !seen.has(e.seq))
      if (fresh.length === 0) return prev
      const merged = [...prev, ...fresh].sort((a, b) => a.seq - b.seq)
      lastSeqRef.current = merged[merged.length - 1]?.seq ?? lastSeqRef.current
      return merged
    })
  }, [])

  useEffect(() => {
    const ac = new AbortController()
    let active = true
    lastSeqRef.current = 0

    void (async () => {
      try {
        let cursor = 0
        let latestTask: BackgroundTask | null = null
        const collected: Extract<SubagentEventItem, { seq: number }>[] = []
        for (;;) {
          const page = await fetchDetail(taskId, { afterSeq: cursor, limit: 200, signal: ac.signal })
          if (!active) return
          latestTask = page.task
          collected.push(...page.events)
          cursor = page.next_seq
          lastSeqRef.current = cursor
          if (!page.has_more) break
        }
        if (!active) return
        setLoadedTask(latestTask)
        setEvents(collected)
        setLoadError(null)
        setDisconnected(false)
        setLoading(false)

        if (latestTask && latestTask.status === 'running') {
          try {
            await subscribeEvents(
              taskId,
              lastSeqRef.current,
              (ev) => {
                if (!active) return
                if (ev.type === 'task_terminal') {
                  if (ev.status !== 'deleted') {
                    setLoadedTask((prev) => (prev ? { ...prev, status: ev.status as BackgroundTaskStatus } : prev))
                  }
                  return
                }
                if (ev.type === 'stream_error') {
                  setDisconnected(true)
                  return
                }
                setDisconnected(false)
                appendEvents([ev])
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
  }, [taskId, reloadNonce, fetchDetail, subscribeEvents, appendEvents])

  const timeline = useMemo(() => buildTimeline(events, status), [events, status])

  useEffect(() => {
    const el = scrollRef.current
    if (!el || !stickBottomRef.current) return
    el.scrollTop = el.scrollHeight
  }, [timeline.length])

  const handleScroll = () => {
    const el = scrollRef.current
    if (!el) return
    stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48
  }

  const handleCancel = async () => {
    if (cancelling || status !== 'running') return
    setCancelling(true)
    setCancelError(null)
    try {
      await onCancelTask(taskId)
    } catch (err) {
      const msg = err instanceof Error ? err.message : '尚未确认任务已停止，请检查状态后重试。'
      setCancelError(msg)
    } finally {
      setCancelling(false)
    }
  }

  const taskName = (typeof task?.args?.name === 'string' && task.args.name.trim()) || 'SubAgent'
  const taskPrompt = (typeof task?.args?.task === 'string' && task.args.task.trim()) || ''
  const st = statusMeta(status)
  const durationText = task
    ? task.status !== 'running' && task.finished_at
      ? formatDurationMs(Math.max(0, Date.parse(task.finished_at) - Date.parse(task.created_at)))
      : formatElapsed(task.created_at, nowMs)
    : '00:00'
  const hasMultiple = tasks.length > 1
  const cascadeCancelled = status === 'cancelled' && isCascadeCancelled(task?.error)

  return (
    <aside
      aria-label={`SubAgent 对话浮层：${taskName}`}
      data-testid="subagent-panel"
      className="absolute top-[72px] right-4 bottom-4 z-30 flex w-[448px] max-w-[calc(100%-32px)] flex-col overflow-hidden rounded-xl border border-neutral-300 bg-card"
    >
      {/* 顶栏:身份、任务切换下拉、实时状态耗时与关闭按钮 */}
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
            {tasks.map((item) => {
              const itemName = (typeof item.args.name === 'string' && item.args.name.trim()) || 'SubAgent'
              const itemPrompt = (typeof item.args.task === 'string' && item.args.task.trim()) || ''
              const itemSt = statusMeta(item.status)
              const active = item.id === taskId
              return (
                <button
                  key={item.id}
                  type="button"
                  onClick={() => {
                    setSwitcherOpen(false)
                    onSelectTask(item.id)
                  }}
                  className={cn(
                    'flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-left transition-colors',
                    active ? 'bg-muted' : 'hover:bg-muted/60',
                  )}
                >
                  <span className="shrink-0">{itemSt.icon}</span>
                  <div className="min-w-0 flex-1">
                    <div className="truncate text-[13px] font-semibold text-foreground">{itemName}</div>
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

      {/* 正文只读时间线 */}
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

        {!loading && !loadError && taskPrompt && (
          <div className="flex flex-col items-end gap-1.5">
            <span className="text-xs text-muted-foreground">委派任务</span>
            <div className="max-w-[88%] rounded-2xl rounded-br-[4px] bg-foreground px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap text-card">
              {taskPrompt}
            </div>
          </div>
        )}

        {!loading && !loadError && timeline.length === 0 && status === 'running' && (
          <div className="flex items-center gap-2 rounded-xl border bg-muted p-4 text-[13px] text-neutral-600">
            <MessageCircle className="size-4 shrink-0" />
            <span>已分配任务，正在等待第一条回复。</span>
          </div>
        )}

        {!loading && !loadError && timeline.length > 0 && (
          <div className="flex items-start gap-2.5">
            <span className="flex size-6.5 shrink-0 items-center justify-center rounded-full border border-border bg-muted text-foreground">
              <GitFork className="size-3.5" />
            </span>
            <div className="min-w-0 flex-1 space-y-3">
              <div className="text-[13px] font-semibold text-foreground">{taskName}</div>
              {timeline.map((item, idx) =>
                item.kind === 'text' ? (
                  <MarkdownContent
                    key={item.key}
                    content={item.content}
                    streaming={status === 'running' && idx === timeline.length - 1}
                    className="text-neutral-700"
                  />
                ) : (
                  <ToolCallCard
                    key={item.key}
                    name={item.name}
                    args={item.args}
                    result={item.result}
                    status={item.status}
                  />
                ),
              )}
            </div>
          </div>
        )}

        {status === 'cancelled' && (
          <div className="flex items-center gap-2 rounded-xl border bg-muted px-3.5 py-2.5 text-xs text-neutral-600">
            <OctagonPause className="size-3.5 shrink-0" />
            <span>
              {cascadeCancelled
                ? '随主任务停止已级联终止，之前的记录仍可查看。'
                : `${taskName}已终止，之前的记录仍可查看。`}
            </span>
          </div>
        )}

        {status === 'failed' && task?.error && (
          <div role="alert" className="flex items-center gap-2 rounded-xl border border-destructive/30 bg-destructive/5 px-3.5 py-2.5 text-xs text-destructive">
            <CircleAlert className="size-3.5 shrink-0" />
            <span>{task.error}</span>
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
