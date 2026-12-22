import { getCachedInstrument } from './dataLoaders'

/**
 * Effective-dated Jan 2027+ F&O lot size revisions (primary sources:
 * BSE Circular 20260930-58 & NSE/FAOP/76657 Circular 134/2026 dated 2026-09-30).
 * Dec 2026 and earlier expiries retain pre-revision sizes; all Jan 2027+ expiries use these.
 */
export const SENSEX_LOT_CUTOFF_DATE = '2027-01-01'
export const JAN_2027_LOT_REVISIONS = {
  SENSEX: 25,
  AMBUJACEM: 1350,
  APOLLOHOSP: 75,
  BHEL: 1250,
  BLUESTARCO: 350,
  BOSCHLTD: 15,
  CHOLAFIN: 300,
  CROMPTON: 2325,
  DABUR: 1375,
  FORCEMOT: 30,
  GODREJCP: 600,
  HDFCBANK: 750,
  ICICIGI: 350,
  ICICILIFE: 1100,
  IDEA: 36125,
  INFY: 500,
  IRFC: 6450,
  ITC: 1975,
  KPITTECH: 975,
  NTPC: 1600,
  NYKAA: 1575,
  PATANJALI: 1450,
  PAYTM: 325,
  PFC: 1525,
  PIIND: 225,
  POLYCAB: 75,
  RBLBANK: 1275,
  RECLTD: 1675,
  RVNL: 2525,
  SWIGGY: 1925,
  TATAELXSI: 175,
  TCS: 250,
  TMPV: 1750,
  VEDL: 1975,
  VOLTAS: 475,
  WAAREEENER: 225,
}

/**
 * Canonical NSE/BSE/MCX/CDS contract lot sizes (SSOT mirror of market.instruments.STANDARD_LOT_SIZES).
 */
export const CANONICAL_INDEX_LOTS = {
  NIFTY: 65,
  NIFTY50: 65,
  'NIFTY 50': 65,
  BANKNIFTY: 30,
  'NIFTY BANK': 30,
  FINNIFTY: 60,
  'NIFTY FINANCIAL SERVICES': 60,
  MIDCPNIFTY: 120,
  'NIFTY MID SELECT': 120,
  NIFTYNXT50: 25,
  SENSEX: 20,
  BANKEX: 30,
  CRUDEOIL: 100,
  NATURALGAS: 1250,
  GOLD: 100,
  GOLDM: 10,
  SILVER: 30,
  SILVERM: 5,
  COPPER: 2500,
  ZINC: 5000,
  ALUMINIUM: 5000,
  USDINR: 1000,
  EURINR: 1000,
  GBPINR: 1000,
  JPYINR: 1000,
}

export const INDEX_LOT_SIZES = CANONICAL_INDEX_LOTS

/**
 * Normalize an expiry string into YYYY-MM-DD when possible for date-aware lot lookups.
 */
function normalizeExpiryIso(expiryDate) {
  if (!expiryDate) return ''
  const s = String(expiryDate).trim()
  if (/^\d{4}-\d{2}-\d{2}/.test(s)) return s.slice(0, 10)
  const parsed = Date.parse(s)
  if (!Number.isNaN(parsed)) {
    const dt = new Date(parsed)
    const y = dt.getFullYear()
    const m = String(dt.getMonth() + 1).padStart(2, '0')
    const d = String(dt.getDate()).padStart(2, '0')
    return `${y}-${m}-${d}`
  }
  return ''
}

/**
 * Resolve canonical lot size for any Indian derivative underlying.
 */
export function getCanonicalLotSize(underlying, serverLotSize = null, expiryDate = null) {
  if (serverLotSize && Number(serverLotSize) > 0) return Number(serverLotSize)
  const clean = String(underlying || '')
    .toUpperCase()
    .replace(/^(NSE:|BSE:|NFO:|BFO:|MCX:|CDS:)/, '')
    .trim()

  const expIso = normalizeExpiryIso(expiryDate)
  if (clean === 'SENSEX') {
    if (expIso && expIso >= SENSEX_LOT_CUTOFF_DATE) return JAN_2027_LOT_REVISIONS.SENSEX
    return 20
  }
  if (expIso && expIso >= SENSEX_LOT_CUTOFF_DATE) {
    if (JAN_2027_LOT_REVISIONS[clean]) return JAN_2027_LOT_REVISIONS[clean]
    for (const [revSym, revLot] of Object.entries(JAN_2027_LOT_REVISIONS)) {
      if (revSym === 'SENSEX') continue
      if (clean.startsWith(revSym) && clean.length > revSym.length && /\d/.test(clean[revSym.length])) {
        return revLot
      }
    }
  }

  if (CANONICAL_INDEX_LOTS[clean]) return CANONICAL_INDEX_LOTS[clean]
  const inst = getCachedInstrument(clean)
  if (inst?.lotSize && Number(inst.lotSize) > 0) return Number(inst.lotSize)
  return 1
}

