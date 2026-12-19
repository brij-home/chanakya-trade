import { useState, useEffect, useCallback } from 'react'
import { useChatStore, getBaseUrl } from '../../store/chatStore'
import { useToastStore } from '../../hooks/useToast'
import { createVisibilityInterval } from '../../utils/visibilityPoll'
import ScreenerFocusPanel from './liveRadar/ScreenerFocusPanel'
import DepthRadarPanel from './liveRadar/DepthRadarPanel'
import TbtOrderFlowPanel from './liveRadar/TbtOrderFlowPanel'
import RegimeArmedPanel from './liveRadar/RegimeArmedPanel'

const TABS = [
  { id: 'screener', label: 'Screener v3 Explorer', icon: '🎯', badgeKey: 'screener' },
  { id: 'depth', label: 'L2 Depth & DOM', icon: '🌊', badgeText: '5-Depth' },
  { id: 'tbt', label: '50-Depth TBT Flow', icon: '⚡', badgeKey: 'tbt' },
  { id: 'regime', label: 'Armed Radar & Regime', icon: '🧭' },
]

/**
 * LiveRadarView — Dedicated Trader-First Live F&O Screener & Microstructure Workspace.
 * Separates live market discovery, L2/L3 DOM, and armed signal staging from Admin OpsDeck.
 */
