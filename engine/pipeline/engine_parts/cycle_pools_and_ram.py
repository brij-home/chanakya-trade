"""
engine/pipeline/engine_parts/cycle_pools_and_ram.py — Single-flight detector wrappers, shared intraday DF, ORB disk cache & pools.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineCyclePoolsMixin:
    def _run_detector_singleflight(self, name: str, fn: Any) -> list[AutoAlert]:
        """Execute a named detector unless already in flight or outer scan budget expired."""
        if not self._pool_has_budget(1.0):
            return []
        sf_map = getattr(self, "_detector_inflight_locks", None)
        if sf_map is None:
            sf_map = {}
            self._detector_inflight_locks = sf_map
        det_lock = sf_map.get(name)
        if det_lock is None:
            det_lock = threading.Lock()
            sf_map[name] = det_lock
        if not det_lock.acquire(blocking=False):
            logger.debug(
                f"[AutoAlertEngine] Skipping overlapping detector '{name}' already in flight"
            )
            return []
        try:
            res = fn()
            return res if isinstance(res, list) else []
        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Scanner worker {name} error: {e}")
            return []
        finally:
            det_lock.release()

    def _pool_has_budget(self, min_remaining_sec: float = 0.75) -> bool:
        """Return True unless the current worker pool was cancelled or deadline nearly expired."""
        tls = getattr(self, "_pool_tls", None)
        if tls is not None:
            cancel_ev = getattr(tls, "cancel_event", None)
            if cancel_ev is not None and cancel_ev.is_set():
                return False
        deadline = getattr(tls, "deadline", None) if tls is not None else None
        if deadline is None:
            return True
        return (deadline - aae_facade().time.monotonic()) > min_remaining_sec

    def _get_shared_intraday_df(
        self,
        clean_sym: str,
        exchange: str,
        interval: str = "15m",
        days: int = 5,
        min_bars: int = 15,
        is_test_env: bool = False,
    ) -> Any:
        """
        Single-flight shared intraday OHLCV fetcher for detector pools.
        Checks MarketMatrix first, then bounded process TTL cache, and deduplicates
        concurrent REST /history fetches across overlapping detectors while respecting
        worker-pool deadlines so timed-out threads never queue on FyersRateGate.
        """
        df_intraday = None
        iv_clean = str(interval or "5m").lower().strip()
        if iv_clean in ("1m", "1min", "1minute", "minute"):
            tf_label, ttl_val = "1m", 15.0
        elif iv_clean in ("3m", "3min", "3minute"):
            tf_label, ttl_val = "3m", 30.0
        elif iv_clean in ("5m", "5min", "5minute"):
            tf_label, ttl_val = "5m", 45.0
        else:
            tf_label, ttl_val = "15m", 90.0

        from market.ohlcv_utils import get_fresh_ram_candles

        cand_mm = get_fresh_ram_candles(
            clean_sym,
            timeframe=tf_label,
            limit=80,
            exchange=exchange,
            max_age_sec=600.0 if tf_label == "5m" else None,
            min_bars=min_bars,
            allow_stale=is_test_env,
        )
        if cand_mm is not None:
            return cand_mm

        if is_test_env or not self._pool_has_budget(1.0):
            return df_intraday

        ttl = ttl_val
        cache_key = (clean_sym, str(interval), int(days))
        now_m = aae_facade().time.monotonic()

        cache_map = getattr(self, "_shared_intraday_cache", None)
        cache_lock = getattr(self, "_shared_intraday_cache_lock", None)
        if cache_map is not None and cache_lock is not None:
            with cache_lock:
                entry = cache_map.get(cache_key)
                if entry is not None and (now_m - entry[0]) < ttl:
                    return entry[1] if entry[1] is not None else df_intraday

        # Per-(symbol, interval) single-flight lock prevents N detectors slamming REST in parallel
        inflight_map = getattr(self, "_shared_intraday_inflight", None)
        inflight_guard = getattr(self, "_shared_intraday_inflight_lock", None)
        sym_lock = None
        if inflight_map is not None and inflight_guard is not None:
            with inflight_guard:
                if len(inflight_map) >= 256 and (clean_sym, str(interval)) not in inflight_map:
                    inflight_map.clear()
                sym_lock = inflight_map.get((clean_sym, str(interval)))
                if sym_lock is None:
                    sym_lock = threading.Lock()
                    inflight_map[(clean_sym, str(interval))] = sym_lock

        def _fetch() -> Any:
            if not self._pool_has_budget(1.0):
                return df_intraday
            try:
                from engine.market_data_bus import get_ohlcv_cached_first

                _tls_dl = getattr(getattr(self, "_pool_tls", None), "deadline", None)
                _in_hot_pool = _tls_dl is not None
                _cycle_map = getattr(self, "_last_cycle_ohlcv_map", None)
                _cycle_ts = getattr(self, "_last_cycle_ohlcv_map_ts", None)
                if (
                    _cycle_ts is not None
                    and (aae_facade().time.monotonic() - float(_cycle_ts)) > 90.0
                ):
                    _cycle_map = None
                fetched = get_ohlcv_cached_first(
                    clean_sym,
                    exchange=exchange,
                    interval=interval,
                    days=days,
                    min_bars=min_bars,
                    ohlcv_map=_cycle_map,
                    allow_rest_fallback=not _in_hot_pool,
                )
                is_empty_miss = fetched is None or (
                    hasattr(fetched, "empty") and bool(fetched.empty)
                )
                if is_empty_miss and _in_hot_pool and not is_test_env:
                    try:
                        from engine.shared_executors import get_io_executor

                        get_io_executor().submit(
                            get_ohlcv_cached_first,
                            clean_sym,
                            exchange=exchange,
                            interval=interval,
                            days=days,
                            min_bars=min_bars,
                            allow_rest_fallback=True,
                        )
                    except Exception as exc_bg_ohlcv:
                        logger.debug(
                            "[AutoAlertEngine] Background OHLCV backfill skipped for %s: %s",
                            clean_sym,
                            exc_bg_ohlcv,
                        )
                if cache_map is not None and cache_lock is not None:
                    now_store = aae_facade().time.monotonic()
                    # Short 15s negative miss memo prevents Fyers->Flattrade->yfinance retry storms under congestion.
                    store_ts = now_store - max(0.0, ttl - 15.0) if is_empty_miss else now_store
                    store_val = None if is_empty_miss else fetched
                    with cache_lock:
                        if len(cache_map) >= 256:
                            oldest = min(cache_map.items(), key=lambda kv: kv[1][0])[0]
                            cache_map.pop(oldest, None)
                        cache_map[cache_key] = (store_ts, store_val)
                return fetched if not is_empty_miss else df_intraday
            except Exception:
                return df_intraday

        if sym_lock is None:
            return _fetch()

        # Re-check cache after acquiring single-flight lock (with bounded wait inside deadline)
        tls = getattr(self, "_pool_tls", None)
        deadline = getattr(tls, "deadline", None) if tls is not None else None
        wait_timeout = (
            max(0.2, min(4.0, (deadline - aae_facade().time.monotonic() - 0.5)))
            if deadline
            else 5.0
        )
        if wait_timeout <= 0.0:
            return df_intraday
        acquired = sym_lock.acquire(timeout=wait_timeout)
        if not acquired:
            return df_intraday
        try:
            if cache_map is not None and cache_lock is not None:
                with cache_lock:
                    entry = cache_map.get(cache_key)
                    if entry is not None and (aae_facade().time.monotonic() - entry[0]) < ttl:
                        return entry[1] if entry[1] is not None else df_intraday
            return _fetch()
        finally:
            sym_lock.release()

    def _get_cycle_ohlcv(
        self,
        sym: str,
        exchange: str = "NSE",
        *,
        interval: str = "5m",
        ohlcv_map: Optional[dict[str, Any]] = None,
        days: int = 5,
        min_bars: int = 12,
        is_test_env: bool = False,
        allow_test_rest_fallback: bool = True,
    ) -> Any:
        """
        Single-Pass CycleContext OHLCV resolver:
        Checks pre-hydrated cycle `ohlcv_map` first (O(1) RAM), then shared
        MarketMatrix / SingleFlight intraday cache, then EOD store / REST fallback.
        """
        clean = aae_facade().canonical_alert_symbol(sym).upper()
        iv_norm = str(interval or "5m").lower().strip()
        if iv_norm in ("1m", "1min", "1minute", "minute"):
            tf_alias, hist_interval = "1m", "1minute"
        elif iv_norm in ("3m", "3min", "3minute"):
            tf_alias, hist_interval = "3m", "3minute"
        elif iv_norm in ("5m", "5min", "5minute"):
            tf_alias, hist_interval = "5m", "5minute"
        elif iv_norm in ("15m", "15min", "15minute"):
            tf_alias, hist_interval = "15m", "15minute"
        else:
            tf_alias, hist_interval = "day", "day"

        if ohlcv_map:
            for k in (
                f"{clean}:{tf_alias}",
                f"{clean}:{iv_norm}",
                f"{exchange}:{clean}:{tf_alias}",
                f"NSE:{clean}:{tf_alias}",
                *((clean, f"{exchange}:{clean}", f"NSE:{clean}") if tf_alias == "day" else ()),
            ):
                cand = ohlcv_map.get(k)
                if cand is not None and len(cand) >= min_bars:
                    return cand

        if tf_alias in ("1m", "3m", "5m", "15m"):
            df_intraday = self._get_shared_intraday_df(
                clean,
                exchange,
                interval=tf_alias,
                days=days,
                min_bars=min_bars,
                is_test_env=is_test_env,
            )
            if df_intraday is not None and len(df_intraday) >= min_bars:
                return df_intraday
            if is_test_env and allow_test_rest_fallback:
                from market.history import get_ohlcv

                return get_ohlcv(
                    sym,
                    exchange=exchange,
                    interval=hist_interval,
                    days=days,
                )
            return df_intraday

        # Daily timeframe: try SQLite EOD batch/single store before REST history
        if not is_test_env:
            try:
                from engine.eod_store import get_eod_df

                df_eod = get_eod_df(clean, days=days)
                if df_eod is not None and len(df_eod) >= min_bars:
                    return df_eod
            except Exception as _e_eod:
                logger.debug(f"[AutoAlertEngine] Cycle EOD lookup skipped for {clean}: {_e_eod}")
        from market.history import get_ohlcv

        return get_ohlcv(sym, exchange=exchange, interval="day", days=days)

    def _orb_levels_cache_path(self, today_slug: str):
        from config.paths import app_data_path

        cache_dir = app_data_path("cache")
        cache_dir.mkdir(parents=True, exist_ok=True)
        return cache_dir / f"orb_levels_{today_slug}.json"

    def _load_orb_levels_from_disk(self) -> None:
        """Load session-dated ORB-15 levels on boot to avoid re-fetching opening range bars."""
        if os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
            return
        try:
            import json

            today_slug = aae_facade().datetime.now(IST).strftime("%Y%m%d")
            path = self._orb_levels_cache_path(today_slug)
            if not path.exists():
                return
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            for k, vals in raw.items():
                if (
                    isinstance(vals, (list, tuple))
                    and len(vals) == 5
                    and str(vals[0]) == today_slug
                ):
                    self._cached_orb_levels[str(k)] = (
                        str(vals[0]),
                        float(vals[1]),
                        float(vals[2]),
                        float(vals[3]),
                        float(vals[4]),
                    )
        except Exception as e_orb_ld:
            logger.debug(f"[AutoAlertEngine] ORB disk load skipped: {e_orb_ld}")

    def _save_orb_levels_to_disk(self, today_slug: str) -> None:
        """Persist session ORB-15 levels atomically for instant mid-day restart recovery."""
        if os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
            return
        try:
            import json

            path = self._orb_levels_cache_path(today_slug)
            snap = {
                k: list(v)
                for k, v in list(self._cached_orb_levels.items())
                if isinstance(v, tuple) and len(v) == 5 and v[0] == today_slug
            }
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(snap))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception as e_orb_sv:
            logger.debug(f"[AutoAlertEngine] ORB disk save skipped: {e_orb_sv}")

    def _resolve_daily_fallback_df(
        self,
        clean: str,
        sym: str,
        exch: str,
        *,
        eod_cache: Optional[dict[str, Any]] = None,
        ohlcv_map: Optional[dict[str, Any]] = None,
        days: int = 60,
        min_bars: int = 20,
        is_test_env: bool = False,
    ) -> Any:
        """Unified daily EOD resolver: checks cycle ohlcv_map -> batch eod_cache -> SQLite EOD -> REST."""
        if ohlcv_map:
            for k in (f"{clean}:day", clean, f"{exch}:{clean}", f"NSE:{clean}"):
                cand = ohlcv_map.get(k)
                if cand is not None and len(cand) >= min_bars:
                    return cand
        df = self._pick_df(eod_cache or {}, clean, sym) if eod_cache else None
        if df is None or len(df) < min_bars:
            try:
                from engine.eod_store import get_eod_df

                df = get_eod_df(clean, days=days)
            except Exception:
                df = None
        if (df is None or len(df) < min_bars) and not is_test_env and self._pool_has_budget(1.0):
            from market.history import get_ohlcv

            df = get_ohlcv(sym, exchange=exch, interval="day", days=days)
        return df

    def _run_nonblocking_symbol_pool(
        self,
        targets: list[str],
        eval_fn: Any,
        *,
        timeout_sec: float,
        label: str,
        max_workers: int = 6,
    ) -> list[AutoAlert]:
        """Run per-symbol detector evaluation with non-blocking pool shutdown on timeout."""
        import concurrent.futures

        if not targets:
            return []

        pool_tls = getattr(self, "_pool_tls", None)
        outer_deadline = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
        if outer_deadline is not None and (outer_deadline - aae_facade().time.monotonic()) <= 2.5:
            return []
        effective_timeout = float(timeout_sec)
        if outer_deadline is not None:
            effective_timeout = max(
                0.5, min(effective_timeout, outer_deadline - aae_facade().time.monotonic() - 1.5)
            )
        deadline = aae_facade().time.monotonic() + effective_timeout
        cancel_event = threading.Event()

        def _bounded_eval(sym: str) -> Any:
            if cancel_event.is_set() or aae_facade().time.monotonic() >= deadline:
                return []
            prev_dl = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
            prev_cancel = getattr(pool_tls, "cancel_event", None) if pool_tls is not None else None
            prev_rate_dl = None
            set_rate_dl = None
            try:
                from market.fyers_rate_gate import set_thread_rate_deadline as _set_rate_dl

                set_rate_dl = _set_rate_dl
                prev_rate_dl = _set_rate_dl(deadline)
            except Exception:
                set_rate_dl = None
            if pool_tls is not None:
                pool_tls.deadline = deadline
                pool_tls.cancel_event = cancel_event
            try:
                if cancel_event.is_set():
                    return []
                return eval_fn(sym)
            finally:
                if pool_tls is not None:
                    pool_tls.deadline = prev_dl
                    pool_tls.cancel_event = prev_cancel
                if set_rate_dl is not None:
                    set_rate_dl(prev_rate_dl)

        candidates: list[AutoAlert] = []
        pool_slug = "".join(
            ch if ch.isalnum() else "_" for ch in str(label or "default").lower()
        ).strip("_")
        executor, is_persistent = aae_facade()._get_persistent_engine_pool(
            self,
            f"sym_pool_{pool_slug}_{int(max_workers)}",
            max_workers=max_workers,
            thread_name_prefix="chanakya-sym-pool",
        )
        future_to_sym: dict[Any, Any] = {}
        try:
            future_to_sym = {executor.submit(_bounded_eval, sym): sym for sym in targets}
            try:
                for fut in concurrent.futures.as_completed(
                    future_to_sym, timeout=effective_timeout
                ):
                    try:
                        alerts = fut.result()
                        if alerts:
                            for alert in alerts:
                                if alert:
                                    candidates.append(alert)
                    except Exception as e_fut:
                        sym = future_to_sym.get(fut, "?")
                        logger.debug(f"[AutoAlertEngine] {label} worker error on {sym}: {e_fut}")
            except concurrent.futures.TimeoutError:
                cancel_event.set()
                aae_facade()._cancel_pending_futures(future_to_sym.keys(), owner=self)
                logger.info(
                    f"[AutoAlertEngine] {label} timeout ({effective_timeout:.1f}s) reached. Proceeding with {len(candidates)} candidate alerts."
                )
        finally:
            cancel_event.set()
            if not is_persistent:
                aae_facade()._shutdown_executor_nonblocking(executor)

        if not candidates:
            return []
        from engine.pipeline.record_stages import record_candidates_with_budget

        return record_candidates_with_budget(
            self,
            candidates,
            effective_timeout=effective_timeout,
            label=label,
        )

    def _map_nonblocking(
        self,
        items: list[Any],
        fn: Any,
        *,
        max_workers: int,
        timeout_sec: float,
        label: str,
    ) -> list[Any]:
        """Run per-item callable concurrently and shut down without blocking past timeout_sec."""
        import concurrent.futures

        if not items:
            return []
        pool_tls = getattr(self, "_pool_tls", None)
        outer_deadline = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
        effective_timeout = float(timeout_sec)
        if outer_deadline is not None:
            effective_timeout = max(
                0.5, min(effective_timeout, outer_deadline - aae_facade().time.monotonic() - 1.5)
            )
        map_deadline = aae_facade().time.monotonic() + effective_timeout
        cancel_event = threading.Event()

        def _bounded_map_fn(item: Any) -> Any:
            if cancel_event.is_set() or aae_facade().time.monotonic() >= map_deadline:
                return None
            prev_dl = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
            prev_cancel = getattr(pool_tls, "cancel_event", None) if pool_tls is not None else None
            prev_rate_dl = None
            set_rate_dl = None
            try:
                from market.fyers_rate_gate import set_thread_rate_deadline as _set_rate_dl

                set_rate_dl = _set_rate_dl
                prev_rate_dl = _set_rate_dl(map_deadline)
            except Exception:
                set_rate_dl = None
            if pool_tls is not None:
                pool_tls.deadline = map_deadline
                pool_tls.cancel_event = cancel_event
            try:
                if cancel_event.is_set():
                    return None
                return fn(item)
            finally:
                if pool_tls is not None:
                    pool_tls.deadline = prev_dl
                    pool_tls.cancel_event = prev_cancel
                if set_rate_dl is not None:
                    set_rate_dl(prev_rate_dl)

        outputs: list[Any] = []
        executor, is_persistent = aae_facade()._get_persistent_engine_pool(
            self,
            f"map_pool_{int(max_workers)}",
            max_workers=max_workers,
            thread_name_prefix="chanakya-map-pool",
        )
        future_to_item: dict[Any, Any] = {}
        try:
            future_to_item = {executor.submit(_bounded_map_fn, item): item for item in items}
            for fut in concurrent.futures.as_completed(future_to_item, timeout=effective_timeout):
                try:
                    res = fut.result()
                    if res is not None:
                        outputs.append(res)
                except Exception as exc:
                    logger.debug(f"[AutoAlertEngine] {label} worker error: {exc}")
        except concurrent.futures.TimeoutError:
            cancel_event.set()
            aae_facade()._cancel_pending_futures(future_to_item.keys(), owner=self)
            logger.info(
                f"[AutoAlertEngine] {label} timeout ({effective_timeout:.1f}s) reached; proceeding with {len(outputs)} completed items."
            )
        finally:
            cancel_event.set()
            if not is_persistent:
                aae_facade()._shutdown_executor_nonblocking(executor)
        return outputs