/**
 * Cumulative standard normal distribution for Black-Scholes option pricing.
 */
export function normalCDF(x) {
  const t = 1 / (1 + 0.2316419 * Math.abs(x))
  const d = 0.3989422804014327 * Math.exp((-x * x) / 2)
  const p =
    d *
    t *
    (0.31938153 +
      t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))))
  return x > 0 ? 1 - p : p
}

export function normalPDF(x) {
  return Math.exp(-0.5 * x * x) / Math.sqrt(2 * Math.PI)
}

/**
 * Estimate risk-neutral lognormal probability of finishing above/below/between breakevens.
 */
export function estimateBreakevenWinProb(spot, beLow, beHigh, ivPct, dteDays, mode = 'ABOVE') {
  const S = Number(spot)
  const sigma = Math.max(0.05, (Number(ivPct) || 14) / 100)
  const T = Math.max(1 / 365, (Number(dteDays) || 4) / 365)
  const r = 0.065
  const sqrtT = Math.sqrt(T)
  if (!S || S <= 0) return null
  const probAbove = (K) => {
    if (!K || K <= 0) return null
    const d2 = (Math.log(S / K) + (r - 0.5 * sigma * sigma) * T) / (sigma * sqrtT)
    return normalCDF(d2)
  }
  let p = null
  if (mode === 'ABOVE') {
    p = probAbove(beLow)
  } else if (mode === 'BELOW') {
    const pa = probAbove(beLow)
    p = pa != null ? 1 - pa : null
  } else if (mode === 'BETWEEN') {
    const pLow = probAbove(beLow)
    const pHigh = probAbove(beHigh)
    if (pLow != null && pHigh != null) p = Math.max(0, pLow - pHigh)
  }
  if (p == null || Number.isNaN(p)) return null
  return Math.max(5, Math.min(95, Math.round(p * 100)))
}

/**
 * Black-Scholes first- and second-order Greeks formatter for option chain rows.
 */
export function calculateGreeks(spot, strike, ivPct, isCall = true, daysToExpiry = 4, r = 0.065) {
  const S = Number(spot)
  const K = Number(strike)
  if (!S || S <= 0 || !K || K <= 0) {
    return {
      callDelta: '—',
      putDelta: '—',
      gamma: '—',
      vega: '—',
      callTheta: '—',
      putTheta: '—',
    }
  }
  const cleanIv = parseFloat(String(ivPct || '').replace(/[^0-9.-]/g, ''))
  if (!cleanIv || cleanIv <= 0) {
    return {
      callDelta: '—',
      putDelta: '—',
      gamma: '—',
      vega: '—',
      callTheta: '—',
      putTheta: '—',
    }
  }
  const sigma = Math.max(0.01, cleanIv / 100)
  const T = Math.max(1 / 365, (daysToExpiry || 4) / 365)
  const sqrtT = Math.sqrt(T)

  const d1 = (Math.log(S / K) + (r + (sigma * sigma) / 2) * T) / (sigma * sqrtT)
  const d2 = d1 - sigma * sqrtT

  const callDelta = normalCDF(d1)
  const putDelta = callDelta - 1
  const gamma = normalPDF(d1) / (S * sigma * sqrtT)
  const vega = (S * sqrtT * normalPDF(d1)) / 100
  const thetaCall = (-(S * normalPDF(d1) * sigma) / (2 * sqrtT) - r * K * Math.exp(-r * T) * normalCDF(d2)) / 365
  const thetaPut = (-(S * normalPDF(d1) * sigma) / (2 * sqrtT) + r * K * Math.exp(-r * T) * normalCDF(-d2)) / 365

  return {
    callDelta: Math.max(0, Math.min(1, callDelta)).toFixed(2),
    putDelta: Math.max(-1, Math.min(0, putDelta)).toFixed(2),
    gamma: (gamma * 100).toFixed(3),
    vega: vega.toFixed(2),
    callTheta: thetaCall.toFixed(1),
    putTheta: thetaPut.toFixed(1),
  }
}
