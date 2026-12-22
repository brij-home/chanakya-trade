import { useCallback, useEffect, useState } from 'react'
import { Download, RefreshCw, Search, X, ChevronLeft, ChevronRight } from 'lucide-react'
import { getBaseUrl, useChatStore } from '../../store/chatStore'
import { useWorkspaceStore } from '../../store/workspaceStore'
import { inspectInDrawer } from '../../store/overlayStore'
import { createVisibilityInterval } from '../../utils/visibilityPoll'

const DRAWER_TABS = [
  { id: 'orders', label: 'Orders' },
  { id: 'spreads', label: 'Spreads' },
  { id: 'pnl', label: 'P&L / Recon' },
  { id: 'rejects', label: 'Rejects / Audit' },
  { id: 'ledger', label: 'SQLite Ledger' },
]

const LEDGER_PAGE_SIZE = 50

function statusTone(status) {
  const s = String(status || '').toUpperCase()
  if (s.includes('FILL') || s === 'COMPLETE' || s === 'OK') return 'var(--tone-profit)'
  if (s === 'REJECTED' || s === 'UNKNOWN_FREEZE' || s === 'PARTIAL_UNWIND_REQUIRED' || s === 'DISPUTED') {
    return 'var(--tone-loss)'
  }
  if (s === 'OPEN' || s === 'PARTIALLY_FILLED' || s === 'SUBMITTING' || s === 'DEGRADED' || s === 'PARTIAL') {
    return 'var(--tone-warn)'
  }
  return 'var(--color-muted)'
}

/**
 * BottomExecutionDrawer — Docked, collapsible Execution & Ledger drawer.
 * Strictly lazy polling: fetches ONLY the endpoint for the currently active tab
 * while the drawer is open, preventing unnecessary SQLite/broker load.
 */
