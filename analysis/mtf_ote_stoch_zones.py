"""
analysis/mtf_ote_stoch_zones.py
───────────────────────────────
Causal multi-timeframe bar resampling, regime classification, OTE/OB/FVG zone
detection, and structural barrier collection for `analysis.mtf_ote_stoch`.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Optional

import pandas as pd
import numpy as np

from analysis.dmi_filter import compute_adx
from analysis.fibonacci import compute_fib_levels
from analysis.market_structure import (
    _scan_raw_order_blocks,
    detect_fair_value_gaps,
)
from analysis.technical import atr, choppiness_index, ema

logger = logging.getLogger("chanakya.analysis.mtf_ote_stoch_zones")


def normalize_ohlcv(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    """Normalize OHLCV columns to lowercase and enforce tz-naive index."""
    if df is None or getattr(df, "empty", True) or len(df) < 5:
        return None
    col_map = {str(c).lower(): c for c in df.columns}
    for req in ("open", "high", "low", "close"):
        if req not in col_map:
            return None
    out = pd.DataFrame(
        {
            "open": pd.to_numeric(df[col_map["open"]], errors="coerce"),
            "high": pd.to_numeric(df[col_map["high"]], errors="coerce"),
            "low": pd.to_numeric(df[col_map["low"]], errors="coerce"),
            "close": pd.to_numeric(df[col_map["close"]], errors="coerce"),
            "volume": pd.to_numeric(df[col_map["volume"]], errors="coerce").fillna(0.0)
            if "volume" in col_map
            else pd.Series(0.0, index=df.index),
        },
        index=df.index,
    ).dropna(subset=["open", "high", "low", "close"])
    if out.empty:
        return None
    if isinstance(out.index, pd.DatetimeIndex) and out.index.tz is not None:
        out.index = out.index.tz_localize(None)
    return out


def resample_causal_bars(
    df_1m: Optional[pd.DataFrame], freq_minutes: int
) -> Optional[pd.DataFrame]:
    """
    Causally aggregate 1m OHLCV into completed `freq_minutes` bars.
    Drops the trailing incomplete bucket so higher-timeframe state never sees partial bar noise.
    """
    norm = normalize_ohlcv(df_1m)
    if norm is None or not isinstance(norm.index, pd.DatetimeIndex):
        return None
    if len(norm) < max(6, freq_minutes * 3):
        return None

    rule = f"{int(freq_minutes)}min"
    agg = (
        norm.resample(rule, closed="left", label="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
        .dropna(subset=["open", "high", "low", "close"])
    )
    if agg.empty:
        return None

    last_ts = norm.index[-1]
    if hasattr(last_ts, "minute") and len(agg) >= 2:
        total_min = int(last_ts.hour) * 60 + int(last_ts.minute)
        if (total_min % int(freq_minutes)) != (int(freq_minutes) - 1):
            agg = agg.iloc[:-1]
    return agg if len(agg) >= 5 else None


def causal_swings(df: pd.DataFrame, window: int = 2) -> list[Any]:
    """Return causal fractal swings confirmed at or before the latest closed bar index.

    Handles exact equal highs/lows on adjacent candles cleanly while requiring strict
    departure on the confirmation side so flat plateaus never emit duplicate pivots.
    """
    from analysis.market_structure import SwingPoint

    n = len(df)
    if n < (window * 2 + 1):
        return []

    highs = df["high"].astype(float).values
    lows = df["low"].astype(float).values
    dates = [str(i) for i in df.index]

    swings: list[SwingPoint] = []
    for i in range(window, n - window):
        left_h = highs[i - window : i]
        right_h = highs[i + 1 : i + window + 1]
        if highs[i] >= left_h.max() and highs[i] > right_h.max():
            conf_idx = i + window
            swings.append(
                SwingPoint(
                    index=i,
                    date=dates[i],
                    price=float(highs[i]),
                    type="HIGH",
                    confirmed_at_idx=conf_idx,
                    occurred_date=dates[i],
                    known_at_date=dates[conf_idx],
                )
            )

        left_l = lows[i - window : i]
        right_l = lows[i + 1 : i + window + 1]
        if lows[i] <= left_l.min() and lows[i] < right_l.min():
            conf_idx = i + window
            swings.append(
                SwingPoint(
                    index=i,
                    date=dates[i],
                    price=float(lows[i]),
                    type="LOW",
                    confirmed_at_idx=conf_idx,
                    occurred_date=dates[i],
                    known_at_date=dates[conf_idx],
                )
            )

    swings.sort(key=lambda s: s.index)
    last_high: Optional[float] = None
    last_low: Optional[float] = None
    for s in swings:
        if s.type == "HIGH":
            s.classification = (
                "HIGH" if last_high is None else ("HH" if s.price > last_high else "LH")
            )
            last_high = s.price
        elif s.type == "LOW":
            s.classification = "LOW" if last_low is None else ("HL" if s.price > last_low else "LL")
            last_low = s.price
    return swings


def classify_timeframe_regime(
    df: Optional[pd.DataFrame],
    *,
    vwap: Optional[float] = None,
    swing_window: int = 2,
) -> dict[str, Any]:
    """Classify a single timeframe into causal BULLISH, BEARISH, or NEUTRAL."""
    norm = normalize_ohlcv(df)
    if norm is None or len(norm) < 12:
        return {
            "regime": "UNAVAILABLE",
            "swings": [],
            "adx": None,
            "chop": None,
            "ema9": 0.0,
            "ema20": 0.0,
            "ema50": 0.0,
            "ema20_slope_pct": 0.0,
            "atr_val": 0.0,
            "hh_hl": 0,
            "lh_ll": 0,
            "bos_dir": None,
        }

    closes = norm["close"]
    c_last = float(closes.iloc[-1])
    e9 = float(ema(closes, 9).iloc[-1])
    e20_s = ema(closes, 20)
    e20 = float(e20_s.iloc[-1])
    e50 = float(ema(closes, min(50, len(norm))).iloc[-1])
    slope_ref = float(e20_s.iloc[-min(4, len(e20_s))])
    ema20_slope_pct = ((e20 - slope_ref) / slope_ref * 100.0) if slope_ref > 0 else 0.0

    atr_s = atr(norm, period=14).dropna()
    atr_val = float(atr_s.iloc[-1]) if not atr_s.empty else max(c_last * 0.002, 0.5)
    adx_raw = compute_adx(norm, period=14)
    adx_val = float(adx_raw) if (adx_raw is not None and math.isfinite(float(adx_raw))) else None
    chop_s = choppiness_index(norm, period=14).dropna()
    chop_val = (
        float(chop_s.iloc[-1])
        if (not chop_s.empty and math.isfinite(float(chop_s.iloc[-1])))
        else None
    )

    swings = causal_swings(norm, window=swing_window)
    recent_swings = swings[-6:]
    hh_hl = sum(1 for s in recent_swings if s.classification in ("HH", "HL"))
    lh_ll = sum(1 for s in recent_swings if s.classification in ("LH", "LL"))
    high_swings = [s for s in swings if s.type == "HIGH"]
    low_swings = [s for s in swings if s.type == "LOW"]

    last_h_cls = high_swings[-1].classification if high_swings else ""
    last_l_cls = low_swings[-1].classification if low_swings else ""

    bos_dir: Optional[str] = None
    if high_swings and c_last > float(high_swings[-1].price):
        bos_dir = "BULLISH"
    elif low_swings and c_last < float(low_swings[-1].price):
        bos_dir = "BEARISH"

    struct_bull = bool(
        (last_h_cls == "HH" and last_l_cls == "HL")
        or (hh_hl >= lh_ll + 2)
        or (last_l_cls == "HL" and ema20_slope_pct > 0.02)
        or (bos_dir == "BULLISH" and last_l_cls in ("HL", "LOW", "") and e9 > e20)
    )
    struct_bear = bool(
        (last_h_cls == "LH" and last_l_cls == "LL")
        or (lh_ll >= hh_hl + 2)
        or (last_h_cls == "LH" and ema20_slope_pct < -0.02)
        or (bos_dir == "BEARISH" and last_h_cls in ("LH", "HIGH", "") and e9 < e20)
    )

    ma_bull = bool(e9 > e20 and ema20_slope_pct > 0.02)
    ma_bear = bool(e9 < e20 and ema20_slope_pct < -0.02)
    if vwap and vwap > 0:
        if c_last < vwap * 0.992 and ema20_slope_pct <= 0:
            ma_bull = False
        if c_last > vwap * 1.008 and ema20_slope_pct >= 0:
            ma_bear = False

    is_mixed_range = (last_h_cls == "HH" and last_l_cls == "LL") or (
        last_h_cls == "LH" and last_l_cls == "HL"
    )
    is_chop = bool(
        (adx_val is not None and adx_val < 18.5 and (chop_val is None or chop_val >= 55.0))
        or (chop_val is not None and chop_val >= 61.8 and abs(ema20_slope_pct) < 0.08)
        or (is_mixed_range and (adx_val is None or adx_val < 22.0))
    )

    if is_chop:
        regime = "NEUTRAL"
    elif struct_bull and not ma_bear and not struct_bear:
        regime = "BULLISH"
    elif struct_bear and not ma_bull and not struct_bull:
        regime = "BEARISH"
    elif ma_bull and (len(norm) < 40 or c_last >= e50 * 0.995) and ema20_slope_pct >= 0.05:
        regime = "BULLISH"
    elif ma_bear and (len(norm) < 40 or c_last <= e50 * 1.005) and ema20_slope_pct <= -0.05:
        regime = "BEARISH"
    else:
        regime = "NEUTRAL"

    return {
        "regime": regime,
        "swings": swings,
        "adx": round(adx_val, 2) if adx_val is not None else None,
        "chop": round(chop_val, 2) if chop_val is not None else None,
        "ema9": e9,
        "ema20": e20,
        "ema50": e50,
        "ema20_slope_pct": round(ema20_slope_pct, 4),
        "atr_val": atr_val,
        "hh_hl": hh_hl,
        "lh_ll": lh_ll,
        "bos_dir": bos_dir,
    }


def evaluate_value_location_and_zones(
    *,
    direction: str,
    spot: float,
    df_zone: pd.DataFrame,
    reg_zone: dict[str, Any],
    vwap: Optional[float],
    is_neutral_regime: bool,
) -> dict[str, Any]:
    """Evaluate OTE retracement, Shallow EMA pullback, or Neutral range extreme + structural OBs/FVGs."""
    is_bull = direction == "BULLISH"
    atr_z = float(reg_zone.get("atr_val") or max(spot * 0.002, 0.5))
    swings = reg_zone.get("swings") or []
    high_swings = [s for s in swings if s.type == "HIGH"]
    low_swings = [s for s in swings if s.type == "LOW"]

    if high_swings and low_swings:
        swing_high = float(high_swings[-1].price)
        swing_low = float(low_swings[-1].price)
        if swing_high <= swing_low:
            swing_high = float(df_zone["high"].tail(18).max())
            swing_low = float(df_zone["low"].tail(18).min())
    else:
        swing_high = float(df_zone["high"].tail(18).max())
        swing_low = float(df_zone["low"].tail(18).min())

    if is_bull and not is_neutral_regime:
        swing_high = max(swing_high, float(df_zone["high"].tail(12).max()))
    elif (not is_bull) and not is_neutral_regime:
        swing_low = min(swing_low, float(df_zone["low"].tail(12).min()))

    span = max(1e-6, swing_high - swing_low)
    fib = compute_fib_levels(swing_high, swing_low, direction=direction)
    retrace_depth = (swing_high - spot) / span if is_bull else (spot - swing_low) / span

    demand_obs, supply_obs, _ = _scan_raw_order_blocks(df_zone, swings)
    unmitigated_demand = [ob for ob in demand_obs if not ob.mitigated]
    unmitigated_supply = [ob for ob in supply_obs if not ob.mitigated]
    fvgs = [f for f in (detect_fair_value_gaps(df_zone) or []) if not getattr(f, "filled", False)]

    tags: list[str] = []
    zone_anchor_stop: Optional[float] = None
    tol = max(0.45 * atr_z, spot * 0.0012)

    near_ob = None
    for ob in reversed(unmitigated_demand if is_bull else unmitigated_supply):
        if (ob.bottom - tol) <= spot <= (ob.top + tol):
            near_ob = ob
            tags.append("DEMAND_OB" if is_bull else "SUPPLY_OB")
            zone_anchor_stop = float(ob.bottom if is_bull else ob.top)
            break

    target_fvg_type = "BULLISH" if is_bull else "BEARISH"
    for fvg in reversed(fvgs):
        if getattr(fvg, "type", "") == target_fvg_type and (fvg.bottom - tol) <= spot <= (
            fvg.top + tol
        ):
            tags.append("FVG_DISCOUNT" if is_bull else "FVG_PREMIUM")
            edge = float(fvg.bottom if is_bull else fvg.top)
            if zone_anchor_stop is None:
                zone_anchor_stop = edge
            else:
                zone_anchor_stop = (
                    min(zone_anchor_stop, edge) if is_bull else max(zone_anchor_stop, edge)
                )
            break

    in_ote = 0.50 <= retrace_depth <= 0.82
    in_golden_pocket = 0.60 <= retrace_depth <= 0.795
    in_shallow = 0.25 <= retrace_depth <= 0.55
    if in_golden_pocket:
        tags.append("GOLDEN_POCKET_OTE")
    elif in_ote:
        tags.append("OTE_ZONE")

    e9 = float(reg_zone.get("ema9") or 0.0)
    e20 = float(reg_zone.get("ema20") or 0.0)
    near_ema = (e9 > 0 and abs(spot - e9) <= tol) or (e20 > 0 and abs(spot - e20) <= tol)
    near_vwap = bool(vwap and vwap > 0 and abs(spot - float(vwap)) <= tol)
    if near_ema:
        tags.append("EMA_SUPPORT" if is_bull else "EMA_RESISTANCE")
    if near_vwap:
        tags.append("VWAP_ANCHOR")

    vols = df_zone["volume"].astype(float)
    pullback_vol_ratio: Optional[float] = None
    vol_dryup_veto = False
    if float(vols.sum()) > 0 and len(vols) >= 6:
        avg_v = float(vols.iloc[-min(21, len(vols)) : -1].mean() or 0.0)
        recent_pb_v = float(vols.iloc[-2:].min())
        if avg_v > 0:
            pullback_vol_ratio = round(recent_pb_v / avg_v, 2)
            if pullback_vol_ratio <= 0.85:
                tags.append("VOL_DRYUP")
            elif float(vols.iloc[-1] / avg_v) > 2.2 and near_ob is None and not in_golden_pocket:
                vol_dryup_veto = True

    adx_val = reg_zone.get("adx")
    slope_abs = abs(float(reg_zone.get("ema20_slope_pct") or 0.0))
    is_strong_trend = bool((adx_val is not None and adx_val >= 24.0) or slope_abs >= 0.08)

    range_hi = max(swing_high, float(df_zone["high"].tail(24).max()))
    range_lo = min(swing_low, float(df_zone["low"].tail(24).min()))
    range_span = max(1e-6, range_hi - range_lo)

    hod_aged: Optional[float] = None
    lod_aged: Optional[float] = None
    win_hl = df_zone.tail(min(48, len(df_zone)))
    if len(win_hl) >= 6:
        hi_pos = int(np.argmax(win_hl["high"].to_numpy(dtype=float)))
        lo_pos = int(np.argmin(win_hl["low"].to_numpy(dtype=float)))
        if hi_pos <= len(win_hl) - 4:
            hod_aged = float(win_hl["high"].iloc[hi_pos])
        if lo_pos <= len(win_hl) - 4:
            lod_aged = float(win_hl["low"].iloc[lo_pos])

    setup_mode = "NONE"
    if is_neutral_regime:
        range_pos = (spot - range_lo) / range_span
        near_edge = (is_bull and -0.10 <= range_pos <= 0.30) or (
            (not is_bull) and 0.70 <= range_pos <= 1.10
        )
        same_side_ok = (is_bull and range_pos <= 0.35) or ((not is_bull) and range_pos >= 0.65)
        if same_side_ok and (near_edge or near_ob is not None):
            setup_mode = "NEUTRAL_RANGE_EXTREME"
            tags.append("RANGE_SUPPORT" if is_bull else "RANGE_RESISTANCE")
    else:
        if in_ote or (near_ob is not None and 0.35 <= retrace_depth <= 0.92):
            setup_mode = "OTE_DEMAND_RETEST" if is_bull else "OTE_SUPPLY_RETEST"
        elif is_strong_trend and in_shallow and (near_ema or near_vwap):
            setup_mode = "SHALLOW_TREND_CONTINUATION"

    return {
        "setup_mode": setup_mode,
        "retrace_depth": round(retrace_depth, 3),
        "swing_high": swing_high,
        "swing_low": swing_low,
        "range_high": range_hi,
        "range_low": range_lo,
        "hod_aged": hod_aged,
        "lod_aged": lod_aged,
        "atr_z": atr_z,
        "fib": fib,
        "tags": tags,
        "zone_anchor_stop": zone_anchor_stop,
        "pullback_vol_ratio": pullback_vol_ratio,
        "vol_dryup_veto": vol_dryup_veto,
        "unmitigated_demand": unmitigated_demand,
        "unmitigated_supply": unmitigated_supply,
    }


def collect_opposing_barriers(
    *,
    direction: str,
    entry_price: float,
    atr_1m: float,
    is_neutral_regime: bool,
    zone_info: dict[str, Any],
    df_15m: Optional[pd.DataFrame],
    vwap: Optional[float],
    daily_levels: Optional[dict[str, Any]],
    option_walls: Optional[dict[str, Any]],
) -> list[tuple[str, float]]:
    """Collect real opposing structural and option-chain barriers strictly ahead of entry."""
    is_bull = direction == "BULLISH"
    min_ahead = max(0.25 * atr_1m, entry_price * 0.0003)
    barriers: list[tuple[str, float]] = []

    def _add(label: str, price_raw: Any) -> None:
        if price_raw is None:
            return
        try:
            p = float(price_raw)
        except (TypeError, ValueError):
            return
        if not math.isfinite(p) or p <= 0:
            return
        if (is_bull and p > entry_price + min_ahead) or (
            (not is_bull) and p < entry_price - min_ahead
        ):
            barriers.append((label, p))

    opp_obs = zone_info["unmitigated_supply"] if is_bull else zone_info["unmitigated_demand"]
    for ob in opp_obs:
        _add("5M_SUPPLY_OB" if is_bull else "5M_DEMAND_OB", ob.bottom if is_bull else ob.top)

    if is_neutral_regime:
        _add(
            "RANGE_RESISTANCE" if is_bull else "RANGE_SUPPORT",
            zone_info.get("range_high", zone_info["swing_high"])
            if is_bull
            else zone_info.get("range_low", zone_info["swing_low"]),
        )
    else:
        _add(
            "INTRADAY_HOD" if is_bull else "INTRADAY_LOD",
            zone_info.get("hod_aged") if is_bull else zone_info.get("lod_aged"),
        )

    norm_15m = normalize_ohlcv(df_15m)
    if norm_15m is not None and len(norm_15m) >= 12:
        sw15 = causal_swings(norm_15m, window=2)
        d15, s15, _ = _scan_raw_order_blocks(norm_15m, sw15)
        for ob in [o for o in (s15 if is_bull else d15) if not o.mitigated]:
            _add("15M_SUPPLY_OB" if is_bull else "15M_DEMAND_OB", ob.bottom if is_bull else ob.top)
        for sw in [s for s in sw15 if s.type == ("HIGH" if is_bull else "LOW")][-3:]:
            _add("15M_SWING_HIGH" if is_bull else "15M_SWING_LOW", sw.price)

    atr_z = float(zone_info.get("atr_z") or atr_1m * 2.236)
    vwap_min_dist = max(0.65 * atr_z, entry_price * 0.001, min_ahead)
    if vwap and vwap > 0:
        vw_val = float(vwap)
        if (is_bull and vw_val > entry_price + vwap_min_dist) or (
            (not is_bull) and vw_val < entry_price - vwap_min_dist
        ):
            _add("OVERHEAD_VWAP" if is_bull else "UNDERLYING_VWAP", vw_val)

    if isinstance(daily_levels, dict):
        cam = daily_levels.get("camarilla") or {}
        if is_bull:
            _add("PDH", daily_levels.get("pdh"))
            _add("CAM_H3", cam.get("h3"))
            _add("CAM_H4", cam.get("h4"))
        else:
            _add("PDL", daily_levels.get("pdl"))
            _add("CAM_L3", cam.get("l3"))
            _add("CAM_L4", cam.get("l4"))

    if isinstance(option_walls, dict):
        if is_bull:
            oi_chg = int(option_walls.get("max_ce_oi_change") or 0)
            if oi_chg >= 0:
                _add("CALL_OI_WALL", option_walls.get("max_call_oi_strike"))
        else:
            oi_chg = int(option_walls.get("max_pe_oi_change") or 0)
            if oi_chg >= 0:
                _add("PUT_OI_WALL", option_walls.get("max_put_oi_strike"))

    return barriers
