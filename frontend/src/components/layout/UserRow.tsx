/*
侧边栏用户区(设计稿组件 I4oHD + Hover A Zv67l + 收起态 Thxck):
展开态默认显示头像(首字母)+ 用户名,hover 时行变白底描边、右侧浮现红色「退出登录」;
收起态仅展示 28px 黑色圆形头像,hover 展示右侧深色 Tooltip,点击可退出登录。
*/

import { LogOut } from 'lucide-react'

import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { User } from '@/lib/types'

export function UserRow({
  user,
  onLogout,
  collapsed = false,
}: {
  user: User
  onLogout: () => void
  collapsed?: boolean
}) {
  const initial = user.username.slice(0, 1).toUpperCase()

  if (collapsed) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            onClick={onLogout}
            aria-label={`${user.username}，退出登录`}
            className="flex size-7 shrink-0 items-center justify-center rounded-full bg-primary font-heading text-xs font-semibold text-primary-foreground transition-opacity hover:opacity-85"
          >
            {initial}
          </button>
        </TooltipTrigger>
        <TooltipContent side="right">{user.username} · 点击退出登录</TooltipContent>
      </Tooltip>
    )
  }

  return (
    <div className="group flex w-full items-center gap-2.5 rounded-full border border-transparent px-2 py-2 transition-colors hover:border-border hover:bg-card">
      <div className="flex size-7 shrink-0 items-center justify-center rounded-full bg-primary font-heading text-xs font-semibold text-primary-foreground">
        {initial}
      </div>
      <span className="truncate text-sm font-medium text-foreground">{user.username}</span>
      <button
        type="button"
        onClick={onLogout}
        className="ml-auto hidden shrink-0 items-center gap-1.5 text-[13px] font-medium text-destructive group-hover:flex"
      >
        <LogOut className="size-4" />
        退出登录
      </button>
    </div>
  )
}