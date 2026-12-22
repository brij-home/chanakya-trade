"""
market/fyers_rate_gate.py
─────────────────────────
Unified prioritized sliding-window rate gate and budget governor for Fyers API v3.

Fyers API Hard Constraints:
  - Fyers Prime Plan:
      * 10 requests / second (Safe operating cap: 8.0 - 9.0 req/s)
      * 500 requests / minute (Safe operating cap: 400.0 - 450.0 req/min)
      * 500,000 requests / day (Safe operating cap: 480,000 req/day)
      * Up to 1,000 symbols per quotes request (clamped to 300 to avoid HTTP 414 URI Length)
      * Up to 5,000 symbols on real-time Data WebSocket
  - Fyers Standard Plan:
      * 5 requests / second (Safe operating cap: 4.0 req/s)
      * 50 requests / minute (Safe operating cap: 40.0 req/min)
      * 5,000 requests / day (Safe operating cap: 4,500 req/day)

Priority Tiers (Lower value = Higher priority):
  - Tier 0: ORDER           (Execution, cancel, modify; never starved by queries)
  - Tier 1: URGENT_QUOTE    (In-flight position stop-loss/take-profit guardian)
  - Tier 2: SCANNER_QUOTE   (Batch quotes for market scanners & radar)
  - Tier 3: DEPTH_CHAIN     (Market depth L2, options chains)
  - Tier 4: HISTORICAL      (Candle historical backfill, pre-market/post-market prefetch)
"""

from __future__ import annotations

import heapq
import atexit
import itertools
import json
import logging
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from typing import Any, Iterator, Optional

from config.constants import IST_ZONE as IST

logger = logging.getLogger(__name__)

_BASE_EPOCH: float = time.time()
_BASE_MONO: float = time.monotonic()


def _mono_epoch() -> float:
    """Return an epoch-scaled timestamp driven strictly by time.monotonic() (NTP-jump immune)."""
    return _BASE_EPOCH + (time.monotonic() - _BASE_MONO)


_ENABLE_CALLER_TRACKING = os.environ.get("FYERS_CALLER_TRACKING", "0") == "1"

# Thread-local monotonic deadline for cooperating scanner pools so timed-out background workers
# exit FyersRateGate immediately instead of queueing stale HISTORICAL/DEPTH_CHAIN requests.
_rate_budget_tls = threading.local()


def set_thread_rate_deadline(deadline_monotonic: Optional[float]) -> Optional[float]:
    """Bind a monotonic deadline to the current worker thread and return its prior deadline."""
    prev = getattr(_rate_budget_tls, "deadline", None)
    _rate_budget_tls.deadline = deadline_monotonic
    return prev


def get_thread_rate_deadline() -> Optional[float]:
    """Return the active monotonic rate-gate deadline for the current thread, if any."""
    return getattr(_rate_budget_tls, "deadline", None)


def _get_quota_file() -> Path:
    from config.paths import app_data_path

    return app_data_path("fyers_daily_quota.json")


_QUOTA_FILE = _get_quota_file()

# Institutional presets matching https://fyers.in/api-docs/v3/getting-started/plans-and-limits/
FYERS_PLAN_PRESETS: dict[str, dict[str, Any]] = {
    "PRIME": {
        "max_per_sec": 8.0,  # Official Data API limit: 10 req/s (20% burst cushion)
        "max_per_min": 360.0,  # Official Data API limit: 500 req/min (140 req/min rolling cushion)
        "max_per_day": 480_000.0,  # Official Data API limit: 500,000 req/day
        "tx_max_per_sec": 8.0,  # Official Transaction+UserInfo limit: 10 req/s
        "tx_max_per_min": 360.0,  # Official Transaction+UserInfo limit: 500 req/min
        "tx_max_per_day": 480_000.0,  # Official Transaction+UserInfo limit: 500,000 req/day
        "order_emergency_cap": 498_000.0,
        "screener_daily_cap": None,  # Prime: covered by overall Data API rate limits
        "quotes_chunk_size": 1000,  # Official limit: 1,000 symbols/request
        "data_socket_symbols": 5000,
        "tbt_socket_symbols": 15,
    },
    "STANDARD": {
        "max_per_sec": 4.0,  # Official Data API limit: 5 req/s
        "max_per_min": 40.0,  # Official Data API limit: 50 req/min
        "max_per_day": 4500.0,  # Official Data API limit: 5,000 req/day
        "tx_max_per_sec": 8.0,  # Official Transaction+UserInfo limit: 10 req/s
        "tx_max_per_min": 160.0,  # Official Transaction+UserInfo limit: 200 req/min
        "tx_max_per_day": 95_000.0,  # Official Transaction+UserInfo limit: 100,000 req/day
        "order_emergency_cap": 99_500.0,
        "screener_daily_cap": 50,  # Official Standard plan cap: 50 Screeners req/day
        "quotes_chunk_size": 50,  # Official limit: 50 symbols/request
        "data_socket_symbols": 100,  # Official limit: 100 symbols across user Data Sockets
        "tbt_socket_symbols": 1,
    },
}


class FyersCallCategory(IntEnum):
    """Priority tiers aligned to official Fyers Data vs Transaction+UserInfo APIs."""

    ORDER = 0  # Execution placement/modify/cancel/exit (TX bucket, highest priority)
    URGENT_QUOTE = 1  # Live SL/TP guardian quotes (DATA bucket)
    SCANNER_QUOTE = 2  # Batch quotes / radar (DATA bucket)
    DEPTH_CHAIN = 3  # Market depth & option/futures chains (DATA bucket)
    HISTORICAL = 4  # Historical, seconds & expired F&O candles (DATA bucket)
    TX_AUX = 5  # Transaction+UserInfo read-only: holdings, margin, reports, alerts (TX bucket)
    SCREENER = (
        6  # Screeners /screeners/* (DATA bucket, 50/day cap on Standard, Prime overall limits)
    )
    DATA_AUX = 7  # Market Information /market_status (DATA bucket, sheddable background)


class OrderActionPriority(IntEnum):
    """SEBI 10-OPS safe sub-priorities within FyersCallCategory.ORDER (lower = higher priority)."""

    EXIT = 0  # Stop-loss triggers, unwinds, emergency flatten
    CANCEL = 1  # Resting order cancellations
    MODIFY = 2  # Limit price / SL modifications
    ENTRY = 3  # Fresh position entries


SEBI_SAFE_OPS_CEILING: float = 8.0  # Safe margin below SEBI 10 OPS hard cap


_TX_CATEGORIES = frozenset({FyersCallCategory.ORDER, FyersCallCategory.TX_AUX})
_MACRO_DATA_CATEGORIES = frozenset(
    {
        FyersCallCategory.DEPTH_CHAIN,
        FyersCallCategory.HISTORICAL,
        FyersCallCategory.SCREENER,
    }
)


def _is_tx_category(category: Optional[FyersCallCategory]) -> bool:
    return category in _TX_CATEGORIES


def _extract_waiter_category(entry: tuple[Any, ...]) -> Optional[FyersCallCategory]:
    return entry[2] if len(entry) >= 3 else None


class _SplitWaitersProxy:
    """Backward-compatible sequence view across split DATA/TX heaps for diagnostic tests."""

    __slots__ = ("_gate",)

    def __init__(self, gate: "UnifiedFyersRateGate") -> None:
        self._gate = gate

    def _buckets(self) -> tuple[list[Any], list[Any], list[Any]]:
        return (self._gate._waiters_data, self._gate._waiters_tx, self._gate._waiters_legacy)

    def __len__(self) -> int:
        return sum(len(b) for b in self._buckets())

    def __bool__(self) -> bool:
        return any(bool(b) for b in self._buckets())

    def __iter__(self):
        for b in self._buckets():
            yield from b

    def __getitem__(self, idx: int) -> Any:
        combined = self._gate._waiters_data + self._gate._waiters_tx + self._gate._waiters_legacy
        return combined[idx]

    def __setitem__(self, idx: int, val: Any) -> None:
        d, t, leg = self._buckets()
        n_d = len(d)
        if idx < 0:
            idx += n_d + len(t) + len(leg)
        if 0 <= idx < n_d:
            d[idx] = val
            return
        idx -= n_d
        n_t = len(t)
        if 0 <= idx < n_t:
            t[idx] = val
            return
        idx -= n_t
        leg[idx] = val

    def append(self, val: Any) -> None:
        self._gate._waiters_legacy.append(val)

    def clear(self) -> None:
        self._gate._waiters_data.clear()
        self._gate._waiters_tx.clear()
        self._gate._waiters_legacy.clear()


