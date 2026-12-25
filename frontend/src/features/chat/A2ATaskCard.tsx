/*
A2A 编排任务专属卡片(对齐设计组件 aew4n 与状态规范 gEpzE 区块 1):
展示目标 Agent 头像与名称、黑色 A2A 徽标、可选「后台」徽标、五态状态与「查看对话 ↗」跳转按钮。
运行中拿到首帧 contextId(经 tool_meta / task_updated / background_tasks.meta)即激活跳转;
未拿到前显示带原因提示的「准备中…」禁用态,绝不出现神秘无响应按钮。
*/

import {
  ArrowUpRight,
  Bot,
  Check,
  LoaderCircle,
  OctagonPause,
  TriangleAlert,
  X,
} from 'lucide-react'

import { isCascadeCancelled } from '@/lib/chat-state'
import type { ToolMeta, ToolStatus } from '@/lib/types'
import { cn } from '@/lib/utils'

const A2A_STATUS: Record<ToolStatus, { label: string; textClass: string; icon: React.ReactNode }> = {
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
    textClass: 'text-neutral-400',
    icon: <OctagonPause className="size-3.5 text-neutral-400" />,
  },
  error: {
    label: '失败',
    textClass: 'text-destructive',
    icon: <X className="size-3.5 text-destructive" />,
  },
  interrupted: {
    label: '已中断',
    textClass: 'text-neutral-400',
    icon: <TriangleAlert className="size-3.5 text-neutral-400" />,
  },
}

function parseResultSummary(result: string | undefined): { summary?: string; error?: string; targetName?: string; contextId?: string } {
  if (!result) return {}
  try {
    const parsed = JSON.parse(result)
    if (!parsed || typeof parsed !== 'object') return {}
    if (typeof parsed.error === 'string') {
      return {
        error: parsed.error,
        targetName: typeof parsed.meta?.target_agent_name === 'string' ? parsed.meta.target_agent_name : undefined,
        contextId: typeof parsed.meta?.context_id === 'string' ? parsed.meta.context_id : undefined,
      }
    }
    const inner = parsed.result && typeof parsed.result === 'object' ? parsed.result : parsed
    return {
      summary: typeof inner.summary === 'string' ? inner.summary : undefined,
      error: typeof inner.error === 'string' ? inner.error : undefined,
      targetName: typeof inner.target_agent_name === 'string' ? inner.target_agent_name : undefined,
      contextId: typeof inner.context_id === 'string' ? inner.context_id : undefined,
    }
  } catch {
    return {}
  }
}

export function A2ATaskCard({
  args,
  result,
  status,
  background,
  meta,
  resolveAgentName,
  onOpenSession,
}: {
  args: Record<string, unknown>
  result?: string
  status: ToolStatus
  background?: boolean
  meta?: ToolMeta | null
  resolveAgentName?: (agentId: string) => string
  onOpenSession?: (sessionId: string) => void
}) {
  const s = A2A_STATUS[status]
  const parsed = parseResultSummary(result)
  const targetId =
    meta?.target_agent_id ?? (typeof args.target_agent_id === 'string' ? args.target_agent_id : '')
  const targetName =
    meta?.target_agent_name ??
    parsed.targetName ??
    (targetId && resolveAgentName ? resolveAgentName(targetId) : targetId || '目标 Agent')
  const contextId = meta?.context_id ?? parsed.contextId ?? (typeof args.context_id === 'string' ? args.context_id : undefined)
  const taskText = typeof args.task === 'string' ? args.task : ''

  const summaryLine = (() => {
    if (status === 'running') {
      return contextId
        ? 'SSE 增量执行中 · 子会话已就绪，点击「查看对话」可实时查看执行过程'
        : '正在通过 A2A 协议连接目标 Agent…'
    }
    if (status === 'success') {
      return parsed.summary ?? '已完成 · 目标 Agent 已返回最终产出'
    }
    if (status === 'cancelled') {
      return isCascadeCancelled(parsed.error ?? result)
        ? '随主任务停止已级联终止 · 已同步停止子 Agent，历史过程仍可点击查看'
        : '用户手动终止 · 已通过 tasks/cancel 停止子 run，历史过程仍可点击查看'
    }
    if (status === 'error') {
      return `失败 · ${parsed.error ?? '目标 Agent 执行失败'}${contextId ? '，点击「查看对话」查看报错上下文' : ''}`
    }
    return '已中断 · 属主实例重启回收，下次发消息时静默回执告知主 Agent'
  })()

  return (
    <div className="overflow-hidden rounded-xl border bg-card">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b px-3.5 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex size-6 shrink-0 items-center justify-center rounded-full bg-foreground text-card">
            <Bot className="size-3.5" />
          </span>
          <span className="truncate text-[13px] font-semibold text-foreground">{targetName}</span>
          <span className="shrink-0 rounded-full bg-foreground px-2 py-0.5 text-[10px] font-semibold text-card">
            A2A
          </span>
          {background && (
            <span className="shrink-0 rounded-full border border-neutral-300 bg-card px-2 py-0.5 text-[11px] font-medium text-neutral-600">
              后台
            </span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-2.5">
          <span className={cn('inline-flex items-center gap-1 text-xs font-medium', s.textClass)}>
            {s.icon}
            {s.label}
          </span>
          {contextId ? (
            <button
              type="button"
              onClick={() => onOpenSession?.(contextId)}
              className="inline-flex items-center gap-1 rounded-full border border-border bg-card px-2.5 py-1 text-xs font-medium text-foreground transition-colors hover:border-foreground hover:bg-muted"
            >
              查看对话
              <ArrowUpRight className="size-3.5" />
            </button>
          ) : (
            <button
              type="button"
              disabled
              title="等待子会话创建完成后自动开启跳转"
              className="inline-flex cursor-not-allowed items-center gap-1 rounded-full border border-border bg-muted px-2.5 py-1 text-xs font-medium text-neutral-400"
            >
              准备中…
            </button>
          )}
        </div>
      </div>

      <div className="space-y-1 px-3.5 py-2.5">
        {taskText && (
          <p className="line-clamp-2 text-[13px] text-neutral-600">任务：{taskText}</p>
        )}
        <p className="text-xs text-muted-foreground">{summaryLine}</p>
      </div>
    </div>
  )
}
