import request from '@/utils/request' // 你项目里封装好的axios或者fetch

// 上传的是整段视频/音频，本地也要几十秒到几分钟；
// axios 默认 10s 会把正常上传误判成「请求失败」，这里单独放到 30 分钟。
export const UPLOAD_TIMEOUT_MS = 30 * 60 * 1000

export const uploadFile = (formData: FormData, onProgress?: (percent: number) => void) => {
  return request.post('/upload', formData, {
    headers: {
      'Content-Type': 'multipart/form-data',
    },
    timeout: UPLOAD_TIMEOUT_MS,
    onUploadProgress: (event) => {
      if (!onProgress || !event.total) return
      onProgress(Math.min(100, Math.round((event.loaded / event.total) * 100)))
    },
  })
}
