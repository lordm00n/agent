/*
对话页骨架与全部状态编排(spec §3/§4):conversations/activeId/agentFilter 全在内存,
AbortController 表放 ref 不进渲染状态。挂载拉 Agent 列表(幂等),成功后以默认
Agent 自动建一条空对话(ref 一次性守卫防 StrictMode 双跑);发送走 streamChat,
事件按 conversationId 定向写回,切换会话不中断流式。
*/

import { useCallback, useEffect, useRef, useState } from 'react'
import { Bot } from 'lucide-react'

import { GlobalSidebar } from '@/components/layout/GlobalSidebar'
import { Badge } from '@/components/ui/badge'
import { fetchAgents, streamChat } from '@/lib/api'
import {
  applyEvent,
  createConversation,
  deriveTitle,
  interruptConversation,
  resolveAgentForNew,
} from '@/lib/chat-state'
import type { Agent, Conversation } from '@/lib/types'
import { Composer } from './Composer'
import { ConversationSidebar } from './ConversationSidebar'
import { EmptyState } from './EmptyState'
import { MessageList } from './MessageList'

export function ChatPage() {
  const [agents, setAgents] = useState<Agent[] | null>(null)
  const [agentsError, setAgentsError] = useState<string | null>(null)
  const [conversations, setConversations] = useState<Conversation[]>([])
  const [activeId, setActiveId] = useState<string | null>(null)
  const [agentFilter, setAgentFilter] = useState('all')
  // 跨会话的 AbortController 不进渲染状态(spec §3 单一状态源取舍)
  const controllers = useRef(new Map<string, AbortController>())
  const autoCreated = useRef(false)

  const loadAgents = useCallback(async () => {
    try {
      const list = await fetchAgents()
      setAgentsError(null)
      setAgents(list)
      // 自动建空会话只执行一次:StrictMode 双跑 / 手动重试都不重复建
      if (!autoCreated.current) {
        autoCreated.current = true
        const def = list.find((a) => a.is_default) ?? list[0]
        if (def) {
          const conv = createConversation(def.id)
          setConversations((prev) => [conv, ...prev])
          setActiveId(conv.id)
        }
      }
    } catch (err) {
      setAgentsError(err instanceof Error ? err.message : '加载 Agent 列表失败')
    }
  }, [])

  useEffect(() => {
    // eslint-disable-next-line react/set-state-in-effect -- 挂载拉取后端数据,loadAgents 的 setState 均在 await 之后,非同步级联渲染
    void loadAgents()
  }, [loadAgents])

  const agentName = useCallback(
    (id: string) => agents?.find((a) => a.id === id)?.name ?? '未知 Agent',
    [agents],
  )

  const newConversation = () => {
    if (!agents) return
    const agentId = resolveAgentForNew(agentFilter, agents)
    if (!agentId) return
    const conv = createConversation(agentId)
    setConversations((prev) => [conv, ...prev])
    setActiveId(conv.id)
  }

  const updateConversation = (id: string, fn: (c: Conversation) => Conversation) => {
    setConversations((prev) => prev.map((c) => (c.id === id ? fn(c) : c)))
  }

  const send = (text: string) => {
    const conv = conversations.find((c) => c.id === activeId)
    if (!conv || conv.phase === 'streaming') return
    const updated: Conversation = {
      ...conv,
      title: conv.title ?? deriveTitle(text),
      updatedAt: Date.now(),
      phase: 'streaming',
      entries: [...conv.entries, { kind: 'user', id: crypto.randomUUID(), content: text }],
    }
    updateConversation(conv.id, () => updated)

    // 请求历史 = 上一个 done 快照 + 新用户消息;半截 entries 不进请求(spec §3)
    const requestMessages = [...conv.apiMessages, { role: 'user', content: text }]
    const controller = new AbortController()
    controllers.current.set(conv.id, controller)

    void (async () => {
      try {
        await streamChat(
          conv.agentId,
          requestMessages,
          // 事件按 conversationId 定向写回,切换会话不中断也不串写
          (event) => updateConversation(conv.id, (c) => applyEvent(c, event)),
          controller.signal,
        )
      } catch (err) {
        // 停止是本地收尾路径,不算错误;其余(HTTP 错误/网络断)走 error notice
        if (err instanceof Error && err.name === 'AbortError') return
        const message = err instanceof Error ? err.message : '请求失败'
        updateConversation(conv.id, (c) => interruptConversation(c, 'error', message))
      } finally {
        controllers.current.delete(conv.id)
      }
    })()
  }

  const stop = () => {
    const conv = conversations.find((c) => c.id === activeId)
    if (!conv || conv.phase !== 'streaming') return
    controllers.current.get(conv.id)?.abort()
    controllers.current.delete(conv.id)
    updateConversation(conv.id, (c) => interruptConversation(c, 'stopped', '已停止生成,此回复未保存到对话历史'))
  }

  const removeConversation = (id: string) => {
    // 正在流式先 abort 再删,防状态写串(spec §8)
    controllers.current.get(id)?.abort()
    controllers.current.delete(id)
    const idx = conversations.findIndex((c) => c.id === id)
    if (idx === -1) return
    const rest = conversations.filter((c) => c.id !== id)
    setConversations(rest)
    if (activeId !== id) return
    if (rest.length > 0) {
      // 删当前会话落到相邻一条
      setActiveId(rest[Math.min(idx, rest.length - 1)].id)
    } else {
      // 无剩余:按当前筛选解析归属 Agent 新建空对话
      const agentId = agents ? resolveAgentForNew(agentFilter, agents) : null
      if (agentId) {
        const conv = createConversation(agentId)
        setConversations([conv])
        setActiveId(conv.id)
      } else {
        setActiveId(null)
      }
    }
  }

  const active = conversations.find((c) => c.id === activeId) ?? null
  const visible = conversations
    .filter((c) => c.agentId === 'all' || c.agentId === agentFilter)
    .sort((a, b) => b.updatedAt - a.updatedAt)

  const statusText =
    active === null ? '' : active.phase === 'streaming' ? '正在生成' : active.phase === 'interrupted' ? '已中断' : '就绪'

  return (
    <div className="flex h-dvh overflow-hidden">
      <GlobalSidebar activeTab="chat" />
      <ConversationSidebar
        agents={agents}
        agentsError={agentsError}
        onRetry={() => void loadAgents()}
        agentFilter={agentFilter}
        onFilterChange={setAgentFilter}
        conversations={visible}
        activeId={activeId}
        agentName={agentName}
        onSelect={setActiveId}
        onNew={newConversation}
        onDelete={removeConversation}
      />
      <main className="flex min-w-0 flex-1 flex-col bg-card">
        {/* 顶栏:当前对话 Agent 头像/名称/状态 + 内存会话徽标 */}
        <header className="flex h-14 shrink-0 items-center gap-3 border-b px-6">
          {active ? (
            <>
              <div className="flex size-8 items-center justify-center rounded-full bg-foreground text-card">
                <Bot className="size-4" />
              </div>
              <span className="text-sm font-medium">{agentName(active.agentId)}</span>
              <span className="text-xs text-muted-foreground">{statusText}</span>
            </>
          ) : (
            <span className="text-sm text-muted-foreground">暂无对话</span>
          )}
          <div className="flex-1" />
          <Badge variant="outline" className="rounded-full font-normal text-muted-foreground">
            内存会话
          </Badge>
        </header>
        {active && active.entries.length > 0 ? (
          <MessageList conversation={active} />
        ) : active ? (
          <EmptyState agentName={agentName(active.agentId)} onSend={send} />
        ) : (
          <div className="flex-1" />
        )}
        <Composer
          agentName={active ? agentName(active.agentId) : 'Agent'}
          streaming={active?.phase === 'streaming'}
          onSend={send}
          onStop={stop}
        />
      </main>
    </div>
  )
}
