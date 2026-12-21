import type { Settings } from './types'

export const DEFAULT_BACKEND_URL = 'http://localhost:8483'

// 默认只同步 B 站：YouTube / 抖音 / 快手需用户自行勾选（YouTube 需后端支持读取 YouTube Cookie 才生效）
export const DEFAULT_AUTO_SYNC_PLATFORMS: Settings['autoSyncPlatforms'] = ['bilibili']

// 自动同步授权版本：缺少或不匹配的旧配置（如旧版本默认开启过）一律视为未授权关闭
export const AUTO_SYNC_CONSENT_VERSION = 1

export const DEFAULT_SETTINGS: Settings = {
  backendUrl: DEFAULT_BACKEND_URL,
  providerId: '',
  modelName: '',
  quality: 'medium',
  formats: ['toc', 'summary'],
  screenshot: false,
  link: false,
  style: 'minimal',
  extras: '',
  video_understanding: false,
  video_interval: 6,
  grid_size: [2, 2],
  autoSyncCookies: false,
  cookieSyncIntervalMinutes: 30,
  autoSyncPlatforms: [...DEFAULT_AUTO_SYNC_PLATFORMS],
  autoSyncConsentVersion: 0,
  trustedBackendOrigin: '',
}

export const MAX_TASKS = 30

export const SETTINGS_KEY = 'bilinote-settings'
export const TASKS_KEY = 'bilinote-tasks'
export const COOKIE_SYNC_STATE_KEY = 'bilinote-cookie-sync-state'
