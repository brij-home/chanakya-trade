import { useState, useEffect } from 'react'
import { useChatStore, getBaseUrl } from '../../../store/chatStore'
import { useToastStore } from '../../../hooks/useToast'
import DepthLadderWidget from '../../Widgets/DepthLadderWidget'
import SentinelPortalCard from '../../Common/SentinelPortalCard'
import { deriveSentinelIntel, extractUnderlyingRoot } from '../../../utils/sentinelIntel'

/**
 * TbtOrderFlowPanel — Level-3 50-Depth TBT Order Flow & 15-Slot Governor.
 */
export default function TbtOrderFlowPanel({
  tbt = {},
  onRefreshTbt,
  onSwitchToDepthRadar,
  onOpenOrderTicket,
  onNavigate,
}) {
  const port = useChatStore((s) => s.port)
  const addToast = useToastStore((s) => s.addToast)

  const [newTbtSymbol, setNewTbtSymbol] = useState('')
  const [actionInProgress, setActionInProgress] = useState('')
  const [showSentinelGuide, setShowSentinelGuide] = useState(false)
  const [hoveredSentinel, setHoveredSentinel] = useState(null)
  const [selectedSlotSymbol, setSelectedSlotSymbol] = useState(null)

  useEffect(() => {
    const handleDismiss = () => setHoveredSentinel(null)
    window.addEventListener('scroll', handleDismiss, true)
    window.addEventListener('resize', handleDismiss)
    return () => {
      window.removeEventListener('scroll', handleDismiss, true)
      window.removeEventListener('resize', handleDismiss)
    }
  }, [])

  const isTbtStandby =
    tbt.session_state === 'STANDBY_EOD' ||
    tbt.session_state === 'STANDBY_PREMARKET' ||
    ['COMMODITY_CDS', 'OFF_MARKET'].includes(tbt.current_session)

  const uncoveredExposures = Array.isArray(tbt.uncovered_exposure_symbols)
    ? tbt.uncovered_exposure_symbols
    : []

  const handleEvictTbtSlot = async (symbol) => {
    try {
      setActionInProgress(`evict_${symbol}`)
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-evict`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol, cooldown_seconds: 300 }),
      })
      if (res.ok) {
        addToast({
          title: 'TBT Slot Evicted',
          message: `Evicted ${symbol} from 15-slot TBT depth. 5-min cooldown active.`,
          type: 'success',
        })
        onRefreshTbt?.()
      } else {
        const err = await res.json().catch(() => ({}))
        addToast({ title: 'Eviction Failed', message: err.detail || 'Could not evict symbol', type: 'error' })
      }
    } catch (e) {
      addToast({ title: 'Eviction Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleRebalanceTbt = async () => {
    try {
      setActionInProgress('rebalance_tbt')
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-rebalance`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      if (res.ok) {
        const json = await res.json()
        addToast({
          title: 'TBT Grid Rebalanced',
          message: `Re-evaluated ATM strikes; cleansed ${json.cleansed_scouts_count || 0} stale scouts.`,
          type: 'success',
        })
        onRefreshTbt?.()
      }
    } catch (e) {
      addToast({ title: 'Rebalance Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleSetTbtFocus = async (focus) => {
    try {
      setActionInProgress('focus_tbt')
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-focus`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ focus: focus || null }),
      })
      if (res.ok) {
        addToast({
          title: 'TBT Focus Updated',
          message: `Primary TBT depth focus set to ${focus || 'Multi-Index Balanced'}.`,
          type: 'info',
        })
        onRefreshTbt?.()
      }
    } catch (e) {
      addToast({ title: 'Focus Update Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleManualTbtSubscribe = async (e) => {
    if (e) e.preventDefault()
    if (!newTbtSymbol.trim()) return
    const sym = newTbtSymbol.trim().toUpperCase()
    try {
      setActionInProgress('sub_tbt')
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-subscribe`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbols: [sym] }),
      })
      if (res.ok) {
        addToast({
          title: 'Symbol Subscribed',
          message: `Registered ${sym} to TBT 50-depth stream.`,
          type: 'success',
        })
        setNewTbtSymbol('')
        onRefreshTbt?.()
      } else {
        const err = await res.json().catch(() => ({}))
        addToast({ title: 'Subscribe Failed', message: err.detail || 'Could not subscribe symbol', type: 'error' })
      }
    } catch (e) {
      addToast({ title: 'Subscribe Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleClearTbtCooldowns = async (symbol = null) => {
    try {
      setActionInProgress('clear_tbt_cooldowns')
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-clear-cooldowns`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(symbol ? { symbol } : {}),
      })
      if (res.ok) {
        addToast({
          title: 'Cooldowns Cleared',
          message: symbol ? `Cleared cooldown for ${symbol}` : 'Cleared all active eviction cooldowns.',
          type: 'success',
        })
        onRefreshTbt?.()
      } else {
        const err = await res.json().catch(() => ({}))
        addToast({ title: 'Clear Failed', message: err.detail || 'Could not clear cooldowns', type: 'error' })
      }
    } catch (e) {
      addToast({ title: 'Clear Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const slots = Array.isArray(tbt.slots) ? tbt.slots : []
  const closeDisplay = tbt.schedule?.cash_close || tbt.schedule?.derivative_close || null

  return (
    <div className="flex-1 min-h-0 overflow-y-auto space-y-3 pr-0.5">
      {/* Header Control Strip */}
      <div className="p-3 rounded-xl border border-border bg-panel flex flex-col md:flex-row md:items-center justify-between gap-2.5">
        <div>
          <div className="flex items-center gap-2 flex-wrap">
            <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-text flex items-center gap-1.5">
              <span>⚡</span> Level-3 50-Depth TBT Order Flow Governor
            </h3>
            <span
              className="px-2 py-0.5 rounded font-mono text-[10px] font-bold uppercase border"
              style={{
                background: (tbt.active_total || 0) >= 15 ? 'rgba(255,79,123,0.15)' : 'rgba(0,214,143,0.12)',
                borderColor: (tbt.active_total || 0) >= 15 ? 'var(--color-rose)' : 'var(--color-emerald)',
                color: (tbt.active_total || 0) >= 15 ? 'var(--color-rose)' : 'var(--color-emerald)',
              }}
            >
              ● {tbt.active_total || 0} / 15 SLOTS
            </span>
            <span className="px-2 py-0.5 rounded font-mono text-[10px] bg-elevated border border-border text-muted">
              Session: {tbt.current_session || 'EQUITY_NFO'}
            </span>
            {isTbtStandby && (
              <span className="px-2 py-0.5 rounded font-mono text-[10px] bg-gold/15 border border-gold/40 text-gold font-bold">
                {tbt.session_state === 'STANDBY_PREMARKET' ? '🌅 STANDBY (PRE-MKT)' : '🌙 STANDBY (EOD)'}
              </span>
            )}
          </div>
          <p className="text-[11px] font-mono text-muted mt-0.5">
            Fyers physical 15-slot DOM cap (NSE/NFO; BSE uses 5-depth WS) • 50-level OBI • Fortress Wall & Spoof Trap Sentinel
          </p>
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <div className="flex items-center gap-1.5 bg-elevated border border-border rounded-lg px-2 py-1">
            <span className="text-[10px] font-mono font-bold text-muted uppercase">Focus:</span>
            <select
              value={tbt.primary_focus || ''}
              onChange={(e) => handleSetTbtFocus(e.target.value)}
              disabled={actionInProgress === 'focus_tbt' || isTbtStandby}
              className="bg-transparent text-xs font-mono font-bold text-text outline-none cursor-pointer disabled:opacity-50"
            >
              <option value="" className="bg-panel text-text">Multi-Index Balanced</option>
              <option value="NIFTY" className="bg-panel text-text">NIFTY (ATM ± 2 Wings)</option>
              <option value="BANKNIFTY" className="bg-panel text-text">BANKNIFTY</option>
              <option value="SENSEX" className="bg-panel text-text">SENSEX</option>
              <option value="MIDCPNIFTY" className="bg-panel text-text">MIDCPNIFTY</option>
            </select>
          </div>

          <button
            type="button"
            onClick={() => setShowSentinelGuide(!showSentinelGuide)}
            className={`px-2.5 py-1 rounded-lg text-xs font-mono font-bold border cursor-pointer ${
              showSentinelGuide
                ? 'bg-amber/20 border-amber text-amber'
                : 'bg-elevated hover:bg-highlight border-border text-text'
            }`}
          >
            💡 {showSentinelGuide ? 'Hide Guide' : 'Sentinel Guide'}
          </button>

          <button
            type="button"
            onClick={handleRebalanceTbt}
            disabled={actionInProgress === 'rebalance_tbt' || isTbtStandby}
            className="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer disabled:opacity-50"
          >
            🔄 {actionInProgress === 'rebalance_tbt' ? 'Rebalancing…' : 'Force Rebalance'}
          </button>
        </div>
      </div>

      {/* Uncovered Exposure Diagnostic Alert */}
      {(uncoveredExposures.length > 0 || tbt.exposure_subscription_coverage === 'INCOMPLETE') && (
        <div className="p-3 rounded-xl border border-rose/50 bg-rose/10 flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
          <div>
            <span className="font-bold text-rose uppercase">
              ⚠️ Uncovered Active Exposure ({uncoveredExposures.length})
            </span>
            <p className="text-[11px] text-text-dim mt-0.5">
              Exposure symbols exceed or await TBT slot allocation: {uncoveredExposures.join(', ') || 'See capacity diagnostics'}.
            </p>
          </div>
          <button
            type="button"
            onClick={handleRebalanceTbt}
            className="px-2.5 py-1 rounded bg-rose/20 border border-rose/40 text-rose font-bold cursor-pointer"
          >
            Prioritize Exposure Slots
          </button>
        </div>
      )}

      {/* EOD Standby Banner */}
      {isTbtStandby && (
        <div className="p-3 rounded-xl border border-gold/40 bg-gold/10 flex flex-col md:flex-row md:items-center justify-between gap-3 text-xs font-mono">
          <div className="flex items-center gap-3">
            <span className="text-xl">🌙</span>
            <div>
              <div className="font-bold text-gold text-xs uppercase tracking-wide flex items-center gap-2">
                <span>Versova L3 TBT Standby Mode (EOD)</span>
                {closeDisplay && (
                  <span className="px-1.5 py-0.2 rounded text-[10px] bg-gold/20 text-gold border border-gold/30">
                    CLOSED {closeDisplay}
                  </span>
                )}
              </div>
              <p className="text-muted text-[11px] mt-0.5">
                {tbt.session_note || 'NSE Equity & F&O closed. Versova TBT socket is in standby mode.'}
              </p>
            </div>
          </div>
          {onSwitchToDepthRadar && (
            <button
              type="button"
              onClick={onSwitchToDepthRadar}
              className="px-3 py-1.5 rounded-lg text-xs font-mono font-bold bg-sapphire/20 hover:bg-sapphire/30 text-sapphire border border-sapphire/40 cursor-pointer whitespace-nowrap shrink-0"
            >
              🌊 Switch to Live L2 Depth Radar →
            </button>
          )}
        </div>
      )}

      {/* Quota Summary + Quick Allocate */}
      <div className="grid grid-cols-2 md:grid-cols-6 gap-2">
        <div className="p-2 rounded-xl border border-border bg-elevated text-center">
          <span className="text-[10px] font-mono text-muted block uppercase font-bold">Total</span>
          <span className="text-sm font-mono font-black text-text">{tbt.active_total || 0} / 15</span>
        </div>
        <div className="p-2 rounded-xl border border-border bg-elevated text-center">
          <span className="text-[10px] font-mono text-sapphire block uppercase font-bold">In-Flight</span>
          <span className="text-sm font-mono font-black text-sapphire">{(tbt.in_flight || []).length}</span>
        </div>
        <div className="p-2 rounded-xl border border-border bg-elevated text-center">
          <span className="text-[10px] font-mono text-purple block uppercase font-bold">Core Grid</span>
          <span className="text-sm font-mono font-black text-purple">{(tbt.core_grid || []).length}</span>
        </div>
        <div className="p-2 rounded-xl border border-border bg-elevated text-center">
          <span className="text-[10px] font-mono text-gold block uppercase font-bold">Expiry</span>
          <span className="text-sm font-mono font-black text-gold">{(tbt.todays_expiry || []).length}</span>
        </div>
        <div className="p-2 rounded-xl border border-border bg-elevated text-center">
          <span className="text-[10px] font-mono text-emerald block uppercase font-bold">Scouts</span>
          <span className="text-sm font-mono font-black text-emerald">{(tbt.scout || []).length}</span>
        </div>
        <div className="p-2 rounded-xl border border-border bg-elevated text-center">
          <span className="text-[10px] font-mono text-muted block uppercase font-bold">Free</span>
          <span className="text-sm font-mono font-black text-emerald">{tbt.free_slots ?? (15 - (tbt.active_total || 0))}</span>
        </div>
      </div>

      <form onSubmit={handleManualTbtSubscribe} className="p-2.5 rounded-xl border border-border bg-panel flex items-center gap-2">
        <span className="text-xs font-mono text-muted font-bold whitespace-nowrap">⚡ Allocate Slot:</span>
        <input
          type="text"
          placeholder={
            isTbtStandby
              ? 'TBT in EOD standby • Use L2 Depth Radar for live MCX depth'
              : 'e.g. NSE:NIFTY26DEC24500CE or NSE:RELIANCE-EQ'
          }
          value={newTbtSymbol}
          onChange={(e) => setNewTbtSymbol(e.target.value)}
          disabled={isTbtStandby}
          className="flex-1 px-3 py-1 rounded-lg text-xs font-mono bg-surface border border-border text-text placeholder-muted/60 outline-none focus:border-gold disabled:opacity-50"
        />
        <button
          type="submit"
          disabled={isTbtStandby || !newTbtSymbol.trim() || actionInProgress === 'sub_tbt'}
          className="px-3 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer disabled:opacity-50"
        >
          {actionInProgress === 'sub_tbt' ? 'Subscribing…' : '+ Allocate'}
        </button>
      </form>

      {/* Active Cooldowns */}
      {Object.keys(tbt.cooldowns || {}).length > 0 && (
        <div className="p-2.5 rounded-xl border border-gold/30 bg-gold/5 flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-gold font-bold">⏳ Active Eviction Cooldowns:</span>
            {Object.entries(tbt.cooldowns).map(([sym, remSec]) => (
              <span key={sym} className="px-2 py-0.5 rounded bg-surface border border-border text-muted inline-flex items-center gap-1.5">
                <span>{sym} ({Math.ceil(remSec)}s)</span>
                <button
                  type="button"
                  onClick={() => handleClearTbtCooldowns(sym)}
                  className="text-[10px] text-muted hover:text-rose cursor-pointer font-bold"
                >
                  ✕
                </button>
              </span>
            ))}
          </div>
          <button
            type="button"
            onClick={() => handleClearTbtCooldowns(null)}
            disabled={actionInProgress === 'clear_tbt_cooldowns'}
            className="px-2 py-1 rounded bg-elevated hover:bg-highlight border border-border text-[11px] font-bold text-text cursor-pointer"
          >
            ⚡ Clear All
          </button>
        </div>
      )}

      {/* Sentinel Decision Guide */}
      {showSentinelGuide && (
        <div className="p-3.5 rounded-xl border border-amber/30 bg-amber/5 space-y-2.5 font-mono text-xs">
          <div className="flex items-center justify-between border-b border-amber/20 pb-1.5">
            <h4 className="font-bold text-amber text-xs uppercase tracking-wide">
              💡 TBT Microstructure Sentinel Decision Guide
            </h4>
            <button
              type="button"
              onClick={() => setShowSentinelGuide(false)}
              className="text-xs text-muted hover:text-text cursor-pointer"
            >
              ✕ Close
            </button>
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-2.5">
            <div className="p-2.5 rounded-lg border border-emerald/30 bg-emerald/5 space-y-1">
              <div className="text-emerald font-bold text-xs uppercase">🛡️ Demand Floor</div>
              <p className="text-[11px] text-text/80 font-sans">Institutional bids (≥15% depth) holding &gt;15s without cancelling.</p>
            </div>
            <div className="p-2.5 rounded-lg border border-rose/30 bg-rose/5 space-y-1">
              <div className="text-rose font-bold text-xs uppercase">🏰 Supply Ceiling</div>
              <p className="text-[11px] text-text/80 font-sans">Immovable ask wall (≥15% depth) capping upside &gt;15s.</p>
            </div>
            <div className="p-2.5 rounded-lg border border-amber/30 bg-amber/5 space-y-1">
              <div className="text-amber font-bold text-xs uppercase">⚠️ Bid Spoof Trap</div>
              <p className="text-[11px] text-text/80 font-sans">Large resting bid vanished as spot neared within 0.15%.</p>
            </div>
            <div className="p-2.5 rounded-lg border border-sapphire/30 bg-sapphire/5 space-y-1">
              <div className="text-sapphire font-bold text-xs uppercase">🚀 Ask Spoof Squeeze</div>
              <p className="text-[11px] text-text/80 font-sans">Fake overhead sell wall pulled as price approached; shorts squeeze.</p>
            </div>
          </div>
        </div>
      )}

      {/* Slots Table + Optional Live DOM Dock */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 items-start">
        <div
          className={`${
            selectedSlotSymbol ? 'lg:col-span-8' : 'lg:col-span-12'
          } p-3 rounded-xl border border-border bg-panel space-y-2`}
        >
          <div className="flex items-center justify-between">
            <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-muted">
              Active 15-Slot L3 Market Depth Allocations
            </h3>
            <span className="text-[11px] font-mono text-muted">Click any row to inspect DOM ladder</span>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-xs font-mono text-left">
              <thead>
                <tr className="border-b border-border text-muted text-[10px] uppercase">
                  <th className="py-2 px-2">Slot</th>
                  <th className="px-2">Instrument</th>
                  <th className="px-2">Role</th>
                  <th className="px-2">Held</th>
                  <th className="px-2">Freshness</th>
                  <th className="px-2 text-right">LTP</th>
                  <th className="px-2 text-center">OBI-50</th>
                  <th className="px-2">Sentinel Bias</th>
                  <th className="px-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/40">
                {slots.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="py-6 text-center text-muted">
                      No active TBT subscriptions. Click Force Rebalance or allocate a contract above.
                    </td>
                  </tr>
                ) : (
                  slots.map((slot) => {
                    const isStale = slot.is_stale
                    const depthSource = String(slot.depth_source || 'LIVE').toUpperCase()
                    const isL1OrPending =
                      depthSource === 'PENDING_TBT' || depthSource === 'WS_L1' || depthSource === 'UNAVAILABLE'
                    const isL2Proxy = depthSource === 'DATA_SOCKET_5L'
                    const obi = Number(slot.obi_50 || 0)
                    const intel = deriveSentinelIntel(slot)
                    const rootSym = extractUnderlyingRoot(slot.symbol)
                    const isSel = selectedSlotSymbol === slot.symbol
                    const durationStr =
                      slot.duration_seconds < 60
                        ? `${Math.round(slot.duration_seconds)}s`
                        : slot.duration_seconds < 3600
                          ? `${Math.floor(slot.duration_seconds / 60)}m`
                          : `${Math.floor(slot.duration_seconds / 3600)}h`
                    const freshStr = isL1OrPending
                      ? 'Awaiting'
                      : slot.last_packet_age_seconds === null
                        ? 'Awaiting'
                        : slot.last_packet_age_seconds < 1.0
                          ? `${Math.round(slot.last_packet_age_seconds * 1000)}ms`
                          : `${Math.round(slot.last_packet_age_seconds)}s`
                    const freshDisplay =
                      isL2Proxy && !isStale && freshStr !== 'Awaiting' ? `5L · ${freshStr}` : freshStr
                    const freshColor = isL1OrPending
                      ? 'var(--color-muted, #64748b)'
                      : isStale
                        ? 'var(--color-rose)'
                        : isL2Proxy
                          ? 'var(--color-gold)'
                          : 'var(--color-emerald)'
                    const obiDisplay = isL1OrPending
                      ? '—'
                      : isL2Proxy
                        ? `5L: ${obi > 0 ? `+${obi.toFixed(2)}` : obi.toFixed(2)}`
                        : obi > 0
                          ? `+${obi.toFixed(2)}`
                          : obi.toFixed(2)
                    const obiColor = isL1OrPending
                      ? 'var(--color-muted, #64748b)'
                      : isL2Proxy
                        ? 'var(--color-gold)'
                        : obi > 0.15
                          ? 'var(--color-emerald)'
                          : obi < -0.15
                            ? 'var(--color-rose)'
                            : 'var(--color-text)'

                    return (
                      <tr
                        key={slot.symbol}
                        onClick={() => setSelectedSlotSymbol(isSel ? null : slot.symbol)}
                        className={`cursor-pointer transition-colors ${
                          isSel ? 'bg-elevated border-l-2 border-l-gold' : 'hover:bg-elevated/40'
                        }`}
                      >
                        <td className="py-2 px-2 text-muted font-bold">#{String(slot.slot_number).padStart(2, '0')}</td>
                        <td className="px-2 font-bold text-text">{slot.symbol}</td>
                        <td className="px-2">
                          <span className="px-1.5 py-0.5 rounded text-[10px] font-bold uppercase border border-border bg-surface text-text-dim">
                            {String(slot.role || '').replace(/_/g, ' ')}
                          </span>
                        </td>
                        <td className="px-2 text-muted">{durationStr}</td>
                        <td className="px-2 font-bold" style={{ color: freshColor }}>
                          {freshDisplay}
                        </td>
                        <td className="px-2 text-right font-bold text-text">
                          {slot.ltp ? `₹${Number(slot.ltp).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : '—'}
                        </td>
                        <td
                          className="px-2 text-center font-bold"
                          style={{
                            color: obiColor,
                          }}
                        >
                          {obiDisplay}
                        </td>
                        <td
                          className="px-2 py-1.5 relative group/sentinel"
                          onMouseEnter={(e) => setHoveredSentinel({ intel, rect: e.currentTarget.getBoundingClientRect() })}
                          onMouseLeave={() => setHoveredSentinel(null)}
                          data-testid={`tbt-sentinel-cell-${slot.symbol}`}
                        >
                          <span className="px-1.5 py-0.5 rounded border border-border bg-surface text-[10px] font-bold">
                            {intel.badge}
                          </span>
                        </td>
                        <td className="px-2 text-right whitespace-nowrap">
                          <div className="inline-flex items-center gap-1">
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation()
                                onNavigate?.(rootSym, 'options')
                              }}
                              className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-violet/15 border border-violet/40 text-violet cursor-pointer"
                            >
                              Chain
                            </button>
                            <button
                              type="button"
                              onClick={(e) => {
                                e.stopPropagation()
                                handleEvictTbtSlot(slot.symbol)
                              }}
                              disabled={actionInProgress === `evict_${slot.symbol}`}
                              className="px-2 py-0.5 rounded text-[10px] font-bold bg-rose/15 hover:bg-rose/25 text-rose border border-rose/30 cursor-pointer"
                            >
                              {actionInProgress === `evict_${slot.symbol}` ? '…' : '✕ Evict'}
                            </button>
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

        {selectedSlotSymbol && (
          <div className="lg:col-span-4 rounded-xl border border-border bg-panel p-3 space-y-2.5">
            <div className="flex items-center justify-between pb-1.5 border-b border-border">
              <span className="text-xs font-mono font-bold text-text">{selectedSlotSymbol}</span>
              <button
                type="button"
                onClick={() => setSelectedSlotSymbol(null)}
                className="px-2 py-0.5 rounded text-xs bg-elevated border border-border text-muted hover:text-text cursor-pointer"
              >
                ✕
              </button>
            </div>
            <DepthLadderWidget
              symbol={selectedSlotSymbol}
              compact={true}
              onPriceSelect={(p) => onOpenOrderTicket?.({ symbol: selectedSlotSymbol, price: p })}
            />
          </div>
        )}
      </div>

      <SentinelPortalCard hoveredSentinel={hoveredSentinel} />
    </div>
  )
}
