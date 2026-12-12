/*
全站侧边栏(设计稿源节点 nwEi6,与 Agents 各页同构):surface-soft 底、
Logo 行、pill 导航(对话 / Agents / 设置)、版本文案。激活 Tab 白底 pill,
其余灰字;对话/Agents 两个 Tab 可切换,设置页暂未实现 —— 保留视觉与激活态语义不做跳转。
*/

import { Bot, MessageSquare, Settings, Sparkles } from 'lucide-react'

import { cn } from '@/lib/utils'
import type { User } from '@/lib/types'

import { UserRow } from './UserRow'

export type SidebarTab = 'chat' | 'agents' | 'skills' | 'settings'

const NAV: { id: SidebarTab; label: string; icon: typeof Bot }[] = [
  { id: 'chat', label: '对话', icon: MessageSquare },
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
  return (
    <aside className="flex h-full w-[240px] shrink-0 flex-col gap-3 bg-background px-4 py-5">
      <div className="flex items-center gap-2 px-1 pt-1 pb-2">
        <Bot className="size-5 text-foreground" />
        <span className="font-heading text-base font-semibold text-foreground">Agent 平台</span>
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
