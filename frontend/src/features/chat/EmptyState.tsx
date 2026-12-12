/*
空状态(设计稿 kfsrq):Agent 头像/名、一句说明、3 条可点击示例提问,
点击任意一条直接作为首条用户消息发送并开始流式回复。
*/

import { Bot } from 'lucide-react'

const EXAMPLES = [
  '帮我看看这个项目的目录结构',
  '写一个 Python 脚本,统计文本文件里每个单词出现的次数',
  '把 README 的第一段翻译成英文',
]

export function EmptyState({
  agentName,
  canSend = true,
  disabledReason,
  onSend,
}: {
  agentName: string
  canSend?: boolean
  disabledReason?: string
  onSend: (text: string) => void
}) {
  return (
    <div className="flex flex-1 flex-col items-center justify-center gap-4 px-6">
      <div className="flex size-12 items-center justify-center rounded-full bg-foreground text-card">
        <Bot className="size-7" />
      </div>
      <div>
        <div className="font-heading text-xl font-semibold text-foreground">{agentName}</div>
        <div className="mt-1 text-center text-sm text-muted-foreground">
          {canSend ? '有什么可以帮你的?下面是几个示例问题' : (disabledReason ?? '请先完成运行环境配置')}
        </div>
      </div>
      <div className="mt-2 flex w-full max-w-md flex-col gap-2">
        {EXAMPLES.map((q) => (
          <button
            key={q}
            type="button"
            disabled={!canSend}
            title={!canSend ? disabledReason : undefined}
            className="rounded-xl border bg-card px-4 py-2.5 text-left text-sm text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:cursor-not-allowed disabled:opacity-50"
            onClick={() => onSend(q)}
          >
            {q}
          </button>
        ))}
      </div>
    </div>
  )
}
