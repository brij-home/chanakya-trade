import { useState, useEffect, useCallback, useMemo, useRef } from 'react'
import { useChatStore, getBaseUrl } from '../../store/chatStore'
import { useToastStore } from '../../hooks/useToast'
import { createVisibilityInterval } from '../../utils/visibilityPoll'
import { normalizeStatusDiagnostics } from '../../utils/opsDiagnostics'
import { fetchJsonWithEtag } from '../../utils/etagFetch'
import OpsIncidentsTab from './ops/OpsIncidentsTab'
import OpsGatewaysTab from './ops/OpsGatewaysTab'
import OpsCapacityTab from './ops/OpsCapacityTab'
import OpsMaintenanceTab from './ops/OpsMaintenanceTab'
import OpsGraduationTelemetryPanel from './ops/OpsGraduationTelemetryPanel'
import QuantRadarPanel from './QuantRadarPanel'

/**
 * OpsDeckView — Streamlined Admin, SRE & Quant Qualification Control Center (^M).
 * Live trading screeners (Screener v3, L2 Depth Radar, 50-Depth TBT Flow, Armed Radar)
 * now live in the dedicated LiveRadarView (^L).
 */
export default function OpsDeckView() {
  const port = useChatStore((s) => s.port)
  const brokerStatuses = useChatStore((s) => s.brokerStatuses)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const addToast = useToastStore((s) => s.addToast)

  const [activeTab, setActiveTab] = useState('incidents')
  const [data, setData] = useState(null)
  const [dedicatedTbt, setDedicatedTbt] = useState(null)
  const [loading, setLoading] = useState(false)
  const [scopeFilter, setScopeFilter] = useState('TODAY')
  const [actionInProgress, setActionInProgress] = useState('')
  const [hubFetchError, setHubFetchError] = useState(null)
  const lastAppliedUrlRef = useRef(null)
  const [vitalsExpanded, setVitalsExpanded] = useState(() => {
    try {
      const saved = localStorage.getItem('chanakya_ops_vitals_expanded')
      return saved !== null ? JSON.parse(saved) : false
    } catch (_) {
      return false
    }
  })

  useEffect(() => {
    try {
      localStorage.setItem('chanakya_ops_vitals_expanded', JSON.stringify(vitalsExpanded))
    } catch (_) {}
  }, [vitalsExpanded])

  const fetchHubData = useCallback(async () => {
    if (!port) return
    try {
      setLoading(true)
      const sinceParam =
        scopeFilter === 'SESSION'
          ? '&since_boot=true'
          : scopeFilter === 'TODAY'
            ? '&since_today=true'
            : ''
      const url = `${getBaseUrl(port)}/api/system/health-hub?limit=150${sinceParam}`
      const res = await fetchJsonWithEtag(url, {
        signal: AbortSignal.timeout(20000),
      })
      if (res.ok) {
        if (!res.notModified || lastAppliedUrlRef.current !== url) {
          lastAppliedUrlRef.current = url
          setData(res.data)
        }
        setHubFetchError(null)
      } else {
        setHubFetchError(`Health telemetry unreachable (HTTP ${res.status})`)
      }
    } catch (err) {
      setHubFetchError(err?.name === 'TimeoutError' ? 'Health telemetry timed out (>10s)' : 'Health telemetry unreachable')
    } finally {
      setLoading(false)
    }
  }, [port, scopeFilter])

  const fetchTbtData = useCallback(async () => {
    if (!port) return
    try {
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-status`, {
        signal: AbortSignal.timeout(5000),
      })
      if (res.ok) {
        const json = await res.json()
        if (json?.data) setDedicatedTbt(json.data)
      }
    } catch (_) {}
  }, [port])

  useEffect(() => {
    fetchHubData()
    fetchTbtData()
    return createVisibilityInterval(() => {
      fetchHubData()
      fetchTbtData()
    }, 8000)
  }, [fetchHubData, fetchTbtData])

  const handleResetBreaker = async () => {
    try {
      setActionInProgress('reset_cb')
      const res = await fetch(`${getBaseUrl(port)}/api/maintenance/circuit-breaker/reset`, { method: 'POST' })
      if (res.ok) {
        addToast({ title: 'Circuit Breaker Reset', message: 'Fyers circuit breaker returned to CLOSED.', type: 'success' })
        fetchHubData()
      }
    } catch (e) {
      addToast({ title: 'Action Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleProbeBreaker = async () => {
    try {
      setActionInProgress('probe_cb')
      const res = await fetch(`${getBaseUrl(port)}/api/maintenance/circuit-breaker/probe`, { method: 'POST' })
      if (res.ok) {
        addToast({ title: 'Breaker in HALF_OPEN', message: 'Fyers circuit breaker opened for probe.', type: 'info' })
        fetchHubData()
      }
    } catch (e) {
      addToast({ title: 'Action Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleSetBrokerRole = async (broker, role) => {
    try {
      setActionInProgress(`role_${broker}_${role}`)
      const res = await fetch(`${getBaseUrl(port)}/api/broker/role`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ broker, role }),
      })
      if (res.ok) {
        addToast({
          title: 'Broker Role Updated',
          message: `${broker.toUpperCase()} assigned role: ${role.toUpperCase()}`,
          type: 'success',
        })
        fetchHubData()
        fetchTbtData()
      } else {
        const err = await res.json().catch(() => ({}))
        addToast({ title: 'Role Update Failed', message: err.detail || 'Could not update broker role', type: 'error' })
      }
    } catch (e) {
      addToast({ title: 'Role Update Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleClearIncidents = async () => {
    try {
      setActionInProgress('clear_incidents')
      const res = await fetch(`${getBaseUrl(port)}/api/maintenance/incidents/clear`, { method: 'POST' })
      if (res.ok) {
        addToast({ title: 'Incidents Cleared', message: 'All telemetry logs and incident records cleared.', type: 'info' })
        fetchHubData()
      }
    } catch (e) {
      addToast({ title: 'Clear Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handlePurgeStorage = async (vacuum = false) => {
    try {
      setActionInProgress('purge_storage')
      const res = await fetch(`${getBaseUrl(port)}/api/maintenance/purge`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          raw_tick_retention_days: 7,
          disk_cache_retention_days: 7,
          export_retention_days: 14,
          vacuum_databases: vacuum,
        }),
      })
      if (res.ok) {
        addToast({
          title: vacuum ? 'Storage Purged & Vacuumed' : 'Ephemeral Cache Purged',
          message: 'Preserved order ledger; cleared ephemeral ticks and cached states.',
          type: 'success',
        })
        fetchHubData()
      }
    } catch (e) {
      addToast({ title: 'Purge Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleTriggerEODSync = async () => {
    try {
      setActionInProgress('sync_eod')
      addToast({ title: 'EOD Sync Started', message: 'Synchronizing daily historical bars…', type: 'info' })
      const res = await fetch(`${getBaseUrl(port)}/api/maintenance/sync-eod`, { method: 'POST' })
      if (res.ok) {
        addToast({ title: 'EOD Sync Complete', message: 'Daily bars verified and SQLite WAL checkpointed.', type: 'success' })
        fetchHubData()
      }
    } catch (e) {
      addToast({ title: 'EOD Sync Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleTriggerFundamentalsSync = async () => {
    try {
      setActionInProgress('sync_fundamentals')
      addToast({ title: 'Fundamentals Sync Started', message: 'Synchronizing financials & forensic models…', type: 'info' })
      const res = await fetch(`${getBaseUrl(port)}/api/maintenance/sync-fundamentals?limit=50`, { method: 'POST' })
      if (res.ok) {
        const json = await res.json()
        addToast({
          title: 'Fundamentals Sync Complete',
          message: `Saved ${json.fundamentals_saved || 0} fundamentals and ${json.forensics_saved || 0} forensic audits.`,
          type: 'success',
        })
        fetchHubData()
      } else {
        const err = await res.json().catch(() => ({}))
        addToast({ title: 'Fundamentals Sync Failed', message: err.detail || 'Server error', type: 'error' })
      }
    } catch (e) {
      addToast({ title: 'Fundamentals Sync Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleReconcileSubscriptions = async () => {
    try {
      setActionInProgress('reconcile_ws')
      const res = await fetch(`${getBaseUrl(port)}/api/maintenance/reconcile-subscriptions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      const json = await res.json().catch(() => ({}))
      if (res.ok && json.status !== 'SKIPPED_BROKER_UNAVAILABLE') {
        addToast({
          title: 'WS Subscriptions Reconciled',
          message: `Pruned ${json.pruned_count || 0} unexposed legacy symbols; ${json.exposure_count || 0} active exposures preserved.`,
          type: 'success',
        })
        fetchHubData()
      } else {
        addToast({
          title: 'WS Reconciliation Skipped',
          message: json.reason || json.status || 'Could not verify broker exposures.',
          type: 'warning',
        })
      }
    } catch (e) {
      addToast({ title: 'WS Reconciliation Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const overall = hubFetchError && !data
    ? 'DEGRADED'
    : data?.overall_status || (loading ? 'SYNCING…' : 'NOMINAL')
  const statusDiagnostics = useMemo(
    () => normalizeStatusDiagnostics(data, hubFetchError),
    [data, hubFetchError]
  )
  const statusReasons = statusDiagnostics.map((d) => d.title)
  const cb = data?.circuit_breaker || {}
  const rg = data?.rate_gate || {}
  const fcaps = data?.fyers_capabilities || {}
  const wsArbiter = fcaps?.ws_arbiter || {}
  const tbt =
    dedicatedTbt && ((dedicatedTbt.slots && dedicatedTbt.slots.length > 0) || dedicatedTbt.active_total > 0)
      ? dedicatedTbt
      : data?.tbt || dedicatedTbt || {}
  const ws = data?.websocket || {}
  const flattrade = data?.flattrade || {}
  const flattradeWs = flattrade.websocket || {}
  const memory = data?.memory || {}
  const storage = data?.storage || {}

  const counts = useMemo(() => {
    if (data?.incident_counts) {
      return {
        P0: Number(data.incident_counts.P0 ?? 0),
        P1: Number(data.incident_counts.P1 ?? 0),
        P2: Number(data.incident_counts.P2 ?? 0),
        P3: Number(data.incident_counts.P3 ?? 0),
      }
    }
    const list = data?.incidents || []
    const derived = { P0: 0, P1: 0, P2: 0, P3: 0 }
    for (const inc of list) {
      const p = inc.priority || 'P2'
      if (derived[p] !== undefined) derived[p]++
    }
    return derived
  }, [data?.incident_counts, data?.incidents])

  const overallColor =
    overall === 'HEALTHY' || overall === 'NOMINAL'
      ? 'var(--color-emerald)'
      : overall === 'DEGRADED' || overall === 'SYNCING…'
        ? 'var(--color-gold)'
        : 'var(--color-rose)'

  return (
    <div className="flex flex-col flex-1 h-full min-h-0 bg-surface overflow-hidden font-ui">
      {/* ── Top Bar ─────────────────────────────────────────────────────── */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-2 border-b border-border bg-panel flex-shrink-0">
        <div className="flex items-center gap-2.5 flex-wrap">
          <span className="text-lg select-none">🛠️</span>
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-sm font-black font-ui tracking-wide text-text">
                OpsDeck &amp; System Health Terminal
              </h1>
                <span
                className="px-2 py-0.5 rounded font-mono text-[10px] font-bold tracking-wider uppercase border"
                title={statusReasons.length > 0 ? statusReasons.join(' • ') : overall}
                style={{
                  background:
                    overall === 'HEALTHY'
                      ? 'rgba(0,214,143,0.12)'
                      : overall === 'DEGRADED'
                        ? 'rgba(245,166,35,0.15)'
                        : 'rgba(255,79,123,0.2)',
                  borderColor: overallColor,
                  color: overallColor,
                }}
              >
                ● {overall}
              </span>
            </div>
            <p className="text-[11px] font-mono text-muted">
              SRE Telemetry • Circuit Breakers • Gateway Failover • Quant Qualification
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setActiveView('live_radar')}
            className="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-sapphire/15 hover:bg-sapphire/25 border border-sapphire/40 text-sapphire cursor-pointer"
            title="Open Live F&O Screener & L2/L3 Microstructure Radar (Ctrl+L)"
          >
            🌊 Live Screener &amp; Radar ↗
          </button>
          <button
            type="button"
            onClick={() => setVitalsExpanded((v) => !v)}
            data-testid="toggle-ops-vitals"
            className="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-muted hover:text-text cursor-pointer"
          >
            {vitalsExpanded ? '▲ Hide Vitals Grid' : '▾ Expand Vitals'}
          </button>
          <button
            type="button"
            onClick={fetchHubData}
            disabled={loading}
            className="px-2.5 py-1 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer"
          >
            {loading ? '⟳ Syncing…' : '🔄 Refresh'}
          </button>
        </div>
      </div>

      {/* ── Active Degradation / Critical Cause Strip ──────────────────────── */}
      {statusDiagnostics.length > 0 && (
        <div
          data-testid="ops-degraded-reasons-bar"
          className="px-4 py-1.5 border-b border-border/70 flex flex-wrap items-center gap-2 text-[11px] font-mono flex-shrink-0"
          style={{
            background:
              overall === 'CRITICAL' ? 'rgba(255,79,123,0.08)' : 'rgba(245,166,35,0.08)',
          }}
        >
          <span
            className="font-bold uppercase tracking-wider shrink-0"
            style={{ color: overall === 'CRITICAL' ? 'var(--color-rose)' : 'var(--color-gold)' }}
          >
            Why {overall}:
          </span>
          {statusDiagnostics.map((diag) => {
            const isCrit = diag.severity === 'CRITICAL'
            const compactTitle = String(diag.title || '').replace(/\s+/g, ' ').trim()
            return (
              <button
                key={diag.code + diag.title}
                type="button"
                data-testid="ops-status-reason"
                onClick={() => diag.target_tab && setActiveTab(diag.target_tab)}
                title={diag.detail ? `${diag.title} — ${diag.detail} (Click to inspect)` : diag.title}
                className={`px-2 py-0.5 rounded border text-left transition-colors cursor-pointer max-w-full ${
                  isCrit
                    ? 'border-rose/40 bg-rose/10 text-rose hover:bg-rose/20'
                    : 'border-gold/40 bg-gold/10 text-gold hover:bg-gold/20'
                }`}
              >
                <span className="truncate inline-block max-w-[42rem] align-bottom">{compactTitle}</span>
                {diag.detail && (
                  <span className="opacity-75 ml-1.5 hidden xl:inline">• {diag.detail}</span>
                )}
                {diag.target_tab && <span className="ml-1 opacity-80">→</span>}
              </button>
            )
          })}
        </div>
      )}

      {/* ── Compact Single-Line Vitals Bar (Always Readable, Zero Height Bloat) ── */}
      <div className="px-4 py-1.5 bg-panel/60 border-b border-border/70 flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono flex-shrink-0">
        <div className="flex items-center gap-3 flex-wrap">
          <span>
            CB:{' '}
            <strong className={cb.state === 'OPEN' ? 'text-rose' : 'text-emerald'}>
              {cb.state || 'CLOSED'}
            </strong>
          </span>
          <span>
            REST:{' '}
            <strong className="text-text">
              {rg.requests_last_min ?? 0}/{Math.round(rg.max_per_min || 360)} rpm
            </strong>
          </span>
          <span>
            WS:{' '}
            <strong className="text-text">
              {ws.total_subscribed || 0}/{ws.max_capacity || 5000}
            </strong>
          </span>
          <span>
            TBT:{' '}
            <strong className={(tbt.active_total || 0) >= 15 ? 'text-rose' : 'text-gold'}>
              {tbt.active_total || 0}/15
            </strong>
          </span>
          <span>
            Standby:{' '}
            <strong className={flattrade.authenticated ? 'text-emerald' : 'text-muted'}>
              Flattrade ({flattrade.authenticated ? flattradeWs.subscriptions_count || 0 : 'OFFLINE'})
            </strong>
          </span>
        </div>

        <div className="flex items-center gap-2">
          <span className="text-rose font-bold">P0:{counts.P0}</span>
          <span className="text-gold font-bold">P1:{counts.P1}</span>
          <span className="text-sapphire font-bold">P2:{counts.P2}</span>
          <span className="text-muted">P3:{counts.P3}</span>
          <span className="text-muted">• RSS {Math.round(memory.process_rss_mb || 0)}MB</span>
        </div>
      </div>

      {/* ── Expandable 5-Card Vitals Grid ─────────────────────────────────── */}
      {vitalsExpanded && (
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-2.5 p-3 bg-panel/40 border-b border-border/70 flex-shrink-0">
          {/* Card 1: Circuit Breaker */}
          <div className="p-2.5 rounded-xl border border-border bg-elevated flex flex-col justify-between">
            <div className="flex items-center justify-between text-[10px] font-mono">
              <span className="font-bold text-muted uppercase">Fyers Breaker</span>
              <span className={cb.state === 'OPEN' ? 'text-rose font-bold' : 'text-emerald font-bold'}>
                {cb.state || 'CLOSED'}
              </span>
            </div>
            {cb.planes && Object.keys(cb.planes).length > 0 && (
              <div className="flex flex-wrap gap-1 my-1" data-testid="cb-planes-strip">
                {Object.entries(cb.planes).map(([planeKey, planeInfo]) => {
                  const pState = typeof planeInfo === 'object' ? planeInfo?.state : planeInfo
                  const pShort = planeKey
                    .replace('DATA_HISTORICAL', 'HIS')
                    .replace('DATA_QUOTES', 'QUO')
                    .replace('DATA_CHAIN', 'OPT')
                    .replace('SCREENERS', 'SCR')
                    .replace('EXECUTION', 'EXE')
                  const tripped = pState === 'OPEN'
                  return (
                    <span
                      key={planeKey}
                      className="px-1 py-0.2 rounded font-mono text-[9px] font-bold border border-border bg-surface"
                      style={{ color: tripped ? 'var(--color-rose)' : 'var(--color-emerald)' }}
                    >
                      {pShort}:{tripped ? 'OPEN' : 'OK'}
                    </span>
                  )
                })}
              </div>
            )}
            <div className="flex items-center gap-1 pt-1">
              <button
                type="button"
                onClick={handleProbeBreaker}
                disabled={actionInProgress === 'probe_cb'}
                className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel border border-border text-muted hover:text-text cursor-pointer flex-1"
              >
                Probe
              </button>
              <button
                type="button"
                onClick={handleResetBreaker}
                disabled={actionInProgress === 'reset_cb'}
                className="px-2 py-0.5 rounded text-[10px] font-mono bg-panel border border-border text-muted hover:text-text cursor-pointer flex-1"
              >
                Reset
              </button>
            </div>
          </div>

          {/* Card 2: Rate Gate */}
          <div className="p-2.5 rounded-xl border border-border bg-elevated flex flex-col justify-between text-[10px] font-mono">
            <div className="flex justify-between">
              <span className="font-bold text-muted uppercase">REST Rate Gate</span>
              <span className="text-emerald font-bold">{rg.plan || 'PRIME'}</span>
            </div>
            <div className="text-xs font-bold text-text">
              {rg.requests_last_min ?? 0} / {Math.round(rg.max_per_min || 360)} req/min
            </div>
            <div className="text-muted">
              DATA {rg.daily_data_requests ?? 0} • TX {rg.daily_tx_requests ?? 0}
            </div>
          </div>

          {/* Card 3: WS Capacity */}
          <div className="p-2.5 rounded-xl border border-border bg-elevated flex flex-col justify-between text-[10px] font-mono">
            <div className="flex justify-between">
              <span className="font-bold text-muted uppercase">WebSocket</span>
              <span className="font-bold text-text">
                {ws.total_subscribed || 0}/{ws.max_capacity || 5000}
              </span>
            </div>
            {wsArbiter.max_connections && (
              <div data-testid="fyers-ws-arbiter-badge" className="text-[9px] font-bold text-text">
                {wsArbiter.active_count ?? 0}/{wsArbiter.max_connections} WS •{' '}
                {wsArbiter.order_socket_paused ? 'ORD:PAUSED' : 'ORD:LIVE'} •{' '}
                {wsArbiter.multiplex_depth_supported === false ? 'SPLIT' : 'MUX'}
              </div>
            )}
            {fcaps.plan && (
              <div data-testid="fyers-capabilities-strip" className="flex gap-1.5 text-[9px]">
                <span className={fcaps.quotes_v2_ready ? 'text-emerald' : 'text-muted'}>
                  Q2:{fcaps.quotes_v2_ready ? 'ON' : 'OFF'}
                </span>
                <span className={fcaps.screeners_v3_ready ? 'text-emerald' : 'text-muted'}>
                  SCR:{fcaps.screeners_v3_ready ? 'ON' : 'OFF'}
                </span>
                <span className={fcaps.futures_chain_ready ? 'text-emerald' : 'text-muted'}>
                  FUT:{fcaps.futures_chain_ready ? 'ON' : 'OFF'}
                </span>
              </div>
            )}
            <div className="text-muted">
              Flattrade Feed: {flattradeWs.subscriptions_count || 0} tokens
            </div>
          </div>

          {/* Card 4: TBT */}
          <div
            onClick={() => setActiveTab('capacity')}
            className="p-2.5 rounded-xl border border-border bg-elevated flex flex-col justify-between text-[10px] font-mono cursor-pointer hover:border-gold"
          >
            <div className="flex justify-between">
              <span className="font-bold text-muted uppercase">⚡ 50-Depth TBT</span>
              <span className="font-bold text-gold">{tbt.active_total || 0} / 15</span>
            </div>
            <div className="text-muted">Focus: {tbt.primary_focus || 'Balanced'}</div>
            <div className="text-sapphire">Manage Capacity →</div>
          </div>

          {/* Card 5: Host Vitals */}
          <div className="p-2.5 rounded-xl border border-border bg-elevated flex flex-col justify-between text-[10px] font-mono">
            <div className="flex justify-between">
              <span className="font-bold text-muted uppercase">Host Vitals</span>
              <span className="text-emerald font-bold">{Math.round(memory.process_rss_mb || 0)} MB</span>
            </div>
            <div className="text-muted">
              RAM: {Math.round(memory.used_ram_pct ?? memory.system_ram_pct ?? 0)}%
            </div>
            <div className="text-muted">
              SSD Free:{' '}
              {storage.free_ssd_gb ?? storage.ssd_free_gb
                ? `${Math.round((storage.free_ssd_gb ?? storage.ssd_free_gb) * 10) / 10} GB`
                : '—'}
            </div>
          </div>
        </div>
      )}

      {/* ── Single-Row Scrollable Admin Tabs ──────────────────────────────── */}
      <div
        role="tablist"
        aria-label="OpsDeck Administration Sections"
        className="flex items-center gap-1 px-4 border-b border-border bg-panel overflow-x-auto flex-shrink-0"
      >
        {[
          {
            id: 'incidents',
            testId: 'tab-incidents',
            label: `🚨 Incidents & Telemetry (${counts.P0 + counts.P1 + counts.P2 + counts.P3})`,
          },
          { id: 'feeds', testId: 'tab-feeds', label: '📡 Gateways, Brokers & SLO' },
          {
            id: 'capacity',
            testId: 'tab-tbt',
            label: `⚡ Capacity & TBT (${tbt.active_total || 0}/15)`,
          },
          { id: 'quant_radar', testId: 'tab-quant-radar', label: '🎯 Quant Qualification & Calibration' },
          { id: 'graduation', testId: 'tab-graduation', label: '🏁 Graduation & Telemetry' },
          { id: 'maintenance', testId: 'tab-maintenance', label: '🧹 Storage & Maintenance' },
        ].map((tab) => {
          const isActive = activeTab === tab.id
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={isActive}
              data-testid={tab.testId}
              onClick={() => setActiveTab(tab.id)}
              className={`shrink-0 px-3 py-2 text-xs font-mono font-bold border-b-2 transition-colors cursor-pointer ${
                isActive
                  ? 'border-gold text-gold bg-elevated/60'
                  : 'border-transparent text-muted hover:text-text'
              }`}
            >
              {tab.label}
            </button>
          )
        })}
      </div>

      {/* ── Main Scrollable Body (Wraps ALL 5 Tabs Including QuantRadarPanel) ── */}
      <div className="flex-1 min-h-0 overflow-y-auto p-4">
        {activeTab === 'incidents' && (
          <OpsIncidentsTab
            incidents={data?.incidents || []}
            counts={counts}
            telem={data?.telemetry_summary || {}}
            scopeFilter={scopeFilter}
            onScopeChange={setScopeFilter}
            onClearIncidents={handleClearIncidents}
            actionInProgress={actionInProgress}
            addToast={addToast}
          />
        )}

        {activeTab === 'feeds' && (
          <OpsGatewaysTab
            data={{ ...data, tbt }}
            loading={loading && !data}
            fallbackBrokers={brokerStatuses}
            actionInProgress={actionInProgress}
            onSetBrokerRole={handleSetBrokerRole}
            onResetBreaker={handleResetBreaker}
            onProbeBreaker={handleProbeBreaker}
          />
        )}

        {activeTab === 'capacity' && (
          <OpsCapacityTab
            data={data || {}}
            tbt={tbt}
            onRefresh={() => {
              fetchHubData()
              fetchTbtData()
            }}
            onOpenLiveTbt={() => setActiveView('live_radar')}
            onReconcileSubscriptions={handleReconcileSubscriptions}
            parentActionInProgress={actionInProgress}
          />
        )}

        {activeTab === 'quant_radar' && (
          <QuantRadarPanel onOpenLiveRadar={() => setActiveView('live_radar')} />
        )}

        {activeTab === 'graduation' && <OpsGraduationTelemetryPanel />}

        {activeTab === 'maintenance' && (
          <OpsMaintenanceTab
            storage={storage}
            retainedOutOfScopeCount={ws.retained_out_of_scope_symbols?.length || 0}
            actionInProgress={actionInProgress}
            onPurgeStorage={handlePurgeStorage}
            onTriggerEODSync={handleTriggerEODSync}
            onTriggerFundamentalsSync={handleTriggerFundamentalsSync}
            onReconcileSubscriptions={handleReconcileSubscriptions}
          />
        )}
      </div>
    </div>
  )
}
