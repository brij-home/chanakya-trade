import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useAPI } from '../renderer/src/hooks/useAPI'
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
})
