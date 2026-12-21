/**
 * useMarketClock.js — Unified IST market status & tray updater.
 *
 * Reads live NIFTY/BANKNIFTY ticks directly from the rAF-batched `useMarketStore`
 * and session phase/close windows from the shared `useMarketSchedule` store
 * (zero redundant 60s POST /skills/quote polling, zero hardcoded 15:30 cutoffs).
 */
import { useEffect, useMemo } from 'react'
import { useSymbolTicker } from './useRealtimeMarket'
import { isScheduleMarketOpen, useMarketSchedule } from './useMarketSchedule'

function deriveStatusFromSchedule(schedule) {
  if (!schedule || schedule.status !== 'OK') return 'closed'
  const phase = schedule.active_phase
  if (phase === 'PRE_OPEN') return 'pre-open'
  if (phase === 'CASH_CONTINUOUS' || phase === 'EXPIRY_VWAP' || phase === 'CAS_AUCTION' || phase === 'DERIV_TAIL') {
    return 'open'
  }
  if (isScheduleMarketOpen(schedule)) return 'open'
  return 'closed'
}

export function useMarketClock() {
  const schedule = useMarketSchedule()
  const niftyTicker = useSymbolTicker('NIFTY')
  const bankNiftyTicker = useSymbolTicker('BANKNIFTY')

  const status = useMemo(() => deriveStatusFromSchedule(schedule), [schedule])
  const nifty = useMemo(() => {
    const ltp = niftyTicker?.ltp
    if (typeof ltp !== 'number' || !Number.isFinite(ltp) || ltp <= 0) return null
    return ltp.toLocaleString('en-IN', { maximumFractionDigits: 0 })
  }, [niftyTicker?.ltp])
  const banknifty = useMemo(() => {
    const ltp = bankNiftyTicker?.ltp
    if (typeof ltp !== 'number' || !Number.isFinite(ltp) || ltp <= 0) return null
    return ltp.toLocaleString('en-IN', { maximumFractionDigits: 0 })
  }, [bankNiftyTicker?.ltp])

  useEffect(() => {
    if (status === 'closed') {
      window.electronAPI?.updateTray?.({ label: null })
    } else if (nifty) {
      window.electronAPI?.updateTray?.({ label: `N ${nifty}` })
    }
  }, [status, nifty])

  return { status, nifty, banknifty, schedule }
}
