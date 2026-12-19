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

const _channelListeners = new Map() // channel -> Set<{ onMessage, onOpen, onError }>
const _lastSeqByChannel = new Map() // channel -> number
let _socket = null
let _activeBaseUrl = null
let _retryTimer = null
let _retryDelay = MIN_RETRY_MS
let _wsDisabled = false

export function isMultiplexWebSocketSupported() {
  return typeof WebSocket !== 'undefined' && !_wsDisabled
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
    } catch (_) {}
  }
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
          } catch (_) {}
        }
      }
    }

    ws.onmessage = (event) => {
      if (!event?.data) return
      let frame
      try {
        frame = JSON.parse(event.data)
      } catch (_) {
        return
      }
      const channel = frame?.channel
      if (!channel) return
      if (typeof frame.seq === 'number' && frame.seq > 0) {
        const prev = _lastSeqByChannel.get(channel) || 0
        // Reset sequence cursor when backend restarts with a lower monotonic counter
        if (frame.seq > prev || frame.seq < prev - 50) {
          _lastSeqByChannel.set(channel, frame.seq)
        }
      }
      if (frame?.data?.type === 'ping') return

      const listeners = _channelListeners.get(channel)
      if (!listeners) return
      const payload = frame.data !== undefined ? frame.data : frame
      for (const sub of listeners) {
        try {
          sub.onMessage?.(payload, frame)
        } catch (_) {}
      }
    }

    ws.onerror = (err) => {
      for (const set of _channelListeners.values()) {
        for (const sub of set) {
          try {
            sub.onError?.(err)
          } catch (_) {}
        }
      }
    }

    ws.onclose = () => {
      if (_socket === ws) _socket = null
      if (_channelListeners.size === 0 || !isMultiplexWebSocketSupported()) return
      if (_retryTimer) clearTimeout(_retryTimer)
      // Bounded negative jitter (75%-100% of delay) avoids thundering herd without exceeding base retry deadline
      const delayMs = Math.max(100, Math.floor(_retryDelay * (0.75 + Math.random() * 0.25)))
      _retryTimer = setTimeout(() => {
        _retryDelay = Math.min(_retryDelay * 2, MAX_RETRY_MS)
        _connectIfNeeded(_activeBaseUrl)
      }, delayMs)
    }
  } catch (err) {
    // Do not permanently disable WS on transient constructor/network errors; retry with backoff
    if (_retryTimer) clearTimeout(_retryTimer)
    const delayMs = Math.max(100, Math.floor(_retryDelay * (0.75 + Math.random() * 0.25)))
    _retryTimer = setTimeout(() => {
      _retryDelay = Math.min(_retryDelay * 2, MAX_RETRY_MS)
      _connectIfNeeded(_activeBaseUrl)
    }, delayMs)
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
  _retryDelay = MIN_RETRY_MS
  _cleanupSocket()
}
