import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  AUTO_SYNC_CONSENT_VERSION,
  COOKIE_SYNC_STATE_KEY,
  DEFAULT_AUTO_SYNC_PLATFORMS,
  DEFAULT_SETTINGS,
} from '../constants'
import {
  COOKIE_REVALIDATE_MS,
  checkManualSyncTarget,
  detectCookiePlatformByDomain,
  evaluateAutoSyncPermission,
  getBackendOrigin,
  isHttpsBackendUrl,
  isKeyAuthCookie,
  isLocalBackendUrl,
  isRemoteInsecureBackendUrl,
  matchesCookieDomain,
  normalizeBackendUrl,
  readBrowserCookies,
  readCookieSyncState,
  resolveAutoSyncPlatforms,
  saveManualCookie,
  shouldClearStaleTrustedOrigin,
  shouldRevokeAutoSyncOnBackendChange,
  syncAllCookiesDirect,
  syncCookieToBackend,
  syncPlatformCookieDirect,
} from '../cookies'

const { getAllCookiesMock, storageGetMock, storageSetMock, storageStore } = vi.hoisted(() => {
  const store: Record<string, string> = {}
  return {
    storageStore: store,
    getAllCookiesMock: vi.fn(),
    storageGetMock: vi.fn(async (key: string) => ({ [key]: store[key] })),
    storageSetMock: vi.fn(async (obj: Record<string, string>) => {
      Object.assign(store, obj)
    }),
  }
})

vi.mock('webextension-polyfill', () => ({
  default: {
    cookies: {
      getAll: getAllCookiesMock,
    },
    storage: {
      local: {
        get: storageGetMock,
        set: storageSetMock,
      },
    },
  },
}))

function okResponse(body: unknown = { code: 0 }): Response {
  return {
    ok: true,
    status: 200,
    text: async () => JSON.stringify(body),
  } as Response
}

function mockBilibiliCookie(value = 'token-1') {
  getAllCookiesMock.mockResolvedValue([
    { domain: '.bilibili.com', path: '/', name: 'SESSDATA', value },
  ])
}

function mockCookiesForAllPlatforms() {
  getAllCookiesMock.mockImplementation(async ({ domain }: { domain: string }) => {
    if (domain === 'bilibili.com')
      return [{ domain: '.bilibili.com', path: '/', name: 'SESSDATA', value: 'bili' }]
    if (domain === 'douyin.com')
      return [{ domain: '.douyin.com', path: '/', name: 'sessionid', value: 'dy' }]
    return [{ domain: '.youtube.com', path: '/', secure: true, name: 'SID', value: 'yt' }]
  })
}

function bodyPlatform(init?: RequestInit): string {
  return JSON.parse(String(init?.body || '{}')).platform
}

