import { cleanSymbol } from './symbolUtils'

/**
 * Normalizes filter selection state (Set, Array, string, or empty/ALL).
 */
export function isAllOrEmpty(val) {
  if (!val) return true
  if (typeof val === 'string') return val === 'ALL' || val === ''
  if (val instanceof Set) return val.size === 0 || val.has('ALL')
  if (Array.isArray(val)) return val.length === 0 || val.includes('ALL')
  return true
}

export function normalizeToSet(val) {
  if (!val) return new Set()
  if (val instanceof Set) return val
  if (Array.isArray(val)) return new Set(val.filter((v) => v !== 'ALL'))
  if (typeof val === 'string') return val === 'ALL' || val === '' ? new Set() : new Set([val])
  return new Set()
}

/**
 * Extracts clean underlying root from cash or F&O contract symbols for Terminal/Charts/Options routing.
 * Example: 'NSE:RELIANCE26DECFUT' -> 'RELIANCE', 'NSE:NIFTY26D0325000CE' -> 'NIFTY'
 */
const DERIV_CONTRACT_RE =
  /^([A-Z0-9&-]+?)(?:\d{2}(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC|[1-9OND]\d{2})(?:FUT|\d+(?:\.\d+)?(?:CE|PE)))$/

export function extractUnderlyingRoot(symbol) {
  if (!symbol) return ''
  let s = String(symbol)
    .toUpperCase()
    .trim()
    .replace(/^(NSE:|BSE:|NFO:|BFO:|MCX:|CDS:|CRYPTO:)/i, '')
    .replace(/-(EQ|BE|SM|BL|INDEX)$/i, '')
  const match = DERIV_CONTRACT_RE.exec(s)
  if (match) {
    s = match[1]
  }
  return cleanSymbol(s)
}

/**
 * Translates raw Level-3 / Level-2 market depth signals into clear, actionable institutional intelligence.
 */
