import { create } from 'zustand'
import {
  ExportUnavailableError,
  clearFinishedExportJobs,
  createExportJob,
  getExportSettings,
  isActiveExportStatus,
  listExportJobs,
  openExportDirectory,
  openExportJob,
  pickExportDirectory,
  revealExportJob,
  updateExportSettings,
  type ExportJob,
  type ExportSettings,
} from '@/services/markdownExport'

export type ExportAvailability = 'unknown' | 'available' | 'unavailable' | 'error'

interface MarkdownExportState {
  availability: ExportAvailability
  initializing: boolean
  settings: ExportSettings | null
  jobs: ExportJob[]
  error: string | null
  initialize: (force?: boolean) => Promise<ExportAvailability>
  ensureAvailable: () => Promise<ExportAvailability>
  refreshJobs: () => Promise<void>
  setAskBeforeExport: (value: boolean) => Promise<void>
  pickDirectory: () => Promise<void>
  startExport: (title: string, content: string) => Promise<ExportJob>
  clearFinished: () => Promise<void>
  openExport: (jobId: string) => Promise<void>
  revealExport: (jobId: string) => Promise<void>
  openDirectory: () => Promise<void>
}

const unavailableState = {
  availability: 'unavailable' as const,
  settings: null,
  jobs: [],
  error: null,
}

function errorMessage(error: unknown) {
  return error instanceof Error && error.message ? error.message : '导出操作失败，请重试'
}

let initPromise: Promise<ExportAvailability> | null = null

export const useMarkdownExportStore = create<MarkdownExportState>((set, get) => ({
  availability: 'unknown',
  initializing: false,
  settings: null,
  jobs: [],
  error: null,

  initialize: async (force = false) => {
    const current = get()
    if (!force && (current.availability === 'available' || current.availability === 'unavailable')) {
      return current.availability
    }
    if (initPromise) return initPromise

    set({ initializing: true, error: null })
    const initialization = (async (): Promise<ExportAvailability> => {
      try {
        const settings = await getExportSettings()
        const jobs = await listExportJobs()
        set({ availability: 'available', settings, jobs, error: null })
        return 'available'
      } catch (error) {
        if (error instanceof ExportUnavailableError) {
          set(unavailableState)
          return 'unavailable'
        }
        set({ availability: 'error', error: errorMessage(error) })
        return 'error'
      } finally {
        set({ initializing: false })
        initPromise = null
      }
    })()

    initPromise = initialization
    return initialization
  },

  ensureAvailable: async () => {
    const availability = get().availability
    if (availability === 'available' || availability === 'unavailable') return availability
    return get().initialize(true)
  },

  refreshJobs: async () => {
    if (get().availability !== 'available') return
    try {
      const jobs = await listExportJobs()
      set({ jobs, error: null })
    } catch (error) {
      if (error instanceof ExportUnavailableError) {
        set(unavailableState)
      } else {
        set({ availability: 'error', error: errorMessage(error) })
      }
    }
  },

  setAskBeforeExport: async (value) => {
    try {
      const settings = await updateExportSettings(value)
      set({ settings, error: null })
    } catch (error) {
      if (error instanceof ExportUnavailableError) set(unavailableState)
      else set({ error: errorMessage(error) })
      throw error
    }
  },

  pickDirectory: async () => {
    try {
      const settings = await pickExportDirectory()
      set({ settings, error: null })
    } catch (error) {
      if (error instanceof ExportUnavailableError) set(unavailableState)
      else set({ error: errorMessage(error) })
      throw error
    }
  },

  startExport: async (title, content) => {
    const availability = await get().ensureAvailable()
    if (availability === 'unavailable') throw new ExportUnavailableError()
    if (availability !== 'available') {
      throw new Error(get().error || '无法连接导出服务，请稍后重试')
    }

    try {
      const job = await createExportJob(title, content)
      set((state) => ({
        jobs: [job, ...state.jobs.filter((item) => item.id !== job.id)],
        error: null,
      }))
      return job
    } catch (error) {
      if (error instanceof ExportUnavailableError) set(unavailableState)
      else set({ error: errorMessage(error) })
      throw error
    }
  },

  clearFinished: async () => {
    try {
      const removed = await clearFinishedExportJobs()
      if (removed > 0) {
        set((state) => ({
          jobs: state.jobs.filter((job) => isActiveExportStatus(job.status)),
          error: null,
        }))
      }
    } catch (error) {
      if (error instanceof ExportUnavailableError) set(unavailableState)
      else set({ error: errorMessage(error) })
      throw error
    }
  },

  openExport: async (jobId) => {
    try {
      await openExportJob(jobId)
      set({ error: null })
    } catch (error) {
      if (error instanceof ExportUnavailableError) set(unavailableState)
      else set({ error: errorMessage(error) })
      throw error
    }
  },

  revealExport: async (jobId) => {
    try {
      await revealExportJob(jobId)
      set({ error: null })
    } catch (error) {
      if (error instanceof ExportUnavailableError) set(unavailableState)
      else set({ error: errorMessage(error) })
      throw error
    }
  },

  openDirectory: async () => {
    try {
      await openExportDirectory()
      set({ error: null })
    } catch (error) {
      if (error instanceof ExportUnavailableError) set(unavailableState)
      else set({ error: errorMessage(error) })
      throw error
    }
  },
}))
