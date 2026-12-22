import { Activity, Info, Trash2, X, ExternalLink, Ticket } from 'lucide-react'
import { useWorkspaceStore } from '../../store/workspaceStore'
import { useOverlayStore } from '../../store/overlayStore'
import { useNotificationStore } from '../../store/notificationStore'
import { useClientErrorStore } from '../../store/clientErrorStore'
import { useWsHealthStore } from '../../utils/multiplexStream'

function fmtNum(val) {
  if (val === null || val === undefined || val === '' || Number.isNaN(Number(val))) return '—'
  return Number(val).toLocaleString('en-IN', { maximumFractionDigits: 2 })
}

function KeyValRow({ label, value, valueColor }) {
  return (
    <div className="flex items-center justify-between gap-2 py-1 border-b last:border-b-0" style={{ borderColor: 'var(--border-hairline)' }}>
      <span className="text-[10px] font-mono uppercase tracking-wider" style={{ color: 'var(--color-muted)' }}>
        {label}
      </span>
      <span
        className="text-[11px] font-mono font-bold tabular-nums text-right truncate max-w-[60%]"
        style={{ color: valueColor || 'var(--color-text)' }}
      >
        {value ?? '—'}
      </span>
    </div>
  )
}

function DiagnosticsPane() {
  const density = useWorkspaceStore((s) => s.density)
  const focusMode = useWorkspaceStore((s) => s.focusMode)
  const discoveryPolicy = useWorkspaceStore((s) => s.discoveryPolicy)

  const readyState = useWsHealthStore((s) => s.readyState)
  const msgPerSec = useWsHealthStore((s) => s.msgPerSec)
  const seqGapCount = useWsHealthStore((s) => s.seqGapCount)
  const retryCount = useWsHealthStore((s) => s.retryCount)
  const circuitOpenUntil = useWsHealthStore((s) => s.circuitOpenUntil)
  const subscribedChannels = useWsHealthStore((s) => s.subscribedChannels)

  const errors = useClientErrorStore((s) => s.errors)
  const heartbeats = useClientErrorStore((s) => s.heartbeats)
  const clearClientErrors = useClientErrorStore((s) => s.clearClientErrors)

  const stateNames = ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED']
  const cbOpen = circuitOpenUntil > Date.now()
  const totalErrCount = errors.reduce((sum, e) => sum + (e._repeatCount || 1), 0)

  return (
    <div className="space-y-3" data-testid="detail-drawer-diagnostics">
      <div>
        <div className="font-mono text-[10px] uppercase tracking-wider mb-1.5" style={{ color: 'var(--color-text-dim)' }}>
          Workspace &amp; Stream Health
        </div>
        <div
          className="rounded border px-2 py-1"
          style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}
        >
          <KeyValRow label="Density" value={String(density).toUpperCase()} />
          <KeyValRow label="Focus Mode" value={focusMode ? 'ON' : 'OFF'} />
          <KeyValRow label="Scope Policy" value={discoveryPolicy || 'UNAVAILABLE'} />
          <KeyValRow
            label="WS State"
            value={cbOpen ? 'CIRCUIT OPEN' : stateNames[readyState] || String(readyState)}
            valueColor={cbOpen || readyState === 3 ? 'var(--tone-loss)' : readyState === 1 ? 'var(--tone-profit)' : 'var(--tone-warn)'}
          />
          <KeyValRow label="Throughput" value={`${msgPerSec} msg/s`} />
          <KeyValRow
            label="Seq Gaps / Retries"
            value={`${seqGapCount} / ${retryCount}`}
            valueColor={seqGapCount > 0 ? 'var(--tone-loss)' : 'var(--color-text)'}
          />
          <KeyValRow label="Channels" value={subscribedChannels.length > 0 ? subscribedChannels.join(', ') : 'none'} />
        </div>
      </div>

      <div>
        <div className="flex items-center justify-between mb-1.5">
          <span className="font-mono text-[10px] uppercase tracking-wider" style={{ color: 'var(--color-text-dim)' }}>
            Client Errors ({totalErrCount})
          </span>
          {errors.length > 0 && (
            <button
              type="button"
              onClick={clearClientErrors}
              className="flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono hover:bg-white/10 cursor-pointer"
              style={{ color: 'var(--color-muted)' }}
              title="Clear client error log"
            >
              <Trash2 className="w-2.5 h-2.5" />
              <span>Clear</span>
            </button>
          )}
        </div>
        {errors.length === 0 ? (
          <div
            className="rounded border px-2 py-2 text-[11px] font-mono"
            style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--tone-profit)' }}
          >
            Zero active client errors.
          </div>
        ) : (
          <div className="space-y-1.5 max-h-56 overflow-auto">
            {errors.slice(0, 12).map((err) => (
              <div
                key={err.incident_id}
                className="rounded border p-2 text-[10px] font-mono space-y-0.5"
                style={{
                  background: 'var(--surface-inset)',
                  borderColor: err.priority === 'P0' ? 'var(--tone-loss)' : 'var(--border-hairline)',
                }}
              >
                <div className="flex items-center justify-between gap-2">
                  <span
                    className="font-bold"
                    style={{ color: err.priority === 'P0' ? 'var(--tone-loss)' : 'var(--tone-warn)' }}
                  >
                    {err.priority} · {err.component}
                  </span>
                  <span style={{ color: 'var(--color-muted)' }}>×{err._repeatCount || 1}</span>
                </div>
                <div className="text-[10px] break-words" style={{ color: 'var(--color-text)' }}>
                  {err.reason}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {heartbeats.length > 0 && (
        <div>
          <div className="font-mono text-[10px] uppercase tracking-wider mb-1.5" style={{ color: 'var(--color-text-dim)' }}>
            Recent Heartbeats
          </div>
          <div
            className="rounded border p-2 space-y-0.5 max-h-36 overflow-auto font-mono text-[10px]"
            style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}
          >
            {heartbeats.slice(0, 8).map((hb, idx) => (
              <div key={`${hb.channel}-${hb.ts}-${idx}`} className="flex justify-between gap-2">
                <span className="uppercase">{hb.channel}</span>
                <span>{hb.seq != null ? `#${hb.seq}` : '—'}</span>
                <span>{String(hb.ts || '').slice(11, 19)}</span>
              </div>
            ))}
          </div>
        </div>
      )}

      <div
        className="rounded border px-2 py-1.5 font-mono text-[10px] space-y-1"
        style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}
      >
        <div className="flex justify-between"><span>Command Palette</span><span>Ctrl+K</span></div>
        <div className="flex justify-between"><span>Focus Mode</span><span>Shift+F</span></div>
        <div className="flex justify-between"><span>Exec Drawer</span><span>Ctrl+J</span></div>
        <div className="flex justify-between"><span>Order Ticket</span><span>Ctrl+T</span></div>
      </div>
    </div>
  )
}

function InspectorPane() {
  const detail = useOverlayStore((s) => s.detail)
  const clearDetail = useOverlayStore((s) => s.clearDetail)
  const selectedNotification = useNotificationStore((s) => s.selectedNotification)
  const setSelectedNotification = useNotificationStore((s) => s.setSelectedNotification)

  const activeAlert = detail?.kind === 'alert' ? detail.data : !detail ? selectedNotification : null

  const handleStageTicket = (alert) => {
    if (!alert) return
    const isBear = alert.direction === 'BEARISH' || alert.direction === 'SHORT'
    const action = isBear && alert.option_type === 'PE' ? 'BUY' : isBear ? 'SELL' : 'BUY'
    window.dispatchEvent(
      new CustomEvent('open-order-ticket', {
        detail: {
          symbol: alert.contract_symbol || alert.contract || alert.symbol,
          exchange: alert.exchange || 'NFO',
          action,
          orderType: 'LIMIT',
          product: alert.product || (alert.segment === 'EQUITY' ? 'MIS' : 'NRML'),
          price: alert.trigger_level || alert.entry_price || alert.ltp || '',
          stopLoss: alert.stop_loss || alert.initial_stop_loss || '',
          target: alert.target_level || alert.target_1 || '',
          lotSize: alert.lot_size || 1,
        },
      })
    )
  }

  if (activeAlert) {
    const a = activeAlert
    return (
      <div className="space-y-3" data-testid="detail-drawer-inspector">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="font-mono text-xs font-black truncate" style={{ color: 'var(--color-text)' }}>
              {a.contract_symbol || a.symbol || 'UNAVAILABLE'}
            </div>
            <div className="font-mono text-[10px] uppercase" style={{ color: 'var(--tone-warn)' }}>
              {a.stage || 'ACTIVE'} · {String(a.alert_type || 'ALERT').replace(/_/g, ' ')}
            </div>
          </div>
          {detail && (
            <button
              type="button"
              onClick={clearDetail}
              className="p-1 rounded hover:bg-white/10 cursor-pointer"
              style={{ color: 'var(--color-muted)' }}
              aria-label="Clear inspected item"
            >
              <X className="w-3 h-3" />
            </button>
          )}
        </div>

        <div
          className="rounded border px-2 py-1"
          style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}
        >
          <KeyValRow label="Direction" value={a.direction || '—'} />
          <KeyValRow label="Entry / Trigger" value={fmtNum(a.trigger_level ?? a.entry_price ?? a.ltp)} />
          <KeyValRow label="Stop-Loss" value={fmtNum(a.stop_loss ?? a.initial_stop_loss)} valueColor="var(--tone-loss)" />
          <KeyValRow label="Target 1 (+2R)" value={fmtNum(a.target_1 ?? a.target_level)} valueColor="var(--tone-profit)" />
          <KeyValRow label="Target 2 (+4R)" value={fmtNum(a.target_2)} valueColor="var(--tone-profit)" />
          <KeyValRow label="Confidence" value={a.confidence != null ? `${Math.round(a.confidence)}%` : '—'} />
          <KeyValRow label="Provenance" value={a.environment || a.provenance || (a.is_live ? 'REAL/LIVE' : 'UNAVAILABLE')} />
        </div>

        {(a.summary || a.invalidation_reason || a.trailing_rationale) && (
          <p className="text-[11px] leading-relaxed" style={{ color: 'var(--color-text-dim)' }}>
            {a.invalidation_reason || a.trailing_rationale || a.summary}
          </p>
        )}

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => handleStageTicket(a)}
            className="flex-1 flex items-center justify-center gap-1 px-2 py-1.5 rounded border text-[11px] font-mono font-bold cursor-pointer"
            style={{
              background: 'rgba(245, 158, 11, 0.14)',
              borderColor: 'rgba(245, 158, 11, 0.45)',
              color: 'var(--tone-warn)',
            }}
          >
            <Ticket className="w-3 h-3" />
            <span>Stage Ticket</span>
          </button>
          <button
            type="button"
            onClick={() => setSelectedNotification(a)}
            className="flex items-center justify-center gap-1 px-2 py-1.5 rounded border text-[11px] font-mono cursor-pointer hover:bg-white/5"
            style={{ borderColor: 'var(--border-hairline)', color: 'var(--color-text-dim)' }}
          >
            <ExternalLink className="w-3 h-3" />
            <span>Full</span>
          </button>
        </div>
      </div>
    )
  }

  if (detail) {
    const entries = detail.data && typeof detail.data === 'object' ? Object.entries(detail.data).slice(0, 24) : []
    return (
      <div className="space-y-3" data-testid="detail-drawer-inspector">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="font-mono text-xs font-black truncate" style={{ color: 'var(--color-text)' }}>
              {detail.title || 'Inspected Item'}
            </div>
            {detail.subtitle && (
              <div className="font-mono text-[10px] uppercase" style={{ color: 'var(--tone-info)' }}>
                {detail.subtitle}
              </div>
            )}
          </div>
          <button
            type="button"
            onClick={clearDetail}
            className="p-1 rounded hover:bg-white/10 cursor-pointer"
            style={{ color: 'var(--color-muted)' }}
            aria-label="Clear inspected item"
          >
            <X className="w-3 h-3" />
          </button>
        </div>
        {entries.length > 0 ? (
          <div
            className="rounded border px-2 py-1"
            style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}
          >
            {entries.map(([k, v]) => (
              <KeyValRow
                key={k}
                label={k.replace(/_/g, ' ')}
                value={typeof v === 'object' && v !== null ? JSON.stringify(v).slice(0, 48) : String(v ?? '—')}
              />
            ))}
          </div>
        ) : (
          <p className="text-[11px] font-mono" style={{ color: 'var(--color-muted)' }}>
            No structured fields attached.
          </p>
        )}
      </div>
    )
  }

  return (
    <div
      className="rounded border p-3 text-[11px] leading-relaxed"
      style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}
      data-testid="detail-drawer-inspector"
    >
      Select any alert, option strike, council seat, or order row to inspect entry/SL/targets, provenance, and live risk parameters here.
    </div>
  )
}

