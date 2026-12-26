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
import { useRoute } from '@/lib/routes'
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

// 场景 4.5:BackgroundTasksBar 对已完成但尚未唤醒的后台任务展示「已完成 · 等待唤醒」(隐藏终止按钮,保留 A2A 跳转)
it('renders pending-wakeup completed tasks in BackgroundTasksBar without cancel button', async () => {
  const onOpen = vi.fn()
  const completedPending: BackgroundTask = {
    id: 'bg-pending',
    session_id: 's-parent',
    origin_run_id: 'r1',
    tool_call_id: 'c1',
    tool_name: 'a2a_call_agent',
    args: { target_agent_id: 'a2', task: '审查并发锁' },
    meta: {
      target_agent_id: 'a2',
      target_agent_name: '代码审查专家',
      context_id: 's-child',
      task_id: 'r-child',
    },
    status: 'completed',
    result: '{"status":"completed"}',
    error: null,
    wakeup_run_id: null,
    notice_delivered: false,
    created_at: '2026-12-20T10:00:00Z',
    finished_at: '2026-12-20T10:00:12Z',
  }
  const m = mount(
    <BackgroundTasksBar tasks={[completedPending]} onCancelTask={async () => {}} onOpenSession={onOpen} />,
  )
  try {
    await m.render()
    expect(m.el.textContent).toContain('等待唤醒 Agent')
    expect(m.el.textContent).toContain('已完成 · 等待唤醒')
    expect(m.el.textContent).toContain('00:12')
    expect(m.el.textContent).not.toContain('终止')
    const jump = Array.from(m.el.querySelectorAll('button')).find((b) => b.textContent?.includes('查看对话'))!
    await act(async () => jump.click())
    expect(onOpen).toHaveBeenCalledWith('s-child')
  } finally {
    await m.unmount()
  }
})

