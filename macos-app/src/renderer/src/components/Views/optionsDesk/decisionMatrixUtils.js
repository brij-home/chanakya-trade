import { estimateBreakevenWinProb } from '../../../data/fnoMetadata'

export function computeOptionsDecisionMatrix({
  spot,
  maxPain,
  callWallStrike,
  putWallStrike,
  pcr,
  atmIVDisplay,
  dteDays,
  zeroGamma,
  underlying,
  dataState,
  optionsChain,
  brokerNote,
  convictionScore,
}) {
  if (dataState === 'BROKER_REQUIRED' || optionsChain.length === 0) {
    const isBrokerReq = dataState === 'BROKER_REQUIRED'
    return {
      strategyName: isBrokerReq ? 'BROKER CONNECTION REQUIRED' : 'AWAITING OPTION CHAIN',
      type: isBrokerReq ? 'BROKER_DISCONNECTED' : 'DATA_STANDBY',
      bias: isBrokerReq ? 'BSE BFO STREAMING' : 'NEUTRAL STANDBY',
      conviction: isBrokerReq ? 100 : 50,
      rationale: isBrokerReq
        ? (brokerNote || `${underlying} live spot is streaming directly from BSE. Connect Zerodha, Dhan, Shoonya, or Fyers for live BFO option chain and order execution.`)
        : `Live spot feed active. Waiting for derivative contracts to populate for ${underlying}.`,
      legs: [],
      netPremium: 0,
      maxProfit: '—',
      maxLoss: '—',
      riskReward: '—',
      breakeven: '—',
      winProb: 0,
      expectedValuePts: null,
      isPosGamma: true,
      isTransitionZone: false,
      gammaFlipDistPct: null,
      distToPain: 0,
      distToCallWall: 0,
      distToPutWall: 0,
      expected1DMove: 0,
      expected1DMovePct: '0.00',
      dteDays: dteDays || 0,
      atmStrike: spot || 0,
      step: 100,
    }
  }

  const hasFlip = zeroGamma != null && Number(zeroGamma) > 0 && spot > 0
  const gammaFlipDistPct = hasFlip ? Math.abs(spot - Number(zeroGamma)) / spot * 100 : null
  const isTransitionZone = gammaFlipDistPct != null && gammaFlipDistPct <= 0.15
  const isPosGamma = hasFlip ? spot >= Number(zeroGamma) : true
  const distToPain = (spot > 0 && maxPain != null && maxPain > 0) ? spot - maxPain : 0
  const distToCallWall = callWallStrike ? Number(callWallStrike) - spot : 0
  const distToPutWall = putWallStrike ? spot - Number(putWallStrike) : 0
  const isNearMaxPain = (maxPain != null && maxPain > 0) ? Math.abs(distToPain) <= (spot * 0.0075) : false
  const pcrNum = pcr !== '—' ? parseFloat(pcr) : 1.0
  const isPcrBullish = pcrNum >= 1.05
  const isPcrBearish = pcrNum <= 0.85
  const atmIVNum = atmIVDisplay > 0 ? atmIVDisplay : 14
  const expected1DMove = Math.round(spot * (atmIVNum / 100) / Math.sqrt(252))
  const expected1DMovePct = (atmIVNum / Math.sqrt(252)).toFixed(2)

  const step = (underlying === 'NIFTY' || underlying === 'FINNIFTY') ? 50 : (underlying === 'BANKNIFTY' || underlying === 'SENSEX') ? 100 : (spot > 1000 ? 20 : 10)
  const atmStrike = Math.round(spot / step) * step

  const describeShortStrike = (strike, sideLabel) => {
    const s = Number(strike)
    if (callWallStrike && Math.abs(s - Number(callWallStrike)) <= step * 0.5) return 'Call Wall'
    if (putWallStrike && Math.abs(s - Number(putWallStrike)) <= step * 0.5) return 'Put Wall'
    if (maxPain && Math.abs(s - Number(maxPain)) <= step * 0.5) return 'Max Pain'
    return sideLabel
  }

  const getOptionPrice = (targetStrike, type) => {
    if (!optionsChain || optionsChain.length === 0) return null
    const row = optionsChain.find((r) => Math.abs(Number(r.strike) - Number(targetStrike)) < (step * 0.5))
    if (!row) return null
    const rawPrice = type === 'CE' ? (row.calls_ltp || row.calls_bid || row.calls_ask) : (row.puts_ltp || row.puts_bid || row.puts_ask)
    const num = parseFloat(String(rawPrice || 0).replace(/[^0-9.-]/g, ''))
    return num > 0 ? num : null
  }

  const computeSpreadEv = (winProbPct, maxProfitPts, maxLossPts) => {
    if (winProbPct == null || maxProfitPts == null || maxLossPts == null) return null
    const p = Number(winProbPct) / 100
    return Number(((p * Number(maxProfitPts)) - ((1 - p) * Number(maxLossPts))).toFixed(1))
  }

  // Truthful default: STAND DOWN when no regime/flow rule clearly establishes edge
  const standDownVerdict = (reason, conv = 45) => ({
    strategyName: 'NO TRADE / STAND DOWN',
    type: 'STAND_DOWN',
    bias: 'WAIT / NO EDGE',
    conviction: conv,
    rationale: reason,
    legs: [],
    netPremium: '—',
    maxProfit: '—',
    maxLoss: '—',
    riskReward: '—',
    breakeven: '—',
    winProb: 0,
    expectedValuePts: null,
  })

  const pcrTone = isPcrBullish ? 'bullish' : isPcrBearish ? 'bearish' : 'balanced'
  let verdict = standDownVerdict(
    isTransitionZone
      ? `Spot is within ${gammaFlipDistPct.toFixed(2)}% of Gamma Flip (₹${Number(zeroGamma).toLocaleString('en-IN')}) with ${pcrTone} PCR (${pcrNum.toFixed(2)}). Wait for clean acceptance away from Flip before committing risk.`
      : `${isPosGamma ? 'Positive' : 'Negative'} Gamma with ${pcrTone} PCR (${pcrNum.toFixed(2)}) between structural walls. No clear directional edge — wait for breakout or pullback confirmation.`,
    45
  )

  if (isPosGamma && !isTransitionZone && isNearMaxPain && pcrNum >= 0.95 && pcrNum <= 1.25) {
    const otmCallShort = getOptionPrice(atmStrike + (step * 2), 'CE')
    const otmCallLong = getOptionPrice(atmStrike + (step * 4), 'CE')
    const otmPutShort = getOptionPrice(atmStrike - (step * 2), 'PE')
    const otmPutLong = getOptionPrice(atmStrike - (step * 4), 'PE')
    const icCredit = (otmCallShort != null && otmCallLong != null && otmPutShort != null && otmPutLong != null)
      ? Number(((otmCallShort - otmCallLong) + (otmPutShort - otmPutLong)).toFixed(1))
      : null
    const icMaxLoss = icCredit != null ? Number(((step * 2) - icCredit).toFixed(1)) : null
    const icWinProb = icCredit != null
      ? estimateBreakevenWinProb(spot, atmStrike - (step * 2) - icCredit, atmStrike + (step * 2) + icCredit, atmIVNum, dteDays, 'BETWEEN')
      : null
    const icEv = computeSpreadEv(icWinProb, icCredit, icMaxLoss)

    verdict = {
      strategyName: 'IRON CONDOR / RANGE PIN',
      type: 'DELTA_NEUTRAL',
      bias: 'NEUTRAL PINNING',
      conviction: 86,
      rationale: 'Dealer Long Gamma pinning price near Max Pain strike. Mean-reverting volatility dampens breakout drift.',
      legs: [
        { action: 'SELL', strike: atmStrike + (step * 2), type: 'CE', desc: describeShortStrike(atmStrike + (step * 2), 'OTM Call Short'), price: otmCallShort },
        { action: 'BUY', strike: atmStrike + (step * 4), type: 'CE', desc: 'Call Protection', price: otmCallLong },
        { action: 'SELL', strike: atmStrike - (step * 2), type: 'PE', desc: describeShortStrike(atmStrike - (step * 2), 'OTM Put Short'), price: otmPutShort },
        { action: 'BUY', strike: atmStrike - (step * 4), type: 'PE', desc: 'Put Protection', price: otmPutLong },
      ],
      netPremium: icCredit != null ? icCredit : '—',
      maxProfit: icCredit != null ? icCredit : '—',
      maxLoss: icMaxLoss != null ? icMaxLoss : '—',
      riskReward: (icMaxLoss != null && icCredit != null && icCredit > 0) ? `1 : ${(icCredit / icMaxLoss).toFixed(2)}` : '—',
      breakeven: icCredit != null ? `${(atmStrike - (step * 2) - icCredit).toFixed(1)} – ${(atmStrike + (step * 2) + icCredit).toFixed(1)}` : '—',
      winProb: icWinProb ?? 65,
      expectedValuePts: icEv,
    }
  } else if (!isPosGamma && !isTransitionZone && (spot > (callWallStrike || atmStrike + step * 2) || isPcrBullish)) {
    // Reclaim/breakout above wall or bullish flow in negative gamma: build defined-risk debit spread
    // targeting structural resistance (at least 4 steps wide if Call Wall allows) instead of uncapped naked buy.
    const longCallStrike = atmStrike
    const shortCallStrike = (callWallStrike && Number(callWallStrike) >= atmStrike + step * 2)
      ? Math.min(Number(callWallStrike), atmStrike + step * 4)
      : atmStrike + step * 4
    const atmCallLtp = getOptionPrice(longCallStrike, 'CE')
    const shortCallLtp = getOptionPrice(shortCallStrike, 'CE')
    const width = shortCallStrike - longCallStrike
    const bcsDebit = (atmCallLtp != null && shortCallLtp != null && atmCallLtp > shortCallLtp)
      ? Number((atmCallLtp - shortCallLtp).toFixed(1))
      : null
    const bcsMaxProfit = bcsDebit != null ? Number((width - bcsDebit).toFixed(1)) : null
    const bcsWinProb = bcsDebit != null
      ? estimateBreakevenWinProb(spot, longCallStrike + bcsDebit, null, atmIVNum, dteDays, 'ABOVE')
      : null
    const bcsEv = computeSpreadEv(bcsWinProb, bcsMaxProfit, bcsDebit)
    const bcsRrNum = (bcsMaxProfit != null && bcsDebit != null && bcsDebit > 0) ? (bcsMaxProfit / bcsDebit) : null

    if (bcsDebit != null && bcsRrNum != null && bcsRrNum < 1.0) {
      verdict = standDownVerdict(
        `Rejected Bull Call Spread (${longCallStrike}/${shortCallStrike} CE): R:R 1:${bcsRrNum.toFixed(1)}${bcsEv != null ? `, EV ${bcsEv >= 0 ? '+' : ''}${bcsEv} pts` : ''} fails minimum 1:1.0 risk/reward floor.`,
        42
      )
    } else if (bcsDebit != null) {
      verdict = {
        strategyName: 'BULL CALL SPREAD',
        type: 'DIRECTIONAL_BULL',
        bias: 'BULLISH',
        conviction: 78,
        rationale: 'Negative Gamma upside expansion with supportive flow; defined-risk spread targets structural resistance.',
        legs: [
          { action: 'BUY', strike: longCallStrike, type: 'CE', desc: 'ATM Call', price: atmCallLtp },
          { action: 'SELL', strike: shortCallStrike, type: 'CE', desc: describeShortStrike(shortCallStrike, 'OTM Short Call'), price: shortCallLtp },
        ],
        netPremium: bcsDebit,
        maxProfit: bcsMaxProfit,
        maxLoss: bcsDebit,
        riskReward: bcsRrNum != null ? `1 : ${bcsRrNum.toFixed(1)}` : '—',
        breakeven: `${(longCallStrike + bcsDebit).toFixed(1)}`,
        winProb: bcsWinProb ?? 50,
        expectedValuePts: bcsEv,
      }
    }
  } else if (isPcrBearish || (!isPosGamma && !isTransitionZone && spot < (putWallStrike || atmStrike - step * 2))) {
    const longPutStrike = atmStrike
    const shortPutStrike = (putWallStrike && Number(putWallStrike) <= atmStrike - step * 2)
      ? Math.max(Number(putWallStrike), atmStrike - step * 4)
      : atmStrike - step * 4
    const atmPutPrice = getOptionPrice(longPutStrike, 'PE')
    const otmPutPrice = getOptionPrice(shortPutStrike, 'PE')
    const width = longPutStrike - shortPutStrike
    const bpsDebit = (atmPutPrice != null && otmPutPrice != null && atmPutPrice > otmPutPrice)
      ? Number((atmPutPrice - otmPutPrice).toFixed(1))
      : null
    const bpsMaxProfit = bpsDebit != null ? Number((width - bpsDebit).toFixed(1)) : null
    const bpsWinProb = bpsDebit != null
      ? estimateBreakevenWinProb(spot, longPutStrike - bpsDebit, null, atmIVNum, dteDays, 'BELOW')
      : null
    const bpsEv = computeSpreadEv(bpsWinProb, bpsMaxProfit, bpsDebit)
    const bpsRrNum = (bpsMaxProfit != null && bpsDebit != null && bpsDebit > 0) ? (bpsMaxProfit / bpsDebit) : null

    if (bpsDebit != null && bpsRrNum != null && bpsRrNum < 1.0) {
      verdict = standDownVerdict(
        `Rejected Bear Put Spread (${longPutStrike}/${shortPutStrike} PE): R:R 1:${bpsRrNum.toFixed(1)}${bpsEv != null ? `, EV ${bpsEv >= 0 ? '+' : ''}${bpsEv} pts` : ''} fails minimum 1:1.0 risk/reward floor.`,
        42
      )
    } else if (bpsDebit != null) {
      verdict = {
        strategyName: 'BEAR PUT SPREAD',
        type: 'DIRECTIONAL_BEAR',
        bias: 'BEARISH',
        conviction: 80,
        rationale: 'Call writing resistance overhead with sub-0.85 PCR or breakdown below Put Wall in Negative Gamma.',
        legs: [
          { action: 'BUY', strike: longPutStrike, type: 'PE', desc: 'ATM Put', price: atmPutPrice },
          { action: 'SELL', strike: shortPutStrike, type: 'PE', desc: describeShortStrike(shortPutStrike, 'OTM Put Target'), price: otmPutPrice },
        ],
        netPremium: bpsDebit,
        maxProfit: bpsMaxProfit,
        maxLoss: bpsDebit,
        riskReward: bpsRrNum != null ? `1 : ${bpsRrNum.toFixed(1)}` : '—',
        breakeven: `${(longPutStrike - bpsDebit).toFixed(1)}`,
        winProb: bpsWinProb ?? 45,
        expectedValuePts: bpsEv,
      }
    }
  } else if (atmIVNum <= 13.0 && isPosGamma && !isTransitionZone) {
    // Low IV + confirmed long gamma pinning: defined-risk Iron Fly (never naked unlimited-loss straddle recommendation)
    const wing = step * 4
    const sc = getOptionPrice(atmStrike, 'CE')
    const sp = getOptionPrice(atmStrike, 'PE')
    const lc = getOptionPrice(atmStrike + wing, 'CE')
    const lp = getOptionPrice(atmStrike - wing, 'PE')
    const ifCredit = (sc != null && sp != null && lc != null && lp != null)
      ? Number(((sc - lc) + (sp - lp)).toFixed(1))
      : null
    const ifMaxLoss = ifCredit != null ? Number((wing - ifCredit).toFixed(1)) : null
    const ifWinProb = ifCredit != null
      ? estimateBreakevenWinProb(spot, atmStrike - ifCredit, atmStrike + ifCredit, atmIVNum, dteDays, 'BETWEEN')
      : null
    const ifEv = computeSpreadEv(ifWinProb, ifCredit, ifMaxLoss)

    if (ifCredit != null && ifMaxLoss != null && ifMaxLoss > 0) {
      verdict = {
        strategyName: 'IRON FLY / DEFINED PIN',
        type: 'THETA_DECAY',
        bias: 'NON-DIRECTIONAL',
        conviction: 76,
        rationale: 'Positive Gamma pinning with low IV favors a defined-risk Iron Fly over naked short options.',
        legs: [
          { action: 'SELL', strike: atmStrike, type: 'CE', desc: 'ATM Short Call', price: sc },
          { action: 'SELL', strike: atmStrike, type: 'PE', desc: 'ATM Short Put', price: sp },
          { action: 'BUY', strike: atmStrike + wing, type: 'CE', desc: 'Call Wing Hedge', price: lc },
          { action: 'BUY', strike: atmStrike - wing, type: 'PE', desc: 'Put Wing Hedge', price: lp },
        ],
        netPremium: ifCredit,
        maxProfit: ifCredit,
        maxLoss: ifMaxLoss,
        riskReward: `1 : ${(ifCredit / ifMaxLoss).toFixed(2)}`,
        breakeven: `${(atmStrike - ifCredit).toFixed(1)} – ${(atmStrike + ifCredit).toFixed(1)}`,
        winProb: ifWinProb ?? 58,
        expectedValuePts: ifEv,
      }
    }
  }

  // Final Single-Truth Gate 1: Reject strictly negative pre-cost expected value spreads
  if (
    verdict.type !== 'STAND_DOWN' &&
    verdict.expectedValuePts != null &&
    verdict.expectedValuePts <= 0
  ) {
    verdict = standDownVerdict(
      `Blocked ${verdict.strategyName}: pre-cost expected value is ${verdict.expectedValuePts.toFixed(1)} pts/unit (non-positive expectancy before STT & slippage).`,
      Math.min(verdict.conviction || 45, 45)
    )
  }

  // Final Single-Truth Gate 2: 12-Factor Orthogonal Engine overrides conflicting directional calls
  if (convictionScore && typeof convictionScore === 'object' && verdict.type !== 'STAND_DOWN') {
    const csScore = convictionScore.score ?? convictionScore.total_score
    const csVerdict = String(convictionScore.verdict || convictionScore.action || '').toUpperCase()
    const csStandDown = (
      (csScore != null && Number(csScore) < 60) ||
      csVerdict.includes('WAIT') ||
      csVerdict.includes('STAND') ||
      csVerdict.includes('NO_TRADE') ||
      csVerdict.includes('NO TRADE')
    )
    if (csStandDown) {
      verdict = standDownVerdict(
        `12-Factor Orthogonal Gate (${csScore != null ? `${csScore}/100` : 'WAIT'}): overriding ${verdict.strategyName}. Wait for multi-factor alignment before staging orders.`,
        csScore != null ? Number(csScore) : 45
      )
    }
  }

  return {
    ...verdict,
    isPosGamma,
    isTransitionZone,
    gammaFlipDistPct,
    distToPain,
    distToCallWall,
    distToPutWall,
    expected1DMove,
    expected1DMovePct,
    dteDays: dteDays || 0,
    atmStrike,
    step,
  }
}
