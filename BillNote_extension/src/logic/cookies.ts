import {
  AUTO_SYNC_CONSENT_VERSION,
  COOKIE_SYNC_STATE_KEY,
  DEFAULT_AUTO_SYNC_PLATFORMS,
  DEFAULT_BACKEND_URL,
} from './constants'
import type { CookiePlatformSyncStatus, CookieSyncSource, CookieSyncStateMap, Platform } from './types'

export type CookiePlatform = Exclude<Platform, 'local'>

const COOKIE_DOMAINS: Record<CookiePlatform, string> = {
  bilibili: 'bilibili.com',
  youtube: 'youtube.com',
  douyin: 'douyin.com',
  kuaishou: 'kuaishou.com',
}

/**
 * 各平台关键登录态 Cookie：仅这些 Cookie 变化时才触发防抖同步。
 * YouTube 刻意排除 SIDCC / __Secure-*PSIDCC：浏览时持续轮换，会让防抖一直被推迟且每次哈希都不同。
 */
const KEY_AUTH_COOKIE_NAMES: Record<CookiePlatform, ReadonlySet<string>> = {
  youtube: new Set([
    'SID',
    'HSID',
    'SSID',
    'APISID',
    'SAPISID',
    'LOGIN_INFO',
    '__Secure-1PSID',
    '__Secure-3PSID',
    '__Secure-1PSIDTS',
    '__Secure-3PSIDTS',
  ]),
  bilibili: new Set(['SESSDATA', 'bili_jct', 'DedeUserID']),
  douyin: new Set(['sessionid', 'sessionid_ss', 'sid_tt', 'ttwid']),
  kuaishou: new Set(['kuaishou.server.web_st', 'passToken', 'userId']),
}

const LOCAL_BACKEND_HOSTS = new Set(['localhost', '127.0.0.1', '::1', '[::1]'])
const CONTROL_CHAR_RE = /[\r\n\t]/

/** 自动同步单次上传超时（覆盖请求与响应体读取） */
export const COOKIE_SYNC_TIMEOUT_MS = 4_000
/** 手动同步 / 手动保存的上传超时 */
export const MANUAL_COOKIE_SYNC_TIMEOUT_MS = 15_000
/** 哈希未变化时，超过 24 小时仍强制重新上传一次，防止后端数据丢失后长期显示“已是最新” */
export const COOKIE_REVALIDATE_MS = 24 * 60 * 60 * 1000

export const SUPPORTED_COOKIE_PLATFORMS: CookiePlatform[] = [
  'bilibili',
  'youtube',
  'douyin',
  'kuaishou',
]

interface InFlightTargetState {
  dirty: boolean
  pendingOptions?: CookieSyncOptions
  pendingPromise?: Promise<CookiePlatformSyncStatus>
  resolvePending?: (status: CookiePlatformSyncStatus) => void
  rejectPending?: (err: unknown) => void
}

const inFlightByTarget = new Map<string, InFlightTargetState>()
let storageWriteQueue: Promise<void> = Promise.resolve()
let uploadQueue: Promise<unknown> = Promise.resolve()

// ---------- 纯函数：域名、平台、后端地址与授权策略 ----------

export function isCookiePlatform(value: unknown): value is CookiePlatform {
  return typeof value === 'string' && (SUPPORTED_COOKIE_PLATFORMS as string[]).includes(value)
}

export function matchesCookieDomain(domain: string, rootDomain: string): boolean {
  const cleanDomain = domain.trim().toLowerCase().replace(/^\.+/, '')
  const cleanRoot = rootDomain.trim().toLowerCase().replace(/^\.+/, '')
  if (!cleanDomain || !cleanRoot)
    return false
  return cleanDomain === cleanRoot || cleanDomain.endsWith(`.${cleanRoot}`)
}

export function detectCookiePlatformByDomain(domain: string): CookiePlatform | null {
  for (const platform of SUPPORTED_COOKIE_PLATFORMS) {
    if (matchesCookieDomain(domain, COOKIE_DOMAINS[platform]))
      return platform
  }
  return null
}

