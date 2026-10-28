/*
Agents 容器(设计稿 Q6RxXd/gW1kj/w7SfV):列表/新建/编辑三视图由 URL 路由决定
(/agents · /agents/new · /agents/:id/edit),刷新/直达可恢复。Agent 列表在此拉取,
页面激活时刷新 —— 与对话页看到同一份最新数据;编辑按 id 从列表里找完整 AgentOut
(含 system_prompt),无需单查接口。
*/

import { useCallback, useEffect, useState } from 'react'

import { fetchAgents } from '@/lib/api'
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

  // 编辑页按路由 id 从列表解析:未加载完先等,加载完找不到 = 已删除/坏链接
  const editingAgent =
    route.page === 'agent-edit' ? agents?.find((a) => a.id === route.id) : undefined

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
        (agents === null ? (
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
