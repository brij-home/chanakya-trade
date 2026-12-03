"""
analysis/market_structure.py
────────────────────────────
Institutional Market Structure, Smart Money Concepts (SMC) & Price Action Engine.

Computes:
  1. Fractal Swing Highs & Swing Lows (Multi-bar pivot detection)
  2. Structural Regime: BULLISH (HH + HL), BEARISH (LH + LL), RANGING
  3. Structural Transitions:
     - MSS / CHoCH (Change of Character): Early trend reversal (Bottom/Top Fishing)
     - BOS (Break of Structure): Trend continuation breakouts
  4. Institutional Footprints:
     - Order Blocks (OB): Bullish Demand OB & Bearish Supply OB (with mitigation status)
     - Fair Value Gaps (FVG): 3-bar price imbalances with fill ratios
     - Liquidity Sweeps: False breakouts / stop hunts that reclaim the range
  5. Setup Pattern Classifier:
     - BREAKOUT_EXPANSION, PULLBACK_DEMAND_RETEST, BOTTOM_FISHING_SPRING,
       TOP_FISHING_UTAD, VCP_CONTRACTION

Accepts OHLCV DataFrame or fetches live/cached history via market.history.
"""

from __future__ import annotations
import logging

logger = logging.getLogger("analysis.market_structure")


from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import math
import numpy as np
import pandas as pd


# ── Data Models ───────────────────────────────────────────────


@dataclass
class SwingPoint:
    index: int
    date: str
    price: float
    type: str  # "HIGH" | "LOW"
    classification: str = ""  # "HH" | "LH" | "HL" | "LL"
    confirmed_at_idx: int = 0
    occurred_date: str = ""
    known_at_date: str = ""


@dataclass
class OrderBlock:
    type: str  # "DEMAND" | "SUPPLY"
    top: float
    bottom: float
    midpoint: float
    formed_date: str
    mitigated: bool = False
    volume_ratio: float = 1.0
    confluence_count: int = 1  # Number of aggregated overlapping blocks
    ote_price: float = 0.0  # 50% Mean Threshold (MT) / Optimal Trade Entry sweet spot
    is_unmitigated: bool = True
    has_fvg_confluence: bool = False
    quality_tier: str = "TIER_1_PRIME"  # "TIER_1_PRIME" | "TIER_2_VALID" | "TIER_3_WEAK"
    formed_idx: int = 0
    swept_liquidity: bool = False
    caused_bos: bool = False
    test_count: int = 0
    is_breaker: bool = False
    breaker_type: Optional[str] = None


@dataclass
class FairValueGap:
    type: str  # "BULLISH" | "BEARISH"
    top: float
    bottom: float
    size: float
    formed_date: str
    filled: bool = False
    formed_idx: int = 0
    confirmed_idx: int = 0
    occurred_date: str = ""
    known_at_date: str = ""
    ce_midpoint: float = 0.0
    ce_tapped: bool = False
    state: str = "OPEN"  # "OPEN" | "CE_TAPPED" | "MITIGATED" | "INVERTED"


@dataclass
class LiquiditySweep:
    type: (
        str  # "BULLISH_SWEEP" (Spring/Stop-hunt below low) | "BEARISH_SWEEP" (Upthrust above high)
    )
    swept_level: float
    reclaim_price: float
    date: str
    description: str


@dataclass
class InversionFVG:
    type: str  # "BULLISH_IFVG" | "BEARISH_IFVG"
    top: float
    bottom: float
    midpoint: float
    formed_date: str
    inverted_date: str
    formed_idx: int = 0
    inverted_idx: int = 0
    retested: bool = False
    invalidated: bool = False


@dataclass
class BalancedPriceRange:
    top: float
    bottom: float
    midpoint: float
    bias: str  # "BULLISH" | "BEARISH"
    formed_date: str


@dataclass
class BreakerBlock:
    type: str  # "BULLISH_BREAKER" | "BEARISH_BREAKER"
    top: float
    bottom: float
    midpoint: float
    formed_date: str
    broken_date: str
    volume_ratio: float = 1.0
    retested: bool = False
    invalidated: bool = False


@dataclass
class LiquidityPool:
    type: str  # "EQH" | "EQL"
    side: str  # "BSL" | "SSL"
    level: float
    touch_count: int = 2
    swept: bool = False


@dataclass
class MarketStructureReport:
    symbol: str
    ltp: float
    regime: str  # "BULLISH" | "BEARISH" | "RANGING"
    structure_score: int  # -100 (Extremely Bearish) to +100 (Extremely Bullish)
    setup_type: str  # "BREAKOUT_EXPANSION" | "PULLBACK_RETEST" | "BOTTOM_FISHING_SPRING" | "TOP_FISHING_UTAD" | "VCP_CONTRACTION" | "CONSOLIDATION"
    setup_confidence: int  # 0 - 100

    # Swings
    recent_swings: list[SwingPoint] = field(default_factory=list)
    last_swing_high: Optional[float] = None
    last_swing_low: Optional[float] = None

    # SMC Elements
    active_demand_zones: list[OrderBlock] = field(default_factory=list)
    active_supply_zones: list[OrderBlock] = field(default_factory=list)
    fair_value_gaps: list[FairValueGap] = field(default_factory=list)
    liquidity_sweeps: list[LiquiditySweep] = field(default_factory=list)

    # Signals & Key Levels
    choch_detected: bool = False
    choch_type: Optional[str] = None  # "BULLISH_CHOCH" | "BEARISH_CHOCH"
    bos_detected: bool = False
    bos_type: Optional[str] = None  # "BULLISH_BOS" | "BEARISH_BOS"

    nearest_support: float = 0.0
    nearest_resistance: float = 0.0
    invalidation_level: float = 0.0  # Stop-loss reference level
    target_1: float = 0.0
    target_2: float = 0.0
    risk_reward_ratio: float = 0.0

    # SMC 2.0 Dealing Range & Inducement Metrics
    dealing_range_equilibrium: float = 0.0
    discount_zone_low: float = 0.0
    discount_zone_high: float = 0.0
    in_discount_zone: bool = False
    inducement_level: Optional[float] = None
    inducement_swept: bool = False

    # Price Action Confirmation & Trap Filters
    confirmation_candle: Optional[str] = None  # e.g. "Hammer", "Bullish Engulfing", None
    confirmation_confirmed: bool = False  # True = a valid rejection candle is present
    divergence_type: Optional[str] = (
        None  # "BULLISH_REGULAR" | "BEARISH_REGULAR" | "BULLISH_HIDDEN" | "BEARISH_HIDDEN"
    )
    divergence_bias: Optional[str] = None  # "BULLISH" | "BEARISH"

    summary: str = ""
    actionable_trade_idea: str = ""

    # Advanced SMC 2.0 extensions (defaulted for full backward compatibility)
    inversion_fvgs: list[InversionFVG] = field(default_factory=list)
    balanced_price_ranges: list[BalancedPriceRange] = field(default_factory=list)
    breaker_blocks: list[BreakerBlock] = field(default_factory=list)
    liquidity_pools: list[LiquidityPool] = field(default_factory=list)

    @property
    def order_blocks(self) -> list[OrderBlock]:
        """Convenience property returning all active institutional order blocks."""
        return (self.active_demand_zones or []) + (self.active_supply_zones or [])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── Candlestick Confirmation & Divergence Detectors ─────────


def detect_confirmation_candle(
    df: pd.DataFrame,
    direction: str = "BULLISH",
) -> dict[str, Any]:
    """
    Detects a confirming rejection candle on the last 1–3 bars.

    Bullish patterns: Hammer, Bullish Engulfing, Bullish Pin Bar, Morning Star.
    Bearish patterns: Shooting Star, Bearish Engulfing, Bearish Pin Bar, Evening Star.

    Returns dict with:
        confirmed (bool)   — True if a valid pattern found
        pattern   (str)    — pattern name or "NONE"
        strength  (int)    — 0-100 confidence in pattern quality
    """
    result: dict[str, Any] = {"confirmed": False, "pattern": "NONE", "strength": 0}
    if df is None or len(df) < 2:
        return result

    try:
        # Use last 3 bars for multi-bar patterns
        last = df.iloc[-1]
        prev = df.iloc[-2]
        prev2 = df.iloc[-3] if len(df) >= 3 else prev

        c_o = float(last.get("open", last["close"]))
        c_c = float(last["close"])
        c_h = float(last.get("high", c_c))
        c_l = float(last.get("low", c_c))
        b_range = max(c_h - c_l, 0.0001)
        body = abs(c_c - c_o)
        upper_wick = c_h - max(c_o, c_c)
        lower_wick = min(c_o, c_c) - c_l

        p_o = float(prev.get("open", prev["close"]))
        p_c = float(prev["close"])
        p_h = float(prev.get("high", p_c))
        p_l = float(prev.get("low", p_c))

        if direction == "BULLISH":
            # 1. Hammer: lower wick >= 2x body, small upper wick, close > open preferred
            if lower_wick >= 2.0 * max(body, 0.0001) and upper_wick <= 0.3 * b_range:
                strength = min(95, 65 + int((lower_wick / b_range) * 40))
                result = {"confirmed": True, "pattern": "Hammer", "strength": strength}

            # 2. Bullish Engulfing: current bull bar fully engulfs prior bear bar
            elif c_c > c_o and p_c < p_o and c_c >= p_o and c_o <= p_c:
                strength = min(95, 70 + int((body / max(p_h - p_l, 0.0001)) * 25))
                result = {"confirmed": True, "pattern": "Bullish Engulfing", "strength": strength}

            # 3. Bullish Pin Bar: long lower wick (≥55% of range), tiny body at top
            elif lower_wick >= 0.55 * b_range and body <= 0.25 * b_range:
                result = {"confirmed": True, "pattern": "Bullish Pin Bar", "strength": 80}

            # 4. Morning Star (3-bar): big bear → small doji/inside → big bull
            elif len(df) >= 3:
                p2_o = float(prev2.get("open", prev2["close"]))
                p2_c = float(prev2["close"])
                p2_range = max(abs(p2_o - p2_c), 0.0001)
                p_body = abs(p_o - p_c)
                if (
                    p2_c < p2_o
                    and p_body <= 0.35 * p2_range
                    and c_c > c_o
                    and body >= 0.5 * p2_range
                ):
                    result = {"confirmed": True, "pattern": "Morning Star", "strength": 88}

        else:  # BEARISH
            # 1. Shooting Star: upper wick >= 2x body, small lower wick
            if upper_wick >= 2.0 * max(body, 0.0001) and lower_wick <= 0.3 * b_range:
                strength = min(95, 65 + int((upper_wick / b_range) * 40))
                result = {"confirmed": True, "pattern": "Shooting Star", "strength": strength}

            # 2. Bearish Engulfing: current bear bar fully engulfs prior bull bar
            elif c_c < c_o and p_c > p_o and c_c <= p_o and c_o >= p_c:
                strength = min(95, 70 + int((body / max(p_h - p_l, 0.0001)) * 25))
                result = {"confirmed": True, "pattern": "Bearish Engulfing", "strength": strength}

            # 3. Bearish Pin Bar: long upper wick (≥55% of range), tiny body at bottom
            elif upper_wick >= 0.55 * b_range and body <= 0.25 * b_range:
                result = {"confirmed": True, "pattern": "Bearish Pin Bar", "strength": 80}

            # 4. Evening Star (3-bar): big bull → small doji → big bear
            elif len(df) >= 3:
                p2_o = float(prev2.get("open", prev2["close"]))
                p2_c = float(prev2["close"])
                p2_range = max(abs(p2_o - p2_c), 0.0001)
                p_body = abs(p_o - p_c)
                if (
                    p2_c > p2_o
                    and p_body <= 0.35 * p2_range
                    and c_c < c_o
                    and body >= 0.5 * p2_range
                ):
                    result = {"confirmed": True, "pattern": "Evening Star", "strength": 88}

    except Exception as e_suppressed:
        logger.debug(f"[analysis.market_structure] Non-fatal exception suppressed: {e_suppressed}")

    return result


