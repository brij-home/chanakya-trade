import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import React from 'react'
import { render, waitFor } from '@testing-library/react'
import {
  subscribeMultiplexChannel,
  resetMultiplexStreamForTests,
} from '../renderer/src/utils/multiplexStream'
import { useCardData, invalidateCardCache } from '../renderer/src/hooks/useCardData'
import { useNotificationStore } from '../renderer/src/store/notificationStore'
import VirtualizedCardList from '../renderer/src/components/UI/VirtualizedCardList'

describe('Phase 3 Performance & Multiplex Gates (P0-3, P1-6)', () => {
  const OriginalWebSocket = globalThis.WebSocket

  beforeEach(() => {
    resetMultiplexStreamForTests()
    invalidateCardCache('')
    localStorage.clear()
    vi.restoreAllMocks()
  })

  afterEach(() => {
    resetMultiplexStreamForTests()
    globalThis.WebSocket = OriginalWebSocket
    vi.useRealTimers()
  })

  it('multiplexes tickers, alerts, system, and dynamic dom:<sym> over ONE WebSocket socket', () => {
    const createdSockets = []
    class FakeWS {
      static OPEN = 1
      static CONNECTING = 0
      constructor(url) {
        this.url = url
        this.readyState = FakeWS.OPEN
        this.sent = []
        createdSockets.push(this)
        setTimeout(() => this.onopen?.(), 0)
      }
      send(raw) {
        this.sent.push(JSON.parse(raw))
      }
      close() {
        this.readyState = 3
        this.onclose?.()
      }
    }
    globalThis.WebSocket = FakeWS

    const received = { tickers: [], alerts: [], dom: [] }
    const unsub1 = subscribeMultiplexChannel('tickers', 8765, {
      onMessage: (d) => received.tickers.push(d),
    })
    const unsub2 = subscribeMultiplexChannel('alerts', 8765, {
      onMessage: (d) => received.alerts.push(d),
    })
    const unsub3 = subscribeMultiplexChannel('dom:NIFTY', 8765, {
      onMessage: (d) => received.dom.push(d),
    })

    expect(createdSockets.length).toBe(1)
    expect(createdSockets[0].sent.some((m) => m.action === 'subscribe' && m.channels.includes('alerts'))).toBe(true)

    createdSockets[0].onmessage({ data: JSON.stringify({ channel: 'tickers', seq: 1, data: { tickers: [{ symbol: 'NIFTY', ltp: 25000 }] } }) })
    createdSockets[0].onmessage({ data: JSON.stringify({ channel: 'alerts', seq: 2, data: { alert_id: 'a-1' } }) })
    createdSockets[0].onmessage({ data: JSON.stringify({ channel: 'dom:NIFTY', seq: 3, data: { best_bid: 25000 } }) })

    expect(received.tickers).toHaveLength(1)
    expect(received.alerts).toHaveLength(1)
    expect(received.dom).toHaveLength(1)

    unsub3()
    expect(createdSockets[0].sent.some((m) => m.action === 'unsubscribe' && m.channels.includes('dom:NIFTY'))).toBe(true)
    unsub1()
    unsub2()
  })

  it('passes last_seq in reconnect WebSocket URL for gap-free alert replay', () => {
    vi.useFakeTimers()
    const createdSockets = []
    class FakeWS {
      static OPEN = 1
      static CONNECTING = 0
      constructor(url) {
        this.url = url
        this.readyState = FakeWS.OPEN
        this.sent = []
        createdSockets.push(this)
        setTimeout(() => this.onopen?.(), 0)
      }
      send(raw) {
        this.sent.push(JSON.parse(raw))
      }
      close() {
        this.readyState = 3
        this.onclose?.()
      }
    }
    globalThis.WebSocket = FakeWS

    const unsub = subscribeMultiplexChannel('alerts', 8765, { onMessage: () => {} })
    expect(createdSockets).toHaveLength(1)
    createdSockets[0].onmessage({ data: JSON.stringify({ channel: 'alerts', seq: 42, data: { alert_id: 'a-42' } }) })
    // Simulate unexpected drop + reconnect backoff
    createdSockets[0].onclose()
    vi.advanceTimersByTime(1100)

    expect(createdSockets).toHaveLength(2)
    expect(decodeURIComponent(createdSockets[1].url)).toContain('last_seq={"alerts":42}')
    unsub()
  })

  it('bounds useCardData LRU cache to 200 entries so long sessions never leak', async () => {
    let fetchCount = 0
    globalThis.fetch = vi.fn().mockImplementation(async (_url, opts) => {
      fetchCount += 1
      return {
        ok: true,
        json: async () => ({ status: 'ok', data: { body: opts?.body || fetchCount } }),
      }
    })

    function Probe({ sym }) {
      const { data } = useCardData('/skills/test_lru', { sym }, { ttl: 60_000 })
      return <span>{data ? 'ok' : 'wait'}</span>
    }

    const { rerender } = render(<Probe sym="S0" />)
    for (let i = 1; i <= 205; i++) {
      rerender(<Probe sym={`S${i}`} />)
    }
    await waitFor(() => expect(fetchCount).toBeGreaterThanOrEqual(205))
    const callsBeforeRepeat = fetchCount
    // S0 was evicted (>200 entries pushed after it), so re-mounting S0 refetches
    rerender(<Probe sym="S0" />)
    await waitFor(() => expect(fetchCount).toBe(callsBeforeRepeat + 1))
  })

  it('debounces notificationStore localStorage writes instead of blocking on every SSE push', () => {
    vi.useFakeTimers()
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem')

    const store = useNotificationStore.getState()
    for (let i = 0; i < 10; i++) {
      store.addNotification({ id: `burst-${i}`, symbol: 'NIFTY' })
    }
    // Zero synchronous localStorage writes during 10-alert burst
    expect(setItemSpy).not.toHaveBeenCalled()

    vi.advanceTimersByTime(450)
    // Coalesced into 1 asynchronous write
    expect(setItemSpy).toHaveBeenCalledTimes(1)
  })

  it('virtualizes large card lists while keeping compact lists in normal flow layout', () => {
    const small = Array.from({ length: 8 }, (_, i) => ({ id: `S-${i}` }))
    const { container, rerender } = render(
      <VirtualizedCardList
        items={small}
        threshold={24}
        estimateSize={200}
        getItemKey={(x) => x.id}
        renderItem={(x) => <div data-testid="vcard">{x.id}</div>}
      />
    )
    expect(container.querySelector('[data-virtualized="false"]')).toBeTruthy()
    expect(container.querySelectorAll('[data-testid="vcard"]').length).toBe(8)

    const large = Array.from({ length: 120 }, (_, i) => ({ id: `L-${i}` }))
    rerender(
      <VirtualizedCardList
        items={large}
        threshold={24}
        estimateSize={200}
        columns={3}
        getItemKey={(x) => x.id}
        renderItem={(x) => <div data-testid="vcard">{x.id}</div>}
      />
    )
    expect(container.querySelector('[data-virtualized="true"]')).toBeTruthy()
    const mountedCount = container.querySelectorAll('[data-testid="vcard"]').length
    expect(mountedCount).toBeGreaterThan(0)
    expect(mountedCount).toBeLessThan(large.length)
  })

  it('mounts App without TDZ ReferenceError when multiplex WebSocket is enabled', async () => {
    localStorage.setItem('chanakya_setup_ready', 'true')
    class FakeWS {
      static OPEN = 1
      static CONNECTING = 0
      constructor(url) {
        this.url = url
        this.readyState = FakeWS.OPEN
        setTimeout(() => this.onopen?.(), 0)
      }
      send() {}
      close() {
        this.readyState = 3
      }
    }
    globalThis.WebSocket = FakeWS
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ onboarding_complete: true, mode: 'PAPER', tickers: [] }),
    })

    const { default: App } = await import('../renderer/src/App')
    const { container } = render(<App />)
    await waitFor(() => expect(container.textContent).toContain('ChanakyaTrade'))
  })
})
