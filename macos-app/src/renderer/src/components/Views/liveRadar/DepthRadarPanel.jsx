import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { useChatStore, getBaseUrl } from '../../../store/chatStore'
import DepthLadderWidget from '../../Widgets/DepthLadderWidget'
import SentinelPortalCard from '../../Common/SentinelPortalCard'
import { createVisibilityInterval } from '../../../utils/visibilityPoll'
import { extractUnderlyingRoot } from '../../../utils/sentinelIntel'
import { fetchJsonWithEtag } from '../../../utils/etagFetch'

/**
 * DepthRadarPanel — Institutional L2 5-Depth Market Radar & DOM Inspector.
 * Single vertical scroll viewport (no nested competing vertical scroll boxes).
 */
export default function DepthRadarPanel({
  initialSymbol = null,
  initialInspectorOpen = null,
  isEvening = false,
  discoveryPolicy = 'FNO_ONLY',
  onOpenOrderTicket,
  onPromoteTbt,
  onNavigate,
}) {
  const port = useChatStore((s) => s.port)

  const [radarItems, setRadarItems] = useState([])
  const [radarLoading, setRadarLoading] = useState(false)
  const [radarError, setRadarError] = useState(null)
  const [radarSegment, setRadarSegment] = useState('ALL')
  const [radarSort, setRadarSort] = useState('OBI_DESC')
  const [radarSearch, setRadarSearch] = useState(initialSymbol || '')
  const [selectedRadarSymbol, setSelectedRadarSymbol] = useState(initialSymbol || null)
  const [radarAutoRefresh, setRadarAutoRefresh] = useState(true)
  const [hoveredSentinel, setHoveredSentinel] = useState(null)
  const lastAppliedUrlRef = useRef(null)

  const [radarInspectorOpen, setRadarInspectorOpen] = useState(() => {
    if (initialInspectorOpen !== null) return Boolean(initialInspectorOpen)
    try {
      const saved = localStorage.getItem('chanakya_depth_radar_inspector_open')
      return saved !== null ? JSON.parse(saved) : false
    } catch (_) {
      return false
    }
  })

  useEffect(() => {
    if (initialSymbol) {
      setSelectedRadarSymbol(initialSymbol)
      setRadarSearch('')
      setRadarInspectorOpen(true)
    }
  }, [initialSymbol])

  useEffect(() => {
    try {
      localStorage.setItem('chanakya_depth_radar_inspector_open', JSON.stringify(radarInspectorOpen))
    } catch (_) {}
  }, [radarInspectorOpen])

  useEffect(() => {
    const handleDismiss = () => setHoveredSentinel(null)
    window.addEventListener('scroll', handleDismiss, true)
    window.addEventListener('resize', handleDismiss)
    return () => {
      window.removeEventListener('scroll', handleDismiss, true)
      window.removeEventListener('resize', handleDismiss)
    }
  }, [])

  const fetchDepthRadar = useCallback(async () => {
    if (!port) return
    try {
      setRadarLoading(true)
      const backendSeg =
        radarSegment === 'COMMODITIES' ||
        radarSegment === 'CURRENCY' ||
        radarSegment === 'INDICES' ||
        radarSegment === 'STOCKS' ||
        radarSegment === 'ALERTS'
          ? radarSegment
          : 'ALL'
      const timeoutSignal =
        typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function'
          ? { signal: AbortSignal.timeout(12000) }
          : {}
      const url = `${getBaseUrl(port)}/api/market/depth-radar?segment=${backendSeg}&limit=80&allow_rest=false`
      const res = await fetchJsonWithEtag(url, timeoutSignal)
      if (res.ok) {
        if (!res.notModified || lastAppliedUrlRef.current !== url) {
          lastAppliedUrlRef.current = url
          const items = res.data?.data || []
          setRadarItems(items)
          setSelectedRadarSymbol((prev) => prev || (items.length > 0 ? items[0].symbol : null))
        }
        setRadarError(null)
      } else {
        setRadarError(`HTTP ${res.status} loading depth radar`)
      }
    } catch (err) {
      const isTimeout = err?.name === 'TimeoutError' || err?.name === 'AbortError'
      setRadarError(
        isTimeout
          ? 'Depth radar request timed out (>12s)'
          : err?.message || 'Unable to reach depth radar feed'
      )
    } finally {
      setRadarLoading(false)
    }
  }, [port, radarSegment])

  useEffect(() => {
    fetchDepthRadar()
    if (radarAutoRefresh) {
      return createVisibilityInterval(fetchDepthRadar, 5000)
    }
  }, [fetchDepthRadar, radarAutoRefresh])

  const filteredRadarItems = useMemo(() => {
    let result = [...radarItems]

    if (radarSegment === 'INDICES') {
      result = result.filter(
        (it) => it.segment?.includes('INDEX') || ['NIFTY', 'BANKNIFTY', 'SENSEX', 'MIDCPNIFTY'].includes(it.symbol)
      )
    } else if (radarSegment === 'STOCKS') {
      result = result.filter((it) => it.segment?.includes('STOCK'))
    } else if (radarSegment === 'COMMODITIES') {
      result = result.filter(
        (it) =>
          it.segment?.includes('COMMODITY') ||
          it.symbol?.startsWith('MCX:') ||
          ['CRUDEOIL', 'NATURALGAS', 'GOLD', 'SILVER', 'COPPER', 'ZINC', 'ALUMINIUM'].some((c) =>
            it.symbol?.includes(c)
          )
      )
    } else if (radarSegment === 'CURRENCY') {
      result = result.filter(
        (it) =>
          it.segment?.includes('CURRENCY') ||
          it.symbol?.startsWith('CDS:') ||
          ['USDINR', 'EURINR', 'GBPINR', 'JPYINR'].some((c) => it.symbol?.includes(c))
      )
    } else if (radarSegment === 'ALERTS') {
      result = result.filter((it) => it.segment?.includes('RADAR') || it.segment?.includes('ALERT'))
    } else if (radarSegment === 'HIGH_OBI') {
      result = result.filter((it) => Math.abs(Number(it.obi || 0)) >= 0.3)
    } else if (radarSegment === 'WALLS') {
      result = result.filter((it) => Boolean(it.has_resting_wall))
    }

    if (radarSearch.trim()) {
      const q = radarSearch.trim().toUpperCase()
      result = result.filter((it) => String(it.symbol || '').toUpperCase().includes(q))
    }

    result.sort((a, b) => {
      if (radarSort === 'OBI_DESC') return (Number(b.obi) || 0) - (Number(a.obi) || 0)
      if (radarSort === 'OBI_ASC') return (Number(a.obi) || 0) - (Number(b.obi) || 0)
      if (radarSort === 'MICRO_SKEW_DESC') return (Number(b.micro_skew_bps) || 0) - (Number(a.micro_skew_bps) || 0)
      if (radarSort === 'SPREAD_ASC') return (Number(a.spread_bps) || 0) - (Number(b.spread_bps) || 0)
      if (radarSort === 'NOTIONAL_DESC') {
        const na = (Number(a.bid_notional_cr) || 0) + (Number(a.ask_notional_cr) || 0)
        const nb = (Number(b.bid_notional_cr) || 0) + (Number(b.ask_notional_cr) || 0)
        return nb - na
      }
      if (radarSort === 'PRICE_DESC') return (Number(b.ltp) || 0) - (Number(a.ltp) || 0)
      return 0
    })

    return result
  }, [radarItems, radarSegment, radarSearch, radarSort])

  useEffect(() => {
    if (radarSegment !== 'ALL' && filteredRadarItems.length > 0) {
      if (!filteredRadarItems.some((it) => it.symbol === selectedRadarSymbol)) {
        setSelectedRadarSymbol(filteredRadarItems[0].symbol)
      }
    }
  }, [radarSegment, filteredRadarItems, selectedRadarSymbol])

  const isFnoOnly = discoveryPolicy === 'FNO_ONLY'

  return (
    <div className="flex flex-col flex-1 min-h-0 gap-2.5">
      {/* Compact Header & Controls */}
      <div className="p-2.5 rounded-xl border border-border bg-panel flex flex-wrap items-center justify-between gap-2 flex-shrink-0">
        <div className="flex items-center gap-2 flex-wrap">
          <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-text flex items-center gap-1.5">
            <span>🌊</span> Institutional L2 Market Depth Radar
          </h3>
          <span
            className="px-2 py-0.5 rounded font-mono text-[10px] font-bold uppercase border"
            style={{
              background: 'rgba(59,130,246,0.12)',
              borderColor: 'var(--color-sapphire)',
              color: 'var(--color-sapphire)',
            }}
          >
            ● {filteredRadarItems.length} Symbols
          </span>
          {/* Compact inline KPI pills */}
          <span className="px-1.5 py-0.5 rounded bg-emerald/15 text-emerald font-mono text-[10px] font-bold">
            Buy OBI≥20%: {radarItems.filter((x) => (x.obi || 0) >= 0.2).length}
          </span>
          <span className="px-1.5 py-0.5 rounded bg-rose/15 text-rose font-mono text-[10px] font-bold">
            Sell OBI≤-20%: {radarItems.filter((x) => (x.obi || 0) <= -0.2).length}
          </span>
          <span className="px-1.5 py-0.5 rounded bg-gold/15 text-gold font-mono text-[10px] font-bold">
            Walls: {radarItems.filter((x) => Boolean(x.has_resting_wall)).length}
          </span>
          <span className="px-1.5 py-0.5 rounded bg-cyan-500/15 text-cyan-400 font-mono text-[10px] font-bold">
            Tight &lt;2bps: {radarItems.filter((x) => x.spread_bps != null && Number(x.spread_bps) <= 2.0).length}
          </span>
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <button
            type="button"
            onClick={() => setRadarAutoRefresh(!radarAutoRefresh)}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-mono font-bold border transition-all cursor-pointer ${
              radarAutoRefresh
                ? 'bg-emerald/15 border-emerald/40 text-emerald'
                : 'bg-elevated border-border text-muted hover:text-text'
            }`}
            title="Toggle automatic 5s real-time depth polling"
          >
            <span>{radarAutoRefresh ? '⚡' : '⏸️'}</span>
            <span>{radarAutoRefresh ? 'Live (5s)' : 'Paused'}</span>
          </button>

          <button
            type="button"
            onClick={fetchDepthRadar}
            disabled={radarLoading}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text transition-all cursor-pointer"
          >
            <span className={radarLoading ? 'animate-spin' : ''}>🔄</span>
            <span>{radarLoading ? 'Refreshing…' : 'Refresh'}</span>
          </button>

          <button
            type="button"
            data-testid="toggle-radar-inspector"
            onClick={() => setRadarInspectorOpen(!radarInspectorOpen)}
            className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-xs font-mono font-bold border transition-all cursor-pointer ${
              radarInspectorOpen
                ? 'bg-gold/20 border-gold/50 text-gold shadow-xs'
                : 'bg-elevated hover:bg-highlight border-border text-muted hover:text-text'
            }`}
          >
            <span>🔬</span>
            <span>Inspector: {radarInspectorOpen ? 'Docked' : 'Hidden'}</span>
            <span className="text-[10px] opacity-75">{radarInspectorOpen ? '◀' : '▶'}</span>
          </button>
        </div>
      </div>

      {/* Filter & Sort Toolbar */}
      <div className="p-2.5 rounded-xl border border-border bg-panel flex flex-wrap items-center justify-between gap-2 flex-shrink-0">
        <div className="flex items-center gap-2 flex-wrap flex-1">
          <div className="relative min-w-[200px]">
            <input
              type="text"
              value={radarSearch}
              onChange={(e) => setRadarSearch(e.target.value)}
              placeholder="Search symbol (e.g. NIFTY, RELIANCE, CE)..."
              className="search-input w-full pr-7 font-mono"
            />
            <span className="absolute left-2.5 top-1.5 text-xs text-muted">🔍</span>
            {radarSearch && (
              <button
                type="button"
                onClick={() => setRadarSearch('')}
                className="absolute right-2 top-1.5 text-xs text-muted hover:text-text cursor-pointer"
              >
                ✕
              </button>
            )}
          </div>

          <div className="flex items-center gap-1 bg-elevated p-1 rounded-lg border border-border flex-wrap">
            {[
              { id: 'ALL', label: 'All Universe' },
              { id: 'INDICES', label: isEvening ? '🏛️ Indices (EOD)' : '🏛️ Indices' },
              { id: 'STOCKS', label: isEvening ? '⚡ F&O Stocks (EOD)' : '⚡ F&O Stocks' },
              { id: 'ALERTS', label: '🎯 Active Alerts' },
              { id: 'HIGH_OBI', label: '🔥 High OBI (≥30%)' },
              { id: 'WALLS', label: '🛡️ Walls Active' },
              { id: 'COMMODITIES', label: '🛢️ Commodities (MCX)', live: isEvening, nonFno: true },
              { id: 'CURRENCY', label: '💱 Currency (CDS)', nonFno: true },
            ].map((tab) => (
              <button
                key={tab.id}
                type="button"
                onClick={() => setRadarSegment(tab.id)}
                title={
                  isFnoOnly && tab.nonFno
                    ? 'Non-F&O segment (read-only view; excluded from FNO_ONLY discovery)'
                    : tab.label
                }
                className={`px-2 py-1 rounded-md text-[11px] font-mono font-bold transition-all cursor-pointer flex items-center gap-1 ${
                  radarSegment === tab.id
                    ? 'bg-panel text-gold shadow-xs border border-border'
                    : isFnoOnly && tab.nonFno
                      ? 'text-muted/60 hover:text-muted'
                      : 'text-muted hover:text-text'
                }`}
              >
                <span>{tab.label}</span>
                {tab.live && <span className="w-1.5 h-1.5 rounded-full bg-emerald animate-pulse" />}
              </button>
            ))}
          </div>
        </div>

        <div className="flex items-center gap-2">
          <span className="text-[10px] font-mono uppercase font-bold text-muted">Sort:</span>
          <select
            value={radarSort}
            onChange={(e) => setRadarSort(e.target.value)}
            className="select-input font-mono text-xs"
            aria-label="Sort L2 Depth Radar"
          >
            <option value="OBI_DESC">Demand Skew (OBI Highest ▼)</option>
            <option value="OBI_ASC">Supply Skew (OBI Lowest ▲)</option>
            <option value="MICRO_SKEW_DESC">Micro-Price Skew (Breakout Lead ▼)</option>
            <option value="SPREAD_ASC">Tightest Spread (Lowest Friction ▲)</option>
            <option value="NOTIONAL_DESC">Depth Capital (₹ Cr Highest ▼)</option>
            <option value="PRICE_DESC">Price (LTP Highest ▼)</option>
          </select>
        </div>
      </div>

      {/* EOD Frozen Book Notice when all visible books belong to closed exchanges */}
      {filteredRadarItems.length > 0 &&
        filteredRadarItems.every(
          (x) => x.is_market_open === false || x.provenance === 'EOD_SETTLEMENT'
        ) && (
          <div className="px-3 py-1.5 rounded-lg border border-amber/30 bg-amber/10 flex items-center justify-between gap-2 text-[11px] font-mono text-amber-200 flex-shrink-0">
            <span>
              🕰️ Showing EOD closing settlement snapshots (exchange closed — spreads & resting walls are non-tradable).
            </span>
            {isEvening && radarSegment !== 'COMMODITIES' && (
              <button
                type="button"
                onClick={() => setRadarSegment('COMMODITIES')}
                className="px-2 py-0.5 rounded border border-amber/40 bg-amber/20 hover:bg-amber/30 text-amber-100 font-bold cursor-pointer whitespace-nowrap"
              >
                Switch to MCX Live →
              </button>
            )}
          </div>
        )}

      {/* Master-Detail Split Workspace (Fills Remaining Viewport Height Cleanly) */}
      <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-12 gap-3">
        <div
          className={`${
            radarInspectorOpen ? 'lg:col-span-8' : 'lg:col-span-12'
          } min-h-0 flex flex-col rounded-xl border border-border bg-panel overflow-hidden shadow-xs`}
        >
          <div className="flex-1 min-h-0 overflow-auto" tabIndex={0}>
            <table className="w-full min-w-[900px] text-left border-collapse text-xs">
              <thead className="sticky top-0 z-20 bg-elevated border-b border-border text-[10px] font-mono text-muted uppercase">
                <tr>
                  <th className="py-2 px-3">Symbol & Segment</th>
                  <th className="px-2 text-right">LTP</th>
                  <th className="px-2 text-center">Spread</th>
                  <th className="px-3 text-center">Capital Depth (Bid / Ask)</th>
                  <th className="px-3 text-center">OBI Imbalance</th>
                  <th className="px-2 text-center">Micro-Skew</th>
                  <th className="px-3">Sentinel & Trading Bias</th>
                  <th className="px-3 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/40 font-mono">
                {filteredRadarItems.length === 0 ? (
                  <tr>
                    <td colSpan={8} className="py-12 text-center text-muted italic">
                      {radarLoading ? (
                        'Scanning universe order books…'
                      ) : radarError ? (
                        <div className="inline-flex flex-col items-center gap-2 not-italic">
                          <span className="text-amber-300 font-semibold">⚠️ {radarError}</span>
                          <button
                            type="button"
                            onClick={fetchDepthRadar}
                            className="px-3 py-1 rounded-md text-xs font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer"
                          >
                            🔄 Retry Depth Radar
                          </button>
                        </div>
                      ) : (
                        'No matching symbols found for selected filter.'
                      )}
                    </td>
                  </tr>
                ) : (
                  filteredRadarItems.map((item, idx) => {
                    const isSelected = selectedRadarSymbol === item.symbol
                    const isEodClosed =
                      item.is_market_open === false || item.provenance === 'EOD_SETTLEMENT'
                    const obi = Number(item.obi || 0)
                    const obiPct = Number(item.obi_pct ?? obi * 100)
                    const intel = item.decision_intel || {}
                    const isBull = !isEodClosed && intel.bias === 'BULLISH'
                    const isBear = !isEodClosed && intel.bias === 'BEARISH'
                    const isCaution =
                      !isEodClosed && (intel.bias === 'CAUTION' || intel.bias === 'CAUTION_BEAR')
                    const isTight = item.spread_bps != null && item.spread_status === 'TIGHT'
                    const isWide = item.spread_status === 'WIDE'

                    const bidCr = Number(item.bid_notional_cr || 0)
                    const askCr = Number(item.ask_notional_cr || 0)
                    const totalCr = bidCr + askCr
                    const bidRatioPct = totalCr > 0 ? Math.round((bidCr / totalCr) * 100) : 50
                    const rootSym = extractUnderlyingRoot(item.symbol)

                    return (
                      <tr
                        key={`radar-${item.symbol}-${idx}`}
                        onClick={() => setSelectedRadarSymbol(item.symbol)}
                        onDoubleClick={() => {
                          setSelectedRadarSymbol(item.symbol)
                          setRadarInspectorOpen(true)
                        }}
                        className={`transition-colors cursor-pointer group ${
                          isSelected ? 'bg-elevated border-l-2 border-l-gold' : 'hover:bg-elevated/60'
                        } ${isEodClosed ? 'opacity-75' : ''}`}
                      >
                        <td className="py-2 px-3">
                          <div className="flex items-center gap-1.5">
                            <span className="font-bold text-text group-hover:text-gold transition-colors">
                              {item.symbol}
                            </span>
                            {item.has_resting_wall && !isEodClosed && (
                              <span
                                className="text-[10px] px-1 py-px rounded font-bold uppercase bg-amber-500/20 text-amber-300 border border-amber-500/40"
                                title={`Resting Wall: ${item.wall_ratio || 1.0}x average depth`}
                              >
                                🛡️ WALL
                              </span>
                            )}
                          </div>
                          <div className="text-[10px] text-muted flex items-center gap-1 mt-0.5 flex-wrap">
                            <span className="px-1 py-px rounded border border-border bg-surface text-muted text-[9px] font-bold">
                              {item.segment === 'COMMODITY_MCX'
                                ? '🛢️ MCX'
                                : item.segment === 'CURRENCY_CDS'
                                  ? '💱 CDS'
                                  : item.segment === 'INDEX_FNO' || item.segment === 'INDEX_FUT' || item.segment === 'INDEX_CORE'
                                    ? '🏛️ INDEX'
                                    : item.segment === 'STOCK_FNO'
                                      ? '⚡ F&O'
                                      : item.segment || 'EQUITY'}
                            </span>
                            {item.depth_tier && (
                              <span className="text-[9px] px-1 rounded bg-surface text-muted border border-border font-mono">
                                {item.depth_tier === 'L3_50' ? 'L3-50' : 'L2-5'}
                              </span>
                            )}
                            {isEodClosed && (
                              <span className="text-[9px] px-1 rounded bg-muted/20 text-muted border border-muted/30">
                                EOD
                              </span>
                            )}
                            <span>{item.provenance || 'L2'}</span>
                            {item.updated_at && (
                              <span className="text-[9px] text-muted/80">• {item.updated_at}</span>
                            )}
                          </div>
                        </td>

                        <td className="px-2 text-right font-bold text-text tabular-nums">
                          ₹{Number(item.ltp || 0).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                        </td>

                        <td className="px-2 text-center">
                          <span
                            className={`inline-block px-1.5 py-0.5 rounded text-[10px] font-bold ${
                              isTight
                                ? 'bg-emerald/15 text-emerald border border-emerald/30'
                                : isWide
                                  ? 'bg-rose/15 text-rose border border-rose/30'
                                  : 'bg-surface text-muted border border-border'
                            }`}
                          >
                            {item.spread_bps != null ? `${item.spread_bps} bps` : '—'}
                          </span>
                        </td>

                        <td className="px-3 text-center">
                          <div className="w-28 mx-auto space-y-1">
                            <div className="flex justify-between text-[10px] font-bold">
                              <span className="text-emerald">₹{bidCr}Cr</span>
                              <span className="text-rose">₹{askCr}Cr</span>
                            </div>
                            <div className="h-1.5 w-full rounded-full bg-surface overflow-hidden flex">
                              <div className="h-full bg-emerald" style={{ width: `${bidRatioPct}%` }} />
                              <div className="h-full bg-rose" style={{ width: `${100 - bidRatioPct}%` }} />
                            </div>
                          </div>
                        </td>

                        <td className="px-3 text-center">
                          <div className="inline-flex items-center gap-1.5">
                            <span
                              className={`text-[11px] font-black ${
                                obi >= 0.2 ? 'text-emerald' : obi <= -0.2 ? 'text-rose' : 'text-muted'
                              }`}
                            >
                              {obiPct > 0 ? `+${obiPct}%` : `${obiPct}%`}
                            </span>
                            <div className="w-10 h-1.5 rounded-full bg-surface overflow-hidden relative">
                              <div
                                className="absolute top-0 bottom-0 rounded-full"
                                style={{
                                  left: obi < 0 ? `${50 + obi * 50}%` : '50%',
                                  width: `${Math.abs(obi * 50)}%`,
                                  background: obi > 0 ? 'var(--color-emerald)' : 'var(--color-rose)',
                                }}
                              />
                            </div>
                          </div>
                        </td>

                        <td className="px-2 text-center">
                          <span
                            className={`text-[10px] font-bold ${
                              (item.micro_skew_bps || 0) > 1.0
                                ? 'text-emerald'
                                : (item.micro_skew_bps || 0) < -1.0
                                  ? 'text-rose'
                                  : 'text-muted'
                            }`}
                          >
                            {(item.micro_skew_bps || 0) > 0 ? `+${item.micro_skew_bps}` : item.micro_skew_bps} bps
                          </span>
                        </td>

                        <td
                          className="px-3 relative group/sentinel"
                          onMouseEnter={(e) => setHoveredSentinel({ intel, rect: e.currentTarget.getBoundingClientRect() })}
                          onMouseLeave={() => setHoveredSentinel(null)}
                          data-testid={`sentinel-cell-${item.symbol}`}
                        >
                          <div className="inline-block text-left cursor-help">
                            <div
                              className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[10px] font-bold ${
                                isBull
                                  ? 'bg-emerald/15 border-emerald/40 text-emerald'
                                  : isCaution
                                    ? 'bg-amber/15 border-amber/40 text-amber'
                                    : isBear
                                      ? 'bg-rose/15 border-rose/40 text-rose'
                                      : 'bg-surface border-border text-muted'
                              }`}
                            >
                              <span>{intel.badge || '⚖️ BALANCED'}</span>
                            </div>
                            <div
                              className={`text-[10px] font-mono text-muted truncate mt-0.5 ${
                                radarInspectorOpen ? 'max-w-[180px]' : 'max-w-[280px]'
                              }`}
                            >
                              {intel.headline || 'Equilibrium Depth'}
                            </div>
                          </div>
                        </td>

                        <td className="px-3 text-right whitespace-nowrap">
                          <div className="inline-flex items-center gap-1">
                            <button
                              type="button"
                              data-testid={`inspect-dom-${item.symbol}`}
                              onClick={(e) => {
                                e.stopPropagation()
                                setSelectedRadarSymbol(item.symbol)
                                setRadarInspectorOpen(true)
                              }}
                              className={`px-2 py-0.5 rounded text-[10px] font-bold border cursor-pointer ${
                                isSelected && radarInspectorOpen
                                  ? 'bg-gold/25 border-gold text-gold font-black'
                                  : 'bg-elevated hover:bg-highlight border-border text-muted hover:text-text'
                              }`}
                            >
                              DOM {isSelected && radarInspectorOpen ? '●' : '→'}
                            </button>
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation()
                                onNavigate?.(rootSym, 'charts')
                              }}
                              className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-elevated hover:bg-highlight border border-border text-sky-400 cursor-pointer"
                            >
                              Chart
                            </button>
                            {onPromoteTbt && !item.symbol?.startsWith('MCX:') && (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation()
                                  onPromoteTbt(item.symbol)
                                }}
                                className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-gold/15 hover:bg-gold/25 border border-gold/40 text-gold cursor-pointer"
                                title="Allocate 50-Depth TBT Slot"
                              >
                                +TBT
                              </button>
                            )}
                            {onOpenOrderTicket && (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation()
                                  onOpenOrderTicket({
                                    symbol: item.symbol,
                                    price: item.ltp,
                                    side: item.decision_intel?.bias === 'BEARISH' ? 'SELL' : 'BUY',
                                  })
                                }}
                                className="px-2 py-0.5 rounded text-[10px] font-bold bg-sapphire/20 hover:bg-sapphire/30 text-sapphire border border-sapphire/40 cursor-pointer"
                              >
                                Stage
                              </button>
                            )}
                          </div>
                        </td>
                      </tr>
                    )
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>

        {radarInspectorOpen && (
          <div className="lg:col-span-4 min-h-0 flex flex-col rounded-xl border border-border bg-panel p-3 overflow-y-auto shadow-sm space-y-3">
            <div className="flex items-center justify-between pb-2 border-b border-border flex-shrink-0">
              <div className="flex items-center gap-2">
                <span className="text-base">🔬</span>
                <div>
                  <h4 className="text-xs font-bold font-mono text-text">
                    {selectedRadarSymbol || 'Select Symbol'}
                  </h4>
                  <span className="text-[11px] font-mono text-muted uppercase">
                    Real-Time 5-Level Depth Ladder
                  </span>
                </div>
              </div>
              <div className="flex items-center gap-2">
                {selectedRadarSymbol && (
                  <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-elevated border border-border text-gold font-bold">
                    ACTIVE INSPECTOR
                  </span>
                )}
                <button
                  type="button"
                  data-testid="close-radar-inspector"
                  onClick={() => setRadarInspectorOpen(false)}
                  className="px-2 py-0.5 rounded text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-muted hover:text-text cursor-pointer"
                  aria-label="Close Inspector"
                >
                  ✕
                </button>
              </div>
            </div>

            {selectedRadarSymbol ? (
              <div className="space-y-3">
                <DepthLadderWidget
                  symbol={selectedRadarSymbol}
                  compact={true}
                  onPriceSelect={(p) => {
                    if (onOpenOrderTicket) {
                      onOpenOrderTicket({ symbol: selectedRadarSymbol, price: p })
                    }
                  }}
                />
                {onOpenOrderTicket && (
                  <div className="pt-2 border-t border-border grid grid-cols-2 gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        const curItem = radarItems.find((x) => x.symbol === selectedRadarSymbol)
                        onOpenOrderTicket({
                          symbol: selectedRadarSymbol,
                          price: curItem?.ltp || 0,
                          side: 'BUY',
                        })
                      }}
                      className="py-1.5 px-2 rounded-lg bg-emerald/20 hover:bg-emerald/30 text-emerald border border-emerald/40 text-[10px] font-mono font-bold cursor-pointer text-center"
                    >
                      Stage BUY Order
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        const curItem = radarItems.find((x) => x.symbol === selectedRadarSymbol)
                        onOpenOrderTicket({
                          symbol: selectedRadarSymbol,
                          price: curItem?.ltp || 0,
                          side: 'SELL',
                        })
                      }}
                      className="py-1.5 px-2 rounded-lg bg-rose/20 hover:bg-rose/30 text-rose border border-rose/40 text-[10px] font-mono font-bold cursor-pointer text-center"
                    >
                      Stage SELL Order
                    </button>
                  </div>
                )}
              </div>
            ) : (
              <div className="py-16 text-center text-muted italic font-mono text-xs">
                Click any symbol in the radar table to inspect live order book ladder.
              </div>
            )}
          </div>
        )}
      </div>

      <SentinelPortalCard hoveredSentinel={hoveredSentinel} />
    </div>
  )
}
