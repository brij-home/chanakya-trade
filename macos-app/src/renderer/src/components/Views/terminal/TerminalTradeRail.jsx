import { getSymbolExchange } from '../../../data/universeData'

export default function TerminalTradeRail({
  curLtp,
  data,
  loading,
  onOpenOrderTicket,
  resolvedExchange,
  riskBudget,
  selectedSymbol,
  sendDraft,
  setRiskBudget,
  setShowRiskDetails,
  setup,
  showRiskDetails,
  universeStock,
}) {
  return (
        <div className="lg:col-span-3 space-y-3">

      {/* SIGNAL STATUS CARD */}
      {setup ? (
        <div className="rounded-2xl p-3.5 space-y-2.5 relative overflow-hidden" style={{
          background: 'var(--color-panel)',
          border: `1px solid ${setup?.action?.includes('SHORT') ? 'rgba(255,79,123,0.4)' : 'rgba(0,214,143,0.4)'}`,
          boxShadow: setup?.action?.includes('SHORT') ? 'var(--glow-rose)' : 'var(--glow-emerald)'
        }}>
          {/* Gradient accent top bar */}
          <div className="absolute top-0 left-0 right-0 h-0.5 rounded-t-2xl" style={{
            background: setup?.action?.includes('SHORT')
              ? 'linear-gradient(90deg, var(--color-rose), transparent)'
              : 'linear-gradient(90deg, var(--color-emerald), transparent)'
          }} />

          {/* Header */}
          <div className="flex items-center justify-between">
            <div>
              <span className="text-[11px] font-bold uppercase tracking-widest block" style={{ color: 'var(--color-muted)' }}>⚡ SMART ORDER STAGING GATE</span>
              <span className="text-xs font-bold font-mono" style={{ color: 'var(--color-text)' }}>{setup.symbol}</span>
            </div>
            <div className="flex flex-col items-end gap-1">
              <span className={`px-2 py-0.5 rounded-full text-[11px] font-bold border ${
                setup?.action?.includes('SHORT')
                  ? 'border-rose-500/40 text-rose-400'
                  : 'border-emerald-500/40 text-emerald-400'
              }`} style={{ background: setup?.action?.includes('SHORT') ? 'rgba(255,79,123,0.12)' : 'rgba(0,214,143,0.12)' }}>
                ● {setup?.status || 'READY'}
              </span>
              <span className={`text-[11px] font-bold px-2 py-0.5 rounded font-mono ${
                setup.action.includes('SHORT') ? 'text-rose-400' : 'text-emerald-400'
              }`} style={{ background: 'var(--color-elevated)' }}>
                {setup.action}
              </span>
            </div>
          </div>

          {/* Timeline chip */}
          <div className="flex items-center justify-between px-2 py-1 rounded-lg text-[10px] font-mono" style={{ background: 'var(--color-elevated)', border: '1px solid var(--color-border)' }}>
            <span style={{ color: 'var(--color-muted)' }}>⏱️ Timeline</span>
            <span className="font-semibold" style={{ color: 'var(--color-gold)' }}>{setup?.timeline ?? '—'}</span>
          </div>

          {/* Price levels grid */}
          {(() => {
            const isShortOrder = Boolean(setup?.action && (String(setup.action).toUpperCase().includes('SHORT') || String(setup.action).toUpperCase().includes('SELL')))
            return (
              <div className="space-y-1 text-xs font-mono">
                <div className="flex justify-between items-center py-1 px-2 rounded-lg bg-surface/60 border border-border/40">
                  <span className="text-[10px] text-muted">TRIGGER</span>
                  <span className="font-bold text-[10px] text-text">{setup.trigger}</span>
                </div>
                <div className="flex justify-between items-center py-1.5 px-2 rounded-lg bg-emerald-500/10 border border-emerald-500/20">
                  <div>
                    <span className="text-[10px] text-emerald-400 font-bold block">TARGET 2 (3.5R)</span>
                    <span className="text-[11px] text-muted">{isShortOrder ? '−' : '+'}{setup.target_2 ? 'Full target' : 'Trailing'}</span>
                  </div>
                  <span className="font-extrabold text-xs text-emerald-400 tabular-nums">
                    {setup.target_2 != null ? `₹${Number(setup.target_2).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : '—'}
                  </span>
                </div>
                <div className="flex justify-between items-center py-1.5 px-2 rounded-lg bg-emerald-500/10 border border-emerald-500/20">
                  <div>
                    <span className="text-[10px] text-emerald-400 font-bold block">TARGET 1 (2R)</span>
                    {setup.reward_pct != null && setup.reward_pct !== '—' && (
                      <span className="text-[11px] text-emerald-400/80">
                        {isShortOrder ? '−' : '+'}{setup.reward_pct}% ({isShortOrder ? '−' : '+'}{setup.reward_points}pts)
                      </span>
                    )}
                  </div>
                  <span className="font-extrabold text-xs text-emerald-400 tabular-nums">
                    {setup.target_1 != null ? `₹${Number(setup.target_1).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : '—'}
                  </span>
                </div>
                <div className="flex justify-between items-center py-1.5 px-2 rounded-lg bg-surface/90 border border-border/70">
                  <span className="text-[10px] font-bold text-text">ENTRY (CMP)</span>
                  <span className="font-extrabold text-xs text-text tabular-nums">
                    {setup.entry != null ? `₹${Number(setup.entry).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : '—'}
                  </span>
                </div>
                <div className="flex justify-between items-center py-1.5 px-2 rounded-lg bg-rose-500/10 border border-rose-500/20">
                  <div>
                    <span className="text-[10px] text-rose-400 font-bold block">STOP LOSS</span>
                    {setup.risk_pct != null && setup.risk_pct !== '—' && (
                      <span className="text-[11px] text-rose-400/80">
                        {isShortOrder ? '+' : '−'}{setup.risk_pct}% ({isShortOrder ? '+' : '−'}{setup.risk_points}pts)
                      </span>
                    )}
                  </div>
                  <span className="font-extrabold text-xs text-rose-400 tabular-nums">
                    {setup.stop_loss != null ? `₹${Number(setup.stop_loss).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : '—'}
                  </span>
                </div>
                <div className="flex justify-between items-center pt-1.5 px-1">
                  <span className="text-[10px] font-bold text-muted">R:R ASYMMETRY</span>
                  <span className="font-extrabold text-xs px-2 py-0.5 rounded bg-amber/15 text-amber border border-amber/30">
                    {setup.risk_reward != null ? `1 : ${setup.risk_reward} R` : '—'}
                  </span>
                </div>

                {/* Interactive Quant Position Sizer */}
                {(() => {
                  const riskPtsNum = Number(setup.risk_points) > 0 ? Number(setup.risk_points) : Math.abs(Number(setup.entry) - Number(setup.stop_loss))
                  if (!riskPtsNum || riskPtsNum <= 0) return null

                  const isFo = Boolean(universeStock?.isFO || universeStock?.lotSize)
                  const lotSz = universeStock?.lotSize || 1
                  const riskPerLot = riskPtsNum * lotSz
                  const lots = isFo ? Math.max(1, Math.floor(riskBudget / riskPerLot)) : null
                  const quantQty = isFo ? (lots * lotSz) : Math.max(1, Math.floor(riskBudget / riskPtsNum))
                  const actualRiskAmt = Math.round(quantQty * riskPtsNum)
                  const rewPtsNum = Number(setup.reward_points) > 0 ? Number(setup.reward_points) : (riskPtsNum * 2)
                  const profitT1Amt = Math.round(quantQty * rewPtsNum)
                  const profitT2Amt = Math.round(quantQty * riskPtsNum * 3.5)

                  return (
                    <div className="bg-surface/80 rounded-xl p-2.5 border border-border/60 space-y-2 mt-1.5">
                      <div className="flex items-center justify-between">
                        <span className="text-[11px] font-bold uppercase tracking-wider text-muted flex items-center gap-1">
                          <span>⚡</span> QUANT POSITION SIZER
                        </span>
                        <span className="text-[10px] font-mono font-bold text-amber">
                          {quantQty} Qty {isFo ? `(${lots} Lot${lots > 1 ? 's' : ''})` : 'Shares'}
                        </span>
                      </div>

                      {/* Risk Budget Switcher Pills */}
                      <div className="flex items-center gap-1 bg-elevated/70 p-0.5 rounded-lg border border-border/40">
                        {[1000, 2500, 5000, 10000].map((bVal) => (
                          <button
                            key={bVal}
                            type="button"
                            onClick={() => setRiskBudget(bVal)}
                            className={`flex-1 py-0.5 rounded text-[11px] font-mono font-bold transition-all cursor-pointer ${
                              riskBudget === bVal
                                ? 'bg-amber text-black shadow-xs font-extrabold'
                                : 'text-muted hover:text-text'
                            }`}
                          >
                            ₹{bVal >= 1000 ? `${bVal / 1000}k` : bVal}
                          </button>
                        ))}
                      </div>

                      {/* Sizing Telemetry Grid */}
                      <div className="grid grid-cols-3 gap-1 text-[11px] font-mono text-center">
                        <div className="bg-elevated/50 p-1 rounded border border-border/40">
                          <span className="text-muted block text-[10px]">CAPPED RISK</span>
                          <span className="text-rose-400 font-bold">₹{actualRiskAmt.toLocaleString('en-IN')}</span>
                        </div>
                        <div className="bg-elevated/50 p-1 rounded border border-border/40">
                          <span className="text-muted block text-[10px]">T1 PROFIT (2R)</span>
                          <span className="text-emerald-400 font-bold">+₹{profitT1Amt.toLocaleString('en-IN')}</span>
                        </div>
                        <div className="bg-elevated/50 p-1 rounded border border-border/40">
                          <span className="text-muted block text-[10px]">T2 PROFIT (3.5R)</span>
                          <span className="text-emerald-400 font-bold">+₹{profitT2Amt.toLocaleString('en-IN')}</span>
                        </div>
                      </div>
                    </div>
                  )
                })()}

                {/* Elevated Primary Execute Button */}
                <button
                  onClick={() => {
                    const riskPtsNum = Number(setup.risk_points) > 0 ? Number(setup.risk_points) : Math.abs(Number(setup.entry) - Number(setup.stop_loss))
                    const isFo = Boolean(universeStock?.isFO || universeStock?.lotSize)
                    const lotSz = universeStock?.lotSize || 1
                    const riskPerLot = riskPtsNum > 0 ? riskPtsNum * lotSz : 1
                    const lots = isFo && riskPtsNum > 0 ? Math.max(1, Math.floor(riskBudget / riskPerLot)) : null
                    const quantQty = riskPtsNum > 0 ? (isFo ? (lots * lotSz) : Math.max(1, Math.floor(riskBudget / riskPtsNum))) : 1
                    const act = setup.action.includes('SHORT') ? 'SELL' : 'BUY'

                    if (onOpenOrderTicket) {
                      onOpenOrderTicket({
                        symbol: selectedSymbol,
                        exchange: getSymbolExchange(selectedSymbol),
                        price: setup.entry,
                        stopLoss: setup.stop_loss,
                        target: setup.target_1,
                        action: act,
                        quantity: quantQty,
                        lotSize: universeStock?.lotSize || null,
                      })
                    } else {
                      sendDraft(`trade ${act} ${quantQty} ${selectedSymbol} at ${setup.entry} sl ${setup.stop_loss} tgt ${setup.target_1}`)
                    }
                  }}
                  className="w-full mt-2 py-3 px-4 rounded-2xl font-bold text-xs uppercase tracking-widest transition-all shadow-lg cursor-pointer flex items-center justify-center gap-2 hover:brightness-110 active:scale-[0.98]"
                  style={{
                    background: setup?.action?.includes('SHORT')
                      ? 'linear-gradient(135deg, var(--color-rose), #c2003a)'
                      : 'linear-gradient(135deg, var(--color-gold), #c47a00)',
                    color: '#000',
                    boxShadow: setup?.action?.includes('SHORT') ? 'var(--glow-rose)' : 'var(--glow-gold)'
                  }}
                >
                  <span>⚡</span>
                  STAGE / EXECUTE ORDER ({setup?.action?.includes('SHORT') ? 'SELL' : 'BUY'})
                </button>

                {/* Quick Action Pills */}
                <div className="flex gap-2 pt-1">
                  <button
                    onClick={() => sendDraft(`analyze ${selectedSymbol}`)}
                    className="flex-1 py-1.5 rounded-xl text-[10px] font-bold cursor-pointer transition-all hover:brightness-110"
                    style={{ background: 'rgba(0,214,143,0.10)', border: '1px solid rgba(0,214,143,0.30)', color: 'var(--color-emerald)' }}
                  >
                    ⚔️ Run Debate
                  </button>
                  <button
                    onClick={() => sendDraft(`telegram ${selectedSymbol} ${setup?.action || 'ANALYSIS'}`)}
                    className="flex-1 py-1.5 rounded-xl text-[10px] font-bold cursor-pointer transition-all hover:brightness-110"
                    style={{ background: 'rgba(77,155,255,0.10)', border: '1px solid rgba(77,155,255,0.30)', color: 'var(--color-sapphire)' }}
                  >
                    📤 Telegram
                  </button>
                </div>
              </div>
            )
          })()}
        </div>
      ) : (
        <div className="rounded-2xl p-4 space-y-3" style={{ background: 'var(--color-panel)', border: '1px solid var(--color-border)', boxShadow: 'var(--shadow-card)' }}>
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-bold uppercase tracking-widest" style={{ color: 'var(--color-muted)' }}>⚡ ORDER STAGING GATE</span>
            <span className="text-[11px] font-mono px-2 py-0.5 rounded-full border border-amber/30 bg-amber/10 text-amber font-bold">
              ● AWAITING SETUP
            </span>
          </div>
          <div className="text-center py-3 space-y-2">
            <div className="text-2xl">🛡️</div>
            <div className="text-xs font-bold font-mono" style={{ color: 'var(--color-text)' }}>
              No Active Trade Setup for {selectedSymbol}
            </div>
            <p className="text-[11px] leading-relaxed" style={{ color: 'var(--color-muted)' }}>
              {loading
                ? 'Fetching current market quote and calculating quantitative parameters...'
                : 'Institutional entry and stop levels are generated when volatility contraction and order blocks align. Run an AI debate or poll a specialist council to formulate a fresh trade plan.'}
            </p>
            <div className="flex flex-col gap-1.5 pt-2">
              <button
                onClick={() => {
                  if (onOpenOrderTicket) {
                    onOpenOrderTicket({
                      symbol: selectedSymbol,
                      exchange: resolvedExchange,
                      price: curLtp || null,
                      stopLoss: null,
                      target: null,
                      action: 'BUY',
                    })
                  } else {
                    sendDraft(`trade BUY 1 ${selectedSymbol} at ${curLtp || 'market'}`)
                  }
                }}
                className="w-full py-2.5 px-3 rounded-xl bg-amber hover:brightness-110 text-black text-xs font-bold transition-all cursor-pointer shadow-md flex items-center justify-center gap-1.5"
              >
                <span>⚡</span>
                STAGE / EXECUTE ORDER (BUY)
              </button>
              <button
                onClick={() => sendDraft(`analyze ${selectedSymbol}`)}
                className="w-full py-2 px-3 rounded-xl bg-emerald-500/20 hover:bg-emerald-500 text-emerald-400 hover:text-black text-xs font-bold transition-all cursor-pointer"
              >
                ⚔️ Run AI Debate on {selectedSymbol}
              </button>
              <button
                onClick={() => sendDraft(`council breakout ${selectedSymbol}`)}
                className="w-full py-2 px-3 rounded-xl bg-amber/20 hover:bg-amber text-amber hover:text-black text-xs font-bold transition-all cursor-pointer"
              >
                🏛️ Poll Breakout Council
              </button>
            </div>
          </div>
        </div>
      )}

      {/* THESIS BOX — only render if backend provided a real thesis */}
      {setup && setup.thesis && (
        <div className="rounded-2xl p-3 space-y-2" style={{ background: 'var(--color-panel)', border: '1px solid var(--color-border)' }}>
          <span className="text-[11px] font-bold uppercase tracking-widest" style={{ color: 'var(--color-muted)' }}>💡 SETUP THESIS</span>
          <p className="text-[11px] leading-relaxed font-ui" style={{ color: 'var(--color-text)' }}>{setup.thesis}</p>
          <div className="px-2 py-1.5 rounded-lg text-[11px] flex items-start gap-1.5" style={{ background: 'var(--color-elevated)', color: 'var(--color-muted)' }}>
            <span>🛡️</span>
            <span><strong style={{ color: 'var(--color-text)' }}>Trail Rule:</strong> Move SL to BE at T1. Trail remainder with 3× ATR Chandelier.</span>
          </div>
        </div>
      )}

      {/* Collapsible Secondary Risk Telemetry Drawer */}
      <div className="rounded-2xl overflow-hidden border border-border/70" style={{ background: 'var(--color-panel)', boxShadow: 'var(--shadow-card)' }}>
        <button
          type="button"
          onClick={() => setShowRiskDetails((prev) => !prev)}
          className="w-full py-2.5 px-3.5 flex items-center justify-between text-xs font-mono font-bold transition-all cursor-pointer hover:bg-surface/60"
          style={{ color: 'var(--color-text)' }}
        >
          <span className="flex items-center gap-1.5">
            <span>🛡️</span>
            <span>Risk Telemetry &amp; ATR Trails</span>
          </span>
          <span className="text-[10px] text-muted flex items-center gap-1">
            <span>{showRiskDetails ? '▲ Hide' : '▼ View Details'}</span>
          </span>
        </button>

        {showRiskDetails && (
          <div className="p-3.5 space-y-3 border-t border-border/50 animate-fade-slide">
            {/* RISK METER ARC WIDGET */}
            <div className="flex flex-col items-center">
              <span className="text-[11px] font-bold uppercase tracking-widest block mb-2" style={{ color: 'var(--color-muted)' }}>⚡ PORTFOLIO HEAT METER</span>
              {(() => {
                const heatPct = data?.portfolio_heat != null ? Number(data.portfolio_heat) : null
                const arcLen = 157
                const filled = heatPct != null ? arcLen - (arcLen * heatPct / 100) : arcLen
                const glowColor = heatPct == null ? 'transparent'
                  : heatPct >= 70 ? 'rgba(255,79,123,0.5)'
                  : heatPct >= 40 ? 'rgba(245,166,35,0.5)'
                  : 'rgba(0,214,143,0.4)'
                return (
                  <svg viewBox="0 0 120 65" className="w-36 h-20 overflow-visible">
                    <path d="M 10 60 A 50 50 0 0 1 110 60" fill="none" stroke="var(--color-elevated)" strokeWidth="8" strokeLinecap="round" />
                    <path
                      d="M 10 60 A 50 50 0 0 1 110 60"
                      fill="none"
                      stroke={heatPct != null ? 'url(#heatGrad)' : 'var(--color-border)'}
                      strokeWidth="8"
                      strokeDasharray={heatPct != null ? String(arcLen) : `${arcLen * 0.08} ${arcLen * 0.12}`}
                      strokeDashoffset={filled}
                      strokeLinecap="round"
                      style={{ filter: `drop-shadow(0 0 6px ${glowColor})`, transition: 'stroke-dashoffset 1.2s cubic-bezier(0.16,1,0.3,1)' }}
                    />
                    <defs>
                      <linearGradient id="heatGrad" x1="0%" y1="0%" x2="100%" y2="0%">
                        <stop offset="0%" stopColor="var(--color-emerald)" />
                        <stop offset="60%" stopColor="var(--color-gold)" />
                        <stop offset="100%" stopColor="var(--color-rose)" />
                      </linearGradient>
                    </defs>
                    <text x="60" y="54" textAnchor="middle" fill="var(--color-text)" fontSize="13" fontWeight="800" fontFamily="'JetBrains Mono', monospace">
                      {heatPct != null ? `${heatPct}%` : '—'}
                    </text>
                    <text x="60" y="64" textAnchor="middle" fill="var(--color-muted)" fontSize="6" fontFamily="'Inter', sans-serif">
                      {heatPct != null ? 'INDIA VIX HEAT' : 'VIX UNAVAILABLE'}
                    </text>
                  </svg>
                )
              })()}
              <div className="flex items-center gap-2 text-[11px] font-mono mt-1">
                <span style={{ color: 'var(--color-emerald)' }}>● SAFE {'<'}40%</span>
                <span style={{ color: 'var(--color-gold)' }}>● MOD 40–70%</span>
                <span style={{ color: 'var(--color-rose)' }}>● HIGH {'>'}70%</span>
              </div>
            </div>

            {/* ATR TRAIL LEVELS */}
            {setup && (() => {
              const atr14 = data?.atr_14 != null && Number(data.atr_14) > 0 ? Number(data.atr_14) : null
              const atrProxy = atr14 ?? (setup.risk_points && setup.risk_points !== '—' ? Number(setup.risk_points) : null)
              const isShortSetup = setup?.action?.includes('SHORT')

              const breakevenPrice = setup.entry != null
                ? (isShortSetup
                    ? Number(setup.entry) - Number(setup.entry) * 0.002
                    : Number(setup.entry) + Number(setup.entry) * 0.002)
                : null

              const chandelierPrice = setup.entry != null && atrProxy != null
                ? (isShortSetup
                    ? Number(setup.entry) + atrProxy * 3
                    : Number(setup.entry) - atrProxy * 3)
                : null

              const fmtPrice = (p) => p != null && Number.isFinite(p) && p > 0
                ? `₹${Number(p.toFixed(0)).toLocaleString('en-IN')}`
                : '—'

              const levels = [
                { label: 'Breakeven Level', price: breakevenPrice, note: isShortSetup ? '−0.2% buffer' : '+0.2% buffer', color: 'var(--color-cyan)' },
                { label: '2R Scale-Out', price: setup.target_1, note: isShortSetup ? 'Cover 50% qty' : 'Sell 50% qty', color: 'var(--color-emerald)' },
                { label: 'Chandelier Trail', price: chandelierPrice, note: atrProxy != null ? `3× ATR (₹${atrProxy.toFixed(0)})` : '3× ATR (unavailable)', color: 'var(--color-gold)' },
                { label: '3.5R Final Exit', price: setup.target_2, note: isShortSetup ? 'Full cover exit' : 'Full exit', color: 'var(--color-emerald)' },
              ]
              return (
                <div className="space-y-1.5 pt-2 border-t border-border/40">
                  <span className="text-[11px] font-bold uppercase tracking-widest block" style={{ color: 'var(--color-muted)' }}>🛡️ ATR TRAIL &amp; SCALE LEVELS</span>
                  {levels.map(({ label, price, note, color }) => (
                    <div key={label} className="flex items-center justify-between text-[10px] px-2 py-1 rounded-lg" style={{ background: 'var(--color-elevated)', border: '1px solid var(--color-border-subtle)' }}>
                      <div>
                        <span className="block font-bold font-mono" style={{ color }}>{fmtPrice(price)}</span>
                        <span className="text-[11px]" style={{ color: 'var(--color-muted)' }}>{note}</span>
                      </div>
                      <span className="text-[11px] text-right" style={{ color: 'var(--color-muted)' }}>{label}</span>
                    </div>
                  ))}
                </div>
              )
            })()}
          </div>
        )}
      </div>
    </div>
  )
}
