"""
engine/detector_tournament.py
─────────────────────────────
Purged Walk-Forward Detector Ablation Tournament across Index & Top Stock F&O.

Evaluates causal, bar-by-bar signal generators (with explicit execution delay `delay_bars >= 1`,
Apr-2026 statutory charges, and bid-ask/slippage friction) via `engine.options_replay` to
separate true out-of-sample expectancy from uncalibrated or negative-edge heuristics.

Per docs/SAFETY_CONTRACTS.md:
  - < 30 non-overlapping OOS trades OR one-sided winning samples remain UNCALIBRATED.
  - Never fabricates alpha or promotes filters without calibrated positive OOS delta.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import numpy as np
import pandas as pd

from config.constants import AblationVerdict, DataAvailabilityStatus, IST
from config.paths import app_data_path
from engine.level_state_machine import evaluate_symbol_stage
from engine.options_replay import (
    evaluate_triple_barrier_outcomes,
    purged_walk_forward_score,
    run_detector_ablation_comparison,
)

logger = logging.getLogger("engine.detector_tournament")


def _compute_atr14(bars: pd.DataFrame) -> pd.Series:
    from analysis.technical import atr_array, extract_hlc_arrays

    h, l, c = extract_hlc_arrays(bars)
    # Strictly causal expanding rolling ATR (never bfill from future bars)
    arr = atr_array(h, l, c, period=14, smoothing="wilder", min_periods=1)
    return pd.Series(arr, index=bars.index, dtype=np.float64).clip(lower=1e-6)


def _compute_session_vwap(bars: pd.DataFrame) -> pd.Series:
    from analysis.technical import session_vwap_series

    return session_vwap_series(bars, latest_session_only=False, fallback_to_tp=True)


def _compute_tod_rvol_series(bars: pd.DataFrame) -> pd.Series:
    import bisect

    vol_arr = bars["volume"].to_numpy(dtype=float)
    vol = pd.Series(vol_arr, index=bars.index)
    ma20 = vol.rolling(20, min_periods=5).mean().replace(0.0, np.nan)
    # Never fill missing volume ratio with neutral 1.0x; preserve NaN honestly.
    base_arr = (vol / ma20).to_numpy(dtype=float)
    if not isinstance(bars.index, pd.DatetimeIndex):
        return pd.Series(base_arr, index=bars.index)
    times = bars.index.time
    # Strictly causal expanding median of prior days at exact (hour, minute) in O(N log D)
    tod_vals = np.empty(len(bars), dtype=float)
    by_time: dict[Any, list[float]] = {}
    for i, (t_val, v_val) in enumerate(zip(times, vol_arr)):
        b_i = float(base_arr[i])
        pos = by_time.get(t_val)
        if pos and v_val > 0:
            m = len(pos)
            mid = m // 2
            med = pos[mid] if (m & 1) else 0.5 * (pos[mid - 1] + pos[mid])
            ratio = float(v_val / med)
            tod_vals[i] = ratio if (not np.isfinite(b_i) or ratio > b_i) else b_i
        else:
            tod_vals[i] = b_i
        if v_val > 0:
            if pos is None:
                by_time[t_val] = [float(v_val)]
            else:
                bisect.insort(pos, float(v_val))
    return pd.Series(tod_vals, index=bars.index)


def _signals_orb_breakout(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal 15-minute Opening Range Breakout with volume impulse & pre-close cutoff."""
    if not isinstance(bars.index, pd.DatetimeIndex) or len(bars) < 20:
        return []
    entries: list[int] = []
    close = bars["close"].to_numpy(dtype=float)
    atr = _compute_atr14(bars).to_numpy(dtype=float)
    tod_rvol = _compute_tod_rvol_series(bars).to_numpy(dtype=float)
    has_vol = "volume" in bars.columns and float(bars["volume"].sum()) > 0
    dates = bars.index.date
    times = bars.index.time
    seen_dates: dict[Any, list[int]] = {}
    for idx, d in enumerate(dates):
        seen_dates.setdefault(d, []).append(idx)

    for d, idxs in seen_dates.items():
        if len(idxs) < 6:
            continue
        or_slice = bars.iloc[idxs[:3]]
        orh = float(or_slice["high"].max())
        orl = float(or_slice["low"].min())
        for j in idxs[3:]:
            t_j = times[j]
            if t_j.hour >= 15 or (t_j.hour == 14 and t_j.minute >= 30):
                continue
            if has_vol and (not np.isfinite(tod_rvol[j]) or tod_rvol[j] < 1.2):
                continue
            buf = 0.1 * max(float(atr[j]), 1e-6)
            if direction == "BULLISH" and close[j] > (orh + buf) and close[j - 1] <= orh:
                entries.append(j)
            elif direction == "BEARISH" and close[j] < (orl - buf) and close[j - 1] >= orl:
                entries.append(j)
    return entries


