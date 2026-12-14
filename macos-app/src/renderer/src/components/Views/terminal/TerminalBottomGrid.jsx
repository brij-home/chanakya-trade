export default function TerminalBottomGrid({
  absorptionPct,
  data,
  diiStreak,
  diiVal,
  fiiStreak,
  fiiVal,
  flows,
  netTotal,
  sectorViewMode,
  sectors,
  selectedSymbol,
  sendDraft,
  setSectorViewMode,
  timeframe,
}) {
  return (
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
    {/* Card 1: Institutional Flows & Flow Intelligence (3 Cols) */}
    <div className="lg:col-span-3 bg-panel border border-border/80 rounded-2xl p-3.5 shadow-sm space-y-2.5 flex flex-col justify-between group hover:border-amber/40 transition-all">
      <div className="space-y-2.5">
        {/* Header with Regime Tag */}
        <div className="flex items-center justify-between border-b border-border/50 pb-2">
          <span className="text-xs font-bold uppercase tracking-wider text-muted flex items-center gap-1.5">
            <span>🌊</span> INSTITUTIONAL FLOWS
          </span>
          <span
            className={`text-[11px] font-bold px-2 py-0.5 rounded-full border font-mono ${
              flows?.regime === 'DII_ABSORPTION'
                ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                : flows?.regime === 'TWIN_BUYING'
                ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
                : flows?.regime === 'TWIN_SELLING'
                ? 'bg-rose-500/15 border-rose-500/30 text-rose-400'
                : 'bg-amber/15 border-amber/30 text-amber'
            }`}
          >
            {flows?.regime === 'DII_ABSORPTION'
              ? `🛡️ DII ABSORPTION`
              : flows?.regime === 'TWIN_BUYING'
              ? `🚀 TWIN INFLOW`
              : flows?.regime_label || (flows ? 'DLY CASH' : 'AWAITING')}
          </span>
        </div>

        {/* Net Total Hero Inflow/Outflow */}
        <div className="bg-surface/80 p-2.5 rounded-xl border border-border/50">
          <div className="flex items-center justify-between">
            <span className="text-muted text-[11px]">Net Institutional Flow</span>
            <span className={`font-bold font-mono text-sm ${netTotal != null ? (netTotal >= 0 ? 'text-emerald-400' : 'text-rose-400') : 'text-muted'}`}>
              {netTotal != null
                ? `${netTotal >= 0 ? '+' : ''}₹${Math.abs(Math.round(netTotal)).toLocaleString('en-IN')} Cr`
                : '—'}
            </span>
          </div>
          <div className="text-[10px] text-muted flex items-center justify-between mt-1 pt-1 border-t border-border/30">
            <span>Combined FII + DII</span>
            <span className={netTotal != null ? (netTotal >= 0 ? 'text-emerald-400 font-medium' : 'text-rose-400 font-medium') : 'text-muted'}>
              {netTotal != null ? (netTotal >= 0 ? '🟢 Net Cash Inflow' : '🔴 Net Cash Outflow') : 'Awaiting EOD Filing'}
            </span>
          </div>
        </div>

        {/* FII & DII Breakdown with Streaks */}
        <div className="grid grid-cols-2 gap-2 text-xs font-mono">
          <div className="bg-surface/80 p-2 rounded-xl border border-border/50">
            <div className="flex items-center justify-between text-[10px] text-muted">
              <span>FII Net</span>
              {fiiStreak != null && (
                <span
                  className={`text-[11px] px-1 rounded ${
                    fiiVal >= 0 ? 'text-emerald-400 bg-emerald-500/10' : 'text-rose-400 bg-rose-500/10'
                  }`}
                >
                  {fiiStreak < 0 ? `${Math.abs(fiiStreak)}d Sell` : `${fiiStreak}d Buy`}
                </span>
              )}
            </div>
            <div className={`font-bold mt-1 text-[13px] ${fiiVal != null ? (fiiVal >= 0 ? 'text-emerald-400' : 'text-rose-400') : 'text-muted'}`}>
              {fiiVal != null ? `${fiiVal >= 0 ? '+' : ''}₹${Math.round(fiiVal).toLocaleString('en-IN')} Cr` : '—'}
            </div>
          </div>

          <div className="bg-surface/80 p-2 rounded-xl border border-border/50">
            <div className="flex items-center justify-between text-[10px] text-muted">
              <span>DII Net</span>
              {diiStreak != null && (
                <span
                  className={`text-[11px] px-1 rounded ${
                    diiVal >= 0 ? 'text-emerald-400 bg-emerald-500/10' : 'text-rose-400 bg-rose-500/10'
                  }`}
                >
                  {diiStreak > 0 ? `${diiStreak}d Buy` : `${Math.abs(diiStreak)}d Sell`}
                </span>
              )}
            </div>
            <div className={`font-bold mt-1 text-[13px] ${diiVal != null ? (diiVal >= 0 ? 'text-emerald-400' : 'text-rose-400') : 'text-muted'}`}>
              {diiVal != null ? `${diiVal >= 0 ? '+' : ''}₹${Math.round(diiVal).toLocaleString('en-IN')} Cr` : '—'}
            </div>
          </div>
        </div>

        {/* DII Absorption Rate & Progress Bar */}
        {absorptionPct > 0 && fiiVal < 0 && (
          <div className="bg-surface/80 p-2 rounded-xl border border-border/50 space-y-1 text-xs">
            <div className="flex items-center justify-between text-[10px] font-mono">
              <span className="text-muted">DII Absorption Ratio</span>
              <span className="font-bold text-emerald-400">{absorptionPct}%</span>
            </div>
            <div className="w-full bg-surface h-1.5 rounded-full overflow-hidden border border-border/40">
              <div
                className={`h-full rounded-full transition-all duration-500 ${
                  absorptionPct >= 100 ? 'bg-emerald-400' : absorptionPct >= 60 ? 'bg-amber' : 'bg-rose-400'
                }`}
                style={{ width: `${Math.min(100, (absorptionPct / 200) * 100)}%` }}
              />
            </div>
            <div className="text-[11px] text-muted font-sans">
              {absorptionPct >= 100
                ? '🛡️ Domestic institutions absorbed all foreign outflows'
                : '⚠️ Foreign selling exceeding domestic absorption'}
            </div>
          </div>
        )}

        {/* Strategic Takeaway / Rationale */}
        <div className="bg-amber/10 border border-amber/25 rounded-xl p-2 text-[11px] font-sans leading-relaxed text-text/90">
          <span className="text-amber font-bold text-[10px] uppercase tracking-wide block mb-0.5">
            💡 Institutional Takeaway
          </span>
          <p className="line-clamp-2 text-muted text-[10.5px]">
            {flows?.signal_reason || flows?.verdict || 'Provisional institutional figures are published by NSE daily after 18:00 IST. Awaiting EOD filing.'}
          </p>
        </div>
      </div>

      <button
        onClick={() => sendDraft('flows')}
        className="w-full mt-2 py-1 px-2 rounded-lg bg-surface hover:bg-elevated border border-border/60 hover:border-amber/50 text-[10px] font-mono text-muted hover:text-amber transition-all cursor-pointer flex items-center justify-center gap-1"
        title="Inspect 10-day historical flows breakdown, trends and F&O data"
      >
        <span>📊 Detailed Flow Timeline</span>
        <span>→</span>
      </button>
    </div>

    {/* Card 2: Multi-Timeframe Technical Confluence (4 Cols) */}
    <div className="lg:col-span-4 bg-panel border border-border/80 rounded-2xl p-4 shadow-sm space-y-2.5">
      <div className="flex items-center justify-between border-b border-border/50 pb-2">
        <span className="text-xs font-bold uppercase tracking-wider text-muted flex items-center gap-1.5">
          <span>⚡</span> MULTI-TF CONFLUENCE
        </span>
        <div className="flex items-center gap-1.5">
          {data?.multi_tf?.stance && (
            <span className="text-[10px] font-mono text-muted hidden sm:inline">
              {data.multi_tf.stance}
            </span>
          )}
          <span className={`text-[10px] font-bold font-mono px-2 py-0.5 rounded-full border ${
            data?.multi_tf?.confluence_score >= 60
              ? 'bg-emerald-500/15 border-emerald-500/30 text-emerald-400'
              : data?.multi_tf?.confluence_score <= 35
              ? 'bg-rose-500/15 border-rose-500/30 text-rose-400'
              : 'bg-amber/15 border-amber/30 text-amber'
          }`}>
            {data?.multi_tf?.confluence_score != null ? `${data.multi_tf.confluence_score}% CONFLUENCE` : 'CONFLUENCE UNAVAILABLE'}
          </span>
        </div>
      </div>

      <div className="space-y-1.5 text-xs font-mono">
        {(data?.multi_tf?.timeframes || []).map((tfItem) => {
          const isBull = tfItem.bias === 'BULLISH'
          const isBear = tfItem.bias === 'BEARISH'
          return (
            <div
              key={tfItem.tf}
              className="bg-surface/80 p-2 rounded-xl border border-border/50 flex items-center justify-between gap-2"
            >
              <div className="flex items-center gap-2">
                <span className="font-bold text-text bg-elevated px-1.5 py-0.5 rounded text-[11px] border border-border/60">
                  {tfItem.tf}
                </span>
                <div>
                  <span className="font-semibold text-text text-xs block">{tfItem.signal || 'Analysis Pending'}</span>
                  <span className="text-[10px] text-muted">{tfItem.key_level || '—'}</span>
                </div>
              </div>

              <div className="text-right">
                <span className={`text-[10px] font-bold px-1.5 py-0.2 rounded ${
                  isBull ? 'text-emerald-400 bg-emerald-500/10' : isBear ? 'text-rose-400 bg-rose-500/10' : 'text-amber bg-amber/10'
                }`}>
                  {tfItem.bias || 'NEUTRAL'}
                </span>
                <span className="text-[10px] text-muted block font-mono">
                  {tfItem.rsi != null && Number(tfItem.rsi) > 0 ? `RSI ${Number(tfItem.rsi).toFixed(1)}` : 'RSI —'}
                </span>
              </div>
            </div>
          )
        })}
        {(!data?.multi_tf?.timeframes || data.multi_tf.timeframes.length === 0) && (
          <p className="rounded-xl border border-border/50 bg-surface/80 p-3 text-[11px] text-muted">Verified multi-timeframe data is unavailable for {selectedSymbol}.</p>
        )}
        {data?.multi_tf?.recommendation && (
          <div className="bg-surface/90 border border-border/60 rounded-xl p-2 text-[10.5px] font-sans leading-relaxed text-muted">
            <span className="font-semibold text-text">💡 Synthesis: </span>
            {data.multi_tf.recommendation}
          </div>
        )}
      </div>
    </div>

    {/* Card 3: Sector Relative Rotation Graph (RRG) Matrix (5 Cols) */}
    <div className="lg:col-span-5 bg-panel border border-border/80 rounded-2xl p-4 shadow-sm space-y-2.5">
      <div className="flex items-center justify-between border-b border-border/50 pb-2">
        <span className="text-xs font-bold uppercase tracking-wider text-muted flex items-center gap-1.5">
          <span>🌐</span> SECTOR RRG MOMENTUM MATRIX
        </span>
        <div className="flex items-center gap-1 bg-surface rounded-lg p-0.5 border border-border/60 text-[10px]">
          <button
            onClick={() => setSectorViewMode('2D')}
            className={`px-2 py-0.5 rounded font-bold transition-all cursor-pointer ${
              sectorViewMode === '2D' ? 'bg-amber text-black' : 'text-muted'
            }`}
          >
            2D Grid
          </button>
          <button
            onClick={() => setSectorViewMode('LIST')}
            className={`px-2 py-0.5 rounded font-bold transition-all cursor-pointer ${
              sectorViewMode === 'LIST' ? 'bg-amber text-black' : 'text-muted'
            }`}
          >
            List
          </button>
        </div>
      </div>

      {/* RRG Quadrant Grid or List View */}
      {sectorViewMode === '2D' ? (
        <div className="grid grid-cols-2 gap-2 text-xs font-mono">
          {/* LEADING (Top Right) */}
          <div className="bg-emerald-500/10 border border-emerald-500/30 rounded-xl p-2.5 space-y-1.5">
            <span className="text-[10px] font-bold text-emerald-400 uppercase tracking-wider block flex items-center justify-between">
              <span>🟢 LEADING</span>
              <span className="text-[11px] text-muted">RS &gt; 100, Mom &gt; 100</span>
            </span>
            <div className="space-y-1">
              {(() => {
                const items = sectors.filter((s) => s.quadrant === 'LEADING' || (s.rs_ratio >= 100 && s.rs_momentum >= 100))
                const displayItems = items.slice(0, 3)
                if (displayItems.length === 0) {
                  return <span className="text-[10px] text-muted block py-1 font-mono">None in this quadrant</span>
                }
                return displayItems.map((s, idx) => {
                  const cleanName = (s.name || s.code || '').replace(/^NIFTY\s*/i, '').trim()
                  return (
                    <button
                      key={idx}
                      onClick={() => window.dispatchEvent(new CustomEvent('open-sector-drilldown', { detail: { sector: cleanName } }))}
                      className="w-full flex items-center justify-between text-[11px] p-1 rounded-lg hover:bg-emerald-500/20 border border-transparent hover:border-emerald-500/40 transition-all cursor-pointer group text-left"
                      title={`Click to drill down on ${cleanName} constituent stocks & metrics`}
                    >
                      <span className="font-bold text-text group-hover:text-emerald-300 transition-colors truncate">
                        {cleanName}
                      </span>
                      <div className="flex items-center gap-1 font-mono shrink-0">
                        <span className="text-emerald-400 font-semibold">{s.rs_ratio ? s.rs_ratio.toFixed(1) : '—'}</span>
                        <span className="text-[10px] text-muted group-hover:text-emerald-300 transition-colors">→</span>
                      </div>
                    </button>
                  )
                })
              })()}
            </div>
          </div>

          {/* IMPROVING (Bottom Right) */}
          <div className="bg-cyan-500/10 border border-cyan-500/30 rounded-xl p-2.5 space-y-1.5">
            <span className="text-[10px] font-bold text-cyan-400 uppercase tracking-wider block flex items-center justify-between">
              <span>🔵 IMPROVING</span>
              <span className="text-[11px] text-muted">Mom &gt; 100</span>
            </span>
            <div className="space-y-1">
              {(() => {
                const items = sectors.filter((s) => s.quadrant === 'IMPROVING' || (s.rs_ratio < 100 && s.rs_momentum >= 100))
                const displayItems = items.slice(0, 3)
                if (displayItems.length === 0) {
                  return <span className="text-[10px] text-muted block py-1 font-mono">None in this quadrant</span>
                }
                return displayItems.map((s, idx) => {
                  const cleanName = (s.name || s.code || '').replace(/^NIFTY\s*/i, '').trim()
                  return (
                    <button
                      key={idx}
                      onClick={() => window.dispatchEvent(new CustomEvent('open-sector-drilldown', { detail: { sector: cleanName } }))}
                      className="w-full flex items-center justify-between text-[11px] p-1 rounded-lg hover:bg-cyan-500/20 border border-transparent hover:border-cyan-500/40 transition-all cursor-pointer group text-left"
                      title={`Click to drill down on ${cleanName} constituent stocks & metrics`}
                    >
                      <span className="font-bold text-text group-hover:text-cyan-300 transition-colors truncate">
                        {cleanName}
                      </span>
                      <div className="flex items-center gap-1 font-mono shrink-0">
                        <span className="text-cyan-400 font-semibold">{s.rs_ratio ? s.rs_ratio.toFixed(1) : '—'}</span>
                        <span className="text-[10px] text-muted group-hover:text-cyan-300 transition-colors">→</span>
                      </div>
                    </button>
                  )
                })
              })()}
            </div>
          </div>

          {/* WEAKENING (Top Left) */}
          <div className="bg-amber/10 border border-amber/30 rounded-xl p-2.5 space-y-1.5">
            <span className="text-[10px] font-bold text-amber uppercase tracking-wider block flex items-center justify-between">
              <span>🟡 WEAKENING</span>
              <span className="text-[11px] text-muted">Mom &lt; 100</span>
            </span>
            <div className="space-y-1">
              {(() => {
                const items = sectors.filter((s) => s.quadrant === 'WEAKENING' || (s.rs_ratio >= 100 && s.rs_momentum < 100))
                const displayItems = items.slice(0, 3)
                if (displayItems.length === 0) {
                  return <span className="text-[10px] text-muted block py-1 font-mono">None in this quadrant</span>
                }
                return displayItems.map((s, idx) => {
                  const cleanName = (s.name || s.code || '').replace(/^NIFTY\s*/i, '').trim()
                  return (
                    <button
                      key={idx}
                      onClick={() => window.dispatchEvent(new CustomEvent('open-sector-drilldown', { detail: { sector: cleanName } }))}
                      className="w-full flex items-center justify-between text-[11px] p-1 rounded-lg hover:bg-amber/20 border border-transparent hover:border-amber/40 transition-all cursor-pointer group text-left"
                      title={`Click to drill down on ${cleanName} constituent stocks & metrics`}
                    >
                      <span className="font-bold text-text group-hover:text-amber transition-colors truncate">
                        {cleanName}
                      </span>
                      <div className="flex items-center gap-1 font-mono shrink-0">
                        <span className="text-amber font-semibold">{s.rs_ratio ? s.rs_ratio.toFixed(1) : '—'}</span>
                        <span className="text-[10px] text-muted group-hover:text-amber transition-colors">→</span>
                      </div>
                    </button>
                  )
                })
              })()}
            </div>
          </div>

          {/* LAGGING (Bottom Left) */}
          <div className="bg-rose-500/10 border border-rose-500/30 rounded-xl p-2.5 space-y-1.5">
            <span className="text-[10px] font-bold text-rose-400 uppercase tracking-wider block flex items-center justify-between">
              <span>🔴 LAGGING</span>
              <span className="text-[11px] text-muted">RS &lt; 100, Mom &lt; 100</span>
            </span>
            <div className="space-y-1">
              {(() => {
                const items = sectors.filter((s) => s.quadrant === 'LAGGING' || (s.rs_ratio < 100 && s.rs_momentum < 100))
                const displayItems = items.slice(0, 3)
                if (displayItems.length === 0) {
                  return <span className="text-[10px] text-muted block py-1 font-mono">None in this quadrant</span>
                }
                return displayItems.map((s, idx) => {
                  const cleanName = (s.name || s.code || '').replace(/^NIFTY\s*/i, '').trim()
                  return (
                    <button
                      key={idx}
                      onClick={() => window.dispatchEvent(new CustomEvent('open-sector-drilldown', { detail: { sector: cleanName } }))}
                      className="w-full flex items-center justify-between text-[11px] p-1 rounded-lg hover:bg-rose-500/20 border border-transparent hover:border-rose-500/40 transition-all cursor-pointer group text-left"
                      title={`Click to drill down on ${cleanName} constituent stocks & metrics`}
                    >
                      <span className="font-bold text-text group-hover:text-rose-300 transition-colors truncate">
                        {cleanName}
                      </span>
                      <div className="flex items-center gap-1 font-mono shrink-0">
                        <span className="text-rose-400 font-semibold">{s.rs_ratio ? s.rs_ratio.toFixed(1) : '—'}</span>
                        <span className="text-[10px] text-muted group-hover:text-rose-300 transition-colors">→</span>
                      </div>
                    </button>
                  )
                })
              })()}
            </div>
          </div>
        </div>
      ) : (
        /* Structured List View */
        <div className="space-y-1.5 text-xs font-mono max-h-[148px] overflow-y-auto pr-1">
          {sectors.length === 0 ? (
            <p className="text-muted text-[11px] p-3 text-center">Sector rotation metrics are computing from 250D benchmark relative strength.</p>
          ) : (
            sectors.map((s, idx) => {
              const quad = s.quadrant || (s.rs_ratio >= 100 && s.rs_momentum >= 100 ? 'LEADING' : s.rs_ratio < 100 && s.rs_momentum >= 100 ? 'IMPROVING' : s.rs_ratio >= 100 ? 'WEAKENING' : 'LAGGING')
              const isLeading = quad === 'LEADING'
              const isImproving = quad === 'IMPROVING'
              const isWeakening = quad === 'WEAKENING'
              const badgeColor = isLeading
                ? 'text-emerald-400 bg-emerald-500/15 border-emerald-500/30'
                : isImproving
                ? 'text-cyan-400 bg-cyan-500/15 border-cyan-500/30'
                : isWeakening
                ? 'text-amber bg-amber/15 border-amber/30'
                : 'text-rose-400 bg-rose-500/15 border-rose-500/30'
              const badgeIcon = isLeading ? '🟢' : isImproving ? '🔵' : isWeakening ? '🟡' : '🔴'
              const cleanName = (s.name || s.symbol || s.code || '').replace(/^NIFTY\s*/i, '').trim()

              return (
                <div
                  key={idx}
                  onClick={() => window.dispatchEvent(new CustomEvent('open-sector-drilldown', { detail: { sector: cleanName } }))}
                  className="flex items-center justify-between p-2 rounded-xl bg-surface/80 border border-border/50 hover:border-amber/40 hover:bg-elevated transition-all cursor-pointer group"
                  title={`Click to drill down on ${cleanName}`}
                >
                  <div className="flex items-center gap-2">
                    <span className="text-xs">{badgeIcon}</span>
                    <span className="font-bold text-text group-hover:text-amber transition-colors">
                      {cleanName || 'SECTOR'}
                    </span>
                    <span className={`text-[11px] font-bold px-1.5 py-0.2 rounded border ${badgeColor}`}>
                      {quad}
                    </span>
                  </div>
                  <div className="flex items-center gap-3 font-mono">
                    <span className="text-[10px] text-muted">
                      RS: <strong className="text-text">{s.rs_ratio ? s.rs_ratio.toFixed(1) : '100.0'}</strong>
                    </span>
                    <span className="text-[10px] text-muted">
                      Mom: <strong className="text-text">{s.rs_momentum ? s.rs_momentum.toFixed(1) : '100.0'}</strong>
                    </span>
                    <span className="text-amber text-xs group-hover:translate-x-0.5 transition-transform">→</span>
                  </div>
                </div>
              )
            })
          )}
        </div>
      )}
    </div>
  </div>
  )
}
