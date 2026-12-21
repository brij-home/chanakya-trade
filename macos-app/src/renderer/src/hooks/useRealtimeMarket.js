/**
 * useRealtimeMarket.js — Single Source of Truth (SSOT) for real-time market data.
 *
 * - Coalesces incoming WS/SSE/quote frames per animation frame (`requestAnimationFrame`)
 * - Normalizes all ticker & flash keys via canonical `cleanSymbol()`
 * - Cancels per-symbol flash timers (zero global clear races)
 * - Exposes `useSymbolFlashRef(symbol)` with anti-ghosting recycled-row cleanup
 *   for `@tanstack/react-virtual` tables/strips.
 */

import { create } from 'zustand'
import { useShallow } from 'zustand/react/shallow'
import { useEffect, useMemo, useCallback, useRef } from 'react'
import { useChatStore, getBaseUrl } from '../store/chatStore'
import { createVisibilityInterval } from '../utils/visibilityPoll'
import {
  isMultiplexCircuitOpen,
  isMultiplexWebSocketSupported,
  subscribeMultiplexChannel,
} from '../utils/multiplexStream'

const SSE_CB_MAX_FAILURES = 5
const SSE_CB_COOLDOWN_MS = 10 * 60 * 1000
const FLASH_TTL_MS = 750

let _sseConsecutiveFailures = 0
let _sseCircuitOpenUntil = 0

// Per-symbol flash clear timers (prevents uncancelled global setTimeout races)
const _flashTimers = new Map()

// rAF batch queue state
let _pendingTickerList = null // Latest full ribbon list in current animation frame
let _pendingTickerSource = 'WS'
const _pendingQuotePatches = new Map() // cleanSym -> quote patch object
let _batchRafId = null
let _batchFallbackTimer = null

const _scheduleFrame = (cb) => {
  if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
    _batchRafId = window.requestAnimationFrame(() => {
      _batchRafId = null
      cb()
    })
    return
  }
  _batchFallbackTimer = setTimeout(() => {
    _batchFallbackTimer = null
    cb()
  }, 16)
}

const _cancelScheduledFrame = () => {
  if (_batchRafId != null && typeof window !== 'undefined' && typeof window.cancelAnimationFrame === 'function') {
    window.cancelAnimationFrame(_batchRafId)
    _batchRafId = null
  }
  if (_batchFallbackTimer != null) {
    clearTimeout(_batchFallbackTimer)
    _batchFallbackTimer = null
  }
}

// Canonical symbol normalization for fast O(1) matching
export function cleanSymbol(sym) {
  if (!sym) return ''
  return String(sym)
    .replace(/^(NSE:|BSE:|MCX:|NFO:|BFO:|CDS:|CRYPTO:|BINANCE:|DERIBIT:)/i, '')
    .replace(/\s*\(.*?\)/g, '')
    .trim()
    .toUpperCase()
    .replace(/\s+/g, '')
}

function _clearFlashTimerFor(key) {
  const existing = _flashTimers.get(key)
  if (existing) {
    clearTimeout(existing)
    _flashTimers.delete(key)
  }
}

function _scheduleFlashClear(keys) {
  for (const key of keys) {
    _clearFlashTimerFor(key)
    const timer = setTimeout(() => {
      _flashTimers.delete(key)
      useMarketStore.setState((s) => {
        if (!(key in s.flashMap)) return s
        const nextFlash = { ...s.flashMap }
        delete nextFlash[key]
        return { flashMap: nextFlash }
      })
    }, FLASH_TTL_MS)
    _flashTimers.set(key, timer)
  }
}