class UnifiedFyersRateGate:
    """
    Thread-safe prioritized rate limiter and budget governor for Fyers API calls.
    Supports independent DATA vs TX/User buckets with Adaptive AIMD scaling on 429s
    for Fyers Prime (500k req/day each, 500 req/min, 10 req/s, 1000 symbols/req)
    and Fyers Standard (5k req/day, 50 req/min, 5 req/s, 50 symbols/req).
    """

    _last_instance: Optional["UnifiedFyersRateGate"] = None

    def __init__(
        self,
        plan: Optional[str] = None,
        max_per_sec: Optional[float] = None,
        max_per_min: Optional[float] = None,
        max_per_day: Optional[float] = None,
    ) -> None:
        self._quota_file = _QUOTA_FILE
        prev_inst = UnifiedFyersRateGate._last_instance
        if prev_inst is not None and prev_inst is not self:
            try:
                if getattr(prev_inst, "_quota_file", None) == self._quota_file:
                    prev_inst.flush_quota()
                    prev_inst.close()
            except Exception as e:
                logger.warning(f"Error flushing previous rate gate instance quota: {e}")
        UnifiedFyersRateGate._last_instance = self

        selected_plan = (plan or os.environ.get("FYERS_PLAN", "PRIME")).upper()
        if selected_plan not in FYERS_PLAN_PRESETS:
            raise ValueError(
                f"Unknown FYERS_PLAN {selected_plan!r}; expected one of "
                f"{', '.join(sorted(FYERS_PLAN_PRESETS))}"
            )
        self._plan = selected_plan
        preset = FYERS_PLAN_PRESETS[selected_plan]

        env_sec = os.environ.get("FYERS_MAX_PER_SEC")
        env_min = os.environ.get("FYERS_MAX_PER_MIN")
        env_day = os.environ.get("FYERS_MAX_PER_DAY")

        self._max_per_sec = float(
            max_per_sec
            if max_per_sec is not None
            else (float(env_sec) if env_sec else preset["max_per_sec"])
        )
        self._max_per_min = float(
            max_per_min
            if max_per_min is not None
            else (float(env_min) if env_min else preset["max_per_min"])
        )
        self._max_per_day = float(
            max_per_day
            if max_per_day is not None
            else (float(env_day) if env_day else preset["max_per_day"])
        )
        self._has_explicit_limits = any(
            v is not None for v in (max_per_sec, max_per_min, max_per_day)
        )
        self._tx_max_per_sec = float(
            max_per_sec if max_per_sec is not None else preset["tx_max_per_sec"]
        )
        # Hard SEBI retail algo cap across ALL order actions (new/modify/cancel/SL/target): <= 8 OPS
        self._order_max_per_sec = min(SEBI_SAFE_OPS_CEILING, self._tx_max_per_sec)
        self._tx_max_per_min = float(
            max_per_min if max_per_min is not None else preset["tx_max_per_min"]
        )
        self._tx_max_per_day = float(
            max_per_day if max_per_day is not None else preset["tx_max_per_day"]
        )
        self._order_emergency_cap = float(preset["order_emergency_cap"])
        self._screener_daily_cap = preset["screener_daily_cap"]
        self._quotes_chunk_size = int(preset["quotes_chunk_size"])
        self._data_socket_symbols = int(preset["data_socket_symbols"])
        self._tbt_socket_symbols = int(preset["tbt_socket_symbols"])

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

        # Sliding window timestamp ring buffers partitioned by Fyers Prime bucket:
        #   - DATA bucket: URGENT_QUOTE, SCANNER_QUOTE, DEPTH_CHAIN, HISTORICAL (10/s, 500/m, 500k/d)
        #   - TRANSACTION bucket: ORDER, TX_AUX (screeners/holdings/alerts: independent 10/s, 500/m, 500k/d)
        self._sliding_window: deque[tuple[float, FyersCallCategory]] = deque()
        self._sliding_window_tx: deque[tuple[float, FyersCallCategory]] = deque()

        # Split priority queues for DATA vs TX threads waiting on tokens so DATA
        # cooldowns/bursts never head-of-line block ORDER or TX_AUX fast-paths.
        # Elements are: (priority, tie_breaker, category, threading.Event(), enqueued_at)
        self._waiters_data: list[tuple[Any, int, FyersCallCategory, threading.Event, float]] = []
        self._waiters_tx: list[tuple[Any, int, FyersCallCategory, threading.Event, float]] = []
        # Retained empty legacy list for older diagnostic tests inspecting/setting `_waiters` directly.
        self._waiters_legacy: list[tuple[Any, int, FyersCallCategory, threading.Event, float]] = []
        self._disk_write_lock = threading.Lock()
        self._counter = itertools.count()

        # Telemetry and diagnostics counters
        self._total_requests: dict[FyersCallCategory, int] = {c: 0 for c in FyersCallCategory}
        self._total_throttled: int = 0
        self._total_throttle_seconds: float = 0.0
        self._peak_minute_count: int = 0
        self._started_at: float = _mono_epoch()

        # Daily cumulative quota tracking (resets at 00:00:00 IST)
        self._today_str: str = datetime.now(IST).strftime("%Y-%m-%d")
        self._daily_requests: int = 0
        self._daily_data_requests: int = 0
        self._daily_tx_requests: int = 0
        self._daily_by_category: dict[FyersCallCategory, int] = {c: 0 for c in FyersCallCategory}
        self._last_warn_time: float = 0.0
        self._last_dispatch_ts: float = 0.0
        self._last_tx_dispatch_ts: float = 0.0
        self._last_depth_dispatch_ts: float = 0.0
        self._last_hist_dispatch_ts: float = 0.0
        self._last_screener_dispatch_ts: float = 0.0
        self._last_macro_dispatch_ts: float = 0.0
        self._gcra_tat_data: float = 0.0
        self._gcra_tat_tx: float = 0.0
        self._in_flight_data: int = 0
        self._in_flight_tx: int = 0
        self._max_in_flight_data: int = int(os.environ.get("FYERS_MAX_IN_FLIGHT_DATA", "6") or 6)
        self._rtt_ewma_data_ms: float = 0.0
        self._rtt_baseline_data_ms: float = 0.0
        self._rtt_samples_data: int = 0
        self._rtt_ewma_chain_ms: float = 0.0
        self._rtt_baseline_chain_ms: float = 0.0
        self._rtt_samples_chain: int = 0
        self._rtt_ewma_tx_ms: float = 0.0
        self._rtt_baseline_tx_ms: float = 0.0
        self._rtt_samples_tx: int = 0
        self._cooldown_until: float = 0.0
        self._cooldown_until_tx: float = 0.0
        self._daily_429_strikes: int = 0
        self._daily_429_strikes_data: int = 0
        self._daily_429_strikes_tx: int = 0
        self._strike_events: list[dict[str, Any]] = []
        self._minute_shield_active_data: bool = False
        self._minute_shield_active_tx: bool = False
        self._aimd_scale_data: float = 1.0
        self._aimd_scale_tx: float = 1.0
        self._aimd_last_recover_data: float = 0.0
        self._aimd_last_recover_tx: float = 0.0
        self._last_429_ts: float = 0.0
        self._caller_counts: dict[str, int] = {}
        self._quota_dirty: bool = False
        self._last_disk_sync_mono: float = 0.0
        self._last_disk_mtime_ns: int = 0
        self._persist_stop_event = threading.Event()
        self._load_daily_quota()
        self._start_quota_persistence_loop()
        if not getattr(UnifiedFyersRateGate, "_atexit_registered", False):
            UnifiedFyersRateGate._atexit_registered = True
            atexit.register(
                lambda: (
                    UnifiedFyersRateGate._last_instance.flush_quota()
                    if UnifiedFyersRateGate._last_instance is not None
                    else None
                )
            )

    @property
    def _waiters(self) -> _SplitWaitersProxy:
        return _SplitWaitersProxy(self)

    @_waiters.setter
    def _waiters(self, value: Any) -> None:
        items = list(value) if value else []
        self._waiters_data.clear()
        self._waiters_tx.clear()
        self._waiters_legacy = items

    @property
    def plan(self) -> str:
        return self._plan

    @property
    def quotes_chunk_size(self) -> int:
        return self._quotes_chunk_size

    @property
    def data_socket_symbols(self) -> int:
        return self._data_socket_symbols

    @property
    def tbt_socket_symbols(self) -> int:
        return self._tbt_socket_symbols

    def recalibrate(self, plan: str = "PRIME") -> None:
        """Dynamically switch between PRIME and STANDARD operational limits."""
        plan_upper = plan.upper()
        if plan_upper not in FYERS_PLAN_PRESETS:
            raise ValueError(
                f"Unknown Fyers plan: {plan}. Supported: {list(FYERS_PLAN_PRESETS.keys())}"
            )
        preset = FYERS_PLAN_PRESETS[plan_upper]
        with self._lock:
            self._plan = plan_upper
            self._max_per_sec = preset["max_per_sec"]
            self._max_per_min = preset["max_per_min"]
            self._max_per_day = preset["max_per_day"]
            self._tx_max_per_sec = preset["tx_max_per_sec"]
            self._tx_max_per_min = preset["tx_max_per_min"]
            self._tx_max_per_day = preset["tx_max_per_day"]
            self._order_emergency_cap = preset["order_emergency_cap"]
            self._screener_daily_cap = preset["screener_daily_cap"]
            self._quotes_chunk_size = preset["quotes_chunk_size"]
            self._data_socket_symbols = preset["data_socket_symbols"]
            self._tbt_socket_symbols = preset["tbt_socket_symbols"]
            logger.info(
                f"[FyersRateGate] Recalibrated to {plan_upper}: DATA {self._max_per_sec}/s, "
                f"{self._max_per_min}/min, {self._max_per_day:,.0f}/day | TX {self._tx_max_per_sec}/s, "
                f"{self._tx_max_per_min}/min, {self._tx_max_per_day:,.0f}/day | {self._quotes_chunk_size} symbols/batch"
            )

    def reset_state(self) -> None:
        """Reset all in-memory sliding windows, waiters, and AIMD state (e.g. for test isolation)."""
        with self._lock:
            self._sliding_window.clear()
            self._sliding_window_tx.clear()
            for entry in self._waiters_data:
                entry[3].set()
            for entry in self._waiters_tx:
                entry[3].set()
            for entry in self._waiters_legacy:
                if len(entry) >= 4 and hasattr(entry[3], "set"):
                    entry[3].set()
            self._waiters_data.clear()
            self._waiters_tx.clear()
            self._waiters_legacy.clear()
            self._last_dispatch_ts = 0.0
            self._last_tx_dispatch_ts = 0.0
            self._last_depth_dispatch_ts = 0.0
            self._last_hist_dispatch_ts = 0.0
            self._last_screener_dispatch_ts = 0.0
            self._last_macro_dispatch_ts = 0.0
            self._gcra_tat_data = 0.0
            self._gcra_tat_tx = 0.0
            self._in_flight_data = 0
            self._in_flight_tx = 0
            self._rtt_ewma_data_ms = 0.0
            self._rtt_baseline_data_ms = 0.0
            self._rtt_samples_data = 0
            self._rtt_ewma_chain_ms = 0.0
            self._rtt_baseline_chain_ms = 0.0
            self._rtt_samples_chain = 0
            self._rtt_ewma_tx_ms = 0.0
            self._rtt_baseline_tx_ms = 0.0
            self._rtt_samples_tx = 0
            self._cooldown_until = 0.0
            self._cooldown_until_tx = 0.0
            self._daily_429_strikes = 0
            self._daily_429_strikes_data = 0
            self._daily_429_strikes_tx = 0
            self._strike_events.clear()
            self._minute_shield_active_data = False
            self._minute_shield_active_tx = False
            self._aimd_scale_data = 1.0
            self._aimd_scale_tx = 1.0
            self._aimd_last_recover_data = 0.0
            self._aimd_last_recover_tx = 0.0
            self._last_429_ts = 0.0
            self._counter = itertools.count()

    def notify_rate_limited(
        self,
        cooldown_sec: Optional[float] = None,
        *,
        retry_after_ms: Optional[float] = None,
        count_strike: bool = True,
        bucket: str = "DATA",
        source_reason: str = "",
    ) -> None:
        """Apply reactive AIMD backoff + full-minute reset cooldown + 3-strike pre-block shield.

        Fyers blocks accounts for the rest of the day when the per-minute limit is breached
        more than 3 times in a day. When an API returns -429 without a short server-supplied
        retry hint, default cooldown is 62.0s so the rolling 60s window clears cleanly, and
        reaching Strike 3 engages a rest-of-day non-essential minute shield.
        """
        has_explicit_hint = cooldown_sec is not None or retry_after_ms is not None
        eff = float(cooldown_sec) if cooldown_sec is not None else 62.0
        if retry_after_ms is not None:
            try:
                ms_sec = float(retry_after_ms) / 1000.0
                eff = ms_sec if cooldown_sec is None else max(eff, ms_sec)
            except (TypeError, ValueError) as exc_retry:
                logger.debug(
                    f"[FyersRateGate] Invalid retry_after_ms {retry_after_ms!r}: {exc_retry}"
                )
        # Unhinted/default SDK 429s wait at least 62s; explicit short test/retry hints stay >= 0.5s
        bounded = max(0.5 if has_explicit_hint else 62.0, min(eff, 300.0))
        bucket_norm = (bucket or "DATA").strip().upper()
        rollover_snap: Optional[tuple[Path, dict[str, Any]]] = None
        strike_snap: Optional[tuple[Path, dict[str, Any]]] = None
        with self._lock:
            rollover_snap = self._check_and_rollover_day(persist=False)
            now = _mono_epoch()
            self._last_429_ts = now
            if count_strike:
                self._daily_429_strikes += 1
                if bucket_norm == "TX":
                    self._daily_429_strikes_tx += 1
                else:
                    self._daily_429_strikes_data += 1
                self._strike_events.append(
                    {
                        "timestamp": datetime.now(IST).isoformat(),
                        "bucket": bucket_norm,
                        "reason": str(source_reason or "API_429")[:120],
                        "minute_load": (
                            len(self._sliding_window_tx)
                            if bucket_norm == "TX"
                            else len(self._sliding_window)
                        ),
                    }
                )
                if len(self._strike_events) > 20:
                    self._strike_events = self._strike_events[-20:]
                self._quota_dirty = True

            if bucket_norm == "TX":
                strikes_b = self._daily_429_strikes_tx
                if not has_explicit_hint and strikes_b >= 2:
                    bounded = max(bounded, 65.0)
                target = now + bounded
                self._aimd_scale_tx = max(0.25, self._aimd_scale_tx * 0.5)
                if strikes_b >= 2:
                    self._aimd_scale_tx = min(self._aimd_scale_tx, 0.35)
                if strikes_b >= 3:
                    self._minute_shield_active_tx = True
                self._aimd_last_recover_tx = now
                if target > self._cooldown_until_tx:
                    self._cooldown_until_tx = target
            else:
                strikes_b = self._daily_429_strikes_data
                if not has_explicit_hint and strikes_b >= 2:
                    bounded = max(bounded, 65.0)
                target = now + bounded
                self._aimd_scale_data = max(0.25, self._aimd_scale_data * 0.5)
                if strikes_b >= 2:
                    self._aimd_scale_data = min(self._aimd_scale_data, 0.35)
                if strikes_b >= 3:
                    self._minute_shield_active_data = True
                self._aimd_last_recover_data = now
                if target > self._cooldown_until:
                    self._cooldown_until = target

            if count_strike and (
                "PYTEST_CURRENT_TEST" not in os.environ
                or getattr(self, "_quota_file", _QUOTA_FILE) != _QUOTA_FILE
            ):
                strike_snap = self._snapshot_daily_quota_locked()
                self._quota_dirty = False

            if count_strike and self._daily_429_strikes >= 2:
                logger.warning(
                    "[FyersRateGate] %s 429 Strike #%d recorded (data=%d, tx=%d, cooldown=%.1fs, shield=%s). "
                    "Escalating protection to prevent Fyers >3/day rest-of-day account block.",
                    bucket_norm,
                    self._daily_429_strikes,
                    self._daily_429_strikes_data,
                    self._daily_429_strikes_tx,
                    bounded,
                    self._minute_shield_active_data
                    if bucket_norm != "TX"
                    else self._minute_shield_active_tx,
                )

        if strike_snap is not None or rollover_snap is not None:
            self._save_daily_quota()

    def reset_daily_quota(self, requests: int = 0) -> None:
        """Reset the persisted daily quota counter (e.g. after purchasing Prime)."""
        with self._lock:
            self._daily_requests = requests
            self._daily_data_requests = requests
            self._daily_tx_requests = 0
            self._daily_by_category = {c: 0 for c in FyersCallCategory}
            self._daily_429_strikes = 0
            self._daily_429_strikes_data = 0
            self._daily_429_strikes_tx = 0
            self._strike_events.clear()
            self._minute_shield_active_data = False
            self._minute_shield_active_tx = False
            self._cooldown_until = 0.0
            self._cooldown_until_tx = 0.0
            self._gcra_tat_data = 0.0
            self._gcra_tat_tx = 0.0
            self._last_429_ts = 0.0
            self._aimd_scale_data = 1.0
            self._aimd_scale_tx = 1.0
            self._quota_dirty = False
            if (
                getattr(UnifiedFyersRateGate._last_instance, "_quota_file", None)
                == self._quota_file
            ):
                UnifiedFyersRateGate._last_instance = self
            logger.info(
                f"[FyersRateGate] Daily request counter set to {requests} / {int(self._max_per_day):,}"
            )
        self._save_daily_quota()

    def _start_quota_persistence_loop(self) -> None:
        """Persist daily quota to disk every 30s in background until closed."""
        stop_event = self._persist_stop_event

        def _loop():
            while not stop_event.wait(30.0):
                try:
                    needs_flush = False
                    with self._lock:
                        if self._quota_dirty:
                            self._quota_dirty = False
                            needs_flush = True
                    if needs_flush:
                        self._save_daily_quota()
                except Exception as exc:
                    logger.debug(f"[FyersRateGate] Quota persistence background error: {exc}")

        t = threading.Thread(target=_loop, daemon=True, name="FyersRateGate-QuotaPersist")
        t.start()

    def close(self) -> None:
        """Stop the background quota persistence loop for this rate gate instance."""
        ev = getattr(self, "_persist_stop_event", None)
        if ev is not None:
            ev.set()

    def flush_quota(self) -> None:
        """Synchronously persist quota to disk if dirty (without holding _lock across disk I/O)."""
        needs_flush = False
        with self._lock:
            if self._quota_dirty:
                self._quota_dirty = False
                needs_flush = True
        if needs_flush:
            self._save_daily_quota()

    def _load_daily_quota(self) -> None:
        """Load persisted daily request count and per-tier breakdown to survive service restarts."""
        try:
            q_file = getattr(self, "_quota_file", _QUOTA_FILE)
            if q_file.exists():
                data = json.loads(q_file.read_text(encoding="utf-8"))
                if data.get("date") == self._today_str:
                    self._daily_requests = int(data.get("requests", 0))
                    raw_by_cat = data.get("by_category") or {}
                    for c in FyersCallCategory:
                        if c.name in raw_by_cat:
                            self._daily_by_category[c] = int(raw_by_cat[c.name] or 0)
                    self._daily_429_strikes = int(data.get("daily_429_strikes", 0) or 0)
                    self._daily_429_strikes_data = int(data.get("daily_429_strikes_data", 0) or 0)
                    self._daily_429_strikes_tx = int(data.get("daily_429_strikes_tx", 0) or 0)
                    raw_events = data.get("strike_events")
                    self._strike_events = (
                        [e for e in raw_events if isinstance(e, dict)][-20:]
                        if isinstance(raw_events, list)
                        else []
                    )
                    self._minute_shield_active_data = bool(
                        data.get("minute_shield_active_data", False)
                        or self._daily_429_strikes_data >= 3
                    )
                    self._minute_shield_active_tx = bool(
                        data.get("minute_shield_active_tx", False)
                        or self._daily_429_strikes_tx >= 3
                    )
                    if self._daily_429_strikes_data >= 2:
                        self._aimd_scale_data = min(self._aimd_scale_data, 0.35)
                    elif self._daily_429_strikes_data == 1:
                        self._aimd_scale_data = min(self._aimd_scale_data, 0.5)
                    if self._daily_429_strikes_tx >= 2:
                        self._aimd_scale_tx = min(self._aimd_scale_tx, 0.35)
                    elif self._daily_429_strikes_tx == 1:
                        self._aimd_scale_tx = min(self._aimd_scale_tx, 0.5)
                    now_wall = time.time()
                    now_me = _mono_epoch()
                    disk_cd_d = float(data.get("cooldown_until_wall_data") or 0.0)
                    if disk_cd_d > now_wall:
                        self._cooldown_until = max(
                            self._cooldown_until, now_me + (disk_cd_d - now_wall)
                        )
                    disk_cd_tx = float(data.get("cooldown_until_wall_tx") or 0.0)
                    if disk_cd_tx > now_wall:
                        self._cooldown_until_tx = max(
                            self._cooldown_until_tx, now_me + (disk_cd_tx - now_wall)
                        )
                    if "data_requests" in data and "tx_requests" in data:
                        self._daily_data_requests = int(data.get("data_requests", 0) or 0)
                        self._daily_tx_requests = int(data.get("tx_requests", 0) or 0)
                    else:
                        tx_sum = sum(self._daily_by_category[c] for c in _TX_CATEGORIES)
                        data_sum = sum(
                            cnt
                            for c, cnt in self._daily_by_category.items()
                            if c not in _TX_CATEGORIES
                        )
                        if (tx_sum + data_sum) > 0:
                            self._daily_tx_requests = tx_sum
                            self._daily_data_requests = data_sum
                        else:
                            self._daily_data_requests = self._daily_requests
                            self._daily_tx_requests = 0
                else:
                    self._daily_requests = 0
                    self._daily_data_requests = 0
                    self._daily_tx_requests = 0
                    self._daily_429_strikes = 0
                    self._daily_429_strikes_data = 0
                    self._daily_429_strikes_tx = 0
                    self._strike_events.clear()
                    self._minute_shield_active_data = False
                    self._minute_shield_active_tx = False
                    self._daily_by_category = {c: 0 for c in FyersCallCategory}
                    self._save_daily_quota()
        except Exception as exc:
            logger.debug("[FyersRateGate] Daily quota load error: %s", exc)
            self._daily_requests = 0
            self._daily_data_requests = 0
            self._daily_tx_requests = 0
            self._daily_429_strikes = 0
            self._daily_429_strikes_data = 0
            self._daily_429_strikes_tx = 0
            self._strike_events.clear()
            self._minute_shield_active_data = False
            self._minute_shield_active_tx = False
            self._daily_by_category = {c: 0 for c in FyersCallCategory}

    def _snapshot_daily_quota_locked(self) -> tuple[Path, dict[str, Any]]:
        """Capture quota counters into an immutable dict while _lock is held (no disk I/O)."""
        q_file = getattr(self, "_quota_file", _QUOTA_FILE)
        now_wall = time.time()
        now_me = _mono_epoch()
        rem_cd_d = max(0.0, self._cooldown_until - now_me)
        rem_cd_tx = max(0.0, self._cooldown_until_tx - now_me)
        payload = {
            "date": self._today_str,
            "requests": self._daily_requests,
            "data_requests": self._daily_data_requests,
            "tx_requests": self._daily_tx_requests,
            "daily_429_strikes": self._daily_429_strikes,
            "daily_429_strikes_data": self._daily_429_strikes_data,
            "daily_429_strikes_tx": self._daily_429_strikes_tx,
            "strike_events": list(self._strike_events[-20:]),
            "minute_shield_active_data": self._minute_shield_active_data,
            "minute_shield_active_tx": self._minute_shield_active_tx,
            "cooldown_until_wall_data": round(now_wall + rem_cd_d, 3) if rem_cd_d > 0 else 0.0,
            "cooldown_until_wall_tx": round(now_wall + rem_cd_tx, 3) if rem_cd_tx > 0 else 0.0,
            "by_category": {c.name: int(cnt) for c, cnt in self._daily_by_category.items()},
            "last_updated": datetime.now(IST).isoformat(),
        }
        return q_file, payload

    def _write_daily_quota_snapshot(self, q_file: Path, payload: dict[str, Any]) -> None:
        """Atomically persist pre-snapshotted daily quota outside self._lock."""
        disk_lock = getattr(self, "_disk_write_lock", None)
        lock_ctx = disk_lock if disk_lock is not None else threading.Lock()
        try:
            with lock_ctx:
                try:
                    from engine.storage.atomic_json import atomic_write_json

                    atomic_write_json(q_file, payload)
                except Exception:
                    q_file.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = q_file.with_name(
                        f"{q_file.name}.{os.getpid()}.{threading.get_ident()}.tmp"
                    )
                    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
                    tmp_path.replace(q_file)
        except Exception as e_suppressed:
            logger.debug(f"[market.fyers_rate_gate] Non-fatal exception suppressed: {e_suppressed}")

    def _sync_cross_process_cooldowns_locked(self, now_me: float) -> None:
        """Cheaply merge sibling-process 429 cooldowns & shields from disk (<=1 Hz, mtime-gated)."""
        q_file = getattr(self, "_quota_file", _QUOTA_FILE)
        if "PYTEST_CURRENT_TEST" in os.environ and q_file == _QUOTA_FILE:
            return
        now_mono = time.monotonic()
        if (now_mono - getattr(self, "_last_disk_sync_mono", 0.0)) < 1.0:
            return
        self._last_disk_sync_mono = now_mono
        try:
            st = q_file.stat()
        except OSError:
            return
        if st.st_mtime_ns == getattr(self, "_last_disk_mtime_ns", 0):
            return
        try:
            data = json.loads(q_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        self._last_disk_mtime_ns = st.st_mtime_ns
        if not isinstance(data, dict) or data.get("date") != self._today_str:
            return
        now_wall = time.time()
        disk_cd_d = float(data.get("cooldown_until_wall_data") or 0.0)
        if disk_cd_d > now_wall:
            self._cooldown_until = max(self._cooldown_until, now_me + (disk_cd_d - now_wall))
        disk_cd_tx = float(data.get("cooldown_until_wall_tx") or 0.0)
        if disk_cd_tx > now_wall:
            self._cooldown_until_tx = max(self._cooldown_until_tx, now_me + (disk_cd_tx - now_wall))
        self._daily_429_strikes_data = max(
            self._daily_429_strikes_data, int(data.get("daily_429_strikes_data", 0) or 0)
        )
        self._daily_429_strikes_tx = max(
            self._daily_429_strikes_tx, int(data.get("daily_429_strikes_tx", 0) or 0)
        )
        self._daily_429_strikes = max(
            self._daily_429_strikes,
            self._daily_429_strikes_data + self._daily_429_strikes_tx,
        )
        if data.get("minute_shield_active_data") or self._daily_429_strikes_data >= 3:
            self._minute_shield_active_data = True
        if data.get("minute_shield_active_tx") or self._daily_429_strikes_tx >= 3:
            self._minute_shield_active_tx = True

    def _save_daily_quota(self) -> None:
        """Atomically persist daily counters and per-tier breakdown to disk."""
        with self._lock:
            q_file, payload = self._snapshot_daily_quota_locked()
        self._write_daily_quota_snapshot(q_file, payload)

    def record_external_exhaustion(self, bucket: str = "DATA") -> None:
        """Explicitly record that Fyers returned 429 daily limit reached."""
        with self._lock:
            if (bucket or "DATA").strip().upper() == "TX":
                target_val = int(self._tx_max_per_day) + 500
                self._daily_tx_requests = max(self._daily_tx_requests, target_val)
            else:
                target_val = int(self._max_per_day) + 500
                self._daily_data_requests = max(self._daily_data_requests, target_val)
            self._daily_requests = max(
                self._daily_requests, self._daily_data_requests + self._daily_tx_requests
            )
            self._quota_dirty = False
        self._save_daily_quota()

    def _check_and_rollover_day(
        self, *, persist: bool = True
    ) -> Optional[tuple[Path, dict[str, Any]]]:
        """Rollover daily counter if calendar day in IST has changed."""
        now_day = datetime.now(IST).strftime("%Y-%m-%d")
        if now_day != self._today_str:
            self._today_str = now_day
            self._daily_requests = 0
            self._daily_data_requests = 0
            self._daily_tx_requests = 0
            self._daily_429_strikes = 0
            self._daily_429_strikes_data = 0
            self._daily_429_strikes_tx = 0
            self._strike_events.clear()
            self._minute_shield_active_data = False
            self._minute_shield_active_tx = False
            self._aimd_scale_data = 1.0
            self._aimd_scale_tx = 1.0
            self._last_429_ts = 0.0
            self._daily_by_category = {c: 0 for c in FyersCallCategory}
            if (
                getattr(UnifiedFyersRateGate._last_instance, "_quota_file", None)
                == self._quota_file
            ):
                UnifiedFyersRateGate._last_instance = self
            logger.info(
                "[FyersRateGate] Daily request counter reset for new calendar session: %s", now_day
            )
            if persist:
                self._quota_dirty = False
                return self._snapshot_daily_quota_locked()
            self._quota_dirty = True
        return None

    def _purge_stale_timestamps(self, now: float) -> None:
        """Evict records older than 60.0 seconds from Data and Transaction sliding windows."""
        cutoff = now - 60.0
        while self._sliding_window and self._sliding_window[0][0] < cutoff:
            self._sliding_window.popleft()
        while self._sliding_window_tx and self._sliding_window_tx[0][0] < cutoff:
            self._sliding_window_tx.popleft()

    def _maybe_recover_aimd_locked(self, now: float, *, is_tx: bool) -> None:
        """Additive AIMD recovery capped strictly below full rate after daily 429 strikes."""
        if is_tx:
            cap_tx = (
                1.0
                if self._daily_429_strikes_tx == 0
                else (0.80 if self._daily_429_strikes_tx == 1 else 0.55)
            )
            if self._aimd_scale_tx < cap_tx and now >= self._cooldown_until_tx:
                if (now - self._aimd_last_recover_tx) >= 30.0:
                    self._aimd_scale_tx = min(cap_tx, self._aimd_scale_tx + 0.1)
                    self._aimd_last_recover_tx = now
        else:
            cap_data = (
                1.0
                if self._daily_429_strikes_data == 0
                else (0.80 if self._daily_429_strikes_data == 1 else 0.55)
            )
            if self._aimd_scale_data < cap_data and now >= self._cooldown_until:
                if (now - self._aimd_last_recover_data) >= 30.0:
                    self._aimd_scale_data = min(cap_data, self._aimd_scale_data + 0.1)
                    self._aimd_last_recover_data = now

    def _effective_rtt_congestion_ratio_locked(self, *, is_tx: bool = False) -> float:
        """Compute EWMA/baseline RTT congestion ratio once >=5 RTT samples exist."""
        samples = self._rtt_samples_tx if is_tx else self._rtt_samples_data
        ewma = self._rtt_ewma_tx_ms if is_tx else self._rtt_ewma_data_ms
        baseline = self._rtt_baseline_tx_ms if is_tx else self._rtt_baseline_data_ms
        if samples < 5 or ewma <= 180.0 or baseline <= 0.0:
            return 1.0
        return max(1.0, ewma / max(baseline, 50.0))

    def _effective_max_in_flight_data_locked(self, now: float) -> int:
        """Dynamically narrow allowed concurrent Fyers DATA sockets when congested or slow."""
        base_cap = max(2, int(self._max_in_flight_data))
        data_min_ratio = len(self._sliding_window) / max(self._max_per_min, 1.0)
        rtt_ratio = self._effective_rtt_congestion_ratio_locked(is_tx=False)
        if rtt_ratio >= 4.0 or self._daily_429_strikes_data >= 2 or data_min_ratio >= 0.78:
            return min(base_cap, 2)
        if rtt_ratio >= 2.5 or self._aimd_scale_data < 0.8 or data_min_ratio >= 0.55:
            return min(base_cap, 3)
        return base_cap

    def begin_inflight(
        self,
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        timeout: float = 3.0,
    ) -> bool:
        """Reserve a concurrent socket slot to prevent RTT jitter from causing server-side arrival bursts."""
        is_tx = _is_tx_category(category)
        if is_tx:
            with self._lock:
                self._in_flight_tx += 1
            return True
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            with self._cond:
                now = _mono_epoch()
                cap = self._effective_max_in_flight_data_locked(now)
                if category == FyersCallCategory.URGENT_QUOTE:
                    cap = max(cap, self._max_in_flight_data)
                if self._in_flight_data < cap:
                    self._in_flight_data += 1
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return False
                self._cond.wait(timeout=min(rem, 0.15))

    def end_inflight(
        self,
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        rtt_ms: Optional[float] = None,
        *,
        success: bool = True,
    ) -> None:
        """Release an active socket slot and feed response RTT into congestion telemetry."""
        is_tx = _is_tx_category(category)
        is_chain = category == FyersCallCategory.DEPTH_CHAIN
        with self._cond:
            if is_tx:
                if self._in_flight_tx > 0:
                    self._in_flight_tx -= 1
            else:
                if self._in_flight_data > 0:
                    self._in_flight_data -= 1
            if rtt_ms is not None:
                self._record_rtt_locked(rtt_ms, is_tx=is_tx, is_chain=is_chain, success=success)
            self._cond.notify_all()

    def _record_rtt_locked(
        self,
        rtt_ms: float,
        *,
        is_tx: bool,
        is_chain: bool = False,
        success: bool = True,
    ) -> None:
        """Update bounded EWMA RTT and slow-drifting baseline per payload class."""
        try:
            sample = max(5.0, min(float(rtt_ms), 15_000.0))
        except (TypeError, ValueError):
            return
        alpha = 0.20
        if is_tx:
            self._rtt_samples_tx += 1
            self._rtt_ewma_tx_ms = (
                sample
                if self._rtt_samples_tx == 1
                else (alpha * sample + (1.0 - alpha) * self._rtt_ewma_tx_ms)
            )
            if self._rtt_baseline_tx_ms <= 0.0:
                self._rtt_baseline_tx_ms = sample
            elif success and sample < self._rtt_baseline_tx_ms:
                self._rtt_baseline_tx_ms = 0.25 * sample + 0.75 * self._rtt_baseline_tx_ms
            else:
                self._rtt_baseline_tx_ms = 0.02 * sample + 0.98 * self._rtt_baseline_tx_ms
        elif is_chain:
            # Heavy multi-strike option-chain payloads (~400-600ms normal) are tracked separately
            # so they do not falsely skew lightweight quote/history congestion ratio.
            self._rtt_samples_chain += 1
            self._rtt_ewma_chain_ms = (
                sample
                if self._rtt_samples_chain == 1
                else (alpha * sample + (1.0 - alpha) * self._rtt_ewma_chain_ms)
            )
            if self._rtt_baseline_chain_ms <= 0.0:
                self._rtt_baseline_chain_ms = sample
            elif success and sample < self._rtt_baseline_chain_ms:
                self._rtt_baseline_chain_ms = 0.25 * sample + 0.75 * self._rtt_baseline_chain_ms
            else:
                self._rtt_baseline_chain_ms = 0.02 * sample + 0.98 * self._rtt_baseline_chain_ms
        else:
            self._rtt_samples_data += 1
            self._rtt_ewma_data_ms = (
                sample
                if self._rtt_samples_data == 1
                else (alpha * sample + (1.0 - alpha) * self._rtt_ewma_data_ms)
            )
            if self._rtt_baseline_data_ms <= 0.0:
                self._rtt_baseline_data_ms = sample
            elif success and sample < self._rtt_baseline_data_ms:
                self._rtt_baseline_data_ms = 0.25 * sample + 0.75 * self._rtt_baseline_data_ms
            else:
                self._rtt_baseline_data_ms = 0.02 * sample + 0.98 * self._rtt_baseline_data_ms

    def record_completion(
        self,
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        rtt_ms: Optional[float] = None,
        *,
        success: bool = True,
    ) -> None:
        """Record observed request RTT without requiring begin_inflight/end_inflight pairing."""
        if rtt_ms is None:
            return
        with self._lock:
            self._record_rtt_locked(
                rtt_ms,
                is_tx=_is_tx_category(category),
                is_chain=(category == FyersCallCategory.DEPTH_CHAIN),
                success=success,
            )

    @contextmanager
    def lease(
        self,
        category: FyersCallCategory = FyersCallCategory.SCANNER_QUOTE,
        timeout: Optional[float] = None,
    ) -> Iterator[bool]:
        """Acquire rate permit + bounded in-flight slot and automatically record RTT on exit."""
        if not self.acquire(category=category, timeout=timeout):
            yield False
            return
        inflight_taken = self.begin_inflight(
            category=category,
            timeout=1.5 if timeout is None else min(1.5, float(timeout)),
        )
        t0 = time.perf_counter()
        ok = True
        try:
            yield True
        except Exception:
            ok = False
            raise
        finally:
            rtt_ms = (time.perf_counter() - t0) * 1000.0
            if inflight_taken:
                self.end_inflight(category=category, rtt_ms=rtt_ms, success=ok)
            else:
                self.record_completion(category=category, rtt_ms=rtt_ms, success=ok)

    def _record_grant_locked(
        self,
        category: FyersCallCategory,
        now: float,
        start_wait: float,
        *,
        from_waiter: bool = False,
    ) -> None:
        """Record a granted permit into the appropriate independent bucket and update GCRA TAT."""
        is_tx = _is_tx_category(category)
        self._maybe_recover_aimd_locked(now, is_tx=is_tx)
        if is_tx:
            self._sliding_window_tx.append((now, category))
            self._last_tx_dispatch_ts = now
            tx_interval = 1.0 / max(1.0, self._tx_max_per_sec * self._aimd_scale_tx)
            self._gcra_tat_tx = max(self._gcra_tat_tx, now) + tx_interval
            self._daily_tx_requests += 1
        else:
            self._sliding_window.append((now, category))
            self._last_dispatch_ts = now
            eff_sec = max(1.0, self._max_per_sec * self._aimd_scale_data)
            gcra_interval = (1.0 / eff_sec) * (1.05 if eff_sec >= 5.0 else 1.0)
            rtt_ratio = self._effective_rtt_congestion_ratio_locked(is_tx=False)
            if rtt_ratio >= 4.0:
                gcra_interval *= 2.0
            elif rtt_ratio >= 2.5:
                gcra_interval *= 1.5
            self._gcra_tat_data = max(self._gcra_tat_data, now) + gcra_interval
            self._daily_data_requests += 1
            if category == FyersCallCategory.DEPTH_CHAIN:
                self._last_depth_dispatch_ts = now
                self._last_macro_dispatch_ts = now
            elif category == FyersCallCategory.HISTORICAL:
                self._last_hist_dispatch_ts = now
                self._last_macro_dispatch_ts = now
            elif category == FyersCallCategory.SCREENER:
                self._last_screener_dispatch_ts = now
                self._last_macro_dispatch_ts = now

        self._total_requests[category] += 1
        self._daily_requests += 1
        self._daily_by_category[category] += 1
        self._quota_dirty = True
        if from_waiter:
            self._total_throttle_seconds += max(0.0, now - start_wait)
        peak_now = max(len(self._sliding_window), len(self._sliding_window_tx))
        if peak_now > self._peak_minute_count:
            self._peak_minute_count = peak_now

    def _calculate_sleep_needed(
        self,
        now: float,
        category: Optional[FyersCallCategory] = None,
        *,
        include_waiters: bool = True,
        action_priority: Optional[int] = None,
    ) -> float:
        """Calculate minimum sleep needed across independent DATA vs TX buckets with AIMD scaling."""
        is_tx = _is_tx_category(category)
        aimd_scale = self._aimd_scale_tx if is_tx else self._aimd_scale_data
        if category == FyersCallCategory.ORDER:
            base_per_sec = min(SEBI_SAFE_OPS_CEILING, self._tx_max_per_sec)
        else:
            base_per_sec = self._tx_max_per_sec if is_tx else self._max_per_sec
        base_per_min = self._tx_max_per_min if is_tx else self._max_per_min
        eff_per_sec = max(1.0, base_per_sec * aimd_scale) if aimd_scale < 1.0 else base_per_sec
        eff_per_min = max(3.0, base_per_min * aimd_scale) if aimd_scale < 1.0 else base_per_min

        if is_tx:
            bucket_window = sorted(
                list(self._sliding_window_tx)
                + [item for item in self._sliding_window if _is_tx_category(item[1])],
                key=lambda x: x[0],
            )
            min_interval = 0.02 if aimd_scale >= 1.0 else (0.12 / max(0.25, aimd_scale))
            if self._last_tx_dispatch_ts > now:
                self._last_tx_dispatch_ts = now
            time_since_last = max(0.0, now - self._last_tx_dispatch_ts)
        else:
            bucket_window = [item for item in self._sliding_window if not _is_tx_category(item[1])]
            base_interval = 1.0 / max(eff_per_sec, 1.0)
            # 5% anti-burst cushion on high-throughput DATA buckets (e.g. 8/s -> ~131ms)
            min_interval = base_interval * 1.05 if eff_per_sec >= 5.0 else base_interval
            if self._last_dispatch_ts > now:
                self._last_dispatch_ts = now
            time_since_last = max(0.0, now - self._last_dispatch_ts)

        sleep_sec = max(0.0, min_interval - time_since_last)

        # 1a. GCRA virtual arrival check + Vegas RTT dilation for DATA bucket
        if not is_tx:
            if self._gcra_tat_data > now + 60.0:
                self._gcra_tat_data = now
            burst_tol = (
                min_interval * 1.25
                if category == FyersCallCategory.URGENT_QUOTE
                else (min_interval * 0.5 if category == FyersCallCategory.SCANNER_QUOTE else 0.0)
            )
            gcra_wait = self._gcra_tat_data - now - burst_tol
            if gcra_wait > sleep_sec:
                sleep_sec = gcra_wait

        _eff_order_prio = (
            int(action_priority) if action_priority is not None else int(OrderActionPriority.ENTRY)
        )
        _is_urgent_order_action = category == FyersCallCategory.ORDER and _eff_order_prio < int(
            OrderActionPriority.ENTRY
        )
        if is_tx and self._cooldown_until_tx > now and not _is_urgent_order_action:
            sleep_sec = max(sleep_sec, self._cooldown_until_tx - now)
        elif not is_tx and self._cooldown_until > now:
            sleep_sec = max(sleep_sec, self._cooldown_until - now)

        # 1b. Adaptive DEPTH_CHAIN pacing (5/s on healthy Prime vs 2/s under Standard/AIMD throttle)
        if category == FyersCallCategory.DEPTH_CHAIN:
            base_depth_spacing = (
                0.20 if self._plan == "PRIME" and self._max_per_sec >= 8.0 else 0.40
            )
            depth_spacing = base_depth_spacing / max(0.25, aimd_scale)
            last_depth = self._last_depth_dispatch_ts
            if last_depth > now:
                self._last_depth_dispatch_ts = now
                last_depth = now
            sleep_sec = max(sleep_sec, depth_spacing - max(0.0, now - last_depth))

            depth_cap = 4 if (self._plan == "PRIME" and aimd_scale >= 0.9) else 2
            depth_sec_cutoff = now - 1.0
            recent_depth = [
                t
                for t, c in self._sliding_window
                if c == FyersCallCategory.DEPTH_CHAIN and t >= depth_sec_cutoff
            ]
            if len(recent_depth) >= depth_cap:
                oldest_depth = min(now, recent_depth[0])
                sleep_sec = max(sleep_sec, 1.0 - (now - oldest_depth) + 0.01)

        # 1c. Dedicated pacing for HISTORICAL (0.35s base inter-request spacing, AIMD-scaled on 429)
        if category == FyersCallCategory.HISTORICAL:
            hist_spacing = 0.35 / max(0.25, aimd_scale)
            last_hist = self._last_hist_dispatch_ts
            if last_hist > now:
                self._last_hist_dispatch_ts = now
                last_hist = now
            sleep_sec = max(sleep_sec, hist_spacing - max(0.0, now - last_hist))

            hist_cap = 3 if aimd_scale >= 0.8 else 1
            hist_sec_cutoff = now - 1.0
            recent_hist = [
                t
                for t, c in self._sliding_window
                if c == FyersCallCategory.HISTORICAL and t >= hist_sec_cutoff
            ]
            if len(recent_hist) >= hist_cap:
                oldest_hist = min(now, recent_hist[0])
                sleep_sec = max(sleep_sec, 1.0 - (now - oldest_hist) + 0.01)

        # 1d. SCREENER + Macro Conveyor stagger across heavy categories to prevent server-edge piling
        if category == FyersCallCategory.SCREENER:
            data_min_ratio_pre = len(bucket_window) / max(eff_per_min, 1.0)
            base_scr_spacing = 0.35 if data_min_ratio_pre < 0.45 else 1.25
            scr_spacing = base_scr_spacing / max(0.25, aimd_scale)
            last_scr = self._last_screener_dispatch_ts
            if last_scr > now:
                self._last_screener_dispatch_ts = now
                last_scr = now
            sleep_sec = max(sleep_sec, scr_spacing - max(0.0, now - last_scr))

        if category in _MACRO_DATA_CATEGORIES and self._plan == "PRIME" and eff_per_sec >= 5.0:
            last_macro = self._last_macro_dispatch_ts
            if last_macro > now:
                self._last_macro_dispatch_ts = now
                last_macro = now
            macro_stagger = 0.14 if aimd_scale >= 0.9 else 0.28
            sleep_sec = max(sleep_sec, macro_stagger - max(0.0, now - last_macro))

        # 2. Check 1-second rolling window for target bucket + non-starving IP anti-burst cap
        sec_cutoff = now - 1.0
        if category == FyersCallCategory.ORDER:
            recent_sec = [
                t for t, c in bucket_window if t >= sec_cutoff and c == FyersCallCategory.ORDER
            ]
        else:
            recent_sec = [t for t, _ in bucket_window if t >= sec_cutoff]
        if len(recent_sec) >= eff_per_sec:
            oldest_in_sec = min(now, recent_sec[0])
            sleep_sec = max(sleep_sec, 1.0 - (now - oldest_in_sec) + 0.005)
        if not is_tx and eff_per_sec >= 5.0:
            # Keep total DATA + TX strictly below Fyers 10 req/s wire burst without starving DATA on 1 TX call
            combined_cap = min(9.0, max(eff_per_sec, 9.0) if eff_per_sec >= 8.0 else eff_per_sec)
            combined_sec = sorted(
                [t for t, _ in self._sliding_window if t >= sec_cutoff]
                + [t for t, _ in self._sliding_window_tx if t >= sec_cutoff]
            )
            if len(combined_sec) >= combined_cap:
                oldest_comb = min(now, combined_sec[0])
                sleep_sec = max(sleep_sec, 1.0 - (now - oldest_comb) + 0.005)

        # 3. Check 60-second rolling window (including queued waiters in the same bucket)
        # Reserve 22% priority headroom on Prime/production DATA plans (>= 50/min) for URGENT_QUOTE + index flow,
        # and prevent low-priority SCREENER bursts from consuming more than 35% of the minute budget.
        cat_min_cap = eff_per_min
        if not is_tx and eff_per_min >= 50.0:
            if category == FyersCallCategory.SCREENER:
                cat_min_cap = max(5.0, eff_per_min * 0.35)
            elif category in (
                FyersCallCategory.HISTORICAL,
                FyersCallCategory.DEPTH_CHAIN,
                FyersCallCategory.DATA_AUX,
            ):
                cat_min_cap = max(10.0, eff_per_min * 0.78)
            elif category == FyersCallCategory.SCANNER_QUOTE:
                cat_min_cap = max(15.0, eff_per_min * 0.90)

        bucket_waiters = self._waiters_tx if is_tx else self._waiters_data
        waiter_load = (
            len(bucket_waiters)
            + sum(
                1
                for w in self._waiters_legacy
                if _is_tx_category(_extract_waiter_category(w)) == is_tx
            )
            if include_waiters
            else 0
        )
        effective_min_load = len(bucket_window) + waiter_load
        if effective_min_load >= cat_min_cap:
            oldest_in_min = min(now, bucket_window[0][0]) if bucket_window else now
            sleep_sec = max(sleep_sec, 60.0 - (now - oldest_in_min) + 0.02)

        sleep_sec = max(0.0, min(sleep_sec, 60.0))
        if sleep_sec > 0.0:
            import random

            sleep_sec += random.uniform(0.002, 0.006)
        return sleep_sec

    def _should_shed_category_locked(
        self, category: FyersCallCategory, now: float
    ) -> Optional[str]:
        """Return rejection reason if daily quota, Standard screener cap, or 429 strike shield sheds work."""
        # Daily bucket exhaustion checks (independent DATA vs TX caps per Fyers plan)
        if category == FyersCallCategory.ORDER:
            if self._daily_tx_requests >= self._order_emergency_cap:
                return "ORDER_EMERGENCY_CAP"
            return None

        if category == FyersCallCategory.TX_AUX:
            if self._minute_shield_active_tx or self._daily_429_strikes_tx >= 3:
                return "TX_STRIKE_3_MINUTE_SHIELD"
            if self._daily_429_strikes_tx >= 2:
                return "WATERMARK_SHED_TX_STRIKE2"
            if self._tx_max_per_day >= 100.0 and self._daily_tx_requests >= (
                self._tx_max_per_day * 0.90
            ):
                return "TX_AUX_SOFT_CAP"
            return None

        if self._daily_data_requests >= self._max_per_day:
            return "DATA_DAILY_QUOTA_EXHAUSTED"

        # Fyers Standard plan strictly limits Screeners to 50 req/day
        if (
            category == FyersCallCategory.SCREENER
            and self._screener_daily_cap is not None
            and not self._has_explicit_limits
            and self._daily_by_category.get(FyersCallCategory.SCREENER, 0)
            >= int(self._screener_daily_cap)
        ):
            return "STANDARD_SCREENER_DAILY_CAP"

        # Strike 3+ pre-block shield: Fyers blocks accounts for rest of day after >3 per-minute breaches.
        # Reserve emergency survival bandwidth ONLY for URGENT_QUOTE (in-flight SL/TP guardian).
        if (
            self._minute_shield_active_data or self._daily_429_strikes_data >= 3
        ) and category != FyersCallCategory.URGENT_QUOTE:
            return "DATA_STRIKE_3_MINUTE_SHIELD"

        # Strike 2 protection: immediately shed non-critical background categories so a 3rd breach never occurs
        if self._daily_429_strikes_data >= 2 and category in (
            FyersCallCategory.HISTORICAL,
            FyersCallCategory.SCANNER_QUOTE,
            FyersCallCategory.SCREENER,
            FyersCallCategory.DATA_AUX,
        ):
            return "WATERMARK_SHED_429_STRIKE2"

        # Soft priority watermark shedding under severe minute load (preserves ORDER/URGENT_QUOTE headroom)
        if self._max_per_min >= 40.0 and category in (
            FyersCallCategory.HISTORICAL,
            FyersCallCategory.SCANNER_QUOTE,
            FyersCallCategory.SCREENER,
            FyersCallCategory.DATA_AUX,
        ):
            data_min_ratio = len(self._sliding_window) / max(self._max_per_min, 1.0)
            in_recent_429 = (self._aimd_scale_data < 0.75) and ((now - self._last_429_ts) < 120.0)
            if category in (
                FyersCallCategory.HISTORICAL,
                FyersCallCategory.SCREENER,
                FyersCallCategory.DATA_AUX,
            ) and (data_min_ratio >= 0.80 or (in_recent_429 and data_min_ratio >= 0.45)):
                return "WATERMARK_SHED_HISTORICAL"
            if category == FyersCallCategory.SCANNER_QUOTE and data_min_ratio >= 0.92:
                return "WATERMARK_SHED_SCANNER"
        return None

    def acquire(
        self,
        category: FyersCallCategory = FyersCallCategory.ORDER,
        timeout: Optional[float] = None,
        *,
        action_priority: Optional[OrderActionPriority] = None,
        caller: Optional[str] = None,
    ) -> bool:
        """
        Acquire permission to dispatch a Fyers API request.
        Blocks until capacity is available under independent DATA/TX sliding windows with AIMD recovery.
        """
        if _ENABLE_CALLER_TRACKING:
            import sys

            try:
                frame = sys._getframe(1)
                relevant: list[str] = []
                depth = 0
                while frame is not None and depth < 14 and len(relevant) < 3:
                    code = frame.f_code
                    fname = code.co_filename
                    if "fyers_rate_gate" not in fname and "threading" not in fname:
                        relevant.append(
                            f"{os.path.basename(fname)}:{frame.f_lineno} ({code.co_name})"
                        )
                    frame = frame.f_back
                    depth += 1
                if relevant:
                    c_key = f"{category.name}:{' <- '.join(relevant)}"
                    with self._lock:
                        if c_key in self._caller_counts or len(self._caller_counts) < 500:
                            self._caller_counts[c_key] = self._caller_counts.get(c_key, 0) + 1
            except Exception as e_ct:
                logger.debug(f"[market.fyers_rate_gate] Caller tracking skipped: {e_ct}")
        else:
            c_key = f"{category.name}:{caller or 'direct'}"
            with self._lock:
                if c_key in self._caller_counts or len(self._caller_counts) < 500:
                    self._caller_counts[c_key] = self._caller_counts.get(c_key, 0) + 1

        # Cooperate with scanner worker-pool monotonic deadlines so timed-out threads exit immediately
        if category not in (FyersCallCategory.ORDER, FyersCallCategory.URGENT_QUOTE):
            budget_dl = get_thread_rate_deadline()
            if budget_dl is not None:
                budget_rem = budget_dl - time.monotonic()
                if budget_rem <= 0.25:
                    return False
                cap_timeout = max(0.2, budget_rem - 0.35)
                timeout = cap_timeout if timeout is None else min(timeout, cap_timeout)

        event = threading.Event()
        start_wait = _mono_epoch()
        start_mono = time.monotonic()
        tie_breaker = next(self._counter)
        sub_prio = (
            int(action_priority if action_priority is not None else OrderActionPriority.ENTRY)
            if category == FyersCallCategory.ORDER
            else 0
        )
        waiter_entry = ((int(category), sub_prio), tie_breaker, category, event, start_wait)

        is_tx = _is_tx_category(category)
        rollover_snap: Optional[tuple[Path, dict[str, Any]]] = None
        shed_reason: Optional[str] = None
        fast_granted = False
        with self._lock:
            rollover_snap = self._check_and_rollover_day(persist=True)
            now = start_wait
            self._sync_cross_process_cooldowns_locked(now)
            self._purge_stale_timestamps(now)

            shed_reason = self._should_shed_category_locked(category, now)
            if shed_reason == "DATA_DAILY_QUOTA_EXHAUSTED":
                now_w = _mono_epoch()
                if now_w - self._last_warn_time > 60.0:
                    self._last_warn_time = now_w
                    logger.warning(
                        "[FyersRateGate] Daily DATA soft quota reached (%d/%d reqs). Rejecting %s "
                        "to preserve remaining budget.",
                        self._daily_data_requests,
                        int(self._max_per_day),
                        category.name,
                    )
            elif shed_reason == "ORDER_EMERGENCY_CAP":
                logger.critical(
                    "[FyersRateGate] Fyers daily emergency order budget reached (%d/%d reqs). "
                    "Halting order dispatch to avoid broker freeze.",
                    self._daily_tx_requests,
                    int(self._order_emergency_cap),
                )
            elif shed_reason is None:
                bucket_heap = self._waiters_tx if is_tx else self._waiters_data
                # Immediate fast-path grant when target bucket queue is empty and no delay needed
                sleep_needed = self._calculate_sleep_needed(
                    now, category=category, action_priority=sub_prio
                )
                if (
                    not bucket_heap
                    and not any(
                        _is_tx_category(_extract_waiter_category(w)) == is_tx
                        for w in self._waiters_legacy
                    )
                    and sleep_needed <= 0.0
                ):
                    self._record_grant_locked(category, now, start_wait, from_waiter=False)
                    fast_granted = True
                else:
                    heapq.heappush(bucket_heap, waiter_entry)
                    self._total_throttled += 1

        if rollover_snap is not None:
            self._save_daily_quota()
        if shed_reason is not None:
            return False
        if fast_granted:
            return True

        if timeout is None:
            if category in (FyersCallCategory.ORDER, FyersCallCategory.URGENT_QUOTE):
                timeout = 5.0
            elif category == FyersCallCategory.HISTORICAL:
                timeout = 30.0
            elif category == FyersCallCategory.DEPTH_CHAIN:
                timeout = 4.5
            else:
                timeout = 8.0

        deadline_mono = start_mono + timeout
        acquired = False

        try:
            while True:
                with self._lock:
                    bucket_heap = self._waiters_tx if is_tx else self._waiters_data
                    now = _mono_epoch()
                    self._purge_stale_timestamps(now)

                    # Anti-starvation priority aging (skip scan if bucket queue length <= 1)
                    if len(bucket_heap) > 1:
                        needs_aging = False
                        for entry in bucket_heap:
                            cat = _extract_waiter_category(entry)
                            enq_t = entry[4] if len(entry) >= 5 else now
                            if cat not in (None, FyersCallCategory.ORDER) and (now - enq_t) >= 2.5:
                                target_tier = max(1, int(cat) - int((now - enq_t) // 2.5))
                                cur_tier = (
                                    entry[0][0] if isinstance(entry[0], tuple) else int(entry[0])
                                )
                                if target_tier != cur_tier:
                                    needs_aging = True
                                    break
                        if needs_aging:
                            aged_waiters = []
                            for entry in bucket_heap:
                                prio, tb, cat, evt = entry[0], entry[1], entry[2], entry[3]
                                enq_t = entry[4] if len(entry) >= 5 else now
                                if cat != FyersCallCategory.ORDER:
                                    aging_boost = int(max(0.0, now - enq_t) // 2.5)
                                    prio = (max(1, int(cat) - aging_boost), 0)
                                aged_waiters.append((prio, tb, cat, evt, enq_t))
                            if is_tx:
                                self._waiters_tx = aged_waiters
                                bucket_heap = self._waiters_tx
                            else:
                                self._waiters_data = aged_waiters
                                bucket_heap = self._waiters_data
                            heapq.heapify(bucket_heap)

                    if bucket_heap and bucket_heap[0][1] == tie_breaker:
                        waiter_cat = bucket_heap[0][2]
                        waiter_prio = bucket_heap[0][0]
                        _w_sub_prio = (
                            int(waiter_prio[1])
                            if isinstance(waiter_prio, tuple) and len(waiter_prio) >= 2
                            else None
                        )
                        sleep_needed = self._calculate_sleep_needed(
                            now,
                            category=waiter_cat,
                            include_waiters=False,
                            action_priority=_w_sub_prio,
                        )
                        if sleep_needed <= 0.0:
                            heapq.heappop(bucket_heap)
                            self._record_grant_locked(category, now, start_wait, from_waiter=True)
                            if bucket_heap:
                                bucket_heap[0][3].set()
                            acquired = True
                            return True
                        sleep_to_use = sleep_needed
                    else:
                        head_cat = bucket_heap[0][2] if bucket_heap else category
                        head_prio = bucket_heap[0][0] if bucket_heap else None
                        _h_sub_prio = (
                            int(head_prio[1])
                            if isinstance(head_prio, tuple) and len(head_prio) >= 2
                            else None
                        )
                        head_sleep = self._calculate_sleep_needed(
                            now,
                            category=head_cat,
                            include_waiters=False,
                            action_priority=_h_sub_prio,
                        )
                        sleep_to_use = max(0.02, min(0.25, head_sleep + 0.02))

                    remaining = deadline_mono - time.monotonic()
                    if remaining <= 0:
                        return False
                    sleep_to_use = min(sleep_to_use, remaining)
                    event.clear()
                    safe_sleep = max(0.0, min(sleep_to_use, 60.0))

                event.wait(timeout=safe_sleep)
        finally:
            if not acquired:
                with self._lock:
                    bucket_heap = self._waiters_tx if is_tx else self._waiters_data
                    if any(w[1] == tie_breaker for w in bucket_heap):
                        filtered = [w for w in bucket_heap if w[1] != tie_breaker]
                        if is_tx:
                            self._waiters_tx = filtered
                            bucket_heap = self._waiters_tx
                        else:
                            self._waiters_data = filtered
                            bucket_heap = self._waiters_data
                        heapq.heapify(bucket_heap)
                        if bucket_heap:
                            bucket_heap[0][3].set()

    def get_diagnostics(self) -> dict[str, Any]:
        """Return real-time usage telemetry, independent bucket headroom, and AIMD status."""
        with self._lock:
            now = _mono_epoch()
            self._purge_stale_timestamps(now)
            sec_cutoff = now - 1.0

            data_reqs_sec = sum(1 for t, _ in self._sliding_window if t >= sec_cutoff)
            data_reqs_min = len(self._sliding_window)
            tx_reqs_sec = sum(1 for t, _ in self._sliding_window_tx if t >= sec_cutoff)
            tx_reqs_min = len(self._sliding_window_tx)
            reqs_last_sec = data_reqs_sec + tx_reqs_sec
            reqs_last_min = data_reqs_min + tx_reqs_min

            by_category_last_min: dict[str, int] = {c.name: 0 for c in FyersCallCategory}
            for _, cat in self._sliding_window:
                by_category_last_min[cat.name] += 1
            for _, cat in self._sliding_window_tx:
                by_category_last_min[cat.name] += 1

            by_category_total: dict[str, int] = {
                cat.name: cnt for cat, cnt in self._total_requests.items()
            }

            remaining_sec_tokens = max(0.0, self._max_per_sec - reqs_last_sec)
            remaining_min_tokens = max(0.0, self._max_per_min - reqs_last_min)
            data_util = (data_reqs_min / max(self._max_per_min, 1.0)) * 100.0
            tx_util = (tx_reqs_min / max(self._tx_max_per_min, 1.0)) * 100.0
            utilization_pct = round(max(data_util, tx_util), 1)

            waiting_by_tier: dict[str, int] = {c.name: 0 for c in FyersCallCategory}
            for entry in itertools.chain(
                self._waiters_data, self._waiters_tx, self._waiters_legacy
            ):
                cat = _extract_waiter_category(entry)
                if cat is not None:
                    waiting_by_tier[cat.name] += 1

            daily_by_cat: dict[str, int] = {
                cat.name: cnt for cat, cnt in self._daily_by_category.items()
            }
            daily_remaining = max(0, int(self._max_per_day - self._daily_requests))
            is_daily_exhausted = bool(self._daily_data_requests >= self._max_per_day)
            minute_shield_active = bool(
                self._minute_shield_active_data
                or self._minute_shield_active_tx
                or self._daily_429_strikes_data >= 3
                or self._daily_429_strikes_tx >= 3
            )
            max_bucket_strikes = max(self._daily_429_strikes_data, self._daily_429_strikes_tx)
            block_risk = (
                "SHIELDED"
                if minute_shield_active
                else (
                    "CRITICAL_1_AWAY"
                    if max_bucket_strikes == 2
                    else ("ELEVATED" if max_bucket_strikes == 1 else "SAFE")
                )
            )
            rtt_ratio = round(self._effective_rtt_congestion_ratio_locked(is_tx=False), 2)
            max_inflight_eff = self._effective_max_in_flight_data_locked(now)
            active_cooldown = self._cooldown_until > now or self._cooldown_until_tx > now
            if minute_shield_active or max_bucket_strikes >= 2 or data_util >= 85.0:
                congestion_tier = "RED"
                cadence_mult = 3.0
            elif active_cooldown or rtt_ratio >= 3.5 or data_util >= 70.0:
                congestion_tier = "ORANGE"
                cadence_mult = 2.2
            elif data_util >= 55.0 or rtt_ratio >= 2.5 or self._aimd_scale_data < 1.0:
                congestion_tier = "YELLOW"
                cadence_mult = 1.5
            else:
                congestion_tier = "GREEN"
                cadence_mult = 1.0

            return {
                "plan": self._plan,
                "quotes_chunk_size": self._quotes_chunk_size,
                "data_socket_symbols": self._data_socket_symbols,
                "tbt_socket_symbols": self._tbt_socket_symbols,
                "max_per_sec": self._max_per_sec,
                "max_per_min": self._max_per_min,
                "max_per_day": self._max_per_day,
                "tx_max_per_sec": self._tx_max_per_sec,
                "tx_max_per_min": self._tx_max_per_min,
                "tx_max_per_day": self._tx_max_per_day,
                "screener_daily_cap": self._screener_daily_cap,
                "daily_requests": self._daily_requests,
                "daily_data_requests": self._daily_data_requests,
                "daily_tx_requests": self._daily_tx_requests,
                "daily_429_strikes": self._daily_429_strikes,
                "daily_429_strikes_data": self._daily_429_strikes_data,
                "daily_429_strikes_tx": self._daily_429_strikes_tx,
                "strike_events": list(self._strike_events[-10:]),
                "minute_shield_active": minute_shield_active,
                "rest_of_day_block_risk": block_risk,
                "aimd_scale_data": round(self._aimd_scale_data, 2),
                "aimd_scale_tx": round(self._aimd_scale_tx, 2),
                "lockout_shield_active": self._aimd_scale_data < 1.0
                or self._aimd_scale_tx < 1.0
                or minute_shield_active,
                "rtt_ewma_ms": round(self._rtt_ewma_data_ms, 1),
                "rtt_baseline_ms": round(self._rtt_baseline_data_ms, 1),
                "chain_rtt_ewma_ms": round(self._rtt_ewma_chain_ms, 1),
                "chain_rtt_baseline_ms": round(self._rtt_baseline_chain_ms, 1),
                "rtt_congestion_ratio": rtt_ratio,
                "in_flight_data": self._in_flight_data,
                "max_in_flight_data": max_inflight_eff,
                "congestion_tier": congestion_tier,
                "recommended_cadence_multiplier": cadence_mult,
                "daily_budget_remaining": daily_remaining,
                "daily_tx_budget_remaining": max(
                    0, int(self._tx_max_per_day - self._daily_tx_requests)
                ),
                "daily_quota_exhausted": is_daily_exhausted,
                "requests_last_sec": reqs_last_sec,
                "requests_last_min": reqs_last_min,
                "data_requests_last_sec": data_reqs_sec,
                "data_requests_last_min": data_reqs_min,
                "tx_requests_last_sec": tx_reqs_sec,
                "tx_requests_last_min": tx_reqs_min,
                "data_remaining_min_budget": max(0.0, self._max_per_min - data_reqs_min),
                "tx_remaining_min_budget": max(0.0, self._tx_max_per_min - tx_reqs_min),
                "remaining_min_budget": remaining_min_tokens,
                "remaining_sec_budget": remaining_sec_tokens,
                "utilization_pct": utilization_pct,
                "peak_minute_recorded": self._peak_minute_count,
                "total_throttled_calls": self._total_throttled,
                "total_throttle_seconds": round(self._total_throttle_seconds, 3),
                "active_waiters_count": (
                    len(self._waiters_data) + len(self._waiters_tx) + len(self._waiters_legacy)
                ),
                "waiters_data_count": len(self._waiters_data),
                "waiters_tx_count": len(self._waiters_tx),
                "waiters_by_tier": waiting_by_tier,
                "requests_last_min_by_tier": by_category_last_min,
                "total_requests_by_tier": by_category_total,
                "daily_requests_by_tier": daily_by_cat,
                "top_callers": dict(
                    sorted(self._caller_counts.items(), key=lambda x: x[1], reverse=True)[:15]
                ),
                "uptime_seconds": round(now - self._started_at, 1),
                "status": "EXHAUSTED"
                if is_daily_exhausted
                else (
                    "SHIELDED_429"
                    if minute_shield_active
                    else (
                        "HEALTHY"
                        if utilization_pct < 85.0
                        else ("WARNING" if utilization_pct < 95.0 else "SATURATED")
                    )
                ),
            }


# Global singleton instance
fyers_rate_gate = UnifiedFyersRateGate()


def get_fyers_rate_gate() -> UnifiedFyersRateGate:
    """Return the global unified rate gate singleton."""
    return fyers_rate_gate
