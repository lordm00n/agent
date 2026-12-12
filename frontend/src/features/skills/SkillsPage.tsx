/*
Skills 容器与管理页(设计稿 y2M9z):列表/详情由 URL 路由决定
(/skills · /skills/:id),刷新/直达可恢复。管理页含标题、上传 ZIP 区、
搜索与表格(Skill 名称/描述/最新版本+hash/绑定 Agents/更新/Ready 状态)。
*/

import { useCallback, useEffect, useRef, useState } from 'react'
import { Search, Upload } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { fetchSkills, uploadSkillZip } from '@/lib/api'
import { SKILLS_PATH, skillDetailPath, type Route } from '@/lib/routes'
import { filterSkills, formatMonthDay, shortHash } from '@/lib/skills-state'
import type { SkillSummary } from '@/lib/types'
import { SkillDetailPage } from './SkillDetailPage'

export function SkillsPage({
  route,
  tabActive,
  onNavigate,
}: {
  route: Route
  tabActive: boolean
  onNavigate: (path: string) => void
}) {
  const [skills, setSkills] = useState<SkillSummary[] | null>(null)
  const [error, setError] = useState<string | null>(null)

  const refresh = useCallback(async () => {
    try {
      setSkills(await fetchSkills())
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载 Skills 失败')
    }
  }, [])

  useEffect(() => {
    if (tabActive) {
      // eslint-disable-next-line react/set-state-in-effect -- Tab 激活时拉后端数据,refresh 的 setState 均在 await 之后
      void refresh()
    }
  }, [tabActive, refresh])

  return (
    <div className="h-full min-w-0 flex-1 overflow-y-auto rounded-l-2xl bg-card px-12 pt-10">
      {route.page === 'skills' && (
        <SkillsList
          skills={skills}
          error={error}
          onRetry={() => void refresh()}
          onUploaded={() => void refresh()}
          onOpen={(id) => onNavigate(skillDetailPath(id))}
        />
      )}
      {route.page === 'skill-detail' && (
        <SkillDetailPage
          key={route.id}
          skillId={route.id}
          onBack={() => onNavigate(SKILLS_PATH)}
          onNavigate={onNavigate}
        />
      )}
    </div>
  )
}

function SkillsList({
  skills,
  error,
  onRetry,
  onUploaded,
  onOpen,
}: {
  skills: SkillSummary[] | null
  error: string | null
  onRetry: () => void
  onUploaded: () => void
  onOpen: (id: string) => void
}) {
  const [query, setQuery] = useState('')
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const fileRef = useRef<HTMLInputElement>(null)
  const rows = skills ? filterSkills(skills, query) : null

  const upload = async (file: File | undefined) => {
    if (!file) return
    setUploading(true)
    setUploadError(null)
    try {
      await uploadSkillZip(file)
      onUploaded()
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : '上传失败')
    } finally {
      setUploading(false)
    }
  }

  return (
    <div className="flex flex-col gap-6 pb-10">
      <header className="flex items-center justify-between">
        <div>
          <h1 className="font-heading text-3xl font-medium">Sandbox Skills</h1>
          <p className="mt-1 text-base text-muted-foreground">
            管理可注入 Agent 沙箱的技能包：上传、版本与绑定关系
          </p>
        </div>
        <Button size="lg" className="rounded-full" disabled={uploading} onClick={() => fileRef.current?.click()}>
          {uploading ? '上传中…' : '＋ 上传 Skill'}
        </Button>
      </header>

      <input
        ref={fileRef}
        type="file"
        accept=".zip,application/zip"
        className="hidden"
        onChange={(e) => {
          void upload(e.target.files?.[0])
          e.target.value = ''
        }}
      />

      <div className="flex h-9 w-80 items-center gap-2 rounded-full bg-muted px-3">
        <Search className="size-4 shrink-0 text-neutral-400" />
        <input
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="搜索 Skill…"
          className="w-full bg-transparent text-[13px] outline-none placeholder:text-neutral-400"
        />
      </div>

      <div
        className="flex items-center gap-4 rounded-xl bg-muted/60 px-5 py-4"
        onDragOver={(e) => e.preventDefault()}
        onDrop={(e) => {
          e.preventDefault()
          void upload(e.dataTransfer.files?.[0])
        }}
      >
        <span className="flex size-10 shrink-0 items-center justify-center rounded-lg bg-card">
          <Upload className="size-[18px]" />
        </span>
        <div className="min-w-0 flex-1">
          <p className="text-sm font-medium">上传 Skill 包</p>
          <p className="text-[13px] text-muted-foreground">
            拖拽 ZIP 到此处，或点击选择文件 · 支持包含多个 SKILL.md 的压缩包，校验通过后生成新版本
          </p>
        </div>
        <Button variant="outline" className="rounded-full bg-card" disabled={uploading} onClick={() => fileRef.current?.click()}>
          选择 ZIP
        </Button>
      </div>
      {uploadError && <p className="text-sm text-destructive">{uploadError}</p>}

      {error ? (
        <div className="flex items-center gap-3">
          <span className="text-sm text-destructive">{error}</span>
          <Button size="sm" variant="outline" onClick={onRetry}>
            重试
          </Button>
        </div>
      ) : rows === null ? (
        <p className="text-sm text-muted-foreground">加载中…</p>
      ) : rows.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          {skills && skills.length > 0 ? '没有匹配的 Skill' : '还没有 Skill，上传 ZIP 导入第一个技能包'}
        </p>
      ) : (
        <div>
          <div className="flex bg-muted px-4 py-2.5 text-xs font-semibold text-neutral-600">
            <span className="w-[200px]">SKILL 名称</span>
            <span className="flex-1">描述</span>
            <span className="w-[120px]">最新版本</span>
            <span className="w-[110px]">绑定 AGENTS</span>
            <span className="w-[100px]">更新</span>
            <span className="w-[84px]">状态</span>
          </div>
          {rows.map((s) => (
            <div
              key={s.id}
              className="flex cursor-pointer items-center border-b px-4 py-3.5 transition-colors hover:bg-muted/50"
              onClick={() => onOpen(s.id)}
            >
              <span className="w-[200px] truncate text-sm font-medium">{s.name}</span>
              <span className="flex-1 truncate text-[13px] text-muted-foreground">{s.description || '—'}</span>
              <span className="w-[120px] font-mono text-[13px] text-muted-foreground">
                {s.latest_version ? `v${s.latest_version.version_no} · ${shortHash(s.latest_version.content_hash)}` : '—'}
              </span>
              <span className="w-[110px] text-[13px] text-muted-foreground">{s.binding_count} 个 Agent</span>
              <span className="w-[100px] text-[13px] text-muted-foreground">{formatMonthDay(s.updated_at)}</span>
              <span className="w-[84px]">
                {s.latest_version ? (
                  <span className="inline-flex items-center gap-1.5 rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">
                    <span className="size-1.5 rounded-full bg-green-600" />
                    Ready
                  </span>
                ) : (
                  '—'
                )}
                {s.has_draft && <span className="ml-1 text-[11px] text-muted-foreground">草稿</span>}
              </span>
            </div>
          ))}
        </div>
      )}
      <p className="text-xs text-neutral-400">
        在 Agent 详情页选择要绑定的 Skill 与版本；绑定会在下一次运行时同步到该 Agent 的会话沙箱。
      </p>
    </div>
  )
}
