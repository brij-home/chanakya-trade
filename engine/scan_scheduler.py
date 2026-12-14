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
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from config.constants import IST

logger = logging.getLogger(__name__)


def is_midnight_placeholder_timestamp(ts_val: Any) -> bool:
    """Return True when an ISO timestamp represents a midnight date-only placeholder (00:00:00 UTC or IST)."""
    if not ts_val or not isinstance(ts_val, str):
        return False
    try:
        parsed = datetime.fromisoformat(ts_val.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        dt_utc = parsed.astimezone(timezone.utc)
        dt_ist = parsed.astimezone(IST)
        return (dt_utc.hour == 0 and dt_utc.minute == 0 and dt_utc.second == 0) or (
            dt_ist.hour == 0 and dt_ist.minute == 0 and dt_ist.second == 0
        )
    except Exception:
        return False


def select_fresh_quote_timestamp(quote: Any) -> Any:
    """Select genuine quote timestamp, ignoring broker midnight date-only placeholders when receipt exists."""
    if not isinstance(quote, dict):
        return None
    exch_ts = quote.get("exchange_timestamp")
    if exch_ts and not is_midnight_placeholder_timestamp(exch_ts):
        return exch_ts
    return (
        quote.get("timestamp")
        or quote.get("last_trade_time")
        or quote.get("received_at")
        or exch_ts
        or None
    )


def retire_executor_if_stalled(
    container: Any,
    attr_name: str,
    pending_futures: Sequence[Any],
    *,
    lock: Optional[threading.Lock] = None,
) -> bool:
    """Detach and non-blockingly shut down a ThreadPoolExecutor when stalled futures remain pending."""
    if not pending_futures:
        return False
    for fut in pending_futures:
        try:
            fut.cancel()
        except Exception as exc_cancel:
            logger.debug("[scan_scheduler] Pending future cancel note: %s", exc_cancel)
    old_pool = None
    if lock is not None:
        with lock:
            old_pool = getattr(container, attr_name, None)
            setattr(container, attr_name, None)
    else:
        old_pool = getattr(container, attr_name, None)
        setattr(container, attr_name, None)
    if old_pool is not None:
        try:
            old_pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            old_pool.shutdown(wait=False)
        except Exception as exc_sd:
            logger.debug("[scan_scheduler] Retired pool shutdown note: %s", exc_sd)
        return True
    return False


def cancel_and_retire_pending_futures(
    futures: Sequence[Any] | Any,
    *,
    owner: Any = None,
    shutdown_fn: Any = None,
    retire_if_running: int = 2,
) -> int:
    """Cancel unfinished futures and retire saturated persistent scan pools when tasks hang."""
    import concurrent.futures as _cf

    still_running = 0
    for fut in futures:
        try:
            if hasattr(fut, "done") and not fut.done() and hasattr(fut, "cancel"):
                if not fut.cancel():
                    still_running += 1
        except Exception as exc:
            logger.debug("[scan_scheduler] Failed cancelling future: %s", exc)
    if still_running >= retire_if_running:
        pools = None
        p_lock = None
        for target_obj in (owner, _cf):
            if target_obj is None:
                continue
            cand = getattr(target_obj, "_persistent_scan_pools", None)
            if isinstance(cand, dict):
                pools = cand
                p_lock = getattr(target_obj, "_persistent_scan_pools_lock", None)
                break
        if isinstance(pools, dict):
            detached: list[Any] = []
            if p_lock is not None:
                with p_lock:
                    for pk, (ex_obj, _) in list(pools.items()):
                        wq = getattr(ex_obj, "_work_queue", None)
                        th = getattr(ex_obj, "_threads", None)
                        if (wq is not None and wq.qsize() > 0) or (th is not None and len(th) >= 2):
                            pools.pop(pk, None)
                            detached.append(ex_obj)
            else:
                for pk, (ex_obj, _) in list(pools.items()):
                    wq = getattr(ex_obj, "_work_queue", None)
                    th = getattr(ex_obj, "_threads", None)
                    if (wq is not None and wq.qsize() > 0) or (th is not None and len(th) >= 2):
                        pools.pop(pk, None)
                        detached.append(ex_obj)
            for ex_obj in detached:
                try:
                    if callable(shutdown_fn):
                        shutdown_fn(ex_obj)
                    else:
                        ex_obj.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    ex_obj.shutdown(wait=False)
                except Exception as exc_sh:
                    logger.debug("[scan_scheduler] Pool retire skipped: %s", exc_sh)
    return still_running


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
