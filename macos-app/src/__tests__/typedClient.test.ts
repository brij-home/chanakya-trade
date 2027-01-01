import { afterEach, describe, expect, it, vi } from 'vitest'
import { ApiContractError, fetchTypedGet, normalizeApiErrorPayload } from '../renderer/src/api/typedClient'
import { OPENAPI_API_SCHEMA_VERSION, OPENAPI_TYPED_OPS_COUNT } from '../renderer/src/types/openapi.generated'

describe('typedClient OpenAPI contract wrapper', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('exports current schema version and typed op floor', () => {
    expect(OPENAPI_API_SCHEMA_VERSION).toBe('2026.12.1')
    expect(OPENAPI_TYPED_OPS_COUNT).toBeGreaterThanOrEqual(115)
  })

  it('normalizes canonical FastAPI error envelopes cleanly', () => {
    const err = normalizeApiErrorPayload(
      {
        status: 'error',
        canonical_status: 'ERROR',
        error_code: 'VALIDATION_ERROR',
        message: 'limit: Input should be less than or equal to 500',
        correlation_id: 'req-abc',
        schema_version: '2026.12.1',
      },
      422,
    )
    expect(err.httpStatus).toBe(422)
    expect(err.error_code).toBe('VALIDATION_ERROR')
    expect(err.correlation_id).toBe('req-abc')
    expect(err.message).toContain('limit:')
  })

  it('executes typed GET and throws ApiContractError on non-2xx', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: true,
      json: async () => ({
        mode: 'PAPER',
        backend_mode: 'SIMULATE',
        allowed_modes: ['DEMO', 'PAPER', 'LIVE'],
        description: 'Paper trading',
      }),
    } as Response)

    const mode = await fetchTypedGet('/api/mode')
    expect(mode.mode).toBe('PAPER')
    expect(mode.backend_mode).toBe('SIMULATE')

    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce({
      ok: false,
      status: 404,
      json: async () => ({
        status: 'error',
        canonical_status: 'ERROR',
        error_code: 'NOT_FOUND',
        message: 'Order missing',
      }),
    } as Response)

    await expect(fetchTypedGet('/api/health')).rejects.toBeInstanceOf(ApiContractError)
  })
})
