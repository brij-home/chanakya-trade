export function AdaptiveStatusChip({ label, tone = 'muted' }) {
  const palette = {
    profit: { bg: 'rgba(16,185,129,0.15)', fg: 'var(--color-profit)' },
    loss: { bg: 'rgba(244,63,94,0.15)', fg: 'var(--color-loss)' },
    gold: { bg: 'rgba(245,158,11,0.15)', fg: 'var(--color-gold)' },
    indigo: { bg: 'rgba(99,102,241,0.15)', fg: 'var(--color-indigo)' },
    sky: { bg: 'rgba(14,165,233,0.15)', fg: 'var(--color-sky)' },
    muted: { bg: 'rgba(148,163,184,0.12)', fg: 'var(--color-muted)' },
  }
  const c = palette[tone] || palette.muted
  return (
    <span
      className="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold"
      style={{ background: c.bg, color: c.fg }}
    >
      {label}
    </span>
  )
}

export default function AdaptiveEdgeStrip({ regimeData, tournament, shadowAblation, calResearch }) {
  const gov = regimeData?.governor || null
  const posteriors = gov?.regime_posteriors || null
  const posteriorEntries = posteriors && typeof posteriors === 'object' ? Object.entries(posteriors) : []

  const payoffProfile = tournament?.profiles?.OPTIONS_PAYOFF_MATRIX || {}
  const byDetStruct = payoffProfile?.by_detector_and_structure || {}
  const structureAgg = {}
  for (const detMap of Object.values(byDetStruct)) {
    if (!detMap || typeof detMap !== 'object') continue
    for (const [stName, stats] of Object.entries(detMap)) {
      if (!stats || typeof stats !== 'object') continue
      const prev = structureAgg[stName]
      const tr = Number(stats.trades || 0)
      const exp = stats.net_expectancy_r
      if (!prev || tr > prev.trades || (tr === prev.trades && (exp ?? -99) > (prev.net_expectancy_r ?? -99))) {
        structureAgg[stName] = { structure: stName, trades: tr, net_expectancy_r: exp, win_rate_pct: stats.win_rate_pct }
      }
    }
  }
  const structRows = ['CREDIT_VERTICAL', 'IRON_CONDOR', 'DEBIT_VERTICAL', 'NAKED_LONG']
    .map((k) => structureAgg[k])
    .filter(Boolean)

  const supMap = shadowAblation?.suppressor_ablation || calResearch?.shadow_ablation_summary || {}
  const recs = Array.isArray(shadowAblation?.recommendations)
    ? shadowAblation.recommendations
    : Array.isArray(calResearch?.shadow_gate_recommendations)
      ? calResearch.shadow_gate_recommendations
      : []

  return (
    <div className="grid grid-cols-1 md:grid-cols-3 gap-2">
      {/* 1. Causal Regime Posteriors (GMM / Diagonal Gaussian) */}
      <div className="p-2.5 rounded-lg border border-border bg-panel space-y-1.5">
        <div className="flex items-center justify-between gap-1">
          <span className="text-[10px] font-mono uppercase text-muted">Causal Regime Posteriors</span>
          <AdaptiveStatusChip
            label={gov?.data_status === 'AVAILABLE' ? (gov?.regime || 'AVAILABLE') : 'UNAVAILABLE'}
            tone={gov?.data_status === 'AVAILABLE' ? 'sky' : 'muted'}
          />
        </div>
        {posteriorEntries.length === 0 ? (
          <div className="text-[11px] font-mono text-muted">
            Posteriors unavailable (awaiting fresh live VIX quote).
          </div>
        ) : (
          <div className="space-y-1">
            {posteriorEntries.map(([label, prob]) => {
              const pct = Math.round(Number(prob || 0) * 100)
              const toneColor =
                label === 'HIGH_VOL_SHOCK'
                  ? 'var(--color-loss)'
                  : label === 'PINNED_RANGE'
                    ? 'var(--color-indigo)'
                    : 'var(--color-profit)'
              return (
                <div key={label} className="space-y-0.5 text-[10px] font-mono tabular-nums">
                  <div className="flex items-center justify-between">
                    <span className="text-muted">{label}</span>
                    <span className="font-bold text-text">{pct}%</span>
                  </div>
                  <div className="h-1 rounded bg-surface overflow-hidden">
                    <div className="h-full rounded" style={{ width: `${Math.min(100, pct)}%`, background: toneColor }} />
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </div>

      {/* 2. Multi-Payoff Option Chain Matrix Depth */}
      <div className="p-2.5 rounded-lg border border-border bg-panel space-y-1.5">
        <div className="flex items-center justify-between gap-1">
          <span className="text-[10px] font-mono uppercase text-muted">Option Payoff Matrix Depth</span>
          <AdaptiveStatusChip
            label={
              calResearch?.option_payoff_matrix_calibrated
                ? 'CALIBRATED (>=30)'
                : `DEPTH ${calResearch?.option_payoff_matrix_max_trades ?? 0}/30`
            }
            tone={calResearch?.option_payoff_matrix_calibrated ? 'profit' : 'indigo'}
          />
        </div>
        {structRows.length === 0 ? (
          <div className="text-[11px] font-mono text-muted">No archived chain replay matrix persisted yet.</div>
        ) : (
          <div className="space-y-1 text-[10px] font-mono tabular-nums">
            {structRows.map((row) => (
              <div key={row.structure} className="flex items-center justify-between gap-2">
                <span className="text-text">{row.structure}</span>
                <span className="text-muted">
                  {row.trades}T · {row.win_rate_pct ?? 'N/A'}% ·{' '}
                  <strong
                    style={{
                      color: (row.net_expectancy_r ?? 0) > 0 ? 'var(--color-profit)' : (row.net_expectancy_r ?? 0) < 0 ? 'var(--color-loss)' : 'var(--color-muted)',
                    }}
                  >
                    {row.net_expectancy_r ?? 'N/A'}R
                  </strong>
                </span>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* 3. Shadow Gate Counterfactual Ablation */}
      <div className="p-2.5 rounded-lg border border-border bg-panel space-y-1.5">
        <div className="flex items-center justify-between gap-1">
          <span className="text-[10px] font-mono uppercase text-muted">Shadow Counterfactual Ablation</span>
          <AdaptiveStatusChip
            label={`${shadowAblation?.total_candidates ?? 0} EPISODES`}
            tone={(shadowAblation?.total_candidates || 0) > 0 ? 'gold' : 'muted'}
          />
        </div>
        {Object.keys(supMap).length === 0 ? (
          <div className="text-[11px] font-mono text-muted">
            Awaiting live suppressed gate evaluations (`shadow_candidates.json`).
          </div>
        ) : (
          <div className="space-y-1 text-[10px] font-mono tabular-nums">
            {Object.entries(supMap).slice(0, 4).map(([gate, st]) => (
              <div key={gate} className="flex items-center justify-between gap-1">
                <span className="text-text truncate" title={gate}>{gate}</span>
                <span className="text-muted whitespace-nowrap">
                  {st.avoided_adverse_moves ?? 0}S/{st.missed_favorable_moves ?? 0}M ·{' '}
                  <strong style={{ color: (st.net_r_saved ?? 0) >= 0 ? 'var(--color-profit)' : 'var(--color-loss)' }}>
                    {(st.net_r_saved ?? 0) >= 0 ? `+${st.net_r_saved}` : st.net_r_saved}R
                  </strong>
                </span>
              </div>
            ))}
            {recs.length > 0 && (
              <div className="pt-0.5 text-[10px]" style={{ color: recs[0].action === 'RELAX_OR_MORPH_PAYOFF' ? 'var(--color-gold)' : 'var(--color-profit)' }}>
                {recs[0].gate}: {recs[0].action}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