function _flushPendingMarketBatch() {
  const list = _pendingTickerList
  const source = _pendingTickerSource
  const patches = _pendingQuotePatches.size > 0 ? Array.from(_pendingQuotePatches.entries()) : null

  _pendingTickerList = null
  _pendingQuotePatches.clear()

  if (!list && !patches) return

  const state = useMarketStore.getState()
  const prevMap = state.tickerMap
  const nextMap = { ...prevMap }
  const nextFlash = { ...state.flashMap }
  const changedFlashKeys = []
  let nextTickers = state.tickers
  const nowMs = Date.now()

  const applyItem = (item, explicitKey = null) => {
    if (!item || typeof item !== 'object') return
    const k = explicitKey || cleanSymbol(item.symbol)
    if (!k) return
    const prev = nextMap[k]
    const nextLtp = item.ltp != null ? Number(item.ltp) : prev?.ltp
    const merged = {
      ...prev,
      ...item,
      ...(nextLtp != null && Number.isFinite(nextLtp) ? { ltp: nextLtp } : {}),
      _updatedAtMs: item._updatedAtMs ?? nowMs,
    }
    nextMap[k] = merged
    if (item.inst) {
      const instKey = cleanSymbol(item.inst)
      if (instKey) nextMap[instKey] = merged
    }
    if (
      prev &&
      typeof merged.ltp === 'number' &&
      typeof prev.ltp === 'number' &&
      merged.ltp !== prev.ltp &&
      merged.ltp > 0 &&
      prev.ltp > 0
    ) {
      const dir = merged.ltp > prev.ltp ? 'up' : 'down'
      nextFlash[k] = dir
      changedFlashKeys.push(k)
    }
  }

  if (Array.isArray(list) && list.length > 0) {
    nextTickers = list
    for (const item of list) {
      applyItem(item)
    }
  }

  if (patches) {
    for (const [k, q] of patches) {
      applyItem(q, k)
    }
  }

  const effSource = list ? source : state.dataSource
  const isLive = effSource === 'SSE' || effSource === 'STREAM' || effSource === 'WS'

  useMarketStore.setState({
    tickers: nextTickers,
    tickerMap: nextMap,
    flashMap: changedFlashKeys.length > 0 ? nextFlash : state.flashMap,
    lastUpdated: new Date(nowMs),
    dataSource: effSource,
    isRealtime: isLive,
    isInitialized: true,
  })

  if (changedFlashKeys.length > 0) {
    _scheduleFlashClear(changedFlashKeys)
  }
}

export function enqueueTickerBatch(incomingTickers, source = 'WS') {
  if (!Array.isArray(incomingTickers) || incomingTickers.length === 0) return
  _pendingTickerList = incomingTickers
  _pendingTickerSource = source
  if (_batchRafId == null && _batchFallbackTimer == null) {
    _scheduleFrame(_flushPendingMarketBatch)
  }
}

export function enqueueQuotePatches(quotesMap) {
  if (!quotesMap || typeof quotesMap !== 'object') return
  const nowMs = Date.now()
  let added = false
  for (const [sym, q] of Object.entries(quotesMap)) {
    if (!q || q.ltp === undefined || q.ltp === null) continue
    const k = cleanSymbol(sym)
    if (!k) continue
    _pendingQuotePatches.set(k, {
      symbol: k,
      ltp: Number(q.ltp),
      change_pct: q.change_pct,
      change: q.change,
      high: q.high,
      low: q.low,
      _updatedAtMs: q._updatedAtMs ?? nowMs,
    })
    added = true
  }
  if (added && _batchRafId == null && _batchFallbackTimer == null) {
    _scheduleFrame(_flushPendingMarketBatch)
  }
}

export function flushMarketBatchForTests() {
  _cancelScheduledFrame()
  _flushPendingMarketBatch()
}

export const useMarketStore = create((set, get) => ({
  tickers: [],
  tickerMap: {},
  flashMap: {}, // { [cleanSym]: 'up' | 'down' }
  connectionState: 'idle', // 'idle' | 'connecting' | 'live' | 'reconnecting' | 'degraded' | 'error'
  lastUpdated: null,
  dataSource: 'FALLBACK',
  isRealtime: false,
  isInitialized: false,

  setTickers: (incomingTickers, source = 'REST') => {
    if (!Array.isArray(incomingTickers) || incomingTickers.length === 0) return
    if (source === 'WS' || source === 'SSE' || source === 'STREAM') {
      enqueueTickerBatch(incomingTickers, source)
      return
    }
    // Immediate synchronous apply for explicit REST/test snapshots
    _pendingTickerList = incomingTickers
    _pendingTickerSource = source
    _cancelScheduledFrame()
    _flushPendingMarketBatch()
  },

  publishQuotes: (quotesMap) => {
    enqueueQuotePatches(quotesMap)
  },

  getTicker: (sym) => {
    if (!sym) return null
    const k = cleanSymbol(sym)
    return get().tickerMap[k] || null
  },

  updateFromSnapshot: (incomingTickers, source = 'REST', isFallback = false) => {
    if (isFallback) {
      set({ isFallback: true, dataSource: 'FALLBACK', isRealtime: false })
      if (Array.isArray(incomingTickers) && incomingTickers.length > 0) {
        get().setTickers(incomingTickers, 'REST')
      }
      return
    }
    const isLive = source === 'SSE' || source === 'STREAM' || source === 'WS'
    set({ isFallback: false, isStreaming: isLive, dataSource: source })
    if (Array.isArray(incomingTickers) && incomingTickers.length > 0) {
      _pendingTickerList = incomingTickers
      _pendingTickerSource = source
      _cancelScheduledFrame()
      _flushPendingMarketBatch()
    }
  },

  setConnectionState: (connectionState) => set({ connectionState }),
}))

