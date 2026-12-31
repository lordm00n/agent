/*
多模态图片粘贴与消息/工具回显交互测试(对齐设计稿:对话页 · 图片粘贴与多模态消息 + 图片粘贴与多模态消息交互规范):
覆盖:
1) chat-state:tool_end.attachments 透传、entriesFromRuns 重建用户与工具图片附件、modelSupportsImage
2) ModelSelector:视觉模型显示 eye 图标,纯文本模型不显示 eye 图标
3) Composer:粘贴/选图上传、上传中锁定发送钮、纯图无文字发送、GIF 徽标、失败重试/超限/格式不符/503 无静默失败、纯文本模型提示
4) MessageList:单图+文字、多图超4张 +N 折叠、纯图无空白黑气泡、灯箱放大
5) ToolCallCard(view_image):默认折叠,展开展示入参摘要 + 带时间戳的关键帧图集 + 点击灯箱
*/

import { act } from 'react'
import { createRoot } from 'react-dom/client'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { clearAttachmentCache } from '@/lib/api'
import { applyEvent, createConversation, entriesFromRuns, modelSupportsImage } from '@/lib/chat-state'
import type { Conversation, ImageAttachment, ModelOption, RunRecord } from '@/lib/types'
import { Composer } from './Composer'
import { MessageList } from './MessageList'
import { ModelSelector } from './ModelSelector'
import { ToolCallCard } from './ToolCallCard'

const VISION_MODEL: ModelOption = {
  id: 'Xing4.1-Preview',
  provider: 'teleai',
  context_window: 1000000,
  is_default: true,
  input_modalities: ['text', 'image'],
}

const TEXT_MODEL: ModelOption = {
  id: 'deepseek-reasoner',
  provider: 'deepseek',
  context_window: 128000,
  is_default: false,
  input_modalities: ['text'],
}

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
  clearAttachmentCache()
  if (!URL.createObjectURL) {
    Object.defineProperty(URL, 'createObjectURL', { value: vi.fn(() => 'blob:mock-url'), writable: true })
  } else {
    vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock-url')
  }
  if (!URL.revokeObjectURL) {
    Object.defineProperty(URL, 'revokeObjectURL', { value: vi.fn(), writable: true })
  } else {
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
  }
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

// 场景 1:chat-state 纯函数 —— tool_end 携带 attachments,历史重建保留 user 与 tool 附件及视觉能力判断
it('propagates tool_end attachments and reconstructs user/tool attachments from run history', () => {
  const frame: ImageAttachment = {
    id: 'f1',
    media_type: 'image/png',
    width: 640,
    height: 360,
    byte_size: 20480,
    label: 'Frame 1/6 (t=0.0s)',
  }
  let c = createConversation('a1')
  c = applyEvent(c, { type: 'tool_start', seq: 1, id: 'tc1', name: 'view_image', args: { url: 'https://a.com/x.gif' } })
  c = applyEvent(c, { type: 'tool_end', seq: 2, id: 'tc1', result: '{"result":{"mode":"image_url"}}', attachments: [frame] })
  expect(c.entries[0]).toMatchObject({ kind: 'tool', id: 'tc1', attachments: [frame] })

  const userImg: ImageAttachment = { id: 'u1', media_type: 'image/png', width: 1280, height: 740, byte_size: 51200 }
  const run: RunRecord = {
    id: 'r1',
    session_id: 's1',
    seq: 1,
    trigger: 'user',
    prompt: '',
    status: 'completed',
    error: null,
    created_at: '2026-12-31T10:00:00Z',
    finished_at: '2026-12-31T10:00:05Z',
    messages: [
      { role: 'user', content: '', attachments: [userImg] },
      {
        role: 'assistant',
        content: null,
        tool_calls: [{ id: 'tc1', type: 'function', function: { name: 'view_image', arguments: '{"url":"https://a.com/x.gif"}' } }],
      },
      { role: 'tool', tool_call_id: 'tc1', content: '{"result":{"mode":"image_url"}}', attachments: [frame] },
      { role: 'assistant', content: '看完了' },
    ],
  }
  const entries = entriesFromRuns([run])
  expect(entries[0]).toMatchObject({ kind: 'user', content: '', attachments: [userImg] })
  expect(entries[1]).toMatchObject({ kind: 'tool', id: 'tc1', attachments: [frame] })
  expect(modelSupportsImage(VISION_MODEL)).toBe(true)
  expect(modelSupportsImage(TEXT_MODEL)).toBe(false)
})