def detect_divergence(
    df: pd.DataFrame,
    rsi_period: int = 14,
    lookback: int = 20,
) -> dict[str, Any]:
    """
    Detects RSI divergence on the last `lookback` bars.

    Regular Bullish:  Price makes lower low, RSI makes higher low  → reversal up
    Regular Bearish:  Price makes higher high, RSI makes lower high → reversal down
    Hidden Bullish:   Price makes higher low, RSI makes lower low   → trend continuation up
    Hidden Bearish:   Price makes lower high, RSI makes higher high → trend continuation down

    Returns dict with:
        type  (str)  — "BULLISH_REGULAR" | "BEARISH_REGULAR" | "BULLISH_HIDDEN" | "BEARISH_HIDDEN" | "NONE"
        bias  (str)  — "BULLISH" | "BEARISH" | "NONE"
    """
    result: dict[str, Any] = {"type": "NONE", "bias": "NONE"}
    if df is None or len(df) < max(rsi_period + 5, lookback + 2):
        return result

    try:
        closes = df["close"].astype(float)
        highs = df["high"].astype(float) if "high" in df.columns else closes
        lows = df["low"].astype(float) if "low" in df.columns else closes

        # RSI(14)
        delta = closes.diff()
        gain = delta.clip(lower=0)
        loss = (-delta).clip(lower=0)
        avg_gain = gain.ewm(alpha=1 / rsi_period, min_periods=rsi_period, adjust=False).mean()
        avg_loss = loss.ewm(alpha=1 / rsi_period, min_periods=rsi_period, adjust=False).mean()
        rsi = 100 - (100 / (1 + avg_gain / avg_loss.replace(0, float("nan"))))

        # Use last `lookback` bars for pivot comparison
        window = min(lookback, len(df))
        w_df = df.iloc[-window:].copy()
        w_lows = lows.iloc[-window:].values
        w_highs = highs.iloc[-window:].values
        w_rsi = rsi.iloc[-window:].values
        n_w = len(w_df)

        if n_w < 6:
            return result

        # Detect fractal swing peaks and troughs in the window
        # 3-bar fractal: bar i is peak if high[i] > high[i-1] and high[i] >= high[i+1]
        peaks = []  # (index_in_window, price, rsi_val)
        troughs = []  # (index_in_window, price, rsi_val)

        for i in range(1, n_w - 1):
            if w_highs[i] > w_highs[i - 1] and w_highs[i] >= w_highs[i + 1]:
                # RSI at peak (check local 3-bar window for exact oscillator crest)
                r_crest = float(max(w_rsi[max(0, i - 1) : min(n_w, i + 2)]))
                peaks.append((i, float(w_highs[i]), r_crest))
            if w_lows[i] < w_lows[i - 1] and w_lows[i] <= w_lows[i + 1]:
                r_trough = float(min(w_rsi[max(0, i - 1) : min(n_w, i + 2)]))
                troughs.append((i, float(w_lows[i]), r_trough))

        # Check latest candle against last confirmed pivot if at a new extreme
        curr_price_high = float(w_highs[-1])
        curr_price_low = float(w_lows[-1])
        curr_rsi = float(w_rsi[-1])

        # 1. Bearish Regular Divergence: Price Higher High, RSI Lower High
        if len(peaks) >= 2:
            p_prior = peaks[-2]
            p_recent = peaks[-1]
            if p_recent[1] > p_prior[1] * 1.002 and p_recent[2] < p_prior[2] - 1.5:
                return {"type": "BEARISH_REGULAR", "bias": "BEARISH"}
            # Hidden Bearish Divergence: Price Lower High, RSI Higher High
            elif p_recent[1] < p_prior[1] * 0.998 and p_recent[2] > p_prior[2] + 1.5:
                return {"type": "BEARISH_HIDDEN", "bias": "BEARISH"}
        elif len(peaks) == 1:
            p_prior = peaks[0]
            if curr_price_high > p_prior[1] * 1.002 and curr_rsi < p_prior[2] - 2.0:
                return {"type": "BEARISH_REGULAR", "bias": "BEARISH"}

        # 2. Bullish Regular Divergence: Price Lower Low, RSI Higher Low
        if len(troughs) >= 2:
            t_prior = troughs[-2]
            t_recent = troughs[-1]
            if t_recent[1] < t_prior[1] * 0.998 and t_recent[2] > t_prior[2] + 1.5:
                return {"type": "BULLISH_REGULAR", "bias": "BULLISH"}
            # Hidden Bullish Divergence: Price Higher Low, RSI Lower Low
            elif t_recent[1] > t_prior[1] * 1.002 and t_recent[2] < t_prior[2] - 1.5:
                return {"type": "BULLISH_HIDDEN", "bias": "BULLISH"}
        elif len(troughs) == 1:
            t_prior = troughs[0]
            if curr_price_low < t_prior[1] * 0.998 and curr_rsi > t_prior[2] + 2.0:
                return {"type": "BULLISH_REGULAR", "bias": "BULLISH"}

    except Exception as e_suppressed:
        logger.debug(f"[analysis.market_structure] Non-fatal exception suppressed: {e_suppressed}")

    return result


# ── Core SMC Algorithms ───────────────────────────────────────


def find_swing_points(df: pd.DataFrame, window: int = 3) -> list[SwingPoint]:
    """
    Identifies fractal Swing Highs and Lows across an OHLCV DataFrame.
    window: Number of bars on either side that must be lower (for highs) or higher (for lows).
    """
    if df is None or len(df) < (window * 2 + 1):
        return []

    highs = df["high"].values
    lows = df["low"].values
    dates = df["date"].astype(str).values if "date" in df.columns else [str(i) for i in df.index]

    swings: list[SwingPoint] = []
    n = len(df)

    for i in range(window, n - window):
        # Swing High
        is_high = True
        for w in range(1, window + 1):
            if highs[i] <= highs[i - w] or highs[i] <= highs[i + w]:
                is_high = False
                break
        if is_high:
            conf_idx = i + window
            swings.append(
                SwingPoint(
                    index=i,
                    date=str(dates[i]),
                    price=float(highs[i]),
                    type="HIGH",
                    confirmed_at_idx=conf_idx,
                    occurred_date=str(dates[i]),
                    known_at_date=str(dates[conf_idx]),
                )
            )

        # Swing Low
        is_low = True
        for w in range(1, window + 1):
            if lows[i] >= lows[i - w] or lows[i] >= lows[i + w]:
                is_low = False
                break
        if is_low:
            conf_idx = i + window
            swings.append(
                SwingPoint(
                    index=i,
                    date=str(dates[i]),
                    price=float(lows[i]),
                    type="LOW",
                    confirmed_at_idx=conf_idx,
                    occurred_date=str(dates[i]),
                    known_at_date=str(dates[conf_idx]),
                )
            )

    # Sort chronologically by bar index
    swings.sort(key=lambda s: s.index)

    # Classify HH, LH, HL, LL
    last_high: Optional[float] = None
    last_low: Optional[float] = None

    for s in swings:
        if s.type == "HIGH":
            if last_high is None:
                s.classification = "HIGH"
            elif s.price > last_high:
                s.classification = "HH"
            else:
                s.classification = "LH"
            last_high = s.price
        elif s.type == "LOW":
            if last_low is None:
                s.classification = "LOW"
            elif s.price > last_low:
                s.classification = "HL"
            else:
                s.classification = "LL"
            last_low = s.price

    return swings


def _count_retest_visits(
    is_demand: bool,
    lows: np.ndarray,
    highs: np.ndarray,
    ob_bottom: float,
    ob_top: float,
    start_idx: int,
    end_idx: int,
) -> int:
    """Count distinct retest visits after price has displaced cleanly out of the OB zone."""
    left_zone = False
    in_zone = False
    visits = 0
    for j in range(start_idx, end_idx):
        if is_demand:
            is_outside = lows[j] > ob_top
            is_touch = lows[j] <= ob_top
        else:
            is_outside = highs[j] < ob_bottom
            is_touch = highs[j] >= ob_bottom
        if not left_zone:
            if is_outside:
                left_zone = True
            continue
        if is_touch and not in_zone:
            visits += 1
            in_zone = True
        elif is_outside:
            in_zone = False
    return visits


