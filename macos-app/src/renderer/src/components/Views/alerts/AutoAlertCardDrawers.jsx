import React from 'react'
import DepthLadderWidget from '../../Widgets/DepthLadderWidget'
import { PredatoryPipelineDrawer, TradeExecutionMatrix } from './index'

export default function AutoAlertCardDrawers({
  alert,
  currentPrice,
  densityMode,
  embedded,
  executionLevels,
  expiryInfo,
  historyAttempts,
  isBull,
  isDerivative,
  isInvalidated,
  onOpenOrderTicket,
  onOpenTicket,
  postMortem,
  setShowHistory,
  setShowPredatoryDrawer,
  showDetails,
  showDomLadder,
  showHistory,
  showPredatoryDrawer,
  spotNum,
  style,
}) {
  return (
    <>
      {/* ── Crisp 1-Line Trap Risk Warning (only if present, zero screen bloat) ── */}
      {alert.metrics?.scrutiny?.trap_risk_warning && !isInvalidated && (
        <div className="flex items-center gap-2 px-2.5 py-1 rounded-lg bg-amber-50 dark:bg-amber-500/10 border border-amber-300 dark:border-amber-500/25 text-[11px] text-amber-900 dark:text-amber-200">
          <span className="font-bold flex-shrink-0 text-amber-800 dark:text-amber-300">⚠️ Trap Risk:</span>
          <span className="truncate flex-1 font-sans" title={alert.metrics.scrutiny.trap_risk_warning}>
            {alert.metrics.scrutiny.trap_risk_warning}
          </span>
        </div>
      )}

      {/* ── Institutional Apex Confluence Banner ── */}
      {alert.is_apex_confluence && !isInvalidated && (
        <div className="flex items-center gap-2 px-2.5 py-1 rounded-lg bg-purple-50 dark:bg-purple-500/15 border border-purple-300 dark:border-purple-500/35 text-[11px] text-purple-900 dark:text-purple-200">
          <span className="font-bold flex-shrink-0 text-purple-800 dark:text-purple-300">💎 Apex Confluence:</span>
          <span className="truncate flex-1 font-sans" title="Multiple quantitative detectors confirmed identical setup within active window">
            Institutional multi-model confirmation (+10% conviction boost).
          </span>
        </div>
      )}

      {/* ── Order Flow Cumulative Volume Delta (CVD) Absorption Banner ── */}
      {(alert.cvd_divergence || alert.metrics?.cvd_divergence) && !isInvalidated && (
        <div
          className={`flex items-center gap-2 px-2.5 py-1 rounded-lg border text-[11px] ${
            (alert.cvd_divergence || alert.metrics?.cvd_divergence) === 'BULLISH_ABSORPTION'
              ? 'bg-emerald-50 dark:bg-emerald-500/15 border-emerald-300 dark:border-emerald-500/35 text-emerald-900 dark:text-emerald-200'
              : (alert.cvd_divergence || alert.metrics?.cvd_divergence) === 'BEARISH_EXHAUSTION'
              ? 'bg-rose-50 dark:bg-rose-500/15 border-rose-300 dark:border-rose-500/35 text-rose-900 dark:text-rose-200'
              : 'bg-blue-50 dark:bg-blue-500/15 border-blue-300 dark:border-blue-500/35 text-blue-900 dark:text-blue-200'
          }`}
        >
          <span className="font-bold flex-shrink-0">
            {(alert.cvd_divergence || alert.metrics?.cvd_divergence) === 'BULLISH_ABSORPTION'
              ? '🛡️ CVD Absorption (Passive Buyers):'
              : (alert.cvd_divergence || alert.metrics?.cvd_divergence) === 'BEARISH_EXHAUSTION'
              ? '⚠️ CVD Exhaustion (Bull Trap):'
              : '⚡ CVD Order Flow Delta:'}
          </span>
          <span
            className="truncate flex-1 font-sans"
            title={alert.cvd_note || alert.metrics?.cvd_note || 'Order flow delta confirms institutional participation'}
          >
            {alert.cvd_note || alert.metrics?.cvd_note || `Institutional flow confirms ${alert.direction} momentum.`}
          </span>
        </div>
      )}

      {/* ── Microstructure Execution Friction & Order Mandate Banner ── */}
      {alert.execution_friction_badge && !isInvalidated && (
        <div className="flex items-center gap-2 px-2.5 py-1 rounded-lg bg-amber-50 dark:bg-amber-500/15 border border-amber-300 dark:border-amber-500/35 text-[11px] text-amber-900 dark:text-amber-200">
          <span className="font-bold flex-shrink-0 text-amber-800 dark:text-amber-300">⚠️ Execution Mandate:</span>
          <span className="truncate flex-1 font-sans" title={alert.execution_friction_badge}>
            {alert.execution_friction_badge}
            {alert.estimated_slippage_bps ? ` · Est. Slippage: ${alert.estimated_slippage_bps} bps` : ''}
            {(alert.vm?.depth_imbalance ?? alert.order_book_depth_imbalance) !== undefined && (alert.vm?.depth_imbalance ?? alert.order_book_depth_imbalance) !== null ? ` · Depth Imbalance${alert.vm?.depth_source && alert.vm.depth_source !== 'NONE' ? ` (${alert.vm.depth_source})` : ''}: ${(alert.vm?.depth_imbalance ?? alert.order_book_depth_imbalance) > 0 ? '+' : ''}${alert.vm?.depth_imbalance ?? alert.order_book_depth_imbalance}` : ''}
          </span>
        </div>
      )}

      {/* ── Server-Authoritative Data-Quality Warnings (from alert.vm) ── */}
      {Array.isArray(alert.vm?.data_warnings) && alert.vm.data_warnings.length > 0 && !isInvalidated && (
        <div className="flex items-center gap-1.5 flex-wrap px-2.5 py-1 rounded-lg bg-slate-100 dark:bg-slate-800/70 border border-slate-300 dark:border-slate-600/50 text-[10px] font-mono text-slate-700 dark:text-slate-300">
          <span className="font-bold text-amber-700 dark:text-amber-300">Data Warnings:</span>
          {alert.vm.data_warnings.map((w) => (
            <span key={w} className="px-1.5 py-px rounded bg-amber-500/15 text-amber-800 dark:text-amber-200 border border-amber-500/30">
              {w.replace(/_/g, ' ')}
            </span>
          ))}
        </div>
      )}

      {/* ── 0DTE Afternoon Theta Stagnation Bailout Banner ── */}
      {alert.theta_scratch_recommended && !isInvalidated && (
        <div className="flex items-center gap-2 px-2.5 py-1.5 rounded-lg bg-rose-50 dark:bg-rose-500/20 border border-rose-300 dark:border-rose-500/40 text-[11px] text-rose-900 dark:text-rose-200 animate-pulse">
          <span className="font-bold flex-shrink-0 text-rose-800 dark:text-rose-300">🛑 0DTE Bailout Alert:</span>
          <span className="truncate flex-1 font-sans font-medium" title={alert.stagnation_bailout_reason}>
            {alert.stagnation_bailout_reason || '0DTE Option Stagnant post-13:30 IST. Scratch position at market immediately.'}
          </span>
        </div>
      )}

      {/* ── Institutional 5-Tier Execution Runway (Entry, SL, T1, T2, T3) ── */}
      <TradeExecutionMatrix
        alert={alert}
        levels={executionLevels}
        isBull={isBull}
        isDerivative={isDerivative}
        currentPrice={currentPrice}
        trailingStop={alert.trailing_stop}
        slRationale={alert.actionable_plan?.trade_plan?.sl_rationale}
        tradePlan={alert.actionable_plan?.trade_plan || null}
        marketStatus={alert.market_status || alert.actionable_plan?.market_status?.status || 'SESSION_CLOSED'}
        expiryInfo={expiryInfo}
        densityMode={densityMode}
        defaultPlaybookExpanded={!embedded}
        hideHeaderBadges={embedded}
        spotPrice={spotNum}
      />

      {/* ── L2/L3 Order Book DOM Ladder ── */}
      {showDomLadder && (
        <div className="rounded-xl border border-cyan-500/30 overflow-hidden bg-panel/90 shadow-md">
          <DepthLadderWidget
            symbol={alert.contract_symbol || alert.symbol}
            compact={densityMode === 'compact'}
            currentPrice={currentPrice}
            stopLoss={executionLevels?.sl || alert.stop_loss}
            target={executionLevels?.t1 || alert.target_level}
            noChaseBoundary={executionLevels?.no_chase_boundary || alert.no_chase_boundary}
            onPriceSelect={(selectedPrice) => {
              if (onOpenTicket) {
                onOpenTicket({
                  ...alert,
                  price: selectedPrice,
                })
              }
            }}
          />
        </div>
      )}

      {/* ── 6-Seat Predatory Execution Pipeline Diagnostic Drawer ── */}
      {showPredatoryDrawer && (
        <PredatoryPipelineDrawer
          alert={alert}
          isOpen={true}
          onClose={() => setShowPredatoryDrawer(false)}
        />
      )}

      {/* ── Progressive Disclosure Deep Dive Drawer (Plan details, Hedge, Matched chips, Full metrics) ── */}
      {showDetails && (
        <div className="space-y-2 pt-2 border-t border-border/30 animate-slide-up-fade">
          {/* Runner Alternative (High Beta) */}
          {(alert.actionable_plan?.runner_strike || alert.actionable_plan?.runner_alternative) && !isInvalidated && (
            <div className="flex items-center justify-between p-2.5 rounded-xl border border-purple-500/30 bg-purple-500/10 text-xs flex-wrap gap-1.5">
              <div className="flex items-center gap-1.5 font-bold text-purple-300">
                <span className="text-sm">🚀</span>
                <span className="uppercase tracking-wider text-[10px]">
                  Runner Alternative (High Beta):
                </span>
                <code className="font-mono text-purple-200 bg-purple-500/25 px-1.5 py-0.5 rounded text-[11px] border border-purple-400/40">
                  {alert.actionable_plan.runner_strike?.symbol || alert.actionable_plan.runner_strike?.contract_symbol || alert.actionable_plan.runner_alternative}
                </code>
                {alert.actionable_plan.runner_strike?.ltp && (
                  <span className="text-zinc-300 font-mono text-[10px]">
                    (Opt CMP: ₹{alert.actionable_plan.runner_strike.ltp})
                  </span>
                )}
              </div>
              {onOpenOrderTicket && alert.actionable_plan.runner_strike?.symbol && (
                <button
                  type="button"
                  onClick={() => onOpenOrderTicket({
                    symbol: alert.actionable_plan.runner_strike.symbol,
                    exchange: alert.exchange || 'NFO',
                    price: alert.actionable_plan.runner_strike.ltp || 0,
                  })}
                  className="btn btn-xs text-[11px] px-2 py-0.5 font-black bg-purple-500/25 hover:bg-purple-500/35 text-purple-100 border border-purple-400/50 rounded transition-all"
                  title="1-Click Trade: Open pre-populated Order Ticket for Runner Strike"
                >
                  ⚡ Trade Runner
                </button>
              )}
            </div>
          )}

          {/* Hedging & Defined-Risk Structure Advice */}
          {(alert.actionable_plan?.structure_advice || alert.actionable_plan?.trade_plan?.structure_advice) && !isInvalidated && (
            <div className="p-2.5 rounded-xl border border-indigo-500/30 bg-indigo-500/10 text-xs space-y-1">
              <div className="flex items-center gap-1.5 font-bold text-indigo-300">
                <span className="text-sm">🛡️</span>
                <span className="uppercase tracking-wider text-[10px]">
                  HEDGE STRUCTURE RECOMMENDED:{' '}
                  {(
                    alert.actionable_plan?.options_recommended_structure ||
                    alert.actionable_plan?.trade_plan?.options_recommended_structure ||
                    'DEFINED_RISK_SPREAD'
                  ).replace(/_/g, ' ')}
                </span>
              </div>
              <p className="text-zinc-800 dark:text-zinc-200 text-[11px] leading-relaxed">
                {alert.actionable_plan?.structure_advice || alert.actionable_plan?.trade_plan?.structure_advice}
              </p>
              {(alert.actionable_plan?.session_clock_note || alert.actionable_plan?.trade_plan?.session_clock_note) && (
                <p className="text-amber-300/90 text-[10px] font-mono pt-0.5 border-t border-indigo-500/20">
                  {alert.actionable_plan?.session_clock_note || alert.actionable_plan?.trade_plan?.session_clock_note}
                </p>
              )}
            </div>
          )}

          {/* Institutional Trade Plan & Strategy Rationales */}
          {alert.actionable_plan?.trade_plan && !isInvalidated && (
            <div className="p-2.5 rounded-xl border border-indigo-500/30 bg-indigo-500/5 space-y-1.5 text-xs">
              <div className="flex items-center justify-between flex-wrap gap-1.5">
                <div className="flex items-center gap-1.5">
                  <span className="text-sm">🔬</span>
                  <span className="font-black text-indigo-300 text-[10px] uppercase tracking-wider">
                    Institutional Trade Plan & Strategy Rationales
                  </span>
                </div>
                {alert.actionable_plan.trade_plan.asymmetry_verdict && (
                  <span className="text-[11px] font-mono font-bold px-1.5 py-0.2 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 uppercase">
                    {alert.actionable_plan.trade_plan.asymmetry_verdict}
                  </span>
                )}
              </div>

              <div className="space-y-1 pt-1 border-t border-indigo-500/20 text-[11px]">
                {alert.actionable_plan.trade_plan.sl_rationale && (
                  <div>
                    <span className="text-rose-400 font-bold">Stop Rationale: </span>
                    <span className="text-zinc-300">{alert.actionable_plan.trade_plan.sl_rationale}</span>
                  </div>
                )}
                {alert.actionable_plan.trade_plan.t1_rationale && (
                  <div>
                    <span className="text-emerald-400 font-bold">Target 1 Rationale: </span>
                    <span className="text-zinc-300">{alert.actionable_plan.trade_plan.t1_rationale}</span>
                    {alert.actionable_plan.trade_plan.eta_t1_str && (
                      <span className="ml-1.5 text-cyan-400 font-mono text-[10px]">({alert.actionable_plan.trade_plan.eta_t1_str})</span>
                    )}
                  </div>
                )}
                {alert.actionable_plan.trade_plan.t2_rationale && (
                  <div>
                    <span className="text-cyan-400 font-bold">Target 2 / Runner: </span>
                    <span className="text-zinc-300">{alert.actionable_plan.trade_plan.t2_rationale}</span>
                  </div>
                )}
              </div>
            </div>
          )}

          {/* Filter Conditions & Setup Criteria Matched */}
          {alert.metrics?.matched_factors && alert.metrics.matched_factors.length > 0 && (
            <div className="p-2 rounded-xl border border-gold/30 bg-gold/5 space-y-1 text-xs">
              <div className="flex items-center justify-between flex-wrap gap-1.5">
                <span className="font-black text-gold flex items-center gap-1.5 text-[10px] uppercase tracking-wider">
                  <span>⚡</span> Filter Conditions & Setup Criteria Matched ({alert.metrics.matched_factors.length})
                </span>
                <div className="flex items-center gap-2 flex-wrap">
                  {alert.metrics.similarity_score ? (
                    <span className="text-[11px] font-mono px-1.5 py-0.2 rounded bg-gold/20 text-gold border border-gold/40 font-bold">
                      {alert.metrics.similarity_score}% Archetype Match {alert.metrics.closest_archetype ? `· ${alert.metrics.closest_archetype}` : ''}
                    </span>
                  ) : null}
                  {alert.metrics.expected_rr ? (
                    <span className="text-[11px] font-mono px-1.5 py-0.2 rounded bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 font-bold">
                      Expected R:R {alert.metrics.expected_rr}:1
                    </span>
                  ) : null}
                </div>
              </div>
              <div className="flex flex-wrap gap-1 pt-0.5">
                {alert.metrics.matched_factors.map((factor, idx) => (
                  <span
                    key={idx}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-surface/90 border border-gold/20 text-[10px] font-sans text-zinc-800 dark:text-zinc-200"
                  >
                    <span className="text-emerald-400 font-bold text-xs">✓</span>
                    <span>{factor}</span>
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Quantitative Proof Metrics Grid */}
          {alert.metrics && Object.keys(alert.metrics).length > 0 && (
            <div
              className="grid grid-cols-2 sm:grid-cols-4 gap-1.5 p-2 rounded-xl text-[10px] font-mono"
              style={{ background: 'var(--color-elevated)', border: '1px solid var(--color-border-subtle)' }}
            >
              {alert.metrics.vol_oi_ratio !== undefined && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">Vol / OI Ratio</span>
                  <span className="font-bold text-gold">{alert.metrics.vol_oi_ratio}x</span>
                </div>
              )}
              {alert.metrics.oi_change_pct !== undefined && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">Δ OI Unwinding</span>
                  <span className={`font-bold ${alert.metrics.oi_change_pct < 0 ? 'text-rose-400' : 'text-emerald-400'}`}>
                    {alert.metrics.oi_change_pct}%
                  </span>
                </div>
              )}
              {alert.metrics.dist_to_pivot_pct !== undefined && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">Pivot Distance</span>
                  <span className="font-bold text-emerald-400">{alert.metrics.dist_to_pivot_pct}%</span>
                </div>
              )}
              {alert.metrics.dist_to_uc_pct !== undefined && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">To Circuit Ceiling</span>
                  <span className="font-bold text-rose-400">{alert.metrics.dist_to_uc_pct}%</span>
                </div>
              )}
              {alert.metrics.rvol !== undefined && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">RVOL 20D</span>
                  <span className="font-bold text-cyan-400">{alert.metrics.rvol}x</span>
                </div>
              )}
              {alert.metrics.spot !== undefined && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">Underlying Spot</span>
                  <span className="font-bold">₹{alert.metrics.spot}</span>
                </div>
              )}
              {alert.target_level > 0 && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">Target</span>
                  <span className="font-bold text-emerald-400">₹{alert.target_level}</span>
                </div>
              )}
              {alert.stop_loss > 0 && (
                <div>
                  <span className="text-[10px] text-muted uppercase block">Stop Loss</span>
                  <span className="font-bold text-rose-400">₹{alert.stop_loss}</span>
                </div>
              )}
            </div>
          )}

          {/* Multi-Attempt History Drawer */}
          {historyAttempts && historyAttempts.length > 0 && (
            <div className="rounded-xl border border-border/60 bg-surface/50 p-2 text-xs space-y-1.5">
              <div className="flex items-center justify-between">
                <span className="font-bold text-[10px] text-muted flex items-center gap-1.5">
                  <span>📜</span> Attempt History ({historyAttempts.length + 1} total calls):
                </span>
                <button
                  onClick={() => setShowHistory((v) => !v)}
                  className="text-[11px] text-gold hover:underline font-mono font-bold"
                >
                  {showHistory ? 'Hide Attempts ▲' : `Show ${historyAttempts.length} Older Attempt${historyAttempts.length > 1 ? 's' : ''} ▼`}
                </button>
              </div>

              {showHistory && (
                <div className="space-y-1 pt-1 border-t border-border/40 animate-slide-up-fade">
                  {historyAttempts.map((hist, idx) => (
                    <div
                      key={hist.alert_id || idx}
                      className="p-1.5 rounded-lg bg-panel/70 border border-border/40 flex items-center justify-between gap-2 text-[10px]"
                    >
                      <div className="flex items-center gap-1.5">
                        <span>{hist.is_invalidated ? '🛑' : '⚡'}</span>
                        <div>
                          <span className="font-semibold text-text">
                            Attempt #{historyAttempts.length - idx}: {hist.headline || hist.alert_type}
                          </span>
                          <p className="text-[11px] text-muted font-mono">
                            {hist.invalidated_at || hist.created_at || 'Previous'} · Trigger: ₹{hist.trigger_level} · SL: ₹{hist.stop_loss}
                          </p>
                        </div>
                      </div>
                      <span className="text-[10px] font-mono px-1.5 py-0.2 rounded bg-rose-500/20 text-rose-300 font-bold">
                        {hist.is_invalidated ? 'INVALIDATED' : hist.stage}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}

    </>
  )
}