// 场景 5:ChatPage 双向跳转与 URL 同步 —— 主会话点击 A2A 卡片跳入子会话并更新 URL 为 /chat/s-child,
// 点击来源标签跳回主会话并更新 URL 为 /chat/s-parent,浏览器 popstate 回退/直达刷新子会话链接均正常恢复
it('supports bidirectional jump between parent and A2A child sessions with URL sync and deep link', async () => {
  window.history.replaceState(null, '', '/chat')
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

  function RoutedChat() {
    const { route, navigate } = useRoute()
    const sessionId = route.page === 'chat' ? route.sessionId : undefined
    return <ChatPage tabActive sessionId={sessionId} onNavigate={navigate} />
  }

  const m = mount(<RoutedChat />)
  try {
    await m.render()
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    // 首次从 /chat 进入默认落到最新会话,URL 同步为 /chat/s-parent
    expect(window.location.pathname).toBe('/chat/s-parent')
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

    // 跳入子会话:URL 变为 /chat/s-child,顶栏出现可点击 SessionOriginTag,正文显示子 Agent 结论
    expect(window.location.pathname).toBe('/chat/s-child')
    expect(m.el.querySelector('[role="alert"]')).toBeNull()
    expect(m.el.textContent).toContain('来自 通用助手 · 并行代码审查与接口文档')
    expect(m.el.textContent).toContain('审计完成，锁顺序安全。')
    expect(m.el.textContent).toContain('由 A2A 编排创建的子会话')

    // 点击来源标签跳回主会话:URL 变为 /chat/s-parent,无错误 banner
    const backBtn = Array.from(m.el.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('来自 通用助手 · 并行代码审查与接口文档'),
    )!
    await act(async () => {
      backBtn.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(window.location.pathname).toBe('/chat/s-parent')
    expect(m.el.querySelector('[role="alert"]')).toBeNull()
    expect(m.el.textContent).toContain('已派发代码审查专家。')

    // 模拟浏览器后退(popstate 回到 /chat/s-child):自动切回 A2A 子会话
    await act(async () => {
      window.history.replaceState(null, '', '/chat/s-child')
      window.dispatchEvent(new PopStateEvent('popstate'))
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(m.el.querySelector('[role="alert"]')).toBeNull()
    expect(m.el.textContent).toContain('审计完成，锁顺序安全。')
  } finally {
    await m.unmount()
  }

  // 模拟在 /chat/s-child 直接刷新/新标签打开:首屏直接定位到子会话(而非列表第一条 s-parent)
  window.history.replaceState(null, '', '/chat/s-child')
  const refreshed = mount(<RoutedChat />)
  try {
    await refreshed.render()
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(window.location.pathname).toBe('/chat/s-child')
    expect(refreshed.el.querySelector('[role="alert"]')).toBeNull()
    expect(refreshed.el.textContent).toContain('审计完成，锁顺序安全。')
    expect(refreshed.el.textContent).toContain('来自 通用助手 · 并行代码审查与接口文档')
  } finally {
    await refreshed.unmount()
  }
})

// 场景 6:离开主会话查看子会话期间,主会话后台任务 1 完成并唤醒发起了后台任务 2;
// 用户从左侧边栏切回已加载过的主会话时,必须重新拉取 DB 最新状态(清掉已完成任务 1,展示唤醒分隔条与新 A2A 卡片 2)
it('reloads stale session detail when switching back via sidebar after background wakeup', async () => {
  let parentVersion = 1

  const parentSummaryV1 = {
    id: 's-parent',
    agent_id: 'a-main',
    title: '调研 tool_search_tool',
    mode: 'sandbox',
    trigger: 'user',
    updated_at: '2026-12-20T10:00:00Z',
    created_at: '2026-12-20T10:00:00Z',
    latest_run_status: 'completed',
    active_run_id: null,
    running_task_count: 1,
  }
  const childSummary = {
    id: 's-child-1',
    agent_id: 'a-res',
    title: '第一次调研',
    mode: 'sandbox',
    trigger: 'a2a',
    parent_session_id: 's-parent',
    parent_agent_id: 'a-main',
    parent_agent_name: 'Default',
    parent_session_title: '调研 tool_search_tool',
    parent_session_exists: true,
    updated_at: '2026-12-20T09:59:00Z',
    created_at: '2026-12-20T09:59:00Z',
    latest_run_status: 'completed',
    active_run_id: null,
    running_task_count: 0,
  }

  const task1Running = {
    id: 'bg-1',
    session_id: 's-parent',
    origin_run_id: 'r1',
    tool_call_id: 'call_1',
    tool_name: 'a2a_call_agent',
    args: { target_agent_id: 'a-res', task: '第一次调研任务' },
    meta: { target_agent_id: 'a-res', target_agent_name: 'Researcher', context_id: 's-child-1', task_id: 'cr1' },
    status: 'running',
    result: null,
    error: null,
    wakeup_run_id: null,
    notice_delivered: false,
    created_at: '2026-12-20T10:00:00Z',
    finished_at: null,
  }
  const task1Delivered = {
    ...task1Running,
    status: 'completed',
    result: JSON.stringify({ status: 'completed', target_agent_id: 'a-res', target_agent_name: 'Researcher', context_id: 's-child-1', task_id: 'cr1', summary: '已完成 · 第一次结论', output: 'ok' }),
    wakeup_run_id: 'r2',
    notice_delivered: true,
    finished_at: '2026-12-20T10:02:00Z',
  }
  const task2Running = {
    id: 'bg-2',
    session_id: 's-parent',
    origin_run_id: 'r2',
    tool_call_id: 'call_2',
    tool_name: 'a2a_call_agent',
    args: { target_agent_id: 'a-res', task: '第二次补充调研' },
    meta: { target_agent_id: 'a-res', target_agent_name: 'Researcher', context_id: 's-child-2', task_id: 'cr2' },
    status: 'running',
    result: null,
    error: null,
    wakeup_run_id: null,
    notice_delivered: false,
    created_at: '2026-12-20T10:02:05Z',
    finished_at: null,
  }

  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) {
      return Response.json([
        { id: 'a-main', name: 'Default', agents_md_hash: '', is_default: true, orchestration_targets: [{ agent_id: 'a-res', name: 'Researcher' }] },
        { id: 'a-res', name: 'Researcher', agents_md_hash: '', is_default: false, orchestration_targets: [] },
      ])
    }
    if (path.endsWith('/sessions')) {
      return Response.json([parentSummaryV1, childSummary])
    }
    if (path.endsWith('/sessions/s-parent')) {
      if (parentVersion === 1) {
        return Response.json({
          ...parentSummaryV1,
          runs: [
            {
              id: 'r1', session_id: 's-parent', seq: 1, trigger: 'user', prompt: '调研', status: 'completed', error: null, created_at: '', finished_at: '',
              messages: [
                { role: 'user', content: '调研' },
                { role: 'assistant', content: '已派发第一次调研', tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'a2a_call_agent', arguments: JSON.stringify({ target_agent_id: 'a-res', task: '第一次调研任务' }) } }] },
                { role: 'tool', tool_call_id: 'call_1', content: JSON.stringify({ status: 'backgrounded', task_id: 'bg-1', tool: 'a2a_call_agent' }) },
              ],
            },
          ],
          background_tasks: [task1Running],
        })
      }
      return Response.json({
        ...parentSummaryV1,
        runs: [
          {
            id: 'r1', session_id: 's-parent', seq: 1, trigger: 'user', prompt: '调研', status: 'completed', error: null, created_at: '', finished_at: '',
            messages: [
              { role: 'user', content: '调研' },
              { role: 'assistant', content: '已派发第一次调研', tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'a2a_call_agent', arguments: JSON.stringify({ target_agent_id: 'a-res', task: '第一次调研任务' }) } }] },
              { role: 'tool', tool_call_id: 'call_1', content: JSON.stringify({ status: 'backgrounded', task_id: 'bg-1', tool: 'a2a_call_agent' }) },
            ],
          },
          {
            id: 'r2', session_id: 's-parent', seq: 2, trigger: 'task_wakeup', prompt: '', status: 'completed', error: null, created_at: '', finished_at: '',
            messages: [
              { role: 'user', subtype: 'task_result', content: JSON.stringify({ tasks: [{ task_id: 'bg-1', tool: 'a2a_call_agent', label: 'Researcher', tool_call_id: 'call_1', status: 'completed', duration_ms: 120000 }] }) },
              { role: 'assistant', content: '补充第二次调研', tool_calls: [{ id: 'call_2', type: 'function', function: { name: 'a2a_call_agent', arguments: JSON.stringify({ target_agent_id: 'a-res', task: '第二次补充调研' }) } }] },
              { role: 'tool', tool_call_id: 'call_2', content: JSON.stringify({ status: 'backgrounded', task_id: 'bg-2', tool: 'a2a_call_agent' }) },
            ],
          },
        ],
        background_tasks: [task1Delivered, task2Running],
      })
    }
    return Response.json({ ...childSummary, runs: [], background_tasks: [] })
  })

  const m = mount(<ChatPage tabActive onNavigate={() => {}} />)
  try {
    await m.render()
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(m.el.textContent).toContain('第一次调研任务')

    // 切到子会话
    const childRow = Array.from(m.el.querySelectorAll('aside div.group')).find((el) =>
      el.textContent?.includes('第一次调研'),
    ) as HTMLElement
    await act(async () => {
      childRow.click()
      await Promise.resolve()
      await Promise.resolve()
    })

    // 在子会话停留期间,主会话后台已完成任务 1、唤醒并创建了任务 2
    parentVersion = 2

    // 从左侧边栏点回主会话 → 必须刷新出唤醒分隔条、第二次 A2A 卡片,且任务栏只剩任务 2
    const parentRow = Array.from(m.el.querySelectorAll('aside div.group')).find((el) =>
      el.textContent?.includes('调研 tool_search_tool'),
    ) as HTMLElement
    await act(async () => {
      parentRow.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(m.el.textContent).toContain('已自动唤醒 Agent')
    expect(m.el.textContent).toContain('第二次补充调研')
    expect(m.el.textContent).toContain('后台运行中 · 1 个任务')
  } finally {
    await m.unmount()
  }
})