def _scan_raw_order_blocks(
    df: pd.DataFrame, swings: list[SwingPoint]
) -> tuple[list[OrderBlock], list[OrderBlock], list[tuple[OrderBlock, int]]]:
    """Shared raw OB scanner returning (demand_obs, supply_obs, mitigated_events)."""
    if df is None or len(df) < 5:
        return [], [], []

    opens = df["open"].values
    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    has_volume = "volume" in df.columns
    vols = df["volume"].values if has_volume else np.zeros(len(df), dtype=float)
    avg_vol = (
        float(np.mean(vols[-20:]))
        if has_volume and len(vols) >= 20
        else (float(np.mean(vols)) if has_volume else 0.0)
    )
    dates = df["date"].astype(str).values if "date" in df.columns else [str(i) for i in df.index]

    demand_obs: list[OrderBlock] = []
    supply_obs: list[OrderBlock] = []
    mitigated_events: list[tuple[OrderBlock, int]] = []

    bodies = np.abs(closes - opens)
    avg_body = np.mean(bodies[-20:]) if len(bodies) >= 20 else np.mean(bodies)
    n = len(df)

    for i in range(2, n - 2):
        # Strictly causal prior swings (confirmed at least 3 bars before bar i)
        prior_highs = [s.price for s in (swings or []) if s.type == "HIGH" and s.index + 3 < i]
        prior_lows = [s.price for s in (swings or []) if s.type == "LOW" and s.index + 3 < i]
        local_low = float(np.min(lows[max(0, i - 5) : i]))
        local_high = float(np.max(highs[max(0, i - 5) : i]))
        vol_ratio = float(vols[i] / avg_vol) if (has_volume and avg_vol > 0) else 0.0

        # Bullish Displacement: Last down candle before strong upward move
        up_displacement = (closes[i + 1] > highs[i]) and (bodies[i + 1] > avg_body * 1.3)
        if up_displacement and closes[i] <= opens[i]:
            ob_top = float(highs[i])
            ob_bottom = float(lows[i])
            ob_mid = (ob_top + ob_bottom) / 2.0

            mitigated = False
            mit_idx = n
            for j in range(i + 2, n):
                if closes[j] < ob_bottom:
                    mitigated = True
                    mit_idx = j
                    break

            test_count = _count_retest_visits(True, lows, highs, ob_bottom, ob_top, i + 1, mit_idx)
            ref_low = prior_lows[-1] if prior_lows else local_low
            swept_liq = any(
                lows[k] < ref_low and closes[k] >= ref_low for k in (i - 1, i) if k >= 0
            )
            caused_bos = bool(
                prior_highs and any(closes[j] > prior_highs[-1] for j in range(i + 1, mit_idx))
            )
            has_fvg = bool(i + 2 < n and highs[i] < lows[i + 2])
            if (swept_liq or caused_bos) and has_fvg and vol_ratio >= 1.2 and test_count <= 2:
                tier = "TIER_1_PRIME"
            elif has_fvg or caused_bos or swept_liq or vol_ratio >= 1.1:
                tier = "TIER_2_VALID"
            else:
                tier = "TIER_3_WEAK"

            ob = OrderBlock(
                type="DEMAND",
                top=ob_top,
                bottom=ob_bottom,
                midpoint=ob_mid,
                formed_date=str(dates[i]),
                mitigated=mitigated,
                volume_ratio=round(vol_ratio, 2),
                ote_price=round(ob_mid, 2),
                is_unmitigated=not mitigated,
                has_fvg_confluence=has_fvg,
                quality_tier=tier,
                formed_idx=i,
                swept_liquidity=swept_liq,
                caused_bos=caused_bos,
                test_count=test_count,
            )
            demand_obs.append(ob)
            if mitigated:
                mitigated_events.append((ob, mit_idx))

        # Bearish Displacement: Last up candle before strong downward move
        down_displacement = (closes[i + 1] < lows[i]) and (bodies[i + 1] > avg_body * 1.3)
        if down_displacement and closes[i] >= opens[i]:
            ob_top = float(highs[i])
            ob_bottom = float(lows[i])
            ob_mid = (ob_top + ob_bottom) / 2.0

            mitigated = False
            mit_idx = n
            for j in range(i + 2, n):
                if closes[j] > ob_top:
                    mitigated = True
                    mit_idx = j
                    break

            test_count = _count_retest_visits(False, lows, highs, ob_bottom, ob_top, i + 1, mit_idx)
            ref_high = prior_highs[-1] if prior_highs else local_high
            swept_liq = any(
                highs[k] > ref_high and closes[k] <= ref_high for k in (i - 1, i) if k >= 0
            )
            caused_bos = bool(
                prior_lows and any(closes[j] < prior_lows[-1] for j in range(i + 1, mit_idx))
            )
            has_fvg = bool(i + 2 < n and lows[i] > highs[i + 2])
            if (swept_liq or caused_bos) and has_fvg and vol_ratio >= 1.2 and test_count <= 2:
                tier = "TIER_1_PRIME"
            elif has_fvg or caused_bos or swept_liq or vol_ratio >= 1.1:
                tier = "TIER_2_VALID"
            else:
                tier = "TIER_3_WEAK"

            ob = OrderBlock(
                type="SUPPLY",
                top=ob_top,
                bottom=ob_bottom,
                midpoint=ob_mid,
                formed_date=str(dates[i]),
                mitigated=mitigated,
                volume_ratio=round(vol_ratio, 2),
                confluence_count=1,
                ote_price=round(ob_mid, 2),
                is_unmitigated=not mitigated,
                has_fvg_confluence=has_fvg,
                quality_tier=tier,
                formed_idx=i,
                swept_liquidity=swept_liq,
                caused_bos=caused_bos,
                test_count=test_count,
            )
            supply_obs.append(ob)
            if mitigated:
                mitigated_events.append((ob, mit_idx))

    return demand_obs, supply_obs, mitigated_events


def detect_order_blocks(
    df: pd.DataFrame, swings: list[SwingPoint]
) -> tuple[list[OrderBlock], list[OrderBlock]]:
    """
    Identifies unmitigated Bullish Demand and Bearish Supply Order Blocks with causal
    Sweep + BOS + FVG validation and test_count tracking.
    """
    demand_obs, supply_obs, _ = _scan_raw_order_blocks(df, swings)
    if not demand_obs and not supply_obs:
        return [], []

    agg_demand = aggregate_overlapping_order_blocks(demand_obs)
    agg_supply = aggregate_overlapping_order_blocks(supply_obs)

    valid_demand = [
        d
        for d in agg_demand
        if not d.mitigated
        and (
            d.quality_tier in ("TIER_1_PRIME", "TIER_2_VALID")
            or d.volume_ratio >= 1.1
            or d.confluence_count >= 2
            or (d.top - d.bottom) / (d.bottom or 1) >= 0.003
        )
    ]
    valid_demand.sort(key=lambda x: x.top, reverse=True)
    top_demand = sorted(valid_demand[:2], key=lambda x: x.bottom)

    valid_supply = [
        s
        for s in agg_supply
        if not s.mitigated
        and (
            s.quality_tier in ("TIER_1_PRIME", "TIER_2_VALID")
            or s.volume_ratio >= 1.1
            or s.confluence_count >= 2
            or (s.top - s.bottom) / (s.bottom or 1) >= 0.003
        )
    ]
    valid_supply.sort(key=lambda x: x.bottom)
    top_supply = valid_supply[:2]

    return top_demand, top_supply


def detect_breaker_blocks(
    df: pd.DataFrame, swings: Optional[list[SwingPoint]] = None
) -> list[BreakerBlock]:
    """Identify failed institutional OBs flipped into Breaker Blocks (Polarity Flip)."""
    if df is None or len(df) < 5:
        return []
    if swings is None:
        swings = find_swing_points(df)
    _, _, mitigated_events = _scan_raw_order_blocks(df, swings)
    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    dates = df["date"].astype(str).values if "date" in df.columns else [str(i) for i in df.index]
    n = len(df)
    breakers: list[BreakerBlock] = []
    for ob, mit_idx in mitigated_events:
        if not (
            ob.swept_liquidity or ob.caused_bos or ob.has_fvg_confluence or ob.volume_ratio >= 1.1
        ):
            continue
        if ob.type == "DEMAND":
            retested = any(highs[k] >= ob.bottom for k in range(mit_idx + 1, n))
            invalidated = any(closes[k] > ob.top for k in range(mit_idx + 1, n))
            breakers.append(
                BreakerBlock(
                    type="BEARISH_BREAKER",
                    top=ob.top,
                    bottom=ob.bottom,
                    midpoint=round(ob.midpoint, 4),
                    formed_date=ob.formed_date,
                    broken_date=str(dates[mit_idx]),
                    volume_ratio=ob.volume_ratio,
                    retested=retested,
                    invalidated=invalidated,
                )
            )
        else:
            retested = any(lows[k] <= ob.top for k in range(mit_idx + 1, n))
            invalidated = any(closes[k] < ob.bottom for k in range(mit_idx + 1, n))
            breakers.append(
                BreakerBlock(
                    type="BULLISH_BREAKER",
                    top=ob.top,
                    bottom=ob.bottom,
                    midpoint=round(ob.midpoint, 4),
                    formed_date=ob.formed_date,
                    broken_date=str(dates[mit_idx]),
                    volume_ratio=ob.volume_ratio,
                    retested=retested,
                    invalidated=invalidated,
                )
            )
    return breakers


def aggregate_overlapping_order_blocks(
    obs: list[OrderBlock], proximity_pct: float = 0.01
) -> list[OrderBlock]:
    """
    Combines nearby and overlapping unmitigated Order Blocks into unified institutional
    Confluence Zones (Clusters).
    """
    if not obs:
        return []

    sorted_obs = sorted(obs, key=lambda x: x.bottom)
    merged: list[OrderBlock] = []

    def _tier_rank(t: str) -> int:
        return {"TIER_1_PRIME": 1, "TIER_2_VALID": 2, "TIER_3_WEAK": 3}.get(t, 3)

    for ob in sorted_obs:
        if ob.mitigated:
            continue

        if not merged:
            merged.append(
                OrderBlock(
                    type=ob.type,
                    top=ob.top,
                    bottom=ob.bottom,
                    midpoint=(ob.top + ob.bottom) / 2.0,
                    formed_date=ob.formed_date,
                    mitigated=False,
                    volume_ratio=ob.volume_ratio,
                    confluence_count=1,
                    ote_price=round((ob.top + ob.bottom) / 2.0, 2),
                    is_unmitigated=True,
                    has_fvg_confluence=ob.has_fvg_confluence,
                    quality_tier=ob.quality_tier,
                    formed_idx=ob.formed_idx,
                    swept_liquidity=ob.swept_liquidity,
                    caused_bos=ob.caused_bos,
                    test_count=ob.test_count,
                )
            )
            continue

        prev = merged[-1]
        overlap = not (ob.bottom > prev.top and (ob.bottom - prev.top) / prev.top > proximity_pct)

        if overlap:
            new_top = max(prev.top, ob.top)
            new_bottom = min(prev.bottom, ob.bottom)
            new_mid = (new_top + new_bottom) / 2.0
            new_vol = max(prev.volume_ratio, ob.volume_ratio)
            best_tier = (
                prev.quality_tier
                if _tier_rank(prev.quality_tier) <= _tier_rank(ob.quality_tier)
                else ob.quality_tier
            )
            merged[-1] = OrderBlock(
                type=prev.type,
                top=new_top,
                bottom=new_bottom,
                midpoint=new_mid,
                formed_date=prev.formed_date,
                mitigated=False,
                volume_ratio=round(new_vol, 2),
                confluence_count=prev.confluence_count + 1,
                ote_price=round(new_mid, 2),
                is_unmitigated=True,
                has_fvg_confluence=bool(prev.has_fvg_confluence or ob.has_fvg_confluence),
                quality_tier=best_tier,
                formed_idx=max(prev.formed_idx, ob.formed_idx),
                swept_liquidity=bool(prev.swept_liquidity or ob.swept_liquidity),
                caused_bos=bool(prev.caused_bos or ob.caused_bos),
                test_count=min(prev.test_count, ob.test_count),
            )
        else:
            merged.append(
                OrderBlock(
                    type=ob.type,
                    top=ob.top,
                    bottom=ob.bottom,
                    midpoint=(ob.top + ob.bottom) / 2.0,
                    formed_date=ob.formed_date,
                    mitigated=False,
                    volume_ratio=ob.volume_ratio,
                    confluence_count=1,
                    ote_price=round((ob.top + ob.bottom) / 2.0, 2),
                    is_unmitigated=True,
                    has_fvg_confluence=ob.has_fvg_confluence,
                    quality_tier=ob.quality_tier,
                    formed_idx=ob.formed_idx,
                    swept_liquidity=ob.swept_liquidity,
                    caused_bos=ob.caused_bos,
                    test_count=ob.test_count,
                )
            )

    return merged


