import { useEffect, useRef, useState } from 'react'
import { Popover } from 'antd'
import toast from 'react-hot-toast'
import {
  AlertCircle,
  CheckCircle2,
  Clock3,
  Download,
  ExternalLink,
  FolderOpen,
  Loader2,
  RefreshCw,
  Settings2,
  XCircle,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { useMarkdownExportStore } from '@/store/markdownExportStore'
import {
  ExportUnavailableError,
  isActiveExportStatus,
  type ExportJob,
  type ExportJobStatus,
} from '@/services/markdownExport'
import './MarkdownExportMenu.css'

interface MarkdownExportMenuProps {
  title: string
  content: string
}

const STATUS_LABELS: Record<ExportJobStatus, string> = {
  queued: '等待处理',
  choosing_path: '等待选择位置',
  running: '正在导出',
  completed: '已完成',
  failed: '导出失败',
  cancelled: '已取消',
}

function getErrorMessage(error: unknown) {
  return error instanceof Error && error.message ? error.message : '导出操作失败，请重试'
}

function formatJobTime(value: string) {
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

function jobProgress(job: ExportJob) {
  if (job.status === 'completed') return 100
  if (!job.bytes_total) return 0
  return Math.max(0, Math.min(100, Math.round((job.bytes_written / job.bytes_total) * 100)))
}

function downloadInBrowser(title: string, content: string) {
  const name = (title || 'note').replace(/[<>:"/\\|?*]/g, '_') || 'note'
  const url = URL.createObjectURL(new Blob([content], { type: 'text/markdown;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = name + '.md'
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function statusIcon(status: ExportJobStatus) {
  switch (status) {
    case 'running':
      return <Loader2 className="markdown-export-spin" />
    case 'completed':
      return <CheckCircle2 />
    case 'failed':
      return <AlertCircle />
    case 'cancelled':
      return <XCircle />
    case 'queued':
    case 'choosing_path':
      return <Clock3 />
  }
}

export function MarkdownExportMenu({ title, content }: MarkdownExportMenuProps) {
  const availability = useMarkdownExportStore((state) => state.availability)
  const initializing = useMarkdownExportStore((state) => state.initializing)
  const settings = useMarkdownExportStore((state) => state.settings)
  const jobs = useMarkdownExportStore((state) => state.jobs)
  const error = useMarkdownExportStore((state) => state.error)
  const initialize = useMarkdownExportStore((state) => state.initialize)
  const refreshJobs = useMarkdownExportStore((state) => state.refreshJobs)
  const setAskBeforeExport = useMarkdownExportStore((state) => state.setAskBeforeExport)
  const pickDirectory = useMarkdownExportStore((state) => state.pickDirectory)
  const startExport = useMarkdownExportStore((state) => state.startExport)
  const clearFinished = useMarkdownExportStore((state) => state.clearFinished)
  const openExport = useMarkdownExportStore((state) => state.openExport)
  const revealExport = useMarkdownExportStore((state) => state.revealExport)
  const openDirectory = useMarkdownExportStore((state) => state.openDirectory)

  const [panelOpen, setPanelOpen] = useState(false)
  const [pending, setPending] = useState<string | null>(null)
  const previousStatuses = useRef<Map<string, ExportJobStatus>>(new Map())

  const activeCount = jobs.filter((job) => isActiveExportStatus(job.status)).length
  const finishedCount = jobs.length - activeCount

  useEffect(() => {
    void initialize()
  }, [initialize])

  useEffect(() => {
    if (availability === 'unavailable') setPanelOpen(false)
  }, [availability])

  useEffect(() => {
    const previous = previousStatuses.current
    const next = new Map<string, ExportJobStatus>()
    for (const job of jobs) {
      const old = previous.get(job.id)
      if (old && isActiveExportStatus(old)) {
        if (job.status === 'completed') {
          toast.success(`已导出：${job.filename || job.title}`)
        } else if (job.status === 'failed') {
          toast.error(job.error || 'Markdown 导出失败')
        }
      }
      next.set(job.id, job.status)
    }
    previousStatuses.current = next
  }, [jobs])

  useEffect(() => {
    if (availability !== 'available' || activeCount === 0) return
    const timer = window.setInterval(() => {
      void refreshJobs()
    }, 750)
    return () => window.clearInterval(timer)
  }, [availability, activeCount, refreshJobs])

  const runAction = async (key: string, action: () => Promise<void>) => {
    if (pending) return
    setPending(key)
    try {
      await action()
    } catch (caught) {
      if (!(caught instanceof ExportUnavailableError)) {
        toast.error(getErrorMessage(caught))
      }
    } finally {
      setPending(null)
    }
  }

  const handleStartExport = async () => {
    if (pending) return
    setPending('export')
    try {
      await startExport(title, content)
    } catch (caught) {
      if (caught instanceof ExportUnavailableError) {
        downloadInBrowser(title, content)
        setPanelOpen(false)
        return
      }
      toast.error(getErrorMessage(caught))
    } finally {
      setPending(null)
    }
  }

  const handleRetry = async () => {
    if (pending) return
    setPending('retry')
    try {
      await initialize(true)
    } finally {
      setPending(null)
    }
  }

  const handleOpen = (jobId: string) => {
    void runAction(`open-${jobId}`, () => openExport(jobId))
  }

  const handleReveal = (jobId: string) => {
    void runAction(`reveal-${jobId}`, () => revealExport(jobId))
  }

  if (availability === 'unavailable') {
    return (
      <Button variant="ghost" size="sm" onClick={() => downloadInBrowser(title, content)}>
        <Download />导出 Markdown
      </Button>
    )
  }

  const panel = (
    <div className="markdown-export-panel" role="dialog" aria-label="Markdown 导出">
      <div className="markdown-export-panel-head">
        <div className="markdown-export-heading">
          <strong className="markdown-export-heading-main">下载</strong>
          <span className="markdown-export-heading-meta">
            {activeCount > 0 ? `${activeCount} 个导出进行中` : 'Markdown 导出记录'}
          </span>
        </div>
      </div>

      {availability === 'error' ? (
        <div className="markdown-export-error-state">
          <AlertCircle className="markdown-export-state-icon" />
          <p>{error || '无法连接导出服务'}</p>
          <Button variant="outline" size="sm" onClick={() => void handleRetry()} disabled={pending !== null}>
            {pending === 'retry' ? <Loader2 className="markdown-export-spin" /> : <RefreshCw />}
            重试
          </Button>
        </div>
      ) : !settings ? (
        <div className="markdown-export-loading">
          <Loader2 className="markdown-export-spin" />
          <p>{initializing ? '正在读取导出设置…' : '正在检查导出服务…'}</p>
        </div>
      ) : (
        <div className="markdown-export-panel-body">
          <div className="markdown-export-directory">
            <div className="markdown-export-directory-copy">
              <span className="markdown-export-directory-label">保存目录</span>
              <span className="markdown-export-path" title={settings.directory}>{settings.directory}</span>
            </div>
            <div className="markdown-export-directory-actions">
              <button
                type="button"
                className="markdown-export-mini-button"
                onClick={() => void runAction('open-directory', openDirectory)}
                disabled={pending !== null}
                title="打开保存目录"
                aria-label="打开保存目录"
              >
                {pending === 'open-directory' ? <Loader2 className="markdown-export-spin" /> : <FolderOpen />}
              </button>
              <button
                type="button"
                className="markdown-export-mini-button markdown-export-change-button"
                onClick={() => void runAction('directory', pickDirectory)}
                disabled={pending !== null}
                title="更改保存目录"
                aria-label="更改保存目录"
              >
                {pending === 'directory' ? <Loader2 className="markdown-export-spin" /> : <Settings2 />}
                更改
              </button>
            </div>
          </div>

          <div className="markdown-export-toggle">
            <div className="markdown-export-toggle-copy">
              <span className="markdown-export-toggle-title">每次导出时询问保存位置</span>
              <span className="markdown-export-toggle-hint">关闭时自动保存到上面的目录</span>
            </div>
            <Switch
              checked={settings.ask_before_export}
              onCheckedChange={(checked) => {
                void runAction('toggle', () => setAskBeforeExport(checked))
              }}
              disabled={pending !== null}
              aria-label="每次导出时询问保存位置"
            />
          </div>

          <Button
            size="sm"
            className="markdown-export-start"
            onClick={() => void handleStartExport()}
            disabled={pending !== null}
          >
            {pending === 'export' ? <Loader2 className="markdown-export-spin" /> : <Download />}
            导出 Markdown
          </Button>

          {error && (
            <p className="markdown-export-error" role="alert">
              <AlertCircle />
              <span>{error}</span>
            </p>
          )}

          <div className="markdown-export-history">
            <div className="markdown-export-history-head">
              <span className="markdown-export-history-title">最近导出</span>
              {finishedCount > 0 && (
                <button
                  type="button"
                  className="markdown-export-link-button"
                  onClick={() => void runAction('clear', clearFinished)}
                  disabled={pending !== null}
                >
                  {pending === 'clear' ? '正在清理…' : '清空已结束'}
                </button>
              )}
            </div>

            {jobs.length === 0 ? (
              <p className="markdown-export-empty">还没有导出记录</p>
            ) : (
              <div className="markdown-export-jobs">
                {jobs.map((job) => {
                  const active = isActiveExportStatus(job.status)
                  const statusClass = active ? 'is-active' : `is-${job.status}`
                  const percent = jobProgress(job)
                  return (
                    <div className="markdown-export-job" key={job.id}>
                      <span className={`markdown-export-job-icon ${statusClass}`}>
                        {statusIcon(job.status)}
                      </span>
                      <div className="markdown-export-job-main">
                        <div className="markdown-export-job-top">
                          <span
                            className="markdown-export-job-name"
                            title={job.path || job.filename || job.title}
                          >
                            {job.filename || job.title}
                          </span>
                          <span className={`markdown-export-job-status ${statusClass}`}>
                            {STATUS_LABELS[job.status]}
                          </span>
                        </div>

                        {active && (
                          <div
                            className="markdown-export-progress"
                            role="progressbar"
                            aria-label="导出进度"
                            aria-valuemin={0}
                            aria-valuemax={100}
                            aria-valuenow={job.status === 'running' ? percent : undefined}
                          >
                            <span style={{ width: `${percent}%` }} />
                          </div>
                        )}

                        {job.error && <p className="markdown-export-job-error">{job.error}</p>}
                        {job.path && (
                          <p className="markdown-export-job-path" title={job.path}>{job.path}</p>
                        )}

                        <div className="markdown-export-job-meta">
                          <span>{formatJobTime(job.created_at)}</span>
                          {job.status === 'completed' && job.path && (
                            <span className="markdown-export-job-actions">
                              <button
                                type="button"
                                className="markdown-export-mini-button"
                                onClick={() => handleReveal(job.id)}
                                disabled={pending !== null}
                                title="在文件夹中显示"
                                aria-label={`在文件夹中显示 ${job.filename || job.title}`}
                              >
                                {pending === `reveal-${job.id}`
                                  ? <Loader2 className="markdown-export-spin" />
                                  : <FolderOpen />}
                              </button>
                              <button
                                type="button"
                                className="markdown-export-mini-button"
                                onClick={() => handleOpen(job.id)}
                                disabled={pending !== null}
                                title="打开文件"
                                aria-label={`打开 ${job.filename || job.title}`}
                              >
                                {pending === `open-${job.id}`
                                  ? <Loader2 className="markdown-export-spin" />
                                  : <ExternalLink />}
                              </button>
                            </span>
                          )}
                        </div>
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  )

  return (
    <Popover
      open={panelOpen}
      onOpenChange={setPanelOpen}
      trigger="click"
      placement="bottomRight"
      arrow={false}
      overlayClassName="markdown-export-popover"
      overlayInnerStyle={{ padding: 0, background: 'transparent', boxShadow: 'none' }}
      content={panel}
    >
      <span className="markdown-export-trigger">
        <Button variant="ghost" size="sm" aria-haspopup="dialog" aria-expanded={panelOpen}>
          {initializing ? <Loader2 className="markdown-export-spin" /> : <Download />}
          导出 Markdown
          {activeCount > 0 && (
            <span className="markdown-export-badge" aria-label={`${activeCount} 个导出进行中`}>
              {activeCount}
            </span>
          )}
        </Button>
      </span>
    </Popover>
  )
}
