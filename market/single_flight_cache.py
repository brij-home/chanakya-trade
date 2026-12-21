"""
market/single_flight_cache.py
─────────────────────────────
High-Performance Single-Flight Mutex & Stale-While-Revalidate (SWR) Cache.

Key Features & Guarantees:
  1. Single-Flight Coalescing (Thundering Herd Protection):
     When multiple concurrent threads or async tasks request the same missing/expired key,
     only ONE caller executes the expensive external operation (broker API, scraping, heavy calculation).
     All other callers await the exact same in-flight result without duplicate requests.
  2. Stale-While-Revalidate (SWR):
     - Within soft_ttl: Returns instant cached data (<0.01ms).
     - Between soft_ttl and hard_ttl: Returns cached data immediately (zero latency),
       while launching a non-blocking background revalidation to refresh the cache.
     - Past hard_ttl: Blocks until a fresh value is fetched via single-flight mutex.
  3. Thread-Safe & Async-Compatible:
     Supports both synchronous call paths (`get_or_fetch_sync`) and async coroutines (`get_or_fetch_async`).
  4. Memory-Bounded:
     Maintains bounded LRU/TTL size to prevent memory leaks during long-running sessions.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import weakref
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Coroutine, Generic, Optional, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")
K = TypeVar("K")
V = TypeVar("V")

_CACHE_REGISTRY_LOCK = threading.Lock()
_CACHE_REGISTRY: "weakref.WeakSet[Any]" = weakref.WeakSet()


def register_cache_instance(cache: Any) -> None:
    """Register a cache instance weakly for global HealthHub observability."""
    with _CACHE_REGISTRY_LOCK:
        _CACHE_REGISTRY.add(cache)


def make_lru_store() -> OrderedDict[Any, Any]:
    """Create a fresh bounded-LRU-capable OrderedDict via SSOT without duplicate imports."""
    return OrderedDict()


def get_all_cache_stats() -> dict[str, Any]:
    """Return aggregated telemetry across all live SingleFlightCache and BoundedTTLCache instances."""
    with _CACHE_REGISTRY_LOCK:
        instances = list(_CACHE_REGISTRY)
    items: list[dict[str, Any]] = []
    total_hits = 0
    total_swr_hits = 0
    total_misses = 0
    total_entries = 0
    for inst in instances:
        try:
            st = inst.stats() if hasattr(inst, "stats") else {}
            if not isinstance(st, dict) or not st.get("name"):
                continue
            items.append(st)
            total_hits += int(st.get("hits", 0) or 0)
            total_swr_hits += int(st.get("swr_hits", 0) or 0)
            total_misses += int(st.get("misses", 0) or 0)
            total_entries += int(st.get("size", 0) or 0)
        except Exception as e_st:
            logger.debug(f"[CacheRegistry] Stats read skipped: {e_st}")
    items.sort(
        key=lambda d: (-(int(d.get("hits", 0)) + int(d.get("misses", 0))), str(d.get("name")))
    )
    total_lookups = total_hits + total_swr_hits + total_misses
    hit_ratio_pct = (
        round(((total_hits + total_swr_hits) / total_lookups) * 100.0, 1)
        if total_lookups > 0
        else 100.0
    )
    return {
        "cache_count": len(items),
        "total_entries": total_entries,
        "total_hits": total_hits,
        "total_swr_hits": total_swr_hits,
        "total_misses": total_misses,
        "hit_ratio_pct": hit_ratio_pct,
        "caches": items,
    }


@dataclass
class _CacheEntry(Generic[T]):
    value: T
    created_at: float


_SWR_EXECUTOR: Optional[ThreadPoolExecutor] = None
_SWR_EXECUTOR_LOCK = threading.Lock()


def _get_swr_executor() -> ThreadPoolExecutor:
    global _SWR_EXECUTOR
    with _SWR_EXECUTOR_LOCK:
        if _SWR_EXECUTOR is None or getattr(_SWR_EXECUTOR, "_shutdown", False):
            _SWR_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="SWR-Cache")
        return _SWR_EXECUTOR


class SingleFlightCache(Generic[T]):
    """
    Thread-safe, async-friendly single-flight SWR cache.
    """

    def __init__(
        self,
        soft_ttl: float = 60.0,
        hard_ttl: float = 300.0,
        max_size: int = 1000,
        name: str = "cache",
        flight_timeout: float = 30.0,
        negative_ttl: Optional[float] = None,
        is_negative_fn: Optional[Callable[[Any], bool]] = None,
    ) -> None:
        self.soft_ttl = float(soft_ttl)
        self.hard_ttl = float(hard_ttl)
        self.max_size = int(max_size)
        self.name = name
        self.flight_timeout = max(0.05, float(flight_timeout))
        self.negative_ttl = float(negative_ttl) if negative_ttl is not None else None
        self._is_negative_fn = is_negative_fn

        self._lock = threading.Lock()
        self._entries: OrderedDict[str, _CacheEntry[T]] = OrderedDict()

        # In-flight coalescing structures:
        # _sync_flights values: (leader_tid, evt, box)
        self._sync_flights: dict[str, tuple[int, threading.Event, list[Any]]] = {}
        self._async_flights: dict[str, asyncio.Future] = {}
        self._swr_sync_keys: set[str] = set()
        self._swr_async_keys: set[str] = set()

        # Observability metrics
        self._hits = 0
        self._swr_hits = 0
        self._misses = 0
        self._coalesced_waits = 0
        self._negative_hits = 0
        register_cache_instance(self)

    def _is_negative_value(self, value: Any) -> bool:
        """Identify negative/unavailable results eligible for shorter negative_ttl."""
        if self.negative_ttl is None or self.negative_ttl <= 0:
            return False
        if self._is_negative_fn is not None:
            return bool(self._is_negative_fn(value))
        if value is None:
            return True
        if isinstance(value, dict):
            _st = value.get("status") or value.get("_status") or value.get("data_state")
            return str(_st or "").upper() == "UNAVAILABLE"
        return getattr(value, "status", None) == "UNAVAILABLE"

    def _entry_ttls(self, value: Any) -> tuple[float, float]:
        """Return (effective_soft_ttl, effective_hard_ttl) accounting for negative backoff."""
        if self._is_negative_value(value):
            assert self.negative_ttl is not None
            neg = max(0.05, float(self.negative_ttl))
            return (min(self.soft_ttl, neg), min(self.hard_ttl, neg))
        return (self.soft_ttl, self.hard_ttl)

    def get_or_fetch_sync(
        self,
        key: str,
        fetcher: Callable[[], T],
        force_refresh: bool = False,
        log_errors: bool = True,
    ) -> T:
        """
        Synchronously get from cache or coalesce concurrent fetchers.
        """
        now = time.time()

        if not force_refresh:
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None:
                    age = now - entry.created_at
                    eff_soft, eff_hard = self._entry_ttls(entry.value)
                    if age <= eff_soft:
                        self._hits += 1
                        if self._is_negative_value(entry.value):
                            self._negative_hits += 1
                        self._entries.move_to_end(key)
                        return entry.value
                    elif age <= eff_hard:
                        self._swr_hits += 1
                        self._entries.move_to_end(key)
                        # Trigger background revalidation if not already in flight
                        self._maybe_trigger_bg_revalidation_sync(key, fetcher)
                        return entry.value

        # Miss or hard expired -> Single flight coordination
        evt = None
        box: list[Any] = []
        is_leader = False
        is_reentrant = False
        current_tid = threading.get_ident()

        with self._lock:
            if key in self._sync_flights:
                leader_tid, evt, box = self._sync_flights[key]
                if leader_tid == current_tid:
                    # Same-thread re-entrant call: bypass waiting to avoid self-deadlock
                    is_reentrant = True
                else:
                    self._coalesced_waits += 1
            else:
                evt = threading.Event()
                box = [None, None]  # [result, exception]
                self._sync_flights[key] = (current_tid, evt, box)
                is_leader = True
                self._misses += 1

        if is_reentrant:
            val = fetcher()
            with self._lock:
                self._put_locked(key, val)
            return val

        if not is_leader:
            # Follower thread waits with bounded timeout for leader to finish
            assert evt is not None
            if not evt.wait(timeout=self.flight_timeout):
                raise TimeoutError(
                    f"[{self.name}] Timed out after {self.flight_timeout:.2f}s waiting on flight '{key}'"
                )
            if box[1] is not None:
                raise box[1]
            return box[0]

        # Leader thread executes fetcher
        assert evt is not None
        try:
            val = fetcher()
            box[0] = val
            with self._lock:
                self._put_locked(key, val)
            return val
        except BaseException as exc:
            box[1] = exc
            if isinstance(exc, Exception):
                if log_errors:
                    logger.warning(f"[{self.name}] Fetch error for key '{key}': {exc}")
                else:
                    logger.debug(f"[{self.name}] Fetch error for key '{key}': {exc}")
            raise
        finally:
            with self._lock:
                self._sync_flights.pop(key, None)
            evt.set()

    def _maybe_trigger_bg_revalidation_sync(
        self,
        key: str,
        fetcher: Callable[[], T],
    ) -> None:
        """Launch bounded executor task to refresh stale SWR entry if not already queued."""
        if key in self._sync_flights or key in self._swr_sync_keys:
            return
        self._swr_sync_keys.add(key)

        def _bg_task() -> None:
            try:
                val = fetcher()
                with self._lock:
                    self._put_locked(key, val)
            except BaseException as e:
                logger.debug(f"[{self.name}] SWR bg revalidation error for key '{key}': {e}")
            finally:
                with self._lock:
                    self._swr_sync_keys.discard(key)

        try:
            _get_swr_executor().submit(_bg_task)
        except Exception as e_exec:
            self._swr_sync_keys.discard(key)
            logger.debug(f"[{self.name}] SWR executor submit note: {e_exec}")

    async def get_or_fetch_async(
        self,
        key: str,
        coro_fetcher: Callable[[], Coroutine[Any, Any, T]],
        force_refresh: bool = False,
    ) -> T:
        """
        Asynchronously get from cache or coalesce concurrent coroutines.
        """
        now = time.time()

        if not force_refresh:
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None:
                    age = now - entry.created_at
                    eff_soft, eff_hard = self._entry_ttls(entry.value)
                    if age <= eff_soft:
                        self._hits += 1
                        if self._is_negative_value(entry.value):
                            self._negative_hits += 1
                        self._entries.move_to_end(key)
                        return entry.value
                    elif age <= eff_hard:
                        self._swr_hits += 1
                        self._entries.move_to_end(key)
                        self._maybe_trigger_bg_revalidation_async(key, coro_fetcher)
                        return entry.value

        loop = asyncio.get_running_loop()
        future: Optional[asyncio.Future] = None
        is_leader = False

        with self._lock:
            if key in self._async_flights:
                future = self._async_flights[key]
                self._coalesced_waits += 1
            else:
                future = loop.create_future()
                self._async_flights[key] = future
                is_leader = True
                self._misses += 1

        if not is_leader:
            assert future is not None
            return await asyncio.wait_for(asyncio.shield(future), timeout=self.flight_timeout)

        try:
            val = await coro_fetcher()
            with self._lock:
                self._put_locked(key, val)
            if not future.done():
                future.set_result(val)
            return val
        except BaseException as exc:
            if isinstance(exc, Exception):
                logger.warning(f"[{self.name}] Async fetch error for key '{key}': {exc}")
            if not future.done():
                future.set_exception(exc)
            raise
        finally:
            with self._lock:
                self._async_flights.pop(key, None)

    def _maybe_trigger_bg_revalidation_async(
        self,
        key: str,
        coro_fetcher: Callable[[], Coroutine[Any, Any, T]],
    ) -> None:
        """Launch asyncio background task to refresh stale SWR entry."""
        if key in self._async_flights or key in self._swr_async_keys:
            return
        self._swr_async_keys.add(key)

        async def _bg_coro():
            try:
                val = await coro_fetcher()
                with self._lock:
                    self._put_locked(key, val)
            except BaseException as e:
                logger.debug(f"[{self.name}] Async SWR bg revalidation error: {e}")
            finally:
                with self._lock:
                    self._swr_async_keys.discard(key)

        try:
            asyncio.create_task(_bg_coro())
        except RuntimeError as e_suppressed:
            self._swr_async_keys.discard(key)
            logger.debug(
                f"[market.single_flight_cache] Non-fatal exception suppressed: {e_suppressed}"
            )

    def _put_locked(self, key: str, value: T) -> None:
        """Store value with LRU eviction under self._lock."""
        self._entries[key] = _CacheEntry(value=value, created_at=time.time())
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_size:
            self._entries.popitem(last=False)

    def get(self, key: str) -> Optional[T]:
        """Direct cache read without fetching or SWR."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                _, eff_hard = self._entry_ttls(entry.value)
                if time.time() - entry.created_at <= eff_hard:
                    return entry.value
        return None

    def put(self, key: str, value: T) -> None:
        """Manually put into cache."""
        with self._lock:
            self._put_locked(key, value)

    def invalidate(self, key: Optional[str] = None) -> None:
        """Invalidate specific key or entire cache."""
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)

    def clear(self) -> int:
        """Clear all entries and return count removed (compatible with memory_guard trim)."""
        with self._lock:
            cnt = len(self._entries)
            self._entries.clear()
            return cnt

    def purge_expired(self) -> int:
        """Remove entries past effective hard_ttl without evicting live warm keys."""
        now = time.time()
        removed = 0
        with self._lock:
            expired = [
                k
                for k, entry in self._entries.items()
                if (now - entry.created_at) > self._entry_ttls(entry.value)[1]
            ]
            for k in expired:
                self._entries.pop(k, None)
                removed += 1
        return removed

    def trim_lru(self, keep_fraction: float = 0.5) -> int:
        """Purge expired entries and cap remaining size by LRU ratio under memory pressure."""
        removed = self.purge_expired()
        frac = max(0.0, min(1.0, float(keep_fraction)))
        with self._lock:
            target = int(len(self._entries) * frac)
            while len(self._entries) > target:
                self._entries.popitem(last=False)
                removed += 1
        return removed

    def stats(self) -> dict[str, Any]:
        """Return cache performance statistics."""
        with self._lock:
            return {
                "name": self.name,
                "kind": "SingleFlightCache",
                "size": len(self._entries),
                "max_size": self.max_size,
                "hits": self._hits,
                "swr_hits": self._swr_hits,
                "negative_hits": self._negative_hits,
                "misses": self._misses,
                "coalesced_waits": self._coalesced_waits,
                "active_sync_flights": len(self._sync_flights),
                "active_async_flights": len(self._async_flights),
            }