def detect_fair_value_gaps(df: pd.DataFrame) -> list[FairValueGap]:
    """
    Identifies 3-bar Fair Value Gaps (FVG) / Liquidity Imbalances with Consequent
    Encroachment (50% CE midpoint) and lifecycle state tracking.
    """
    if df is None or len(df) < 3:
        return []

    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    dates = df["date"].astype(str).values if "date" in df.columns else [str(i) for i in df.index]
    fvgs: list[FairValueGap] = []
    n = len(df)

    for i in range(len(df) - 2):
        # Bullish FVG
        if highs[i] < lows[i + 2]:
            gap_bottom = float(highs[i])
            gap_top = float(lows[i + 2])
            gap_size = gap_top - gap_bottom
            ce_mid = round((gap_top + gap_bottom) / 2.0, 4)

            filled = any(lows[j] <= gap_bottom for j in range(i + 3, n))
            ce_tapped = any(lows[j] <= ce_mid for j in range(i + 3, n))
            inverted = any(closes[j] < gap_bottom for j in range(i + 3, n))
            state = (
                "INVERTED"
                if inverted
                else ("MITIGATED" if filled else ("CE_TAPPED" if ce_tapped else "OPEN"))
            )

            fvgs.append(
                FairValueGap(
                    type="BULLISH",
                    top=gap_top,
                    bottom=gap_bottom,
                    size=gap_size,
                    formed_date=str(dates[i + 1]),
                    filled=filled,
                    formed_idx=i + 1,
                    confirmed_idx=i + 2,
                    occurred_date=str(dates[i + 1]),
                    known_at_date=str(dates[i + 2]),
                    ce_midpoint=ce_mid,
                    ce_tapped=ce_tapped,
                    state=state,
                )
            )

        # Bearish FVG
        elif lows[i] > highs[i + 2]:
            gap_top = float(lows[i])
            gap_bottom = float(highs[i + 2])
            gap_size = gap_top - gap_bottom
            ce_mid = round((gap_top + gap_bottom) / 2.0, 4)

            filled = any(highs[j] >= gap_top for j in range(i + 3, n))
            ce_tapped = any(highs[j] >= ce_mid for j in range(i + 3, n))
            inverted = any(closes[j] > gap_top for j in range(i + 3, n))
            state = (
                "INVERTED"
                if inverted
                else ("MITIGATED" if filled else ("CE_TAPPED" if ce_tapped else "OPEN"))
            )

            fvgs.append(
                FairValueGap(
                    type="BEARISH",
                    top=gap_top,
                    bottom=gap_bottom,
                    size=gap_size,
                    formed_date=str(dates[i + 1]),
                    filled=filled,
                    formed_idx=i + 1,
                    confirmed_idx=i + 2,
                    occurred_date=str(dates[i + 1]),
                    known_at_date=str(dates[i + 2]),
                    ce_midpoint=ce_mid,
                    ce_tapped=ce_tapped,
                    state=state,
                )
            )

    return fvgs


def detect_inversion_fvgs(
    df: pd.DataFrame, fvgs: Optional[list[FairValueGap]] = None
) -> list[InversionFVG]:
    """
    Detect Inversion Fair Value Gaps (IFVG): a Bullish FVG whose bottom is violated
    by a subsequent candle close flips into Bearish resistance, and vice versa.
    """
    if df is None or len(df) < 4:
        return []
    if fvgs is None:
        fvgs = detect_fair_value_gaps(df)
    if not fvgs:
        return []

    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    dates = df["date"].astype(str).values if "date" in df.columns else [str(i) for i in df.index]
    n = len(df)
    ifvgs: list[InversionFVG] = []

    for fvg in fvgs:
        start_j = fvg.formed_idx + 2
        if start_j >= n:
            continue
        if fvg.type == "BULLISH":
            inv_idx = next((j for j in range(start_j, n) if closes[j] < fvg.bottom), None)
            if inv_idx is not None:
                retested = any(
                    highs[k] >= fvg.bottom and lows[k] <= fvg.top for k in range(inv_idx + 1, n)
                )
                invalidated = any(closes[k] > fvg.top for k in range(inv_idx + 1, n))
                ifvgs.append(
                    InversionFVG(
                        type="BEARISH_IFVG",
                        top=fvg.top,
                        bottom=fvg.bottom,
                        midpoint=round((fvg.top + fvg.bottom) / 2.0, 4),
                        formed_date=fvg.formed_date,
                        inverted_date=str(dates[inv_idx]),
                        formed_idx=fvg.formed_idx,
                        inverted_idx=inv_idx,
                        retested=retested,
                        invalidated=invalidated,
                    )
                )
        else:
            inv_idx = next((j for j in range(start_j, n) if closes[j] > fvg.top), None)
            if inv_idx is not None:
                retested = any(
                    lows[k] <= fvg.top and highs[k] >= fvg.bottom for k in range(inv_idx + 1, n)
                )
                invalidated = any(closes[k] < fvg.bottom for k in range(inv_idx + 1, n))
                ifvgs.append(
                    InversionFVG(
                        type="BULLISH_IFVG",
                        top=fvg.top,
                        bottom=fvg.bottom,
                        midpoint=round((fvg.top + fvg.bottom) / 2.0, 4),
                        formed_date=fvg.formed_date,
                        inverted_date=str(dates[inv_idx]),
                        formed_idx=fvg.formed_idx,
                        inverted_idx=inv_idx,
                        retested=retested,
                        invalidated=invalidated,
                    )
                )
    return ifvgs


def detect_balanced_price_ranges(fvgs: list[FairValueGap]) -> list[BalancedPriceRange]:
    """Identify overlapping opposing open FVGs forming Balanced Price Ranges (BPR)."""
    if not fvgs:
        return []
    bulls = [f for f in fvgs if f.type == "BULLISH" and f.state != "INVERTED"]
    bears = [f for f in fvgs if f.type == "BEARISH" and f.state != "INVERTED"]
    bprs: list[BalancedPriceRange] = []
    for b in bulls:
        for s in bears:
            ov_bottom = max(b.bottom, s.bottom)
            ov_top = min(b.top, s.top)
            if ov_top > ov_bottom:
                newer_bull = b.formed_idx >= s.formed_idx
                bprs.append(
                    BalancedPriceRange(
                        top=round(ov_top, 4),
                        bottom=round(ov_bottom, 4),
                        midpoint=round((ov_top + ov_bottom) / 2.0, 4),
                        bias="BULLISH" if newer_bull else "BEARISH",
                        formed_date=b.formed_date if newer_bull else s.formed_date,
                    )
                )
    return bprs


def detect_liquidity_pools(
    swings: list[SwingPoint], atr_val: float = 0.0, tolerance_pct: float = 0.0025
) -> list[LiquidityPool]:
    """Cluster nearby swing highs (EQH / BSL) and lows (EQL / SSL) into resting liquidity pools."""
    if not swings:
        return []
    pools: list[LiquidityPool] = []
    for stype, pool_type, side in (("HIGH", "EQH", "BSL"), ("LOW", "EQL", "SSL")):
        pts = [s.price for s in swings if s.type == stype]
        if len(pts) < 2:
            continue
        used: set[int] = set()
        for idx, p in enumerate(pts):
            if idx in used or p <= 0:
                continue
            tol = max(atr_val * 0.25 if atr_val > 0 else 0.0, p * tolerance_pct)
            cluster = [p]
            for j in range(idx + 1, len(pts)):
                if j not in used and abs(pts[j] - p) <= tol:
                    cluster.append(pts[j])
                    used.add(j)
            if len(cluster) >= 2:
                used.add(idx)
                pools.append(
                    LiquidityPool(
                        type=pool_type,
                        side=side,
                        level=round(float(np.mean(cluster)), 2),
                        touch_count=len(cluster),
                    )
                )
    return pools


def detect_liquidity_sweeps(df: pd.DataFrame, swings: list[SwingPoint]) -> list[LiquiditySweep]:
    """
    Identifies Liquidity Sweeps (Stop Hunts / Wyckoff Springs / UTADs).
    Price temporarily trades below a key swing low or above a swing high,
    triggering retail stop orders, but immediately reclaims the level and closes back inside.
    """
    if df is None or len(df) < 5 or not swings:
        return []

    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    dates = df["date"].astype(str).values if "date" in df.columns else [str(i) for i in df.index]
    sweeps: list[LiquiditySweep] = []

    # Check the last 15 bars against confirmed older swing points
    recent_window = min(15, len(df))
    start_idx = len(df) - recent_window

    for i in range(start_idx, len(df)):
        c_low = lows[i]
        c_high = highs[i]
        c_close = closes[i]

        # Check Bullish Sweep (Spring): dipped below an older swing low, closed back above it
        for s in swings:
            if s.type == "LOW" and s.index < i - 3:
                if c_low < s.price and c_close > s.price:
                    sweeps.append(
                        LiquiditySweep(
                            type="BULLISH_SWEEP",
                            swept_level=float(s.price),
                            reclaim_price=float(c_close),
                            date=str(dates[i]),
                            description=f"Liquidity Sweep / Spring below ₹{s.price:.2f} swing low; closed strong at ₹{c_close:.2f}.",
                        )
                    )

            # Check Bearish Sweep (Upthrust): poked above an older swing high, closed back below it
            elif s.type == "HIGH" and s.index < i - 3:
                if c_high > s.price and c_close < s.price:
                    sweeps.append(
                        LiquiditySweep(
                            type="BEARISH_SWEEP",
                            swept_level=float(s.price),
                            reclaim_price=float(c_close),
                            date=str(dates[i]),
                            description=f"Liquidity Sweep / Upthrust above ₹{s.price:.2f} swing high; rejected down to ₹{c_close:.2f}.",
                        )
                    )

    return sweeps


# ── Full Market Structure Analyzer ────────────────────────────


