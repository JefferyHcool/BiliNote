<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { sendMessage } from 'webext-bridge/options'
import { getDownloaderCookie } from '~/logic/api'
import { AUTO_SYNC_CONSENT_VERSION, COOKIE_SYNC_STATE_KEY } from '~/logic/constants'
import type { CookiePlatform } from '~/logic/cookies'
import {
  SUPPORTED_COOKIE_PLATFORMS,
  evaluateAutoSyncPermission,
  getBackendOrigin,
  isLocalBackendUrl,
  isRemoteInsecureBackendUrl,
  normalizeBackendUrl,
  readCookieSyncState,
  resolveAutoSyncPlatforms,
} from '~/logic/cookies'
import { PLATFORM_LABELS } from '~/logic/platform'
import { settings, settingsReady } from '~/logic/storage'
import type { CookieSyncStateMap } from '~/logic/types'

interface Row {
  cookie: string
  busy: boolean
  status: { kind: 'ok' | 'err' | 'idle', text: string }
}

/** 非本机明文 HTTP 下待确认的单次手动操作：绑定平台与发起时展示的后端地址，确认只对这一次操作生效 */
interface PendingInsecureAction {
  kind: 'syncOne' | 'saveManual'
  platform: CookiePlatform
  base: string
}

interface SyncAllResponse {
  ok: boolean
  error?: string
  results?: CookieSyncStateMap
}

const rows = reactive<Record<string, Row>>({})
const refreshing = ref(false)
const syncingAll = ref(false)
const syncAllError = ref('')
const pendingRemoteConfirm = ref(false)
const pendingInsecureAction = ref<PendingInsecureAction | null>(null)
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

// 同步初始化每平台行数据，避免首次渲染在 onMounted 前访问 undefined
SUPPORTED_COOKIE_PLATFORMS.forEach(ensureRow)

const selectedAutoPlatforms = computed(() => resolveAutoSyncPlatforms(settings.value.autoSyncPlatforms))
const autoSyncOn = computed(() =>
  settings.value.autoSyncCookies === true
  && settings.value.autoSyncConsentVersion === AUTO_SYNC_CONSENT_VERSION,
)
const backendBase = computed(() => normalizeBackendUrl(settings.value.backendUrl))
const backendOrigin = computed(() => getBackendOrigin(settings.value.backendUrl))
const isLocalBackend = computed(() => isLocalBackendUrl(backendBase.value))
const isRemoteInsecureBackend = computed(() => isRemoteInsecureBackendUrl(backendBase.value))
const isRemoteHttpsBackend = computed(() => !isLocalBackend.value && !isRemoteInsecureBackend.value)
const autoPermission = computed(() => evaluateAutoSyncPermission(settings.value))
// 已开启自动同步，但后端地址已改为未确认的远端 HTTPS（例如在「通用」页修改了地址）
const autoSyncNeedsReconfirm = computed(() =>
  autoSyncOn.value && !autoPermission.value.ok && autoPermission.value.reason === 'consent-required',
)
// 已开启自动同步，但后端地址变为非本机明文 HTTP：后台会拒绝上传
const autoSyncBlockedInsecure = computed(() =>
  autoSyncOn.value && !autoPermission.value.ok
  && (autoPermission.value.reason === 'insecure-remote' || autoPermission.value.reason === 'invalid-url'),
)

function isPlatformAutoEnabled(p: CookiePlatform): boolean {
  return selectedAutoPlatforms.value.includes(p)
}

function onToggleAutoSync(event: Event) {
  const input = event.target as HTMLInputElement
  const next = input.checked
  syncAllError.value = ''
  pendingRemoteConfirm.value = false

  if (next) {
    if (isRemoteInsecureBackend.value) {
      input.checked = false
      syncAllError.value = '当前后端不是本机地址且未使用 HTTPS，无法开启自动同步。'
      return
    }
    if (!isLocalBackend.value) {
      input.checked = false
      pendingRemoteConfirm.value = true
      return
    }
  }

  settings.value = {
    ...settings.value,
    autoSyncCookies: next,
    autoSyncConsentVersion: next ? AUTO_SYNC_CONSENT_VERSION : 0,
    trustedBackendOrigin: next ? backendOrigin.value : '',
  }
}

