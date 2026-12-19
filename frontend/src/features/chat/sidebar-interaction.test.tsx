/*
侧边栏折叠、悬浮抽屉与对话搜索交互测试(对齐设计稿 Thxck / U3RO2D / IXHHM / aieba):
覆盖全局侧栏 240px ↔ 64px 折叠持久化、对话列表栏取消固定收起 / 热区悬浮弹出 / 搜索聚焦防误收 / 重新固定,
以及搜索实时过滤、空搜索态与一键清空。
*/

import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { GlobalSidebar } from '@/components/layout/GlobalSidebar'
import { TooltipProvider } from '@/components/ui/tooltip'
import { ChatPage } from './ChatPage'

function mount(node: React.ReactNode) {
  const el = document.createElement('div')
  document.body.appendChild(el)
  const root = createRoot(el)
  return {
    el,
    render: async (next: React.ReactNode = node) => {
      await act(async () => {
        root.render(<TooltipProvider delayDuration={0}>{next}</TooltipProvider>)
      })
    },
    unmount: async () => {
      await act(async () => root.unmount())
      el.remove()
    },
  }
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  window.localStorage.clear()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  window.localStorage.clear()
})

// 场景 1:全局侧边栏折叠与展开 —— 收起后仅保留图标与头像、隐藏标题与版本号并持久化到 localStorage,再次点击可展开
it('collapses and expands GlobalSidebar while persisting state to localStorage', async () => {
  const m = mount(
    <GlobalSidebar
      activeTab="chat"
      onTabChange={() => {}}
      user={{ id: 'u1', username: 'lordmoon' }}
      onLogout={() => {}}
    />,
  )
  try {
    await m.render()
    const aside = () => m.el.querySelector('aside[aria-label="全局导航"]')!
    expect(aside().getAttribute('data-collapsed')).toBe('false')
    expect(aside().textContent).toContain('Agent 平台')
    expect(aside().textContent).toContain('agt v0.1 · local')

    await act(async () => {
      m.el.querySelector<HTMLButtonElement>('button[aria-label="收起侧边栏"]')!.click()
    })
    expect(aside().getAttribute('data-collapsed')).toBe('true')
    expect(aside().textContent).not.toContain('Agent 平台')
    expect(aside().textContent).not.toContain('agt v0.1 · local')
    expect(window.localStorage.getItem('agent.globalSidebarCollapsed')).toBe('1')

    await act(async () => {
      m.el.querySelector<HTMLButtonElement>('button[aria-label="展开侧边栏"]')!.click()
    })
    expect(aside().getAttribute('data-collapsed')).toBe('false')
    expect(aside().textContent).toContain('Agent 平台')
    expect(window.localStorage.getItem('agent.globalSidebarCollapsed')).toBe('0')
  } finally {
    await m.unmount()
  }
})