def analyze_market_structure(
    symbol: str,
    df: Optional[pd.DataFrame] = None,
    exchange: str = "NSE",
    timeframe: str = "day",
) -> MarketStructureReport:
    """
    Comprehensive Market Structure & Smart Money Concepts (SMC) analyzer.
    Accepts an explicit DataFrame or fetches live OHLCV data.
    """
    if df is None or len(df) == 0:
        try:
            from market.history import get_ohlcv

            df = get_ohlcv(symbol, exchange=exchange, interval=timeframe, days=250)
        except Exception:
            df = None

    if df is not None and not df.empty:
        df = df.dropna(subset=["close"]).copy()

    if df is None or len(df) < 10:
        # Fallback safe report
        return MarketStructureReport(
            symbol=symbol,
            ltp=0.0,
            regime="RANGING",
            structure_score=0,
            setup_type="CONSOLIDATION",
            setup_confidence=40,
            summary="Insufficient historical price bars to compute institutional market structure.",
            actionable_trade_idea="Wait for sufficient data before taking structural entries.",
        )

    ltp_raw = float(df["close"].iloc[-1])
    if math.isnan(ltp_raw) or ltp_raw <= 0:
        try:
            from market.quotes import get_ltp

            live_p = get_ltp(f"{exchange}:{symbol}")
            ltp = float(live_p) if (live_p and not math.isnan(live_p) and live_p > 0) else None
        except Exception:
            ltp = None
    else:
        ltp = ltp_raw

    if not ltp or ltp <= 0:
        return MarketStructureReport(
            symbol=symbol,
            ltp=0.0,
            regime="UNAVAILABLE",
            structure_score=0,
            summary=f"LTP unavailable for {symbol} to compute market structure.",
            actionable_trade_idea="Awaiting market feed data.",
        )

    # 1. Swings (adaptive window based on sample length)
    swing_win = 2 if len(df) <= 60 else 3
    swings = find_swing_points(df, window=swing_win)
    recent_swings = swings[-8:] if swings else []

    high_swings = [s for s in swings if s.type == "HIGH"]
    low_swings = [s for s in swings if s.type == "LOW"]

    last_swing_high = high_swings[-1].price if high_swings else float(df["high"].max())
    last_swing_low = low_swings[-1].price if low_swings else float(df["low"].min())

    # 2. SMC Elements
    demand_obs, supply_obs = detect_order_blocks(df, swings)
    fvgs = [f for f in detect_fair_value_gaps(df) if not f.filled][-4:]

    # Enrich Order Blocks with FVG confluence and unmitigated status
    for ob in demand_obs:
        ob.is_unmitigated = not ob.mitigated
        # Check if any bullish FVG sits directly above or inside this demand block
        ob.has_fvg_confluence = any(
            f.type == "BULLISH" and abs(f.bottom - ob.top) <= (ob.top * 0.008) for f in fvgs
        )
        ob.quality_tier = (
            "TIER_1_PRIME"
            if (ob.is_unmitigated and ob.has_fvg_confluence)
            else ("TIER_2_VALID" if ob.is_unmitigated else "TIER_3_WEAK")
        )

    for ob in supply_obs:
        ob.is_unmitigated = not ob.mitigated
        ob.has_fvg_confluence = any(
            f.type == "BEARISH" and abs(f.top - ob.bottom) <= (ob.bottom * 0.008) for f in fvgs
        )
        ob.quality_tier = (
            "TIER_1_PRIME"
            if (ob.is_unmitigated and ob.has_fvg_confluence)
            else ("TIER_2_VALID" if ob.is_unmitigated else "TIER_3_WEAK")
        )

    active_demand = [ob for ob in demand_obs if ob.is_unmitigated][-3:]
    active_supply = [ob for ob in supply_obs if ob.is_unmitigated][-3:]
    sweeps = detect_liquidity_sweeps(df, swings)[-3:]

    # 3. Structural Regime Classification
    hh_count = sum(1 for s in recent_swings if s.classification == "HH")
    hl_count = sum(1 for s in recent_swings if s.classification == "HL")
    lh_count = sum(1 for s in recent_swings if s.classification == "LH")
    ll_count = sum(1 for s in recent_swings if s.classification == "LL")

    # Fast trend slope check
    closes = df["close"].values
    short_denom = closes[-min(10, len(closes))]
    if short_denom and not math.isnan(short_denom) and short_denom > 0:
        short_slope = (closes[-1] - short_denom) / short_denom
        if math.isnan(short_slope) or not math.isfinite(short_slope):
            short_slope = 0.0
    else:
        short_slope = 0.0

    structure_score = 0
    regime = "RANGING"
    slope_int = (
        int(short_slope * 200)
        if (not math.isnan(short_slope) and math.isfinite(short_slope))
        else 0
    )

    if (hh_count + hl_count) >= (lh_count + ll_count) + 2 or (
        short_slope > 0.05 and ltp > last_swing_high * 0.98
    ):
        regime = "BULLISH"
        structure_score = min(90, 40 + (hh_count + hl_count) * 12 + slope_int)
    elif (lh_count + ll_count) >= (hh_count + hl_count) + 2 or (
        short_slope < -0.05 and ltp < last_swing_low * 1.02
    ):
        regime = "BEARISH"
        structure_score = max(-90, -40 - (lh_count + ll_count) * 12 + slope_int)
    else:
        regime = "RANGING"
        structure_score = int((hh_count + hl_count - lh_count - ll_count) * 10)

    # 4. CHoCH & BOS Detection
    choch_detected = False
    choch_type = None
    bos_detected = False
    bos_type = None

    # CHoCH Bullish: Downtrend prior / LHs present, now price broke above the last swing high
    if (
        (lh_count >= 1 or regime == "BEARISH" or short_slope < 0)
        and high_swings
        and ltp > high_swings[-1].price
    ):
        choch_detected = True
        choch_type = "BULLISH_CHOCH"
        structure_score = max(35, structure_score + 35)

    # CHoCH Bearish: Uptrend prior / HLs present, now price broke below the last swing low
    elif (
        (hl_count >= 1 or regime == "BULLISH" or short_slope > 0)
        and low_swings
        and ltp < low_swings[-1].price
    ):
        choch_detected = True
        choch_type = "BEARISH_CHOCH"
        structure_score = min(-35, structure_score - 35)

    # BOS Bullish: Break of most recent confirmed High in existing uptrend
    elif regime == "BULLISH" and high_swings and ltp >= high_swings[-1].price:
        bos_detected = True
        bos_type = "BULLISH_BOS"
        structure_score += 15

    # BOS Bearish: Break of most recent confirmed Low in existing downtrend
    elif regime == "BEARISH" and low_swings and ltp <= low_swings[-1].price:
        bos_detected = True
        bos_type = "BEARISH_BOS"
        structure_score -= 15

    structure_score = max(-100, min(100, structure_score))

    # 5. Setup Type Classification
    setup_type = "CONSOLIDATION"
    setup_confidence = 50

    has_bull_sweep = any(s.type == "BULLISH_SWEEP" for s in sweeps)
    has_bear_sweep = any(s.type == "BEARISH_SWEEP" for s in sweeps)

    if has_bull_sweep and (choch_detected or structure_score > 0):
        setup_type = "BOTTOM_FISHING_SPRING"
        setup_confidence = 85
    elif has_bear_sweep and (choch_type == "BEARISH_CHOCH" or structure_score < -20):
        setup_type = "TOP_FISHING_UTAD"
        setup_confidence = 82
    elif bos_type == "BULLISH_BOS" or (regime == "BULLISH" and ltp >= last_swing_high * 0.99):
        setup_type = "BREAKOUT_EXPANSION"
        setup_confidence = 80
    elif (
        regime == "BULLISH"
        and active_demand
        and any(ob.bottom <= ltp <= ob.top * 1.02 for ob in active_demand)
    ):
        setup_type = "PULLBACK_RETEST"
        setup_confidence = 78
    elif bos_type == "BEARISH_BOS" or (regime == "BEARISH" and ltp <= last_swing_low * 1.01):
        setup_type = "BREAKDOWN_EXPANSION"
        setup_confidence = 78

    # 6. Key Levels, Invalidations & Payoff Targets
    supports = [ob.top for ob in active_demand if ob.top < ltp] + [
        s.price for s in low_swings if s.price < ltp
    ]
    nearest_support = max(supports) if supports else last_swing_low

    resistances = [ob.bottom for ob in active_supply if ob.bottom > ltp] + [
        s.price for s in high_swings if s.price > ltp
    ]
    nearest_resistance = min(resistances) if resistances else last_swing_high

    if nearest_resistance <= ltp:
        nearest_resistance = ltp * 1.06
    if nearest_support >= ltp:
        nearest_support = ltp * 0.94

    if structure_score >= 0:
        invalidation = nearest_support * 0.99
        risk = (
            max(0.01, ltp - invalidation)
            if not math.isnan(ltp)
            else max(0.01, invalidation * 0.015)
        )
        target_1 = ltp + (risk * 2.0)
        target_2 = ltp + (risk * 3.5)
        rr = round((target_1 - ltp) / risk, 2) if risk > 0 else 2.0
    else:
        invalidation = nearest_resistance * 1.01
        risk = (
            max(0.01, invalidation - ltp)
            if not math.isnan(ltp)
            else max(0.01, invalidation * 0.015)
        )
        target_1 = ltp - (risk * 2.0)
        target_2 = ltp - (risk * 3.5)
        rr = round((ltp - target_1) / risk, 2) if risk > 0 else 2.0

    # Advanced SMC 2.0 elements
    breakers = detect_breaker_blocks(df, swings)
    ifvgs = detect_inversion_fvgs(df, fvgs)
    bprs = detect_balanced_price_ranges(fvgs)
    last_atr = (
        float(np.mean((df["high"].tail(14) - df["low"].tail(14)).values)) if len(df) >= 14 else 0.0
    )
    liq_pools = detect_liquidity_pools(swings, atr_val=last_atr)

    # 7. Summary Synthesis
    summary_parts = [f"Structure is {regime} (Score: {structure_score:+d}/100)."]
    if choch_detected:
        summary_parts.append(f"⚠️ {choch_type} triggered — structural trend shift in progress.")
    elif bos_detected:
        summary_parts.append(f"🚀 {bos_type} active — momentum continuation confirmed.")
    if has_bull_sweep:
        summary_parts.append("🎯 Bullish Liquidity Sweep (Spring) detected below support.")
    if active_demand:
        summary_parts.append(
            f"🛡️ Key Demand Order Block at ₹{active_demand[-1].bottom:.1f}–₹{active_demand[-1].top:.1f}."
        )

    summary = " ".join(summary_parts)

    if structure_score > 20:
        action = f"Plan Long entry near ₹{ltp:.2f} (or on retest of ₹{nearest_support:.2f}). Invalidation Stop below ₹{invalidation:.2f}. Targets: ₹{target_1:.2f} (2R) and ₹{target_2:.2f} (3.5R)."
    elif structure_score < -20:
        action = f"Avoid fresh longs. For short/hedging: Enter near ₹{ltp:.2f}. Invalidation Stop above ₹{invalidation:.2f}. Targets: ₹{target_1:.2f} and ₹{target_2:.2f}."
    else:
        action = f"Consolidating inside range ₹{nearest_support:.2f} – ₹{nearest_resistance:.2f}. Await clear BOS or Liquidity Sweep before entering."

    # SMC 2.0 Dealing Range Equilibrium and Inducement
    range_high = max(last_swing_high, ltp)
    range_low = min(last_swing_low, ltp)
    dealing_range = max(1.0, range_high - range_low)
    equilibrium = round(range_low + dealing_range * 0.5, 2)
    discount_high = round(range_high - dealing_range * 0.50, 2)
    discount_low = round(range_high - dealing_range * 0.786, 2)
    in_discount = ltp <= equilibrium

    inducement_lvl = low_swings[-1].price if len(low_swings) >= 2 else None
    inducement_swept = any(
        sw.type == "BULLISH_SWEEP"
        and inducement_lvl
        and abs(sw.swept_level - inducement_lvl) <= (dealing_range * 0.03)
        for sw in sweeps
    )

    return MarketStructureReport(
        symbol=symbol,
        ltp=round(ltp, 2),
        regime=regime,
        structure_score=structure_score,
        setup_type=setup_type,
        setup_confidence=setup_confidence,
        recent_swings=recent_swings,
        last_swing_high=round(last_swing_high, 2),
        last_swing_low=round(last_swing_low, 2),
        active_demand_zones=active_demand,
        active_supply_zones=active_supply,
        fair_value_gaps=fvgs,
        liquidity_sweeps=sweeps,
        inversion_fvgs=ifvgs,
        balanced_price_ranges=bprs,
        breaker_blocks=breakers,
        liquidity_pools=liq_pools,
        choch_detected=choch_detected,
        choch_type=choch_type,
        bos_detected=bos_detected,
        bos_type=bos_type,
        nearest_support=round(nearest_support, 2),
        nearest_resistance=round(nearest_resistance, 2),
        invalidation_level=round(invalidation, 2),
        target_1=round(target_1, 2),
        target_2=round(target_2, 2),
        risk_reward_ratio=rr,
        dealing_range_equilibrium=equilibrium,
        discount_zone_low=discount_low,
        discount_zone_high=discount_high,
        in_discount_zone=in_discount,
        inducement_level=round(inducement_lvl, 2) if inducement_lvl else None,
        inducement_swept=inducement_swept,
        summary=summary,
        actionable_trade_idea=action,
        # Price Action Confirmation (candle rejection at key level)
        **_build_confirmation_fields(df, structure_score),
        # RSI Divergence (trap filter)
        **_build_divergence_fields(df, structure_score),
    )


