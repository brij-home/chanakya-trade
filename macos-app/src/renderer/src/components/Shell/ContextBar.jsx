import { useState, useEffect } from 'react'
import { CandlestickChart, Search, Swords, Zap } from 'lucide-react'
import { useChatStore, getBaseUrl } from '../../store/chatStore'
import { useMarketClock } from '../../hooks/useMarketClock'
import { useMarketSchedule, formatCountdownFromSchedule } from '../../hooks/useMarketSchedule'
import SmartTypeahead from '../Common/SmartTypeahead'
import { fuzzySearchUniverse } from '../../data/universeData'
import { createVisibilityInterval } from '../../utils/visibilityPoll'

/**
 * MarketDynamicsPill — live regime/VIX/CPR/basis pill linking to OpsDeck ('ops').
 */
export function MarketDynamicsPill() {
  const port = useChatStore((s) => s.port)
  const sidecarError = useChatStore((s) => s.sidecarError)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const [dyn, setDyn] = useState(null)
  const [indicators, setIndicators] = useState(null)

  useEffect(() => {
    if (!port || sidecarError) return
    let active = true
    const fetchDyn = async () => {
      try {
        const [resDyn, resInd] = await Promise.allSettled([
          fetch(`${getBaseUrl(port)}/api/market/dynamics?symbol=NIFTY`, {
            signal: AbortSignal.timeout(3000),
          }),
          fetch(`${getBaseUrl(port)}/api/market/indicators?symbol=NIFTY`, {
            signal: AbortSignal.timeout(3000),
          }),
        ])
        if (active) {
          if (resDyn.status === 'fulfilled' && resDyn.value.ok) {
            setDyn(await resDyn.value.json())
          }
          if (resInd.status === 'fulfilled' && resInd.value.ok) {
            const indJson = await resInd.value.json()
            setIndicators(indJson?.indicators || null)
          }
        }
      } catch {
        // Honest degradation: keep pill hidden if telemetry unreachable
      }
    }
    fetchDyn()
    const stopPoll = createVisibilityInterval(fetchDyn, 10000)
    return () => {
      active = false
      stopPoll()
    }
  }, [port, sidecarError])

  if (!dyn) return null

  const phase = dyn.current_phase || 'OFF_MARKET'
  const vix =
    typeof dyn.india_vix === 'number' && Number.isFinite(dyn.india_vix) && dyn.india_vix > 0
      ? dyn.india_vix
      : null

  const phaseColor = phase.includes('CHOP')
    ? 'var(--tone-warn)'
    : phase.includes('CUTOFF') || phase.includes('OFF')
      ? 'var(--color-subtle)'
      : 'var(--tone-profit)'

  const basis = indicators?.futures_basis
  const cpr = indicators?.cpr_regime ? indicators.cpr_regime.replace('_CPR', '') : null

  return (
    <button
      type="button"
      onClick={() => setActiveView('ops')}
      className="flex items-center gap-1.5 px-2 py-0.5 rounded border text-[10px] font-mono font-bold transition-colors cursor-pointer select-none no-drag"
      style={{
        background: 'var(--surface-inset)',
        borderColor: 'var(--border-hairline)',
        color: phaseColor,
      }}
      title={`Market Dynamics: ${phase} | VIX: ${vix != null ? vix.toFixed(1) : 'UNAVAILABLE'}${cpr ? ` | CPR: ${cpr}` : ''}${basis != null ? ` | Fut Basis: ${basis > 0 ? '+' : ''}${basis.toFixed(1)} pts` : ''} (Click to open OpsDeck)`}
    >
      <span className="w-1.5 h-1.5 rounded-full" style={{ background: phaseColor }} />
      <span>{phase.replace(/_/g, ' ')}</span>
      <span className="opacity-30">|</span>
      <span style={{ color: 'var(--color-text)' }}>VIX {vix != null ? vix.toFixed(1) : '—'}</span>
      {cpr && (
        <>
          <span className="opacity-30">|</span>
          <span style={{ color: 'var(--tone-warn)' }}>CPR {cpr}</span>
        </>
      )}
      {basis != null && (
        <>
          <span className="opacity-30">|</span>
          <span style={{ color: basis >= 0 ? 'var(--tone-profit)' : 'var(--tone-loss)' }}>
            Basis {basis > 0 ? '+' : ''}{Math.round(basis)}
          </span>
        </>
      )}
    </button>
  )
}

export function HorizonSwitcher() {
  const horizon = useChatStore((s) => s.horizon)
  const toggleHorizon = useChatStore((s) => s.toggleHorizon)
  const isIntraday = horizon === 'INTRADAY'

  return (
    <button
      type="button"
      onClick={toggleHorizon}
      className="flex items-center gap-1 px-2 h-6 rounded border text-[10px] font-mono font-bold transition-colors cursor-pointer select-none no-drag"
      style={{
        background: isIntraday ? 'rgba(245, 158, 11, 0.12)' : 'rgba(56, 189, 248, 0.12)',
        borderColor: isIntraday ? 'rgba(245, 158, 11, 0.40)' : 'rgba(56, 189, 248, 0.40)',
        color: isIntraday ? 'var(--tone-warn)' : 'var(--tone-info)',
      }}
      title={`Trading Horizon: ${horizon} — Click to toggle Intraday / Swing`}
      aria-label={`Trading Horizon: ${horizon}`}
    >
      <span>{horizon}</span>
    </button>
  )
}

/**
 * MarketClock — Schedule-driven IST clock (uses GET /api/market/schedule, zero hardcoded cutoffs).
 */
