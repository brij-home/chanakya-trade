"""
market/history.py
─────────────────
Historical OHLCV data. Fetches via the active broker (Zerodha/Groww/Mock).
Returns pandas DataFrames for downstream analysis.

Intervals supported (Zerodha notation):
    "minute", "3minute", "5minute", "10minute", "15minute",
    "30minute", "60minute", "day"
"""

from __future__ import annotations
import logging
import os

logger = logging.getLogger("market.history")


from datetime import datetime, timedelta
from typing import Any, Optional

import pandas as pd


# ── Interval aliases ─────────────────────────────────────────

INTERVAL_MAP = {
    "5s": "5s",
    "10s": "10s",
    "15s": "15s",
    "30s": "30s",
    "45s": "45s",
    "1m": "minute",
    "3m": "3minute",
    "5m": "5minute",
    "10m": "10minute",
    "15m": "15minute",
    "30m": "30minute",
    "1h": "60minute",
    "60m": "60minute",
    "1d": "day",
    "day": "day",
    "1w": "week",
    "1wk": "week",
    "week": "week",
    "1M": "month",
    "1mo": "month",
    "month": "month",
}


import time
import threading
from collections import OrderedDict

_df_memory_cache_lock = threading.Lock()
MAX_MEMORY_DFS = max(
    64, int(os.environ.get("CHANAKYA_MAX_MEMORY_DFS", "512"))
)  # Bounded working set for laptop RAM stability without unbounded DataFrame heap retention
_df_memory_cache: OrderedDict[str, tuple[float, pd.DataFrame]] = OrderedDict()
_DF_TTL_SECONDS = 3600.0  # 1 hour in-memory cache for daily EOD history (immutable past bars)
_INTRADAY_TTL_SECONDS = 300.0  # 5 minutes in-memory cache for intraday (5m, 15m) bars

_IN_FLIGHT_HISTORY_LOCK = threading.Lock()
_IN_FLIGHT_HISTORY_EVENTS: dict[str, tuple[int, threading.Event, list[Any]]] = {}
_BG_HISTORY_REFRESH_KEYS: set[str] = set()
_RECENT_FLIGHT_RAW: OrderedDict[str, tuple[float, Any, str]] = OrderedDict()
_RECENT_FLIGHT_TTL_SEC = 3.0


def _is_test_runner() -> bool:
    return (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )


def clear_df_memory_cache() -> int:
    """Evict all cached DataFrames from memory. Used by memory_guard under memory pressure."""
    with _df_memory_cache_lock:
        count = len(_df_memory_cache)
        _df_memory_cache.clear()
    with _IN_FLIGHT_HISTORY_LOCK:
        for _, evt_obj, _ in list(_IN_FLIGHT_HISTORY_EVENTS.values()):
            evt_obj.set()
        _IN_FLIGHT_HISTORY_EVENTS.clear()
        _RECENT_FLIGHT_RAW.clear()
    return count


# Register with memory guard sentinel
try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(clear_df_memory_cache)
except Exception as e_suppressed:
    logger.debug(f"[market.history] Non-fatal exception suppressed: {e_suppressed}")


