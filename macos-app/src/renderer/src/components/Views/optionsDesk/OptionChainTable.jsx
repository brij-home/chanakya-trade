import { useMemo, useEffect, useState } from 'react'
import { useVirtualizer } from '@tanstack/react-virtual'
import OptionChainRow from './OptionChainRow'
import { JAN_2027_LOT_REVISIONS, getCanonicalLotSize } from '../../../data/fnoMetadata'

const VIRTUALIZE_THRESHOLD = 40
const ESTIMATED_ROW_HEIGHT = 36

export default function OptionChainTable({
  underlying,
  spot,
  optionsChain,
  paginatedChain,
  sortedChain,
  callWallStrike,
  putWallStrike,
  maxPain,
  dteDays,
  isMarketOpen,
  chainViewMode,
  setChainViewMode,
  showVisualBars,
  setShowVisualBars,
  strikeFilter,
  setStrikeFilter,
  chainSort,
  setChainSort,
  chainPageSize,
  setPageSize,
  setChainPage,
  safeChainPage,
  pageSizeNum,
  totalChainPages,
  isPageSizeAll,
  atmSortedIndex,
  scrollToATM,
  tableContainerRef,
  atmRowRef,
  setIsPayoffModalOpen,
  fetchError,
  dataState,
  loading,
  brokerNote,
  fetchGex,
  handleSelectSymbol,
  blastRadar = [],
  lastUpdated = null,
  handleStageOptionOrder,
  handleOpenBlastPopover,
  sendDraft,
}) {
  const [tableHeightPx, setTableHeightPx] = useState(560)
  const [chainAgeSec, setChainAgeSec] = useState(0)

  // Track container height with ResizeObserver (cleaned up on unmount)
  useEffect(() => {
    const el = tableContainerRef?.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver((entries) => {
      const h = entries[0]?.contentRect?.height
      if (typeof h === 'number' && h > 100) setTableHeightPx(Math.round(h))
    })
    ro.observe(el)
    return () => ro.disconnect()
  }, [tableContainerRef])

  useEffect(() => {
    if (!lastUpdated) {
      setChainAgeSec(0)
      return
    }
    const tick = () => setChainAgeSec(Math.max(0, Math.round((Date.now() - new Date(lastUpdated).getTime()) / 1000)))
    tick()
    const id = setInterval(tick, 1000)
    return () => clearInterval(id)
  }, [lastUpdated])

  const isChainStale = isMarketOpen && chainAgeSec > 15

  const blastByKey = useMemo(() => {
    const map = new Map()
    for (const b of blastRadar || []) {
      if (b?.strike != null && b?.option_type) {
        map.set(`${Number(b.strike)}:${String(b.option_type).toUpperCase()}`, b)
      }
    }
    return map
  }, [blastRadar])

  const lotRevisionLabel = useMemo(() => {
    const sym = String(underlying || '').toUpperCase().trim()
    if (!JAN_2027_LOT_REVISIONS[sym]) return null
    const decLot = getCanonicalLotSize(sym, null, '2026-12-31')
    const janLot = JAN_2027_LOT_REVISIONS[sym]
    if (decLot === janLot) return null
    return `LOT ${decLot}→${janLot} (Jan+)`
  }, [underlying])
  const { maxCallOIVal, maxPutOIVal } = useMemo(() => {
    const cMax = Math.max(
      ...optionsChain.map((r) => parseFloat(String(r.calls_oi || 0).replace(/[^0-9.-]/g, '')) || 0),
      1
    )
    const pMax = Math.max(
      ...optionsChain.map((r) => parseFloat(String(r.puts_oi || 0).replace(/[^0-9.-]/g, '')) || 0),
      1
    )
    return { maxCallOIVal: cMax, maxPutOIVal: pMax }
  }, [optionsChain])

  const shouldVirtualize = paginatedChain.length > VIRTUALIZE_THRESHOLD
  const rowVirtualizer = useVirtualizer({
    count: shouldVirtualize ? paginatedChain.length : 0,
    getScrollElement: () => tableContainerRef.current,
    estimateSize: () => ESTIMATED_ROW_HEIGHT,
    overscan: 8,
  })
  const virtualItems = shouldVirtualize ? rowVirtualizer.getVirtualItems() : []
  const useVirtualRows = shouldVirtualize && virtualItems.length > 0
  const topSpacerHeight = useVirtualRows ? (virtualItems[0]?.start || 0) : 0
  const bottomSpacerHeight = useVirtualRows
    ? Math.max(0, rowVirtualizer.getTotalSize() - (virtualItems[virtualItems.length - 1]?.end || 0))
    : 0
  const rowsToRender = useVirtualRows
    ? virtualItems.map((vi) => paginatedChain[vi.index]).filter(Boolean)
    : paginatedChain

  return (
    <div className="bg-panel border border-border/80 rounded-2xl p-4 shadow-md space-y-3">
      {/* Top Table Control Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border/50 pb-3">
        <div className="flex flex-wrap items-center gap-2.5">
          <div className="flex items-center gap-1.5">
            <span className="text-amber font-bold">⛓️</span>
            <span className="text-xs font-bold uppercase tracking-wider text-text font-mono">
              {underlying} OPTIONS CHAIN
            </span>
            <span className="text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-400 font-mono font-bold border border-emerald-500/30">
              Spot: {spot > 0 ? `₹${Number(spot).toLocaleString('en-IN', { minimumFractionDigits: 2 })}` : 'Fetching...'}
            </span>
            {lotRevisionLabel && (
              <span
                className="text-[10px] px-1.5 py-0.5 rounded bg-amber/15 border border-amber/40 text-amber font-mono font-bold"
                title="Effective-dated Jan 2027+ F&O lot revision (BSE 20260930-58 / NSE FAOP 76657)"
                data-testid="lot-revision-badge"
              >
                {lotRevisionLabel}
              </span>
            )}
            {lastUpdated && (
              <span
                className={`text-[10px] px-1.5 py-0.5 rounded font-mono font-bold border ${
                  isChainStale
                    ? 'bg-rose-500/15 border-rose-500/40 text-rose-400'
                    : 'bg-surface border-border/60 text-muted'
                }`}
                title="Age of last options chain snapshot"
              >
                {isChainStale ? `STALE ${chainAgeSec}s` : `${chainAgeSec}s`}
              </span>
            )}
          </div>

          {/* Key Structural Wall Badges */}
          <div className="flex items-center gap-1.5 text-[10px] font-mono hidden md:flex">
            {callWallStrike && (
              <span className="px-2 py-0.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-400 font-bold" title="Highest Call OI - Institutional Resistance">
                🛡️ Call Wall: ₹{Number(callWallStrike).toLocaleString('en-IN')}
              </span>
            )}
            {putWallStrike && (
              <span className="px-2 py-0.5 rounded bg-amber/15 border border-amber/30 text-amber font-bold" title="Highest Put OI - Institutional Support">
                🏰 Put Wall: ₹{Number(putWallStrike).toLocaleString('en-IN')}
              </span>
            )}
            {maxPain > 0 && (
              <span className="px-2 py-0.5 rounded bg-rose-500/15 border border-rose-500/30 text-rose-400 font-bold" title="Expiry Pin Level">
                🎯 Max Pain: ₹{Number(maxPain).toLocaleString('en-IN')}
              </span>
            )}
          </div>
        </div>

        {/* Table Controls: View Mode + Visual Bars + Strike Filter + Sorting + Page Size */}
        <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
          <div className="flex items-center gap-0.5 bg-surface border border-border/60 p-0.5 rounded-lg text-[10px]">
            <button
              onClick={() => setChainViewMode('STANDARD')}
              className={`px-2 py-0.5 rounded font-bold transition-all cursor-pointer ${
                chainViewMode === 'STANDARD' ? 'bg-amber text-black shadow-xs' : 'text-muted hover:text-text'
              }`}
            >
              📊 Standard
            </button>
            <button
              onClick={() => setChainViewMode('GREEKS')}
              className={`px-2 py-0.5 rounded font-bold transition-all cursor-pointer ${
                chainViewMode === 'GREEKS' ? 'bg-amber text-black shadow-xs' : 'text-muted hover:text-text'
              }`}
            >
              🔬 Greeks (Δ, Γ, Θ, ν)
            </button>
          </div>

          <button
            onClick={() => setShowVisualBars(!showVisualBars)}
            className={`px-2 py-0.5 rounded text-[10px] border transition-all cursor-pointer ${
              showVisualBars
                ? 'bg-emerald-500/20 border-emerald-500/40 text-emerald-400 font-bold'
                : 'bg-surface border-border/60 text-muted hover:text-text'
            }`}
            title="Toggle horizontal visual open interest depth bars"
          >
            🔥 Depth Bars: {showVisualBars ? 'ON' : 'OFF'}
          </button>

          <button
            onClick={() => {
              if (atmSortedIndex >= 0 && !isPageSizeAll) {
                const targetPage = Math.max(1, Math.ceil((atmSortedIndex + 1) / pageSizeNum))
                setChainPage(targetPage)
              }
              setTimeout(scrollToATM, 50)
            }}
            className="flex items-center gap-1 px-2 py-0.5 rounded bg-amber/20 hover:bg-amber hover:text-black text-amber border border-amber/50 font-bold text-[10px] transition-all cursor-pointer shadow-xs"
            title="Jump to and center on At-The-Money (Spot) strike"
          >
            <span>🎯</span>
            <span>Center on ATM</span>
          </button>

          <div className="flex items-center gap-0.5 bg-surface border border-border/60 p-0.5 rounded-lg text-[10px]">
            {[
              { id: 'ATM_5', label: 'ATM ±5' },
              { id: 'ATM_10', label: 'ATM ±10' },
              { id: 'ATM_15', label: 'ATM ±15' },
              { id: 'ALL', label: 'All Strikes' },
            ].map((f) => (
              <button
                key={f.id}
                onClick={() => {
                  setStrikeFilter(f.id)
                  setChainPage(1)
                }}
                className={`px-1.5 py-0.5 rounded transition-all cursor-pointer ${
                  strikeFilter === f.id ? 'bg-amber text-black font-bold' : 'text-muted hover:text-text'
                }`}
              >
                {f.label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-1">
            <select
              value={chainSort}
              onChange={(e) => {
                setChainSort(e.target.value)
                setChainPage(1)
              }}
              className="bg-surface border border-border/60 text-text rounded px-1.5 py-0.5 text-[10px] font-mono focus:outline-none cursor-pointer"
            >
              <option value="strike_asc">Strike (Low → High)</option>
              <option value="strike_desc">Strike (High → Low)</option>
              <option value="call_oi_desc">Highest Call OI</option>
              <option value="put_oi_desc">Highest Put OI</option>
            </select>
          </div>

          <div className="flex items-center gap-1">
            {[15, 25, 50, 'ALL'].map((sz) => (
              <button
                key={sz}
                onClick={() => {
                  setPageSize(sz)
                  setChainPage(1)
                }}
                className={`px-1.5 py-0.5 rounded text-[10px] font-mono cursor-pointer ${
                  chainPageSize === sz ? 'bg-amber text-black font-bold' : 'bg-surface text-muted hover:text-text border border-border/40'
                }`}
              >
                {sz}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Matrix Table or Disconnected / Loading Notice */}
      {paginatedChain.length === 0 ? (
        <div className="p-8 text-center bg-surface/60 rounded-xl border border-dashed border-border/80 space-y-3">
          <div className="w-12 h-12 rounded-full bg-amber/10 border border-amber/30 text-amber flex items-center justify-center text-xl mx-auto">
            {fetchError ? '⚠️' : dataState === 'BROKER_REQUIRED' ? '🔒' : '⏳'}
          </div>
          <div className="max-w-md mx-auto space-y-1">
            <h3 className="text-sm font-bold font-mono text-text">
              {fetchError
                ? 'Options Feed Reconnecting...'
                : dataState === 'BROKER_REQUIRED'
                ? 'BSE SENSEX Spot Streaming • Broker Required for BFO Chain'
                : loading
                ? 'Streaming Real-Time Option Chain & Greeks...'
                : 'No Active Contracts Found'}
            </h3>
            <p className="text-xs text-muted font-ui">
              {fetchError
                ? `Unable to connect to live chain feed for ${underlying} (${fetchError}). Click Retry below to re-establish connection.`
                : dataState === 'BROKER_REQUIRED'
                ? brokerNote || 'Live SENSEX index spot price is streaming real-time from BSE. Connect your broker (Zerodha Kite, Dhan, Shoonya, or Fyers) to stream real-time BFO options depth, Greeks, and execute orders.'
                : loading
                ? 'Connecting to exchange live feed and deriving volatility surface...'
                : 'No option contracts found for the selected expiry. Try selecting another expiry or instrument.'}
            </p>
          </div>
          {fetchError && (
            <div className="flex flex-wrap items-center justify-center gap-2 pt-2">
              <button
                onClick={() => fetchGex(false)}
                className="px-3 py-1.5 rounded-lg bg-amber text-black font-bold font-mono text-xs hover:brightness-110 cursor-pointer shadow-xs"
              >
                🔄 Retry Connection
              </button>
              <button
                onClick={() => handleSelectSymbol('NIFTY')}
                className="px-3 py-1.5 rounded-lg bg-surface border border-border/80 text-text font-bold font-mono text-xs hover:text-amber cursor-pointer"
              >
                Switch to NIFTY
              </button>
            </div>
          )}
          {dataState === 'BROKER_REQUIRED' && !fetchError && (
            <div className="flex flex-wrap items-center justify-center gap-2 pt-2">
              <button
                onClick={() => handleSelectSymbol('NIFTY')}
                className="px-3 py-1.5 rounded-lg bg-amber text-black font-bold font-mono text-xs hover:brightness-110 cursor-pointer shadow-xs"
              >
                Switch to NIFTY (Live Open Chain)
              </button>
              <button
                onClick={() => handleSelectSymbol('BANKNIFTY')}
                className="px-3 py-1.5 rounded-lg bg-surface border border-border/80 text-text font-bold font-mono text-xs hover:text-amber cursor-pointer"
              >
                Switch to BANKNIFTY
              </button>
              <button
                onClick={() => sendDraft('How do I connect my broker for BSE SENSEX options?')}
                className="px-3 py-1.5 rounded-lg bg-surface border border-border/80 text-muted font-mono text-xs hover:text-text cursor-pointer"
              >
                Broker Setup Guide
              </button>
            </div>
          )}
        </div>
      ) : (
        <div
          ref={tableContainerRef}
          className="overflow-x-auto rounded-xl border border-border/50 max-h-[620px] overflow-y-auto relative scrollbar-thin"
          data-table-height={tableHeightPx}
        >
          <table className="w-full text-xs font-mono text-left border-collapse">
            <thead className="sticky top-0 z-20 bg-surface shadow-xs">
              <tr className="bg-elevated/80 text-[10px] uppercase font-bold tracking-wider border-b border-border/70">
                <th colSpan={6} className="py-1 px-3 text-cyan-700 dark:text-cyan-400 text-center border-r border-border/60 bg-cyan-500/10 dark:bg-cyan-950/30">
                  ◄ CALL OPTIONS (CE)
                </th>
                <th className="py-1 px-3 text-amber text-center bg-surface font-extrabold border-x border-border/80">
                  STRIKE
                </th>
                <th colSpan={6} className="py-1 px-3 text-rose-700 dark:text-rose-400 text-center border-l border-border/60 bg-rose-500/10 dark:bg-rose-950/30">
                  PUT OPTIONS (PE) ►
                </th>
              </tr>
              <tr className="border-b border-border/60 text-[10px] text-muted uppercase bg-surface/90">
                {chainViewMode === 'STANDARD' ? (
                  <>
                    <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400">OI (Depth)</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">OI Chg</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">GEX</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">IV</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">Bid</th>
                    <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400 border-r border-border/60">Ask</th>
                  </>
                ) : (
                  <>
                    <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400">Delta (Δ)</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">Gamma (Γ)</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">Theta (Θ)</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">Vega (ν)</th>
                    <th className="py-2 px-2 text-cyan-700 dark:text-cyan-400">Bid</th>
                    <th className="py-2 px-2.5 text-cyan-700 dark:text-cyan-400 border-r border-border/60">Ask</th>
                  </>
                )}
                <th className="py-2 px-3 text-center bg-elevated text-text font-extrabold border-x border-border/80">
                  STRIKE
                </th>
                {chainViewMode === 'STANDARD' ? (
                  <>
                    <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 border-l border-border/60 text-right">Bid</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">Ask</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">IV</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">GEX</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">OI Chg</th>
                    <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 text-right">OI (Depth)</th>
                  </>
                ) : (
                  <>
                    <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 border-l border-border/60 text-right">Bid</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">Ask</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">Vega (ν)</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">Theta (Θ)</th>
                    <th className="py-2 px-2 text-rose-700 dark:text-rose-400 text-right">Gamma (Γ)</th>
                    <th className="py-2 px-2.5 text-rose-700 dark:text-rose-400 text-right">Delta (Δ)</th>
                  </>
                )}
              </tr>
            </thead>
            <tbody className="divide-y divide-border/20">
              {topSpacerHeight > 0 && (
                <tr aria-hidden="true">
                  <td colSpan={13} style={{ height: `${topSpacerHeight}px`, padding: 0, border: 0 }} />
                </tr>
              )}
              {rowsToRender.map((row) => (
                <OptionChainRow
                  key={row.strike}
                  row={row}
                  spot={spot}
                  underlying={underlying}
                  callWallStrike={callWallStrike}
                  putWallStrike={putWallStrike}
                  maxPain={maxPain}
                  maxCallOIVal={maxCallOIVal}
                  maxPutOIVal={maxPutOIVal}
                  dteDays={dteDays}
                  isMarketOpen={isMarketOpen}
                  chainViewMode={chainViewMode}
                  showVisualBars={showVisualBars}
                  isStale={isChainStale}
                  atmRowRef={atmRowRef}
                  setIsPayoffModalOpen={setIsPayoffModalOpen}
                  handleStageOptionOrder={handleStageOptionOrder}
                  handleOpenBlastPopover={handleOpenBlastPopover}
                  callBlastFromRadar={blastByKey.get(`${Number(row.strike)}:CE`) || null}
                  putBlastFromRadar={blastByKey.get(`${Number(row.strike)}:PE`) || null}
                />
              ))}
              {bottomSpacerHeight > 0 && (
                <tr aria-hidden="true">
                  <td colSpan={13} style={{ height: `${bottomSpacerHeight}px`, padding: 0, border: 0 }} />
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      {totalChainPages > 1 && (
        <div className="flex items-center justify-between pt-2 border-t border-border/40 text-[11px] font-mono text-muted">
          <span>
            Showing {(safeChainPage - 1) * pageSizeNum + 1}–{Math.min(safeChainPage * pageSizeNum, sortedChain.length)} of {sortedChain.length} strikes
          </span>
          <div className="flex items-center gap-1">
            <button
              onClick={() => setChainPage((p) => Math.max(1, p - 1))}
              disabled={safeChainPage === 1}
              className="px-2 py-0.5 rounded bg-surface border border-border text-muted hover:text-text disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
            >
              ← Prev
            </button>
            {Array.from({ length: totalChainPages }, (_, i) => i + 1).map((pNum) => (
              <button
                key={pNum}
                onClick={() => setChainPage(pNum)}
                className={`w-6 h-6 rounded text-xs font-bold transition-all cursor-pointer ${
                  safeChainPage === pNum
                    ? 'bg-amber text-black'
                    : 'bg-surface border border-border text-muted hover:text-text'
                }`}
              >
                {pNum}
              </button>
            ))}
            <button
              onClick={() => setChainPage((p) => Math.min(totalChainPages, p + 1))}
              disabled={safeChainPage === totalChainPages}
              className="px-2 py-0.5 rounded bg-surface border border-border text-muted hover:text-text disabled:opacity-30 disabled:cursor-not-allowed cursor-pointer"
            >
              Next →
            </button>
          </div>
        </div>
      )}
    </div>
  )
}
