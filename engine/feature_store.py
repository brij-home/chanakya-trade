"""
engine/feature_store.py
───────────────────────
Bar-Indexed Quant Feature Store & Canonical Indicator Helper Facade.

Eliminates per-tick full-DataFrame recomputations caused by `round(last_close, 4)` cache
keys by separating immutable closed-bar prefix state `(symbol, timeframe, closed_bar_ts)`
from O(1) incremental forming-candle updates (`ema_9`, `ema_20`, `ema_50`, `atr_14`,
Bollinger/Keltner squeeze, VWAP, NR7, RVOL, stage hints).

Also exposes array/Series wrappers over `analysis/technical.py` so `engine/detectors/*`
consume standardized SSOT indicator primitives instead of inline `.ewm()`/`.rolling()`.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import math
from typing import Any, Optional

import numpy as np
import pandas as pd

from analysis.technical import atr_array, ema_array, rolling_mean_array
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("engine.feature_store")

_MAX_BAR_PREFIX_CACHE = 1024
_MAX_TICK_EXACT_CACHE = 1024


@dataclass(slots=True)
class ClosedBarState:
    """Immutable indicator prefix state built from closed bars `df.iloc[:-1]`."""

    prefix_key: tuple[Any, ...]
    symbol: str
    timeframe: str
    last_bar_idx: str
    last_sess_date: Any
    vwap_source: str
    prev_close: float
    ema9_prev: float
    ema20_prev: float
    ema50_prev: float
    tr13_sum: float
    tr_window_count: int
    close19_sum: float
    close19_sq_sum: float
    close_window_count: int
    range6_min: float
    range_window_count: int
    vol19_sum: float
    vol19_count: int
    tod_median: Optional[float]
    sess_tp_vol_prev: float
    sess_vol_prev: float
    session_bar_count: int
    sess_vwap_minus3: Optional[float]
    sess_ema20_minus3: Optional[float]
    sess_close_minus3: Optional[float]
    sess_close_0: Optional[float]
    base_features: dict[str, Any]
    last_forming_vol: float = 0.0


def _resolve_ram_forming_futures_vol(
    symbol: str, timeframe: str, last_bar_idx: str
) -> Optional[float]:
    """Read latest forming front-month index future volume purely from RAM MarketMatrix (0 REST)."""
    try:
        from engine.index_flow_proxy import resolve_front_month_index_future
        from engine.market_matrix import get_market_matrix

        fut_sym = resolve_front_month_index_future(symbol)
        if not fut_sym:
            return None
        mm = get_market_matrix()
        ram_fut = mm.get_candles_cvd_df(fut_sym, timeframe=timeframe, limit=4)
        if (ram_fut is None or ram_fut.empty) and ":" in fut_sym:
            ram_fut = mm.get_candles_cvd_df(fut_sym.split(":", 1)[-1], timeframe=timeframe, limit=4)
        if ram_fut is None or ram_fut.empty or "volume" not in ram_fut.columns:
            return None
        # Match forming bar timestamp when available; otherwise use latest RAM forming bar volume.
        if last_bar_idx and str(ram_fut.index[-1]) == str(last_bar_idx):
            v = float(ram_fut["volume"].iloc[-1] or 0.0)
            return v if v > 0 else None
        if last_bar_idx:
            for ts_val, vol_val in zip(ram_fut.index, ram_fut["volume"]):
                if str(ts_val) == str(last_bar_idx):
                    v = float(vol_val or 0.0)
                    return v if v > 0 else None
        # Only use latest RAM futures volume when timestamps match or share the same session date.
        if last_bar_idx and str(ram_fut.index[-1])[:10] != str(last_bar_idx)[:10]:
            return None
        v_last = float(ram_fut["volume"].iloc[-1] or 0.0)
        return v_last if v_last > 0 else None
    except Exception:
        return None


class BarFeatureStore:
    """Two-tier `(closed_bar_prefix -> O(1) forming_tick)` feature cache."""

    def __init__(self, max_size: int = _MAX_BAR_PREFIX_CACHE) -> None:
        self._closed_cache: BoundedTTLCache[tuple[Any, ...], ClosedBarState] = BoundedTTLCache(
            ttl_seconds=None,
            max_size=max_size,
            name="feature_store_closed",
        )
        self._exact_cache: BoundedTTLCache[tuple[Any, ...], dict[str, Any]] = BoundedTTLCache(
            ttl_seconds=None,
            max_size=_MAX_TICK_EXACT_CACHE,
            name="feature_store_exact",
        )

    def clear(self) -> None:
        self._closed_cache.clear()
        self._exact_cache.clear()

    @staticmethod
    def build_prefix_key(
        clean_symbol: str,
        tf_norm: str,
        df: pd.DataFrame,
        high: pd.Series,
        low: pd.Series,
        close: pd.Series,
        vol: pd.Series,
    ) -> tuple[Any, ...]:
        """Cache key fixed across intra-bar ticks (depends only on bars `[:-1]` and `index[-1]`)."""
        n = len(df)
        if n < 2:
            return (clean_symbol, tf_norm, n, str(df.index[-1]))
        return (
            clean_symbol,
            tf_norm,
            n,
            str(df.index[0]),
            round(float(close.iloc[0]), 6),
            str(df.index[-2]),
            round(float(close.iloc[-2]), 6),
            round(float(high.iloc[-2]), 6),
            round(float(low.iloc[-2]), 6),
            round(float(vol.iloc[-2]), 2),
            str(df.index[-1]),
        )

    def get_exact(self, exact_key: tuple[Any, ...]) -> Optional[dict[str, Any]]:
        cached = self._exact_cache.get(exact_key)
        return dict(cached) if cached is not None else None

    def try_incremental_forming_update(
        self,
        prefix_key: tuple[Any, ...],
        last_close: float,
        last_high: float,
        last_low: float,
        last_vol: float,
        exact_key: tuple[Any, ...],
    ) -> Optional[dict[str, Any]]:
        """Update forming-bar indicators in O(1) without recomputing history."""
        state = self._closed_cache.get(prefix_key)
        if state is None:
            return None

        eff_last_vol = max(0.0, float(last_vol))
        # Zero-volume spot index DataFrames overlay front-month futures volume via RAM MarketMatrix.
        if state.vwap_source not in ("SPOT_VOLUME", "UNAVAILABLE"):
            if eff_last_vol <= 0.0:
                ram_fut_vol = _resolve_ram_forming_futures_vol(
                    state.symbol, state.timeframe, state.last_bar_idx
                )
                eff_last_vol = (
                    ram_fut_vol
                    if (ram_fut_vol is not None and ram_fut_vol > 0.0)
                    else max(0.0, float(state.last_forming_vol))
                )

        feat = dict(state.base_features)

        a9 = 2.0 / 10.0
        a20 = 2.0 / 21.0
        a50 = 2.0 / 51.0
        ema9 = a9 * last_close + (1.0 - a9) * state.ema9_prev
        ema20 = a20 * last_close + (1.0 - a20) * state.ema20_prev
        ema50 = a50 * last_close + (1.0 - a50) * state.ema50_prev

        tr_cur = max(
            last_high - last_low,
            abs(last_high - state.prev_close),
            abs(last_low - state.prev_close),
        )
        tr_cnt = state.tr_window_count + 1
        if tr_cnt >= 5:
            atr14 = (state.tr13_sum + tr_cur) / float(tr_cnt)
        else:
            atr14 = max(0.01, last_close * 0.005)
        atr14 = max(1e-6, atr14)
        natr_pct = (atr14 / max(last_close, 1e-6)) * 100.0

        sess_vol_tot = state.sess_vol_prev + eff_last_vol
        tp_cur = (last_high + last_low + last_close) / 3.0
        if sess_vol_tot > 0:
            vwap: Optional[float] = (state.sess_tp_vol_prev + tp_cur * eff_last_vol) / sess_vol_tot
            vwap_dist_atr = (last_close - vwap) / atr14
            vwap_source = state.vwap_source
        else:
            vwap = None
            vwap_dist_atr = 0.0
            vwap_source = "UNAVAILABLE"

        vwap_slope_atr = 0.0
        if state.session_bar_count >= 4 and vwap is not None and state.sess_vwap_minus3 is not None:
            vwap_slope_atr = (vwap - state.sess_vwap_minus3) / atr14

        if state.session_bar_count >= 4 and state.sess_close_minus3 is not None:
            e20_ref = state.sess_ema20_minus3 if state.sess_ema20_minus3 is not None else ema20
            ema20_slope_atr = (ema20 - e20_ref) / atr14
            c_ref = state.sess_close_minus3
            move_3b_signed_atr = (last_close - c_ref) / atr14 if c_ref > 0 else 0.0
            move_3b_atr = abs(move_3b_signed_atr)
            roc_3bar = ((last_close - c_ref) / c_ref) * 100.0 if c_ref > 0 else 0.0
        elif state.session_bar_count >= 2 and state.sess_close_0 is not None:
            e20_ref = state.sess_ema20_minus3 if state.sess_ema20_minus3 is not None else ema20
            ema20_slope_atr = (ema20 - e20_ref) / atr14
            c_ref = state.sess_close_0
            move_3b_signed_atr = (last_close - c_ref) / atr14 if c_ref > 0 else 0.0
            move_3b_atr = abs(move_3b_signed_atr)
            roc_3bar = ((last_close - c_ref) / c_ref) * 100.0 if c_ref > 0 else 0.0
        else:
            ema20_slope_atr = 0.0
            move_3b_signed_atr = 0.0
            move_3b_atr = 0.0
            roc_3bar = 0.0

        bb_cnt = state.close_window_count + 1
        if bb_cnt >= 10:
            bb_mid = (state.close19_sum + last_close) / float(bb_cnt)
            var_val = max(
                0.0,
                ((state.close19_sq_sum + last_close * last_close) / float(bb_cnt))
                - bb_mid * bb_mid,
            )
            bb_std = math.sqrt(var_val)
            bb_upper = bb_mid + 2.0 * bb_std
            bb_lower = bb_mid - 2.0 * bb_std
            kc_upper = ema20 + 1.5 * atr14
            kc_lower = ema20 - 1.5 * atr14
            squeeze_on = bool(bb_upper < kc_upper and bb_lower > kc_lower)
            bb_width_pct = ((bb_upper - bb_lower) / max(1e-6, bb_mid)) * 100.0
        else:
            squeeze_on = bool(feat.get("kc_squeeze_on", False))
            bb_width_pct = float(feat.get("bb_width_pct", 0.0) or 0.0)

        rng_cur = abs(last_high - last_low)
        nr7 = bool(
            state.range_window_count >= 6 and rng_cur <= min(state.range6_min, rng_cur) + 1e-9
        )

        v_cnt = state.vol19_count + 1
        vol_ma20 = (state.vol19_sum + eff_last_vol) / float(v_cnt) if v_cnt >= 5 else 0.0
        vol_ratio = (eff_last_vol / vol_ma20) if vol_ma20 > 0 else 0.0
        tod_rvol = (
            (eff_last_vol / state.tod_median)
            if (state.tod_median is not None and state.tod_median > 0)
            else vol_ratio
        )
        eff_vol_ratio = max(vol_ratio, tod_rvol)

        ema_dist_atr = abs(last_close - ema20) / atr14
        if ema_dist_atr > 1.75:
            stage = "EXTENDED"
        elif (squeeze_on or nr7) and ema_dist_atr <= 0.60 and eff_vol_ratio < 1.3:
            stage = "STALK"
        elif (squeeze_on or nr7 or ema_dist_atr <= 0.45) and eff_vol_ratio >= 1.15:
            stage = "PRIMED"
        elif eff_vol_ratio >= 1.50 and ema_dist_atr <= 1.35:
            stage = "IGNITED"
        else:
            stage = "STALK" if ema_dist_atr <= 0.80 else "NEUTRAL"

        feat["last_close"] = round(last_close, 4)
        feat["ema_9"] = round(ema9, 4)
        feat["ema_20"] = round(ema20, 4)
        feat["ema_50"] = round(ema50, 4)
        feat["atr_14"] = round(atr14, 4)
        feat["natr_pct"] = round(natr_pct, 4)
        feat["vwap"] = round(vwap, 4) if vwap is not None else None
        feat["vwap_source"] = vwap_source
        feat["vwap_dist_atr"] = round(vwap_dist_atr, 3)
        feat["vwap_slope_atr"] = round(vwap_slope_atr, 3)
        feat["ema20_slope_atr"] = round(ema20_slope_atr, 3)
        feat["move_3b_atr"] = round(move_3b_atr, 3)
        feat["move_3b_signed_atr"] = round(move_3b_signed_atr, 3)
        feat["roc_3bar"] = round(roc_3bar, 4)
        feat["bb_width_pct"] = round(bb_width_pct, 4)
        feat["kc_squeeze_on"] = squeeze_on
        feat["nr7"] = nr7
        feat["vol_ratio"] = round(vol_ratio, 3)
        feat["tod_rvol"] = round(tod_rvol, 3)
        feat["ema20_dist_atr"] = round(ema_dist_atr, 3)
        feat["pre_breakout_stage"] = stage
        # Explicitly tag closed-bar-anchored fields during forming-bar incremental updates
        feat["bar_is_forming"] = True
        feat["forming_bar_stale_fields"] = [
            "rsi_14",
            "adx_14",
            "er_12",
            "htf_ema_diff_atr",
            "rv_20",
            "ofi_bar",
            "vpin_bar",
            "chop_14",
            "normalized_roc",
            "roc_acceleration",
            "bb_width_slope_pct",
        ]
        atr_tf = {
            "1m": "atr_1m",
            "3m": "atr_3m",
            "5m": "atr_5m",
            "15m": "atr_15m",
            "30m": "atr_30m",
            "60m": "atr_60m",
            "day": "atr_daily",
        }.get(state.timeframe)
        if atr_tf:
            feat[atr_tf] = round(atr14, 4)

        self._exact_cache.set(exact_key, dict(feat))
        return feat

    def store(
        self,
        *,
        exact_key: tuple[Any, ...],
        closed_state: ClosedBarState,
        features: dict[str, Any],
    ) -> None:
        self._closed_cache.set(closed_state.prefix_key, closed_state)
        self._exact_cache.set(exact_key, dict(features))


_DEFAULT_STORE: Optional[BarFeatureStore] = None


def get_feature_store() -> BarFeatureStore:
    """Return global singleton BarFeatureStore."""
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = BarFeatureStore()
    return _DEFAULT_STORE


def clear_feature_store_cache() -> None:
    """Clear all BarFeatureStore caches (for test isolation and memory trim)."""
    get_feature_store().clear()


# ── Canonical Detector Indicator Wrappers (eliminating inline .ewm/.rolling) ──


def ema_values(values: Any, span: int) -> np.ndarray:
    """Compute EMA numpy array via `analysis.technical.ema_array` SSOT."""
    arr = np.asarray(values, dtype=np.float64)
    if len(arr) == 0:
        return np.empty(0, dtype=np.float64)
    return ema_array(arr, span=max(1, int(span)), adjust=False)


def ema_series(series: pd.Series, span: int) -> pd.Series:
    """Compute EMA pandas Series preserving input index via `ema_array` SSOT."""
    vals = ema_values(series.to_numpy(dtype=np.float64), span=span)
    return pd.Series(vals, index=series.index, dtype=float)


def ema_last(values: Any, span: int, default: float = 0.0) -> float:
    """Return latest EMA scalar value via `ema_array` SSOT."""
    arr = ema_values(values, span=span)
    if len(arr) == 0 or not np.isfinite(arr[-1]):
        return float(default)
    return float(arr[-1])


def rolling_mean_last(
    values: Any,
    window: int,
    min_periods: int = 1,
    default: float = 0.0,
) -> float:
    """Compute latest sliding mean via `analysis.technical.rolling_mean_array` SSOT."""
    arr = np.asarray(values, dtype=np.float64)
    if len(arr) == 0:
        return float(default)
    w = max(1, int(window))
    if len(arr) < w:
        valid = arr[np.isfinite(arr)]
        if len(valid) >= min_periods:
            return float(np.mean(valid))
        return float(default)
    out = rolling_mean_array(arr, window=w, min_periods=min_periods)
    val = out[-1]
    return float(val) if np.isfinite(val) else float(default)


def sma_atr_last(
    high: Any,
    low: Any,
    close: Any,
    period: int = 14,
    min_periods: int = 1,
    default: Optional[float] = None,
) -> Optional[float]:
    """Compute latest Wilder EWM ATR scalar via `analysis.technical.atr_array` SSOT."""
    h_arr = np.asarray(high, dtype=np.float64)
    l_arr = np.asarray(low, dtype=np.float64)
    c_arr = np.asarray(close, dtype=np.float64)
    if len(c_arr) == 0:
        return default
    arr = atr_array(h_arr, l_arr, c_arr, period=period, smoothing="wilder", min_periods=min_periods)
    val = arr[-1] if len(arr) else np.nan
    return float(val) if np.isfinite(val) else default


def _build_closed_bar_state_hook(
    *,
    prefix_key: tuple[Any, ...],
    clean_symbol: str,
    tf_norm: str,
    last_bar_idx: str,
    last_sess_d: Any,
    vwap_source: str,
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    vol: pd.Series,
    ema_9_s: np.ndarray,
    ema_20_s: pd.Series,
    ema_50_s: np.ndarray,
    sess_mask: Optional[np.ndarray],
    sess_tp: pd.Series,
    sess_vol: pd.Series,
    sess_close: pd.Series,
    sess_ema20: pd.Series,
    tod_median: Optional[float],
    features: dict[str, Any],
) -> ClosedBarState:
    """Capture immutable closed-bar prefix state for O(1) forming-candle ticks."""
    c_np = close.to_numpy(dtype=np.float64)
    h_np = high.to_numpy(dtype=np.float64)
    l_np = low.to_numpy(dtype=np.float64)
    v_np = vol.to_numpy(dtype=np.float64)
    # True range prefix (`[:-1]`)
    from analysis.technical import true_range_array

    tr_np = true_range_array(h_np, l_np, c_np)
    tr_prev = tr_np[:-1]
    tr13_tail = tr_prev[-13:] if len(tr_prev) >= 13 else tr_prev
    tr13_sum = float(np.nansum(tr13_tail))
    tr_window_count = len(tr13_tail)

    c_prev19 = c_np[:-1][-19:]
    close19_sum = float(np.nansum(c_prev19))
    close19_sq_sum = float(np.nansum(c_prev19 * c_prev19))
    rng_prev6 = np.abs(h_np[:-1] - l_np[:-1])[-6:]
    v_prev19 = v_np[:-1][-19:]

    # Session prefix without current forming bar
    if len(sess_tp) >= 2:
        sess_tp_vol_prev = float((sess_tp.iloc[:-1] * sess_vol.iloc[:-1]).sum())
        sess_vol_prev = float(sess_vol.iloc[:-1].sum())
    else:
        sess_tp_vol_prev = 0.0
        sess_vol_prev = 0.0

    sess_vwap_minus3: Optional[float] = None
    sess_ema20_minus3: Optional[float] = None
    sess_close_minus3: Optional[float] = None
    sess_close_0: Optional[float] = None
    sbc = int(len(sess_tp))
    if sbc >= 4:
        sess_close_minus3 = float(sess_close.iloc[-4])
        sess_ema20_minus3 = float(sess_ema20.iloc[-4])
        sv_prefix_3 = float(sess_vol.iloc[:-3].sum())
        if sv_prefix_3 > 0:
            sess_vwap_minus3 = float((sess_tp.iloc[:-3] * sess_vol.iloc[:-3]).sum() / sv_prefix_3)
    elif sbc >= 2:
        sess_close_0 = float(sess_close.iloc[0])
        sess_ema20_minus3 = float(sess_ema20.iloc[0])

    return ClosedBarState(
        prefix_key=prefix_key,
        symbol=clean_symbol,
        timeframe=tf_norm,
        last_bar_idx=last_bar_idx,
        last_sess_date=last_sess_d,
        vwap_source=vwap_source,
        prev_close=float(c_np[-2]),
        ema9_prev=float(ema_9_s[-2]),
        ema20_prev=float(ema_20_s.iloc[-2]),
        ema50_prev=float(ema_50_s[-2]),
        tr13_sum=tr13_sum,
        tr_window_count=tr_window_count,
        close19_sum=close19_sum,
        close19_sq_sum=close19_sq_sum,
        close_window_count=len(c_prev19),
        range6_min=float(np.min(rng_prev6)) if len(rng_prev6) else 0.0,
        range_window_count=len(rng_prev6),
        vol19_sum=float(np.nansum(v_prev19)),
        vol19_count=len(v_prev19),
        tod_median=tod_median,
        sess_tp_vol_prev=sess_tp_vol_prev,
        sess_vol_prev=sess_vol_prev,
        session_bar_count=sbc,
        sess_vwap_minus3=sess_vwap_minus3,
        sess_ema20_minus3=sess_ema20_minus3,
        sess_close_minus3=sess_close_minus3,
        sess_close_0=sess_close_0,
        base_features=dict(features),
        last_forming_vol=float(v_np[-1]) if len(v_np) else 0.0,
    )


__all__ = [
    "BarFeatureStore",
    "ClosedBarState",
    "_build_closed_bar_state_hook",
    "clear_feature_store_cache",
    "ema_last",
    "ema_series",
    "ema_values",
    "get_feature_store",
    "rolling_mean_last",
    "sma_atr_last",
]
