import { create } from 'zustand'

const STORAGE_KEY = 'chanakya_workspace_v1'

export const BOTTOM_DRAWER_MIN_PX = 150
export const BOTTOM_DRAWER_MAX_PX = 480
export const RIGHT_DRAWER_MIN_PX = 260
export const RIGHT_DRAWER_MAX_PX = 560

const DEFAULT_STATE = {
  density: 'compact', // 'compact' (09:15 IST live default) | 'analyst'
  leftRailCollapsed: false,
  bottomDrawerOpen: false,
  bottomDrawerHeight: 240,
  bottomDrawerTab: 'orders', // 'orders' | 'spreads' | 'pnl' | 'rejects' | 'ledger'
  rightDrawerOpen: false,
  rightDrawerWidth: 340,
  rightDrawerTab: 'diagnostics', // 'diagnostics' | 'inspector'
  focusMode: false,
}

export function clampBottomDrawerHeight(px, viewportHeight) {
  const dynamicMax = viewportHeight ? Math.max(BOTTOM_DRAWER_MIN_PX, Math.min(BOTTOM_DRAWER_MAX_PX, Math.floor(viewportHeight * 0.55))) : BOTTOM_DRAWER_MAX_PX
  const n = Number(px)
  if (!Number.isFinite(n)) return DEFAULT_STATE.bottomDrawerHeight
  return Math.max(BOTTOM_DRAWER_MIN_PX, Math.min(dynamicMax, Math.round(n)))
}

export function clampRightDrawerWidth(px, viewportWidth) {
  const dynamicMax = viewportWidth ? Math.max(RIGHT_DRAWER_MIN_PX, Math.min(RIGHT_DRAWER_MAX_PX, Math.floor(viewportWidth * 0.42))) : RIGHT_DRAWER_MAX_PX
  const n = Number(px)
  if (!Number.isFinite(n)) return DEFAULT_STATE.rightDrawerWidth
  return Math.max(RIGHT_DRAWER_MIN_PX, Math.min(dynamicMax, Math.round(n)))
}

function loadPersistedWorkspace() {
  try {
    if (typeof window === 'undefined') return { ...DEFAULT_STATE }
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return { ...DEFAULT_STATE }
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object') return { ...DEFAULT_STATE }
    const density = parsed.density === 'analyst' ? 'analyst' : 'compact'
    return {
      density,
      leftRailCollapsed: Boolean(parsed.leftRailCollapsed),
      bottomDrawerOpen: Boolean(parsed.bottomDrawerOpen),
      bottomDrawerHeight: clampBottomDrawerHeight(parsed.bottomDrawerHeight, window.innerHeight),
      bottomDrawerTab: ['orders', 'spreads', 'pnl', 'rejects', 'ledger'].includes(parsed.bottomDrawerTab)
        ? parsed.bottomDrawerTab
        : DEFAULT_STATE.bottomDrawerTab,
      rightDrawerOpen: Boolean(parsed.rightDrawerOpen),
      rightDrawerWidth: clampRightDrawerWidth(parsed.rightDrawerWidth, window.innerWidth),
      rightDrawerTab: ['diagnostics', 'inspector'].includes(parsed.rightDrawerTab)
        ? parsed.rightDrawerTab
        : DEFAULT_STATE.rightDrawerTab,
      focusMode: false, // Never boot trapped in hidden-chrome focus mode
    }
  } catch {
    return { ...DEFAULT_STATE }
  }
}

function persistWorkspace(state) {
  try {
    if (typeof window === 'undefined') return
    const snapshot = {
      density: state.density,
      leftRailCollapsed: state.leftRailCollapsed,
      bottomDrawerOpen: state.bottomDrawerOpen,
      bottomDrawerHeight: state.bottomDrawerHeight,
      bottomDrawerTab: state.bottomDrawerTab,
      rightDrawerOpen: state.rightDrawerOpen,
      rightDrawerWidth: state.rightDrawerWidth,
      rightDrawerTab: state.rightDrawerTab,
    }
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(snapshot))
  } catch {
    // Ignore storage quota/privacy-mode errors
  }
}

export function applyDensityToDocument(density) {
  if (typeof document === 'undefined') return
  const next = density === 'analyst' ? 'analyst' : 'compact'
  document.documentElement.dataset.density = next
  document.documentElement.style.setProperty('--density', next)
}

const initial = loadPersistedWorkspace()
applyDensityToDocument(initial.density)

