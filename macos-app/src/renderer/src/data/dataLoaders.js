/**
 * dataLoaders.js — Cached dynamic loaders for heavyweight static dictionaries.
 *
 * Keeps `universeData.js` (~98 KB) and `metricEncyclopedia.js` (~45 KB) out of
 * the eager `index-*.js` entry chunk while providing safe synchronous defaults
 * so no caller throws before the chunk resolves.
 */

let _universeModule = null
let _universePromise = null

let _encyclopedia = null
let _encyclopediaPromise = null

const MCX_SYMBOLS = new Set([
  'GOLD', 'GOLDM', 'GOLDPETAL',
  'SILVER', 'SILVERM', 'SILVERMIC',
  'CRUDEOIL', 'CRUDEOILM', 'CRUDE', 'BRENT',
  'NATURALGAS', 'NATGASMINI', 'NATGAS',
  'COPPER', 'ZINC', 'ALUMINIUM', 'ALUMINUM', 'LEAD', 'COTTON',
])
const CDS_SYMBOLS = new Set(['USDINR', 'EURINR', 'GBPINR', 'JPYINR'])
const BSE_SYMBOLS = new Set(['SENSEX', 'BANKEX'])
const CRYPTO_SYMBOLS = new Set(['BTC', 'BITCOIN', 'BTCUSD', 'BTC-USD', 'BTCINR', 'ETH', 'ETHEREUM', 'SOL'])

/**
 * Return the cached `universeData` module if already loaded, else null.
 */
export function getCachedUniverseData() {
  return _universeModule
}

/**
 * Dynamically load and cache `universeData.js`.
 */
export function loadUniverseData() {
  if (_universeModule) return Promise.resolve(_universeModule)
  if (!_universePromise) {
    _universePromise = import('./universeData')
      .then((mod) => {
        _universeModule = mod
        return mod
      })
      .catch((err) => {
        _universePromise = null
        throw err
      })
  }
  return _universePromise
}

/**
 * Zero-dependency synchronous exchange resolver used before `universeData` loads.
 * Delegates to the full taxonomy when `universeData` is already cached.
 */
export function resolveExchangeFast(symbol) {
  if (!symbol) return 'NSE'
  if (_universeModule?.getSymbolExchange) {
    return _universeModule.getSymbolExchange(symbol)
  }
  const clean = String(symbol).toUpperCase().trim()
  if (clean.startsWith('MCX:')) return 'MCX'
  if (clean.startsWith('CDS:') || clean.startsWith('FX:') || clean.startsWith('FOREX:')) return 'CDS'
  if (clean.startsWith('BSE:')) return 'BSE'
  if (clean.startsWith('CRYPTO:') || clean.startsWith('BINANCE:')) return 'CRYPTO'
  if (clean.startsWith('NSE:')) return 'NSE'
  if (MCX_SYMBOLS.has(clean)) return 'MCX'
  if (CDS_SYMBOLS.has(clean)) return 'CDS'
  if (BSE_SYMBOLS.has(clean)) return 'BSE'
  if (CRYPTO_SYMBOLS.has(clean)) return 'CRYPTO'
  return 'NSE'
}

/**
 * Safe synchronous wrapper around `universeData.resolveInstrument`.
 * Returns null if the universe chunk has not been loaded yet.
 */
export function getCachedInstrument(rawSymbol, rawExchange = null) {
  if (_universeModule?.resolveInstrument) {
    return _universeModule.resolveInstrument(rawSymbol, rawExchange)
  }
  return null
}

/**
 * Return the cached `METRIC_ENCYCLOPEDIA` dictionary if loaded, else null.
 */
export function getCachedMetricEncyclopedia() {
  return _encyclopedia
}

/**
 * Dynamically load and cache `metricEncyclopedia.js`.
 */
export function loadMetricEncyclopedia() {
  if (_encyclopedia) return Promise.resolve(_encyclopedia)
  if (!_encyclopediaPromise) {
    _encyclopediaPromise = import('./metricEncyclopedia')
      .then((mod) => {
        _encyclopedia = mod.METRIC_ENCYCLOPEDIA || {}
        return _encyclopedia
      })
      .catch((err) => {
        _encyclopediaPromise = null
        throw err
      })
  }
  return _encyclopediaPromise
}
