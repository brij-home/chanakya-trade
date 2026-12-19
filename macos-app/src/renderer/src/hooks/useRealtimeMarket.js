/**
 * useRealtimeMarket.js — Single Source of Truth (SSOT) for real-time market data.
 *
 * Provides a shared, deduplicated market feed across the application:
 * - Single EventSource stream to /api/ticker/stream
 * - Sub-second visual price flash indicators (up/down)
 * - Transparent provenance tracking (Primary Broker vs Fallback Feed)
 * - Zero static fake prices; returns honest empty/null states when disconnected
 * - Reused by LiveTickerRibbon, ContextBar, TerminalView, and cards
 */

import { create } from 'zustand'
import { useShallow } from 'zustand/react/shallow'
import { useEffect, useRef, useMemo, useCallback } from 'react'
import { useChatStore, getBaseUrl } from '../store/chatStore'
import { createVisibilityInterval } from '../utils/visibilityPoll'
import { isMultiplexCircuitOpen, isMultiplexWebSocketSupported, subscribeMultiplexChannel } from '../utils/multiplexStream'

const SSE_CB_MAX_FAILURES = 5
const SSE_CB_COOLDOWN_MS = 10 * 60 * 1000
let _sseConsecutiveFailures = 0
let _sseCircuitOpenUntil = 0

// Canonical symbol normalization for fast O(1) matching
function cleanSymbol(sym) {
  if (!sym) return ''
  return String(sym)
    .replace(/^(NSE:|BSE:|MCX:|CDS:|CRYPTO:)/i, '')
    .replace(/\s*\(.*?\)/g, '')
    .trim()
    .toUpperCase()
    .replace(/\s+/g, '')
}

export const useMarketStore = create((set, get) => ({
  tickers: [],
  tickerMap: {},
  flashMap: {}, // { [cleanSym]: 'up' | 'down' }
  connectionState: 'idle', // 'idle' | 'connecting' | 'live' | 'reconnecting' | 'error'
  lastUpdated: null,
  dataSource: 'FALLBACK',
  isRealtime: false,
  isInitialized: false,

  setTickers: (incomingTickers, source = 'REST') => {
    if (!Array.isArray(incomingTickers) || incomingTickers.length === 0) return

    const prev = get().tickers
    const prevMap = get().tickerMap
    const flashes = {}
    const newMap = {}

    for (const item of incomingTickers) {
      if (!item || !item.symbol) continue
      const k = cleanSymbol(item.symbol)
      newMap[k] = item
      if (item.inst) newMap[cleanSymbol(item.inst)] = item

      // Check tick price flash
      const old = prevMap[k]
      if (
        old &&
        typeof item.ltp === 'number' &&
        typeof old.ltp === 'number' &&
        item.ltp !== old.ltp &&
        item.ltp > 0 &&
        old.ltp > 0
      ) {
        flashes[item.symbol] = item.ltp > old.ltp ? 'up' : 'down'
      }
    }

    const isLive = source === 'SSE' || source === 'STREAM' || source === 'WS'

    set({
      tickers: incomingTickers,
      tickerMap: { ...prevMap, ...newMap },
      flashMap: Object.keys(flashes).length > 0 ? { ...get().flashMap, ...flashes } : get().flashMap,
      lastUpdated: new Date(),
      dataSource: source,
      isRealtime: isLive,
      isInitialized: true,
    })

    if (Object.keys(flashes).length > 0) {
      setTimeout(() => {
        set({ flashMap: {} })
      }, 750)
    }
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
    get().setTickers(incomingTickers, source)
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
      category: item.key === 'india_vix' ? 'VIX' : (item.category === 'INDIAN' ? 'INDEX' : (item.category || 'INDEX')),
      unit: item.unit === 'pts' && item.key !== 'india_vix' ? '₹' : (item.unit || '₹'),
      ltp: Number(item.price),
      change: Number(item.change || 0),
      change_pct: chgPct,
      direction: chgPct > 0 ? 'up' : (chgPct < 0 ? 'down' : 'flat'),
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

  // Primary: shared multiplexed WebSocket (/ws/stream -> tickers channel)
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
          useMarketStore.getState().setTickers(tickers, 'WS')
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
          useMarketStore.getState().setTickers(tickers, 'SSE')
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

      // Start resilient quiet fallback polling if not already started
      if (!fallbackTimer) {
        fetchRestTickers(port)
        fallbackTimer = createVisibilityInterval(() => fetchRestTickers(port), 6000, { immediateOnVisible: true })
      }

      if (retryTimer) clearTimeout(retryTimer)
      if (_sseConsecutiveFailures >= SSE_CB_MAX_FAILURES) {
        _sseCircuitOpenUntil = Date.now() + SSE_CB_COOLDOWN_MS
        currentRetryDelay = 1000
        useMarketStore.getState().setConnectionState('degraded')
        console.warn('[useRealtimeMarket] SSE circuit OPEN (DEGRADED) for 10m after 5 consecutive failures')
        retryTimer = setTimeout(() => {
          _sseCircuitOpenUntil = 0
          _sseConsecutiveFailures = 0
          if (subscriberCount > 0) startRealtimeStream(port, { preferSse: true })
        }, SSE_CB_COOLDOWN_MS)
        return
      }

      useMarketStore.getState().setConnectionState('reconnecting')
      // Stay on SSE retry (avoid WS <-> SSE ping-pong loop when WS is blocked/down)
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
  if (activeMultiplexUnsub) {
    try {
      activeMultiplexUnsub()
    } catch {}
    activeMultiplexUnsub = null
  }
  if (activeEventSource) {
    try {
      activeEventSource.close()
    } catch {}
    activeEventSource = null
  }
  useMarketStore.getState().setConnectionState('idle')
}

/**
 * useRealtimeMarket — Primary hook to access institutional real-time market data.
 *
 * @param {string} [symbol] - Optional target symbol to track directly
 * @returns {{
 *   tickers: Array,
 *   tickerMap: Object,
 *   getTicker: (sym: string) => Object|null,
 *   targetTicker: Object|null,
 *   flashMap: Object,
 *   connectionState: string,
 *   isRealtime: boolean,
 *   dataSource: string,
 *   lastUpdated: Date|null,
 *   refresh: () => void,
 * }}
 */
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
      // Immediate initial fetch to eliminate layout shift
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
  return useMarketStore((s) => (symbol ? s.flashMap[symbol] || null : null))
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