describe('cookie auto-sync helpers', () => {
  beforeEach(() => {
    getAllCookiesMock.mockReset()
    storageGetMock.mockClear()
    storageSetMock.mockClear()
    for (const k of Object.keys(storageStore))
      delete storageStore[k]
    vi.unstubAllGlobals()
  })

  it('defaults to opt-in OFF and syncs only bilibili by default', () => {
    expect(DEFAULT_SETTINGS.autoSyncCookies).toBe(false)
    expect(DEFAULT_SETTINGS.autoSyncConsentVersion).toBe(0)
    expect(DEFAULT_SETTINGS.trustedBackendOrigin).toBe('')
    expect(DEFAULT_AUTO_SYNC_PLATFORMS).toEqual(['bilibili'])
    expect(DEFAULT_SETTINGS.autoSyncPlatforms).toEqual(['bilibili'])
    expect(COOKIE_REVALIDATE_MS).toBe(24 * 60 * 60 * 1000)
  })

  it('matches exact and subdomain cookie domains without suffix spoofing', () => {
    expect(matchesCookieDomain('youtube.com', 'youtube.com')).toBe(true)
    expect(matchesCookieDomain('.youtube.com', 'youtube.com')).toBe(true)
    expect(matchesCookieDomain('www.youtube.com', 'youtube.com')).toBe(true)
    expect(matchesCookieDomain('.music.youtube.com', 'youtube.com')).toBe(true)
    expect(matchesCookieDomain('YOUTUBE.COM', 'youtube.com')).toBe(true)

    expect(matchesCookieDomain('notyoutube.com', 'youtube.com')).toBe(false)
    expect(matchesCookieDomain('.notyoutube.com', 'youtube.com')).toBe(false)
    expect(matchesCookieDomain('youtube.com.evil.org', 'youtube.com')).toBe(false)
    expect(matchesCookieDomain('', 'youtube.com')).toBe(false)
  })

  it('detects cookie platform strictly across all supported domains', () => {
    expect(detectCookiePlatformByDomain('.youtube.com')).toBe('youtube')
    expect(detectCookiePlatformByDomain('m.youtube.com')).toBe('youtube')
    expect(detectCookiePlatformByDomain('.bilibili.com')).toBe('bilibili')
    expect(detectCookiePlatformByDomain('api.bilibili.com')).toBe('bilibili')
    expect(detectCookiePlatformByDomain('.douyin.com')).toBe('douyin')
    expect(detectCookiePlatformByDomain('www.kuaishou.com')).toBe('kuaishou')

    expect(detectCookiePlatformByDomain('notyoutube.com')).toBeNull()
    expect(detectCookiePlatformByDomain('mybilibili.com')).toBeNull()
    expect(detectCookiePlatformByDomain('fakedouyin.com')).toBeNull()
    expect(detectCookiePlatformByDomain('notkuaishou.com')).toBeNull()
  })

  it('scopes key auth cookies per platform and ignores high-churn YouTube cookies', () => {
    expect(isKeyAuthCookie('youtube', 'SID')).toBe(true)
    expect(isKeyAuthCookie('youtube', '__Secure-1PSIDTS')).toBe(true)
    expect(isKeyAuthCookie('youtube', 'SIDCC')).toBe(false)
    expect(isKeyAuthCookie('youtube', '__Secure-1PSIDCC')).toBe(false)
    expect(isKeyAuthCookie('youtube', '__Secure-3PSIDCC')).toBe(false)
    expect(isKeyAuthCookie('youtube', 'SESSDATA')).toBe(false)

    expect(isKeyAuthCookie('bilibili', 'SESSDATA')).toBe(true)
    expect(isKeyAuthCookie('bilibili', 'SID')).toBe(false)
    expect(isKeyAuthCookie('douyin', 'sessionid')).toBe(true)
    expect(isKeyAuthCookie('douyin', 'sid_tt')).toBe(true)
    expect(isKeyAuthCookie('kuaishou', 'kuaishou.server.web_st')).toBe(true)
    expect(isKeyAuthCookie('kuaishou', 'passToken')).toBe(true)
  })

  it('filters non-matching, expired, and control-char cookies when exporting Netscape format', async () => {
    const future = Math.floor(Date.now() / 1000) + 86_400
    const past = Math.floor(Date.now() / 1000) - 60
    getAllCookiesMock.mockResolvedValue([
      { domain: 'youtube.com', hostOnly: true, path: '/', secure: true, expirationDate: future, name: 'HOST_ONLY', value: 'v1' },
      { domain: 'youtube.com', hostOnly: false, path: '/', secure: true, name: 'SESSION_SUB', value: 'v2' },
      { domain: '.youtube.com', path: '/', secure: true, expirationDate: past, name: 'EXPIRED', value: 'old' },
      { domain: '.youtube.com', path: '/', secure: true, expirationDate: future, name: 'INJECT', value: 'bad\nline' },
      { domain: 'notyoutube.com', path: '/', secure: true, expirationDate: future, name: 'EVIL', value: 'spoof' },
    ])

    const result = await readBrowserCookies('youtube')
    expect(result.count).toBe(2)
    const lines = result.cookieStr.split('\n')
    expect(lines[0]).toBe('# Netscape HTTP Cookie File')
    expect(lines[1]).toBe('.youtube.com\tTRUE\t/\tTRUE\t0\tSESSION_SUB\tv2')
    expect(lines[2]).toBe(`youtube.com\tFALSE\t/\tTRUE\t${future}\tHOST_ONLY\tv1`)
    expect(result.cookieStr).not.toContain('EXPIRED')
    expect(result.cookieStr).not.toContain('INJECT')
    expect(result.cookieStr).not.toContain('notyoutube.com')
  })

  it('prioritizes root domain over subdomains and sorts deterministically for non-YouTube platforms', async () => {
    getAllCookiesMock.mockResolvedValue([
      { domain: '.bilibili.com', path: '/', name: 'SESSDATA', value: 'root-sess' },
      { domain: 'live.bilibili.com', path: '/', name: 'SESSDATA', value: 'sub-sess' },
      { domain: '.bilibili.com', path: '/', name: 'bili_jct', value: 'csrf' },
    ])

    const result = await readBrowserCookies('bilibili')
    expect(result.count).toBe(2)
    expect(result.cookieStr).toBe('SESSDATA=root-sess; bili_jct=csrf')
  })

  it('distinguishes unset autoSyncPlatforms from explicit empty selection and tolerates corrupt data', () => {
    expect(resolveAutoSyncPlatforms(undefined)).toEqual(['bilibili'])
    expect(resolveAutoSyncPlatforms(null)).toEqual(['bilibili'])
    expect(resolveAutoSyncPlatforms([])).toEqual([])
    expect(resolveAutoSyncPlatforms(['douyin'])).toEqual(['douyin'])
    expect(resolveAutoSyncPlatforms(['youtube', 'youtube', 'local', 'evil'])).toEqual(['youtube'])
    expect(resolveAutoSyncPlatforms('bilibili')).toEqual([])
    expect(resolveAutoSyncPlatforms({ 0: 'bilibili' })).toEqual([])
  })

  it('normalizes backend URLs consistently with api.ts and classifies them', () => {
    expect(normalizeBackendUrl('')).toBe('http://localhost:8483')
    expect(normalizeBackendUrl('  ')).toBe('http://localhost:8483')
    expect(normalizeBackendUrl(' https://note.example.com/// ')).toBe('https://note.example.com')
    expect(getBackendOrigin('https://note.example.com/api/')).toBe('https://note.example.com')
    expect(getBackendOrigin('')).toBe('http://localhost:8483')
    expect(getBackendOrigin('not-a-url')).toBe('')

    expect(isLocalBackendUrl('http://localhost:8483')).toBe(true)
    expect(isLocalBackendUrl('https://localhost:8483/')).toBe(true)
    expect(isLocalBackendUrl('http://127.0.0.1:8483')).toBe(true)
    expect(isLocalBackendUrl('http://[::1]:8483')).toBe(true)
    expect(isLocalBackendUrl('https://bilinote.example.com')).toBe(false)
    expect(isLocalBackendUrl('http://192.168.1.10:8483')).toBe(false)
    expect(isLocalBackendUrl('http://localhost.evil.com:8483')).toBe(false)
    expect(isLocalBackendUrl('')).toBe(false)
    expect(isLocalBackendUrl('not-a-url')).toBe(false)

    expect(isHttpsBackendUrl('https://bilinote.example.com')).toBe(true)
    expect(isHttpsBackendUrl('http://bilinote.example.com')).toBe(false)

    expect(isRemoteInsecureBackendUrl('http://localhost:8483')).toBe(false)
    expect(isRemoteInsecureBackendUrl('')).toBe(false)
    expect(isRemoteInsecureBackendUrl('https://bilinote.example.com')).toBe(false)
    expect(isRemoteInsecureBackendUrl('http://192.168.1.10:8483')).toBe(true)
    expect(isRemoteInsecureBackendUrl('not-a-url')).toBe(true)
  })

  it('evaluates auto-sync permission with strict opt-in, consent version, and origin-bound remote trust', () => {
    const base = {
      autoSyncCookies: true,
      autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
      trustedBackendOrigin: 'http://localhost:8483',
      autoSyncPlatforms: ['bilibili'],
    }
    const local = { ...base, backendUrl: 'http://localhost:8483' }

    // 老版本存储没有 autoSyncCookies 或缺少 autoSyncConsentVersion === 1，一律视为未授权关闭
    expect(evaluateAutoSyncPermission({ backendUrl: 'http://localhost:8483' })).toMatchObject({ ok: false, reason: 'disabled' })
    expect(evaluateAutoSyncPermission({ autoSyncCookies: true, backendUrl: 'http://localhost:8483' })).toMatchObject({ ok: false, reason: 'disabled' })
    expect(evaluateAutoSyncPermission({ ...base, autoSyncCookies: 'true', backendUrl: 'http://localhost:8483' })).toMatchObject({ ok: false, reason: 'disabled' })

    expect(evaluateAutoSyncPermission({ ...base, backendUrl: 'http://localhost:8483/' })).toEqual({
      ok: true,
      base: 'http://localhost:8483',
      origin: 'http://localhost:8483',
    })
    expect(evaluateAutoSyncPermission({ ...base, backendUrl: '' })).toMatchObject({ ok: true, base: 'http://localhost:8483' })

    // 本机后端同样绑定 origin：未确认或换端口都不放行
    expect(evaluateAutoSyncPermission({ ...base, trustedBackendOrigin: '', backendUrl: 'http://localhost:8483' })).toMatchObject({ ok: false, reason: 'consent-required' })
    expect(evaluateAutoSyncPermission({ ...base, backendUrl: 'http://localhost:9000' })).toMatchObject({ ok: false, reason: 'consent-required' })
    expect(evaluateAutoSyncPermission({ ...base, backendUrl: 'http://127.0.0.1:8483' })).toMatchObject({ ok: false, reason: 'consent-required' })

    expect(evaluateAutoSyncPermission({ ...base, backendUrl: 'http://192.168.1.10:8483' })).toMatchObject({ ok: false, reason: 'insecure-remote' })
    expect(evaluateAutoSyncPermission({ ...base, backendUrl: 'not-a-url' })).toMatchObject({ ok: false, reason: 'invalid-url' })

    // 远端 HTTPS：必须与确认过的 trustedBackendOrigin 一致；在「通用」页改地址后需重新确认
    expect(evaluateAutoSyncPermission({ ...base, backendUrl: 'https://a.example.com' })).toMatchObject({ ok: false, reason: 'consent-required' })
    expect(evaluateAutoSyncPermission({
      ...base,
      backendUrl: 'https://a.example.com/',
      trustedBackendOrigin: 'https://a.example.com',
    })).toMatchObject({ ok: true, base: 'https://a.example.com' })
    expect(evaluateAutoSyncPermission({
      ...base,
      backendUrl: 'https://b.example.com',
      trustedBackendOrigin: 'https://a.example.com',
    })).toMatchObject({ ok: false, reason: 'consent-required' })

    // 改后端地址撤回判定
    expect(shouldRevokeAutoSyncOnBackendChange(local)).toBe(false)
    expect(shouldRevokeAutoSyncOnBackendChange({ ...base, backendUrl: 'http://localhost:9000' })).toBe(true)
    expect(shouldRevokeAutoSyncOnBackendChange({ ...base, backendUrl: 'http://localhost:8483', trustedBackendOrigin: '' })).toBe(true)
    expect(shouldRevokeAutoSyncOnBackendChange({ ...base, autoSyncCookies: false, backendUrl: 'http://localhost:9000' })).toBe(false)
    expect(shouldRevokeAutoSyncOnBackendChange({ ...base, backendUrl: 'https://a.example.com', trustedBackendOrigin: 'https://a.example.com' })).toBe(false)
    expect(shouldRevokeAutoSyncOnBackendChange({ ...base, backendUrl: 'https://b.example.com', trustedBackendOrigin: 'https://a.example.com' })).toBe(true)
    expect(shouldRevokeAutoSyncOnBackendChange({ ...base, backendUrl: 'http://192.168.1.10:8483' })).toBe(true)
    expect(shouldClearStaleTrustedOrigin({ ...base, backendUrl: 'http://localhost:8483', trustedBackendOrigin: 'https://a.example.com' })).toBe(true)
    expect(shouldClearStaleTrustedOrigin({ ...base, autoSyncCookies: false, backendUrl: 'http://localhost:9000' })).toBe(true)

    // 平台勾选
    expect(evaluateAutoSyncPermission(local, 'bilibili').ok).toBe(true)
    expect(evaluateAutoSyncPermission(local, 'douyin')).toMatchObject({ ok: false, reason: 'platform-disabled' })
    expect(evaluateAutoSyncPermission({ ...local, autoSyncPlatforms: [] }, 'bilibili')).toMatchObject({ ok: false, reason: 'platform-disabled' })
    expect(evaluateAutoSyncPermission({ ...local, autoSyncPlatforms: undefined }, 'bilibili').ok).toBe(true)
    expect(evaluateAutoSyncPermission({ ...local, autoSyncPlatforms: undefined }, 'youtube').ok).toBe(false)
  })

  it('binds manual sync/save to the confirmed backend and requires explicit plaintext confirmation', () => {
    // 地址一致的本机 / HTTPS 后端放行，无需明文确认
    expect(checkManualSyncTarget('http://localhost:8483/', { expectedBackendUrl: 'http://localhost:8483' }))
      .toEqual({ ok: true, base: 'http://localhost:8483' })
    expect(checkManualSyncTarget('', { expectedBackendUrl: 'http://localhost:8483' }))
      .toEqual({ ok: true, base: 'http://localhost:8483' })
    expect(checkManualSyncTarget('https://a.example.com', { expectedBackendUrl: 'https://a.example.com', plaintextConfirmed: false }))
      .toEqual({ ok: true, base: 'https://a.example.com' })

    // 另一窗口改了地址（或未携带 expectedBackendUrl）一律拒绝
    expect(checkManualSyncTarget('http://192.168.1.20:8483', { expectedBackendUrl: 'http://192.168.1.10:8483', plaintextConfirmed: true }))
      .toMatchObject({ ok: false, error: '后端地址已变更，请刷新页面后重新确认' })
    expect(checkManualSyncTarget('http://localhost:9000', { expectedBackendUrl: 'http://localhost:8483' }).ok).toBe(false)
    expect(checkManualSyncTarget('http://localhost:8483', {}).ok).toBe(false)
    expect(checkManualSyncTarget('http://localhost:8483', { expectedBackendUrl: '' }).ok).toBe(false)
    expect(checkManualSyncTarget('http://localhost:8483', undefined).ok).toBe(false)

    // 非本机明文 HTTP 必须 plaintextConfirmed === true
    expect(checkManualSyncTarget('http://192.168.1.10:8483', { expectedBackendUrl: 'http://192.168.1.10:8483' }).ok).toBe(false)
    expect(checkManualSyncTarget('http://192.168.1.10:8483', { expectedBackendUrl: 'http://192.168.1.10:8483', plaintextConfirmed: 'true' }).ok).toBe(false)
    expect(checkManualSyncTarget('http://192.168.1.10:8483', { expectedBackendUrl: 'http://192.168.1.10:8483', plaintextConfirmed: true }))
      .toEqual({ ok: true, base: 'http://192.168.1.10:8483' })
  })

  it('blocks automatic sync to non-local plain HTTP backends without calling fetch', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    mockBilibiliCookie()

    const status = await syncPlatformCookieDirect('bilibili', 'http://192.168.1.10:8483')
    expect(status.status).toBe('error')
    expect(status.error).toContain('HTTPS')
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('allows manual sync to LAN HTTP backends and records it as manual', async () => {
    mockBilibiliCookie()
    const fetchMock = vi.fn(async (_url: string) => okResponse())
    vi.stubGlobal('fetch', fetchMock)

    const res = await syncCookieToBackend('bilibili', 'http://192.168.1.10:8483/')
    expect(res).toEqual({ ok: true, count: 1 })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls[0][0]).toBe('http://192.168.1.10:8483/api/update_downloader_cookie')
    const persisted = await readCookieSyncState()
    expect(persisted.bilibili?.status).toBe('synced')
    expect(persisted.bilibili?.source).toBe('manual')
  })

  it('pins the target URL, refuses redirects, and omits credentials on upload', async () => {
    mockBilibiliCookie()
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => okResponse())
    vi.stubGlobal('fetch', fetchMock)

    await syncPlatformCookieDirect('bilibili', 'http://localhost:8483/', { source: 'auto' })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('http://localhost:8483/api/update_downloader_cookie')
    expect(init?.redirect).toBe('error')
    expect(init?.credentials).toBe('omit')
    expect(init?.method).toBe('POST')
    expect(JSON.parse(String(init?.body))).toEqual({ platform: 'bilibili', cookie: 'SESSDATA=token-1' })
  })

  it('reports a business error from the backend envelope', async () => {
    mockBilibiliCookie()
    vi.stubGlobal('fetch', vi.fn(async () => okResponse({ code: 1, msg: '保存失败' })))

    const res = await syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    expect(res.status).toBe('error')
    expect(res.error).toBe('保存失败')
  })

  it('includes backendUrl in dedup hash and coalesces concurrent calls per (backend, platform)', async () => {
    mockBilibiliCookie()

    let resolveFetch!: (value: Response) => void
    let notifyFetchStarted!: () => void
    const fetchStarted = new Promise<void>((resolve) => {
      notifyFetchStarted = resolve
    })
    const fetchMock = vi.fn(() => {
      notifyFetchStarted()
      return new Promise<Response>((resolve) => {
        resolveFetch = resolve
      })
    })
    vi.stubGlobal('fetch', fetchMock)

    const p1 = syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    const p2 = syncPlatformCookieDirect('bilibili', 'http://localhost:8483/')
    await fetchStarted
    resolveFetch(okResponse())

    const [r1, r2] = await Promise.all([p1, p2])
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(r1.status).toBe('synced')
    expect(r2.status).toBe('unchanged')

    const r3 = await syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    expect(r3.status).toBe('unchanged')
    expect(fetchMock).toHaveBeenCalledTimes(1)

    fetchMock.mockResolvedValueOnce(okResponse())
    const r4 = await syncPlatformCookieDirect('bilibili', 'https://bilinote.example.com')
    expect(r4.status).toBe('synced')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('re-runs with fresh cookies when a cookie changes while a sync is already in flight (dirty rerun)', async () => {
    let cookieValue = 'token-v1'
    getAllCookiesMock.mockImplementation(async () => [
      { domain: '.bilibili.com', path: '/', name: 'SESSDATA', value: cookieValue },
    ])

    let releaseFirst!: () => void
    let notifyFirstStarted!: () => void
    const firstStarted = new Promise<void>((resolve) => {
      notifyFirstStarted = resolve
    })
    const uploadedCookies: string[] = []
    const fetchMock = vi.fn((_url: string, init?: RequestInit) => {
      const payload = JSON.parse(String(init?.body || '{}'))
      uploadedCookies.push(payload.cookie)
      if (uploadedCookies.length === 1) {
        notifyFirstStarted()
        return new Promise<Response>((resolve) => {
          releaseFirst = () => resolve(okResponse())
        })
      }
      return Promise.resolve(okResponse())
    })
    vi.stubGlobal('fetch', fetchMock)

    const p1 = syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    await firstStarted
    // 在途期间浏览器 Cookie 发生轮换，并收到新一轮触发
    cookieValue = 'token-v2'
    const p2 = syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    releaseFirst()

    const [r1, r2] = await Promise.all([p1, p2])
    expect(r1.status).toBe('synced')
    expect(r2.status).toBe('synced')
    expect(uploadedCookies).toEqual(['SESSDATA=token-v1', 'SESSDATA=token-v2'])
  })

  it('does not reuse an in-flight sync for a different backend', async () => {
    mockBilibiliCookie()
    const urls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      urls.push(url)
      await new Promise(resolve => setTimeout(resolve, 10))
      return okResponse()
    }))

    await Promise.all([
      syncPlatformCookieDirect('bilibili', 'http://localhost:8483'),
      syncPlatformCookieDirect('bilibili', 'https://bilinote.example.com'),
    ])
    expect(urls.sort()).toEqual([
      'http://localhost:8483/api/update_downloader_cookie',
      'https://bilinote.example.com/api/update_downloader_cookie',
    ])
  })

  it('runs forced calls serially after an in-flight sync and coalesces duplicate queued triggers', async () => {
    mockBilibiliCookie()
    let active = 0
    let maxActive = 0
    const fetchMock = vi.fn(async () => {
      active++
      maxActive = Math.max(maxActive, active)
      await new Promise(resolve => setTimeout(resolve, 10))
      active--
      return okResponse()
    })
    vi.stubGlobal('fetch', fetchMock)

    await Promise.all([
      syncPlatformCookieDirect('bilibili', 'http://localhost:8483'),
      syncPlatformCookieDirect('bilibili', 'http://localhost:8483', { force: true }),
      syncPlatformCookieDirect('bilibili', 'http://localhost:8483', { force: true }),
    ])
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(maxActive).toBe(1)
  })

  it('serializes uploads globally across platforms and keeps every state entry', async () => {
    mockCookiesForAllPlatforms()
    let active = 0
    let maxActive = 0
    const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => {
      active++
      maxActive = Math.max(maxActive, active)
      await new Promise(resolve => setTimeout(resolve, bodyPlatform(init) === 'bilibili' ? 25 : 5))
      active--
      return okResponse()
    })
    vi.stubGlobal('fetch', fetchMock)

    await Promise.all([
      syncPlatformCookieDirect('bilibili', 'http://localhost:8483'),
      syncPlatformCookieDirect('youtube', 'http://localhost:8483'),
      syncCookieToBackend('douyin', 'http://localhost:8483'),
    ])

    expect(fetchMock).toHaveBeenCalledTimes(3)
    expect(maxActive).toBe(1)
    const persisted = await readCookieSyncState()
    expect(storageStore[COOKIE_SYNC_STATE_KEY]).toBeTruthy()
    expect(persisted.bilibili?.status).toBe('synced')
    expect(persisted.youtube?.status).toBe('synced')
    expect(persisted.douyin?.status).toBe('synced')
  })

  it('stops a batch as soon as the guard revokes permission mid-way', async () => {
    mockCookiesForAllPlatforms()
    let allowed = true
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => {
      // 第一个平台上传期间用户关闭了自动同步
      allowed = false
      return okResponse()
    })
    vi.stubGlobal('fetch', fetchMock)

    const results = await syncAllCookiesDirect('http://localhost:8483', ['bilibili', 'youtube', 'douyin'], {
      guard: async () => allowed,
    })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(bodyPlatform(fetchMock.mock.calls[0][1])).toBe('bilibili')
    expect(results.bilibili?.status).toBe('synced')
    expect(results.youtube).toBeUndefined()
    expect(results.douyin).toBeUndefined()
  })

  it('re-checks the guard right before upload when the request was queued', async () => {
    mockCookiesForAllPlatforms()
    let allowYoutube = true
    let releaseFirst!: () => void
    let notifyFirstStarted!: () => void
    const firstStarted = new Promise<void>((resolve) => {
      notifyFirstStarted = resolve
    })
    const fetchMock = vi.fn((_url: string, init?: RequestInit) => {
      if (bodyPlatform(init) === 'bilibili') {
        notifyFirstStarted()
        return new Promise<Response>((resolve) => {
          releaseFirst = () => resolve(okResponse())
        })
      }
      return Promise.resolve(okResponse())
    })
    vi.stubGlobal('fetch', fetchMock)

    const first = syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    await firstStarted
    const second = syncPlatformCookieDirect('youtube', 'http://localhost:8483', {
      guard: async () => allowYoutube,
    })
    await new Promise(resolve => setTimeout(resolve, 5))
    // youtube 已通过首次复核并在队列中等待，此时用户取消勾选
    allowYoutube = false
    releaseFirst()

    const [r1, r2] = await Promise.all([first, second])
    expect(r1.status).toBe('synced')
    expect(r2.status).toBe('skipped')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect((await readCookieSyncState()).youtube).toBeUndefined()
  })

  it('aborts when the response headers never arrive', async () => {
    mockBilibiliCookie()
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => {
        const err = new Error('Aborted')
        err.name = 'AbortError'
        reject(err)
      })
    })))

    const res = await syncPlatformCookieDirect('bilibili', 'http://localhost:8483', { timeoutMs: 100 })
    expect(res.status).toBe('error')
    expect(res.error).toContain('超时')
  })

  it('keeps the timeout active while reading a stalled response body', async () => {
    mockBilibiliCookie()
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => ({
      ok: true,
      status: 200,
      text: () => new Promise<string>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          const err = new Error('Aborted')
          err.name = 'AbortError'
          reject(err)
        })
      }),
    } as Response)))

    const res = await syncPlatformCookieDirect('bilibili', 'http://localhost:8483', { timeoutMs: 100 })
    expect(res.status).toBe('error')
    expect(res.error).toContain('超时')
  })

  it('re-uploads unchanged cookies after the revalidation window', async () => {
    mockBilibiliCookie()
    const fetchMock = vi.fn(async () => okResponse())
    vi.stubGlobal('fetch', fetchMock)

    await syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    expect(fetchMock).toHaveBeenCalledTimes(1)

    const state = await readCookieSyncState()
    state.bilibili = { ...state.bilibili!, uploadedAt: Date.now() - COOKIE_REVALIDATE_MS - 1000 }
    storageStore[COOKIE_SYNC_STATE_KEY] = JSON.stringify(state)

    const res = await syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    expect(res.status).toBe('synced')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('clears the dedup hash after a manual save so the next auto-sync uploads again', async () => {
    mockBilibiliCookie()
    const fetchMock = vi.fn(async () => okResponse())
    vi.stubGlobal('fetch', fetchMock)

    await syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    expect((await syncPlatformCookieDirect('bilibili', 'http://localhost:8483')).status).toBe('unchanged')

    const saved = await saveManualCookie('bilibili', 'SESSDATA=manual', 'http://localhost:8483')
    expect(saved).toEqual({ ok: true })
    expect(fetchMock).toHaveBeenCalledTimes(2)
    const [, manualInit] = fetchMock.mock.calls[1] as unknown as [string, RequestInit]
    expect(JSON.parse(String(manualInit.body))).toEqual({
      platform: 'bilibili',
      cookie: 'SESSDATA=manual',
    })
    expect((await readCookieSyncState()).bilibili).toBeUndefined()

    const res = await syncPlatformCookieDirect('bilibili', 'http://localhost:8483')
    expect(res.status).toBe('synced')
    expect(fetchMock).toHaveBeenCalledTimes(3)
  })

  it('rejects manual save to an invalid backend URL without calling fetch', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    const res = await saveManualCookie('bilibili', 'SESSDATA=x', 'not-a-url')
    expect(res.ok).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
