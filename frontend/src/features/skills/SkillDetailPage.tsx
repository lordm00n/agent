/*
Skill 详情页(设计稿 l4L0E):返回、元信息 chips、文件树 + 文本编辑器
(预览/编辑、未保存标记、保存草稿、校验条)、发布与版本区、绑定 Agents 区。
编辑只改草稿:首次保存自动建草稿并物化已发布文件;发布才生成不可变新版本。
*/

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ArrowLeft, Bot, CheckCircle2, ChevronDown, ChevronRight, FileText, Folder, Pencil, Upload } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  createSkillDraft,
  discardSkillDraft,
  fetchSkill,
  fetchSkillFiles,
  publishSkill,
  saveSkillDraftFile,
} from '@/lib/api'
import { agentEditPath } from '@/lib/routes'
import {
  buildFileTree,
  formatMonthDay,
  shortHash,
  validateSkillMarkdown,
  type FileTreeNode,
} from '@/lib/skills-state'
import type { SkillDetail, SkillFiles } from '@/lib/types'
import { cn } from '@/lib/utils'

function formatSize(size: number): string {
  return size >= 1024 ? `${(size / 1024).toFixed(1)} KB` : `${size} B`
}

export function SkillDetailPage({
  skillId,
  onBack,
  onNavigate,
}: {
  skillId: string
  onBack: () => void
  onNavigate: (path: string) => void
}) {
  const [detail, setDetail] = useState<SkillDetail | null>(null)
  const [files, setFiles] = useState<SkillFiles | null>(null)
  const [selected, setSelected] = useState('SKILL.md')
  const [edited, setEdited] = useState<Record<string, string>>({})
  const [mode, setMode] = useState<'preview' | 'edit'>('edit')
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(new Set())
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const discardDialog = useRef<HTMLDialogElement>(null)

  const reload = useCallback(async () => {
    const d = await fetchSkill(skillId)
    const loaded = await fetchSkillFiles(skillId, d.draft ? { draft: true } : undefined)
    setDetail(d)
    setFiles(loaded)
    setEdited({})
  }, [skillId])

  useEffect(() => {
    let cancelled = false
    // eslint-disable-next-line react/set-state-in-effect -- 挂载时拉后端数据,setState 均在 await 之后
    reload().catch((err) => {
      if (!cancelled) setError(err instanceof Error ? err.message : '加载 Skill 失败')
    })
    return () => {
      cancelled = true
    }
  }, [reload])

  const selectedFile = files?.files.find((f) => f.path === selected) ?? files?.files[0]
  const content = selectedFile ? (edited[selectedFile.path] ?? selectedFile.content ?? '') : ''
  const dirtyPaths = useMemo(
    () =>
      Object.keys(edited).filter((p) => {
        const f = files?.files.find((x) => x.path === p)
        return f && edited[p] !== (f.content ?? '')
      }),
    [edited, files],
  )
  const fileTree = useMemo(() => buildFileTree(files?.files ?? []), [files])
  const toggleFolder = (path: string) =>
    setCollapsed((prev) => {
      const next = new Set(prev)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  const skillMd = files?.files.find((f) => f.path === 'SKILL.md')
  const validation = skillMd
    ? validateSkillMarkdown(edited['SKILL.md'] ?? skillMd.content ?? '')
    : '缺少 SKILL.md'
  const latest = detail?.latest_version ?? null
  const baseVersion = detail?.versions.find((v) => v.id === detail.draft?.base_version_id)
  const stale = detail?.draft && latest && detail.draft.base_version_id !== latest.id

  const saveDraft = async () => {
    if (!files || !detail || dirtyPaths.length === 0) return
    setBusy(true)
    setError(null)
    let saved = 0
    try {
      let draft = detail.draft
      if (!draft) {
        draft = await createSkillDraft(skillId)
        if (draft.base_version_id !== files.version_id || draft.revision !== 1) {
          throw new Error('版本或草稿已更新，请先复制本地修改，再刷新核对后重试。')
        }
      }
      let revision = files.draft_revision ?? draft.revision
      for (const path of dirtyPaths) {
        const result = await saveSkillDraftFile(skillId, path, edited[path], revision, draft.id)
        revision = result.revision
        saved++
        setDetail({ ...detail, draft: result, has_draft: true })
        setFiles((prev) => prev && ({
          ...prev, source: 'draft', draft_revision: result.revision,
          files: prev.files.map((f) => f.path === path ? { ...f, content: edited[path] } : f),
        }))
      }
      await reload()
    } catch (err) {
      const reason = err instanceof Error ? err.message : '保存草稿失败，请重试。'
      setError(saved ? `已保存 ${saved}/${dirtyPaths.length} 个文件。${reason}` : reason)
    } finally {
      setBusy(false)
    }
  }

  const discard = async () => {
    discardDialog.current?.close()
    if (!detail?.draft || !files?.draft_revision) {
      setError('草稿状态已变化，请刷新页面后重试。')
      return
    }
    setBusy(true)
    setError(null)
    try {
      await discardSkillDraft(skillId, detail.draft.id, files.draft_revision)
      await reload().catch(() => setError('旧草稿已放弃，最新版本加载失败，请刷新页面。'))
    } catch (err) {
      setError(err instanceof Error ? err.message : '放弃草稿失败，请刷新核对后重试。')
    } finally {
      setBusy(false)
    }
  }

  const publish = async () => {
    if (!detail?.draft || !files?.draft_revision || dirtyPaths.length) {
      setError('请先保存草稿，核对文件后再发布。')
      return
    }
    setBusy(true)
    setError(null)
    try {
      await publishSkill(skillId, detail.draft.id, files.draft_revision)
      await reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '发布失败')
    } finally {
      setBusy(false)
    }
  }

  if (!detail) {
    return <p className="text-sm text-muted-foreground">{error ?? '加载中…'}</p>
  }

  return (
    <div className="flex flex-col gap-6 pb-16">
      <button
        type="button"
        className="flex w-fit items-center gap-2 text-sm text-muted-foreground transition-colors hover:text-foreground"
        onClick={onBack}
      >
        <ArrowLeft className="size-4" />
        Skills
      </button>

      <div className="flex items-start justify-between gap-4">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h1 className="font-heading text-3xl font-medium">{detail.name}</h1>
            {latest && (
              <span className="rounded-full bg-muted px-2.5 py-1 text-[11px] text-neutral-600">
                当前发布 v{latest.version_no}
              </span>
            )}
            {detail.draft && (
              <span className="rounded-full bg-muted px-2.5 py-1 text-[11px] text-neutral-600">草稿未发布</span>
            )}
          </div>
          <p className="mt-1 text-base text-muted-foreground">
            {detail.description}。Agent 运行时会按绑定版本注入沙箱。
          </p>
        </div>
        <div className="flex shrink-0 gap-2">
          <Button
            variant="outline"
            className="rounded-full"
            disabled={busy}
            onClick={() => {
              setSelected('SKILL.md')
              setMode('edit')
            }}
          >
            <Pencil className="size-[15px]" />
            编辑信息
          </Button>
          <Button className="rounded-full" disabled={busy || !detail.draft || !!stale} onClick={() => void publish()}>
            <Upload className="size-[15px]" />
            发布新版本
          </Button>
        </div>
      </div>

      <div className="flex flex-wrap gap-2 text-[13px] text-neutral-600">
        {latest && <span className="rounded-full bg-muted px-3 py-1.5">版本 v{latest.version_no} · {shortHash(latest.content_hash)}</span>}
        <span className="rounded-full bg-muted px-3 py-1.5">{files?.files.length ?? latest?.file_count ?? 0} 个文件</span>
        <span className="rounded-full bg-muted px-3 py-1.5">绑定 {detail.binding_count} 个 Agent</span>
        <span className="rounded-full bg-muted px-3 py-1.5">更新于 {formatMonthDay(detail.updated_at)}</span>
        <span className="rounded-full bg-muted px-3 py-1.5">{files?.source === 'draft' ? '正在看草稿' : '正在看已发布版'}</span>
      </div>

      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {stale && (
        <div className="flex items-center justify-between gap-3 rounded-xl border p-4 text-sm">
          <p>已有新版，旧草稿无法发布。请先复制需要保留的修改，再放弃旧草稿，基于最新版编辑。</p>
          <Button variant="outline" disabled={busy} onClick={() => discardDialog.current?.showModal()}>
            放弃旧草稿
          </Button>
          <dialog ref={discardDialog} aria-labelledby="discard-title" className="m-auto max-w-md rounded-xl bg-card p-6 text-foreground backdrop:bg-black/40">
            <h2 id="discard-title" className="font-medium">放弃「{detail.name}」的旧草稿？</h2>
            <p className="my-4">草稿和未保存的修改将无法恢复。已发布版本不受影响。</p>
            <div className="flex justify-end gap-3">
              <Button variant="outline" onClick={() => discardDialog.current?.close()}>取消</Button>
              <Button variant="destructive" onClick={() => void discard()}>放弃草稿</Button>
            </div>
          </dialog>
        </div>
      )}

      {/* 文件工作区:左文件树,右编辑器 */}
      <div className="flex gap-0 overflow-hidden rounded-xl border">
        <div className="flex w-[300px] shrink-0 flex-col border-r">
          <div className="px-4 py-3 text-sm font-medium">文件</div>
          <div className="flex flex-col pb-3">
            {fileTree.length === 0 ? (
              <p className="px-4 py-2 text-[13px] text-muted-foreground">暂无文件</p>
            ) : (
              <FileTreeRows
                nodes={fileTree}
                depth={0}
                selectedPath={selectedFile?.path ?? ''}
                collapsed={collapsed}
                onToggle={toggleFolder}
                onSelect={setSelected}
              />
            )}
          </div>
          <div className="mt-auto border-t px-4 py-3 text-[11px] text-neutral-400">
            对象存储:{latest ? `skills/${detail.name}/v${latest.version_no}/${shortHash(latest.content_hash)}` : '—'}
          </div>
        </div>

        <div className="flex min-w-0 flex-1 flex-col">
          <div className="flex items-center justify-between border-b px-4 py-2.5">
            <span className="flex items-center gap-2 text-sm font-medium">
              {selectedFile?.path ?? '—'}
              {dirtyPaths.length > 0 && (
                <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">有未保存修改</span>
              )}
            </span>
            <span className="flex items-center gap-2">
              <span className="flex rounded-full bg-muted p-0.5 text-xs">
                {(['preview', 'edit'] as const).map((m) => (
                  <button
                    key={m}
                    type="button"
                    onClick={() => setMode(m)}
                    className={cn('rounded-full px-3 py-1', mode === m ? 'bg-foreground text-background' : 'text-muted-foreground')}
                  >
                    {m === 'preview' ? '预览' : '编辑'}
                  </button>
                ))}
              </span>
              <Button
                size="sm"
                variant="outline"
                className="rounded-full"
                disabled={busy || dirtyPaths.length === 0}
                onClick={() => void saveDraft()}
              >
                保存草稿
              </Button>
            </span>
          </div>
          {selectedFile?.is_text ? (
            mode === 'edit' ? (
              <textarea
                value={content}
                readOnly={busy}
                onChange={(e) => selectedFile && setEdited((prev) => ({ ...prev, [selectedFile.path]: e.target.value }))}
                spellCheck={false}
                className="h-[430px] w-full resize-none bg-transparent p-4 font-mono text-[13px] leading-relaxed outline-none"
              />
            ) : (
              <pre className="h-[430px] overflow-auto p-4 font-mono text-[13px] leading-relaxed whitespace-pre-wrap">{content}</pre>
            )
          ) : (
            <p className="p-4 text-sm text-muted-foreground">二进制文件仅查看元信息，不可在线编辑。</p>
          )}
          <div className="flex items-center gap-2 bg-muted/60 px-4 py-2.5 text-[13px]">
            <CheckCircle2 className={cn('size-4', validation ? 'text-destructive' : 'text-green-600')} />
            <span className={validation ? 'text-destructive' : 'text-neutral-600'}>
              {validation ?? '校验通过：name 合法 · description 已填写 · SKILL.md 与引用文件完整'}
            </span>
          </div>
        </div>
      </div>

      {/* 发布与版本 + 绑定 Agents */}
      <div className="flex flex-wrap gap-6">
        <div className="min-w-[320px] flex-1 rounded-xl border p-5">
          <p className="text-sm font-medium">发布与版本</p>
          <div className="mt-3 flex items-center justify-between gap-3 rounded-lg bg-muted/60 px-4 py-3">
            <div>
              <p className="text-sm font-medium">
                {detail.draft ? `发布当前草稿为 v${(latest?.version_no ?? 0) + 1}` : '暂无草稿'}
              </p>
              <p className="text-[13px] text-muted-foreground">发布后生成不可变版本；已绑定 Agent 不会自动升级。</p>
            </div>
            <Button className="shrink-0 rounded-full" disabled={busy || !detail.draft || !!stale} onClick={() => void publish()}>
              发布{detail.draft ? ` v${(latest?.version_no ?? 0) + 1}` : ''}
            </Button>
          </div>
          {detail.draft && (
            <VersionRow
              label={`v${(latest?.version_no ?? 0) + 1}`}
              status="草稿"
              meta={`基于 v${baseVersion?.version_no ?? '—'} · 未发布`}
            />
          )}
          {detail.versions.map((v) => (
            <VersionRow
              key={v.id}
              label={`v${v.version_no}`}
              status="Ready"
              meta={`${shortHash(v.content_hash)} · ${formatMonthDay(v.published_at)}发布`}
              tail={`${detail.bindings.filter((b) => b.version_id === v.id).length} 个 Agent`}
            />
          ))}
        </div>

        <div className="min-w-[280px] flex-1 rounded-xl border p-5">
          <p className="text-sm font-medium">绑定 Agents</p>
          <div className="mt-2 flex flex-col">
            {detail.bindings.length === 0 && (
              <p className="py-2 text-[13px] text-muted-foreground">暂无 Agent 绑定此 Skill</p>
            )}
            {detail.bindings.map((b) => (
              <button
                key={b.agent_id + b.version_id}
                type="button"
                onClick={() => onNavigate(agentEditPath(b.agent_id))}
                className="flex items-center gap-3 py-2.5 text-left transition-colors hover:bg-muted/40"
              >
                <span className="flex size-[30px] shrink-0 items-center justify-center rounded-full bg-foreground text-background">
                  <Bot className="size-[15px]" />
                </span>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{b.agent_name || b.agent_id}</span>
                  <span className="block text-[13px] text-muted-foreground">当前使用 v{b.version_no}</span>
                </span>
                <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">
                  {latest && b.version_no < latest.version_no ? `可升级 v${latest.version_no}` : '已是最新'}
                </span>
              </button>
            ))}
          </div>
          <p className="border-t pt-3 text-xs text-neutral-400">
            发布新版本后，上面 Agent 仍停留在各自绑定版本；需要在 Agent 详情页单独升级。
          </p>
        </div>
      </div>
    </div>
  )
}

function FileTreeRows({
  nodes,
  depth,
  selectedPath,
  collapsed,
  onToggle,
  onSelect,
}: {
  nodes: FileTreeNode[]
  depth: number
  selectedPath: string
  collapsed: ReadonlySet<string>
  onToggle: (path: string) => void
  onSelect: (path: string) => void
}) {
  return nodes.map((node) => {
    const indent = 12 + depth * 14
    if (node.kind === 'folder') {
      const isCollapsed = collapsed.has(node.path)
      return (
        <div key={node.path}>
          <button
            type="button"
            onClick={() => onToggle(node.path)}
            aria-expanded={!isCollapsed}
            className="flex w-full items-center gap-1.5 py-2 pr-3 text-left text-[13px] text-neutral-600 hover:bg-muted/50"
            style={{ paddingLeft: indent }}
          >
            {isCollapsed ? <ChevronRight className="size-4 shrink-0" /> : <ChevronDown className="size-4 shrink-0" />}
            <Folder className="size-4 shrink-0" />
            <span className="truncate font-medium">{node.name}</span>
          </button>
          {!isCollapsed && (
            <FileTreeRows
              nodes={node.children}
              depth={depth + 1}
              selectedPath={selectedPath}
              collapsed={collapsed}
              onToggle={onToggle}
              onSelect={onSelect}
            />
          )}
        </div>
      )
    }
    return (
      <button
        key={node.path}
        type="button"
        onClick={() => onSelect(node.path)}
        className={cn(
          'flex w-full items-center gap-1.5 py-2 pr-3 text-left text-[13px]',
          selectedPath === node.path ? 'bg-muted font-medium' : 'text-neutral-600 hover:bg-muted/50',
        )}
        style={{ paddingLeft: indent }}
      >
        <span className="size-4 shrink-0" />
        <FileText className="size-4 shrink-0" />
        <span className="min-w-0 flex-1 truncate">{node.name}</span>
        <span className="shrink-0 text-[11px] text-neutral-400">{formatSize(node.file.size)}</span>
      </button>
    )
  })
}

function VersionRow({ label, status, meta, tail }: { label: string; status: string; meta: string; tail?: string }) {
  return (
    <div className="flex items-center gap-3 border-b py-2.5 last:border-0">
      <span className="w-[34px] text-sm font-medium">{label}</span>
      <span
        className={cn(
          'rounded-full px-2 py-0.5 text-[11px]',
          status === 'Ready' ? 'bg-foreground text-background' : 'bg-muted text-neutral-600',
        )}
      >
        {status}
      </span>
      <span className="flex-1 truncate text-[13px] text-muted-foreground">{meta}</span>
      {tail && <span className="text-xs text-neutral-400">{tail}</span>}
    </div>
  )
}
