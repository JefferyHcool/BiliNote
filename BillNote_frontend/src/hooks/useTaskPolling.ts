import { useEffect, useRef } from 'react'
import { useTaskStore } from '@/store/taskStore'
import { get_task_status } from '@/services/note.ts'
import toast from 'react-hot-toast'

// 单次网络抖动不该判死任务：后端重启、代理闪断、页面切后台都会让一次请求失败。
// 连续失败到这个次数才认为任务真的没了。
const MAX_POLL_FAILURES = 3

export const useTaskPolling = (interval = 3000) => {
  const tasks = useTaskStore(state => state.tasks)
  const updateTaskContent = useTaskStore(state => state.updateTaskContent)
  const removeTask = useTaskStore(state => state.removeTask)

  const tasksRef = useRef(tasks)
  // 每个任务连续失败次数
  const failuresRef = useRef<Record<string, number>>({})
  // 防止上一轮没跑完又开一轮（任务多 / 后端慢时会堆积）
  const runningRef = useRef(false)

  // 每次 tasks 更新，把最新的 tasks 同步进去
  useEffect(() => {
    tasksRef.current = tasks
  }, [tasks])

  useEffect(() => {
    const timer = setInterval(async () => {
      if (runningRef.current) return
      const pendingTasks = tasksRef.current.filter(
        task =>
          // 进行中的任务
          (task.status != 'SUCCESS' && task.status != 'FAILED' && task.status != 'NOT_FOUND') ||
          // 已成功但正文/转写在持久化时被裁掉了（见 taskStore 的 partialize），
          // 需要从 /task_status 回填一次，否则刷新页面后笔记是空的。
          (task.status === 'SUCCESS' && task.resultMissing === true)
      )
      if (pendingTasks.length === 0) return

      runningRef.current = true
      try {
        // 并发查询：串行时任务一多，最后一个任务的感知延迟会成倍拉长
        await Promise.all(pendingTasks.map(async (task) => {
          // 本地正文/转写被持久化裁掉（见 taskStore 的 partialize），需要从后端拉回。
          // 这个标记决定「失败/不存在」时能不能破坏本地记录 —— 必须先算出来。
          const needsHydration = task.resultMissing === true
          try {
            const res = await get_task_status(task.id)
            failuresRef.current[task.id] = 0

            const status = res?.status
            if (!status) return

            // 后端已没有这个任务的任何记录（被删除 / 结果目录被清），别再轮询死任务
            if (status === 'NOT_FOUND') {
              delete failuresRef.current[task.id]
              // 回填场景（刷新页面后拉历史笔记）绝不能删本地记录：
              // 后端 note_results 可能被 RETENTION 清过、或用户换了后端实例，
              // 那不代表用户想丢历史。只提示，保留本地条目且不再轮询。
              if (needsHydration) {
                updateTaskContent(task.id, { resultMissing: false })
                toast.error('笔记内容已无法从后端取回（可能已被清理），可重新生成')
                return
              }
              removeTask(task.id, { skipBackend: true })
              toast.error('该任务已失效（可能被清理），请重新生成')
              return
            }

            // 回填场景：状态没变但本地缺内容，必须继续往下走，不能被 status 相等短路
            if (status === task.status && !needsHydration) return
            if (status === 'SUCCESS') {
              const result = (res as any)?.result
              if (!result) {
                // 状态说成功但结果文件缺失：明确标失败，别让 UI 卡在「生成中」
                updateTaskContent(task.id, { status: 'FAILED' })
                return
              }
              if (!needsHydration) toast.success('笔记生成成功')
              updateTaskContent(task.id, {
                status,
                markdown: result.markdown,
                transcript: result.transcript,
                audioMeta: result.audio_meta,
                resultMissing: false,
              })
            } else if (status === 'FAILED') {
              updateTaskContent(task.id, { status })
              console.warn(`⚠️ 任务 ${task.id} 失败`)
            } else {
              updateTaskContent(task.id, { status })
            }
          } catch (e) {
            const n = (failuresRef.current[task.id] || 0) + 1
            failuresRef.current[task.id] = n
            console.warn(`任务 ${task.id} 轮询失败 (${n}/${MAX_POLL_FAILURES})`, e)
            if (n >= MAX_POLL_FAILURES) {
              delete failuresRef.current[task.id]
              // 回填场景只清标记、不改状态：后端临时不可用（重启 / 代理闪断）
              // 不该把一条已经成功的历史笔记永久标成 FAILED —— 那是真实的数据损失。
              // 保持 SUCCESS + resultMissing，下一轮（或下次打开页面）继续尝试回填。
              if (needsHydration) {
                console.warn(`任务 ${task.id} 内容回填失败（后端不可用），保留本地记录待下次重试`)
                return
              }
              updateTaskContent(task.id, { status: 'FAILED' })
            }
          }
        }))
      } finally {
        runningRef.current = false
      }
    }, interval)

    return () => clearInterval(timer)
  }, [interval])
}
