/*
全站侧边栏(设计稿 G2Rrw6 / Thxck / aieba §1):
- 展开态 240px:surface-soft 底、Logo 行 + 右侧收起按钮(panel-left-close)、pill 导航、用户行与版本文案。
- 收起态 64px:仅展示顶部 Logo、展开按钮(panel-left-open)、图标 Tab 与底部用户头像(隐藏版本文案);
  Hover 任意 Tab 仅在右侧弹出深色 Tooltip 展示名称,绝不作为抽屉弹出或自动展开。
- 折叠态持久化至 localStorage,全站各页共享。
*/

import { useState } from 'react'
import { Bot, MessageCircle, PanelLeftClose, PanelLeftOpen, Settings, Sparkles } from 'lucide-react'

import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { User } from '@/lib/types'
import { cn } from '@/lib/utils'

import { UserRow } from './UserRow'

export type SidebarTab = 'chat' | 'agents' | 'skills' | 'settings'

const STORAGE_KEY = 'agent.globalSidebarCollapsed'

function readCollapsed(): boolean {
  try {
    return window.localStorage.getItem(STORAGE_KEY) === '1'
  } catch {
    return false
  }
}

function writeCollapsed(collapsed: boolean) {
  try {
    window.localStorage.setItem(STORAGE_KEY, collapsed ? '1' : '0')
  } catch {
    // 无存储权限时仅保留内存态
  }
}

const NAV: { id: SidebarTab; label: string; icon: typeof Bot }[] = [
  { id: 'chat', label: '对话', icon: MessageCircle },
  { id: 'agents', label: 'Agents', icon: Bot },
  { id: 'skills', label: 'Sandbox Skills', icon: Sparkles },
  { id: 'settings', label: '设置', icon: Settings },
]

export function GlobalSidebar({
  activeTab,
  onTabChange,
  user,
  onLogout,
}: {
  activeTab: SidebarTab
  onTabChange: (tab: SidebarTab) => void
  user: User
  onLogout: () => void
}) {
  const [collapsed, setCollapsed] = useState<boolean>(readCollapsed)

  const toggleCollapsed = () => {
    setCollapsed((prev) => {
      const next = !prev
      writeCollapsed(next)
      return next
    })
  }

  if (collapsed) {
    return (
      <aside
        aria-label="全局导航"
        data-collapsed="true"
        className="flex h-full w-[64px] shrink-0 flex-col items-center gap-2 bg-background px-3 py-5"
      >
        <div className="flex size-9 items-center justify-center rounded-full">
          <Bot className="size-5 text-foreground" />
        </div>
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              aria-label="展开侧边栏"
              onClick={toggleCollapsed}
              className="flex size-9 items-center justify-center rounded-full border border-border bg-card text-neutral-600 transition-colors hover:border-neutral-300 hover:text-foreground"
            >
              <PanelLeftOpen className="size-4" />
            </button>
          </TooltipTrigger>
          <TooltipContent side="right">展开侧边栏</TooltipContent>
        </Tooltip>
        <div className="h-px w-6 bg-border" />
        {NAV.map(({ id, label, icon: Icon }) => {
          const active = id === activeTab
          const enabled = id !== 'settings'
          return (
            <Tooltip key={id}>
              <TooltipTrigger asChild>
                <span className="inline-flex">
                  <button
                    type="button"
                    disabled={!enabled}
                    aria-label={label}
                    aria-current={active ? 'page' : undefined}
                    onClick={() => onTabChange(id)}
                    className={cn(
                      'flex size-10 items-center justify-center rounded-full transition-colors',
                      active
                        ? 'border border-border bg-card text-foreground'
                        : 'text-muted-foreground',
                      enabled && !active && 'hover:bg-card hover:text-foreground',
                      !enabled && 'cursor-not-allowed opacity-70',
                    )}
                  >
                    <Icon className="size-[18px]" />
                  </button>
                </span>
              </TooltipTrigger>
              <TooltipContent side="right">{enabled ? label : `${label}（暂未实现）`}</TooltipContent>
            </Tooltip>
          )
        })}
        <div className="flex-1" />
        {user && <UserRow user={user} onLogout={onLogout} collapsed />}
      </aside>
    )
  }

  return (
    <aside
      aria-label="全局导航"
      data-collapsed="false"
      className="flex h-full w-[240px] shrink-0 flex-col gap-3 bg-background px-4 py-5"
    >
      <div className="flex items-center justify-between pt-1 pb-2 pl-1">
        <div className="flex items-center gap-2">
          <Bot className="size-5 text-foreground" />
          <span className="font-heading text-base font-semibold text-foreground">Agent 平台</span>
        </div>
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              aria-label="收起侧边栏"
              onClick={toggleCollapsed}
              className="flex size-7 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-card hover:text-foreground"
            >
              <PanelLeftClose className="size-4" />
            </button>
          </TooltipTrigger>
          <TooltipContent side="right">收起侧边栏</TooltipContent>
        </Tooltip>
      </div>
      {NAV.map(({ id, label, icon: Icon }) => {
        const active = id === activeTab
        const enabled = id !== 'settings'
        return (
          <button
            key={id}
            type="button"
            disabled={!enabled}
            aria-current={active ? 'page' : undefined}
            title={enabled ? undefined : '暂未实现'}
            onClick={() => onTabChange(id)}
            className={cn(
              'flex w-full items-center gap-2.5 rounded-full px-3 py-2.5 text-sm',
              active ? 'bg-card font-semibold text-foreground' : 'text-muted-foreground',
              enabled && 'transition-colors hover:text-foreground',
            )}
          >
            <Icon className="size-[18px]" />
            {label}
          </button>
        )
      })}
      <div className="flex-1" />
      {user && <UserRow user={user} onLogout={onLogout} />}
      <div className="px-1 pt-2 pb-1 font-mono text-xs text-neutral-400">agt v0.1 · local</div>
    </aside>
  )
}
