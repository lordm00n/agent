/*
新建/编辑 Agent 共用表单(设计稿 gW1kj / w7SfV):名称 + AGENTS.md + 操作区;
编辑模式多出 ID 徽标与删除区,删除走确认弹窗(YA7Ci)防误删。
校验错误就地替换 helper 文案;保存/删除失败显示后端 detail。
*/

import { useEffect, useState } from 'react'
import { ArrowLeft, Bot, Box, Folder, Laptop, Plus, Sparkles, X } from 'lucide-react'
import { Dialog as DialogPrimitive } from 'radix-ui'

import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import { createAgent, deleteAgent, fetchAgents, fetchSkill, fetchSkills, updateAgent } from '@/lib/api'
import {
  addLocalDir,
  addOrchestrationTarget,
  removeLocalDir,
  removeOrchestrationTarget,
  selectableOrchestrationAgents,
  validateAgentForm,
} from '@/lib/agents-state'
import { dirBasename } from '@/lib/chat-state'
import { addBinding, removeBinding, setBindingVersion, unboundSkills } from '@/lib/skills-state'
import type { Agent, SkillBindingInput, SkillDetail, SkillSummary } from '@/lib/types'
import { LocalDirPickerDialog } from './LocalDirPickerDialog'

export function AgentFormPage({
  agent,
  onBack,
}: {
  agent?: Agent // 传入 = 编辑模式;缺省 = 新建
  onBack: (changed: boolean) => void
}) {
  const editing = agent !== undefined
  const [name, setName] = useState(agent?.name ?? '')
  const [agentsMd, setAgentsMd] = useState(agent?.agents_md ?? '')
  const [bindings, setBindings] = useState<SkillBindingInput[]>(
    () => (agent?.skills ?? []).map((s) => ({ skill_id: s.skill_id, version_id: s.version_id })),
  )
  const [orchestrationTargets, setOrchestrationTargets] = useState<string[]>(
    () => (agent?.orchestration_targets ?? []).map((t) => t.agent_id),
  )
  const [allAgents, setAllAgents] = useState<Agent[]>([])
  const [agentsLoadError, setAgentsLoadError] = useState<string | null>(null)
  const [localDirs, setLocalDirs] = useState<string[]>(() => agent?.local_dirs ?? [])
  const [dirPickerOpen, setDirPickerOpen] = useState(false)
  const [library, setLibrary] = useState<SkillSummary[]>([])
  const [details, setDetails] = useState<Record<string, SkillDetail>>({})

  const loadAllAgents = () => {
    setAgentsLoadError(null)
    fetchAgents()
      .then((list) => setAllAgents(list))
      .catch((err) =>
        setAgentsLoadError(err instanceof Error ? err.message : '加载站内 Agent 列表失败'),
      )
  }

  // 拉 Skill 库、站内 Agent 列表与已绑 skill 的版本历史;加载失败给出就地重试提示,不静默空列表
  useEffect(() => {
    let cancelled = false
    fetchAgents()
      .then((list) => {
        if (!cancelled) {
          setAllAgents(list)
          setAgentsLoadError(null)
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setAgentsLoadError(err instanceof Error ? err.message : '加载站内 Agent 列表失败')
        }
      })
    fetchSkills()
      .then(async (list) => {
        if (cancelled) return
        setLibrary(list)
        const bound = await Promise.all(
          (agent?.skills ?? []).map((s) => fetchSkill(s.skill_id).catch(() => null)),
        )
        if (!cancelled) {
          setDetails(Object.fromEntries(bound.filter((d) => d !== null).map((d) => [d.id, d])))
        }
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 仅挂载时拉一次库
  }, [])

  const addSkill = (skill: SkillSummary) => {
    setBindings((prev) => addBinding(prev, skill))
    if (!details[skill.id]) {
      fetchSkill(skill.id)
        .then((d) => setDetails((prev) => ({ ...prev, [d.id]: d })))
        .catch(() => {})
    }
  }
  const [errors, setErrors] = useState<{ name?: string; agentsMd?: string }>({})
  const [saving, setSaving] = useState(false)
  const [submitError, setSubmitError] = useState<string | null>(null)
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const save = async () => {
    const errs = validateAgentForm(name, agentsMd)
    setErrors(errs)
    if (errs.name || errs.agentsMd) return
    setSaving(true)
    setSubmitError(null)
    try {
      if (editing)
        await updateAgent(agent.id, {
          name: name.trim(),
          agents_md: agentsMd,
          expected_revision: agent.revision,
          skills: bindings,
          local_dirs: localDirs,
          orchestration_targets: orchestrationTargets,
        })
      else await createAgent(name.trim(), agentsMd, bindings, localDirs, orchestrationTargets)
      onBack(true)
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const remove = async () => {
    if (!agent) return
    setDeleting(true)
    try {
      await deleteAgent(agent.id, agent.revision)
      onBack(true)
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : '删除失败')
      setConfirmOpen(false)
    } finally {
      setDeleting(false)
    }
  }

  return (
    <div className="flex max-w-3xl flex-col gap-7 pb-24">
      <button
        type="button"
        className="flex w-fit items-center gap-2 text-sm text-muted-foreground transition-colors hover:text-foreground"
        onClick={() => onBack(false)}
      >
        <ArrowLeft className="size-4" />
        Agents
      </button>

      <div>
        <h1 className="font-heading text-3xl font-medium">
          {editing ? agent.name : '新建 Agent'}
        </h1>
        <p className="mt-1 text-base text-muted-foreground">
          {editing ? '修改名称、Sandbox 配置或 Local 项目目录' : '配置名称、Sandbox 环境与 Local 项目目录，创建你的智能体'}
        </p>
      </div>

      {editing && (
        <div>
          <span className="rounded-full bg-muted px-3 py-1.5 font-mono text-[13px] text-neutral-400">
            ID: {agent.id}
          </span>
        </div>
      )}

      <div className="flex flex-col gap-7">
        <div className="flex flex-col gap-2">
          <label htmlFor="agent-name" className="text-sm font-medium">
            名称
          </label>
          <input
            id="agent-name"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="给 Agent 起个名字"
            className="h-10 w-full rounded-full border bg-card px-4 text-base outline-none placeholder:text-neutral-400 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
          />
          <span className={errors.name ? 'text-xs text-destructive' : 'text-xs text-neutral-400'}>
            {errors.name ?? (editing ? '最多 50 个字符' : '必填 · 至少 1 个字符')}
          </span>
        </div>

        {/* Sandbox 配置区块:AGENTS.md + 绑定 Sandbox Skills */}
        <section className="flex flex-col gap-5 rounded-xl border p-5">
          <div className="flex items-center gap-2 border-b pb-3">
            <span className="flex size-7 items-center justify-center rounded-lg bg-muted">
              <Box className="size-4 text-foreground" />
            </span>
            <div>
              <h2 className="text-sm font-semibold text-foreground">Sandbox 配置</h2>
              <p className="text-xs text-muted-foreground">
                专供 Sandbox 隔离沙箱运行时注入（含 AGENTS.md、受管 Skills 与 A2A 编排）
              </p>
            </div>
          </div>

          <div className="flex flex-col gap-2">
            <label htmlFor="agent-agents-md" className="text-sm font-medium">
              AGENTS.md
            </label>
            <Textarea
              id="agent-agents-md"
              value={agentsMd}
              onChange={(e) => setAgentsMd(e.target.value)}
              placeholder={'以 Markdown 定义这个 Agent 的角色与项目约定，例如：\n# 角色\n你是一个资深工程师，专注发现代码缺陷与安全隐患…'}
              className="field-sizing-fixed h-40 rounded-xl p-4 font-mono text-sm"
            />
            <span className={errors.agentsMd ? 'text-xs text-destructive' : 'text-xs text-neutral-400'}>
              {errors.agentsMd ?? '可选 · 最多 32000 个字符；运行时注入会话沙箱 /workspace/AGENTS.md，Agent 也可修改并回写'}
            </span>
          </div>

          {/* 绑定 Skills(设计稿 w7SfV/wNbzE):锁定具体版本,随保存一并提交,下个 run 生效 */}
          <div className="flex flex-col gap-2">
            <div className="flex items-center gap-2">
              <span className="text-sm font-medium">绑定 Sandbox Skills</span>
              <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">
                已选 {bindings.length} 个
              </span>
            </div>
            <div className="rounded-xl border">
              {bindings.length === 0 && (
                <p className="px-4 py-3 text-[13px] text-muted-foreground">尚未绑定 Skill</p>
              )}
              {bindings.map((b) => {
                const meta =
                  library.find((s) => s.id === b.skill_id) ??
                  agent?.skills?.find((s) => s.skill_id === b.skill_id)
                const versions =
                  details[b.skill_id]?.versions ??
                  (meta && 'latest_version' in meta && meta.latest_version
                    ? [meta.latest_version]
                    : meta && 'version_id' in meta
                      ? [{ id: meta.version_id, version_no: meta.version_no }]
                      : [])
                const current = versions.find((v) => v.id === b.version_id)
                const latestNo = Math.max(0, ...versions.map((v) => v.version_no))
                return (
                  <div key={b.skill_id} className="flex items-center gap-3 border-b px-4 py-3 last:border-0">
                    <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-muted">
                      <Sparkles className="size-4" />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm font-medium">{meta?.name ?? b.skill_id}</span>
                      <span className="block truncate text-[13px] text-muted-foreground">{meta?.description}</span>
                    </span>
                    <span className="flex shrink-0 items-center gap-1.5">
                      <select
                        aria-label="选择版本"
                        value={b.version_id}
                        onChange={(e) => setBindings((prev) => setBindingVersion(prev, b.skill_id, e.target.value))}
                        className="h-8 rounded-full border bg-card px-2 font-mono text-xs outline-none"
                      >
                        {versions.map((v) => (
                          <option key={v.id} value={v.id}>
                            v{v.version_no}
                          </option>
                        ))}
                      </select>
                      <span className="text-[11px] text-neutral-400">
                        {current && current.version_no === latestNo ? '最新' : '锁定'}
                      </span>
                    </span>
                    <button
                      type="button"
                      aria-label="移除"
                      onClick={() => setBindings((prev) => removeBinding(prev, b.skill_id))}
                      className="shrink-0 text-muted-foreground transition-colors hover:text-foreground"
                    >
                      <X className="size-4" />
                    </button>
                  </div>
                )
              })}
              <div className="flex items-center gap-2 px-4 py-3">
                <select
                  aria-label="从 Skill 库添加"
                  value=""
                  onChange={(e) => {
                    const skill = library.find((s) => s.id === e.target.value)
                    if (skill) addSkill(skill)
                  }}
                  className="h-9 flex-1 rounded-full border bg-card px-3 text-[13px] outline-none"
                >
                  <option value="">从 Sandbox Skill 库添加…</option>
                  {unboundSkills(library, bindings).map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.name}(v{s.latest_version?.version_no})
                    </option>
                  ))}
                </select>
                <span className="shrink-0 text-xs text-neutral-400">浏览库</span>
              </div>
            </div>
            <span className="text-xs text-neutral-400">绑定具体版本；保存后，下一次运行会同步到该 Agent 的会话沙箱。</span>
          </div>

          {/* Agent Orchestrator(设计稿 w7SfV / gW1kj):仅 Sandbox 生效,自动排除自身 */}
          <div className="flex flex-col gap-2">
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span className="text-sm font-medium">Agent Orchestrator</span>
                <span className="rounded-full bg-foreground px-2 py-0.5 text-[10px] font-semibold text-card">
                  A2A
                </span>
              </div>
              <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">
                已选 {orchestrationTargets.length} 个
              </span>
            </div>
            <div className="rounded-xl border">
              {orchestrationTargets.length === 0 && (
                <p className="px-4 py-3 text-[13px] text-muted-foreground">
                  尚未添加可编排 Agent，添加后可在 Sandbox 模式下经 A2A 协议调用目标 Agent
                </p>
              )}
              {orchestrationTargets.map((targetId) => {
                const live = allAgents.find((a) => a.id === targetId)
                const snap = agent?.orchestration_targets?.find((t) => t.agent_id === targetId)
                const targetName = live?.name ?? snap?.name ?? targetId
                const skillCount = live?.skills?.length ?? 0
                return (
                  <div key={targetId} className="flex items-center gap-3 border-b px-4 py-3 last:border-0">
                    <span className="flex size-9 shrink-0 items-center justify-center rounded-full bg-foreground text-card">
                      <Bot className="size-4" />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate text-sm font-medium">{targetName}</span>
                      <span className="block truncate text-[13px] text-muted-foreground">
                        {skillCount > 0 ? `站内 Agent · ${skillCount} 个 Skills` : '站内 Agent'}
                      </span>
                    </span>
                    <span className="shrink-0 rounded-full border px-2.5 py-0.5 text-[11px] text-neutral-600">
                      A2A · 站内
                    </span>
                    <button
                      type="button"
                      aria-label={`移除编排目标 ${targetName}`}
                      onClick={() =>
                        setOrchestrationTargets((prev) => removeOrchestrationTarget(prev, targetId))
                      }
                      className="shrink-0 text-muted-foreground transition-colors hover:text-foreground"
                    >
                      <X className="size-4" />
                    </button>
                  </div>
                )
              })}
              <div className="flex items-center gap-2 px-4 py-3">
                {agentsLoadError ? (
                  <div role="alert" className="flex flex-1 items-center justify-between gap-2 text-xs text-destructive">
                    <span>{agentsLoadError}</span>
                    <button
                      type="button"
                      onClick={loadAllAgents}
                      className="shrink-0 rounded-full border border-border bg-card px-2.5 py-1 font-medium text-foreground hover:border-foreground"
                    >
                      重试
                    </button>
                  </div>
                ) : (() => {
                  const candidates = selectableOrchestrationAgents(allAgents, agent?.id, orchestrationTargets)
                  return (
                    <>
                      <select
                        aria-label="添加可编排 Agent"
                        value=""
                        disabled={candidates.length === 0}
                        onChange={(e) => {
                          if (e.target.value) {
                            setOrchestrationTargets((prev) =>
                              addOrchestrationTarget(prev, e.target.value, agent?.id),
                            )
                          }
                        }}
                        className="h-9 flex-1 rounded-full border bg-card px-3 text-[13px] outline-none disabled:cursor-not-allowed disabled:opacity-60"
                      >
                        <option value="">
                          {candidates.length === 0
                            ? '暂无其他可添加的站内 Agent…'
                            : '从站内已创建 Agent 添加可编排目标…'}
                        </option>
                        {candidates.map((a) => (
                          <option key={a.id} value={a.id}>
                            {a.name}
                          </option>
                        ))}
                      </select>
                      <span className="shrink-0 text-xs text-neutral-400">选择 Agent</span>
                    </>
                  )
                })()}
              </div>
            </div>
            <span className="text-xs text-neutral-400">
              仅 Sandbox 模式提供 a2a_call_agent 工具；自动排除当前 Agent，运行时经标准 A2A 协议（SSE）编排目标。
            </span>
          </div>
        </section>

        {/* Local 配置区块:关联本机项目目录 */}
        <section className="flex flex-col gap-4 rounded-xl border p-5">
          <div className="flex items-center justify-between gap-2 border-b pb-3">
            <div className="flex items-center gap-2">
              <span className="flex size-7 items-center justify-center rounded-lg bg-muted">
                <Laptop className="size-4 text-foreground" />
              </span>
              <div>
                <div className="flex items-center gap-2">
                  <h2 className="text-sm font-semibold text-foreground">Local 配置</h2>
                  <span className="rounded-full bg-muted px-2 py-0.5 text-[11px] text-neutral-600">
                    已选 {localDirs.length} 个目录
                  </span>
                </div>
                <p className="text-xs text-muted-foreground">
                  关联本机项目目录；Local 会话以所选目录为工作目录，直接读取目录内 AGENTS.md 与本地 Skills
                </p>
              </div>
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="shrink-0 rounded-full"
              onClick={() => setDirPickerOpen(true)}
            >
              <Plus className="size-3.5" />
              添加目录
            </Button>
          </div>

          <div className="rounded-xl border">
            {localDirs.length === 0 ? (
              <p className="px-4 py-3 text-[13px] text-muted-foreground">
                尚未配置本地项目目录，点击右上角「添加目录」输入绝对路径或浏览本机文件夹
              </p>
            ) : (
              localDirs.map((dir) => (
                <div key={dir} className="flex items-center gap-3 border-b px-4 py-3 last:border-0">
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-muted">
                    <Folder className="size-4" />
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm font-medium">{dirBasename(dir)}</span>
                    <span className="block truncate font-mono text-xs text-muted-foreground" title={dir}>
                      {dir}
                    </span>
                  </span>
                  <button
                    type="button"
                    aria-label={`移除目录 ${dir}`}
                    onClick={() => setLocalDirs((prev) => removeLocalDir(prev, dir))}
                    className="shrink-0 text-muted-foreground transition-colors hover:text-foreground"
                  >
                    <X className="size-4" />
                  </button>
                </div>
              ))
            )}
          </div>
          <span className="text-xs text-neutral-400">
            须为本机存在的绝对路径；Local 模式不写入沙箱对象存储，并自动扫描 &lt;项目&gt;/.agents/skills 与 ~/.agents/skills。
          </span>
        </section>

        {submitError && <p className="text-sm text-destructive">{submitError}</p>}

        <div className="flex justify-end gap-3">
          <Button
            variant="outline"
            size="lg"
            className="rounded-full"
            disabled={saving}
            onClick={() => onBack(false)}
          >
            取消
          </Button>
          <Button size="lg" className="rounded-full" disabled={saving} onClick={() => void save()}>
            {saving ? '保存中…' : editing ? '保存' : '创建'}
          </Button>
        </div>

        {editing && (
          <div className="mt-7 flex items-center justify-between border-t border-neutral-300 pt-4">
            <div>
              <p className="text-sm font-medium">删除此 Agent</p>
              <p className="text-xs text-muted-foreground">删除后数据不可恢复，请慎重操作</p>
            </div>
            <Button variant="destructive" size="lg" className="rounded-full" onClick={() => setConfirmOpen(true)}>
              删除
            </Button>
          </div>
        )}
      </div>

      <LocalDirPickerDialog
        open={dirPickerOpen}
        onOpenChange={setDirPickerOpen}
        existingDirs={localDirs}
        onSelect={(path) => setLocalDirs((prev) => addLocalDir(prev, path))}
      />

      {/* 删除确认弹窗(设计稿 YA7Ci):radix Dialog 自带焦点管理与 ESC/遮罩关闭 */}
      <DialogPrimitive.Root open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogPrimitive.Portal>
          <DialogPrimitive.Overlay className="fixed inset-0 bg-black/40" />
          <DialogPrimitive.Content className="fixed top-1/2 left-1/2 w-[440px] max-w-[90vw] -translate-x-1/2 -translate-y-1/2 rounded-xl border bg-card p-6">
            <DialogPrimitive.Title className="font-heading text-lg font-medium">
              删除「{agent?.name}」？
            </DialogPrimitive.Title>
            <DialogPrimitive.Description className="mt-4 text-sm leading-relaxed text-muted-foreground">
              删除后无法恢复，该 Agent 的配置将被永久移除。
            </DialogPrimitive.Description>
            <div className="mt-4 flex justify-end gap-3">
              <DialogPrimitive.Close asChild>
                <Button variant="outline" className="rounded-full" disabled={deleting}>
                  取消
                </Button>
              </DialogPrimitive.Close>
              <Button
                variant="destructive"
                className="rounded-full"
                disabled={deleting}
                onClick={() => void remove()}
              >
                {deleting ? '删除中…' : '删除'}
              </Button>
            </div>
          </DialogPrimitive.Content>
        </DialogPrimitive.Portal>
      </DialogPrimitive.Root>
    </div>
  )
}
