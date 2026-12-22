/**
 * NSE trading calendar, active status gate, and horizon ETA resolution.
 */

/**
 * Official NSE/BSE Exchange Trading Holidays (2025–2027)
 * Synchronized with market/calendar.py SSOT.
 */
export const NSE_TRADING_HOLIDAYS = new Set([
  // 2025
  '2025-01-26', '2025-02-26', '2025-03-14', '2025-03-31', '2025-04-10', '2025-04-14',
  '2025-04-18', '2025-05-01', '2025-06-07', '2025-07-06', '2025-08-15', '2025-08-27',
  '2025-10-02', '2025-10-22', '2025-11-05', '2025-12-25',
  // 2026
  '2026-01-26', '2026-02-16', '2026-03-04', '2026-03-20', '2026-04-03', '2026-04-14',
  '2026-04-21', '2026-05-01', '2026-05-27', '2026-06-26', '2026-08-15', '2026-09-14',
  '2026-10-02', '2026-10-20', '2026-11-10', '2026-11-24', '2026-12-25',
  // 2027
  '2027-01-26', '2027-03-08', '2027-03-23', '2027-03-26', '2027-04-14', '2027-05-01',
  '2027-08-15', '2027-09-04', '2027-10-02', '2027-10-09', '2027-10-29', '2027-11-14',
  '2027-12-25'
])

/**
 * Sync trading holidays from backend `system_status` SSE payload (`market/calendar.py` SSOT),
 * preserving static seed data as offline fallback before the first server snapshot.
 */
export function syncTradingHolidaysFromBackend(holidays) {
  if (!Array.isArray(holidays) || holidays.length === 0) return
  const valid = holidays.filter((iso) => typeof iso === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(iso))
  if (valid.length === 0) return
  NSE_TRADING_HOLIDAYS.clear()
  for (const iso of valid) {
    NSE_TRADING_HOLIDAYS.add(iso)
  }
}

/**
 * Computes official market trading days between startDate and endDate (inclusive).
 * Strictly excludes:
 *   - Weekends (Saturday & Sunday)
 *   - Official Indian market holidays (Ganesh Chaturthi, Diwali, Republic Day, etc.)
 */
export function getTradingDaysBetween(startDate, endDate = new Date()) {
  if (!startDate || isNaN(startDate.getTime())) return 0
  const cur = new Date(startDate.getFullYear(), startDate.getMonth(), startDate.getDate())
  const end = new Date(endDate.getFullYear(), endDate.getMonth(), endDate.getDate())
  if (cur > end) return 0
  let count = 0
  while (cur <= end) {
    const day = cur.getDay() // 0 = Sun, 6 = Sat
    if (day !== 0 && day !== 6) {
      const y = cur.getFullYear()
      const m = String(cur.getMonth() + 1).padStart(2, '0')
      const d = String(cur.getDate()).padStart(2, '0')
      const iso = `${y}-${m}-${d}`
      if (!NSE_TRADING_HOLIDAYS.has(iso)) {
        count++
      }
    }
    cur.setDate(cur.getDate() + 1)
  }
  return count
}

/**
 * Institutional active validation check (SSOT):
 * True only if a trade setup is neither archived, invalidated, expired, nor exited (SL, Time Stop, Runner, Target).
 */
