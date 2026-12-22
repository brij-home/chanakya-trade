import { useEffect, useRef, useState } from 'react'
import {
  Keyboard,
  Maximize2,
  Minimize2,
  Moon,
  MoreHorizontal,
  PanelBottom,
  PanelLeft,
  PanelRight,
  Rows3,
  Search,
  Settings,
  ShieldAlert,
  Sun,
  Ticket,
  Wifi,
  WifiOff,
  Wrench,
} from 'lucide-react'
import { useChatStore } from '../../store/chatStore'
import { useWorkspaceStore } from '../../store/workspaceStore'
import { useMarketMeta, useSymbolTicker, useSymbolFlashRef } from '../../hooks/useRealtimeMarket'
import { useWsHealthStore } from '../../utils/multiplexStream'
import { formatCountdownFromSchedule, useMarketSchedule } from '../../hooks/useMarketSchedule'
import { ALL_VIEW_META } from './ActivityBar'
import NotificationBell from '../Notifications/NotificationBell'
import SystemHealthPill from '../Common/SystemHealthPill'

const MODE_META = {
  PAPER: { label: 'PAPER', color: 'var(--tone-warn)', bg: 'rgba(245, 158, 11, 0.14)', border: 'rgba(245, 158, 11, 0.45)', edge: '#f59e0b' },
  DEMO: { label: 'DEMO', color: '#e879f9', bg: 'rgba(217, 70, 239, 0.14)', border: 'rgba(217, 70, 239, 0.45)', edge: '#d946ef' },
  LIVE: { label: 'LIVE', color: 'var(--tone-loss)', bg: 'rgba(244, 63, 94, 0.16)', border: 'rgba(244, 63, 94, 0.55)', edge: '#f43f5e' },
  UNKNOWN: { label: 'UNKNOWN', color: '#fb7185', bg: 'rgba(244, 63, 94, 0.22)', border: 'rgba(244, 63, 94, 0.65)', edge: '#f43f5e' },
  UNKNOWN_FREEZE: { label: 'FREEZE', color: '#fff', bg: '#e11d48', border: '#fb7185', edge: '#f43f5e' },
}

function formatTokenTtl(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return null
  if (seconds === 0) return 'EXP'
  const h = Math.floor(seconds / 3600)
  const m = Math.floor((seconds % 3600) / 60)
  if (h > 0) return `${h}h${String(m).padStart(2, '0')}m`
  return `${m}m`
}

function StatusStripClock() {
  const schedule = useMarketSchedule()
  const [now, setNow] = useState(() => new Date())

  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 1000)
    return () => clearInterval(t)
  }, [])

  const istTime = now.toLocaleTimeString('en-IN', {
    timeZone: 'Asia/Kolkata',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
  const info = formatCountdownFromSchedule(schedule, now)
  const toneColor =
    info.tone === 'profit'
      ? 'var(--tone-profit)'
      : info.tone === 'warn'
        ? 'var(--tone-warn)'
        : info.tone === 'info'
          ? 'var(--tone-info)'
          : info.tone === 'deriv'
            ? 'var(--tone-deriv)'
            : 'var(--color-muted)'

  return (
    <div
      className="hidden lg:flex items-center gap-1.5 px-2 h-6 rounded border font-mono text-[10px] whitespace-nowrap"
      style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}
      title={
        schedule
          ? `Phase: ${schedule.active_phase} | Cash: ${schedule.windows?.equity_cash_continuous?.open}-${schedule.windows?.equity_cash_continuous?.close} | CAS: ${schedule.windows?.fno_stock_cas?.open}-${schedule.windows?.fno_stock_cas?.close} | F&O: ${schedule.windows?.non_expiring_index_fno?.close} | Exp Idx: ${schedule.windows?.expiring_index_fno?.close} | MCX: ${schedule.windows?.mcx?.close}`
          : 'Market schedule unavailable'
      }
      data-testid="status-strip-clock"
    >
      <span className="font-bold tracking-wide" style={{ color: toneColor }}>
        {info.phaseLabel}
      </span>
      <span style={{ color: 'var(--color-text)' }}>{istTime}</span>
      {info.countdown && (
        <span className="hidden xl:inline" style={{ color: 'var(--color-muted)' }}>
          {info.countdown}
        </span>
      )}
    </div>
  )
}

