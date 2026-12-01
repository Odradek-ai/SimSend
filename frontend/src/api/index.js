import axios from 'axios'

// Where API calls go. The studio is served under a base path
// (/app/feedback/), so '/api/x' is requested as '/app/feedback/api/x': same
// origin, through the reverse proxy or the Vite dev proxy. Read at call time.
export const apiBase = () =>
  import.meta.env.VITE_API_BASE_URL || (import.meta.env.BASE_URL || '/').replace(/\/$/, '')

// Create axios instance
const service = axios.create({
  baseURL: apiBase(),
  timeout: 300000, // 5-minute timeout (ontology generation may take a long time)
  headers: {
    'Content-Type': 'application/json',
    // The backend rejects mutating requests without this header. A custom
    // header forces a CORS preflight, so other websites can't forge requests.
    'X-SimSend-Client': '1'
  }
})

// platform.js registers a handler here for cap errors (it imports this file,
// so the dependency points one way only).
let capHandler = null
export const setCapHandler = (fn) => { capHandler = fn }

/**
 * Error raised for any failed API call. Carries the HTTP status (if any) and
 * the backend's error payload so callers can show the real message.
 */
export class ApiError extends Error {
  constructor(message, { status = null, data = null, code = null, config = null } = {}) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.data = data
    this.code = code
    this.config = config
  }
}

// Response interceptor
service.interceptors.response.use(
  response => {
    const res = response.data

    // Business-level failure reported with HTTP 200
    if (res && res.success === false) {
      const message = res.error || res.message || 'Request failed'
      console.error('API Error:', message)
      return Promise.reject(new ApiError(message, {
        status: response.status,
        data: res,
        config: response.config
      }))
    }

    return res
  },
  error => {
    const status = error.response?.status ?? null
    const data = error.response?.data ?? null
    let message = (data && (data.error || data.message)) || error.message || 'Request failed'

    if (error.code === 'ECONNABORTED') {
      message = 'Request timed out'
    } else if (!error.response && error.code !== 'ERR_CANCELED') {
      message = 'Network error - please check your connection'
    }

    console.error('Response error:', message)
    const apiError = new ApiError(message, {
      status,
      data,
      code: error.code ?? null,
      config: error.config ?? null
    })
    if (capHandler) capHandler(apiError)
    return Promise.reject(apiError)
  }
)

const RETRYABLE_STATUSES = new Set([502, 503, 504])

/**
 * Whether a failed request is safe and worthwhile to retry: only idempotent
 * GETs, and only on network failures or gateway errors. Timeouts are never
 * retried (the server may still be working), nor are business errors or 500s.
 */
export const isRetryable = (error) => {
  const method = (error?.config?.method || '').toLowerCase()
  if (method !== 'get') return false
  if (error.code === 'ECONNABORTED' || error.code === 'ERR_CANCELED') return false
  if (error.status == null) return true // network error, no response
  return RETRYABLE_STATUSES.has(error.status)
}

// Request function with retry (GET only; see isRetryable)
export const requestWithRetry = async (requestFn, maxRetries = 3, delay = 1000) => {
  for (let i = 0; i < maxRetries; i++) {
    try {
      return await requestFn()
    } catch (error) {
      if (i === maxRetries - 1 || !isRetryable(error)) throw error

      console.warn(`Request failed, retrying (${i + 1}/${maxRetries})...`)
      await new Promise(resolve => setTimeout(resolve, delay * Math.pow(2, i)))
    }
  }
}

export default service