export function deriveSentinelIntel(slot) {
  const depthSource = String(slot?.depth_source || 'LIVE').toUpperCase()
  if (depthSource === 'PENDING_TBT' || depthSource === 'WS_L1' || depthSource === 'UNAVAILABLE') {
    return {
      bias: 'PENDING',
      badge: '⏳ AWAITING L3 TBT',
      tag: 'PENDING TBT',
      headline: 'Awaiting First 50-Depth TBT Packet',
      meaning: 'Slot subscription is active or warm in L1 quotes, but no L3 50-level market depth packet has arrived yet.',
      decision: 'WAIT FOR FIRST TBT SNAPSHOT: Price (LTP) may stream from L1 while L3 depth and OBI-50 initialize.',
    }
  }
  const ageSec = Number(slot?.last_packet_age_seconds || 0)
  if (slot?.is_stale || ageSec > 45) {
    return {
      bias: 'STALE',
      badge: '⏸️ STALE TBT FEED',
      tag: ageSec > 0 ? `STALE ${Math.round(ageSec)}s` : 'STALE',
      headline: `TBT Feed Stale (${ageSec > 0 ? `${Math.round(ageSec)}s old` : 'paused'})`,
      meaning: '50-level TBT updates have paused on this slot; spoof and fortress signals are muted until fresh ticks resume.',
      decision: 'AWAIT FRESH TICKS OR USE L2 / PRICE ACTION: Do not trade off stale depth labels.',
    }
  }
  if (depthSource === 'DATA_SOCKET_5L') {
    return {
      bias: 'L2_PROXY',
      badge: '📡 L2 5-DEPTH PROXY',
      tag: '5L FALLBACK',
      headline: 'Using L2 5-Level WS Proxy (Awaiting 50-Depth TBT)',
      meaning: '50-level TBT packets have not arrived for this slot yet. Displayed depth imbalance is computed from 5-level DataSocket quotes, not full institutional L3 depth.',
      decision: 'AWAIT L3 CONFIRMATION: Treat 5-level OBI as a short-range proxy only; spoof and fortress-wall checks require live 50-depth TBT packets.',
    }
  }
  if (slot?.sentinel_intel && typeof slot.sentinel_intel === 'object') {
    return slot.sentinel_intel
  }
  const isSpoof = Boolean(slot?.spoof_trap_warning)
  const isBidFortress = Boolean(slot?.fortress_bid_wall_confirmed)
  const isAskFortress = Boolean(slot?.fortress_ask_wall_confirmed)
  const obi = Number(slot?.obi_50 || 0)

  if (isSpoof) {
    const isAskSpoof = String(slot.spoof_trap_warning).includes('ASK_SPOOF')
    if (isAskSpoof && obi > -0.25) {
      return {
        bias: 'BULLISH',
        badge: '🚀 BEAR TRAP / SHORT SQUEEZE',
        tag: 'ASK SPOOF',
        headline: 'Fake Asks Vanished — Resistance Removed',
        meaning:
          'A large resting sell block vanished as spot approached. Bluffing sellers fled, clearing the path upward.',
        decision:
          'FAVOR LONGS / CALLS: Overhead ceiling was an illusion. Expect accelerated upside breakout as trapped shorts cover.',
      }
    }
    if (!isAskSpoof) {
      return {
        bias: 'CAUTION_BEAR',
        badge: '⚠️ BULL TRAP / RUGPULL',
        tag: 'BID SPOOF',
        headline: 'Fake Bids Vanished — Support Pulled',
        meaning:
          'A large resting buy wall vanished as spot approached within 0.15%. Deceptive liquidity intended to lure retail buyers.',
        decision:
          'DO NOT CHASE LONGS: High risk of sudden downside dump. Wait for verified absorption or look for put entries.',
      }
    }
  }

  if (isBidFortress && obi <= -0.25) {
    return {
      bias: 'CAUTION_BEAR',
      badge: '⚠️ FRAGILE BID FLOOR / SUPPLY',
      tag: 'FORTRESS BID + SELL OBI',
      headline: `Bid Wall Under Heavy Supply (OBI-50 ${obi.toFixed(2)})`,
      meaning: `Resting buy orders present, BUT overall 50-level order flow is heavily bearish (${obi.toFixed(2)}).`,
      decision: 'CAUTION ON LONGS: Confirm absorption holds before buying into negative OBI-50.',
    }
  }

  if (isAskFortress && obi >= 0.25) {
    return {
      bias: 'BULLISH',
      badge: '⚠️ FRAGILE ASK WALL / SQUEEZE',
      tag: 'FORTRESS ASK + BUY OBI',
      headline: `Sell Wall Under Demand Surge (OBI-50 +${obi.toFixed(2)})`,
      meaning: `Resting sell orders present, BUT overall 50-level order flow is heavily bullish (+${obi.toFixed(2)}).`,
      decision: 'DO NOT SHORT BLINDLY: High upside squeeze risk if overhead wall clears.',
    }
  }

  if (isBidFortress) {
    return {
      bias: 'BULLISH',
      badge: '🛡️ BULLISH DEMAND FLOOR',
      tag: 'FORTRESS BID',
      headline: 'Institutional Buyer Fortress Holding >15s',
      meaning: 'Massive institutional buy orders holding firmly across multiple levels without cancelling.',
      decision:
        'FAVOR CALLS / LONGS: Defended support level. Anchor your Invalidation Stop-Loss just below this floor.',
    }
  }

  if (isAskFortress) {
    return {
      bias: 'BEARISH',
      badge: '🏰 BEARISH SUPPLY CEILING',
      tag: 'FORTRESS ASK',
      headline: 'Institutional Seller Fortress Holding >15s',
      meaning: 'Heavy institutional sell orders capping upside across multiple levels without cancelling.',
      decision:
        'FAVOR PUTS / SHORTS: Immovable overhead roadblock. Take profit on longs; do not chase breakout until cleared.',
    }
  }

  if (obi >= 0.25) {
    return {
      bias: 'BULLISH',
      badge: '📈 NET BUY PRESSURE',
      tag: `OBI +${Math.round(obi * 100)}%`,
      headline: `Deep Bid Absorption (+${(obi * 100).toFixed(0)}%)`,
      meaning:
        'Buyers command dominant depth across 50 levels. Persistent bid layering indicates institutional accumulation.',
      decision:
        'BULLISH ACCUMULATION: Order flow supports upward drift. Favorable backdrop for continuation longs.',
    }
  }

  if (obi <= -0.25) {
    return {
      bias: 'BEARISH',
      badge: '📉 NET SELL PRESSURE',
      tag: `OBI ${Math.round(obi * 100)}%`,
      headline: `Heavy Ask Distribution (${(obi * 100).toFixed(0)}%)`,
      meaning:
        'Sellers command dominant depth across 50 levels. Persistent ask stacking indicates institutional distribution.',
      decision:
        'BEARISH DISTRIBUTION: Heavy overhead supply. Favorable backdrop for put setups; caution on longs.',
    }
  }

  return {
    bias: 'NEUTRAL',
    badge: '⚖️ BALANCED AUCTION',
    tag: `DENSITY ${slot?.density_score || 0}%`,
    headline: 'Symmetric Two-Sided Depth',
    meaning: 'Bids and asks are evenly matched with no predatory resting barriers or fleeing orders.',
    decision:
      'TRADE PRICE ACTION: No order book distortion detected. Rely on standard VWAP, Camarilla pivots, and price action.',
  }
}

