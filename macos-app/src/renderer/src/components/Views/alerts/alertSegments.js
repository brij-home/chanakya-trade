/**
 * Alert segment classification, expiry details, and spread classification.
 */

export const MCX_COMMODITY_SYMBOLS = new Set([
  'CRUDEOIL', 'CRUDEOILM', 'GOLD', 'GOLDM', 'GOLDGUINEA', 'SILVER', 'SILVERM', 'SILVERMIC',
  'NATURALGAS', 'COPPER', 'ALUMINIUM', 'ZINC', 'LEAD', 'NICKEL', 'MENTHAOIL',
])
export const CDS_CURRENCY_SYMBOLS = new Set(['USDINR', 'EURINR', 'GBPINR', 'JPYINR', 'EURUSD', 'GBPUSD'])
export const CRYPTO_SYMBOLS = new Set([
  'BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'DOGE',
  'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'XRPUSDT', 'DOGEUSDT',
  'BTC-PERP', 'ETH-PERP', 'SOL-PERP', 'XRP-PERP', 'DOGE-PERP',
])
export const NSE_INDEX_SYMBOLS = new Set([
  'NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'NIFTYNXT50', 'SENSEX', 'BANKEX',
  'NIFTY 50', 'NIFTY BANK', 'NIFTY FINANCIAL SERVICES', 'NIFTY MID SELECT',
])

export function classifyAlertSegment(alert) {
  if (!alert) return 'EQUITY'
  const cleanSym = (alert.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE|DERIBIT):/, '').trim().toUpperCase()
  const exch = (alert.exchange || '').toUpperCase()
  const seg = (alert.segment || alert.metrics?.segment || alert.actionable_plan?.segment || '').toUpperCase()

  if (seg === 'FNO_INDEX') return 'FNO_INDEX'

  if (
    exch === 'CRYPTO' ||
    exch === 'BINANCE' ||
    exch === 'DERIBIT' ||
    seg === 'CRYPTO' ||
    alert.symbol?.toUpperCase().startsWith('CRYPTO:') ||
    alert.symbol?.toUpperCase().startsWith('BINANCE:') ||
    alert.symbol?.toUpperCase().startsWith('DERIBIT:') ||
    CRYPTO_SYMBOLS.has(cleanSym) ||
    cleanSym.endsWith('USDT')
  ) return 'CRYPTO'

  if (
    exch === 'MCX' ||
    seg === 'MCX' ||
    seg === 'COMMODITY' ||
    alert.symbol?.toUpperCase().startsWith('MCX:') ||
    MCX_COMMODITY_SYMBOLS.has(cleanSym)
  ) return 'COMMODITY'

  if (
    exch === 'CDS' ||
    seg === 'CDS' ||
    seg === 'CURRENCY' ||
    CDS_CURRENCY_SYMBOLS.has(cleanSym)
  ) return 'CURRENCY'

  const isIndex = NSE_INDEX_SYMBOLS.has(cleanSym) || seg === 'INDEX' || cleanSym.endsWith('INDEX') || cleanSym.startsWith('NIFTY')
  if (isIndex) return 'FNO_INDEX'

  const isFut = Boolean(
    alert.contract_symbol?.toUpperCase().includes('FUT') ||
    alert.symbol?.toUpperCase().includes('FUT') ||
    alert.derivative_type === 'FUT' ||
    alert.alert_type === 'FUTURES'
  )
  const isOption = Boolean(
    alert.option_type || (alert.strike && Number(alert.strike) > 0) ||
    (alert.contract_symbol && alert.contract_symbol !== cleanSym && (alert.contract_symbol.includes('CE') || alert.contract_symbol.includes('PE')))
  )
  const isDerivAlt = alert.alert_type === 'GAMMA_BLAST' || alert.alert_type === 'OPTIONS_MOMENTUM' || alert.alert_type === 'OPTION_WRITE'
  const isStockDeriv = Boolean(
    seg === 'FNO_STOCK' ||
    (seg === 'FNO' && !isIndex) ||
    isFut || isOption || isDerivAlt ||
    (exch === 'NFO' && (isFut || isOption || alert.contract_symbol))
  )

  if (isStockDeriv) {
    return 'FNO_STOCK'
  }

  return 'EQUITY'
}

