"""analysis/volatility_estimators.py — Range-based Realized Volatility & Empirical TOD U-Curve SSOT.

Provides drift-independent, high-efficiency OHLC volatility estimators alongside a
multi-session trimmed Time-of-Day (TOD) volume curve for empirical TOD-RVOL normalization.

All functions are strictly causal, pure NumPy, and return None (never synthetic defaults)
when bars are insufficient or invalid.
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np


def _extract_valid_ohlc(
    open_: Sequence[float],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
) -> Optional[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    o = np.asarray(open_, dtype=np.float64)
    h = np.asarray(high, dtype=np.float64)
    l = np.asarray(low, dtype=np.float64)
    c = np.asarray(close, dtype=np.float64)
    n = min(len(o), len(h), len(l), len(c))
    if n < 2:
        return None
    o, h, l, c = o[-n:], h[-n:], l[-n:], c[-n:]
    mask = (
        np.isfinite(o)
        & np.isfinite(h)
        & np.isfinite(l)
        & np.isfinite(c)
        & (o > 0)
        & (h > 0)
        & (l > 0)
        & (c > 0)
        & (h >= l)
    )
    if int(np.sum(mask)) < 2:
        return None
    return o[mask], h[mask], l[mask], c[mask]


def parkinson_rv(
    high: Sequence[float],
    low: Sequence[float],
    *,
    annualization_factor: float = 252.0,
) -> Optional[float]:
    """Annualized decimal Parkinson (1980) high-low realized volatility estimator."""
    h = np.asarray(high, dtype=np.float64)
    l = np.asarray(low, dtype=np.float64)
    n = min(len(h), len(l))
    if n < 2:
        return None
    h, l = h[-n:], l[-n:]
    mask = np.isfinite(h) & np.isfinite(l) & (h > 0) & (l > 0) & (h >= l)
    if int(np.sum(mask)) < 2:
        return None
    hl_sq = np.log(h[mask] / l[mask]) ** 2
    var = float(np.mean(hl_sq)) / (4.0 * math.log(2.0))
    return float(math.sqrt(max(0.0, var * annualization_factor)))


def garman_klass_rv(
    open_: Sequence[float],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    *,
    annualization_factor: float = 252.0,
) -> Optional[float]:
    """Annualized decimal Garman-Klass (1980) OHLC realized volatility estimator."""
    parsed = _extract_valid_ohlc(open_, high, low, close)
    if parsed is None:
        return None
    o, h, l, c = parsed
    log_hl = np.log(h / l)
    log_co = np.log(c / o)
    var = float(np.mean(0.5 * (log_hl**2) - (2.0 * math.log(2.0) - 1.0) * (log_co**2)))
    return float(math.sqrt(max(0.0, var * annualization_factor)))


def rogers_satchell_rv(
    open_: Sequence[float],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    *,
    annualization_factor: float = 252.0,
) -> Optional[float]:
    """Annualized decimal Rogers-Satchell (1991) drift-independent realized volatility estimator."""
    parsed = _extract_valid_ohlc(open_, high, low, close)
    if parsed is None:
        return None
    o, h, l, c = parsed
    term = np.log(h / c) * np.log(h / o) + np.log(l / c) * np.log(l / o)
    var = float(np.mean(term))
    return float(math.sqrt(max(0.0, var * annualization_factor)))


def yang_zhang_rv(
    open_: Sequence[float],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    *,
    annualization_factor: float = 252.0,
) -> Optional[float]:
    """Annualized decimal Yang-Zhang (2000) OHLC realized volatility capturing overnight jumps.

    Computes adjacent open-to-prior-close returns BEFORE masking invalid rows so missing
    intermediate bars never stitch non-adjacent sessions into spurious overnight jumps.
    """
    o_raw = np.asarray(open_, dtype=np.float64)
    h_raw = np.asarray(high, dtype=np.float64)
    l_raw = np.asarray(low, dtype=np.float64)
    c_raw = np.asarray(close, dtype=np.float64)
    n_raw = min(len(o_raw), len(h_raw), len(l_raw), len(c_raw))
    if n_raw < 4:
        return None
    o_raw, h_raw, l_raw, c_raw = o_raw[:n_raw], h_raw[:n_raw], l_raw[:n_raw], c_raw[:n_raw]
    valid_cur = (
        np.isfinite(o_raw)
        & np.isfinite(h_raw)
        & np.isfinite(l_raw)
        & np.isfinite(c_raw)
        & (o_raw > 0)
        & (h_raw > 0)
        & (l_raw > 0)
        & (c_raw > 0)
        & (h_raw >= l_raw)
    )
    pair_valid = valid_cur[1:] & valid_cur[:-1]
    if int(np.sum(pair_valid)) < 3:
        return None
    o1, h1, l1, c1 = (
        o_raw[1:][pair_valid],
        h_raw[1:][pair_valid],
        l_raw[1:][pair_valid],
        c_raw[1:][pair_valid],
    )
    c0 = c_raw[:-1][pair_valid]
    n_eff = len(c1) + 1
    log_oc = np.log(o1 / c0)
    log_co = np.log(c1 / o1)
    k_val = 0.34 / (1.34 + (n_eff + 1.0) / max(1.0, n_eff - 1.0))

    var_o = float(np.var(log_oc, ddof=1))
    var_c = float(np.var(log_co, ddof=1))
    rs_terms = np.log(h1 / c1) * np.log(h1 / o1) + np.log(l1 / c1) * np.log(l1 / o1)
    var_rs = float(np.mean(rs_terms))
    var_yz = max(0.0, var_o + k_val * var_c + (1.0 - k_val) * var_rs)
    return float(math.sqrt(var_yz * annualization_factor))


def compute_rv_suite(
    open_: Sequence[float],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    *,
    annualization_factor: float = 252.0,
) -> dict[str, Optional[float]]:
    """Return all four annualized decimal RV estimators with null-honest missing states."""
    return {
        "parkinson": parkinson_rv(high, low, annualization_factor=annualization_factor),
        "garman_klass": garman_klass_rv(
            open_, high, low, close, annualization_factor=annualization_factor
        ),
        "rogers_satchell": rogers_satchell_rv(
            open_, high, low, close, annualization_factor=annualization_factor
        ),
        "yang_zhang": yang_zhang_rv(
            open_, high, low, close, annualization_factor=annualization_factor
        ),
    }


def compute_empirical_tod_baseline(
    session_volumes_at_slot: Sequence[float],
    *,
    min_sessions: int = 5,
    trim_frac: float = 0.10,
    ewm_half_life: Optional[float] = 8.0,
) -> Optional[float]:
    """Compute a robust multi-session Time-of-Day volume baseline (trimmed or EWM).

    Refuses noisy single-session baselines by requiring at least ``min_sessions`` valid
    positive observations (defaults to 5; production 20-session lookback recommended).
    """
    vals = [
        float(v)
        for v in session_volumes_at_slot
        if v is not None and math.isfinite(float(v)) and float(v) > 0
    ]
    if len(vals) < max(2, int(min_sessions)):
        return None
    if ewm_half_life is not None and ewm_half_life > 0:
        arr = np.asarray(vals, dtype=np.float64)
        # Most recent observation at end gets highest weight
        alpha = 1.0 - math.exp(-math.log(2.0) / float(ewm_half_life))
        idx = np.arange(len(arr) - 1, -1, -1, dtype=np.float64)
        weights = (1.0 - alpha) ** idx
        return float(np.sum(weights * arr) / np.sum(weights))
    arr_s = np.sort(np.asarray(vals, dtype=np.float64))
    cut = int(len(arr_s) * max(0.0, min(0.25, trim_frac)))
    trimmed = arr_s[cut : len(arr_s) - cut] if cut > 0 and (len(arr_s) - 2 * cut) >= 2 else arr_s
    return float(np.mean(trimmed))