def get_ohlcv(
    symbol: str,
    exchange: str = "NSE",
    interval: str = "day",
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    days: int = 365,
    *,
    as_of: Optional[datetime] = None,
    include_live_candle: bool = False,
    period: Optional[str] = None,
    _skip_swr: bool = False,
    **kwargs,
) -> pd.DataFrame:
    """
    Fetch historical OHLCV data as a DataFrame.

    Args:
        symbol:    Trading symbol e.g. "RELIANCE", "NIFTY 50"
        exchange:  "NSE" | "BSE" | "NFO" | "MCX"
        interval:  Candle size — "day", "1h", "15m", "5m", "1m" etc.
        from_date: Start date (default: today - days)
        to_date:   End date (default: today)
        days:      Lookback in days if from_date not given (max 2000 for day)
        as_of:     Explicit historical cutoff for a reproducible research run.
        include_live_candle: Explicitly add/refresh today's incomplete candle.
            This is disabled by default so backtests never blend live and EOD data.
        period:    Optional yfinance-style period string e.g. "20d", "5d", "1y".
                   Defensively mapped to days if provided.

    Returns:
        DataFrame with columns: date, open, high, low, close, volume
        Index: date (datetime)
    """
    # Defensively map yfinance-style period to days if provided
    orig_from_date = from_date
    if period and isinstance(period, str):
        p = period.strip().lower()
        if p.endswith("d"):
            try:
                days = int(p[:-1])
            except ValueError as e_suppressed:
                logger.debug(f"[market.history] Non-fatal exception suppressed: {e_suppressed}")
        elif p.endswith("mo") or p.endswith("m"):
            try:
                days = int(p.replace("mo", "").replace("m", "")) * 30
            except ValueError as e_suppressed:
                logger.debug(f"[market.history] Non-fatal exception suppressed: {e_suppressed}")
        elif p.endswith("y"):
            try:
                days = int(p[:-1]) * 365
            except ValueError as e_suppressed:
                logger.debug(f"[market.history] Non-fatal exception suppressed: {e_suppressed}")

    # Normalize interval alias
    kite_interval = INTERVAL_MAP.get(interval, interval)
    clean_sym = (
        symbol.upper()
        .replace(".NS", "")
        .replace(".BO", "")
        .replace("NSE:", "")
        .replace("BSE:", "")
        .replace("MCX:", "")
        .replace("CDS:", "")
        .replace("NFO:", "")
        .replace("BFO:", "")
        .strip()
    )
    try:
        from brokers.session import get_data_broker_key

        _brk_key = get_data_broker_key() or "default"
    except Exception:
        _brk_key = "default"
    effective_to = as_of or to_date
    cutoff_key = effective_to.strftime("%Y%m%d%H%M%S") if effective_to else "latest"
    cache_key = f"{_brk_key}_{clean_sym}_{exchange.upper()}_{kite_interval}_{days}_{cutoff_key}_{int(include_live_candle)}"
    norm_intraday_key = f"{_brk_key}_{clean_sym}_{exchange.upper()}_{kite_interval}_intraday_norm"
    now_ts = time.time()

    # Tier 1: Instant In-Memory DataFrame Cache (0.1ms latency)
    is_seconds = str(kite_interval).lower().endswith("s") and kite_interval != "day"
    if is_seconds:
        ttl_limit = 5.0
        days = min(days, 25)
    elif kite_interval == "day":
        ttl_limit = _DF_TTL_SECONDS
    elif kite_interval in ("1m", "1minute", "minute"):
        ttl_limit = 15.0
    elif kite_interval in ("3m", "3minute"):
        ttl_limit = 30.0
    elif kite_interval in ("5m", "5minute"):
        ttl_limit = 45.0
    elif kite_interval in ("15m", "15minute"):
        ttl_limit = 90.0
    else:
        ttl_limit = _INTRADAY_TTL_SECONDS
    is_live_request = (as_of is None) and (
        (not from_date and not to_date)
        or (
            to_date is not None
            and isinstance(to_date, datetime)
            and abs((to_date - datetime.now(to_date.tzinfo or None)).total_seconds()) < 600
        )
    )
    if is_live_request and not _skip_swr:
        from market.ohlcv_utils import is_intraday_ohlcv_fresh

        swr_candidate: Optional[pd.DataFrame] = None
        enforce_intraday_fresh = (
            kite_interval not in ("day", "week", "month")
        ) and not _is_test_runner()
        with _df_memory_cache_lock:
            # 1a. Check exact cache key
            if cache_key in _df_memory_cache:
                stored_ts, cached_df = _df_memory_cache[cache_key]
                eff_ttl = 60.0 if cached_df.empty else ttl_limit
                age_sec = now_ts - stored_ts
                cache_bar_fresh = (
                    True
                    if (not enforce_intraday_fresh or cached_df.empty)
                    else is_intraday_ohlcv_fresh(
                        cached_df, interval=kite_interval, exchange=exchange
                    )
                )
                if age_sec < eff_ttl and cache_bar_fresh:
                    _df_memory_cache.move_to_end(cache_key)
                    return cached_df.copy()
                if (
                    not cached_df.empty
                    and cache_bar_fresh
                    and orig_from_date is None
                    and not _is_test_runner()
                    and age_sec < max(eff_ttl * 2.5, eff_ttl + 120.0)
                ):
                    _df_memory_cache.move_to_end(cache_key)
                    swr_candidate = cached_df.copy()
            # 1b. Check normalized intraday cache key (shares 5d slice across Squeeze, ORB, Options Momentum)
            if (
                swr_candidate is None
                and kite_interval != "day"
                and norm_intraday_key in _df_memory_cache
            ):
                stored_ts, master_df = _df_memory_cache[norm_intraday_key]
                age_master = now_ts - stored_ts
                master_bar_fresh = (
                    True
                    if (not enforce_intraday_fresh or master_df.empty)
                    else is_intraday_ohlcv_fresh(
                        master_df, interval=kite_interval, exchange=exchange
                    )
                )
                if not master_df.empty and age_master < ttl_limit and master_bar_fresh:
                    _df_memory_cache.move_to_end(norm_intraday_key)
                    # Slice for requested days with timezone-aware compatibility
                    cutoff_dt = pd.Timestamp(now_ts - days * 86400, unit="s")
                    if getattr(master_df.index, "tz", None) is not None:
                        cutoff_dt = cutoff_dt.tz_localize("UTC").tz_convert(master_df.index.tz)
                    try:
                        sliced = master_df.loc[master_df.index >= cutoff_dt]
                    except Exception:
                        sliced = master_df.iloc[-min(len(master_df), max(15, days * 75)) :]
                    if sliced.empty:
                        sliced = master_df.iloc[-min(len(master_df), max(15, days * 75)) :]
                    res_df = sliced.copy()
                    if include_live_candle:
                        res_df = inject_live_tick(
                            res_df, symbol=symbol, exchange=exchange, interval=kite_interval
                        )
                    return res_df
        if swr_candidate is not None:
            with _IN_FLIGHT_HISTORY_LOCK:
                spawn_hist_bg = cache_key not in _BG_HISTORY_REFRESH_KEYS
                if spawn_hist_bg:
                    _BG_HISTORY_REFRESH_KEYS.add(cache_key)
            if spawn_hist_bg:

                def _bg_hist_refresh() -> None:
                    try:
                        get_ohlcv(
                            symbol=symbol,
                            exchange=exchange,
                            interval=interval,
                            to_date=effective_to,
                            days=days,
                            include_live_candle=include_live_candle,
                            _skip_swr=True,
                        )
                    except Exception as exc_bg:
                        logger.debug(
                            f"[market.history] Background SWR refresh error for {clean_sym}: {exc_bg}"
                        )
                    finally:
                        with _IN_FLIGHT_HISTORY_LOCK:
                            _BG_HISTORY_REFRESH_KEYS.discard(cache_key)

                threading.Thread(
                    target=_bg_hist_refresh,
                    daemon=True,
                    name=f"SWR-Hist-{clean_sym[:12]}",
                ).start()
            if include_live_candle:
                swr_candidate = inject_live_tick(
                    swr_candidate, symbol=symbol, exchange=exchange, interval=kite_interval
                )
            return swr_candidate

    to_date = effective_to or datetime.now()
    from_date = from_date or (to_date - timedelta(days=days))
    wh_prefix_df: Optional[pd.DataFrame] = None
    wh_delta_from: Optional[datetime] = None

    # Tier 1.5: Local SQLite EOD Store & L1 Process Cache (<1ms)
    if kite_interval == "day" and not as_of:
        try:
            from engine.eod_store import get_ohlcv_batch

            store_map = get_ohlcv_batch([clean_sym], days=max(days, 300))
            if clean_sym in store_map and not store_map[clean_sym].empty:
                stored_df = store_map[clean_sym]
                if from_date or to_date:
                    start_dt = from_date or stored_df.index[0]
                    end_dt = to_date or stored_df.index[-1]
                    sliced = stored_df.loc[start_dt:end_dt]
                else:
                    sliced = stored_df.iloc[-days:] if len(stored_df) > days else stored_df

                # Ensure stored slice is sufficient for requested horizon (e.g. extended backtests)
                min_expected_bars = int(days * 0.6) if days > 100 else min(days, 15)
                from market.calendar import get_latest_trading_day

                # Guard against corrupted future-dated rows masquerading as fresh EOD data
                from config.constants import IST_ZONE as _IST_Z

                today_ist_date = datetime.now(_IST_Z).date()
                if not stored_df.empty and hasattr(stored_df.index, "date"):
                    valid_idx_mask = stored_df.index.date <= today_ist_date
                    if not valid_idx_mask.all():
                        stored_df = stored_df.loc[valid_idx_mask]
                        sliced = stored_df.iloc[-days:] if len(stored_df) > days else stored_df

                latest_completed_session = get_latest_trading_day(exchange=exchange)
                stored_last_date = (
                    stored_df.index[-1].date()
                    if not stored_df.empty and hasattr(stored_df.index[-1], "date")
                    else None
                )
                is_eod_fresh = (
                    stored_last_date is not None and stored_last_date >= latest_completed_session
                ) or (os.environ.get("CHANAKYA_TESTING") == "1")

                if is_eod_fresh and not sliced.empty and len(sliced) >= min_expected_bars:
                    res_df = sliced.copy()
                    if include_live_candle:
                        res_df = inject_live_tick(res_df, symbol=symbol, exchange=exchange)
                    res_df.attrs["provenance"] = {
                        "data_source": "LIVE_ENRICHED"
                        if include_live_candle
                        else "LOCAL_SQLITE_EOD",
                        "provider": "eod_store",
                        "as_of": to_date.isoformat(),
                        "snapshot_id": None,
                        "reproducible": not include_live_candle,
                    }
                    with _df_memory_cache_lock:
                        while len(_df_memory_cache) >= MAX_MEMORY_DFS:
                            _df_memory_cache.popitem(last=False)
                        _df_memory_cache[cache_key] = (now_ts, res_df.copy())
                    return res_df
        except Exception as e_cache:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.history",
                e_cache,
                action_taken="SQLite history cache read fallback",
                reason_prefix=f"analysis_cache_read:{symbol}",
            )

    # Tier 1.6: High-Performance Local Parquet Warehouse (Intraday & Daily)
    if not as_of:
        try:
            from engine.historical_warehouse import historical_warehouse
            from market.calendar import is_market_open
            from config.constants import IST

            now_ist_check = datetime.now(IST)
            is_active_mkt = is_market_open(exchange, ref_dt=now_ist_check)
            bars_possible = 5
            if is_active_mkt and days <= 1:
                m_since_open = max(
                    1, (now_ist_check.hour * 60 + now_ist_check.minute) - (9 * 60 + 15)
                )
                if "1m" in str(kite_interval) or "minute" in str(kite_interval):
                    bars_possible = max(1, m_since_open)
                elif "3m" in str(kite_interval):
                    bars_possible = max(1, m_since_open // 3)
                elif "5m" in str(kite_interval):
                    bars_possible = max(1, m_since_open // 5)
                elif "15m" in str(kite_interval):
                    bars_possible = max(1, m_since_open // 15)
                else:
                    bars_possible = max(1, m_since_open // 30)
                min_wh_bars = min(5, bars_possible)
            else:
                min_wh_bars = 5

            if historical_warehouse.has_bars(
                clean_sym, interval=kite_interval, min_bars=min_wh_bars
            ):
                wh_df = historical_warehouse.load_bars(
                    clean_sym,
                    interval=kite_interval,
                    from_date=orig_from_date,
                    to_date=to_date,
                    days=days,
                )
                if kite_interval == "day":
                    min_expected = max(5, int(days * 0.5)) if days > 1 else 1
                elif "15m" in kite_interval or "15minute" in kite_interval:
                    min_expected = (
                        max(5, int(days * 12))
                        if days > 1
                        else (min(3, bars_possible) if is_active_mkt and days <= 1 else 3)
                    )
                elif "5m" in kite_interval or "5minute" in kite_interval:
                    min_expected = (
                        max(10, int(days * 35))
                        if days > 1
                        else (min(5, bars_possible) if is_active_mkt and days <= 1 else 5)
                    )
                elif "60m" in kite_interval or "60minute" in kite_interval or "1h" in kite_interval:
                    min_expected = max(3, int(days * 3)) if days > 1 else 1
                else:
                    min_expected = (
                        max(5, int(days * 10))
                        if days > 1
                        else (min(3, bars_possible) if is_active_mkt and days <= 1 else 3)
                    )

                # Date coverage guard: Check if warehouse covers the requested historical start horizon
                req_start = from_date or (to_date - timedelta(days=days))
                if hasattr(req_start, "to_pydatetime"):
                    req_start = req_start.to_pydatetime()
                wh_covers_horizon = True
                if not wh_df.empty:
                    wh_start_dt = wh_df.index[0]
                    if hasattr(wh_start_dt, "to_pydatetime"):
                        wh_start_dt = wh_start_dt.to_pydatetime()
                    if wh_start_dt.date() > (req_start.date() + timedelta(days=5)):
                        wh_covers_horizon = False

                # Data Freshness Guard: Ensure warehouse bars reach the latest completed trading session
                is_stale = False
                if not wh_df.empty:
                    try:
                        from market.calendar import is_market_open, get_latest_trading_day

                        from config.constants import IST_ZONE as _IST_Z

                        today_ist_date = datetime.now(_IST_Z).date()
                        if hasattr(wh_df.index, "date"):
                            wh_valid_mask = wh_df.index.date <= today_ist_date
                            if not wh_valid_mask.all():
                                wh_df = wh_df.loc[wh_valid_mask]

                        if wh_df.empty:
                            is_stale = True
                        if not wh_df.empty:
                            latest_bar = wh_df.index[-1]
                            if hasattr(latest_bar, "to_pydatetime"):
                                latest_bar = latest_bar.to_pydatetime()
                            latest_bar_date = latest_bar.date()
                            latest_completed_session = get_latest_trading_day(exchange=exchange)

                        # If cached warehouse bars don't reach the latest completed trading session date,
                        # the warehouse is stale and must refresh from live broker or feed.
                        if not wh_df.empty and (
                            latest_bar_date < latest_completed_session
                            and os.environ.get("CHANAKYA_TESTING") != "1"
                        ):
                            is_stale = True
                        elif not wh_df.empty and (
                            kite_interval != "day"
                            and is_market_open(exchange)
                            and os.environ.get("CHANAKYA_TESTING") != "1"
                        ):
                            from config.constants import IST

                            now_loc = datetime.now(IST).replace(tzinfo=None)
                            age_sec = (now_loc - latest_bar).total_seconds()
                            intv_sec = 300
                            if kite_interval in ("5s", "5second", "5seconds"):
                                intv_sec = 5
                            elif kite_interval in ("10s", "10second", "10seconds"):
                                intv_sec = 10
                            elif kite_interval in ("15s", "15second", "15seconds"):
                                intv_sec = 15
                            elif kite_interval in ("30s", "30second", "30seconds"):
                                intv_sec = 30
                            elif kite_interval in ("45s", "45second", "45seconds"):
                                intv_sec = 45
                            elif kite_interval in ("1m", "1minute", "minute"):
                                intv_sec = 60
                            elif kite_interval in ("3m", "3minute"):
                                intv_sec = 180
                            elif kite_interval in ("5m", "5minute"):
                                intv_sec = 300
                            elif kite_interval in ("15m", "15minute"):
                                intv_sec = 900
                            elif kite_interval in ("30m", "30minute"):
                                intv_sec = 1800
                            elif kite_interval in ("60m", "60minute", "1h"):
                                intv_sec = 3600
                            max_allowed_age = max(intv_sec * 1.5, 15.0 if intv_sec < 60 else 90.0)
                            if age_sec > max_allowed_age:
                                is_stale = True
                    except Exception as e_stale:
                        logger.debug(f"[market.history] Freshness evaluation error: {e_stale}")

                if (
                    not is_stale
                    and wh_covers_horizon
                    and not wh_df.empty
                    and len(wh_df) >= min_expected
                ):
                    res_df = wh_df.copy()
                    if include_live_candle:
                        res_df = inject_live_tick(
                            res_df, symbol=symbol, exchange=exchange, interval=kite_interval
                        )
                    res_df.attrs["provenance"] = {
                        "data_source": "LIVE_ENRICHED"
                        if include_live_candle
                        else "LOCAL_PARQUET_WAREHOUSE",
                        "provider": "historical_warehouse",
                        "as_of": to_date.isoformat(),
                        "snapshot_id": None,
                        "reproducible": not include_live_candle,
                    }
                    with _df_memory_cache_lock:
                        while len(_df_memory_cache) >= MAX_MEMORY_DFS:
                            _df_memory_cache.popitem(last=False)
                        _df_memory_cache[cache_key] = (now_ts, res_df.copy())
                    return res_df
                elif (
                    is_stale
                    and wh_covers_horizon
                    and not wh_df.empty
                    and len(wh_df) >= min_expected
                    and orig_from_date is None
                    and not is_seconds
                ):
                    try:
                        latest_bar_dt = wh_df.index[-1]
                        if hasattr(latest_bar_dt, "to_pydatetime"):
                            latest_bar_dt = latest_bar_dt.to_pydatetime()
                        if getattr(latest_bar_dt, "tzinfo", None) is not None:
                            latest_bar_dt = latest_bar_dt.replace(tzinfo=None)
                        to_naive = (
                            to_date.replace(tzinfo=None)
                            if getattr(to_date, "tzinfo", None)
                            else to_date
                        )
                        from_naive = (
                            from_date.replace(tzinfo=None)
                            if getattr(from_date, "tzinfo", None)
                            else from_date
                        )
                        overlap = (
                            timedelta(days=1) if kite_interval == "day" else timedelta(minutes=30)
                        )
                        cand_delta = max(from_naive, latest_bar_dt - overlap)
                        min_savings_sec = 86400.0 if kite_interval == "day" else 3600.0
                        if (
                            cand_delta < to_naive
                            and (cand_delta - from_naive).total_seconds() >= min_savings_sec
                        ):
                            wh_prefix_df = wh_df.copy()
                            wh_delta_from = cand_delta
                    except Exception as e_delta:
                        logger.debug(f"[market.history] Warehouse delta calc skipped: {e_delta}")
        except Exception as e_suppressed:
            logger.debug(f"[market.history] Warehouse load non-fatal exception: {e_suppressed}")

    # Tier 2: Fast SQLite analysis_cache for recent daily candles (15m TTL)
    raw = None
    is_partial_provider_data = False
    if kite_interval == "day":
        try:
            from engine.analysis_cache import cache_get
            from market.calendar import get_latest_trading_day

            cached_rows = cache_get(f"ohlcv_{cache_key}", namespace="history", max_age_seconds=900)
            if cached_rows and isinstance(cached_rows, list) and len(cached_rows) >= 10:
                latest_completed_session = get_latest_trading_day(exchange=exchange)
                last_dt_val = cached_rows[-1].get("date")
                last_row_date = None
                if isinstance(last_dt_val, str) and len(last_dt_val) >= 10:
                    try:
                        last_row_date = datetime.strptime(last_dt_val[:10], "%Y-%m-%d").date()
                    except Exception as e_date:
                        logger.debug(
                            f"[market.history] Date parse exception for cache date {last_dt_val}: {e_date}"
                        )
                if (
                    last_row_date is None
                    or last_row_date >= latest_completed_session
                    or os.environ.get("CHANAKYA_TESTING") == "1"
                ):
                    raw = cached_rows
                else:
                    logger.debug(
                        f"[market.history] Tier 2 analysis_cache daily bars stale ({last_row_date} < {latest_completed_session}), refreshing"
                    )
        except Exception as e_cache:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.history",
                e_cache,
                action_taken="SQLite history cache read fallback",
                reason_prefix=f"analysis_cache_read:{symbol}",
            )

    provider_name = "cache"
    snapshot_id: Optional[str] = None

    # A requested as-of daily analysis must replay a stored snapshot if one is
    # available.  It must not silently re-fetch changed vendor history.
    canonical_id = None
    if kite_interval == "day":
        try:
            from market.eod_store import load_eod_snapshot
            from market.instruments import resolve_canonical_instrument

            canonical_id = resolve_canonical_instrument(f"{exchange}:{clean_sym}").instrument_id
            snapshot = load_eod_snapshot(
                canonical_id,
                as_of_date=to_date.date().isoformat() if as_of else None,
            )
            if snapshot and as_of:
                raw = snapshot["rows"]
                provider_name = snapshot["provider"]
                snapshot_id = snapshot["snapshot_id"]
        except Exception as e_eod:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.history",
                e_eod,
                action_taken="EOD snapshot replay fallback",
                reason_prefix=f"eod_snapshot_read:{symbol}",
            )

    # Tier 2.8: 24x7 Crypto Provider (Binance REST & Stream)
    from config.market_universes import CRYPTO_BASE_ASSETS, CRYPTO_SYMBOLS

    is_crypto = (
        exchange.upper() in ("CRYPTO", "BINANCE")
        or symbol.upper().startswith("CRYPTO:")
        or clean_sym in CRYPTO_SYMBOLS
        or clean_sym in CRYPTO_BASE_ASSETS
        or clean_sym.endswith(("USDT", "USDC"))
    )
    if not raw and is_crypto:
        try:
            from market.crypto_stream import crypto_stream

            limit_count = min(max(days * (24 if kite_interval != "day" else 1), 50), 500)
            c_df = crypto_stream.get_klines(clean_sym, interval=kite_interval, limit=limit_count)
            if not c_df.empty:
                raw = []
                for dt, row in c_df.iterrows():
                    raw.append(
                        {
                            "date": dt.isoformat() if hasattr(dt, "isoformat") else str(dt),
                            "open": float(row["open"]),
                            "high": float(row["high"]),
                            "low": float(row["low"]),
                            "close": float(row["close"]),
                            "volume": float(row["volume"]),
                        }
                    )
                provider_name = "binance"
        except Exception as e_crypto:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.history",
                e_crypto,
                action_taken="Crypto klines stream read fallback",
                reason_prefix=f"crypto_klines:{symbol}",
            )

    # Tier 2.85: TickWarehouse Seconds Bars (5s/10s/15s/30s/45s) from live recorded ticks
    _sec_intervals = {"5s": 5, "10s": 10, "15s": 15, "30s": 30, "45s": 45}
    if not raw and not as_of and kite_interval in _sec_intervals and days <= 1 and not is_crypto:
        try:
            from engine.tick_warehouse import get_tick_warehouse

            sec_df = get_tick_warehouse().build_seconds_bars(
                f"{exchange}:{clean_sym}" if ":" not in symbol else symbol,
                interval_sec=_sec_intervals[kite_interval],
            )
            if sec_df is None or sec_df.empty:
                sec_df = get_tick_warehouse().build_seconds_bars(
                    clean_sym, interval_sec=_sec_intervals[kite_interval]
                )
            if sec_df is not None and len(sec_df) >= 5:
                sec_df.attrs["provenance"] = {
                    "data_source": "TICK_WAREHOUSE_SECONDS",
                    "provider": "tick_warehouse",
                    "as_of": to_date.isoformat(),
                    "snapshot_id": None,
                    "reproducible": False,
                }
                return sec_df
        except Exception as e_tw_sec:
            logger.debug(f"[market.history] TickWarehouse seconds bars note: {e_tw_sec}")

    # Tier 2.9: In-RAM Synthesized Intraday Bars (LiveCandleWeaver / MarketMatrix)
    # Serves streaming WebSocket bars in 0.1ms without hitting broker REST /history endpoints
    if not raw and not as_of and kite_interval != "day" and days <= 3 and not is_crypto:
        try:
            from engine.market_matrix import get_market_matrix

            tf_map = {
                "minute": "1m",
                "1m": "1m",
                "1minute": "1m",
                "3minute": "3m",
                "3m": "3m",
                "5minute": "5m",
                "5m": "5m",
                "15minute": "15m",
                "15m": "15m",
                "30minute": "30m",
                "30m": "30m",
                "60minute": "60m",
                "60m": "60m",
                "1h": "60m",
            }
            tf = tf_map.get(kite_interval)
            if tf:
                mm_df = get_market_matrix().get_candles_df(
                    clean_sym, timeframe=tf, limit=max(30, days * 75)
                )
                min_mm_bars = 1 if days <= 1 else 3
                if mm_df is not None and len(mm_df) >= min_mm_bars:
                    from market.ohlcv_utils import is_intraday_ohlcv_fresh

                    is_mm_fresh = _is_test_runner() or is_intraday_ohlcv_fresh(
                        mm_df, interval=kite_interval, exchange=exchange
                    )
                    if is_mm_fresh:
                        res_mm = mm_df.copy()
                        if include_live_candle:
                            res_mm = inject_live_tick(
                                res_mm, symbol=symbol, exchange=exchange, interval=kite_interval
                            )
                        res_mm.attrs["provenance"] = {
                            "data_source": "LIVE_RAM_MATRIX",
                            "provider": "market_matrix",
                            "as_of": to_date.isoformat(),
                            "snapshot_id": None,
                            "reproducible": False,
                        }
                        with _df_memory_cache_lock:
                            while len(_df_memory_cache) >= MAX_MEMORY_DFS:
                                _df_memory_cache.popitem(last=False)
                            _df_memory_cache[cache_key] = (now_ts, res_mm.copy())
                        return res_mm
                    logger.debug(
                        f"[market.history] Skipping stale MarketMatrix {tf} bars for {clean_sym}; falling through to broker REST /history."
                    )
        except Exception as e_mm:
            logger.debug(f"[market.history] MarketMatrix check non-fatal: {e_mm}")

    # Tier 2.95: In-RAM Real-Time Quote Candle Synthesizer (<0.01ms)
    # During active market sessions for today's intraday bars (days <= 1), synthesize from streaming WebSocket Quote
    if not raw and not as_of and kite_interval != "day" and days <= 1 and not is_crypto:
        try:
            from market.calendar import is_market_open
            from config.constants import IST

            now_ist_synth = datetime.now(IST)
            if is_market_open(exchange, ref_dt=now_ist_synth):
                from market.quotes import _QUOTE_CACHE, _quote_cache_lock

                cached_entry = None
                with _quote_cache_lock:
                    for k in (clean_sym, f"{exchange}:{clean_sym}", f"{clean_sym}.NS"):
                        if k in _QUOTE_CACHE:
                            cached_entry = _QUOTE_CACHE[k]
                            break
                if cached_entry:
                    _, q = cached_entry
                    o = float(getattr(q, "open", 0.0) or 0.0)
                    c = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
                    if o > 0 and c > 0:
                        h = float(getattr(q, "high", max(o, c)) or max(o, c))
                        l = float(getattr(q, "low", min(o, c)) or min(o, c))
                        v = float(getattr(q, "volume", 0) or 0.0)
                        now_bar_dt = now_ist_synth.replace(second=0, microsecond=0)
                        synth_df = pd.DataFrame(
                            [
                                {
                                    "date": now_bar_dt,
                                    "open": o,
                                    "high": h,
                                    "low": l,
                                    "close": c,
                                    "volume": v,
                                }
                            ]
                        ).set_index("date")
                        synth_df.attrs["provenance"] = {
                            "data_source": "WS_QUOTE_SYNTHESIS",
                            "provider": getattr(q, "provider", "websocket"),
                            "as_of": to_date.isoformat(),
                            "snapshot_id": None,
                            "reproducible": False,
                        }
                        with _df_memory_cache_lock:
                            while len(_df_memory_cache) >= MAX_MEMORY_DFS:
                                _df_memory_cache.popitem(last=False)
                            _df_memory_cache[cache_key] = (now_ts, synth_df.copy())
                        return synth_df
        except Exception as e_synth:
            logger.debug(f"[market.history] Quote candle synthesis non-fatal: {e_synth}")

    # Tier 3: explicit data-provider API → yfinance → disk cache with in-flight coalescing.
    # CRITICAL: Indian equity brokers (Fyers, Zerodha, etc.) do not host crypto assets.
    follower_timed_out = False
    if not raw and not is_crypto:
        flight_key = f"{_brk_key}:{clean_sym}:{exchange}:{kite_interval}:{orig_from_date}:{effective_to}:{days}:{as_of}"
        is_leader = False
        reused_recent = False
        is_reentrant = False
        current_tid = threading.get_ident()
        evt: Optional[threading.Event] = None
        box: Optional[list[Any]] = None

        with _IN_FLIGHT_HISTORY_LOCK:
            if flight_key in _IN_FLIGHT_HISTORY_EVENTS:
                leader_tid, evt, box = _IN_FLIGHT_HISTORY_EVENTS[flight_key]
                if leader_tid == current_tid:
                    is_reentrant = True
            else:
                recent = _RECENT_FLIGHT_RAW.get(flight_key)
                if recent is not None and (time.monotonic() - recent[0]) < _RECENT_FLIGHT_TTL_SEC:
                    raw = recent[1]
                    provider_name = recent[2] or "broker_coalesced"
                    reused_recent = True
                else:
                    _RECENT_FLIGHT_RAW.pop(flight_key, None)
                    is_leader = True
                    evt = threading.Event()
                    box = [None, None]  # [raw, provider_name]
                    _IN_FLIGHT_HISTORY_EVENTS[flight_key] = (current_tid, evt, box)

        if reused_recent:
            pass
        elif not is_leader and not is_reentrant and evt is not None and box is not None:
            # Follower thread: wait for leader to complete fetch without issuing duplicate broker calls
            if evt.wait(timeout=15.0):
                if box[0] is not None:
                    raw = box[0]
                    provider_name = box[1] or "broker_coalesced"
            else:
                follower_timed_out = True
        else:
            try:
                from brokers.session import get_data_broker, get_data_broker_key, get_all_brokers

                broker = get_data_broker()
                pri_key = get_data_broker_key() or "broker"
                req_broker_from = wh_delta_from if wh_delta_from is not None else from_date
                # Proactive standby offload ONLY on Fyers RED congestion (never YELLOW/ORANGE)
                # when standby has no divergence veto and caller has >=4s deadline headroom.
                offloaded_to_standby = False
                if (
                    not _is_test_runner()
                    and not getattr(broker, "_is_mock", False)
                    and pri_key == "fyers"
                    and not is_seconds
                    and days <= 90
                ):
                    try:
                        from brokers.session import get_standby_data_brokers
                        from market.feed_watchdog import is_standby_healthy_for_offload
                        from market.fyers_rate_gate import get_fyers_rate_gate

                        cg_tier = str(
                            get_fyers_rate_gate().get_diagnostics().get("congestion_tier", "GREEN")
                        ).upper()
                        if cg_tier == "RED":
                            for sec_key, sec_broker in get_standby_data_brokers().items():
                                if not is_standby_healthy_for_offload(sec_key):
                                    continue
                                if hasattr(sec_broker, "get_historical_data"):
                                    sec_raw = sec_broker.get_historical_data(
                                        symbol=symbol,
                                        exchange=exchange,
                                        interval=kite_interval,
                                        from_date=req_broker_from,
                                        to_date=to_date,
                                    )
                                    if sec_raw:
                                        raw = sec_raw
                                        provider_name = sec_key
                                        is_partial_provider_data = bool(
                                            getattr(sec_broker, "_last_history_partial", False)
                                        )
                                        offloaded_to_standby = True
                                        logger.info(
                                            f"[market.history] Read-offloaded {symbol} ({kite_interval}) to healthy standby ({sec_key}) under Fyers {cg_tier}."
                                        )
                                        break
                    except (ImportError, AttributeError, NameError, TypeError):
                        raise
                    except Exception as exc_off_h:
                        logger.warning(
                            f"[market.history] Congestion read-offload failed for {symbol}: {exc_off_h}"
                        )

                # Only use broker for real data — skip if it's the mock broker or already offloaded
                if not offloaded_to_standby and not getattr(broker, "_is_mock", False):
                    try:
                        raw = broker.get_historical_data(
                            symbol=symbol,
                            exchange=exchange,
                            interval=kite_interval,
                            from_date=req_broker_from,
                            to_date=to_date,
                        )
                        if raw:
                            provider_name = pri_key
                            partial_fn = getattr(broker, "get_last_history_partial", None)
                            is_partial_provider_data = bool(
                                partial_fn()
                                if callable(partial_fn)
                                else getattr(broker, "_last_history_partial", False)
                            )
                    except Exception as e_pri_hist:
                        logger.debug(
                            f"[market.history] Primary broker ({pri_key}) history failed: {e_pri_hist}"
                        )

                # Secondary broker failover (e.g. Flattrade) before falling back to yfinance
                if not raw and not getattr(broker, "_is_mock", False):
                    _skip_sec_hist = False
                    try:
                        from market.fyers_rate_gate import get_thread_rate_deadline

                        _dl = get_thread_rate_deadline()
                        if _dl is not None and (float(_dl) - time.monotonic()) < 6.0:
                            _skip_sec_hist = True
                    except (ImportError, AttributeError, NameError, TypeError):
                        raise
                    except Exception as e_dl:
                        logger.debug(f"[market.history] Thread deadline lookup failed: {e_dl}")

                    all_connected = {} if _skip_sec_hist else get_all_brokers()
                    for sec_key, sec_broker in all_connected.items():
                        if sec_key == pri_key or getattr(sec_broker, "_is_mock", False):
                            continue
                        try:
                            from market.feed_watchdog import has_recent_divergence_veto

                            if has_recent_divergence_veto(sec_key):
                                logger.warning(
                                    "[market.history] Skipping %s failover for %s due to active feed divergence veto.",
                                    sec_key,
                                    symbol,
                                )
                                continue
                        except (ImportError, AttributeError, NameError, TypeError):
                            raise
                        except Exception as e_div:
                            logger.debug(f"[market.history] Divergence veto check error: {e_div}")
                        if sec_key == "flattrade":
                            try:
                                from market.flattrade_rate_gate import get_flattrade_rate_gate

                                rg = get_flattrade_rate_gate()
                                if (
                                    getattr(rg, "_cooldown_until", 0.0) > time.time()
                                    or len(getattr(rg, "_waiters", ())) >= 2
                                ):
                                    logger.debug(
                                        "[market.history] Skipping saturated Flattrade TPSeries failover for %s",
                                        symbol,
                                    )
                                    continue
                            except (ImportError, AttributeError, NameError, TypeError):
                                raise
                            except Exception as e_rg:
                                logger.debug(
                                    f"[market.history] Flattrade rate gate check error: {e_rg}"
                                )
                        if hasattr(sec_broker, "get_historical_data"):
                            try:
                                sec_raw = sec_broker.get_historical_data(
                                    symbol=symbol,
                                    exchange=exchange,
                                    interval=kite_interval,
                                    from_date=req_broker_from,
                                    to_date=to_date,
                                )
                                if sec_raw:
                                    raw = sec_raw
                                    provider_name = sec_key
                                    is_partial_provider_data = bool(
                                        getattr(sec_broker, "_last_history_partial", False)
                                    )
                                    logger.info(
                                        f"[market.history] 🔄 Secondary broker failover ({sec_key}) succeeded for {symbol} ({len(raw)} bars)"
                                    )
                                    break
                            except Exception as e_sec_hist:
                                logger.debug(
                                    f"[market.history] Secondary broker ({sec_key}) history failed: {e_sec_hist}"
                                )
                elif getattr(broker, "_is_mock", False):
                    # Mock broker: use yfinance
                    raw = _yfinance_fallback(symbol, exchange, kite_interval, from_date, to_date)
                    provider_name = "yfinance"
            except Exception as e_flight:
                from engine.telemetry import record_throttled_incident

                record_throttled_incident(
                    "market.history",
                    e_flight,
                    action_taken="In-flight broker history fetch failed",
                    reason_prefix=f"history_fetch:{symbol}:{kite_interval}",
                )
            finally:
                if box is not None and evt is not None:
                    box[0] = raw
                    box[1] = provider_name
                    with _IN_FLIGHT_HISTORY_LOCK:
                        if raw:
                            while len(_RECENT_FLIGHT_RAW) >= 64:
                                _RECENT_FLIGHT_RAW.popitem(last=False)
                            _RECENT_FLIGHT_RAW[flight_key] = (time.monotonic(), raw, provider_name)
                        _IN_FLIGHT_HISTORY_EVENTS.pop(flight_key, None)
                    evt.set()

    if (
        raw
        and not is_crypto
        and not is_partial_provider_data
        and provider_name not in ("disk_cache", "cache")
    ):
        try:
            from engine.historical_warehouse import historical_warehouse

            df_to_save = pd.DataFrame(raw)
            historical_warehouse.save_bars(
                clean_sym, interval=kite_interval, df=df_to_save, provider=provider_name
            )
        except Exception as e_save:
            logger.debug(f"[market.history] Auto-saving broker bars to warehouse: {e_save}")

    if not raw and kite_interval not in ("5s", "10s", "15s", "30s", "45s"):
        raw = _yfinance_fallback(symbol, exchange, kite_interval, from_date, to_date)
        provider_name = "yfinance"
        # Cache successful daily fetches to disk for offline fallback
        if raw and kite_interval == "day":
            save_ohlcv_cache(f"ohlcv_{symbol}", raw)

    if not raw and kite_interval == "day":
        # Tier 4: disk cache — strictly for daily EOD series (never contaminate intraday slots)
        raw, _ = load_ohlcv_cache(f"ohlcv_{symbol}")
        provider_name = "disk_cache"

    # Persist in SQLite cache for 15 minutes
    if raw and kite_interval == "day" and len(raw) >= 10:
        try:
            from engine.analysis_cache import cache_set

            cache_set(f"ohlcv_{cache_key}", raw, namespace="history", ttl_minutes=15)
        except Exception as e_cache_set:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.history",
                e_cache_set,
                action_taken="SQLite history cache write skipped",
                reason_prefix=f"analysis_cache_write:{symbol}",
            )

        # Persist an immutable local EOD snapshot for later reproducible runs.
        try:
            from market.eod_store import save_eod_snapshot
            from market.instruments import resolve_canonical_instrument

            canonical_id = (
                canonical_id
                or resolve_canonical_instrument(f"{exchange}:{clean_sym}").instrument_id
            )
            snapshot_id = save_eod_snapshot(
                canonical_instrument_id=canonical_id,
                provider=provider_name,
                provider_symbol=f"{exchange}:{clean_sym}",
                as_of_date=to_date.date().isoformat(),
                rows=raw,
                data_quality="DELAYED"
                if provider_name in {"yfinance", "disk_cache"}
                else "VERIFIED",
            )
        except Exception as e_eod_save:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.history",
                e_eod_save,
                action_taken="Immutable EOD snapshot persistence failed",
                reason_prefix=f"eod_snapshot_save:{symbol}",
            )

    if not raw:
        # Tier 4.5: Mathematical Resampling from Daily Bars for Weekly / Monthly Intervals
        if kite_interval in ("week", "month"):
            try:
                lookback_days = max(days * 7 if kite_interval == "week" else days * 30, 90)
                df_day_base = get_ohlcv(
                    symbol=symbol,
                    exchange=exchange,
                    interval="day",
                    from_date=from_date,
                    to_date=to_date,
                    days=lookback_days,
                    as_of=as_of,
                    include_live_candle=include_live_candle,
                )
                if df_day_base is not None and len(df_day_base) >= 5:
                    col_map = {"open": "first", "high": "max", "low": "min", "close": "last"}
                    if "volume" in df_day_base.columns:
                        col_map["volume"] = "sum"
                    freq = "W-FRI" if kite_interval == "week" else "ME"
                    try:
                        resampled_df = df_day_base.resample(freq).agg(col_map).dropna()
                    except ValueError:
                        resampled_df = df_day_base.resample("M").agg(col_map).dropna()

                    if not resampled_df.empty:
                        resampled_df.attrs["provenance"] = {
                            "data_source": "RESAMPLED_FROM_DAILY",
                            "provider": "resampler",
                            "as_of": to_date.isoformat(),
                            "snapshot_id": None,
                            "reproducible": not include_live_candle,
                        }
                        with _df_memory_cache_lock:
                            while len(_df_memory_cache) >= MAX_MEMORY_DFS:
                                _df_memory_cache.popitem(last=False)
                            _df_memory_cache[cache_key] = (now_ts, resampled_df.copy())
                        return resampled_df
            except Exception as e_resample:
                logger.debug(
                    f"[market.history] Daily to {kite_interval} resample error: {e_resample}"
                )

        empty_df = pd.DataFrame(columns=["date", "open", "high", "low", "close", "volume"])
        if not follower_timed_out:
            with _df_memory_cache_lock:
                while len(_df_memory_cache) >= MAX_MEMORY_DFS:
                    _df_memory_cache.popitem(last=False)
                _df_memory_cache[cache_key] = (now_ts, empty_df)
        return empty_df

    df = pd.DataFrame(raw)
    if df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    if "date" not in df.columns:
        if "Date" in df.columns:
            df = df.rename(columns={"Date": "date"})
        elif "timestamp" in df.columns:
            df = df.rename(columns={"timestamp": "date"})
        elif "datetime" in df.columns:
            df = df.rename(columns={"datetime": "date"})
        elif isinstance(df.index, pd.DatetimeIndex):
            df = df.reset_index().rename(columns={df.index.name or "index": "date"})
    if exchange.upper() in ("NSE", "BSE", "NFO", "MCX", "CDS"):
        # Distinguish numeric Unix epochs (which are UTC) from Indian exchange date/datetime strings
        is_numeric_epoch = pd.api.types.is_numeric_dtype(df["date"])
        if is_numeric_epoch:
            dt_col = (
                pd.to_datetime(df["date"], unit="s", utc=True)
                .dt.tz_convert("Asia/Kolkata")
                .dt.tz_localize(None)
            )
        else:
            sample_vals = df["date"].astype(str).head(5).tolist()
            looks_iso = any(len(v) >= 10 and v[4:5] == "-" and v[7:8] == "-" for v in sample_vals)
            raw_dt = (
                pd.to_datetime(df["date"], format="mixed")
                if looks_iso
                else pd.to_datetime(df["date"], format="mixed", dayfirst=True)
            )
            if raw_dt.dt.tz is not None:
                dt_col = raw_dt.dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
            else:
                # Naive exchange date/time strings from Indian brokers represent IST wall-clock
                dt_col = raw_dt
        if kite_interval == "day":
            dt_col = dt_col.dt.normalize()
        df["date"] = dt_col
    else:
        df["date"] = pd.to_datetime(df["date"], utc=True).dt.tz_localize(None)
    df = df.set_index("date")
    df = df[["open", "high", "low", "close", "volume"]].astype(float)
    df = df[~df.index.duplicated(keep="last")]
    df = df.dropna(subset=["open", "high", "low", "close"])
    df = df.sort_index()

    # Reject corrupted future-dated bars (e.g. DD/MM vs MM/DD date inversion)
    if not df.empty and isinstance(df.index, pd.DatetimeIndex):
        from config.constants import IST_ZONE as _IST_Z

        today_ist_ts = pd.Timestamp(datetime.now(_IST_Z).date())
        future_mask = df.index.normalize() > today_ist_ts
        if future_mask.any():
            logger.warning(
                f"[market.history] Dropping {int(future_mask.sum())} future-dated bar(s) "
                f"(> {today_ist_ts.date()}) for {clean_sym}"
            )
            df = df[~future_mask]

    # Prevent daily midnight / 05:30 IST placeholder timestamps from contaminating intraday intervals
    if (
        not df.empty
        and isinstance(df.index, pd.DatetimeIndex)
        and kite_interval not in ("day", "week", "month")
        and not is_crypto
    ):
        hm_pairs = set(zip(df.index.hour.tolist(), df.index.minute.tolist()))
        if hm_pairs.issubset({(0, 0), (5, 30)}):
            logger.warning(
                f"[market.history] Rejected daily-timestamped bars for intraday interval={kite_interval} "
                f"on {clean_sym} (provider={provider_name}) to avoid 05:30:00 contamination"
            )
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    # Stitch Parquet warehouse historical prefix onto freshly fetched delta tail
    delta_merged = False
    if wh_prefix_df is not None and not wh_prefix_df.empty and not df.empty:
        try:
            prefix = wh_prefix_df.copy()
            if getattr(prefix.index, "tz", None) is not None:
                prefix.index = prefix.index.tz_convert("Asia/Kolkata").tz_localize(None)
            combined = pd.concat([prefix[["open", "high", "low", "close", "volume"]], df])
            combined = combined[~combined.index.duplicated(keep="last")].sort_index()
            from_naive = (
                from_date.replace(tzinfo=None) if getattr(from_date, "tzinfo", None) else from_date
            )
            to_naive = to_date.replace(tzinfo=None) if getattr(to_date, "tzinfo", None) else to_date
            if kite_interval == "day":
                from_naive = from_naive.replace(hour=0, minute=0, second=0, microsecond=0)
            df = combined.loc[from_naive:to_naive].copy()
            delta_merged = True
        except Exception as e_merge:
            logger.debug(f"[market.history] Delta prefix stitch skipped for {clean_sym}: {e_merge}")

    # Live/incomplete candle enrichment is opt-in and is never cached as EOD.
    if include_live_candle and not df.empty:
        df = inject_live_tick(df, symbol=symbol, exchange=exchange, interval=kite_interval)

    df.attrs["provenance"] = {
        "data_source": (
            "PARTIAL_DATA"
            if is_partial_provider_data
            else ("LIVE_ENRICHED" if include_live_candle else "HISTORICAL_EOD")
        ),
        "provider": provider_name,
        "as_of": to_date.isoformat(),
        "snapshot_id": snapshot_id,
        "reproducible": bool(snapshot_id)
        and not include_live_candle
        and not is_partial_provider_data,
        "is_partial": is_partial_provider_data,
        "delta_sync": delta_merged,
    }

    # Save into Local SQLite EOD Store for universe-wide reuse (skip truncated PARTIAL_DATA series)
    if kite_interval == "day" and not df.empty and not as_of and not is_partial_provider_data:
        try:
            from engine.eod_store import save_ohlcv_batch

            save_ohlcv_batch({clean_sym: df.copy()})
        except Exception as e_store_save:
            from engine.telemetry import record_throttled_incident

            record_throttled_incident(
                "market.history",
                e_store_save,
                action_taken="Local SQLite EOD batch save failed",
                reason_prefix=f"eod_store_save:{symbol}",
            )

    # Save into local Parquet Warehouse (both intraday and daily) with normalized IST timestamps
    if not df.empty and len(df) >= 5 and not as_of and not is_partial_provider_data:
        try:
            from engine.historical_warehouse import historical_warehouse

            historical_warehouse.save_bars(
                clean_sym, interval=kite_interval, df=df.copy(), provider=provider_name
            )
        except Exception as e_suppressed:
            logger.debug(f"[market.history] Warehouse save non-fatal exception: {e_suppressed}")

    # Save into Tier 1 In-Memory Cache (bounded LRU max MAX_MEMORY_DFS)
    if not df.empty:
        with _df_memory_cache_lock:
            # Enforce max limit by evicting oldest item
            while len(_df_memory_cache) >= MAX_MEMORY_DFS:
                _df_memory_cache.popitem(last=False)
            _df_memory_cache[cache_key] = (now_ts, df.copy())
            if kite_interval != "day":
                _df_memory_cache[norm_intraday_key] = (now_ts, df.copy())

    return df


