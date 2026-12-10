import { useState, useEffect, useRef, useMemo } from 'react'
import { createPortal } from 'react-dom'
import { useChatStore } from '../../store/chatStore'
import { useAPI } from '../../hooks/useAPI'
import PayoffSimulatorCard from '../Cards/PayoffSimulatorCard'
import DefinedRiskOptimizerModal from '../Cards/DefinedRiskOptimizerModal'
import ConvictionScoreCard from '../Cards/ConvictionScoreCard'
import { getSymbolExchange, resolveInstrument } from '../../data/universeData'
import Tooltip, { HelpHint } from '../UI/Tooltip'

// Canonical NSE/BSE index contract lot sizes (SSOT mirror of market.instruments.STANDARD_LOT_SIZES)
const CANONICAL_INDEX_LOTS = {
  NIFTY: 65,
  NIFTY50: 65,
  BANKNIFTY: 30,
  FINNIFTY: 60,
  MIDCPNIFTY: 120,
  SENSEX: 20,
  BANKEX: 30,
}

function getCanonicalLotSize(underlying, serverLotSize = null) {
  if (serverLotSize && Number(serverLotSize) > 0) return Number(serverLotSize)
  const clean = String(underlying || '').toUpperCase().replace(/^(NSE:|BSE:|NFO:|BFO:|MCX:)/, '').trim()
  const inst = resolveInstrument(clean)
  if (inst?.lotSize && Number(inst.lotSize) > 0) return Number(inst.lotSize)
  return CANONICAL_INDEX_LOTS[clean] || 1
}

function estimateBreakevenWinProb(spot, beLow, beHigh, ivPct, dteDays, mode = 'ABOVE') {
  const S = Number(spot)
  const sigma = Math.max(0.05, (Number(ivPct) || 14) / 100)
  const T = Math.max(1 / 365, (Number(dteDays) || 4) / 365)
  const r = 0.065
  const sqrtT = Math.sqrt(T)
  if (!S || S <= 0) return null
  const probAbove = (K) => {
    if (!K || K <= 0) return null
    const d2 = (Math.log(S / K) + (r - 0.5 * sigma * sigma) * T) / (sigma * sqrtT)
    return normalCDF(d2)
  }
  let p = null
  if (mode === 'ABOVE') {
    p = probAbove(beLow)
  } else if (mode === 'BELOW') {
    const pa = probAbove(beLow)
    p = pa != null ? 1 - pa : null
  } else if (mode === 'BETWEEN') {
    const pLow = probAbove(beLow)
    const pHigh = probAbove(beHigh)
    if (pLow != null && pHigh != null) p = Math.max(0, pLow - pHigh)
  }
  if (p == null || Number.isNaN(p)) return null
  return Math.max(5, Math.min(95, Math.round(p * 100)))
}

// Cumulative standard normal distribution for Greeks
function normalCDF(x) {
  const t = 1 / (1 + 0.2316419 * Math.abs(x))
  const d = 0.3989422804014327 * Math.exp((-x * x) / 2)
  const p = d * t * (0.319381530 + t * (-0.356563782 + t * (1.781477937 + t * (-1.821255978 + t * 1.330274429))))
  return x > 0 ? 1 - p : p
}

function normalPDF(x) {
  return Math.exp(-0.5 * x * x) / Math.sqrt(2 * Math.PI)
}

function calculateGreeks(spot, strike, ivPct, isCall = true, daysToExpiry = 4, r = 0.065) {
  const S = Number(spot)
  const K = Number(strike)
  if (!S || S <= 0 || !K || K <= 0) {
    return {
      callDelta: '—',
      putDelta: '—',
      gamma: '—',
      vega: '—',
      callTheta: '—',
      putTheta: '—',
    }
  }
  const cleanIv = parseFloat(String(ivPct || '').replace(/[^0-9.-]/g, ''))
  if (!cleanIv || cleanIv <= 0) {
    return {
      callDelta: '—',
      putDelta: '—',
      gamma: '—',
      vega: '—',
      callTheta: '—',
      putTheta: '—',
    }
  }
  const sigma = Math.max(0.01, cleanIv / 100)
  const T = Math.max(1 / 365, (daysToExpiry || 4) / 365)
  const sqrtT = Math.sqrt(T)

  const d1 = (Math.log(S / K) + (r + (sigma * sigma) / 2) * T) / (sigma * sqrtT)
  const d2 = d1 - sigma * sqrtT

  const callDelta = normalCDF(d1)
  const putDelta = callDelta - 1
  const gamma = normalPDF(d1) / (S * sigma * sqrtT)
  const vega = (S * sqrtT * normalPDF(d1)) / 100
  const thetaCall = (-(S * normalPDF(d1) * sigma) / (2 * sqrtT) - r * K * Math.exp(-r * T) * normalCDF(d2)) / 365
  const thetaPut = (-(S * normalPDF(d1) * sigma) / (2 * sqrtT) + r * K * Math.exp(-r * T) * normalCDF(-d2)) / 365

  return {
    callDelta: Math.max(0, Math.min(1, callDelta)).toFixed(2),
    putDelta: Math.max(-1, Math.min(0, putDelta)).toFixed(2),
    gamma: (gamma * 100).toFixed(3),
    vega: vega.toFixed(2),
    callTheta: thetaCall.toFixed(1),
    putTheta: thetaPut.toFixed(1),
  }
}

function BlastActionPopover({
  blastData,
  underlying,
  spot,
  resolvedExchange,
  onClose,
  onOpenOrderTicket,
  onSendTelegram,
  onSendCopilot,
}) {
  if (!blastData) return null
  const isCall = blastData.option_type === 'CE'
  const flame = isCall ? '🔥' : '🚨'

  return (
    <div
      className="p-3.5 rounded-2xl shadow-modal font-mono border max-w-sm w-full animate-in fade-in zoom-in-95 duration-150 text-text bg-panel"
      style={{
        borderColor: isCall ? 'rgba(34, 211, 238, 0.6)' : 'rgba(244, 63, 94, 0.6)',
        boxShadow: isCall ? '0 12px 48px -8px rgba(6, 182, 212, 0.35)' : '0 12px 48px -8px rgba(244, 63, 94, 0.35)',
      }}
      onClick={(e) => e.stopPropagation()}
    >
      {/* Popover Header */}
      <div className="flex items-start justify-between border-b border-border/60 pb-2 mb-2">
        <div>
          <div className="flex items-center gap-1.5 mb-0.5">
            <span className="text-base animate-pulse">{flame}</span>
            <span
              className={`text-[11px] font-black px-1.5 py-0.5 rounded tracking-wide ${
                isCall
                  ? 'bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30'
                  : 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30'
              }`}
            >
              {blastData.action_recommendation || (isCall ? 'BUY CALL (MOMENTUM)' : 'BUY PUT (BREAKDOWN)')}
            </span>
            <span className="text-[11px] font-bold text-amber-700 dark:text-amber bg-amber-500/15 border border-amber-500/30 px-1.5 py-0.5 rounded">
              Score {blastData.score}/100
            </span>
          </div>
          <h3 className="text-xs font-black text-text flex items-center gap-1">
            {blastData.action_title || blastData.contract}
          </h3>
          <p className="text-[10px] text-muted font-ui mt-0.5 leading-snug">
            {blastData.blast_reason}
          </p>
        </div>
        <button
          onClick={onClose}
          className="text-muted hover:text-text p-1 text-xs cursor-pointer rounded-lg hover:bg-surface ml-1 transition-colors"
          title="Close Popover"
        >
          ✕
        </button>
      </div>

      {/* Actionable Profit Blueprint Matrix */}
      <div className="grid grid-cols-2 gap-1.5 mb-2 bg-surface/80 dark:bg-surface/50 p-2.5 rounded-xl border border-border/60 text-[11px]">
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Entry Zone</span>
          <span className="font-extrabold text-emerald-600 dark:text-emerald-400 text-xs">
            {blastData.entry_range || `₹${blastData.bid} – ₹${blastData.ask}`}
          </span>
        </div>
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Invalidation SL</span>
          <span className="font-extrabold text-rose-600 dark:text-rose-400 text-xs">
            ₹{blastData.stop_loss || '—'} <span className="text-[11px] font-normal opacity-75">({blastData.stop_loss_pct || '-25%'})</span>
          </span>
        </div>
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Target 1 (1.5R Scalp)</span>
          <span className="font-extrabold text-cyan-700 dark:text-cyan-300 text-xs">
            ₹{blastData.target_1 || '—'} <span className="text-[11px] font-normal opacity-75">({blastData.target_1_pct || '+35%'})</span>
          </span>
        </div>
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Target 2 (2.5R Runner)</span>
          <span className="font-extrabold text-amber-700 dark:text-amber text-xs">
            ₹{blastData.target_2 || '—'} <span className="text-[11px] font-normal opacity-75">({blastData.target_2_pct || '+65%'})</span>
          </span>
        </div>
      </div>

      {/* Trader Execution Playbook */}
      <div className="space-y-1.5 text-[10px] mb-2.5 bg-surface/90 dark:bg-black/30 p-2.5 rounded-xl border border-border/60 font-ui leading-tight">
        <div className="flex items-start gap-1.5">
          <span className="text-emerald-600 dark:text-emerald-400 font-bold shrink-0">🟢 BUY:</span>
          <span className="text-text/90">{blastData.when_to_buy || `Enter on Ask/Retest while Spot holds support`}</span>
        </div>
        <div className="flex items-start gap-1.5">
          <span className="text-amber-600 dark:text-amber font-bold shrink-0">🟡 WAIT:</span>
          <span className="text-text/80">{blastData.when_to_wait || `DO NOT CHASE if premium spiked > 15%`}</span>
        </div>
        <div className="flex items-start gap-1.5">
          <span className="text-cyan-600 dark:text-cyan-400 font-bold shrink-0">💰 PROFIT:</span>
          <span className="text-text/90 font-semibold">{blastData.profit_rule || `Take 50% off at T1 and trail SL to Cost`}</span>
        </div>
      </div>

      {/* Action Buttons */}
      <div className="flex items-center gap-1.5 pt-0.5">
        <button
          onClick={() => {
            const rawPrice = Number(blastData.ask || blastData.bid || blastData.premium || 0)
            const resolvedLotSize = getCanonicalLotSize(underlying, blastData.lot_size)
            const cleanSym = String(blastData.contract || `${underlying} ${blastData.strike} ${blastData.option_type}`).replace(/\s+/g, ' ').trim()
            onOpenOrderTicket &&
              onOpenOrderTicket({
                symbol: cleanSym,
                exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                price: rawPrice > 0 ? rawPrice : 100.0,
                orderType: 'BUY',
                side: 'BUY',
                action: 'BUY',
                stopLoss: Number(blastData.stop_loss || (rawPrice * 0.75).toFixed(2)),
                target: Number(blastData.target_1 || (rawPrice * 1.35).toFixed(2)),
                lotSize: resolvedLotSize,
                qty: resolvedLotSize,
                product: 'NRML',
                expiry: blastData.expiry || blastData.expiry_date || '',
              })
            onClose && onClose()
          }}
          className={`flex-1 py-1.5 px-2.5 rounded-lg font-extrabold text-[10px] transition-all cursor-pointer flex items-center justify-center gap-1 shadow-xs ${
            isCall
              ? 'bg-gradient-to-r from-cyan-500 to-cyan-600 text-white hover:brightness-105 active:scale-98'
              : 'bg-gradient-to-r from-rose-500 to-rose-600 text-white hover:brightness-105 active:scale-98'
          }`}
        >
          <span>🚀</span> Stage BUY Order
        </button>

        <button
          onClick={() => onSendTelegram && onSendTelegram(blastData)}
          className="px-2.5 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/70 text-text hover:text-amber text-[10px] font-bold transition-all cursor-pointer flex items-center gap-1 shrink-0"
          title="Send actionable alert to Telegram"
        >
          <span>📲</span> Telegram
        </button>

        <button
          onClick={() => {
            onSendCopilot && onSendCopilot(blastData)
            onClose && onClose()
          }}
          className="px-2.5 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/70 text-text hover:text-cyan-600 dark:hover:text-cyan-400 text-[10px] font-bold transition-all cursor-pointer flex items-center gap-1 shrink-0"
          title="Analyze in Copilot Chat"
        >
          <span>💬</span> Copilot
        </button>
      </div>
    </div>
  )
}

