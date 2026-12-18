import { useCallback, useMemo } from 'react'
import { DEFAULT_SIDECAR_PORT, useChatStore } from '../store/chatStore'

let cachedCsrfToken = null
let lastAuthRedirect = 0

function handleUnauthorizedRedirect() {
  if (typeof window === 'undefined') return
  const currentPath = window.location.pathname
  // Never reload if already on root — that triggers an infinite reload loop!
  if (currentPath === '/' || currentPath === '') return
  const now = Date.now()
  if (now - lastAuthRedirect > 15000) {
    lastAuthRedirect = now
    window.location.href = '/'
  }
}

export async function fetchCsrfToken(baseUrl) {
  try {
    if (!window.__CHANAKYA_TRADE_WEB__ && window.electronAPI?.sidecarRequest) {
      const res = await window.electronAPI.sidecarRequest({ endpoint: '/api/csrf-token' })
      cachedCsrfToken = res.ok ? (res.data?.csrf_token || null) : null
      return cachedCsrfToken
    }
    const fetchOpts = window.__CHANAKYA_TRADE_WEB__ ? { credentials: 'include' } : {}
    const res = await fetch(`${baseUrl}/api/csrf-token`, { ...fetchOpts })
    if (res.ok) {
      const data = await res.json()
      cachedCsrfToken = data.csrf_token || null
      return cachedCsrfToken
    }
  } catch {}
  return null
}

export function getCachedCsrfToken() {
  return cachedCsrfToken
}

export function resolveSidecarBaseUrl(port = null) {
  if (typeof window !== 'undefined') {
    if (window.__CHANAKYA_TRADE_WEB__ && window.location.port !== '5173') {
      return window.location.origin
    }
    if (port) return `http://127.0.0.1:${port}`
    try {
      const savedPort = localStorage.getItem('chanakya_sidecar_port')
      if (savedPort) return `http://127.0.0.1:${savedPort}`
    } catch {}
  }
  return `http://127.0.0.1:${DEFAULT_SIDECAR_PORT}`
}

const LONG_ENDPOINT_TIMEOUTS_MS = [
  ['/skills/funnel', 90000],
  ['/skills/deep_analyze', 90000],
  ['/skills/top_conviction', 90000],
  ['/skills/persona/council', 90000],
  ['/skills/inflection_scan', 90000],
  ['/skills/walkforward', 60000],
  ['/skills/backtest', 60000],
  ['/skills/chat', 60000],
  ['/skills/persona/analyze', 60000],
  ['/skills/debate_snapshot', 60000],
  ['/skills/morning_brief', 45000],
  ['/skills/big_move', 45000],
  ['/skills/strategy', 45000],
  ['/skills/whatif', 45000],
  ['/skills/scan', 45000],
  ['/skills/rrg', 45000],
  ['/skills/macro', 45000],
  ['/skills/earnings', 45000],
  ['/skills/options/defined_risk_spreads', 45000],
  ['/skills/tax/harvesting', 45000],
  ['/skills/drift', 45000],
]

export function resolveDefaultTimeoutMs(endpoint = '') {
  const path = String(endpoint || '').split('?')[0]
  for (const [prefix, ms] of LONG_ENDPOINT_TIMEOUTS_MS) {
    if (path === prefix || path.startsWith(`${prefix}/`)) {
      return ms
    }
  }
  return 15000
}

/**
 * Create a combined AbortSignal enforcing `timeoutMs` even when an external
 * `options.signal` is passed (previously bypassed by `if (!localSignal)`).
 */
function createBoundedSignal(externalSignal, timeoutMs = 15000) {
  const controller = new AbortController()
  const ms = Math.max(100, Number(timeoutMs) || 15000)
  let timedOut = false

  const timer = setTimeout(() => {
    timedOut = true
    controller.abort(new Error(`Request timeout after ${ms}ms`))
  }, ms)

  const onExternalAbort = () => {
    controller.abort(externalSignal?.reason || new Error('Aborted'))
  }

  if (externalSignal) {
    if (externalSignal.aborted) {
      clearTimeout(timer)
      controller.abort(externalSignal.reason || new Error('Aborted'))
    } else {
      externalSignal.addEventListener('abort', onExternalAbort, { once: true })
    }
  }

  return {
    signal: controller.signal,
    didTimeout: () => timedOut,
    cleanup: () => {
      clearTimeout(timer)
      if (externalSignal) {
        try {
          externalSignal.removeEventListener('abort', onExternalAbort)
        } catch {}
      }
    },
  }
}

function raceIpcWithSignal(promise, signal) {
  if (!signal) return promise
  if (signal.aborted) {
    const err = new Error(signal.reason?.message || 'Aborted')
    err.name = signal.reason?.name || 'AbortError'
    return Promise.reject(err)
  }
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      const err = new Error(signal.reason?.message || 'Aborted')
      err.name = signal.reason?.name || 'AbortError'
      reject(err)
    }
    signal.addEventListener('abort', onAbort, { once: true })
    Promise.resolve(promise).then(
      (val) => {
        signal.removeEventListener('abort', onAbort)
        resolve(val)
      },
      (err) => {
        signal.removeEventListener('abort', onAbort)
        reject(err)
      }
    )
  })
}

