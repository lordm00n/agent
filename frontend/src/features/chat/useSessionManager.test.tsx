import { act, useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { expect, it, vi } from 'vitest'

import { canSendInConversation } from '@/lib/chat-state'
import { useRoute } from '@/lib/routes'
import { ConversationListItem } from './ConversationListItem'
import { useSessionManager } from './useSessionManager'

const flush = () =>
  act(async () => {
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()
  })

// 唤醒直接订阅;旧详情/流终局晚到不覆盖新首段,新详情仅补回执,重复通知和 seq 不重复拼字。
it('streams a wakeup before detail resolves and reconciles the receipt once', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's', agent_id: 'a', title: '测试', updated_at: '2026-01-01', active_run_id: 'r' }
  const parent = { id: 'r', prompt: '问', status: 'running', messages: [] }
  const wake = { type: 'wakeup_run_started', session_id: 's', run_id: 'w' }
  const streams = new Map<string, ReadableStreamDefaultController<Uint8Array>>()
  const emit = (id: string, frame: object) =>
    streams.get(id)!.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(frame)}\n\n`))
  const pending: ((response: Response) => void)[] = []
  let initial = true
  let listRequests = 0
  vi.stubGlobal('fetch', async (path: string) => {
    if (path.endsWith('/agents')) return Response.json([{ id: 'a', name: 'bot' }])
    if (path.endsWith('/models')) return Response.json({ models: [], default_model: 'm' })
    if (path.endsWith('/sessions')) {
      listRequests++
      return Response.json([{ ...session, latest_run_status: 'running' }])
    }
    if (path.endsWith('/sessions/s')) {
      if (!initial) return new Promise<Response>((resolve) => pending.push(resolve))
      initial = false
      return Response.json({ ...session, runs: [parent] })
    }
    const id = path.split('/').at(-2)!
    return new Response(new ReadableStream({ start(controller) { streams.set(id, controller) } }))
  })
  const api: { current?: ReturnType<typeof useSessionManager> } = {}
  function Harness() {
    const manager = useSessionManager(true)
    useEffect(() => { api.current = manager })
    return null
  }
  const root = createRoot(document.createElement('div'))
  const active = () => api.current!.active!
  try {
    await act(async () => root.render(<Harness />))
    await flush()
    await act(async () => emit('r', { type: 'text_delta', seq: 1, content: '上轮' }))
    await act(async () => api.current!.onSelect('s')) // 上轮详情请求保持在途
    await act(async () => emit('s', wake))
    expect(streams.has('w')).toBe(true)
    expect(pending).toHaveLength(2)
    const first = { type: 'text_delta', seq: 1, content: '新' }
    await act(async () => emit('w', first))
    expect(active().entries.slice(-2)).toMatchObject([
      { kind: 'assistant', content: '上轮' }, { kind: 'assistant', content: '新', wakeup: true },
    ])
    const completed = { ...parent, status: 'completed', messages: [{ role: 'assistant', content: '上轮' }] }
    await act(async () => {
      pending[0](Response.json({ ...session, runs: [completed] }))
      emit('r', { type: 'done', seq: 2, status: 'completed' })
      emit('s', wake)
    })
    expect(active().activeRunId).toBe('w')
    expect(active().lastSeq).toBe(1)
    const receipt = { role: 'user', subtype: 'task_result', content: '{"tasks":[{"task_id":"t"}]}' }
    await act(async () => pending[1](Response.json({
      ...session, runs: [completed, { id: 'w', status: 'running', trigger: 'task_wakeup', messages: [receipt] }],
    })))
    await act(async () => {
      emit('w', first)
      emit('w', { type: 'text_delta', seq: 2, content: '结果' })
    })
    expect(active().entries).toMatchObject([
      { kind: 'user' }, { kind: 'assistant', content: '上轮' },
      { kind: 'task_result', wakeup: true }, { kind: 'assistant', content: '新结果', wakeup: true },
    ])
    expect(listRequests).toBe(1)
  } finally {
    await act(async () => root.unmount())
    streams.forEach((stream) => stream.close())
    vi.unstubAllGlobals()
  }
})

// 唤醒首个 running 详情已经落地后 GET 无终局退出:查库收尾或从最后的 seq 有界续订,旧流不能抢回新轮。
it.each(['completed', 'eof', 'throw', 'exhausted', 'replaced'])('recovers a wakeup stream: %s', async (mode) => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const session = { id: 's', agent_id: 'a', title: '测试', updated_at: '2026-01-01' }
  const receipt = { role: 'user', subtype: 'task_result', content: '{"tasks":[{"task_id":"t"}]}' }
  const requests: string[] = []
  const streams = new Map<string, ReadableStreamDefaultController<Uint8Array>>()
  const emit = (id: string, frame: object) =>
    streams.get(id)!.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(frame)}\n\n`))
  let runId = ''
  let complete = false
  let details = 0
  vi.stubGlobal('fetch', async (path: string) => {
    if (path.endsWith('/agents')) return Response.json([{ id: 'a' }])
    if (path.endsWith('/models')) return Response.json({ models: [], default_model: 'm' })
    if (path.endsWith('/sessions')) return Response.json([{ ...session, latest_run_status: 'completed' }])
    if (path.endsWith('/sessions/s')) {
      details++
      const messages = complete ? [receipt, { role: 'assistant', content: '已完成' }] : [receipt]
      return Response.json({ ...session, runs: runId ? [{
        id: runId, trigger: 'task_wakeup', status: complete ? 'completed' : 'running', messages,
      }] : [] })
    }
    if (path.includes('/runs/')) {
      requests.push(path)
      if (mode === 'exhausted' && requests.length > 1) throw new TypeError('offline')
    }
    return new Response(new ReadableStream({ start(c) { streams.set(path.split('/').at(-2)!, c) } }))
  })
  const api: { current?: ReturnType<typeof useSessionManager> } = {}
  function Harness() {
    const manager = useSessionManager(true)
    useEffect(() => { api.current = manager })
    return null
  }
  const root = createRoot(document.createElement('div'))
  const active = () => api.current!.active!
  const wake = (id: string) => {
    runId = id
    emit('s', { type: 'wakeup_run_started', session_id: 's', run_id: id })
  }
  try {
    await act(async () => root.render(<Harness />))
    await act(async () => wake('w'))
    expect(active().entries[0]).toMatchObject({ kind: 'task_result', wakeup: true })
    await act(async () => emit('w', { type: 'text_delta', seq: 1, content: '已' }))
    complete = mode === 'completed'
    await act(async () => {
      if (mode === 'throw') streams.get('w')!.error(new TypeError('offline'))
      else streams.get('w')!.close()
    })
    expect(details).toBe(3)
    expect(requests).toHaveLength(1) // 不直接重连死循环
    if (mode !== 'completed') expect(active().entries.at(-1)).toMatchObject({ content: '已' })
    if (mode === 'replaced') await act(async () => wake('w2'))
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000) })
    if (mode === 'exhausted') {
      expect(requests.length).toBeGreaterThan(1)
      expect(requests.length).toBeLessThanOrEqual(4)
      expect(active().phase).toBe('interrupted')
      expect(active().entries.at(-2)).toMatchObject({ content: '已' })
      expect(active().entries.at(-1)).toMatchObject({ kind: 'notice', content: expect.stringContaining('重新打开') })
      expect(canSendInConversation(active()).ok).toBe(false)
      complete = true
      await act(async () => api.current!.onSelect('s'))
      expect(active().phase).toBe('idle')
      expect(canSendInConversation(active()).ok).toBe(true)
    } else if (mode === 'replaced') {
      expect(requests).toHaveLength(2)
      expect(active().activeRunId).toBe('w2')
    } else {
      if (mode !== 'completed') {
        expect(requests[1]).toBe('/api/v1/runs/w/events?after_seq=1')
        await act(async () => {
          emit('w', { type: 'text_delta', seq: 1, content: '已' })
          emit('w', { type: 'text_delta', seq: 2, content: '完成' })
        })
        expect(active().entries.at(-1)).toMatchObject({ content: '已完成' })
        complete = true
        await act(async () => emit('w', { type: 'done', seq: 3, status: 'completed' }))
      } else expect(requests).toHaveLength(1)
      expect(active()).toMatchObject({ phase: 'idle', activeRunId: null, runStatus: 'completed' })
      expect(active().entries).toHaveLength(2)
      expect(active().entries.at(-1)).toMatchObject({ content: '已完成' })
    }
  } finally {
    await act(async () => root.unmount())
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})

