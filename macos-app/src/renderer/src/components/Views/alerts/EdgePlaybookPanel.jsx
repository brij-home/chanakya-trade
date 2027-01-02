import React, { useCallback, useEffect, useState } from 'react'
import { resolveSidecarBaseUrl } from '../../../hooks/useAPI'
import AlphaEdgeCard from './AlphaEdgeCard'

function fmtR(val) {
  if (val == null || Number.isNaN(Number(val))) return '—'
  const n = Number(val)
  return `${n >= 0 ? '+' : ''}${n.toFixed(3)}R`
}

function fmtNum(val, dec = 1, suffix = '') {
  if (val == null || Number.isNaN(Number(val))) return '—'
  return `${Number(val).toFixed(dec)}${suffix}`
}

export default function EdgePlaybookPanel() {
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)

  const loadPlaybook = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const base = resolveSidecarBaseUrl()
      const opts = window.__CHANAKYA_TRADE_WEB__ ? { credentials: 'include' } : {}
      const res = await fetch(`${base}/api/v1/analytics/edge-playbook`, opts)
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const json = await res.json()
      setData(json?.data || null)
    } catch (err) {
      setError(err?.message || 'Failed to load Edge Playbook')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadPlaybook()
  }, [loadPlaybook])

  if (loading && !data) {
    return (
      <div className="p-6 rounded-2xl border border-border bg-panel text-xs text-muted font-mono">
        Loading empirical Edge Playbook…
      </div>
    )
  }

  if (error && !data) {
    return (
      <div className="p-4 rounded-2xl border border-rose-500/40 bg-rose-500/10 text-xs text-rose-300 flex items-center justify-between">
        <span>Edge Playbook unavailable: {error}</span>
        <button
          onClick={loadPlaybook}
          className="px-2.5 py-1 rounded-lg border border-rose-500/40 hover:bg-rose-500/20 font-bold"
        >
          Retry
        </button>
      </div>
    )
  }

  if (!data) return null

  const core = data.tiers?.CORE_EDGE || []
  const probation = data.tiers?.PROBATION || []
  const quarantined = data.tiers?.SHADOW_QUARANTINE || []
  const revFlags = data.reverse_payoff_flags || []
  const tco = data.execution_tco_audit || {}
  const audit = data.window_and_episode_audit || {}
  const blockers = data.live_readiness_blockers || []
  const rules = data.operating_rules || []
  const cohort = Number(tco.cohort_shadow_trades_gg4 ?? tco.shadow_trades_gg4 ?? 0)
  const target = Number(tco.shadow_parity_target ?? 30)
  const cohortPct = Math.min(100, Math.round((cohort / Math.max(1, target)) * 100))

  return (
    <div className="space-y-3 text-text">
      {/* Header Status Strip */}
      <div className="p-3.5 rounded-2xl border border-border bg-panel flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <h2 className="text-sm font-black tracking-tight">Empirical Edge Playbook</h2>
            <span
              className={`text-[10px] font-black font-mono px-2 py-0.5 rounded border ${
                data.midday_shield_active
                  ? 'bg-amber-500/20 text-amber-300 border-amber-500/40'
                  : 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35'
              }`}
            >
              {data.midday_shield_active
                ? `MIDDAY SHIELD ACTIVE (${data.midday_shield_window})`
                : `OUTSIDE MIDDAY LULL (${data.midday_shield_window})`}
            </span>
            <span className="text-[10px] font-mono text-muted">
              as of {data.as_of || '—'}
            </span>
          </div>
          <p className="text-[11px] text-muted">{data.disclaimer}</p>
        </div>

        <button
          onClick={loadPlaybook}
          disabled={loading}
          className="px-3 py-1.5 rounded-lg bg-elevated border border-border text-xs font-bold hover:border-gold/60 transition-colors disabled:opacity-50"
        >
          {loading ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>

      {/* 3-Column Detector Governance Tiers */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
        {/* Tier 1: CORE_EDGE */}
        <section className="p-3 rounded-2xl border border-emerald-500/30 bg-emerald-500/5 space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-black uppercase tracking-wider text-emerald-300">
              Tier 1 · CORE_EDGE
            </span>
            <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-200">
              1.0× Half-Kelly · {core.length}
            </span>
          </div>
          {core.length === 0 ? (
            <p className="text-[11px] text-muted font-mono">No positive-EV detectors calibrated.</p>
          ) : (
            <div className="space-y-1.5">
              {core.map((d) => (
                <div
                  key={d.detector}
                  className="p-2 rounded-lg bg-panel/80 border border-emerald-500/25 flex items-center justify-between gap-2"
                >
                  <div className="min-w-0">
                    <div className="text-[11px] font-bold font-mono truncate">{d.detector}</div>
                    <div className="text-[10px] text-muted font-mono tabular-nums">
                      n={d.oos_trades} · WR {fmtNum(d.oos_win_rate_pct, 1, '%')} · DSR {fmtNum(d.deflated_sharpe_z, 2)}
                    </div>
                  </div>
                  <span className="text-xs font-black font-mono tabular-nums text-emerald-300 whitespace-nowrap">
                    {fmtR(d.oos_expectancy_r)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </section>

        {/* Tier 2: PROBATION */}
        <section className="p-3 rounded-2xl border border-amber-500/30 bg-amber-500/5 space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-black uppercase tracking-wider text-amber-300">
              Tier 2 · PROBATION
            </span>
            <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-200">
              ~0.3–0.5× Spread · {probation.length}
            </span>
          </div>
          <div className="space-y-1 max-h-56 overflow-y-auto pr-1">
            {probation.map((d) => (
              <div
                key={d.detector}
                className="px-2 py-1.5 rounded-lg bg-panel/80 border border-amber-500/20 flex items-center justify-between gap-2 text-[11px] font-mono"
              >
                <span className="truncate">{d.detector}</span>
                <span className="tabular-nums text-amber-300 whitespace-nowrap">
                  {fmtR(d.oos_expectancy_r)} · {d.size_multiplier}×
                </span>
              </div>
            ))}
          </div>
        </section>

        {/* Tier 3: SHADOW_QUARANTINE */}
        <section className="p-3 rounded-2xl border border-rose-500/30 bg-rose-500/5 space-y-2">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-black uppercase tracking-wider text-rose-300">
              Tier 3 · SHADOW_QUARANTINE
            </span>
            <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-rose-500/20 text-rose-200">
              0× Research Only · {quarantined.length}
            </span>
          </div>
          <div className="space-y-1 max-h-56 overflow-y-auto pr-1">
            {quarantined.map((d) => (
              <div
                key={d.detector}
                className="px-2 py-1.5 rounded-lg bg-panel/80 border border-rose-500/20 flex items-center justify-between gap-2 text-[11px] font-mono"
              >
                <span className="truncate text-rose-200/90">{d.detector}</span>
                <span className="tabular-nums text-rose-300 whitespace-nowrap">
                  {fmtR(d.oos_expectancy_r)} (n={d.oos_trades})
                </span>
              </div>
            ))}
          </div>
        </section>
      </div>

      {/* Execution Cost, Reverse-Payoff & Graduation Row */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <section className="p-3.5 rounded-2xl border border-border bg-panel space-y-2.5">
          <h3 className="text-xs font-black uppercase tracking-wider text-muted">
            Slippage Tax &amp; Graduation Cohort
          </h3>
          <div className="space-y-1.5">
            <div className="flex items-center justify-between text-[11px] font-mono tabular-nums">
              <span>GG4 Shadow Cohort Progress</span>
              <span className="font-bold">
                {cohort}/{target} ({cohortPct}%)
              </span>
            </div>
            <div className="h-2 rounded-full bg-elevated overflow-hidden border border-border/60">
              <div
                className="h-full bg-gold transition-all"
                style={{ width: `${cohortPct}%` }}
              />
            </div>
            <div className="text-[10px] text-muted font-mono tabular-nums">
              Historical oms.db GG4 rows: {tco.historical_tco_rows_gg4 ?? '—'} · MFE blind spot:{' '}
              {fmtNum(audit.mfe_blindspot_pct, 1, '%')}
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2 text-[11px] font-mono tabular-nums pt-1">
            <div className="p-2 rounded-lg bg-rose-500/10 border border-rose-500/30">
              <div className="text-[10px] text-rose-300">
                Penny Options (&lt; ₹{tco.penny_option_min_premium ?? 25})
              </div>
              <div className="text-sm font-black text-rose-200">
                {fmtNum(tco.penny_option_avg_slippage_bps, 2, ' bps')}
              </div>
              <div className="text-[10px] text-muted">
                {tco.penny_option_fills_count ?? 0} fills in last 200
              </div>
            </div>
            <div className="p-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30">
              <div className="text-[10px] text-emerald-300">
                Liquid Options (≥ ₹{tco.penny_option_min_premium ?? 25})
              </div>
              <div className="text-sm font-black text-emerald-200">
                {fmtNum(tco.liquid_option_avg_slippage_bps, 2, ' bps')}
              </div>
              <div className="text-[10px] text-muted">
                Avg Total TCO: {fmtNum(tco.avg_total_tco_bps, 1, ' bps')}
              </div>
            </div>
          </div>
        </section>

        <section className="p-3.5 rounded-2xl border border-border bg-panel space-y-2.5">
          <h3 className="text-xs font-black uppercase tracking-wider text-muted">
            Reverse-Payoff Warnings ({revFlags.length})
          </h3>
          {revFlags.length === 0 ? (
            <p className="text-[11px] text-emerald-300 font-mono">
              No high-WR reverse-payoff detectors flagged.
            </p>
          ) : (
            <div className="space-y-1.5">
              {revFlags.map((f) => (
                <div
                  key={f.detector}
                  className="p-2 rounded-lg bg-amber-500/10 border border-amber-500/30 space-y-0.5"
                >
                  <div className="flex items-center justify-between text-[11px] font-mono font-bold tabular-nums">
                    <span className="text-amber-200">{f.detector}</span>
                    <span className="text-amber-300">
                      WR {fmtNum(f.win_rate_pct, 1, '%')} · PF {fmtNum(f.profit_factor, 2)} · avgW{' '}
                      {fmtNum(f.avg_win_r, 2, 'R')} / avgL {fmtNum(f.avg_loss_r, 2, 'R')}
                    </span>
                  </div>
                  <p className="text-[10px] text-muted leading-snug">{f.diagnosis}</p>
                </div>
              ))}
            </div>
          )}
        </section>
      </div>

      {/* Blockers & Daily Operating Rules */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
        <section className="p-3.5 rounded-2xl border border-border bg-panel space-y-2">
          <h3 className="text-xs font-black uppercase tracking-wider text-rose-300">
            PAPER → LIVE Readiness Blockers
          </h3>
          <ul className="space-y-1 text-[11px] text-muted list-disc pl-4">
            {blockers.map((b, i) => (
              <li key={i}>{b}</li>
            ))}
          </ul>
        </section>

        <section className="p-3.5 rounded-2xl border border-border bg-panel space-y-2">
          <h3 className="text-xs font-black uppercase tracking-wider text-gold">
            Daily Operating Rules
          </h3>
          <ul className="space-y-1 text-[11px] text-text/90 list-disc pl-4">
            {rules.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        </section>
      </div>

      {/* Post-Close Causal Alpha Snapshots (Read-Only) */}
      <AlphaEdgeCard />
    </div>
  )
}
