"""
market/fyers_circuit_breaker.py
───────────────────────────────
Fyers API Circuit Breaker with Automated Trip Mitigation.

State Transitions:
  - CLOSED   : Normal operation. Requests pass through.
  - OPEN     : Rate limit 429 or 3 consecutive network failures tripped.
               Blocks outgoing Fyers calls, returns DEGRADED status with last-known values.
               Dispatches SSE event and Telegram operational notification.
  - HALF_OPEN: Cooldown period expired (60s). Permits single probe request.
               On success -> resets to CLOSED.
               On failure -> returns to OPEN with new cooldown.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta
from enum import Enum
from typing import Any, Optional

from config.constants import IST_ZONE as IST

logger = logging.getLogger(__name__)


def _seconds_until_midnight_ist() -> float:
    """Calculate remaining seconds until midnight in Indian Standard Time (IST)."""
    now_ist = datetime.now(IST)
    tomorrow_ist = (now_ist + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(60.0, (tomorrow_ist - now_ist).total_seconds())


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitPlane(str, Enum):
    """Independent Fyers endpoint failure domains so Data errors never block Execution."""

    GLOBAL = "GLOBAL"
    EXECUTION = "EXECUTION"
    DATA_QUOTES = "DATA_QUOTES"
    DATA_CHAIN = "DATA_CHAIN"
    DATA_HISTORICAL = "DATA_HISTORICAL"
    SCREENERS = "SCREENERS"


_DATA_PLANES = frozenset(
    {
        CircuitPlane.DATA_QUOTES,
        CircuitPlane.DATA_CHAIN,
        CircuitPlane.DATA_HISTORICAL,
        CircuitPlane.SCREENERS,
    }
)


def _coerce_plane(plane: Optional[CircuitPlane | str]) -> Optional[CircuitPlane]:
    if plane is None:
        return None
    if isinstance(plane, CircuitPlane):
        return plane
    norm = str(plane).strip().upper()
    if not norm:
        return None
    try:
        return CircuitPlane(norm)
    except ValueError:
        return None


def _new_plane_record(cooldown_sec: float) -> dict[str, Any]:
    return {
        "state": CircuitState.CLOSED,
        "daily_quota_exhausted": False,
        "active_cooldown_sec": cooldown_sec,
        "failure_timestamps": [],
        "micro_burst_timestamps": [],
        "tripped_at": 0.0,
        "trip_reason": "",
        "probe_owner_tid": None,
        "probe_started_at": 0.0,
    }


class FyersCircuitBreaker:
    """
    Thread-safe circuit breaker protecting Fyers API against multi-strike lockouts.
    Supports independent failure planes (EXECUTION, DATA_QUOTES, DATA_CHAIN,
    DATA_HISTORICAL, SCREENERS) plus shared AUTH/GLOBAL protection.
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        failure_window_sec: float = 30.0,
        cooldown_sec: float = 60.0,
    ) -> None:
        self._failure_threshold = failure_threshold
        self._failure_window_sec = failure_window_sec
        self._cooldown_sec = cooldown_sec
        self._active_cooldown_sec = cooldown_sec

        self._lock = threading.Lock()
        self._state = CircuitState.CLOSED
        self._daily_quota_exhausted = False
        self._failure_timestamps: list[float] = []
        self._tripped_at: float = 0.0
        self._trip_reason: str = ""
        self._global_probe_owner_tid: Optional[int] = None
        self._global_probe_started_at: float = 0.0
        self._probe_lease_sec: float = 15.0
        self._last_tg_alert_at: float = 0.0
        self._planes: dict[CircuitPlane, dict[str, Any]] = {
            p: _new_plane_record(cooldown_sec) for p in CircuitPlane if p != CircuitPlane.GLOBAL
        }

    @property
    def state(self) -> CircuitState:
        with self._lock:
            self._evaluate_state_locked()
            return self._state

    def _evaluate_plane_locked(self, rec: dict[str, Any], now: float, label: str = "") -> None:
        if rec["state"] == CircuitState.OPEN:
            if now - rec["tripped_at"] >= rec["active_cooldown_sec"]:
                rec["state"] = CircuitState.HALF_OPEN
                rec["probe_owner_tid"] = None
                rec["probe_started_at"] = 0.0
                if label:
                    logger.info(
                        "[CircuitBreaker:%s] Cooldown elapsed; transitioning OPEN -> HALF_OPEN",
                        label,
                    )

    def _evaluate_state_locked(self) -> None:
        now = time.time()
        if self._state == CircuitState.OPEN:
            if now - self._tripped_at >= self._active_cooldown_sec:
                self._state = CircuitState.HALF_OPEN
                self._global_probe_owner_tid = None
                self._global_probe_started_at = 0.0
                logger.info("[CircuitBreaker] Cooldown elapsed; transitioning OPEN -> HALF_OPEN")
        for p, rec in self._planes.items():
            self._evaluate_plane_locked(rec, now, label=p.value)

    def _is_plane_blocking_locked(
        self, rec: dict[str, Any], now: float, tid: int, consume_probe: bool
    ) -> bool:
        if rec["state"] == CircuitState.OPEN:
            return True
        if rec["state"] == CircuitState.HALF_OPEN and consume_probe:
            owner = rec.get("probe_owner_tid")
            started = float(rec.get("probe_started_at", 0.0) or 0.0)
            if owner is None or (now - started) >= self._probe_lease_sec:
                rec["probe_owner_tid"] = tid
                rec["probe_started_at"] = now
                return False
            if owner == tid:
                return False
            return True
        return False

    def is_tripped(
        self,
        plane: Optional[CircuitPlane | str] = None,
        *,
        consume_probe: bool = True,
    ) -> bool:
        """
        Return True if GLOBAL circuit or requested failure plane is blocking requests.

        When transitioning into HALF_OPEN, only one in-flight probe thread (per plane/global)
        is admitted at a time within `_probe_lease_sec`; concurrent sibling callers see True
        so cooldown expiry cannot trigger a thundering-herd probe storm. Same-thread re-entry
        (e.g. wrapper -> adapter checks) remains allowed.
        """
        target = _coerce_plane(plane)
        tid = threading.get_ident()
        now = time.time()
        with self._lock:
            self._evaluate_state_locked()
            if self._state == CircuitState.OPEN:
                return True
            if self._state == CircuitState.HALF_OPEN and consume_probe:
                if (
                    self._global_probe_owner_tid is None
                    or (now - self._global_probe_started_at) >= self._probe_lease_sec
                ):
                    self._global_probe_owner_tid = tid
                    self._global_probe_started_at = now
                elif self._global_probe_owner_tid != tid:
                    return True
            if target is None:
                return any(
                    self._is_plane_blocking_locked(rec, now, tid, consume_probe)
                    for rec in self._planes.values()
                )
            if target != CircuitPlane.GLOBAL:
                return self._is_plane_blocking_locked(self._planes[target], now, tid, consume_probe)
            return False

    def release_probe(self, plane: Optional[CircuitPlane | str] = None) -> None:
        """Release an acquired HALF_OPEN probe slot if caller aborted before sending a request."""
        target = _coerce_plane(plane)
        tid = threading.get_ident()
        with self._lock:
            if self._global_probe_owner_tid == tid:
                self._global_probe_owner_tid = None
                self._global_probe_started_at = 0.0
            if target is not None and target != CircuitPlane.GLOBAL:
                rec = self._planes[target]
                if rec.get("probe_owner_tid") == tid:
                    rec["probe_owner_tid"] = None
                    rec["probe_started_at"] = 0.0
            else:
                for rec in self._planes.values():
                    if rec.get("probe_owner_tid") == tid:
                        rec["probe_owner_tid"] = None
                        rec["probe_started_at"] = 0.0

    def record_success(self, plane: Optional[CircuitPlane | str] = None) -> None:
        """Record successful Fyers call. Clears failures and resets HALF_OPEN -> CLOSED."""
        target = _coerce_plane(plane)
        recovered_global = False
        with self._lock:
            if target is not None and target != CircuitPlane.GLOBAL:
                rec = self._planes[target]
                if rec["state"] == CircuitState.HALF_OPEN:
                    logger.info(
                        "[CircuitBreaker:%s] Probe succeeded; resetting HALF_OPEN -> CLOSED",
                        target.value,
                    )
                rec["state"] = CircuitState.CLOSED
                rec["active_cooldown_sec"] = self._cooldown_sec
                rec["failure_timestamps"].clear()
                rec.setdefault("micro_burst_timestamps", []).clear()
                rec["probe_owner_tid"] = None
                rec["probe_started_at"] = 0.0
                if self._state == CircuitState.HALF_OPEN:
                    self._state = CircuitState.CLOSED
                    self._active_cooldown_sec = self._cooldown_sec
                    self._failure_timestamps.clear()
                    self._global_probe_owner_tid = None
                    self._global_probe_started_at = 0.0
                    if hasattr(self, "_global_failure_timestamps"):
                        self._global_failure_timestamps.clear()
                    recovered_global = True
            else:
                if self._state == CircuitState.HALF_OPEN:
                    logger.info("[CircuitBreaker] Probe succeeded; resetting HALF_OPEN -> CLOSED")
                    recovered_global = True
                self._state = CircuitState.CLOSED
                self._active_cooldown_sec = self._cooldown_sec
                self._failure_timestamps.clear()
                self._global_probe_owner_tid = None
                self._global_probe_started_at = 0.0
                if hasattr(self, "_global_failure_timestamps"):
                    self._global_failure_timestamps.clear()
                for rec in self._planes.values():
                    if not rec["daily_quota_exhausted"] and rec["state"] != CircuitState.CLOSED:
                        rec["state"] = CircuitState.CLOSED
                        rec["active_cooldown_sec"] = self._cooldown_sec
                        rec["failure_timestamps"].clear()
                        rec.setdefault("micro_burst_timestamps", []).clear()
                        rec["probe_owner_tid"] = None
                        rec["probe_started_at"] = 0.0
        if recovered_global:
            self._notify_recovery()

    def record_auth_success(self) -> None:
        """Called when Fyers re-authentication succeeds. Immediately closes circuit breaker if open due to token expiry."""
        cleared = False
        with self._lock:
            if self._state != CircuitState.CLOSED and not self._daily_quota_exhausted:
                logger.info(
                    "[CircuitBreaker] Fresh token authenticated; clearing trip and resetting to CLOSED"
                )
                self._state = CircuitState.CLOSED
                self._active_cooldown_sec = self._cooldown_sec
                self._failure_timestamps.clear()
                if hasattr(self, "_global_failure_timestamps"):
                    self._global_failure_timestamps.clear()
                self._tripped_at = 0.0
                self._trip_reason = ""
                self._global_probe_owner_tid = None
                self._global_probe_started_at = 0.0
                cleared = True
            for rec in self._planes.values():
                if rec["state"] != CircuitState.CLOSED and not rec["daily_quota_exhausted"]:
                    rec["state"] = CircuitState.CLOSED
                    rec["active_cooldown_sec"] = self._cooldown_sec
                    rec["failure_timestamps"].clear()
                    rec.setdefault("micro_burst_timestamps", []).clear()
                    rec["tripped_at"] = 0.0
                    rec["trip_reason"] = ""
                    rec["probe_owner_tid"] = None
                    rec["probe_started_at"] = 0.0
        if cleared:
            self._notify_recovery()

    @staticmethod
    def _classify_failure(
        status_code: int, error_message: str, is_429: bool
    ) -> tuple[bool, bool, bool]:
        """Classify failure strictly to avoid false trips on validation text containing 'limit'."""
        err_lower = (error_message or "").lower()
        is_daily_limit = any(
            marker in err_lower
            for marker in (
                "standard plan limit",
                "prime plan limit",
                "5,000 requests",
                "5000 requests",
                "500,000 requests",
                "500000 requests",
                "requests/day",
                "reqs/day",
                "daily quota",
                "daily limit exceeded",
                "per day limit",
                "per-day limit",
                "blocked for the rest of the day",
                "exceeded more than 3 times",
            )
        )
        has_explicit_auth_msg = any(
            marker in err_lower
            for marker in (
                "token is invalid",
                "token expired",
                "invalid token",
                "invalid or expired",
                "could not authenticate",
                "authentication failed",
            )
        )
        # Never treat a generic Cloudflare/transport "Bad request" 403 as session expiry
        is_token_expired = (
            status_code in (-8, -14, -15, -16, -17, 401)
            or (status_code == 403 and err_lower.strip() != "bad request")
            or has_explicit_auth_msg
        )
        # Strict rate-limit detection: include Fyers Error Code -429 / HTTP 429 / -360
        is_rate_limit = (
            is_429
            or status_code in (429, -429, -360, 360)
            or str(status_code) in ("429", "-429", "-360")
            or "-429" in err_lower
            or "-360" in err_lower
            or any(
                marker in err_lower
                for marker in (
                    "rate limit",
                    "rate limited",
                    "too many requests",
                    "request limit exceeded",
                    "api request limit",
                    "api limit exceeded",
                    "plan limit",
                    "requests/min",
                    "req/min",
                    "req/sec",
                    "requests/day",
                    "throttl",
                )
            )
        )
        return is_daily_limit, is_token_expired, is_rate_limit

    def record_failure(
        self,
        status_code: int = 0,
        error_message: str = "",
        is_429: bool = False,
        retry_after_sec: Optional[float] = None,
        plane: Optional[CircuitPlane | str] = None,
        micro_burst: bool = False,
        count_rate_gate_strike: bool = True,
    ) -> None:
        """
        Record failed Fyers call.
        Trips only the affected failure plane on scoped DATA/SCREENER/EXECUTION errors;
        AUTH failures or unqualified calls trip GLOBAL.
        Transient scoped `-360` micro-bursts cool down briefly on the affected plane before
        escalating to full 60s circuit trips or counting daily 429 strikes.
        """
        now = time.time()
        target = _coerce_plane(plane)
        trip_needed = False
        suppress_trip_notify = False
        reason = ""
        rate_gate_ref = None
        plan_name = "PRIME"
        max_day = 0
        try:
            from market.fyers_rate_gate import get_fyers_rate_gate

            rate_gate_ref = get_fyers_rate_gate()
            plan_name = str(rate_gate_ref.plan)
            max_day = int(rate_gate_ref._max_per_day)
        except Exception as e_suppressed:
            logger.debug(f"[market.fyers_circuit_breaker] Rate gate pre-read note: {e_suppressed}")

        gate_action: Optional[tuple[str, dict[str, Any]]] = None

        with self._lock:
            is_daily_limit, is_token_expired, is_rate_limit = self._classify_failure(
                status_code, error_message, is_429
            )

            # Shared rate/cooldown computation
            bounded_retry = (
                max(1.0, min(float(retry_after_sec), 1200.0))
                if retry_after_sec is not None and float(retry_after_sec) > 0
                else 0.0
            )

            # Determine scope: AUTH or unqualified plane trips GLOBAL; scoped non-auth failures trip only that plane
            scope_is_global = is_token_expired or target is None or target == CircuitPlane.GLOBAL

            did_transition = False
            if is_daily_limit:
                trip_needed = True
                midnight_sec = _seconds_until_midnight_ist()
                if rate_gate_ref is not None:
                    reason = f"Fyers REST Daily Quota Limit Exceeded ({max_day:,} req/day {plan_name} Plan): {error_message}"
                    exh_bucket = "TX" if target == CircuitPlane.EXECUTION else "DATA"
                    gate_action = ("exhaustion", {"bucket": exh_bucket})
                else:
                    reason = f"Fyers REST Daily Quota Limit Exceeded: {error_message}"

                if target in _DATA_PLANES:
                    # Data daily exhaustion trips all DATA planes while leaving EXECUTION unblocked
                    for dp in _DATA_PLANES:
                        rec = self._planes[dp]
                        if rec["state"] != CircuitState.OPEN:
                            did_transition = True
                        rec["state"] = CircuitState.OPEN
                        rec["daily_quota_exhausted"] = True
                        rec["active_cooldown_sec"] = midnight_sec
                        rec["tripped_at"] = now
                        rec["trip_reason"] = reason
                        rec["probe_owner_tid"] = None
                        rec["probe_started_at"] = 0.0
                    self._trip_reason = reason
                else:
                    self._daily_quota_exhausted = True
                    self._active_cooldown_sec = midnight_sec
                    if self._state != CircuitState.OPEN:
                        self._state = CircuitState.OPEN
                        self._tripped_at = now
                        self._trip_reason = reason
                        did_transition = True
                    self._global_probe_owner_tid = None
                    self._global_probe_started_at = 0.0
            elif is_token_expired:
                trip_needed = True
                self._active_cooldown_sec = 300.0  # 5-min suppression until reauth or next probe
                reason = f"Fyers Token Invalid or Expired (code {status_code}): {error_message}"
                if self._state != CircuitState.OPEN:
                    self._state = CircuitState.OPEN
                    self._tripped_at = now
                    self._trip_reason = reason
                    did_transition = True
                self._global_probe_owner_tid = None
                self._global_probe_started_at = 0.0
            elif is_rate_limit:
                trip_needed = True
                is_scoped_micro = bool(
                    micro_burst
                    and not scope_is_global
                    and not is_429
                    and int(status_code or 0) == -360
                )
                if is_scoped_micro:
                    rec = self._planes[target]  # type: ignore[index]
                    mb_list = rec.setdefault("micro_burst_timestamps", [])
                    mb_list = [t for t in mb_list if now - t <= 30.0]
                    mb_list.append(now)
                    rec["micro_burst_timestamps"] = mb_list
                    if len(mb_list) < 2:
                        short_cd = max(3.5, min(bounded_retry or 4.5, 10.0))
                        suppress_trip_notify = True
                        if rate_gate_ref is not None:
                            gate_action = (
                                "rate_limited",
                                {
                                    "cooldown_sec": short_cd,
                                    "count_strike": False,
                                    "bucket": "TX" if target == CircuitPlane.EXECUTION else "DATA",
                                },
                            )
                        reason = (
                            f"Fyers [{target.value}] transient -360 micro-burst "
                            f"({short_cd:.1f}s cooldown): {error_message}"
                        )
                        rec["active_cooldown_sec"] = short_cd
                        if rec["state"] != CircuitState.OPEN:
                            rec["state"] = CircuitState.OPEN
                            rec["tripped_at"] = now
                            rec["trip_reason"] = reason
                        rec["probe_owner_tid"] = None
                        rec["probe_started_at"] = 0.0
                        logger.warning("[CircuitBreaker:%s] %s", target.value, reason)

                if not suppress_trip_notify:
                    cooldown_eff = max(self._cooldown_sec, bounded_retry)
                    err_lower = (error_message or "").lower()
                    is_non_quota_throttle = any(
                        tok in err_lower
                        for tok in ("auth", "login", "totp", "cloudflare", "1015", "/profile")
                    )
                    effective_count_strike = (
                        bool(count_rate_gate_strike) and not is_non_quota_throttle
                    )
                    if rate_gate_ref is not None:
                        if not is_non_quota_throttle:
                            gate_cooldown = (
                                bounded_retry
                                if bounded_retry > 0
                                else (None if self._cooldown_sec >= 60.0 else self._cooldown_sec)
                            )
                            gate_action = (
                                "rate_limited",
                                {
                                    "cooldown_sec": gate_cooldown,
                                    "count_strike": effective_count_strike,
                                    "bucket": "TX" if target == CircuitPlane.EXECUTION else "DATA",
                                    "source_reason": (error_message or "")[:120],
                                },
                            )
                        if (
                            effective_count_strike
                            and plan_name == "PRIME"
                            and target != CircuitPlane.EXECUTION
                        ):
                            try:
                                min_load = int(
                                    rate_gate_ref.get_diagnostics().get("data_requests_last_min", 0)
                                    or 0
                                )
                                if min_load < 60:
                                    logger.warning(
                                        "[CircuitBreaker] Plan mismatch check: FYERS_PLAN=PRIME (500/min) is configured, "
                                        "yet Fyers returned a rate-limit at %d DATA req/min (<60/min). "
                                        "Verify Prime activation on broker portal or set FYERS_PLAN=STANDARD.",
                                        min_load,
                                    )
                            except Exception as exc_pm:
                                logger.debug(
                                    "[CircuitBreaker] Plan mismatch check skipped: %s", exc_pm
                                )
                        limit_desc = (
                            f"10 req/s or 500 req/min ({plan_name} Plan)"
                            if plan_name == "PRIME"
                            else f"5 req/s or 50 req/min ({plan_name} Plan)"
                        )
                    else:
                        limit_desc = "10 req/s or rolling window"
                    if is_non_quota_throttle:
                        reason = f"Fyers Auth/WAF Endpoint Throttled (Zero Quota Strike): {error_message}"
                    else:
                        reason = f"Fyers REST Rate Limit Exceeded ({limit_desc}): {error_message}"

                    if scope_is_global:
                        self._active_cooldown_sec = cooldown_eff
                        if self._state != CircuitState.OPEN:
                            self._state = CircuitState.OPEN
                            self._tripped_at = now
                            self._trip_reason = reason
                            did_transition = True
                        self._global_probe_owner_tid = None
                        self._global_probe_started_at = 0.0
                    else:
                        rec = self._planes[target]  # type: ignore[index]
                        rec["active_cooldown_sec"] = cooldown_eff
                        if rec["state"] != CircuitState.OPEN:
                            rec["state"] = CircuitState.OPEN
                            rec["tripped_at"] = now
                            rec["trip_reason"] = reason
                            did_transition = True
                        rec["probe_owner_tid"] = None
                        rec["probe_started_at"] = 0.0
            else:
                self._failure_timestamps = [
                    t for t in self._failure_timestamps if now - t <= self._failure_window_sec
                ]
                self._failure_timestamps.append(now)
                if scope_is_global:
                    global_failures = getattr(self, "_global_failure_timestamps", None)
                    if not isinstance(global_failures, list):
                        global_failures = []
                    global_failures = [
                        t for t in global_failures if now - t <= self._failure_window_sec
                    ]
                    global_failures.append(now)
                    self._global_failure_timestamps = global_failures
                    if self._state == CircuitState.HALF_OPEN:
                        trip_needed = True
                        reason = f"Fyers probe call failed in HALF_OPEN: {error_message}"
                    elif len(global_failures) >= self._failure_threshold:
                        trip_needed = True
                        reason = (
                            f"{len(global_failures)} consecutive Fyers failures in "
                            f"{self._failure_window_sec}s: {error_message}"
                        )
                    if trip_needed:
                        if self._state != CircuitState.OPEN:
                            self._state = CircuitState.OPEN
                            self._tripped_at = now
                            self._trip_reason = reason
                            did_transition = True
                        self._global_probe_owner_tid = None
                        self._global_probe_started_at = 0.0
                else:
                    rec = self._planes[target]  # type: ignore[index]
                    rec["failure_timestamps"] = [
                        t for t in rec["failure_timestamps"] if now - t <= self._failure_window_sec
                    ]
                    rec["failure_timestamps"].append(now)
                    if rec["state"] == CircuitState.HALF_OPEN:
                        trip_needed = True
                        reason = (
                            f"Fyers [{target.value}] probe failed in HALF_OPEN: {error_message}"  # type: ignore[union-attr]
                        )
                    elif len(rec["failure_timestamps"]) >= self._failure_threshold:
                        trip_needed = True
                        reason = (
                            f"{len(rec['failure_timestamps'])} consecutive Fyers [{target.value}] failures in "  # type: ignore[union-attr]
                            f"{self._failure_window_sec}s: {error_message}"
                        )
                    if trip_needed:
                        if rec["state"] != CircuitState.OPEN:
                            rec["state"] = CircuitState.OPEN
                            rec["tripped_at"] = now
                            rec["trip_reason"] = reason
                            did_transition = True
                        rec["probe_owner_tid"] = None
                        rec["probe_started_at"] = 0.0

            if trip_needed and did_transition and not suppress_trip_notify:
                logger.error(
                    "[CircuitBreaker%s] TRIPPED! Reason: %s",
                    f":{target.value}" if target and target != CircuitPlane.GLOBAL else "",
                    reason,
                )

        if rate_gate_ref is not None and gate_action is not None:
            act_kind, act_kwargs = gate_action
            try:
                if act_kind == "exhaustion":
                    try:
                        rate_gate_ref.record_external_exhaustion(**act_kwargs)
                    except TypeError:
                        rate_gate_ref.record_external_exhaustion()
                elif act_kind == "rate_limited":
                    rate_gate_ref.notify_rate_limited(**act_kwargs)
            except Exception as exc_gate:
                logger.debug(f"[market.fyers_circuit_breaker] Post-lock gate sync note: {exc_gate}")

        if trip_needed and not suppress_trip_notify:
            self._dispatch_trip_notifications(reason)

    def _dispatch_trip_notifications(self, reason: str) -> None:
        """Emit SSE event and dispatch Telegram alert on trip."""
        now_iso = datetime.now(timezone.utc).isoformat()

        # 1. Emit Server-Sent Event (SSE) to UI
        try:
            from web.sse import event_bus

            event_bus.publish_sync(
                "system",
                {
                    "type": "fyers_circuit_breaker_tripped",
                    "service": "FYERS_API",
                    "state": CircuitState.OPEN.value,
                    "daily_quota_exhausted": self._daily_quota_exhausted,
                    "cooldown_seconds": self._active_cooldown_sec,
                    "reason": reason,
                    "timestamp": now_iso,
                },
            )
        except Exception as exc:
            logger.warning(f"[CircuitBreaker] SSE publication failed: {exc}", exc_info=True)

        # 2. Dispatch Telegram alert (debounced)
        now = time.time()
        debounce_window = self._active_cooldown_sec if self._daily_quota_exhausted else 300.0
        if now - self._last_tg_alert_at >= debounce_window:
            self._last_tg_alert_at = now
            try:
                from bot.telegram_bot import dispatch_audited_system_push

                if self._daily_quota_exhausted:
                    quota_desc = self._trip_reason or "Daily REST quota exhausted"
                    tg_msg = (
                        f"🚨 <b>FYERS API DAILY REST QUOTA / SHIELD ACTIVE</b> 🚨\n\n"
                        f"<b>Reason:</b> {quota_desc}\n"
                        f"<b>Failsafe Action:</b> Blocking outbound non-emergency Fyers REST calls until midnight IST. System running in <b>DEGRADED</b> "
                        f"mode using WebSocket streams and cached feeds.\n"
                        f"<b>Time:</b> {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}"
                    )
                else:
                    tg_msg = (
                        f"🚨 <b>FYERS API CIRCUIT BREAKER TRIPPED</b> 🚨\n\n"
                        f"<b>Reason:</b> {reason}\n"
                        f"<b>Failsafe Action:</b> Blocking outbound Fyers calls. System running in <b>DEGRADED</b> "
                        f"mode using last-known cached values for {int(self._active_cooldown_sec)}s to prevent account ban.\n"
                        f"<b>Time:</b> {datetime.now(timezone.utc).strftime('%H:%M:%S UTC')}"
                    )
                dispatch_audited_system_push(
                    tg_msg,
                    channel_source="market.fyers_circuit_breaker",
                    parse_mode="HTML",
                    bypass_dedup=True,
                )
            except Exception as exc:
                logger.warning(
                    f"[CircuitBreaker] Telegram notification failed: {exc}", exc_info=True
                )

    def _notify_recovery(self) -> None:
        """Emit SSE event when circuit breaker recovers."""
        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            from web.sse import event_bus

            event_bus.publish_sync(
                "system",
                {
                    "type": "fyers_circuit_breaker_recovered",
                    "service": "FYERS_API",
                    "state": CircuitState.CLOSED.value,
                    "timestamp": now_iso,
                },
            )
        except Exception as exc:
            logger.warning(f"[CircuitBreaker] SSE recovery broadcast failed: {exc}", exc_info=True)

    def reset(self, plane: Optional[CircuitPlane | str] = None) -> None:
        """Manually reset global or scoped circuit breaker plane to CLOSED state."""
        target = _coerce_plane(plane)
        with self._lock:
            if target is not None and target != CircuitPlane.GLOBAL:
                self._planes[target] = _new_plane_record(self._cooldown_sec)
                logger.info("[CircuitBreaker:%s] Manually reset to CLOSED", target.value)
            else:
                self._state = CircuitState.CLOSED
                self._daily_quota_exhausted = False
                self._active_cooldown_sec = self._cooldown_sec
                self._failure_timestamps.clear()
                if hasattr(self, "_global_failure_timestamps"):
                    self._global_failure_timestamps.clear()
                self._tripped_at = 0.0
                self._trip_reason = ""
                self._global_probe_owner_tid = None
                self._global_probe_started_at = 0.0
                for p in list(self._planes):
                    self._planes[p] = _new_plane_record(self._cooldown_sec)
                logger.info("[CircuitBreaker] Manually reset to CLOSED")
        self._notify_recovery()

    def probe(self, plane: Optional[CircuitPlane | str] = None) -> None:
        """Manually advance global or open planes to HALF_OPEN state to permit probing."""
        target = _coerce_plane(plane)
        with self._lock:
            if target is not None and target != CircuitPlane.GLOBAL:
                rec = self._planes[target]
                rec["state"] = CircuitState.HALF_OPEN
                rec["tripped_at"] = 0.0
                rec["probe_owner_tid"] = None
                rec["probe_started_at"] = 0.0
                logger.info(
                    "[CircuitBreaker:%s] Manually advanced to HALF_OPEN for probing", target.value
                )
            else:
                self._state = CircuitState.HALF_OPEN
                self._tripped_at = 0.0
                self._global_probe_owner_tid = None
                self._global_probe_started_at = 0.0
                for p, rec in self._planes.items():
                    if rec["state"] == CircuitState.OPEN:
                        rec["state"] = CircuitState.HALF_OPEN
                        rec["tripped_at"] = 0.0
                        rec["probe_owner_tid"] = None
                        rec["probe_started_at"] = 0.0
                logger.info("[CircuitBreaker] Manually advanced to HALF_OPEN for probing")

    @property
    def is_daily_quota_exhausted(self) -> bool:
        """Return True if Fyers REST daily quota was exceeded on global or any data plane."""
        with self._lock:
            return bool(
                self._daily_quota_exhausted
                or any(rec["daily_quota_exhausted"] for rec in self._planes.values())
            )

    def get_diagnostics(self) -> dict[str, Any]:
        """Return circuit breaker status and per-plane diagnostics."""
        with self._lock:
            self._evaluate_state_locked()
            now = time.time()
            remaining_cooldown = (
                max(0.0, self._active_cooldown_sec - (now - self._tripped_at))
                if self._state == CircuitState.OPEN
                else 0.0
            )
            planes_diag: dict[str, Any] = {}
            open_planes: list[str] = []
            for p, rec in self._planes.items():
                p_rem = (
                    max(0.0, rec["active_cooldown_sec"] - (now - rec["tripped_at"]))
                    if rec["state"] == CircuitState.OPEN
                    else 0.0
                )
                if rec["state"] == CircuitState.OPEN:
                    open_planes.append(p.value)
                planes_diag[p.value] = {
                    "state": rec["state"].value,
                    "is_tripped": rec["state"] == CircuitState.OPEN,
                    "daily_quota_exhausted": rec["daily_quota_exhausted"],
                    "cooldown_seconds": rec["active_cooldown_sec"],
                    "remaining_cooldown_seconds": round(p_rem, 1),
                    "last_trip_reason": rec["trip_reason"],
                    "recent_failures_count": len(rec["failure_timestamps"]),
                }
            open_plane_cooldowns = [
                float(rec["active_cooldown_sec"])
                for rec in self._planes.values()
                if rec["state"] == CircuitState.OPEN
            ]
            open_plane_remaining = [
                float(planes_diag[p_name]["remaining_cooldown_seconds"]) for p_name in open_planes
            ]
            effective_is_tripped = bool(self._state == CircuitState.OPEN or open_planes)
            if self._state == CircuitState.OPEN or open_planes:
                effective_state = CircuitState.OPEN.value
            elif self._state == CircuitState.HALF_OPEN or any(
                rec["state"] == CircuitState.HALF_OPEN for rec in self._planes.values()
            ):
                effective_state = CircuitState.HALF_OPEN.value
            else:
                effective_state = CircuitState.CLOSED.value
            effective_cooldown = (
                max(
                    [self._active_cooldown_sec if self._state == CircuitState.OPEN else 0.0]
                    + open_plane_cooldowns
                )
                if effective_is_tripped
                else self._active_cooldown_sec
            )
            effective_remaining = max([remaining_cooldown] + open_plane_remaining)
            effective_reason = self._trip_reason or next(
                (
                    rec["trip_reason"]
                    for rec in self._planes.values()
                    if rec["state"] == CircuitState.OPEN and rec["trip_reason"]
                ),
                "",
            )
            effective_failures = max(
                [len(self._failure_timestamps)]
                + [len(rec["failure_timestamps"]) for rec in self._planes.values()]
            )
            return {
                "state": effective_state,
                "is_tripped": effective_is_tripped,
                "daily_quota_exhausted": bool(
                    self._daily_quota_exhausted
                    or any(rec["daily_quota_exhausted"] for rec in self._planes.values())
                ),
                "cooldown_seconds": effective_cooldown,
                "remaining_cooldown_seconds": round(effective_remaining, 1),
                "last_trip_reason": effective_reason,
                "recent_failures_count": effective_failures,
                "open_planes": open_planes,
                "planes": planes_diag,
            }


