/*
右栏消息列(限宽 768 居中):用户消息右对齐黑色气泡,Agent 消息左对齐带头像,
tool call 卡片、notice 居中提示。自动滚底只对流式中/刚发送的会话生效,
用户上翻阅读时不抢滚动(回底按钮后续迭代)。
*/

import { useEffect, useRef } from 'react'
import { Bot, CircleAlert, OctagonPause } from 'lucide-react'

import { ToolCallCard } from './ToolCallCard'
import { cn } from '@/lib/utils'
import type { Conversation, Entry } from '@/lib/types'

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

function EntryView({ entry }: { entry: Entry }) {
  switch (entry.kind) {
    case 'user':
      return (
        <div className="flex justify-end">
          <div className="max-w-[75%] rounded-2xl rounded-br-[4px] bg-foreground px-4 py-2.5 text-sm leading-relaxed whitespace-pre-wrap text-card">
            {entry.content}
          </div>
        </div>
      )
    case 'assistant':
      return (
        <div className="flex gap-3">
          <AgentAvatar />
          <div className="min-w-0 flex-1 pt-1 text-sm leading-relaxed whitespace-pre-wrap text-foreground">
            {entry.content}
          </div>
        </div>
      )
    case 'tool':
      return (
        <div className="flex gap-3">
          <AgentAvatar />
          <div className="min-w-0 flex-1">
            <ToolCallCard name={entry.name} args={entry.args} result={entry.result} status={entry.status} />
          </div>
        </div>
      )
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

export function MessageList({ conversation }: { conversation: Conversation }) {
  const scrollRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    const last = conversation.entries[conversation.entries.length - 1]
    const justSent = last?.kind === 'user'
    if (conversation.phase === 'streaming' || justSent) el.scrollTop = el.scrollHeight
  }, [conversation])

  return (
    <div ref={scrollRef} className="flex-1 overflow-y-auto">
      <div className="mx-auto flex w-full max-w-[768px] flex-col gap-6 px-6 py-6">
        {conversation.entries.map((entry) => (
          <EntryView key={entry.id} entry={entry} />
        ))}
        {conversation.compacting && (
          <div className="flex items-center justify-center text-xs text-muted-foreground">正在压缩上下文…</div>
        )}
      </div>
    </div>
  )
}
