export default function BlastRadarStrip({
  blastRadar,
  sortedChain,
  isPageSizeAll,
  pageSizeNum,
  setChainPage,
  scrollToATM,
  handleOpenBlastPopover,
  handleSendTelegramBlast,
  onOpenOrderTicket,
  resolvedExchange,
}) {
  if (!blastRadar || blastRadar.length === 0) return null
  return (
    <div className="bg-panel border border-amber/40 rounded-xl p-2.5 shadow-xs space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/40 pb-1.5">
        <div className="flex items-center gap-1.5">
          <span className="text-base">🔥</span>
          <span className="text-xs font-bold font-mono uppercase tracking-wider text-amber">
            ORDER FLOW BLAST RADAR ({blastRadar.length} Active Surges)
          </span>
          <span className="px-1.5 py-0.2 rounded text-[10px] font-bold font-mono bg-amber/20 text-amber border border-amber/40">
            {blastRadar.some((p) => Number(p.imbalance_ratio || 0) >= 1.6)
              ? '> 1.6× Buyer Queue Imbalance'
              : 'Vol/OI Surge & OI Unwind'}
          </span>
        </div>
        <span className="text-[11px] font-mono text-muted hidden sm:inline">
          Click strike to center in chain • Click Plan for execution roadmap
        </span>
      </div>

      <div className="flex items-center gap-2 overflow-x-auto pb-1 scrollbar-thin">
        {blastRadar.map((pick, pIdx) => {
          const isCall = pick.option_type === 'CE'
          return (
            <div
              key={pIdx}
              className={`shrink-0 flex items-center gap-2 px-2.5 py-1.5 rounded-lg border text-xs font-mono transition-all shadow-xs ${
                isCall
                  ? 'bg-cyan-500/8 border-cyan-500/30 hover:border-cyan-400'
                  : 'bg-rose-500/8 border-rose-500/30 hover:border-rose-400'
              }`}
            >
              <button
                type="button"
                onClick={() => {
                  const row = sortedChain.findIndex((r) => Number(r.strike) === Number(pick.strike))
                  if (row >= 0 && !isPageSizeAll) {
                    const targetPage = Math.max(1, Math.ceil((row + 1) / pageSizeNum))
                    setChainPage(targetPage)
                  }
                  setTimeout(scrollToATM, 50)
                }}
                className="flex items-center gap-1 font-extrabold cursor-pointer hover:underline text-text"
                title="Click to jump to strike in Options Chain"
              >
                <span className={isCall ? 'text-cyan-700 dark:text-cyan-400' : 'text-rose-600 dark:text-rose-400'}>
                  {pick.contract}
                </span>
                <span className={`text-[10px] px-1 py-0.2 rounded font-black ${
                  isCall ? 'bg-cyan-500/20 text-cyan-700 dark:text-cyan-300' : 'bg-rose-500/20 text-rose-700 dark:text-rose-300'
                }`}>
                  {pick.option_type}
                </span>
              </button>

              <span className="text-[11px] font-bold text-amber bg-amber-500/15 border border-amber-500/30 px-1.5 py-0.2 rounded">
                ★ {pick.score}
              </span>

              <span className="text-[11px] font-bold text-emerald-600 dark:text-emerald-400 bg-emerald-500/15 border border-emerald-500/30 px-1.5 py-0.2 rounded">
                ⚡ {pick.imbalance || (Number(pick.imbalance_ratio || 0) >= 1.2
                  ? `${pick.imbalance_ratio}x ${pick.side === 'SELL' ? 'Sellers' : 'Buyers'}`
                  : (pick.vol_oi_ratio ? `${pick.vol_oi_ratio}x Vol/OI` : 'OI Unwind'))}
              </span>

              <span className="text-[10px] text-muted">
                ₹{pick.ask || pick.bid}
              </span>

              <div className="flex items-center gap-1 pl-1 border-l border-border/50">
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation()
                    handleOpenBlastPopover(pick, e.currentTarget)
                  }}
                  className="px-1.5 py-0.5 rounded bg-surface hover:bg-elevated border border-border/70 text-amber hover:text-amber text-[11px] font-bold transition-all cursor-pointer"
                  title="View Actionable Roadmap & Blueprint"
                >
                  📋 Plan
                </button>

                <button
                  type="button"
                  onClick={() =>
                    onOpenOrderTicket &&
                    onOpenOrderTicket({
                      symbol: pick.contract,
                      exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                      price: pick.ask || pick.bid,
                      side: pick.side || 'BUY',
                      orderType: 'BUY',
                      segment: 'OPTIONS',
                    })
                  }
                  className={`px-2 py-0.5 rounded font-extrabold text-[11px] transition-all shadow-xs cursor-pointer ${
                    isCall
                      ? 'bg-cyan-500 hover:bg-cyan-400 text-black'
                      : 'bg-rose-500 hover:bg-rose-400 text-white'
                  }`}
                  title="Stage Order in Ticket"
                >
                  🚀 Stage
                </button>

                <button
                  type="button"
                  onClick={() => handleSendTelegramBlast(pick)}
                  className="px-1.5 py-0.5 rounded bg-surface hover:bg-elevated border border-border/70 text-text hover:text-amber text-[11px] font-bold transition-all cursor-pointer"
                  title="Send alert to Telegram"
                >
                  📲
                </button>
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