export function isKeyAuthCookie(platform: CookiePlatform, name: string): boolean {
  return KEY_AUTH_COOKIE_NAMES[platform].has(name)
}

/**
 * 解析参与自动同步的平台列表：
 * - `undefined` / `null`（老版本升级未写入该字段）→ 回退默认平台（仅 B 站）
 * - `[]`（用户主动全部取消勾选）→ 严格保持为空，不回退默认平台
 * - 非数组的损坏数据 → 视为空，绝不抛错
 */
export function resolveAutoSyncPlatforms(platforms?: unknown): CookiePlatform[] {
  if (platforms === undefined || platforms === null)
    return [...DEFAULT_AUTO_SYNC_PLATFORMS]
  if (!Array.isArray(platforms))
    return []
  return Array.from(new Set(platforms.filter(isCookiePlatform)))
}

/** 与 api.ts 保持一致：空地址回退到默认本机后端，并去掉末尾斜杠 */
export function normalizeBackendUrl(url?: string | null): string {
  const raw = (url || '').trim()
  return (raw || DEFAULT_BACKEND_URL).replace(/\/+$/, '')
}

function parseHttpUrl(url: string): URL | null {
  try {
    const parsed = new URL(url)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed : null
  }
  catch {
    return null
  }
}

/** 规范化后的后端 origin（协议 + 主机 + 端口），无法解析时返回空串 */
export function getBackendOrigin(url?: string | null): string {
  return parseHttpUrl(normalizeBackendUrl(url))?.origin ?? ''
}

export function isLocalBackendUrl(url?: string | null): boolean {
  const raw = (url || '').trim()
  if (!raw)
    return false
  const parsed = parseHttpUrl(raw)
  return !!parsed && LOCAL_BACKEND_HOSTS.has(parsed.hostname.toLowerCase())
}

export function isHttpsBackendUrl(url?: string | null): boolean {
  const raw = (url || '').trim()
  return !!raw && parseHttpUrl(raw)?.protocol === 'https:'
}

/** 非本机且非 HTTPS（含无法解析）的后端地址 */
export function isRemoteInsecureBackendUrl(url?: string | null): boolean {
  const base = normalizeBackendUrl(url)
  return !isLocalBackendUrl(base) && !isHttpsBackendUrl(base)
}

export interface CookieSyncSettingsLike {
  autoSyncCookies?: unknown
  autoSyncConsentVersion?: unknown
  backendUrl?: string
  trustedBackendOrigin?: unknown
  autoSyncPlatforms?: unknown
}

export type AutoSyncBlockReason =
  | 'disabled'
  | 'invalid-url'
  | 'insecure-remote'
  | 'consent-required'
  | 'platform-disabled'

export type AutoSyncPermission =
  | { ok: true, base: string, origin: string }
  | { ok: false, reason: AutoSyncBlockReason, base: string, origin: string }

/**
 * 自动同步授权判定（后台所有自动路径的唯一入口）：
 * - 必须 autoSyncCookies === true 且 autoSyncConsentVersion === AUTO_SYNC_CONSENT_VERSION
 *   （老版本未写入授权版本的配置一律视为未授权关闭）
 * - 非本机明文 HTTP 一律拦截
 * - 任何后端（含本机）都必须与用户开启时确认的 trustedBackendOrigin 完全一致，
 *   地址变更（包括本机换端口）后需重新确认
 * - 传入 platform 时还要求该平台在勾选列表内
 */
export function evaluateAutoSyncPermission(
  settings: CookieSyncSettingsLike,
  platform?: CookiePlatform,
): AutoSyncPermission {
  const base = normalizeBackendUrl(settings.backendUrl)
  const parsed = parseHttpUrl(base)
  const origin = parsed?.origin ?? ''
  if (settings.autoSyncCookies !== true || settings.autoSyncConsentVersion !== AUTO_SYNC_CONSENT_VERSION)
    return { ok: false, reason: 'disabled', base, origin }
  if (!parsed)
    return { ok: false, reason: 'invalid-url', base, origin }
  if (!LOCAL_BACKEND_HOSTS.has(parsed.hostname.toLowerCase()) && parsed.protocol !== 'https:')
    return { ok: false, reason: 'insecure-remote', base, origin }
  if (settings.trustedBackendOrigin !== origin)
    return { ok: false, reason: 'consent-required', base, origin }
  if (platform && !resolveAutoSyncPlatforms(settings.autoSyncPlatforms).includes(platform))
    return { ok: false, reason: 'platform-disabled', base, origin }
  return { ok: true, base, origin }
}