export function isAlertActive(a) {
  if (!a) return false
  if (a.is_expired || a.isExpired || a.stage === 'EXPIRED') return false
  if (a.is_invalidated || a.isInvalidated || a.is_archived || a.isArchived) return false
  const stage = String(a.stage || '').toUpperCase()
  const targetStatus = String(a.target_status || a.targetStatus || '').toUpperCase()
  const isTrailingRunner = Boolean(a.should_trail || a.shouldTrail)
  if (
    stage === 'INVALIDATED' ||
    (stage === 'TARGET_ACHIEVED' && !isTrailingRunner) ||
    stage === 'COMPLETED' ||
    stage === 'SL_HIT' ||
    stage === 'TIME_STOP_EXIT' ||
    stage === 'RUNNER_EXIT' ||
    stage === 'PROFIT_SECURED' ||
    stage === 'SESSION_CLOSE_EXIT' ||
    stage === 'SUPERSEDED' ||
    (targetStatus === 'TARGET_ACHIEVED' && !isTrailingRunner) ||
    targetStatus === 'RUNNER_CLOSED' ||
    targetStatus === 'SL_HIT' ||
    targetStatus === 'TIME_STOP_EXIT' ||
    targetStatus === 'SESSION_CLOSE_EXIT' ||
    targetStatus === 'SUPERSEDED'
  ) return false

  // Check Intraday session expiration: strictly for explicit intraday setups!
  const horizon = String(a.time_horizon || a.timeHorizon || '').toUpperCase()
  const isExplicitIntraday = horizon === 'INTRADAY' || (a.alert_type && (a.alert_type.toUpperCase().includes('INTRADAY') || a.alert_type.toUpperCase().includes('ORB') || a.alert_type.toUpperCase().includes('SCALP')))
  const isSwingOrPositional =
    horizon.includes('SWING') ||
    horizon.includes('POSITIONAL') ||
    horizon.includes('LONG') ||
    horizon.includes('MULTIBAGGER') ||
    horizon === 'ROLLING_24H' ||
    (a.alert_type && (
      a.alert_type.toUpperCase().includes('SWING') ||
      a.alert_type.toUpperCase().includes('MULTIBAGGER') ||
      a.alert_type.toUpperCase().includes('STAGE_1_TO_2')
    ))

  if (a.created_at || a.timestamp) {
    try {
      const exch = String(a.exchange || '').toUpperCase()
      const seg = String(a.segment || a.metrics?.segment || '').toUpperCase()
      const isCrypto = exch === 'CRYPTO' || exch === 'BINANCE' || exch === 'DERIBIT' || seg === 'CRYPTO' || String(a.symbol || '').toUpperCase().endsWith('USDT') || horizon === 'ROLLING_24H'

      const clean = String(a.created_at || a.timestamp).replace(' IST', '').trim()
      const createdDate = new Date(clean)
      const now = new Date()
      if (!isNaN(createdDate.getTime())) {
        if (isCrypto || horizon === 'ROLLING_24H') {
          // 24x7 Continuous markets use 24-hour rolling expiry window
          if (now.getTime() - createdDate.getTime() >= 86_400_000) {
            return false
          }
        } else if (isExplicitIntraday && !isSwingOrPositional) {
          if (createdDate.toDateString() !== now.toDateString()) {
            return false
          }
        } else if (a.alert_type === 'GAMMA_BLAST' && createdDate.toDateString() !== now.toDateString()) {
          // Intraday Gamma Blasts expire at the close of trading session
          return false
        } else {
          // Multi-day horizon retention in TRADING DAYS (excluding weekends & holidays)
          const tradingDays = getTradingDaysBetween(createdDate, now)
          if (horizon === 'SWING_SHORT' && tradingDays > 7) {
            return false
          } else if (horizon === 'SWING_MID' && tradingDays > 25) {
            return false
          } else if ((horizon === 'LONG_TERM' || horizon === 'POSITIONAL') && tradingDays > 130) {
            return false
          } else if (horizon === 'MULTIBAGGER' && tradingDays > 520) {
            return false
          } else if (!isSwingOrPositional && tradingDays > 5) {
            return false
          }
        }
      }
    } catch (_) {}
  }

  return a.is_active !== undefined
    ? Boolean(a.is_active)
    : true
}

/**
 * Canonical 5-Tier Horizon & ETA Resolver (SSOT):
 * Maps setups across:
 *   - INTRADAY: ⏱️ Intraday Scalp / Day Trade (Cutoff: Today 15:15 IST / MCX 23:15 IST)
 *   - SWING_SHORT: ⚡ Short-Term Swing (2–5 Sessions)
 *   - SWING_MID: 📈 Mid-Term Swing (1–4 Weeks)
 *   - LONG_TERM / POSITIONAL: 🏛️ Long-Term Positional (1–6 Months)
 *   - MULTIBAGGER: 🚀 Multibagger Alpha (6–24 Months Compounding Runway)
 */
