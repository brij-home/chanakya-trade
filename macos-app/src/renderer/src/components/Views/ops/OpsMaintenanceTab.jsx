/**
 * OpsMaintenanceTab — Disk storage allocations across 4 tiers and 1-click maintenance actions.
 */
export default function OpsMaintenanceTab({
  storage = {},
  retainedOutOfScopeCount = 0,
  actionInProgress = '',
  onPurgeStorage,
  onTriggerEODSync,
  onTriggerFundamentalsSync,
  onReconcileSubscriptions,
}) {
  return (
    <div className="space-y-4 max-w-6xl mx-auto">
      {/* Storage Footprint Breakdown */}
      <div className="p-4 rounded-xl border border-border bg-panel space-y-3">
        <div className="flex items-center justify-between">
          <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-muted">
            Disk Storage Allocations
          </h3>
          <span className="text-xs font-mono text-text font-bold">
            Total Allocated: {Math.round((storage.total_size_mb ?? storage.total_app_data_mb ?? 0) * 10) / 10} MB
          </span>
        </div>

        <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
          <div className="p-3 rounded-lg border border-border bg-elevated">
            <span className="text-[10px] font-mono text-muted block uppercase">Business Orders &amp; Fills</span>
            <span className="text-sm font-mono font-bold text-text">
              {Math.round((storage.tiers?.business?.size_mb ?? storage.business_data_mb ?? 0) * 10) / 10} MB
            </span>
          </div>
          <div className="p-3 rounded-lg border border-border bg-elevated">
            <span className="text-[10px] font-mono text-muted block uppercase">Market Data Ticks</span>
            <span className="text-sm font-mono font-bold text-text">
              {Math.round((storage.tiers?.market_data?.size_mb ?? storage.market_data_mb ?? 0) * 10) / 10} MB
            </span>
          </div>
          <div className="p-3 rounded-lg border border-border bg-elevated">
            <span className="text-[10px] font-mono text-muted block uppercase">Analytical Cache</span>
            <span className="text-sm font-mono font-bold text-text">
              {Math.round((storage.tiers?.analytics?.size_mb ?? storage.analysis_cache_mb ?? 0) * 10) / 10} MB
            </span>
          </div>
          <div className="p-3 rounded-lg border border-border bg-elevated">
            <span className="text-[10px] font-mono text-muted block uppercase">Telemetry Logs</span>
            <span className="text-sm font-mono font-bold text-text">
              {Math.round((storage.tiers?.telemetry?.size_mb ?? storage.telemetry_mb ?? 0) * 10) / 10} MB
            </span>
          </div>
        </div>
      </div>

      {/* 1-Click Operations */}
      <div className="p-4 rounded-xl border border-border bg-panel space-y-3">
        <h3 className="text-xs font-bold font-ui uppercase tracking-wider text-muted">
          1-Click Maintenance Operations
        </h3>

        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-5 gap-3">
          <div className="p-3 rounded-xl border border-border bg-elevated flex flex-col justify-between space-y-3">
            <div>
              <h4 className="text-xs font-bold text-text">Purge Ephemeral Cache</h4>
              <p className="text-[11px] font-mono text-muted mt-1 leading-normal">
                Removes raw tick buffers &gt;7 days old. Preserves all order/audit records.
              </p>
            </div>
            <button
              type="button"
              onClick={() => onPurgeStorage?.(false)}
              disabled={actionInProgress === 'purge_storage'}
              className="w-full py-1.5 px-3 rounded-lg text-xs font-mono font-bold bg-panel hover:bg-highlight border border-border text-text cursor-pointer"
            >
              {actionInProgress === 'purge_storage' ? 'Purging…' : '🧹 Run Purge'}
            </button>
          </div>

          <div className="p-3 rounded-xl border border-border bg-elevated flex flex-col justify-between space-y-3">
            <div>
              <h4 className="text-xs font-bold text-text">Vacuum SQLite Databases</h4>
              <p className="text-[11px] font-mono text-muted mt-1 leading-normal">
                Checkpoints WAL logs, recovers fragmented pages, and executes VACUUM.
              </p>
            </div>
            <button
              type="button"
              onClick={() => onPurgeStorage?.(true)}
              disabled={actionInProgress === 'purge_storage'}
              className="w-full py-1.5 px-3 rounded-lg text-xs font-mono font-bold bg-panel hover:bg-highlight border border-border text-text cursor-pointer"
            >
              {actionInProgress === 'purge_storage' ? 'Vacuuming…' : '🗄️ Purge & Vacuum'}
            </button>
          </div>

          <div className="p-3 rounded-xl border border-border bg-elevated flex flex-col justify-between space-y-3">
            <div>
              <h4 className="text-xs font-bold text-text">Sync Post-Market EOD</h4>
              <p className="text-[11px] font-mono text-muted mt-1 leading-normal">
                Delta-syncs missing daily bars for NIFTY500 and checkpoints envelope stores.
              </p>
            </div>
            <button
              type="button"
              onClick={onTriggerEODSync}
              disabled={actionInProgress === 'sync_eod'}
              className="w-full py-1.5 px-3 rounded-lg text-xs font-mono font-bold bg-panel hover:bg-highlight border border-border text-text cursor-pointer"
            >
              {actionInProgress === 'sync_eod' ? 'Syncing…' : '📊 Sync EOD Bars'}
            </button>
          </div>

          <div className="p-3 rounded-xl border border-border bg-elevated flex flex-col justify-between space-y-3">
            <div>
              <h4 className="text-xs font-bold text-text">Sync Fundamentals</h4>
              <p className="text-[11px] font-mono text-muted mt-1 leading-normal">
                Synchronizes financial metrics, balance sheets, and forensic models.
              </p>
            </div>
            <button
              type="button"
              onClick={onTriggerFundamentalsSync}
              disabled={actionInProgress === 'sync_fundamentals'}
              className="w-full py-1.5 px-3 rounded-lg text-xs font-mono font-bold bg-panel hover:bg-highlight border border-border text-text cursor-pointer"
            >
              {actionInProgress === 'sync_fundamentals' ? 'Syncing…' : '📑 Sync Financials'}
            </button>
          </div>

          <div className="p-3 rounded-xl border border-border bg-elevated flex flex-col justify-between space-y-3">
            <div>
              <div className="flex items-center justify-between gap-1">
                <h4 className="text-xs font-bold text-text">Reconcile Legacy WS</h4>
                <span
                  className={`text-[10px] font-mono font-bold ${
                    retainedOutOfScopeCount > 0 ? 'text-gold' : 'text-emerald'
                  }`}
                >
                  {retainedOutOfScopeCount} legacy
                </span>
              </div>
              <p className="text-[11px] font-mono text-muted mt-1 leading-normal">
                Prunes unexposed out-of-scope legacy WS symbols while preserving active positions &amp; alerts.
              </p>
            </div>
            <button
              type="button"
              onClick={onReconcileSubscriptions}
              disabled={actionInProgress === 'reconcile_ws'}
              className="w-full py-1.5 px-3 rounded-lg text-xs font-mono font-bold bg-panel hover:bg-highlight border border-border text-text cursor-pointer"
            >
              {actionInProgress === 'reconcile_ws' ? 'Reconciling…' : '🔌 Reconcile Legacy WS'}
            </button>
          </div>
        </div>
      </div>
    </div>
  )
}
