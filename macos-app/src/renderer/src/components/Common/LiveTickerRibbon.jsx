import { useState, useRef, useEffect, memo } from 'react'
import { ChevronLeft, ChevronRight, RefreshCw } from 'lucide-react'
import { useChatStore } from '../../store/chatStore'
import {
  useMarketStore,
  useEnsureMarketStream,
  refreshMarketTickers,
  useSymbolFlashRef,
} from '../../hooks/useRealtimeMarket'

const StreamAgeBadge = memo(function StreamAgeBadge({ connectionState, lastUpdated }) {
  const [tickAgeSec, setTickAgeSec] = useState(0)

  useEffect(() => {
    if (!lastUpdated) return
    const updateAge = () => {
      setTickAgeSec(Math.max(0, Math.round((Date.now() - new Date(lastUpdated).getTime()) / 1000)))
    }
    updateAge()
    const timer = setInterval(updateAge, 1000)
    return () => clearInterval(timer)
  }, [lastUpdated])

  const isStreaming = connectionState === 'live'
  if (!isStreaming) {
    return (
      <div className="flex items-center gap-1" title="Connecting to live stream...">
        <span className="h-1.5 w-1.5 rounded-full animate-pulse" style={{ background: 'var(--tone-warn)' }} />
        <span className="text-[10px] font-bold tracking-wider font-mono uppercase hidden sm:inline" style={{ color: 'var(--tone-warn)' }}>
          WAIT
        </span>
      </div>
    )
  }

  if (tickAgeSec > 8) {
    return (
      <div className="flex items-center gap-1" title={`Stream Stale • No ticks received for ${tickAgeSec}s`}>
        <span className="h-1.5 w-1.5 rounded-full" style={{ background: 'var(--tone-loss)' }} />
        <span className="text-[10px] font-bold font-mono uppercase hidden sm:inline" style={{ color: 'var(--tone-loss)' }}>
          {tickAgeSec}s
        </span>
      </div>
    )
  }
  if (tickAgeSec > 3) {
    return (
      <div className="flex items-center gap-1" title={`Stream Delayed • Last tick ${tickAgeSec}s ago`}>
        <span className="h-1.5 w-1.5 rounded-full animate-pulse" style={{ background: 'var(--tone-warn)' }} />
        <span className="text-[10px] font-bold font-mono uppercase hidden sm:inline" style={{ color: 'var(--tone-warn)' }}>
          {tickAgeSec}s
        </span>
      </div>
    )
  }
  return (
    <div className="flex items-center gap-1" title={`Stream Live • Updated ${lastUpdated ? lastUpdated.toLocaleTimeString() : 'now'}`}>
      <span className="h-1.5 w-1.5 rounded-full" style={{ background: 'var(--tone-profit)' }} />
      <span className="text-[10px] font-bold font-mono uppercase hidden sm:inline" style={{ color: 'var(--tone-profit)' }}>
        LIVE
      </span>
    </div>
  )
})

