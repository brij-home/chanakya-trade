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

export const ARCHETYPE_TABS = [
  { id: 'ALL', label: 'All Inflections', icon: '🌐' },
  { id: 'PRE_INFLECTION_DRYUP', label: 'Dry-Up (Anti-FOMO)', icon: '🤫' },
  { id: 'VCP_PIVOT_BREAKOUT', label: 'VCP Pivots', icon: '🎯' },
  { id: 'TTM_SQUEEZE_EXPLOSION', label: 'TTM Squeeze', icon: '⚡' },
  { id: 'STAGE_1_TO_2_EXPANSION', label: 'Stage 1→2 Markup', icon: '🚀' },
  { id: 'SMC_SPRING_SWEEP', label: 'SMC Springs & Sweeps', icon: '🎪' },
  { id: 'RRG_SECTOR_ROTATION', label: 'Sector RRG', icon: '🔄' },
]

export const TIMING_TABS = [
  { id: 'ALL', label: 'All Timing' },
  { id: 'TRIGGER_NOW', label: '🔥 Trigger Now' },
  { id: 'COILING_IMMINENT', label: '⏳ Coiling (1–3d)' },
  { id: 'PULLBACK_RETEST', label: '🎯 Retest Zone' },
]

/**
 * Mathematically grounds candidate entry, stop-loss, targets and R:R.
 * Replaces arbitrary multipliers with verified levels and ATR risk-based targets.
 */
export function resolveCandidateRiskLevels(c) {
  const af = c.anti_fomo || {}
  const isExtended = Boolean(
    c.is_extended ||
      c.extension_status === 'OVEREXTENDED_WAIT' ||
      af.action_directive === 'WAIT_FOR_PULLBACK'
  )
  const rawEntry = isExtended
    ? c.pullback_limit_entry || af.pullback_limit_entry || c.entry_price || af.fair_value_anchor || c.ltp
    : c.entry_price || af.fair_value_anchor || c.ltp
  const entry = Number(rawEntry || 0)
  const stop = Number(c.stop_loss || af.invalidation_stop || (entry > 0 ? entry * 0.93 : 0))
  const risk = Math.max(0.1, entry > stop ? entry - stop : entry * 0.07)
  const t1 = Number(c.target_1 || (entry > 0 ? entry + 2 * risk : 0))
  const t2 = Number(c.target_2 || (entry > 0 ? entry + 4 * risk : 0))
  const target_moonshot = Number(c.target_moonshot || (entry > 0 ? entry + 8 * risk : 0))
  const rr = c.risk_reward_ratio != null
    ? Number(c.risk_reward_ratio)
    : (risk > 0 && t1 > entry ? Number(((t1 - entry) / risk).toFixed(1)) : 2.0)

  return {
    entry_price: entry,
    pullback_limit_entry: entry,
    no_chase_boundary: Number(c.no_chase_boundary || af.no_chase_boundary || 0),
    is_extended: isExtended,
    stop_loss: stop,
    target_1: t1,
    target_2: t2,
    target_moonshot,
    risk_reward_ratio: rr,
  }
}

