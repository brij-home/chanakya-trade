"""
market/clock_sync.py — Exchange Clock Offset Calibration & Canonical Epoch Utilities (P2-2).

Tracks a smoothed EMA offset (`exchange_clock_offset_ms = exch_ts_ms - local_wall_ms`) from live
exchange tick timestamps so host clock drift cannot trigger false stale-quote vetoes or premature
60s order-preview expirations.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

_LOCK = threading.Lock()
_MAX_PLAUSIBLE_DRIFT_MS = 30_000.0
_offset_ms: float = 0.0
_sample_count: int = 0
_last_updated_mono: float = 0.0


def record_exchange_timestamp_ms(
    exch_ts_ms: float | int,
    *,
    local_wall_ms: float | int | None = None,
) -> int:
    """Update rolling EMA exchange clock offset (returns rounded integer offset in ms)."""
    global _offset_ms, _sample_count, _last_updated_mono
    exch_f = float(exch_ts_ms or 0.0)
    if exch_f <= 0.0:
        return get_exchange_clock_offset_ms()
    # Normalize seconds-based epoch to milliseconds transparently
    if exch_f < 10_000_000_000.0:
        exch_f *= 1000.0
    now_ms = float(local_wall_ms) if local_wall_ms is not None else time.time() * 1000.0
    raw_diff = exch_f - now_ms
    # Reject closed-market / stale historical ticks (>30s skew) so clock never drifts offline
    if abs(raw_diff) > _MAX_PLAUSIBLE_DRIFT_MS:
        return get_exchange_clock_offset_ms()

    with _LOCK:
        if _sample_count == 0:
            _offset_ms = raw_diff
        else:
            _offset_ms = (0.85 * _offset_ms) + (0.15 * raw_diff)
        _sample_count += 1
        _last_updated_mono = time.monotonic()
        return int(round(_offset_ms))


def get_exchange_clock_offset_ms() -> int:
    """Return calibrated host-to-exchange clock offset in integer milliseconds."""
    with _LOCK:
        return int(round(_offset_ms))


def exchange_now_ms() -> int:
    """Return drift-calibrated current UTC epoch milliseconds."""
    return int(round(time.time() * 1000.0 + get_exchange_clock_offset_ms()))


def exchange_now_utc() -> datetime:
    """Return drift-calibrated current UTC datetime."""
    return datetime.fromtimestamp(exchange_now_ms() / 1000.0, tz=timezone.utc)


def reset_all() -> None:
    """Reset clock offset state cleanly between tests."""
    global _offset_ms, _sample_count, _last_updated_mono
    with _LOCK:
        _offset_ms = 0.0
        _sample_count = 0
        _last_updated_mono = 0.0
