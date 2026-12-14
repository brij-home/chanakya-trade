/**
 * Alert provenance, badge styling, time parsing, and terminal chime helpers.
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

// Canonical lot sizes are sourced exclusively from ../../../data/fnoMetadata (re-exported above)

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

