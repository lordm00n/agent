/*
A2A 编排聊天 UI 组件测试(对齐设计稿 MGDah / bgk97 / gEpzE / aew4n / Kth1e):
覆盖 A2ATaskCard 五态与首帧激活「查看对话 ↗」、SessionOriginTag 可点击态与原主会话已删除兜底态、
ConversationListItem 的 A2A 徽标组合态、BackgroundTasksBar 的 A2A 跳转入口,以及 ChatPage 双向跳转。
*/

import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { TooltipProvider } from '@/components/ui/tooltip'
import { createConversation } from '@/lib/chat-state'
import type { BackgroundTask, ToolStatus } from '@/lib/types'
import { A2ATaskCard } from './A2ATaskCard'
import { BackgroundTasksBar } from './BackgroundTasksBar'
import { ChatPage } from './ChatPage'
import { ConversationListItem } from './ConversationListItem'
import { SessionOriginTag } from './SessionOriginTag'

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
  vi.unstubAllGlobals()
  window.localStorage.clear()
})

// 场景 1:A2ATaskCard 五态渲染与首帧 context_id 激活「查看对话 ↗」(未就绪时显示带原因提示的准备中按钮)
it('renders A2ATaskCard across all five states and activates jump button on context_id', async () => {
  const onOpen = vi.fn()
  const cases: { status: ToolStatus; label: string; background?: boolean }[] = [
    { status: 'running', label: '运行中', background: true },
    { status: 'success', label: '已完成' },
    { status: 'cancelled', label: '已终止', background: true },
    { status: 'error', label: '失败', background: true },
    { status: 'interrupted', label: '已中断', background: true },
  ]

  const m = mount(<div />)
  try {
    for (const c of cases) {
      await m.render(
        <A2ATaskCard
          args={{ target_agent_id: 'a2', task: '审查 server/agent/loop.py' }}
          status={c.status}
          background={c.background}
          meta={{
            target_agent_id: 'a2',
            target_agent_name: '代码审查专家',
            context_id: 'child-s1',
            task_id: 'child-r1',
          }}
          onOpenSession={onOpen}
        />,
      )
      expect(m.el.textContent).toContain('代码审查专家')
      expect(m.el.textContent).toContain('A2A')
      expect(m.el.textContent).toContain(c.label)
      if (c.background) expect(m.el.textContent).toContain('后台')
      const btn = Array.from(m.el.querySelectorAll('button')).find((b) =>
        b.textContent?.includes('查看对话'),
      )!
      expect(btn.disabled).toBe(false)
      await act(async () => btn.click())
    }
    expect(onOpen).toHaveBeenCalledTimes(5)
    expect(onOpen).toHaveBeenCalledWith('child-s1')

    // 尚未拿到首帧 context_id 时禁用跳转并给出明确原因(不静默禁用)
    await m.render(
      <A2ATaskCard
        args={{ target_agent_id: 'a2', task: '连接中' }}
        status="running"
        meta={null}
        onOpenSession={onOpen}
      />,
    )
    const pendingBtn = m.el.querySelector<HTMLButtonElement>('button')!
    expect(pendingBtn.disabled).toBe(true)
    expect(pendingBtn.textContent).toContain('准备中')
    expect(pendingBtn.title).toContain('等待子会话')
  } finally {
    await m.unmount()
  }
})

// 场景 2:SessionOriginTag 可点击跳转态与原主会话已删除的禁用兜底态(对齐 gEpzE 区块 2)
it('renders SessionOriginTag clickable state and deleted-parent fallback', async () => {
  const onJump = vi.fn()
  const m = mount(
    <SessionOriginTag
      parentSessionId="parent-1"
      parentAgentName="通用助手"
      parentSessionTitle="并行代码审查与接口文档"
      parentSessionExists={true}
      onJump={onJump}
    />,
  )
  try {
    await m.render()
    const btn = m.el.querySelector<HTMLButtonElement>('button')!
    expect(btn.disabled).toBe(false)
    expect(btn.textContent).toContain('A2A')
    expect(btn.textContent).toContain('来自 通用助手 · 并行代码审查与接口文档')
    await act(async () => btn.click())
    expect(onJump).toHaveBeenCalledWith('parent-1')

    // 原主会话已删除 → 置灰禁用兜底,点击不触发跳转且带明确提示
    await m.render(
      <SessionOriginTag
        parentSessionId="parent-1"
        parentAgentName="通用助手"
        parentSessionTitle={null}
        parentSessionExists={false}
        onJump={onJump}
      />,
    )
    const disabledBtn = m.el.querySelector<HTMLButtonElement>('button')!
    expect(disabledBtn.disabled).toBe(true)
    expect(disabledBtn.textContent).toContain('来自 通用助手 · 原主会话已删除')
    expect(disabledBtn.title).toContain('已删除')
    await act(async () => disabledBtn.click())
    expect(onJump).toHaveBeenCalledTimes(1)
  } finally {
    await m.unmount()
  }
})