// Singleton connection controller
let activeEventSource = null
let activeMultiplexUnsub = null
let subscriberCount = 0
let retryTimer = null
let fallbackTimer = null
let currentRetryDelay = 1000

function _extractRibbonList(payload) {
  const explicit = payload?.tickers || payload?.data?.tickers
  if (Array.isArray(explicit) && explicit.length > 0) return explicit

  const root = payload?.data || payload || {}
  const buckets = [
    ...(Array.isArray(root.indian) ? root.indian : []),
    ...(Array.isArray(root.commodities) ? root.commodities : []),
    ...(Array.isArray(root.global) ? root.global : []),
  ]
  const out = []
  for (const item of buckets) {
    if (!item || !(Number(item.price) > 0)) continue
    const rawSym = String(item.symbol || item.name || '').trim()
    let shortSym = rawSym.replace(/^(NSE:|BSE:|MCX:|CDS:|CRYPTO:)/i, '').trim().toUpperCase()
    if (shortSym === 'NIFTY 50') shortSym = 'NIFTY'
    else if (shortSym === 'NIFTY BANK') shortSym = 'BANKNIFTY'
    else if (shortSym === 'NIFTY FIN SERVICE') shortSym = 'FINNIFTY'
    else if (shortSym === 'NIFTY MIDCAP 100' || shortSym === 'NIFTY MID SELECT') shortSym = 'MIDCPNIFTY'
    const chgPct = Number(item.change_pct || 0)
    out.push({
      symbol: shortSym,
      display_name: item.name || shortSym,
      inst: rawSym,
      category: item.key === 'india_vix' ? 'VIX' : item.category === 'INDIAN' ? 'INDEX' : item.category || 'INDEX',
      unit: item.unit === 'pts' && item.key !== 'india_vix' ? '₹' : item.unit || '₹',
      ltp: Number(item.price),
      change: Number(item.change || 0),
      change_pct: chgPct,
      direction: chgPct > 0 ? 'up' : chgPct < 0 ? 'down' : 'flat',
    })
  }
  return out
}

async function fetchRestTickers(port) {
  if (!port && port !== 0) return
  const url = `${getBaseUrl(port)}/api/ticker/snapshot`
  try {
    const res = await fetch(url)
    if (res.ok) {
      const data = await res.json()
      const list = _extractRibbonList(data)
      if (Array.isArray(list) && list.length > 0) {
        useMarketStore.getState().setTickers(list, 'REST')
      }
    }
  } catch (err) {
    console.debug('[useRealtimeMarket] REST ticker fetch error:', err)
  }
}

function startRealtimeStream(port, { preferSse = false } = {}) {
  if (!port && port !== 0) return
  if (activeEventSource || activeMultiplexUnsub) return

  const store = useMarketStore.getState()
  store.setConnectionState('connecting')

  if (!preferSse && isMultiplexWebSocketSupported()) {
    let settled = false
    activeMultiplexUnsub = subscribeMultiplexChannel('tickers', port, {
      onOpen: () => {
        settled = true
        currentRetryDelay = 1000
        _sseConsecutiveFailures = 0
        _sseCircuitOpenUntil = 0
        useMarketStore.getState().setConnectionState('live')
        if (fallbackTimer) {
          fallbackTimer()
          fallbackTimer = null
        }
      },
      onMessage: (payload) => {
        settled = true
        const tickers = _extractRibbonList(payload)
        if (Array.isArray(tickers) && tickers.length > 0) {
          enqueueTickerBatch(tickers, 'WS')
        }
      },
      onDegraded: () => {
        useMarketStore.getState().setConnectionState('degraded')
        if (!fallbackTimer) {
          fetchRestTickers(port)
          fallbackTimer = createVisibilityInterval(() => fetchRestTickers(port), 6000, { immediateOnVisible: true })
        }
      },
      onError: () => {
        if (!settled && activeMultiplexUnsub) {
          const unsub = activeMultiplexUnsub
          activeMultiplexUnsub = null
          unsub()
          _startLegacyEventSource(port)
        } else {
          useMarketStore.getState().setConnectionState(isMultiplexCircuitOpen() ? 'degraded' : 'reconnecting')
        }
      },
    })
    return
  }

  _startLegacyEventSource(port)
}

