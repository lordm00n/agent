import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'

import { ConversationListItem } from './ConversationListItem'
import { useSessionManager } from './useSessionManager'

// 远端清理超时或断网时,删除失败的对话仍可见、提示重试,再次删除成功才消失。
it.each(['timeout', 'offline'])('restores the conversation after %s and allows retry', async (failure) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const detail = '暂时无法确认后台任务已停止，请稍后重试'
  let attempts = 0
  const session = { id: 's', agent_id: 'a', title: '测试', runs: [], updated_at: '2026-01-01' }
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (init.method === 'DELETE') {
      if (++attempts > 1) return new Response(null, { status: 204 })
      if (failure === 'offline') throw new TypeError('Failed to fetch')
      return Response.json({ detail }, { status: 503 })
    }
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) return Response.json([{ id: 'a' }])
    if (path.endsWith('/sessions')) {
      if (attempts === 1 && failure === 'offline') throw new TypeError('Failed to fetch')
      return Response.json(attempts < 2 ? [session] : [])
    }
    return Response.json(session)
  })
  function List() {
    const m = useSessionManager(true)
    const row = m.conversations.find((c) => c.id === 's')
    return row && (
      <ConversationListItem
        conversation={row}
        agentName="a"
        active={false}
        onSelect={() => m.onSelect(row.id)}
        onDelete={() => m.onDelete(row.id)}
      />
    )
  }
  const el = document.createElement('div')
  const root = createRoot(el)
  try {
    await act(async () => root.render(<List />))
    await act(async () => el.querySelector('button')!.click())
    expect(el.querySelector('[role=alert]')?.textContent).toContain(failure === 'offline' ? '检查网络' : detail)
    await act(async () => el.querySelector<HTMLButtonElement>('[aria-label="重试删除对话"]')!.click())
    expect(el.textContent).toBe('')
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
