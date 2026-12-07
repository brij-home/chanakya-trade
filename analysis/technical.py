"""
analysis/technical.py
─────────────────────
Technical indicators computed on OHLCV pandas DataFrames.
Pure numpy/pandas — no external TA library dependency.

All functions accept a DataFrame with columns:
    open, high, low, close, volume  (index = datetime)

Main entry point: analyse(symbol) → TechnicalSnapshot
"""

from __future__ import annotations
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Optional

logger = logging.getLogger("analysis.technical")

import numpy as np
import pandas as pd
from scipy.signal import lfilter

from market.history import get_ohlcv


# ── Result dataclass ─────────────────────────────────────────


@dataclass
class Signal:
    name: str
    value: float | str
    verdict: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    detail: str = ""


@dataclass
class TechnicalSnapshot:
    symbol: str
    ltp: float

    # Indicators
    rsi: Optional[float] = None
    macd: Optional[float] = None
    macd_sig: Optional[float] = None
    macd_hist: Optional[float] = None
    macd_signal: str = "NEUTRAL"  # BULLISH | BEARISH | NEUTRAL
    macd_detail: str = ""  # e.g. "Bullish crossover", "Above signal line"
    ema20: Optional[float] = None
    ema50: Optional[float] = None
    sma200: Optional[float] = None
    bb_upper: Optional[float] = None
    bb_lower: Optional[float] = None
    bb_mid: Optional[float] = None
    atr: Optional[float] = None
    volume_ratio: Optional[float] = None  # today's vol / 20-day avg vol
    roc: Optional[float] = None  # Rate of Change (12-period %)
    chop_index: Optional[float] = None  # Choppiness Index (0-100)

    # Timeframe & Provenance
    timeframe: str = "1D (Daily)"
    as_of: str = ""
    data_source: str = "NSE Historical EOD"
    is_valid: bool = True
    anomaly_notes: list[str] = field(default_factory=list)

    # Support / Resistance
    support: float = 0.0
    resistance: float = 0.0
    pivot: float = 0.0

    # Signals list
    signals: list[Signal] = field(default_factory=list)

    # Overall verdict
    verdict: str = "NEUTRAL"  # BULLISH | BEARISH | NEUTRAL
    score: int = 0  # -100 to +100
    summary: str = ""

    # OBV & Triple-Filtered DMI Indicators (Swingscape Advancements)
    obv: Optional[float] = None
    obv_ema: Optional[float] = None
    obv_regime: str = "NEUTRAL"  # ACCUMULATION | DISTRIBUTION | NEUTRAL
    obv_divergence: str = "NEUTRAL"  # BULLISH_DIVERGENCE | BEARISH_DIVERGENCE | BULLISH_CONVERGENCE | BEARISH_CONVERGENCE | NEUTRAL
    dmi_plus: Optional[float] = None
    dmi_minus: Optional[float] = None
    adx: Optional[float] = None
    adx_slope: Optional[float] = None
    dmi_triple_verdict: str = (
        "NEUTRAL"  # TRIPLE_BULLISH_CONFIRMED | TRIPLE_BEARISH_CONFIRMED | WEAK_OR_CHOPPY | NEUTRAL
    )
    roc_normalized: Optional[float] = None  # Volatility-normalized ROC (z-score)
    roc_acceleration: Optional[float] = None  # 2nd derivative of momentum (delta ROC)


# ── Core indicators ──────────────────────────────────────────


def rsi_array(
    close: np.ndarray,
    period: int = 14,
    *,
    adjust: bool = True,
    min_periods: Optional[int] = None,
) -> np.ndarray:
    """Fast NumPy Wilder RSI matching pandas ewm(alpha=1/period) semantics."""
    if period <= 0:
        raise ValueError("period must be positive")
    arr = np.asarray(close, dtype=np.float64)
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    if n <= 1:
        return out

    mp = period if min_periods is None else max(1, int(min_periods))
    delta = np.diff(arr)
    if not np.all(np.isfinite(delta)):
        s = pd.Series(arr)
        d = s.diff()
        gain = d.clip(lower=0.0)
        loss = (-d).clip(lower=0.0)
        avg_gain = gain.ewm(alpha=1.0 / period, adjust=adjust, min_periods=mp).mean().to_numpy()
        avg_loss = loss.ewm(alpha=1.0 / period, adjust=adjust, min_periods=mp).mean().to_numpy()
    else:
        gain = np.maximum(delta, 0.0)
        loss = np.maximum(-delta, 0.0)
        avg_gain = np.full(n, np.nan, dtype=np.float64)
        avg_loss = np.full(n, np.nan, dtype=np.float64)
        avg_gain[1:] = wilder_ewm_array(gain, period, adjust=adjust, min_periods=mp)
        avg_loss[1:] = wilder_ewm_array(loss, period, adjust=adjust, min_periods=mp)

    valid = np.isfinite(avg_gain) & np.isfinite(avg_loss)
    with np.errstate(divide="ignore", invalid="ignore"):
        denom = np.where(avg_loss == 0.0, np.nan, avg_loss)
        rs = avg_gain / denom
        vals = 100.0 - (100.0 / (1.0 + rs))
    zero_loss = valid & (avg_loss == 0.0) & (avg_gain > 0.0)
    zero_gain = valid & (avg_gain == 0.0) & (avg_loss > 0.0)
    flat = valid & (avg_gain == 0.0) & (avg_loss == 0.0)
    vals = np.where(zero_loss, 100.0, vals)
    vals = np.where(zero_gain, 0.0, vals)
    vals = np.where(flat, 50.0, vals)
    return np.where(valid, vals, np.nan)


