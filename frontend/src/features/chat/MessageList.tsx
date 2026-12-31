/*
右栏消息列(限宽 768 居中):用户消息右对齐黑色气泡,Agent 消息左对齐带头像,
tool call 卡片、notice 居中提示。自动滚底只对流式中/刚发送的会话生效,
用户上翻阅读时不抢滚动(回底按钮后续迭代)。
*/

import { useEffect, useRef } from 'react'
import { Bot, Check, CircleAlert, OctagonPause, TriangleAlert, X } from 'lucide-react'

import { MarkdownContent } from '@/components/MarkdownContent'
import { UserMessageAttachments } from './ImageAttachments'
import { ToolCallCard } from './ToolCallCard'
import { formatTaskResultSummary } from '@/lib/chat-state'
import { cn } from '@/lib/utils'
import type { BackgroundTask, Conversation, Entry } from '@/lib/types'

function AgentAvatar({ size = 28 }: { size?: number }) {
  return (
    <div
      className="flex shrink-0 items-center justify-center rounded-full bg-foreground text-card"
      style={{ width: size, height: size }}
    >
      <Bot style={{ width: size * 0.58, height: size * 0.58 }} />
    </div>
  )
}

function EntryView({
  entry,
  streaming = false,
  agentName,
  a2aOriginLabel,
  tasksById,
  selectedSubagentId,
  resolveAgentName,
  onOpenSession,
  onOpenSubagent,
}: {
  entry: Entry
  streaming?: boolean
  agentName?: string
  a2aOriginLabel?: string | null
  tasksById?: Map<string, BackgroundTask>
  selectedSubagentId?: string | null
  resolveAgentName?: (agentId: string) => string
  onOpenSession?: (sessionId: string) => void
  onOpenSubagent?: (taskId: string) => void
}) {
  switch (entry.kind) {
    case 'user':
      return (
        <div className="flex flex-col items-end gap-1.5">
          {a2aOriginLabel && (
            <span className="text-xs text-muted-foreground">{a2aOriginLabel}</span>
          )}
          {entry.attachments && entry.attachments.length > 0 && (
            <UserMessageAttachments attachments={entry.attachments} />
          )}
          {entry.content.trim() && (
            <div
              data-testid="user-text-bubble"
              className="max-w-[75%] rounded-2xl rounded-br-[4px] bg-foreground px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap text-card"
            >
              {entry.content}
            </div>
          )}
        </div>
      )
    case 'assistant':
      if (!entry.content.trim()) return null
      return (
        <div className="flex gap-3">
          <AgentAvatar />
          <div className="min-w-0 flex-1 pt-0.5">
            {entry.wakeup && (
              <div className="mb-1.5">
                <span className="inline-flex items-center rounded-full border bg-muted px-2 py-0.5 text-[11px] font-medium text-neutral-600">
                  后台唤醒
                </span>
              </div>
            )}
            <MarkdownContent content={entry.content} streaming={streaming} />
          </div>
        </div>
      )
    case 'tool': {
      const linkedTask = entry.taskId ? tasksById?.get(entry.taskId) : undefined
      return (
        <div className="flex gap-3">
          <AgentAvatar />
          <div className="min-w-0 flex-1">
            <ToolCallCard
              name={entry.name}
              args={entry.args}
              result={entry.result}
              status={entry.status}
              background={entry.background}
              taskId={entry.taskId}
              meta={entry.meta}
              attachments={entry.attachments}
              task={linkedTask}
              selectedSubagentId={selectedSubagentId}
              resolveAgentName={resolveAgentName}
              onOpenSession={onOpenSession}
              onOpenSubagent={onOpenSubagent}
            />
          </div>
        </div>
      )
    }
    case 'task_result': {
      const summary = formatTaskResultSummary(entry.tasks, entry.wakeup, agentName)
      const icon =
        summary.icon === 'check' ? (
          <Check className="size-3.5 shrink-0 text-green-600" />
        ) : summary.icon === 'error' ? (
          <X className="size-3.5 shrink-0 text-destructive" />
        ) : summary.icon === 'cancelled' ? (
          <OctagonPause className="size-3.5 shrink-0 text-neutral-400" />
        ) : (
          <TriangleAlert className="size-3.5 shrink-0 text-neutral-400" />
        )
      return (
        <div className="flex w-full items-center gap-3">
          <div className="h-px flex-1 bg-border" />
          <div className="inline-flex max-w-full items-center gap-1.5 rounded-full border bg-muted px-3 py-1 text-xs font-medium">
            {icon}
            <span className={cn('truncate', summary.muted ? 'text-muted-foreground' : 'text-neutral-600')}>
              {summary.text}
            </span>
          </div>
          <div className="h-px flex-1 bg-border" />
        </div>
      )
    }
    case 'notice': {
      const error = entry.tone === 'error'
      return (
        <div
          className={cn(
            'flex items-center justify-center gap-1.5 text-xs',
            error ? 'text-destructive' : 'text-muted-foreground',
          )}
        >
          {error ? <CircleAlert className="size-3.5" /> : <OctagonPause className="size-3.5" />}
          {entry.content}
        </div>
      )
    }
  }
}

export function MessageList({
  conversation,
  selectedSubagentId,
  resolveAgentName,
  onOpenSession,
  onOpenSubagent,
}: {
  conversation: Conversation
  selectedSubagentId?: string | null
  resolveAgentName?: (agentId: string) => string
  onOpenSession?: (sessionId: string) => void
  onOpenSubagent?: (taskId: string) => void
}) {
  const scrollRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const last = conversation.entries[conversation.entries.length - 1]
    const justSent = last?.kind === 'user'
    if (conversation.phase === 'streaming' || justSent) el.scrollTop = el.scrollHeight
  }, [conversation])

  const firstUserIdx = conversation.entries.findIndex((e) => e.kind === 'user')
  const a2aOriginCaption =
    conversation.trigger === 'a2a'
      ? `由 ${conversation.parentAgentName || '主 Agent'} 经 A2A 发起`
      : null
  const tasksById = new Map(conversation.backgroundTasks.map((t) => [t.id, t]))
  const activeAgentName = resolveAgentName?.(conversation.agentId)

  return (
    <div ref={scrollRef} className="flex-1 overflow-y-auto">
      <div className="mx-auto flex w-full max-w-[768px] flex-col gap-6 px-6 py-6">
        {conversation.entries.map((entry, idx) => (
          <EntryView
            key={entry.id}
            entry={entry}
            streaming={
              conversation.phase === 'streaming' &&
              idx === conversation.entries.length - 1
            }
            agentName={activeAgentName}
            a2aOriginLabel={idx === firstUserIdx ? a2aOriginCaption : null}
            tasksById={tasksById}
            selectedSubagentId={selectedSubagentId}
            resolveAgentName={resolveAgentName}
            onOpenSession={onOpenSession}
            onOpenSubagent={onOpenSubagent}
          />
        ))}
        {conversation.compacting && (
          <div className="flex items-center justify-center text-xs text-muted-foreground">正在压缩上下文…</div>
        )}
      </div>
    </div>
  )
}
