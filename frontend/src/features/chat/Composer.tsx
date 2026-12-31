/*
输入区:多行自适应 Textarea,Enter 发送、Shift+Enter 换行;底部左区为模型选择器 + 快捷键提示,
右区为发送/停止主 CTA。下方运行环境栏:草稿态可切换 Sandbox / Local 与选择本地目录(弹窗列
Agent 的 local_dirs,为空时提供跳转编辑 Agent 入口);落库后切换为只读标识。
*/

import { useEffect, useRef, useState } from 'react'
import {
  ArrowUp,
  Box,
  Check,
  CircleAlert,
  Folder,
  ImagePlus,
  Info,
  Keyboard,
  LoaderCircle,
  Square,
  X,
} from 'lucide-react'
import { Dialog as DialogPrimitive } from 'radix-ui'

import { BackgroundTasksBar } from './BackgroundTasksBar'
import { ModelSelector } from './ModelSelector'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { uploadImageAttachment } from '@/lib/api'
import { dirBasename, modelSupportsImage } from '@/lib/chat-state'
import type { BackgroundTask, ImageAttachment, ModelOption, SessionMode } from '@/lib/types'
import { cn } from '@/lib/utils'

const MAX_IMAGES = 8
const MAX_IMAGE_BYTES = 10 * 1024 * 1024
const ACCEPTED_MIME = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif'])
const ACCEPTED_EXT = /\.(png|jpe?g|webp|gif)$/i

interface PendingImage {
  localId: string
  file: File
  previewUrl: string
  status: 'uploading' | 'ready' | 'error'
  attachment?: ImageAttachment
  error?: string
  controller?: AbortController
}

