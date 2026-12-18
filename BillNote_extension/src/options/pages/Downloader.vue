<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { sendMessage } from 'webext-bridge/options'
import { getDownloaderCookie, setDownloaderCookie } from '~/logic/api'
import {
  SUPPORTED_COOKIE_PLATFORMS,
  readCookieSyncState,
  syncCookieToBackend,
  type CookiePlatform,
} from '~/logic/cookies'
import { PLATFORM_LABELS } from '~/logic/platform'
import { settings } from '~/logic/storage'
import type { CookieSyncStateMap } from '~/logic/types'

interface Row {
  cookie: string
  busy: boolean
  status: { kind: 'ok' | 'err' | 'idle', text: string }
}

const rows = reactive<Record<string, Row>>({})
const refreshing = ref(false)
const syncingAll = ref(false)
const syncState = ref<CookieSyncStateMap>({})

const INTERVAL_OPTIONS = [
  { value: 15, label: '每 15 分钟' },
  { value: 30, label: '每 30 分钟（推荐）' },
  { value: 60, label: '每 1 小时' },
  { value: 180, label: '每 3 小时' },
]

function ensureRow(p: string) {
  if (!rows[p])
    rows[p] = { cookie: '', busy: false, status: { kind: 'idle', text: '' } }
  return rows[p]
}

function isPlatformAutoEnabled(p: CookiePlatform): boolean {
  return (settings.value.autoSyncPlatforms || ['bilibili', 'youtube']).includes(p)
}

function toggleAutoPlatform(p: CookiePlatform) {
  const cur = new Set(settings.value.autoSyncPlatforms || ['bilibili', 'youtube'])
  if (cur.has(p))
    cur.delete(p)
  else
    cur.add(p)
  settings.value = {
    ...settings.value,
    autoSyncPlatforms: Array.from(cur),
  }
}

