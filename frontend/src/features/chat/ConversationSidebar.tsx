/*
会话列表栏(「对话」Tab 下的二级栏,无品牌行与全站导航):白底、左上/左下 16px
圆角(透出底层灰,与 Agent 详情页 mjsSz 同规则,不得与全站侧栏同底色)、右发丝线。
自上而下:「当前 Agent」标签、筛选 Select(药丸底)、新建按钮、列表(弹性高度)、
分隔线 + 持久化提示。Agent 加载失败时显示错误与重试。
*/

import { Plus } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import { ConversationListItem } from './ConversationListItem'
import type { Agent, Conversation } from '@/lib/types'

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
  onNew: () => void
  onDelete: (id: string) => void
}) {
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
          onClick={onNew}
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
        {conversations.map((c) => (
          <ConversationListItem
            key={c.id}
            conversation={c}
            agentName={agentName(c.agentId)}
            active={c.id === activeId}
            onSelect={() => onSelect(c.id)}
            onDelete={() => onDelete(c.id)}
          />
        ))}
      </div>

      <Separator />
      <div className="px-4 py-3 text-xs text-muted-foreground">
        会话保存在后端,刷新页面不会丢失
      </div>
    </div>
  )
}