def _build_confirmation_fields(df: pd.DataFrame, structure_score: int) -> dict[str, Any]:
    """Helper: compute confirmation candle fields for MarketStructureReport."""
    try:
        direction = "BULLISH" if structure_score >= 0 else "BEARISH"
        conf = detect_confirmation_candle(df, direction=direction)
        return {
            "confirmation_candle": conf["pattern"] if conf["confirmed"] else None,
            "confirmation_confirmed": conf["confirmed"],
        }
    except Exception:
        return {"confirmation_candle": None, "confirmation_confirmed": False}


def _build_divergence_fields(df: pd.DataFrame, structure_score: int) -> dict[str, Any]:
    """Helper: compute RSI divergence fields for MarketStructureReport."""
    try:
        div = detect_divergence(df)
        return {
            "divergence_type": div["type"] if div["type"] != "NONE" else None,
            "divergence_bias": div["bias"] if div["bias"] != "NONE" else None,
        }
    except Exception:
        return {"divergence_type": None, "divergence_bias": None}


# ── Multi-Timeframe (MTF) Alignment Matrix ────────────────────


def check_mtf_structural_alignment(
    symbol: str,
    exchange: str = "MCX",
    ltp: float = 0.0,
    direction: str = "BULLISH",
    df_5m: Optional[pd.DataFrame] = None,
    df_1h: Optional[pd.DataFrame] = None,
) -> dict[str, Any]:
    """
    3-Tier MTF Alignment Matrix: 5m → 15m → 1H cascade.

    Returns alignment_count (0–3): how many timeframes agree with `direction`.
    Callers should require alignment_count >= 2 for high-conviction trades.
    """
    if df_5m is not None and not isinstance(df_5m.index, pd.DatetimeIndex):
        df_5m = df_5m.copy()
        df_5m.index = pd.date_range(end=pd.Timestamp.now(), periods=len(df_5m), freq="5min")

    df_hourly = df_1h
    if df_hourly is None or df_hourly.empty:
        if df_5m is not None and len(df_5m) >= 24:
            try:
                # Resample 5m to 1h
                resampled = (
                    df_5m.resample("1h")
                    .agg(
                        {
                            "open": "first",
                            "high": "max",
                            "low": "min",
                            "close": "last",
                            "volume": "sum",
                        }
                    )
                    .dropna()
                )
                if len(resampled) >= 5:
                    df_hourly = resampled
            except Exception:
                df_hourly = None

    if df_hourly is None or df_hourly.empty:
        try:
            from market.history import get_ohlcv

            df_hourly = get_ohlcv(symbol, exchange=exchange, interval="1h", days=10)
        except Exception:
            df_hourly = None

    if df_hourly is None or len(df_hourly) < 5:
        return {
            "is_aligned": True,
            "htf_trend": "NEUTRAL",
            "wall_collision": False,
            "nearest_wall": 0.0,
            "distance_pct": 99.0,
            "reason": "Insufficient 1H data; defaulting to neutral",
            "alignment_count": 1,
            "tf_5m_trend": "NEUTRAL",
            "tf_15m_trend": "NEUTRAL",
        }

    closes = df_hourly["close"] if "close" in df_hourly.columns else df_hourly["Close"]
    highs = df_hourly["high"] if "high" in df_hourly.columns else df_hourly["High"]
    lows = df_hourly["low"] if "low" in df_hourly.columns else df_hourly["Low"]

    # 2. 1-Hour Trend Bias via EMAs (EMA 20 & EMA 50)
    ema20 = float(closes.ewm(span=min(20, len(closes)), adjust=False).mean().iloc[-1])
    ema50 = float(closes.ewm(span=min(50, len(closes)), adjust=False).mean().iloc[-1])
    cur_p = ltp if ltp > 0 else float(closes.iloc[-1])

    is_htf_bull = cur_p >= ema20 and ema20 >= ema50 * 0.998
    is_htf_bear = cur_p <= ema20 and ema20 <= ema50 * 1.002
    htf_trend = "BULLISH" if is_htf_bull else ("BEARISH" if is_htf_bear else "NEUTRAL")

    is_aligned = (direction == "BULLISH" and htf_trend != "BEARISH") or (
        direction == "BEARISH" and htf_trend != "BULLISH"
    )

    # 3. Detect 1-Hour Resistance / Support Walls (Swing Highs / Lows in last 48 bars)
    recent_lookback = min(48, len(df_hourly))
    recent_highs = highs.iloc[-recent_lookback:]
    recent_lows = lows.iloc[-recent_lookback:]

    wall_collision = False
    nearest_wall = 0.0
    dist_pct = 99.0

    if direction == "BULLISH":
        upper_walls = [float(h) for h in recent_highs if float(h) > cur_p]
        if upper_walls:
            nearest_wall = min(upper_walls)
            dist_pct = round(((nearest_wall - cur_p) / cur_p) * 100, 2)
            if dist_pct <= 0.35:
                wall_collision = True
    else:
        lower_walls = [float(l) for l in recent_lows if float(l) < cur_p]
        if lower_walls:
            nearest_wall = max(lower_walls)
            dist_pct = round(((cur_p - nearest_wall) / cur_p) * 100, 2)
            if dist_pct <= 0.35:
                wall_collision = True

    # ── Tier 2: 15-minute alignment (resample 5m → 15m) ────────
    alignment_count = 1 if is_aligned else 0  # 1H is tier 3
    tf_15m_trend = "NEUTRAL"
    tf_5m_trend = "NEUTRAL"

    if df_5m is not None and len(df_5m) >= 15:
        try:
            # 15-min: resample from 5m
            df_15m: Optional[pd.DataFrame] = None
            try:
                if hasattr(df_5m.index, "freq") or isinstance(df_5m.index, pd.DatetimeIndex):
                    df_15m = (
                        df_5m.resample("15min")
                        .agg(
                            {
                                "open": "first",
                                "high": "max",
                                "low": "min",
                                "close": "last",
                                "volume": "sum",
                            }
                        )
                        .dropna()
                    )
            except Exception:
                df_15m = None

            if df_15m is not None and len(df_15m) >= 5:
                c15 = df_15m["close"] if "close" in df_15m.columns else df_15m["Close"]
                ema9_15 = float(c15.ewm(span=min(9, len(c15)), adjust=False).mean().iloc[-1])
                ema21_15 = float(c15.ewm(span=min(21, len(c15)), adjust=False).mean().iloc[-1])
                ltp_15 = float(c15.iloc[-1])
                if ltp_15 >= ema9_15 and ema9_15 >= ema21_15 * 0.998:
                    tf_15m_trend = "BULLISH"
                elif ltp_15 <= ema9_15 and ema9_15 <= ema21_15 * 1.002:
                    tf_15m_trend = "BEARISH"

                if (direction == "BULLISH" and tf_15m_trend == "BULLISH") or (
                    direction == "BEARISH" and tf_15m_trend == "BEARISH"
                ):
                    alignment_count += 1

            # ── Tier 1: 5-minute CHoCH / momentum check ─────────
            c5 = df_5m["close"] if "close" in df_5m.columns else df_5m["Close"]
            h5 = df_5m["high"] if "high" in df_5m.columns else df_5m["High"]
            l5 = df_5m["low"] if "low" in df_5m.columns else df_5m["Low"]

            # Simple 5m CHoCH: compare last 5 bars to prior 5 bars
            if len(c5) >= 10:
                recent5 = c5.iloc[-5:]
                prior5 = c5.iloc[-10:-5]
                recent_high = float(h5.iloc[-5:].max())
                recent_low = float(l5.iloc[-5:].min())
                prior_high = float(h5.iloc[-10:-5].max())
                prior_low = float(l5.iloc[-10:-5].min())

                # 5m Bullish: recent low > prior low AND recent close > prior close avg
                if recent_low > prior_low * 1.001 and float(recent5.mean()) > float(prior5.mean()):
                    tf_5m_trend = "BULLISH"
                # 5m Bearish: recent high < prior high AND recent close < prior close avg
                elif recent_high < prior_high * 0.999 and float(recent5.mean()) < float(
                    prior5.mean()
                ):
                    tf_5m_trend = "BEARISH"

                if (direction == "BULLISH" and tf_5m_trend == "BULLISH") or (
                    direction == "BEARISH" and tf_5m_trend == "BEARISH"
                ):
                    alignment_count += 1

        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.market_structure] Non-fatal exception suppressed: {e_suppressed}"
            )

    # Composite alignment: require >= 2/3 timeframes aligned for strong conviction
    is_aligned_composite = alignment_count >= 2 or (
        is_aligned and not wall_collision  # 1H aligned + no wall = acceptable
    )

    return {
        "is_aligned": is_aligned_composite,
        "is_htf_aligned": is_aligned,
        "htf_trend": htf_trend,
        "tf_15m_trend": tf_15m_trend,
        "tf_5m_trend": tf_5m_trend,
        "alignment_count": alignment_count,  # 0–3
        "wall_collision": wall_collision,
        "nearest_wall": nearest_wall,
        "distance_pct": dist_pct,
        "ema20": round(ema20, 2),
        "ema50": round(ema50, 2),
    }


