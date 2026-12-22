import { useState, useCallback, lazy, Suspense } from 'react'
import { useChatStore } from '../../store/chatStore'
import ErrorCard from '../Cards/ErrorCard'
import ErrorBoundary from '../ErrorBoundary'

// ── Lazy-loaded card registry (split out of eager entry chunk) ─────────────
const QuoteCard = lazy(() => import('../Cards/QuoteCard'))
const AnalysisCard = lazy(() => import('../Cards/AnalysisCard'))
const StreamingAnalysisCard = lazy(() => import('../Cards/StreamingAnalysisCard'))
const BacktestCard = lazy(() => import('../Cards/BacktestCard'))
const FlowsCard = lazy(() => import('../Cards/FlowsCard'))
const MorningBriefCard = lazy(() => import('../Cards/MorningBriefCard'))
const HoldingsCard = lazy(() => import('../Cards/HoldingsCard'))
const MarkdownCard = lazy(() => import('../Cards/MarkdownCard'))
const FundsCard = lazy(() => import('../Cards/FundsCard'))
const ProfileCard = lazy(() => import('../Cards/ProfileCard'))
const OrdersCard = lazy(() => import('../Cards/OrdersCard'))
const AlertsCard = lazy(() => import('../Cards/AlertsCard'))
const OICard = lazy(() => import('../Cards/OICard'))
const PatternsCard = lazy(() => import('../Cards/PatternsCard'))
const GreeksCard = lazy(() => import('../Cards/GreeksCard'))
const ScanCard = lazy(() => import('../Cards/ScanCard'))
const DealsCard = lazy(() => import('../Cards/DealsCard'))
const IVSmileCard = lazy(() => import('../Cards/IVSmileCard'))
const GEXCard = lazy(() => import('../Cards/GEXCard'))
const DeltaHedgeCard = lazy(() => import('../Cards/DeltaHedgeCard'))
const RiskReportCard = lazy(() => import('../Cards/RiskReportCard'))
const WalkForwardCard = lazy(() => import('../Cards/WalkForwardCard'))
const WhatIfCard = lazy(() => import('../Cards/WhatIfCard'))
const StrategyCard = lazy(() => import('../Cards/StrategyCard'))
const DriftCard = lazy(() => import('../Cards/DriftCard'))
const PairsCard = lazy(() => import('../Cards/PairsCard'))
const MemoryCard = lazy(() => import('../Cards/MemoryCard'))
const AuditCard = lazy(() => import('../Cards/AuditCard'))
const TelegramCard = lazy(() => import('../Cards/TelegramCard'))
const ProviderCard = lazy(() => import('../Cards/ProviderCard'))
const PayoffSimulatorCard = lazy(() => import('../Cards/PayoffSimulatorCard'))
const RRGCard = lazy(() => import('../Cards/RRGCard'))
const ForensicCard = lazy(() => import('../Cards/ForensicCard'))
const PositionSizerCard = lazy(() => import('../Cards/PositionSizerCard'))
const FunnelCard = lazy(() => import('../Cards/FunnelCard'))
const MarketStructureCard = lazy(() => import('../Cards/MarketStructureCard'))
const MultibaggerCard = lazy(() => import('../Cards/MultibaggerCard'))
const PositionTrackerCard = lazy(() => import('../Cards/PositionTrackerCard'))
const HighConvictionCard = lazy(() => import('../Cards/HighConvictionCard'))
const BigMoveCard = lazy(() => import('../Cards/BigMoveCard'))
const CouncilCard = lazy(() => import('../Cards/CouncilCard'))
const PersonaCard = lazy(() => import('../Cards/PersonaCard'))
const DefinedRiskSpreadCard = lazy(() => import('../Cards/DefinedRiskSpreadCard'))
const MagicTrendCard = lazy(() => import('../Cards/MagicTrendCard'))
const ThematicBasketsCard = lazy(() => import('../Cards/ThematicBasketsCard'))
const PortfolioDoctorCard = lazy(() => import('../Cards/PortfolioDoctorCard'))
const GlobalMacroCard = lazy(() => import('../Cards/GlobalMacroCard'))

function CardSkeleton({ label = 'Loading card...' }) {
  return (
    <div
      className="rounded-xl border px-3.5 py-2.5 text-[11px] font-mono animate-pulse"
      style={{
        background: 'var(--surface-panel, var(--color-panel))',
        borderColor: 'var(--border-subtle, var(--color-border))',
        color: 'var(--color-muted)',
      }}
    >
      {label}
    </div>
  )
}

