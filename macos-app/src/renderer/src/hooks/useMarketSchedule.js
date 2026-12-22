/**
 * useMarketSchedule.js — Deduplicated singleton store for GET /api/market/schedule.
 *
 * All consumers (TopStatusStrip, ContextBar, OrderTicketModal, OptionsDeskView,
 * AlertsView, useMarketClock) share ONE visibility-aware 60s poll backed by
 * market/rule_schedule.py so zero duplicate requests fire and zero 15:15/15:30
 * strings are hardcoded across views.
 */
import { useEffect } from 'react'
import { create } from 'zustand'
import { getBaseUrl, useChatStore } from '../store/chatStore'
import { createVisibilityInterval } from '../utils/visibilityPoll'

export const useMarketScheduleStore = create((set) => ({
  schedule: null,
  status: 'idle', // 'idle' | 'ok' | 'unavailable'
  lastFetchedAt: null,
  setSchedule: (schedule) => set({ schedule, status: 'ok', lastFetchedAt: Date.now() }),
  setUnavailable: () => set({ status: 'unavailable' }),
}))

let _subscriberCount = 0
let _stopPoll = null
let _activePort = null
let _inFlight = false

async function fetchSharedSchedule(port) {
  if ((!port && port !== 0) || _inFlight) return
  _inFlight = true
  try {
    const res = await fetch(`${getBaseUrl(port)}/api/market/schedule`, {
      signal: AbortSignal.timeout(4000),
    })
    if (res.ok) {
      const data = await res.json()
      if (data?.status === 'OK') {
        useMarketScheduleStore.getState().setSchedule(data)
        return
      }
    }
    useMarketScheduleStore.getState().setUnavailable()
  } catch {
    useMarketScheduleStore.getState().setUnavailable()
  } finally {
    _inFlight = false
  }
}

function startSharedSchedulePoll(port) {
  if (!port && port !== 0) return
  if (_stopPoll && _activePort === port) return
  if (_stopPoll) {
    _stopPoll()
    _stopPoll = null
  }
  _activePort = port
  fetchSharedSchedule(port)
  _stopPoll = createVisibilityInterval(() => fetchSharedSchedule(_activePort), 60_000, {
    immediateOnVisible: true,
  })
}

function stopSharedSchedulePoll() {
  if (_stopPoll) {
    _stopPoll()
    _stopPoll = null
  }
  _activePort = null
}

export function resetMarketScheduleForTests() {
  stopSharedSchedulePoll()
  _subscriberCount = 0
  _inFlight = false
  useMarketScheduleStore.setState({ schedule: null, status: 'idle', lastFetchedAt: null })
}

export function parseHHMMToMinutes(hhmm) {
  if (!hhmm || typeof hhmm !== 'string') return null
  const m = hhmm.match(/^(\d{1,2}):(\d{2})$/)
  if (!m) return null
  return Number(m[1]) * 60 + Number(m[2])
}

export function computeIstMinutes(date = new Date()) {
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: 'Asia/Kolkata',
      hour: 'numeric',
      minute: 'numeric',
      hour12: false,
    }).formatToParts(date)
    const h = parseInt(parts.find((p) => p.type === 'hour')?.value ?? '0', 10) % 24
    const m = parseInt(parts.find((p) => p.type === 'minute')?.value ?? '0', 10)
    return h * 60 + m
  } catch {
    return null
  }
}

export function isScheduleMarketOpen(schedule, now = new Date()) {
  if (!schedule || schedule.status !== 'OK') return null
  if (!schedule.is_weekday) return false
  const totalMin = computeIstMinutes(now)
  const openMin = parseHHMMToMinutes(schedule.windows?.equity_cash_continuous?.open)
  const closeMin = parseHHMMToMinutes(schedule.windows?.equity_cash_continuous?.close)
  const derivCloseMin = parseHHMMToMinutes(schedule.windows?.non_expiring_index_fno?.close)
  if (totalMin == null || openMin == null || closeMin == null) {
    return ['PRE_OPEN', 'CASH_CONTINUOUS', 'EXPIRY_VWAP', 'CAS_AUCTION', 'DERIV_TAIL'].includes(
      schedule.active_phase
    )
  }
  const effectiveClose = Math.max(closeMin, derivCloseMin ?? closeMin)
  return totalMin >= openMin && totalMin < effectiveClose
}

export function isScheduleAfternoonThetaZone(schedule, now = new Date()) {
  const totalMin = computeIstMinutes(now)
  if (totalMin == null) return false
  const closeStr =
    schedule?.windows?.expiring_index_fno?.close ||
    schedule?.windows?.equity_cash_continuous?.close
  const closeMin = parseHHMMToMinutes(closeStr)
  if (closeMin == null) return false
  return totalMin >= closeMin - 120 && totalMin <= closeMin
}

