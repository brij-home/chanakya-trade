import Badge from '../../Common/Badge'
import { formatPct } from '../../../utils/formatINR'
import { useOverlayRegistration } from '../../../hooks/useOverlayRegistration'

export default function ScannerDecisionMatrixDrawer({
  isDrawerOpen,
  setIsDrawerOpen,
  activeCandidate,
  decisionMatrix,
  decisionLoading,
  activeDrawerTab,
  setActiveDrawerTab,
  sizerCapital,
  setSizerCapital,
  sizerRiskPct,
  setSizerRiskPct,
  calculatedPosition,
  chatMessages,
  chatInput,
  setChatInput,
  chatLoading,
  chatScrollRef,
  handleSendDrawerChat,
  onOpenOrderTicket,
  getTicker,
}) {
  const { zIndex } = useOverlayRegistration(
    'scanner_decision_drawer',
    isDrawerOpen,
    () => setIsDrawerOpen(false)
  )
  if (!isDrawerOpen) return null
  return (
    <>
        {isDrawerOpen && (
    <div
      className="fixed inset-0 flex justify-end bg-black/30 dark:bg-black/65 backdrop-blur-sm animate-in fade-in duration-150"
      style={{ zIndex }}
      onClick={() => setIsDrawerOpen(false)}
    >
      <div
        className="w-full max-w-2xl h-full flex flex-col border-l border-border bg-panel shadow-modal overflow-hidden font-ui animate-in slide-in-from-right duration-200"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Drawer Header */}
        <div className="flex items-center justify-between px-5 py-3.5 border-b border-border bg-surface">
          <div className="flex items-center gap-3">
            <span className="text-2xl p-1.5 rounded-lg bg-panel border border-border">
              {activeCandidate?.sector_icon || '🏢'}
            </span>
            <div>
            <div className="flex items-center gap-2">
              <h2 className="text-base font-bold text-text">{activeCandidate?.symbol}</h2>
              <span className="text-xs text-muted">| {activeCandidate?.name}</span>
              <Badge
                variant={decisionMatrix?.verdict?.includes('BUY') ? 'emerald' : 'gold'}
                size="sm"
              >
                {decisionMatrix?.verdict || 'ANALYZING...'}
              </Badge>
            </div>
            <p className="text-[11px] text-muted">
              {(() => {
                const liveTick = getTicker(activeCandidate?.symbol)
                const livePrice = liveTick?.ltp != null && liveTick.ltp > 0 ? liveTick.ltp : null
                const displayLtp = livePrice ?? activeCandidate?.ltp
                return (
                  <>
                    <span className="font-mono font-bold text-text">LTP: ₹{displayLtp}</span>
                    {livePrice ? (
                      <span className="ml-1 text-[11px] text-emerald-500 font-mono">● LIVE</span>
                    ) : (
                      <span className="ml-1 text-[11px] text-muted font-mono">EOD</span>
                    )}
                  </>
                )
              })()}
              {' '}({formatPct(activeCandidate?.day_change_pct).text}) •{' '}
              {activeCandidate?.sector} •{' '}
              <span className="text-text font-mono font-bold">{activeCandidate?.cap_tier} CAP</span> •{' '}
              <span className="font-mono">Turnover: ₹{activeCandidate?.turnover_20d_cr ? activeCandidate.turnover_20d_cr.toFixed(2) : '0.00'} Cr/d</span>
            </p>
          </div>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => {
                if (onOpenOrderTicket && activeCandidate) {
                  const liveTick = getTicker(activeCandidate.symbol)
                  const livePrice = liveTick?.ltp != null && liveTick.ltp > 0 ? liveTick.ltp : null
                  const spotRef = livePrice ?? activeCandidate.ltp
                  const isExtended = Boolean(
                    activeCandidate.is_extended ||
                      activeCandidate.extension_status === 'OVEREXTENDED_WAIT' ||
                      (activeCandidate.no_chase_boundary > 0 && spotRef > activeCandidate.no_chase_boundary)
                  )
                  const limitPrice = activeCandidate.pullback_limit_entry > 0 ? activeCandidate.pullback_limit_entry : activeCandidate.entry_price
                  onOpenOrderTicket({
                    symbol: activeCandidate.symbol,
                    exchange: 'NSE',
                    price: isExtended ? limitPrice : (livePrice ?? activeCandidate.entry_price),
                    orderType: isExtended ? 'LIMIT' : undefined,
                    stopLoss: activeCandidate.stop_loss,
                    target: activeCandidate.target_1,
                    _priceSource: isExtended ? 'ANTI_FOMO_PULLBACK_LIMIT' : (livePrice ? 'LIVE' : 'EOD_ENTRY'),
                  })
                }
              }}
              className={`text-xs font-bold px-3 py-1.5 rounded-lg border transition-all cursor-pointer ${
                activeCandidate?.circuit_state === 'UPPER_CIRCUIT_LOCKED'
                  ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border-rose-500/30'
                  : (activeCandidate?.is_extended || activeCandidate?.extension_status === 'OVEREXTENDED_WAIT')
                  ? 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30 hover:bg-amber-500/25'
                  : 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30 hover:bg-emerald-500/25'
              }`}
              title={activeCandidate?.circuit_state === 'UPPER_CIRCUIT_LOCKED' ? 'Stock is Upper Circuit Locked' : (activeCandidate?.is_extended ? 'Overextended: stage Limit Order at Pullback Entry' : 'Open Order Ticket')}
            >
              {activeCandidate?.circuit_state === 'UPPER_CIRCUIT_LOCKED'
                ? '🔒 Circuit Ticket (Limit)'
                : (activeCandidate?.is_extended || activeCandidate?.extension_status === 'OVEREXTENDED_WAIT')
                ? '⏳ Limit @ Pullback'
                : '⚡ Order Ticket'}
            </button>
            <button
              type="button"
              onClick={() => setIsDrawerOpen(false)}
              className="w-7 h-7 rounded-lg flex items-center justify-center text-muted hover:text-text border border-border hover:bg-black/5 dark:hover:bg-white/10 transition-all cursor-pointer"
            >
              ✕
            </button>
          </div>
        </div>

        {/* Drawer Body Scroll */}
        <div className="flex-1 overflow-y-auto p-5 space-y-4">
          {decisionLoading && !decisionMatrix ? (
            <div className="flex flex-col items-center justify-center h-48 gap-3">
              <div className="w-8 h-8 rounded-full border-2 border-t-transparent animate-spin border-amber-400" />
              <span className="text-xs font-mono text-muted uppercase tracking-wider">
                Assembling 5-Persona Council & Synthesizing 5W+H Decision Matrix...
              </span>
            </div>
          ) : (
            <>
              {/* Upper Circuit Locked Warning Shield */}
              {activeCandidate?.circuit_state === 'UPPER_CIRCUIT_LOCKED' && (
                <div className="p-3.5 rounded-xl bg-rose-500/15 border border-rose-500/30 text-rose-800 dark:text-rose-200 text-xs flex items-start gap-2.5 shadow-sm">
                  <span className="text-xl">🔒</span>
                  <div className="space-y-1">
                    <span className="font-bold text-rose-700 dark:text-rose-300 block text-xs tracking-wide uppercase font-mono">
                      Upper Circuit Locked (100% Buyers / Zero Sellers)
                    </span>
                    <p className="text-[11px] leading-relaxed text-rose-900/80 dark:text-rose-200/90 font-ui">
                      Stock is frozen at upper price band. Immediate Market buy orders will be REJECTED by exchange matching engines. Place a Limit GTT order at the circuit band or wait for volatility unlocks before entering.
                    </p>
                  </div>
                </div>
              )}

              {/* 10-Second Executive Decision Matrix Hero Card */}
              <div className="p-4 rounded-xl border border-gold/35 bg-gradient-to-br from-gold-dim/60 to-panel space-y-3 font-ui shadow-xs">
                <div className="flex items-center justify-between flex-wrap gap-2">
                  <div className="flex items-center gap-2">
                    <span className="text-xs font-mono font-bold uppercase tracking-wider text-muted">
                      10-Second Executive Verdict:
                    </span>
                    <span
                      className={`text-xs px-2.5 py-0.5 rounded-full font-bold uppercase font-mono ${
                        activeCandidate?.circuit_state === 'UPPER_CIRCUIT_LOCKED'
                          ? 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30'
                          : activeCandidate?.executive_verdict?.includes('STRONG')
                          ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border border-emerald-500/30'
                          : 'bg-amber-500/15 text-amber-700 dark:text-amber-300 border border-amber-500/30'
                      }`}
                    >
                      {activeCandidate?.executive_verdict || '⚡ HIGH CONVICTION SETUP'}
                    </span>
                  </div>
                  <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-panel border border-border text-emerald-600 dark:text-emerald-400 font-bold">
                    {activeCandidate?.data_quality_label || '💾 0ms Local Cache'}
                  </span>
                </div>

                <p className="text-xs text-text leading-relaxed font-medium">
                  {activeCandidate?.executive_summary || activeCandidate?.catalyst_summary}
                </p>

                {/* 3-Pillar Confluence Scoreboard */}
                <div className="grid grid-cols-4 gap-2 pt-1 border-t border-border/50 text-center font-mono">
                  <div className="p-2 rounded bg-panel/70 border border-border/70">
                    <span className="text-[11px] text-muted uppercase block font-ui">⚡ Technical</span>
                    <span className="text-xs font-bold text-cyan-700 dark:text-cyan-400">
                      {activeCandidate?.technical_score != null ? `${activeCandidate.technical_score}/40` : '—'}
                    </span>
                  </div>
                  <div className="p-2 rounded bg-panel/70 border border-border/70">
                    <span className="text-[11px] text-muted uppercase block font-ui">🔄 Sector</span>
                    <span className="text-xs font-bold text-amber-700 dark:text-amber-400">
                      {activeCandidate?.sector_score != null ? `${activeCandidate.sector_score}/30` : '—'}
                    </span>
                  </div>
                  <div className="p-2 rounded bg-panel/70 border border-border/70">
                    <span className="text-[11px] text-muted uppercase block font-ui">🛡️ Forensic</span>
                    <span className="text-xs font-bold text-emerald-700 dark:text-emerald-400">
                      {activeCandidate?.quality_score != null ? `${activeCandidate.quality_score}/30` : '—'}
                    </span>
                  </div>
                  <div className="p-2 rounded bg-panel/70 border border-border/70">
                    <span className="text-[11px] text-muted uppercase block font-ui">🎯 R:R</span>
                    <span className="text-xs font-bold text-text">
                      {activeCandidate?.risk_reward_ratio != null ? `1:${activeCandidate.risk_reward_ratio}` : '—'}
                    </span>
                  </div>
                </div>
              </div>

              {/* Confluence Radar Ribbon */}
              <div className="p-3 rounded-xl border border-border bg-surface grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2 text-center font-mono">
                <div>
                  <span className="text-[10px] text-muted uppercase block">Minervini</span>
                  <span className="text-xs font-bold text-text">
                    {activeCandidate?.trend_template_passed}/8 ({activeCandidate?.weinstein_stage?.replace('STAGE_', 'S')})
                  </span>
                </div>
                <div>
                  <span className="text-[10px] text-muted uppercase block">Squeeze / VCP</span>
                  <span className="text-xs font-bold text-cyan-700 dark:text-cyan-400">
                    {activeCandidate?.squeeze_state === 'COILING'
                      ? `Coiling (${activeCandidate?.squeeze_duration}b)`
                      : activeCandidate?.vcp_detected
                      ? `VCP ${activeCandidate?.vcp_tightness_pct}%`
                      : 'Normal'}
                  </span>
                </div>
                <div>
                  <span className="text-[10px] text-muted uppercase block">RVOL (20D)</span>
                  <span className="text-xs font-bold text-emerald-700 dark:text-emerald-400">
                    {activeCandidate?.rvol_20d}x
                  </span>
                </div>
                <div>
                  <span className="text-[10px] text-muted uppercase block">Sector RRG</span>
                  <span className="text-xs font-bold text-amber-700 dark:text-amber-400">
                    {activeCandidate?.rrg_quadrant} ({activeCandidate?.sector_tailwind_score}/100)
                  </span>
                </div>
                <div>
                  <span className="text-[10px] text-muted uppercase block">20D Liq</span>
                  <span className="text-xs font-bold text-text">
                    ₹{activeCandidate?.turnover_20d_cr ? activeCandidate.turnover_20d_cr.toFixed(1) : '0.0'} Cr
                  </span>
                </div>
                <div>
                  <span className="text-[10px] text-muted uppercase block">W-Trend</span>
                  <span className={`text-xs font-bold ${activeCandidate?.weekly_stage === 'STAGE_2_UPTREND' ? 'text-yellow-700 dark:text-yellow-400' : 'text-muted'}`}>
                    {activeCandidate?.weekly_stage === 'STAGE_2_UPTREND' ? '👑 W-Stage 2' : 'Neutral'}
                  </span>
                </div>
              </div>

              {/* 5W+H Navigation Tabs */}
              <div className="flex items-center gap-1 border-b border-border pb-1 text-xs">
                {[
                  { id: 'what', label: '🎯 WHAT (Thesis)', icon: '' },
                  { id: 'where', label: '📍 WHERE (Levels)', icon: '' },
                  { id: 'when', label: '⏰ WHEN (Timing)', icon: '' },
                  { id: 'how', label: '🛠️ HOW (Execution)', icon: '' },
                  { id: 'correlations', label: '🌐 CORRELATIONS', icon: '' },
                  { id: 'invalidation', label: '⚠️ INVALIDATION', icon: '' },
                ].map((tab) => (
                  <button
                    key={tab.id}
                    type="button"
                    onClick={() => setActiveDrawerTab(tab.id)}
                    className={`px-2.5 py-1 rounded-md font-bold text-xs transition-all cursor-pointer ${
                      activeDrawerTab === tab.id
                        ? 'bg-amber-500/20 text-amber-700 dark:text-amber-400 border border-amber-500/40'
                        : 'text-muted hover:text-text hover:bg-black/5 dark:hover:bg-white/5'
                    }`}
                  >
                    {tab.label}
                  </button>
                ))}
              </div>

              {/* Tab Content Panels */}
              <div className="p-4 rounded-xl border border-border bg-surface text-xs leading-relaxed">
                {activeDrawerTab === 'what' && (
                  <div className="space-y-3">
                    <div className="flex items-center justify-between">
                      <h3 className="font-bold text-text text-sm">
                        {decisionMatrix?.what?.thesis_title || 'Core Inflection Thesis'}
                      </h3>
                    </div>
                    <p className="text-text-dim">
                      {decisionMatrix?.what?.primary_catalyst}
                    </p>
                    <div>
                      <span className="font-bold text-amber-700 dark:text-amber-400 block mb-1">
                        🛡️ False Breakout Protection Checks:
                      </span>
                      <ul className="list-disc pl-4 space-y-1 text-muted">
                        {decisionMatrix?.what?.false_breakout_checks?.map((chk, i) => (
                          <li key={i}>{chk}</li>
                        ))}
                      </ul>
                    </div>
                  </div>
                )}

                {activeDrawerTab === 'where' && (
                  <div className="space-y-3 font-mono">
                    <div className="flex items-center justify-between">
                      <h3 className="font-bold text-text text-sm font-ui">
                        📍 Price Coordinates & Risk Boundaries
                      </h3>
                      {(() => {
                        const liveTick = getTicker(activeCandidate?.symbol)
                        const livePrice = liveTick?.ltp != null && liveTick.ltp > 0 ? liveTick.ltp : null
                        return livePrice ? (
                          <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30 flex items-center gap-1">
                            <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
                            LIVE FEED ACTIVE
                          </span>
                        ) : (
                          <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-amber-500/15 text-amber-600 dark:text-amber-400 border border-amber-500/30">
                            EOD BENCHMARK
                          </span>
                        )
                      })()}
                    </div>

                    {/* Live Price Context Strip */}
                    {(() => {
                      const liveTick = getTicker(activeCandidate?.symbol)
                      const livePrice = liveTick?.ltp != null && liveTick.ltp > 0 ? liveTick.ltp : null
                      const entryPrice = activeCandidate?.entry_price
                      const stopPrice = activeCandidate?.stop_loss
                      const t1Price = activeCandidate?.target_1
                      const distFromEntryPct = (livePrice && entryPrice) ? ((livePrice - entryPrice) / entryPrice * 100) : null
                      const isStopBreached = livePrice && stopPrice && livePrice <= stopPrice
                      const isTargetReached = livePrice && t1Price && livePrice >= t1Price

                      return (
                        <div className="space-y-2">
                          <div className="p-2.5 rounded-lg bg-panel border border-border flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-2">
                              <span className="text-muted font-ui text-[11px]">CMP:</span>
                              <span className="text-base font-bold text-text">
                                ₹{livePrice ? livePrice.toLocaleString('en-IN', { minimumFractionDigits: 2 }) : activeCandidate?.ltp?.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
                              </span>
                              {livePrice ? (
                                <span className="text-[11px] px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30 font-bold">
                                  LIVE
                                </span>
                              ) : (
                                <span className="text-[11px] px-1.5 py-0.5 rounded bg-elevated text-muted border border-border">
                                  EOD
                                </span>
                              )}
                            </div>
                            {distFromEntryPct != null && (
                              <div className="flex items-center gap-1 font-ui text-[11px]">
                                <span className="text-muted">Dist to Entry:</span>
                                <span className={`font-bold font-mono ${Math.abs(distFromEntryPct) <= 1 ? 'text-emerald-600 dark:text-emerald-400' : distFromEntryPct > 1 ? 'text-amber-600 dark:text-amber-400' : 'text-rose-600 dark:text-rose-400'}`}>
                                  {distFromEntryPct > 0 ? `+${distFromEntryPct.toFixed(2)}%` : `${distFromEntryPct.toFixed(2)}%`}
                                </span>
                              </div>
                            )}
                          </div>

                          {isStopBreached && (
                            <div className="p-2 rounded bg-rose-500/15 border border-rose-500/40 text-rose-700 dark:text-rose-300 text-xs font-ui flex items-center gap-2">
                              <span>⚠️</span>
                              <span>
                                <strong>SL BREACHED:</strong> Live price (₹{livePrice}) is at or below stop loss (₹{stopPrice}). Setup invalidated.
                              </span>
                            </div>
                          )}

                          {isTargetReached && (
                            <div className="p-2 rounded bg-emerald-500/15 border border-emerald-500/40 text-emerald-700 dark:text-emerald-300 text-xs font-ui flex items-center gap-2">
                              <span>🎯</span>
                              <span>
                                <strong>T1 REACHED:</strong> Live price (₹{livePrice}) has hit Target 1 (₹{t1Price}). Consider partial scale-out.
                              </span>
                            </div>
                          )}
                        </div>
                      )
                    })()}
                    <div className="grid grid-cols-2 gap-3 text-xs">
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="text-[10px] text-muted block font-ui">ENTRY ZONE</span>
                        <span className="font-bold text-text text-sm">
                          {decisionMatrix?.where?.entry_zone}
                        </span>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="text-[10px] text-muted block font-ui">STRUCTURAL SL</span>
                        <span className="font-bold text-rose-600 dark:text-rose-400 text-sm">
                          {decisionMatrix?.where?.stop_loss}
                        </span>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="text-[10px] text-muted block font-ui">T1 (+2R BE)</span>
                        <span className="font-bold text-emerald-600 dark:text-emerald-400 text-sm">
                          {decisionMatrix?.where?.target_1}
                        </span>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="text-[10px] text-muted block font-ui">T2 (+3.5R SWING)</span>
                        <span className="font-bold text-amber-600 dark:text-amber-400 text-sm">
                          {decisionMatrix?.where?.target_2}
                        </span>
                      </div>
                    </div>
                    <div className="p-2.5 rounded bg-panel border border-border flex items-center justify-between">
                      <span className="text-muted font-ui">🚀 T3 / Moonshot (+6.5R):</span>
                      <span className="font-bold text-purple-600 dark:text-purple-400">
                        {decisionMatrix?.where?.target_moonshot}
                      </span>
                    </div>
                    <p className="text-[11px] text-muted font-ui">
                      {decisionMatrix?.where?.sizing_guideline}
                    </p>
                  </div>
                )}

                {activeDrawerTab === 'when' && (
                  <div className="space-y-3">
                    <h3 className="font-bold text-text text-sm">
                      ⏰ Timing Window & Squeeze Countdown
                    </h3>
                    <div className="p-3 rounded-lg bg-panel border border-border space-y-2">
                      <div className="flex items-center justify-between">
                        <span className="text-muted">Timing Status:</span>
                        <span className="font-bold text-amber-600 dark:text-amber-400">
                          {decisionMatrix?.when?.timing_status}
                        </span>
                      </div>
                      <div className="flex items-center justify-between">
                        <span className="text-muted">Squeeze Status:</span>
                        <span className="text-text-dim">
                          {decisionMatrix?.when?.squeeze_countdown}
                        </span>
                      </div>
                      <div className="flex items-center justify-between">
                        <span className="text-muted">Time Invalidation Stop:</span>
                        <span className="text-text font-mono font-bold">
                          {decisionMatrix?.when?.time_stop_days} Trading Days
                        </span>
                      </div>
                      <div className="flex items-center justify-between">
                        <span className="text-muted">Holding Horizon:</span>
                        <span className="text-text font-bold">
                          {decisionMatrix?.when?.holding_period}
                        </span>
                      </div>
                    </div>
                  </div>
                )}

                {activeDrawerTab === 'how' && (
                  <div className="space-y-3">
                    <h3 className="font-bold text-text text-sm">
                      🛠️ Step-by-Step Tactical Execution Playbook
                    </h3>
                    <div className="space-y-2 text-text-dim">
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-amber-600 dark:text-amber-400 block mb-0.5">1. Order Type:</span>
                        <p>{decisionMatrix?.how?.order_strategy}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-emerald-600 dark:text-emerald-400 block mb-0.5">2. Scaling & Breakeven:</span>
                        <p>{decisionMatrix?.how?.scaling_plan}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-cyan-600 dark:text-cyan-400 block mb-0.5">3. Trailing Mechanics:</span>
                        <p>{decisionMatrix?.how?.trailing_mechanics}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-purple-600 dark:text-purple-400 block mb-0.5">4. Moonshot Compounder:</span>
                        <p>{decisionMatrix?.how?.moonshot_management}</p>
                      </div>
                    </div>
                  </div>
                )}

                {activeDrawerTab === 'correlations' && (
                  <div className="space-y-3">
                    <h3 className="font-bold text-text text-sm">
                      🌐 Cross-Market Dots Connected & Correlations
                    </h3>
                    <div className="space-y-2 text-text-dim">
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-text block mb-0.5">Global Macro Transmission:</span>
                        <p className="text-muted">{decisionMatrix?.correlations?.macro_regime}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-text block mb-0.5">Sector RRG Trajectory:</span>
                        <p className="text-muted">{decisionMatrix?.correlations?.sector_rrg_tailwind}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-text block mb-0.5">Options & Smart Money Flow:</span>
                        <p className="text-muted">{decisionMatrix?.correlations?.options_smart_money}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-text block mb-0.5">Crude Oil Transmission:</span>
                        <p className="text-muted">{decisionMatrix?.correlations?.crude_oil_impact}</p>
                      </div>
                    </div>
                  </div>
                )}

                {activeDrawerTab === 'invalidation' && (
                  <div className="space-y-3">
                    <h3 className="font-bold text-rose-600 dark:text-rose-400 text-sm">
                      ⚠️ Hard Structural Invalidation Triggers
                    </h3>
                    <div className="space-y-2 text-text-dim">
                      <div className="p-2.5 rounded bg-rose-500/10 border border-rose-500/30">
                        <span className="font-bold text-rose-600 dark:text-rose-400 block mb-0.5">Hard Stop Rule:</span>
                        <p>{decisionMatrix?.invalidation?.hard_stop_condition}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-amber-600 dark:text-amber-400 block mb-0.5">Time Stop Invalidation:</span>
                        <p>{decisionMatrix?.invalidation?.time_invalidation}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-text block mb-0.5">Structural Breakdown:</span>
                        <p>{decisionMatrix?.invalidation?.structural_failure}</p>
                      </div>
                      <div className="p-2.5 rounded bg-panel border border-border">
                        <span className="font-bold text-text block mb-0.5">Gap-Down Protocol:</span>
                        <p>{decisionMatrix?.invalidation?.gap_down_protocol}</p>
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Persona Council Insights */}
              {decisionMatrix?.council_insights?.length > 0 && (
                <div className="space-y-2">
                  <span className="text-[11px] font-bold text-muted font-mono uppercase">
                    Council Persona Testimonials:
                  </span>
                  <div className="space-y-2">
                    {decisionMatrix.council_insights.map((ins, i) => (
                      <div
                        key={i}
                        className="p-3 rounded-lg border border-border bg-surface text-xs"
                      >
                        <div className="flex items-center justify-between mb-1">
                          <span className="font-bold text-amber-600 dark:text-amber-400">{ins.persona}</span>
                          <span className="text-[10px] text-muted font-mono">{ins.style}</span>
                        </div>
                        <p className="text-text-dim leading-relaxed">{ins.commentary}</p>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {/* Interactive Position Sizer */}
              <div className="p-4 rounded-xl border border-border bg-surface space-y-3 font-mono">
                <div className="flex items-center justify-between font-ui">
                  <h4 className="font-bold text-text text-xs flex items-center gap-1.5">
                    <span>⚖️</span>
                    <span>ATR Volatility Position Sizer</span>
                  </h4>
                  <span className="text-[10px] text-muted">Max Risk Parity</span>
                </div>

                <div className="grid grid-cols-2 gap-3 text-xs">
                  <div>
                    <span className="text-[10px] text-muted block font-ui mb-1">Account Capital (₹):</span>
                    <input
                      type="number"
                      value={sizerCapital}
                      onChange={(e) => setSizerCapital(Number(e.target.value))}
                      className="w-full px-2.5 py-1.5 rounded bg-panel border border-border text-text font-bold outline-none focus:border-gold"
                    />
                  </div>
                  <div>
                    <span className="text-[10px] text-muted block font-ui mb-1">Max Risk (%):</span>
                    <input
                      type="number"
                      step="0.1"
                      value={sizerRiskPct}
                      onChange={(e) => setSizerRiskPct(Number(e.target.value))}
                      className="w-full px-2.5 py-1.5 rounded bg-panel border border-border text-amber-600 dark:text-amber-400 font-bold outline-none focus:border-gold"
                    />
                  </div>
                </div>

                <div className="p-2.5 rounded bg-panel border border-border grid grid-cols-3 gap-2 text-center text-xs">
                  <div>
                    <span className="text-[10px] text-muted font-ui block">ALLOCATED SHARES</span>
                    <span className="font-bold text-text text-sm">{calculatedPosition.shares}</span>
                  </div>
                  <div>
                    <span className="text-[10px] text-muted font-ui block">CAPITAL (₹)</span>
                    <span className="font-bold text-text text-sm">
                      ₹{calculatedPosition.capital.toLocaleString('en-IN', { maximumFractionDigits: 0 })}
                    </span>
                  </div>
                  <div>
                    <span className="text-[10px] text-muted font-ui block">MAX RISK (₹)</span>
                    <span className="font-bold text-rose-600 dark:text-rose-400 text-sm">
                      ₹{calculatedPosition.riskAmount.toLocaleString('en-IN', { maximumFractionDigits: 0 })}
                    </span>
                  </div>
                </div>
              </div>

              {/* Interactive Dot-Connecting Chat */}
              <div className="p-4 rounded-xl border border-border bg-surface space-y-3">
                <div className="flex items-center justify-between">
                  <h4 className="font-bold text-text text-xs flex items-center gap-1.5">
                    <span>💬</span>
                    <span>Ask Inflection Copilot (Connect Dots)</span>
                  </h4>
                  <span className="text-[10px] text-muted font-mono">Live Grounded AI</span>
                </div>

                {/* Quick Question Chips */}
                <div className="flex flex-wrap gap-1.5">
                  {[
                    'Why prefer this over a market order?',
                    'What if Crude Oil spikes?',
                    'Explain the exact invalidation rule',
                    'Check promoter pledging & governance',
                  ].map((chip, i) => (
                    <button
                      key={i}
                      type="button"
                      onClick={() => handleSendDrawerChat(chip)}
                      className="text-[10px] px-2 py-0.5 rounded-full border text-text-dim hover:text-amber-600 dark:hover:text-amber-400 hover:border-gold/40 bg-panel transition-all cursor-pointer"
                    >
                      {chip}
                    </button>
                  ))}
                </div>

                {/* Chat Messages Log */}
                <div
                  ref={chatScrollRef}
                  className="max-h-48 overflow-y-auto space-y-2 p-2.5 rounded-lg bg-panel border border-border text-xs"
                >
                  {chatMessages.map((msg, i) => (
                    <div
                      key={i}
                      className={`p-2 rounded-lg leading-relaxed ${
                        msg.role === 'user'
                          ? 'bg-amber-500/15 border border-amber-500/30 text-text ml-6'
                          : msg.role === 'system'
                          ? 'text-muted font-mono text-[10px]'
                          : 'bg-elevated border border-border text-text-dim mr-4'
                      }`}
                    >
                      <span className="font-bold text-[10px] block text-muted mb-0.5 uppercase font-mono">
                        {msg.role === 'user' ? 'You' : msg.role === 'assistant' ? 'Copilot' : 'System'}
                      </span>
                      <p>{msg.text}</p>
                    </div>
                  ))}
                  {chatLoading && (
                    <div className="text-[10px] text-muted font-mono animate-pulse">
                      Connecting dots & synthesizing answer...
                    </div>
                  )}
                </div>

                {/* Chat Input */}
                <div className="flex items-center gap-2">
                  <input
                    type="text"
                    placeholder="Ask anything about this setup..."
                    value={chatInput}
                    onChange={(e) => setChatInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') handleSendDrawerChat()
                    }}
                    className="flex-1 text-xs px-3 py-2 rounded-lg border outline-none text-text bg-panel border-border focus:border-gold transition-all"
                  />
                  <button
                    type="button"
                    onClick={() => handleSendDrawerChat()}
                    disabled={chatLoading || !chatInput.trim()}
                    className="text-xs font-bold px-3 py-2 rounded-lg border text-amber-600 dark:text-amber-400 bg-amber-500/15 border-amber-500/30 hover:bg-amber-500/25 transition-all cursor-pointer disabled:opacity-50"
                  >
                    Send
                  </button>
                </div>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )}
    </>
  )
}
