/*
图片附件渲染组件(对齐设计稿:对话页 · 图片粘贴与多模态消息 + 图片粘贴与多模态消息交互规范):
- AuthImage:通过 Bearer JWT 拉取 /api/v1/attachments/{id} 转 ObjectURL 并缓存,失败可一键重试(无静默失败)
- ImageLightbox:Radix Dialog 大图灯箱,支持多图左右切换与 Esc 关闭
- UserMessageAttachments:用户消息图片排布(单图大卡 / 2-3 图单行 / 4 图 2×2 / >4 图末格 +N)
- ViewImageGallery:view_image 工具卡片展开态入参摘要 + 关键帧/静态图画廊
*/

import { useEffect, useState } from 'react'
import {
  ChevronLeft,
  ChevronRight,
  CircleAlert,
  Eye,
  LoaderCircle,
  Maximize2,
  RefreshCw,
  X,
} from 'lucide-react'
import { Dialog as DialogPrimitive } from 'radix-ui'

import { fetchAttachmentObjectUrl } from '@/lib/api'
import { parseViewImageResult } from '@/lib/chat-state'
import type { ImageAttachment } from '@/lib/types'
import { cn } from '@/lib/utils'

function formatBytes(bytes?: number): string {
  if (!bytes || bytes <= 0) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function formatMediaTag(mediaType: string): string {
  if (mediaType === 'image/gif') return 'GIF'
  if (mediaType === 'image/jpeg') return 'JPEG'
  if (mediaType === 'image/webp') return 'WebP'
  if (mediaType === 'image/png') return 'PNG'
  return mediaType.replace(/^image\//, '').toUpperCase()
}

export function AuthImage({
  attachment,
  alt,
  className,
}: {
  attachment: ImageAttachment
  alt: string
  className?: string
}) {
  const [attempt, setAttempt] = useState(0)
  const [loaded, setLoaded] = useState<{ key: string; url?: string; error?: boolean } | null>(null)
  const requestKey = `${attachment.id}:${attempt}`

  useEffect(() => {
    if (attachment.localPreviewUrl) return
    let cancelled = false
    fetchAttachmentObjectUrl(attachment.id)
      .then((url) => {
        if (!cancelled) setLoaded({ key: requestKey, url })
      })
      .catch(() => {
        if (!cancelled) setLoaded({ key: requestKey, error: true })
      })
    return () => {
      cancelled = true
    }
  }, [attachment.id, attachment.localPreviewUrl, requestKey])

  const current = loaded?.key === requestKey ? loaded : null
  const src = attachment.localPreviewUrl ?? current?.url ?? null
  const error = !attachment.localPreviewUrl && Boolean(current?.error)

  if (error) {
    return (
      <div className={cn('flex flex-col items-center justify-center gap-1 bg-muted/60 p-2 text-center', className)}>
        <CircleAlert className="size-4 text-destructive" />
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation()
            setAttempt((n) => n + 1)
          }}
          className="inline-flex items-center gap-1 rounded-full border border-neutral-300 bg-card px-2 py-0.5 text-[10px] font-medium text-foreground hover:bg-muted"
        >
          <RefreshCw className="size-2.5" />
          重试加载
        </button>
      </div>
    )
  }

  if (!src) {
    return (
      <div className={cn('flex items-center justify-center bg-muted/60', className)}>
        <LoaderCircle className="size-4 animate-spin text-muted-foreground" />
      </div>
    )
  }

  return <img src={src} alt={alt} className={className} />
}