def compute_rsi_value(
    df: Optional[pd.DataFrame],
    period: int = 14,
    *,
    min_bars: Optional[int] = None,
    min_periods: Optional[int] = None,
    adjust: bool = True,
    round_digits: Optional[int] = 2,
    default: Optional[float] = None,
) -> Optional[float]:
    """Canonical SSOT scalar Wilder RSI helper for detectors and gating."""
    req_bars = (period + 1) if min_bars is None else min_bars
    if df is None or len(df) < req_bars:
        return default
    try:
        cols = df.columns
        c_col = "close" if "close" in cols else ("Close" if "Close" in cols else None)
        if c_col is None:
            lower_map = {str(c).lower(): c for c in cols}
            c_col = lower_map.get("close")
        if c_col is None:
            return default
        arr = np.asarray(df[c_col].to_numpy(), dtype=np.float64)
        rsi_arr = rsi_array(arr, period=period, adjust=adjust, min_periods=min_periods)
        finite = rsi_arr[np.isfinite(rsi_arr)]
        if len(finite) == 0:
            return default
        val = float(finite[-1])
        if not np.isfinite(val) or val < 0.0 or val > 100.0:
            return default
        return round(val, round_digits) if round_digits is not None else val
    except Exception as exc:
        logger.debug("[analysis.technical] RSI computation failed: %s", exc)
        return default


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    arr = rsi_array(np.asarray(close.to_numpy(), dtype=np.float64), period=period)
    return pd.Series(arr, index=close.index, dtype=np.float64)


def stoch_rsi(
    close: pd.Series,
    rsi_period: int = 14,
    stoch_period: int = 14,
    k_smooth: int = 3,
    d_smooth: int = 3,
) -> tuple[pd.Series, pd.Series]:
    """Causal Stochastic RSI returning (%K, %D) bounded in [0.0, 100.0]."""
    rsi_s = rsi(close.astype(float), period=rsi_period)
    rsi_min = rsi_s.rolling(window=stoch_period, min_periods=stoch_period).min()
    rsi_max = rsi_s.rolling(window=stoch_period, min_periods=stoch_period).max()
    span = rsi_max - rsi_min
    raw = 100.0 * (rsi_s - rsi_min) / span.replace(0.0, np.nan)
    flat_mask = rsi_min.notna() & ((span <= 0.0) | span.isna())
    raw = raw.where(~flat_mask, 50.0)
    k_pct = raw.rolling(window=k_smooth, min_periods=1).mean().clip(0.0, 100.0)
    d_pct = k_pct.rolling(window=d_smooth, min_periods=1).mean().clip(0.0, 100.0)
    return k_pct, d_pct


def ema(series: pd.Series, period: int) -> pd.Series:
    arr = ema_array(np.asarray(series.to_numpy(), dtype=np.float64), period)
    return pd.Series(arr, index=series.index, dtype=np.float64)


def sma(series: pd.Series, period: int) -> pd.Series:
    arr = rolling_mean_array(np.asarray(series.to_numpy(), dtype=np.float64), period)
    return pd.Series(arr, index=series.index, dtype=np.float64)


