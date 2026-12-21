import { create } from 'zustand'
import { isTestOrSimAlert, isAlertActive, getCanonicalLotSize, parseAlertTimestampMs } from '../components/Views/alerts/alertHelpers'
import { getBaseUrl, useChatStore } from './chatStore'
import { createVisibilityInterval } from '../utils/visibilityPoll'

const STORAGE_KEY = 'chanakya_notifications_v1'
// Singleton polling interval — only ONE interval runs across the entire app
let _pollTimer = null
let _callFn = null
const MAX_NOTIFICATIONS = 300

// Safe localStorage loader with prior-day intraday expiration sanitization and test alert pruning
function loadStoredNotifications() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    // Sanitize any legacy test/sim alerts and corrupted UNKNOWN/empty records right upon initial load!
    const sanitized = parsed.filter((item) => {
      if (!item || typeof item !== 'object') return false
      if (isTestOrSimAlert(item)) return false
      const sym = String(item.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
      if (!sym || sym === 'UNKNOWN' || sym === '—') return false
      return true
    })
    if (sanitized.length !== parsed.length) {
      try {
        localStorage.setItem(STORAGE_KEY, JSON.stringify(sanitized.slice(0, MAX_NOTIFICATIONS)))
      } catch (_) {}
    }
    const now = new Date()
    return sanitized.map((item) => {
      const normalized = normalizeNotification(item)
      if (normalized) item = normalized
      const isIntraday = item.time_horizon === 'INTRADAY' || item.timeHorizon === 'INTRADAY'
      const isSwingOrPositional = ['SWING_SHORT', 'SWING_MID', 'POSITIONAL', 'LONG_TERM', 'MULTIBAGGER'].includes(item.time_horizon || item.timeHorizon)
      const isGammaOrZeroDte = (item.alert_type || '').includes('GAMMA') || (item.alert_type || '').includes('0DTE')
      const exch = String(item.exchange || '').toUpperCase()
      const seg = String(item.segment || item.metrics?.segment || '').toUpperCase()
      const isCrypto = exch === 'CRYPTO' || exch === 'BINANCE' || exch === 'DERIBIT' || seg === 'CRYPTO' || String(item.symbol || '').toUpperCase().endsWith('USDT')
      const timeStr = item.created_at || item.timestamp

      if (timeStr) {
        try {
          const tsMs = parseAlertTimestampMs(timeStr)
          if (tsMs != null) {
            const d = new Date(tsMs)
            const ageDays = (now.getTime() - tsMs) / 86_400_000
            if (isCrypto) {
              if (ageDays >= 1) {
                return {
                  ...item,
                  is_invalidated: true,
                  isInvalidated: true,
                  is_active: false,
                  stage: 'EXPIRED',
                  invalidation_reason: item.invalidation_reason || '24x7 Crypto session expired (24h rolling limit reached). Trade closed.'
                }
              }
            } else if ((isIntraday || isGammaOrZeroDte) && d.toDateString() !== now.toDateString()) {
              return {
                ...item,
                is_invalidated: true,
                isInvalidated: true,
                is_active: false,
                stage: 'EXPIRED',
                invalidation_reason: item.invalidation_reason || 'Session expired (market cutoff reached). Trade closed.'
              }
            } else if (ageDays > 5) {
              return {
                ...item,
                is_invalidated: true,
                isInvalidated: true,
                is_active: false,
                stage: 'EXPIRED',
                invalidation_reason: item.invalidation_reason || 'Signal window exceeded (5-day limit). Trade closed.'
              }
            }
          }
        } catch (_) {}
      }

      if (item.expiry_date) {
        try {
          const exp = new Date(item.expiry_date)
          if (!isNaN(exp.getTime())) {
            const today = new Date()
            today.setHours(0, 0, 0, 0)
            if (exp < today) {
              return {
                ...item,
                is_invalidated: true,
                isInvalidated: true,
                is_active: false,
                stage: 'EXPIRED',
                invalidation_reason: item.invalidation_reason || `Contract expired (${item.expiry_date}).`
              }
            }
          }
        } catch (_) {}
      }

      return item
    })
  } catch (_) {
    return []
  }
}

// Safe debounced persistence — avoids synchronous JSON.stringify/localStorage stalls on hot SSE/poll updates
let _saveTimer = null
let _pendingSaveItems = null

function _flushSaveNotifications() {
  if (_pendingSaveItems === null) return
  const snapshot = _pendingSaveItems
  _pendingSaveItems = null
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(snapshot.slice(0, MAX_NOTIFICATIONS)))
  } catch (_) {}
}

