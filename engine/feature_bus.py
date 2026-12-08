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

from datetime import datetime
import logging
from typing import Any, Optional

import pandas as pd
import numpy as np

from engine.alert_identity import canonical_alert_symbol
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("engine.feature_bus")

_MAX_FEATURE_CACHE = 1024
_FEATURE_CACHE: BoundedTTLCache[tuple[Any, ...], dict[str, Any]] = BoundedTTLCache(
    ttl_seconds=None,
    max_size=_MAX_FEATURE_CACHE,
    name="feature_bus",
)

# Representative free-float constituent weight priors (SSOT across feature_bus, market_internals, index_contagion)
INDEX_CONSTITUENT_WEIGHTS: dict[str, dict[str, float]] = {
    "NIFTY": {
        "HDFCBANK": 0.125,
        "RELIANCE": 0.088,
        "ICICIBANK": 0.085,
        "INFY": 0.058,
        "BHARTIARTL": 0.044,
        "LT": 0.042,
        "TCS": 0.039,
        "ITC": 0.038,
        "AXISBANK": 0.031,
        "SBIN": 0.031,
    },
    "BANKNIFTY": {
        "HDFCBANK": 0.285,
        "ICICIBANK": 0.240,
        "SBIN": 0.105,
        "AXISBANK": 0.095,
        "KOTAKBANK": 0.090,
        "INDUSINDBK": 0.045,
    },
    "MIDCPNIFTY": {
        "PERSISTENT": 0.078,
        "FEDERALBNK": 0.069,
        "DIXON": 0.064,
        "POLYCAB": 0.061,
        "COFORGE": 0.058,
        "AUBANK": 0.055,
        "HDFCAMC": 0.052,
        "ASHOKLEY": 0.049,
        "MAXHEALTH": 0.047,
        "CONCOR": 0.044,
    },
    "SENSEX": {
        "HDFCBANK": 0.148,
        "RELIANCE": 0.122,
        "ICICIBANK": 0.105,
        "INFY": 0.072,
        "TCS": 0.052,
        "LT": 0.049,
        "BHARTIARTL": 0.045,
        "SBIN": 0.039,
        "AXISBANK": 0.038,
        "KOTAKBANK": 0.032,
    },
    "FINNIFTY": {
        "HDFCBANK": 0.280,
        "ICICIBANK": 0.220,
        "BAJFINANCE": 0.095,
        "SBIN": 0.075,
        "AXISBANK": 0.070,
        "KOTAKBANK": 0.065,
    },
}