/**
 * DetailDrawer — Reusable right-docked Inspector & Diagnostics panel.
 * Replaces placeholder copy inside WorkspaceShell's RightInspectorDrawer.
 */
export default function DetailDrawer() {
  const rightTab = useWorkspaceStore((s) => s.rightDrawerTab)
  const toggleRightDrawer = useWorkspaceStore((s) => s.toggleRightDrawer)
  const setRightOpen = useWorkspaceStore((s) => s.setRightDrawerOpen)

  return (
    <aside
      className="flex flex-col h-full min-h-0 overflow-hidden border-l font-ui"
      style={{ background: 'var(--surface-raised)', borderColor: 'var(--border-hairline)' }}
      aria-label="Diagnostics and inspector drawer"
      data-testid="right-inspector-drawer"
    >
      <div
        className="flex items-center justify-between px-2 border-b flex-shrink-0"
        style={{ height: '28px', borderColor: 'var(--border-hairline)', background: 'var(--surface-overlay)' }}
      >
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => toggleRightDrawer('diagnostics')}
            className="flex items-center gap-1 px-2 h-6 rounded text-[11px] font-mono font-semibold cursor-pointer"
            style={rightTab === 'diagnostics' ? { color: 'var(--tone-info)' } : { color: 'var(--color-muted)' }}
          >
            <Activity className="w-3 h-3" />
            <span>Diagnostics</span>
          </button>
          <button
            type="button"
            onClick={() => toggleRightDrawer('inspector')}
            className="flex items-center gap-1 px-2 h-6 rounded text-[11px] font-mono font-semibold cursor-pointer"
            style={rightTab === 'inspector' ? { color: 'var(--tone-info)' } : { color: 'var(--color-muted)' }}
          >
            <Info className="w-3 h-3" />
            <span>Inspector</span>
          </button>
        </div>
        <button
          type="button"
          onClick={() => setRightOpen(false)}
          className="p-1 rounded hover:bg-white/10 cursor-pointer"
          style={{ color: 'var(--color-muted)' }}
          aria-label="Close right drawer"
        >
          <X className="w-3 h-3" />
        </button>
      </div>
      <div className="flex-1 min-h-0 overflow-auto p-2.5 text-xs">
        {rightTab === 'diagnostics' ? <DiagnosticsPane /> : <InspectorPane />}
      </div>
    </aside>
  )
}
