import React, { useState } from 'react'
import { getCanonicalLotSize } from './alertHelpers'
import AutoAlertCard from './AutoAlertCard'

export default function InstitutionalTradeInspector({
  alert,
  onAnalyze,
  onInspectOptions,
  onOpenTicket,
  onArchiveToggle,
  onClearLockout,
  onSendTelegram,
  onDismiss,
  archiving,
  historyAttempts = [],
}) {
  const [selectedLots, setSelectedLots] = useState(1)
  const cleanSym = alert?.symbol?.replace(/^(NSE|BSE|MCX|NFO):/, '').trim().toUpperCase()
  const lotSize = alert?.vm?.lot_size || getCanonicalLotSize(cleanSym, alert?.lot_size || alert?.metrics?.lot_size || alert?.option_plan?.lot_size, alert?.expiry_date || alert?.option_plan?.expiry_date) || 1
  const ltpNum = alert?.option_premium ? Number(alert.option_premium) : (alert?.ltp ? Number(alert.ltp) : 0)
  const marginEst = Math.round(selectedLots * lotSize * (ltpNum || 100))
  const isInvalidated = alert?.is_invalidated || alert?.stage === 'INVALIDATED'

  if (!alert) return null

  return (
    <div className="space-y-3 rounded-2xl border border-border/60 bg-panel/70 p-3 shadow-xl backdrop-blur-md">
      {/* ── 1-CLICK EXECUTION & SIZING COMMAND STRIP ── */}
      {!isInvalidated && (
        <div className="p-2.5 rounded-xl bg-surface/90 border border-gold/30 flex items-center justify-between flex-wrap gap-2 shadow-sm">
          <div className="flex items-center gap-2">
            <span className="text-[10px] font-black uppercase tracking-wider text-gold flex items-center gap-1">
              <span>⚡</span> 1-Click Sizing:
            </span>
            <div className="flex items-center gap-1">
              {[1, 2, 5].map((l) => (
                <button
                  key={l}
                  onClick={() => setSelectedLots(l)}
                  className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold transition-all ${
                    selectedLots === l
                      ? 'bg-gold text-black shadow-sm'
                      : 'bg-elevated text-muted hover:text-text border border-border/40'
                  }`}
                >
                  {l} Lot{l > 1 ? 's' : ''} ({l * lotSize})
                </button>
              ))}
              <button
                onClick={() => setSelectedLots(10)}
                className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold transition-all ${
                  selectedLots === 10
                    ? 'bg-gold text-black shadow-sm'
                    : 'bg-elevated text-muted hover:text-text border border-border/40'
                }`}
              >
                10L
              </button>
            </div>
            <span className="text-[11px] font-mono text-muted hidden sm:inline">
              Margin ~₹{marginEst.toLocaleString('en-IN')}
            </span>
          </div>

          <div className="flex items-center gap-1.5 flex-shrink-0">
            <button
              onClick={() => onOpenTicket && onOpenTicket({ ...alert, quantity: selectedLots * lotSize, _autoSubmit: true })}
              className="btn btn-xs py-1 px-2.5 font-black text-xs text-black bg-emerald-400 hover:bg-emerald-300 shadow-[0_0_12px_rgba(0,214,143,0.3)] transition-all rounded-lg flex items-center gap-1"
              title="1-Click Instant Execution with sized lots"
            >
              <span>⚡</span> EXECUTE ({selectedLots * lotSize} Qty)
            </button>
            <button
              onClick={() => onSendTelegram && onSendTelegram(alert)}
              className="btn btn-xs py-1 px-2 text-[10px] text-sky-700 dark:text-sky-300 hover:text-sky-900 dark:hover:text-sky-200 bg-sky-500/10 hover:bg-sky-500/20 border border-sky-400/40 dark:border-sky-500/35 rounded-lg font-bold"
              title="Share alert via Telegram"
            >
              ↗ TG
            </button>
            <button
              onClick={() => onAnalyze && onAnalyze(alert.symbol)}
              className="btn btn-xs py-1 px-2 text-[10px] text-muted hover:text-text bg-elevated border border-border/50 rounded-lg font-bold"
              title="Deep Multi-Agent Analysis"
            >
              📊 Analyze
            </button>
          </div>
        </div>
      )}

      {/* Full AutoAlertCard in expanded format */}
      <AutoAlertCard
        alert={alert}
        onAnalyze={onAnalyze}
        onInspectOptions={onInspectOptions}
        onOpenTicket={(alt) => onOpenTicket && onOpenTicket({ ...alt, quantity: selectedLots * lotSize })}
        onArchiveToggle={onArchiveToggle}
        onClearLockout={onClearLockout}
        onDismiss={onDismiss}
        archiving={archiving}
        historyAttempts={historyAttempts}
        densityMode="expanded"
      />
    </div>
  )
}
