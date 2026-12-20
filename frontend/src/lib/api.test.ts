/*
api.ts 单测:验证 SSE 解析契约(按 `\n\n` 切帧、跨 chunk 半帧缓冲、data: 行解析、心跳注释忽略)、
startRun 读取响应头 X-Session-Id/X-Run-Id 并流式回调、subscribeRunEvents 的 after_seq 订阅,
以及 sessions 列表/详情/cancel/删除的请求形态。后端序列化见 backend/server/agent/events.py。
*/

import { expect, it, vi } from 'vitest'

import {
  cancelRun,
  consumeSseChunk,
  createAgent,
  deleteAgent,
  deleteSession,
  discardSkillDraft,
  fetchAgent,
  fetchLocalDirectories,
  fetchSessionDetail,
  fetchSessions,
  parseSseFrame,
  publishSkill,
  saveSkillDraftFile,
  startRun,
  subscribeRunEvents,
  updateAgent,
} from './api'

function sseResponse(body: string, headers: Record<string, string> = {}): Response {
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        // 故意切成不完整 chunk,验证跨 chunk 缓冲在真实流里也成立
        controller.enqueue(new TextEncoder().encode(body.slice(0, 30)))
        controller.enqueue(new TextEncoder().encode(body.slice(30)))
        controller.close()
      },
    }),
    { status: 200, headers: { 'content-type': 'text/event-stream', ...headers } },
  )
}

// 保存、发布、丢弃草稿和删除 Agent 必须携带页面版本,冲突时展示后端恢复提示。
it('sends preconditions for draft and agent writes', async () => {
  const fetchMock = vi.fn().mockImplementation(() =>
    Promise.resolve(new Response(JSON.stringify({ detail: '请刷新后重试' }), { status: 409 })),
  )
  vi.stubGlobal('fetch', fetchMock)
  try {
    await expect(saveSkillDraftFile('s', 'a.txt', 'hi', 2, 'd')).rejects.toThrow('请刷新后重试')
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ content: 'hi', revision: 2, draft_id: 'd' })
    await expect(publishSkill('s', 'd', 2)).rejects.toThrow('请刷新后重试')
    expect(fetchMock.mock.calls[1][0]).toBe('/api/v1/skills/s/publish?draft_id=d&revision=2')
    await expect(discardSkillDraft('s', 'd', 2)).rejects.toThrow('请刷新后重试')
    expect(fetchMock.mock.calls[2][0]).toBe('/api/v1/skills/s/draft?draft_id=d&revision=2')
    await expect(deleteAgent('a', 'rev')).rejects.toThrow('请刷新后重试')
    expect(fetchMock.mock.calls[3][0]).toBe('/api/v1/agents/a?expected_revision=rev')
  } finally {
    vi.unstubAllGlobals()
  }
})

// 场景 1:完整一帧(data: JSON + \n\n)应解析出带 seq 的事件
it('parses a complete frame into an event', () => {
  const { events, rest } = consumeSseChunk('data: {"type":"text_delta","seq":1,"content":"你好"}\n\n')
  expect(events).toEqual([{ type: 'text_delta', seq: 1, content: '你好' }])
  expect(rest).toBe('')
})

// 场景 2:帧被网络 chunk 切断 —— 半帧留在缓冲区不解析,补齐后才能出事件
it('buffers half frames across chunks', () => {
  const first = consumeSseChunk('data: {"type":"tool_st')
  expect(first.events).toEqual([])
  expect(first.rest).toBe('data: {"type":"tool_st')

  const second = consumeSseChunk(first.rest + 'art","seq":1,"id":"t1","name":"read_file","args":{}}\n\n')
  expect(second.events).toEqual([{ type: 'tool_start', seq: 1, id: 't1', name: 'read_file', args: {} }])
  expect(second.rest).toBe('')
})

// 场景 3:一次到达多帧按顺序全部解析;心跳注释行(: ping)被忽略;缓冲保留末尾半帧
it('parses multiple frames in one chunk, ignores heartbeat, keeps trailing partial', () => {
  const chunk =
    ': ping\n\n' +
    'data: {"type":"text_delta","seq":1,"content":"a"}\n\n' +
    'data: {"type":"text_delta","seq":2,"content":"b"}\n\n' +
    'data: {"type":"do'
  const { events, rest } = consumeSseChunk(chunk)
  expect(events.map((e) => (e.type === 'text_delta' ? e.content : ''))).toEqual(['a', 'b'])
  expect(rest).toBe('data: {"type":"do')
})

