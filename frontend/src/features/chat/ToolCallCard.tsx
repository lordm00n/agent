/*
Tool Call 卡片(设计组件 INNBz 的实例化):折叠时头部一行(工具图标、mono 工具名、
单行摘要、可选「后台」徽标 O948vD、五态状态、chevron),展开看参数 JSON 与结果。
状态色对齐 PFSwB 区块 2:运行中黑 spinner、成功绿、已终止灰停、失败红、已中断灰警。
*/

import {
  Check,
  ChevronDown,
  Code,
  Image as ImageIcon,
  LoaderCircle,
  OctagonPause,
  Terminal,
  TriangleAlert,
  Wrench,
  X,
} from 'lucide-react'

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { isCascadeCancelled, parseViewImageResult } from '@/lib/chat-state'
import { cn } from '@/lib/utils'
import type { BackgroundTask, ImageAttachment, ToolMeta, ToolStatus } from '@/lib/types'
import { A2ATaskCard } from './A2ATaskCard'
import { ViewImageGallery } from './ImageAttachments'
import { SubAgentTaskCard } from './SubAgentTaskCard'

const STATUS: Record<ToolStatus, { label: string; textClass: string; node: React.ReactNode }> = {
  running: {
    label: '运行中',
    textClass: 'text-foreground',
    node: <LoaderCircle className="size-3.5 animate-spin text-foreground" />,
  },
  success: {
    label: '成功',
    textClass: 'text-muted-foreground',
    node: <Check className="size-3.5 text-green-600" />,
  },
  cancelled: {
    label: '已终止',
    textClass: 'text-neutral-400',
    node: <OctagonPause className="size-3.5 text-neutral-400" />,
  },
  error: {
    label: '失败',
    textClass: 'text-destructive',
    node: <X className="size-3.5 text-destructive" />,
  },
  interrupted: {
    label: '已中断',
    textClass: 'text-neutral-400',
    node: <TriangleAlert className="size-3.5 text-neutral-400" />,
  },
}

/** 折叠态单行摘要:view_image 突出文件名与抽帧统计,其余工具取首个字符串参数值。 */
function summarizeArgs(name: string, args: Record<string, unknown>, result?: string, attachments?: ImageAttachment[]): string {
  if (name === 'view_image') {
    const rawTarget =
      (typeof args.url === 'string' && args.url) ||
      (typeof args.path === 'string' && args.path) ||
      (typeof args.attachment_id === 'string' && args.attachment_id) ||
      ''
    const shortTarget = rawTarget.split('/').filter(Boolean).pop() || rawTarget
    const parsed = parseViewImageResult(result)
    const count = attachments?.length ?? parsed?.selected_frames
    if (parsed?.is_gif && count) {
      const dur = typeof parsed.duration_sec === 'number' ? ` (0.0s–${parsed.duration_sec.toFixed(1)}s)` : ''
      return `${shortTarget} · 已提取 ${count} 帧关键帧${dur}`
    }
    if (shortTarget) return shortTarget
  }
  for (const v of Object.values(args)) {
    if (typeof v === 'string' && v.trim()) return v
  }
  return JSON.stringify(args)
}

function ToolGlyph({ name }: { name: string }) {
  if (name === 'bash') return <Terminal className="size-4 shrink-0 text-neutral-600" />
  if (name === 'codemode') return <Code className="size-4 shrink-0 text-neutral-600" />
  if (name === 'view_image') return <ImageIcon className="size-4 shrink-0 text-neutral-600" />
  return <Wrench className="size-4 shrink-0 text-muted-foreground" />
}

export function ToolCallCard({
  name,
  args,
  result,
  status,
  background,
  taskId,
  meta,
  attachments,
  task,
  selectedSubagentId,
  resolveAgentName,
  onOpenSession,
  onOpenSubagent,
}: {
  name: string
  args: Record<string, unknown>
  result?: string
  status: ToolStatus
  background?: boolean
  taskId?: string
  meta?: ToolMeta | null
  attachments?: ImageAttachment[]
  task?: BackgroundTask
  selectedSubagentId?: string | null
  resolveAgentName?: (agentId: string) => string
  onOpenSession?: (sessionId: string) => void
  onOpenSubagent?: (taskId: string) => void
}) {
  if (name === 'sub_agent') {
    const resolvedTaskId =
      task?.id ?? taskId ?? (typeof meta?.task_id === 'string' ? meta.task_id : undefined) ?? meta?.subagent_id
    const resolvedSubId =
      (typeof task?.meta?.subagent_id === 'string' ? task.meta.subagent_id : undefined) ??
      meta?.subagent_id ??
      resolvedTaskId
    const selected = Boolean(
      selectedSubagentId &&
        (selectedSubagentId === resolvedTaskId || selectedSubagentId === resolvedSubId),
    )
    return (
      <SubAgentTaskCard
        args={args}
        result={result}
        status={status}
        taskId={taskId}
        meta={meta}
        task={task}
        selected={selected}
        onOpen={onOpenSubagent}
      />
    )
  }
  if (name === 'a2a_call_agent') {
    return (
      <A2ATaskCard
        args={args}
        result={result}
        status={status}
        background={background}
        meta={meta}
        resolveAgentName={resolveAgentName}
        onOpenSession={onOpenSession}
      />
    )
  }
  const s = STATUS[status]
  const cascadeCancelled = status === 'cancelled' && isCascadeCancelled(task?.error ?? result)
  return (
    <Collapsible>
      <CollapsibleTrigger className="group flex w-full items-center gap-2 rounded-xl border bg-muted px-3 py-2.5 text-left">
        <ToolGlyph name={name} />
        <span className="shrink-0 font-mono text-[13px] font-semibold text-foreground">{name}</span>
        <span className="min-w-0 flex-1 truncate text-[13px] text-muted-foreground">
          {summarizeArgs(name, args, result, attachments)}
        </span>
        {background && (
          <span className="shrink-0 rounded-full border border-neutral-300 bg-card px-2 py-0.5 text-[11px] font-medium text-neutral-600">
            后台
          </span>
        )}
        <span className={cn('flex shrink-0 items-center gap-1 text-xs', s.textClass)}>
          {s.node}
          {cascadeCancelled ? '随主任务停止已级联终止' : s.label}
        </span>
        <ChevronDown
          className={cn(
            'size-4 shrink-0 text-muted-foreground transition-transform',
            'group-data-[state=open]:rotate-180',
          )}
        />
      </CollapsibleTrigger>
      <CollapsibleContent>
        {name === 'view_image' && status !== 'error' && (attachments?.length || result) ? (
          <div className="mt-1 overflow-hidden rounded-xl border border-border bg-card">
            <ViewImageGallery args={args} result={result} attachments={attachments} />
          </div>
        ) : (
          <div className="space-y-2 px-3.5 pt-2 pb-1">
            <div>
              <div className="mb-1 text-xs text-muted-foreground">参数</div>
              <pre className="max-h-48 overflow-auto rounded-md border bg-card p-3 font-mono text-xs leading-relaxed">
                {JSON.stringify(args, null, 2)}
              </pre>
            </div>
            {result !== undefined && (
              <div>
                <div className="mb-1 text-xs text-muted-foreground">结果</div>
                <pre className="max-h-64 overflow-auto rounded-md border bg-card p-3 font-mono text-xs leading-relaxed whitespace-pre-wrap">
                  {result}
                </pre>
              </div>
            )}
          </div>
        )}
      </CollapsibleContent>
    </Collapsible>
  )
}
