import '@testing-library/jest-dom/vitest'
import { afterEach, vi } from 'vitest'
import { cleanup } from '@testing-library/react'
import { resetMultiplexStreamForTests } from './renderer/src/utils/multiplexStream'

// Prevent JSDOM tests from opening real loopback WebSockets to a running local sidecar (e.g. :8765)
class NoopTestWebSocket {
  static CONNECTING = 0
  static OPEN = 1
  static CLOSING = 2
  static CLOSED = 3

  constructor(url) {
    this.url = url
    this.readyState = NoopTestWebSocket.CONNECTING
    this.onopen = null
    this.onmessage = null
    this.onerror = null
    this.onclose = null
  }

  send() {}

  close() {
    this.readyState = NoopTestWebSocket.CLOSED
  }
}

globalThis.WebSocket = NoopTestWebSocket

afterEach(() => {
  cleanup()
  resetMultiplexStreamForTests()
  globalThis.WebSocket = NoopTestWebSocket
  vi.restoreAllMocks()
})
