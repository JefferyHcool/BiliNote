import CustomLogo from '@/assets/customAI.png'
import { getLobeIcon, getLobeIconVariant, type IconVariant } from '@/components/Icons/lobeIcon'

interface AILogoProps {
  name: string // 图标名称（区分大小写！如 OpenAI、DeepSeek）
  style?: IconVariant
  size?: number
}

const AILogo = ({ name, style = 'Color', size = 24 }: AILogoProps) => {
  // 用 getLobeIcon 收窄：直接 Icons[name as keyof typeof Icons] 会命中
  // useFillId / toc 等非组件导出，类型上是巨大联合，无法当 JSX 组件用
  const Icon = getLobeIcon(name)
  if (!Icon) {
    if (name && name !== 'custom') {
      console.warn(`AILogo: 未匹配到图标，使用自定义占位: ${name}`)
    }
    return (
      <span style={{ fontSize: size }}>
        <img src={CustomLogo} alt="CustomLogo" style={{ width: size, height: size }} />
      </span>
    )
  }

  const Variant = getLobeIconVariant(Icon, style)
  if (!Variant) {
    return <Icon size={size} />
  }

  return <Variant size={size} />
}

export default AILogo
