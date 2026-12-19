import { useEffect, useState, useCallback, useRef, lazy, Suspense } from 'react'
import { DEFAULT_SIDECAR_PORT, useChatStore, getBaseUrl } from './store/chatStore'
import { useSSEStream } from './hooks/useSSEStream'
import { useMarketClock } from './hooks/useMarketClock'
import ActivityBar from './components/Shell/ActivityBar'
import ContextBar, { MarketClock, HorizonSwitcher } from './components/Shell/ContextBar'
import Sidebar from './components/Sidebar'
import ChatArea from './components/Chat/ChatArea'
import InputBar from './components/Input/InputBar'
import SettingsPanel from './components/Sidebar/SettingsPanel'
import SetupScreen from './components/SetupScreen'
import ActivityHUD from './components/Common/ActivityHUD'
import ModeBanner from './components/Common/ModeBanner'
import LiveTickerRibbon from './components/Common/LiveTickerRibbon'
import ToastContainer from './components/Toast/ToastContainer'
import HotkeyPanel from './components/UI/HotkeyPanel'
import ErrorBoundary from './components/ErrorBoundary'
import { useToastStore } from './hooks/useToast'
import NotificationBell from './components/Notifications/NotificationBell'
import NotificationDetailModal from './components/Notifications/NotificationDetailModal'
import { useNotificationStore } from './store/notificationStore'
import SystemHealthPill from './components/Common/SystemHealthPill'
import OpsDrawer from './components/Common/OpsDrawer'
import BrokerPanel from './components/Sidebar/BrokerPanel'
import { createVisibilityInterval } from './utils/visibilityPoll'
import { isMultiplexWebSocketSupported, subscribeMultiplexChannel } from './utils/multiplexStream'
import { syncTradingHolidaysFromBackend } from './components/Views/alerts/alertHorizon'

// ── Lazy-loaded Workspace Views (Code-Split Chunks) ─────────────────────────
const TerminalView = lazy(() => import('./components/Views/TerminalView'))
const ChartStudioView = lazy(() => import('./components/Views/ChartStudioView'))
const InflectionScannerView = lazy(() => import('./components/Views/InflectionScannerView'))
const LiveRadarView = lazy(() => import('./components/Views/LiveRadarView'))
const DebateArenaView = lazy(() => import('./components/Views/DebateArenaView'))
const OptionsDeskView = lazy(() => import('./components/Views/OptionsDeskView'))
const OverviewView = lazy(() => import('./components/Views/OverviewView'))
const PortfolioView = lazy(() => import('./components/Views/PortfolioView'))
const JournalView = lazy(() => import('./components/Views/JournalView'))
const AlertsView = lazy(() => import('./components/Views/AlertsView'))
const BacktestStudioView = lazy(() => import('./components/Views/BacktestStudioView'))
const OpsDeckView = lazy(() => import('./components/Views/OpsDeckView'))
const OnboardingWizard = lazy(() => import('./components/Onboarding/OnboardingWizard'))


// ── Lazy-loaded Heavyweight Modals (Loaded on Demand) ────────────────────────
const CommandPalette = lazy(() => import('./components/Modals/CommandPalette'))
const OrderTicketModal = lazy(() => import('./components/Modals/OrderTicketModal'))
const TopOpportunitiesModal = lazy(() => import('./components/Modals/TopOpportunitiesModal'))
const SectorDrilldownModal = lazy(() => import('./components/Modals/SectorDrilldownModal'))
const MetricExplainerModal = lazy(() => import('./components/Modals/MetricExplainerModal'))

/* ── View Loading Skeleton ─────────────────────────────────────────────────── */
function ViewLoader({ label = 'Loading Workspace...' }) {
  return (
    <div
      className="flex flex-col items-center justify-center flex-1 h-full p-8 text-center"
      style={{ background: 'var(--color-surface)' }}
    >
      <div
        className="w-7 h-7 rounded-full border-2 border-t-transparent animate-spin mb-3"
        style={{ borderColor: 'var(--color-gold)', borderTopColor: 'transparent' }}
      />
      <span
        className="text-[11px] font-semibold tracking-wider font-mono uppercase"
        style={{ color: 'var(--color-muted)' }}
      >
        {label}
      </span>
    </div>
  )
}

/* ── Theme hook ─────────────────────────────────────────────────────────── */
function useTheme() {
  const [theme, setThemeState] = useState(() => {
    try { return localStorage.getItem('vt-theme') || 'dark' } catch { return 'dark' }
  })

  useEffect(() => {
    const root = document.documentElement
    root.classList.remove('dark', 'light')
    root.classList.add(theme === 'light' ? 'light' : 'dark')
    try { localStorage.setItem('vt-theme', theme) } catch {}
  }, [theme])

  const toggle = useCallback(() => setThemeState((t) => (t === 'light' ? 'dark' : 'light')), [])
  return { theme, toggle }
}

/* ── Web Audio Chime (Institutional 2-tone chime) ────────────────────────── */
let _sharedAudioCtx = null
function playAlertChime() {
  try {
    const AudioContextCtor = window.AudioContext || window.webkitAudioContext
    if (!AudioContextCtor) return
    if (!_sharedAudioCtx || _sharedAudioCtx.state === 'closed') {
      _sharedAudioCtx = new AudioContextCtor()
    }
    const ctx = _sharedAudioCtx
    if (ctx.state === 'suspended' && ctx.resume) ctx.resume().catch(() => {})
    const osc = ctx.createOscillator()
    const gain = ctx.createGain()
    osc.type = 'sine'
    osc.frequency.setValueAtTime(587.33, ctx.currentTime) // D5
    osc.frequency.exponentialRampToValueAtTime(880, ctx.currentTime + 0.15) // A5
    gain.gain.setValueAtTime(0.12, ctx.currentTime)
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35)
    osc.connect(gain)
    gain.connect(ctx.destination)
    osc.start()
    osc.stop(ctx.currentTime + 0.35)
  } catch (_) {}
}