// 首发 POST 已交付首段后断线:不重复发送用户输入,仅用 GET 从已消费游标续读。
it('resumes an interrupted POST from the displayed text cursor', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  let posts = 0
  let resume = ''
  let post!: ReadableStreamDefaultController<Uint8Array>
  let get!: ReadableStreamDefaultController<Uint8Array>
  vi.stubGlobal('fetch', async (path: string) => {
    if (path.endsWith('/agents')) return Response.json([{ id: 'a', is_default: true }])
    if (path.endsWith('/models')) return Response.json({ models: [], default_model: 'm' })
    if (path.endsWith('/sessions')) return Response.json([])
    if (path.endsWith('/runs')) {
      posts++
      return new Response(new ReadableStream({ start(c) { post = c } }), {
        headers: { 'x-session-id': 's', 'x-run-id': 'r' },
      })
    }
    if (path.includes('/runs/r/events')) {
      resume = path
      return new Response(new ReadableStream({ start(c) { get = c } }))
    }
    return new Response(new ReadableStream())
  })
  const api: { current?: ReturnType<typeof useSessionManager> } = {}
  function Harness() {
    const manager = useSessionManager(true)
    useEffect(() => { api.current = manager })
    return null
  }
  const root = createRoot(document.createElement('div'))
  try {
    await act(async () => root.render(<Harness />))
    await act(async () => api.current!.onSend('问'))
    await act(async () => post.enqueue(new TextEncoder().encode('data: {"type":"text_delta","seq":1,"content":"答"}\n\n')))
    expect(api.current!.active?.entries.at(-1)).toMatchObject({ content: '答' })
    await act(async () => post.error(new TypeError('offline')))
    expect(resume).toBe('/api/v1/runs/r/events?after_seq=1')
    await act(async () => get.enqueue(new TextEncoder().encode('data: {"type":"text_delta","seq":2,"content":"案"}\n\n')))
    expect(api.current!.active?.entries.at(-1)).toMatchObject({ content: '答案' })
    expect(posts).toBe(1)
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})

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

