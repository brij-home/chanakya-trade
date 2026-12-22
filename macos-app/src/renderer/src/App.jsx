import { useEffect, useState, useCallback, useRef, lazy, Suspense } from 'react'
import { DEFAULT_SIDECAR_PORT, useChatStore, getBaseUrl } from './store/chatStore'
import { useWorkspaceStore } from './store/workspaceStore'
import { useSSEStream } from './hooks/useSSEStream'
import { useMarketClock } from './hooks/useMarketClock'
import ActivityBar from './components/Shell/ActivityBar'
import TopStatusStrip from './components/Shell/TopStatusStrip'
import WorkspaceShell from './components/Shell/WorkspaceShell'
import KillSwitchModal from './components/Modals/KillSwitchModal'
import SetupScreen from './components/SetupScreen'
import ActivityHUD from './components/Common/ActivityHUD'
import LiveTickerRibbon from './components/Common/LiveTickerRibbon'
import ToastContainer from './components/Toast/ToastContainer'
import HotkeyPanel from './components/UI/HotkeyPanel'
import ErrorBoundary from './components/ErrorBoundary'
import { useToastStore } from './hooks/useToast'
import { useNotificationStore } from './store/notificationStore'
import { useInspectorStore } from './store/inspectorStore'
import { useOverlayStore } from './store/overlayStore'
import { createVisibilityInterval } from './utils/visibilityPoll'
import { isMultiplexWebSocketSupported, subscribeMultiplexChannel, useWsHealthStore } from './utils/multiplexStream'
import { syncTradingHolidaysFromBackend } from './components/Views/alerts/alertHorizon'

