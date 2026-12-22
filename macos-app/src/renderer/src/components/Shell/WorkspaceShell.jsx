import { useEffect, useRef, useState } from 'react'
import { useWorkspaceStore, clampBottomDrawerHeight, clampRightDrawerWidth } from '../../store/workspaceStore'
import BottomExecutionDrawer from './BottomExecutionDrawer'
import DetailDrawer from './DetailDrawer'

function RightInspectorDrawer() {
  return <DetailDrawer />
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
