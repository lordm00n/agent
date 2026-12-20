/*
Session 来源标签(对齐设计组件 Kth1e 与状态规范 gEpzE 区块 2):
挂载于 A2A 子会话顶栏右侧,支持三态:
1) 默认可点击态:「↩ A2A 来自 <主Agent> · <主会话标题> ↗」
2) Hover / 聚焦态:边框加重为 foreground、底色转 card
3) 原主会话已删除(禁用兜底态):「↩ A2A 来自 <主Agent> · 原主会话已删除」,置灰不可点并附提示文案
*/

import { ArrowUpRight, CornerUpLeft } from 'lucide-react'

import { cn } from '@/lib/utils'

export function SessionOriginTag({
  parentSessionId,
  parentAgentName,
  parentSessionTitle,
  parentSessionExists,
  onJump,
}: {
  parentSessionId?: string | null
  parentAgentName?: string | null
  parentSessionTitle?: string | null
  parentSessionExists?: boolean | null
  onJump: (parentSessionId: string) => void
}) {
  const agentLabel = parentAgentName?.trim() || '主 Agent'
  const canJump = Boolean(parentSessionExists && parentSessionId)
  const label = canJump
    ? `来自 ${agentLabel} · ${parentSessionTitle?.trim() || '主会话'}`
    : `来自 ${agentLabel} · 原主会话已删除`

  return (
    <button
      type="button"
      disabled={!canJump}
      title={canJump ? `点击跳回主会话：${parentSessionTitle || '主会话'}` : '原主会话已删除，无法跳转'}
      onClick={() => {
        if (canJump && parentSessionId) onJump(parentSessionId)
      }}
      className={cn(
        'inline-flex max-w-[360px] shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium transition-colors',
        canJump
          ? 'border-border bg-muted text-foreground hover:border-foreground hover:bg-card focus-visible:border-foreground focus-visible:bg-card focus-visible:outline-none'
          : 'cursor-not-allowed border-border bg-muted/60 text-neutral-400',
      )}
    >
      <CornerUpLeft className={cn('size-3.5 shrink-0', canJump ? 'text-foreground' : 'text-neutral-400')} />
      <span className="shrink-0 rounded-full bg-foreground px-1.5 py-0.5 text-[10px] font-semibold text-card">
        A2A
      </span>
      <span className="truncate">{label}</span>
      {canJump && <ArrowUpRight className="size-3.5 shrink-0 text-neutral-600" />}
    </button>
  )
}
