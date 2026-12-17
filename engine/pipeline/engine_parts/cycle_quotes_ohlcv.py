"""
engine/pipeline/engine_parts/cycle_quotes_ohlcv.py — Index exchange resolution, cycle quote/OHLCV caching, and target rotation.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from typing import TYPE_CHECKING, Any, Optional

from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineCycleQuotesOhlcvMixin:
    def _resolve_index_exchange(self, sym: str) -> str:
        """Resolves BSE for SENSEX/BANKEX, MCX for commodities, otherwise NSE."""

        clean = sym.replace("NSE:", "").replace("BSE:", "").replace("MCX:", "").strip().upper()

        if clean in ("SENSEX", "BANKEX"):
            return "BSE"

        if clean in ("CRUDEOIL", "NATURALGAS", "GOLD", "SILVER", "COPPER"):
            return "MCX"

        return "NSE"

    def resolve_symbol_exchange(self, sym: str) -> str:
        """Public alias for resolving canonical exchange."""
        return self._resolve_index_exchange(sym)

    def _get_cached_index_ohlcv(
        self,
        sym: str,
        interval: str = "5minute",
        exchange: str = "NSE",
        days: int = 2,
        ttl: float = 25.0,
    ) -> Optional[Any]:
        """Coalesced bounded in-memory cache for high-frequency index OHLCV calls."""

        cache_key = f"{sym}:{interval}"

        now_ts = aae_facade().time.time()

        _is_test = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        from market.ohlcv_utils import get_fresh_ram_candles, is_intraday_ohlcv_fresh

        with self._cached_index_ohlcv_lock:
            if cache_key in self._cached_index_ohlcv:
                ts, df = self._cached_index_ohlcv[cache_key]
                if (now_ts - ts) < ttl and (
                    _is_test
                    or is_intraday_ohlcv_fresh(
                        df, interval=interval, exchange=exchange, max_age_sec=720.0
                    )
                ):
                    return df

        _intraday_tf_map = {
            "minute": "1m",
            "1m": "1m",
            "1minute": "1m",
            "3minute": "3m",
            "3m": "3m",
            "5minute": "5m",
            "5m": "5m",
            "15minute": "15m",
            "15m": "15m",
        }
        _norm_tf = _intraday_tf_map.get(str(interval or "").strip().lower())

        def _is_daily_contaminated(frame: Any) -> bool:
            try:
                if frame is None or len(frame) == 0 or not _norm_tf:
                    return False
                idx = frame.index
                if not hasattr(idx, "hour") or not hasattr(idx, "minute"):
                    return False
                hm = set(zip(idx.hour.tolist(), idx.minute.tolist()))
                return bool(hm) and hm.issubset({(0, 0), (5, 30)})
            except Exception:
                return False

        try:
            # Fast-path cycle ohlcv_map + RAM MarketMatrix check first (0 REST) during live sessions
            if _norm_tf and not _is_test:
                cycle_map = getattr(self, "_last_cycle_ohlcv_map", None)
                if cycle_map:
                    from market.ohlcv_utils import pick_ohlcv_from_map

                    clean_idx_s = self._clean_sym(sym)
                    cm_hit = pick_ohlcv_from_map(
                        cycle_map, f"{sym}:{_norm_tf}", f"{clean_idx_s}:{_norm_tf}"
                    )
                    if (
                        cm_hit is not None
                        and len(cm_hit) >= 15
                        and not _is_daily_contaminated(cm_hit)
                        and is_intraday_ohlcv_fresh(
                            cm_hit, interval=interval, exchange=exchange, max_age_sec=720.0
                        )
                    ):
                        return cm_hit
                mm_fast = get_fresh_ram_candles(
                    self._clean_sym(sym),
                    timeframe=_norm_tf,
                    limit=max(40, days * 75),
                    exchange=exchange,
                    max_age_sec=720.0,
                    fallback_to_warehouse=False,
                    min_bars=18,
                    allow_stale=False,
                )
                if (mm_fast is None or len(mm_fast) < 18) and _norm_tf == "15m":
                    mm_5_res = get_fresh_ram_candles(
                        self._clean_sym(sym),
                        timeframe="5m",
                        limit=max(60, days * 75),
                        exchange=exchange,
                        max_age_sec=720.0,
                        fallback_to_warehouse=False,
                        min_bars=18,
                        allow_stale=False,
                    )
                    if mm_5_res is not None:
                        from market.ohlcv_utils import resample_5m_to_15m

                        mm_fast = resample_5m_to_15m(mm_5_res, min_bars=6)
                if (
                    mm_fast is not None
                    and len(mm_fast) >= 18
                    and not _is_daily_contaminated(mm_fast)
                ):
                    with self._cached_index_ohlcv_lock:
                        if (
                            len(self._cached_index_ohlcv) >= 64
                            and cache_key not in self._cached_index_ohlcv
                        ):
                            self._cached_index_ohlcv.pop(
                                min(self._cached_index_ohlcv.items(), key=lambda kv: kv[1][0])[0],
                                None,
                            )
                        self._cached_index_ohlcv[cache_key] = (now_ts, mm_fast)
                    return mm_fast

            from market.history import get_ohlcv

            df = get_ohlcv(
                sym,
                exchange=exchange,
                interval=interval,
                days=days,
                include_live_candle=True,
            )

            if _is_daily_contaminated(df):
                logger.warning(
                    f"[AutoAlertEngine] Discarded daily-timestamp (05:30) OHLCV masquerading as {interval} for {sym}"
                )
                df = None

            # If intraday bars are missing or stale during active market hours, blend/fallback to fresh RAM MarketMatrix
            # and force a live broker REST refresh (_skip_swr=True) if still stale.
            if _norm_tf:
                need_mm = (df is None or len(df) == 0) or (
                    not _is_test
                    and not is_intraday_ohlcv_fresh(
                        df, interval=interval, exchange=exchange, max_age_sec=720.0
                    )
                )
                if need_mm:
                    mm_df = get_fresh_ram_candles(
                        self._clean_sym(sym),
                        timeframe=_norm_tf,
                        limit=max(40, days * 75),
                        exchange=exchange,
                        max_age_sec=720.0,
                        fallback_to_warehouse=False,
                        allow_stale=_is_test,
                    )
                    if mm_df is not None and len(mm_df) > 0:
                        if df is not None and len(df) > 0:
                            df_last = df.index[-1]
                            mm_last = mm_df.index[-1]
                            if mm_last > df_last:
                                mm_tail = mm_df[mm_df.index > df_last]
                                if len(mm_tail) > 0:
                                    import pandas as _pd

                                    df = _pd.concat([df, mm_tail])
                        else:
                            df = mm_df

                if not _is_test and not is_intraday_ohlcv_fresh(
                    df, interval=interval, exchange=exchange, max_age_sec=720.0
                ):
                    fresh_df = get_ohlcv(
                        sym,
                        exchange=exchange,
                        interval=interval,
                        days=days,
                        include_live_candle=True,
                        _skip_swr=True,
                    )
                    if (
                        fresh_df is not None
                        and len(fresh_df) > 0
                        and not _is_daily_contaminated(fresh_df)
                    ):
                        df = fresh_df

            is_final_fresh = (
                _is_test
                or not _norm_tf
                or is_intraday_ohlcv_fresh(
                    df, interval=interval, exchange=exchange, max_age_sec=720.0
                )
            )
            if df is not None and len(df) > 0 and not _is_daily_contaminated(df) and is_final_fresh:
                if _norm_tf in ("1m", "5m") and not _is_test:
                    try:
                        from engine.market_matrix import get_market_matrix

                        get_market_matrix().seed_historical_candles(
                            self._clean_sym(sym), _norm_tf, df, merge=True
                        )
                    except Exception as _e_mm_wb:
                        logger.debug(
                            f"[AutoAlertEngine] MarketMatrix index write-back skipped: {_e_mm_wb}"
                        )
                with self._cached_index_ohlcv_lock:
                    if (
                        len(self._cached_index_ohlcv) >= 64
                        and cache_key not in self._cached_index_ohlcv
                    ):
                        oldest_k = min(self._cached_index_ohlcv.items(), key=lambda kv: kv[1][0])[0]
                        self._cached_index_ohlcv.pop(oldest_k, None)
                    self._cached_index_ohlcv[cache_key] = (now_ts, df)

            return df

        except Exception as e:
            logger.debug(
                f"[AutoAlertEngine] Cached index OHLCV fetch error for {sym} ({interval}): {e}"
            )
            return None

    def trim_caches_for_memory_pressure(self) -> int:
        """Evict cached OHLCV DataFrames, quote maps, and expired cooldowns under memory pressure."""
        evicted = 0
        with getattr(self, "_cached_index_ohlcv_lock", threading.Lock()):
            c_idx = getattr(self, "_cached_index_ohlcv", None)
            if isinstance(c_idx, dict):
                evicted += len(c_idx)
                c_idx.clear()
        with getattr(self, "_shared_intraday_cache_lock", threading.Lock()):
            c_intra = getattr(self, "_shared_intraday_cache", None)
            if isinstance(c_intra, dict):
                evicted += len(c_intra)
                c_intra.clear()
        with getattr(self, "_shared_intraday_inflight_lock", threading.Lock()):
            c_inf = getattr(self, "_shared_intraday_inflight", None)
            if isinstance(c_inf, dict):
                evicted += len(c_inf)
                c_inf.clear()
        with getattr(self, "_cycle_quotes_lock", threading.Lock()):
            c_q = getattr(self, "_cycle_quotes_cache", None)
            if isinstance(c_q, dict):
                evicted += len(c_q)
                c_q.clear()
            self._cycle_quotes_ts = 0.0
        for attr in ("_last_cycle_ohlcv_map", "_last_cycle_features_map"):
            m = getattr(self, attr, None)
            if isinstance(m, dict) and m:
                evicted += len(m)
                m.clear()
        with getattr(self, "_lock", threading.Lock()):
            now_ep = aae_facade().time.time()
            ttl_cd = float(getattr(self, "_cooldown_ttl", 600.0) or 600.0)
            for cd_attr in ("_cooldowns", "_dispatch_cooldowns"):
                cd = getattr(self, cd_attr, None)
                if isinstance(cd, dict) and cd:
                    expired = [k for k, ts in cd.items() if (now_ep - float(ts or 0.0)) > ttl_cd]
                    for k in expired:
                        cd.pop(k, None)
                    evicted += len(expired)
        try:
            from engine.detectors.mtf_ote_stoch_payload import trim_session_baseline_oi

            evicted += int(trim_session_baseline_oi() or 0)
        except Exception as exc_trim_oi:
            logger.debug(f"[AutoAlertEngine] Baseline OI trim skipped: {exc_trim_oi}")
        return evicted

    def _get_cycle_quotes(self, symbols: Optional[list[str]] = None) -> dict[str, Any]:
        """

        Batch pre-fetches quotes for the entire watched universe in concurrent chunks of 60.

        Caches in-memory for 15 seconds to eliminate repetitive serial quote queries across detectors.

        Returns a dict mapping normalized keys (e.g. 'NSE:RELIANCE', 'RELIANCE') to Quote objects.

        """

        now = aae_facade().time.monotonic()

        cached_subset: dict[str, Any] = {}

        with self._cycle_quotes_lock:
            if self._cycle_quotes_cache and (now - self._cycle_quotes_ts < self._cycle_quotes_ttl):
                if symbols is None:
                    return dict(self._cycle_quotes_cache)

                all_found = True

                for s in symbols:
                    clean = s.split(":")[-1]

                    val = (
                        self._cycle_quotes_cache.get(s)
                        or self._cycle_quotes_cache.get(clean)
                        or self._cycle_quotes_cache.get(f"NSE:{clean}")
                        or self._cycle_quotes_cache.get(f"BSE:{clean}")
                        or self._cycle_quotes_cache.get(f"MCX:{clean}")
                    )

                    if val is not None:
                        cached_subset[s] = val

                        cached_subset[clean] = val

                    else:
                        all_found = False

                if all_found:
                    return cached_subset

        targets = (
            list(symbols)
            if symbols
            else (list(self._watched_indices) + list(self.watched_equities))
        )

        formatted: list[str] = []

        for s in targets:
            if ":" in s:
                formatted.append(s)

            else:
                exch = self._resolve_index_exchange(s)

                formatted.append(f"{exch}:{s}")

        unique_targets: list[str] = list(dict.fromkeys(formatted))

        # 1. Seed final_map from any cached items already found

        final_map: dict[str, Any] = dict(cached_subset)

        # 2. Check WebSocket stream for any symbols missing from cache (zero REST tokens)
        unresolved_ws = [
            t for t in unique_targets if t not in final_map and t.split(":")[-1] not in final_map
        ]
        if unresolved_ws:
            try:
                from market.websocket import ws_manager

                if getattr(ws_manager, "connected", False):
                    from market.quotes import _ws_quotes
                    from engine.observability import new_correlation_id

                    cid = new_correlation_id("cycle_ws")
                    ws_res = _ws_quotes(unresolved_ws, correlation_id=cid)
                    if ws_res:
                        final_map.update(ws_res)
            except Exception as e_ws_cycle:
                aae_facade()._surface_engine_exception(e_ws_cycle, "cycle_ws_quotes")

        # 3. Only dispatch external REST fetch for symbols still unresolved after cache + WebSocket.
        # When symbols is None (full cycle scan) and not overridden/in pytest, focus REST quotes on
        # Indices + Screener Focus Union + active alerts + rotating 25-symbol breadth slice.

        unresolved_rest = [
            t for t in unique_targets if t not in final_map and t.split(":")[-1] not in final_map
        ]

        if (
            symbols is None
            and unresolved_rest
            and not getattr(self, "_override_watched_equities", False)
            and "PYTEST_CURRENT_TEST" not in os.environ
        ):
            try:
                from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot

                snap = get_fyers_screener_focus_snapshot(include_eod=False, non_blocking=True)
                focus_clean = set(
                    (snap.intraday_movers or [])[:35]
                    + (snap.derivatives_oi_leaders or [])[:15]
                    + (snap.coiling_near_pivot or [])[:15]
                    + (snap.liquid_leaders or [])[:15]
                )
                # Blend real-time WebSocket MarketMatrix movers so breakouts in stream gaps surface cleanly
                try:
                    from engine.market_matrix import get_market_matrix

                    mm_movers = get_market_matrix().get_top_velocity_symbols(top_n=20)
                    for ms in mm_movers or ():
                        focus_clean.add(aae_facade().canonical_alert_symbol(ms))
                except Exception as e_mm_mov:
                    logger.debug(f"[AutoAlertEngine] MarketMatrix movers blend skipped: {e_mm_mov}")
                for idx_s in getattr(self, "_watched_indices", []):
                    focus_clean.add(aae_facade().canonical_alert_symbol(idx_s))
                with self._lock:
                    for al in getattr(self, "_alerts", []):
                        if getattr(al, "is_active", False) and not getattr(
                            al, "is_archived", False
                        ):
                            focus_clean.add(
                                aae_facade().canonical_alert_symbol(getattr(al, "symbol", ""))
                            )

                if focus_clean:
                    focus_rest = [
                        t
                        for t in unresolved_rest
                        if aae_facade().canonical_alert_symbol(t) in focus_clean
                    ]
                    other_rest = [
                        t
                        for t in unresolved_rest
                        if aae_facade().canonical_alert_symbol(t) not in focus_clean
                    ]
                    if other_rest:
                        q_step = int(getattr(self, "_cycle_quote_rot_idx", 0) or 0)
                        self._cycle_quote_rot_idx = q_step + 1
                        slice_sz = 25
                        start = (q_step * slice_sz) % len(other_rest)
                        rot_slice = other_rest[start : start + slice_sz]
                        if len(rot_slice) < slice_sz and len(other_rest) > len(rot_slice):
                            rot_slice.extend(other_rest[: slice_sz - len(rot_slice)])
                        unresolved_rest = focus_rest + rot_slice
                    else:
                        unresolved_rest = focus_rest
            except Exception as e_qfocus:
                logger.debug(f"[AutoAlertEngine] Cycle quote focus slice skipped: {e_qfocus}")

        if unresolved_rest:
            from market.quote_dispatcher import get_quote_dispatcher
            from market.fyers_rate_gate import FyersCallCategory

            rest_map = get_quote_dispatcher().fetch_quotes_batch(
                unresolved_rest,
                category=FyersCallCategory.SCANNER_QUOTE,
            )
            if isinstance(rest_map, dict):
                final_map.update(rest_map)
            # Auto-subscribe newly discovered unresolved targets to WebSocket stream for future zero-cost hits
            try:
                self._auto_subscribe_stream(unresolved_rest)
            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        # 4. Always update cycle cache so all subsequent callers hit RAM (fixes target subset cache bypass)
        with self._cycle_quotes_lock:
            if not self._cycle_quotes_cache:
                self._cycle_quotes_cache = {}
            self._cycle_quotes_cache.update(final_map)
            if symbols is None or not self._cycle_quotes_ts:
                self._cycle_quotes_ts = aae_facade().time.monotonic()
        return final_map

    def _slice_and_rotate_targets(
        self,
        targets: list[str],
        surge_set: set[str],
        max_targets: Optional[int] = None,
        stagger_rotate: bool = True,
        cycle_index: Optional[int] = None,
    ) -> list[str]:
        """Slices and staggers candidate targets so each cycle evaluates at most 15 targets

        (Benchmark Indices + High-Velocity Surge Equities + Staggered Batches of 10).
        """
        if max_targets is None or max_targets <= 0:
            return list(targets)

        if not stagger_rotate:
            return list(targets[:max_targets])

        target_cap = max_targets if max_targets is not None else 15

        lock = getattr(self, "_prioritized_targets_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._prioritized_targets_lock = lock

        with lock:
            if cycle_index is not None:
                c_idx = cycle_index
            else:
                c_idx = getattr(self, "_universe_rotation_cycle", 0)
                self._universe_rotation_cycle = (c_idx + 1) % 1_000_000

        watched_idx = set(
            getattr(
                self,
                "_watched_indices",
                ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"),
            )
        )

        # Benchmark indices (up to 5) anchored at the front of every cycle
        cycle_indices = [s for s in targets if s in watched_idx][:5]

        # Remaining universe consists of equities
        equities_pool = [s for s in targets if s not in watched_idx]

        equity_slots = max(0, target_cap - len(cycle_indices))
        if equity_slots == 0:
            return cycle_indices[:target_cap]

        # Identify surge stocks (propelling into immediate cycle)
        surge_equities = [
            s
            for s in equities_pool
            if s in surge_set
            or s.replace(".NS", "").replace("NSE:", "").strip().upper() in surge_set
        ]
        regular_equities = [s for s in equities_pool if s not in surge_equities]

        selected_surge = surge_equities[:equity_slots]
        remaining_slots = equity_slots - len(selected_surge)

        selected_regular: list[str] = []
        if remaining_slots > 0 and regular_equities:
            batch_size = max(10, target_cap // 2)
            num_batches = max(1, math.ceil(len(regular_equities) / batch_size))
            batch_num = c_idx % num_batches
            start_idx = batch_num * batch_size
            selected_regular = regular_equities[start_idx : start_idx + remaining_slots]
            if len(selected_regular) < remaining_slots and len(regular_equities) > len(
                selected_regular
            ):
                needed = remaining_slots - len(selected_regular)
                selected_regular.extend(regular_equities[:needed])

        cycle_equities = selected_surge + selected_regular
        result = cycle_indices + cycle_equities
        return result[:target_cap]