def compute_mtf_alignment(
    df_5m: Optional[pd.DataFrame] = None,
    df_15m: Optional[pd.DataFrame] = None,
    df_daily: Optional[pd.DataFrame] = None,
    direction: str = "BULLISH",
) -> dict[str, Any]:
    """
    Computes Multi-Timeframe (MTF) trend alignment across 5m, 15m, and Daily/1H.

    Returns:
        alignment_count (int): 0 to 3
        opposing_trend (Optional[str]): e.g. "BEARISH" if direction is BULLISH but HTF is strongly BEARISH.
        tf_5m_trend (str): "BULLISH" | "BEARISH" | "NEUTRAL"
        tf_15m_trend (str): "BULLISH" | "BEARISH" | "NEUTRAL"
        htf_trend (str): "BULLISH" | "BEARISH" | "NEUTRAL"
    """
    tf_5m_trend = "NEUTRAL"
    tf_15m_trend = "NEUTRAL"
    htf_trend = "NEUTRAL"

    # 1. 5-Minute Trend / Momentum
    if df_5m is not None and len(df_5m) >= 5:
        try:
            c5 = df_5m["close"] if "close" in df_5m.columns else df_5m["Close"]
            if len(c5) >= 10:
                recent5 = c5.iloc[-5:]
                prior5 = c5.iloc[-10:-5]
                if float(recent5.mean()) > float(prior5.mean()) and float(c5.iloc[-1]) >= float(
                    recent5.mean()
                ):
                    tf_5m_trend = "BULLISH"
                elif float(recent5.mean()) < float(prior5.mean()) and float(c5.iloc[-1]) <= float(
                    recent5.mean()
                ):
                    tf_5m_trend = "BEARISH"
            elif len(c5) >= 5:
                if float(c5.iloc[-1]) > float(c5.iloc[0]):
                    tf_5m_trend = "BULLISH"
                elif float(c5.iloc[-1]) < float(c5.iloc[0]):
                    tf_5m_trend = "BEARISH"
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.market_structure] Non-fatal exception suppressed: {e_suppressed}"
            )

    # 2. 15-Minute Trend via EMA 9 / EMA 21
    df_15 = df_15m
    if (df_15 is None or df_15.empty) and df_5m is not None and len(df_5m) >= 15:
        try:
            if hasattr(df_5m.index, "freq") or isinstance(df_5m.index, pd.DatetimeIndex):
                df_15 = (
                    df_5m.resample("15min")
                    .agg(
                        {
                            "open": "first",
                            "high": "max",
                            "low": "min",
                            "close": "last",
                            "volume": "sum",
                        }
                    )
                    .dropna()
                )
        except Exception:
            df_15 = None

    if df_15 is not None and len(df_15) >= 5:
        try:
            c15 = df_15["close"] if "close" in df_15.columns else df_15["Close"]
            if c15.nunique() > 1 and float(c15.std()) > 1e-4:
                ema9_15 = float(c15.ewm(span=min(9, len(c15)), adjust=False).mean().iloc[-1])
                ema21_15 = float(c15.ewm(span=min(21, len(c15)), adjust=False).mean().iloc[-1])
                ltp_15 = float(c15.iloc[-1])
                if ltp_15 >= ema9_15 and ema9_15 >= ema21_15 * 0.998:
                    tf_15m_trend = "BULLISH"
                elif ltp_15 <= ema9_15 and ema9_15 <= ema21_15 * 1.002:
                    tf_15m_trend = "BEARISH"
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.market_structure] Non-fatal exception suppressed: {e_suppressed}"
            )

    # 3. Daily / Higher Timeframe Trend via EMA 20 / EMA 50
    if df_daily is not None and len(df_daily) >= 10:
        try:
            cd = df_daily["close"] if "close" in df_daily.columns else df_daily["Close"]
            if cd.nunique() > 1 and float(cd.std()) > 1e-4:
                ema20_d = float(cd.ewm(span=min(20, len(cd)), adjust=False).mean().iloc[-1])
                ema50_d = float(cd.ewm(span=min(50, len(cd)), adjust=False).mean().iloc[-1])
                ltp_d = float(cd.iloc[-1])
                if ltp_d >= ema20_d and ema20_d >= ema50_d * 0.998:
                    htf_trend = "BULLISH"
                elif ltp_d <= ema20_d and ema20_d <= ema50_d * 1.002:
                    htf_trend = "BEARISH"
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.market_structure] Non-fatal exception suppressed: {e_suppressed}"
            )

    # Alignment count
    dir_norm = (direction or "BULLISH").upper()
    trends = [tf_5m_trend, tf_15m_trend, htf_trend]
    alignment_count = sum(1 for t in trends if t == dir_norm)

    opposing_trend: Optional[str] = None
    if dir_norm in ("BULLISH", "LONG", "BUY"):
        # Opposing if both 15m and Daily are Bearish
        if tf_15m_trend == "BEARISH" and htf_trend == "BEARISH":
            opposing_trend = "BEARISH (15m & Daily HTF downtrend)"
    else:
        # Opposing if both 15m and Daily are Bullish
        if tf_15m_trend == "BULLISH" and htf_trend == "BULLISH":
            opposing_trend = "BULLISH (15m & Daily HTF uptrend)"

    return {
        "alignment_count": alignment_count,
        "opposing_trend": opposing_trend,
        "tf_5m_trend": tf_5m_trend,
        "tf_15m_trend": tf_15m_trend,
        "htf_trend": htf_trend,
    }


@dataclass
class StructuralLocationConfluence:
    """Structured multi-factor location & opposing-wall readout at current price."""

    is_valid_location: bool
    has_strong_location: bool
    at_order_block: bool
    in_fib_ote: bool
    in_fvg: bool
    at_liquidity_sweep: bool
    has_opposing_wall: bool
    opposing_wall_reason: Optional[str]
    fib_retracement_pct: Optional[float]
    nearest_ob_zone: Optional[tuple[float, float]]
    location_tags: list[str]
    location_score: int