export function isScheduleExpiryVwapActive(schedule, isTodayExpiry, now = new Date()) {
  if (!isTodayExpiry) return false
  const openMin = parseHHMMToMinutes(schedule?.windows?.expiry_settlement_vwap?.open)
  const closeMin = parseHHMMToMinutes(schedule?.windows?.expiry_settlement_vwap?.close)
  const totalMin = computeIstMinutes(now)
  if (openMin == null || closeMin == null || totalMin == null) return false
  return totalMin >= openMin && totalMin < closeMin
}

export function isScheduleCasActive(schedule, now = new Date()) {
  const openMin = parseHHMMToMinutes(schedule?.windows?.fno_stock_cas?.open)
  const closeMin = parseHHMMToMinutes(schedule?.windows?.fno_stock_cas?.close)
  const totalMin = computeIstMinutes(now)
  if (openMin == null || closeMin == null || totalMin == null) return false
  return totalMin >= openMin && totalMin < closeMin
}

export function formatCountdownFromSchedule(schedule, now = new Date()) {
  if (!schedule || schedule.status !== 'OK') {
    return { phaseLabel: 'SCHEDULE N/A', countdown: null, tone: 'muted' }
  }
  const wins = schedule.windows || {}
  const cutoffs = schedule.cutoffs_ist || {}
  const phase = schedule.active_phase || 'CLOSED'
  const totalMin = computeIstMinutes(now)
  const fmtDiff = (targetStr, label) => {
    const tMin = parseHHMMToMinutes(targetStr)
    if (tMin == null || totalMin == null || tMin <= totalMin) return null
    const diff = tMin - totalMin
    const h = Math.floor(diff / 60)
    const m = diff % 60
    return `${h > 0 ? `${h}h ` : ''}${m}m → ${label}`
  }

  if (phase === 'CLOSED_WEEKEND') return { phaseLabel: 'WKND CLOSED', countdown: null, tone: 'muted' }
  if (phase === 'PRE_MARKET') return { phaseLabel: 'PRE-MKT', countdown: fmtDiff('09:00', 'PRE-OPEN'), tone: 'muted' }
  if (phase === 'PRE_OPEN') return { phaseLabel: 'PRE-OPEN', countdown: fmtDiff('09:15', 'OPEN'), tone: 'warn' }
  if (phase === 'EXPIRY_VWAP') {
    const closeStr = wins.expiry_settlement_vwap?.close
    return {
      phaseLabel: 'EXPIRY VWAP',
      countdown: closeStr ? fmtDiff(closeStr, 'EXP CLOSE') : null,
      tone: 'warn',
    }
  }
  if (phase === 'CAS_AUCTION') {
    const endStr = wins.fno_stock_cas?.close
    return {
      phaseLabel: 'CAS AUCTION',
      countdown: endStr ? fmtDiff(endStr, 'CAS END') : null,
      tone: 'info',
    }
  }
  if (phase === 'DERIV_TAIL') {
    const closeStr = wins.non_expiring_index_fno?.close
    return {
      phaseLabel: 'DERIV TAIL',
      countdown: closeStr ? fmtDiff(closeStr, 'F&O CLOSE') : null,
      tone: 'deriv',
    }
  }
  if (phase === 'CASH_CONTINUOUS') {
    const misSq = cutoffs.broker_mis_auto_squareoff?.fyers?.derivatives
    const cashClose = wins.equity_cash_continuous?.close
    const vwapOpen = schedule.any_index_expiry_today ? wins.expiry_settlement_vwap?.open : null
    const cd =
      (vwapOpen && fmtDiff(vwapOpen, 'VWAP')) ||
      (misSq && fmtDiff(misSq, `MIS ${misSq}`)) ||
      (cashClose && fmtDiff(cashClose, `CASH ${cashClose}`))
    return {
      phaseLabel: schedule.any_index_expiry_today ? 'EXPIRY LIVE' : 'LIVE',
      countdown: cd,
      tone: 'profit',
    }
  }
  if (phase === 'MCX_ONLY') {
    const mcxClose = wins.mcx?.close
    return {
      phaseLabel: 'MCX OPEN',
      countdown: mcxClose ? fmtDiff(mcxClose, `MCX ${mcxClose}`) : null,
      tone: 'info',
    }
  }
  return { phaseLabel: 'CLOSED', countdown: null, tone: 'muted' }
}

export function useMarketSchedule() {
  const port = useChatStore((s) => s.port)
  const sidecarError = useChatStore((s) => s.sidecarError)
  const schedule = useMarketScheduleStore((s) => s.schedule)

  useEffect(() => {
    if ((!port && port !== 0) || sidecarError) return
    _subscriberCount += 1
    startSharedSchedulePoll(port)
    return () => {
      _subscriberCount = Math.max(0, _subscriberCount - 1)
      if (_subscriberCount === 0) {
        stopSharedSchedulePoll()
      }
    }
  }, [port, sidecarError])

  return schedule
}