# Global singleton
fyers_circuit_breaker = FyersCircuitBreaker()


def get_fyers_circuit_breaker() -> FyersCircuitBreaker:
    return fyers_circuit_breaker


def is_fyers_prime_healthy(
    plane: Optional[CircuitPlane | str] = None,
    *,
    cb: Optional[FyersCircuitBreaker] = None,
    obs_registry: Any = None,
    data_broker_key: Optional[str] = None,
) -> bool:
    """Return True when Fyers Prime is active, circuit plane is CLOSED, and error_rate == 0."""
    try:
        key = data_broker_key
        if key is None:
            from brokers.session import get_data_broker_key

            key = get_data_broker_key()
        if str(key or "").lower() != "fyers":
            return False
    except Exception as exc_bk:
        logger.debug("[FyersCB] Broker key check skipped: %s", exc_bk)
        return False
    if os.environ.get("FYERS_PLAN", "PRIME").strip().upper() != "PRIME":
        return False
    eff_cb = cb if cb is not None else fyers_circuit_breaker
    if eff_cb.is_tripped(plane):
        return False
    try:
        reg = obs_registry
        if reg is None:
            from engine.observability import get_registry

            reg = get_registry()

        health_fn = getattr(reg, "get_provider_health", None)
        health_payload = health_fn() if callable(health_fn) else None
        f_rec = (
            (health_payload.get("providers") or {}).get("fyers")
            if isinstance(health_payload, dict)
            else None
        )
        if isinstance(f_rec, dict):
            if int(f_rec.get("error_count", 0) or 0) > 0:
                return False
        else:
            fresh_fn = getattr(reg, "get_provider_freshness", None)
            fresh = fresh_fn("fyers") if callable(fresh_fn) else None
            if fresh is not None and int(getattr(fresh, "error_count", 0) or 0) > 0:
                return False
    except Exception as exc_obs:
        logger.debug("[FyersCB] Observability freshness check skipped: %s", exc_obs)
    return True
