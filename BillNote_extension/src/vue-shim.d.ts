/**
 * *.vue 的环境模块声明。
 *
 * 必须单独放在**非模块**的 .d.ts 里（不能有顶层 import/export）。
 * 通配符 `declare module '*.vue'` 属于环境模块声明，一旦所在文件变成模块，
 * TS 会把它当成「模块增强」，要求目标模块真实存在，于是所有 .vue 导入全部报
 * TS2307 —— global.d.ts 因为要 import Browser 类型而必须是模块，所以拆到这里。
 */
declare module '*.vue' {
  const component: any
  export default component
}
