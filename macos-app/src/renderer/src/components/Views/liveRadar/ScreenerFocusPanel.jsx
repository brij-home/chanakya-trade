import { useState, useMemo, useCallback } from 'react'
import { useChatStore, getBaseUrl } from '../../../store/chatStore'
import { useToastStore } from '../../../hooks/useToast'
import UnavailableState from '../../Common/UnavailableState'
import {
  SCREENER_BUCKETS,
  getOiBiasMeta,
  getOptFlowMeta,
  getFutOptDivergenceMeta,
  formatScreenTag,
  extractUnderlyingRoot,
} from '../../../utils/sentinelIntel'

const TONE_BADGE_CLASSES = {
  profit: 'border-emerald/40 bg-emerald/15 text-emerald',
  loss: 'border-rose/40 bg-rose/15 text-rose',
  sky: 'border-sky-500/40 bg-sky-500/15 text-sky-300',
  gold: 'border-gold/40 bg-gold/15 text-gold',
  indigo: 'border-indigo-500/40 bg-indigo-500/15 text-indigo-300',
  muted: 'border-border bg-surface text-text-dim',
}

const SYMBOL_COLLATOR = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })

const AD_HOC_PRESETS = [
  { group: 'standard', id: 'most_active_by_value', universe: 'cs004', label: 'Most Active F&O (cs004)' },
  { group: 'standard', id: 'top_gainers', universe: 'cs004', label: 'F&O Top Gainers' },
  { group: 'standard', id: 'top_losers', universe: 'cs004', label: 'F&O Top Losers' },
  { group: 'standard', id: 'live_price_spurts', universe: 'cs004', label: '5m Price Spurts' },
  { group: 'standard', id: 'live_price_declines', universe: 'cs004', label: '5m Price Declines' },
  { group: 'standard', id: 'daily_volume_shockers', universe: 'cs004', label: 'Volume Shockers' },
  { group: 'standard', id: 'fut_long_build_up', universe: 'fw002', label: 'Futures Long Buildup' },
  { group: 'standard', id: 'fut_short_build_up', universe: 'fw002', label: 'Futures Short Buildup' },
  { group: 'technical', id: 'macd_crossed_above_signal_line', label: 'Tech: MACD Bull Cross' },
  { group: 'technical', id: 'macd_crossed_below_signal_line', label: 'Tech: MACD Bear Cross' },
  { group: 'technical', id: 'golden_crossover_end_of_day', label: 'Tech: Golden Cross (50/200)' },
  { group: 'candlestick', id: 'bullish_engulfing_pattern', label: 'Candle: Bullish Engulfing' },
  { group: 'candlestick', id: 'bearish_engulfing', label: 'Candle: Bearish Engulfing' },
  { group: 'candlestick', id: 'hammer', label: 'Candle: Hammer' },
]

function SortHeader({ col, label, align = 'left', sortCol, sortDir, onSort }) {
  const active = sortCol === col
  const ariaSort = active ? (sortDir === 'asc' ? 'ascending' : 'descending') : undefined
  return (
    <th scope="col" aria-sort={ariaSort} className="p-0 whitespace-nowrap">
      <button
        type="button"
        onClick={() => onSort(col)}
        aria-description="Sortable"
        className={`w-full px-2.5 py-2 flex items-center gap-1 text-[10px] font-mono uppercase tracking-wider cursor-pointer transition-colors ${
          align === 'right' ? 'justify-end' : align === 'center' ? 'justify-center' : 'justify-start'
        } ${active ? 'text-gold font-bold bg-gold/10' : 'text-muted hover:text-text hover:bg-highlight/40'}`}
      >
        <span>{label}</span>
        <span aria-hidden="true" className="text-[10px] opacity-80">
          {active ? (sortDir === 'asc' ? '▲' : '▼') : '⇅'}
        </span>
      </button>
    </th>
  )
}

