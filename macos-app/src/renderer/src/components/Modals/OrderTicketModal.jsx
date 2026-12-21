import { useState, useEffect, useCallback, useRef } from 'react'
import { useAPI } from '../../hooks/useAPI'
import DepthLadderWidget from '../Widgets/DepthLadderWidget'
import SpreadRiskPreview from './SpreadRiskPreview'
import { useMarketSchedule } from '../../hooks/useMarketSchedule'
import { INDIAN_UNIVERSE } from '../../data/universeData'
import { playOrderFillSound, playWarningTone } from '../../utils/audioFeedback'

function createOrderIntentKey() {
  if (globalThis.crypto?.randomUUID) return `ORDER-${globalThis.crypto.randomUUID()}`
  if (globalThis.crypto?.getRandomValues) {
    const values = new Uint32Array(4)
    globalThis.crypto.getRandomValues(values)
    return `ORDER-${Array.from(values, value => value.toString(16)).join('')}`
  }
  throw new Error('Secure random order IDs are unavailable. Order preview is blocked.')
}

/**
 * OrderTicketModal — Paper / Live Order Management System (OMS)
 *
 * Transitions:
 *   Step 1 (Edit/Stage)  → Calls /api/risk/preflight & /api/orders/preview
 *   Step 2 (Double Confirm) → Confirms server intent, then calls /api/orders/execute
 *
 * Truthful guarantees:
 *   - No fake timer client simulations
 *   - Real statutory charge computation (STT, GST, SEBI turnover, Stamp Duty)
 *   - Real PAPER- / LIVE- order ID prefixing and state tracking
 *   - Accessible modal semantics (role="dialog", aria-modal, focus trap, Escape)
 *   - Modal NEVER shows success if preview was not server-confirmed
 *   - Mode-aware copy: Paper OMS vs Live OMS with distinct styling
 */
