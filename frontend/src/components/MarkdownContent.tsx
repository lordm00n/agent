/*
流式 Markdown 渲染组件(基于 streamdown + @streamdown/code + @streamdown/cjk):
统一服务于主对话助手回复与 SubAgent 只读时间线,样式通过 index.css 中的
.markdown-content 规则对齐 DESIGN.md(纸白画布 + 纯黑主色 + 1px 发丝线 + 无阴影)。
插件与配置保持模块级单例,避免流式增量渲染时重建 Shiki 高亮器。
*/

import { cjk } from '@streamdown/cjk'
import { createCodePlugin, type ThemeInput } from '@streamdown/code'
import {
  Streamdown,
  type ControlsConfig,
  type PluginConfig,
  type StreamdownTranslations,
} from 'streamdown'

import { cn } from '@/lib/utils'

const SHIKI_THEME: [ThemeInput, ThemeInput] = ['github-light', 'github-light']

const PLUGINS: PluginConfig = {
  code: createCodePlugin({ themes: SHIKI_THEME }),
  cjk,
}

const CONTROLS: ControlsConfig = {
  code: { copy: true, download: false },
  table: { copy: true, download: false, fullscreen: false },
}

const TRANSLATIONS: Partial<StreamdownTranslations> = {
  close: '关闭',
  copied: '已复制',
  copyCode: '复制代码',
  copyLink: '复制链接',
  copyTable: '复制表格',
  copyTableAsCsv: '复制为 CSV',
  copyTableAsMarkdown: '复制为 Markdown',
  copyTableAsTsv: '复制为 TSV',
  externalLinkWarning: '即将离开当前页面并打开外部链接，请确认链接来源可信。',
  imageNotAvailable: '图片不可用',
  openExternalLink: '打开外部链接',
  openLink: '打开链接',
}

export function MarkdownContent({
  content,
  streaming = false,
  className,
}: {
  content: string
  streaming?: boolean
  className?: string
}) {
  return (
    <Streamdown
      plugins={PLUGINS}
      shikiTheme={SHIKI_THEME}
      controls={CONTROLS}
      translations={TRANSLATIONS}
      isAnimating={streaming}
      caret="block"
      className={cn('markdown-content space-y-3 text-sm leading-relaxed text-foreground', className)}
    >
      {content}
    </Streamdown>
  )
}
