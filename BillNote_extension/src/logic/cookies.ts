import { setDownloaderCookie } from './api'
import { COOKIE_SYNC_STATE_KEY } from './constants'
import type { CookiePlatformSyncStatus, CookieSyncStateMap, Platform } from './types'

export type CookiePlatform = Exclude<Platform, 'local'>

const COOKIE_DOMAINS: Record<CookiePlatform, string> = {
  bilibili: 'bilibili.com',
  youtube: 'youtube.com',
  douyin: 'douyin.com',
  kuaishou: 'kuaishou.com',
}

export const SUPPORTED_COOKIE_PLATFORMS: CookiePlatform[] = [
  'bilibili',
  'youtube',
  'douyin',
  'kuaishou',
]

function fastHash(text: string): string {
  let h = 2166136261
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return (h >>> 0).toString(16)
}

/**
 * 读取浏览器指定平台的最新 Cookie：
 * - YouTube：导出完整标准 7 列 Netscape HTTP Cookie 格式（保留 domain/secure/expirationDate，yt-dlp 兼容性最佳）
 * - B 站 / 抖音 / 快手：导出 name=value; name=value 格式（与后端 BilibiliDownloader 对齐）
 */
export async function readBrowserCookies(
  platform: CookiePlatform,
): Promise<{ cookieStr: string, count: number }> {
  const domain = COOKIE_DOMAINS[platform]
  const list = await browser.cookies.getAll({ domain })
  if (!list || list.length === 0)
    return { cookieStr: '', count: 0 }

  if (platform === 'youtube') {
    const lines = ['# Netscape HTTP Cookie File']
    for (const c of list) {
      const cookieDomain = c.domain || '.youtube.com'
      const includeSubdomains = cookieDomain.startsWith('.') ? 'TRUE' : 'FALSE'
      const path = c.path || '/'
      const secure = c.secure ? 'TRUE' : 'FALSE'
      const expiry = c.expirationDate ? Math.floor(c.expirationDate) : 0
      lines.push(`${cookieDomain}\t${includeSubdomains}\t${path}\t${secure}\t${expiry}\t${c.name}\t${c.value}`)
    }
    return { cookieStr: lines.join('\n'), count: list.length }
  }

  // 去重（同名 cookie 取靠后者）
  const map = new Map<string, string>()
  for (const c of list)
    map.set(c.name, c.value)
  const cookieStr = Array.from(map.entries())
    .map(([k, v]) => `${k}=${v}`)
    .join('; ')
  return { cookieStr, count: map.size }
}

export async function readCookieSyncState(): Promise<CookieSyncStateMap> {
  try {
    const obj = await browser.storage.local.get(COOKIE_SYNC_STATE_KEY)
    const raw = obj[COOKIE_SYNC_STATE_KEY] as string | undefined
    return raw ? (JSON.parse(raw) as CookieSyncStateMap) : {}
  }
  catch {
    return {}
  }
}

async function writeCookieSyncState(state: CookieSyncStateMap): Promise<void> {
  await browser.storage.local.set({ [COOKIE_SYNC_STATE_KEY]: JSON.stringify(state) })
}

/**
 * Service Worker 友好的单平台同步函数（不依赖 Vue 响应式 storage）：
 * - 仅当 Cookie 发生变化或 force=true 时向后端 POST（不传 proxy，绝不覆盖用户的独立代理配置）
 * - 自动记录同步状态到 chrome.storage.local 供设置页展示
 */
export async function syncPlatformCookieDirect(
  platform: CookiePlatform,
  backendUrl: string,
  options: { force?: boolean } = {},
): Promise<CookiePlatformSyncStatus> {
  const state = await readCookieSyncState()
  const prev = state[platform]
  const now = Date.now()

  try {
    const { cookieStr, count } = await readBrowserCookies(platform)
    if (!cookieStr || count === 0) {
      const entry: CookiePlatformSyncStatus = {
        lastSyncAt: now,
        count: 0,
        hash: '',
        status: 'empty',
        error: '浏览器未登录该站点（无 Cookie）',
      }
      state[platform] = entry
      await writeCookieSyncState(state)
      return entry
    }

    const hash = fastHash(cookieStr)
    if (!options.force && prev && prev.hash === hash && prev.status !== 'error') {
      const entry: CookiePlatformSyncStatus = {
        lastSyncAt: now,
        count,
        hash,
        status: 'unchanged',
      }
      state[platform] = entry
      await writeCookieSyncState(state)
      return entry
    }

    const base = backendUrl.replace(/\/$/, '')
    const res = await fetch(`${base}/api/update_downloader_cookie`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ platform, cookie: cookieStr }),
    })
    if (!res.ok)
      throw new Error(`HTTP ${res.status}`)

    const body = await res.json() as { code?: number, msg?: string }
    if (body && typeof body.code === 'number' && body.code !== 0)
      throw new Error(body.msg || '后端返回失败')

    const entry: CookiePlatformSyncStatus = {
      lastSyncAt: now,
      count,
      hash,
      status: 'synced',
    }
    state[platform] = entry
    await writeCookieSyncState(state)
    return entry
  }
  catch (e) {
    const entry: CookiePlatformSyncStatus = {
      lastSyncAt: now,
      count: prev?.count || 0,
      hash: prev?.hash || '',
      status: 'error',
      error: (e as Error).message || '连接后端失败',
    }
    state[platform] = entry
    await writeCookieSyncState(state)
    return entry
  }
}

export async function syncAllCookiesDirect(
  backendUrl: string,
  platforms: CookiePlatform[],
  options: { force?: boolean } = {},
): Promise<CookieSyncStateMap> {
  const results: CookieSyncStateMap = {}
  for (const p of platforms)
    results[p] = await syncPlatformCookieDirect(p, backendUrl, options)
  return results
}

/** 供 Options 页单平台手动点击按钮使用（保持向后兼容） */
export async function syncCookieToBackend(
  platform: CookiePlatform,
): Promise<{ ok: boolean, count: number, error?: string }> {
  try {
    const { cookieStr, count } = await readBrowserCookies(platform)
    if (!cookieStr)
      return { ok: false, count: 0, error: '当前浏览器没有该域名的 cookie，先在浏览器内登录目标站点' }
    await setDownloaderCookie(platform, cookieStr)
    const state = await readCookieSyncState()
    state[platform] = {
      lastSyncAt: Date.now(),
      count,
      hash: fastHash(cookieStr),
      status: 'synced',
    }
    await writeCookieSyncState(state)
    return { ok: true, count }
  }
  catch (e) {
    return { ok: false, count: 0, error: (e as Error).message }
  }
}
