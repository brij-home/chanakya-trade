/**
 * multiplexStream.js — Origin-wide singleton WebSocket client (/ws/stream).
 *
 * Replaces 4-5 concurrent HTTP/1.1 EventSource connections with one multiplexed
 * WebSocket carrying `tickers`, `alerts`, `system`, and dynamic `dom:<sym>` channels
 * with monotonic sequence IDs for gap-free reconnect replay and reactive WS health
 * telemetry stored in `useWsHealthStore` (zero tick-row re-renders).
 */

import { create } from 'zustand'
import { getBaseUrl } from '../store/chatStore'
import { useClientErrorStore } from '../store/clientErrorStore'

const MIN_RETRY_MS = 1000
const MAX_RETRY_MS = 30000
const CB_MAX_FAILURES = 5
const CB_COOLDOWN_MS = 10 * 60 * 1000 // 10 minutes per institutional WebSocket circuit-breaker standard
const HEALTH_FLUSH_INTERVAL_MS = 1000

const _channelListeners = new Map() // channel -> Set<{ onMessage, onOpen, onError, onDegraded }>
const _lastSeqByChannel = new Map() // channel -> number
let _socket = null
let _activeBaseUrl = null
let _retryTimer = null
let _healthTimer = null
let _retryDelay = MIN_RETRY_MS
let _wsDisabled = false
let _consecutiveFailures = 0
let _circuitOpenUntil = 0

// High-frequency counters buffered in module scope and flushed at 1 Hz to avoid re-renders
let _framesInWindow = 0
let _windowStartMs = Date.now()
let _lastFrameAt = null
let _seqGapCount = 0
let _retryCount = 0
let _msgPerSec = 0

export const useWsHealthStore = create(() => ({
  readyState: 3, // WebSocket.CLOSED
  lastFrameAt: null,
  msgPerSec: 0,
  seqGapCount: 0,
  retryCount: 0,
  circuitOpenUntil: 0,
  subscribedChannels: [],
}))

function _flushWsHealth(force = false) {
  const now = Date.now()
  const elapsedSec = Math.max(0.25, (now - _windowStartMs) / 1000)
  if (force || elapsedSec >= 0.9) {
    _msgPerSec = Math.round((_framesInWindow / elapsedSec) * 10) / 10
    _framesInWindow = 0
    _windowStartMs = now
  }
  const readyState = _socket ? _socket.readyState : 3
  const subscribedChannels = Array.from(_channelListeners.keys())
  const prev = useWsHealthStore.getState()
  if (
    prev.readyState !== readyState ||
    prev.lastFrameAt !== _lastFrameAt ||
    prev.msgPerSec !== _msgPerSec ||
    prev.seqGapCount !== _seqGapCount ||
    prev.retryCount !== _retryCount ||
    prev.circuitOpenUntil !== _circuitOpenUntil ||
    prev.subscribedChannels.length !== subscribedChannels.length ||
    prev.subscribedChannels.some((c, i) => c !== subscribedChannels[i])
  ) {
    useWsHealthStore.setState({
      readyState,
      lastFrameAt: _lastFrameAt,
      msgPerSec: _msgPerSec,
      seqGapCount: _seqGapCount,
      retryCount: _retryCount,
      circuitOpenUntil: _circuitOpenUntil,
      subscribedChannels,
    })
  }
}

function _ensureHealthTimer() {
  if (_healthTimer || typeof setInterval === 'undefined') return
  _healthTimer = setInterval(() => _flushWsHealth(false), HEALTH_FLUSH_INTERVAL_MS)
}

function _stopHealthTimer() {
  if (_healthTimer) {
    clearInterval(_healthTimer)
    _healthTimer = null
  }
}

export function isMultiplexCircuitOpen() {
  return Date.now() < _circuitOpenUntil
}

export function isMultiplexWebSocketSupported() {
  return typeof WebSocket !== 'undefined' && !_wsDisabled && !isMultiplexCircuitOpen()
}

function _toWsUrl(baseUrl, channels, lastSeqObj = null) {
  const wsBase = String(baseUrl || '').replace(/^http:/i, 'ws:').replace(/^https:/i, 'wss:')
  const params = []
  if (channels.length > 0) {
    params.push(`channels=${encodeURIComponent(channels.join(','))}`)
  }
  if (lastSeqObj && Object.keys(lastSeqObj).length > 0) {
    params.push(`last_seq=${encodeURIComponent(JSON.stringify(lastSeqObj))}`)
  }
  const qs = params.length > 0 ? `?${params.join('&')}` : ''
  return `${wsBase}/ws/stream${qs}`
}

function _sendControl(payload) {
  if (_socket && _socket.readyState === WebSocket.OPEN) {
    try {
      _socket.send(JSON.stringify(payload))
    } catch (err) {
      console.debug('[multiplexStream] control send error:', err)
    }
  }
}

