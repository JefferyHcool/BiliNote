import { create } from 'zustand'
import { persist, createJSONStorage } from 'zustand/middleware'
import { delete_task, generateNote } from '@/services/note.ts'
import { v4 as uuidv4 } from 'uuid'
import toast from 'react-hot-toast'
import { get, set, del } from 'idb-keyval'


/**
 * 与 backend/app/enmus/task_status_enums.py 的 TaskStatus 保持一致。
 * 历史实现只有 PENDING/RUNNING/SUCCESS/FAILED/NOT_FOUND，而 RUNNING 后端根本
 * 不会返回，PARSING/DOWNLOADING/TRANSCRIBING/... 这些真实状态反而被漏掉了 ——
 * 结果就是轮询拿到的 status 无法赋给这个类型。
 * NOT_FOUND 是 /task_status 对「任务不存在」的约定返回值，不是后端枚举成员。
 */
export type TaskStatus =
  | 'PENDING'
  | 'PARSING'
  | 'DOWNLOADING'
  | 'TRANSCRIBING'
  | 'SUMMARIZING'
  | 'FORMATTING'
  | 'SAVING'
  | 'SUCCESS'
  | 'FAILED'
  | 'NOT_FOUND'

export interface AudioMeta {
  cover_url: string
  duration: number
  file_path: string
  platform: string
  raw_info: any
  title: string
  video_id: string
}

export interface Segment {
  start: number
  end: number
  text: string
}

export interface Transcript {
  full_text: string
  language: string
  raw: any
  segments: Segment[]
}
export interface Markdown {
  ver_id: string
  content: string
  style: string
  model_name: string
  created_at: string
}

export interface Task {
  id: string
  markdown: string|Markdown [] //为了兼容之前的笔记
  transcript: Transcript
  status: TaskStatus
  audioMeta: AudioMeta
  createdAt: string
  /** addPendingTask 写入的平台标识；removeTask 删除时要用（历史代码读了但接口没声明） */
  platform?: string
  /**
   * 持久化时正文/转写被裁掉了（见 persist 的 partialize），需要重新从后端拉。
   * useTaskPolling 会把这类任务纳入轮询，命中 SUCCESS 后自动回填。
   */
  resultMissing?: boolean
  formData: {
    video_url: string
    link: undefined | boolean
    screenshot: undefined | boolean
    platform: string
    quality: string
    model_name: string
    provider_id: string
    /** 笔记风格，写入 markdown 版本记录时用（历史代码读了但接口没声明） */
    style?: string
    /**
     * 下面几个字段 NoteForm 的 form.reset() 一直在读，但接口历史没声明 ——
     * 结果是「重新生成」时这些字段被静默丢弃成 undefined，TS 也不报错。
     */
    extras?: string
    video_understanding?: boolean
    video_interval?: number
    grid_size?: number[]
    format?: string[]
  }
}

interface TaskStore {
  tasks: Task[]
  currentTaskId: string | null
  addPendingTask: (taskId: string, platform: string) => void
  updateTaskContent: (id: string, data: Partial<Omit<Task, 'id' | 'createdAt'>>) => void
  /**
   * 删除一条任务记录。
   * @param opts.skipBackend 只清本地，不调后端 delete_task（后端已确认无此任务时用）
   */
  removeTask: (id: string, opts?: { skipBackend?: boolean }) => Promise<void>
  clearTasks: () => void
  setCurrentTask: (taskId: string | null) => void
  getCurrentTask: () => Task | null
  retryTask: (id: string) => void
}

const EMPTY_TRANSCRIPT: Transcript = {
  full_text: '',
  language: '',
  raw: null,
  segments: [],
}

/**
 * 持久化裁剪：只保留「恢复列表 + 重试」必需的字段。
 *
 * 历史实现把整个 tasks 原样写进 IndexedDB —— 每个任务的 markdown 全文 +
 * transcript.segments（长视频可达 MB 级）都在里面。而 zustand persist 每次
 * state 变化都会全量 JSON.stringify 再写一次，useTaskPolling 每 3 秒只要有
 * 状态变化就触发 updateTaskContent，于是「每次轮询 = 全量序列化 + 全量写库」，
 * 任务多了之后是首页卡顿的主要来源。
 *
 * 保留：id / status / createdAt / audioMeta / formData（重试要复用）
 * 丢弃：markdown 正文、transcript 全文与 segments —— 标记 resultMissing，
 *      由 useTaskPolling 从 /task_status 回填。
 */
function compactTaskForStorage(task: Task): Task {
  const hasHeavyContent =
    (typeof task.markdown === 'string' && task.markdown.length > 0) ||
    (Array.isArray(task.markdown) && task.markdown.length > 0) ||
    (task.transcript?.segments?.length ?? 0) > 0

  if (!hasHeavyContent) return task

  return {
    ...task,
    markdown: [],
    transcript: { ...EMPTY_TRANSCRIPT },
    resultMissing: true,
  }
}

