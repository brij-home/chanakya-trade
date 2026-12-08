/**
 * Alert constants, categorization helpers, and mathematical execution calculators.
 */

export function extractQuotes(res) {
  const d = res?.data ?? res ?? {}
  if (d && typeof d === 'object' && d.quotes && typeof d.quotes === 'object' && !d.quotes.ltp) {
    return d.quotes
  }
  const out = {}
  for (const [k, v] of Object.entries(d)) {
    if (v && typeof v === 'object' && v.ltp !== undefined) out[k] = v
  }
  return Object.keys(out).length > 0 ? out : d
}

export const TYPE_STYLE = {
  PRICE: { icon: '💰', color: 'var(--color-gold)' },
  TECHNICAL: { icon: '📊', color: 'var(--color-violet)' },
  CONDITIONAL: { icon: '⚡', color: 'var(--color-cyan)' },
}

/**
 * Institutional filter to determine if an alert is synthetic, test, simulated, or off-market demo.
 * Ensures simulated alerts never contaminate live market views and can be cleanly eradicated.
 */
export function isTestOrSimAlert(item) {
  if (!item) return false
  const sym = String(item.symbol || '').toUpperCase()
  const contract = String(item.contract_symbol || item.contract || '').toUpperCase()
  const id = String(item.id || item.alert_id || '').toLowerCase()
  const headline = String(item.headline || '').toUpperCase()
  const summary = String(item.summary || '').toUpperCase()
  const env = String(item.environment || '').toUpperCase()
  const isTestFlag = item.is_test === true || item.isTest === true || item.metrics?.is_test === true

  // 1. Explicit test flags or non-live test environments
  if (isTestFlag || env === 'TEST' || env === 'SIMULATE' || env === 'DEMO') return true
  if (id.startsWith('test-') || id.startsWith('sim-') || id.startsWith('mock-') || id.startsWith('synthetic-') || id.includes('-test-')) return true

  // 2. Headline / summary containing test indicators (including word boundaries)
  if (/\btest\b/i.test(headline) || /\bsimulat/i.test(headline) || /\bmock\b/i.test(headline) || headline.includes('[TEST]') || headline.includes('🧪')) return true
  if (/\btest\b/i.test(summary) || /\bsimulat/i.test(summary) || /\bmock\b/i.test(summary) || summary.includes('TEST ALERT') || summary.includes('TEST MODE')) return true

  return false
}

/**
 * Institutional Provenance Resolver.
 * Maps alert state strictly to verified execution environment:
 * 🧪 TEST: Mock, unit test, simulation
 * 🌙 OFF-MARKET / EOD: Post-market or weekend EOD scanner
 * 🟢 REAL / LIVE: Live verified broker stream during active trading session
 */
export function resolveAlertProvenance(alert) {
  if (!alert) {
    return {
      label: '🟢 REAL / LIVE',
      cls: 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-500/20 dark:text-emerald-300 dark:border-emerald-500/40',
      isTest: false,
      isLive: true,
      isOffMarket: false,
    }
  }

  if (isTestOrSimAlert(alert)) {
    return {
      label: '🧪 TEST',
      cls: 'bg-purple-100 text-purple-800 border-purple-300 dark:bg-purple-500/20 dark:text-purple-300 dark:border-purple-500/40',
      isTest: true,
      isLive: false,
      isOffMarket: false,
    }
  }

  const env = String(alert.environment || '').toUpperCase()
  const mkt = String(alert.market_status || alert.actionable_plan?.market_status?.status || '').toUpperCase()
  const isOffMarket = env === 'EOD_SCAN' || env === 'OFF-MARKET' || (env !== 'LIVE' && mkt === 'SESSION_CLOSED')

  if (isOffMarket) {
    return {
      label: '🌙 OFF-MARKET / EOD',
      cls: 'bg-sky-100 text-sky-800 border-sky-300 dark:bg-sky-500/20 dark:text-sky-300 dark:border-sky-500/30',
      isTest: false,
      isLive: false,
      isOffMarket: true,
    }
  }

  return {
    label: '🟢 REAL / LIVE',
    cls: 'bg-emerald-100 text-emerald-800 border-emerald-300 dark:bg-emerald-500/20 dark:text-emerald-300 dark:border-emerald-500/40',
    isTest: false,
    isLive: true,
    isOffMarket: false,
  }
}

/**
 * Canonical Single Source of Truth (SSOT) IST-aware timestamp parser.
 * Parses 'YYYY-MM-DD HH:MM:SS IST', naive IST strings, and ISO timestamps into epoch ms.
 */
export function parseAlertTimestampMs(triggerTimeStr) {
  if (!triggerTimeStr) return null
  try {
    const raw = String(triggerTimeStr).trim()
    let date = null

    if (/IST$/i.test(raw)) {
      const clean = raw.replace(/\s*IST$/i, '').trim()
      const m = clean.match(/^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?/)
      if (m) {
        const [, y, mo, d, hh, mm, ss] = m
        const utcMs = Date.UTC(Number(y), Number(mo) - 1, Number(d), Number(hh) - 5, Number(mm) - 30, Number(ss || 0))
        date = new Date(utcMs)
      } else {
        date = new Date(clean)
      }
    } else if (raw.includes('Z') || raw.includes('+') || (raw.includes('-') && raw.indexOf('-', 8) > 0)) {
      date = new Date(raw)
    } else {
      const m = raw.match(/^(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?/)
      if (m) {
        const [, y, mo, d, hh, mm, ss] = m
        const utcMs = Date.UTC(Number(y), Number(mo) - 1, Number(d), Number(hh) - 5, Number(mm) - 30, Number(ss || 0))
        date = new Date(utcMs)
      } else {
        date = new Date(raw)
      }
    }

    if (!date || isNaN(date.getTime())) return null
    return date.getTime()
  } catch (_) {
    return null
  }
}

/**
 * Canonical Single Source of Truth (SSOT) Trigger Time Formatter.
 * Accurately converts UTC ISO strings (e.g. 2026-11-03T06:43:16.608Z),
 * naive timestamps, or explicit IST strings into Asia/Kolkata (IST) display
 * without naive regex hour-slicing corruption.
 */
export function formatAlertTriggerTime(triggerTimeStr) {
  if (!triggerTimeStr) return null
  try {
    const raw = String(triggerTimeStr).trim()
    const tsMs = parseAlertTimestampMs(raw)
    const date = tsMs != null ? new Date(tsMs) : null

    if (!date || isNaN(date.getTime())) {
      return { display: raw, full: raw, elapsed: '', timeOnly: raw, isToday: false, raw }
    }

    // Format strictly in Asia/Kolkata (IST)
    const istTimeFormatter = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Kolkata',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false
    })
    const timeStr = istTimeFormatter.format(date)

    const istDateFormatter = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Kolkata',
      day: 'numeric',
      month: 'short',
      year: 'numeric'
    })
    const istDateParts = istDateFormatter.format(date)
    const todayParts = istDateFormatter.format(new Date())
    const isToday = istDateParts === todayParts

    const diffMs = Math.max(0, Date.now() - date.getTime())
    const diffMins = Math.floor(diffMs / 60000)
    let elapsed = ''
    if (diffMins < 1) elapsed = 'just now'
    else if (diffMins < 60) elapsed = `${diffMins}m ago`
    else if (diffMins < 1440) elapsed = `${Math.floor(diffMins / 60)}h ago`
    else elapsed = `${Math.floor(diffMins / 1440)}d ago`

    const display = isToday ? `${timeStr} IST` : `${istDateParts.split(' ').slice(0, 2).join(' ')} ${timeStr} IST`

    return {
      display,
      full: `${istDateParts} ${timeStr} IST`,
      elapsed,
      timeOnly: timeStr,
      isToday,
      raw
    }
  } catch (_) {
    return { display: String(triggerTimeStr), full: String(triggerTimeStr), elapsed: '', timeOnly: String(triggerTimeStr), isToday: false, raw: String(triggerTimeStr) }
  }
}