def evaluate_structural_location(
    df: Optional[pd.DataFrame],
    *,
    spot: float,
    direction: str = "BULLISH",
    vwap: float = 0.0,
    pdh: float = 0.0,
    pdl: float = 0.0,
    gex_data: Optional[dict[str, Any]] = None,
    htf_df: Optional[pd.DataFrame] = None,
    vp_data: Optional[Any] = None,
    vol_oi_ratio: float = 0.0,
    iv_val: Optional[float] = None,
    rvol_val: float = 1.0,
) -> StructuralLocationConfluence:
    """
    Evaluates whether spot/recent pullback is anchored at high-confluence structural
    locations (unmitigated OB, Fib 0.50-0.786 OTE, FVG, Liquidity Sweep, HTF Value Area,
    GEX Put/Call Walls & Gamma Flip, VWAP/PDH/PDL) while flagging immediate opposing
    Supply/Demand OB or positive-gamma pin wall overhead/floor traps.
    """
    empty = StructuralLocationConfluence(
        is_valid_location=False,
        has_strong_location=False,
        at_order_block=False,
        in_fib_ote=False,
        in_fvg=False,
        at_liquidity_sweep=False,
        has_opposing_wall=False,
        opposing_wall_reason=None,
        fib_retracement_pct=None,
        nearest_ob_zone=None,
        location_tags=[],
        location_score=0,
    )
    if df is None or len(df) < 6 or spot <= 0:
        return empty

    norm_df = df.copy()
    norm_df.columns = [str(c).lower() for c in norm_df.columns]
    if not all(col in norm_df.columns for col in ("open", "high", "low", "close")):
        return empty

    is_bull = str(direction or "BULLISH").upper() in ("BULLISH", "LONG", "BUY")
    tags: list[str] = []
    score = 0

    recent_low = float(norm_df["low"].iloc[-min(2, len(norm_df)) :].min())
    recent_high = float(norm_df["high"].iloc[-min(2, len(norm_df)) :].max())
    probe_px = recent_low if is_bull else recent_high

    # 1. Fib Optimal Trade Entry (0.50 - 0.786 retracement of active impulse leg)
    in_fib_ote = False
    fib_retr_pct: Optional[float] = None
    look_n = min(40, len(norm_df))
    leg_df = norm_df.iloc[-look_n:]
    leg_low = float(leg_df["low"].min())
    leg_high = float(leg_df["high"].max())
    leg_rng = leg_high - leg_low
    if leg_rng > spot * 0.0025:
        if is_bull:
            retr = (leg_high - probe_px) / leg_rng
        else:
            retr = (probe_px - leg_low) / leg_rng
        if 0.0 <= retr <= 1.0:
            fib_retr_pct = round(retr * 100.0, 1)
        if 0.60 <= retr <= 0.79:
            in_fib_ote = True
            tags.append(f"FIB_OTE_{fib_retr_pct:.0f}%")
            score += 12
        elif 0.48 <= retr < 0.60:
            in_fib_ote = True
            tags.append(f"FIB_50_RETRACE_{fib_retr_pct:.0f}%")
            score += 8

    # 2. SMC Swings, Unmitigated Order Blocks, FVG & Liquidity Sweeps
    at_ob = False
    in_fvg = False
    at_sweep = False
    has_opp_wall = False
    opp_reason: Optional[str] = None
    nearest_ob: Optional[tuple[float, float]] = None

    try:
        swing_win = 2 if len(norm_df) <= 60 else 3
        swings = find_swing_points(norm_df, window=swing_win)
        demand_obs, supply_obs = detect_order_blocks(norm_df, swings)
        active_dem = [ob for ob in demand_obs if not getattr(ob, "mitigated", False)]
        active_sup = [ob for ob in supply_obs if not getattr(ob, "mitigated", False)]

        aligned_obs = active_dem if is_bull else active_sup
        opposing_obs = active_sup if is_bull else active_dem

        for ob in reversed(aligned_obs[-5:]):
            lo = float(ob.bottom)
            hi = float(ob.top)
            if lo * 0.9965 <= probe_px <= hi * 1.0035 or lo * 0.9965 <= spot <= hi * 1.0035:
                at_ob = True
                nearest_ob = (round(lo, 2), round(hi, 2))
                tags.append("DEMAND_OB" if is_bull else "SUPPLY_OB")
                score += 12
                break

        for ob in reversed(opposing_obs[-5:]):
            lo = float(ob.bottom)
            hi = float(ob.top)
            if is_bull and 0 < (lo - spot) <= (spot * 0.0035):
                has_opp_wall = True
                opp_reason = f"Unmitigated Supply OB overhead ₹{lo:,.1f}-₹{hi:,.1f} (<0.35% away)"
                break
            if (not is_bull) and 0 < (spot - hi) <= (spot * 0.0035):
                has_opp_wall = True
                opp_reason = f"Unmitigated Demand OB floor ₹{lo:,.1f}-₹{hi:,.1f} (<0.35% away)"
                break

        fvgs = [f for f in detect_fair_value_gaps(norm_df) if not getattr(f, "filled", False)]
        want_fvg = "BULLISH" if is_bull else "BEARISH"
        for fvg in reversed(fvgs[-5:]):
            if getattr(fvg, "type", "") == want_fvg:
                if float(fvg.bottom) * 0.997 <= probe_px <= float(fvg.top) * 1.003:
                    in_fvg = True
                    tags.append("BULL_FVG_FILL" if is_bull else "BEAR_FVG_FILL")
                    score += 8
                    break

        sweeps = detect_liquidity_sweeps(norm_df, swings)
        want_sw = "BULLISH_SWEEP" if is_bull else "BEARISH_SWEEP"
        for sw in reversed(sweeps[-3:]):
            if want_sw in str(getattr(sw, "type", "")):
                at_sweep = True
                tags.append("LIQ_SWEEP_LOW" if is_bull else "LIQ_SWEEP_HIGH")
                score += 10
                break

        # 2b. Inversion FVGs (IFVG), Breaker Blocks, Balanced Price Ranges (BPR) & EQH/EQL
        loc_fvgs = detect_fair_value_gaps(norm_df)
        loc_ifvgs = detect_inversion_fvgs(norm_df, loc_fvgs)
        want_ifvg = "BULLISH_IFVG" if is_bull else "BEARISH_IFVG"
        for iv in reversed(loc_ifvgs[-4:]):
            if not iv.invalidated and iv.type == want_ifvg:
                if (iv.bottom * 0.998 <= probe_px <= iv.top * 1.002) or (
                    iv.bottom * 0.998 <= spot <= iv.top * 1.002
                ):
                    in_fvg = True
                    tags.append("IFVG_BULL_FLIP" if is_bull else "IFVG_BEAR_FLIP")
                    score += 9
                    break

        loc_breakers = detect_breaker_blocks(norm_df, swings)
        want_br = "BULLISH_BREAKER" if is_bull else "BEARISH_BREAKER"
        for br in reversed(loc_breakers[-4:]):
            if not br.invalidated and br.type == want_br:
                if (br.bottom * 0.998 <= probe_px <= br.top * 1.002) or (
                    br.bottom * 0.998 <= spot <= br.top * 1.002
                ):
                    at_ob = True
                    tags.append(want_br)
                    nearest_ob = nearest_ob or f"₹{br.bottom:.1f}-₹{br.top:.1f}"
                    score += 8
                    break

        loc_bprs = detect_balanced_price_ranges(loc_fvgs)
        for bpr in reversed(loc_bprs[-3:]):
            if (bpr.bottom * 0.998 <= probe_px <= bpr.top * 1.002) or (
                bpr.bottom * 0.998 <= spot <= bpr.top * 1.002
            ):
                tags.append("BPR_RETEST")
                score += 7
                break

        loc_atr = (
            float(np.mean((norm_df["high"].tail(14) - norm_df["low"].tail(14)).values))
            if len(norm_df) >= 14
            else 0.0
        )
        for lp in detect_liquidity_pools(swings, atr_val=loc_atr):
            if (
                is_bull
                and lp.type == "EQH"
                and lp.level > spot
                and (lp.level - spot) / spot <= 0.004
            ):
                tags.append("EQH_TARGET_MAGNET")
                break
            if (
                (not is_bull)
                and lp.type == "EQL"
                and lp.level < spot
                and (spot - lp.level) / spot <= 0.004
            ):
                tags.append("EQL_TARGET_MAGNET")
                break
    except Exception as e_smc:
        logger.debug(f"[analysis.market_structure] Structural location check skipped: {e_smc}")

    # 3. Structural Reference Anchors (VWAP / PDH / PDL — check pullback wick or spot proximity)
    if vwap > 0 and (abs(probe_px - vwap) / vwap <= 0.0035 or abs(spot - vwap) / vwap <= 0.0035):
        tags.append("VWAP_RETEST")
        score += 5
    if pdh > 0 and (abs(probe_px - pdh) / pdh <= 0.004 or abs(spot - pdh) / pdh <= 0.004):
        tags.append("PDH_RETEST" if is_bull else "PDH_SUPPLY")
        score += 6
    if pdl > 0 and (abs(probe_px - pdl) / pdl <= 0.004 or abs(spot - pdl) / pdl <= 0.004):
        tags.append("PDL_DEMAND" if is_bull else "PDL_RETEST")
        score += 6

    # 4. GEX / Dealer Gamma Flip & Call/Put OI Wall Magnets
    if isinstance(gex_data, dict) and gex_data:
        cw = float(gex_data.get("call_wall") or gex_data.get("gex_call_wall") or 0.0)
        pw = float(gex_data.get("put_wall") or gex_data.get("gex_put_wall") or 0.0)
        flip = float(gex_data.get("gex_flip_strike") or gex_data.get("zero_gamma_level") or 0.0)
        gex_reg = str(gex_data.get("gamma_regime") or "").upper()
        is_unpin_squeeze = bool(
            float(vol_oi_ratio or 0.0) >= 2.5
            or float(rvol_val or 0.0) >= 2.0
            or (iv_val is not None and float(iv_val) >= 18.0)
        )
        if is_bull:
            if pw > 0 and (abs(probe_px - pw) / pw <= 0.004 or abs(spot - pw) / pw <= 0.004):
                tags.append("GEX_PUT_WALL_FLOOR")
                score += 6
            if flip > 0 and spot > flip and "NEGATIVE" in gex_reg:
                tags.append("GEX_GAMMA_EXPANSION")
                score += 5
            if (
                cw > spot
                and ((cw - spot) / spot) <= 0.0030
                and "POSITIVE" in gex_reg
                and not is_unpin_squeeze
            ):
                has_opp_wall = True
                opp_reason = (
                    opp_reason or f"GEX Positive-Gamma Call Wall pin ₹{cw:,.0f} (<0.30% overhead)"
                )
        else:
            if cw > 0 and (abs(probe_px - cw) / cw <= 0.004 or abs(spot - cw) / cw <= 0.004):
                tags.append("GEX_CALL_WALL_CEIL")
                score += 6
            if flip > 0 and spot < flip and "NEGATIVE" in gex_reg:
                tags.append("GEX_GAMMA_EXPANSION")
                score += 5
            if (
                pw > 0
                and spot > pw
                and ((spot - pw) / spot) <= 0.0030
                and "POSITIVE" in gex_reg
                and not is_unpin_squeeze
            ):
                has_opp_wall = True
                opp_reason = (
                    opp_reason or f"GEX Positive-Gamma Put Wall pin ₹{pw:,.0f} (<0.30% below)"
                )

    # 5. HTF (15m / 1h / Daily) Volume Profile Value Area (VAH / VAL / POC)
    vp_obj = vp_data
    vp_src_df = htf_df if (htf_df is not None and len(htf_df) >= 8) else norm_df
    if vp_obj is None and vp_src_df is not None and len(vp_src_df) >= 8:
        try:
            from analysis.volume_profile import compute_volume_profile

            vp_obj = compute_volume_profile(vp_src_df)
        except Exception as e_vp_loc:
            logger.debug(f"[analysis.market_structure] HTF VP check skipped: {e_vp_loc}")
    poc = vah = val = 0.0
    if isinstance(vp_obj, (tuple, list)) and len(vp_obj) >= 3:
        poc = float(vp_obj[0] or 0.0)
        vah = float(vp_obj[1] or 0.0)
        val = float(vp_obj[2] or 0.0)
    elif isinstance(vp_obj, dict):
        poc = float(vp_obj.get("poc_price") or vp_obj.get("poc") or 0.0)
        vah = float(vp_obj.get("vah_price") or vp_obj.get("vah") or 0.0)
        val = float(vp_obj.get("val_price") or vp_obj.get("val") or 0.0)
    elif vp_obj is not None:
        poc = float(getattr(vp_obj, "poc_price", None) or getattr(vp_obj, "poc", 0.0) or 0.0)
        vah = float(getattr(vp_obj, "vah_price", None) or getattr(vp_obj, "vah", 0.0) or 0.0)
        val = float(getattr(vp_obj, "val_price", None) or getattr(vp_obj, "val", 0.0) or 0.0)
    if poc > 0:
        if is_bull:
            if val > 0 and (abs(probe_px - val) / val <= 0.004 or abs(spot - val) / val <= 0.004):
                tags.append("HTF_VAL_BOUNCE")
                score += 7
            elif vah > 0 and spot >= vah * 0.998:
                tags.append("HTF_VAH_BREAKOUT")
                score += 6
            elif abs(probe_px - poc) / poc <= 0.0035 or abs(spot - poc) / poc <= 0.0035:
                tags.append("HTF_POC_RECLAIM")
                score += 5
        else:
            if vah > 0 and (abs(probe_px - vah) / vah <= 0.004 or abs(spot - vah) / vah <= 0.004):
                tags.append("HTF_VAH_REJECTION")
                score += 7
            elif val > 0 and spot <= val * 1.002:
                tags.append("HTF_VAL_BREAKDOWN")
                score += 6
            elif abs(probe_px - poc) / poc <= 0.0035 or abs(spot - poc) / poc <= 0.0035:
                tags.append("HTF_POC_REJECT")
                score += 5

    # 6. Auction Market Theory (Dalton 80% Rule, POC Migration & Poor High/Low) + Darvas Box
    try:
        rule80 = ""
        poc_mig = ""
        amt_snap = None
        if isinstance(vp_obj, dict) and (
            vp_obj.get("amt_80pct_rule") or vp_obj.get("amt_day_type")
        ):
            rule80 = str(vp_obj.get("amt_80pct_rule") or "").upper()
            poc_mig = str(vp_obj.get("amt_poc_migration") or "").upper()
        elif (
            vp_src_df is not None
            and len(vp_src_df) >= 12
            and "volume" in vp_src_df.columns
            and float(vp_src_df["volume"].sum()) > 0
        ):
            from analysis.auction_market_profile import (
                analyze_market_profile,
                evaluate_dalton_80_percent_rule,
            )

            amt_snap = analyze_market_profile(vp_src_df)
            if vah > val > 0:
                r80 = evaluate_dalton_80_percent_rule(
                    vp_src_df.iloc[-min(len(vp_src_df), 12) :], vah, val, poc
                )
                if isinstance(r80, dict):
                    rule80 = str(r80.get("direction") or r80.get("setup_type") or "").upper()

        if (is_bull and ("BULLISH" in rule80 or "ROTATION_UP" in rule80)) or (
            (not is_bull) and ("BEARISH" in rule80 or "ROTATION_DOWN" in rule80)
        ):
            tags.append("AMT_80PCT_ROTATION")
            score += 7
        if (is_bull and poc_mig == "UP") or ((not is_bull) and poc_mig == "DOWN"):
            tags.append("AMT_POC_MIGRATION")
            score += 4
        if amt_snap is not None:
            if is_bull and getattr(amt_snap, "has_buying_tail", False):
                tags.append("AMT_EXCESS_BUY_TAIL")
                score += 4
            elif (not is_bull) and getattr(amt_snap, "has_selling_tail", False):
                tags.append("AMT_EXCESS_SELL_TAIL")
                score += 4

        from analysis.darvas_box import detect_darvas_box

        dbox = detect_darvas_box(norm_df, direction="BULLISH" if is_bull else "BEARISH")
        if dbox.state in ("BOX_BREAKOUT_ACCEPTED", "BOX_BREAKDOWN_ACCEPTED") and not dbox.is_chased:
            tags.append("DARVAS_BOX_ACCEPTANCE")
            score += 7
        elif dbox.state == "BOX_COILING" and dbox.box_top > 0:
            tags.append("DARVAS_BOX_COIL")
            score += 4
    except (ImportError, ValueError, TypeError, AttributeError) as exc_dbox:
        logger.debug(f"[market_structure] Darvas location scoring skipped: {exc_dbox}")

    has_strong = bool(
        at_ob
        or in_fib_ote
        or in_fvg
        or at_sweep
        or any(t.startswith(("HTF_", "GEX_", "IFVG_", "AMT_", "DARVAS_")) for t in tags)
    )
    return StructuralLocationConfluence(
        is_valid_location=bool(has_strong or score >= 5),
        has_strong_location=has_strong,
        at_order_block=at_ob,
        in_fib_ote=in_fib_ote,
        in_fvg=in_fvg,
        at_liquidity_sweep=at_sweep,
        has_opposing_wall=has_opp_wall,
        opposing_wall_reason=opp_reason,
        fib_retracement_pct=fib_retr_pct,
        nearest_ob_zone=nearest_ob,
        location_tags=tags,
        location_score=min(30, score),
    )