// 场景 2:对话列表栏取消固定收起、热区悬浮弹出、搜索聚焦防误收、移出自动收起与点击「固定」常驻
it('collapses chat sidebar, opens floating drawer on hotzone hover, locks while searching, and re-pins', async () => {
  vi.useFakeTimers()
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) {
      return Response.json([
        { id: 'a1', name: '代码审查员', agents_md_hash: 'h1', is_default: true },
        { id: 'a2', name: '翻译官', agents_md_hash: 'h2', is_default: false },
      ])
    }
    if (path.endsWith('/sessions')) {
      return Response.json([
        { id: 's1', agent_id: 'a1', title: '审查并发逻辑', mode: 'sandbox', updated_at: '2026-12-20T00:00:00Z', created_at: '2026-12-20T00:00:00Z', latest_run_status: 'completed', active_run_id: null },
        { id: 's2', agent_id: 'a2', title: 'README 翻译', mode: 'sandbox', updated_at: '2026-12-19T00:00:00Z', created_at: '2026-12-19T00:00:00Z', latest_run_status: 'completed', active_run_id: null },
      ])
    }
    return Response.json({ id: 's1', agent_id: 'a1', title: '审查并发逻辑', mode: 'sandbox', runs: [], background_tasks: [] })
  })

  const m = mount(<ChatPage tabActive onNavigate={() => {}} />)
  try {
    await m.render()
    await act(async () => {
      await Promise.resolve()
    })

    // 初始处于固定态
    expect(m.el.querySelector('aside[data-floating="false"]')).not.toBeNull()
    expect(m.el.querySelector('[data-testid="chat-sidebar-hotzone"]')).toBeNull()

    // 点击「取消固定并收起」→ 完全收起,出现热区与顶栏兜底按钮
    await act(async () => {
      m.el.querySelector<HTMLButtonElement>('button[aria-label="取消固定并收起"]')!.click()
    })
    expect(m.el.querySelector('aside[aria-label="对话列表"]')).toBeNull()
    expect(m.el.querySelector('[data-testid="chat-sidebar-hotzone"]')).not.toBeNull()
    expect(m.el.querySelector('button[aria-label="展开对话列表"]')).not.toBeNull()
    expect(window.localStorage.getItem('agent.chatSidebarPinned')).toBe('0')

    // 移入左侧热区,120ms 后弹出悬浮抽屉
    const hotzone = m.el.querySelector('[data-testid="chat-sidebar-hotzone"]')!
    await act(async () => {
      hotzone.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }))
      vi.advanceTimersByTime(130)
    })
    const drawer = m.el.querySelector('[data-testid="chat-sidebar-drawer"]')
    expect(drawer).not.toBeNull()
    expect(drawer?.querySelector('aside[data-floating="true"]')).not.toBeNull()

    // 搜索框聚焦期间移出抽屉不自动收起;失焦 200ms 后才自动收起
    const input = drawer!.querySelector<HTMLInputElement>('input[aria-label="搜索对话"]')!
    await act(async () => {
      input.focus()
      drawer!.dispatchEvent(new PointerEvent('pointerout', { bubbles: true }))
      vi.advanceTimersByTime(300)
    })
    expect(m.el.querySelector('[data-testid="chat-sidebar-drawer"]')).not.toBeNull()

    await act(async () => {
      input.blur()
      vi.advanceTimersByTime(220)
    })
    expect(m.el.querySelector('[data-testid="chat-sidebar-drawer"]')).toBeNull()

    // 再次移入热区弹出抽屉,点击「固定」按钮切回常驻固定态
    await act(async () => {
      hotzone.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }))
      vi.advanceTimersByTime(130)
    })
    await act(async () => {
      m.el.querySelector<HTMLButtonElement>('button[aria-label="固定对话列表"]')!.click()
    })
    expect(m.el.querySelector('aside[data-floating="false"]')).not.toBeNull()
    expect(m.el.querySelector('[data-testid="chat-sidebar-hotzone"]')).toBeNull()
    expect(window.localStorage.getItem('agent.chatSidebarPinned')).toBe('1')
  } finally {
    await m.unmount()
  }
})

// 场景 3:顶部搜索框实时过滤、无结果空态展示与「清空搜索与筛选」恢复完整列表
it('filters conversations via search input and recovers via empty-state reset button', async () => {
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) {
      return Response.json([
        { id: 'a1', name: '代码审查员', agents_md_hash: 'h1', is_default: true },
        { id: 'a2', name: '翻译官', agents_md_hash: 'h2', is_default: false },
      ])
    }
    if (path.endsWith('/sessions')) {
      return Response.json([
        { id: 's1', agent_id: 'a1', title: '审查并发逻辑', mode: 'sandbox', updated_at: '2026-12-20T00:00:00Z', created_at: '2026-12-20T00:00:00Z', latest_run_status: 'completed', active_run_id: null },
        { id: 's2', agent_id: 'a2', title: 'README 翻译', mode: 'sandbox', updated_at: '2026-12-19T00:00:00Z', created_at: '2026-12-19T00:00:00Z', latest_run_status: 'completed', active_run_id: null },
      ])
    }
    return Response.json({ id: 's1', agent_id: 'a1', title: '审查并发逻辑', mode: 'sandbox', runs: [], background_tasks: [] })
  })

  const setInputValue = (input: HTMLInputElement, value: string) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
    setter.call(input, value)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  }

  const m = mount(<ChatPage tabActive onNavigate={() => {}} />)
  try {
    await m.render()
    await act(async () => {
      await Promise.resolve()
    })

    const sidebar = m.el.querySelector('aside[aria-label="对话列表"]')!
    expect(sidebar.textContent).toContain('审查并发逻辑')
    expect(sidebar.textContent).toContain('README 翻译')
    expect(sidebar.textContent).toContain('2 条对话')

    const input = sidebar.querySelector<HTMLInputElement>('input[aria-label="搜索对话"]')!
    await act(async () => {
      setInputValue(input, '并发')
    })
    expect(sidebar.textContent).toContain('审查并发逻辑')
    expect(sidebar.textContent).not.toContain('README 翻译')
    expect(sidebar.textContent).toContain('1 条结果')

    // 输入无匹配词 → 展示空搜索态与「清空搜索与筛选」按钮
    await act(async () => {
      setInputValue(input, '不存在的关键词')
    })
    expect(sidebar.textContent).toContain('未找到匹配的对话')

    const resetBtn = Array.from(sidebar.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('清空搜索与筛选'),
    )!
    await act(async () => {
      resetBtn.click()
    })
    expect(input.value).toBe('')
    expect(sidebar.textContent).toContain('审查并发逻辑')
    expect(sidebar.textContent).toContain('README 翻译')
  } finally {
    await m.unmount()
  }
})