function _startLegacyEventSource(port) {
  if (activeEventSource) return
  if (Date.now() < _sseCircuitOpenUntil) {
    useMarketStore.getState().setConnectionState('degraded')
    if (!fallbackTimer) {
      fetchRestTickers(port)
      fallbackTimer = createVisibilityInterval(() => fetchRestTickers(port), 6000, { immediateOnVisible: true })
    }
    return
  }
  const streamUrl = `${getBaseUrl(port)}/api/ticker/stream`

  try {
    const es = new EventSource(streamUrl)
    activeEventSource = es

    es.onopen = () => {
      currentRetryDelay = 1000
      _sseConsecutiveFailures = 0
      _sseCircuitOpenUntil = 0
      useMarketStore.getState().setConnectionState('live')
      if (fallbackTimer) {
        fallbackTimer()
        fallbackTimer = null
      }
    }

    es.onmessage = (event) => {
      if (!event.data || event.data.startsWith(':')) return
      try {
        const payload = JSON.parse(event.data)
        const tickers = _extractRibbonList(payload)
        if (Array.isArray(tickers) && tickers.length > 0) {
          enqueueTickerBatch(tickers, 'SSE')
        }
      } catch (err) {
        console.debug('[useRealtimeMarket] malformed SSE ticker frame:', err)
      }
    }

    es.onerror = () => {
      try {
        es.close()
      } catch (err) {
        console.debug('[useRealtimeMarket] SSE close note:', err)
      }
      activeEventSource = null
      _sseConsecutiveFailures += 1

      if (!fallbackTimer) {
        fetchRestTickers(port)
        fallbackTimer = createVisibilityInterval(() => fetchRestTickers(port), 6000, { immediateOnVisible: true })
      }

      if (retryTimer) clearTimeout(retryTimer)
      if (_sseConsecutiveFailures >= SSE_CB_MAX_FAILURES) {
        _sseCircuitOpenUntil = Date.now() + SSE_CB_COOLDOWN_MS
        currentRetryDelay = 1000
        useMarketStore.getState().setConnectionState('degraded')
        retryTimer = setTimeout(() => {
          _sseCircuitOpenUntil = 0
          _sseConsecutiveFailures = 0
          if (subscriberCount > 0) startRealtimeStream(port, { preferSse: true })
        }, SSE_CB_COOLDOWN_MS)
        return
      }

      useMarketStore.getState().setConnectionState('reconnecting')
      retryTimer = setTimeout(() => {
        if (subscriberCount > 0) {
          currentRetryDelay = Math.min(currentRetryDelay * 2, 30000)
          startRealtimeStream(port, { preferSse: true })
        }
      }, currentRetryDelay)
    }
  } catch (err) {
    console.debug('[useRealtimeMarket] SSE constructor error:', err)
    useMarketStore.getState().setConnectionState('error')
    if (!fallbackTimer) {
      fetchRestTickers(port)
      fallbackTimer = createVisibilityInterval(() => fetchRestTickers(port), 6000, { immediateOnVisible: true })
    }
  }
}

function stopRealtimeStream() {
  if (retryTimer) {
    clearTimeout(retryTimer)
    retryTimer = null
  }
  if (fallbackTimer) {
    fallbackTimer()
    fallbackTimer = null
  }
  _cancelScheduledFrame()
  _pendingTickerList = null
  _pendingQuotePatches.clear()
  for (const t of _flashTimers.values()) clearTimeout(t)
  _flashTimers.clear()
  if (activeMultiplexUnsub) {
    try {
      activeMultiplexUnsub()
    } catch {
      // ignore teardown errors
    }
    activeMultiplexUnsub = null
  }
  if (activeEventSource) {
    try {
      activeEventSource.close()
    } catch {
      // ignore teardown errors
    }
    activeEventSource = null
  }
  useMarketStore.getState().setConnectionState('idle')
}

