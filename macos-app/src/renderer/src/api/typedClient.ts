/**
 * @file typedClient.ts
 * Compile-time typed fetch wrapper backed by generated OpenAPI contracts.
 * Consumers get exact response types from `openapi.generated.ts` and
 * normalized error payloads matching `web/error_handlers.py`.
 */

import { getCachedCsrfToken, resolveDefaultTimeoutMs, resolveSidecarBaseUrl } from '../hooks/useAPI'
import type { StandardErrorResponse, TypedEndpointResponses } from '../types/openapi.generated'

export type TypedGetPath = {
  [K in keyof TypedEndpointResponses]: K extends `GET ${infer P}` ? P : never
}[keyof TypedEndpointResponses]

export type TypedGetResponse<P extends TypedGetPath> = TypedEndpointResponses[`GET ${P}`]

export interface TypedApiError extends Partial<StandardErrorResponse> {
  httpStatus: number
  message: string
}

export class ApiContractError extends Error {
  readonly status: number
  readonly errorCode: string
  readonly correlationId?: string
  readonly payload: TypedApiError

  constructor(payload: TypedApiError) {
    super(payload.message)
    this.name = 'ApiContractError'
    this.status = payload.httpStatus
    this.errorCode = payload.error_code || `HTTP_${payload.httpStatus}`
    this.correlationId = payload.correlation_id || undefined
    this.payload = payload
  }
}

export function normalizeApiErrorPayload(raw: unknown, httpStatus: number): TypedApiError {
  if (raw && typeof raw === 'object') {
    const obj = raw as Record<string, unknown>
    const msg =
      (typeof obj.message === 'string' && obj.message) ||
      (typeof obj.detail === 'string' && obj.detail) ||
      (typeof obj.error === 'string' && obj.error) ||
      `Request failed with HTTP ${httpStatus}`
    return {
      ...(obj as Partial<StandardErrorResponse>),
      httpStatus,
      message: msg,
    }
  }
  return {
    httpStatus,
    message: typeof raw === 'string' && raw.trim() ? raw : `Request failed with HTTP ${httpStatus}`,
  }
}

function appendQuery(path: string, query?: Record<string, string | number | boolean | null | undefined>): string {
  if (!query) return path
  const params = new URLSearchParams()
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== '') {
      params.set(k, String(v))
    }
  }
  const qs = params.toString()
  return qs ? `${path}${path.includes('?') ? '&' : '?'}${qs}` : path
}

/**
 * Execute a typed GET request against any OpenAPI-typed endpoint.
 */
export async function fetchTypedGet<P extends TypedGetPath>(
  path: P,
  options: {
    query?: Record<string, string | number | boolean | null | undefined>
    signal?: AbortSignal
    timeoutMs?: number
    headers?: Record<string, string>
  } = {},
): Promise<TypedGetResponse<P>> {
  const baseUrl = resolveSidecarBaseUrl()
  const fullPath = appendQuery(path, options.query)
  const timeoutMs: number = Number(options.timeoutMs ?? resolveDefaultTimeoutMs(fullPath)) || 15000
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(new Error(`Timeout after ${timeoutMs}ms`)), timeoutMs)
  const onAbort = () => controller.abort(options.signal?.reason)
  options.signal?.addEventListener('abort', onAbort, { once: true })

  try {
    const headers: Record<string, string> = { Accept: 'application/json', ...(options.headers || {}) }
    const csrf = getCachedCsrfToken()
    if (csrf) headers['X-CSRF-Token'] = csrf

    const isWeb = typeof window !== 'undefined' && Boolean((window as unknown as { __CHANAKYA_TRADE_WEB__?: boolean }).__CHANAKYA_TRADE_WEB__)
    const res = await fetch(`${baseUrl}${fullPath}`, {
      method: 'GET',
      headers,
      signal: controller.signal,
      ...(isWeb ? { credentials: 'include' as RequestCredentials } : {}),
    })
    const body = await res.json().catch(() => null)
    if (!res.ok) {
      throw new ApiContractError(normalizeApiErrorPayload(body, res.status))
    }
    return body as TypedGetResponse<P>
  } finally {
    clearTimeout(timer)
    options.signal?.removeEventListener('abort', onAbort)
  }
}

export type { StandardErrorResponse, TypedEndpointResponses }