export default function BottomExecutionDrawer() {
  const port = useChatStore((s) => s.port)
  const isOpen = useWorkspaceStore((s) => s.bottomDrawerOpen)
  const activeTab = useWorkspaceStore((s) => s.bottomDrawerTab)
  const setActiveTab = useWorkspaceStore((s) => s.setBottomDrawerTab)
  const setOpen = useWorkspaceStore((s) => s.setBottomDrawerOpen)

  const [summary, setSummary] = useState(null)
  const [orders, setOrders] = useState([])
  const [ordersTotal, setOrdersTotal] = useState(0)
  const [ledgerOffset, setLedgerOffset] = useState(0)
  const [spreads, setSpreads] = useState([])
  const [recon, setRecon] = useState(null)
  const [auditLogs, setAuditLogs] = useState([])
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('ALL')
  const [modeFilter, setModeFilter] = useState('ALL')
  const [loading, setLoading] = useState(false)
  const [errorMsg, setErrorMsg] = useState(null)

  const fetchActiveTab = useCallback(async () => {
    if (!port || !isOpen) return
    const base = getBaseUrl(port)
    setLoading(true)
    setErrorMsg(null)
    try {
      // Lightweight summary badge refresh alongside active tab
      const summaryPromise = fetch(`${base}/api/orders/summary`, { signal: AbortSignal.timeout(4000) })
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null)

      if (activeTab === 'orders' || activeTab === 'ledger') {
        const params = new URLSearchParams({
          limit: String(activeTab === 'ledger' ? LEDGER_PAGE_SIZE : 100),
          offset: String(activeTab === 'ledger' ? ledgerOffset : 0),
        })
        if (statusFilter && statusFilter !== 'ALL') params.set('status', statusFilter)
        if (modeFilter && modeFilter !== 'ALL') params.set('mode', modeFilter)
        if (search.trim()) params.set('search', search.trim())

        const [sumData, ordRes] = await Promise.all([
          summaryPromise,
          fetch(`${base}/api/orders?${params.toString()}`, { signal: AbortSignal.timeout(4500) }),
        ])
        if (sumData) setSummary(sumData)
        if (ordRes.ok) {
          const data = await ordRes.json()
          setOrders(Array.isArray(data?.orders) ? data.orders : [])
          setOrdersTotal(Number(data?.total || 0))
          setErrorMsg(data?.status === 'UNAVAILABLE' ? data?.reason || 'orders.db unavailable' : null)
        } else {
          setErrorMsg(`HTTP ${ordRes.status} loading orders`)
        }
      } else if (activeTab === 'spreads') {
        const [sumData, sprRes] = await Promise.all([
          summaryPromise,
          fetch(`${base}/api/orders/spreads?limit=50`, { signal: AbortSignal.timeout(4500) }),
        ])
        if (sumData) setSummary(sumData)
        if (sprRes.ok) {
          const data = await sprRes.json()
          setSpreads(Array.isArray(data?.spreads) ? data.spreads : [])
        } else {
          setErrorMsg(`HTTP ${sprRes.status} loading spreads`)
        }
      } else if (activeTab === 'pnl') {
        const [sumData, recRes] = await Promise.all([
          summaryPromise,
          fetch(`${base}/api/reconciliation`, { signal: AbortSignal.timeout(6000) }),
        ])
        if (sumData) setSummary(sumData)
        if (recRes.ok) {
          setRecon(await recRes.json())
        } else {
          setRecon(null)
          setErrorMsg(`HTTP ${recRes.status} loading reconciliation`)
        }
      } else if (activeTab === 'rejects') {
        const [sumData, audRes, rejRes] = await Promise.all([
          summaryPromise,
          fetch(`${base}/api/audit/logs?limit=100`, { signal: AbortSignal.timeout(4500) }),
          fetch(
            `${base}/api/orders?status=REJECTED,UNKNOWN_FREEZE,PARTIAL_UNWIND_REQUIRED&limit=50`,
            { signal: AbortSignal.timeout(4500) }
          ),
        ])
        if (sumData) setSummary(sumData)
        if (audRes.ok) {
          const audData = await audRes.json()
          setAuditLogs(Array.isArray(audData?.logs) ? audData.logs : [])
        } else {
          setErrorMsg(`HTTP ${audRes.status} loading audit trail`)
        }
        if (rejRes.ok) {
          const rejData = await rejRes.json()
          setOrders(Array.isArray(rejData?.orders) ? rejData.orders : [])
        }
      }
    } catch {
      setErrorMsg('Backend unreachable')
    } finally {
      setLoading(false)
    }
  }, [port, isOpen, activeTab, search, statusFilter, modeFilter, ledgerOffset])

  useEffect(() => {
    if (!isOpen) return
    fetchActiveTab()
    return createVisibilityInterval(fetchActiveTab, 10_000)
  }, [isOpen, fetchActiveTab])

  const exportUrl = (() => {
    const params = new URLSearchParams()
    if (statusFilter && statusFilter !== 'ALL') params.set('status', statusFilter)
    if (modeFilter && modeFilter !== 'ALL') params.set('mode', modeFilter)
    if (search.trim()) params.set('search', search.trim())
    const qs = params.toString()
    return `${getBaseUrl(port)}/api/orders/export${qs ? `?${qs}` : ''}`
  })()

  const showOrderFilters = activeTab === 'orders' || activeTab === 'ledger'
  const totalPages = Math.max(1, Math.ceil(ordersTotal / LEDGER_PAGE_SIZE))
  const currentPage = Math.floor(ledgerOffset / LEDGER_PAGE_SIZE) + 1

  return (
    <section
      className="flex flex-col h-full min-h-0 overflow-hidden font-ui"
      style={{ background: 'var(--surface-raised)' }}
      aria-label="Execution and ledger drawer"
      data-testid="bottom-execution-drawer"
    >
      {/* Slim header & tabs */}
      <div
        className="flex items-center justify-between gap-2 px-2 border-b flex-shrink-0"
        style={{ height: '28px', borderColor: 'var(--border-hairline)', background: 'var(--surface-overlay)' }}
      >
        <div className="flex items-center gap-0.5 overflow-x-auto no-scrollbar">
          {DRAWER_TABS.map((t) => {
            const active = activeTab === t.id
            let count = null
            if (summary) {
              if (t.id === 'orders' || t.id === 'ledger') count = summary.total
              else if (t.id === 'spreads') count = summary.active_spreads
              else if (t.id === 'rejects') count = (summary.rejected || 0) + (summary.unknown_freeze || 0)
            }
            return (
              <button
                key={t.id}
                type="button"
                onClick={() => {
                  setLedgerOffset(0)
                  setActiveTab(t.id)
                }}
                className="flex items-center gap-1 px-2 h-6 rounded text-[11px] font-mono font-semibold cursor-pointer whitespace-nowrap"
                style={
                  active
                    ? { background: 'var(--surface-base)', color: 'var(--tone-warn)', borderBottom: '1.5px solid var(--tone-warn)' }
                    : { color: 'var(--color-muted)' }
                }
              >
                <span>{t.label}</span>
                {count != null && <span className="text-[10px] opacity-75">{count}</span>}
              </button>
            )
          })}
        </div>

        <div className="flex items-center gap-1.5 flex-shrink-0">
          {showOrderFilters && (
            <>
              <div className="hidden sm:flex items-center gap-1 px-1.5 h-5 rounded border" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}>
                <Search className="w-3 h-3" style={{ color: 'var(--color-muted)' }} />
                <input
                  type="text"
                  value={search}
                  onChange={(e) => {
                    setLedgerOffset(0)
                    setSearch(e.target.value)
                  }}
                  placeholder="Search order / symbol"
                  className="bg-transparent outline-none text-[10px] font-mono w-32"
                  style={{ color: 'var(--color-text)' }}
                />
              </div>
              <select
                value={modeFilter}
                onChange={(e) => {
                  setLedgerOffset(0)
                  setModeFilter(e.target.value)
                }}
                className="h-5 px-1 rounded border text-[10px] font-mono outline-none"
                style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-text-dim)' }}
                aria-label="Filter order mode"
              >
                <option value="ALL">MODE: ALL</option>
                <option value="PAPER">PAPER</option>
                <option value="LIVE">LIVE</option>
              </select>
              <select
                value={statusFilter}
                onChange={(e) => {
                  setLedgerOffset(0)
                  setStatusFilter(e.target.value)
                }}
                className="h-5 px-1 rounded border text-[10px] font-mono outline-none"
                style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-text-dim)' }}
                aria-label="Filter order status"
              >
                <option value="ALL">ALL</option>
                <option value="OPEN,PARTIALLY_FILLED">OPEN</option>
                <option value="FILLED,FILLED_PAPER,FILLED_LIVE">FILLED</option>
                <option value="REJECTED">REJECTED</option>
                <option value="UNKNOWN_FREEZE">UNKNOWN_FREEZE</option>
              </select>
              <a
                href={exportUrl}
                download="chanakya_orders_ledger.csv"
                className="flex items-center gap-1 px-1.5 h-5 rounded border text-[10px] font-mono"
                style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)', color: 'var(--color-text-dim)' }}
                title="Export filtered SQLite orders.db rows to CSV (max 5,000 rows)"
              >
                <Download className="w-3 h-3" />
                <span className="hidden md:inline">CSV</span>
              </a>
            </>
          )}
          <button
            type="button"
            onClick={fetchActiveTab}
            className="p-1 rounded hover:bg-white/10 cursor-pointer"
            style={{ color: 'var(--color-muted)' }}
            title="Refresh active tab"
            aria-label="Refresh execution drawer"
          >
            <RefreshCw className={`w-3 h-3 ${loading ? 'animate-spin' : ''}`} />
          </button>
          <button
            type="button"
            onClick={() => setOpen(false)}
            className="p-1 rounded hover:bg-white/10 cursor-pointer"
            style={{ color: 'var(--color-muted)' }}
            title="Collapse drawer"
            aria-label="Collapse execution drawer"
          >
            <X className="w-3 h-3" />
          </button>
        </div>
      </div>

      {/* Tab Body */}
      <div className="flex-1 min-h-0 overflow-auto">
        {activeTab === 'spreads' ? (
          spreads.length === 0 ? (
            <div className="p-4 text-xs font-mono" style={{ color: 'var(--color-muted)' }}>
              {errorMsg || 'No active multi-leg spreads recorded in orders.db.'}
            </div>
          ) : (
            <table className="w-full text-left border-collapse font-mono text-[11px]">
              <thead className="sticky top-0" style={{ background: 'var(--surface-overlay)', color: 'var(--color-muted)' }}>
                <tr className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                  <th className="density-cell">Spread ID</th>
                  <th className="density-cell">Strategy</th>
                  <th className="density-cell">Underlying</th>
                  <th className="density-cell">Status</th>
                  <th className="density-cell text-right">Legs</th>
                </tr>
              </thead>
              <tbody>
                {spreads.map((sp) => (
                  <tr key={sp.spread_id || sp.id} className="border-b hover:bg-white/5" style={{ borderColor: 'var(--border-hairline)' }}>
                    <td className="density-cell">{sp.spread_id || sp.id}</td>
                    <td className="density-cell">{sp.strategy || sp.strategy_name || 'SPREAD'}</td>
                    <td className="density-cell font-bold">{sp.underlying || sp.symbol || '—'}</td>
                    <td className="density-cell" style={{ color: statusTone(sp.status) }}>{sp.status || '—'}</td>
                    <td className="density-cell text-right">{Array.isArray(sp.legs) ? sp.legs.length : sp.leg_count ?? '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        ) : activeTab === 'pnl' ? (
          <div className="p-3 text-xs font-mono space-y-2.5">
            <div className="grid grid-cols-2 sm:grid-cols-5 gap-2">
              {[
                { label: 'Recon Status', val: recon?.status || (errorMsg ? 'UNAVAILABLE' : 'CHECKING'), color: statusTone(recon?.status) },
                { label: 'Internal Cash', val: recon?.cash_internal != null ? `₹${Number(recon.cash_internal).toLocaleString('en-IN')}` : '—' },
                { label: 'Broker Cash', val: recon?.cash_broker != null ? `₹${Number(recon.cash_broker).toLocaleString('en-IN')}` : '—' },
                { label: 'Cash Diff', val: recon?.cash_diff != null ? `₹${Number(recon.cash_diff).toLocaleString('en-IN')}` : '—', color: Math.abs(Number(recon?.cash_diff || 0)) > 100 ? 'var(--tone-loss)' : undefined },
                { label: 'Unrealized Diff', val: recon?.unrealized_pnl_diff != null ? `₹${Number(recon.unrealized_pnl_diff).toLocaleString('en-IN')}` : '—' },
              ].map((item) => (
                <div key={item.label} className="rounded border p-2" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}>
                  <div className="text-[10px] uppercase" style={{ color: 'var(--color-muted)' }}>{item.label}</div>
                  <div className="text-xs font-bold mt-0.5 truncate" style={{ color: item.color || 'var(--color-text)' }}>{item.val}</div>
                </div>
              ))}
            </div>
            {recon?.broker_account_id && (
              <div className="text-[10px]" style={{ color: 'var(--color-muted)' }}>
                Account: <span className="font-bold text-text">{recon.broker_account_id}</span> • Snapshot: {recon.broker_snapshot_at || '—'} • Corr: {recon.correlation_id || '—'}
              </div>
            )}
            {recon?.reason && (
              <div className="rounded border p-2 text-[11px]" style={{ background: 'rgba(245,158,11,0.08)', borderColor: 'rgba(245,158,11,0.3)', color: 'var(--tone-warn)' }}>
                {recon.reason}
              </div>
            )}
            {Array.isArray(recon?.discrepancies) && recon.discrepancies.length > 0 && (
              <table className="w-full text-left border-collapse font-mono text-[11px]">
                <thead style={{ background: 'var(--surface-overlay)', color: 'var(--color-muted)' }}>
                  <tr className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                    <th className="density-cell">Symbol</th>
                    <th className="density-cell">Type</th>
                    <th className="density-cell text-right">Int Qty</th>
                    <th className="density-cell text-right">Brk Qty</th>
                    <th className="density-cell text-right">Price Diff</th>
                    <th className="density-cell">Fix</th>
                  </tr>
                </thead>
                <tbody>
                  {recon.discrepancies.map((d, i) => (
                    <tr key={`${d.symbol}-${i}`} className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                      <td className="density-cell font-bold">{d.symbol}</td>
                      <td className="density-cell" style={{ color: 'var(--tone-loss)' }}>{d.discrepancy_type}</td>
                      <td className="density-cell text-right">{d.internal_qty}</td>
                      <td className="density-cell text-right">{d.broker_qty}</td>
                      <td className="density-cell text-right">₹{Number(d.price_diff || 0).toFixed(2)}</td>
                      <td className="density-cell truncate max-w-[260px]" title={d.actionable_fix}>{d.actionable_fix}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        ) : activeTab === 'rejects' ? (
          <div className="p-2 space-y-2 font-mono text-[11px]">
            {orders.length > 0 && (
              <div>
                <div className="text-[10px] uppercase font-bold px-1 mb-1" style={{ color: 'var(--tone-loss)' }}>
                  Rejected / Frozen Orders ({orders.length})
                </div>
                <table className="w-full text-left border-collapse">
                  <thead style={{ background: 'var(--surface-overlay)', color: 'var(--color-muted)' }}>
                    <tr className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                      <th className="density-cell">Time</th>
                      <th className="density-cell">Status</th>
                      <th className="density-cell">Symbol</th>
                      <th className="density-cell">Code</th>
                      <th className="density-cell">Reason</th>
                    </tr>
                  </thead>
                  <tbody>
                    {orders.map((o) => (
                      <tr key={o.order_id} className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                        <td className="density-cell whitespace-nowrap" style={{ color: 'var(--color-muted)' }}>{o.updated_at ? String(o.updated_at).slice(11, 19) : '—'}</td>
                        <td className="density-cell font-bold" style={{ color: statusTone(o.status) }}>{o.status}</td>
                        <td className="density-cell font-bold">{o.symbol}</td>
                        <td className="density-cell">{o.rejection_code || '—'}</td>
                        <td className="density-cell truncate max-w-[300px]" title={o.rejection_reason || ''}>{o.rejection_reason || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <div>
              <div className="text-[10px] uppercase font-bold px-1 mb-1" style={{ color: 'var(--color-muted)' }}>
                Immutable Audit Trail ({auditLogs.length})
              </div>
              {auditLogs.length === 0 ? (
                <div className="p-2 text-xs" style={{ color: 'var(--color-muted)' }}>
                  {errorMsg || 'No audit entries recorded.'}
                </div>
              ) : (
                <table className="w-full text-left border-collapse">
                  <thead style={{ background: 'var(--surface-overlay)', color: 'var(--color-muted)' }}>
                    <tr className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                      <th className="density-cell">Time</th>
                      <th className="density-cell">Event</th>
                      <th className="density-cell">Mode</th>
                      <th className="density-cell">Actor</th>
                      <th className="density-cell">Payload</th>
                    </tr>
                  </thead>
                  <tbody>
                    {auditLogs.map((log) => (
                      <tr key={log.event_id || log.id} className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                        <td className="density-cell whitespace-nowrap" style={{ color: 'var(--color-muted)' }}>
                          {log.timestamp ? String(log.timestamp).slice(11, 19) : '—'}
                        </td>
                        <td className="density-cell font-bold">{log.event_type}</td>
                        <td className="density-cell">{log.mode}</td>
                        <td className="density-cell">{log.actor}</td>
                        <td className="density-cell max-w-[320px] truncate" title={log.payload_json || ''}>{log.payload_json || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </div>
        ) : errorMsg ? (
          <div className="p-4 text-xs font-mono" style={{ color: 'var(--color-muted)' }}>
            SQLite Ledger UNAVAILABLE: {errorMsg}
          </div>
        ) : orders.length === 0 ? (
          <div className="p-4 text-xs font-mono" style={{ color: 'var(--color-muted)' }}>
            No matching rows in orders.db ledger.
          </div>
        ) : (
          <div className="flex flex-col h-full">
            <div className="flex-1 overflow-auto">
              <table className="w-full text-left border-collapse font-mono text-[11px]">
                <thead className="sticky top-0 z-10" style={{ background: 'var(--surface-overlay)', color: 'var(--color-muted)' }}>
                  <tr className="border-b" style={{ borderColor: 'var(--border-hairline)' }}>
                    <th className="density-cell">Time</th>
                    <th className="density-cell">Mode</th>
                    <th className="density-cell">Status</th>
                    <th className="density-cell">Symbol</th>
                    <th className="density-cell">Side</th>
                    <th className="density-cell text-right">Qty/Fill</th>
                    <th className="density-cell text-right">Price</th>
                    <th className="density-cell text-right">Avg Fill</th>
                    <th className="density-cell">Order ID</th>
                    <th className="density-cell">Reason</th>
                  </tr>
                </thead>
                <tbody>
                  {orders.map((o) => (
                    <tr
                      key={o.order_id}
                      onClick={() =>
                        inspectInDrawer(
                          {
                            kind: 'order',
                            title: `${o.symbol || 'ORDER'} · ${o.side || '—'}`,
                            subtitle: `${o.status || 'UNKNOWN'} (${o.mode || '—'})`,
                            data: {
                              order_id: o.order_id,
                              broker_order_id: o.broker_order_id || '—',
                              quantity: o.quantity,
                              filled_qty: o.filled_quantity ?? 0,
                              price: o.price ?? '—',
                              avg_fill: o.average_fill_price ?? '—',
                              updated_at: o.updated_at || '—',
                              reason: o.rejection_reason || o.rejection_code || '—',
                            },
                          },
                          { workspaceStore: useWorkspaceStore }
                        )
                      }
                      className="border-b hover:bg-white/5 cursor-pointer"
                      style={{ borderColor: 'var(--border-hairline)' }}
                      title="Click to inspect order details in right drawer"
                    >
                      <td className="density-cell whitespace-nowrap" style={{ color: 'var(--color-muted)' }}>
                        {o.updated_at ? String(o.updated_at).slice(11, 19) : '—'}
                      </td>
                      <td className="density-cell font-bold">{o.mode || '—'}</td>
                      <td className="density-cell font-bold whitespace-nowrap" style={{ color: statusTone(o.status) }}>
                        {o.status || '—'}
                      </td>
                      <td className="density-cell font-bold whitespace-nowrap">{o.symbol || '—'}</td>
                      <td className="density-cell font-bold" style={{ color: o.side === 'BUY' ? 'var(--tone-profit)' : 'var(--tone-loss)' }}>
                        {o.side || '—'}
                      </td>
                      <td className="density-cell text-right">
                        {o.filled_quantity ?? 0}/{o.quantity ?? 0}
                      </td>
                      <td className="density-cell text-right">{o.price != null ? Number(o.price).toFixed(2) : '—'}</td>
                      <td className="density-cell text-right">{o.average_fill_price != null ? Number(o.average_fill_price).toFixed(2) : '—'}</td>
                      <td className="density-cell" style={{ color: 'var(--color-muted)' }}>{o.order_id}</td>
                      <td className="density-cell max-w-[260px] truncate" title={o.rejection_reason || ''}>
                        {o.rejection_reason || o.rejection_code || '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {activeTab === 'ledger' && totalPages > 1 && (
              <div className="flex items-center justify-between px-2 py-1 border-t font-mono text-[10px]" style={{ borderColor: 'var(--border-hairline)', color: 'var(--color-muted)' }}>
                <span>
                  Page {currentPage}/{totalPages} ({ordersTotal} rows)
                </span>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    disabled={ledgerOffset <= 0}
                    onClick={() => setLedgerOffset((o) => Math.max(0, o - LEDGER_PAGE_SIZE))}
                    className="p-0.5 rounded border disabled:opacity-30 cursor-pointer"
                    style={{ borderColor: 'var(--border-hairline)' }}
                    aria-label="Previous ledger page"
                  >
                    <ChevronLeft className="w-3 h-3" />
                  </button>
                  <button
                    type="button"
                    disabled={ledgerOffset + LEDGER_PAGE_SIZE >= ordersTotal}
                    onClick={() => setLedgerOffset((o) => o + LEDGER_PAGE_SIZE)}
                    className="p-0.5 rounded border disabled:opacity-30 cursor-pointer"
                    style={{ borderColor: 'var(--border-hairline)' }}
                    aria-label="Next ledger page"
                  >
                    <ChevronRight className="w-3 h-3" />
                  </button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