export default function ScreenerFocusPanel({
  focusData,
  focusLoading,
  onRefreshFocus,
  discoveryPolicy = 'FNO_ONLY',
  onOpenOrderTicket,
  onInspectDepth,
  onPromoteTbt,
  onNavigate,
}) {
  const port = useChatStore((s) => s.port)
  const sendDraft = useChatStore((s) => s.sendDraft)
  const addToast = useToastStore((s) => s.addToast)

  const [selectedBucket, setSelectedBucket] = useState('ALL')
  const [dirFilter, setDirFilter] = useState('ALL')
  const [oiFilter, setOiFilter] = useState('ALL')
  const [search, setSearch] = useState('')
  const [sortCol, setSortCol] = useState('score')
  const [sortDir, setSortDir] = useState('desc')
  const [showCustomQuery, setShowCustomQuery] = useState(false)
  const [customPresetIdx, setCustomPresetIdx] = useState(0)
  const [customRows, setCustomRows] = useState([])
  const [customLoading, setCustomLoading] = useState(false)
  const [customError, setCustomError] = useState(null)
  const [hoveredOiSymbol, setHoveredOiSymbol] = useState(null)

  const isFnoOnly = discoveryPolicy === 'FNO_ONLY'
  const buckets = focusData?.buckets || {}
  const allCandidates = Array.isArray(focusData?.top_candidates) ? focusData.top_candidates : []

  const candidateBySymbol = useMemo(() => {
    const map = new Map()
    for (const c of allCandidates) {
      if (c?.symbol) map.set(c.symbol, c)
    }
    return map
  }, [allCandidates])

  const bucketCounts = useMemo(() => {
    const counts = { ALL: allCandidates.length }
    for (const b of SCREENER_BUCKETS) {
      if (b.id === 'ALL') continue
      counts[b.id] = Array.isArray(buckets[b.id]) ? buckets[b.id].length : 0
    }
    return counts
  }, [allCandidates.length, buckets])

  const handleSort = useCallback(
    (col) => {
      if (sortCol === col) {
        setSortDir((prev) => (prev === 'asc' ? 'desc' : 'asc'))
      } else {
        setSortCol(col)
        setSortDir(col === 'symbol' ? 'asc' : 'desc')
      }
    },
    [sortCol]
  )

  const activeBucketMeta = useMemo(
    () => SCREENER_BUCKETS.find((b) => b.id === selectedBucket) || SCREENER_BUCKETS[0],
    [selectedBucket]
  )

  // Option contracts list when `options_hot_contracts` bucket is selected
  const optionContracts = useMemo(() => {
    if (selectedBucket !== 'options_hot_contracts') return []
    const rawList = Array.isArray(buckets.options_hot_contracts) ? buckets.options_hot_contracts : []
    const q = search.trim().toUpperCase()
    return q ? rawList.filter((sym) => String(sym).toUpperCase().includes(q)) : rawList
  }, [selectedBucket, buckets.options_hot_contracts, search])

  // Filtered & sorted candidate rows for all symbol buckets
  const rows = useMemo(() => {
    if (selectedBucket === 'options_hot_contracts') return []
    let list = []
    if (selectedBucket === 'ALL') {
      list = [...allCandidates]
    } else {
      const syms = Array.isArray(buckets[selectedBucket]) ? buckets[selectedBucket] : []
      list = syms
        .map((s) => candidateBySymbol.get(s) || { symbol: s, score: 0, matched_screens: [selectedBucket.toUpperCase()] })
        .filter(Boolean)
    }

    if (dirFilter !== 'ALL') {
      list = list.filter((c) => (c.direction || 'NEUTRAL') === dirFilter)
    }
    if (oiFilter !== 'ALL') {
      list = list.filter((c) => (c.fut_oi_bias || '') === oiFilter)
    }
    if (search.trim()) {
      const q = search.trim().toUpperCase()
      list = list.filter(
        (c) =>
          String(c.symbol || '').toUpperCase().includes(q) ||
          (c.matched_screens || []).some((m) => String(m).toUpperCase().includes(q))
      )
    }

    const dirMult = sortDir === 'asc' ? 1 : -1
    list.sort((a, b) => {
      if (sortCol === 'symbol') {
        return dirMult * SYMBOL_COLLATOR.compare(a.symbol || '', b.symbol || '')
      }
      if (sortCol === 'vwap_dist') {
        const va = a.vwap > 0 && a.ltp > 0 ? ((a.ltp - a.vwap) / a.vwap) * 100 : -999
        const vb = b.vwap > 0 && b.ltp > 0 ? ((b.ltp - b.vwap) / b.vwap) * 100 : -999
        return dirMult * (va - vb)
      }
      if (sortCol === 'ltp') {
        const la = Number(a.ltp || 0)
        const lb = Number(b.ltp || 0)
        if (la <= 0 && lb > 0) return 1
        if (lb <= 0 && la > 0) return -1
        return dirMult * (la - lb)
      }
      const va = Number(a[sortCol] ?? 0)
      const vb = Number(b[sortCol] ?? 0)
      return dirMult * (va - vb)
    })

    return list
  }, [selectedBucket, allCandidates, buckets, candidateBySymbol, dirFilter, oiFilter, search, sortCol, sortDir])

  const runAdHocQuery = async () => {
    if (!port) return
    const preset = AD_HOC_PRESETS[customPresetIdx]
    if (!preset) return
    setCustomLoading(true)
    setCustomError(null)
    try {
      let url = ''
      if (preset.group === 'standard') {
        url = `${getBaseUrl(port)}/api/fyers/screeners/standard?screener_id=${encodeURIComponent(
          preset.id
        )}&universe=${encodeURIComponent(preset.universe || 'cs004')}`
      } else if (preset.group === 'technical') {
        url = `${getBaseUrl(port)}/api/fyers/screeners/technical?screener=${encodeURIComponent(preset.id)}`
      } else {
        url = `${getBaseUrl(port)}/api/fyers/screeners/candlestick?pattern=${encodeURIComponent(preset.id)}`
      }
      const res = await fetch(url, { signal: AbortSignal.timeout(8000) })
      const json = await res.json()
      if (!res.ok || json?.status === 'error') {
        setCustomError(json?.error || json?.data?.message || 'Screener query unavailable')
        setCustomRows([])
        return
      }
      const raw = json?.data || {}
      const body = raw?.data?.body || raw?.body || raw?.screener || raw?.rows || raw?.list || []
      const header = raw?.data?.header || raw?.header || []
      if (Array.isArray(body) && body.length > 0 && Array.isArray(body[0])) {
        const cols = header.map((h) => h?.unique_key || h?.name || 'col')
        const normalized = body.slice(0, 40).map((r) => {
          const obj = {}
          r.forEach((v, i) => {
            obj[cols[i] || `col_${i}`] = v
          })
          return obj
        })
        setCustomRows(normalized)
      } else if (Array.isArray(body)) {
        setCustomRows(body.slice(0, 40))
      } else {
        setCustomRows([])
      }
    } catch (e) {
      setCustomError(String(e?.message || e))
      setCustomRows([])
    } finally {
      setCustomLoading(false)
    }
  }

  const handleAiAnalyze = (sym) => {
    const root = extractUnderlyingRoot(sym)
    sendDraft(`analyze ${root}`, { autoSubmit: true })
    addToast?.({ title: 'AI Analysis Dispatched', message: `Analyzing ${root} in Copilot…`, type: 'info' })
    onNavigate?.(root, 'copilot')
  }

  const provenance = focusData?.provenance || 'UNAVAILABLE'

  return (
    <div className="flex flex-col flex-1 min-h-0 gap-2.5">
      {/* ── Mission Bucket Selector (Wrap-Friendly, Zero Hidden Overflow) ── */}
      <div className="p-2.5 rounded-xl border border-border bg-panel space-y-2 flex-shrink-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 flex-wrap text-xs font-mono">
            <span className="font-bold text-text uppercase tracking-wider">
              🎯 Fyers Screener v3 Mission Buckets
            </span>
            <span className="px-1.5 py-0.5 rounded bg-emerald/15 text-emerald font-bold text-[10px]">
              {focusData?.bullish_count ?? 0} Bullish
            </span>
            <span className="px-1.5 py-0.5 rounded bg-rose/15 text-rose font-bold text-[10px]">
              {focusData?.bearish_count ?? 0} Bearish
            </span>
            {focusData?.active_fno_count ? (
              <span
                className="text-[10px] text-muted"
                title="Active exchange-listed F&O universe from Fyers cs004"
              >
                NSE F&O Universe: <strong className="text-text">{focusData.active_fno_count}</strong>
              </span>
            ) : null}
            {focusData?.near_expiries?.fw002 ? (
              <span
                className="text-[10px] text-muted"
                title="Nearest active monthly futures expiry from Fyers screener config (fw002)"
              >
                Near Fut Exp: <strong className="text-gold">{focusData.near_expiries.fw002}</strong>
              </span>
            ) : null}
            {typeof focusData?.local_screener_latency_ms === 'number' ? (
              <span
                className="px-1.5 py-0.5 rounded bg-elevated border border-border text-[10px] text-text-dim tabular-nums"
                title="Local NumPy StreamingScreener latency and active WebSocket matrix counts"
              >
                Matrix {focusData.streamed_spots_count ?? 0}s/{focusData.streamed_futures_count ?? 0}f ·{' '}
                {focusData.local_screener_latency_ms.toFixed(1)}ms
              </span>
            ) : null}
            {(focusData?.ban_filtered_count ?? 0) > 0 ? (
              <span
                className="px-1.5 py-0.5 rounded bg-rose/10 border border-rose/30 text-rose text-[10px] font-bold tabular-nums"
                title="Symbols excluded from fresh shortlists due to NSE F&O ban list"
              >
                Ban Excluded: {focusData.ban_filtered_count}
              </span>
            ) : null}
            <span
              className={`px-1.5 py-0.5 rounded text-[10px] font-bold border ${
                provenance === 'LIVE_FYERS_SCREENER_V3'
                  ? 'bg-emerald/10 border-emerald/30 text-emerald'
                  : 'bg-elevated border-border text-muted'
              }`}
            >
              {provenance === 'LIVE_FYERS_SCREENER_V3' ? '● LIVE FYERS V3' : provenance}
            </span>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setShowCustomQuery((v) => !v)}
              className={`px-2.5 py-1 rounded-lg text-[11px] font-mono font-bold border transition-colors cursor-pointer ${
                showCustomQuery
                  ? 'bg-violet/20 border-violet text-violet'
                  : 'bg-elevated hover:bg-highlight border-border text-muted hover:text-text'
              }`}
            >
              🔍 {showCustomQuery ? 'Hide Ad-Hoc Query' : 'Ad-Hoc Fyers Query'}
            </button>
            <button
              type="button"
              onClick={() => onRefreshFocus?.(true)}
              disabled={focusLoading}
              className="px-2.5 py-1 rounded-lg text-[11px] font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer disabled:opacity-50"
            >
              {focusLoading ? 'Refreshing…' : '🔄 Refresh Shortlist'}
            </button>
          </div>
        </div>

        {/* Wrapped Bucket Pills (Easy to read & click, never clipped horizontally) */}
        <div className="flex flex-wrap gap-1.5" role="group" aria-label="Screener mission buckets">
          {SCREENER_BUCKETS.map((b) => {
            const count = bucketCounts[b.id] ?? 0
            const active = selectedBucket === b.id
            const policyGated = isFnoOnly && b.policyGroup === 'COMMODITY' && count === 0
            return (
              <button
                key={b.id}
                type="button"
                onClick={() => setSelectedBucket(b.id)}
                title={
                  policyGated
                    ? `${b.desc} — Gated under active FNO_ONLY discovery policy`
                    : b.desc
                }
                className={`px-2.5 py-1 rounded-lg text-[11px] font-mono font-semibold border transition-all cursor-pointer flex items-center gap-1.5 ${
                  active
                    ? 'bg-gold/15 border-gold text-gold font-bold shadow-xs'
                    : policyGated
                      ? 'bg-surface/60 border-border/50 text-muted/60 hover:text-muted'
                      : 'bg-elevated border-border text-muted hover:text-text hover:border-subtle'
                }`}
              >
                <span>{b.icon}</span>
                <span>{b.label}</span>
                <span
                  className={`px-1 rounded text-[10px] tabular-nums ${
                    active ? 'bg-gold/25 text-gold' : 'bg-surface text-muted'
                  }`}
                >
                  {count}
                </span>
                {policyGated && <span className="text-[9px] uppercase text-amber-400">FNO_ONLY</span>}
              </button>
            )
          })}
        </div>

        {/* Active Bucket Explainer */}
        <div className="text-[11px] font-mono text-muted flex items-center justify-between gap-2 pt-0.5">
          <span>{activeBucketMeta.desc}</span>
          {focusData?.as_of && <span className="shrink-0 text-[10px]">As of: {focusData.as_of}</span>}
        </div>
      </div>

      {/* ── Optional Ad-Hoc Fyers Screener Query Drawer ── */}
      {showCustomQuery && (
        <div className="p-3 rounded-xl border border-violet/40 bg-panel space-y-2.5 flex-shrink-0">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-xs font-mono font-bold text-violet">
                ⚡ Direct Fyers Screener v3 Query
              </span>
              <select
                value={customPresetIdx}
                onChange={(e) => setCustomPresetIdx(Number(e.target.value))}
                className="select-input text-xs font-mono"
                aria-label="Select Fyers screener preset"
              >
                {AD_HOC_PRESETS.map((p, idx) => (
                  <option key={`${p.group}-${p.id}`} value={idx}>
                    {p.label}
                  </option>
                ))}
              </select>
              <button
                type="button"
                onClick={runAdHocQuery}
                disabled={customLoading}
                className="px-3 py-1 rounded-lg text-xs font-mono font-bold bg-violet/20 border border-violet/40 text-violet hover:bg-violet/30 cursor-pointer disabled:opacity-50"
              >
                {customLoading ? 'Running…' : '▶ Run Screener'}
              </button>
            </div>
            {customRows.length > 0 && (
              <span className="text-[10px] font-mono text-muted">{customRows.length} rows returned</span>
            )}
          </div>
          {customError && (
            <div className="text-xs font-mono text-rose p-2 rounded bg-rose/10 border border-rose/30">
              {customError}
            </div>
          )}
          {customRows.length > 0 && (
            <div className="max-h-48 overflow-auto rounded-lg border border-border bg-surface">
              <table className="w-full text-left text-[11px] font-mono tabular-nums">
                <thead className="sticky top-0 bg-elevated text-muted uppercase text-[10px]">
                  <tr>
                    <th className="py-1.5 px-2">Symbol</th>
                    <th className="py-1.5 px-2 text-right">LTP</th>
                    <th className="py-1.5 px-2 text-right">Chg %</th>
                    <th className="py-1.5 px-2 text-right">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border/40">
                  {customRows.map((r, i) => {
                    const rawSym = r.symbolticker || r.symbol || r.fySymbol || r.name || `ROW-${i}`
                    const cleanSym = extractUnderlyingRoot(rawSym) || rawSym
                    const ltp = r.t0_close_ltp ?? r.ltp ?? null
                    const chg = r.t0_per_change ?? r.chp ?? r.pChange ?? null
                    return (
                      <tr key={`${rawSym}-${i}`} className="hover:bg-elevated/50">
                        <td className="py-1.5 px-2 font-bold text-text">{rawSym}</td>
                        <td className="py-1.5 px-2 text-right">
                          {ltp != null ? `₹${Number(ltp).toLocaleString('en-IN')}` : '—'}
                        </td>
                        <td
                          className={`py-1.5 px-2 text-right font-bold ${
                            Number(chg || 0) >= 0 ? 'text-emerald' : 'text-rose'
                          }`}
                        >
                          {chg != null ? `${Number(chg) >= 0 ? '+' : ''}${Number(chg).toFixed(2)}%` : '—'}
                        </td>
                        <td className="py-1.5 px-2 text-right">
                          <div className="inline-flex gap-1">
                            <button
                              type="button"
                              onClick={() => onNavigate?.(cleanSym, 'terminal')}
                              className="px-1.5 py-0.5 rounded bg-elevated border border-border hover:border-gold text-text cursor-pointer"
                            >
                              Term
                            </button>
                            <button
                              type="button"
                              onClick={() => onInspectDepth?.(cleanSym)}
                              className="px-1.5 py-0.5 rounded bg-sapphire/15 border border-sapphire/40 text-sapphire cursor-pointer"
                            >
                              DOM
                            </button>
                          </div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* ── Filter Toolbar (Direction, OI Bias, Search) ── */}
      {selectedBucket !== 'options_hot_contracts' && (
        <div className="p-2.5 rounded-xl border border-border bg-panel flex flex-wrap items-center justify-between gap-2 flex-shrink-0">
          <div className="flex flex-wrap items-center gap-2">
            {/* Search */}
            <div className="relative min-w-[200px]">
              <input
                type="text"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter symbol or screen tag…"
                aria-label="Filter screener symbol or tag"
                className="search-input w-full pr-7 font-mono"
              />
              <span className="absolute left-2.5 top-1.5 text-xs text-muted">🔍</span>
              {search && (
                <button
                  type="button"
                  onClick={() => setSearch('')}
                  className="absolute right-2 top-1.5 text-xs text-muted hover:text-text cursor-pointer"
                  aria-label="Clear screener search"
                >
                  ✕
                </button>
              )}
            </div>

            {/* Direction Pills */}
            <div className="flex items-center gap-1 bg-elevated p-1 rounded-lg border border-border">
              {[
                { id: 'ALL', label: 'All Bias' },
                { id: 'BULLISH', label: '🟢 Bullish' },
                { id: 'BEARISH', label: '🔴 Bearish' },
                { id: 'NEUTRAL', label: '⚪ Neutral' },
              ].map((d) => (
                <button
                  key={d.id}
                  type="button"
                  onClick={() => setDirFilter(d.id)}
                  className={`px-2 py-0.5 rounded text-[11px] font-mono font-bold cursor-pointer transition-colors ${
                    dirFilter === d.id
                      ? 'bg-panel text-gold border border-border shadow-xs'
                      : 'text-muted hover:text-text'
                  }`}
                >
                  {d.label}
                </button>
              ))}
            </div>

            {/* Futures OI Bias Filter */}
            <select
              value={oiFilter}
              onChange={(e) => setOiFilter(e.target.value)}
              aria-label="Filter by Futures OI bias"
              className="select-input text-xs font-mono"
            >
              <option value="ALL">All Futures OI Bias</option>
              <option value="LONG_BUILDUP">Long Buildup (Price ↑ OI ↑)</option>
              <option value="SHORT_BUILDUP">Short Buildup (Price ↓ OI ↑)</option>
              <option value="SHORT_COVERING">Short Covering (Price ↑ OI ↓)</option>
              <option value="LONG_UNWINDING">Long Unwinding (Price ↓ OI ↓)</option>
            </select>
          </div>

          <div className="text-[11px] font-mono text-muted">
            Showing <strong className="text-text tabular-nums">{rows.length}</strong> candidates
          </div>
        </div>
      )}

      {/* ── Main Content Area: Hot Option Contracts vs Full Screener Table ── */}
      {selectedBucket === 'options_hot_contracts' ? (
        <div className="flex-1 min-h-0 overflow-y-auto rounded-xl border border-border bg-panel p-3">
          {optionContracts.length === 0 ? (
            <UnavailableState
              title="No active hot option contracts returned"
              reason="Fyers ow001/ow002 option contract screeners are active during live NSE derivative sessions."
              onRetry={() => onRefreshFocus?.(true)}
            />
          ) : (
            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
              {optionContracts.map((contract) => {
                const root = extractUnderlyingRoot(contract)
                return (
                  <div
                    key={contract}
                    className="p-2.5 rounded-xl border border-border bg-elevated flex items-center justify-between gap-2"
                  >
                    <div className="min-w-0">
                      <div className="text-xs font-mono font-bold text-text truncate">{contract}</div>
                      <div className="text-[10px] font-mono text-muted">Underlying: {root}</div>
                    </div>
                    <div className="flex items-center gap-1 shrink-0">
                      <button
                        type="button"
                        onClick={() => onInspectDepth?.(contract)}
                        className="px-2 py-1 rounded text-[10px] font-mono font-bold bg-panel border border-border hover:border-gold text-text cursor-pointer"
                      >
                        DOM
                      </button>
                      <button
                        type="button"
                        onClick={() => onPromoteTbt?.(contract)}
                        className="px-2 py-1 rounded text-[10px] font-mono font-bold bg-gold/15 border border-gold/40 text-gold cursor-pointer"
                        title="Subscribe to 50-Depth TBT stream"
                      >
                        +TBT
                      </button>
                      <button
                        type="button"
                        onClick={() => onNavigate?.(root, 'options')}
                        className="px-2 py-1 rounded text-[10px] font-mono font-bold bg-violet/15 border border-violet/40 text-violet cursor-pointer"
                      >
                        Chain
                      </button>
                      {onOpenOrderTicket && (
                        <button
                          type="button"
                          onClick={() => onOpenOrderTicket({ symbol: contract, side: 'BUY' })}
                          className="px-2 py-1 rounded text-[10px] font-mono font-bold bg-sapphire/20 border border-sapphire/40 text-sapphire cursor-pointer"
                        >
                          Order
                        </button>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </div>
      ) : (
        <div
          className="flex-1 min-h-0 rounded-xl border border-border bg-panel overflow-auto shadow-xs"
          role="region"
          aria-label="Fyers Screener v3 Candidates Table"
          tabIndex={0}
        >
          <table className="w-full min-w-[960px] text-left border-collapse text-xs font-mono tabular-nums">
            <caption className="sr-only">
              Fyers Screener v3 Focus Funnel candidates sorted by {sortCol}
            </caption>
            <thead className="sticky top-0 z-10 bg-elevated border-b border-border">
              <tr>
                <SortHeader col="symbol" label="Symbol & Class" sortCol={sortCol} sortDir={sortDir} onSort={handleSort} />
                <SortHeader col="ltp" label="LTP & VWAP Δ" align="right" sortCol={sortCol} sortDir={sortDir} onSort={handleSort} />
                <SortHeader col="day_chg_pct" label="Day %" align="right" sortCol={sortCol} sortDir={sortDir} onSort={handleSort} />
                <SortHeader col="chg_5m_pct" label="5m / 15m" align="right" sortCol={sortCol} sortDir={sortDir} onSort={handleSort} />
                <SortHeader col="turnover_cr" label="Turnover & Vol" align="right" sortCol={sortCol} sortDir={sortDir} onSort={handleSort} />
                <SortHeader col="fut_oi_chg_pct" label="Futures OI Bias" align="center" sortCol={sortCol} sortDir={sortDir} onSort={handleSort} />
                <th scope="col" className="px-2.5 py-2 text-[10px] font-mono uppercase tracking-wider text-muted">
                  Matched Screens
                </th>
                <SortHeader col="score" label="Score" align="right" sortCol={sortCol} sortDir={sortDir} onSort={handleSort} />
                <th scope="col" className="px-2.5 py-2 text-[10px] font-mono uppercase tracking-wider text-muted text-right">
                  Actions
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border/40">
              {rows.length === 0 ? (
                <tr>
                  <td colSpan={9} className="p-8">
                    <UnavailableState
                      title={
                        focusLoading
                          ? 'Loading Fyers Screener v3 Shortlist…'
                          : provenance === 'UNAVAILABLE'
                            ? 'Fyers Screener v3 Unavailable'
                            : 'No candidates match the active filters'
                      }
                      reason={
                        provenance === 'UNAVAILABLE'
                          ? 'Connect an authenticated Fyers Prime data session to populate live mission buckets.'
                          : 'Try switching mission bucket, clearing OI/direction filters, or resetting search.'
                      }
                      onRetry={() => onRefreshFocus?.(true)}
                      size="sm"
                    />
                  </td>
                </tr>
              ) : (
                rows.map((c, idx) => {
                  const isUp = Number(c.day_chg_pct || 0) >= 0
                  const c5 = Number(c.chg_5m_pct || 0)
                  const c15 = Number(c.chg_15m_pct || 0)
                  const vwapDiff =
                    c.vwap > 0 && c.ltp > 0 ? ((c.ltp - c.vwap) / c.vwap) * 100 : null
                  const oiMeta = getOiBiasMeta(c.fut_oi_bias)
                  const optMeta = getOptFlowMeta(c.opt_flow_bias)
                  const divMeta = getFutOptDivergenceMeta(c.fut_opt_divergence)
                  const hasOiDetail = Boolean(
                    oiMeta ||
                      optMeta ||
                      divMeta ||
                      Number(c.pcr_oi || 0) > 0 ||
                      Number(c.max_call_oi_strike || 0) > 0 ||
                      Number(c.max_put_oi_strike || 0) > 0
                  )
                  const showOiPopover = hasOiDetail && hoveredOiSymbol === c.symbol
                  const screens = Array.isArray(c.matched_screens) ? c.matched_screens : []
                  const rootSym = extractUnderlyingRoot(c.symbol)

                  return (
                    <tr key={c.symbol} className="hover:bg-elevated/60 transition-colors">
                      {/* Symbol & Asset Class */}
                      <td className="py-2 px-2.5">
                        <div className="flex items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => onNavigate?.(rootSym, 'terminal')}
                            className="font-bold text-text hover:text-gold transition-colors cursor-pointer text-left"
                            title={`Open ${rootSym} in Strategic Quant Terminal`}
                          >
                            {c.symbol}
                          </button>
                          <span
                            className={`px-1 py-px rounded text-[9px] font-bold border ${
                              c.direction === 'BULLISH'
                                ? 'bg-emerald/15 text-emerald border-emerald/30'
                                : c.direction === 'BEARISH'
                                  ? 'bg-rose/15 text-rose border-rose/30'
                                  : 'bg-surface text-muted border-border'
                            }`}
                          >
                            {c.direction || 'NEUTRAL'}
                          </span>
                        </div>
                        <div className="text-[10px] text-muted mt-0.5">
                          {c.asset_class === 'FNO_INDEX'
                            ? '🏛️ Index F&O'
                            : c.asset_class === 'COMMODITY'
                              ? '🛢️ MCX'
                              : '⚡ Stock F&O'}
                        </div>
                      </td>

                      {/* LTP & VWAP */}
                      <td className="py-2 px-2.5 text-right">
                        <div className="font-bold text-text">
                          {c.ltp > 0
                            ? `₹${Number(c.ltp).toLocaleString('en-IN', { maximumFractionDigits: 2 })}`
                            : '—'}
                        </div>
                        {vwapDiff !== null && (
                          <div
                            className={`text-[10px] ${vwapDiff >= 0 ? 'text-emerald' : 'text-rose'}`}
                            title={
                              c.asset_class === 'FNO_INDEX'
                                ? `Futures Proxy VWAP: ₹${Number(c.vwap).toFixed(2)}`
                                : `Session VWAP: ₹${Number(c.vwap).toFixed(2)}`
                            }
                          >
                            {vwapDiff >= 0 ? '+' : ''}
                            {vwapDiff.toFixed(2)}% {c.asset_class === 'FNO_INDEX' ? 'vs Fut VWAP' : 'vs VWAP'}
                          </div>
                        )}
                        {c.asset_class === 'FNO_INDEX' && Number(c.fut_premium_pct || 0) !== 0 && (
                          <div className="text-[9px] text-sky-400">
                            Basis: {Number(c.fut_premium_pct) >= 0 ? '+' : ''}
                            {Number(c.fut_premium_pct).toFixed(2)}%
                          </div>
                        )}
                      </td>

                      {/* Day % */}
                      <td
                        className={`py-2 px-2.5 text-right font-bold ${
                          isUp ? 'text-emerald' : 'text-rose'
                        }`}
                      >
                        {isUp ? '+' : ''}
                        {Number(c.day_chg_pct || 0).toFixed(2)}%
                      </td>

                      {/* 5m / 15m */}
                      <td className="py-2 px-2.5 text-right">
                        <div className={c5 >= 0 ? 'text-emerald' : 'text-rose'}>
                          5m: {c5 >= 0 ? '+' : ''}
                          {c5.toFixed(2)}%
                        </div>
                        <div className={`text-[10px] ${c15 >= 0 ? 'text-emerald/80' : 'text-rose/80'}`}>
                          15m: {c15 >= 0 ? '+' : ''}
                          {c15.toFixed(2)}%
                        </div>
                      </td>

                      {/* Turnover & Volume % */}
                      <td className="py-2 px-2.5 text-right">
                        <div className="text-text font-semibold">
                          {c.turnover_cr > 0 ? `₹${Number(c.turnover_cr).toFixed(0)} Cr` : '—'}
                        </div>
                        <div className="text-[10px] text-muted">
                          Vol: {Number(c.vol_chg_pct || 0) >= 0 ? '+' : ''}
                          {Number(c.vol_chg_pct || 0).toFixed(0)}%
                        </div>
                      </td>

                      {/* Futures OI Bias & Option Chain Walls */}
                      <td className="py-2 px-2.5 text-center relative">
                        <div
                          className="inline-flex flex-col items-center gap-0.5"
                          onMouseEnter={() => hasOiDetail && setHoveredOiSymbol(c.symbol)}
                          onMouseLeave={() =>
                            setHoveredOiSymbol((prev) => (prev === c.symbol ? null : prev))
                          }
                          onFocus={() => hasOiDetail && setHoveredOiSymbol(c.symbol)}
                          onBlur={() =>
                            setHoveredOiSymbol((prev) => (prev === c.symbol ? null : prev))
                          }
                          tabIndex={hasOiDetail ? 0 : undefined}
                        >
                          {oiMeta ? (
                            <div
                              className="inline-flex flex-col items-center gap-0.5 cursor-help"
                              title={oiMeta.desc}
                            >
                              <span
                                className="px-1.5 py-0.5 rounded text-[10px] font-bold border"
                                style={{
                                  color: oiMeta.color,
                                  background: oiMeta.bg,
                                  borderColor: oiMeta.border,
                                }}
                              >
                                {oiMeta.label}
                              </span>
                              {c.fut_oi_chg_pct !== 0 && (
                                <span className="text-[10px] text-muted">
                                  {Number(c.fut_oi_chg_pct) > 0 ? '+' : ''}
                                  {Number(c.fut_oi_chg_pct).toFixed(1)}% OI
                                </span>
                              )}
                            </div>
                          ) : null}
                          {optMeta ? (
                            <span
                              className={`px-1.5 py-0.5 rounded text-[10px] font-bold border cursor-help ${
                                TONE_BADGE_CLASSES[optMeta.tone] || TONE_BADGE_CLASSES.indigo
                              }`}
                              title={`${optMeta.desc}${c.opt_flow_detail ? ` (${c.opt_flow_detail})` : ''}`}
                              aria-label={`${optMeta.label}: ${optMeta.desc}${c.opt_flow_detail ? ` (${c.opt_flow_detail})` : ''}`}
                            >
                              {optMeta.label}
                            </span>
                          ) : !oiMeta ? (
                            <span className="text-muted text-[10px]">—</span>
                          ) : null}
                          {divMeta && (
                            <span
                              className={`px-1.5 py-0.5 rounded text-[9px] font-bold border cursor-help ${
                                TONE_BADGE_CLASSES[divMeta.tone] || TONE_BADGE_CLASSES.gold
                              }`}
                              title={divMeta.desc}
                            >
                              ⚡ {divMeta.label}
                            </span>
                          )}
                          {(Number(c.pcr_oi || 0) > 0 ||
                            Number(c.max_call_oi_strike || 0) > 0 ||
                            Number(c.max_put_oi_strike || 0) > 0) && (
                            <div
                              className="text-[9px] text-text-dim font-mono whitespace-nowrap"
                              title={`Put/Call OI Ratio & Max OI Resistance / Support Strikes${
                                Number(c.atm_iv || 0) > 0 ? ` | ATM IV: ${Number(c.atm_iv).toFixed(1)}%` : ''
                              }`}
                            >
                              {Number(c.pcr_oi || 0) > 0 && `PCR ${Number(c.pcr_oi).toFixed(2)}`}
                              {Number(c.max_put_oi_strike || 0) > 0 &&
                                ` · S:${Number(c.max_put_oi_strike).toFixed(0)}`}
                              {Number(c.max_call_oi_strike || 0) > 0 &&
                                ` R:${Number(c.max_call_oi_strike).toFixed(0)}`}
                            </div>
                          )}
                          {showOiPopover && (
                            <div
                              role="tooltip"
                              className={`absolute left-1/2 -translate-x-1/2 ${
                                idx <= 1 ? 'top-full mt-1' : 'bottom-full mb-1'
                              } z-40 w-72 rounded-lg border border-border-bright bg-panel p-2.5 text-left shadow-2xl pointer-events-none space-y-1.5`}
                            >
                              {oiMeta && (
                                <div className="text-[10px] leading-snug">
                                  <span className="font-bold text-text">Futures OI: </span>
                                  <span style={{ color: oiMeta.color }} className="font-bold">
                                    {oiMeta.label}
                                    {c.fut_oi_chg_pct !== 0 &&
                                      ` (${Number(c.fut_oi_chg_pct) > 0 ? '+' : ''}${Number(c.fut_oi_chg_pct).toFixed(1)}%)`}
                                  </span>
                                  <div className="text-muted mt-0.5">{oiMeta.desc}</div>
                                </div>
                              )}
                              {optMeta && (
                                <div className="text-[10px] leading-snug border-t border-border/60 pt-1">
                                  <span className="font-bold text-text">Options Flow: </span>
                                  <span className="font-bold text-indigo-300">{optMeta.label}</span>
                                  {c.opt_flow_detail && (
                                    <div className="text-gold font-mono mt-0.5">{c.opt_flow_detail}</div>
                                  )}
                                  <div className="text-muted mt-0.5">{optMeta.desc}</div>
                                </div>
                              )}
                              {divMeta && (
                                <div className="text-[10px] leading-snug border-t border-border/60 pt-1 text-gold">
                                  <span className="font-bold">⚡ {divMeta.label}: </span>
                                  <span className="text-text-dim">{divMeta.desc}</span>
                                </div>
                              )}
                              {(Number(c.pcr_oi || 0) > 0 || Number(c.atm_iv || 0) > 0) && (
                                <div className="text-[10px] font-mono text-text-dim border-t border-border/60 pt-1">
                                  {Number(c.pcr_oi || 0) > 0 && `PCR: ${Number(c.pcr_oi).toFixed(2)}  `}
                                  {Number(c.atm_iv || 0) > 0 && `IV: ${Number(c.atm_iv).toFixed(1)}%`}
                                </div>
                              )}
                            </div>
                          )}
                        </div>
                      </td>

                      {/* Matched Screens */}
                      <td className="py-2 px-2.5">
                        <div className="flex flex-wrap gap-1 max-w-[220px]">
                          {screens.slice(0, 2).map((tag) => {
                            const meta = formatScreenTag(tag)
                            return (
                              <span
                                key={tag}
                                className={`px-1.5 py-0.5 rounded text-[10px] border cursor-help ${
                                  TONE_BADGE_CLASSES[meta.tone] || TONE_BADGE_CLASSES.muted
                                }`}
                                title={meta.desc || meta.label}
                              >
                                {meta.label}
                              </span>
                            )
                          })}
                          {screens.length > 2 && (
                            <span
                              className="px-1.5 py-0.5 rounded text-[10px] bg-elevated text-gold font-bold cursor-help"
                              title={screens
                                .slice(2)
                                .map((t) => {
                                  const m = formatScreenTag(t)
                                  return `${m.label}: ${m.desc || t}`
                                })
                                .join(' | ')}
                            >
                              +{screens.length - 2}
                            </span>
                          )}
                        </div>
                      </td>

                      {/* Composite Score */}
                      <td className="py-2 px-2.5 text-right font-black text-gold">
                        {Number(c.score || 0).toFixed(1)}
                      </td>

                      {/* 1-Click Actions */}
                      <td className="py-2 px-2.5 text-right whitespace-nowrap">
                        <div className="inline-flex items-center gap-1">
                          <button
                            type="button"
                            onClick={() => onNavigate?.(rootSym, 'terminal')}
                            className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer"
                            title="Open in Strategic Quant Terminal"
                          >
                            Term
                          </button>
                          <button
                            type="button"
                            onClick={() => onNavigate?.(rootSym, 'charts')}
                            className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-elevated hover:bg-highlight border border-border text-sky-400 cursor-pointer"
                            title="Open in Chart Studio"
                          >
                            Chart
                          </button>
                          {c.asset_class !== 'COMMODITY' && (
                            <button
                              type="button"
                              onClick={() => onNavigate?.(rootSym, 'options')}
                              className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-violet/15 hover:bg-violet/25 border border-violet/35 text-violet cursor-pointer"
                              title="Open in Options & GEX Desk"
                            >
                              Opt
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => onInspectDepth?.(c.symbol)}
                            className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-elevated hover:bg-highlight border border-border text-gold cursor-pointer"
                            title="Inspect Level-2 Order Book Depth"
                          >
                            DOM
                          </button>
                          <button
                            type="button"
                            onClick={() => onPromoteTbt?.(c.symbol)}
                            className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-gold/15 hover:bg-gold/25 border border-gold/40 text-gold cursor-pointer"
                            title="Allocate 50-Depth TBT Slot"
                          >
                            +TBT
                          </button>
                          {onOpenOrderTicket && (
                            <button
                              type="button"
                              onClick={() =>
                                onOpenOrderTicket({
                                  symbol: c.symbol,
                                  price: c.ltp || 0,
                                  side: c.direction === 'BEARISH' ? 'SELL' : 'BUY',
                                })
                              }
                              className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-sapphire/20 hover:bg-sapphire/30 border border-sapphire/40 text-sapphire cursor-pointer"
                              title="Stage Order Ticket"
                            >
                              Order
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => handleAiAnalyze(c.symbol)}
                            className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-emerald/15 hover:bg-emerald/25 border border-emerald/40 text-emerald cursor-pointer"
                            title="Run AI Multi-Agent Analysis"
                          >
                            AI
                          </button>
                        </div>
                      </td>
                    </tr>
                  )
                })
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