function IndexAndVixSlot() {
  const nifty = useSymbolTicker('NIFTY')
  const vix = useSymbolTicker('INDIA VIX')
  const niftyFlashRef = useSymbolFlashRef('NIFTY')
  const niftyChg = Number(nifty?.change_pct ?? 0)
  const vixVal = typeof vix?.ltp === 'number' && vix.ltp > 0 ? vix.ltp : null

  return (
    <div
      className="hidden xl:flex items-center gap-2 px-2 h-6 rounded border font-mono text-[10px] whitespace-nowrap"
      style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}
      data-testid="status-strip-index-vix"
    >
      <span style={{ color: 'var(--color-muted)' }}>NIFTY</span>
      <span ref={niftyFlashRef} className="font-bold px-0.5 rounded tick-flash-target" style={{ color: 'var(--color-text)' }}>
        {nifty?.ltp > 0 ? Number(nifty.ltp).toLocaleString('en-IN', { maximumFractionDigits: 1 }) : '—'}
      </span>
      {nifty?.ltp > 0 && (
        <span className="font-bold" style={{ color: niftyChg >= 0 ? 'var(--tone-profit)' : 'var(--tone-loss)' }}>
          {niftyChg >= 0 ? '+' : ''}
          {niftyChg.toFixed(2)}%
        </span>
      )}
      <span className="opacity-30">|</span>
      <span style={{ color: 'var(--color-muted)' }}>VIX</span>
      <span className="font-bold" style={{ color: vixVal != null ? 'var(--color-text)' : 'var(--tone-loss)' }}>
        {vixVal != null ? vixVal.toFixed(2) : 'N/A'}
      </span>
    </div>
  )
}

function WsMultiplexPill() {
  const { connectionState, dataSource } = useMarketMeta()
  const readyState = useWsHealthStore((s) => s.readyState)
  const msgPerSec = useWsHealthStore((s) => s.msgPerSec)
  const seqGapCount = useWsHealthStore((s) => s.seqGapCount)
  const retryCount = useWsHealthStore((s) => s.retryCount)
  const circuitOpenUntil = useWsHealthStore((s) => s.circuitOpenUntil)
  const subscribedChannels = useWsHealthStore((s) => s.subscribedChannels)

  const cbOpen = circuitOpenUntil > Date.now()
  const isLive = connectionState === 'live' && !cbOpen
  const isDegraded = connectionState === 'degraded' || connectionState === 'error' || cbOpen
  const color = isLive ? 'var(--tone-profit)' : isDegraded ? 'var(--tone-loss)' : 'var(--tone-warn)'
  const label = cbOpen
    ? 'WS CB OPEN'
    : isLive
      ? `WS ${msgPerSec > 0 ? `${msgPerSec}/s` : dataSource || 'LIVE'}`
      : isDegraded
        ? 'WS DEG'
        : 'WS...'

  const stateNames = ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']
  const tooltip = `WS readyState=${stateNames[readyState] || readyState} | ${msgPerSec} msg/s | gaps=${seqGapCount} | retries=${retryCount} | ch=${subscribedChannels.join(',') || 'none'}${cbOpen ? ' | CIRCUIT OPEN' : ''}`

  return (
    <div
      className="hidden md:flex items-center gap-1 px-1.5 h-6 rounded border font-mono text-[10px] font-bold whitespace-nowrap"
      style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color }}
      title={tooltip}
      data-testid="ws-multiplex-pill"
    >
      {isDegraded ? <WifiOff className="w-3 h-3" /> : <Wifi className="w-3 h-3" />}
      <span>{label}</span>
      {seqGapCount > 0 && <span className="opacity-80">!{seqGapCount}</span>}
    </div>
  )
}

