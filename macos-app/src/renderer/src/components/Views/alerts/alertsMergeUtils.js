import { parseAlertTimestampMs } from './alertHelpers'

export function isAllOrEmpty(val) {
  if (!val) return true
  if (typeof val === 'string') return val === 'ALL' || val === ''
  if (val instanceof Set) return val.size === 0 || val.has('ALL')
  if (Array.isArray(val)) return val.length === 0 || val.includes('ALL')
  return true
}

export function normalizeToSet(val) {
  if (!val) return new Set()
  if (val instanceof Set) return val
  if (Array.isArray(val)) return new Set(val.filter((v) => v !== 'ALL'))
  if (typeof val === 'string') return val === 'ALL' || val === '' ? new Set() : new Set([val])
  return new Set()
}

/**
 * In-place differential merger:
 * Updates existing alerts in-place preserving their array position and object reference
 * unless actual attributes changed. Prevents screen resets and re-renders.
 * Strictly avoids duplicates by alert_id.
 */

export function mergeAlertsInPlace(prevAlerts = [], freshAlerts = [], { reconcileMissing = false } = {}) {
  const sanitize = (list) =>
    (list || []).filter((a) => {
      if (!a || typeof a !== 'object') return false
      const sym = String(a.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
      return Boolean(sym && sym !== 'UNKNOWN' && sym !== '—')
    })

  const safePrev = sanitize(prevAlerts)
  const safeFresh = sanitize(freshAlerts)

  if (!safePrev || safePrev.length === 0) {
    const seen = new Set()
    return safeFresh.filter((a) => {
      const id = a.alert_id || a.id
      if (!id || seen.has(id)) return false
      seen.add(id)
      return true
    })
  }

  // Deduplicate freshAlerts by alert_id first
  const freshMap = new Map()
  for (const a of safeFresh) {
    const id = a.alert_id || a.id
    if (id && !freshMap.has(id)) {
      freshMap.set(id, a)
    }
  }

  let hasChanges = safePrev.length !== prevAlerts.length
  const updatedExisting = []
  const seenIds = new Set()
  const nowMs = Date.now()

  // 1. Update existing items in-place preserving their exact position & identity
  for (const oldItem of safePrev) {
    const id = oldItem.alert_id || oldItem.id
    if (!id || seenIds.has(id)) {
      hasChanges = true // Drop duplicate in prev
      continue
    }
    seenIds.add(id)

    const freshItem = freshMap.get(id)
    if (!freshItem) {
      if (reconcileMissing) {
        // Authoritative FULL backend snapshot: keep only < 90s in-flight SSE arrivals
        const recvMs = Number.isFinite(oldItem._receivedAtMs)
          ? oldItem._receivedAtMs
          : parseAlertTimestampMs(oldItem.created_at || oldItem.timestamp)
        if (recvMs == null || (nowMs - recvMs) >= 90_000) {
          hasChanges = true
          continue
        }
      }
      const horizon = String(oldItem.time_horizon || oldItem.timeHorizon || '').toUpperCase()
      const isExplicitIntraday = horizon === 'INTRADAY' || (oldItem.alert_type && (oldItem.alert_type.toUpperCase().includes('INTRADAY') || oldItem.alert_type.toUpperCase().includes('ORB') || oldItem.alert_type.toUpperCase().includes('SCALP')))
      const isSwingOrPositional =
        horizon.includes('SWING') ||
        horizon.includes('POSITIONAL') ||
        horizon.includes('LONG') ||
        horizon.includes('MULTIBAGGER') ||
        (oldItem.alert_type && (
          oldItem.alert_type.toUpperCase().includes('SWING') ||
          oldItem.alert_type.toUpperCase().includes('MULTIBAGGER') ||
          oldItem.alert_type.toUpperCase().includes('STAGE_1_TO_2')
        ))

      if (isExplicitIntraday && !isSwingOrPositional && (oldItem.created_at || oldItem.timestamp)) {
        try {
          const tsMs = parseAlertTimestampMs(oldItem.created_at || oldItem.timestamp)
          if (tsMs != null) {
            const todayIST = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).format(new Date())
            const createdIST = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).format(new Date(tsMs))
            if (createdIST !== todayIST) {
              hasChanges = true
              updatedExisting.push({
                ...oldItem,
                is_invalidated: true,
                is_archived: true,
                is_active: false,
                stage: 'EXPIRED',
                invalidation_reason: oldItem.invalidation_reason || `Intraday session expired (${oldItem.session_close_ist || 'session close'} cutoff reached). Trade closed.`
              })
              continue
            }
          }
        } catch (_) {}
      }
      // Item still exists locally
      updatedExisting.push(oldItem)
      continue
    }

    // Check if key fields changed (covers lifecycle, pricing, provenance, trailing, milestones)
    const isModified =
      oldItem.stage !== freshItem.stage ||
      oldItem.is_invalidated !== freshItem.is_invalidated ||
      oldItem.is_archived !== freshItem.is_archived ||
      oldItem.is_active !== freshItem.is_active ||
      oldItem.is_expired !== freshItem.is_expired ||
      oldItem.environment !== freshItem.environment ||
      oldItem.is_live !== freshItem.is_live ||
      oldItem.segment !== freshItem.segment ||
      oldItem.time_horizon !== freshItem.time_horizon ||
      oldItem.target_status !== freshItem.target_status ||
      oldItem.should_trail !== freshItem.should_trail ||
      oldItem.trailing_stop !== freshItem.trailing_stop ||
      oldItem.trailing_decision !== freshItem.trailing_decision ||
      oldItem.ltp !== freshItem.ltp ||
      oldItem.option_premium !== freshItem.option_premium ||
      oldItem.underlying_spot !== freshItem.underlying_spot ||
      oldItem.contract_symbol !== freshItem.contract_symbol ||
      oldItem.telegram_dispatched !== freshItem.telegram_dispatched ||
      oldItem.telegram_suppression_reason !== freshItem.telegram_suppression_reason ||
      oldItem.r_multiple !== freshItem.r_multiple ||
      oldItem.pnl_pct !== freshItem.pnl_pct ||
      oldItem.updated_at !== freshItem.updated_at ||
      oldItem.invalidation_reason !== freshItem.invalidation_reason ||
      oldItem.archived_at !== freshItem.archived_at ||
      oldItem.summary !== freshItem.summary ||
      oldItem.headline !== freshItem.headline ||
      (oldItem.achieved_milestones || []).length !== (freshItem.achieved_milestones || []).length ||
      Boolean(oldItem.metrics?.post_mortem) !== Boolean(freshItem.metrics?.post_mortem) ||
      JSON.stringify(oldItem.metrics?.scrutiny) !== JSON.stringify(freshItem.metrics?.scrutiny)

    if (isModified) {
      hasChanges = true
      updatedExisting.push({ ...oldItem, ...freshItem })
    } else {
      // Keep exact same object reference! Prevents unnecessary React child re-renders
      updatedExisting.push(oldItem)
    }
  }

  // 2. Identify newly created alerts not in prev
  const brandNewAlerts = []
  for (const [id, f] of freshMap.entries()) {
    if (!seenIds.has(id)) {
      brandNewAlerts.push(f)
      hasChanges = true
    }
  }

  // If no changes at all, return the EXACT previous array reference!
  // React will do ZERO re-renders!
  if (!hasChanges && updatedExisting.length === prevAlerts.length) {
    return prevAlerts
  }

  return [...brandNewAlerts, ...updatedExisting]
}

