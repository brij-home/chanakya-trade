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
      isPosGamma: true,
      distToPain: 0,
      distToCallWall: 0,
      distToPutWall: 0,
      expected1DMove: 0,
      expected1DMovePct: '0.00',
      atmStrike: spot || 0,
      step: 100,
    }
  }

  const isPosGamma = spot >= (zeroGamma ?? (spot > 0 ? spot - 50 : 0))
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

  const getOptionPrice = (targetStrike, type) => {
    if (!optionsChain || optionsChain.length === 0) return null
    const row = optionsChain.find((r) => Math.abs(Number(r.strike) - Number(targetStrike)) < (step * 0.5))
    if (!row) return null
    const rawPrice = type === 'CE' ? (row.calls_ltp || row.calls_bid || row.calls_ask) : (row.puts_ltp || row.puts_bid || row.puts_ask)
    const num = parseFloat(String(rawPrice || 0).replace(/[^0-9.-]/g, ''))
    return num > 0 ? num : null
  }

  const atmCallPrice = getOptionPrice(atmStrike, 'CE')
  const otmCallPrice = getOptionPrice(atmStrike + (step * 2), 'CE')
  const bcsDebit = (atmCallPrice != null && otmCallPrice != null && atmCallPrice > otmCallPrice)
    ? Number((atmCallPrice - otmCallPrice).toFixed(1))
    : (atmCallPrice != null ? Number(atmCallPrice.toFixed(1)) : null)
  const bcsMaxProfit = bcsDebit != null ? Number(((step * 2) - bcsDebit).toFixed(1)) : null

  const bcsWinProb = bcsDebit != null
    ? estimateBreakevenWinProb(spot, atmStrike + bcsDebit, null, atmIVNum, dteDays, 'ABOVE')
    : null

  let verdict = {
    strategyName: 'BULL CALL SPREAD',
    type: 'DIRECTIONAL_BULL',
    bias: 'BULLISH',
    conviction: 88,
    rationale: 'Positive Gamma regime with strong Put OI writing cushion; institutional flow defending Put Wall support.',
    legs: [
      { action: 'BUY', strike: atmStrike, type: 'CE', desc: 'ATM Call', price: atmCallPrice },
      { action: 'SELL', strike: atmStrike + (step * 2), type: 'CE', desc: 'OTM Call (Call Wall)', price: otmCallPrice },
    ],
    netPremium: bcsDebit != null ? bcsDebit : '—',
    maxProfit: bcsMaxProfit != null ? bcsMaxProfit : '—',
    maxLoss: bcsDebit != null ? bcsDebit : '—',
    riskReward: (bcsMaxProfit != null && bcsDebit != null && bcsDebit > 0) ? `1 : ${(bcsMaxProfit / bcsDebit).toFixed(1)}` : '1 : 2.5',
    breakeven: bcsDebit != null ? `${(atmStrike + bcsDebit).toFixed(1)}` : '—',
    winProb: bcsWinProb ?? 50,
  }

  if (isPosGamma && isNearMaxPain && pcrNum >= 0.95 && pcrNum <= 1.25) {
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

    verdict = {
      strategyName: 'IRON CONDOR / RANGE PIN',
      type: 'DELTA_NEUTRAL',
      bias: 'NEUTRAL PINNING',
      conviction: 92,
      rationale: 'Dealer Long Gamma pinning price near Max Pain strike. Mean-reverting volatility dampens breakout drift.',
      legs: [
        { action: 'SELL', strike: atmStrike + (step * 2), type: 'CE', desc: 'OTM Call Short', price: otmCallShort },
        { action: 'BUY', strike: atmStrike + (step * 4), type: 'CE', desc: 'Call Protection', price: otmCallLong },
        { action: 'SELL', strike: atmStrike - (step * 2), type: 'PE', desc: 'OTM Put Short', price: otmPutShort },
        { action: 'BUY', strike: atmStrike - (step * 4), type: 'PE', desc: 'Put Protection', price: otmPutLong },
      ],
      netPremium: icCredit != null ? icCredit : '—',
      maxProfit: icCredit != null ? icCredit : '—',
      maxLoss: icMaxLoss != null ? icMaxLoss : '—',
      riskReward: (icMaxLoss != null && icCredit != null && icCredit > 0) ? `1 : ${(icMaxLoss / icCredit).toFixed(1)}` : '1 : 3.4',
      breakeven: icCredit != null ? `${(atmStrike - (step * 2) - icCredit).toFixed(1)} – ${(atmStrike + (step * 2) + icCredit).toFixed(1)}` : '—',
      winProb: icWinProb ?? 65,
    }
  } else if (!isPosGamma && (spot > (callWallStrike || atmStrike + 100) || isPcrBullish)) {
    const atmCallLtp = getOptionPrice(atmStrike, 'CE')
    const longCallPrem = atmCallLtp != null ? Number(atmCallLtp.toFixed(1)) : null
    const lcWinProb = longCallPrem != null
      ? estimateBreakevenWinProb(spot, atmStrike + longCallPrem, null, atmIVNum, dteDays, 'ABOVE')
      : null

    verdict = {
      strategyName: 'LONG GAMMA SURGE / BREAKOUT',
      type: 'VOLATILITY_EXPANSION',
      bias: 'AGGRESSIVE BULLISH',
      conviction: 85,
      rationale: 'Spot broke above flip level into Negative Gamma territory; dealer short-gamma hedging will accelerate upward velocity.',
      legs: [
        { action: 'BUY', strike: atmStrike, type: 'CE', desc: 'ATM Momentum Call', price: atmCallLtp },
      ],
      netPremium: longCallPrem != null ? longCallPrem : '—',
      maxProfit: 'UNLIMITED',
      maxLoss: longCallPrem != null ? longCallPrem : '—',
      riskReward: 'Asymmetric (1 : 4+)',
      breakeven: longCallPrem != null ? `${(atmStrike + longCallPrem).toFixed(1)}` : '—',
      winProb: lcWinProb ?? 42,
    }
  } else if (isPcrBearish || (!isPosGamma && spot < (putWallStrike || atmStrike - 100))) {
    const atmPutPrice = getOptionPrice(atmStrike, 'PE')
    const otmPutPrice = getOptionPrice(atmStrike - (step * 2), 'PE')
    const bpsDebit = (atmPutPrice != null && otmPutPrice != null && atmPutPrice > otmPutPrice)
      ? Number((atmPutPrice - otmPutPrice).toFixed(1))
      : (atmPutPrice != null ? Number(atmPutPrice.toFixed(1)) : null)
    const bpsMaxProfit = bpsDebit != null ? Number(((step * 2) - bpsDebit).toFixed(1)) : null
    const bpsWinProb = bpsDebit != null
      ? estimateBreakevenWinProb(spot, atmStrike - bpsDebit, null, atmIVNum, dteDays, 'BELOW')
      : null

    verdict = {
      strategyName: 'BEAR PUT SPREAD',
      type: 'DIRECTIONAL_BEAR',
      bias: 'BEARISH',
      conviction: 87,
      rationale: 'Call writing resistance overhead with sub-0.85 PCR and Negative Gamma breakdown risk.',
      legs: [
        { action: 'BUY', strike: atmStrike, type: 'PE', desc: 'ATM Put', price: atmPutPrice },
        { action: 'SELL', strike: atmStrike - (step * 2), type: 'PE', desc: 'OTM Put Target', price: otmPutPrice },
      ],
      netPremium: bpsDebit != null ? bpsDebit : '—',
      maxProfit: bpsMaxProfit != null ? bpsMaxProfit : '—',
      maxLoss: bpsDebit != null ? bpsDebit : '—',
      riskReward: (bpsMaxProfit != null && bpsDebit != null && bpsDebit > 0) ? `1 : ${(bpsMaxProfit / bpsDebit).toFixed(1)}` : '1 : 2.5',
      breakeven: bpsDebit != null ? `${(atmStrike - bpsDebit).toFixed(1)}` : '—',
      winProb: bpsWinProb ?? 45,
    }
  } else if (atmIVNum <= 13.0 && isPosGamma) {
    const straddleCall = getOptionPrice(atmStrike, 'CE')
    const straddlePut = getOptionPrice(atmStrike, 'PE')
    const straddlePrem = (straddleCall != null && straddlePut != null)
      ? Number((straddleCall + straddlePut).toFixed(1))
      : null
    const ssWinProb = straddlePrem != null
      ? estimateBreakevenWinProb(spot, atmStrike - straddlePrem, atmStrike + straddlePrem, atmIVNum, dteDays, 'BETWEEN')
      : null

    verdict = {
      strategyName: 'SHORT STRADDLE / THETA HARVEST',
      type: 'THETA_DECAY',
      bias: 'NON-DIRECTIONAL',
      conviction: 89,
      rationale: 'Subdued volatility with tight dealer pinning creates optimal conditions for theta harvesting.',
      legs: [
        { action: 'SELL', strike: atmStrike, type: 'CE', desc: 'ATM Short Call', price: straddleCall },
        { action: 'SELL', strike: atmStrike, type: 'PE', desc: 'ATM Short Put', price: straddlePut },
      ],
      netPremium: straddlePrem != null ? straddlePrem : '—',
      maxProfit: straddlePrem != null ? straddlePrem : '—',
      maxLoss: 'Defined by Stop-Loss (30% premium)',
      riskReward: '1 : 1.5',
      breakeven: straddlePrem != null ? `${(atmStrike - straddlePrem).toFixed(1)} – ${(atmStrike + straddlePrem).toFixed(1)}` : '—',
      winProb: ssWinProb ?? 60,
    }
  }

  return {
    ...verdict,
    isPosGamma,
    distToPain,
    distToCallWall,
    distToPutWall,
    expected1DMove,
    expected1DMovePct,
    atmStrike,
    step,
  }
}