// 场景 3:ConversationListItem 对 A2A 子会话渲染黑色 A2A 徽标(可与「后台 N」并存),普通会话不显示
it('renders A2A badge on ConversationListItem only for trigger=a2a sessions', async () => {
  const normal = { ...createConversation('a1'), title: '把 README 翻译成英文', trigger: 'user' as const }
  const a2aChild = {
    ...createConversation('a2'),
    title: '审查 server/agent/loop.py',
    trigger: 'a2a' as const,
    runningTaskCount: 1,
  }
  const m = mount(
    <div>
      <ConversationListItem conversation={normal} agentName="通用助手" active={false} onSelect={() => {}} onDelete={() => {}} />
      <ConversationListItem conversation={a2aChild} agentName="代码审查专家" active={true} onSelect={() => {}} onDelete={() => {}} />
    </div>,
  )
  try {
    await m.render()
    const items = m.el.querySelectorAll('div.group')
    expect(items[0].textContent).not.toContain('A2A')
    expect(items[1].textContent).toContain('A2A')
    expect(items[1].textContent).toContain('后台 1')
  } finally {
    await m.unmount()
  }
})

// 场景 4:BackgroundTasksBar 对 a2a_call_agent 任务提供「查看对话 ↗」跳转按钮
it('shows jump button in BackgroundTasksBar for a2a_call_agent tasks with context_id', async () => {
  const onOpen = vi.fn()
  const task: BackgroundTask = {
    id: 'bg-1',
    session_id: 's-parent',
    origin_run_id: 'r1',
    tool_call_id: 'c1',
    tool_name: 'a2a_call_agent',
    args: { target_agent_id: 'a2', task: '审查 server/agent/loop.py 并发锁顺序' },
    meta: {
      target_agent_id: 'a2',
      target_agent_name: '代码审查专家',
      context_id: 's-child',
      task_id: 'r-child',
    },
    status: 'running',
    result: null,
    error: null,
    wakeup_run_id: null,
    notice_delivered: false,
    created_at: '2026-12-20T10:00:00Z',
    finished_at: null,
  }
  const m = mount(
    <BackgroundTasksBar tasks={[task]} onCancelTask={async () => {}} onOpenSession={onOpen} />,
  )
  try {
    await m.render()
    expect(m.el.textContent).toContain('代码审查专家')
    const btn = Array.from(m.el.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('查看对话'),
    )!
    await act(async () => btn.click())
    expect(onOpen).toHaveBeenCalledWith('s-child')
  } finally {
    await m.unmount()
  }
})

