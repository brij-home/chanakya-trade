import { useState, useMemo, useRef, useEffect, useCallback } from 'react'
import MultiSelectDropdown from '../../Common/MultiSelectDropdown'
import { isAllOrEmpty, normalizeToSet } from '../../../utils/sentinelIntel'

/**
 * OpsIncidentsTab — Prioritized Incidents (P0-P3) + Engineering Telemetry & Failure Patterns.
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
  const [searchQuery, setSearchQuery] = useState('')
  const [selectedPriority, setSelectedPriority] = useState(() => new Set())
  const [selectedComponent, setSelectedComponent] = useState(() => new Set())
  const [groupSimilar, setGroupSimilar] = useState(true)
  const [showTelemetryBox, setShowTelemetryBox] = useState(false)
  const [visibleLimit, setVisibleLimit] = useState(40)
  const [expandedTracebacks, setExpandedTracebacks] = useState({})
  const [copiedIncKey, setCopiedIncKey] = useState(null)
  const copyResetTimerRef = useRef(null)

  useEffect(() => {
    return () => {
      if (copyResetTimerRef.current) clearTimeout(copyResetTimerRef.current)
    }
  }, [])

  const componentOptions = useMemo(() => {
    const map = new Map()
    for (const inc of incidents) {
      const comp = (inc.component || 'GENERAL').toUpperCase()
      map.set(comp, (map.get(comp) || 0) + 1)
    }
    return Array.from(map.entries())
      .sort((a, b) => b[1] - a[1])
      .map(([comp, count]) => ({ value: comp, label: comp, count }))
  }, [incidents])

  const filteredIncidents = useMemo(() => {
    return incidents.filter((inc) => {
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
  }, [incidents, selectedPriority, selectedComponent, searchQuery])

  const displayedIncidents = useMemo(() => {
    if (!groupSimilar) {
      return filteredIncidents.map((inc) => ({ ...inc, _repeatCount: 1 }))
    }
    const grouped = new Map()
    for (const inc of filteredIncidents) {
      const sig = `${inc.priority || 'P2'}|${inc.component || 'SYSTEM'}|${inc.event_type || 'INCIDENT'}|${inc.reason || ''}`
      if (!grouped.has(sig)) {
        grouped.set(sig, { ...inc, _repeatCount: 1 })
      } else {
        grouped.get(sig)._repeatCount += 1
      }
    }
    return Array.from(grouped.values())
  }, [filteredIncidents, groupSimilar])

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
        ]
        if (inc.action_taken) parts.push(`Remediation: ${inc.action_taken}`)
        if (inc.details?.traceback) parts.push(`\nTraceback:\n${inc.details.traceback}`)
        navigator.clipboard.writeText(parts.join('\n'))
        setCopiedIncKey(incKey)
        if (copyResetTimerRef.current) clearTimeout(copyResetTimerRef.current)
        copyResetTimerRef.current = setTimeout(() => setCopiedIncKey(null), 2000)
        addToast?.({ title: 'Copied to Clipboard', message: 'Incident error details copied.', type: 'info' })
      } catch {}
    },
    [addToast]
  )

  const handleCopyTraceback = useCallback(
    (traceback, incKey) => {
      try {
        navigator.clipboard.writeText(traceback || '')
        setCopiedIncKey(`${incKey}-tb`)
        if (copyResetTimerRef.current) clearTimeout(copyResetTimerRef.current)
        copyResetTimerRef.current = setTimeout(() => setCopiedIncKey(null), 2000)
        addToast?.({ title: 'Traceback Copied', message: 'Full traceback copied to clipboard.', type: 'info' })
      } catch {}
    },
    [addToast]
  )

  const recs = Array.isArray(telem.recommendations) ? telem.recommendations : []
  const errorPatterns = Object.entries(telem.top_error_patterns || {})
  const eventBreakdown = Object.entries(telem.event_breakdown || {})

  return (
    <div className="space-y-3 max-w-6xl mx-auto">
      {/* Collapsible Telemetry & Diagnosis Strip */}
      {(recs.length > 0 || errorPatterns.length > 0 || eventBreakdown.length > 0) && (
        <div className="rounded-xl border border-border bg-panel p-2.5 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 text-xs font-mono">
              <span>🤖</span>
              <span className="font-bold text-text uppercase tracking-wider">
                Engineering Telemetry &amp; Diagnoses
              </span>
              <span className="text-[10px] px-1.5 py-0.5 rounded bg-elevated border border-border text-muted">
                {recs.length} advice • {errorPatterns.length} patterns
              </span>
            </div>
            <button
              type="button"
              onClick={() => setShowTelemetryBox((v) => !v)}
              className="text-[11px] font-mono text-sapphire hover:underline cursor-pointer"
            >
              {showTelemetryBox ? '▲ Collapse Telemetry' : '▼ Inspect Failure Patterns & Advice'}
            </button>
          </div>
          {showTelemetryBox && (
            <div className="grid grid-cols-1 md:grid-cols-3 gap-2.5 pt-2 border-t border-border/50 text-xs font-mono">
              <div className="p-2.5 rounded-lg bg-elevated border border-border/60 space-y-1">
                <div className="text-[10px] uppercase text-muted font-bold">Recommendations</div>
                {recs.length === 0 ? (
                  <p className="text-muted">All indicators nominal.</p>
                ) : (
                  recs.map((rec, i) => (
                    <div key={i} className="text-[11px] text-text leading-snug">
                      💡 {rec}
                    </div>
                  ))
                )}
              </div>
              <div className="p-2.5 rounded-lg bg-elevated border border-border/60 space-y-1">
                <div className="text-[10px] uppercase text-muted font-bold">Top Failure Patterns</div>
                {errorPatterns.length === 0 ? (
                  <p className="text-muted">No recurring patterns.</p>
                ) : (
                  errorPatterns.map(([k, v]) => (
                    <div key={k} className="flex justify-between gap-2 text-[11px]">
                      <span className="text-muted truncate">{k}</span>
                      <span className="font-bold text-rose shrink-0">{v}</span>
                    </div>
                  ))
                )}
              </div>
              <div className="p-2.5 rounded-lg bg-elevated border border-border/60 space-y-1">
                <div className="text-[10px] uppercase text-muted font-bold">Event Breakdown</div>
                {eventBreakdown.length === 0 ? (
                  <p className="text-muted">No breakdown recorded.</p>
                ) : (
                  eventBreakdown.map(([k, v]) => (
                    <div key={k} className="flex justify-between gap-2 text-[11px]">
                      <span className="text-muted truncate">{k}</span>
                      <span className="font-bold text-text shrink-0">{v}</span>
                    </div>
                  ))
                )}
              </div>
            </div>
          )}
        </div>
      )}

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
                {p === 'ALL' ? 'All' : `${p} (${counts[p] || 0})`}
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
          <button
            type="button"
            onClick={() => onScopeChange?.('TODAY')}
            className={`px-2 py-0.5 rounded text-[11px] font-mono cursor-pointer border ${
              scopeFilter === 'TODAY'
                ? 'bg-elevated border-sapphire text-sapphire font-bold'
                : 'border-transparent text-muted hover:text-text'
            }`}
            title="Show all incidents recorded today (00:00 IST onward), across restarts"
          >
            Today (IST)
          </button>
          <button
            type="button"
            onClick={() => onScopeChange?.('SESSION')}
            className={`px-2 py-0.5 rounded text-[11px] font-mono cursor-pointer border ${
              scopeFilter === 'SESSION'
                ? 'bg-elevated border-emerald text-emerald font-bold'
                : 'border-transparent text-muted hover:text-text'
            }`}
          >
            Current Session
          </button>
          <button
            type="button"
            onClick={() => onScopeChange?.('ALL')}
            className={`px-2 py-0.5 rounded text-[11px] font-mono cursor-pointer border ${
              scopeFilter === 'ALL'
                ? 'bg-elevated border-gold text-gold font-bold'
                : 'border-transparent text-muted hover:text-text'
            }`}
          >
            All Logs
          </button>

          <button
            type="button"
            onClick={() => setGroupSimilar((v) => !v)}
            className={`px-2 py-0.5 rounded text-[11px] font-mono cursor-pointer border ${
              groupSimilar
                ? 'bg-sapphire/15 border-sapphire/40 text-sapphire font-bold'
                : 'bg-elevated border-border text-muted'
            }`}
            title="Group repeated identical incidents into compact entries"
          >
            {groupSimilar ? '✓ Grouped' : 'Ungrouped'}
          </button>

          {(!isAllOrEmpty(selectedPriority) || !isAllOrEmpty(selectedComponent) || searchQuery || scopeFilter !== 'TODAY') && (
            <button
              type="button"
              onClick={() => {
                setSelectedPriority(new Set())
                setSelectedComponent(new Set())
                setSearchQuery('')
                onScopeChange?.('TODAY')
              }}
              className="px-2 py-0.5 rounded text-[11px] font-mono font-bold text-gold border border-gold/30 hover:bg-gold/10 cursor-pointer"
            >
              ✕ Reset
            </button>
          )}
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
            onClick={onClearIncidents}
            disabled={actionInProgress === 'clear_incidents'}
            className="text-[11px] font-mono text-muted hover:text-rose cursor-pointer px-2 py-1 rounded border border-border bg-elevated transition-colors"
          >
            Clear All
          </button>
        </div>
      </div>

      {/* Incidents List */}
      {displayedIncidents.length === 0 ? (
        <div className="p-10 text-center border border-border rounded-2xl bg-panel/30">
          <span className="text-3xl block mb-2">🎉</span>
          <h3 className="text-sm font-bold font-ui text-text">No Matching Incidents</h3>
          <p className="text-xs font-mono text-muted mt-1">
            All systems operating within acceptable parameters for the selected filters.
          </p>
        </div>
      ) : (
        <div className="space-y-2 select-text">
          {displayedIncidents.slice(0, visibleLimit).map((inc, idx) => {
            const isP0 = inc.priority === 'P0'
            const isP1 = inc.priority === 'P1'
            const pColor = isP0 ? 'var(--color-rose)' : isP1 ? 'var(--color-gold)' : 'var(--color-sapphire)'
            const incKey = inc.incident_id || idx
            const isExpanded = !!expandedTracebacks[incKey]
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
                      className="px-2 py-0.5 rounded font-black text-[10px] tracking-wider uppercase select-none"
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
                    <span className="text-text font-bold select-text cursor-text">
                      {inc.component || 'SYSTEM'}
                    </span>
                    <span className="text-muted text-[10px] select-text">• {inc.event_type || 'INCIDENT'}</span>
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
                    <span className="text-muted text-[11px] select-text">
                      {inc.timestamp ? new Date(inc.timestamp).toLocaleTimeString('en-IN') : 'Just now'}
                    </span>
                    <button
                      type="button"
                      onClick={() => handleCopyIncident(inc, incKey)}
                      className="px-2 py-0.5 rounded text-[10px] font-mono border cursor-pointer flex items-center gap-1 select-none"
                      style={{
                        background: isCopied ? 'rgba(0,214,143,0.15)' : 'var(--color-elevated)',
                        borderColor: isCopied ? 'var(--color-emerald)' : 'var(--color-border)',
                        color: isCopied ? 'var(--color-emerald)' : 'var(--color-muted)',
                      }}
                    >
                      {isCopied ? '✓ Copied' : '📋 Copy Error'}
                    </button>
                  </div>
                </div>

                <div className="text-xs font-bold text-text leading-snug select-text cursor-text">
                  {inc.reason || 'Unhandled System Condition'}
                </div>

                {inc.action_taken && (
                  <div className="text-[11px] text-muted flex items-start gap-1 select-text cursor-text">
                    <span className="text-muted/60 font-semibold select-none">Action:</span>
                    <span className="text-text select-text">{inc.action_taken}</span>
                  </div>
                )}

                {inc.details?.traceback && (
                  <div className="pt-0.5">
                    <div className="flex items-center justify-between">
                      <button
                        type="button"
                        onClick={() => toggleTraceback(incKey)}
                        className="text-[11px] text-sapphire hover:underline cursor-pointer flex items-center gap-1 select-none"
                      >
                        <span>{isExpanded ? '▲ Hide Full Traceback' : '▼ Inspect Traceback & Context'}</span>
                      </button>
                      {isExpanded && (
                        <button
                          type="button"
                          onClick={() => handleCopyTraceback(inc.details.traceback, incKey)}
                          className="text-[10px] text-muted hover:text-text cursor-pointer select-none font-mono"
                        >
                          {copiedIncKey === `${incKey}-tb` ? '✓ Copied' : '📋 Copy Traceback'}
                        </button>
                      )}
                    </div>
                    {isExpanded && (
                      <div className="mt-1.5 p-2.5 rounded-lg bg-black/50 border border-border/80 text-[11px] font-mono text-muted overflow-auto max-h-56 space-y-2 select-text">
                        <pre className="text-rose/90 select-text cursor-text font-mono whitespace-pre-wrap">
                          {inc.details.traceback}
                        </pre>
                      </div>
                    )}
                  </div>
                )}
              </div>
            )
          })}

          {displayedIncidents.length > visibleLimit && (
            <div className="flex items-center justify-center gap-2 pt-2">
              <button
                type="button"
                onClick={() => setVisibleLimit((v) => v + 50)}
                className="px-3 py-1.5 rounded-lg text-xs font-mono font-bold bg-elevated hover:bg-highlight border border-border text-text cursor-pointer"
              >
                Show 50 More ({displayedIncidents.length - visibleLimit} remaining)
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
