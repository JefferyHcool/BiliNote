import { create } from 'zustand'
import { IProvider } from '@/types'
import {
  addProvider,
  getProviderById,
  getProviderList,
  updateProviderById,
  type ProviderRecord,
} from '@/services/model.ts'

/** 后端 snake_case 记录 → 前端 camelCase 视图对象 */
const toProvider = (item: ProviderRecord): IProvider => ({
  id: item.id,
  name: item.name,
  logo: item.logo,
  apiKey: item.api_key,
  baseUrl: item.base_url,
  type: item.type,
  enabled: item.enabled,
})

interface ProviderStore {
  provider: IProvider[]
  setProvider: (provider: IProvider) => void
  setAllProviders: (providers: IProvider[]) => void
  /**
   * 按 id 取单个供应商。
   * 历史声明是 (id: number)，但 IProvider.id 是 string（后端返回 UUID）——
   * 调用方传字符串进来，`p.id === id` 永远为 false，取不到任何东西。
   */
  getProviderById: (id: string) => IProvider | undefined
  getProviderList: () => IProvider[]
  fetchProviderList: () => Promise<void>
  /**
   * 返回该供应商的表单值（后端 snake_case 已转成 camelCase）。
   * 历史声明是 Promise<void>，但实现一直在 return 对象 —— 于是调用方
   * `const data = await loadProviderById(id)` 拿到的是 void，
   * `data.type` 直接类型报错。声明必须与实现一致。
   */
  loadProviderById: (id: string) => Promise<IProvider>
  /** 新增成功时返回后端生成的记录（含 id），失败返回 null */
  addNewProvider: (provider: Partial<IProvider>) => Promise<IProvider | null>
  updateProvider: (provider: Partial<IProvider> & { id: string }) => Promise<void>
}

export const useProviderStore = create<ProviderStore>((set, get) => ({
  provider: [],

  // 添加或更新一个 provider
  setProvider: newProvider =>
    set(state => {
      const exists = state.provider.find(p => p.id === newProvider.id)
      if (exists) {
        return {
          provider: state.provider.map(p => (p.id === newProvider.id ? newProvider : p)),
        }
      } else {
        return { provider: [...state.provider, newProvider] }
      }
    }),

  // 设置整个 provider 列表
  setAllProviders: providers => set({ provider: providers }),
  loadProviderById: async (id: string) => {
    // 拦截器已解包：返回的就是业务 data（ProviderRecord，字段是 snake_case）
    return toProvider(await getProviderById<ProviderRecord>(id))
  },
  addNewProvider: async (provider: Partial<IProvider>) => {
    const payload = {
      ...provider,
      api_key: provider.apiKey,
      base_url: provider.baseUrl,
    }
    try {
      // 后端 POST /add_provider 的 data 就是新生成的 id 字符串
      // （ProviderService.add_provider → insert_provider → return id），
      // 不是完整记录。历史实现按 res.data.data 当对象读，字段全是 undefined。
      const newId = await addProvider<string>(payload)
      await get().fetchProviderList()
      if (!newId) return null
      // 列表已刷新，从 store 里取完整记录返回，调用方需要它做后续跳转
      return get().provider.find(p => p.id === newId) ?? null
    } catch (error) {
      console.error('Error adding provider:', error)
      return null
    }
  },
  // 按 id 获取单个 provider
  getProviderById: id => get().provider.find(p => p.id === id),
  updateProvider: async (provider: Partial<IProvider> & { id: string }) => {
    try {
      const existing = get().provider.find(p => p.id === provider.id)
      const merged = { ...existing, ...provider }

      const data = {
        ...merged,
        api_key: merged.apiKey,
        base_url: merged.baseUrl,
      }
      // 拦截器已解包：成功时直接返回 data 部分
      await updateProviderById(data)
      await get().fetchProviderList()
    } catch (error) {
      console.error('Error updating provider:', error)
    }
  },
  getProviderList: () => get().provider,
  fetchProviderList: async () => {
    try {
      const res = await getProviderList()
      set({ provider: res.map(toProvider) })
    } catch (error) {
      console.error('Error fetching provider list:', error)
    }
  },
}))
