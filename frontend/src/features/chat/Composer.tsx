/*
输入区:多行自适应 Textarea,Enter 发送、Shift+Enter 换行;空文本禁用发送,
流式中主按钮变「停止」。容器圆角 16 白底描边,占位文案带 Agent 名。
*/

import { useRef, useState } from 'react'
import { ArrowUp, Square } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'

export function Composer({
  agentName,
  streaming,
  onSend,
  onStop,
}: {
  agentName: string
  streaming: boolean
  onSend: (text: string) => void
  onStop: () => void
}) {
  const [text, setText] = useState('')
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
    if (!content || streaming) return
    onSend(content)
    setText('')
    requestAnimationFrame(resize)
  }

  return (
    <div className="mx-auto w-full max-w-[768px] px-6 pb-6">
      <div className="flex items-end gap-2 rounded-2xl border bg-card px-3 py-2">
        <Textarea
          ref={textareaRef}
          value={text}
          rows={1}
          placeholder={`给${agentName}发送消息…`}
          className="max-h-40 flex-1 resize-none border-0 bg-transparent p-1.5 shadow-none focus-visible:ring-0"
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
        {streaming ? (
          <Button
            type="button"
            size="icon"
            aria-label="停止生成"
            className="rounded-full"
            onClick={onStop}
          >
            <Square className="size-3.5 fill-current" />
          </Button>
        ) : (
          <Button
            type="button"
            size="icon"
            aria-label="发送"
            className="rounded-full"
            disabled={!text.trim()}
            onClick={send}
          >
            <ArrowUp className="size-4" />
          </Button>
        )}
      </div>
      <div className="mt-1.5 px-1 text-right text-xs text-muted-foreground/60">
        Enter 发送 · Shift + Enter 换行
      </div>
    </div>
  )
}
