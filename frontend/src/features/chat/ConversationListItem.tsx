/*
会话列表项(设计组件 J8yVvO 的实例化):标题单行截断 + Agent 名徽标 + 相对时间,
按 updatedAt 倒序由父级排好;选中项 surface-soft 填充(徽标转白底),
状态 icon 以后端最新 run 状态为准(running 转圈/failed 红警/cancelled 灰停/interrupted 灰警),
悬停出垃圾桶删除(后端数据,点击即删)。
*/

import { CircleAlert, LoaderCircle, OctagonPause, Trash2, TriangleAlert } from 'lucide-react'

import { cn } from '@/lib/utils'
import { formatRelativeTime } from '@/lib/chat-state'
import type { Conversation } from '@/lib/types'

export function ConversationListItem({
  conversation,
  agentName,
  active,
  onSelect,
  onDelete,
}: {
  conversation: Conversation
  agentName: string
  active: boolean
  onSelect: () => void
  onDelete: () => void
}) {
  return (
    <div
      className={cn(
        'group flex cursor-pointer items-center gap-2 rounded-lg px-3 py-2.5',
        active ? 'bg-muted' : 'hover:bg-muted/60',
      )}
      onClick={onSelect}
    >
      {conversation.runStatus === 'running' && (
        <LoaderCircle className="size-4 shrink-0 animate-spin text-muted-foreground" />
      )}
      {conversation.runStatus === 'failed' && (
        <CircleAlert className="size-4 shrink-0 text-destructive" />
      )}
      {conversation.runStatus === 'cancelled' && (
        <OctagonPause className="size-4 shrink-0 text-muted-foreground" />
      )}
      {conversation.runStatus === 'interrupted' && (
        <TriangleAlert className="size-4 shrink-0 text-muted-foreground" />
      )}
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <span className="min-w-0 flex-1 truncate text-sm font-medium text-foreground">
            {conversation.title ?? '新对话'}
          </span>
          <span
            className={cn(
              'shrink-0 rounded-full px-2 py-0.5 text-[11px] text-muted-foreground',
              active ? 'bg-card' : 'bg-muted',
            )}
          >
            {agentName}
          </span>
        </div>
        <div className="mt-0.5 flex items-center gap-2 text-xs text-muted-foreground/70">
          <span>{formatRelativeTime(conversation.updatedAt)}</span>
          {conversation.runningTaskCount > 0 && (
            <span className="inline-flex items-center gap-1 rounded-full border border-neutral-300 bg-card px-1.5 py-0.5 text-[11px] font-medium text-foreground">
              <LoaderCircle className="size-2.5 animate-spin" />
              后台 {conversation.runningTaskCount}
            </span>
          )}
          {conversation.trigger === 'a2a' && (
            <span className="inline-flex items-center rounded-full bg-foreground px-1.5 py-0.5 text-[10px] font-semibold text-card">
              A2A
            </span>
          )}
        </div>
        {conversation.deleteError && (
          <p role="alert" className="mt-1 text-xs text-destructive">{conversation.deleteError}</p>
        )}
      </div>
      <button
        type="button"
        aria-label={conversation.deleteError ? '重试删除对话' : '删除对话'}
        className={cn(
          'shrink-0 rounded-md p-1 text-muted-foreground transition-opacity hover:text-destructive',
          !conversation.deleteError && 'opacity-0 group-hover:opacity-100 focus-visible:opacity-100',
        )}
        onClick={(e) => {
          e.stopPropagation()
          onDelete()
        }}
      >
        <Trash2 className="size-4" />
      </button>
    </div>
  )
}