export function ImageLightbox({
  images,
  index,
  onIndexChange,
}: {
  images: ImageAttachment[]
  index: number | null
  onIndexChange: (next: number | null) => void
}) {
  const open = index !== null && index >= 0 && index < images.length
  const current = open ? images[index] : null

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'ArrowLeft' && index > 0) onIndexChange(index - 1)
      if (e.key === 'ArrowRight' && index < images.length - 1) onIndexChange(index + 1)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, index, images.length, onIndexChange])

  return (
    <DialogPrimitive.Root open={open} onOpenChange={(next) => !next && onIndexChange(null)}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/70" />
        <DialogPrimitive.Content className="fixed top-1/2 left-1/2 z-50 flex max-h-[90vh] w-[min(920px,92vw)] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-xl border border-neutral-300 bg-card outline-none">
          <div className="flex items-center justify-between gap-3 border-b border-border bg-muted/50 px-4 py-2.5">
            <DialogPrimitive.Title className="truncate font-mono text-xs font-medium text-foreground">
              {current?.label || current?.filename || (current ? `${current.width}×${current.height}` : '图片预览')}
            </DialogPrimitive.Title>
            <DialogPrimitive.Description className="sr-only">
              大图预览窗口，可使用左右方向键切换图片或按 Esc 关闭
            </DialogPrimitive.Description>
            <div className="flex shrink-0 items-center gap-2">
              {current && (
                <span className="font-mono text-[11px] text-muted-foreground">
                  {current.width}×{current.height} · {formatMediaTag(current.media_type)}
                  {current.byte_size ? ` · ${formatBytes(current.byte_size)}` : ''}
                </span>
              )}
              {images.length > 1 && index !== null && (
                <span className="font-mono text-[11px] text-muted-foreground">
                  {index + 1} / {images.length}
                </span>
              )}
              <DialogPrimitive.Close asChild>
                <button
                  type="button"
                  aria-label="关闭大图预览"
                  className="flex size-7 items-center justify-center rounded-full border border-border bg-card text-neutral-600 hover:text-foreground"
                >
                  <X className="size-3.5" />
                </button>
              </DialogPrimitive.Close>
            </div>
          </div>

          <div className="relative flex min-h-[280px] flex-1 items-center justify-center bg-muted/30 p-4">
            {current && (
              <AuthImage
                attachment={current}
                alt={current.label || current.filename || '图片预览'}
                className="max-h-[74vh] max-w-full rounded-md object-contain"
              />
            )}
            {open && index > 0 && (
              <button
                type="button"
                aria-label="上一张"
                onClick={() => onIndexChange(index - 1)}
                className="absolute left-3 flex size-8 items-center justify-center rounded-full border border-border bg-card text-foreground hover:bg-muted"
              >
                <ChevronLeft className="size-4" />
              </button>
            )}
            {open && index < images.length - 1 && (
              <button
                type="button"
                aria-label="下一张"
                onClick={() => onIndexChange(index + 1)}
                className="absolute right-3 flex size-8 items-center justify-center rounded-full border border-border bg-card text-foreground hover:bg-muted"
              >
                <ChevronRight className="size-4" />
              </button>
            )}
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  )
}

export function UserMessageAttachments({ attachments }: { attachments: ImageAttachment[] }) {
  const [lightboxIdx, setLightboxIdx] = useState<number | null>(null)
  if (!attachments.length) return null

  const count = attachments.length
  const visible = count > 4 ? attachments.slice(0, 4) : attachments
  const overflowCount = count > 4 ? count - 3 : 0

  return (
    <>
      {count === 1 ? (
        <button
          type="button"
          data-testid={`attachment-open-${attachments[0].id}`}
          onClick={() => setLightboxIdx(0)}
          className="group flex w-[236px] max-w-full flex-col overflow-hidden rounded-[12px] border border-border bg-muted/50 text-left transition-colors hover:border-neutral-400"
        >
          <div className="relative h-[110px] w-full bg-muted/40">
            <AuthImage
              attachment={attachments[0]}
              alt={attachments[0].filename || '用户图片'}
              className="size-full object-cover"
            />
            {attachments[0].media_type === 'image/gif' && (
              <span className="absolute bottom-1.5 left-1.5 rounded bg-foreground px-1.5 py-0.5 font-mono text-[9px] font-semibold text-card">
                GIF
              </span>
            )}
          </div>
          <div className="flex h-[22px] w-full items-center justify-between border-t border-border bg-card px-2">
            <span className="truncate font-mono text-[10px] text-muted-foreground">
              {attachments[0].width}×{attachments[0].height} · {formatMediaTag(attachments[0].media_type)}
            </span>
            <Maximize2 className="size-2.5 shrink-0 text-neutral-500 transition-colors group-hover:text-foreground" />
          </div>
        </button>
      ) : count <= 3 ? (
        <div className="flex flex-wrap justify-end gap-2">
          {visible.map((att, idx) => (
            <button
              key={att.id}
              type="button"
              data-testid={`attachment-open-${att.id}`}
              onClick={() => setLightboxIdx(idx)}
              className="group flex h-[108px] w-[164px] flex-col overflow-hidden rounded-[12px] border border-border bg-muted/50 text-left transition-colors hover:border-neutral-400"
            >
              <div className="relative min-h-0 w-full flex-1 bg-muted/40">
                <AuthImage attachment={att} alt={att.filename || `图片 ${idx + 1}`} className="size-full object-cover" />
                {att.media_type === 'image/gif' && (
                  <span className="absolute bottom-1 left-1 rounded bg-foreground px-1 py-0.5 font-mono text-[9px] font-semibold text-card">
                    GIF
                  </span>
                )}
              </div>
              <div className="flex h-6 w-full items-center justify-between border-t border-border bg-card px-2">
                <span className="truncate font-mono text-[10px] text-muted-foreground">
                  {att.width}×{att.height}
                </span>
                <Maximize2 className="size-2.5 shrink-0 text-neutral-500 transition-colors group-hover:text-foreground" />
              </div>
            </button>
          ))}
        </div>
      ) : (
        <div className="grid grid-cols-2 gap-1.5">
          {visible.map((att, idx) => {
            const isOverflowCell = overflowCount > 0 && idx === 3
            return (
              <button
                key={att.id}
                type="button"
                data-testid={`attachment-open-${att.id}`}
                onClick={() => setLightboxIdx(idx)}
                className="group relative h-[88px] w-[120px] overflow-hidden rounded-[10px] border border-border bg-muted/50 transition-colors hover:border-neutral-400"
              >
                <AuthImage attachment={att} alt={att.filename || `图片 ${idx + 1}`} className="size-full object-cover" />
                {att.media_type === 'image/gif' && !isOverflowCell && (
                  <span className="absolute bottom-1 left-1 rounded bg-foreground px-1 py-0.5 font-mono text-[9px] font-semibold text-card">
                    GIF
                  </span>
                )}
                {isOverflowCell && (
                  <span className="absolute inset-0 flex items-center justify-center bg-neutral-900/75 font-mono text-[14px] font-semibold text-white">
                    +{overflowCount}
                  </span>
                )}
              </button>
            )
          })}
        </div>
      )}
      <ImageLightbox images={attachments} index={lightboxIdx} onIndexChange={setLightboxIdx} />
    </>
  )
}