/**
 * Mission buckets exposed by /api/fyers/screeners/focus
 */
export const SCREENER_BUCKETS = [
  {
    id: 'ALL',
    label: 'All Focus Leaders',
    icon: '🎯',
    desc: 'Composite top-ranked F&O & active market leaders across all Screener v3 signals',
  },
  {
    id: 'intraday_movers',
    label: 'Intraday Movers',
    icon: '🔥',
    desc: 'Balanced top bullish & bearish intraday velocity movers (5m spurts, gainers/losers, volume shockers)',
  },
  {
    id: 'opening_drive_candidates',
    label: 'Opening Drives',
    icon: '⚡',
    desc: 'Open=Low / Open=High and gap-reversal session opening drive setups',
  },
  {
    id: 'derivatives_oi_leaders',
    label: 'Futures OI Buildup',
    icon: '📈',
    desc: 'Near-month F&O futures showing fresh Long Buildup, Short Buildup, or Short Covering',
  },
  {
    id: 'options_hot_underlyings',
    label: 'Hot Option Underlyings',
    icon: '🧩',
    desc: 'Underlyings seeing heaviest index & stock option OI expansion',
  },
  {
    id: 'options_hot_contracts',
    label: 'Hot Option Contracts',
    icon: '📜',
    desc: 'Exact active CE/PE strike contracts surfacing in Fyers option OI screeners',
    isContractList: true,
  },
  {
    id: 'coiling_near_pivot',
    label: 'Coiling Near Pivot',
    icon: '🌀',
    desc: 'Liquid F&O names with EOD technical tailwinds staying compact near pivots (not overextended)',
  },
  {
    id: 'liquid_leaders',
    label: 'Liquid Anchors',
    icon: '💧',
    desc: 'Highest turnover NSE F&O stocks ranked by traded value',
  },
  {
    id: 'neutral_range_candidates',
    label: 'Neutral / Range',
    icon: '⚖️',
    desc: 'High-liquidity bounded-range candidates suited for non-directional or spread structures',
  },
  {
    id: 'eod_swing_candidates',
    label: 'EOD Technical & Swing',
    icon: '📅',
    desc: 'R1/S1 breakouts, MACD crossovers, 50/200 Golden/Death crosses, and candlestick patterns',
  },
  {
    id: 'commodity_movers',
    label: 'MCX Commodities',
    icon: '🛢️',
    desc: 'Active MCX commodity gainers, losers, and futures OI buildup',
    policyGroup: 'COMMODITY',
  },
]