// 场景:会话 URL 同步 —— 直达 /chat/s2 打开 s2、切换会话更新 URL、popstate 恢复、草稿首发 replace 为真实 id、删除替换到下一会话
it('syncs active session id with browser URL across deep link, select, popstate, draft send, and delete', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  window.history.replaceState(null, '', '/chat/s2')

  const sessions = [
    { id: 's1', agent_id: 'a1', title: '会话一', mode: 'sandbox', updated_at: '2026-12-20T10:00:00Z', created_at: '2026-12-20T10:00:00Z', latest_run_status: 'completed', active_run_id: null },
    { id: 's2', agent_id: 'a1', title: '会话二', mode: 'sandbox', updated_at: '2026-12-20T09:00:00Z', created_at: '2026-12-20T09:00:00Z', latest_run_status: 'completed', active_run_id: null },
  ]
  let currentSessions = [...sessions]

  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) return Response.json([{ id: 'a1', name: '助手', is_default: true }])
    if (path.endsWith('/sessions') && (!init?.method || init.method === 'GET')) {
      return Response.json(currentSessions)
    }
    if (path.endsWith('/runs') && init?.method === 'POST') {
      const created = {
        id: 's-new',
        agent_id: 'a1',
        title: '你好',
        mode: 'sandbox',
        updated_at: '2026-12-20T11:00:00Z',
        created_at: '2026-12-20T11:00:00Z',
        latest_run_status: 'completed',
        active_run_id: null,
      }
      currentSessions = [created, ...currentSessions]
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('data: {"type":"done"}\n\n'))
          controller.close()
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'content-type': 'text/event-stream', 'x-session-id': 's-new', 'x-run-id': 'r-new' },
      })
    }
    if (init?.method === 'DELETE') {
      const delId = path.split('/').pop()!
      currentSessions = currentSessions.filter((s) => s.id !== delId)
      return new Response(null, { status: 204 })
    }
    const id = path.split('/').pop()!
    const found = currentSessions.find((s) => s.id === id)
    if (!found) return Response.json({ detail: 'session not found' }, { status: 404 })
    return Response.json({ ...found, runs: [], background_tasks: [] })
  })

  const apiRef: { current: ReturnType<typeof useSessionManager> | null } = { current: null }
  function Harness() {
    const { route, navigate } = useRoute()
    const sessionId = route.page === 'chat' ? route.sessionId : undefined
    const m = useSessionManager(true, { sessionId, onNavigate: navigate })
    useEffect(() => {
      apiRef.current = m
    })
    return <div data-active={m.activeId ?? ''} />
  }

  const el = document.createElement('div')
  const root = createRoot(el)
  try {
    await act(async () => root.render(<Harness />))
    await flush()

    // 直达 /chat/s2:直接选中 s2(而不是第一条 s1),URL 保持 /chat/s2
    expect(apiRef.current!.activeId).toBe('s2')
    expect(window.location.pathname).toBe('/chat/s2')

    // 点击侧栏切换到 s1 → URL 更新为 /chat/s1
    await act(async () => apiRef.current!.onSelect('s1'))
    await flush()
    expect(apiRef.current!.activeId).toBe('s1')
    expect(window.location.pathname).toBe('/chat/s1')

    // 浏览器后退(popstate 到 /chat/s2)→ 切回 s2
    await act(async () => {
      window.history.replaceState(null, '', '/chat/s2')
      window.dispatchEvent(new PopStateEvent('popstate'))
    })
    await flush()
    expect(apiRef.current!.activeId).toBe('s2')

    // 新建草稿 → URL 为 /chat;首发消息拿到 X-Session-Id 后 replace 为 /chat/s-new
    await act(async () => apiRef.current!.onNew())
    expect(window.location.pathname).toBe('/chat')
    expect(apiRef.current!.active?.isDraft).toBe(true)

    await act(async () => apiRef.current!.onSend('你好'))
    await flush()
    expect(apiRef.current!.activeId).toBe('s-new')
    expect(window.location.pathname).toBe('/chat/s-new')

    // 删除当前激活会话 s-new → 自动切到下一条并把 URL 替换为 /chat/s1
    await act(async () => apiRef.current!.onDelete('s-new'))
    await flush()
    expect(apiRef.current!.activeId).toBe('s1')
    expect(window.location.pathname).toBe('/chat/s1')
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})

