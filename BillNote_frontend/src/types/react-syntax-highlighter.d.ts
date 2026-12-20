/**
 * react-syntax-highlighter 没有自带类型，DefinitelyTyped 上也没有匹配的 @types 包
 * （它只有 v15 的老版本，与当前安装的版本不兼容）。
 *
 * 这里只声明本项目实际用到的最小表面，避免整包退化成 any。
 * 若后续安装了官方 @types 包，删掉本文件即可。
 */
declare module 'react-syntax-highlighter' {
  import type { ComponentType, ReactNode } from 'react'

  export interface SyntaxHighlighterProps {
    language?: string
    style?: unknown
    PreTag?: ComponentType<any> | keyof JSX.IntrinsicElements
    CodeTag?: ComponentType<any> | keyof JSX.IntrinsicElements
    showLineNumbers?: boolean
    startingLineNumber?: number
    lineNumberStyle?: Record<string, unknown> | ((lineNumber: number) => Record<string, unknown>)
    wrapLongLines?: boolean
    customStyle?: Record<string, unknown>
    codeTagProps?: Record<string, unknown>
    children?: ReactNode
    [key: string]: unknown
  }

  export const Prism: ComponentType<SyntaxHighlighterProps>
  export const Light: ComponentType<SyntaxHighlighterProps>
  export const PrismLight: ComponentType<SyntaxHighlighterProps>

  export default Prism
}

declare module 'react-syntax-highlighter/dist/esm/styles/prism' {
  /** 样式表是 { [tokenName]: { [cssProp]: value } } 结构 */
  const styles: Record<string, Record<string, unknown>>
  export default styles

  export const atomDark: Record<string, Record<string, unknown>>
  export const oneDark: Record<string, Record<string, unknown>>
  export const prism: Record<string, Record<string, unknown>>
  export const tomorrow: Record<string, Record<string, unknown>>
}
