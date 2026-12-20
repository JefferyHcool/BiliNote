import request from '@/utils/request.ts'

export const getDownloaderCookie = async (id: string) => {
  // GET 永远只返回掩码值（后端已移除 ?reveal=1，避免 SESSDATA 落进 access log）
  return await request.get('/get_downloader_cookie/' + id)
}

export const revealDownloaderCookie = async (id: string) => {
  // 编辑表单需要原文：走 POST + body，响应带 no-store
  return await request.post('/reveal_downloader_cookie', { platform: id })
}

export const updateDownloaderCookie = async (data: { cookie: string; platform: any }) => {
  return await request.post('/update_downloader_cookie', data)
}
