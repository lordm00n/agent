/*
会话列表栏(设计稿 P9rx2 / U3RO2D / IXHHM / aieba §2-§3):
- 固定态:白底、左上/左下 16px 圆角、右发丝线,占位 300px;顶栏 pin-off 按钮 Hover 提示「取消固定并收起」。
- 悬浮抽屉态(floating=true):独立 16px 圆角浮层(描边 hairline-strong),不挤压正文;顶栏提供「固定」按钮切回常驻。
- 顶栏三行紧凑结构:①「对话 + 紧凑黑胶囊 `+ 新建` + 固定/取消固定按钮」→ ② 全宽搜索框(含一键清空 ×)→ ③ 紧凑 Agent 筛选胶囊 + 计数/重置。
- 搜索与 Agent 筛选取交集(AND),无匹配时展示空搜索态与「清空搜索与筛选」按钮。
*/

import { useState } from 'react'
import {
  Bot,
  Box,
  ChevronDown,
  ChevronRight,
  Folder,
  Info,
  Pin,
  PinOff,
  Plus,
  Search,
  X,
} from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Separator } from '@/components/ui/separator'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { groupConversations } from '@/lib/chat-state'
import type { Agent, Conversation, SessionMode } from '@/lib/types'
import { cn } from '@/lib/utils'
import { ConversationListItem } from './ConversationListItem'