/**
 * 判断当前设置是否应因后端地址变更而立刻撤回自动同步开关：
 * 只要自动同步处于开启态，且后端地址无效、为非本机明文 HTTP，或 origin 与开启时确认的
 * trustedBackendOrigin 不一致（包括本机换端口，如 localhost:8483 → localhost:9000），就立即关闭并清空信任来源。
 */
export function shouldRevokeAutoSyncOnBackendChange(settings: CookieSyncSettingsLike): boolean {
  if (settings.autoSyncCookies !== true)
    return false
  const base = normalizeBackendUrl(settings.backendUrl)
  const parsed = parseHttpUrl(base)
  if (!parsed)
    return true
  if (!LOCAL_BACKEND_HOSTS.has(parsed.hostname.toLowerCase()) && parsed.protocol !== 'https:')
    return true
  return settings.trustedBackendOrigin !== parsed.origin
}

/**
 * 设置里残留与当前后端不一致的 trustedBackendOrigin 时（例如自动同步关闭后又改了地址），应清除残留，
 * 避免日后再次切到该地址时跳过二次确认。
 */
export function shouldClearStaleTrustedOrigin(settings: CookieSyncSettingsLike): boolean {
  if (typeof settings.trustedBackendOrigin !== 'string' || !settings.trustedBackendOrigin)
    return false
  const base = normalizeBackendUrl(settings.backendUrl)
  const parsed = parseHttpUrl(base)
  if (!parsed)
    return true
  return settings.trustedBackendOrigin !== parsed.origin
}

export const MANUAL_TARGET_CHANGED_ERROR = '后端地址已变更，请刷新页面后重新确认'
export const MANUAL_PLAINTEXT_UNCONFIRMED_ERROR = '向非本机明文 HTTP 后端发送 Cookie 前需在设置页显式确认'

export interface ManualSyncTargetRequest {
  /** 设置页展示并由用户确认的规范化后端地址 */
  expectedBackendUrl?: unknown
  /** 非本机明文 HTTP 后端时，用户是否已对本次操作做红字二次确认 */
  plaintextConfirmed?: unknown
}

export type ManualSyncTargetCheck =
  | { ok: true, base: string }
  | { ok: false, error: string }

/**
 * 手动同步 / 保存的目标复核（后台收到消息时调用）：
 * - 必须携带 expectedBackendUrl，且与后台此刻重读的规范化 backendUrl 完全一致，
 *   防止另一窗口改了地址后，把用户针对旧地址的确认用到新地址上
 * - 目标为非本机明文 HTTP 时，必须 plaintextConfirmed === true
 */
export function checkManualSyncTarget(
  currentBackendUrl: string | null | undefined,
  request: ManualSyncTargetRequest | null | undefined,
): ManualSyncTargetCheck {
  const currentBase = normalizeBackendUrl(currentBackendUrl)
  const expected = request?.expectedBackendUrl
  if (typeof expected !== 'string' || expected !== currentBase)
    return { ok: false, error: MANUAL_TARGET_CHANGED_ERROR }
  if (!parseHttpUrl(currentBase))
    return { ok: false, error: '后端地址无效，请检查设置' }
  if (isRemoteInsecureBackendUrl(currentBase) && request?.plaintextConfirmed !== true)
    return { ok: false, error: MANUAL_PLAINTEXT_UNCONFIRMED_ERROR }
  return { ok: true, base: currentBase }
}

// ---------- 读取浏览器 Cookie ----------

