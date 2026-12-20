import request from '@/utils/request.ts'

// opts.silent: 让本次请求失败时不弹全局红 toast（调用方自行 catch 处理，
// 比如 onboarding 撞名重试这种预期内失败）
interface CallOpts { silent?: boolean }
const cfg = (o?: CallOpts) => (o?.silent ? { suppressToast: true } : undefined)

// 会打外部厂商的接口（/models、/chat）：后端内部给上游 15s 超时，
// 前端沿用全局 10s 会稳定地比后端先断 —— 用户看到「请求失败」，后端其实成功了。
const UPSTREAM_TIMEOUT = { timeout: 60_000 }

/**
 * 后端 provider 记录（snake_case）。
 * 拦截器已解包，所以 request.get<T>() 的返回就是 T 本身，不是 AxiosResponse。
 */
export interface ProviderRecord {
  id: string
  name: string
  logo: string
  type: string
  api_key: string
  base_url: string
  enabled: number
}

/** 某个 provider 下已启用的模型 */
export interface EnabledModel {
  id: number
  provider_id: string
  model_name: string
  created_at?: string
}

export const getProviderList = async (opts?: CallOpts) => {
  return await request.get<ProviderRecord[]>('/get_all_providers', cfg(opts))
}
export const getProviderById = async <T = ProviderRecord>(id: string) => {
  return await request.get<T>(`/get_provider_by_id/${id}`)
}
export const updateProviderById = async (data: any, opts?: CallOpts) => {
  return await request.post('/update_provider', data, cfg(opts))
}

export const addProvider = async <T = ProviderRecord>(data: any, opts?: CallOpts) => {
  return await request.post<T>('/add_provider', data, cfg(opts))
}

export const testConnection = async (data: any, opts?: CallOpts) => {
  return await request.post('/connect_test', data, { ...UPSTREAM_TIMEOUT, ...cfg(opts) })
}

/**
 * 拉取某 provider 上游的模型列表。
 * 拦截器已解包：返回的是后端业务 data 本身。
 */
export const fetchModels = async (providerId: string) => {
  return await request.get<{ models: any }>('/model_list/' + providerId, UPSTREAM_TIMEOUT)
}

export const fetchEnableModelById = async (id: string) => {
  return await request.get<EnabledModel[]>('/model_enable/' + id, UPSTREAM_TIMEOUT)
}

export async function addModel(
  data: { provider_id: string; model_name: string },
  opts?: CallOpts,
) {
  return request.post('/models', data, cfg(opts))
}

export const fetchEnableModels = async () => {
  return await request.get<EnabledModel[]>('/model_list')
}

export const deleteModelById = async (modelId: number) => {
  // 删除是副作用操作，必须走 DELETE（历史上是 GET /models/delete/{id}，
  // 浏览器预取 / 爬虫 / <img src> 都能意外触发删除）
  return await request.delete(`/models/${modelId}`)
}
