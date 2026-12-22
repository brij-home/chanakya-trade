import {
  Activity,
  BarChart3,
  Bell,
  Bot,
  Briefcase,
  CandlestickChart,
  Compass,
  FlaskConical,
  Globe2,
  NotebookPen,
  Radar,
  Settings,
  Swords,
  Wrench,
  Zap,
} from 'lucide-react'
import { useChatStore } from '../../store/chatStore'
import { useWorkspaceStore } from '../../store/workspaceStore'

/**
 * ActivityBar — Single navigation authority (44px persistent left rail).
 * Logically segregated into 3 groups: LIVE F&O DESK, RESEARCH, SYSTEM.
 */

export const FNO_DESK_ITEMS = [
  { id: 'terminal', Icon: BarChart3, label: 'F&O Quant Terminal', shortcut: '^1', accentColor: 'var(--tone-warn)', accentBg: 'rgba(245, 158, 11, 0.14)' },
  { id: 'options', Icon: Zap, label: 'Options & GEX Desk', shortcut: '^3', accentColor: 'var(--tone-deriv)', accentBg: 'rgba(167, 139, 250, 0.14)' },
  { id: 'alerts', Icon: Bell, label: 'Alerts Manager', shortcut: '^7', accentColor: 'var(--tone-loss)', accentBg: 'rgba(244, 63, 94, 0.14)' },
  { id: 'live_radar', Icon: Radar, label: 'Live F&O Radar', shortcut: '^⇧L', accentColor: 'var(--color-cyan)', accentBg: 'rgba(0, 223, 224, 0.14)' },
  { id: 'debate', Icon: Swords, label: 'Council & Debate Arena', shortcut: '^2', accentColor: 'var(--tone-profit)', accentBg: 'rgba(16, 185, 129, 0.14)' },
  { id: 'portfolio', Icon: Briefcase, label: 'Portfolio & Risk', shortcut: '^6', accentColor: 'var(--tone-info)', accentBg: 'rgba(56, 189, 248, 0.14)' },
]

export const RESEARCH_ITEMS = [
  { id: 'charts', Icon: CandlestickChart, label: 'Chart Studio', shortcut: '^C', accentColor: 'var(--tone-info)', accentBg: 'rgba(56, 189, 248, 0.14)' },
  { id: 'scanner', Icon: Compass, label: 'Inflection Scanner', shortcut: '^0', accentColor: 'var(--tone-warn)', accentBg: 'rgba(245, 158, 11, 0.14)' },
  { id: 'backtest', Icon: FlaskConical, label: 'Backtest Studio', shortcut: '^9' },
  { id: 'overview', Icon: Globe2, label: 'Market Overview', shortcut: '^5' },
  { id: 'journal', Icon: NotebookPen, label: 'Trade Journal', shortcut: '^8' },
  { id: 'copilot', Icon: Bot, label: 'AI Copilot', shortcut: '^4', accentColor: 'var(--color-sapphire)', accentBg: 'rgba(77, 155, 255, 0.14)' },
]

export const SYSTEM_ITEMS = [
  { id: 'ops', Icon: Wrench, label: 'OpsDeck & Health', shortcut: '^M' },
  { id: 'settings', Icon: Settings, label: 'Settings & Brokers', shortcut: '' },
]

export const ALL_VIEW_META = [...FNO_DESK_ITEMS, ...RESEARCH_ITEMS, ...SYSTEM_ITEMS].reduce((acc, item) => {
  acc[item.id] = item
  return acc
}, {})