// 场景 2:ModelSelector 视觉标识 —— 含 image 模态显示识图 eye 图标,纯文本模型不显示
it('shows vision eye icon only when model supports image modality', async () => {
  const view = mount(
    <ModelSelector
      models={[VISION_MODEL, TEXT_MODEL]}
      defaultModel={VISION_MODEL.id}
      selectedModel={VISION_MODEL.id}
      disabled={false}
      error={null}
      onSelect={vi.fn()}
      onRetry={vi.fn()}
    />,
  )
  try {
    await view.render()
    expect(view.el.querySelector('[data-testid="model-vision-icon"]')).toBeTruthy()

    await view.render(
      <ModelSelector
        models={[VISION_MODEL, TEXT_MODEL]}
        defaultModel={VISION_MODEL.id}
        selectedModel={TEXT_MODEL.id}
        disabled={false}
        error={null}
        onSelect={vi.fn()}
        onRetry={vi.fn()}
      />,
    )
    expect(view.el.querySelector('[data-testid="model-vision-icon"]')).toBeNull()
  } finally {
    await view.unmount()
  }
})

// 场景 3:Composer 图片上传四态 —— 上传中锁定发送、就绪允许纯图发送、GIF 角标、格式不符/503 失败重试与纯文本轻提示
it('handles image upload states, pure-image send, validation errors, retry, and text-only hint in Composer', async () => {
  let resolveUpload!: (res: Response) => void
  let failOnce = true
  vi.stubGlobal('fetch', vi.fn((path: string) => {
    if (path === '/api/v1/attachments/images') {
      if (failOnce) {
        failOnce = false
        return Promise.resolve(new Response(JSON.stringify({ detail: '图片存储尚未配置（未配置 S3）' }), { status: 503 }))
      }
      return new Promise<Response>((resolve) => {
        resolveUpload = resolve
      })
    }
    return Promise.resolve(new Response(new Blob(['img'], { type: 'image/gif' }), { status: 200 }))
  }))

  const onSend = vi.fn()
  const baseProps = {
    agentName: '通用助手',
    streaming: false,
    isDraft: true,
    mode: 'sandbox' as const,
    workspaceDir: null,
    agentLocalDirs: [],
    canSend: true,
    runningTasks: [],
    models: [VISION_MODEL, TEXT_MODEL],
    defaultModel: VISION_MODEL.id,
    selectedModel: TEXT_MODEL.id,
    visionModel: VISION_MODEL.id,
    onModelChange: vi.fn(),
    onCancelTask: vi.fn(async () => {}),
    onModeChange: vi.fn(),
    onWorkspaceDirChange: vi.fn(),
    onEditAgent: vi.fn(),
    onSend,
    onStop: vi.fn(),
  }

  const view = mount(<Composer {...baseProps} />)
  try {
    await view.render()
    const fileInput = view.el.querySelector<HTMLInputElement>('input[type="file"]')!
    expect(fileInput).toBeTruthy()

    // 1) 不支持的格式 -> 内联红字提示,不静默吞错
    const badFile = new File(['%PDF'], 'report.pdf', { type: 'application/pdf' })
    await act(async () => {
      Object.defineProperty(fileInput, 'files', { value: [badFile], configurable: true })
      fileInput.dispatchEvent(new Event('change', { bubbles: true }))
    })
    expect(view.el.textContent).toContain('仅支持 PNG、JPEG、WebP 或 GIF')

    // 2) 首次上传后端返回 503 -> 显示红框失败卡与「重试」按钮
    const gifFile = new File(['GIF89a'], 'demo.gif', { type: 'image/gif' })
    await act(async () => {
      Object.defineProperty(fileInput, 'files', { value: [gifFile], configurable: true })
      fileInput.dispatchEvent(new Event('change', { bubbles: true }))
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(view.el.textContent).toContain('demo.gif')
    expect(view.el.textContent).toContain('重试')

    // 3) 点击重试 -> 进入上传中态,锁定发送按钮为「上传中…」
    const retryBtn = Array.from(view.el.querySelectorAll<HTMLButtonElement>('button')).find((b) => b.textContent?.trim() === '重试')!
    await act(async () => {
      retryBtn.click()
    })
    expect(view.el.textContent).toContain('上传中…')
    const sendBtnLoading = view.el.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!
    expect(sendBtnLoading.disabled).toBe(true)

    // 4) 上传完成 -> 显示 GIF 角标 + 纯文本模型 view_image 轻提示,且允许纯图无文字发送
    await act(async () => {
      resolveUpload(
        Response.json(
          {
            id: 'att-1',
            attachment_id: 'att-1',
            media_type: 'image/gif',
            width: 320,
            height: 200,
            byte_size: 8192,
            preview_url: '/api/v1/attachments/att-1',
          },
          { status: 201 },
        ),
      )
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(view.el.textContent).toContain('GIF')
    expect(view.el.textContent).toContain('纯文本模型将经 view_image 识图')
    const sendBtnReady = view.el.querySelector<HTMLButtonElement>('button[aria-label="发送"]')!
    expect(sendBtnReady.disabled).toBe(false)

    await act(async () => {
      sendBtnReady.click()
    })
    expect(onSend).toHaveBeenCalledTimes(1)
    expect(onSend.mock.calls[0][0]).toBe('')
    expect(onSend.mock.calls[0][1]).toHaveLength(1)
    expect(onSend.mock.calls[0][1][0].id).toBe('att-1')
  } finally {
    await view.unmount()
  }
})

// 场景 4:MessageList 用户消息三种排布 —— 单图+文字、超 4 张 +N 折叠、纯图片无空白黑气泡
it('renders user message image layouts including +N overflow and pure-image without empty text bubble', async () => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(new Blob(['png'], { type: 'image/png' }), { status: 200 }))))
  const makeAtt = (i: number): ImageAttachment => ({
    id: `img-${i}`,
    media_type: 'image/png',
    width: 1280,
    height: 740,
    byte_size: 20480,
  })
  const conv: Conversation = {
    ...createConversation('a1'),
    isDraft: false,
    entries: [
      { kind: 'user', id: 'u1', content: '解释报错', attachments: [makeAtt(1)] },
      { kind: 'user', id: 'u2', content: '对比差异', attachments: [makeAtt(2), makeAtt(3), makeAtt(4), makeAtt(5), makeAtt(6)] },
      { kind: 'user', id: 'u3', content: '', attachments: [makeAtt(7)] },
    ],
  }
  const view = mount(<MessageList conversation={conv} />)
  try {
    await view.render()
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(view.el.textContent).toContain('解释报错')
    expect(view.el.textContent).toContain('1280×740')
    // 5 张图时第 4 格折叠显示 +2(前 3 张 + 末格覆盖剩余 2 张)
    expect(view.el.textContent).toContain('+2')
    // 纯图消息不渲染空白文本气泡
    const bubbles = view.el.querySelectorAll('[data-testid="user-text-bubble"]')
    expect(bubbles).toHaveLength(2)
  } finally {
    await view.unmount()
  }
})

