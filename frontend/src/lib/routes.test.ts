/*
routes.ts 单测:URL pathname ↔ 页面映射。每个页面一个路径,
刷新/直达按路径恢复;对话会话通过 /chat/:id 编码在 URL 中;未知路径兜底对话页(应用默认页)。
*/

import { expect, it } from 'vitest'

import { agentEditPath, chatSessionPath, parseRoute, skillDetailPath } from './routes'

// 场景 1:对话页是默认页 —— '/' 与 '/chat' 映射到无 sessionId 的对话页,'/chat/:id' 解析出 sessionId
it('maps /, /chat, and /chat/:id to the chat page', () => {
  expect(parseRoute('/')).toEqual({ page: 'chat' })
  expect(parseRoute('/chat')).toEqual({ page: 'chat' })
  expect(parseRoute('/chat/sess_1')).toEqual({ page: 'chat', sessionId: 'sess_1' })
  expect(parseRoute('/chat/sess_1/')).toEqual({ page: 'chat', sessionId: 'sess_1' })
  expect(chatSessionPath('sess_1')).toBe('/chat/sess_1')
  expect(parseRoute(chatSessionPath('a/b'))).toEqual({ page: 'chat', sessionId: 'a/b' })
  expect(parseRoute('/chat/%E0%A4%A')).toEqual({ page: 'chat', sessionId: '%E0%A4%A' })
})

// 场景 2:Agents 三视图各有路径:list / new / :id/edit,刷新可直达恢复
it('maps agents list, new and edit paths', () => {
  expect(parseRoute('/agents')).toEqual({ page: 'agents' })
  expect(parseRoute('/agents/new')).toEqual({ page: 'agent-new' })
  expect(parseRoute('/agents/agt_1/edit')).toEqual({ page: 'agent-edit', id: 'agt_1' })
})

// 场景 3:登录页独立路径,与应用内页面区分(未登录时 URL 也应是 /login)
it('maps /login to the login page', () => {
  expect(parseRoute('/login')).toEqual({ page: 'login' })
})

// 场景 4:未知路径与末尾斜杠兜底 —— 都归一到对话页,不白屏
it('falls back to chat for unknown paths and trailing slashes', () => {
  expect(parseRoute('/nope')).toEqual({ page: 'chat' })
  expect(parseRoute('/agents/')).toEqual({ page: 'agents' })
})

// 场景 5:Skills 两视图各有路径:list / :id 详情,刷新可直达恢复
it('maps skills list and detail paths', () => {
  expect(parseRoute('/skills')).toEqual({ page: 'skills' })
  expect(parseRoute('/skills/sk_1')).toEqual({ page: 'skill-detail', id: 'sk_1' })
  expect(skillDetailPath('sk_1')).toBe('/skills/sk_1')
  expect(parseRoute(skillDetailPath('a/b'))).toEqual({ page: 'skill-detail', id: 'a/b' })
})

// 场景 6:编辑路径生成与解析往返一致,id 含特殊字符也安全
it('round-trips agent edit paths', () => {
  expect(agentEditPath('agt_1')).toBe('/agents/agt_1/edit')
  expect(parseRoute(agentEditPath('a/b'))).toEqual({ page: 'agent-edit', id: 'a/b' })
})
