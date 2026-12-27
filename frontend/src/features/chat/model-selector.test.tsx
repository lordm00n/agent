/*
模型选择器与按轮次切换模型交互测试(对齐设计稿:对话页 · 模型选择展开 + 模型选择交互状态规范):
覆盖触发器四态(Default / Open / Disabled / Single Model)、弹层选择与元信息展示、
加载失败重试态(无静默失败),以及 useSessionManager 会话模型回显、下线模型自动回退和 POST /runs 透传。
*/

import { act, useEffect } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { formatContextWindow } from '@/lib/chat-state'
import { ModelSelector } from './ModelSelector'
import { useSessionManager } from './useSessionManager'
import type { ModelOption } from '@/lib/types'

const SAMPLE_MODELS: ModelOption[] = [
  { id: 'Xing4.1-Preview', provider: 'teleai', context_window: 1000000, is_default: true },
  { id: 'gpt-4o-mini', provider: 'openai', context_window: 128000, is_default: false },
  { id: 'nvidia/nemotron-3-ultra-550b-a55b:free', provider: 'openrouter', context_window: 1000000, is_default: false },
]

function mount(node: React.ReactNode) {
  const el = document.createElement('div')
  document.body.appendChild(el)
  const root = createRoot(el)
  return {
    el,
    render: async (next: React.ReactNode = node) => {
      await act(async () => {
        root.render(next)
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
})

afterEach(() => {
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

// 场景 1:上下文窗口格式化 —— 1M / 128K / 缺失返回 null
it('formats context window tokens into readable labels', () => {
  expect(formatContextWindow(1000000)).toBe('1M 上下文')
  expect(formatContextWindow(128000)).toBe('128K 上下文')
  expect(formatContextWindow(null)).toBeNull()
})

// 场景 2:多模型默认态点击展开弹层,展示元信息与默认标签,选中新模型后回调并关闭弹层
it('opens popover in multi-model mode, displays metadata, and selects another model', async () => {
  const onSelect = vi.fn()
  const view = mount(
    <ModelSelector
      models={SAMPLE_MODELS}
      defaultModel="Xing4.1-Preview"
      selectedModel="Xing4.1-Preview"
      disabled={false}
      error={null}
      onSelect={onSelect}
      onRetry={vi.fn()}
    />,
  )
  try {
    await view.render()
    const trigger = view.el.querySelector<HTMLButtonElement>('button[aria-label="选择对话模型"]')!
    expect(trigger).toBeTruthy()
    expect(trigger.textContent).toContain('Xing4.1-Preview')
    expect(trigger.getAttribute('aria-expanded')).toBe('false')

    await act(async () => trigger.click())
    expect(trigger.getAttribute('aria-expanded')).toBe('true')
    const listbox = document.body.querySelector('[role="listbox"]')!
    expect(listbox).toBeTruthy()
    expect(document.body.textContent).toContain('3 个可用模型')
    expect(document.body.textContent).toContain('teleai · 1M 上下文')
    expect(document.body.textContent).toContain('openai · 128K 上下文')

    const options = Array.from(document.body.querySelectorAll<HTMLButtonElement>('[role="option"]'))
    expect(options).toHaveLength(3)
    expect(options[0].getAttribute('aria-selected')).toBe('true')

    await act(async () => options[1].click())
    expect(onSelect).toHaveBeenCalledWith('gpt-4o-mini')
    expect(trigger.getAttribute('aria-expanded')).toBe('false')
  } finally {
    await view.unmount()
  }
})

// 场景 3:生成中禁用态与单模型只读态 —— 生成中按钮 disabled 并提示原因;仅 1 个模型时只展示只读胶囊
it('renders disabled state while streaming and read-only pill for single model', async () => {
  const view = mount(
    <ModelSelector
      models={SAMPLE_MODELS}
      defaultModel="Xing4.1-Preview"
      selectedModel="Xing4.1-Preview"
      disabled
      error={null}
      onSelect={vi.fn()}
      onRetry={vi.fn()}
    />,
  )
  try {
    await view.render()
    const disabledBtn = view.el.querySelector<HTMLButtonElement>('button')!
    expect(disabledBtn.disabled).toBe(true)
    expect(disabledBtn.title).toBe('生成中暂不可切换')

    await view.render(
      <ModelSelector
        models={[SAMPLE_MODELS[0]]}
        defaultModel="Xing4.1-Preview"
        selectedModel="Xing4.1-Preview"
        disabled={false}
        error={null}
        onSelect={vi.fn()}
        onRetry={vi.fn()}
      />,
    )
    expect(view.el.querySelector('button')).toBeNull()
    const badge = view.el.querySelector('[data-testid="model-selector-readonly"]')!
    expect(badge.textContent).toContain('Xing4.1-Preview')
  } finally {
    await view.unmount()
  }
})

// 场景 4:模型列表加载失败态 —— 弹层内展示明确错误与重试按钮,不静默吞错
it('shows error alert and retry action in popover when loading models fails', async () => {
  const onRetry = vi.fn()
  const view = mount(
    <ModelSelector
      models={null}
      defaultModel={null}
      selectedModel={null}
      disabled={false}
      error="服务不可用"
      onSelect={vi.fn()}
      onRetry={onRetry}
    />,
  )
  try {
    await view.render()
    const trigger = view.el.querySelector<HTMLButtonElement>('button[aria-label="选择对话模型"]')!
    await act(async () => trigger.click())
    const alert = document.body.querySelector('[role="alert"]')!
    expect(alert.textContent).toContain('无法加载可用模型列表')
    const retryBtn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('button')).find((b) =>
      b.textContent?.includes('重试加载'),
    )!
    await act(async () => retryBtn.click())
    expect(onRetry).toHaveBeenCalledTimes(1)
  } finally {
    await view.unmount()
  }
})

// 场景 5:useSessionManager 集成 —— 历史会话曾用模型已下线时自动回退默认模型并提示;切选新模型后随 POST /runs 发送
it('falls back with notice for retired session model and posts selected model on send', async () => {
  const postedBodies: Record<string, unknown>[] = []
  const session = {
    id: 's1',
    agent_id: 'a1',
    title: '旧会话',
    mode: 'sandbox',
    model: 'retired-model',
    created_at: '2026-12-20T10:00:00Z',
    updated_at: '2026-12-20T10:00:00Z',
    latest_run_status: 'completed',
    active_run_id: null,
  }
  vi.stubGlobal('fetch', async (path: string, init?: RequestInit) => {
    if (path.endsWith('/events')) {
      return new Promise((_, reject) => init?.signal?.addEventListener('abort', () => reject(init.signal?.reason)))
    }
    if (path.endsWith('/agents')) return Response.json([{ id: 'a1', name: '助手', is_default: true }])
    if (path.endsWith('/models')) {
      return Response.json({ default_model: 'Xing4.1-Preview', models: SAMPLE_MODELS })
    }
    if (path.endsWith('/sessions') && (!init?.method || init.method === 'GET')) {
      return Response.json([session])
    }
    if (path.endsWith('/runs') && init?.method === 'POST') {
      postedBodies.push(JSON.parse(String(init.body)))
      const stream = new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('data: {"type":"done","seq":1,"status":"completed"}\n\n'))
          controller.close()
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'x-session-id': 's1', 'x-run-id': 'r2', 'content-type': 'text/event-stream' },
      })
    }
    return Response.json({ ...session, runs: [], background_tasks: [] })
  })

  const latestRef: { current: ReturnType<typeof useSessionManager> | null } = { current: null }
  function Harness() {
    const m = useSessionManager(true)
    useEffect(() => {
      latestRef.current = m
    })
    return null
  }

  const view = mount(<Harness />)
  try {
    await view.render()
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
      await Promise.resolve()
    })

    // 历史会话曾用 retired-model 不在可用列表中 → 自动回退默认模型并给出轻提示
    expect(latestRef.current!.selectedModel).toBe('Xing4.1-Preview')
    expect(latestRef.current!.retiredModelNotice).toContain('retired-model')

    // 切换到 gpt-4o-mini → 轻提示消除,发送时 POST /runs 携带 model: "gpt-4o-mini"
    await act(async () => {
      latestRef.current!.onModelChange('gpt-4o-mini')
    })
    expect(latestRef.current!.selectedModel).toBe('gpt-4o-mini')
    expect(latestRef.current!.retiredModelNotice).toBeNull()

    await act(async () => {
      latestRef.current!.onSend('hello')
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(postedBodies).toHaveLength(1)
    expect(postedBodies[0].model).toBe('gpt-4o-mini')
  } finally {
    await view.unmount()
  }
})
