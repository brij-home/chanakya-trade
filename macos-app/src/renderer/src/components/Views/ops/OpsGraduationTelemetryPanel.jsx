import { useCallback, useEffect, useState } from 'react'
import { useChatStore, getBaseUrl } from '../../../store/chatStore'
import { createVisibilityInterval } from '../../../utils/visibilityPoll'

/**
 * OpsGraduationTelemetryPanel — Read-only Shadow-to-Live Graduation Scorecard
 * & RED Telemetry observer (`/api/system/graduation` + `/api/system/telemetry-red`).
 */
export default function OpsGraduationTelemetryPanel() {
  const port = useChatStore((s) => s.port)
  const [graduation, setGraduation] = useState(null)
  const [telemetry, setTelemetry] = useState(null)
  const [loading, setLoading] = useState(false)
  const [fetchError, setFetchError] = useState(null)

  const fetchSnapshot = useCallback(async () => {
    if (!port) return
    try {
      setLoading(true)
      const [gRes, rRes] = await Promise.all([
        fetch(`${getBaseUrl(port)}/api/system/graduation?min_shadow_trades=30`, {
          signal: AbortSignal.timeout(8000),
        }),
        fetch(`${getBaseUrl(port)}/api/system/telemetry-red?window_seconds=900`, {
          signal: AbortSignal.timeout(8000),
        }),
      ])
      if (!gRes.ok || !rRes.ok) {
        setFetchError(`Telemetry HTTP ${gRes.status}/${rRes.status}`)
        return
      }
      const [gJson, rJson] = await Promise.all([gRes.json(), rRes.json()])
      setGraduation(gJson)
      setTelemetry(rJson)
      setFetchError(null)
    } catch (err) {
      setFetchError(err?.name === 'TimeoutError' ? 'Telemetry timed out' : 'Telemetry unreachable')
    } finally {
      setLoading(false)
    }
  }, [port])

  useEffect(() => {
    fetchSnapshot()
    return createVisibilityInterval(fetchSnapshot, 10000)
  }, [fetchSnapshot])

  const checks = Array.isArray(graduation?.checks) ? graduation.checks : []
  const tcoCheck = checks.find((c) => c.check_id === 'execution_tco_slippage_parity')
  const sebiCheck = checks.find((c) => c.check_id === 'sebi_algo_static_ip_2fa_preflight')
  const alphaCheck = checks.find((c) => c.check_id === 'alpha_purged_oos_validation')

  const tcoDetails = tcoCheck?.details || {}
  const tradeCount = Number(tcoDetails.trade_count ?? 0)
  const requiredTrades = Math.max(1, Number(tcoDetails.required_trades ?? 30))
  const progressPct = Math.min(100, Math.round((tradeCount / requiredTrades) * 100))

  const mem = telemetry?.memory_pressure || {}
  const rssMb = Math.round(Number(mem.process_rss_mb ?? mem.rss_mb ?? 0))
  const sysRamPct = Number(mem.system_ram_pct ?? mem.system_used_pct ?? mem.used_ram_pct ?? 0)
  const memWarning = Boolean(mem.high_pressure_warning ?? mem.pressure_warning) || sysRamPct >= 80

  const queuesObj = telemetry?.red?.queues || {}
  const queueEntries = Object.entries(queuesObj)
  const queueAlerts = Array.isArray(telemetry?.red?.queue_age_alerts)
    ? telemetry.red.queue_age_alerts
    : []

  const sebiChecksList = Array.isArray(sebiCheck?.details?.checks) ? sebiCheck.details.checks : []
  const staticIpItem = sebiChecksList.find((item) =>
    String(item?.name || '')
      .toLowerCase()
      .includes('static ip')
  )

  return (
    <div data-testid="ops-graduation-panel" className="space-y-3 text-xs font-mono">
      <div className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-xl border border-border bg-panel">
        <div>
          <h3 className="text-sm font-bold text-text">
            Phase 6 Graduation Scorecard & RED Telemetry
          </h3>
          <p className="text-[11px] text-muted">
            Read-only live burn-in progress ({tradeCount} / {requiredTrades} shadow trades) — zero
            auto-arming mutations.
          </p>
        </div>
        <button
          type="button"
          onClick={fetchSnapshot}
          disabled={loading}
          className="px-2.5 py-1 rounded border border-border bg-elevated text-text hover:border-gold cursor-pointer"
        >
          {loading ? 'Refreshing...' : 'Refresh'}
        </button>
      </div>

      {fetchError && (
        <div className="p-2 rounded border border-rose/40 bg-rose/10 text-rose text-[11px]">
          {fetchError}
        </div>
      )}

      {/* Top 4 institutional summary tiles */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-2">
        <div className="p-2.5 rounded-xl border border-border bg-elevated space-y-1.5">
          <div className="flex justify-between text-[10px] text-muted uppercase">
            <span>Shadow TCO Progress</span>
            <span
              data-testid="grad-tco-progress"
              className={tradeCount >= requiredTrades ? 'text-emerald font-bold' : 'text-amber-400 font-bold'}
            >
              {tradeCount} / {requiredTrades}
            </span>
          </div>
          <div className="w-full h-2 rounded bg-panel overflow-hidden border border-border/50">
            <div
              className="h-full bg-emerald-500 transition-all"
              style={{ width: `${progressPct}%` }}
            />
          </div>
          <div className="text-[10px] text-muted tabular-nums">
            Slippage {Number(tcoDetails.avg_slippage_bps ?? 0).toFixed(1)} bps • TCO{' '}
            {Number(tcoDetails.avg_total_tco_bps ?? 0).toFixed(1)} bps
          </div>
          <div
            data-testid="grad-tco-scope"
            className="text-[10px] text-muted/90 tabular-nums truncate"
            title="Live burn-in strictly tracks GG4_INDEX (S1-S4) PAPER/SHADOW fills; REPLAY and LEGACY_NON_GG4 rows are excluded from graduation."
          >
            {tcoDetails.sleeve_scope || 'GG4_INDEX'} PAPER • Shadow{' '}
            {tcoDetails.auto_paper_shadow_enabled ? 'ON' : 'OFF'} • Open{' '}
            {Number(tcoDetails.open_shadow_positions ?? 0)} • Excl:{' '}
            {Number(tcoDetails.replay_gg4_trade_count ?? 0)} Replay /{' '}
            {Number(tcoDetails.legacy_non_gg4_trade_count ?? 0) +
              Number(tcoDetails.non_gg4_paper_trade_count ?? 0)}{' '}
            Non-GG4
          </div>
          {tcoDetails.compute_env_mismatch && (
            <div data-testid="grad-tco-mismatch" className="text-[10px] text-rose font-bold">
              Compute/Control env mismatch — restart worker
            </div>
          )}
          {Number(tcoDetails.gg4_trace_summary?.total_skips ?? 0) > 0 && (
            <div
              data-testid="grad-tco-gg4-skips"
              className="text-[10px] text-amber-400/90 tabular-nums truncate"
              title={(tcoDetails.gg4_trace_summary?.top_reasons || [])
                .map((r) => `${r.sleeve} ${r.underlying}: ${r.reason} (${r.count})`)
                .join(' | ')}
            >
              Today GG4 Skips ({tcoDetails.gg4_trace_summary.total_skips}):{' '}
              {(tcoDetails.gg4_trace_summary?.top_reasons || [])
                .slice(0, 2)
                .map((r) => `${r.sleeve.split('_')[0]} ${r.underlying} ${r.reason} (${r.count})`)
                .join(' • ')}
            </div>
          )}
        </div>

        <div className="p-2.5 rounded-xl border border-border bg-elevated space-y-1">
          <div className="flex justify-between text-[10px] text-muted uppercase">
            <span>Host RAM Pressure</span>
            <span
              data-testid="telemetry-ram-status"
              className={memWarning ? 'text-rose font-bold' : 'text-emerald font-bold'}
            >
              {memWarning ? 'HIGH (>80%)' : 'NOMINAL'}
            </span>
          </div>
          <div className="text-sm font-bold text-text tabular-nums">{rssMb} MB RSS</div>
          <div className="text-[10px] text-muted tabular-nums">
            System RAM Used: {sysRamPct.toFixed(1)}%
          </div>
        </div>

        <div className="p-2.5 rounded-xl border border-border bg-elevated space-y-1">
          <div className="flex justify-between text-[10px] text-muted uppercase">
            <span>SEBI Static IP Preflight</span>
            <span
              data-testid="grad-static-ip-badge"
              className={sebiCheck?.passed ? 'text-emerald font-bold' : 'text-amber-400 font-bold'}
            >
              {staticIpItem?.status || (sebiCheck?.passed ? 'PASS' : 'PENDING')}
            </span>
          </div>
          <div className="text-[11px] text-text truncate">
            {staticIpItem?.message || sebiCheck?.summary || 'Checking SEBI preflight...'}
          </div>
          <div className="text-[10px] text-muted">
            Zero-Futures: {graduation?.zero_futures_policy_active ? 'ON' : 'RELAXED'}
          </div>
        </div>

        <div className="p-2.5 rounded-xl border border-border bg-elevated space-y-1">
          <div className="flex justify-between text-[10px] text-muted uppercase">
            <span>Alpha OOS Brier</span>
            <span className={alphaCheck?.passed ? 'text-emerald font-bold' : 'text-muted font-bold'}>
              {alphaCheck?.details?.status || 'UNCALIBRATED'}
            </span>
          </div>
          <div className="text-sm font-bold text-text tabular-nums">
            {alphaCheck?.details?.brier_score != null
              ? `${Number(alphaCheck.details.brier_score).toFixed(4)}`
              : '—'}
          </div>
          <div className="text-[10px] text-muted tabular-nums">
            Folds: {alphaCheck?.details?.fold_count ?? 0} • Samples:{' '}
            {alphaCheck?.details?.sample_count ?? 0}
          </div>
        </div>
      </div>

      {/* RED Queue Depth & Age table */}
      <div className="p-2.5 rounded-xl border border-border bg-elevated space-y-2">
        <div className="flex items-center justify-between">
          <span className="font-bold text-text uppercase text-[11px]">
            RED Queue Depth & Age Telemetry ({queueEntries.length} queues)
          </span>
          <span
            data-testid="telemetry-queue-alerts"
            className={queueAlerts.length === 0 ? 'text-emerald text-[10px]' : 'text-rose text-[10px]'}
          >
            {queueAlerts.length === 0 ? '0 Saturation Alerts' : `${queueAlerts.length} Alert(s)`}
          </span>
        </div>
        {queueEntries.length === 0 ? (
          <div className="text-[11px] text-muted">NO_SAMPLES — waiting for stream traffic.</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-[11px] tabular-nums">
              <thead>
                <tr className="border-b border-border text-muted">
                  <th className="py-1 px-2">Queue</th>
                  <th className="py-1 px-2">Depth / Cap</th>
                  <th className="py-1 px-2">Oldest Age (ms)</th>
                  <th className="py-1 px-2">Warn / Max (ms)</th>
                  <th className="py-1 px-2">Status / Samples</th>
                </tr>
              </thead>
              <tbody>
                {queueEntries.map(([qName, qStats]) => {
                  const depth = qStats.depth ?? qStats.latest_depth ?? 0
                  const cap = qStats.capacity ?? 0
                  const ageMs = Number(qStats.oldest_age_ms ?? qStats.latest_age_ms ?? 0)
                  const warnOrMax =
                    qStats.warn_age_ms != null
                      ? `Warn ${Number(qStats.warn_age_ms).toFixed(0)}`
                      : Number(qStats.max_age_ms ?? 0).toFixed(1)
                  const isBreach = Boolean(qStats.queue_age_breach)
                  const statusOrSamples =
                    qStats.queue_age_breach !== undefined
                      ? isBreach
                        ? 'BREACH'
                        : 'OK'
                      : (qStats.samples ?? 0)
                  return (
                    <tr key={qName} className="border-b border-border/40">
                      <td className="py-1 px-2 font-bold text-text">{qName}</td>
                      <td className="py-1 px-2">
                        {depth} / {cap}
                        {qStats.utilization_pct != null ? ` (${Number(qStats.utilization_pct).toFixed(1)}%)` : ''}
                      </td>
                      <td className={`py-1 px-2 ${isBreach ? 'text-rose font-bold' : ''}`}>
                        {ageMs.toFixed(1)}
                      </td>
                      <td className="py-1 px-2">{warnOrMax}</td>
                      <td className={`py-1 px-2 ${isBreach ? 'text-rose font-bold' : 'text-emerald'}`}>
                        {statusOrSamples}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* 6 Graduation Checks Checklist */}
      <div className="p-2.5 rounded-xl border border-border bg-elevated space-y-1.5">
        <div className="font-bold text-text uppercase text-[11px]">
          Graduation Readiness Gates ({checks.filter((c) => c.passed).length} / {checks.length} Passed)
        </div>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-1.5">
          {checks.map((chk) => (
            <div
              key={chk.check_id}
              data-testid={`grad-check-${chk.check_id}`}
              className="p-2 rounded border border-border bg-panel flex items-start justify-between gap-2"
            >
              <div className="min-w-0">
                <div className="font-bold text-text truncate">{chk.check_id}</div>
                <div className="text-[10px] text-muted">{chk.summary}</div>
              </div>
              <span
                className={`shrink-0 px-1.5 py-0.5 rounded text-[10px] font-bold ${
                  chk.passed
                    ? 'bg-emerald-500/20 text-emerald-400'
                    : 'bg-rose-500/20 text-rose-400'
                }`}
              >
                {chk.passed ? 'PASS' : 'FAIL'}
              </span>
            </div>
          ))}
        </div>
      </div>
    </div>
  )
}