def inject_live_tick(
    df: pd.DataFrame,
    symbol: str,
    exchange: str = "NSE",
    interval: str = "day",
) -> pd.DataFrame:
    """
    Overlays the current second's live tick (LTP, Day High/Low, Volume) onto the OHLCV DataFrame.
    Strictly gates execution by active market trading hours: never synthesizes or injects phantom
    candles when the market is closed, on weekends, or on trading holidays.
    """
    try:
        from market.calendar import is_market_open

        if not is_market_open(exchange):
            return df

        from market.quotes import get_quote
        import zoneinfo

        if hasattr(df.index, "tz") and df.index.tz is not None:
            df.index = df.index.tz_localize(None)

        inst = f"{exchange}:{symbol}"
        quotes = get_quote([inst], ws_only=True)
        q = quotes.get(inst)
        if not q or q.last_price <= 0:
            return df

        ist_zone = zoneinfo.ZoneInfo("Asia/Kolkata")
        now = datetime.now(ist_zone).replace(tzinfo=None)
        today_date = pd.Timestamp(now.date())

        is_intraday = str(interval).lower() in {
            "minute",
            "1minute",
            "3minute",
            "3m",
            "5minute",
            "5m",
            "10minute",
            "10m",
            "15minute",
            "15m",
            "30minute",
            "30m",
            "60minute",
            "1h",
            "60m",
        }

        if df.empty:
            bar_time = pd.Timestamp(now) if is_intraday else today_date
            bar_open = float(q.open or q.last_price)
            bar_close = float(q.last_price)
            bar_high = max(float(q.high or q.last_price), bar_open, bar_close)
            bar_low = min(float(q.low or q.last_price), bar_open, bar_close)
            new_row = pd.DataFrame(
                [
                    {
                        "open": bar_open,
                        "high": bar_high,
                        "low": bar_low,
                        "close": bar_close,
                        "volume": float(q.volume or 0.0),
                    }
                ],
                index=[bar_time],
            )
            return new_row

        last_idx = df.index[-1]
        last_date = pd.Timestamp(last_idx).date() if hasattr(last_idx, "date") else None

        if is_intraday:
            # Determine interval duration in minutes
            interval_mins = 15
            low_inv = str(interval).lower()
            if "1m" in low_inv or low_inv == "minute":
                interval_mins = 1
            elif "3m" in low_inv:
                interval_mins = 3
            elif "5m" in low_inv:
                interval_mins = 5
            elif "10m" in low_inv:
                interval_mins = 10
            elif "30m" in low_inv:
                interval_mins = 30
            elif "60m" in low_inv or "1h" in low_inv:
                interval_mins = 60

            mins_elapsed = (now - last_idx).total_seconds() / 60.0

            if mins_elapsed < interval_mins and last_date == now.date():
                # Still within the active candle: update high, low, close and accumulate delta volume
                cur_close = float(q.last_price)
                df.loc[last_idx, "close"] = cur_close
                df.loc[last_idx, "high"] = max(float(df.loc[last_idx, "high"]), cur_close)
                df.loc[last_idx, "low"] = min(float(df.loc[last_idx, "low"]), cur_close)
                if "volume" in df.columns and getattr(q, "volume", None) and float(q.volume) > 0:
                    today_mask = df.index.date == last_date
                    prior_today_vol = (
                        float(df.loc[today_mask, "volume"].iloc[:-1].sum())
                        if int(today_mask.sum()) > 1
                        else 0.0
                    )
                    bar_vol_est = max(0.0, float(q.volume) - prior_today_vol)
                    if bar_vol_est > float(df.loc[last_idx, "volume"] or 0.0):
                        df.loc[last_idx, "volume"] = bar_vol_est
            else:
                # Interval elapsed: start new bucketed bar
                bucket_min = (now.minute // interval_mins) * interval_mins
                new_bar_time = now.replace(minute=bucket_min, second=0, microsecond=0)
                if new_bar_time > last_idx and new_bar_time.date() == now.date():
                    bar_close = float(q.last_price)
                    if last_date == now.date():
                        # Subsequent intraday bar: anchor open to prior bar close rather than full-day OHLC
                        bar_open = float(df.loc[last_idx, "close"])
                        bar_high = max(bar_open, bar_close)
                        bar_low = min(bar_open, bar_close)
                        today_mask = df.index.date == last_date
                        prior_today_vol = (
                            float(df.loc[today_mask, "volume"].sum())
                            if "volume" in df.columns and int(today_mask.sum()) > 0
                            else 0.0
                        )
                        bar_vol = max(0.0, float(q.volume or 0.0) - prior_today_vol)
                    else:
                        bar_open = float(q.open or bar_close)
                        bar_high = max(float(q.high or bar_close), bar_open, bar_close)
                        bar_low = min(float(q.low or bar_close), bar_open, bar_close)
                        bar_vol = float(q.volume or 0.0)
                    new_row = pd.DataFrame(
                        [
                            {
                                "open": bar_open,
                                "high": bar_high,
                                "low": bar_low,
                                "close": bar_close,
                                "volume": bar_vol,
                            }
                        ],
                        index=[new_bar_time],
                    )
                    df = pd.concat([df, new_row])
                else:
                    cur_close = float(q.last_price)
                    df.loc[last_idx, "close"] = cur_close
                    df.loc[last_idx, "high"] = max(float(df.loc[last_idx, "high"]), cur_close)
                    df.loc[last_idx, "low"] = min(float(df.loc[last_idx, "low"]), cur_close)
        else:
            if last_date == now.date():
                # Update today's existing candle with live tick and enforce physical envelope
                cur_close = float(q.last_price)
                df.loc[last_idx, "close"] = cur_close
                prev_high = float(df.loc[last_idx, "high"])
                prev_low = float(df.loc[last_idx, "low"])
                raw_high = float(q.high) if (q.high and q.high > 0) else cur_close
                raw_low = float(q.low) if (q.low and q.low > 0) else cur_close
                df.loc[last_idx, "high"] = max(prev_high, raw_high, cur_close)
                df.loc[last_idx, "low"] = min(prev_low, raw_low, cur_close)
                if q.volume and q.volume > 0:
                    df.loc[last_idx, "volume"] = float(q.volume)
            elif now.date() > last_date and is_market_open(exchange):
                # Append today's active bar with physical envelope during market open only
                bar_open = float(q.open or q.last_price)
                bar_close = float(q.last_price)
                bar_high = max(float(q.high or q.last_price), bar_open, bar_close)
                bar_low = min(float(q.low or q.last_price), bar_open, bar_close)
                new_row = pd.DataFrame(
                    [
                        {
                            "open": bar_open,
                            "high": bar_high,
                            "low": bar_low,
                            "close": bar_close,
                            "volume": float(q.volume or 0.0),
                        }
                    ],
                    index=[today_date],
                )
                df = pd.concat([df, new_row])

        if hasattr(df.index, "tz") and df.index.tz is not None:
            df.index = df.index.tz_localize(None)

        return df
    except Exception:
        return df


def save_ohlcv_cache(key: str, data: list) -> None:
    """Save OHLCV rows to disk cache (daily interval only)."""
    from market.disk_cache import save_cache

    save_cache(key, data)


def load_ohlcv_cache(key: str) -> tuple[list, None]:
    """Load OHLCV rows from disk cache."""
    from market.disk_cache import load_cache

    return load_cache(key)


_YF_BACKOFF: dict[str, float] = {}  # ticker -> backoff_until_timestamp
_YF_GLOBAL_BACKOFF: float = 0.0
_YF_CONSECUTIVE_FAILURES: int = 0
_YF_BACKOFF_LOCK = threading.Lock()


def _yfinance_fallback(
    symbol: str,
    exchange: str,
    interval: str,
    from_date: datetime,
    to_date: datetime,
) -> list[dict]:
    """Try yfinance for real market data when broker API is unavailable, with 429 rate-limit backoff."""
    import os

    if os.environ.get("CHANAKYA_TESTING") == "1":
        return []

    from market.quotes import is_yf_eligible

    if not is_yf_eligible(symbol):
        return []

    global _YF_CONSECUTIVE_FAILURES, _YF_GLOBAL_BACKOFF
    sym_key = f"{exchange}:{symbol}:{interval}".upper()
    now = time.time()
    with _YF_BACKOFF_LOCK:
        if _YF_GLOBAL_BACKOFF > now:
            return []
        if _YF_BACKOFF.get(sym_key, 0.0) > now:
            return []

    try:
        from market.yfinance_provider import yf_get_ohlcv, yf_available

        if not yf_available():
            return []
        res = yf_get_ohlcv(
            symbol=symbol,
            exchange=exchange,
            interval=interval,
            from_date=from_date,
            to_date=to_date,
        )
        with _YF_BACKOFF_LOCK:
            if not res:
                _YF_BACKOFF[sym_key] = now + 30.0  # 30s cooldown on empty/rate-limited response
                _YF_CONSECUTIVE_FAILURES += 1
                if _YF_CONSECUTIVE_FAILURES >= 3:
                    _YF_GLOBAL_BACKOFF = now + 60.0
            else:
                _YF_CONSECUTIVE_FAILURES = 0
                _YF_BACKOFF.pop(sym_key, None)
        return res
    except Exception:
        with _YF_BACKOFF_LOCK:
            _YF_BACKOFF[sym_key] = now + 45.0
            _YF_CONSECUTIVE_FAILURES += 1
            if _YF_CONSECUTIVE_FAILURES >= 3:
                _YF_GLOBAL_BACKOFF = now + 60.0
        return []


def _get_instrument_token(symbol: str, exchange: str) -> int:
    """Look up instrument token from broker's instrument list."""
    from brokers.session import get_broker

    broker = get_broker()
    if not hasattr(broker, "kite"):
        return 0
    instruments = broker.kite.instruments(exchange)
    for inst in instruments:
        if inst["tradingsymbol"] == symbol:
            return inst["instrument_token"]
    raise ValueError(f"Instrument not found: {exchange}:{symbol}")


# NOTE: _mock_ohlcv and get_ohlcv_mock were removed.
# All market data now comes from real sources (broker API or yfinance).
# No synthetic/random data is ever served to users.

get_historical_data = get_ohlcv
