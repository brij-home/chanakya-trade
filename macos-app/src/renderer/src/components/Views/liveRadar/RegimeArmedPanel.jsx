import { useState, useEffect, useCallback } from 'react'
import { useChatStore, getBaseUrl } from '../../../store/chatStore'
import { createVisibilityInterval } from '../../../utils/visibilityPoll'
import { extractUnderlyingRoot } from '../../../utils/sentinelIntel'

/**
 * RegimeArmedPanel — Live Intraday Regime (MarketDynamicsGovernor + 3Cs)
 * paired with the Causal Armed Radar (WATCH -> ARMED -> TRIGGERED -> VETOED).
 *
 * Truthfulness invariant: Missing India VIX MUST display UNAVAILABLE (never fallback 14.0).
 */
export default function RegimeArmedPanel({ onOpenOrderTicket, onPromoteTbt, onNavigate }) {
  const port = useChatStore((s) => s.port)

  const [dynamicsData, setDynamicsData] = useState(null)
  const [hierarchical3CsData, setHierarchical3CsData] = useState(null)
  const [dynamicsLoading, setDynamicsLoading] = useState(false)
  const [lookupSymbol, setLookupSymbol] = useState('')
  const [lookupResult, setLookupResult] = useState(null)
  const [lookup3Cs, setLookup3Cs] = useState(null)
  const [lookupLoading, setLookupLoading] = useState(false)

  const [armedItems, setArmedItems] = useState([])
  const [stageFilter, setStageFilter] = useState('ALL')
  const [eventShield, setEventShield] = useState(null)
  const [feedWatchdog, setFeedWatchdog] = useState(null)

  const fetchAll = useCallback(async () => {
    if (!port) return
    setDynamicsLoading(true)
    const base = getBaseUrl(port)
    const stageQs = stageFilter !== 'ALL' ? `?stage=${encodeURIComponent(stageFilter)}` : ''
    try {
      const [resDyn, res3Cs, resArmed, resShield, resWatch] = await Promise.allSettled([
        fetch(`${base}/api/market/dynamics?symbol=NIFTY`, { signal: AbortSignal.timeout(4500) }),
        fetch(`${base}/api/pipeline/hierarchical-market-context?symbol=NIFTY`, {
          signal: AbortSignal.timeout(4500),
        }),
        fetch(`${base}/skills/quant/armed-radar${stageQs}`, { signal: AbortSignal.timeout(4500) }),
        fetch(`${base}/api/market/event-shield`, { signal: AbortSignal.timeout(4500) }),
        fetch(`${base}/api/market/feed-watchdog`, { signal: AbortSignal.timeout(4500) }),
      ])

      if (resDyn.status === 'fulfilled' && resDyn.value.ok) {
        setDynamicsData(await resDyn.value.json())
      }
      if (res3Cs.status === 'fulfilled' && res3Cs.value.ok) {
        const json = await res3Cs.value.json()
        setHierarchical3CsData(json?.market_context_3cs || null)
      }
      if (resArmed.status === 'fulfilled' && resArmed.value.ok) {
        const json = await resArmed.value.json()
        const body = json?.data !== undefined ? json.data : json
        setArmedItems(Array.isArray(body?.items) ? body.items : [])
      }
      if (resShield.status === 'fulfilled' && resShield.value.ok) {
        setEventShield(await resShield.value.json())
      }
      if (resWatch.status === 'fulfilled' && resWatch.value.ok) {
        setFeedWatchdog(await resWatch.value.json())
      }
    } catch (_) {
      // Fail closed cleanly
    } finally {
      setDynamicsLoading(false)
    }
  }, [port, stageFilter])

  useEffect(() => {
    fetchAll()
    return createVisibilityInterval(fetchAll, 5000)
  }, [fetchAll])

  const handleLookup = async (e) => {
    e?.preventDefault()
    const sym = (lookupSymbol || '').trim().toUpperCase()
    if (!sym || !port) return
    setLookupLoading(true)
    const base = getBaseUrl(port)
    try {
      const [resDyn, res3Cs] = await Promise.allSettled([
        fetch(`${base}/api/market/dynamics?symbol=${encodeURIComponent(sym)}`, {
          signal: AbortSignal.timeout(4000),
        }),
        fetch(`${base}/api/pipeline/hierarchical-market-context?symbol=${encodeURIComponent(sym)}`, {
          signal: AbortSignal.timeout(4000),
        }),
      ])
      if (resDyn.status === 'fulfilled' && resDyn.value.ok) {
        setLookupResult(await resDyn.value.json())
      }
      if (res3Cs.status === 'fulfilled' && res3Cs.value.ok) {
        const j = await res3Cs.value.json()
        setLookup3Cs(j?.market_context_3cs || null)
      }
    } catch (_) {
    } finally {
      setLookupLoading(false)
    }
  }

  const dyn = dynamicsData || {}
  const sched = dyn.schedule || {}
  const activeDisplay = lookupResult || dyn
  const calib = activeDisplay.calibration || activeDisplay.sample_index_calibration || {}
  const activeSym = activeDisplay.target_symbol || 'NIFTY'

  const phase = dyn.current_phase || 'UNKNOWN'
  const rawVix = dyn.india_vix
  const hasLiveVix = typeof rawVix === 'number' && Number.isFinite(rawVix) && rawVix > 0
  const volRegime = hasLiveVix ? dyn.volatility_regime || 'UNKNOWN' : 'UNAVAILABLE'

  const sqCutoff = sched.squareoff_cutoff || 'Rule Schedule'
  const derivClose = sched.derivative_close || 'Rule Schedule'
  const phaseLabels = {
    OPENING_AUCTION_DISCOVERY: {
      label: 'Opening Auction & Discovery',
      time: '09:15 – 09:45 IST',
      desc: 'Price discovery, wide spreads, high volume hurdle (2.5x).',
    },
    MORNING_INSTITUTIONAL_EXPANSION: {
      label: 'Morning Institutional Expansion',
      time: '09:45 – 11:30 IST',
      desc: 'Prime directional momentum, optimal for ORB and trend continuation.',
    },
    MIDDAY_MEAN_REVERSION_CHOP: {
      label: 'Midday Mean Reversion Chop',
      time: '11:30 – 13:15 IST',
      desc: 'Theta trap for option buyers. Breakouts suppressed; VWAP/CPR fades favored.',
    },
    AFTERNOON_TREND_IGNITION: {
      label: 'Afternoon Trend Ignition',
      time: '13:15 – 14:45 IST',
      desc: 'Secondary momentum thrusts, gamma blasts on volume surge.',
    },
    EXPIRY_0DTE_GAMMA_UNPIN: {
      label: '0DTE Gamma & Unpin Window',
      time: `14:45 – ${sqCutoff}`,
      desc: 'Late-session gamma acceleration; watch squareoff cutoff and stock quarantine.',
    },
    SESSION_MOC_HARDBOARD_CUTOFF: {
      label: 'MOC Entry Freeze Cutoff',
      time: `${sqCutoff} – ${derivClose}`,
      desc: 'New intraday entry freeze; risk-off trailing and CAS transition window.',
    },
    OFF_MARKET_POSTCLOSE: {
      label: 'Off-Market Post-Close',
      time: `${derivClose} – 09:00 IST`,
      desc: 'Domestic equity/NFO session closed; zero new intraday entries.',
    },
    OFF_MARKET_PREOPEN: {
      label: 'Pre-Open Auction',
      time: '09:00 – 09:15 IST',
      desc: 'Pre-market order matching; entries suppressed.',
    },
  }
  const currentPhaseInfo = phaseLabels[phase] || { label: phase, time: '—', desc: 'Active market phase' }

  const active3Cs = lookup3Cs || hierarchical3CsData || {}
  const c1 = active3Cs.c1_customers_order_flow || {}
  const c2 = active3Cs.c2_competitors_intermarket || {}
  const c3 = active3Cs.c3_company_asset_mechanics || {}

  return (
    <div className="flex-1 min-h-0 overflow-y-auto space-y-3 pr-0.5">
      {/* Live Regime & Schedule Banner */}
      <div className="p-3 rounded-xl border border-border bg-panel space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/50 pb-2">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-lg">🧭</span>
            <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-text">
              Intraday Market Dynamics Governor & Schedule
            </h3>
            {sched.cash_close && (
              <span className="px-2 py-0.5 rounded font-mono text-[10px] bg-elevated border border-border text-muted">
                Cash Close: {sched.cash_close} • NFO Close: {sched.derivative_close}
              </span>
            )}
            {sched.is_cas_window && (
              <span className="px-2 py-0.5 rounded font-mono text-[10px] font-bold bg-sky-500/15 text-sky-400 border border-sky-500/30">
                CAS WINDOW: {sched.cas_phase}
              </span>
            )}
          </div>
          <button
            type="button"
            onClick={fetchAll}
            disabled={dynamicsLoading}
            className="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer"
          >
            {dynamicsLoading ? 'Refreshing…' : '🔄 Refresh'}
          </button>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5">
          <div className="p-2.5 rounded-lg border border-border bg-elevated space-y-0.5">
            <span className="text-[10px] font-mono text-muted block uppercase">Session Phase</span>
            <span className="text-xs font-mono font-bold text-gold block truncate">
              {currentPhaseInfo.label}
            </span>
            <span className="text-[11px] font-mono text-muted block">{currentPhaseInfo.time}</span>
          </div>

          <div className="p-2.5 rounded-lg border border-border bg-elevated space-y-0.5">
            <span className="text-[10px] font-mono text-muted block uppercase">
              Volatility Regime (India VIX)
            </span>
            <div className="flex items-center gap-2">
              <span className="text-xs font-mono font-bold text-text">
                {hasLiveVix ? rawVix.toFixed(2) : 'UNAVAILABLE'}
              </span>
              <span
                className={`px-1.5 py-0.2 rounded text-[10px] font-bold ${
                  !hasLiveVix
                    ? 'bg-rose-500/15 text-rose-400'
                    : volRegime === 'LOW_VIX'
                      ? 'bg-sky-500/15 text-sky-400'
                      : volRegime === 'NORMAL_VIX'
                        ? 'bg-emerald-500/15 text-emerald-400'
                        : volRegime === 'ELEVATED_VIX'
                          ? 'bg-amber-500/15 text-amber-400'
                          : 'bg-rose-500/15 text-rose-400'
                }`}
              >
                {volRegime}
              </span>
            </div>
            <span className="text-[11px] font-mono text-muted block">
              SL ATR Mult: {calib.atr_sl_multiplier ? `${Number(calib.atr_sl_multiplier).toFixed(2)}x` : '—'}
            </span>
          </div>

          <div className="p-2.5 rounded-lg border border-border bg-elevated space-y-0.5">
            <span className="text-[10px] font-mono text-muted block uppercase">Vehicle Mandate</span>
            <span className="text-xs font-mono font-bold text-sapphire block truncate">
              {calib.preferred_vehicle || 'UNAVAILABLE'}
            </span>
            <span className="text-[11px] font-mono text-muted block truncate">
              Mandate: {calib.mandate || 'UNKNOWN'}
            </span>
          </div>

          <div className="p-2.5 rounded-lg border border-border bg-elevated space-y-0.5">
            <span className="text-[10px] font-mono text-muted block uppercase">Regime Gates</span>
            <div className="flex items-center gap-2 text-xs font-mono">
              <span>Breakouts:</span>
              <span className={calib.is_breakout_allowed ? 'text-emerald font-bold' : 'text-rose font-bold'}>
                {calib.is_breakout_allowed == null
                  ? 'UNAVAILABLE'
                  : calib.is_breakout_allowed
                    ? 'ALLOWED'
                    : 'VETOED'}
              </span>
            </div>
            <div className="flex items-center gap-2 text-xs font-mono">
              <span>Mean-Rev:</span>
              <span className={calib.is_mean_reversion_favored ? 'text-emerald font-bold' : 'text-muted'}>
                {calib.is_mean_reversion_favored ? 'FAVORED' : 'NEUTRAL'}
              </span>
            </div>
          </div>
        </div>

        <div className="p-2 rounded-lg border border-border/40 bg-elevated/40 text-[11px] font-mono text-text/80 flex items-center gap-2 flex-wrap">
          <span className="text-gold">ℹ</span>
          <span>{currentPhaseInfo.desc}</span>
          {calib.stock_options_quarantined && (
            <span className="ml-auto px-2 py-0.5 rounded text-[10px] font-bold bg-amber-500/15 text-amber-400 border border-amber-500/30">
              ⚠️ SEBI Expiry Physical Delivery Quarantine Active
            </span>
          )}
        </div>
      </div>

      {/* Causal Armed Radar (Live Signal Staging) */}
      <div className="p-3 rounded-xl border border-border bg-panel space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <span className="text-xs font-mono font-bold uppercase tracking-wider text-text">
              🎯 Causal Armed Radar ({armedItems.length})
            </span>
            <span className="text-[10px] font-mono text-muted ml-2">
              WATCH → ARMED → TRIGGERED → VETOED
            </span>
          </div>
          <div className="flex gap-1">
            {['ALL', 'WATCH', 'ARMED', 'TRIGGERED', 'VETOED'].map((st) => (
              <button
                key={st}
                type="button"
                onClick={() => setStageFilter(st)}
                className={`px-2 py-0.5 rounded text-[10px] font-mono border cursor-pointer ${
                  stageFilter === st
                    ? 'border-gold text-gold bg-gold/15 font-bold'
                    : 'border-border text-muted hover:text-text'
                }`}
              >
                {st}
              </button>
            ))}
          </div>
        </div>

        {armedItems.length === 0 ? (
          <div className="text-xs font-mono text-muted py-4 text-center border border-dashed border-border rounded-lg">
            No symbols currently staged in {stageFilter} state.
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-xs font-mono tabular-nums text-left">
              <thead>
                <tr className="text-[10px] uppercase text-muted border-b border-border">
                  <th className="py-1.5 px-2">Symbol</th>
                  <th className="py-1.5 px-2">Stage</th>
                  <th className="py-1.5 px-2">Direction</th>
                  <th className="py-1.5 px-2">Anchor</th>
                  <th className="py-1.5 px-2 text-right">Dist ATR</th>
                  <th className="py-1.5 px-2 text-center">TBT Scout</th>
                  <th className="py-1.5 px-2 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/40">
                {armedItems.slice(0, 30).map((it) => {
                  const rootSym = extractUnderlyingRoot(it.symbol)
                  return (
                    <tr key={`${it.symbol}-${it.anchor_name}`} className="hover:bg-elevated/50">
                      <td className="py-1.5 px-2 font-bold text-text">{it.symbol}</td>
                      <td className="py-1.5 px-2">
                        <span
                          className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                            it.stage === 'TRIGGERED'
                              ? 'bg-emerald/15 text-emerald'
                              : it.stage === 'ARMED'
                                ? 'bg-gold/15 text-gold'
                                : it.stage === 'VETOED'
                                  ? 'bg-rose/15 text-rose'
                                  : 'bg-elevated text-muted'
                          }`}
                        >
                          {it.stage}
                        </span>
                      </td>
                      <td
                        className="py-1.5 px-2 font-bold"
                        style={{
                          color: it.direction === 'BULLISH' ? 'var(--color-profit)' : 'var(--color-loss)',
                        }}
                      >
                        {it.direction}
                      </td>
                      <td className="py-1.5 px-2 text-muted">
                        {it.anchor_name} ({it.anchor_price})
                      </td>
                      <td className="py-1.5 px-2 text-right">{it.distance_atr}</td>
                      <td className="py-1.5 px-2 text-center">
                        {it.tbt_scout_promoted ? (
                          <span className="text-emerald font-bold">ACTIVE</span>
                        ) : (
                          <span className="text-muted">NO</span>
                        )}
                      </td>
                      <td className="py-1.5 px-2 text-right whitespace-nowrap">
                        <div className="inline-flex gap-1">
                          <button
                            type="button"
                            onClick={() => onNavigate?.(rootSym, 'terminal')}
                            className="px-1.5 py-0.5 rounded text-[10px] bg-elevated border border-border text-text cursor-pointer"
                          >
                            Term
                          </button>
                          <button
                            type="button"
                            onClick={() => onPromoteTbt?.(it.symbol)}
                            className="px-1.5 py-0.5 rounded text-[10px] bg-gold/15 border border-gold/40 text-gold cursor-pointer"
                          >
                            +TBT
                          </button>
                          {onOpenOrderTicket && (
                            <button
                              type="button"
                              onClick={() =>
                                onOpenOrderTicket({
                                  symbol: it.symbol,
                                  price: it.anchor_price || 0,
                                  side: it.direction === 'BEARISH' ? 'SELL' : 'BUY',
                                })
                              }
                              className="px-1.5 py-0.5 rounded text-[10px] bg-sapphire/20 border border-sapphire/40 text-sapphire cursor-pointer"
                            >
                              Order
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Symbol Calibration & 3Cs Context Inspector */}
      <div className="p-3 rounded-xl border border-border bg-panel space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h4 className="text-xs font-bold font-ui uppercase tracking-wider text-muted">
            Symbol Dynamic Calibration & 3Cs Context ({activeSym})
          </h4>
          <form onSubmit={handleLookup} className="flex items-center gap-2">
            <input
              type="text"
              value={lookupSymbol}
              onChange={(e) => setLookupSymbol(e.target.value)}
              placeholder="e.g. NIFTY, BANKNIFTY, RELIANCE"
              className="px-2.5 py-1 text-xs font-mono rounded-lg bg-elevated border border-border text-text focus:outline-none focus:border-gold w-48 uppercase"
            />
            <button
              type="submit"
              disabled={lookupLoading}
              className="px-3 py-1 rounded-lg text-xs font-mono font-bold bg-gold/15 text-gold border border-gold/40 hover:bg-gold/25 cursor-pointer"
            >
              {lookupLoading ? 'Inspecting…' : 'Inspect'}
            </button>
          </form>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2">
          <div className="p-2 rounded-lg bg-elevated border border-border/60">
            <span className="text-[10px] font-mono text-muted block uppercase">Min RVOL</span>
            <span className="text-xs font-mono font-bold text-text">
              {calib.min_required_rvol != null ? `${Number(calib.min_required_rvol).toFixed(2)}x` : '—'}
            </span>
          </div>
          <div className="p-2 rounded-lg bg-elevated border border-border/60">
            <span className="text-[10px] font-mono text-muted block uppercase">SL ATR Mult</span>
            <span className="text-xs font-mono font-bold text-text">
              {calib.atr_sl_multiplier != null ? `${Number(calib.atr_sl_multiplier).toFixed(2)}x` : '—'}
            </span>
          </div>
          <div className="p-2 rounded-lg bg-elevated border border-border/60">
            <span className="text-[10px] font-mono text-muted block uppercase">T1 / T2</span>
            <span className="text-xs font-mono font-bold text-emerald">
              +{Number(calib.target_1_rr ?? 2.0).toFixed(1)}R / +{Number(calib.target_2_rr ?? 3.5).toFixed(1)}R
            </span>
          </div>
          <div className="p-2 rounded-lg bg-elevated border border-border/60">
            <span className="text-[10px] font-mono text-muted block uppercase">Max Chase</span>
            <span className="text-xs font-mono font-bold text-gold">
              {Number(calib.max_chase_pct ?? 0.12).toFixed(2)}%
            </span>
          </div>
          <div className="p-2 rounded-lg bg-elevated border border-border/60">
            <span className="text-[10px] font-mono text-muted block uppercase">3Cs Context</span>
            <span className={`text-xs font-mono font-bold ${active3Cs.is_favorable ? 'text-emerald' : 'text-rose'}`}>
              {active3Cs.is_favorable ? 'FAVORABLE' : 'CHOP / RESTRICTED'}
            </span>
          </div>
          <div className="p-2 rounded-lg bg-elevated border border-border/60">
            <span className="text-[10px] font-mono text-muted block uppercase">Quarantine</span>
            <span className={`text-xs font-mono font-bold ${calib.stock_options_quarantined ? 'text-gold' : 'text-emerald'}`}>
              {calib.stock_options_quarantined ? 'FROZEN' : 'CLEAR'}
            </span>
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5 text-xs font-mono">
          <div className="p-2.5 rounded-lg border border-border/60 bg-elevated space-y-1">
            <div className="font-bold text-sapphire">1. Customers (Order Flow)</div>
            <div className="flex justify-between text-muted">
              <span>Participant OI:</span>
              <span className="text-text font-bold">{c1.participant_oi_bias || 'NEUTRAL'}</span>
            </div>
            <div className="flex justify-between text-muted">
              <span>OBI-50 / TOD-RVOL:</span>
              <span className="text-text">
                {(c1.obi_50_imbalance || 0).toFixed(2)} / {(c1.time_of_day_rvol || 1.0).toFixed(2)}x
              </span>
            </div>
          </div>

          <div className="p-2.5 rounded-lg border border-border/60 bg-elevated space-y-1">
            <div className="font-bold text-sky-400">2. Competitors (Macro & RRG)</div>
            <div className="flex justify-between text-muted">
              <span>Macro Posture:</span>
              <span className="text-text font-bold">{c2.macro_posture || 'NEUTRAL'}</span>
            </div>
            <div className="flex justify-between text-muted">
              <span>GIFT Gap / RRG:</span>
              <span className="text-gold">
                {(c2.gift_nifty_gap_pts || 0).toFixed(1)} pts • {c2.sector_rrg_quadrant || 'LEADING'}
              </span>
            </div>
          </div>

          <div className="p-2.5 rounded-lg border border-border/60 bg-elevated space-y-1">
            <div className="font-bold text-amber-400">3. Asset Mechanics</div>
            <div className="flex justify-between text-muted">
              <span>Vol / Chop:</span>
              <span className={c3.is_edgeless_chop ? 'text-rose font-bold' : 'text-emerald font-bold'}>
                {c3.volatility_regime || 'NORMAL'} • {c3.is_edgeless_chop ? 'CHOP' : 'CLEAR'}
              </span>
            </div>
            <div className="flex justify-between text-muted">
              <span>CPR Alignment:</span>
              <span className="text-text">{c3.cpr_alignment || 'NEUTRAL'}</span>
            </div>
          </div>
        </div>

        {(eventShield || feedWatchdog) && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-xs font-mono pt-1">
            {eventShield && (
              <div className="p-2.5 rounded-lg border border-border/60 bg-elevated space-y-1">
                <div className="flex items-center justify-between">
                  <span className="font-bold text-indigo-300">🛡️ NSE Official Exchange Shield</span>
                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-panel border border-border text-muted">
                    {eventShield.fno_ban_overview?.provenance || 'UNAVAILABLE'}
                  </span>
                </div>
                <div className="flex justify-between text-muted">
                  <span>F&amp;O Ban / MWPL Master:</span>
                  <span className="text-text font-bold">
                    {(eventShield.fno_ban_overview?.banned_symbols || []).length > 0
                      ? eventShield.fno_ban_overview.banned_symbols.join(', ')
                      : 'NONE'}{' '}
                    ({eventShield.fno_ban_overview?.mwpl_limits_count ?? 0} limits)
                  </span>
                </div>
                <div className="flex justify-between text-muted">
                  <span>Participant OI (FII):</span>
                  <span className="text-text">
                    {eventShield.participant_oi?.status === 'AVAILABLE'
                      ? `${eventShield.participant_oi.market_bias} (${Math.round((eventShield.participant_oi.fii_index_long_ratio || 0) * 100)}% L)`
                      : 'UNAVAILABLE'}
                  </span>
                </div>
              </div>
            )}

            {feedWatchdog && (
              <div className="p-2.5 rounded-lg border border-border/60 bg-elevated space-y-1">
                <div className="flex items-center justify-between">
                  <span className="font-bold text-cyan-300">📡 Cross-Feed Watchdog</span>
                  <span
                    className={`text-[10px] px-1.5 py-0.5 rounded border font-bold ${
                      feedWatchdog.status === 'HEALTHY'
                        ? 'bg-emerald/10 border-emerald/40 text-emerald'
                        : feedWatchdog.status === 'DIVERGENCE_WARNING' ||
                            feedWatchdog.status === 'PRIMARY_OUTAGE_DETECTED'
                          ? 'bg-rose/10 border-rose/40 text-rose'
                          : 'bg-panel border-border text-muted'
                    }`}
                  >
                    {feedWatchdog.status || 'UNAVAILABLE'}
                  </span>
                </div>
                <div className="flex justify-between text-muted">
                  <span>Primary / Standby:</span>
                  <span className="text-text font-bold">
                    {feedWatchdog.primary_provider || 'fyers'} / {feedWatchdog.standby_provider || 'NONE'}
                  </span>
                </div>
                <div className="flex justify-between text-muted">
                  <span>Auto Failover:</span>
                  <span className="text-muted">DISABLED (Audit Only)</span>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