def macd(
    close: pd.Series,
    fast: int = 12,
    slow: int = 26,
    signal_span: int = 9,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Returns (macd_line, signal_line, histogram)."""
    ema_fast = ema(close, fast)
    ema_slow = ema(close, slow)
    macd_line = ema_fast - ema_slow
    signal_line = ema(macd_line, signal_span)
    histogram = macd_line - signal_line
    return macd_line, signal_line, histogram


def bollinger_bands(
    close: pd.Series,
    period: int = 20,
    std_k: float = 2.0,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Returns (upper, mid, lower)."""
    arr = np.asarray(close.to_numpy(), dtype=np.float64)
    mid_arr = rolling_mean_array(arr, period)
    std_arr = rolling_std_array(arr, period, ddof=1)
    return (
        pd.Series(mid_arr + std_k * std_arr, index=close.index, dtype=np.float64),
        pd.Series(mid_arr, index=close.index, dtype=np.float64),
        pd.Series(mid_arr - std_k * std_arr, index=close.index, dtype=np.float64),
    )


def extract_hlc_arrays(
    df: pd.DataFrame,
    *,
    allow_positional: bool = False,
    fallback_to_close: bool = False,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extract float64 (high, low, close) NumPy arrays from an OHLCV DataFrame."""
    cols = df.columns
    c_col = "close" if "close" in cols else ("Close" if "Close" in cols else None)
    h_col = "high" if "high" in cols else ("High" if "High" in cols else None)
    l_col = "low" if "low" in cols else ("Low" if "Low" in cols else None)

    if c_col is None or h_col is None or l_col is None:
        lower_map = {str(c).lower(): c for c in cols}
        c_col = c_col or lower_map.get("close")
        h_col = h_col or lower_map.get("high")
        l_col = l_col or lower_map.get("low")

    if c_col is None:
        if allow_positional and df.shape[1] >= 4:
            c_col = cols[3]
        else:
            raise KeyError("Missing 'close' column")
    if h_col is None:
        if fallback_to_close:
            h_col = c_col
        elif allow_positional and df.shape[1] >= 2:
            h_col = cols[1]
        else:
            raise KeyError("Missing 'high' column")
    if l_col is None:
        if fallback_to_close:
            l_col = c_col
        elif allow_positional and df.shape[1] >= 3:
            l_col = cols[2]
        else:
            raise KeyError("Missing 'low' column")

    return (
        np.asarray(df[h_col].to_numpy(), dtype=np.float64),
        np.asarray(df[l_col].to_numpy(), dtype=np.float64),
        np.asarray(df[c_col].to_numpy(), dtype=np.float64),
    )


def true_range_array(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    """Vectorized True Range without pandas DataFrame concatenation overhead."""
    n = len(close)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    tr = np.empty(n, dtype=np.float64)
    tr[0] = high[0] - low[0]
    if n > 1:
        prev_c = close[:-1]
        tr[1:] = np.fmax(
            high[1:] - low[1:],
            np.fmax(np.abs(high[1:] - prev_c), np.abs(low[1:] - prev_c)),
        )
    return tr


def wilder_ewm_array(
    values: np.ndarray,
    period: int,
    *,
    adjust: bool = False,
    min_periods: int = 1,
) -> np.ndarray:
    """C-speed Wilder exponential moving average (alpha = 1/period) via scipy.signal.lfilter."""
    if period <= 0:
        raise ValueError("period must be positive")
    arr = np.asarray(values, dtype=np.float64)
    n = len(arr)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    mp = max(1, int(min_periods))
    if not np.all(np.isfinite(arr)):
        out = (
            pd.Series(arr).ewm(alpha=1.0 / period, adjust=adjust, min_periods=mp).mean().to_numpy()
        )
        return np.asarray(out, dtype=np.float64)
    if period == 1:
        out = arr.copy()
        if mp > 1:
            out[: min(n, mp - 1)] = np.nan
        return out

    alpha = 1.0 / float(period)
    one_minus_a = 1.0 - alpha
    if adjust:
        num = lfilter([1.0], [1.0, -one_minus_a], arr)
        den = (1.0 - np.power(one_minus_a, np.arange(1, n + 1, dtype=np.float64))) / alpha
        out = num / den
    else:
        out, _ = lfilter([alpha], [1.0, -one_minus_a], arr, zi=[arr[0] * one_minus_a])
    if mp > 1:
        out[: min(n, mp - 1)] = np.nan
    return out


def rolling_mean_array(
    values: np.ndarray,
    window: int,
    *,
    min_periods: Optional[int] = None,
) -> np.ndarray:
    """O(N) sliding window mean using cumulative sums (falls back to pandas on NaNs)."""
    if window <= 0:
        raise ValueError("window must be positive")
    arr = np.asarray(values, dtype=np.float64)
    n = len(arr)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    mp = window if min_periods is None else max(1, int(min_periods))
    if not np.all(np.isfinite(arr)):
        return np.asarray(
            pd.Series(arr).rolling(window=window, min_periods=mp).mean().to_numpy(),
            dtype=np.float64,
        )

    out = np.full(n, np.nan, dtype=np.float64)
    if n < mp:
        return out
    cs = np.empty(n + 1, dtype=np.float64)
    cs[0] = 0.0
    np.cumsum(arr, out=cs[1:])
    prefix_end = min(n, window - 1)
    if mp - 1 < prefix_end:
        idx = np.arange(mp - 1, prefix_end)
        out[idx] = cs[idx + 1] / (idx + 1)
    if n >= window:
        out[window - 1 :] = (cs[window:] - cs[:-window]) / float(window)
    return out


def atr_array(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    period: int = 14,
    *,
    smoothing: str = "wilder",
    min_periods: Optional[int] = None,
) -> np.ndarray:
    """Compute ATR array using either Wilder EWM ('wilder') or rolling SMA ('sma')."""
    tr = true_range_array(high, low, close)
    if smoothing == "wilder":
        return wilder_ewm_array(tr, period, adjust=False, min_periods=min_periods or 1)
    if smoothing == "sma":
        return rolling_mean_array(tr, period, min_periods=min_periods)
    raise ValueError(f"Unsupported ATR smoothing mode: {smoothing!r}")


def compute_atr_value(
    df: Optional[pd.DataFrame],
    period: int = 14,
    *,
    smoothing: str = "sma",
    min_bars: Optional[int] = None,
    min_periods: Optional[int] = None,
    allow_single_bar: bool = False,
    allow_positional: bool = False,
    fallback_to_close: bool = False,
    round_digits: Optional[int] = None,
    default: Optional[float] = 0.0,
) -> Optional[float]:
    """Canonical SSOT scalar ATR helper for detectors, context, and risk sizing."""
    req_bars = period if min_bars is None else min_bars
    if df is None or len(df) < req_bars:
        return default
    try:
        high, low, close = extract_hlc_arrays(
            df,
            allow_positional=allow_positional,
            fallback_to_close=fallback_to_close,
        )
        n = len(close)
        if n == 0:
            return default
        if allow_single_bar and n == 1:
            val = float(high[0] - low[0])
        else:
            eff_period = min(period, n) if min_bars is not None and min_bars < period else period
            arr = atr_array(
                high,
                low,
                close,
                period=eff_period,
                smoothing=smoothing,
                min_periods=min_periods,
            )
            finite = arr[np.isfinite(arr)]
            if len(finite) == 0:
                return default
            val = float(finite[-1])
        if not np.isfinite(val) or val <= 0:
            return default
        return round(val, round_digits) if round_digits is not None else val
    except Exception as exc:
        logger.debug("[analysis.technical] ATR computation failed: %s", exc)
        return default


def atr(df: pd.DataFrame, period: int = 14, *, smoothing: str = "wilder") -> pd.Series:
    h, l, c = extract_hlc_arrays(df, allow_positional=True)
    arr = atr_array(h, l, c, period=period, smoothing=smoothing)
    return pd.Series(arr, index=df.index, dtype=np.float64)


def pivot_points(df: pd.DataFrame) -> dict[str, float]:
    """
    Classic floor pivot points from the last completed candle.
    Returns: pivot, r1, r2, r3, s1, s2, s3
    """
    prev = df.iloc[-2] if len(df) >= 2 else df.iloc[-1]
    h, l, c = prev["high"], prev["low"], prev["close"]
    pivot = (h + l + c) / 3
    return {
        "pivot": round(pivot, 2),
        "r1": round(2 * pivot - l, 2),
        "r2": round(pivot + (h - l), 2),
        "r3": round(h + 2 * (pivot - l), 2),
        "s1": round(2 * pivot - h, 2),
        "s2": round(pivot - (h - l), 2),
        "s3": round(l - 2 * (h - pivot), 2),
    }


def roc(series: pd.Series, period: int = 12) -> pd.Series:
    """
    Rate of Change (ROC): Percentage price change over N periods.
    Formula: ((Price_t - Price_{t-n}) / Price_{t-n}) * 100
    """
    shifted = series.shift(period)
    return ((series - shifted) / shifted.replace(0, np.nan)) * 100.0


def normalized_roc(series: pd.Series, atr_series: pd.Series, period: int = 12) -> pd.Series:
    """
    Volatility-normalized Rate of Change.
    Measures price velocity relative to expected price volatility:
    Formula: ROC / ((ATR / Close) * 100 * sqrt(period / 12))
    Values > +1.8 = Exceptional bullish velocity; < -1.8 = Exceptional bearish velocity.
    """
    raw_roc = roc(series, period=period)
    atr_pct = (atr_series / series.replace(0, np.nan)) * 100.0
    scale = (atr_pct * np.sqrt(period / 12.0)).replace(0, np.nan)
    return (raw_roc / scale).fillna(0.0)


def roc_acceleration(series: pd.Series, period: int = 12) -> pd.Series:
    """
    2nd derivative of price momentum: rate of change of ROC (delta ROC).
    Detects momentum exhaustion and explosive gamma expansion before price peaks.
    """
    roc_s = roc(series, period=period)
    return roc_s.diff().fillna(0.0)


def ema_array(values: np.ndarray, span: int, *, adjust: bool = False) -> np.ndarray:
    """Fast NumPy EMA (alpha = 2 / (span + 1)) via scipy.signal.lfilter."""
    if span <= 0:
        raise ValueError("span must be positive")
    arr = np.asarray(values, dtype=np.float64)
    n = len(arr)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        return np.asarray(
            pd.Series(arr).ewm(span=span, adjust=adjust).mean().to_numpy(), dtype=np.float64
        )
    if span == 1:
        return arr.copy()
    alpha = 2.0 / float(span + 1)
    one_minus_a = 1.0 - alpha
    if adjust:
        num = lfilter([1.0], [1.0, -one_minus_a], arr)
        den = (1.0 - np.power(one_minus_a, np.arange(1, n + 1, dtype=np.float64))) / alpha
        return num / den
    out, _ = lfilter([alpha], [1.0, -one_minus_a], arr, zi=[arr[0] * one_minus_a])
    return out


def rolling_std_array(values: np.ndarray, window: int, *, ddof: int = 1) -> np.ndarray:
    """Vectorized sliding-window standard deviation without catastrophic cancellation."""
    if window <= 0:
        raise ValueError("window must be positive")
    arr = np.asarray(values, dtype=np.float64)
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < window:
        return out
    if not np.all(np.isfinite(arr)):
        return np.asarray(
            pd.Series(arr).rolling(window=window).std(ddof=ddof).to_numpy(), dtype=np.float64
        )
    windows = np.lib.stride_tricks.sliding_window_view(arr, window)
    out[window - 1 :] = np.std(windows, axis=-1, ddof=ddof)
    return out


def compute_squeeze_arrays(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    *,
    bb_period: int = 20,
    bb_mult: float = 2.0,
    bb_ddof: int = 1,
    kc_ma: str = "ema",
    kc_atr_period: Optional[int] = None,
    kc_atr_smoothing: str = "ema",
    kc_mult: float = 1.5,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """
    Canonical NumPy Bollinger-vs-Keltner TTM Squeeze computation.
    Returns: (squeeze_mask, bb_upper, bb_lower, kc_upper, kc_lower, sma_mid)
    """
    atr_p = bb_period if kc_atr_period is None else kc_atr_period
    sma_mid = rolling_mean_array(close, bb_period)
    std_bb = rolling_std_array(close, bb_period, ddof=bb_ddof)
    bb_upper = sma_mid + (bb_mult * std_bb)
    bb_lower = sma_mid - (bb_mult * std_bb)

    kc_mid = ema_array(close, bb_period) if kc_ma == "ema" else sma_mid
    tr = true_range_array(high, low, close)
    if kc_atr_smoothing == "ema":
        atr_kc = ema_array(tr, atr_p)
    elif kc_atr_smoothing == "wilder":
        atr_kc = wilder_ewm_array(tr, atr_p)
    elif kc_atr_smoothing == "sma":
        atr_kc = rolling_mean_array(tr, atr_p)
    else:
        raise ValueError(f"Unsupported kc_atr_smoothing: {kc_atr_smoothing!r}")

    kc_upper = kc_mid + (kc_mult * atr_kc)
    kc_lower = kc_mid - (kc_mult * atr_kc)
    squeeze_mask = (bb_lower > kc_lower) & (bb_upper < kc_upper)
    return squeeze_mask, bb_upper, bb_lower, kc_upper, kc_lower, sma_mid


def session_vwap_series(
    df: pd.DataFrame,
    *,
    latest_session_only: bool = False,
    fallback_to_tp: bool = False,
) -> pd.Series:
    """
    Canonical intraday Session VWAP series SSOT.
      - `latest_session_only=True`: computes VWAP over only the latest date in `df.index`
        and reindexes back onto `df.index` (NaN for prior sessions).
      - `latest_session_only=False`: resets cumulative VWAP on each calendar date boundary.
    """
    if df is None or len(df) == 0:
        return pd.Series(dtype=np.float64)
    from market.ohlcv_utils import ensure_tz_naive_index

    work = ensure_tz_naive_index(df, tz_convert="Asia/Kolkata")
    was_sorted = True
    if isinstance(work.index, pd.DatetimeIndex) and not work.index.is_monotonic_increasing:
        was_sorted = False
        work = work.sort_index()

    h, l, c = extract_hlc_arrays(work, allow_positional=True)
    tp = (h + l + c) / 3.0
    cols = work.columns
    v_col = "volume" if "volume" in cols else ("Volume" if "Volume" in cols else None)
    if v_col is None:
        v_col = next((col for col in cols if str(col).lower() == "volume"), None)
    vol = (
        np.clip(np.asarray(work[v_col].to_numpy(), dtype=np.float64), 0.0, None)
        if v_col is not None
        else np.zeros(len(work), dtype=np.float64)
    )

    tp_s = pd.Series(tp, index=work.index, dtype=np.float64)
    vol_s = pd.Series(vol, index=work.index, dtype=np.float64)

    has_dates = hasattr(work.index, "date") and len(work) > 0
    if latest_session_only:
        if has_dates:
            dates = work.index.date
            mask = dates == dates[-1]
            tp_sub = tp_s[mask]
            vol_sub = vol_s[mask]
        else:
            tp_sub = tp_s
            vol_sub = vol_s
        cum_vol = vol_sub.cumsum().replace(0.0, np.nan)
        sess = (tp_sub * vol_sub).cumsum() / cum_vol
        out = sess.reindex(work.index)
        out = out.fillna(tp_s) if fallback_to_tp else out
    else:
        if has_dates:
            dates = work.index.date
            pv_cum = (tp_s * vol_s).groupby(dates).cumsum()
            v_cum = vol_s.groupby(dates).cumsum().replace(0.0, np.nan)
        else:
            pv_cum = (tp_s * vol_s).cumsum()
            v_cum = vol_s.cumsum().replace(0.0, np.nan)
        out = pv_cum / v_cum
        out = out.fillna(tp_s) if fallback_to_tp else out

    if not was_sorted and df.index.is_unique:
        out = out.reindex(ensure_tz_naive_index(df, tz_convert="Asia/Kolkata").index)
    return out


def compute_latest_session_vwap(
    df: Optional[pd.DataFrame],
    *,
    session_date: Optional[Any] = None,
) -> Optional[float]:
    """
    Compute scalar cumulative Session VWAP over today's (or latest) session bars only.
    Returns None when volume sum <= 0 (never fabricates equal-weight TWAP).
    """
    if df is None or len(df) == 0:
        return None
    try:
        from market.ohlcv_utils import ensure_tz_naive_index

        work = ensure_tz_naive_index(df, tz_convert="Asia/Kolkata")
        sub = work
        if hasattr(work.index, "date"):
            dates = work.index.date
            target_date = session_date if session_date is not None else dates[-1]
            mask = dates == target_date
            if not np.any(mask):
                return None
            sub = work[mask]
        h, l, c = extract_hlc_arrays(sub, fallback_to_close=True)
        cols = sub.columns
        v_col = "volume" if "volume" in cols else ("Volume" if "Volume" in cols else None)
        if v_col is None:
            v_col = next((col for col in cols if str(col).lower() == "volume"), None)
        if v_col is None:
            return None
        vol = np.clip(np.asarray(sub[v_col].to_numpy(), dtype=np.float64), 0.0, None)
        vol_sum = float(np.sum(vol))
        if not np.isfinite(vol_sum) or vol_sum <= 0.0:
            return None
        tp = (h + l + c) / 3.0
        vwap_val = float(np.sum(tp * vol) / vol_sum)
        return vwap_val if (np.isfinite(vwap_val) and vwap_val > 0.0) else None
    except Exception as exc:
        logger.debug("[analysis.technical] Session VWAP computation failed: %s", exc)
        return None


def choppiness_index(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Dreiss Choppiness Index (0 to 100).
    Values > 61.8 indicate a choppy, sideways, consolidative market (breakout risk).
    Values < 38.2 indicate a strong directional trend (trending market).
    Formula: 100 * LOG10( SUM(TrueRange, n) / (MaxHigh_n - MinLow_n) ) / LOG10(n)
    """
    h_arr, l_arr, c_arr = extract_hlc_arrays(df, allow_positional=True)
    true_range = pd.Series(true_range_array(h_arr, l_arr, c_arr), index=df.index, dtype=np.float64)
    h = pd.Series(h_arr, index=df.index, dtype=np.float64)
    l = pd.Series(l_arr, index=df.index, dtype=np.float64)

    atr_sum = true_range.rolling(window=period).sum()
    highest_h = h.rolling(window=period).max()
    lowest_l = l.rolling(window=period).min()
    price_range = (highest_h - lowest_l).replace(0, np.nan)

    ratio = (atr_sum / price_range).replace(0, np.nan)
    chop = 100.0 * (np.log10(ratio) / np.log10(period))
    return chop.clip(lower=0.0, upper=100.0)


def compute_choppiness_value(
    df: Optional[pd.DataFrame],
    period: int = 14,
    *,
    min_bars: Optional[int] = None,
) -> Optional[float]:
    """Vectorized scalar Dreiss Choppiness Index (0..100) via true_range_array."""
    req_bars = period if min_bars is None else min_bars
    if df is None or len(df) < req_bars:
        return None
    try:
        h, l, c = extract_hlc_arrays(df)
        tr = true_range_array(h, l, c)
        tr_sum = float(np.sum(tr[-period:]))
        hl_range = float(np.max(h[-period:]) - np.min(l[-period:]))
        if hl_range <= 0.0:
            return 100.0
        ratio = tr_sum / hl_range
        if ratio <= 0.0:
            return 0.0
        chop = 100.0 * (math.log10(ratio) / math.log10(period))
        return round(max(0.0, min(100.0, chop)), 2)
    except Exception as exc:
        logger.debug("[analysis.technical] Choppiness calculation failed: %s", exc)
        return None


def relative_strength(stock_close: pd.Series, benchmark_close: pd.Series) -> pd.Series:
    """
    Relative Strength (RS) ratio of stock vs benchmark index (e.g. NIFTY 50).
    Rising RS indicates stock outperforming the benchmark.
    """
    aligned_stock, aligned_bench = stock_close.align(benchmark_close, join="inner")
    return (aligned_stock / aligned_bench.replace(0, np.nan)) * 100.0


# ── Main analyser ────────────────────────────────────────────


def analyse(
    symbol: str,
    exchange: str = "NSE",
    days: int = 365,
    df: Optional[pd.DataFrame] = None,
    is_intraday: bool = False,
) -> TechnicalSnapshot:
    """
    Full technical analysis for a symbol.

    Fetches OHLCV, computes all indicators, generates signals,
    and returns a TechnicalSnapshot with a score and verdict.

    Score:  +10 per bullish signal, -10 per bearish signal.
    Verdict:
        score > 30  → BULLISH
        score < -30 → BEARISH
        else        → NEUTRAL
    """
    # ── Fetch data ────────────────────────────────────────────
    if df is None:
        try:
            df = get_ohlcv(symbol=symbol, exchange=exchange, days=days)
        except Exception:
            df = pd.DataFrame()

    if (df.empty or len(df) < 30) and exchange.upper() == "NSE":
        # Cross-exchange fallback: if symbol is listed exclusively on BSE
        try:
            bse_df = get_ohlcv(symbol=symbol, exchange="BSE", days=days)
            if not bse_df.empty and len(bse_df) >= 30:
                df = bse_df
                exchange = "BSE"
        except Exception as e_suppressed:
            logger.debug(f"[analysis.technical] Non-fatal exception suppressed: {e_suppressed}")

    if df.empty or len(df) < 30:
        return TechnicalSnapshot(
            symbol=symbol,
            ltp=0.0,
            rsi=None,
            macd=None,
            macd_sig=None,
            macd_hist=None,
            verdict="INSUFFICIENT DATA",
            summary=f"Insufficient historical bars for {exchange}:{symbol} (minimum 30 required).",
            is_valid=False,
        )

    close = df["close"]
    ltp = float(close.iloc[-1])

    # ── Compute indicators ────────────────────────────────────
    from analysis.obv import analyse_obv
    from analysis.dmi_filter import evaluate_triple_dmi

    obv_snap = analyse_obv(df, symbol=symbol, is_intraday=is_intraday)
    dmi_res = evaluate_triple_dmi(df, symbol=symbol, is_intraday=is_intraday)
    rsi_series = rsi(close)
    rsi_val = float(rsi_series.iloc[-1])

    macd_line, sig_line, histogram = macd(close)
    macd_val = float(macd_line.iloc[-1])
    sig_val = float(sig_line.iloc[-1])
    hist_val = float(histogram.iloc[-1])

    ema20_val = float(ema(close, 20).iloc[-1])
    ema50_val = float(ema(close, 50).iloc[-1])
    sma200_val = (
        float(sma(close, 200).iloc[-1]) if len(df) >= 200 else float(sma(close, len(df)).iloc[-1])
    )

    bb_upper, bb_mid, bb_lower = bollinger_bands(close)
    bb_u = float(bb_upper.iloc[-1])
    bb_m = float(bb_mid.iloc[-1])
    bb_l = float(bb_lower.iloc[-1])

    roc_series = roc(close, 12)
    roc_val = float(roc_series.iloc[-1]) if not pd.isna(roc_series.iloc[-1]) else 0.0

    atr_series = atr(df)
    atr_val = float(atr_series.iloc[-1])

    norm_roc_series = normalized_roc(close, atr_series, 12)
    norm_roc_val = float(norm_roc_series.iloc[-1]) if not pd.isna(norm_roc_series.iloc[-1]) else 0.0

    roc_acc_series = roc_acceleration(close, 12)
    roc_acc_val = float(roc_acc_series.iloc[-1]) if not pd.isna(roc_acc_series.iloc[-1]) else 0.0

    chop_series = choppiness_index(df, 14)
    chop_val = float(chop_series.iloc[-1]) if not pd.isna(chop_series.iloc[-1]) else 50.0

    vol_avg = float(df["volume"].rolling(20).mean().iloc[-1])
    vol_today = float(df["volume"].iloc[-1])
    vol_ratio = round(vol_today / vol_avg, 2) if vol_avg else 1.0

    pivots = pivot_points(df)

    # ── Build signals ─────────────────────────────────────────
    signals: list[Signal] = []
    score = 0

    # Volatility-Normalized Rate of Change (ROC-12) & Momentum Acceleration
    if norm_roc_val > 1.8:
        signals.append(
            Signal(
                "ROC",
                f"{roc_val:+.1f}% ({norm_roc_val:+.1f}σ)",
                "BULLISH",
                "Strong volatility-expanded upward momentum velocity (>+1.8σ)",
            )
        )
        score += 8
    elif norm_roc_val < -1.8:
        signals.append(
            Signal(
                "ROC",
                f"{roc_val:+.1f}% ({norm_roc_val:+.1f}σ)",
                "BEARISH",
                "Strong volatility-expanded downward momentum velocity (<-1.8σ)",
            )
        )
        score -= 8
    elif roc_val > 4.0:
        signals.append(
            Signal("ROC", f"{roc_val:+.1f}%", "BULLISH", "Positive momentum velocity (>+4%)")
        )
        score += 5
    elif roc_val < -4.0:
        signals.append(
            Signal("ROC", f"{roc_val:+.1f}%", "BEARISH", "Negative momentum velocity (<-4%)")
        )
        score -= 5
    else:
        signals.append(Signal("ROC", f"{roc_val:+.1f}%", "NEUTRAL", "Moderate momentum velocity"))

    # Choppiness Index (Regime: Trending vs Choppy)
    if chop_val > 61.8:
        signals.append(
            Signal(
                "ChoppinessIndex",
                round(chop_val, 1),
                "NEUTRAL",
                "High chop / rangebound consolidation (>61.8) — avoid breakout chasing",
            )
        )
    elif chop_val < 38.2:
        chop_dir = "BULLISH" if ltp > ema20_val else "BEARISH"
        signals.append(
            Signal(
                "ChoppinessIndex",
                round(chop_val, 1),
                chop_dir,
                f"Strong directional expansion trend (<38.2) aligned with {chop_dir}",
            )
        )
        score += 5 if chop_dir == "BULLISH" else -5
    else:
        signals.append(
            Signal(
                "ChoppinessIndex",
                round(chop_val, 1),
                "NEUTRAL",
                "Transitional volatility regime (38.2–61.8)",
            )
        )

    # Trend-Adaptive RSI Evaluation (Cardwell/Brown Institutional Range Rules)
    is_bull_trend = (ltp > ema50_val) and (ema20_val >= ema50_val)
    is_bear_trend = (ltp < ema50_val) and (ema20_val <= ema50_val)

    if is_bull_trend:
        if 60.0 <= rsi_val <= 75.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BULLISH",
                    "Strong Bullish Momentum Range (60-75) in established uptrend",
                )
            )
            score += 15
        elif rsi_val > 75.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "NEUTRAL",
                    "Bullish Overextension (>75) — trail stops, avoid late chase",
                )
            )
            score += 5
        elif 40.0 <= rsi_val < 60.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BULLISH",
                    "Bull Market Support Zone (40-60) — healthy pullback area",
                )
            )
            score += 10
        else:  # rsi_val < 40
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BEARISH",
                    "Momentum Breakdown below Bull Support (<40)",
                )
            )
            score -= 10
    elif is_bear_trend:
        if 25.0 <= rsi_val <= 40.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BEARISH",
                    "Strong Bearish Momentum Range (25-40) in established downtrend",
                )
            )
            score -= 15
        elif rsi_val < 25.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "NEUTRAL",
                    "Extreme Capitulation Oversold (<25) — short covering risk",
                )
            )
            score -= 5
        elif 40.0 < rsi_val <= 60.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BEARISH",
                    "Bear Market Resistance Ceiling (40-60) — supply bounce zone",
                )
            )
            score -= 10
        else:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BULLISH",
                    "Momentum Breakout above Bear Resistance (>60)",
                )
            )
            score += 10
    else:  # Range-bound / Mean-reverting regime
        if rsi_val < 30.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BULLISH",
                    "Range Support Oversold (<30) — mean-reversion long",
                )
            )
            score += 15
        elif rsi_val > 70.0:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "BEARISH",
                    "Range Resistance Overbought (>70) — mean-reversion short",
                )
            )
            score -= 15
        else:
            signals.append(
                Signal(
                    "RSI",
                    round(rsi_val, 1),
                    "NEUTRAL",
                    "Bullish zone (50-70)" if rsi_val > 50 else "Bearish zone (30-50)",
                )
            )
            score += 5 if rsi_val > 50 else -5

    # MACD crossover & positioning
    prev_hist = float(histogram.iloc[-2]) if len(histogram) >= 2 else 0
    if hist_val > 0 and prev_hist <= 0:
        macd_detail = "Bullish crossover"
        macd_signal_str = "BULLISH"
        signals.append(Signal("MACD", round(macd_val, 2), "BULLISH", "Bullish crossover"))
        score += 15
    elif hist_val < 0 and prev_hist >= 0:
        macd_detail = "Bearish crossover"
        macd_signal_str = "BEARISH"
        signals.append(Signal("MACD", round(macd_val, 2), "BEARISH", "Bearish crossover"))
        score -= 15
    elif hist_val > 0:
        macd_detail = "Above signal line"
        macd_signal_str = "BULLISH"
        signals.append(Signal("MACD", round(macd_val, 2), "BULLISH", "Above signal line"))
        score += 8
    else:
        macd_detail = "Below signal line"
        macd_signal_str = "BEARISH"
        signals.append(Signal("MACD", round(macd_val, 2), "BEARISH", "Below signal line"))
        score -= 8

    # Price vs MAs
    if ltp > ema20_val:
        signals.append(Signal("EMA20", round(ema20_val, 2), "BULLISH", "Price above EMA20"))
        score += 8
    else:
        signals.append(Signal("EMA20", round(ema20_val, 2), "BEARISH", "Price below EMA20"))
        score -= 8

    if ltp > ema50_val:
        signals.append(Signal("EMA50", round(ema50_val, 2), "BULLISH", "Price above EMA50"))
        score += 8
    else:
        signals.append(Signal("EMA50", round(ema50_val, 2), "BEARISH", "Price below EMA50"))
        score -= 8

    if ltp > sma200_val:
        signals.append(Signal("SMA200", round(sma200_val, 2), "BULLISH", "Price above 200 DMA"))
        score += 10
    else:
        signals.append(Signal("SMA200", round(sma200_val, 2), "BEARISH", "Price below 200 DMA"))
        score -= 10

    # Bollinger Bands
    if ltp < bb_l:
        signals.append(
            Signal(
                "BollingerBands",
                round(ltp, 2),
                "BULLISH",
                "Price below lower band — potential reversal",
            )
        )
        score += 10
    elif ltp > bb_u:
        signals.append(
            Signal(
                "BollingerBands",
                round(ltp, 2),
                "BEARISH",
                "Price above upper band — potential reversal",
            )
        )
        score -= 10
    else:
        bb_pos = (ltp - bb_l) / (bb_u - bb_l) if (bb_u - bb_l) else 0.5
        signals.append(
            Signal(
                "BollingerBands",
                f"{bb_pos:.0%} of band",
                "NEUTRAL",
                f"Upper={bb_u:.2f} Mid={bb_m:.2f} Lower={bb_l:.2f}",
            )
        )

    # Volume confirmation
    if vol_ratio > 1.5:
        dir_signal = "BULLISH" if ltp >= float(df["open"].iloc[-1]) else "BEARISH"
        signals.append(
            Signal(
                "Volume",
                f"{vol_ratio:.1f}x avg",
                dir_signal,
                f"High volume day ({vol_ratio:.1f}× 20-day avg)",
            )
        )
        score += 8 if dir_signal == "BULLISH" else -8
    else:
        signals.append(Signal("Volume", f"{vol_ratio:.1f}x avg", "NEUTRAL", "Normal volume"))

    # OBV Signals (Accumulation/Distribution & Divergences)
    if obv_snap.divergence == "BULLISH_DIVERGENCE":
        signals.append(Signal("OBV", "Bullish Divergence", "BULLISH", obv_snap.summary))
        score += 15
    elif obv_snap.divergence == "BEARISH_DIVERGENCE":
        signals.append(Signal("OBV", "Bearish Divergence", "BEARISH", obv_snap.summary))
        score -= 15
    elif obv_snap.divergence == "BULLISH_CONVERGENCE":
        signals.append(Signal("OBV", "Bullish Convergence", "BULLISH", obv_snap.summary))
        score += 8
    elif obv_snap.divergence == "BEARISH_CONVERGENCE":
        signals.append(Signal("OBV", "Bearish Convergence", "BEARISH", obv_snap.summary))
        score -= 8
    elif obv_snap.regime == "ACCUMULATION":
        signals.append(Signal("OBV", "Accumulation", "BULLISH", "OBV above 20-EMA"))
        score += 5
    elif obv_snap.regime == "DISTRIBUTION":
        signals.append(Signal("OBV", "Distribution", "BEARISH", "OBV below 20-EMA"))
        score -= 5

    # Triple-Filtered DMI Signals (Swingscape 3-Tier Filter)
    if dmi_res.verdict == "TRIPLE_BULLISH_CONFIRMED":
        signals.append(
            Signal(
                "TripleDMI",
                f"+DI {dmi_res.plus_di:.1f} >= {dmi_res.threshold}",
                "BULLISH",
                dmi_res.summary,
            )
        )
        score += 15
    elif dmi_res.verdict == "TRIPLE_BEARISH_CONFIRMED":
        signals.append(
            Signal(
                "TripleDMI",
                f"-DI {dmi_res.minus_di:.1f} >= {dmi_res.threshold}",
                "BEARISH",
                dmi_res.summary,
            )
        )
        score -= 15
    elif dmi_res.verdict == "WEAK_OR_CHOPPY":
        signals.append(
            Signal("TripleDMI", f"Chop (<{dmi_res.threshold})", "NEUTRAL", dmi_res.summary)
        )

    # ── Verdict ───────────────────────────────────────────────
    score = max(-100, min(100, score))
    verdict = "BULLISH" if score > 30 else "BEARISH" if score < -30 else "NEUTRAL"

    bullish_count = sum(1 for s in signals if s.verdict == "BULLISH")
    bearish_count = sum(1 for s in signals if s.verdict == "BEARISH")
    summary = (
        f"{bullish_count} bullish / {bearish_count} bearish signals | "
        f"Score: {score:+d} | RSI {rsi_val:.1f} | "
        f"{'Above' if ltp > sma200_val else 'Below'} 200 DMA"
    )

    as_of_str = (
        str(df.index[-1].date()) if hasattr(df.index[-1], "date") else str(df.index[-1])[:10]
    )
    data_source_str = df.attrs.get("provenance", {}).get("provider", "NSE Historical EOD")
    anomaly_notes = []
    is_valid = True
    if rsi_val >= 95.0 or rsi_val <= 5.0:
        anomaly_notes.append(f"Extreme RSI ({rsi_val:.1f}) detected - verify price continuity")
        is_valid = False

    return TechnicalSnapshot(
        symbol=symbol,
        ltp=round(ltp, 2),
        rsi=round(rsi_val, 2),
        macd=round(macd_val, 4),
        macd_sig=round(sig_val, 4),
        macd_hist=round(hist_val, 4),
        macd_signal=macd_signal_str,
        macd_detail=macd_detail,
        ema20=round(ema20_val, 2),
        ema50=round(ema50_val, 2),
        sma200=round(sma200_val, 2),
        bb_upper=round(bb_u, 2),
        bb_lower=round(bb_l, 2),
        bb_mid=round(bb_m, 2),
        atr=round(atr_val, 2),
        volume_ratio=vol_ratio,
        roc=round(roc_val, 2),
        chop_index=round(chop_val, 2),
        timeframe="1D (Daily)",
        as_of=as_of_str,
        data_source=data_source_str,
        is_valid=is_valid,
        anomaly_notes=anomaly_notes,
        support=pivots["s1"],
        resistance=pivots["r1"],
        pivot=pivots["pivot"],
        signals=signals,
        verdict=verdict,
        score=score,
        summary=summary,
        obv=round(obv_snap.current_obv, 2),
        obv_ema=round(obv_snap.obv_ema, 2),
        obv_regime=obv_snap.regime,
        obv_divergence=obv_snap.divergence,
        dmi_plus=round(dmi_res.plus_di, 2),
        dmi_minus=round(dmi_res.minus_di, 2),
        adx=round(dmi_res.adx, 2),
        adx_slope=round(getattr(dmi_res, "adx_slope_3bar", 0.0), 2),
        dmi_triple_verdict=dmi_res.verdict,
        roc_normalized=round(norm_roc_val, 2),
        roc_acceleration=round(roc_acc_val, 2),
    )
