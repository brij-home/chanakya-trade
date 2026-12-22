import { useEffect, useCallback } from 'react'
import { useOverlayRegistration } from '../../hooks/useOverlayRegistration'

const SECTIONS = [
  {
    title: '🔍 Navigation Workspaces',
    keys: [
      { keys: ['Ctrl', 'K'],          desc: 'Universal symbol & command search' },
      { keys: ['Ctrl', 'Shift', 'L'], desc: 'Live F&O Screener & Radar' },
      { keys: ['Ctrl', '1'],          desc: 'Strategic Quant Terminal' },
      { keys: ['Ctrl', '2'],          desc: 'Multi-Agent Debate Arena' },
      { keys: ['Ctrl', '3'],          desc: 'Options & GEX Desk' },
      { keys: ['Ctrl', '4'],          desc: 'AI Copilot' },
      { keys: ['Ctrl', '5'],          desc: 'Market Overview' },
      { keys: ['Ctrl', '6'],          desc: 'Portfolio Doctor' },
      { keys: ['Ctrl', '7'],          desc: 'Alerts Manager' },
      { keys: ['Ctrl', '8'],          desc: 'Trade Journal' },
      { keys: ['Ctrl', '9'],          desc: 'Backtest Studio' },
      { keys: ['Ctrl', 'M'],          desc: 'OpsDeck & Health Hub' },
      { keys: ['Esc'],            desc: 'Close modal / Return to view' },
    ],
  },
  {
    title: '⚡ Analysis',
    keys: [
      { keys: ['A'],              desc: 'Analyze active symbol' },
      { keys: ['D'],              desc: 'Run Multi-Agent Debate' },
      { keys: ['S'],              desc: 'Scan NSE universe' },
      { keys: ['F'],              desc: 'Open FII/DII Flows' },
      { keys: ['B'],              desc: 'Run Backtest on active symbol' },
      { keys: ['O'],              desc: 'Open Options Payoff Builder' },
    ],
  },
  {
    title: '💼 Trade Desk',
    keys: [
      { keys: ['Shift', 'B'],     desc: 'Stage BUY order ticket (active symbol)' },
      { keys: ['Shift', 'S'],     desc: 'Stage SELL order ticket (active symbol)' },
      { keys: ['Ctrl', 'T'],      desc: 'Toggle Order Ticket' },
      { keys: ['P'],              desc: 'Show Position Tracker' },
      { keys: ['R'],              desc: 'Risk Gate Assessment' },
      { keys: ['Ctrl', 'Enter'],  desc: 'Submit / Send command' },
    ],
  },
  {
    title: '📋 Chat & Messages',
    keys: [
      { keys: ['↑ / ↓'],         desc: 'Navigate command history' },
      { keys: ['Tab'],            desc: 'Autocomplete suggestion' },
      { keys: ['Ctrl', 'L'],      desc: 'Clear chat history' },
      { keys: ['Ctrl', 'Z'],      desc: 'Stop streaming analysis' },
    ],
  },
  {
    title: '🎨 Interface',
    keys: [
      { keys: ['?'],              desc: 'Toggle this hotkey panel' },
      { keys: ['Ctrl', 'D'],      desc: 'Toggle dark / light theme' },
      { keys: ['F11'],            desc: 'Toggle fullscreen chart' },
    ],
  },
]

function Kbd({ children }) {
  return (
    <kbd
      className="inline-flex items-center px-1.5 py-0.5 rounded text-[11px] font-mono font-bold"
      style={{
        background: 'var(--color-elevated)',
        border: '1px solid var(--color-border)',
        color: 'var(--color-text)',
        boxShadow: '0 1px 0 var(--color-border)',
      }}
    >
      {children}
    </kbd>
  )
}

export default function HotkeyPanel({ open, onClose }) {
  const { zIndex } = useOverlayRegistration('hotkey_panel', open, onClose)
  const handleKey = useCallback(
    (e) => {
      if (e.key === '?') {
        e.preventDefault()
        onClose()
      }
    },
    [onClose]
  )

  useEffect(() => {
    if (open) {
      document.addEventListener('keydown', handleKey)
      return () => document.removeEventListener('keydown', handleKey)
    }
  }, [open, handleKey])

  if (!open) return null

  return (
    /* Backdrop */
    <div
      className="fixed inset-0 flex items-center justify-center bg-black/35 dark:bg-black/75 backdrop-blur-md"
      style={{ zIndex }}
      onClick={onClose}
    >
      {/* Panel */}
      <div
        className="relative w-full max-w-3xl max-h-[82vh] overflow-y-auto rounded-3xl animate-slide-up-fade"
        style={{
          background: 'var(--color-panel)',
          border: '1px solid var(--color-border)',
          boxShadow: '0 32px 80px rgba(0,0,0,0.6), var(--glow-gold)',
        }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div
          className="sticky top-0 z-10 flex items-center justify-between px-6 py-4 border-b"
          style={{
            background: 'var(--color-panel)',
            borderColor: 'var(--color-border)',
            backdropFilter: 'blur(8px)',
          }}
        >
          <div>
            <h2 className="text-sm font-black tracking-wide" style={{ color: 'var(--color-text)' }}>
              ⌨️ Keyboard Shortcuts
            </h2>
            <p className="text-[10px] mt-0.5" style={{ color: 'var(--color-muted)' }}>
              ChanakyaTrade — AI Quant Terminal · Press <Kbd>?</Kbd> or <Kbd>Esc</Kbd> to close
            </p>
          </div>
          <button
            onClick={onClose}
            className="w-7 h-7 rounded-full flex items-center justify-center text-sm transition-all hover:brightness-125"
            style={{ background: 'var(--color-elevated)', color: 'var(--color-muted)', border: '1px solid var(--color-border)' }}
          >
            ×
          </button>
        </div>

        {/* Sections grid */}
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 p-6">
          {SECTIONS.map((section) => (
            <div
              key={section.title}
              className="rounded-2xl p-4 space-y-2.5"
              style={{ background: 'var(--color-elevated)', border: '1px solid var(--color-border-subtle)' }}
            >
              <div
                className="text-[10px] font-black uppercase tracking-widest mb-3"
                style={{ color: 'var(--color-gold)' }}
              >
                {section.title}
              </div>
              {section.keys.map(({ keys: ks, desc }) => (
                <div key={desc} className="flex items-center justify-between gap-3">
                  <span className="text-xs" style={{ color: 'var(--color-muted)' }}>{desc}</span>
                  <div className="flex items-center gap-1 flex-shrink-0">
                    {ks.map((k, i) => (
                      <span key={i} className="flex items-center gap-1">
                        {i > 0 && <span className="text-[11px]" style={{ color: 'var(--color-muted)' }}>+</span>}
                        <Kbd>{k}</Kbd>
                      </span>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          ))}
        </div>

        {/* Footer tip */}
        <div
          className="px-6 py-3 border-t text-[10px] text-center"
          style={{ borderColor: 'var(--color-border)', color: 'var(--color-muted)' }}
        >
          💡 Single-key shortcuts work when the chat input is not focused · Press <Kbd>Ctrl+K</Kbd> to quickly search any command
        </div>
      </div>
    </div>
  )
}