function _notifyDegraded(reason) {
  console.warn(`[multiplexStream] Circuit OPEN (DEGRADED) for ${CB_COOLDOWN_MS / 60000}m: ${reason}`)
  useClientErrorStore.getState().recordClientError({
    component: 'WS_MULTIPLEX',
    eventType: 'CIRCUIT_OPEN',
    priority: 'P1',
    reason: `WebSocket circuit breaker OPEN (10m cooldown): ${reason}`,
    actionTaken: 'Falling back to HTTP polling',
  })
  _flushWsHealth(true)
  for (const set of _channelListeners.values()) {
    for (const sub of set) {
      try {
        sub.onDegraded?.(reason)
        sub.onError?.(new Error(reason))
      } catch (err) {
        console.debug('[multiplexStream] listener degraded callback error:', err)
      }
    }
  }
}

function _scheduleReconnectOrTrip(reason) {
  if (_channelListeners.size === 0 || _wsDisabled) return
  if (_retryTimer) clearTimeout(_retryTimer)
  _consecutiveFailures += 1
  _retryCount += 1
  if (_consecutiveFailures >= CB_MAX_FAILURES) {
    _circuitOpenUntil = Date.now() + CB_COOLDOWN_MS
    _retryDelay = MIN_RETRY_MS
    _notifyDegraded(reason || '5 consecutive WebSocket failures')
    _retryTimer = setTimeout(() => {
      _circuitOpenUntil = 0
      _consecutiveFailures = 0
      _connectIfNeeded(_activeBaseUrl)
    }, CB_COOLDOWN_MS)
    return
  }
  useClientErrorStore.getState().recordClientError({
    component: 'WS_MULTIPLEX',
    eventType: 'DISCONNECT',
    priority: 'P2',
    reason: reason || 'WebSocket disconnected unexpectedly',
    actionTaken: `Reconnecting (attempt ${_consecutiveFailures}/${CB_MAX_FAILURES})`,
  })
  _flushWsHealth(true)
  const delayMs = Math.max(100, Math.floor(_retryDelay * (0.75 + Math.random() * 0.25)))
  _retryTimer = setTimeout(() => {
    _retryDelay = Math.min(_retryDelay * 2, MAX_RETRY_MS)
    _connectIfNeeded(_activeBaseUrl)
  }, delayMs)
}

function _cleanupSocket() {
  if (_retryTimer) {
    clearTimeout(_retryTimer)
    _retryTimer = null
  }
  _stopHealthTimer()
  if (_socket) {
    const old = _socket
    _socket = null
    try {
      old.onopen = null
      old.onmessage = null
      old.onerror = null
      old.onclose = null
      old.close()
    } catch {
      // ignore close errors during teardown
    }
  }
  _flushWsHealth(true)
}