export const useWorkspaceStore = create((set, get) => ({
  ...initial,
  killSwitchModalOpen: false,
  discoveryPolicy: null,

  setDiscoveryPolicy: (policy) => {
    const normalized = typeof policy === 'string' ? policy : (policy && typeof policy === 'object' ? policy.profile || null : null)
    set({ discoveryPolicy: normalized })
  },

  setDensity: (density) => {
    const next = density === 'analyst' ? 'analyst' : 'compact'
    applyDensityToDocument(next)
    set((s) => {
      const updated = { ...s, density: next }
      persistWorkspace(updated)
      return { density: next }
    })
  },

  toggleDensity: () => {
    const next = get().density === 'compact' ? 'analyst' : 'compact'
    get().setDensity(next)
  },

  toggleLeftRail: () =>
    set((s) => {
      const next = !s.leftRailCollapsed
      persistWorkspace({ ...s, leftRailCollapsed: next })
      return { leftRailCollapsed: next }
    }),

  setBottomDrawerOpen: (open) =>
    set((s) => {
      const next = Boolean(open)
      persistWorkspace({ ...s, bottomDrawerOpen: next })
      return { bottomDrawerOpen: next }
    }),

  toggleBottomDrawer: (tab = null) =>
    set((s) => {
      const nextOpen = tab && s.bottomDrawerOpen && s.bottomDrawerTab !== tab ? true : !s.bottomDrawerOpen
      const nextTab = tab || s.bottomDrawerTab
      persistWorkspace({ ...s, bottomDrawerOpen: nextOpen, bottomDrawerTab: nextTab })
      return { bottomDrawerOpen: nextOpen, bottomDrawerTab: nextTab }
    }),

  setBottomDrawerTab: (tab) =>
    set((s) => {
      persistWorkspace({ ...s, bottomDrawerTab: tab, bottomDrawerOpen: true })
      return { bottomDrawerTab: tab, bottomDrawerOpen: true }
    }),

  setBottomDrawerHeight: (px) => {
    const clamped = clampBottomDrawerHeight(px, typeof window !== 'undefined' ? window.innerHeight : undefined)
    set((s) => {
      persistWorkspace({ ...s, bottomDrawerHeight: clamped })
      return { bottomDrawerHeight: clamped }
    })
  },

  setRightDrawerOpen: (open) =>
    set((s) => {
      const next = Boolean(open)
      persistWorkspace({ ...s, rightDrawerOpen: next })
      return { rightDrawerOpen: next }
    }),

  toggleRightDrawer: (tab = null) =>
    set((s) => {
      const nextOpen = tab && s.rightDrawerOpen && s.rightDrawerTab !== tab ? true : !s.rightDrawerOpen
      const nextTab = tab || s.rightDrawerTab
      persistWorkspace({ ...s, rightDrawerOpen: nextOpen, rightDrawerTab: nextTab })
      return { rightDrawerOpen: nextOpen, rightDrawerTab: nextTab }
    }),

  setRightDrawerWidth: (px) => {
    const clamped = clampRightDrawerWidth(px, typeof window !== 'undefined' ? window.innerWidth : undefined)
    set((s) => {
      persistWorkspace({ ...s, rightDrawerWidth: clamped })
      return { rightDrawerWidth: clamped }
    })
  },

  toggleFocusMode: () => set((s) => ({ focusMode: !s.focusMode })),
  setFocusMode: (val) => set({ focusMode: Boolean(val) }),

  setKillSwitchModalOpen: (open) => set({ killSwitchModalOpen: Boolean(open) }),

  applyPreset: (presetId) => {
    let next = null
    if (presetId === 'live_scalp') {
      next = {
        density: 'compact',
        leftRailCollapsed: false,
        bottomDrawerOpen: false,
        rightDrawerOpen: false,
        focusMode: false,
      }
    } else if (presetId === 'gamma_alerts') {
      next = {
        density: 'compact',
        leftRailCollapsed: false,
        bottomDrawerOpen: false,
        rightDrawerOpen: true,
        rightDrawerTab: 'inspector',
        focusMode: false,
      }
    } else if (presetId === 'eod_review') {
      next = {
        density: 'analyst',
        leftRailCollapsed: false,
        bottomDrawerOpen: true,
        bottomDrawerTab: 'pnl',
        rightDrawerOpen: true,
        rightDrawerTab: 'diagnostics',
        focusMode: false,
      }
    }
    if (!next) return null
    applyDensityToDocument(next.density)
    set((s) => {
      const merged = { ...s, ...next }
      persistWorkspace(merged)
      return next
    })
    return presetId
  },

  resetWorkspaceLayout: () => {
    applyDensityToDocument(DEFAULT_STATE.density)
    persistWorkspace(DEFAULT_STATE)
    set({ ...DEFAULT_STATE, killSwitchModalOpen: false })
  },
}))