function formatTickerPrice(val, unit) {
  if (val === null || val === undefined || isNaN(val)) return '—'
  const num = Number(val)
  if (unit === '$') {
    return `$${num.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
  }
  if (unit === 'pts') {
    return `${num.toFixed(2)}`
  }
  return `₹${num.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}

const TickerItem = memo(function TickerItem({ ticker, isSelected, onSelectSymbol }) {
  const flashRef = useSymbolFlashRef(ticker.symbol)
  const isUp = ticker.direction === 'up' || ticker.change_pct > 0
  const isDown = ticker.direction === 'down' || ticker.change_pct < 0
  const changeColor = isUp ? 'var(--tone-profit)' : isDown ? 'var(--tone-loss)' : 'var(--color-muted)'

  return (
    <button
      ref={flashRef}
      type="button"
      onClick={() => onSelectSymbol(ticker.symbol)}
      className={`tick-flash-target flex-shrink-0 flex items-center gap-1.5 px-1.5 h-5 rounded border text-left transition-colors cursor-pointer font-mono text-[10px] whitespace-nowrap ${
        isSelected ? 'ring-2 ring-amber/80' : 'hover:bg-white/5'
      }`}
      style={{
        background: isSelected ? 'var(--surface-overlay)' : 'transparent',
        borderColor: isSelected ? 'var(--tone-warn)' : 'var(--border-hairline)',
      }}
      title={`${ticker.display_name} (${ticker.symbol}) — Click to switch`}
    >
      <span className="font-bold" style={{ color: isSelected ? 'var(--tone-warn)' : 'var(--color-text-dim)' }}>
        {ticker.display_name}
      </span>
      <span className="font-bold" style={{ color: 'var(--color-text)' }}>
        {formatTickerPrice(ticker.ltp, ticker.unit)}
      </span>
      <span className="font-bold" style={{ color: changeColor }}>
        {isUp ? '+' : ''}
        {Number(ticker.change_pct || 0).toFixed(2)}%
      </span>
    </button>
  )
})

/**
 * LiveTickerRibbon — Compact single-line institutional ticker strip (26px).
 * Uses zero-render `useSymbolFlashRef` with anti-ghosting cleanup. Keeps FINNIFTY visible.
 */
export default function LiveTickerRibbon({
  tickers: propTickers = null,
  selectedSymbol = 'NIFTY',
  onSelectSymbol = () => {},
  className = '',
}) {
  useEnsureMarketStream()
  const port = useChatStore((s) => s.port)
  const storeTickers = useMarketStore((s) => s.tickers)
  const connectionState = useMarketStore((s) => s.connectionState)
  const lastUpdated = useMarketStore((s) => s.lastUpdated)

  const [isRefreshing, setIsRefreshing] = useState(false)
  const scrollContainerRef = useRef(null)

  const tickers = propTickers && propTickers.length > 0 ? propTickers : storeTickers
  const loading = tickers.length === 0

  const handleManualRefresh = () => {
    setIsRefreshing(true)
    refreshMarketTickers(port)
    setTimeout(() => setIsRefreshing(false), 500)
  }

  const scrollBy = (delta) => {
    scrollContainerRef.current?.scrollBy({ left: delta, behavior: 'smooth' })
  }

  return (
    <div
      className={`relative z-20 flex items-center gap-1 px-1.5 select-none border-b ${className}`}
      style={{
        height: 'var(--ticker-strip-h, 26px)',
        background: 'var(--surface-base)',
        borderColor: 'var(--border-hairline)',
      }}
      data-testid="live-ticker-ribbon"
    >
      <div className="flex items-center gap-1 pr-1.5 border-r flex-shrink-0" style={{ borderColor: 'var(--border-hairline)' }}>
        <StreamAgeBadge connectionState={connectionState} lastUpdated={lastUpdated} />
        <button
          type="button"
          onClick={handleManualRefresh}
          className="p-0.5 rounded hover:text-text cursor-pointer"
          style={{ color: 'var(--color-muted)' }}
          title="Manual refresh"
          aria-label="Refresh live tickers"
        >
          <RefreshCw className={`w-3 h-3 ${isRefreshing ? 'animate-spin' : ''}`} />
        </button>
      </div>

      <button
        type="button"
        onClick={() => scrollBy(-240)}
        className="hidden md:flex items-center justify-center w-4 h-4 rounded hover:bg-white/10 flex-shrink-0 cursor-pointer"
        style={{ color: 'var(--color-muted)' }}
        aria-label="Scroll left"
      >
        <ChevronLeft className="w-3 h-3" />
      </button>

      <div
        ref={scrollContainerRef}
        className="flex items-center gap-1 overflow-x-auto no-scrollbar scroll-smooth flex-1 min-w-0"
        style={{ scrollbarWidth: 'none', msOverflowStyle: 'none' }}
      >
        {loading ? (
          <span className="text-[10px] font-mono animate-pulse px-1" style={{ color: 'var(--color-muted)' }}>
            Connecting live multi-asset stream...
          </span>
        ) : (
          tickers.map((t) => (
            <TickerItem
              key={t.symbol}
              ticker={t}
              isSelected={Boolean(selectedSymbol && selectedSymbol.toUpperCase() === String(t.symbol || '').toUpperCase())}
              onSelectSymbol={onSelectSymbol}
            />
          ))
        )}
      </div>

      <button
        type="button"
        onClick={() => scrollBy(240)}
        className="hidden md:flex items-center justify-center w-4 h-4 rounded hover:bg-white/10 flex-shrink-0 cursor-pointer"
        style={{ color: 'var(--color-muted)' }}
        aria-label="Scroll right"
      >
        <ChevronRight className="w-3 h-3" />
      </button>
    </div>
  )
}