function renderCardContent(cardType, data) {
  switch (cardType) {
    case 'quote':              return <QuoteCard data={data} />
    case 'analysis':           return <AnalysisCard data={data} />
    case 'streaming_analysis': return <StreamingAnalysisCard data={data} />
    case 'backtest':           return <BacktestCard data={data} />
    case 'flows':              return <FlowsCard data={data} />
    case 'morning_brief':      return <MorningBriefCard data={data} />
    case 'global_macro':
    case 'global_pulse':
    case 'macro_correlation':
    case 'gift_nifty':         return <GlobalMacroCard data={data} />
    case 'holdings':           return <HoldingsCard data={data} />
    case 'funds':              return <FundsCard data={data} />
    case 'profile':            return <ProfileCard data={data} />
    case 'orders':             return <OrdersCard data={data} />
    case 'alerts':             return <AlertsCard data={data} />
    case 'oi':                 return <OICard data={data} />
    case 'patterns':           return <PatternsCard data={data} />
    case 'greeks':             return <GreeksCard data={data} />
    case 'scan':               return <ScanCard data={data} />
    case 'deals':              return <DealsCard data={data} />
    case 'iv_smile':           return <IVSmileCard data={data} />
    case 'gex':                return <GEXCard data={data} />
    case 'delta_hedge':        return <DeltaHedgeCard data={data} />
    case 'risk_report':        return <RiskReportCard data={data} />
    case 'walkforward':        return <WalkForwardCard data={data} />
    case 'whatif':             return <WhatIfCard data={data} />
    case 'strategy':           return <StrategyCard data={data} />
    case 'payoff':
    case 'payoff_sim':         return <PayoffSimulatorCard initialSymbol={data?.symbol || 'NIFTY'} initialSpot={data?.spot_price || data?.last_price || 0} />
    case 'rrg':
    case 'sector_rotation':    return <RRGCard data={data} />
    case 'forensic':
    case 'forensics':          return <ForensicCard data={data} />
    case 'size':
    case 'position_size':      return <PositionSizerCard data={data} />
    case 'funnel':
    case 'smart_funnel':       return <FunnelCard data={data} />
    case 'structure':
    case 'market_structure':
    case 'smc':                return <MarketStructureCard data={data} />
    case 'multibagger':
    case 'vcp':
    case 'stage2':             return <MultibaggerCard data={data} />
    case 'magic_trend':
    case '3axis':
    case 'super_investor':
    case 'magictrend':         return <MagicTrendCard data={data} />
    case 'thematic_baskets':
    case 'baskets':
    case '100baggers':
    case 'lynch_garp':
    case 'jhunjhunwala_capex':
    case 'canslim_basket':     return <ThematicBasketsCard data={data} />
    case 'portfolio_doctor':
    case 'portfolio_health':
    case 'doctor':             return <PortfolioDoctorCard data={data} />
    case 'lifecycle':
    case 'trade_lifecycle':
    case 'trailing_sl':        return <PositionTrackerCard data={data} />
    case 'top_conviction':
    case 'conviction':
    case 'top10':
    case 'radar':              return <HighConvictionCard data={data} />
    case 'council':
    case 'persona_council':    return <CouncilCard data={data} />
    case 'persona':
    case 'persona_analyze':    return <PersonaCard data={data} />
    case 'spread':
    case 'spreads':
    case 'defined_risk_spread':
    case 'defined_risk_spreads': return <DefinedRiskSpreadCard data={data} />
    case 'big_move':
    case 'bigmove':
    case 'squeeze':            return <BigMoveCard data={data} />
    case 'drift':              return <DriftCard data={data} />
    case 'pairs':              return <PairsCard data={data} />
    case 'memory':             return <MemoryCard data={data} />
    case 'audit':              return <AuditCard data={data} />
    case 'telegram':           return <TelegramCard data={data} />
    case 'provider':           return <ProviderCard data={data} />
    case 'markdown':
    default:                   return <MarkdownCard data={data} />
  }
}