function DualBrokerPills({ onOpenBrokers }) {
  const brokerStatuses = useChatStore((s) => s.brokerStatuses)
  const fyers = brokerStatuses?.fyers
  const flattrade = brokerStatuses?.flattrade

  const fyersOk = Boolean(fyers?.authenticated)
  const ftOk = Boolean(flattrade?.authenticated)
  const fyersTtl = fyersOk ? formatTokenTtl(fyers?.token_ttl_seconds) : null
  const fyersRtt = typeof fyers?.rtt_ms === 'number' ? `${Math.round(fyers.rtt_ms)}ms` : null
  const ftRtt = typeof flattrade?.rtt_ms === 'number' ? `${Math.round(flattrade.rtt_ms)}ms` : null

  return (
    <button
      type="button"
      onClick={onOpenBrokers}
      className="flex items-center gap-1.5 px-1.5 h-6 rounded border font-mono text-[10px] font-bold whitespace-nowrap cursor-pointer transition-colors hover:brightness-110"
      style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}
      title={`Fyers Prime: ${fyersOk ? 'AUTH' : fyers?.configured ? 'NO TOKEN' : 'OFFLINE'}${fyersTtl ? ` (reset 06:30 IST, TTL ${fyersTtl})` : ''} | Flattrade Standby: ${ftOk ? 'READY' : flattrade?.configured ? 'NO TOKEN' : 'OFFLINE'}`}
      data-testid="broker-status-pill"
    >
      <span className="flex items-center gap-1" style={{ color: fyersOk ? 'var(--tone-profit)' : fyers?.configured ? 'var(--tone-warn)' : 'var(--color-muted)' }}>
        <span className="w-1.5 h-1.5 rounded-full" style={{ background: fyersOk ? 'var(--tone-profit)' : fyers?.configured ? 'var(--tone-warn)' : 'var(--color-subtle)' }} />
        <span>FYR</span>
        {fyersRtt && <span className="opacity-75">{fyersRtt}</span>}
        {fyersTtl && <span className="opacity-70">{fyersTtl}</span>}
      </span>
      <span className="opacity-25">|</span>
      <span className="flex items-center gap-1" style={{ color: ftOk ? 'var(--tone-info)' : 'var(--color-muted)' }}>
        <span className="w-1.5 h-1.5 rounded-full" style={{ background: ftOk ? 'var(--tone-info)' : 'var(--color-subtle)' }} />
        <span>FT</span>
        {ftRtt && <span className="opacity-75">{ftRtt}</span>}
      </span>
    </button>
  )
}

function MenuAction({ Icon, label, shortcut, active, onClick }) {
  return (
    <button
      type="button"
      role="menuitem"
      onClick={onClick}
      className="w-full flex items-center justify-between gap-3 px-2.5 py-1.5 rounded text-[11px] font-ui transition-colors hover:bg-white/10 cursor-pointer text-left"
      style={{ color: active ? 'var(--tone-warn)' : 'var(--color-text)' }}
    >
      <span className="flex items-center gap-2">
        <Icon className="w-3.5 h-3.5 opacity-80" />
        <span>{label}</span>
      </span>
      {shortcut && (
        <span className="text-[9px] font-mono" style={{ color: 'var(--color-muted)' }}>
          {shortcut}
        </span>
      )}
    </button>
  )
}

/**
 * TopStatusStrip — Single slim status, breadcrumb, search & workspace menu bar.
 * Route navigation lives exclusively in ActivityBar (zero duplicate nav tabs).
 */
