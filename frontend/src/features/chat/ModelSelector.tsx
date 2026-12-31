/*
模型选择器(设计稿:对话页 · 模型选择展开 + 模型选择交互状态规范):
严格遵循 DESIGN.md(纯黑白灰 + 1px hairline + rounded-full 胶囊 + 无阴影)。
四态覆盖:Default 可切换 / Open 激活(黑框 + 向上弹层)/ Disabled 生成中锁定 / Single Model 只读胶囊;
异常覆盖:模型列表拉取失败时提供弹层内错误提示与重试按钮,不阻塞使用默认模型发送;
历史会话曾用模型从 config.toml 移除时自动回退默认模型并在触发器旁给出轻提示。
*/

import { useState } from 'react'
import {
  Check,
  ChevronDown,
  ChevronUp,
  CircleAlert,
  Cpu,
  Eye,
  Info,
  RefreshCw,
  SlidersHorizontal,
} from 'lucide-react'
import { Popover as PopoverPrimitive } from 'radix-ui'

import { formatContextWindow, modelSupportsImage } from '@/lib/chat-state'
import type { ModelOption } from '@/lib/types'
import { cn } from '@/lib/utils'

export function ModelSelector({
  models,
  defaultModel,
  selectedModel,
  disabled,
  error,
  retiredNotice,
  onSelect,
  onRetry,
}: {
  models: ModelOption[] | null
  defaultModel: string | null
  selectedModel: string | null
  disabled: boolean
  error: string | null
  retiredNotice?: string | null
  onSelect: (modelId: string) => void
  onRetry: () => void
}) {
  const [open, setOpen] = useState(false)
  const effectiveOpen = disabled ? false : open

  const activeLabel = selectedModel ?? defaultModel ?? (error ? '默认模型' : '加载模型…')
  const activeOption = models?.find((item) => item.id === activeLabel) ?? null
  const activeHasVision = modelSupportsImage(activeOption)
  const isSingleModel = !error && models !== null && models.length === 1

  // 态 4:服务端仅配置 1 个模型时省略下拉箭头,作为静默只读胶囊,不弹多余菜单
  if (isSingleModel) {
    const only = models[0]
    return (
      <div className="inline-flex min-w-0 items-center gap-2">
        <span
          data-testid="model-selector-readonly"
          title={`${only.id} (${only.provider})`}
          className="inline-flex h-[30px] max-w-[260px] items-center gap-1.5 rounded-full border border-border bg-muted/60 px-2.5 font-mono text-xs font-medium text-neutral-600"
        >
          <Cpu className="size-3.5 shrink-0 text-neutral-500" />
          <span className="truncate">{only.id}</span>
          {modelSupportsImage(only) && (
            <Eye
              data-testid="model-vision-icon"
              aria-label="支持识图"
              className="size-3 shrink-0 text-neutral-600"
            />
          )}
        </span>
        {retiredNotice && <RetiredHint notice={retiredNotice} />}
      </div>
    )
  }

  // 态 3:生成中禁用切换,文字降为 mute 灰,title 明示原因
  if (disabled) {
    return (
      <div className="inline-flex min-w-0 items-center gap-2">
        <button
          type="button"
          disabled
          aria-label="选择对话模型（生成中暂不可切换）"
          title="生成中暂不可切换"
          className="inline-flex h-[30px] max-w-[260px] cursor-not-allowed items-center gap-1.5 rounded-full border border-border bg-muted/60 px-2.5 font-mono text-xs font-medium text-neutral-400"
        >
          <Cpu className="size-3.5 shrink-0 text-neutral-400" />
          <span className="truncate">{activeLabel}</span>
          {activeHasVision && (
            <Eye data-testid="model-vision-icon" aria-label="支持识图" className="size-3 shrink-0 text-neutral-400" />
          )}
          <ChevronDown className="size-3 shrink-0 text-neutral-400" />
        </button>
      </div>
    )
  }

  return (
    <div className="inline-flex min-w-0 items-center gap-2">
      <PopoverPrimitive.Root open={effectiveOpen} onOpenChange={setOpen}>
        <PopoverPrimitive.Trigger asChild>
          <button
            type="button"
            aria-label="选择对话模型"
            aria-expanded={effectiveOpen}
            title={error ? `${error}（点击查看或重试）` : activeLabel}
            className={cn(
              'inline-flex h-[30px] max-w-[260px] items-center gap-1.5 rounded-full border px-2.5 font-mono text-xs font-medium transition-colors',
              effectiveOpen
                ? 'border-foreground bg-card text-foreground'
                : 'border-border bg-muted/60 text-foreground hover:border-neutral-300',
            )}
          >
            {error ? (
              <CircleAlert className="size-3.5 shrink-0 text-destructive" />
            ) : (
              <Cpu className={cn('size-3.5 shrink-0', effectiveOpen ? 'text-foreground' : 'text-neutral-600')} />
            )}
            <span className="truncate">{activeLabel}</span>
            {activeHasVision && (
              <Eye
                data-testid="model-vision-icon"
                aria-label="支持识图"
                className="size-3 shrink-0 text-neutral-600"
              />
            )}
            {effectiveOpen ? (
              <ChevronUp className="size-3 shrink-0 text-foreground" />
            ) : (
              <ChevronDown className="size-3 shrink-0 text-neutral-500" />
            )}
          </button>
        </PopoverPrimitive.Trigger>

        <PopoverPrimitive.Portal>
          <PopoverPrimitive.Content
            side="top"
            align="start"
            sideOffset={8}
            className="z-50 w-[364px] max-w-[calc(100vw-2rem)] rounded-[12px] border border-neutral-300 bg-card p-2 outline-none"
          >
            {error ? (
              <div role="alert" className="space-y-2.5 p-1">
                <div className="flex items-start gap-2">
                  <CircleAlert className="mt-0.5 size-4 shrink-0 text-destructive" />
                  <div className="min-w-0 flex-1 space-y-0.5">
                    <p className="text-[13px] font-semibold text-foreground">无法加载可用模型列表</p>
                    <p className="text-xs leading-relaxed text-neutral-500">
                      将继续使用服务端默认模型发送；检查后端服务状态后可点击重试。
                    </p>
                  </div>
                </div>
                <div className="flex justify-end">
                  <button
                    type="button"
                    onClick={onRetry}
                    className="inline-flex h-[30px] items-center gap-1.5 rounded-full border border-neutral-300 bg-card px-3.5 text-xs font-medium text-foreground transition-colors hover:bg-muted"
                  >
                    <RefreshCw className="size-3" />
                    重试加载
                  </button>
                </div>
              </div>
            ) : models === null ? (
              <div className="px-2.5 py-4 text-center text-xs text-neutral-500">正在加载可用模型…</div>
            ) : models.length === 0 ? (
              <div className="px-2.5 py-4 text-center text-xs text-neutral-500">
                服务端暂未配置可选模型，请检查 config.toml
              </div>
            ) : (
              <>
                <div className="flex items-center justify-between px-2 pt-1 pb-1.5">
                  <span className="text-xs font-semibold text-neutral-600">选择对话模型</span>
                  <span className="text-xs text-neutral-500">{models.length} 个可用模型</span>
                </div>
                <div role="listbox" aria-label="可用模型列表" className="max-h-72 space-y-1 overflow-y-auto">
                  {models.map((item) => {
                    const isSelected = item.id === activeLabel
                    const ctx = formatContextWindow(item.context_window)
                    return (
                      <button
                        key={item.id}
                        type="button"
                        role="option"
                        aria-selected={isSelected}
                        onClick={() => {
                          onSelect(item.id)
                          setOpen(false)
                        }}
                        className={cn(
                          'flex w-full items-center justify-between gap-2.5 rounded-[8px] px-2.5 py-2 text-left transition-colors',
                          isSelected ? 'bg-muted/80' : 'hover:bg-muted/50',
                        )}
                      >
                        <span className="min-w-0 flex-1">
                          <span className="flex items-center gap-1.5">
                            <span
                              className="truncate font-mono text-[13px] font-semibold text-foreground"
                              title={item.id}
                            >
                              {item.id}
                            </span>
                            {item.is_default && (
                              <span className="shrink-0 rounded-full border border-border bg-card px-1.5 py-0.5 text-[10px] font-medium text-neutral-600">
                                默认
                              </span>
                            )}
                            {modelSupportsImage(item) && (
                              <Eye aria-label="支持识图" className="size-3 shrink-0 text-neutral-500" />
                            )}
                          </span>
                          <span className="mt-0.5 block truncate font-mono text-xs text-neutral-500">
                            {ctx ? `${item.provider} · ${ctx}` : item.provider}
                          </span>
                        </span>
                        {isSelected && <Check className="size-3.5 shrink-0 text-foreground" />}
                      </button>
                    )
                  })}
                </div>
                <div className="my-1 h-px bg-border" />
                <div className="flex items-center gap-1.5 px-2.5 py-1.5 text-xs text-neutral-500">
                  <SlidersHorizontal className="size-3 shrink-0 text-neutral-500" />
                  <span>模型清单由服务端 config.toml 统一配置</span>
                </div>
              </>
            )}
          </PopoverPrimitive.Content>
        </PopoverPrimitive.Portal>
      </PopoverPrimitive.Root>

      {retiredNotice && <RetiredHint notice={retiredNotice} />}
    </div>
  )
}

function RetiredHint({ notice }: { notice: string }) {
  return (
    <span
      role="status"
      title={notice}
      className="inline-flex max-w-[240px] items-center gap-1 text-xs text-neutral-500"
    >
      <Info className="size-3 shrink-0 text-neutral-500" />
      <span className="truncate">{notice}</span>
    </span>
  )
}