def _signals_squeeze_breakout(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal multi-bar Bollinger-Keltner squeeze release with HTF trend, RVOL & bar confirmation."""
    if len(bars) < 55:
        return []
    from analysis.technical import choppiness_index

    close_s = bars["close"].astype(float)
    high_arr = bars["high"].to_numpy(dtype=float)
    low_arr = bars["low"].to_numpy(dtype=float)
    close_arr = close_s.to_numpy(dtype=float)
    atr_s = _compute_atr14(bars)
    vwap_arr = _compute_session_vwap(bars).to_numpy(dtype=float)
    rvol_arr = _compute_tod_rvol_series(bars).to_numpy(dtype=float)
    chop_arr = choppiness_index(bars, period=14).to_numpy(dtype=float)
    has_vol = "volume" in bars.columns and float(bars["volume"].sum()) > 0
    bb_mid = close_s.rolling(20, min_periods=15).mean()
    bb_std = close_s.rolling(20, min_periods=15).std(ddof=0)
    ema20_s = close_s.ewm(span=20, adjust=False).mean()
    ema50_arr = close_s.ewm(span=50, adjust=False).mean().to_numpy(dtype=float)
    ema20_arr = ema20_s.to_numpy(dtype=float)
    slope_arr = ((ema20_s - ema20_s.shift(3)) / atr_s).fillna(0.0).to_numpy(dtype=float)
    atr_arr = atr_s.to_numpy(dtype=float)
    sq_arr = (
        (
            ((bb_mid + 2.0 * bb_std) < (ema20_s + 1.5 * atr_s))
            & ((bb_mid - 2.0 * bb_std) > (ema20_s - 1.5 * atr_s))
        )
        .fillna(False)
        .to_numpy(dtype=bool)
    )

    entries: list[int] = []
    has_dt = isinstance(bars.index, pd.DatetimeIndex)
    is_bull = str(direction).upper() == "BULLISH"
    for i in range(25, len(bars)):
        if not (bool(sq_arr[i - 1]) and not bool(sq_arr[i])):
            continue
        # Require genuine coiling persistence (>= 3 of 5 preceding bars inside squeeze)
        if int(sq_arr[max(0, i - 5) : i].sum()) < 3:
            continue
        if has_dt:
            t_i = bars.index[i].time()
            if (t_i.hour == 12) or (t_i.hour == 13 and t_i.minute < 30) or t_i.hour >= 15:
                continue
        if not np.isfinite(chop_arr[i]) or chop_arr[i] >= 55.0:
            continue
        if has_vol and (not np.isfinite(rvol_arr[i]) or rvol_arr[i] < 1.45):
            continue
        c_i = close_arr[i]
        # Require clean directional body impulse & prior bar breakout against HTF EMA50 trend
        if is_bull:
            if (
                c_i > ema20_arr[i] >= ema50_arr[i]
                and c_i >= vwap_arr[i]
                and c_i > high_arr[i - 1]
                and (c_i - low_arr[i]) >= 0.65 * max(atr_arr[i], 1e-6)
                and slope_arr[i] >= 0.05
            ):
                entries.append(i)
        else:
            if (
                c_i < ema20_arr[i] <= ema50_arr[i]
                and c_i <= vwap_arr[i]
                and c_i < low_arr[i - 1]
                and (high_arr[i] - c_i) >= 0.65 * max(atr_arr[i], 1e-6)
                and slope_arr[i] <= -0.05
            ):
                entries.append(i)
    return entries


def _signals_gamma_blast(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal Gamma-Acceleration breakout detector (opening discovery & afternoon unwind windows)."""
    if len(bars) < 35:
        return []
    from analysis.technical import choppiness_index

    open_arr = bars["open"].to_numpy(dtype=float)
    high_arr = bars["high"].to_numpy(dtype=float)
    low_arr = bars["low"].to_numpy(dtype=float)
    close_s = bars["close"].astype(float)
    close_arr = close_s.to_numpy(dtype=float)
    atr_arr = _compute_atr14(bars).to_numpy(dtype=float)
    vwap_arr = _compute_session_vwap(bars).to_numpy(dtype=float)
    rvol_arr = _compute_tod_rvol_series(bars).to_numpy(dtype=float)
    chop_arr = choppiness_index(bars, period=14).to_numpy(dtype=float)
    ema20_arr = close_s.ewm(span=20, adjust=False).mean().to_numpy(dtype=float)
    has_vol = "volume" in bars.columns and float(bars["volume"].sum()) > 0
    has_dt = isinstance(bars.index, pd.DatetimeIndex)
    is_bull = str(direction).upper() == "BULLISH"

    entries: list[int] = []
    last_i = -10
    for i in range(25, len(bars)):
        if (i - last_i) < 6:
            continue
        if has_dt:
            t_i = bars.index[i].time()
            # Focus active institutional impulse / dealer gamma windows (skip midday 11:30–13:15 lull & 15:10+ EOD)
            in_am = (
                (t_i.hour == 9 and t_i.minute >= 25)
                or t_i.hour == 10
                or (t_i.hour == 11 and t_i.minute < 30)
            )
            in_pm = (
                (t_i.hour == 13 and t_i.minute >= 15)
                or t_i.hour == 14
                or (t_i.hour == 15 and t_i.minute < 10)
            )
            if not (in_am or in_pm):
                continue
        if not np.isfinite(chop_arr[i]) or chop_arr[i] >= 56.0:
            continue
        if has_vol and (not np.isfinite(rvol_arr[i]) or rvol_arr[i] < 1.45):
            continue
        atr_i = max(atr_arr[i], 1e-6)
        body = (close_arr[i] - open_arr[i]) if is_bull else (open_arr[i] - close_arr[i])
        rng = high_arr[i] - low_arr[i]
        if body < 0.70 * atr_i or rng < 1.20 * atr_i:
            continue
        prev_hi = float(np.max(high_arr[i - 6 : i]))
        prev_lo = float(np.min(low_arr[i - 6 : i]))
        if is_bull:
            if (
                close_arr[i] > prev_hi
                and close_arr[i] > vwap_arr[i]
                and close_arr[i] > ema20_arr[i]
            ):
                entries.append(i)
                last_i = i
        else:
            if (
                close_arr[i] < prev_lo
                and close_arr[i] < vwap_arr[i]
                and close_arr[i] < ema20_arr[i]
            ):
                entries.append(i)
                last_i = i
    return entries


def _signals_vwap_pullback(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal trend pullback & reclaim at session VWAP."""
    if len(bars) < 25:
        return []
    close = bars["close"].astype(float)
    low = bars["low"].astype(float)
    high = bars["high"].astype(float)
    vwap = _compute_session_vwap(bars)
    ema20 = close.ewm(span=20, adjust=False).mean()
    entries: list[int] = []
    for i in range(20, len(bars)):
        c_now = float(close.iloc[i])
        c_prev = float(close.iloc[i - 1])
        vw = float(vwap.iloc[i])
        e20 = float(ema20.iloc[i])
        if direction == "BULLISH":
            if (
                c_now > vw
                and c_now > e20
                and float(low.iloc[i - 1]) <= vw * 1.0015
                and c_prev <= vw * 1.002
            ):
                entries.append(i)
        else:
            if (
                c_now < vw
                and c_now < e20
                and float(high.iloc[i - 1]) >= vw * 0.9985
                and c_prev >= vw * 0.998
            ):
                entries.append(i)
    return entries


def _signals_failed_sweep_reversal(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal prior-20-bar high/low liquidity sweep & immediate reclaim."""
    if len(bars) < 25:
        return []
    high = bars["high"].astype(float)
    low = bars["low"].astype(float)
    close = bars["close"].astype(float)
    roll_low = low.shift(2).rolling(18, min_periods=10).min()
    roll_high = high.shift(2).rolling(18, min_periods=10).max()
    entries: list[int] = []
    for i in range(20, len(bars)):
        if direction == "BULLISH":
            rl = float(roll_low.iloc[i]) if pd.notna(roll_low.iloc[i]) else 0.0
            if rl > 0 and float(low.iloc[i - 1]) < rl and float(close.iloc[i]) > rl:
                entries.append(i)
        else:
            rh = float(roll_high.iloc[i]) if pd.notna(roll_high.iloc[i]) else 0.0
            if rh > 0 and float(high.iloc[i - 1]) > rh and float(close.iloc[i]) < rh:
                entries.append(i)
    return entries


def _signals_level_state_machine_both(
    bars: pd.DataFrame,
    *,
    symbol: str = "NIFTY",
    max_eval_bars: int = 800,
    segment: Optional[str] = None,
    lot_size: Optional[int] = None,
    log_label: Optional[str] = None,
) -> dict[str, list[int]]:
    """Evaluate causal WATCH -> ARMED -> TRIGGERED in one vectorized-feature pass for Bull & Bear."""
    if len(bars) < 25:
        return {"BULLISH": [], "BEARISH": []}

    close_s = bars["close"].astype(float)
    atr_s = _compute_atr14(bars)
    tod_rvol = _compute_tod_rvol_series(bars)
    bb_mid = close_s.rolling(20, min_periods=10).mean()
    bb_std = close_s.rolling(20, min_periods=10).std(ddof=0)
    ema20 = close_s.ewm(span=20, adjust=False).mean()
    sq_on = ((bb_mid + 2.0 * bb_std) < (ema20 + 1.5 * atr_s)) & (
        (bb_mid - 2.0 * bb_std) > (ema20 - 1.5 * atr_s)
    )
    vwap_s = _compute_session_vwap(bars)
    ema20_slope_s = ((ema20 - ema20.shift(3)) / atr_s).fillna(0.0)
    vwap_slope_s = ((vwap_s - vwap_s.shift(3)) / atr_s).fillna(0.0)
    move_3b_s = ((close_s - close_s.shift(3)).abs() / atr_s).fillna(0.0)
    bb_width_s = (
        ((bb_mid + 2.0 * bb_std) - (bb_mid - 2.0 * bb_std)) / bb_mid.clip(lower=1e-6)
    ) * 100.0
    bb_width_slope_s = (bb_width_s - bb_width_s.shift(3)).fillna(0.0)

    from analysis.technical import normalized_roc, roc_acceleration

    norm_roc_s = normalized_roc(close_s, atr_s, period=12)
    roc_acc_s = roc_acceleration(close_s, period=12)

    start_bar = max(20, len(bars) - max(60, int(max_eval_bars)))
    bull_entries: list[int] = []
    bear_entries: list[int] = []
    prev_st = None
    for i in range(start_bar, len(bars)):
        prefix = bars.iloc[max(0, i - 120) : i + 1]
        feats = {
            "status": "AVAILABLE",
            "last_close": float(close_s.iloc[i]),
            "atr_14": float(atr_s.iloc[i]),
            "kc_squeeze_on": bool(sq_on.iloc[i]) if pd.notna(sq_on.iloc[i]) else False,
            "tod_rvol": float(tod_rvol.iloc[i]),
            "ema20_slope_atr": round(float(ema20_slope_s.iloc[i]), 3),
            "vwap_slope_atr": round(float(vwap_slope_s.iloc[i]), 3),
            "move_3b_atr": round(float(move_3b_s.iloc[i]), 3),
            "normalized_roc": round(float(norm_roc_s.iloc[i]), 3),
            "roc_acceleration": round(float(roc_acc_s.iloc[i]), 3),
            "bb_width_slope_pct": round(float(bb_width_slope_s.iloc[i]), 4),
        }
        st = evaluate_symbol_stage(
            symbol,
            prefix,
            previous_state=prev_st,
            precomputed_features=feats,
            skip_normalization=True,
            segment=segment,
            lot_size=lot_size,
            log_label=log_label,
        )
        prev_st = st
        if st is not None and st.stage == "TRIGGERED":
            if st.direction == "BULLISH":
                bull_entries.append(i)
            elif st.direction == "BEARISH":
                bear_entries.append(i)
    return {"BULLISH": bull_entries, "BEARISH": bear_entries}


def _signals_level_state_machine(
    bars: pd.DataFrame,
    *,
    symbol: str = "NIFTY",
    direction: str = "BULLISH",
    max_eval_bars: int = 800,
) -> list[int]:
    """Evaluate causal WATCH -> ARMED -> TRIGGERED state machine sequentially over recent prefix."""
    both = _signals_level_state_machine_both(bars, symbol=symbol, max_eval_bars=max_eval_bars)
    return both.get(direction, [])


def _signals_smc_valid_ob_ifvg(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal SMC IFVG inversion flip entries (vectorized pre-check + causal confirmation)."""
    if len(bars) < 20:
        return []
    from analysis.market_structure import detect_fair_value_gaps, detect_inversion_fvgs

    is_bull = str(direction).upper() == "BULLISH"
    want_iv = "BULLISH_IFVG" if is_bull else "BEARISH_IFVG"
    opens = bars["open"].astype(float).values
    closes = bars["close"].astype(float).values
    entries: list[int] = []
    start_bar = max(18, len(bars) - 600)
    for i in range(start_bar, len(bars)):
        # Only a directional closing candle can flip an opposing FVG on bar i
        if is_bull and closes[i] <= opens[i]:
            continue
        if (not is_bull) and closes[i] >= opens[i]:
            continue
        win = bars.iloc[max(0, i - 30) : i + 1]
        fvgs = detect_fair_value_gaps(win)
        ifvgs = detect_inversion_fvgs(win, fvgs)
        last_idx = len(win) - 1
        if any(
            (not iv.invalidated) and iv.type == want_iv and iv.inverted_idx == last_idx
            for iv in ifvgs
        ):
            entries.append(i)
    return entries


def _signals_darvas_box_breakout(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal symmetric Darvas Box accepted breakout / breakdown entries."""
    if len(bars) < 20:
        return []
    from analysis.darvas_box import detect_darvas_box

    dir_u = "BEARISH" if str(direction).upper() == "BEARISH" else "BULLISH"
    is_bull = dir_u == "BULLISH"
    want_state = "BOX_BREAKOUT_ACCEPTED" if is_bull else "BOX_BREAKDOWN_ACCEPTED"
    opens = bars["open"].astype(float).values
    closes = bars["close"].astype(float).values
    entries: list[int] = []
    start_bar = max(18, len(bars) - 600)
    for i in range(start_bar, len(bars)):
        if is_bull and closes[i] <= opens[i]:
            continue
        if (not is_bull) and closes[i] >= opens[i]:
            continue
        win = bars.iloc[max(0, i - 35) : i + 1]
        rep = detect_darvas_box(win, direction=dir_u, symbol="BT")
        if rep.state == want_state and not rep.is_chased:
            entries.append(i)
    return entries


def _signals_three_candle_htf_ltf(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal Three-Candle (C1 Bias -> C2 Sweep/Reclaim -> C3 CISD) aligned with EMA20."""
    if len(bars) < 22:
        return []
    dir_u = "BEARISH" if str(direction).upper() == "BEARISH" else "BULLISH"
    is_bull = dir_u == "BULLISH"
    opens = bars["open"].astype(float).values
    highs = bars["high"].astype(float).values
    lows = bars["low"].astype(float).values
    closes = bars["close"].astype(float).values
    ema20 = bars["close"].astype(float).ewm(span=20, adjust=False).mean().values
    vols = bars["volume"].astype(float).values if "volume" in bars.columns else np.zeros(len(bars))

    entries: list[int] = []
    for i in range(20, len(bars)):
        prior_low = float(np.min(lows[max(0, i - 8) : i - 1]))
        prior_high = float(np.max(highs[max(0, i - 8) : i - 1]))
        avg_v = float(np.mean(vols[max(0, i - 20) : i]))
        if avg_v > 0 and vols[i] < avg_v * 1.05:
            continue
        if is_bull:
            if (
                closes[i] > ema20[i]
                and lows[i - 1] < prior_low
                and closes[i - 1] >= prior_low
                and closes[i] > max(opens[i - 1], closes[i - 1])
                and closes[i] > opens[i]
            ):
                entries.append(i)
        else:
            if (
                closes[i] < ema20[i]
                and highs[i - 1] > prior_high
                and closes[i - 1] <= prior_high
                and closes[i] < min(opens[i - 1], closes[i - 1])
                and closes[i] < opens[i]
            ):
                entries.append(i)
    return entries


def _signals_institutional_reversal_v2(
    bars: pd.DataFrame, *, direction: str = "BULLISH"
) -> list[int]:
    """Causal 3-phase Reversal V2 with structural sweep + RSI extremity + candle/CHoCH confirm."""
    if len(bars) < 28:
        return []
    from analysis.reversal_engine import analyse_reversal
    from analysis.technical import rsi

    dir_u = "BEARISH" if str(direction).upper() == "BEARISH" else "BULLISH"
    want_type = "BOTTOM_REVERSAL" if dir_u == "BULLISH" else "TOP_REVERSAL"
    close_s = bars["close"].astype(float)
    rsi_vals = rsi(close_s, period=14).to_numpy(dtype=float)
    highs = bars["high"].astype(float).values
    lows = bars["low"].astype(float).values
    opens = bars["open"].astype(float).values
    closes = bars["close"].astype(float).values
    entries: list[int] = []
    start_bar = max(26, len(bars) - 350)
    for i in range(start_bar, len(bars)):
        if not np.isfinite(rsi_vals[i]):
            continue
        if dir_u == "BULLISH":
            if rsi_vals[i] > 42.0 or (closes[i] <= opens[i] and closes[i] <= closes[i - 1]):
                continue
            if lows[i - 1] > float(np.min(lows[i - 15 : i - 1])) and lows[i] > float(
                np.min(lows[i - 15 : i])
            ):
                continue
        else:
            if rsi_vals[i] < 58.0 or (closes[i] >= opens[i] and closes[i] >= closes[i - 1]):
                continue
            if highs[i - 1] < float(np.max(highs[i - 15 : i - 1])) and highs[i] < float(
                np.max(highs[i - 15 : i])
            ):
                continue
        rep = analyse_reversal(bars.iloc[max(0, i - 35) : i + 1], symbol="BT")
        if rep.reversal_type == want_type and rep.phase3_confirmation:
            entries.append(i)
    return entries


def _signals_order_flow_multi_bar_cvd(
    bars: pd.DataFrame, *, direction: str = "BULLISH"
) -> list[int]:
    """Causal multi-bar CVD absorption/exhaustion (skips zero-volume spot frames)."""
    if len(bars) < 20 or "volume" not in bars.columns:
        return []
    vols = bars["volume"].astype(float).values
    if float(np.sum(vols)) <= 0:
        return []
    highs = bars["high"].astype(float).values
    lows = bars["low"].astype(float).values
    closes = bars["close"].astype(float).values
    if "delta" in bars.columns:
        deltas = bars["delta"].astype(float).values
    else:
        rng = np.maximum(highs - lows, 1e-6)
        clv = ((closes - lows) - (highs - closes)) / rng
        deltas = clv * vols

    is_bull = str(direction).upper() == "BULLISH"
    entries: list[int] = []
    for i in range(15, len(bars)):
        if vols[i] <= 0:
            continue
        d3 = float(np.sum(deltas[i - 2 : i + 1]))
        prev_d3 = float(np.sum(deltas[i - 5 : i - 2]))
        if is_bull:
            if (
                lows[i] <= float(np.min(lows[i - 10 : i])) * 1.001
                and closes[i] > closes[i - 1]
                and d3 > 0
                and d3 > prev_d3
            ):
                entries.append(i)
        else:
            if (
                highs[i] >= float(np.max(highs[i - 10 : i])) * 0.999
                and closes[i] < closes[i - 1]
                and d3 < 0
                and d3 < prev_d3
            ):
                entries.append(i)
    return entries


def _signals_strat_context_filtered(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal Strat 2-1-2 with close-confirmation beyond inside bar + EMA20 trend alignment."""
    if len(bars) < 20:
        return []
    is_bull = str(direction).upper() == "BULLISH"
    highs = bars["high"].astype(float).values
    lows = bars["low"].astype(float).values
    closes = bars["close"].astype(float).values
    ema20 = bars["close"].astype(float).ewm(span=20, adjust=False).mean().values
    vols = bars["volume"].astype(float).values if "volume" in bars.columns else np.zeros(len(bars))

    entries: list[int] = []
    for i in range(18, len(bars)):
        is_inside_prev1 = highs[i - 1] <= highs[i - 2] and lows[i - 1] >= lows[i - 2]
        if not is_inside_prev1:
            continue
        avg_v = float(np.mean(vols[max(0, i - 20) : i]))
        if avg_v > 0 and vols[i] < avg_v:
            continue
        if is_bull:
            if highs[i - 2] > highs[i - 3] and closes[i] > highs[i - 1] and closes[i] > ema20[i]:
                entries.append(i)
        else:
            if lows[i - 2] < lows[i - 3] and closes[i] < lows[i - 1] and closes[i] < ema20[i]:
                entries.append(i)
    return entries


def _signals_game_theory_trap_fade(bars: pd.DataFrame, *, direction: str = "BULLISH") -> list[int]:
    """Causal Game-Theory Trapped-Breakout Fade (short trapped longs / long trapped shorts)."""
    if len(bars) < 16:
        return []
    from engine.game_theory_trap import analyze_game_theory_traps

    dir_u = "BEARISH" if str(direction).upper() == "BEARISH" else "BULLISH"
    opp_dir = "BEARISH" if dir_u == "BULLISH" else "BULLISH"
    highs = bars["high"].astype(float).values
    lows = bars["low"].astype(float).values
    entries: list[int] = []
    start_bar = max(14, len(bars) - 1200)
    for i in range(start_bar, len(bars)):
        prior_h = float(np.max(highs[i - 12 : i - 1]))
        prior_l = float(np.min(lows[i - 12 : i - 1]))
        if dir_u == "BULLISH" and lows[i] >= prior_l:
            continue
        if dir_u == "BEARISH" and highs[i] <= prior_h:
            continue
        gt = analyze_game_theory_traps(
            "BT", direction=opp_dir, df_bars=bars.iloc[max(0, i - 20) : i + 1]
        )
        if gt.trap_detected and gt.fade_direction == dir_u:
            entries.append(i)
    return entries


DETECTOR_FAMILIES: dict[str, Callable[..., list[int]]] = {
    "ORB_BREAKOUT": _signals_orb_breakout,
    "SQUEEZE_BREAKOUT": _signals_squeeze_breakout,
    "GAMMA_BLAST": _signals_gamma_blast,
    "VWAP_PULLBACK": _signals_vwap_pullback,
    "FAILED_SWEEP_REVERSAL": _signals_failed_sweep_reversal,
    "LEVEL_ARMED_TRIGGER": _signals_level_state_machine,
    "SMC_VALID_OB_IFVG": _signals_smc_valid_ob_ifvg,
    "DARVAS_BOX_BREAKOUT": _signals_darvas_box_breakout,
    "THREE_CANDLE_HTF_LTF": _signals_three_candle_htf_ltf,
    "INSTITUTIONAL_REVERSAL_V2": _signals_institutional_reversal_v2,
    "ORDER_FLOW_MULTI_BAR_CVD": _signals_order_flow_multi_bar_cvd,
    "STRAT_CONTEXT_FILTERED": _signals_strat_context_filtered,
    "GAME_THEORY_TRAP_FADE": _signals_game_theory_trap_fade,
}

from engine.tournament_live_adapters import LIVE_DETECTOR_ADAPTERS as _LIVE_DETECTOR_ADAPTERS  # noqa: E402

DETECTOR_FAMILIES.update(_LIVE_DETECTOR_ADAPTERS)


def _apply_execution_delay(indices: Sequence[int], n_bars: int, delay_bars: int = 1) -> list[int]:
    shift = max(0, int(delay_bars))
    return sorted({i + shift for i in indices if 0 <= (i + shift) < (n_bars - 1)})


def _compute_mfe_mae_metrics(
    bars: pd.DataFrame,
    outcomes: list[dict[str, Any]],
    *,
    direction: str,
    risk_series: pd.Series,
) -> dict[str, Optional[float]]:
    if not outcomes:
        return {
            "mfe_median_r": None,
            "mae_median_r": None,
            "tail_loss_p05_r": None,
            "max_drawdown_r": None,
            "profit_factor": None,
        }
    high = bars["high"].to_numpy(dtype=float)
    low = bars["low"].to_numpy(dtype=float)
    close = bars["close"].to_numpy(dtype=float)
    r_arr = risk_series.to_numpy(dtype=float)
    is_short = direction == "BEARISH"

    mfes: list[float] = []
    maes: list[float] = []
    net_rs: list[float] = []
    for o in outcomes:
        ei = int(o["entry_idx"])
        xi = int(o["exit_idx"])
        unit_r = float(r_arr[ei]) if ei < len(r_arr) else 0.0
        entry_px = float(close[ei])
        net_rs.append(float(o["net_r"]))
        if unit_r <= 0 or xi <= ei:
            continue
        span_h = float(np.max(high[ei + 1 : xi + 1]))
        span_l = float(np.min(low[ei + 1 : xi + 1]))
        if is_short:
            mfes.append(max(0.0, (entry_px - span_l) / unit_r))
            maes.append(max(0.0, (span_h - entry_px) / unit_r))
        else:
            mfes.append(max(0.0, (span_h - entry_px) / unit_r))
            maes.append(max(0.0, (entry_px - span_l) / unit_r))

    gross_win = sum(r for r in net_rs if r > 0)
    gross_loss = abs(sum(r for r in net_rs if r <= 0))
    eq_curve = np.cumsum(net_rs)
    peaks = np.maximum.accumulate(np.insert(eq_curve, 0, 0.0))[1:]
    max_dd = float(np.max(peaks - eq_curve)) if len(eq_curve) > 0 else 0.0

    return {
        "mfe_median_r": round(float(np.median(mfes)), 3) if mfes else None,
        "mae_median_r": round(float(np.median(maes)), 3) if maes else None,
        "tail_loss_p05_r": round(float(np.percentile(net_rs, 5)), 3) if net_rs else None,
        "max_drawdown_r": round(max_dd, 3),
        "profit_factor": round(gross_win / max(gross_loss, 1e-6), 2) if gross_loss > 0 else None,
    }


def _session_bucket_breakdown(
    bars: pd.DataFrame, outcomes: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    if not isinstance(bars.index, pd.DatetimeIndex) or not outcomes:
        return {}
    buckets: dict[str, list[float]] = {}
    for o in outcomes:
        ei = int(o["entry_idx"])
        if ei >= len(bars):
            continue
        t = bars.index[ei].time()
        if t < datetime.strptime("10:30", "%H:%M").time():
            b_name = "OPENING_0915_1030"
        elif t < datetime.strptime("12:00", "%H:%M").time():
            b_name = "MID_MORNING_1030_1200"
        elif t < datetime.strptime("13:30", "%H:%M").time():
            b_name = "MIDDAY_1200_1330"
        else:
            b_name = "AFTERNOON_1330_1545"
        buckets.setdefault(b_name, []).append(float(o["net_r"]))
    return {
        k: {
            "trades": len(vals),
            "win_rate_pct": round(sum(1 for v in vals if v > 0) / len(vals) * 100.0, 2),
            "net_expectancy_r": round(float(np.mean(vals)), 4),
        }
        for k, vals in buckets.items()
    }


def _classify_tournament_governance(
    is_calibrated: bool,
    net_exp: Optional[float],
    *,
    oos_brier: Optional[float] = None,
    min_promote_expectancy_r: float = 0.15,
    max_promote_brier: float = 0.20,
    quarantine_floor_r: float = -0.12,
    trades: int = 0,
    deflated_sharpe_z: Optional[float] = None,
) -> str:
    """Graduated Bandit governance with statistical negative-EV quarantine override."""
    if not is_calibrated:
        return "UNCALIBRATED"
    brier_ok = oos_brier is None or float(oos_brier) < max_promote_brier
    if net_exp is not None and float(net_exp) > min_promote_expectancy_r and brier_ok:
        return "PROMOTED_SHADOW"
    if net_exp is not None and float(net_exp) <= float(quarantine_floor_r):
        return "SHADOW_QUARANTINE"
    # High-sample statistically negative expectancy (e.g., n>=200, exp<=-0.05R, DSR<=-2.5)
    if (
        net_exp is not None
        and trades >= 200
        and float(net_exp) <= -0.05
        and deflated_sharpe_z is not None
        and float(deflated_sharpe_z) <= -2.5
    ):
        return "SHADOW_QUARANTINE"
    if net_exp is not None and float(net_exp) <= 0.0:
        return "PROBATION"
    return "NEUTRAL_HOLD"


def compute_bandit_allocation_weights(detectors_map: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Compute discounted Beta/UCB + Bayesian Thompson & Deflated Sharpe weights across detectors."""
    out: dict[str, dict[str, Any]] = {}
    valid_entries = [v for v in detectors_map.values() if isinstance(v, dict)]
    n_trials = max(1, len(valid_entries))
    total_trades = max(
        1,
        sum(int(v.get("trades") or 0) for v in valid_entries),
    )
    log_total = float(np.log(max(total_trades, 2)))
    # Multiple-testing deflated Sharpe hurdle (Euler-Mascheroni approximation for max of N normals)
    euler_gamma = 0.5772156649
    if n_trials > 1:
        z_max_exp = float(
            (1.0 - euler_gamma) * np.sqrt(2.0 * np.log(n_trials))
            + euler_gamma / max(1e-6, np.sqrt(2.0 * np.log(n_trials)))
        )
    else:
        z_max_exp = 0.0

    for name, stats in detectors_map.items():
        if not isinstance(stats, dict):
            continue
        gov = str(stats.get("governance") or "UNCALIBRATED")
        trades = int(stats.get("trades") or 0)
        wins = int(stats.get("wins") or 0)
        losses = int(stats.get("losses") or 0)
        net_e = (
            float(stats.get("net_expectancy_r") or 0.0)
            if stats.get("net_expectancy_r") is not None
            else 0.0
        )
        # Beta posterior with symmetric weak prior (2, 2) + bounded UCB + conservative lower quantile
        alpha = 2.0 + max(0, wins)
        beta_p = 2.0 + max(0, losses)
        wr_post = alpha / (alpha + beta_p)
        post_std = float(
            np.sqrt((alpha * beta_p) / (((alpha + beta_p) ** 2) * (alpha + beta_p + 1.0)))
        )
        ucb = wr_post + float(np.sqrt(0.5 * log_total / max(1, trades + 2)))
        # True Bailey-Lopez de Prado DSR-L/DSR-LS when per-trade return series exists; else t-stat hurdle
        _ret_series = stats.get("returns")
        dsr_prob: Optional[float] = None
        if isinstance(_ret_series, (list, tuple)) and len(_ret_series) >= 20:
            from engine.statistical_governance import compute_deflated_sharpe_ratio

            _dsr_res = compute_deflated_sharpe_ratio(_ret_series, n_trials=n_trials)
            if _dsr_res.dsr_probability is not None:
                dsr_prob = round(float(_dsr_res.dsr_probability), 4)
            dsr_z = (
                round(float(_dsr_res.z_stat), 4)
                if _dsr_res.z_stat is not None
                else round((net_e * float(np.sqrt(max(1, trades)))) - z_max_exp, 4)
            )
            dsr_method = "BAILEY_LDP_DSR"
        else:
            t_stat = net_e * float(np.sqrt(max(1, trades)))
            dsr_z = round(t_stat - z_max_exp, 4)
            dsr_method = "APPROX_TSTAT_HURDLE"

        stat_negative_quarantine = (
            trades >= 200
            and net_e <= -0.05
            and ((dsr_prob is not None and dsr_prob < 0.05) or (dsr_z <= -2.5))
        )
        if gov == "SHADOW_QUARANTINE" or stat_negative_quarantine:
            weight = 0.0
            stage = "SHADOW_QUARANTINE"
        elif gov == "PROMOTED_SHADOW":
            weight = round(min(1.25, max(1.0, 1.0 + net_e)), 3)
            stage = "PROMOTED_CORE"
        elif gov == "NEUTRAL_HOLD":
            weight = 1.0
            stage = "ACTIVE"
        elif gov == "PROBATION":
            weight = round(min(0.60, max(0.25, 0.45 + net_e)), 3)
            stage = "PROBATION"
        else:
            weight = 1.0
            stage = "INCUBATION"
        out[name] = {
            "bandit_weight": weight,
            "bandit_stage": stage,
            "ucb_score": round(ucb + net_e, 4),
            "thompson_posterior_mean": round(wr_post, 4),
            "thompson_posterior_std": round(post_std, 4),
            "deflated_sharpe_z": dsr_z,
            "dsr_probability": dsr_prob,
            "dsr_method": dsr_method,
        }
    return out


def compute_contextual_strategy_weights(
    prior_weights: dict[str, float],
    *,
    report: Optional[dict[str, Any]] = None,
    min_calibrated_trades: int = 30,
) -> dict[str, float]:
    """Blend regime priors with empirical Beta-posterior tournament performance when calibrated."""
    rep = report if isinstance(report, dict) else load_tournament_report()
    det_map = rep.get("detectors") or {}
    if not isinstance(det_map, dict) or not det_map:
        return dict(prior_weights)

    family_map = {
        "trend": ("ORB_BREAKOUT", "DARVAS_BOX_BREAKOUT", "VWAP_PULLBACK"),
        "momentum": ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "LEVEL_ARMED_TRIGGER"),
        "mean_rev": ("FAILED_SWEEP_REVERSAL", "SMC_VALID_OB_IFVG", "GAME_THEORY_TRAP_FADE"),
        "volatility": ("SQUEEZE_BREAKOUT", "GAMMA_BLAST"),
        "statistical": ("ORDER_FLOW_MULTI_BAR_CVD", "STRAT_CONTEXT_FILTERED"),
    }
    blended: dict[str, float] = {}
    for bucket, base_w in prior_weights.items():
        fams = family_map.get(bucket, ())
        mults: list[float] = []
        for f_name in fams:
            st = det_map.get(f_name)
            if not isinstance(st, dict):
                continue
            tr = int(st.get("trades") or 0)
            wins = int(st.get("wins") or 0)
            losses = int(st.get("losses") or 0)
            if tr >= min_calibrated_trades and wins >= 5 and losses >= 5:
                net_e = float(st.get("net_expectancy_r") or 0.0)
                dsr_p = st.get("dsr_probability")
                # Only boost above 1.0x when DSR >= 0.95; allow conservative <= 1.0x dampening on negative EV
                if net_e > 0.0 and (dsr_p is None or float(dsr_p) < 0.95):
                    mults.append(1.0)
                else:
                    mults.append(max(0.5, min(1.5, 1.0 + net_e)))
        emp_mult = (sum(mults) / len(mults)) if mults else 1.0
        blended[bucket] = max(0.05, float(base_w) * emp_mult)

    tot = sum(blended.values()) or 1.0
    return {k: round(v / tot, 4) for k, v in blended.items()}


def run_detector_tournament(
    bars_by_symbol: dict[str, pd.DataFrame],
    *,
    detectors: Optional[Sequence[str]] = None,
    horizon_bars: int = 12,
    embargo_bars: int = 12,
    delay_bars: int = 1,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    slippage_bps: float = 8.0,
    risk_mode: str = "ATR_5M",
    collect_meta_samples: bool = False,
    breakeven_trigger_r: Optional[float] = None,
    trail_lock_r: float = 0.0,
    option_chain_snapshots_by_symbol: Optional[dict[str, pd.DataFrame]] = None,
    prepared_signals: Optional[dict[tuple[str, str, str], list[int]]] = None,
) -> dict[str, Any]:
    """
    Run Purged Walk-Forward Ablation Tournament across Index & Top Stock F&O symbols.

    Returns calibrated vs UNCALIBRATED telemetry, MFE/MAE, session-window segmentation,
    and TOD-RVOL + VWAP filter ablation results net of Apr-2026 statutory charges.
    """
    selected_detectors = list(detectors) if detectors else list(DETECTOR_FAMILIES.keys())
    detector_reports: dict[str, Any] = {}
    meta_samples: list[dict[str, Any]] = []

    # Pre-index aligned option-chain context ONCE per symbol before detector loop
    chain_ctx_cache: dict[
        str, tuple[Optional[np.ndarray], list[tuple[int, float, float, float, float, float]]]
    ] = {}
    if collect_meta_samples and option_chain_snapshots_by_symbol:
        from market.instruments import canonical_symbol as _canon_sym_ctx

        for _sym_k in bars_by_symbol.keys():
            _cu = _canon_sym_ctx(_sym_k).upper()
            _ch_df = option_chain_snapshots_by_symbol.get(_cu)
            if _ch_df is None:
                _ch_df = option_chain_snapshots_by_symbol.get(_sym_k.upper())
            if _ch_df is None or _ch_df.empty or "timestamp" not in _ch_df.columns:
                continue
            _uniq_ts = np.sort(_ch_df["timestamp"].unique())
            _kept_ts: list[int] = []
            for _tv in _uniq_ts:
                _ti = int(_tv)
                if not _kept_ts or (_ti - _kept_ts[-1]) >= 270_000:
                    _kept_ts.append(_ti)
            _thinned_ch = _ch_df[_ch_df["timestamp"].isin(_kept_ts)]
            _rows: list[tuple[int, float, float, float, float, float]] = []
            for _tsv, _cg in _thinned_ch.groupby("timestamp", sort=True):
                _ce = _cg[_cg["option_type"] == "CE"]
                _pe = _cg[_cg["option_type"] == "PE"]
                _sp = float(_cg["spot"].iloc[0]) if "spot" in _cg.columns else 0.0
                _iv_m = (
                    float(_cg["iv"].dropna().median())
                    if "iv" in _cg.columns and _cg["iv"].notna().any()
                    else 15.0
                )
                _cgex = (
                    (_ce["gamma"].fillna(0.0) * _ce["oi"].fillna(0.0)).abs().sum()
                    if not _ce.empty and "gamma" in _ce.columns
                    else 0.0
                )
                _pgex = (
                    (_pe["gamma"].fillna(0.0) * _pe["oi"].fillna(0.0)).abs().sum()
                    if not _pe.empty and "gamma" in _pe.columns
                    else 0.0
                )
                _gex_s = 1.0 if _cgex >= _pgex else -1.0
                _pcr = (
                    float(_pe["oi"].sum() / max(1, _ce["oi"].sum()))
                    if not _ce.empty and not _pe.empty
                    else 1.0
                )
                _sk = 0.0
                if "delta" in _ce.columns and "delta" in _pe.columns:
                    _c25 = _ce[(_ce["delta"].abs() >= 0.18) & (_ce["delta"].abs() <= 0.32)]
                    _p25 = _pe[(_pe["delta"].abs() >= 0.18) & (_pe["delta"].abs() <= 0.32)]
                    if (
                        not _c25.empty
                        and not _p25.empty
                        and _c25["iv"].notna().any()
                        and _p25["iv"].notna().any()
                    ):
                        _sk = float(_p25["iv"].median() - _c25["iv"].median())
                from market.ohlcv_utils import ensure_tz_naive_ts

                _t_ns = int(
                    ensure_tz_naive_ts(
                        pd.to_datetime(int(_tsv), unit="ms", utc=True),
                        tz_convert="Asia/Kolkata",
                    ).value
                )
                _rows.append((_t_ns, _sp, _iv_m, _gex_s, _pcr, _sk))
            if _rows:
                chain_ctx_cache[_sym_k] = (np.array([r[0] for r in _rows], dtype=np.int64), _rows)

    sig_cache: dict[tuple[str, str, str], list[int]] = (
        prepared_signals if prepared_signals is not None else {}
    )

    # Pre-compute normalized frames & indicator arrays ONCE per symbol across all detectors
    from analysis.technical import choppiness_index
    from market.instruments import get_fno_lot_size

    try:
        from market.instruments import COMMODITY_SYMBOLS as commodity_symbols
    except Exception:
        commodity_symbols = ("CRUDEOIL", "NATURALGAS", "GOLD", "SILVER", "COPPER")

    sym_prep: dict[str, dict[str, Any]] = {}
    for sym, raw_df in bars_by_symbol.items():
        if raw_df is None or len(raw_df) < 60:
            continue
        df = raw_df.copy()
        df.columns = [str(c).lower() for c in df.columns]
        if not {"open", "high", "low", "close"}.issubset(df.columns):
            continue
        if "volume" not in df.columns:
            df["volume"] = 0.0
        df = df.sort_index()

        atr_s = _compute_atr14(df)
        tod_rvol = _compute_tod_rvol_series(df)
        vwap_s = _compute_session_vwap(df)
        close_s = df["close"].astype(float)
        ema20_s = close_s.ewm(span=20, adjust=False).mean()
        ema20_slope_s = ((ema20_s - ema20_s.shift(3)) / atr_s).fillna(0.0)
        chop_s = choppiness_index(df, period=14)

        if str(risk_mode).upper() == "STRUCTURAL_SWING":
            risk_s = np.maximum(atr_s * 2.5, close_s * 0.0022)
        elif str(risk_mode).upper() == "STRUCTURAL_SCALP":
            risk_s = np.maximum(atr_s * 2.0, close_s * 0.0018)
        else:
            risk_s = atr_s

        if collect_meta_samples:
            from engine.feature_bus import compute_causal_bar_microstructure

            _m_arrs = compute_causal_bar_microstructure(df, atr_series=atr_s)
            _htf_diff_arr = _m_arrs["htf_ema_diff_atr"]
            _er12_arr = _m_arrs["er_12"]
            _adx_arr = _m_arrs["adx_14"]
            _rv20_arr = _m_arrs["rv_20"]
            _ofi_arr = _m_arrs["ofi_bar"]
            _vpin_arr = _m_arrs["vpin_bar"]
            _chop_arr = chop_s.to_numpy(dtype=float)
            _atr_pct_arr = _m_arrs["atr_pct"]
            _chain_ts_arr, _chain_ctx_rows = chain_ctx_cache.get(sym, (None, []))
        else:
            _htf_diff_arr = _er12_arr = _adx_arr = _rv20_arr = _ofi_arr = _vpin_arr = _chop_arr = (
                _atr_pct_arr
            ) = None
            _chain_ts_arr, _chain_ctx_rows = None, []

        is_idx = sym.upper() in ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY", "FINNIFTY", "BANKEX")
        is_comm = sym.upper() in commodity_symbols
        try:
            eval_qty = max(1, int(get_fno_lot_size(sym) or 1))
        except Exception:
            eval_qty = 1

        sym_prep[sym] = {
            "df": df,
            "tod_rvol": tod_rvol,
            "vwap_s": vwap_s,
            "close_s": close_s,
            "ema20_slope_s": ema20_slope_s,
            "chop_s": chop_s,
            "risk_s": risk_s,
            "asset_cls": "INDEX" if is_idx else ("COMMODITY" if is_comm else "STOCK_FNO"),
            "replay_seg": "COMMODITY" if is_comm else "FUTURES",
            "eval_qty": eval_qty,
            "htf_diff": _htf_diff_arr,
            "er12": _er12_arr,
            "adx": _adx_arr,
            "rv20": _rv20_arr,
            "ofi": _ofi_arr,
            "vpin": _vpin_arr,
            "chop": _chop_arr,
            "atr_pct": _atr_pct_arr,
            "chain_ts": _chain_ts_arr,
            "chain_ctx": _chain_ctx_rows,
        }

    for det_name in selected_detectors:
        gen_fn = DETECTOR_FAMILIES.get(det_name)
        if gen_fn is None:
            continue

        agg_oos_r: list[float] = []
        agg_filtered_r: list[float] = []
        agg_oos_wins = 0
        agg_oos_losses = 0
        ablation_improved_votes = 0
        ablation_calibrated_pairs = 0
        per_asset_class: dict[str, list[float]] = {"INDEX": [], "STOCK_FNO": [], "COMMODITY": []}
        per_direction: dict[str, list[float]] = {"BULLISH": [], "BEARISH": []}
        per_session: dict[str, list[float]] = {}
        mfe_samples: list[float] = []
        mae_samples: list[float] = []

        for sym, sp_d in sym_prep.items():
            df = sp_d["df"]
            tod_rvol = sp_d["tod_rvol"]
            vwap_s = sp_d["vwap_s"]
            close_s = sp_d["close_s"]
            ema20_slope_s = sp_d["ema20_slope_s"]
            chop_s = sp_d["chop_s"]
            risk_s = sp_d["risk_s"]
            asset_cls = sp_d["asset_cls"]
            replay_seg = sp_d["replay_seg"]
            eval_qty = sp_d["eval_qty"]
            _htf_diff_arr = sp_d["htf_diff"]
            _er12_arr = sp_d["er12"]
            _adx_arr = sp_d["adx"]
            _rv20_arr = sp_d["rv20"]
            _ofi_arr = sp_d["ofi"]
            _vpin_arr = sp_d["vpin"]
            _chop_arr = sp_d["chop"]
            _atr_pct_arr = sp_d["atr_pct"]
            _chain_ts_arr = sp_d["chain_ts"]
            _chain_ctx_rows = sp_d["chain_ctx"]

            if det_name == "LEVEL_ARMED_TRIGGER" and (det_name, sym, "BULLISH") not in sig_cache:
                lsm_both = _signals_level_state_machine_both(df, symbol=sym)
                sig_cache[(det_name, sym, "BULLISH")] = lsm_both.get("BULLISH", [])
                sig_cache[(det_name, sym, "BEARISH")] = lsm_both.get("BEARISH", [])

            for dir_label in ("BULLISH", "BEARISH"):
                c_key = (det_name, sym, dir_label)
                if c_key in sig_cache:
                    raw_entries = sig_cache[c_key]
                else:
                    raw_entries = gen_fn(df, direction=dir_label)
                    sig_cache[c_key] = raw_entries

                delayed_entries = _apply_execution_delay(
                    raw_entries, len(df), delay_bars=delay_bars
                )
                if not delayed_entries:
                    continue

                # Enriched causal regime + TOD-RVOL + VWAP + CHOP ablation filter:
                # Avoid severe chop (CHOP >= 61.8) and midday chop without strong volume+slope impulse
                def _passes_causal_regime(idx_pos: int) -> bool:
                    rv_val = float(tod_rvol.iloc[idx_pos])
                    if not math.isfinite(rv_val) or rv_val < 1.25:
                        return False
                    if dir_label == "BULLISH" and float(close_s.iloc[idx_pos]) < float(
                        vwap_s.iloc[idx_pos]
                    ):
                        return False
                    if dir_label == "BEARISH" and float(close_s.iloc[idx_pos]) > float(
                        vwap_s.iloc[idx_pos]
                    ):
                        return False
                    chop_val = float(chop_s.iloc[idx_pos])
                    if math.isfinite(chop_val) and chop_val >= 61.8:
                        return False
                    if isinstance(df.index, pd.DatetimeIndex):
                        t_bar = df.index[idx_pos].time()
                        is_midday = (
                            datetime.strptime("12:00", "%H:%M").time()
                            <= t_bar
                            < datetime.strptime("13:30", "%H:%M").time()
                        )
                        if is_midday and (
                            rv_val < 1.50 or abs(float(ema20_slope_s.iloc[idx_pos])) < 0.04
                        ):
                            return False
                    return True

                filtered_raw = [idx for idx in raw_entries if _passes_causal_regime(idx)]
                delayed_filtered = _apply_execution_delay(
                    filtered_raw, len(df), delay_bars=delay_bars
                )

                ablation = run_detector_ablation_comparison(
                    df,
                    delayed_entries,
                    delayed_filtered,
                    direction=dir_label,
                    horizon_bars=horizon_bars,
                    pt_r=pt_r,
                    sl_r=sl_r,
                    segment=replay_seg,
                    slippage_bps=slippage_bps,
                    quantity=eval_qty,
                )
                if ablation.get("status") == "CALIBRATED":
                    ablation_calibrated_pairs += 1
                    if ablation.get("improved"):
                        ablation_improved_votes += 1

                # Purged walk-forward evaluation on causal delayed baseline & filtered OOS outcomes
                wf = purged_walk_forward_score(
                    df,
                    delayed_entries,
                    direction=dir_label,
                    n_folds=3,
                    horizon_bars=horizon_bars,
                    embargo_bars=embargo_bars,
                    pt_r=pt_r,
                    sl_r=sl_r,
                    risk_series=risk_s,
                    segment=replay_seg,
                    slippage_bps=slippage_bps,
                    quantity=eval_qty,
                    breakeven_trigger_r=breakeven_trigger_r,
                    trail_lock_r=trail_lock_r,
                )
                wf_filt = (
                    purged_walk_forward_score(
                        df,
                        delayed_filtered,
                        direction=dir_label,
                        n_folds=3,
                        horizon_bars=horizon_bars,
                        embargo_bars=embargo_bars,
                        pt_r=pt_r,
                        sl_r=sl_r,
                        risk_series=risk_s,
                        segment=replay_seg,
                        slippage_bps=slippage_bps,
                        quantity=eval_qty,
                        breakeven_trigger_r=breakeven_trigger_r,
                        trail_lock_r=trail_lock_r,
                    )
                    if delayed_filtered
                    else {"heldout_trades": 0, "heldout_expectancy_r": None, "outcomes": []}
                )
                if wf_filt.get("outcomes"):
                    agg_filtered_r.extend(float(o["net_r"]) for o in wf_filt["outcomes"])

                oos_outcomes = wf.get("outcomes", [])
                r_list = [float(o["net_r"]) for o in oos_outcomes]
                if wf.get("heldout_trades", 0) > 0:
                    agg_oos_wins += int(wf.get("heldout_wins", 0))
                    agg_oos_losses += int(wf.get("heldout_losses", 0))
                agg_oos_r.extend(r_list)
                per_asset_class[asset_cls].extend(r_list)
                per_direction[dir_label].extend(r_list)

                mfe_mae = _compute_mfe_mae_metrics(
                    df, oos_outcomes, direction=dir_label, risk_series=risk_s
                )
                if mfe_mae["mfe_median_r"] is not None:
                    mfe_samples.append(float(mfe_mae["mfe_median_r"]))
                if mfe_mae["mae_median_r"] is not None:
                    mae_samples.append(float(mfe_mae["mae_median_r"]))

                if isinstance(df.index, pd.DatetimeIndex) and oos_outcomes:
                    for o_row in oos_outcomes:
                        _ei_s = int(o_row["entry_idx"])
                        if 0 <= _ei_s < len(df.index):
                            _tb_s = df.index[_ei_s].time()
                            _hm_s = _tb_s.hour * 100 + _tb_s.minute
                            if _hm_s < 1030:
                                _bk_s = "OPEN_0915_1030"
                            elif _hm_s < 1300:
                                _bk_s = "MID_1030_1300"
                            else:
                                _bk_s = "PM_1300_CLOSE"
                            per_session.setdefault(_bk_s, []).append(float(o_row["net_r"]))

                outcomes = oos_outcomes

                if collect_meta_samples and outcomes:
                    high_arr = df["high"].to_numpy(dtype=float)
                    low_arr = df["low"].to_numpy(dtype=float)
                    open_arr = (
                        df["open"].to_numpy(dtype=float)
                        if "open" in df.columns
                        else close_s.to_numpy(dtype=float)
                    )
                    vol_arr = df["volume"].to_numpy(dtype=float)
                    vwap_arr = vwap_s.to_numpy(dtype=float)
                    close_arr = close_s.to_numpy(dtype=float)
                    tr_arr = high_arr - low_arr
                    is_short = dir_label == "BEARISH"
                    for o in outcomes:
                        ei = int(o["entry_idx"])
                        xi = int(o["exit_idx"])
                        sig_i = max(0, ei - max(0, int(delay_bars)))
                        unit_r = float(atr_s.iloc[sig_i]) if sig_i < len(atr_s) else 1.0
                        trade_r = float(risk_s.iloc[sig_i]) if sig_i < len(risk_s) else unit_r
                        entry_px = float(close_s.iloc[ei])
                        mfe_v = 0.0
                        mae_v = 0.0
                        if trade_r > 0 and xi > ei:
                            span_h = float(np.max(high_arr[ei + 1 : xi + 1]))
                            span_l = float(np.min(low_arr[ei + 1 : xi + 1]))
                            if is_short:
                                mfe_v = max(0.0, (entry_px - span_l) / trade_r)
                                mae_v = max(0.0, (span_h - entry_px) / trade_r)
                            else:
                                mfe_v = max(0.0, (span_h - entry_px) / trade_r)
                                mae_v = max(0.0, (entry_px - span_l) / trade_r)

                        trig_ts = (
                            df.index[sig_i].isoformat()
                            if isinstance(df.index, pd.DatetimeIndex)
                            else str(sig_i)
                        )
                        ext_atr = abs(float(close_arr[sig_i]) - float(vwap_arr[sig_i])) / max(
                            1e-6, unit_r
                        )
                        win_start = max(0, sig_i - 19)
                        lvl_ref = (
                            float(np.min(low_arr[win_start:sig_i]))
                            if is_short and sig_i > win_start
                            else (
                                float(np.max(high_arr[win_start:sig_i]))
                                if sig_i > win_start
                                else float(close_arr[sig_i])
                            )
                        )
                        dist_lvl_atr = abs(float(close_arr[sig_i]) - lvl_ref) / max(1e-6, unit_r)
                        sq_bars = 0
                        for kb in range(sig_i, max(-1, sig_i - 12), -1):
                            if tr_arr[kb] < (0.85 * unit_r):
                                sq_bars += 1
                            else:
                                break
                        cvd_start = max(0, sig_i - 2)
                        v_mean_20 = max(1.0, float(np.mean(vol_arr[win_start : sig_i + 1])))
                        signed_v = np.where(
                            close_arr[cvd_start : sig_i + 1] >= open_arr[cvd_start : sig_i + 1],
                            vol_arr[cvd_start : sig_i + 1],
                            -vol_arr[cvd_start : sig_i + 1],
                        )
                        cvd_slope = float(np.sum(signed_v)) / (3.0 * v_mean_20)
                        vw_start = max(0, sig_i - 11)
                        pct_above_vw = float(
                            np.mean(
                                close_arr[vw_start : sig_i + 1] > vwap_arr[vw_start : sig_i + 1]
                            )
                            * 100.0
                        )
                        sb_num = 2.0
                        if isinstance(df.index, pd.DatetimeIndex):
                            tt = df.index[sig_i].time()
                            if tt.hour == 9 or (tt.hour == 10 and tt.minute < 15):
                                sb_num = 1.0
                            elif tt.hour == 10 or (tt.hour == 11 and tt.minute < 30):
                                sb_num = 2.0
                            elif tt.hour < 13 or (tt.hour == 13 and tt.minute < 15):
                                sb_num = 3.0
                            elif tt.hour < 15 or (tt.hour == 15 and tt.minute < 15):
                                sb_num = 4.0
                            else:
                                sb_num = 5.0
                        _sign_d = -1.0 if is_short else 1.0
                        _ret3_atr = (
                            float(
                                (close_arr[sig_i] - close_arr[max(0, sig_i - 3)])
                                / max(1e-6, unit_r)
                            )
                            * _sign_d
                        )
                        _adx_v = float(_adx_arr[sig_i])
                        _chop_v = float(_chop_arr[sig_i])
                        _er_v = float(_er12_arr[sig_i])
                        _htf_v = float(_htf_diff_arr[sig_i]) * _sign_d
                        _rv_v = float(_rv20_arr[sig_i])
                        _ofi_v = float(_ofi_arr[sig_i]) * _sign_d
                        _vpin_v = float(_vpin_arr[sig_i])
                        _iv_v = _rv_v
                        _vrp_v = 0.0
                        _gex_num_v = 0.0
                        _pcr_v = 1.0
                        _sk_v = 0.0
                        _dte_v: Optional[float] = None
                        try:
                            if isinstance(df.index, pd.DatetimeIndex):
                                _bar_dt = df.index[sig_i]
                                _bar_date = (
                                    _bar_dt.tz_convert("Asia/Kolkata").date()
                                    if _bar_dt.tzinfo is not None
                                    else _bar_dt.date()
                                )
                                from market.rule_schedule import (
                                    monthly_expiry as _rs_monthly,
                                    weekly_expiry as _rs_weekly,
                                )
                                from config.constants import FNO_INDEX_ROOTS as _IDX_ROOTS

                                _sym_u = str(sym).upper().strip()
                                _exch_u = "BSE" if _sym_u in ("SENSEX", "BANKEX") else "NSE"
                                if _sym_u in ("NIFTY", "SENSEX"):
                                    _cand_exp = _rs_weekly(
                                        _bar_date, symbol=_sym_u, exchange=_exch_u
                                    )
                                elif _sym_u in _IDX_ROOTS:
                                    _cand_exp = _rs_monthly(
                                        _bar_date, symbol=_sym_u, exchange=_exch_u
                                    )
                                else:
                                    _cand_exp = _rs_monthly(_bar_date, exchange=_exch_u)
                                if _cand_exp is not None:
                                    _dte_v = float(max(0, (_cand_exp - _bar_date).days))
                        except Exception:
                            _dte_v = None
                        if _chain_ts_arr is not None and isinstance(df.index, pd.DatetimeIndex):
                            from market.ohlcv_utils import ensure_tz_naive_ts as _naive_ts

                            _bar_ns = int(
                                _naive_ts(df.index[sig_i], tz_convert="Asia/Kolkata").value
                            )
                            _ci = int(np.searchsorted(_chain_ts_arr, _bar_ns, side="right")) - 1
                            if (
                                0 <= _ci < len(_chain_ctx_rows)
                                and abs(_bar_ns - int(_chain_ts_arr[_ci])) <= 3_600_000_000_000
                            ):
                                _, _, _iv_v, _gex_num_v, _pcr_v, _sk_v = _chain_ctx_rows[_ci]
                                _vrp_v = _iv_v - _rv_v
                        meta_samples.append(
                            {
                                "trigger_time": trig_ts,
                                "symbol": sym,
                                "detector": det_name,
                                "direction": dir_label,
                                "regime": "TREND"
                                if (_chop_v <= 52.0 and _adx_v >= 20.0)
                                else ("CHOP" if _chop_v >= 60.0 else "BALANCED"),
                                "features": {
                                    "dist_to_level_atr": round(dist_lvl_atr, 4),
                                    "extension_from_vwap_atr": round(float(ext_atr), 4),
                                    "squeeze_duration_bars": float(sq_bars),
                                    "tod_rvol": round(float(tod_rvol.iloc[sig_i]), 4),
                                    "constituent_lead_impulse": round(_ret3_atr, 4),
                                    "index_ad_ratio": round(1.0 + 0.4 * float(np.tanh(_htf_v)), 4),
                                    "pct_above_vwap": round(pct_above_vw, 2),
                                    "delta_cvd_slope": round(cvd_slope * _sign_d, 4),
                                    # Keep unavailable replay features honest None (never duplicate/alias!)
                                    "obi_5_persistence": None,
                                    "spread_bps": float(slippage_bps)
                                    if slippage_bps and slippage_bps > 0
                                    else None,
                                    "net_gex_regime_num": float(_gex_num_v)
                                    if _chain_ts_arr is not None
                                    else None,
                                    "dist_to_gamma_flip_pct": None,
                                    "pcr_change": round(_pcr_v - 1.0, 4)
                                    if _chain_ts_arr is not None
                                    else None,
                                    "futures_basis_bps": None,
                                    "dte": _dte_v,
                                    "iv_atm": round(_iv_v, 3),
                                    "vrp": round(_vrp_v, 3) if _chain_ts_arr is not None else None,
                                    "session_bucket_num": sb_num,
                                    "is_event_window": None,
                                    "ofi_imbalance": round(_ofi_v, 4),
                                    "vpin_toxicity": round(_vpin_v, 4),
                                    "charm_decay_pressure": (
                                        round(1.0 / max(1.0, _dte_v), 4)
                                        if _dte_v is not None
                                        else None
                                    ),
                                    "iv_skew_25d": round(_sk_v, 4)
                                    if _chain_ts_arr is not None
                                    else None,
                                    "adx_14": round(_adx_v, 2),
                                    "chop_14": round(_chop_v, 2),
                                    "er_12": round(_er_v, 4),
                                    "htf_ema_diff_atr": round(_htf_v, 4),
                                },
                                "net_r": round(float(o["net_r"]), 4),
                                "mae_r": round(float(mae_v), 4),
                                "mfe_r": round(float(mfe_v), 4),
                            }
                        )

        total_trades = len(agg_oos_r)
        wins = sum(1 for r in agg_oos_r if r > 0)
        losses = sum(1 for r in agg_oos_r if r <= 0)
        # Strict SAFETY_CONTRACTS.md calibration rule: >= 30 trades AND non-zero losses
        is_calibrated = total_trades >= 30 and losses > 0
        net_exp = round(float(np.mean(agg_oos_r)), 4) if total_trades > 0 else None
        win_rate = round((wins / total_trades) * 100.0, 2) if total_trades > 0 else None

        governance = _classify_tournament_governance(is_calibrated, net_exp)

        filt_trades = len(agg_filtered_r)
        filt_wins = sum(1 for r in agg_filtered_r if r > 0)
        filt_exp = round(float(np.mean(agg_filtered_r)), 4) if filt_trades > 0 else None
        filt_wr = round((filt_wins / filt_trades) * 100.0, 2) if filt_trades > 0 else None

        detector_reports[det_name] = {
            "status": "CALIBRATED" if is_calibrated else "UNCALIBRATED",
            "governance": governance,
            "trades": total_trades,
            "wins": wins,
            "losses": losses,
            "win_rate_pct": win_rate,
            "net_expectancy_r": net_exp,
            "filtered_trades": filt_trades,
            "filtered_win_rate_pct": filt_wr,
            "filtered_net_expectancy_r": filt_exp,
            "mfe_median_r": round(float(np.mean(mfe_samples)), 3) if mfe_samples else None,
            "mae_median_r": round(float(np.mean(mae_samples)), 3) if mae_samples else None,
            "tail_loss_p05_r": round(float(np.percentile(agg_oos_r, 5)), 3) if agg_oos_r else None,
            "returns": [round(float(r), 5) for r in agg_oos_r],
            "ablation_calibrated_pairs": ablation_calibrated_pairs,
            "ablation_improved_pairs": ablation_improved_votes,
            "by_asset_class": {
                k: {
                    "trades": len(v),
                    "net_expectancy_r": round(float(np.mean(v)), 4) if v else None,
                }
                for k, v in per_asset_class.items()
            },
            "by_direction": {
                k: {
                    "trades": len(v),
                    "net_expectancy_r": round(float(np.mean(v)), 4) if v else None,
                }
                for k, v in per_direction.items()
            },
            "by_session_window": {
                k: {
                    "trades": len(v),
                    "net_expectancy_r": round(float(np.mean(v)), 4) if v else None,
                }
                for k, v in per_session.items()
            },
        }

    out = {
        "provenance": "RESEARCH_ONLY_PURGED_WALK_FORWARD",
        "risk_mode": risk_mode,
        "generated_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        "symbols_evaluated": sorted(bars_by_symbol.keys()),
        "delay_bars": delay_bars,
        "slippage_bps": slippage_bps,
        "detectors": detector_reports,
    }
    if collect_meta_samples:
        out["meta_samples"] = meta_samples
    return out


def _evaluate_option_atm_proxy_for_bars(
    bars_by_symbol: dict[str, pd.DataFrame],
    *,
    detectors: Optional[Sequence[str]] = None,
    expired_option_bars_by_symbol: Optional[dict[str, pd.DataFrame]] = None,
    horizon_bars: int = 24,
    delay_bars: int = 1,
    prepared_signals: Optional[dict[tuple[str, str, str], list[int]]] = None,
) -> dict[str, Any]:
    """Evaluate detectors using Option premium economics (authentic option tape or Delta+Gamma+Charm proxy)."""
    from engine.options_replay import (
        evaluate_option_greek_barrier_outcomes,
        load_warehouse_option_bars_batch,
    )
    from market.instruments import get_fno_lot_size

    selected = list(detectors) if detectors else list(DETECTOR_FAMILIES.keys())
    det_map: dict[str, Any] = {}
    used_real_tape = False
    used_proxy = False
    symbol_provenance: dict[str, str] = {}

    # Resolve option bars ONCE in a single batch pass across symbols
    resolved_opt_by_sym: dict[str, Optional[pd.DataFrame]] = {}
    batch_lookup: list[str] = []
    for sym in bars_by_symbol:
        explicit = (expired_option_bars_by_symbol or {}).get(sym)
        if explicit is not None and len(explicit) >= 30:
            resolved_opt_by_sym[sym] = explicit
        elif expired_option_bars_by_symbol is not None and sym in expired_option_bars_by_symbol:
            resolved_opt_by_sym[sym] = None
        else:
            batch_lookup.append(sym)
    if batch_lookup:
        batch_bars = load_warehouse_option_bars_batch(batch_lookup, min_bars=30)
        for sym in batch_lookup:
            wh_opt_df = batch_bars.get(sym.upper().strip())
            resolved_opt_by_sym[sym] = (
                wh_opt_df if (wh_opt_df is not None and len(wh_opt_df) >= 30) else None
            )

    for det_name in selected:
        gen_fn = DETECTOR_FAMILIES.get(det_name)
        if gen_fn is None:
            continue
        r_all: list[float] = []

        for sym, raw_df in bars_by_symbol.items():
            if raw_df is None or len(raw_df) < 60:
                continue
            df = raw_df.copy()
            df.columns = [str(c).lower() for c in df.columns]
            if not {"open", "high", "low", "close"}.issubset(df.columns):
                continue
            if "volume" not in df.columns:
                df["volume"] = 0.0
            df = df.sort_index()
            try:
                eval_qty = max(1, int(get_fno_lot_size(sym) or 1))
            except Exception:
                eval_qty = 1

            opt_df = resolved_opt_by_sym.get(sym)

            if opt_df is not None and len(opt_df) >= 30:
                used_real_tape = True
                symbol_provenance[sym] = str(
                    opt_df.attrs.get("provenance") or "EXPIRED_OPTION_TAPE"
                )
                lsm_spot = (
                    _signals_level_state_machine_both(df, symbol=sym)
                    if det_name == "LEVEL_ARMED_TRIGGER"
                    else None
                )
                # Detect overlapping timeline between underlying spot bars & option bars so spot breakouts
                # drive option contract replay cleanly rather than running spot detectors on a decaying PE.
                has_dt_idx = isinstance(df.index, pd.DatetimeIndex) and isinstance(
                    opt_df.index, pd.DatetimeIndex
                )
                overlap_bars = len(df.index.intersection(opt_df.index)) if has_dt_idx else 0
                opt_contract_u = str(opt_df.attrs.get("contract_symbol") or "").upper()
                if overlap_bars >= 20 and len(df) >= 60:
                    opt_ts = opt_df.index.to_numpy(dtype="datetime64[ns]").view("int64")
                    df_ts = df.index.to_numpy(dtype="datetime64[ns]").view("int64")
                    for dir_label in ("BULLISH", "BEARISH"):
                        if opt_contract_u.endswith("CE") and dir_label == "BEARISH":
                            continue
                        if opt_contract_u.endswith("PE") and dir_label == "BULLISH":
                            continue
                        c_k = (det_name, sym, dir_label)
                        if prepared_signals is not None and c_k in prepared_signals:
                            spot_entries = prepared_signals[c_k]
                        else:
                            spot_entries = (
                                lsm_spot.get(dir_label, [])
                                if lsm_spot is not None
                                else gen_fn(df, direction=dir_label)
                            )
                            if prepared_signals is not None:
                                prepared_signals[c_k] = spot_entries
                        delayed_spot = _apply_execution_delay(
                            spot_entries, len(df), delay_bars=delay_bars
                        )
                        mapped_opt_idx: list[int] = []
                        for si in delayed_spot:
                            t_sig = int(df_ts[si])
                            oi = int(np.searchsorted(opt_ts, t_sig, side="left"))
                            if 0 <= oi < len(opt_df) - horizon_bars:
                                mapped_opt_idx.append(oi)
                        ev = evaluate_triple_barrier_outcomes(
                            opt_df,
                            mapped_opt_idx,
                            direction="BULLISH",
                            horizon_bars=horizon_bars,
                            pt_r=2.0,
                            sl_r=1.0,
                            segment="OPTIONS",
                            slippage_bps=12.0,
                            quantity=eval_qty,
                            breakeven_trigger_r=1.50,
                            cost_aware_be=True,
                            exchange="BFO" if sym.upper() in ("SENSEX", "BANKEX") else "NFO",
                        )
                        r_all.extend(float(o["net_r"]) for o in ev.get("outcomes", []))
                else:
                    for dir_label in ("BULLISH",):
                        raw_entries = (
                            _signals_level_state_machine_both(
                                opt_df,
                                symbol=sym,
                                segment="OPTIONS",
                                lot_size=eval_qty,
                                log_label=opt_contract_u or f"{sym}_OPT",
                            ).get(dir_label, [])
                            if det_name == "LEVEL_ARMED_TRIGGER"
                            else gen_fn(opt_df, direction=dir_label)
                        )
                        delayed = _apply_execution_delay(
                            raw_entries, len(opt_df), delay_bars=delay_bars
                        )
                        ev = evaluate_triple_barrier_outcomes(
                            opt_df,
                            delayed,
                            direction="BULLISH",
                            horizon_bars=horizon_bars,
                            pt_r=2.0,
                            sl_r=1.0,
                            segment="OPTIONS",
                            slippage_bps=12.0,
                            quantity=eval_qty,
                            breakeven_trigger_r=1.50,
                            cost_aware_be=True,
                            exchange="BFO" if sym.upper() in ("SENSEX", "BANKEX") else "NFO",
                        )
                        r_all.extend(float(o["net_r"]) for o in ev.get("outcomes", []))
                continue

            used_proxy = True
            symbol_provenance[sym] = "RESEARCH_PROXY_ATM_DELTA_055"
            lsm_cache = (
                _signals_level_state_machine_both(df, symbol=sym)
                if det_name == "LEVEL_ARMED_TRIGGER"
                else None
            )

            exch_sym = "BFO" if sym.upper() in ("SENSEX", "BANKEX") else "NFO"
            for dir_label in ("BULLISH", "BEARISH"):
                c_k = (det_name, sym, dir_label)
                if prepared_signals is not None and c_k in prepared_signals:
                    raw_e = prepared_signals[c_k]
                else:
                    raw_e = (
                        lsm_cache.get(dir_label, [])
                        if lsm_cache is not None
                        else gen_fn(df, direction=dir_label)
                    )
                    if prepared_signals is not None:
                        prepared_signals[c_k] = raw_e
                delayed = _apply_execution_delay(raw_e, len(df), delay_bars=delay_bars)
                ev_proxy = evaluate_option_greek_barrier_outcomes(
                    df,
                    delayed,
                    direction=dir_label,
                    horizon_bars=horizon_bars,
                    pt_r=2.0,
                    sl_r=1.0,
                    quantity=eval_qty,
                    exchange=exch_sym,
                    breakeven_trigger_r=1.50,
                )
                r_all.extend(float(o["net_r"]) for o in ev_proxy.get("outcomes", []))

        wins = sum(1 for r in r_all if r > 0)
        losses = sum(1 for r in r_all if r <= 0)
        cal = len(r_all) >= 30 and losses > 0
        net_e = round(float(np.mean(r_all)), 4) if r_all else None
        det_map[det_name] = {
            "status": "CALIBRATED" if cal else "UNCALIBRATED",
            "governance": _classify_tournament_governance(cal, net_e),
            "trades": len(r_all),
            "wins": wins,
            "losses": losses,
            "win_rate_pct": round((wins / len(r_all)) * 100.0, 2) if r_all else None,
            "net_expectancy_r": net_e,
        }

    if used_real_tape and used_proxy:
        top_prov = "MIXED_TAPE_AND_RESEARCH_PROXY"
    elif used_real_tape:
        top_prov = "EXPIRED_OPTION_TAPE"
    else:
        top_prov = "RESEARCH_PROXY_ATM_DELTA_055"

    return {
        "provenance": top_prov,
        "symbol_provenance": symbol_provenance,
        "detectors": det_map,
    }


def _evaluate_option_payoff_matrix(
    bars_by_symbol: dict[str, pd.DataFrame],
    chain_snapshots_by_symbol: dict[str, pd.DataFrame],
    *,
    detectors: Optional[Sequence[str]] = None,
    delay_bars: int = 1,
    horizon_bars: int = 12,
    prepared_signals: Optional[dict[tuple[str, str, str], list[int]]] = None,
) -> dict[str, Any]:
    """Compare NAKED_LONG, DEBIT_VERTICAL, CREDIT_VERTICAL, and IRON_CONDOR on real chain tapes."""
    from engine.options_replay import (
        build_option_chain_snapshots,
        evaluate_option_chain_payoffs,
    )
    from market.instruments import canonical_symbol

    selected = list(detectors) if detectors else list(DETECTOR_FAMILIES.keys())
    matrix: dict[str, Any] = {}
    best_per_detector: dict[str, Any] = {}

    prepared_snapshots_by_sym: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for sym, df in bars_by_symbol.items():
        if df is None or len(df) < 60:
            continue
        clean_u = canonical_symbol(sym).upper()
        chain_df = chain_snapshots_by_symbol.get(clean_u)
        if chain_df is None:
            chain_df = chain_snapshots_by_symbol.get(sym.upper())
        if chain_df is None or chain_df.empty:
            continue
        snaps = build_option_chain_snapshots(chain_df)
        if len(snaps) >= 5:
            prepared_snapshots_by_sym[sym] = (clean_u, snaps)

    for det_name in selected:
        gen_fn = DETECTOR_FAMILIES.get(det_name)
        if gen_fn is None:
            continue
        struct_outcomes: dict[str, list[float]] = {
            s: [] for s in ("NAKED_LONG", "DEBIT_VERTICAL", "CREDIT_VERTICAL", "IRON_CONDOR")
        }
        for sym, (clean_u, snaps) in prepared_snapshots_by_sym.items():
            df = bars_by_symbol[sym]
            need_lsm = det_name == "LEVEL_ARMED_TRIGGER" and (
                prepared_signals is None or (det_name, sym, "BULLISH") not in prepared_signals
            )
            lsm_cache = _signals_level_state_machine_both(df, symbol=sym) if need_lsm else None
            for dir_label in ("BULLISH", "BEARISH"):
                c_k = (det_name, sym, dir_label)
                if prepared_signals is not None and c_k in prepared_signals:
                    raw_e = prepared_signals[c_k]
                elif lsm_cache is not None:
                    raw_e = lsm_cache.get(dir_label, [])
                else:
                    raw_e = gen_fn(df, direction=dir_label)
                delayed = _apply_execution_delay(raw_e, len(df), delay_bars=delay_bars)
                if not delayed:
                    continue
                sig_ts = [df.index[i] for i in delayed]
                for struct_name in ("NAKED_LONG", "DEBIT_VERTICAL", "CREDIT_VERTICAL"):
                    ev = evaluate_option_chain_payoffs(
                        None,
                        sig_ts,
                        direction=dir_label,
                        structure=struct_name,
                        underlying=clean_u,
                        horizon_bars=horizon_bars,
                        prepared_snapshots=snaps,
                    )
                    struct_outcomes[struct_name].extend(
                        float(o["net_r"]) for o in ev.get("outcomes", [])
                    )
                if dir_label == "BULLISH":
                    ev_ic = evaluate_option_chain_payoffs(
                        None,
                        sig_ts,
                        direction="NEUTRAL",
                        structure="IRON_CONDOR",
                        underlying=clean_u,
                        horizon_bars=horizon_bars,
                        prepared_snapshots=snaps,
                    )
                    struct_outcomes["IRON_CONDOR"].extend(
                        float(o["net_r"]) for o in ev_ic.get("outcomes", [])
                    )

        struct_stats: dict[str, Any] = {}
        best_struct = None
        best_net_e = -999.0
        for s_name, r_vals in struct_outcomes.items():
            n_tr = len(r_vals)
            wins = sum(1 for r in r_vals if r > 0)
            losses = sum(1 for r in r_vals if r <= 0)
            cal = n_tr >= 30 and losses > 0 and wins > 0
            net_e = round(float(np.mean(r_vals)), 4) if r_vals else None
            struct_stats[s_name] = {
                "status": "CALIBRATED" if cal else "UNCALIBRATED",
                "governance": _classify_tournament_governance(cal, net_e),
                "trades": n_tr,
                "wins": wins,
                "losses": losses,
                "win_rate_pct": round((wins / n_tr) * 100.0, 2) if n_tr > 0 else None,
                "net_expectancy_r": net_e,
                "best_structure": s_name,
            }
            if net_e is not None and n_tr >= 10 and net_e > best_net_e:
                best_net_e = net_e
                best_struct = s_name
        matrix[det_name] = struct_stats
        if best_struct:
            best_per_detector[det_name] = struct_stats[best_struct]
    return {
        "provenance": "WAREHOUSE_OPTION_CHAIN_TAPE",
        "by_detector_and_structure": matrix,
        "detectors": best_per_detector,
    }


def run_multi_profile_tournament(
    bars_by_symbol: dict[str, pd.DataFrame],
    *,
    expired_option_bars_by_symbol: Optional[dict[str, pd.DataFrame]] = None,
    option_chain_snapshots_by_symbol: Optional[dict[str, pd.DataFrame]] = None,
    detectors: Optional[Sequence[str]] = None,
    collect_meta_samples: bool = False,
) -> dict[str, Any]:
    """Compare 5m Futures Scalps vs 15m Structural Swings vs ATM Options & Multi-Payoff Chains."""
    shared_signals: dict[tuple[str, str, str], list[int]] = {}
    scalp_res = run_detector_tournament(
        bars_by_symbol,
        detectors=detectors,
        horizon_bars=12,
        embargo_bars=12,
        slippage_bps=8.0,
        risk_mode="STRUCTURAL_SCALP",
        collect_meta_samples=collect_meta_samples,
        prepared_signals=shared_signals,
    )
    swing_res = run_detector_tournament(
        bars_by_symbol,
        detectors=detectors,
        horizon_bars=36,
        embargo_bars=36,
        slippage_bps=6.0,
        risk_mode="STRUCTURAL_SWING",
        collect_meta_samples=collect_meta_samples,
        breakeven_trigger_r=1.50,
        trail_lock_r=0.25,
        option_chain_snapshots_by_symbol=option_chain_snapshots_by_symbol,
        prepared_signals=shared_signals,
    )
    opt_res = _evaluate_option_atm_proxy_for_bars(
        bars_by_symbol,
        detectors=detectors,
        expired_option_bars_by_symbol=expired_option_bars_by_symbol,
        prepared_signals=shared_signals,
    )
    payoff_matrix_res = (
        _evaluate_option_payoff_matrix(
            bars_by_symbol,
            option_chain_snapshots_by_symbol,
            detectors=detectors,
            prepared_signals=shared_signals,
        )
        if option_chain_snapshots_by_symbol
        else None
    )

    combined_samples: list[dict[str, Any]] = []
    meta_sample_uniqueness_mean: Optional[float] = None
    if collect_meta_samples:
        # Train purged meta-model exclusively on structural swing horizon so sub-cost
        # 5m ATR noise stops don't bias feature weights toward spread_bps.
        combined_samples.extend(swing_res.pop("meta_samples", []))
        scalp_res.pop("meta_samples", None)
        if combined_samples:
            try:
                from engine.statistical_governance import compute_overlapping_label_uniqueness

                ts_epoch: list[int] = []
                valid_idx: list[int] = []
                for idx_s, s_rec in enumerate(combined_samples):
                    raw_t = str(s_rec.get("trigger_time") or "").replace(" IST", "").strip()
                    if not raw_t:
                        continue
                    try:
                        ts_epoch.append(int(datetime.fromisoformat(raw_t).timestamp()))
                        valid_idx.append(idx_s)
                    except ValueError:
                        logger.debug(
                            "[DetectorTournament] Skipping unparseable trigger_time %r", raw_t
                        )
                if ts_epoch:
                    t0 = min(ts_epoch)
                    intervals = [((t - t0) // 900, ((t - t0) // 900) + 12) for t in ts_epoch]
                    uniq = compute_overlapping_label_uniqueness(intervals)
                    for i_pos, s_idx in enumerate(valid_idx):
                        combined_samples[s_idx]["uniqueness_weight"] = round(float(uniq[i_pos]), 4)
                    meta_sample_uniqueness_mean = round(float(np.mean(uniq)), 4)
            except Exception as exc_uq:
                logger.debug("[DetectorTournament] Label uniqueness skipped: %s", exc_uq)

    # Synthesize top-level options-desk detector governance (prefer verified option profile
    # over high-cost NIFTY Futures drag whenever calibrated, attaching Bandit weights).
    opt_det_map = opt_res.get("detectors") or {}
    matrix_det_map = (payoff_matrix_res or {}).get("detectors") or {}
    top_detectors: dict[str, Any] = {}
    for det_name, sw_entry in (swing_res.get("detectors") or {}).items():
        opt_entry = opt_det_map.get(det_name) or {}
        mat_entry = matrix_det_map.get(det_name) or {}
        chosen = dict(sw_entry)
        chosen_profile = "FUTURES_15M_SWING"
        if opt_entry.get("status") == "CALIBRATED":
            sw_e = float(
                sw_entry.get("net_expectancy_r")
                if sw_entry.get("net_expectancy_r") is not None
                else -999.0
            )
            op_e = float(
                opt_entry.get("net_expectancy_r")
                if opt_entry.get("net_expectancy_r") is not None
                else -999.0
            )
            if sw_entry.get("status") != "CALIBRATED" or op_e >= sw_e:
                chosen = dict(opt_entry)
                chosen_profile = "OPTIONS_ATM_EQUIVALENT"
        if mat_entry.get("status") == "CALIBRATED":
            cur_e = float(
                chosen.get("net_expectancy_r")
                if chosen.get("net_expectancy_r") is not None
                else -999.0
            )
            mat_e = float(
                mat_entry.get("net_expectancy_r")
                if mat_entry.get("net_expectancy_r") is not None
                else -999.0
            )
            if mat_e > cur_e:
                chosen = dict(mat_entry)
                chosen_profile = "OPTIONS_PAYOFF_MATRIX"
        chosen["best_profile"] = chosen_profile
        top_detectors[det_name] = chosen

    bandit_info = compute_bandit_allocation_weights(top_detectors)
    for det_name, b_meta in bandit_info.items():
        if det_name in top_detectors:
            top_detectors[det_name].update(b_meta)

    # Multiple-testing control across all evaluated detectors with >= 10 OOS returns (Hansen 2005 SPA_c)
    hansen_spa: dict[str, Any] = {
        "status": "INSUFFICIENT_SAMPLE",
        "p_value": None,
        "t_spa": None,
        "rejects_null_p05": False,
    }
    try:
        from engine.statistical_governance import compute_hansen_spa_pvalue

        ret_series = [
            [float(x) for x in d_val["returns"]]
            for d_val in top_detectors.values()
            if isinstance(d_val, dict)
            and isinstance(d_val.get("returns"), list)
            and len(d_val["returns"]) >= 10
        ]
        if ret_series:
            min_len = min(len(s) for s in ret_series)
            if min_len >= 10:
                aligned = np.array([s[-min_len:] for s in ret_series], dtype=np.float64)
                hansen_spa = compute_hansen_spa_pvalue(
                    aligned, n_bootstrap=300, block_len=5, seed=42
                )
                hansen_spa["detectors_tested"] = len(ret_series)
                hansen_spa["aligned_observations"] = min_len
    except Exception as exc_spa:
        logger.debug("[DetectorTournament] Hansen SPA skipped: %s", exc_spa)

    profiles: dict[str, Any] = {
        "FUTURES_5M_SCALP": {"detectors": scalp_res["detectors"]},
        "FUTURES_15M_SWING": {"detectors": swing_res["detectors"]},
        "OPTIONS_ATM_EQUIVALENT": opt_res,
    }
    if payoff_matrix_res is not None:
        profiles["OPTIONS_PAYOFF_MATRIX"] = payoff_matrix_res

    out = {
        "provenance": "RESEARCH_ONLY_PURGED_WALK_FORWARD",
        "generated_at": scalp_res["generated_at"],
        "symbols_evaluated": scalp_res["symbols_evaluated"],
        "delay_bars": scalp_res["delay_bars"],
        "slippage_bps": scalp_res["slippage_bps"],
        "hansen_spa": hansen_spa,
        "detectors": top_detectors,
        "profiles": profiles,
    }
    if collect_meta_samples:
        out["meta_samples"] = combined_samples
        out["meta_sample_uniqueness_mean"] = meta_sample_uniqueness_mean
    return out


def get_tournament_report_path() -> Path:
    return app_data_path("calibration", "tournament_report.json")


def save_tournament_report(report: dict[str, Any], path: Optional[Path] = None) -> Path:
    from engine.storage.atomic_json import atomic_write_json

    # Strip raw per-trade return arrays before persisting lean JSON (already consumed by DSR-L/DSR-LS)
    clean_rep = json.loads(json.dumps(report, default=str))
    for det_val in (clean_rep.get("detectors") or {}).values():
        if isinstance(det_val, dict):
            det_val.pop("returns", None)
    for prof_val in (clean_rep.get("profiles") or {}).values():
        if isinstance(prof_val, dict):
            for det_val in (prof_val.get("detectors") or {}).values():
                if isinstance(det_val, dict):
                    det_val.pop("returns", None)

    target = path or get_tournament_report_path()
    return atomic_write_json(target, clean_rep, indent=2, default=str)


def load_tournament_report(path: Optional[Path] = None) -> dict[str, Any]:
    target = path or get_tournament_report_path()
    if not target.exists():
        return {"status": "UNCALIBRATED", "reason": "NO_TOURNAMENT_REPORT", "detectors": {}}
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug(f"[DetectorTournament] Load failed: {exc}")
        return {"status": "UNCALIBRATED", "reason": str(exc), "detectors": {}}


TOURNAMENT_FAMILY_ALIASES: dict[str, str] = {
    "ORB": "ORB_BREAKOUT",
    "ORB_BREAKOUT": "ORB_BREAKOUT",
    "OPENING_DRIVE_IGNITION": "OPENING_DRIVE_IGNITION",
    "INTRADAY_BREAKOUT_SPARK": "INTRADAY_BREAKOUT_SPARK",
    "OPTIONS_MOMENTUM": "OPTIONS_MOMENTUM",
    "SQUEEZE": "SQUEEZE_BREAKOUT",
    "SQUEEZE_BREAKOUT": "SQUEEZE_BREAKOUT",
    "GAMMA_BLAST": "GAMMA_BLAST",
    "PRE_INFLECTION_DRYUP": "PRE_INFLECTION_DRYUP",
    "VWAP_PULLBACK": "VWAP_PULLBACK",
    "VWAP_RECLAIM": "VWAP_PULLBACK",
    "TREND_DAY_PULLBACK": "VWAP_PULLBACK",
    "FAILED_SWEEP_REVERSAL": "FAILED_SWEEP_REVERSAL",
    "SMC_SWEEP": "FAILED_SWEEP_REVERSAL",
    "SMT_SWEEP": "FAILED_SWEEP_REVERSAL",  # Single-symbol sweep proxy until paired sibling-bar tournament exists
    "INSTITUTIONAL_SWEEP": "FAILED_SWEEP_REVERSAL",
    "PREDATOR_SWEEP": "FAILED_SWEEP_REVERSAL",
    "LIQUIDITY_SWEEP": "FAILED_SWEEP_REVERSAL",
    "TURTLE_SOUP_SWEEP": "FAILED_SWEEP_REVERSAL",
    "LEVEL_ARMED_TRIGGER": "LEVEL_ARMED_TRIGGER",
    "INDEX_CALL_SETUP": "LEVEL_ARMED_TRIGGER",
    "INDEX_PUT_SETUP": "LEVEL_ARMED_TRIGGER",
    "INDEX_CALL_PUT_SETUP": "INDEX_CALL_PUT_SETUP",
    "GAMMA_UNPIN_SQUEEZER": "GAMMA_UNPIN_SQUEEZER",
    "MTF_OTE_STOCH_SCALP": "MTF_OTE_STOCH_SCALP",
    "PREOPEN_BIAS": "PREOPEN_BIAS",
    "PREOPEN_CALL_BIAS": "PREOPEN_BIAS",
    "PREOPEN_PUT_BIAS": "PREOPEN_BIAS",
    "SMC_VALID_OB_IFVG": "SMC_VALID_OB_IFVG",
    "SMC_ORDER_BLOCK_RETEST": "SMC_VALID_OB_IFVG",
    "DARVAS_BOX_BREAKOUT": "DARVAS_BOX_BREAKOUT",
    "THREE_CANDLE_HTF_LTF": "THREE_CANDLE_HTF_LTF",
    "INSTITUTIONAL_REVERSAL_V2": "INSTITUTIONAL_REVERSAL_V2",
    "INSTITUTIONAL_REVERSAL": "INSTITUTIONAL_REVERSAL_V2",
    "INSTITUTIONAL_BOTTOM_REVERSAL": "INSTITUTIONAL_REVERSAL_V2",
    "INSTITUTIONAL_TOP_REVERSAL": "INSTITUTIONAL_REVERSAL_V2",
    "ORDER_FLOW_MULTI_BAR_CVD": "ORDER_FLOW_MULTI_BAR_CVD",
    "INDEX_MICRO_SCALP": "ORDER_FLOW_MULTI_BAR_CVD",
    "FNO_STOCK_MICRO_SCALP": "ORDER_FLOW_MULTI_BAR_CVD",
    "STRAT_CONTEXT_FILTERED": "STRAT_CONTEXT_FILTERED",
    "GAME_THEORY_TRAP_FADE": "GAME_THEORY_TRAP_FADE",
    "LIQUIDITY_INVERSION": "GAME_THEORY_TRAP_FADE",
}


def resolve_tournament_detector_family(detector_type: str) -> str:
    """Resolve a live detector alert_type onto its canonical tournament evaluation family."""
    clean = str(detector_type or "").upper().strip()
    return TOURNAMENT_FAMILY_ALIASES.get(clean, clean)


def get_tournament_governance_status(
    detector_type: str,
    *,
    profile: Optional[str] = None,
    report: Optional[dict[str, Any]] = None,
    session_bucket: Optional[str] = None,
    derivative_type: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve causal OOS tournament governance classification for a detector family."""
    clean = str(detector_type or "").upper().strip()
    rep = report if isinstance(report, dict) else load_tournament_report()
    det_map = rep.get("detectors") or {}
    if profile and isinstance(rep.get("profiles"), dict):
        prof = rep["profiles"].get(profile) or {}
        if isinstance(prof.get("detectors"), dict):
            det_map = prof["detectors"]

    mapped_family = resolve_tournament_detector_family(clean)
    entry = det_map.get(clean)
    gov_source = "EXACT"
    if not isinstance(entry, dict) and mapped_family != clean:
        entry = det_map.get(mapped_family)
        gov_source = "FAMILY_ALIAS"
    if not isinstance(entry, dict):
        return {
            "status": "UNCALIBRATED",
            "governance": "UNCALIBRATED",
            "trades": 0,
            "mapped_family": mapped_family,
            "governance_source": "UNMAPPED",
        }
    base_gov = str(entry.get("governance") or "UNCALIBRATED")
    eff_gov = base_gov
    eff_weight = float(
        entry.get("bandit_weight") if entry.get("bandit_weight") is not None else 1.0
    )
    eff_stage = str(entry.get("bandit_stage") or "NORMAL")
    net_exp_val = entry.get("net_expectancy_r")
    _entry_trades = int(entry.get("trades") or 0)
    _entry_dsr = entry.get("deflated_sharpe_z")
    # Runtime statistical negative-EV quarantine upgrade (applies immediately without mutating saved JSON)
    if (
        base_gov == "PROBATION"
        and _entry_trades >= 200
        and net_exp_val is not None
        and float(net_exp_val) <= -0.05
        and _entry_dsr is not None
        and float(_entry_dsr) <= -2.5
    ):
        base_gov = "SHADOW_QUARANTINE"
        eff_gov = "SHADOW_QUARANTINE"
        eff_weight = 0.0
        eff_stage = "SHADOW_QUARANTINE"

    # Condition SHADOW_QUARANTINE on active session bucket / defined-risk structure when data exists
    if base_gov == "SHADOW_QUARANTINE":
        s_buckets = entry.get("session_buckets") or entry.get("session_breakdown")
        if session_bucket and isinstance(s_buckets, dict):
            sb = s_buckets.get(session_bucket)
            if isinstance(sb, dict):
                sb_tr = int(sb.get("trades") or 0)
                sb_exp = float(sb.get("net_expectancy_r") or -1.0)
                if (
                    sb_tr >= 8
                    and sb_exp >= -0.05
                    and (net_exp_val is None or float(net_exp_val) > -0.35)
                ):
                    eff_gov = "PROBATION"
                    eff_weight = max(0.35, min(0.65, eff_weight if eff_weight > 0 else 0.50))
                    eff_stage = f"SESSION_PROBATION:{session_bucket}"
        if (
            eff_gov == "SHADOW_QUARANTINE"
            and str(derivative_type or "").upper() == "SPREAD"
            and (net_exp_val is None or float(net_exp_val) > -0.35)
        ):
            eff_gov = "PROBATION"
            eff_weight = max(0.35, min(0.65, eff_weight if eff_weight > 0 else 0.50))
            eff_stage = "SPREAD_PROBATION"

    return {
        "status": str(entry.get("status") or "UNCALIBRATED"),
        "governance": eff_gov,
        "base_governance": base_gov,
        "trades": int(entry.get("trades") or 0),
        "win_rate_pct": entry.get("win_rate_pct"),
        "net_expectancy_r": net_exp_val,
        "mapped_family": mapped_family,
        "governance_source": gov_source,
        "bandit_weight": eff_weight,
        "bandit_stage": eff_stage,
        "best_profile": entry.get("best_profile"),
        "best_structure": entry.get("best_structure"),
    }


def run_family_staged_ablation(
    bars: pd.DataFrame,
    family_name: str,
    *,
    symbol: Optional[str] = None,
    direction: str = "BULLISH",
    horizon_bars: int = 12,
    pt_r: float = 2.0,
    sl_r: float = 1.0,
    segment: str = "FUTURES",
    slippage_bps: float = 5.0,
    quantity: Optional[int] = None,
    n_folds: int = 4,
    min_rvol: float = 1.25,
    max_vpin: float = 0.85,
    min_er: float = 0.20,
    event_elevated_mask: Optional[Sequence[bool]] = None,
) -> dict[str, Any]:
    """Run 4-stage causal ablation (price -> RVOL -> OFI/VPIN -> ER/HTF/Event) for a registered family."""
    from engine.options_replay import run_staged_detector_ablation

    fam_key = str(family_name or "").upper().strip()
    gen_fn = DETECTOR_FAMILIES.get(fam_key)
    if gen_fn is None:
        return {
            "status": DataAvailabilityStatus.UNCALIBRATED.value,
            "family": fam_key,
            "stages": {},
            "recommended_stage": None,
            "keep_feature_verdict": AblationVerdict.UNKNOWN_FAMILY.value,
        }
    raw_entries = gen_fn(bars, direction=direction)
    res = run_staged_detector_ablation(
        bars,
        raw_entries,
        symbol=symbol,
        direction=direction,
        horizon_bars=horizon_bars,
        pt_r=pt_r,
        sl_r=sl_r,
        segment=segment,
        slippage_bps=slippage_bps,
        quantity=quantity,
        n_folds=n_folds,
        min_rvol=min_rvol,
        max_vpin=max_vpin,
        min_er=min_er,
        event_elevated_mask=event_elevated_mask,
    )
    res["family"] = fam_key
    return res
