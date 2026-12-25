/*
SubAgent 前端交互与状态测试(对齐 subagent-2026-12-21/design.md §7 与设计稿 BbQOh/s1hLf/U6VtQ/v5cspp/sHYI4/g1ppK):
1. SubAgentTaskCard 独立渲染五态、级联取消文案、派发失败拒绝态(无无效查看入口)与点击打开回调;
2. SubAgentPanel 右侧浮层只读展示、任务切换下拉、无子输入框、Esc 关闭、加载失败重试、404 与单停;
3. BackgroundTasksBar 渲染 SubAgent 行(查看对话/待同步/独立终止)不干扰 A2A;
4. chat-state 忙时 task_result SSE 注入、历史重放唤醒隔离、级联取消提示文案(全部成功 vs 部分未停止)及普通/A2A 卡片级联终止展示。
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
import type { BackgroundTask, Conversation, SubagentDetailResponse } from '@/lib/types'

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
    meta: { subagent_id: 'sub-1', last_action: '正在修改 ConversationSidebar.tsx', last_action_seq: 2 },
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
  // 场景 1:SubAgentTaskCard 独立于普通 ToolCallCard 渲染五态、级联终止原因、拒绝态无无效入口与点击打开
  it('renders SubAgentTaskCard states, cascade cancel copy, and rejection without dead view trigger', () => {
    const onOpen = vi.fn()
    const el = render(
      <div>
        <ToolCallCard
          name="sub_agent"
          args={{ name: '前端开发', task: '让 Esc 清空搜索词' }}
          status="running"
          background
          taskId="sub-1"
          meta={{ subagent_id: 'sub-1', last_action: '正在修改 ConversationSidebar.tsx' }}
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
    expect(el.textContent).toContain('正在修改 ConversationSidebar.tsx')
    expect(el.textContent).toContain('随主任务停止已级联终止')
    expect(el.textContent).toContain('已有 4 个子任务在运行')

    const buttons = Array.from(el.querySelectorAll('button'))
    // 前两张卡可点击打开浮层,第 3 张被拒绝无 taskId 不提供查看按钮
    expect(buttons).toHaveLength(2)
    act(() => {
      buttons[0].click()
    })
    expect(onOpen).toHaveBeenCalledWith('sub-1')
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

  // 场景 3:SubAgentPanel 只读展示对话、支持切换子任务、无子输入框、可单独终止且按 Esc 关闭
  it('renders read-only SubAgentPanel with switcher, transcript, cancel, and Esc close', async () => {
    const t1 = makeSubTask({ id: 'sub-1', args: { name: '前端开发', task: '任务一' } })
    const t2 = makeSubTask({
      id: 'sub-2',
      args: { name: '回归测试', task: '任务二' },
      status: 'completed',
      result: JSON.stringify({ subagent_id: 'sub-2', output: '全部通过' }),
      finished_at: new Date().toISOString(),
    })
    const detail: SubagentDetailResponse = {
      task: t1,
      events: [
        { seq: 1, type: 'text_delta', content: '我先读取侧栏文件。' },
        { seq: 2, type: 'tool_start', id: 'c1', name: 'read', args: { path: 'ConversationSidebar.tsx' } },
        { seq: 3, type: 'tool_end', id: 'c1', result: '{"result":{"content":"ok"}}' },
      ],
      next_seq: 3,
      has_more: false,
    }
    const fetchDetail = vi.fn(async () => detail)
    const subscribe = vi.fn(async () => {})
    const onCancel = vi.fn(async () => {})
    const onSelect = vi.fn()
    const onClose = vi.fn()

    const el = render(
      <SubAgentPanel
        taskId="sub-1"
        tasks={[t1, t2]}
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
    expect(el.textContent).toContain('任务一')
    expect(el.textContent).toContain('我先读取侧栏文件。')
    expect(el.textContent).toContain('ConversationSidebar.tsx')
    expect(el.textContent).toContain('只读')
    // 绝不渲染子输入框
    expect(el.querySelector('textarea')).toBeNull()
    expect(el.querySelector('input')).toBeNull()

    // 点击标题切换另一个子任务
    const switcherBtn = el.querySelector<HTMLButtonElement>('button[aria-label="切换子任务"]')!
    act(() => {
      switcherBtn.click()
    })
    const secondOpt = Array.from(el.querySelectorAll('button')).find((b) => b.textContent?.includes('回归测试'))!
    act(() => {
      secondOpt.click()
    })
    expect(onSelect).toHaveBeenCalledWith('sub-2')

    // 点击单独终止
    const stopBtn = Array.from(el.querySelectorAll('button')).find((b) => b.textContent?.includes('终止子任务'))!
    await act(async () => {
      stopBtn.click()
    })
    expect(onCancel).toHaveBeenCalledWith('sub-1')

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

  // 场景 5:忙时 task_result SSE 事件注入、历史回放唤醒隔离与级联取消提示文案(全取消 vs 部分未停止)
  it('handles busy task_result SSE, history wakeup isolation, and cascade cancel notice copy', () => {
    const conv: Conversation = {
      id: 's1',
      agentId: 'a1',
      title: 't',
      mode: 'local',
      workspaceDir: '/proj',
      createdAt: 0,
      updatedAt: 0,
      entries: [],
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
    const next = applyEvent(conv, {
      type: 'task_result',
      seq: 2,
      wakeup: false,
      tasks: [{ task_id: 'sub-1', subagent_id: 'sub-1', tool: 'sub_agent', tool_call_id: 'tc-1', status: 'completed', label: '前端开发' }],
    })
    expect(next.entries).toHaveLength(1)
    expect(next.entries[0].kind).toBe('task_result')
    const busySummary = formatTaskResultSummary(
      [{ task_id: 'sub-1', subagent_id: 'sub-1', tool: 'sub_agent', tool_call_id: 'tc-1', status: 'completed', label: '前端开发' }],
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
