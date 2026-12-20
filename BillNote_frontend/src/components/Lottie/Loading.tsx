import { FC } from 'react'
import Lottie from 'lottie-react'
import loadingJson from '@/assets/Lottie/loading.json'

/**
 * 调用方（MarkdownViewer）一直在传 className，但组件声明是裸 `FC`，
 * 不接受任何 props —— 传进来的 className 被静默丢弃，类型也报错。
 * 这里补上可选 className 并真正应用到外层容器。
 */
const Loading: FC<{ className?: string }> = ({ className }) => {
  return (
    <div className={['flex items-center justify-center', className].filter(Boolean).join(' ')}>
      <Lottie animationData={loadingJson} loop autoplay style={{ width: 150, height: 150 }} />
    </div>
  )
}

export default Loading
