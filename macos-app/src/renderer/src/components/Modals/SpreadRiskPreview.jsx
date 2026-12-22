import { useMemo } from 'react'
import { AlertTriangle, ShieldCheck } from 'lucide-react'
import { getCanonicalLotSize, JAN_2027_LOT_REVISIONS } from '../../data/fnoMetadata'

/**
 * Compute read-only pre-trade risk preview metrics for multi-leg spreads.
 * Strictly advisory display — never alters OMS preview_hash, idempotency, or order submission.
 */
export function evaluateSpreadRiskPreview(legs = [], defaultUnderlying = '', defaultExpiry = '') {
  if (!Array.isArray(legs) || legs.length < 2) return null

  const normalized = legs.map((leg, idx) => {
    const action = String(leg.action || leg.side || 'BUY').toUpperCase()
    const optType = String(leg.type || leg.option_type || 'CE').toUpperCase()
    const strike = Number(leg.strike || 0)
    const premium = Number(leg.premium ?? leg.price ?? 0)
    const lots = Math.max(1, Number(leg.lots || 1))
    const expiry = leg.expiry || leg.expiry_date || defaultExpiry || ''
    const symBase = String(leg.underlying || defaultUnderlying || leg.symbol || '')
      .toUpperCase()
      .replace(/^(NSE:|BSE:|NFO:|BFO:)/, '')
      .replace(/\s.*$/, '')
      .replace(/\d+(?:CE|PE|FUT)$/, '')
    const resolvedLot = Number(leg.lot_size || leg.lotSize) || getCanonicalLotSize(symBase, null, expiry)
    const qty = Number(leg.qty || leg.quantity) || lots * resolvedLot
    return {
      idx,
      action,
      optType,
      strike,
      premium,
      lots,
      lotSize: resolvedLot,
      qty,
      expiry,
      symBase,
    }
  })

  let buyQty = 0
  let sellQty = 0
  let buyLots = 0
  let sellLots = 0
  let netCashflow = 0 // + = credit, - = debit
  let maxStrikeWidth = 0
  const distinctLots = new Map() // lotSize -> [expiries]

  for (const l of normalized) {
    if (l.action === 'BUY') {
      buyQty += l.qty
      buyLots += l.lots
      netCashflow -= l.premium * l.qty
    } else {
      sellQty += l.qty
      sellLots += l.lots
      netCashflow += l.premium * l.qty
    }
    if (l.lotSize > 0) {
      const exList = distinctLots.get(l.lotSize) || []
      const label = l.expiry || 'leg'
      if (!exList.includes(label)) exList.push(label)
      distinctLots.set(l.lotSize, exList)
    }
  }

  for (let i = 0; i < normalized.length; i++) {
    for (let j = i + 1; j < normalized.length; j++) {
      if (normalized[i].optType === normalized[j].optType && normalized[i].action !== normalized[j].action) {
        const w = Math.abs(normalized[i].strike - normalized[j].strike)
        if (w > maxStrikeWidth) maxStrikeWidth = w
      }
    }
  }

  const legImbalanced = buyQty !== sellQty
  const lotMismatch = distinctLots.size > 1
  const lotMismatchPairs = lotMismatch
    ? Array.from(distinctLots.entries()).map(([lot, exps]) => `${lot} (${exps.join('/')})`)
    : []

  const hasUnhedgedShort = sellQty > buyQty
  const matchedQty = Math.min(buyQty, sellQty)
  const isDefinedRisk = !hasUnhedgedShort && (sellQty === 0 || maxStrikeWidth > 0)
  const hasPremiums = normalized.every((l) => Number.isFinite(l.premium) && l.premium > 0)

  let maxLoss = null
  let marginEstimate = null
  if (!hasPremiums) {
    maxLoss = null
    marginEstimate = null
  } else if (sellQty === 0) {
    // Pure long debit
    maxLoss = Math.abs(netCashflow)
    marginEstimate = Math.abs(netCashflow)
  } else if (isDefinedRisk) {
    const worstSpreadPayoff = maxStrikeWidth * matchedQty
    maxLoss = Math.max(0, worstSpreadPayoff - netCashflow)
    marginEstimate = Math.max(Math.abs(netCashflow), maxLoss)
  }

  const touchesJan2027Revision = normalized.some((l) => Boolean(JAN_2027_LOT_REVISIONS[l.symBase]))

  return {
    legs: normalized,
    buyQty,
    sellQty,
    buyLots,
    sellLots,
    netCashflow: hasPremiums ? netCashflow : null,
    isDefinedRisk,
    maxLoss,
    marginEstimate,
    legImbalanced,
    lotMismatch,
    lotMismatchPairs,
    touchesJan2027Revision,
  }
}

