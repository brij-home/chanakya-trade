"""Structured throttled GG4_DECISION_TRACE telemetry for S1-S4 abstentions."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import logging
import threading
from typing import Any, Optional

from config.constants import IST
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("engine.gg4_trace")

_EMITTED_TRACE_KEYS = BoundedTTLCache(ttl_seconds=900.0, max_size=512, name="gg4_trace")
_TRACE_STATS_LOCK = threading.Lock()
_TRACE_STATS_DATE: str = ""
_TRACE_COUNTS: Counter[tuple[str, str, str]] = Counter()


def reset_gg4_trace_cache() -> None:
    """Clear in-memory GG4 trace deduplication state (used in tests)."""
    global _TRACE_STATS_DATE
    _EMITTED_TRACE_KEYS.clear()
    with _TRACE_STATS_LOCK:
        _TRACE_STATS_DATE = ""
        _TRACE_COUNTS.clear()


def get_gg4_trace_summary(*, session_date: Optional[str] = None) -> dict[str, Any]:
    """Return compact per-sleeve GG4 abstention counts for the current IST session."""
    target_date = session_date or datetime.now(IST).strftime("%Y%m%d")
    with _TRACE_STATS_LOCK:
        if _TRACE_STATS_DATE != target_date:
            return {
                "session_date": target_date,
                "total_skips": 0,
                "by_sleeve": {},
                "top_reasons": [],
            }
        by_sleeve: dict[str, int] = {}
        top_items: list[tuple[int, str, str, str]] = []
        for (slv, sym, rsn), cnt in _TRACE_COUNTS.items():
            by_sleeve[slv] = by_sleeve.get(slv, 0) + int(cnt)
            top_items.append((int(cnt), slv, sym, rsn))
        top_items.sort(reverse=True)
        return {
            "session_date": target_date,
            "total_skips": sum(by_sleeve.values()),
            "by_sleeve": by_sleeve,
            "top_reasons": [
                {"sleeve": slv, "underlying": sym, "reason": rsn, "count": cnt}
                for cnt, slv, sym, rsn in top_items[:6]
            ],
        }


def record_gg4_decision_trace(
    *,
    sleeve: str,
    underlying: str,
    skip_reason: str,
    dte_trading: Optional[int] = None,
    vrp: Optional[float] = None,
    net_gex: Optional[float] = None,
    direction: str = "NEUTRAL",
    spot: float = 0.0,
    now_dt: Optional[datetime] = None,
) -> bool:
    """
    Emit a single throttled structured trace per (sleeve, underlying, skip_reason, 15m slot)
    to shadow_candidates.json and telemetry events.jsonl whenever a GG4 sleeve returns None
    inside its active IST window. Returns True if emitted, False if throttled.
    """
    ref = now_dt or datetime.now(IST)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=IST)
    else:
        ref = ref.astimezone(IST)

    sleeve_u = str(sleeve or "GG4").upper().strip()
    sym_u = str(underlying or "").upper().strip()
    reason_s = str(skip_reason or "UNSPECIFIED").strip()
    reason_bucket = reason_s.split(":", 1)[0].strip() or reason_s
    day_str = ref.strftime("%Y%m%d")
    slot_key = f"{day_str}:{ref.hour:02d}_{ref.minute // 15:02d}"
    cache_key = (sleeve_u, sym_u, reason_bucket, slot_key)

    global _TRACE_STATS_DATE
    with _TRACE_STATS_LOCK:
        if _TRACE_STATS_DATE != day_str:
            _TRACE_STATS_DATE = day_str
            _TRACE_COUNTS.clear()
        _TRACE_COUNTS[(sleeve_u, sym_u, reason_bucket)] += 1

    if _EMITTED_TRACE_KEYS.get(cache_key) is not None:
        return False
    _EMITTED_TRACE_KEYS.set(cache_key, True)

    payload: dict[str, Any] = {
        "sleeve": sleeve_u,
        "underlying": sym_u,
        "dte_trading": dte_trading,
        "vrp": round(float(vrp), 4) if vrp is not None else None,
        "net_gex": round(float(net_gex), 4) if net_gex is not None else None,
        "skip_reason": reason_s,
    }

    try:
        from engine.shadow_evaluator import shadow_candidate_evaluator

        shadow_candidate_evaluator.record_suppressed_candidate_once(
            symbol=sym_u,
            direction=direction or "NEUTRAL",
            alert_type=sleeve_u,
            underlying_spot=float(spot or 0.0),
            suppressed_by_gate=f"GG4_DECISION_TRACE:{sleeve_u}",
            suppression_reason=reason_s,
            feature_snapshot=payload,
            ref_dt=ref,
        )
    except Exception as exc_shadow:
        logger.debug("[GG4Trace] Shadow candidate trace skipped for %s: %s", sym_u, exc_shadow)

    try:
        from engine.telemetry import record_event

        record_event(
            event_type="GG4_DECISION_TRACE",
            component=f"gg4.{sleeve_u.lower()}",
            action_taken="SKIP_TRACED",
            reason=f"[{sleeve_u}] {sym_u} skipped: {reason_s}",
            details=payload,
            severity="INFO",
            priority="P3",
        )
    except Exception as exc_tel:
        logger.debug("[GG4Trace] Telemetry event skipped for %s: %s", sym_u, exc_tel)

    return True
