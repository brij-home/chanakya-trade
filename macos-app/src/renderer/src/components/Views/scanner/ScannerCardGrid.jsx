import VirtualizedCardList from '../../UI/VirtualizedCardList'

/**
 * ScannerCardGrid — Extracted virtualized card matrix view from InflectionScannerView.
 */
export default function ScannerCardGrid({
  filteredCandidates,
  openDecisionDrawer,
  getTicker,
  handleAddToIncubation,
  onNavigateToTerminal,
  setActiveView,
  onOpenOrderTicket,
}) {
  return (
    <VirtualizedCardList
      items={filteredCandidates}
      columns={3}
      threshold={24}
      estimateSize={320}
      className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3"
      getItemKey={(c) => c.symbol}
      renderItem={(c) => (
        <div
          key={c.symbol}
          onClick={() => openDecisionDrawer(c)}
          className="rounded-xl border border-border bg-surface p-3.5 flex flex-col justify-between gap-3 shadow-xs hover:shadow-md hover:border-amber-500/40 transition-all cursor-pointer group"
        >
          {/* Header */}
          <div className="flex items-start justify-between gap-2">
            <div className="flex items-center gap-2.5">
              <span className="text-2xl p-1.5 rounded-lg bg-panel border border-border">
                {c.sector_icon || '🏢'}
              </span>
              <div>
                <div className="flex items-center gap-1.5">
                  <span className="font-bold text-text text-sm group-hover:text-amber-600 dark:group-hover:text-amber-400 transition-colors">
                    {c.symbol}
                  </span>
                  {c.executive_verdict && (
                    <span
                      className={`text-[10px] font-bold px-1.5 py-0.2 rounded uppercase font-mono ${
                        c.executive_verdict.includes('CIRCUIT')
                          ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30'
                          : c.executive_verdict.includes('STRONG')
                            ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30'
                            : 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30'
                      }`}
                    >
                      {c.executive_verdict}
                    </span>
                  )}
                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-panel border border-border text-muted">
                    {c.sector}
                  </span>
                </div>
                <span className="text-xs text-muted block truncate max-w-[180px]">{c.name}</span>
              </div>
            </div>

            <div className="w-9 h-9 rounded-xl flex items-center justify-center font-bold text-sm shadow-xs score-badge-gold">
              {c.inflection_score}
            </div>
          </div>

          {/* Badges Strip */}
          <div className="flex flex-wrap items-center gap-1.5">
            {c.horizon && (
              <span
                className={`text-[11px] font-bold px-1.5 py-0.5 rounded border uppercase font-mono ${
                  c.horizon === 'LONG_TERM'
                    ? 'bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30'
                    : c.horizon === 'SHORT_TERM'
                      ? 'bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border-cyan-500/30'
                      : 'bg-blue-500/15 text-blue-700 dark:text-blue-300 border-blue-500/30'
                }`}
                title={`Horizon: ${c.horizon}`}
              >
                {c.horizon === 'LONG_TERM' ? 'MULTIBAGGER' : c.horizon === 'SHORT_TERM' ? 'SHORT' : 'MID'}
              </span>
            )}
            {c.eta_label && (
              <span
                className="text-[11px] font-mono px-1.5 py-0.5 rounded bg-amber-500/10 text-amber-700 dark:text-amber-400 border border-amber-500/20"
                title={`ETA: ${c.eta_label}`}
              >
                {c.eta_label}
              </span>
            )}
            {c.cap_tier && (
              <span
                className={`text-[11px] font-bold px-1.5 py-0.5 rounded border uppercase font-mono ${
                  c.cap_tier === 'LARGE'
                    ? 'bg-blue-500/15 text-blue-700 dark:text-blue-300 border-blue-500/30'
                    : c.cap_tier === 'MID'
                      ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30'
                      : c.cap_tier === 'SMALL'
                        ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
                        : 'bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30'
                }`}
                title={`Market Cap Tier: ${c.cap_tier}`}
              >
                {c.cap_tier}
              </span>
            )}
            {c.circuit_state === 'UPPER_CIRCUIT_LOCKED' && (
              <span
                className="text-[11px] font-bold px-1.5 py-0.5 rounded bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/40"
                title="Upper Circuit Locked"
              >
                UC LOCKED
              </span>
            )}
            {c.weekly_stage === 'STAGE_2_UPTREND' && (
              <span
                className="text-[11px] font-bold px-1.5 py-0.5 rounded bg-yellow-500/15 text-yellow-800 dark:text-yellow-300 border border-yellow-500/30"
                title="Aligned with Weekly 30-week EMA Stage 2 Uptrend"
              >
                W-S2
              </span>
            )}
            <span className="text-[10px] font-semibold px-2 py-0.5 rounded bg-amber-500/10 text-amber-700 dark:text-amber-400 border border-amber-500/30">
              {c.archetype_label}
            </span>
            <span className="text-[10px] font-bold px-2 py-0.5 rounded bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border border-emerald-500/30">
              {c.timing_label}
            </span>
            {c.squeeze_state === 'COILING' && (
              <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-cyan-500/10 text-cyan-700 dark:text-cyan-400 border border-cyan-500/30">
                Coiling ({c.squeeze_duration}b)
              </span>
            )}
            {c.turnover_20d_cr > 0 && (
              <span className="text-[11px] font-mono px-1.5 py-0.5 rounded bg-panel border border-border text-muted">
                ₹{c.turnover_20d_cr.toFixed(1)} Cr/d
              </span>
            )}
            {c.vcp_detected && (
              <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-purple-500/10 text-purple-700 dark:text-purple-400 border border-purple-500/30">
                VCP {c.vcp_tightness_pct}%
              </span>
            )}
            {(c.is_extended || c.extension_status === 'OVEREXTENDED_WAIT') && (
              <span
                className="text-[10px] font-bold px-1.5 py-0.5 rounded bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30"
                title="Anti-FOMO Guard: Price extended past structural anchor. Place limit at Pullback Entry."
              >
                WAIT PULLBACK · ≤₹{(c.no_chase_boundary || c.entry_price || 0).toFixed(1)}
              </span>
            )}
          </div>

          {/* 3-Pillar Score Micro Strip & Executive Summary */}
          <div className="space-y-1.5 font-mono">
            <div className="flex items-center justify-between text-[10px] p-1.5 rounded bg-panel border border-border">
              <span className="text-cyan-700 dark:text-cyan-400 font-semibold">
                Tech {c.technical_score != null ? c.technical_score : '—'}/40
              </span>
              <span className="text-muted">·</span>
              <span className="text-amber-700 dark:text-amber-400 font-semibold">
                Sector {c.sector_score != null ? c.sector_score : '—'}/30
              </span>
              <span className="text-muted">·</span>
              <span className="text-emerald-700 dark:text-emerald-400 font-semibold">
                Qual {c.quality_score != null ? c.quality_score : '—'}/30
              </span>
            </div>
            {c.executive_summary && (
              <p className="text-[11px] text-text-dim leading-relaxed font-ui line-clamp-2 px-1">
                {c.executive_summary}
              </p>
            )}
          </div>

          {/* Trade Setup Coordinates */}
          <div className="p-2.5 rounded-lg bg-panel border border-border font-mono text-xs space-y-2">
            <div className="grid grid-cols-3 gap-2 text-center pb-2 border-b border-border/60">
              {(() => {
                const liveTick = getTicker(c.symbol)
                const livePrice = liveTick?.ltp != null && liveTick.ltp > 0 ? liveTick.ltp : null
                const displayLtp = livePrice ?? c.ltp
                const entryDelta = c.entry_price > 0 ? ((displayLtp - c.entry_price) / c.entry_price) * 100 : null
                return (
                  <div className="flex flex-col items-center">
                    <span className="text-[10.5px] text-muted block">
                      LTP {livePrice ? <span className="text-emerald-500 text-[10px] ml-0.5">LIVE</span> : <span className="text-muted text-[10px] ml-0.5">EOD</span>}
                    </span>
                    <span className="font-bold text-text">₹{displayLtp.toLocaleString('en-IN', { minimumFractionDigits: 1 })}</span>
                    {entryDelta != null && (
                      <span
                        className={`text-[10px] ${
                          Math.abs(entryDelta) <= 1 ? 'text-emerald-600 dark:text-emerald-400 font-bold' : entryDelta > 3 ? 'text-amber-600 dark:text-amber-400' : 'text-muted'
                        }`}
                      >
                        {entryDelta >= 0 ? '+' : ''}
                        {entryDelta.toFixed(1)}% vs entry
                      </span>
                    )}
                  </div>
                )
              })()}
              <div>
                <span className="text-[10.5px] text-muted block">
                  {c.is_extended || c.extension_status === 'OVEREXTENDED_WAIT' ? 'PULLBACK LIMIT' : 'ENTRY'}
                </span>
                <span className="font-bold text-text">
                  ₹{(c.pullback_limit_entry > 0 && c.is_extended ? c.pullback_limit_entry : c.entry_price).toFixed(1)}
                </span>
                {c.no_chase_boundary > 0 && (
                  <span className="block text-[9.5px] text-rose-600 dark:text-rose-400">
                    Max ₹{c.no_chase_boundary.toFixed(1)}
                  </span>
                )}
              </div>
              <div>
                <span className="text-[10.5px] text-muted block">STOP LOSS</span>
                <span className="font-bold text-rose-600 dark:text-rose-400">₹{c.stop_loss.toFixed(1)}</span>
              </div>
            </div>

            <div className="grid grid-cols-4 gap-1 text-center">
              <div className="p-1 rounded bg-surface/50 border border-emerald-500/20" title="Target 1: +2.0R Breakeven Scale-out">
                <span className="text-[11px] text-emerald-600 dark:text-emerald-400 font-semibold block">T1 (+2R)</span>
                <span className="font-bold text-emerald-600 dark:text-emerald-400 text-xs">₹{c.target_1.toFixed(1)}</span>
              </div>
              <div className="p-1 rounded bg-surface/50 border border-amber-500/20" title="Target 2: +3.5R Positional Swing Target">
                <span className="text-[11px] text-amber-600 dark:text-amber-400 font-semibold block">T2 (+3.5R)</span>
                <span className="font-bold text-amber-600 dark:text-amber-400 text-xs">
                  ₹{(c.target_2 || c.entry_price + 3.5 * Math.max(0.5, c.entry_price - c.stop_loss)).toFixed(1)}
                </span>
              </div>
              <div className="p-1 rounded bg-surface/50 border border-purple-500/20" title="Moonshot Target: +6.5R Multibagger Horizon">
                <span className="text-[11px] text-purple-600 dark:text-purple-400 font-semibold block">T3++</span>
                <span className="font-bold text-purple-600 dark:text-purple-400 text-xs">
                  ₹{(c.target_moonshot || c.entry_price + 6.5 * Math.max(0.5, c.entry_price - c.stop_loss)).toFixed(1)}
                </span>
              </div>
              <div className="p-1 rounded bg-surface/50 border border-border" title="Risk:Reward Multiple">
                <span className="text-[11px] text-muted block">PAYOFF</span>
                <span className="font-bold text-text text-xs">1:{c.risk_reward_ratio ?? '—'}</span>
              </div>
            </div>
          </div>

          {/* Action Buttons */}
          <div className="flex items-center justify-between pt-1" onClick={(e) => e.stopPropagation()}>
            <button
              type="button"
              onClick={() => openDecisionDrawer(c)}
              className="text-xs font-bold px-2.5 py-1.5 rounded-lg border border-gold/30 bg-gold/15 text-amber-600 dark:text-amber-400 hover:bg-gold/25 transition-all cursor-pointer"
            >
              AI Decision Matrix
            </button>

            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={(e) => handleAddToIncubation(c, e)}
                className="px-2 py-1.5 rounded-lg border border-purple-500/40 bg-purple-500/15 text-xs font-semibold text-purple-600 dark:text-purple-400 hover:bg-purple-500/25 transition-all cursor-pointer"
                title="Retain in Cycle Incubation Pipeline"
              >
                Retain
              </button>
              <button
                type="button"
                onClick={() => {
                  if (onNavigateToTerminal) onNavigateToTerminal(c.symbol)
                  else setActiveView('terminal')
                }}
                className="px-2.5 py-1.5 rounded-lg border border-border bg-elevated text-xs font-medium text-muted hover:text-text hover:border-subtle transition-all cursor-pointer"
              >
                Chart
              </button>
              <button
                type="button"
                onClick={() => {
                  if (onOpenOrderTicket) {
                    const liveTick = getTicker(c.symbol)
                    const livePrice = liveTick?.ltp != null && liveTick.ltp > 0 ? liveTick.ltp : null
                    const spotRef = livePrice ?? c.ltp
                    const isExtended = Boolean(
                      c.is_extended ||
                        c.extension_status === 'OVEREXTENDED_WAIT' ||
                        (c.no_chase_boundary > 0 && spotRef > c.no_chase_boundary)
                    )
                    const limitPrice = c.pullback_limit_entry > 0 ? c.pullback_limit_entry : c.entry_price
                    onOpenOrderTicket({
                      symbol: c.symbol,
                      exchange: 'NSE',
                      price: isExtended ? limitPrice : (livePrice ?? c.entry_price),
                      orderType: isExtended ? 'LIMIT' : undefined,
                      stopLoss: c.stop_loss,
                      target: c.target_1,
                      target2: c.target_2,
                      targetMoonshot: c.target_moonshot,
                      _priceSource: isExtended ? 'ANTI_FOMO_PULLBACK_LIMIT' : livePrice ? 'LIVE' : 'EOD_ENTRY',
                    })
                  }
                }}
                className={`px-2.5 py-1.5 rounded-lg border text-xs font-bold transition-all cursor-pointer ${
                  c.is_extended || c.extension_status === 'OVEREXTENDED_WAIT'
                    ? 'border-amber-500/40 bg-amber-500/15 text-amber-700 dark:text-amber-300 hover:bg-amber-500/25'
                    : 'border-emerald-500/30 bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 hover:bg-emerald-500/25'
                }`}
              >
                {c.is_extended || c.extension_status === 'OVEREXTENDED_WAIT' ? 'Limit' : 'Order'}
              </button>
            </div>
          </div>
        </div>
      )}
    />
  )
}