export function ViewImageGallery({
  args,
  result,
  attachments,
}: {
  args: Record<string, unknown>
  result?: string
  attachments?: ImageAttachment[]
}) {
  const [lightboxIdx, setLightboxIdx] = useState<number | null>(null)
  const parsed = parseViewImageResult(result)
  const paramKey =
    typeof args.url === 'string' && args.url
      ? 'url'
      : typeof args.path === 'string' && args.path
        ? 'path'
        : 'attachment_id'
  const paramValue = String(args[paramKey] ?? parsed?.[paramKey] ?? '')
  const modeLabel =
    parsed?.mode === 'vision_model'
      ? `${parsed.vision_model || 'vision_model'} · S3`
      : 'image_url · S3'
  const list = attachments ?? []
  const totalBytes = list.reduce((acc, item) => acc + (item.byte_size ?? 0), 0)

  return (
    <div className="space-y-3 px-3.5 pt-3 pb-3">
      {/* 入参摘要行 */}
      <div className="flex items-center gap-2 rounded-[8px] border border-border bg-muted/50 px-2.5 py-1.5">
        <span className="shrink-0 rounded border border-border bg-card px-1.5 py-0.5 font-mono text-[10px] font-semibold text-neutral-600">
          {paramKey}
        </span>
        <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-neutral-600" title={paramValue}>
          {paramValue}
        </span>
        <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-border bg-card px-2 py-0.5 font-mono text-[10px] text-muted-foreground">
          <Eye className="size-2.5 text-neutral-600" />
          {modeLabel}
        </span>
      </div>

      {/* 关键帧 / 静态图图集 */}
      {list.length > 0 && (
        <div
          className={cn(
            'grid gap-2.5',
            list.length === 1 ? 'grid-cols-1 max-w-[280px]' : 'grid-cols-2 sm:grid-cols-3',
          )}
        >
          {list.map((frame, idx) => (
            <button
              key={frame.id}
              type="button"
              data-testid={`attachment-open-${frame.id}`}
              onClick={() => setLightboxIdx(idx)}
              className="group flex h-[112px] flex-col overflow-hidden rounded-[8px] border border-border bg-muted/40 text-left transition-colors hover:border-foreground"
            >
              <div className="min-h-0 w-full flex-1 bg-muted/50">
                <AuthImage
                  attachment={frame}
                  alt={frame.label || `Frame ${idx + 1}`}
                  className="size-full object-cover"
                />
              </div>
              <div className="flex h-[22px] w-full items-center justify-between border-t border-border bg-card px-2">
                <span className="truncate font-mono text-[10px] text-muted-foreground group-hover:text-foreground">
                  {frame.label || `${frame.width}×${frame.height}`}
                </span>
                <Maximize2 className="size-2.5 shrink-0 text-neutral-500 group-hover:text-foreground" />
              </div>
            </button>
          ))}
        </div>
      )}

      {/* 纯文本模型经 vision_model 识图返回的文字结论 */}
      {parsed?.analysis && (
        <div className="rounded-[8px] border border-border bg-muted/40 p-2.5 text-xs leading-relaxed text-neutral-700 whitespace-pre-wrap">
          {parsed.analysis}
        </div>
      )}

      {/* 底注行 */}
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-muted-foreground">
        <span>卡片默认折叠；展开后通过 Bearer JWT 拉取 S3 附件渲染，点击任意帧打开大图灯箱</span>
        {list.length > 0 && (
          <span className="font-mono">
            {list.length === 1
              ? `${list[0].width}×${list[0].height}${totalBytes ? ` · ${formatBytes(totalBytes)}` : ''}`
              : `${list.length} frames${totalBytes ? ` · ${formatBytes(totalBytes)}` : ''}`}
          </span>
        )}
      </div>

      <ImageLightbox images={list} index={lightboxIdx} onIndexChange={setLightboxIdx} />
    </div>
  )
}
