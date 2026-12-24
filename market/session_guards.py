"""Shared cached exchange-session guards (Wave 0 micro-SSOT).

Prevents repeated inline `is_market_open` caching logic across WebSocket, TBT,
option-chain archival, and gap-filler hot paths while keeping test runners isolated.
"""

from __future__ import annotations

from datetime import datetime, time as dtime
import logging
import threading
import time
from typing import Optional

from config.constants import IST
from config.env_flags import is_testing_env

logger = logging.getLogger("market.session_guards")

_LOCK = threading.Lock()
_OPEN_CACHE: dict[str, tuple[float, bool]] = {}
_CACHE_TTL_SEC = 15.0


def reset_all() -> None:
    """Clear cached exchange-open states (for hermetic tests)."""
    with _LOCK:
        _OPEN_CACHE.clear()


def is_exchange_open_cached(exchange: str, *, ttl_sec: float = _CACHE_TTL_SEC) -> bool:
    """Return cached `is_market_open(exchange)` result with bounded TTL."""
    exch_k = str(exchange or "NFO").strip().upper() or "NFO"
    now_m = time.monotonic()
    with _LOCK:
        hit = _OPEN_CACHE.get(exch_k)
        if hit is not None and (now_m - hit[0]) < ttl_sec:
            return hit[1]
    try:
        from market.calendar import is_market_open

        ok = bool(is_market_open(exch_k))
    except Exception as exc:
        logger.debug("[SessionGuards] is_market_open(%s) fallback=True: %s", exch_k, exc)
        ok = True
    with _LOCK:
        _OPEN_CACHE[exch_k] = (now_m, ok)
    return ok


def should_persist_tick(symbol: str, *, ttl_sec: float = _CACHE_TTL_SEC) -> bool:
    """Allow TickWarehouse persistence only while the symbol's venue is live (always True in tests)."""
    if is_testing_env():
        return True
    su = str(symbol or "").upper()
    exch_k = (
        "MCX" if su.startswith("MCX:") else ("BFO" if su.startswith(("BSE:", "BFO:")) else "NFO")
    )
    return is_exchange_open_cached(exch_k, ttl_sec=ttl_sec)


def is_active_derivative_session(now_dt: Optional[datetime] = None) -> bool:
    """Return True during active NSE/NFO derivative session hours (`09:15..derivative_close`)."""
    from market.calendar import is_trading_day
    from market.rule_schedule import derivative_close

    ref = now_dt or datetime.now(IST)
    ref = ref.replace(tzinfo=IST) if ref.tzinfo is None else ref.astimezone(IST)
    if not is_trading_day(ref.date(), exchange="NSE"):
        return False
    return dtime(9, 15) <= ref.time() <= derivative_close(ref.date())
