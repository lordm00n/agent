/*
运行中后台任务栏(设计组件 D3ZNrv 展开态 + CBCIH 折叠态 + PFSwB 区块 1 交互态):
贴靠在对话输入框正上方、与输入框等宽(768px),仅在存在 running 任务时显示,0 任务自动隐藏。
支持展开/单行折叠切换、实时 MM:SS 计时、单独终止(防连点禁用态「终止中…」)与失败行内报错恢复(无静默失败)。
*/

import { useEffect, useState } from 'react'
import {
  ArrowUpRight,
  Bot,
  Check,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  Code,
  GitFork,
  LoaderCircle,
  PanelRightOpen,
  Square,
  Terminal,
  Wrench,
  X,
} from 'lucide-react'

import { formatDurationMs, formatElapsed } from '@/lib/chat-state'
import type { BackgroundTask } from '@/lib/types'
import { cn } from '@/lib/utils'

function formatTaskDuration(task: BackgroundTask, nowMs: number): string {
  if (task.status !== 'running' && task.finished_at) {
    const start = Date.parse(task.created_at)
    const end = Date.parse(task.finished_at)
    if (!Number.isNaN(start) && !Number.isNaN(end)) {
      return formatDurationMs(Math.max(0, end - start))
    }
  }
  return formatElapsed(task.created_at, nowMs)
}

function summarizeTask(task: BackgroundTask): string {
  if (task.tool_name === 'sub_agent') {
    const prompt = typeof task.args.task === 'string' ? task.args.task.replace(/\s+/g, ' ').trim() : ''
    if (prompt) return prompt
  }
  if (task.tool_name === 'a2a_call_agent') {
    const targetName = task.meta?.target_agent_name
    const prompt = typeof task.args.task === 'string' ? task.args.task.replace(/\s+/g, ' ').trim() : ''
    if (targetName && prompt) return `${targetName} · ${prompt}`
    if (targetName) return targetName
    if (prompt) return prompt
  }
  for (const key of ['command', 'code', 'task', 'path', 'query']) {
    const val = task.args[key]
    if (typeof val === 'string' && val.trim()) return val.replace(/\s+/g, ' ').trim()
  }
  for (const val of Object.values(task.args)) {
    if (typeof val === 'string' && val.trim()) return val.replace(/\s+/g, ' ').trim()
  }
  return JSON.stringify(task.args)
}

function taskDisplayName(task: BackgroundTask): string {
  if (task.tool_name === 'sub_agent') {
    const n = typeof task.args.name === 'string' ? task.args.name.trim() : ''
    if (n) return n
  }
  return task.tool_name
}

function ToolIcon({ name }: { name: string }) {
  if (name === 'sub_agent') return <GitFork className="size-3.5 shrink-0 text-foreground" />
  if (name === 'a2a_call_agent') return <Bot className="size-3.5 shrink-0 text-foreground" />
  if (name === 'bash') return <Terminal className="size-3.5 shrink-0 text-neutral-600" />
  if (name === 'codemode') return <Code className="size-3.5 shrink-0 text-neutral-600" />
  return <Wrench className="size-3.5 shrink-0 text-neutral-600" />
}