function fastHash(text: string): string {
  let h = 2166136261
  for (let i = 0; i < text.length; i++) {
    h ^= text.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return (h >>> 0).toString(16)
}

function computeCookieHash(backendBase: string, cookieStr: string): string {
  return fastHash(`${backendBase}\n${cookieStr}`)
}

function asciiCompare(a: string, b: string): number {
  if (a < b)
    return -1
  if (a > b)
    return 1
  return 0
}

function getDomainDepth(domain: string, rootDomain: string): number {
  const clean = domain.trim().toLowerCase().replace(/^\.+/, '')
  if (clean === rootDomain)
    return 0
  return clean.split('.').length
}

function hasControlChars(value: string): boolean {
  return CONTROL_CHAR_RE.test(value)
}

/**
 * 读取浏览器指定平台的最新 Cookie：
 * - YouTube：导出 7 列 Netscape Cookie 文件格式（yt-dlp cookiefile 格式，保留 hostOnly/domain/secure/expirationDate）
 * - B 站 / 抖音 / 快手：导出 name=value; name=value 格式（主域优先去重）
 */
export async function readBrowserCookies(
  platform: CookiePlatform,
): Promise<{ cookieStr: string, count: number }> {
  const domain = COOKIE_DOMAINS[platform]
  const rawList = await browser.cookies.getAll({ domain })
  const nowSec = Date.now() / 1000
  const list = (rawList || []).filter((c) => {
    const cookieDomain = (c.domain || '').trim()
    if (!matchesCookieDomain(cookieDomain, domain))
      return false
    if (!c.name || hasControlChars(c.name) || hasControlChars(c.value ?? ''))
      return false
    if (hasControlChars(cookieDomain) || hasControlChars(c.path || '/'))
      return false
    if (typeof c.expirationDate === 'number' && c.expirationDate > 0 && c.expirationDate <= nowSec)
      return false
    return true
  })

  if (list.length === 0)
    return { cookieStr: '', count: 0 }

  if (platform === 'youtube') {
    const normalized = list.map((c) => {
      const rawDomain = (c.domain || `.${domain}`).trim()
      const isHostOnly = typeof c.hostOnly === 'boolean' ? c.hostOnly : !rawDomain.startsWith('.')
      const includeSubdomains = isHostOnly ? 'FALSE' : 'TRUE'
      const cookieDomain = isHostOnly
        ? rawDomain.replace(/^\.+/, '')
        : (rawDomain.startsWith('.') ? rawDomain : `.${rawDomain}`)
      const path = c.path || '/'
      const secure = c.secure ? 'TRUE' : 'FALSE'
      const expiry = typeof c.expirationDate === 'number' && c.expirationDate > 0
        ? Math.floor(c.expirationDate)
        : 0
      return {
        cookieDomain,
        includeSubdomains,
        path,
        secure,
        expiry,
        name: c.name,
        value: c.value ?? '',
      }
    })

    normalized.sort((a, b) =>
      asciiCompare(a.cookieDomain, b.cookieDomain)
      || asciiCompare(a.path, b.path)
      || asciiCompare(a.name, b.name),
    )

    const lines = [
      '# Netscape HTTP Cookie File',
      ...normalized.map(c =>
        `${c.cookieDomain}\t${c.includeSubdomains}\t${c.path}\t${c.secure}\t${c.expiry}\t${c.name}\t${c.value}`,
      ),
    ]
    return { cookieStr: lines.join('\n'), count: normalized.length }
  }

  // 非 YouTube 平台按主域优先、浅路径优先去重（避免子域同名 Cookie 覆盖根域登录态）
  const bestByName = new Map<string, { value: string, depth: number, pathLen: number }>()
  for (const c of list) {
    const depth = getDomainDepth(c.domain || '', domain)
    const pathLen = (c.path || '/').length
    const existing = bestByName.get(c.name)
    if (!existing || depth < existing.depth || (depth === existing.depth && pathLen <= existing.pathLen))
      bestByName.set(c.name, { value: c.value ?? '', depth, pathLen })
  }

  const sortedEntries = Array.from(bestByName.entries()).sort(([a], [b]) => asciiCompare(a, b))
  const cookieStr = sortedEntries
    .map(([k, v]) => `${k}=${v.value}`)
    .join('; ')
  return { cookieStr, count: sortedEntries.length }
}

// ---------- 同步状态（chrome.storage.local） ----------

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

/** 串行写入同步状态；entry 为 null 时清除该平台记录 */
async function updateCookieSyncState(
  platform: CookiePlatform,
  entry: CookiePlatformSyncStatus | null,
): Promise<void> {
  const nextWrite = storageWriteQueue
    .catch(() => {})
    .then(async () => {
      const latest = await readCookieSyncState()
      if (entry)
        latest[platform] = entry
      else
        delete latest[platform]
      await writeCookieSyncState(latest)
    })
  storageWriteQueue = nextWrite
  await nextWrite
}

// ---------- 上传（全局串行、固定目标地址、禁止重定向、超时覆盖响应体） ----------

/** 所有 Cookie 上传全局串行，避免并发请求在后端未加锁的 downloader.json 上互相覆盖 */
function enqueueUpload<T>(task: () => Promise<T>): Promise<T> {
  const run = uploadQueue.catch(() => {}).then(task)
  uploadQueue = run.catch(() => {})
  return run
}

/**
 * 向已校验的固定后端地址上传 Cookie：
 * - redirect: 'error' 防止 307/308 重定向把带 Cookie 的 POST 转发到未校验的主机
 * - 超时计时覆盖请求发出、响应头与响应体读取全过程
 */
async function postCookieToBackend(
  base: string,
  platform: CookiePlatform,
  cookie: string,
  timeoutMs: number,
): Promise<void> {
  const controller = new AbortController()
  const timeoutId = setTimeout(() => controller.abort(), Math.max(100, timeoutMs))
  try {
    const res = await fetch(`${base}/api/update_downloader_cookie`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ platform, cookie }),
      signal: controller.signal,
      redirect: 'error',
      credentials: 'omit',
      cache: 'no-store',
    })
    if (!res.ok)
      throw new Error(`HTTP ${res.status}`)
    const text = await res.text()
    if (!text)
      return
    let body: { code?: number, msg?: string } | null
    try {
      body = JSON.parse(text) as { code?: number, msg?: string } | null
    }
    catch {
      throw new Error('后端响应格式错误')
    }
    if (body && typeof body.code === 'number' && body.code !== 0)
      throw new Error(body.msg || '后端返回失败')
  }
  finally {
    clearTimeout(timeoutId)
  }
}

