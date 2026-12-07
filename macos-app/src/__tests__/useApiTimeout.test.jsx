import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useAPI, resolveDefaultTimeoutMs } from '../renderer/src/hooks/useAPI'
import { useChatStore } from '../renderer/src/store/chatStore'

describe('useAPI bounded timeout & external signal composition', () => {
  beforeEach(() => {
    useChatStore.setState({ port: 8765 })
    window.__CHANAKYA_TRADE_WEB__ = false
    delete window.electronAPI
  })

  afterEach(() => {
    vi.restoreAllMocks()
    delete window.electronAPI
  })

  it('enforces timeoutMs even when options.signal is provided to call()', async () => {
    global.fetch = vi.fn().mockImplementation((url, init = {}) => {
      if (String(url).includes('/api/csrf-token')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ csrf_token: 'tok-1' }),
        })
      }
      return new Promise((_, reject) => {
        init.signal?.addEventListener('abort', () => {
          const err = new Error('The operation was aborted')
          err.name = 'AbortError'
          reject(err)
        })
      })
    })

    const external = new AbortController()
    const { result } = renderHook(() => useAPI())

    let caught = null
    await act(async () => {
      try {
        await result.current.call(
          '/skills/debate_snapshot',
          { symbol: 'NIFTY', exchange: 'NSE' },
          { signal: external.signal, timeoutMs: 120 }
        )
      } catch (e) {
        caught = e
      }
    })

    expect(caught).toBeTruthy()
    expect(caught.name).toBe('TimeoutError')
    expect(caught.message).toMatch(/timed out/i)
  })

  it('aborts promptly when external options.signal aborts in web or IPC mode', async () => {
    window.electronAPI = {
      sidecarRequest: vi.fn().mockImplementation(() => new Promise(() => {})),
    }

    const external = new AbortController()
    const { result } = renderHook(() => useAPI())

    const pending = result.current.call(
      '/skills/debate_snapshot',
      { symbol: 'NIFTY', exchange: 'NSE' },
      { signal: external.signal, timeoutMs: 5000 }
    )

    setTimeout(() => external.abort(), 30)

    let caught = null
    try {
      await pending
    } catch (e) {
      caught = e
    }
    expect(caught).toBeTruthy()
    expect(caught.name).toBe('AbortError')
  })

  it('assigns extended default timeouts to heavy multi-agent/funnel/backtest endpoints and preserves 15s for fast ones', () => {
    expect(resolveDefaultTimeoutMs('/skills/funnel')).toBe(90000)
    expect(resolveDefaultTimeoutMs('/skills/deep_analyze')).toBe(90000)
    expect(resolveDefaultTimeoutMs('/skills/top_conviction')).toBe(90000)
    expect(resolveDefaultTimeoutMs('/skills/persona/council')).toBe(90000)
    expect(resolveDefaultTimeoutMs('/skills/walkforward')).toBe(60000)
    expect(resolveDefaultTimeoutMs('/skills/chat')).toBe(60000)
    expect(resolveDefaultTimeoutMs('/skills/morning_brief')).toBe(45000)
    expect(resolveDefaultTimeoutMs('/skills/quote')).toBe(15000)
    expect(resolveDefaultTimeoutMs('/api/status')).toBe(15000)
  })

  it('passes resolved extended timeoutMs through IPC for /skills/funnel when options.timeoutMs is omitted', async () => {
    window.electronAPI = {
      sidecarRequest: vi.fn().mockResolvedValue({ ok: true, status: 200, data: { status: 'ok' } }),
    }
    const { result } = renderHook(() => useAPI())
    await act(async () => {
      await result.current.call('/skills/funnel', { symbols: 'nifty_50', top_n: 2 })
    })
    expect(window.electronAPI.sidecarRequest).toHaveBeenCalledWith(
      expect.objectContaining({
        endpoint: '/skills/funnel',
        timeoutMs: 90000,
      })
    )
  })
})
