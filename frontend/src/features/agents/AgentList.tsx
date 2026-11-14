/*
Agents 列表视图(设计稿 Q6RxXd):标题区 + 搜索药丸 + 三列表格
(名称 180 / AGENT ID 170 / AGENTS.md 已配置标记),默认 Agent 带「默认」标签;行点击进编辑。
*/

import { useState } from 'react'
import { Search } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { filterAgents } from '@/lib/agents-state'
import type { Agent } from '@/lib/types'

export function AgentList({
  agents,
  error,
  onRetry,
  onNew,
  onEdit,
}: {
  agents: Agent[] | null
  error: string | null
  onRetry: () => void
  onNew: () => void
  onEdit: (agent: Agent) => void
}) {
  const [query, setQuery] = useState('')
  const rows = agents ? filterAgents(agents, query) : null

  return (
    <div className="flex flex-col gap-6 pb-10">
      <header className="flex items-center justify-between">
        <div>
          <h1 className="font-heading text-3xl font-medium">Agents</h1>
          <p className="mt-1 text-base text-muted-foreground">
            管理你的智能体：创建、编辑或删除
          </p>
        </div>
        <Button size="lg" className="rounded-full" onClick={onNew}>
          新建 Agent
        </Button>
      </header>

      <div className="flex h-9 w-80 items-center gap-2 rounded-full bg-muted px-3">
        <Search className="size-4 shrink-0 text-neutral-400" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="搜索 Agent…"
          className="w-full bg-transparent text-[13px] outline-none placeholder:text-neutral-400"
        />
      </div>

      {error ? (
        <div className="flex items-center gap-3">
          <span className="text-sm text-destructive">{error}</span>
          <Button size="sm" variant="outline" onClick={onRetry}>
            重试
          </Button>
        </div>
      ) : rows === null ? (
        <p className="text-sm text-muted-foreground">加载中…</p>
      ) : rows.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {agents && agents.length > 0
            ? '没有匹配的 Agent'
            : '还没有 Agent，点右上角「新建 Agent」创建'}
        </p>
      ) : (
        <div>
          <div className="flex bg-muted px-4 py-2.5 text-xs font-semibold text-neutral-600">
            <span className="w-[180px]">名称</span>
            <span className="w-[170px]">AGENT ID</span>
            <span className="flex-1">AGENTS.md</span>
          </div>
          {rows.map((a) => (
            <div
              key={a.id}
              className="flex cursor-pointer items-center border-b px-4 py-3.5 transition-colors hover:bg-muted/50"
              onClick={() => onEdit(a)}
            >
              <span className="flex w-[180px] items-center gap-2">
                <span className="truncate text-sm font-medium">{a.name}</span>
                {a.is_default && (
                  <span className="shrink-0 rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">
                    默认
                  </span>
                )}
              </span>
              <span className="w-[170px] truncate font-mono text-[13px] text-muted-foreground">
                {a.id}
              </span>
              <span className="flex-1 text-[13px] text-muted-foreground">
                {a.agents_md_hash ? (
                  <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">已配置</span>
                ) : (
                  '—'
                )}
              </span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