def clear_feature_bus_cache() -> None:
    """Clear shared feature cache (used in tests and memory trim hooks)."""
    _FEATURE_CACHE.clear()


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
                atr_array(h_arr, l_arr, c_arr, period=14, smoothing="sma", min_periods=1),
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
        scale_rv = np.sqrt(75.0 * 252.0) * 100.0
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
    last_close = float(close.iloc[-1])
    last_idx = str(df_intraday.index[-1])
    cache_key = (clean, tf_norm, len(df_intraday), last_idx, round(last_close, 4))

    if use_cache:
        cached = _FEATURE_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)

    high = norm["high"]
    low = norm["low"]
    vol = norm["volume"]

    ema_9 = float(close.ewm(span=9, adjust=False).mean().iloc[-1])
    ema_20_s = close.ewm(span=20, adjust=False).mean()
    ema_20 = float(ema_20_s.iloc[-1])
    ema_50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])

    # ATR(14) via analysis.technical SSOT
    from analysis.technical import atr_array

    atr_arr = atr_array(
        high.to_numpy(dtype=np.float64),
        low.to_numpy(dtype=np.float64),
        close.to_numpy(dtype=np.float64),
        period=14,
        smoothing="sma",
        min_periods=5,
    )
    atr_series = pd.Series(atr_arr, index=df_intraday.index, dtype=float)
    last_atr = atr_arr[-1] if len(atr_arr) else np.nan
    atr_14 = float(last_atr) if np.isfinite(last_atr) else max(0.01, last_close * 0.005)
    atr_14 = max(1e-6, atr_14)
    natr_pct = (atr_14 / max(last_close, 1e-6)) * 100.0

    # RSI(14) via analysis.technical SSOT
    from analysis.technical import rsi_array

    rsi_arr = rsi_array(close.to_numpy(dtype=np.float64), period=14, min_periods=5)
    rsi_14 = float(rsi_arr[-1]) if len(rsi_arr) and np.isfinite(rsi_arr[-1]) else 50.0

    # Session VWAP (today's session isolated; zero-volume indices route through front-month Future volume)
    vwap_source = "SPOT_VOLUME"
    if float(vol.sum()) <= 0:
        try:
            from engine.index_flow_proxy import resolve_index_flow_dataframe
            from engine.option_resolver import is_index_symbol

            if is_index_symbol(clean):
                aug_df, flow_prov, _ = resolve_index_flow_dataframe(
                    clean, df_intraday, timeframe="5m", allow_rest_futures=False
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

    vol_ma20 = float(vol.rolling(20, min_periods=5).mean().iloc[-1])
    vol_ratio = (float(vol.iloc[-1]) / vol_ma20) if vol_ma20 > 0 else 0.0

    # Time-of-Day Normalized RVOL (TOD-RVOL): compares latest bar against prior sessions'
    # same (hour, minute) volume baseline when multi-day intraday timestamps exist.
    tod_rvol = vol_ratio
    if hasattr(df_intraday.index, "time") and hasattr(df_intraday.index, "date") and len(vol) >= 2:
        try:
            cur_ts = df_intraday.index[-1]
            cur_date = cur_ts.date()
            cur_time = cur_ts.time()
            same_tod = vol[
                (df_intraday.index.time == cur_time) & (df_intraday.index.date < cur_date)
            ]
            same_tod_pos = same_tod[same_tod > 0]
            if len(same_tod_pos) >= 1:
                tod_base = float(same_tod_pos.median())
                if tod_base > 0:
                    tod_rvol = float(vol.iloc[-1]) / tod_base
        except Exception:
            tod_rvol = vol_ratio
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
        "rsi_14": round(float(rsi_14), 2),
        "atr_14": round(atr_14, 4),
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
            prior_bars = (
                df_norm[df_norm.index.date < last_sess_d]
                if has_multi_session
                else df_norm.iloc[0:0]
            )

            amt_df = today_bars if len(today_bars) >= 6 else df_norm
            amt = analyze_market_profile(amt_df, symbol=clean)
            poc_val, vah_val, val_val = _unpack_vp(compute_volume_profile(amt_df))

            poc_mig = "NONE"
            rule80_sig = None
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
                    vah=vah_val,
                    val=val_val,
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

    _FEATURE_CACHE.set(cache_key, dict(features))

    return features


def compute_constituent_lead_lag(
    index_symbol: str,
    quotes_map: Optional[dict[str, Any]] = None,
    *,
    as_of_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compute read-only constituent-weighted impulse & VWAP leadership for NIFTY / BANKNIFTY.

    Strictly an analytical predictor for Index Options/Futures; never generates cash-equity setups.
    Freezes constituent lead-lag during the CAS / post-cash-close derivative tail (e.g. 15:30-15:45 IST
    from Dec 7, 2026) so Closing Auction prices do not distort derivative momentum.
    """
    clean_idx = canonical_alert_symbol(index_symbol).upper()
    weights = INDEX_CONSTITUENT_WEIGHTS.get(clean_idx)
    if not weights:
        return {"index": clean_idx, "status": "UNSUPPORTED", "lead_bias": "NEUTRAL"}

    try:
        from config.constants import IST as _IST
        from market.rule_schedule import (
            cash_continuous_close,
            derivative_close,
            is_cas_derivative_dispersion_window,
            is_cas_window,
        )

        ref_dt = as_of_dt if as_of_dt is not None else datetime.now(_IST)
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=_IST)
        else:
            ref_dt = ref_dt.astimezone(_IST)
        cash_close_t = cash_continuous_close(ref_dt.date(), cas_eligible=True)
        deriv_close_t = derivative_close(ref_dt.date())
        if (
            is_cas_window(ref_dt)
            or is_cas_derivative_dispersion_window(ref_dt)
            or (cash_close_t <= ref_dt.time() <= deriv_close_t)
        ):
            return {
                "index": clean_idx,
                "status": "CAS_FROZEN",
                "cas_frozen": True,
                "lead_bias": "NEUTRAL",
                "constituents_reporting": 0,
                "reason": "Cash constituents frozen during CAS / post-cash-close derivative window",
            }
    except Exception as exc_cas:
        logger.debug("[FeatureBus] CAS constituent freeze check skipped: %s", exc_cas)

    q_source = quotes_map
    if q_source is None:
        try:
            from market.quotes import get_quote

            req = [f"NSE:{sym}" for sym in weights]
            q_source = get_quote(req, ws_only=True) or {}
        except Exception as exc_q:
            logger.debug("[FeatureBus] Constituent WS quote lookup unavailable: %s", exc_q)
            q_source = {}

    total_w = 0.0
    weighted_chg = 0.0
    bullish_vwap_w = 0.0
    bearish_vwap_w = 0.0
    recent_5m_w = 0.0
    recent_5m_ret_sum = 0.0
    reporting = 0

    mm = None
    try:
        from engine.market_matrix import get_market_matrix

        mm = get_market_matrix()
    except Exception as exc_mm:
        logger.debug("[FeatureBus] MarketMatrix unavailable for lead-lag: %s", exc_mm)

    for sym, w in weights.items():
        q = q_source.get(f"NSE:{sym}") or q_source.get(sym)
        if q is None:
            continue
        if isinstance(q, dict):
            ltp = float(q.get("last_price") or q.get("ltp") or 0.0)
            vwap = float(q.get("vwap") or 0.0)
            chg = float(q.get("change_pct") or 0.0)
        else:
            ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
            vwap = float(getattr(q, "vwap", 0.0) or 0.0)
            chg = float(getattr(q, "change_pct", 0.0) or 0.0)

        if ltp <= 0:
            continue
        reporting += 1
        total_w += w
        weighted_chg += w * chg
        if vwap > 0:
            if ltp > vwap:
                bullish_vwap_w += w
            elif ltp < vwap:
                bearish_vwap_w += w

        if mm is not None:
            try:
                mm_df = mm.get_candles_df(sym, timeframe="5m", limit=4)
                if mm_df is not None and len(mm_df) >= 2:
                    col_c = "close" if "close" in mm_df.columns else "Close"
                    col_o = "open" if "open" in mm_df.columns else "Open"
                    last_c = float(mm_df[col_c].iloc[-1])
                    base_o = float(mm_df[col_o].iloc[max(-len(mm_df), -3)])
                    # Guard against contaminating mock quote unit tests with mismatched live MarketMatrix
                    if base_o > 0 and last_c > 0 and abs(ltp - last_c) / max(1.0, ltp) < 0.025:
                        recent_5m_w += w
                        recent_5m_ret_sum += w * ((last_c - base_o) / base_o * 100.0)
            except Exception as exc_rc:
                logger.debug(
                    "[FeatureBus] Recent 5m constituent return skipped for %s: %s", sym, exc_rc
                )

    if reporting == 0 or total_w <= 0.0:
        return {
            "index": clean_idx,
            "status": "UNAVAILABLE",
            "lead_bias": "NEUTRAL",
            "constituents_reporting": 0,
        }

    norm_impulse = weighted_chg / total_w
    bull_pct = (bullish_vwap_w / total_w) * 100.0
    bear_pct = (bearish_vwap_w / total_w) * 100.0
    recent_imp = (recent_5m_ret_sum / recent_5m_w) if recent_5m_w > 0 else None

    if norm_impulse >= 0.25 and bull_pct >= 60.0:
        bias = "BULLISH_LEAD"
    elif norm_impulse <= -0.25 and bear_pct >= 60.0:
        if recent_imp is not None and recent_imp >= 0.08:
            bias = "NEUTRAL"
        else:
            bias = "BEARISH_LEAD"
    else:
        bias = "NEUTRAL"

    return {
        "index": clean_idx,
        "status": "AVAILABLE",
        "constituents_reporting": reporting,
        "coverage_weight_pct": round(total_w * 100.0, 1),
        "weighted_impulse_pct": round(norm_impulse, 3),
        "recent_5m_impulse_pct": round(recent_imp, 3) if recent_imp is not None else None,
        "bullish_vwap_weight_pct": round(bull_pct, 1),
        "bearish_vwap_weight_pct": round(bear_pct, 1),
        "lead_bias": bias,
    }


def evaluate_index_constituent_confluence(
    index_symbol: str,
    direction: str,
    quotes_map: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Evaluate whether index heavyweight constituents lead or oppose a directional thesis."""
    ll = compute_constituent_lead_lag(index_symbol, quotes_map=quotes_map)
    if ll.get("status") != "AVAILABLE":
        return {
            **ll,
            "aligned": False,
            "strongly_aligned": False,
            "opposed": False,
        }

    is_bull = str(direction or "BULLISH").upper() in ("BULLISH", "BUY", "LONG", "CE")
    lb = ll.get("lead_bias", "NEUTRAL")
    w_imp = float(ll.get("weighted_impulse_pct", 0.0) or 0.0)
    bull_w = float(ll.get("bullish_vwap_weight_pct", 0.0) or 0.0)
    bear_w = float(ll.get("bearish_vwap_weight_pct", 0.0) or 0.0)

    recent_imp = ll.get("recent_5m_impulse_pct")
    if is_bull:
        aligned = lb == "BULLISH_LEAD" or (w_imp >= 0.20 and bull_w >= 60.0)
        strongly_aligned = lb == "BULLISH_LEAD" and w_imp >= 0.35 and bull_w >= 65.0
        opposed = (
            lb == "BEARISH_LEAD"
            and w_imp <= -0.30
            and bear_w >= 65.0
            and not (recent_imp is not None and float(recent_imp) >= 0.08)
        )
    else:
        aligned = lb == "BEARISH_LEAD" or (w_imp <= -0.20 and bear_w >= 60.0)
        strongly_aligned = lb == "BEARISH_LEAD" and w_imp <= -0.35 and bear_w >= 65.0
        opposed = (
            lb == "BULLISH_LEAD"
            and w_imp >= 0.30
            and bull_w >= 65.0
            and not (recent_imp is not None and float(recent_imp) <= -0.08)
        )

    return {
        **ll,
        "aligned": aligned,
        "strongly_aligned": strongly_aligned,
        "opposed": opposed,
    }


def classify_setup_lifecycle(
    shared_features: Optional[dict[str, Any]],
    *,
    distance_atr: Optional[float] = None,
    extension_atr: Optional[float] = None,
    breakout_confirmed: bool = False,
    lead_aligned: bool = False,
    no_chase_atr: float = 0.35,
) -> str:
    """Universal 7-archetype staging classifier: STALK -> PRIMED -> IGNITED -> EXPIRED_STALK."""
    if extension_atr is not None and extension_atr > no_chase_atr:
        return "EXPIRED_STALK"

    feats = shared_features or {}
    coiling = bool(feats.get("kc_squeeze_on") or feats.get("nr7"))
    vol_ratio = float(feats.get("vol_ratio") or 0.0)

    if breakout_confirmed:
        return "IGNITED"
    if distance_atr is not None:
        d_abs = abs(float(distance_atr))
        if d_abs <= 0.35 and (coiling or lead_aligned or vol_ratio >= 1.15):
            return "PRIMED"
        if d_abs <= 0.80:
            return "STALK"
    hint = str(feats.get("pre_breakout_stage") or "").upper()
    if hint in ("STALK", "PRIMED", "IGNITED"):
        return hint
    return "STALK"
