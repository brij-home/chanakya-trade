import React, { useCallback, useEffect, useState } from 'react'
import { resolveSidecarBaseUrl } from '../../../hooks/useAPI'

function statusBadgeStyle(status) {
  if (status === 'OK') {
    return { background: 'rgba(16,185,129,0.14)', color: 'var(--color-profit)' }
  }
  if (status === 'DEGRADED') {
    return { background: 'rgba(245,158,11,0.16)', color: 'var(--color-gold)' }
  }
  return { background: 'rgba(244,63,94,0.14)', color: 'var(--color-loss)' }
}

function fmtNum(val, dec = 2, suffix = '') {
  if (val == null || Number.isNaN(Number(val))) return '—'
  return `${Number(val).toFixed(dec)}${suffix}`
}

export default function AlphaEdgeCard() {
  const [volCore, setVolCore] = useState(null)
  const [delivery, setDelivery] = useState(null)
  const [uptrend, setUptrend] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)

  const loadSnapshots = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const base = resolveSidecarBaseUrl()
      const opts = window.__CHANAKYA_TRADE_WEB__ ? { credentials: 'include' } : {}
      const [rVol, rDel, rUp] = await Promise.all([
        fetch(`${base}/api/v1/alpha/vol-core?preset=GLOBAL_4`, opts),
        fetch(`${base}/api/v1/alpha/delivery-panic`, opts),
        fetch(`${base}/api/v1/alpha/uptrend-panic`, opts),
      ])
      if (!rVol.ok || !rDel.ok || !rUp.ok) {
        throw new Error(`HTTP ${rVol.status}/${rDel.status}/${rUp.status}`)
      }
      const [jVol, jDel, jUp] = await Promise.all([rVol.json(), rDel.json(), rUp.json()])
      setVolCore(jVol?.data || null)
      setDelivery(jDel?.data || null)
      setUptrend(jUp?.data || null)
    } catch (err) {
      setError(err?.message || 'Failed to load post-close alpha snapshots')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadSnapshots()
  }, [loadSnapshots])

  const assets = [...(volCore?.assets || [])].sort(
    (a, b) => Number(b?.target_weight_pct || 0) - Number(a?.target_weight_pct || 0)
  )
  const hist = volCore?.historical_summary || null
  const bounces = [
    ...(delivery?.high_confluence || []),
    ...(delivery?.panic_bounces || []),
  ].slice(0, 5)
  const vetoCount = Object.keys(delivery?.low_delivery_veto_map || {}).length
  const upHits = [
    ...(uptrend?.high_confluence || []),
    ...(uptrend?.triggers || []),
    ...(uptrend?.watch_list || []),
  ].slice(0, 5)

  return (
    <section
      className="p-3.5 rounded-2xl border space-y-3"
      style={{ borderColor: 'var(--color-border)', background: 'var(--color-surface)' }}
      aria-label="Post-Close Alpha Snapshots"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 flex-wrap">
          <h3 className="text-xs font-black uppercase tracking-wider">
            Post-Close Causal Alpha (Read-Only)
          </h3>
          <span
            className="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold"
            style={{ color: 'var(--color-muted)', border: '1px solid var(--color-border)' }}
          >
            RESEARCH_ONLY_READ_ONLY
          </span>
        </div>
        <button
          type="button"
          onClick={loadSnapshots}
          disabled={loading}
          className="px-2.5 py-1 rounded-lg border text-[11px] font-semibold disabled:opacity-50"
          style={{ borderColor: 'var(--color-border)' }}
        >
          {loading ? 'Loading…' : 'Refresh'}
        </button>
      </div>

      {error && (
        <div className="text-[11px] font-mono" style={{ color: 'var(--color-loss)' }}>
          Alpha snapshots unavailable: {error}
        </div>
      )}

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-3 text-[11px]">
        {/* Vol-Managed Core */}
        <div
          className="p-3 rounded-xl border space-y-2"
          style={{ borderColor: 'var(--color-border)' }}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-bold">Vol-Managed Core · GLOBAL_4</span>
            <span
              className="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold"
              style={statusBadgeStyle(volCore?.status)}
            >
              {volCore?.status || 'UNAVAILABLE'}
            </span>
          </div>
          {assets.length > 0 ? (
            <div className="space-y-1 font-mono tabular-nums">
              {assets.map((a) => (
                <div key={a.symbol} className="flex justify-between gap-2">
                  <span>{a.symbol}</span>
                  <span>
                    {fmtNum(a.target_weight_pct, 1, '%')} · σ{fmtNum(a.realized_vol_20d_pct, 1, '%')}
                  </span>
                </div>
              ))}
              {hist && (
                <div className="pt-1 text-[10px]" style={{ color: 'var(--color-muted)' }}>
                  Sh {fmtNum(hist.vm_sharpe, 2)} · DD {fmtNum(hist.vm_max_dd_pct, 1, '%')} · Cash{' '}
                  {fmtNum(volCore?.cash_reserve_pct, 1, '%')}
                </div>
              )}
            </div>
          ) : (
            <div className="font-mono" style={{ color: 'var(--color-muted)' }}>
              Weights: —
            </div>
          )}
          {(volCore?.data_warnings || []).length > 0 && (
            <p className="text-[10px] leading-snug" style={{ color: 'var(--color-gold)' }}>
              {volCore.data_warnings[0]}
            </p>
          )}
        </div>

        {/* Official UDiFF Delivery Panic */}
        <div
          className="p-3 rounded-xl border space-y-2"
          style={{ borderColor: 'var(--color-border)' }}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-bold">UDiFF Delivery Panic</span>
            <span
              className="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold"
              style={statusBadgeStyle(delivery?.status)}
            >
              {delivery?.status || 'UNAVAILABLE'}
            </span>
          </div>
          <div className="flex justify-between font-mono tabular-nums text-[10px]" style={{ color: 'var(--color-muted)' }}>
            <span>as of {delivery?.latest_session_date || '—'}</span>
            <span>veto map: {vetoCount}</span>
          </div>
          {bounces.length > 0 ? (
            <div className="space-y-1 font-mono tabular-nums">
              {bounces.map((b) => (
                <div key={`${b.symbol}-${b.bucket}`} className="flex justify-between gap-2">
                  <span className="truncate">{b.symbol}</span>
                  <span
                    style={{
                      color:
                        b.ret_1d_pct <= -9.5 || b.delivery_pct >= 98
                          ? 'var(--color-gold)'
                          : 'var(--color-profit)',
                    }}
                  >
                    {fmtNum(b.ret_1d_pct, 1, '%')} · z{fmtNum(b.delivery_z, 1)}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <div className="font-mono" style={{ color: 'var(--color-muted)' }}>
              No panic bounce triggers.
            </div>
          )}
        </div>

        {/* F&O Uptrend Panic Reversal */}
        <div
          className="p-3 rounded-xl border space-y-2"
          style={{ borderColor: 'var(--color-border)' }}
        >
          <div className="flex items-center justify-between gap-2">
            <span className="font-bold">F&amp;O Uptrend Panic</span>
            <span
              className="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold"
              style={statusBadgeStyle(uptrend?.status)}
            >
              {uptrend?.status || 'UNAVAILABLE'}
            </span>
          </div>
          <div className="flex justify-between font-mono tabular-nums text-[10px]" style={{ color: 'var(--color-muted)' }}>
            <span>as of {uptrend?.latest_session_date || '—'}</span>
            <span>scanned: {uptrend?.fno_universe_scanned ?? '—'}</span>
          </div>
          {upHits.length > 0 ? (
            <div className="space-y-1 font-mono tabular-nums">
              {upHits.map((c) => (
                <div key={`${c.symbol}-${c.bucket}`} className="flex justify-between gap-2">
                  <span className="truncate">
                    {c.symbol}
                    {c.low_delivery_churn_caution ? ' !' : ''}
                  </span>
                  <span style={{ color: c.low_delivery_churn_caution ? 'var(--color-gold)' : 'var(--color-profit)' }}>
                    z{fmtNum(c.flush_z3, 2)} · SL {fmtNum(c.sl_ref, 1)}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <div className="font-mono" style={{ color: 'var(--color-muted)' }}>
              No active uptrend flushes.
            </div>
          )}
        </div>
      </div>
    </section>
  )
}
