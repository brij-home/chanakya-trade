import { useState, useEffect, useRef, useMemo } from 'react'
import { useChatStore, getActiveSymbol } from '../../store/chatStore'
import { useWorkspaceStore } from '../../store/workspaceStore'
import { useWsHealthStore } from '../../utils/multiplexStream'
import { useClientErrorStore } from '../../store/clientErrorStore'
import { useOverlayRegistration } from '../../hooks/useOverlayRegistration'
import { fuzzySearchUniverse, saveRecentSearch, getSymbolExchange } from '../../data/universeData'

const VIEW_COMMANDS = [
  { id: 'v-terminal', type: 'command', prefix: '>', label: 'View: Terminal', desc: 'Switch to Strategic Quant Terminal (^1)', actionKey: 'view:terminal', keywords: 'terminal cockpit' },
  { id: 'v-charts', type: 'command', prefix: '>', label: 'View: Chart Studio', desc: 'Full-viewport candlestick charts (^C)', actionKey: 'view:charts', keywords: 'chart studio candles' },
  { id: 'v-options', type: 'command', prefix: '>', label: 'View: Options & GEX Desk', desc: '0DTE / Spreads / Greeks chain (^3)', actionKey: 'view:options', keywords: 'options gex chain 0dte' },
  { id: 'v-alerts', type: 'command', prefix: '>', label: 'View: Alerts Manager', desc: 'Active scanner alerts & matrix (^7)', actionKey: 'view:alerts', keywords: 'alerts scanner signals' },
  { id: 'v-radar', type: 'command', prefix: '>', label: 'View: Live F&O Radar', desc: 'Screener v3, L2 depth, TBT 50D (^⇧L)', actionKey: 'view:live_radar', keywords: 'radar live tbt screener' },
  { id: 'v-scanner', type: 'command', prefix: '>', label: 'View: Inflection Scanner', desc: 'Swing & multibagger radar (^0)', actionKey: 'view:scanner', keywords: 'inflection scanner' },
  { id: 'v-debate', type: 'command', prefix: '>', label: 'View: Debate Arena', desc: 'Multi-agent bull/bear council (^2)', actionKey: 'view:debate', keywords: 'debate arena' },
  { id: 'v-portfolio', type: 'command', prefix: '>', label: 'View: Portfolio Doctor', desc: 'Positions, holdings & Greeks (^6)', actionKey: 'view:portfolio', keywords: 'portfolio positions' },
  { id: 'v-ops', type: 'command', prefix: '>', label: 'View: OpsDeck & Health Hub', desc: 'SRE telemetry & incidents (^M)', actionKey: 'view:ops', keywords: 'ops health diagnostics' },
  { id: 'v-exec-drawer', type: 'command', prefix: '>', label: 'Layout: Toggle Execution Drawer', desc: 'Open/close bottom Orders/Spreads/SQLite Ledger (^J)', actionKey: 'layout:bottom-drawer', keywords: 'layout drawer ledger orders' },
  { id: 'v-diag-drawer', type: 'command', prefix: '>', label: 'Layout: Toggle Right Diagnostics Drawer', desc: 'Open/close right Inspector/Diagnostics pane', actionKey: 'layout:right-drawer', keywords: 'layout right inspector diagnostics' },
  { id: 'v-reset-layout', type: 'command', prefix: '>', label: 'Layout: Reset Workspace Preset', desc: 'Restore default 3-zone Compact layout', actionKey: 'layout:reset', keywords: 'layout reset preset default' },
]

const TOGGLE_COMMANDS = [
  { id: 't-compact', type: 'command', prefix: '@', label: 'Density: Compact (09:15 IST live)', desc: 'Tight tabular rows & minimal padding', actionKey: 'density:compact', keywords: 'compact density tight' },
  { id: 't-analyst', type: 'command', prefix: '@', label: 'Density: Analyst', desc: 'Roomier rows for post-market analysis', actionKey: 'density:analyst', keywords: 'analyst density spacious' },
  { id: 't-focus', type: 'command', prefix: '@', label: 'Focus Mode: Toggle', desc: 'Hide ticker ribbon & side/bottom drawers (Shift+F)', actionKey: 'toggle:focus', keywords: 'focus maximize zen' },
  { id: 't-rail', type: 'command', prefix: '@', label: 'Left Rail: Toggle Collapse', desc: 'Collapse/expand primary icon rail', actionKey: 'toggle:rail', keywords: 'rail sidebar collapse' },
]

