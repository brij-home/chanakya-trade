/**
 * LiveSpotsContext.jsx — Thin compatibility adapter over the unified rAF-batched `useMarketStore`.
 * Eliminates the duplicate parallel tick bus and unbatched `forceUpdate()` loops.
 */
import React, { createContext, useMemo } from 'react'
import { cleanSymbol, enqueueQuotePatches, useMarketStore } from '../../../hooks/useRealtimeMarket'

export const LiveSpotsCtx = createContext(null)

export function LiveSpotsProvider({ children }) {
  const ctx = useMemo(
    () => ({
      publish: (quotesMap) => {
        enqueueQuotePatches(quotesMap)
      },
      get: (symbol) => {
        const k = cleanSymbol(symbol)
        if (!k) return null
        const state = useMarketStore.getState()
        const entry = state.tickerMap[k]
        if (!entry) return null
        const flash = state.flashMap[k] || null
        return flash && entry.flash !== flash ? { ...entry, flash } : entry
      },
      subscribe: (symbol, cb) => {
        const k = cleanSymbol(symbol)
        if (!k || typeof cb !== 'function') return () => {}
        let prevEntry = useMarketStore.getState().tickerMap[k]
        let prevFlash = useMarketStore.getState().flashMap[k]
        return useMarketStore.subscribe((state) => {
          const nextEntry = state.tickerMap[k]
          const nextFlash = state.flashMap[k]
          if (nextEntry !== prevEntry || nextFlash !== prevFlash) {
            prevEntry = nextEntry
            prevFlash = nextFlash
            cb()
          }
        })
      },
    }),
    []
  )

  return <LiveSpotsCtx.Provider value={ctx}>{children}</LiveSpotsCtx.Provider>
}

export function useLiveSpot(symbol) {
  const k = cleanSymbol(symbol)
  const ticker = useMarketStore((s) => (k ? s.tickerMap[k] || null : null))
  const flash = useMarketStore((s) => (k ? s.flashMap[k] || null : null))

  return useMemo(() => {
    if (!ticker) return null
    return flash ? { ...ticker, flash } : ticker
  }, [ticker, flash])
}
