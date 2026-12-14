import React, { memo, useState } from 'react'
import { useLiveSpot, TYPE_STYLE, resolveAlertProvenance } from './index'

export const ManualAlertCard = memo(function ManualAlertCard({ alert, onRemove, onAnalyze, removing }) {
  const cleanSym = alert.symbol?.replace(/^(NSE|BSE|MCX|NFO):/, '').trim().toUpperCase()
  const liveSpotBySym = useLiveSpot(cleanSym)
  const liveSpotByFull = useLiveSpot(alert.symbol !== cleanSym ? alert.symbol : null)
  const liveSpot = liveSpotBySym ?? liveSpotByFull
  const style = TYPE_STYLE[alert.alert_type] || { icon: '🔔', color: 'var(--color-sapphire)' }
  const provenance = resolveAlertProvenance(alert)
  const isTest = provenance.isTest
  const isDisqualified = alert?.target_status === 'SETUP_DISQUALIFIED' || alert?.stage === 'SETUP_DISQUALIFIED' || (alert?.has_triggered === false && alert?.is_invalidated)
  const isInvalidated = alert.is_invalidated && !isDisqualified
  const alertTime = alert.timestamp || alert.triggered_at || alert.invalidated_at || alert.created_at || ''
  const timeShort = alertTime.includes(' ') ? alertTime.split(' ').slice(-2).join(' ') : alertTime

  return (
    <article
      className="rounded-2xl p-4 space-y-3 transition-all duration-150"
      style={{
        background: isDisqualified ? 'rgba(148, 163, 184, 0.06)' : isInvalidated ? 'rgba(255,79,123,0.06)' : 'var(--color-panel)',
        border: isDisqualified ? '1px solid rgba(148, 163, 184, 0.3)' : isInvalidated ? '1px solid rgba(255,79,123,0.4)' : '1px solid var(--color-border)',
      }}
    >
      <div className="flex items-start gap-3">
        <div
          className="w-10 h-10 rounded-xl flex items-center justify-center text-lg flex-shrink-0"
          style={{ background: `${style.color}18`, border: `1px solid ${style.color}33` }}
        >
          {isDisqualified ? '🚫' : isInvalidated ? '🛑' : style.icon}
        </div>
        <div className="flex-1 min-w-0">
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-xs font-black">{alert.symbol}</span>
              <span
                className={`text-[11px] px-2 py-0.5 rounded-full font-black uppercase tracking-wider border ${provenance.cls}`}
              >
                {provenance.label}
              </span>
              <span
                className="text-[11px] px-1.5 py-0.5 rounded font-bold"
                style={{ background: `${style.color}18`, color: style.color }}
              >
                {alert.alert_type}
              </span>
              {isDisqualified && (
                <span className="text-[11px] px-1.5 py-0.5 rounded font-bold bg-slate-500/20 text-slate-300 border border-slate-500/40">
                  🚫 CANCELLED
                </span>
              )}
              {isInvalidated && (
                <span className="text-[11px] px-1.5 py-0.5 rounded font-bold bg-rose-500/20 text-rose-300 border border-rose-500/40">
                  ❌ INVALIDATED
                </span>
              )}
              <span className="text-[11px] font-mono" style={{ color: 'var(--color-muted)' }}>
                {alert.exchange}
              </span>
            </div>
            {timeShort && (
              <span
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-surface/90 border border-border/60 text-[10px] font-mono text-muted shadow-sm"
                title={alertTime}
              >
                <span className="text-cyan-400">🕒</span>
                <span className="font-semibold text-text">{timeShort}</span>
              </span>
            )}
          </div>
          <p className="text-xs mt-1.5" style={{ color: 'var(--color-text)' }}>
            {alert.message || `${alert.condition} ${alert.threshold}`}
          </p>

          {/* Real-time spot price badge for manual alert */}
          {liveSpot?.ltp && (
            <div className="flex items-center gap-2 mt-1.5 flex-wrap text-[11px] font-mono">
              <span className="text-muted">Target: ₹{Number(alert.threshold).toLocaleString('en-IN')}</span>
              <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-surface/80 border border-border/50">
                <span className="text-muted">Live:</span>
                <span
                  className={`font-bold transition-colors duration-300 ${
                    liveSpot.flash === 'up'
                      ? 'text-emerald-400 font-black'
                      : liveSpot.flash === 'down'
                      ? 'text-rose-400 font-black'
                      : 'text-text'
                  }`}
                >
                  ₹{Number(liveSpot.ltp).toLocaleString('en-IN', { minimumFractionDigits: 1, maximumFractionDigits: 2 })}
                </span>
                <span className="text-[10px] font-black text-emerald-400 bg-emerald-500/10 px-1 py-0.2 rounded animate-pulse">
                  🟢 LIVE
                </span>
                {alert.threshold && (
                  <span className="text-[10px] text-muted">
                    ({(Math.abs(alert.threshold - liveSpot.ltp) / liveSpot.ltp * 100).toFixed(2)}% away)
                  </span>
                )}
              </span>
            </div>
          )}

          {isDisqualified && alert.invalidation_reason && (
            <p className="text-xs mt-1 text-slate-400 font-medium">
              Reason: {alert.invalidation_reason}
            </p>
          )}
          {isInvalidated && alert.invalidation_reason && (
            <p className="text-xs mt-1 text-rose-400 font-medium">
              Reason: {alert.invalidation_reason}
            </p>
          )}
          <div className="flex items-center gap-3 text-[10px] mt-1.5 font-mono text-muted flex-wrap">
            <span>🕒 Created: {alert.created_at || '—'}</span>
            {alert.triggered_at && <span className="text-emerald-400 font-semibold">✓ Triggered: {alert.triggered_at}</span>}
            {alert.invalidated_at && <span className="text-rose-400 font-semibold">⚠️ Invalidated: {alert.invalidated_at}</span>}
          </div>
        </div>
      </div>
      <div className="flex gap-2 pt-2 border-t" style={{ borderColor: 'var(--color-border-subtle)' }}>
        <button onClick={() => onAnalyze(alert.symbol)} className="btn btn-sm btn-ghost">
          Analyze
        </button>
        <button
          onClick={() => onRemove(alert.id)}
          disabled={removing}
          className="btn btn-sm ml-auto"
          style={{
            background: 'rgba(255,79,123,0.10)',
            border: '1px solid rgba(255,79,123,0.30)',
            color: 'var(--color-rose)',
          }}
        >
          {removing ? 'Removing…' : 'Remove'}
        </button>
      </div>
    </article>
  )
}, (prev, next) => {
  if (prev.alert !== next.alert) return false
  if (prev.removing !== next.removing) return false
  return true
})