// 场景 4:单帧解析 —— data: 前缀剥离;done 已瘦身(只有 seq/status);非法 JSON 与注释行跳过不炸
it('parseSseFrame strips data: prefix and skips invalid JSON', () => {
  expect(parseSseFrame('data: {"type":"done","seq":3,"status":"completed"}')).toEqual({
    type: 'done',
    seq: 3,
    status: 'completed',
  })
  expect(parseSseFrame('data: not-json')).toBeNull()
  expect(parseSseFrame(': ping')).toBeNull()
})

// 场景 5:startRun 流开始前 HTTP 错误(agent 不存在,404 {detail})应抛错并带上 detail 文案
it('startRun throws with backend detail on HTTP error before stream', async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ detail: 'agent not found' }), { status: 404 }),
  )
  vi.stubGlobal('fetch', fetchMock)

  await expect(startRun('agt_x', null, 'hi', () => {})).rejects.toThrow('agent not found')
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents/agt_x/runs',
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ content: 'hi' }) }),
  )
  vi.unstubAllGlobals()
})

// 场景 6:startRun 从响应头读回 session/run id(onStart 在流开始时即回调),事件按序透传 onEvent
it('startRun reports ids from headers and dispatches events in order', async () => {
  const body =
    'data: {"type":"text_delta","seq":1,"content":"hi"}\n\n' +
    'data: {"type":"done","seq":2,"status":"completed"}\n\n'
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(sseResponse(body, { 'x-session-id': 's1', 'x-run-id': 'r1' })),
  )

  const received: string[] = []
  let started: { sessionId: string; runId: string } | null = null
  const ids = await startRun('agt_x', null, 'hi', (e) => received.push(e.type), {
    onStart: (s, r) => {
      started = { sessionId: s, runId: r }
    },
  })
  expect(ids).toEqual({ sessionId: 's1', runId: 'r1' })
  expect(started).toEqual({ sessionId: 's1', runId: 'r1' })
  expect(received).toEqual(['text_delta', 'done'])
  vi.unstubAllGlobals()
})

// 场景 7:subscribeRunEvents 以 after_seq 订阅重放流;cancelRun POST 并返回终局状态
it('subscribes run events with after_seq and cancels a run', async () => {
  const fetchMock = vi.fn().mockImplementation(async (path: string) => {
    if (path.startsWith('/api/v1/runs/r1/events')) {
      return sseResponse('data: {"type":"cancelled","seq":2}\n\n')
    }
    return new Response(JSON.stringify({ id: 'r1', session_id: 's1', status: 'cancelled' }), { status: 200 })
  })
  vi.stubGlobal('fetch', fetchMock)

  const received: string[] = []
  await subscribeRunEvents('r1', 1, (e) => received.push(e.type))
  expect(received).toEqual(['cancelled'])
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/runs/r1/events?after_seq=1',
    expect.objectContaining({ method: 'GET' }),
  )
  const status = await cancelRun('r1')
  expect(status).toEqual({ id: 'r1', session_id: 's1', status: 'cancelled' })
  vi.unstubAllGlobals()
})

// 读流故障是可重试的传输错误,不能作为终局传给聊天状态或覆盖最后一个真实游标
it('keeps transport failures out of the run sequence', async () => {
  const body =
    'data: {"type":"text_delta","seq":2,"content":"hi"}\n\n' +
    'event: stream_error\ndata: {"type":"stream_error","message":"请刷新重试","retryable":true}\n\n'
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(sseResponse(body)))
  const received: number[] = []
  try {
    await expect(subscribeRunEvents('r1', 1, (e) => received.push(e.seq))).rejects.toThrow('请刷新重试')
    expect(received).toEqual([2])
  } finally {
    vi.unstubAllGlobals()
  }
})

// 场景 8:sessions 列表/详情/删除的请求形态:列表带 agent_id 过滤、详情 GET、删除 DELETE
it('fetches session list/detail and deletes a session', async () => {
  const fetchMock = vi.fn().mockImplementation(async (path: string, init?: RequestInit) => {
    if (init?.method === 'DELETE') return new Response(null, { status: 204 })
    if (path.includes('/api/v1/sessions/s1')) {
      return new Response(JSON.stringify({ id: 's1', agent_id: 'a1', title: 't', runs: [] }), { status: 200 })
    }
    return new Response(JSON.stringify([{ id: 's1' }]), { status: 200 })
  })
  vi.stubGlobal('fetch', fetchMock)

  expect(await fetchSessions('a1')).toEqual([{ id: 's1' }])
  expect(fetchMock).toHaveBeenCalledWith('/api/v1/sessions?agent_id=a1', expect.anything())
  expect((await fetchSessionDetail('s1')).id).toBe('s1')
  await deleteSession('s1')
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/sessions/s1',
    expect.objectContaining({ method: 'DELETE' }),
  )
  vi.unstubAllGlobals()
})

