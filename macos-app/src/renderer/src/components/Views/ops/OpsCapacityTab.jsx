import { useState } from 'react'
import { useChatStore, getBaseUrl } from '../../../store/chatStore'
import { useToastStore } from '../../../hooks/useToast'

/**
 * OpsCapacityTab — Admin & Operator Diagnostics for REST Rate Gate,
 * WebSocket 5,000-slot capacity (including retained unknown-purpose subscriptions),
 * and 15-Slot 50-Depth TBT Governor controls.
 */
export default function OpsCapacityTab({
  data = {},
  tbt = {},
  onRefresh,
  onOpenLiveTbt,
  onReconcileSubscriptions,
  parentActionInProgress = '',
}) {
  const port = useChatStore((s) => s.port)
  const addToast = useToastStore((s) => s.addToast)
  const [actionInProgress, setActionInProgress] = useState('')

  const rg = data?.rate_gate || {}
  const ws = data?.websocket || {}
  const fcaps = data?.fyers_capabilities || {}
  const wsArbiter = fcaps?.ws_arbiter || {}
  const retainedUnknown = Array.isArray(ws.retained_out_of_scope_symbols)
    ? ws.retained_out_of_scope_symbols
    : []
  const uncoveredExposures = Array.isArray(tbt.uncovered_exposure_symbols)
    ? tbt.uncovered_exposure_symbols
    : []

  const handleEvict = async (symbol) => {
    try {
      setActionInProgress(`evict_${symbol}`)
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-evict`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ symbol, cooldown_seconds: 300 }),
      })
      if (res.ok) {
        addToast({ title: 'TBT Slot Evicted', message: `Evicted ${symbol} (5m cooldown).`, type: 'success' })
        onRefresh?.()
      }
    } catch (e) {
      addToast({ title: 'Eviction Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleRebalance = async () => {
    try {
      setActionInProgress('rebalance_tbt')
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-rebalance`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      if (res.ok) {
        addToast({ title: 'TBT Grid Rebalanced', message: 'ATM strikes and exposure slots refreshed.', type: 'success' })
        onRefresh?.()
      }
    } catch (e) {
      addToast({ title: 'Rebalance Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  const handleClearCooldowns = async () => {
    try {
      setActionInProgress('clear_cooldowns')
      const res = await fetch(`${getBaseUrl(port)}/api/fyers/tbt-clear-cooldowns`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      if (res.ok) {
        addToast({ title: 'Cooldowns Cleared', message: 'All TBT eviction cooldowns cleared.', type: 'success' })
        onRefresh?.()
      }
    } catch (e) {
      addToast({ title: 'Clear Failed', message: String(e), type: 'error' })
    } finally {
      setActionInProgress('')
    }
  }

  return (
    <div className="space-y-4 max-w-6xl mx-auto">
      {/* Rate Gate & WS Arbiter */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3.5">
        <div className="p-4 rounded-xl border border-border bg-panel space-y-2.5 font-mono text-xs">
          <div className="flex items-center justify-between">
            <h3 className="font-bold font-ui uppercase tracking-wider text-muted">
              Fyers REST Rate Governor ({rg.plan || 'PRIME'})
            </h3>
            <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-emerald/15 text-emerald">
              {rg.status || 'HEALTHY'}
            </span>
          </div>
          <div className="grid grid-cols-2 gap-2 text-[11px]">
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">Minute / Sec Rate</span>
              <strong className="text-text">
                {rg.requests_last_min ?? 0}/{Math.round(rg.max_per_min || 500)} rpm • {rg.requests_last_sec ?? 0}/
                {Math.round(rg.max_per_sec || 10)} rps
              </strong>
            </div>
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">Daily Split (DATA vs TX)</span>
              <strong className="text-text">
                DATA {rg.daily_data_requests ?? rg.daily_requests ?? 0} • TX {rg.daily_tx_requests ?? 0}
              </strong>
            </div>
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">AIMD Scale &amp; Chunk</span>
              <strong className="text-emerald">
                {Math.round((rg.aimd_scale_data ?? 1) * 100)}% • {rg.quotes_chunk_size || 50}/quote
              </strong>
            </div>
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">Daily Budget Remaining</span>
              <strong className="text-gold">
                {rg.daily_budget_remaining != null ? `${Math.round(rg.daily_budget_remaining / 1000)}k` : '—'}
              </strong>
            </div>
          </div>
        </div>

        <div className="p-4 rounded-xl border border-border bg-panel space-y-2.5 font-mono text-xs">
          <div className="flex items-center justify-between">
            <h3 className="font-bold font-ui uppercase tracking-wider text-muted">
              WebSocket Capacity &amp; Arbiter
            </h3>
            <span className="text-xs font-bold text-text">
              {ws.total_subscribed || 0} / {ws.max_capacity || 5000} ({ws.utilization_pct || 0}%)
            </span>
          </div>
          <div className="grid grid-cols-2 gap-2 text-[11px]">
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">Core vs Dynamic</span>
              <strong className="text-text">
                Core {ws.core_count || 0} • Dyn {ws.dynamic_count || 0}
              </strong>
            </div>
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">WS Connections / OrderSocket</span>
              <strong className="text-text">
                {wsArbiter.active_count ?? 0}/{wsArbiter.max_connections ?? 5} •{' '}
                {wsArbiter.order_socket_paused ? 'ORD:PAUSED' : 'ORD:LIVE'}
              </strong>
            </div>
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">Discovery Policy</span>
              <strong className="text-indigo-300">{ws.discovery_profile || 'FNO_ONLY'}</strong>
            </div>
            <div className="p-2 rounded bg-elevated border border-border/50">
              <span className="text-muted block text-[10px]">Retained Unknown-Purpose</span>
              <strong className={retainedUnknown.length > 0 ? 'text-gold' : 'text-emerald'}>
                {retainedUnknown.length} retained
              </strong>
            </div>
          </div>
          {retainedUnknown.length > 0 && (
            <div className="p-2 rounded bg-gold/10 border border-gold/30 text-[10px] text-gold flex flex-wrap items-center justify-between gap-2">
              <span>
                Retained out-of-scope subscriptions (pending purpose reconciliation):{' '}
                {retainedUnknown.slice(0, 10).join(', ')}
                {retainedUnknown.length > 10 ? ` (+${retainedUnknown.length - 10} more)` : ''}
              </span>
              {onReconcileSubscriptions && (
                <button
                  type="button"
                  onClick={onReconcileSubscriptions}
                  disabled={parentActionInProgress === 'reconcile_ws'}
                  className="px-2 py-0.5 rounded bg-elevated hover:bg-highlight border border-gold/40 text-gold font-bold cursor-pointer shrink-0"
                >
                  {parentActionInProgress === 'reconcile_ws' ? 'Reconciling…' : '🧹 Reconcile Now'}
                </button>
              )}
            </div>
          )}
        </div>
      </div>

      {/* 50-Depth TBT Capacity Diagnostics */}
      <div className="p-4 rounded-xl border border-border bg-panel space-y-3 font-mono text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 flex-wrap">
            <h3 className="font-bold font-ui uppercase tracking-wider text-text">
              ⚡ 50-Depth TBT Slot Allocation ({tbt.active_total || 0}/15)
            </h3>
            <span
              className={`px-2 py-0.5 rounded text-[10px] font-bold ${
                uncoveredExposures.length > 0
                  ? 'bg-rose/15 text-rose border border-rose/30'
                  : 'bg-emerald/15 text-emerald border border-emerald/30'
              }`}
            >
              Exposure Coverage: {tbt.exposure_subscription_coverage || 'COMPLETE'}
            </span>
          </div>

          <div className="flex items-center gap-2">
            {Object.keys(tbt.cooldowns || {}).length > 0 && (
              <button
                type="button"
                onClick={handleClearCooldowns}
                disabled={actionInProgress === 'clear_cooldowns'}
                className="px-2.5 py-1 rounded bg-elevated hover:bg-highlight border border-border text-[11px] font-bold text-gold cursor-pointer"
              >
                Clear Cooldowns ({Object.keys(tbt.cooldowns).length})
              </button>
            )}
            <button
              type="button"
              onClick={handleRebalance}
              disabled={actionInProgress === 'rebalance_tbt'}
              className="px-2.5 py-1 rounded bg-elevated hover:bg-highlight border border-border text-[11px] font-bold text-text cursor-pointer"
            >
              🔄 Rebalance
            </button>
            {onOpenLiveTbt && (
              <button
                type="button"
                onClick={onOpenLiveTbt}
                className="px-2.5 py-1 rounded bg-gold/15 hover:bg-gold/25 border border-gold/40 text-[11px] font-bold text-gold cursor-pointer"
              >
                Open Live TBT Order Flow ↗
              </button>
            )}
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead>
              <tr className="border-b border-border text-muted text-[10px] uppercase">
                <th className="py-1.5 px-2">Slot</th>
                <th className="px-2">Symbol</th>
                <th className="px-2">Role</th>
                <th className="px-2">Freshness</th>
                <th className="px-2 text-right">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border/40">
              {(tbt.slots || []).length === 0 ? (
                <tr>
                  <td colSpan={5} className="py-4 text-center text-muted">
                    No active TBT slots.
                  </td>
                </tr>
              ) : (
                (tbt.slots || []).map((slot) => (
                  <tr key={slot.symbol} className="hover:bg-elevated/40">
                    <td className="py-1.5 px-2 text-muted font-bold">#{String(slot.slot_number).padStart(2, '0')}</td>
                    <td className="px-2 font-bold text-text">{slot.symbol}</td>
                    <td className="px-2 text-muted">{slot.role}</td>
                    <td className="px-2" style={{ color: slot.is_stale ? 'var(--color-rose)' : 'var(--color-emerald)' }}>
                      {slot.last_packet_age_seconds == null
                        ? 'Awaiting'
                        : `${Math.round(slot.last_packet_age_seconds)}s`}
                    </td>
                    <td className="px-2 text-right">
                      <button
                        type="button"
                        onClick={() => handleEvict(slot.symbol)}
                        disabled={actionInProgress === `evict_${slot.symbol}`}
                        className="px-2 py-0.5 rounded text-[10px] font-bold bg-rose/15 text-rose border border-rose/30 cursor-pointer"
                      >
                        Evict
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  )
}
