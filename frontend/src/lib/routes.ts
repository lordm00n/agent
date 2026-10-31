/*
前端路由:URL pathname ↔ 页面。原生 History API(pushState/popstate)驱动,
不引入路由库。每个页面一个路径,刷新/直达可按路径恢复:
  /login 登录 · /chat 对话 · /agents 列表 · /agents/new 新建 · /agents/:id/edit 编辑 · /skills 列表 · /skills/:id 详情
'/' 与未知路径兜底 /chat(应用默认页)。会话只存内存,刻意不进 URL。
*/

import { useCallback, useEffect, useState } from 'react'

export type Route =
  | { page: 'login' }
  | { page: 'chat' }
  | { page: 'agents' }
  | { page: 'agent-new' }
  | { page: 'agent-edit'; id: string }
  | { page: 'skills' }
  | { page: 'skill-detail'; id: string }

export const CHAT_PATH = '/chat'
export const LOGIN_PATH = '/login'
export const AGENTS_PATH = '/agents'
export const AGENT_NEW_PATH = '/agents/new'
export const SKILLS_PATH = '/skills'

export function skillDetailPath(id: string): string {
  return `/skills/${encodeURIComponent(id)}`
}

export function agentEditPath(id: string): string {
  return `/agents/${encodeURIComponent(id)}/edit`
}

export function parseRoute(pathname: string): Route {
  const path = pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname
  if (path === '/login') return { page: 'login' }
  if (path === '/agents') return { page: 'agents' }
  if (path === '/agents/new') return { page: 'agent-new' }
  const edit = /^\/agents\/([^/]+)\/edit$/.exec(path)
  if (edit) return { page: 'agent-edit', id: decodeURIComponent(edit[1]) }
  if (path === '/skills') return { page: 'skills' }
  const skill = /^\/skills\/([^/]+)$/.exec(path)
  if (skill) return { page: 'skill-detail', id: decodeURIComponent(skill[1]) }
  return { page: 'chat' }
}

/** 当前路由 + 导航:pushState 换 URL,监听 popstate 让浏览器前进/后退生效。 */
export function useRoute(): {
  route: Route
  navigate: (path: string, opts?: { replace?: boolean }) => void
} {
  const [pathname, setPathname] = useState(() => window.location.pathname)

  useEffect(() => {
    const onPopState = () => setPathname(window.location.pathname)
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  const navigate = useCallback((path: string, opts?: { replace?: boolean }) => {
    if (opts?.replace) window.history.replaceState(null, '', path)
    else window.history.pushState(null, '', path)
    setPathname(window.location.pathname)
  }, [])

  return { route: parseRoute(pathname), navigate }
}