function describeError(e: unknown): string {
  const err = e as Error
  if (err?.name === 'AbortError')
    return '同步超时（后端未响应）'
  return err?.message || '连接后端失败'
}

export interface CookieSyncOptions {
  /** 跳过哈希去重，强制上传 */
  force?: boolean
  timeoutMs?: number
  /** auto：后台自动同步（拦截非本机明文 HTTP）；manual：用户在设置页手动触发 */
  source?: CookieSyncSource
  /** 上传前最后一次授权复核（例如用户中途关闭自动同步或取消勾选），返回 false 即放弃上传 */
  guard?: (platform: CookiePlatform) => Promise<boolean>
}

function skippedEntry(prev: CookiePlatformSyncStatus | undefined, now: number, reason: string): CookiePlatformSyncStatus {
  return {
    lastSyncAt: prev?.lastSyncAt ?? now,
    count: prev?.count ?? 0,
    hash: prev?.hash ?? '',
    status: 'skipped',
    error: reason,
  }
}

async function performPlatformCookieSync(
  platform: CookiePlatform,
  base: string,
  options: CookieSyncOptions,
): Promise<CookiePlatformSyncStatus> {
  const source: CookieSyncSource = options.source ?? 'auto'
  const prev = (await readCookieSyncState())[platform]
  const now = Date.now()

  if (!parseHttpUrl(base)) {
    const entry: CookiePlatformSyncStatus = {
      lastSyncAt: now,
      count: prev?.count || 0,
      hash: prev?.hash || '',
      status: 'error',
      error: '后端地址无效，请检查设置',
      source,
    }
    await updateCookieSyncState(platform, entry)
    return entry
  }

  if (source === 'auto' && isRemoteInsecureBackendUrl(base)) {
    const entry: CookiePlatformSyncStatus = {
      lastSyncAt: now,
      count: prev?.count || 0,
      hash: prev?.hash || '',
      status: 'error',
      error: '已拦截向非本机明文 HTTP 地址自动同步 Cookie，请改用 localhost 或 HTTPS',
      source,
    }
    await updateCookieSyncState(platform, entry)
    return entry
  }

  if (options.guard && !(await options.guard(platform)))
    return skippedEntry(prev, now, '自动同步已关闭或未授权，已取消')

  try {
    const { cookieStr, count } = await readBrowserCookies(platform)
    if (!cookieStr || count === 0) {
      const entry: CookiePlatformSyncStatus = {
        lastSyncAt: now,
        count: 0,
        hash: '',
        status: 'empty',
        error: '浏览器未登录该站点（无 Cookie）',
        source,
      }
      await updateCookieSyncState(platform, entry)
      return entry
    }

    const hash = computeCookieHash(base, cookieStr)
    const uploadedRecently = !!prev?.uploadedAt && now - prev.uploadedAt < COOKIE_REVALIDATE_MS
    if (!options.force && prev && prev.hash === hash && prev.status !== 'error' && uploadedRecently) {
      const entry: CookiePlatformSyncStatus = {
        lastSyncAt: now,
        count,
        hash,
        status: 'unchanged',
        source: prev.source,
        uploadedAt: prev.uploadedAt,
      }
      await updateCookieSyncState(platform, entry)
      return entry
    }

    const uploaded = await enqueueUpload(async () => {
      // 排队期间设置可能已变化：真正发出请求前再复核一次授权
      if (options.guard && !(await options.guard(platform)))
        return false
      await postCookieToBackend(
        base,
        platform,
        cookieStr,
        options.timeoutMs ?? (source === 'manual' ? MANUAL_COOKIE_SYNC_TIMEOUT_MS : COOKIE_SYNC_TIMEOUT_MS),
      )
      return true
    })
    if (!uploaded)
      return skippedEntry(prev, now, '自动同步已关闭或未授权，已取消')

    const entry: CookiePlatformSyncStatus = {
      lastSyncAt: now,
      count,
      hash,
      status: 'synced',
      source,
      uploadedAt: Date.now(),
    }
    await updateCookieSyncState(platform, entry)
    return entry
  }
  catch (e) {
    const entry: CookiePlatformSyncStatus = {
      lastSyncAt: now,
      count: prev?.count || 0,
      hash: prev?.hash || '',
      status: 'error',
      error: describeError(e),
      source,
    }
    await updateCookieSyncState(platform, entry)
    return entry
  }
}