const DIAG_COMMANDS = [
  { id: 'd-ws', type: 'command', prefix: '!', label: 'Diagnostics: WebSocket Multiplex Status', desc: 'Open right diagnostics drawer showing live WS health', actionKey: 'diag:ws', keywords: 'ws websocket stream health latency' },
  { id: 'd-ops', type: 'command', prefix: '!', label: 'Diagnostics: Open OpsDeck Incidents', desc: 'Jump to OpsDeck & unified backend/client errors', actionKey: 'view:ops', keywords: 'ops incidents errors logs' },
  { id: 'd-kill', type: 'command', prefix: '!', label: 'Safety: Emergency Flatten / Kill-Switch', desc: 'Open two-step FLATTEN confirmation modal', actionKey: 'diag:kill', keywords: 'kill flatten emergency stop' },
  { id: 'd-clear-client', type: 'command', prefix: '!', label: 'Diagnostics: Clear Client Stream Errors', desc: 'Reset deduplicated client-side WS error counters', actionKey: 'diag:clear-errors', keywords: 'clear reset errors client' },
]

const ALL_PREFIX_COMMANDS = [...VIEW_COMMANDS, ...TOGGLE_COMMANDS, ...DIAG_COMMANDS]

/**
 * CommandPalette — Action-first Ctrl/Cmd+K launcher.
 *   Enter       -> Jump to symbol in active view (NO accidental LLM call)
 *   Shift+Enter -> Stage Order Ticket
 *   Alt+Enter   -> Explicitly send to Copilot / AI Debate
 *   Prefixes: `>` views & layouts | `@` density/focus toggles | `!` broker/WS/kill-switch diagnostics
 */
