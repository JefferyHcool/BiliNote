const apiBase = (import.meta.env.VITE_API_BASE_URL || '/api').replace(/\/$/, '')

export type ExportJobStatus =
  | 'queued'
  | 'choosing_path'
  | 'running'
  | 'completed'
  | 'failed'
  | 'cancelled'

export interface ExportSettings {
  directory: string
  ask_before_export: boolean
}

export interface ExportJob {
  id: string
  title: string
  status: ExportJobStatus
  filename: string | null
  path: string | null
  bytes_written: number
  bytes_total: number
  error: string | null
  created_at: string
  updated_at: string
  finished_at: string | null
}

export class ExportUnavailableError extends Error {
  constructor(message = '当前后端不支持自定义保存位置') {
    super(message)
    this.name = 'ExportUnavailableError'
  }
}

export function isActiveExportStatus(status: ExportJobStatus) {
  return status === 'queued' || status === 'choosing_path' || status === 'running'
}

async function readErrorMessage(response: Response) {
  try {
    const text = await response.text()
    if (!text) return ''
    try {
      const parsed = JSON.parse(text) as { detail?: unknown; message?: unknown }
      if (typeof parsed.detail === 'string') return parsed.detail
      if (typeof parsed.message === 'string') return parsed.message
    } catch {
      // Fall back to the raw response text below.
    }
    return text.length > 300 ? text.slice(0, 300) : text
  } catch {
    return ''
  }
}

async function exportRequest<T>(
  path: string,
  options: { method?: string; body?: string; notFoundIsUnavailable?: boolean } = {},
): Promise<T> {
  let response: Response
  try {
    const headers: Record<string, string> = { 'X-BiliNote-Export': '1' }
    if (options.body !== undefined) headers['Content-Type'] = 'application/json'
    response = await fetch(apiBase + path, {
      method: options.method ?? 'GET',
      headers,
      body: options.body,
      cache: 'no-store',
    })
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error)
    throw new Error(`无法连接导出服务：${detail}`)
  }

  if (!response.ok) {
    const message = await readErrorMessage(response)
    const unavailable = response.status === 403
      || (response.status === 404 && options.notFoundIsUnavailable !== false)
    if (unavailable) {
      throw new ExportUnavailableError(message || '当前后端不支持自定义保存位置')
    }
    throw new Error(message || `导出服务请求失败（HTTP ${response.status}）`)
  }

  try {
    return await response.json() as T
  } catch {
    throw new Error('导出服务返回了无法解析的响应')
  }
}

export async function getExportSettings() {
  return exportRequest<ExportSettings>('/export/settings')
}

export async function updateExportSettings(ask_before_export: boolean) {
  return exportRequest<ExportSettings>('/export/settings', {
    method: 'PATCH',
    body: JSON.stringify({ ask_before_export }),
  })
}

export async function pickExportDirectory() {
  return exportRequest<ExportSettings>('/export/settings/pick-directory', { method: 'POST' })
}

export async function listExportJobs() {
  const data = await exportRequest<{ jobs: ExportJob[] }>('/export/jobs')
  return data.jobs
}

export async function createExportJob(title: string, content: string) {
  return exportRequest<ExportJob>('/export/jobs', {
    method: 'POST',
    body: JSON.stringify({ title, content }),
  })
}

export async function clearFinishedExportJobs() {
  const data = await exportRequest<{ removed: number }>('/export/jobs', { method: 'DELETE' })
  return data.removed
}

export async function openExportJob(jobId: string) {
  await exportRequest<{ ok: boolean }>(`/export/jobs/${encodeURIComponent(jobId)}/open`, {
    method: 'POST',
    notFoundIsUnavailable: false,
  })
}

export async function revealExportJob(jobId: string) {
  await exportRequest<{ ok: boolean }>(`/export/jobs/${encodeURIComponent(jobId)}/reveal`, {
    method: 'POST',
    notFoundIsUnavailable: false,
  })
}

export async function openExportDirectory() {
  await exportRequest<{ ok: boolean }>('/export/open-directory', { method: 'POST' })
}
