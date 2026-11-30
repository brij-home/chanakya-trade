"""
engine/scan_scheduler.py
────────────────────────
Cohesive Detector Scheduling, Burst-Pacing Retry & Environment Guard Helpers (SSOT).

Extracted from `engine/auto_alert_engine.py` to separate cycle-cadence state,
segment burst cooldown computation, and pacing retry candidate selection from
alert lifecycle / persistence storage.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Optional, Sequence


def is_test_runner_env() -> bool:
    """Return True only when executing inside an automated pytest/testing runner."""
    return (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )


def should_run_detector(
    last_run_map: dict[str, float],
    name: str,
    cadence_sec: float,
    *,
    lock: Optional[threading.Lock] = None,
    now_epoch: Optional[float] = None,
) -> bool:
    """Return True when `name` has elapsed `cadence_sec` since its last recorded execution."""
    if is_test_runner_env():
        return True

    ts = time.time() if now_epoch is None else float(now_epoch)
    if lock is not None:
        with lock:
            last = last_run_map.get(name, 0.0)
            if (ts - last) >= cadence_sec:
                last_run_map[name] = ts
                return True
            return False

    last = last_run_map.get(name, 0.0)
    if (ts - last) >= cadence_sec:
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