export default function SpreadRiskPreview({ legs, underlying, expiry }) {
  const risk = useMemo(
    () => evaluateSpreadRiskPreview(legs, underlying, expiry),
    [legs, underlying, expiry]
  )
  if (!risk) return null

  return (
    <div
      className="rounded-xl border p-2.5 space-y-1.5 text-[11px] font-mono"
      style={{
        background: 'var(--surface-inset)',
        borderColor: risk.lotMismatch || risk.legImbalanced ? 'rgba(245,158,11,0.55)' : 'var(--border-hairline)',
      }}
      data-testid="spread-risk-preview"
    >
      <div className="flex items-center justify-between">
        <span className="font-bold flex items-center gap-1" style={{ color: 'var(--color-text)' }}>
          <ShieldCheck className="w-3.5 h-3.5" style={{ color: risk.isDefinedRisk ? 'var(--tone-profit)' : 'var(--tone-warn)' }} />
          <span>Spread Pre-Trade Risk Preview ({risk.legs.length} Legs)</span>
        </span>
        <span
          className="text-[10px] px-1.5 py-0.5 rounded font-bold border"
          style={{
            color: risk.isDefinedRisk ? 'var(--tone-profit)' : 'var(--tone-loss)',
            borderColor: risk.isDefinedRisk ? 'rgba(16,185,129,0.35)' : 'rgba(244,63,94,0.45)',
          }}
        >
          {risk.isDefinedRisk ? 'DEFINED RISK' : 'UNHEDGED / CHECK'}
        </span>
      </div>

      <div className="grid grid-cols-3 gap-2 text-[10px]">
        <div>
          <span className="block" style={{ color: 'var(--color-muted)' }}>Max Loss (Est.)</span>
          <span className="font-bold tabular-nums" style={{ color: risk.maxLoss != null ? 'var(--tone-loss)' : 'var(--tone-warn)' }}>
            {risk.maxLoss != null ? `₹${Math.round(risk.maxLoss).toLocaleString('en-IN')}` : 'UNBOUNDED / N/A'}
          </span>
        </div>
        <div>
          <span className="block" style={{ color: 'var(--color-muted)' }}>Margin Impact (Est.)</span>
          <span className="font-bold tabular-nums" style={{ color: 'var(--color-text)' }}>
            {risk.marginEstimate != null ? `₹${Math.round(risk.marginEstimate).toLocaleString('en-IN')}` : 'UNAVAILABLE'}
          </span>
        </div>
        <div>
          <span className="block" style={{ color: 'var(--color-muted)' }}>Net Cashflow</span>
          <span
            className="font-bold tabular-nums"
            style={{
              color:
                risk.netCashflow == null
                  ? 'var(--color-muted)'
                  : risk.netCashflow >= 0
                    ? 'var(--tone-profit)'
                    : 'var(--tone-warn)',
            }}
          >
            {risk.netCashflow == null
              ? '—'
              : `${risk.netCashflow >= 0 ? 'CR ' : 'DR '}₹${Math.round(Math.abs(risk.netCashflow)).toLocaleString('en-IN')}`}
          </span>
        </div>
      </div>

      {risk.lotMismatch && (
        <div
          className="flex items-start gap-1.5 rounded border p-2 text-[10px] leading-snug"
          style={{
            background: 'rgba(244,63,94,0.12)',
            borderColor: 'rgba(244,63,94,0.45)',
            color: 'var(--tone-loss)',
          }}
          data-testid="lot-mismatch-warning"
        >
          <AlertTriangle className="w-3.5 h-3.5 flex-shrink-0 mt-0.5" />
          <span>
            <strong>Dec 2026 vs Jan 2027 Lot-Size Mismatch:</strong> Legs mix differing lot sizes [
            {risk.lotMismatchPairs.join(' vs ')}]. Calendar/diagonal legs will NOT net evenly — verify quantities before routing.
          </span>
        </div>
      )}

      {risk.legImbalanced && (
        <div
          className="flex items-start gap-1.5 rounded border p-2 text-[10px] leading-snug"
          style={{
            background: 'rgba(245,158,11,0.12)',
            borderColor: 'rgba(245,158,11,0.45)',
            color: 'var(--tone-warn)',
          }}
          data-testid="leg-imbalance-warning"
        >
          <AlertTriangle className="w-3.5 h-3.5 flex-shrink-0 mt-0.5" />
          <span>
            <strong>Leg Imbalance:</strong> Buy Qty ({risk.buyQty}) ≠ Sell Qty ({risk.sellQty}). Unmatched residual exposure remains open.
          </span>
        </div>
      )}
    </div>
  )
}
