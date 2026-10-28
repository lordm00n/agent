/*
Agents Tab 容器(设计稿 Q6RxXd/gW1kj/w7SfV):列表/新建/编辑三级子视图用轻量状态
切换,不引入路由。Agent 列表在此拉取,Tab 激活时刷新 —— 与对话页看到同一份最新数据;
编辑直接复用列表行里的完整 AgentOut(含 system_prompt),无需单查接口。
*/

import { useCallback, useEffect, useState } from 'react'

import { fetchAgents } from '@/lib/api'
import type { Agent } from '@/lib/types'
import { AgentFormPage } from './AgentFormPage'
import { AgentList } from './AgentList'

type View = { kind: 'list' } | { kind: 'new' } | { kind: 'edit'; agent: Agent }

export function AgentsPage({ tabActive }: { tabActive: boolean }) {
  const [agents, setAgents] = useState<Agent[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [view, setView] = useState<View>({ kind: 'list' })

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
    setView({ kind: 'list' })
    if (changed) void refresh()
  }

  return (
    <div className="h-full min-w-0 flex-1 overflow-y-auto rounded-l-2xl bg-card px-12 pt-10">
      {view.kind === 'list' && (
        <AgentList
          agents={agents}
          error={error}
          onRetry={() => void refresh()}
          onNew={() => setView({ kind: 'new' })}
          onEdit={(agent) => setView({ kind: 'edit', agent })}
        />
      )}
      {view.kind === 'new' && <AgentFormPage onBack={backToList} />}
      {view.kind === 'edit' && <AgentFormPage agent={view.agent} onBack={backToList} />}
    </div>
  )
}
