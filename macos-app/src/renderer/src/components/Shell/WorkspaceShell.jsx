import { useEffect, useRef, useState } from 'react'
import { Activity, Info, X } from 'lucide-react'
import { useWorkspaceStore, clampBottomDrawerHeight, clampRightDrawerWidth } from '../../store/workspaceStore'
import BottomExecutionDrawer from './BottomExecutionDrawer'

function RightInspectorDrawer() {
  const rightTab = useWorkspaceStore((s) => s.rightDrawerTab)
  const toggleRightDrawer = useWorkspaceStore((s) => s.toggleRightDrawer)
  const setRightOpen = useWorkspaceStore((s) => s.setRightDrawerOpen)
  const density = useWorkspaceStore((s) => s.density)

  return (
    <aside
      className="flex flex-col h-full min-h-0 overflow-hidden border-l font-ui"
      style={{ background: 'var(--surface-raised)', borderColor: 'var(--border-hairline)' }}
      aria-label="Diagnostics and inspector drawer"
      data-testid="right-inspector-drawer"
    >
      <div
        className="flex items-center justify-between px-2 border-b flex-shrink-0"
        style={{ height: '28px', borderColor: 'var(--border-hairline)', background: 'var(--surface-overlay)' }}
      >
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => toggleRightDrawer('diagnostics')}
            className="flex items-center gap-1 px-2 h-6 rounded text-[11px] font-mono font-semibold cursor-pointer"
            style={rightTab === 'diagnostics' ? { color: 'var(--tone-info)' } : { color: 'var(--color-muted)' }}
          >
            <Activity className="w-3 h-3" />
            <span>Diagnostics</span>
          </button>
          <button
            type="button"
            onClick={() => toggleRightDrawer('inspector')}
            className="flex items-center gap-1 px-2 h-6 rounded text-[11px] font-mono font-semibold cursor-pointer"
            style={rightTab === 'inspector' ? { color: 'var(--tone-info)' } : { color: 'var(--color-muted)' }}
          >
            <Info className="w-3 h-3" />
            <span>Inspector</span>
          </button>
        </div>
        <button
          type="button"
          onClick={() => setRightOpen(false)}
          className="p-1 rounded hover:bg-white/10 cursor-pointer"
          style={{ color: 'var(--color-muted)' }}
          aria-label="Close right drawer"
        >
          <X className="w-3 h-3" />
        </button>
      </div>
      <div className="flex-1 min-h-0 overflow-auto p-3 text-xs space-y-2" style={{ color: 'var(--color-muted)' }}>
        {rightTab === 'diagnostics' ? (
          <>
            <div className="font-mono text-[10px] uppercase tracking-wider" style={{ color: 'var(--color-text-dim)' }}>
              Workspace Telemetry
            </div>
            <div className="rounded border p-2 font-mono text-[11px] space-y-1" style={{ background: 'var(--surface-inset)', borderColor: 'var(--border-hairline)' }}>
              <div className="flex justify-between"><span>Density</span><span className="font-bold uppercase">{density}</span></div>
              <div className="flex justify-between"><span>Layout</span><span>3-Zone CSS Grid</span></div>
              <div className="flex justify-between"><span>Focus Toggle</span><span>Shift+F</span></div>
              <div className="flex justify-between"><span>Exec Drawer</span><span>Ctrl+J</span></div>
            </div>
            <p className="text-[11px] leading-relaxed">
              Raw JSON payloads, heartbeat streams, and client WS error counters dock here in Phase 3.
            </p>
          </>
        ) : (
          <p className="text-[11px] leading-relaxed">
            Select a strike, alert, or order row to inspect Greeks, spread legs, and provenance details.
          </p>
        )}
      </div>
    </aside>
  )
}

/**
 * WorkspaceShell — Zero-dep CSS Grid + pointer-captured resizable 3-zone shell.
 * Cleans up every window resize / pointer listener on unmount for flat 6.5h memory.
 */
