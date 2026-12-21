"""
market/vwap_session_cache.py
────────────────────────────
Persistent intraday VWAP session cache.

Addresses Fyers rate limit exhaustion caused by recursive OHLCV history queries
on every quote enrichment cycle.

Features:
  - Disk-backed persistence in ~/.trading_platform/cache/vwap_session_{YYYYMMDD}.json.
  - Instant warm restoration on server restart / service update.
  - Configurable TTL (default: 30 minutes during active market hours, permanent for closed sessions).
  - In-flight single-flight deduplication: concurrent requests for the same symbol
    share a single calculation rather than firing parallel history requests.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

from config.constants import IST_ZONE as IST
from config.paths import app_data_path
from market.instruments import canonical_symbol

_MCX_ROOTS = frozenset(
    {
        "CRUDEOIL",
        "CRUDEOILM",
        "NATURALGAS",
        "NATGASMINI",
        "GOLD",
        "GOLDM",
        "GOLDGUINEA",
        "GOLDPETAL",
        "SILVER",
        "SILVERM",
        "SILMIC",
        "COPPER",
        "ZINC",
        "ALUMINIUM",
        "LEAD",
        "NICKEL",
    }
)


def _get_cache_dir() -> Path:
    cache_dir = app_data_path("cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


class VwapSessionCache:
    """
    Session-level cache for computed VWAPs that survives service restarts.
    """

    def __init__(self, ttl_seconds: float = 60.0) -> None:
        self._ttl_seconds = float(ttl_seconds)  # 60s default during active market
        self._lock = threading.Lock()
        self._in_flight_locks: dict[str, threading.Lock] = {}
        self._in_flight_master_lock = threading.Lock()
        self._disk_lock = threading.Lock()

        # In-memory store: clean_symbol -> (computed_ts, vwap_value)
        self._memory_cache: dict[str, tuple[float, float]] = {}
        self._symbol_exchanges: dict[str, str] = {}
        self._current_date: str = datetime.now(IST).strftime("%Y%m%d")
        self._load_from_disk()

    def _get_cache_file(self, date_str: str) -> Path:
        return _get_cache_dir() / f"vwap_session_{date_str}.json"

    def _load_from_disk(self) -> None:
        """Restore cached session VWAPs from disk on startup/restart."""
        today = datetime.now(IST).strftime("%Y%m%d")
        self._current_date = today
        cache_dir = _get_cache_dir()
        now_wall = time.time()
        for stale_tmp in cache_dir.glob("vwap_session_*.json.tmp.*"):
            try:
                if (now_wall - stale_tmp.stat().st_mtime) > 120.0:
                    stale_tmp.unlink(missing_ok=True)
            except OSError as exc_tmp:
                logger.debug(
                    f"[VwapCache] Stale tmp cleanup skipped for {stale_tmp.name}: {exc_tmp}"
                )
        cache_file = self._get_cache_file(today)
        if not cache_file.exists():
            return

        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            now = time.time()
            with self._lock:
                for sym, info in data.items():
                    val = float(info.get("vwap", 0.0) or 0.0)
                    ts = float(info.get("timestamp", now) or now)
                    if val > 0:
                        self._memory_cache[sym.upper()] = (ts, val)
            logger.info(
                f"[VwapCache] Restored {len(self._memory_cache)} session VWAPs from {cache_file.name}"
            )
        except Exception as exc:
            logger.warning(
                f"[VwapCache] Could not load disk cache {cache_file}: {exc}", exc_info=True
            )

    def _ensure_current_session(self) -> None:
        """Purge memory cache on day rollover to prevent previous day VWAP leakage."""
        today = datetime.now(IST).strftime("%Y%m%d")
        if today != self._current_date:
            with self._lock:
                self._memory_cache.clear()
                self._symbol_exchanges.clear()
                self._current_date = today
            self._load_from_disk()

    def get_cached_count(self) -> int:
        """Return number of symbols currently cached in memory."""
        with self._lock:
            return len(self._memory_cache)

    def _get_effective_ttl(
        self,
        val: float,
        symbol: Optional[str] = None,
        exchange: Optional[str] = None,
    ) -> float:
        """
        Segment-aware dynamic TTL:
          - Crypto (24/7): always finite 60s / 30s
          - MCX commodities: active 09:00–23:55 IST (never freeze at 15:45 equity close)
          - NSE/BSE equity & F&O: active 09:15–derivative_close IST
          - Pre-open negative cache (val <= 0): expires by session open so open ticks recompute
          - Closed session: permanent for valid positive session VWAP
        """
        from market.rule_schedule import derivative_close

        clean_u = canonical_symbol(symbol or "").upper() if symbol else ""
        exch_u = str(exchange or self._symbol_exchanges.get(clean_u, "")).upper().strip()

        if exch_u == "CRYPTO" or clean_u.endswith(("USDT", "USDC", "BUSD")):
            return self._ttl_seconds if val > 0 else 30.0

        from market.rule_schedule import mcx_close

        is_mcx = exch_u == "MCX" or any(clean_u.startswith(root) for root in _MCX_ROOTS)
        now_ist = datetime.now(IST)
        is_weekday = now_ist.weekday() < 5
        open_t = dtime(9, 0) if is_mcx else dtime(9, 15)
        close_t = mcx_close(now_ist.date()) if is_mcx else derivative_close(now_ist.date())
        is_market_hours = is_weekday and (open_t <= now_ist.time() <= close_t)

        if not is_market_hours:
            if val > 0:
                # Bounded 24h off-market TTL (never float("inf") so partial outages can heal next session)
                return 86400.0
            if is_weekday and now_ist.time() < open_t:
                open_dt = now_ist.replace(
                    hour=open_t.hour, minute=open_t.minute, second=0, microsecond=0
                )
                return min(120.0, max(1.0, (open_dt - now_ist).total_seconds()))
            return 120.0
        return self._ttl_seconds if val > 0 else 30.0

    def _save_to_disk(self) -> None:
        """Persist in-memory cache to disk with thread-safe atomic write and Windows retry."""
        today = self._current_date
        cache_file = self._get_cache_file(today)
        with self._disk_lock:
            try:
                from engine.storage.atomic_json import atomic_write_json

                with self._lock:
                    payload = {
                        sym: {"vwap": val, "timestamp": ts}
                        for sym, (ts, val) in self._memory_cache.items()
                    }
                atomic_write_json(cache_file, payload, indent=2, fsync=False)
            except PermissionError as p_err:
                logger.debug(
                    f"[VwapCache] Disk write contention on {cache_file} non-fatal: {p_err}"
                )
            except Exception as exc:
                logger.warning(
                    f"[VwapCache] Failed to save disk cache {cache_file}: {exc}", exc_info=True
                )

    def _get_in_flight_lock(self, symbol: str) -> threading.Lock:
        with self._in_flight_master_lock:
            if symbol not in self._in_flight_locks:
                self._in_flight_locks[symbol] = threading.Lock()
            return self._in_flight_locks[symbol]

    def get(self, symbol: str) -> Optional[float]:
        """
        Get cached VWAP if fresh.
        Returns None if expired or not found.
        """
        self._ensure_current_session()
        clean = canonical_symbol(symbol)
        now = time.time()
        with self._lock:
            entry = self._memory_cache.get(clean)
            if entry:
                computed_ts, val = entry
                ttl = self._get_effective_ttl(val, symbol=clean)
                if now - computed_ts < ttl:
                    return val if val > 0 else None
        return None

    def put(self, symbol: str, vwap_val: float) -> None:
        """Store computed VWAP in memory and schedule disk persistence."""
        if vwap_val <= 0:
            return
        self._ensure_current_session()
        clean = canonical_symbol(symbol)
        now = time.time()
        with self._lock:
            self._memory_cache[clean] = (now, float(vwap_val))
        self._save_to_disk()

    def set(self, symbol: str, vwap_val: float) -> None:
        """Alias for put() to ensure API compatibility."""
        self.put(symbol, vwap_val)

    def is_cached_fresh(
        self, symbol: str, exchange: Optional[str] = None
    ) -> tuple[bool, Optional[float]]:
        """Check if symbol is cached (including negative cache). Returns (is_fresh, value_or_none)."""
        self._ensure_current_session()
        clean = canonical_symbol(symbol)
        now = time.time()
        with self._lock:
            if exchange:
                self._symbol_exchanges[clean] = str(exchange).upper().strip()
            entry = self._memory_cache.get(clean)
            if entry:
                computed_ts, val = entry
                ttl = self._get_effective_ttl(val, symbol=clean, exchange=exchange)
                if now - computed_ts < ttl:
                    return True, (val if val > 0 else None)
        return False, None

    def get_or_compute(
        self,
        symbol: str,
        compute_fn,
        exchange: str = "NSE",
    ) -> Optional[float]:
        """
        Get cached VWAP or compute using single-flight deduplication.
        Prevents multiple threads from simultaneously computing VWAP for the same symbol.
        """
        clean = canonical_symbol(symbol)
        if exchange:
            with self._lock:
                self._symbol_exchanges[clean] = str(exchange).upper().strip()
        is_fresh, val = self.is_cached_fresh(symbol, exchange=exchange)
        if is_fresh:
            return val

        clean = canonical_symbol(symbol)
        lock = self._get_in_flight_lock(clean)

        # Single-flight gate
        with lock:
            # Re-check cache after acquiring lock
            is_fresh, val = self.is_cached_fresh(clean)
            if is_fresh:
                return val

            # Compute via caller function
            try:
                computed_val = compute_fn(clean, exchange=exchange)
                if computed_val and computed_val > 0:
                    self.put(clean, computed_val)
                    return computed_val
                else:
                    # Negative caching: suppress re-fetching for 5 minutes
                    with self._lock:
                        self._memory_cache[clean] = (time.time(), -1.0)
            except Exception as exc:
                logger.warning(
                    f"[VwapCache] Error computing VWAP for {clean}: {exc}", exc_info=True
                )
                with self._lock:
                    self._memory_cache[clean] = (time.time(), -1.0)

        return None

    def clear(self) -> None:
        """Purge memory cache and disk cache for testing and session reset."""
        with self._lock:
            self._memory_cache.clear()
        with self._disk_lock:
            today = self._current_date
            cache_file = self._get_cache_file(today)
            if cache_file.exists():
                try:
                    cache_file.unlink()
                except Exception as e_suppressed:
                    logger.debug(
                        f"[market.vwap_session_cache] Non-fatal exception suppressed: {e_suppressed}"
                    )


# Global singleton
vwap_session_cache = VwapSessionCache(ttl_seconds=60.0)


def get_vwap_session_cache() -> VwapSessionCache:
    return vwap_session_cache
