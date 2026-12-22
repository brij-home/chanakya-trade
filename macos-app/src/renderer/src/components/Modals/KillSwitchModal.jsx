import { useEffect, useState, useRef } from 'react'
import { ShieldAlert, X, AlertTriangle, Loader2 } from 'lucide-react'
import { getBaseUrl, useChatStore } from '../../store/chatStore'
import { useToastStore } from '../../hooks/useToast'

/**
 * KillSwitchModal — Two-step fail-closed emergency flatten confirmation modal.
 * Displays server-authoritative trading mode, open position count, and UNKNOWN_FREEZE
 * warnings, and requires exact typed "FLATTEN" before calling POST /api/orders/flatten-all.
 */
export default function KillSwitchModal({ isOpen, onClose }) {
  const port = useChatStore((s) => s.port)
  const appMode = useChatStore((s) => s.appMode)
  const addToast = useToastStore((s) => s.addToast)

  const [confirmText, setConfirmText] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [loadingStatus, setLoadingStatus] = useState(false)
  const [summary, setSummary] = useState(null)
  const [positionCount, setPositionCount] = useState(null)
  const [killswitchState, setKillswitchState] = useState(null)
  const [errorMsg, setErrorMsg] = useState(null)
  const inputRef = useRef(null)

  useEffect(() => {
    if (!isOpen) return
    setConfirmText('')
    setErrorMsg(null)
    setSubmitting(false)
    setLoadingStatus(true)

    const timer = setTimeout(() => inputRef.current?.focus(), 40)
    const base = getBaseUrl(port)

    Promise.allSettled([
      fetch(`${base}/api/orders/summary`, { signal: AbortSignal.timeout(4000) }).then((r) => (r.ok ? r.json() : null)),
      fetch(`${base}/api/portfolio?source=auto`, { signal: AbortSignal.timeout(5000) }).then((r) => (r.ok ? r.json() : null)),
      fetch(`${base}/api/fyers/killswitch`, { signal: AbortSignal.timeout(4000) }).then((r) => (r.ok ? r.json() : null)),
    ])
      .then(([sumRes, portRes, ksRes]) => {
        if (sumRes.status === 'fulfilled' && sumRes.value) setSummary(sumRes.value)
        if (portRes.status === 'fulfilled' && portRes.value) {
          const pos = Array.isArray(portRes.value.positions) ? portRes.value.positions : []
          setPositionCount(pos.filter((p) => Number(p?.qty || p?.net_qty || 0) !== 0).length)
        } else {
          setPositionCount(null)
        }
        if (ksRes.status === 'fulfilled' && ksRes.value) setKillswitchState(ksRes.value)
      })
      .finally(() => setLoadingStatus(false))

    const onKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose?.()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      clearTimeout(timer)
      window.removeEventListener('keydown', onKeyDown)
    }
  }, [isOpen, port, onClose])

  if (!isOpen) return null

  const canSubmit = confirmText.trim() === 'FLATTEN' && !submitting
  const isLive = appMode === 'LIVE'

  const handleFlatten = async (e) => {
    e.preventDefault()
    if (!canSubmit) return
    setSubmitting(true)
    setErrorMsg(null)
    try {
      const res = await fetch(`${getBaseUrl(port)}/api/orders/flatten-all`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reason: 'MANUAL_UI_KILL_SWITCH' }),
        signal: AbortSignal.timeout(15000),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        setErrorMsg(data?.detail || `Flatten request failed (HTTP ${res.status})`)
        return
      }
      addToast?.({
        title: `Emergency Flatten Dispatched (${appMode})`,
        message: data?.status || 'Submitted to central OMS emergency coordinator. Awaiting reconciliation.',
        type: 'warning',
        duration: 8000,
      })
      onClose?.()
    } catch (err) {
      setErrorMsg(String(err?.message || err))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-[180] flex items-center justify-center bg-black/75 backdrop-blur-sm p-4"
      onClick={onClose}
      data-testid="kill-switch-modal-backdrop"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="kill-switch-title"
        className="w-full max-w-md rounded-xl border shadow-2xl font-ui overflow-hidden"
        style={{
          background: 'var(--surface-raised)',
          borderColor: 'var(--tone-loss)',
        }}
        onClick={(e) => e.stopPropagation()}
      >
        <div
          className="flex items-center justify-between px-4 py-3 border-b"
          style={{
            background: 'rgba(244, 63, 94, 0.10)',
            borderColor: 'rgba(244, 63, 94, 0.30)',
          }}
        >
          <div className="flex items-center gap-2">
            <ShieldAlert className="w-4 h-4" style={{ color: 'var(--tone-loss)' }} />
            <h2 id="kill-switch-title" className="text-sm font-bold tracking-wide" style={{ color: 'var(--color-text)' }}>
              Emergency Flatten / Kill-Switch
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close kill-switch dialog"
            className="p-1 rounded hover:bg-white/10 cursor-pointer"
            style={{ color: 'var(--color-muted)' }}
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <form onSubmit={handleFlatten} className="p-4 space-y-3">
          <div className="grid grid-cols-2 gap-2 text-xs font-mono">
            <div className="rounded-lg p-2 border" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}>
              <div className="text-[10px] uppercase" style={{ color: 'var(--color-muted)' }}>Execution Mode</div>
              <div className="font-bold mt-0.5" style={{ color: isLive ? 'var(--tone-loss)' : 'var(--tone-warn)' }}>
                {appMode || 'UNKNOWN'}
              </div>
            </div>
            <div className="rounded-lg p-2 border" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}>
              <div className="text-[10px] uppercase" style={{ color: 'var(--color-muted)' }}>Open Positions</div>
              <div className="font-bold mt-0.5" style={{ color: 'var(--color-text)' }}>
                {loadingStatus ? 'Checking...' : positionCount == null ? 'UNAVAILABLE' : positionCount}
              </div>
            </div>
            <div className="rounded-lg p-2 border" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}>
              <div className="text-[10px] uppercase" style={{ color: 'var(--color-muted)' }}>Open / Pending Orders</div>
              <div className="font-bold mt-0.5" style={{ color: 'var(--color-text)' }}>
                {summary ? `${summary.open || 0} / ${summary.pending || 0}` : '—'}
              </div>
            </div>
            <div className="rounded-lg p-2 border" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}>
              <div className="text-[10px] uppercase" style={{ color: 'var(--color-muted)' }}>UNKNOWN_FREEZE</div>
              <div
                className="font-bold mt-0.5"
                style={{ color: (summary?.unknown_freeze || 0) > 0 ? 'var(--tone-loss)' : 'var(--color-text)' }}
              >
                {summary ? summary.unknown_freeze || 0 : '—'}
              </div>
            </div>
          </div>

          {killswitchState?.status && (
            <div className="text-[11px] font-mono px-2.5 py-1.5 rounded border flex items-center justify-between" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-text-dim)' }}>
              <span>Broker Kill-Switch Feed</span>
              <span className="font-bold">{String(killswitchState.status)}</span>
            </div>
          )}

          <div
            className="flex items-start gap-2 rounded-lg p-2.5 text-[11px] leading-snug border"
            style={{
              background: 'rgba(245, 158, 11, 0.08)',
              borderColor: 'rgba(245, 158, 11, 0.30)',
              color: 'var(--color-text-dim)',
            }}
          >
            <AlertTriangle className="w-4 h-4 flex-shrink-0 mt-0.5" style={{ color: 'var(--tone-warn)' }} />
            <span>
              Dispatches through the central audited OMS coordinator. Pending cancel/exit requests remain{' '}
              <span className="font-mono font-bold">PENDING_RECONCILIATION</span> until broker flatness is confirmed.
              PAPER mode cannot touch real broker accounts.
            </span>
          </div>

          <div>
            <label htmlFor="kill-switch-confirm-input" className="block text-[11px] font-medium mb-1" style={{ color: 'var(--color-muted)' }}>
              Type <span className="font-mono font-bold" style={{ color: 'var(--tone-loss)' }}>FLATTEN</span> to arm emergency exit:
            </label>
            <input
              ref={inputRef}
              id="kill-switch-confirm-input"
              type="text"
              autoComplete="off"
              spellCheck={false}
              value={confirmText}
              onChange={(e) => setConfirmText(e.target.value)}
              placeholder="FLATTEN"
              className="w-full px-3 py-1.5 rounded-lg border font-mono text-xs outline-none"
              style={{
                background: 'var(--surface-inset)',
                borderColor: canSubmit ? 'var(--tone-loss)' : 'var(--border-strong)',
                color: 'var(--color-text)',
              }}
            />
          </div>

          {errorMsg && (
            <div className="text-[11px] font-mono px-2.5 py-1.5 rounded border" style={{ background: 'rgba(244,63,94,0.12)', borderColor: 'var(--tone-loss)', color: 'var(--tone-loss)' }}>
              {errorMsg}
            </div>
          )}

          <div className="flex items-center justify-end gap-2 pt-1">
            <button
              type="button"
              onClick={onClose}
              className="px-3 py-1.5 rounded-lg text-xs font-semibold border cursor-pointer"
              style={{ background: 'var(--surface-overlay)', borderColor: 'var(--border-strong)', color: 'var(--color-text-dim)' }}
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={!canSubmit}
              data-testid="kill-switch-confirm-btn"
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-bold font-mono transition-opacity cursor-pointer disabled:opacity-35 disabled:cursor-not-allowed"
              style={{
                background: 'var(--tone-loss)',
                color: '#fff',
              }}
            >
              {submitting && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
              <span>{submitting ? 'Dispatching...' : `FLATTEN ALL (${appMode || 'UNKNOWN'})`}</span>
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