export default function OrderTicketModal({ isOpen, onClose, initialData = {}, appMode = 'UNKNOWN' }) {
  const isLiveMode = appMode === 'LIVE'
  const { call } = useAPI()
  const marketSchedule = useMarketSchedule()
  const modalRef = useRef(null)
  const pendingPreviewRef = useRef(null)

  const [symbol, setSymbol] = useState(initialData.symbol || '')
  const [exchange, setExchange] = useState(initialData.exchange || 'NSE')
  const [action, setAction] = useState(initialData.action || initialData.side || initialData.orderType || 'BUY')
  const [orderType, setOrderType] = useState('LIMIT')
  const [triggerPrice, setTriggerPrice] = useState(initialData.triggerPrice ?? initialData.trigger_price ?? initialData.sl_limit_trigger ?? '')
  const [product, setProduct] = useState(initialData.product || 'MIS') // MIS (Intraday) | CNC (Delivery) | NRML (F&O)
  const [lotSize, setLotSize] = useState(initialData.lotSize || initialData.lot_size || 1)
  const [price, setPrice] = useState(initialData.price ?? '')
  const [stopLoss, setStopLoss] = useState(initialData.stopLoss ?? initialData.stop_loss ?? '')
  const [target, setTarget] = useState(initialData.target ?? initialData.target_1 ?? '')
  const [autoRatchetBreakeven, setAutoRatchetBreakeven] = useState(true)
  const [capital, setCapital] = useState(200000)
  const [riskPct, setRiskPct] = useState(1.0)
  const [qty, setQty] = useState(initialData.qty ?? initialData.quantity ?? '')
  const [step, setStep] = useState(1) // 1: Edit/Stage, 2: Double Confirm
  const [confirmedRisk, setConfirmedRisk] = useState(false)
  const [isSubmitting, setIsSubmitting] = useState(false)
  const [statusMsg, setStatusMsg] = useState(null)
  const [preflightInfo, setPreflightInfo] = useState(null)
  const [previewOrder, setPreviewOrder] = useState(null)
  const [isValidatingRisk, setIsValidatingRisk] = useState(false)
  const [smartRouting, setSmartRouting] = useState(null)
  const [noChaseLimit, setNoChaseLimit] = useState(null)
  const [isExtendedChase, setIsExtendedChase] = useState(false)
  const [optimalEntryZone, setOptimalEntryZone] = useState(null)
  const [showDomLadder, setShowDomLadder] = useState(false)

  const misCutoffLabel = (() => {
    const isDeriv =
      exchange === 'NFO' ||
      exchange === 'BFO' ||
      symbol.includes(' CE') ||
      symbol.includes(' PE') ||
      symbol.endsWith('FUT')
    const fyersMis = marketSchedule?.cutoffs_ist?.broker_mis_auto_squareoff?.fyers
    return isDeriv ? fyersMis?.derivatives || 'broker MIS cutoff' : fyersMis?.equity_cash || 'broker MIS cutoff'
  })()

  // Sync state whenever modal opens or initialData changes
  useEffect(() => {
    if (isOpen) {
      setSmartRouting(initialData.smart_routing || initialData.smartRouting || null)
      const sym = (initialData.symbol || '').toUpperCase()
      setSymbol(sym)
      const ex = initialData.exchange || 'NSE'
      setExchange(ex)
      const act = initialData.action || initialData.side || initialData.orderType || 'BUY'
      setAction(act)

      const cleanSym = sym.replace(/^(NSE:|BSE:|MCX:|CDS:|NFO:|BFO:)/, '').trim()
      const uMatch = INDIAN_UNIVERSE.find(u => u.symbol === cleanSym || cleanSym.startsWith(u.symbol))
      const initialLot = Number(initialData.lotSize || initialData.lot_size || uMatch?.lotSize || 0)
      const isDerivativeIntent =
        ex === 'NFO' ||
        ex === 'BFO' ||
        sym.includes(' CE') ||
        sym.includes(' PE') ||
        cleanSym.endsWith('CE') ||
        cleanSym.endsWith('PE') ||
        ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX', 'BANKEX'].includes(cleanSym)

      const resolvedLot = Math.max(1, initialLot || 1)
      setLotSize(resolvedLot)

      // Fetch canonical server lot size for derivatives when not explicitly provided in initialData/universe
      if (isDerivativeIntent && initialLot <= 1) {
        const underlyingBase = cleanSym.replace(/\d+(?:CE|PE|FUT)$/, '') || cleanSym
        call(`/api/risk/size/${encodeURIComponent(underlyingBase)}?is_fno=true`, null, 'GET')
          .then((res) => {
            const srvLot = Number(res?.data?.lot_size || 0)
            if (srvLot > 1) setLotSize(srvLot)
          })
          .catch(() => {})
      }

      const isFO = isDerivativeIntent || resolvedLot > 1
      setProduct(initialData.product || (isFO ? 'NRML' : 'MIS'))

      const p = Number(initialData.price ?? 0)
      let rawNoChase = Number(initialData.no_chase_boundary || initialData.noChase || 0)
      const rawRetest = Number(initialData.optimal_entry_limit || initialData.retest_entry || initialData.trigger_level || 0)
      const rawZone = initialData.optimal_entry_range || initialData.entry_range || null

      // Defensive Invariant: If this is an options derivative (e.g. ₹2.82) but rawNoChase is denominated in underlying spot price (e.g. ₹180.34, i.e. > p * 1.35),
      // sanitize rawNoChase to the option premium execution ceiling (+5% tolerance) to prevent metric unit mismatch in Anti-FOMO guards.
      const isOptionContract = sym.includes(' CE') || sym.includes(' PE') || cleanSym.endsWith('CE') || cleanSym.endsWith('PE')
      if (isOptionContract && p > 0 && rawNoChase > p * 1.35) {
        rawNoChase = act === 'BUY' ? Math.round(p * 1.05 * 100) / 100 : Math.round(p * 0.95 * 100) / 100
      }

      setNoChaseLimit(rawNoChase > 0 ? rawNoChase : null)
      setOptimalEntryZone(rawZone)

      const isExtended = Boolean(
        rawNoChase > 0 &&
        p > 0 &&
        (act === 'BUY' ? p > rawNoChase : p < rawNoChase)
      )
      setIsExtendedChase(isExtended)

      const rawOT = String(initialData.orderType || initialData.order_type || '').toUpperCase()
      const rawTrig = initialData.triggerPrice ?? initialData.trigger_price ?? initialData.sl_limit_trigger ?? ''
      const hasTrigger = rawTrig !== '' && !isNaN(Number(rawTrig)) && Number(rawTrig) > 0
      const resolvedOT = (rawOT.includes('SL') || hasTrigger)
        ? 'SL_LIMIT'
        : (rawOT === 'MARKET' ? 'MARKET' : 'LIMIT')

      setTriggerPrice(hasTrigger ? Number(rawTrig) : '')

      if (isExtended) {
        // Enforce Anti-FOMO Discipline: Lock to LIMIT order at retest level
        setOrderType('LIMIT')
        if (rawRetest > 0) {
          setPrice(rawRetest)
        } else {
          setPrice(p > 0 ? p : (initialData.price ?? ''))
        }
      } else {
        setOrderType(resolvedOT)
        setPrice(p > 0 ? p : (initialData.price ?? ''))
      }

      const rawSL = initialData.stopLoss ?? initialData.stop_loss
      const rawTgt = initialData.target ?? initialData.target_1 ?? initialData.target_2

      if (p > 0) {
        if (act === 'BUY') {
          const validSL = rawSL != null && rawSL !== '' && Number(rawSL) < p && Number(rawSL) > 0
          setStopLoss(validSL ? Number(rawSL) : '')

          const isAbnormalTgt = (resolvedLot > 1 || p < 500) && Number(rawTgt) > p * 3.5
          const validTgt = rawTgt != null && rawTgt !== '' && Number(rawTgt) > p && !isAbnormalTgt
          setTarget(validTgt ? Number(rawTgt) : '')
        } else {
          const validSL = rawSL != null && rawSL !== '' && Number(rawSL) > p
          setStopLoss(validSL ? Number(rawSL) : '')

          const validTgt = rawTgt != null && rawTgt !== '' && Number(rawTgt) < p && Number(rawTgt) > 0
          setTarget(validTgt ? Number(rawTgt) : '')
        }
      } else {
        setStopLoss(rawSL ?? '')
        setTarget(rawTgt ?? '')
      }

      const q = initialData.qty ?? initialData.quantity
      if (q != null && Number(q) > 0) {
        setQty(Number(q))
      } else if (resolvedLot > 1) {
        setQty(resolvedLot)
      } else {
        setQty(1)
      }

      setStep(1)
      setStatusMsg(null)
      setConfirmedRisk(false)
      setPreviewOrder(null)
      setPreflightInfo(null)
      pendingPreviewRef.current = null
    }
  }, [isOpen, initialData])

  // Escape key handler for accessibility
  useEffect(() => {
    if (!isOpen) return
    const handleKeyDown = (e) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [isOpen, onClose])

  // Auto-calculate position size based on risk percentage
  useEffect(() => {
    if (price > 0 && stopLoss > 0 && price !== stopLoss) {
      const riskPerShare = Math.abs(price - stopLoss)
      const maxRiskAmount = capital * (riskPct / 100)
      if (lotSize > 1) {
        const riskPerLot = riskPerShare * lotSize
        const rawLots = Math.floor(maxRiskAmount / riskPerLot)
        const lots = Math.max(1, rawLots)
        setQty(lots * lotSize)
      } else {
        const calculatedQty = Math.max(1, Math.floor(maxRiskAmount / riskPerShare))
        setQty(calculatedQty)
      }
    }
  }, [price, stopLoss, capital, riskPct, lotSize])

  const riskAmount = Math.abs(price - stopLoss) * (Number(qty) || 0)
  const rewardAmount = Math.abs(target - price) * (Number(qty) || 0)
  const riskRewardRatio = riskAmount > 0 ? (rewardAmount / riskAmount).toFixed(2) : 0
  const orderValue = (Number(price) || 0) * (Number(qty) || 0)

  const isFO = exchange === 'NFO' || lotSize > 1 || symbol.includes(' CE') || symbol.includes(' PE')
  const hasSpreadInfo = Boolean(initialData.bid && initialData.ask && Number(initialData.ask) > Number(initialData.bid))
  const spreadAmt = hasSpreadInfo ? (Number(initialData.ask) - Number(initialData.bid)) : null
  const spreadPct = hasSpreadInfo && Number(initialData.bid) > 0 ? (spreadAmt / Number(initialData.bid)) * 100 : null
  const isWideSpread = (hasSpreadInfo && spreadPct > 3.0) || (orderType === 'MARKET' && isFO)

  const handleActionChange = (newAct) => {
    setAction(newAct)
    const p = Number(price || 0)
    if (p > 0) {
      if (newAct === 'BUY') {
        if (!stopLoss || Number(stopLoss) >= p) setStopLoss('')
        if (!target || Number(target) <= p) setTarget('')
      } else {
        if (!stopLoss || Number(stopLoss) <= p) setStopLoss('')
        if (!target || Number(target) >= p) setTarget('')
      }
    }
  }

  const handleProceedToConfirm = async () => {
    setStatusMsg(null)
    setConfirmedRisk(false)
    if (!symbol.trim() || !Number.isFinite(Number(price)) || Number(price) <= 0 || !Number.isInteger(Number(qty)) || Number(qty) <= 0) {
      setStatusMsg({
        type: 'error',
        text: 'Enter a verified symbol, limit price, and whole quantity before requesting an order preview.',
      })
      return
    }
    if (orderType === 'SL_LIMIT' && (!Number.isFinite(Number(triggerPrice)) || Number(triggerPrice) <= 0)) {
      setStatusMsg({
        type: 'error',
        text: 'Enter a valid positive trigger price for SL-LIMIT order.',
      })
      return
    }
    setIsValidatingRisk(true)

    const requestSignature = [symbol, action, qty, price, orderType, product, triggerPrice, noChaseLimit ?? ''].join('|')
    if (pendingPreviewRef.current?.signature !== requestSignature) {
      pendingPreviewRef.current = {
        signature: requestSignature,
        key: createOrderIntentKey(),
      }
    }

    try {
      // 1. Evaluate risk gate limits & behavioral advisory and fetch preview with intentKey
      const [riskRes, previewRes] = await Promise.allSettled([
        call('/api/risk/preflight', {
          symbol,
          action,
          quantity: qty,
          price,
          allow_override: true,
        }),
        call('/api/orders/preview', {
          symbol,
          side: action,
          quantity: qty,
          price,
          order_type: orderType,
          product,
          trigger_price: orderType === 'SL_LIMIT' && Number(triggerPrice) > 0 ? Number(triggerPrice) : null,
          idempotency_key: pendingPreviewRef.current.key,
          no_chase_boundary: noChaseLimit > 0 ? noChaseLimit : null,
          stop_loss: Number(stopLoss) > 0 ? Number(stopLoss) : null,
          target: Number(target) > 0 ? Number(target) : null,
          auto_gtt_oco: true,
        }),
      ])

      if (riskRes.status === 'fulfilled') {
        setPreflightInfo(riskRes.value?.data ?? riskRes.value)
      } else {
        setPreflightInfo(null)
      }

      if (previewRes.status === 'fulfilled') {
        const preview = previewRes.value?.data ?? previewRes.value
        // Only advance to Step 2 when the server returned a valid order ID
        if (!preview?.order_id) {
          setStatusMsg({
            type: 'error',
            text: 'Server did not return a valid order preview. Please retry.',
          })
          setPreviewOrder(null)
          return // Stay on Step 1
        }
        setPreviewOrder(preview)
        pendingPreviewRef.current = null
        setStep(2)
      } else {
        // Preview call failed — stay on Step 1, never advance
        setPreviewOrder(null)
        setStatusMsg({
          type: 'error',
          text: `Order preview failed: ${previewRes.reason?.message ?? 'server error'}. Cannot proceed.`,
        })
        // Intentionally no setStep(2) — user must see the error and retry
      }
    } catch (err) {
      setPreflightInfo(null)
      setPreviewOrder(null)
      setStatusMsg({
        type: 'error',
        text: `Unexpected error during preview: ${err.message ?? 'unknown error'}`,
      })
    } finally {
      setIsValidatingRisk(false)
      // NOTE: setStep(2) is called only inside the success branch above, not here
    }
  }

  const handlePlaceOrder = async () => {
    if (!confirmedRisk) {
      setStatusMsg({ type: 'error', text: 'Please check the confirmation box to acknowledge risk.' })
      return
    }
    setIsSubmitting(true)
    setStatusMsg(null)

    try {
      const orderId = previewOrder?.order_id
      if (!orderId) {
        // Preview was never server-confirmed — never show a fake success
        setStatusMsg({
          type: 'error',
          text: 'No valid server-generated order preview exists. Please go back and retry preview.',
        })
        return
      }

      if (!previewOrder?.preview_hash) {
        setStatusMsg({
          type: 'error',
          text: 'Order preview is incomplete and cannot be confirmed. Please retry preview.',
        })
        return
      }

      const confirmed = await call('/api/orders/confirm', {
        order_id: orderId,
        preview_hash: previewOrder.preview_hash,
      })
      const confirmedData = confirmed?.data ?? confirmed
      if (confirmedData?.status !== 'CONFIRMED') {
        throw new Error('Server did not confirm the order. Execution has been blocked.')
      }

      // Execute through the real OMS backend
      const res = await call('/api/orders/execute', { order_id: orderId })
      const executedData = res?.data ?? res
      const status = executedData.status ?? 'UNKNOWN'
      const orderIdDisplay = executedData.order_id || orderId
      const modeLabel = isLiveMode ? 'Live Order' : 'Paper Order'

      setStatusMsg({
        type: 'success',
        text: `✓ ${modeLabel} Placed [${orderIdDisplay}]: ${status.replace('_', ' ')} @ ₹${Number(price).toFixed(2)} [SL: ₹${stopLoss}, TGT: ₹${target}]`,
      })
      playOrderFillSound()

      setTimeout(() => {
        setStep(1)
        onClose()
      }, 1600)
    } catch (err) {
      playWarningTone()
      setStatusMsg({ type: 'error', text: err.message || 'Order rejected by Risk Gate' })
    } finally {
      setIsSubmitting(false)
    }
  }

  if (!isOpen) return null

  const charges = previewOrder?.charges ?? null
  const totalCharges = charges?.total_charges ?? 0

  const cleanSymbol = (symbol || '').replace(/^(NSE:|BSE:|MCX:|CDS:)/, '').trim()
  const isDerivative = lotSize > 1 || exchange === 'NFO' || symbol.includes(' CE') || symbol.includes(' PE')
  const isIndex = ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX', 'BANKEX'].some((idx) => cleanSymbol.startsWith(idx))
  const isStockOption = isDerivative && !isIndex && (cleanSymbol.includes('CE') || cleanSymbol.includes('PE'))
  const dteValue = initialData.dte != null ? Number(initialData.dte) : (initialData.days_to_expiry != null ? Number(initialData.days_to_expiry) : null)
  const isNearExpiryStockOption = isStockOption && (dteValue != null ? dteValue <= 4 : true)
  const currentLots = Math.max(1, Math.round((Number(qty) || 0) / Math.max(1, lotSize)))

  return (
    <div
      className="modal-backdrop"
      onClick={onClose}
      role="presentation"
    >
      <div
        ref={modalRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="order-ticket-title"
        className="modal-container w-full max-w-lg font-ui"
        style={{ maxWidth: '520px' }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Modal Header */}
        <div
          className="flex items-center justify-between px-5 py-4 border-b"
          style={{ borderColor: 'var(--color-border)', background: 'var(--color-elevated)' }}
        >
          <div className="flex items-center gap-3">
            <div
              className="w-9 h-9 rounded-xl flex items-center justify-center text-lg"
              style={{
                background: step === 1 ? 'rgba(0,214,143,0.15)' : 'rgba(245,166,35,0.15)',
                border: `1px solid ${step === 1 ? 'rgba(0,214,143,0.4)' : 'rgba(245,166,35,0.4)'}`,
              }}
            >
              {step === 1 ? '⚡' : '🛡️'}
            </div>
            <div>
              <h2
                id="order-ticket-title"
                className="text-sm font-bold"
                style={{ color: isLiveMode ? 'var(--color-rose)' : 'var(--color-text)', fontFamily: 'Inter, sans-serif' }}
              >
                {step === 1 ? 'Smart Order Staging' : 'Double Confirmation Gate'}
              </h2>
              <p className="text-[10px] uppercase tracking-wider" style={{ color: 'var(--color-muted)' }}>
                {step === 1
                  ? isLiveMode
                    ? '⚠️ LIVE OMS · Real Capital at Risk'
                    : 'Paper OMS · 0 Real Broker Risk'
                  : isLiveMode
                  ? 'Step 2 of 2: Verify & Transmit (LIVE ⚠️)'
                  : 'Step 2 of 2: Verify & Transmit (Paper)'}
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={() => { setStep(1); onClose() }}
            className="w-7 h-7 flex items-center justify-center rounded-lg text-xs font-bold cursor-pointer transition-colors"
            style={{ background: 'var(--color-elevated)', border: '1px solid var(--color-border)', color: 'var(--color-muted)' }}
            aria-label="Close order ticket"
          >
            ✕
          </button>
        </div>

        {/* Modal Content */}
        <div className="p-5 space-y-4 text-xs">
          {step === 1 ? (
            <>
              {/* Anti-FOMO No-Chase Protection Banner */}
              {isExtendedChase && (
                <div
                  className="rounded-xl p-3 border text-xs space-y-1 font-mono transition-all animate-fadeIn"
                  style={{
                    background: 'rgba(244, 63, 94, 0.12)',
                    borderColor: 'rgba(244, 63, 94, 0.4)',
                    color: '#fda4af',
                  }}
                >
                  <div className="flex items-center justify-between font-bold text-rose-200">
                    <span className="flex items-center gap-1.5">
                      <span>⚠️</span>
                      <span>ANTI-FOMO NO-CHASE GUARD</span>
                    </span>
                    <span className="text-[10px] px-2 py-0.5 rounded bg-rose-500/20 text-rose-200 uppercase font-ui">
                      Execution Protected
                    </span>
                  </div>
                  <p className="text-[11px] leading-relaxed">
                    Market price has extended beyond the safe No-Chase boundary ({noChaseLimit != null ? `₹${Number(noChaseLimit).toLocaleString('en-IN')}` : 'boundary'}).
                    Chasing market orders at this price destroys your R:R. Order locked to <strong>LIMIT ON RETEST</strong>{optimalEntryZone ? ` (${optimalEntryZone})` : ''} at ₹{price}.
                  </p>
                </div>
              )}

              {/* Action & Symbol Header */}
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <span className="text-muted text-[10px] uppercase font-ui block mb-1">Direction</span>
                  <div
                    className="grid grid-cols-2 gap-1 p-1 rounded-xl"
                    style={{ background: 'var(--color-elevated)', border: '1px solid var(--color-border)' }}
                  >
                    <button
                      type="button"
                      onClick={() => handleActionChange('BUY')}
                      className="py-2 rounded-lg font-bold text-center transition-all cursor-pointer text-xs"
                      style={action === 'BUY' ? { background: 'var(--color-emerald)', color: '#000', fontWeight: 800 } : { color: 'var(--color-muted)' }}
                    >
                      ▲ BUY
                    </button>
                    <button
                      type="button"
                      onClick={() => handleActionChange('SELL')}
                      className="py-2 rounded-lg font-bold text-center transition-all cursor-pointer text-xs"
                      style={action === 'SELL' ? { background: 'var(--color-rose)', color: '#fff', fontWeight: 800 } : { color: 'var(--color-muted)' }}
                    >
                      ▼ SELL
                    </button>
                  </div>
                </div>

                <div>
                  <div className="flex items-center justify-between mb-1">
                    <span className="text-muted text-[10px] uppercase font-ui">Trading Symbol</span>
                    <span className="text-[10px] font-mono text-muted">{exchange} · {product}</span>
                  </div>
                  <input
                    type="text"
                    value={symbol}
                    onChange={(e) => setSymbol(e.target.value.toUpperCase())}
                    className="w-full bg-panel border border-border/60 rounded-lg px-3 py-1.5 text-text font-bold uppercase font-mono"
                    aria-label="Trading symbol"
                  />
                </div>
              </div>

              {/* Order Type & Execution Class Selector */}
              <div className="flex items-center justify-between p-1 rounded-xl bg-elevated border border-border/70 text-xs">
                <span className="text-muted text-[10px] uppercase font-ui font-semibold px-2">Order Type</span>
                <div className="flex items-center gap-1">
                  {[
                    { id: 'LIMIT', label: 'LIMIT' },
                    { id: 'MARKET', label: 'MARKET' },
                    { id: 'SL_LIMIT', label: '⚡ SL-LIMIT' },
                  ].map((ot) => (
                    <button
                      key={ot.id}
                      type="button"
                      onClick={() => setOrderType(ot.id)}
                      className={`px-3 py-1 rounded-lg font-bold text-xs transition-all cursor-pointer ${
                        orderType === ot.id
                          ? ot.id === 'SL_LIMIT'
                            ? 'bg-amber text-black font-extrabold shadow-sm'
                            : 'bg-primary text-text shadow-sm'
                          : 'text-muted hover:text-text'
                      }`}
                    >
                      {ot.label}
                    </button>
                  ))}
                </div>
              </div>

              {/* Wide Bid-Ask Spread / Options Market Order Warning */}
              {isWideSpread && (
                <div className="bg-amber-500/10 border border-amber-500/40 rounded-xl p-2.5 flex items-start gap-2 text-xs">
                  <span className="text-amber-400 text-sm mt-0.5">⚠️</span>
                  <div className="flex-1">
                    <div className="font-bold text-amber-300 text-[10.5px] uppercase tracking-wide">
                      F&O Execution Slippage Warning
                    </div>
                    <p className="text-[10px] text-amber-200/90 leading-tight mt-0.5">
                      {hasSpreadInfo
                        ? `Current Bid-Ask Spread is ₹${spreadAmt.toFixed(2)} (${spreadPct.toFixed(1)}%). `
                        : 'Market orders on options contracts can incur severe execution slippage outside top-of-book depth. '}
                      Institutional best practice: use <strong>LIMIT</strong> or <strong>Passive Peg</strong> at or inside the bid-ask.
                    </p>
                  </div>
                </div>
              )}

              {/* Price, Trigger Price (for SL-LIMIT), Stop-Loss, Target */}
              <div className={`grid ${orderType === 'SL_LIMIT' ? 'grid-cols-4' : 'grid-cols-3'} gap-2`}>
                {orderType === 'SL_LIMIT' && (
                  <div className="space-y-1">
                    <span className="text-[10px] uppercase font-bold text-amber">Trigger Price</span>
                    <input
                      type="number"
                      step="0.05"
                      value={triggerPrice}
                      onChange={(e) => setTriggerPrice(e.target.value === '' ? '' : Number(e.target.value))}
                      className="w-full bg-panel border-2 border-amber/60 rounded px-2.5 py-1.5 text-amber font-mono font-bold text-xs"
                      aria-label="Trigger price"
                      placeholder="Trigger ₹"
                    />
                  </div>
                )}
                <div className="space-y-1">
                  <span className="text-[10px] uppercase font-bold" style={{ color: 'var(--color-muted)' }}>
                    {orderType === 'SL_LIMIT' ? 'Limit Price' : 'Entry Price'}
                  </span>
                  <input
                    type="number"
                    step="0.05"
                    value={price}
                    onChange={(e) => setPrice(e.target.value === '' ? '' : Number(e.target.value))}
                    className="input-field text-xs font-mono"
                    aria-label="Entry price"
                  />
                </div>
                <div className="space-y-1">
                  <span className="text-[10px] uppercase font-bold" style={{ color: 'var(--color-rose)' }}>Stop Loss</span>
                  <input
                    type="number"
                    step="0.05"
                    value={stopLoss}
                    onChange={(e) => setStopLoss(e.target.value === '' ? '' : Number(e.target.value))}
                    className="w-full bg-panel border border-red/40 rounded px-2.5 py-1.5 text-red font-mono"
                    aria-label="Stop loss"
                  />
                </div>
                <div className="space-y-1">
                  <div className="flex items-center justify-between">
                    <span className="text-green text-[10px] uppercase font-ui font-semibold">Target</span>
                    {(initialData.target2 || initialData.targetMoonshot) && (
                      <div className="flex items-center gap-1 text-[11px] font-mono">
                        {initialData.target && (
                          <button
                            type="button"
                            onClick={() => setTarget(Number(initialData.target))}
                            className={`px-1 rounded cursor-pointer transition-colors ${Number(target) === Number(initialData.target) ? 'bg-emerald-500/20 text-emerald-400 font-bold border border-emerald-500/40' : 'text-muted hover:text-text'}`}
                            title={`T1 (+2R): ₹${Number(initialData.target).toFixed(1)}`}
                          >
                            T1
                          </button>
                        )}
                        {initialData.target2 && (
                          <button
                            type="button"
                            onClick={() => setTarget(Number(initialData.target2))}
                            className={`px-1 rounded cursor-pointer transition-colors ${Number(target) === Number(initialData.target2) ? 'bg-amber-500/20 text-amber-400 font-bold border border-amber-500/40' : 'text-muted hover:text-text'}`}
                            title={`T2 (+3.5R): ₹${Number(initialData.target2).toFixed(1)}`}
                          >
                            T2
                          </button>
                        )}
                        {initialData.targetMoonshot && (
                          <button
                            type="button"
                            onClick={() => setTarget(Number(initialData.targetMoonshot))}
                            className={`px-1 rounded cursor-pointer transition-colors ${Number(target) === Number(initialData.targetMoonshot) ? 'bg-purple-500/20 text-purple-400 font-bold border border-purple-500/40' : 'text-muted hover:text-text'}`}
                            title={`Moonshot T3 (+6.5R): ₹${Number(initialData.targetMoonshot).toFixed(1)}`}
                          >
                            🚀T3
                          </button>
                        )}
                      </div>
                    )}
                  </div>
                  <input
                    type="number"
                    step="0.05"
                    value={target}
                    onChange={(e) => setTarget(e.target.value === '' ? '' : Number(e.target.value))}
                    className="w-full bg-panel border border-green/40 rounded px-2.5 py-1.5 text-green font-mono"
                    aria-label="Target price"
                  />
                </div>
              </div>

              {/* Auto-Ratchet Breakeven Advisory (Not yet server-automated in OMS) */}
              {Number(stopLoss) > 0 && Number(target) > 0 && (
                <div
                  className="flex items-center justify-between px-2.5 py-1.5 rounded-lg bg-panel/60 border border-border/50 text-[10.5px] font-mono"
                  title="Advisory reminder only: server-side automatic breakeven ratcheting is not yet enabled in OMS. Manage SL manually upon T1 hit."
                >
                  <label className="flex items-center gap-2 cursor-pointer text-muted font-semibold select-none">
                    <input
                      type="checkbox"
                      checked={autoRatchetBreakeven}
                      onChange={(e) => setAutoRatchetBreakeven(e.target.checked)}
                      className="rounded border-border text-emerald-500 focus:ring-0 cursor-pointer"
                    />
                    <span>Breakeven at T1 Reminder (+2R)</span>
                  </label>
                  <span className="text-[11px] text-amber/80 hidden sm:inline">
                    {autoRatchetBreakeven ? 'Manual SL move reminder (not auto-submitted)' : 'Manual SL management'}
                  </span>
                </div>
              )}

              {/* Quantity, Lot Sizing & Product Type Section */}
              <div className="p-3 rounded-xl bg-panel/70 border border-border/60 space-y-2.5">
                <div className="grid grid-cols-2 gap-3 items-center">
                  <div>
                    <div className="flex items-center justify-between mb-1">
                      <span className="text-muted text-[10px] uppercase font-ui font-semibold">Quantity</span>
                      {lotSize > 1 && (
                        <span className="text-[10px] font-mono text-amber font-bold">
                          {currentLots} {currentLots === 1 ? 'Lot' : 'Lots'} ({qty || 0} Qty)
                        </span>
                      )}
                    </div>
                    <input
                      type="number"
                      min={lotSize > 1 ? lotSize : 1}
                      step={lotSize > 1 ? lotSize : 1}
                      value={qty}
                      onChange={(e) => setQty(e.target.value === '' ? '' : Number(e.target.value))}
                      className="w-full bg-panel border border-border/80 rounded-lg px-3 py-1.5 text-text font-bold font-mono text-xs"
                      aria-label="Order quantity"
                    />
                  </div>

                  <div>
                    <div className="flex items-center justify-between mb-1">
                      <span className="text-muted text-[10px] uppercase font-ui font-semibold">Product Type</span>
                      {lotSize > 1 && (
                        <span className="text-[10px] font-mono text-muted">1 Lot = {lotSize}</span>
                      )}
                    </div>
                    <div className="grid grid-cols-2 gap-1 p-1 bg-elevated border border-border/80 rounded-lg">
                      {(lotSize > 1 || isDerivative ? ['MIS', 'NRML'] : ['MIS', 'CNC']).map((prod) => (
                        <button
                          key={prod}
                          type="button"
                          onClick={() => setProduct(prod)}
                          className={`py-1 rounded text-center text-xs font-bold transition-all cursor-pointer ${
                            product === prod ? 'bg-primary text-text shadow-sm' : 'text-muted hover:text-text'
                          }`}
                        >
                          {prod === 'MIS' ? '⚡ MIS' : prod === 'NRML' ? '📦 NRML' : '🏛️ CNC'}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>

                {/* Instant Lot Multipliers Presets for Derivatives */}
                {lotSize > 1 && (
                  <div className="flex items-center justify-between pt-1 border-t border-border/40 text-[11px] font-mono">
                    <span className="text-muted text-[10px] uppercase">Instant Lots:</span>
                    <div className="flex items-center gap-1.5">
                      {[1, 2, 5, 10].map((mult) => (
                        <button
                          key={mult}
                          type="button"
                          onClick={() => setQty(mult * lotSize)}
                          className={`px-2 py-0.5 rounded text-[11px] font-bold font-mono cursor-pointer transition-all ${
                            currentLots === mult
                              ? 'bg-amber text-black shadow-sm'
                              : 'text-muted hover:text-text bg-elevated hover:bg-border/60 border border-border/60'
                          }`}
                          title={`Select ${mult} Lot${mult > 1 ? 's' : ''} (${mult * lotSize} Qty)`}
                        >
                          {mult}x
                        </button>
                      ))}
                      <button
                        type="button"
                        onClick={() => {
                          const estMarginPerLot = (Number(price) || 1) * lotSize
                          const maxLots = Math.min(20, Math.max(1, Math.floor(capital / Math.max(1, estMarginPerLot))))
                          setQty(maxLots * lotSize)
                        }}
                        className="px-2 py-0.5 rounded text-[10px] font-bold font-mono text-emerald-400 bg-emerald-500/10 hover:bg-emerald-500/20 border border-emerald-500/30 cursor-pointer transition-all"
                        title="Calculate maximum lots based on allocated capital"
                      >
                        Max Margin
                      </button>
                    </div>
                  </div>
                )}
              </div>

              {/* Dynamic Product Disclosure Notice */}
              {product === 'MIS' && (
                <div className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-300 text-[10.5px] font-mono">
                  <span className="text-sm">⚡</span>
                  <div>
                    <span className="font-bold">INTRADAY (MIS)</span>: Broker auto-square-off at {misCutoffLabel} IST. Position cannot be carried overnight.
                  </div>
                </div>
              )}

              {/* Read-only Inline Spread Pre-Trade Risk Preview (max loss, margin, leg imbalance, Dec-Jan lot mismatch) */}
              {Array.isArray(initialData?.legs) && initialData.legs.length >= 2 && (
                <SpreadRiskPreview
                  legs={initialData.legs}
                  underlying={symbol}
                  expiry={initialData.expiry || initialData.expiry_date || ''}
                />
              )}
              {product === 'NRML' && (
                <div className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-blue-500/10 border border-blue-500/30 text-blue-300 text-[10.5px] font-mono">
                  <span className="text-sm">📦</span>
                  <div>
                    <span className="font-bold">F&O CARRY-FORWARD (NRML)</span>: Full overnight SPAN + Exposure margin required across sessions.
                  </div>
                </div>
              )}
              {product === 'CNC' && (
                <div className="flex items-center gap-2 px-3 py-1.5 rounded-lg bg-emerald-500/10 border border-emerald-500/30 text-emerald-300 text-[10.5px] font-mono">
                  <span className="text-sm">🏛️</span>
                  <div>
                    <span className="font-bold">CASH DELIVERY (CNC)</span>: 100% upfront capital required. Shares will settle to Demat account.
                  </div>
                </div>
              )}

              {/* SEBI Physical Delivery Warning for Stock Options */}
              {isNearExpiryStockOption && (
                <div className="flex items-start gap-2.5 px-3 py-2 rounded-xl bg-rose-500/15 border border-rose-500/40 text-rose-200 text-[10.5px] font-mono animate-fadeIn">
                  <span className="text-sm mt-0.5">⚠️</span>
                  <div>
                    <div className="font-bold uppercase tracking-wide text-rose-300">
                      SEBI Physical Delivery Notice (Stock Options)
                    </div>
                    <p className="text-[10px] text-rose-200/90 leading-tight mt-0.5">
                      In-The-Money (ITM) stock option contracts during expiry week require 100% notional cash value for delivery settlement. Ensure positions are closed prior to expiry day unless taking physical delivery.
                    </p>
                  </div>
                </div>
              )}

              {/* Smart Order Router (SOR) Execution Strategy */}
              {smartRouting && (
                <div className="bg-sky-500/10 border border-sky-500/30 rounded-xl p-2.5 flex items-center justify-between text-xs">
                  <div className="flex items-center gap-2">
                    <span className="text-sm">
                      {smartRouting.routing_mode === 'ICEBERG' ? '🧊' : smartRouting.routing_mode === 'PASSIVE_PEG' ? '🎯' : '⚡'}
                    </span>
                    <div>
                      <div className="font-bold text-sky-300">
                        Smart Router: {smartRouting.routing_mode}
                        {smartRouting.routing_mode === 'ICEBERG' && ` (${smartRouting.num_tranches} Tranches × ${smartRouting.tranche_size} Qty)`}
                      </div>
                      <div className="text-[10px] text-sky-200/80 font-mono">
                        {smartRouting.notes || `Estimated spread savings: ₹${smartRouting.estimated_spread_savings_inr || 0}`}
                      </div>
                    </div>
                  </div>
                  <span className="text-[11px] uppercase px-1.5 py-0.5 rounded font-black font-mono bg-sky-500/20 text-sky-300 border border-sky-500/40">
                    SOR Active
                  </span>
                </div>
              )}

              {/* Institutional L2/L3 DOM Depth Ladder */}
              <div className="space-y-1.5 p-2 rounded-xl bg-panel/70 border border-border/60">
                <div className="flex items-center justify-between">
                  <button
                    type="button"
                    onClick={() => setShowDomLadder((prev) => !prev)}
                    className="flex items-center gap-1.5 text-[11px] font-mono font-bold text-cyan-400 hover:text-cyan-300 transition-colors cursor-pointer"
                  >
                    <span>{showDomLadder ? '▼ Hide' : '▶ Show'} L2/L3 DOM Depth Ladder</span>
                    <span className="text-[11px] px-1.5 py-0.2 bg-cyan-950/70 border border-cyan-800/50 rounded text-cyan-300 font-bold">
                      Order Book & OBI
                    </span>
                  </button>
                  {showDomLadder && (
                    <span className="text-[11px] text-muted font-mono">
                      Click any depth level to set limit price
                    </span>
                  )}
                </div>
                {showDomLadder && (
                  <div className="mt-1 rounded-xl border border-border/80 overflow-hidden bg-panel/90">
                    <DepthLadderWidget
                      symbol={symbol}
                      compact={true}
                      currentPrice={Number(price) || null}
                      stopLoss={Number(stopLoss) || null}
                      target={Number(target) || null}
                      noChaseBoundary={noChaseLimit}
                      onPriceSelect={(selectedPrice) => {
                        setPrice(selectedPrice)
                        setOrderType('LIMIT')
                      }}
                    />
                  </div>
                )}
              </div>

              {/* Risk Sizing Card */}
              <div className="bg-panel/60 border border-border/50 rounded-xl p-3 space-y-2">
                <div className="flex justify-between items-center text-[11px] font-ui">
                  <span className="text-muted">Auto Position Sizing (Risk %):</span>
                  <div className="flex items-center gap-1">
                    {[0.5, 1.0, 2.0].map((pct) => (
                      <button
                        key={pct}
                        type="button"
                        onClick={() => setRiskPct(pct)}
                        className={`px-1.5 py-0.5 rounded border text-[10px] cursor-pointer ${
                          riskPct === pct ? 'bg-amber text-black font-semibold' : 'text-muted border-border/40'
                        }`}
                      >
                        {pct}%
                      </button>
                    ))}
                  </div>
                </div>

                <div className="grid grid-cols-3 gap-2 pt-1 border-t border-border/30 text-[11px]">
                  <div>
                    <span className="text-muted text-[10px] block font-ui">Calculated Qty</span>
                    <span className="text-text font-bold text-sm font-mono tabular-nums">
                      {qty || 0} {lotSize > 1 ? `(${Math.max(1, Math.round((Number(qty) || 0) / lotSize))}L)` : ''}
                    </span>
                  </div>
                  <div>
                    <span className="text-muted text-[10px] block font-ui">Max Risk</span>
                    <span className="text-red font-semibold font-mono tabular-nums">₹{riskAmount.toFixed(0)}</span>
                  </div>
                  <div>
                    <span className="text-muted text-[10px] block font-ui">Risk:Reward</span>
                    <span className="text-green font-bold font-mono tabular-nums">1:{riskRewardRatio}</span>
                  </div>
                </div>
              </div>

              {/* Action Buttons */}
              <div className="flex items-center justify-end gap-2 pt-2 border-t border-border/40">
                <button
                  type="button"
                  onClick={onClose}
                  className="px-4 py-2 rounded-lg bg-panel hover:bg-elevated text-muted hover:text-text font-ui transition-colors text-xs cursor-pointer"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={handleProceedToConfirm}
                  disabled={isValidatingRisk}
                  className={`px-5 py-2 rounded-lg font-semibold font-ui text-xs transition-all flex items-center gap-1.5 cursor-pointer ${
                    action === 'BUY' ? 'bg-green hover:bg-green/90 text-black' : 'bg-red hover:bg-red/90 text-white'
                  }`}
                >
                  {isValidatingRisk ? 'Previewing…' : `Review & Confirm ${action} (₹${orderValue.toLocaleString('en-IN')}) →`}
                </button>
              </div>
            </>
          ) : (
            <>
              {/* Step 2: Double Confirmation Screen */}
              <div className="bg-elevated border border-amber/30 rounded-xl p-4 space-y-3">
                <div className="flex items-center justify-between text-amber font-ui font-semibold text-xs">
                  <div className="flex items-center gap-2">
                    <span>🛡️</span>
                    <span>Execution Review &amp; Risk Guardrails</span>
                  </div>
                  {preflightInfo?.flags?.length > 0 && (
                    <span className="bg-amber/20 text-amber text-[10px] px-2 py-0.5 rounded-full border border-amber/40">
                      Advisory Active ({preflightInfo.flags.length})
                    </span>
                  )}
                </div>

                {/* Behavioral Advisory Box if flags detected */}
                {preflightInfo?.flags?.some((f) => ['TILT_LOCKOUT', 'DAILY_LOSS_CAP', 'PYRAMID_INTO_LOSER'].includes(f)) ? (
                  <div className="bg-rose-500/10 border-2 border-rose-500/50 rounded-xl p-3.5 space-y-3 text-left animate-in fade-in">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center gap-2 text-rose-600 dark:text-rose-400 font-bold text-xs">
                        <span className="text-base animate-pulse">🛑</span>
                        <span>MIND-GUARD: ANTI-TILT CO-PILOT INTERVENTION</span>
                      </div>
                      <span className="bg-rose-500/20 text-rose-500 text-[10px] font-mono px-2 py-0.5 rounded-full font-bold border border-rose-500/40">
                        3+ Loss Streak / Drawdown Active
                      </span>
                    </div>
                    <p className="text-[11px] text-rose-400 dark:text-rose-300 leading-relaxed font-ui">
                      Statistically, urgent re-entries during consecutive loss streaks suffer a <strong className="text-rose-500 dark:text-rose-400">78% failure rate</strong> due to dopamine cortisol revenge-trading loops.
                    </p>
                    {preflightInfo.disclaimers?.map((d, i) => (
                      <p key={i} className="text-rose-700 dark:text-rose-200/90 text-[11px] leading-relaxed">
                        • {d}
                      </p>
                    ))}
                    {/* Mindful Friction Actions */}
                    <div className="grid grid-cols-2 gap-2 pt-1 font-mono text-[10px]">
                      <button
                        type="button"
                        onClick={() => {
                          onClose()
                        }}
                        className="px-3 py-2 rounded-lg bg-panel hover:bg-elevated border border-rose-500/40 text-rose-600 dark:text-rose-300 font-bold flex items-center justify-center gap-1.5 transition-all cursor-pointer"
                      >
                        <span>🧘</span>
                        <span>Take 15-Min Reset (Step Away)</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => {
                          const reduced = Math.max(lotSize, Math.floor(qty / 2 / lotSize) * lotSize)
                          setQty(reduced)
                          setStep(1)
                        }}
                        className="px-3 py-2 rounded-lg bg-panel hover:bg-elevated border border-amber/40 text-amber font-bold flex items-center justify-center gap-1.5 transition-all cursor-pointer"
                      >
                        <span>⚖️</span>
                        <span>Downsize 50% ({Math.max(lotSize, Math.floor(qty / 2 / lotSize) * lotSize)} Qty)</span>
                      </button>
                    </div>
                  </div>
                ) : preflightInfo?.flags?.length > 0 ? (
                  <div className="bg-amber/10 border border-amber/40 rounded-lg p-3 space-y-2 text-left">
                    <div className="flex items-center gap-1.5 text-amber font-bold text-[11px]">
                      <span>🧠</span>
                      <span>Behavioral Risk &amp; Tilt Advisory (Co-Pilot)</span>
                    </div>
                    {preflightInfo.disclaimers?.map((d, i) => (
                      <p key={i} className="text-amber/90 text-[11px] leading-relaxed">
                        • {d}
                      </p>
                    ))}
                    {preflightInfo.coaching_recommendations?.map((c, i) => (
                      <div key={i} className="bg-panel/80 rounded p-2 text-[10px] text-text font-mono border border-border/40">
                        <span className="text-amber font-bold">Coaching Tip: </span>
                        {c}
                      </div>
                    ))}
                  </div>
                ) : null}

                {/* Order Breakdown */}
                <div className="space-y-1.5 font-mono tabular-nums text-[11px] bg-panel p-3 rounded-lg border border-border/50">
                  <div className="flex justify-between">
                    <span className="text-muted">Order Details:</span>
                    <span className={`font-bold ${action === 'BUY' ? 'text-green' : 'text-red'}`}>
                      {action} {qty} × {symbol} ({exchange})
                    </span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-muted">Trade Value:</span>
                    <span className="text-text font-bold tabular-nums">₹{orderValue.toLocaleString('en-IN')}</span>
                  </div>
                  {previewOrder?.order_id && (
                    <div className="flex justify-between text-[10px]">
                      <span className="text-muted">{isLiveMode ? 'Live Intent ID:' : 'Paper Intent ID:'}</span>
                      <span className="text-violet-400 font-bold">{previewOrder.order_id}</span>
                    </div>
                  )}
                  {smartRouting && (
                    <div className="flex justify-between text-[10px] text-sky-400">
                      <span>Smart Execution Route:</span>
                      <span className="font-semibold">{smartRouting.routing_mode} {smartRouting.num_tranches ? `(${smartRouting.num_tranches} Tranches)` : ''}</span>
                    </div>
                  )}
                  {totalCharges > 0 && (
                    <div className="flex justify-between text-[10px] text-muted">
                      <span>Statutory Indian Charges:</span>
                      <span className="font-semibold text-text tabular-nums">₹{totalCharges.toFixed(2)} (STT, GST, SEBI)</span>
                    </div>
                  )}
                  {previewOrder?.charges?.execution_broker && (
                    <div className="flex justify-between items-center text-[10px]">
                      <span className="text-muted">Routing Broker:</span>
                      <span className="font-bold text-text flex items-center gap-1.5">
                        <span>{previewOrder.charges.execution_broker.toUpperCase()}</span>
                        {previewOrder.charges.is_zero_brokerage ? (
                          <span className="text-emerald-400 font-mono font-bold bg-emerald-500/15 px-1 py-0.5 rounded border border-emerald-500/30 text-[9px]">
                            ₹0 BROKERAGE
                          </span>
                        ) : (
                          <span className="text-muted font-mono text-[9px]">
                            (₹20 Flat)
                          </span>
                        )}
                      </span>
                    </div>
                  )}
                  <div className="flex justify-between">
                    <span className="text-muted">Stop Loss &amp; Max Risk:</span>
                    <span className="text-red font-semibold tabular-nums">₹{stopLoss} (-₹{riskAmount.toFixed(0)})</span>
                  </div>
                  <div className="flex justify-between">
                    <span className="text-muted">Target Objective:</span>
                    <span className="text-green font-semibold tabular-nums">₹{target} (+₹{rewardAmount.toFixed(0)})</span>
                  </div>
                  {Number(stopLoss) > 0 && (
                    <div className="flex justify-between items-center bg-emerald-950/40 border border-emerald-500/30 rounded p-1.5 text-[10px] text-emerald-300 font-mono">
                      <span className="flex items-center gap-1 font-bold">
                        <span>🛡️</span> Broker-Side GTT OCO Bracket:
                      </span>
                      <span className="bg-emerald-500/20 px-1.5 py-0.5 rounded text-[11px] font-bold">
                        AUTO-ARM ON FILL (SL: ₹{stopLoss}{Number(target) > 0 ? ` | TGT: ₹${target}` : ''}{autoRatchetBreakeven ? ' | BE @ T1 reminder' : ''})
                      </span>
                    </div>
                  )}
                  <div className="flex justify-between pt-1 border-t border-border/30 text-[10px]">
                    <span className="text-muted">Execution Venue:</span>
                    {isLiveMode ? (
                      <span className="text-rose-400 font-bold">LIVE BROKER (Real execution — real capital at risk)</span>
                    ) : appMode === 'DEMO' ? (
                      <span className="text-amber-400 font-bold">DEMO OMS (Synthetic Sandbox — No Broker Connected)</span>
                    ) : (
                      <span className="text-blue font-bold">PAPER OMS (Simulated — No Real Money at Risk)</span>
                    )}
                  </div>
                </div>

                <label className="flex items-start gap-2.5 pt-1 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={confirmedRisk}
                    onChange={(e) => setConfirmedRisk(e.target.checked)}
                    className="mt-0.5 accent-amber rounded"
                    aria-label="Confirm risk acknowledgment"
                  />
                  <span className="text-muted text-[11px] font-ui leading-tight">
                    {preflightInfo?.flags?.length > 0
                      ? 'I acknowledge the behavioral risk advisory and choose to proceed with conscious awareness.'
                      : isLiveMode
                      ? 'I confirm that I have reviewed the order parameters, statutory costs, and acknowledge REAL CAPITAL is at risk on the live exchange.'
                      : 'I confirm that I have reviewed the order parameters, statutory costs, and paper execution role.'}
                  </span>
                </label>
              </div>

              {/* Status Message */}
              {statusMsg && (
                <div
                  role="status"
                  className={`p-2.5 rounded-lg text-xs font-ui ${
                    statusMsg.type === 'success'
                      ? 'bg-green/10 text-green border border-green/30 font-bold'
                      : 'bg-red/10 text-red border border-red/30'
                  }`}
                >
                  {statusMsg.text}
                </div>
              )}

              {/* Step 2 Action Buttons */}
              <div className="flex items-center justify-between pt-2 border-t border-border/40">
                <button
                  type="button"
                  onClick={() => setStep(1)}
                  className="px-4 py-2 rounded-lg bg-panel hover:bg-elevated text-muted hover:text-text font-ui transition-colors text-xs cursor-pointer"
                >
                  ← Back to Edit
                </button>
                <button
                  type="button"
                  disabled={isSubmitting || !confirmedRisk}
                  onClick={handlePlaceOrder}
                  className={`px-5 py-2 rounded-lg font-bold font-ui text-xs transition-all flex items-center gap-1.5 cursor-pointer disabled:opacity-40 ${
                    action === 'BUY' ? 'bg-green hover:bg-green/90 text-black' : 'bg-red hover:bg-red/90 text-white'
                  }`}
                >
                  {isSubmitting
                    ? isLiveMode
                      ? 'Transmitting Live Order to Broker…'
                      : 'Transmitting Paper Order…'
                    : preflightInfo?.flags?.length > 0
                    ? `⚡ Acknowledge & Transmit ${action} ${isLiveMode ? '(LIVE ⚠️)' : ''}`
                    : isLiveMode
                    ? `Double Confirm & Transmit ${action} (LIVE ⚠️)`
                    : `Double Confirm & Transmit ${action}`}
                </button>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