function saveNotifications(items, { immediate = false } = {}) {
  _pendingSaveItems = Array.isArray(items) ? items : []
  if (_saveTimer !== null) {
    clearTimeout(_saveTimer)
    _saveTimer = null
  }
  if (immediate || typeof window === 'undefined') {
    _flushSaveNotifications()
    return
  }
  _saveTimer = setTimeout(() => {
    _saveTimer = null
    if (typeof window.requestIdleCallback === 'function') {
      window.requestIdleCallback(() => _flushSaveNotifications(), { timeout: 500 })
    } else {
      _flushSaveNotifications()
    }
  }, 400)
}

if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
  window.addEventListener('beforeunload', _flushSaveNotifications)
}

/**
 * Normalizes alert payloads into a consistent, institutional notification structure.
 * Returns null if the payload is missing, invalid, or lacks a verifiable symbol.
 */
export function normalizeNotification(rawPayload) {
  if (!rawPayload) return null
  // Defensive unwrapping: support root-level, nested .alert, or nested .data payloads
  const payload = (rawPayload && typeof rawPayload === 'object' && (rawPayload.alert || rawPayload.data))
    ? { ...(rawPayload.alert || rawPayload.data), ...rawPayload }
    : rawPayload
  if (!payload || typeof payload !== 'object') return null

  const cleanSym = String(payload.symbol || payload.alert?.symbol || payload.data?.symbol || '')
    .replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '')
    .trim()
    .toUpperCase()

  // Strict invariant: Never mint an alert with UNKNOWN or missing symbol
  if (!cleanSym || cleanSym === 'UNKNOWN' || cleanSym === '—') {
    return null
  }

  const now = new Date()
  const id = payload.id || payload.alert_id || payload.alert?.alert_id || payload.data?.alert_id || `notif_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`
  const isTest = payload.environment === 'TEST' || payload.is_live === false
  const isInvalidated = payload.is_invalidated === true || payload.stage === 'INVALIDATED'
  const isTarget = payload.is_target === true || payload.stage === 'T1_ACHIEVED' || payload.stage === 'TARGET_ACHIEVED' || payload.target_achieved === true
  const isTrail = payload.is_trail === true || payload.stage === 'TRAILING_UPDATE'

  const plan = payload.actionable_plan || {}
  const tradePlan = plan.trade_plan || {}
  const optPlan = plan.option_plan || null

  const text = `${payload.headline || ''} ${payload.summary || ''} ${payload.contract_symbol || ''} ${payload.contract || ''}`

  // Robust Strike & Option Type extraction across standard exchange contract formats
  let optType = payload.option_type || (payload.contract_symbol?.endsWith('PE') ? 'PE' : payload.contract_symbol?.endsWith('CE') ? 'CE' : null)
  let strikeNum = payload.strike ? Number(String(payload.strike).replace(/[^0-9.-]/g, '')) : null
  if (!strikeNum || !optType) {
    const optMatch = text.match(/(\d{4,6})\s*(CE|PE)\b/i)
    if (optMatch) {
      if (!strikeNum) strikeNum = Number(optMatch[1])
      if (!optType) optType = optMatch[2].toUpperCase()
    }
  }

  // Defined-Risk Neutral Corridor extraction
  const condorCorridor = payload.hedged_spread?.profit_corridor ||
    payload.actionable_plan?.profit_corridor ||
    payload.condor_corridor ||
    payload.profit_corridor ||
    (payload.metrics?.short_put_strike && payload.metrics?.short_call_strike ? `₹${Number(payload.metrics.short_put_strike).toLocaleString('en-IN')} – ₹${Number(payload.metrics.short_call_strike).toLocaleString('en-IN')}` : null) ||
    text.match(/Corridor\s*\[([^\]]+)\]/i)?.[1] ||
    text.match(/Safe corridor\s*(₹?[\d,]+(?:\.\d+)?\s*(?:to|–|-)\s*₹?[\d,]+(?:\.\d+)?)/i)?.[1] ||
    null

  let spotNum = payload.underlying_spot ? Number(payload.underlying_spot) : (payload.spot ? Number(payload.spot) : null)
  if (!spotNum) {
    const spotMatch = text.match(/(?:Spot|Coiling at|@)\s*₹?([0-9,.]+)/i)
    if (spotMatch) {
      const v = Number(spotMatch[1].replace(/,/g, ''))
      if (v > 1000) spotNum = v
    }
  }

  const isOption = Boolean(optType || payload.contract_symbol?.endsWith('PE') || payload.contract_symbol?.endsWith('CE') || payload.derivative_type === 'OPTION' || payload.derivative_type === 'OPTIONS')
  const rawLtp = payload.ltp ? Number(String(payload.ltp).replace(/[^0-9.-]/g, '')) : null
  const isSpotLeak = isOption && rawLtp != null && (
    rawLtp > 5000 ||
    (spotNum != null && spotNum > 0 && Math.abs(rawLtp - spotNum) / spotNum < 0.005)
  )
  // Never copy underlying index/equity spot LTP into option_premium when the alert has no option contract.
  let premiumNum = isOption
    ? (payload.option_premium != null && Number(payload.option_premium) > 0
        ? Number(payload.option_premium)
        : (payload.premium != null && Number(payload.premium) > 0
            ? Number(payload.premium)
            : (isSpotLeak ? null : rawLtp)))
    : null
  const ltpNum = isSpotLeak ? null : rawLtp

  const parseN = (val) => {
    if (val == null) return null
    if (typeof val === 'number') return isNaN(val) ? null : val
    const m = String(val).replace(/,/g, '').match(/[-+]?[0-9]+(?:\.[0-9]+)?/)
    return m ? Number(m[0]) : null
  }

  let slNum = parseN(optPlan?.sl_premium) || parseN(tradePlan.invalidation_stop) || parseN(payload.stop_loss) || parseN(payload.sl) || parseN(plan.stop_loss) || parseN(plan.invalidation_stop)
  let entryNum = parseN(optPlan?.entry_premium) || parseN(tradePlan.entry_price) || parseN(payload.trigger_level) || parseN(payload.entry_price) || parseN(payload.entry) || parseN(plan.entry_price) || parseN(plan.trigger_level) || (premiumNum || ltpNum)
  let t1Num = parseN(optPlan?.t1_premium) || parseN(tradePlan.target_1) || parseN(payload.target_level) || parseN(payload.target_1) || parseN(payload.t1) || parseN(plan.target_1)
  let t2Num = parseN(optPlan?.t2_premium) || parseN(tradePlan.target_2) || parseN(payload.target_2) || parseN(payload.t2) || parseN(plan.target_2)
  let t3Num = parseN(optPlan?.t3_premium) || parseN(tradePlan.target_3) || parseN(payload.target_3) || parseN(payload.t3) || parseN(plan.target_3)

  // Robust Text Fallbacks for missing levels
  if (condorCorridor || text.includes('CONDOR') || text.includes('Iron Condor') || payload.alert_type === 'DEFINED_RISK_NEUTRAL') {
    const effLot = getCanonicalLotSize(cleanSym, payload.lot_size || payload.metrics?.lot_size, payload.expiry_date || optPlan?.expiry_date) || 1
    const credMatch = text.match(/(?:Credit|collects)\s*₹?([0-9,.]+)/i)
    const rawCredit = credMatch ? parseN(credMatch[1]) : (payload.metrics?.net_credit || payload.hedged_spread?.net_cashflow || parseN(payload.entry_price) || parseN(payload.entry) || null)
    if (rawCredit != null) {
      entryNum = (rawCredit > 1000 && effLot > 1) ? Math.round((rawCredit / effLot) * 100) / 100 : rawCredit
      const lossMatch = text.match(/(?:Capped max loss|Max Loss)\s*₹?([0-9,.]+)/i)
      const rawLoss = lossMatch ? parseN(lossMatch[1]) : (payload.metrics?.max_loss || payload.hedged_spread?.max_loss || parseN(payload.stop_loss) || parseN(payload.sl) || null)
      if (rawLoss != null) {
        slNum = (rawLoss > 1000 && effLot > 1) ? Math.round((rawLoss / effLot) * 100) / 100 : rawLoss
      }
      // Never synthesize client-side fallback targets (e.g. entry * 0.5); preserve backend/parsed levels only
    }
  } else {
    if (!entryNum) {
      const entryMatch = text.match(/(?:Buy above|ignited at|Coiling at|@|Entry:\s*₹?)\s*₹?([0-9,.]+)/i)
      if (entryMatch) entryNum = parseN(entryMatch[1])
    }
    if (!slNum) {
      const slMatch = text.match(/(?:SL|Stop-Loss|invalidation at)\s*₹?([0-9,.]+)/i)
      if (slMatch) slNum = parseN(slMatch[1])
    }
    if (!t1Num) {
      const t1Match = text.match(/(?:T1(?:\s*\([^)]+\))?|Target 1)\s*₹?([0-9,.]+)/i)
      if (t1Match) t1Num = parseN(t1Match[1])
    }
    if (!t2Num) {
      const t2Match = text.match(/(?:T2(?:\s*\([^)]+\))?|Target 2)\s*₹?([0-9,.]+)/i)
      if (t2Match) t2Num = parseN(t2Match[1])
    }
    if (!t3Num) {
      const t3Match = text.match(/(?:Runner|T3(?:\s*\([^)]+\))?|Target 3)\s*₹?([0-9,.]+)/i)
      if (t3Match) t3Num = parseN(t3Match[1])
    }
  }

  const rawTime = payload.created_at || payload.timestamp || payload.triggered_at || now.toISOString()
  const isIntradayType = Boolean(
    payload.alert_type &&
    (payload.alert_type.toUpperCase().includes('INTRADAY') ||
     payload.alert_type.toUpperCase().includes('GAMMA') ||
     payload.alert_type.toUpperCase().includes('OPTIONS_MOMENTUM') ||
     payload.alert_type.toUpperCase().includes('SCALP') ||
     payload.alert_type.toUpperCase().includes('ORB'))
  )
  const timeHorizon =
    payload.time_horizon ||
    payload.timeHorizon ||
    (isIntradayType ? 'INTRADAY' : (tradePlan?.timeframe?.toUpperCase().includes('SWING') ? 'SWING_MID' : 'INTRADAY'))

  return {
    ...payload,
    id,
    alert_id: id,
    symbol: cleanSym,
    contract_symbol: payload.contract_symbol || null,
    exchange: payload.exchange || 'NSE',
    segment: payload.segment || null,
    strike: strikeNum,
    option_type: optType,
    direction: payload.direction || (payload.headline?.includes('BULL') ? 'BULLISH' : 'BEARISH'),
    alert_type: payload.alert_type || 'ALERT',
    stage: payload.stage || (isInvalidated ? 'INVALIDATED' : isTarget ? 'TARGET_ACHIEVED' : isTrail ? 'TRAILING_UPDATE' : payload.is_archived ? 'EXPIRED' : 'ACTIVE'),
    time_horizon: timeHorizon,
    timeHorizon: timeHorizon,
    is_active: payload.is_active !== undefined ? Boolean(payload.is_active) : isAlertActive(payload),
    is_archived: Boolean(payload.is_archived || payload.isArchived),
    is_expired: Boolean(payload.is_expired || payload.isExpired),
    is_invalidated: isInvalidated,
    invalidation_reason: payload.invalidation_reason || null,
    invalidated_at: payload.invalidated_at || null,
    archived_at: payload.archived_at || null,
    archive_reason: payload.archive_reason || null,
    target_status: payload.target_status || 'PENDING',
    achieved_milestones: payload.achieved_milestones || [],
    is_target: isTarget,
    is_trail: isTrail,
    is_test: Boolean(payload.is_test || isTest),
    spot: spotNum,
    premium: premiumNum,
    ltp: ltpNum,
    entry: entryNum,
    sl: slNum,
    t1: t1Num,
    t2: t2Num,
    t3: t3Num,
    trigger_level: payload.trigger_level != null ? payload.trigger_level : entryNum,
    stop_loss: payload.stop_loss != null ? payload.stop_loss : slNum,
    target_level: payload.target_level != null ? payload.target_level : t1Num,
    target_1: payload.target_1 != null ? payload.target_1 : t1Num,
    target_2: payload.target_2 != null ? payload.target_2 : t2Num,
    target_3: payload.target_3 != null ? payload.target_3 : t3Num,
    underlying_spot: payload.underlying_spot != null ? payload.underlying_spot : spotNum,
    option_premium: payload.option_premium != null ? payload.option_premium : (isOption ? premiumNum : null),
    hedged_spread: payload.hedged_spread || plan.hedged_spread || payload.metrics?.hedged_spread || null,
    derivative_type: payload.derivative_type || (isOption ? 'OPTION' : (condorCorridor ? 'SPREAD' : null)),
    initial_entry_premium: payload.initial_entry_premium != null ? payload.initial_entry_premium : (isOption ? entryNum : null),
    initial_stop_loss: payload.initial_stop_loss || slNum,
    condor_corridor: condorCorridor,
    profit_corridor: condorCorridor,
    confidence: Number(payload.confidence || payload.metrics?.scrutiny?.score || 75),
    headline: payload.headline || `${cleanSym} ${payload.alert_type || 'Signal'}`,
    summary: payload.invalidation_reason || payload.trailing_rationale || payload.summary || payload.message || payload.description || '',
    lot_size: payload.lot_size || payload.metrics?.lot_size || null,
    expiry_date: payload.expiry_date || null,
    metrics: payload.metrics || {},
    actionable_plan: plan,
    rawPayload: payload,
    created_at: payload.created_at || rawTime,
    timestamp: rawTime,
    _receivedAtMs: rawPayload._receivedAtMs ?? payload._receivedAtMs ?? Date.now(),
    read: false,
  }
}

