import { getCanonicalLotSize } from '../../../data/fnoMetadata'

export default function BlastActionPopover({
  blastData,
  underlying,
  spot,
  resolvedExchange,
  onClose,
  onOpenOrderTicket,
  onSendTelegram,
  onSendCopilot,
}) {
  if (!blastData) return null
  const isCall = blastData.option_type === 'CE'
  const flame = isCall ? '🔥' : '🚨'

  return (
    <div
      className="p-3.5 rounded-2xl shadow-modal font-mono border max-w-sm w-full animate-in fade-in zoom-in-95 duration-150 text-text bg-panel"
      style={{
        borderColor: isCall ? 'rgba(34, 211, 238, 0.6)' : 'rgba(244, 63, 94, 0.6)',
        boxShadow: isCall ? '0 12px 48px -8px rgba(6, 182, 212, 0.35)' : '0 12px 48px -8px rgba(244, 63, 94, 0.35)',
      }}
      onClick={(e) => e.stopPropagation()}
    >
      {/* Popover Header */}
      <div className="flex items-start justify-between border-b border-border/60 pb-2 mb-2">
        <div>
          <div className="flex items-center gap-1.5 mb-0.5">
            <span className="text-base animate-pulse">{flame}</span>
            <span
              className={`text-[11px] font-black px-1.5 py-0.5 rounded tracking-wide ${
                isCall
                  ? 'bg-cyan-500/15 text-cyan-700 dark:text-cyan-300 border border-cyan-500/30'
                  : 'bg-rose-500/15 text-rose-700 dark:text-rose-300 border border-rose-500/30'
              }`}
            >
              {blastData.action_recommendation || (isCall ? 'BUY CALL (MOMENTUM)' : 'BUY PUT (BREAKDOWN)')}
            </span>
            <span className="text-[11px] font-bold text-amber-700 dark:text-amber bg-amber-500/15 border border-amber-500/30 px-1.5 py-0.5 rounded">
              Score {blastData.score}/100
            </span>
          </div>
          <h3 className="text-xs font-black text-text flex items-center gap-1">
            {blastData.action_title || blastData.contract}
          </h3>
          <p className="text-[10px] text-muted font-ui mt-0.5 leading-snug">
            {blastData.blast_reason}
          </p>
        </div>
        <button
          onClick={onClose}
          className="text-muted hover:text-text p-1 text-xs cursor-pointer rounded-lg hover:bg-surface ml-1 transition-colors"
          title="Close Popover"
        >
          ✕
        </button>
      </div>

      {/* Actionable Profit Blueprint Matrix */}
      <div className="grid grid-cols-2 gap-1.5 mb-2 bg-surface/80 dark:bg-surface/50 p-2.5 rounded-xl border border-border/60 text-[11px]">
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Entry Zone</span>
          <span className="font-extrabold text-emerald-600 dark:text-emerald-400 text-xs">
            {blastData.entry_range || 'UNAVAILABLE'}
          </span>
        </div>
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Invalidation SL</span>
          <span className="font-extrabold text-rose-600 dark:text-rose-400 text-xs">
            {blastData.stop_loss != null ? (
              <>
                ₹{blastData.stop_loss}{' '}
                {blastData.stop_loss_pct && <span className="text-[11px] font-normal opacity-75">({blastData.stop_loss_pct})</span>}
              </>
            ) : (
              'UNAVAILABLE'
            )}
          </span>
        </div>
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Target 1 (1.5R Scalp)</span>
          <span className="font-extrabold text-cyan-700 dark:text-cyan-300 text-xs">
            {blastData.target_1 != null ? (
              <>
                ₹{blastData.target_1}{' '}
                {blastData.target_1_pct && <span className="text-[11px] font-normal opacity-75">({blastData.target_1_pct})</span>}
              </>
            ) : (
              'UNAVAILABLE'
            )}
          </span>
        </div>
        <div>
          <span className="text-[11px] uppercase tracking-wider text-muted block font-semibold">Target 2 (2.5R Runner)</span>
          <span className="font-extrabold text-amber-700 dark:text-amber text-xs">
            {blastData.target_2 != null ? (
              <>
                ₹{blastData.target_2}{' '}
                {blastData.target_2_pct && <span className="text-[11px] font-normal opacity-75">({blastData.target_2_pct})</span>}
              </>
            ) : (
              'UNAVAILABLE'
            )}
          </span>
        </div>
      </div>

      {/* Trader Execution Playbook */}
      <div className="space-y-1.5 text-[10px] mb-2.5 bg-surface/90 dark:bg-black/30 p-2.5 rounded-xl border border-border/60 font-ui leading-tight">
        <div className="flex items-start gap-1.5">
          <span className="text-emerald-600 dark:text-emerald-400 font-bold shrink-0">🟢 BUY:</span>
          <span className="text-text/90">{blastData.when_to_buy || 'UNAVAILABLE — missing server blueprint'}</span>
        </div>
        <div className="flex items-start gap-1.5">
          <span className="text-amber-600 dark:text-amber font-bold shrink-0">🟡 WAIT:</span>
          <span className="text-text/80">{blastData.when_to_wait || 'UNAVAILABLE — verify live bid/ask spread before entry'}</span>
        </div>
        <div className="flex items-start gap-1.5">
          <span className="text-cyan-600 dark:text-cyan-400 font-bold shrink-0">💰 PROFIT:</span>
          <span className="text-text/90 font-semibold">{blastData.profit_rule || 'UNAVAILABLE — missing server exit rule'}</span>
        </div>
      </div>

      {/* Action Buttons */}
      <div className="flex items-center gap-1.5 pt-0.5">
        <button
          onClick={() => {
            const rawPrice = Number(blastData.ask || blastData.bid || blastData.premium || 0)
            const resolvedLotSize = getCanonicalLotSize(underlying, blastData.lot_size, blastData.expiry || blastData.expiry_date)
            const cleanSym = String(blastData.contract || `${underlying} ${blastData.strike} ${blastData.option_type}`).replace(/\s+/g, ' ').trim()
            onOpenOrderTicket &&
              onOpenOrderTicket({
                symbol: cleanSym,
                exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
                price: rawPrice > 0 ? rawPrice : '',
                orderType: 'BUY',
                side: 'BUY',
                action: 'BUY',
                stopLoss: blastData.stop_loss != null && Number(blastData.stop_loss) > 0 ? Number(blastData.stop_loss) : '',
                target: blastData.target_1 != null && Number(blastData.target_1) > 0 ? Number(blastData.target_1) : '',
                lotSize: resolvedLotSize,
                qty: resolvedLotSize,
                product: 'NRML',
                expiry: blastData.expiry || blastData.expiry_date || '',
              })
            onClose && onClose()
          }}
          className={`flex-1 py-1.5 px-2.5 rounded-lg font-extrabold text-[10px] transition-all cursor-pointer flex items-center justify-center gap-1 shadow-xs ${
            isCall
              ? 'bg-gradient-to-r from-cyan-500 to-cyan-600 text-white hover:brightness-105 active:scale-98'
              : 'bg-gradient-to-r from-rose-500 to-rose-600 text-white hover:brightness-105 active:scale-98'
          }`}
        >
          <span>🚀</span> Stage BUY Order
        </button>

        <button
          onClick={() => onSendTelegram && onSendTelegram(blastData)}
          className="px-2.5 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/70 text-text hover:text-amber text-[10px] font-bold transition-all cursor-pointer flex items-center gap-1 shrink-0"
          title="Send actionable alert to Telegram"
        >
          <span>📲</span> Telegram
        </button>

        <button
          onClick={() => {
            onSendCopilot && onSendCopilot(blastData)
            onClose && onClose()
          }}
          className="px-2.5 py-1.5 rounded-lg bg-surface hover:bg-elevated border border-border/70 text-text hover:text-cyan-600 dark:hover:text-cyan-400 text-[10px] font-bold transition-all cursor-pointer flex items-center gap-1 shrink-0"
          title="Analyze in Copilot Chat"
        >
          <span>💬</span> Copilot
        </button>
      </div>
    </div>
  )
}
