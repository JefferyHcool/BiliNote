import axios, { AxiosInstance, AxiosRequestConfig, AxiosResponse } from 'axios';
import toast from 'react-hot-toast'

// 统一响应类型
export interface IResponse<T = any> {
  code: number;
  msg: string;
  data: T;
}

// 允许调用方在 axios 配置里带 suppressToast: true，让拦截器对【预期内的失败】
// 不弹全局红 toast（例如 onboarding 撞名重试、轮询健康检查）。业务代码自己 catch 处理。
declare module 'axios' {
  export interface AxiosRequestConfig {
    suppressToast?: boolean
  }
}

/**
 * 响应拦截器会把后端信封 `{code,msg,data}` 解包，只把 `data` 交给调用方；
 * 业务失败则 reject 出整个信封。
 *
 * 但 `axios.create()` 的返回类型是 `AxiosInstance`，其 get/post/... 一律声明为
 * `Promise<AxiosResponse>` —— 与拦截器的实际行为不符，会直接埋坑：
 * `res.status` 会被推断成 **HTTP 状态码 number** 而不是任务状态字符串，
 * 于是 `res.status === 'SUCCESS'` 在 TS 眼里是「number 与 string 无交集」，
 * 真写错了也编译通过（useTaskPolling / services/note.ts 里就是这么错的）。
 *
 * 这里按拦截器的真实行为重新声明各方法返回类型。默认泛型用 any，
 * 保证既有调用点行为不变，只是去掉了那层错误的 AxiosResponse 外壳。
 */
export interface RequestInstance extends Omit<AxiosInstance, 'get' | 'post' | 'put' | 'patch' | 'delete'> {
  get<T = any>(url: string, config?: AxiosRequestConfig): Promise<T>
  post<T = any>(url: string, data?: any, config?: AxiosRequestConfig): Promise<T>
  put<T = any>(url: string, data?: any, config?: AxiosRequestConfig): Promise<T>
  patch<T = any>(url: string, data?: any, config?: AxiosRequestConfig): Promise<T>
  delete<T = any>(url: string, config?: AxiosRequestConfig): Promise<T>
}

const baseURL = import.meta.env.VITE_API_BASE_URL;

// 创建实例
const request = axios.create({
  baseURL: baseURL || '/api',
  timeout: 10000,
}) as unknown as RequestInstance;

// 请求拦截器：后端配置了 BACKEND_TOKEN 时带上访问令牌
// 令牌来源优先级：localStorage（用户自填）> 构建期变量 VITE_BACKEND_TOKEN
request.interceptors.request.use((config) => {
  const token =
    (typeof localStorage !== 'undefined' && localStorage.getItem('bilinote_backend_token')) ||
    import.meta.env.VITE_BACKEND_TOKEN
  if (token) {
    const headers: any = config.headers ?? {}
    if (typeof headers.set === 'function')
      headers.set('X-Bili-Token', token)
    else
      headers['X-Bili-Token'] = token
    config.headers = headers
  }
  return config
})

// 响应拦截器
request.interceptors.response.use(
  (response: AxiosResponse<IResponse>) => {
    const res = response.data;
    if (res.code === 0) {
      // 业务成功，可以根据需要显示成功消息，或者不显示（如果操作本身就是可见的）
      // showMessage('success', res.msg || '操作成功'); // 如果需要显示成功消息
      return res.data; // 返回data部分，简化后续业务代码
    } else {
      // 业务错误，统一显示后端返回的错误消息（除非调用方显式 suppressToast）
      if (!response.config?.suppressToast) {
        toast.error(res.msg || '操作失败，请稍后再试');
      }
      return Promise.reject(res); // 拒绝Promise，让业务代码可以捕获并处理
    }
  },
  (error) => {
    const suppress = error?.config?.suppressToast === true
    // 网络/服务器错误
    const res = error?.response?.data as IResponse | undefined;
    if (res) {
      // 如果后端有返回错误信息，则显示后端信息
      if (!suppress) toast.error(res.msg || '服务器错误，请稍后再试');
      return Promise.reject(res);
    } else {
      // 没有响应数据（如网络中断），显示通用网络错误
      if (!suppress) toast.error('请求失败，请检查网络连接或稍后再试')
      return Promise.reject({
        code: -1,
        msg: '请求失败，请检查网络连接',
        data: null
      } as IResponse);
    }
  }
);

export default request
