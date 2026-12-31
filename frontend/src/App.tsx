/*
应用壳:鉴权门 + URL 路由。checking(有 token 先调 /auth/me 验真)→ 登录页 | 应用壳;
页面由路由决定(/chat · /agents · /agents/new · /agents/:id/edit),两页仍常驻挂载、
非活动页 CSS 隐藏 —— 切页不丢内存态(对话历史、流式中的 SSE 均保留)。
未登录访问应用路径先记下目标再跳 /login,登录后回跳;401 回调同样落回 /login。
*/

import { useEffect, useRef, useState } from 'react'

import { GlobalSidebar, type SidebarTab } from '@/components/layout/GlobalSidebar'
import { TooltipProvider } from '@/components/ui/tooltip'
import { AgentsPage } from '@/features/agents/AgentsPage'
import { ChatPage } from '@/features/chat/ChatPage'
import { SkillsPage } from '@/features/skills/SkillsPage'
import { LoginPage } from '@/features/login/LoginPage'
import { clearAttachmentCache } from '@/lib/api'
import { fetchMe, getToken, logout, setUnauthorizedHandler } from '@/lib/auth'
import { AGENTS_PATH, CHAT_PATH, LOGIN_PATH, SKILLS_PATH, chatSessionPath, useRoute } from '@/lib/routes'
import type { User } from '@/lib/types'

type AuthState =
  | { phase: 'checking' }
  | { phase: 'login' }
  | { phase: 'app'; user: User }

function App() {
  const { route, navigate } = useRoute()
  // 登录后要回跳的应用路径(未登录直达 /agents 或 /chat/:id 时记下,别丢)
  const returnTo = useRef<string | null>(null)
  // 记住最近一次对话页路径(含会话 id),切去 Agents/Skills 再点回「对话」Tab 时回到原会话
  const lastChatPath = useRef(CHAT_PATH)

  // 有 token 先进 checking 验真,无 token 直接登录页(避免先闪登录页再跳壳)
  const [auth, setAuth] = useState<AuthState>(
    () => (getToken() ? { phase: 'checking' } : { phase: 'login' }),
  )

  useEffect(() => {
    // 任何请求 401(token 过期/被登出)→ 统一回登录页
    setUnauthorizedHandler(() => {
      clearAttachmentCache()
      lastChatPath.current = CHAT_PATH
      setAuth({ phase: 'login' })
    })
    if (!getToken()) return
    fetchMe()
      .then((user) => setAuth({ phase: 'app', user }))
      .catch(() => setAuth({ phase: 'login' }))
    return () => setUnauthorizedHandler(undefined)
  }, [])

  const chatSessionId = route.page === 'chat' ? route.sessionId : undefined

  useEffect(() => {
    if (auth.phase === 'app' && route.page === 'chat') {
      lastChatPath.current = chatSessionId ? chatSessionPath(chatSessionId) : CHAT_PATH
    }
  }, [auth.phase, route.page, chatSessionId])

  // URL 与鉴权态对齐:未登录只许 /login;已登录把 / 与未知路径归一到 /chat(保留 /chat/:sessionId)
  useEffect(() => {
    if (auth.phase === 'login' && route.page !== 'login') {
      returnTo.current = window.location.pathname
      navigate(LOGIN_PATH, { replace: true })
    } else if (auth.phase === 'app' && route.page === 'chat') {
      const canonical = chatSessionId ? chatSessionPath(chatSessionId) : CHAT_PATH
      if (window.location.pathname !== canonical) {
        navigate(canonical, { replace: true })
      }
    } else if (auth.phase === 'app' && route.page === 'login') {
      navigate(returnTo.current ?? CHAT_PATH, { replace: true })
      returnTo.current = null
    }
  }, [auth.phase, route.page, chatSessionId, navigate])

  if (auth.phase === 'checking') return <div className="h-dvh bg-card" />
  if (auth.phase === 'login') {
    return (
      <LoginPage
        onAuthed={(user) => {
          setAuth({ phase: 'app', user })
          navigate(returnTo.current ?? CHAT_PATH, { replace: true })
          returnTo.current = null
        }}
      />
    )
  }

  const isChat = route.page === 'chat'
  const isSkills = route.page === 'skills' || route.page === 'skill-detail'
  const isAgents = !isChat && !isSkills && route.page !== 'login'
  const activeTab: SidebarTab = isChat ? 'chat' : isSkills ? 'skills' : 'agents'

  return (
    <TooltipProvider delayDuration={150}>
      <div className="flex h-dvh overflow-hidden">
        <GlobalSidebar
          activeTab={activeTab}
          onTabChange={(tab: SidebarTab) =>
            navigate(
              tab === 'agents'
                ? AGENTS_PATH
                : tab === 'skills'
                  ? SKILLS_PATH
                  : lastChatPath.current,
            )
          }
          user={auth.user}
          onLogout={() => {
            void logout()
            clearAttachmentCache()
            lastChatPath.current = CHAT_PATH
            setAuth({ phase: 'login' })
            navigate(LOGIN_PATH, { replace: true })
          }}
        />
        <div className={isChat ? 'flex min-w-0 flex-1' : 'hidden'}>
          <ChatPage tabActive={isChat} sessionId={chatSessionId} onNavigate={navigate} />
        </div>
        <div className={isAgents ? 'flex min-w-0 flex-1' : 'hidden'}>
          <AgentsPage route={route} tabActive={isAgents} onNavigate={navigate} />
        </div>
        <div className={isSkills ? 'flex min-w-0 flex-1' : 'hidden'}>
          <SkillsPage route={route} tabActive={isSkills} onNavigate={navigate} />
        </div>
      </div>
    </TooltipProvider>
  )
}

export default App
