"""
analysis/volume_profile.py
──────────────────────────
Institutional Volume Price Analysis (VPA), Relative Volume (RVOL) & Volume Profile Engine.

Computes:
  1. Relative Volume (RVOL): Current bar volume vs 20-day and 50-day SMA volume.
  2. Volume Spread Analysis (VSA):
     - Absorption / Stopping Volume (Institutions absorbing supply near support)
     - Effort vs Result (High volume with minimal price progress — distribution/accumulation)
     - Volume Dry-Up (Pullback absorption / seller exhaustion)
     - No Demand / No Supply Tests
  3. Volume Profile & Value Area:
     - Point of Control (POC - price level with maximum traded volume)
     - Value Area High (VAH - upper boundary of 70% volume)
     - Value Area Low (VAL - lower boundary of 70% volume)
  4. Institutional Footprint Summary: ACCUMULATION, DISTRIBUTION, NEUTRAL, ABSORPTION

Pure numpy/pandas with zero external dependencies.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger("analysis.volume_profile")


@dataclass
class VSASignal:
    name: str
    bias: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    bar_index: int
    date: str
    description: str
    confidence: int = 70


@dataclass
class VolumeProfileBucket:
    price_low: float
    price_high: float
    price_mid: float
    volume: float
    volume_pct: float
    is_poc: bool = False


@dataclass
class VolumeProfileReport:
    symbol: str
    ltp: float
    rvol_20d: float  # Relative Volume vs 20D SMA (e.g. 2.4x)
    rvol_50d: float
    volume_tier: str  # "ULTRA_HIGH" | "HIGH" | "NORMAL" | "DRY_UP"

    # Institutional Footprint
    footprint_bias: str  # "ACCUMULATION" | "DISTRIBUTION" | "ABSORPTION" | "NEUTRAL"
    footprint_score: int  # -100 to +100

    # Volume Profile Value Area
    poc_price: float  # Point of Control
    vah_price: float  # Value Area High (70%)
    val_price: float  # Value Area Low (70%)
    price_vs_value_area: str  # "ABOVE_VAH" | "INSIDE_VALUE_AREA" | "BELOW_VAL"

    # Order Flow & Delivery Signals
    cvd_divergence: Optional[str] = None  # "BULLISH_ABSORPTION" | "BEARISH_EXHAUSTION" | "NEUTRAL"
    delivery_pct: Optional[float] = None
    delivery_spike: bool = False

    # Signals
    vsa_signals: list[VSASignal] = field(default_factory=list)
    profile_buckets: list[VolumeProfileBucket] = field(default_factory=list)

    summary: str = ""
    takeaway: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── Volume Profile & POC Calculator ───────────────────────────


def compute_volume_profile(
    df: pd.DataFrame, num_bins: int = 12
) -> tuple[float, float, float, list[VolumeProfileBucket]]:
    """
    Computes approximate price-volume distribution (Volume Profile).
    Returns (poc_price, vah_price, val_price, buckets).
    """
    if df is None or len(df) < 5:
        return 0.0, 0.0, 0.0, []

    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    if "volume" not in df.columns:
        return 0.0, 0.0, 0.0, []
    vols = df["volume"].values
    if float(np.nansum(np.clip(vols, 0.0, None))) <= 0.0:
        return 0.0, 0.0, 0.0, []

    if len(df) == 0:
        return 0.0, 0.0, 0.0, []

    min_p = float(np.nanmin(lows)) if np.any(~np.isnan(lows)) else 0.0
    max_p = float(np.nanmax(highs)) if np.any(~np.isnan(highs)) else 0.0

    if max_p <= min_p or np.isnan(min_p) or np.isnan(max_p):
        last_close = float(closes[-1]) if len(closes) > 0 and not np.isnan(closes[-1]) else 0.0
        return last_close, last_close, last_close, []

    bin_size = (max_p - min_p) / num_bins
    if bin_size <= 0 or np.isnan(bin_size):
        last_close = float(closes[-1]) if len(closes) > 0 and not np.isnan(closes[-1]) else 0.0
        return last_close, last_close, last_close, []

    # Vectorized O(N + B) difference-array distribution across candle ranges (exact match to loop)
    lows_f = np.asarray(lows, dtype=np.float64)
    highs_f = np.asarray(highs, dtype=np.float64)
    vols_f = np.asarray(vols, dtype=np.float64)
    valid = np.isfinite(lows_f) & np.isfinite(highs_f) & np.isfinite(vols_f) & (vols_f > 0.0)
    diff = np.zeros(num_bins + 1, dtype=np.float64)
    if np.any(valid):
        lo_r = (lows_f[valid] - min_p) / bin_size
        hi_r = (highs_f[valid] - min_p) / bin_size
        s_bin = np.clip(lo_r, 0, num_bins - 1).astype(np.intp)
        e_bin = np.clip(hi_r, 0, num_bins - 1).astype(np.intp)
        ok_ord = e_bin >= s_bin
        if np.any(ok_ord):
            s_bin = s_bin[ok_ord]
            e_bin = e_bin[ok_ord]
            v_ok = vols_f[valid][ok_ord]
            vol_per_bin = v_ok / np.maximum(1, e_bin - s_bin + 1)
            np.add.at(diff, s_bin, vol_per_bin)
            np.add.at(diff, e_bin + 1, -vol_per_bin)
    bins_vol = np.cumsum(diff[:num_bins])

    total_vol = np.sum(bins_vol)
    if total_vol <= 0:
        total_vol = 1.0

    poc_idx = int(np.argmax(bins_vol))
    poc_price = min_p + (poc_idx + 0.5) * bin_size

    # Value area: 70% of total volume radiating outward from POC
    target_va_vol = total_vol * 0.70
    accumulated_vol = bins_vol[poc_idx]
    lower_idx = poc_idx
    upper_idx = poc_idx

    while accumulated_vol < target_va_vol and (lower_idx > 0 or upper_idx < num_bins - 1):
        next_low_vol = bins_vol[lower_idx - 1] if lower_idx > 0 else 0
        next_high_vol = bins_vol[upper_idx + 1] if upper_idx < num_bins - 1 else 0

        if next_high_vol >= next_low_vol and upper_idx < num_bins - 1:
            upper_idx += 1
            accumulated_vol += bins_vol[upper_idx]
        elif lower_idx > 0:
            lower_idx -= 1
            accumulated_vol += bins_vol[lower_idx]
        else:
            break

    val_price = min_p + lower_idx * bin_size
    vah_price = min_p + (upper_idx + 1) * bin_size

    # Form buckets
    buckets: list[VolumeProfileBucket] = []
    for b in range(num_bins):
        b_low = min_p + b * bin_size
        b_high = b_low + bin_size
        buckets.append(
            VolumeProfileBucket(
                price_low=round(b_low, 2),
                price_high=round(b_high, 2),
                price_mid=round((b_low + b_high) / 2.0, 2),
                volume=round(float(bins_vol[b]), 0),
                volume_pct=round(float((bins_vol[b] / total_vol) * 100), 1),
                is_poc=(b == poc_idx),
            )
        )

    return round(poc_price, 2), round(vah_price, 2), round(val_price, 2), buckets


# ── Volume Spread Analysis (VSA) Engine ─────────────────────────


def analyze_vsa(df: pd.DataFrame) -> list[VSASignal]:
    """
    Computes Volume Spread Analysis signals on recent bars.
    """
    if df is None or len(df) < 10:
        return []

    opens = df["open"].values
    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    if "volume" not in df.columns:
        return []
    vols = df["volume"].values
    if float(np.nansum(np.clip(vols, 0.0, None))) <= 0.0:
        return []
    dates = df["date"].astype(str).values if "date" in df.columns else [str(i) for i in df.index]

    spreads = highs - lows
    avg_vol_20 = np.mean(vols[-20:]) if len(vols) >= 20 else np.mean(vols)
    avg_spread_20 = np.mean(spreads[-20:]) if len(spreads) >= 20 else np.mean(spreads)

    signals: list[VSASignal] = []
    n = len(df)
    check_window = min(10, n)

    for i in range(n - check_window, n):
        c_vol = vols[i]
        c_spread = spreads[i]
        c_close = closes[i]
        c_open = opens[i]
        c_low = lows[i]

        vol_ratio = c_vol / avg_vol_20 if avg_vol_20 > 0 else 1.0
        spread_ratio = c_spread / avg_spread_20 if avg_spread_20 > 0 else 1.0

        # Close position in bar: 0.0 (at low) to 1.0 (at high)
        close_pos = (c_close - c_low) / c_spread if c_spread > 0 else 0.5

        # 1. Stopping Volume / Absorption (High Volume, Wide Spread, Close off lows near bottom)
        if vol_ratio > 1.8 and close_pos > 0.45 and c_close <= c_open and i > 5:
            # Check if prior bars were declining
            if closes[i - 1] < closes[i - 4]:
                signals.append(
                    VSASignal(
                        name="Absorption / Stopping Volume",
                        bias="BULLISH",
                        bar_index=i,
                        date=str(dates[i]),
                        description=f"Institutions stepped in to absorb heavy selling (RVOL {vol_ratio:.1f}x with close off low).",
                        confidence=85,
                    )
                )

        # 2. Effort vs Result (Very High Volume, Narrow Spread near Highs -> Distribution)
        if vol_ratio > 2.0 and spread_ratio < 0.75:
            if close_pos < 0.6:
                signals.append(
                    VSASignal(
                        name="Effort vs Result (Distribution)",
                        bias="BEARISH",
                        bar_index=i,
                        date=str(dates[i]),
                        description=f"Massive volume ({vol_ratio:.1f}x) failed to push price higher — institutional supply capping.",
                        confidence=80,
                    )
                )

        # 3. Volume Dry-Up on Pullback (Low Volume Test)
        if vol_ratio < 0.55 and spread_ratio < 0.7:
            # Check if overall trend is up
            if closes[i] > closes[max(0, i - 15)]:
                signals.append(
                    VSASignal(
                        name="Volume Dry-Up (Supply Exhaustion)",
                        bias="BULLISH",
                        bar_index=i,
                        date=str(dates[i]),
                        description=f"Low volume ({vol_ratio:.2f}x) pullback confirms lack of aggressive selling pressure.",
                        confidence=75,
                    )
                )

        # 4. Institutional Climax Breakout (High Volume, Wide Spread, Close near High)
        if vol_ratio > 2.2 and spread_ratio > 1.4 and close_pos > 0.8:
            signals.append(
                VSASignal(
                    name="Institutional Expansion Bar",
                    bias="BULLISH",
                    bar_index=i,
                    date=str(dates[i]),
                    description=f"Dominant institutional demand expansion bar (RVOL {vol_ratio:.1f}x closing at highs).",
                    confidence=90,
                )
            )

    return signals


# ── Full Volume Profile & VPA Analyzer ──────────────────────────


def analyze_volume_profile(
    symbol: str,
    df: Optional[pd.DataFrame] = None,
    exchange: str = "NSE",
    timeframe: str = "day",
) -> VolumeProfileReport:
    """
    Analyzes Volume Profile, RVOL, and Volume Spread Analysis (VSA).
    """
    if df is None or len(df) == 0:
        try:
            from market.history import get_ohlcv

            df = get_ohlcv(symbol, exchange=exchange, interval=timeframe, days=250)
        except Exception:
            df = None

    if df is None or len(df) < 10:
        return VolumeProfileReport(
            symbol=symbol,
            ltp=0.0,
            rvol_20d=0.0,
            rvol_50d=0.0,
            volume_tier="UNAVAILABLE",
            footprint_bias="UNAVAILABLE",
            footprint_score=0,
            poc_price=0.0,
            vah_price=0.0,
            val_price=0.0,
            price_vs_value_area="UNAVAILABLE",
            summary="Insufficient volume history.",
            takeaway="Awaiting active volume history.",
        )

    ltp = float(df["close"].iloc[-1])
    if "volume" not in df.columns:
        return VolumeProfileReport(
            symbol=symbol,
            ltp=ltp,
            rvol_20d=0.0,
            rvol_50d=0.0,
            volume_tier="UNAVAILABLE",
            footprint_bias="UNAVAILABLE",
            footprint_score=0,
            poc_price=0.0,
            vah_price=0.0,
            val_price=0.0,
            price_vs_value_area="UNAVAILABLE",
            summary="Volume column unavailable.",
            takeaway="Volume profile unavailable without verified volume series.",
        )
    vols = df["volume"].values
    if float(np.nansum(np.clip(vols, 0.0, None))) <= 0.0:
        return VolumeProfileReport(
            symbol=symbol,
            ltp=ltp,
            rvol_20d=0.0,
            rvol_50d=0.0,
            volume_tier="UNAVAILABLE",
            footprint_bias="UNAVAILABLE",
            footprint_score=0,
            poc_price=0.0,
            vah_price=0.0,
            val_price=0.0,
            price_vs_value_area="UNAVAILABLE",
            summary="Zero cumulative volume in series.",
            takeaway="Volume profile unavailable when traded volume is zero.",
        )

    # 1. RVOL
    current_vol = float(vols[-1])
    avg_20 = float(np.mean(vols[-21:-1])) if len(vols) >= 21 else float(np.mean(vols))
    avg_50 = float(np.mean(vols[-51:-1])) if len(vols) >= 51 else float(np.mean(vols))

    rvol_20 = current_vol / avg_20 if avg_20 > 0 else 0.0
    rvol_50 = current_vol / avg_50 if avg_50 > 0 else 0.0

    if rvol_20 >= 3.0:
        vol_tier = "ULTRA_HIGH"
    elif rvol_20 >= 1.8:
        vol_tier = "HIGH"
    elif rvol_20 < 0.6:
        vol_tier = "DRY_UP"
    else:
        vol_tier = "NORMAL"

    # 2. Volume Profile
    poc_price, vah_price, val_price, buckets = compute_volume_profile(df, num_bins=10)

    if ltp > vah_price:
        va_status = "ABOVE_VAH"
    elif ltp < val_price:
        va_status = "BELOW_VAL"
    else:
        va_status = "INSIDE_VALUE_AREA"

    # 3. VSA Signals
    vsa_signals = analyze_vsa(df)

    # 4. Footprint Bias & Score
    bull_signals = sum(1 for s in vsa_signals if s.bias == "BULLISH")
    bear_signals = sum(1 for s in vsa_signals if s.bias == "BEARISH")

    footprint_score = 0
    if va_status == "ABOVE_VAH":
        footprint_score += 25
    elif va_status == "BELOW_VAL":
        footprint_score -= 25

    if rvol_20 > 1.8 and df["close"].iloc[-1] > df["open"].iloc[-1]:
        footprint_score += 30
    elif rvol_20 > 1.8 and df["close"].iloc[-1] < df["open"].iloc[-1]:
        footprint_score -= 30

    footprint_score += (bull_signals - bear_signals) * 20
    footprint_score = max(-100, min(100, footprint_score))

    if footprint_score >= 35:
        footprint_bias = "ACCUMULATION"
    elif footprint_score <= -35:
        footprint_bias = "DISTRIBUTION"
    elif any(s.name == "Absorption / Stopping Volume" for s in vsa_signals):
        footprint_bias = "ABSORPTION"
    else:
        footprint_bias = "NEUTRAL"

    # Order Flow: Cumulative Volume Delta (CVD) & Delivery Analysis
    deltas = []
    for i in range(max(0, len(df) - 30), len(df)):
        h = float(df["high"].iloc[i]) if "high" in df.columns else float(df["close"].iloc[i])
        l = float(df["low"].iloc[i]) if "low" in df.columns else float(df["close"].iloc[i])
        c = float(df["close"].iloc[i])
        v = float(df["volume"].iloc[i]) if "volume" in df.columns else 1.0
        bar_range = max(0.01, h - l)
        pos = (c - l) / bar_range
        deltas.append(v * (2.0 * pos - 1.0))

    cum_delta = np.cumsum(deltas)
    price_change = float(df["close"].iloc[-1]) - float(df["close"].iloc[-min(len(df), 10)])
    cvd_change = float(cum_delta[-1] - cum_delta[0]) if len(cum_delta) > 0 else 0.0

    cvd_divergence = "NEUTRAL"
    if price_change <= 0 and cvd_change > 0:
        cvd_divergence = "BULLISH_ABSORPTION"
        footprint_score = min(100, footprint_score + 20)
    elif price_change >= 0 and cvd_change < 0:
        cvd_divergence = "BEARISH_EXHAUSTION"
        footprint_score = max(-100, footprint_score - 20)

    # Cash Delivery Analysis
    delivery_pct = None
    delivery_spike = False
    if "delivery_pct" in df.columns:
        delivery_pct = float(df["delivery_pct"].iloc[-1])
        avg_del = float(df["delivery_pct"].iloc[-15:-1].mean()) if len(df) >= 15 else 40.0
        delivery_spike = delivery_pct >= max(55.0, avg_del * 1.3)
    elif "delivery_quantity" in df.columns and "volume" in df.columns:
        cur_dq = float(df["delivery_quantity"].iloc[-1])
        cur_v = float(df["volume"].iloc[-1])
        delivery_pct = round((cur_dq / max(1.0, cur_v)) * 100.0, 1)
        delivery_spike = delivery_pct >= 55.0

    if delivery_spike:
        footprint_score = min(100, footprint_score + 15)

    # Summary
    summary = f"Volume is {vol_tier} (RVOL 20D: {rvol_20:.2f}x). POC at ₹{poc_price:.2f} (VAH: ₹{vah_price:.2f}, VAL: ₹{val_price:.2f}). Footprint: {footprint_bias} (Score: {footprint_score:+d}/100)."
    if va_status == "ABOVE_VAH":
        takeaway = f"Trading above Value Area High (₹{vah_price:.2f}) indicates aggressive institutional buying acceptance."
    elif va_status == "BELOW_VAL":
        takeaway = f"Trading below Value Area Low (₹{val_price:.2f}) reflects institutional rejection / breakdown."
    else:
        takeaway = f"Consolidating inside Value Area (₹{val_price:.2f} – ₹{vah_price:.2f}) around Point of Control ₹{poc_price:.2f}."

    return VolumeProfileReport(
        symbol=symbol,
        ltp=round(ltp, 2),
        rvol_20d=round(rvol_20, 2),
        rvol_50d=round(rvol_50, 2),
        volume_tier=vol_tier,
        footprint_bias=footprint_bias,
        footprint_score=footprint_score,
        poc_price=poc_price,
        vah_price=vah_price,
        val_price=val_price,
        price_vs_value_area=va_status,
        cvd_divergence=cvd_divergence,
        delivery_pct=delivery_pct,
        delivery_spike=delivery_spike,
        vsa_signals=vsa_signals[-5:],
        profile_buckets=buckets,
        summary=summary,
        takeaway=takeaway,
    )


def compute_developing_poc_migration(df: pd.DataFrame, num_bins: int = 12) -> dict[str, Any]:
    """
    Auction Market Theory (AMT) Developing POC Migration & 80% Rule Engine.
    Tracks whether Point of Control (d-POC) is actively migrating in the direction of
    price discovery, or if price is printing an unaccepted initiative auction trap.

    Returns:
      - poc_migration: 'ASCENDING' | 'DESCENDING' | 'STAGNANT_LOW' | 'STAGNANT_HIGH' | 'STABLE'
      - developing_poc: float
      - developing_vah: float
      - developing_val: float
      - is_value_accepted: bool
      - amt_80_rule_triggered: bool
      - amt_target: Optional[float]
    """
    res = {
        "poc_migration": "STABLE",
        "developing_poc": 0.0,
        "developing_vah": 0.0,
        "developing_val": 0.0,
        "is_value_accepted": True,
        "amt_80_rule_triggered": False,
        "amt_target": None,
        "amt_rule_direction": None,
    }
    if df is None or len(df) < 6:
        return res

    cols = {c.lower(): c for c in df.columns}
    if not all(k in cols for k in ("high", "low", "close")):
        return res

    n = len(df)
    slice1_end = max(3, n // 3)
    slice2_end = max(5, (2 * n) // 3)

    poc1, vah1, val1, _ = compute_volume_profile(df.iloc[:slice1_end], num_bins=num_bins)
    poc2, vah2, val2, _ = compute_volume_profile(df.iloc[:slice2_end], num_bins=num_bins)
    poc3, vah3, val3, _ = compute_volume_profile(df, num_bins=num_bins)

    res["developing_poc"] = round(poc3, 2)
    res["developing_vah"] = round(vah3, 2)
    res["developing_val"] = round(val3, 2)

    cur_close = float(df[cols["close"]].iloc[-1])
    day_high = float(df[cols["high"]].max())
    day_low = float(df[cols["low"]].min())

    # Developing POC Directional Migration
    if poc3 > poc2 * 1.002 and poc2 >= poc1 * 0.998:
        res["poc_migration"] = "ASCENDING"
    elif poc3 < poc2 * 0.998 and poc2 <= poc1 * 1.002:
        res["poc_migration"] = "DESCENDING"
    else:
        # Check for initiative auction failure / divergence
        if cur_close >= day_high * 0.995 and poc3 <= poc1 * 1.003:
            # Price at high of day, but volume acceptance remains anchored at lows
            res["poc_migration"] = "STAGNANT_LOW"
            res["is_value_accepted"] = False
        elif cur_close <= day_low * 1.005 and poc3 >= poc1 * 0.997:
            # Price at low of day, but volume acceptance remains anchored at highs
            res["poc_migration"] = "STAGNANT_HIGH"
            res["is_value_accepted"] = False
        else:
            res["poc_migration"] = "STABLE"

    # Auction Market Theory 80% Rule Check
    # If price opened or probed outside initial value area (val1, vah1) and subsequent
    # 2 completed bars close back inside (val1, vah1), probability of full traversal to opposite boundary is ~80%.
    if n >= 8 and val1 > 0 and vah1 > val1:
        early_low = float(df[cols["low"]].iloc[:slice1_end].min())
        early_high = float(df[cols["high"]].iloc[:slice1_end].max())
        c_recent = df[cols["close"]].iloc[-2:].to_numpy(dtype=float)

        # Probed below Value Area Low and re-accepted inside Value Area
        if early_low < val1 * 0.998 and np.all(c_recent > val1) and np.all(c_recent < vah1):
            res["amt_80_rule_triggered"] = True
            res["amt_target"] = round(vah1, 2)
            res["amt_rule_direction"] = "BULLISH_80_PCT_RULE"
        # Probed above Value Area High and re-accepted inside Value Area
        elif early_high > vah1 * 1.002 and np.all(c_recent < vah1) and np.all(c_recent > val1):
            res["amt_80_rule_triggered"] = True
            res["amt_target"] = round(val1, 2)
            res["amt_rule_direction"] = "BEARISH_80_PCT_RULE"

    return res


def compute_intraday_slot_rvol(
    df_intraday: pd.DataFrame,
    current_vol: Optional[float] = None,
    lookback_days: int = 20,
) -> float:
    """
    Computes Time-Segmented Intraday Relative Volume (RVOL_slot).
    Accounts for Dalal Street's non-linear U-shaped intraday volume distribution
    (morning 09:15-10:15 rush, midday 11:30-13:30 lull, afternoon 14:00-15:30 close).
    Compares the current bar's volume specifically against historical bars occurring at
    the exact same time-of-day slot over lookback_days.
    """
    if df_intraday is None or len(df_intraday) < 5:
        return 1.0

    vol_col = (
        "volume"
        if "volume" in df_intraday.columns
        else ("Volume" if "Volume" in df_intraday.columns else None)
    )
    if not vol_col:
        return 1.0

    curr_v = (
        float(current_vol)
        if (current_vol is not None and current_vol > 0)
        else float(df_intraday[vol_col].iloc[-1])
    )
    if curr_v <= 0:
        return 1.0

    idx = df_intraday.index
    if not hasattr(idx, "time"):
        try:
            df_intraday = df_intraday.copy()
            df_intraday.index = pd.to_datetime(df_intraday.index)
            idx = df_intraday.index
        except Exception:
            rolling_20 = df_intraday[vol_col].rolling(20, min_periods=5).mean().iloc[-1]
            return round(curr_v / max(1.0, float(rolling_20)), 2)

    try:
        target_time = idx[-1].time()
        same_slot_mask = [t.time() == target_time for t in idx[:-1]]
        slot_vols = df_intraday[vol_col].iloc[:-1][same_slot_mask]

        if len(slot_vols) >= 3:
            avg_slot_vol = float(slot_vols.tail(lookback_days).mean())
            if avg_slot_vol > 0:
                return round(curr_v / avg_slot_vol, 2)
    except Exception as e_suppressed:
        logger.debug(f"[analysis.volume_profile] Non-fatal slot volume error: {e_suppressed}")

    rolling_avg = df_intraday[vol_col].rolling(20, min_periods=5).mean().iloc[-1]
    return round(curr_v / max(1.0, float(rolling_avg)), 2)
