/// <reference types="vite/client" />

declare const __APP_VERSION__: string

/**
 * 补回 React 19 移除的全局 JSX 命名空间。
 *
 * 背景：@types/react@19 把 `JSX` 从全局命名空间挪进了 `React.JSX`。
 * 但项目里还有依赖按 React 17/18 的写法直接用全局 `JSX.IntrinsicElements`：
 *   - react-markdown@8 的 lib/complex-types.ts
 * 它的 .d.ts 引用 './complex-types.js'，在 moduleResolution: bundler 下
 * 会解析到同名 .ts 源文件，而 skipLibCheck 只跳过 .d.ts，所以这些错误
 * 逃过了 skipLibCheck，落到 tsc 报告里（TS2503 × 2 + TS2344）。
 *
 * 这里用最小声明补齐，让旧依赖继续工作，不改动 node_modules。
 * 等 react-markdown 升级到支持 React 19 的版本后可以删掉本段。
 *
 * 声明必须放在非模块文件里（本文件没有 import/export），否则会退化成
 * 模块增强而失效。
 */
declare namespace JSX {
  /**
   * 全部成员直接继承 @types/react@19 的 React.JSX。
   *
   * 关键在 IntrinsicElements：react-markdown 写的是
   *   [TagName in keyof JSX.IntrinsicElements]: ComponentPropsWithoutRef<TagName> ...
   * 而 ComponentPropsWithoutRef 的约束是
   *   ElementType<any, keyof React.JSX.IntrinsicElements>
   * 即 TagName 必须是 React 真实标签名（'div' | 'span' | ...）。
   * 若这里用 `[tagName: string]: any` 宽索引签名，keyof 会变成 string | number，
   * 超出约束 → TS2344。继承 React.JSX.IntrinsicElements 可让两者完全一致。
   */
  type ElementType = React.JSX.ElementType
  type Element = React.JSX.Element
  type ElementClass = React.JSX.ElementClass

  interface ElementAttributesProperty extends React.JSX.ElementAttributesProperty {}
  interface ElementChildrenAttribute extends React.JSX.ElementChildrenAttribute {}
  interface IntrinsicAttributes extends React.JSX.IntrinsicAttributes {}
  interface IntrinsicClassAttributes<T> extends React.JSX.IntrinsicClassAttributes<T> {}
  interface IntrinsicElements extends React.JSX.IntrinsicElements {}
}
