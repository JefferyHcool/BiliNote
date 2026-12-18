import request from '@/utils/request'

export interface SubtitleSegment {
  start: number
  end: number
  text: string
}

export interface ParsedSubtitle {
  filename: string
  format: string
  language: string
  has_timestamps: boolean
  segment_count: number
  duration: number
  full_text: string
  segments: SubtitleSegment[]
  /** 超过后端段数上限（20000）时为 true，只保留了前面的部分 */
  truncated?: boolean
}

/** 上传本地字幕文件，后端只解析不落盘，返回统一 segments 结构 */
export const parseSubtitleFile = async (file: File): Promise<ParsedSubtitle> => {
  const formData = new FormData()
  formData.append('file', file)
  return request.post('/parse_subtitle', formData, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 60000,
  })
}