export default function OptionsDeskView({
  onOpenOrderTicket,
  selectedSymbol = 'NIFTY',
  onSelectSymbol = null,
}) {
  const { call } = useAPI()
  const sendDraft = useChatStore((s) => s.sendDraft)
  const [underlying, setUnderlying] = useState(selectedSymbol || 'NIFTY')
  const [selectedExpiry, setSelectedExpiry] = useState('')
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [fetchError, setFetchError] = useState(null)
  const [isLiveActive, setIsLiveActive] = useState(true)
  const [lastUpdated, setLastUpdated] = useState(null)
  const [isRefreshing, setIsRefreshing] = useState(false)
  const [isPayoffModalOpen, setIsPayoffModalOpen] = useState(false)
  const [simulatorOverride, setSimulatorOverride] = useState(null)
  const [isSpreadsOptimizerOpen, setIsSpreadsOptimizerOpen] = useState(false)
  const [activeBlastPopover, setActiveBlastPopover] = useState(null)

  // Auto-dismiss Blast popover on scroll or resize to prevent viewport detachment
  useEffect(() => {
    if (!activeBlastPopover) return
    const handleScrollDismiss = () => {
      setActiveBlastPopover(null)
    }
    window.addEventListener('scroll', handleScrollDismiss, true)
    window.addEventListener('resize', handleScrollDismiss)
    return () => {
      window.removeEventListener('scroll', handleScrollDismiss, true)
      window.removeEventListener('resize', handleScrollDismiss)
    }
  }, [activeBlastPopover])
  const [telegramStatus, setTelegramStatus] = useState(null)
  const [strikeFilter, setStrikeFilter] = useState('ATM_10')
  const [chainSort, setChainSort] = useState('strike_asc')
  const [chainPage, setChainPage] = useState(1)
  const [chainPageSize, setPageSize] = useState(25) // Default 25 so ATM window (±10 = 21 strikes) is fully visible centered
  const [chainViewMode, setChainViewMode] = useState('STANDARD') // 'STANDARD' | 'GREEKS'
  const [showVisualBars, setShowVisualBars] = useState(true)
  const [deskPosScale, setDeskPosScale] = useState(1)
  const [showDeskWhy, setShowDeskWhy] = useState(false)
  const [showConvictionDrawer, setShowConvictionDrawer] = useState(false)
  const [showVolModels, setShowVolModels] = useState(false)
  const [isDecisionMatrixCompact, setIsDecisionMatrixCompact] = useState(false)

  const [customSymbolInput, setCustomSymbolInput] = useState('')
  const [showSymbolSearch, setShowSymbolSearch] = useState(false)

  // Synchronize with external selectedSymbol prop
  useEffect(() => {
    if (selectedSymbol && selectedSymbol !== underlying) {
      setUnderlying(selectedSymbol)
      setSelectedExpiry('')
    }
  }, [selectedSymbol])

  const handleSelectSymbol = (sym) => {
    if (!sym) return
    const clean = String(sym).trim().toUpperCase().replace(/^(NSE:|BSE:|MCX:|CDS:)/i, '')
    setUnderlying(clean)
    setSelectedExpiry('')
    setShowSymbolSearch(false)
    setCustomSymbolInput('')
    if (onSelectSymbol) {
      onSelectSymbol(clean)
    }
  }

  const resolvedExchange = data?.exchange || getSymbolExchange(underlying)

  const atmRowRef = useRef(null)
  const tableContainerRef = useRef(null)
  const inFlightRef = useRef(false)

  const fetchGex = async (isSilent = false) => {
    if (inFlightRef.current) return
    inFlightRef.current = true
    try {
      if (!isSilent && !data) setLoading(true)
      else setIsRefreshing(true)
      const res = await call('/skills/gex_snapshot', {
        underlying,
        expiry: selectedExpiry || undefined,
      })
      const snapshot = res?.data ?? res
      if (snapshot) {
        setData(snapshot)
        setFetchError(null)
        setLastUpdated(new Date())
        if (!selectedExpiry && snapshot.expiry) {
          setSelectedExpiry(snapshot.expiry)
        }
      }
    } catch (err) {
      console.error('Failed to load GEX snapshot:', err)
      setFetchError(err?.message || 'Failed to connect to options chain feed')
    } finally {
      inFlightRef.current = false
      setLoading(false)
      setIsRefreshing(false)
    }
  }

  // Initial & underlying/expiry change fetch
  useEffect(() => {
    fetchGex(false)
  }, [underlying, selectedExpiry])

  // Real-time background auto-update with sequential tail-polling (never stacks requests)
  useEffect(() => {
    if (!isLiveActive) return
    let timeoutId = null
    let cancelled = false

    const isMarketOpen = data ? Boolean(data.is_market_open) : true
    const pollIntervalMs = isMarketOpen ? 5000 : 30000

    const scheduleNextPoll = () => {
      if (cancelled) return
      timeoutId = setTimeout(async () => {
        if (cancelled) return
        if (typeof document === 'undefined' || !document.hidden) {
          await fetchGex(true)
        }
        scheduleNextPoll()
      }, pollIntervalMs)
    }

    scheduleNextPoll()

    return () => {
      cancelled = true
      if (timeoutId) clearTimeout(timeoutId)
    }
  }, [underlying, selectedExpiry, isLiveActive, data?.is_market_open])

  const handleSendTelegramBlast = async (blastData) => {
    if (!blastData) return
    try {
      setTelegramStatus({ status: 'loading', msg: `Sending ${blastData.contract} alert to Telegram...` })
      const res = await call(
        '/skills/telegram_blast',
        {
          blast_data: blastData,
          underlying,
          spot: data?.spot_price || 0,
        },
        { method: 'POST' }
      )
      if (res?.data?.status === 'sent' || res?.status === 'ok') {
        setTelegramStatus({ status: 'success', msg: `✅ ${blastData.contract} alert sent to Telegram!` })
      } else {
        const reason = res?.data?.reason || res?.detail || 'Telegram bot token or chat ID not configured in .env'
        setTelegramStatus({ status: 'warning', msg: `⚠️ ${reason}` })
      }
    } catch (err) {
      setTelegramStatus({ status: 'error', msg: `❌ Telegram push error: ${err.message}` })
    }
    setTimeout(() => setTelegramStatus(null), 6000)
  }

  const handleOpenBlastPopover = (blastData, el) => {
    if (!blastData || !el) return
    const rect = el.getBoundingClientRect()
    setActiveBlastPopover({
      data: blastData,
      x: Math.min(window.innerWidth - 410, Math.max(16, rect.left - 120)),
      y: Math.max(60, Math.min(window.innerHeight - 440, rect.top - 200)),
    })
  }

  const isMarketOpen = data?.is_market_open !== undefined ? Boolean(data.is_market_open) : (data?.data_state !== 'OFF_MARKET')
  const spot = data?.spot_price || 0
  const spotChange = data?.spot_change || '0.00'
  const spotChangePct = data?.spot_change_pct || '0.00%'
  const spotIsPositive = data?.spot_is_positive ?? (!String(spotChange).startsWith('-'))
  const dataState = data?.data_state || (data ? (isMarketOpen ? 'LIVE' : 'OFF_MARKET') : 'LOADING')
  const isBrokerFeed = Boolean(
    data?.is_broker ||
    ['fyers', 'zerodha', 'angelone', 'shoonya', 'mstock', 'mock'].includes(String(data?.data_source || '').toLowerCase()) ||
    data?.source === 'BROKER_REST'
  )
  const isRealtime = Boolean(data?.is_realtime && dataState === 'LIVE' && isMarketOpen)
  const isScraperFeed = !isBrokerFeed && (dataState === 'DELAYED' || String(data?.data_source || '').toLowerCase().includes('scraper'))
  const dataSource = data?.data_source || (isBrokerFeed ? 'fyers' : (isRealtime ? 'broker' : 'fallback'))
  const sourceLabel = data?.source_label || (
    isRealtime
      ? `${dataSource.toUpperCase()} Direct Feed`
      : !isMarketOpen
      ? `${dataSource.toUpperCase()} Settled EOD (Market Closed)`
      : 'Exchange Scraper (~15m Delayed)'
  )

  const handleStageOptionOrder = ({ strike, type, action, price, blastData = null }) => {
    if (!onOpenOrderTicket) return
    const cleanUnderlying = String(underlying || '').trim().replace(/\s+/g, ' ')
    const cleanStrike = String(strike || '').trim()
    const cleanSymbol = `${cleanUnderlying} ${cleanStrike} ${type}`.replace(/\s+/g, ' ').trim()
    const resolvedLotSize = getCanonicalLotSize(underlying, data?.lot_size ?? deltaHedge?.lot_size)

    const validPrice = Number(price) > 0 ? Number(price) : 100.0
    const isBuy = action === 'BUY'

    let computedSL = null
    let computedTarget = null

    if (blastData?.stop_loss && Number(blastData.stop_loss) > 0) {
      computedSL = Number(blastData.stop_loss)
    } else {
      computedSL = isBuy ? Number((validPrice * 0.75).toFixed(2)) : Number((validPrice * 1.25).toFixed(2))
    }

    if (blastData?.target_1 && Number(blastData.target_1) > 0) {
      computedTarget = Number(blastData.target_1)
    } else {
      const unitRisk = Math.max(1.0, Math.abs(validPrice - computedSL))
      computedTarget = isBuy
        ? Number((validPrice + unitRisk * 3.0).toFixed(2))
        : Number(Math.max(0.05, validPrice - unitRisk * 3.0).toFixed(2))
    }

    onOpenOrderTicket({
      symbol: cleanSymbol,
      exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
      price: validPrice,
      orderType: action,
      side: action,
      action: action,
      stopLoss: computedSL,
      target: computedTarget,
      lotSize: resolvedLotSize,
      qty: resolvedLotSize,
      product: 'NRML',
      expiry: selectedExpiry || data?.expiry || undefined,
    })
  }
  const asOfTime = data?.as_of_display || data?.time || (lastUpdated ? lastUpdated.toLocaleTimeString('en-IN') + ' IST' : '')
  const brokerNote = data?.note || ''
  const blastRadar = data?.blast_radar || []
  const convictionScore = data?.conviction_score || null
  const gexProfile = data?.gex_profile || []
  const deltaHedge = data?.delta_hedge
  const ivSkew = data?.iv_skew || []
  const optionsChain = data?.options_chain || []
  const expiries = data?.expiries && data.expiries.length > 0 ? data.expiries : ['Current Expiry']
  const pcr = data?.pcr != null ? Number(data.pcr).toFixed(2) : '—'
  const pcrSentiment = data?.pcr_sentiment || (pcr !== '—' ? (Number(pcr) >= 1.0 ? 'BULLISH (Put Support)' : 'BEARISH (Call Overhead)') : 'Awaiting Data')
  const pcrBlast = Boolean(data?.pcr_blast)
  const pcrBlastMsg = data?.pcr_blast_msg || ''
  const maxPain = data?.max_pain != null && Number(data.max_pain) > 0 ? Number(data.max_pain) : null
  const totalCallOI = data?.total_call_oi || '—'
  const totalPutOI = data?.total_put_oi || '—'
  const netOIChange = data?.net_oi_change || '—'

  const isIndex = ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX', 'BANKEX'].includes(underlying)
  const isStockOption = !isIndex

  const canonicalLotSize = getCanonicalLotSize(underlying, data?.lot_size ?? deltaHedge?.lot_size)
  const dteDays = useMemo(() => {
    if (data?.dte_days != null && Number(data.dte_days) > 0) return Number(data.dte_days)
    if (!selectedExpiry) return null
    try {
      const exp = new Date(selectedExpiry).getTime()
      const now = Date.now()
      const diff = Math.ceil((exp - now) / (1000 * 60 * 60 * 24))
      return diff
    } catch {
      return null
    }
  }, [selectedExpiry])

  const isTodayExpiry = useMemo(() => {
    if (dteDays === 0) return true
    if (!selectedExpiry) return false
    try {
      const expDate = new Date(selectedExpiry)
      const now = new Date()
      const todayIST = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Kolkata' }).format(now)
      const expStr = expDate.toISOString().slice(0, 10)
      return todayIST === expStr || selectedExpiry.includes(todayIST)
    } catch {
      return false
    }
  }, [selectedExpiry, dteDays])

  const isAfternoonThetaZone = useMemo(() => {
    try {
      const parts = new Intl.DateTimeFormat('en-US', {
        timeZone: 'Asia/Kolkata',
        hour: 'numeric',
        minute: 'numeric',
        hour12: false,
      }).formatToParts(new Date())
      const h = parseInt(parts.find((p) => p.type === 'hour')?.value ?? '0', 10)
      const m = parseInt(parts.find((p) => p.type === 'minute')?.value ?? '0', 10)
      const totalMinutes = h * 60 + m
      return totalMinutes >= 810 && totalMinutes <= 930 // 13:30 to 15:30 IST
    } catch {
      return false
    }
  }, [])

  const isNearExpiryStock = isStockOption && (dteDays !== null ? dteDays <= 4 : false)

  // Mathematically robust ATM index calculation (guaranteed valid index)
  const atmIdx = (() => {
    if (!optionsChain || optionsChain.length === 0 || spot <= 0) return -1
    const explicitIdx = optionsChain.findIndex((r) => r.is_atm)
    if (explicitIdx >= 0) return explicitIdx
    let closestIdx = 0
    let minDiff = Infinity
    optionsChain.forEach((r, idx) => {
      const diff = Math.abs(Number(r.strike) - spot)
      if (diff < minDiff) {
        minDiff = diff
        closestIdx = idx
      }
    })
    return closestIdx
  })()

  // Dynamic IV Curve SVG Points calculation derived from live skew or option chain
  const ivValues = (ivSkew || []).map((p) => p.iv).filter((v) => typeof v === 'number' && !isNaN(v))
  const atmChainIV = parseFloat(String(optionsChain[atmIdx]?.calls_iv || optionsChain[atmIdx]?.puts_iv || 0).replace(/[^0-9.-]/g, '')) || 0
  const atmCallIV = parseFloat(String(optionsChain[atmIdx]?.calls_iv || 0).replace(/[^0-9.-]/g, '')) || 0
  const atmPutIV = parseFloat(String(optionsChain[atmIdx]?.puts_iv || 0).replace(/[^0-9.-]/g, '')) || 0
  const atmTrueIV = (atmCallIV > 0 && atmPutIV > 0) ? (atmCallIV + atmPutIV) / 2 : (atmChainIV > 0 ? atmChainIV : 0)
  const minIV = ivValues.length > 0 ? Math.min(...ivValues) : (atmTrueIV > 0 ? atmTrueIV : 0)
  const maxIV = ivValues.length > 0 ? Math.max(...ivValues) : (atmTrueIV > 0 ? atmTrueIV : 0)
  const atmIVDisplay = atmTrueIV > 0 ? atmTrueIV : minIV
  const atmStraddle = useMemo(() => {
    if (data?.atm_straddle != null && Number(data.atm_straddle) > 0 && spot > 0) {
      const price = Number(data.atm_straddle)
      return {
        price,
        pct: data?.atm_straddle_pct != null ? Number(data.atm_straddle_pct) : Number(((price / spot) * 100).toFixed(2)),
      }
    }
    const row = atmIdx >= 0 ? optionsChain[atmIdx] : null
    if (!row || spot <= 0) return null
    const cePx = Number(row.calls_ltp || row.calls_ask || row.calls_bid || 0)
    const pePx = Number(row.puts_ltp || row.puts_ask || row.puts_bid || 0)
    if (cePx > 0 && pePx > 0) {
      const price = Number((cePx + pePx).toFixed(2))
      return { price, pct: Number(((price / spot) * 100).toFixed(2)) }
    }
    return null
  }, [data?.atm_straddle, data?.atm_straddle_pct, atmIdx, optionsChain, spot])
  const sessionPhaseBadge = useMemo(() => {
    try {
      const parts = new Intl.DateTimeFormat('en-US', {
        timeZone: 'Asia/Kolkata',
        hour: 'numeric',
        minute: 'numeric',
        hour12: false,
      }).formatToParts(new Date())
      const h = parseInt(parts.find((p) => p.type === 'hour')?.value ?? '0', 10)
      const m = parseInt(parts.find((p) => p.type === 'minute')?.value ?? '0', 10)
      const mins = h * 60 + m
      if (isMarketOpen && isTodayExpiry && mins >= 900 && mins < 930) {
        return { label: 'EXPIRY VWAP (15:00–15:30)', tone: 'amber' }
      }
      if (mins >= 930 && mins < 940) {
        return { label: 'CAS AUCTION (15:30–15:40)', tone: 'sky' }
      }
      return null
    } catch {
      return null
    }
  }, [isMarketOpen, isTodayExpiry])
  const ivRange = Math.max(1, maxIV - minIV)

  const svgPoints = ivValues.length > 1 && ivRange > 0
    ? ivSkew
        .map((pt, idx) => {
          const x = 15 + (idx / Math.max(1, ivSkew.length - 1)) * 210
          const y = 85 - (((pt.iv ?? minIV) - minIV) / ivRange) * 65
          return `${x.toFixed(1)},${y.toFixed(1)}`
        })
        .join(' ')
    : ''

  // Filtered & Sorted Options Chain (ATM ±5, ATM ±10, ATM ±15, ALL)
  const filteredChain = optionsChain.filter((row, idx) => {
    if (atmIdx < 0 || strikeFilter === 'ALL') return true
    if (strikeFilter === 'ATM_5') {
      return Math.abs(idx - atmIdx) <= 5
    }
    if (strikeFilter === 'ATM_10') {
      return Math.abs(idx - atmIdx) <= 10
    }
    if (strikeFilter === 'ATM_15') {
      return Math.abs(idx - atmIdx) <= 15
    }
    return true
  })

  const sortedChain = [...filteredChain].sort((a, b) => {
    if (chainSort === 'strike_desc') return Number(b.strike) - Number(a.strike)
    if (chainSort === 'call_oi_desc') {
      const vA = parseFloat(String(a.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0
      const vB = parseFloat(String(b.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0
      return vB - vA
    }
    if (chainSort === 'put_oi_desc') {
      const vA = parseFloat(String(a.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0
      const vB = parseFloat(String(b.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0
      return vB - vA
    }
    return Number(a.strike) - Number(b.strike)
  })

  const atmTargetStrike = optionsChain[atmIdx]?.strike
  const atmSortedIndex = sortedChain.findIndex(
    (r) => Number(r.strike) === Number(atmTargetStrike) || r.is_atm
  )
  const isPageSizeAll = chainPageSize === 'ALL'
  const pageSizeNum = isPageSizeAll ? sortedChain.length : Number(chainPageSize)
  const totalChainPages = isPageSizeAll ? 1 : Math.max(1, Math.ceil(sortedChain.length / pageSizeNum))
  const safeChainPage = isPageSizeAll ? 1 : Math.min(chainPage, totalChainPages)
  const paginatedChain = isPageSizeAll
    ? sortedChain
    : sortedChain.slice(
        (safeChainPage - 1) * pageSizeNum,
        safeChainPage * pageSizeNum
      )

  const scrollToATM = () => {
    if (tableContainerRef.current && atmRowRef.current) {
      const container = tableContainerRef.current
      const row = atmRowRef.current
      const rowTop = row.offsetTop
      const rowHeight = row.offsetHeight
      const containerHeight = container.clientHeight
      container.scrollTo({
        top: Math.max(0, rowTop - containerHeight / 2 + rowHeight / 2),
        behavior: 'smooth',
      })
    }
  }

  // When filter, underlying, or initial chain load settles, land on the page containing the ATM strike
  useEffect(() => {
    if (atmIdx >= 0 && sortedChain.length > 0 && !isPageSizeAll) {
      const atmSortedIdx = sortedChain.findIndex(
        (r) => Number(r.strike) === Number(atmTargetStrike) || r.is_atm
      )
      if (atmSortedIdx >= 0) {
        const atmPage = Math.max(1, Math.ceil((atmSortedIdx + 1) / pageSizeNum))
        setChainPage(atmPage)
      }
    }
  }, [underlying, strikeFilter, chainPageSize, optionsChain.length, atmTargetStrike])

  // Key structural walls derived from open interest distribution
  const callWallStrike = optionsChain.length > 0
    ? optionsChain.reduce((max, r) => ((parseFloat(String(r.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0) > (parseFloat(String(max?.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0) ? r : max), optionsChain[0] || {})?.strike
    : data?.call_wall || null

  const putWallStrike = optionsChain.length > 0
    ? optionsChain.reduce((max, r) => ((parseFloat(String(r.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0) > (parseFloat(String(max?.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0) ? r : max), optionsChain[0] || {})?.strike
    : data?.put_support || null

  // Dynamic IV Skew derived from actual live OTM Put vs Call implied volatilities
  const dynamicSkew = useMemo(() => {
    if (!optionsChain || optionsChain.length === 0 || atmIdx < 0) return null
    // Take OTM Put (2 strikes below ATM) and OTM Call (2 strikes above ATM)
    const otmPutRow = optionsChain[Math.max(0, atmIdx - 2)]
    const otmCallRow = optionsChain[Math.min(optionsChain.length - 1, atmIdx + 2)]
    const putIV = parseFloat(String(otmPutRow?.puts_iv || 0).replace(/[^0-9.-]/g, ''))
    const callIV = parseFloat(String(otmCallRow?.calls_iv || 0).replace(/[^0-9.-]/g, ''))
    if (!putIV || !callIV || isNaN(putIV) || isNaN(callIV)) return null
    const diff = Number((putIV - callIV).toFixed(1))
    return {
      diff,
      label: diff >= 0 ? `Put Skew +${diff.toFixed(1)}%` : `Call Skew +${Math.abs(diff).toFixed(1)}%`,
      sentiment: diff > 2.0 ? 'Heavy Put Skew (Downside Hedge)' : diff < -2.0 ? 'Call Skew (Upside Speculation)' : 'Balanced Skew',
      putIV,
      callIV,
    }
  }, [optionsChain, atmIdx])

  // Dynamic Call IV Curve SVG Points calculation from live optionsChain
  const callSvgPoints = useMemo(() => {
    if (!optionsChain || optionsChain.length === 0) return ''
    const centerIdx = atmIdx >= 0 ? atmIdx : Math.floor(optionsChain.length / 2)
    const slice = optionsChain.slice(Math.max(0, centerIdx - 4), Math.min(optionsChain.length, centerIdx + 5))
    if (slice.length < 2) return ''
    const ivs = slice.map((r) => parseFloat(String(r.calls_iv || 0).replace(/[^0-9.-]/g, '')) || minIV)
    const sMin = Math.min(...ivs, minIV)
    const sMax = Math.max(...ivs, maxIV)
    const rng = Math.max(1, sMax - sMin)
    return slice
      .map((_, idx) => {
        const x = 15 + (idx / Math.max(1, slice.length - 1)) * 210
        const y = 85 - ((ivs[idx] - sMin) / rng) * 65
        return `${x.toFixed(1)},${y.toFixed(1)}`
      })
      .join(' ')
  }, [optionsChain, atmIdx, minIV, maxIV])

  // Institutional Multi-Factor Options Decision Matrix
  const decisionMatrix = useMemo(() => {
    if (dataState === 'BROKER_REQUIRED' || optionsChain.length === 0) {
      const isBrokerReq = dataState === 'BROKER_REQUIRED'
      return {
        strategyName: isBrokerReq ? 'BROKER CONNECTION REQUIRED' : 'AWAITING OPTION CHAIN',
        type: isBrokerReq ? 'BROKER_DISCONNECTED' : 'DATA_STANDBY',
        bias: isBrokerReq ? 'BSE BFO STREAMING' : 'NEUTRAL STANDBY',
        conviction: isBrokerReq ? 100 : 50,
        rationale: isBrokerReq
          ? (brokerNote || `${underlying} live spot is streaming directly from BSE. Connect Zerodha, Dhan, Shoonya, or Fyers for live BFO option chain and order execution.`)
          : `Live spot feed active. Waiting for derivative contracts to populate for ${underlying}.`,
        legs: [],
        netPremium: 0,
        maxProfit: '—',
        maxLoss: '—',
        riskReward: '—',
        breakeven: '—',
        winProb: 0,
        isPosGamma: true,
        distToPain: 0,
        distToCallWall: 0,
        distToPutWall: 0,
        expected1DMove: 0,
        expected1DMovePct: '0.00',
        atmStrike: spot || 0,
        step: 100,
      }
    }

    const isPosGamma = spot >= (data?.zero_gamma ?? (spot > 0 ? spot - 50 : 0))
    const distToPain = (spot > 0 && maxPain != null && maxPain > 0) ? spot - maxPain : 0
    const distToCallWall = callWallStrike ? Number(callWallStrike) - spot : 0
    const distToPutWall = putWallStrike ? spot - Number(putWallStrike) : 0
    const isNearMaxPain = (maxPain != null && maxPain > 0) ? Math.abs(distToPain) <= (spot * 0.0075) : false
    const pcrNum = pcr !== '—' ? parseFloat(pcr) : 1.0
    const isPcrBullish = pcrNum >= 1.05
    const isPcrBearish = pcrNum <= 0.85
    const atmIVNum = atmIVDisplay > 0 ? atmIVDisplay : 14
    const expected1DMove = Math.round(spot * (atmIVNum / 100) / Math.sqrt(252))
    const expected1DMovePct = (atmIVNum / Math.sqrt(252)).toFixed(2)

    // Step size for strikes
    const step = (underlying === 'NIFTY' || underlying === 'FINNIFTY') ? 50 : (underlying === 'BANKNIFTY' || underlying === 'SENSEX') ? 100 : (spot > 1000 ? 20 : 10)
    const atmStrike = Math.round(spot / step) * step

    // Helper to resolve live option price directly from the live options chain
    const getOptionPrice = (targetStrike, type) => {
      if (!optionsChain || optionsChain.length === 0) return null
      const row = optionsChain.find((r) => Math.abs(Number(r.strike) - Number(targetStrike)) < (step * 0.5))
      if (!row) return null
      const rawPrice = type === 'CE' ? (row.calls_ltp || row.calls_bid || row.calls_ask) : (row.puts_ltp || row.puts_bid || row.puts_ask)
      const num = parseFloat(String(rawPrice || 0).replace(/[^0-9.-]/g, ''))
      return num > 0 ? num : null
    }

    // Bull Call Spread calculation
    const atmCallPrice = getOptionPrice(atmStrike, 'CE')
    const otmCallPrice = getOptionPrice(atmStrike + (step * 2), 'CE')
    const bcsDebit = (atmCallPrice != null && otmCallPrice != null && atmCallPrice > otmCallPrice)
      ? Number((atmCallPrice - otmCallPrice).toFixed(1))
      : (atmCallPrice != null ? Number(atmCallPrice.toFixed(1)) : null)
    const bcsMaxProfit = bcsDebit != null ? Number(((step * 2) - bcsDebit).toFixed(1)) : null

    const bcsWinProb = bcsDebit != null
      ? estimateBreakevenWinProb(spot, atmStrike + bcsDebit, null, atmIVNum, dteDays, 'ABOVE')
      : null

    let verdict = {
      strategyName: 'BULL CALL SPREAD',
      type: 'DIRECTIONAL_BULL',
      bias: 'BULLISH',
      conviction: 88,
      rationale: 'Positive Gamma regime with strong Put OI writing cushion; institutional flow defending Put Wall support.',
      legs: [
        { action: 'BUY', strike: atmStrike, type: 'CE', desc: 'ATM Call', price: atmCallPrice },
        { action: 'SELL', strike: atmStrike + (step * 2), type: 'CE', desc: 'OTM Call (Call Wall)', price: otmCallPrice },
      ],
      netPremium: bcsDebit != null ? bcsDebit : '—',
      maxProfit: bcsMaxProfit != null ? bcsMaxProfit : '—',
      maxLoss: bcsDebit != null ? bcsDebit : '—',
      riskReward: (bcsMaxProfit != null && bcsDebit != null && bcsDebit > 0) ? `1 : ${(bcsMaxProfit / bcsDebit).toFixed(1)}` : '1 : 2.5',
      breakeven: bcsDebit != null ? `${(atmStrike + bcsDebit).toFixed(1)}` : '—',
      winProb: bcsWinProb ?? 50,
    }

    if (isPosGamma && isNearMaxPain && pcrNum >= 0.95 && pcrNum <= 1.25) {
      const otmCallShort = getOptionPrice(atmStrike + (step * 2), 'CE')
      const otmCallLong = getOptionPrice(atmStrike + (step * 4), 'CE')
      const otmPutShort = getOptionPrice(atmStrike - (step * 2), 'PE')
      const otmPutLong = getOptionPrice(atmStrike - (step * 4), 'PE')
      const icCredit = (otmCallShort != null && otmCallLong != null && otmPutShort != null && otmPutLong != null)
        ? Number(((otmCallShort - otmCallLong) + (otmPutShort - otmPutLong)).toFixed(1))
        : null
      const icMaxLoss = icCredit != null ? Number(((step * 2) - icCredit).toFixed(1)) : null
      const icWinProb = icCredit != null
        ? estimateBreakevenWinProb(spot, atmStrike - (step * 2) - icCredit, atmStrike + (step * 2) + icCredit, atmIVNum, dteDays, 'BETWEEN')
        : null

      verdict = {
        strategyName: 'IRON CONDOR / RANGE PIN',
        type: 'DELTA_NEUTRAL',
        bias: 'NEUTRAL PINNING',
        conviction: 92,
        rationale: 'Dealer Long Gamma pinning price near Max Pain strike. Mean-reverting volatility dampens breakout drift.',
        legs: [
          { action: 'SELL', strike: atmStrike + (step * 2), type: 'CE', desc: 'OTM Call Short', price: otmCallShort },
          { action: 'BUY', strike: atmStrike + (step * 4), type: 'CE', desc: 'Call Protection', price: otmCallLong },
          { action: 'SELL', strike: atmStrike - (step * 2), type: 'PE', desc: 'OTM Put Short', price: otmPutShort },
          { action: 'BUY', strike: atmStrike - (step * 4), type: 'PE', desc: 'Put Protection', price: otmPutLong },
        ],
        netPremium: icCredit != null ? icCredit : '—',
        maxProfit: icCredit != null ? icCredit : '—',
        maxLoss: icMaxLoss != null ? icMaxLoss : '—',
        riskReward: (icMaxLoss != null && icCredit != null && icCredit > 0) ? `1 : ${(icMaxLoss / icCredit).toFixed(1)}` : '1 : 3.4',
        breakeven: icCredit != null ? `${(atmStrike - (step * 2) - icCredit).toFixed(1)} – ${(atmStrike + (step * 2) + icCredit).toFixed(1)}` : '—',
        winProb: icWinProb ?? 65,
      }
    } else if (!isPosGamma && (spot > (callWallStrike || atmStrike + 100) || isPcrBullish)) {
      const atmCallLtp = getOptionPrice(atmStrike, 'CE')
      const longCallPrem = atmCallLtp != null ? Number(atmCallLtp.toFixed(1)) : null
      const lcWinProb = longCallPrem != null
        ? estimateBreakevenWinProb(spot, atmStrike + longCallPrem, null, atmIVNum, dteDays, 'ABOVE')
        : null

      verdict = {
        strategyName: 'LONG GAMMA SURGE / BREAKOUT',
        type: 'VOLATILITY_EXPANSION',
        bias: 'AGGRESSIVE BULLISH',
        conviction: 85,
        rationale: 'Spot broke above flip level into Negative Gamma territory; dealer short-gamma hedging will accelerate upward velocity.',
        legs: [
          { action: 'BUY', strike: atmStrike, type: 'CE', desc: 'ATM Momentum Call', price: atmCallLtp },
        ],
        netPremium: longCallPrem != null ? longCallPrem : '—',
        maxProfit: 'UNLIMITED',
        maxLoss: longCallPrem != null ? longCallPrem : '—',
        riskReward: 'Asymmetric (1 : 4+)',
        breakeven: longCallPrem != null ? `${(atmStrike + longCallPrem).toFixed(1)}` : '—',
        winProb: lcWinProb ?? 42,
      }
    } else if (isPcrBearish || (!isPosGamma && spot < (putWallStrike || atmStrike - 100))) {
      const atmPutPrice = getOptionPrice(atmStrike, 'PE')
      const otmPutPrice = getOptionPrice(atmStrike - (step * 2), 'PE')
      const bpsDebit = (atmPutPrice != null && otmPutPrice != null && atmPutPrice > otmPutPrice)
        ? Number((atmPutPrice - otmPutPrice).toFixed(1))
        : (atmPutPrice != null ? Number(atmPutPrice.toFixed(1)) : null)
      const bpsMaxProfit = bpsDebit != null ? Number(((step * 2) - bpsDebit).toFixed(1)) : null
      const bpsWinProb = bpsDebit != null
        ? estimateBreakevenWinProb(spot, atmStrike - bpsDebit, null, atmIVNum, dteDays, 'BELOW')
        : null

      verdict = {
        strategyName: 'BEAR PUT SPREAD',
        type: 'DIRECTIONAL_BEAR',
        bias: 'BEARISH',
        conviction: 87,
        rationale: 'Call writing resistance overhead with sub-0.85 PCR and Negative Gamma breakdown risk.',
        legs: [
          { action: 'BUY', strike: atmStrike, type: 'PE', desc: 'ATM Put', price: atmPutPrice },
          { action: 'SELL', strike: atmStrike - (step * 2), type: 'PE', desc: 'OTM Put Target', price: otmPutPrice },
        ],
        netPremium: bpsDebit != null ? bpsDebit : '—',
        maxProfit: bpsMaxProfit != null ? bpsMaxProfit : '—',
        maxLoss: bpsDebit != null ? bpsDebit : '—',
        riskReward: (bpsMaxProfit != null && bpsDebit != null && bpsDebit > 0) ? `1 : ${(bpsMaxProfit / bpsDebit).toFixed(1)}` : '1 : 2.5',
        breakeven: bpsDebit != null ? `${(atmStrike - bpsDebit).toFixed(1)}` : '—',
        winProb: bpsWinProb ?? 45,
      }
    } else if (atmIVNum <= 13.0 && isPosGamma) {
      const straddleCall = getOptionPrice(atmStrike, 'CE')
      const straddlePut = getOptionPrice(atmStrike, 'PE')
      const straddlePrem = (straddleCall != null && straddlePut != null)
        ? Number((straddleCall + straddlePut).toFixed(1))
        : null
      const ssWinProb = straddlePrem != null
        ? estimateBreakevenWinProb(spot, atmStrike - straddlePrem, atmStrike + straddlePrem, atmIVNum, dteDays, 'BETWEEN')
        : null

      verdict = {
        strategyName: 'SHORT STRADDLE / THETA HARVEST',
        type: 'THETA_DECAY',
        bias: 'NON-DIRECTIONAL',
        conviction: 89,
        rationale: 'Subdued volatility with tight dealer pinning creates optimal conditions for theta harvesting.',
        legs: [
          { action: 'SELL', strike: atmStrike, type: 'CE', desc: 'ATM Short Call', price: straddleCall },
          { action: 'SELL', strike: atmStrike, type: 'PE', desc: 'ATM Short Put', price: straddlePut },
        ],
        netPremium: straddlePrem != null ? straddlePrem : '—',
        maxProfit: straddlePrem != null ? straddlePrem : '—',
        maxLoss: 'Defined by Stop-Loss (30% premium)',
        riskReward: '1 : 1.5',
        breakeven: straddlePrem != null ? `${(atmStrike - straddlePrem).toFixed(1)} – ${(atmStrike + straddlePrem).toFixed(1)}` : '—',
        winProb: ssWinProb ?? 60,
      }
    }

    return {
      ...verdict,
      isPosGamma,
      distToPain,
      distToCallWall,
      distToPutWall,
      expected1DMove,
      expected1DMovePct,
      atmStrike,
      step,
    }
  }, [spot, maxPain, callWallStrike, putWallStrike, pcr, atmIVDisplay, dteDays, data?.zero_gamma, underlying, dataState, optionsChain, brokerNote])

  return (
    <div className="flex-1 overflow-y-auto p-2 sm:p-3 bg-surface text-text space-y-2 font-ui">
      {/* ── UNIFIED INSTANT CONTROL & TELEMETRY DECK (36px) ── */}
      <div className="bg-panel border border-border/80 rounded-xl px-3 py-1.5 shadow-sm space-y-1">
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs font-mono">
          {/* Left: Underlying Selector & Expiry */}
          <div className="flex flex-wrap items-center gap-1.5">
            <div className="flex items-center gap-1">
              <span className="text-muted text-[11px] font-bold">Underlying:</span>
              <div className="flex items-center gap-0.5 bg-elevated rounded-lg p-0.5 border border-border/70 flex-wrap">
                {['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX', 'RELIANCE', 'HDFCBANK', 'SBIN'].map((inst) => (
                  <button
                    key={inst}
                    onClick={() => handleSelectSymbol(inst)}
                    className={`px-2 py-0.5 rounded text-[11px] font-bold transition-all cursor-pointer ${
                      underlying === inst
                        ? 'bg-amber text-black shadow-xs'
                        : 'text-muted hover:text-text'
                    }`}
                  >
                    {inst}
                  </button>
                ))}

                {!['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX', 'RELIANCE', 'HDFCBANK', 'SBIN'].includes(underlying) && (
                  <span className="px-2 py-0.5 rounded text-[11px] font-bold bg-amber text-black shadow-xs">
                    {underlying}
                  </span>
                )}
              </div>
            </div>

            {/* Other F&O Button / Input */}
            {showSymbolSearch ? (
              <form
                onSubmit={(e) => {
                  e.preventDefault()
                  if (customSymbolInput.trim()) {
                    handleSelectSymbol(customSymbolInput.trim())
                  }
                }}
                className="flex items-center gap-1"
              >
                <input
                  type="text"
                  value={customSymbolInput}
                  onChange={(e) => setCustomSymbolInput(e.target.value)}
                  placeholder="Sym (e.g. SBIN)"
                  autoFocus
                  className="bg-elevated border border-amber/60 text-text font-bold uppercase rounded px-2 py-0.5 text-[11px] focus:outline-none w-28"
                />
                <button
                  type="submit"
                  className="px-2 py-0.5 bg-amber text-black font-bold text-[10px] rounded cursor-pointer"
                >
                  Go
                </button>
                <button
                  type="button"
                  onClick={() => setShowSymbolSearch(false)}
                  className="px-1.5 py-0.5 text-muted hover:text-text text-[10px] cursor-pointer"
                >
                  ✕
                </button>
              </form>
            ) : (
              <button
                onClick={() => setShowSymbolSearch(true)}
                className="px-2 py-0.5 rounded text-[10px] font-mono text-muted hover:text-amber border border-border/60 hover:border-amber/40 bg-surface cursor-pointer flex items-center gap-1"
                title="Search or enter any F&O symbol"
              >
                <span>🔍</span> Other F&amp;O
              </button>
            )}

            <div className="flex items-center gap-1 ml-1">
              <span className="text-muted text-[11px]">Expiry:</span>
              <select
                value={selectedExpiry}
                onChange={(e) => setSelectedExpiry(e.target.value)}
                className="bg-elevated border border-border/80 text-text font-bold rounded-lg px-2 py-0.5 text-[11px] cursor-pointer focus:outline-none"
              >
                {expiries.map((exp) => (
                  <option key={exp} value={exp}>
                    {exp}
                  </option>
                ))}
              </select>
              {dteDays != null && (
                <span className={`px-1.5 py-0.5 rounded text-[10px] font-bold border ${
                  dteDays <= 1
                    ? 'bg-rose-500/15 border-rose-500/30 text-rose-400'
                    : 'bg-surface border-border/70 text-muted'
                }`} title="Days to Expiry">
                  {dteDays} DTE
                </span>
              )}
              {sessionPhaseBadge && (
                <span className="px-1.5 py-0.5 rounded text-[10px] font-bold border bg-amber/15 border-amber/30 text-amber">
                  {sessionPhaseBadge.label}
                </span>
              )}
            </div>
          </div>

          {/* Center: Spot & Status */}
          <div className="flex items-center gap-2 text-xs">
            <div>
              <span className="text-muted mr-1 text-[11px]">Spot:</span>
              <span className={`font-bold text-xs ${spotIsPositive ? 'text-emerald-400' : 'text-rose-400'}`}>
                {spot > 0 ? `₹${Number(spot).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : 'Fetching...'}
              </span>
              {spot > 0 && (
                <span className={`font-semibold ml-1 text-[10px] ${spotIsPositive ? 'text-emerald-400' : 'text-rose-400'}`}>
                  ({spotChange} / {spotChangePct})
                </span>
              )}
              <span className="ml-1.5 px-1.5 py-0.2 rounded text-[11px] font-mono font-bold bg-surface border border-border/70 text-muted">
                {resolvedExchange}
              </span>
            </div>

            <div className="flex items-center gap-1 text-[10px] font-mono">
              <span className={`px-1.5 py-0.2 rounded text-[11px] font-bold border ${
                isRealtime
                  ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                  : !isMarketOpen
                  ? 'bg-sky-500/15 border-sky-500/30 text-sky-400'
                  : dataState === 'BROKER_REQUIRED'
                  ? 'bg-blue-500/15 border-blue-500/30 text-blue-400'
                  : 'bg-amber-500/15 border-amber-500/30 text-amber'
              }`}>
                {isRealtime
                  ? `⚡ REALTIME`
                  : !isMarketOpen
                  ? (isBrokerFeed ? `🌙 ${dataSource.toUpperCase()} EOD` : `🌙 EOD SETTLED`)
                  : dataState === 'BROKER_REQUIRED'
                  ? '🔒 SPOT ONLY'
                  : `⏱️ DELAYED`}
              </span>
            </div>
          </div>

          {/* Right: Actions */}
          <div className="flex items-center gap-1.5">
            <button
              onClick={() => fetchGex(true)}
              disabled={isRefreshing}
              className="px-2 py-0.5 rounded-lg bg-surface hover:bg-elevated border border-border/60 text-muted hover:text-amber text-[10.5px] font-bold transition-all cursor-pointer flex items-center gap-1"
              title="Refresh options chain now"
            >
              <span className={`inline-block ${isRefreshing ? 'animate-spin' : ''}`}>↻</span>
              <span>Refresh</span>
            </button>

            <button
              onClick={() => {
                setSimulatorOverride(null)
                setIsPayoffModalOpen(true)
              }}
              className="flex items-center gap-1 px-2.5 py-1 rounded-lg bg-gradient-to-r from-amber to-amber-light hover:brightness-110 text-black text-xs font-bold transition-all shadow-xs cursor-pointer"
            >
              <span>🎯</span> Strategy Payoff
            </button>
          </div>
        </div>

        {/* Scraper notice banner ONLY when actually on delayed scraper fallback */}
        {isScraperFeed && dataState !== 'BROKER_REQUIRED' && dataState !== 'LOADING' && (
          <div className="bg-amber-500/10 border-l-2 border-amber px-2 py-1 rounded text-[10.5px] font-mono flex items-center justify-between text-amber">
            <span>⚠️ Scraper feed (~15m delayed). Connect broker for sub-second live streaming.</span>
            <span className="font-bold text-[11px] uppercase">NON-REALTIME</span>
          </div>
        )}

        {/* Off-market informational notice when market is closed */}
        {!isMarketOpen && dataState !== 'LOADING' && isBrokerFeed && (
          <div className="bg-sky-500/10 border-l-2 border-sky-500 px-2 py-1 rounded text-[10.5px] font-mono flex items-center justify-between text-sky-400">
            <span>🌙 Market is Closed (Trading hours: 09:15 - 15:30 IST) • Displaying official {dataSource.toUpperCase()} settled previous session EOD chain.</span>
            <span className="font-bold text-[11px] uppercase">EOD SETTLED</span>
          </div>
        )}

        {/* PCR Blast Alert Banner */}
        {pcrBlast && (
          <div className="bg-gradient-to-r from-amber-500/20 via-orange-500/15 to-transparent border-l-4 border-amber px-2.5 py-1.5 rounded-r-lg flex items-center justify-between text-xs font-mono">
            <div className="flex items-center gap-2">
              <span className="text-sm animate-bounce">⚡</span>
              <div>
                <span className="font-bold text-amber block text-[11px]">IMPACT VOLATILITY ALERT • PCR {pcr}</span>
                <span className="text-[10.5px] text-text/90 font-ui">{pcrBlastMsg || 'Extreme skew detected. High probability of violent gamma release.'}</span>
              </div>
            </div>
            <button
              onClick={() => sendDraft(`Analyze PCR ${pcr} extreme blast skew for ${underlying} and recommend asymmetrical options structure`)}
              className="px-2.5 py-1 bg-amber text-black font-bold text-[10px] rounded hover:brightness-110 cursor-pointer transition-all shrink-0"
            >
              Analyze Squeeze
            </button>
          </div>
        )}

        {/* 0DTE Expiry Afternoon Theta Hazard Warning */}
        {isTodayExpiry && isAfternoonThetaZone && (
          <div className="bg-amber-500/15 border-l-4 border-amber-500 px-3 py-2 rounded-r-lg flex items-start gap-2.5 text-xs font-mono animate-fadeIn">
            <span className="text-sm mt-0.5">⚠️</span>
            <div className="flex-1">
              <div className="font-bold text-amber-300 text-[11px] uppercase tracking-wide">
                0DTE Expiry Afternoon Theta Cascade (13:30–15:30 IST)
              </div>
              <p className="text-[10.5px] text-amber-200/90 leading-tight mt-0.5 font-ui">
                0DTE OTM &amp; ATM options undergo violent non-linear theta decay. Directional naked option buying carries severely negative statistical edge. Institutional best practice: switch to credit/debit spreads or scale out.
              </p>
            </div>
          </div>
        )}

        {/* SEBI Mandatory Physical Delivery Warning on Stock Options */}
        {isNearExpiryStock && (
          <div className="bg-rose-500/15 border-l-4 border-rose-500 px-3 py-2 rounded-r-lg flex items-start gap-2.5 text-xs font-mono animate-fadeIn">
            <span className="text-sm mt-0.5">📦</span>
            <div className="flex-1">
              <div className="font-bold text-rose-300 text-[11px] uppercase tracking-wide">
                SEBI Mandatory Physical Delivery Notice ({dteDays != null ? `${dteDays} DTE` : 'Expiry Week'})
              </div>
              <p className="text-[10.5px] text-rose-200/90 leading-tight mt-0.5 font-ui">
                This is a Stock Option approaching monthly settlement. In-The-Money (ITM) positions at expiry mandate 100% physical delivery with full cash margin. Square off ITM legs before expiry day to prevent huge cash margin calls.
              </p>
            </div>
          </div>
        )}
      </div>

      {/* Real-Time Institutional Options Decision Matrix Card */}
      <div className="bg-panel border border-border/80 rounded-xl p-3 shadow-md space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/50 pb-2">
          <div className="flex items-center gap-2">
            <span className="text-amber font-bold text-base">🧠</span>
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-xs font-bold uppercase tracking-wider text-text font-mono">
                  {isMarketOpen ? `REAL-TIME OPTIONS DECISION MATRIX (${underlying})` : `EOD OPTIONS DECISION MATRIX (${underlying})`}
                </h2>
                <span className={`px-2 py-0.5 rounded-full text-[11px] font-bold font-mono flex items-center gap-1 border ${
                  isMarketOpen
                    ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                    : 'bg-sky-500/15 border-sky-500/30 text-sky-400'
                }`}>
                  {isMarketOpen ? (
                    <>
                      <span className="w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse" />
                      LIVE QUANT ENGINE
                    </>
                  ) : (
                    <>🌙 EOD SETTLED ENGINE</>
                  )}
                </span>
              </div>
              <p className="text-[10px] text-muted font-ui">
                Multi-Factor Synthesis: GEX Regime • PCR Sentiment • Max Pain Magnet • Structural Walls • Volatility Skew
              </p>
            </div>
          </div>

          {/* Quick Verdict Badge & Conviction Drawer Toggle in Header */}
          <div className="flex items-center gap-2">
            <div className="text-right">
              <span className="text-[11px] text-muted block font-mono">ALGORITHMIC VERDICT</span>
              <span className={`text-xs font-bold font-mono px-2 py-0.5 rounded border ${
                decisionMatrix.bias.includes('BULL')
                  ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-600 dark:text-emerald-400'
                  : decisionMatrix.bias.includes('BEAR')
                  ? 'bg-rose-500/15 border-rose-500/30 text-rose-600 dark:text-rose-400'
                  : 'bg-amber/15 border-amber/30 text-amber'
              }`}>
                {decisionMatrix.strategyName}
              </span>
            </div>
            <button
              type="button"
              onClick={() => setIsSpreadsOptimizerOpen(true)}
              className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-amber/40 bg-amber/15 hover:bg-amber/25 text-amber font-mono text-[10px] font-bold transition-all cursor-pointer shadow-xs"
              title="Launch Defined-Risk Spreads & Condors Payoff Optimizer"
            >
              <span>⚡</span>
              <span>Defined-Risk Spreads</span>
            </button>
            <button
              type="button"
              onClick={() => setShowVolModels((prev) => !prev)}
              className={`flex items-center gap-1.5 px-2.5 py-1 rounded-lg border text-[10px] font-mono font-bold transition-all cursor-pointer ${
                showVolModels
                  ? 'bg-cyan-500/20 border-cyan-500/40 text-cyan-400'
                  : 'bg-surface border-border/70 hover:border-amber/40 text-muted hover:text-text'
              }`}
              title="Toggle GEX dealer pinning, delta hedging and volatility smile curves"
            >
              <span>📊</span>
              <span className="hidden sm:inline">Vol Models &amp; Greeks</span>
              <span>{showVolModels ? '▲' : '▼'}</span>
            </button>
            <button
              type="button"
              onClick={() => setShowConvictionDrawer((prev) => !prev)}
              className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-amber/40 bg-amber/10 hover:bg-amber/20 text-amber font-mono text-[10px] font-bold transition-colors cursor-pointer"
              title="Toggle 12-Factor Orthogonal Conviction Breakdown"
            >
              <span>🧠</span>
              <span className="hidden sm:inline">12-Factor Intel</span>
              <span>{showConvictionDrawer ? '▲' : '▼'}</span>
            </button>
          </div>
        </div>

        {/* 5-Factor Analytical Matrix Row */}
        <div className="grid grid-cols-2 md:grid-cols-5 gap-2 text-xs font-mono">
          {/* Factor 1: GEX Regime */}
          <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
            <div className="flex items-center justify-between text-[11px] text-muted">
              <div className="flex items-center gap-1">
                <span>1. GEX REGIME</span>
                <HelpHint metricKey="gex" size="xs" />
              </div>
              <span className={decisionMatrix.isPosGamma ? 'text-emerald-600 dark:text-emerald-400 font-bold' : 'text-rose-600 dark:text-rose-400 font-bold'}>
                {decisionMatrix.isPosGamma ? '+GEX PINNING' : '-GEX EXPANSION'}
              </span>
            </div>
            <div className="text-xs font-bold text-text">
              {decisionMatrix.isPosGamma ? 'Long Gamma (Pinning)' : 'Short Gamma (Breakout)'}
            </div>
            <div className="text-[11px] text-muted flex justify-between pt-0.5">
              <span>Flip: {data?.zero_gamma ? `₹${Number(data.zero_gamma).toLocaleString('en-IN')}` : '—'}</span>
              <span className="text-pink-600 dark:text-pink-400">
                {data?.zero_gamma && spot > 0 ? `Δ ${Math.abs(Math.round(spot - data.zero_gamma))} pts` : '—'}
              </span>
            </div>
          </div>

          {/* Factor 2: Put-Call Ratio (PCR) */}
          <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
            <div className="flex items-center justify-between text-[11px] text-muted">
              <div className="flex items-center gap-1">
                <span>2. PCR SENTIMENT</span>
                <HelpHint metricKey="pcr" size="xs" />
              </div>
              <span className={`font-bold ${pcr >= 1.05 ? 'text-emerald-600 dark:text-emerald-400' : pcr <= 0.85 ? 'text-rose-600 dark:text-rose-400' : 'text-amber'}`}>
                PCR {pcr}
              </span>
            </div>
            <div className="text-xs font-bold text-text truncate">
              {pcr >= 1.10 ? 'Bullish Put Base' : pcr <= 0.85 ? 'Bearish Call Wall' : 'Balanced Flow'}
            </div>
            <div className="text-[11px] text-muted flex justify-between pt-0.5">
              <span>Calls: {totalCallOI}</span>
              <span>Puts: {totalPutOI}</span>
            </div>
          </div>

          {/* Factor 3: Max Pain Magnet */}
          <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
            <div className="flex items-center justify-between text-[11px] text-muted">
              <div className="flex items-center gap-1">
                <span>3. MAX PAIN PIN</span>
                <HelpHint metricKey="max_pain" size="xs" />
              </div>
              <span className="text-amber font-bold">
                {maxPain > 0 ? `₹${Number(maxPain).toLocaleString('en-IN')}` : '—'}
              </span>
            </div>
            <div className="text-xs font-bold text-text">
              {maxPain > 0 && spot > 0
                ? Math.abs(spot - maxPain) <= 40
                  ? '🎯 At Center Strike'
                  : spot > maxPain
                  ? `Above Pain (+${Math.round(spot - maxPain)} pts)`
                  : `Below Pain (-${Math.round(maxPain - spot)} pts)`
                : 'Awaiting Expiry Pin'}
            </div>
            <div className="text-[11px] text-muted flex justify-between pt-0.5">
              <span>Pin Magnetism:</span>
              <span className={maxPain > 0 && Math.abs(spot - maxPain) <= 75 ? 'text-emerald-600 dark:text-emerald-400 font-bold' : 'text-muted'}>
                {maxPain > 0 && Math.abs(spot - maxPain) <= 75 ? 'HIGH (Pin Risk)' : 'MODERATE'}
              </span>
            </div>
          </div>

          {/* Factor 4: Key Structural Walls */}
          <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
            <div className="flex items-center justify-between text-[11px] text-muted">
              <span>4. EXPECTED RANGE</span>
              <span className="text-cyan-700 dark:text-cyan-400 font-bold">WALLS</span>
            </div>
            <div className="text-xs font-bold text-text truncate">
              {putWallStrike && callWallStrike
                ? `₹${Number(putWallStrike).toLocaleString('en-IN')} – ₹${Number(callWallStrike).toLocaleString('en-IN')}`
                : putWallStrike
                ? `Support: ₹${Number(putWallStrike).toLocaleString('en-IN')}`
                : callWallStrike
                ? `Resist: ₹${Number(callWallStrike).toLocaleString('en-IN')}`
                : 'Deriving Walls...'}
            </div>
            <div className="text-[11px] text-muted flex justify-between pt-0.5">
              <span className="text-amber">Support: Put Wall</span>
              <span className="text-cyan-700 dark:text-cyan-400">Resist: Call Wall</span>
            </div>
          </div>

          {/* Factor 5: IV & Expected Move */}
          <div className="bg-surface/80 p-2 rounded-lg border border-border/60 space-y-0.5">
            <div className="flex items-center justify-between text-[11px] text-muted">
              <div className="flex items-center gap-1">
                <span>5. 1D EXPECTED MOVE</span>
                <HelpHint metricKey="iv_smile" size="xs" />
              </div>
              <span className="text-emerald-600 dark:text-emerald-400 font-bold">
                ATM IV {atmIVDisplay > 0 ? `${atmIVDisplay.toFixed(1)}%` : '—'}
              </span>
            </div>
            <div className="text-xs font-bold text-text flex items-center justify-between gap-1">
              <span>±{decisionMatrix.expected1DMove} pts (±{decisionMatrix.expected1DMovePct}%)</span>
              {atmStraddle && (
                <span className="text-[10.5px] font-mono text-indigo-400" title="ATM Straddle price (market-implied expiry move)">
                  Strad: ₹{atmStraddle.price.toFixed(0)} (±{atmStraddle.pct}%)
                </span>
              )}
            </div>
            <div className="text-[11px] text-muted flex justify-between pt-0.5">
              <span>Skew: {dynamicSkew ? dynamicSkew.label : 'Balanced'}</span>
              <span className="text-amber font-semibold">{dynamicSkew?.sentiment || (atmIVDisplay > 18 ? 'High IV Risk' : 'Normal Decay')}</span>
            </div>
          </div>
        </div>

        {/* Institutional Decisive Recommendation Panel */}
        <div className="bg-gradient-to-r from-surface to-panel border border-border/80 rounded-xl p-3 space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="text-base">⚡</span>
              <div>
                <div className="flex items-center gap-2">
                  <span className="text-xs font-mono font-black tracking-wide text-amber uppercase">
                    RECOMMENDED ACTION: {decisionMatrix.strategyName}
                  </span>
                  <span className="text-[10px] px-1.5 py-0.2 rounded font-mono font-bold bg-amber/15 text-amber border border-amber/30">
                    {decisionMatrix.bias}
                  </span>
                </div>
                <p className="text-[11px] text-text/80 font-ui mt-0.5 leading-snug">
                  {decisionMatrix.rationale}
                </p>
              </div>
            </div>

            {/* Action Buttons */}
            <div className="flex items-center gap-2">
              {decisionMatrix.legs && decisionMatrix.legs.length > 0 ? (
                <button
                  onClick={() => {
                    if (decisionMatrix.legs.length > 1) {
                      setIsSpreadsOptimizerOpen(true)
                      return
                    }
                    const primaryLeg = decisionMatrix.legs[0]
                    if (onOpenOrderTicket && primaryLeg) {
                      const strikeRow = optionsChain.find((r) => Math.abs(Number(r.strike) - Number(primaryLeg.strike)) < (decisionMatrix.step * 0.5))
                      const legAsk = primaryLeg.type === 'CE' ? strikeRow?.calls_ask : strikeRow?.puts_ask
                      onOpenOrderTicket({
                        symbol: `${underlying} ${primaryLeg.strike} ${primaryLeg.type}`,
                        exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                        price: primaryLeg.price || legAsk,
                        side: primaryLeg.action,
                        lotSize: canonicalLotSize,
                        qty: canonicalLotSize,
                        expiry: selectedExpiry || data?.expiry || undefined,
                        segment: 'OPTIONS',
                      })
                    } else {
                      sendDraft(`execute strategy: ${decisionMatrix.strategyName} for ${underlying}`)
                    }
                  }}
                  className="px-3 py-1.5 rounded-lg bg-gradient-to-r from-amber to-amber-light hover:brightness-110 text-black font-bold font-mono text-xs transition-all shadow-xs cursor-pointer flex items-center gap-1.5"
                  title={decisionMatrix.legs.length > 1 ? `Inspect & stage ${decisionMatrix.legs.length}-leg spread` : 'Stage single-leg option order'}
                >
                  <span>⚡</span> {decisionMatrix.legs.length > 1 ? `Stage Spread (${decisionMatrix.legs.length} Legs)` : 'Stage 1-Click Order'}
                </button>
              ) : (
                <button
                  disabled
                  className="px-3 py-1.5 rounded-lg bg-surface border border-border/60 text-muted font-mono text-xs opacity-60 cursor-not-allowed flex items-center gap-1.5"
                >
                  <span>🔒</span> {dataState === 'BROKER_REQUIRED' ? 'Broker Required' : 'Awaiting Legs'}
                </button>
              )}

              <button
                onClick={() => {
                  setSimulatorOverride(null)
                  setIsPayoffModalOpen(true)
                }}
                className="px-3 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/70 hover:border-amber/40 text-text font-bold font-mono text-xs transition-all cursor-pointer flex items-center gap-1.5"
                title="Open interactive payoff curve simulator"
              >
                <span>🎯</span> Simulate Payoff
              </button>

              <button
                onClick={() =>
                  sendDraft(
                    `Deep options debate for ${underlying}: Strategy ${decisionMatrix.strategyName}, Spot: ₹${spot}, PCR: ${pcr}, GEX: ${decisionMatrix.isPosGamma ? 'Long Gamma' : 'Short Gamma'}, Max Pain: ₹${maxPain}. What is the institutional trade plan?`
                  )
                }
                className="px-2.5 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/60 text-muted hover:text-amber text-xs font-mono transition-all cursor-pointer flex items-center gap-1"
                title="Ask AI Copilot for quantitative thesis"
              >
                <span>💬</span> Copilot
              </button>
            </div>
          </div>

          {/* Strategic Legs & Risk Matrix Breakdown */}
          <div className="grid grid-cols-1 md:grid-cols-12 gap-2 pt-1.5 border-t border-border/50 text-xs font-mono">
            <div className="md:col-span-6 flex flex-wrap items-center gap-2">
              <span className="text-[10px] text-muted uppercase font-bold">Legs:</span>
              {decisionMatrix.legs.length > 0 ? (
                decisionMatrix.legs.map((leg, idx) => (
                  <div
                    key={idx}
                    className={`flex items-center gap-1 px-2 py-1 rounded-lg border text-[11px] font-bold ${
                      leg.action === 'BUY'
                        ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-400'
                        : 'bg-rose-500/10 border-rose-500/30 text-rose-400'
                    }`}
                  >
                    <span>{leg.action}</span>
                    <span>₹{Number(leg.strike).toLocaleString('en-IN')} {leg.type}</span>
                    <span className="text-[11px] opacity-75 font-normal">({leg.desc})</span>
                  </div>
                ))
              ) : (
                <span className="text-[11px] text-muted font-mono italic">
                  {dataState === 'BROKER_REQUIRED'
                    ? 'Connect broker for live BFO executable options legs'
                    : 'Awaiting real-time contract strikes'}
                </span>
              )}
            </div>

            <div className="md:col-span-6 flex flex-wrap items-center justify-start md:justify-end gap-3 text-[11px]">
              <div>
                <span className="text-muted text-[11px] block">Max Profit {canonicalLotSize > 1 ? `(1L = ${canonicalLotSize})` : ''}</span>
                <span className="text-emerald-400 font-bold font-mono">
                  {typeof decisionMatrix.maxProfit === 'number'
                    ? (canonicalLotSize > 1
                      ? `₹${Math.round(decisionMatrix.maxProfit * canonicalLotSize).toLocaleString('en-IN')} (${decisionMatrix.maxProfit} pts)`
                      : `₹${decisionMatrix.maxProfit.toLocaleString('en-IN')}`)
                    : decisionMatrix.maxProfit}
                </span>
              </div>
              <div>
                <span className="text-muted text-[11px] block">Max Loss {canonicalLotSize > 1 ? `(1L = ${canonicalLotSize})` : ''}</span>
                <span className="text-rose-400 font-bold font-mono">
                  {typeof decisionMatrix.maxLoss === 'number'
                    ? (canonicalLotSize > 1
                      ? `₹${Math.round(decisionMatrix.maxLoss * canonicalLotSize).toLocaleString('en-IN')} (${decisionMatrix.maxLoss} pts)`
                      : `₹${decisionMatrix.maxLoss.toLocaleString('en-IN')}`)
                    : decisionMatrix.maxLoss}
                </span>
              </div>
              <div>
                <span className="text-muted text-[11px] block">R:R Ratio</span>
                <span className="text-cyan-400 font-bold font-mono">{decisionMatrix.riskReward}</span>
              </div>
              <div>
                <span className="text-muted text-[11px] block">Breakeven</span>
                <span className="text-text font-bold font-mono">{decisionMatrix.breakeven}</span>
              </div>
              <div>
                <span className="text-muted text-[11px] block">BS Win Prob</span>
                <span className="text-amber font-bold font-mono">{decisionMatrix.winProb}%</span>
              </div>
            </div>
          </div>
        </div>

        {/* Expandable 12-Factor Orthogonal Conviction Score Drawer */}
        {showConvictionDrawer && (
          <div className="pt-2 border-t border-border/50">
            <ConvictionScoreCard
              underlying={underlying}
              spot={typeof spot === 'number' ? spot : parseFloat(spot) || 0}
              pcr={pcr !== '—' ? parseFloat(pcr) || null : null}
              blastRadar={blastRadar}
              convictionScore={convictionScore}
              matrixBias={decisionMatrix.bias}
            />
          </div>
        )}
      </div>

      {/* Top 3-Pane Grid: GEX Volatility Pinning, Delta Hedging, IV Smile (Collapsible) */}
      {showVolModels && (
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-2.5 animate-fade-slide">
        {/* Card 1: GEX Volatility Pinning & Gamma Regime (4 Cols) */}
        <div className="lg:col-span-4 bg-panel border border-border/80 rounded-xl p-3 shadow-xs space-y-2">
          <div className="flex items-center justify-between border-b border-border/50 pb-1.5">
            <span className="text-[11px] font-bold uppercase tracking-wider text-muted flex items-center gap-1">
              <span>📊</span> DEALER GAMMA &amp; VOLATILITY (GEX)
            </span>
            <span className="text-[10px] text-pink-400 font-mono font-bold">
              FLIP: {data?.zero_gamma ? `₹${Number(data.zero_gamma).toLocaleString('en-IN')}` : '—'}
            </span>
          </div>

          {/* Regime Banner */}
          <div className="bg-surface/80 p-2 rounded-lg border border-border/60 flex items-center justify-between">
            <div>
              <span className="text-[11px] text-muted block">Current Gamma Regime</span>
              <span className={`text-[11px] font-bold font-mono flex items-center gap-1 ${
                decisionMatrix.isPosGamma ? 'text-emerald-400' : 'text-rose-400'
              }`}>
                <span>{decisionMatrix.isPosGamma ? '🟢' : '🔴'}</span>{' '}
                {decisionMatrix.isPosGamma ? 'POSITIVE GAMMA (PINNING)' : 'NEGATIVE GAMMA (EXPANSION)'}
              </span>
            </div>
            <div className="text-right">
              <span className="text-[11px] text-muted block">Dealer Stance</span>
              <span className="text-[10px] font-bold text-cyan-400 font-mono">
                {decisionMatrix.isPosGamma ? 'Long Gamma (Mean Reverting)' : 'Short Gamma (Breakout)'}
              </span>
            </div>
          </div>

          {/* Key Gamma Walls (Call Resistance vs Put Support) */}
          <div className="grid grid-cols-2 gap-1.5 text-xs font-mono">
            <div className="bg-cyan-500/10 border border-cyan-500/30 p-1.5 px-2 rounded-lg">
              <div className="flex items-center justify-between text-[11px] text-cyan-400 font-bold">
                <span>CALL WALL</span>
                <span>RESISTANCE</span>
              </div>
              <span className="text-xs font-bold text-text mt-0.5 block">
                {callWallStrike ? `₹${Number(callWallStrike).toLocaleString('en-IN')}` : '—'}
              </span>
              <span className="text-[11px] text-muted">Institutional Ceiling</span>
            </div>

            <div className="bg-amber/10 border border-amber/30 p-1.5 px-2 rounded-lg">
              <div className="flex items-center justify-between text-[11px] text-amber font-bold">
                <span>PUT WALL</span>
                <span>SUPPORT</span>
              </div>
              <span className="text-xs font-bold text-text mt-0.5 block">
                {putWallStrike ? `₹${Number(putWallStrike).toLocaleString('en-IN')}` : '—'}
              </span>
              <span className="text-[11px] text-muted">Institutional Floor</span>
            </div>
          </div>

          {/* Strike-by-Strike Net GEX Histogram (ATM ±5 strikes) */}
          {gexProfile.length > 0 && (() => {
            const center = spot > 0
              ? gexProfile.reduce((best, g, idx) => (Math.abs(g.strike - spot) < Math.abs(gexProfile[best].strike - spot) ? idx : best), 0)
              : Math.floor(gexProfile.length / 2)
            const windowSlice = gexProfile.slice(Math.max(0, center - 4), Math.min(gexProfile.length, center + 5))
            const maxAbs = Math.max(...windowSlice.map((g) => Math.abs(g.net_gex || 0)), 1)
            const netTot = data?.total_net_gex_cr != null
              ? Number(data.total_net_gex_cr)
              : Number(gexProfile.reduce((acc, g) => acc + (g.net_gex || 0), 0).toFixed(1))

            return (
              <div className="bg-surface/70 border border-border/50 rounded-lg p-2 space-y-1">
                <div className="flex items-center justify-between text-[10px] font-mono">
                  <span className="text-muted uppercase font-bold">Net GEX Profile (ATM ±4)</span>
                  <span className={`font-bold ${netTot >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                    Net: {netTot >= 0 ? '+' : ''}₹{netTot.toLocaleString('en-IN')} Cr
                  </span>
                </div>
                <div className="space-y-0.5">
                  {windowSlice.map((g) => {
                    const val = Number(g.net_gex || 0)
                    const wPct = Math.min(100, Math.round((Math.abs(val) / maxAbs) * 100))
                    const isSpotRow = spot > 0 && Math.abs(g.strike - spot) <= (decisionMatrix.step * 0.5)
                    return (
                      <div key={g.strike} className="grid grid-cols-12 items-center gap-1 text-[9.5px] font-mono">
                        <span className={`col-span-3 ${isSpotRow ? 'text-amber font-black' : 'text-muted'}`}>
                          {g.strike}
                        </span>
                        <div className="col-span-6 h-1.5 bg-border/30 rounded overflow-hidden flex items-center">
                          <div
                            className={`h-full rounded ${val >= 0 ? 'bg-emerald-500/80' : 'bg-rose-500/80'}`}
                            style={{ width: `${wPct}%` }}
                          />
                        </div>
                        <span className={`col-span-3 text-right ${val >= 0 ? 'text-emerald-400' : 'text-rose-400'}`}>
                          {val >= 0 ? '+' : ''}{val.toFixed(0)}Cr
                        </span>
                      </div>
                    )
                  })}
                </div>
              </div>
            )
          })()}

          {/* Actionable Trader Takeaway */}
          <p className="text-[10px] text-muted font-ui leading-relaxed bg-surface/50 p-1.5 rounded-lg border border-border/40">
            💡 <strong className="text-text">Trading Insight:</strong> {
              optionsChain.length > 0 && putWallStrike && callWallStrike
                ? (decisionMatrix.isPosGamma
                    ? `Dealers are long gamma (selling rallies, buying dips); price tends to mean-revert / pin between ₹${Number(putWallStrike).toLocaleString('en-IN')} (Put Wall) and ₹${Number(callWallStrike).toLocaleString('en-IN')} (Call Wall).`
                    : `Dealers are short gamma (buying rallies, selling drops); volatility expansion & breakout risk is elevated away from Flip ${data?.zero_gamma ? `₹${Number(data.zero_gamma).toLocaleString('en-IN')}` : 'level'} (walls: ₹${Number(putWallStrike).toLocaleString('en-IN')} – ₹${Number(callWallStrike).toLocaleString('en-IN')}).`)
                : dataState === 'BROKER_REQUIRED'
                ? `Live ${underlying} spot is active at ₹${Number(spot).toLocaleString('en-IN')}. Connect broker to compute dealer gamma walls and zero flip level.`
                : 'Awaiting real-time option chain data to compute dealer pinning walls.'
            }
          </p>
        </div>

        {/* Card 2: Delta Neutral Hedging Recommendation (4 Cols) */}
        {(() => {
          const resolvedLotSize = canonicalLotSize
          const isLivePortfolioDelta = deltaHedge?.provenance === 'LIVE_PORTFOLIO_GREEKS'
          const rawDelta = deltaHedge?.net_delta != null ? Number(deltaHedge.net_delta) : 0
          const scaledDelta = Number((rawDelta * deskPosScale).toFixed(2))
          const hasActiveDelta = Math.abs(scaledDelta) >= 0.05
          const strikeStep = underlying === 'BANKNIFTY' ? 100 : underlying === 'SENSEX' ? 100 : underlying === 'MIDCPNIFTY' ? 25 : underlying === 'FINNIFTY' ? 50 : 50
          const atmStrike = spot ? Math.round(spot / strikeStep) * strikeStep : null
          const hedgeOptType = scaledDelta > 0 ? 'PE' : 'CE'
          const hedgeContract = atmStrike ? `${underlying} ${atmStrike} ${hedgeOptType}` : `${underlying} ATM ${hedgeOptType}`
          const hedgeAction = 'BUY'
          const hedgeLots = Math.max(1, Math.round(Math.abs(scaledDelta)))
          const hedgeQty = hedgeLots * resolvedLotSize
          const lossPer1Pct = Math.abs(Math.round(scaledDelta * resolvedLotSize * (spot || 0) * 0.01))
          const hedgeStrikeRow = atmStrike
            ? optionsChain.find((r) => Math.abs(Number(r.strike) - Number(atmStrike)) < (strikeStep * 0.5))
            : null
          const hedgeAskPrem = hedgeStrikeRow
            ? Number((hedgeOptType === 'PE' ? (hedgeStrikeRow.puts_ask || hedgeStrikeRow.puts_ltp) : (hedgeStrikeRow.calls_ask || hedgeStrikeRow.calls_ltp)) || 0)
            : 0
          const estOptionCost = hedgeAskPrem > 0 ? Math.round(hedgeQty * hedgeAskPrem) : null

          return (
            <div className="lg:col-span-4 bg-panel border border-border/80 rounded-xl p-3 shadow-xs space-y-2">
              <div className="flex items-center justify-between border-b border-border/50 pb-1.5 flex-wrap gap-1">
                <div className="flex items-center gap-1.5">
                  <span className="text-[11px] font-bold uppercase tracking-wider text-muted flex items-center gap-1">
                    <span>⚡</span> DELTA HEDGING &amp; RISK
                  </span>
                  <span className={`text-[9.5px] font-mono font-bold px-1.5 py-0.2 rounded border ${
                    isLivePortfolioDelta
                      ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                      : 'bg-sky-500/10 border-sky-500/30 text-sky-400'
                  }`} title={isLivePortfolioDelta ? 'Live portfolio net delta' : 'Simulated 1-lot ATM benchmark (no active position detected)'}>
                    {isLivePortfolioDelta ? 'LIVE BOOK' : 'SIMULATED 1L'}
                  </span>
                </div>
                <div className="flex items-center gap-1">
                  {[
                    { label: '1L', val: 1 },
                    { label: '2L', val: 2 },
                    { label: '5L', val: 5 },
                  ].map((sc) => (
                    <button
                      key={sc.val}
                      onClick={() => setDeskPosScale(sc.val)}
                      className={`px-1.5 py-0.5 rounded text-[11px] font-mono font-bold transition-all cursor-pointer ${
                        deskPosScale === sc.val ? 'bg-amber text-black' : 'bg-surface text-muted hover:text-text'
                      }`}
                      title={`Scale position by ${sc.label}`}
                    >
                      {sc.label}
                    </button>
                  ))}
                  <span className={`text-[11px] font-mono font-bold px-1.5 py-0.5 rounded border ml-1 ${
                    !hasActiveDelta
                      ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-600 dark:text-emerald-400'
                      : scaledDelta > 0
                      ? 'bg-cyan-500/10 border-cyan-500/30 text-cyan-700 dark:text-cyan-400'
                      : 'bg-rose-500/10 border-rose-500/30 text-rose-700 dark:text-rose-400'
                  }`}>
                    {!hasActiveDelta ? 'DELTA NEUTRAL' : scaledDelta > 0 ? 'LONG Δ' : 'SHORT Δ'}
                  </span>
                </div>
              </div>

              {/* Visual Delta Balance Needle Meter */}
              <div className="bg-surface/70 border border-border/60 rounded-lg p-2 space-y-1">
                <div className="flex items-center justify-between text-[11px] font-mono text-muted">
                  <span className="text-rose-600 dark:text-rose-400">Short (-1.0)</span>
                  <span className="text-emerald-600 dark:text-emerald-400 font-bold">Neutral Zone</span>
                  <span className="text-cyan-700 dark:text-cyan-400">Long (+1.0)</span>
                </div>
                <div className="relative h-2 w-full bg-border/40 rounded-full overflow-hidden flex items-center">
                  <div className="absolute left-[45%] right-[45%] top-0 bottom-0 bg-emerald-500/30 border-x border-emerald-400/50" />
                  <div
                    className="absolute top-0 bottom-0 w-2 -ml-1 bg-gradient-to-r from-amber to-amber-light rounded-full shadow-xs transition-all duration-300"
                    style={{
                      left: `${((Math.max(-1.0, Math.min(1.0, scaledDelta)) + 1.0) / 2.0) * 100}%`,
                    }}
                  />
                </div>
                <div className="flex justify-between items-center text-[11px] text-muted font-mono">
                  <span>Net Δ: <strong className="text-text">{scaledDelta >= 0 ? '+' : ''}{scaledDelta.toFixed(2)} Δ ({Math.round(scaledDelta * resolvedLotSize)} shares)</strong></span>
                  <span>₹/1%: <strong className="text-cyan-700 dark:text-cyan-400">₹{lossPer1Pct.toLocaleString('en-IN')}</strong></span>
                </div>
              </div>

              {/* Actionable Hedge Recipes */}
              <div className="space-y-1.5 text-xs font-mono">
                <div className="bg-surface/80 p-2 rounded-lg border border-border/60">
                  <div className="flex items-center justify-between">
                    <span className="text-[11px] text-muted block">Hedge Execution Blueprint</span>
                    <button
                      onClick={() => setShowDeskWhy(!showDeskWhy)}
                      className="text-[11px] text-amber hover:underline cursor-pointer flex items-center gap-0.5"
                    >
                      <span>{showDeskWhy ? '▲ Hide' : '▼ Why?'}</span>
                    </button>
                  </div>
                  <span className="font-bold text-emerald-600 dark:text-emerald-400 text-[11px] block truncate mt-0.5">
                    {hasActiveDelta
                      ? `${hedgeAction} ${hedgeLots} Lot${hedgeLots > 1 ? 's' : ''} (${hedgeQty} Qty) ${hedgeContract}`
                      : '✅ Delta Balanced (No Directional Options Hedge Required)'}
                  </span>
                </div>

                {/* Expandable Why & When Narrative */}
                {showDeskWhy && (
                  <div className="bg-surface/90 border border-amber/30 rounded-lg p-2 space-y-1 text-[10px] font-ui text-text/90 leading-tight">
                    <p className="font-bold text-amber">💡 Monetary Risk Rationale:</p>
                    {hasActiveDelta ? (
                      <>
                        <p>
                          Holding {deskPosScale} lot{deskPosScale > 1 ? 's' : ''} with {scaledDelta >= 0 ? '+' : ''}{scaledDelta.toFixed(2)} delta exposes you to ~₹{lossPer1Pct.toLocaleString('en-IN')} loss per 1% adverse drift in {underlying}.
                        </p>
                        <p className="text-muted font-mono pt-0.5">Trigger: When {underlying} drifts &gt; ±0.75% (±{Math.round((spot || 0) * 0.0075)} pts).</p>
                      </>
                    ) : (
                      <p>
                        Portfolio delta is balanced within the neutral threshold (±0.05 Δ). No rebalancing hedge order is needed at this time.
                      </p>
                    )}
                  </div>
                )}

                <div className="grid grid-cols-2 gap-1.5 text-[10px]">
                  <div className="bg-surface/80 p-1.5 px-2 rounded-lg border border-border/60">
                    <span className="text-[10px] text-muted block">Gamma Risk</span>
                    <span className="font-bold text-text">{deltaHedge?.net_gamma ?? '0.00'} Γ</span>
                  </div>
                  <div className="bg-surface/80 p-1.5 px-2 rounded-lg border border-border/60">
                    <span className="text-[10px] text-muted block">Est. Option Premium</span>
                    <span className="font-bold text-text">
                      {!hasActiveDelta ? '₹0' : estOptionCost != null ? `₹${estOptionCost.toLocaleString('en-IN')}` : '—'}
                    </span>
                  </div>
                </div>

                <div className="pt-0.5">
                  {hasActiveDelta ? (
                    <button
                      onClick={() => {
                        if (onOpenOrderTicket) {
                          onOpenOrderTicket({
                            symbol: hedgeContract,
                            exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                            price: hedgeAskPrem > 0 ? hedgeAskPrem : undefined,
                            lotSize: resolvedLotSize,
                            qty: hedgeQty,
                            quantity: hedgeQty,
                            side: hedgeAction,
                            expiry: selectedExpiry || data?.expiry || undefined,
                            segment: 'OPTIONS',
                          })
                        } else {
                          sendDraft(`execute delta hedge: ${hedgeAction} ${hedgeLots} lots (${hedgeQty} qty) ${hedgeContract}`)
                        }
                      }}
                      className="w-full py-1.5 px-2.5 rounded-lg bg-gradient-to-r from-emerald-500 to-teal-500 hover:brightness-110 text-black font-bold text-[11px] uppercase tracking-wide transition-all shadow-xs cursor-pointer flex items-center justify-center gap-1"
                    >
                      <span>⚡</span> Stage 1-Click Option Hedge ({hedgeLots} Lot{hedgeLots > 1 ? 's' : ''})
                    </button>
                  ) : (
                    <button
                      disabled
                      className="w-full py-1.5 px-2.5 rounded-lg bg-surface border border-border/60 text-muted font-bold text-[11px] uppercase tracking-wide opacity-70 cursor-not-allowed flex items-center justify-center gap-1"
                    >
                      <span>✓</span> Delta Balanced (No Hedge Needed)
                    </button>
                  )}
                </div>
              </div>
            </div>
          )
        })()}

        {/* Card 3: Dynamic IV Smile & Skew Curve (4 Cols) */}
        <div className="lg:col-span-4 bg-panel border border-border/80 rounded-xl p-3 shadow-xs space-y-2">
          <div className="flex items-center justify-between border-b border-border/50 pb-1.5">
            <span className="text-[11px] font-bold uppercase tracking-wider text-muted flex items-center gap-1">
              <span>📈</span> VOLATILITY SMILE &amp; SKEW
            </span>
            <span className="text-[11px] text-amber font-mono font-bold px-1.5 py-0.5 rounded bg-amber/10 border border-amber/30">
              {dynamicSkew ? dynamicSkew.label.toUpperCase() : 'BALANCED SKEW'}
            </span>
          </div>

          {/* Interactive Dynamic SVG Smile Curve */}
          <div className="h-28 w-full relative flex items-center justify-center bg-surface/80 rounded-lg border border-border/60 p-1.5">
            <svg className="w-full h-full" viewBox="0 0 240 90">
              {/* Grid lines */}
              <line x1="0" y1="20" x2="240" y2="20" stroke="currentColor" className="text-border/60" strokeDasharray="3" />
              <line x1="0" y1="45" x2="240" y2="45" stroke="currentColor" className="text-border/60" strokeDasharray="3" />
              <line x1="0" y1="70" x2="240" y2="70" stroke="currentColor" className="text-border/60" strokeDasharray="3" />

              {/* Spot Marker Line (Pink) */}
              <line x1="120" y1="0" x2="120" y2="90" stroke="#f43f5e" strokeWidth="1.2" strokeDasharray="2" />
              <text x="123" y="12" fill="#f43f5e" fontSize="7" fontFamily="monospace" fontWeight="bold">
                Spot: {Math.round(spot)}
              </text>

              {/* Put IV Curve (Amber) */}
              {svgPoints && (
                <polyline
                  fill="none"
                  stroke="#f59e0b"
                  strokeWidth="2.2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                  points={svgPoints}
                />
              )}

              {/* Call IV Curve (Cyan) */}
              <polyline
                fill="none"
                stroke="#06b6d4"
                strokeWidth="1.8"
                strokeLinecap="round"
                strokeLinejoin="round"
                strokeDasharray="4 2"
                points={callSvgPoints || svgPoints || ""}
              />

              {/* ATM Circle Point */}
              <circle cx="120" cy="68" r="3" fill="#f59e0b" className="animate-pulse" />
              <text x="124" y="78" fill="#f59e0b" fontSize="7" fontFamily="monospace" fontWeight="bold">
                ATM ({atmIVDisplay > 0 ? `${atmIVDisplay.toFixed(1)}%` : '—'})
              </text>
            </svg>
          </div>

          <div className="flex justify-between items-center text-[11px] font-mono text-muted bg-surface/50 p-1.5 rounded-lg border border-border/40">
            <span className="flex items-center gap-1 text-amber">
              <span className="w-1.5 h-1 bg-amber rounded-full inline-block" /> Put IV ({dynamicSkew ? `${dynamicSkew.putIV}%` : (ivSkew[0]?.iv != null ? `${ivSkew[0].iv}%` : '—')})
            </span>
            <span className="text-cyan-700 dark:text-cyan-400 font-bold">ATM ({atmIVDisplay > 0 ? `${atmIVDisplay.toFixed(1)}%` : '—'})</span>
            <span className="flex items-center gap-1 text-cyan-700 dark:text-cyan-400">
              <span className="w-1.5 h-1 bg-cyan-500 rounded-full inline-block" /> Call IV ({dynamicSkew ? `${dynamicSkew.callIV}%` : (ivSkew[ivSkew.length - 1]?.iv != null ? `${ivSkew[ivSkew.length - 1].iv}%` : '—')})
            </span>
          </div>

          {/* Skew-Aware Strategy Action Chip */}
          <button
            onClick={() => {
              if (dynamicSkew && dynamicSkew.diff >= 2.0) {
                sendDraft(`Build a high-probability Bull Put spread for ${underlying} to exploit elevated put skew (+${dynamicSkew.diff.toFixed(1)}%)`)
              } else if (dynamicSkew && dynamicSkew.diff <= -2.0) {
                sendDraft(`Build a defined-risk Bear Call spread for ${underlying} to exploit elevated call skew (+${Math.abs(dynamicSkew.diff).toFixed(1)}%)`)
              } else {
                setIsSpreadsOptimizerOpen(true)
              }
            }}
            className="w-full py-1 px-2 rounded-lg bg-surface hover:bg-amber/10 border border-border/70 hover:border-amber/40 text-[10px] font-mono font-bold text-amber transition-all cursor-pointer flex items-center justify-center gap-1"
          >
            {dynamicSkew && dynamicSkew.diff >= 2.0 ? (
              <><span>🎯</span> Harvest Put Skew (+{dynamicSkew.diff.toFixed(1)}% • Bull Put Spread)</>
            ) : dynamicSkew && dynamicSkew.diff <= -2.0 ? (
              <><span>🎯</span> Harvest Call Skew (+{Math.abs(dynamicSkew.diff).toFixed(1)}% • Bear Call Spread)</>
            ) : (
              <><span>⚖️</span> Balanced Skew ({dynamicSkew ? `${dynamicSkew.diff >= 0 ? '+' : ''}${dynamicSkew.diff.toFixed(1)}%` : 'Flat'}) • Optimize Spreads</>
            )}
          </button>
        </div>
      </div>
      )}

      {/* Order Flow Blast Radar: High-Density Institutional Surge Strip */}
      {blastRadar && blastRadar.length > 0 && (
        <div className="bg-panel border border-amber/40 rounded-xl p-2.5 shadow-xs space-y-2">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/40 pb-1.5">
            <div className="flex items-center gap-1.5">
              <span className="text-base">🔥</span>
              <span className="text-xs font-bold font-mono uppercase tracking-wider text-amber">
                ORDER FLOW BLAST RADAR ({blastRadar.length} Active Surges)
              </span>
              <span className="px-1.5 py-0.2 rounded text-[10px] font-bold font-mono bg-amber/20 text-amber border border-amber/40">
                {blastRadar.some((p) => Number(p.imbalance_ratio || 0) >= 1.6)
                  ? '> 1.6× Buyer Queue Imbalance'
                  : 'Vol/OI Surge & OI Unwind'}
              </span>
            </div>
            <span className="text-[11px] font-mono text-muted hidden sm:inline">
              Click strike to center in chain • Click Plan for execution roadmap
            </span>
          </div>

          <div className="flex items-center gap-2 overflow-x-auto pb-1 scrollbar-thin">
            {blastRadar.map((pick, pIdx) => {
              const isCall = pick.option_type === 'CE'
              return (
                <div
                  key={pIdx}
                  className={`shrink-0 flex items-center gap-2 px-2.5 py-1.5 rounded-lg border text-xs font-mono transition-all shadow-xs ${
                    isCall
                      ? 'bg-cyan-500/8 border-cyan-500/30 hover:border-cyan-400'
                      : 'bg-rose-500/8 border-rose-500/30 hover:border-rose-400'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => {
                      const row = sortedChain.findIndex((r) => Number(r.strike) === Number(pick.strike))
                      if (row >= 0 && !isPageSizeAll) {
                        const targetPage = Math.max(1, Math.ceil((row + 1) / pageSizeNum))
                        setChainPage(targetPage)
                      }
                      setTimeout(scrollToATM, 50)
                    }}
                    className="flex items-center gap-1 font-extrabold cursor-pointer hover:underline text-text"
                    title="Click to jump to strike in Options Chain"
                  >
                    <span className={isCall ? 'text-cyan-700 dark:text-cyan-400' : 'text-rose-600 dark:text-rose-400'}>
                      {pick.contract}
                    </span>
                    <span className={`text-[10px] px-1 py-0.2 rounded font-black ${
                      isCall ? 'bg-cyan-500/20 text-cyan-700 dark:text-cyan-300' : 'bg-rose-500/20 text-rose-700 dark:text-rose-300'
                    }`}>
                      {pick.option_type}
                    </span>
                  </button>

                  <span className="text-[11px] font-bold text-amber bg-amber-500/15 border border-amber-500/30 px-1.5 py-0.2 rounded">
                    ★ {pick.score}
                  </span>

                  <span className="text-[11px] font-bold text-emerald-600 dark:text-emerald-400 bg-emerald-500/15 border border-emerald-500/30 px-1.5 py-0.2 rounded">
                    ⚡ {pick.imbalance || (Number(pick.imbalance_ratio || 0) >= 1.2
                      ? `${pick.imbalance_ratio}x ${pick.side === 'SELL' ? 'Sellers' : 'Buyers'}`
                      : (pick.vol_oi_ratio ? `${pick.vol_oi_ratio}x Vol/OI` : 'OI Unwind'))}
                  </span>

                  <span className="text-[10px] text-muted">
                    ₹{pick.ask || pick.bid}
                  </span>

                  <div className="flex items-center gap-1 pl-1 border-l border-border/50">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation()
                        handleOpenBlastPopover(pick, e.currentTarget)
                      }}
                      className="px-1.5 py-0.5 rounded bg-surface hover:bg-elevated border border-border/70 text-amber hover:text-amber text-[11px] font-bold transition-all cursor-pointer"
                      title="View Actionable Roadmap & Blueprint"
                    >
                      📋 Plan
                    </button>

                    <button
                      type="button"
                      onClick={() =>
                        onOpenOrderTicket &&
                        onOpenOrderTicket({
                          symbol: pick.contract,
                          exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                          price: pick.ask || pick.bid,
                          side: pick.side || 'BUY',
                          orderType: 'BUY',
                          segment: 'OPTIONS',
                        })
                      }
                      className={`px-2 py-0.5 rounded font-extrabold text-[11px] transition-all shadow-xs cursor-pointer ${
                        isCall
                          ? 'bg-cyan-500 hover:bg-cyan-400 text-black'
                          : 'bg-rose-500 hover:bg-rose-400 text-white'
                      }`}
                      title="Stage Order in Ticket"
                    >
                      🚀 Stage
                    </button>

                    <button
                      type="button"
                      onClick={() => handleSendTelegramBlast(pick)}
                      className="px-1.5 py-0.5 rounded bg-surface hover:bg-elevated border border-border/70 text-text hover:text-amber text-[11px] font-bold transition-all cursor-pointer"
                      title="Send alert to Telegram"
                    >
                      📲
                    </button>
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )}

      {/* Bottom Full-Width Institutional Options Chain Table */}
      {(() => {
        const maxCallOIVal = Math.max(...optionsChain.map((r) => parseFloat(String(r.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0), 1)
        const maxPutOIVal = Math.max(...optionsChain.map((r) => parseFloat(String(r.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0), 1)

        return (
          <div className="bg-panel border border-border/80 rounded-2xl p-4 shadow-md space-y-3">
            {/* Top Table Control Toolbar */}
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/50 pb-3">
              <div className="flex flex-wrap items-center gap-2.5">
                <div className="flex items-center gap-1.5">
                  <span className="text-amber font-bold">⛓️</span>
                  <span className="text-xs font-bold uppercase tracking-wider text-text font-mono">
                    {underlying} OPTIONS CHAIN
                  </span>
                  <span className="text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-400 font-mono font-bold border border-emerald-500/30">
                    Spot: {spot > 0 ? `₹${Number(spot).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : 'Fetching...'}
                  </span>
                </div>

                {/* Key Structural Wall Badges */}
                <div className="flex items-center gap-1.5 text-[10px] font-mono hidden md:flex">
                  {callWallStrike && (
                    <span className="px-2 py-0.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-400 font-bold" title="Highest Call OI - Institutional Resistance">
                      🛡️ Call Wall: ₹{Number(callWallStrike).toLocaleString('en-IN')}
                    </span>
                  )}
                  {putWallStrike && (
                    <span className="px-2 py-0.5 rounded bg-amber/15 border border-amber/30 text-amber font-bold" title="Highest Put OI - Institutional Support">
                      🏰 Put Wall: ₹{Number(putWallStrike).toLocaleString('en-IN')}
                    </span>
                  )}
                  {maxPain > 0 && (
                    <span className="px-2 py-0.5 rounded bg-rose-500/15 border border-rose-500/30 text-rose-400 font-bold" title="Expiry Pin Level">
                      🎯 Max Pain: ₹{Number(maxPain).toLocaleString('en-IN')}
                    </span>
                  )}
                </div>
              </div>

              {/* Table Controls: View Mode + Visual Bars + Strike Filter + Sorting + Page Size */}
              <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
                {/* View Mode Toggle: Standard vs Greeks */}
                <div className="flex items-center gap-0.5 bg-surface border border-border/60 p-0.5 rounded-lg text-[10px]">
                  <button
                    onClick={() => setChainViewMode('STANDARD')}
                    className={`px-2 py-0.5 rounded font-bold transition-all cursor-pointer ${
                      chainViewMode === 'STANDARD' ? 'bg-amber text-black shadow-xs' : 'text-muted hover:text-text'
                    }`}
                  >
                    📊 Standard
                  </button>
                  <button
                    onClick={() => setChainViewMode('GREEKS')}
                    className={`px-2 py-0.5 rounded font-bold transition-all cursor-pointer ${
                      chainViewMode === 'GREEKS' ? 'bg-amber text-black shadow-xs' : 'text-muted hover:text-text'
                    }`}
                  >
                    🔬 Greeks (Δ, Γ, Θ, ν)
                  </button>
                </div>

                {/* Depth Bars Toggle */}
                <button
                  onClick={() => setShowVisualBars(!showVisualBars)}
                  className={`px-2 py-0.5 rounded text-[10px] border transition-all cursor-pointer ${
                    showVisualBars
                      ? 'bg-emerald-500/20 border-emerald-500/40 text-emerald-400 font-bold'
                      : 'bg-surface border-border/60 text-muted hover:text-text'
                  }`}
                  title="Toggle horizontal visual open interest depth bars"
                >
                  🔥 Depth Bars: {showVisualBars ? 'ON' : 'OFF'}
                </button>

                {/* Center on ATM Button */}
                <button
                  onClick={() => {
                    if (atmSortedIndex >= 0 && !isPageSizeAll) {
                      const targetPage = Math.max(1, Math.ceil((atmSortedIndex + 1) / pageSizeNum))
                      setChainPage(targetPage)
                    }
                    setTimeout(scrollToATM, 50)
                  }}
                  className="flex items-center gap-1 px-2 py-0.5 rounded bg-amber/20 hover:bg-amber hover:text-black text-amber border border-amber/50 font-bold text-[10px] transition-all cursor-pointer shadow-xs"
                  title="Jump to and center on At-The-Money (Spot) strike"
                >
                  <span>🎯</span>
                  <span>Center on ATM</span>
                </button>

                {/* Strike Filter Chips */}
                <div className="flex items-center gap-0.5 bg-surface border border-border/60 p-0.5 rounded-lg text-[10px]">
                  {[
                    { id: 'ATM_5', label: 'ATM ±5' },
                    { id: 'ATM_10', label: 'ATM ±10' },
                    { id: 'ATM_15', label: 'ATM ±15' },
                    { id: 'ALL', label: 'All Strikes' },
                  ].map((f) => (
                    <button
                      key={f.id}
                      onClick={() => {
                        setStrikeFilter(f.id)
                        setChainPage(1)
                      }}
                      className={`px-1.5 py-0.5 rounded transition-all cursor-pointer ${
                        strikeFilter === f.id ? 'bg-amber text-black font-bold' : 'text-muted hover:text-text'
                      }`}
                    >
                      {f.label}
                    </button>
                  ))}
                </div>

                {/* Sort Selector */}
                <div className="flex items-center gap-1">
                  <select
                    value={chainSort}
                    onChange={(e) => {
                      setChainSort(e.target.value)
                      setChainPage(1)
                    }}
                    className="bg-surface border border-border/60 text-text rounded px-1.5 py-0.5 text-[10px] font-mono focus:outline-none cursor-pointer"
                  >
                    <option value="strike_asc">Strike (Low → High)</option>
                    <option value="strike_desc">Strike (High → Low)</option>
                    <option value="call_oi_desc">Highest Call OI</option>
                    <option value="put_oi_desc">Highest Put OI</option>
                  </select>
                </div>

                {/* Page Size Selector */}
                <div className="flex items-center gap-1">
                  {[15, 25, 50, 'ALL'].map((sz) => (
                    <button
                      key={sz}
                      onClick={() => {
                        setPageSize(sz)
                        setChainPage(1)
                      }}
                      className={`px-1.5 py-0.5 rounded text-[10px] font-mono cursor-pointer ${
                        chainPageSize === sz ? 'bg-amber text-black font-bold' : 'bg-surface text-muted hover:text-text border border-border/40'
                      }`}
                    >
                      {sz}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            {/* Matrix Table or Institutional Disconnected / Loading Notice */}
            {paginatedChain.length === 0 ? (
              <div className="p-8 text-center bg-surface/60 rounded-xl border border-dashed border-border/80 space-y-3">
                <div className="w-12 h-12 rounded-full bg-amber/10 border border-amber/30 text-amber flex items-center justify-center text-xl mx-auto">
                  {fetchError ? '⚠️' : dataState === 'BROKER_REQUIRED' ? '🔒' : '⏳'}
                </div>
                <div className="max-w-md mx-auto space-y-1">
                  <h3 className="text-sm font-bold font-mono text-text">
                    {fetchError
                      ? 'Options Feed Reconnecting...'
                      : dataState === 'BROKER_REQUIRED'
                      ? 'BSE SENSEX Spot Streaming • Broker Required for BFO Chain'
                      : loading
                      ? 'Streaming Real-Time Option Chain & Greeks...'
                      : 'No Active Contracts Found'}
                  </h3>
                  <p className="text-xs text-muted font-ui">
                    {fetchError
                      ? `Unable to connect to live chain feed for ${underlying} (${fetchError}). Click Retry below to re-establish connection.`
                      : dataState === 'BROKER_REQUIRED'
                      ? brokerNote || 'Live SENSEX index spot price is streaming real-time from BSE. Connect your broker (Zerodha Kite, Dhan, Shoonya, or Fyers) to stream real-time BFO options depth, Greeks, and execute orders.'
                      : loading
                      ? 'Connecting to exchange live feed and deriving volatility surface...'
                      : 'No option contracts found for the selected expiry. Try selecting another expiry or instrument.'}
                  </p>
                </div>
                {fetchError && (
                  <div className="flex flex-wrap items-center justify-center gap-2 pt-2">
                    <button
                      onClick={() => fetchGex(false)}
                      className="px-3 py-1.5 rounded-lg bg-amber text-black font-bold font-mono text-xs hover:brightness-110 cursor-pointer shadow-xs"
                    >
                      🔄 Retry Connection
                    </button>
                    <button
                      onClick={() => handleSelectSymbol('NIFTY')}
                      className="px-3 py-1.5 rounded-lg bg-surface border border-border/80 text-text font-bold font-mono text-xs hover:text-amber cursor-pointer"
                    >
                      Switch to NIFTY
                    </button>
                  </div>
                )}
                {dataState === 'BROKER_REQUIRED' && !fetchError && (
                  <div className="flex flex-wrap items-center justify-center gap-2 pt-2">
                    <button
                      onClick={() => handleSelectSymbol('NIFTY')}
                      className="px-3 py-1.5 rounded-lg bg-amber text-black font-bold font-mono text-xs hover:brightness-110 cursor-pointer shadow-xs"
                    >
                      Switch to NIFTY (Live Open Chain)
                    </button>
                    <button
                      onClick={() => handleSelectSymbol('BANKNIFTY')}
                      className="px-3 py-1.5 rounded-lg bg-surface border border-border/80 text-text font-bold font-mono text-xs hover:text-amber cursor-pointer"
                    >
                      Switch to BANKNIFTY
                    </button>
                    <button
                      onClick={() => sendDraft('How do I connect my broker for BSE SENSEX options?')}
                      className="px-3 py-1.5 rounded-lg bg-surface border border-border/80 text-muted font-mono text-xs hover:text-text cursor-pointer"
                    >
                      Broker Setup Guide
                    </button>
                  </div>
                )}
              </div>
            ) : (
              <div ref={tableContainerRef} className="overflow-x-auto rounded-xl border border-border/50 max-h-[620px] overflow-y-auto relative scrollbar-thin">
                <table className="w-full text-xs font-mono text-left border-collapse">
                  <thead className="sticky top-0 z-20 bg-surface shadow-xs">
                    {/* Category Super-Headers */}
                    <tr className="bg-elevated/80 text-[10px] uppercase font-bold tracking-wider border-b border-border/70">
                      <th colSpan={chainViewMode === 'STANDARD' ? 6 : 6} className="py-1 px-3 text-cyan-700 dark:text-cyan-400 text-center border-r border-border/60 bg-cyan-500/10 dark:bg-cyan-950/30">
                        ◄ CALL OPTIONS (CE)
                      </th>
                      <th className="py-1 px-3 text-amber text-center bg-surface font-extrabold border-x border-border/80">
                        STRIKE
                      </th>
                      <th colSpan={chainViewMode === 'STANDARD' ? 6 : 6} className="py-1 px-3 text-rose-700 dark:text-rose-400 text-center border-l border-border/60 bg-rose-500/10 dark:bg-rose-950/30">
                        PUT OPTIONS (PE) ►
                      </th>
                    </tr>

                    {/* Column Headers */}
                    <tr className="border-b border-border/60 text-[10px] text-muted uppercase bg-surface/90">
                      {chainViewMode === 'STANDARD' ? (
                        <>
                          <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400" title="Open Interest · Total outstanding Call contracts held by market participants · High OI = institutional buildup. Call Wall = maximum OI strike = resistance.">OI (Depth)</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="OI Change · Session-over-session shift in open interest · +OI with rising price = long buildup (bullish). -OI with falling price = long unwinding (bearish).">OI Chg</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="Gamma Exposure (GEX) · Net dollar gamma dealers must delta-hedge per 1% move · +GEX = dealers buy dips (pinning); -GEX = dealers amplify moves (breakout fuel).">GEX</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="Implied Volatility · Market's forecast of future price swing over the option's life · IV Rising = premium expensive, sell premium. IV Falling = cheap, buy options.">IV</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="Bid Price · Highest price a buyer will pay for this option · Execute BUY at Ask; execute SELL at Bid.">Bid</th>
                          <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400 border-r border-border/60" title="Ask Price · Lowest price a seller will accept · Tight Bid–Ask spread = liquid; wide spread = illiquid, avoid market orders.">Ask</th>
                        </>
                      ) : (
                        <>
                          <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400" title="Delta (Δ) · Rate of change of option price per ₹1 move in spot · Call Δ 0→+1; Put Δ -1→0. ATM ≈ 0.50. Use delta to size positions for desired directional exposure.">Delta (Δ)</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="Gamma (Γ) · Rate of change of Delta per ₹1 move in spot · High near ATM & expiry. Long gamma profits from large moves; short gamma requires constant hedging.">Gamma (Γ)</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="Theta (Θ) · Daily time value decay of the option in ₹ · Theta is negative for buyers (cost of holding). Sell near-expiry options to harvest theta decay.">Theta (Θ)</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="Vega (ν) · Sensitivity of option price to a 1% change in Implied Volatility · Buy options before earnings/events (IV expansion). Sell after events (IV crush).">Vega (ν)</th>
                          <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400" title="Bid Price · Highest price a buyer will pay · Use Bid to execute SELL orders efficiently.">Bid</th>
                          <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400 border-r border-border/60" title="Ask Price · Lowest seller price · Use Ask to execute BUY orders efficiently.">Ask</th>
                        </>
                      )}

                      <th className="py-2 px-3 text-center bg-elevated text-text font-extrabold border-x border-border/80" title="Strike Price · The price at which the option contract can be exercised · ATM = nearest to Spot. ITM calls (Δ>0.5) move most with spot. OTM options are pure time value.">
                        STRIKE
                      </th>

                      {chainViewMode === 'STANDARD' ? (
                        <>
                          <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 border-l border-border/60 text-right" title="Bid Price · Highest price a buyer will pay for this Put · Execute BUY at Ask; execute SELL at Bid.">Bid</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="Ask Price · Lowest seller price for this Put · Tight spread = liquid; wide spread = illiquid.">Ask</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="Implied Volatility · Market's expected move priced into this Put · Put IV > Call IV = skew favors downside protection, often near support.">IV</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="Gamma Exposure (GEX) · Net dollar gamma from Puts · High put GEX = dealers buying on dips to hedge short puts = support magnet.">GEX</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="OI Change · Session shift in Put open interest · +Put OI = put buying/selling pressure. High Put OI = support floor (Put Wall).">OI Chg</th>
                          <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 text-right" title="Open Interest · Total outstanding Put contracts · Maximum Put OI strike = Put Wall = institutional support floor.">OI (Depth)</th>
                        </>
                      ) : (
                        <>
                          <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 border-l border-border/60 text-right" title="Bid Price · Highest price a buyer will pay for this Put.">Bid</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="Ask Price · Lowest price a seller will accept for this Put.">Ask</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="Vega (ν) · Sensitivity to 1% IV change · Buy before events for vega gains; sell after events to harvest IV crush.">Vega (ν)</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="Theta (Θ) · Daily time decay in ₹ for this Put · Theta accelerates as expiry nears. Sell near-expiry OTM puts to collect theta.">Theta (Θ)</th>
                          <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right" title="Gamma (Γ) · Rate of Delta change per ₹1 spot move · High put gamma near ATM. Short put gamma risks rapid delta acceleration on sell-offs.">Gamma (Γ)</th>
                          <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 text-right" title="Delta (Δ) · Put delta ranges -1→0. ATM Put ≈ -0.50. Use |Δ| to assess directional exposure of put positions.">Delta (Δ)</th>
                        </>
                      )}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-border/20">
                    {paginatedChain.map((row) => {
                      const isATM = row.is_atm
                      const isCallITM = spot > 0 ? Number(row.strike) < spot : false
                      const isPutITM = spot > 0 ? Number(row.strike) > spot : false
                      const isCallWall = callWallStrike != null && Number(row.strike) === Number(callWallStrike)
                      const isPutWall = putWallStrike != null && Number(row.strike) === Number(putWallStrike)
                      const isMaxPain = maxPain > 0 && Number(row.strike) === Number(maxPain)

                      const callOINum = parseFloat(String(row.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0
                      const putOINum = parseFloat(String(row.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0
                      const callOIWidth = Math.min(100, Math.round((callOINum / maxCallOIVal) * 100))
                      const putOIWidth = Math.min(100, Math.round((putOINum / maxPutOIVal) * 100))

                      const callOIChgIsPos = !String(row.calls_oi_chg || '').startsWith('-')
                      const putOIChgIsPos = !String(row.puts_oi_chg || '').startsWith('-')

                      const callIsBlast = Boolean(row.calls_blast)
                      const putIsBlast = Boolean(row.puts_blast)

                      const resolvedCallBlastData = row.calls_blast_data || (callIsBlast ? {
                        contract: `${underlying} ${row.strike} CE`,
                        strike: row.strike,
                        option_type: 'CE',
                        side: 'BUY',
                        action_recommendation: 'BUY (CALL MOMENTUM)',
                        score: row.calls_blast_score || 85,
                        blast_reason: row.calls_blast_reason || 'Surge in call volume and buyer aggression',
                        bid: row.calls_bid,
                        ask: row.calls_ask,
                        entry_range: `₹${(row.calls_bid * 0.95).toFixed(2)} – ₹${(row.calls_bid * 1.03).toFixed(2)}`,
                        stop_loss: Number((row.calls_bid * 0.75).toFixed(2)),
                        stop_loss_pct: '-25%',
                        target_1: Number((row.calls_bid * 1.35).toFixed(2)),
                        target_1_pct: '+35%',
                        target_2: Number((row.calls_bid * 1.65).toFixed(2)),
                        target_2_pct: '+65%',
                        risk_reward: '1:2.5',
                        when_to_buy: `Enter in range ₹${(row.calls_bid * 0.95).toFixed(2)} – ₹${(row.calls_bid * 1.03).toFixed(2)} while Spot holds support`,
                        when_to_wait: `DO NOT CHASE if premium > ₹${(row.calls_bid * 1.15).toFixed(2)}. Wait for dip.`,
                        profit_rule: `Book 50% at T1 (₹${(row.calls_bid * 1.35).toFixed(2)}), trail SL to Cost for T2.`,
                      } : null)

                      const resolvedPutBlastData = row.puts_blast_data || (putIsBlast ? {
                        contract: `${underlying} ${row.strike} PE`,
                        strike: row.strike,
                        option_type: 'PE',
                        side: 'BUY',
                        action_recommendation: 'BUY (PUT BREAKDOWN)',
                        score: row.puts_blast_score || 85,
                        blast_reason: row.puts_blast_reason || 'Put support liquidating / Downside breakdown volume',
                        bid: row.puts_bid,
                        ask: row.puts_ask,
                        entry_range: `₹${(row.puts_bid * 0.95).toFixed(2)} – ₹${(row.puts_bid * 1.03).toFixed(2)}`,
                        stop_loss: Number((row.puts_bid * 0.75).toFixed(2)),
                        stop_loss_pct: '-25%',
                        target_1: Number((row.puts_bid * 1.35).toFixed(2)),
                        target_1_pct: '+35%',
                        target_2: Number((row.puts_bid * 1.65).toFixed(2)),
                        target_2_pct: '+65%',
                        risk_reward: '1:2.5',
                        when_to_buy: `Enter in range ₹${(row.puts_bid * 0.95).toFixed(2)} – ₹${(row.puts_bid * 1.03).toFixed(2)} while Spot drifts lower`,
                        when_to_wait: `DO NOT CHASE if premium > ₹${(row.puts_bid * 1.15).toFixed(2)}. Wait for bounce.`,
                        profit_rule: `Book 50% at T1 (₹${(row.puts_bid * 1.35).toFixed(2)}), trail SL to Cost for T2.`,
                      } : null)

                      const bsCallGreeks = calculateGreeks(spot, row.strike, row.calls_iv, true, dteDays || 4)
                      const bsPutGreeks = calculateGreeks(spot, row.strike, row.puts_iv, false, dteDays || 4)
                      const callGreeks = {
                        callDelta: row.calls_delta != null ? Number(row.calls_delta).toFixed(2) : bsCallGreeks.callDelta,
                        gamma: row.calls_gamma != null ? (Number(row.calls_gamma) * 100).toFixed(3) : bsCallGreeks.gamma,
                        callTheta: row.calls_theta != null ? Number(row.calls_theta).toFixed(1) : bsCallGreeks.callTheta,
                        vega: row.calls_vega != null ? Number(row.calls_vega).toFixed(2) : bsCallGreeks.vega,
                      }
                      const putGreeks = {
                        putDelta: row.puts_delta != null ? Number(row.puts_delta).toFixed(2) : bsPutGreeks.putDelta,
                        gamma: row.puts_gamma != null ? (Number(row.puts_gamma) * 100).toFixed(3) : bsPutGreeks.gamma,
                        putTheta: row.puts_theta != null ? Number(row.puts_theta).toFixed(1) : bsPutGreeks.putTheta,
                        vega: row.puts_vega != null ? Number(row.puts_vega).toFixed(2) : bsPutGreeks.vega,
                      }
                      const callWideSpread = Number(row.calls_spread_pct || 0) > 2.0
                      const putWideSpread = Number(row.puts_spread_pct || 0) > 2.0

                      return (
                        <tr
                          key={row.strike}
                          ref={isATM ? atmRowRef : null}
                          className={`transition-colors group ${
                            isATM
                              ? 'bg-amber/20 border-y-2 border-amber font-bold shadow-xs'
                              : isMaxPain
                              ? 'bg-rose-500/10 border-l-4 border-l-rose-500 font-bold hover:bg-rose-500/15'
                              : isCallWall
                              ? 'bg-cyan-500/8 border-l-4 border-l-cyan-500 hover:bg-cyan-500/12'
                              : isPutWall
                              ? 'bg-amber-500/8 border-l-4 border-l-amber hover:bg-amber-500/12'
                              : 'hover:bg-elevated/70'
                          }`}
                        >
                          {/* CALL SIDE */}
                          {chainViewMode === 'STANDARD' ? (
                            <>
                              {/* Call OI with Visual Depth Bar */}
                              <td className={`py-2 px-2.5 relative font-mono text-xs ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                {showVisualBars && (
                                  <div
                                    className="absolute inset-y-1 right-0 bg-cyan-500/20 rounded-l border-r-2 border-cyan-400/60 pointer-events-none transition-all duration-300"
                                    style={{ width: `${callOIWidth}%` }}
                                  />
                                )}
                                <span className={`relative z-10 font-bold ${isCallWall ? 'text-cyan-700 dark:text-cyan-300 ring-1 ring-cyan-400/40 px-1 rounded bg-cyan-500/15 dark:bg-cyan-950/60' : 'text-text'}`}>
                                  {row.calls_oi}
                                </span>
                              </td>

                              {/* Call OI Change */}
                              <td className={`py-2 px-2 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                <span
                                  className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${
                                    callOIChgIsPos
                                      ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30'
                                      : 'bg-rose-500/15 text-rose-600 dark:text-rose-400 border border-rose-500/30'
                                  }`}
                                >
                                  {row.calls_oi_chg}
                                </span>
                              </td>

                              {/* Call GEX */}
                              <td className={`py-2 px-2 font-bold ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                <span className={String(row.calls_gex || '').startsWith('+') ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'}>
                                  {row.calls_gex}
                                </span>
                              </td>

                              {/* Call IV */}
                              <td className={`py-2 px-2 text-text/90 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                {row.calls_iv}
                              </td>

                              {/* Call Bid (Clickable to Buy) */}
                              <td className={`py-2 px-2 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'CE',
                                      action: 'BUY',
                                      price: row.calls_bid > 0 ? row.calls_bid : row.calls_ask,
                                      blastData: resolvedCallBlastData,
                                    })
                                  }
                                  className={`px-1.5 py-0.5 rounded border text-xs font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                                    callIsBlast
                                      ? 'bg-cyan-500/15 border-cyan-400 text-cyan-700 dark:text-cyan-300 ring-1 ring-cyan-400/50 shadow-xs hover:bg-cyan-500/25'
                                      : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
                                  }`}
                                  title={
                                    callIsBlast
                                      ? isMarketOpen
                                        ? `🚀 BLAST ALERT: ${row.calls_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                                        : `🌙 PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.`
                                      : 'Click to stage BUY Call Order'
                                  }
                                >
                                  <span>₹{row.calls_bid}</span>
                                  {callIsBlast && (
                                    <span
                                      onClick={(e) => {
                                        e.stopPropagation()
                                        handleOpenBlastPopover(resolvedCallBlastData, e.currentTarget)
                                      }}
                                      className={`text-[10px] tracking-wider uppercase px-1.5 py-0.5 rounded font-black hover:scale-110 transition-transform cursor-pointer shadow-xs border ${
                                        isMarketOpen
                                          ? 'bg-cyan-400 text-slate-950 animate-pulse border-cyan-300/40'
                                          : 'bg-cyan-950 text-cyan-300 border-cyan-700/60'
                                      }`}
                                      title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                                    >
                                      {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                                    </span>
                                  )}
                                </button>
                              </td>

                              {/* Call Ask (Clickable to Sell) */}
                              <td className={`py-2 px-2.5 border-r border-border/60 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'CE',
                                      action: 'SELL',
                                      price: row.calls_ask > 0 ? row.calls_ask : row.calls_bid,
                                      blastData: resolvedCallBlastData,
                                    })
                                  }
                                  className={`px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border font-bold text-xs transition-all cursor-pointer w-full text-center ${
                                    callWideSpread ? 'border-amber/60 text-amber' : 'border-border/60 text-text'
                                  }`}
                                  title={`Click to stage SELL Call Order${row.calls_turnover_cr ? ` • Turnover: ₹${row.calls_turnover_cr} Cr` : ''}${callWideSpread ? ` • Wide spread (${row.calls_spread_pct}%)` : ''}`}
                                >
                                  ₹{row.calls_ask}
                                </button>
                              </td>
                            </>
                          ) : (
                            /* GREEKS VIEW - CALLS */
                            <>
                              <td className={`py-2 px-2.5 text-cyan-700 dark:text-cyan-400 font-bold ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                +{callGreeks.callDelta}
                              </td>
                              <td className={`py-2 px-2 text-muted ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                {callGreeks.gamma}
                              </td>
                              <td className={`py-2 px-2 text-rose-600 dark:text-rose-400 font-semibold ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                {callGreeks.callTheta}
                              </td>
                              <td className={`py-2 px-2 text-emerald-600 dark:text-emerald-400 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                +{callGreeks.vega}
                              </td>
                              <td className={`py-2 px-2 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'CE',
                                      action: 'BUY',
                                      price: row.calls_bid > 0 ? row.calls_bid : row.calls_ask,
                                      blastData: resolvedCallBlastData,
                                    })
                                  }
                                  className={`px-1.5 py-0.5 rounded border text-xs font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                                    callIsBlast
                                      ? 'bg-cyan-500/15 border-cyan-400 text-cyan-700 dark:text-cyan-300 ring-1 ring-cyan-400/50 shadow-xs hover:bg-cyan-500/25'
                                      : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
                                  }`}
                                  title={
                                    callIsBlast
                                      ? isMarketOpen
                                        ? `🚀 BLAST ALERT: ${row.calls_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                                        : `🌙 PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.`
                                      : 'Click to stage BUY Call Order'
                                  }
                                >
                                  <span>₹{row.calls_bid}</span>
                                  {callIsBlast && (
                                    <span
                                      onClick={(e) => {
                                        e.stopPropagation()
                                        handleOpenBlastPopover(resolvedCallBlastData, e.currentTarget)
                                      }}
                                      className={`text-[10px] tracking-wider uppercase px-1.5 py-0.5 rounded font-black hover:scale-110 transition-transform cursor-pointer shadow-xs border ${
                                        isMarketOpen
                                          ? 'bg-cyan-400 text-slate-950 animate-pulse border-cyan-300/40'
                                          : 'bg-cyan-950 text-cyan-300 border-cyan-700/60'
                                      }`}
                                      title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                                    >
                                      {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                                    </span>
                                  )}
                                </button>
                              </td>
                              <td className={`py-2 px-2.5 border-r border-border/60 ${isCallITM ? 'bg-cyan-500/8 dark:bg-cyan-950/25' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'CE',
                                      action: 'SELL',
                                      price: row.calls_ask > 0 ? row.calls_ask : row.calls_bid,
                                      blastData: resolvedCallBlastData,
                                    })
                                  }
                                  className="px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border border-border/60 text-text font-bold text-xs transition-all cursor-pointer w-full text-center"
                                  title="Click to stage SELL Call Order"
                                >
                                  ₹{row.calls_ask}
                                </button>
                              </td>
                            </>
                          )}

                          {/* CENTER STRIKE COLUMN */}
                          <td
                            onClick={() => setIsPayoffModalOpen(true)}
                            className={`py-2 px-3 text-center font-bold border-x border-border/80 cursor-pointer transition-all ${
                              isATM
                                ? 'bg-amber text-black font-extrabold shadow-sm ring-2 ring-amber/60'
                                : 'bg-elevated/90 text-text hover:text-amber hover:bg-elevated'
                            }`}
                            title="Click to simulate multi-leg payoff centered at this strike"
                          >
                            <div className="flex flex-col items-center justify-center">
                              <span className="text-xs font-mono tracking-tight font-black">
                                {Number(row.strike).toLocaleString('en-IN')}
                              </span>
                              {/* Moneyness + Key Level Indicators */}
                              {isATM && spot > 0 && (
                                <span className="text-[10px] uppercase tracking-wider font-black bg-slate-900 text-amber dark:bg-black dark:text-amber px-1.5 py-0.5 rounded-sm mt-0.5 shadow-xs flex items-center gap-0.5" title="At-The-Money: Strike nearest to current Spot. Highest Gamma and Vega. Maximum time value. Delta ≈ 0.50.">
                                  <span>⚡</span> ATM (Spot: ₹{Number(spot).toFixed(0)})
                                </span>
                              )}
                              {!isATM && isCallITM && !isCallWall && !isPutWall && !isMaxPain && (
                                <span className="text-[10px] uppercase tracking-wider font-semibold text-cyan-700 dark:text-cyan-400 opacity-70 mt-0.5" title="In-The-Money (Call): Strike below Spot. Call has intrinsic value. Delta > 0.50. Moves closely with underlying. Lower time premium.">
                                  ITM
                                </span>
                              )}
                              {!isATM && isPutITM && !isCallWall && !isPutWall && !isMaxPain && (
                                <span className="text-[10px] uppercase tracking-wider font-semibold text-rose-600 dark:text-rose-400 opacity-70 mt-0.5" title="In-The-Money (Put): Strike above Spot. Put has intrinsic value. Put Delta < -0.50. Moves closely inverse to underlying.">
                                  ITM
                                </span>
                              )}
                              {isCallWall && !isATM && (
                                <span className="text-[10px] uppercase tracking-wider font-bold bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/40 px-1 rounded-sm mt-0.5" title="Call Wall: Highest Call OI strike. Institutional resistance ceiling. Dealers are short calls here and must sell underlying on rallies — acts as a magnet price ceiling.">
                                  🛡️ Call Wall
                                </span>
                              )}
                              {isPutWall && !isATM && (
                                <span className="text-[10px] uppercase tracking-wider font-bold bg-amber-500/15 text-amber-700 dark:text-amber border border-amber-500/40 px-1 rounded-sm mt-0.5" title="Put Wall: Highest Put OI strike. Institutional support floor. Dealers long puts here must buy underlying on sell-offs — acts as a demand cushion.">
                                  🏰 Put Wall
                                </span>
                              )}
                              {isMaxPain && !isATM && !isCallWall && !isPutWall && (
                                <span className="text-[10px] uppercase tracking-wider font-bold bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/40 px-1 rounded-sm mt-0.5" title="Max Pain: The strike where total options buyers lose the most. Price gravitates here into expiry. Do NOT chase breakouts when spot is far from Max Pain on expiry week.">
                                  🎯 Max Pain
                                </span>
                              )}
                            </div>
                          </td>

                          {/* PUT SIDE */}
                          {chainViewMode === 'STANDARD' ? (
                            <>
                              {/* Put Bid (Clickable to Buy) */}
                              <td className={`py-2 px-2.5 border-l border-border/60 text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'PE',
                                      action: 'BUY',
                                      price: row.puts_bid > 0 ? row.puts_bid : row.puts_ask,
                                      blastData: resolvedPutBlastData,
                                    })
                                  }
                                  className={`px-1.5 py-0.5 rounded border text-xs font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                                    putIsBlast
                                      ? 'bg-rose-500/15 border-rose-400 text-rose-700 dark:text-rose-300 ring-1 ring-rose-400/50 shadow-xs hover:bg-rose-500/25'
                                      : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
                                  }`}
                                  title={
                                    putIsBlast
                                      ? isMarketOpen
                                        ? `🚀 BLAST ALERT: ${row.puts_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                                        : `🌙 PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.`
                                      : 'Click to stage BUY Put Order'
                                  }
                                >
                                  {putIsBlast && (
                                    <span
                                      onClick={(e) => {
                                        e.stopPropagation()
                                        handleOpenBlastPopover(resolvedPutBlastData, e.currentTarget)
                                      }}
                                      className={`text-[10px] tracking-wider uppercase px-1.5 py-0.5 rounded font-black hover:scale-110 transition-transform cursor-pointer shadow-xs border ${
                                        isMarketOpen
                                          ? 'bg-rose-500 text-white animate-pulse border-rose-400/40'
                                          : 'bg-rose-950 text-rose-300 border-rose-700/60'
                                      }`}
                                      title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                                    >
                                      {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                                    </span>
                                  )}
                                  <span className="ml-auto">₹{row.puts_bid}</span>
                                </button>
                              </td>

                              {/* Put Ask (Clickable to Sell) */}
                              <td className={`py-2 px-2 text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'PE',
                                      action: 'SELL',
                                      price: row.puts_ask > 0 ? row.puts_ask : row.puts_bid,
                                      blastData: resolvedPutBlastData,
                                    })
                                  }
                                  className={`px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border font-bold text-xs transition-all cursor-pointer w-full text-center ${
                                    putWideSpread ? 'border-amber/60 text-amber' : 'border-border/60 text-text'
                                  }`}
                                  title={`Click to stage SELL Put Order${row.puts_turnover_cr ? ` • Turnover: ₹${row.puts_turnover_cr} Cr` : ''}${putWideSpread ? ` • Wide spread (${row.puts_spread_pct}%)` : ''}`}
                                >
                                  ₹{row.puts_ask}
                                </button>
                              </td>

                              {/* Put IV */}
                              <td className={`py-2 px-2 text-right text-text/90 ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                {row.puts_iv}
                              </td>

                              {/* Put GEX */}
                              <td className={`py-2 px-2 text-right font-bold ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                <span className={String(row.puts_gex || '').startsWith('-') ? 'text-rose-600 dark:text-rose-400' : 'text-emerald-600 dark:text-emerald-400'}>
                                  {row.puts_gex}
                                </span>
                              </td>

                              {/* Put OI Change */}
                              <td className={`py-2 px-2 text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                <span
                                  className={`text-[10px] font-bold px-1.5 py-0.5 rounded ${
                                    putOIChgIsPos
                                      ? 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30'
                                      : 'bg-rose-500/15 text-rose-600 dark:text-rose-400 border border-rose-500/30'
                                  }`}
                                >
                                  {row.puts_oi_chg}
                                </span>
                              </td>

                              {/* Put OI with Visual Depth Bar */}
                              <td className={`py-2 px-2.5 relative text-right font-mono text-xs ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                {showVisualBars && (
                                  <div
                                    className="absolute inset-y-1 left-0 bg-rose-500/15 rounded-r border-l-2 border-rose-500/50 pointer-events-none transition-all duration-300"
                                    style={{ width: `${putOIWidth}%` }}
                                  />
                                )}
                                <span className={`relative z-10 font-bold ${isPutWall ? 'text-rose-700 dark:text-rose-300 ring-1 ring-rose-500/40 px-1 rounded bg-rose-500/15 dark:bg-rose-950/60' : 'text-text'}`}>
                                  {row.puts_oi}
                                </span>
                              </td>
                            </>
                          ) : (
                            /* GREEKS VIEW - PUTS */
                            <>
                              <td className={`py-2 px-2.5 border-l border-border/60 text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'PE',
                                      action: 'BUY',
                                      price: row.puts_bid > 0 ? row.puts_bid : row.puts_ask,
                                      blastData: resolvedPutBlastData,
                                    })
                                  }
                                  className={`px-1.5 py-0.5 rounded border text-xs font-bold transition-all cursor-pointer flex items-center justify-between gap-1 w-full ${
                                    putIsBlast
                                      ? 'bg-rose-500/15 border-rose-400 text-rose-700 dark:text-rose-300 ring-1 ring-rose-400/50 shadow-xs hover:bg-rose-500/25'
                                      : 'bg-surface hover:bg-emerald-500 hover:text-black border-border/60 text-text'
                                  }`}
                                  title={
                                    putIsBlast
                                      ? isMarketOpen
                                        ? `🚀 BLAST ALERT: ${row.puts_blast_reason || 'Order flow surge'}. Click BLAST badge for roadmap`
                                        : `🌙 PRE-MARKET WATCH: Settled EOD volume/OI. Market opens 09:15 IST.`
                                      : 'Click to stage BUY Put Order'
                                  }
                                >
                                  {putIsBlast && (
                                    <span
                                      onClick={(e) => {
                                        e.stopPropagation()
                                        handleOpenBlastPopover(resolvedPutBlastData, e.currentTarget)
                                      }}
                                      className={`text-[10px] tracking-wider uppercase px-1.5 py-0.5 rounded font-black hover:scale-110 transition-transform cursor-pointer shadow-xs border ${
                                        isMarketOpen
                                          ? 'bg-rose-500 text-white animate-pulse border-rose-400/40'
                                          : 'bg-rose-950 text-rose-300 border-rose-700/60'
                                      }`}
                                      title={isMarketOpen ? 'Click to view Actionable Profit Roadmap' : 'Pre-market Watch: Settled prior session levels (Opens 09:15 IST)'}
                                    >
                                      {isMarketOpen ? 'BLAST' : 'EOD RADAR'}
                                    </span>
                                  )}
                                  <span className="ml-auto">₹{row.puts_bid}</span>
                                </button>
                              </td>
                              <td className={`py-2 px-2 text-right ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                <button
                                  onClick={() =>
                                    handleStageOptionOrder({
                                      strike: row.strike,
                                      type: 'PE',
                                      action: 'SELL',
                                      price: row.puts_ask > 0 ? row.puts_ask : row.puts_bid,
                                      blastData: resolvedPutBlastData,
                                    })
                                  }
                                  className="px-1.5 py-0.5 rounded bg-surface hover:bg-rose-500 hover:text-white border border-border/60 text-text font-bold text-xs transition-all cursor-pointer w-full text-center"
                                  title="Click to stage SELL Put Order"
                                >
                                  ₹{row.puts_ask}
                                </button>
                              </td>
                              <td className={`py-2 px-2 text-right text-emerald-600 dark:text-emerald-400 ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                +{putGreeks.vega}
                              </td>
                              <td className={`py-2 px-2 text-right text-rose-600 dark:text-rose-400 font-semibold ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                {putGreeks.putTheta}
                              </td>
                              <td className={`py-2 px-2 text-right text-muted ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                {putGreeks.gamma}
                              </td>
                              <td className={`py-2 px-2.5 text-right text-rose-600 dark:text-rose-400 font-bold ${isPutITM ? 'bg-rose-500/8 dark:bg-rose-950/20' : ''}`}>
                                {putGreeks.putDelta}
                              </td>
                            </>
                          )}
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}

            {/* Chain Pagination Controls */}
            {totalChainPages > 1 && (
              <div className="flex items-center justify-between pt-2 border-t border-border/40 text-[11px] font-mono text-muted">
                <span>
                  Showing {(safeChainPage - 1) * pageSizeNum + 1}–{Math.min(safeChainPage * pageSizeNum, sortedChain.length)} of {sortedChain.length} strikes
                </span>
                <div className="flex items-center gap-1">
                  <button
                    onClick={() => setChainPage((p) => Math.max(1, p - 1))}
                    disabled={safeChainPage === 1}
                    className="px-2 py-0.5 rounded bg-surface border border-border text-muted hover:text-text disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
                  >
                    ← Prev
                  </button>
                  {Array.from({ length: totalChainPages }, (_, i) => i + 1).map((pNum) => (
                    <button
                      key={pNum}
                      onClick={() => setChainPage(pNum)}
                      className={`w-6 h-6 rounded text-xs font-bold transition-all cursor-pointer ${
                        safeChainPage === pNum
                          ? 'bg-amber text-black'
                          : 'bg-surface border border-border text-muted hover:text-text'
                      }`}
                    >
                      {pNum}
                    </button>
                  ))}
                  <button
                    onClick={() => setChainPage((p) => Math.min(totalChainPages, p + 1))}
                    disabled={safeChainPage === totalChainPages}
                    className="px-2 py-0.5 rounded bg-surface border border-border text-muted hover:text-text disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
                  >
                    Next →
                  </button>
                </div>
              </div>
            )}
          </div>
        )
      })()}

      {/* Interactive Payoff Strategy Simulator Modal */}
      {isPayoffModalOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/35 dark:bg-black/75 backdrop-blur-sm p-3 sm:p-6 animate-in fade-in duration-200"
          onClick={() => setIsPayoffModalOpen(false)}
        >
          <div
            className="bg-panel border border-border rounded-2xl w-full max-w-4xl max-h-[90vh] overflow-y-auto shadow-2xl p-5 space-y-4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border/50 pb-3">
              <div className="flex items-center gap-2">
                <span className="text-amber text-xl">🎯</span>
                <div>
                  <h2 className="text-base font-bold font-mono text-text">
                    Multi-Leg Strategy Payoff Simulator ({underlying})
                  </h2>
                  <p className="text-[11px] text-muted">Black-Scholes Model • Expiry vs T+0 P&amp;L Curves • Greeks</p>
                </div>
              </div>
              <button
                onClick={() => setIsPayoffModalOpen(false)}
                className="text-muted hover:text-text p-1 text-lg font-bold cursor-pointer"
              >
                ✕
              </button>
            </div>

            <PayoffSimulatorCard
              initialSymbol={underlying}
              initialSpot={spot}
              initialLegs={(simulatorOverride?.legs || decisionMatrix.legs)?.map((l) => ({
                action: l.action,
                type: l.type || l.option_type,
                strike: l.strike,
                premium: l.premium || l.price || ((l.type || l.option_type) === 'CE' ? optionsChain[atmIdx]?.calls_ask : optionsChain[atmIdx]?.puts_ask) || 50,
                lots: l.lots || 1,
                lot_size: l.lot_size || canonicalLotSize,
              }))}
              initialPreset={simulatorOverride?.preset || decisionMatrix.strategyName}
            />
          </div>
        </div>
      )}

      {/* Defined-Risk Options Spreads Optimizer Modal */}
      <DefinedRiskOptimizerModal
        isOpen={isSpreadsOptimizerOpen}
        onClose={() => setIsSpreadsOptimizerOpen(false)}
        underlying={underlying}
        spot={spot}
        lotSize={canonicalLotSize}
        regime={decisionMatrix.bias || 'NEUTRAL'}
        onStageSpread={(spreadSetup) => {
          if (onOpenOrderTicket) {
            onOpenOrderTicket({
              symbol: spreadSetup.symbol,
              exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
              action: spreadSetup.action,
              side: spreadSetup.action,
              strike: spreadSetup.strike,
              optionType: spreadSetup.optionType,
              price: spreadSetup.price,
              lotSize: spreadSetup.lotSize || canonicalLotSize,
              qty: spreadSetup.qty || canonicalLotSize,
              expiry: selectedExpiry || data?.expiry || undefined,
              strategyName: spreadSetup.strategyName,
              legs: spreadSetup.legs,
              segment: 'OPTIONS',
            })
          }
        }}
        onSimulateStrategy={(legs, stratName) => {
          setSimulatorOverride(legs?.length ? { legs, preset: stratName } : null)
          setIsSpreadsOptimizerOpen(false)
          setIsPayoffModalOpen(true)
        }}
      />

      {/* Floating Actionable Blast Alert Popover */}
      {/* Institutional Screen-Adaptive Blast Action Popover Portal */}
      {activeBlastPopover && typeof document !== 'undefined' && createPortal(
        <>
          <div
            className="fixed inset-0 z-50 bg-black/40 backdrop-blur-[1px]"
            onClick={() => setActiveBlastPopover(null)}
          />
          <div
            style={{
              position: 'fixed',
              left: activeBlastPopover.x,
              top: activeBlastPopover.y,
              zIndex: 99999,
            }}
          >
            <BlastActionPopover
              blastData={activeBlastPopover.data}
              underlying={underlying}
              spot={spot}
              resolvedExchange={resolvedExchange}
              onClose={() => setActiveBlastPopover(null)}
              onOpenOrderTicket={onOpenOrderTicket}
              onSendTelegram={handleSendTelegramBlast}
              onSendCopilot={(b) => sendDraft(`Analyze ${b.contract} blast surge`)}
            />
          </div>
        </>,
        document.body
      )}

      {/* Telegram Toast Notification */}
      {telegramStatus && (
        <div
          className={`fixed bottom-6 right-6 z-60 px-4 py-2.5 rounded-xl border text-xs font-mono font-bold shadow-2xl flex items-center gap-2 animate-in fade-in slide-in-from-bottom-4 duration-200 bg-panel ${
            telegramStatus.status === 'success'
              ? 'border-emerald-500/80 text-emerald-600 dark:text-emerald-300'
              : telegramStatus.status === 'error'
              ? 'border-rose-500/80 text-rose-600 dark:text-rose-300'
              : telegramStatus.status === 'warning'
              ? 'border-amber-500/80 text-amber-700 dark:text-amber-300'
              : 'border-border text-text'
          }`}
        >
          {telegramStatus.status === 'loading' && <span className="animate-spin">⏳</span>}
          <span>{telegramStatus.msg}</span>
        </div>
      )}
    </div>
  )
}