export function formatExpiryDetails(alert) {
  if (!alert) return null

  const plan = alert.actionable_plan || {}
  const optPlan = plan.option_plan || {}
  const derivAdvice = plan.derivatives_advice || {}

  // 1. Resolve raw date with complete fallback cascade
  let expiryDate =
    alert.expiry_date ||
    alert.expiry_details?.raw_date ||
    optPlan.expiry_date ||
    optPlan.expiry ||
    derivAdvice.expiry ||
    alert.expiry ||
    null

  // 2. Resolve contract symbol
  const rawContract =
    alert.contract_symbol ||
    optPlan.contract_symbol ||
    plan.option_contract ||
    ''
  const contractSym = rawContract.replace(/^(NSE|BSE|MCX|NFO|CDS):/, '').trim().toUpperCase()

  const cleanSym = (alert.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS):/, '').trim().toUpperCase()

  // Cash equity & multi-quarter compounder alerts with no option/futures contract must never invent an expiry badge
  const isCashEquitySetup = Boolean(
    !expiryDate &&
    !contractSym &&
    !alert.option_type &&
    !alert.strike &&
    !optPlan.strike &&
    !optPlan.option_type &&
    (
      String(alert.segment || '').toUpperCase() === 'EQUITY' ||
      String(alert.time_horizon || '').toUpperCase() === 'MULTIBAGGER' ||
      String(alert.alert_type || '').toUpperCase() === 'MULTIBAGGER'
    )
  )
  if (isCashEquitySetup) return null
  const isIndex = ['NIFTY', 'BANKNIFTY', 'FINNIFTY', 'MIDCPNIFTY', 'SENSEX', 'BANKEX'].some((idx) =>
    cleanSym.includes(idx)
  )

  let d = null
  let inferredExpiryType = null
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
  const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']

  // 3. Parse explicit expiry date string if present
  if (expiryDate) {
    try {
      const cleanDate = String(expiryDate).split('T')[0].trim()
      const parts = cleanDate.split(/[-/]/)
      if (parts.length === 3) {
        if (parts[0].length === 4) {
          d = new Date(Number(parts[0]), Number(parts[1]) - 1, Number(parts[2]))
        } else {
          d = new Date(Number(parts[2]), Number(parts[1]) - 1, Number(parts[0]))
        }
      }
    } catch (_) {}
  }

  // 4. If no explicit date string, parse contract symbol tokens
  if ((!d || isNaN(d.getTime())) && contractSym) {
    // 4a. Broker YYYYMMDD format (matched FIRST before weekly): e.g. UNITDSPR202609291380PE, POLICYBZR202610271100PE, HAL202609294800PE
    const mIso = contractSym.match(/([A-Z0-9_&]+?)(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(\d+(?:\.\d+)?)(CE|PE)$/i)
    if (mIso) {
      const yr = parseInt(mIso[2], 10)
      const mo = parseInt(mIso[3], 10) - 1
      const day = parseInt(mIso[4], 10)
      const parsed = new Date(yr, mo, day)
      if (!isNaN(parsed.getTime())) {
        d = parsed
        inferredExpiryType = isIndex ? 'WEEKLY' : 'MONTHLY'
      }
    }

    // 4b. NSE Index Weekly contract format: e.g. NIFTY2692425000CE (26=2026, 9=Sep, 24=day 24)
    // Month codes: 1-9 for Jan-Sep, O for Oct, N for Nov, D for Dec
    // Strictly requires valid day (01-31) and applies only to index contracts
    if ((!d || isNaN(d.getTime())) && isIndex) {
      const mWeekly = contractSym.match(/^([A-Z]+)(\d{2})([1-9OND])(0[1-9]|[12]\d|3[01])(\d+(?:\.\d+)?)(CE|PE)$/i)
      if (mWeekly) {
        const yr = 2000 + parseInt(mWeekly[2], 10)
        const mCode = mWeekly[3].toUpperCase()
        const mo = mCode === 'O' ? 9 : mCode === 'N' ? 10 : mCode === 'D' ? 11 : parseInt(mCode, 10) - 1
        const day = parseInt(mWeekly[4], 10)
        const parsed = new Date(yr, mo, day)
        if (!isNaN(parsed.getTime())) {
          d = parsed
          inferredExpiryType = 'WEEKLY'
        }
      }
    }

    // 4c. Monthly contract format: e.g. NIFTY26SEP25000CE or RELIANCE26SEP2900CE
    if (!d || isNaN(d.getTime())) {
      const mMonthly = contractSym.match(/(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)/i)
      if (mMonthly) {
        const yr = 2000 + parseInt(mMonthly[1], 10)
        const mStr = mMonthly[2].toUpperCase()
        const mIdx = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'].indexOf(mStr)
        if (mIdx >= 0) {
          // Approximate to last Thursday of month
          const lastDay = new Date(yr, mIdx + 1, 0)
          let lastThuDay = lastDay.getDate() - ((lastDay.getDay() + 7 - 4) % 7)
          d = new Date(yr, mIdx, lastThuDay)
          inferredExpiryType = 'MONTHLY'
        }
      }
    }
  }

  // 5. Determine Expiry Type ('WEEKLY' vs 'MONTHLY')
  let isWeekly = false
  let isMonthly = true

  const explicitType =
    alert.expiry_type ||
    optPlan.expiry_type ||
    (alert.expiry_details?.is_weekly ? 'WEEKLY' : alert.expiry_details?.is_monthly ? 'MONTHLY' : null)

  if (explicitType === 'WEEKLY') {
    isWeekly = true
    isMonthly = false
  } else if (explicitType === 'MONTHLY') {
    isWeekly = false
    isMonthly = true
  } else if (!isIndex) {
    // Single-stock equities on NSE/BSE only have monthly options
    isWeekly = false
    isMonthly = true
  } else if (d && !isNaN(d.getTime())) {
    // For index options, if adding 7 days crosses the month boundary, it is the monthly contract
    const nextWeek = new Date(d.getTime() + 7 * 86400000)
    if (nextWeek.getMonth() !== d.getMonth()) {
      isWeekly = false
      isMonthly = true
    } else {
      isWeekly = true
      isMonthly = false
    }
  } else if (inferredExpiryType) {
    isWeekly = inferredExpiryType === 'WEEKLY'
    isMonthly = inferredExpiryType === 'MONTHLY'
  } else {
    isWeekly = isIndex
    isMonthly = !isIndex
  }

  let monthName = alert.expiry_month_name || alert.expiry_details?.month_name || null
  let formatted = alert.expiry_formatted || alert.expiry_details?.formatted || null
  let dte = alert.dte !== undefined && alert.dte !== null ? alert.dte : null
  let weekday = null
  let dateFormatted = null

  if (d && !isNaN(d.getTime())) {
    const today = new Date()
    today.setHours(0, 0, 0, 0)
    const target = new Date(d)
    target.setHours(0, 0, 0, 0)
    const calculatedDte = Math.round((target - today) / (1000 * 60 * 60 * 24))

    // Guard against deep historical years (e.g. year 2020 parsed from corrupted tokens)
    if (calculatedDte < -365 || d.getFullYear() < 2024) {
      d = null
      dateFormatted = null
      dte = null
    } else {
      dte = calculatedDte
      monthName = `${months[d.getMonth()]} ${d.getFullYear()}`
      weekday = days[d.getDay()]
      const dayOfMonth = d.getDate().toString().padStart(2, '0')
      dateFormatted = `${d.getDate()}-${months[d.getMonth()]}`

      if (isWeekly) {
        formatted = `${dayOfMonth}-${months[d.getMonth()]}-${d.getFullYear()} (${weekday}) Weekly Expiry`
      } else {
        formatted = `${monthName} Monthly Expiry (${dayOfMonth}-${months[d.getMonth()]}-${d.getFullYear()})`
      }
    }
  }

  const shortBadge = isWeekly ? '⚡W' : '📅M'
  const tag = isWeekly ? 'WEEKLY' : 'MONTHLY'
  const dateToken = dateFormatted || (expiryDate ? String(expiryDate).split('T')[0] : monthName)
  const dteToken = dte !== null ? ` (${dte}d)` : ''
  const fullDisplay = dateToken ? `${shortBadge} ${dateToken}${dteToken}` : `${shortBadge} ${tag}`

  return {
    monthName: monthName || 'Current Cycle',
    formatted: formatted || (isWeekly ? 'Weekly Expiry' : 'Monthly Expiry'),
    dte,
    isWeekly,
    isMonthly,
    weekday,
    dateFormatted,
    shortBadge,
    tag,
    fullDisplay,
    badgeText: isWeekly
      ? `⚡ ${formatted || 'WEEKLY CONTRACT'}`
      : `📅 ${monthName ? `${monthName.toUpperCase()} ` : ''}MONTHLY CONTRACT`,
  }
}

