import { useState, useEffect, useRef, useMemo } from 'react'
import { createPortal } from 'react-dom'
import { useChatStore } from '../../store/chatStore'
import { useAPI } from '../../hooks/useAPI'
import PayoffSimulatorCard from '../Cards/PayoffSimulatorCard'
import DefinedRiskOptimizerModal from '../Cards/DefinedRiskOptimizerModal'
import { getSymbolExchange, resolveInstrument } from '../../data/universeData'
import { getCanonicalLotSize, JAN_2027_LOT_REVISIONS } from '../../data/fnoMetadata'
import {
  isScheduleAfternoonThetaZone,
  isScheduleCasActive,
  isScheduleExpiryVwapActive,
  useMarketSchedule,
} from '../../hooks/useMarketSchedule'
import Tooltip from '../UI/Tooltip'
import BlastActionPopover from './optionsDesk/BlastActionPopover'
import VolatilityModelsGrid from './optionsDesk/VolatilityModelsGrid'
import DecisionMatrixCard from './optionsDesk/DecisionMatrixCard'
import BlastRadarStrip from './optionsDesk/BlastRadarStrip'
import OptionChainTable from './optionsDesk/OptionChainTable'
import { computeOptionsDecisionMatrix } from './optionsDesk/decisionMatrixUtils'

// Extracted BlastActionPopover -> ./optionsDesk/BlastActionPopover.jsx

