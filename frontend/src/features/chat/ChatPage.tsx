/*
对话页布局(session-persistence spec §8 + 设计稿 Thxck / U3RO2D / IXHHM / aieba):
状态归 useSessionManager,本组件拼装对话列表栏(固定常驻 ↔ 完全收起 ↔ 热区悬浮抽屉)
与对话内容区(顶栏/消息列/输入区)。热区位于内容区左边缘 16px,与外层 GlobalSidebar 隔离。
*/

import { useCallback, useEffect, useRef, useState } from 'react'
import { Bot, Box, CircleAlert, Folder, PanelLeft, X } from 'lucide-react'

import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import {
  canSendInConversation,
  dirBasename,
  filterConversations,
  visibleBackgroundBarTasks,
} from '@/lib/chat-state'
import { agentEditPath, type NavigateFn } from '@/lib/routes'
import { cn } from '@/lib/utils'
import { Composer } from './Composer'
import { ConversationSidebar } from './ConversationSidebar'
import { EmptyState } from './EmptyState'
import { MessageList } from './MessageList'
import { SessionOriginTag } from './SessionOriginTag'
import { SubAgentPanel } from './SubAgentPanel'
import { useSessionManager } from './useSessionManager'

const PINNED_STORAGE_KEY = 'agent.chatSidebarPinned'
const HOTZONE_ENTER_DELAY_MS = 120
const DRAWER_LEAVE_DELAY_MS = 200

function readPinned(): boolean {
  try {
    return window.localStorage.getItem(PINNED_STORAGE_KEY) !== '0'
  } catch {
    return true
  }
}

function writePinned(pinned: boolean) {
  try {
    window.localStorage.setItem(PINNED_STORAGE_KEY, pinned ? '1' : '0')
  } catch {
    // 无存储权限时仅保留内存态
  }
}

