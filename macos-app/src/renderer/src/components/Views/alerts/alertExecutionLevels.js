/**
 * Quantitative execution entry, stop-loss, targets, and R:R level calculation.
 */

import { INDEX_LOT_SIZES, getCanonicalLotSize } from '../../../data/fnoMetadata'
import { resolveSpreadClassification } from './alertSegments'

export function computeExecutionLevels(alert, isDerivative, spotNum, optLtpNum, options = {}) {
  const dirStr = String(alert.direction || alert.metrics?.direction || '').toUpperCase()
  const plan = alert.actionable_plan || {}
  const tradePlan = plan.trade_plan || {}
  const optPlan = plan.option_plan || null

  const parseQuickNum = (val) => {
    if (val == null) return null
    if (typeof val === 'number') return isNaN(val) ? null : val
    const str = String(val).trim()
    const m = str.replace(/,/g, '').match(/[-+]?[0-9]+(?:\.[0-9]+)?/)
    return m ? Number(m[0]) : null
  }
  // Early direction geometry: include ALL normalized store fields (alert.sl, alert.t1, alert.entry, alert.initial_stop_loss)
  // so PRECURSOR_RADAR coiling setups with direction=BEAR but upward SL/T1 geometry are correctly detected as upward.
  const rawEntryCheck = parseQuickNum(tradePlan.entry_price || plan.entry_price || alert.trigger_level || alert.entry_price || alert.entry || alert.ltp)
  const rawSlCheck = parseQuickNum(tradePlan.invalidation_stop || plan.stop_loss || alert.stop_loss || alert.initial_stop_loss || alert.sl)
  const rawT1Check = parseQuickNum(tradePlan.target_1 || plan.target_1 || alert.target_1 || alert.t1 || alert.target_level)

  // Level geometry takes PRIORITY over direction tag for spot/index radar setups (PRECURSOR_RADAR, PATTERN_COILING, etc.)
  // where direction=BEAR is sometimes used as market context but the actual SL/T1 geometry is upward.
  const _geomUpward = Boolean(rawSlCheck && rawT1Check && rawEntryCheck && rawSlCheck < rawEntryCheck && rawT1Check > rawEntryCheck)
  const _geomDownward = Boolean(rawSlCheck && rawT1Check && rawEntryCheck && rawSlCheck > rawEntryCheck && rawT1Check < rawEntryCheck)
  const _isSpotRadar = (alert.alert_type === 'PRECURSOR_RADAR' || alert.alert_type === 'PATTERN_COILING' || alert.alert_type === 'PRE_INFLECTION_DRYUP' || alert.alert_type === 'ASYMMETRIC_OPPORTUNITY' || alert.alert_type === 'SQUEEZE_BREAKOUT') && !alert.option_type && !alert.contract_symbol
  // For spot/index radar types, if geometry clearly contradicts the direction tag, trust geometry
  const isBull = alert.is_bull === true ||
    (_isSpotRadar && _geomUpward) ||
    (!_isSpotRadar && (dirStr === 'BULL' || dirStr === 'BULLISH' || dirStr === 'BUY')) ||
    (_isSpotRadar && !_geomDownward && (dirStr === 'BULL' || dirStr === 'BULLISH' || dirStr === 'BUY')) ||
    (!_isSpotRadar && _geomUpward && !_geomDownward && (dirStr !== 'BEAR' && dirStr !== 'BEARISH' && dirStr !== 'SELL')) ||
    Boolean(rawSlCheck && rawT1Check && rawEntryCheck && rawSlCheck < rawEntryCheck && rawT1Check > rawEntryCheck && dirStr !== 'BEAR' && dirStr !== 'BEARISH' && dirStr !== 'SELL')
  const isBear = alert.is_bear === true ||
    (_isSpotRadar && _geomDownward && !_geomUpward) ||
    (!_isSpotRadar && !_geomUpward && (dirStr === 'BEAR' || dirStr === 'BEARISH' || dirStr === 'SELL')) ||
    (!_isSpotRadar && !_geomUpward && _geomDownward)
  const cleanSym = (alert.symbol || '').replace(/^(NSE|BSE|MCX|NFO|CDS|CRYPTO|BINANCE):/, '').trim().toUpperCase()
  const rawContract = alert.contract_symbol || optPlan?.contract_symbol || plan.option_contract || ''
  let optType = alert.option_type || optPlan?.option_type || (rawContract?.endsWith('PE') ? 'PE' : rawContract?.endsWith('CE') ? 'CE' : null)

  const textForOpt = `${alert.headline || ''} ${alert.summary || ''} ${rawContract || ''}`
  const optMatch = textForOpt.match(/(\d{4,6})\s*(CE|PE)\b/i)
  if (!optType && optMatch) {
    optType = optMatch[2].toUpperCase()
  }

  const {
    spreadObj,
    isDirectionalSpread,
    isNeutralSpread,
    isPureDebitSpread,
  } = resolveSpreadClassification(alert)

  const isPureOption = alert.alert_type === 'OPTIONS_MOMENTUM' || alert.alert_type === 'OPTION_WRITE'
  const hasOptionMeta = Boolean(
    isPureOption ||
    optType ||
    (rawContract && (rawContract.endsWith('CE') || rawContract.endsWith('PE'))) ||
    (optPlan && Number(optPlan.entry_premium) > 0) ||
    alert.derivative_type === 'OPTION' ||
    isNeutralSpread ||
    isPureDebitSpread ||
    Boolean(spreadObj)
  )

  const resolvedIsDerivative = typeof isDerivative === 'boolean'
    ? isDerivative
    : Boolean(
        alert.alert_type !== 'LEVEL_ARMED_TRIGGER' && (
          alert.is_derivative ||
          hasOptionMeta ||
          alert.derivative_type === 'SPREAD' ||
          alert.derivative_type === 'FUT' ||
          rawContract?.toUpperCase().includes('FUT')
        )
      )
  const useOptionScaleGuards = resolvedIsDerivative && hasOptionMeta

  const effectiveSpot = (spotNum && Number(spotNum) > 0)
    ? Number(spotNum)
    : (alert.underlying_spot && Number(alert.underlying_spot) > 0)
    ? Number(alert.underlying_spot)
    : (alert.metrics?.spot && Number(alert.metrics?.spot) > 0)
    ? Number(alert.metrics?.spot)
    : null

  const parseCleanNumber = (val) => {
    if (val == null) return null
    if (typeof val === 'number') return isNaN(val) ? null : val
    const str = String(val).trim()
    const m = str.replace(/,/g, '').match(/[-+]?[0-9]+(?:\.[0-9]+)?/)
    if (!m) return null
    const num = Number(m[0])
    return isNaN(num) ? null : num
  }

  const isSpotScale = (val) => {
    if (val == null || isNaN(val) || val <= 0) return false
    if (effectiveSpot && effectiveSpot > 0 && Math.abs(val - effectiveSpot) / effectiveSpot < 0.35) return true
    if ((cleanSym.includes('NIFTY') || cleanSym.includes('SENSEX') || cleanSym.includes('BANKEX')) && val > 3000) return true
    if (effectiveSpot && effectiveSpot > 0 && val > effectiveSpot * 0.5) return true
    return false
  }

  let entry = null

  if (isNeutralSpread) {
    const effLot = getCanonicalLotSize(cleanSym, alert.lot_size || alert.metrics?.lot_size, alert.expiry_date || optPlan?.expiry_date) || 1
    const rawCredit = alert.actionable_plan?.entry_price || alert.metrics?.net_credit || alert.hedged_spread?.net_cashflow || alert.actionable_plan?.net_credit || alert.net_credit || alert.credit || alert.entry
    if (rawCredit != null) {
      const parsedCredit = parseCleanNumber(rawCredit)
      if (parsedCredit > 1000 && effLot > 1) {
        entry = Math.round((parsedCredit / effLot) * 100) / 100
      } else {
        entry = parsedCredit
      }
    }
    if (!entry) {
      const credMatch = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:Credit|collects)\s*₹?([0-9,.]+)/i)
      if (credMatch) {
        const parsed = parseCleanNumber(credMatch[1])
        if (parsed > 1000 && effLot > 1) {
          entry = Math.round((parsed / effLot) * 100) / 100
        } else {
          entry = parsed
        }
      }
    }
  } else if (useOptionScaleGuards) {
    if (optPlan?.entry_premium && parseCleanNumber(optPlan.entry_premium) > 0) {
      entry = parseCleanNumber(optPlan.entry_premium)
    } else if (isPureDebitSpread && spreadObj) {
      const effLot = getCanonicalLotSize(cleanSym, alert.lot_size || alert.metrics?.lot_size, alert.expiry_date || optPlan?.expiry_date) || 1
      if (spreadObj.net_debit_per_unit && parseCleanNumber(spreadObj.net_debit_per_unit) > 0) {
        entry = parseCleanNumber(spreadObj.net_debit_per_unit)
      } else if (Array.isArray(spreadObj.legs) && spreadObj.legs.length >= 2 && spreadObj.legs[0]?.premium != null && spreadObj.legs[1]?.premium != null) {
        entry = Math.max(0.1, Math.round(Math.abs(Number(spreadObj.legs[0].premium) - Number(spreadObj.legs[1].premium)) * 100) / 100)
      } else if (spreadObj.net_cashflow != null && effLot > 0) {
        const cf = Math.abs(parseCleanNumber(spreadObj.net_cashflow) || 0)
        entry = cf > 1000 && effLot > 1 ? Math.round((cf / effLot) * 100) / 100 : cf
      }
    }
    if (!entry && plan.entry_price && parseCleanNumber(plan.entry_price) > 0 && !isSpotScale(parseCleanNumber(plan.entry_price))) {
      entry = parseCleanNumber(plan.entry_price)
    } else if (plan.entry_premium && parseCleanNumber(plan.entry_premium) > 0) {
      entry = parseCleanNumber(plan.entry_premium)
    } else if (plan.option_entry && parseCleanNumber(plan.option_entry) > 0) {
      entry = parseCleanNumber(plan.option_entry)
    } else if (alert.initial_entry_premium && parseCleanNumber(alert.initial_entry_premium) > 0) {
      entry = parseCleanNumber(alert.initial_entry_premium)
    } else if (alert.entry && parseCleanNumber(alert.entry) > 0 && !isSpotScale(parseCleanNumber(alert.entry))) {
      entry = parseCleanNumber(alert.entry)
    } else if (alert.entry_price && parseCleanNumber(alert.entry_price) > 0 && !isSpotScale(parseCleanNumber(alert.entry_price))) {
      entry = parseCleanNumber(alert.entry_price)
    } else if (alert.trigger_level && parseCleanNumber(alert.trigger_level) > 0 && !isSpotScale(parseCleanNumber(alert.trigger_level))) {
      entry = parseCleanNumber(alert.trigger_level)
    } else if (plan.trigger_level && parseCleanNumber(plan.trigger_level) > 0 && !isSpotScale(parseCleanNumber(plan.trigger_level))) {
      entry = parseCleanNumber(plan.trigger_level)
    } else if (plan.recommended_entry && parseCleanNumber(plan.recommended_entry) > 0 && !alert.underlying_spot && !isSpotScale(parseCleanNumber(plan.recommended_entry))) {
      entry = parseCleanNumber(plan.recommended_entry)
    } else if (plan.entry_zone && parseCleanNumber(plan.entry_zone) > 0 && !isSpotScale(parseCleanNumber(plan.entry_zone))) {
      entry = parseCleanNumber(plan.entry_zone)
    } else if (alert.option_premium && parseCleanNumber(alert.option_premium) > 0 && !isSpotScale(parseCleanNumber(alert.option_premium))) {
      entry = parseCleanNumber(alert.option_premium)
    } else if (alert.premium && parseCleanNumber(alert.premium) > 0 && !isSpotScale(parseCleanNumber(alert.premium))) {
      entry = parseCleanNumber(alert.premium)
    } else if (alert.ltp && parseCleanNumber(alert.ltp) > 0 && !isSpotScale(parseCleanNumber(alert.ltp))) {
      entry = parseCleanNumber(alert.ltp)
    } else if (optLtpNum && optLtpNum > 0 && !isSpotScale(optLtpNum)) {
      entry = optLtpNum
    }
  } else {
    if (tradePlan.entry_price) {
      entry = parseCleanNumber(tradePlan.entry_price)
    } else if (plan.entry_price) {
      entry = parseCleanNumber(plan.entry_price)
    } else if (plan.spot_entry) {
      entry = parseCleanNumber(plan.spot_entry)
    } else if (plan.trigger_level) {
      entry = parseCleanNumber(plan.trigger_level)
    } else if (alert.entry) {
      entry = parseCleanNumber(alert.entry)
    } else if (alert.trigger_level) {
      entry = parseCleanNumber(alert.trigger_level)
    } else if (alert.entry_price) {
      entry = parseCleanNumber(alert.entry_price)
    } else if (alert.ltp) {
      entry = parseCleanNumber(alert.ltp)
    } else if (alert.spot) {
      entry = parseCleanNumber(alert.spot)
    } else if (effectiveSpot) {
      entry = effectiveSpot
    }
  }

  // Graceful text fallback if entry is still missing
  if (!entry || isNaN(entry) || entry <= 0) {
    const textAll = `${alert.headline || ''} ${alert.summary || ''}`
    const entryMatch = textAll.match(/(?:Buy above|ignited at|Coiling at|@|Entry:\s*₹?)\s*₹?([0-9,.]+)/i)
    if (entryMatch) {
      const v = parseCleanNumber(entryMatch[1])
      if (v && v > 0 && (isDerivative ? !isSpotScale(v) : true)) entry = v
    }
  }

  // Graceful fallback: If derivative search yielded null or was spot-scale, preserve underlying spot levels
  if (!entry || isNaN(entry) || entry <= 0) {
    if (tradePlan.entry_price) entry = parseCleanNumber(tradePlan.entry_price)
    else if (plan.entry_price) entry = parseCleanNumber(plan.entry_price)
    else if (plan.trigger_level) entry = parseCleanNumber(plan.trigger_level)
    else if (alert.trigger_level) entry = parseCleanNumber(alert.trigger_level)
    else if (alert.entry) entry = parseCleanNumber(alert.entry)
    else if (alert.entry_price) entry = parseCleanNumber(alert.entry_price)
    else if (alert.ltp) entry = parseCleanNumber(alert.ltp)
    else entry = isDerivative ? (optLtpNum || effectiveSpot || null) : (effectiveSpot || null)
  }

  let sl = null
  if (isNeutralSpread) {
    const effLot = getCanonicalLotSize(cleanSym, alert.lot_size || alert.metrics?.lot_size, alert.expiry_date || optPlan?.expiry_date) || 1
    const rawLoss = alert.actionable_plan?.stop_loss || alert.metrics?.max_loss || alert.hedged_spread?.max_loss || alert.actionable_plan?.max_loss || alert.max_loss || alert.sl
    if (rawLoss != null) {
      const parsedLoss = parseCleanNumber(rawLoss)
      if (parsedLoss > 1000 && effLot > 1) {
        sl = Math.round((parsedLoss / effLot) * 100) / 100
      } else {
        sl = parsedLoss
      }
    }
    if (!sl) {
      const lossMatch = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:Capped max loss|Max Loss)\s*₹?([0-9,.]+)/i)
      if (lossMatch) {
        const parsed = parseCleanNumber(lossMatch[1])
        if (parsed > 1000 && effLot > 1) {
          sl = Math.round((parsed / effLot) * 100) / 100
        } else {
          sl = parsed
        }
      }
    }
  } else if (useOptionScaleGuards) {
    if (optPlan?.sl_premium && parseCleanNumber(optPlan.sl_premium) > 0) {
      sl = parseCleanNumber(optPlan.sl_premium)
    } else if (plan.stop_loss && parseCleanNumber(plan.stop_loss) > 0 && !isSpotScale(parseCleanNumber(plan.stop_loss))) {
      sl = parseCleanNumber(plan.stop_loss)
    } else if (plan.invalidation_stop && parseCleanNumber(plan.invalidation_stop) > 0 && !isSpotScale(parseCleanNumber(plan.invalidation_stop))) {
      sl = parseCleanNumber(plan.invalidation_stop)
    } else if (plan.option_sl && parseCleanNumber(plan.option_sl) > 0) {
      sl = parseCleanNumber(plan.option_sl)
    } else if (alert.option_stop_loss && parseCleanNumber(alert.option_stop_loss) > 0) {
      sl = parseCleanNumber(alert.option_stop_loss)
    } else if (alert.sl && parseCleanNumber(alert.sl) > 0 && !isSpotScale(parseCleanNumber(alert.sl))) {
      sl = parseCleanNumber(alert.sl)
    } else if (alert.stop_loss && parseCleanNumber(alert.stop_loss) > 0 && !isSpotScale(parseCleanNumber(alert.stop_loss))) {
      sl = parseCleanNumber(alert.stop_loss)
    } else if (alert.initial_stop_loss && parseCleanNumber(alert.initial_stop_loss) > 0 && !isSpotScale(parseCleanNumber(alert.initial_stop_loss))) {
      sl = parseCleanNumber(alert.initial_stop_loss)
    }
  } else {
    if (tradePlan.invalidation_stop) {
      sl = parseCleanNumber(tradePlan.invalidation_stop)
    } else if (plan.stop_loss) {
      sl = parseCleanNumber(plan.stop_loss)
    } else if (plan.invalidation_stop) {
      sl = parseCleanNumber(plan.invalidation_stop)
    } else if (plan.spot_stop_loss) {
      sl = parseCleanNumber(plan.spot_stop_loss)
    } else if (alert.sl) {
      sl = parseCleanNumber(alert.sl)
    } else if (alert.stop_loss) {
      sl = parseCleanNumber(alert.stop_loss)
    }
  }

  // Graceful text fallback for SL
  if (!sl || isNaN(sl) || sl <= 0) {
    const slMatch = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:SL|Stop-Loss|invalidation at)\s*₹?([0-9,.]+)/i)
    if (slMatch) {
      const v = parseCleanNumber(slMatch[1])
      if (v && v > 0) sl = v
    }
  }

  if (!sl || isNaN(sl) || sl <= 0) {
    if (tradePlan.invalidation_stop) sl = parseCleanNumber(tradePlan.invalidation_stop)
    else if (plan.stop_loss) sl = parseCleanNumber(plan.stop_loss)
    else if (plan.invalidation_stop) sl = parseCleanNumber(plan.invalidation_stop)
    else if (alert.sl) sl = parseCleanNumber(alert.sl)
    else if (alert.stop_loss) sl = parseCleanNumber(alert.stop_loss)
    else if (entry) {
      sl = isDerivative ? Math.max(1, entry * 0.80) : isBull ? entry * 0.985 : entry * 1.015
    }
  }

  let t1 = null
  if (isNeutralSpread) {
    if (plan.target_1 && parseCleanNumber(plan.target_1) > 0) {
      t1 = parseCleanNumber(plan.target_1)
    } else if (alert.t1 && parseCleanNumber(alert.t1) > 0) {
      const parsedT1 = parseCleanNumber(alert.t1)
      const effLot = getCanonicalLotSize(cleanSym, alert.lot_size || alert.metrics?.lot_size, alert.expiry_date || optPlan?.expiry_date) || 1
      t1 = (parsedT1 > 1000 && effLot > 1) ? Math.round((parsedT1 / effLot) * 100) / 100 : parsedT1
    } else if (entry) {
      t1 = Math.round(entry * 0.5 * 100) / 100
    }
    // Strict invariant: T1 of credit spread is 50% decay level, must be <= entry!
    if (entry && t1 && t1 > entry) {
      t1 = Math.round(entry * 0.5 * 100) / 100
    }
  } else if (useOptionScaleGuards) {
    if (optPlan?.t1_premium && parseCleanNumber(optPlan.t1_premium) > 0) {
      t1 = parseCleanNumber(optPlan.t1_premium)
    } else if (plan.target_1 && parseCleanNumber(plan.target_1) > 0 && !isSpotScale(parseCleanNumber(plan.target_1))) {
      t1 = parseCleanNumber(plan.target_1)
    } else if (plan.option_target_1 || plan.option_target) {
      t1 = parseCleanNumber(plan.option_target_1 || plan.option_target)
    } else if (alert.option_target_1 || alert.option_target) {
      t1 = parseCleanNumber(alert.option_target_1 || alert.option_target)
    } else if (alert.t1 && parseCleanNumber(alert.t1) > 0 && !isSpotScale(parseCleanNumber(alert.t1))) {
      t1 = parseCleanNumber(alert.t1)
    } else if (optPlan?.target_1 && parseCleanNumber(optPlan.target_1) > 0 && !isSpotScale(parseCleanNumber(optPlan.target_1))) {
      t1 = parseCleanNumber(optPlan.target_1)
    } else if (alert.target_1 && parseCleanNumber(alert.target_1) > 0 && !isSpotScale(parseCleanNumber(alert.target_1))) {
      t1 = parseCleanNumber(alert.target_1)
    } else if (alert.target_level && parseCleanNumber(alert.target_level) > 0 && !isSpotScale(parseCleanNumber(alert.target_level))) {
      t1 = parseCleanNumber(alert.target_level)
    }
  } else {
    if (tradePlan.target_1) {
      t1 = parseCleanNumber(tradePlan.target_1)
    } else if (plan.target_1) {
      t1 = parseCleanNumber(plan.target_1)
    } else if (plan.spot_target_1 || plan.spot_target) {
      t1 = parseCleanNumber(plan.spot_target_1 || plan.spot_target)
    } else if (alert.t1) {
      t1 = parseCleanNumber(alert.t1)
    } else if (alert.target_1) {
      t1 = parseCleanNumber(alert.target_1)
    } else if (alert.target_level) {
      t1 = parseCleanNumber(alert.target_level)
    }
  }

  // Graceful text fallback for T1
  if (!t1 || isNaN(t1) || t1 <= 0) {
    const t1Match = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:T1(?:\s*\([^)]+\))?|Target 1)\s*₹?([0-9,.]+)/i)
    if (t1Match) {
      const v = parseCleanNumber(t1Match[1])
      if (v && v > 0 && (!useOptionScaleGuards || (!isSpotScale(v) && (!entry || v <= entry * 4.0)))) {
        t1 = v
      }
    }
  }

  const act = String(tradePlan.action || alert?.actionable_plan?.action || '').toUpperCase()
  let isOptionSell = typeof options?.isOptionSell === 'boolean'
    ? options.isOptionSell
    : (isNeutralSpread || (useOptionScaleGuards && (
        act === 'WRITE' ||
        alert.alert_type === 'OPTION_WRITE' ||
        (act === 'SELL' && !act.includes('BUY') && !(optType && act.includes(optType))) ||
        (sl && entry && t1 && sl > entry && t1 < entry)
      )))
  if (typeof options?.isOptionSell !== 'boolean' && useOptionScaleGuards && !isNeutralSpread && sl && entry && t1 && sl < entry && t1 > entry) {
    isOptionSell = false
  }

  if (!t1 || isNaN(t1) || t1 <= 0) {
    if (!useOptionScaleGuards) {
      if (tradePlan.target_1) t1 = parseCleanNumber(tradePlan.target_1)
      else if (plan.target_1) t1 = parseCleanNumber(plan.target_1)
      else if (alert.t1) t1 = parseCleanNumber(alert.t1)
      else if (alert.target_1) t1 = parseCleanNumber(alert.target_1)
      else if (alert.metrics?.target_1) t1 = parseCleanNumber(alert.metrics.target_1)
      else if (alert.target_level) t1 = parseCleanNumber(alert.target_level)
      else if (entry) {
        t1 = isBull ? entry * 1.03 : entry * 0.97
      }
    } else if (entry) {
      // Universal Options Symmetry: Synthesize pure option target from option risk
      const optRisk = (sl && Math.abs(entry - sl) > 0) ? Math.abs(entry - sl) : (entry * 0.25)
      t1 = isOptionSell
        ? Math.max(0.05, Math.round((entry - optRisk * 1.5) * 100) / 100)
        : Math.round((entry + optRisk * 2.0) * 100) / 100
    }
  }

  let t2 = null
  let isUpwardPayoff = isNeutralSpread ? false : (optType ? !isOptionSell : isBull)
  if (sl && entry && t1) {
    if (sl < entry && t1 > entry) {
      isUpwardPayoff = true
    } else if (sl > entry && t1 < entry) {
      isUpwardPayoff = false
    }
  }

  if (isNeutralSpread) {
    if (plan.target_2 && parseCleanNumber(plan.target_2) > 0) {
      t2 = parseCleanNumber(plan.target_2)
    } else if (entry) {
      t2 = Math.round(entry * 0.2 * 100) / 100
    }
    // Strict invariant: T2 of credit spread is 80% decay level, must be <= entry!
    if (entry && t2 && t2 > entry) {
      t2 = Math.round(entry * 0.2 * 100) / 100
    }
  } else if (useOptionScaleGuards) {
    if (optPlan?.t2_premium && parseCleanNumber(optPlan.t2_premium) > 0) {
      t2 = parseCleanNumber(optPlan.t2_premium)
    } else if (plan.target_2 && parseCleanNumber(plan.target_2) > 0 && !isSpotScale(parseCleanNumber(plan.target_2))) {
      t2 = parseCleanNumber(plan.target_2)
    } else if (plan.option_target_2 && parseCleanNumber(plan.option_target_2) > 0) {
      t2 = parseCleanNumber(plan.option_target_2)
    } else if (alert.option_target_2 && parseCleanNumber(alert.option_target_2) > 0) {
      t2 = parseCleanNumber(alert.option_target_2)
    } else if (optPlan?.target_2 && parseCleanNumber(optPlan.target_2) > 0 && !isSpotScale(parseCleanNumber(optPlan.target_2))) {
      t2 = parseCleanNumber(optPlan.target_2)
    } else if (alert.target_2 && parseCleanNumber(alert.target_2) > 0 && !isSpotScale(parseCleanNumber(alert.target_2))) {
      t2 = parseCleanNumber(alert.target_2)
    }
  } else if (tradePlan.target_2) {
    t2 = parseCleanNumber(tradePlan.target_2)
  } else if (plan.target_2) {
    t2 = parseCleanNumber(plan.target_2)
  } else if (plan.spot_target_2) {
    t2 = parseCleanNumber(plan.spot_target_2)
  } else if (alert.target_2) {
    t2 = parseCleanNumber(alert.target_2)
  } else if (alert.t2) {
    t2 = parseCleanNumber(alert.t2)
  } else if (alert.metrics?.target_2) {
    t2 = parseCleanNumber(alert.metrics.target_2)
  }

  if (!t2 || isNaN(t2) || t2 <= 0) {
    const t2Match = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:T2(?:\s*\([^)]+\))?|Target 2)\s*₹?([0-9,.]+)/i)
    if (t2Match) {
      const v = parseCleanNumber(t2Match[1])
      if (v && v > 0 && (!useOptionScaleGuards || (!isSpotScale(v) && (!entry || v <= entry * 6.0)))) {
        t2 = v
      }
    }
  }

  if ((!t2 || isNaN(t2) || t2 <= 0) && entry) {
    if (useOptionScaleGuards) {
      const optRisk = (sl && Math.abs(entry - sl) > 0) ? Math.abs(entry - sl) : (entry * 0.25)
      t2 = isOptionSell
        ? Math.max(0.05, Math.round((entry - optRisk * 2.5) * 100) / 100)
        : Math.round((entry + optRisk * 3.5) * 100) / 100
    } else if (t1) {
      const spread1 = Math.abs(t1 - entry)
      t2 = isUpwardPayoff ? t1 + spread1 * 0.6 : t1 - spread1 * 0.6
    }
  }

  let t3 = null
  if (isNeutralSpread) {
    t3 = plan.target_3 != null ? parseCleanNumber(plan.target_3) : 0
  } else if (useOptionScaleGuards) {
    if (optPlan?.t3_premium && parseCleanNumber(optPlan.t3_premium) > 0) {
      t3 = parseCleanNumber(optPlan.t3_premium)
    } else if (plan.target_3 && parseCleanNumber(plan.target_3) > 0 && !isSpotScale(parseCleanNumber(plan.target_3))) {
      t3 = parseCleanNumber(plan.target_3)
    } else if (plan.option_target_3 && parseCleanNumber(plan.option_target_3) > 0) {
      t3 = parseCleanNumber(plan.option_target_3)
    } else if (alert.option_target_3 && parseCleanNumber(alert.option_target_3) > 0) {
      t3 = parseCleanNumber(alert.option_target_3)
    } else if (optPlan?.target_3 && parseCleanNumber(optPlan.target_3) > 0 && !isSpotScale(parseCleanNumber(optPlan.target_3))) {
      t3 = parseCleanNumber(optPlan.target_3)
    } else if (alert.target_3 && parseCleanNumber(alert.target_3) > 0 && !isSpotScale(parseCleanNumber(alert.target_3))) {
      t3 = parseCleanNumber(alert.target_3)
    }
  } else if (tradePlan.target_3 && Number(tradePlan.target_3) > 0) {
    t3 = parseCleanNumber(tradePlan.target_3)
  } else if (plan.target_3) {
    t3 = parseCleanNumber(plan.target_3)
  } else if (plan.spot_target_3 || plan.runner_target || plan.target_runner || tradePlan.target_runner) {
    t3 = parseCleanNumber(plan.spot_target_3 || plan.runner_target || plan.target_runner || tradePlan.target_runner)
  } else if (alert.t3) {
    t3 = parseCleanNumber(alert.t3)
  } else if (alert.target_3) {
    t3 = parseCleanNumber(alert.target_3)
  } else if (alert.metrics?.target_3) {
    t3 = parseCleanNumber(alert.metrics.target_3)
  }

  if (!isNeutralSpread && (!t3 || isNaN(t3) || t3 <= 0)) {
    const t3Match = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:Runner|T3(?:\s*\([^)]+\))?|Target 3)\s*₹?([0-9,.]+)/i)
    if (t3Match) {
      const v = parseCleanNumber(t3Match[1])
      if (v && v > 0 && (!useOptionScaleGuards || (!isSpotScale(v) && (!entry || v <= entry * 10.0)))) {
        t3 = v
      }
    }
  }

  if (!isNeutralSpread && (!t3 || isNaN(t3) || t3 <= 0) && entry) {
    if (useOptionScaleGuards) {
      const optRisk = (sl && Math.abs(entry - sl) > 0) ? Math.abs(entry - sl) : (entry * 0.25)
      t3 = isOptionSell
        ? Math.max(0.05, Math.round((entry - optRisk * 3.5) * 100) / 100)
        : Math.round((entry + optRisk * 5.0) * 100) / 100
    } else if (t2) {
      const spread2 = Math.abs(t2 - entry)
      t3 = isUpwardPayoff ? t2 + spread2 * 0.8 : t2 - spread2 * 0.8
    }
  }

  // Directional Debit Spread Payoff Bounds (e.g. BULL_CALL_SPREAD / BEAR_PUT_SPREAD):
  // Targets cannot exceed strike width (K2 - K1), and SL defaults to 50% of net debit when only spot SL exists.
  let spreadWidth = null
  if (isPureDebitSpread && spreadObj && Array.isArray(spreadObj.legs) && spreadObj.legs.length >= 2) {
    const s0 = parseCleanNumber(spreadObj.legs[0]?.strike)
    const s1 = parseCleanNumber(spreadObj.legs[1]?.strike)
    if (s0 && s1 && s0 !== s1) {
      spreadWidth = Math.abs(s1 - s0)
    }
  }
  if (isPureDebitSpread && entry && entry > 0) {
    const hasExplicitSpreadSl = Boolean(
      optPlan?.sl_premium ||
      (plan.stop_loss && !isSpotScale(parseCleanNumber(plan.stop_loss))) ||
      (alert.option_stop_loss && parseCleanNumber(alert.option_stop_loss) > 0)
    )
    if (!hasExplicitSpreadSl) {
      sl = Math.max(1, Math.round(entry * 0.5 * 100) / 100)
    }
    const hasExplicitSpreadT1 = Boolean(
      optPlan?.t1_premium ||
      (plan.target_1 && !isSpotScale(parseCleanNumber(plan.target_1)))
    )
    if (spreadWidth && spreadWidth > entry && !hasExplicitSpreadT1) {
      const maxGain = spreadWidth - entry
      t1 = Math.round((entry + maxGain * 0.50) * 100) / 100
      t2 = Math.round((entry + maxGain * 0.75) * 100) / 100
      t3 = Math.round(spreadWidth * 100) / 100
    }
  }

  // Institutional Directional Integrity Enforcement:
  const isTrailed = Boolean(
    alert.trailing_stop ||
    plan.trailing_stop ||
    tradePlan.trailing_stop_loss ||
    alert.metrics?.trailing_stop ||
    ['T1_ACHIEVED', 'T2_ACHIEVED', 'TARGET_ACHIEVED', 'RUNNER_ACTIVE', 'T1_HIT', 'T2_HIT', 'T3_HIT', 'BREAKEVEN_HIT'].includes(alert.target_status) ||
    ['T1_HIT', 'T2_HIT', 'T3_HIT', 'BREAKEVEN_HIT'].includes(alert.stage) ||
    alert.metrics?.free_roll_locked ||
    (alert.headline && (alert.headline.includes('TRAIL STOP-LOSS') || alert.headline.includes('LOCKING')))
  )

  // Invariant 14.1 Universal Scale Separation Guarantee (MUST run BEFORE directional clamp!):
  // Genuine option targets must never be contaminated with spot equity prices or exceed 4.0x entry.
  if (useOptionScaleGuards && entry && entry > 0 && !isNeutralSpread) {
    const optRisk = (sl && Math.abs(entry - sl) > 0) ? Math.abs(entry - sl) : (entry * 0.25)
    if (t1 && (isSpotScale(t1) || t1 > entry * 4.0 || (entry < 200 && t1 > 800))) {
      t1 = isUpwardPayoff ? Math.round((entry + optRisk * 2.0) * 100) / 100 : Math.max(0.05, Math.round((entry - optRisk * 1.5) * 100) / 100)
    }
    if (t2 && (isSpotScale(t2) || t2 > entry * 6.0 || (entry < 200 && t2 > 1200))) {
      t2 = isUpwardPayoff ? Math.round((entry + optRisk * 3.5) * 100) / 100 : Math.max(0.05, Math.round((entry - optRisk * 2.5) * 100) / 100)
    }
    if (t3 && (isSpotScale(t3) || t3 > entry * 8.0 || (entry < 200 && t3 > 1600))) {
      t3 = isUpwardPayoff ? Math.round((entry + optRisk * 5.0) * 100) / 100 : Math.max(0.05, Math.round((entry - optRisk * 3.5) * 100) / 100)
    }
  }

  if (entry && !isNeutralSpread) {
    if (isUpwardPayoff) {
      if (sl && sl >= entry && !isTrailed) {
        sl = Math.round((entry - Math.max(0.5, Math.abs(sl - entry))) * 100) / 100
      }
      if (t1 && t1 <= entry) {
        t1 = Math.round((entry + Math.max(0.5, Math.abs(t1 - entry))) * 100) / 100
      }
    } else {
      if (sl && sl <= entry && !isTrailed) {
        sl = Math.round((entry + Math.max(0.5, Math.abs(entry - sl))) * 100) / 100
      }
      if (t1 && t1 >= entry) {
        t1 = Math.round((entry - Math.max(0.5, Math.abs(entry - t1))) * 100) / 100
      }
    }
  }

  if (t1 && t2 && entry && !isNeutralSpread) {
    if (isUpwardPayoff) {
      if (t2 <= t1) t2 = t1 + Math.abs(t1 - entry) * 0.5
      if (t3 !== null && t3 <= t2) t3 = t2 + Math.abs(t2 - t1) * 0.8
    } else {
      if (t2 >= t1) t2 = t1 - Math.abs(entry - t1) * 0.5
      if (t3 !== null && t3 >= t2) t3 = t2 - Math.abs(t1 - t2) * 0.8
    }
  }

  const hasValidBase = entry && sl && entry > 0
  const sl_pts = hasValidBase ? Math.abs(entry - sl) : null
  const sl_pct = hasValidBase ? ((sl_pts / entry) * 100).toFixed(1) : null

  const t1_pts = entry && t1 ? Math.abs(t1 - entry) : null
  const t1_pct = entry && t1 && entry > 0 ? ((t1_pts / entry) * 100).toFixed(1) : null
  const t1_rr = t1_pts !== null && sl_pts && sl_pts > 0 ? (t1_pts / sl_pts).toFixed(1) : null

  const t2_pts = entry && t2 ? Math.abs(t2 - entry) : null
  const t2_pct = entry && t2 && entry > 0 ? ((t2_pts / entry) * 100).toFixed(1) : null
  const t2_rr = t2_pts !== null && sl_pts && sl_pts > 0 ? (t2_pts / sl_pts).toFixed(1) : null

  const t3_pts = entry && t3 ? Math.abs(t3 - entry) : null
  const t3_pct = entry && t3 && entry > 0 ? ((t3_pts / entry) * 100).toFixed(1) : null
  const t3_rr = t3_pts !== null && sl_pts && sl_pts > 0 ? (t3_pts / sl_pts).toFixed(1) : null

  let rawNoChase = null
  if (optPlan?.no_chase_boundary != null) {
    rawNoChase = parseCleanNumber(optPlan.no_chase_boundary)
  } else if (tradePlan.no_chase_boundary != null) {
    rawNoChase = parseCleanNumber(tradePlan.no_chase_boundary)
  } else if (plan.no_chase_boundary != null) {
    rawNoChase = parseCleanNumber(plan.no_chase_boundary)
  } else if (alert.no_chase_boundary != null) {
    rawNoChase = parseCleanNumber(alert.no_chase_boundary)
  }
  if (rawNoChase !== null && (isNaN(rawNoChase) || rawNoChase <= 0)) {
    rawNoChase = null
  }

  let spot_no_chase_boundary = alert.metrics?.spot_no_chase_boundary || alert.actionable_plan?.spot_no_chase_boundary || null
  if (typeof spot_no_chase_boundary === 'string') {
    spot_no_chase_boundary = Number(spot_no_chase_boundary.replace(/[^0-9.-]/g, ''))
  }
  if (spot_no_chase_boundary !== null && (isNaN(spot_no_chase_boundary) || spot_no_chase_boundary <= 0)) {
    spot_no_chase_boundary = null
  }

  let no_chase_boundary = null
  if (useOptionScaleGuards && !isNeutralSpread) {
    const isSpotDenominated = Boolean(
      rawNoChase && entry && (
        rawNoChase > entry * 1.35 ||
        (spotNum && Math.abs(rawNoChase - spotNum) / spotNum < 0.25)
      )
    )

    if (isSpotDenominated) {
      if (!spot_no_chase_boundary) {
        spot_no_chase_boundary = rawNoChase
      }
      if (optPlan?.no_chase_boundary && Number(optPlan.no_chase_boundary) <= entry * 1.35) {
        no_chase_boundary = Number(optPlan.no_chase_boundary)
      } else if (entry) {
        no_chase_boundary = isUpwardPayoff ? Math.round(entry * 1.05 * 10) / 10 : Math.round(entry * 0.95 * 10) / 10
      }
    } else if (rawNoChase && rawNoChase > 0) {
      no_chase_boundary = rawNoChase
    } else if (entry) {
      no_chase_boundary = isUpwardPayoff ? Math.round(entry * 1.05 * 10) / 10 : Math.round(entry * 0.95 * 10) / 10
    }
  } else {
    no_chase_boundary = (rawNoChase && rawNoChase > 0) ? rawNoChase : (entry ? (isUpwardPayoff ? entry * 1.02 : entry * 0.98) : null)
  }

  if (no_chase_boundary && entry && !isNeutralSpread) {
    if (isUpwardPayoff && no_chase_boundary <= entry) {
      no_chase_boundary = Math.round((entry + Math.abs(no_chase_boundary - entry)) * 10) / 10
    } else if (!isUpwardPayoff && no_chase_boundary >= entry) {
      no_chase_boundary = Math.round((entry - Math.abs(entry - no_chase_boundary)) * 10) / 10
    }
  }

  return {
    entry,
    sl,
    t1,
    t2,
    t3,
    sl_pts,
    sl_pct,
    t1_pts,
    t1_pct,
    t1_rr,
    t2_pts,
    t2_pct,
    t2_rr,
    t3_pts,
    t3_pct,
    t3_rr,
    isUpwardPayoff,
    isOptionSell,
    isNeutralSpread,
    isDirectionalSpread,
    isPureDebitSpread,
    spreadWidth,
    optPlanRef: optPlan || null,
    net_risk_reward: plan.net_risk_reward || alert.metrics?.net_risk_reward || optPlan?.net_option_rr || null,
    max_loss: plan.max_loss_capped ?? plan.max_loss_rupees ?? plan.max_loss_per_lot ?? alert.metrics?.max_loss_rupees ?? optPlan?.max_loss_per_lot ?? null,
    friction_pts: plan.friction_pts || alert.metrics?.friction_pts || optPlan?.friction_pts || null,
    no_chase_boundary,
    spot_no_chase_boundary,
    entry_range: alert.entry_range || alert.optimal_entry_range || tradePlan.optimal_entry_range || plan.optimal_entry_range || plan.entry_range || null,
    anchored_levels: alert.anchored_levels || tradePlan.anchored_levels || null,
    time_horizon: alert.time_horizon || null,
    order_flow_signals: alert.order_flow_signals || null,
  }
}