export function ConversationSidebar({
  agents,
  agentsError,
  onRetry,
  agentFilter,
  onFilterChange,
  searchQuery,
  onSearchChange,
  onResetFilters,
  conversations,
  activeId,
  agentName,
  onSelect,
  onNew,
  onDelete,
  floating = false,
  onTogglePin,
  onSearchFocusChange,
  onFilterOpenChange,
}: {
  agents: Agent[] | null
  agentsError: string | null
  onRetry: () => void
  agentFilter: string
  onFilterChange: (v: string) => void
  searchQuery: string
  onSearchChange: (q: string) => void
  onResetFilters: () => void
  conversations: Conversation[]
  activeId: string | null
  agentName: (id: string) => string
  onSelect: (id: string) => void
  onNew: (opts?: { mode?: SessionMode; workspaceDir?: string | null }) => void
  onDelete: (id: string) => void
  floating?: boolean
  onTogglePin: () => void
  onSearchFocusChange?: (focused: boolean) => void
  onFilterOpenChange?: (open: boolean) => void
}) {
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({})
  const isSearching = searchQuery.trim().length > 0
  const hasActiveFilter = agentFilter !== 'all' || isSearching
  const groups = groupConversations(conversations, {
    agentFilter,
    agents,
    hideEmptyGroups: isSearching,
  })

  const toggleGroup = (key: string) => {
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  const countLabel = hasActiveFilter
    ? `${conversations.length} 条结果`
    : conversations.length > 0
      ? `${conversations.length} 条对话`
      : '暂无对话'

  return (
    <aside
      aria-label="对话列表"
      data-floating={floating ? 'true' : 'false'}
      className={cn(
        'flex h-full w-[300px] shrink-0 flex-col bg-card',
        floating ? 'rounded-2xl border border-neutral-300' : 'rounded-l-2xl border-r',
      )}
    >
      <div className="flex flex-col gap-2.5 px-4 pt-4 pb-2.5">
        {/* Row 1: 标题 + 紧凑新建胶囊 + 固定/取消固定按钮 */}
        <div className="flex h-8 items-center justify-between gap-2">
          <h2 className="font-heading text-[15px] font-semibold text-foreground">对话</h2>
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              disabled={!agents || agents.length === 0}
              onClick={() => onNew()}
              className="inline-flex h-[30px] items-center gap-1 rounded-full bg-primary px-3 text-[13px] font-medium text-primary-foreground transition-opacity hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <Plus className="size-3.5" />
              新建
            </button>
            {floating ? (
              <button
                type="button"
                aria-label="固定对话列表"
                onClick={onTogglePin}
                className="inline-flex h-[30px] items-center gap-1 rounded-full border border-neutral-300 bg-card px-2.5 text-xs font-medium text-foreground transition-colors hover:border-foreground"
              >
                <Pin className="size-[13px]" />
                固定
              </button>
            ) : (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    aria-label="取消固定并收起"
                    onClick={onTogglePin}
                    className="flex size-[30px] items-center justify-center rounded-full border border-neutral-300 bg-background text-foreground transition-colors hover:border-foreground"
                  >
                    <PinOff className="size-3.5" />
                  </button>
                </TooltipTrigger>
                <TooltipContent side="bottom">取消固定并收起</TooltipContent>
              </Tooltip>
            )}
          </div>
        </div>

        {/* Row 2: 全宽搜索框 */}
        <div
          className={cn(
            'flex h-9 w-full items-center gap-2 rounded-full border px-3 transition-colors',
            isSearching
              ? 'border-foreground bg-card'
              : 'border-border bg-muted focus-within:border-foreground focus-within:bg-card',
          )}
        >
          <Search
            className={cn(
              'size-3.5 shrink-0',
              isSearching ? 'text-foreground' : 'text-neutral-400',
            )}
          />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
            onFocus={() => onSearchFocusChange?.(true)}
            onBlur={() => onSearchFocusChange?.(false)}
            placeholder="搜索对话..."
            aria-label="搜索对话"
            className="min-w-0 flex-1 bg-transparent text-[13px] text-foreground placeholder:text-neutral-400 outline-none"
          />
          {searchQuery && (
            <button
              type="button"
              aria-label="清空搜索"
              onClick={() => onSearchChange('')}
              className="flex size-5 shrink-0 items-center justify-center rounded-full bg-muted text-neutral-600 transition-colors hover:text-foreground"
            >
              <X className="size-3" />
            </button>
          )}
        </div>

        {/* Row 3: 紧凑 Agent 筛选胶囊 + 结果计数 / 一键重置 */}
        {agentsError ? (
          <div className="flex items-center justify-between gap-2 text-xs">
            <span className="truncate text-destructive">{agentsError}</span>
            <Button type="button" size="sm" variant="outline" className="h-7 rounded-full px-2.5 text-xs" onClick={onRetry}>
              重试
            </Button>
          </div>
        ) : (
          <div className="flex h-[30px] items-center justify-between gap-2">
            <Select
              value={agentFilter}
              onValueChange={onFilterChange}
              onOpenChange={onFilterOpenChange}
              disabled={agents === null}
            >
              <SelectTrigger
                aria-label="筛选 Agent"
                className={cn(
                  'h-[30px] max-w-[168px] gap-1.5 rounded-full px-2.5 py-0 text-xs font-medium shadow-none data-[size=default]:h-[30px]',
                  agentFilter !== 'all'
                    ? 'border-foreground bg-card text-foreground'
                    : 'border-border bg-muted text-foreground',
                )}
              >
                <Bot
                  className={cn(
                    'size-[13px] shrink-0',
                    agentFilter !== 'all' ? 'text-foreground' : 'text-neutral-600',
                  )}
                />
                <SelectValue placeholder="加载中…" />
              </SelectTrigger>
              <SelectContent
                position="popper"
                align="start"
                sideOffset={6}
                className="w-[240px] rounded-xl border border-neutral-300 bg-card p-1.5 shadow-none ring-0"
              >
                <SelectItem value="all">全部 Agent</SelectItem>
                {(agents ?? []).map((a) => (
                  <SelectItem key={a.id} value={a.id}>
                    {a.name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            <div className="flex shrink-0 items-center gap-2 text-xs">
              <span className={hasActiveFilter ? 'text-muted-foreground' : 'text-neutral-400'}>
                {countLabel}
              </span>
              {hasActiveFilter && (
                <button
                  type="button"
                  onClick={onResetFilters}
                  className="font-medium text-foreground transition-opacity hover:opacity-70"
                >
                  重置
                </button>
              )}
            </div>
          </div>
        )}
      </div>

      {/* 对话分组列表 或 搜索无结果空态 */}
      <div className="flex-1 overflow-y-auto px-2 pb-2">
        {hasActiveFilter && conversations.length === 0 ? (
          <div className="mx-2 mt-4 flex flex-col items-center gap-2.5 rounded-xl border border-border bg-card px-4 py-6 text-center">
            <div className="flex size-9 items-center justify-center rounded-full bg-muted">
              <Search className="size-4 text-neutral-400" />
            </div>
            <div className="text-[13px] font-medium text-foreground">未找到匹配的对话</div>
            <p className="text-xs text-neutral-400">尝试更换关键词或清除 Agent 筛选</p>
            <button
              type="button"
              onClick={onResetFilters}
              className="mt-1 inline-flex h-[30px] items-center rounded-full border border-neutral-300 bg-card px-3 text-xs font-medium text-foreground transition-colors hover:border-foreground"
            >
              清空搜索与筛选
            </button>
          </div>
        ) : (
          groups.map((group) => {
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
          })
        )}
      </div>

      <Separator />
      <div className="flex items-center gap-1.5 px-4 py-3 text-xs text-neutral-400">
        <Info className="size-3.5 shrink-0" />
        <span>
          {floating ? '移出自动收起 · 点击「固定」常驻' : '会话保存在后端，刷新页面不会丢失'}
        </span>
      </div>
    </aside>
  )
}