class BoundedTTLCache(Generic[K, V]):
    """
    Thread-safe bounded LRU + optional TTL cache (SSOT).
    Replaces ad-hoc `OrderedDict + threading.Lock` boilerplate across analysis/ and engine/.
    """

    def __init__(
        self,
        ttl_seconds: Optional[float] = 60.0,
        max_size: int = 512,
        name: str = "bounded_cache",
    ) -> None:
        self._ttl = float(ttl_seconds) if ttl_seconds is not None else None
        self._max_size = max(1, int(max_size))
        self.name = name
        self._store: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        register_cache_instance(self)

    @property
    def lock(self) -> threading.Lock:
        """Public lock accessor for backwards-compatible cache observers without private attribute access."""
        return self._lock

    @property
    def store(self) -> OrderedDict[K, tuple[float, V]]:
        """Public backing store accessor for bounded cache adapters."""
        return self._store

    def get(self, key: K, *, ttl_override: Optional[float] = None) -> Optional[V]:
        """Fetch cached value if present and not expired, promoting MRU order."""
        now = time.time()
        effective_ttl = float(ttl_override) if ttl_override is not None else self._ttl
        with self._lock:
            item = self._store.get(key)
            if item is None:
                self._misses += 1
                return None
            ts, val = item
            if effective_ttl is not None and (now - ts) >= effective_ttl:
                if ttl_override is None:
                    del self._store[key]
                self._misses += 1
                return None
            self._hits += 1
            self._store.move_to_end(key)
            return val

    def stats(self) -> dict[str, Any]:
        """Return hit/miss/size metrics for observability."""
        with self._lock:
            return {
                "name": self.name,
                "kind": "BoundedTTLCache",
                "size": len(self._store),
                "max_size": self._max_size,
                "hits": self._hits,
                "swr_hits": 0,
                "misses": self._misses,
            }

    def set(self, key: K, value: V, *, timestamp: Optional[float] = None) -> None:
        """Insert or update `key`, evicting least-recently-used entries beyond max_size."""
        ts = float(timestamp) if timestamp is not None else time.time()
        with self._lock:
            self._store[key] = (ts, value)
            self._store.move_to_end(key)
            while len(self._store) > self._max_size:
                self._store.popitem(last=False)

    def invalidate(self, key: K) -> None:
        """Remove a specific key if present."""
        with self._lock:
            self._store.pop(key, None)

    def invalidate_prefix(self, prefix: str) -> int:
        """Remove all string keys starting with `prefix`."""
        removed = 0
        with self._lock:
            keys = [k for k in self._store if isinstance(k, str) and k.startswith(prefix)]
            for k in keys:
                self._store.pop(k, None)
                removed += 1
        return removed

    def clear(self) -> int:
        """Clear all entries and return count removed (compatible with memory_guard trim)."""
        with self._lock:
            cnt = len(self._store)
            self._store.clear()
            return cnt

    def purge_expired(self) -> int:
        """Remove entries past TTL without disturbing fresh keys."""
        if self._ttl is None:
            return 0
        now = time.time()
        removed = 0
        with self._lock:
            expired = [k for k, (ts, _) in self._store.items() if (now - ts) >= self._ttl]
            for k in expired:
                self._store.pop(k, None)
                removed += 1
        return removed

    def trim_lru(self, keep_fraction: float = 0.5) -> int:
        """Purge expired entries and cap remaining size by LRU ratio under memory pressure."""
        removed = self.purge_expired()
        frac = max(0.0, min(1.0, float(keep_fraction)))
        with self._lock:
            target = int(len(self._store) * frac)
            while len(self._store) > target:
                self._store.popitem(last=False)
                removed += 1
        return removed

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)


