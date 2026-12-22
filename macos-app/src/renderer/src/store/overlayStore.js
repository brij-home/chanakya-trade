import { create } from 'zustand'

/**
 * overlayStore.js — Unified LIFO stack for modals, popovers & drawers.
 *
 * Benefits:
 * - Single z-index authority (no fighting z-50 vs z-[100] vs z-[9999]).
 * - Escape closes ONLY the top-most overlay instead of dismissing everything underneath.
 * - Holds the active right-docked inspector `detail` payload ({ kind, title, subtitle, data }).
 */

export const OVERLAY_BASE_Z = 50
export const OVERLAY_Z_STEP = 10

export const useOverlayStore = create((set, get) => ({
  // Ordered stack from bottom -> top: [{ id: string, type: string, payload: any }]
  stack: [],
  // Active detail shown inside the right-docked DetailDrawer (non-blocking)
  detail: null, // { kind: 'alert'|'order'|'position'|'council'|'metric'|'raw', title, subtitle?, data }

  openOverlay: (type, payload = null, id = null) => {
    const entryId = id || `${type}`
    set((s) => {
      // If same type+id is already open, promote it to top with updated payload
      const filtered = s.stack.filter((item) => item.id !== entryId)
      return {
        stack: [...filtered, { id: entryId, type, payload }],
      }
    })
    return entryId
  },

  closeOverlay: (typeOrId) =>
    set((s) => ({
      stack: s.stack.filter((item) => item.id !== typeOrId && item.type !== typeOrId),
    })),

  closeTop: () => {
    const cur = get().stack
    if (cur.length === 0) return null
    const top = cur[cur.length - 1]
    set({ stack: cur.slice(0, -1) })
    return top
  },

  closeAll: () => set({ stack: [] }),

  isOverlayOpen: (typeOrId) => get().stack.some((item) => item.id === typeOrId || item.type === typeOrId),

  getOverlayPayload: (typeOrId) => {
    const found = get().stack.find((item) => item.id === typeOrId || item.type === typeOrId)
    return found ? found.payload : null
  },

  getOverlayZIndex: (typeOrId) => {
    const idx = get().stack.findIndex((item) => item.id === typeOrId || item.type === typeOrId)
    if (idx < 0) return OVERLAY_BASE_Z
    return OVERLAY_BASE_Z + idx * OVERLAY_Z_STEP
  },

  isTopOverlay: (typeOrId) => {
    const stack = get().stack
    if (stack.length === 0) return true
    const top = stack[stack.length - 1]
    return top.id === typeOrId || top.type === typeOrId
  },

  setDetail: (detail) => set({ detail: detail || null }),
  clearDetail: () => set({ detail: null }),
}))

/**
 * Convenience helper to inspect any alert/order/council/strike in the right-docked
 * DetailDrawer without blocking pop-ups.
 */
export function inspectInDrawer(detail, { openDrawer = true, workspaceStore = null } = {}) {
  useOverlayStore.getState().setDetail(detail || null)
  if (openDrawer && workspaceStore?.getState) {
    const ws = workspaceStore.getState()
    if (!ws.rightDrawerOpen) ws.setRightDrawerOpen(true)
    if (ws.rightDrawerTab !== 'inspector') ws.toggleRightDrawer('inspector')
  }
}
