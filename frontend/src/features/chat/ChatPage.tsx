/*
对话页布局(session-persistence spec §8):状态全部归 useSessionManager,本组件只拼
三区布局与渲染 —— 全站侧边栏(外层)+ 会话列表栏 + 对话区(顶栏/消息列/输入区)。
*/

import { Bot, Box, Folder } from 'lucide-react'

import { canSendInConversation, dirBasename } from '@/lib/chat-state'
import { agentEditPath } from '@/lib/routes'
import { Composer } from './Composer'
import { ConversationSidebar } from './ConversationSidebar'
import { EmptyState } from './EmptyState'
import { MessageList } from './MessageList'
import { useSessionManager } from './useSessionManager'

export function ChatPage({
  tabActive,
  onNavigate,
}: {
  tabActive: boolean
  onNavigate: (path: string) => void
}) {
  const m = useSessionManager(tabActive)
  const active = m.active
  const activeAgent = active ? (m.agents?.find((a) => a.id === active.agentId) ?? null) : null
  const sendCheck = canSendInConversation(active)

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
        {/* 顶栏:当前对话 Agent 头像/名称/状态 + 运行模式标识 */}
        <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b px-6">
          {active ? (
            <>
              <div className="flex min-w-0 items-center gap-3">
                <div className="flex size-8 shrink-0 items-center justify-center rounded-full bg-foreground text-card">
                  <Bot className="size-4" />
                </div>
                <span className="truncate text-sm font-medium">{m.agentName(active.agentId)}</span>
                <span className="shrink-0 text-xs text-muted-foreground">{statusText}</span>
              </div>
              <span
                className="inline-flex max-w-[280px] shrink-0 items-center gap-1.5 rounded-full bg-muted px-3 py-1 text-xs text-neutral-600"
                title={
                  active.mode === 'local'
                    ? (active.workspaceDir ?? '未选择本地项目目录')
                    : 'Sandbox 运行模式'
                }
              >
                {active.mode === 'local' ? (
                  <>
                    <Folder className="size-3.5 shrink-0" />
                    <span className="truncate">
                      Local · {active.workspaceDir ? dirBasename(active.workspaceDir) : '未选目录'}
                    </span>
                  </>
                ) : (
                  <>
                    <Box className="size-3.5 shrink-0" />
                    <span>Sandbox</span>
                  </>
                )}
              </span>
            </>
          ) : (
            <span className="text-sm text-muted-foreground">暂无对话</span>
          )}
        </header>
        {active && active.entries.length > 0 ? (
          <MessageList conversation={active} />
        ) : active ? (
          <EmptyState
            agentName={m.agentName(active.agentId)}
            canSend={sendCheck.ok}
            disabledReason={sendCheck.reason}
            onSend={m.onSend}
          />
        ) : (
          <div className="flex-1" />
        )}
        <Composer
          agentName={active ? m.agentName(active.agentId) : 'Agent'}
          streaming={active?.phase === 'streaming'}
          stopping={active ? Boolean(m.stoppingIds[active.id]) : false}
          isDraft={active?.isDraft ?? true}
          mode={active?.mode ?? 'sandbox'}
          workspaceDir={active?.workspaceDir ?? null}
          agentLocalDirs={activeAgent?.local_dirs ?? []}
          canSend={sendCheck.ok}
          sendDisabledReason={sendCheck.reason}
          runningTasks={active?.backgroundTasks.filter((t) => t.status === 'running') ?? []}
          onCancelTask={m.onCancelTask}
          onModeChange={(nextMode) =>
            m.onDraftEnvChange(nextMode, nextMode === 'local' ? (active?.workspaceDir ?? null) : null)
          }
          onWorkspaceDirChange={(dir) => m.onDraftEnvChange('local', dir)}
          onEditAgent={() => {
            if (active) onNavigate(agentEditPath(active.agentId))
          }}
          onSend={m.onSend}
          onStop={m.onStop}
        />
      </main>
    </>
  )
}