function formatTime(ts?: number): string {
  if (!ts)
    return '尚未同步'
  const d = new Date(ts)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

function statusBadge(p: CookiePlatform): { text: string, cls: string } | null {
  const s = syncState.value[p]
  if (!s)
    return null
  if (s.status === 'synced')
    return { text: `自动同步 ${s.count} 条 (${formatTime(s.lastSyncAt)})`, cls: 'bg-green-100 text-green-700' }
  if (s.status === 'unchanged')
    return { text: `已是最新 ${s.count} 条 (${formatTime(s.lastSyncAt)})`, cls: 'bg-blue-50 text-blue-700' }
  if (s.status === 'empty')
    return { text: '浏览器未登录', cls: 'bg-gray-100 text-gray-500' }
  return { text: `同步失败: ${s.error || '后端未运行'}`, cls: 'bg-red-100 text-red-700' }
}

async function refreshSyncState() {
  syncState.value = await readCookieSyncState()
}

async function refreshOne(p: CookiePlatform) {
  const r = ensureRow(p)
  try {
    r.cookie = (await getDownloaderCookie(p)) ?? ''
  }
  catch (e) {
    r.status = { kind: 'err', text: `读取失败：${(e as Error).message}` }
  }
}

async function refreshAll() {
  refreshing.value = true
  await Promise.all([
    ...SUPPORTED_COOKIE_PLATFORMS.map(refreshOne),
    refreshSyncState(),
  ])
  refreshing.value = false
}

async function syncAllNow() {
  syncingAll.value = true
  try {
    const res = await sendMessage('bilinote-sync-cookies-now', { force: true }, 'background') as CookieSyncStateMap
    if (res)
      syncState.value = { ...syncState.value, ...res }
    await refreshAll()
  }
  catch (e) {
    console.warn('立即同步全部 Cookie 失败：', e)
  }
  finally {
    syncingAll.value = false
  }
}

async function syncFromBrowser(p: CookiePlatform) {
  const r = ensureRow(p)
  r.busy = true
  r.status = { kind: 'idle', text: '从浏览器读取并同步…' }
  const res = await syncCookieToBackend(p)
  r.status = res.ok
    ? { kind: 'ok', text: `已同步 ${res.count} 条 cookie ✓` }
    : { kind: 'err', text: res.error || '同步失败' }
  if (res.ok) {
    await refreshOne(p)
    await refreshSyncState()
  }
  r.busy = false
}

async function saveManual(p: CookiePlatform) {
  const r = ensureRow(p)
  r.busy = true
  r.status = { kind: 'idle', text: '保存中…' }
  try {
    await setDownloaderCookie(p, r.cookie || '')
    r.status = { kind: 'ok', text: '已保存 ✓' }
  }
  catch (e) {
    r.status = { kind: 'err', text: `保存失败：${(e as Error).message}` }
  }
  finally {
    r.busy = false
  }
}

onMounted(() => {
  SUPPORTED_COOKIE_PLATFORMS.forEach(ensureRow)
  refreshAll()
})
</script>

<template>
  <div class="p-6 max-w-3xl">
    <div class="flex items-center justify-between mb-4">
      <div>
        <h1 class="text-xl font-bold">下载配置</h1>
        <p class="text-xs text-gray-500 mt-1">
          每平台的 Cookie 写入本地后端 (config/downloader.json)；YouTube 自动导出标准 Netscape 格式，且绝不覆盖独立代理配置。
        </p>
      </div>
      <button class="btn-secondary" :disabled="refreshing" @click="refreshAll">
        {{ refreshing ? '刷新中…' : '刷新' }}
      </button>
    </div>

    <!-- 自动定时同步设置卡片 -->
    <section class="section-card border-blue-200 bg-blue-50/40">
      <div class="flex items-center justify-between">
        <div>
          <h2 class="font-semibold text-sm">自动定时同步浏览器 Cookie</h2>
          <p class="text-xs text-gray-500 mt-0.5">
            浏览器启动、定时周期到达、以及每次发起笔记任务前，自动将最新登录态同步给本地 BiliNote（无变化不重复推送）。
          </p>
        </div>
        <label class="inline-flex items-center gap-2 text-xs font-medium cursor-pointer select-none">
          <input
            v-model="settings.autoSyncCookies"
            type="checkbox"
            class="h-4 w-4 accent-blue-600"
          >
          <span>{{ settings.autoSyncCookies ? '已开启' : '已关闭' }}</span>
        </label>
      </div>

      <div class="flex flex-wrap items-center gap-4 pt-1">
        <div class="flex items-center gap-2 text-xs">
          <span class="text-gray-600">同步周期：</span>
          <select
            v-model.number="settings.cookieSyncIntervalMinutes"
            class="input py-1 px-2 text-xs w-auto"
            :disabled="!settings.autoSyncCookies"
          >
            <option v-for="opt in INTERVAL_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
        </div>

        <div class="flex items-center gap-3 text-xs">
          <span class="text-gray-600">同步平台：</span>
          <label
            v-for="p in SUPPORTED_COOKIE_PLATFORMS"
            :key="`auto-${p}`"
            class="inline-flex items-center gap-1 cursor-pointer select-none"
          >
            <input
              type="checkbox"
              class="accent-blue-600"
              :checked="isPlatformAutoEnabled(p)"
              :disabled="!settings.autoSyncCookies"
              @change="toggleAutoPlatform(p)"
            >
            <span>{{ PLATFORM_LABELS[p] }}</span>
          </label>
        </div>
      </div>

      <div class="flex items-center gap-2 pt-1">
        <button class="btn-primary text-xs" :disabled="syncingAll" @click="syncAllNow">
          {{ syncingAll ? '同步中…' : '立即同步所选平台' }}
        </button>
      </div>
    </section>

    <section
      v-for="p in SUPPORTED_COOKIE_PLATFORMS"
      :key="p"
      class="section-card"
    >
      <div class="flex items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <h2 class="font-semibold">{{ PLATFORM_LABELS[p] }}</h2>
          <span
            v-if="statusBadge(p)"
            class="tag text-[11px]"
            :class="statusBadge(p)?.cls"
          >{{ statusBadge(p)?.text }}</span>
        </div>
        <span
          v-if="rows[p]?.cookie"
          class="tag bg-green-100 text-green-700"
        >后端已配置</span>
        <span v-else class="tag bg-gray-100 text-gray-500">未配置</span>
      </div>

      <textarea
        v-model="rows[p].cookie"
        class="input font-mono text-xs h-20 resize-y"
        :placeholder="p === 'youtube' ? '# Netscape HTTP Cookie File ...' : 'name=value; name=value; ...'"
      />

      <div class="flex items-center gap-2">
        <button class="btn-primary" :disabled="rows[p]?.busy" @click="syncFromBrowser(p)">
          {{ rows[p]?.busy ? '处理中…' : '从浏览器同步' }}
        </button>
        <button class="btn-secondary" :disabled="rows[p]?.busy" @click="saveManual(p)">
          手动保存
        </button>
        <span
          v-if="rows[p]?.status?.text"
          class="text-xs"
          :class="{
            'text-green-700': rows[p].status.kind === 'ok',
            'text-red-600': rows[p].status.kind === 'err',
            'text-gray-500': rows[p].status.kind === 'idle',
          }"
        >{{ rows[p].status.text }}</span>
      </div>
    </section>
  </div>
</template>
