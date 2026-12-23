"""
engine/feature_bus.py
─────────────────────
Single-Pass Shared Feature Bus & Index Constituent Lead-Lag Engine.

Computes technical, compression, volatility, and ATR-normalized extension features
once per (symbol, latest_bar) in RAM so multiple detectors evaluate from a shared
feature vector instead of redundantly recomputing EMAs, RSI, ATR, VWAP, and squeeze metrics.

Also computes read-only heavy-constituent impulse & VWAP breadth for NIFTY / BANKNIFTY
index option timing without emitting cash-equity trade setups (honoring AGENTS.md cash-context policy).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

import pandas as pd
import numpy as np

from engine.alert_identity import canonical_alert_symbol
from engine.constituent_lead_lag import (  # noqa: F401
    INDEX_CONSTITUENT_WEIGHTS,
    classify_setup_lifecycle,
    compute_constituent_lead_lag,
    evaluate_index_constituent_confluence,
)
from engine.feature_store import (
    _build_closed_bar_state_hook,
    clear_feature_store_cache,
    ema_values,
    get_feature_store,
    rolling_mean_last,
)
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("engine.feature_bus")

_MAX_FEATURE_CACHE = 512
_FEATURE_CACHE: BoundedTTLCache[tuple[Any, ...], dict[str, Any]] = BoundedTTLCache(
    ttl_seconds=45.0,
    max_size=_MAX_FEATURE_CACHE,
    name="feature_bus",
)


def clear_feature_bus_cache() -> None:
    """Clear shared feature cache (used in tests and memory trim hooks)."""
    _FEATURE_CACHE.clear()
    clear_feature_store_cache()


def _normalize_ohlcv_columns(df: pd.DataFrame) -> Optional[dict[str, pd.Series]]:
    cols = {str(c).lower(): c for c in df.columns}
    if not {"high", "low", "close"}.issubset(cols.keys()):
        return None
    out = {
        "high": df[cols["high"]].astype(float),
        "low": df[cols["low"]].astype(float),
        "close": df[cols["close"]].astype(float),
    }
    if "open" in cols:
        out["open"] = df[cols["open"]].astype(float)
    else:
        out["open"] = out["close"]
    if "volume" in cols:
        out["volume"] = df[cols["volume"]].astype(float)
    else:
        out["volume"] = pd.Series(0.0, index=df.index, dtype=float)
    return out


def compute_causal_bar_microstructure(
    df_bars: pd.DataFrame,
    *,
    atr_series: Optional[pd.Series] = None,
    bars_per_day: Optional[float] = None,
) -> dict[str, np.ndarray]:
    """
    Canonical causal bar-level microstructure & regime feature arrays (SSOT shared
    by live SharedFeatureBus and offline detector_tournament walk-forward training).
    """
    norm = _normalize_ohlcv_columns(df_bars)
    if norm is None or len(df_bars) == 0:
        empty = np.zeros(0, dtype=float)
        return {
            "htf_ema_diff_atr": empty,
            "er_12": empty,
            "adx_14": empty,
            "rv_20": empty,
            "ofi_bar": empty,
            "vpin_bar": empty,
            "atr_pct": empty,
        }
    from analysis.dmi_filter import compute_dmi_arrays
    from analysis.technical import atr_array, ema_array, rolling_std_array

    h_arr = norm["high"].to_numpy(dtype=np.float64, copy=False)
    l_arr = norm["low"].to_numpy(dtype=np.float64, copy=False)
    c_arr = norm["close"].to_numpy(dtype=np.float64, copy=False)
    n_bars = len(c_arr)

    if atr_series is None:
        atr_arr = np.maximum(
            1e-6,
            np.nan_to_num(
                atr_array(h_arr, l_arr, c_arr, period=14, smoothing="wilder", min_periods=1),
                nan=1e-6,
            ),
        )
    else:
        atr_arr = np.maximum(
            1e-6, np.nan_to_num(atr_series.to_numpy(dtype=np.float64, copy=False), nan=1e-6)
        )

    ema60 = ema_array(c_arr, 60, adjust=False)
    ema150 = ema_array(c_arr, 150, adjust=False)
    htf_diff = np.nan_to_num((ema60 - ema150) / atr_arr, nan=0.0)

    er12 = np.full(n_bars, 0.4, dtype=np.float64)
    if n_bars > 12:
        abs_diffs = np.zeros(n_bars, dtype=np.float64)
        abs_diffs[1:] = np.nan_to_num(np.abs(c_arr[1:] - c_arr[:-1]), nan=0.0)
        cs_diffs = np.empty(n_bars + 1, dtype=np.float64)
        cs_diffs[0] = 0.0
        np.cumsum(abs_diffs, out=cs_diffs[1:])
        denom = np.maximum(1e-6, cs_diffs[13:] - cs_diffs[1:-12])
        val_er = np.clip(np.abs(c_arr[12:] - c_arr[:-12]) / denom, 0.0, 1.0)
        er12[12:] = np.where(np.isfinite(val_er), val_er, 0.4)

    _, _, dmi_adx = compute_dmi_arrays(h_arr, l_arr, c_arr, period=14, min_bars=1, fill_na=True)
    adx14 = np.where(np.isfinite(dmi_adx), dmi_adx, 20.0)

    rv20 = np.full(n_bars, 15.0, dtype=np.float64)
    if n_bars > 5:
        _bpd = float(bars_per_day) if (bars_per_day and bars_per_day > 0) else 75.0
        if bars_per_day is None and isinstance(df_bars.index, pd.DatetimeIndex) and n_bars >= 2:
            try:
                _diffs = df_bars.index.to_series().diff().dt.total_seconds().dropna()
                _pos = _diffs[(_diffs >= 30.0) & (_diffs <= 7200.0)]
                if len(_pos) > 0:
                    _bar_min = float(_pos.median()) / 60.0
                    from datetime import date as _date

                    _sess_min = 390.0 if df_bars.index[-1].date() >= _date(2026, 12, 7) else 375.0
                    _bpd = max(1.0, _sess_min / _bar_min)
            except Exception as _e_bpd:
                logger.debug("[feature_bus] Dynamic bars_per_day fallback: %s", _e_bpd)
        scale_rv = np.sqrt(_bpd * 252.0) * 100.0
        prev_c = np.maximum(1e-6, c_arr[:-1])
        with np.errstate(divide="ignore", invalid="ignore"):
            lr = np.where(c_arr[1:] > 0.0, np.log(c_arr[1:] / prev_c), np.nan)
        if np.all(np.isfinite(lr)):
            for idx_i in range(5, min(20, n_bars)):
                rv20[idx_i] = float(np.std(lr[:idx_i], ddof=1) * scale_rv)
            if n_bars >= 21:
                std20 = rolling_std_array(lr, 20, ddof=1)
                rv20[20:] = np.where(np.isfinite(std20[19:]), std20[19:] * scale_rv, 15.0)
        else:
            lr_full = np.empty(n_bars, dtype=np.float64)
            lr_full[0] = np.nan
            lr_full[1:] = lr
            rv20 = (
                pd.Series(lr_full)
                .rolling(20, min_periods=5)
                .std()
                .mul(scale_rv)
                .fillna(15.0)
                .to_numpy(dtype=np.float64)
            )

    hl_rng = np.maximum(1e-6, h_arr - l_arr)
    clv = np.nan_to_num(np.clip((2.0 * c_arr - h_arr - l_arr) / hl_rng, -1.0, 1.0), nan=0.0)
    idx_rng = np.arange(n_bars)

    def _rolling_mean_min1(arr: np.ndarray, window: int) -> np.ndarray:
        cs = np.empty(n_bars + 1, dtype=np.float64)
        cs[0] = 0.0
        np.cumsum(arr, out=cs[1:])
        starts = np.maximum(0, idx_rng - window + 1)
        counts = np.minimum(idx_rng + 1, window)
        return (cs[idx_rng + 1] - cs[starts]) / counts

    ofi_bar = _rolling_mean_min1(clv, 3)
    vpin_bar = _rolling_mean_min1(np.abs(clv), 10)
    atr_pct = np.nan_to_num((atr_arr / np.maximum(1e-6, c_arr)) * 100.0, nan=0.2)

    return {
        "htf_ema_diff_atr": htf_diff,
        "er_12": er12,
        "adx_14": adx14,
        "rv_20": rv20,
        "ofi_bar": ofi_bar,
        "vpin_bar": vpin_bar,
        "atr_pct": atr_pct,
    }


def compute_shared_features(
    symbol: str,
    df_intraday: Optional[pd.DataFrame],
    *,
    use_cache: bool = True,
    timeframe: str = "5m",
) -> dict[str, Any]:
    """Compute vectorized technical + pre-breakout staging features once per symbol/bar."""
    clean = canonical_alert_symbol(symbol).upper()
    tf_raw = str(timeframe or "5m").strip().lower()
    tf_alias = {
        "minute": "1m",
        "1minute": "1m",
        "1m": "1m",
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
        "day": "day",
        "daily": "day",
        "1d": "day",
    }
    tf_norm = tf_alias.get(tf_raw, tf_raw or "5m")
    if df_intraday is None or len(df_intraday) < 15:
        return {"symbol": clean, "status": "INSUFFICIENT_DATA"}

    norm = _normalize_ohlcv_columns(df_intraday)
    if norm is None:
        return {"symbol": clean, "status": "INVALID_SCHEMA"}

    close = norm["close"]
    high = norm["high"]
    low = norm["low"]
    vol = norm["volume"]
    last_close = float(close.iloc[-1])
    last_high = float(high.iloc[-1])
    last_low = float(low.iloc[-1])
    last_vol = float(vol.iloc[-1])
    last_idx = str(df_intraday.index[-1])

    store = get_feature_store()
    prefix_key = store.build_prefix_key(clean, tf_norm, df_intraday, high, low, close, vol)
    exact_key = (
        prefix_key,
        round(last_close, 4),
        round(last_high, 4),
        round(last_low, 4),
        round(last_vol, 2),
    )

    if use_cache:
        cached = _FEATURE_CACHE.get(exact_key)
        if cached is not None:
            return dict(cached)
        inc = store.try_incremental_forming_update(
            prefix_key, last_close, last_high, last_low, last_vol, exact_key
        )
        if inc is not None:
            _FEATURE_CACHE.set(exact_key, dict(inc))
            return inc

    c_arr = close.to_numpy(dtype=np.float64)
    ema_9_arr = ema_values(c_arr, 9)
    ema_20_arr = ema_values(c_arr, 20)
    ema_50_arr = ema_values(c_arr, 50)
    ema_9 = float(ema_9_arr[-1])
    ema_20_s = pd.Series(ema_20_arr, index=df_intraday.index, dtype=float)
    ema_20 = float(ema_20_arr[-1])
    ema_50 = float(ema_50_arr[-1])

    # ATR(14) via analysis.technical SSOT
    from analysis.technical import atr_array

    atr_arr = atr_array(
        high.to_numpy(dtype=np.float64),
        low.to_numpy(dtype=np.float64),
        close.to_numpy(dtype=np.float64),
        period=14,
        smoothing="wilder",
        min_periods=5,
    )
    atr_series = pd.Series(atr_arr, index=df_intraday.index, dtype=float)
    last_atr = atr_arr[-1] if len(atr_arr) else np.nan
    atr_is_fallback = not bool(np.isfinite(last_atr))
    atr_14 = float(last_atr) if not atr_is_fallback else max(0.01, last_close * 0.005)
    atr_14 = max(1e-6, atr_14)
    natr_pct = (atr_14 / max(last_close, 1e-6)) * 100.0

    # RSI(14) via analysis.technical SSOT (None when insufficient/non-finite; never fake 50.0)
    from analysis.technical import rsi_array

    rsi_arr = rsi_array(close.to_numpy(dtype=np.float64), period=14, min_periods=5)
    rsi_14: Optional[float] = (
        float(rsi_arr[-1]) if len(rsi_arr) and np.isfinite(rsi_arr[-1]) else None
    )

    # Session VWAP (today's session isolated; zero-volume indices route through front-month Future volume)
    vwap_source = "SPOT_VOLUME"
    if float(vol.sum()) <= 0:
        try:
            from engine.index_flow_proxy import resolve_index_flow_dataframe
            from engine.option_resolver import is_index_symbol

            if is_index_symbol(clean):
                aug_df, flow_prov, _ = resolve_index_flow_dataframe(
                    clean, df_intraday, timeframe=tf_norm, allow_rest_futures=False
                )
                if aug_df is not None and "volume" in aug_df.columns:
                    fut_v = aug_df["volume"].astype(float).clip(lower=0.0)
                    if float(fut_v.sum()) > 0:
                        vol = fut_v
                        vwap_source = flow_prov or "FUTURES_VOLUME"
        except Exception as e_fb_fut:
            logger.debug(f"[feature_bus] Futures volume overlay skipped for {clean}: {e_fb_fut}")

    from market.ohlcv_utils import ensure_tz_naive_index

    idx_norm = (
        ensure_tz_naive_index(df_intraday, tz_convert="Asia/Kolkata").index
        if isinstance(df_intraday.index, pd.DatetimeIndex)
        else df_intraday.index
    )
    tp = (high + low + close) / 3.0
    if isinstance(idx_norm, pd.DatetimeIndex) and len(df_intraday) >= 1:
        last_sess_d = idx_norm[-1].date()
        sess_mask = idx_norm.date == last_sess_d
        sess_tp = tp[sess_mask]
        sess_vol = vol[sess_mask]
        sess_close = close[sess_mask]
        sess_ema20 = ema_20_s[sess_mask]
    else:
        last_sess_d = None
        sess_mask = None
        sess_tp = tp
        sess_vol = vol
        sess_close = close
        sess_ema20 = ema_20_s
    session_bar_count = int(len(sess_tp))

    sess_vol_sum = float(sess_vol.sum())
    if sess_vol_sum > 0:
        vwap: Optional[float] = float((sess_tp * sess_vol).sum() / sess_vol_sum)
        vwap_dist_atr = (last_close - vwap) / atr_14
    else:
        vwap = None
        vwap_dist_atr = 0.0
        vwap_source = "UNAVAILABLE"

    # Latest-session causal VWAP slope (3 bars, ATR-normalized; requires real session volume)
    vwap_slope_atr = 0.0
    if session_bar_count >= 4 and sess_vol_sum > 0:
        cum_sv = sess_vol.cumsum().replace(0.0, float("nan"))
        sess_vwap_s = ((sess_tp * sess_vol).cumsum() / cum_sv).ffill()
        if not pd.isna(sess_vwap_s.iloc[-1]) and not pd.isna(sess_vwap_s.iloc[-4]):
            vwap_slope_atr = (float(sess_vwap_s.iloc[-1]) - float(sess_vwap_s.iloc[-4])) / atr_14

    # Session-isolated 3-bar slopes (never cross yesterday's 15:25 close on opening 3 bars)
    if session_bar_count >= 4:
        ema20_slope_atr = (float(sess_ema20.iloc[-1]) - float(sess_ema20.iloc[-4])) / atr_14
        c_prev3 = float(sess_close.iloc[-4])
        move_3b_signed_atr = (last_close - c_prev3) / atr_14
        move_3b_atr = abs(move_3b_signed_atr)
        roc_3bar = ((last_close - c_prev3) / c_prev3) * 100.0 if c_prev3 > 0 else 0.0
    elif session_bar_count >= 2:
        ema20_slope_atr = (float(sess_ema20.iloc[-1]) - float(sess_ema20.iloc[0])) / atr_14
        c_anchor = float(sess_close.iloc[0])
        move_3b_signed_atr = (last_close - c_anchor) / atr_14
        move_3b_atr = abs(move_3b_signed_atr)
        roc_3bar = ((last_close - c_anchor) / c_anchor) * 100.0 if c_anchor > 0 else 0.0
    else:
        ema20_slope_atr = 0.0
        move_3b_signed_atr = 0.0
        move_3b_atr = 0.0
        roc_3bar = 0.0

    overnight_gap_atr = 0.0
    if last_sess_d is not None and isinstance(idx_norm, pd.DatetimeIndex):
        prior_mask = idx_norm.date < last_sess_d
        if bool(prior_mask.any()):
            prev_sess_close = float(close[prior_mask].iloc[-1])
            today_open = (
                float(norm["open"][sess_mask].iloc[0]) if sess_mask is not None else last_close
            )
            if prev_sess_close > 0:
                overnight_gap_atr = (today_open - prev_sess_close) / atr_14

    from analysis.technical import choppiness_index, normalized_roc, roc_acceleration

    atr_clean_s = atr_series.ffill().clip(lower=1e-6)
    norm_roc_val = float(normalized_roc(close, atr_clean_s, period=12).iloc[-1])
    roc_acc_val = float(roc_acceleration(close, period=12).iloc[-1])
    chop_s = choppiness_index(df_intraday, period=14)
    chop_val = (
        round(float(chop_s.iloc[-1]), 2)
        if chop_s is not None and len(chop_s) > 0 and not pd.isna(chop_s.iloc[-1])
        else None
    )

    # Bollinger-Keltner Squeeze & NR7 Compression
    bb_mid = close.rolling(20, min_periods=10).mean()
    bb_std = close.rolling(20, min_periods=10).std(ddof=0)
    bb_upper = bb_mid + 2.0 * bb_std
    bb_lower = bb_mid - 2.0 * bb_std
    kc_upper = ema_20_s + 1.5 * atr_series
    kc_lower = ema_20_s - 1.5 * atr_series
    squeeze_on = bool(
        not pd.isna(bb_upper.iloc[-1])
        and not pd.isna(kc_upper.iloc[-1])
        and float(bb_upper.iloc[-1]) < float(kc_upper.iloc[-1])
        and float(bb_lower.iloc[-1]) > float(kc_lower.iloc[-1])
    )
    bb_width_s = ((bb_upper - bb_lower) / bb_mid.clip(lower=1e-6)) * 100.0
    bb_width_pct = float(bb_width_s.iloc[-1]) if not pd.isna(bb_width_s.iloc[-1]) else 0.0
    bb_w_sess = bb_width_s[sess_mask] if sess_mask is not None else bb_width_s
    bb_width_slope_pct = (
        float(bb_w_sess.iloc[-1] - bb_w_sess.iloc[-4])
        if (
            len(bb_w_sess) >= 4
            and not pd.isna(bb_w_sess.iloc[-1])
            and not pd.isna(bb_w_sess.iloc[-4])
        )
        else 0.0
    )

    bar_range = (high - low).abs()
    nr7 = bool(
        len(bar_range) >= 7 and float(bar_range.iloc[-1]) <= float(bar_range.iloc[-7:].min()) + 1e-9
    )

    vol_ma20 = rolling_mean_last(vol.to_numpy(dtype=np.float64), window=20, min_periods=5)
    vol_ratio = (float(vol.iloc[-1]) / vol_ma20) if vol_ma20 > 0 else 0.0

    # Time-of-Day Normalized RVOL (TOD-RVOL): compares latest bar against prior sessions'
    # same (hour, minute) volume baseline when multi-day intraday timestamps exist.
    tod_rvol = vol_ratio
    tod_median_val: Optional[float] = None
    if isinstance(idx_norm, pd.DatetimeIndex) and len(vol) >= 2:
        try:
            cur_ts = idx_norm[-1]
            cur_date = cur_ts.date()
            cur_time = cur_ts.time()
            same_tod = vol[(idx_norm.time == cur_time) & (idx_norm.date < cur_date)]
            same_tod_pos = same_tod[same_tod > 0]
            if len(same_tod_pos) >= 1:
                tod_base = float(same_tod_pos.median())
                if tod_base > 0:
                    tod_median_val = tod_base
                    tod_rvol = float(vol.iloc[-1]) / tod_base
        except Exception:
            tod_rvol = vol_ratio
            tod_median_val = None
    eff_vol_ratio = max(vol_ratio, tod_rvol)

    # Universal STALK -> PRIMED -> IGNITED -> EXTENDED timing hint
    ema_dist_atr = abs(last_close - ema_20) / atr_14
    if ema_dist_atr > 1.75:
        pre_breakout_stage = "EXTENDED"
    elif (squeeze_on or nr7) and ema_dist_atr <= 0.60 and eff_vol_ratio < 1.3:
        pre_breakout_stage = "STALK"
    elif (squeeze_on or nr7 or ema_dist_atr <= 0.45) and eff_vol_ratio >= 1.15:
        pre_breakout_stage = "PRIMED"
    elif eff_vol_ratio >= 1.50 and ema_dist_atr <= 1.35:
        pre_breakout_stage = "IGNITED"
    else:
        pre_breakout_stage = "STALK" if ema_dist_atr <= 0.80 else "NEUTRAL"

    micro_arrs = compute_causal_bar_microstructure(df_intraday, atr_series=atr_series)
    adx_14 = round(float(micro_arrs["adx_14"][-1]), 2) if len(micro_arrs["adx_14"]) else 20.0
    er_12 = round(float(micro_arrs["er_12"][-1]), 4) if len(micro_arrs["er_12"]) else 0.4
    htf_ema_diff_atr = (
        round(float(micro_arrs["htf_ema_diff_atr"][-1]), 4)
        if len(micro_arrs["htf_ema_diff_atr"])
        else 0.0
    )
    rv_20 = round(float(micro_arrs["rv_20"][-1]), 2) if len(micro_arrs["rv_20"]) else 15.0
    ofi_bar = round(float(micro_arrs["ofi_bar"][-1]), 4) if len(micro_arrs["ofi_bar"]) else 0.0
    vpin_bar = round(float(micro_arrs["vpin_bar"][-1]), 4) if len(micro_arrs["vpin_bar"]) else 0.0

    features: dict[str, Any] = {
        "symbol": clean,
        "status": "AVAILABLE",
        "last_close": round(last_close, 4),
        "ema_9": round(ema_9, 4),
        "ema_20": round(ema_20, 4),
        "ema_50": round(ema_50, 4),
        "rsi_14": round(float(rsi_14), 2) if rsi_14 is not None else None,
        "atr_14": round(atr_14, 4),
        "atr_is_fallback": atr_is_fallback,
        "atr_timeframe": tf_norm,
        "natr_pct": round(natr_pct, 4),
        "adx_14": adx_14,
        "er_12": er_12,
        "htf_ema_diff_atr": htf_ema_diff_atr,
        "rv_20": rv_20,
        "ofi_bar": ofi_bar,
        "vpin_bar": vpin_bar,
        "vwap": round(vwap, 4) if vwap is not None else None,
        "vwap_source": vwap_source,
        "vwap_dist_atr": round(vwap_dist_atr, 3),
        "vwap_slope_atr": round(vwap_slope_atr, 3),
        "ema20_slope_atr": round(ema20_slope_atr, 3),
        "move_3b_atr": round(move_3b_atr, 3),
        "move_3b_signed_atr": round(move_3b_signed_atr, 3),
        "roc_3bar": round(roc_3bar, 4),
        "overnight_gap_atr": round(overnight_gap_atr, 3),
        "normalized_roc": round(norm_roc_val, 3),
        "roc_acceleration": round(roc_acc_val, 3),
        "chop_14": chop_val,
        "bb_width_pct": round(bb_width_pct, 4),
        "bb_width_slope_pct": round(bb_width_slope_pct, 4),
        "kc_squeeze_on": squeeze_on,
        "nr7": nr7,
        "vol_ratio": round(vol_ratio, 3),
        "tod_rvol": round(tod_rvol, 3),
        "ema20_dist_atr": round(ema_dist_atr, 3),
        "session_bar_count": session_bar_count,
        "pre_breakout_stage": pre_breakout_stage,
        "amt_day_type": None,
        "amt_poc": 0.0,
        "amt_vah": 0.0,
        "amt_val": 0.0,
        "amt_poc_migration": "NONE",
        "amt_poor_high": False,
        "amt_poor_low": False,
        "amt_80pct_rule": None,
        "amt_opening_type": None,
    }
    _atr_tf_field = {
        "1m": "atr_1m",
        "3m": "atr_3m",
        "5m": "atr_5m",
        "15m": "atr_15m",
        "30m": "atr_30m",
        "60m": "atr_60m",
        "day": "atr_daily",
    }.get(tf_norm)
    if _atr_tf_field:
        features[_atr_tf_field] = round(atr_14, 4)
    try:
        if df_intraday is not None and len(df_intraday) >= 12 and float(vol.sum()) > 0:
            from analysis.auction_market_profile import (
                analyze_market_profile,
                classify_opening_auction_type,
                evaluate_dalton_80_percent_rule,
            )
            from analysis.volume_profile import compute_volume_profile

            def _unpack_vp(vp_res: Any) -> tuple[float, float, float]:
                if isinstance(vp_res, (tuple, list)) and len(vp_res) >= 3:
                    return (
                        float(vp_res[0] or 0.0),
                        float(vp_res[1] or 0.0),
                        float(vp_res[2] or 0.0),
                    )
                if isinstance(vp_res, dict):
                    return (
                        float(vp_res.get("poc_price") or vp_res.get("poc") or 0.0),
                        float(vp_res.get("vah_price") or vp_res.get("vah") or 0.0),
                        float(vp_res.get("val_price") or vp_res.get("val") or 0.0),
                    )
                return (
                    float(getattr(vp_res, "poc_price", 0.0) or getattr(vp_res, "poc", 0.0) or 0.0),
                    float(getattr(vp_res, "vah_price", 0.0) or getattr(vp_res, "vah", 0.0) or 0.0),
                    float(getattr(vp_res, "val_price", 0.0) or getattr(vp_res, "val", 0.0) or 0.0),
                )

            df_norm = ensure_tz_naive_index(
                pd.DataFrame(norm, index=df_intraday.index), tz_convert="Asia/Kolkata"
            )

            has_multi_session = (
                last_sess_d is not None
                and isinstance(df_norm.index, pd.DatetimeIndex)
                and bool((df_norm.index.date < last_sess_d).any())
            )
            today_bars = (
                df_norm[df_norm.index.date == last_sess_d]
                if (last_sess_d is not None and isinstance(df_norm.index, pd.DatetimeIndex))
                else df_norm
            )
            prior_dates = (
                sorted({d for d in df_norm.index.date if d < last_sess_d})
                if (has_multi_session and last_sess_d is not None)
                else []
            )
            prev_sess_d = prior_dates[-1] if prior_dates else None
            prior_bars = (
                df_norm[df_norm.index.date == prev_sess_d]
                if prev_sess_d is not None
                else df_norm.iloc[0:0]
            )

            amt_df = today_bars if len(today_bars) >= 6 else df_norm
            amt = analyze_market_profile(amt_df, symbol=clean)
            poc_val, vah_val, val_val = _unpack_vp(compute_volume_profile(amt_df))

            poc_mig = "NONE"
            rule80_sig = None
            prior_poc = prior_vah = prior_val = 0.0
            if has_multi_session and len(prior_bars) >= 6 and len(today_bars) >= 1:
                prior_poc, prior_vah, prior_val = _unpack_vp(compute_volume_profile(prior_bars))
                if prior_poc > 0 and poc_val > 0:
                    if poc_val > prior_poc * 1.001:
                        poc_mig = "UP"
                    elif poc_val < prior_poc * 0.999:
                        poc_mig = "DOWN"
                if prior_vah > prior_val > 0:
                    r80 = evaluate_dalton_80_percent_rule(
                        today_bars, prior_vah, prior_val, prior_poc
                    )
                    if isinstance(r80, dict):
                        rule80_sig = r80.get("setup_type") or r80.get("direction")
            elif not has_multi_session and len(df_norm) >= 24:
                mid = len(df_norm) // 2
                prior_poc, prior_vah, prior_val = _unpack_vp(
                    compute_volume_profile(df_norm.iloc[:mid])
                )
                if prior_poc > 0 and poc_val > 0:
                    if poc_val > prior_poc * 1.001:
                        poc_mig = "UP"
                    elif poc_val < prior_poc * 0.999:
                        poc_mig = "DOWN"
                if prior_vah > prior_val > 0:
                    r80 = evaluate_dalton_80_percent_rule(
                        df_norm.iloc[mid:], prior_vah, prior_val, prior_poc
                    )
                    if isinstance(r80, dict):
                        rule80_sig = r80.get("setup_type") or r80.get("direction")

            open_info = None
            if has_multi_session and len(today_bars) > 0 and len(prior_bars) > 0:
                open_info = classify_opening_auction_type(
                    today_bars.iloc[: min(6, len(today_bars))],
                    pdh=float(prior_bars["high"].max()),
                    pdl=float(prior_bars["low"].min()),
                    pdc=float(prior_bars["close"].iloc[-1]),
                    vah=prior_vah if prior_vah > 0 else None,
                    val=prior_val if prior_val > 0 else None,
                )

            features["amt_day_type"] = getattr(amt, "day_type", None)
            features["amt_poc"] = round(poc_val, 2)
            features["amt_vah"] = round(vah_val, 2)
            features["amt_val"] = round(val_val, 2)
            features["amt_poc_migration"] = poc_mig
            features["amt_poor_high"] = bool(getattr(amt, "has_poor_high", False))
            features["amt_poor_low"] = bool(getattr(amt, "has_poor_low", False))
            features["amt_80pct_rule"] = rule80_sig
            features["amt_opening_type"] = (
                open_info.get("opening_type") if isinstance(open_info, dict) else None
            )
    except Exception as _e_amt:
        logger.debug(f"[feature_bus] AMT wiring skipped for {clean}: {_e_amt}")

    closed_state = _build_closed_bar_state_hook(
        prefix_key=prefix_key,
        clean_symbol=clean,
        tf_norm=tf_norm,
        last_bar_idx=last_idx,
        last_sess_d=last_sess_d,
        vwap_source=vwap_source,
        high=high,
        low=low,
        close=close,
        vol=vol,
        ema_9_s=ema_9_arr,
        ema_20_s=ema_20_s,
        ema_50_s=ema_50_arr,
        sess_mask=sess_mask,
        sess_tp=sess_tp,
        sess_vol=sess_vol,
        sess_close=sess_close,
        sess_ema20=sess_ema20,
        tod_median=tod_median_val,
        features=features,
    )
    store.store(exact_key=exact_key, closed_state=closed_state, features=features)
    _FEATURE_CACHE.set(exact_key, dict(features))

    return features
