/**
 * Institutional Single Source of Truth (SSOT) lifecycle resolver for AutoAlerts.
 */

import { resolveSpreadClassification } from './alertSegments'
import { computeExecutionLevels } from './alertExecutionLevels'
import { isAlertActive, resolveHorizonAndETA } from './alertHorizon'

/**
 * Institutional Single Source of Truth (SSOT) Lifecycle Resolver for AutoAlerts.
 * Unifies level calculation, price resolution, P&L, stage mapping, and UI badge pills.
 * Enforces historical immutability: closed/terminal alerts read recorded backend exit metrics
 * and NEVER oscillate or recalculate against live streaming market quotes.
 */
export function resolveAlertLifecycle(alert, { liveSpot = null, liveContract = null } = {}) {
  if (!alert) return null

  const isTerminal = !isAlertActive(alert)
  const isCrypto = (alert.exchange || '').toUpperCase() === 'CRYPTO' || (alert.exchange || '').toUpperCase() === 'BINANCE' || (alert.segment || '').toUpperCase() === 'CRYPTO'
  const horizonInfo = resolveHorizonAndETA(alert)

  const plan = alert.actionable_plan || {}
  const tradePlan = plan.trade_plan || {}
  const optPlan = plan.option_plan || null

  const rawContract = alert.contract_symbol || optPlan?.contract_symbol || plan.option_contract || ''
  const cleanContract = rawContract.replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE):/, '').trim().toUpperCase()
  const cleanSym = (alert.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE):/, '').trim().toUpperCase()

  let rawOptType = alert.option_type || optPlan?.option_type || (rawContract?.endsWith('PE') ? 'PE' : rawContract?.endsWith('CE') ? 'CE' : null)
  let rawStrike = alert.strike || optPlan?.strike || plan?.strike || alert.metrics?.strike

  if (!rawStrike || !rawOptType) {
    const text = `${alert.headline || ''} ${alert.summary || ''} ${rawContract || ''}`
    const optMatch = text.match(/(\d{4,6})\s*(CE|PE)\b/i)
    if (optMatch) {
      if (!rawStrike) rawStrike = optMatch[1]
      if (!rawOptType) rawOptType = optMatch[2].toUpperCase()
    }
  }
  const optType = rawOptType
  const strikeNum = rawStrike ? Number(String(rawStrike).replace(/[^0-9.-]/g, '')) : null
  const isFuture = Boolean(rawContract?.toUpperCase().includes('FUT') || alert.symbol?.toUpperCase().includes('FUT') || alert.derivative_type === 'FUT')

  const {
    isDirectionalSpread,
    isNeutralSpread,
    isPureDebitSpread,
  } = resolveSpreadClassification(alert)

  const condorCorridor = isNeutralSpread ? (
    alert.hedged_spread?.profit_corridor ||
    alert.actionable_plan?.profit_corridor ||
    alert.condor_corridor ||
    alert.profit_corridor ||
    (alert.metrics?.short_put_strike && alert.metrics?.short_call_strike ? `₹${Number(alert.metrics.short_put_strike).toLocaleString('en-IN')} – ₹${Number(alert.metrics.short_call_strike).toLocaleString('en-IN')}` : null) ||
    alert.headline?.match(/Corridor\s*\[([^\]]+)\]/i)?.[1] ||
    alert.summary?.match(/Safe corridor\s*(₹?[\d,]+(?:\.\d+)?\s*(?:to|–|-)\s*₹?[\d,]+(?:\.\d+)?)/i)?.[1] ||
    null
  ) : null

  const hasOptionContract = Boolean(
    (rawContract && (rawContract.endsWith('CE') || rawContract.endsWith('PE'))) ||
    ((optType === 'CE' || optType === 'PE') && (strikeNum || alert.option_premium || optPlan?.entry_premium)) ||
    plan.instrument_type === 'OPTION' ||
    (optPlan && optPlan.entry_premium > 0)
  )

  const isPureOption = alert.alert_type === 'OPTIONS_MOMENTUM' ||
    alert.alert_type === 'OPTION_WRITE' ||
    (alert.alert_type === 'GAMMA_BLAST' && optType) ||
    hasOptionContract

  const isSpotSetup = !isFuture && !hasOptionContract && (
    alert.alert_type === 'LEVEL_ARMED_TRIGGER' ||
    alert.alert_type === 'PRE_INFLECTION_DRYUP' ||
    alert.alert_type === 'ASYMMETRIC_OPPORTUNITY' ||
    alert.alert_type === 'SQUEEZE_BREAKOUT' ||
    alert.alert_type === 'SQUEEZE_BREAKDOWN' ||
    alert.alert_type === 'PATTERN_COILING' ||
    alert.alert_type === 'MOMENTUM_ACCELERATION' ||
    alert.alert_type === 'POCKET_PIVOT' ||
    alert.alert_type === 'PRECURSOR_RADAR' ||
    alert.alert_type === 'SMC_SWEEP' ||
    alert.alert_type === 'CIRCUIT_WARNING' ||
    alert.alert_type === 'COMMODITY_MOMENTUM' ||
    alert.alert_type === 'TURTLE_SOUP_SHORT' ||
    alert.alert_type === 'TURTLE_SOUP_PLUS_ONE_LONG' ||
    alert.alert_type === 'TURTLE_SOUP_SWEEP' ||
    alert.alert_type === 'IRON_CONDOR_PINNING' ||
    alert.alert_type === 'CRYPTO_SQUEEZE' ||
    alert.alert_type === 'CRYPTO_MOMENTUM'
  )

  // Bare exchange='NFO'/'BFO' on an uncontracted index/stock radar alert does NOT make it a derivative;
  // require an actual option, future, or spread contract.
  const _vm = alert?.vm && typeof alert.vm === 'object' ? alert.vm : null
  const isDerivative = _vm && typeof _vm.is_derivative === 'boolean'
    ? _vm.is_derivative
    : (!isSpotSetup && Boolean(
        isFuture ||
        isPureOption ||
        hasOptionContract ||
        alert.derivative_type === 'SPREAD' ||
        alert.derivative_type === 'OPTION' ||
        alert.alert_type === 'DEFINED_RISK_NEUTRAL' ||
        isNeutralSpread ||
        isPureDebitSpread ||
        Boolean(alert.hedged_spread)
      ))

  const dirStr = String(alert.direction || alert.metrics?.direction || '').toUpperCase()
  const isBull = dirStr === 'BULL' || dirStr === 'BULLISH' || dirStr === 'BUY' || alert.is_bull === true
  const isBear = dirStr === 'BEAR' || dirStr === 'BEARISH' || dirStr === 'SELL' || alert.is_bear === true
  const isNeutral = dirStr === 'NEUTRAL' ||
    alert.alert_type === 'IRON_CONDOR_PINNING' ||
    alert.alert_type === 'DEFINED_RISK_NEUTRAL' ||
    Boolean(alert.hedged_spread && alert.hedged_spread.strategy_name === 'IRON_CONDOR') ||
    (alert.headline || '').includes('CONDOR') ||
    (alert.headline || '').includes('NEUTRAL')

  const act = String(tradePlan.action || plan.action || '').toUpperCase()
  const refSpotForSell = Number(alert.underlying_spot || alert.spot || alert.metrics?.spot || 0)
  const optPremForSell = Number(alert.option_premium || 0)
  const hasGenuineOptPrem = optPremForSell > 0 && (
    !(refSpotForSell > 0 && Math.abs(optPremForSell - refSpotForSell) / refSpotForSell < 0.05) &&
    !((cleanSym.includes('NIFTY') || cleanSym.includes('SENSEX') || cleanSym.includes('BANKEX')) && optPremForSell > 3000)
  )
  const isShortOptionEligible = isDerivative && (isNeutralSpread || isPureOption || hasOptionContract || alert.alert_type === 'OPTION_WRITE')
  let isOptionSell = (_vm && typeof _vm.is_option_sell === 'boolean')
    ? _vm.is_option_sell
    : (isShortOptionEligible && (
        act === 'WRITE' ||
        alert.alert_type === 'OPTION_WRITE' ||
        (act === 'SELL' && !act.includes('BUY') && !(optType && act.includes(optType))) ||
        (hasGenuineOptPrem && alert.stop_loss && alert.target_level && alert.stop_loss > optPremForSell && alert.target_level < optPremForSell)
      ))
  if (!(_vm && typeof _vm.is_option_sell === 'boolean') && isShortOptionEligible && hasGenuineOptPrem && alert.stop_loss && alert.target_level && alert.stop_loss < optPremForSell && alert.target_level > optPremForSell) {
    isOptionSell = false
  }

  // 1. Resolve Execution Levels (share single isDerivative & isOptionSell SSOT)
  const levels = computeExecutionLevels(
    alert,
    isDerivative,
    liveSpot?.ltp,
    liveContract?.ltp,
    { isOptionSell }
  )
  const entryNum = levels.entry
  const slNum = levels.sl
  const t1Num = levels.t1
  const t2Num = levels.t2
  const t3Num = levels.t3

  // 2. SSOT Price Resolution
  // CRITICAL INVARIANT: For terminal/archived trades, NEVER use live streaming ticks!
  // Read recorded exit price: alert.ltp (which backend sets to CMP on exit)
  let currentPrice = null
  let spotNum = null
  let premiumNum = null

  if (isTerminal) {
    if (isDerivative) {
      const rawS = alert.underlying_spot != null ? alert.underlying_spot : alert.metrics?.spot
      spotNum = rawS != null ? Number(String(rawS).replace(/[^0-9.-]/g, '')) : null

      const isIndexOrStockSpot = (val) => {
        if (val == null || isNaN(val) || val <= 0) return false
        if (spotNum && Math.abs(val - spotNum) / spotNum < 0.05) return true
        if ((cleanSym.includes('NIFTY') || cleanSym.includes('SENSEX')) && val > 3000 && (entryNum == null || entryNum < 1500)) return true
        return false
      }

      let rawOpt = null
      if (alert.option_premium != null && Number(alert.option_premium) > 0 && !isIndexOrStockSpot(Number(alert.option_premium))) {
        rawOpt = alert.option_premium
      } else if (alert.ltp != null && Number(alert.ltp) > 0 && !isIndexOrStockSpot(Number(alert.ltp))) {
        rawOpt = alert.ltp
      } else if (alert.trigger_level != null && !isIndexOrStockSpot(Number(alert.trigger_level))) {
        rawOpt = alert.trigger_level
      } else {
        rawOpt = entryNum || alert.option_premium
      }

      currentPrice = rawOpt != null ? Number(String(rawOpt).replace(/[^0-9.-]/g, '')) : null
      premiumNum = currentPrice
    } else {
      const raw = alert.ltp != null ? alert.ltp : (alert.underlying_spot != null ? alert.underlying_spot : alert.trigger_level)
      currentPrice = raw != null ? Number(String(raw).replace(/[^0-9.-]/g, '')) : null
      spotNum = currentPrice
    }
  } else {
    // In-flight active trade: live quote takes priority, fallback to alert snapshot
    const rawSpot = liveSpot?.ltp ?? alert.underlying_spot ?? alert.spot ?? alert.metrics?.spot
    spotNum = rawSpot != null ? Number(String(rawSpot).replace(/[^0-9.-]/g, '')) : null
    if (!spotNum) {
      const spotMatch = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:Spot|Coiling at|@)\s*₹?([0-9,.]+)/i)
      if (spotMatch) {
        const v = Number(spotMatch[1].replace(/,/g, ''))
        if (v > 1000) spotNum = v
      }
    }

    if (isNeutralSpread) {
      premiumNum = entryNum
      currentPrice = premiumNum
    } else if (isDerivative) {
      const isIndexOrStockSpot = (val) => {
        if (val == null || isNaN(val) || val <= 0) return false
        if (spotNum && Math.abs(val - spotNum) / spotNum < 0.05) return true
        if ((cleanSym.includes('NIFTY') || cleanSym.includes('SENSEX')) && val > 3000 && (entryNum == null || entryNum < 1500)) return true
        return false
      }

      let rawOpt = null
      if (liveContract?.ltp != null && Number(liveContract.ltp) > 0) {
        rawOpt = liveContract.ltp
      } else if (alert.option_premium != null && Number(alert.option_premium) > 0 && !isIndexOrStockSpot(Number(alert.option_premium))) {
        rawOpt = alert.option_premium
      } else if (alert.ltp != null && Number(alert.ltp) > 0 && !isIndexOrStockSpot(Number(alert.ltp))) {
        rawOpt = alert.ltp
      } else {
        rawOpt = alert.trigger_level != null && !isIndexOrStockSpot(Number(alert.trigger_level)) ? alert.trigger_level : entryNum
      }

      premiumNum = rawOpt != null ? Number(String(rawOpt).replace(/[^0-9.-]/g, '')) : (alert.premium ? Number(alert.premium) : (entryNum && !isIndexOrStockSpot(entryNum) ? entryNum : null))
      currentPrice = premiumNum != null ? premiumNum : (spotNum != null ? spotNum : entryNum)
    } else {
      const rawEq = liveSpot?.ltp ?? alert.ltp ?? alert.underlying_spot ?? alert.spot ?? spotNum ?? entryNum ?? alert.trigger_level
      currentPrice = rawEq != null ? Number(String(rawEq).replace(/[^0-9.-]/g, '')) : null
    }
  }

  // 3. Return / P&L Resolution (SSOT)
  let liveReturn = null
  if (isTerminal && alert.pnl_pct !== undefined && alert.pnl_pct !== null) {
    const pctVal = Number(alert.pnl_pct)
    const pct = pctVal.toFixed(1)
    const diff = (entryNum && !isNaN(entryNum))
      ? ((isOptionSell ? -1 : 1) * (entryNum * (pctVal / 100)))
      : (currentPrice && entryNum ? currentPrice - entryNum : 0)
    liveReturn = {
      diff,
      pct,
      isProfitable: pctVal >= 0,
      isRealized: true,
      rMultiple: alert.r_multiple ?? null,
    }
  } else if (currentPrice && entryNum && entryNum > 0) {
    let diff = 0
    let isProf = false
    if (isDerivative) {
      diff = isOptionSell ? entryNum - currentPrice : currentPrice - entryNum
      isProf = diff >= 0
    } else if (isNeutral) {
      const spe = Number(alert.metrics?.short_pe || slNum || entryNum * 0.985)
      const sce = Number(alert.metrics?.short_ce || t1Num || entryNum * 1.015)
      isProf = currentPrice >= spe && currentPrice <= sce
      const center = (spe + sce) / 2
      diff = isProf ? Math.max(0, (entryNum * 0.015) - Math.abs(currentPrice - center) * 0.03) : -Math.min(Math.abs(currentPrice - spe), Math.abs(currentPrice - sce))
    } else {
      diff = isBull ? currentPrice - entryNum : entryNum - currentPrice
      isProf = diff >= 0
    }
    const pct = ((diff / entryNum) * 100).toFixed(1)
    liveReturn = {
      diff,
      pct,
      isProfitable: isProf,
      isRealized: isTerminal,
      rMultiple: alert.r_multiple ?? null,
    }
  }

  // 4. Stage & Milestones Resolution (SSOT)
  let isDisqualified = false
  let isTimeStop = false
  let isSLHit = false
  let isBreakevenHit = false
  let isTrailedProfitHit = false
  let isExpired = false
  let isInvalidated = false
  let isT3Hit = false
  let isT2Hit = false
  let isT1Hit = false
  let isRunnerExit = false
  let isTrail = false
  let isEarly = false
  let isIgnited = false
  let isPrimed = false
  let isStalk = false
  let isActionable = false
  let resolvedStage = String(alert.stage || '').toUpperCase()

  const rawStage = String(alert.stage || '').toUpperCase()
  const targetStatus = String(alert.target_status || alert.targetStatus || '').toUpperCase()
  const reason = String(alert.invalidation_reason || alert.archive_reason || alert.summary || '').toUpperCase()

  const isTriggered = Boolean(
    alert.triggered ||
    alert.triggered_at ||
    alert.is_triggered ||
    rawStage === 'IGNITED' ||
    rawStage === 'TRIGGERED' ||
    rawStage === 'T1_ACHIEVED' ||
    rawStage === 'T2_ACHIEVED' ||
    rawStage === 'TARGET_ACHIEVED' ||
    rawStage === 'RUNNER_EXIT' ||
    rawStage === 'SL_HIT'
  )
  const isPreTrigger = !isTriggered && ['EARLY_WARNING', 'STALK', 'PRIMED', 'PENDING', 'ACTIONABLE'].includes(rawStage)

  if (isTerminal) {
    // IMMUTABLE HISTORICAL RECORD: Read stage strictly from backend SSOT
    if (rawStage === 'SETUP_DISQUALIFIED' || targetStatus === 'SETUP_DISQUALIFIED' || (!isTriggered && (alert.is_invalidated || alert.isInvalidated))) {
      resolvedStage = 'SETUP_DISQUALIFIED'
      isDisqualified = true
    } else if (rawStage === 'TIME_STOP_EXIT' || targetStatus === 'TIME_STOP_EXIT' || reason.includes('TIME-STOP') || reason.includes('TIME STOP')) {
      resolvedStage = 'TIME_STOP_EXIT'
      isTimeStop = true
    } else if (rawStage === 'SL_HIT' || targetStatus === 'SL_HIT' || (isTriggered && (reason.includes('STOP_LOSS') || reason.includes('SL HIT') || reason.includes('SL BREACH')))) {
      const hasTerminalProfitMilestone = Boolean(
        (alert.achieved_milestones && Array.isArray(alert.achieved_milestones) && (
          alert.achieved_milestones.includes('T0_5_ACHIEVED') ||
          alert.achieved_milestones.includes('BREAKEVEN_LOCKED') ||
          alert.achieved_milestones.includes('DE_RISK_0_5R') ||
          alert.achieved_milestones.includes('T1_ACHIEVED') ||
          alert.achieved_milestones.includes('RUNNER_EXIT')
        )) ||
        targetStatus === 'RUNNER_CLOSED' ||
        targetStatus === 'BREAKEVEN_CLOSED' ||
        targetStatus === 'BREAKEVEN_LOCKED' ||
        reason.includes('BREAKEVEN') ||
        reason.includes('TRAILING') ||
        reason.includes('PROFIT SECURED') ||
        (slNum && entryNum && (
          isDerivative
            ? (isOptionSell ? slNum <= entryNum + 0.5 : slNum >= entryNum - 0.5)
            : (isBull ? slNum >= entryNum - 0.5 : slNum <= entryNum + 0.5)
        ))
      )
      if (hasTerminalProfitMilestone) {
        resolvedStage = 'RUNNER_EXIT'
        isRunnerExit = true
        if (reason.includes('BREAKEVEN') || targetStatus === 'BREAKEVEN_CLOSED' || targetStatus === 'BREAKEVEN_LOCKED' || rawStage === 'BREAKEVEN_LOCKED') {
          isBreakevenHit = true
        } else {
          isTrailedProfitHit = true
        }
      } else {
        resolvedStage = 'SL_HIT'
        isSLHit = true
      }
    } else if (rawStage === 'SESSION_CLOSE_EXIT' || targetStatus === 'SESSION_CLOSE_EXIT' || reason.includes('session expired') || reason.includes('SESSION EXPIRED') || reason.includes('Intraday session expired')) {
      resolvedStage = 'SESSION_CLOSE_EXIT'
      isExpired = true
    } else if (rawStage === 'SUPERSEDED' || targetStatus === 'SUPERSEDED' || reason.includes('Superseded by')) {
      resolvedStage = 'SUPERSEDED'
      isExpired = true
    } else if (rawStage === 'EXPIRED' || alert.is_expired || alert.isExpired) {
      resolvedStage = 'EXPIRED'
      isExpired = true
    } else if (rawStage === 'TARGET_ACHIEVED' || rawStage === 'COMPLETED' || targetStatus === 'TARGET_ACHIEVED') {
      resolvedStage = 'TARGET_ACHIEVED'
      isT3Hit = true
      isT2Hit = true
      isT1Hit = true
    } else if (rawStage === 'RUNNER_EXIT' || targetStatus === 'RUNNER_CLOSED') {
      resolvedStage = 'RUNNER_EXIT'
      isRunnerExit = true
    } else if (rawStage === 'T2_ACHIEVED' || targetStatus === 'T2_ACHIEVED') {
      resolvedStage = 'T2_ACHIEVED'
      isT2Hit = true
      isT1Hit = true
    } else if (rawStage === 'T1_ACHIEVED' || targetStatus === 'T1_ACHIEVED') {
      resolvedStage = 'T1_ACHIEVED'
      isT1Hit = true
    } else if (alert.is_invalidated || alert.isInvalidated || rawStage === 'INVALIDATED') {
      resolvedStage = 'INVALIDATED'
      isInvalidated = true
    } else {
      resolvedStage = rawStage || 'ARCHIVED'
      isInvalidated = true
    }

    // Historical milestone checks for dots
    if (alert.achieved_milestones && Array.isArray(alert.achieved_milestones)) {
      if (alert.achieved_milestones.includes('T1_ACHIEVED')) isT1Hit = true
      if (alert.achieved_milestones.includes('T2_ACHIEVED')) isT2Hit = true
      if (alert.achieved_milestones.includes('TARGET_ACHIEVED') || alert.achieved_milestones.includes('T3_ACHIEVED')) isT3Hit = true
    }
  } else {
    // ACTIVE IN-FLIGHT OR PRE-TRIGGER TRADE: Dynamic evaluation
    const isExplicitSL = Boolean(
      rawStage === 'SL_HIT' ||
      targetStatus === 'SL_HIT' ||
      (isTriggered && (reason.includes('STOP_LOSS') || reason.includes('SL HIT') || reason.includes('SL BREACH')))
    )

    // CRITICAL INVARIANT: Stop-loss and Target checks ONLY apply to triggered / in-flight positions!
    // Untriggered / pre-trigger setups have not entered yet and cannot breach SL or hit targets.
    const isPriceBreachedSL = !isPreTrigger && Boolean(
      slNum && currentPrice && (
        isDerivative
          ? (isOptionSell ? currentPrice >= slNum : currentPrice <= slNum)
          : isNeutral
          ? (currentPrice < slNum || (alert.metrics?.long_ce && currentPrice > alert.metrics.long_ce))
          : (isBull ? currentPrice <= slNum : currentPrice >= slNum)
      )
    )

    const isBreachedStop = isExplicitSL || isPriceBreachedSL

    const hasProfitMilestone = Boolean(
      (alert.achieved_milestones && Array.isArray(alert.achieved_milestones) && (
        alert.achieved_milestones.includes('T0_5_ACHIEVED') ||
        alert.achieved_milestones.includes('BREAKEVEN_LOCKED') ||
        alert.achieved_milestones.includes('DE_RISK_0_5R') ||
        alert.achieved_milestones.includes('T1_ACHIEVED') ||
        alert.achieved_milestones.includes('T2_ACHIEVED') ||
        alert.achieved_milestones.includes('TARGET_ACHIEVED') ||
        alert.achieved_milestones.includes('RUNNER_EXIT')
      )) ||
      targetStatus === 'T0_5_ACHIEVED' ||
      targetStatus === 'BREAKEVEN_LOCKED' ||
      targetStatus === 'RUNNER_CLOSED' ||
      targetStatus === 'BREAKEVEN_CLOSED' ||
      rawStage === 'RUNNER_EXIT' ||
      rawStage === 'BREAKEVEN_LOCKED' ||
      reason.includes('BREAKEVEN') ||
      reason.includes('TRAILING') ||
      reason.includes('PROFIT SECURED') ||
      reason.includes('SCALE 1') ||
      reason.includes('TARGET 0.5')
    )

    // Check if the current stop-loss level is at or above breakeven:
    const isStopAtOrAboveBreakeven = Boolean(
      slNum && entryNum && (
        isDerivative
          ? (isOptionSell ? slNum <= entryNum + 0.5 : slNum >= entryNum - 0.5)
          : (isBull ? slNum >= entryNum - 0.5 : slNum <= entryNum + 0.5)
      )
    )

    const isBreakevenOrTrailedStop = isBreachedStop && (hasProfitMilestone || isStopAtOrAboveBreakeven)

    if (isBreakevenOrTrailedStop) {
      isSLHit = false
      const isSecuredProfit = Boolean(
        slNum && entryNum && (
          isDerivative
            ? (isOptionSell ? slNum < entryNum - 1.0 : slNum > entryNum + 1.0)
            : (isBull ? slNum > entryNum + 1.0 : slNum < entryNum - 1.0)
        )
      )
      if (isSecuredProfit) {
        isTrailedProfitHit = true
      } else {
        isBreakevenHit = true
      }
    } else {
      isSLHit = isBreachedStop
    }

    isT3Hit = !isPreTrigger && Boolean(
      rawStage === 'TARGET_ACHIEVED' || rawStage === 'COMPLETED' || targetStatus === 'TARGET_ACHIEVED' ||
      (t3Num && currentPrice && !isSLHit && !isBreakevenOrTrailedStop && (
        isDerivative ? (isOptionSell ? currentPrice <= t3Num : currentPrice >= t3Num) : (isBull ? currentPrice >= t3Num : currentPrice <= t3Num)
      ))
    )

    isT2Hit = !isPreTrigger && Boolean(
      isT3Hit || rawStage === 'T2_ACHIEVED' || targetStatus === 'T2_ACHIEVED' ||
      (t2Num && currentPrice && !isSLHit && !isBreakevenOrTrailedStop && (
        isDerivative ? (isOptionSell ? currentPrice <= t2Num : currentPrice >= t2Num) : (isBull ? currentPrice >= t2Num : currentPrice <= t2Num)
      ))
    )

    isT1Hit = !isPreTrigger && Boolean(
      isT2Hit || rawStage === 'T1_ACHIEVED' || targetStatus === 'T1_ACHIEVED' ||
      (t1Num && currentPrice && !isSLHit && !isBreakevenOrTrailedStop && (
        isDerivative ? (isOptionSell ? currentPrice <= t1Num : currentPrice >= t1Num) : (isBull ? currentPrice >= t1Num : currentPrice <= t1Num)
      ))
    )

    isTrail = rawStage === 'TRAILING_UPDATE'
    isEarly = rawStage === 'EARLY_WARNING'
    isIgnited = rawStage === 'IGNITED'
    isPrimed = rawStage === 'PRIMED'
    isStalk = rawStage === 'STALK'
    isActionable = rawStage === 'ACTIONABLE'
    resolvedStage = isTrailedProfitHit
      ? 'RUNNER_EXIT'
      : isBreakevenHit
      ? 'BREAKEVEN_EXIT'
      : isSLHit
      ? 'SL_HIT'
      : isT3Hit
      ? 'TARGET_ACHIEVED'
      : isT2Hit
      ? 'T2_ACHIEVED'
      : isT1Hit
      ? 'T1_ACHIEVED'
      : rawStage
  }

  // 5. Stage Pill & Trajectory Status
  let stagePill = { label: '🟢 ACTIVE', cls: 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-500/10 dark:text-emerald-400 dark:border-emerald-500/20', icon: '🟢' }
  let trajectoryStatus = { badge: '🟢 ACTIVE', text: 'Trade in flight — active execution', theme: 'emerald' }

  const isScratchDirective = Boolean(
    rawStage === 'IN_FLIGHT_WARNING' ||
    rawStage === 'TIME_STOP_SCRATCH' ||
    (alert.headline && (alert.headline.includes('SCRATCH') || alert.headline.includes('STAGNATION'))) ||
    (alert.summary && (alert.summary.includes('DECISION: VELOCITY_STAGNATION_SCRATCH') || alert.summary.includes('DECISION: THETA_STAGNATION_SCRATCH'))) ||
    alert.trailing_decision === 'VELOCITY_STAGNATION_SCRATCH' ||
    alert.trailing_decision === 'THETA_STAGNATION_SCRATCH'
  )

  if (isDisqualified) {
    stagePill = { label: '🚫 CANCELLED', cls: 'bg-zinc-100 text-zinc-800 border-zinc-300 dark:bg-zinc-700/40 dark:text-zinc-300 dark:border-zinc-600/40', icon: '🚫' }
    trajectoryStatus = { badge: '🚫 CANCELLED (NO FILL)', text: alert.invalidation_reason || 'Setup invalidated prior to trigger — trade was never entered', theme: 'slate' }
  } else if (isScratchDirective) {
    stagePill = { label: '⏱️ SCRATCH DIRECTIVE', cls: 'bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-500/25 dark:text-amber-200 dark:border-amber-400/60 ring-1 ring-amber-500/40 animate-pulse', icon: '⏱️' }
    trajectoryStatus = { badge: '⏱️ SCRATCH DIRECTIVE ACTIVE', text: alert.summary || alert.invalidation_reason || 'Velocity stagnation reached — scratch position near breakeven', theme: 'amber' }
  } else if (isTimeStop) {
    stagePill = { label: '⏱️ TIME STOP', cls: 'bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:border-amber-500/40', icon: '⏱️' }
    trajectoryStatus = { badge: '⏱️ TIME STOP', text: alert.invalidation_reason || 'Velocity time stop reached — closed at CMP', theme: 'amber' }
  } else if (isTrailedProfitHit) {
    stagePill = { label: '💰 TRAIL SL HIT', cls: 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-500/25 dark:text-emerald-200 dark:border-emerald-400/60 ring-1 ring-emerald-500/40' + (!isTerminal ? ' animate-pulse' : ''), icon: '💰' }
    trajectoryStatus = { badge: '💰 TRAILED SL HIT', text: alert.invalidation_reason || 'Trailed stop hit — secured profit locked in', theme: 'emerald' }
  } else if (isBreakevenHit) {
    stagePill = { label: '🛡️ BREAKEVEN HIT', cls: 'bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-500/25 dark:text-amber-200 dark:border-amber-400/60 ring-1 ring-amber-500/40' + (!isTerminal ? ' animate-pulse' : ''), icon: '🛡️' }
    trajectoryStatus = { badge: '🛡️ BREAKEVEN HIT', text: alert.invalidation_reason || 'Trailed stop triggered at breakeven — capital protected', theme: 'amber' }
  } else if (isSLHit) {
    stagePill = { label: '🛑 SL HIT', cls: 'bg-rose-100 text-rose-800 border-rose-300 dark:bg-rose-500/25 dark:text-rose-300 dark:border-rose-500/60 ring-1 ring-rose-500/40' + (!isTerminal ? ' animate-pulse' : ''), icon: '🛑' }
    trajectoryStatus = { badge: '🛑 SL BREACHED', text: alert.invalidation_reason || 'Stop loss triggered — trade thesis invalidated', theme: 'rose' }
  } else if (isExpired) {
    stagePill = { label: '⏱️ EXPIRED', cls: 'bg-zinc-100 text-zinc-800 border-zinc-300 dark:bg-zinc-700/40 dark:text-zinc-300 dark:border-zinc-600/40', icon: '⏱️' }
    trajectoryStatus = { badge: '⏱️ EXPIRED', text: alert.invalidation_reason || 'Session time cutoff reached — trade closed', theme: 'slate' }
  } else if (isInvalidated) {
    stagePill = { label: '⚠️ INVALIDATED', cls: 'bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:border-amber-500/40', icon: '⚠️' }
    trajectoryStatus = { badge: '⚠️ INVALIDATED', text: alert.invalidation_reason || 'Trade setup invalidated — structure or momentum collapsed', theme: 'amber' }
  } else if (isT3Hit) {
    stagePill = { label: '🚀 T3 HIT', cls: 'bg-purple-100 text-purple-800 border-purple-300 dark:bg-purple-500/25 dark:text-purple-200 dark:border-purple-400/60 ring-1 ring-purple-500/40' + (!isTerminal ? ' animate-pulse' : ''), icon: '🚀' }
    trajectoryStatus = { badge: '🚀 T3 REACHED', text: 'Target 3 hit — runners locked (+6R+ extension)', theme: 'purple' }
  } else if (isT2Hit) {
    stagePill = { label: '🏁 T2 HIT', cls: 'bg-cyan-100 text-cyan-800 border-cyan-300 dark:bg-cyan-500/25 dark:text-cyan-200 dark:border-cyan-400/60 ring-1 ring-cyan-500/40' + (!isTerminal ? ' animate-pulse' : ''), icon: '🏁' }
    trajectoryStatus = { badge: '🏁 T2 ACHIEVED', text: 'Target 2 hit — 75% profit secured, trailing at T1', theme: 'cyan' }
  } else if (isT1Hit) {
    stagePill = { label: '🎯 T1 HIT', cls: 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-500/25 dark:text-emerald-200 dark:border-emerald-400/60 ring-1 ring-emerald-500/40' + (!isTerminal ? ' animate-pulse' : ''), icon: '🎯' }
    trajectoryStatus = { badge: '🎯 T1 ACHIEVED', text: 'Target 1 hit — 50% scale out complete, SL ratcheted to breakeven', theme: 'emerald' }
  } else if (isRunnerExit) {
    stagePill = { label: '🏁 RUNNER EXIT', cls: 'bg-cyan-100 text-cyan-800 border-cyan-300 dark:bg-cyan-500/25 dark:text-cyan-200 dark:border-cyan-400/60', icon: '🏁' }
    trajectoryStatus = { badge: '🏁 RUNNER CLOSED', text: alert.invalidation_reason || 'Runner trailing exit hit — remaining position closed', theme: 'cyan' }
  } else if (isTrail) {
    stagePill = { label: '📈 TRAIL', cls: 'bg-blue-100 text-blue-800 border-blue-300 dark:bg-blue-500/20 dark:text-blue-300 dark:border-blue-500/40', icon: '📈' }
    trajectoryStatus = { badge: '📈 TRAILING ACTIVE', text: alert.trailing_rationale || 'Trailing stop active to protect gains', theme: 'blue' }
  } else if (rawStage === 'ACTIONABLE') {
    const isWeekend = new Date().getDay() === 0 || new Date().getDay() === 6
    const isClosed = (String(alert.environment || '').toUpperCase() !== 'LIVE' && alert.market_status === 'SESSION_CLOSED') || isWeekend
    if (isClosed) {
      stagePill = { label: '📅 MONDAY OPEN', cls: 'bg-indigo-100 text-indigo-800 border-indigo-300 dark:bg-indigo-500/20 dark:text-indigo-300 dark:border-indigo-500/40 ring-1 ring-indigo-500/30', icon: '📅' }
      trajectoryStatus = { badge: '📅 WEEKEND RADAR', text: 'Off-market swing playbook — stalk for Monday 09:15 open', theme: 'indigo' }
    } else {
      stagePill = { label: '⚡ ACTIONABLE', cls: 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-500/20 dark:text-emerald-300 dark:border-emerald-500/40 ring-1 ring-emerald-500/30 animate-pulse', icon: '⚡' }
      trajectoryStatus = { badge: '⚡ ACTIONABLE NOW', text: `Setup active at entry level ${isCrypto ? '$' : '₹'}${entryNum ? entryNum.toFixed(1) : ''} — ready to execute`, theme: 'emerald' }
    }
  } else if (isPrimed) {
    stagePill = { label: '🎯 PRIMED', cls: 'bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-400/20 dark:text-amber-300 dark:border-amber-400/50 ring-1 ring-amber-400/30 animate-pulse', icon: '🎯' }
    trajectoryStatus = { badge: '🎯 PRIMED', text: `Proximity zone reached — awaiting trigger breakout at ${isCrypto ? '$' : '₹'}${entryNum ? entryNum.toFixed(1) : ''}`, theme: 'amber' }
  } else if (isStalk) {
    stagePill = { label: '🦅 STALK', cls: 'bg-sky-100 text-sky-800 border-sky-300 dark:bg-sky-500/15 dark:text-sky-400 dark:border-sky-500/30', icon: '🦅' }
    trajectoryStatus = { badge: '🦅 STALK', text: `Setup tracked on radar — waiting for trigger zone approach at ${isCrypto ? '$' : '₹'}${entryNum ? entryNum.toFixed(1) : ''}`, theme: 'sky' }
  } else if (isEarly) {
    stagePill = { label: '👀 RADAR', cls: 'bg-amber-100 text-amber-800 border-amber-300 dark:bg-amber-500/15 dark:text-amber-400 dark:border-amber-500/30', icon: '👀' }
    const _isUpTraj = levels?.isUpwardPayoff !== undefined ? levels.isUpwardPayoff : (isDerivative ? !isOptionSell : isBull)
    trajectoryStatus = { badge: '👀 RADAR (AWAITING IGNITION)', text: `Setup forming on radar — awaiting ${_isUpTraj ? 'breakout above' : 'breakdown below'} ${isCrypto ? '$' : '₹'}${entryNum ? entryNum.toFixed(1) : ''}`, theme: 'amber' }
  } else if (isIgnited) {
    stagePill = { label: '🔥 IGNITED', cls: 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-500/15 dark:text-emerald-400 dark:border-emerald-500/30 animate-pulse', icon: '🔥' }
    trajectoryStatus = { badge: '🔥 IGNITED', text: 'Breakout confirmed — trade active in flight', theme: 'emerald' }
  } else if (!isPreTrigger && liveReturn && currentPrice && entryNum) {
    if (liveReturn.isProfitable) {
      if (t1Num) {
        const t1Dist = Math.abs(t1Num - entryNum)
        const currDist = Math.abs(currentPrice - entryNum)
        const pctToT1 = Math.min(100, Math.max(0, Math.round((currDist / (t1Dist || 1)) * 100)))
        const ptsAway = Math.abs(t1Num - currentPrice)
        trajectoryStatus = {
          badge: `🟢 RIGHT DIRECTION (+${liveReturn.pct}%)`,
          text: `${pctToT1}% progress to T1 (${ptsAway > 0 ? `₹${ptsAway.toFixed(1)} away` : 'at target'})`,
          theme: 'emerald',
        }
      } else {
        trajectoryStatus = {
          badge: `🟢 PROFITABLE (+${liveReturn.pct}%)`,
          text: `Moving favorably from entry ₹${entryNum.toFixed(1)}`,
          theme: 'emerald',
        }
      }
    } else {
      if (slNum) {
        const slDist = Math.abs(entryNum - slNum)
        const adverseDist = Math.abs(entryNum - currentPrice)
        const pctToSL = Math.min(100, Math.max(0, Math.round((adverseDist / (slDist || 1)) * 100)))
        const ptsBuffer = Math.abs(currentPrice - slNum)
        trajectoryStatus = {
          badge: `⚠️ PULLBACK (${liveReturn.pct}%)`,
          text: `${pctToSL}% toward SL — ₹${ptsBuffer.toFixed(1)} buffer remaining`,
          theme: 'amber',
        }
      } else {
        const _isUpAg = levels?.isUpwardPayoff !== undefined ? levels.isUpwardPayoff : (isDerivative ? !isOptionSell : isBull)
        trajectoryStatus = {
          badge: `⚠️ AGAINST ENTRY (${liveReturn.pct}%)`,
          text: _isUpAg ? 'Testing below entry level' : 'Testing above entry level',
          theme: 'amber',
        }
      }
    }
  }

  return {
    isTerminal,
    isDisqualified,
    isDerivative,
    isBull: isNeutral ? false : (isBear && !isBull ? false : (isBull ? true : (levels?.isUpwardPayoff !== undefined ? levels.isUpwardPayoff : false))),
    isBear: isNeutral ? false : (isBear && !isBull ? true : (isBull ? false : (levels?.isUpwardPayoff !== undefined ? !levels.isUpwardPayoff : false))),
    isNeutral,
    isNeutralSpread,
    isDirectionalSpread,
    isPureDebitSpread,
    condorCorridor,
    isOptionSell,
    isUpwardPayoff: levels?.isUpwardPayoff ?? (isDerivative ? !isOptionSell : isBull),
    cleanSym,
    cleanContract,
    rawContract,
    optType,
    strikeNum,
    isFuture,
    isCrypto,
    currSym: isCrypto ? '$' : '₹',
    levels,
    noChaseNum: levels?.no_chase_boundary ?? null,
    spotNoChaseNum: levels?.spot_no_chase_boundary ?? null,
    entryNum,
    slNum,
    t1Num,
    t2Num,
    t3Num,
    currentPrice,
    spotNum,
    premiumNum,
    liveReturn,
    resolvedStage,
    stage: resolvedStage,
    isPreTrigger,
    isActionable,
    stagePill,
    trajectoryStatus,
    isTimeStop,
    isScratchDirective,
    isSLHit,
    isExpired,
    isInvalidated,
    isT3Hit,
    isT2Hit,
    isT1Hit,
    isRunnerExit,
    isTrail,
    isEarly,
    isIgnited,
    isPrimed,
    isStalk,
    horizonInfo,
  }
}