export default function OptionsDeskView({
  onOpenOrderTicket,
  selectedSymbol = 'NIFTY',
  onSelectSymbol = null,
}) {
  const { call } = useAPI()
  const sendDraft = useChatStore((s) => s.sendDraft)
  const marketSchedule = useMarketSchedule()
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

  const blastPopoverRef = useRef(null)
  const supportsNativePopover =
    typeof HTMLElement !== 'undefined' && typeof HTMLElement.prototype?.showPopover === 'function'

  // Native Popover API top-layer presentation with graceful fallback if unsupported (e.g. jsdom)
  useEffect(() => {
    const el = blastPopoverRef.current
    if (!activeBlastPopover || !el || !supportsNativePopover) return
    try {
      el.showPopover()
    } catch {
      // Fallback: remain visible via standard fixed positioning
    }
    const onToggle = (ev) => {
      if (ev.newState === 'closed') setActiveBlastPopover(null)
    }
    el.addEventListener?.('toggle', onToggle)
    return () => {
      el.removeEventListener?.('toggle', onToggle)
      try {
        el.hidePopover?.()
      } catch {
        // already hidden
      }
    }
  }, [activeBlastPopover, supportsNativePopover])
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

    const validPrice = Number(price) > 0 ? Number(price) : ''
    // Preserve server-sourced stop/target ONLY; never fabricate percentage defaults (SAFETY_CONTRACTS.md)
    const computedSL = blastData?.stop_loss != null && Number(blastData.stop_loss) > 0 ? Number(blastData.stop_loss) : ''
    const computedTarget = blastData?.target_1 != null && Number(blastData.target_1) > 0 ? Number(blastData.target_1) : ''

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

  const isAfternoonThetaZone = useMemo(
    () => isScheduleAfternoonThetaZone(marketSchedule),
    [marketSchedule]
  )

  const isNearExpiryStock = isStockOption && (dteDays !== null ? dteDays <= 4 : false)

  // Mathematically robust ATM index calculation (memoized)
  const atmIdx = useMemo(() => {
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
  }, [optionsChain, spot])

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
    const vwapWin = marketSchedule?.windows?.expiry_settlement_vwap
    const casWin = marketSchedule?.windows?.fno_stock_cas
    if (isMarketOpen && isScheduleExpiryVwapActive(marketSchedule, isTodayExpiry) && vwapWin) {
      return { label: `EXPIRY VWAP (${vwapWin.open}–${vwapWin.close})`, tone: 'amber' }
    }
    if (isScheduleCasActive(marketSchedule) && casWin) {
      return { label: `CAS AUCTION (${casWin.open}–${casWin.close})`, tone: 'sky' }
    }
    return null
  }, [marketSchedule, isMarketOpen, isTodayExpiry])
  const headerLotRev = useMemo(() => {
    const sym = String(underlying || '').toUpperCase().trim()
    if (!JAN_2027_LOT_REVISIONS[sym]) return null
    const decLot = getCanonicalLotSize(sym, null, '2026-12-31')
    const janLot = JAN_2027_LOT_REVISIONS[sym]
    return decLot !== janLot ? `LOT ${decLot}→${janLot} (Jan+)` : null
  }, [underlying])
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

  // Filtered & Sorted Options Chain (memoized to avoid re-sorting on modal/drawer toggles)
  const filteredChain = useMemo(() => {
    return optionsChain.filter((row, idx) => {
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
  }, [optionsChain, atmIdx, strikeFilter])

  const sortedChain = useMemo(() => {
    return [...filteredChain].sort((a, b) => {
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
  }, [filteredChain, chainSort])

  const atmTargetStrike = optionsChain[atmIdx]?.strike
  const atmSortedIndex = useMemo(
    () => sortedChain.findIndex((r) => Number(r.strike) === Number(atmTargetStrike) || r.is_atm),
    [sortedChain, atmTargetStrike]
  )
  const isPageSizeAll = chainPageSize === 'ALL'
  const pageSizeNum = isPageSizeAll ? sortedChain.length : Number(chainPageSize)
  const totalChainPages = isPageSizeAll ? 1 : Math.max(1, Math.ceil(sortedChain.length / pageSizeNum))
  const safeChainPage = isPageSizeAll ? 1 : Math.min(chainPage, totalChainPages)
  const paginatedChain = useMemo(
    () =>
      isPageSizeAll
        ? sortedChain
        : sortedChain.slice((safeChainPage - 1) * pageSizeNum, safeChainPage * pageSizeNum),
    [isPageSizeAll, sortedChain, safeChainPage, pageSizeNum]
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
  const decisionMatrix = useMemo(
    () =>
      computeOptionsDecisionMatrix({
        spot,
        maxPain,
        callWallStrike,
        putWallStrike,
        pcr,
        atmIVDisplay,
        dteDays,
        zeroGamma: data?.zero_gamma,
        underlying,
        dataState,
        optionsChain,
        brokerNote,
      }),
    [spot, maxPain, callWallStrike, putWallStrike, pcr, atmIVDisplay, dteDays, data?.zero_gamma, underlying, dataState, optionsChain, brokerNote]
  )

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
              {headerLotRev && (
                <span className="px-1.5 py-0.5 rounded text-[10px] font-bold border bg-amber/15 border-amber/40 text-amber">
                  {headerLotRev}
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
            <span>
              🌙 Market is Closed (Cash: {marketSchedule?.windows?.equity_cash_continuous?.open || '09:15'}–{marketSchedule?.windows?.equity_cash_continuous?.close || '—'} • F&amp;O: {marketSchedule?.windows?.non_expiring_index_fno?.close || '—'} IST) • Displaying official {dataSource.toUpperCase()} settled previous session EOD chain.
            </span>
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
                0DTE Expiry Afternoon Theta Cascade (final 2h to {marketSchedule?.windows?.expiring_index_fno?.close || 'close'} IST)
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

      <DecisionMatrixCard
        underlying={underlying}
        spot={spot}
        data={data}
        dataState={dataState}
        isMarketOpen={isMarketOpen}
        decisionMatrix={decisionMatrix}
        pcr={pcr}
        totalCallOI={totalCallOI}
        totalPutOI={totalPutOI}
        maxPain={maxPain}
        callWallStrike={callWallStrike}
        putWallStrike={putWallStrike}
        atmIVDisplay={atmIVDisplay}
        atmStraddle={atmStraddle}
        dynamicSkew={dynamicSkew}
        blastRadar={blastRadar}
        convictionScore={convictionScore}
        canonicalLotSize={canonicalLotSize}
        resolvedExchange={resolvedExchange}
        selectedExpiry={selectedExpiry}
        optionsChain={optionsChain}
        showVolModels={showVolModels}
        setShowVolModels={setShowVolModels}
        showConvictionDrawer={showConvictionDrawer}
        setShowConvictionDrawer={setShowConvictionDrawer}
        setIsSpreadsOptimizerOpen={setIsSpreadsOptimizerOpen}
        setSimulatorOverride={setSimulatorOverride}
        setIsPayoffModalOpen={setIsPayoffModalOpen}
        onOpenOrderTicket={onOpenOrderTicket}
        sendDraft={sendDraft}
      />
      {/* Top 3-Pane Grid: GEX Volatility Pinning, Delta Hedging, IV Smile (Collapsible) */}
      {showVolModels && (
        <VolatilityModelsGrid
          data={data}
          spot={spot}
          underlying={underlying}
          resolvedExchange={resolvedExchange}
          selectedExpiry={selectedExpiry}
          canonicalLotSize={canonicalLotSize}
          decisionMatrix={decisionMatrix}
          callWallStrike={callWallStrike}
          putWallStrike={putWallStrike}
          gexProfile={gexProfile}
          optionsChain={optionsChain}
          dataState={dataState}
          deltaHedge={deltaHedge}
          deskPosScale={deskPosScale}
          setDeskPosScale={setDeskPosScale}
          showDeskWhy={showDeskWhy}
          setShowDeskWhy={setShowDeskWhy}
          dynamicSkew={dynamicSkew}
          ivSkew={ivSkew}
          svgPoints={svgPoints}
          callSvgPoints={callSvgPoints}
          atmIVDisplay={atmIVDisplay}
          sendDraft={sendDraft}
          setIsSpreadsOptimizerOpen={setIsSpreadsOptimizerOpen}
          onOpenOrderTicket={onOpenOrderTicket}
        />
      )}

      <BlastRadarStrip
        blastRadar={blastRadar}
        sortedChain={sortedChain}
        isPageSizeAll={isPageSizeAll}
        pageSizeNum={pageSizeNum}
        setChainPage={setChainPage}
        scrollToATM={scrollToATM}
        handleOpenBlastPopover={handleOpenBlastPopover}
        handleSendTelegramBlast={handleSendTelegramBlast}
        onOpenOrderTicket={onOpenOrderTicket}
        resolvedExchange={resolvedExchange}
      />

      <OptionChainTable
        underlying={underlying}
        spot={spot}
        optionsChain={optionsChain}
        paginatedChain={paginatedChain}
        sortedChain={sortedChain}
        callWallStrike={callWallStrike}
        putWallStrike={putWallStrike}
        maxPain={maxPain}
        dteDays={dteDays}
        isMarketOpen={isMarketOpen}
        chainViewMode={chainViewMode}
        setChainViewMode={setChainViewMode}
        showVisualBars={showVisualBars}
        setShowVisualBars={setShowVisualBars}
        strikeFilter={strikeFilter}
        setStrikeFilter={setStrikeFilter}
        chainSort={chainSort}
        setChainSort={setChainSort}
        chainPageSize={chainPageSize}
        setPageSize={setPageSize}
        setChainPage={setChainPage}
        safeChainPage={safeChainPage}
        pageSizeNum={pageSizeNum}
        totalChainPages={totalChainPages}
        isPageSizeAll={isPageSizeAll}
        atmSortedIndex={atmSortedIndex}
        scrollToATM={scrollToATM}
        tableContainerRef={tableContainerRef}
        atmRowRef={atmRowRef}
        setIsPayoffModalOpen={setIsPayoffModalOpen}
        fetchError={fetchError}
        dataState={dataState}
        loading={loading}
        brokerNote={brokerNote}
        fetchGex={fetchGex}
        handleSelectSymbol={handleSelectSymbol}
        handleStageOptionOrder={handleStageOptionOrder}
        handleOpenBlastPopover={handleOpenBlastPopover}
        blastRadar={blastRadar}
        lastUpdated={lastUpdated}
        sendDraft={sendDraft}
      />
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

      {/* Floating Actionable Blast Alert Popover (native Popover API + bounded anchor fallback) */}
      {activeBlastPopover && typeof document !== 'undefined' && createPortal(
        <>
          <div
            className="fixed inset-0 z-50 bg-black/40 backdrop-blur-[1px]"
            onClick={() => setActiveBlastPopover(null)}
          />
          <div
            ref={blastPopoverRef}
            {...(supportsNativePopover ? { popover: 'auto' } : { role: 'dialog', 'aria-label': 'Blast action blueprint' })}
            style={{
              position: 'fixed',
              left: activeBlastPopover.x,
              top: activeBlastPopover.y,
              margin: 0,
              padding: 0,
              border: 'none',
              background: 'transparent',
              overflow: 'visible',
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