function _connectIfNeeded(baseUrl) {
  if (!isMultiplexWebSocketSupported() || !baseUrl || _channelListeners.size === 0) return
  if (_socket && (_socket.readyState === WebSocket.OPEN || _socket.readyState === WebSocket.CONNECTING)) {
    if (_activeBaseUrl === baseUrl) return
    _cleanupSocket()
  }

  _activeBaseUrl = baseUrl
  const channels = Array.from(_channelListeners.keys())
  const initLastSeq = {}
  for (const ch of channels) {
    if (_lastSeqByChannel.has(ch)) {
      initLastSeq[ch] = _lastSeqByChannel.get(ch)
    }
  }
  try {
    const ws = new WebSocket(_toWsUrl(baseUrl, channels, initLastSeq))
    _socket = ws
    _ensureHealthTimer()
    _flushWsHealth(true)

    ws.onopen = () => {
      _retryDelay = MIN_RETRY_MS
      _consecutiveFailures = 0
      _circuitOpenUntil = 0
      const lastSeqObj = {}
      for (const ch of _channelListeners.keys()) {
        if (_lastSeqByChannel.has(ch)) {
          lastSeqObj[ch] = _lastSeqByChannel.get(ch)
        }
      }
      if (Object.keys(lastSeqObj).length > 0) {
        _sendControl({ action: 'subscribe', channels: Array.from(_channelListeners.keys()), last_seq: lastSeqObj })
      }
      _flushWsHealth(true)
      for (const set of _channelListeners.values()) {
        for (const sub of set) {
          try {
            sub.onOpen?.()
          } catch (err) {
            console.debug('[multiplexStream] listener onOpen error:', err)
          }
        }
      }
    }

    ws.onmessage = (event) => {
      if (!event?.data) return
      let frame
      try {
        frame = JSON.parse(event.data)
      } catch (err) {
        console.debug('[multiplexStream] malformed JSON frame:', err)
        useClientErrorStore.getState().recordClientError({
          component: 'WS_MULTIPLEX',
          eventType: 'MALFORMED_FRAME',
          priority: 'P3',
          reason: err?.message || 'Malformed JSON frame received',
        })
        return
      }
      const channel = frame?.channel
      if (!channel) return
      _framesInWindow += 1
      _lastFrameAt = Date.now()
      if (typeof frame.seq === 'number' && frame.seq > 0) {
        const prev = _lastSeqByChannel.get(channel) || 0
        if (prev > 0 && frame.seq > prev + 1 && channel === 'alerts') {
          // Track monotonic sequence gaps on replay-backed alerts channel
          _seqGapCount += frame.seq - prev - 1
          useClientErrorStore.getState().recordClientError({
            component: 'WS_MULTIPLEX',
            eventType: 'SEQ_GAP',
            priority: 'P2',
            reason: `Sequence gap on channel '${channel}': jumped ${prev} → ${frame.seq}`,
          })
          _flushWsHealth(true)
        }
        if (frame.seq !== prev) {
          _lastSeqByChannel.set(channel, frame.seq)
        }
      }
      if (frame?.data?.type === 'ping') {
        useClientErrorStore.getState().recordHeartbeat(channel, frame.seq ?? null)
        return
      }

      const listeners = _channelListeners.get(channel)
      if (!listeners) return
      const payload = frame.data !== undefined ? frame.data : frame
      for (const sub of listeners) {
        try {
          sub.onMessage?.(payload, frame)
        } catch (err) {
          console.debug('[multiplexStream] listener onMessage error:', err)
        }
      }
    }

    ws.onerror = (err) => {
      _flushWsHealth(true)
      for (const set of _channelListeners.values()) {
        for (const sub of set) {
          try {
            sub.onError?.(err)
          } catch (cbErr) {
            console.debug('[multiplexStream] listener onError error:', cbErr)
          }
        }
      }
    }

    ws.onclose = (ev) => {
      if (_socket === ws) _socket = null
      _scheduleReconnectOrTrip(ev?.reason || `WebSocket closed (${ev?.code ?? 'unknown'})`)
    }
  } catch (err) {
    _scheduleReconnectOrTrip(err?.message || 'WebSocket constructor error')
  }
}

/**
 * Subscribe a listener to one channel (`tickers`, `alerts`, `system`, `dom:<sym>`)
 * on the shared `/ws/stream` WebSocket. Returns an idempotent unsubscribe function.
 */
export function subscribeMultiplexChannel(channel, port, callbacks = {}) {
  if (!channel || !isMultiplexWebSocketSupported()) {
    return () => {}
  }
  const baseUrl = getBaseUrl(port)
  const entry = {
    onMessage: callbacks.onMessage,
    onOpen: callbacks.onOpen,
    onError: callbacks.onError,
    onDegraded: callbacks.onDegraded,
  }
  let set = _channelListeners.get(channel)
  const isNewChannel = !set
  if (!set) {
    set = new Set()
    _channelListeners.set(channel, set)
  }
  set.add(entry)

  if (_socket && _socket.readyState === WebSocket.OPEN) {
    if (isNewChannel) {
      const lastSeq = _lastSeqByChannel.get(channel)
      _sendControl({
        action: 'subscribe',
        channels: [channel],
        ...(lastSeq != null ? { last_seq: { [channel]: lastSeq } } : {}),
      })
    }
    try {
      entry.onOpen?.()
    } catch {
      // listener error isolated
    }
    _flushWsHealth(true)
  } else {
    _connectIfNeeded(baseUrl)
  }

  return () => {
    const curSet = _channelListeners.get(channel)
    if (!curSet) return
    curSet.delete(entry)
    if (curSet.size === 0) {
      _channelListeners.delete(channel)
      _sendControl({ action: 'unsubscribe', channels: [channel] })
    }
    if (_channelListeners.size === 0) {
      _cleanupSocket()
    } else {
      _flushWsHealth(true)
    }
  }
}

export function resetMultiplexStreamForTests() {
  _channelListeners.clear()
  _lastSeqByChannel.clear()
  _wsDisabled = false
  _consecutiveFailures = 0
  _circuitOpenUntil = 0
  _retryDelay = MIN_RETRY_MS
  _framesInWindow = 0
  _windowStartMs = Date.now()
  _lastFrameAt = null
  _seqGapCount = 0
  _retryCount = 0
  _msgPerSec = 0
  _cleanupSocket()
  useWsHealthStore.setState({
    readyState: 3,
    lastFrameAt: null,
    msgPerSec: 0,
    seqGapCount: 0,
    retryCount: 0,
    circuitOpenUntil: 0,
    subscribedChannels: [],
  })
}
