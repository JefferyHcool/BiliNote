import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  AUTO_SYNC_CONSENT_VERSION,
  DEFAULT_SETTINGS,
  SETTINGS_KEY,
} from '~/logic/constants'
import type { Settings } from '~/logic/types'

type MessageHandler = (msg: { data: any, sender?: { context?: string, tabId?: number } }) => Promise<any>
type AlarmListener = (alarm: { name: string }) => Promise<void> | void
type StorageChangeListener = (changes: Record<string, { oldValue?: unknown, newValue?: unknown }>, areaName: string) => void
type CookieChangeListener = (changeInfo: { removed: boolean, cookie: { domain?: string, name: string } }) => Promise<void> | void

const harness = vi.hoisted(() => {
  const storageStore: Record<string, string> = {}
  const messageHandlers = new Map<string, MessageHandler>()
  const alarmListeners: AlarmListener[] = []
  const storageListeners: StorageChangeListener[] = []
  const cookieListeners: CookieChangeListener[] = []

  return {
    storageStore,
    messageHandlers,
    alarmListeners,
    storageListeners,
    cookieListeners,
    getAllCookiesMock: vi.fn(),
    alarmsCreateMock: vi.fn(async () => {}),
    alarmsClearMock: vi.fn(async () => true),
    storageGetMock: vi.fn(async (key: string) => ({ [key]: storageStore[key] })),
    storageSetMock: vi.fn(async (obj: Record<string, string>) => {
      Object.assign(storageStore, obj)
    }),
    fetchBilibiliSubtitleMock: vi.fn(async () => null),
  }
})

vi.mock('webext-bridge/background', () => ({
  onMessage: (id: string, handler: MessageHandler) => {
    harness.messageHandlers.set(id, handler)
  },
}))

vi.mock('webextension-polyfill', () => ({
  default: {
    storage: {
      local: {
        get: harness.storageGetMock,
        set: harness.storageSetMock,
      },
      onChanged: {
        addListener: (fn: StorageChangeListener) => harness.storageListeners.push(fn),
      },
    },
    alarms: {
      create: harness.alarmsCreateMock,
      clear: harness.alarmsClearMock,
      onAlarm: {
        addListener: (fn: AlarmListener) => harness.alarmListeners.push(fn),
      },
    },
    cookies: {
      getAll: harness.getAllCookiesMock,
      onChanged: {
        addListener: (fn: CookieChangeListener) => harness.cookieListeners.push(fn),
      },
    },
    runtime: {
      onStartup: { addListener: vi.fn() },
      onInstalled: { addListener: vi.fn() },
    },
    contextMenus: {
      create: vi.fn(),
      onClicked: { addListener: vi.fn() },
    },
    tabs: {
      query: vi.fn(async () => []),
    },
    webNavigation: {
      onCommitted: { addListener: vi.fn() },
    },
  },
}))

vi.mock('../contentScriptHMR', () => ({}))

vi.mock('~/logic/bilibili-subtitle', () => ({
  fetchBilibiliSubtitle: harness.fetchBilibiliSubtitleMock,
}))

function setStoredSettings(patch: Partial<Settings>): string {
  const next: Settings = {
    ...DEFAULT_SETTINGS,
    providerId: 'openai',
    modelName: 'gpt-4o',
    ...patch,
  }
  const raw = JSON.stringify(next)
  harness.storageStore[SETTINGS_KEY] = raw
  return raw
}

function jsonResponse(body: unknown): Response {
  const text = JSON.stringify(body)
  return {
    ok: true,
    status: 200,
    text: async () => text,
    json: async () => body,
  } as Response
}

async function flushAsync() {
  await new Promise(resolve => setTimeout(resolve, 20))
}

