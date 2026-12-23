export default function VolatilityModelsGrid({
  data,
  spot,
  underlying,
  resolvedExchange,
  selectedExpiry,
  canonicalLotSize,
  decisionMatrix,
  callWallStrike,
  putWallStrike,
  gexProfile,
  optionsChain,
  dataState,
  deltaHedge,
  deskPosScale,
  setDeskPosScale,
  showDeskWhy,
  setShowDeskWhy,
  dynamicSkew,
  ivSkew,
  svgPoints,
  callSvgPoints,
  atmIVDisplay,
  sendDraft,
  setIsSpreadsOptimizerOpen,
  onOpenOrderTicket,
}) {
  const resolvedLotSize = canonicalLotSize
  const isLivePortfolioDelta = deltaHedge?.provenance === 'LIVE_PORTFOLIO_GREEKS'
  const rawDelta = deltaHedge?.net_delta != null ? Number(deltaHedge.net_delta) : 0
  const scaledDelta = Number((rawDelta * deskPosScale).toFixed(2))
  const hasActiveDelta = Math.abs(scaledDelta) >= 0.05
  const strikeStep =
    underlying === 'BANKNIFTY'
      ? 100
      : underlying === 'SENSEX'
      ? 100
      : underlying === 'MIDCPNIFTY'
      ? 25
      : underlying === 'FINNIFTY'
      ? 50
      : 50
  const atmStrike = spot ? Math.round(spot / strikeStep) * strikeStep : null
  const hedgeOptType = scaledDelta > 0 ? 'PE' : 'CE'
  const hedgeContract = atmStrike ? `${underlying} ${atmStrike} ${hedgeOptType}` : `${underlying} ATM ${hedgeOptType}`
  const hedgeAction = 'BUY'
  const hedgeLots = Math.max(1, Math.round(Math.abs(scaledDelta)))
  const hedgeQty = hedgeLots * resolvedLotSize
  const lossPer1Pct = Math.abs(Math.round(scaledDelta * resolvedLotSize * (spot || 0) * 0.01))
  const hedgeStrikeRow = atmStrike
    ? optionsChain.find((r) => Math.abs(Number(r.strike) - Number(atmStrike)) < strikeStep * 0.5)
    : null
  const hedgeAskPrem = hedgeStrikeRow
    ? Number((hedgeOptType === 'PE' ? hedgeStrikeRow.puts_ask || hedgeStrikeRow.puts_ltp : hedgeStrikeRow.calls_ask || hedgeStrikeRow.calls_ltp) || 0)
    : 0
  const estOptionCost = hedgeAskPrem > 0 ? Math.round(hedgeQty * hedgeAskPrem) : null

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-2.5 animate-fade-slide">
      {/* Card 1: GEX Volatility Pinning & Gamma Regime (4 Cols) */}
      <div className="lg:col-span-4 bg-panel border border-border/80 rounded-xl p-3 shadow-xs space-y-2">
        <div className="flex items-center justify-between border-b border-border/50 pb-1.5">
          <span className="text-[11px] font-bold uppercase tracking-wider text-muted flex items-center gap-1">
            <span>📊</span> DEALER GAMMA &amp; VOLATILITY (GEX)
          </span>
          <span className="text-[10px] text-pink-400 font-mono font-bold">
            FLIP: {data?.zero_gamma ? `₹${Number(data.zero_gamma).toLocaleString('en-IN')}` : '—'}
          </span>
        </div>

        {/* Regime Banner */}
        <div className="bg-surface/80 p-2 rounded-lg border border-border/60 flex items-center justify-between">
          <div>
            <span className="text-[11px] text-muted block">Current Gamma Regime</span>
            <span className={`text-[11px] font-bold font-mono flex items-center gap-1 ${
              decisionMatrix.isTransitionZone
                ? 'text-amber'
                : decisionMatrix.isPosGamma
                ? 'text-emerald-400'
                : 'text-rose-400'
            }`}>
              <span>{decisionMatrix.isTransitionZone ? '🟡' : decisionMatrix.isPosGamma ? '🟢' : '🔴'}</span>{' '}
              {decisionMatrix.isTransitionZone
                ? 'FLIP TRANSITION ZONE (±0.15%)'
                : decisionMatrix.isPosGamma
                ? 'POSITIVE GAMMA (PINNING)'
                : 'NEGATIVE GAMMA (EXPANSION)'}
            </span>
          </div>
          <div className="text-right">
            <span className="text-[11px] text-muted block">Dealer Stance</span>
            <span className="text-[10px] font-bold text-cyan-400 font-mono">
              {decisionMatrix.isTransitionZone
                ? 'Unstable Near Flip'
                : decisionMatrix.isPosGamma
                ? 'Long Gamma (Mean Reverting)'
                : 'Short Gamma (Breakout)'}
            </span>
          </div>
        </div>

        {/* Key Gamma Walls (Call Resistance vs Put Support) */}
        <div className="grid grid-cols-2 gap-1.5 text-xs font-mono">
          <div className="bg-cyan-500/10 border border-cyan-500/30 p-1.5 px-2 rounded-lg">
            <div className="flex items-center justify-between text-[11px] text-cyan-400 font-bold">
              <span>CALL WALL</span>
              <span>RESISTANCE</span>
            </div>
            <span className="text-xs font-bold text-text mt-0.5 block">
              {callWallStrike ? `₹${Number(callWallStrike).toLocaleString('en-IN')}` : '—'}
            </span>
            <span className="text-[11px] text-muted">Institutional Ceiling</span>
          </div>

          <div className="bg-amber/10 border border-amber/30 p-1.5 px-2 rounded-lg">
            <div className="flex items-center justify-between text-[11px] text-amber font-bold">
              <span>PUT WALL</span>
              <span>SUPPORT</span>
            </div>
            <span className="text-xs font-bold text-text mt-0.5 block">
              {putWallStrike ? `₹${Number(putWallStrike).toLocaleString('en-IN')}` : '—'}
            </span>
            <span className="text-[11px] text-muted">Institutional Floor</span>
          </div>
        </div>

        {/* Strike-by-Strike Net GEX Histogram (ATM ±5 strikes) */}
        {gexProfile.length > 0 && (() => {
          const center = spot > 0
            ? gexProfile.reduce((best, g, idx) => (Math.abs(g.strike - spot) < Math.abs(gexProfile[best].strike - spot) ? idx : best), 0)
            : Math.floor(gexProfile.length / 2)
          const windowSlice = gexProfile.slice(Math.max(0, center - 4), Math.min(gexProfile.length, center + 5))
          const maxAbs = Math.max(...windowSlice.map((g) => Math.abs(g.net_gex || 0)), 1)
          const windowNetTot = data?.gex_window_net_cr != null
            ? Number(data.gex_window_net_cr)
            : Number(windowSlice.reduce((acc, g) => acc + (Number(g.net_gex) || 0), 0).toFixed(1))
          const chainNetTot = data?.total_net_gex_cr != null
            ? Number(data.total_net_gex_cr)
            : Number(gexProfile.reduce((acc, g) => acc + (Number(g.net_gex) || 0), 0).toFixed(1))

          return (
            <div className="bg-surface/70 border border-border/50 rounded-lg p-2 space-y-1">
              <div className="flex items-center justify-between gap-2 text-[10px] font-mono">
                <span className="text-muted uppercase font-bold">Net GEX Profile (ATM ±4)</span>
                <div className="flex items-center gap-2">
                  <span className={`font-bold ${windowNetTot >= 0 ? 'text-emerald-400' : 'text-rose-400'}`} title="Sum of displayed ATM ±4 strike bars">
                    Win: {windowNetTot >= 0 ? '+' : ''}₹{windowNetTot.toLocaleString('en-IN')} Cr
                  </span>
                  <span className={`font-normal opacity-80 ${chainNetTot >= 0 ? 'text-emerald-400' : 'text-rose-400'}`} title="Full-chain net GEX across all strikes">
                    (Chain: {chainNetTot >= 0 ? '+' : ''}₹{chainNetTot.toLocaleString('en-IN')} Cr)
                  </span>
                </div>
              </div>
              <div className="space-y-0.5">
                {windowSlice.map((g) => {
                  const val = Number(g.net_gex || 0)
                  const wPct = Math.min(100, Math.round((Math.abs(val) / maxAbs) * 100))
                  const isSpotRow = spot > 0 && Math.abs(g.strike - spot) <= (decisionMatrix.step * 0.5)
                  return (
                    <div key={g.strike} className="grid grid-cols-12 items-center gap-1 text-[9.5px] font-mono">
                      <span className={`col-span-3 ${isSpotRow ? 'text-amber font-black' : 'text-muted'}`}>
                        {g.strike}
                      </span>
                      <div className="col-span-6 h-1.5 bg-border/30 rounded overflow-hidden flex items-center">
                        <div
                          className={`h-full rounded ${val >= 0 ? 'bg-emerald-500/80' : 'bg-rose-500/80'}`}
                          style={{ width: `${wPct}%` }}
                        />
                      </div>
                      <span className={`col-span-3 text-right ${val >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                        {val >= 0 ? '+' : ''}{val.toFixed(0)}Cr
                      </span>
                    </div>
                  )
                })}
              </div>
            </div>
          )
        })()}

        {/* Actionable Trader Takeaway */}
        <p className="text-[10px] text-muted font-ui leading-relaxed bg-surface/50 p-1.5 rounded-lg border border-border/40">
          💡 <strong className="text-text">Trading Insight:</strong> {
            optionsChain.length > 0 && putWallStrike && callWallStrike
              ? (decisionMatrix.isTransitionZone
                  ? `Spot is within ±0.15% of Flip ${data?.zero_gamma ? `₹${Number(data.zero_gamma).toLocaleString('en-IN')}` : ''}; gamma stance is unstable. Wait for acceptance away from Flip before sizing directionally.`
                  : decisionMatrix.isPosGamma
                  ? `Dealers are modeled long gamma (selling rallies, buying dips); price tends to mean-revert between ₹${Number(putWallStrike).toLocaleString('en-IN')} (Put Wall) and ₹${Number(callWallStrike).toLocaleString('en-IN')} (Call Wall).`
                  : `Dealers are modeled short gamma (buying rallies, selling drops); breakout velocity is elevated away from Flip ${data?.zero_gamma ? `₹${Number(data.zero_gamma).toLocaleString('en-IN')}` : 'level'} (walls: ₹${Number(putWallStrike).toLocaleString('en-IN')} – ₹${Number(callWallStrike).toLocaleString('en-IN')}).`)
              : dataState === 'BROKER_REQUIRED'
              ? `Live ${underlying} spot is active at ₹${Number(spot).toLocaleString('en-IN')}. Connect broker to compute dealer gamma walls and zero flip level.`
              : 'Awaiting real-time option chain data to compute dealer pinning walls.'
          }
          {optionsChain.length > 0 && putWallStrike && callWallStrike && (
            <span className="opacity-75"> (Sign inferred from public OI; actual dealer inventory is unobserved.)</span>
          )}
        </p>
      </div>

      {/* Card 2: Delta Neutral Hedging Recommendation (4 Cols) */}
      <div className="lg:col-span-4 bg-panel border border-border/80 rounded-xl p-3 shadow-xs space-y-2">
        <div className="flex items-center justify-between border-b border-border/50 pb-1.5 flex-wrap gap-1">
          <div className="flex items-center gap-1.5">
            <span className="text-[11px] font-bold uppercase tracking-wider text-muted flex items-center gap-1">
              <span>⚡</span> DELTA HEDGING &amp; RISK
            </span>
            <span className={`text-[9.5px] font-mono font-bold px-1.5 py-0.2 rounded border ${
              isLivePortfolioDelta
                ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                : 'bg-sky-500/10 border-sky-500/30 text-sky-400'
            }`} title={isLivePortfolioDelta ? 'Live portfolio net delta' : 'No open position detected — simulated 1-lot ATM benchmark (not a hedge for a proposed spread)'}>
              {isLivePortfolioDelta ? 'LIVE BOOK' : 'NO LIVE BOOK · SIM 1L'}
            </span>
          </div>
          <div className="flex items-center gap-1">
            {[
              { label: '1L', val: 1 },
              { label: '2L', val: 2 },
              { label: '5L', val: 5 },
            ].map((sc) => (
              <button
                key={sc.val}
                onClick={() => setDeskPosScale(sc.val)}
                className={`px-1.5 py-0.5 rounded text-[11px] font-mono font-bold transition-all cursor-pointer ${
                  deskPosScale === sc.val ? 'bg-amber text-black' : 'bg-surface text-muted hover:text-text'
                }`}
                title={`Scale position by ${sc.label}`}
              >
                {sc.label}
              </button>
            ))}
            <span className={`text-[11px] font-mono font-bold px-1.5 py-0.5 rounded border ml-1 ${
              !hasActiveDelta
                ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-600 dark:text-emerald-400'
                : scaledDelta > 0
                ? 'bg-cyan-500/10 border-cyan-500/30 text-cyan-700 dark:text-cyan-400'
                : 'bg-rose-500/10 border-rose-500/30 text-rose-700 dark:text-rose-400'
            }`}>
              {!hasActiveDelta ? 'DELTA NEUTRAL' : scaledDelta > 0 ? 'LONG Δ' : 'SHORT Δ'}
            </span>
          </div>
        </div>

        {/* Visual Delta Balance Needle Meter */}
        <div className="bg-surface/70 border border-border/60 rounded-lg p-2 space-y-1">
          <div className="flex items-center justify-between text-[11px] font-mono text-muted">
            <span className="text-rose-600 dark:text-rose-400">Short (-1.0)</span>
            <span className="text-emerald-600 dark:text-emerald-400 font-bold">Neutral Zone</span>
            <span className="text-cyan-700 dark:text-cyan-400">Long (+1.0)</span>
          </div>
          <div className="relative h-2 w-full bg-border/40 rounded-full overflow-hidden flex items-center">
            <div className="absolute left-[45%] right-[45%] top-0 bottom-0 bg-emerald-500/30 border-x border-emerald-400/50" />
            <div
              className="absolute top-0 bottom-0 w-2 -ml-1 bg-gradient-to-r from-amber to-amber-light rounded-full shadow-xs transition-all duration-300"
              style={{
                left: `${((Math.max(-1.0, Math.min(1.0, scaledDelta)) + 1.0) / 2.0) * 100}%`,
              }}
            />
          </div>
          <div className="flex justify-between items-center text-[11px] text-muted font-mono">
            <span>Net Δ: <strong className="text-text">{scaledDelta >= 0 ? '+' : ''}{scaledDelta.toFixed(2)} Δ ({Math.round(scaledDelta * resolvedLotSize)} delta-eq)</strong></span>
            <span>₹/1%: <strong className="text-cyan-700 dark:text-cyan-400">₹{lossPer1Pct.toLocaleString('en-IN')}</strong></span>
          </div>
          {!isLivePortfolioDelta && (
            <div className="text-[9.5px] text-amber/90 font-ui pt-0.5">
              Hypothetical 1L ATM benchmark only — do not buy this hedge unless you hold matching live exposure.
            </div>
          )}
        </div>

        {/* Actionable Hedge Recipes */}
        <div className="space-y-1.5 text-xs font-mono">
          <div className="bg-surface/80 p-2 rounded-lg border border-border/60">
            <div className="flex items-center justify-between">
              <span className="text-[11px] text-muted block">Hedge Execution Blueprint</span>
              <button
                onClick={() => setShowDeskWhy(!showDeskWhy)}
                className="text-[11px] text-amber hover:underline cursor-pointer flex items-center gap-0.5"
              >
                <span>{showDeskWhy ? '▲ Hide' : '▼ Why?'}</span>
              </button>
            </div>
            <span className="font-bold text-emerald-600 dark:text-emerald-400 text-[11px] block truncate mt-0.5">
              {hasActiveDelta
                ? `${hedgeAction} ${hedgeLots} Lot${hedgeLots > 1 ? 's' : ''} (${hedgeQty} Qty) ${hedgeContract}`
                : '✅ Delta Balanced (No Directional Options Hedge Required)'}
            </span>
          </div>

          {showDeskWhy && (
            <div className="bg-surface/90 border border-amber/30 rounded-lg p-2 space-y-1 text-[10px] font-ui text-text/90 leading-tight">
              <p className="font-bold text-amber">💡 Monetary Risk Rationale:</p>
              {hasActiveDelta ? (
                <>
                  <p>
                    Holding {deskPosScale} lot{deskPosScale > 1 ? 's' : ''} with {scaledDelta >= 0 ? '+' : ''}{scaledDelta.toFixed(2)} delta exposes you to ~₹{lossPer1Pct.toLocaleString('en-IN')} loss per 1% adverse drift in {underlying}.
                  </p>
                  <p className="text-muted font-mono pt-0.5">Trigger: When {underlying} drifts &gt; ±0.75% (±{Math.round((spot || 0) * 0.0075)} pts).</p>
                </>
              ) : (
                <p>
                  Portfolio delta is balanced within the neutral threshold (±0.05 Δ). No rebalancing hedge order is needed at this time.
                </p>
              )}
            </div>
          )}

          <div className="grid grid-cols-2 gap-1.5 text-[10px]">
            <div className="bg-surface/80 p-1.5 px-2 rounded-lg border border-border/60">
              <span className="text-[10px] text-muted block">Gamma Risk</span>
              <span className="font-bold text-text">{deltaHedge?.net_gamma ?? '0.00'} Γ</span>
            </div>
            <div className="bg-surface/80 p-1.5 px-2 rounded-lg border border-border/60">
              <span className="text-[10px] text-muted block">Est. Option Premium</span>
              <span className="font-bold text-text">
                {!hasActiveDelta ? '₹0' : estOptionCost != null ? `₹${estOptionCost.toLocaleString('en-IN')}` : '—'}
              </span>
            </div>
          </div>

          <div className="pt-0.5">
            {hasActiveDelta ? (
              <button
                onClick={() => {
                  if (onOpenOrderTicket) {
                    onOpenOrderTicket({
                      symbol: hedgeContract,
                      exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                      price: hedgeAskPrem > 0 ? hedgeAskPrem : undefined,
                      lotSize: resolvedLotSize,
                      qty: hedgeQty,
                      quantity: hedgeQty,
                      side: hedgeAction,
                      expiry: selectedExpiry || data?.expiry || undefined,
                      segment: 'OPTIONS',
                    })
                  } else {
                    sendDraft(`execute delta hedge: ${hedgeAction} ${hedgeLots} lots (${hedgeQty} qty) ${hedgeContract}`)
                  }
                }}
                className="w-full py-1.5 px-2.5 rounded-lg bg-gradient-to-r from-emerald-500 to-teal-500 hover:brightness-110 text-black font-bold text-[11px] uppercase tracking-wide transition-all shadow-xs cursor-pointer flex items-center justify-center gap-1"
              >
                <span>⚡</span> Stage 1-Click Option Hedge ({hedgeLots} Lot{hedgeLots > 1 ? 's' : ''})
              </button>
            ) : (
              <button
                disabled
                className="w-full py-1.5 px-2.5 rounded-lg bg-surface border border-border/60 text-muted font-bold text-[11px] uppercase tracking-wide opacity-70 cursor-not-allowed flex items-center justify-center gap-1"
              >
                <span>✓</span> Delta Balanced (No Hedge Needed)
              </button>
            )}
          </div>
        </div>
      </div>

      {/* Card 3: Dynamic IV Smile & Skew Curve (4 Cols) */}
      <div className="lg:col-span-4 bg-panel border border-border/80 rounded-xl p-3 shadow-xs space-y-2">
        <div className="flex items-center justify-between border-b border-border/50 pb-1.5">
          <span className="text-[11px] font-bold uppercase tracking-wider text-muted flex items-center gap-1">
            <span>📈</span> VOLATILITY SMILE &amp; SKEW
          </span>
          <span className="text-[11px] text-amber font-mono font-bold px-1.5 py-0.5 rounded bg-amber/10 border border-amber/30">
            {dynamicSkew ? dynamicSkew.label.toUpperCase() : 'BALANCED SKEW'}
          </span>
        </div>

        {/* Interactive Dynamic SVG Smile Curve */}
        <div className="h-28 w-full relative flex items-center justify-center bg-surface/80 rounded-lg border border-border/60 p-1.5">
          <svg className="w-full h-full" viewBox="0 0 240 90">
            <line x1="0" y1="20" x2="240" y2="20" stroke="currentColor" className="text-border/60" strokeDasharray="3" />
            <line x1="0" y1="45" x2="240" y2="45" stroke="currentColor" className="text-border/60" strokeDasharray="3" />
            <line x1="0" y1="70" x2="240" y2="70" stroke="currentColor" className="text-border/60" strokeDasharray="3" />

            <line x1="120" y1="0" x2="120" y2="90" stroke="#f43f5e" strokeWidth="1.2" strokeDasharray="2" />
            <text x="123" y="12" fill="#f43f5e" fontSize="7" fontFamily="monospace" fontWeight="bold">
              Spot: {Math.round(spot)}
            </text>

            {svgPoints && (
              <polyline
                fill="none"
                stroke="#f59e0b"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
                points={svgPoints}
              />
            )}

            <polyline
              fill="none"
              stroke="#06b6d4"
              strokeWidth="1.8"
              strokeLinecap="round"
              strokeLinejoin="round"
              strokeDasharray="4 2"
              points={callSvgPoints || svgPoints || ''}
            />

            <circle cx="120" cy="68" r="3" fill="#f59e0b" className="animate-pulse" />
            <text x="124" y="78" fill="#f59e0b" fontSize="7" fontFamily="monospace" fontWeight="bold">
              ATM ({atmIVDisplay > 0 ? `${atmIVDisplay.toFixed(1)}%` : '—'})
            </text>
          </svg>
        </div>

        <div className="flex justify-between items-center text-[11px] font-mono text-muted bg-surface/50 p-1.5 rounded-lg border border-border/40">
          <span className="flex items-center gap-1 text-amber">
            <span className="w-1.5 h-1 bg-amber rounded-full inline-block" /> Put IV ({dynamicSkew ? `${dynamicSkew.putIV}%` : (ivSkew[0]?.iv != null ? `${ivSkew[0].iv}%` : '—')})
          </span>
          <span className="text-cyan-700 dark:text-cyan-400 font-bold">ATM ({atmIVDisplay > 0 ? `${atmIVDisplay.toFixed(1)}%` : '—'})</span>
          <span className="flex items-center gap-1 text-cyan-700 dark:text-cyan-400">
            <span className="w-1.5 h-1 bg-cyan-500 rounded-full inline-block" /> Call IV ({dynamicSkew ? `${dynamicSkew.callIV}%` : (ivSkew[ivSkew.length - 1]?.iv != null ? `${ivSkew[ivSkew.length - 1].iv}%` : '—')})
          </span>
        </div>

        <button
          onClick={() => {
            if (dynamicSkew && dynamicSkew.diff >= 2.0) {
              sendDraft(`Build a high-probability Bull Put spread for ${underlying} to exploit elevated put skew (+${dynamicSkew.diff.toFixed(1)}%)`)
            } else if (dynamicSkew && dynamicSkew.diff <= -2.0) {
              sendDraft(`Build a defined-risk Bear Call spread for ${underlying} to exploit elevated call skew (+${Math.abs(dynamicSkew.diff).toFixed(1)}%)`)
            } else {
              setIsSpreadsOptimizerOpen(true)
            }
          }}
          className="w-full py-1 px-2 rounded-lg bg-surface hover:bg-amber/10 border border-border/70 hover:border-amber/40 text-[10px] font-mono font-bold text-amber transition-all cursor-pointer flex items-center justify-center gap-1"
        >
          {dynamicSkew && dynamicSkew.diff >= 2.0 ? (
            <><span>🎯</span> Harvest Put Skew (+{dynamicSkew.diff.toFixed(1)}% • Bull Put Spread)</>
          ) : dynamicSkew && dynamicSkew.diff <= -2.0 ? (
            <><span>🎯</span> Harvest Call Skew (+{Math.abs(dynamicSkew.diff).toFixed(1)}% • Bear Call Spread)</>
          ) : (
            <><span>⚖️</span> Balanced Skew ({dynamicSkew ? `${dynamicSkew.diff >= 0 ? '+' : ''}${dynamicSkew.diff.toFixed(1)}%` : 'Flat'}) • Optimize Spreads</>
          )}
        </button>
      </div>
    </div>
  )
}
