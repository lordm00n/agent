/*
api.ts 单测:验证 SSE 流式解析契约 —— 按 `\n\n` 切帧、跨 chunk 半帧缓冲、
data: 行 JSON 解析,以及 HTTP 错误(404 detail)在流开始前抛错。
后端序列化见 backend/server/agent/events.py 的 to_sse。
*/

import { expect, it, vi } from 'vitest'

import {
  consumeSseChunk,
  createAgent,
  deleteAgent,
  parseSseFrame,
  streamChat,
  updateAgent,
} from './api'

// 场景 1:完整一帧(data: JSON + \n\n)应解析出对应事件
it('parses a complete frame into an event', () => {
  const { events, rest } = consumeSseChunk(
    'data: {"type":"text_delta","content":"你好"}\n\n',
  )
  expect(events).toEqual([{ type: 'text_delta', content: '你好' }])
  expect(rest).toBe('')
})

// 场景 2:帧被网络 chunk 切断 —— 半帧留在缓冲区不解析,补齐后才能出事件
it('buffers half frames across chunks', () => {
  const first = consumeSseChunk('data: {"type":"tool_st')
  expect(first.events).toEqual([])
  expect(first.rest).toBe('data: {"type":"tool_st')

  const second = consumeSseChunk(
    first.rest + 'art","id":"t1","name":"read_file","args":{}}\n\n',
  )
  expect(second.events).toEqual([
    { type: 'tool_start', id: 't1', name: 'read_file', args: {} },
  ])
  expect(second.rest).toBe('')
})

// 场景 3:一次到达多帧应按顺序全部解析,缓冲保留末尾半帧
it('parses multiple frames in one chunk and keeps trailing partial', () => {
  const chunk =
    'data: {"type":"text_delta","content":"a"}\n\n' +
    'data: {"type":"text_delta","content":"b"}\n\n' +
    'data: {"type":"do'
  const { events, rest } = consumeSseChunk(chunk)
  expect(events.map((e) => (e.type === 'text_delta' ? e.content : ''))).toEqual([
    'a',
    'b',
  ])
  expect(rest).toBe('data: {"type":"do')
})

// 场景 4:单帧解析 —— data: 前缀剥离,非法 JSON 帧跳过不炸(容错:坏帧不应中断整个流)
it('parseSseFrame strips data: prefix and skips invalid JSON', () => {
  expect(parseSseFrame('data: {"type":"done","messages":[]}')).toEqual({
    type: 'done',
    messages: [],
  })
  expect(parseSseFrame('data: not-json')).toBeNull()
  expect(parseSseFrame(': keepalive')).toBeNull()
})

// 场景 5:流开始前 HTTP 错误(如 agent 已删,后端 404 {detail})应抛错并带上 detail 文案
it('streamChat throws with backend detail on HTTP error before stream', async () => {
  const res = new Response(JSON.stringify({ detail: 'agent not found' }), {
    status: 404,
  })
  const fetchMock = vi.fn().mockResolvedValue(res)
  vi.stubGlobal('fetch', fetchMock)

  await expect(streamChat('agt_x', [{ role: 'user', content: 'hi' }], () => {})).rejects.toThrow(
    'agent not found',
  )
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents/agt_x/chat',
    expect.objectContaining({ method: 'POST' }),
  )
  vi.unstubAllGlobals()
})

// 场景 6:正常 SSE 流应按到达顺序回调 onEvent,done 事件的 messages 原样透传
it('streamChat dispatches events in order', async () => {
  const body =
    'data: {"type":"text_delta","content":"hi"}\n\n' +
    'data: {"type":"done","messages":[{"role":"user","content":"hi"}]}\n\n'
  const res = new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        // 故意切成不完整 chunk,验证跨 chunk 缓冲在真实流里也成立
        controller.enqueue(new TextEncoder().encode(body.slice(0, 30)))
        controller.enqueue(new TextEncoder().encode(body.slice(30)))
        controller.close()
      },
    }),
    { status: 200, headers: { 'content-type': 'text/event-stream' } },
  )
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(res))

  const received: string[] = []
  await streamChat('agt_x', [{ role: 'user', content: 'hi' }], (e) =>
    received.push(e.type),
  )
  expect(received).toEqual(['text_delta', 'done'])
  vi.unstubAllGlobals()
})

// 场景 7:createAgent 应以 {name, system_prompt} POST /api/v1/agents 并返回创建结果
it('createAgent posts payload and returns the created agent', async () => {
  const created = { id: 'agt_x', name: '翻译官', system_prompt: '你负责翻译', is_default: false }
  const fetchMock = vi
    .fn()
    .mockResolvedValue(new Response(JSON.stringify(created), { status: 201 }))
  vi.stubGlobal('fetch', fetchMock)

  const agent = await createAgent('翻译官', '你负责翻译')
  expect(agent).toEqual(created)
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents',
    expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ name: '翻译官', system_prompt: '你负责翻译' }),
    }),
  )
  vi.unstubAllGlobals()
})

// 场景 8:CRUD 的 HTTP 错误(404 agent 不存在等)信息取后端 {detail},页面直接展示
it('agent CRUD errors surface backend detail', async () => {
  vi.stubGlobal(
    'fetch',
    // 每次调用返回新 Response:同一个 Response 的 body 只能读一次,复用会拿到空 body
    vi.fn().mockImplementation(async () =>
      new Response(JSON.stringify({ detail: 'agent not found' }), { status: 404 }),
    ),
  )
  await expect(updateAgent('agt_x', { name: 'n' })).rejects.toThrow('agent not found')
  await expect(deleteAgent('agt_x')).rejects.toThrow('agent not found')
  vi.unstubAllGlobals()
})

// 场景 9:updateAgent 用 PATCH 且请求体只含传入字段(后端 exclude_unset 语义)
it('updateAgent patches only provided fields', async () => {
  const fetchMock = vi
    .fn()
    .mockResolvedValue(
      new Response(
        JSON.stringify({ id: 'a', name: 'n', system_prompt: '', is_default: false }),
        { status: 200 },
      ),
    )
  vi.stubGlobal('fetch', fetchMock)

  await updateAgent('a', { name: '新名' })
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents/a',
    expect.objectContaining({
      method: 'PATCH',
      body: JSON.stringify({ name: '新名' }),
    }),
  )
  vi.unstubAllGlobals()
})
