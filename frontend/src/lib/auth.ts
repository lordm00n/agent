/*
鉴权客户端:token 存 localStorage,login/register/logout/me 走 /api/v1/auth。
authedFetch 是受保护路由的唯一入口 —— 自动带 Bearer,收到 401 清 token
并触发统一回调(App 据此回登录页);login/register 自身的业务错误不触发,
避免误清正在输入的表单。
*/

import type { AuthResponse, User } from './types'

const TOKEN_KEY = 'agt_token'

let onUnauthorized: (() => void) | undefined

export function setUnauthorizedHandler(fn: (() => void) | undefined) {
  onUnauthorized = fn
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(token: string) {
  localStorage.setItem(TOKEN_KEY, token)
}

export function clearToken() {
  localStorage.removeItem(TOKEN_KEY)
}

/** 受保护路由统一入口:带 Bearer;401 时清 token 并通知 App 回登录页。 */
export async function authedFetch(path: string, init?: RequestInit): Promise<Response> {
  const token = getToken()
  const headers = { ...init?.headers, authorization: token ? `Bearer ${token}` : '' }
  const res = await fetch(path, { ...init, headers })
  if (res.status === 401) {
    clearToken()
    onUnauthorized?.()
  }
  return res
}

/** 后端错误统一 {detail},取不到用状态码兜底。 */
async function errorMessage(res: Response): Promise<string> {
  const body = await res.json().catch(() => null)
  return body?.detail ?? `请求失败(${res.status})`
}

async function submitCredentials(path: string, username: string, password: string): Promise<AuthResponse> {
  const res = await fetch(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

export function login(username: string, password: string) {
  return submitCredentials('/api/v1/auth/login', username, password)
}

export function register(username: string, password: string) {
  return submitCredentials('/api/v1/auth/register', username, password)
}

/** GET /auth/me:token 有效性探测(App 启动时用);失败抛错由调用方回登录页。 */
export async function fetchMe(): Promise<User> {
  const res = await authedFetch('/api/v1/auth/me')
  if (!res.ok) throw new Error(await errorMessage(res))
  return res.json()
}

/** POST /auth/logout:尽力撤销 token,成败都清本地(后端幂等 204)。 */
export async function logout() {
  await authedFetch('/api/v1/auth/logout', { method: 'POST' }).catch(() => null)
  clearToken()
}

/** 注册表单前端校验:不满足返回文案,通过返回 null(后端 schema 是最终防线)。 */
export function registerFormError(username: string, password: string, confirm: string): string | null {
  if (username.length < 3) return '用户名至少 3 个字符'
  if (password.length < 8) return '密码至少 8 位'
  if (password !== confirm) return '两次输入的密码不一致'
  return null
}