export default function CommandPalette({ isOpen, onClose, onOpenOrderTicket }) {
  const [query, setQuery] = useState('')
  const [selectedIndex, setSelectedIndex] = useState(0)
  const [categoryFilter, setCategoryFilter] = useState('all')
  const sendDraft = useChatStore((s) => s.sendDraft)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const setSelectedSymbol = useChatStore((s) => s.setSelectedSymbol)
  const messages = useChatStore((s) => s.messages)
  const activeSymbol = getActiveSymbol(messages)
  const inputRef = useRef(null)

  const wsHealth = useWsHealthStore((s) => s.msgPerSec)
  const wsGaps = useWsHealthStore((s) => s.seqGapCount)
  const wsState = useWsHealthStore((s) => s.readyState)
  const clientErrTotal = useClientErrorStore((s) => s.errors.length)
  const { zIndex } = useOverlayRegistration('command_palette', isOpen, onClose, { handleEscape: false })

  useEffect(() => {
    if (isOpen) {
      setQuery('')
      setSelectedIndex(0)
      setCategoryFilter('all')
      const t = setTimeout(() => inputRef.current?.focus(), 40)
      return () => clearTimeout(t)
    }
  }, [isOpen])

  const trimmed = query.trim()
  const activePrefix =
    trimmed.startsWith('>') ? '>' : trimmed.startsWith('@') ? '@' : trimmed.startsWith('!') ? '!' : null

  const results = useMemo(() => {
    if (activePrefix) {
      const needle = trimmed.slice(1).trim().toLowerCase()
      return ALL_PREFIX_COMMANDS.filter((c) => {
        if (c.prefix !== activePrefix) return false
        if (!needle) return true
        return (
          c.label.toLowerCase().includes(needle) ||
          c.desc.toLowerCase().includes(needle) ||
          c.keywords.includes(needle)
        )
      })
    }
    const base = fuzzySearchUniverse(query, activeSymbol, 14, categoryFilter)
    if (!trimmed && categoryFilter === 'all') {
      return [...base, ...VIEW_COMMANDS.slice(0, 3), ...TOGGLE_COMMANDS.slice(0, 2)]
    }
    return base
  }, [query, trimmed, activePrefix, activeSymbol, categoryFilter])

  if (!isOpen) return null

  const selectedItem = results[selectedIndex] || results[0]

  const runCommandAction = (actionKey) => {
    const ws = useWorkspaceStore.getState()
    if (actionKey.startsWith('view:')) {
      setActiveView(actionKey.slice(5))
    } else if (actionKey === 'layout:bottom-drawer') {
      ws.toggleBottomDrawer()
    } else if (actionKey === 'layout:right-drawer') {
      ws.toggleRightDrawer('diagnostics')
    } else if (actionKey === 'layout:reset') {
      ws.resetWorkspaceLayout()
    } else if (actionKey === 'density:compact') {
      ws.setDensity('compact')
    } else if (actionKey === 'density:analyst') {
      ws.setDensity('analyst')
    } else if (actionKey === 'toggle:focus') {
      ws.toggleFocusMode()
    } else if (actionKey === 'toggle:rail') {
      ws.toggleLeftRail()
    } else if (actionKey === 'diag:ws') {
      ws.setRightDrawerOpen(true)
      ws.toggleRightDrawer('diagnostics')
    } else if (actionKey === 'diag:kill') {
      ws.setKillSwitchModalOpen(true)
    } else if (actionKey === 'diag:clear-errors') {
      useClientErrorStore.getState().clearClientErrors()
    }
    onClose()
  }

  const executeSymbolAction = (item, modifier = 'jump') => {
    const sym = String(item.symbol || '').trim().toUpperCase()
    const exch = item.exchange || (sym ? getSymbolExchange(sym) : 'NSE')
    if (modifier === 'ticket') {
      if (onOpenOrderTicket) {
        onOpenOrderTicket({ symbol: sym, action: 'BUY', exchange: exch })
      }
      onClose()
      return
    }
    if (modifier === 'ai') {
      saveRecentSearch({
        text: `analyze ${sym}`,
        symbol: sym,
        label: `${sym} (${item.name || item.sector || exch})`,
        icon: '⚔️',
      })
      sendDraft(`analyze ${sym}${exch !== 'NSE' ? ' ' + exch : ''}`)
      onClose()
      return
    }
    // Default Enter: Jump directly to symbol in active view — ZERO accidental LLM call
    saveRecentSearch({
      text: sym,
      symbol: sym,
      label: `${sym} (${item.name || item.sector || exch})`,
      icon: '→',
    })
    setSelectedSymbol(sym)
    onClose()
  }

  const selectItem = (item, modifier = 'jump') => {
    if (!item) return
    if (item.type === 'command' && item.actionKey) {
      runCommandAction(item.actionKey)
      return
    }
    if (item.type === 'symbol' && item.symbol) {
      executeSymbolAction(item, modifier)
      return
    }
    const cmdToRun = item.command || item.text || item.label
    if (cmdToRun === 'scanner') {
      setActiveView('scanner')
      onClose()
      return
    }
    saveRecentSearch({
      text: cmdToRun,
      symbol: null,
      label: item.label || item.name,
      icon: item.icon || '⚡',
    })
    sendDraft(cmdToRun)
    onClose()
  }

  const handleFormSubmit = (e, modifier = 'jump') => {
    if (e) {
      e.preventDefault()
      e.stopPropagation()
    }
    const item = results[selectedIndex]
    if (item && selectedIndex >= 0 && selectedIndex < results.length) {
      selectItem(item, modifier)
    } else if (trimmed) {
      if (modifier === 'ai') {
        sendDraft(trimmed)
      } else {
        setSelectedSymbol(trimmed.toUpperCase())
      }
      onClose()
    }
  }

  const handleKeyDown = (e) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault()
      setSelectedIndex((idx) => (idx + 1) % (results.length || 1))
    } else if (e.key === 'ArrowUp') {
      e.preventDefault()
      setSelectedIndex((idx) => (idx - 1 + (results.length || 1)) % (results.length || 1))
    } else if (e.key === 'Tab') {
      e.preventDefault()
      const item = results[selectedIndex]
      if (item) {
        setQuery(item.symbol || item.command || item.label || '')
      }
    } else if (e.key === 'Enter') {
      e.preventDefault()
      const mod = e.shiftKey ? 'ticket' : e.altKey ? 'ai' : 'jump'
      handleFormSubmit(e, mod)
    } else if (e.key === 'Escape') {
      onClose()
    }
  }

  const categories = [
    { id: 'all', label: 'All' },
    { id: 'stock', label: 'Stocks' },
    { id: 'index', label: 'Indices' },
    { id: 'etf', label: 'ETFs' },
    { id: 'commodity', label: 'Commodities' },
    { id: 'currency', label: 'Currencies' },
    { id: 'council', label: 'Councils' },
    { id: 'persona', label: 'Personas' },
  ]

  return (
    <div
      className="fixed inset-0 flex items-start justify-center pt-16 bg-black/40 dark:bg-black/70 backdrop-blur-md p-3 sm:p-4 select-none animate-fade-slide"
      style={{ zIndex }}
      onClick={onClose}
    >
      <div
        className="bg-panel border border-border/80 rounded-2xl w-full max-w-4xl overflow-hidden shadow-2xl font-ui flex flex-col"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="Action-first command palette"
      >
        <form
          onSubmit={(e) => handleFormSubmit(e, 'jump')}
          className="flex items-center gap-2.5 px-4 py-3 border-b border-border/60 bg-panel/40"
        >
          <span className="text-amber text-sm font-mono font-bold flex-shrink-0">
            {activePrefix || '⌘'}
          </span>
          <input
            ref={inputRef}
            type="text"
            placeholder="Symbol (↵ jump, ⇧↵ ticket, ⌥↵ AI) • > views/layouts • @ density/focus • ! diagnostics"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value)
              setSelectedIndex(0)
            }}
            onKeyDown={handleKeyDown}
            className="w-full bg-transparent border-none outline-none text-text text-sm font-ui placeholder:text-muted"
            data-testid="command-palette-input"
          />
          <kbd className="hidden sm:inline text-[10px] bg-panel border border-border px-1.5 py-0.5 rounded text-muted flex-shrink-0">
            ESC
          </kbd>
        </form>

        <div className="flex items-center gap-1 px-3 py-1.5 border-b border-border/40 bg-surface/50 overflow-x-auto no-scrollbar">
          {[
            { p: '>', label: '> Views' },
            { p: '@', label: '@ Density' },
            { p: '!', label: '! Diag' },
          ].map(({ p, label }) => (
            <button
              key={p}
              type="button"
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => {
                setQuery(p)
                setSelectedIndex(0)
                inputRef.current?.focus()
              }}
              className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold whitespace-nowrap cursor-pointer border ${
                activePrefix === p
                  ? 'bg-cyan-500/20 text-cyan-300 border-cyan-500/40'
                  : 'bg-panel text-cyan-400/90 border-border/40 hover:text-text'
              }`}
            >
              {label}
            </button>
          ))}
          <span className="opacity-25 px-1">|</span>
          {categories.map((cat) => (
            <button
              key={cat.id}
              type="button"
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => {
                if (activePrefix) setQuery('')
                setCategoryFilter(cat.id)
                setSelectedIndex(0)
              }}
              className={`px-2 py-0.5 rounded-lg text-[10px] font-mono font-bold tracking-tight whitespace-nowrap cursor-pointer transition-all ${
                !activePrefix && categoryFilter === cat.id
                  ? 'bg-amber text-black font-black shadow-xs'
                  : 'bg-panel text-muted hover:text-text border border-border/40'
              }`}
            >
              {cat.label}
            </button>
          ))}
        </div>

        <div className="grid grid-cols-1 md:grid-cols-12 min-h-[320px] max-h-[440px] overflow-hidden">
          <div className="md:col-span-7 overflow-y-auto p-2 space-y-0.5 border-r border-border/40">
            {results.map((item, idx) => {
              const isSelected = selectedIndex === idx
              const isStock = item.type === 'symbol'
              const isCmd = item.type === 'command'
              const stockType = item.stockType || item.category

              return (
                <button
                  key={item.id || `${item.symbol || item.label}-${idx}`}
                  type="button"
                  onMouseEnter={() => setSelectedIndex(idx)}
                  onMouseDown={(e) => {
                    e.preventDefault()
                    e.stopPropagation()
                  }}
                  onClick={(e) => selectItem(item, e.shiftKey ? 'ticket' : e.altKey ? 'ai' : 'jump')}
                  className={`w-full flex items-center justify-between p-2 rounded-xl text-left text-xs transition-all cursor-pointer ${
                    isSelected ? 'bg-amber/15 text-text border border-amber/40 shadow-xs' : 'text-text hover:bg-panel/60 border border-transparent'
                  }`}
                >
                  <div className="flex items-center gap-2 min-w-0 flex-1">
                    <span className="w-6 h-6 rounded-lg flex items-center justify-center text-[11px] font-mono font-bold flex-shrink-0 border bg-surface border-border/70 text-amber">
                      {isCmd ? item.prefix : item.icon || (isStock ? '→' : '⚡')}
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="font-bold text-xs text-text font-mono truncate">
                          {isStock ? item.symbol : item.label || item.name || item.text}
                        </span>
                        {isStock && item.sector && (
                          <span className="text-[10px] px-1.5 py-0.2 rounded font-mono bg-surface border border-border/60 text-muted">
                            {item.sector}
                          </span>
                        )}
                        {isStock && stockType === 'index' && (
                          <span className="text-[10px] px-1 rounded font-mono bg-emerald-500/15 text-emerald-400">INDEX</span>
                        )}
                      </div>
                      {(isStock ? item.name : item.desc) && (
                        <p className="text-[10px] text-muted truncate mt-0.5">{isStock ? item.name : item.desc}</p>
                      )}
                    </div>
                  </div>
                  <code className="text-[10px] text-amber bg-panel px-1.5 py-0.5 rounded font-mono border border-border/50 flex-shrink-0 ml-2 hidden sm:inline-block">
                    {isStock ? '↵ Jump' : isCmd ? item.prefix : 'Run'}
                  </code>
                </button>
              )
            })}
            {results.length === 0 && (
              <div className="p-4 text-center text-xs font-mono text-muted">
                No matching symbols or commands. Try <span className="text-amber">&gt;</span>, <span className="text-amber">@</span>, or <span className="text-amber">!</span>.
              </div>
            )}
          </div>

          <div className="hidden md:flex md:col-span-5 bg-surface/50 p-4 flex-col justify-between overflow-y-auto">
            {selectedItem ? (
              <div className="space-y-3">
                <div className="border-b border-border/40 pb-2">
                  <h3 className="text-base font-black font-mono text-text">
                    {selectedItem.symbol || selectedItem.label || selectedItem.name}
                  </h3>
                  <p className="text-xs text-muted mt-0.5">
                    {selectedItem.name || selectedItem.desc || selectedItem.sector || 'Action'}
                  </p>
                </div>

                {selectedItem.type === 'symbol' && (
                  <div className="space-y-1.5">
                    <button
                      type="button"
                      onClick={() => executeSymbolAction(selectedItem, 'jump')}
                      className="w-full py-1.5 px-3 rounded-lg bg-amber hover:brightness-110 text-black font-extrabold text-xs flex items-center justify-between cursor-pointer"
                    >
                      <span>Jump in Active View</span>
                      <span className="font-mono text-[10px]">↵</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => executeSymbolAction(selectedItem, 'ticket')}
                      className="w-full py-1.5 px-3 rounded-lg bg-emerald-500 hover:bg-emerald-400 text-black font-extrabold text-xs flex items-center justify-between cursor-pointer"
                    >
                      <span>Stage Order Ticket</span>
                      <span className="font-mono text-[10px]">⇧↵</span>
                    </button>
                    <button
                      type="button"
                      onClick={() => executeSymbolAction(selectedItem, 'ai')}
                      className="w-full py-1.5 px-3 rounded-lg bg-elevated hover:bg-elevated/80 border border-border text-text font-bold text-xs flex items-center justify-between cursor-pointer"
                    >
                      <span>Send to AI Copilot / Debate</span>
                      <span className="font-mono text-[10px] text-amber">⌥↵</span>
                    </button>
                  </div>
                )}

                {selectedItem.type === 'command' && (
                  <button
                    type="button"
                    onClick={() => runCommandAction(selectedItem.actionKey)}
                    className="w-full py-2 px-3 rounded-lg bg-amber text-black font-extrabold text-xs cursor-pointer"
                  >
                    Run Command ↵
                  </button>
                )}

                <div className="rounded-lg border border-border/50 bg-panel p-2 text-[10px] font-mono text-muted space-y-1">
                  <div className="flex justify-between"><span>WS State</span><span className="text-text">{['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'][wsState] || wsState}</span></div>
                  <div className="flex justify-between"><span>Throughput / Gaps</span><span className="text-text">{wsHealth}/s • {wsGaps} gaps</span></div>
                  <div className="flex justify-between"><span>Client Error Groups</span><span className="text-text">{clientErrTotal}</span></div>
                </div>
              </div>
            ) : null}

            <div className="pt-3 border-t border-border/40 text-[10px] text-muted font-mono">
              ↵ Jump (no LLM) • ⇧↵ Ticket • ⌥↵ AI
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