// 场景 7:停留在主会话期间,即使错过中间的 task_finished/wakeup_run_started,
// 收到新任务的 task_started(本地 entries 无对应 tool_call_id)时也必须立即回 DB 对齐详情与新卡片
it('syncs session detail when session SSE receives a task whose tool card is missing locally', async () => {
  let parentVersion = 1
  let pushSessionEvent: ((ev: Record<string, unknown>) => void) | null = null

  const parentSummary = {
    id: 's-parent',
    agent_id: 'a-main',
    title: '调研',
    mode: 'sandbox',
    trigger: 'user',
    updated_at: '2026-12-20T10:00:00Z',
    created_at: '2026-12-20T10:00:00Z',
    latest_run_status: 'completed',
    active_run_id: null,
    running_task_count: 1,
  }
  const task1Running = {
    id: 'bg-1', session_id: 's-parent', origin_run_id: 'r1', tool_call_id: 'call_1', tool_name: 'a2a_call_agent',
    args: { target_agent_id: 'a-res', task: '第一次调研' },
    meta: { target_agent_id: 'a-res', target_agent_name: 'Researcher', context_id: 's-c1', task_id: 'cr1' },
    status: 'running', result: null, error: null, wakeup_run_id: null, notice_delivered: false,
    created_at: '2026-12-20T10:00:00Z', finished_at: null,
  }
  const task1Done = { ...task1Running, status: 'completed', wakeup_run_id: 'r2', notice_delivered: true, finished_at: '2026-12-20T10:02:00Z' }
  const task2Running = {
    id: 'bg-2', session_id: 's-parent', origin_run_id: 'r2', tool_call_id: 'call_2', tool_name: 'a2a_call_agent',
    args: { target_agent_id: 'a-res', task: '第二次补充调研' },
    meta: { target_agent_id: 'a-res', target_agent_name: 'Researcher', context_id: 's-c2', task_id: 'cr2' },
    status: 'running', result: null, error: null, wakeup_run_id: null, notice_delivered: false,
    created_at: '2026-12-20T10:02:05Z', finished_at: null,
  }

  vi.stubGlobal('fetch', async (path: string) => {
    if (path.endsWith('/sessions/s-parent/events')) {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          pushSessionEvent = (ev) => {
            controller.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(ev)}\n\n`))
          }
        },
      })
      return new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } })
    }
    if (path.endsWith('/agents')) {
      return Response.json([
        { id: 'a-main', name: 'Default', agents_md_hash: '', is_default: true, orchestration_targets: [{ agent_id: 'a-res', name: 'Researcher' }] },
        { id: 'a-res', name: 'Researcher', agents_md_hash: '', is_default: false, orchestration_targets: [] },
      ])
    }
    if (path.endsWith('/sessions')) return Response.json([parentSummary])
    if (parentVersion === 1) {
      return Response.json({
        ...parentSummary,
        runs: [
          {
            id: 'r1', session_id: 's-parent', seq: 1, trigger: 'user', prompt: '调研', status: 'completed', error: null, created_at: '', finished_at: '',
            messages: [
              { role: 'user', content: '调研' },
              { role: 'assistant', content: '开始第一次', tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'a2a_call_agent', arguments: JSON.stringify({ target_agent_id: 'a-res', task: '第一次调研' }) } }] },
              { role: 'tool', tool_call_id: 'call_1', content: JSON.stringify({ status: 'backgrounded', task_id: 'bg-1', tool: 'a2a_call_agent' }) },
            ],
          },
        ],
        background_tasks: [task1Running],
      })
    }
    return Response.json({
      ...parentSummary,
      runs: [
        {
          id: 'r1', session_id: 's-parent', seq: 1, trigger: 'user', prompt: '调研', status: 'completed', error: null, created_at: '', finished_at: '',
          messages: [
            { role: 'user', content: '调研' },
            { role: 'assistant', content: '开始第一次', tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'a2a_call_agent', arguments: JSON.stringify({ target_agent_id: 'a-res', task: '第一次调研' }) } }] },
            { role: 'tool', tool_call_id: 'call_1', content: JSON.stringify({ status: 'backgrounded', task_id: 'bg-1', tool: 'a2a_call_agent' }) },
          ],
        },
        {
          id: 'r2', session_id: 's-parent', seq: 2, trigger: 'task_wakeup', prompt: '', status: 'completed', error: null, created_at: '', finished_at: '',
          messages: [
            { role: 'user', subtype: 'task_result', content: JSON.stringify({ tasks: [{ task_id: 'bg-1', tool: 'a2a_call_agent', label: 'Researcher', tool_call_id: 'call_1', status: 'completed' }] }) },
            { role: 'assistant', content: '发起第二次', tool_calls: [{ id: 'call_2', type: 'function', function: { name: 'a2a_call_agent', arguments: JSON.stringify({ target_agent_id: 'a-res', task: '第二次补充调研' }) } }] },
            { role: 'tool', tool_call_id: 'call_2', content: JSON.stringify({ status: 'backgrounded', task_id: 'bg-2', tool: 'a2a_call_agent' }) },
          ],
        },
      ],
      background_tasks: [task1Done, task2Running],
    })
  })

  const m = mount(<ChatPage tabActive onNavigate={() => {}} />)
  try {
    await m.render()
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(pushSessionEvent).not.toBeNull()

    // 模拟只收到新任务的 task_started(中间事件被跳过),DB 已更新到 v2
    parentVersion = 2
    await act(async () => {
      pushSessionEvent!({ type: 'task_started', task: task2Running })
      await new Promise((r) => setTimeout(r, 20))
    })
    expect(m.el.textContent).toContain('已自动唤醒 Agent')
    expect(m.el.textContent).toContain('第二次补充调研')
    expect(m.el.textContent).toContain('后台运行中 · 1 个任务')
  } finally {
    await m.unmount()
  }
})
