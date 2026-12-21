import { useState, useMemo, useRef, useEffect, useCallback } from 'react'
import { useVirtualizer } from '@tanstack/react-virtual'
import MultiSelectDropdown from '../../Common/MultiSelectDropdown'
import { isAllOrEmpty, normalizeToSet } from '../../../utils/sentinelIntel'
import { useClientErrorStore } from '../../../store/clientErrorStore'
import { useWsHealthStore } from '../../../utils/multiplexStream'

/**
 * OpsIncidentsTab — Unified Backend + Client WS/Scanner Deduplicated Incidents (P0-P3).
 * Virtualized via `@tanstack/react-virtual` (no 40-item cap) with progressive-disclosure
 * accordions for raw JSON payloads, heartbeat logs, and debug telemetry.
 */
export default function OpsIncidentsTab({
  incidents = [],
  counts = { P0: 0, P1: 0, P2: 0, P3: 0 },
  telem = {},
  scopeFilter = 'TODAY',
  onScopeChange,
  onClearIncidents,
  actionInProgress = '',
  addToast,
}) {
  const clientErrors = useClientErrorStore((s) => s.errors)
  const heartbeats = useClientErrorStore((s) => s.heartbeats)
  const clearClientErrors = useClientErrorStore((s) => s.clearClientErrors)
  const wsHealth = useWsHealthStore((s) => s)

  const [searchQuery, setSearchQuery] = useState('')
  const [selectedPriority, setSelectedPriority] = useState(() => new Set())
  const [selectedComponent, setSelectedComponent] = useState(() => new Set())
  const [groupSimilar, setGroupSimilar] = useState(true)
  const [expandedTracebacks, setExpandedTracebacks] = useState({})
  const [copiedIncKey, setCopiedIncKey] = useState(null)
  const copyResetTimerRef = useRef(null)
  const listScrollRef = useRef(null)

  useEffect(() => {
    return () => {
      if (copyResetTimerRef.current) clearTimeout(copyResetTimerRef.current)
    }
  }, [])

  const unifiedIncidents = useMemo(
    () => [...clientErrors, ...incidents],
    [clientErrors, incidents]
  )

  const mergedCounts = useMemo(() => {
    const next = { ...counts }
    for (const ce of clientErrors) {
      const p = ce.priority || 'P2'
      next[p] = (next[p] || 0) + (ce._repeatCount || 1)
    }
    return next
  }, [counts, clientErrors])

  const componentOptions = useMemo(() => {
    const map = new Map()
    for (const inc of unifiedIncidents) {
      const comp = (inc.component || 'GENERAL').toUpperCase()
      map.set(comp, (map.get(comp) || 0) + (inc._repeatCount || 1))
    }
    return Array.from(map.entries())
      .sort((a, b) => b[1] - a[1])
      .map(([comp, count]) => ({ value: comp, label: comp, count }))
  }, [unifiedIncidents])

  const filteredIncidents = useMemo(() => {
    return unifiedIncidents.filter((inc) => {
      if (!isAllOrEmpty(selectedPriority)) {
        const pSet = normalizeToSet(selectedPriority)
        if (!pSet.has(inc.priority)) return false
      }
      if (!isAllOrEmpty(selectedComponent)) {
        const cSet = normalizeToSet(selectedComponent)
        const comp = (inc.component || 'GENERAL').toUpperCase()
        if (!Array.from(cSet).some((target) => comp.includes(target))) return false
      }
      if (searchQuery.trim()) {
        const q = searchQuery.toLowerCase()
        const match =
          inc.reason?.toLowerCase().includes(q) ||
          inc.component?.toLowerCase().includes(q) ||
          inc.incident_id?.toLowerCase().includes(q) ||
          inc.action_taken?.toLowerCase().includes(q)
        if (!match) return false
      }
      return true
    })
  }, [unifiedIncidents, selectedPriority, selectedComponent, searchQuery])

  const displayedIncidents = useMemo(() => {
    if (!groupSimilar) {
      return filteredIncidents.map((inc) => ({ ...inc, _repeatCount: inc._repeatCount || 1 }))
    }
    const grouped = new Map()
    for (const inc of filteredIncidents) {
      const sig =
        inc._sig ||
        `${inc.priority || 'P2'}|${inc.component || 'SYSTEM'}|${inc.event_type || 'INCIDENT'}|${inc.reason || ''}`
      if (!grouped.has(sig)) {
        grouped.set(sig, { ...inc, _repeatCount: inc._repeatCount || 1 })
      } else {
        grouped.get(sig)._repeatCount += inc._repeatCount || 1
      }
    }
    return Array.from(grouped.values())
  }, [filteredIncidents, groupSimilar])

  const rowVirtualizer = useVirtualizer({
    count: displayedIncidents.length,
    getScrollElement: () => listScrollRef.current,
    estimateSize: () => 96,
    overscan: 8,
    initialRect: { width: 1000, height: 520 },
  })

  const toggleTraceback = (id) => {
    setExpandedTracebacks((prev) => ({ ...prev, [id]: !prev[id] }))
  }

  const handleCopyIncident = useCallback(
    (inc, incKey) => {
      try {
        const parts = [
          `[${inc.priority || 'P2'}] ${inc.component || 'SYSTEM'} • ${inc.event_type || 'INCIDENT'} ${
            inc.incident_id ? `[${inc.incident_id}]` : ''
          }`.trim(),
          `Time: ${inc.timestamp ? new Date(inc.timestamp).toLocaleString('en-IN') : 'N/A'}`,
          `Error: ${inc.reason || 'Unhandled System Condition'}`,
          inc._repeatCount > 1 ? `Occurrences: ${inc._repeatCount}` : null,
          inc.action_taken ? `Remediation: ${inc.action_taken}` : null,
          inc.details?.traceback ? `\nTraceback:\n${inc.details.traceback}` : null,
        ].filter(Boolean)
        navigator.clipboard.writeText(parts.join('\n'))
        setCopiedIncKey(incKey)
        if (copyResetTimerRef.current) clearTimeout(copyResetTimerRef.current)
        copyResetTimerRef.current = setTimeout(() => setCopiedIncKey(null), 2000)
        addToast?.({ title: 'Copied to Clipboard', message: 'Incident error details copied.', type: 'info' })
      } catch {
        // ignore clipboard permission errors
      }
    },
    [addToast]
  )

  const handleClearAll = () => {
    clearClientErrors()
    onClearIncidents?.()
  }

  const recs = Array.isArray(telem.recommendations) ? telem.recommendations : []
  const errorPatterns = Object.entries(telem.top_error_patterns || {})
  const eventBreakdown = Object.entries(telem.event_breakdown || {})
  const virtualItems = rowVirtualizer.getVirtualItems()
  const useVirtual = virtualItems.length > 0

  return (
    <div className="space-y-3 max-w-6xl mx-auto">
      {/* Filter Toolbar */}
      <div className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-xl border border-border bg-panel">
        <div className="flex items-center gap-1.5 flex-wrap">
          <span className="text-[11px] font-mono text-muted mr-1">Priority:</span>
          {['ALL', 'P0', 'P1', 'P2', 'P3'].map((p) => {
            const pSet = normalizeToSet(selectedPriority)
            const isActive = p === 'ALL' ? isAllOrEmpty(selectedPriority) : pSet.has(p)
            const color =
              p === 'P0'
                ? 'var(--color-rose)'
                : p === 'P1'
                  ? 'var(--color-gold)'
                  : p === 'P2'
                    ? 'var(--color-sapphire)'
                    : 'var(--color-muted)'
            return (
              <button
                key={p}
                type="button"
                onClick={() => {
                  if (p === 'ALL') {
                    setSelectedPriority(new Set())
                  } else {
                    const next = new Set(pSet)
                    if (next.has(p)) next.delete(p)
                    else next.add(p)
                    setSelectedPriority(next)
                  }
                }}
                className={`px-2 py-0.5 rounded text-[11px] font-mono font-bold cursor-pointer transition-all border ${
                  isActive ? 'bg-elevated' : 'border-transparent text-muted hover:text-text'
                }`}
                style={{
                  borderColor: isActive ? color : 'transparent',
                  color: isActive ? color : undefined,
                }}
              >
                {p === 'ALL' ? 'All' : `${p} (${mergedCounts[p] || 0})`}
              </button>
            )
          })}

          <div className="h-3 w-px bg-border mx-1" />
          <MultiSelectDropdown
            title="Component"
            allLabel="All Components"
            options={componentOptions}
            selected={selectedComponent}
            onChange={setSelectedComponent}
            colorTheme="gold"
            className="w-auto"
          />

          <div className="h-3 w-px bg-border mx-1" />
          {['TODAY', 'SESSION', 'ALL'].map((sc) => (
            <button
              key={sc}
              type="button"
              onClick={() => onScopeChange?.(sc)}
              className={`px-2 py-0.5 rounded text-[11px] font-mono cursor-pointer border ${
                scopeFilter === sc
                  ? 'bg-elevated border-sapphire text-sapphire font-bold'
                  : 'border-transparent text-muted hover:text-text'
              }`}
            >
              {sc === 'TODAY' ? 'Today (IST)' : sc === 'SESSION' ? 'Current Session' : 'All Logs'}
            </button>
          ))}

          <button
            type="button"
            onClick={() => setGroupSimilar((v) => !v)}
            className={`px-2 py-0.5 rounded text-[11px] font-mono cursor-pointer border ${
              groupSimilar
                ? 'bg-sapphire/15 border-sapphire/40 text-sapphire font-bold'
                : 'bg-elevated border-border text-muted'
            }`}
          >
            {groupSimilar ? '✓ Grouped' : 'Ungrouped'}
          </button>
        </div>

        <div className="flex items-center gap-2">
          <input
            type="text"
            placeholder="Search error, component, ID…"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            className="px-2.5 py-1 text-xs font-mono bg-elevated border border-border rounded-lg outline-none w-48 focus:border-gold text-text"
          />
          <button
            type="button"
            onClick={handleClearAll}
            disabled={actionInProgress === 'clear_incidents'}
            className="text-[11px] font-mono text-muted hover:text-rose cursor-pointer px-2 py-1 rounded border border-border bg-elevated transition-colors"
          >
            Clear All
          </button>
        </div>
      </div>

      {/* Virtualized Incidents List */}
      {displayedIncidents.length === 0 ? (
        <div className="p-10 text-center border border-border rounded-2xl bg-panel/30">
          <h3 className="text-sm font-bold font-ui text-text">No Matching Incidents</h3>
          <p className="text-xs font-mono text-muted mt-1">
            All backend &amp; client streams nominal for the selected filters.
          </p>
        </div>
      ) : (
        <div
          ref={listScrollRef}
          className="max-h-[58vh] overflow-y-auto pr-1 space-y-2 select-text"
          data-virtualized="true"
          data-total-incidents={displayedIncidents.length}
        >
          {useVirtual && (
            <div style={{ height: `${virtualItems[0].start}px` }} aria-hidden="true" />
          )}
          {(useVirtual
            ? virtualItems.map((vi) => ({ inc: displayedIncidents[vi.index], idx: vi.index }))
            : displayedIncidents.map((inc, idx) => ({ inc, idx }))
          ).map(({ inc, idx }) => {
            if (!inc) return null
            const isP0 = inc.priority === 'P0'
            const isP1 = inc.priority === 'P1'
            const pColor = isP0 ? 'var(--color-rose)' : isP1 ? 'var(--color-gold)' : 'var(--color-sapphire)'
            const incKey = inc.incident_id || idx
            const isExpanded = Boolean(expandedTracebacks[incKey])
            const isCopied = copiedIncKey === incKey

            return (
              <div
                key={incKey}
                className="p-3 rounded-xl border text-xs font-mono space-y-1.5 select-text"
                style={{
                  background: isP0 ? 'rgba(255, 79, 123, 0.05)' : 'var(--color-panel)',
                  borderColor: isP0 ? 'rgba(255, 79, 123, 0.35)' : 'var(--color-border)',
                }}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span
                      className="px-2 py-0.5 rounded font-black text-[10px] tracking-wider uppercase"
                      style={{
                        background: isP0
                          ? 'rgba(255, 79, 123, 0.2)'
                          : isP1
                            ? 'rgba(245, 166, 35, 0.2)'
                            : 'rgba(77, 155, 255, 0.15)',
                        color: pColor,
                      }}
                    >
                      {inc.priority || 'P2'}
                    </span>
                    {inc._source === 'CLIENT' && (
                      <span className="px-1.5 py-0.5 rounded text-[9px] font-bold bg-cyan-500/15 border border-cyan-500/35 text-cyan-300">
                        CLIENT
                      </span>
                    )}
                    <span className="text-text font-bold">{inc.component || 'SYSTEM'}</span>
                    <span className="text-muted text-[10px]">• {inc.event_type || 'INCIDENT'}</span>
                    {inc._repeatCount > 1 && (
                      <span className="px-1.5 py-0.5 rounded bg-gold/15 border border-gold/40 text-gold text-[10px] font-bold">
                        ×{inc._repeatCount} occurrences
                      </span>
                    )}
                    {inc.incident_id && (
                      <span className="text-muted/70 text-[10px] font-mono select-text cursor-text bg-elevated px-1.5 py-0.5 rounded border border-border/60">
                        [{inc.incident_id}]
                      </span>
                    )}
                  </div>

                  <div className="flex items-center gap-2 flex-shrink-0">
                    <span className="text-muted text-[11px]">
                      {inc.timestamp ? new Date(inc.timestamp).toLocaleTimeString('en-IN') : 'Just now'}
                    </span>
                    <button
                      type="button"
                      onClick={() => handleCopyIncident(inc, incKey)}
                      className="px-2 py-0.5 rounded text-[10px] font-mono border cursor-pointer"
                      style={{
                        background: isCopied ? 'rgba(0,214,143,0.15)' : 'var(--color-elevated)',
                        borderColor: isCopied ? 'var(--color-emerald)' : 'var(--color-border)',
                        color: isCopied ? 'var(--color-emerald)' : 'var(--color-muted)',
                      }}
                    >
                      {isCopied ? '✓ Copied' : 'Copy Error'}
                    </button>
                  </div>
                </div>

                <div className="text-xs font-bold text-text leading-snug select-text cursor-text">
                  {inc.reason || 'Unhandled System Condition'}
                </div>

                {inc.action_taken && (
                  <div className="text-[11px] text-muted">
                    <span className="opacity-70">Action:</span> <span className="text-text">{inc.action_taken}</span>
                  </div>
                )}

                {(inc.details?.traceback || inc.details) && (
                  <div className="pt-0.5">
                    <button
                      type="button"
                      onClick={() => toggleTraceback(incKey)}
                      className="text-[11px] text-sapphire hover:underline cursor-pointer"
                    >
                      {isExpanded ? '▲ Hide Payload / Traceback' : '▼ Inspect Payload / Traceback'}
                    </button>
                    {isExpanded && (
                      <pre className="mt-1.5 p-2.5 rounded-lg bg-black/50 border border-border/80 text-[10px] font-mono text-muted overflow-auto max-h-56 whitespace-pre-wrap">
                        {inc.details?.traceback || JSON.stringify(inc.details, null, 2)}
                      </pre>
                    )}
                  </div>
                )}
              </div>
            )
          })}
          {useVirtual && (
            <div
              style={{
                height: `${Math.max(0, rowVirtualizer.getTotalSize() - virtualItems[virtualItems.length - 1].end)}px`,
              }}
              aria-hidden="true"
            />
          )}
        </div>
      )}

      {/* Progressive Disclosure Accordions: Telemetry, Heartbeats, Raw JSON */}
      <details className="rounded-xl border border-border bg-panel p-2.5 text-xs font-mono">
        <summary className="cursor-pointer font-bold text-text uppercase tracking-wider select-none">
          Debug Telemetry, Failure Patterns &amp; Advice ({recs.length} advice • {errorPatterns.length} patterns)
        </summary>
        <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5 pt-2.5 mt-2 border-t border-border/50">
          <div className="p-2 rounded-lg bg-elevated border border-border/60 space-y-1">
            <div className="text-[10px] uppercase text-muted font-bold">Recommendations</div>
            {recs.length === 0 ? <p className="text-muted">All indicators nominal.</p> : recs.map((r, i) => <div key={i} className="text-[11px]">{r}</div>)}
          </div>
          <div className="p-2 rounded-lg bg-elevated border border-border/60 space-y-1">
            <div className="text-[10px] uppercase text-muted font-bold">Top Failure Patterns</div>
            {errorPatterns.length === 0 ? <p className="text-muted">No recurring patterns.</p> : errorPatterns.map(([k, v]) => <div key={k} className="flex justify-between text-[11px]"><span className="text-muted truncate">{k}</span><span className="font-bold text-rose">{v}</span></div>)}
          </div>
          <div className="p-2 rounded-lg bg-elevated border border-border/60 space-y-1">
            <div className="text-[10px] uppercase text-muted font-bold">Event Breakdown</div>
            {eventBreakdown.length === 0 ? <p className="text-muted">None recorded.</p> : eventBreakdown.map(([k, v]) => <div key={k} className="flex justify-between text-[11px]"><span className="text-muted truncate">{k}</span><span className="font-bold">{v}</span></div>)}
          </div>
        </div>
      </details>

      <details className="rounded-xl border border-border bg-panel p-2.5 text-xs font-mono">
        <summary className="cursor-pointer font-bold text-text uppercase tracking-wider select-none">
          WebSocket Multiplex Raw Telemetry &amp; Heartbeats ({heartbeats.length} recent pings)
        </summary>
        <div className="pt-2 mt-2 border-t border-border/50 space-y-2">
          <pre className="p-2 rounded bg-black/40 border border-border/60 text-[10px] text-muted overflow-auto max-h-40">
            {JSON.stringify(wsHealth, null, 2)}
          </pre>
          {heartbeats.length > 0 && (
            <div className="text-[10px] text-muted max-h-32 overflow-auto space-y-0.5">
              {heartbeats.slice(0, 15).map((hb, i) => (
                <div key={`${hb.ts}-${i}`}>
                  {hb.ts.slice(11, 19)} • ch={hb.channel} • seq={hb.seq ?? '—'}
                </div>
              ))}
            </div>
          )}
        </div>
      </details>
    </div>
  )
}
