import { onMessage } from 'webext-bridge/background'
import type { CookieSyncStateMap, Settings, TaskRecord } from '~/logic/types'
import { DEFAULT_SETTINGS, MAX_TASKS, SETTINGS_KEY, TASKS_KEY } from '~/logic/constants'
import { detectPlatform } from '~/logic/platform'
import { fetchBilibiliSubtitle } from '~/logic/bilibili-subtitle'
import { normalizeVideoTitle } from '~/logic/task-display'
import type { CookiePlatform, ManualSyncTargetRequest } from '~/logic/cookies'
import {
  COOKIE_SYNC_TIMEOUT_MS,
  SUPPORTED_COOKIE_PLATFORMS,
  checkManualSyncTarget,
  detectCookiePlatformByDomain,
  evaluateAutoSyncPermission,
  isCookiePlatform,
  isKeyAuthCookie,
  normalizeBackendUrl,
  resolveAutoSyncPlatforms,
  saveManualCookie,
  shouldClearStaleTrustedOrigin,
  shouldRevokeAutoSyncOnBackendChange,
  syncAllCookiesDirect,
  syncCookieToBackend,
  syncPlatformCookieDirect,
} from '~/logic/cookies'

const ALARM_COOKIE_SYNC = 'bilinote-cookie-auto-sync'
const ALARM_COOKIE_DEBOUNCE_PREFIX = 'bilinote-cookie-debounce-'
// Chrome 打包版 MV3 的 alarm 最短间隔为 30 秒（Chrome 120+ 为 30s，更旧版本会被钳制到 60s），防抖直接按 30 秒设计
const COOKIE_DEBOUNCE_DELAY_MINUTES = 0.5
// 任务前预同步最多等待的时长，超时后直接提交任务（同步继续在后台完成）
const PRESYNC_MAX_WAIT_MS = COOKIE_SYNC_TIMEOUT_MS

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
  return parseSettings(obj[SETTINGS_KEY])
}

