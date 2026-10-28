/*
auth.ts 单测:token 存取、authedFetch 的 Bearer 头与统一 401 回调、
login/register 的业务错误不触发 401 回调,以及注册表单的三条前端校验。
*/

import { beforeEach, expect, it, vi } from 'vitest'

import {
  authedFetch,
  clearToken,
  getToken,
  login,
  register,
  registerFormError,
  setToken,
  setUnauthorizedHandler,
} from './auth'

beforeEach(() => {
  localStorage.clear()
  vi.unstubAllGlobals()
  setUnauthorizedHandler(undefined)
})

// 场景 1:token 存取 —— set 后可读,clear 后归空(App 的鉴权门依赖它)
it('stores and clears the token in localStorage', () => {
  expect(getToken()).toBeNull()
  setToken('jwt-1')
  expect(getToken()).toBe('jwt-1')
  clearToken()
  expect(getToken()).toBeNull()
})

// 场景 2:authedFetch 自动带 Authorization: Bearer(受保护路由的唯一入口)
it('authedFetch attaches the stored token as a Bearer header', async () => {
  setToken('jwt-1')
  const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 200 }))
  vi.stubGlobal('fetch', fetchMock)

  await authedFetch('/api/v1/agents')
  expect(fetchMock).toHaveBeenCalledWith(
    '/api/v1/agents',
    expect.objectContaining({ headers: { authorization: 'Bearer jwt-1' } }),
  )
})

// 场景 3:authedFetch 收到 401 —— 清 token 并触发统一回调(App 回登录页),响应原样返回
it('authedFetch clears the token and fires the callback on 401', async () => {
  setToken('jwt-1')
  const onUnauthorized = vi.fn()
  setUnauthorizedHandler(onUnauthorized)
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(null, { status: 401 })))

  const res = await authedFetch('/api/v1/agents')
  expect(res.status).toBe(401)
  expect(getToken()).toBeNull()
  expect(onUnauthorized).toHaveBeenCalledTimes(1)
})

// 场景 4:login/register 是「主动提交凭证」,401/409 是业务错误 —— 不清 token、不触发 401 回调
it.each([
  ['login', login, 401, 'invalid credentials'],
  ['register', register, 409, 'username already exists'],
] as const)('%s business errors do not trigger the 401 callback', async (_name, fn, status, detail) => {
  const onUnauthorized = vi.fn()
  setUnauthorizedHandler(onUnauthorized)
  vi.stubGlobal(
    'fetch',
    vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail }), { status })),
  )

  await expect(fn('alice', 'password123')).rejects.toThrow(detail)
  expect(onUnauthorized).not.toHaveBeenCalled()
})

// 场景 5:注册表单前端校验 —— 用户名/密码长度与两次密码一致,不满足不发请求
it('registerFormError validates username, password and confirmation', () => {
  expect(registerFormError('ab', 'password123', 'password123')).toBe('用户名至少 3 个字符')
  expect(registerFormError('alice', 'short', 'short')).toBe('密码至少 8 位')
  expect(registerFormError('alice', 'password123', 'password124')).toBe('两次输入的密码不一致')
  expect(registerFormError('alice', 'password123', 'password123')).toBeNull()
})
