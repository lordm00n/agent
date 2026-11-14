/*
Agents 容器(设计稿 Q6RxXd/gW1kj/w7SfV):列表/新建/编辑三视图由 URL 路由决定
(/agents · /agents/new · /agents/:id/edit),刷新/直达可恢复。Agent 列表在此拉取,
页面激活时刷新 —— 与对话页看到同一份最新数据;列表不含 AGENTS.md 正文,
编辑页按 id 单查详情取正文。
*/

import { useCallback, useEffect, useState } from 'react'

import { fetchAgent, fetchAgents } from '@/lib/api'
import { AGENT_NEW_PATH, AGENTS_PATH, agentEditPath, type Route } from '@/lib/routes'
import type { Agent } from '@/lib/types'
import { AgentFormPage } from './AgentFormPage'
import { AgentList } from './AgentList'

export function AgentsPage({
  route,
  tabActive,
  onNavigate,
}: {
  route: Route
  tabActive: boolean
  onNavigate: (path: string) => void
}) {
  const [agents, setAgents] = useState<Agent[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    try {
      const list = await fetchAgents()
      setAgents(list)
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载 Agent 列表失败')
    }
  }, [])

  useEffect(() => {
    if (tabActive) {
      // eslint-disable-next-line react/set-state-in-effect -- Tab 激活时拉后端数据,refresh 的 setState 均在 await 之后,非同步级联渲染
      void refresh()
    }
  }, [tabActive, refresh])

  // 子视图回列表;有改动(创建/保存/删除)时刷新列表
  const backToList = (changed: boolean) => {
    onNavigate(AGENTS_PATH)
    if (changed) void refresh()
  }

  // 编辑页按路由 id 单查详情(含 AGENTS.md 正文):未加载完先等,失败 = 已删除/坏链接
  const [editingAgent, setEditingAgent] = useState<Agent | null>(null)
  const [editFailed, setEditFailed] = useState(false)
  useEffect(() => {
    if (route.page !== 'agent-edit') return
    let cancelled = false
    // eslint-disable-next-line react/set-state-in-effect -- 路由切换时先清旧详情再单查,setState 均在 await 前的同步重置,非级联渲染
    setEditingAgent(null)
    setEditFailed(false)
    fetchAgent(route.id)
      .then((a) => {
        if (!cancelled) setEditingAgent(a)
      })
      .catch(() => {
        if (!cancelled) setEditFailed(true)
      })
    return () => {
      cancelled = true
    }
  }, [route])

  return (
    <div className="h-full min-w-0 flex-1 overflow-y-auto rounded-l-2xl bg-card px-12 pt-10">
      {route.page === 'agents' && (
        <AgentList
          agents={agents}
          error={error}
          onRetry={() => void refresh()}
          onNew={() => onNavigate(AGENT_NEW_PATH)}
          onEdit={(agent) => onNavigate(agentEditPath(agent.id))}
        />
      )}
      {route.page === 'agent-new' && <AgentFormPage onBack={backToList} />}
      {route.page === 'agent-edit' &&
        (!editFailed && editingAgent === null ? (
          <p className="text-sm text-muted-foreground">加载中…</p>
        ) : editingAgent ? (
          <AgentFormPage agent={editingAgent} onBack={backToList} />
        ) : (
          <div className="flex flex-col items-start gap-3">
            <p className="text-sm text-muted-foreground">Agent 不存在或已删除</p>
            <button
              type="button"
              className="text-sm text-muted-foreground underline underline-offset-4 hover:text-foreground"
              onClick={() => backToList(false)}
            >
              返回 Agents 列表
            </button>
          </div>
        ))}
    </div>
  )
}
