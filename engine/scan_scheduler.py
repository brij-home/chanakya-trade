"""
engine/scan_scheduler.py
────────────────────────
Cohesive Detector Scheduling, Burst-Pacing Retry & Environment Guard Helpers (SSOT).

Extracted from `engine/auto_alert_engine.py` to separate cycle-cadence state,
segment burst cooldown computation, and pacing retry candidate selection from
alert lifecycle / persistence storage.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)


def is_test_runner_env() -> bool:
    """Return True only when executing inside an automated pytest/testing runner."""
    return (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )


def get_rate_pressure_multiplier(detector_name: str = "") -> tuple[float, str]:
    """Return dynamic cadence multiplier and congestion tier from Fyers rate gate & breaker."""
    name_l = str(detector_name or "").lower()
    if any(k in name_l for k in ("guardian", "exit", "sl_monitor", "urgent")):
        return 1.0, "EXEMPT"
    try:
        from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

        cb = get_fyers_circuit_breaker()
        if cb.is_tripped(CircuitPlane.DATA_QUOTES) and cb.is_tripped(CircuitPlane.DATA_HISTORICAL):
            return 3.0, "CIRCUIT_OPEN"
    except Exception as exc_cb:
        logger.debug("[scan_scheduler] Circuit breaker inspection skipped: %s", exc_cb)
    try:
        from market.fyers_rate_gate import get_fyers_rate_gate

        diag = get_fyers_rate_gate().get_diagnostics()
        tier = str(diag.get("congestion_tier", "GREEN") or "GREEN").upper()
        mult = float(diag.get("recommended_cadence_multiplier", 1.0) or 1.0)
        return max(1.0, min(mult, 4.0)), tier
    except Exception as exc_rg:
        logger.debug("[scan_scheduler] Rate gate inspection skipped: %s", exc_rg)
        return 1.0, "GREEN"


def compute_effective_cadence(
    cadence_sec: float,
    detector_name: str = "",
    *,
    congestion_multiplier: Optional[float] = None,
) -> float:
    """Compute congestion-dilated detector interval without cutting urgent monitors."""
    base = max(0.0, float(cadence_sec))
    if congestion_multiplier is not None:
        mult = max(1.0, min(float(congestion_multiplier), 4.0))
    else:
        mult, _ = get_rate_pressure_multiplier(detector_name)
    return base * mult


def should_run_detector(
    last_run_map: dict[str, float],
    name: str,
    cadence_sec: float,
    *,
    lock: Optional[threading.Lock] = None,
    now_epoch: Optional[float] = None,
    pressure_aware: bool = True,
    congestion_multiplier: Optional[float] = None,
) -> bool:
    """Return True when `name` has elapsed congestion-adjusted `cadence_sec` since last run."""
    if is_test_runner_env() and congestion_multiplier is None:
        return True

    eff_cadence = (
        compute_effective_cadence(cadence_sec, name, congestion_multiplier=congestion_multiplier)
        if pressure_aware
        else float(cadence_sec)
    )
    ts = time.time() if now_epoch is None else float(now_epoch)
    if lock is not None:
        with lock:
            last = last_run_map.get(name, 0.0)
            if (ts - last) >= eff_cadence:
                last_run_map[name] = ts
                return True
            return False

    last = last_run_map.get(name, 0.0)
    if (ts - last) >= eff_cadence:
        last_run_map[name] = ts
        return True
    return False


def compute_segment_burst_cooldown(
    *,
    segment: str,
    confidence: int,
    is_pure_equity_fit: bool,
) -> float:
    """Compute canonical per-segment Telegram burst-pacing cooldown in seconds."""
    if is_pure_equity_fit:
        return 0.0
    if segment == "FNO_INDEX":
        return 0.0 if confidence >= 90 else 15.0
    return 15.0 if confidence >= 90 else 45.0


def select_pacing_retry_candidates(
    alerts: Sequence[Any],
    now_date_str: str,
) -> list[Any]:
    """Select today's active alerts suppressed solely by burst-pacing cooldown or ad-hoc guard."""
    out: list[Any] = []
    for a in alerts:
        if getattr(a, "is_invalidated", False) or getattr(a, "is_archived", False):
            continue
        if getattr(a, "stage", None) not in ("IGNITED", "PRIMED", "EARLY_WARNING"):
            continue
        if getattr(a, "telegram_dispatched", False):
            continue
        supp = str(getattr(a, "telegram_suppression_reason", "") or "")
        if not (supp.startswith("Telegram pacing throttle active") or "Ad-hoc script run" in supp):
            continue
        created_at = getattr(a, "created_at", "") or ""
        if created_at and created_at[:10] != now_date_str:
            continue
        out.append(a)
    return out
