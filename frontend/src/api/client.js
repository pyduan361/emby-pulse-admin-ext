/**
 * 统一请求封装：同源 session cookie 鉴权，JSON 读写。
 * - 401 时派发 ep:unauthorized 事件，由应用层统一跳登录页
 * - 非 2xx 抛 ApiError（带 status / payload）
 */
export class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.payload = payload
  }
}

function buildQuery(params) {
  if (!params) return ''
  const sp = new URLSearchParams()
  Object.keys(params).forEach((k) => {
    const v = params[k]
    if (v === undefined || v === null || v === '') return
    sp.set(k, String(v))
  })
  const s = sp.toString()
  return s ? '?' + s : ''
}

export async function request(path, opts = {}) {
  const { method = 'GET', body, params, signal, skipAuthEvent = false } = opts

  const headers = { Accept: 'application/json' }
  const init = { method, credentials: 'same-origin', cache: 'no-store', headers }
  if (signal) init.signal = signal
  if (body !== undefined && body !== null) {
    if (typeof FormData !== 'undefined' && body instanceof FormData) {
      init.body = body
    } else {
      headers['Content-Type'] = 'application/json'
      init.body = JSON.stringify(body)
    }
  }

  let res
  try {
    res = await fetch(path + buildQuery(params), init)
  } catch (e) {
    if (e && e.name === 'AbortError') throw e
    throw new ApiError('网络异常，请检查网络后重试', 0)
  }

  const ct = res.headers.get('content-type') || ''
  let data = null
  try {
    if (ct.includes('application/json')) data = await res.json()
    else data = await res.text()
  } catch (e) {
    data = null
  }

  if (res.status === 401) {
    if (!skipAuthEvent && typeof window !== 'undefined') {
      window.dispatchEvent(new CustomEvent('ep:unauthorized'))
    }
    const msg = (data && data.message) || '登录已过期，请重新登录'
    throw new ApiError(msg, 401, data)
  }
  if (!res.ok) {
    const msg = (data && (data.message || data.detail)) || `请求失败（${res.status}）`
    throw new ApiError(msg, res.status, data)
  }
  return data
}

export const api = {
  get: (path, opts) => request(path, { ...opts, method: 'GET' }),
  post: (path, body, opts) => request(path, { ...opts, method: 'POST', body }),
  del: (path, opts) => request(path, { ...opts, method: 'DELETE' })
}
