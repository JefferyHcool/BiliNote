import { loadCSS, loadJS } from 'markmap-common'
import { Transformer } from 'markmap-lib'
import * as markmap from 'markmap-view'

export const transformer = new Transformer()
// getAssets() 的返回值在类型上可能是 undefined（无第三方资源时），必须兜底成空数组，
// 否则 loadCSS/loadJS 收到 undefined 会直接抛错
const { scripts = [], styles = [] } = transformer.getAssets() ?? {}
loadCSS(styles)
loadJS(scripts, { getMarkmap: () => markmap })