export const OI_BIAS_META = {
  LONG_BUILDUP: {
    label: 'Long Buildup',
    short: 'L-OI',
    color: 'var(--color-profit)',
    bg: 'rgba(0, 214, 143, 0.14)',
    border: 'rgba(0, 214, 143, 0.35)',
    desc: 'Price rising alongside rising Futures OI (fresh long positioning)',
  },
  SHORT_BUILDUP: {
    label: 'Short Buildup',
    short: 'S-OI',
    color: 'var(--color-loss)',
    bg: 'rgba(255, 79, 123, 0.14)',
    border: 'rgba(255, 79, 123, 0.35)',
    desc: 'Price falling alongside rising Futures OI (fresh short positioning)',
  },
  SHORT_COVERING: {
    label: 'Short Covering',
    short: 'COV',
    color: 'var(--color-sky)',
    bg: 'rgba(14, 165, 233, 0.14)',
    border: 'rgba(14, 165, 233, 0.35)',
    desc: 'Price rising while Futures OI declines (shorts covering positions)',
  },
  LONG_UNWINDING: {
    label: 'Long Unwinding',
    short: 'UNW',
    color: 'var(--color-gold)',
    bg: 'rgba(245, 166, 35, 0.14)',
    border: 'rgba(245, 166, 35, 0.35)',
    desc: 'Price falling while Futures OI declines (longs booking/exiting)',
  },
}

export function getOiBiasMeta(bias) {
  return OI_BIAS_META[String(bias || '').toUpperCase()] || null
}

export const OPT_FLOW_META = {
  CALL_SHORT_COV: {
    label: 'Call Short Cov',
    tone: 'profit',
    desc: 'BULLISH: Call writers are buying back short CE contracts (CE LTP ↑ while CE OI ↓) — overhead resistance is dissolving.',
  },
  PUT_SHORT_COV: {
    label: 'Put Short Cov',
    tone: 'loss',
    desc: 'BEARISH: Put writers are covering short PE contracts (PE LTP ↑ while PE OI ↓) — downside support floor is giving way.',
  },
  PUT_WRITING_FLOOR: {
    label: 'Put Writing Floor',
    tone: 'profit',
    desc: 'BULLISH: Heavy PE short buildup below spot (PE OI ↑, PE LTP ↓) — option sellers are defending a downside floor.',
  },
  PUT_WRITING_SUPPORT: {
    label: 'Put Writing Support',
    tone: 'profit',
    desc: 'BULLISH: Option chain Put OI heavily exceeds Call OI (elevated PCR), indicating institutional downside support.',
  },
  CALL_WRITING_WALL: {
    label: 'Call Writing Wall',
    tone: 'loss',
    desc: 'BEARISH: Heavy CE short buildup above spot (CE OI ↑, CE LTP ↓) — option sellers are capping upside breakouts.',
  },
  CALL_WRITING_CAP: {
    label: 'Call Writing Cap',
    tone: 'loss',
    desc: 'BEARISH: Option chain Call OI heavily exceeds Put OI (depressed PCR), flagging an institutional supply ceiling.',
  },
  CALL_LONG_BUILDUP: {
    label: 'Call Long Buildup',
    tone: 'profit',
    desc: 'BULLISH: Aggressive fresh Call buying (CE LTP ↑ alongside CE OI ↑) — directional upside positioning.',
  },
  PUT_LONG_BUILDUP: {
    label: 'Put Long Buildup',
    tone: 'loss',
    desc: 'BEARISH: Aggressive fresh Put buying (PE LTP ↑ alongside PE OI ↑) — directional downside protection/bets.',
  },
  BULL_PCR_SUPPORT: {
    label: 'Bull PCR Support',
    tone: 'profit',
    desc: 'BULLISH: Put-Call OI Ratio > 1.20 signals stronger Put writing cushion than Call resistance.',
  },
  BEAR_PCR_CAP: {
    label: 'Bear PCR Cap',
    tone: 'loss',
    desc: 'BEARISH: Put-Call OI Ratio < 0.75 signals heavier overhead Call writing than Put support.',
  },
  CALL_OPEN_DRIVE: {
    label: 'Call Open Drive',
    tone: 'profit',
    desc: 'BULLISH: Call option opened at its session low (Open=Low) with immediate buyer follow-through.',
  },
  PUT_OPEN_DRIVE: {
    label: 'Put Open Drive',
    tone: 'loss',
    desc: 'BEARISH: Put option opened at its session low (Open=Low) with immediate downside hedging/buying.',
  },
  PREMIUM_SURGE: {
    label: 'Premium Surge',
    tone: 'gold',
    desc: 'VOLATILITY: Rapid intraday jump in ATM/active option premiums; inspect direction/PCR before chasing.',
  },
  SHORT_COVERING: {
    label: 'Opt Short Cov',
    tone: 'sky',
    desc: 'Option sellers unwinding short contracts (Option LTP ↑ while OI ↓). Inspect CE vs PE strikes for direction.',
  },
  LONG_BUILDUP: {
    label: 'Opt Long OI',
    tone: 'indigo',
    desc: 'Fresh option buying alongside expanding Open Interest.',
  },
}