export default function TopStatusStrip({
  appMode,
  modeLoading,
  pilotSafety,
  unknownFreezeCount = 0,
  theme,
  onToggleTheme,
  onOpenCommandPalette,
  onOpenOrderTicket,
  onOpenBrokers,
  onOpenOpsDrawer,
  onOpenOpsDeck,
  onOpenHotkeys,
}) {
  const activeView = useChatStore((s) => s.activeView)
  const setActiveView = useChatStore((s) => s.setActiveView)

  const density = useWorkspaceStore((s) => s.density)
  const toggleDensity = useWorkspaceStore((s) => s.toggleDensity)
  const focusMode = useWorkspaceStore((s) => s.focusMode)
  const toggleFocusMode = useWorkspaceStore((s) => s.toggleFocusMode)
  const leftRailCollapsed = useWorkspaceStore((s) => s.leftRailCollapsed)
  const toggleLeftRail = useWorkspaceStore((s) => s.toggleLeftRail)
  const bottomDrawerOpen = useWorkspaceStore((s) => s.bottomDrawerOpen)
  const toggleBottomDrawer = useWorkspaceStore((s) => s.toggleBottomDrawer)
  const rightDrawerOpen = useWorkspaceStore((s) => s.rightDrawerOpen)
  const toggleRightDrawer = useWorkspaceStore((s) => s.toggleRightDrawer)
  const applyPreset = useWorkspaceStore((s) => s.applyPreset)
  const setKillSwitchModalOpen = useWorkspaceStore((s) => s.setKillSwitchModalOpen)
  const discoveryPolicy = useWorkspaceStore((s) => s.discoveryPolicy)

  const [menuOpen, setMenuOpen] = useState(false)
  const menuRef = useRef(null)

  useEffect(() => {
    if (!menuOpen) return
    const onDocClick = (e) => {
      if (menuRef.current && !menuRef.current.contains(e.target)) {
        setMenuOpen(false)
      }
    }
    const onEsc = (e) => {
      if (e.key === 'Escape') setMenuOpen(false)
    }
    document.addEventListener('mousedown', onDocClick)
    window.addEventListener('keydown', onEsc)
    return () => {
      document.removeEventListener('mousedown', onDocClick)
      window.removeEventListener('keydown', onEsc)
    }
  }, [menuOpen])

  const effectiveModeKey = unknownFreezeCount > 0 ? 'UNKNOWN_FREEZE' : modeLoading ? 'UNKNOWN' : appMode in MODE_META ? appMode : 'UNKNOWN'
  const modeCfg = MODE_META[effectiveModeKey]
  const viewMeta = ALL_VIEW_META[activeView] || { label: activeView || 'Workspace', shortcut: '' }

  const runMenuAction = (fn) => {
    setMenuOpen(false)
    fn?.()
  }

  return (
    <header className="drag relative z-40 flex-shrink-0" style={{ background: 'var(--surface-raised)' }}>
      {/* Permanent 2px mode accent bar — never collapsed */}
      <div
        className="w-full"
        style={{ height: '2px', background: modeCfg.edge }}
        data-testid="mode-accent-bar"
        aria-hidden="true"
      />

      <div
        id="app-mode-banner"
        role="status"
        aria-live="polite"
        className="flex items-center justify-between gap-2 px-2 border-b"
        style={{
          height: 'var(--status-strip-h, 32px)',
          borderColor: 'var(--border-hairline)',
        }}
      >
        {/* Left: Rail Toggle + Mode Badge + Active View Breadcrumb */}
        <div className="no-drag flex items-center gap-2 min-w-0">
          <span className="sr-only">ChanakyaTrade</span>
          <button
            type="button"
            onClick={toggleLeftRail}
            className="p-1 rounded hover:bg-white/10 cursor-pointer flex-shrink-0"
            style={{ color: leftRailCollapsed ? 'var(--color-muted)' : 'var(--color-text-dim)' }}
            title="Toggle navigation rail"
            aria-label="Toggle left rail"
          >
            <PanelLeft className="w-3.5 h-3.5" />
          </button>

          <span
            className="flex items-center gap-1 px-1.5 h-5 rounded border font-mono text-[10px] font-black tracking-wider whitespace-nowrap flex-shrink-0"
            style={{ background: modeCfg.bg, borderColor: modeCfg.border, color: modeCfg.color }}
            title={
              unknownFreezeCount > 0
                ? `${unknownFreezeCount} order(s) in UNKNOWN_FREEZE — reconciliation required`
                : pilotSafety?.live_execution_enabled
                  ? `Mode: ${modeCfg.label} | Pilot max ₹${pilotSafety?.max_order_notional ?? '—'}`
                  : `Mode: ${modeCfg.label} | Pilot execution locked`
            }
            data-testid="mode-status-badge"
          >
            <span className="w-1.5 h-1.5 rounded-full" style={{ background: modeCfg.edge }} />
            <span>{modeCfg.label}</span>
            {unknownFreezeCount > 0 && <span>({unknownFreezeCount})</span>}
          </span>

          <div className="hidden sm:flex items-center gap-1.5 min-w-0" data-testid="active-view-breadcrumb">
            <span className="opacity-25 text-[10px]">/</span>
            <span className="font-mono text-[11px] font-bold tracking-wide uppercase truncate" style={{ color: 'var(--color-text)' }}>
              {viewMeta.label}
            </span>
            {discoveryPolicy && (
              <span
                className="hidden lg:inline-flex items-center px-1.5 py-0 rounded border font-mono text-[9px] font-bold uppercase tracking-wider"
                style={{
                  background: 'var(--surface-inset)',
                  borderColor: 'var(--border-hairline)',
                  color: 'var(--tone-info)',
                }}
                title={`Active discovery scope policy: ${discoveryPolicy}`}
              >
                {discoveryPolicy}
              </span>
            )}
          </div>
        </div>

        {/* Center: Compact Global Command Search */}
        <button
          type="button"
          onClick={onOpenCommandPalette}
          className="no-drag hidden md:flex items-center gap-2 px-2.5 h-6 min-w-[170px] max-w-[260px] flex-1 rounded border text-[11px] font-ui cursor-pointer transition-colors hover:border-white/25"
          style={{
            background: 'var(--surface-inset)',
            borderColor: 'var(--border-hairline)',
            color: 'var(--color-muted)',
          }}
          title="Command Palette (Ctrl+K)"
          aria-label="Open command palette"
        >
          <Search className="w-3 h-3 flex-shrink-0" />
          <span className="truncate flex-1 text-left">Jump to symbol or command...</span>
          <kbd className="text-[9px] font-mono px-1 rounded border" style={{ borderColor: 'var(--border-hairline)' }}>
            ⌘K
          </kbd>
        </button>

        {/* Right: Telemetry, Clock, WS, Brokers, Kill, Ticket, Density, Bell, Health, Workspace Menu */}
        <div className="no-drag flex items-center gap-1 flex-shrink-0">
          <IndexAndVixSlot />
          <StatusStripClock />
          <WsMultiplexPill />
          <DualBrokerPills onOpenBrokers={onOpenBrokers} />

          {/* Two-step Kill-Switch Pill (opens confirmation modal — never auto-flattens) */}
          <button
            type="button"
            onClick={() => setKillSwitchModalOpen(true)}
            className="flex items-center gap-1 px-1.5 h-6 rounded border font-mono text-[10px] font-bold cursor-pointer transition-colors hover:brightness-110"
            style={{
              background: 'rgba(244, 63, 94, 0.10)',
              borderColor: 'rgba(244, 63, 94, 0.35)',
              color: 'var(--tone-loss)',
            }}
            title="Emergency Flatten / Kill-Switch (opens 2-step FLATTEN confirmation)"
            data-testid="kill-switch-pill"
          >
            <ShieldAlert className="w-3 h-3" />
            <span className="hidden sm:inline">KILL</span>
          </button>

          <button
            type="button"
            onClick={onOpenOrderTicket}
            className="hidden sm:flex items-center gap-1 px-1.5 h-6 rounded border font-mono text-[10px] font-bold cursor-pointer"
            style={{
              background: 'rgba(16, 185, 129, 0.12)',
              borderColor: 'rgba(16, 185, 129, 0.35)',
              color: 'var(--tone-profit)',
            }}
            title="Order Ticket (Ctrl+T)"
          >
            <Ticket className="w-3 h-3" />
            <span className="hidden xl:inline">ORD</span>
          </button>

          <button
            type="button"
            onClick={onOpenCommandPalette}
            className="flex md:hidden items-center justify-center w-6 h-6 rounded border cursor-pointer"
            style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}
            title="Command Palette (Ctrl+K)"
            aria-label="Open command palette mobile"
          >
            <Search className="w-3.5 h-3.5" />
          </button>

          <button
            type="button"
            onClick={toggleDensity}
            className="flex items-center gap-1 px-1.5 h-6 rounded border font-mono text-[10px] font-bold cursor-pointer"
            style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-text-dim)' }}
            title={`Density: ${density.toUpperCase()} — Click to switch Compact / Analyst`}
            data-testid="density-toggle-btn"
          >
            <Rows3 className="w-3 h-3" />
            <span>{density === 'compact' ? 'CMP' : 'ANL'}</span>
          </button>

          <NotificationBell onOpenOrderTicket={onOpenOrderTicket} />

          <SystemHealthPill onOpenDrawer={onOpenOpsDrawer} onOpenOpsDeck={onOpenOpsDeck} />

          {/* Unified Workspace Overflow Menu (replaces scattered utility icons) */}
          <div className="relative" ref={menuRef}>
            <button
              type="button"
              onClick={() => setMenuOpen((v) => !v)}
              className="flex items-center justify-center w-6 h-6 rounded border cursor-pointer transition-colors hover:bg-white/10"
              style={{
                background: menuOpen ? 'var(--surface-overlay)' : 'var(--surface-inset)',
                borderColor: menuOpen ? 'var(--border-strong)' : 'var(--border-hairline)',
                color: menuOpen ? 'var(--color-text)' : 'var(--color-muted)',
              }}
              title="Workspace menu (Drawers, Focus, Theme, Hotkeys)"
              aria-label="Workspace menu"
              aria-expanded={menuOpen}
              aria-haspopup="menu"
              data-testid="workspace-menu-btn"
            >
              <MoreHorizontal className="w-3.5 h-3.5" />
            </button>

            {menuOpen && (
              <div
                role="menu"
                data-testid="workspace-menu-popover"
                className="absolute right-0 mt-1.5 w-52 rounded-lg border p-1 z-[120]"
                style={{
                  background: 'var(--surface-overlay)',
                  borderColor: 'var(--border-strong)',
                  boxShadow: 'var(--shadow-float)',
                }}
              >
                <div className="px-2.5 py-1 text-[9px] font-mono uppercase tracking-wider" style={{ color: 'var(--color-text-dim)' }}>
                  Trader Presets
                </div>
                <MenuAction
                  Icon={Rows3}
                  label="09:15 Live Scalp"
                  shortcut="Compact"
                  onClick={() => runMenuAction(() => { applyPreset('live_scalp'); setActiveView('options') })}
                />
                <MenuAction
                  Icon={PanelRight}
                  label="Gamma & Alerts"
                  shortcut="Inspect"
                  onClick={() => runMenuAction(() => { applyPreset('gamma_alerts'); setActiveView('alerts') })}
                />
                <MenuAction
                  Icon={PanelBottom}
                  label="EOD Review"
                  shortcut="Analyst"
                  onClick={() => runMenuAction(() => { applyPreset('eod_review'); setActiveView('debate') })}
                />

                <div className="h-px my-1" style={{ background: 'var(--border-hairline)' }} />
                <div className="px-2.5 py-1 text-[9px] font-mono uppercase tracking-wider" style={{ color: 'var(--color-text-dim)' }}>
                  Layout
                </div>
                <MenuAction
                  Icon={focusMode ? Minimize2 : Maximize2}
                  label={focusMode ? 'Exit Focus Mode' : 'Focus Mode'}
                  shortcut="Shift+F"
                  active={focusMode}
                  onClick={() => runMenuAction(toggleFocusMode)}
                />
                <MenuAction
                  Icon={PanelBottom}
                  label={bottomDrawerOpen ? 'Hide Execution Drawer' : 'Execution Drawer'}
                  shortcut="Ctrl+J"
                  active={bottomDrawerOpen}
                  onClick={() => runMenuAction(() => toggleBottomDrawer())}
                />
                <MenuAction
                  Icon={PanelRight}
                  label={rightDrawerOpen ? 'Hide Inspector Drawer' : 'Inspector Drawer'}
                  active={rightDrawerOpen}
                  onClick={() => runMenuAction(() => toggleRightDrawer())}
                />

                <div className="h-px my-1" style={{ background: 'var(--border-hairline)' }} />
                <div className="px-2.5 py-1 text-[9px] font-mono uppercase tracking-wider" style={{ color: 'var(--color-text-dim)' }}>
                  Preferences &amp; System
                </div>
                <MenuAction
                  Icon={theme === 'dark' ? Sun : Moon}
                  label={theme === 'dark' ? 'Switch to Light Theme' : 'Switch to Dark Theme'}
                  onClick={() => runMenuAction(onToggleTheme)}
                />
                {onOpenHotkeys && (
                  <MenuAction
                    Icon={Keyboard}
                    label="Keyboard Shortcuts"
                    shortcut="?"
                    onClick={() => runMenuAction(onOpenHotkeys)}
                  />
                )}
                <MenuAction
                  Icon={Wrench}
                  label="Open OpsDeck"
                  shortcut="Ctrl+M"
                  onClick={() => runMenuAction(onOpenOpsDeck)}
                />
                <MenuAction
                  Icon={Settings}
                  label="Settings & Brokers"
                  onClick={() => runMenuAction(() => setActiveView('settings'))}
                />
              </div>
            )}
          </div>
        </div>
      </div>
    </header>
  )
}