class ObservableCacheAdapter:
    """
    Lightweight SSOT registry adapter for bespoke LRU/OrderedDict caches whose storage
    layout must remain unchanged (e.g. _QUOTE_CACHE, _df_memory_cache, _CHAIN_CACHE).
    Integrates seamlessly with get_all_cache_stats() and trim_registered_caches().
    """

    def __init__(
        self,
        *,
        name: str,
        kind: str,
        lock: Any,
        store_getter: Callable[[], dict[Any, Any]],
        max_size: int,
        ttl_seconds: Optional[float] = None,
        purge_fn: Optional[Callable[[], int]] = None,
        trim_fn: Optional[Callable[[float], int]] = None,
    ) -> None:
        self.name = name
        self.kind = kind
        self._lock = lock
        self._store_getter = store_getter
        self._max_size = max(1, int(max_size))
        self._ttl = float(ttl_seconds) if ttl_seconds is not None else None
        self._purge_fn = purge_fn
        self._trim_fn = trim_fn
        self._hits = 0
        self._swr_hits = 0
        self._misses = 0
        register_cache_instance(self)

    def record_hit(self, count: int = 1) -> None:
        self._hits += int(count)

    def record_swr_hit(self, count: int = 1) -> None:
        self._swr_hits += int(count)

    def record_miss(self, count: int = 1) -> None:
        self._misses += int(count)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            store = self._store_getter()
            size = len(store) if store is not None else 0
        return {
            "name": self.name,
            "kind": self.kind,
            "size": size,
            "max_size": self._max_size,
            "hits": self._hits,
            "swr_hits": self._swr_hits,
            "misses": self._misses,
        }

    def purge_expired(self) -> int:
        if self._purge_fn is not None:
            return int(self._purge_fn() or 0)
        if self._ttl is None:
            return 0
        now = time.time()
        removed = 0
        with self._lock:
            store = self._store_getter()
            if not isinstance(store, dict):
                return 0
            expired = [
                k
                for k, v in list(store.items())
                if isinstance(v, tuple)
                and len(v) >= 1
                and isinstance(v[0], (int, float))
                and (now - v[0]) >= self._ttl
            ]
            for k in expired:
                store.pop(k, None)
                removed += 1
        return removed

    def trim_lru(self, keep_fraction: float = 0.5) -> int:
        if self._trim_fn is not None:
            return int(self._trim_fn(keep_fraction) or 0)
        removed = self.purge_expired()
        frac = max(0.0, min(1.0, float(keep_fraction)))
        with self._lock:
            store = self._store_getter()
            if not isinstance(store, dict):
                return removed
            target = int(len(store) * frac)
            while len(store) > target:
                if hasattr(store, "popitem"):
                    try:
                        store.popitem(last=False)
                    except TypeError:
                        first_k = next(iter(store))
                        store.pop(first_k, None)
                else:
                    first_k = next(iter(store))
                    store.pop(first_k, None)
                removed += 1
        return removed


def trim_registered_caches(*, expired_only: bool = True, keep_fraction: float = 0.5) -> int:
    """Trim registered SingleFlightCache/BoundedTTLCache instances cleanly on hygiene ticks."""
    with _CACHE_REGISTRY_LOCK:
        instances = list(_CACHE_REGISTRY)
    evicted = 0
    for inst in instances:
        try:
            if expired_only:
                if hasattr(inst, "purge_expired"):
                    evicted += int(inst.purge_expired() or 0)
            else:
                if hasattr(inst, "trim_lru"):
                    evicted += int(inst.trim_lru(keep_fraction=keep_fraction) or 0)
        except Exception as e_trim:
            logger.debug(f"[CacheRegistry] Trim skipped: {e_trim}")
    return evicted