/**
 * Resolve effective-dated intraday square-off label (e.g. '23:15' MCX, '15:30' post-Dec-7 derivatives, '15:15' pre-Dec-7/cash).
 * Honors backend-supplied `session_close_ist` / `market_close_ist` metadata when present.
 */
function _resolveIntradayCutoffStr(alert, exch = 'NSE') {
  if (exch === 'MCX') return '23:15'
  const vmCutoff = alert?.vm?.intraday_cutoff_ist
  if (vmCutoff && typeof vmCutoff === 'string' && /^\d{2}:\d{2}$/.test(vmCutoff)) {
    return vmCutoff
  }
  const explicit = alert?.session_close_ist || alert?.market_close_ist
  if (explicit && typeof explicit === 'string') {
    const m = explicit.match(/(\d{2}:\d{2})/)
    if (m) return m[1]
  }
  const istDate = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })
  const isDeriv = typeof alert?.vm?.is_derivative === 'boolean'
    ? alert.vm.is_derivative
    : Boolean(alert?.contract_symbol || alert?.option_type || alert?.strike)
  if (isDeriv && istDate >= '2026-12-07') return '15:30'
  return '15:15'
}

export function resolveHorizonAndETA(alert) {
  if (!alert) {
    const defCutoff = _resolveIntradayCutoffStr(null, 'NSE')
    return {
      key: 'INTRADAY',
      label: 'INTRADAY',
      shortLabel: 'INTRADAY',
      icon: '⏱️',
      etaLabel: defCutoff,
      etaFull: `Today by ${defCutoff} IST`,
      compactBadge: `⏱️ INTRADAY • ${defCutoff}`,
      badgeClasses: 'bg-sky-500/15 text-sky-300 border-sky-500/30',
      etaClasses: 'bg-sky-500/10 text-sky-300 border-sky-500/20',
      tooltip: `Intraday Setup: Square-off by ${defCutoff} IST.`,
    }
  }

  const rawHorizon = String(alert.time_horizon || alert.timeHorizon || '').toUpperCase()
  const rawType = String(alert.alert_type || alert.alertType || '').toUpperCase()
  const exch = String(alert.exchange || 'NSE').toUpperCase()
  const isCrypto =
    exch === 'CRYPTO' ||
    exch === 'BINANCE' ||
    exch === 'DERIBIT' ||
    (alert.segment || '').toUpperCase() === 'CRYPTO' ||
    String(alert.symbol || '').toUpperCase().endsWith('USDT') ||
    String(alert.symbol || '').toUpperCase().endsWith('USDC') ||
    String(alert.symbol || '').toUpperCase().startsWith('CRYPTO:')

  let key = 'INTRADAY'
  if (rawHorizon === 'SCALP' || rawHorizon === 'INTRADAY_SCALP_ONLY' || rawHorizon === 'FAST_SCALP') {
    key = 'SCALP'
  } else if (rawHorizon === 'ROLLING_24H' || (isCrypto && (!rawHorizon || rawHorizon === 'INTRADAY'))) {
    key = 'ROLLING_24H'
  } else if (rawHorizon === 'MULTIBAGGER') {
    key = 'MULTIBAGGER'
  } else if (rawHorizon === 'LONG_TERM' || rawHorizon === 'POSITIONAL') {
    key = 'LONG_TERM'
  } else if (rawHorizon === 'SWING_MID') {
    key = 'SWING_MID'
  } else if (rawHorizon === 'SWING_SHORT' || rawHorizon === 'SWING') {
    key = 'SWING_SHORT'
  } else if (rawHorizon === 'INTRADAY') {
    key = isCrypto ? 'ROLLING_24H' : 'INTRADAY'
  } else if (rawType.includes('MULTIBAGGER')) {
    key = 'MULTIBAGGER'
  } else if (rawType.includes('STAGE_1_TO_2')) {
    const text = String((alert.headline || '') + ' ' + (alert.summary || '') + ' ' + (alert.alert_id || '')).toUpperCase()
    key = text.includes('MULTIBAGGER') ? 'MULTIBAGGER' : 'LONG_TERM'
  } else if (rawType.includes('SQUEEZE') || rawType.includes('RRG') || rawType.includes('PULLBACK')) {
    key = 'SWING_MID'
  } else if (rawType.includes('COILING') || rawType.includes('CIRCUIT') || rawType.includes('VCP')) {
    key = 'SWING_SHORT'
  } else if (rawType.includes('GAMMA') || rawType.includes('SPARK') || rawType.includes('ORB') || rawType.includes('CONTAGION')) {
    key = (alert.headline || '').toUpperCase().includes('SCALP') ? 'SCALP' : 'INTRADAY'
  } else if (rawHorizon) {
    key = rawHorizon
  }

  // Derive ETA
  let etaLabel = alert.eta_label || alert.etaLabel || null
  let etaFull = null

  if (isCrypto && (!etaLabel || etaLabel.includes('15:15') || etaLabel.includes('Today'))) {
    etaLabel = '24h'
    etaFull = '24h Rolling Window'
  } else if (!etaLabel) {
    if (key === 'MULTIBAGGER') {
      etaLabel = '6–24m'
      etaFull = '6–24 Months'
    } else if (key === 'LONG_TERM' || key === 'POSITIONAL') {
      etaLabel = '1–6m'
      etaFull = '1–6 Months'
    } else if (key === 'SWING_MID') {
      if (alert.expiry_date) {
        etaLabel = alert.dte ? `${alert.dte}d` : '1–4w'
        etaFull = alert.dte ? `${alert.dte}d (${alert.expiry_type || 'Monthly'} Exp)` : '1–4 Weeks'
      } else {
        etaLabel = '1–4w'
        etaFull = '1–4 Weeks'
      }
    } else if (key === 'SWING_SHORT') {
      if (alert.expiry_date) {
        etaLabel = alert.dte ? `${alert.dte}d` : '2–5d'
        etaFull = alert.dte ? `${alert.dte}d (${alert.expiry_type || 'Weekly'} Exp)` : '2–5 Sessions'
      } else {
        etaLabel = '2–5d'
        etaFull = '2–5 Sessions'
      }
    } else if (key === 'SCALP') {
      etaLabel = '15–45m'
      etaFull = '15–45 Minutes (Fast Scalp)'
    } else if (key === 'ROLLING_24H') {
      etaLabel = '24h'
      etaFull = '24h Rolling Window'
    } else {
      // INTRADAY
      const cutoffStr = _resolveIntradayCutoffStr(alert, exch)
      etaLabel = isCrypto ? '24h' : cutoffStr
      etaFull = isCrypto ? '24h Rolling Window' : `Today by ${cutoffStr} IST`
    }
  } else {
    etaFull = etaLabel
    if (isCrypto && (etaLabel.includes('15:15') || etaLabel.includes('15:30') || etaLabel.includes('Today'))) {
      etaLabel = '24h'
      etaFull = '24h Rolling Window'
    } else if (etaLabel.includes('Today')) {
      const mTime = etaLabel.match(/(\d{2}:\d{2})/)
      etaLabel = mTime ? mTime[1] : _resolveIntradayCutoffStr(alert, exch)
    } else if (etaLabel.includes('2–5 Sessions') || etaLabel.includes('2-5')) {
      etaLabel = '2–5d'
    } else if (etaLabel.includes('1–4 Weeks') || etaLabel.includes('1-4')) {
      etaLabel = '1–4w'
    } else if (etaLabel.includes('1–6 Months') || etaLabel.includes('1-6')) {
      etaLabel = '1–6m'
    } else if (etaLabel.includes('6–24 Months') || etaLabel.includes('6-24')) {
      etaLabel = '6–24m'
    } else if (etaLabel.includes('24h') || etaLabel.includes('Rolling')) {
      etaLabel = '24h'
      etaFull = '24h Rolling Window'
    }
  }

  // Token styles & metadata
  switch (key) {
    case 'SCALP':
      return {
        key: 'SCALP',
        label: 'SCALP',
        shortLabel: 'SCALP',
        icon: '⚡',
        etaLabel: etaLabel || '15–45m',
        etaFull: etaFull || '15–45 Minutes (Fast Scalp)',
        compactBadge: `⚡ SCALP • ${etaLabel || '15–45m'}`,
        badgeClasses: 'bg-amber-500/20 text-amber-300 border-amber-500/40 ring-1 ring-amber-500/20',
        etaClasses: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
        tooltip: 'High-Velocity Scalp: Fast momentum target (15–45m), mandatory square-off before 15:00 IST.',
      }
    case 'ROLLING_24H':
      return {
        key: 'ROLLING_24H',
        label: '24H ROLLING',
        shortLabel: '24H',
        icon: '🪙',
        etaLabel: etaLabel || '24h',
        etaFull: etaFull || '24h Rolling Window',
        compactBadge: `🪙 24H • ${etaLabel || '24h'}`,
        badgeClasses: 'bg-teal-500/20 text-teal-300 border-teal-500/40',
        etaClasses: 'bg-teal-500/10 text-teal-300 border-teal-500/30',
        tooltip: '24/7 Continuous Market: Rolling 24-hour expiration window.',
      }
    case 'MULTIBAGGER':
      return {
        key: 'MULTIBAGGER',
        label: 'MULTIBAGGER',
        shortLabel: 'MULTI',
        icon: '🚀',
        etaLabel,
        etaFull: etaFull || '6–24 Months',
        compactBadge: `🚀 MULTI • ${etaLabel}`,
        badgeClasses: 'bg-fuchsia-500/20 text-fuchsia-300 border-fuchsia-500/40 ring-1 ring-fuchsia-500/20 shadow-sm shadow-fuchsia-950/40',
        etaClasses: 'bg-fuchsia-500/10 text-fuchsia-300 border-fuchsia-500/30',
        tooltip: 'Multibagger Alpha: Fundamental compounding, CANSLIM acceleration, or Stage 2 breakout. Target ETA: 6–24 Months.',
      }
    case 'LONG_TERM':
    case 'POSITIONAL':
      return {
        key: 'LONG_TERM',
        label: 'LONG POSITIONAL',
        shortLabel: 'LONG',
        icon: '🏛️',
        etaLabel,
        etaFull: etaFull || '1–6 Months',
        compactBadge: `🏛️ LONG • ${etaLabel}`,
        badgeClasses: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/40',
        etaClasses: 'bg-indigo-500/10 text-indigo-300 border-indigo-500/30',
        tooltip: 'Long-Term Positional: Multi-quarter structural compounding. Target ETA: 1–6 Months.',
      }
    case 'SWING_MID':
      return {
        key: 'SWING_MID',
        label: 'MID SWING',
        shortLabel: 'MID',
        icon: '📈',
        etaLabel,
        etaFull: etaFull || '1–4 Weeks',
        compactBadge: `📈 MID • ${etaLabel}`,
        badgeClasses: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
        etaClasses: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/20',
        tooltip: 'Mid-Term Swing: Structural trend continuation & sector rotation. Target ETA: 1–4 Weeks.',
      }
    case 'SWING_SHORT':
      return {
        key: 'SWING_SHORT',
        label: 'SHORT SWING',
        shortLabel: 'SHORT',
        icon: '⚡',
        etaLabel,
        etaFull: etaFull || '2–5 Sessions',
        compactBadge: `⚡ SHORT • ${etaLabel}`,
        badgeClasses: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
        etaClasses: 'bg-amber-500/10 text-amber-300 border-amber-500/20',
        tooltip: 'Short-Term Swing: Volatility compression & momentum breakout. Target ETA: 2–5 Sessions.',
      }
    default: {
      const cutoffStr = _resolveIntradayCutoffStr(alert, exch)
      return {
        key: 'INTRADAY',
        label: 'INTRADAY',
        shortLabel: 'INTRADAY',
        icon: '⏱️',
        etaLabel,
        etaFull: etaFull || `Today by ${cutoffStr} IST`,
        compactBadge: `⏱️ INTRADAY • ${etaLabel}`,
        badgeClasses: 'bg-sky-500/15 text-sky-300 border-sky-500/30',
        etaClasses: 'bg-sky-500/10 text-sky-300 border-sky-500/20',
        tooltip: `Intraday Setup: Active for current session only. Hard square-off by ${cutoffStr} IST.`,
      }
    }
  }
}