function confirmRemoteAutoSync() {
  pendingRemoteConfirm.value = false
  if (!isRemoteHttpsBackend.value || !backendOrigin.value) {
    syncAllError.value = '当前后端不是本机地址且未使用 HTTPS，无法开启自动同步。'
    return
  }
  settings.value = {
    ...settings.value,
    autoSyncCookies: true,
    autoSyncConsentVersion: AUTO_SYNC_CONSENT_VERSION,
    trustedBackendOrigin: backendOrigin.value,
  }
}

function cancelRemoteAutoSync() {
  pendingRemoteConfirm.value = false
}

function toggleAutoPlatform(p: CookiePlatform) {
  const cur = new Set(selectedAutoPlatforms.value)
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
  if (!s || s.status === 'skipped')
    return null
  if (s.status === 'synced') {
    const label = s.source === 'manual' ? '手动同步' : '自动同步'
    return { text: `${label} ${s.count} 条 (${formatTime(s.lastSyncAt)})`, cls: 'bg-green-100 text-green-700' }
  }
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

function requestInsecureConfirm(kind: PendingInsecureAction['kind'], p: CookiePlatform) {
  pendingInsecureAction.value = { kind, platform: p, base: backendBase.value }
}

// 后端地址一变，待确认的明文操作立即作废，必须针对新地址重新确认
watch(backendBase, () => {
  pendingInsecureAction.value = null
})

async function confirmInsecureManualAction() {
  const action = pendingInsecureAction.value
  pendingInsecureAction.value = null
  if (!action)
    return
  if (action.base !== backendBase.value) {
    ensureRow(action.platform).status = { kind: 'err', text: '后端地址已变更，请重新确认' }
    return
  }
  if (action.kind === 'syncOne')
    await doSyncFromBrowser(action.platform, action.base, true)
  else
    await doSaveManual(action.platform, action.base, true)
}

function cancelInsecureManualAction() {
  pendingInsecureAction.value = null
}

// 批量同步仅用于本机或 HTTPS 后端（非本机明文 HTTP 下按钮禁用，后台也会因缺少明文确认而拒绝）
async function syncAllNow() {
  if (isRemoteInsecureBackend.value)
    return
  const base = backendBase.value
  syncAllError.value = ''
  syncingAll.value = true
  try {
    const res = await sendMessage(
      'bilinote-sync-cookies-now',
      {
        force: true,
        platforms: [...selectedAutoPlatforms.value],
        expectedBackendUrl: base,
        plaintextConfirmed: false,
      },
      'background',
    ) as SyncAllResponse | null
    if (!res?.ok) {
      syncAllError.value = `立即同步失败：${res?.error || '后台无响应'}`
      return
    }
    if (res.results)
      syncState.value = { ...syncState.value, ...res.results }
    await refreshAll()
  }
  catch (e) {
    const msg = (e as Error)?.message || '无法连接后台服务'
    syncAllError.value = `立即同步失败：${msg}`
    console.warn('立即同步全部 Cookie 失败：', e)
  }
  finally {
    syncingAll.value = false
  }
}

async function syncFromBrowser(p: CookiePlatform) {
  if (isRemoteInsecureBackend.value) {
    requestInsecureConfirm('syncOne', p)
    return
  }
  await doSyncFromBrowser(p, backendBase.value, false)
}

async function doSyncFromBrowser(p: CookiePlatform, base: string, plaintextConfirmed: boolean) {
  const r = ensureRow(p)
  r.busy = true
  r.status = { kind: 'idle', text: '从浏览器读取并同步…' }
  try {
    const res = await sendMessage(
      'bilinote-sync-cookie-manual',
      { platform: p, expectedBackendUrl: base, plaintextConfirmed },
      'background',
    ) as { ok: boolean, count: number, error?: string }
    r.status = res?.ok
      ? { kind: 'ok', text: `已同步 ${res.count} 条 cookie ✓` }
      : { kind: 'err', text: res?.error || '同步失败' }
    if (res?.ok) {
      await refreshOne(p)
      await refreshSyncState()
    }
  }
  catch (e) {
    r.status = { kind: 'err', text: `同步失败：${(e as Error)?.message || '无法连接后台服务'}` }
  }
  finally {
    r.busy = false
  }
}

async function saveManual(p: CookiePlatform) {
  if (isRemoteInsecureBackend.value) {
    requestInsecureConfirm('saveManual', p)
    return
  }
  await doSaveManual(p, backendBase.value, false)
}

async function doSaveManual(p: CookiePlatform, base: string, plaintextConfirmed: boolean) {
  const r = ensureRow(p)
  r.busy = true
  r.status = { kind: 'idle', text: '保存中…' }
  try {
    const res = await sendMessage(
      'bilinote-save-cookie-manual',
      { platform: p, cookie: r.cookie || '', expectedBackendUrl: base, plaintextConfirmed },
      'background',
    ) as { ok: boolean, error?: string }
    if (!res?.ok) {
      r.status = { kind: 'err', text: `保存失败：${res?.error || '未知错误'}` }
      return
    }
    const autoOverwriteHint = autoSyncOn.value && isPlatformAutoEnabled(p)
      ? '（已开启自动同步，下次同步将按浏览器登录态覆盖）'
      : ''
    r.status = { kind: 'ok', text: `已保存 ✓${autoOverwriteHint}` }
    await refreshSyncState()
  }
  catch (e) {
    r.status = { kind: 'err', text: `保存失败：${(e as Error)?.message || '无法连接后台服务'}` }
  }
  finally {
    r.busy = false
  }
}

function handleStorageChanged(
  changes: Record<string, { newValue?: unknown }>,
  areaName: string,
) {
  if (areaName !== 'local' || !changes[COOKIE_SYNC_STATE_KEY])
    return
  const raw = changes[COOKIE_SYNC_STATE_KEY].newValue
  if (typeof raw === 'string') {
    try {
      syncState.value = JSON.parse(raw) as CookieSyncStateMap
      return
    }
    catch {
      // ignore malformed JSON and fall back to re-read
    }
  }
  refreshSyncState()
}

onMounted(async () => {
  browser.storage?.onChanged.addListener(handleStorageChanged)
  await settingsReady
  await refreshAll()
})

onUnmounted(() => {
  browser.storage?.onChanged.removeListener(handleStorageChanged)
})
</script>

<template>
  <div class="p-6 max-w-3xl">
    <div class="flex items-center justify-between mb-4">
      <div>
        <h1 class="text-xl font-bold">
          下载配置
        </h1>
        <p class="text-xs text-gray-500 mt-1">
          每平台的 Cookie 写入后端 config/downloader.json；YouTube 导出为 Netscape Cookie 文件格式。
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
          <h2 class="font-semibold text-sm">
            自动定时同步浏览器 Cookie
          </h2>
          <p class="text-xs text-gray-500 mt-0.5">
            默认关闭，需手动开启。开启后将在浏览器启动、定时周期到达、关键登录 Cookie 变化（约 30 秒防抖）及发起笔记任务前，按下方勾选平台同步最新登录态到后端（无变化不重复推送）。开启时绑定当前后端地址，后端地址变更（包括本机换端口）后会自动关闭，需对新地址重新开启。
          </p>
        </div>
        <label class="inline-flex items-center gap-2 text-xs font-medium cursor-pointer select-none">
          <input
            :checked="autoSyncOn"
            type="checkbox"
            class="h-4 w-4 accent-blue-600"
            @change="onToggleAutoSync"
          >
          <span>{{ autoSyncOn ? '已开启' : '已关闭' }}</span>
        </label>
      </div>

      <div
        v-if="isRemoteInsecureBackend"
        class="rounded-md border border-red-300 bg-red-50 px-3 py-2 text-xs text-red-900 leading-relaxed"
      >
        <p class="font-semibold">
          当前后端是非本机的明文 HTTP 地址（{{ backendBase }}）
        </p>
        <p class="mt-0.5">
          自动同步与批量“立即同步所选平台”已禁用。单平台手动同步仍可使用，但会把完整登录会话 Cookie（包含 HttpOnly 身份令牌）以明文发送到该地址，同一网络中的其他设备可能截获，仅建议在可信局域网内使用；每次操作都需单独确认。
        </p>
        <p v-if="autoSyncBlockedInsecure" class="mt-0.5 font-medium">
          自动同步开关仍为开启，但后台已暂停上传，直到后端改回本机地址或 HTTPS。
        </p>
      </div>
      <div
        v-else-if="isRemoteHttpsBackend"
        class="rounded-md border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900 leading-relaxed"
      >
        <p class="font-semibold">
          安全提示：当前后端不是本机地址（{{ backendOrigin }}）
        </p>
        <p class="mt-0.5">
          自动同步或手动同步会把所选站点的完整登录会话 Cookie（包含 HttpOnly 身份令牌）发送到该远端后端，请仅在完全信任该服务端时使用。自动同步只对确认过的地址生效，后端地址变更后需重新确认。
        </p>
        <div
          v-if="pendingRemoteConfirm || autoSyncNeedsReconfirm"
          class="mt-2 flex flex-wrap items-center gap-2 border-t border-amber-200 pt-2"
        >
          <span class="font-medium">
            {{ autoSyncNeedsReconfirm
              ? '后端地址已变更，自动同步已暂停。是否信任新地址并恢复自动同步？'
              : '请确认：信任该远端后端并允许自动发送登录态？' }}
          </span>
          <button class="btn-primary text-xs py-0.5 px-2" @click="confirmRemoteAutoSync">
            确认信任
          </button>
          <button v-if="pendingRemoteConfirm" class="btn-secondary text-xs py-0.5 px-2" @click="cancelRemoteAutoSync">
            取消
          </button>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-4 pt-1">
        <div class="flex items-center gap-2 text-xs">
          <span class="text-gray-600">同步周期：</span>
          <select
            v-model.number="settings.cookieSyncIntervalMinutes"
            class="input py-1 px-2 text-xs w-auto"
            :disabled="!autoSyncOn"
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
              :disabled="!autoSyncOn"
              @change="toggleAutoPlatform(p)"
            >
            <span>{{ PLATFORM_LABELS[p] }}</span>
          </label>
        </div>
      </div>

      <p class="text-xs text-gray-500">
        说明：默认只同步 B 站。YouTube 需要后端支持读取 YouTube Cookie 后才会生效；B 站与抖音下载器目前在后端启动时读取 Cookie，同步后需重启后端才会用上新登录态。
      </p>

      <div class="flex flex-wrap items-center gap-2 pt-1">
        <button
          class="btn-primary text-xs"
          :disabled="!autoSyncOn || syncingAll || selectedAutoPlatforms.length === 0 || isRemoteInsecureBackend"
          @click="syncAllNow"
        >
          {{ syncingAll ? '同步中…' : '立即同步所选平台' }}
        </button>
        <span v-if="autoSyncOn && selectedAutoPlatforms.length === 0" class="text-xs text-gray-500">
          当前未勾选任何平台，不会执行自动同步
        </span>
        <span v-if="syncAllError" class="text-xs text-red-600">
          {{ syncAllError }}
        </span>
      </div>
    </section>

    <section
      v-for="p in SUPPORTED_COOKIE_PLATFORMS"
      :key="p"
      class="section-card"
    >
      <div class="flex items-center justify-between gap-2">
        <div class="flex items-center gap-2">
          <h2 class="font-semibold">
            {{ PLATFORM_LABELS[p] }}
          </h2>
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
        <button
          class="btn-primary"
          :disabled="rows[p]?.busy"
          @click="syncFromBrowser(p)"
        >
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
      <div
        v-if="isRemoteInsecureBackend && pendingInsecureAction?.platform === p"
        class="rounded-md border border-red-300 bg-red-50 px-3 py-2 text-xs text-red-900 flex flex-wrap items-center gap-2"
      >
        <span class="font-medium">
          高风险确认：当前后端为非本机明文 HTTP（{{ pendingInsecureAction.base }}），确认以明文{{ pendingInsecureAction.kind === 'saveManual' ? '保存' : '同步' }} {{ PLATFORM_LABELS[p] }} 登录态 Cookie？
        </span>
        <button class="btn-primary text-xs py-0.5 px-2" @click="confirmInsecureManualAction">
          确认明文发送
        </button>
        <button class="btn-secondary text-xs py-0.5 px-2" @click="cancelInsecureManualAction">
          取消
        </button>
      </div>
    </section>
  </div>
</template>
