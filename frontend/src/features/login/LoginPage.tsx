/*
登录页(设计稿 K2EuEx 登录态 + qqS5j 注册态):居中 360px 列,
pill 输入框、黑色 pill 主按钮、红色错误行、底部模式切换链接、mono 版本页脚。
注册模式多「确认密码」框,前端校验(registerFormError)通过才发请求。
*/

import { useState, type FormEvent } from 'react'

import { Bot } from 'lucide-react'

import { login, register, registerFormError, setToken } from '@/lib/auth'
import type { User } from '@/lib/types'

type Mode = 'login' | 'register'

export function LoginPage({ onAuthed }: { onAuthed: (user: User) => void }) {
  const [mode, setMode] = useState<Mode>('login')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const isRegister = mode === 'register'

  async function submit(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setError(null)
    if (isRegister) {
      const local = registerFormError(username, password, confirm)
      if (local) {
        setError(local)
        return
      }
    }
    setBusy(true)
    try {
      const res = isRegister ? await register(username, password) : await login(username, password)
      setToken(res.access_token)
      onAuthed(res.user)
    } catch (err) {
      setError(err instanceof Error ? err.message : '请求失败,请重试')
    } finally {
      setBusy(false)
    }
  }

  function switchMode(next: Mode) {
    setMode(next)
    setError(null)
    setConfirm('')
  }

  const inputCls =
    'h-10 w-full rounded-full border border-border bg-card px-4 text-sm text-foreground placeholder:text-neutral-400 focus:border-neutral-400 focus:outline-none'

  return (
    <div className="relative flex h-dvh flex-col items-center justify-center bg-card">
      <div className="flex w-[360px] flex-col items-center gap-6">
        <div className="flex items-center gap-2">
          <Bot className="size-5 text-foreground" />
          <span className="font-heading text-base font-semibold text-foreground">Agent 平台</span>
        </div>
        <h1 className="font-heading text-[30px] font-medium text-foreground">
          {isRegister ? '注册账号' : '欢迎回来'}
        </h1>
        <p className="text-sm text-muted-foreground">
          {isRegister ? '创建账号以开始' : '登录你的账号以继续'}
        </p>
        <form onSubmit={submit} className="flex w-full flex-col gap-3">
          <input
            className={inputCls}
            value={username}
            onChange={(e) => setUsername(e.target.value)}
            placeholder="用户名"
            autoComplete="username"
          />
          <input
            className={inputCls}
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="密码"
            autoComplete={isRegister ? 'new-password' : 'current-password'}
          />
          {isRegister && (
            <input
              className={inputCls}
              type="password"
              value={confirm}
              onChange={(e) => setConfirm(e.target.value)}
              placeholder="确认密码"
              autoComplete="new-password"
            />
          )}
          <button
            type="submit"
            disabled={busy}
            className="h-10 w-full rounded-full bg-primary text-sm font-medium text-primary-foreground transition-colors hover:bg-neutral-900 disabled:opacity-60"
          >
            {isRegister ? '注册' : '登录'}
          </button>
        </form>
        {error && <p className="text-xs text-destructive">{error}</p>}
        <button
          type="button"
          onClick={() => switchMode(isRegister ? 'login' : 'register')}
          className="text-[13px] text-muted-foreground underline-offset-4 hover:text-foreground hover:underline"
        >
          {isRegister ? '已有账号?返回登录' : '没有账号?注册'}
        </button>
      </div>
      <div className="absolute bottom-6 left-0 right-0 text-center font-mono text-xs text-neutral-400">
        agt v0.1 · local
      </div>
    </div>
  )
}