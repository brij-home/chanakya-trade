import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fetchJsonWithEtag, clearEtagCache } from '../renderer/src/utils/etagFetch'

describe('fetchJsonWithEtag', () => {
  beforeEach(() => {
    clearEtagCache()
    vi.restoreAllMocks()
  })

  it('sends If-None-Match on subsequent polls and skips json() on 304', async () => {
    const jsonSpy200 = vi.fn().mockResolvedValue({ ok: true, items: [1, 2] })
    const jsonSpy304 = vi.fn()
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        headers: new Headers({ etag: 'W/"abc123"' }),
        json: jsonSpy200,
      })
      .mockResolvedValueOnce({
        ok: false,
        status: 304,
        headers: new Headers({ etag: 'W/"abc123"' }),
        json: jsonSpy304,
      })

    global.fetch = fetchMock

    const url = 'http://127.0.0.1:8765/api/market/depth-radar?segment=INDICES&limit=80'
    const r1 = await fetchJsonWithEtag(url)
    expect(r1.ok).toBe(true)
    expect(r1.status).toBe(200)
    expect(r1.notModified).toBe(false)
    expect(r1.data).toEqual({ ok: true, items: [1, 2] })
    expect(jsonSpy200).toHaveBeenCalledTimes(1)

    const r2 = await fetchJsonWithEtag(url)
    expect(r2.ok).toBe(true)
    expect(r2.status).toBe(304)
    expect(r2.notModified).toBe(true)
    expect(r2.data).toEqual({ ok: true, items: [1, 2] })
    expect(jsonSpy304).not.toHaveBeenCalled()
    expect(fetchMock.mock.calls[1][1].headers['If-None-Match']).toBe('W/"abc123"')
  })
})
