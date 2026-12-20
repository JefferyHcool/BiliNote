/**
 * 全局类型声明。
 *
 * 注意：本文件一旦出现顶层 import 就会变成「模块」，模块内的 declare 不再是全局的，
 * 所以下面所有声明都必须包在 `declare global` 里。
 */
import type { Browser } from 'webextension-polyfill'

declare global {
  const __DEV__: boolean
  /** Extension name, defined in packageJson.name */
  const __NAME__: string

  /**
   * `webextension-polyfill` 注入的全局 API 对象。
   *
   * @types/webextension-polyfill 是 `export = Browser` 的模块声明，**不提供全局**，
   * 所以 `src/background/*`、`src/logic/cookies.ts` 里裸写的 `browser.xxx` 一直报
   * TS2304 Cannot find name 'browser'（连带把回调参数都退化成隐式 any）。
   * 这里显式补一个全局常量，类型用该包的 Browser 接口。
   */
  const browser: Browser
}

// `*.vue` 的环境模块声明见 src/vue-shim.d.ts：
// 通配符环境模块声明不能放在模块文件里（本文件因 import Browser 而必须是模块）。

export {}
