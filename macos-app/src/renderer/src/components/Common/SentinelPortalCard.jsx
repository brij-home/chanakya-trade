import { createPortal } from 'react-dom'

/**
 * SentinelPortalCard — Viewport-clamped, opaque hover card for Order Flow Sentinel cells.
 * Prevents table overflow clipping while guaranteeing full legibility.
 */
export default function SentinelPortalCard({ hoveredSentinel }) {
  if (!hoveredSentinel || typeof document === 'undefined') return null
  const { intel, rect } = hoveredSentinel
  if (!intel) return null

  const isBull = intel.bias === 'BULLISH'
  const isBear = intel.bias === 'BEARISH'
  const isCaution = intel.bias === 'CAUTION_BEAR' || intel.bias === 'CAUTION'

  const cardWidth = 340
  const viewportWidth = typeof window !== 'undefined' ? window.innerWidth : 1920
  const viewportHeight = typeof window !== 'undefined' ? window.innerHeight : 1080

  const rectTop = rect ? rect.top || 120 : 120
  const rectBottom = rect ? rect.bottom || 160 : 160
  const rectRight = rect ? rect.right || 400 : 400

  const spaceBelow = viewportHeight - rectBottom
  const spaceAbove = rectTop
  const preferBelow = spaceBelow >= 220 || spaceBelow >= spaceAbove

  const style = {
    position: 'fixed',
    width: `${cardWidth}px`,
    zIndex: 99999,
    backgroundColor: '#0d1527',
    boxShadow: '0 25px 50px -12px rgba(0, 0, 0, 0.95), 0 0 0 1px rgba(51, 65, 85, 0.8)',
  }

  if (preferBelow) {
    const topPos = Math.max(12, Math.min(rectBottom + 6, viewportHeight - 120))
    style.top = `${Math.round(topPos)}px`
    style.maxHeight = `${Math.max(160, viewportHeight - topPos - 16)}px`
  } else {
    const bottomPos = Math.max(12, Math.min(viewportHeight - rectTop + 6, viewportHeight - 120))
    style.bottom = `${Math.round(bottomPos)}px`
    style.maxHeight = `${Math.max(160, rectTop - 18)}px`
  }

  let leftPos = rectRight - cardWidth
  leftPos = Math.max(16, Math.min(leftPos, viewportWidth - cardWidth - 16))
  style.left = `${Math.round(leftPos)}px`

  return createPortal(
    <div
      data-testid="sentinel-portal-card"
      className="p-3.5 rounded-xl border border-slate-700/80 text-left pointer-events-none overflow-y-auto"
      style={style}
    >
      <div className="flex items-center justify-between pb-2 mb-2 border-b border-slate-700/80">
        <span
          className={`text-[11px] font-black uppercase tracking-wider ${
            isBull
              ? 'text-emerald-400'
              : isCaution
                ? 'text-amber-400'
                : isBear
                  ? 'text-rose-400'
                  : 'text-cyan-400'
          }`}
        >
          {intel.badge || 'SENTINEL INTEL'}
        </span>
        <span className="text-[11px] font-mono px-2 py-0.5 rounded border border-slate-700 text-slate-300 bg-slate-900/90 font-bold">
          {intel.tag || 'ORDER FLOW'}
        </span>
      </div>

      <p className="text-[11px] text-slate-200 font-medium leading-relaxed mb-2.5 font-sans">
        {intel.meaning}
      </p>

      {intel.decision && (
        <div
          className={`p-2.5 rounded-lg border text-[10px] font-mono leading-normal bg-slate-950 ${
            isBull
              ? 'border-emerald-500/40 text-emerald-300'
              : isCaution
                ? 'border-amber-500/40 text-amber-300'
                : isBear
                  ? 'border-rose-500/40 text-rose-300'
                  : 'border-slate-700 text-slate-200'
          }`}
        >
          <span className="block text-[11px] uppercase tracking-wider text-slate-400 font-bold mb-1 font-mono">
            🎯 Trading Decision Blueprint:
          </span>
          <span className="text-slate-100 font-semibold">{intel.decision}</span>
        </div>
      )}
    </div>,
    document.body
  )
}
