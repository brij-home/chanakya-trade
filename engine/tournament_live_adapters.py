"""engine/tournament_live_adapters.py — Fast Causal Benchmark Adapters for 5 Live Detectors.

Adds strictly causal, vectorized signal adapters (zero look-ahead, zero duplication of
`analysis.technical` SSOT indicators) for the 5 previously unbenchmarked live detectors:
  1. `OPTIONS_MOMENTUM`      — volume/ATR impulse + VWAP + 6-bar extreme breakout.
  2. `INDEX_CALL_PUT_SETUP`  — post-09:25 stabilization + EMA20/VWAP + pullback/reclaim.
  3. `GAMMA_UNPIN_SQUEEZER`  — afternoon 13:45-15:00 pin-range breakout expansion.
  4. `MTF_OTE_STOCH_SCALP`   — trend pullback into 50-78.6% OTE + StochRSI extreme cross.
  5. `PREOPEN_BIAS`          — opening gap >= 0.30% acceptance/continuation (09:20-10:15 IST).
"""

from __future__ import annotations

from datetime import time as dt_time

import numpy as np
import pandas as pd

from analysis.technical import atr_array, choppiness_index, session_vwap_series, stoch_rsi


def _prep(
    bars: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    o = bars["open"].to_numpy(dtype=np.float64)
    h = bars["high"].to_numpy(dtype=np.float64)
    l = bars["low"].to_numpy(dtype=np.float64)
    c = bars["close"].to_numpy(dtype=np.float64)
    atr = np.maximum(atr_array(h, l, c, period=14, smoothing="wilder", min_periods=1), 1e-6)
    vwap = session_vwap_series(bars, latest_session_only=False, fallback_to_tp=True).to_numpy(
        dtype=np.float64
    )
    return o, h, l, c, atr, vwap


def _signals_options_momentum(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal momentum thrust mirroring `options_momentum.py` underlying alignment."""
    if len(bars) < 30:
        return []
    o, h, l, c, atr, vwap = _prep(bars)
    close_s = pd.Series(c, index=bars.index)
    ema20 = close_s.ewm(span=20, adjust=False).mean().to_numpy(dtype=np.float64)
    chop = choppiness_index(bars, period=14).fillna(50.0).to_numpy(dtype=np.float64)
    has_vol = "volume" in bars.columns and float(bars["volume"].sum()) > 0
    vol = bars["volume"].to_numpy(dtype=np.float64) if has_vol else np.ones(len(bars))
    vol_ma = pd.Series(vol).rolling(20, min_periods=5).mean().to_numpy(dtype=np.float64)
    has_dt = isinstance(bars.index, pd.DatetimeIndex)
    is_bull = str(direction).upper() == "BULLISH"

    out: list[int] = []
    last_i = -8
    for i in range(25, len(bars)):
        if (i - last_i) < 5:
            continue
        if has_dt:
            t_i = bars.index[i].time()
            if t_i < dt_time(9, 25) or t_i >= dt_time(14, 45):
                continue
        if chop[i] >= 58.0:
            continue
        if has_vol and vol_ma[i] > 0 and vol[i] < 1.35 * vol_ma[i]:
            continue
        body = (c[i] - o[i]) if is_bull else (o[i] - c[i])
        if body < 0.55 * atr[i]:
            continue
        prev_hi = float(np.max(h[i - 6 : i]))
        prev_lo = float(np.min(l[i - 6 : i]))
        if is_bull and c[i] > prev_hi and c[i] > vwap[i] and c[i] > ema20[i]:
            out.append(i)
            last_i = i
        elif (not is_bull) and c[i] < prev_lo and c[i] < vwap[i] and c[i] < ema20[i]:
            out.append(i)
            last_i = i
    return out


def _signals_index_call_put_setup(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal symmetric index directional setup (09:25+ stabilization, EMA20/VWAP reclaim)."""
    if len(bars) < 30:
        return []
    o, h, l, c, atr, vwap = _prep(bars)
    close_s = pd.Series(c, index=bars.index)
    ema20 = close_s.ewm(span=20, adjust=False).mean().to_numpy(dtype=np.float64)
    ema50 = close_s.ewm(span=50, adjust=False).mean().to_numpy(dtype=np.float64)
    has_dt = isinstance(bars.index, pd.DatetimeIndex)
    is_bull = str(direction).upper() == "BULLISH"

    out: list[int] = []
    last_i = -8
    for i in range(25, len(bars)):
        if (i - last_i) < 6:
            continue
        if has_dt:
            t_i = bars.index[i].time()
            if t_i < dt_time(9, 25) or t_i >= dt_time(15, 0):
                continue
        if is_bull:
            if (
                c[i] > vwap[i]
                and c[i] > ema20[i] >= ema50[i]
                and l[i - 1] <= ema20[i - 1] + 0.15 * atr[i]
                and c[i] > o[i]
                and c[i] > h[i - 1]
            ):
                out.append(i)
                last_i = i
        else:
            if (
                c[i] < vwap[i]
                and c[i] < ema20[i] <= ema50[i]
                and h[i - 1] >= ema20[i - 1] - 0.15 * atr[i]
                and c[i] < o[i]
                and c[i] < l[i - 1]
            ):
                out.append(i)
                last_i = i
    return out


def _signals_gamma_unpin_squeezer(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal afternoon (13:45-15:00 IST) pin-range escape & acceleration breakout."""
    if len(bars) < 25 or not isinstance(bars.index, pd.DatetimeIndex):
        return []
    o, h, l, c, atr, vwap = _prep(bars)
    is_bull = str(direction).upper() == "BULLISH"
    dates = bars.index.date
    times = bars.index.time
    by_day: dict[object, list[int]] = {}
    for idx, d in enumerate(dates):
        by_day.setdefault(d, []).append(idx)

    out: list[int] = []
    for _d, idxs in by_day.items():
        if len(idxs) < 8:
            continue
        pin_idxs = [j for j in idxs if dt_time(11, 30) <= times[j] < dt_time(13, 45)]
        if len(pin_idxs) < 3:
            continue
        pin_hi = float(np.max(h[pin_idxs]))
        pin_lo = float(np.min(l[pin_idxs]))
        pin_rng = pin_hi - pin_lo
        if pin_rng <= 0:
            continue
        fired = False
        for j in idxs:
            if fired or not (dt_time(13, 45) <= times[j] <= dt_time(15, 0)):
                continue
            body = (c[j] - o[j]) if is_bull else (o[j] - c[j])
            if body < 0.45 * atr[j]:
                continue
            if is_bull and c[j] > pin_hi and c[j] > vwap[j]:
                out.append(j)
                fired = True
            elif (not is_bull) and c[j] < pin_lo and c[j] < vwap[j]:
                out.append(j)
                fired = True
    return out


def _signals_mtf_ote_stoch_scalp(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal trend pullback into 50-78.6% Fibonacci OTE + StochRSI reversal cross."""
    if len(bars) < 40:
        return []
    o, h, l, c, _atr, vwap = _prep(bars)
    close_s = pd.Series(c, index=bars.index)
    ema20 = close_s.ewm(span=20, adjust=False).mean().to_numpy(dtype=np.float64)
    k_s, d_s = stoch_rsi(close_s, rsi_period=14, stoch_period=14, k_smooth=3, d_smooth=3)
    k_arr = k_s.fillna(50.0).to_numpy(dtype=np.float64)
    d_arr = d_s.fillna(50.0).to_numpy(dtype=np.float64)
    is_bull = str(direction).upper() == "BULLISH"

    out: list[int] = []
    last_i = -8
    for i in range(32, len(bars)):
        if (i - last_i) < 6:
            continue
        sw_hi = float(np.max(h[i - 20 : i]))
        sw_lo = float(np.min(l[i - 20 : i]))
        span = sw_hi - sw_lo
        if span <= 1e-6:
            continue
        if is_bull:
            retrace = (sw_hi - l[i]) / span
            if (
                c[i] > vwap[i]
                and c[i] > ema20[i]
                and 0.45 <= retrace <= 0.82
                and k_arr[i - 1] <= 30.0
                and k_arr[i] > d_arr[i]
                and c[i] > o[i]
            ):
                out.append(i)
                last_i = i
        else:
            retrace = (h[i] - sw_lo) / span
            if (
                c[i] < vwap[i]
                and c[i] < ema20[i]
                and 0.45 <= retrace <= 0.82
                and k_arr[i - 1] >= 70.0
                and k_arr[i] < d_arr[i]
                and c[i] < o[i]
            ):
                out.append(i)
                last_i = i
    return out


def _signals_preopen_bias(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal opening gap (>= 0.30%) acceptance & continuation signal (09:20-10:15 IST)."""
    if len(bars) < 20 or not isinstance(bars.index, pd.DatetimeIndex):
        return []
    o, h, l, c, _atr, vwap = _prep(bars)
    is_bull = str(direction).upper() == "BULLISH"
    dates = bars.index.date
    times = bars.index.time
    by_day: dict[object, list[int]] = {}
    for idx, d in enumerate(dates):
        by_day.setdefault(d, []).append(idx)

    day_keys = list(by_day.keys())
    out: list[int] = []
    for k in range(1, len(day_keys)):
        prev_idxs = by_day[day_keys[k - 1]]
        cur_idxs = by_day[day_keys[k]]
        if not prev_idxs or len(cur_idxs) < 2:
            continue
        pdc = float(c[prev_idxs[-1]])
        if pdc <= 0:
            continue
        open_px = float(o[cur_idxs[0]])
        gap_pct = ((open_px - pdc) / pdc) * 100.0
        if is_bull and gap_pct < 0.30:
            continue
        if (not is_bull) and gap_pct > -0.30:
            continue
        # Confirm continuation on first bar >= 09:20 holding gap side of open & VWAP
        for j in cur_idxs[1:]:
            if times[j] > dt_time(10, 15):
                break
            if is_bull and c[j] >= open_px and c[j] >= vwap[j] and c[j] > o[j]:
                out.append(j)
                break
            if (not is_bull) and c[j] <= open_px and c[j] <= vwap[j] and c[j] < o[j]:
                out.append(j)
                break
    return out


LIVE_DETECTOR_ADAPTERS = {
    "OPTIONS_MOMENTUM": _signals_options_momentum,
    "INDEX_CALL_PUT_SETUP": _signals_index_call_put_setup,
    "GAMMA_UNPIN_SQUEEZER": _signals_gamma_unpin_squeezer,
    "MTF_OTE_STOCH_SCALP": _signals_mtf_ote_stoch_scalp,
    "PREOPEN_BIAS": _signals_preopen_bias,
}
