"""
web/response_contract.py
────────────────────────
Non-breaking API Response Contract SSOT for ChanakyaTrade.

Standardizes:
  - Canonical ISO-8601 IST timestamps (`+05:30`) via `iso_ist_now()` / `to_iso_ist()`
  - Canonical uppercase API status vocabulary via `normalize_api_status()`
  - Additive response headers (`X-Chanakya-Schema-Version`, `X-Chanakya-As-Of`,
    `X-Chanakya-Mode`) via `ApiContractHeadersMiddleware` without mutating existing
    JSON bodies consumed by `macos-app/`, MCP, or OpenClaw.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from config.constants import IST

logger = logging.getLogger("web.response_contract")

API_SCHEMA_VERSION = "2026.12.1"

# Strict canonical mode banner map (AGENTS.md Section 2B Rule 3)
CANONICAL_MODE_MAP: dict[str, str] = {
    "OBSERVE": "DEMO",
    "SIMULATE": "PAPER",
    "EXECUTE": "LIVE",
}

_STATUS_ALIASES: dict[str, str] = {
    "ok": "OK",
    "success": "OK",
    "succeeded": "OK",
    "healthy": "HEALTHY",
    "available": "AVAILABLE",
    "complete": "COMPLETE",
    "completed": "COMPLETE",
    "degraded": "DEGRADED",
    "stale": "STALE",
    "unavailable": "UNAVAILABLE",
    "unsupported_exchange": "UNSUPPORTED_EXCHANGE",
    "error": "ERROR",
    "failed": "ERROR",
    "off_market": "OFF_MARKET",
    "partial_data": "PARTIAL_DATA",
}

_HEADER_SCOPED_PREFIXES: tuple[str, ...] = ("/api/", "/skills/", "/health")

# Non-breaking RFC 8594 deprecation map for legacy snake_case literal /api/* paths
DEPRECATED_PATH_SUCCESSORS: dict[str, str] = {
    "/api/provider_health": "/api/provider-health",
    "/api/correlation_ids": "/api/correlation-ids",
    "/api/options/optimize_spreads": "/api/options/optimize-spreads",
    "/api/scanner/smt_divergences": "/api/scanner/smt-divergences",
    "/api/risk/behavioral_status": "/api/risk/behavioral-status",
    "/api/crypto/volatility-surface": "/api/crypto/options",
}


def iso_ist_now() -> str:
    """Return current wall-clock timestamp in canonical ISO-8601 IST (+05:30)."""
    return datetime.now(IST).isoformat()


def to_iso_ist(value: Any) -> Optional[str]:
    """Normalize epoch seconds/ms, datetime, ISO string, or prose IST timestamp to ISO-8601 IST.

    Returns None when input is empty or unparseable (never fabricates a timestamp).
    """
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=IST)
        return dt.astimezone(IST).isoformat()
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1e12:  # epoch milliseconds
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(IST).isoformat()
    raw = str(value).strip()
    if not raw:
        return None
    # Handle standard ISO strings (including trailing Z)
    iso_cand = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso_cand)
        dt = dt if dt.tzinfo is not None else dt.replace(tzinfo=IST)
        return dt.astimezone(IST).isoformat()
    except ValueError as exc_iso:
        logger.debug("[response_contract] ISO parse fallback for %r: %s", raw, exc_iso)
    # Handle known Chanakya display timestamps (e.g. "21 Dec 2026, 13:44:04 IST", "2026-12-21 13:44:04 IST")
    stripped = raw[:-4].strip() if raw.upper().endswith(" IST") else raw
    for fmt in ("%d %b %Y, %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(stripped, fmt).replace(tzinfo=IST)
            return dt.astimezone(IST).isoformat()
        except ValueError:
            continue
    return None


def normalize_api_status(raw: Any) -> str:
    """Map heterogeneous endpoint status strings to canonical uppercase vocabulary."""
    key = str(raw or "").strip().lower()
    if not key:
        return "UNAVAILABLE"
    return _STATUS_ALIASES.get(key, key.upper())


def resolve_canonical_mode_label() -> Optional[str]:
    """Return DEMO / PAPER / LIVE strictly from server mode authority, or None if unknown."""
    try:
        from engine.modes import get_current_mode

        raw_mode = str(get_current_mode().value).upper()
        return CANONICAL_MODE_MAP.get(raw_mode)
    except Exception as exc:
        logger.debug("[response_contract] Mode header lookup skipped: %s", exc)
        return None


def standard_response(
    data: Any,
    *,
    status: str = "ok",
    as_of: Any = None,
    provenance: Optional[str] = None,
    meta: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Construct a standardized non-breaking JSON response envelope for new/migrated routes."""
    out: dict[str, Any] = {
        "status": status,
        "canonical_status": normalize_api_status(status),
        "as_of": to_iso_ist(as_of) if as_of is not None else iso_ist_now(),
        "schema_version": API_SCHEMA_VERSION,
        "data": data,
    }
    if provenance is not None:
        out["provenance"] = str(provenance)
    if meta:
        out["meta"] = dict(meta)
    return out


class ApiContractHeadersMiddleware(BaseHTTPMiddleware):
    """Adds standardized X-Chanakya-* metadata headers on /api/*, /skills/*, and /health*."""

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        path = request.url.path
        if path.startswith(_HEADER_SCOPED_PREFIXES):
            response.headers["X-Chanakya-Schema-Version"] = API_SCHEMA_VERSION
            response.headers["X-Chanakya-As-Of"] = iso_ist_now()
            mode_label = resolve_canonical_mode_label()
            if mode_label is not None:
                response.headers["X-Chanakya-Mode"] = mode_label
            successor = DEPRECATED_PATH_SUCCESSORS.get(path)
            if successor:
                response.headers["Deprecation"] = "true"
                response.headers["Link"] = f'<{successor}>; rel="successor-version"'
        return response


__all__ = [
    "API_SCHEMA_VERSION",
    "CANONICAL_MODE_MAP",
    "DEPRECATED_PATH_SUCCESSORS",
    "ApiContractHeadersMiddleware",
    "iso_ist_now",
    "normalize_api_status",
    "resolve_canonical_mode_label",
    "standard_response",
    "to_iso_ist",
]