export function CreateAlertPanel({ onClose, onCreate, creating }) {
  const [symbol, setSymbol] = useState('')
  const [condition, setCondition] = useState('ABOVE')
  const [threshold, setThreshold] = useState('')
  const [invalidationThreshold, setInvalidationThreshold] = useState('')
  const canSubmit = symbol.trim() && Number(threshold) > 0

  return (
    <form
      onSubmit={(event) => {
        event.preventDefault()
        if (canSubmit) {
          onCreate({
            symbol: symbol.trim(),
            condition,
            threshold: Number(threshold),
            invalidation_threshold: invalidationThreshold ? Number(invalidationThreshold) : undefined,
          })
        }
      }}
      className="rounded-2xl p-4 space-y-3 animate-slide-up-fade"
      style={{
        background: 'var(--color-panel)',
        border: '1px solid var(--color-gold)',
        boxShadow: 'var(--glow-gold)',
      }}
    >
      <div className="flex items-center justify-between">
        <span className="text-sm font-bold">🔔 New price alert</span>
        <button type="button" onClick={onClose} className="text-muted text-xs">
          ✕
        </button>
      </div>
      <p className="text-[10px]" style={{ color: 'var(--color-muted)' }}>
        Alerts use the connected market-data feed. Alerts clearly indicate REAL/LIVE vs TEST and alert upon invalidation.
      </p>
      <div className="grid grid-cols-1 sm:grid-cols-4 gap-3">
        <label className="text-[10px] font-bold" style={{ color: 'var(--color-muted)' }}>
          Symbol
          <input
            required
            value={symbol}
            onChange={(e) => setSymbol(e.target.value.toUpperCase())}
            placeholder="RELIANCE"
            className="input-field mt-1 text-xs w-full"
          />
        </label>
        <label className="text-[10px] font-bold" style={{ color: 'var(--color-muted)' }}>
          Condition
          <select
            value={condition}
            onChange={(e) => setCondition(e.target.value)}
            className="input-field mt-1 text-xs w-full"
          >
            <option value="ABOVE">Crosses above</option>
            <option value="BELOW">Crosses below</option>
          </select>
        </label>
        <label className="text-[10px] font-bold" style={{ color: 'var(--color-muted)' }}>
          Price
          <input
            required
            min="0.01"
            step="any"
            type="number"
            value={threshold}
            onChange={(e) => setThreshold(e.target.value)}
            placeholder="0.00"
            className="input-field mt-1 text-xs w-full"
          />
        </label>
        <label className="text-[10px] font-bold" style={{ color: 'var(--color-muted)' }}>
          Invalidation SL (Opt)
          <input
            min="0.01"
            step="any"
            type="number"
            value={invalidationThreshold}
            onChange={(e) => setInvalidationThreshold(e.target.value)}
            placeholder="0.00"
            className="input-field mt-1 text-xs w-full"
          />
        </label>
      </div>
      <button disabled={!canSubmit || creating} className="btn btn-sm btn-gold">
        {creating ? 'Creating…' : 'Create alert'}
      </button>
    </form>
  )
}
