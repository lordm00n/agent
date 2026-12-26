/*
流式 Markdown 渲染测试:
1. 验证常见 Markdown 元素(标题/列表/行内代码/表格/链接)与 CJK 标点紧贴加粗正常渲染;
2. 验证流式阶段未闭合粗体与未闭合代码块自动修复,且流式结束后解锁复制按钮;
3. 验证代码块接入 @streamdown/code(Shiki) 产出语言标签、中文复制按钮与 --sdm-c 高亮 token;
4. 验证 MessageList 中助手回复走 Markdown 渲染而用户气泡保持纯文本。
*/

import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { afterEach, describe, expect, it } from 'vitest'

import { MarkdownContent } from './MarkdownContent'
import { MessageList } from '@/features/chat/MessageList'
import type { Conversation } from '@/lib/types'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let mounted: { root: Root; el: HTMLDivElement } | null = null

function render(node: React.ReactNode) {
  const el = document.createElement('div')
  document.body.appendChild(el)
  const root = createRoot(el)
  act(() => {
    root.render(node)
  })
  mounted = { root, el }
  return {
    el,
    rerender(next: React.ReactNode) {
      act(() => {
        root.render(next)
      })
    },
  }
}

afterEach(() => {
  if (mounted) {
    act(() => {
      mounted!.root.unmount()
    })
    mounted.el.remove()
    mounted = null
  }
})

describe('MarkdownContent & MessageList markdown rendering', () => {
  // 场景 1:渲染标题、列表、行内代码、表格与中文标点紧贴加粗(@streamdown/cjk)
  it('renders headings, lists, inline code, tables, and CJK bold emphasis', () => {
    const md = [
      '# 概览',
      '',
      '这里有**核心（已优化）**和 `pnpm test` 行内代码。',
      '',
      '- 第一项',
      '- 第二项',
      '',
      '| 字段 | 说明 |',
      '| --- | --- |',
      '| mode | 流式渲染 |',
    ].join('\n')

    const { el } = render(<MarkdownContent content={md} />)

    expect(el.querySelector('[data-streamdown="heading-1"]')?.textContent).toBe('概览')
    expect(el.querySelector('[data-streamdown="strong"]')?.textContent).toBe('核心（已优化）')
    expect(el.querySelector('[data-streamdown="inline-code"]')?.textContent).toBe('pnpm test')
    expect(el.querySelectorAll('[data-streamdown="list-item"]')).toHaveLength(2)
    expect(el.querySelector('[data-streamdown="table"]')?.textContent).toContain('流式渲染')
  })

  // 场景 2:流式输出未闭合粗体与未闭合代码块时不裸露原始语法,且流式态禁用复制、结束后启用
  it('repairs incomplete streaming syntax and toggles code copy button on stream completion', () => {
    // 阶段 A:流式末尾出现未闭合粗体,自动补全为 strong 而不显示原始 **
    const { el, rerender } = render(<MarkdownContent content="正在分析：**核心逻辑" streaming />)

    expect(el.querySelector('[data-streamdown="strong"]')?.textContent).toBe('核心逻辑')
    expect(el.textContent).not.toContain('**')

    // 阶段 B:继续流式输出未闭合代码块,标记 incomplete 且禁用复制按钮
    const partialFence = '正在分析：**核心逻辑**\n\n```ts\nconst count = 1'
    rerender(<MarkdownContent content={partialFence} streaming />)

    const block = el.querySelector('[data-streamdown="code-block"]')
    expect(block?.getAttribute('data-language')).toBe('ts')
    expect(block?.getAttribute('data-incomplete')).toBe('true')
    const copyBtn = el.querySelector<HTMLButtonElement>('[data-streamdown="code-block-copy-button"]')
    expect(copyBtn?.getAttribute('title')).toBe('复制代码')
    expect(copyBtn?.disabled).toBe(true)

    // 阶段 C:流式结束,incomplete 标记清除且复制按钮恢复可点
    const completed = '正在分析：**核心逻辑**\n\n```ts\nconst count = 1\n```'
    rerender(<MarkdownContent content={completed} streaming={false} />)
    expect(el.querySelector('[data-streamdown="code-block"]')?.getAttribute('data-incomplete')).toBeNull()
    expect(
      el.querySelector<HTMLButtonElement>('[data-streamdown="code-block-copy-button"]')?.disabled,
    ).toBe(false)
  })

  // 场景 3:代码块接入 @streamdown/code(Shiki) 后异步产出带 --sdm-c 颜色变量的高亮 token
  it('highlights fenced code blocks via @streamdown/code (Shiki)', async () => {
    const md = '```ts\nconst answer: number = 42\n```'
    const { el } = render(<MarkdownContent content={md} />)

    // 等待 lazy HighlightedCodeBlockBody 与 Shiki 语法包加载完成
    await act(async () => {
      for (let i = 0; i < 60; i++) {
        const colored = el.querySelector('[data-streamdown="code-block-body"] code span[style*="--sdm-c"]')
        if (colored) break
        await new Promise((r) => setTimeout(r, 50))
      }
    })

    const highlightedTokens = el.querySelectorAll(
      '[data-streamdown="code-block-body"] code span[style*="--sdm-c"]',
    )
    expect(highlightedTokens.length).toBeGreaterThan(0)
    expect(el.querySelector('[data-streamdown="code-block-header"]')?.textContent).toContain('ts')
  }, 10_000)

  // 场景 4:MessageList 中助手消息渲染 Markdown,用户消息气泡保持原始纯文本不解析
  it('renders assistant replies as Markdown while keeping user messages as plain text', () => {
    const conv: Conversation = {
      id: 's1',
      agentId: 'a1',
      title: 'Markdown 测试',
      mode: 'sandbox',
      workspaceDir: null,
      createdAt: 0,
      updatedAt: 0,
      entries: [
        { kind: 'user', id: 'u1', content: '# 不要解析成标题 **原样保留**' },
        { kind: 'assistant', id: 'a1', content: '## 结论\n\n使用 `streamdown` 渲染。' },
      ],
      phase: 'idle',
      isDraft: false,
      loaded: true,
      runStatus: 'completed',
      activeRunId: null,
      lastSeq: 2,
      compacting: false,
      backgroundTasks: [],
      runningTaskCount: 0,
    }

    const { el } = render(<MessageList conversation={conv} />)

    expect(el.textContent).toContain('# 不要解析成标题 **原样保留**')
    expect(el.querySelector('[data-streamdown="heading-1"]')).toBeNull()
    expect(el.querySelector('[data-streamdown="heading-2"]')?.textContent).toBe('结论')
    expect(el.querySelector('[data-streamdown="inline-code"]')?.textContent).toBe('streamdown')
  })
})
