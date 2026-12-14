import { useState } from 'react'

/**
 * OpsGatewaysTab — Code Provenance, Data Providers, Dual Broker Gateways (Fyers Prime & Flattrade Pi),
 * Additional Adapters, and SLO Latency/Availability Matrix.
 */
export default function OpsGatewaysTab({
  data = {},
  loading = false,
  fallbackBrokers = {},
  actionInProgress = '',
  onSetBrokerRole,
  onResetBreaker,
  onProbeBreaker,
}) {
  const [showFlattradeWsModal, setShowFlattradeWsModal] = useState(false)

  const cb = data?.circuit_breaker || {}
  const rg = data?.rate_gate || {}
  const tbt = data?.tbt || {}
  const ws = data?.websocket || {}
  const brokers = (data?.brokers && Object.keys(data.brokers).length > 0)
    ? data.brokers
    : (fallbackBrokers || {})
  const flattrade = data?.flattrade || {}
  const flattradeWs = flattrade.websocket || {}
  const flattradeRg = flattrade.rate_gate || {}
  const slo = data?.slo_report || {}
  const providerHealth = data?.provider_health || {}
  const codeProv = data?.code_provenance || {}

  return (
    <div className="space-y-4 max-w-6xl mx-auto">
      {/* Runtime Provenance & Token Freshness Strip */}
      {(codeProv.git_commit || codeProv.is_stale_in_memory) && (
        <div
          className={`p-3 rounded-xl border flex flex-wrap items-center justify-between gap-2 text-xs font-mono ${
            codeProv.is_stale_in_memory
              ? 'border-gold/40 bg-gold/10'
              : 'border-border bg-panel'
          }`}
        >
          <div className="flex items-center gap-2 flex-wrap">
            <span className="font-bold text-text">Runtime Provenance:</span>
            {codeProv.git_commit && (
              <span className="px-1.5 py-0.5 rounded bg-elevated border border-border text-muted">
                commit {String(codeProv.git_commit).slice(0, 8)}
              </span>
            )}
            {codeProv.is_stale_in_memory ? (
              <span className="text-gold font-bold">
                ⚠️ {codeProv.stale_files_count || 0} file(s) changed on disk since boot — sidecar reload recommended
              </span>
            ) : (
              <span className="text-emerald font-bold">● In-memory bytecode matches disk</span>
            )}
          </div>
          {codeProv.uptime_seconds != null && (
            <span className="text-[11px] text-muted">
              Uptime: {Math.round(codeProv.uptime_seconds / 60)}m
            </span>
          )}
        </div>
      )}

      {/* Data Feeds & Provider Health */}
      <div className="p-4 rounded-xl border border-border bg-panel space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-muted">
            Data Providers &amp; Freshness Health
          </h3>
          <span
            className="px-2 py-0.5 rounded font-mono text-[10px] font-bold uppercase border"
            style={{
              background:
                providerHealth.overall_health === 'HEALTHY'
                  ? 'rgba(0,214,143,0.12)'
                  : providerHealth.overall_health === 'DEGRADED'
                    ? 'rgba(245,166,35,0.15)'
                    : 'rgba(255,79,123,0.2)',
              borderColor:
                providerHealth.overall_health === 'HEALTHY'
                  ? 'var(--color-emerald)'
                  : providerHealth.overall_health === 'DEGRADED'
                    ? 'var(--color-gold)'
                    : 'var(--color-rose)',
              color:
                providerHealth.overall_health === 'HEALTHY'
                  ? 'var(--color-emerald)'
                  : providerHealth.overall_health === 'DEGRADED'
                    ? 'var(--color-gold)'
                    : 'var(--color-rose)',
            }}
          >
            ● {providerHealth.overall_health || 'HEALTHY'}
          </span>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
          {Object.keys(providerHealth.providers || {}).length === 0 ? (
            <div className="col-span-3 p-4 rounded-xl border border-border bg-elevated/40 text-center text-xs font-mono text-muted">
              No active external provider calls recorded yet in current session. Primary broker initialized.
            </div>
          ) : (
            Object.entries(providerHealth.providers).map(([pName, pRec]) => {
              const isHealthy = pRec.health === 'HEALTHY'
              const isDegraded = pRec.health === 'DEGRADED'
              const statusColor = isHealthy
                ? 'var(--color-emerald)'
                : isDegraded
                  ? 'var(--color-gold)'
                  : 'var(--color-rose)'
              const statusBg = isHealthy
                ? 'rgba(0,214,143,0.15)'
                : isDegraded
                  ? 'rgba(245,166,35,0.15)'
                  : 'rgba(255,79,123,0.2)'
              return (
                <div
                  key={pName}
                  className="p-3 rounded-xl border border-border bg-elevated flex flex-col justify-between space-y-2"
                >
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold font-mono uppercase text-text">{pName}</span>
                    <span
                      className="px-2 py-0.5 rounded font-mono text-[10px] font-bold uppercase"
                      style={{ background: statusBg, color: statusColor }}
                    >
                      {pRec.health || 'HEALTHY'}
                    </span>
                  </div>
                  <div className="text-[11px] font-mono space-y-1 text-muted">
                    <div className="flex justify-between">
                      <span>Requests:</span>
                      <span className="text-text font-bold">{pRec.total_requests || 0}</span>
                    </div>
                    <div className="flex justify-between">
                      <span>Freshness Age:</span>
                      <span className="text-text">
                        {pRec.age_seconds != null ? `${Math.round(pRec.age_seconds)}s ago` : 'Active'}
                      </span>
                    </div>
                    <div className="flex justify-between">
                      <span>Errors / Stale:</span>
                      <span style={{ color: (pRec.error_count || 0) > 0 ? 'var(--color-rose)' : undefined }}>
                        {pRec.error_count || 0} errors • {pRec.stale_count || 0} stale
                      </span>
                    </div>
                    {!isHealthy && (
                      <div className="pt-1 text-[10px] font-bold" style={{ color: statusColor }}>
                        ⚠ Reason:{' '}
                        {(pRec.consecutive_errors || 0) > 0
                          ? `${pRec.consecutive_errors} consecutive error(s)`
                          : pRec.is_stale
                            ? `Feed stale (${Math.round(pRec.age_seconds || 0)}s since last update)`
                            : 'Freshness / transport degraded'}
                      </div>
                    )}
                  </div>
                </div>
              )
            })
          )}
        </div>
      </div>

      {/* Brokers Connectivity Matrix */}
      <div className="p-4 rounded-xl border border-border bg-panel space-y-4">
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-2">
          <div>
            <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-muted">
              Broker Integrations &amp; Session Status
            </h3>
            <p className="text-[11px] font-mono text-muted mt-0.5">
              Dual Gateway Ops Matrix: Fyers Prime (Primary L3 Data + Execution) &amp; Flattrade Pi (Secondary Hot Standby)
            </p>
          </div>
          <div className="flex items-center gap-1.5 flex-wrap">
            <span className="px-2 py-0.5 rounded text-[10px] font-mono font-bold bg-sapphire/15 text-sapphire border border-sapphire/30">
              GATEWAY 1: FYERS (PRIME)
            </span>
            <span className="px-2 py-0.5 rounded text-[10px] font-mono font-bold bg-gold/15 text-gold border border-gold/30">
              GATEWAY 2: FLATTRADE (STANDBY)
            </span>
          </div>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-3.5">
          {/* 1. Fyers Prime */}
          <div
            className="p-3.5 rounded-xl border border-sapphire/40 bg-elevated flex flex-col justify-between"
            style={{ background: 'linear-gradient(135deg, rgba(37,99,235,0.06) 0%, rgba(15,23,42,0.6) 100%)' }}
          >
            <div>
              <div className="flex items-start justify-between">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-bold font-mono uppercase text-text">Fyers Prime</span>
                    <span className="px-1.5 py-0.5 rounded text-[9px] font-mono font-bold bg-sapphire/20 text-sapphire border border-sapphire/40">
                      PRIMARY GATEWAY
                    </span>
                  </div>
                  <span className="text-[10px] font-mono text-muted block mt-0.5">
                    Institutional L3 Data Engine &amp; Primary Execution OMS
                  </span>
                </div>
                <span
                  className={`px-2 py-0.5 rounded font-mono text-[10px] font-bold ${
                    brokers.fyers?.authenticated
                      ? 'bg-emerald/15 text-emerald border border-emerald/30'
                      : brokers.fyers?.configured
                        ? 'bg-gold/15 text-gold border border-gold/30'
                        : 'bg-surface text-muted border border-border'
                  }`}
                >
                  {brokers.fyers?.authenticated
                    ? '● AUTHENTICATED'
                    : brokers.fyers?.configured
                      ? '○ CONFIGURED'
                      : loading
                        ? '○ SYNCING…'
                        : '✕ NOT CONFIGURED'}
                </span>
              </div>

              <div className="grid grid-cols-2 gap-2 my-3 text-xs font-mono">
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">Role Assignment</span>
                  <span className={`font-bold ${brokers.fyers?.authenticated ? 'text-sapphire' : 'text-muted'}`}>
                    {brokers.fyers?.role
                      ? brokers.fyers.role.toUpperCase()
                      : brokers.fyers?.authenticated
                        ? 'DATA & EXECUTION'
                        : 'UNASSIGNED'}
                  </span>
                </div>
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">REST Rate Gate</span>
                  <span className="font-bold text-emerald">
                    {rg.plan || 'PRIME'} •{' '}
                    {Math.round(rg.daily_budget_remaining != null ? rg.daily_budget_remaining / 1000 : 500)}k left
                  </span>
                </div>
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">WebSocket Streaming</span>
                  <span className="font-bold text-text">
                    {ws.total_subscribed || 0} / {ws.max_capacity || 5000} ({ws.utilization_pct || 0}%)
                  </span>
                </div>
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">50-Depth TBT Engine</span>
                  <span className="font-bold text-gold">{tbt.active_total || 0} / 15 slots</span>
                </div>
              </div>
            </div>

            <div className="pt-2 border-t border-border/40 space-y-2">
              <div className="flex items-center justify-between text-[10px] font-mono text-muted">
                <div className="flex items-center gap-1.5">
                  <span>
                    Circuit Breaker:{' '}
                    <strong
                      className={
                        cb.state === 'CLOSED'
                          ? 'text-emerald'
                          : cb.state === 'HALF_OPEN'
                            ? 'text-gold'
                            : 'text-rose'
                      }
                    >
                      {cb.state || 'CLOSED'}
                    </strong>
                  </span>
                  {cb.state && cb.state !== 'CLOSED' && (
                    <button
                      type="button"
                      onClick={cb.state === 'HALF_OPEN' ? onResetBreaker : onProbeBreaker}
                      disabled={actionInProgress === 'reset_cb' || actionInProgress === 'probe_cb'}
                      className="px-1.5 py-0.5 rounded text-[9px] font-mono bg-panel hover:bg-highlight border border-border text-gold cursor-pointer"
                    >
                      Reset
                    </button>
                  )}
                </div>
                <span className="text-[9px] px-1.5 py-0.5 rounded bg-panel text-muted border border-border">
                  Token Cutoff: 06:30 IST
                </span>
              </div>
              <div className="flex items-center justify-between text-[10px] font-mono">
                <span className="text-muted">Quick Promotion:</span>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    data-testid="btn-fyers-exec"
                    disabled={actionInProgress === 'role_fyers_execution'}
                    onClick={() => onSetBrokerRole?.('fyers', 'execution')}
                    className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel hover:bg-highlight border border-border text-muted hover:text-text cursor-pointer"
                  >
                    Prime Exec
                  </button>
                  <button
                    type="button"
                    data-testid="btn-fyers-data"
                    disabled={actionInProgress === 'role_fyers_data'}
                    onClick={() => onSetBrokerRole?.('fyers', 'data')}
                    className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel hover:bg-highlight border border-border text-muted hover:text-text cursor-pointer"
                  >
                    Prime Data
                  </button>
                  <button
                    type="button"
                    data-testid="btn-fyers-both"
                    disabled={actionInProgress === 'role_fyers_both'}
                    onClick={() => onSetBrokerRole?.('fyers', 'both')}
                    className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel hover:bg-highlight border border-sapphire/40 text-sapphire hover:text-text cursor-pointer"
                  >
                    Prime (Both)
                  </button>
                </div>
              </div>
            </div>
          </div>

          {/* 2. Flattrade */}
          <div
            className="p-3.5 rounded-xl border border-gold/40 bg-elevated flex flex-col justify-between"
            style={{ background: 'linear-gradient(135deg, rgba(245,166,35,0.06) 0%, rgba(15,23,42,0.6) 100%)' }}
          >
            <div>
              <div className="flex items-start justify-between">
                <div>
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-bold font-mono uppercase text-text">Flattrade (Pi)</span>
                    <span className="px-1.5 py-0.5 rounded text-[9px] font-mono font-bold bg-gold/20 text-gold border border-gold/40">
                      HOT STANDBY GATEWAY
                    </span>
                  </div>
                  <span className="text-[10px] font-mono text-muted block mt-0.5">
                    Zero-Brokerage Execution Engine &amp; Noren L2 Tick Fallback
                  </span>
                </div>
                <span
                  className={`px-2 py-0.5 rounded font-mono text-[10px] font-bold ${
                    flattrade.authenticated || brokers.flattrade?.authenticated
                      ? 'bg-emerald/15 text-emerald border border-emerald/30'
                      : flattrade.configured || brokers.flattrade?.configured
                        ? 'bg-gold/15 text-gold border border-gold/30'
                        : 'bg-surface text-muted border border-border'
                  }`}
                >
                  {flattrade.authenticated || brokers.flattrade?.authenticated
                    ? '● AUTHENTICATED'
                    : flattrade.configured || brokers.flattrade?.configured
                      ? '○ CONFIGURED'
                      : loading
                        ? '○ SYNCING…'
                        : '✕ NOT CONFIGURED'}
                </span>
              </div>

              <div className="grid grid-cols-2 gap-2 my-3 text-xs font-mono">
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">Role Assignment</span>
                  <span className="font-bold text-gold">
                    {flattrade.role ? flattrade.role.toUpperCase() : 'HOT STANDBY (FAILOVER)'}
                  </span>
                </div>
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">REST Rate Governor</span>
                  <span
                    className={`font-bold ${
                      flattradeRg.status === 'EXHAUSTED'
                        ? 'text-rose'
                        : flattradeRg.status === 'SATURATED' || flattradeRg.status === 'THROTTLED'
                          ? 'text-gold'
                          : 'text-emerald'
                    }`}
                  >
                    {flattradeRg.max_per_sec || 8} req/s • {flattradeRg.requests_last_min || 0} req/m ({flattradeRg.utilization_pct || 0}%)
                  </span>
                </div>
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">Streaming WebSocket</span>
                  <div className="flex items-center justify-between">
                    <span className="font-bold text-text flex items-center gap-1">
                      {flattradeWs.subscriptions_count || 0} tokens{' '}
                      {flattradeWs.connected ? 'Streaming' : 'Ready'}
                    </span>
                    <button
                      type="button"
                      onClick={() => setShowFlattradeWsModal(true)}
                      className="text-[9px] px-1.5 py-0.5 rounded bg-panel border border-border hover:border-gold/50 text-muted hover:text-gold cursor-pointer"
                    >
                      Inspect
                    </button>
                  </div>
                </div>
                <div className="p-2 rounded bg-surface/70 border border-border/40">
                  <span className="text-[10px] text-muted block">Client UCC &amp; Pricing</span>
                  <span className="font-bold text-text flex items-center justify-between">
                    <span>{flattrade.user_id || flattrade.account_id || '—'}</span>
                    <span className="text-emerald text-[10px] font-bold">₹0 Brokerage</span>
                  </span>
                </div>
              </div>
            </div>

            <div className="pt-2 border-t border-border/40 space-y-2">
              <div className="flex items-center justify-between text-[10px] font-mono text-muted">
                <span>
                  Rate Pacing: <strong className="text-emerald">ACTIVE (8 req/s)</strong>
                </span>
                <span className="text-[9px] px-1.5 py-0.5 rounded bg-panel text-muted border border-border">
                  Auto-Failover → Fyers
                </span>
              </div>
              <div className="flex items-center justify-between text-[10px] font-mono">
                <span className="text-muted">Quick Promotion:</span>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    disabled={actionInProgress === 'role_flattrade_execution'}
                    onClick={() => onSetBrokerRole?.('flattrade', 'execution')}
                    className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel hover:bg-highlight border border-border text-muted hover:text-text cursor-pointer"
                  >
                    Set Exec
                  </button>
                  <button
                    type="button"
                    disabled={actionInProgress === 'role_flattrade_data'}
                    onClick={() => onSetBrokerRole?.('flattrade', 'data')}
                    className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel hover:bg-highlight border border-border text-muted hover:text-text cursor-pointer"
                  >
                    Set Data
                  </button>
                  <button
                    type="button"
                    disabled={actionInProgress === 'role_flattrade_both'}
                    onClick={() => onSetBrokerRole?.('flattrade', 'both')}
                    className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel hover:bg-highlight border border-border text-gold hover:text-text cursor-pointer"
                  >
                    Set Both
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>

        {/* Other Adapters */}
        <div className="pt-2">
          <span className="text-[10px] font-mono uppercase text-muted tracking-wider block mb-2">
            Additional Supported Broker Adapters
          </span>
          <div className="grid grid-cols-2 md:grid-cols-4 gap-2.5">
            {Object.entries(brokers)
              .filter(([name]) => name !== 'fyers' && name !== 'flattrade')
              .map(([name, b]) => (
                <div
                  key={name}
                  className="p-2.5 rounded-lg border border-border/60 bg-surface/50 flex items-center justify-between"
                >
                  <div>
                    <span className="text-xs font-bold font-mono uppercase block text-text">
                      {name.replace('_', ' ')}
                    </span>
                    <span className="text-[9px] font-mono text-muted">Role: {b.role || 'Standby'}</span>
                  </div>
                  <span
                    className={`px-1.5 py-0.5 rounded font-mono text-[9px] font-bold ${
                      b.authenticated
                        ? 'bg-emerald/15 text-emerald'
                        : b.configured
                          ? 'bg-gold/15 text-gold'
                          : 'bg-panel text-muted'
                    }`}
                  >
                    {b.authenticated ? 'AUTH' : b.configured ? 'CONFIG' : 'IDLE'}
                  </span>
                </div>
              ))}
          </div>
        </div>
      </div>

      {/* SLO Table */}
      <div className="p-4 rounded-xl border border-border bg-panel space-y-3">
        <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-muted">
          Service Level Objectives (SLO) — Latency &amp; Availability
        </h3>
        <div className="overflow-x-auto">
          <table className="w-full text-xs font-mono text-left">
            <thead>
              <tr className="border-b border-border text-muted text-[10px] uppercase">
                <th className="py-2">Critical Journey</th>
                <th>Availability</th>
                <th>Target Avail</th>
                <th>p95 Latency</th>
                <th>p95 Target</th>
                <th>Budget Consumed</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border/40">
              {Object.keys(slo.journeys || {}).length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-6 text-center text-muted font-mono">
                    No journey latency measurements recorded in current session. All systems nominal.
                  </td>
                </tr>
              ) : (
                Object.values(slo.journeys).map((j, idx) => (
                  <tr key={j.journey_id || `slo-${idx}`} className="hover:bg-elevated/40">
                    <td className="py-2 font-bold text-text">{j.description || j.journey_id}</td>
                    <td className="text-emerald">{j.availability_pct}%</td>
                    <td className="text-muted">{j.slo_availability_target || '—'}%</td>
                    <td className="text-text">{j.p95_latency_ms ? `${Math.round(j.p95_latency_ms)} ms` : '—'}</td>
                    <td className="text-muted">{j.slo_p95_target_ms ? `${j.slo_p95_target_ms} ms` : '—'}</td>
                    <td className="text-muted">{j.error_budget_consumed_pct ?? 0}%</td>
                    <td>
                      <span
                        className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                          j.status === 'OK' ? 'bg-emerald/15 text-emerald' : 'bg-rose/20 text-rose'
                        }`}
                      >
                        {j.status}
                      </span>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Flattrade WS Inspector Modal */}
      {showFlattradeWsModal && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm p-4"
          onClick={() => setShowFlattradeWsModal(false)}
        >
          <div
            className="w-full max-w-xl bg-panel border border-border rounded-xl shadow-2xl p-5 space-y-4 max-h-[85vh] flex flex-col"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border pb-3">
              <div className="flex items-center gap-2">
                <span className="text-base font-bold font-mono text-gold">
                  ⚡ Flattrade (Pi Connect) Telemetry
                </span>
                <span className="px-2 py-0.5 rounded text-[10px] font-mono font-bold bg-gold/15 text-gold border border-gold/30">
                  HOT STANDBY
                </span>
              </div>
              <button
                type="button"
                onClick={() => setShowFlattradeWsModal(false)}
                className="text-muted hover:text-text text-lg cursor-pointer leading-none"
              >
                &times;
              </button>
            </div>

            <div className="space-y-3 overflow-y-auto flex-1 pr-1 font-mono text-xs">
              <div className="grid grid-cols-2 gap-2">
                <div className="p-2.5 rounded bg-surface border border-border/50">
                  <span className="text-[10px] text-muted block">Pacing &amp; Ceiling</span>
                  <span className="font-bold text-emerald">{flattradeRg.max_per_sec || 8} req/s cap</span>
                </div>
                <div className="p-2.5 rounded bg-surface border border-border/50">
                  <span className="text-[10px] text-muted block">Minute Velocity</span>
                  <span className="font-bold text-text">
                    {flattradeRg.requests_last_min || 0} req/m ({flattradeRg.utilization_pct || 0}%)
                  </span>
                </div>
                <div className="p-2.5 rounded bg-surface border border-border/50">
                  <span className="text-[10px] text-muted block">Connection</span>
                  <span className={`font-bold ${flattradeWs.connected ? 'text-emerald' : 'text-gold'}`}>
                    {flattradeWs.connected ? 'STREAMING (LIVE)' : 'READY (STANDBY)'}
                  </span>
                </div>
                <div className="p-2.5 rounded bg-surface border border-border/50">
                  <span className="text-[10px] text-muted block">Tokens / Drops</span>
                  <span className="font-bold text-text">
                    {flattradeWs.subscriptions_count || 0} / {flattradeWs.dropped_events || 0} drops
                  </span>
                </div>
              </div>

              <div className="p-2.5 rounded bg-surface border border-border/50 max-h-36 overflow-y-auto">
                {Array.isArray(flattradeWs.subscriptions) && flattradeWs.subscriptions.length > 0 ? (
                  <div className="flex flex-wrap gap-1.5">
                    {flattradeWs.subscriptions.map((sym, idx) => (
                      <span key={idx} className="px-2 py-0.5 rounded text-[10px] bg-panel border border-border text-text">
                        {sym}
                      </span>
                    ))}
                  </div>
                ) : (
                  <p className="text-[11px] text-muted italic">
                    No standalone direct subscriptions active. Flattrade is in hot standby failover mode.
                  </p>
                )}
              </div>
            </div>

            <div className="pt-2 border-t border-border flex justify-end">
              <button
                type="button"
                onClick={() => setShowFlattradeWsModal(false)}
                className="px-3 py-1.5 rounded-lg bg-elevated hover:bg-highlight text-text text-xs font-mono font-bold border border-border cursor-pointer"
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
