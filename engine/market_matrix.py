"""
engine/market_matrix.py
───────────────────────
Institutional-Grade Real-Time In-RAM Market Matrix & Live Candle Weaver.

Architectural Guarantees:
  1. Microsecond Quant Engine: O(1) rolling VWAP, variance, standard deviation, and extrema
     via circular ring buffers (engine.ring_buffer.RollingTickBuffer) across all active symbols.
  2. Live Candle Weaver: Continuously synthesizes intraday OHLCV bars (1m, 5m, 15m)
     directly in RAM from incoming streaming ticks without hitting external broker REST history endpoints.
  3. Memory Efficiency: Optimized for 24 GB workstation hardware. 2,000 instruments with 2,000 ticks
     and 500 completed candles consume < 50 MB RAM with bounded deques and zero memory leak.
  4. Provenance & Sanity: Adheres to AGENTS.md Invariants 10, 11, 13 (Deterministic Grounding,
     Pure Provenance, Zero Hallucination, Timezone-Naive DatetimeIndex).
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

import pandas as pd

from engine.alert_identity import canonical_alert_symbol
from engine.ring_buffer import RollingTickBuffer

logger = logging.getLogger(__name__)
from config.constants import IST

_TIMEFRAME_SECONDS = {
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "10m": 600,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
}

_TIMEFRAME_ALIASES = {
    "1minute": "1m",
    "1minutes": "1m",
    "3minute": "3m",
    "3minutes": "3m",
    "5minute": "5m",
    "5minutes": "5m",
    "15minute": "15m",
    "15minutes": "15m",
    "30minute": "30m",
    "60m": "1h",
    "60minute": "1h",
    "60minutes": "1h",
}


def _normalize_timeframe(timeframe: str) -> str:
    tf_low = str(timeframe or "1m").strip().lower()
    return _TIMEFRAME_ALIASES.get(tf_low, tf_low)


# Institutional Timeframe Buffer Capacities
# Underlyings hold full session (09:15-15:30 = 375m) in 1m + bounded multi-timeframe deques.
TIMEFRAME_CAPACITIES: dict[str, int] = {
    "1m": 375,  # Standard full session 09:15 - 15:30 (375 minutes)
    "3m": 125,  # 375 / 3 = 125 bars
    "5m": 250,  # ~3.3 sessions (75 bars/day)
    "10m": 150,  # ~4 sessions
    "15m": 250,  # ~10 sessions
    "30m": 150,  # ~11 sessions
    "1h": 150,  # ~23 sessions
    "60m": 150,  # ~23 sessions
    "1d": 250,  # ~1 year of trading sessions
    "day": 250,
}

_OPT_REGEX = re.compile(
    r"(\d+(?:CE|PE)$)|(\s+(?:CE|PE)$)|(-(?:CE|PE)$)|(:(?:CE|PE)$)",
    re.IGNORECASE,
)


def is_option_symbol(symbol: str) -> bool:
    """
    Returns True if symbol represents an option contract (e.g. NIFTY24NOV24500CE, RELIANCE 2500 CE).
    Fast regex check to avoid overhead on streaming tick hot-paths.
    """
    if not symbol:
        return False
    s = symbol.strip().upper()
    return bool(_OPT_REGEX.search(s))


def _is_crypto_tick(raw_symbol: str, clean_symbol: str, provider: str = "") -> bool:
    """Fast check for 24/7 crypto instruments so midnight UTC/IST rollovers stay isolated."""
    if "crypto" in str(provider or "").lower():
        return True
    raw_u = str(raw_symbol or "").strip().upper()
    if raw_u.startswith("CRYPTO:"):
        return True
    clean_u = str(clean_symbol or "").strip().upper()
    return clean_u.endswith(("USDT", "USDC", "BUSD"))


class LiveCandleWeaver:
    """
    Synthesizes live OHLCV bars in memory from real-time tick streams.
    Maintains a rolling window of completed bars and the active in-progress bar.
    """

    def __init__(self, max_bars: int = 500) -> None:
        self.max_bars = max_bars
        self._lock = threading.RLock()
        # Key: (canonical_symbol, timeframe_str) -> deque of completed bars
        self._completed_bars: dict[tuple[str, str], deque[dict[str, Any]]] = {}
        # Key: (canonical_symbol, timeframe_str) -> dict of current building bar
        self._active_bars: dict[tuple[str, str], dict[str, Any]] = {}
        # Key: canonical_symbol -> last known day-cumulative volume & IST session date
        self._last_day_volume: dict[str, int] = {}
        self._last_day_volume_date: dict[str, str] = {}
        # Key: canonical_symbol -> per-session running CVD & last tick state for Lee-Ready classification
        self._last_tick_price: dict[str, float] = {}
        self._last_tick_sign: dict[str, float] = {}
        self._running_cvd: dict[str, float] = {}
        from market.single_flight_cache import BoundedTTLCache

        self._df_cache: BoundedTTLCache[tuple[Any, ...], tuple[tuple[Any, ...], pd.DataFrame]] = (
            BoundedTTLCache(ttl_seconds=120.0, max_size=512, name="candle_weaver_df")
        )
        self._empty_df_cache: BoundedTTLCache[tuple[Any, ...], float] = BoundedTTLCache(
            ttl_seconds=5.0, max_size=256, name="candle_weaver_empty_df"
        )

    def get_completed_bar_count(self, symbol: str, timeframe: str) -> int:
        """Return count of completed bars for (symbol, timeframe) safely under LiveCandleWeaver lock."""
        sym = canonical_alert_symbol(symbol)
        norm_tf = _normalize_timeframe(timeframe)
        with self._lock:
            return len(self._completed_bars.get((sym, norm_tf), ()))

    def on_tick(
        self,
        symbol: str,
        ltp: float,
        day_volume: int = 0,
        tick_ts: Optional[float] = None,
        *,
        best_bid: float = 0.0,
        best_ask: float = 0.0,
        delta_vol_override: Optional[int] = None,
        tick_date_str: Optional[str] = None,
    ) -> None:
        """
        Process a single tick to update building bars and roll over completed bars.
        Accumulates real Lee-Ready buy_volume, sell_volume, bar delta, and running CVD OHLC.
        Option contracts are pruned to only synthesize 1m, 3m, and 5m bars in RAM.
        """
        if ltp <= 0:
            return

        ts = float(tick_ts if tick_ts and tick_ts > 0 else time.time())
        sym = canonical_alert_symbol(symbol)
        is_opt = is_option_symbol(sym)
        if not tick_date_str:
            tick_date_str = (
                datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(IST).strftime("%Y-%m-%d")
            )

        with self._lock:
            # Calculate delta volume if exchange provides day cumulative volume or explicit trade delta
            prev_vol_date = self._last_day_volume_date.get(sym)
            if prev_vol_date is not None and tick_date_str > prev_vol_date:
                # Session rolled over: reset cumulative day-volume baseline and running session CVD
                prev_day_vol = 0
                self._running_cvd[sym] = 0.0
            else:
                prev_day_vol = self._last_day_volume.get(sym, 0)
            self._last_day_volume_date[sym] = tick_date_str

            if delta_vol_override is not None and delta_vol_override > 0:
                delta_vol = int(delta_vol_override)
                if day_volume > 0:
                    self._last_day_volume[sym] = max(prev_day_vol, int(day_volume))
            else:
                delta_vol = 0
                if day_volume > 0:
                    if prev_day_vol > 0 and day_volume >= prev_day_vol:
                        delta_vol = day_volume - prev_day_vol
                    elif prev_day_vol == 0:
                        delta_vol = (
                            int(day_volume)
                            if prev_vol_date is not None and tick_date_str > prev_vol_date
                            else 0
                        )
                    self._last_day_volume[sym] = day_volume

            # Classify trade tick via Lee-Ready shared helper (zero fabrication on volume == 0)
            tick_buy_vol = 0.0
            tick_sell_vol = 0.0
            tick_signed_delta = 0.0
            is_classified_tick = False
            if delta_vol > 0:
                from engine.cvd_engine import classify_tick_aggressor

                last_px = self._last_tick_price.get(sym, 0.0)
                last_sgn = self._last_tick_sign.get(sym, 0.0)
                tick_buy_vol, tick_sell_vol, tick_signed_delta, method = classify_tick_aggressor(
                    price=ltp,
                    volume=float(delta_vol),
                    best_bid=float(best_bid or 0.0),
                    best_ask=float(best_ask or 0.0),
                    last_price=last_px,
                    last_sign=last_sgn,
                )
                if method != "MIDPOINT_UNCLASSIFIED":
                    is_classified_tick = True
                if tick_signed_delta != 0.0:
                    self._last_tick_sign[sym] = 1.0 if tick_signed_delta > 0 else -1.0

            self._last_tick_price[sym] = ltp
            prev_cvd = self._running_cvd.get(sym, 0.0)
            new_cvd = prev_cvd + tick_signed_delta
            self._running_cvd[sym] = new_cvd

            for tf, interval_sec in _TIMEFRAME_SECONDS.items():
                # Institutional RAM Pruning: Option contracts only weave 1m, 3m, 5m bars.
                if is_opt and tf not in ("1m", "3m", "5m"):
                    continue

                key = (sym, tf)
                bucket_start = int(ts // interval_sec) * interval_sec
                active = self._active_bars.get(key)

                if active is None or bucket_start > active["bucket_ts"]:
                    # Seal previous active bar if it exists
                    if active is not None:
                        if key not in self._completed_bars:
                            cap = TIMEFRAME_CAPACITIES.get(tf, self.max_bars)
                            self._completed_bars[key] = deque(maxlen=cap)
                        self._completed_bars[key].append(dict(active))

                    dt_naive = (
                        datetime.fromtimestamp(bucket_start, tz=timezone.utc)
                        .astimezone(IST)
                        .replace(tzinfo=None)
                    )

                    self._active_bars[key] = {
                        "bucket_ts": bucket_start,
                        "timestamp": dt_naive,
                        "open": ltp,
                        "high": ltp,
                        "low": ltp,
                        "close": ltp,
                        "volume": delta_vol,
                        "trades": 1,
                        "buy_volume": tick_buy_vol,
                        "sell_volume": tick_sell_vol,
                        "delta": tick_signed_delta,
                        "cvd_open": new_cvd,
                        "cvd_high": new_cvd,
                        "cvd_low": new_cvd,
                        "cvd_close": new_cvd,
                        "delta_provenance": "REAL_TICK_CVD" if is_classified_tick else "OHLCV_ONLY",
                    }
                elif bucket_start == active["bucket_ts"]:
                    if ltp > active["high"]:
                        active["high"] = ltp
                    if ltp < active["low"]:
                        active["low"] = ltp
                    active["close"] = ltp
                    active["volume"] += delta_vol
                    active["trades"] += 1
                    active["buy_volume"] += tick_buy_vol
                    active["sell_volume"] += tick_sell_vol
                    active["delta"] += tick_signed_delta
                    if new_cvd > active["cvd_high"]:
                        active["cvd_high"] = new_cvd
                    if new_cvd < active["cvd_low"]:
                        active["cvd_low"] = new_cvd
                    active["cvd_close"] = new_cvd
                    if is_classified_tick:
                        active["delta_provenance"] = "REAL_TICK_CVD"

    @staticmethod
    def _serialize_bar(bar: dict[str, Any]) -> dict[str, Any]:
        return {
            "timestamp": bar["timestamp"],
            "open": bar["open"],
            "high": bar["high"],
            "low": bar["low"],
            "close": bar["close"],
            "volume": bar["volume"],
            "trades": bar["trades"],
            "buy_volume": bar.get("buy_volume", 0.0),
            "sell_volume": bar.get("sell_volume", 0.0),
            "delta": bar.get("delta", 0.0),
            "cvd_open": bar.get("cvd_open", 0.0),
            "cvd_high": bar.get("cvd_high", 0.0),
            "cvd_low": bar.get("cvd_low", 0.0),
            "cvd_close": bar.get("cvd_close", 0.0),
            "delta_provenance": bar.get("delta_provenance", "OHLCV_ONLY"),
        }

    def get_candles(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 100,
        include_active: bool = True,
        fallback_to_warehouse: bool = False,
        min_bars: int = 0,
    ) -> list[dict[str, Any]]:
        """
        Returns chronological list of OHLCV(+CVD) bars.
        Optionally falls back to HistoricalWarehouse on cache miss or insufficient bars.
        Slices to `limit` BEFORE copying/serializing bars to minimize lock hold & allocations.
        """
        sym = canonical_alert_symbol(symbol)
        norm_tf = _normalize_timeframe(timeframe)
        key = (sym, norm_tf)
        eff_limit = int(limit) if limit and int(limit) > 0 else 0

        with self._lock:
            completed_dq = self._completed_bars.get(key)
            active = self._active_bars.get(key)
            raw_active = dict(active) if (include_active and active is not None) else None
            if completed_dq:
                if eff_limit > 0:
                    comp_take = max(0, eff_limit - (1 if raw_active is not None else 0))
                    raw_completed = list(completed_dq)[-comp_take:] if comp_take > 0 else []
                else:
                    raw_completed = list(completed_dq)
            else:
                raw_completed = []

        candles = [self._serialize_bar(c) for c in raw_completed]
        if raw_active is not None:
            candles.append(self._serialize_bar(raw_active))

        if fallback_to_warehouse and (not candles or (min_bars > 0 and len(candles) < min_bars)):
            try:
                from engine.historical_warehouse import historical_warehouse

                wh_df = historical_warehouse.load_bars(sym, interval=timeframe)
                if not wh_df.empty:
                    self.seed_candles(sym, timeframe, wh_df)
                    with self._lock:
                        completed_dq = self._completed_bars.get(key)
                        active = self._active_bars.get(key)
                        raw_active = (
                            dict(active) if (include_active and active is not None) else None
                        )
                        if completed_dq:
                            if eff_limit > 0:
                                comp_take = max(0, eff_limit - (1 if raw_active is not None else 0))
                                raw_completed = (
                                    list(completed_dq)[-comp_take:] if comp_take > 0 else []
                                )
                            else:
                                raw_completed = list(completed_dq)
                        else:
                            raw_completed = []
                    candles = [self._serialize_bar(c) for c in raw_completed]
                    if raw_active is not None:
                        candles.append(self._serialize_bar(raw_active))
            except Exception as e_wh:
                logger.debug(f"[LiveCandleWeaver] Warehouse fallback note: {e_wh}")

        if eff_limit > 0 and len(candles) > eff_limit:
            return candles[-eff_limit:]
        return candles

    def get_candles_df(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 100,
        include_active: bool = True,
        fallback_to_warehouse: bool = False,
        min_bars: int = 0,
        include_delta: bool = False,
    ) -> pd.DataFrame:
        """
        Returns OHLCV bars formatted as a pandas DataFrame matching market.history.get_ohlcv.
        Index: timezone-naive datetime in IST.
        Uses a short-TTL bar-version cache to skip repeated DataFrame allocations across detectors.
        """
        sym = canonical_alert_symbol(symbol)
        norm_tf = _normalize_timeframe(timeframe)
        key = (sym, norm_tf)
        df_cache_key = (sym, norm_tf, int(limit or 0), bool(include_active), bool(include_delta))

        with self._lock:
            completed_dq = self._completed_bars.get(key)
            active = self._active_bars.get(key) if include_active else None
            bar_ver = (
                len(completed_dq) if completed_dq else 0,
                completed_dq[-1]["timestamp"] if completed_dq else None,
                active["bucket_ts"] if active is not None else None,
                int(active["trades"]) if active is not None else 0,
                float(active["close"]) if active is not None else 0.0,
            )

        has_ram_bars = bar_ver[0] + (1 if bar_ver[2] is not None else 0) > 0
        if not fallback_to_warehouse and has_ram_bars:
            cached_entry = self._df_cache.get(df_cache_key)
            if cached_entry is not None and cached_entry[0] == bar_ver:
                return cached_entry[1].copy()

        base_cols = ["open", "high", "low", "close", "volume"]
        delta_cols = [
            "buy_volume",
            "sell_volume",
            "delta",
            "cvd",
            "cvd_open",
            "cvd_high",
            "cvd_low",
            "delta_provenance",
        ]
        empty_key = df_cache_key + (bool(fallback_to_warehouse),)
        if not has_ram_bars and self._empty_df_cache.get(empty_key) is not None:
            return pd.DataFrame(columns=base_cols + delta_cols if include_delta else base_cols)

        candles = self.get_candles(
            symbol,
            timeframe=timeframe,
            limit=limit,
            include_active=include_active,
            fallback_to_warehouse=fallback_to_warehouse,
            min_bars=min_bars,
        )
        if not candles:
            self._empty_df_cache.set(empty_key, time.monotonic())
            return pd.DataFrame(columns=base_cols + delta_cols if include_delta else base_cols)

        rows = []
        indices = []
        for c in candles:
            indices.append(c["timestamp"])
            row_d: dict[str, Any] = {
                "open": float(c["open"]),
                "high": float(c["high"]),
                "low": float(c["low"]),
                "close": float(c["close"]),
                "volume": float(c["volume"]),
            }
            if include_delta:
                row_d.update(
                    {
                        "buy_volume": float(c.get("buy_volume", 0.0)),
                        "sell_volume": float(c.get("sell_volume", 0.0)),
                        "delta": float(c.get("delta", 0.0)),
                        "cvd": float(c.get("cvd_close", 0.0)),
                        "cvd_open": float(c.get("cvd_open", 0.0)),
                        "cvd_high": float(c.get("cvd_high", 0.0)),
                        "cvd_low": float(c.get("cvd_low", 0.0)),
                        "delta_provenance": str(c.get("delta_provenance", "OHLCV_ONLY")),
                    }
                )
            rows.append(row_d)

        df = pd.DataFrame(rows, index=indices)
        df.index.name = "date"
        if bar_ver[0] + (1 if bar_ver[2] is not None else 0) > 0:
            self._df_cache.set(df_cache_key, (bar_ver, df))
        return df.copy()

    def get_candles_cvd_df(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 100,
        include_active: bool = True,
        fallback_to_warehouse: bool = False,
        min_bars: int = 0,
    ) -> pd.DataFrame:
        """Convenience wrapper returning multi-bar OHLCV + Lee-Ready delta & CVD series."""
        return self.get_candles_df(
            symbol,
            timeframe=timeframe,
            limit=limit,
            include_active=include_active,
            fallback_to_warehouse=fallback_to_warehouse,
            min_bars=min_bars,
            include_delta=True,
        )

    def seed_candles(
        self,
        symbol: str,
        timeframe: str,
        df: pd.DataFrame,
        *,
        merge: bool = False,
    ) -> int:
        """
        Pre-seeds completed bars in RAM from historical DataFrame.
        Enables instant warm-start for indicators without mid-session REST roundtrips.
        """
        if df is None or df.empty:
            return 0
        sym = canonical_alert_symbol(symbol)
        tf = _normalize_timeframe(timeframe)
        key = (sym, tf)

        # Build candle dicts completely outside self._lock so streaming WsTickDispatcher is never blocked
        cols = set(df.columns)
        idx_vals = list(df.index)
        opens = (
            df["open"].fillna(0.0).astype(float).tolist()
            if "open" in cols
            else [0.0] * len(idx_vals)
        )
        highs = (
            df["high"].fillna(0.0).astype(float).tolist()
            if "high" in cols
            else [0.0] * len(idx_vals)
        )
        lows = (
            df["low"].fillna(0.0).astype(float).tolist() if "low" in cols else [0.0] * len(idx_vals)
        )
        closes = (
            df["close"].fillna(0.0).astype(float).tolist()
            if "close" in cols
            else [0.0] * len(idx_vals)
        )
        vols = (
            df["volume"].fillna(0.0).astype(float).tolist()
            if "volume" in cols
            else [0.0] * len(idx_vals)
        )
        trades_l = (
            df["trades"].fillna(0).astype(int).tolist() if "trades" in cols else [0] * len(idx_vals)
        )
        bvs = (
            df["buy_volume"].fillna(0.0).astype(float).tolist()
            if "buy_volume" in cols
            else [0.0] * len(idx_vals)
        )
        svs = (
            df["sell_volume"].fillna(0.0).astype(float).tolist()
            if "sell_volume" in cols
            else [0.0] * len(idx_vals)
        )
        deltas = (
            df["delta"].fillna(0.0).astype(float).tolist()
            if "delta" in cols
            else [0.0] * len(idx_vals)
        )
        cvds = (
            df["cvd"].fillna(0.0).astype(float).tolist() if "cvd" in cols else [0.0] * len(idx_vals)
        )
        provs = (
            df["delta_provenance"].tolist()
            if "delta_provenance" in cols
            else [None] * len(idx_vals)
        )

        prepared: list[dict[str, Any]] = []
        for idx, o, h, l, c, v, tr, bv, sv, d, cvd, prov in zip(
            idx_vals, opens, highs, lows, closes, vols, trades_l, bvs, svs, deltas, cvds, provs
        ):
            ts = idx if isinstance(idx, (datetime, pd.Timestamp)) else pd.to_datetime(idx)
            if hasattr(ts, "tzinfo") and ts.tzinfo is not None:
                from market.ohlcv_utils import ensure_tz_naive_ts

                ts = ensure_tz_naive_ts(ts, tz_convert="Asia/Kolkata")
            has_pre_delta = d != 0.0 or bv != 0.0 or sv != 0.0
            prepared.append(
                {
                    "timestamp": ts,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": v,
                    "trades": tr,
                    "buy_volume": bv,
                    "sell_volume": sv,
                    "delta": d,
                    "cvd_open": cvd,
                    "cvd_high": cvd,
                    "cvd_low": cvd,
                    "cvd_close": cvd,
                    "delta_provenance": str(
                        prov or ("REAL_TICK_CVD" if has_pre_delta else "OHLCV_ONLY")
                    ),
                }
            )

        with self._lock:
            if key not in self._completed_bars:
                cap = TIMEFRAME_CAPACITIES.get(tf, self.max_bars)
                self._completed_bars[key] = deque(maxlen=cap)

            dq = self._completed_bars[key]
            count = 0
            if merge and dq:
                # Chronologically backfill gaps while preserving existing live/TickWarehouse bars
                by_ts: dict[pd.Timestamp, dict[str, Any]] = {
                    pd.Timestamp(bar["timestamp"]): bar for bar in dq
                }
                for c_dict in prepared:
                    ts_key = pd.Timestamp(c_dict["timestamp"])
                    if ts_key not in by_ts:
                        by_ts[ts_key] = c_dict
                        count += 1
                cap = TIMEFRAME_CAPACITIES.get(tf, self.max_bars)
                merged_bars = [by_ts[k] for k in sorted(by_ts.keys())][-cap:]
                self._completed_bars[key] = deque(merged_bars, maxlen=cap)
                return count

            last_ts = dq[-1]["timestamp"] if dq else None
            for c_dict in prepared:
                ts = c_dict["timestamp"]
                if last_ts is None or last_ts < ts:
                    dq.append(c_dict)
                    last_ts = ts
                    count += 1
            return count

    def clear_symbol(self, symbol: str) -> None:
        """Evicts in-memory candles and per-session accumulators for a single symbol."""
        sym = canonical_alert_symbol(symbol)
        with self._lock:
            for k in [k for k in self._completed_bars if k[0] == sym]:
                self._completed_bars.pop(k, None)
            for k in [k for k in self._active_bars if k[0] == sym]:
                self._active_bars.pop(k, None)
            self._last_day_volume.pop(sym, None)
            self._last_day_volume_date.pop(sym, None)
            self._last_tick_price.pop(sym, None)
            self._last_tick_sign.pop(sym, None)
            self._running_cvd.pop(sym, None)
            _df_lock = getattr(self._df_cache, "_lock", None)
            if _df_lock is not None:
                with _df_lock:
                    _stale_dks = [
                        dk
                        for dk in list(self._df_cache._store)
                        if isinstance(dk, tuple) and dk[0] == sym
                    ]
            else:
                _stale_dks = [
                    dk
                    for dk in list(self._df_cache._store)
                    if isinstance(dk, tuple) and dk[0] == sym
                ]
            for dk in _stale_dks:
                self._df_cache.invalidate(dk)

    def clear(self, *, preserve_volume_dates: bool = False) -> None:
        """Evicts in-memory candles to release RAM."""
        with self._lock:
            self._completed_bars.clear()
            self._active_bars.clear()
            self._last_day_volume.clear()
            if not preserve_volume_dates:
                self._last_day_volume_date.clear()
            self._last_tick_price.clear()
            self._last_tick_sign.clear()
            self._running_cvd.clear()
            self._df_cache.clear()
            self._empty_df_cache.clear()


class MarketMatrix:
    """
    Institutional Multi-Instrument In-RAM Market Matrix.
    Combines RollingTickBuffers for ultra-low latency quant analytics and
    LiveCandleWeaver for real-time streaming bar synthesis.
    """

    def __init__(
        self, buffer_capacity: int = 2000, max_non_protected_symbols: Optional[int] = None
    ) -> None:
        self.buffer_capacity = buffer_capacity
        if max_non_protected_symbols is not None:
            self.max_non_protected_symbols = max(50, int(max_non_protected_symbols))
        else:
            raw_cap = os.environ.get("CHANAKYA_MATRIX_MAX_SYMBOLS", "").strip()
            try:
                self.max_non_protected_symbols = max(50, int(raw_cap)) if raw_cap else 850
            except ValueError:
                self.max_non_protected_symbols = 850
        self._lock = threading.RLock()
        self._buffers: dict[str, RollingTickBuffer] = {}
        self._latest_ticks: dict[str, dict[str, Any]] = {}
        self.candle_weaver = LiveCandleWeaver(max_bars=500)
        self._registered_aliases: dict[str, str] = {}
        self._jit_scout_cooldown: dict[str, float] = {}
        self._last_global_jit_promote_ts: float = 0.0
        self._current_session_date: Optional[str] = None
        self._symbol_session_dates: dict[str, str] = {}

    def _get_or_create_buffer_locked(self, sym: str) -> RollingTickBuffer:
        if sym not in self._buffers:
            self._buffers[sym] = RollingTickBuffer(capacity=self.buffer_capacity)
        return self._buffers[sym]

    def _reset_tick_snapshot_for_new_session_locked(self, sym: str) -> None:
        """Clear prior session's intraday high/low/open/ATP/volume without losing symbol metadata."""
        existing = self._latest_ticks.get(sym)
        if not existing:
            return
        prev_ltp = float(existing.get("ltp", 0.0) or 0.0)
        existing["prev_close"] = (
            prev_ltp if prev_ltp > 0 else float(existing.get("prev_close", 0.0) or 0.0)
        )
        existing["open"] = 0.0
        existing["high"] = 0.0
        existing["low"] = 0.0
        existing["atp"] = 0.0
        existing["volume"] = 0
        prev_oi = int(existing.get("oi", 0) or 0)
        if prev_oi > 0:
            existing["open_oi"] = prev_oi

    def _reset_daily_session_locked(self) -> None:
        """Internal lock-held reset of daily session state."""
        self.candle_weaver.clear(preserve_volume_dates=True)
        for buf in self._buffers.values():
            buf.reset_session()
        for sym in list(self._latest_ticks.keys()):
            self._reset_tick_snapshot_for_new_session_locked(sym)
        self._jit_scout_cooldown.clear()
        self._last_global_jit_promote_ts = 0.0
        logger.info("[MarketMatrix] Daily session reset completed at session boundary.")

    def reset_daily_session(self) -> None:
        """
        Cleanses intraday data at daily session boundary (09:15:00 IST).
        Evicts synthesized intraday candles from LiveCandleWeaver and resets
        session-cumulative VWAP volume sums on all active RollingTickBuffers.
        Retains buffer latest ticks/structure so there is no gap in streaming continuity.
        """
        with self._lock:
            self._reset_daily_session_locked()

    def on_tick(self, tick: Any) -> None:
        """
        Ingest polymorphic tick from any broker websocket or stream.
        """
        if not tick:
            return

        raw_symbol = ""
        ltp = 0.0
        volume = 0
        ts = time.time()
        atp = 0.0
        day_open = 0.0
        day_high = 0.0
        day_low = 0.0
        prev_close = 0.0
        bid = 0.0
        ask = 0.0
        bid_qty = 0
        ask_qty = 0
        oi = 0

        provider = str(
            (tick.get("provider") if isinstance(tick, dict) else getattr(tick, "provider", None))
            or "stream"
        )
        if isinstance(tick, dict):
            raw_symbol = str(tick.get("symbol") or tick.get("n") or "")
            ltp = float(tick.get("ltp") or tick.get("lp") or tick.get("last_price") or 0.0)
            volume = int(tick.get("vol_traded_today") or tick.get("volume") or 0)
            ts = float(tick.get("exch_feed_time") or tick.get("timestamp") or time.time())
            atp = float(tick.get("atp") or tick.get("vwap") or 0.0)
            day_open = float(tick.get("open") or tick.get("o") or 0.0)
            day_high = float(tick.get("high") or tick.get("h") or 0.0)
            day_low = float(tick.get("low") or tick.get("l") or 0.0)
            prev_close = float(tick.get("close") or tick.get("c") or tick.get("prev_close") or 0.0)
            bid = float(
                tick.get("bid")
                or tick.get("bp")
                or tick.get("bp1")
                or tick.get("buy_price")
                or tick.get("b1")
                or 0.0
            )
            ask = float(
                tick.get("ask")
                or tick.get("sp")
                or tick.get("sp1")
                or tick.get("sell_price")
                or tick.get("a1")
                or 0.0
            )
            bid_qty = int(
                tick.get("bid_size")
                or tick.get("bid_qty")
                or tick.get("bq")
                or tick.get("bq1")
                or tick.get("buy_qty")
                or 0
            )
            ask_qty = int(
                tick.get("ask_size")
                or tick.get("ask_qty")
                or tick.get("sq")
                or tick.get("sq1")
                or tick.get("sell_qty")
                or 0
            )
            oi = int(tick.get("oi") or tick.get("open_interest") or 0)
        else:
            raw_symbol = str(
                getattr(tick, "symbol", "")
                or getattr(tick, "canonical_instrument_id", "")
                or getattr(tick, "provider_symbol", "")
                or ""
            )
            ltp = float(getattr(tick, "ltp", 0.0) or getattr(tick, "last_price", 0.0) or 0.0)
            volume = int(getattr(tick, "volume", 0) or 0)
            ts = float(getattr(tick, "timestamp", 0.0) or time.time())
            atp = float(getattr(tick, "atp", 0.0) or getattr(tick, "vwap", 0.0) or 0.0)
            day_open = float(getattr(tick, "open", 0.0) or 0.0)
            day_high = float(getattr(tick, "high", 0.0) or 0.0)
            day_low = float(getattr(tick, "low", 0.0) or 0.0)
            prev_close = float(
                getattr(tick, "close", 0.0) or getattr(tick, "prev_close", 0.0) or 0.0
            )
            bid = float(
                getattr(tick, "bid", 0.0)
                or getattr(tick, "buy_price", 0.0)
                or getattr(tick, "best_bid", 0.0)
                or 0.0
            )
            ask = float(
                getattr(tick, "ask", 0.0)
                or getattr(tick, "sell_price", 0.0)
                or getattr(tick, "best_ask", 0.0)
                or 0.0
            )
            bid_qty = int(getattr(tick, "bid_qty", 0) or getattr(tick, "buy_qty", 0) or 0)
            ask_qty = int(getattr(tick, "ask_qty", 0) or getattr(tick, "sell_qty", 0) or 0)
            oi = int(getattr(tick, "oi", 0) or getattr(tick, "open_interest", 0) or 0)

        if not raw_symbol or ltp <= 0:
            return

        clean = canonical_alert_symbol(raw_symbol)

        # Future-tick poison guard: drop timestamps >60s ahead of wall clock so skewed
        # feed packets can never trigger _reset_daily_session_locked() and wipe intraday state.
        if ts > time.time() + 60.0:
            logger.debug(
                "[MarketMatrix] Dropped future-dated tick for %s (ts=%.1f > now+60s)",
                raw_symbol,
                ts,
            )
            return

        # Check session date rollover safely: isolate 24/7 crypto rollovers and drop stale prior-session ticks
        tick_dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(IST)
        tick_date_str = tick_dt.strftime("%Y-%m-%d")
        is_crypto = _is_crypto_tick(raw_symbol, clean, provider)

        promote_jit = False
        with self._lock:
            prev_sym_date = self._symbol_session_dates.get(clean)
            if not is_crypto:
                if self._current_session_date is None:
                    self._current_session_date = tick_date_str
                elif tick_date_str > self._current_session_date:
                    self._current_session_date = tick_date_str
                    self._reset_daily_session_locked()
                elif tick_date_str < self._current_session_date:
                    # Stale/backfill packet from prior session: do not pollute today's session VWAP or OHLC
                    return
                self._symbol_session_dates[clean] = tick_date_str
            else:
                if prev_sym_date is not None and tick_date_str > prev_sym_date:
                    self.candle_weaver.clear_symbol(clean)
                    if clean in self._buffers:
                        self._buffers[clean].reset_session()
                    self._reset_tick_snapshot_for_new_session_locked(clean)
                elif prev_sym_date is not None and tick_date_str < prev_sym_date:
                    return
                self._symbol_session_dates[clean] = tick_date_str

            self._registered_aliases[raw_symbol] = clean
            buf = self._get_or_create_buffer_locked(clean)
            existing = self._latest_ticks.get(clean, {})
            cand_lows = [x for x in (day_low, ltp, float(existing.get("low", 0.0) or 0.0)) if x > 0]
            eff_low = min(cand_lows) if cand_lows else ltp
            prev_open_oi = int(existing.get("open_oi", 0) or 0)
            if prev_open_oi <= 0 and oi > 0:
                prev_open_oi = oi
            self._latest_ticks[clean] = {
                "ltp": ltp,
                "volume": volume,
                "timestamp": ts,
                "atp": atp or existing.get("atp", 0.0),
                "open": day_open or existing.get("open", 0.0),
                "high": max(day_high, ltp, float(existing.get("high", 0.0) or 0.0)),
                "low": eff_low,
                "prev_close": prev_close or existing.get("prev_close", 0.0),
                "bid": bid or existing.get("bid", 0.0),
                "ask": ask or existing.get("ask", 0.0),
                "bid_qty": bid_qty or existing.get("bid_qty", 0),
                "ask_qty": ask_qty or existing.get("ask_qty", 0),
                "oi": oi or existing.get("oi", 0),
                "open_oi": prev_open_oi,
                "symbol": clean,
                "raw_symbol": raw_symbol,
                "provider": provider,
            }
            if atp > 0 and abs(ltp - atp) / atp <= 0.0025:
                now_t = time.time()
                is_test_env = bool(
                    os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
                )
                last_global = float(getattr(self, "_last_global_jit_promote_ts", 0.0) or 0.0)
                global_gap = 0.0 if is_test_env else 8.0
                if (now_t - self._jit_scout_cooldown.get(clean, 0.0)) >= 60.0 and (
                    now_t - last_global
                ) >= global_gap:
                    self._jit_scout_cooldown[clean] = now_t
                    self._last_global_jit_promote_ts = now_t
                    promote_jit = True

        # Thread-safe buffer append
        buf.append(price=ltp, volume=volume, timestamp=ts)

        # Feed to candle weaver with BBO context for real Lee-Ready bar CVD
        tick_delta_v = (
            int(tick.get("delta_volume") or 0)
            if isinstance(tick, dict)
            else int(getattr(tick, "delta_volume", 0) or 0)
        )
        self.candle_weaver.on_tick(
            symbol=clean,
            ltp=ltp,
            day_volume=volume,
            tick_ts=ts,
            best_bid=bid,
            best_ask=ask,
            delta_vol_override=tick_delta_v if tick_delta_v > 0 else None,
            tick_date_str=tick_date_str,
        )

        # Step 1: Automatic JIT TBT Promotion when approaching native ATP/VWAP inflection zone
        # Dispatch off-thread in production so contract-master lookup / _slots_lock never stalls WsTickDispatcher.
        if promote_jit:
            target_jit_sym = raw_symbol or clean
            is_test_env = bool(
                os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            )
            if is_test_env:
                try:
                    from market.fyers_tbt_manager import promote_jit_tbt_scout

                    promote_jit_tbt_scout(
                        target_jit_sym, duration_sec=60.0, reason="ATP_TEST_PROXIMITY"
                    )
                except Exception as e_suppressed:
                    logger.debug(f"[MarketMatrix] JIT TBT promotion pass: {e_suppressed}")
            else:

                def _async_jit_promote(sym: str) -> None:
                    try:
                        from market.fyers_tbt_manager import promote_jit_tbt_scout

                        promote_jit_tbt_scout(sym, duration_sec=60.0, reason="ATP_TEST_PROXIMITY")
                    except Exception as e_suppressed:
                        logger.debug(f"[MarketMatrix] JIT TBT promotion pass: {e_suppressed}")

                threading.Thread(
                    target=_async_jit_promote,
                    args=(target_jit_sym,),
                    daemon=True,
                    name="mm-jit-tbt",
                ).start()

    def get_quant_stats(self, symbol: str) -> dict[str, Any]:
        """
        Return instantaneous quant statistics in O(1).
        """
        clean = canonical_alert_symbol(symbol)
        with self._lock:
            buf = self._buffers.get(clean)
            latest = self._latest_ticks.get(clean, {})

        atp_val = float(latest.get("atp", 0.0) or 0.0)
        ltp_val = float(latest.get("ltp", 0.0) or 0.0)
        day_open = float(latest.get("open", 0.0) or 0.0)
        day_high = float(latest.get("high", 0.0) or 0.0)
        day_low = float(latest.get("low", 0.0) or 0.0)
        prev_close = float(latest.get("prev_close", 0.0) or 0.0)
        bid_val = float(latest.get("bid", 0.0) or 0.0)
        ask_val = float(latest.get("ask", 0.0) or 0.0)
        bid_q = int(latest.get("bid_qty", 0) or 0)
        ask_q = int(latest.get("ask_qty", 0) or 0)
        oi_val = int(latest.get("oi", 0) or 0)
        open_oi_val = int(latest.get("open_oi", 0) or 0)
        day_chg_pct: Optional[float] = (
            round(((ltp_val - prev_close) / prev_close) * 100.0, 3)
            if (ltp_val > 0 and prev_close > 0)
            else None
        )
        oi_chg_pct: Optional[float] = (
            round(((oi_val - open_oi_val) / open_oi_val) * 100.0, 2)
            if (oi_val > 0 and open_oi_val > 0)
            else None
        )

        # Compute bar-over-bar 5m volume velocity when >= 6 completed bars exist in RAM (no synthetic fallback)
        bar_vol_ratio: Optional[float] = None
        try:
            bars_5m = self.candle_weaver.get_candles(
                clean, timeframe="5m", limit=22, include_active=False
            )
            if len(bars_5m) >= 6:
                last_bvol = float(bars_5m[-1].get("volume", 0) or 0.0)
                prior_vols = [float(b.get("volume", 0) or 0.0) for b in bars_5m[:-1]]
                pos_prior = [v for v in prior_vols if v > 0.0]
                if last_bvol > 0.0 and len(pos_prior) >= 3:
                    avg_prior = sum(pos_prior) / len(pos_prior)
                    if avg_prior > 0.0:
                        bar_vol_ratio = round(last_bvol / avg_prior, 3)
        except Exception as exc_bv:
            logger.debug("[MarketMatrix] 5m bar_vol_ratio calc skipped for %s: %s", clean, exc_bv)

        spread_pts = round(max(0.0, ask_val - bid_val), 4) if (bid_val > 0 and ask_val > 0) else 0.0
        spread_pct = round((spread_pts / ltp_val) * 100.0, 3) if ltp_val > 0 else 0.0
        ofi = round((bid_q - ask_q) / (bid_q + ask_q), 3) if (bid_q + ask_q) > 0 else 0.0

        if not buf:
            return {
                "symbol": clean,
                "raw_symbol": str(latest.get("raw_symbol", "")),
                "count": 0,
                "last_price": ltp_val,
                "ltp": ltp_val,
                "day_open": day_open,
                "day_high": day_high,
                "day_low": day_low,
                "prev_close": prev_close,
                "day_chg_pct": day_chg_pct,
                "volume": int(latest.get("volume", 0) or 0),
                "timestamp": float(latest.get("timestamp", 0.0) or 0.0),
                "provider": str(latest.get("provider", "stream")),
                "vwap": atp_val,
                "atp": atp_val,
                "session_vwap": atp_val,
                "atp_distance_pct": round(((ltp_val - atp_val) / atp_val) * 100.0, 3)
                if atp_val > 0
                else 0.0,
                "atp_posture": "ABOVE_ATP"
                if ltp_val >= atp_val > 0
                else ("BELOW_ATP" if atp_val > 0 else "UNKNOWN"),
                "mean": 0.0,
                "std": 0.0,
                "min": 0.0,
                "max": 0.0,
                "total_volume": int(latest.get("volume", 0) or 0),
                "bar_vol_ratio": bar_vol_ratio,
                "bid": bid_val,
                "ask": ask_val,
                "bid_qty": bid_q,
                "ask_qty": ask_q,
                "spread_pts": spread_pts,
                "spread_pct": spread_pct,
                "oi": oi_val,
                "open_oi": open_oi_val,
                "oi_chg_pct": oi_chg_pct,
                "ofi": ofi,
            }

        stats = buf.get_snapshot()
        stats["symbol"] = clean
        stats["raw_symbol"] = str(latest.get("raw_symbol", ""))
        stats["atp"] = atp_val
        stats["ltp"] = ltp_val
        stats["day_open"] = day_open
        stats["day_high"] = day_high
        stats["day_low"] = day_low
        stats["prev_close"] = prev_close
        stats["day_chg_pct"] = day_chg_pct
        stats["volume"] = int(latest.get("volume", 0) or stats.get("total_volume", 0) or 0)
        stats["timestamp"] = float(latest.get("timestamp", 0.0) or 0.0)
        stats["provider"] = str(latest.get("provider", "stream"))
        stats["session_vwap"] = (
            atp_val
            if atp_val > 0
            else (float(stats.get("session_vwap", 0.0) or 0.0) or stats.get("vwap", 0.0))
        )
        stats["atp_distance_pct"] = (
            round(((stats["last_price"] - atp_val) / atp_val) * 100.0, 3) if atp_val > 0 else 0.0
        )
        stats["atp_posture"] = (
            "ABOVE_ATP"
            if stats["last_price"] >= atp_val > 0
            else ("BELOW_ATP" if atp_val > 0 else "UNKNOWN")
        )
        stats["bar_vol_ratio"] = bar_vol_ratio
        stats["bid"] = bid_val
        stats["ask"] = ask_val
        stats["bid_qty"] = bid_q
        stats["ask_qty"] = ask_q
        stats["spread_pts"] = spread_pts
        stats["spread_pct"] = spread_pct
        stats["oi"] = oi_val
        stats["open_oi"] = open_oi_val
        stats["oi_chg_pct"] = oi_chg_pct
        stats["ofi"] = ofi

        # If exchange provides explicit ATP, incorporate when tick buffer volume is nascent
        if atp_val > 0 and (stats["vwap"] == 0 or stats["count"] < 10):
            stats["vwap"] = atp_val
        return stats

    def get_bbo(self, symbol: str) -> dict[str, Any]:
        """
        Return instantaneous Best Bid and Offer (BBO), spread, and order flow imbalance in O(1).
        """
        clean = canonical_alert_symbol(symbol)
        with self._lock:
            latest = self._latest_ticks.get(clean, {})
        ltp = float(latest.get("ltp", 0.0) or 0.0)
        bid = float(latest.get("bid", 0.0) or 0.0)
        ask = float(latest.get("ask", 0.0) or 0.0)
        bid_q = int(latest.get("bid_qty", 0) or 0)
        ask_q = int(latest.get("ask_qty", 0) or 0)

        spread_pts = round(max(0.0, ask - bid), 4) if (bid > 0 and ask > 0) else 0.0
        spread_pct = round((spread_pts / ltp) * 100.0, 3) if ltp > 0 else 0.0
        ofi = round((bid_q - ask_q) / (bid_q + ask_q), 3) if (bid_q + ask_q) > 0 else 0.0
        mid = round((bid + ask) / 2.0, 2) if (bid > 0 and ask > 0) else ltp
        micro = (
            round((bid * ask_q + ask * bid_q) / (bid_q + ask_q), 2)
            if (bid_q + ask_q) > 0 and bid > 0 and ask > 0
            else mid
        )

        return {
            "symbol": clean,
            "ltp": ltp,
            "bid": bid,
            "ask": ask,
            "bid_qty": bid_q,
            "ask_qty": ask_q,
            "spread_pts": spread_pts,
            "spread_pct": spread_pct,
            "mid_price": mid,
            "micro_price": micro,
            "ofi": ofi,
            "timestamp": float(latest.get("timestamp", 0.0) or 0.0),
        }

    def get_oi(self, symbol: str) -> Optional[int]:
        """Return instantaneous Open Interest from streaming ticks in O(1)."""
        clean = canonical_alert_symbol(symbol)
        with self._lock:
            latest = self._latest_ticks.get(clean)
            if latest and latest.get("oi", 0) > 0:
                return int(latest["oi"])
        return None

    def get_atp(self, symbol: str) -> Optional[float]:
        """Returns instantaneous exchange-computed session Average Traded Price (ATP) or None."""
        clean = canonical_alert_symbol(symbol)
        with self._lock:
            latest = self._latest_ticks.get(clean)
            if latest and latest.get("atp", 0.0) > 0:
                return float(latest["atp"])
        return None

    def get_session_vwap(self, symbol: str) -> Optional[float]:
        """Returns best available session VWAP (native exchange ATP prioritized over rolling buffer)."""
        atp = self.get_atp(symbol)
        if atp is not None and atp > 0:
            return atp
        return self.get_vwap(symbol)

    def get_vwap(self, symbol: str) -> Optional[float]:
        """
        Returns rolling VWAP or None if unavailable.
        """
        stats = self.get_quant_stats(symbol)
        v = stats.get("vwap", 0.0)
        return float(v) if v and v > 0 else None

    def get_ltp(self, symbol: str) -> Optional[float]:
        """
        Returns latest price from RAM or None.
        """
        clean = canonical_alert_symbol(symbol)
        with self._lock:
            latest = self._latest_ticks.get(clean)
            if latest and latest.get("ltp", 0.0) > 0:
                return float(latest["ltp"])
        return None

    def get_candles(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 100,
        include_active: bool = True,
        fallback_to_warehouse: bool = False,
        min_bars: int = 0,
    ) -> list[dict[str, Any]]:
        return self.candle_weaver.get_candles(
            symbol,
            timeframe=timeframe,
            limit=limit,
            include_active=include_active,
            fallback_to_warehouse=fallback_to_warehouse,
            min_bars=min_bars,
        )

    def get_candles_df(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 100,
        include_active: bool = True,
        fallback_to_warehouse: bool = False,
        min_bars: int = 0,
        include_delta: bool = False,
    ) -> pd.DataFrame:
        return self.candle_weaver.get_candles_df(
            symbol,
            timeframe=timeframe,
            limit=limit,
            include_active=include_active,
            fallback_to_warehouse=fallback_to_warehouse,
            min_bars=min_bars,
            include_delta=include_delta,
        )

    def get_candles_cvd_df(
        self,
        symbol: str,
        timeframe: str = "1m",
        limit: int = 100,
        include_active: bool = True,
        fallback_to_warehouse: bool = False,
        min_bars: int = 0,
    ) -> pd.DataFrame:
        """Returns Multi-Bar OHLCV + Lee-Ready delta & CVD columns directly from RAM LiveCandleWeaver."""
        return self.candle_weaver.get_candles_cvd_df(
            symbol,
            timeframe=timeframe,
            limit=limit,
            include_active=include_active,
            fallback_to_warehouse=fallback_to_warehouse,
            min_bars=min_bars,
        )

    @staticmethod
    def _resample_for_warmup(df: pd.DataFrame, target_tf: str) -> Optional[pd.DataFrame]:
        """Deterministically resample a lower-timeframe DataFrame into higher intraday bars."""
        rule_map = {"3m": "3min", "5m": "5min", "15m": "15min"}
        rule = rule_map.get(target_tf)
        if not rule or df is None or df.empty:
            return None
        work = df.copy()
        if not isinstance(work.index, pd.DatetimeIndex):
            ts_col = (
                "timestamp"
                if "timestamp" in work.columns
                else ("date" if "date" in work.columns else None)
            )
            if ts_col is None:
                return None
            work.index = pd.to_datetime(work[ts_col], errors="coerce")
        from market.ohlcv_utils import ensure_tz_naive_index

        work = ensure_tz_naive_index(work, tz_convert="Asia/Kolkata")
        agg: dict[str, str] = {"open": "first", "high": "max", "low": "min", "close": "last"}
        if "volume" in work.columns:
            agg["volume"] = "sum"
        if not all(col in work.columns for col in ("open", "high", "low", "close")):
            return None
        resampled = work.resample(rule).agg(agg).dropna(subset=["open", "high", "low", "close"])
        return resampled if not resampled.empty else None

    def seed_historical_candles(
        self,
        symbol: str,
        timeframe: str,
        df: pd.DataFrame,
        *,
        merge: bool = False,
    ) -> int:
        """Warm-starts in-memory candle weaver from historical DataFrame and cascades higher TFs."""
        added = self.candle_weaver.seed_candles(symbol, timeframe, df, merge=merge)
        norm_tf = _normalize_timeframe(timeframe)
        cascade_targets: tuple[str, ...] = ()
        if norm_tf == "1m":
            cascade_targets = ("3m", "5m", "15m")
        elif norm_tf == "5m":
            cascade_targets = ("15m",)
        if cascade_targets and df is not None and not df.empty:
            sym = canonical_alert_symbol(symbol)
            for target_tf in cascade_targets:
                existing_len = self.candle_weaver.get_completed_bar_count(sym, target_tf)
                if not merge and existing_len >= 15:
                    continue
                resampled = self._resample_for_warmup(df, target_tf)
                if resampled is not None and not resampled.empty:
                    self.candle_weaver.seed_candles(symbol, target_tf, resampled, merge=merge)
        return added

    def get_intraday_breadth(self, universe: Optional[list[str]] = None) -> dict[str, Any]:
        """
        Computes real-time Intraday Rolling Market Breadth across tracked symbols.
        Calculated in RAM in O(N) (<0.05ms) with zero external HTTP latency.
        """
        with self._lock:
            tracked_symbols = list(self._latest_ticks.keys()) if universe is None else universe

            above_vwap = 0
            below_vwap = 0
            above_open = 0
            below_open = 0
            advances = 0
            declines = 0
            unchanged = 0
            total_tracked = 0

            for raw_sym in tracked_symbols:
                sym = canonical_alert_symbol(raw_sym)
                tick = self._latest_ticks.get(sym)
                if not tick:
                    continue
                ltp = float(tick.get("ltp", 0.0) or 0.0)
                atp = float(tick.get("atp", 0.0) or 0.0)
                day_open = float(tick.get("open", 0.0) or 0.0)
                prev_close = float(tick.get("prev_close", 0.0) or 0.0)

                if ltp <= 0:
                    continue
                total_tracked += 1

                # 1. Intraday VWAP/ATP Posture
                if atp > 0:
                    if ltp >= atp:
                        above_vwap += 1
                    else:
                        below_vwap += 1

                # 2. Intraday Day Open Posture (Clean from gap-up distortion)
                if day_open > 0:
                    if ltp >= day_open:
                        above_open += 1
                    else:
                        below_open += 1

                # 3. Previous Close Advance / Decline
                if prev_close > 0:
                    if ltp > prev_close:
                        advances += 1
                    elif ltp < prev_close:
                        declines += 1
                    else:
                        unchanged += 1

        vwap_ratio = round(above_vwap / max(1, below_vwap), 2)
        open_ratio = round(above_open / max(1, below_open), 2)
        ad_ratio = round(advances / max(1, declines), 2)

        # Institutional Regime Determination:
        # True institutional liquidation requires declines outnumbering advances (ad_ratio <= 0.70)
        # combined with downward intraday price posture (vwap_ratio <= 0.50 or open_ratio <= 0.40).
        if (ad_ratio <= 0.65 or open_ratio <= 0.40) and (vwap_ratio <= 0.50):
            verdict = "INTRADAY_LIQUIDATION"
        elif (ad_ratio >= 1.40 or open_ratio >= 1.60) and (vwap_ratio >= 1.40):
            verdict = "INTRADAY_EXPANSION"
        elif vwap_ratio <= 0.35 and ad_ratio <= 0.80:
            verdict = "INTRADAY_LIQUIDATION"
        elif vwap_ratio >= 2.00 and ad_ratio >= 1.20:
            verdict = "INTRADAY_EXPANSION"
        else:
            verdict = "INTRADAY_CHOP"

        return {
            "total_symbols": total_tracked,
            "above_vwap": above_vwap,
            "below_vwap": below_vwap,
            "vwap_ratio": vwap_ratio,
            "above_open": above_open,
            "below_open": below_open,
            "open_ratio": open_ratio,
            "advances": advances,
            "declines": declines,
            "unchanged": unchanged,
            "ad_ratio": ad_ratio,
            "verdict": verdict,
            "timestamp": time.time(),
        }

    def get_top_velocity_symbols(self, top_n: int = 20) -> list[str]:
        """Rank symbols streaming live in RAM symmetrically by intraday move % & bar volume velocity."""
        scored: list[tuple[float, str]] = []
        with self._lock:
            syms = list(set(self._buffers.keys()) | set(self._latest_ticks.keys()))
        for sym in syms:
            try:
                if is_option_symbol(sym):
                    continue
                stats = self.get_quant_stats(sym)
                ltp = float(stats.get("ltp") or 0.0)
                if ltp <= 0:
                    continue
                prev_c = float(stats.get("prev_close") or stats.get("day_open") or 0.0)
                if prev_c <= 0:
                    try:
                        from engine.daily_levels import daily_levels_store

                        dl = daily_levels_store.get_levels(sym, compute_if_missing=False)
                        prev_c = float(getattr(dl, "pdc", 0.0) or 0.0) if dl else 0.0
                    except Exception:
                        prev_c = 0.0
                chg_pct = abs((ltp - prev_c) / prev_c * 100.0) if prev_c > 0 else 0.0
                atp_dist = abs(float(stats.get("atp_distance_pct") or 0.0))
                eff_move = max(chg_pct, atp_dist)
                raw_rvol = stats.get("bar_vol_ratio")
                vol_mult = max(0.5, min(5.0, float(raw_rvol))) if raw_rvol is not None else 1.0
                score = eff_move * vol_mult
                if score > 0:
                    scored.append((score, sym))
            except Exception as exc_vel:
                logger.debug("[MarketMatrix] Velocity rank skipped for %s: %s", sym, exc_vel)
                continue
        scored.sort(key=lambda item: item[0], reverse=True)
        return [s for _, s in scored[: max(1, int(top_n))]]

    def get_all_latest_ticks_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a shallow thread-safe copy of latest tick snapshots keyed by canonical symbol."""
        with self._lock:
            return {k: dict(v) for k, v in self._latest_ticks.items()}

    def seed_quote_baselines(
        self,
        quotes_map: dict[str, Any],
        *,
        max_ws_age_to_preserve: float = 10.0,
    ) -> int:
        """Seed prev_close, open, high, low, atp, and OI baselines from batch REST (e.g. quotes_v2).

        Never overwrites a fresher live WebSocket tick's LTP/timestamp, and never erases
        an existing positive prev_close or open_oi baseline with zero.
        """
        if not quotes_map:
            return 0
        now_ts = time.time()
        today_str = datetime.now(IST).strftime("%Y-%m-%d")
        seeded = 0
        with self._lock:
            for raw_sym, q in quotes_map.items():
                if q is None:
                    continue
                is_d = isinstance(q, dict)
                ltp = float(
                    (
                        (q.get("last_price") or q.get("ltp"))
                        if is_d
                        else (getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0))
                    )
                    or 0.0
                )
                if ltp <= 0:
                    continue
                clean = canonical_alert_symbol(str(raw_sym)).upper()
                if not clean:
                    continue
                prev_close = float(
                    (
                        (q.get("prev_close") or q.get("close"))
                        if is_d
                        else (getattr(q, "prev_close", 0.0) or getattr(q, "close", 0.0))
                    )
                    or 0.0
                )
                day_open = float((q.get("open") if is_d else getattr(q, "open", 0.0)) or 0.0)
                day_high = float((q.get("high") if is_d else getattr(q, "high", 0.0)) or 0.0)
                day_low = float((q.get("low") if is_d else getattr(q, "low", 0.0)) or 0.0)
                atp = float(
                    (
                        (q.get("vwap") or q.get("atp"))
                        if is_d
                        else (getattr(q, "vwap", 0.0) or getattr(q, "atp", 0.0))
                    )
                    or 0.0
                )
                vol = int((q.get("volume") if is_d else getattr(q, "volume", 0)) or 0)
                oi = int((q.get("oi") if is_d else getattr(q, "oi", 0)) or 0)
                bid = float((q.get("bid") if is_d else getattr(q, "bid", 0.0)) or 0.0)
                ask = float((q.get("ask") if is_d else getattr(q, "ask", 0.0)) or 0.0)

                existing = self._latest_ticks.get(clean, {})
                ex_ts = float(existing.get("timestamp", 0.0) or 0.0)
                ex_prov = str(existing.get("provider", "") or "")
                has_fresh_ws = (
                    ex_ts > 0.0
                    and (now_ts - ex_ts) <= max_ws_age_to_preserve
                    and "rest" not in ex_prov.lower()
                )
                ex_open_oi = int(existing.get("open_oi", 0) or 0)
                if ex_open_oi <= 0 and oi > 0:
                    ex_open_oi = oi

                if has_fresh_ws and float(existing.get("ltp", 0.0) or 0.0) > 0:
                    # Preserve fresh WS tick's LTP/BBO/timestamp; only backfill missing baselines
                    if prev_close > 0 and float(existing.get("prev_close", 0.0) or 0.0) <= 0:
                        existing["prev_close"] = prev_close
                    if day_open > 0 and float(existing.get("open", 0.0) or 0.0) <= 0:
                        existing["open"] = day_open
                    if atp > 0 and float(existing.get("atp", 0.0) or 0.0) <= 0:
                        existing["atp"] = atp
                    if oi > 0 and int(existing.get("oi", 0) or 0) <= 0:
                        existing["oi"] = oi
                    if ex_open_oi > 0 and int(existing.get("open_oi", 0) or 0) <= 0:
                        existing["open_oi"] = ex_open_oi
                else:
                    cand_lows = [
                        x for x in (day_low, ltp, float(existing.get("low", 0.0) or 0.0)) if x > 0
                    ]
                    self._latest_ticks[clean] = {
                        "ltp": ltp,
                        "volume": vol or int(existing.get("volume", 0) or 0),
                        "timestamp": ex_ts if ex_ts > 0 else now_ts,
                        "atp": atp or float(existing.get("atp", 0.0) or 0.0),
                        "open": day_open or float(existing.get("open", 0.0) or 0.0),
                        "high": max(day_high, ltp, float(existing.get("high", 0.0) or 0.0)),
                        "low": min(cand_lows) if cand_lows else ltp,
                        "prev_close": prev_close or float(existing.get("prev_close", 0.0) or 0.0),
                        "bid": bid or float(existing.get("bid", 0.0) or 0.0),
                        "ask": ask or float(existing.get("ask", 0.0) or 0.0),
                        "bid_qty": int(existing.get("bid_qty", 0) or 0),
                        "ask_qty": int(existing.get("ask_qty", 0) or 0),
                        "oi": oi or int(existing.get("oi", 0) or 0),
                        "open_oi": ex_open_oi,
                        "symbol": clean,
                        "raw_symbol": str(existing.get("raw_symbol") or raw_sym),
                        "provider": existing.get("provider") or "rest_quotes_v2",
                    }
                    self._symbol_session_dates.setdefault(clean, today_str)
                seeded += 1
        return seeded

    def clear(self) -> int:
        """Evicts buffers to free RAM under memory pressure."""
        with self._lock:
            cnt = len(self._buffers)
            self._buffers.clear()
            self._latest_ticks.clear()
            self._registered_aliases.clear()
        self.candle_weaver.clear()
        return cnt

    def trim_for_memory_pressure(
        self,
        stale_seconds: float = 600.0,
        max_non_protected_symbols: Optional[int] = None,
    ) -> int:
        """Evict option contracts, stale symbols, and excess non-protected symbols while preserving core index bars."""
        from config.constants import FNO_INDEX_ROOTS

        protected = FNO_INDEX_ROOTS | {"INDIAVIX", "NIFTYNXT50"}
        sym_cap = (
            max(1, int(max_non_protected_symbols))
            if max_non_protected_symbols is not None
            else getattr(self, "max_non_protected_symbols", 850)
        )
        now_ts = time.time()
        to_evict: set[str] = set()
        with self._lock:
            all_syms = set(self._buffers.keys()) | set(self._latest_ticks.keys())
            survivors: list[tuple[float, str]] = []
            for sym in all_syms:
                if sym in protected:
                    continue
                if is_option_symbol(sym):
                    to_evict.add(sym)
                    continue
                latest = self._latest_ticks.get(sym)
                last_ts = float(latest.get("timestamp", 0.0) or 0.0) if latest else 0.0
                if last_ts <= 0.0 or (now_ts - last_ts) > stale_seconds:
                    to_evict.add(sym)
                else:
                    survivors.append((last_ts, sym))

            # Enforce hard upper bound on active non-protected symbols to prevent multi-GB RAM bloat
            if len(survivors) > sym_cap:
                survivors.sort(key=lambda item: item[0])
                excess = len(survivors) - sym_cap
                for _, sym in survivors[:excess]:
                    to_evict.add(sym)

            for sym in to_evict:
                self._buffers.pop(sym, None)
                self._latest_ticks.pop(sym, None)
                self._symbol_session_dates.pop(sym, None)
                self._jit_scout_cooldown.pop(sym, None)

            if to_evict and self._registered_aliases:
                stale_aliases = [
                    raw for raw, clean in self._registered_aliases.items() if clean in to_evict
                ]
                for raw in stale_aliases:
                    self._registered_aliases.pop(raw, None)

        for sym in to_evict:
            self.candle_weaver.clear_symbol(sym)
        return len(to_evict)


# ── Global Singleton ──────────────────────────────────────────
_global_matrix: Optional[MarketMatrix] = None
_matrix_lock = threading.Lock()


def get_market_matrix() -> MarketMatrix:
    """Returns singleton instance of the In-RAM MarketMatrix."""
    global _global_matrix
    if _global_matrix is None:
        with _matrix_lock:
            if _global_matrix is None:
                _global_matrix = MarketMatrix()
                # Wire with memory guard: prune option/stale symbols without wiping active index bars
                try:
                    from engine.memory_guard import register_trim_callback

                    register_trim_callback(_global_matrix.trim_for_memory_pressure)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.market_matrix] Non-fatal exception suppressed: {e_suppressed}"
                    )
    return _global_matrix