export default function LiveRadarView({ onOpenOrderTicket }) {
  const port = useChatStore((s) => s.port)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const setSelectedSymbol = useChatStore((s) => s.setSelectedSymbol)
  const addToast = useToastStore((s) => s.addToast)

  const [activeTab, setActiveTab] = useState('screener')
  const [focusData, setFocusData] = useState(null)
  const [focusLoading, setFocusLoading] = useState(false)
  const [tbtStatus, setTbtStatus] = useState({})
  const [modeMeta, setModeMeta] = useState({ mode: 'UNKNOWN', discovery_profile: 'UNKNOWN' })
  const [vixBanner, setVixBanner] = useState({ vix: null, regime: 'UNAVAILABLE', phase: '' })
  const [depthInspectRequest, setDepthInspectRequest] = useState({ symbol: null, key: 0 })

  const fetchMetaAndTbt = useCallback(async () => {
    if (!port) return
    const base = getBaseUrl(port)
    const [resMode, resTbt, resDyn] = await Promise.allSettled([
      fetch(`${base}/api/mode`, { signal: AbortSignal.timeout(4000) }),
      fetch(`${base}/api/fyers/tbt-status`, { signal: AbortSignal.timeout(5000) }),
      fetch(`${base}/api/market/dynamics?symbol=NIFTY`, { signal: AbortSignal.timeout(4000) }),
    ])
    if (resMode.status === 'fulfilled' && resMode.value.ok) {
      const m = await resMode.value.json().catch(() => null)
      if (m) {
        setModeMeta({
          mode: m.mode || 'UNKNOWN',
          discovery_profile: m.discovery_policy?.profile || m.discovery_profile || 'UNKNOWN',
        })
      }
    } else {
      setModeMeta({ mode: 'UNKNOWN', discovery_profile: 'UNKNOWN' })
    }
    if (resTbt.status === 'fulfilled' && resTbt.value.ok) {
      const t = await resTbt.value.json().catch(() => null)
      if (t?.data) setTbtStatus(t.data)
    }
    if (resDyn.status === 'fulfilled' && resDyn.value.ok) {
      const d = await resDyn.value.json().catch(() => null)
      if (d) {
        const hasVix = typeof d.india_vix === 'number' && Number.isFinite(d.india_vix) && d.india_vix > 0
        setVixBanner({
          vix: hasVix ? d.india_vix : null,
          regime: hasVix ? d.volatility_regime : 'UNAVAILABLE',
          phase: d.current_phase || '',
        })
      }
    }
  }, [port])

  const fetchFocusData = useCallback(
    async (force = false) => {
      if (!port) return
      setFocusLoading(true)
      try {
        const res = await fetch(
          `${getBaseUrl(port)}/api/fyers/screeners/focus?top_n=150&force_refresh=${force ? 'true' : 'false'}`,
          { signal: AbortSignal.timeout(25000) }
        )
        if (res.ok) {
          const json = await res.json()
          if (json?.data) setFocusData(json.data)
        }
      } catch (_) {
        // Non-fatal; UI surfaces empty/unavailable state cleanly
      } finally {
        setFocusLoading(false)
      }
    },
    [port]
  )

  useEffect(() => {
    fetchMetaAndTbt()
    return createVisibilityInterval(fetchMetaAndTbt, 8000)
  }, [fetchMetaAndTbt])

  useEffect(() => {
    fetchFocusData(false)
    if (activeTab === 'screener') {
      return createVisibilityInterval(() => fetchFocusData(false), 15000)
    }
  }, [activeTab, fetchFocusData])

  const handleNavigate = useCallback(
    (symbolRoot, targetView) => {
      if (symbolRoot) {
        setSelectedSymbol(symbolRoot)
      }
      if (targetView) {
        setActiveView(targetView)
      }
    },
    [setSelectedSymbol, setActiveView]
  )

  const handleInspectDepth = useCallback((symbol) => {
    setDepthInspectRequest((prev) => ({ symbol, key: prev.key + 1 }))
    setActiveTab('depth')
  }, [])

  const handlePromoteTbt = useCallback(
    async (symbol) => {
      if (!port || !symbol) return
      try {
        const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-subscribe`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ symbols: [String(symbol).toUpperCase()] }),
        })
        if (res.ok) {
          addToast({
            title: 'TBT 50-Depth Subscribed',
            message: `Promoted ${symbol} into 15-slot TBT pool.`,
            type: 'success',
          })
          fetchMetaAndTbt()
        } else {
          const err = await res.json().catch(() => ({}))
          addToast({
            title: 'TBT Subscribe Failed',
            message: err.detail || 'Could not allocate TBT slot',
            type: 'error',
          })
        }
      } catch (e) {
        addToast({ title: 'TBT Subscribe Failed', message: String(e), type: 'error' })
      }
    },
    [port, addToast, fetchMetaAndTbt]
  )

  const isEvening =
    tbtStatus.session_state === 'STANDBY_EOD' ||
    tbtStatus.session_state === 'STANDBY_PREMARKET' ||
    ['COMMODITY_CDS', 'OFF_MARKET'].includes(tbtStatus.current_session)

  const discoveryPolicy =
    focusData?.discovery_profile || modeMeta.discovery_profile || 'FNO_ONLY'

  return (
    <div className="flex flex-col flex-1 h-full min-h-0 bg-surface overflow-hidden font-ui">
      {/* Compact Trader Command Header (~44px) */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 border-b border-border bg-panel flex-shrink-0">
        <div className="flex items-center gap-2.5 flex-wrap">
          <span className="text-base select-none">🌊</span>
          <h1 className="text-sm font-black tracking-wide text-text">
            Live F&amp;O Screener &amp; Microstructure Radar
          </h1>
          <span
            className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold border ${
              discoveryPolicy === 'FNO_ONLY'
                ? 'bg-indigo/15 border-indigo/40 text-indigo-300'
                : 'bg-sky/15 border-sky/40 text-sky-300'
            }`}
            title="Active discovery scope from config.discovery_policy"
          >
            SCOPE: {discoveryPolicy}
          </span>
          <span
            className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold border ${
              vixBanner.vix != null
                ? 'bg-emerald/10 border-emerald/30 text-emerald'
                : 'bg-rose/10 border-rose/30 text-rose'
            }`}
            title="Live India VIX regime (never defaults to synthetic values)"
          >
            VIX: {vixBanner.vix != null ? `${vixBanner.vix.toFixed(2)} (${vixBanner.regime})` : 'UNAVAILABLE'}
          </span>
          {vixBanner.phase && (
            <span className="hidden xl:inline px-2 py-0.5 rounded text-[10px] font-mono bg-elevated border border-border text-muted">
              {vixBanner.phase.replace(/_/g, ' ')}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => {
              fetchMetaAndTbt()
              fetchFocusData(false)
            }}
            className="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer"
          >
            🔄 Sync
          </button>
          <button
            type="button"
            onClick={() => setActiveView('ops')}
            className="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-muted hover:text-gold cursor-pointer"
            title="Open Admin OpsDeck & System Health (Ctrl+M)"
          >
            🛠️ OpsDeck ↗
          </button>
        </div>
      </div>

      {/* Single-Row Scrollable Tablist */}
      <div
        role="tablist"
        aria-label="Live Radar Workspaces"
        className="flex items-center gap-1 px-4 border-b border-border bg-panel overflow-x-auto flex-shrink-0"
      >
        {TABS.map((t) => {
          const isActive = activeTab === t.id
          let badge = t.badgeText || null
          if (t.badgeKey === 'screener' && focusData?.total_candidates) {
            badge = `${focusData.total_candidates}`
          } else if (t.badgeKey === 'tbt') {
            badge = `${tbtStatus.active_total || 0}/15`
          }
          return (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={isActive}
              data-testid={`live-tab-${t.id}`}
              onClick={() => setActiveTab(t.id)}
              className={`shrink-0 px-3 py-2 text-xs font-mono font-bold border-b-2 transition-colors cursor-pointer flex items-center gap-1.5 ${
                isActive
                  ? 'border-gold text-gold bg-elevated/60'
                  : 'border-transparent text-muted hover:text-text'
              }`}
            >
              <span>{t.icon}</span>
              <span>{t.label}</span>
              {badge && (
                <span className="px-1.5 py-0.2 rounded text-[10px] bg-elevated border border-border text-text-dim">
                  {badge}
                </span>
              )}
            </button>
          )
        })}
      </div>

      {/* Main Workspace Body (Flex Column with min-h-0 so inner tables scroll cleanly) */}
      <div className="flex-1 min-h-0 flex flex-col p-3 overflow-hidden">
        {activeTab === 'screener' && (
          <ScreenerFocusPanel
            focusData={focusData}
            focusLoading={focusLoading}
            onRefreshFocus={fetchFocusData}
            discoveryPolicy={discoveryPolicy}
            onOpenOrderTicket={onOpenOrderTicket}
            onInspectDepth={handleInspectDepth}
            onPromoteTbt={handlePromoteTbt}
            onNavigate={handleNavigate}
          />
        )}

        {activeTab === 'depth' && (
          <DepthRadarPanel
            key={depthInspectRequest.key > 0 ? `req-${depthInspectRequest.key}` : 'default'}
            initialSymbol={depthInspectRequest.symbol}
            initialInspectorOpen={depthInspectRequest.key > 0 ? true : null}
            isEvening={isEvening}
            discoveryPolicy={discoveryPolicy}
            onOpenOrderTicket={onOpenOrderTicket}
            onPromoteTbt={handlePromoteTbt}
            onNavigate={handleNavigate}
          />
        )}

        {activeTab === 'tbt' && (
          <TbtOrderFlowPanel
            tbt={tbtStatus}
            onRefreshTbt={fetchMetaAndTbt}
            onSwitchToDepthRadar={() => setActiveTab('depth')}
            onOpenOrderTicket={onOpenOrderTicket}
            onNavigate={handleNavigate}
          />
        )}

        {activeTab === 'regime' && (
          <RegimeArmedPanel
            onOpenOrderTicket={onOpenOrderTicket}
            onPromoteTbt={handlePromoteTbt}
            onNavigate={handleNavigate}
          />
        )}
      </div>
    </div>
  )
}
