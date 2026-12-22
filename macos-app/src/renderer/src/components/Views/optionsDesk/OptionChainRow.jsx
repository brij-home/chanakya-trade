import { memo, useMemo } from 'react'
import { calculateGreeks } from '../../../data/fnoMetadata'

const OptionChainRow = memo(function OptionChainRow({
  row,
  spot,
  underlying,
  callWallStrike,
  putWallStrike,
  maxPain,
  maxCallOIVal,
  maxPutOIVal,
  dteDays,
  isMarketOpen,
  chainViewMode,
  showVisualBars,
  isStale = false,
  atmRowRef,
  setIsPayoffModalOpen,
  handleStageOptionOrder,
  handleOpenBlastPopover,
  callBlastFromRadar = null,
  putBlastFromRadar = null,
}) {
  const isATM = row.is_atm
  const strikeNum = Number(row.strike)
  const isCallITM = spot > 0 ? strikeNum < spot : false
  const isPutITM = spot > 0 ? strikeNum > spot : false
  const isCallWall = callWallStrike != null && strikeNum === Number(callWallStrike)
  const isPutWall = putWallStrike != null && strikeNum === Number(putWallStrike)
  const isMaxPain = maxPain > 0 && strikeNum === Number(maxPain)

  const callOINum = parseFloat(String(row.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0
  const putOINum = parseFloat(String(row.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0
  const callOIWidth = Math.min(100, Math.round((callOINum / maxCallOIVal) * 100))
  const putOIWidth = Math.min(100, Math.round((putOINum / maxPutOIVal) * 100))

  const callOIChgIsPos = !String(row.calls_oi_chg || '').startsWith('-')
  const putOIChgIsPos = !String(row.puts_oi_chg || '').startsWith('-')

  const callIsBlast = Boolean(row.calls_blast)
  const putIsBlast = Boolean(row.puts_blast)

  // Strictly server-sourced blast blueprints ONLY — zero synthetic percentage fallbacks (SAFETY_CONTRACTS.md)
  const resolvedCallBlastData = useMemo(() => {
    const server = row.calls_blast_data || callBlastFromRadar || null
    if (server) return server
    if (!callIsBlast) return null
    return {
      contract: `${underlying} ${row.strike} CE`,
      strike: row.strike,
      option_type: 'CE',
      side: 'BUY',
      action_recommendation: 'BUY (CALL MOMENTUM)',
      score: row.calls_blast_score ?? null,
      blast_reason: row.calls_blast_reason || 'Server blast flag present without blueprint evidence',
      bid: row.calls_bid,
      ask: row.calls_ask,
      entry_range: null,
      stop_loss: null,
      stop_loss_pct: null,
      target_1: null,
      target_1_pct: null,
      target_2: null,
      target_2_pct: null,
      risk_reward: null,
      when_to_buy: null,
      when_to_wait: null,
      profit_rule: null,
      evidence_status: 'UNAVAILABLE',
    }
  }, [
    row.calls_blast_data,
    callBlastFromRadar,
    callIsBlast,
    underlying,
    row.strike,
    row.calls_blast_score,
    row.calls_blast_reason,
    row.calls_bid,
    row.calls_ask,
  ])

  const resolvedPutBlastData = useMemo(() => {
    const server = row.puts_blast_data || putBlastFromRadar || null
    if (server) return server
    if (!putIsBlast) return null
    return {
      contract: `${underlying} ${row.strike} PE`,
      strike: row.strike,
      option_type: 'PE',
      side: 'BUY',
      action_recommendation: 'BUY (PUT BREAKDOWN)',
      score: row.puts_blast_score ?? null,
      blast_reason: row.puts_blast_reason || 'Server blast flag present without blueprint evidence',
      bid: row.puts_bid,
      ask: row.puts_ask,
      entry_range: null,
      stop_loss: null,
      stop_loss_pct: null,
      target_1: null,
      target_1_pct: null,
      target_2: null,
      target_2_pct: null,
      risk_reward: null,
      when_to_buy: null,
      when_to_wait: null,
      profit_rule: null,
      evidence_status: 'UNAVAILABLE',
    }
  }, [
    row.puts_blast_data,
    putBlastFromRadar,
    putIsBlast,
    underlying,
    row.strike,
    row.puts_blast_score,
    row.puts_blast_reason,
    row.puts_bid,
    row.puts_ask,
  ])

  // Memoize Black-Scholes Greeks; skip BS math completely when all server Greeks are present
  const callGreeks = useMemo(() => {
    const hasAllServer =
      row.calls_delta != null &&
      row.calls_gamma != null &&
      row.calls_theta != null &&
      row.calls_vega != null
    const bs = hasAllServer ? null : calculateGreeks(spot, row.strike, row.calls_iv, true, dteDays || 4)
    return {
      callDelta: row.calls_delta != null ? Number(row.calls_delta).toFixed(2) : bs.callDelta,
      gamma: row.calls_gamma != null ? (Number(row.calls_gamma) * 100).toFixed(3) : bs.gamma,
      callTheta: row.calls_theta != null ? Number(row.calls_theta).toFixed(1) : bs.callTheta,
      vega: row.calls_vega != null ? Number(row.calls_vega).toFixed(2) : bs.vega,
    }
  }, [spot, row.strike, row.calls_iv, dteDays, row.calls_delta, row.calls_gamma, row.calls_theta, row.calls_vega])

  const putGreeks = useMemo(() => {
    const hasAllServer =
      row.puts_delta != null &&
      row.puts_gamma != null &&
      row.puts_theta != null &&
      row.puts_vega != null
    const bs = hasAllServer ? null : calculateGreeks(spot, row.strike, row.puts_iv, false, dteDays || 4)
    return {
      putDelta: row.puts_delta != null ? Number(row.puts_delta).toFixed(2) : bs.putDelta,
      gamma: row.puts_gamma != null ? (Number(row.puts_gamma) * 100).toFixed(3) : bs.gamma,
      putTheta: row.puts_theta != null ? Number(row.puts_theta).toFixed(1) : bs.putTheta,
      vega: row.puts_vega != null ? Number(row.puts_vega).toFixed(2) : bs.vega,
    }
  }, [spot, row.strike, row.puts_iv, dteDays, row.puts_delta, row.puts_gamma, row.puts_theta, row.puts_vega])

  const callWideSpread = Number(row.calls_spread_pct || 0) > 2.0
  const putWideSpread = Number(row.puts_spread_pct || 0) > 2.0
  const cellCls = 'density-cell tabular-nums'

  return (
    <tr
      ref={isATM ? atmRowRef : null}
      className={`transition-colors group ${isStale ? 'opacity-65' : ''} ${
        isATM
          ? 'bg-amber/20 border-y-2 border-amber font-bold shadow-xs'
          : isMaxPain
            ? 'bg-rose-500/10 border-l-4 border-l-rose-500 font-bold hover:bg-rose-500/15'
            : isCallWall
              ? 'bg-cyan-500/8 border-l-4 border-l-cyan-500 hover:bg-cyan-500/12'
              : isPutWall
                ? 'bg-amber-500/8 border-l-4 border-l-amber hover:bg-amber-500/12'
                : 'hover:bg-elevated/70'
      }`}
      data-stale={isStale ? 'true' : 'false'}
    >
      {/* CALL SIDE */}
      {chainViewMode === 'STANDARD' ? (
        <>
          <td className={`${cellCls} relative font-mono ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            {showVisualBars && (
              <div
                className="absolute inset-y-0.5 right-0 bg-cyan-500/20 rounded-l border-r-2 border-cyan-400/60 pointer-events-none transition-all duration-300"
                style={{ width: `${callOIWidth}%` }}
              />
            )}
            <span className={`relative z-10 font-bold ${isCallWall ? 'text-cyan-700 dark:text-cyan-300 ring-1 ring-cyan-400/40 px-1 rounded bg-cyan-500/15 dark:bg-cyan-950/60' : 'text-text'}`}>
              {row.calls_oi}
            </span>
          </td>

          <td className={`${cellCls} ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            <span
              className={`text-[10px] font-bold px-1 py-0.5 rounded ${
                callOIChgIsPos
                  ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30'
                  : 'bg-rose-500/15 text-rose-600 dark:text-rose-400 border border-rose-500/30'
              }`}
            >
              {row.calls_oi_chg}
            </span>
          </td>

          <td className={`${cellCls} font-bold ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            <span className={String(row.calls_gex || '').startsWith('+') ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}>
              {row.calls_gex}
            </span>
          </td>

          <td className={`${cellCls} text-text/90 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            {row.calls_iv}
          </td>

          <td className={`${cellCls} ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'CE',
                  action: 'BUY',
                  price: row.calls_bid > 0 ? row.calls_bid : row.calls_ask,
                  blastData: resolvedCallBlastData,
                })
              }
              className={`px-1.5 py-0.5 rounded border font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                callIsBlast
                  ? 'bg-cyan-500/15 border-cyan-400 text-cyan-700 dark:text-cyan-300 ring-1 ring-cyan-400/50 shadow-xs hover:bg-cyan-500/25'
                  : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
              }`}
              title={
                callIsBlast
                  ? isMarketOpen
                    ? `BLAST ALERT: ${row.calls_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                    : 'PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.'
                  : 'Click to stage BUY Call Order'
              }
            >
              <span>₹{row.calls_bid}</span>
              {callIsBlast && (
                <span
                  onClick={(e) => {
                    e.stopPropagation()
                    handleOpenBlastPopover(resolvedCallBlastData, e.currentTarget)
                  }}
                  className={`text-[9px] tracking-wider uppercase px-1 py-0.5 rounded font-black cursor-pointer shadow-xs border ${
                    isMarketOpen
                      ? 'bg-cyan-400 text-slate-950 animate-pulse border-cyan-300/40'
                      : 'bg-cyan-950 text-cyan-300 border-cyan-700/60'
                  }`}
                  title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                >
                  {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                </span>
              )}
            </button>
          </td>

          <td className={`${cellCls} border-r border-border/60 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'CE',
                  action: 'SELL',
                  price: row.calls_ask > 0 ? row.calls_ask : row.calls_bid,
                  blastData: resolvedCallBlastData,
                })
              }
              className={`px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border font-bold transition-all cursor-pointer w-full text-center ${
                callWideSpread ? 'border-amber/60 text-amber' : 'border-border/60 text-text'
              }`}
              title={`Click to stage SELL Call Order${row.calls_turnover_cr ? ` • Turnover: ₹${row.calls_turnover_cr} Cr` : ''}${callWideSpread ? ` • Wide spread (${row.calls_spread_pct}%)` : ''}`}
            >
              ₹{row.calls_ask}
            </button>
          </td>
        </>
      ) : (
        <>
          <td className={`${cellCls} text-cyan-700 dark:text-cyan-400 font-bold ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            +{callGreeks.callDelta}
          </td>
          <td className={`${cellCls} text-muted ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            {callGreeks.gamma}
          </td>
          <td className={`${cellCls} text-rose-600 dark:text-rose-400 font-semibold ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            {callGreeks.callTheta}
          </td>
          <td className={`${cellCls} text-emerald-600 dark:text-emerald-400 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            +{callGreeks.vega}
          </td>
          <td className={`${cellCls} ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'CE',
                  action: 'BUY',
                  price: row.calls_bid > 0 ? row.calls_bid : row.calls_ask,
                  blastData: resolvedCallBlastData,
                })
              }
              className={`px-1.5 py-0.5 rounded border font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                callIsBlast
                  ? 'bg-cyan-500/15 border-cyan-400 text-cyan-700 dark:text-cyan-300 ring-1 ring-cyan-400/50 shadow-xs hover:bg-cyan-500/25'
                  : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
              }`}
              title={
                callIsBlast
                  ? isMarketOpen
                    ? `BLAST ALERT: ${row.calls_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                    : 'PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.'
                  : 'Click to stage BUY Call Order'
              }
            >
              <span>₹{row.calls_bid}</span>
              {callIsBlast && (
                <span
                  onClick={(e) => {
                    e.stopPropagation()
                    handleOpenBlastPopover(resolvedCallBlastData, e.currentTarget)
                  }}
                  className={`text-[9px] tracking-wider uppercase px-1 py-0.5 rounded font-black cursor-pointer shadow-xs border ${
                    isMarketOpen
                      ? 'bg-cyan-400 text-slate-950 animate-pulse border-cyan-300/40'
                      : 'bg-cyan-950 text-cyan-300 border-cyan-700/60'
                  }`}
                  title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                >
                  {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                </span>
              )}
            </button>
          </td>
          <td className={`${cellCls} border-r border-border/60 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'CE',
                  action: 'SELL',
                  price: row.calls_ask > 0 ? row.calls_ask : row.calls_bid,
                  blastData: resolvedCallBlastData,
                })
              }
              className="px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border border-border/60 text-text font-bold transition-all cursor-pointer w-full text-center"
              title="Click to stage SELL Call Order"
            >
              ₹{row.calls_ask}
            </button>
          </td>
        </>
      )}

      {/* CENTER STRIKE COLUMN */}
      <td
        onClick={() => setIsPayoffModalOpen(true)}
        className={`${cellCls} text-center font-bold border-x border-border/80 cursor-pointer transition-all ${
          isATM
            ? 'bg-amber text-black font-extrabold shadow-sm ring-2 ring-amber/60'
            : 'bg-elevated/90 text-text hover:text-amber hover:bg-elevated'
        }`}
        title="Click to simulate multi-leg payoff centered at this strike"
      >
        <div className="flex flex-col items-center justify-center leading-tight">
          <span className="font-mono tracking-tight font-black">
            {strikeNum.toLocaleString('en-IN')}
          </span>
          {isATM && spot > 0 && (
            <span className="text-[9px] uppercase tracking-wider font-black bg-slate-900 text-amber px-1 rounded-sm mt-0.5">
              ATM {Number(spot).toFixed(0)}
            </span>
          )}
          {!isATM && (isCallITM || isPutITM) && !isCallWall && !isPutWall && !isMaxPain && (
            <span className={`text-[9px] uppercase font-semibold opacity-70 ${isCallITM ? 'text-cyan-700 dark:text-cyan-400' : 'text-rose-600 dark:text-rose-400'}`}>
              ITM
            </span>
          )}
          {isCallWall && !isATM && (
            <span className="text-[9px] uppercase font-bold bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/40 px-1 rounded-sm">
              Call Wall
            </span>
          )}
          {isPutWall && !isATM && (
            <span className="text-[9px] uppercase font-bold bg-amber-500/15 text-amber-700 dark:text-amber border border-amber-500/40 px-1 rounded-sm">
              Put Wall
            </span>
          )}
          {isMaxPain && !isATM && !isCallWall && !isPutWall && (
            <span className="text-[9px] uppercase font-bold bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/40 px-1 rounded-sm">
              Max Pain
            </span>
          )}
        </div>
      </td>

      {/* PUT SIDE */}
      {chainViewMode === 'STANDARD' ? (
        <>
          <td className={`${cellCls} border-l border-border/60 text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'PE',
                  action: 'BUY',
                  price: row.puts_bid > 0 ? row.puts_bid : row.puts_ask,
                  blastData: resolvedPutBlastData,
                })
              }
              className={`px-1.5 py-0.5 rounded border font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                putIsBlast
                  ? 'bg-rose-500/15 border-rose-400 text-rose-700 dark:text-rose-300 ring-1 ring-rose-400/50 shadow-xs hover:bg-rose-500/25'
                  : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
              }`}
              title={
                putIsBlast
                  ? isMarketOpen
                    ? `BLAST ALERT: ${row.puts_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                    : 'PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.'
                  : 'Click to stage BUY Put Order'
              }
            >
              {putIsBlast && (
                <span
                  onClick={(e) => {
                    e.stopPropagation()
                    handleOpenBlastPopover(resolvedPutBlastData, e.currentTarget)
                  }}
                  className={`text-[9px] tracking-wider uppercase px-1 py-0.5 rounded font-black cursor-pointer shadow-xs border ${
                    isMarketOpen
                      ? 'bg-rose-500 text-white animate-pulse border-rose-400/40'
                      : 'bg-rose-950 text-rose-300 border-rose-700/60'
                  }`}
                  title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                >
                  {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                </span>
              )}
              <span className="ml-auto">₹{row.puts_bid}</span>
            </button>
          </td>

          <td className={`${cellCls} text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'PE',
                  action: 'SELL',
                  price: row.puts_ask > 0 ? row.puts_ask : row.puts_bid,
                  blastData: resolvedPutBlastData,
                })
              }
              className={`px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border font-bold transition-all cursor-pointer w-full text-center ${
                putWideSpread ? 'border-amber/60 text-amber' : 'border-border/60 text-text'
              }`}
              title={`Click to stage SELL Put Order${row.puts_turnover_cr ? ` • Turnover: ₹${row.puts_turnover_cr} Cr` : ''}${putWideSpread ? ` • Wide spread (${row.puts_spread_pct}%)` : ''}`}
            >
              ₹{row.puts_ask}
            </button>
          </td>

          <td className={`${cellCls} text-right text-text/90 ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            {row.puts_iv}
          </td>

          <td className={`${cellCls} text-right font-bold ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            <span className={String(row.puts_gex || '').startsWith('-') ? 'text-rose-600 dark:text-rose-400' : 'text-emerald-600 dark:text-emerald-400'}>
              {row.puts_gex}
            </span>
          </td>

          <td className={`${cellCls} text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            <span
              className={`text-[10px] font-bold px-1 py-0.5 rounded ${
                putOIChgIsPos
                  ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30'
                  : 'bg-rose-500/15 text-rose-600 dark:text-rose-400 border border-rose-500/30'
              }`}
            >
              {row.puts_oi_chg}
            </span>
          </td>

          <td className={`${cellCls} relative text-right font-mono ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            {showVisualBars && (
              <div
                className="absolute inset-y-0.5 left-0 bg-rose-500/15 rounded-r border-l-2 border-rose-500/50 pointer-events-none transition-all duration-300"
                style={{ width: `${putOIWidth}%` }}
              />
            )}
            <span className={`relative z-10 font-bold ${isPutWall ? 'text-rose-700 dark:text-rose-300 ring-1 ring-rose-500/40 px-1 rounded bg-rose-500/15 dark:bg-rose-950/60' : 'text-text'}`}>
              {row.puts_oi}
            </span>
          </td>
        </>
      ) : (
        <>
          <td className={`${cellCls} border-l border-border/60 text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'PE',
                  action: 'BUY',
                  price: row.puts_bid > 0 ? row.puts_bid : row.puts_ask,
                  blastData: resolvedPutBlastData,
                })
              }
              className={`px-1.5 py-0.5 rounded border font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                putIsBlast
                  ? 'bg-rose-500/15 border-rose-400 text-rose-700 dark:text-rose-300 ring-1 ring-rose-400/50 shadow-xs hover:bg-rose-500/25'
                  : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
              }`}
              title={
                putIsBlast
                  ? isMarketOpen
                    ? `BLAST ALERT: ${row.puts_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                    : 'PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.'
                  : 'Click to stage BUY Put Order'
              }
            >
              {putIsBlast && (
                <span
                  onClick={(e) => {
                    e.stopPropagation()
                    handleOpenBlastPopover(resolvedPutBlastData, e.currentTarget)
                  }}
                  className={`text-[9px] tracking-wider uppercase px-1 py-0.5 rounded font-black cursor-pointer shadow-xs border ${
                    isMarketOpen
                      ? 'bg-rose-500 text-white animate-pulse border-rose-400/40'
                      : 'bg-rose-950 text-rose-300 border-rose-700/60'
                  }`}
                  title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                >
                  {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                </span>
              )}
              <span className="ml-auto">₹{row.puts_bid}</span>
            </button>
          </td>
          <td className={`${cellCls} text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            <button
              type="button"
              onClick={() =>
                handleStageOptionOrder({
                  strike: row.strike,
                  type: 'PE',
                  action: 'SELL',
                  price: row.puts_ask > 0 ? row.puts_ask : row.puts_bid,
                  blastData: resolvedPutBlastData,
                })
              }
              className="px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border border-border/60 text-text font-bold transition-all cursor-pointer w-full text-center"
              title="Click to stage SELL Put Order"
            >
              ₹{row.puts_ask}
            </button>
          </td>
          <td className={`${cellCls} text-right text-emerald-600 dark:text-emerald-400 ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            +{putGreeks.vega}
          </td>
          <td className={`${cellCls} text-right text-rose-600 dark:text-rose-400 font-semibold ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            {putGreeks.putTheta}
          </td>
          <td className={`${cellCls} text-right text-muted ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            {putGreeks.gamma}
          </td>
          <td className={`${cellCls} text-right text-rose-600 dark:text-rose-400 font-bold ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
            {putGreeks.putDelta}
          </td>
        </>
      )}
    </tr>
  )
})

export default OptionChainRow
