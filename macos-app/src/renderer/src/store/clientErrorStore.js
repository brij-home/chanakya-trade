/**
 * clientErrorStore.js — Bounded client-side WS/scanner error & telemetry log.
 *
 * Deduplicates repeated client-side WebSocket, stream, and scanner errors by
 * signature into counters so OpsIncidentsTab & OpsDrawer display unified
 * backend + client diagnostics without unbounded memory growth.
 */
import { create } from 'zustand'

const MAX_CLIENT_ERROR_GROUPS = 100

export const useClientErrorStore = create((set, get) => ({
  errors: [], // [{ incident_id, priority, component, event_type, reason, action_taken, timestamp, _repeatCount, _sig, _source, details }]
  heartbeats: [], // Bounded ring buffer (max 30) for progressive-disclosure diagnostics

  recordClientError: ({
    component = 'CLIENT_WS',
    eventType = 'STREAM_ERROR',
    priority = 'P1',
    reason = 'Unknown client error',
    actionTaken = '',
    details = null,
  } = {}) => {
    const cleanReason = String(reason || 'Unknown client error').slice(0, 400)
    const sig = `${priority}|${component}|${eventType}|${cleanReason}`
    const nowIso = new Date().toISOString()

    set((s) => {
      const idx = s.errors.findIndex((e) => e._sig === sig)
      if (idx >= 0) {
        const next = [...s.errors]
        const prev = next[idx]
        next[idx] = {
          ...prev,
          timestamp: nowIso,
          _repeatCount: (prev._repeatCount || 1) + 1,
          details: details ?? prev.details,
        }
        return { errors: next }
      }
      const entry = {
        incident_id: `CLIENT-${component}-${Date.now().toString(36).toUpperCase()}`,
        priority,
        component,
        event_type: eventType,
        reason: cleanReason,
        action_taken: actionTaken,
        timestamp: nowIso,
        _repeatCount: 1,
        _sig: sig,
        _source: 'CLIENT',
        details: details || null,
      }
      const next = [entry, ...s.errors]
      if (next.length > MAX_CLIENT_ERROR_GROUPS) {
        next.length = MAX_CLIENT_ERROR_GROUPS
      }
      return { errors: next }
    })
  },

  recordHeartbeat: (channel, seq = null) => {
    const nowIso = new Date().toISOString()
    set((s) => {
      const next = [{ channel, seq, ts: nowIso }, ...s.heartbeats]
      if (next.length > 30) next.length = 30
      return { heartbeats: next }
    })
  },

  clearClientErrors: () => set({ errors: [] }),
  clearHeartbeats: () => set({ heartbeats: [] }),
  getTotalErrorCount: () => get().errors.reduce((acc, e) => acc + (e._repeatCount || 1), 0),
}))
