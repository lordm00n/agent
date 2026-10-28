/*
Tool Call 卡片(设计组件 INNBz 的实例化):折叠时头部一行(工具图标、mono 工具名、
单行摘要、状态、chevron),展开看参数 JSON 与结果,各自白底 pre 限高滚动。
状态色:成功绿、失败红、运行中 spinner、已中断灰。
*/

import { Check, ChevronDown, LoaderCircle, Wrench, X } from 'lucide-react'

import { Collapsible, CollapsibleContent, CollapsibleTrigger } from '@/components/ui/collapsible'
import { cn } from '@/lib/utils'
import type { ToolStatus } from '@/lib/types'

const STATUS: Record<ToolStatus, { label: string; node: React.ReactNode }> = {
  running: { label: '运行中', node: <LoaderCircle className="size-3.5 animate-spin text-muted-foreground" /> },
  success: { label: '成功', node: <Check className="size-3.5 text-green-600" /> },
  error: { label: '失败', node: <X className="size-3.5 text-destructive" /> },
  interrupted: { label: '已中断', node: <X className="size-3.5 text-neutral-400" /> },
}

/** 折叠态单行摘要:取第一个字符串参数值,否则序列化整个 args。 */
function summarizeArgs(args: Record<string, unknown>): string {
  for (const v of Object.values(args)) {
    if (typeof v === 'string' && v.trim()) return v
  }
  return JSON.stringify(args)
}

export function ToolCallCard({
  name,
  args,
  result,
  status,
}: {
  name: string
  args: Record<string, unknown>
  result?: string
  status: ToolStatus
}) {
  const s = STATUS[status]
  return (
    <Collapsible>
      <CollapsibleTrigger className="group flex w-full items-center gap-2.5 rounded-lg bg-muted px-3.5 py-2.5 text-left">
        <Wrench className="size-4 shrink-0 text-muted-foreground" />
        <span className="shrink-0 font-mono text-sm text-foreground">{name}</span>
        <span className="min-w-0 flex-1 truncate text-sm text-muted-foreground">
          {summarizeArgs(args)}
        </span>
        <span className="flex shrink-0 items-center gap-1 text-xs text-muted-foreground">
          {s.node}
          {s.label}
        </span>
        <ChevronDown
          className={cn(
            'size-4 shrink-0 text-muted-foreground transition-transform',
            'group-data-[state=open]:rotate-180',
          )}
        />
      </CollapsibleTrigger>
      <CollapsibleContent>
        <div className="space-y-2 px-3.5 pt-2 pb-1">
          <div>
            <div className="mb-1 text-xs text-muted-foreground">参数</div>
            <pre className="max-h-48 overflow-auto rounded-md border bg-card p-3 font-mono text-xs leading-relaxed">
              {JSON.stringify(args, null, 2)}
            </pre>
          </div>
          {result !== undefined && (
            <div>
              <div className="mb-1 text-xs text-muted-foreground">结果</div>
              <pre className="max-h-64 overflow-auto rounded-md border bg-card p-3 font-mono text-xs leading-relaxed whitespace-pre-wrap">
                {result}
              </pre>
            </div>
          )}
        </div>
      </CollapsibleContent>
    </Collapsible>
  )
}
