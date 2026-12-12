/*
本机目录选择弹窗:支持两种添加方式 —— 手动输入绝对路径(后端校验存在性)与
基于 GET /api/v1/local/directories 逐层点选本机文件夹。
*/

import { useCallback, useEffect, useState } from 'react'
import { ArrowUp, Folder, LoaderCircle, Plus } from 'lucide-react'
import { Dialog as DialogPrimitive } from 'radix-ui'

import { Button } from '@/components/ui/button'
import { validateLocalDirInput } from '@/lib/agents-state'
import { fetchLocalDirectories } from '@/lib/api'
import type { LocalDirectoriesResponse } from '@/lib/types'

export function LocalDirPickerDialog({
  open,
  onOpenChange,
  existingDirs,
  onSelect,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  existingDirs: string[]
  onSelect: (path: string) => void
}) {
  const [manualInput, setManualInput] = useState('')
  const [manualError, setManualError] = useState<string | null>(null)
  const [validatingManual, setValidatingManual] = useState(false)

  const [showHidden, setShowHidden] = useState(false)
  const [listing, setListing] = useState<LocalDirectoriesResponse | null>(null)
  const [loadingList, setLoadingList] = useState(false)
  const [listError, setListError] = useState<string | null>(null)
  const [pickError, setPickError] = useState<string | null>(null)

  const loadDir = useCallback(async (path: string | undefined, hidden: boolean) => {
    setLoadingList(true)
    setListError(null)
    setPickError(null)
    try {
      const data = await fetchLocalDirectories(path, hidden)
      setListing(data)
    } catch (err) {
      setListError(err instanceof Error ? err.message : '读取目录失败')
    } finally {
      setLoadingList(false)
    }
  }, [])

  useEffect(() => {
    if (!open) return
    setManualInput('')
    setManualError(null)
    setPickError(null)
    void loadDir(undefined, showHidden)
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 打开弹窗时从 Home 重新拉取
  }, [open])

  const toggleHidden = (checked: boolean) => {
    setShowHidden(checked)
    void loadDir(listing?.current, checked)
  }

  const commitPath = (canonicalPath: string) => {
    if (existingDirs.includes(canonicalPath)) {
      setPickError('该目录已在列表中')
      return
    }
    onSelect(canonicalPath)
    onOpenChange(false)
  }

  const handleManualAdd = async () => {
    const err = validateLocalDirInput(manualInput)
    if (err) {
      setManualError(err)
      return
    }
    setValidatingManual(true)
    setManualError(null)
    setPickError(null)
    try {
      const res = await fetchLocalDirectories(manualInput.trim(), showHidden)
      if (existingDirs.includes(res.current)) {
        setManualError('该目录已在列表中')
        return
      }
      onSelect(res.current)
      onOpenChange(false)
    } catch (e) {
      setManualError(e instanceof Error ? e.message : '目录不存在或无法访问')
    } finally {
      setValidatingManual(false)
    }
  }

  return (
    <DialogPrimitive.Root open={open} onOpenChange={onOpenChange}>
      <DialogPrimitive.Portal>
        <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/40" />
        <DialogPrimitive.Content className="fixed top-1/2 left-1/2 z-50 w-[560px] max-w-[92vw] -translate-x-1/2 -translate-y-1/2 rounded-xl border bg-card p-6 shadow-lg">
          <DialogPrimitive.Title className="font-heading text-lg font-medium">
            添加本地项目目录
          </DialogPrimitive.Title>
          <DialogPrimitive.Description className="mt-1 text-xs text-muted-foreground">
            输入本机绝对路径，或从下方目录树逐层选择。不支持相对路径或 ~。
          </DialogPrimitive.Description>

          {/* 手动输入绝对路径 */}
          <div className="mt-4 flex flex-col gap-1.5">
            <div className="flex items-center gap-2">
              <input
                value={manualInput}
                onChange={(e) => {
                  setManualInput(e.target.value)
                  if (manualError) setManualError(null)
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    void handleManualAdd()
                  }
                }}
                placeholder="例如：/Users/you/projects/my-app"
                aria-label="本地项目绝对路径"
                className="h-9 flex-1 rounded-full border bg-card px-3.5 font-mono text-xs outline-none placeholder:font-sans placeholder:text-neutral-400 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
              />
              <Button
                type="button"
                variant="outline"
                className="h-9 rounded-full"
                disabled={validatingManual}
                onClick={() => void handleManualAdd()}
              >
                <Plus className="size-3.5" />
                {validatingManual ? '校验中…' : '添加路径'}
              </Button>
            </div>
            {manualError && (
              <p role="alert" className="px-1 text-xs text-destructive">
                {manualError}
              </p>
            )}
          </div>

          {/* 逐层目录浏览 */}
          <div className="mt-4 flex flex-col gap-2">
            <div className="flex items-center justify-between gap-2">
              <div className="flex min-w-0 flex-1 items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className="h-7 shrink-0 rounded-full px-2.5 text-xs"
                  disabled={loadingList || !listing?.parent}
                  title={listing?.parent ? `返回上级：${listing.parent}` : '已是根目录'}
                  onClick={() => listing?.parent && void loadDir(listing.parent, showHidden)}
                >
                  <ArrowUp className="size-3.5" />
                  上级
                </Button>
                <span
                  className="min-w-0 flex-1 truncate rounded-full bg-muted px-3 py-1 font-mono text-xs text-neutral-600"
                  title={listing?.current ?? ''}
                >
                  {listing?.current ?? '加载中…'}
                </span>
              </div>
              <label className="flex shrink-0 cursor-pointer items-center gap-1.5 text-xs text-muted-foreground select-none">
                <input
                  type="checkbox"
                  checked={showHidden}
                  onChange={(e) => toggleHidden(e.target.checked)}
                  className="size-3.5 accent-foreground"
                />
                隐藏目录
              </label>
            </div>

            <div className="h-60 overflow-y-auto rounded-xl border bg-background/50">
              {loadingList ? (
                <div className="flex h-full items-center justify-center gap-2 text-xs text-muted-foreground">
                  <LoaderCircle className="size-4 animate-spin" />
                  加载目录中…
                </div>
              ) : listError ? (
                <div className="flex h-full flex-col items-center justify-center gap-2 px-4 text-center">
                  <p className="text-xs text-destructive">{listError}</p>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="rounded-full"
                    onClick={() => void loadDir(listing?.current, showHidden)}
                  >
                    重试
                  </Button>
                </div>
              ) : !listing || listing.directories.length === 0 ? (
                <div className="flex h-full items-center justify-center text-xs text-muted-foreground">
                  当前目录下没有子目录
                </div>
              ) : (
                <div className="divide-y">
                  {listing.directories.map((dir) => (
                    <button
                      key={dir.path}
                      type="button"
                      onClick={() => void loadDir(dir.path, showHidden)}
                      className="flex w-full items-center gap-2.5 px-3.5 py-2 text-left text-sm transition-colors hover:bg-muted"
                    >
                      <Folder className="size-4 shrink-0 text-muted-foreground" />
                      <span className="truncate">{dir.name}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
            {pickError && (
              <p role="alert" className="text-xs text-destructive">
                {pickError}
              </p>
            )}
          </div>

          <div className="mt-5 flex justify-end gap-2.5">
            <DialogPrimitive.Close asChild>
              <Button type="button" variant="outline" className="rounded-full">
                取消
              </Button>
            </DialogPrimitive.Close>
            <Button
              type="button"
              className="rounded-full"
              disabled={loadingList || !listing}
              onClick={() => listing && commitPath(listing.current)}
            >
              选择当前目录
            </Button>
          </div>
        </DialogPrimitive.Content>
      </DialogPrimitive.Portal>
    </DialogPrimitive.Root>
  )
}
