import React, {
  createContext,
  memo,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'
import { useAPI } from '../../hooks/useAPI'
import { useChatStore } from '../../store/chatStore'
import { useNotificationStore } from '../../store/notificationStore'
import UnavailableState from '../Common/UnavailableState'
import MultiSelectDropdown from '../Common/MultiSelectDropdown'
import SmartSearchBox from '../Common/SmartSearchBox'
import { parseSearchQuery, matchesSmartSearchAlert } from '../../utils/smartSearchParser'
import MoversAutopsyPanel from './MoversAutopsyPanel'
import AlertRoutingModal from '../Modals/AlertRoutingModal'
import { createVisibilityInterval } from '../../utils/visibilityPoll'

import {
  LiveSpotsCtx,
  LiveSpotsProvider,
  useLiveSpot,
  extractQuotes,
  TYPE_STYLE,
  getAlertStyle,
  AUTO_TYPE_STYLE,
  getCanonicalLotSize,
  convictionEmoji,
  getStaleness,
  playTerminalChime,
  MCX_COMMODITY_SYMBOLS,
  CDS_CURRENCY_SYMBOLS,
  NSE_INDEX_SYMBOLS,
  classifyAlertSegment,
  classifyExecutionVehicle,
  formatExpiryDetails,
  computeNextExpiryOpportunity,
  computeExecutionLevels,
  RRMiniBar,
  MilestoneDots,
  TelegramPreflightModal,
  AlertCompactRow,
  AlertTriageCard,
  AlertTableView,
  TradeExecutionMatrix,
  PredatoryPipelineDrawer,
  isTestOrSimAlert,
  resolveAlertProvenance,
  isAlertActive,
  resolveAlertLifecycle,
  resolveHorizonAndETA,
  formatAlertTriggerTime,
  parseAlertTimestampMs,
} from './alerts'
import DepthLadderWidget from '../Widgets/DepthLadderWidget'

import { isAllOrEmpty, normalizeToSet, mergeAlertsInPlace } from './alerts/alertsMergeUtils'
import AutoAlertCard from './alerts/AutoAlertCard'
import InstitutionalTradeInspector from './alerts/InstitutionalTradeInspector'
import { ManualAlertCard, CreateAlertPanel } from './alerts/ManualAlertComponents'
import VirtualizedCardList from '../UI/VirtualizedCardList'

// Institutional active validation check re-exported from canonical alertHelpers
export { isAlertActive }

function AlertsViewInner({ onOpenOrderTicket, defaultDensity = 'expanded' }) {
  const { call } = useAPI()
  const callRef = useRef(call)
  const sendDraft = useChatStore((s) => s.sendDraft)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const brokerStatuses = useChatStore((s) => s.brokerStatuses)
  const brokerStatusReady = useChatStore((s) => s.brokerStatusReady)

  // Active tab: 'auto' (Live Auto-Alerts) vs 'manual' (User Price Alerts)
  const [activeTab, setActiveTab] = useState('auto')

  // Auto alerts state & view mode ('ACTIVE' default: clutter-free valid active trades | 'ARCHIVED' | 'ALL')
  const [autoViewMode, setAutoViewMode] = useState('ACTIVE')
  const [cleaning, setCleaning] = useState(false)
  const [purging, setPurging] = useState(false)
  const [cleanupNotice, setCleanupNotice] = useState(null)
  const [archiving, setArchiving] = useState(null)
  const [autoAlerts, setAutoAlerts] = useState(() => {
    try {
      const storeItems = useNotificationStore.getState().notifications || []
      const autoFromStore = storeItems.filter(
        (n) => {
          if (!n || !n.alert_type) return false
          if (['PRICE', 'TECHNICAL', 'CONDITIONAL'].includes(n.alert_type) || isTestOrSimAlert(n)) return false
          const sym = String(n.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
          return Boolean(sym && sym !== 'UNKNOWN' && sym !== '—')
        }
      )
      return autoFromStore
    } catch (_) {
      return []
    }
  })
  const [serverCounts, setServerCounts] = useState(null)
  const [autoLoading, setAutoLoading] = useState(() => {
    try {
      const storeItems = useNotificationStore.getState().notifications || []
      return storeItems.length === 0
    } catch (_) {
      return true
    }
  })
  const [scanning, setScanning] = useState(false)
  const [scanningSwing, setScanningSwing] = useState(false)
  const [testing, setTesting] = useState(false)
  const [showTools, setShowTools] = useState(false) // Unified maintenance + simulation dropdown
  const toolsMenuRef = useRef(null)

  // Dismiss Tools dropdown when clicking outside or pressing Escape
  useEffect(() => {
    if (!showTools) return
    const handleClickOutside = (e) => {
      if (toolsMenuRef.current && !toolsMenuRef.current.contains(e.target)) {
        setShowTools(false)
      }
    }
    const handleKeyDown = (e) => {
      if (e.key === 'Escape') {
        setShowTools(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    document.addEventListener('touchstart', handleClickOutside)
    document.addEventListener('keydown', handleKeyDown)
    return () => {
      document.removeEventListener('mousedown', handleClickOutside)
      document.removeEventListener('touchstart', handleClickOutside)
      document.removeEventListener('keydown', handleKeyDown)
    }
  }, [showTools])

  const [searchQuery, setSearchQuery] = useState('')
  const [selectedDirection, setSelectedDirection] = useState('ALL') // ALL | BULLISH | BEARISH
  const [selectedVehicle, setSelectedVehicle] = useState('ALL') // ALL | NAKED_CALL | NAKED_PUT | HEDGED_SPREAD | RATIO_SPREAD | FUTURES | SPOT_CASH | CRYPTO_SPOT
  // Multi-select allowed segments: set of 'FNO_INDEX' | 'FNO_STOCK' | 'EQUITY' | 'COMMODITY' | 'CURRENCY' | 'CRYPTO'
  const ALL_CANONICAL_SEGMENTS = useMemo(() => ['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO'], [])

  const [selectedSegments, setSelectedSegments] = useState(() => {
    try {
      const saved = localStorage.getItem('chanakya_selected_segments')
      if (saved) {
        const parsed = JSON.parse(saved)
        if (Array.isArray(parsed) && parsed.length > 0) {
          const s = new Set()
          for (const item of parsed) {
            if (item === 'FNO' || item === 'F&O') {
              s.add('FNO_INDEX')
              s.add('FNO_STOCK')
            } else if (['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO'].includes(item)) {
              s.add(item)
            }
          }
          if (s.size > 0) return s
        }
      }
    } catch (_) {}
    return new Set(['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO'])
  })
  const [showRoutingModal, setShowRoutingModal] = useState(false)

  const ALL_SEGMENTS_LIST = ['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO']
  const isAllSegmentsSelected = selectedSegments.size === 6
  const selectedSegment = isAllSegmentsSelected ? 'ALL' : (selectedSegments.size === 1 ? Array.from(selectedSegments)[0] : 'CUSTOM')

  const connectedBrokers = useMemo(() => {
    return Object.entries(brokerStatuses || {}).filter(([, b]) => b.authenticated)
  }, [brokerStatuses])
  const hasActiveBrokerSession = connectedBrokers.length > 0

  const setSelectedSegment = useCallback((val) => {
    if (val === 'ALL') {
      const all = new Set(['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO'])
      setSelectedSegments(all)
      try { localStorage.setItem('chanakya_selected_segments', JSON.stringify([...all])) } catch (_) {}
    } else if (val === 'FNO') {
      const fno = new Set(['FNO_INDEX', 'FNO_STOCK'])
      setSelectedSegments(fno)
      try { localStorage.setItem('chanakya_selected_segments', JSON.stringify([...fno])) } catch (_) {}
    } else {
      const one = new Set([val])
      setSelectedSegments(one)
      try { localStorage.setItem('chanakya_selected_segments', JSON.stringify([...one])) } catch (_) {}
    }
  }, [])

  const handleToggleSegment = useCallback((segId) => {
    setSelectedSegments((prev) => {
      const allList = ['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO']
      if (segId === 'ALL') {
        const next = new Set(allList)
        try { localStorage.setItem('chanakya_selected_segments', JSON.stringify([...next])) } catch (_) {}
        return next
      }
      let next
      if (prev.size === 6 || (prev.size === 1 && !prev.has(segId))) {
        // Switching to single segment mode
        next = new Set([segId])
      } else if (prev.size === 1 && prev.has(segId)) {
        // Clicking active single segment restores ALL
        next = new Set(allList)
      } else {
        // Multi-select toggle
        next = new Set(prev)
        if (next.has(segId)) {
          next.delete(segId)
          if (next.size === 0) {
            next = new Set(allList)
          }
        } else {
          next.add(segId)
        }
      }
      try { localStorage.setItem('chanakya_selected_segments', JSON.stringify([...next])) } catch (_) {}
      return next
    })
  }, [])

  const handleSaveRoutingSuccess = useCallback((newPrefs) => {
    if (newPrefs?.ui?.allowed_segments && Array.isArray(newPrefs.ui.allowed_segments)) {
      const normalized = []
      for (const s of newPrefs.ui.allowed_segments) {
        if (s === 'FNO' || s === 'F&O') {
          if (!normalized.includes('FNO_INDEX')) normalized.push('FNO_INDEX')
          if (!normalized.includes('FNO_STOCK')) normalized.push('FNO_STOCK')
        } else if (['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO'].includes(s)) {
          if (!normalized.includes(s)) normalized.push(s)
        }
      }
      const setVal = new Set(normalized.length > 0 ? normalized : ['FNO_INDEX', 'FNO_STOCK', 'EQUITY', 'COMMODITY', 'CURRENCY', 'CRYPTO'])
      setSelectedSegments(setVal)
      try {
        localStorage.setItem('chanakya_selected_segments', JSON.stringify([...setVal]))
      } catch (_) {}
    }
  }, [])

  const [selectedFilter, setSelectedFilter] = useState('ALL')
  const [selectedHorizon, setSelectedHorizon] = useState('ALL') // ALL | INTRADAY | SWING_SHORT | SWING_MID | POSITIONAL | 0DTE | DEFINED_RISK
  const globalHorizon = useChatStore((s) => s.horizon)
  const prevGlobalHorizonRef = useRef(globalHorizon)

  useEffect(() => {
    if (prevGlobalHorizonRef.current !== globalHorizon) {
      prevGlobalHorizonRef.current = globalHorizon
      if (globalHorizon === 'INTRADAY') {
        setSelectedHorizon('INTRADAY')
      } else if (globalHorizon === 'SWING') {
        setSelectedHorizon('SWING_ALL')
      }
    }
  }, [globalHorizon])

  const [selectedStage, setSelectedStage] = useState('ALL')
  const [selectedEnv, setSelectedEnv] = useState('ALL') // ALL | LIVE | TEST
  const [densityMode, setDensityMode] = useState(() => {
    try {
      const saved = localStorage.getItem('chanakya_alerts_density_mode')
      if (saved) return saved
      if (typeof process !== 'undefined' && process.env?.NODE_ENV === 'test') {
        return defaultDensity || 'expanded'
      }
      return defaultDensity || 'split'
    } catch (_) {
      return defaultDensity || 'split'
    }
  }) // compact | split | expanded
  const [selectedAlertId, setSelectedAlertId] = useState(null)
  const [selectedSort, setSelectedSort] = useState('NEWEST') // NEWEST | CONFIDENCE | RR_RATIO | STAGE

  // ── Institutional Audio Chime state with localStorage persistence ──────────
  const [chimeEnabled, setChimeEnabled] = useState(() => {
    try {
      return localStorage.getItem('chanakya_alert_chime') !== 'false'
    } catch (_) {
      return true
    }
  })
  const seenAlertIdsRef = useRef(new Set())
  const hasInitializedAlertsRef = useRef(false)

  const toggleChime = useCallback(() => {
    setChimeEnabled((prev) => {
      const next = !prev
      try { localStorage.setItem('chanakya_alert_chime', String(next)) } catch (_) {}
      if (next) playTerminalChime('IGNITED')
      return next
    })
  }, [])

  // ── Compact-row expand tracking: set of alert_ids that are expanded ──────
  const [expandedRows, setExpandedRows] = useState(new Set())
  const toggleExpandRow = useCallback((alertId) => {
    setExpandedRows((prev) => {
      const next = new Set(prev)
      if (next.has(alertId)) next.delete(alertId)
      else next.add(alertId)
      return next
    })
  }, [])

  // ── Invalidation dismissal & bulk-archive state ──────────────────────────
  const [dismissedInvalidationsTs, setDismissedInvalidationsTs] = useState(() => {
    try {
      return Number(sessionStorage.getItem('chanakya_dismissed_invalidations_ts') || 0)
    } catch (_) {
      return 0
    }
  })
  const [archivingInvalidated, setArchivingInvalidated] = useState(false)

  // ── Telegram preflight modal state ───────────────────────────────────────
  const [telegramAlert, setTelegramAlert] = useState(null) // The alert being dispatched
  const [telegramSending, setTelegramSending] = useState(false)
  const [telegramSentOk, setTelegramSentOk] = useState(false)
  const [telegramSentError, setTelegramSentError] = useState(null)

  const handleOpenTelegramModal = useCallback((alert) => {
    setTelegramAlert(alert)
    setTelegramSending(false)
    setTelegramSentOk(false)
    setTelegramSentError(null)
  }, [])

  const handleCloseTelegramModal = useCallback(() => {
    setTelegramAlert(null)
    setTelegramSending(false)
    setTelegramSentOk(false)
    setTelegramSentError(null)
  }, [])

  const handleConfirmTelegram = useCallback(async (customChatId = null) => {
    if (!telegramAlert) return
    setTelegramSending(true)
    setTelegramSentError(null)
    try {
      const payload = { alert_id: telegramAlert.alert_id }
      if (customChatId && String(customChatId).trim()) {
        payload.chat_id = String(customChatId).trim()
      }
      await callRef.current('/api/alerts/auto/send-telegram', payload)
      setTelegramSentOk(true)
      // Auto-close after 2.2s on success
      setTimeout(() => handleCloseTelegramModal(), 2200)
    } catch (err) {
      setTelegramSentError(err.message || 'Failed to send. Check Telegram bot configuration.')
    } finally {
      setTelegramSending(false)
    }
  }, [telegramAlert, handleCloseTelegramModal])


  // Manual alerts state
  const [alerts, setAlerts] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [showCreate, setShowCreate] = useState(false)
  const [creating, setCreating] = useState(false)
  const [removing, setRemoving] = useState(null)

  // Live streaming spot quotes are now managed inside LiveSpotsProvider (a context).
  // No useState here — prices NEVER cause AlertsView to re-render, preserving scroll perfectly.
  const liveSpotsCtx = useContext(LiveSpotsCtx)

  // Persistent scroll position — saved on user scroll, restored on mount
  const scrollContainerRef = useRef(null)
  const userScrollTopRef = useRef(0)

  // Restore scroll position on initial view mount if user previously scrolled
  useLayoutEffect(() => {
    const container = scrollContainerRef.current
    if (!container) return
    try {
      const saved = Number(sessionStorage.getItem('chanakya_alerts_scroll_pos') || 0)
      if (saved > 0 && container.scrollTop === 0) {
        container.scrollTop = saved
        userScrollTopRef.current = saved
      }
    } catch (_) {}
  }, [])

  const handleScroll = useCallback((e) => {
    const target = e.target
    if (!target || target.scrollTop === undefined) return
    userScrollTopRef.current = target.scrollTop
    try {
      sessionStorage.setItem('chanakya_alerts_scroll_pos', String(target.scrollTop))
    } catch (_) {}
  }, [])

  useEffect(() => { callRef.current = call }, [call])

  // Load manual alerts (silent background refresh when isInitial is false)
  const loadAlerts = useCallback(async (isInitial = false) => {
    if (isInitial) setLoading(true)
    setError(null)
    try {
      const response = await callRef.current('/skills/alerts/list')
      const fresh = response?.data ?? response ?? []
      setAlerts((prev) => {
        if (prev.length === fresh.length && JSON.stringify(prev) === JSON.stringify(fresh)) {
          return prev
        }
        return fresh
      })
    } catch (err) {
      setError(err.message || 'Alerts are unavailable')
    } finally {
      if (isInitial) setLoading(false)
    }
  }, [])

  // Load auto alerts (silent in-place merge: zero scroll jumps, zero card re-renders)
  // NOTE: auto-alerts are ALSO synced by the singleton notificationStore.startPolling() loop
  // (owned by NotificationBell). This local fetch is kept only for view-mode filtering
  // (LIVE/ALL/TEST) and initial population on mount — not as a recurring timer.
  const loadAutoAlerts = useCallback(async (isInitial = false) => {
    if (isInitial) setAutoLoading(true)
    try {
      const mode = isInitial ? 'ALL' : autoViewMode
      const res = await callRef.current('/skills/alerts/auto/list', { view_mode: mode, limit: 300 })
      if (res?.counts) {
        setServerCounts(res.counts)
      }
      const fresh = res?.data ?? res ?? []

      // Institutional chime check on live ignited alerts
      if (hasInitializedAlertsRef.current && fresh.length > 0) {
        let hasNewIgnited = false
        for (const a of fresh) {
          const aid = a.alert_id || a.id
          if (aid && !seenAlertIdsRef.current.has(aid)) {
            seenAlertIdsRef.current.add(aid)
            if (a.stage === 'IGNITED' && a.environment !== 'TEST' && a.is_live !== false) {
              hasNewIgnited = true
            }
          }
        }
        if (hasNewIgnited && chimeEnabled) {
          playTerminalChime('IGNITED')
        }
      } else {
        for (const a of fresh) {
          const aid = a.alert_id || a.id
          if (aid) seenAlertIdsRef.current.add(aid)
        }
        hasInitializedAlertsRef.current = true
      }

      setAutoAlerts((prev) => mergeAlertsInPlace(prev, fresh, { reconcileMissing: mode === 'ALL' }))
    } catch (_) {
      // Fallback empty
    } finally {
      if (isInitial) setAutoLoading(false)
    }
  }, [autoViewMode, chimeEnabled])

  // Re-fetch when autoViewMode toggles (view filter changed — must re-query).
  // Debounced 500ms: rapid tab/filter clicks collapse into a single HTTP request
  // instead of one fetch per click (RC-1 polling storm fix).
  const _autoViewDebounceRef = useRef(null)
  useEffect(() => {
    clearTimeout(_autoViewDebounceRef.current)
    _autoViewDebounceRef.current = setTimeout(() => loadAutoAlerts(false), 500)
    return () => clearTimeout(_autoViewDebounceRef.current)
  }, [autoViewMode, loadAutoAlerts])

  // Sync store notifications into local autoAlerts so SSE-driven & 30s polled store updates
  // are reflected in the view without a separate polling loop.
  const storeNotifications = useNotificationStore((s) => s.notifications)
  const storeLastSyncedAt = useNotificationStore((s) => s.lastSyncedAt)
  const storeServerCounts = useNotificationStore((s) => s.serverCounts)
  const prevStoreSyncRef = useRef(storeLastSyncedAt)

  useEffect(() => {
    if (storeServerCounts) {
      setServerCounts(storeServerCounts)
    }
  }, [storeServerCounts])

  useEffect(() => {
    const isAuthoritativeSync = Boolean(storeLastSyncedAt && prevStoreSyncRef.current !== storeLastSyncedAt)
    prevStoreSyncRef.current = storeLastSyncedAt
    if (!storeNotifications || storeNotifications.length === 0) {
      if (isAuthoritativeSync) {
        setAutoAlerts([])
      }
      return
    }
    const autoFromStore = storeNotifications.filter(
      (n) => {
        if (!n || !n.alert_type) return false
        if (['PRICE', 'TECHNICAL', 'CONDITIONAL'].includes(n.alert_type) || isTestOrSimAlert(n)) return false
        const sym = String(n.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
        return Boolean(sym && sym !== 'UNKNOWN' && sym !== '—')
      }
    )
    if (autoFromStore.length > 0 || isAuthoritativeSync) {
      setAutoAlerts((prev) =>
        mergeAlertsInPlace(prev, autoFromStore, { reconcileMissing: isAuthoritativeSync })
      )
    }
  }, [storeNotifications, storeLastSyncedAt])

  useEffect(() => {
    loadAlerts(true)
    loadAutoAlerts(true)

    // 1. Instant real-time update when SSE alert arrives (in-place replacement for existing, prepend for new)
    const handleLiveAlert = (event) => {
      const detail = event.detail
      if (!detail) return
      const rawAlert = detail.alert || detail.data || detail
      if (!rawAlert || typeof rawAlert !== 'object') return
      const sym = String(rawAlert.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
      if (!sym || sym === 'UNKNOWN' || sym === '—') return
      const newAlert = (detail.alert || detail.data) ? { ...(detail.alert || detail.data), ...detail } : detail
      if (!newAlert || (!newAlert.alert_id && !newAlert.id && !newAlert.symbol)) return

      if (newAlert.alert_type === 'PRICE' || newAlert.alert_type === 'TECHNICAL' || newAlert.alert_type === 'CONDITIONAL') {
        setAlerts((prev) => {
          const id = newAlert.alert_id || newAlert.id
          const exists = prev.some((a) => (a.id || a.alert_id) === id)
          if (exists) {
            return prev.map((a) => ((a.id || a.alert_id) === id ? { ...a, ...newAlert } : a))
          }
          return [newAlert, ...prev]
        })
      } else {
        const aid = newAlert.alert_id || newAlert.id
        if (aid && !seenAlertIdsRef.current.has(aid)) {
          seenAlertIdsRef.current.add(aid)
          if (newAlert.stage === 'IGNITED' && newAlert.environment !== 'TEST' && newAlert.is_live !== false) {
            if (chimeEnabled) playTerminalChime('IGNITED')
          }
        }
        setAutoAlerts((prev) => mergeAlertsInPlace(prev, [newAlert]))
      }
    }

    // 2. Real-time sync when an alert is archived/unarchived anywhere (another window, Edge, API, or bot)
    const handleAlertArchived = (e) => {
      const { alert_id, is_archived } = e?.detail || {}
      if (!alert_id) return
      setAutoAlerts((prev) =>
        prev.map((a) =>
          (a.alert_id === alert_id || a.id === alert_id)
            ? {
                ...a,
                is_archived: Boolean(is_archived),
                is_active: !is_archived && !a.is_invalidated && a.stage !== 'INVALIDATED' && a.stage !== 'TARGET_ACHIEVED',
              }
            : a
        )
      )
    }

    // 3. Real-time sync when all invalidated alerts are bulk-archived
    const handleBulkArchived = () => {
      setAutoAlerts((prev) =>
        prev.map((a) =>
          (a.is_invalidated || a.stage === 'INVALIDATED')
            ? { ...a, is_archived: true, is_active: false }
            : a
        )
      )
    }

    const handleSyncEvent = () => {
      loadAutoAlerts(false)
    }
    const handleScrutinyUpdate = (e) => {
      const detail = e?.detail
      const aid = detail?.alert_id
      if (!aid || !detail?.scrutiny) return
      setAutoAlerts((prev) =>
        prev.map((a) => {
          if ((a.alert_id || a.id) !== aid) return a
          const nextConf =
            typeof detail.confidence === 'number'
              ? Math.max(Number(a.confidence || 0), detail.confidence)
              : a.confidence
          return {
            ...a,
            confidence: nextConf,
            metrics: { ...(a.metrics || {}), scrutiny: detail.scrutiny },
          }
        })
      )
    }
    window.addEventListener('new-market-alert', handleLiveAlert)
    window.addEventListener('auto-alert-archived', handleAlertArchived)
    window.addEventListener('auto-alerts-bulk-archived', handleBulkArchived)
    window.addEventListener('auto-alerts-sync', handleSyncEvent)
    window.addEventListener('alert-scrutiny-update', handleScrutinyUpdate)

    // Clear event dispatched from SSE auto_alerts_cleared broadcast
    const handleClearEvent = (e) => {
      const mode = e?.detail?.mode || 'TEST_ONLY'
      if (mode === 'ALL') {
        setAutoAlerts([])
        setAlerts([])
        setSelectedAlertId(null)
      } else {
        setAutoAlerts((prev) => prev.filter((item) => !isTestOrSimAlert(item)))
        setAlerts((prev) => prev.filter((item) => !isTestOrSimAlert(item)))
      }
    }
    window.addEventListener('auto-alerts-cleared', handleClearEvent)

    // 4. Background polling — MANUAL alerts only (60s); auto-alerts come from SSE + store.
    const stopSyncPoll = createVisibilityInterval(() => {
      loadAlerts(false)
    }, 60_000, { immediateOnVisible: false })

    return () => {
      window.removeEventListener('new-market-alert', handleLiveAlert)
      window.removeEventListener('auto-alerts-cleared', handleClearEvent)
      window.removeEventListener('auto-alert-archived', handleAlertArchived)
      window.removeEventListener('auto-alerts-bulk-archived', handleBulkArchived)
      window.removeEventListener('auto-alerts-sync', handleSyncEvent)
      window.removeEventListener('alert-scrutiny-update', handleScrutinyUpdate)
      stopSyncPoll()
    }
  }, [loadAlerts, loadAutoAlerts, chimeEnabled])

  // Extract all active / visible underlying spot symbols to stream spot prices for.
  // Crucial: Only stream quotes for TRULY ACTIVE setups (filter out archived, invalidated, expired, or completed)
  // to prevent saturating the broker rate limits and starving API requests.
  // Derivative option & futures contracts are strictly excluded here (handled via broker WebSocket or option chains).
  const activeSymbols = useMemo(() => {
    const syms = new Set()
    const addSym = (raw) => {
      if (!raw || typeof raw !== 'string') return
      const clean = raw.replace(/^(NSE|BSE|MCX|NFO|CDS):/, '').trim().toUpperCase()
      const isDerivative =
        /^(?:[A-Z&]+?)(?:\d{2,4}[A-Z0-9]{3,6})(\d+(?:\.\d+)?)(?:CE|PE)$/i.test(clean) ||
        /^(?:[A-Z&]+?)(?:\d{2}[A-Z]{3}FUT|\d{4}FUT|FUT)$/i.test(clean)
      if (clean && !isDerivative) syms.add(clean)
    }

    for (const alt of autoAlerts) {
      if (!isAlertActive(alt)) continue
      addSym(alt.symbol)
    }
    for (const a of alerts) {
      if (a.triggered || a.is_invalidated || a.target_achieved) continue
      addSym(a.symbol)
    }
    // Cap to top 50 active symbols max per cycle to strictly preserve broker rate limit quotas
    return Array.from(syms).slice(0, 50)
  }, [autoAlerts, alerts])

  // Real-time batch quote streaming for active alert symbols.
  // Self-scheduling loop with in-flight guard and AbortSignal to prevent overlapping requests or thread pool congestion.
  // Publishes to LiveSpotsContext — zero AlertsView re-renders.
  useEffect(() => {
    if (activeSymbols.length === 0 || !liveSpotsCtx) return

    let cancelled = false
    let timerId = null
    let inFlight = false

    const pollQuotes = async () => {
      if (cancelled) return
      if (typeof document !== 'undefined' && document.hidden) {
        timerId = setTimeout(pollQuotes, 5000)
        return
      }
      if (inFlight) return
      inFlight = true

      try {
        const res = await callRef.current('/skills/quotes/batch', {
          symbols: activeSymbols,
          exchange: 'NSE',
        })
        if (cancelled) return
        const quotes = extractQuotes(res)
        if (quotes && Object.keys(quotes).length > 0) {
          liveSpotsCtx.publish(quotes)
        }
      } catch (_) {
        // Silently tolerate temporary network blips
      } finally {
        inFlight = false
        if (!cancelled) {
          // Schedule NEXT request only AFTER current request completes
          const IST_OFFSET_MS = 5.5 * 60 * 60 * 1000
          const istNow = new Date(Date.now() + new Date().getTimezoneOffset() * 60000 + IST_OFFSET_MS)
          const hhmm = istNow.getHours() * 100 + istNow.getMinutes()
          const day = istNow.getDay()
          const isMarketOpen = day >= 1 && day <= 5 && hhmm >= 915 && hhmm < 1530
          const delayMs = isMarketOpen ? 3000 : 7000
          timerId = setTimeout(pollQuotes, delayMs)
        }
      }
    }

    pollQuotes()

    const handleVisibilityChange = () => {
      if (!document.hidden && !inFlight && !cancelled) {
        if (timerId) clearTimeout(timerId)
        pollQuotes()
      }
    }
    document.addEventListener('visibilitychange', handleVisibilityChange)

    return () => {
      cancelled = true
      if (timerId) clearTimeout(timerId)
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [activeSymbols, liveSpotsCtx])

  // Manual alert creation/deletion
  const createAlert = async (payload) => {
    setCreating(true)
    try {
      await callRef.current('/skills/alerts/add', payload)
      setShowCreate(false)
      await loadAlerts(false)
    } catch (err) {
      setError(err.message || 'Could not create the alert')
    } finally {
      setCreating(false)
    }
  }

  const removeAlert = async (id) => {
    setRemoving(id)
    try {
      await callRef.current('/skills/alerts/remove', { alert_id: id })
      await loadAlerts(false)
    } catch (err) {
      setError(err.message || 'Could not remove the alert')
    } finally {
      setRemoving(null)
    }
  }

  // Auto-alert scan trigger
  const handleScanNow = async () => {
    setScanning(true)
    try {
      const res = await callRef.current('/skills/alerts/auto/scan_now', {})
      const fresh = res?.data?.all_recent ?? res?.data ?? []
      setAutoAlerts((prev) => mergeAlertsInPlace(prev, fresh))
    } catch (_) {
    } finally {
      setScanning(false)
    }
  }

  // Dedicated Institutional Swing & Positional scan trigger across NSE & BSE
  const handleScanSwing = async () => {
    setScanningSwing(true)
    try {
      const res = await callRef.current('/skills/alerts/auto/scan_swing', {
        universe: 'all_equities_nse_bse',
        min_score: 60,
        limit: 40,
      })
      const fresh = res?.data ?? []
      if (Array.isArray(fresh) && fresh.length > 0) {
        setAutoAlerts((prev) => mergeAlertsInPlace(prev, fresh))
      }
      // Do NOT call loadAutoAlerts() here — SSE stream will deliver new alerts in-place.
      // If the scan returned nothing, the empty state is correct; no REST re-fetch needed.
      setHorizonFilter('SWING_ALL')
      setViewMode('ACTIVE')
    } catch (_) {
    } finally {
      setScanningSwing(false)
    }
  }

  // Dedicated Institutional F&O Stock Swing & Positional scan (resolves monthly options & futures)
  const handleScanFNOSwing = async () => {
    setScanningSwing(true)
    try {
      const res = await callRef.current('/skills/alerts/auto/scan_fno_swing', {
        min_score: 65,
        limit: 25,
      })
      const fresh = res?.data ?? []
      if (Array.isArray(fresh) && fresh.length > 0) {
        setAutoAlerts((prev) => mergeAlertsInPlace(prev, fresh))
      }
      setHorizonFilter('SWING_ALL')
      setViewMode('ACTIVE')
    } catch (_) {
    } finally {
      setScanningSwing(false)
    }
  }

  // Trigger test alert (clearly marked as TEST)
  const handleTriggerTest = async (isInvalidation = false) => {
    setTesting(true)
    try {
      await callRef.current('/skills/alerts/auto/test', {
        alert_type: isInvalidation ? 'SQUEEZE_BREAKOUT' : 'GAMMA_BLAST',
        stage: isInvalidation ? 'INVALIDATED' : 'EARLY_WARNING',
        symbol: isInvalidation ? 'RELIANCE' : 'NIFTY',
        is_invalidation: isInvalidation,
      })
      // SSE stream delivers the test alert in-place — no REST re-fetch needed.
    } catch (_) {
    } finally {
      setTesting(false)
    }
  }

  // Check invalidations immediately
  const handleCheckInvalidations = async () => {
    try {
      await callRef.current('/skills/alerts/auto/check_invalidations', {})
      // SSE broadcasts invalidation updates in real-time — no REST re-fetch needed.
    } catch (_) {}
  }

  // Trigger test target achieved or trailing alert
  const handleTriggerTestTarget = async (milestone = 'T1', shouldTrail = true) => {
    setTesting(true)
    try {
      await callRef.current('/skills/alerts/auto/test_target', {
        milestone,
        should_trail: shouldTrail,
        symbol: 'RELIANCE',
      })
      // SSE stream delivers the test target alert — no REST re-fetch needed.
    } catch (_) {
    } finally {
      setTesting(false)
    }
  }

  // Check targets and trailing stops immediately
  const handleCheckTargets = async () => {
    try {
      await callRef.current('/skills/alerts/auto/check_targets', {})
      // SSE broadcasts target milestone updates — no REST re-fetch needed.
    } catch (_) {}
  }

  const handleArchiveToggle = useCallback(async (alertId, archive) => {
    setArchiving(alertId)
    // Immediate optimistic local update to guarantee zero lag or flicker
    setAutoAlerts((prev) =>
      prev.map((a) =>
        a.alert_id === alertId
          ? {
              ...a,
              is_archived: archive,
              is_active: !archive && !a.is_invalidated && a.stage !== 'INVALIDATED' && a.stage !== 'TARGET_ACHIEVED',
            }
          : a
      )
    )
    try {
      await callRef.current('/skills/alerts/auto/archive', {
        alert_id: alertId,
        archive,
        reason: archive ? 'Manual user archive to avoid clutter' : 'Restored to active trades',
      })
      // Optimistic local state already applied above; SSE will confirm server-side change.
    } catch (err) {
      console.error('Failed to toggle archive status:', err)
      // On error, revert optimistic update via a fresh server fetch.
      await loadAutoAlerts(false)
    } finally {
      setArchiving(null)
    }
  }, [loadAutoAlerts])

  const handleCleanupOld = async (maxAgeDays = 3) => {
    setCleaning(true)
    setCleanupNotice(null)
    try {
      const res = await callRef.current('/skills/alerts/auto/cleanup', { max_age_days: maxAgeDays })
      const data = res?.data ?? res
      const purged = data?.purged_count ?? 0
      const reaped = data?.reaped ?? 0
      setCleanupNotice(
        purged > 0
          ? `🧹 Cleaned up ${purged} archived records older than ${maxAgeDays} days. Active valid trades preserved.`
          : reaped > 0
          ? `🧹 Cleaned up ${reaped} expired derivative alerts. Active valid trades preserved.`
          : `✨ No archived records older than ${maxAgeDays} days. Active trades remain intact.`
      )
      await loadAutoAlerts(false)
      setTimeout(() => setCleanupNotice(null), 5000)
    } catch (err) {
      setCleanupNotice(`Cleanup failed: ${err.message}`)
    } finally {
      setCleaning(false)
    }
  }

  const handlePurgeExpired = async () => {
    setPurging(true)
    setCleanupNotice(null)
    try {
      const res = await callRef.current('/skills/alerts/auto/cleanup_expired', { purge: true })
      const data = res?.data ?? res
      const purged = data?.purged ?? data?.reaped ?? 0
      setCleanupNotice(
        purged > 0
          ? `🧹 Successfully purged ${purged} expired contracts from alerts storage.`
          : '✨ No expired derivative contracts found to purge.'
      )
      // After a full expiry-purge, force a clean reload so the list reflects the purged state.
      await loadAutoAlerts(true)
      setTimeout(() => setCleanupNotice(null), 5000)
    } catch (err) {
      setCleanupNotice(`Could not purge expired alerts: ${err.message}`)
    } finally {
      setPurging(false)
    }
  }

  // ── Invalidation Banner controls ──────────────────────────────────────────
  const handleDismissInvalidationBanner = useCallback(() => {
    const now = Date.now()
    try {
      sessionStorage.setItem('chanakya_dismissed_invalidations_ts', String(now))
    } catch (_) {}
    setDismissedInvalidationsTs(now)
  }, [])

  const handleArchiveAllInvalidated = useCallback(async () => {
    setArchivingInvalidated(true)
    try {
      await callRef.current('/skills/alerts/auto/archive_all_invalidated', {})
    } catch (_) {}

    // Optimistically mark all local invalidated alerts as archived
    setAutoAlerts((prev) =>
      prev.map((a) =>
        (a.is_invalidated || a.stage === 'INVALIDATED')
          ? { ...a, is_archived: true, archived_at: new Date().toISOString(), archive_reason: 'Bulk archived invalidated setups' }
          : a
      )
    )

    // Sync notificationStore if present
    try {
      const store = useNotificationStore.getState()
      if (store && store.notifications) {
        const updated = store.notifications.map((n) =>
          (n.is_invalidated || n.stage === 'INVALIDATED')
            ? { ...n, is_archived: true, isArchived: true }
            : n
        )
        store.syncRecentAlerts(updated)
      }
    } catch (_) {}

    const now = Date.now()
    try {
      sessionStorage.setItem('chanakya_dismissed_invalidations_ts', String(now))
    } catch (_) {}
    setDismissedInvalidationsTs(now)

    setCleanupNotice(`📦 Successfully archived invalidated trade setups to Archived & History.`)
    setTimeout(() => setCleanupNotice(null), 5000)
    setArchivingInvalidated(false)
  }, [])

  const handleResetFilters = () => {
    setSearchQuery('')
    setSelectedFilter(new Set())
    setSelectedDirection(new Set())
    setSelectedVehicle('ALL')
    setSelectedSegment('ALL')
    setSelectedStage(new Set())
    setSelectedEnv(new Set())
    setSelectedHorizon(new Set())
    setDensityMode('compact')
    setSelectedSort('NEWEST')
    setExpandedRows(new Set())
  }

  // Clear entire auto-alert feed (emergency reset)
  const handleClearAuto = async () => {
    try {
      await callRef.current('/skills/alerts/auto/clear', {})
    } catch (_) {}
    setAutoAlerts([])
    setAlerts([])
    setSelectedAlertId(null)
    useNotificationStore.getState().clearAll()
    try {
      localStorage.removeItem('chanakya_notifications_v1')
    } catch (_) {}
    seenAlertIdsRef.current.clear()
  }

  const handleClearTestAlerts = useCallback(async () => {
    try {
      await callRef.current('/skills/alerts/auto/clear_test', {})
    } catch (_) {
      try {
        await callRef.current('/skills/alerts/auto/clear', {})
      } catch (__) {}
    }

    // 1. Immediately purge from local component states
    setAutoAlerts((prev) => prev.filter((item) => !isTestOrSimAlert(item)))
    setAlerts((prev) => prev.filter((item) => !isTestOrSimAlert(item)))

    // 2. Purge from Zustand notification store
    useNotificationStore.getState().purgeTestAlerts()

    // 3. Purge from localStorage
    try {
      const raw = localStorage.getItem('chanakya_notifications_v1')
      if (raw) {
        const parsed = JSON.parse(raw)
        if (Array.isArray(parsed)) {
          const filtered = parsed.filter((item) => !isTestOrSimAlert(item))
          localStorage.setItem('chanakya_notifications_v1', JSON.stringify(filtered))
        }
      }
    } catch (_) {}

    // 4. Clear active selection if it was a test alert & reset seen cache
    setSelectedAlertId(null)
    seenAlertIdsRef.current.clear()
  }, [])

  // Dismiss a single alert card permanently
  const handleDismissAlert = useCallback((alertId) => {
    if (!alertId) return
    const idStr = String(alertId).toUpperCase()
    const matchesTarget = (a) => {
      const aId = String(a.alert_id || a.id || '').toUpperCase()
      const aSym = String(a.symbol || '').toUpperCase()
      const aContract = String(a.contract_symbol || '').toUpperCase()
      return aId === idStr || aSym === idStr || aContract === idStr || aSym.includes(idStr) || aContract.includes(idStr)
    }

    setAutoAlerts((prev) => prev.filter((a) => !matchesTarget(a)))
    setAlerts((prev) => prev.filter((a) => !matchesTarget(a)))
    setSelectedAlertId((prev) => (prev && (prev === alertId || String(prev).includes(alertId) || String(alertId).includes(prev)) ? null : prev))
    useNotificationStore.getState().removeNotification(alertId)
    try {
      const raw = localStorage.getItem('chanakya_notifications_v1')
      if (raw) {
        const parsed = JSON.parse(raw)
        if (Array.isArray(parsed)) {
          const filtered = parsed.filter((item) => !matchesTarget(item))
          localStorage.setItem('chanakya_notifications_v1', JSON.stringify(filtered))
        }
      }
    } catch (_) {}
    try {
      callRef.current('/skills/alerts/auto/archive', {
        alert_id: alertId,
        archive: true,
        reason: 'User manually dismissed from alert feed',
      })
    } catch (_) {}
  }, [])

  // Clear single lockout manually if institutional reclaim spotted
  const handleClearLockout = useCallback(async (symbol) => {
    try {
      await callRef.current('/skills/alerts/auto/clear_lockout', { symbol })
      // SSE broadcasts lockout cleared — no REST re-fetch needed.
    } catch (err) {
      console.error('Failed to clear lockout:', err)
    }
  }, [loadAutoAlerts])

  const handleInspectOptions = useCallback(() => {
    setActiveView('options')
  }, [setActiveView])

  const handleAnalyze = useCallback((sym) => {
    sendDraft(`analyze ${sym}`)
  }, [sendDraft])

  const handleOpenTicket = useCallback((alt) => {
    const actPlan = alt.actionable_plan || {}
    const optPlan = actPlan.option_plan || null
    const tradePlan = actPlan.trade_plan || null
    const cleanSym = (alt.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS):/, '').trim().toUpperCase()
    const isPureOpt = alt.alert_type === 'OPTIONS_MOMENTUM' ||
      alt.alert_type === 'OPTION_WRITE' ||
      (alt.alert_type === 'GAMMA_BLAST' && (alt.option_type || alt.contract_symbol)) ||
      (alt.contract_symbol && (alt.contract_symbol.endsWith('CE') || alt.contract_symbol.endsWith('PE'))) ||
      Boolean(actPlan.instrument_type === 'OPTION' || optPlan?.contract_symbol || (alt.option_type && alt.strike))

    const wantOption = Boolean(alt._tradeOptionAlternative || (isPureOpt && (alt.contract_symbol || optPlan?.contract_symbol)))

    let targetSym = alt.contract_symbol || alt.symbol
    let targetPrice = alt.trigger_level || alt.ltp
    let targetSL = alt.stop_loss
    let targetTP = alt.target_level

    // Resolve exchange from alert metadata first
    const seg = classifyAlertSegment(alt)
    let targetExchange = alt.exchange || (
      seg === 'COMMODITY' ? 'MCX' :
      seg === 'CURRENCY' ? 'CDS' :
      seg === 'FNO' ? 'NFO' : 'NSE'
    )

    if (alt._isStrikeRoll) {
      const roll = alt._rollRecommendation || alt.strike_roll_recommendation
      if (roll?.recommended_contract) {
        targetSym = roll.recommended_contract
      } else if (roll?.recommended_strike) {
        const oType = alt.option_type || (String(targetSym).endsWith('PE') ? 'PE' : 'CE')
        targetSym = `${cleanSym} ${roll.recommended_strike} ${oType}`
      }
      targetExchange = alt.exchange === 'BSE' ? 'BFO' : (alt.exchange === 'MCX' ? 'MCX' : 'NFO')
      targetPrice = null
      targetSL = null
      targetTP = null
    } else if (wantOption) {
      targetExchange = (alt.exchange === 'BSE' || alt.exchange === 'BFO') ? 'BFO' : 'NFO'
      if (optPlan?.contract_symbol) targetSym = optPlan.contract_symbol
      else if (actPlan.option_contract) targetSym = actPlan.option_contract
      else if (alt.contract_symbol) targetSym = alt.contract_symbol

      if (optPlan?.entry_premium && Number(optPlan.entry_premium) > 0) targetPrice = Number(optPlan.entry_premium)
      else if (alt.option_premium && Number(alt.option_premium) > 0) targetPrice = Number(alt.option_premium)
      else if (actPlan.option_entry) {
        const p = parseFloat(String(actPlan.option_entry).replace(/[₹,\s]/g, ''))
        if (!isNaN(p) && p > 0) targetPrice = p
      } else if (isPureOpt && alt.ltp && Number(alt.ltp) > 0) {
        targetPrice = Number(alt.ltp)
      } else {
        targetPrice = null
      }

      if (optPlan?.sl_premium && Number(optPlan.sl_premium) > 0) targetSL = Number(optPlan.sl_premium)
      else if (alt.option_stop_loss && Number(alt.option_stop_loss) > 0) targetSL = Number(alt.option_stop_loss)
      else if (actPlan.option_stop_loss) {
        const sl = parseFloat(String(actPlan.option_stop_loss).replace(/[₹,\s]/g, ''))
        if (!isNaN(sl) && sl > 0) targetSL = sl
      } else if (isPureOpt && alt.stop_loss && Number(alt.stop_loss) > 0) {
        targetSL = Number(alt.stop_loss)
      } else if (targetPrice && targetPrice > 0) {
        targetSL = Math.max(0.05, Math.round(targetPrice * 0.70 * 100) / 100)
      }

      if (optPlan?.t1_premium && Number(optPlan.t1_premium) > 0) targetTP = Number(optPlan.t1_premium)
      else if (alt.option_target_1 && Number(alt.option_target_1) > 0) targetTP = Number(alt.option_target_1)
      else if (actPlan.option_target_1) {
        const tp = parseFloat(String(actPlan.option_target_1).replace(/[₹,\s]/g, ''))
        if (!isNaN(tp) && tp > 0) targetTP = tp
      } else if (isPureOpt && alt.target_level && Number(alt.target_level) > 0) {
        targetTP = Number(alt.target_level)
      } else if (targetPrice && targetPrice > 0) {
        targetTP = Math.round(targetPrice * 1.60 * 100) / 100
      }
    } else {
      // Direct Cash / Equity / Index Spot trade
      targetSym = cleanSym
      if (seg === 'EQUITY' || seg === 'FNO') targetExchange = 'NSE'
      if (tradePlan) {
        if (tradePlan.entry_price) targetPrice = Number(tradePlan.entry_price)
        if (tradePlan.invalidation_stop) targetSL = Number(tradePlan.invalidation_stop)
        if (tradePlan.target_1) targetTP = Number(tradePlan.target_1)
      } else {
        if (alt.trigger_level) targetPrice = Number(alt.trigger_level)
        if (alt.stop_loss) targetSL = Number(alt.stop_loss)
        if (alt.target_level) targetTP = Number(alt.target_level)
      }
    }

    const lotSize = wantOption
      ? (alt.vm?.lot_size || getCanonicalLotSize(cleanSym, optPlan?.lot_size || alt.lot_size || alt.metrics?.lot_size, alt.expiry_date || optPlan?.expiry_date) || null)
      : (seg === 'COMMODITY' || seg === 'CURRENCY' ? (getCanonicalLotSize(cleanSym, alt.lot_size, alt.expiry_date) || null) : null)

    const execTicket = actPlan.execution_ticket || null
    const isPrimed = alt.stage === 'PRIMED' || actPlan.broker_order_type === 'BUY SL-LIMIT' || actPlan.sl_limit_trigger != null
    const slLimitTrigger = actPlan.sl_limit_trigger != null ? Number(actPlan.sl_limit_trigger) : undefined
    const slLimitPrice = actPlan.sl_limit_price != null ? Number(actPlan.sl_limit_price) : undefined

    const thUpper = String(alt.time_horizon || actPlan.time_horizon || 'INTRADAY').toUpperCase()
    const isSwing = ['SWING_SHORT', 'SWING_MID', 'SWING', 'POSITIONAL', 'LONG_TERM', 'MULTIBAGGER'].includes(thUpper)
    const isDerivative = Boolean(
      alt.option_type ||
      alt.contract_symbol ||
      ['FNO', 'OPTIONS', 'FUTURES'].includes(seg) ||
      actPlan.instrument_type === 'OPTION' ||
      actPlan.instrument_type === 'FUTURE' ||
      String(targetSym).toUpperCase().endsWith('CE') ||
      String(targetSym).toUpperCase().endsWith('PE')
    )
    const resolvedProduct = execTicket?.product || actPlan.product || (isSwing ? (isDerivative ? 'NRML' : 'CNC') : 'MIS')

    const ticketData = {
      symbol: execTicket?.symbol || targetSym,
      contract_symbol: execTicket?.symbol || targetSym,
      exchange: targetExchange,
      orderType: isPrimed ? 'SL_LIMIT' : (execTicket?.order_type || 'LIMIT'),
      product: resolvedProduct,
      triggerPrice: slLimitTrigger,
      price: slLimitPrice != null ? slLimitPrice : (execTicket?.limit_price != null ? Number(execTicket.limit_price) : (targetPrice != null && !isNaN(targetPrice) ? Number(targetPrice) : undefined)),
      target: execTicket?.target_price != null ? Number(execTicket.target_price) : (targetTP != null && !isNaN(targetTP) ? Number(targetTP) : undefined),
      stopLoss: execTicket?.stop_loss != null ? Number(execTicket.stop_loss) : (targetSL != null && !isNaN(targetSL) ? Number(targetSL) : undefined),
      lotSize: execTicket?.lot_size != null ? Number(execTicket.lot_size) : (lotSize != null && !isNaN(lotSize) ? Number(lotSize) : undefined),
      quantity: execTicket?.shares != null ? Number(execTicket.shares) : (execTicket?.quantity != null ? Number(execTicket.quantity) : (lotSize != null && !isNaN(lotSize) ? Number(lotSize) : 1)),
      action: execTicket?.side || (alt.direction === 'BEARISH' && !String(targetSym).toUpperCase().includes('PE') ? 'SELL' : 'BUY'),
      smart_routing: execTicket?.smart_routing || null,
    }

    if (onOpenOrderTicket) {
      onOpenOrderTicket(ticketData)
    }

    window.dispatchEvent(
      new CustomEvent('open-order-ticket-modal', {
        detail: ticketData,
      })
    )
  }, [onOpenOrderTicket])


  // Active validation check delegates to top-level institutional isAlertActive
  const checkIsAlertActive = isAlertActive

  // Safe helper to parse alert timestamp to epoch ms (handles ISO, IST strings, and nulls)
  const parseAlertTimestamp = (raw) => parseAlertTimestampMs(raw)

  // Helper to determine if an alert was triggered in today's Indian Market calendar session
  const isTodayAlert = useCallback((a) => {
    try {
      const raw = a.created_at || a.timestamp || a.invalidated_at || ''
      const todayIST = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).format(new Date())
      if (raw && raw.includes(todayIST)) return true
      const id = a.alert_id || a.id || ''
      const ymd = todayIST.replace(/-/g, '')
      if (id.includes(ymd)) return true
      const ts = parseAlertTimestamp(raw)
      if (ts) {
        const d = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).format(new Date(ts))
        if (d === todayIST) return true
      }
      return false
    } catch (_) {
      return true
    }
  }, [])

  // Base institutional eligibility for auto-alerts
  const isAlertEligible = useCallback((a) => {
    if (!a || typeof a !== 'object') return false
    const sym = String(a.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
    if (!sym || sym === 'UNKNOWN' || sym === '—') return false

    // Zero-Futures Invariant Gate: Purge all legacy Indian futures contracts/signals
    // (Crypto perpetuals / 24x7 instruments are NOT Indian equity/index futures)
    const seg = classifyAlertSegment(a)
    if (seg !== 'CRYPTO') {
      const isFut = Boolean(
        a.derivative_type === 'FUT' ||
        a.preferred_vehicle === 'FUTURES' ||
        a.instrument_type === 'FUTURES' ||
        a.primary_deriv === 'FUT' ||
        a.contract_symbol?.toUpperCase().endsWith('FUT') ||
        a.contract_symbol?.toUpperCase().includes(':FUT') ||
        a.symbol?.toUpperCase().endsWith('FUT') ||
        a.alert_id?.toLowerCase().includes('-fut-') ||
        a.alert_id?.toLowerCase().endsWith('-fut') ||
        a.actionable_plan?.preferred_vehicle === 'FUTURES'
      )
      if (isFut) return false
    }
    return true
  }, [])

  // SSOT: Base alerts matching the active view mode (ACTIVE, TODAY, ARCHIVED, ALL)
  // before segment, search, category, or horizon filtering
  const baseViewModeAlerts = useMemo(() => {
    const seen = new Set()
    return autoAlerts.filter((a) => {
      if (!isAlertEligible(a)) return false
      const id = a.alert_id || a.id
      if (id) {
        if (seen.has(id)) return false
        seen.add(id)
      }
      if (autoViewMode === 'ACTIVE' && !isAlertActive(a)) return false
      if (autoViewMode === 'TODAY' && !isTodayAlert(a)) return false
      if (autoViewMode === 'ARCHIVED' && isAlertActive(a)) return false
      return true
    })
  }, [autoAlerts, autoViewMode, isAlertEligible, isTodayAlert])

  const localActiveAlerts = useMemo(() => autoAlerts.filter((a) => isAlertEligible(a) && isAlertActive(a)), [autoAlerts, isAlertEligible])
  const localTodayAlerts = useMemo(() => autoAlerts.filter((a) => isAlertEligible(a) && isTodayAlert(a)), [autoAlerts, isAlertEligible, isTodayAlert])
  const localArchivedAlerts = useMemo(() => autoAlerts.filter((a) => isAlertEligible(a) && !isAlertActive(a)), [autoAlerts, isAlertEligible])

  const activeCount = serverCounts?.active ?? localActiveAlerts.length
  const todayCount = serverCounts?.today ?? localTodayAlerts.length
  const todayClosedCount = serverCounts?.today_closed ?? localTodayAlerts.filter((a) => !isAlertActive(a)).length
  const archivedCount = serverCounts?.archived ?? localArchivedAlerts.length
  const totalAlertsCount = serverCounts?.total ?? (activeCount + archivedCount)
  const expiredCount = autoAlerts.filter((a) => a.is_expired || a.stage === 'EXPIRED').length
  const tgSentCount = useMemo(() => baseViewModeAlerts.filter((a) => a.telegram_dispatched).length, [baseViewModeAlerts])
  const tgHeldCount = useMemo(() => baseViewModeAlerts.filter((a) => a.telegram_suppression_reason && !a.telegram_dispatched).length, [baseViewModeAlerts])
  const preInflectionCount = useMemo(() => baseViewModeAlerts.filter((a) => a.alert_type === 'PRE_INFLECTION_DRYUP').length, [baseViewModeAlerts])

  // Invalidation count for banner:
  // 1. Must not already be archived (archived setups belong in history tab, not active radar)
  // 2. Must be within 15 mins of invalidation (avoids zombie warnings)
  // 3. Respects user dismissal in the current session
  const invalidatedAlerts = useMemo(() => {
    return autoAlerts.filter((a) => {
      if (!a.is_invalidated && a.stage !== 'INVALIDATED') return false
      if (a.is_archived || a.isArchived) return false

      const invTime = parseAlertTimestamp(a.invalidated_at || a.created_at || a.timestamp)
      if (invTime) {
        // Auto-expire from warning banner after 15 mins
        if ((Date.now() - invTime) > 15 * 60 * 1000) return false
        // Dismissed by user in current session
        if (dismissedInvalidationsTs && invTime <= dismissedInvalidationsTs) return false
      } else if (dismissedInvalidationsTs) {
        return false
      }
      return true
    })
  }, [autoAlerts, dismissedInvalidationsTs])
  const invalidatedCount = invalidatedAlerts.length

  // Deduplicate invalidated symbols to prevent repetitive "MANKIND, MANKIND" in the banner
  const uniqueInvalidatedList = useMemo(() => {
    const map = new Map()
    for (const a of invalidatedAlerts) {
      if (!map.has(a.symbol)) {
        map.set(a.symbol, `${a.symbol} (${a.alert_type?.replace('_', ' ') || 'SETUP'})`)
      }
    }
    return Array.from(map.values())
  }, [invalidatedAlerts])

  const categoryCounts = useMemo(() => {
    const counts = {}
    for (const a of baseViewModeAlerts) {
      if (a.alert_type) {
        counts[a.alert_type] = (counts[a.alert_type] || 0) + 1
      }
      if (a.event_type && a.event_type !== a.alert_type) {
        counts[a.event_type] = (counts[a.event_type] || 0) + 1
      }
    }
    return counts
  }, [baseViewModeAlerts])

  const CATEGORY_OPTIONS = useMemo(() => [
    { value: 'TG_SENT', label: 'Dispatched to Telegram', icon: '📱', count: tgSentCount },
    { value: 'TG_HELD', label: 'Terminal Only / TG Held', icon: '🔒', count: tgHeldCount },
    { value: 'TARGET_HIT', label: 'Targets Hit', icon: '🎯' },
    { value: 'HIGH_CONVICTION', label: 'Conviction 85%+', icon: '⭐' },
    { value: 'MULTI_FLOW', label: 'Multi-Strike Flow', icon: '🌊' },
    { value: 'GAMMA_BLAST', label: 'Gamma Blast', icon: '⚡', count: categoryCounts['GAMMA_BLAST'] || 0 },
    { value: 'SQUEEZE_BREAKOUT', label: 'Squeeze Breakout', icon: '🚀', count: categoryCounts['SQUEEZE_BREAKOUT'] || 0 },
    { value: 'MULTIBAGGER', label: 'Multibagger Alpha', icon: '🚀', count: categoryCounts['MULTIBAGGER'] || 0 },
    { value: 'CFAI_FLOAT_EXHAUSTION', label: 'Float Exhaustion (CFAI)', icon: '🐋', count: categoryCounts['CFAI_FLOAT_EXHAUSTION'] || 0 },
    { value: 'ORDER_BOOK_EXPANSION', label: 'Order-Book Titan', icon: '🏗️', count: categoryCounts['ORDER_BOOK_EXPANSION'] || 0 },
    { value: 'BLOCK_DEAL_ABSORPTION', label: 'Block Deal Absorption', icon: '🛡️', count: categoryCounts['BLOCK_DEAL_ABSORPTION'] || 0 },
    { value: 'CAPEX_INFLECTION', label: 'Capex & CWIP Inflection', icon: '🏭', count: categoryCounts['CAPEX_INFLECTION'] || 0 },
    { value: 'RRG_ORDERBOOK_CONVERGENCE', label: 'RRG × Order-Book Convergence', icon: '🔄', count: categoryCounts['RRG_ORDERBOOK_CONVERGENCE'] || 0 },
    { value: 'PROMOTER_SKIN_IN_THE_GAME', label: 'Promoter Skin-in-the-Game', icon: '💎', count: categoryCounts['PROMOTER_SKIN_IN_THE_GAME'] || 0 },
    { value: 'SMC_SWEEP', label: 'SMC Sweep', icon: '🌊', count: categoryCounts['SMC_SWEEP'] || 0 },
    { value: 'TURTLE_SOUP_SWEEP', label: 'Turtle Soup Sweep', icon: '🐢', count: categoryCounts['TURTLE_SOUP_SWEEP'] || 0 },
    { value: 'TURTLE_SOUP_PLUS_ONE_LONG', label: 'Turtle Soup Bullish Inversion', icon: '🐢', count: categoryCounts['TURTLE_SOUP_PLUS_ONE_LONG'] || 0 },
    { value: 'TURTLE_SOUP_SHORT', label: 'Turtle Soup Bearish Upthrust', icon: '🐢', count: categoryCounts['TURTLE_SOUP_SHORT'] || 0 },
    { value: 'PRE_INFLECTION_DRYUP', label: 'Pre-Inflection Dry-Up', icon: '🤫', count: preInflectionCount },
    { value: 'PRECURSOR_RADAR', label: 'Precursor Radar', icon: '⚡', count: categoryCounts['PRECURSOR_RADAR'] || 0 },
    { value: 'ASYMMETRIC_OPPORTUNITY', label: 'Asymmetric R:R', icon: '🎯', count: categoryCounts['ASYMMETRIC_OPPORTUNITY'] || 0 },
    { value: 'CIRCUIT_WARNING', label: 'Circuit Warning', icon: '🔒', count: categoryCounts['CIRCUIT_WARNING'] || 0 },
    { value: 'CRYPTO_SQUEEZE', label: 'Crypto Squeeze (24x7)', icon: '🪙', count: categoryCounts['CRYPTO_SQUEEZE'] || 0 },
    { value: 'CRYPTO_MOMENTUM', label: 'Crypto Momentum', icon: '🪙', count: categoryCounts['CRYPTO_MOMENTUM'] || 0 },
    { value: 'CRYPTO_VOLATILITY', label: 'Crypto Volatility', icon: '🪙', count: categoryCounts['CRYPTO_VOLATILITY'] || 0 },
    { value: 'CRYPTO_CVD_ABSORPTION', label: 'Crypto Order Flow (CVD)', icon: '🪙', count: categoryCounts['CRYPTO_CVD_ABSORPTION'] || 0 },
    { value: 'CRYPTO_LIQUIDATION_FLUSH', label: 'Crypto Liquidation Flush', icon: '⚡', count: categoryCounts['CRYPTO_LIQUIDATION_FLUSH'] || 0 },
    { value: 'CRYPTO_BASIS_ARBITRAGE', label: 'Crypto Basis Arbitrage', icon: '🌾', count: categoryCounts['CRYPTO_BASIS_ARBITRAGE'] || 0 },
    { value: 'CRYPTO_VOL_ARBITRAGE', label: 'Crypto Vol Arbitrage', icon: '🎯', count: categoryCounts['CRYPTO_VOL_ARBITRAGE'] || 0 },
    { value: 'INVALIDATED', label: 'Invalidated', icon: '❌', count: invalidatedCount },
  ], [tgSentCount, tgHeldCount, preInflectionCount, invalidatedCount, categoryCounts])

  const HORIZON_OPTIONS = useMemo(() => [
    { value: 'SWING_ALL', label: 'All Swings (Short + Mid)', icon: '🌊' },
    { value: 'SWING_SHORT', label: '2–5D Short Swing', icon: '⚡' },
    { value: 'SWING_MID', label: '1–4W Mid Swing', icon: '📈' },
    { value: 'POSITIONAL', label: '1–6M Long Positional', icon: '🏛️' },
    { value: 'MULTIBAGGER', label: '6–24M Multibagger Alpha', icon: '🚀' },
    { value: 'INTRADAY', label: 'Intraday (Today)', icon: '⏱️' },
    { value: 'SCALP', label: 'Scalp (15–45 Min)', icon: '⚡' },
    { value: 'ROLLING_24H', label: '24H Rolling (Crypto)', icon: '🪙' },
  ], [])

  const DIRECTION_OPTIONS = useMemo(() => [
    { value: 'BULLISH', label: 'Bullish', icon: '📈' },
    { value: 'BEARISH', label: 'Bearish', icon: '📉' },
  ], [])

  const VEHICLE_OPTIONS = useMemo(() => [
    { value: 'NAKED_CALL', label: 'Call Opt (CE)', icon: '📈' },
    { value: 'NAKED_PUT', label: 'Put Opt (PE)', icon: '📉' },
    { value: 'HEDGED_SPREAD', label: 'Hedged Spread', icon: '🛡️' },
    { value: 'RATIO_SPREAD', label: '1x2 Ratio Spread', icon: '⚡' },
    { value: 'FUTURES', label: 'Futures (MCX/CDS)', icon: '📦' },
    { value: 'SPOT_CASH', label: 'Equity Spot', icon: '🏢' },
    { value: 'CRYPTO_SPOT', label: 'Crypto 24x7', icon: '🪙' },
  ], [])

  const STAGE_OPTIONS = useMemo(() => [
    { value: 'STALK', label: 'Stalk (Radar)', icon: '🦅' },
    { value: 'PRIMED', label: 'Primed (Proximity)', icon: '🎯' },
    { value: 'IGNITED', label: 'Ignited (In-Flight)', icon: '🔥' },
    { value: 'EARLY_WARNING', label: 'Early Warning', icon: '⏳' },
    { value: 'T1_ACHIEVED', label: 'Target 1 Hit', icon: '🎯' },
    { value: 'TARGET_ACHIEVED', label: 'Final Target', icon: '🏁' },
    { value: 'INVALIDATED', label: 'Invalidated', icon: '❌' },
  ], [])

  const ENV_OPTIONS = useMemo(() => [
    { value: 'LIVE', label: 'Live', icon: '🟢' },
    { value: 'TEST', label: 'Test', icon: '🧪' },
  ], [])

  // Filter auto-alerts starting from baseViewModeAlerts with secondary interactive filters
  const filteredAutoAlerts = useMemo(() => {
    const parsedSearch = parseSearchQuery(searchQuery)

    let results = baseViewModeAlerts.filter((a) => {
      // 1. Smart Search Filter (Directives: sym:, strike:, rr:>3, score:>80, dir:, stage:, plus aliases & free-text)
      if (parsedSearch.trimmed) {
        if (!matchesSmartSearchAlert(a, parsedSearch)) return false
      }

      // 2. Direction Filter
      if (!isAllOrEmpty(selectedDirection)) {
        const dSet = normalizeToSet(selectedDirection)
        if (!dSet.has(a.direction)) return false
      }

      // 2b. Execution Vehicle Filter (Options Call/Put, Hedged Spread, Ratio Spread, Futures, Equity Spot, Crypto)
      if (!isAllOrEmpty(selectedVehicle)) {
        const vSet = normalizeToSet(selectedVehicle)
        if (!vSet.has(classifyExecutionVehicle(a))) return false
      }

      // 3. Unified Multi-Select Segment Filter (FNO_INDEX, FNO_STOCK, EQUITY, COMMODITY, CURRENCY, CRYPTO)
      if (selectedSegments.size < ALL_CANONICAL_SEGMENTS.length) {
        const seg = classifyAlertSegment(a)
        if (!selectedSegments.has(seg) && !(selectedSegments.has('FNO') && (seg === 'FNO_INDEX' || seg === 'FNO_STOCK'))) {
          return false
        }
      }

      // 4. Category / Alert-Type / Channel Delivery Filter
      if (!isAllOrEmpty(selectedFilter)) {
        const fSet = normalizeToSet(selectedFilter)
        const matchAny = Array.from(fSet).some((key) => {
          if (key === 'TG_SENT') return Boolean(a.telegram_dispatched)
          if (key === 'TG_HELD') return Boolean(a.telegram_suppression_reason && !a.telegram_dispatched)
          if (key === 'INVALIDATED') return Boolean(a.is_invalidated || a.stage === 'INVALIDATED')
          if (key === 'TARGET_HIT') {
            return (
              a.stage === 'T1_ACHIEVED' ||
              a.stage === 'TARGET_ACHIEVED' ||
              a.target_status === 'T1_ACHIEVED' ||
              a.target_status === 'TARGET_ACHIEVED'
            )
          }
          if (key === 'HIGH_CONVICTION') return Number(a.confidence || 0) >= 85
          if (key === 'MULTI_FLOW') {
            const rel = a.metrics?.related_strikes || a.related_strikes
            return Array.isArray(rel) && rel.length > 0
          }
          if (key === 'TURTLE_SOUP_SWEEP') {
            const at = String(a.alert_type || a.event_type || '')
            return at.includes('TURTLE_SOUP')
          }
          return a.alert_type === key || a.event_type === key
        })
        if (!matchAny) return false
      }

      // 5. Stage Filter
      if (!isAllOrEmpty(selectedStage)) {
        const sSet = normalizeToSet(selectedStage)
        const matchAny = Array.from(sSet).some((key) => {
          if (key === 'INVALIDATED') return Boolean(a.is_invalidated || a.stage === 'INVALIDATED')
          if (key === 'T1_ACHIEVED') return a.stage === 'T1_ACHIEVED' || a.target_status === 'T1_ACHIEVED'
          if (key === 'TARGET_ACHIEVED') return a.stage === 'TARGET_ACHIEVED' || a.target_status === 'TARGET_ACHIEVED'
          return a.stage === key
        })
        if (!matchAny) return false
      }

      // 6. Environment Filter
      if (!isAllOrEmpty(selectedEnv)) {
        const eSet = normalizeToSet(selectedEnv)
        const matchAny = Array.from(eSet).some((key) => {
          if (key === 'LIVE') return a.environment !== 'TEST' && a.is_live !== false
          if (key === 'TEST') return a.environment === 'TEST' || a.is_live === false
          return true
        })
        if (!matchAny) return false
      }

      // 7. Time Horizon Filter
      if (!isAllOrEmpty(selectedHorizon)) {
        const hSet = normalizeToSet(selectedHorizon)
        const hzInfo = resolveHorizonAndETA(a)
        const matchAny = Array.from(hSet).some((key) => {
          if (key === '0DTE') {
            const exp = String(a.expiry_date || a.expiry || a.extra_metrics?.expiry_date || '')
            const isZeroDte = a.dte === 0 || a.days_to_expiry === 0 || String(a.alert_type || '').includes('0DTE') || a.time_horizon === '0DTE'
            return isZeroDte || exp.includes('0DTE')
          }
          if (key === 'DEFINED_RISK') {
            const at = String(a.alert_type || '').toUpperCase()
            return at.includes('SPREAD') || at.includes('CONDOR') || at.includes('IRON') || at.includes('STRANGLE') || at.includes('HEDGE')
          }
          if (key === 'SCALP') {
            return hzInfo.key === 'SCALP' || a.time_horizon === 'SCALP' || a.time_horizon === 'INTRADAY_SCALP_ONLY'
          }
          if (key === 'SWING_ALL' || key === 'SWING') {
            return ['SWING', 'SWING_SHORT', 'SWING_MID', 'LONG_TERM', 'POSITIONAL', 'MULTIBAGGER'].includes(hzInfo.key) || ['SWING', 'SWING_SHORT', 'SWING_MID', 'LONG_TERM', 'POSITIONAL', 'MULTIBAGGER'].includes(a.time_horizon)
          }
          if (key === 'MULTIBAGGER') return hzInfo.key === 'MULTIBAGGER'
          if (key === 'LONG_TERM' || key === 'POSITIONAL') return hzInfo.key === 'LONG_TERM' || hzInfo.key === 'POSITIONAL'
          if (key === 'SWING_MID') return hzInfo.key === 'SWING_MID'
          if (key === 'SWING_SHORT') return hzInfo.key === 'SWING_SHORT'
          if (key === 'INTRADAY') return hzInfo.key === 'INTRADAY' || hzInfo.key === 'SCALP' || a.time_horizon === 'INTRADAY'
          if (key === 'ROLLING_24H') return hzInfo.key === 'ROLLING_24H'
          return hzInfo.key === key || (a.time_horizon || 'INTRADAY') === key
        })
        if (!matchAny) return false
      }

      return true
    })

    // Helper to safely parse alert timestamp to epoch ms for deterministic ordering
    const getAlertEpoch = (a) => parseAlertTimestampMs(a.created_at || a.timestamp) || 0

    // 8. Multi-Sort (Default: Newest first; user selectable multi-tier sort)
    results = [...results].sort((a, b) => {
      const timeDiff = getAlertEpoch(b) - getAlertEpoch(a)
      const confDiff = (Number(b.confidence || 0)) - (Number(a.confidence || 0))

      if (selectedSort === 'CONFIDENCE') {
        // Multi-sort: Conviction DESC -> Newest first
        if (confDiff !== 0) return confDiff
        return timeDiff
      } else if (selectedSort === 'RR_RATIO') {
        // Multi-sort: Expected R:R DESC -> Conviction DESC -> Newest first
        const rrDiff = (Number(b.metrics?.expected_rr || 0)) - (Number(a.metrics?.expected_rr || 0))
        if (rrDiff !== 0) return rrDiff
        if (confDiff !== 0) return confDiff
        return timeDiff
      } else if (selectedSort === 'STAGE') {
        // Multi-sort: Stage priority (IGNITED first) -> Conviction DESC -> Newest first
        const stagePriority = {
          IGNITED: 0,
          TRAILING_UPDATE: 1,
          EARLY_WARNING: 2,
          T1_ACHIEVED: 3,
          TARGET_ACHIEVED: 4,
          INVALIDATED: 5,
          EXPIRED: 6,
        }
        const pa = stagePriority[a.stage] ?? 2
        const pb = stagePriority[b.stage] ?? 2
        if (pa !== pb) return pa - pb
        if (confDiff !== 0) return confDiff
        return timeDiff
      }
      // Default: NEWEST first, then highest conviction as tie-breaker
      if (timeDiff !== 0) return timeDiff
      return confDiff
    })

    return results
  }, [baseViewModeAlerts, searchQuery, selectedDirection, selectedVehicle, selectedSegments, selectedFilter, selectedStage, selectedEnv, selectedHorizon, selectedSort])

  // Group repeated attempts for the same symbol so the screen remains clean and uncluttered
  const groupedAutoAlerts = useMemo(() => {
    const symbolGroups = new Map()
    for (const alt of filteredAutoAlerts) {
      const clean = alt.symbol?.replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
      if (!clean || clean === 'UNKNOWN' || clean === '—') continue
      const subKey = alt.strike || alt.contract_symbol || alt.derivative_type || ''
      const key = `${clean}:${alt.alert_type || ''}:${subKey}`
      if (!symbolGroups.has(key)) {
        symbolGroups.set(key, [])
      }
      symbolGroups.get(key).push(alt)
    }

    const primaryAlerts = []
    const seenIds = new Set()
    for (const group of symbolGroups.values()) {
      if (group.length === 1) {
        const item = group[0]
        const id = item.alert_id || item.id
        if (id && !seenIds.has(id)) {
          seenIds.add(id)
          primaryAlerts.push({ alert: item, history: [] })
        }
      } else {
        // Prioritize active alert as primary; if none active, use the most recent alert
        const activeItem = group.find(isAlertActive)
        const primary = activeItem || group[0]
        const primaryId = primary.alert_id || primary.id
        if (primaryId && !seenIds.has(primaryId)) {
          seenIds.add(primaryId)
          const history = group.filter((a) => (a.alert_id || a.id) !== primaryId)
          primaryAlerts.push({ alert: primary, history })
        }
      }
    }
    return primaryAlerts
  }, [filteredAutoAlerts])

  // Segregate into 6 canonical market segments across baseViewModeAlerts (SSOT)
  const { fnoIndexCount, fnoStockCount, equityCount, commodityCount, currencyCount, cryptoCount, totalSegmentCount } = useMemo(() => {
    let fi = 0, fs = 0, e = 0, c = 0, cu = 0, cr = 0
    for (const a of baseViewModeAlerts) {
      const seg = classifyAlertSegment(a)
      if (seg === 'FNO_INDEX') fi++
      else if (seg === 'FNO_STOCK') fs++
      else if (seg === 'COMMODITY') c++
      else if (seg === 'CURRENCY') cu++
      else if (seg === 'CRYPTO') cr++
      else e++
    }
    const total = fi + fs + e + c + cu + cr
    return { fnoIndexCount: fi, fnoStockCount: fs, equityCount: e, commodityCount: c, currencyCount: cu, cryptoCount: cr, totalSegmentCount: total }
  }, [baseViewModeAlerts])

  const { groupedFnoIndexAlerts, groupedFnoStockAlerts, groupedEquityAlerts, groupedCommodityAlerts, groupedCurrencyAlerts, groupedCryptoAlerts } = useMemo(() => {
    const fnoIdx = []
    const fnoStk = []
    const equity = []
    const commodity = []
    const currency = []
    const crypto = []
    for (const item of groupedAutoAlerts) {
      const seg = classifyAlertSegment(item.alert)
      if (seg === 'FNO_INDEX') fnoIdx.push(item)
      else if (seg === 'FNO_STOCK') fnoStk.push(item)
      else if (seg === 'COMMODITY') commodity.push(item)
      else if (seg === 'CURRENCY') currency.push(item)
      else if (seg === 'CRYPTO') crypto.push(item)
      else equity.push(item)
    }
    return {
      groupedFnoIndexAlerts: fnoIdx,
      groupedFnoStockAlerts: fnoStk,
      groupedEquityAlerts: equity,
      groupedCommodityAlerts: commodity,
      groupedCurrencyAlerts: currency,
      groupedCryptoAlerts: crypto,
    }
  }, [groupedAutoAlerts])

  const allVisibleGrouped = useMemo(() => {
    return [
      ...groupedFnoIndexAlerts,
      ...groupedFnoStockAlerts,
      ...groupedEquityAlerts,
      ...groupedCommodityAlerts,
      ...groupedCurrencyAlerts,
      ...groupedCryptoAlerts,
    ]
  }, [groupedFnoIndexAlerts, groupedFnoStockAlerts, groupedEquityAlerts, groupedCommodityAlerts, groupedCurrencyAlerts, groupedCryptoAlerts])

  const activeSelectedItem = useMemo(() => {
    if (!allVisibleGrouped.length) return null
    if (selectedAlertId) {
      const found = allVisibleGrouped.find(
        (item) => (item.alert.alert_id || item.alert.id || item.alert.symbol) === selectedAlertId
      )
      if (found) return found
    }
    return allVisibleGrouped[0]
  }, [allVisibleGrouped, selectedAlertId])

  const activeSelectedAlert = activeSelectedItem?.alert || null
  const activeSelectedHistory = activeSelectedItem?.history || []

  // ── Keyboard-First Rapid Scanning (J / K / T / A / Space) ────────────────
  useEffect(() => {
    const handleKeyDown = (e) => {
      const tag = document.activeElement?.tagName?.toLowerCase()
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return

      if (e.key === 'j' || e.key === 'ArrowDown') {
        if (!allVisibleGrouped.length) return
        e.preventDefault()
        const currentIdx = allVisibleGrouped.findIndex(
          (item) => (item.alert.alert_id || item.alert.id || item.alert.symbol) === (activeSelectedAlert?.alert_id || activeSelectedAlert?.id || activeSelectedAlert?.symbol)
        )
        const nextIdx = currentIdx < allVisibleGrouped.length - 1 ? currentIdx + 1 : 0
        const nextAlt = allVisibleGrouped[nextIdx]?.alert
        if (nextAlt) setSelectedAlertId(nextAlt.alert_id || nextAlt.id || nextAlt.symbol)
      } else if (e.key === 'k' || e.key === 'ArrowUp') {
        if (!allVisibleGrouped.length) return
        e.preventDefault()
        const currentIdx = allVisibleGrouped.findIndex(
          (item) => (item.alert.alert_id || item.alert.id || item.alert.symbol) === (activeSelectedAlert?.alert_id || activeSelectedAlert?.id || activeSelectedAlert?.symbol)
        )
        const prevIdx = currentIdx > 0 ? currentIdx - 1 : allVisibleGrouped.length - 1
        const prevAlt = allVisibleGrouped[prevIdx]?.alert
        if (prevAlt) setSelectedAlertId(prevAlt.alert_id || prevAlt.id || prevAlt.symbol)
      } else if (e.key === 't' || e.key === 'T') {
        if (activeSelectedAlert && !activeSelectedAlert.is_invalidated) {
          e.preventDefault()
          handleOpenTicket(activeSelectedAlert)
        }
      } else if (e.key === 'a' || e.key === 'A') {
        if (activeSelectedAlert?.symbol) {
          e.preventDefault()
          handleAnalyze(activeSelectedAlert.symbol)
        }
      }
    }

    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [allVisibleGrouped, activeSelectedAlert, handleOpenTicket, handleAnalyze])

  const renderAlertList = (items) => {
    if (!items || items.length === 0) return null

    if (densityMode === 'table') {
      return (
        <AlertTableView
          items={items}
          onTrade={handleOpenTicket}
          onSendTelegram={handleOpenTelegramModal}
          onDismiss={handleDismissAlert}
          onAnalyze={handleAnalyze}
          selectedAlertId={activeSelectedAlert?.alert_id || activeSelectedAlert?.id || activeSelectedAlert?.symbol}
          onSelectAlert={(a) => setSelectedAlertId(a.alert_id || a.id || a.symbol)}
        />
      )
    }

    return (
      <VirtualizedCardList
        items={items}
        threshold={24}
        estimateSize={densityMode === 'compact' ? 76 : densityMode === 'split' ? 165 : 290}
        className={densityMode === 'compact' ? 'space-y-1.5' : densityMode === 'split' ? 'space-y-2' : 'space-y-3'}
        getItemKey={({ alert: alt }) => alt.alert_id || alt.id || alt.symbol}
        renderItem={({ alert: alt, history }) => {
          const alertKey = alt.alert_id || alt.id || alt.symbol
          const isRowExpanded = expandedRows.has(alertKey)
          const isSelected = (activeSelectedAlert?.alert_id || activeSelectedAlert?.id || activeSelectedAlert?.symbol) === alertKey

          if (densityMode === 'split') {
            return (
              <AlertTriageCard
                key={alertKey}
                alert={alt}
                isSelected={isSelected}
                onSelect={() => setSelectedAlertId(alertKey)}
                onTrade={handleOpenTicket}
                onAnalyze={handleAnalyze}
                onSendTelegram={handleOpenTelegramModal}
                onDismiss={handleDismissAlert}
              />
            )
          }

          if (densityMode === 'compact') {
            return (
              <div key={alertKey}>
                <AlertCompactRow
                  alert={alt}
                  onSendTelegram={handleOpenTelegramModal}
                  onTrade={handleOpenTicket}
                  onExpand={() => toggleExpandRow(alertKey)}
                  onDismiss={handleDismissAlert}
                  isExpanded={isRowExpanded}
                />
                {isRowExpanded && (
                  <div className="mt-1.5 ml-3 border-l-2 border-gold/30 pl-3">
                    <AutoAlertCard
                      alert={alt}
                      onAnalyze={handleAnalyze}
                      onInspectOptions={handleInspectOptions}
                      onOpenTicket={handleOpenTicket}
                      onArchiveToggle={handleArchiveToggle}
                      onClearLockout={handleClearLockout}
                      onDismiss={handleDismissAlert}
                      archiving={archiving}
                      historyAttempts={history}
                      densityMode="compact"
                      embedded={true}
                    />
                  </div>
                )}
              </div>
            )
          }

          // Expanded mode
          return (
            <div key={alertKey}>
              <AutoAlertCard
                alert={alt}
                onAnalyze={handleAnalyze}
                onInspectOptions={handleInspectOptions}
                onOpenTicket={handleOpenTicket}
                onArchiveToggle={handleArchiveToggle}
                onClearLockout={handleClearLockout}
                onDismiss={handleDismissAlert}
                archiving={archiving}
                historyAttempts={history}
                densityMode={densityMode}
              />
            </div>
          )
        }}
      />
    )
  }

  return (
    <>
    <div
      ref={scrollContainerRef}
      onScroll={handleScroll}
      className="flex-1 overflow-y-auto p-2 sm:p-2.5 space-y-2 font-ui"
      style={{ background: 'var(--color-surface)', overflowAnchor: 'auto' }}
    >
      {/* Header Bar */}
      <header className="flex items-center justify-between flex-wrap gap-2">
        <div>
          <h1 className="text-lg font-black tracking-wide flex items-center gap-2">
            🔔 Institutional Alert Center
          </h1>
          <p className="text-xs" style={{ color: 'var(--color-muted)' }}>
            Real-time early warnings · NSE / NFO / MCX / CDS · Live vs Test · Proactive Invalidation
          </p>
        </div>

        {/* Tab switcher */}
        <div className="flex items-center gap-1 p-1 rounded-xl bg-elevated border border-border">
          <button
            onClick={() => setActiveTab('auto')}
            className={`px-3 py-1 text-xs font-bold rounded-lg transition-all ${
              activeTab === 'auto' ? 'bg-gold text-panel font-black shadow-sm' : 'text-muted hover:text-text'
            }`}
          >
            ⚡ Live Auto-Alerts ({autoAlerts.length})
          </button>
          <button
            onClick={() => setActiveTab('manual')}
            className={`px-3 py-1 text-xs font-bold rounded-lg transition-all ${
              activeTab === 'manual' ? 'bg-gold text-panel font-black shadow-sm' : 'text-muted hover:text-text'
            }`}
          >
            🔔 Manual ({alerts.length})
          </button>
          <button
            onClick={() => setActiveTab('movers')}
            className={`px-3 py-1 text-xs font-bold rounded-lg transition-all ${
              activeTab === 'movers' ? 'bg-amber-400 text-panel font-black shadow-sm' : 'text-muted hover:text-text'
            }`}
          >
            🔬 Movers Autopsy
          </button>
        </div>
      </header>

      {/* Invalidation Alert Banner */}
      {invalidatedCount > 0 && activeTab === 'auto' && (
        <div className="p-3 rounded-2xl bg-rose-500/10 border border-rose-500/35 text-rose-800 dark:text-rose-200 flex items-center justify-between gap-3 animate-slide-up-fade">
          <div className="flex items-center gap-2.5 text-xs min-w-0 flex-1">
            <span className="text-xl flex-shrink-0">🛑</span>
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 flex-wrap">
                <span className="font-bold">
                  ⚠️ {invalidatedCount} Trade {invalidatedCount === 1 ? 'Setup' : 'Setups'} Invalidated:
                </span>
                <span className="text-[10px] px-1.5 py-0.5 rounded font-mono bg-rose-500/20 text-rose-700 dark:text-rose-300 border border-rose-500/30">
                  SL breached / thesis invalidated
                </span>
              </div>
              <p className="mt-0.5 text-rose-700 dark:text-rose-300/80 truncate">
                {uniqueInvalidatedList.slice(0, 4).join(', ')}
                {uniqueInvalidatedList.length > 4 ? ` +${uniqueInvalidatedList.length - 4} more` : ''} no longer valid due to stop-loss breach or structural failure.
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2 flex-shrink-0">
            <button
              onClick={() => {
                setSelectedFilter('INVALIDATED')
                setSelectedStage('ALL')
              }}
              className="btn btn-sm btn-ghost text-rose-700 dark:text-rose-300 hover:bg-rose-500/20 text-xs flex-shrink-0 border border-rose-500/30 font-bold"
              title="Filter view to inspect invalidated setups"
            >
              View Invalidated ({invalidatedCount}) →
            </button>
            <button
              onClick={handleArchiveAllInvalidated}
              disabled={archivingInvalidated}
              className="btn btn-sm bg-rose-500/20 hover:bg-rose-500/30 text-rose-800 dark:text-rose-200 border border-rose-500/40 text-xs flex-shrink-0 font-bold flex items-center gap-1 cursor-pointer"
              title="Move all invalidated setups to Archived & History to clean the active radar"
            >
              <span>📦</span>
              <span>{archivingInvalidated ? 'Archiving…' : `Archive All (${invalidatedCount})`}</span>
            </button>
            <button
              onClick={handleDismissInvalidationBanner}
              className="p-1 rounded-lg hover:bg-rose-500/20 text-rose-500 dark:text-rose-400 hover:text-rose-700 dark:hover:text-rose-200 transition-colors text-sm font-bold leading-none cursor-pointer"
              title="Dismiss banner for this session"
            >
              ✕
            </button>
          </div>
        </div>
      )}

      {/* Broker L2 WebSocket Depth Streaming Notice */}
      {brokerStatusReady && !hasActiveBrokerSession && activeTab === 'auto' && (
        <div className="p-3 rounded-2xl bg-amber-500/10 border border-amber-500/35 text-amber-800 dark:text-amber-200 flex items-center justify-between gap-3 animate-slide-up-fade">
          <div className="flex items-center gap-2.5 text-xs">
            <span className="text-xl flex-shrink-0">⚠️</span>
            <div>
              <div className="font-bold flex items-center gap-2">
                <span>NO ACTIVE BROKER CONNECTION — Level-2 Order Book Streaming Offline</span>
                <span className="text-[11px] px-1.5 py-0.5 rounded font-mono font-bold bg-amber-500/15 dark:bg-amber-500/20 text-amber-800 dark:text-amber-300 border border-amber-500/30 dark:border-amber-500/40">
                  SYNTHETIC L1 ACTIVE
                </span>
              </div>
              <p className="text-amber-800/80 dark:text-amber-300/80 text-[11px] mt-0.5">
                Real-time broker order book depth (OBI & Iceberg detection) requires an active authenticated broker session. Trade setups are currently using tick-level OHLCV and volume delta reconstruction.
              </p>
            </div>
          </div>
          <button
            onClick={() => setActiveView('settings')}
            className="btn btn-sm btn-ghost text-amber-800 dark:text-amber-300 hover:bg-amber-500/20 text-xs flex-shrink-0 border border-amber-500/30 font-bold"
          >
            Connect Broker →
          </button>
        </div>
      )}

      {/* ── TAB 1: Real-Time Auto-Alerts ────────────────────────────── */}
      {activeTab === 'auto' && (
        <div className="space-y-3">
          {/* Institutional Unified High-Density Control Center */}
          <div
            className="p-2.5 rounded-2xl border border-border/80 space-y-2 relative z-30 shadow-md"
            style={{ backgroundColor: 'var(--color-panel, #0d1320)' }}
          >

            {/* ROW 1: View Mode + 5-way Segment Rail + Scan Now + Tools */}
            <div className="flex items-center justify-between flex-wrap gap-2">
              {/* Left: View Mode pills */}
              <div className="flex items-center gap-0.5 p-0.5 rounded-xl bg-surface/90 border border-border/60">
                <button
                  onClick={() => setAutoViewMode('ACTIVE')}
                  className={`flex items-center gap-1.5 px-3 py-1.5 text-xs font-black rounded-lg transition-all ${
                    autoViewMode === 'ACTIVE'
                      ? 'bg-emerald-500/15 dark:bg-emerald-500/20 text-emerald-800 dark:text-emerald-300 border border-emerald-400/50 dark:border-emerald-500/40 shadow-sm'
                      : 'text-muted hover:text-text'
                  }`}
                  title="Show only valid active trades (removes clutter)"
                >
                  <span className="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse flex-shrink-0" />
                  <span>Active Valid Trades</span>
                  <span className="text-[10px] px-1.5 py-px rounded-full font-mono bg-emerald-500/20 dark:bg-emerald-500/30 text-emerald-800 dark:text-emerald-200">
                    {activeCount}
                  </span>
                </button>

                <button
                  onClick={() => setAutoViewMode('TODAY')}
                  className={`flex items-center gap-1.5 px-3 py-1.5 text-xs font-bold rounded-lg transition-all ${
                    autoViewMode === 'TODAY'
                      ? 'bg-sky-500/15 dark:bg-sky-500/25 text-sky-800 dark:text-sky-300 border border-sky-400/50 dark:border-sky-500/40 shadow-sm'
                      : 'text-muted hover:text-text'
                  }`}
                  title="View all trades triggered in today's market session (active + completed + invalidated)"
                >
                  <span>☀️ Today's Session</span>
                  <span className="text-[10px] px-1.5 py-px rounded-full font-mono bg-sky-500/20 dark:bg-sky-500/30 text-sky-800 dark:text-sky-200">
                    {todayCount}
                  </span>
                </button>

                <button
                  onClick={() => setAutoViewMode('ARCHIVED')}
                  className={`flex items-center gap-1.5 px-3 py-1.5 text-xs font-bold rounded-lg transition-all ${
                    autoViewMode === 'ARCHIVED'
                      ? 'bg-amber-500/15 dark:bg-amber-500/20 text-amber-800 dark:text-amber-300 border border-amber-400/50 dark:border-amber-500/40 shadow-sm'
                      : 'text-muted hover:text-text'
                  }`}
                  title="View archived, completed, and invalidated trades"
                >
                  <span>📁 Archived & History</span>
                  <span className="text-[10px] px-1.5 py-px rounded-full font-mono bg-amber-500/20 dark:bg-amber-500/30 text-amber-800 dark:text-amber-200">
                    {archivedCount}
                  </span>
                </button>

                <button
                  onClick={() => setAutoViewMode('ALL')}
                  className={`flex items-center gap-1.5 px-2.5 py-1.5 text-xs font-medium rounded-lg transition-all ${
                    autoViewMode === 'ALL'
                      ? 'bg-indigo-500/20 text-indigo-300 border border-indigo-500/40 shadow-sm'
                      : 'text-muted hover:text-text'
                  }`}
                  title="Show all records"
                >
                  All ({totalAlertsCount})
                </button>
              </div>

              {/* Right: Scan Now + Clean >3d Old + Tools dropdown */}
              <div className="flex items-center gap-1.5">
                <button
                  onClick={handleScanNow}
                  disabled={scanning || scanningSwing}
                  className="btn btn-sm btn-gold text-xs flex items-center gap-1 font-bold shadow-sm py-1 px-3"
                  title="Scan live market feeds now"
                >
                  {scanning ? '⚡ Scanning…' : '⚡ Scan Now'}
                </button>

                <button
                  onClick={handleScanSwing}
                  disabled={scanningSwing || scanning}
                  className="btn btn-sm btn-ghost text-xs text-sky-400 border border-sky-500/30 hover:bg-sky-500/10 flex items-center gap-1 font-bold shadow-sm py-1 px-2.5 transition-all"
                  title="Deep quantitative sweep across NSE & BSE for institutional swing, positional, and multibagger setups"
                >
                  {scanningSwing ? '🌊 Scanning Swings…' : '🌊 Scan Swings'}
                </button>

                <button
                  onClick={handleScanFNOSwing}
                  disabled={scanningSwing || scanning}
                  className="btn btn-sm btn-ghost text-xs text-indigo-400 border border-indigo-500/30 hover:bg-indigo-500/10 flex items-center gap-1 font-bold shadow-sm py-1 px-2.5 transition-all"
                  title="Institutional scan for F&O underlying stock setups with resolved monthly options & futures (NRML)"
                >
                  {scanningSwing ? '⚡ Scanning F&O…' : '⚡ F&O Swings'}
                </button>

                <button
                  onClick={() => handleCleanupOld(3)}
                  disabled={cleaning}
                  className="btn btn-sm btn-ghost text-xs text-muted hover:text-amber-300 border border-border flex items-center gap-1 py-1 px-2.5"
                  title="Clean up expired derivative contracts and archived records older than 3 days. Active valid trades are never deleted."
                >
                  <span>{cleaning ? '🧹 Cleaning…' : '🧹 Clean >3d Old'}</span>
                </button>

                {/* Unified ⚙️ Tools dropdown (maintenance + simulation + clear) */}
                <div className={`relative ${showTools ? 'z-50' : 'z-auto'}`} ref={toolsMenuRef}>
                  <button
                    onClick={() => setShowTools((v) => !v)}
                    className={`btn btn-sm btn-ghost text-xs border flex items-center gap-1 py-1 px-2.5 transition-all ${
                      showTools ? 'text-gold border-gold/50 bg-gold/10' : 'text-muted border-border hover:text-text'
                    }`}
                    title="Maintenance, simulation & dev tools"
                  >
                    <span>⚙️ Tools</span>
                    <span className="text-[10px]">{showTools ? '▲' : '▼'}</span>
                  </button>
                  {showTools && (
                    <div
                      className="absolute right-0 top-full mt-1.5 w-72 p-2 rounded-xl bg-panel border border-border shadow-2xl z-50 space-y-0.5 text-xs animate-slide-up-fade"
                      style={{ backdropFilter: 'blur(16px)', background: 'var(--color-panel)' }}
                    >
                      {/* Maintenance section */}
                      <div className="text-[10px] font-bold text-muted uppercase px-2 py-1 tracking-wider">🧹 Maintenance</div>
                      {expiredCount > 0 && (
                        <button
                          onClick={() => { handlePurgeExpired(); setShowTools(false) }}
                          disabled={purging}
                          className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-rose-300 flex items-center gap-2 cursor-pointer transition-colors"
                        >
                          <span>🧹</span>
                          <div>
                            <span className="font-bold block">Purge Expired Contracts ({expiredCount})</span>
                            <span className="text-[10px] text-muted">Remove derivative alerts past expiry date</span>
                          </div>
                        </button>
                      )}
                      <button
                        onClick={() => { handleCleanupOld(3); setShowTools(false) }}
                        disabled={cleaning}
                        className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-amber-300 flex items-center gap-2 cursor-pointer transition-colors"
                      >
                        <span>🧹</span>
                        <div>
                          <span className="font-bold block">{cleaning ? 'Cleaning…' : 'Clean Archived >3 Days Old'}</span>
                          <span className="text-[10px] text-muted">Active valid trades are never deleted</span>
                        </div>
                      </button>
                      {invalidatedCount > 0 && (
                        <button
                          onClick={() => { handleArchiveAllInvalidated(); setShowTools(false) }}
                          disabled={archivingInvalidated}
                          className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-rose-400 flex items-center gap-2 cursor-pointer transition-colors"
                        >
                          <span>📦</span>
                          <div>
                            <span className="font-bold block">Archive All Invalidated ({invalidatedCount})</span>
                            <span className="text-[10px] text-muted">Move invalidated setups to history tab</span>
                          </div>
                        </button>
                      )}
                      {autoAlerts.length > 0 && (
                        <button
                          onClick={() => { handleClearAuto(); setShowTools(false) }}
                          className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-rose-400 flex items-center gap-2 cursor-pointer transition-colors"
                        >
                          <span>🗑️</span>
                          <div>
                            <span className="font-bold block">Clear Entire Alert Feed</span>
                            <span className="text-[10px] text-muted">Emergency reset — removes all alerts from view</span>
                          </div>
                        </button>
                      )}
                      {/* Purge Test / Simulation alerts button */}
                      <button
                        onClick={() => { handleClearTestAlerts(); setShowTools(false) }}
                        className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-purple-400 flex items-center gap-2 cursor-pointer transition-colors"
                      >
                        <span>🧪</span>
                        <div>
                          <span className="font-bold block">Clear Test / Simulated Alerts</span>
                          <span className="text-[10px] text-muted">Purge simulated cards without affecting live feeds</span>
                        </div>
                      </button>

                      {/* Simulation section */}
                      <div className="border-t border-border/40 mt-1 pt-1">
                        <div className="text-[10px] font-bold text-muted uppercase px-2 py-1 tracking-wider">🧪 Simulation Tools</div>
                      </div>
                      <button
                        onClick={() => { handleTriggerTestTarget('T1', true); setShowTools(false) }}
                        disabled={testing}
                        className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-cyan-300 flex items-center gap-2 cursor-pointer transition-colors"
                      >
                        <span>🎯</span>
                        <div>
                          <span className="font-bold block">Simulate Target 1 Hit</span>
                          <span className="text-[10px] text-muted">Triggers partial lock & breakeven trail</span>
                        </div>
                      </button>
                      <button
                        onClick={() => { handleTriggerTestTarget('FINAL', false); setShowTools(false) }}
                        disabled={testing}
                        className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-amber-300 flex items-center gap-2 cursor-pointer transition-colors"
                      >
                        <span>🏁</span>
                        <div>
                          <span className="font-bold block">Simulate Final Target Hit</span>
                          <span className="text-[10px] text-muted">Triggers full profit exit guidance</span>
                        </div>
                      </button>
                      <button
                        onClick={() => { handleTriggerTestTarget('TRAIL', true); setShowTools(false) }}
                        disabled={testing}
                        className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-blue-300 flex items-center gap-2 cursor-pointer transition-colors"
                      >
                        <span>📈</span>
                        <div>
                          <span className="font-bold block">Simulate Trailing Stop Ratchet</span>
                          <span className="text-[10px] text-muted">Simulates ATR trailing stop update</span>
                        </div>
                      </button>
                      <button
                        onClick={() => { handleTriggerTest(true); setShowTools(false) }}
                        disabled={testing}
                        className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-rose-300 flex items-center gap-2 cursor-pointer transition-colors"
                      >
                        <span>⚠️</span>
                        <div>
                          <span className="font-bold block">Simulate Invalidation</span>
                          <span className="text-[10px] text-muted">Simulates stop-loss breach & post-mortem</span>
                        </div>
                      </button>
                      <button
                        onClick={() => { handleTriggerTest(false); setShowTools(false) }}
                        disabled={testing}
                        className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-elevated text-purple-300 flex items-center gap-2 cursor-pointer transition-colors"
                      >
                        <span>🧪</span>
                        <div>
                          <span className="font-bold block">Send Test Alert (Gamma Blast)</span>
                          <span className="text-[10px] text-muted">Verifies alert pipeline end-to-end</span>
                        </div>
                      </button>
                    </div>
                  )}
                </div>
              </div>
            </div>

            {/* Session Inactive Alerts Indicator Banner */}
            {autoViewMode === 'ACTIVE' && todayClosedCount > 0 && (
              <div className="flex items-center justify-between px-3 py-1.5 rounded-xl bg-sky-500/10 border border-sky-500/25 text-sky-800 dark:text-sky-200 text-xs animate-slide-up-fade">
                <div className="flex items-center gap-2">
                  <span>☀️</span>
                  <span>
                    <b>{todayClosedCount} earlier setup{todayClosedCount > 1 ? 's' : ''}</b> completed or closed in today's session.
                  </span>
                </div>
                <button
                  onClick={() => setAutoViewMode('TODAY')}
                  className="font-bold text-sky-700 dark:text-sky-300 hover:text-sky-900 dark:hover:text-sky-100 flex items-center gap-1 cursor-pointer underline text-[11px]"
                >
                  <span>View Full Session ({todayCount})</span>
                  <span>→</span>
                </button>
              </div>
            )}

            {/* ROW 1.5: Horizon Filter Segmented Tabs */}
            <div className="flex items-center justify-between gap-2 flex-wrap pb-1">
              <div className="flex items-center gap-1 p-0.5 rounded-xl bg-surface/90 border border-border/70 text-xs font-mono flex-wrap">
                <span className="text-[10px] text-muted uppercase font-ui font-semibold px-2">Trading Horizon:</span>
                {[
                  { id: 'ALL', label: 'All Setups', icon: '🌐' },
                  { id: 'INTRADAY', label: 'Intraday Scalps', icon: '⚡' },
                  { id: 'SWING_ALL', label: 'Swing Setups', icon: '📈' },
                  { id: '0DTE', label: '0DTE Options', icon: '🎯' },
                  { id: 'DEFINED_RISK', label: 'Spreads / Condors', icon: '🛡️' },
                ].map((tab) => {
                  const isActive = (selectedHorizon === tab.id) || (tab.id === 'ALL' && isAllOrEmpty(selectedHorizon))
                  return (
                    <button
                      key={tab.id}
                      onClick={() => setSelectedHorizon(tab.id === 'ALL' ? 'ALL' : tab.id)}
                      className={`flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-bold transition-all cursor-pointer ${
                        isActive
                          ? 'bg-elevated border border-gold/60 text-gold shadow-sm font-black'
                          : 'border border-transparent text-muted hover:text-text hover:bg-elevated/60'
                      }`}
                    >
                      <span>{tab.icon}</span>
                      <span>{tab.label}</span>
                    </button>
                  )
                })}
              </div>
            </div>

            {/* ROW 2: Multi-Select Segment Rail & Delivery Routing */}
            <div className="flex items-center justify-between gap-2 flex-wrap">
              <div className="flex items-center gap-1 p-0.5 rounded-xl bg-surface/90 border border-border/60 w-fit flex-wrap">
                {/* All Markets master button */}
                <button
                  onClick={() => handleToggleSegment('ALL')}
                  className={`flex items-center gap-1.5 px-3 py-1.5 text-xs font-bold rounded-lg transition-all ${
                    isAllSegmentsSelected
                      ? 'bg-gold text-surface shadow-sm font-black'
                      : 'text-muted hover:text-text hover:bg-elevated'
                  }`}
                  title={`Include all market segments (${totalSegmentCount} total setups across ${groupedAutoAlerts.length} symbol cards)`}
                >
                  <span>🌐 All Segments</span>
                  <span className={`text-[10px] font-mono px-1.5 py-px rounded-full ${
                    isAllSegmentsSelected ? 'bg-black/20 font-bold' : 'bg-elevated'
                  }`}>{totalSegmentCount}</span>
                  {isAllSegmentsSelected && groupedAutoAlerts.length !== totalSegmentCount && (
                    <span className={`text-[11px] font-mono opacity-70 hidden sm:inline ${
                      isAllSegmentsSelected ? 'text-black/80 dark:text-black/70 font-semibold' : 'text-muted'
                    }`} title={`${totalSegmentCount} total setups deduplicated into ${groupedAutoAlerts.length} symbol cards`}>
                      ({groupedAutoAlerts.length} cards)
                    </span>
                  )}
                </button>

                {/* Individual Segment multi-select pills */}
                {[
                  { id: 'FNO_INDEX', label: '⚡ F&O Indices',      count: fnoIndexCount,  activeColor: 'bg-indigo-500/15 dark:bg-indigo-500/25 text-indigo-800 dark:text-indigo-200 border-indigo-400/60 dark:border-indigo-500/50' },
                  { id: 'FNO_STOCK', label: '🎯 F&O Stocks',       count: fnoStockCount,  activeColor: 'bg-purple-500/15 dark:bg-purple-500/25 text-purple-800 dark:text-purple-200 border-purple-400/60 dark:border-purple-500/50' },
                  { id: 'EQUITY',    label: '🏢 Cash Equity',      count: equityCount,    activeColor: 'bg-emerald-500/15 dark:bg-emerald-500/25 text-emerald-800 dark:text-emerald-200 border-emerald-400/60 dark:border-emerald-500/50' },
                  { id: 'COMMODITY', label: '🌙 Commodity (MCX)',  count: commodityCount, activeColor: 'bg-amber-500/15 dark:bg-amber-500/25 text-amber-800 dark:text-amber-200 border-amber-400/60 dark:border-amber-500/50' },
                  { id: 'CURRENCY',  label: '💱 Currency (CDS)',   count: currencyCount,  activeColor: 'bg-cyan-500/15 dark:bg-cyan-500/25 text-cyan-800 dark:text-cyan-200 border-cyan-400/60 dark:border-cyan-500/50' },
                  { id: 'CRYPTO',    label: '🪙 Crypto 24x7',      count: cryptoCount,    activeColor: 'bg-amber-500/15 dark:bg-amber-500/25 text-amber-800 dark:text-amber-200 border-amber-400/60 dark:border-amber-500/50' },
                ].map((seg) => {
                  const isSelected = selectedSegments.has(seg.id)
                  return (
                    <button
                      key={seg.id}
                      onClick={() => handleToggleSegment(seg.id)}
                      className={`flex items-center gap-1.5 px-3 py-1.5 text-xs rounded-lg border transition-all ${
                        isSelected
                          ? `${seg.activeColor} shadow-sm font-bold`
                          : 'border-transparent text-muted hover:text-text hover:bg-elevated opacity-60'
                      }`}
                      title={`Toggle ${seg.label} (${isSelected ? 'Included — click to remove' : 'Excluded — click to add'})`}
                    >
                      <span className={`w-1.5 h-1.5 rounded-full transition-all ${
                        isSelected ? 'bg-current shadow-[0_0_6px_currentColor]' : 'bg-muted/40'
                      }`} />
                      <span>{seg.label}</span>
                      <span className={`text-[10px] font-mono px-1.5 py-px rounded-full ${
                        isSelected ? 'bg-black/10 dark:bg-black/20 font-bold' : 'bg-elevated'
                      }`}>{seg.count}</span>
                    </button>
                  )
                })}
              </div>

              {/* Quick Alert Routing & Preferences button */}
              <button
                onClick={() => setShowRoutingModal(true)}
                className="btn btn-sm btn-ghost text-xs border border-border/80 hover:border-gold/60 text-muted hover:text-gold flex items-center gap-1.5 py-1.5 px-3 rounded-xl transition-all shadow-sm"
                title="Configure which markets send Telegram pushes, appear in UI, and sound chimes"
              >
                <span>⚙️ Alert Routing Matrix</span>
                <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-surface border border-border text-text">
                  {isAllSegmentsSelected ? 'ALL 6' : `${selectedSegments.size} ACTIVE`}
                </span>
              </button>
            </div>

            {/* ROW 3: Search + Category chips + Dropdowns */}
            <div className="flex items-center justify-between flex-wrap gap-2 pt-1.5 border-t border-border/40 text-[11px] relative z-20">
              <div className="flex items-center gap-2 flex-wrap min-w-0">
                {/* Symbol / Contract Search Input with Typeahead, Directives & Aliases */}
                <SmartSearchBox
                  value={searchQuery}
                  onChange={setSearchQuery}
                  placeholder="🔍 Symbol, strike, or rr:>3…"
                  activeItems={baseViewModeAlerts}
                  colorTheme="gold"
                  className="w-52 sm:w-64 flex-shrink-0"
                />

                {/* Category / Setup Dropdown (Multi-Select Excel Style) */}
                <MultiSelectDropdown
                  title="Category"
                  allLabel="All Categories / Setups"
                  options={CATEGORY_OPTIONS}
                  selected={selectedFilter}
                  onChange={setSelectedFilter}
                  colorTheme="gold"
                  hiddenSelectTitle="Filter by setup / strategy category"
                  className="max-w-[210px]"
                />

                {/* Horizon Filter Dropdown (Multi-Select Excel Style) */}
                <MultiSelectDropdown
                  title="Horizon"
                  allLabel="All Horizons"
                  options={HORIZON_OPTIONS}
                  selected={selectedHorizon}
                  onChange={setSelectedHorizon}
                  colorTheme="sky"
                  hiddenSelectTitle="Filter by trade time horizon & ETA"
                />
              </div>

              {/* Right: compact inline dropdowns + density + sort + reset */}
              <div className="flex items-center gap-1.5 flex-wrap">
                {/* Direction Filter */}
                <MultiSelectDropdown
                  title="Direction"
                  allLabel="All Directions"
                  options={DIRECTION_OPTIONS}
                  selected={selectedDirection}
                  onChange={setSelectedDirection}
                  colorTheme="emerald"
                  hiddenSelectTitle="Filter by direction"
                />

                {/* Execution Vehicle Filter */}
                <MultiSelectDropdown
                  title="Vehicle"
                  allLabel="All Vehicles"
                  options={VEHICLE_OPTIONS}
                  selected={selectedVehicle}
                  onChange={setSelectedVehicle}
                  colorTheme="sapphire"
                  hiddenSelectTitle="Filter by execution vehicle"
                />

                {/* Stage Filter */}
                <MultiSelectDropdown
                  title="Stage"
                  allLabel="All Stages"
                  options={STAGE_OPTIONS}
                  selected={selectedStage}
                  onChange={setSelectedStage}
                  colorTheme="gold"
                  hiddenSelectTitle="Filter by trade lifecycle stage"
                />

                {/* Environment Filter */}
                <MultiSelectDropdown
                  title="Environment"
                  allLabel="All Envs"
                  options={ENV_OPTIONS}
                  selected={selectedEnv}
                  onChange={setSelectedEnv}
                  colorTheme="sapphire"
                  hiddenSelectTitle="Filter by environment"
                />

                {/* Sort Order */}
                <select
                  value={selectedSort}
                  onChange={(e) => setSelectedSort(e.target.value)}
                  className="text-xs py-1 px-2.5 rounded-lg bg-surface border border-border text-text hover:border-gold/50 focus:outline-none focus:border-gold transition-colors font-sans cursor-pointer w-auto"
                  title="Sort alerts (Multi-sort enabled)"
                >
                  <option value="NEWEST">⏱ Newest First</option>
                  <option value="CONFIDENCE">⭐ Conviction ↓ + Newest</option>
                  <option value="STAGE">🔥 Stage Priority + Newest</option>
                  <option value="RR_RATIO">📊 R:R Ratio ↓ + Newest</option>
                </select>

                {/* Density Mode */}
                <div className="flex items-center gap-0.5 p-0.5 rounded-lg bg-surface border border-border">
                  <button
                    onClick={() => {
                      setDensityMode('compact')
                      try { localStorage.setItem('chanakya_alerts_density_mode', 'compact') } catch (_) {}
                    }}
                    className={`px-2 py-0.5 rounded text-xs font-bold transition-all ${
                      densityMode === 'compact' ? 'bg-gold/20 text-gold shadow-sm' : 'text-muted hover:text-text'
                    }`}
                    title="Compact card view"
                  >▤ Compact</button>
                  <button
                    onClick={() => {
                      setDensityMode('split')
                      try { localStorage.setItem('chanakya_alerts_density_mode', 'split') } catch (_) {}
                    }}
                    className={`px-2 py-0.5 rounded text-xs font-bold transition-all ${
                      densityMode === 'split' ? 'bg-gold/20 text-gold shadow-sm' : 'text-muted hover:text-text'
                    }`}
                    title="Master-Detail Split View (Triage rail on left, Institutional Trade Inspector on right)"
                  >◫ Split</button>
                  <button
                    onClick={() => {
                      setDensityMode('table')
                      try { localStorage.setItem('chanakya_alerts_density_mode', 'table') } catch (_) {}
                    }}
                    className={`px-2 py-0.5 rounded text-xs font-bold transition-all ${
                      densityMode === 'table' ? 'bg-gold/20 text-gold shadow-sm' : 'text-muted hover:text-text'
                    }`}
                    title="Institutional High-Density Quant Table (Sortable columns, monospace figures, 1-click execution)"
                  >▦ Table</button>
                  <button
                    onClick={() => {
                      setDensityMode('expanded')
                      try { localStorage.setItem('chanakya_alerts_density_mode', 'expanded') } catch (_) {}
                    }}
                    className={`px-2 py-0.5 rounded text-xs font-bold transition-all ${
                      densityMode === 'expanded' ? 'bg-gold/20 text-gold shadow-sm' : 'text-muted hover:text-text'
                    }`}
                    title="Expanded card view — all plan details visible by default"
                  >☰ Expanded</button>
                </div>

                {/* Audio Chime Mute/Unmute Toggle */}
                <button
                  onClick={toggleChime}
                  className={`px-2 py-0.5 rounded-lg text-xs font-bold border transition-all flex items-center gap-1 cursor-pointer ${
                    chimeEnabled
                      ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30 hover:bg-emerald-500/25'
                      : 'bg-surface text-muted border-border hover:text-text'
                  }`}
                  title={chimeEnabled ? 'Audio Chime ON: Harmonic ping on ignited alerts (Click to mute)' : 'Audio Chime MUTED (Click to unmute)'}
                >
                  {chimeEnabled ? '🔔 Chime' : '🔕 Muted'}
                </button>

                {/* Reset Filters Button */}
                {(searchQuery || !isAllOrEmpty(selectedFilter) || !isAllOrEmpty(selectedStage) || !isAllOrEmpty(selectedEnv) || !isAllOrEmpty(selectedDirection) || !isAllOrEmpty(selectedVehicle) || !isAllOrEmpty(selectedHorizon) || selectedSegment !== 'ALL' || selectedSort !== 'NEWEST') && (
                  <button
                    onClick={handleResetFilters}
                    className="btn btn-sm btn-ghost text-xs text-gold hover:text-gold-light border border-gold/30 hover:bg-gold/10 flex items-center gap-1 font-bold px-2 py-0.5"
                    title="Reset all filters to defaults"
                  >
                    ✕ Reset
                  </button>
                )}
              </div>
            </div>
          </div>

          {/* Cleanup Status Toast Notice */}
          {cleanupNotice && (
            <div className="p-2.5 rounded-xl bg-surface/90 border border-amber-500/40 text-xs text-amber-800 dark:text-amber-200 flex items-center justify-between gap-2 animate-slide-up-fade">
              <span className="font-mono">{cleanupNotice}</span>
              <button onClick={() => setCleanupNotice(null)} className="text-muted hover:text-text text-xs font-bold">
                ✕
              </button>
            </div>
          )}

          {/* Alert Cards Feed */}
          {autoLoading && autoAlerts.length === 0 ? (
            <UnavailableState title="Checking market feeds" reason="Scanning for real-time Gamma Blasts, Squeezes, Commodity momentum, and Invalidations." size="md" />
          ) : (selectedSegment === 'ALL' && filteredAutoAlerts.length === 0) ? (
            <div className="p-8 text-center rounded-2xl bg-panel border border-border space-y-2">
              <div className="text-3xl">📡</div>
              <div className="text-sm font-bold text-text">No alerts match the current filters</div>
              <p className="text-xs text-muted max-w-md mx-auto">
                The engine monitors NSE F&O, Cash Equity, MCX Commodities (Crude, Gold, Silver), and Currency derivatives.
                Try adjusting the segment rail or clearing the category filter.
              </p>
              <div className="flex items-center justify-center gap-2 pt-2 flex-wrap">
                <button onClick={handleScanNow} disabled={scanning || scanningSwing} className="btn btn-sm btn-gold">
                  ⚡ Scan Now
                </button>
                <button
                  onClick={handleScanSwing}
                  disabled={scanningSwing || scanning}
                  className="btn btn-sm btn-ghost text-sky-400 border border-sky-500/30 hover:bg-sky-500/10 font-bold"
                  title="Deep sweep across NSE & BSE for swing and positional trades"
                >
                  {scanningSwing ? '🌊 Scanning Swings…' : '🌊 Scan Swings (NSE+BSE)'}
                </button>
                <button
                  onClick={handleScanFNOSwing}
                  disabled={scanningSwing || scanning}
                  className="btn btn-sm btn-ghost text-indigo-400 border border-indigo-500/30 hover:bg-indigo-500/10 font-bold"
                  title="Institutional scan for F&O underlying stock setups with resolved monthly options & futures"
                >
                  {scanningSwing ? '⚡ Scanning F&O…' : '⚡ F&O Swings (NRML)'}
                </button>
                {(selectedSegment !== 'ALL' || !isAllOrEmpty(selectedFilter) || !isAllOrEmpty(selectedStage) || !isAllOrEmpty(selectedEnv) || !isAllOrEmpty(selectedDirection) || !isAllOrEmpty(selectedVehicle) || !isAllOrEmpty(selectedHorizon) || searchQuery) && (
                  <button onClick={handleResetFilters} className="btn btn-sm btn-ghost text-gold border border-gold/30">
                    ✕ Clear Filters
                  </button>
                )}
              </div>
            </div>
          ) : (
            /* Section renderer — Tri-modal layout: Split-Pane Master-Detail vs Full-Width Grid/List */
            densityMode === 'split' ? (
              <div className="flex flex-col lg:flex-row gap-4 items-start">
                {/* Master Triage Rail: Left column (42% width) */}
                <div className="w-full lg:w-[42%] flex-shrink-0 space-y-6">
                  {/* 1. Index Derivatives (NIFTY, BANKNIFTY, SENSEX) */}
                  {(selectedSegment === 'ALL' ? groupedFnoIndexAlerts.length > 0 : (selectedSegment === 'FNO_INDEX' || selectedSegment === 'FNO')) && (
                    <div className="space-y-3">
                      <div className="flex items-center justify-between pb-2 border-b border-indigo-500/40">
                        <div className="flex items-center gap-2">
                          <span className="text-base">⚡</span>
                          <h2 className="text-xs font-black uppercase tracking-wider text-indigo-300">
                            Institutional Index Derivatives (NIFTY, BANKNIFTY, SENSEX) ({groupedFnoIndexAlerts.length})
                          </h2>
                        </div>
                        <span className="text-[10px] font-mono text-muted">
                          {selectedSegment === 'FNO_INDEX' ? 'Filtered to Index Derivatives Only' : 'Gamma Blasts · Index Options · 0DTE Scalps · Hedged Spreads'}
                        </span>
                      </div>
                      {groupedFnoIndexAlerts.length === 0 ? (
                        <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                          No active Index F&O alerts matching current filters
                        </div>
                      ) : (
                        renderAlertList(groupedFnoIndexAlerts)
                      )}
                    </div>
                  )}

                  {/* 2. Stock Derivatives (Single-Stock Options & Hedged Spreads) */}
                  {(selectedSegment === 'ALL' ? groupedFnoStockAlerts.length > 0 : (selectedSegment === 'FNO_STOCK' || selectedSegment === 'FNO')) && (
                    <div className="space-y-3">
                      <div className="flex items-center justify-between pb-2 border-b border-purple-500/40">
                        <div className="flex items-center gap-2">
                          <span className="text-base">🎯</span>
                          <h2 className="text-xs font-black uppercase tracking-wider text-purple-300">
                            Institutional Stock Derivatives (Single-Stock Options & Hedged Spreads) ({groupedFnoStockAlerts.length})
                          </h2>
                        </div>
                        <span className="text-[10px] font-mono text-muted">
                          {selectedSegment === 'FNO_STOCK' ? 'Filtered to Stock Derivatives Only' : 'High RVOL Momentum · Single-Stock Options · Hedged Spreads'}
                        </span>
                      </div>
                      {groupedFnoStockAlerts.length === 0 ? (
                        <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                          No active Stock F&O alerts matching current filters
                        </div>
                      ) : (
                        renderAlertList(groupedFnoStockAlerts)
                      )}
                    </div>
                  )}

                  {/* 3. Cash Equity Breakouts & Squeezes */}
                  {(selectedSegment === 'ALL' ? groupedEquityAlerts.length > 0 : selectedSegment === 'EQUITY') && (
                    <div className="space-y-3">
                      <div className="flex items-center justify-between pb-2 border-b border-emerald-500/40">
                        <div className="flex items-center gap-2">
                          <span className="text-base">🏢</span>
                          <h2 className="text-xs font-black uppercase tracking-wider text-emerald-400">
                            Institutional Cash Equity Breakouts & Squeezes ({groupedEquityAlerts.length})
                          </h2>
                        </div>
                        <span className="text-[10px] font-mono text-muted">
                          {selectedSegment === 'EQUITY' ? 'Filtered to Cash Equity Only' : 'VCP · Minervini · SMC · Delivery'}
                        </span>
                      </div>
                      {groupedEquityAlerts.length === 0 ? (
                        <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                          No active Cash Equity alerts matching current filters
                        </div>
                      ) : (
                        renderAlertList(groupedEquityAlerts)
                      )}
                    </div>
                  )}

                  {/* 4. Commodity (MCX) */}
                  {(selectedSegment === 'ALL' || selectedSegment === 'COMMODITY') && groupedCommodityAlerts.length > 0 && (
                    <div className="space-y-3">
                      <div className="flex items-center justify-between pb-2 border-b border-amber-500/40">
                        <div className="flex items-center gap-2">
                          <span className="text-base">🌙</span>
                          <h2 className="text-xs font-black uppercase tracking-wider text-amber-400">
                            Commodity (MCX) — Crude Oil · Gold · Silver · Metals ({groupedCommodityAlerts.length})
                          </h2>
                        </div>
                        <span className="text-[10px] font-mono text-muted">09:00–23:30 IST · Prompt Expiry · VWAP</span>
                      </div>
                      {renderAlertList(groupedCommodityAlerts)}
                    </div>
                  )}

                  {/* 5. Currency Derivatives (CDS) */}
                  {(selectedSegment === 'ALL' || selectedSegment === 'CURRENCY') && groupedCurrencyAlerts.length > 0 && (
                    <div className="space-y-3">
                      <div className="flex items-center justify-between pb-2 border-b border-cyan-500/40">
                        <div className="flex items-center gap-2">
                          <span className="text-base">💱</span>
                          <h2 className="text-xs font-black uppercase tracking-wider text-cyan-400">
                            Currency Derivatives (CDS) — USDINR · EURINR ({groupedCurrencyAlerts.length})
                          </h2>
                        </div>
                        <span className="text-[10px] font-mono text-muted">NSE CDS Segment · INR Pairs</span>
                      </div>
                      {renderAlertList(groupedCurrencyAlerts)}
                    </div>
                  )}

                  {/* 6. Crypto 24x7 (Binance & Deribit) */}
                  {(selectedSegment === 'ALL' || selectedSegment === 'CRYPTO') && groupedCryptoAlerts.length > 0 && (
                    <div className="space-y-3">
                      <div className="flex items-center justify-between pb-2 border-b border-amber-500/40">
                        <div className="flex items-center gap-2">
                          <span className="text-base">🪙</span>
                          <h2 className="text-xs font-black uppercase tracking-wider text-amber-400">
                            Crypto 24x7 — BTC · ETH · SOL · Derivatives ({groupedCryptoAlerts.length})
                          </h2>
                        </div>
                        <span className="text-[10px] font-mono text-muted">24/7/365 · Binance Futures · Deribit Surface</span>
                      </div>
                      {renderAlertList(groupedCryptoAlerts)}
                    </div>
                  )}

                  {/* Segment-specific empty state */}
                  {selectedSegment !== 'ALL' && filteredAutoAlerts.length === 0 && (
                    <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                      No {selectedSegment === 'COMMODITY' ? 'MCX Commodity' : selectedSegment === 'CURRENCY' ? 'Currency (CDS)' : selectedSegment === 'CRYPTO' ? 'Crypto 24x7' : selectedSegment === 'FNO' ? 'F&O' : 'Cash Equity'} alerts matching current filters
                    </div>
                  )}
                </div>

                {/* Institutional Trade Inspector: Right column (58% width, sticky) */}
                <div className="w-full lg:w-[58%] sticky top-2 min-w-0">
                  {activeSelectedAlert ? (
                    <InstitutionalTradeInspector
                      alert={activeSelectedAlert}
                      onAnalyze={handleAnalyze}
                      onInspectOptions={handleInspectOptions}
                      onOpenTicket={handleOpenTicket}
                      onArchiveToggle={handleArchiveToggle}
                      onClearLockout={handleClearLockout}
                      onSendTelegram={handleOpenTelegramModal}
                      onDismiss={handleDismissAlert}
                      archiving={archiving}
                      historyAttempts={activeSelectedHistory}
                    />
                  ) : (
                    <div className="p-8 text-center rounded-2xl bg-panel border border-border space-y-2">
                      <div className="text-2xl">🔍</div>
                      <div className="text-xs font-bold text-text">Select an alert from the rail to inspect</div>
                      <p className="text-[11px] text-muted">
                        Use <kbd className="px-1.5 py-0.5 rounded bg-surface border border-border text-[10px] font-mono">J</kbd> / <kbd className="px-1.5 py-0.5 rounded bg-surface border border-border text-[10px] font-mono">K</kbd> to navigate, or click any card.
                      </p>
                    </div>
                  )}
                </div>
              </div>
            ) : (
              /* Expanded & Compact modes (single-column full width) */
              <div className="space-y-6">
                {/* 1. Index Derivatives (NIFTY, BANKNIFTY, SENSEX) */}
                {(selectedSegment === 'ALL' ? groupedFnoIndexAlerts.length > 0 : (selectedSegment === 'FNO_INDEX' || selectedSegment === 'FNO')) && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between pb-2 border-b border-indigo-500/40">
                      <div className="flex items-center gap-2">
                        <span className="text-base">⚡</span>
                        <h2 className="text-xs font-black uppercase tracking-wider text-indigo-300">
                          Institutional Index Derivatives (NIFTY, BANKNIFTY, SENSEX) ({groupedFnoIndexAlerts.length})
                        </h2>
                      </div>
                      <span className="text-[10px] font-mono text-muted">
                        {selectedSegment === 'FNO_INDEX' ? 'Filtered to Index Derivatives Only' : 'Gamma Blasts · Index Options · 0DTE Scalps · Hedged Spreads'}
                      </span>
                    </div>
                    {groupedFnoIndexAlerts.length === 0 ? (
                      <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                        No active Index F&O alerts matching current filters
                      </div>
                    ) : (
                      renderAlertList(groupedFnoIndexAlerts)
                    )}
                  </div>
                )}

                {/* 2. Stock Derivatives (Single-Stock Options & Hedged Spreads) */}
                {(selectedSegment === 'ALL' ? groupedFnoStockAlerts.length > 0 : (selectedSegment === 'FNO_STOCK' || selectedSegment === 'FNO')) && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between pb-2 border-b border-purple-500/40">
                      <div className="flex items-center gap-2">
                        <span className="text-base">🎯</span>
                        <h2 className="text-xs font-black uppercase tracking-wider text-purple-300">
                          Institutional Stock Derivatives (Single-Stock Options & Hedged Spreads) ({groupedFnoStockAlerts.length})
                        </h2>
                      </div>
                      <span className="text-[10px] font-mono text-muted">
                        {selectedSegment === 'FNO_STOCK' ? 'Filtered to Stock Derivatives Only' : 'High RVOL Momentum · Single-Stock Options · Hedged Spreads'}
                      </span>
                    </div>
                    {groupedFnoStockAlerts.length === 0 ? (
                      <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                        No active Stock F&O alerts matching current filters
                      </div>
                    ) : (
                      renderAlertList(groupedFnoStockAlerts)
                    )}
                  </div>
                )}

                {/* 3. Cash Equity Breakouts & Squeezes */}
                {(selectedSegment === 'ALL' ? groupedEquityAlerts.length > 0 : selectedSegment === 'EQUITY') && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between pb-2 border-b border-emerald-500/40">
                      <div className="flex items-center gap-2">
                        <span className="text-base">🏢</span>
                        <h2 className="text-xs font-black uppercase tracking-wider text-emerald-400">
                          Institutional Cash Equity Breakouts & Squeezes ({groupedEquityAlerts.length})
                        </h2>
                      </div>
                      <span className="text-[10px] font-mono text-muted">
                        {selectedSegment === 'EQUITY' ? 'Filtered to Cash Equity Only' : 'VCP · Minervini · SMC · Delivery'}
                      </span>
                    </div>
                    {groupedEquityAlerts.length === 0 ? (
                      <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                        No active Cash Equity alerts matching current filters
                      </div>
                    ) : (
                      renderAlertList(groupedEquityAlerts)
                    )}
                  </div>
                )}

                {/* 4. Commodity (MCX) */}
                {(selectedSegment === 'ALL' || selectedSegment === 'COMMODITY') && groupedCommodityAlerts.length > 0 && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between pb-2 border-b border-amber-500/40">
                      <div className="flex items-center gap-2">
                        <span className="text-base">🌙</span>
                        <h2 className="text-xs font-black uppercase tracking-wider text-amber-400">
                          Commodity (MCX) — Crude Oil · Gold · Silver · Metals ({groupedCommodityAlerts.length})
                        </h2>
                      </div>
                      <span className="text-[10px] font-mono text-muted">09:00–23:30 IST · Prompt Expiry · VWAP</span>
                    </div>
                    {renderAlertList(groupedCommodityAlerts)}
                  </div>
                )}

                {/* 5. Currency Derivatives (CDS) */}
                {(selectedSegment === 'ALL' || selectedSegment === 'CURRENCY') && groupedCurrencyAlerts.length > 0 && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between pb-2 border-b border-cyan-500/40">
                      <div className="flex items-center gap-2">
                        <span className="text-base">💱</span>
                        <h2 className="text-xs font-black uppercase tracking-wider text-cyan-400">
                          Currency Derivatives (CDS) — USDINR · EURINR ({groupedCurrencyAlerts.length})
                        </h2>
                      </div>
                      <span className="text-[10px] font-mono text-muted">NSE CDS Segment · INR Pairs</span>
                    </div>
                    {renderAlertList(groupedCurrencyAlerts)}
                  </div>
                )}

                {/* 6. Crypto 24x7 (Binance & Deribit) */}
                {(selectedSegment === 'ALL' || selectedSegment === 'CRYPTO') && groupedCryptoAlerts.length > 0 && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between pb-2 border-b border-amber-500/40">
                      <div className="flex items-center gap-2">
                        <span className="text-base">🪙</span>
                        <h2 className="text-xs font-black uppercase tracking-wider text-amber-400">
                          Crypto 24x7 — BTC · ETH · SOL · Derivatives ({groupedCryptoAlerts.length})
                        </h2>
                      </div>
                      <span className="text-[10px] font-mono text-muted">24/7/365 · Binance Futures · Deribit Surface</span>
                    </div>
                    {renderAlertList(groupedCryptoAlerts)}
                  </div>
                )}

                {/* Segment-specific empty state */}
                {selectedSegment !== 'ALL' && filteredAutoAlerts.length === 0 && (
                  <div className="p-6 text-center text-xs text-muted border border-border/50 rounded-xl bg-surface/50">
                    No {selectedSegment === 'COMMODITY' ? 'MCX Commodity' : selectedSegment === 'CURRENCY' ? 'Currency (CDS)' : selectedSegment === 'CRYPTO' ? 'Crypto 24x7' : selectedSegment === 'FNO' ? 'F&O' : 'Cash Equity'} alerts matching current filters
                  </div>
                )}
              </div>
            )
          )}
        </div>
      )}

      {/* ── TAB 2: Manual Price Alerts ──────────────────────────────── */}
      {activeTab === 'manual' && (
        <div className="space-y-3">
          <div className="flex items-center justify-between">
            <p className="text-xs text-muted">
              {alerts.length} user-defined price alert{alerts.length === 1 ? '' : 's'} · monitored continuously
            </p>
            <button onClick={() => setShowCreate((v) => !v)} className="btn btn-sm btn-gold">
              + New Alert
            </button>
          </div>

          {showCreate && (
            <CreateAlertPanel onClose={() => setShowCreate(false)} onCreate={createAlert} creating={creating} />
          )}

          {loading ? (
            <UnavailableState title="Loading alerts" reason="Checking your active alerts." size="md" />
          ) : error ? (
            <UnavailableState title="Alerts unavailable" reason={error} onRetry={loadAlerts} size="md" />
          ) : alerts.length === 0 ? (
            <UnavailableState
              title="No active price alerts"
              reason="Create a price alert to monitor a level from your connected market-data feed."
              size="lg"
            />
          ) : (
            <div className="space-y-2">
              {alerts.map((alert) => (
                <ManualAlertCard
                  key={alert.id || alert.alert_id || alert.symbol}
                  alert={alert}
                  onRemove={removeAlert}
                  onAnalyze={handleAnalyze}
                  removing={removing === alert.id}
                />
              ))}
            </div>
          )}
        </div>
      )}

      {/* ── TAB 3: Daily Movers Autopsy & Precursor Radar ───────────── */}
      {activeTab === 'movers' && (
        <MoversAutopsyPanel onOpenOrderTicket={onOpenOrderTicket} />
      )}
    </div>

    {/* ── Telegram Preflight Modal (portal-style, rendered outside scroll container) ── */}
    <TelegramPreflightModal
      alert={telegramAlert}
      onConfirm={handleConfirmTelegram}
      onCancel={handleCloseTelegramModal}
      sending={telegramSending}
      sentOk={telegramSentOk}
      sentError={telegramSentError}
      callRef={callRef}
    />

    {/* ── Alert Routing Modal ── */}
    <AlertRoutingModal
      isOpen={showRoutingModal}
      onClose={() => setShowRoutingModal(false)}
      onSaveSuccess={handleSaveRoutingSuccess}
    />
  </>
  )
}

// Wrap the default export in the LiveSpotsProvider so all cards have context access
const AlertsViewWithLiveSpots = function AlertsViewWithLiveSpots(props) {
  return (
    <LiveSpotsProvider>
      <AlertsViewInner {...props} />
    </LiveSpotsProvider>
  )
}
export default AlertsViewWithLiveSpots