// 场景 5:view_image ToolCallCard —— 默认折叠,展开显示入参摘要与带时间戳关键帧图集,点击打开大图灯箱
it('renders view_image ToolCallCard collapsed by default and shows keyframe gallery + lightbox when expanded', async () => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(new Response(new Blob(['png'], { type: 'image/png' }), { status: 200 }))))
  const frames: ImageAttachment[] = [
    { id: 'f1', media_type: 'image/png', width: 640, height: 360, byte_size: 40960, label: 'Frame 1/2 (t=0.0s)' },
    { id: 'f2', media_type: 'image/png', width: 640, height: 360, byte_size: 40960, label: 'Frame 2/2 (t=3.1s)' },
  ]
  const view = mount(
    <ToolCallCard
      name="view_image"
      args={{ url: 'https://repl.it/public/images/blog/lsp/formatting.gif' }}
      result={JSON.stringify({
        result: {
          source: 'url',
          url: 'https://repl.it/public/images/blog/lsp/formatting.gif',
          mode: 'image_url',
          is_gif: true,
          duration_sec: 4.8,
          selected_frames: 2,
        },
      })}
      status="success"
      attachments={frames}
    />,
  )
  try {
    await view.render()
    // 默认折叠:看不到帧标签
    expect(view.el.textContent).not.toContain('Frame 1/2')

    const trigger = view.el.querySelector<HTMLButtonElement>('button')!
    await act(async () => {
      trigger.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(view.el.textContent).toContain('image_url · S3')
    expect(view.el.textContent).toContain('Frame 1/2 (t=0.0s)')
    expect(view.el.textContent).toContain('Frame 2/2 (t=3.1s)')

    // 点击帧打开大图灯箱
    const frameBtn = view.el.querySelector<HTMLButtonElement>('[data-testid="attachment-open-f2"]')!
    await act(async () => {
      frameBtn.click()
    })
    const dialog = document.body.querySelector('[role="dialog"]')!
    expect(dialog).toBeTruthy()
    expect(dialog.textContent).toContain('Frame 2/2 (t=3.1s)')
  } finally {
    await view.unmount()
  }
})