// 场景:直达已删除/不存在的会话链接 /chat/missing —— 显示错误提示并回退到最新会话 /chat/s1
it('shows an error and falls back to the latest session when deep-linking to a missing session', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  window.history.replaceState(null, '', '/chat/missing')

  const s1 = { id: 's1', agent_id: 'a1', title: '最新会话', mode: 'sandbox', updated_at: '2026-12-20T10:00:00Z', created_at: '2026-12-20T10:00:00Z', latest_run_status: 'completed', active_run_id: null }
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) return Response.json([{ id: 'a1', name: '助手', is_default: true }])
    if (path.endsWith('/sessions')) return Response.json([s1])
    if (path.endsWith('/sessions/s1')) return Response.json({ ...s1, runs: [], background_tasks: [] })
    return Response.json({ detail: 'session not found' }, { status: 404 })
  })

  const apiRef: { current: ReturnType<typeof useSessionManager> | null } = { current: null }
  function Harness() {
    const { route, navigate } = useRoute()
    const sessionId = route.page === 'chat' ? route.sessionId : undefined
    const m = useSessionManager(true, { sessionId, onNavigate: navigate })
    useEffect(() => {
      apiRef.current = m
    })
    return <div />
  }

  const el = document.createElement('div')
  const root = createRoot(el)
  try {
    await act(async () => root.render(<Harness />))
    await flush()
    expect(apiRef.current!.navigationError).toContain('不存在')
    expect(apiRef.current!.activeId).toBe('s1')
    expect(window.location.pathname).toBe('/chat/s1')
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})

// 场景:A2A 跳转到一个本地尚未收录的新建子会话(且处于其他 Agent 筛选态)—— 自动刷新列表、清空筛选、更新 URL 并打开子会话
it('refreshes session list, resets agent filter, and updates URL when jumping to a newly created A2A child session', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  window.history.replaceState(null, '', '/chat/s-parent')

  const parent = { id: 's-parent', agent_id: 'a-main', title: '主会话', mode: 'sandbox', updated_at: '2026-12-20T10:00:00Z', created_at: '2026-12-20T10:00:00Z', latest_run_status: 'completed', active_run_id: null }
  const child = { id: 's-child-new', agent_id: 'a-rev', title: '新 A2A 子会话', mode: 'sandbox', trigger: 'a2a', parent_session_id: 's-parent', parent_session_exists: true, updated_at: '2026-12-20T10:01:00Z', created_at: '2026-12-20T10:01:00Z', latest_run_status: 'completed', active_run_id: null }
  let listCalls = 0

  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) {
      return Response.json([
        { id: 'a-main', name: '主助手', is_default: true },
        { id: 'a-rev', name: '审查专家', is_default: false },
      ])
    }
    if (path.endsWith('/sessions')) {
      listCalls += 1
      return Response.json(listCalls === 1 ? [parent] : [child, parent])
    }
    if (path.endsWith('/sessions/s-child-new')) {
      return Response.json({ ...child, runs: [], background_tasks: [] })
    }
    return Response.json({ ...parent, runs: [], background_tasks: [] })
  })

  const apiRef: { current: ReturnType<typeof useSessionManager> | null } = { current: null }
  function Harness() {
    const { route, navigate } = useRoute()
    const sessionId = route.page === 'chat' ? route.sessionId : undefined
    const m = useSessionManager(true, { sessionId, onNavigate: navigate })
    useEffect(() => {
      apiRef.current = m
    })
    return <div />
  }

  const el = document.createElement('div')
  const root = createRoot(el)
  try {
    await act(async () => root.render(<Harness />))
    await flush()
    await act(async () => apiRef.current!.onFilterChange('a-main'))
    expect(apiRef.current!.agentFilter).toBe('a-main')

    await act(async () => {
      await apiRef.current!.onOpenLinkedSession('s-child-new')
    })
    await flush()
    expect(apiRef.current!.agentFilter).toBe('all')
    expect(apiRef.current!.activeId).toBe('s-child-new')
    expect(window.location.pathname).toBe('/chat/s-child-new')
    expect(apiRef.current!.navigationError).toBeNull()
  } finally {
    await act(async () => root.unmount())
    vi.unstubAllGlobals()
  }
})