// 场景 5:ChatPage 双向跳转 —— 主会话点击 A2A 卡片跳入子会话并显示来源标签,再点击来源标签跳回主会话
it('supports bidirectional jump between parent and A2A child sessions in ChatPage', async () => {
  const parentSummary = {
    id: 's-parent',
    agent_id: 'a-main',
    title: '并行代码审查与接口文档',
    mode: 'sandbox',
    trigger: 'user',
    updated_at: '2026-12-20T10:00:00Z',
    created_at: '2026-12-20T10:00:00Z',
    latest_run_status: 'completed',
    active_run_id: null,
    running_task_count: 0,
  }
  const childSummary = {
    id: 's-child',
    agent_id: 'a-rev',
    title: '审查 server/agent/loop.py',
    mode: 'sandbox',
    trigger: 'a2a',
    parent_session_id: 's-parent',
    parent_agent_id: 'a-main',
    parent_agent_name: '通用助手',
    parent_session_title: '并行代码审查与接口文档',
    parent_session_exists: true,
    updated_at: '2026-12-20T09:59:00Z',
    created_at: '2026-12-20T09:59:00Z',
    latest_run_status: 'completed',
    active_run_id: null,
    running_task_count: 0,
  }

  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) {
      return Response.json([
        {
          id: 'a-main',
          name: '通用助手',
          agents_md_hash: '',
          is_default: true,
          orchestration_targets: [{ agent_id: 'a-rev', name: '代码审查专家' }],
        },
        { id: 'a-rev', name: '代码审查专家', agents_md_hash: '', is_default: false, orchestration_targets: [] },
      ])
    }
    if (path.endsWith('/sessions')) {
      return Response.json([parentSummary, childSummary])
    }
    if (path.endsWith('/sessions/s-parent')) {
      return Response.json({
        ...parentSummary,
        runs: [
          {
            id: 'r1',
            session_id: 's-parent',
            seq: 1,
            trigger: 'user',
            prompt: '审查 loop.py',
            status: 'completed',
            error: null,
            created_at: '',
            finished_at: '',
            messages: [
              { role: 'user', content: '审查 loop.py' },
              {
                role: 'assistant',
                content: '已派发代码审查专家。',
                tool_calls: [
                  {
                    id: 'call_1',
                    type: 'function',
                    function: {
                      name: 'a2a_call_agent',
                      arguments: JSON.stringify({ target_agent_id: 'a-rev', task: '审查 loop.py 并发锁' }),
                    },
                  },
                ],
              },
              {
                role: 'tool',
                tool_call_id: 'call_1',
                content: JSON.stringify({
                  result: {
                    status: 'completed',
                    target_agent_id: 'a-rev',
                    target_agent_name: '代码审查专家',
                    context_id: 's-child',
                    task_id: 'r-child',
                    summary: '已完成 · 锁顺序安全',
                    output: '详细结论',
                  },
                }),
              },
            ],
          },
        ],
        background_tasks: [],
      })
    }
    return Response.json({
      ...childSummary,
      runs: [
        {
          id: 'r-child',
          session_id: 's-child',
          seq: 1,
          trigger: 'a2a',
          prompt: '审查 loop.py 并发锁',
          status: 'completed',
          error: null,
          created_at: '',
          finished_at: '',
          messages: [
            { role: 'user', content: '审查 loop.py 并发锁' },
            { role: 'assistant', content: '审计完成，锁顺序安全。' },
          ],
        },
      ],
      background_tasks: [],
    })
  })

  const m = mount(<ChatPage tabActive onNavigate={() => {}} />)
  try {
    await m.render()
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    // 主会话渲染 A2A 卡片和「已启用 A2A Agent Orchestrator」底栏提示
    expect(m.el.textContent).toContain('代码审查专家')
    expect(m.el.textContent).toContain('已启用 A2A Agent Orchestrator（1 个可编排 Agent）')
    const jumpToChild = Array.from(m.el.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('查看对话'),
    )!
    await act(async () => {
      jumpToChild.click()
      await Promise.resolve()
      await Promise.resolve()
    })

    // 跳入子会话:顶栏出现可点击 SessionOriginTag,正文显示子 Agent 结论,且不得出现错误 banner
    expect(m.el.querySelector('[role="alert"]')).toBeNull()
    expect(m.el.textContent).toContain('来自 通用助手 · 并行代码审查与接口文档')
    expect(m.el.textContent).toContain('审计完成，锁顺序安全。')
    expect(m.el.textContent).toContain('由 A2A 编排创建的子会话')

    // 点击来源标签跳回主会话,同样不得出现错误 banner
    const backBtn = Array.from(m.el.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('来自 通用助手 · 并行代码审查与接口文档'),
    )!
    await act(async () => {
      backBtn.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(m.el.querySelector('[role="alert"]')).toBeNull()
    expect(m.el.textContent).toContain('已派发代码审查专家。')
  } finally {
    await m.unmount()
  }
})
