import { onMessage } from 'webext-bridge/background'
import type { CookieSyncStateMap, Settings, TaskRecord } from '~/logic/types'
import { DEFAULT_SETTINGS, MAX_TASKS, SETTINGS_KEY, TASKS_KEY } from '~/logic/constants'
import { detectPlatform } from '~/logic/platform'
import { fetchBilibiliSubtitle } from '~/logic/bilibili-subtitle'
import { normalizeVideoTitle } from '~/logic/task-display'
import {
  syncAllCookiesDirect,
  syncPlatformCookieDirect,
  type CookiePlatform,
} from '~/logic/cookies'

const ALARM_COOKIE_SYNC = 'bilinote-cookie-auto-sync'

// only on dev mode
if (import.meta.hot) {
  // @ts-expect-error for background HMR
  import('/@vite/client')
  // load latest content script
  import('./contentScriptHMR')
}

// ---------- 直接操作 chrome.storage（service worker 里别用 Vue 反应式）----------

async function readSettings(): Promise<Settings> {
  const obj = await browser.storage.local.get(SETTINGS_KEY)
  const raw = obj[SETTINGS_KEY] as string | undefined
  if (!raw)
    return { ...DEFAULT_SETTINGS }
  try {
    return { ...DEFAULT_SETTINGS, ...(JSON.parse(raw) as Partial<Settings>) }
  }
  catch {
    return { ...DEFAULT_SETTINGS }
  }
}

async function readTasks(): Promise<TaskRecord[]> {
  const obj = await browser.storage.local.get(TASKS_KEY)
  const raw = obj[TASKS_KEY] as string | undefined
  if (!raw)
    return []
  try {
    return JSON.parse(raw) as TaskRecord[]
  }
  catch {
    return []
  }
}

async function writeTasks(tasks: TaskRecord[]) {
  await browser.storage.local.set({ [TASKS_KEY]: JSON.stringify(tasks.slice(0, MAX_TASKS)) })
}

async function upsertTask(record: TaskRecord) {
  const tasks = await readTasks()
  const idx = tasks.findIndex(t => t.taskId === record.taskId)
  if (idx >= 0)
    tasks.splice(idx, 1, { ...tasks[idx], ...record })
  else
    tasks.unshift(record)
  await writeTasks(tasks)
}

// ---------- 启动任务 ----------

async function startTask(url: string, title?: string): Promise<{ ok: boolean, taskId?: string, error?: string }> {
  const platform = detectPlatform(url)
  const displayTitle = normalizeVideoTitle(title)
  if (!platform)
    return { ok: false, error: '当前链接不是支持的视频平台' }

  const settings = await readSettings()
  if (!settings.providerId || !settings.modelName)
    return { ok: false, error: '请先在设置页选择供应商与模型' }

  const backend = settings.backendUrl.replace(/\/$/, '')

  // 发起任务前顺手同步该平台最新 Cookie（有变化才推送，失败不阻塞任务提交）
  if (settings.autoSyncCookies !== false && platform !== 'local') {
    try {
      await syncPlatformCookieDirect(platform as CookiePlatform, backend)
    }
    catch (e) {
      console.warn(`任务前自动同步 ${platform} Cookie 失败（忽略继续）：`, e)
    }
  }

  // B 站：先在浏览器里抓字幕（带本地登录态 cookie），随提交带过去
  const prefetched = platform === 'bilibili' ? await fetchBilibiliSubtitle(url) : null

  const formats = settings.formats || []
  try {
    const res = await fetch(`${backend}/api/generate_note`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        video_url: url,
        platform,
        quality: settings.quality,
        provider_id: settings.providerId,
        model_name: settings.modelName,
        // backend 同时接受 format 数组与 screenshot/link 单独布尔；从 formats 派生保持单一真相源
        format: [...formats],
        screenshot: formats.includes('screenshot'),
        link: formats.includes('link'),
        style: settings.style || undefined,
        extras: settings.extras || undefined,
        video_understanding: settings.video_understanding || undefined,
        video_interval: settings.video_understanding ? settings.video_interval : undefined,
        grid_size: settings.video_understanding ? settings.grid_size : undefined,
        prefetched_transcript: prefetched ?? undefined,
      }),
    })
    if (!res.ok)
      return { ok: false, error: `HTTP ${res.status}` }
    const body = await res.json() as { code: number, msg: string, data: { task_id: string } }
    if (body.code !== 0)
      return { ok: false, error: body.msg }

    await upsertTask({
      taskId: body.data.task_id,
      videoUrl: url,
      platform,
      status: 'PENDING',
      message: '已提交',
      createdAt: Date.now(),
      updatedAt: Date.now(),
      title: displayTitle,
    })
    return { ok: true, taskId: body.data.task_id }
  }
  catch (e) {
    return { ok: false, error: (e as Error).message }
  }
}

async function openSidePanelInTab(tabId?: number) {
  try {
    // @ts-expect-error chrome.sidePanel 类型在 webextension-polyfill 中尚未补全
    if (typeof chrome !== 'undefined' && chrome.sidePanel?.open && tabId !== undefined)
      // @ts-expect-error see above
      await chrome.sidePanel.open({ tabId })
  }
  catch (err) {
    console.warn('打开侧边栏失败：', err)
  }
}

// ---------- 消息桥 ----------

onMessage<{ url: string; title?: string }, 'bilinote-start'>('bilinote-start', async ({ data, sender }) => {
  const result = await startTask(data.url, data.title)
  // 成功就把侧边栏拉起来给用户看进度
  if (result.ok)
    await openSidePanelInTab(sender?.tabId)
  return result
})

