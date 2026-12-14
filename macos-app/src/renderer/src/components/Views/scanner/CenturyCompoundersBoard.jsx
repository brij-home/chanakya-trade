import SmartSearchBox from '../../Common/SmartSearchBox'
import { HelpHint } from '../../UI/Tooltip'
import { resolveCandidateRiskLevels } from './scannerUtils'

export default function CenturyCompoundersBoard({
  centuryUniverse,
  setCenturyUniverse,
  loadCenturyCompounders,
  centuryTierFilter,
  setCenturyTierFilter,
  centuryDirectiveFilter,
  setCenturyDirectiveFilter,
  centuryMinScore,
  setCenturyMinScore,
  centurySearchQuery,
  setCenturySearchQuery,
  centuryViewMode,
  setCenturyViewMode,
  centuryCandidates,
  filteredCenturyCandidates,
  centurySummaryMetrics,
  activeCenturyFilterCount,
  resetCenturyFilters,
  isLoadingCentury,
  isSyncingMarket,
  syncMarketMsg,
  handleSyncEntireMarket,
  renderCenturyHeader,
  openDecisionDrawer,
  handleAddToIncubation,
  onOpenOrderTicket,
}) {
  return (
    <div className="space-y-3 font-ui">
      {/* Banner with Twin Engine explanation & Market-Wide DB Control (Streamlined Compact 38px) */}
      <div className="p-3 rounded-xl border border-emerald-500/30 bg-emerald-500/10 flex flex-col sm:flex-row sm:items-center justify-between gap-2 shadow-xs">
        <div className="flex items-center gap-2 flex-wrap min-w-0">
          <span className="text-lg">💎</span>
          <h3 className="font-bold text-text text-sm whitespace-nowrap">
            100x & 1,000x Century Compounder Terminal
          </h3>
          <span className="inline-flex items-center gap-1.5 text-[10px] px-2 py-0.5 rounded-full font-mono bg-emerald-500/20 text-emerald-600 dark:text-emerald-400 font-bold border border-emerald-500/30">
            <span>Twin Engines: PAT Growth × P/E Re-rating</span>
            <HelpHint metricKey="twin_engines" size="xs" />
          </span>
          <span className="text-[10px] px-2 py-0.5 rounded-full font-mono bg-panel text-muted border border-border">
            💾 SQLite Cached ({centuryCandidates.length} Active)
          </span>
        </div>

        {/* Fast Trigger Actions */}
        <div className="flex items-center gap-2 flex-wrap">
          <button
            type="button"
            onClick={() => loadCenturyCompounders(centuryUniverse, false)}
            disabled={isLoadingCentury || isSyncingMarket}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-emerald-500/40 bg-emerald-500/20 text-xs font-bold text-emerald-600 dark:text-emerald-400 hover:bg-emerald-500/30 transition-all cursor-pointer whitespace-nowrap shadow-xs"
            title="Instant query cached compounders in under 50ms"
          >
            <span className={isLoadingCentury ? 'animate-spin' : ''}>⚡</span>
            <span>{isLoadingCentury ? 'Querying...' : 'Instant Query (<50ms)'}</span>
          </button>

          <button
            type="button"
            onClick={() => loadCenturyCompounders(centuryUniverse, true)}
            disabled={isLoadingCentury || isSyncingMarket}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-sky-500/40 bg-sky-500/20 text-xs font-bold text-sky-600 dark:text-sky-400 hover:bg-sky-500/30 transition-all cursor-pointer whitespace-nowrap shadow-xs"
            title="Perform fresh scan of this universe without cache"
          >
            <span className={isLoadingCentury ? 'animate-spin' : ''}>🔄</span>
            <span>{isLoadingCentury ? 'Scanning...' : 'Rescan Market'}</span>
          </button>

          <button
            type="button"
            onClick={handleSyncEntireMarket}
            disabled={isSyncingMarket || isLoadingCentury}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg border border-purple-500/40 bg-purple-500/15 text-xs font-bold text-purple-600 dark:text-purple-400 hover:bg-purple-500/25 transition-all cursor-pointer whitespace-nowrap shadow-xs"
            title="Batch-sync and precompute entire Indian market universe into local SQLite store"
          >
            <span className={isSyncingMarket ? 'animate-spin' : ''}>💾</span>
            <span>{isSyncingMarket ? 'Syncing Market...' : 'Sync Market into DB'}</span>
          </button>
        </div>
      </div>

      {/* Market Sync Feedback Toast */}
      {syncMarketMsg && (
        <div className="text-xs font-semibold text-emerald-600 dark:text-emerald-400 bg-emerald-500/15 border border-emerald-500/30 px-3 py-1 rounded-lg animate-pulse font-mono">
          {syncMarketMsg}
        </div>
      )}

      {/* ── QUANTITATIVE FILTER TOOLBAR (Unified Dropdowns, Search & Telemetry) ── */}
      <div className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 rounded-lg border border-border bg-panel text-xs">
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          {/* Market Universe Dropdown */}
          <select
            value={centuryUniverse}
            onChange={(e) => {
              const newUni = e.target.value
              setCenturyUniverse(newUni)
              loadCenturyCompounders(newUni, false)
            }}
            disabled={isSyncingMarket || isLoadingCentury}
            className="text-xs py-1 px-2.5 rounded-lg bg-surface border border-border text-text focus:outline-none focus:border-gold transition-colors font-sans cursor-pointer hover:border-gold/50"
            title="Select target market universe"
          >
            <option value="microcap250">🌱 Microcap 250 (Emerging)</option>
            <option value="smallcap250">🚀 Smallcap 250 (Scale)</option>
            <option value="nifty_total_market">🏛️ Nifty Total Market (750)</option>
            <option value="all_nse_liquid">🇮🇳 All NSE Liquid (~2,100)</option>
            <option value="bse_high_growth">💎 BSE High-Growth</option>
          </select>

          {/* Compounder Tier Dropdown */}
          <div className="flex items-center gap-1">
            <select
              value={centuryTierFilter}
              onChange={(e) => setCenturyTierFilter(e.target.value)}
              className={`text-xs py-1 px-2.5 rounded-lg bg-surface border text-text focus:outline-none focus:border-emerald-500 transition-colors font-sans cursor-pointer ${
                centuryTierFilter !== 'ALL'
                  ? 'border-emerald-400 text-emerald-400 font-bold bg-emerald-500/10'
                  : 'border-border hover:border-emerald-500/50'
              }`}
              title="Filter by projected compounding multiple tier"
            >
              <option value="ALL">All Multiples</option>
              <option value="1000X_POTENTIAL">🔥 1000x Potential (500x+)</option>
              <option value="100X_CENTURY">💎 100x Century (75x+)</option>
              <option value="25X_MULTIBAGGER">🚀 25x Multibagger (25x–75x)</option>
              <option value="10X_QUALITY">⚡ 10x Quality (10x–25x)</option>
            </select>
            <HelpHint metricKey="ten_year_multiple" size="xs" />
          </div>

          {/* Anti-FOMO Directive Dropdown */}
          <div className="flex items-center gap-1">
            <select
              value={centuryDirectiveFilter}
              onChange={(e) => setCenturyDirectiveFilter(e.target.value)}
              className={`text-xs py-1 px-2.5 rounded-lg bg-surface border text-text focus:outline-none focus:border-emerald-500 transition-colors font-sans cursor-pointer ${
                centuryDirectiveFilter !== 'ALL'
                  ? 'border-emerald-400 text-emerald-400 font-bold bg-emerald-500/10'
                  : 'border-border hover:border-emerald-500/50'
              }`}
              title="Filter by Anti-FOMO execution boundary"
            >
              <option value="ALL">All Anti-FOMO Directives</option>
              <option value="ACCUMULATE_FAIR_VALUE">🟢 Accumulate (Fair Value)</option>
              <option value="WAIT_FOR_PULLBACK">🔴 Wait Pullback (No Chase)</option>
              <option value="PROFIT_SCALING">🟡 Profit Scaling</option>
              <option value="STALK_PIVOT">🟡 Stalk Pivot</option>
            </select>
            <HelpHint metricKey="anti_fomo" size="xs" />
          </div>

          {/* Min Score Dropdown */}
          <div className="flex items-center gap-1">
            <select
              value={centuryMinScore}
              onChange={(e) => setCenturyMinScore(Number(e.target.value))}
              className={`text-xs py-1 px-2 rounded-lg bg-surface border text-text focus:outline-none focus:border-emerald-500 transition-colors font-mono cursor-pointer ${
                centuryMinScore > 0
                  ? 'border-amber-400 text-amber-300 font-bold bg-amber-500/10'
                  : 'border-border hover:border-emerald-500/50'
              }`}
              title="Filter by minimum Dalal Street compounder score"
            >
              <option value={0}>Score: All</option>
              <option value={60}>Score: 60+</option>
              <option value={70}>Score: 70+</option>
              <option value={80}>Score: 80+ (Elite)</option>
            </select>
            <HelpHint metricKey="century_score" size="xs" />
          </div>

          {/* Search Input with Typeahead, Aliases & Directives */}
          <SmartSearchBox
            value={centurySearchQuery}
            onChange={setCenturySearchQuery}
            placeholder="🔍 Ticker, tier, catalyst…"
            activeItems={centuryCandidates}
            colorTheme="emerald"
            className="w-36 sm:w-48"
          />

          {/* Reset Filters */}
          {activeCenturyFilterCount > 0 && (
            <button
              type="button"
              onClick={resetCenturyFilters}
              className="btn btn-sm btn-ghost text-xs text-rose-400 hover:text-rose-300 border border-rose-500/30 hover:bg-rose-500/10 flex items-center gap-1 font-bold px-2 py-0.5 cursor-pointer"
              title="Reset all filters"
            >
              ✕ Reset Filters
            </button>
          )}

          {/* View Mode Toggle: Table vs Cards */}
          <div className="flex items-center rounded-lg border border-border p-0.5 bg-elevated">
            <button
              type="button"
              onClick={() => setCenturyViewMode('table')}
              className={`text-xs px-2 py-0.5 rounded transition-all cursor-pointer ${
                centuryViewMode === 'table'
                  ? 'font-bold bg-panel text-emerald-600 dark:text-emerald-400 shadow-xs'
                  : 'text-muted hover:text-text'
              }`}
              title="Century Compounders Table View"
            >
              ☰ Table
            </button>
            <button
              type="button"
              onClick={() => setCenturyViewMode('cards')}
              className={`text-xs px-2 py-0.5 rounded transition-all cursor-pointer ${
                centuryViewMode === 'cards'
                  ? 'font-bold bg-panel text-emerald-600 dark:text-emerald-400 shadow-xs'
                  : 'text-muted hover:text-text'
              }`}
              title="Century Compounders Cards Matrix"
            >
              ☷ Cards
            </button>
          </div>
        </div>

        {/* Right: Inline Telemetry Metrics */}
        <div className="flex items-center gap-2 font-mono text-[10px] text-muted flex-shrink-0 ml-auto">
          <span>
            Setups: <strong className="text-text">{filteredCenturyCandidates.length}</strong>/{centurySummaryMetrics.total}
          </span>
          <span>·</span>
          <span>
            100x+ Tier: <strong className="text-emerald-500">{centurySummaryMetrics.c100x}</strong>
          </span>
          <span>·</span>
          <span>
            In FV Zone: <strong className="text-cyan-500">{centurySummaryMetrics.inAccumulate}</strong>
          </span>
          <span>·</span>
          <span>
            Avg Multiple: <strong className="text-amber-500">{centurySummaryMetrics.avgMultiple}x</strong>
          </span>
        </div>
      </div>

      {/* ── MAIN CONTENT CONTAINER (Table vs Cards) ── */}
      {isLoadingCentury ? (
        <div className="flex flex-col items-center justify-center h-64 gap-3">
          <div className="w-8 h-8 rounded-full border-2 border-emerald-500 border-t-transparent animate-spin" />
          <span className="text-xs font-mono text-muted tracking-wider uppercase">
            Computing Twin Engines & Forensic Integrity...
          </span>
        </div>
      ) : centuryCandidates.length === 0 ? (
        <div className="flex flex-col items-center justify-center h-64 text-center gap-2 rounded-xl border border-dashed border-border bg-surface/50 p-6">
          <span className="text-3xl">💎</span>
          <span className="text-sm font-bold text-text">No Candidates in Selected Universe Meeting 100x Criteria</span>
          <p className="text-xs text-muted max-w-md">
            No precomputed compounders meet the threshold for <strong>{centuryUniverse}</strong> yet. Click <strong>Sync Market into DB</strong> to analyze and persist this universe.
          </p>
          <button
            type="button"
            onClick={handleSyncEntireMarket}
            disabled={isSyncingMarket || isLoadingCentury}
            className="mt-2 px-3 py-1.5 rounded-lg border border-purple-500/40 bg-purple-500/20 text-xs font-bold text-purple-600 dark:text-purple-400 hover:bg-purple-500/30 transition-all cursor-pointer shadow-xs"
          >
            {isSyncingMarket ? 'Syncing...' : `💾 Sync ${centuryUniverse} into DB`}
          </button>
        </div>
      ) : filteredCenturyCandidates.length === 0 ? (
        <div className="flex flex-col items-center justify-center h-64 text-center gap-2 rounded-xl border border-dashed border-border bg-surface/50 p-6">
          <span className="text-3xl">🔍</span>
          <span className="text-sm font-bold text-text">No Compounders Matching Filter Criteria</span>
          <p className="text-xs text-muted max-w-md">
            None of the {centuryCandidates.length} setups in {centuryUniverse} match your {activeCenturyFilterCount} active filters.
          </p>
          <button
            type="button"
            onClick={resetCenturyFilters}
            className="mt-2 text-xs font-semibold px-3 py-1.5 rounded-lg border border-border bg-elevated text-emerald-600 dark:text-emerald-400 hover:bg-emerald-500/15 transition-all cursor-pointer"
          >
            ✕ Clear All Filters ({centuryCandidates.length} Available)
          </button>
        </div>
      ) : centuryViewMode === 'table' ? (
        /* ── HIGH-DENSITY TABULAR VIEW ──────────────────────────────── */
        <div className="rounded-xl border border-border bg-surface overflow-hidden shadow-card">
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="border-b border-border bg-panel text-[10px] font-mono text-muted uppercase tracking-wider">
                  {renderCenturyHeader('symbol', 'Symbol / MCap', 'left', 'px-3')}
                  {renderCenturyHeader('century_score', 'Score', 'center')}
                  {renderCenturyHeader('total_projected_multiple', '10Y Multiple', 'center')}
                  {renderCenturyHeader('forecast_pat_cagr_pct', 'Engine 1: PAT CAGR', 'left')}
                  {renderCenturyHeader('current_pe', 'Engine 2: P/E Re-rating', 'left')}
                  {renderCenturyHeader('ltp', 'LTP & Fair Value', 'left')}
                  {renderCenturyHeader('action_directive', 'Anti-FOMO State', 'left')}
                  <th className="py-2 px-2 text-left font-mono">Key Catalysts</th>
                  <th className="py-2 px-3 text-right text-muted font-mono">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/60 font-mono">
                {filteredCenturyCandidates.map((c) => {
                  const te = c.twin_engines || {}
                  const af = c.anti_fomo || {}
                  const is100x = (c.compounder_tier === '100X_CENTURY' || c.compounder_tier === '1000X_POTENTIAL')
                  const levels = resolveCandidateRiskLevels(c)
                  return (
                    <tr
                      key={c.symbol}
                      className="hover:bg-emerald-500/[0.04] dark:hover:bg-white/[0.04] transition-all group cursor-pointer"
                      onClick={() => openDecisionDrawer({
                        symbol: c.symbol,
                        name: c.symbol,
                        sector: 'Century Compounder',
                        ltp: c.ltp,
                        inflection_score: c.century_score,
                        primary_archetype: 'STAGE_1_TO_2_EXPANSION',
                        entry_price: levels.entry_price,
                        stop_loss: levels.stop_loss,
                        target_1: levels.target_1,
                        target_2: levels.target_2,
                        target_moonshot: levels.target_moonshot,
                        risk_reward_ratio: levels.risk_reward_ratio,
                      })}
                    >
                      {/* Symbol / MCap */}
                      <td className="py-2 px-3">
                        <div className="flex items-center gap-2">
                          <span className="text-base">{is100x ? '💎' : '🚀'}</span>
                          <div>
                            <div className="flex items-center gap-1.5 flex-wrap">
                              <span className="font-bold text-text text-xs group-hover:text-emerald-600 dark:group-hover:text-emerald-400 transition-colors">
                                {c.symbol}
                              </span>
                              <span className={`text-[10px] font-bold px-1.5 py-0.2 rounded border uppercase font-mono ${
                                is100x
                                  ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
                                  : 'bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30'
                              }`}>
                                {c.compounder_tier || 'COMPOUNDER'}
                              </span>
                            </div>
                            <div className="text-[10px] text-muted font-sans mt-0.5">
                              MCap: ₹{te.current_market_cap_cr ? te.current_market_cap_cr.toLocaleString() : '—'} Cr
                            </div>
                          </div>
                        </div>
                      </td>

                      {/* Score */}
                      <td className="py-2 px-2 text-center">
                        <span className={`inline-flex items-center justify-center font-bold px-2 py-0.5 rounded text-[11px] font-mono ${
                          c.century_score >= 80
                            ? 'bg-emerald-500/20 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30'
                            : c.century_score >= 65
                            ? 'bg-amber-500/20 text-amber-600 dark:text-amber-400 border border-amber-500/30'
                            : 'bg-panel text-text border border-border'
                        }`}>
                          {c.century_score}/100
                        </span>
                      </td>

                      {/* 10Y Multiple */}
                      <td className="py-2 px-2 text-center">
                        <div className="font-black text-sm text-emerald-600 dark:text-emerald-400">
                          {te.total_projected_multiple}x
                        </div>
                        <div className="text-[11px] text-muted font-mono">
                          ➔ ₹{te.target_market_cap_cr ? (te.target_market_cap_cr / 1000).toFixed(1) + 'k' : '—'} Cr
                        </div>
                      </td>

                      {/* Engine 1: PAT CAGR */}
                      <td className="py-2 px-2">
                        <div className="font-bold text-text text-xs">
                          +{te.forecast_pat_cagr_pct}% <span className="text-[10px] font-normal text-muted">CAGR</span>
                        </div>
                        <div className="text-[10px] text-muted">
                          {te.pat_expansion_multiple}x 10Y PAT
                        </div>
                      </td>

                      {/* Engine 2: P/E Expansion */}
                      <td className="py-2 px-2">
                        <div className="font-bold text-amber-600 dark:text-amber-400 text-xs">
                          {te.current_pe}x ➔ {te.projected_terminal_pe}x
                        </div>
                        <div className="text-[10px] text-muted">
                          {te.pe_expansion_multiple}x Re-rating
                        </div>
                      </td>

                      {/* LTP & Fair Value */}
                      <td className="py-2 px-2">
                        <div className="font-bold text-text text-xs">
                          ₹{c.ltp?.toLocaleString() || '—'}
                        </div>
                        <div className="text-[10px] text-muted" title="Fair Value Accumulation Zone">
                          FV: ₹{af.accumulate_low} – ₹{af.accumulate_high}
                        </div>
                      </td>

                      {/* Anti-FOMO State */}
                      <td className="py-2 px-2">
                        <span className={`inline-block text-[10.5px] font-bold px-2 py-0.5 rounded font-mono ${
                          af.action_directive === 'ACCUMULATE_FAIR_VALUE'
                            ? 'bg-emerald-500/20 text-emerald-600 dark:text-emerald-400 border border-emerald-500/30'
                            : af.action_directive === 'WAIT_FOR_PULLBACK'
                            ? 'bg-rose-500/20 text-rose-600 dark:text-rose-400 border border-rose-500/30'
                            : 'bg-amber-500/20 text-amber-600 dark:text-amber-400 border border-amber-500/30'
                        }`}>
                          {af.action_directive === 'ACCUMULATE_FAIR_VALUE'
                            ? '🟢 Accumulate FV'
                            : af.action_directive === 'WAIT_FOR_PULLBACK'
                            ? '🔴 Wait Pullback'
                            : '🟡 Stalk Pivot'}
                        </span>
                        <div className="text-[11px] text-rose-500/90 mt-0.5">
                          Ceiling: ₹{af.no_chase_boundary}
                        </div>
                      </td>

                      {/* Key Catalysts */}
                      <td className="py-2 px-2">
                        <div className="flex flex-wrap gap-1 max-w-xs font-sans">
                          {(c.catalyst_badges || []).slice(0, 2).map((b, i) => (
                            <span
                              key={i}
                              className="text-[11px] font-semibold px-1.5 py-0.5 rounded bg-elevated border border-border text-text font-mono truncate max-w-[130px]"
                              title={b}
                            >
                              {b}
                            </span>
                          ))}
                          {(c.catalyst_badges || []).length > 2 && (
                            <span className="text-[11px] text-muted font-mono self-center">
                              +{c.catalyst_badges.length - 2}
                            </span>
                          )}
                        </div>
                      </td>

                      {/* Actions */}
                      <td className="py-2 px-3 text-right" onClick={(e) => e.stopPropagation()}>
                        <div className="flex items-center justify-end gap-1.5">
                          <button
                            type="button"
                            onClick={() => {
                              const levels = resolveCandidateRiskLevels(c)
                              handleAddToIncubation({
                                symbol: c.symbol,
                                name: c.symbol,
                                sector: 'Quality Microcap',
                                horizon: 'LONG_TERM',
                                cycle_state: 'STAGE_1_ACCUMULATION',
                                eta_days: 15,
                                eta_label: 'Stage 1 Base',
                                entry_price: levels.entry_price,
                                ltp: c.ltp,
                                stop_loss: levels.stop_loss,
                                target_1: levels.target_1,
                                target_2: levels.target_2,
                                target_moonshot: levels.target_moonshot,
                                risk_reward_ratio: levels.risk_reward_ratio,
                                inflection_score: c.century_score,
                                primary_archetype: 'STAGE_1_TO_2_EXPANSION',
                                catalyst_badges: c.catalyst_badges || [],
                                catalyst_summary: c.summary,
                              })
                            }}
                            className="p-1 px-1.5 rounded-lg border border-purple-500/40 bg-purple-500/10 text-[10px] font-bold text-purple-600 dark:text-purple-400 hover:bg-purple-500/20 transition-all cursor-pointer"
                            title="Retain in Incubation Pipeline"
                          >
                            📌
                          </button>

                          <button
                            type="button"
                            onClick={() => {
                              if (onOpenOrderTicket) {
                                const waitPullback = af.action_directive === 'WAIT_FOR_PULLBACK'
                                onOpenOrderTicket({
                                  symbol: c.symbol,
                                  exchange: 'NSE',
                                  price: waitPullback ? (af.pullback_limit_entry || af.accumulate_low || c.ltp) : (af.accumulate_low || c.ltp),
                                  orderType: waitPullback ? 'LIMIT' : undefined,
                                  stopLoss: af.invalidation_stop,
                                  target: (af.fair_value_anchor || c.ltp) * 2.0,
                                  target2: (af.fair_value_anchor || c.ltp) * 4.0,
                                  targetMoonshot: (af.fair_value_anchor || c.ltp) * 10.0,
                                  _priceSource: waitPullback ? 'ANTI_FOMO_PULLBACK_LIMIT' : 'FAIR_VALUE_POC',
                                })
                              }
                            }}
                            className={`px-2.5 py-1 rounded-lg border text-xs font-bold transition-all cursor-pointer whitespace-nowrap shadow-xs ${
                              af.action_directive === 'WAIT_FOR_PULLBACK'
                                ? 'border-amber-500/40 bg-amber-500/15 text-amber-700 dark:text-amber-300 hover:bg-amber-500/25'
                                : 'border-emerald-500/40 bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 hover:bg-emerald-500/30'
                            }`}
                            title={af.action_directive === 'WAIT_FOR_PULLBACK' ? 'Overextended: place limit order at Pullback Level (No FOMO)' : 'Stage limit accumulation order at Fair Value'}
                          >
                            {af.action_directive === 'WAIT_FOR_PULLBACK' ? '⏳ Limit' : '⚡ Buy'}
                          </button>
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
      ) : (
        /* ── CONDENSED CARDS MATRIX VIEW ────────────────────────────── */
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
          {filteredCenturyCandidates.map((c) => {
            const te = c.twin_engines || {}
            const af = c.anti_fomo || {}
            const is100x = (c.compounder_tier === '100X_CENTURY' || c.compounder_tier === '1000X_POTENTIAL')
            return (
              <div
                key={c.symbol}
                className="rounded-xl border border-border bg-surface p-3.5 space-y-2.5 shadow-card hover:border-emerald-500/40 transition-all"
              >
                {/* Card Header */}
                <div className="flex items-start justify-between">
                  <div>
                    <div className="flex items-center gap-2">
                      <span className="font-bold text-base text-text">{c.symbol}</span>
                      <span className="text-xs font-mono text-muted">₹{c.ltp}</span>
                      <span className={`text-[10px] font-bold px-2 py-0.5 rounded border uppercase font-mono ${
                        is100x
                          ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30'
                          : 'bg-purple-500/15 text-purple-700 dark:text-purple-300 border-purple-500/30'
                      }`}>
                        {c.compounder_tier}
                      </span>
                    </div>
                    <p className="text-[11px] text-muted font-ui mt-0.5">
                      Current MCap: ₹{te.current_market_cap_cr ? te.current_market_cap_cr.toLocaleString() : '—'} Cr • Current P/E: {te.current_pe}x
                    </p>
                  </div>

                  <div className="text-right">
                    <div className="flex items-center justify-end gap-1">
                      <span className="text-xl font-black text-emerald-600 dark:text-emerald-400 font-mono">
                        {te.total_projected_multiple}x
                      </span>
                    </div>
                    <span className="text-[11px] text-muted font-mono uppercase">
                      Projected 10Y Multiple
                    </span>
                  </div>
                </div>

                {/* Twin Engines Breakdown */}
                <div className="grid grid-cols-2 gap-2 text-xs font-mono p-2 rounded-lg bg-panel border border-border">
                  <div>
                    <span className="text-[10.5px] text-muted font-ui block">ENGINE 1: PAT EXPANSION</span>
                    <span className="font-bold text-text">
                      {te.pat_expansion_multiple}x ({te.forecast_pat_cagr_pct}% CAGR)
                    </span>
                  </div>
                  <div>
                    <span className="text-[10.5px] text-muted font-ui block">ENGINE 2: P/E RE-RATING</span>
                    <span className="font-bold text-amber-600 dark:text-amber-400">
                      {te.pe_expansion_multiple}x ({te.current_pe}x ➔ {te.projected_terminal_pe}x)
                    </span>
                  </div>
                </div>

                {/* Badges */}
                <div className="flex flex-wrap gap-1 font-ui">
                  {c.catalyst_badges?.map((b, i) => (
                    <span
                      key={i}
                      className="text-[11px] font-semibold px-2 py-0.5 rounded bg-elevated border border-border text-text font-mono"
                    >
                      {b}
                    </span>
                  ))}
                </div>

                {/* Anti-FOMO Execution Box */}
                <div className="p-2.5 rounded-lg border border-border/80 bg-surface/80 space-y-1.5">
                  <div className="flex items-center justify-between font-ui">
                    <span className="text-[10px] font-bold text-text flex items-center gap-1">
                      <span>🛡️</span>
                      <span>Anti-FOMO Accumulation Blueprint</span>
                    </span>
                    <span className={`text-[10.5px] font-bold px-2 py-0.5 rounded font-mono ${
                      af.action_directive === 'ACCUMULATE_FAIR_VALUE'
                        ? 'bg-emerald-500/20 text-emerald-600 dark:text-emerald-400'
                        : af.action_directive === 'WAIT_FOR_PULLBACK'
                        ? 'bg-rose-500/20 text-rose-600 dark:text-rose-400'
                        : 'bg-amber-500/20 text-amber-600 dark:text-amber-400'
                    }`}>
                      {af.action_directive}
                    </span>
                  </div>

                  <div className="grid grid-cols-3 gap-2 text-xs font-mono">
                    <div>
                      <span className="text-[11px] text-muted font-ui block">FAIR VALUE ZONE</span>
                      <span className="font-bold text-text">
                        ₹{af.accumulate_low} – ₹{af.accumulate_high}
                      </span>
                    </div>
                    <div>
                      <span className="text-[11px] text-rose-500 font-ui block">NO CHASE CEILING</span>
                      <span className="font-bold text-rose-600 dark:text-rose-400">
                        ₹{af.no_chase_boundary}
                      </span>
                    </div>
                    <div>
                      <span className="text-[11px] text-cyan-600 dark:text-cyan-400 font-ui block">PULLBACK LIMIT</span>
                      <span className="font-bold text-cyan-600 dark:text-cyan-400">
                        ₹{af.pullback_limit_entry}
                      </span>
                    </div>
                  </div>
                </div>

                {/* Action Buttons */}
                <div className="flex items-center justify-between pt-1">
                  <div className="flex items-center gap-1.5">
                    <span className="text-[10.5px] font-mono text-muted">
                      Score: <strong className="text-text">{c.century_score}/100</strong>
                    </span>
                  </div>

                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        const levels = resolveCandidateRiskLevels(c)
                        handleAddToIncubation({
                          symbol: c.symbol,
                          name: c.symbol,
                          sector: 'Quality Microcap',
                          horizon: 'LONG_TERM',
                          cycle_state: 'STAGE_1_ACCUMULATION',
                          eta_days: 15,
                          eta_label: 'Stage 1 Base',
                          entry_price: levels.entry_price,
                          ltp: c.ltp,
                          stop_loss: levels.stop_loss,
                          target_1: levels.target_1,
                          target_2: levels.target_2,
                          target_moonshot: levels.target_moonshot,
                          risk_reward_ratio: levels.risk_reward_ratio,
                          inflection_score: c.century_score,
                          primary_archetype: 'STAGE_1_TO_2_EXPANSION',
                          catalyst_badges: c.catalyst_badges || [],
                          catalyst_summary: c.summary,
                        })
                      }}
                      className="px-2.5 py-1 rounded-lg border border-purple-500/40 bg-purple-500/15 text-xs font-semibold text-purple-600 dark:text-purple-400 hover:bg-purple-500/25 transition-all cursor-pointer flex items-center gap-1"
                      title="Retain in Incubation Pipeline"
                    >
                      <span>📌</span>
                      <span>Retain</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => {
                        if (onOpenOrderTicket) {
                          onOpenOrderTicket({
                            symbol: c.symbol,
                            exchange: 'NSE',
                            price: af.accumulate_low || c.ltp,
                            stopLoss: af.invalidation_stop,
                            target: (af.fair_value_anchor || c.ltp) * 2.0,
                            target2: (af.fair_value_anchor || c.ltp) * 4.0,
                            targetMoonshot: (af.fair_value_anchor || c.ltp) * 10.0,
                            _priceSource: 'FAIR_VALUE_POC',
                          })
                        }
                      }}
                      className="px-3 py-1 rounded-lg border border-emerald-500/30 bg-emerald-500/15 text-xs font-bold text-emerald-700 dark:text-emerald-300 hover:bg-emerald-500/25 transition-all cursor-pointer flex items-center gap-1"
                    >
                      <span>⚡</span>
                      <span>Accumulate</span>
                    </button>
                  </div>
                </div>
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
