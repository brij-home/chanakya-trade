/**
 * Lightweight bounded ETag (If-None-Match -> HTTP 304) JSON fetch helper with
 * in-flight single-flight coalescing.
 *
 * When the backend responds with 304 Not Modified, callers receive
 * `{ ok: true, status: 304, notModified: true, data: cachedData, etag }`
 * without parsing JSON or triggering unnecessary React state updates.
 */

const MAX_ETAG_ENTRIES = 64
const etagCache = new Map()
const inflightRequests = new Map()

function setBoundedCacheEntry(key, value) {
  if (etagCache.has(key)) {
    etagCache.delete(key)
  } else if (etagCache.size >= MAX_ETAG_ENTRIES) {
    const oldestKey = etagCache.keys().next().value
    if (oldestKey !== undefined) etagCache.delete(oldestKey)
  }
  etagCache.set(key, value)
}

export function clearEtagCache() {
  etagCache.clear()
  inflightRequests.clear()
}

export async function fetchJsonWithEtag(url, options = {}, cacheKey = url) {
  const existing = etagCache.get(cacheKey)
  const { headers: optHeaders, signal, ...restOpts } = options || {}

  // Coalesce identical concurrent GET polls without sharing caller AbortSignals
  if (!signal && inflightRequests.has(cacheKey)) {
    return inflightRequests.get(cacheKey)
  }

  const runFetch = async () => {
    const headers = optHeaders ? { ...optHeaders } : {}
    if (existing?.etag) {
      headers['If-None-Match'] = existing.etag
    }
    const fetchOpts = { ...restOpts }
    if (signal) fetchOpts.signal = signal
    if (Object.keys(headers).length > 0) fetchOpts.headers = headers

    const res = await fetch(url, fetchOpts)
    if (res.status === 304 && existing) {
      return {
        ok: true,
        status: 304,
        notModified: true,
        data: existing.data,
        etag: existing.etag,
      }
    }
    if (!res.ok) {
      return {
        ok: false,
        status: res.status || 0,
        notModified: false,
        data: null,
        etag: null,
      }
    }
    const data = await res.json()
    const nextEtag = res.headers?.get?.('etag') || res.headers?.get?.('ETag') || null
    if (nextEtag) {
      setBoundedCacheEntry(cacheKey, { etag: nextEtag, data })
    }
    return {
      ok: true,
      status: res.status || 200,
      notModified: false,
      data,
      etag: nextEtag,
    }
  }

  if (signal) {
    return runFetch()
  }

  const promise = runFetch().finally(() => {
    inflightRequests.delete(cacheKey)
  })
  inflightRequests.set(cacheKey, promise)
  return promise
}