// ---------- 自动定时同步 Cookie ----------

async function configureCookieSyncAlarm() {
  try {
    const settings = await readSettings()
    await browser.alarms.clear(ALARM_COOKIE_SYNC)
    if (settings.autoSyncCookies === false)
      return
    const period = Math.max(5, Number(settings.cookieSyncIntervalMinutes) || 30)
    await browser.alarms.create(ALARM_COOKIE_SYNC, {
      delayInMinutes: 1,
      periodInMinutes: period,
    })
  }
  catch (e) {
    console.warn('配置 Cookie 自动同步定时器失败：', e)
  }
}

async function runAutoCookieSync(force = false): Promise<CookieSyncStateMap> {
  const settings = await readSettings()
  if (!force && settings.autoSyncCookies === false)
    return {}
  const platforms = (settings.autoSyncPlatforms && settings.autoSyncPlatforms.length > 0
    ? settings.autoSyncPlatforms
    : ['bilibili', 'youtube']) as CookiePlatform[]
  const backend = settings.backendUrl.replace(/\/$/, '')
  return syncAllCookiesDirect(backend, platforms, { force })
}

browser.alarms?.onAlarm.addListener(async (alarm) => {
  if (alarm.name === ALARM_COOKIE_SYNC)
    await runAutoCookieSync(false)
})

browser.storage.onChanged.addListener((changes, areaName) => {
  if (areaName === 'local' && changes[SETTINGS_KEY])
    configureCookieSyncAlarm()
})

browser.runtime.onStartup?.addListener(() => {
  configureCookieSyncAlarm()
  runAutoCookieSync(false)
})

onMessage<{ force?: boolean }, 'bilinote-sync-cookies-now'>('bilinote-sync-cookies-now', async ({ data }) => {
  return runAutoCookieSync(data?.force ?? true)
})

// 监听浏览器关键登录 Cookie 轮换变化（15 秒防抖），令牌刚刷新就静默同步给本地后端
const KEY_COOKIE_NAMES = new Set([
  'SID', 'HSID', 'SSID', 'APISID', 'SAPISID', 'LOGIN_INFO', 'SIDCC',
  '__Secure-1PSID', '__Secure-3PSID', '__Secure-1PSIDTS', '__Secure-3PSIDTS',
  '__Secure-1PSIDCC', '__Secure-3PSIDCC', 'SESSDATA', 'bili_jct', 'DedeUserID',
])
const cookieDebounceTimers = new Map<CookiePlatform, ReturnType<typeof setTimeout>>()

function detectCookiePlatformByDomain(domain: string): CookiePlatform | null {
  const d = domain.toLowerCase()
  if (d.endsWith('youtube.com'))
    return 'youtube'
  if (d.endsWith('bilibili.com'))
    return 'bilibili'
  if (d.endsWith('douyin.com'))
    return 'douyin'
  if (d.endsWith('kuaishou.com'))
    return 'kuaishou'
  return null
}

browser.cookies?.onChanged.addListener((changeInfo) => {
  if (changeInfo.removed)
    return
  const platform = detectCookiePlatformByDomain(changeInfo.cookie.domain || '')
  if (!platform || !KEY_COOKIE_NAMES.has(changeInfo.cookie.name))
    return
  const prevTimer = cookieDebounceTimers.get(platform)
  if (prevTimer)
    clearTimeout(prevTimer)
  cookieDebounceTimers.set(platform, setTimeout(async () => {
    cookieDebounceTimers.delete(platform)
    try {
      const settings = await readSettings()
      if (settings.autoSyncCookies === false)
        return
      const enabled = (settings.autoSyncPlatforms && settings.autoSyncPlatforms.length > 0
        ? settings.autoSyncPlatforms
        : ['bilibili', 'youtube']) as CookiePlatform[]
      if (!enabled.includes(platform))
        return
      const backend = settings.backendUrl.replace(/\/$/, '')
      await syncPlatformCookieDirect(platform, backend, { force: false })
    }
    catch (e) {
      console.warn(`Cookie 变化防抖同步 ${platform} 失败：`, e)
    }
  }, 15_000))
})

// ---------- 安装时事件 ----------

browser.runtime.onInstalled.addListener(() => {
  console.log('BiliNote extension installed')
  configureCookieSyncAlarm()
  runAutoCookieSync(false)

  // 右键菜单：在视频页或视频链接上"用 BiliNote 总结"
  try {
    browser.contextMenus.create({
      id: 'bilinote-summarize-page',
      title: '用 BiliNote 总结此视频',
      contexts: ['page', 'link', 'video'],
      documentUrlPatterns: [
        '*://*.bilibili.com/*',
        '*://*.youtube.com/*',
        '*://youtu.be/*',
        '*://*.douyin.com/*',
        '*://*.kuaishou.com/*',
      ],
    })
  }
  catch (e) {
    console.warn('注册右键菜单失败：', e)
  }
})

browser.contextMenus?.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== 'bilinote-summarize-page')
    return
  const url = info.linkUrl || tab?.url
  if (!url)
    return
  const result = await startTask(url, tab?.title)
  if (result.ok)
    await openSidePanelInTab(tab?.id)
  else
    console.warn('右键启动失败：', result.error)
})

// content script 占位握手 —— 未来可扩展为查询当前任务等
onMessage('get-current-tab', async () => {
  try {
    const [tab] = await browser.tabs.query({ active: true, currentWindow: true })
    return { title: tab?.title, url: tab?.url }
  }
  catch {
    return { title: undefined, url: undefined }
  }
})
