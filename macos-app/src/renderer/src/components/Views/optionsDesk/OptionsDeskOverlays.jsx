import { createPortal } from 'react-dom'
import PayoffSimulatorCard from '../../Cards/PayoffSimulatorCard'
import DefinedRiskOptimizerModal from '../../Cards/DefinedRiskOptimizerModal'
import BlastActionPopover from './BlastActionPopover'
import { useOverlayRegistration } from '../../../hooks/useOverlayRegistration'

/**
 * OptionsDeskOverlays — Extracted overlays for OptionsDeskView (Payoff Simulator,
 * Defined-Risk Spreads Optimizer, Blast Action Popover, and Telegram Toast).
 * Integrated with overlayStore LIFO Escape stacking and deterministic z-index.
 */
export default function OptionsDeskOverlays({
  underlying,
  spot,
  resolvedExchange,
  canonicalLotSize,
  selectedExpiry,
  data,
  optionsChain,
  atmIdx,
  decisionMatrix,
  isPayoffModalOpen,
  setIsPayoffModalOpen,
  simulatorOverride,
  setSimulatorOverride,
  isSpreadsOptimizerOpen,
  setIsSpreadsOptimizerOpen,
  activeBlastPopover,
  setActiveBlastPopover,
  blastPopoverRef,
  supportsNativePopover,
  onOpenOrderTicket,
  handleSendTelegramBlast,
  sendDraft,
  telegramStatus,
}) {
  const { zIndex: payoffZ } = useOverlayRegistration(
    'options_payoff_simulator',
    isPayoffModalOpen,
    () => setIsPayoffModalOpen(false)
  )
  const { zIndex: blastZ } = useOverlayRegistration(
    'options_blast_popover',
    Boolean(activeBlastPopover),
    () => setActiveBlastPopover(null)
  )

  return (
    <>
      {/* Interactive Payoff Strategy Simulator Modal */}
      {isPayoffModalOpen && (
        <div
          className="fixed inset-0 flex items-center justify-center bg-black/35 dark:bg-black/75 backdrop-blur-sm p-3 sm:p-6 animate-in fade-in duration-200"
          style={{ zIndex: payoffZ }}
          onClick={() => setIsPayoffModalOpen(false)}
        >
          <div
            className="bg-panel border border-border rounded-2xl w-full max-w-4xl max-h-[90vh] overflow-y-auto shadow-2xl p-5 space-y-4"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border/50 pb-3">
              <div className="flex items-center gap-2">
                <span className="text-amber text-xl font-mono font-bold">Payoff</span>
                <div>
                  <h2 className="text-base font-bold font-mono text-text">
                    Multi-Leg Strategy Payoff Simulator ({underlying})
                  </h2>
                  <p className="text-[11px] text-muted">Black-Scholes Model · Expiry vs T+0 P&amp;L Curves · Greeks</p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setIsPayoffModalOpen(false)}
                className="text-muted hover:text-text p-1 text-lg font-bold cursor-pointer"
                aria-label="Close payoff simulator"
              >
                ✕
              </button>
            </div>

            <PayoffSimulatorCard
              initialSymbol={underlying}
              initialSpot={spot}
              initialLegs={(simulatorOverride?.legs || decisionMatrix.legs)?.map((l) => ({
                action: l.action,
                type: l.type || l.option_type,
                strike: l.strike,
                premium:
                  l.premium ||
                  l.price ||
                  ((l.type || l.option_type) === 'CE' ? optionsChain[atmIdx]?.calls_ask : optionsChain[atmIdx]?.puts_ask) ||
                  50,
                lots: l.lots || 1,
                lot_size: l.lot_size || canonicalLotSize,
              }))}
              initialPreset={simulatorOverride?.preset || decisionMatrix.strategyName}
            />
          </div>
        </div>
      )}

      {/* Defined-Risk Options Spreads Optimizer Modal */}
      <DefinedRiskOptimizerModal
        isOpen={isSpreadsOptimizerOpen}
        onClose={() => setIsSpreadsOptimizerOpen(false)}
        underlying={underlying}
        spot={spot}
        lotSize={canonicalLotSize}
        regime={decisionMatrix.bias || 'NEUTRAL'}
        onStageSpread={(spreadSetup) => {
          if (onOpenOrderTicket) {
            onOpenOrderTicket({
              symbol: spreadSetup.symbol,
              exchange: resolvedExchange === 'BSE' ? 'BFO' : 'NFO',
              action: spreadSetup.action,
              side: spreadSetup.action,
              strike: spreadSetup.strike,
              optionType: spreadSetup.optionType,
              price: spreadSetup.price,
              lotSize: spreadSetup.lotSize || canonicalLotSize,
              qty: spreadSetup.qty || canonicalLotSize,
              expiry: selectedExpiry || data?.expiry || undefined,
              strategyName: spreadSetup.strategyName,
              legs: spreadSetup.legs,
              segment: 'OPTIONS',
            })
          }
        }}
        onSimulateStrategy={(legs, stratName) => {
          setSimulatorOverride(legs?.length ? { legs, preset: stratName } : null)
          setIsSpreadsOptimizerOpen(false)
          setIsPayoffModalOpen(true)
        }}
      />

      {/* Floating Actionable Blast Alert Popover */}
      {activeBlastPopover &&
        typeof document !== 'undefined' &&
        createPortal(
          <>
            <div
              className="fixed inset-0 bg-black/40 backdrop-blur-[1px]"
              style={{ zIndex: blastZ }}
              onClick={() => setActiveBlastPopover(null)}
            />
            <div
              ref={blastPopoverRef}
              {...(supportsNativePopover ? { popover: 'auto' } : { role: 'dialog', 'aria-label': 'Blast action blueprint' })}
              style={{
                position: 'fixed',
                left: activeBlastPopover.x,
                top: activeBlastPopover.y,
                margin: 0,
                padding: 0,
                border: 'none',
                background: 'transparent',
                overflow: 'visible',
                zIndex: blastZ + 1,
              }}
            >
              <BlastActionPopover
                blastData={activeBlastPopover.data}
                underlying={underlying}
                spot={spot}
                resolvedExchange={resolvedExchange}
                onClose={() => setActiveBlastPopover(null)}
                onOpenOrderTicket={onOpenOrderTicket}
                onSendTelegram={handleSendTelegramBlast}
                onSendCopilot={(b) => sendDraft(`Analyze ${b.contract} blast surge`)}
              />
            </div>
          </>,
          document.body
        )}

      {/* Telegram Toast Notification */}
      {telegramStatus && (
        <div
          className={`fixed bottom-6 right-6 z-60 px-4 py-2.5 rounded-xl border text-xs font-mono font-bold shadow-2xl flex items-center gap-2 animate-in fade-in slide-in-from-bottom-4 duration-200 bg-panel ${
            telegramStatus.status === 'success'
              ? 'border-emerald-500/80 text-emerald-600 dark:text-emerald-300'
              : telegramStatus.status === 'error'
                ? 'border-rose-500/80 text-rose-600 dark:text-rose-300'
                : telegramStatus.status === 'warning'
                  ? 'border-amber-500/80 text-amber-700 dark:text-amber-300'
                  : 'border-border text-text'
          }`}
        >
          {telegramStatus.status === 'loading' && <span className="animate-spin">⏳</span>}
          <span>{telegramStatus.msg}</span>
        </div>
      )}
    </>
  )
}
