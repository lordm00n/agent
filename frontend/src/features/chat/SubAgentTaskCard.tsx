/*
SubAgent 独立任务卡片(对齐设计组件 CEZ9L 与状态规范 sHYI4):
独立于普通 ToolCallCard 与 A2ATaskCard;展示临时名称、SubAgent 徽标、委派任务、五态状态、耗时与最近动作。
整卡可点击(含 Enter/Space)打开右侧只读 SubAgentPanel;派发失败无 taskId 时直接展示原因、不渲染无效入口。
*/

import { useEffect, useState } from 'react'
import {
  Check,
  ChevronRight,
  CircleAlert,
  FilePenLine,
  GitFork,
  LoaderCircle,
  MessageSquareText,
  OctagonPause,
  TriangleAlert,
  X,
} from 'lucide-react'

import { formatDurationMs, formatElapsed, isCascadeCancelled } from '@/lib/chat-state'
import type { BackgroundTask, ToolMeta, ToolStatus } from '@/lib/types'
import { cn } from '@/lib/utils'

const SUB_STATUS: Record<ToolStatus, { label: string; textClass: string; icon: React.ReactNode }> = {
  running: {
    label: '运行中',
    textClass: 'text-foreground',
    icon: <LoaderCircle className="size-3.5 animate-spin text-foreground" />,
  },
  success: {
    label: '已完成',
    textClass: 'text-muted-foreground',
    icon: <Check className="size-3.5 text-green-600" />,
  },
  cancelled: {
    label: '已终止',
    textClass: 'text-neutral-500',
    icon: <OctagonPause className="size-3.5 text-neutral-500" />,
  },
  error: {
    label: '失败',
    textClass: 'text-destructive',
    icon: <X className="size-3.5 text-destructive" />,
  },
  interrupted: {
    label: '已中断',
    textClass: 'text-neutral-500',
    icon: <TriangleAlert className="size-3.5 text-neutral-500" />,
  },
}

function parseSubResult(result: string | undefined): { output?: string; error?: string; taskId?: string; subagentId?: string } {
  if (!result) return {}
  try {
    const parsed = JSON.parse(result)
    if (!parsed || typeof parsed !== 'object') return {}
    if (typeof parsed.error === 'string') return { error: parsed.error }
    const inner = parsed.result && typeof parsed.result === 'object' ? parsed.result : parsed
    return {
      output: typeof inner.output === 'string' ? inner.output : undefined,
      taskId: typeof inner.task_id === 'string' ? inner.task_id : undefined,
      subagentId: typeof inner.subagent_id === 'string' ? inner.subagent_id : undefined,
    }
  } catch {
    return {}
  }
}