export function getOptFlowMeta(bias) {
  const key = String(bias || '').toUpperCase().trim()
  if (!key) return null
  if (OPT_FLOW_META[key]) return OPT_FLOW_META[key]
  return {
    label: key.replace(/_/g, ' '),
    tone: 'indigo',
    desc: `Option flow regime: ${key.replace(/_/g, ' ')}`,
  }
}

export const FUT_OPT_DIVERGENCE_META = {
  BULLISH_OPT_VS_BEAR_FUT: {
    label: 'OPT≠FUT Squeeze',
    tone: 'profit',
    desc: 'BULLISH DIVERGENCE: Futures show Short Buildup / Unwinding, while Options show Call Short Covering or Put Writing support — classic V-reversal / short-squeeze setup.',
  },
  BEARISH_OPT_VS_BULL_FUT: {
    label: 'OPT≠FUT Trap',
    tone: 'loss',
    desc: 'BEARISH DIVERGENCE: Futures show Long Buildup / Covering, while Options show Put Short Covering or overhead Call Writing — watch for upside trap / rejection.',
  },
}

export function getFutOptDivergenceMeta(divergence) {
  const key = String(divergence || '').toUpperCase().trim()
  return FUT_OPT_DIVERGENCE_META[key] || null
}

export const SCREEN_TAG_META = {
  MOST_ACTIVE: { label: 'Most Active', tone: 'muted', desc: 'Top NSE/F&O contracts ranked by intraday traded turnover.' },
  TOP_GAINER: { label: 'Top Gainer', tone: 'profit', desc: 'Leading intraday percentage gainers.' },
  TOP_LOSER: { label: 'Top Loser', tone: 'loss', desc: 'Leading intraday percentage losers.' },
  SPURT_5M: { label: '5m Spurt', tone: 'profit', desc: 'Rapid 5-minute upward price acceleration.' },
  DROP_5M: { label: '5m Drop', tone: 'loss', desc: 'Rapid 5-minute downward price drop.' },
  VOL_SHOCKER: { label: 'Vol Shocker', tone: 'gold', desc: 'Unusual volume expansion relative to trailing average.' },
  'OPEN=LOW': { label: 'Open = Low', tone: 'profit', desc: 'Bullish opening drive: day open equals intraday low.' },
  'OPEN=HIGH': { label: 'Open = High', tone: 'loss', desc: 'Bearish opening drive: day open equals intraday high.' },
  GAP_DOWN_REV: { label: 'Gap-Down Rev', tone: 'profit', desc: 'Opened gap-down and reclaiming higher intraday levels.' },
  GAP_UP_REV: { label: 'Gap-Up Rev', tone: 'loss', desc: 'Opened gap-up and fading below opening strength.' },
  NEAR_HIGH: { label: 'Near Day High', tone: 'profit', desc: 'Trading within proximity of session high.' },
  NEAR_LOW: { label: 'Near Day Low', tone: 'loss', desc: 'Trading near session low under supply pressure.' },
  FUT_LONG_OI: { label: 'Fut Long OI', tone: 'profit', desc: 'Futures Long Buildup: Futures price ↑ and Open Interest ↑.' },
  FUT_SHORT_OI: { label: 'Fut Short OI', tone: 'loss', desc: 'Futures Short Buildup: Futures price ↓ and Open Interest ↑.' },
  FUT_SHORT_COV: { label: 'Short Cover', tone: 'sky', desc: 'Futures Short Covering: Futures price ↑ while Open Interest ↓.' },
  'IDX_FUT_OPEN=LOW': { label: 'Fut Open=Low', tone: 'profit', desc: 'Index Futures opened at day low with sustained bid control.' },
  'IDX_FUT_OPEN=HIGH': { label: 'Fut Open=High', tone: 'loss', desc: 'Index Futures opened at day high with sustained ask pressure.' },
  OPT_OI_HOT: { label: 'Hot Opt OI', tone: 'indigo', desc: 'High Open Interest / turnover activity in stock option strikes.' },
  IDX_OPT_BUY: { label: 'Index Opt Flow', tone: 'indigo', desc: 'Active fresh option buying / OI expansion in weekly/monthly index options.' },
  IDX_OPT_SHORT_OI: { label: 'Idx Opt Writers', tone: 'indigo', desc: 'Active option writing (PE floor or CE wall) in index option strikes.' },
  IDX_OPT_SHORT_COV: { label: 'Idx Opt Cov', tone: 'sky', desc: 'Index Option Short Covering (Option LTP ↑ while OI ↓): check Option Flow badge for Call Cov (Bullish) vs Put Cov (Bearish).' },
  IDX_OPT_PREM_SURGE: { label: 'Prem Surge', tone: 'gold', desc: 'Sharp intraday expansion in index option premiums.' },
  'IDX_OPT_OPEN=LOW': { label: 'Opt Open=Low', tone: 'profit', desc: 'Option strike opened at day low and rallied cleanly.' },
  MCX_GAINER: { label: 'MCX Gainer', tone: 'profit', desc: 'Top MCX commodity gainer.' },
  MCX_LOSER: { label: 'MCX Loser', tone: 'loss', desc: 'Top MCX commodity loser.' },
  MCX_LONG_OI: { label: 'MCX Long OI', tone: 'profit', desc: 'Commodity Futures Long Buildup (Price ↑, OI ↑).' },
  MCX_SHORT_OI: { label: 'MCX Short OI', tone: 'loss', desc: 'Commodity Futures Short Buildup (Price ↓, OI ↑).' },
  MCX_OPT_SHORT_COV: { label: 'MCX Opt Cov', tone: 'sky', desc: 'MCX Option Short Covering (Option LTP ↑, OI ↓).' },
  NEAR_1W_HIGH: { label: 'Near 1W High', tone: 'profit', desc: 'Price hovering near 1-week resistance breakout zone.' },
  '1W_HIGH_VOL': { label: '1W Vol Break', tone: 'profit', desc: '1-week high breakout on elevated volume.' },
  '1W_LOW_VOL': { label: '1W Vol Drop', tone: 'loss', desc: '1-week low breakdown on elevated volume.' },
  '1M_HIGH_VOL': { label: '1M Vol Break', tone: 'gold', desc: '1-month high volume surge breakout.' },
  R1_BREAK: { label: 'R1 Breakout', tone: 'profit', desc: 'Crossed classic Pivot R1 resistance level.' },
  S1_BREAK: { label: 'S1 Breakdown', tone: 'loss', desc: 'Broke below classic Pivot S1 support level.' },
  MACD_BULL: { label: 'MACD Bull', tone: 'profit', desc: 'MACD line crossed above signal line.' },
  MACD_BEAR: { label: 'MACD Bear', tone: 'loss', desc: 'MACD line crossed below signal line.' },
  GOLDEN_50_200: { label: 'Golden Cross', tone: 'gold', desc: '50-day SMA crossed above 200-day SMA.' },
  DEATH_50_200: { label: 'Death Cross', tone: 'loss', desc: '50-day SMA crossed below 200-day SMA.' },
  MFI_OB: { label: 'MFI Overbought', tone: 'loss', desc: 'Money Flow Index in overbought territory.' },
  MFI_OS: { label: 'MFI Oversold', tone: 'profit', desc: 'Money Flow Index in oversold bounce zone.' },
  BULL_ENGULF: { label: 'Bull Engulf', tone: 'profit', desc: 'Bullish Engulfing candlestick reversal.' },
  BEAR_ENGULF: { label: 'Bear Engulf', tone: 'loss', desc: 'Bearish Engulfing candlestick reversal.' },
  HAMMER: { label: 'Hammer', tone: 'profit', desc: 'Hammer lower-wick absorption reversal.' },
  MORNING_STAR: { label: 'Morning Star', tone: 'profit', desc: 'Three-bar Morning Star bullish reversal.' },
}

export function formatScreenTag(tag) {
  const key = String(tag || '').toUpperCase()
  return SCREEN_TAG_META[key] || { label: key.replace(/_/g, ' '), tone: 'muted' }
}