export function MarketClock() {
  const [time, setTime] = useState(() => new Date())
  const { status } = useMarketClock()
  const schedule = useMarketSchedule()

  useEffect(() => {
    const t = setInterval(() => setTime(new Date()), 1000)
    return () => clearInterval(t)
  }, [])

  const istStr = time.toLocaleTimeString('en-IN', {
    timeZone: 'Asia/Kolkata',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
  const info = formatCountdownFromSchedule(schedule, time)
  const statusColor =
    info.tone === 'profit' || status === 'open'
      ? 'var(--tone-profit)'
      : info.tone === 'warn' || status === 'pre-open'
        ? 'var(--tone-warn)'
        : 'var(--color-muted)'

  return (
    <div
      className="hidden md:flex items-center gap-1.5 px-2 h-6 rounded border font-mono text-[10px] no-drag"
      style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}
    >
      <span className="font-bold" style={{ color: statusColor }}>{info.phaseLabel}</span>
      <span className="font-semibold" style={{ color: 'var(--color-text)' }}>{istStr} IST</span>
      {info.countdown && <span style={{ color: 'var(--color-muted)' }}>{info.countdown}</span>}
    </div>
  )
}

/**
 * ContextBar — optional slim contextual bar (kept clean for views/tests that import it directly).
 */
export default function ContextBar({ selectedSymbol, onSymbolChange }) {
  const activeView = useChatStore((s) => s.activeView)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const sendDraft = useChatStore((s) => s.sendDraft)
  const [searchQuery, setSearchQuery] = useState('')
  const [showTypeahead, setShowTypeahead] = useState(false)
  const [typeaheadIdx, setTypeaheadIdx] = useState(0)

  if (!['terminal', 'debate', 'options'].includes(activeView)) return null

  return (
    <div
      className="no-drag flex items-center gap-2 px-2 py-0.5 border-b flex-shrink-0 flex-wrap"
      style={{
        background: 'var(--surface-base)',
        borderColor: 'var(--border-hairline)',
        minHeight: '28px',
      }}
    >
      <div className="relative z-50 flex-shrink-0">
        <div
          className="flex items-center gap-1.5 px-2 h-6 rounded border text-xs"
          style={{
            background: 'var(--surface-inset)',
            borderColor: searchQuery ? 'var(--tone-warn)' : 'var(--border-hairline)',
          }}
        >
          <Search className="w-3 h-3" style={{ color: 'var(--tone-warn)' }} />
          <input
            type="text"
            placeholder={selectedSymbol || 'Search symbol…'}
            value={searchQuery}
            onChange={(e) => {
              setSearchQuery(e.target.value)
              setShowTypeahead(true)
              setTypeaheadIdx(0)
            }}
            onFocus={() => setShowTypeahead(true)}
            onKeyDown={(e) => {
              const items = fuzzySearchUniverse(searchQuery, selectedSymbol, 8).filter((r) => r.type === 'symbol')
              if (e.key === 'ArrowDown') {
                e.preventDefault()
                setTypeaheadIdx((p) => (p + 1) % Math.max(items.length, 1))
              }
              if (e.key === 'ArrowUp') {
                e.preventDefault()
                setTypeaheadIdx((p) => (p - 1 + Math.max(items.length, 1)) % Math.max(items.length, 1))
              }
              if (e.key === 'Enter' && items.length) {
                e.preventDefault()
                onSymbolChange?.(items[typeaheadIdx]?.symbol || items[0]?.symbol)
                setSearchQuery('')
                setShowTypeahead(false)
              }
              if (e.key === 'Escape') setShowTypeahead(false)
            }}
            className="w-28 bg-transparent font-mono font-bold uppercase outline-none text-[11px]"
            style={{ color: 'var(--color-text)' }}
          />
        </div>

        <SmartTypeahead
          query={searchQuery}
          activeSymbol={selectedSymbol}
          isOpen={showTypeahead && searchQuery.length > 0}
          onSelect={(item) => {
            onSymbolChange?.(item.symbol)
            setSearchQuery('')
            setShowTypeahead(false)
          }}
          onClose={() => setShowTypeahead(false)}
          mode="symbols_only"
          position="below"
          selectedIndex={typeaheadIdx}
          setSelectedIndex={setTypeaheadIdx}
        />
      </div>

      <MarketDynamicsPill />

      {activeView === 'options' && (
        <div className="flex items-center gap-1.5 flex-shrink-0">
          <button
            type="button"
            onClick={() => setActiveView('charts')}
            className="hidden sm:flex items-center gap-1 px-2 h-6 rounded text-[10px] font-bold font-mono border cursor-pointer"
            style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}
          >
            <CandlestickChart className="w-3 h-3" />
            <span>Charts</span>
          </button>
          <button
            type="button"
            onClick={() => {
              sendDraft?.(`analyze ${selectedSymbol || 'NIFTY'}`)
              setActiveView('debate')
            }}
            className="hidden md:flex items-center gap-1 px-2 h-6 rounded text-[10px] font-bold font-mono border cursor-pointer"
            style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}
          >
            <Swords className="w-3 h-3" />
            <span>Debate</span>
          </button>
        </div>
      )}

      {activeView === 'debate' && (
        <button
          type="button"
          onClick={() => setActiveView('options')}
          className="hidden sm:flex items-center gap-1 px-2 h-6 rounded text-[10px] font-bold font-mono border cursor-pointer"
          style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}
        >
          <Zap className="w-3 h-3" />
          <span>Options</span>
        </button>
      )}
    </div>
  )
}
