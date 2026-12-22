import React, { memo, useMemo, useState } from 'react'
import {
  useLiveSpot,
  getAlertStyle,
  computeNextExpiryOpportunity,
  formatExpiryDetails,
  resolveAlertLifecycle,
  resolveAlertProvenance,
  formatAlertTriggerTime,
  AlertCompactRow,
} from './index'
import AutoAlertCardDrawers from './AutoAlertCardDrawers'

const AutoAlertCard = memo(function AutoAlertCard({
  alert,
  onAnalyze,
  onInspectOptions,
  onOpenTicket,
  onArchiveToggle,
  onClearLockout,
  onDismiss,
  archiving,
  historyAttempts = [],
  densityMode = 'compact',
  embedded = false,
}) {
  // Subscribe to live prices for this card's symbol & contract individually.
  const cleanSym = alert.symbol?.replace(/^(NSE|BSE|MCX|NFO):/, '').trim().toUpperCase()
  const rawContract = alert.contract_symbol || alert.actionable_plan?.option_plan?.contract_symbol || alert.actionable_plan?.option_contract || alert.metrics?.option_symbol || ''
  const cleanContract = rawContract.replace(/^(NSE|BSE|MCX|NFO|CDS):/, '').trim().toUpperCase()

  const liveSpotBySym = useLiveSpot(cleanSym)
  const liveSpotByFull = useLiveSpot(alert.symbol !== cleanSym ? alert.symbol : null)
  const liveSpot = liveSpotBySym ?? liveSpotByFull

  const liveContractByClean = useLiveSpot(cleanContract)
  const liveContractByFull = useLiveSpot(
    rawContract && rawContract !== cleanContract ? rawContract : null
  )
  const liveContract = liveContractByClean ?? liveContractByFull

  const [showHistory, setShowHistory] = useState(false)
  const [showPostMortem, setShowPostMortem] = useState(false)
  const [showPlan, setShowPlan] = useState(false)
  const [showDetails, setShowDetails] = useState(false)
  const [showPredatoryDrawer, setShowPredatoryDrawer] = useState(false)
  const [showDomLadder, setShowDomLadder] = useState(false)
  const [clearingLockout, setClearingLockout] = useState(false)
  const [lockoutCleared, setLockoutCleared] = useState(false)

  const handleClearLockoutClick = async () => {
    if (!onClearLockout) return
    setClearingLockout(true)
    try {
      await onClearLockout(alert.symbol)
      setLockoutCleared(true)
      setTimeout(() => setLockoutCleared(false), 3500)
    } finally {
      setClearingLockout(false)
    }
  }

  const postMortem = alert.metrics?.post_mortem
  const style = getAlertStyle(alert.alert_type)
  const provenance = resolveAlertProvenance(alert)
  const isTest = provenance.isTest

  const lifecycle = useMemo(
    () => resolveAlertLifecycle(alert, { liveSpot, liveContract }),
    [alert, liveSpot, liveContract]
  )

  const expiryInfo = useMemo(() => formatExpiryDetails(alert), [alert])
  const nextExpiryOpp = useMemo(() => computeNextExpiryOpportunity(alert, expiryInfo), [alert, expiryInfo])

  const {
    isDerivative,
    isBull,
    isNeutral,
    isOptionSell,
    isTerminal,
    isTimeStop,
    isSLHit,
    isExpired,
    isInvalidated,
    isT1Hit,
    isT2Hit,
    isT3Hit,
    isTrail,
    isEarly,
    strikeNum,
    optType,
    isFuture,
    condorCorridor,
    isNeutralSpread,
    spotNum,
    currentPrice,
    liveReturn,
    levels: executionLevels,
    stagePill,
    trajectoryStatus,
    horizonInfo,
  } = lifecycle

  const isT1 = isT1Hit
  const isFinalTarget = isT3Hit
  const optPlan = alert.actionable_plan?.option_plan || null

  let moneyness = null
  if (strikeNum && spotNum && optType && !isFuture) {
    if (optType === 'CE') {
      moneyness = spotNum >= strikeNum * 1.002 ? 'ITM' : spotNum <= strikeNum * 0.998 ? 'OTM' : 'ATM'
    } else if (optType === 'PE') {
      moneyness = spotNum <= strikeNum * 0.998 ? 'ITM' : spotNum >= strikeNum * 1.002 ? 'OTM' : 'ATM'
    }
  }


  return (
    <article
      className={embedded ? 'rounded-xl p-2 sm:p-2.5 space-y-1.5 transition-all duration-150 shadow-sm' : 'rounded-2xl p-3 sm:p-3.5 space-y-2.5 transition-all duration-150 hover:border-gold/40 shadow-sm'}
      style={{
        background: (isInvalidated || isSLHit) ? 'rgba(255, 79, 123, 0.04)' : isTimeStop ? 'rgba(245, 158, 11, 0.04)' : 'var(--color-panel)',
        border: (isInvalidated || isSLHit) ? '1px solid rgba(255, 79, 123, 0.45)' : isTimeStop ? '1px solid rgba(245, 158, 11, 0.4)' : `1px solid ${style.border}`,
        boxShadow: (isInvalidated || isSLHit)
          ? '0 0 16px rgba(255, 79, 123, 0.08)'
          : isEarly
          ? 'var(--shadow-card)'
          : '0 0 16px rgba(245, 166, 35, 0.08)',
      }}
    >
      {/* ── CARD HEADER (Hidden when embedded under AlertCompactRow to avoid 2x duplication) ── */}
      {!embedded ? (
      <div className="flex items-center gap-2 min-w-0">

        {/* Col A: Stage icon + Symbol + Contract chip */}
        <div className="flex items-center gap-1.5 flex-shrink-0 min-w-0">
          <div
            className="w-7 h-7 rounded-lg flex items-center justify-center text-sm flex-shrink-0"
            style={{
              background: (isInvalidated || isSLHit) ? 'rgba(255, 79, 123, 0.15)' : isTimeStop ? 'rgba(245, 158, 11, 0.15)' : style.bg,
              border: `1px solid ${(isInvalidated || isSLHit) ? 'rgba(255, 79, 123, 0.4)' : isTimeStop ? 'rgba(245, 158, 11, 0.4)' : style.border}`,
            }}
          >
            {isSLHit ? '🛑' : isTimeStop ? '⏱️' : isExpired ? '⏱️' : isInvalidated ? '⚠️' : isFinalTarget ? '🏁' : isT1 ? '🎯' : isTrail ? '📈' : style.icon}
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-1 flex-wrap">
              <span className="text-sm font-black tracking-wide text-text leading-none">{alert.symbol}</span>
              <span className={`text-[10px] px-1.5 py-px rounded font-black tracking-wider uppercase border ${provenance.cls}`}>
                {provenance.label}
              </span>
              {condorCorridor ? (
                <span className="text-[10px] px-1.5 py-px rounded font-black font-mono tracking-wider border bg-purple-500/15 text-purple-300 border-purple-500/35" title={`Profit Corridor: ${condorCorridor}`}>
                  Corridor [{condorCorridor}]
                </span>
              ) : (
                <>
                  {isDerivative && strikeNum && !isFuture && (
                    <span className="text-[11px] font-black text-gold font-mono leading-none">₹{Number(strikeNum).toLocaleString('en-IN')}</span>
                  )}
                  {isDerivative && optType && !isFuture && (
                    <span className={`text-[10px] px-1 py-px rounded font-black uppercase ${
                      optType === 'CE' ? 'bg-emerald-500/20 text-emerald-300' : 'bg-rose-500/20 text-rose-300'
                    }`}>{optType}</span>
                  )}
                </>
              )}
              {isDerivative && moneyness && !isFuture && (
                <span className={`text-[10px] px-1 py-px rounded font-black ${
                  moneyness === 'ITM' ? 'text-emerald-300 bg-emerald-500/15' : moneyness === 'ATM' ? 'text-gold bg-gold/15' : 'text-zinc-400 bg-zinc-500/15'
                }`}>{moneyness}</span>
              )}
            </div>
            {/* Expiry + direction sub-line */}
            <div className="flex items-center gap-1 mt-0.5 flex-wrap">
              <span className={`text-[10px] font-bold ${
                isBull ? 'text-emerald-400' : isNeutral ? 'text-purple-400' : 'text-rose-400'
              }`}>
                {isBull ? '▲' : isNeutral ? '◆' : '▼'} {alert.direction}
              </span>
              {isDerivative && expiryInfo?.fullDisplay && (
                <span
                  className={`text-[10px] font-mono px-1.5 py-px rounded font-bold whitespace-nowrap border ${
                    expiryInfo.isWeekly
                      ? 'bg-amber-500/15 text-amber-300 border-amber-500/30'
                      : 'bg-blue-500/15 text-blue-300 border-blue-500/30'
                  }`}
                  title={expiryInfo.formatted || 'Contract Expiry'}
                >
                  {expiryInfo.isWeekly ? '⚡W' : '📅M'} {alert.expiry_date || expiryInfo.dateFormatted || expiryInfo.monthName}{expiryInfo.dte !== null ? ` (${expiryInfo.dte}d)` : ''}
                </span>
              )}

              {/* Time Horizon & ETA Badges */}
              {horizonInfo && (
                <div className="flex items-center gap-1">
                  <span
                    title={horizonInfo.tooltip}
                    className={`text-[10px] px-1.5 py-px rounded font-black uppercase whitespace-nowrap border cursor-help ${horizonInfo.badgeClasses}`}
                  >
                    {horizonInfo.icon} {horizonInfo.label}
                  </span>
                  <span
                    title={`Target ETA: ${horizonInfo.etaFull}`}
                    className={`text-[10px] px-1.5 py-px rounded font-bold uppercase whitespace-nowrap border ${horizonInfo.etaClasses}`}
                  >
                    🎯 ETA: {horizonInfo.etaFull}
                  </span>
                </div>
              )}

              {/* Empirical Edge Playbook Tier Badge */}
              {alert.playbook_tier && alert.playbook_tier !== 'UNRATED' && (
                <span
                  className={`text-[10px] px-1 py-px rounded font-black font-mono whitespace-nowrap border ${
                    alert.playbook_tier === 'CORE_EDGE'
                      ? 'bg-emerald-500/20 text-emerald-300 border-emerald-500/35'
                      : alert.playbook_tier === 'SHADOW_QUARANTINE'
                      ? 'bg-rose-500/20 text-rose-300 border-rose-500/35'
                      : 'bg-amber-500/20 text-amber-300 border-amber-500/35'
                  }`}
                  title={`Edge Playbook tier: ${alert.playbook_tier} · Size ${alert.playbook_size_mult ?? 1}×${alert.playbook_oos_exp_r != null ? ` · OOS ${Number(alert.playbook_oos_exp_r) >= 0 ? '+' : ''}${Number(alert.playbook_oos_exp_r).toFixed(3)}R` : ''}`}
                >
                  {alert.playbook_tier === 'CORE_EDGE'
                    ? 'CORE'
                    : alert.playbook_tier === 'SHADOW_QUARANTINE'
                    ? 'SHADOW 0×'
                    : `PROB ${alert.playbook_size_mult ?? 0.5}×`}
                </span>
              )}

              {/* Order Flow & Broker Depth Feed Status */}
              {isTest ? (
                <span className="text-[10px] px-1 py-px rounded font-black bg-purple-500/20 text-purple-300 border border-purple-500/30 whitespace-nowrap" title="Simulated test environment">
                  🧪 SIM DEPTH
                </span>
              ) : alert.order_flow_signals?.live_broker_connected === false || alert.order_flow_signals?.broker_depth_status === 'SYNTHETIC_L1_DISCONNECTED' ? (
                <span className="text-[10px] px-1 py-px rounded font-black bg-amber-500/20 text-amber-300 border border-amber-500/40 whitespace-nowrap" title="No active broker WebSocket connection. Using tick-level fallback.">
                  ⚠️ SYNTHETIC L1
                </span>
              ) : (alert.order_flow_signals?.live_broker_connected || alert.order_flow_signals?.broker_depth_status === 'LIVE_L2') ? (
                <span className="text-[10px] px-1 py-px rounded font-black bg-emerald-500/20 text-emerald-300 border border-emerald-500/30 whitespace-nowrap" title="Live Broker Level 2 depth active">
                  🟢 LIVE L2
                </span>
              ) : null}

              {/* Telegram Delivery Status */}
              {alert.telegram_dispatched ? (
                <span className="text-[10px] px-1 py-px rounded font-black bg-sky-500/20 text-sky-300 border border-sky-500/35 whitespace-nowrap flex items-center gap-0.5" title="Dispatched to Telegram channel">
                  <span>📱</span><span>TG SENT</span>
                </span>
              ) : alert.telegram_suppression_reason ? (
                <span className="text-[10px] px-1 py-px rounded font-medium bg-amber-500/10 text-amber-300/90 border border-amber-500/25 whitespace-nowrap flex items-center gap-0.5 cursor-help" title={`Telegram push held: ${alert.telegram_suppression_reason}`}>
                  <span>📱</span><span>TG HELD</span>
                </span>
              ) : isTest ? (
                <span className="text-[10px] px-1 py-px rounded font-medium bg-panel text-muted border border-border/40 whitespace-nowrap" title="Terminal only (Simulation / Test mode)">
                  TERMINAL
                </span>
              ) : null}
            </div>
          </div>
        </div>

        {/* Col B: Status chip + Headline (flex-1, truncated) + key metric chips */}
        <div className="flex-1 min-w-0 flex items-center gap-2 overflow-hidden">
          {/* Status pill — compact, single word */}
          <div className="flex-shrink-0">
            {isTest ? (
              <span className="text-[10px] px-1.5 py-0.5 rounded-full font-black uppercase bg-purple-500/20 text-purple-300 border border-purple-500/40 whitespace-nowrap">
                🧪 TEST
              </span>
            ) : (
              <span className={`text-[10px] px-1.5 py-0.5 rounded-full font-black uppercase whitespace-nowrap border ${stagePill.cls}`}>
                {stagePill.label}
              </span>
            )}
          </div>


          {/* Headline — single line, truncated, most important signal info */}
          <p className="text-[11px] font-bold text-text truncate min-w-0 flex-1" title={alert.headline}>
            {alert.headline}
          </p>

          {/* 3 key metric chips — always visible, no wrap */}
          <div className="flex items-center gap-1 flex-shrink-0">
            <span className="text-[11px] font-mono font-bold text-gold whitespace-nowrap">
              {alert.confidence != null && alert.confidence > 0 ? `${alert.confidence}% conf` : '— conf'}
            </span>
            {alert.metrics?.vol_oi_ratio !== undefined && (
              <span className="text-[11px] font-mono font-bold px-1 py-px rounded bg-gold/10 text-gold border border-gold/25 whitespace-nowrap">
                {alert.metrics.vol_oi_ratio}x OI
              </span>
            )}
            {alert.metrics?.expected_rr && (
              <span className="text-[11px] font-mono font-bold px-1 py-px rounded bg-emerald-500/15 text-emerald-300 border border-emerald-500/25 whitespace-nowrap">
                {alert.metrics.expected_rr}:1 R
              </span>
            )}
            {alert.metrics?.scrutiny && (() => {
              const scr = alert.metrics.scrutiny
              const isFallbackAuditor = String(scr.auditor_model || '').toUpperCase().includes('FALLBACK')
              const isAiApproved = scr.status === 'APPROVED' && !isFallbackAuditor
              return (
              <span
                className={`text-[11px] font-mono font-bold px-1 py-px rounded whitespace-nowrap ${
                  isAiApproved
                    ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/35'
                    : (scr.status === 'QUANT_VERIFIED' || (scr.status === 'APPROVED' && isFallbackAuditor))
                    ? 'bg-sky-500/20 text-sky-300 border border-sky-500/35'
                    : 'bg-amber-500/20 text-amber-300 border border-amber-500/35'
                }`}
                title={`Auditor: ${scr.auditor_model || 'FAST_LLM'}`}
              >
                {isAiApproved ? '🛡️ AI ' : '⚡ QNT '}
                {scr.score}
              </span>
              )
            })()}
            {(alert.entry_range || alert.optimal_entry_range) && (
              <span className="text-[11px] font-mono font-bold px-1 py-px rounded bg-amber-500/10 dark:bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-300/60 dark:border-amber-500/30 whitespace-nowrap" title="Optimal Trade Entry (OTE) Pullback Range">
                🎯 OTE {alert.entry_range || alert.optimal_entry_range}
              </span>
            )}
            {(executionLevels?.no_chase_boundary || alert.no_chase_boundary) && (
              <span className="text-[11px] font-mono font-bold px-1 py-px rounded bg-rose-500/10 dark:bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-300/60 dark:border-rose-500/30 whitespace-nowrap" title={executionLevels?.spot_no_chase_boundary ? `No-Chase Option Limit: ₹${Number(executionLevels.no_chase_boundary).toLocaleString('en-IN', { maximumFractionDigits: 1 })} (Spot Max: ₹${Number(executionLevels.spot_no_chase_boundary).toLocaleString('en-IN', { maximumFractionDigits: 1 })})` : "No-Chase Maximum Entry Limit"}>
                🛑 NoChase ₹{Number(executionLevels?.no_chase_boundary || alert.no_chase_boundary).toLocaleString('en-IN', { maximumFractionDigits: 1 })}
              </span>
            )}
            {alert.is_apex_confluence && (
              <span className="text-[11px] font-mono font-black px-1.5 py-px rounded bg-purple-500/20 text-purple-300 border border-purple-500/40 whitespace-nowrap shadow-sm" title="Multi-detector institutional apex confluence confirmed">
                💎 APEX
              </span>
            )}
            {alert.execution_friction_badge && (
              <span className="text-[11px] font-mono font-bold px-1 py-px rounded bg-amber-500/15 text-amber-300 border border-amber-500/35 whitespace-nowrap" title={`Microstructure L2 Friction: ${alert.execution_friction_badge}${alert.estimated_slippage_bps ? ` (${alert.estimated_slippage_bps} bps slippage)` : ''}`}>
                {alert.execution_friction_badge}
              </span>
            )}
            {alert.theta_scratch_recommended && (
              <span className="text-[11px] font-mono font-black px-1.5 py-px rounded bg-rose-500/25 text-rose-300 border border-rose-500/50 whitespace-nowrap animate-pulse" title={`0DTE Theta Stagnation Bailout: ${alert.stagnation_bailout_reason || 'Bailout recommended'}`}>
                🛑 THETA SCRATCH
              </span>
            )}
          </div>
        </div>

        {/* Col C: Live Price pill + Action buttons */}
        <div className="flex items-center gap-1 flex-shrink-0">
          {/* Compact live price pill */}
          <div className="flex flex-col items-end text-right">
            {isDerivative ? (
              <>
                <span className={`text-[11px] font-black font-mono leading-none ${
                  liveContract?.flash === 'up' && !isTerminal ? 'text-emerald-400' : liveContract?.flash === 'down' && !isTerminal ? 'text-rose-400' : 'text-gold'
                }`}>
                  ₹{Number(currentPrice || 0).toLocaleString('en-IN', { minimumFractionDigits: 1, maximumFractionDigits: 1 })}
                  {liveContract?.ltp && !isTerminal ? <span className="inline-block w-1 h-1 rounded-full bg-emerald-400 animate-pulse ml-0.5 align-middle" /> : null}
                </span>
                {liveReturn && (
                  <span className={`text-[11px] font-bold leading-none ${liveReturn.isProfitable ? 'text-emerald-400' : 'text-rose-400'}`}>
                    {liveReturn.isProfitable ? '+' : ''}{liveReturn.pct}%
                  </span>
                )}
                <span className={`text-[10px] font-mono text-muted leading-none ${liveSpot?.flash === 'up' && !isTerminal ? 'text-emerald-300' : liveSpot?.flash === 'down' && !isTerminal ? 'text-rose-300' : ''}`}>
                  Spot ₹{Number(spotNum || 0).toLocaleString('en-IN', { maximumFractionDigits: 0 })}
                </span>
              </>
            ) : (
              <>
                <span className={`text-[11px] font-black font-mono leading-none ${
                  liveSpot?.flash === 'up' && !isTerminal ? 'text-emerald-400' : liveSpot?.flash === 'down' && !isTerminal ? 'text-rose-400' : 'text-text'
                }`}>
                  ₹{Number(currentPrice || 0).toLocaleString('en-IN', { minimumFractionDigits: 0, maximumFractionDigits: 0 })}
                  {liveSpot?.ltp && !isTerminal ? <span className="inline-block w-1 h-1 rounded-full bg-emerald-400 animate-pulse ml-0.5 align-middle" /> : null}
                </span>
                {liveReturn && (
                  <span className={`text-[11px] font-bold leading-none ${liveReturn.isProfitable ? 'text-emerald-400' : 'text-rose-400'}`}>
                    {liveReturn.isProfitable ? '+' : ''}{liveReturn.pct}%
                  </span>
                )}
              </>
            )}
          </div>

          {/* Divider */}
          <span className="text-border/40 text-xs">│</span>

          {/* Action buttons — icon-only at compact size */}
          <button
            onClick={() => onAnalyze(alert.symbol)}
            className="btn btn-xs btn-ghost text-[10px] px-1.5 hover:bg-surface border border-border/40"
            title={`Deep analyze ${alert.symbol}`}
          >📊</button>

          {alert.option_type && !isTerminal && (
            <button
              onClick={() => onInspectOptions(alert.symbol)}
              className="btn btn-xs btn-ghost text-[10px] px-1.5 text-gold hover:bg-gold/10 border border-gold/30"
              title="Options Desk"
            >⚡</button>
          )}

          {onArchiveToggle && (
            <button
              onClick={() => onArchiveToggle(alert.alert_id, !alert.is_archived)}
              disabled={archiving === alert.alert_id}
              className="btn btn-xs btn-ghost text-[10px] px-1.5 text-muted hover:text-text border border-border/40"
              title={alert.is_archived ? 'Restore alert' : 'Archive alert'}
            >
              {archiving === alert.alert_id ? '…' : alert.is_archived ? '↩️' : '📁'}
            </button>
          )}

          {onDismiss && (
            <button
              onClick={() => onDismiss(alert.alert_id || alert.id || alert.symbol)}
              className="btn btn-xs btn-ghost text-[10px] px-1.5 text-muted hover:text-rose-400 border border-border/40 hover:border-rose-500/40"
              title="Dismiss / Remove this alert"
            >
              ✕
            </button>
          )}

          {!isTerminal ? (
            <button
              onClick={() => onOpenTicket(alert)}
              className="btn btn-xs btn-gold text-[10px] font-black px-2"
              title="Open order ticket"
            >🎫</button>
          ) : null}

          {(alert.metrics?.predatory_pipeline || alert.metrics?.expected_value_r !== undefined) && (
            <button
              onClick={() => setShowPredatoryDrawer((v) => !v)}
              className={`btn btn-xs text-[10px] font-bold px-2 border transition-all ${
                showPredatoryDrawer
                  ? 'bg-gold/25 text-gold border-gold/50 shadow-sm'
                  : 'bg-gold/10 hover:bg-gold/20 text-gold/90 border-gold/30 hover:border-gold/50'
              }`}
              title="Toggle 6-Seat Predatory Execution Pipeline Diagnostic Council"
            >
              🏛️ Council {showPredatoryDrawer ? '▲' : '▼'}
            </button>
          )}

          <button
            onClick={() => setShowDomLadder((v) => !v)}
            className={`btn btn-xs text-[10px] font-bold px-2 border transition-all ${
              showDomLadder
                ? 'bg-cyan-500/25 text-cyan-300 border-cyan-500/50 shadow-sm'
                : 'bg-cyan-500/10 hover:bg-cyan-500/20 text-cyan-300/90 border-cyan-500/30 hover:border-cyan-500/50'
            }`}
            title="Toggle L2/L3 Order Book DOM Ladder & Microstructure"
          >
            📊 DOM {showDomLadder ? '▲' : '▼'}
          </button>


          <button
            onClick={() => setShowDetails((v) => !v)}
            className={`btn btn-xs text-[10px] font-mono px-1.5 border transition-all ${
              showDetails ? 'bg-gold/20 text-gold border-gold/40' : 'btn-ghost text-muted hover:text-text border-border/40'
            }`}
            title="Toggle full plan & metrics"
          >
            {showDetails ? '▲' : '▼'}
          </button>
        </div>
      </div>
      ) : (
        <div className="flex items-center justify-between gap-2 flex-wrap text-[10px] pb-1 border-b border-border/20">
          <div className="flex items-center gap-1.5 min-w-0 flex-1">
            <span className="font-bold text-text truncate" title={alert.headline}>
              {alert.headline}
            </span>
            {alert.metrics?.scrutiny && (() => {
              const scr = alert.metrics.scrutiny
              const isFallbackAuditor = String(scr.auditor_model || '').toUpperCase().includes('FALLBACK')
              const isAiApproved = scr.status === 'APPROVED' && !isFallbackAuditor
              return (
              <span
                className={`font-mono font-bold px-1 py-px rounded whitespace-nowrap ${
                  isAiApproved
                    ? 'bg-emerald-500/15 text-emerald-300 border border-emerald-500/30'
                    : (scr.status === 'QUANT_VERIFIED' || (scr.status === 'APPROVED' && isFallbackAuditor))
                    ? 'bg-sky-500/15 text-sky-300 border border-sky-500/30'
                    : 'bg-amber-500/15 text-amber-300 border border-amber-500/30'
                }`}
                title={`Auditor: ${scr.auditor_model || 'FAST_LLM'}`}
              >
                {isAiApproved ? '🛡️ AI ' : '⚡ QNT '}
                {scr.score}
              </span>
              )
            })()}
            {(executionLevels?.spot_no_chase_boundary || executionLevels?.no_chase_boundary || alert.no_chase_boundary) && (
              <span className="font-mono font-bold px-1 py-px rounded bg-rose-500/10 text-rose-300 border border-rose-500/30 whitespace-nowrap">
                🛑 {executionLevels?.spot_no_chase_boundary ? `Spot NoChase ₹${Number(executionLevels.spot_no_chase_boundary).toLocaleString('en-IN', { maximumFractionDigits: 1 })}` : `NoChase ₹${Number(executionLevels?.no_chase_boundary || alert.no_chase_boundary).toLocaleString('en-IN', { maximumFractionDigits: 1 })}`}
              </span>
            )}
          </div>
          <div className="flex items-center gap-1 flex-shrink-0">
            <button onClick={() => onAnalyze(alert.symbol)} className="btn btn-xs btn-ghost text-[10px] px-1.5 hover:bg-surface border border-border/40" title={`Deep analyze ${alert.symbol}`}>📊</button>
            {(alert.metrics?.predatory_pipeline || alert.metrics?.expected_value_r !== undefined) && (
              <button
                onClick={() => setShowPredatoryDrawer((v) => !v)}
                className={`btn btn-xs text-[10px] font-bold px-2 border transition-all ${showPredatoryDrawer ? 'bg-gold/25 text-gold border-gold/50' : 'bg-gold/10 hover:bg-gold/20 text-gold/90 border-gold/30'}`}
              >
                🏛️ Council {showPredatoryDrawer ? '▲' : '▼'}
              </button>
            )}
            <button
              onClick={() => setShowDomLadder((v) => !v)}
              className={`btn btn-xs text-[10px] font-bold px-2 border transition-all ${showDomLadder ? 'bg-cyan-500/25 text-cyan-300 border-cyan-500/50' : 'bg-cyan-500/10 hover:bg-cyan-500/20 text-cyan-300/90 border-cyan-500/30'}`}
            >
              📊 DOM {showDomLadder ? '▲' : '▼'}
            </button>
            <button
              onClick={() => setShowDetails((v) => !v)}
              className={`btn btn-xs text-[10px] font-mono px-1.5 border transition-all ${showDetails ? 'bg-gold/20 text-gold border-gold/40' : 'btn-ghost text-muted hover:text-text border-border/40'}`}
              title="Toggle full plan & metrics"
            >
              {showDetails ? 'Plan ▲' : 'Plan ▼'}
            </button>
          </div>
        </div>
      )}

      {/* ── Thesis Summary Bar (single slim line below header) ─────────── */}
      {(alert.trailing_rationale || alert.summary) && (
        <div className="flex items-start gap-2 px-1 text-[10px] text-slate-600 dark:text-zinc-400 leading-relaxed">
          <span
            className="text-[10px] px-1 py-px rounded font-black uppercase flex-shrink-0 mt-0.5"
            style={{ background: style.bg, color: style.color, border: `1px solid ${style.border}` }}
          >{style.shortLabel || style.label}</span>
          <p className={`${showDetails ? '' : 'line-clamp-2'} flex-1 min-w-0 text-slate-700 dark:text-zinc-300`}>
            {alert.trailing_rationale || alert.summary}
          </p>
          {alert.metrics?.oi_change_pct !== undefined && (
            <span className={`flex-shrink-0 text-[11px] font-mono font-bold px-1 py-px rounded ${
              alert.metrics.oi_change_pct < 0
                ? 'bg-rose-100 text-rose-800 border border-rose-300 dark:bg-rose-500/15 dark:text-rose-300'
                : 'bg-emerald-100 text-emerald-800 border border-emerald-300 dark:bg-emerald-500/15 dark:text-emerald-300'
            }`}>ΔOI {alert.metrics.oi_change_pct}%</span>
          )}
          {alert.trailing_stop && (
            <span className="flex-shrink-0 text-[11px] font-mono font-bold px-1 py-px rounded bg-cyan-100 text-cyan-800 border border-cyan-300 dark:bg-cyan-500/15 dark:text-cyan-300">
              Trail ₹{Number(alert.trailing_stop).toLocaleString('en-IN', { maximumFractionDigits: 0 })}
            </span>
          )}
        </div>
      )}

      {/* Multi-Strike Flow Consolidation Bar */}
      {Boolean((alert.metrics?.related_strikes || alert.related_strikes)?.length) && (
        <div className="flex items-center gap-1.5 flex-wrap px-2 py-1 rounded-lg bg-surface/70 border border-gold/25 text-[10px] animate-slide-up-fade">
          <span className="font-bold text-gold flex items-center gap-1 uppercase tracking-wider text-[11px]">
            <span>🌊 Flow ({((alert.metrics?.related_strikes || alert.related_strikes) || []).length + 1}):</span>
          </span>
          <span className="px-1.5 py-0.5 rounded bg-gold/25 text-gold border border-gold/40 font-mono font-bold text-[11px] shadow-sm">
            {alert.contract_symbol || `${alert.strike} ${alert.option_type}`} (Active)
          </span>
          {(alert.metrics?.related_strikes || alert.related_strikes || []).map((stk, sIdx) => (
            <button
              key={sIdx}
              onClick={(e) => {
                e.stopPropagation()
                if (onOpenTicket) {
                  onOpenTicket({
                    ...alert,
                    contract_symbol: stk,
                    actionable_plan: {
                      ...(alert.actionable_plan || {}),
                      option_contract: stk,
                    },
                  })
                }
              }}
              className="px-1.5 py-0.5 rounded bg-elevated hover:bg-gold/20 text-zinc-300 hover:text-gold border border-border/60 hover:border-gold/50 font-mono text-[11px] transition-all cursor-pointer"
              title={`1-Click execute ${stk} via order ticket`}
            >
              {stk} ↗
            </button>
          ))}
        </div>
      )}

      {/* Next Expiry Opportunity & Institutional Justification Callout */}
      {nextExpiryOpp && (
        <div className="p-2 rounded-xl bg-gradient-to-r from-amber-500/10 via-surface/90 to-amber-500/5 border border-amber-500/30 text-xs text-amber-800 dark:text-amber-200 space-y-0.5 animate-slide-up-fade">
          <div className="flex items-center justify-between flex-wrap gap-2">
            <div className="flex items-center gap-1.5 font-bold">
              <span className="text-xs">💡</span>
              <span className="text-[10px] font-black uppercase tracking-wider text-amber-700 dark:text-amber-300">
                Next Expiry Opportunity: {nextExpiryOpp.recommendedContract}
              </span>
            </div>
            <span className="text-[11px] font-mono px-1.5 py-0.2 rounded bg-amber-500/15 dark:bg-amber-500/20 text-amber-800 dark:text-amber-200 border border-amber-500/30 dark:border-amber-500/40 font-bold uppercase">
              {nextExpiryOpp.tag}
            </span>
          </div>
          <p className="text-[10px] text-amber-900/80 dark:text-amber-100/90 leading-relaxed font-sans">
            <span className="font-bold text-amber-700 dark:text-amber-300">Institutional Justification: </span>
            {nextExpiryOpp.justification}
          </p>
        </div>
      )}

      {/* Invalidation Callout & Forensic Post-Mortem if invalidated or stopped */}
      {(isInvalidated || isSLHit || isTimeStop) && (
        <div className="rounded-xl border border-rose-500/35 bg-rose-500/10 p-2.5 space-y-2 text-xs text-rose-800 dark:text-rose-200 animate-slide-up-fade">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <div className="flex items-center gap-2 min-w-0 flex-1">
              <span className="text-base flex-shrink-0">{isTimeStop ? '⏱️' : '🛑'}</span>
              <div className="min-w-0 flex-1">
                <span className="font-black text-rose-700 dark:text-rose-300 block tracking-wide text-xs">
                  {isTimeStop ? 'Velocity Time-Stop Reached:' : isSLHit ? 'Stop-Loss Triggered:' : 'Trade Thesis Invalidated:'}
                </span>
                <span className="leading-relaxed text-rose-900/80 dark:text-rose-200/90 font-medium text-[11px] block truncate" title={alert.invalidation_reason || alert.summary}>
                  {alert.invalidation_reason || alert.summary}
                </span>
              </div>
            </div>
            <div className="flex items-center gap-1.5 flex-shrink-0">
              {postMortem && (
                <button
                  onClick={() => setShowPostMortem((v) => !v)}
                  className="btn btn-xs btn-ghost text-[10px] font-bold text-rose-300 border border-rose-500/30 hover:bg-rose-500/20"
                >
                  {showPostMortem ? 'Hide Post-Mortem ▲' : '🧠 View Post-Mortem ▼'}
                </button>
              )}
              {onClearLockout && (
                <button
                  onClick={handleClearLockoutClick}
                  disabled={clearingLockout}
                  className="btn btn-xs btn-ghost text-[10px] font-bold text-amber-300 border border-amber-500/30 hover:bg-amber-500/20"
                  title="Manually clear lockout early if you identify an institutional reclaim or Wyckoff spring"
                >
                  {lockoutCleared ? '✓ Unlocked' : clearingLockout ? '⏳ Unlocking...' : '🔓 Clear Lockout'}
                </button>
              )}
            </div>
          </div>

          {/* Forensic Post-Mortem Drawer */}
          {postMortem && showPostMortem && (
            <div className="pt-2 border-t border-rose-500/25 space-y-2 animate-slide-up-fade">
              <div className="flex items-center justify-between flex-wrap gap-1.5">
                <div className="flex items-center gap-1.5">
                  <span className="text-xs">🧠</span>
                  <span className="font-black uppercase tracking-wider text-[10px] text-rose-300">
                    Retrospective Post-Mortem & Attribution
                  </span>
                </div>
                <span className="text-[11px] font-black font-mono px-2 py-0.5 rounded bg-rose-500/20 text-rose-300 border border-rose-500/40 uppercase">
                  Cause: {postMortem.primary_failure_reason ? postMortem.primary_failure_reason.replace(/_/g, ' ') : 'STRUCTURAL STOP HIT'}
                </span>
              </div>

              {/* What Was Missed Checklist */}
              {postMortem.missed_signals && postMortem.missed_signals.length > 0 && (
                <div className="space-y-1 bg-surface/60 p-2 rounded-lg border border-rose-500/20">
                  <span className="text-[10px] font-black text-amber-300 uppercase tracking-wider flex items-center gap-1">
                    <span>🔍</span> What Was Missed Prior to / During Invalidation:
                  </span>
                  <ul className="space-y-0.5 pl-1">
                    {postMortem.missed_signals.map((sig, i) => (
                      <li key={i} className="text-[10px] flex items-start gap-1.5 text-zinc-300 leading-relaxed font-sans">
                        <span className="text-rose-400 font-bold">•</span>
                        <span>{sig}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Corrective Actions Applied */}
              {postMortem.corrective_actions && postMortem.corrective_actions.length > 0 && (
                <div className="space-y-1 bg-surface/60 p-2 rounded-lg border border-emerald-500/25">
                  <span className="text-[10px] font-black text-emerald-300 uppercase tracking-wider flex items-center gap-1">
                    <span>🛡️</span> Systemic Guardrails & Self-Corrections Enforced:
                  </span>
                  <ul className="space-y-0.5 pl-1">
                    {postMortem.corrective_actions.map((act, i) => (
                      <li key={i} className="text-[10px] flex items-start gap-1.5 text-emerald-800/90 dark:text-emerald-200/90 leading-relaxed font-mono">
                        <span className="text-emerald-400 font-bold">✓</span>
                        <span>{act}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Metrics Snapshot Bar */}
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-1.5 text-[11px] font-mono pt-1">
                <div className="p-1 rounded bg-surface/80 border border-border/40">
                  <span className="text-muted block text-[10px] uppercase">Realized R</span>
                  <span className="font-bold text-rose-400">{postMortem.realized_r !== undefined ? `${postMortem.realized_r}R` : '-1.0R'}</span>
                </div>
                <div className="p-1 rounded bg-surface/80 border border-border/40">
                  <span className="text-muted block text-[10px] uppercase">Stop Distance</span>
                  <span className="font-bold text-amber-300">
                    {postMortem.loss_pts ? `${postMortem.loss_pts} pts ` : ''}
                    ({postMortem.loss_pct || 0}%)
                  </span>
                </div>
                <div className="p-1 rounded bg-surface/80 border border-border/40">
                  <span className="text-muted block text-[10px] uppercase">Min 1.2x ATR Floor</span>
                  <span className="font-bold text-cyan-300">
                    {postMortem.metrics_snapshot?.min_noise_sl_pts ? `${postMortem.metrics_snapshot.min_noise_sl_pts} pts` : 'Calculated'}
                  </span>
                </div>
                <div className="p-1 rounded bg-surface/80 border border-border/40">
                  <span className="text-muted block text-[10px] uppercase">Intraday VWAP</span>
                  <span className="font-bold text-zinc-300">
                    {postMortem.metrics_snapshot?.intraday_vwap ? `₹${postMortem.metrics_snapshot.intraday_vwap.toLocaleString('en-IN', { maximumFractionDigits: 1 })}` : 'N/A'}
                  </span>
                </div>
              </div>

              {/* Order Book Exit Microstructure Attribution */}
              {(alert.exit_microstructure || alert.metrics?.exit_microstructure) && (() => {
                const exitMicro = alert.exit_microstructure || alert.metrics?.exit_microstructure
                return (
                  <div className="space-y-1 bg-surface/70 p-2 rounded-lg border border-rose-500/25 mt-1.5">
                    <div className="flex items-center justify-between flex-wrap gap-1">
                      <span className="text-[10px] font-black text-rose-300 uppercase tracking-wider flex items-center gap-1">
                        <span>🔬</span> Exit Microstructure Snapshot (L2/L3 Order Book):
                      </span>
                      {exitMicro.has_resting_wall && (
                        <span className="text-[10px] font-black font-mono px-1.5 py-0.5 rounded bg-amber-500/25 text-amber-300 border border-amber-500/40 uppercase">
                          🏰 {exitMicro.wall_side} WALL ({exitMicro.wall_ratio}x)
                        </span>
                      )}
                    </div>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-1.5 text-[11px] font-mono pt-0.5">
                      <div className="p-1 rounded bg-panel/80 border border-border/40">
                        <span className="text-muted block text-[10px] uppercase">Spread</span>
                        <span className={`font-bold ${exitMicro.spread_bps > 45 ? 'text-rose-400' : 'text-zinc-200'}`}>
                          {exitMicro.spread_bps != null ? `${Number(exitMicro.spread_bps).toFixed(1)} bps` : '—'}
                        </span>
                      </div>
                      <div className="p-1 rounded bg-panel/80 border border-border/40">
                        <span className="text-muted block text-[10px] uppercase">Exit OBI (50L)</span>
                        <span className={`font-bold ${exitMicro.obi_50 < -0.3 ? 'text-rose-400' : exitMicro.obi_50 > 0.3 ? 'text-emerald-400' : 'text-zinc-200'}`}>
                          {exitMicro.obi_50 != null ? `${exitMicro.obi_50 > 0 ? '+' : ''}${Number(exitMicro.obi_50).toFixed(2)}` : '—'}
                        </span>
                      </div>
                      <div className="p-1 rounded bg-panel/80 border border-border/40">
                        <span className="text-muted block text-[10px] uppercase">Best Bid / Ask</span>
                        <span className="font-bold text-zinc-200">
                          ₹{exitMicro.best_bid || '—'} / ₹{exitMicro.best_ask || '—'}
                        </span>
                      </div>
                      <div className="p-1 rounded bg-panel/80 border border-border/40">
                        <span className="text-muted block text-[10px] uppercase">Resting Wall</span>
                        <span className={`font-bold ${exitMicro.has_resting_wall ? 'text-amber-300' : 'text-zinc-400'}`}>
                          {exitMicro.has_resting_wall ? `${exitMicro.wall_qty} @ ₹${exitMicro.wall_price}` : 'None'}
                        </span>
                      </div>
                    </div>
                  </div>
                )
              })()}
            </div>
          )}
        </div>
      )}

      <AutoAlertCardDrawers
        alert={alert}
        currentPrice={currentPrice}
        densityMode={densityMode}
        embedded={embedded}
        executionLevels={executionLevels}
        expiryInfo={expiryInfo}
        historyAttempts={historyAttempts}
        isBull={isBull}
        isDerivative={isDerivative}
        isInvalidated={isInvalidated}
        onOpenOrderTicket={onOpenTicket}
        onOpenTicket={onOpenTicket}
        postMortem={postMortem}
        setShowHistory={setShowHistory}
        setShowPredatoryDrawer={setShowPredatoryDrawer}
        showDetails={showDetails}
        showDomLadder={showDomLadder}
        showHistory={showHistory}
        showPredatoryDrawer={showPredatoryDrawer}
        spotNum={spotNum}
        style={style}
      />
      {/* Footer Timestamp Strip (hidden when embedded under CompactRow since row already displays timestamp) */}
      {!embedded && (
      <div className="flex items-center justify-between text-[11px] font-mono text-muted/70 pt-1.5 border-t border-border/20 flex-wrap gap-1.5">
        <div className="flex items-center gap-2 flex-wrap">
          <span>🕒 Triggered: {alert.timestamp || alert.created_at ? (formatAlertTriggerTime(alert.timestamp || alert.created_at)?.full || alert.timestamp || alert.created_at) : 'Live'}</span>
          {alert.invalidated_at && (
            <span className="text-rose-400 font-semibold">⚠️ Invalidated: {alert.invalidated_at}</span>
          )}
          {alert.archived_at && (
            <span className="text-amber-400/80 font-semibold">📁 Archived: {alert.archived_at}</span>
          )}
        </div>
        <span className="text-[10px] uppercase tracking-wider text-muted/50">
          ID: {alert.alert_id?.slice(-8) || alert.symbol}
        </span>
      </div>
      )}
    </article>
  )
}, (prev, next) => {
  if (prev.alert !== next.alert) return false
  if (prev.archiving !== next.archiving) return false
  if (prev.historyAttempts?.length !== next.historyAttempts?.length) return false
  if (prev.densityMode !== next.densityMode) return false
  if (prev.embedded !== next.embedded) return false
  return true
})

export default AutoAlertCard
