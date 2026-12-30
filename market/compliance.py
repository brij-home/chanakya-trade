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
from market.single_flight_cache import BoundedTTLCache

_PUBLIC_IP_TTL_SEC: float = 60.0
_public_ip_ttl_cache: BoundedTTLCache[Optional[str], str] = BoundedTTLCache(
    ttl_seconds=_PUBLIC_IP_TTL_SEC,
    max_size=16,
    name="compliance_public_ip",
)
_PUBLIC_IP_CACHE_LOCK = _public_ip_ttl_cache.lock
_PUBLIC_IP_CACHE = _public_ip_ttl_cache._store

# SEBI Retail Algo Framework (eff. 1 Apr 2026): DIY retail algo OPS ceiling per segment.
DEFAULT_SEBI_OPS_CAP_PER_SEGMENT: int = 10


class SegmentOpsRateLimiter:
    """Thread-safe 1-second sliding-window OPS limiter keyed by (account, exchange, segment)."""

    def __init__(self, max_ops_per_sec: int = DEFAULT_SEBI_OPS_CAP_PER_SEGMENT) -> None:
        from collections import deque
        import threading

        self.max_ops_per_sec = max(1, int(max_ops_per_sec))
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str, str], deque[float]] = {}

    def try_acquire(
        self,
        *,
        exchange: str,
        segment: str,
        account_id: Optional[str] = None,
        now_mono: Optional[float] = None,
    ) -> tuple[bool, int, float]:
        """Attempt to reserve 1 OPS slot; returns (allowed, current_count, retry_after_sec)."""
        from collections import deque
        import time as _t

        now = float(_t.monotonic() if now_mono is None else now_mono)
        key = (
            str(account_id or "DEFAULT").upper().strip(),
            str(exchange or "NSE").upper().strip(),
            str(segment or "FNO").upper().strip(),
        )
        cutoff = now - 1.0
        with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.max_ops_per_sec:
                retry_after = max(0.0, 1.0 - (now - dq[0]))
                return False, len(dq), round(retry_after, 3)
            dq.append(now)
            return True, len(dq), 0.0

    def reset_all(self) -> None:
        with self._lock:
            self._buckets.clear()


_SEGMENT_OPS_LIMITER = SegmentOpsRateLimiter()


def get_segment_ops_limiter() -> SegmentOpsRateLimiter:
    """Return process-wide SEBI 10 OPS/segment limiter singleton."""
    return _SEGMENT_OPS_LIMITER


def assert_segment_ops_budget(
    *,
    exchange: str,
    segment: str,
    account_id: Optional[str] = None,
    now_mono: Optional[float] = None,
    limiter: Optional[SegmentOpsRateLimiter] = None,
) -> None:
    """Fail-closed guard preventing live OMS from exceeding SEBI's 10 OPS/segment limit."""
    lim = limiter or _SEGMENT_OPS_LIMITER
    allowed, count_in_win, retry_after = lim.try_acquire(
        exchange=exchange,
        segment=segment,
        account_id=account_id,
        now_mono=now_mono,
    )
    if not allowed:
        raise PermissionError(
            f"SEBI 10 OPS/segment ceiling reached ({count_in_win}/{lim.max_ops_per_sec} "
            f"in last 1.0s for {exchange}:{segment}, acct={account_id or 'DEFAULT'}). "
            f"Retry after {retry_after:.3f}s; order remains CONFIRMED."
        )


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


def _fetch_public_ipv4(timeout: float = 3.0, *, proxy_url: Optional[str] = None) -> str:
    """Fetch public IPv4 egress address via exact order transport (split-tunnel proxy or direct)."""
    import httpx

    eff_proxy = (
        proxy_url if proxy_url is not None else os.environ.get("FYERS_ORDER_PROXY_URL", "")
    ).strip() or None
    is_test = "PYTEST_CURRENT_TEST" in os.environ
    if not is_test:
        cached_ip = _public_ip_ttl_cache.get(eff_proxy)
        if cached_ip is not None:
            return cached_ip
    client_kwargs: dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
    if eff_proxy:
        # Enforce explicit proxy routing without ambient env fallback to verify split-tunnel egress.
        client_kwargs["proxy"] = eff_proxy
        client_kwargs["trust_env"] = False

    last_err: Exception | None = None
    for url in DEFAULT_STATIC_IP_ENDPOINTS:
        try:
            with httpx.Client(**client_kwargs) as client:
                resp = client.get(url)
                resp.raise_for_status()
                cand = resp.text.strip()
                addr = ipaddress.ip_address(cand)
                if isinstance(addr, ipaddress.IPv4Address):
                    ip_str = str(addr)
                    if not is_test:
                        _public_ip_ttl_cache.set(eff_proxy, ip_str)
                    return ip_str
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Could not determine public IPv4 egress address: {last_err}")