function ActivityBarIcon({ item, isActive, onClick, badge, groupHint }) {
  const { Icon } = item
  const accent = item.accentColor || 'var(--tone-warn)'
  const accentBg = item.accentBg || 'rgba(245, 158, 11, 0.14)'

  return (
    <div className="relative group no-drag">
      <button
        type="button"
        onClick={onClick}
        className="activity-bar-icon"
        style={isActive ? { background: accentBg, color: accent } : { color: 'var(--color-muted)' }}
        title={`${item.label}${item.shortcut ? ` (${item.shortcut})` : ''}${groupHint ? ` · ${groupHint}` : ''}`}
        aria-label={item.label}
        aria-pressed={isActive}
      >
        {isActive && (
          <span
            className="absolute left-[-4px] top-1/2 -translate-y-1/2 w-[2px] rounded-r-full"
            style={{ height: '58%', background: accent }}
          />
        )}

        <Icon className="w-4 h-4" strokeWidth={1.85} />

        {badge > 0 && (
          <span
            className="absolute -top-0.5 -right-0.5 min-w-[14px] h-3.5 px-1 rounded-full text-[9px] font-mono font-bold text-white flex items-center justify-center"
            style={{ background: 'var(--tone-loss)' }}
          >
            {badge > 99 ? '99+' : badge}
          </span>
        )}
      </button>

      {/* Hover Tooltip */}
      <div
        className="absolute left-full ml-2.5 top-1/2 -translate-y-1/2 pointer-events-none opacity-0 group-hover:opacity-100 transition-opacity duration-150 z-[200] whitespace-nowrap"
        style={{ transitionDelay: '0.2s' }}
      >
        <div
          className="flex items-center gap-2 px-2 py-1 rounded-md text-[11px] font-medium font-ui"
          style={{
            background: 'var(--surface-overlay)',
            border: '1px solid var(--border-strong)',
            color: 'var(--color-text)',
            boxShadow: 'var(--shadow-float)',
          }}
        >
          <span>{item.label}</span>
          {groupHint && (
            <span className="text-[9px] font-mono uppercase" style={{ color: 'var(--color-muted)' }}>
              {groupHint}
            </span>
          )}
          {item.shortcut && (
            <kbd
              className="text-[9px] px-1 py-0.5 rounded font-mono"
              style={{
                background: 'var(--surface-inset)',
                color: 'var(--color-muted)',
                border: '1px solid var(--border-hairline)',
              }}
            >
              {item.shortcut}
            </kbd>
          )}
        </div>
      </div>
    </div>
  )
}

function GroupTag({ label }) {
  return (
    <span
      className="text-[8px] font-mono font-bold tracking-widest uppercase select-none py-0.5"
      style={{ color: 'var(--color-text-dim)' }}
      aria-hidden="true"
    >
      {label}
    </span>
  )
}

export default function ActivityBar({ alertCount = 0 }) {
  const activeView = useChatStore((s) => s.activeView)
  const setActiveView = useChatStore((s) => s.setActiveView)
  const discoveryPolicy = useWorkspaceStore((s) => s.discoveryPolicy)

  const handleNav = (id) => {
    if (id === activeView) return
    if (typeof document !== 'undefined' && document.startViewTransition) {
      document.startViewTransition(() => setActiveView(id))
    } else {
      setActiveView(id)
    }
  }

  const researchHint = discoveryPolicy === 'FNO_ONLY' ? 'Research / Read-only cash' : ''

  return (
    <nav
      className="drag flex flex-col items-center justify-between flex-shrink-0 py-1.5 border-r"
      style={{
        width: '44px',
        background: 'var(--surface-raised)',
        borderColor: 'var(--border-hairline)',
        userSelect: 'none',
      }}
      aria-label="Primary navigation"
      data-testid="activity-bar"
    >
      <div className="no-drag flex flex-col items-center gap-0.5 w-full">
        <button
          type="button"
          onClick={() => handleNav('terminal')}
          className="activity-bar-icon"
          title="ChanakyaTrade — F&O Terminal"
          aria-label="ChanakyaTrade home"
          style={{ color: 'var(--tone-warn)' }}
        >
          <Activity className="w-4 h-4" strokeWidth={2.2} />
        </button>

        <div className="w-5 h-px my-1" style={{ background: 'var(--border-hairline)' }} />
        <GroupTag label="DESK" />

        <div className="flex flex-col items-center gap-0.5 w-full px-1">
          {FNO_DESK_ITEMS.map((item) => (
            <ActivityBarIcon
              key={item.id}
              item={item}
              isActive={activeView === item.id}
              onClick={() => handleNav(item.id)}
              badge={item.id === 'alerts' ? alertCount : 0}
            />
          ))}
        </div>

        <div className="w-5 h-px my-1" style={{ background: 'var(--border-hairline)' }} />
        <GroupTag label="RSRCH" />

        <div className="flex flex-col items-center gap-0.5 w-full px-1">
          {RESEARCH_ITEMS.map((item) => (
            <ActivityBarIcon
              key={item.id}
              item={item}
              isActive={activeView === item.id}
              onClick={() => handleNav(item.id)}
              groupHint={item.id === 'scanner' ? researchHint : ''}
            />
          ))}
        </div>
      </div>

      <div className="no-drag flex flex-col items-center gap-0.5 w-full px-1">
        <div className="w-5 h-px mb-0.5" style={{ background: 'var(--border-hairline)' }} />
        <GroupTag label="SYS" />
        {SYSTEM_ITEMS.map((item) => (
          <ActivityBarIcon
            key={item.id}
            item={item}
            isActive={activeView === item.id}
            onClick={() => handleNav(item.id)}
          />
        ))}
      </div>
    </nav>
  )
}
