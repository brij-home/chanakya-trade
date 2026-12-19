/**
 * multiplexStream.js — Origin-wide singleton WebSocket client (/ws/stream).
 *
 * Replaces 4-5 concurrent HTTP/1.1 EventSource connections with one multiplexed
 * WebSocket carrying `tickers`, `alerts`, `system`, and dynamic `dom:<sym>` channels
 * with monotonic sequence IDs for gap-free reconnect replay.
 */

import { getBaseUrl } from '../store/chatStore'

const MIN_RETRY_MS = 1000
const MAX_RETRY_MS = 30000
const CB_MAX_FAILURES = 5
const CB_COOLDOWN_MS = 10 * 60 * 1000 // 10 minutes per institutional WebSocket circuit-breaker standard

const _channelListeners = new Map() // channel -> Set<{ onMessage, onOpen, onError, onDegraded }>
const _lastSeqByChannel = new Map() // channel -> number
let _socket = null
let _activeBaseUrl = null
let _retryTimer = null
let _retryDelay = MIN_RETRY_MS
let _wsDisabled = false
let _consecutiveFailures = 0
let _circuitOpenUntil = 0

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
  // Bounded negative jitter (75%-100% of delay) avoids thundering herd without exceeding base retry deadline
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
  if (_socket) {
    const old = _socket
    _socket = null
    try {
      old.onopen = null
      old.onmessage = null
      old.onerror = null
      old.onclose = null
      old.close()
    } catch (_) {}
  }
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
        return
      }
      const channel = frame?.channel
      if (!channel) return
      if (typeof frame.seq === 'number' && frame.seq > 0) {
        const prev = _lastSeqByChannel.get(channel) || 0
        // Reset sequence cursor on backend restart (any lower monotonic counter)
        if (frame.seq !== prev) {
          if (frame.seq > prev || frame.seq < prev) {
            _lastSeqByChannel.set(channel, frame.seq)
          }
        }
      }
      if (frame?.data?.type === 'ping') return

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
    } catch (_) {}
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
  _cleanupSocket()
}