export function ChatPage({
  tabActive,
  sessionId,
  onNavigate,
}: {
  tabActive: boolean
  sessionId?: string
  onNavigate: NavigateFn
}) {
  const m = useSessionManager(tabActive, { sessionId, onNavigate })
  const [sidebarPinned, setSidebarPinned] = useState<boolean>(readPinned)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [searchQuery, setSearchQuery] = useState('')
  const [openSubagent, setOpenSubagent] = useState<{ sessionId: string; taskId: string } | null>(null)

  // 悬浮抽屉交互锁定标记(用 ref 避免定时器闭包读到过期状态)
  const drawerRef = useRef<HTMLDivElement | null>(null)
  const pointerInsideRef = useRef(false)
  const searchFocusedRef = useRef(false)
  const filterOpenRef = useRef(false)
  const enterTimerRef = useRef<number | null>(null)
  const leaveTimerRef = useRef<number | null>(null)

  const clearTimers = useCallback(() => {
    if (enterTimerRef.current !== null) {
      window.clearTimeout(enterTimerRef.current)
      enterTimerRef.current = null
    }
    if (leaveTimerRef.current !== null) {
      window.clearTimeout(leaveTimerRef.current)
      leaveTimerRef.current = null
    }
  }, [])

  useEffect(() => clearTimers, [clearTimers])

  const scheduleClose = useCallback(() => {
    if (searchFocusedRef.current || filterOpenRef.current) return
    if (leaveTimerRef.current !== null) window.clearTimeout(leaveTimerRef.current)
    leaveTimerRef.current = window.setTimeout(() => {
      leaveTimerRef.current = null
      if (!pointerInsideRef.current && !searchFocusedRef.current && !filterOpenRef.current) {
        setDrawerOpen(false)
      }
    }, DRAWER_LEAVE_DELAY_MS)
  }, [])

  const handleHotzoneEnter = useCallback(() => {
    pointerInsideRef.current = true
    if (leaveTimerRef.current !== null) {
      window.clearTimeout(leaveTimerRef.current)
      leaveTimerRef.current = null
    }
    if (drawerOpen) return
    if (enterTimerRef.current !== null) window.clearTimeout(enterTimerRef.current)
    enterTimerRef.current = window.setTimeout(() => {
      enterTimerRef.current = null
      setDrawerOpen(true)
    }, HOTZONE_ENTER_DELAY_MS)
  }, [drawerOpen])

  const handleDrawerEnter = useCallback(() => {
    pointerInsideRef.current = true
    clearTimers()
  }, [clearTimers])

  const handleRegionLeave = useCallback(() => {
    pointerInsideRef.current = false
    if (enterTimerRef.current !== null) {
      window.clearTimeout(enterTimerRef.current)
      enterTimerRef.current = null
    }
    scheduleClose()
  }, [scheduleClose])

  const isPointerOverDrawer = () => {
    try {
      return Boolean(drawerRef.current?.matches(':hover'))
    } catch {
      return false
    }
  }

  const handleSearchFocusChange = useCallback(
    (focused: boolean) => {
      searchFocusedRef.current = focused
      if (focused) {
        if (leaveTimerRef.current !== null) {
          window.clearTimeout(leaveTimerRef.current)
          leaveTimerRef.current = null
        }
      } else if (isPointerOverDrawer()) {
        pointerInsideRef.current = true
      } else if (!pointerInsideRef.current) {
        scheduleClose()
      }
    },
    [scheduleClose],
  )

  const handleFilterOpenChange = useCallback(
    (open: boolean) => {
      filterOpenRef.current = open
      if (open) {
        if (leaveTimerRef.current !== null) {
          window.clearTimeout(leaveTimerRef.current)
          leaveTimerRef.current = null
        }
      } else if (isPointerOverDrawer()) {
        // 下拉 Portal 关闭时指针仍停留在抽屉上方:保持展开,避免选完 Agent 后闪收
        pointerInsideRef.current = true
      } else if (!pointerInsideRef.current) {
        scheduleClose()
      }
    },
    [scheduleClose],
  )

  const handleTogglePin = useCallback(() => {
    clearTimers()
    pointerInsideRef.current = false
    searchFocusedRef.current = false
    filterOpenRef.current = false
    setSidebarPinned((prev) => {
      const next = !prev
      writePinned(next)
      return next
    })
    setDrawerOpen(false)
  }, [clearTimers])

  const handleResetFilters = useCallback(() => {
    setSearchQuery('')
    m.onFilterChange('all')
  }, [m])

  const filteredConversations = filterConversations(m.conversations, {
    agentFilter: m.agentFilter,
    searchQuery,
    agentName: m.agentName,
  })

  const active = m.active
  const activeAgent = active ? (m.agents?.find((a) => a.id === active.agentId) ?? null) : null
  const sendCheck = canSendInConversation(active)

  const runningTasks = active?.backgroundTasks.filter((t) => t.status === 'running') ?? []
  const subagentTasks = active?.backgroundTasks.filter((t) => t.tool_name === 'sub_agent') ?? []
  const openSubagentTaskId =
    active && openSubagent && openSubagent.sessionId === active.id ? openSubagent.taskId : null
  const openSubagentKey = (() => {
    if (!openSubagentTaskId) return null
    const found = subagentTasks.find((t) => t.id === openSubagentTaskId)
    return (found && typeof found.meta?.subagent_id === 'string' && found.meta.subagent_id) || openSubagentTaskId
  })()
  const handleOpenSubagent = useCallback(
    (taskId: string) => {
      if (!active) return
      setOpenSubagent({ sessionId: active.id, taskId })
    },
    [active],
  )
  const barTasks = active
    ? visibleBackgroundBarTasks(active.backgroundTasks, active.runStatus, active.phase)
    : []
  const runningSubCount = runningTasks.filter((t) => t.tool_name === 'sub_agent').length
  const runningA2ACount = runningTasks.filter((t) => t.tool_name === 'a2a_call_agent').length

  const statusText =
    active === null
      ? ''
      : active.phase === 'streaming'
        ? runningSubCount > 0
          ? `正在生成 · ${runningSubCount} 个子任务运行中`
          : '正在生成'
        : active.runStatus === 'failed'
          ? '生成失败'
          : active.runStatus === 'cancelled'
            ? '已取消'
            : active.phase === 'interrupted'
              ? '已中断'
              : runningSubCount > 0
                ? `就绪 · ${runningSubCount} 个子任务运行中`
                : runningA2ACount > 0
                  ? `就绪 · ${runningA2ACount} 个 A2A 任务后台运行中`
                  : runningTasks.length > 0
                    ? `就绪 · ${runningTasks.length} 个任务后台运行中`
                    : '就绪'

  const sidebarProps = {
    agents: m.agents,
    agentsError: m.agentsError,
    onRetry: () => void m.onRetry(),
    agentFilter: m.agentFilter,
    onFilterChange: m.onFilterChange,
    searchQuery,
    onSearchChange: setSearchQuery,
    onResetFilters: handleResetFilters,
    conversations: filteredConversations,
    activeId: m.activeId,
    agentName: m.agentName,
    onSelect: m.onSelect,
    onNew: m.onNew,
    onDelete: m.onDelete,
    onTogglePin: handleTogglePin,
  }

  return (
    <div className="relative flex min-w-0 flex-1">
      {sidebarPinned && <ConversationSidebar {...sidebarProps} floating={false} />}

      {/* 收起态左侧 16px 全高 Hover 热区(与外层 GlobalSidebar 隔离,避免误弹) */}
      {!sidebarPinned && (
        <div
          data-testid="chat-sidebar-hotzone"
          aria-hidden="true"
          onPointerEnter={handleHotzoneEnter}
          onPointerLeave={handleRegionLeave}
          className="group/hotzone absolute inset-y-0 left-0 z-20 flex w-4 items-center justify-center"
        >
          {!drawerOpen && (
            <span className="h-11 w-[3px] rounded-full bg-neutral-300/80 transition-colors group-hover/hotzone:bg-neutral-400" />
          )}
        </div>
      )}

      {/* 收起态悬浮抽屉(独立覆盖层,不挤压对话正文) */}
      {!sidebarPinned && drawerOpen && (
        <div
          ref={drawerRef}
          data-testid="chat-sidebar-drawer"
          onPointerEnter={handleDrawerEnter}
          onPointerLeave={handleRegionLeave}
          className="absolute top-3 bottom-3 left-2 z-30"
        >
          <ConversationSidebar
            {...sidebarProps}
            floating
            onSearchFocusChange={handleSearchFocusChange}
            onFilterOpenChange={handleFilterOpenChange}
          />
        </div>
      )}

      <main
        className={cn(
          'relative flex min-w-0 flex-1 flex-col bg-card',
          !sidebarPinned && 'rounded-l-2xl',
        )}
      >
        {/* 顶栏:收起态展开兜底按钮 + 当前对话 Agent 头像/名称/状态 + 运行模式标识 */}
        <header className="flex h-14 shrink-0 items-center justify-between gap-3 border-b px-6">
          <div className="flex min-w-0 items-center gap-3">
            {!sidebarPinned && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    aria-label="展开对话列表"
                    onClick={handleTogglePin}
                    className="flex size-8 shrink-0 items-center justify-center rounded-full border border-border bg-background text-neutral-600 transition-colors hover:border-neutral-300 hover:text-foreground"
                  >
                    <PanelLeft className="size-4" />
                  </button>
                </TooltipTrigger>
                <TooltipContent side="bottom">展开并固定对话列表</TooltipContent>
              </Tooltip>
            )}
            {active ? (
              <>
                <div className="flex size-8 shrink-0 items-center justify-center rounded-full bg-foreground text-card">
                  <Bot className="size-4" />
                </div>
                <span className="truncate text-sm font-medium">{m.agentName(active.agentId)}</span>
                <span className="shrink-0 text-xs text-muted-foreground">{statusText}</span>
              </>
            ) : (
              <span className="text-sm text-muted-foreground">暂无对话</span>
            )}
          </div>
          {active && (
            <div className="flex min-w-0 shrink-0 items-center gap-2">
              {active.trigger === 'a2a' && (
                <SessionOriginTag
                  parentSessionId={active.parentSessionId}
                  parentAgentName={active.parentAgentName}
                  parentSessionTitle={active.parentSessionTitle}
                  parentSessionExists={active.parentSessionExists}
                  onJump={(sid) => void m.onOpenLinkedSession(sid)}
                />
              )}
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
            </div>
          )}
        </header>
        {m.navigationError && (
          <div
            role="alert"
            className="flex items-center justify-between gap-2 border-b bg-destructive/5 px-6 py-2 text-xs text-destructive"
          >
            <span className="flex items-center gap-1.5">
              <CircleAlert className="size-3.5 shrink-0" />
              {m.navigationError}
            </span>
            <button
              type="button"
              aria-label="关闭提示"
              onClick={m.onClearNavigationError}
              className="rounded p-0.5 hover:bg-destructive/10"
            >
              <X className="size-3.5" />
            </button>
          </div>
        )}
        {active && active.entries.length > 0 ? (
          <MessageList
            conversation={active}
            selectedSubagentId={openSubagentTaskId}
            resolveAgentName={m.agentName}
            onOpenSession={(sid) => void m.onOpenLinkedSession(sid)}
            onOpenSubagent={handleOpenSubagent}
          />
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
          runningTasks={barTasks}
          orchestrationTargetCount={activeAgent?.orchestration_targets?.length ?? 0}
          isA2AChild={active?.trigger === 'a2a'}
          models={m.models}
          defaultModel={m.defaultModel}
          visionModel={m.visionModel}
          selectedModel={m.selectedModel}
          modelsError={m.modelsError}
          retiredModelNotice={m.retiredModelNotice}
          onModelChange={m.onModelChange}
          onRetryModels={() => void m.onRetryModels()}
          onCancelTask={m.onCancelTask}
          onOpenSession={(sid) => void m.onOpenLinkedSession(sid)}
          onOpenSubagent={handleOpenSubagent}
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
        {active && openSubagentTaskId && (
          <SubAgentPanel
            key={openSubagentKey ?? openSubagentTaskId}
            taskId={openSubagentTaskId}
            tasks={subagentTasks}
            onSelectTask={handleOpenSubagent}
            onClose={() => setOpenSubagent(null)}
            onCancelTask={m.onCancelTask}
          />
        )}
      </main>
    </div>
  )
}
