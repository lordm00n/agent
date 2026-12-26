/*
SubAgent 前端交互与状态测试:
1. SubAgentTaskCard 独立渲染五态、多轮追问徽标与省略 name 回退、级联取消文案、派发失败拒绝态(无无效查看入口)与点击打开回调;
2. 普通 ToolCallCard / A2ATaskCard 级联取消提示;
3. SubAgentPanel 多轮 runs/messages 渲染、按 subagent_id 去重切换、复用 subscribeRunEvents 实时增量、新追问自动接流、只读无输入框、单停与 Esc 关闭;
4. BackgroundTasksBar 渲染 SubAgent 行(查看对话/待同步/独立终止)不干扰 A2A;
5. chat-state tool_meta 按 task_id 绑定(追问轮不串台到首轮)、忙时 task_result SSE 注入、历史重放唤醒隔离与级联取消提示文案。
*/

import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { A2ATaskCard } from './A2ATaskCard'
import { BackgroundTasksBar } from './BackgroundTasksBar'
import { SubAgentPanel } from './SubAgentPanel'
import { SubAgentTaskCard } from './SubAgentTaskCard'
import { ToolCallCard } from './ToolCallCard'
import {
  applyEvent,
  entriesFromRuns,
  formatCascadeCancelNotice,
  formatTaskResultSummary,
} from '@/lib/chat-state'
import type { BackgroundTask, Conversation, SseEvent, SubagentDetailResponse } from '@/lib/types'

let mounted: { root: Root; el: HTMLDivElement } | null = null

function render(node: React.ReactNode) {
  const el = document.createElement('div')
  document.body.appendChild(el)
  const root = createRoot(el)
  act(() => {
    root.render(node)
  })
  mounted = { root, el }
  return el
}

afterEach(() => {
  if (mounted) {
    act(() => {
      mounted!.root.unmount()
    })
    mounted.el.remove()
    mounted = null
  }
  vi.restoreAllMocks()
})

function makeSubTask(overrides: Partial<BackgroundTask> = {}): BackgroundTask {
  return {
    id: 'sub-1',
    session_id: 's1',
    origin_run_id: 'r1',
    tool_call_id: 'tc-1',
    tool_name: 'sub_agent',
    args: { name: '前端开发', task: '让 Esc 清空搜索词，保留筛选' },
    meta: {
      task_id: 'sub-1',
      subagent_id: 'sub-1',
      subagent_run_id: 'sr-1',
      turn: 1,
      name: '前端开发',
      last_action: '正在修改 ConversationSidebar.tsx',
      last_action_seq: 2,
    },
    status: 'running',
    result: null,
    error: null,
    wakeup_run_id: null,
    notice_delivered: false,
    created_at: new Date().toISOString(),
    finished_at: null,
    ...overrides,
  }
}