export default function WorkspaceShell({ leftRail, sidebar = null, children }) {
  const leftRailCollapsed = useWorkspaceStore((s) => s.leftRailCollapsed)
  const bottomDrawerOpen = useWorkspaceStore((s) => s.bottomDrawerOpen)
  const bottomDrawerHeight = useWorkspaceStore((s) => s.bottomDrawerHeight)
  const setBottomDrawerHeight = useWorkspaceStore((s) => s.setBottomDrawerHeight)
  const rightDrawerOpen = useWorkspaceStore((s) => s.rightDrawerOpen)
  const rightDrawerWidth = useWorkspaceStore((s) => s.rightDrawerWidth)
  const setRightDrawerWidth = useWorkspaceStore((s) => s.setRightDrawerWidth)
  const focusMode = useWorkspaceStore((s) => s.focusMode)

  const [draggingAxis, setDraggingAxis] = useState(null) // 'y' | 'x' | null
  const dragCleanupRef = useRef(null)

  // Keep drawer dimensions clamped on viewport resize (13"-15.6" 1080p safety)
  useEffect(() => {
    const onResize = () => {
      const clampedH = clampBottomDrawerHeight(useWorkspaceStore.getState().bottomDrawerHeight, window.innerHeight)
      if (clampedH !== useWorkspaceStore.getState().bottomDrawerHeight) {
        setBottomDrawerHeight(clampedH)
      }
      const clampedW = clampRightDrawerWidth(useWorkspaceStore.getState().rightDrawerWidth, window.innerWidth)
      if (clampedW !== useWorkspaceStore.getState().rightDrawerWidth) {
        setRightDrawerWidth(clampedW)
      }
    }
    window.addEventListener('resize', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      dragCleanupRef.current?.()
    }
  }, [setBottomDrawerHeight, setRightDrawerWidth])

  const startVerticalDrag = (e) => {
    e.preventDefault()
    const startY = e.clientY
    const startH = useWorkspaceStore.getState().bottomDrawerHeight
    setDraggingAxis('y')

    const onMove = (ev) => {
      const delta = startY - ev.clientY
      setBottomDrawerHeight(clampBottomDrawerHeight(startH + delta, window.innerHeight))
    }
    const stop = () => {
      setDraggingAxis(null)
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', stop)
      window.removeEventListener('pointercancel', stop)
      dragCleanupRef.current = null
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', stop)
    window.addEventListener('pointercancel', stop)
    dragCleanupRef.current = stop
  }

  const startHorizontalDrag = (e) => {
    e.preventDefault()
    const startX = e.clientX
    const startW = useWorkspaceStore.getState().rightDrawerWidth
    setDraggingAxis('x')

    const onMove = (ev) => {
      const delta = startX - ev.clientX
      setRightDrawerWidth(clampRightDrawerWidth(startW + delta, window.innerWidth))
    }
    const stop = () => {
      setDraggingAxis(null)
      window.removeEventListener('pointermove', onMove)
      window.removeEventListener('pointerup', stop)
      window.removeEventListener('pointercancel', stop)
      dragCleanupRef.current = null
    }
    window.addEventListener('pointermove', onMove)
    window.addEventListener('pointerup', stop)
    window.addEventListener('pointercancel', stop)
    dragCleanupRef.current = stop
  }

  const showLeftRail = !focusMode && !leftRailCollapsed
  const showBottomDrawer = !focusMode && bottomDrawerOpen
  const showRightDrawer = !focusMode && rightDrawerOpen

  return (
    <div className="flex flex-1 min-h-0 min-w-0 overflow-hidden" data-testid="workspace-shell">
      {showLeftRail && leftRail}
      {!focusMode && sidebar}

      <div className="flex flex-col flex-1 min-h-0 min-w-0 overflow-hidden">
        <div className="workspace-content flex flex-col flex-1 min-h-0 min-w-0 overflow-hidden">
          {children}
        </div>

        {showBottomDrawer && (
          <>
            <div
              role="separator"
              aria-orientation="horizontal"
              aria-label="Resize execution drawer"
              className="splitter-handle-y flex-shrink-0"
              data-dragging={draggingAxis === 'y' ? 'true' : 'false'}
              onPointerDown={startVerticalDrag}
            />
            <div className="flex-shrink-0 overflow-hidden" style={{ height: `${bottomDrawerHeight}px` }}>
              <BottomExecutionDrawer />
            </div>
          </>
        )}
      </div>

      {showRightDrawer && (
        <>
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize diagnostics drawer"
            className="splitter-handle-x flex-shrink-0"
            data-dragging={draggingAxis === 'x' ? 'true' : 'false'}
            onPointerDown={startHorizontalDrag}
          />
          <div className="flex-shrink-0 overflow-hidden" style={{ width: `${rightDrawerWidth}px` }}>
            <RightInspectorDrawer />
          </div>
        </>
      )}
    </div>
  )
}