export function SubAgentTaskCard({
  args,
  result,
  status,
  taskId,
  meta,
  task,
  selected = false,
  onOpen,
}: {
  args: Record<string, unknown>
  result?: string
  status: ToolStatus
  taskId?: string
  meta?: ToolMeta | null
  task?: BackgroundTask
  selected?: boolean
  onOpen?: (taskId: string) => void
}) {
  const [nowMs, setNowMs] = useState(() => Date.now())
  useEffect(() => {
    if (status !== 'running') return
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [status])

  const parsed = parseSubResult(result)
  const resolvedId =
    task?.id ??
    taskId ??
    (typeof meta?.task_id === 'string' ? meta.task_id : undefined) ??
    parsed.taskId ??
    meta?.subagent_id ??
    parsed.subagentId
  const name =
    (typeof args.name === 'string' && args.name.trim()) ||
    (typeof task?.meta?.name === 'string' && task.meta.name.trim()) ||
    (typeof meta?.name === 'string' && meta.name.trim()) ||
    'SubAgent'
  const turn =
    typeof task?.meta?.turn === 'number'
      ? task.meta.turn
      : typeof meta?.turn === 'number'
        ? meta.turn
        : typeof args.subagent_id === 'string' && args.subagent_id.trim()
          ? 2
          : 1
  const taskText = (typeof args.task === 'string' && args.task.trim()) || ''
  const s = SUB_STATUS[status]

  const durationText = (() => {
    if (!task) return null
    if (task.status !== 'running' && task.finished_at) {
      const start = Date.parse(task.created_at)
      const end = Date.parse(task.finished_at)
      if (!Number.isNaN(start) && !Number.isNaN(end)) return formatDurationMs(Math.max(0, end - start))
    }
    return formatElapsed(task.created_at, nowMs)
  })()

  const cascadeCancelled = status === 'cancelled' && isCascadeCancelled(task?.error ?? parsed.error ?? result)

  const activityLine = (() => {
    if (status === 'running') {
      if (!resolvedId) return '正在派发…'
      return (meta?.last_action ?? task?.meta?.last_action) || '已派发，等待首条回复'
    }
    if (status === 'success') {
      const clean = (parsed.output ?? '').replace(/\s+/g, ' ').trim()
      return clean ? `${clean.slice(0, 96)}${clean.length > 96 ? '…' : ''}` : '已完成，点击查看完整执行过程'
    }
    if (status === 'cancelled') {
      return cascadeCancelled
        ? '随主任务停止已级联终止，之前的对话仍可查看'
        : '你已终止此任务，之前的对话仍可查看'
    }
    if (status === 'error') {
      const err = task?.error ?? parsed.error
      return err ? err : '执行失败，点击查看报错上下文'
    }
    return '服务重启，任务已中断。请先查看已保存的记录'
  })()

  const activityIcon =
    status === 'running' ? (
      <FilePenLine className="size-3.5 shrink-0 text-muted-foreground" />
    ) : status === 'success' ? (
      <MessageSquareText className="size-3.5 shrink-0 text-muted-foreground" />
    ) : status === 'error' ? (
      <CircleAlert className="size-3.5 shrink-0 text-destructive" />
    ) : status === 'cancelled' ? (
      <OctagonPause className="size-3.5 shrink-0 text-neutral-500" />
    ) : (
      <TriangleAlert className="size-3.5 shrink-0 text-neutral-500" />
    )

  const canOpen = Boolean(resolvedId && onOpen)

  const body = (
    <>
      <div className="flex w-full items-center gap-2">
        <span className="flex size-6 shrink-0 items-center justify-center rounded-full border border-border bg-muted text-foreground">
          <GitFork className="size-3.5" />
        </span>
        <span className="truncate text-sm font-semibold text-foreground">{name}</span>
        <span className="shrink-0 rounded-full border border-border bg-muted px-2 py-0.5 font-mono text-[11px] font-medium text-neutral-600">
          SubAgent
        </span>
        {turn > 1 && (
          <span className="shrink-0 rounded-full border border-border bg-card px-2 py-0.5 text-[11px] font-medium text-neutral-600">
            追问 · 第 {turn} 轮
          </span>
        )}
        <span className="flex-1" />
        <span className={cn('inline-flex shrink-0 items-center gap-1 text-xs font-medium', s.textClass)}>
          {s.icon}
          {s.label}
        </span>
        {durationText && (
          <span className="shrink-0 font-mono text-xs text-muted-foreground">{durationText}</span>
        )}
      </div>

      {taskText && (
        <p className="line-clamp-2 w-full text-sm leading-relaxed text-foreground">{taskText}</p>
      )}

      <div className="flex w-full items-center gap-1.5">
        {activityIcon}
        <span
          className={cn(
            'min-w-0 flex-1 truncate text-xs',
            status === 'error' ? 'text-neutral-700' : 'text-muted-foreground',
          )}
        >
          {activityLine}
        </span>
        {canOpen && (
          <span className="inline-flex shrink-0 items-center gap-0.5 text-xs font-medium text-foreground">
            查看对话
            <ChevronRight className="size-3.5 text-neutral-600" />
          </span>
        )}
      </div>
    </>
  )

  const cardClass = cn(
    'flex w-full flex-col gap-2 rounded-xl border bg-card px-4 py-3 text-left transition-colors',
    selected ? 'border-foreground bg-muted/40' : 'border-neutral-300',
    canOpen && 'cursor-pointer hover:border-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
  )

  if (!canOpen) {
    return (
      <div className={cardClass} data-testid="subagent-task-card">
        {body}
      </div>
    )
  }

  return (
    <button
      type="button"
      onClick={() => onOpen!(resolvedId!)}
      aria-label={`查看子任务 ${name} 的对话`}
      aria-pressed={selected}
      data-testid="subagent-task-card"
      className={cardClass}
    >
      {body}
    </button>
  )
}
