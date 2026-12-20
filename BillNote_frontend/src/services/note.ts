import request from '@/utils/request'
import toast from 'react-hot-toast'
import type { TaskStatus } from '@/store/taskStore'

export interface GenerateNoteResponse {
  task_id: string
}

/** /task_status 的业务载荷（后端 ResponseWrapper 里的 data） */
export interface TaskStatusResponse {
  status: TaskStatus
  message?: string
  task_id?: string
  result?: {
    markdown: string
    transcript: {
      full_text: string
      language: string
      segments: Array<{ start: number; end: number; text: string }>
    }
    audio_meta: Record<string, any>
  }
}

/**
 * POST /generate_note 的请求体。
 *
 * 字段名必须与 backend/app/routers/note.py 的 VideoRequest 严格一致。
 * 历史实现里 `video_understanding` 被写成了 `video_understand` —— 因为 pydantic
 * 默认忽略多余字段，运行时不会报错，但后端永远收不到这个开关，「视频理解」
 * 勾选后实际不生效。类型检查能拦住这类静默失效，所以这里逐字段对齐。
 */
export interface GenerateNotePayload {
  video_url: string
  platform: string
  quality: string
  model_name: string
  provider_id: string
  task_id?: string
  screenshot?: boolean
  link?: boolean
  format: string[]
  style: string
  extras?: string
  /** 后端字段名是 video_understanding（不是 video_understand） */
  video_understanding?: boolean
  video_interval?: number
  grid_size: number[]
}

export const generateNote = async (
  data: GenerateNotePayload,
): Promise<GenerateNoteResponse | null> => {
  try {
    // 后端要先做 b23.tv 短链解析、转写模型就绪检查，冷启动时 10s 会踩线
    const response = await request.post<GenerateNoteResponse>('/generate_note', data, { timeout: 30_000 })

    if (!response || !response.task_id) {
      // 以前这里写的是 response.data.msg —— response 为 null 时直接 TypeError
      toast.error('任务提交失败：后端未返回任务号')
      return null
    }
    toast.success('笔记生成任务已提交！')
    return response
  } catch (e: any) {
    console.error('❌ 请求出错', e)

    // 错误提示
    // toast.error('笔记生成失败，请稍后重试')

    throw e // 抛出错误以便调用方处理
  }
}

export const delete_task = async ({
  video_id,
  platform,
  task_id,
}: {
  video_id: string
  platform: string
  /** 前端已知 task_id 时务必传：后端优先按它精确删除，
   *  否则退回 video_id+platform 查 DB，查不到就什么都删不掉却仍返回成功。 */
  task_id?: string
}) => {
  try {
    const res = await request.post<{ deleted_tasks?: number }>('/delete_task', {
      video_id,
      platform,
      task_id,
    })

    // 后端在 task_ids 为空时返回 code=0 + 「没有需要删除的任务记录」，
    // 历史实现无条件弹「删除成功」，会让用户以为删掉了、刷新后数据又回来。
    if (!res || !res.deleted_tasks) {
      toast.error('后端没有找到该任务的记录，本地记录已移除')
      return res
    }
    toast.success('任务已成功删除')
    return res
  } catch (e) {
    toast.error('请求异常，删除任务失败')
    console.error('❌ 删除任务失败:', e)
    throw e
  }
}

export const get_task_status = async (task_id: string): Promise<TaskStatusResponse> => {
  // 轮询专用：失败退避与「连续失败才算失败」的策略在 useTaskPolling 里，
  // 这里再弹一次 toast 会让一次网络抖动就冒出「笔记生成失败」的假警报。
  //
  // 显式标返回类型：拦截器已解包，这里拿到的是业务载荷而非 AxiosResponse，
  // 不标的话 res.status 会被推断成 HTTP 状态码 number，与 'SUCCESS' 比较失去类型保护。
  return await request.get<TaskStatusResponse>('/task_status/' + task_id)
}