function mergePendingSyncOptions(
  existing: CookieSyncOptions | undefined,
  incoming: CookieSyncOptions,
): CookieSyncOptions {
  if (!existing)
    return { ...incoming }
  const source: CookieSyncSource = (existing.source === 'manual' || incoming.source === 'manual')
    ? 'manual'
    : 'auto'
  const timeoutMs = existing.timeoutMs !== undefined && incoming.timeoutMs !== undefined
    ? Math.max(existing.timeoutMs, incoming.timeoutMs)
    : (incoming.timeoutMs ?? existing.timeoutMs)
  return {
    force: Boolean(existing.force || incoming.force),
    source,
    timeoutMs,
    guard: source === 'manual' ? undefined : (incoming.guard ?? existing.guard),
  }
}

/**
 * Service Worker 友好的单平台同步（不依赖 Vue 响应式 storage）：
 * - 仅当 Cookie 或后端地址变化、超过复核周期或 force=true 时上传
 * - 按 `${platform}::${base}` 隔离并发，在途期间再收到同目标请求时置 dirty 标记，
 *   当前请求结束后立即用最新浏览器 Cookie 重跑一次（若 Cookie 未变则命中去重不重复发请求）
 * - 所有上传经全局队列串行发送
 */
export async function syncPlatformCookieDirect(
  platform: CookiePlatform,
  backendUrl: string,
  options: CookieSyncOptions = {},
): Promise<CookiePlatformSyncStatus> {
  const base = normalizeBackendUrl(backendUrl)
  const key = `${platform}::${base}`
  const existing = inFlightByTarget.get(key)
  if (existing) {
    existing.dirty = true
    existing.pendingOptions = mergePendingSyncOptions(existing.pendingOptions, options)
    if (!existing.pendingPromise) {
      existing.pendingPromise = new Promise<CookiePlatformSyncStatus>((resolve, reject) => {
        existing.resolvePending = resolve
        existing.rejectPending = reject
      })
    }
    return existing.pendingPromise
  }

  const state: InFlightTargetState = { dirty: false }
  inFlightByTarget.set(key, state)

  let currentOptions = options
  let firstResult: CookiePlatformSyncStatus | undefined
  let resolveCurrentPending: ((status: CookiePlatformSyncStatus) => void) | undefined
  let rejectCurrentPending: ((err: unknown) => void) | undefined

  try {
    while (true) {
      const result = await performPlatformCookieSync(platform, base, currentOptions)
      if (firstResult === undefined)
        firstResult = result
      if (resolveCurrentPending) {
        resolveCurrentPending(result)
        resolveCurrentPending = undefined
        rejectCurrentPending = undefined
      }
      if (!state.dirty)
        break
      state.dirty = false
      currentOptions = state.pendingOptions ?? {}
      state.pendingOptions = undefined
      resolveCurrentPending = state.resolvePending
      rejectCurrentPending = state.rejectPending
      state.resolvePending = undefined
      state.rejectPending = undefined
      state.pendingPromise = undefined
    }
    return firstResult!
  }
  catch (err) {
    rejectCurrentPending?.(err)
    state.rejectPending?.(err)
    throw err
  }
  finally {
    if (inFlightByTarget.get(key) === state)
      inFlightByTarget.delete(key)
  }
}