const initialNotifications = loadStoredNotifications()

export const useNotificationStore = create((set, get) => ({
  notifications: initialNotifications,
  unreadCount: initialNotifications.filter((n) => !n.read).length,
  isDropdownOpen: false,
  selectedNotification: null,

  isLoading: false,
  lastSyncedAt: null,
  serverCounts: null,
  setIsLoading: (isLoading) => set({ isLoading }),

  setDropdownOpen: (isOpen) => set({ isDropdownOpen: isOpen }),
  toggleDropdown: () => set((s) => ({ isDropdownOpen: !s.isDropdownOpen })),

  setSelectedNotification: (notif) => set({ selectedNotification: notif }),

  syncRecentAlerts: (rawList, counts = null) => {
    if (!Array.isArray(rawList)) return
    const normalized = rawList
      .map((item) => normalizeNotification(item))
      .filter(Boolean)
      .filter((item) => !isTestOrSimAlert(item))

    set((s) => {
      const existingMap = new Map(s.notifications.map((n) => [n.id, n]))
      const merged = []

      for (const item of normalized) {
        if (existingMap.has(item.id)) {
          // Preserve local read state and user modifications
          const existing = existingMap.get(item.id)
          merged.push({ ...item, read: existing.read })
          existingMap.delete(item.id)
        } else {
          merged.push(item)
        }
      }

      // Preserve only recently received in-flight SSE alerts (< 90s) not yet captured in backend snapshot
      const nowMs = Date.now()
      for (const rem of existingMap.values()) {
        const tsMs = Number.isFinite(rem._receivedAtMs)
          ? rem._receivedAtMs
          : parseAlertTimestampMs(rem.created_at || rem.timestamp)
        if (tsMs != null) {
          const ageMs = nowMs - tsMs
          if (ageMs >= -5_000 && ageMs < 90_000) {
            merged.push(rem)
          }
        }
      }

      // Sort newest-first based on IST-aware parsed timestamp / created_at
      merged.sort((a, b) => {
        const timeA = parseAlertTimestampMs(a.created_at || a.timestamp) || 0
        const timeB = parseAlertTimestampMs(b.created_at || b.timestamp) || 0
        return timeB - timeA
      })

      const next = merged.slice(0, MAX_NOTIFICATIONS)
      saveNotifications(next)
      return {
        notifications: next,
        unreadCount: next.filter((n) => !n.read).length,
        serverCounts: counts || s.serverCounts,
        lastSyncedAt: new Date().toISOString(),
        isLoading: false,
      }
    })
  },

  updateAlertArchived: (alertId, isArchived) => {
    if (!alertId) return
    set((s) => {
      const next = s.notifications.map((n) =>
        (n.id === alertId || n.alert_id === alertId)
          ? {
              ...n,
              is_archived: isArchived,
              isArchived: isArchived,
              is_active: !isArchived && isAlertActive({ ...n, is_archived: false, isArchived: false }),
            }
          : n
      )
      saveNotifications(next)
      return { notifications: next }
    })
  },

  archiveAllInvalidated: () => {
    set((s) => {
      const next = s.notifications.map((n) =>
        (n.is_invalidated || n.stage === 'INVALIDATED')
          ? {
              ...n,
              is_archived: true,
              isArchived: true,
              is_active: false,
            }
          : n
      )
      saveNotifications(next)
      return { notifications: next }
    })
  },

  addNotification: (rawPayload) => {
    const item = normalizeNotification(rawPayload)
    if (!item) return

    set((s) => {
      // Avoid duplicate alert by ID or exact same contract + timestamp
      const existingIdx = s.notifications.findIndex((n) => n.id === item.id)
      let next
      if (existingIdx >= 0) {
        next = [...s.notifications]
        const prev = next[existingIdx]
        const lifecycleChanged =
          prev.stage !== item.stage ||
          Boolean(prev.is_invalidated) !== Boolean(item.is_invalidated) ||
          (prev.target_status || 'PENDING') !== (item.target_status || 'PENDING')
        next[existingIdx] = { ...prev, ...item, read: lifecycleChanged ? false : prev.read }
      } else {
        next = [item, ...s.notifications].slice(0, MAX_NOTIFICATIONS)
      }
      saveNotifications(next)
      return {
        notifications: next,
        unreadCount: next.filter((n) => !n.read).length,
      }
    })
  },

  markAsRead: (id) => {
    set((s) => {
      const next = s.notifications.map((n) => (n.id === id ? { ...n, read: true } : n))
      saveNotifications(next)
      return {
        notifications: next,
        unreadCount: next.filter((n) => !n.read).length,
      }
    })
  },

  markAllAsRead: () => {
    set((s) => {
      const next = s.notifications.map((n) => ({ ...n, read: true }))
      saveNotifications(next)
      return {
        notifications: next,
        unreadCount: 0,
      }
    })
  },

  removeNotification: (id) => {
    set((s) => {
      const next = s.notifications.filter((n) => n.id !== id)
      saveNotifications(next)
      return {
        notifications: next,
        unreadCount: next.filter((n) => !n.read).length,
        selectedNotification: s.selectedNotification?.id === id ? null : s.selectedNotification,
      }
    })
  },

  clearAll: () => {
    saveNotifications([], { immediate: true })
    set({
      notifications: [],
      unreadCount: 0,
      selectedNotification: null,
    })
  },

  purgeTestAlerts: () => {
    set((s) => {
      const next = s.notifications.filter((n) => !isTestOrSimAlert(n))
      saveNotifications(next)
      return {
        notifications: next,
        unreadCount: next.filter((n) => !n.read).length,
      }
    })
  },

  /**
   * Fetches alerts from the backend using the provided `call` function and
   * merges them into the store. Safe to call concurrently — uses a guard flag.
   */
  fetchAlerts: async (call, isManual = false) => {
    const fn = call || _callFn
    if (!fn) return
    const state = useNotificationStore.getState()
    if (state.isLoading) return // skip if a fetch is already in-flight
    if (isManual) set({ isLoading: true })
    try {
      let list = null
      let counts = null
      try {
        const res = await fn('/skills/alerts/auto/list', { view_mode: 'ALL', limit: 300 })
        if (res && typeof res === 'object' && 'data' in res && Array.isArray(res.data)) {
          list = res.data
          counts = res.counts || null
        } else if (Array.isArray(res)) {
          list = res
        }
      } catch (_callErr) {
        // Vite browser dev fallback — sidecar IPC unavailable
        try {
          const controller = new AbortController()
          const timer = setTimeout(() => controller.abort(), 8000)
          try {
            const directRes = await fetch(`${getBaseUrl(useChatStore.getState().port)}/skills/alerts/auto/list`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ view_mode: 'ALL', limit: 300 }),
              signal: controller.signal,
            })
            if (directRes.ok) {
              const data = await directRes.json()
              if (data && typeof data === 'object' && 'data' in data && Array.isArray(data.data)) {
                list = data.data
                counts = data.counts || null
              } else if (Array.isArray(data)) {
                list = data
              }
            }
          } finally {
            clearTimeout(timer)
          }
        } catch (_netErr) {
          // Backend offline or reloading; fallback gracefully without logging uncaught error
        }
      }
      if (Array.isArray(list)) {
        useNotificationStore.getState().syncRecentAlerts(list, counts)
      }
    } catch (err) {
      console.error('[notificationStore] fetchAlerts error:', err)
    } finally {
      if (isManual) set({ isLoading: false })
    }
  },

  /**
   * Starts the singleton background polling loop (30s interval).
   * Idempotent — calling it multiple times is safe; only one timer ever runs.
   * @param {Function} call - the useAPI `call` function
   */
  startPolling: (call) => {
    if (call) _callFn = call
    if (_pollTimer !== null) return // already running
    // Immediate first fetch (silent)
    useNotificationStore.getState().fetchAlerts(_callFn || call, false)
    _pollTimer = createVisibilityInterval(() => {
      useNotificationStore.getState().fetchAlerts(_callFn, false)
    }, 30_000)
  },

  /**
   * Stops the singleton polling loop. Call on app unmount or broker disconnect.
   */
  stopPolling: () => {
    if (_pollTimer !== null) {
      _pollTimer()
      _pollTimer = null
    }
  },
}))
