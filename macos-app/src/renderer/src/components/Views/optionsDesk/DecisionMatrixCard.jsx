import ConvictionScoreCard from '../../Cards/ConvictionScoreCard'
import { HelpHint } from '../../UI/Tooltip'

export default function DecisionMatrixCard({
  underlying,
  spot,
  data,
  dataState,
  isMarketOpen,
  decisionMatrix,
  pcr,
  totalCallOI,
  totalPutOI,
  maxPain,
  callWallStrike,
  putWallStrike,
  atmIVDisplay,
  atmStraddle,
  dynamicSkew,
  blastRadar,
  convictionScore,
  canonicalLotSize,
  resolvedExchange,
  selectedExpiry,
  optionsChain,
  showVolModels,
  setShowVolModels,
  showConvictionDrawer,
  setShowConvictionDrawer,
  setIsSpreadsOptimizerOpen,
  setSimulatorOverride,
  setIsPayoffModalOpen,
  onOpenOrderTicket,
  sendDraft,
}) {
  return (
  <div className="bg-panel border border-border/80 rounded-xl p-3 shadow-md space-y-3">
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/50 pb-2">
      <div className="flex items-center gap-2">
        <span className="text-amber font-bold text-base">🧠</span>
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-xs font-bold uppercase tracking-wider text-text font-mono">
              {isMarketOpen ? `REAL-TIME OPTIONS DECISION MATRIX (${underlying})` : `EOD OPTIONS DECISION MATRIX (${underlying})`}
            </h2>
            <span className={`px-2 py-0.5 rounded-full text-[11px] font-bold font-mono flex items-center gap-1 border ${
              isMarketOpen
                ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                : 'bg-sky-500/15 border-sky-500/30 text-sky-400'
            }`}>
              {isMarketOpen ? (
                <>
                  <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
                  LIVE QUANT ENGINE
                </>
              ) : (
                <>🌙 EOD SETTLED ENGINE</>
              )}
            </span>
          </div>
          <p className="text-[10px] text-muted font-ui">
            Multi-Factor Synthesis: GEX Regime • PCR Sentiment • Max Pain Magnet • Structural Walls • Volatility Skew
          </p>
        </div>
      </div>

      {/* Quick Verdict Badge & Conviction Drawer Toggle in Header */}
      <div className="flex items-center gap-2">
        <div className="text-right">
          <span className="text-[11px] text-muted block font-mono">ALGORITHMIC VERDICT</span>
          <span className={`text-xs font-bold font-mono px-2 py-0.5 rounded border ${
            decisionMatrix.type === 'STAND_DOWN'
              ? 'bg-slate-500/15 border-slate-500/30 text-slate-400'
              : decisionMatrix.bias.includes('BULL')
              ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-600 dark:text-emerald-400'
              : decisionMatrix.bias.includes('BEAR')
              ? 'bg-rose-500/15 border-rose-500/30 text-rose-600 dark:text-rose-400'
              : 'bg-amber/15 border-amber/30 text-amber'
          }`}>
            {decisionMatrix.strategyName}
          </span>
        </div>
        <button
          type="button"
          onClick={() => setIsSpreadsOptimizerOpen(true)}
          className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-amber/40 bg-amber/15 hover:bg-amber/25 text-amber font-mono text-[10px] font-bold transition-all cursor-pointer shadow-xs"
          title="Launch Defined-Risk Spreads & Condors Payoff Optimizer"
        >
          <span>⚡</span>
          <span>Defined-Risk Spreads</span>
        </button>
        <button
          type="button"
          onClick={() => setShowVolModels((prev) => !prev)}
          className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-[10px] font-mono font-bold transition-all cursor-pointer ${
            showVolModels
              ? 'bg-cyan-500/20 border-cyan-500/40 text-cyan-400'
              : 'bg-surface border-border/70 hover:border-amber/40 text-muted hover:text-text'
          }`}
          title="Toggle GEX dealer pinning, delta hedging and volatility smile curves"
        >
          <span>📊</span>
          <span className="hidden sm:inline">Vol Models &amp; Greeks</span>
          <span>{showVolModels ? '▲' : '▼'}</span>
        </button>
        <button
          type="button"
          onClick={() => setShowConvictionDrawer((prev) => !prev)}
          className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-amber/40 bg-amber/10 hover:bg-amber/20 text-amber font-mono text-[10px] font-bold transition-colors cursor-pointer"
          title="Toggle 12-Factor Orthogonal Conviction Breakdown"
        >
          <span>🧠</span>
          <span className="hidden sm:inline">12-Factor Intel</span>
          <span>{showConvictionDrawer ? '▲' : '▼'}</span>
        </button>
      </div>
    </div>

    {/* 5-Factor Analytical Matrix Row */}
    <div className="grid grid-cols-2 md:grid-cols-5 gap-2 text-xs font-mono">
      {/* Factor 1: GEX Regime */}
      <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
        <div className="flex items-center justify-between text-[11px] text-muted">
          <div className="flex items-center gap-1">
            <span>1. GEX REGIME</span>
            <HelpHint metricKey="gex" size="xs" />
          </div>
          <span className={
            decisionMatrix.isTransitionZone
              ? 'text-amber font-bold'
              : decisionMatrix.isPosGamma
              ? 'text-emerald-600 dark:text-emerald-400 font-bold'
              : 'text-rose-600 dark:text-rose-400 font-bold'
          }>
            {decisionMatrix.isTransitionZone
              ? 'TRANSITION'
              : decisionMatrix.isPosGamma
              ? '+GEX PINNING'
              : '-GEX EXPANSION'}
          </span>
        </div>
        <div className="text-xs font-bold text-text">
          {decisionMatrix.isTransitionZone
            ? 'Near Flip (±0.15%)'
            : decisionMatrix.isPosGamma
            ? 'Long Gamma (Pinning)'
            : 'Short Gamma (Breakout)'}
        </div>
        <div className="text-[11px] text-muted flex justify-between pt-0.5">
          <span>Flip: {data?.zero_gamma ? `₹${Number(data.zero_gamma).toLocaleString('en-IN')}` : '—'}</span>
          <span className="text-pink-600 dark:text-pink-400">
            {data?.zero_gamma && spot > 0 ? `Δ ${Math.abs(Math.round(spot - data.zero_gamma))} pts` : '—'}
          </span>
        </div>
      </div>

      {/* Factor 2: Put-Call Ratio (PCR) */}
      <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
        <div className="flex items-center justify-between text-[11px] text-muted">
          <div className="flex items-center gap-1">
            <span>2. PCR SENTIMENT</span>
            <HelpHint metricKey="pcr" size="xs" />
          </div>
          <span className={`font-bold ${pcr >= 1.05 ? 'text-emerald-600 dark:text-emerald-400' : pcr <= 0.85 ? 'text-rose-600 dark:text-rose-400' : 'text-amber'}`}>
            PCR {pcr}
          </span>
        </div>
        <div className="text-xs font-bold text-text truncate">
          {pcr >= 1.10 ? 'Bullish Put Base' : pcr <= 0.85 ? 'Bearish Call Wall' : 'Balanced Flow'}
        </div>
        <div className="text-[11px] text-muted flex justify-between pt-0.5">
          <span>Calls: {totalCallOI}</span>
          <span>Puts: {totalPutOI}</span>
        </div>
      </div>

      {/* Factor 3: Max Pain Magnet */}
      <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
        <div className="flex items-center justify-between text-[11px] text-muted">
          <div className="flex items-center gap-1">
            <span>3. MAX PAIN PIN</span>
            <HelpHint metricKey="max_pain" size="xs" />
          </div>
          <span className="text-amber font-bold">
            {maxPain > 0 ? `₹${Number(maxPain).toLocaleString('en-IN')}` : '—'}
          </span>
        </div>
        <div className="text-xs font-bold text-text">
          {maxPain > 0 && spot > 0
            ? Math.abs(spot - maxPain) <= 40
              ? '🎯 At Center Strike'
              : spot > maxPain
              ? `Above Pain (+${Math.round(spot - maxPain)} pts)`
              : `Below Pain (-${Math.round(maxPain - spot)} pts)`
            : 'Awaiting Expiry Pin'}
        </div>
        <div className="text-[11px] text-muted flex justify-between pt-0.5">
          <span>Pin Magnetism:</span>
          <span className={maxPain > 0 && Math.abs(spot - maxPain) <= 75 ? 'text-emerald-600 dark:text-emerald-400 font-bold' : 'text-muted'}>
            {maxPain > 0 && Math.abs(spot - maxPain) <= 75 ? 'HIGH (Pin Risk)' : 'MODERATE'}
          </span>
        </div>
      </div>

      {/* Factor 4: Key Structural Walls */}
      <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
        <div className="flex items-center justify-between text-[11px] text-muted">
          <span>4. EXPECTED RANGE</span>
          <span className="text-cyan-700 dark:text-cyan-400 font-bold">WALLS</span>
        </div>
        <div className="text-xs font-bold text-text truncate">
          {putWallStrike && callWallStrike
            ? `₹${Number(putWallStrike).toLocaleString('en-IN')} – ₹${Number(callWallStrike).toLocaleString('en-IN')}`
            : putWallStrike
            ? `Support: ₹${Number(putWallStrike).toLocaleString('en-IN')}`
            : callWallStrike
            ? `Resist: ₹${Number(callWallStrike).toLocaleString('en-IN')}`
            : 'Deriving Walls...'}
        </div>
        <div className="text-[11px] text-muted flex justify-between pt-0.5">
          <span className="text-amber">Support: Put Wall</span>
          <span className="text-cyan-700 dark:text-cyan-400">Resist: Call Wall</span>
        </div>
      </div>

      {/* Factor 5: IV & Expected Move */}
      <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
        <div className="flex items-center justify-between text-[11px] text-muted">
          <div className="flex items-center gap-1">
            <span>5. 1D EXPECTED MOVE</span>
            <HelpHint metricKey="iv_smile" size="xs" />
          </div>
          <span className="text-emerald-600 dark:text-emerald-400 font-bold">
            ATM IV {atmIVDisplay > 0 ? `${atmIVDisplay.toFixed(1)}%` : '—'}
          </span>
        </div>
        <div className="text-xs font-bold text-text flex items-center justify-between gap-1">
          <span>±{decisionMatrix.expected1DMove} pts (±{decisionMatrix.expected1DMovePct}%)</span>
          {atmStraddle && (
            <span className="text-[10.5px] font-mono text-indigo-400" title={`ATM Straddle price (${decisionMatrix.dteDays || '—'}-DTE expiry-implied move)`}>
              {decisionMatrix.dteDays ? `${decisionMatrix.dteDays}D ` : ''}Strad: ₹{atmStraddle.price.toFixed(0)} (±{atmStraddle.pct}%)
            </span>
          )}
        </div>
        <div className="text-[11px] text-muted flex justify-between pt-0.5">
          <span>Skew: {dynamicSkew ? dynamicSkew.label : 'Balanced'}</span>
          <span className="text-amber font-semibold">{dynamicSkew?.sentiment || (atmIVDisplay > 18 ? 'High IV Risk' : 'Normal Decay')}</span>
        </div>
      </div>
    </div>

    {/* Institutional Decisive Recommendation Panel */}
    <div className="bg-gradient-to-r from-surface to-panel border border-border/80 rounded-xl p-3 space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="text-base">⚡</span>
          <div>
            <div className="flex items-center gap-2">
              <span className="text-xs font-mono font-black tracking-wide text-amber uppercase">
                RECOMMENDED ACTION: {decisionMatrix.strategyName}
              </span>
              <span className="text-[10px] px-1.5 py-0.2 rounded font-mono font-bold bg-amber/15 text-amber border border-amber/30">
                {decisionMatrix.bias}
              </span>
            </div>
            <p className="text-[11px] text-text/80 font-ui mt-0.5 leading-snug">
              {decisionMatrix.rationale}
            </p>
          </div>
        </div>

        {/* Action Buttons */}
        <div className="flex items-center gap-2">
          {decisionMatrix.legs && decisionMatrix.legs.length > 0 ? (
            <button
              onClick={() => {
                if (decisionMatrix.legs.length > 1) {
                  setIsSpreadsOptimizerOpen(true)
                  return
                }
                const primaryLeg = decisionMatrix.legs[0]
                if (onOpenOrderTicket && primaryLeg) {
                  const strikeRow = optionsChain.find((r) => Math.abs(Number(r.strike) - Number(primaryLeg.strike)) < (decisionMatrix.step * 0.5))
                  const legAsk = primaryLeg.type === 'CE' ? strikeRow?.calls_ask : strikeRow?.puts_ask
                  onOpenOrderTicket({
                    symbol: `${underlying} ${primaryLeg.strike} ${primaryLeg.type}`,
                    exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                    price: primaryLeg.price || legAsk,
                    side: primaryLeg.action,
                    lotSize: canonicalLotSize,
                    qty: canonicalLotSize,
                    expiry: selectedExpiry || data?.expiry || undefined,
                    segment: 'OPTIONS',
                  })
                } else {
                  sendDraft(`execute strategy: ${decisionMatrix.strategyName} for ${underlying}`)
                }
              }}
              className="px-3 py-1.5 rounded-lg bg-gradient-to-r from-amber to-amber-light hover:brightness-110 text-black font-bold font-mono text-xs transition-all shadow-xs cursor-pointer flex items-center gap-1.5"
              title={decisionMatrix.legs.length > 1 ? `Inspect & stage ${decisionMatrix.legs.length}-leg spread` : 'Stage single-leg option order'}
            >
              <span>⚡</span> {decisionMatrix.legs.length > 1 ? `Stage Spread (${decisionMatrix.legs.length} Legs)` : 'Stage 1-Click Order'}
            </button>
          ) : (
            <button
              disabled
              className="px-3 py-1.5 rounded-lg bg-surface border border-border/60 text-muted font-mono text-xs opacity-70 cursor-not-allowed flex items-center gap-1.5"
            >
              <span>{decisionMatrix.type === 'STAND_DOWN' ? '⏸' : '🔒'}</span>{' '}
              {dataState === 'BROKER_REQUIRED'
                ? 'Broker Required'
                : decisionMatrix.type === 'STAND_DOWN'
                ? 'Stand Down — No Edge'
                : 'Awaiting Legs'}
            </button>
          )}

          <button
            onClick={() => {
              setSimulatorOverride(null)
              setIsPayoffModalOpen(true)
            }}
            className="px-3 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/70 hover:border-amber/40 text-text font-bold font-mono text-xs transition-all cursor-pointer flex items-center gap-1.5"
            title="Open interactive payoff curve simulator"
          >
            <span>🎯</span> Simulate Payoff
          </button>

          <button
            onClick={() =>
              sendDraft(
                `Deep options debate for ${underlying}: Strategy ${decisionMatrix.strategyName}, Spot: ₹${spot}, PCR: ${pcr}, GEX: ${decisionMatrix.isPosGamma ? 'Long Gamma' : 'Short Gamma'}, Max Pain: ₹${maxPain}. What is the institutional trade plan?`
              )
            }
            className="px-2.5 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/60 text-muted hover:text-amber text-xs font-mono transition-all cursor-pointer flex items-center gap-1"
            title="Ask AI Copilot for quantitative thesis"
          >
            <span>💬</span> Copilot
          </button>
        </div>
      </div>

      {/* Strategic Legs & Risk Matrix Breakdown */}
      <div className="grid grid-cols-1 md:grid-cols-12 gap-2 pt-1.5 border-t border-border/50 text-xs font-mono">
        <div className="md:col-span-6 flex flex-wrap items-center gap-2">
          <span className="text-[10px] text-muted uppercase font-bold">Legs:</span>
          {decisionMatrix.legs.length > 0 ? (
            decisionMatrix.legs.map((leg, idx) => (
              <div
                key={idx}
                className={`flex items-center gap-1 px-2 py-1 rounded-lg border text-[11px] font-bold ${
                  leg.action === 'BUY'
                    ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-400'
                    : 'bg-rose-500/10 border-rose-500/30 text-rose-400'
                }`}
              >
                <span>{leg.action}</span>
                <span>₹{Number(leg.strike).toLocaleString('en-IN')} {leg.type}</span>
                <span className="text-[11px] opacity-75 font-normal">({leg.desc})</span>
              </div>
            ))
          ) : (
            <span className="text-[11px] text-muted font-mono italic">
              {dataState === 'BROKER_REQUIRED'
                ? 'Connect broker for live BFO executable options legs'
                : 'Awaiting real-time contract strikes'}
            </span>
          )}
        </div>

        <div className="md:col-span-6 flex flex-wrap items-center justify-start md:justify-end gap-3 text-[11px]">
          <div>
            <span className="text-muted text-[11px] block">Max Profit {canonicalLotSize > 1 ? `(1L = ${canonicalLotSize})` : ''}</span>
            <span className="text-emerald-400 font-bold font-mono">
              {typeof decisionMatrix.maxProfit === 'number'
                ? (canonicalLotSize > 1
                  ? `₹${Math.round(decisionMatrix.maxProfit * canonicalLotSize).toLocaleString('en-IN')} (${decisionMatrix.maxProfit} pts)`
                  : `₹${decisionMatrix.maxProfit.toLocaleString('en-IN')}`)
                : decisionMatrix.maxProfit}
            </span>
          </div>
          <div>
            <span className="text-muted text-[11px] block">Max Loss {canonicalLotSize > 1 ? `(1L = ${canonicalLotSize})` : ''}</span>
            <span className="text-rose-400 font-bold font-mono">
              {typeof decisionMatrix.maxLoss === 'number'
                ? (canonicalLotSize > 1
                  ? `₹${Math.round(decisionMatrix.maxLoss * canonicalLotSize).toLocaleString('en-IN')} (${decisionMatrix.maxLoss} pts)`
                  : `₹${decisionMatrix.maxLoss.toLocaleString('en-IN')}`)
                : decisionMatrix.maxLoss}
            </span>
          </div>
          <div>
            <span className="text-muted text-[11px] block">R:R Ratio</span>
            <span className="text-cyan-400 font-bold font-mono">{decisionMatrix.riskReward}</span>
          </div>
          {decisionMatrix.expectedValuePts != null && (
            <div>
              <span className="text-muted text-[11px] block" title="Pre-cost expected value per unit using BS win probability">EV (pre-cost)</span>
              <span className={`font-bold font-mono ${decisionMatrix.expectedValuePts > 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                {decisionMatrix.expectedValuePts >= 0 ? '+' : ''}{decisionMatrix.expectedValuePts} pts
              </span>
            </div>
          )}
          {data?.estimated_2leg_charges_rs != null && (
            <div>
              <span className="text-muted text-[11px] block" title="Estimated statutory roundtrip charges (Apr 2026 STT, brokerage, GST, txn, stamp) for 1-lot 2-leg ATM spread">Est. Charges (2L)</span>
              <span className="font-bold font-mono text-amber">
                ₹{Math.round(Number(data.estimated_2leg_charges_rs)).toLocaleString('en-IN')}
              </span>
            </div>
          )}
          <div>
            <span className="text-muted text-[11px] block">Breakeven</span>
            <span className="text-text font-bold font-mono">{decisionMatrix.breakeven}</span>
          </div>
          <div>
            <span className="text-muted text-[11px] block">BS Win Prob</span>
            <span className="text-amber font-bold font-mono">{decisionMatrix.winProb}%</span>
          </div>
        </div>
      </div>
    </div>

    {/* Expandable 12-Factor Orthogonal Conviction Score Drawer */}
    {showConvictionDrawer && (
      <div className="pt-2 border-t border-border/50">
        <ConvictionScoreCard
          underlying={underlying}
          spot={typeof spot === 'number' ? spot : parseFloat(spot) || 0}
          pcr={pcr !== '—' ? parseFloat(pcr) || null : null}
          blastRadar={blastRadar}
          convictionScore={convictionScore}
          matrixBias={decisionMatrix.bias}
        />
      </div>
    )}
  </div>
  )
}