export function useAPI() {
  const port = useChatStore((s) => s.port)

  // Web mode: use same origin (no port needed)
  // Electron mode: use port from IPC with fallback to default 8765
  const base = resolveSidecarBaseUrl(port)

  // In web mode, include credentials (cookies) with every request
  const fetchOpts = useMemo(() => (window.__CHANAKYA_TRADE_WEB__ ? { credentials: 'include' } : {}), [])
  const useSidecarIpc = !window.__CHANAKYA_TRADE_WEB__ && Boolean(window.electronAPI?.sidecarRequest)

  const call = useCallback(async (endpoint, body = {}, options = {}) => {
    if (!base) throw new Error('API not ready — sidecar is still starting')

    const method = (options.method || 'POST').toUpperCase()
    const isMutation = ['POST', 'PUT', 'DELETE', 'PATCH'].includes(method)

    if (isMutation && !cachedCsrfToken) {
      await fetchCsrfToken(base)
    }

    const headers = {
      'Content-Type': 'application/json',
      ...(cachedCsrfToken ? { 'X-CSRF-Token': cachedCsrfToken } : {}),
      ...(options.headers || {}),
    }

    const timeoutMs = options.timeoutMs || resolveDefaultTimeoutMs(endpoint)
    const bounded = createBoundedSignal(options.signal, timeoutMs)

    if (useSidecarIpc) {
      try {
        const response = await raceIpcWithSignal(
          window.electronAPI.sidecarRequest({
            endpoint,
            method,
            headers,
            body: options.body !== undefined ? options.body : body,
            timeoutMs,
          }),
          bounded.signal
        )
        bounded.cleanup()
        if (!response.ok) throw new Error(`API ${response.status}: ${JSON.stringify(response.data)}`)
        return response.data
      } catch (ipcErr) {
        if (!ipcErr.message?.includes('API is not ready')) {
          bounded.cleanup()
          if (bounded.didTimeout()) {
            const timeoutErr = new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`)
            timeoutErr.name = 'TimeoutError'
            throw timeoutErr
          }
          throw ipcErr
        }
      }
    }

    let res
    try {
      const hasBody = !['GET', 'HEAD'].includes(method)
      const { timeoutMs: _ignoredTimeout, signal: _ignoredSignal, ...restOptions } = options
      const fetchPayload = {
        method,
        headers,
        ...fetchOpts,
        ...restOptions,
        signal: bounded.signal,
      }
      if (hasBody) {
        fetchPayload.body = options.body !== undefined ? options.body : JSON.stringify(body)
      } else {
        delete fetchPayload.body
      }

      res = await fetch(`${base}${endpoint}`, fetchPayload)

      // If 403 on mutation in web mode, try refreshing the CSRF token once and retry
      if (res.status === 403 && isMutation) {
        const freshToken = await fetchCsrfToken(base)
        if (freshToken && freshToken !== headers['X-CSRF-Token']) {
          const retryPayload = {
            ...fetchPayload,
            headers: {
              ...headers,
              'X-CSRF-Token': freshToken,
            },
          }
          res = await fetch(`${base}${endpoint}`, retryPayload)
        }
      }
    } catch (fetchErr) {
      if (bounded.didTimeout()) {
        const timeoutErr = new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`)
        timeoutErr.name = 'TimeoutError'
        throw timeoutErr
      }
      throw fetchErr
    } finally {
      bounded.cleanup()
    }

    if (!res.ok) {
      if (res.status === 401 && window.__CHANAKYA_TRADE_WEB__) {
        handleUnauthorizedRedirect()
        return
      }
      const err = await res.text()
      throw new Error(`API ${res.status}: ${err}`)
    }
    return res.json()
  }, [base, useSidecarIpc, fetchOpts])

  const get = useCallback(async (endpoint, options = {}) => {
    if (!base) throw new Error('API not ready')
    const timeoutMs = options.timeoutMs || resolveDefaultTimeoutMs(endpoint)
    const bounded = createBoundedSignal(options.signal, timeoutMs)

    if (useSidecarIpc) {
      try {
        const response = await raceIpcWithSignal(
          window.electronAPI.sidecarRequest({
            endpoint,
            method: 'GET',
            headers: options.headers,
            timeoutMs,
          }),
          bounded.signal
        )
        bounded.cleanup()
        if (!response.ok) throw new Error(`API ${response.status}: ${JSON.stringify(response.data)}`)
        return response.data
      } catch (ipcErr) {
        if (!ipcErr.message?.includes('API is not ready')) {
          bounded.cleanup()
          if (bounded.didTimeout()) {
            const timeoutErr = new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`)
            timeoutErr.name = 'TimeoutError'
            throw timeoutErr
          }
          throw ipcErr
        }
      }
    }

    let res
    try {
      const { timeoutMs: _ignoredTimeout, signal: _ignoredSignal, ...restOptions } = options
      res = await fetch(`${base}${endpoint}`, {
        ...fetchOpts,
        ...restOptions,
        signal: bounded.signal,
      })
    } catch (fetchErr) {
      if (bounded.didTimeout()) {
        const timeoutErr = new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`)
        timeoutErr.name = 'TimeoutError'
        throw timeoutErr
      }
      throw fetchErr
    } finally {
      bounded.cleanup()
    }
    if (!res.ok) {
      if (res.status === 401 && window.__CHANAKYA_TRADE_WEB__) {
        handleUnauthorizedRedirect()
        return
      }
      throw new Error(`API ${res.status}`)
    }
    return res.json()
  }, [base, useSidecarIpc, fetchOpts])

  const fetchCsrfTokenFn = useCallback(() => fetchCsrfToken(base), [base])

  return { call, get, ready: !!base, base, fetchCsrfToken: fetchCsrfTokenFn }
}

