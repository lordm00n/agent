/*
对话页布局(session-persistence spec §8):状态全部归 useSessionManager,本组件只拼
三区布局与渲染 —— 全站侧边栏(外层)+ 会话列表栏 + 对话区(顶栏/消息列/输入区)。
*/

import { Bot } from 'lucide-react'

import { Composer } from './Composer'
import { ConversationSidebar } from './ConversationSidebar'
import { EmptyState } from './EmptyState'
import { MessageList } from './MessageList'
import { useSessionManager } from './useSessionManager'

export function ChatPage({ tabActive }: { tabActive: boolean }) {
  const m = useSessionManager(tabActive)
  const active = m.active

  const statusText =
    active === null
      ? ''
      : active.phase === 'streaming'
        ? '正在生成'
        : active.runStatus === 'failed'
          ? '生成失败'
          : active.runStatus === 'cancelled'
            ? '已取消'
            : active.phase === 'interrupted'
              ? '已中断'
              : '就绪'

  return (
    <>
      <ConversationSidebar
        agents={m.agents}
        agentsError={m.agentsError}
        onRetry={() => void m.onRetry()}
        agentFilter={m.agentFilter}
        onFilterChange={m.onFilterChange}
        conversations={m.conversations}
        activeId={m.activeId}
        agentName={m.agentName}
        onSelect={m.onSelect}
        onNew={m.onNew}
        onDelete={m.onDelete}
      />
      <main className="flex min-w-0 flex-1 flex-col bg-card">
        {/* 顶栏:当前对话 Agent 头像/名称/状态 */}
        <header className="flex h-14 shrink-0 items-center gap-3 border-b px-6">
          {active ? (
            <>
              <div className="flex size-8 items-center justify-center rounded-full bg-foreground text-card">
                <Bot className="size-4" />
              </div>
              <span className="text-sm font-medium">{m.agentName(active.agentId)}</span>
              <span className="text-xs text-muted-foreground">{statusText}</span>
            </>
          ) : (
            <span className="text-sm text-muted-foreground">暂无对话</span>
          )}
        </header>
        {active && active.entries.length > 0 ? (
          <MessageList conversation={active} />
        ) : active ? (
          <EmptyState agentName={m.agentName(active.agentId)} onSend={m.onSend} />
        ) : (
          <div className="flex-1" />
        )}
        <Composer
          agentName={active ? m.agentName(active.agentId) : 'Agent'}
          streaming={active?.phase === 'streaming'}
          onSend={m.onSend}
          onStop={m.onStop}
        />
      </main>
    </>
  )
}
