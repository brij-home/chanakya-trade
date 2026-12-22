import { useEffect, useRef } from 'react'
import { useOverlayStore, OVERLAY_BASE_Z } from '../store/overlayStore'

/**
 * useOverlayRegistration — Single hook to bind any modal/drawer to overlayStore.
 *
 * - Pushes onto the LIFO stack when `isOpen` is true and pops on close/unmount.
 * - Returns deterministic `zIndex` (respecting optional `minZIndex`, e.g., 180 for KillSwitch).
 * - Optional LIFO Escape listener (fires `onClose` ONLY when this overlay is top-most).
 */
export function useOverlayRegistration(
  type,
  isOpen,
  onClose,
  { id = null, payload = null, minZIndex = OVERLAY_BASE_Z, handleEscape = true } = {}
) {
  const idRef = useRef(id || `${type}-${Math.random().toString(36).slice(2, 8)}`)
  const resolvedId = id || idRef.current
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  // Subscribe narrowly to this entry's stack z-index
  const computedZ = useOverlayStore((s) => {
    const idx = s.stack.findIndex((item) => item.id === resolvedId)
    if (idx < 0) return minZIndex
    return Math.max(minZIndex, s.getOverlayZIndex(resolvedId))
  })

  useEffect(() => {
    if (!isOpen) return
    useOverlayStore.getState().openOverlay(type, payload, resolvedId)

    const onKeyDown = (e) => {
      if (!handleEscape || e.key !== 'Escape') return
      if (useOverlayStore.getState().isTopOverlay(resolvedId)) {
        e.preventDefault()
        e.stopPropagation()
        onCloseRef.current?.()
      }
    }
    if (handleEscape) {
      window.addEventListener('keydown', onKeyDown, true)
    }

    return () => {
      if (handleEscape) {
        window.removeEventListener('keydown', onKeyDown, true)
      }
      useOverlayStore.getState().closeOverlay(resolvedId)
    }
  }, [isOpen, type, resolvedId, handleEscape]) // eslint-disable-line react-hooks/exhaustive-deps

  return { zIndex: computedZ, overlayId: resolvedId }
}