export function computeNextExpiryOpportunity(alert, expiryInfo) {
  if (alert.next_expiry_opportunity) {
    return {
      recommendedContract: alert.next_expiry_opportunity.recommended_contract || alert.next_expiry_opportunity.recommendedContract,
      tag: alert.next_expiry_opportunity.tag || 'THETA-HEDGED ROLL',
      justification: alert.next_expiry_opportunity.justification,
    }
  }

  const isFuture = Boolean(
    alert.contract_symbol?.toUpperCase().includes('FUT') ||
    alert.symbol?.toUpperCase().includes('FUT') ||
    alert.derivative_type === 'FUT' ||
    alert.alert_type === 'FUTURES'
  )

  const isSpotSetup = alert.alert_type === 'LEVEL_ARMED_TRIGGER' || alert.alert_type === 'PRE_INFLECTION_DRYUP' || alert.alert_type === 'ASYMMETRIC_OPPORTUNITY' || alert.alert_type === 'SQUEEZE_BREAKOUT' || alert.alert_type === 'SQUEEZE_BREAKDOWN' || alert.alert_type === 'PATTERN_COILING' || alert.alert_type === 'MOMENTUM_ACCELERATION' || alert.alert_type === 'POCKET_PIVOT' || alert.alert_type === 'PRECURSOR_RADAR' || alert.alert_type === 'SMC_SWEEP' || alert.alert_type === 'CIRCUIT_WARNING' || alert.alert_type === 'COMMODITY_MOMENTUM'

  const isDerivative = !isSpotSetup && Boolean(
    isFuture ||
    alert.option_type ||
    alert.strike ||
    alert.contract_symbol ||
    alert.expiry_date ||
    alert.alert_type === 'GAMMA_BLAST' ||
    alert.alert_type === 'OPTIONS_MOMENTUM'
  )
  if (!isDerivative) return null

  const dte = expiryInfo.dte
  const plan = alert.actionable_plan || {}
  const tradePlan = plan.trade_plan || {}
  const overrun = tradePlan.session_overrun_risk
  const thetaDrag = tradePlan.theta_drag_pct_of_gain || 0

  if ((dte !== null && dte <= 4) || overrun || thetaDrag >= 1.0) {
    if (expiryInfo.isWeekly) {
      return {
        recommendedContract: 'Next Weekly or Monthly Expiry',
        tag: 'THETA-HEDGED ROLL',
        justification: `Near-term weekly expiry faces accelerated theta decay (${dte !== null ? `${dte} DTE` : '<4 DTE'}). Target the next weekly or monthly expiry to give the breakout sufficient runway without severe gamma pin-risk or time decay.`,
      }
    } else {
      const now = new Date()
      const currentMonth = expiryInfo.monthName || now.toLocaleString('en-US', { month: 'short', year: 'numeric' })
      const nextMonthDate = new Date(now.getFullYear(), now.getMonth() + 1, 1)
      const nextMonth = nextMonthDate.toLocaleString('en-US', { month: 'short', year: 'numeric' })
      return {
        recommendedContract: `${nextMonth} Monthly Expiry`,
        tag: 'RUNWAY EXTENSION ROLL',
        justification: `Current ${currentMonth} contract has limited sessions remaining (${dte !== null ? `${dte} DTE` : '≤4 DTE'}). Entering the ${nextMonth} cycle provides 30+ sessions of runway, eliminating overnight theta decay friction and delta compression.`,
      }
    }
  }

  if (alert.stage === 'EARLY_WARNING' && expiryInfo.isWeekly) {
    const now = new Date()
    const currentMonth = expiryInfo.monthName || now.toLocaleString('en-US', { month: 'short', year: 'numeric' })
    return {
      recommendedContract: `${currentMonth} Monthly Contract`,
      tag: 'SWING / POSITIONAL TIP',
      justification: `Early-warning coiling setups often take 3–5 sessions to ignite. Opting for the Monthly contract avoids weekly decay drag while the base forms.`,
    }
  }

  return null
}