export function BackgroundTasksBar({
  tasks,
  parentStreaming = false,
  onCancelTask,
  onOpenSession,
  onOpenSubagent,
}: {
  tasks: BackgroundTask[]
  parentStreaming?: boolean
  onCancelTask: (taskId: string) => Promise<void>
  onOpenSession?: (sessionId: string) => void
  onOpenSubagent?: (taskId: string) => void
}) {
  const [collapsed, setCollapsed] = useState(false)
  const [nowMs, setNowMs] = useState(() => Date.now())
  const [cancellingIds, setCancellingIds] = useState<Record<string, boolean>>({})
  const [errors, setErrors] = useState<Record<string, string>>({})

  const runningCount = tasks.filter((t) => t.status === 'running').length
  const pendingCount = tasks.length - runningCount

  useEffect(() => {
    if (runningCount === 0) return
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [runningCount])

  if (tasks.length === 0) return null

  const headerTitle =
    runningCount > 0 && pendingCount > 0
      ? `后台运行中 · ${runningCount} 个任务（${pendingCount} 个待唤醒）`
      : runningCount > 0
        ? `后台运行中 · ${runningCount} 个任务`
        : `等待唤醒 Agent · ${pendingCount} 个任务已结束`

  const handleCancel = async (taskId: string) => {
    if (cancellingIds[taskId]) return
    setCancellingIds((prev) => ({ ...prev, [taskId]: true }))
    setErrors((prev) => {
      if (!(taskId in prev)) return prev
      const next = { ...prev }
      delete next[taskId]
      return next
    })
    try {
      await onCancelTask(taskId)
    } catch (err) {
      const msg = err instanceof Error ? err.message : '请求失败'
      setErrors((prev) => ({
        ...prev,
        [taskId]: `终止失败：${msg}，按钮已恢复可重试`,
      }))
    } finally {
      setCancellingIds((prev) => {
        const next = { ...prev }
        delete next[taskId]
        return next
      })
    }
  }

  // 折叠态(CBCIH):单行紧凑摘要,点击整行或「展开」向上展开任务列表
  if (collapsed) {
    const first = tasks[0]
    const firstSummary = `${first.tool_name} · ${summarizeTask(first)}${tasks.length > 1 ? ' 等' : ''}`
    return (
      <button
        type="button"
        onClick={() => setCollapsed(false)}
        aria-expanded={false}
        className="flex w-full items-center justify-between gap-2.5 rounded-[10px] border bg-muted px-3 py-2 text-left transition-colors hover:bg-muted/80"
      >
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <LoaderCircle className="size-3.5 shrink-0 animate-spin text-foreground" />
          <span className="shrink-0 text-xs font-semibold text-foreground">
            {headerTitle}
          </span>
          <span className="shrink-0 text-xs text-neutral-300">|</span>
          <span className="min-w-0 flex-1 truncate font-mono text-xs text-muted-foreground">
            {firstSummary}
          </span>
          <span className="shrink-0 font-mono text-xs text-neutral-400">
            {formatTaskDuration(first, nowMs)}
          </span>
        </div>
        <span className="inline-flex shrink-0 items-center gap-0.5 text-[11px] font-medium text-neutral-600">
          展开
          <ChevronUp className="size-3.5" />
        </span>
      </button>
    )
  }

  // 展开态(D3ZNrv / PFSwB):顶行计数提示 + 收起按钮 + 逐行任务卡片
  return (
    <div className="flex w-full flex-col gap-2 rounded-xl border bg-muted px-3.5 py-2.5">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <LoaderCircle className="size-3.5 shrink-0 animate-spin text-foreground" />
          <span className="text-xs font-semibold text-foreground">
            {headerTitle}
          </span>
        </div>
        <div className="flex items-center gap-2.5">
          <span className="hidden text-[11px] text-neutral-400 sm:inline">
            {runningCount > 0 ? '完成后自动唤醒，可继续发送' : '当前回复结束后自动唤醒'}
          </span>
          <button
            type="button"
            onClick={() => setCollapsed(true)}
            aria-expanded={true}
            className="inline-flex items-center gap-0.5 text-[11px] font-medium text-neutral-600 hover:text-foreground"
          >
            收起
            <ChevronDown className="size-3.5" />
          </button>
        </div>
      </div>

      <div className="flex flex-col gap-1.5">
        {tasks.map((task) => {
          const isRunning = task.status === 'running'
          const isCancelling = Boolean(cancellingIds[task.id])
          const errorMsg = errors[task.id]
          const summary = summarizeTask(task)
          const displayName = taskDisplayName(task)
          const isSubAgent = task.tool_name === 'sub_agent'
          const childSessionId = task.tool_name === 'a2a_call_agent' ? task.meta?.context_id : undefined
          const pendingLabel = isSubAgent && parentStreaming ? '待同步' : '等待唤醒'
          return (
            <div
              key={task.id}
              className={cn(
                'flex flex-col gap-1.5 rounded-lg border bg-card px-2.5 py-2',
                errorMsg ? 'border-destructive' : 'border-border',
              )}
            >
              <div className="flex items-center gap-2">
                {isRunning ? (
                  <ToolIcon name={task.tool_name} />
                ) : task.status === 'completed' ? (
                  <Check className="size-3.5 shrink-0 text-green-600" />
                ) : (
                  <X className="size-3.5 shrink-0 text-destructive" />
                )}
                <span className={cn('shrink-0 text-xs font-semibold text-foreground', !isSubAgent && 'font-mono')}>
                  {displayName}
                </span>
                <span
                  className={cn('min-w-0 flex-1 truncate text-xs text-muted-foreground', !isSubAgent && 'font-mono')}
                  title={summary}
                >
                  {summary}
                </span>
                <span className="shrink-0 font-mono text-xs text-neutral-400">
                  {formatTaskDuration(task, nowMs)}
                </span>
                {isSubAgent && onOpenSubagent && (
                  <button
                    type="button"
                    onClick={() => onOpenSubagent(task.id)}
                    className="inline-flex shrink-0 items-center gap-1 rounded-full border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:border-foreground hover:bg-muted"
                  >
                    <PanelRightOpen className="size-3" />
                    查看对话
                  </button>
                )}
                {childSessionId && onOpenSession && (
                  <button
                    type="button"
                    onClick={() => onOpenSession(childSessionId)}
                    className="inline-flex shrink-0 items-center gap-1 rounded-full border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:border-foreground hover:bg-muted"
                  >
                    查看对话
                    <ArrowUpRight className="size-3" />
                  </button>
                )}
                {isRunning ? (
                  <button
                    type="button"
                    disabled={isCancelling}
                    onClick={() => void handleCancel(task.id)}
                    className={cn(
                      'inline-flex shrink-0 items-center gap-1 rounded-full border px-2.5 py-1 text-xs font-medium transition-colors',
                      isCancelling
                        ? 'cursor-not-allowed border-border bg-muted text-neutral-400'
                        : 'border-neutral-300 bg-card text-neutral-600 hover:border-foreground hover:text-foreground',
                    )}
                  >
                    {isCancelling ? (
                      <>
                        <LoaderCircle className="size-3 animate-spin" />
                        终止中…
                      </>
                    ) : (
                      <>
                        <Square className="size-2.5 fill-current" />
                        终止
                      </>
                    )}
                  </button>
                ) : (
                  <span
                    className={cn(
                      'shrink-0 rounded-full border px-2.5 py-1 text-xs font-medium',
                      task.status === 'completed'
                        ? 'border-border bg-muted text-neutral-600'
                        : 'border-destructive/30 bg-destructive/5 text-destructive',
                    )}
                  >
                    {task.status === 'completed' ? `已完成 · ${pendingLabel}` : `失败 · ${pendingLabel}`}
                  </span>
                )}
              </div>
              {errorMsg && (
                <div
                  role="alert"
                  className="flex items-center gap-1.5 pl-5 text-xs text-destructive"
                >
                  <CircleAlert className="size-3 shrink-0" />
                  <span>{errorMsg}</span>
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