def verify_egress_static_ip(
    configured_ip: Optional[str] = None,
    *,
    backup_ip: Optional[str] = None,
    proxy_url: Optional[str] = None,
    fetcher: Optional[Callable[[], str]] = None,
    timeout: float = 3.0,
    trading_mode: str = "EXECUTE",
) -> ComplianceCheckResult:
    """Compare live egress public IPv4 (via order proxy when set) against whitelisted primary/backup Static IP."""
    expected = str(
        configured_ip if configured_ip is not None else os.environ.get("FYERS_STATIC_IP", "")
    ).strip()
    expected_backup = str(
        backup_ip if backup_ip is not None else os.environ.get("FYERS_BACKUP_STATIC_IP", "")
    ).strip()
    eff_proxy = str(
        proxy_url if proxy_url is not None else os.environ.get("FYERS_ORDER_PROXY_URL", "")
    ).strip()
    transport_label = "SPLIT_TUNNEL_PROXY" if eff_proxy else "DIRECT"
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
                "backup_ip": expected_backup or None,
                "egress_ip": None,
                "order_proxy_configured": bool(eff_proxy),
                "egress_transport": transport_label,
                "environment": "LOCAL_OR_UNCONFIGURED",
            },
        )

    allowed_ips: list[str] = []
    try:
        expected_addr = ipaddress.ip_address(expected)
        if not isinstance(expected_addr, ipaddress.IPv4Address):
            raise ValueError(f"Expected IPv4 address, got {expected!r}")
        allowed_ips.append(str(expected_addr))
        backup_addr: Optional[ipaddress.IPv4Address] = None
        if expected_backup:
            b_addr = ipaddress.ip_address(expected_backup)
            if not isinstance(b_addr, ipaddress.IPv4Address):
                raise ValueError(f"Expected IPv4 backup address, got {expected_backup!r}")
            backup_addr = b_addr
            allowed_ips.append(str(backup_addr))
    except ValueError as exc:
        return ComplianceCheckResult(
            name="SEBI Whitelisted Static IP",
            passed=False,
            status="FAIL",
            message=f"Invalid FYERS_STATIC_IP / FYERS_BACKUP_STATIC_IP configuration: {exc}",
            details={
                "configured_ip": expected,
                "backup_ip": expected_backup or None,
                "error": str(exc),
            },
        )

    try:
        live_ip = (
            fetcher()
            if fetcher is not None
            else _fetch_public_ipv4(timeout=timeout, proxy_url=eff_proxy or None)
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
                f"Static IP check could not verify public IPv4 egress via {transport_label} "
                f"against {allowed_ips}: {exc}. LIVE arming blocked; SHADOW / DATA_ONLY permitted."
            ),
            details={
                "configured_ip": str(expected_addr),
                "backup_ip": str(backup_addr) if backup_addr else None,
                "egress_ip": None,
                "order_proxy_configured": bool(eff_proxy),
                "egress_transport": transport_label,
                "error": str(exc),
            },
        )

    live_str = str(live_addr)
    if live_str not in allowed_ips:
        return ComplianceCheckResult(
            name="SEBI Whitelisted Static IP",
            passed=not is_live,
            status="FAIL" if is_live else "WARN",
            message=(
                f"Egress IP {live_addr} ({transport_label}) != whitelisted Static IPs {allowed_ips}. "
                "LIVE execution blocked; SHADOW / DATA_ONLY allowed."
            ),
            details={
                "configured_ip": str(expected_addr),
                "backup_ip": str(backup_addr) if backup_addr else None,
                "egress_ip": live_str,
                "order_proxy_configured": bool(eff_proxy),
                "egress_transport": transport_label,
                "environment": "LOCAL_DEV_WORKSTATION",
            },
        )

    matched_role = "PRIMARY" if live_str == str(expected_addr) else "BACKUP"
    return ComplianceCheckResult(
        name="SEBI Whitelisted Static IP",
        passed=True,
        status="PASS",
        message=(
            f"Verified public IPv4 egress ({live_addr}, {matched_role} via {transport_label}) "
            "matches SEBI whitelisted Static IP."
        ),
        details={
            "configured_ip": str(expected_addr),
            "backup_ip": str(backup_addr) if backup_addr else None,
            "egress_ip": live_str,
            "matched_ip_role": matched_role,
            "order_proxy_configured": bool(eff_proxy),
            "egress_transport": transport_label,
            "environment": "WHITELISTED_STATIC_IP_PROXY"
            if eff_proxy
            else "WHITELISTED_STATIC_IP_VM",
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