export const useTaskStore = create<TaskStore>()(
  persist(
    (set, get) => ({
      tasks: [],
      currentTaskId: null,

      addPendingTask: (taskId: string, platform: string, formData: any) =>

        set(state => ({
          tasks: [
            {
              formData: formData,
              id: taskId,
              status: 'PENDING',
              markdown: '',
              platform: platform,
              transcript: {
                full_text: '',
                language: '',
                raw: null,
                segments: [],
              },
              createdAt: new Date().toISOString(),
              audioMeta: {
                cover_url: '',
                duration: 0,
                file_path: '',
                platform: '',
                raw_info: null,
                title: '',
                video_id: '',
              },
            },
            ...state.tasks,
          ],
          currentTaskId: taskId, // 默认设置为当前任务
        })),

      updateTaskContent: (id, data) =>
          set(state => ({
            tasks: state.tasks.map(task => {
              if (task.id !== id) return task

              // 已成功且内容完整 → 幂等跳过，避免每次轮询都重新生成一个 markdown 版本。
              // 但如果内容被持久化裁剪过（resultMissing），必须放行以便回填。
              if (
                task.status === 'SUCCESS' &&
                data.status === 'SUCCESS' &&
                !task.resultMissing
              ) return task

              // 回填了正文/转写 → 清掉「内容待拉取」标记
              const filled = data.markdown !== undefined || data.transcript !== undefined

              // 如果是 markdown 字符串，封装为版本
              if (typeof data.markdown === 'string') {
                const prev = task.markdown
                const newVersion: Markdown = {
                  ver_id: `${task.id}-${uuidv4()}`,
                  content: data.markdown,
                  style: task.formData.style || '',
                  model_name: task.formData.model_name || '',
                  created_at: new Date().toISOString(),
                }

                let updatedMarkdown: Markdown[]
                if (Array.isArray(prev)) {
                  updatedMarkdown = [newVersion, ...prev]
                } else {
                  updatedMarkdown = [
                    newVersion,
                    ...(typeof prev === 'string' && prev
                        ? [{
                          ver_id: `${task.id}-${uuidv4()}`,
                          content: prev,
                          style: task.formData.style || '',
                          model_name: task.formData.model_name || '',
                          created_at: new Date().toISOString(),
                        }]
                        : []),
                  ]
                }

                return {
                  ...task,
                  ...data,
                  markdown: updatedMarkdown,
                  ...(filled ? { resultMissing: false } : {}),
                }
              }

              return { ...task, ...data, ...(filled ? { resultMissing: false } : {}) }
            }),
          })),


      getCurrentTask: () => {
        const currentTaskId = get().currentTaskId
        return get().tasks.find(task => task.id === currentTaskId) || null
      },
      retryTask: async (id: string, payload?: any) => {

        if (!id){
          toast.error('任务不存在')
          return
        }
        const task = get().tasks.find(task => task.id === id)
        console.log('retry',task)
        if (!task) return

        const newFormData = payload || task.formData
        try {
          await generateNote({
            ...newFormData,
            task_id: id,
          })
        } catch (e: any) {
          // 就绪门禁：转写模型未下载好。不要把任务标成 PENDING（会一直转），
          // 给提示让用户先去下载。
          if (e?.data?.reason === 'transcriber_model_not_ready') {
            toast.error(
              e?.data?.downloading
                ? '转写模型正在下载中，请稍候再重试'
                : '转写模型尚未下载，请先去「设置 → 音频转写配置」页下载',
            )
            return
          }
          console.error('重试任务失败：', e)
          return
        }

        set(state => ({
          tasks: state.tasks.map(t =>
              t.id === id
                  ? {
                    ...t,
                    formData: newFormData, // ✅ 显式更新 formData
                    status: 'PENDING',
                  }
                  : t
          ),
        }))
      },


      removeTask: async (id, opts) => {
        const task = get().tasks.find(t => t.id === id)

        // 更新 Zustand 状态
        set(state => ({
          tasks: state.tasks.filter(task => task.id !== id),
          currentTaskId: state.currentTaskId === id ? null : state.currentTaskId,
        }))

        // skipBackend：仅清本地记录，不动后端文件。
        // 用于「后端已确认没有这个任务」的自动清理路径（useTaskPolling 收到 NOT_FOUND），
        // 那时后端本来就没有产物可删，再调 delete_task 只会拿空 video_id 去请求。
        if (task && !opts?.skipBackend) {
          await delete_task({
            video_id: task.audioMeta.video_id,
            // platform 可能在旧数据里缺失，退回 formData 里的值
            platform: task.platform || task.formData.platform,
            // 传 task_id 让后端精确删除；audioMeta.video_id 为空（旧数据 / 未完成的任务）
            // 时只靠 video_id 会查不到记录，导致文件与向量索引残留。
            task_id: task.id,
          })
        }
      },

      clearTasks: () => set({ tasks: [], currentTaskId: null }),

      setCurrentTask: taskId => set({ currentTaskId: taskId }),
    }),
    {
      name: 'task-storage',
      storage: createJSONStorage(() => ({
        getItem: async (name: string): Promise<string | null> => {
          const value = await get(name)
          return value ?? null
        },
        setItem: async (name: string, value: string): Promise<void> => {
          await set(name, value)
        },
        removeItem: async (name: string): Promise<void> => {
          await del(name)
        },
      })),
      // 只落盘摘要，正文/转写按需回填（见 compactTaskForStorage 注释）
      partialize: state => ({
        ...state,
        tasks: state.tasks.map(compactTaskForStorage),
      }),
    }
  )
)
