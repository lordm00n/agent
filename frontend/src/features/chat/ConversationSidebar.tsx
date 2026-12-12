/*
会话列表栏(「对话」Tab 下的二级栏,无品牌行与全站导航):白底、左上/左下 16px
圆角(透出底层灰,与 Agent 详情页 mjsSz 同规则,不得与全站侧栏同底色)、右发丝线。
按 Sandbox 与各本地项目目录分组,分组头支持折叠、完整路径 tooltip 与 + 快捷新建。
*/

import { useState } from 'react'
import { Box, ChevronDown, ChevronRight, Folder, Plus } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import { groupConversations } from '@/lib/chat-state'
import type { Agent, Conversation, SessionMode } from '@/lib/types'
import { ConversationListItem } from './ConversationListItem'

export function ConversationSidebar({
  agents,
  agentsError,
  onRetry,
  agentFilter,
  onFilterChange,
  conversations,
  activeId,
  agentName,
  onSelect,
  onNew,
  onDelete,
}: {
  agents: Agent[] | null
  agentsError: string | null
  onRetry: () => void
  agentFilter: string
  onFilterChange: (v: string) => void
  conversations: Conversation[]
  activeId: string | null
  agentName: (id: string) => string
  onSelect: (id: string) => void
  onNew: (opts?: { mode?: SessionMode; workspaceDir?: string | null }) => void
  onDelete: (id: string) => void
}) {
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({})
  const groups = groupConversations(conversations, { agentFilter, agents })

  const toggleGroup = (key: string) => {
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  return (
    <div className="flex h-full w-[300px] shrink-0 flex-col rounded-l-2xl border-r bg-card">
      <div className="p-4 pb-3">
        <div className="mb-2 px-1 text-xs text-muted-foreground">当前 Agent</div>
        {agentsError ? (
          <div className="flex flex-col items-start gap-2">
            <span className="text-sm text-destructive">{agentsError}</span>
            <Button type="button" size="sm" variant="outline" onClick={onRetry}>
              重试
            </Button>
          </div>
        ) : (
          <Select value={agentFilter} onValueChange={onFilterChange} disabled={agents === null}>
            <SelectTrigger className="w-full rounded-full bg-muted shadow-none">
              <SelectValue placeholder="加载中…" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="all">全部 Agent</SelectItem>
              {(agents ?? []).map((a) => (
                <SelectItem key={a.id} value={a.id}>
                  {a.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <Button
          type="button"
          className="mt-2 w-full rounded-full"
          disabled={!agents || agents.length === 0}
          onClick={() => onNew()}
        >
          <Plus className="size-4" />
          新建对话
        </Button>
      </div>

      <div className="flex items-center justify-between px-5 pb-1 text-xs text-muted-foreground">
        <span>对话</span>
        <span>{conversations.length}</span>
      </div>
      <div className="flex-1 overflow-y-auto px-2 pb-2">
        {groups.map((group) => {
          const isCollapsed = Boolean(collapsed[group.key])
          return (
            <div key={group.key} className="mb-2 last:mb-0">
              <div
                className="group/hdr flex items-center gap-1 rounded-lg px-2 py-1.5 text-xs text-muted-foreground hover:bg-muted/60"
                title={group.workspaceDir ?? 'Sandbox 运行模式'}
              >
                <button
                  type="button"
                  aria-expanded={!isCollapsed}
                  onClick={() => toggleGroup(group.key)}
                  className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                >
                  {isCollapsed ? (
                    <ChevronRight className="size-3.5 shrink-0" />
                  ) : (
                    <ChevronDown className="size-3.5 shrink-0" />
                  )}
                  {group.mode === 'sandbox' ? (
                    <Box className="size-3.5 shrink-0" />
                  ) : (
                    <Folder className="size-3.5 shrink-0" />
                  )}
                  <span className="truncate font-medium text-neutral-600">{group.label}</span>
                  <span className="shrink-0 text-[11px] text-neutral-400">
                    {group.conversations.length}
                  </span>
                </button>
                <button
                  type="button"
                  aria-label={`在 ${group.label} 中新建对话`}
                  title={`在 ${group.label} 中新建对话`}
                  disabled={!agents || agents.length === 0}
                  onClick={(e) => {
                    e.stopPropagation()
                    onNew({ mode: group.mode, workspaceDir: group.workspaceDir })
                  }}
                  className="shrink-0 rounded-md p-1 text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
                >
                  <Plus className="size-3.5" />
                </button>
              </div>
              {!isCollapsed && (
                <div className="mt-0.5 pl-1">
                  {group.conversations.length === 0 ? (
                    <p className="px-3 py-1.5 text-xs text-neutral-400">暂无对话，点击 + 新建</p>
                  ) : (
                    group.conversations.map((c) => (
                      <ConversationListItem
                        key={c.id}
                        conversation={c}
                        agentName={agentName(c.agentId)}
                        active={c.id === activeId}
                        onSelect={() => onSelect(c.id)}
                        onDelete={() => onDelete(c.id)}
                      />
                    ))
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>

      <Separator />
      <div className="px-4 py-3 text-xs text-muted-foreground">
        会话保存在后端,刷新页面不会丢失
      </div>
    </div>
  )
}