export const AUTO_TYPE_STYLE = {
  GAMMA_BLAST: {
    icon: '⚡',
    label: 'GAMMA BLAST',
    shortLabel: 'Γ-Blast',
    color: 'var(--color-gold)',
    bg: 'rgba(245, 166, 35, 0.08)',
    border: 'rgba(245, 166, 35, 0.20)',
  },
  SQUEEZE_BREAKOUT: {
    icon: '🎯',
    label: 'SQUEEZE BREAKOUT',
    shortLabel: 'Squeeze',
    color: 'var(--color-emerald)',
    bg: 'rgba(0, 214, 143, 0.08)',
    border: 'rgba(0, 214, 143, 0.20)',
  },
  SQUEEZE_BREAKDOWN: {
    icon: '🔻',
    label: 'SQUEEZE BREAKDOWN',
    shortLabel: 'Squeeze',
    color: 'var(--color-rose)',
    bg: 'rgba(255, 79, 123, 0.08)',
    border: 'rgba(255, 79, 123, 0.20)',
  },
  ORDER_FLOW_DIVERGENCE: {
    icon: '📊',
    label: 'CVD ORDER FLOW',
    shortLabel: 'CVD Flow',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  PATTERN_COILING: {
    icon: '🌀',
    label: 'PATTERN COILING',
    shortLabel: 'Coiling',
    color: 'var(--color-cyan)',
    bg: 'rgba(0, 209, 255, 0.08)',
    border: 'rgba(0, 209, 255, 0.20)',
  },
  CIRCUIT_WARNING: {
    icon: '🔒',
    label: 'CIRCUIT WARNING',
    shortLabel: 'Circuit',
    color: 'var(--color-rose)',
    bg: 'rgba(255, 79, 123, 0.08)',
    border: 'rgba(255, 79, 123, 0.20)',
  },
  SMC_SWEEP: {
    icon: '🌊',
    label: 'SMC LIQUIDITY',
    shortLabel: 'SMC',
    color: 'var(--color-violet)',
    bg: 'rgba(157, 125, 255, 0.08)',
    border: 'rgba(157, 125, 255, 0.20)',
  },
  CONFLUENCE_INFLECTION: {
    icon: '👑',
    label: 'CONFLUENCE INFLECTION',
    shortLabel: 'Confluence',
    color: 'var(--color-sapphire)',
    bg: 'rgba(77, 155, 255, 0.08)',
    border: 'rgba(77, 155, 255, 0.20)',
  },
  PRECURSOR_RADAR: {
    icon: '⚡',
    label: 'PRECURSOR RADAR',
    shortLabel: 'Precursor',
    color: '#f59e0b',
    bg: 'rgba(245, 158, 11, 0.08)',
    border: 'rgba(245, 158, 11, 0.20)',
  },
  PRE_INFLECTION_DRYUP: {
    icon: '🤫',
    label: 'PRE-INFLECTION DRY-UP',
    shortLabel: 'Dry-Up',
    color: '#06b6d4',
    bg: 'rgba(6, 182, 212, 0.08)',
    border: 'rgba(6, 182, 212, 0.20)',
  },
  OPTIONS_MOMENTUM: {
    icon: '🚀',
    label: 'OPTIONS MOMENTUM',
    shortLabel: 'Opt Mom',
    color: 'var(--color-gold)',
    bg: 'rgba(245, 166, 35, 0.08)',
    border: 'rgba(245, 166, 35, 0.20)',
  },
  OPTION_WRITE: {
    icon: '🛡️',
    label: 'OPTION WRITE',
    shortLabel: 'Opt Write',
    color: '#a855f7',
    bg: 'rgba(168, 85, 247, 0.08)',
    border: 'rgba(168, 85, 247, 0.20)',
  },
  ASYMMETRIC_OPPORTUNITY: {
    icon: '🎯',
    label: 'ASYMMETRIC R:R',
    shortLabel: 'Asym',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  TURTLE_SOUP_SHORT: {
    icon: '🐢',
    label: 'TURTLE SOUP SHORT',
    shortLabel: 'Turtle Short',
    color: '#f43f5e',
    bg: 'rgba(244, 63, 94, 0.08)',
    border: 'rgba(244, 63, 94, 0.20)',
  },
  TURTLE_SOUP_PLUS_ONE_LONG: {
    icon: '🐢',
    label: 'TURTLE SOUP LONG',
    shortLabel: 'Turtle Long',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  TURTLE_SOUP_SWEEP: {
    icon: '🐢',
    label: 'TURTLE SOUP SWEEP',
    shortLabel: 'Turtle',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  TURTLE_SOUP_SPRING: {
    icon: '🐢',
    label: 'TURTLE SOUP SPRING',
    shortLabel: 'Turtle Spring',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  TURTLE_SOUP_UPTHRUST: {
    icon: '🐢',
    label: 'TURTLE SOUP UPTHRUST',
    shortLabel: 'Turtle Upthrust',
    color: '#f43f5e',
    bg: 'rgba(244, 63, 94, 0.08)',
    border: 'rgba(244, 63, 94, 0.20)',
  },
  TURTLE_SOUP: {
    icon: '🐢',
    label: 'TURTLE SOUP',
    shortLabel: 'Turtle',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  IRON_CONDOR_PINNING: {
    icon: '🦅',
    label: 'IRON CONDOR PINNING',
    shortLabel: 'Condor',
    color: '#a855f7',
    bg: 'rgba(168, 85, 247, 0.08)',
    border: 'rgba(168, 85, 247, 0.20)',
  },
  DEFINED_RISK_NEUTRAL: {
    icon: '🦅',
    label: 'DEFINED RISK CONDOR',
    shortLabel: 'Condor',
    color: '#a855f7',
    bg: 'rgba(168, 85, 247, 0.08)',
    border: 'rgba(168, 85, 247, 0.20)',
  },
  INDEX_MICRO_SCALP: {
    icon: '⚡',
    label: 'INDEX MICRO SCALP',
    shortLabel: 'Micro Scalp',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  INDEX_CALL_SETUP: {
    icon: '📈',
    label: 'INDEX CALL SETUP',
    shortLabel: 'Index Call',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  INDEX_PUT_SETUP: {
    icon: '📉',
    label: 'INDEX PUT SETUP',
    shortLabel: 'Index Put',
    color: '#f43f5e',
    bg: 'rgba(244, 63, 94, 0.08)',
    border: 'rgba(244, 63, 94, 0.20)',
  },
  ORB_BREAKOUT: {
    icon: '💥',
    label: 'ORB BREAKOUT',
    shortLabel: 'ORB Long',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  ORB_BREAKDOWN: {
    icon: '🔻',
    label: 'ORB BREAKDOWN',
    shortLabel: 'ORB Short',
    color: '#f43f5e',
    bg: 'rgba(244, 63, 94, 0.08)',
    border: 'rgba(244, 63, 94, 0.20)',
  },
  SMC_OB_RETEST: {
    icon: '🏛️',
    label: 'ORDER BLOCK RETEST',
    shortLabel: 'OB Retest',
    color: '#818cf8',
    bg: 'rgba(129, 140, 248, 0.08)',
    border: 'rgba(129, 140, 248, 0.20)',
  },
  SMT_SWEEP: {
    icon: '🧹',
    label: 'SMT SWEEP',
    shortLabel: 'SMT Sweep',
    color: '#a855f7',
    bg: 'rgba(168, 85, 247, 0.08)',
    border: 'rgba(168, 85, 247, 0.20)',
  },
  SMT_DIVERGENCE: {
    icon: '⚡',
    label: 'SMT DIVERGENCE',
    shortLabel: 'SMT Div',
    color: '#06b6d4',
    bg: 'rgba(6, 182, 212, 0.08)',
    border: 'rgba(6, 182, 212, 0.20)',
  },
  PREDATOR_SWEEPS: {
    icon: '🦈',
    label: 'PREDATOR SWEEP',
    shortLabel: 'Predator',
    color: '#f59e0b',
    bg: 'rgba(245, 158, 11, 0.08)',
    border: 'rgba(245, 158, 11, 0.20)',
  },
  PREDATOR_SWEEP: {
    icon: '🦈',
    label: 'PREDATOR SWEEP',
    shortLabel: 'Predator',
    color: '#f59e0b',
    bg: 'rgba(245, 158, 11, 0.08)',
    border: 'rgba(245, 158, 11, 0.20)',
  },
  OPENING_DRIVE: {
    icon: '🏎️',
    label: 'OPENING DRIVE',
    shortLabel: 'Open Drive',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  OPENING_DRIVE_IGNITION: {
    icon: '🏎️',
    label: 'OPENING DRIVE',
    shortLabel: 'Open Drive',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  AFTERNOON_THRUST: {
    icon: '🚀',
    label: 'AFTERNOON THRUST',
    shortLabel: 'PM Thrust',
    color: '#6366f1',
    bg: 'rgba(99, 102, 241, 0.08)',
    border: 'rgba(99, 102, 241, 0.20)',
  },
  PAIRS_ARBITRAGE: {
    icon: '⚖️',
    label: 'PAIRS ARBITRAGE',
    shortLabel: 'Pairs Arb',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  INDEX_CONTAGION: {
    icon: '🌐',
    label: 'INDEX CONTAGION',
    shortLabel: 'Contagion',
    color: '#ec4899',
    bg: 'rgba(236, 72, 153, 0.08)',
    border: 'rgba(236, 72, 153, 0.20)',
  },
  STAGE_1_TO_2_EXPANSION: {
    icon: '📈',
    label: 'STAGE 2 EXPANSION',
    shortLabel: 'Stage 2',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  MULTIBAGGER: {
    icon: '💎',
    label: 'MULTIBAGGER RADAR',
    shortLabel: 'Multibagger',
    color: '#eab308',
    bg: 'rgba(234, 179, 8, 0.08)',
    border: 'rgba(234, 179, 8, 0.20)',
  },
  TREND_DAY_CONTINUATION: {
    icon: '🌊',
    label: 'TREND CONTINUATION',
    shortLabel: 'Trend Cont',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  TREND_DAY_PULLBACK: {
    icon: '🌊',
    label: 'TREND PULLBACK',
    shortLabel: 'Trend PB',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  GAMMA_UNPIN_SQUEEZER: {
    icon: '🧲',
    label: 'GAMMA UNPIN SQUEEZE',
    shortLabel: 'Unpin Squeeze',
    color: '#a855f7',
    bg: 'rgba(168, 85, 247, 0.08)',
    border: 'rgba(168, 85, 247, 0.20)',
  },
  '0DTE_GAMMA_UNPIN_SQUEEZE': {
    icon: '🧲',
    label: 'GAMMA UNPIN SQUEEZE',
    shortLabel: 'Unpin Squeeze',
    color: '#a855f7',
    bg: 'rgba(168, 85, 247, 0.08)',
    border: 'rgba(168, 85, 247, 0.20)',
  },
  SWING_INFLECTION: {
    icon: '🔄',
    label: 'SWING INFLECTION',
    shortLabel: 'Swing Infl',
    color: '#06b6d4',
    bg: 'rgba(6, 182, 212, 0.08)',
    border: 'rgba(6, 182, 212, 0.20)',
  },
  INTRADAY_BREAKOUT_SPARK: {
    icon: '⚡',
    label: 'BREAKOUT SPARK',
    shortLabel: 'Spark',
    color: '#f59e0b',
    bg: 'rgba(245, 158, 11, 0.08)',
    border: 'rgba(245, 158, 11, 0.20)',
  },
  SMC_SPRING_SWEEP: {
    icon: '🌊',
    label: 'SMC SPRING SWEEP',
    shortLabel: 'Spring',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  INITIAL_BALANCE_BREAKOUT: {
    icon: '💥',
    label: 'INITIAL BALANCE BREAKOUT',
    shortLabel: 'IB Breakout',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  INITIAL_BALANCE_SFP: {
    icon: '⚡',
    label: 'INITIAL BALANCE SFP',
    shortLabel: 'IB SFP',
    color: '#f43f5e',
    bg: 'rgba(244, 63, 94, 0.08)',
    border: 'rgba(244, 63, 94, 0.20)',
  },
  ORDER_BOOK_THRUST: {
    icon: '🚀',
    label: 'ORDER BOOK THRUST',
    shortLabel: 'Book Thrust',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  COMMODITY_MOMENTUM: {
    icon: '⛏️',
    label: 'COMMODITY MOMENTUM',
    shortLabel: 'Commodity',
    color: '#f97316',
    bg: 'rgba(249, 115, 22, 0.08)',
    border: 'rgba(249, 115, 22, 0.20)',
  },
  CURRENCY_MOMENTUM: {
    icon: '💱',
    label: 'CURRENCY MOMENTUM',
    shortLabel: 'Currency',
    color: '#06b6d4',
    bg: 'rgba(6, 182, 212, 0.08)',
    border: 'rgba(6, 182, 212, 0.20)',
  },
  MOMENTUM_ACCELERATION: {
    icon: '🚀',
    label: 'MOMENTUM SPARK',
    shortLabel: 'Spark',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  CRYPTO_SQUEEZE: {
    icon: '🪙',
    label: 'CRYPTO SQUEEZE',
    shortLabel: 'Crypto Squeeze',
    color: '#f59e0b',
    bg: 'rgba(245, 158, 11, 0.08)',
    border: 'rgba(245, 158, 11, 0.20)',
  },
  CRYPTO_MOMENTUM: {
    icon: '⚡',
    label: 'CRYPTO ALPHA',
    shortLabel: 'Crypto Alpha',
    color: '#fbbf24',
    bg: 'rgba(251, 191, 36, 0.08)',
    border: 'rgba(251, 191, 36, 0.20)',
  },
  CRYPTO_VOLATILITY: {
    icon: '🌊',
    label: 'DERIBIT SURFACE',
    shortLabel: 'Deribit',
    color: '#818cf8',
    bg: 'rgba(129, 140, 248, 0.08)',
    border: 'rgba(129, 140, 248, 0.20)',
  },
  CRYPTO_CVD_ABSORPTION: {
    icon: '🪙',
    label: 'ORDER FLOW CVD',
    shortLabel: 'CVD Absorb',
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.08)',
    border: 'rgba(56, 189, 248, 0.20)',
  },
  CRYPTO_LIQUIDATION_FLUSH: {
    icon: '⚡',
    label: 'LIQUIDATION FLUSH',
    shortLabel: 'Liq Flush',
    color: '#f43f5e',
    bg: 'rgba(244, 63, 94, 0.08)',
    border: 'rgba(244, 63, 94, 0.20)',
  },
  CRYPTO_BASIS_ARBITRAGE: {
    icon: '🌾',
    label: 'BASIS ARBITRAGE',
    shortLabel: 'Basis Arb',
    color: '#10b981',
    bg: 'rgba(16, 185, 129, 0.08)',
    border: 'rgba(16, 185, 129, 0.20)',
  },
  CRYPTO_VOL_ARBITRAGE: {
    icon: '🎯',
    label: 'VOL ARBITRAGE',
    shortLabel: 'Vol Arb',
    color: '#a855f7',
    bg: 'rgba(168, 85, 247, 0.08)',
    border: 'rgba(168, 85, 247, 0.20)',
  },
}

export function getAlertStyle(alertType) {
  if (AUTO_TYPE_STYLE[alertType]) return AUTO_TYPE_STYLE[alertType]
  return {
    icon: '⚡',
    label: alertType ? String(alertType).replace(/_/g, ' ') : 'ALERT',
    shortLabel: alertType ? String(alertType).split('_').map(w => w.charAt(0) + w.slice(1).toLowerCase()).join('-') : 'Alert',
    color: 'var(--color-sapphire)',
    bg: 'rgba(77, 155, 255, 0.08)',
    border: 'rgba(77, 155, 255, 0.20)',
  }
}

export const INDEX_LOT_SIZES = {
  NIFTY: 65,
  'NIFTY 50': 65,
  BANKNIFTY: 30,
  'NIFTY BANK': 30,
  FINNIFTY: 60,
  'NIFTY FINANCIAL SERVICES': 60,
  MIDCPNIFTY: 120,
  'NIFTY MID SELECT': 120,
  NIFTYNXT50: 25,
  SENSEX: 20,
  BANKEX: 30,
  CRUDEOIL: 100,
  NATURALGAS: 1250,
  GOLD: 100,
  GOLDM: 10,
  SILVER: 30,
  SILVERM: 5,
  COPPER: 2500,
  ZINC: 5000,
  ALUMINIUM: 5000,
  USDINR: 1000,
  EURINR: 1000,
  GBPINR: 1000,
  JPYINR: 1000,
}

export function convictionEmoji(score) {
  const n = Number(score || 0)
  if (n >= 90) return '🔥'
  if (n >= 80) return '💪'
  if (n >= 70) return '👍'
  return '⚠️'
}

export function getStaleness(createdAt) {
  if (!createdAt) return null
  try {
    const clean = createdAt.replace(' IST', '').trim()
    const d = new Date(clean)
    if (isNaN(d.getTime())) return null
    const mins = Math.round((Date.now() - d.getTime()) / 60000)
    if (mins < 90) return null
    const hrs = Math.round(mins / 60)
    return hrs >= 1 ? `${hrs}h old` : `${mins}m old`
  } catch (_) { return null }
}

export function playTerminalChime(stage = 'IGNITED') {
  try {
    const AudioCtx = window.AudioContext || window.webkitAudioContext
    if (!AudioCtx) return
    const ctx = new AudioCtx()
    if (ctx.state === 'suspended') {
      ctx.resume().catch(() => {})
    }
    const now = ctx.currentTime
    const osc = ctx.createOscillator()
    const gain = ctx.createGain()
    osc.connect(gain)
    gain.connect(ctx.destination)

    if (stage === 'IGNITED') {
      osc.type = 'sine'
      osc.frequency.setValueAtTime(880, now)
      osc.frequency.exponentialRampToValueAtTime(1320, now + 0.12)
      gain.gain.setValueAtTime(0.08, now)
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.35)
      osc.start(now)
      osc.stop(now + 0.35)
    } else {
      osc.type = 'sine'
      osc.frequency.setValueAtTime(660, now)
      gain.gain.setValueAtTime(0.05, now)
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.25)
      osc.start(now)
      osc.stop(now + 0.25)
    }
  } catch (_) {}
}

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

  const isSpotSetup = alert.alert_type === 'PRE_INFLECTION_DRYUP' || alert.alert_type === 'ASYMMETRIC_OPPORTUNITY' || alert.alert_type === 'SQUEEZE_BREAKOUT' || alert.alert_type === 'SQUEEZE_BREAKDOWN' || alert.alert_type === 'PATTERN_COILING' || alert.alert_type === 'MOMENTUM_ACCELERATION' || alert.alert_type === 'POCKET_PIVOT' || alert.alert_type === 'PRECURSOR_RADAR' || alert.alert_type === 'SMC_SWEEP' || alert.alert_type === 'CIRCUIT_WARNING' || alert.alert_type === 'COMMODITY_MOMENTUM'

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

export function computeExecutionLevels(alert, isDerivative, spotNum, optLtpNum) {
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

  const resolvedIsDerivative = typeof isDerivative === 'boolean'
    ? isDerivative
    : Boolean(
        alert.is_derivative ||
        optType ||
        rawContract ||
        alert.derivative_type === 'SPREAD' ||
        alert.derivative_type === 'OPTION' ||
        isNeutralSpread ||
        Boolean(alert.hedged_spread) ||
        alert.segment === 'FNO_INDEX' ||
        alert.segment === 'FNO_STOCK' ||
        alert.segment === 'FNO'
      )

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
  const isPureOption = alert.alert_type === 'OPTIONS_MOMENTUM' || alert.alert_type === 'OPTION_WRITE'

  if (isNeutralSpread) {
    const effLot = alert.lot_size || alert.metrics?.lot_size || INDEX_LOT_SIZES[cleanSym] || 1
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
  } else if (resolvedIsDerivative) {
    if (optPlan?.entry_premium && parseCleanNumber(optPlan.entry_premium) > 0) {
      entry = parseCleanNumber(optPlan.entry_premium)
    } else if (isPureDebitSpread && spreadObj) {
      const effLot = alert.lot_size || alert.metrics?.lot_size || INDEX_LOT_SIZES[cleanSym] || 1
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
    const effLot = alert.lot_size || alert.metrics?.lot_size || INDEX_LOT_SIZES[cleanSym] || 1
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
  } else if (resolvedIsDerivative) {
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
      const effLot = alert.lot_size || alert.metrics?.lot_size || INDEX_LOT_SIZES[cleanSym] || 1
      t1 = (parsedT1 > 1000 && effLot > 1) ? Math.round((parsedT1 / effLot) * 100) / 100 : parsedT1
    } else if (entry) {
      t1 = Math.round(entry * 0.5 * 100) / 100
    }
    // Strict invariant: T1 of credit spread is 50% decay level, must be <= entry!
    if (entry && t1 && t1 > entry) {
      t1 = Math.round(entry * 0.5 * 100) / 100
    }
  } else if (resolvedIsDerivative) {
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
      if (v && v > 0 && (!resolvedIsDerivative || (!isSpotScale(v) && (!entry || v <= entry * 4.0)))) {
        t1 = v
      }
    }
  }

  const act = String(tradePlan.action || alert?.actionable_plan?.action || '').toUpperCase()
  let isOptionSell = isNeutralSpread || (resolvedIsDerivative && (
    act === 'WRITE' ||
    alert.alert_type === 'OPTION_WRITE' ||
    (act === 'SELL' && !act.includes('BUY') && !(optType && act.includes(optType))) ||
    (sl && entry && t1 && sl > entry && t1 < entry)
  ))
  if (resolvedIsDerivative && !isNeutralSpread && sl && entry && t1 && sl < entry && t1 > entry) {
    isOptionSell = false
  }

  if (!t1 || isNaN(t1) || t1 <= 0) {
    if (!resolvedIsDerivative) {
      if (tradePlan.target_1) t1 = parseCleanNumber(tradePlan.target_1)
      else if (plan.target_1) t1 = parseCleanNumber(plan.target_1)
      else if (alert.t1) t1 = parseCleanNumber(alert.t1)
      else if (alert.target_1) t1 = parseCleanNumber(alert.target_1)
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
  } else if (resolvedIsDerivative) {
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
  }

  if (!t2 || isNaN(t2) || t2 <= 0) {
    const t2Match = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:T2(?:\s*\([^)]+\))?|Target 2)\s*₹?([0-9,.]+)/i)
    if (t2Match) {
      const v = parseCleanNumber(t2Match[1])
      if (v && v > 0 && (!resolvedIsDerivative || (!isSpotScale(v) && (!entry || v <= entry * 6.0)))) {
        t2 = v
      }
    }
  }

  if ((!t2 || isNaN(t2) || t2 <= 0) && entry) {
    if (resolvedIsDerivative) {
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
  } else if (resolvedIsDerivative) {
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
  }

  if (!isNeutralSpread && (!t3 || isNaN(t3) || t3 <= 0)) {
    const t3Match = `${alert.headline || ''} ${alert.summary || ''}`.match(/(?:Runner|T3(?:\s*\([^)]+\))?|Target 3)\s*₹?([0-9,.]+)/i)
    if (t3Match) {
      const v = parseCleanNumber(t3Match[1])
      if (v && v > 0 && (!resolvedIsDerivative || (!isSpotScale(v) && (!entry || v <= entry * 10.0)))) {
        t3 = v
      }
    }
  }

  if (!isNeutralSpread && (!t3 || isNaN(t3) || t3 <= 0) && entry) {
    if (resolvedIsDerivative) {
      const optRisk = (sl && Math.abs(entry - sl) > 0) ? Math.abs(entry - sl) : (entry * 0.25)
      t3 = isOptionSell
        ? Math.max(0.05, Math.round((entry - optRisk * 3.5) * 100) / 100)
        : Math.round((entry + optRisk * 5.0) * 100) / 100
    } else if (t2) {
      const spread2 = Math.abs(t2 - entry)
      t3 = isBull ? t2 + spread2 * 0.8 : t2 - spread2 * 0.8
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

  // Invariant 14.1 Universal Scale Separation Guarantee:
  // Option targets must never be contaminated with spot equity prices or exceed 4.0x entry
  if (resolvedIsDerivative && entry && entry > 0 && !isNeutralSpread) {
    const optRisk = (sl && Math.abs(entry - sl) > 0) ? Math.abs(entry - sl) : (entry * 0.25)
    if (t1 && (isSpotScale(t1) || t1 > entry * 4.0 || (entry < 200 && t1 > 800))) {
      t1 = isOptionSell ? Math.max(0.05, Math.round((entry - optRisk * 1.5) * 100) / 100) : Math.round((entry + optRisk * 2.0) * 100) / 100
    }
    if (t2 && (isSpotScale(t2) || t2 > entry * 6.0 || (entry < 200 && t2 > 1200))) {
      t2 = isOptionSell ? Math.max(0.05, Math.round((entry - optRisk * 2.5) * 100) / 100) : Math.round((entry + optRisk * 3.5) * 100) / 100
    }
    if (t3 && (isSpotScale(t3) || t3 > entry * 8.0 || (entry < 200 && t3 > 1600))) {
      t3 = isOptionSell ? Math.max(0.05, Math.round((entry - optRisk * 3.5) * 100) / 100) : Math.round((entry + optRisk * 5.0) * 100) / 100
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
  if (isDerivative && !isNeutralSpread) {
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
    no_chase_boundary = (rawNoChase && rawNoChase > 0) ? rawNoChase : (entry ? (isBull ? entry * 1.02 : entry * 0.98) : null)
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

/**
 * Official NSE/BSE Exchange Trading Holidays (2025–2027)
 * Synchronized with market/calendar.py SSOT.
 */
export const NSE_TRADING_HOLIDAYS = new Set([
  // 2025
  '2025-01-26', '2025-02-26', '2025-03-14', '2025-03-31', '2025-04-10', '2025-04-14',
  '2025-04-18', '2025-05-01', '2025-06-07', '2025-07-06', '2025-08-15', '2025-08-27',
  '2025-10-02', '2025-10-22', '2025-11-05', '2025-12-25',
  // 2026
  '2026-01-26', '2026-02-16', '2026-03-04', '2026-03-20', '2026-04-03', '2026-04-14',
  '2026-04-21', '2026-05-01', '2026-05-27', '2026-06-26', '2026-08-15', '2026-09-14',
  '2026-10-02', '2026-10-20', '2026-11-10', '2026-11-24', '2026-12-25',
  // 2027
  '2027-01-26', '2027-03-08', '2027-03-23', '2027-03-26', '2027-04-14', '2027-05-01',
  '2027-08-15', '2027-09-04', '2027-10-02', '2027-10-09', '2027-10-29', '2027-11-14',
  '2027-12-25'
])

/**
 * Computes official market trading days between startDate and endDate (inclusive).
 * Strictly excludes:
 *   - Weekends (Saturday & Sunday)
 *   - Official Indian market holidays (Ganesh Chaturthi, Diwali, Republic Day, etc.)
 */
export function getTradingDaysBetween(startDate, endDate = new Date()) {
  if (!startDate || isNaN(startDate.getTime())) return 0
  const cur = new Date(startDate.getFullYear(), startDate.getMonth(), startDate.getDate())
  const end = new Date(endDate.getFullYear(), endDate.getMonth(), endDate.getDate())
  if (cur > end) return 0
  let count = 0
  while (cur <= end) {
    const day = cur.getDay() // 0 = Sun, 6 = Sat
    if (day !== 0 && day !== 6) {
      const y = cur.getFullYear()
      const m = String(cur.getMonth() + 1).padStart(2, '0')
      const d = String(cur.getDate()).padStart(2, '0')
      const iso = `${y}-${m}-${d}`
      if (!NSE_TRADING_HOLIDAYS.has(iso)) {
        count++
      }
    }
    cur.setDate(cur.getDate() + 1)
  }
  return count
}

/**
 * Institutional active validation check (SSOT):
 * True only if a trade setup is neither archived, invalidated, expired, nor exited (SL, Time Stop, Runner, Target).
 */
export function isAlertActive(a) {
  if (!a) return false
  if (a.is_expired || a.isExpired || a.stage === 'EXPIRED') return false
  if (a.is_invalidated || a.isInvalidated || a.is_archived || a.isArchived) return false
  const stage = String(a.stage || '').toUpperCase()
  const targetStatus = String(a.target_status || a.targetStatus || '').toUpperCase()
  const isTrailingRunner = Boolean(a.should_trail || a.shouldTrail)
  if (
    stage === 'INVALIDATED' ||
    (stage === 'TARGET_ACHIEVED' && !isTrailingRunner) ||
    stage === 'COMPLETED' ||
    stage === 'SL_HIT' ||
    stage === 'TIME_STOP_EXIT' ||
    stage === 'RUNNER_EXIT' ||
    stage === 'PROFIT_SECURED' ||
    stage === 'SESSION_CLOSE_EXIT' ||
    stage === 'SUPERSEDED' ||
    (targetStatus === 'TARGET_ACHIEVED' && !isTrailingRunner) ||
    targetStatus === 'RUNNER_CLOSED' ||
    targetStatus === 'SL_HIT' ||
    targetStatus === 'TIME_STOP_EXIT' ||
    targetStatus === 'SESSION_CLOSE_EXIT' ||
    targetStatus === 'SUPERSEDED'
  ) return false

  // Check Intraday session expiration: strictly for explicit intraday setups!
  const horizon = String(a.time_horizon || a.timeHorizon || '').toUpperCase()
  const isExplicitIntraday = horizon === 'INTRADAY' || (a.alert_type && (a.alert_type.toUpperCase().includes('INTRADAY') || a.alert_type.toUpperCase().includes('ORB') || a.alert_type.toUpperCase().includes('SCALP')))
  const isSwingOrPositional =
    horizon.includes('SWING') ||
    horizon.includes('POSITIONAL') ||
    horizon.includes('LONG') ||
    horizon.includes('MULTIBAGGER') ||
    horizon === 'ROLLING_24H' ||
    (a.alert_type && (
      a.alert_type.toUpperCase().includes('SWING') ||
      a.alert_type.toUpperCase().includes('MULTIBAGGER') ||
      a.alert_type.toUpperCase().includes('STAGE_1_TO_2')
    ))

  if (a.created_at || a.timestamp) {
    try {
      const exch = String(a.exchange || '').toUpperCase()
      const seg = String(a.segment || a.metrics?.segment || '').toUpperCase()
      const isCrypto = exch === 'CRYPTO' || exch === 'BINANCE' || exch === 'DERIBIT' || seg === 'CRYPTO' || String(a.symbol || '').toUpperCase().endsWith('USDT') || horizon === 'ROLLING_24H'

      const clean = String(a.created_at || a.timestamp).replace(' IST', '').trim()
      const createdDate = new Date(clean)
      const now = new Date()
      if (!isNaN(createdDate.getTime())) {
        if (isCrypto || horizon === 'ROLLING_24H') {
          // 24x7 Continuous markets use 24-hour rolling expiry window
          if (now.getTime() - createdDate.getTime() >= 86_400_000) {
            return false
          }
        } else if (isExplicitIntraday && !isSwingOrPositional) {
          if (createdDate.toDateString() !== now.toDateString()) {
            return false
          }
        } else if (a.alert_type === 'GAMMA_BLAST' && createdDate.toDateString() !== now.toDateString()) {
          // Intraday Gamma Blasts expire at the close of trading session
          return false
        } else {
          // Multi-day horizon retention in TRADING DAYS (excluding weekends & holidays)
          const tradingDays = getTradingDaysBetween(createdDate, now)
          if (horizon === 'SWING_SHORT' && tradingDays > 7) {
            return false
          } else if (horizon === 'SWING_MID' && tradingDays > 25) {
            return false
          } else if ((horizon === 'LONG_TERM' || horizon === 'POSITIONAL') && tradingDays > 130) {
            return false
          } else if (horizon === 'MULTIBAGGER' && tradingDays > 520) {
            return false
          } else if (!isSwingOrPositional && tradingDays > 5) {
            return false
          }
        }
      }
    } catch (_) {}
  }

  return a.is_active !== undefined
    ? Boolean(a.is_active)
    : true
}

/**
 * Canonical 5-Tier Horizon & ETA Resolver (SSOT):
 * Maps setups across:
 *   - INTRADAY: ⏱️ Intraday Scalp / Day Trade (Cutoff: Today 15:15 IST / MCX 23:15 IST)
 *   - SWING_SHORT: ⚡ Short-Term Swing (2–5 Sessions)
 *   - SWING_MID: 📈 Mid-Term Swing (1–4 Weeks)
 *   - LONG_TERM / POSITIONAL: 🏛️ Long-Term Positional (1–6 Months)
 *   - MULTIBAGGER: 🚀 Multibagger Alpha (6–24 Months Compounding Runway)
 */
/**
 * Resolve effective-dated intraday square-off label (e.g. '23:15' MCX, '15:30' post-Dec-7 derivatives, '15:15' pre-Dec-7/cash).
 * Honors backend-supplied `session_close_ist` / `market_close_ist` metadata when present.
 */
function _resolveIntradayCutoffStr(alert, exch = 'NSE') {
  if (exch === 'MCX') return '23:15'
  const explicit = alert?.session_close_ist || alert?.market_close_ist
  if (explicit && typeof explicit === 'string') {
    const m = explicit.match(/(\d{2}:\d{2})/)
    if (m) return m[1]
  }
  const istDate = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })
  const isDeriv = exch === 'NFO' || exch === 'BFO' || Boolean(alert?.contract_symbol || alert?.option_type || alert?.strike)
  if (isDeriv && istDate >= '2026-12-07') return '15:30'
  return '15:15'
}

export function resolveHorizonAndETA(alert) {
  if (!alert) {
    const defCutoff = _resolveIntradayCutoffStr(null, 'NSE')
    return {
      key: 'INTRADAY',
      label: 'INTRADAY',
      shortLabel: 'INTRADAY',
      icon: '⏱️',
      etaLabel: defCutoff,
      etaFull: `Today by ${defCutoff} IST`,
      compactBadge: `⏱️ INTRADAY • ${defCutoff}`,
      badgeClasses: 'bg-sky-500/15 text-sky-300 border-sky-500/30',
      etaClasses: 'bg-sky-500/10 text-sky-300 border-sky-500/20',
      tooltip: `Intraday Setup: Square-off by ${defCutoff} IST.`,
    }
  }

  const rawHorizon = String(alert.time_horizon || alert.timeHorizon || '').toUpperCase()
  const rawType = String(alert.alert_type || alert.alertType || '').toUpperCase()
  const exch = String(alert.exchange || 'NSE').toUpperCase()
  const isCrypto =
    exch === 'CRYPTO' ||
    exch === 'BINANCE' ||
    exch === 'DERIBIT' ||
    (alert.segment || '').toUpperCase() === 'CRYPTO' ||
    String(alert.symbol || '').toUpperCase().endsWith('USDT') ||
    String(alert.symbol || '').toUpperCase().endsWith('USDC') ||
    String(alert.symbol || '').toUpperCase().startsWith('CRYPTO:')

  let key = 'INTRADAY'
  if (rawHorizon === 'SCALP' || rawHorizon === 'INTRADAY_SCALP_ONLY' || rawHorizon === 'FAST_SCALP') {
    key = 'SCALP'
  } else if (rawHorizon === 'ROLLING_24H' || (isCrypto && (!rawHorizon || rawHorizon === 'INTRADAY'))) {
    key = 'ROLLING_24H'
  } else if (rawHorizon === 'MULTIBAGGER') {
    key = 'MULTIBAGGER'
  } else if (rawHorizon === 'LONG_TERM' || rawHorizon === 'POSITIONAL') {
    key = 'LONG_TERM'
  } else if (rawHorizon === 'SWING_MID') {
    key = 'SWING_MID'
  } else if (rawHorizon === 'SWING_SHORT' || rawHorizon === 'SWING') {
    key = 'SWING_SHORT'
  } else if (rawHorizon === 'INTRADAY') {
    key = isCrypto ? 'ROLLING_24H' : 'INTRADAY'
  } else if (rawType.includes('MULTIBAGGER')) {
    key = 'MULTIBAGGER'
  } else if (rawType.includes('STAGE_1_TO_2')) {
    const text = String((alert.headline || '') + ' ' + (alert.summary || '') + ' ' + (alert.alert_id || '')).toUpperCase()
    key = text.includes('MULTIBAGGER') ? 'MULTIBAGGER' : 'LONG_TERM'
  } else if (rawType.includes('SQUEEZE') || rawType.includes('RRG') || rawType.includes('PULLBACK')) {
    key = 'SWING_MID'
  } else if (rawType.includes('COILING') || rawType.includes('CIRCUIT') || rawType.includes('VCP')) {
    key = 'SWING_SHORT'
  } else if (rawType.includes('GAMMA') || rawType.includes('SPARK') || rawType.includes('ORB') || rawType.includes('CONTAGION')) {
    key = (alert.headline || '').toUpperCase().includes('SCALP') ? 'SCALP' : 'INTRADAY'
  } else if (rawHorizon) {
    key = rawHorizon
  }

  // Derive ETA
  let etaLabel = alert.eta_label || alert.etaLabel || null
  let etaFull = null

  if (isCrypto && (!etaLabel || etaLabel.includes('15:15') || etaLabel.includes('Today'))) {
    etaLabel = '24h'
    etaFull = '24h Rolling Window'
  } else if (!etaLabel) {
    if (key === 'MULTIBAGGER') {
      etaLabel = '6–24m'
      etaFull = '6–24 Months'
    } else if (key === 'LONG_TERM' || key === 'POSITIONAL') {
      etaLabel = '1–6m'
      etaFull = '1–6 Months'
    } else if (key === 'SWING_MID') {
      if (alert.expiry_date) {
        etaLabel = alert.dte ? `${alert.dte}d` : '1–4w'
        etaFull = alert.dte ? `${alert.dte}d (${alert.expiry_type || 'Monthly'} Exp)` : '1–4 Weeks'
      } else {
        etaLabel = '1–4w'
        etaFull = '1–4 Weeks'
      }
    } else if (key === 'SWING_SHORT') {
      if (alert.expiry_date) {
        etaLabel = alert.dte ? `${alert.dte}d` : '2–5d'
        etaFull = alert.dte ? `${alert.dte}d (${alert.expiry_type || 'Weekly'} Exp)` : '2–5 Sessions'
      } else {
        etaLabel = '2–5d'
        etaFull = '2–5 Sessions'
      }
    } else if (key === 'SCALP') {
      etaLabel = '15–45m'
      etaFull = '15–45 Minutes (Fast Scalp)'
    } else if (key === 'ROLLING_24H') {
      etaLabel = '24h'
      etaFull = '24h Rolling Window'
    } else {
      // INTRADAY
      const cutoffStr = _resolveIntradayCutoffStr(alert, exch)
      etaLabel = isCrypto ? '24h' : cutoffStr
      etaFull = isCrypto ? '24h Rolling Window' : `Today by ${cutoffStr} IST`
    }
  } else {
    etaFull = etaLabel
    if (isCrypto && (etaLabel.includes('15:15') || etaLabel.includes('15:30') || etaLabel.includes('Today'))) {
      etaLabel = '24h'
      etaFull = '24h Rolling Window'
    } else if (etaLabel.includes('Today')) {
      const mTime = etaLabel.match(/(\d{2}:\d{2})/)
      etaLabel = mTime ? mTime[1] : _resolveIntradayCutoffStr(alert, exch)
    } else if (etaLabel.includes('2–5 Sessions') || etaLabel.includes('2-5')) {
      etaLabel = '2–5d'
    } else if (etaLabel.includes('1–4 Weeks') || etaLabel.includes('1-4')) {
      etaLabel = '1–4w'
    } else if (etaLabel.includes('1–6 Months') || etaLabel.includes('1-6')) {
      etaLabel = '1–6m'
    } else if (etaLabel.includes('6–24 Months') || etaLabel.includes('6-24')) {
      etaLabel = '6–24m'
    } else if (etaLabel.includes('24h') || etaLabel.includes('Rolling')) {
      etaLabel = '24h'
      etaFull = '24h Rolling Window'
    }
  }

  // Token styles & metadata
  switch (key) {
    case 'SCALP':
      return {
        key: 'SCALP',
        label: 'SCALP',
        shortLabel: 'SCALP',
        icon: '⚡',
        etaLabel: etaLabel || '15–45m',
        etaFull: etaFull || '15–45 Minutes (Fast Scalp)',
        compactBadge: `⚡ SCALP • ${etaLabel || '15–45m'}`,
        badgeClasses: 'bg-amber-500/20 text-amber-300 border-amber-500/40 ring-1 ring-amber-500/20',
        etaClasses: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
        tooltip: 'High-Velocity Scalp: Fast momentum target (15–45m), mandatory square-off before 15:00 IST.',
      }
    case 'ROLLING_24H':
      return {
        key: 'ROLLING_24H',
        label: '24H ROLLING',
        shortLabel: '24H',
        icon: '🪙',
        etaLabel: etaLabel || '24h',
        etaFull: etaFull || '24h Rolling Window',
        compactBadge: `🪙 24H • ${etaLabel || '24h'}`,
        badgeClasses: 'bg-teal-500/20 text-teal-300 border-teal-500/40',
        etaClasses: 'bg-teal-500/10 text-teal-300 border-teal-500/30',
        tooltip: '24/7 Continuous Market: Rolling 24-hour expiration window.',
      }
    case 'MULTIBAGGER':
      return {
        key: 'MULTIBAGGER',
        label: 'MULTIBAGGER',
        shortLabel: 'MULTI',
        icon: '🚀',
        etaLabel,
        etaFull: etaFull || '6–24 Months',
        compactBadge: `🚀 MULTI • ${etaLabel}`,
        badgeClasses: 'bg-fuchsia-500/20 text-fuchsia-300 border-fuchsia-500/40 ring-1 ring-fuchsia-500/20 shadow-sm shadow-fuchsia-950/40',
        etaClasses: 'bg-fuchsia-500/10 text-fuchsia-300 border-fuchsia-500/30',
        tooltip: 'Multibagger Alpha: Fundamental compounding, CANSLIM acceleration, or Stage 2 breakout. Target ETA: 6–24 Months.',
      }
    case 'LONG_TERM':
    case 'POSITIONAL':
      return {
        key: 'LONG_TERM',
        label: 'LONG POSITIONAL',
        shortLabel: 'LONG',
        icon: '🏛️',
        etaLabel,
        etaFull: etaFull || '1–6 Months',
        compactBadge: `🏛️ LONG • ${etaLabel}`,
        badgeClasses: 'bg-indigo-500/20 text-indigo-300 border-indigo-500/40',
        etaClasses: 'bg-indigo-500/10 text-indigo-300 border-indigo-500/30',
        tooltip: 'Long-Term Positional: Multi-quarter structural compounding. Target ETA: 1–6 Months.',
      }
    case 'SWING_MID':
      return {
        key: 'SWING_MID',
        label: 'MID SWING',
        shortLabel: 'MID',
        icon: '📈',
        etaLabel,
        etaFull: etaFull || '1–4 Weeks',
        compactBadge: `📈 MID • ${etaLabel}`,
        badgeClasses: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
        etaClasses: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/20',
        tooltip: 'Mid-Term Swing: Structural trend continuation & sector rotation. Target ETA: 1–4 Weeks.',
      }
    case 'SWING_SHORT':
      return {
        key: 'SWING_SHORT',
        label: 'SHORT SWING',
        shortLabel: 'SHORT',
        icon: '⚡',
        etaLabel,
        etaFull: etaFull || '2–5 Sessions',
        compactBadge: `⚡ SHORT • ${etaLabel}`,
        badgeClasses: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
        etaClasses: 'bg-amber-500/10 text-amber-300 border-amber-500/20',
        tooltip: 'Short-Term Swing: Volatility compression & momentum breakout. Target ETA: 2–5 Sessions.',
      }
    default: {
      const cutoffStr = _resolveIntradayCutoffStr(alert, exch)
      return {
        key: 'INTRADAY',
        label: 'INTRADAY',
        shortLabel: 'INTRADAY',
        icon: '⏱️',
        etaLabel,
        etaFull: etaFull || `Today by ${cutoffStr} IST`,
        compactBadge: `⏱️ INTRADAY • ${etaLabel}`,
        badgeClasses: 'bg-sky-500/15 text-sky-300 border-sky-500/30',
        etaClasses: 'bg-sky-500/10 text-sky-300 border-sky-500/20',
        tooltip: `Intraday Setup: Active for current session only. Hard square-off by ${cutoffStr} IST.`,
      }
    }
  }
}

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

  const isDerivative = !isSpotSetup && Boolean(
    isFuture ||
    isPureOption ||
    hasOptionContract ||
    alert.exchange === 'NFO' ||
    alert.exchange === 'BFO' ||
    alert.derivative_type === 'SPREAD' ||
    alert.derivative_type === 'OPTION' ||
    alert.alert_type === 'DEFINED_RISK_NEUTRAL' ||
    Boolean(alert.hedged_spread) ||
    ((alert.segment === 'FNO_INDEX' || alert.segment === 'FNO_STOCK' || alert.segment === 'FNO') && (optType || strikeNum || rawContract))
  )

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
  let isOptionSell = isDerivative && (
    act === 'WRITE' ||
    alert.alert_type === 'OPTION_WRITE' ||
    (act === 'SELL' && !act.includes('BUY') && !(optType && act.includes(optType))) ||
    (alert.stop_loss && alert.option_premium && alert.target_level && alert.stop_loss > alert.option_premium && alert.target_level < alert.option_premium)
  )
  if (isDerivative && alert.stop_loss && alert.option_premium && alert.target_level && alert.stop_loss < alert.option_premium && alert.target_level > alert.option_premium) {
    isOptionSell = false
  }

  // 1. Resolve Execution Levels
  const levels = computeExecutionLevels(
    alert,
    isDerivative,
    liveSpot?.ltp,
    liveContract?.ltp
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
    trajectoryStatus = { badge: '👀 RADAR (AWAITING IGNITION)', text: `Setup forming on radar — awaiting breakout above ${isCrypto ? '$' : '₹'}${entryNum ? entryNum.toFixed(1) : ''}`, theme: 'amber' }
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
        trajectoryStatus = {
          badge: `⚠️ AGAINST ENTRY (${liveReturn.pct}%)`,
          text: 'Testing below entry level',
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
