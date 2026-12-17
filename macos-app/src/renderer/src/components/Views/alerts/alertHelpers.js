/**
 * Alert constants, categorization helpers, and mathematical execution calculators (barrel SSOT).
 */

export { INDEX_LOT_SIZES, getCanonicalLotSize } from '../../../data/fnoMetadata'
export {
  extractQuotes,
  TYPE_STYLE,
  isTestOrSimAlert,
  resolveAlertProvenance,
  parseAlertTimestampMs,
  formatAlertTriggerTime,
  AUTO_TYPE_STYLE,
  getAlertStyle,
  convictionEmoji,
  getStaleness,
  playTerminalChime,
} from './alertStyles'
export {
  MCX_COMMODITY_SYMBOLS,
  CDS_CURRENCY_SYMBOLS,
  CRYPTO_SYMBOLS,
  NSE_INDEX_SYMBOLS,
  classifyAlertSegment,
  classifyExecutionVehicle,
  CANONICAL_VEHICLES,
  formatExpiryDetails,
  computeNextExpiryOpportunity,
  resolveSpreadClassification,
} from './alertSegments'
export { computeExecutionLevels } from './alertExecutionLevels'
export {
  NSE_TRADING_HOLIDAYS,
  getTradingDaysBetween,
  isAlertActive,
  resolveHorizonAndETA,
} from './alertHorizon'
export { resolveAlertLifecycle } from './alertLifecycle'
