/*
输入区:多行自适应 Textarea,Enter 发送、Shift+Enter 换行;底部左区为模型选择器 + 快捷键提示,
右区为发送/停止主 CTA。下方运行环境栏:草稿态可切换 Sandbox / Local 与选择本地目录(弹窗列
Agent 的 local_dirs,为空时提供跳转编辑 Agent 入口);落库后切换为只读标识。
*/

import { useRef, useState } from 'react'
import { ArrowUp, Box, Check, Folder, Keyboard, LoaderCircle, Square } from 'lucide-react'
import { Dialog as DialogPrimitive } from 'radix-ui'

import { BackgroundTasksBar } from './BackgroundTasksBar'
import { ModelSelector } from './ModelSelector'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { dirBasename } from '@/lib/chat-state'
import type { BackgroundTask, ModelOption, SessionMode } from '@/lib/types'
import { cn } from '@/lib/utils'

export function Composer({
  agentName,
  streaming,
  stopping = false,
  isDraft,
  mode,
  workspaceDir,
  agentLocalDirs,
  canSend,
  sendDisabledReason,
  runningTasks,
  orchestrationTargetCount = 0,
  isA2AChild = false,
  models = null,
  defaultModel = null,
  selectedModel = null,
  modelsError = null,
  retiredModelNotice = null,
  onModelChange,
  onRetryModels,
  onCancelTask,
  onOpenSession,
  onOpenSubagent,
  onModeChange,
  onWorkspaceDirChange,
  onEditAgent,
  onSend,
  onStop,
}: {
  agentName: string
  streaming: boolean
  stopping?: boolean
  isDraft: boolean
  mode: SessionMode
  workspaceDir: string | null
  agentLocalDirs: string[]
  canSend: boolean
  sendDisabledReason?: string
  runningTasks: BackgroundTask[]
  orchestrationTargetCount?: number
  isA2AChild?: boolean
  models?: ModelOption[] | null
  defaultModel?: string | null
  selectedModel?: string | null
  modelsError?: string | null
  retiredModelNotice?: string | null
  onModelChange?: (modelId: string) => void
  onRetryModels?: () => void
  onCancelTask: (taskId: string) => Promise<void>
  onOpenSession?: (sessionId: string) => void
  onOpenSubagent?: (taskId: string) => void
  onModeChange: (mode: SessionMode) => void
  onWorkspaceDirChange: (dir: string) => void
  onEditAgent: () => void
  onSend: (text: string) => void
  onStop: () => void
}) {
  const [text, setText] = useState('')
  const [dirDialogOpen, setDirDialogOpen] = useState(false)
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  // 多行自适应:每次输入重算高度,封顶 160px
  const resize = () => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`
  }

  const send = () => {
    const content = text.trim()
    if (!content || streaming || !canSend) return
    onSend(content)
    setText('')
    requestAnimationFrame(resize)
  }

  return (
    <div className="mx-auto w-full max-w-[768px] space-y-2 px-6 pt-3 pb-5">
      <BackgroundTasksBar
        tasks={runningTasks}
        parentStreaming={streaming}
        onCancelTask={onCancelTask}
        onOpenSession={onOpenSession}
        onOpenSubagent={onOpenSubagent}
      />
      <div className="flex flex-col gap-2.5 rounded-[16px] border border-neutral-300 bg-card px-3.5 py-3">
        <Textarea
          ref={textareaRef}
          value={text}
          rows={1}
          placeholder={isA2AChild ? `可直接在此向「${agentName}」继续追问…` : `给${agentName}发送消息…`}
          className="max-h-40 min-h-[24px] w-full resize-none rounded-none border-0 bg-transparent px-0.5 py-0.5 shadow-none focus-visible:ring-0"
          onChange={(e) => {
            setText(e.target.value)
            resize()
          }}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault()
              send()
            }
          }}
        />
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex min-w-0 flex-wrap items-center gap-2.5">
            {onModelChange && (
              <ModelSelector
                models={models}
                defaultModel={defaultModel}
                selectedModel={selectedModel}
                disabled={streaming}
                error={modelsError}
                retiredNotice={retiredModelNotice}
                onSelect={onModelChange}
                onRetry={onRetryModels ?? (() => {})}
              />
            )}
            <span aria-hidden="true" className="hidden h-3.5 w-px bg-border sm:inline-block" />
            <span className="hidden items-center gap-1.5 text-xs text-muted-foreground/70 sm:inline-flex">
              <Keyboard className="size-3.5 text-neutral-400" />
              Enter 发送 · Shift+Enter 换行
            </span>
          </div>
          {streaming ? (
            <Button
              type="button"
              aria-label={stopping ? '正在停止' : '停止生成'}
              disabled={stopping}
              className="h-8 gap-1.5 rounded-full px-3.5 text-[13px] font-medium"
              onClick={onStop}
            >
              {stopping ? (
                <LoaderCircle className="size-3.5 animate-spin" />
              ) : (
                <Square className="size-3 fill-current" />
              )}
              停止
            </Button>
          ) : (
            <Button
              type="button"
              aria-label="发送"
              title={!canSend ? sendDisabledReason : undefined}
              className="h-8 gap-1.5 rounded-full px-3.5 text-[13px] font-medium"
              disabled={!text.trim() || !canSend}
              onClick={send}
            >
              <ArrowUp className="size-3.5" />
              发送
            </Button>
          )}
        </div>
      </div>

      {/* Composer 下方运行环境栏 */}
      <div className="mt-2 flex flex-wrap items-center justify-between gap-2 px-1">
        <div className="flex flex-wrap items-center gap-2">
          {isDraft ? (
            <>
              <div
                role="radiogroup"
                aria-label="运行模式"
                className="inline-flex items-center rounded-full bg-muted p-0.5 text-xs"
              >
                <button
                  type="button"
                  role="radio"
                  aria-checked={mode === 'sandbox'}
                  onClick={() => onModeChange('sandbox')}
                  className={cn(
                    'inline-flex items-center gap-1 rounded-full px-2.5 py-1 transition-colors',
                    mode === 'sandbox'
                      ? 'bg-card font-medium text-foreground shadow-xs'
                      : 'text-muted-foreground hover:text-foreground',
                  )}
                >
                  <Box className="size-3.5" />
                  Sandbox
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={mode === 'local'}
                  onClick={() => onModeChange('local')}
                  className={cn(
                    'inline-flex items-center gap-1 rounded-full px-2.5 py-1 transition-colors',
                    mode === 'local'
                      ? 'bg-card font-medium text-foreground shadow-xs'
                      : 'text-muted-foreground hover:text-foreground',
                  )}
                >
                  <Folder className="size-3.5" />
                  Local
                </button>
              </div>

              {mode === 'local' && (
                <button
                  type="button"
                  onClick={() => setDirDialogOpen(true)}
                  title={workspaceDir ?? '选择本地项目目录'}
                  className={cn(
                    'inline-flex max-w-[260px] items-center gap-1.5 rounded-full border px-3 py-1 text-xs transition-colors hover:bg-muted',
                    workspaceDir
                      ? 'border-border bg-card text-foreground'
                      : 'border-dashed border-neutral-400 bg-card text-muted-foreground',
                  )}
                >
                  <Folder className="size-3.5 shrink-0" />
                  <span className="truncate">
                    {workspaceDir ? dirBasename(workspaceDir) : '选择项目目录…'}
                  </span>
                </button>
              )}

              {!canSend && sendDisabledReason && (
                <span role="status" className="text-xs text-amber-600">
                  {sendDisabledReason}
                </span>
              )}
            </>
          ) : (
            <span
              className="inline-flex max-w-[440px] items-center gap-1.5 rounded-full bg-muted px-3 py-1 text-xs text-neutral-600"
              title={mode === 'local' && workspaceDir ? workspaceDir : 'Sandbox 运行模式(已锁定)'}
            >
              {mode === 'local' ? (
                <>
                  <Folder className="size-3.5 shrink-0" />
                  <span className="truncate">
                    Local · {workspaceDir ? dirBasename(workspaceDir) : '未知目录'}
                  </span>
                </>
              ) : (
                <>
                  <Box className="size-3.5 shrink-0" />
                  <span className="truncate">
                    {isA2AChild
                      ? 'Sandbox · 由 A2A 编排创建的子会话'
                      : orchestrationTargetCount > 0
                        ? `Sandbox · 已启用 A2A Agent Orchestrator（${orchestrationTargetCount} 个可编排 Agent）`
                        : 'Sandbox'}
                  </span>
                </>
              )}
            </span>
          )}
        </div>

        <span className="text-xs text-muted-foreground/60">
          {isDraft ? '发送首条消息后锁定运行模式' : '会话已落库 · 运行模式不可变更'}
        </span>
      </div>

      {/* Local 目录选择弹窗(列出当前 Agent 已配置的 local_dirs) */}
      <DialogPrimitive.Root open={dirDialogOpen} onOpenChange={setDirDialogOpen}>
        <DialogPrimitive.Portal>
          <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/40" />
          <DialogPrimitive.Content className="fixed top-1/2 left-1/2 z-50 w-[460px] max-w-[92vw] -translate-x-1/2 -translate-y-1/2 rounded-xl border bg-card p-6 shadow-lg">
            <DialogPrimitive.Title className="font-heading text-lg font-medium">
              选择本地项目目录
            </DialogPrimitive.Title>
            <DialogPrimitive.Description className="mt-1 text-xs text-muted-foreground">
              仅可从「{agentName}」已关联的本机目录中选择；会话发送首条消息后目录即锁定。
            </DialogPrimitive.Description>

            <div className="mt-4">
              {agentLocalDirs.length === 0 ? (
                <div className="flex flex-col items-center gap-3 rounded-xl border border-dashed px-4 py-6 text-center">
                  <Folder className="size-6 text-muted-foreground" />
                  <div>
                    <p className="text-sm font-medium text-foreground">当前 Agent 尚未配置本地项目目录</p>
                    <p className="mt-1 text-xs text-muted-foreground">
                      请先在 Agent 配置页的「Local 配置」中添加至少一个本机项目目录
                    </p>
                  </div>
                  <Button
                    type="button"
                    className="rounded-full"
                    onClick={() => {
                      setDirDialogOpen(false)
                      onEditAgent()
                    }}
                  >
                    前往编辑 Agent
                  </Button>
                </div>
              ) : (
                <div className="max-h-64 divide-y overflow-y-auto rounded-xl border">
                  {agentLocalDirs.map((dir) => {
                    const selected = dir === workspaceDir
                    return (
                      <button
                        key={dir}
                        type="button"
                        onClick={() => {
                          onWorkspaceDirChange(dir)
                          setDirDialogOpen(false)
                        }}
                        className={cn(
                          'flex w-full items-center gap-3 px-4 py-3 text-left transition-colors hover:bg-muted',
                          selected && 'bg-muted/70',
                        )}
                      >
                        <Folder className="size-4 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 flex-1">
                          <span className="block truncate text-sm font-medium text-foreground">
                            {dirBasename(dir)}
                          </span>
                          <span className="block truncate font-mono text-xs text-muted-foreground" title={dir}>
                            {dir}
                          </span>
                        </span>
                        {selected && <Check className="size-4 shrink-0 text-foreground" />}
                      </button>
                    )
                  })}
                </div>
              )}
            </div>

            <div className="mt-5 flex justify-end gap-2">
              {agentLocalDirs.length > 0 && (
                <Button
                  type="button"
                  variant="outline"
                  className="rounded-full"
                  onClick={() => {
                    setDirDialogOpen(false)
                    onEditAgent()
                  }}
                >
                  管理目录
                </Button>
              )}
              <DialogPrimitive.Close asChild>
                <Button type="button" variant="outline" className="rounded-full">
                  关闭
                </Button>
              </DialogPrimitive.Close>
            </div>
          </DialogPrimitive.Content>
        </DialogPrimitive.Portal>
      </DialogPrimitive.Root>
    </div>
  )
}