function MessageActions({ text, onRerun }) {
  const [copied, setCopied] = useState(false)
  const [thumbed, setThumbed] = useState(null) // 'up' | 'down' | null

  const handleCopy = useCallback(() => {
    try {
      navigator.clipboard.writeText(text || '')
      setCopied(true)
      setTimeout(() => setCopied(false), 1800)
    } catch {}
  }, [text])

  return (
    <div
      className="message-actions flex items-center gap-1 mt-1.5 opacity-0 group-hover:opacity-100 transition-opacity duration-150"
      style={{ fontSize: '11px' }}
    >
      {/* Copy */}
      <button
        title="Copy message"
        onClick={handleCopy}
        className="flex items-center gap-1 px-2 py-0.5 rounded-md transition-all cursor-pointer"
        style={{
          background: copied ? 'rgba(0,214,143,0.15)' : 'var(--color-elevated)',
          border: '1px solid var(--color-border)',
          color: copied ? 'var(--color-emerald)' : 'var(--color-muted)',
        }}
      >
        {copied ? '✓' : '📋'}
      </button>

      {/* Thumbs up */}
      <button
        title="Helpful"
        onClick={() => setThumbed(thumbed === 'up' ? null : 'up')}
        className="px-2 py-0.5 rounded-md transition-all cursor-pointer"
        style={{
          background: thumbed === 'up' ? 'rgba(0,214,143,0.15)' : 'var(--color-elevated)',
          border: `1px solid ${thumbed === 'up' ? 'rgba(0,214,143,0.4)' : 'var(--color-border)'}`,
          color: thumbed === 'up' ? 'var(--color-emerald)' : 'var(--color-muted)',
        }}
      >
        👍
      </button>

      {/* Thumbs down */}
      <button
        title="Not helpful"
        onClick={() => setThumbed(thumbed === 'down' ? null : 'down')}
        className="px-2 py-0.5 rounded-md transition-all cursor-pointer"
        style={{
          background: thumbed === 'down' ? 'rgba(255,79,123,0.15)' : 'var(--color-elevated)',
          border: `1px solid ${thumbed === 'down' ? 'rgba(255,79,123,0.4)' : 'var(--color-border)'}`,
          color: thumbed === 'down' ? 'var(--color-rose)' : 'var(--color-muted)',
        }}
      >
        👎
      </button>

      {/* Re-run */}
      {onRerun && (
        <button
          title="Re-run analysis"
          onClick={onRerun}
          className="px-2 py-0.5 rounded-md transition-all cursor-pointer"
          style={{
            background: 'var(--color-elevated)',
            border: '1px solid var(--color-border)',
            color: 'var(--color-muted)',
          }}
        >
          🔄
        </button>
      )}
    </div>
  )
}

export default function Message({ message }) {
  const { role, text, cardType, data } = message
  const sendDraft = useChatStore((s) => s.sendDraft)

  if (role === 'user') {
    return (
      <div className="flex justify-end group">
        <div
          className="max-w-lg bg-elevated border border-border rounded-xl px-4 py-2.5 text-text text-sm font-mono relative"
        >
          {text}
          {/* Copy action for user messages (top-right on hover) */}
          <CopyBubble text={text} />
        </div>
      </div>
    )
  }

  if (role === 'error') return <ErrorCard text={text} />

  const handleRerun = text
    ? () => sendDraft(text, { autoSubmit: true })
    : undefined

  return (
    <div className="group">
      <ErrorBoundary title={cardType ? `${cardType.toUpperCase()} Card` : 'Message Content'}>
        <Suspense fallback={<CardSkeleton label={cardType ? `Loading ${cardType}...` : 'Loading card...'} />}>
          {renderCardContent(cardType, data)}
        </Suspense>
      </ErrorBoundary>
      <MessageActions text={text} onRerun={handleRerun} />
    </div>
  )
}

/* Tiny inline copy bubble for user messages */
function CopyBubble({ text }) {
  const [copied, setCopied] = useState(false)
  return (
    <button
      title="Copy"
      onClick={() => {
        try { navigator.clipboard.writeText(text || '') } catch {}
        setCopied(true)
        setTimeout(() => setCopied(false), 1500)
      }}
      className="absolute -top-2 -right-2 w-6 h-6 flex items-center justify-center rounded-full opacity-0 group-hover:opacity-100 transition-opacity text-[10px] cursor-pointer"
      style={{
        background: 'var(--color-elevated)',
        border: '1px solid var(--color-border)',
        color: copied ? 'var(--color-emerald)' : 'var(--color-muted)',
      }}
    >
      {copied ? '✓' : '⎘'}
    </button>
  )
}