export function resolveSpreadClassification(alert) {
  if (!alert) {
    return {
      spreadObj: null,
      strategyName: '',
      flowType: '',
      isDirectionalSpread: false,
      isNeutralSpread: false,
      isPureDebitSpread: false,
    }
  }
  const plan = alert.actionable_plan || {}
  const tradePlan = plan.trade_plan || {}
  const optPlan = plan.option_plan || {}
  const spreadObj =
    alert.hedged_spread ||
    plan.hedged_spread ||
    alert.metrics?.hedged_spread ||
    optPlan?.hedged_spread ||
    tradePlan?.hedged_spread ||
    null

  const strategyName = String(
    spreadObj?.strategy_name ||
    alert.metrics?.strategy ||
    plan.options_recommended_structure ||
    plan.action ||
    ''
  ).toUpperCase()
  const flowType = String(spreadObj?.flow_type || '').toUpperCase()
  const headlineUpper = String(alert.headline || '').toUpperCase()
  const summaryStr = String(alert.summary || '')
  const dirStr = String(alert.direction || alert.metrics?.direction || '').toUpperCase()

  const isDirectionalSpread = Boolean(
    strategyName === 'BULL_CALL_SPREAD' ||
    strategyName === 'BEAR_PUT_SPREAD' ||
    flowType === 'NET_DEBIT' ||
    headlineUpper.includes('BULL CALL SPREAD') ||
    headlineUpper.includes('BEAR PUT SPREAD')
  )

  const isCreditVerticalSpread = Boolean(
    strategyName === 'BULL_PUT_SPREAD' ||
    strategyName === 'BEAR_CALL_SPREAD'
  )

  const isNeutralSpread = Boolean(
    !isDirectionalSpread && (
      alert.alert_type === 'DEFINED_RISK_NEUTRAL' ||
      alert.alert_type === 'IRON_CONDOR_PINNING' ||
      strategyName === 'IRON_CONDOR' ||
      strategyName === 'SHORT_STRANGLE' ||
      strategyName === 'SHORT_STRADDLE' ||
      flowType === 'NET_CREDIT' ||
      isCreditVerticalSpread ||
      headlineUpper.includes('CONDOR') ||
      summaryStr.includes('Iron Condor') ||
      (alert.derivative_type === 'SPREAD' && dirStr === 'NEUTRAL')
    )
  )

  const isPureDebitSpread = Boolean(
    isDirectionalSpread &&
    !isNeutralSpread && (
      alert.alert_type === 'INDEX_POSITIONAL_SPREAD' ||
      alert.derivative_type === 'SPREAD' ||
      plan.instrument_type === 'OPTION_SPREAD' ||
      (!optPlan?.entry_premium && !alert.option_premium)
    )
  )

  return {
    spreadObj,
    strategyName,
    flowType,
    isDirectionalSpread,
    isNeutralSpread,
    isPureDebitSpread,
  }
}

