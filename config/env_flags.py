"""Centralized runtime environment & feature-flag predicates (Wave 0 micro-SSOT).

Replaces 44+ scattered `CHANAKYA_TESTING` / `PYTEST_CURRENT_TEST` checks and inline
`FYERS_PLAN` / `CHANAKYA_USE_CONSOLIDATED_DBS` lookups across the codebase.
"""

from __future__ import annotations

import os


def is_testing_env() -> bool:
    """Return True when executing inside pytest or explicit test-runner isolation."""
    return bool(
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
    )


def get_fyers_plan() -> str:
    """Return active configured Fyers subscription plan ('PRIME' default, or 'STANDARD')."""
    plan = os.environ.get("FYERS_PLAN", "PRIME").strip().upper()
    try:
        from market.fyers_rate_gate import get_fyers_rate_gate

        diag = get_fyers_rate_gate().get_diagnostics() or {}
        gate_plan = str(diag.get("plan") or "").strip().upper()
        if gate_plan in ("PRIME", "STANDARD"):
            return gate_plan
    except Exception:
        # Fallback cleanly to env during early import / minimal test environments
        return plan or "PRIME"
    return plan or "PRIME"


def is_prime_plan() -> bool:
    """Return True when running on Fyers Prime."""
    return get_fyers_plan() == "PRIME"


def use_consolidated_dbs() -> bool:
    """Return True when consolidated 4-DB SQLite topology (oms/alerts/platform) is enabled."""
    return os.environ.get("CHANAKYA_USE_CONSOLIDATED_DBS", "").strip() == "1"


def safe_float(value: object, default: float = 0.0) -> float:
    """Convert numeric input to finite float or return default (never raises)."""
    import math

    if value is None or isinstance(value, bool):
        return default
    try:
        out = float(value)  # type: ignore[arg-type]
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def safe_int(value: object, default: int = 0) -> int:
    """Convert numeric input to int safely (never raises, rejects bool)."""
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default


TRANSIENT_NETWORK_ERROR_MARKERS: tuple[str, ...] = (
    "11001",
    "getaddrinfo",
    "name resolution",
    "nameresolutionerror",
    "name or service not known",
    "could not resolve",
    "failed to perform",
    "curl: (6)",
    "curl: (7)",
    "curl: (28)",
    "max retries exceeded",
    "connectionerror",
    "connection refused",
    "connection reset",
    "winerror 10054",
    "network is unreachable",
    "no route to host",
    "timed out",
    "timeout",
    "temporary failure",
    "eof occurred",
    "ssl:",
)


def is_transient_network_error(err: object) -> bool:
    """Return True when an error string/exception indicates DNS/socket/transport outage."""
    low = str(err or "").lower()
    return any(tok in low for tok in TRANSIENT_NETWORK_ERROR_MARKERS)