/* ── Main App ───────────────────────────────────────────────────────────── */
export default function App() {
  const setPort = useChatStore((s) => s.setPort)
  const setSidecarError = useChatStore((s) => s.setSidecarError)
  const setBrokerStatuses = useChatStore((s) => s.setBrokerStatuses)
  const activeView = useChatStore((s) => s.activeView)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const createSession = useChatStore((s) => s.createSession)
  const port = useChatStore((s) => s.port)
  const appMode = useChatStore((s) => s.appMode)
  const modeLoading = useChatStore((s) => s.modeLoading)
  const setAppMode = useChatStore((s) => s.setAppMode)
  const setModeLoading = useChatStore((s) => s.setModeLoading)
  const selectedSymbol = useChatStore((s) => s.selectedSymbol)
  const setSelectedSymbol = useChatStore((s) => s.setSelectedSymbol)
  const { theme, toggle: toggleTheme } = useTheme()
  const [pilotSafety, setPilotSafety] = useState(null)
  const unreadAlertCount = useNotificationStore((s) => s.unreadCount)

  // System status SSE URL — connects when port is known
  const systemStreamUrl = port ? `${getBaseUrl(port)}/api/system/stream` : null
  const alertStreamUrl = port ? `${getBaseUrl(port)}/stream/alerts` : null

  // Setup phase state machine — fast path: if terminal was already initialized, skip full boot screen
  const [setupPhase, setSetupPhase] = useState(() => {
    try {
      if (typeof window !== 'undefined' && localStorage.getItem('chanakya_setup_ready') === 'true') {
        return 'ready'
      }
    } catch (_) {}
    return 'initializing'
  })
  const [setupData, setSetupData] = useState(null)

  // Modal state
  const [isCommandPaletteOpen, setIsCommandPaletteOpen] = useState(false)
  const [isOrderTicketOpen, setIsOrderTicketOpen] = useState(false)
  const [orderTicketData, setOrderTicketData] = useState({})
  const [isTopOppsOpen, setIsTopOppsOpen] = useState(false)
  const [sectorDrilldown, setSectorDrilldown] = useState({ isOpen: false, sector: null })
  const [showHotkeyRef, setShowHotkeyRef] = useState(false)
  const [isOpsDrawerOpen, setIsOpsDrawerOpen] = useState(false)
  const [isBrokerPanelOpen, setIsBrokerPanelOpen] = useState(false)

  // Per-view context state (passed to ContextBar and synchronized with global selectedSymbol)
  const [ctxSymbol, setCtxSymbol] = useState(selectedSymbol || 'NIFTY')
  const [ctxTimeframe, setCtxTimeframe] = useState('15m')
  const [ctxLayout, setCtxLayout] = useState('single')

  const handleSymbolChange = (sym) => {
    if (!sym) return
    const clean = String(sym).trim().toUpperCase().replace(/^(NSE:|BSE:|MCX:|CDS:)/i, '')
    setCtxSymbol(clean)
    setSelectedSymbol(clean)
  }

  // ── Event listeners ──────────────────────────────────────────────────────
  useEffect(() => {
    const onOpenSector = (e) => {
      if (e.detail?.sector) setSectorDrilldown({ isOpen: true, sector: e.detail.sector })
    }
    const onOpenTop = () => setIsTopOppsOpen(true)
    const onCloseModals = () => {
      setIsCommandPaletteOpen(false)
      setIsTopOppsOpen(false)
      setSectorDrilldown({ isOpen: false, sector: null })
      setIsOrderTicketOpen(false)
      setIsOpsDrawerOpen(false)
    }

    window.addEventListener('open-sector-drilldown', onOpenSector)
    window.addEventListener('open-top-opportunities', onOpenTop)
    window.addEventListener('close-all-modals', onCloseModals)
    return () => {
      window.removeEventListener('open-sector-drilldown', onOpenSector)
      window.removeEventListener('open-top-opportunities', onOpenTop)
      window.removeEventListener('close-all-modals', onCloseModals)
    }
  }, [])

  // ── Sidecar / web init ───────────────────────────────────────────────────
  useEffect(() => {
    const isWeb = typeof window !== 'undefined' && (window.__CHANAKYA_TRADE_WEB__ || !window.electronAPI)
    if (isWeb) {
      const checkReady = async () => {
        const currentPort = parseInt(window.location.port, 10) === 5173
          ? DEFAULT_SIDECAR_PORT
          : parseInt(window.location.port, 10) || DEFAULT_SIDECAR_PORT
        setPort(currentPort)
        try {
          const res = await fetch(`${getBaseUrl(currentPort)}/api/onboarding/status`, {
            signal: AbortSignal.timeout(2000),
          })
          if (res.ok) {
            const data = await res.json()
            if (data?.onboarding_complete === false) {
              setSetupPhase('onboarding')
              try { localStorage.removeItem('chanakya_setup_ready') } catch (_) {}
            } else {
              setSetupPhase('ready')
              try { localStorage.setItem('chanakya_setup_ready', 'true') } catch (_) {}
            }
          } else {
            setSetupPhase('ready')
          }
        } catch {
          setSetupPhase('ready')
        }
      }
      checkReady()
      return
    }

    const safetyTimer = setTimeout(() => {
      setSetupPhase((prev) => (prev === 'initializing' ? 'ready' : prev))
    }, 600)

    window.electronAPI?.onSetupProgress((data) => {
      setSetupPhase('progress')
      setSetupData(data)
    })
    window.electronAPI?.onSetupPythonMissing((data) => {
      setSetupPhase('python_missing')
      setSetupData(data)
    })

    window.electronAPI?.onSidecarReady(async ({ port: p }) => {
      clearTimeout(safetyTimer)
      setPort(p)
      try {
        const res = await fetch(`${getBaseUrl(p)}/api/onboarding/status`, {
          signal: AbortSignal.timeout(2000),
        })
        const data = await res.json()
        if (data?.onboarding_complete === false) {
          setSetupPhase('onboarding')
          try { localStorage.removeItem('chanakya_setup_ready') } catch (_) {}
        } else {
          setSetupPhase('ready')
          try { localStorage.setItem('chanakya_setup_ready', 'true') } catch (_) {}
        }
      } catch {
        setSetupPhase('ready')
      }
    })

    window.electronAPI?.onSidecarError(({ message, details }) => {
      clearTimeout(safetyTimer)
      setSidecarError(message)
      if (setupPhase !== 'ready') {
        setSetupPhase('error')
        setSetupData({ message, details })
      }
    })

    window.electronAPI?.getPort?.()?.then(async (p) => {
      if (p) {
        clearTimeout(safetyTimer)
        setPort(p)
        try {
          const res = await fetch(`${getBaseUrl(p)}/api/onboarding/status`, {
            signal: AbortSignal.timeout(2000),
          })
          const data = await res.json()
          if (data?.onboarding_complete === false) {
            setSetupPhase('onboarding')
            try { localStorage.removeItem('chanakya_setup_ready') } catch (_) {}
          } else {
            setSetupPhase('ready')
            try { localStorage.setItem('chanakya_setup_ready', 'true') } catch (_) {}
          }
        } catch {
          setSetupPhase('ready')
        }
      }
    })

    return () => clearTimeout(safetyTimer)
  }, []) // eslint-disable-line

  // ── System Status & Incident Stream ─────────────────────────────────────────
  // Handles broker status, mode, pilot safety, circuit breaker trips, and prioritized incidents
  const handleSystemMessage = useCallback((payload) => {
    if (!payload) return

    if (payload.type === 'system_status') {
      if (payload.broker_statuses) setBrokerStatuses(payload.broker_statuses)
      if (payload.mode) setAppMode(payload.mode)
      if (payload.pilot !== undefined) setPilotSafety(payload.pilot)
      if (Array.isArray(payload.trading_holidays)) {
        syncTradingHolidaysFromBackend(payload.trading_holidays)
      }
      return
    }

    if (payload.type === 'alert_scrutiny_update') {
      window.dispatchEvent(new CustomEvent('alert-scrutiny-update', { detail: payload }))
      return
    }

    if (payload.type === 'fyers_circuit_breaker_tripped') {
      window.dispatchEvent(new CustomEvent('fyers-circuit-breaker-tripped', { detail: payload }))
      useToastStore.getState().addToast({
        title: '🚨 Fyers Circuit Breaker Tripped',
        message: `${payload.reason || 'Rate limit / network lockout'}. Cooldown: ${payload.cooldown_seconds || 60}s`,
        type: 'error',
        duration: 8000,
      })
      playAlertChime()
      return
    }

    if (payload.type === 'fyers_circuit_breaker_recovered') {
      window.dispatchEvent(new CustomEvent('fyers-circuit-breaker-recovered', { detail: payload }))
      useToastStore.getState().addToast({
        title: '⚡ Fyers Circuit Breaker Recovered',
        message: 'Fyers API returned to normal CLOSED operating state.',
        type: 'success',
        duration: 5000,
      })
      return
    }

    if (payload.type === 'system_incident') {
      window.dispatchEvent(new CustomEvent('system-incident', { detail: payload }))
      const inc = payload.incident
      if (inc && (inc.priority === 'P0' || inc.priority === 'P1')) {
        useToastStore.getState().addToast({
          title: `${inc.priority === 'P0' ? '🚨 P0 CRITICAL' : '⚠️ P1 HIGH'}: ${inc.component || 'System'}`,
          message: inc.reason || inc.action_taken || 'System anomaly detected',
          type: inc.priority === 'P0' ? 'error' : 'warning',
          duration: 7000,
        })
        if (inc.priority === 'P0') playAlertChime()
      }
      return
    }
  }, [setBrokerStatuses, setAppMode])


  const useWsMultiplex = isMultiplexWebSocketSupported()

  useSSEStream(systemStreamUrl, {
    onMessage: handleSystemMessage,
    onOpen: () => setModeLoading(false),
    enabled: !useWsMultiplex && !!(port || port === 0) && setupPhase === 'ready',
  })

  // Real-time Auto-Alert stream reconnect catch-up
  const alertStreamConnectedOnceRef = useRef(false)
  const handleAlertStreamOpen = useCallback(() => {
    if (alertStreamConnectedOnceRef.current) {
      // Catch up on any alerts, invalidations, or purges missed during SSE disconnect
      useNotificationStore.getState().fetchAlerts(undefined, false)
      window.dispatchEvent(new CustomEvent('auto-alerts-sync', { detail: { reason: 'sse_reconnect' } }))
    }
    alertStreamConnectedOnceRef.current = true
  }, [])

  // ── Real-Time Auto-Alert Stream (Gamma Blasts, Squeezes, Circuits, Targets, Invalidation) ─────────
  const recentAlertsRef = useRef(new Map())
  const lastToastTimeRef = useRef(0)
  const lastChimeTimeRef = useRef(0)

  const handleAlertMessage = useCallback((rawPayload) => {
    if (!rawPayload) return

    // 0. Handle market regime shift events (broadcast over alert channel)
    const evtType = String(rawPayload.type || rawPayload.event_type || '').toLowerCase()
    if (evtType === 'regime_shift') {
      window.dispatchEvent(new CustomEvent('market-regime-shift', { detail: rawPayload }))
      return
    }

    if (rawPayload.type === 'auto_alerts_sync') {
      useNotificationStore.getState().fetchAlerts(undefined, false)
      window.dispatchEvent(new CustomEvent('auto-alerts-sync', { detail: rawPayload }))
      return
    }

    if (rawPayload.type === 'auto_alerts_cleared') {
      if (rawPayload.mode === 'TEST_ONLY') {
        useNotificationStore.getState().purgeTestAlerts()
      } else {
        useNotificationStore.getState().clearAll()
      }
      window.dispatchEvent(new CustomEvent('auto-alerts-cleared', { detail: rawPayload }))
      return
    }

    if (rawPayload.type === 'auto_alert_archived') {
      const { alert_id, is_archived } = rawPayload
      if (alert_id) {
        useNotificationStore.getState().updateAlertArchived?.(alert_id, is_archived)
        window.dispatchEvent(new CustomEvent('auto-alert-archived', { detail: rawPayload }))
      }
      return
    }

    if (rawPayload.type === 'auto_alerts_bulk_archived') {
      useNotificationStore.getState().archiveAllInvalidated?.()
      window.dispatchEvent(new CustomEvent('auto-alerts-bulk-archived', { detail: rawPayload }))
      return
    }

    // Defensive unwrapping: support root-level, nested .alert, or nested .data payloads
    const payload = (rawPayload && typeof rawPayload === 'object' && (rawPayload.alert || rawPayload.data))
      ? { ...(rawPayload.alert || rawPayload.data), ...rawPayload }
      : rawPayload

    const sym = String(payload.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
    // Strict invariant: Ignore incomplete or corrupt alert packets missing a verifiable symbol
    if (!sym || sym === 'UNKNOWN' || sym === '—') return

    // Always record into persistent notification store (glanceable feed & history)
    useNotificationStore.getState().addNotification(payload)

    // Keep Bell unread count at 0 if user is actively inspecting Alerts Manager
    if (activeView === 'alerts') {
      const aid = payload.id || payload.alert_id || payload.alert?.alert_id || payload.data?.alert_id
      if (aid) useNotificationStore.getState().markAsRead(aid)
    }

    // Notify Alerts Manager and other active screens that an alert arrived
    window.dispatchEvent(new CustomEvent('new-market-alert', { detail: payload }))

    // Respect preferences: if UI alerts disabled for this alert/segment, suppress toast & sound
    if (payload.ui_allowed === false) return

    // If user is currently looking at the Alerts Manager screen, don't double-clutter with popup toasts
    if (activeView === 'alerts') return

    const isTest = payload.environment === 'TEST' || payload.is_live === false
    const isInvalidated = payload.is_invalidated === true || payload.stage === 'INVALIDATED'
    const isTarget = payload.is_target === true || payload.stage === 'T1_ACHIEVED' || payload.stage === 'TARGET_ACHIEVED' || payload.target_achieved === true
    const isTrail = payload.is_trail === true || payload.stage === 'TRAILING_UPDATE'
    const isOffMarket = payload.environment === 'EOD_SCAN' || payload.environment === 'OFF-MARKET' || (payload.environment !== 'LIVE' && payload.market_status === 'SESSION_CLOSED')
    const envBadge = isTest ? '🧪 [TEST]' : (isOffMarket ? '🌙 [OFF-MARKET/EOD]' : '🟢 [REAL/LIVE]')

    const now = Date.now()

    // Deduplication / Anti-flood:
    // If the exact same alert or symbol+stage was toasted within the last 45 seconds, suppress duplicate popup
    const alertKey = `${payload.alert_id || payload.symbol}_${payload.stage || payload.alert_type}`
    const lastSeen = recentAlertsRef.current.get(alertKey) || 0
    if (now - lastSeen < 45000) {
      return
    }
    recentAlertsRef.current.set(alertKey, now)

    // Garbage-collect old keys to prevent memory leak
    if (recentAlertsRef.current.size > 150) {
      for (const [k, v] of recentAlertsRef.current.entries()) {
        if (now - v > 60000) recentAlertsRef.current.delete(k)
      }
    }

    // Burst rate limiter: enforce at least 2.5s between toast popups (critical invalidations bypass)
    if (!isInvalidated && now - lastToastTimeRef.current < 2500) {
      return
    }
    lastToastTimeRef.current = now

    // Chime rate limiter: max 1 sound chime every 8 seconds, ONLY if sound channel is explicitly enabled
    if (payload.sound_allowed === true && now - lastChimeTimeRef.current > 8000) {
      playAlertChime()
      lastChimeTimeRef.current = now
    }

    let headline = payload.headline || `${payload.symbol} ${payload.alert_type || 'Alert'}`
    if (!headline.includes('[TEST]') && !headline.includes('[REAL/LIVE]')) {
      if (isInvalidated) {
        headline = `⚠️ ${envBadge} VIEW INVALIDATED: ${payload.symbol}`
      } else if (isTarget) {
        headline = `🎯 ${envBadge} TARGET ACHIEVED: ${payload.symbol}`
      } else if (isTrail) {
        headline = `📈 ${envBadge} TRAILING STOP: ${payload.symbol}`
      } else {
        headline = `${envBadge} ${headline}`
      }
    }

    const decision = payload.trailing_decision ? `⚡ ${payload.trailing_decision}: ` : ''
    const summary = payload.invalidation_reason || payload.trailing_rationale || payload.summary || payload.description || payload.message || ''
    const isGamma = payload.alert_type === 'GAMMA_BLAST'
    const isCircuit = payload.alert_type === 'CIRCUIT_WARNING'

    const rawTime = payload.timestamp || payload.invalidated_at || payload.triggered_at || payload.created_at || ''
    let timeStr = ''
    if (rawTime) {
      timeStr = rawTime.includes(' ') ? rawTime.split(' ').slice(-2).join(' ') : rawTime
    } else {
      timeStr = new Date().toLocaleTimeString('en-IN', { hour12: false }) + ' IST'
    }

    useToastStore.getState().addToast({
      type: isInvalidated ? 'error' : isTarget ? 'trade' : isTrail ? 'info' : isGamma ? 'trade' : isCircuit ? 'warning' : 'info',
      title: headline,
      message: `${decision}${summary}`,
      timestamp: timeStr,
      duration: isInvalidated ? 5500 : (isTarget ? 4800 : 3800),
      alert: payload,
      maxQueue: 2,
    })
  }, [activeView])

  const handleSystemMsgRef = useRef(handleSystemMessage)
  const handleAlertMsgRef = useRef(handleAlertMessage)
  const handleAlertOpenRef = useRef(handleAlertStreamOpen)
  handleSystemMsgRef.current = handleSystemMessage
  handleAlertMsgRef.current = handleAlertMessage
  handleAlertOpenRef.current = handleAlertStreamOpen

  useEffect(() => {
    if (!useWsMultiplex || (!(port || port === 0)) || setupPhase !== 'ready') return
    const unsubSys = subscribeMultiplexChannel('system', port, {
      onOpen: () => setModeLoading(false),
      onMessage: (payload) => handleSystemMsgRef.current?.(payload),
    })
    const unsubAlerts = subscribeMultiplexChannel('alerts', port, {
      onOpen: () => handleAlertOpenRef.current?.(),
      onMessage: (payload) => handleAlertMsgRef.current?.(payload),
    })
    return () => {
      unsubSys()
      unsubAlerts()
    }
  }, [useWsMultiplex, port, setupPhase]) // eslint-disable-line

  useSSEStream(alertStreamUrl, {
    onMessage: handleAlertMessage,
    onOpen: handleAlertStreamOpen,
    enabled: !useWsMultiplex && !!(port || port === 0) && setupPhase === 'ready',
  })

  // Clear unread count when user views the alerts manager
  useEffect(() => {
    if (activeView === 'alerts') {
      useNotificationStore.getState().markAllAsRead()
    }
  }, [activeView])

  // Fallback REST polling for broker status when SSE is not available
  // (older backend versions without /api/system/stream)
  useEffect(() => {
    if (!port && port !== 0) return
    // Initial fetch to ensure broker status is populated immediately
    const fetchStatus = () =>
      fetch(`${getBaseUrl(port)}/api/status`)
        .then((r) => r.json())
        .then(setBrokerStatuses)
        .catch(() => {})
    fetchStatus()
    // Keep slower 30s fallback poll (pauses when hidden) — SSE is primary
    return createVisibilityInterval(fetchStatus, 30000)
  }, [port])

  // ── Initial mode fetch as fast-path before SSE delivers snapshot ────────────
  useEffect(() => {
    if (!port && port !== 0) return
    const fetchMode = async () => {
      setModeLoading(true)
      try {
        const res = await fetch(`${getBaseUrl(port)}/api/mode`)
        if (res.ok) {
          const data = await res.json()
          setAppMode(data.mode || 'UNKNOWN')
        } else {
          setAppMode('UNKNOWN')
        }
      } catch {
        setAppMode('UNKNOWN')
      } finally {
        setModeLoading(false)
      }
    }
    fetchMode()
  }, [port]) // eslint-disable-line

  // ── Pilot guardrail visibility ────────────────────────────────────────────
  useEffect(() => {
    if (!port && port !== 0) return
    const fetchPilotSafety = () =>
      fetch(`${getBaseUrl(port)}/api/pilot/status`)
        .then((res) => (res.ok ? res.json() : null))
        .then(setPilotSafety)
        .catch(() => setPilotSafety(null))
    fetchPilotSafety()
    return createVisibilityInterval(fetchPilotSafety, 15000)
  }, [port])

  const handleOpenOrderTicket = useCallback((ticketData) => {
    if (ticketData) {
      setOrderTicketData(ticketData)
    }
    setIsOrderTicketOpen(true)
  }, [])

  // ── Global keybindings ───────────────────────────────────────────────────
  useEffect(() => {
    function onKeyDown(e) {
      const isInput = ['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName) || document.activeElement?.isContentEditable

      // ? → hotkey reference
      if (e.key === '?' && !isInput) {
        e.preventDefault()
        setShowHotkeyRef((v) => !v)
        return
      }

      // Institutional trader shortcuts: Shift+B / Shift+S (stage BUY / SELL order ticket for active symbol)
      if (!isInput && !e.metaKey && !e.ctrlKey) {
        if (e.shiftKey && (e.key === 'B' || e.key === 'b')) {
          e.preventDefault()
          handleOpenOrderTicket({ symbol: ctxSymbol || 'NIFTY', side: 'BUY' })
          return
        }
        if (e.shiftKey && (e.key === 'S' || e.key === 's')) {
          e.preventDefault()
          handleOpenOrderTicket({ symbol: ctxSymbol || 'NIFTY', side: 'SELL' })
          return
        }
      }

      if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === 'l') {
        e.preventDefault()
        setActiveView('live_radar')
        return
      }

      if (e.metaKey || e.ctrlKey) {
        const handlers = {
          '1': () => setActiveView('terminal'),
          '0': () => setActiveView('scanner'),
          '2': () => setActiveView('debate'),
          '3': () => setActiveView('options'),
          '4': () => setActiveView('copilot'),
          '5': () => setActiveView('overview'),
          '6': () => setActiveView('portfolio'),
          '7': () => setActiveView('alerts'),
          '8': () => setActiveView('journal'),
          '9': () => setActiveView('backtest'),
          'b': () => setActiveView('backtest'),
          'n': () => createSession(),
          'k': () => setIsCommandPaletteOpen((v) => !v),
          'o': () => setIsTopOppsOpen((v) => !v),
          't': () => setIsOrderTicketOpen((v) => !v),
          'm': () => setActiveView('ops'),
        }

        const key = e.key.toLowerCase()
        if (handlers[key]) {
          e.preventDefault()
          handlers[key]()
        }
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [createSession, setActiveView, handleOpenOrderTicket, ctxSymbol])

  // Global listener for opening order ticket from toasts or external triggers
  useEffect(() => {
    const handleCustomTicket = (e) => {
      if (e.detail) {
        handleOpenOrderTicket(e.detail)
      } else {
        handleOpenOrderTicket()
      }
    }
    window.addEventListener('open-order-ticket', handleCustomTicket)
    return () => window.removeEventListener('open-order-ticket', handleCustomTicket)
  }, [handleOpenOrderTicket])

  // ── Phase gates ──────────────────────────────────────────────────────────
  if (setupPhase === 'onboarding') {
    return (
      <Suspense fallback={<ViewLoader label="Loading Setup..." />}>
        <OnboardingWizard
          port={port}
          onComplete={() => {
            try { localStorage.setItem('chanakya_setup_ready', 'true') } catch (_) {}
            setSetupPhase('ready')
          }}
        />
      </Suspense>
    )
  }
  if (setupPhase !== 'ready') {
    return <SetupScreen phase={setupPhase} data={setupData} />
  }

  const isCopilot = activeView === 'copilot'
  const showContextBar = ['terminal', 'debate', 'options'].includes(activeView)

  return (
    <div className="flex flex-col h-full" style={{ background: 'var(--color-surface)' }}>

      {/* ── P0-A: Persistent Mode Banner ───────────────────────────── */}
      <ModeBanner mode={appMode} loading={modeLoading} pilotSafety={pilotSafety?.profile} />

      {/* ── Tier 1: Top Navigation Bar ──────────────────────────────────── */}
      <div
        className="drag relative z-40 flex items-center justify-between flex-shrink-0 px-3 gap-2 border-b"
        style={{
          height: '42px',
          background: 'var(--color-panel)',
          borderColor: 'var(--color-border)',
          backdropFilter: 'blur(12px)',
        }}
      >
        {/* Brand */}
        <div className="flex items-center gap-2 flex-shrink-0">
          <span
            className="text-base font-black font-ui hidden sm:inline"
            style={{ color: 'var(--color-text-dim)', letterSpacing: '0.02em' }}
          >
            ChanakyaTrade
          </span>
        </div>

        {/* Center: Workspace tabs */}
        <div
          className="no-drag flex items-center p-1 rounded-xl gap-0.5 text-xs"
          style={{ background: 'var(--color-elevated)', border: '1px solid var(--color-border)' }}
        >
          <WorkspaceTab id="terminal"   icon="📊" label="Terminal"   active={activeView === 'terminal'}   color="gold"     onClick={() => document.startViewTransition?.(() => setActiveView('terminal'))   ?? setActiveView('terminal')} shortcut="^1" />
          <WorkspaceTab id="charts"     icon="📈" label="Charts"     active={activeView === 'charts'}     color="cyan"     onClick={() => document.startViewTransition?.(() => setActiveView('charts'))     ?? setActiveView('charts')} shortcut="^C" />
          <WorkspaceTab id="live_radar" icon="🌊" label="Live Radar" active={activeView === 'live_radar'} color="cyan"     onClick={() => document.startViewTransition?.(() => setActiveView('live_radar')) ?? setActiveView('live_radar')} shortcut="^⇧L" />
          <WorkspaceTab id="scanner"    icon="🎯" label="Inflection" active={activeView === 'scanner'}    color="amber"    onClick={() => document.startViewTransition?.(() => setActiveView('scanner'))    ?? setActiveView('scanner')} shortcut="^0" />
          <WorkspaceTab id="debate"     icon="⚔️" label="Debate"     active={activeView === 'debate'}     color="emerald"  onClick={() => document.startViewTransition?.(() => setActiveView('debate'))     ?? setActiveView('debate')} shortcut="^2" />
          <WorkspaceTab id="options"    icon="⚡" label="Options"    active={activeView === 'options'}    color="violet"   onClick={() => document.startViewTransition?.(() => setActiveView('options'))    ?? setActiveView('options')} shortcut="^3" />
          <WorkspaceTab id="copilot"    icon="💬" label="Copilot"    active={activeView === 'copilot'}    color="sapphire" onClick={() => document.startViewTransition?.(() => setActiveView('copilot'))    ?? setActiveView('copilot')} shortcut="^4" />
        </div>

        {/* Right: Status cluster */}
        <div className="no-drag flex items-center gap-1.5">
          <HorizonSwitcher />
          <MarketClock />

          {/* Quick action: Opportunities Radar */}
          <button
            type="button"
            onClick={() => setIsTopOppsOpen(true)}
            className="hidden sm:flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-bold transition-all cursor-pointer"
            style={{
              background: 'rgba(245,166,35,0.12)',
              border: '1px solid rgba(245,166,35,0.35)',
              color: 'var(--color-gold)',
            }}
            title="Opportunity Radar (Ctrl+O)"
          >
            🎯 <span className="hidden md:inline">Radar</span>
          </button>

          {/* Quick action: Order */}
          <button
            type="button"
            onClick={() => handleOpenOrderTicket()}
            className="hidden sm:flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-bold transition-all cursor-pointer"
            style={{
              background: 'rgba(0,214,143,0.12)',
              border: '1px solid rgba(0,214,143,0.35)',
              color: 'var(--color-emerald)',
            }}
            title="Order Ticket (Ctrl+T)"
          >
            ⚡ <span className="hidden md:inline">Order</span>
          </button>

          {/* Search */}
          <button
            type="button"
            onClick={() => setIsCommandPaletteOpen(true)}
            className="hidden lg:flex items-center gap-2 px-2.5 py-1.5 rounded-lg text-xs transition-all cursor-pointer"
            style={{
              background: 'var(--color-elevated)',
              border: '1px solid var(--color-border)',
              color: 'var(--color-muted)',
            }}
            title="Command Palette (Ctrl+K)"
          >
            <span>🔍</span>
            <span>Search…</span>
            <kbd
              className="text-[9px] px-1.5 py-0.5 rounded font-mono font-bold"
              style={{ background: 'var(--color-panel)', border: '1px solid var(--color-border)', color: 'var(--color-gold)' }}
            >
              ^K
            </kbd>
          </button>

          {/* Institutional Real-Time Notification Bell */}
          <NotificationBell onOpenOrderTicket={handleOpenOrderTicket} />

          <ThemeToggle theme={theme} toggle={toggleTheme} />
          <BrokerStatusPill onOpenBrokers={() => setIsBrokerPanelOpen(true)} />
          <SystemHealthPill
            onOpenDrawer={() => setIsOpsDrawerOpen((v) => !v)}
            onOpenOpsDeck={() => setActiveView('ops')}
          />
        </div>
      </div>


      {/* ── Tier 2: Persistent Multi-Asset Live Ticker Ribbon ─────────── */}
      <div className="px-2 py-0.5 bg-surface border-b border-border/30 flex-shrink-0 overflow-hidden">
        <LiveTickerRibbon
          selectedSymbol={selectedSymbol || ctxSymbol}
          onSelectSymbol={(sym) => {
            handleSymbolChange(sym)
            if (activeView !== 'terminal' && activeView !== 'charts') {
              setActiveView('terminal')
            }
          }}
        />
      </div>

      {/* ── Tier 3: Context Bar (view-specific) ─────────────────────────── */}
      {showContextBar && (
        <ContextBar
          selectedSymbol={selectedSymbol || ctxSymbol}
          onSymbolChange={handleSymbolChange}
          timeframe={ctxTimeframe}
          onTimeframeChange={setCtxTimeframe}
          layoutMode={ctxLayout}
          onLayoutChange={setCtxLayout}
        />
      )}

      {/* ── Main Content Area ────────────────────────────────────────────── */}
      <div className="flex flex-1 min-h-0 overflow-hidden">

        {/* Left Activity Bar — always present */}
        <ActivityBar alertCount={unreadAlertCount} />

        {/* Copilot Sidebar */}
        {isCopilot && <Sidebar />}

        {/* View Container */}
        <div className="workspace-content flex flex-col flex-1 min-h-0 overflow-hidden">
          <ErrorBoundary key={activeView} title="Workspace View">
            <Suspense fallback={<ViewLoader label={`Loading ${activeView}...`} />}>
              {activeView === 'terminal' && (
                <TerminalView
                  onOpenOrderTicket={handleOpenOrderTicket}
                  externalSymbol={selectedSymbol || ctxSymbol}
                  onSymbolChange={handleSymbolChange}
                  externalTimeframe={ctxTimeframe}
                  onTimeframeChange={setCtxTimeframe}
                  externalLayout={ctxLayout}
                  onLayoutChange={setCtxLayout}
                />
              )}

              {activeView === 'charts' && (
                <ChartStudioView
                  onOpenOrderTicket={handleOpenOrderTicket}
                  initialSymbol={selectedSymbol || ctxSymbol}
                  initialTimeframe={ctxTimeframe}
                />
              )}

              {activeView === 'scanner' && (
                <InflectionScannerView
                  onOpenOrderTicket={handleOpenOrderTicket}
                  onNavigateToTerminal={(sym) => {
                    handleSymbolChange(sym)
                    setActiveView('terminal')
                  }}
                  onNavigateToDebate={(sym) => {
                    setActiveView('debate')
                  }}
                />
              )}

              {activeView === 'live_radar' && (
                <LiveRadarView onOpenOrderTicket={handleOpenOrderTicket} />
              )}

              {activeView === 'debate' && (
                <DebateArenaView
                  onOpenOrderTicket={handleOpenOrderTicket}
                  externalSymbol={selectedSymbol || ctxSymbol}
                  onSymbolChange={handleSymbolChange}
                />
              )}

              {activeView === 'options' && (
                <OptionsDeskView
                  onOpenOrderTicket={handleOpenOrderTicket}
                  selectedSymbol={selectedSymbol || ctxSymbol}
                  onSelectSymbol={handleSymbolChange}
                />
              )}

              {activeView === 'copilot' && (
                <>
                  <ChatArea />
                  <InputBar />
                </>
              )}

              {activeView === 'overview'   && <OverviewView />}
              {activeView === 'portfolio'  && <PortfolioView onOpenOrderTicket={handleOpenOrderTicket} />}
              {activeView === 'journal'    && <JournalView />}
              {activeView === 'alerts'     && <AlertsView onOpenOrderTicket={handleOpenOrderTicket} />}
              {activeView === 'backtest'   && <BacktestStudioView onOpenOrderTicket={handleOpenOrderTicket} />}
              {activeView === 'ops'        && <OpsDeckView onOpenOrderTicket={handleOpenOrderTicket} />}
              {activeView === 'settings'   && <SettingsPanel onClose={() => setActiveView('terminal')} />}
            </Suspense>

          </ErrorBoundary>
        </div>
      </div>

      {/* ── Global Modals (Lazy Loaded on Demand) ────────────────────────── */}
      <Suspense fallback={null}>
        <ErrorBoundary title="Command Palette">
          <CommandPalette
            isOpen={isCommandPaletteOpen}
            onClose={() => setIsCommandPaletteOpen(false)}
            onOpenOrderTicket={(data) => { setIsCommandPaletteOpen(false); handleOpenOrderTicket(data) }}
          />
        </ErrorBoundary>

        <ErrorBoundary title="Order Ticket">
          <OrderTicketModal
            isOpen={isOrderTicketOpen}
            onClose={() => setIsOrderTicketOpen(false)}
            initialData={orderTicketData}
            appMode={appMode}
          />
        </ErrorBoundary>

        <ErrorBoundary title="Opportunities Radar">
          <TopOpportunitiesModal
            isOpen={isTopOppsOpen}
            onClose={() => setIsTopOppsOpen(false)}
            onOpenOrderTicket={handleOpenOrderTicket}
          />
        </ErrorBoundary>

        <ErrorBoundary title="Sector Drilldown">
          <SectorDrilldownModal
            isOpen={sectorDrilldown.isOpen}
            sector={sectorDrilldown.sector}
            onClose={() => setSectorDrilldown({ isOpen: false, sector: null })}
            onOpenOrderTicket={handleOpenOrderTicket}
          />
        </ErrorBoundary>

        <ErrorBoundary title="Metric Explainer">
          <MetricExplainerModal />
        </ErrorBoundary>

        <ErrorBoundary title="Notification Details">
          <NotificationDetailModal onOpenOrderTicket={handleOpenOrderTicket} />
        </ErrorBoundary>
      </Suspense>

      <ErrorBoundary title="Activity Monitor">
        <ActivityHUD />
      </ErrorBoundary>

      {/* ── Hotkey Reference Overlay (premium panel) ─────────────────────── */}
      <HotkeyPanel open={showHotkeyRef} onClose={() => setShowHotkeyRef(false)} />

      {/* ── Operations & Health Triage Drawer ─────────────────────────────── */}
      <OpsDrawer
        isOpen={isOpsDrawerOpen}
        onClose={() => setIsOpsDrawerOpen(false)}
        onOpenOpsDeck={() => {
          setIsOpsDrawerOpen(false)
          setActiveView('ops')
        }}
      />

      {isBrokerPanelOpen && <BrokerPanel onClose={() => setIsBrokerPanelOpen(false)} />}

      {/* ── Toast Notifications ──────────────────────────────────────────── */}
      <ToastContainer />
    </div>

  )
}

/* ── WorkspaceTab ───────────────────────────────────────────────────────── */
function WorkspaceTab({ icon, label, active, color, onClick, shortcut }) {
  const colorMap = {
    gold:     { bg: 'var(--color-gold)',    text: '#000', ring: 'rgba(245,166,35,0.4)' },
    cyan:     { bg: 'var(--color-cyan)',    text: '#000', ring: 'rgba(0,223,224,0.4)' },
    amber:    { bg: 'var(--color-gold)',    text: '#000', ring: 'rgba(245,166,35,0.4)' },
    emerald:  { bg: 'var(--color-emerald)', text: '#000', ring: 'rgba(0,214,143,0.4)' },
    violet:   { bg: 'var(--color-violet)',  text: '#fff', ring: 'rgba(157,125,255,0.4)' },
    sapphire: { bg: 'var(--color-sapphire)',text: '#fff', ring: 'rgba(77,155,255,0.4)' },
  }
  const c = colorMap[color] || colorMap.gold

  return (
    <button
      type="button"
      onClick={onClick}
      className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg font-semibold transition-all cursor-pointer text-xs"
      style={
        active
          ? { background: c.bg, color: c.text, fontWeight: 800, boxShadow: `0 1px 6px ${c.ring}` }
          : { color: 'var(--color-muted)' }
      }
      title={`${label} (${shortcut})`}
      onMouseEnter={(e) => { if (!active) e.currentTarget.style.color = 'var(--color-text)' }}
      onMouseLeave={(e) => { if (!active) e.currentTarget.style.color = 'var(--color-muted)' }}
    >
      <span className="text-sm leading-none">{icon}</span>
      <span className="hidden md:inline text-xs">{label}</span>
    </button>
  )
}

/* ── ThemeToggle ────────────────────────────────────────────────────────── */
function ThemeToggle({ theme, toggle }) {
  const isDark = theme === 'dark'
  return (
    <button
      type="button"
      onClick={toggle}
      className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-medium transition-all cursor-pointer"
      style={{
        background: 'var(--color-elevated)',
        border: '1px solid var(--color-border)',
        color: 'var(--color-muted)',
      }}
      title={`Theme: ${isDark ? 'Dark' : 'Light'} — Click to toggle`}
    >
      <span className="text-sm">{isDark ? '🌙' : '☀️'}</span>
      <span className="hidden sm:inline text-[11px]">{isDark ? 'Dark' : 'Light'}</span>
    </button>
  )
}

/* ── BrokerStatusPill ──────────────────────────────────────────────────── */
function BrokerStatusPill({ onOpenBrokers }) {
  const brokerStatuses = useChatStore((s) => s.brokerStatuses)
  const brokerStatusReady = useChatStore((s) => s.brokerStatusReady)

  const fyers = brokerStatuses?.fyers
  const connectedList = Object.entries(brokerStatuses || {}).filter(([, b]) => b?.authenticated)
  const isFyersLive = !!fyers?.authenticated
  const primaryEntry = isFyersLive
    ? ['fyers', fyers]
    : connectedList[0] || null

  const label = primaryEntry
    ? (primaryEntry[0] === 'fyers' ? 'FYERS' : primaryEntry[0].toUpperCase())
    : (fyers?.configured ? 'FYERS' : (brokerStatusReady ? 'NO BROKER' : 'BROKER…'))

  const isConnected = !!primaryEntry
  const isConfiguredOnly = !isConnected && !!fyers?.configured
  const color = isConnected
    ? 'var(--color-emerald)'
    : isConfiguredOnly
      ? 'var(--color-gold)'
      : 'var(--color-muted)'
  const bg = isConnected
    ? 'rgba(0, 214, 143, 0.12)'
    : isConfiguredOnly
      ? 'rgba(245, 166, 35, 0.14)'
      : 'var(--color-panel)'
  const border = isConnected
    ? 'rgba(0, 214, 143, 0.35)'
    : isConfiguredOnly
      ? 'rgba(245, 166, 35, 0.35)'
      : 'var(--color-border)'

  const title = isConnected
    ? `${label} Connected (${primaryEntry[1]?.role || 'both'}) — Click to manage brokers`
    : isConfiguredOnly
      ? 'Fyers configured but not authenticated — Click to connect'
      : 'No broker connected — Click to connect Fyers or standby broker'

  return (
    <button
      type="button"
      onClick={onOpenBrokers}
      className="flex items-center gap-1.5 px-2 py-1 rounded-lg text-[11px] font-mono font-bold transition-all cursor-pointer border hover:brightness-110"
      style={{ background: bg, borderColor: border, color }}
      title={title}
      data-testid="broker-status-pill"
    >
      <span
        className="w-2 h-2 rounded-full flex-shrink-0"
        style={{
          background: color,
          boxShadow: isConnected ? '0 0 6px rgba(0,214,143,0.7)' : 'none',
        }}
      />
      <span>{label}</span>
    </button>
  )
}

/* ── StatusDot ──────────────────────────────────────────────────────────── */
function StatusDot() {
  const { port, sidecarError } = useChatStore()
  const connected = !!port && !sidecarError

  return (
    <div
      className="flex items-center gap-1.5 px-2 py-1 rounded-lg text-xs font-ui"
      style={{ background: 'var(--color-panel)', border: '1px solid var(--color-border)' }}
      title={sidecarError ? `Error: ${sidecarError}` : connected ? 'API Connected' : 'Connecting…'}
    >
      <span
        className="w-2 h-2 rounded-full transition-all"
        style={{
          background: connected ? 'var(--color-emerald)' : 'var(--color-rose)',
          boxShadow: connected ? '0 0 6px rgba(0,214,143,0.7)' : '0 0 6px rgba(255,79,123,0.5)',
        }}
      />
      <span className="text-muted text-[11px]">
        {sidecarError ? 'Offline' : connected ? 'Live' : 'Starting…'}
      </span>
    </div>
  )
}

/* ── HotkeyReference ────────────────────────────────────────────────────── */
function HotkeyReference({ onClose }) {
  const hotkeys = [
    { key: '/ ', desc: 'Focus symbol search (in Terminal)' },
    { key: '^K', desc: 'Command palette' },
    { key: '^O', desc: 'Opportunity radar' },
    { key: '^T', desc: 'Order ticket' },
    { key: '^N', desc: 'New AI session' },
    { key: '^1', desc: 'Terminal view' },
    { key: '^2', desc: 'Debate Arena' },
    { key: '^3', desc: 'Options & GEX Desk' },
    { key: '^4', desc: 'AI Copilot' },
    { key: '^5', desc: 'Market Overview' },
    { key: '^6', desc: 'Portfolio Doctor' },
    { key: '^7', desc: 'Alerts Manager' },
    { key: '^8', desc: 'Trade Journal' },
    { key: '^M', desc: 'OpsDeck & Health Hub' },
    { key: '5 ', desc: '5m timeframe' },

    { key: '1 ', desc: '15m timeframe' },
    { key: 'D ', desc: '1D timeframe' },
    { key: 'Esc', desc: 'Close active modal' },
    { key: '? ', desc: 'This hotkey reference' },
  ]

  return (
    <div
      className="fixed inset-0 z-[150] flex items-center justify-center bg-black/35 dark:bg-black/80 backdrop-blur-md animate-slide-up-fade"
      onClick={onClose}
    >
      <div
        className="modal-container p-6 w-[480px] max-h-[80vh] overflow-y-auto"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-bold" style={{ color: 'var(--color-text)' }}>
            ⌨️ Keyboard Shortcuts
          </h2>
          <button
            onClick={onClose}
            className="w-7 h-7 flex items-center justify-center rounded-lg text-xs font-bold cursor-pointer transition-colors"
            style={{ background: 'var(--color-elevated)', color: 'var(--color-muted)' }}
          >
            ✕
          </button>
        </div>
        <div className="grid grid-cols-2 gap-2">
          {hotkeys.map(({ key, desc }) => (
            <div key={key + desc} className="flex items-center gap-3">
              <kbd
                className="flex-shrink-0 text-[11px] px-2 py-1 rounded-lg font-mono font-bold min-w-[40px] text-center"
                style={{
                  background: 'var(--color-elevated)',
                  border: '1px solid var(--color-border)',
                  color: 'var(--color-gold)',
                }}
              >
                {key.trim()}
              </kbd>
              <span className="text-xs" style={{ color: 'var(--color-muted)' }}>{desc}</span>
            </div>
          ))}
        </div>
        <p className="text-[10px] text-muted text-center mt-4">Press ? or Esc to close</p>
      </div>
    </div>
  )
}