// ── Lazy-loaded Copilot & Non-Shell Drawers (Code-Split Chunks) ─────────────
const ChatArea = lazy(() => import('./components/Chat/ChatArea'))
const InputBar = lazy(() => import('./components/Input/InputBar'))
const SettingsPanel = lazy(() => import('./components/Sidebar/SettingsPanel'))
const OpsDrawer = lazy(() => import('./components/Common/OpsDrawer'))
const BrokerPanel = lazy(() => import('./components/Sidebar/BrokerPanel'))
const Sidebar = lazy(() => import('./components/Sidebar'))
const NotificationDetailModal = lazy(() => import('./components/Notifications/NotificationDetailModal'))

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
  useMarketClock()
  const [pilotSafety, setPilotSafety] = useState(null)
  const [unknownFreezeCount, setUnknownFreezeCount] = useState(0)
  const unreadAlertCount = useNotificationStore((s) => s.unreadCount)
  const hasSelectedNotification = useNotificationStore((s) => !!s.selectedNotification)
  const isInspectorOpen = useInspectorStore((s) => s.isOpen)
  const focusMode = useWorkspaceStore((s) => s.focusMode)
  const toggleFocusMode = useWorkspaceStore((s) => s.toggleFocusMode)
  const toggleBottomDrawer = useWorkspaceStore((s) => s.toggleBottomDrawer)
  const killSwitchModalOpen = useWorkspaceStore((s) => s.killSwitchModalOpen)
  const setKillSwitchModalOpen = useWorkspaceStore((s) => s.setKillSwitchModalOpen)
  const setDiscoveryPolicy = useWorkspaceStore((s) => s.setDiscoveryPolicy)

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
      setIsBrokerPanelOpen(false)
      setShowHotkeyRef(false)
      useOverlayStore.getState().closeAll()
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
      setSetupPhase((prev) => {
        if (prev !== 'ready') {
          setSetupData({ message, details })
          return 'error'
        }
        return prev
      })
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
      if (payload.discovery_policy) setDiscoveryPolicy(payload.discovery_policy)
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
        title: 'Fyers Circuit Breaker Tripped',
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
        title: 'Fyers Circuit Breaker Recovered',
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
          title: `${inc.priority === 'P0' ? 'P0 CRITICAL' : 'P1 HIGH'}: ${inc.component || 'System'}`,
          message: inc.reason || inc.action_taken || 'System anomaly detected',
          type: inc.priority === 'P0' ? 'error' : 'warning',
          duration: 7000,
        })
        if (inc.priority === 'P0') playAlertChime()
      }
      return
    }
  }, [setBrokerStatuses, setAppMode, setDiscoveryPolicy])


  const wsCircuitOpenUntil = useWsHealthStore((s) => s.circuitOpenUntil)
  const useWsMultiplex = isMultiplexWebSocketSupported() && Date.now() >= wsCircuitOpenUntil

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
    const stage = String(payload.stage || '').toUpperCase()
    const isInvalidated = payload.is_invalidated === true || stage === 'INVALIDATED'
    const isTarget = payload.is_target === true || stage === 'T1_ACHIEVED' || stage === 'T2_ACHIEVED' || stage === 'TARGET_ACHIEVED' || payload.target_achieved === true
    const isIgnited = stage === 'IGNITED'
    const isSpreadAction = stage === 'SPREAD_SHORT_STRIKE_TOUCH' || stage === 'SPREAD_PROFIT_70'
    const isGamma = payload.alert_type === 'GAMMA_BLAST'
    const isCircuit = payload.alert_type === 'CIRCUIT_WARNING'
    const isUnknownFreeze = stage === 'UNKNOWN_FREEZE' || payload.status === 'UNKNOWN_FREEZE'

    // Toast discipline: only pop up actionable / critical events.
    // Routine updates (EARLY_WARNING, TRAILING_UPDATE, passive ACTIVE, TEST noise) stay in Bell/NotificationStore.
    const isActionableToast = isInvalidated || isTarget || isIgnited || isSpreadAction || isGamma || isCircuit || isUnknownFreeze
    if (!isActionableToast || (isTest && !isUnknownFreeze && !isInvalidated)) {
      return
    }

    const isOffMarket = payload.environment === 'EOD_SCAN' || payload.environment === 'OFF-MARKET' || (payload.environment !== 'LIVE' && payload.market_status === 'SESSION_CLOSED')
    const envBadge = isTest ? '[TEST]' : (isOffMarket ? '[EOD]' : '[LIVE]')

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

    // Burst rate limiter: enforce at least 2.5s between toast popups (critical invalidations/freeze bypass)
    if (!isInvalidated && !isUnknownFreeze && now - lastToastTimeRef.current < 2500) {
      return
    }
    lastToastTimeRef.current = now

    // Chime rate limiter: max 1 sound chime every 8 seconds, ONLY if sound channel is explicitly enabled
    if (payload.sound_allowed === true && now - lastChimeTimeRef.current > 8000) {
      playAlertChime()
      lastChimeTimeRef.current = now
    }

    let headline = payload.headline || `${payload.symbol} ${payload.alert_type || 'Alert'}`
    if (!headline.includes('[TEST]') && !headline.includes('[LIVE]') && !headline.includes('[REAL/LIVE]')) {
      if (isUnknownFreeze) {
        headline = `${envBadge} UNKNOWN_FREEZE: ${payload.symbol}`
      } else if (isInvalidated) {
        headline = `${envBadge} INVALIDATED: ${payload.symbol}`
      } else if (isTarget) {
        headline = `${envBadge} TARGET HIT: ${payload.symbol}`
      } else {
        headline = `${envBadge} ${headline}`
      }
    }

    const decision = payload.trailing_decision ? `${payload.trailing_decision}: ` : ''
    const summary = payload.invalidation_reason || payload.trailing_rationale || payload.summary || payload.description || payload.message || ''

    const rawTime = payload.timestamp || payload.invalidated_at || payload.triggered_at || payload.created_at || ''
    let timeStr = ''
    if (rawTime) {
      timeStr = rawTime.includes(' ') ? rawTime.split(' ').slice(-2).join(' ') : rawTime
    } else {
      timeStr = new Date().toLocaleTimeString('en-IN', { hour12: false }) + ' IST'
    }

    useToastStore.getState().addToast({
      type: (isInvalidated || isUnknownFreeze) ? 'error' : (isTarget || isGamma || isIgnited) ? 'trade' : isCircuit ? 'warning' : 'info',
      title: headline,
      message: `${decision}${summary}`,
      timestamp: timeStr,
      duration: (isInvalidated || isUnknownFreeze) ? 5500 : (isTarget ? 4800 : 3800),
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
          setDiscoveryPolicy(data.discovery_policy || null)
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

  // ── Pilot guardrail & UNKNOWN_FREEZE visibility ───────────────────────────
  useEffect(() => {
    if (!port && port !== 0) return
    const fetchPilotSafety = () =>
      fetch(`${getBaseUrl(port)}/api/pilot/status`)
        .then((res) => (res.ok ? res.json() : null))
        .then(setPilotSafety)
        .catch(() => setPilotSafety(null))
    const fetchFreezeCount = () =>
      fetch(`${getBaseUrl(port)}/api/orders/summary`)
        .then((res) => (res.ok ? res.json() : null))
        .then((sum) => setUnknownFreezeCount(Number(sum?.unknown_freeze || 0)))
        .catch(() => {})
    fetchPilotSafety()
    fetchFreezeCount()
    return createVisibilityInterval(() => {
      fetchPilotSafety()
      fetchFreezeCount()
    }, 15000)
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

      // Institutional trader shortcuts: Shift+B / Shift+S / Shift+F (Focus Mode)
      if (!isInput && !e.metaKey && !e.ctrlKey) {
        if (e.shiftKey && (e.key === 'F' || e.key === 'f')) {
          e.preventDefault()
          toggleFocusMode()
          return
        }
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
          'j': () => toggleBottomDrawer(),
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
  }, [createSession, setActiveView, handleOpenOrderTicket, ctxSymbol, toggleFocusMode, toggleBottomDrawer])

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

  return (
    <div className="flex flex-col h-full" style={{ background: 'var(--surface-base)' }}>

      {/* ── Unified Slim Top Status Strip (Mode + Nav + Index/VIX + Schedule + WS + Brokers + Kill-Switch) ── */}
      <TopStatusStrip
        appMode={appMode}
        modeLoading={modeLoading}
        pilotSafety={pilotSafety}
        unknownFreezeCount={unknownFreezeCount}
        theme={theme}
        onToggleTheme={toggleTheme}
        onOpenCommandPalette={() => setIsCommandPaletteOpen(true)}
        onOpenOrderTicket={() => handleOpenOrderTicket()}
        onOpenBrokers={() => setIsBrokerPanelOpen(true)}
        onOpenOpsDrawer={() => setIsOpsDrawerOpen((v) => !v)}
        onOpenOpsDeck={() => setActiveView('ops')}
        onOpenHotkeys={() => setShowHotkeyRef(true)}
      />

      {/* ── Compact Single-Line Live Ticker Strip (hidden only in Focus Mode) ── */}
      {!focusMode && (
        <LiveTickerRibbon
          selectedSymbol={selectedSymbol || ctxSymbol}
          onSelectSymbol={(sym) => {
            handleSymbolChange(sym)
            if (activeView !== 'terminal' && activeView !== 'charts') {
              setActiveView('terminal')
            }
          }}
        />
      )}

      {/* ── 3-Zone Resizable / Collapsible Workspace Shell ──────────────────── */}
      <WorkspaceShell
        leftRail={<ActivityBar alertCount={unreadAlertCount} />}
        sidebar={
          isCopilot ? (
            <ErrorBoundary title="Sidebar">
              <Suspense fallback={null}>
                <Sidebar />
              </Suspense>
            </ErrorBoundary>
          ) : null
        }
      >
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
                onNavigateToDebate={() => {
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
      </WorkspaceShell>

      {/* ── Global Modals (Lazy Loaded on Demand) ────────────────────────── */}
      {isCommandPaletteOpen && (
        <ErrorBoundary title="Command Palette">
          <Suspense fallback={null}>
            <CommandPalette
              isOpen={isCommandPaletteOpen}
              onClose={() => setIsCommandPaletteOpen(false)}
              onOpenOrderTicket={(data) => { setIsCommandPaletteOpen(false); handleOpenOrderTicket(data) }}
            />
          </Suspense>
        </ErrorBoundary>
      )}

      {isOrderTicketOpen && (
        <ErrorBoundary title="Order Ticket">
          <Suspense fallback={null}>
            <OrderTicketModal
              isOpen={isOrderTicketOpen}
              onClose={() => setIsOrderTicketOpen(false)}
              initialData={orderTicketData}
              appMode={appMode}
            />
          </Suspense>
        </ErrorBoundary>
      )}

      {isTopOppsOpen && (
        <ErrorBoundary title="Opportunities Radar">
          <Suspense fallback={null}>
            <TopOpportunitiesModal
              isOpen={isTopOppsOpen}
              onClose={() => setIsTopOppsOpen(false)}
              onOpenOrderTicket={handleOpenOrderTicket}
            />
          </Suspense>
        </ErrorBoundary>
      )}

      {sectorDrilldown.isOpen && (
        <ErrorBoundary title="Sector Drilldown">
          <Suspense fallback={null}>
            <SectorDrilldownModal
              isOpen={sectorDrilldown.isOpen}
              sector={sectorDrilldown.sector}
              onClose={() => setSectorDrilldown({ isOpen: false, sector: null })}
              onOpenOrderTicket={handleOpenOrderTicket}
            />
          </Suspense>
        </ErrorBoundary>
      )}

      {isInspectorOpen && (
        <ErrorBoundary title="Metric Explainer">
          <Suspense fallback={null}>
            <MetricExplainerModal />
          </Suspense>
        </ErrorBoundary>
      )}

      {hasSelectedNotification && (
        <ErrorBoundary title="Notification Details">
          <Suspense fallback={null}>
            <NotificationDetailModal onOpenOrderTicket={handleOpenOrderTicket} />
          </Suspense>
        </ErrorBoundary>
      )}

      <ErrorBoundary title="Activity Monitor">
        <ActivityHUD />
      </ErrorBoundary>

      {/* ── Hotkey Reference Overlay (premium panel) ─────────────────────── */}
      <HotkeyPanel open={showHotkeyRef} onClose={() => setShowHotkeyRef(false)} />

      {/* ── Operations & Health Triage Drawer (lazy-loaded on open) ──────── */}
      {isOpsDrawerOpen && (
        <ErrorBoundary title="Ops Drawer">
          <Suspense fallback={null}>
            <OpsDrawer
              isOpen={isOpsDrawerOpen}
              onClose={() => setIsOpsDrawerOpen(false)}
              onOpenOpsDeck={() => {
                setIsOpsDrawerOpen(false)
                setActiveView('ops')
              }}
            />
          </Suspense>
        </ErrorBoundary>
      )}

      {isBrokerPanelOpen && (
        <ErrorBoundary title="Broker Panel">
          <Suspense fallback={null}>
            <BrokerPanel onClose={() => setIsBrokerPanelOpen(false)} />
          </Suspense>
        </ErrorBoundary>
      )}

      {/* ── Two-Step Emergency Flatten / Kill-Switch Modal ───────────────── */}
      <KillSwitchModal
        isOpen={killSwitchModalOpen}
        onClose={() => setKillSwitchModalOpen(false)}
      />

      {/* ── Toast Notifications ──────────────────────────────────────────── */}
      <ToastContainer />
    </div>

  )
}