function isSupportedImageFile(file: File): boolean {
  if (file.type) return ACCEPTED_MIME.has(file.type.toLowerCase())
  return ACCEPTED_EXT.test(file.name)
}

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
  visionModel = null,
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
  visionModel?: string | null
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
  onSend: (text: string, attachments?: ImageAttachment[]) => void
  onStop: () => void
}) {
  const [text, setText] = useState('')
  const [dirDialogOpen, setDirDialogOpen] = useState(false)
  const [pendingImages, setPendingImages] = useState<PendingImage[]>([])
  const [uploadNotice, setUploadNotice] = useState<string | null>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  const pendingRef = useRef<PendingImage[]>(pendingImages)

  useEffect(() => {
    pendingRef.current = pendingImages
  }, [pendingImages])

  useEffect(() => {
    return () => {
      for (const item of pendingRef.current) {
        item.controller?.abort()
      }
    }
  }, [])

  // 多行自适应:每次输入重算高度,封顶 160px
  const resize = () => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`
  }

  const startUpload = (localId: string, file: File, previewUrl: string) => {
    const controller = new AbortController()
    setPendingImages((prev) =>
      prev.map((item) =>
        item.localId === localId
          ? { ...item, status: 'uploading', error: undefined, controller }
          : item,
      ),
    )
    void uploadImageAttachment(file, { signal: controller.signal })
      .then((uploaded) => {
        setPendingImages((prev) =>
          prev.map((item) =>
            item.localId === localId
              ? {
                  ...item,
                  status: 'ready',
                  error: undefined,
                  controller: undefined,
                  attachment: { ...uploaded, localPreviewUrl: previewUrl },
                }
              : item,
          ),
        )
      })
      .catch((err: unknown) => {
        if (err instanceof Error && err.name === 'AbortError') return
        const msg = err instanceof Error ? err.message : '图片上传失败，请重试'
        setPendingImages((prev) =>
          prev.map((item) =>
            item.localId === localId
              ? { ...item, status: 'error', error: msg, controller: undefined }
              : item,
          ),
        )
        setUploadNotice(msg)
      })
  }

  const addFiles = (files: File[]) => {
    if (!files.length) return
    const errors: string[] = []
    const accepted: PendingImage[] = []
    let slotsLeft = MAX_IMAGES - pendingRef.current.length

    for (const file of files) {
      if (!isSupportedImageFile(file)) {
        errors.push(`不支持「${file.name || '文件'}」：仅支持 PNG、JPEG、WebP 或 GIF 图片`)
        continue
      }
      if (file.size > MAX_IMAGE_BYTES) {
        errors.push(`「${file.name || '图片'}」不可超过 10MB`)
        continue
      }
      if (slotsLeft <= 0) {
        errors.push(`单条消息最多附加 ${MAX_IMAGES} 张图片，超出部分未添加`)
        break
      }
      slotsLeft--
      accepted.push({
        localId: crypto.randomUUID(),
        file,
        previewUrl: URL.createObjectURL(file),
        status: 'uploading',
      })
    }

    setUploadNotice(errors.length > 0 ? errors[0] : null)
    if (!accepted.length) return

    setPendingImages((prev) => [...prev, ...accepted])
    for (const item of accepted) {
      startUpload(item.localId, item.file, item.previewUrl)
    }
  }

  const removeImage = (localId: string) => {
    const target = pendingRef.current.find((item) => item.localId === localId)
    target?.controller?.abort()
    if (target?.previewUrl) URL.revokeObjectURL(target.previewUrl)
    setPendingImages((prev) => prev.filter((item) => item.localId !== localId))
  }

  const retryImage = (localId: string) => {
    const target = pendingRef.current.find((item) => item.localId === localId)
    if (!target) return
    setUploadNotice(null)
    startUpload(target.localId, target.file, target.previewUrl)
  }

  const hasUploading = pendingImages.some((p) => p.status === 'uploading')
  const failedImages = pendingImages.filter((p) => p.status === 'error')
  const readyAttachments = pendingImages
    .filter((p) => p.status === 'ready' && p.attachment)
    .map((p) => p.attachment!)

  const activeModelId = selectedModel ?? defaultModel
  const activeModelOption = models?.find((m) => m.id === activeModelId) ?? null
  const showTextOnlyHint =
    pendingImages.length > 0 && activeModelOption !== null && !modelSupportsImage(activeModelOption)

  const canSubmit =
    !streaming &&
    canSend &&
    !hasUploading &&
    failedImages.length === 0 &&
    (Boolean(text.trim()) || readyAttachments.length > 0)

  const send = () => {
    const content = text.trim()
    if (!canSubmit) return
    onSend(content, readyAttachments.length > 0 ? readyAttachments : undefined)
    setText('')
    setPendingImages([])
    setUploadNotice(null)
    requestAnimationFrame(resize)
  }

  const handlePaste = (e: React.ClipboardEvent) => {
    const items = Array.from(e.clipboardData?.items ?? [])
    const files: File[] = []
    for (const item of items) {
      if (item.kind === 'file') {
        const f = item.getAsFile()
        if (f) files.push(f)
      }
    }
    if (files.length === 0 && e.clipboardData?.files?.length) {
      files.push(...Array.from(e.clipboardData.files))
    }
    if (files.length > 0) {
      e.preventDefault()
      addFiles(files)
    }
  }

  const sendDisabledTitle = !canSend
    ? sendDisabledReason
    : hasUploading
      ? '图片上传中，请稍候'
      : failedImages.length > 0
        ? '请先重试或移除上传失败的图片'
        : undefined

  return (
    <div className="mx-auto w-full max-w-[768px] space-y-2 px-6 pt-3 pb-5">
      <BackgroundTasksBar
        tasks={runningTasks}
        parentStreaming={streaming}
        onCancelTask={onCancelTask}
        onOpenSession={onOpenSession}
        onOpenSubagent={onOpenSubagent}
      />
      <div
        className="flex flex-col gap-2.5 rounded-[16px] border border-neutral-300 bg-card px-3.5 py-3"
        onPaste={handlePaste}
      >
        <input
          ref={fileInputRef}
          type="file"
          accept="image/png,image/jpeg,image/webp,image/gif"
          multiple
          className="hidden"
          onChange={(e) => {
            const picked = Array.from(e.target.files ?? [])
            if (picked.length > 0) addFiles(picked)
            e.target.value = ''
          }}
        />

        {/* 已粘贴/选图预览条(对齐设计稿 64x64 缩略图、上传中进度条、失败红框重试卡与计数) */}
        {pendingImages.length > 0 && (
          <div className="space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                {pendingImages
                  .filter((item) => item.status !== 'error')
                  .map((item) => {
                    const isGif =
                      item.file.type === 'image/gif' ||
                      item.attachment?.media_type === 'image/gif' ||
                      /\.gif$/i.test(item.file.name)
                    return (
                      <div
                        key={item.localId}
                        className="relative size-16 overflow-hidden rounded-[10px] border border-border bg-muted/50"
                      >
                        {item.status === 'uploading' ? (
                          <>
                            <div className="flex size-full flex-col items-center justify-center gap-1 bg-muted/70">
                              <LoaderCircle className="size-4 animate-spin text-neutral-600" />
                              <span className="text-[10px] text-neutral-600">上传中</span>
                            </div>
                            <div className="absolute right-0 bottom-0 left-0 h-1 bg-border">
                              <div className="h-full w-2/3 animate-pulse bg-foreground" />
                            </div>
                          </>
                        ) : (
                          <>
                            <img
                              src={item.previewUrl}
                              alt={item.file.name || '待发送图片'}
                              className="size-full object-cover"
                            />
                            {isGif && (
                              <span className="absolute bottom-1 left-1 rounded bg-foreground px-1 py-0.5 font-mono text-[9px] leading-none font-semibold text-card">
                                GIF
                              </span>
                            )}
                          </>
                        )}
                        <button
                          type="button"
                          aria-label={`移除 ${item.file.name || '图片'}`}
                          onClick={() => removeImage(item.localId)}
                          className="absolute top-1 right-1 flex size-4 items-center justify-center rounded-full bg-foreground text-card hover:opacity-90"
                        >
                          <X className="size-2.5" />
                        </button>
                      </div>
                    )
                  })}
                {pendingImages.length < MAX_IMAGES && (
                  <button
                    type="button"
                    aria-label="继续添加图片"
                    onClick={() => fileInputRef.current?.click()}
                    className="flex size-16 flex-col items-center justify-center gap-0.5 rounded-[10px] border border-dashed border-neutral-300 bg-card text-muted-foreground transition-colors hover:border-foreground hover:text-foreground"
                  >
                    <ImagePlus className="size-4 text-neutral-600" />
                    <span className="text-[11px]">添加</span>
                  </button>
                )}
              </div>
              <span
                className={cn(
                  'font-mono text-[11px]',
                  pendingImages.length >= MAX_IMAGES ? 'text-destructive' : 'text-muted-foreground',
                )}
              >
                {pendingImages.length} / {MAX_IMAGES} · PNG/JPG/WebP/GIF
              </span>
            </div>

            {failedImages.length > 0 && (
              <div className="space-y-1.5">
                {failedImages.map((item) => (
                  <div
                    key={item.localId}
                    role="alert"
                    className="flex items-center gap-2 rounded-[8px] border border-destructive bg-card px-2.5 py-1.5 text-xs"
                  >
                    <CircleAlert className="size-3.5 shrink-0 text-destructive" />
                    <span className="min-w-0 flex-1 truncate text-destructive">
                      {item.file.name || '图片'} 上传失败{item.error ? `：${item.error}` : ''}
                    </span>
                    <button
                      type="button"
                      onClick={() => retryImage(item.localId)}
                      className="shrink-0 rounded-full border border-neutral-300 bg-muted px-2.5 py-0.5 text-[11px] font-medium text-foreground hover:bg-neutral-200"
                    >
                      重试
                    </button>
                    <button
                      type="button"
                      aria-label={`移除失败图片 ${item.file.name || ''}`}
                      onClick={() => removeImage(item.localId)}
                      className="shrink-0 rounded-full p-0.5 text-muted-foreground hover:text-foreground"
                    >
                      <X className="size-3.5" />
                    </button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* 格式/大小/数量/503 内联错误提示(无静默失败) */}
        {uploadNotice && failedImages.length === 0 && (
          <div role="alert" className="flex items-center justify-between gap-2 text-xs text-destructive">
            <span className="flex items-center gap-1.5">
              <CircleAlert className="size-3.5 shrink-0" />
              {uploadNotice}
            </span>
            <button
              type="button"
              aria-label="关闭图片提示"
              onClick={() => setUploadNotice(null)}
              className="rounded p-0.5 hover:bg-destructive/10"
            >
              <X className="size-3" />
            </button>
          </div>
        )}

        {/* 纯文本模型带图轻提示 */}
        {showTextOnlyHint && (
          <div
            role="status"
            className="inline-flex w-fit items-center gap-1.5 rounded-[6px] border border-border bg-muted/60 px-2 py-1 text-[11px] text-neutral-600"
          >
            <Info className="size-3 shrink-0 text-neutral-600" />
            <span>
              {visionModel
                ? '纯文本模型将经 view_image 识图'
                : '当前纯文本模型未配置视觉兜底，请切换带识图图标的模型'}
            </span>
          </div>
        )}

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
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <button
              type="button"
              aria-label="添加图片"
              title="粘贴或选择图片（PNG/JPG/WebP/GIF，最多 8 张，单张 ≤ 10MB）"
              disabled={streaming || pendingImages.length >= MAX_IMAGES}
              onClick={() => fileInputRef.current?.click()}
              className="flex size-[30px] shrink-0 items-center justify-center rounded-full border border-border bg-muted/60 text-neutral-600 transition-colors hover:border-neutral-300 hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
            >
              <ImagePlus className="size-3.5" />
            </button>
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
              ⌘V 粘贴图片 · Enter 发送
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
              title={sendDisabledTitle}
              variant={hasUploading ? 'outline' : 'default'}
              className="h-8 gap-1.5 rounded-full px-3.5 text-[13px] font-medium"
              disabled={!canSubmit}
              onClick={send}
            >
              {hasUploading ? (
                <>
                  <LoaderCircle className="size-3.5 animate-spin" />
                  上传中…
                </>
              ) : (
                <>
                  <ArrowUp className="size-3.5" />
                  发送
                </>
              )}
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
