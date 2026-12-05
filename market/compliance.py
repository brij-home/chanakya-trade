"""
market/compliance.py
────────────────────
SEBI Retail Algo Framework (Apr 1, 2026 / NSE Circular NSE/INSP/77559) &
Fyers Prime v3 Pre-Flight Execution Compliance Engine.

Deterministic guardrails:
  1. Registered `-200` Fyers Algo App ID verification for LIVE arming
     (`-100` permitted strictly for SHADOW / DATA_ONLY / SIMULATE / OBSERVE).
  2. Live Egress Public Static IPv4 verification against `FYERS_STATIC_IP`
     before arming LIVE execution.
  3. Daily 2FA Session Lifecycle check (`06:30 IST` boundary awareness).
  4. Strict `offlineOrder=False` payload sanitizer (prohibits AMO/offline orders).
  5. Canonical 16-character alphanumeric `broker_order_tag` derivation shared
     1:1 across OMS, Fyers adapter, OrderSocket, and RecoveryWorker.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from typing import Any, Callable, Optional

from config.constants import IST

logger = logging.getLogger("market.compliance")

DEFAULT_STATIC_IP_ENDPOINTS: tuple[str, ...] = (
    "https://api.ipify.org",
    "https://checkip.amazonaws.com",
    "https://ipv4.icanhazip.com",
)
_ALGO_SUFFIX_LIVE = "-200"
_ALGO_SUFFIX_LEGACY = "-100"
_FYERS_DAILY_TOKEN_RESET_IST = dtime(6, 30)


@dataclass
class ComplianceCheckResult:
    name: str
    passed: bool
    status: str  # PASS | WARN | FAIL
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "status": self.status,
            "message": self.message,
            "details": self.details,
        }


def canonical_broker_order_tag(raw_tag: Optional[str]) -> str:
    """Return a canonical <= 16-character uppercase alphanumeric Fyers orderTag.

    Preserves short alphanumeric IDs verbatim (e.g. 'LIVETAG101', 'ORDTAGTEST991')
    while encoding exact 20-char OMS IDs ('LIVE-<16hex>', 'PAPER-<16hex>')
    deterministically as 'L' + <15hex> / 'P' + <15hex> (16 chars), and hashing any
    longer child IDs (e.g. 'LIVE-<16hex>-C1') without truncation collisions.
    """
    raw_str = str(raw_tag or "").strip().upper()
    if not raw_str:
        return ""
    alnum = "".join(ch for ch in raw_str if ch.isalnum())
    if not alnum:
        return ""
    if len(alnum) <= 16:
        return alnum
    if alnum.startswith("LIVE") and len(alnum) == 20:
        suffix = alnum[4:]
        if re.fullmatch(r"[0-9A-F]{16}", suffix):
            return f"L{suffix[:15]}"
    if alnum.startswith("PAPER") and len(alnum) == 21:
        suffix = alnum[5:]
        if re.fullmatch(r"[0-9A-F]{16}", suffix):
            return f"P{suffix[:15]}"
    prefix = "L" if alnum.startswith("LIVE") else ("P" if alnum.startswith("PAPER") else "T")
    digest = hashlib.sha1(alnum.encode("utf-8")).hexdigest()[:15].upper()
    return f"{prefix}{digest}"


def validate_algo_app_id(
    app_id: Optional[str],
    trading_mode: str = "EXECUTE",
) -> ComplianceCheckResult:
    """Validate Fyers App ID against SEBI Algo (-200) vs Research/Shadow (-100) rules."""
    clean_id = str(app_id or os.environ.get("FYERS_APP_ID") or "").strip()
    mode_u = str(trading_mode or "SIMULATE").strip().upper()
    is_live = mode_u in ("EXECUTE", "LIVE")

    if not clean_id:
        return ComplianceCheckResult(
            name="SEBI Registered Algo App ID",
            passed=not is_live,
            status="FAIL" if is_live else "WARN",
            message=(
                "FYERS_APP_ID is unset. LIVE execution requires a SEBI-registered "
                "'-200' Algo App ID; SHADOW/DATA_ONLY modes permit '-100'."
            ),
            details={"configured": False, "is_live": is_live},
        )

    if clean_id.endswith(_ALGO_SUFFIX_LIVE):
        return ComplianceCheckResult(
            name="SEBI Registered Algo App ID",
            passed=True,
            status="PASS",
            message=f"Verified SEBI-registered Fyers Algo App ID (*{_ALGO_SUFFIX_LIVE}).",
            details={"suffix": _ALGO_SUFFIX_LIVE, "is_algo_registered": True},
        )

    suffix = f"-{clean_id.split('-')[-1]}" if "-" in clean_id else "<no-suffix>"
    if is_live:
        return ComplianceCheckResult(
            name="SEBI Registered Algo App ID",
            passed=False,
            status="FAIL",
            message=(
                f"Blocked LIVE arming: Fyers App ID uses '{suffix}', which is restricted to "
                f"SHADOW/DATA_ONLY modes. SEBI Algo Framework requires a '*{_ALGO_SUFFIX_LIVE}' App ID."
            ),
            details={"suffix": suffix, "is_algo_registered": False},
        )

    return ComplianceCheckResult(
        name="SEBI Registered Algo App ID",
        passed=True,
        status="WARN",
        message=(
            f"Running non-LIVE mode with '{suffix}' App ID (SHADOW/DATA_ONLY permitted; "
            f"switch to '*{_ALGO_SUFFIX_LIVE}' before arming LIVE)."
        ),
        details={"suffix": suffix, "is_algo_registered": False},
    )


def _fetch_public_ipv4(timeout: float = 3.0) -> str:
    """Fetch public IPv4 egress address from deterministic plain-text IP endpoints."""
    import httpx

    last_err: Exception | None = None
    for url in DEFAULT_STATIC_IP_ENDPOINTS:
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.get(url)
                resp.raise_for_status()
                cand = resp.text.strip()
                addr = ipaddress.ip_address(cand)
                if isinstance(addr, ipaddress.IPv4Address):
                    return str(addr)
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Could not determine public IPv4 egress address: {last_err}")


def verify_egress_static_ip(
    configured_ip: Optional[str] = None,
    *,
    fetcher: Optional[Callable[[], str]] = None,
    timeout: float = 3.0,
    trading_mode: str = "EXECUTE",
) -> ComplianceCheckResult:
    """Compare live egress public IPv4 against whitelisted FYERS_STATIC_IP.

    Blocks LIVE arming on mismatch or missing configuration while explicitly
    permitting SHADOW / DATA_ONLY / PAPER operation.
    """
    expected = str(
        configured_ip if configured_ip is not None else os.environ.get("FYERS_STATIC_IP", "")
    ).strip()
    mode_u = str(trading_mode or "SIMULATE").strip().upper()
    is_live = mode_u in ("EXECUTE", "LIVE")

    if not expected:
        return ComplianceCheckResult(
            name="SEBI Whitelisted Static IP",
            passed=not is_live,
            status="FAIL" if is_live else "WARN",
            message=(
                "FYERS_STATIC_IP is unset. LIVE arming blocked; SHADOW / DATA_ONLY mode allowed "
                "(local dev workstation detected or unconfigured VM)."
            ),
            details={
                "configured_ip": None,
                "egress_ip": None,
                "environment": "LOCAL_OR_UNCONFIGURED",
            },
        )

    try:
        expected_addr = ipaddress.ip_address(expected)
        if not isinstance(expected_addr, ipaddress.IPv4Address):
            raise ValueError(f"Expected IPv4 address, got {expected!r}")
    except ValueError as exc:
        return ComplianceCheckResult(
            name="SEBI Whitelisted Static IP",
            passed=False,
            status="FAIL",
            message=f"Invalid FYERS_STATIC_IP configuration '{expected}': {exc}",
            details={"configured_ip": expected, "error": str(exc)},
        )

    try:
        live_ip = (
            fetcher() if fetcher is not None else _fetch_public_ipv4(timeout=timeout)
        ).strip()
        live_addr = ipaddress.ip_address(live_ip)
        if not isinstance(live_addr, ipaddress.IPv4Address):
            raise ValueError(f"Egress IP {live_ip!r} is not IPv4")
    except Exception as exc:
        return ComplianceCheckResult(
            name="SEBI Whitelisted Static IP",
            passed=not is_live,
            status="FAIL" if is_live else "WARN",
            message=(
                f"Static IP check could not verify public IPv4 egress against {expected}: {exc}. "
                f"LIVE arming blocked; SHADOW / DATA_ONLY permitted."
            ),
            details={"configured_ip": str(expected_addr), "egress_ip": None, "error": str(exc)},
        )

    if str(live_addr) != str(expected_addr):
        return ComplianceCheckResult(
            name="SEBI Whitelisted Static IP",
            passed=not is_live,
            status="FAIL" if is_live else "WARN",
            message=(
                f"Egress IP {live_addr} != whitelisted Static IP {expected_addr} "
                "(running from local Windows/non-whitelisted host instead of Static IP VM). "
                "LIVE execution blocked; SHADOW / DATA_ONLY allowed."
            ),
            details={
                "configured_ip": str(expected_addr),
                "egress_ip": str(live_addr),
                "environment": "LOCAL_DEV_WORKSTATION",
            },
        )

    return ComplianceCheckResult(
        name="SEBI Whitelisted Static IP",
        passed=True,
        status="PASS",
        message=f"Verified public IPv4 egress matches whitelisted FYERS_STATIC_IP ({live_addr}).",
        details={
            "configured_ip": str(expected_addr),
            "egress_ip": str(live_addr),
            "environment": "WHITELISTED_STATIC_IP_VM",
        },
    )


def check_daily_2fa_session_readiness(
    broker: Any = None,
    *,
    now_ist: Optional[datetime] = None,
) -> ComplianceCheckResult:
    """Verify Fyers daily 2FA token lifecycle awareness (tokens expire ~06:30 IST)."""
    ref_now = now_ist or datetime.now(IST)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=IST)

    if broker is None:
        return ComplianceCheckResult(
            name="Daily 2FA Session Readiness",
            passed=False,
            status="WARN",
            message="No Fyers broker session loaded; morning 2FA authentication required before live open.",
            details={"authenticated": False, "as_of_ist": ref_now.isoformat()},
        )

    token = getattr(broker, "_access_token", None) or ""
    token_ts = float(getattr(broker, "_token_ts", 0.0) or 0.0)
    if not token:
        return ComplianceCheckResult(
            name="Daily 2FA Session Readiness",
            passed=False,
            status="WARN",
            message="Fyers access token missing; complete daily 2FA login (08:30–09:00 IST pre-market).",
            details={"authenticated": False, "as_of_ist": ref_now.isoformat()},
        )

    reset_boundary = datetime.combine(ref_now.date(), _FYERS_DAILY_TOKEN_RESET_IST, tzinfo=IST)
    if token_ts > 0:
        issued_dt = datetime.fromtimestamp(token_ts, tz=IST)
        if ref_now >= reset_boundary and issued_dt < reset_boundary:
            return ComplianceCheckResult(
                name="Daily 2FA Session Readiness",
                passed=False,
                status="FAIL",
                message=(
                    f"Fyers session token issued at {issued_dt.strftime('%Y-%m-%d %H:%M IST')} "
                    "precedes today's 06:30 IST SEBI daily reset. Re-authenticate via daily 2FA."
                ),
                details={
                    "authenticated": False,
                    "expired_at_0630_ist": True,
                    "issued_at_ist": issued_dt.isoformat(),
                },
            )

    return ComplianceCheckResult(
        name="Daily 2FA Session Readiness",
        passed=True,
        status="PASS",
        message="Active Fyers daily 2FA session verified for current trading session.",
        details={"authenticated": True, "as_of_ist": ref_now.isoformat()},
    )


def enforce_offline_order_false(payload: dict[str, Any]) -> dict[str, Any]:
    """Strict SEBI retail algo sanitizer enforcing offlineOrder=False (no AMO)."""
    if not isinstance(payload, dict):
        raise ValueError("Order payload must be a dict.")
    if payload.get("offlineOrder") is True:
        raise ValueError(
            "SEBI compliance violation: offlineOrder=True (AMO) is prohibited on algo API orders."
        )
    sanitized = dict(payload)
    sanitized["offlineOrder"] = False
    if "qty" in sanitized and int(sanitized["qty"] or 0) <= 0:
        raise ValueError(f"Order payload qty must be positive, got {sanitized.get('qty')!r}")
    if "orderTag" in sanitized and sanitized["orderTag"] is not None:
        sanitized["orderTag"] = canonical_broker_order_tag(str(sanitized["orderTag"]))
    return sanitized


def run_sebi_live_preflight(
    *,
    trading_mode: Optional[str] = None,
    app_id: Optional[str] = None,
    configured_static_ip: Optional[str] = None,
    ip_fetcher: Optional[Callable[[], str]] = None,
    broker: Any = None,
    now_ist: Optional[datetime] = None,
) -> list[ComplianceCheckResult]:
    """Run all SEBI Retail Algo compliance checks and return structured diagnostics."""
    eff_mode = str(trading_mode or os.environ.get("TRADING_MODE") or "PAPER").strip().upper()
    return [
        validate_algo_app_id(app_id, trading_mode=eff_mode),
        verify_egress_static_ip(
            configured_static_ip,
            fetcher=ip_fetcher,
            trading_mode=eff_mode,
        ),
        check_daily_2fa_session_readiness(broker=broker, now_ist=now_ist),
    ]


def assert_sebi_live_arming_compliant(
    *,
    app_id: Optional[str] = None,
    configured_static_ip: Optional[str] = None,
    ip_fetcher: Optional[Callable[[], str]] = None,
    broker: Any = None,
) -> None:
    """Fail-closed guard blocking LIVE arming unless `-200` App ID & Static IP pass."""
    app_chk = validate_algo_app_id(app_id, trading_mode="EXECUTE")
    if not app_chk.passed:
        raise PermissionError(app_chk.message)

    ip_chk = verify_egress_static_ip(
        configured_static_ip,
        fetcher=ip_fetcher,
        trading_mode="EXECUTE",
    )
    if not ip_chk.passed:
        raise PermissionError(ip_chk.message)

    if broker is not None:
        tok_chk = check_daily_2fa_session_readiness(broker=broker)
        if not tok_chk.passed:
            raise PermissionError(tok_chk.message)