export function useRealtimeMarket(symbol = null) {
  const port = useChatStore((s) => s.port)
  const tickers = useMarketStore((s) => s.tickers)
  const tickerMap = useMarketStore((s) => s.tickerMap)
  const flashMap = useMarketStore((s) => s.flashMap)
  const connectionState = useMarketStore((s) => s.connectionState)
  const isRealtime = useMarketStore((s) => s.isRealtime)
  const dataSource = useMarketStore((s) => s.dataSource)
  const lastUpdated = useMarketStore((s) => s.lastUpdated)

  useEffect(() => {
    subscriberCount++
    if (subscriberCount === 1) {
      fetchRestTickers(port)
      startRealtimeStream(port)
    }
    return () => {
      subscriberCount = Math.max(0, subscriberCount - 1)
      if (subscriberCount === 0) {
        stopRealtimeStream()
      }
    }
  }, [port])

  const getTicker = useCallback(
    (sym) => {
      if (!sym) return null
      const k = cleanSymbol(sym)
      return tickerMap[k] || null
    },
    [tickerMap]
  )

  const targetTicker = useMemo(() => {
    if (!symbol) return null
    return getTicker(symbol)
  }, [symbol, getTicker])

  const refresh = useCallback(() => {
    fetchRestTickers(port)
  }, [port])

  return {
    tickers,
    tickerMap,
    getTicker,
    targetTicker,
    flashMap,
    connectionState,
    isRealtime,
    dataSource,
    lastUpdated,
    refresh,
  }
}

export function refreshMarketTickers(port) {
  return fetchRestTickers(port)
}

export function useEnsureMarketStream() {
  const port = useChatStore((s) => s.port)
  useEffect(() => {
    subscriberCount++
    if (subscriberCount === 1) {
      fetchRestTickers(port)
      startRealtimeStream(port)
    }
    return () => {
      subscriberCount = Math.max(0, subscriberCount - 1)
      if (subscriberCount === 0) {
        stopRealtimeStream()
      }
    }
  }, [port])
}

export function useSymbolTicker(symbol) {
  useEnsureMarketStream()
  const key = symbol ? cleanSymbol(symbol) : ''
  return useMarketStore((s) => (key ? s.tickerMap[key] || null : null))
}

export function useSymbolFlash(symbol) {
  const key = symbol ? cleanSymbol(symbol) : ''
  return useMarketStore((s) => (key ? s.flashMap[key] || null : null))
}

/**
 * useSymbolFlashRef — Zero-re-render DOM `dataset.flash` hook with anti-ghosting
 * guard for recycled `@tanstack/react-virtual` rows.
 * Immediately clears `dataset.flash` and cancels any pending timer whenever the
 * bound normalized symbol changes or the element unmounts.
 */
export function useSymbolFlashRef(symbol) {
  const elRef = useRef(null)
  const boundSymRef = useRef('')
  const prevLtpRef = useRef(null)
  const clearTimerRef = useRef(null)
  const key = cleanSymbol(symbol)

  useEffect(() => {
    const clearNodeFlash = () => {
      if (clearTimerRef.current) {
        clearTimeout(clearTimerRef.current)
        clearTimerRef.current = null
      }
      if (elRef.current) {
        delete elRef.current.dataset.flash
      }
    }

    // Recycled row rebound to a different symbol: clear immediately!
    if (boundSymRef.current !== key) {
      clearNodeFlash()
      boundSymRef.current = key
      const curTicker = key ? useMarketStore.getState().tickerMap[key] : null
      prevLtpRef.current = curTicker?.ltp ?? null
    }

    if (!key) return clearNodeFlash

    const unsub = useMarketStore.subscribe((state) => {
      if (boundSymRef.current !== key) return
      const nextLtp = state.tickerMap[key]?.ltp
      if (typeof nextLtp !== 'number' || nextLtp <= 0) return
      const prevLtp = prevLtpRef.current
      prevLtpRef.current = nextLtp
      if (typeof prevLtp === 'number' && prevLtp > 0 && nextLtp !== prevLtp && elRef.current) {
        elRef.current.dataset.flash = nextLtp > prevLtp ? 'up' : 'down'
        if (clearTimerRef.current) clearTimeout(clearTimerRef.current)
        clearTimerRef.current = setTimeout(() => {
          clearTimerRef.current = null
          if (elRef.current) delete elRef.current.dataset.flash
        }, FLASH_TTL_MS)
      }
    })

    return () => {
      unsub()
      clearNodeFlash()
    }
  }, [key])

  return elRef
}

export function useMarketMeta() {
  useEnsureMarketStream()
  return useMarketStore(
    useShallow((s) => ({
      connectionState: s.connectionState,
      isRealtime: s.isRealtime,
      dataSource: s.dataSource,
      lastUpdated: s.lastUpdated,
    }))
  )
}

useRealtimeMarket.getState = useMarketStore.getState
useRealtimeMarket.setState = useMarketStore.setState
useRealtimeMarket.subscribe = useMarketStore.subscribe