describe('background main.ts cookie auto-sync wiring', () => {
  beforeAll(async () => {
    await import('../main')
  })

  beforeEach(() => {
    for (const k of Object.keys(harness.storageStore))
      delete harness.storageStore[k]
    harness.getAllCookiesMock.mockReset()
    harness.alarmsCreateMock.mockClear()
    harness.alarmsClearMock.mockClear()
    harness.storageGetMock.mockClear()
    harness.storageSetMock.mockClear()
    harness.fetchBilibiliSubtitleMock.mockClear()
    vi.unstubAllGlobals()

    harness.getAllCookiesMock.mockResolvedValue([
      { domain: '.bilibili.com', path: '/', name: 'SESSDATA', value: 'bili-token' },
    ])
  })

  it('startTask skips cookie sync when autoSyncCookies is false or missing consent version', async () => {
    const fetchMock = vi.fn(async (_url: string) => jsonResponse({ code: 0, msg: 'ok', data: { task_id: 'task-1' } }))
    vi.stubGlobal('fetch', fetchMock)

    const startHandler = harness.messageHandlers.get('bilinote-start')!

    // 1) 默认关闭
    setStoredSettings({ autoSyncCookies: false })
    const res1 = await startHandler({ data: { url: 'https://www.bilibili.com/video/BV1xx411c7mD' } })
    expect(res1).toEqual({ ok: true, taskId: 'task-1' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls[0][0]).toBe('http://localhost:8483/api/generate_note')

    // 2) 老版本遗留 autoSyncCookies: true 但无 autoSyncConsentVersion: 1
    fetchMock.mockClear()
    setStoredSettings({ autoSyncCookies: true, autoSyncConsentVersion: 0 })
    const res2 = await startHandler({ data: { url: 'https://www.bilibili.com/video/BV1xx411c7mD' } })
    expect(res2).toEqual({ ok: true, taskId: 'task-1' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls[0][0]).toBe('http://localhost:8483/api/generate_note')
  })

  it('startTask syncs cookie before generate_note when enabled and platform is checked, and respects empty []', async () => {
    const urls: string[] = []
    const fetchMock = vi.fn(async (url: string) => {
      urls.push(url)
      if (url.endsWith('/api/update_downloader_cookie'))
        return jsonResponse({ code: 0 })
      return jsonResponse({ code: 0, msg: 'ok', data: { task_id: 'task-2' } })
    })
    vi.stubGlobal('fetch', fetchMock)

    const startHandler = harness.messageHandlers.get('bilinote-start')!

    // 平台为空数组 []：绝不回退默认平台，不上传 Cookie
    setStoredSettings({
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      autoSyncPlatforms: [],
    })
    await startHandler({ data: { url: 'https://www.bilibili.com/video/BV1xx411c7mD' } })
    expect(urls).toEqual(['http://localhost:8483/api/generate_note'])

    // 勾选 bilibili：先同步 Cookie，再提交任务
    urls.length = 0
    setStoredSettings({
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
      autoSyncPlatforms: ['bilibili'],
    })
    await startHandler({ data: { url: 'https://www.bilibili.com/video/BV1xx411c7mD' } })
    expect(urls).toEqual([
      'http://localhost:8483/api/update_downloader_cookie',
      'http://localhost:8483/api/generate_note',
    ])
  })

  it('revokes autoSyncCookies and clears alarms when backendUrl changes to an untrusted remote host', async () => {
    const oldRaw = setStoredSettings({
      backendUrl: 'http://localhost:8483',
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
    })
    const newRaw = setStoredSettings({
      backendUrl: 'https://untrusted.example.com',
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
    })

    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)

    for (const listener of harness.storageListeners)
      listener({ [SETTINGS_KEY]: { oldValue: oldRaw, newValue: newRaw } }, 'local')
    await flushAsync()

    const persisted = JSON.parse(harness.storageStore[SETTINGS_KEY]) as Settings
    expect(persisted.autoSyncCookies).toBe(false)
    expect(persisted.autoSyncConsentVersion).toBe(0)
    expect(persisted.trustedBackendOrigin).toBe('')
    expect(persisted.backendUrl).toBe('https://untrusted.example.com')
    expect(harness.alarmsClearMock).toHaveBeenCalledWith('bilinote-cookie-auto-sync')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('schedules 30s MV3 alarm debounce only for key auth cookies on enabled platforms and syncs on alarm fire', async () => {
    setStoredSettings({
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
      autoSyncPlatforms: ['bilibili'],
    })

    const cookieListener = harness.cookieListeners[0]
    const alarmListener = harness.alarmListeners[0]

    // 伪造域名与高频率非关键 Cookie 不触发防抖
    await cookieListener({ removed: false, cookie: { domain: 'notbilibili.com', name: 'SESSDATA' } })
    await cookieListener({ removed: false, cookie: { domain: '.youtube.com', name: 'SIDCC' } })
    await cookieListener({ removed: false, cookie: { domain: '.youtube.com', name: 'SID' } })
    expect(harness.alarmsCreateMock).not.toHaveBeenCalled()

    // 关键登录 Cookie 触发 0.5 分钟防抖 alarm
    await cookieListener({ removed: false, cookie: { domain: '.bilibili.com', name: 'SESSDATA' } })
    expect(harness.alarmsCreateMock).toHaveBeenCalledWith('bilinote-cookie-debounce-bilibili', {
      delayInMinutes: 0.5,
    })

    // Alarm 触发后执行后台上传
    const fetchMock = vi.fn(async (_url: string) => jsonResponse({ code: 0 }))
    vi.stubGlobal('fetch', fetchMock)
    await alarmListener({ name: 'bilinote-cookie-debounce-bilibili' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls[0][0]).toBe('http://localhost:8483/api/update_downloader_cookie')
  })

  it('allows popup presync message only from popup context and rejects content-script callers', async () => {
    setStoredSettings({
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
      autoSyncPlatforms: ['bilibili'],
    })
    const fetchMock = vi.fn(async () => jsonResponse({ code: 0 }))
    vi.stubGlobal('fetch', fetchMock)

    const presyncHandler = harness.messageHandlers.get('bilinote-presync-cookie')!
    const denied = await presyncHandler({ data: { platform: 'bilibili' }, sender: { context: 'content-script' } })
    expect(denied).toEqual({ ok: false })
    expect(fetchMock).not.toHaveBeenCalled()

    const allowed = await presyncHandler({ data: { platform: 'bilibili' }, sender: { context: 'popup' } })
    expect(allowed).toEqual({ ok: true })
    expect(fetchMock).toHaveBeenCalledTimes(1)

    // 手动同步接口仅允许 options 上下文调用
    const manualHandler = harness.messageHandlers.get('bilinote-sync-cookie-manual')!
    const manualDenied = await manualHandler({ data: { platform: 'bilibili' }, sender: { context: 'content-script' } })
    expect(manualDenied.ok).toBe(false)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('revokes auto-sync and clears alarms when a local backend switches port (localhost:8483 -> localhost:9000)', async () => {
    const oldRaw = setStoredSettings({
      backendUrl: 'http://localhost:8483',
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
      autoSyncPlatforms: ['bilibili'],
    })
    const newRaw = setStoredSettings({
      backendUrl: 'http://localhost:9000',
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
      autoSyncPlatforms: ['bilibili'],
    })
    const fetchMock = vi.fn(async () => jsonResponse({ code: 0 }))
    vi.stubGlobal('fetch', fetchMock)

    for (const listener of harness.storageListeners)
      listener({ [SETTINGS_KEY]: { oldValue: oldRaw, newValue: newRaw } }, 'local')
    await flushAsync()

    const persisted = JSON.parse(harness.storageStore[SETTINGS_KEY]) as Settings
    expect(persisted.backendUrl).toBe('http://localhost:9000')
    expect(persisted.autoSyncCookies).toBe(false)
    expect(persisted.autoSyncConsentVersion).toBe(0)
    expect(persisted.trustedBackendOrigin).toBe('')
    expect(harness.alarmsClearMock).toHaveBeenCalledWith('bilinote-cookie-auto-sync')
    expect(harness.alarmsClearMock).toHaveBeenCalledWith('bilinote-cookie-debounce-bilibili')
    expect(harness.alarmsCreateMock).not.toHaveBeenCalled()

    // 撤回前若有残留的定时器触发，也不会向新端口上传
    await harness.alarmListeners[0]({ name: 'bilinote-cookie-auto-sync' })
    await harness.alarmListeners[0]({ name: 'bilinote-cookie-debounce-bilibili' })
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('rejects manual sync/save when the backend changed in another window after the user confirmed', async () => {
    setStoredSettings({ backendUrl: 'http://localhost:9000' })
    const fetchMock = vi.fn(async () => jsonResponse({ code: 0 }))
    vi.stubGlobal('fetch', fetchMock)
    const sender = { context: 'options' }

    const syncOne = await harness.messageHandlers.get('bilinote-sync-cookie-manual')!({
      data: { platform: 'bilibili', expectedBackendUrl: 'http://localhost:8483', plaintextConfirmed: false },
      sender,
    })
    expect(syncOne).toEqual({ ok: false, count: 0, error: '后端地址已变更，请刷新页面后重新确认' })

    const save = await harness.messageHandlers.get('bilinote-save-cookie-manual')!({
      data: { platform: 'bilibili', cookie: 'SESSDATA=x', expectedBackendUrl: 'http://localhost:8483', plaintextConfirmed: false },
      sender,
    })
    expect(save).toEqual({ ok: false, error: '后端地址已变更，请刷新页面后重新确认' })

    const syncAll = await harness.messageHandlers.get('bilinote-sync-cookies-now')!({
      data: { force: true, platforms: ['bilibili'], expectedBackendUrl: 'http://localhost:8483', plaintextConfirmed: false },
      sender,
    })
    expect(syncAll).toEqual({ ok: false, error: '后端地址已变更，请刷新页面后重新确认' })

    // 已确认的明文局域网地址被另一窗口换成别的明文地址，即使带 plaintextConfirmed 也拒绝
    setStoredSettings({ backendUrl: 'http://192.168.1.20:8483' })
    const lanSwap = await harness.messageHandlers.get('bilinote-sync-cookie-manual')!({
      data: { platform: 'bilibili', expectedBackendUrl: 'http://192.168.1.10:8483', plaintextConfirmed: true },
      sender,
    })
    expect(lanSwap.ok).toBe(false)

    // 未携带 expectedBackendUrl 的旧消息同样拒绝
    const legacy = await harness.messageHandlers.get('bilinote-sync-cookie-manual')!({
      data: { platform: 'bilibili' },
      sender,
    })
    expect(legacy.ok).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()

    // 地址一致时正常上传到确认过的地址
    setStoredSettings({ backendUrl: 'http://localhost:9000/' })
    const accepted = await harness.messageHandlers.get('bilinote-sync-cookie-manual')!({
      data: { platform: 'bilibili', expectedBackendUrl: 'http://localhost:9000', plaintextConfirmed: false },
      sender,
    })
    expect(accepted).toEqual({ ok: true, count: 1 })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect((fetchMock.mock.calls[0] as unknown[])[0]).toBe('http://localhost:9000/api/update_downloader_cookie')
  })

  it('rejects manual uploads to non-local plain HTTP unless plaintextConfirmed is true', async () => {
    setStoredSettings({ backendUrl: 'http://192.168.1.10:8483' })
    const fetchMock = vi.fn(async () => jsonResponse({ code: 0 }))
    vi.stubGlobal('fetch', fetchMock)
    const sender = { context: 'options' }
    const expectedBackendUrl = 'http://192.168.1.10:8483'

    const syncOne = await harness.messageHandlers.get('bilinote-sync-cookie-manual')!({
      data: { platform: 'bilibili', expectedBackendUrl },
      sender,
    })
    expect(syncOne.ok).toBe(false)
    expect(syncOne.error).toContain('明文')

    const save = await harness.messageHandlers.get('bilinote-save-cookie-manual')!({
      data: { platform: 'bilibili', cookie: 'SESSDATA=x', expectedBackendUrl, plaintextConfirmed: false },
      sender,
    })
    expect(save.ok).toBe(false)

    const syncAll = await harness.messageHandlers.get('bilinote-sync-cookies-now')!({
      data: { force: true, platforms: ['bilibili'], expectedBackendUrl, plaintextConfirmed: false },
      sender,
    })
    expect(syncAll.ok).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()

    const confirmed = await harness.messageHandlers.get('bilinote-sync-cookie-manual')!({
      data: { platform: 'bilibili', expectedBackendUrl, plaintextConfirmed: true },
      sender,
    })
    expect(confirmed).toEqual({ ok: true, count: 1 })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect((fetchMock.mock.calls[0] as unknown[])[0]).toBe('http://192.168.1.10:8483/api/update_downloader_cookie')
  })
})
