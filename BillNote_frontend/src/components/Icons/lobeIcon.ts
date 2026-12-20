import type { ComponentType, SVGProps } from 'react'
import * as Icons from '@lobehub/icons'

/**
 * @lobehub/icons 的 `Icons[name]` 索引类型问题。
 *
 * 该包的命名导出里混着非组件成员：`useFillId` / `useFillIds`（hook）、
 * `toc`（IconToc[] 数组）等。`Icons[name as keyof typeof Icons]` 的结果类型因此
 * 是一个巨大的联合类型，TS 无法把它当 JSX 组件用 —— 报 TS2604 / TS2786。
 *
 * 运行时其实是对的：图标名（OpenAI、DeepSeek…）命中的都是 CompoundedIcon，
 * 而 CompoundedIcon 本身是可调用组件，同时挂着 Avatar/Combine/Text 等变体。
 *
 * 这里做一次性收窄：先过滤掉已知的非组件导出，再断言成「组件 + 可选变体」。
 */

/** 图标变体名（CompoundedIcon 上挂的子组件） */
export type IconVariant = 'Color' | 'Text' | 'Outlined' | 'Glyph'

type IconComponent = ComponentType<SVGProps<SVGSVGElement> & { size?: number }>

/** CompoundedIcon：本身可渲染，另有若干变体子组件 */
export type LobeIcon = IconComponent & Partial<Record<IconVariant, IconComponent>>

/** 明确不是组件的导出，必须排除在图标查找之外 */
const NON_ICON_EXPORTS = new Set(['useFillId', 'useFillIds', 'toc', 'default'])

/**
 * 按名称取图标组件；未匹配到返回 undefined（调用方自行渲染占位）。
 * name 来自后端配置，是运行时任意字符串，所以这里必须做存在性校验。
 */
export function getLobeIcon(name: string | undefined | null): LobeIcon | undefined {
  if (!name || NON_ICON_EXPORTS.has(name)) return undefined
  const candidate = (Icons as unknown as Record<string, unknown>)[name]
  // 组件都是函数（或带 $$typeof 的对象）；数组/普通对象直接排除
  if (typeof candidate !== 'function' && typeof candidate !== 'object') return undefined
  if (Array.isArray(candidate)) return undefined
  return candidate as LobeIcon | undefined
}

/**
 * 取某个变体子组件；该图标没有此变体时返回 undefined（调用方回退到主组件）。
 */
export function getLobeIconVariant(
  icon: LobeIcon,
  style: IconVariant,
): IconComponent | undefined {
  const variant = icon[style]
  return typeof variant === 'function' ? variant : undefined
}
