"""
web/error_handlers.py
─────────────────────
Centralized, backward-compatible FastAPI error envelope handlers (SSOT).

All HTTPException (400/401/403/404/409/429/502/503...), RequestValidationError (422),
Payload Too Large (413), and unhandled 500 responses share one canonical shape:
  status, canonical_status, error_code, message, detail, as_of (IST), timestamp,
  schema_version, correlation_id, and optional incident_id / error.

Preserves FastAPI's legacy `detail` field verbatim so existing UI components,
OpenClaw consumers, and tests continue to work without breaking changes.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from web.response_contract import API_SCHEMA_VERSION, iso_ist_now

_HTTP_STATUS_ERROR_CODES: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    500: "INTERNAL_SERVER_ERROR",
    502: "BAD_GATEWAY",
    503: "SERVICE_UNAVAILABLE",
    504: "GATEWAY_TIMEOUT",
}


def http_status_to_error_code(status_code: int) -> str:
    """Map an HTTP status code to a stable uppercase error_code string."""
    return _HTTP_STATUS_ERROR_CODES.get(int(status_code), f"HTTP_{int(status_code)}")


def build_error_payload(
    *,
    error_code: str,
    message: str,
    detail: Any = None,
    correlation_id: Optional[str] = None,
    incident_id: Optional[str] = None,
    legacy_error: Optional[str] = None,
) -> dict[str, Any]:
    """Construct the canonical StandardErrorResponse-compatible JSON dictionary."""
    ts_ist = iso_ist_now()
    payload: dict[str, Any] = {
        "status": "error",
        "canonical_status": "ERROR",
        "error_code": str(error_code),
        "message": str(message),
        "detail": message if detail is None else detail,
        "as_of": ts_ist,
        "timestamp": ts_ist,
        "schema_version": API_SCHEMA_VERSION,
    }
    if correlation_id:
        payload["correlation_id"] = str(correlation_id)
    if incident_id:
        payload["incident_id"] = str(incident_id)
    if legacy_error is not None:
        payload["error"] = str(legacy_error)
    return payload


def _extract_correlation_id(request: Request) -> Optional[str]:
    cid = getattr(request.state, "correlation_id", None)
    return str(cid) if cid else None


def _summarize_validation_errors(errors: list[dict[str, Any]]) -> str:
    if not errors:
        return "Request validation failed"
    parts: list[str] = []
    for err in errors[:3]:
        loc_items = [str(x) for x in (err.get("loc") or []) if x not in ("body", "query", "path")]
        loc = ".".join(loc_items) or "request"
        msg = str(err.get("msg") or "invalid value")
        parts.append(f"{loc}: {msg}")
    summary = "; ".join(parts)
    if len(errors) > 3:
        summary += f" (+{len(errors) - 3} more)"
    return summary


def register_error_handlers(app: FastAPI) -> None:
    """Attach canonical HTTPException and RequestValidationError handlers to `app`."""

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, str):
            msg = detail
        elif isinstance(detail, dict):
            msg = str(
                detail.get("message") or detail.get("detail") or detail.get("error") or detail
            )
        else:
            msg = str(detail)
        return JSONResponse(
            status_code=exc.status_code,
            content=build_error_payload(
                error_code=http_status_to_error_code(exc.status_code),
                message=msg,
                detail=jsonable_encoder(detail),
                correlation_id=_extract_correlation_id(request),
            ),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        encoded_errors = jsonable_encoder(exc.errors())
        return JSONResponse(
            status_code=422,
            content=build_error_payload(
                error_code="VALIDATION_ERROR",
                message=_summarize_validation_errors(encoded_errors),
                detail=encoded_errors,
                correlation_id=_extract_correlation_id(request),
            ),
        )


__all__ = [
    "build_error_payload",
    "http_status_to_error_code",
    "register_error_handlers",
]