function parseSettings(raw: unknown): Settings {
  if (typeof raw !== 'string' || !raw)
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

  const backend = normalizeBackendUrl(settings.backendUrl)

  // 发起任务前顺手同步该平台最新 Cookie（仅在用户主动开启、已授权且勾选该平台时；最多等待 5 秒，失败不影响任务提交）
  if (platform !== 'local')
    await presyncPlatformCookie(platform)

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

onMessage<{ url: string, title?: string }, 'bilinote-start'>('bilinote-start', async ({ data, sender }) => {
  const result = await startTask(data.url, data.title)
  // 成功就把侧边栏拉起来给用户看进度
  if (result.ok)
    await openSidePanelInTab(sender?.tabId)
  return result
})

// ---------- 自动同步 Cookie ----------

function getCookieDebounceAlarmName(platform: CookiePlatform): string {
  return `${ALARM_COOKIE_DEBOUNCE_PREFIX}${platform}`
}

function parseCookieDebounceAlarmPlatform(name: string): CookiePlatform | null {
  if (!name.startsWith(ALARM_COOKIE_DEBOUNCE_PREFIX))
    return null
  const platform = name.slice(ALARM_COOKIE_DEBOUNCE_PREFIX.length)
  return isCookiePlatform(platform) ? platform : null
}

async function clearCookieDebounceAlarms(
  platforms: readonly CookiePlatform[] = SUPPORTED_COOKIE_PLATFORMS,
) {
  await Promise.all(
    platforms.map(p => browser.alarms.clear(getCookieDebounceAlarmName(p))),
  )
}

/** 上传前复核：自动同步仍开启、已授权、平台仍勾选，且后端地址未变 */
function makeAutoSyncGuard(base: string) {
  return async (platform: CookiePlatform): Promise<boolean> => {
    const permission = evaluateAutoSyncPermission(await readSettings(), platform)
    return permission.ok && permission.base === base
  }
}

function autoSyncRelevantFieldsChanged(prev: Settings, next: Settings): boolean {
  if (prev.autoSyncCookies !== next.autoSyncCookies)
    return true
  if (prev.autoSyncConsentVersion !== next.autoSyncConsentVersion)
    return true
  if (prev.cookieSyncIntervalMinutes !== next.cookieSyncIntervalMinutes)
    return true
  if (normalizeBackendUrl(prev.backendUrl) !== normalizeBackendUrl(next.backendUrl))
    return true
  if (prev.trustedBackendOrigin !== next.trustedBackendOrigin)
    return true
  const prevPlatforms = resolveAutoSyncPlatforms(prev.autoSyncPlatforms)
  const nextPlatforms = resolveAutoSyncPlatforms(next.autoSyncPlatforms)
  if (prevPlatforms.length !== nextPlatforms.length)
    return true
  return prevPlatforms.some((p, idx) => p !== nextPlatforms[idx])
}

let settingsSanitizeChain: Promise<void> = Promise.resolve()

/**
 * 兜底安全策略：当后端地址被改为未信任的非本机地址（例如在通用页或外部修改存储）时，
 * 立即重新读取最新设置并撤回 autoSyncCookies 与 trustedBackendOrigin，避免覆盖用户正在输入的新地址。
 */
function enforceBackendTrustOnSettingsChange(): Promise<void> {
  settingsSanitizeChain = settingsSanitizeChain
    .catch(() => {})
    .then(async () => {
      const latest = await readSettings()
      if (shouldRevokeAutoSyncOnBackendChange(latest)) {
        const sanitized: Settings = {
          ...latest,
          autoSyncCookies: false,
          autoSyncConsentVersion: 0,
          trustedBackendOrigin: '',
        }
        await browser.storage.local.set({ [SETTINGS_KEY]: JSON.stringify(sanitized) })
        await configureCookieSyncAlarm()
        return
      }
      if (shouldClearStaleTrustedOrigin(latest)) {
        const sanitized: Settings = {
          ...latest,
          trustedBackendOrigin: '',
        }
        await browser.storage.local.set({ [SETTINGS_KEY]: JSON.stringify(sanitized) })
      }
    })
  return settingsSanitizeChain
}

async function doConfigureCookieSyncAlarm() {
  try {
    const settings = await readSettings()
    await browser.alarms.clear(ALARM_COOKIE_SYNC)
    if (!evaluateAutoSyncPermission(settings).ok) {
      await clearCookieDebounceAlarms()
      return
    }
    const enabled = resolveAutoSyncPlatforms(settings.autoSyncPlatforms)
    const disabled = SUPPORTED_COOKIE_PLATFORMS.filter(p => !enabled.includes(p))
    if (disabled.length > 0)
      await clearCookieDebounceAlarms(disabled)
    if (enabled.length === 0)
      return
    const period = Math.max(5, Number(settings.cookieSyncIntervalMinutes) || 30)
    // 启动 / 开启时已立即同步一次，定时器从一个完整周期后开始，避免启动后 1 分钟再重复同步
    await browser.alarms.create(ALARM_COOKIE_SYNC, {
      delayInMinutes: period,
      periodInMinutes: period,
    })
  }
  catch (e) {
    console.warn('配置 Cookie 自动同步定时器失败：', e)
  }
}

// 串行化定时器配置，避免 onInstalled 与设置写回并发触发时留下过期的 alarm
let configureAlarmChain: Promise<void> = Promise.resolve()
function configureCookieSyncAlarm(): Promise<void> {
  configureAlarmChain = configureAlarmChain.catch(() => {}).then(doConfigureCookieSyncAlarm)
  return configureAlarmChain
}

/** 后台自动同步（启动、定时器、开启时）：只同步已授权且勾选的平台 */
async function runAutoCookieSync(): Promise<CookieSyncStateMap> {
  const settings = await readSettings()
  const permission = evaluateAutoSyncPermission(settings)
  if (!permission.ok)
    return {}
  const platforms = resolveAutoSyncPlatforms(settings.autoSyncPlatforms)
  if (platforms.length === 0)
    return {}
  return syncAllCookiesDirect(permission.base, platforms, {
    source: 'auto',
    guard: makeAutoSyncGuard(permission.base),
  })
}

async function runDebouncedPlatformCookieSync(platform: CookiePlatform) {
  try {
    const permission = evaluateAutoSyncPermission(await readSettings(), platform)
    if (!permission.ok)
      return
    await syncPlatformCookieDirect(platform, permission.base, {
      source: 'auto',
      guard: makeAutoSyncGuard(permission.base),
    })
  }
  catch (e) {
    console.warn(`Cookie 变化防抖同步 ${platform} 失败：`, e)
  }
}

/** 任务前预同步：按自动同步授权判定，最多等待 PRESYNC_MAX_WAIT_MS */
async function presyncPlatformCookie(platform: CookiePlatform): Promise<void> {
  try {
    const permission = evaluateAutoSyncPermission(await readSettings(), platform)
    if (!permission.ok)
      return
    const sync = syncPlatformCookieDirect(platform, permission.base, {
      source: 'auto',
      guard: makeAutoSyncGuard(permission.base),
    }).catch((e) => {
      console.warn(`任务前自动同步 ${platform} Cookie 失败（忽略继续）：`, e)
    })
    let timer: ReturnType<typeof setTimeout> | undefined
    const timeout = new Promise<void>((resolve) => {
      timer = setTimeout(resolve, PRESYNC_MAX_WAIT_MS)
    })
    await Promise.race([sync, timeout])
    clearTimeout(timer)
  }
  catch (e) {
    console.warn(`任务前自动同步 ${platform} Cookie 失败（忽略继续）：`, e)
  }
}

browser.alarms?.onAlarm.addListener(async (alarm) => {
  if (alarm.name === ALARM_COOKIE_SYNC) {
    await runAutoCookieSync()
    return
  }
  const platform = parseCookieDebounceAlarmPlatform(alarm.name)
  if (platform)
    await runDebouncedPlatformCookieSync(platform)
})

browser.storage.onChanged.addListener((changes, areaName) => {
  const change = changes[SETTINGS_KEY]
  if (areaName !== 'local' || !change)
    return
  const prev = parseSettings(change.oldValue)
  const next = parseSettings(change.newValue)
  if (shouldRevokeAutoSyncOnBackendChange(next)) {
    enforceBackendTrustOnSettingsChange()
    return
  }
  if (shouldClearStaleTrustedOrigin(next))
    enforceBackendTrustOnSettingsChange()
  if (!autoSyncRelevantFieldsChanged(prev, next))
    return
  configureCookieSyncAlarm()
  // 刚开启或刚完成授权时立即同步一次，之后交给定时器
  if (!evaluateAutoSyncPermission(prev).ok && evaluateAutoSyncPermission(next).ok)
    runAutoCookieSync()
})

browser.runtime.onStartup?.addListener(() => {
  configureCookieSyncAlarm()
  runAutoCookieSync()
})

// ---------- 设置页 / 弹窗触发的 Cookie 操作（校验消息来源，内容脚本无权调用）----------

/**
 * 手动同步 / 保存消息都携带：
 * - expectedBackendUrl：设置页展示并由用户确认的规范化后端地址，与后台当前地址不一致即拒绝
 * - plaintextConfirmed：非本机明文 HTTP 后端时必须为 true（本次操作已红字二次确认）
 * 重读当前设置做复核，通过后只向复核过的地址上传。
 */
async function verifyManualTarget(data: ManualSyncTargetRequest | undefined) {
  const settings = await readSettings()
  return checkManualSyncTarget(settings.backendUrl, data)
}

// 设置页“立即同步所选平台”：手动操作，必须显式 force === true
onMessage<{ force?: boolean, platforms?: CookiePlatform[], expectedBackendUrl?: string, plaintextConfirmed?: boolean }, 'bilinote-sync-cookies-now'>('bilinote-sync-cookies-now', async ({ data, sender }) => {
  if (sender?.context !== 'options' || data?.force !== true)
    return { ok: false, error: '无效请求' }
  const target = await verifyManualTarget(data)
  if (!target.ok)
    return target
  const platforms = resolveAutoSyncPlatforms(data.platforms ?? [])
  if (platforms.length === 0)
    return { ok: true, results: {} }
  const results = await syncAllCookiesDirect(target.base, platforms, {
    force: true,
    source: 'manual',
  })
  return { ok: true, results }
})

// 设置页单平台“从浏览器同步”：由后台统一串行上传
onMessage<{ platform: CookiePlatform, expectedBackendUrl?: string, plaintextConfirmed?: boolean }, 'bilinote-sync-cookie-manual'>('bilinote-sync-cookie-manual', async ({ data, sender }) => {
  if (sender?.context !== 'options' || !isCookiePlatform(data?.platform))
    return { ok: false, count: 0, error: '无效请求' }
  const target = await verifyManualTarget(data)
  if (!target.ok)
    return { ok: false, count: 0, error: target.error }
  return syncCookieToBackend(data.platform, target.base)
})

// 设置页“手动保存”：上传粘贴的 Cookie 并清除去重哈希
onMessage<{ platform: CookiePlatform, cookie: string, expectedBackendUrl?: string, plaintextConfirmed?: boolean }, 'bilinote-save-cookie-manual'>('bilinote-save-cookie-manual', async ({ data, sender }) => {
  if (sender?.context !== 'options' || !isCookiePlatform(data?.platform) || typeof data.cookie !== 'string')
    return { ok: false, error: '无效请求' }
  const target = await verifyManualTarget(data)
  if (!target.ok)
    return { ok: false, error: target.error }
  return saveManualCookie(data.platform, data.cookie, target.base)
})

// 弹窗提交任务前的预同步：与 startTask 走同一套自动同步授权判定
onMessage<{ platform: CookiePlatform }, 'bilinote-presync-cookie'>('bilinote-presync-cookie', async ({ data, sender }) => {
  if (sender?.context !== 'popup' || !isCookiePlatform(data?.platform))
    return { ok: false }
  await presyncPlatformCookie(data.platform)
  return { ok: true }
})

// 监听关键登录 Cookie 轮换，用 MV3 alarms 做 30 秒尾部防抖（service worker 挂起也不丢失）
browser.cookies?.onChanged.addListener(async (changeInfo) => {
  if (changeInfo.removed)
    return
  const platform = detectCookiePlatformByDomain(changeInfo.cookie.domain || '')
  if (!platform || !isKeyAuthCookie(platform, changeInfo.cookie.name))
    return
  try {
    if (!evaluateAutoSyncPermission(await readSettings(), platform).ok)
      return
    await browser.alarms.create(getCookieDebounceAlarmName(platform), {
      delayInMinutes: COOKIE_DEBOUNCE_DELAY_MINUTES,
    })
  }
  catch (e) {
    console.warn(`调度 Cookie 变化防抖同步 ${platform} 失败：`, e)
  }
})

// ---------- 安装时事件 ----------

browser.runtime.onInstalled.addListener(() => {
  // eslint-disable-next-line no-console
  console.log('BiliNote extension installed')
  configureCookieSyncAlarm()
  runAutoCookieSync()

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