export const CANONICAL_VEHICLES = [
  'NAKED_CALL',
  'NAKED_PUT',
  'HEDGED_SPREAD',
  'RATIO_SPREAD',
  'FUTURES',
  'SPOT_CASH',
  'CRYPTO_SPOT',
]

const DEFINED_RISK_SPREAD_ALERT_TYPES = new Set([
  'DEFINED_RISK_NEUTRAL',
  'IRON_CONDOR',
  'CREDIT_SPREAD',
])

export function classifyExecutionVehicle(alert) {
  if (!alert) return 'SPOT_CASH'
  const direct = String(alert.execution_vehicle || '').toUpperCase()
  if (CANONICAL_VEHICLES.includes(direct)) return direct

  const plan = alert.actionable_plan || {}
  const metrics = alert.metrics || {}
  const prefVeh = String(plan.preferred_vehicle || alert.preferred_vehicle || '').toUpperCase()
  const mandate = String(
    plan.execution_style_mandate || alert.execution_style_mandate || metrics.execution_style_mandate || ''
  ).toUpperCase()
  const instType = String(plan.instrument_type || alert.instrument_type || '').toUpperCase()
  const contract = String(alert.contract_symbol || alert.contract || plan.contract || '').toUpperCase()
  const symU = String(alert.symbol || '').toUpperCase()
  const action = String(plan.action || alert.action || '').toUpperCase()
  const altType = String(alert.alert_type || '').toUpperCase()
  const derivType = String(alert.derivative_type || '').toUpperCase()
  const opType = String(alert.option_type || plan.option_type || '').toUpperCase()
  const dir = String(alert.direction || '').toUpperCase()

  const hp = plan.hedge_plan || plan.hedged_spread || alert.hedge_plan || metrics.hedge_plan
  const hpObj = hp && typeof hp === 'object' ? hp : null
  const hpStrat = String(hpObj?.strategy || '').toUpperCase()
  const hpPref = String(hpObj?.preferred_vehicle || '').toUpperCase()
  if (prefVeh === 'RATIO_SPREAD_1X2' || hpPref === 'RATIO_SPREAD_1X2' || hpStrat.includes('RATIO')) {
    return 'RATIO_SPREAD'
  }

  const hpPoorRr = Boolean(hpObj?.is_poor_rr)
  const sp = resolveSpreadClassification(alert)
  if (
    (!hpPoorRr &&
      (prefVeh === 'SPREAD_ONLY' ||
        prefVeh === 'HEDGED_SPREAD' ||
        prefVeh === 'CREDIT_SPREAD' ||
        hpPref === 'SPREAD_ONLY' ||
        mandate === 'HEDGED_SPREAD_MANDATORY')) ||
    sp.isNeutralSpread ||
    sp.isPureDebitSpread ||
    instType === 'OPTION_SPREAD' ||
    instType === 'SPREAD' ||
    DEFINED_RISK_SPREAD_ALERT_TYPES.has(altType) ||
    action.includes('SPREAD') ||
    contract.includes('SPREAD') ||
    contract.includes('/')
  ) {
    return 'HEDGED_SPREAD'
  }

  if (
    contract.includes('FUT') ||
    symU.includes('FUT') ||
    derivType === 'FUT' ||
    prefVeh === 'FUTURES' ||
    ['FUT', 'FUTURE', 'FUTURES'].includes(instType) ||
    ['FUTURES', 'STOCK_FUTURES', 'INDEX_FUTURES', 'CURRENCY_BREAKOUT', 'CURRENCY_BREAKDOWN'].includes(altType) ||
    ['BUY_FUT', 'SELL_SHORT_FUT', 'BUY FUT', 'SHORT FUT'].some((tok) => action.includes(tok))
  ) {
    return 'FUTURES'
  }

  const hasOpt =
    opType === 'CE' ||
    opType === 'PE' ||
    /\b(?:CE|PE)\b|\d+(?:CE|PE)$/.test(contract) ||
    ['GAMMA_BLAST', 'OPTIONS_MOMENTUM', 'INDEX_CALL_SETUP', 'INDEX_PUT_SETUP'].includes(altType) ||
    prefVeh === 'DEFINED_RISK_OPTION' ||
    derivType === 'OPT' ||
    ['BUY_CALL', 'BUY_PUT', 'BUY CE', 'BUY PE', 'SELL_CALL', 'SELL_PUT'].some((tok) =>
      action.includes(tok)
    )
  if (hasOpt) {
    if (
      opType === 'PE' ||
      contract.endsWith('PE') ||
      /\bPE\b|\d+PE$/.test(contract) ||
      altType.includes('PUT') ||
      action.includes('PUT')
    ) {
      return 'NAKED_PUT'
    }
    if (
      opType === 'CE' ||
      contract.endsWith('CE') ||
      /\bCE\b|\d+CE$/.test(contract) ||
      altType.includes('CALL') ||
      action.includes('CALL')
    ) {
      return 'NAKED_CALL'
    }
    return ['BEARISH', 'SHORT', 'SELL'].includes(dir) ? 'NAKED_PUT' : 'NAKED_CALL'
  }

  const seg = classifyAlertSegment(alert)
  if (seg === 'CRYPTO') return 'CRYPTO_SPOT'
  if (seg === 'COMMODITY' || seg === 'CURRENCY') return 'FUTURES'
  return 'SPOT_CASH'
}