export async function syncAllCookiesDirect(
  backendUrl: string,
  platforms: CookiePlatform[],
  options: CookieSyncOptions = {},
): Promise<CookieSyncStateMap> {
  const results: CookieSyncStateMap = {}
  for (const p of platforms) {
    // 批量同步中每个平台开始前都复核授权，中途关闭自动同步会立即停止后续平台
    if (options.guard && !(await options.guard(p)))
      continue
    results[p] = await syncPlatformCookieDirect(p, backendUrl, options)
  }
  return results
}

/** 设置页“从浏览器同步”：手动触发，允许局域网 HTTP 后端（界面上已给出明文风险提示） */
export async function syncCookieToBackend(
  platform: CookiePlatform,
  backendUrl: string,
): Promise<{ ok: boolean, count: number, error?: string }> {
  const res = await syncPlatformCookieDirect(platform, backendUrl, { force: true, source: 'manual' })
  if (res.status === 'synced')
    return { ok: true, count: res.count }
  if (res.status === 'empty')
    return { ok: false, count: 0, error: '当前浏览器没有该域名的 cookie，先在浏览器内登录目标站点' }
  return { ok: false, count: 0, error: res.error || '同步失败' }
}

/** 设置页“手动保存”：上传用户粘贴的 Cookie，并清除去重哈希，确保之后的自动同步不会误判为“已是最新” */
export async function saveManualCookie(
  platform: CookiePlatform,
  cookie: string,
  backendUrl: string,
): Promise<{ ok: boolean, error?: string }> {
  const base = normalizeBackendUrl(backendUrl)
  if (!parseHttpUrl(base))
    return { ok: false, error: '后端地址无效，请检查设置' }
  try {
    await enqueueUpload(() => postCookieToBackend(base, platform, cookie, MANUAL_COOKIE_SYNC_TIMEOUT_MS))
    await updateCookieSyncState(platform, null)
    return { ok: true }
  }
  catch (e) {
    return { ok: false, error: describeError(e) }
  }
}