describe('SubAgent UI & state', () => {
  // 场景 1:SubAgentTaskCard 独立于普通 ToolCallCard 渲染五态、追问轮标识与名称回退、级联终止原因、拒绝态无无效入口
  it('renders SubAgentTaskCard states, follow-up badge, cascade cancel copy, and rejection without dead view trigger', () => {
    const onOpen = vi.fn()
    const el = render(
      <div>
        <ToolCallCard
          name="sub_agent"
          args={{ name: '前端开发', task: '让 Esc 清空搜索词' }}
          status="running"
          background
          taskId="sub-1"
          meta={{ task_id: 'sub-1', subagent_id: 'sub-1', turn: 1, name: '前端开发', last_action: '正在修改 ConversationSidebar.tsx' }}
          onOpenSubagent={onOpen}
        />
        <ToolCallCard
          name="sub_agent"
          args={{ subagent_id: 'sub-1', task: '补充单元测试' }}
          status="running"
          background
          taskId="sub-1-t2"
          meta={{ task_id: 'sub-1-t2', subagent_id: 'sub-1', turn: 2, name: '前端开发', last_action: '正在执行命令' }}
          onOpenSubagent={onOpen}
        />
        <SubAgentTaskCard
          args={{ name: '回归测试', task: '跑侧栏测试' }}
          result={JSON.stringify({ error: 'cancelled with parent run' })}
          status="cancelled"
          taskId="sub-2"
          onOpen={onOpen}
        />
        <SubAgentTaskCard
          args={{ name: '超额任务', task: '第 5 个子任务' }}
          result={JSON.stringify({ error: '已有 4 个子任务在运行（上限 4 个）' })}
          status="error"
          onOpen={onOpen}
        />
      </div>,
    )

    expect(el.textContent).toContain('前端开发')
    expect(el.textContent).toContain('SubAgent')
    expect(el.textContent).toContain('追问')
    expect(el.textContent).toContain('正在修改 ConversationSidebar.tsx')
    expect(el.textContent).toContain('随主任务停止已级联终止')
    expect(el.textContent).toContain('已有 4 个子任务在运行')

    const buttons = Array.from(el.querySelectorAll('button'))
    // 前三张卡可点击打开浮层,第 4 张被拒绝无 taskId 不提供查看按钮
    expect(buttons).toHaveLength(3)
    act(() => {
      buttons[1].click()
    })
    expect(onOpen).toHaveBeenCalledWith('sub-1-t2')
  })

  // 场景 2:普通 ToolCallCard 与 A2ATaskCard 在随父 Run 级联取消时也明确显示「随主任务停止已级联终止」
  it('shows cascade cancel reason on bash ToolCallCard and A2ATaskCard', () => {
    const el = render(
      <div>
        <ToolCallCard
          name="bash"
          args={{ command: 'sleep 30' }}
          result={JSON.stringify({ error: 'cancelled with parent run' })}
          status="cancelled"
          background
        />
        <A2ATaskCard
          args={{ target_agent_id: 'a2', task: '审查代码' }}
          result={JSON.stringify({ error: 'cancelled with parent run' })}
          status="cancelled"
          background
          meta={{ target_agent_name: '代码审查专家', context_id: 'child-s1' }}
        />
      </div>,
    )

    expect(el.textContent).toContain('随主任务停止已级联终止')
    expect(el.textContent).toContain('代码审查专家')
  })

  // 场景 3:SubAgentPanel 渲染多轮 runs/messages、按 subagent_id 去重切换、复用 subscribeRunEvents 实时增量、无输入框、可单停且 Esc 关闭
  it('renders multi-turn read-only SubAgentPanel with deduplicated switcher, live run SSE, cancel, and Esc close', async () => {
    const t1 = makeSubTask({
      id: 'sub-1',
      status: 'completed',
      finished_at: new Date().toISOString(),
      meta: { task_id: 'sub-1', subagent_id: 'sub-1', subagent_run_id: 'sr-1', turn: 1, name: '前端开发' },
    })
    const t1Followup = makeSubTask({
      id: 'sub-1-t2',
      args: { name: '前端开发', task: '补充边界测试', subagent_id: 'sub-1' },
      status: 'running',
      meta: { task_id: 'sub-1-t2', subagent_id: 'sub-1', subagent_run_id: 'sr-2', turn: 2, name: '前端开发' },
    })
    const t2 = makeSubTask({
      id: 'sub-2',
      args: { name: '回归测试', task: '任务二' },
      status: 'completed',
      result: JSON.stringify({ subagent_id: 'sub-2', output: '全部通过' }),
      finished_at: new Date().toISOString(),
      meta: { task_id: 'sub-2', subagent_id: 'sub-2', subagent_run_id: 'sr-3', turn: 1, name: '回归测试' },
    })

    const detail: SubagentDetailResponse = {
      subagent_id: 'sub-1',
      name: '前端开发',
      task: t1Followup,
      active_run_id: 'sr-2',
      runs: [
        {
          id: 'sr-1',
          session_id: 'sub-1',
          seq: 1,
          trigger: 'subagent',
          prompt: '让 Esc 清空搜索词',
          status: 'completed',
          error: null,
          created_at: new Date().toISOString(),
          finished_at: new Date().toISOString(),
          messages: [
            { role: 'user', content: '让 Esc 清空搜索词' },
            {
              role: 'assistant',
              content: '我先读取侧栏文件。',
              tool_calls: [{ id: 'c1', type: 'function', function: { name: 'read', arguments: '{"path":"ConversationSidebar.tsx"}' } }],
            },
            { role: 'tool', tool_call_id: 'c1', content: '{"result":{"content":"ok"}}' },
            { role: 'assistant', content: '首轮修改已完成。' },
          ],
        },
        {
          id: 'sr-2',
          session_id: 'sub-1',
          seq: 2,
          trigger: 'subagent',
          prompt: '补充边界测试',
          status: 'running',
          error: null,
          created_at: new Date().toISOString(),
          finished_at: null,
          messages: [{ role: 'user', content: '补充边界测试' }],
        },
      ],
    }

    const fetchDetail = vi.fn(async () => detail)
    const subscribe = vi.fn(async (_runId: string, _afterSeq: number, onEvent: (ev: SseEvent) => void) => {
      onEvent({ type: 'text_delta', seq: 1, content: '正在补充边界测试…' })
    })
    const onCancel = vi.fn(async () => {})
    const onSelect = vi.fn()
    const onClose = vi.fn()

    const el = render(
      <SubAgentPanel
        taskId="sub-1"
        tasks={[t1, t1Followup, t2]}
        onSelectTask={onSelect}
        onClose={onClose}
        onCancelTask={onCancel}
        fetchDetail={fetchDetail}
        subscribeEvents={subscribe}
      />,
    )

    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(el.textContent).toContain('前端开发')
    expect(el.textContent).toContain('让 Esc 清空搜索词')
    expect(el.textContent).toContain('我先读取侧栏文件。')
    expect(el.textContent).toContain('ConversationSidebar.tsx')
    expect(el.textContent).toContain('首轮修改已完成。')
    expect(el.textContent).toContain('补充边界测试')
    expect(el.textContent).toContain('正在补充边界测试…')
    expect(el.textContent).toContain('只读')
    // 绝不渲染子输入框
    expect(el.querySelector('textarea')).toBeNull()
    expect(el.querySelector('input')).toBeNull()
    // 实时订阅走 active_run_id='sr-2'
    expect(subscribe).toHaveBeenCalledWith('sr-2', 0, expect.any(Function), expect.any(AbortSignal))

    // 下拉按 subagent_id 去重:3 条任务归并为 2 个 SubAgent(前端开发 2 轮 + 回归测试 1 轮)
    const switcherBtn = el.querySelector<HTMLButtonElement>('button[aria-label="切换子任务"]')!
    act(() => {
      switcherBtn.click()
    })
    const menuItems = Array.from(el.querySelectorAll('[data-testid="subagent-switcher-item"]'))
    expect(menuItems).toHaveLength(2)
    expect(menuItems[0].textContent).toContain('2 轮')
    const secondOpt = menuItems.find((b) => b.textContent?.includes('回归测试')) as HTMLButtonElement
    act(() => {
      secondOpt.click()
    })
    expect(onSelect).toHaveBeenCalledWith('sub-2')

    // 点击单独终止应终止当前最新运行中的追问任务 sub-1-t2
    const stopBtn = Array.from(el.querySelectorAll('button')).find((b) => b.textContent?.includes('终止子任务'))!
    await act(async () => {
      stopBtn.click()
    })
    expect(onCancel).toHaveBeenCalledWith('sub-1-t2')

    // Esc 关闭
    act(() => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    })
    expect(onClose).toHaveBeenCalled()
  })

  // 场景 4:BackgroundTasksBar 对 sub_agent 行提供「查看对话」并在忙时已完成态显示「已完成 · 待同步」
  it('renders sub_agent rows in BackgroundTasksBar with open panel and pending sync label', () => {
    const onOpenSub = vi.fn()
    const runningSub = makeSubTask({ id: 'sub-1' })
    const donePendingSub = makeSubTask({
      id: 'sub-2',
      args: { name: '回归测试', task: '跑完测试' },
      status: 'completed',
      notice_delivered: false,
      finished_at: new Date().toISOString(),
    })

    const el = render(
      <BackgroundTasksBar
        tasks={[runningSub, donePendingSub]}
        parentStreaming
        onCancelTask={async () => {}}
        onOpenSubagent={onOpenSub}
      />,
    )

    expect(el.textContent).toContain('前端开发')
    expect(el.textContent).toContain('已完成 · 待同步')
    const viewBtn = Array.from(el.querySelectorAll('button')).find((b) => b.textContent?.includes('查看对话'))!
    act(() => {
      viewBtn.click()
    })
    expect(onOpenSub).toHaveBeenCalledWith('sub-1')
  })

  // 场景 5:tool_meta 按 task_id 绑定追问卡片(不串台到首轮 subagent_id)、忙时 task_result SSE 注入与级联取消提示文案
  it('binds follow-up tool_meta by task_id and handles busy task_result SSE, history wakeup isolation, and cascade cancel copy', () => {
    const conv: Conversation = {
      id: 's1',
      agentId: 'a1',
      title: 't',
      mode: 'local',
      workspaceDir: '/proj',
      createdAt: 0,
      updatedAt: 0,
      entries: [
        { kind: 'tool', id: 'tc-fu', name: 'sub_agent', args: { subagent_id: 'sub-1', task: '追问' }, status: 'running' },
      ],
      phase: 'streaming',
      isDraft: false,
      loaded: true,
      runStatus: 'running',
      activeRunId: 'r1',
      lastSeq: 1,
      compacting: false,
      backgroundTasks: [],
      runningTaskCount: 0,
    }
    const withMeta = applyEvent(conv, {
      type: 'tool_meta',
      seq: 2,
      id: 'tc-fu',
      meta: { task_id: 'sub-1-t2', subagent_id: 'sub-1', turn: 2, name: '前端开发' },
    })
    const toolEntry = withMeta.entries[0]
    expect(toolEntry.kind === 'tool' && toolEntry.taskId).toBe('sub-1-t2')

    const next = applyEvent(withMeta, {
      type: 'task_result',
      seq: 3,
      wakeup: false,
      tasks: [{ task_id: 'sub-1-t2', subagent_id: 'sub-1', tool: 'sub_agent', tool_call_id: 'tc-fu', status: 'completed', label: '前端开发' }],
    })
    expect(next.entries).toHaveLength(2)
    expect(next.entries[1].kind).toBe('task_result')
    const busySummary = formatTaskResultSummary(
      [{ task_id: 'sub-1-t2', subagent_id: 'sub-1', tool: 'sub_agent', tool_call_id: 'tc-fu', status: 'completed', label: '前端开发' }],
      false,
    )
    expect(busySummary.text).toContain('结果已送达本轮对话')

    // 历史重建:即使在 task_wakeup run 里,中途注入的 task_result 也不误标 wakeup=true
    const entries = entriesFromRuns([
      {
        id: 'r2',
        session_id: 's1',
        seq: 2,
        trigger: 'task_wakeup',
        prompt: '',
        status: 'completed',
        error: null,
        created_at: '2026-12-21T00:00:00Z',
        finished_at: '2026-12-21T00:01:00Z',
        messages: [
          {
            role: 'user',
            subtype: 'task_result',
            content: JSON.stringify({ tasks: [{ task_id: 'sub-1', tool: 'sub_agent', tool_call_id: 'tc-1', status: 'completed', label: '前端开发' }] }),
          },
          { role: 'assistant', content: '收到第一个。' },
          {
            role: 'user',
            subtype: 'task_result',
            content: JSON.stringify({ tasks: [{ task_id: 'sub-2', tool: 'sub_agent', tool_call_id: 'tc-2', status: 'completed', label: '回归测试' }] }),
          },
          { role: 'assistant', content: '收到第二个。' },
        ],
      },
    ])
    const trEntries = entries.filter((e) => e.kind === 'task_result')
    expect(trEntries).toHaveLength(2)
    expect(trEntries[0].kind === 'task_result' && trEntries[0].wakeup).toBe(true)
    expect(trEntries[1].kind === 'task_result' && trEntries[1].wakeup).toBe(false)

    // 级联取消提示:全成功 vs 部分未停止
    const allCancelled = formatCascadeCancelNotice({
      cancelled: [
        { id: 'sub-1', tool_name: 'sub_agent', label: '前端开发', status: 'cancelled' },
        { id: 'b-1', tool_name: 'bash', label: 'sleep 30', status: 'cancelled' },
      ],
      unstopped: [],
      already_terminal: [],
    })
    expect(allCancelled).toMatchObject({ tone: 'stopped' })
    expect(allCancelled!.content).toContain('2 个任务')
    expect(allCancelled!.content).toContain('前端开发')

    const partialUnstopped = formatCascadeCancelNotice({
      cancelled: [{ id: 'sub-1', tool_name: 'sub_agent', label: '前端开发', status: 'cancelled' }],
      unstopped: [{ id: 'sub-2', tool_name: 'sub_agent', label: '远端任务', status: 'running', reason: '超时' }],
      already_terminal: [],
    })
    expect(partialUnstopped).toMatchObject({ tone: 'error' })
    expect(partialUnstopped!.content).toContain('另有 1 个未能确认停止')
    expect(partialUnstopped!.content).toContain('远端任务')
  })
})