// 场景 9:createAgent 应以 {name, agents_md} POST /api/v1/agents 并返回创建结果
it('createAgent posts payload and returns the created agent', async () => {
  const created = { id: 'agt_x', name: '翻译官', agents_md_hash: 'h', agents_md: '你负责翻译', is_default: false }
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(created), { status: 201 }))
  vi.stubGlobal('fetch', fetchMock)

  const agent = await createAgent('翻译官', '你负责翻译')
  expect(agent).toEqual(created)
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents',
    expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ name: '翻译官', agents_md: '你负责翻译' }),
    }),
  )
  vi.unstubAllGlobals()
})

// 场景 9.5:fetchAgent 单查 GET /api/v1/agents/{id},返回带 AGENTS.md 正文的详情
it('fetchAgent gets a single agent detail', async () => {
  const detail = { id: 'agt_x', name: '翻译官', agents_md_hash: 'h', agents_md: '# hi', is_default: false }
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(detail), { status: 200 }))
  vi.stubGlobal('fetch', fetchMock)

  expect(await fetchAgent('agt_x')).toEqual(detail)
  expect(fetchMock).toHaveBeenCalledWith('/api/v1/agents/agt_x', expect.anything())
  vi.unstubAllGlobals()
})

// 场景 10:CRUD 的 HTTP 错误(404 agent 不存在等)信息取后端 {detail},页面直接展示
it('agent CRUD errors surface backend detail', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn().mockImplementation(async () =>
      new Response(JSON.stringify({ detail: 'agent not found' }), { status: 404 }),
    ),
  )
  await expect(updateAgent('agt_x', { name: 'n' })).rejects.toThrow('agent not found')
  await expect(deleteAgent('agt_x')).rejects.toThrow('agent not found')
  vi.unstubAllGlobals()
})

// 场景 11:updateAgent 用 PATCH 且请求体只含传入字段(后端 exclude_unset 语义)
it('updateAgent patches only provided fields', async () => {
  const fetchMock = vi.fn().mockResolvedValue(
    new Response(JSON.stringify({ id: 'a', name: 'n', agents_md_hash: '', is_default: false }), { status: 200 }),
  )
  vi.stubGlobal('fetch', fetchMock)

  await updateAgent('a', { name: '新名', local_dirs: ['/work/a'] })
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents/a',
    expect.objectContaining({ method: 'PATCH', body: JSON.stringify({ name: '新名', local_dirs: ['/work/a'] }) }),
  )
  vi.unstubAllGlobals()
})

// 场景 11.5:createAgent 与 updateAgent 透传 orchestration_targets
it('forwards orchestration_targets in createAgent and updateAgent', async () => {
  const fetchMock = vi.fn().mockImplementation(() =>
    Promise.resolve(
      new Response(JSON.stringify({ id: 'a', name: '主', agents_md_hash: '', is_default: false, orchestration_targets: [] }), { status: 200 }),
    ),
  )
  vi.stubGlobal('fetch', fetchMock)
  try {
    await createAgent('主', '', [], [], ['t1', 't2'])
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      name: '主',
      agents_md: '',
      orchestration_targets: ['t1', 't2'],
    })
    await updateAgent('a', { orchestration_targets: ['t2'], expected_revision: 'rev1' })
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      orchestration_targets: ['t2'],
      expected_revision: 'rev1',
    })
  } finally {
    vi.unstubAllGlobals()
  }
})

// 场景 12:fetchLocalDirectories 透传 path 与 show_hidden 查询参数;startRun 透传 Local mode 与 workspace_dir
it('fetches local directories and forwards local mode in startRun', async () => {
  const fetchMock = vi.fn().mockImplementation(async (path: string) => {
    if (path.startsWith('/api/v1/local/directories')) {
      return new Response(JSON.stringify({ current: '/work', parent: '/', directories: [] }), { status: 200 })
    }
    return sseResponse('data: {"type":"done","seq":1,"status":"completed"}\n\n', {
      'x-session-id': 's-loc',
      'x-run-id': 'r-loc',
    })
  })
  vi.stubGlobal('fetch', fetchMock)

  const dirRes = await fetchLocalDirectories('/work', true)
  expect(dirRes.current).toBe('/work')
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/local/directories?path=%2Fwork&show_hidden=true',
    expect.anything(),
  )

  await startRun('agt_1', null, 'hello', () => {}, { mode: 'local', workspaceDir: '/work/proj' })
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents/agt_1/runs',
    expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ content: 'hello', mode: 'local', workspace_dir: '/work/proj' }),
    }),
  )
  vi.unstubAllGlobals()
})
