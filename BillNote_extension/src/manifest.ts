import fs from 'fs-extra'
import type { Manifest } from 'webextension-polyfill'
import type PkgType from '../package.json'
import { isDev, isFirefox, port, r } from '../scripts/utils'

// 内容脚本注入范围：只覆盖 BiliNote 真正支持的视频平台。
//
// 历史实现是 '*://*/*' —— 在**每个**站点都注入 UI 脚本。收窄到平台白名单后，
// 用户浏览无关网站时扩展完全不在场。
// 域名清单与 backend/app/validators/video_url_validator.py 的 PLATFORM_HOSTS 保持一致，
// 新增平台时两边一起改。
const CONTENT_SCRIPT_HOSTS = [
  // bilibili
  '*://*.bilibili.com/*',
  '*://b23.tv/*',
  // youtube
  '*://*.youtube.com/*',
  '*://youtu.be/*',
  '*://*.youtube-nocookie.com/*',
  // douyin / tiktok
  '*://*.douyin.com/*',
  '*://*.iesdouyin.com/*',
  '*://*.tiktok.com/*',
  // kuaishou
  '*://*.kuaishou.com/*',
  '*://*.gifshow.com/*',
  '*://*.chenzhongtech.com/*',
]

// 后台脚本 / 侧边栏需要跨域访问用户自己配置的后端地址（localhost:8483、
// 自建域名等），这部分无法预先枚举，默认保持全站点权限。
//
// 只用本机后端的话，可以在构建时用 EXTENSION_BACKEND_HOSTS 收窄，例如：
//   EXTENSION_BACKEND_HOSTS='http://localhost:8483/*,http://127.0.0.1:8483/*'
// 收窄后 host_permissions 仍然会带上 CONTENT_SCRIPT_HOSTS（cookies API 必需），
// 所以平台 Cookie 同步不受影响，只是扩展不能再访问其他任意站点了。
const API_HOSTS = (process.env.EXTENSION_BACKEND_HOSTS || '*://*/*')
  .split(',')
  .map(s => s.trim())
  .filter(Boolean)

export async function getManifest() {
  const pkg = await fs.readJSON(r('package.json')) as typeof PkgType

  // update this file to update this manifest.json
  // can also be conditional based on your need
  const manifest: Manifest.WebExtensionManifest = {
    manifest_version: 3,
    name: pkg.displayName || pkg.name,
    version: pkg.version,
    description: pkg.description,
    action: {
      default_icon: 'assets/icon-512.png',
      default_popup: 'dist/popup/index.html',
    },
    options_ui: {
      page: 'dist/options/index.html',
      open_in_tab: true,
    },
    background: isFirefox
      ? {
          scripts: ['dist/background/index.mjs'],
          type: 'module',
        }
      : {
          service_worker: 'dist/background/index.mjs',
        },
    icons: {
      16: 'assets/icon-512.png',
      48: 'assets/icon-512.png',
      128: 'assets/icon-512.png',
    },
    permissions: [
      'tabs',
      'storage',
      'activeTab',
      'sidePanel',
      'contextMenus',
      // 用于把登录态同步给后端下载器。cookies API 受 host_permissions 约束：
      // browser.cookies.getAll({domain}) 必须对目标域有 host 权限才能读到，
      // 所以 host_permissions 里必须包含 CONTENT_SCRIPT_HOSTS 的平台域名，
      // 否则「从浏览器同步 Cookie」会静默返回空。
      'cookies',
    ],
    // = 平台域名（cookies API 必需）+ 后端地址（可被 EXTENSION_BACKEND_HOSTS 收窄）
    host_permissions: [...CONTENT_SCRIPT_HOSTS, ...API_HOSTS],
    content_scripts: [
      {
        matches: CONTENT_SCRIPT_HOSTS,
        js: [
          'dist/contentScripts/index.global.js',
        ],
      },
    ],
    web_accessible_resources: [
      {
        resources: ['dist/contentScripts/style.css'],
        matches: CONTENT_SCRIPT_HOSTS,
      },
    ],
    content_security_policy: {
      extension_pages: isDev
        // this is required on dev for Vite script to load
        ? `script-src \'self\' http://localhost:${port}; object-src \'self\'`
        : 'script-src \'self\'; object-src \'self\'',
    },
  }

  // add sidepanel
  if (isFirefox) {
    manifest.sidebar_action = {
      default_panel: 'dist/sidepanel/index.html',
    }
  }
  else {
    // the sidebar_action does not work for chromium based
    (manifest as any).side_panel = {
      default_path: 'dist/sidepanel/index.html',
    }
  }

  // FIXME: not work in MV3
  if (isDev && false) {
    // for content script, as browsers will cache them for each reload,
    // we use a background script to always inject the latest version
    // see src/background/contentScriptHMR.ts
    delete manifest.content_scripts
    manifest.permissions?.push('webNavigation')
  }

  return manifest
}
