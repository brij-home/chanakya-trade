"""
analysis/mtf_ote_stoch.py
─────────────────────────
Causal Multi-Timeframe (1m / 3m / 5m + optional 15m HTF) Trend-Pullback OTE + StochRSI Engine.

Handles BULLISH trends, BEARISH trends, and NEUTRAL range/chop regimes with strict
prefix invariance (zero future candle leakage).
"""

from __future__ import annotations

import logging
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import pandas as pd

from analysis.mtf_ote_stoch_zones import (
    classify_timeframe_regime,
    collect_opposing_barriers,
    evaluate_value_location_and_zones,
    normalize_ohlcv,
    resample_causal_bars,
)
from analysis.technical import atr, rsi, stoch_rsi
from engine.dynamic_risk import resolve_price_tier

logger = logging.getLogger("chanakya.analysis.mtf_ote_stoch")


@dataclass
class MTFOTEStochEvaluation:
    """Complete deterministic output of MTF OTE + StochRSI + Free-Runaway evaluation."""

    symbol: str
    status: str  # "SIGNAL" | "NO_TRADE" | "BLOCKED_NO_FREE_RUNAWAY" | "UNAVAILABLE"
    market_regime: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    htf_regime: str  # "BULLISH" | "BEARISH" | "NEUTRAL" | "UNAVAILABLE"
    direction: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    setup_mode: str  # "OTE_DEMAND_RETEST" | "OTE_SUPPLY_RETEST" | "SHALLOW_TREND_CONTINUATION" | "NEUTRAL_RANGE_EXTREME" | "NEUTRAL_CHOP_HANDOFF" | "NONE"
    capture_profile: (
        str  # "MTF_TREND_EXPANSION" | "INTRADAY_5M_SWING" | "SCALP_RANGE_BOUND" | "NONE"
    )
    handoff_strategy: Optional[str] = None

    entry_price: float = 0.0
    stop_loss: float = 0.0
    target_1: float = 0.0
    target_2: float = 0.0
    runner_target: float = 0.0
    no_chase_boundary: float = 0.0
    spot_risk_pts: float = 0.0
    rr_t1: float = 0.0
    rr_t2: float = 0.0

    nearest_barrier_label: Optional[str] = None
    nearest_barrier_price: Optional[float] = None
    runway_pts: Optional[float] = None
    runway_rr: Optional[float] = None

    stoch_k_1m: Optional[float] = None
    stoch_d_1m: Optional[float] = None
    rsi_1m: Optional[float] = None
    adx_5m: Optional[float] = None
    chop_5m: Optional[float] = None
    retrace_fib: Optional[float] = None
    pullback_vol_ratio: Optional[float] = None
    hidden_divergence: Optional[str] = None
    price_action_trigger: str = "NONE"
    anchor_tags: list[str] = field(default_factory=list)
    reject_reasons: list[str] = field(default_factory=list)

    confidence: int = 0
    atr_1m: float = 0.0
    atr_5m: float = 0.0
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _evaluate_1m_stoch_trigger(
    df_1m: pd.DataFrame,
    *,
    direction: str,
    stoch_threshold: float,
) -> dict[str, Any]:
    """Evaluate causal 1m StochRSI reversal + price confirmation + hidden divergence."""
    is_bull = direction == "BULLISH"
    closes = df_1m["close"].astype(float)
    opens = df_1m["open"].astype(float)
    highs = df_1m["high"].astype(float)
    lows = df_1m["low"].astype(float)

    if len(df_1m) >= 32:
        k_s, d_s = stoch_rsi(closes, rsi_period=14, stoch_period=14, k_smooth=3, d_smooth=3)
        rsi_s = rsi(closes, period=14)
    else:
        k_s, d_s = stoch_rsi(closes, rsi_period=9, stoch_period=9, k_smooth=3, d_smooth=3)
        rsi_s = rsi(closes, period=9)

    k_clean, d_clean, rsi_clean = k_s.dropna(), d_s.dropna(), rsi_s.dropna()
    if len(k_clean) < 3 or len(d_clean) < 3:
        return {"triggered": False, "reason": "Insufficient StochRSI warmup bars"}

    k1, k2, k3 = float(k_clean.iloc[-1]), float(k_clean.iloc[-2]), float(k_clean.iloc[-3])
    d1, d2, d3 = float(d_clean.iloc[-1]), float(d_clean.iloc[-2]), float(d_clean.iloc[-3])
    rsi_val = float(rsi_clean.iloc[-1]) if not rsi_clean.empty else 50.0

    if is_bull:
        hit_zone = min(k1, k2, k3, d2) <= stoch_threshold
        fresh_cross = (k1 > d1) and (k1 > k2) and ((k2 <= d2) or (k3 <= d3) or (k1 - k2 >= 4.0))
    else:
        hit_zone = max(k1, k2, k3, d2) >= stoch_threshold
        fresh_cross = (k1 < d1) and (k1 < k2) and ((k2 >= d2) or (k3 >= d3) or (k2 - k1 >= 4.0))

    if not hit_zone or not fresh_cross:
        return {
            "triggered": False,
            "k": round(k1, 2),
            "d": round(d1, 2),
            "rsi": round(rsi_val, 2),
            "reason": f"StochRSI not reversing from zone (K={k1:.1f}, D={d1:.1f})",
        }

    o1, h1, l1, c1 = (
        float(opens.iloc[-1]),
        float(highs.iloc[-1]),
        float(lows.iloc[-1]),
        float(closes.iloc[-1]),
    )
    o2, h2, l2, c2 = (
        float(opens.iloc[-2]),
        float(highs.iloc[-2]),
        float(lows.iloc[-2]),
        float(closes.iloc[-2]),
    )
    rng1 = max(1e-6, h1 - l1)
    body1 = abs(c1 - o1)
    lower_wick1 = (min(o1, c1) - l1) / rng1
    upper_wick1 = (h1 - max(o1, c1)) / rng1

    prior_min_low = float(lows.iloc[-min(7, len(lows)) : -1].min())
    prior_max_high = float(highs.iloc[-min(7, len(highs)) : -1].max())

    pa_tag = "NONE"
    if is_bull:
        swept = (l1 < prior_min_low and c1 > prior_min_low) or (
            len(lows) >= 4 and l2 < float(lows.iloc[-min(8, len(lows)) : -2].min())
        )
        if c1 > o1 and c1 > h2:
            pa_tag = "1M_MICRO_CHoCH_CLOSE"
        elif c1 > o1 and c1 >= max(c2, o2) and body1 >= abs(c2 - o2):
            pa_tag = "1M_BULLISH_ENGULFING"
        elif (c1 >= o1 or c1 >= c2) and lower_wick1 >= 0.35 and (c1 - l1) / rng1 >= 0.55:
            pa_tag = "1M_WICK_REJECTION_SWEEP" if swept else "1M_HAMMER_RECLAIM"
    else:
        swept = (h1 > prior_max_high and c1 < prior_max_high) or (
            len(highs) >= 4 and h2 > float(highs.iloc[-min(8, len(highs)) : -2].max())
        )
        if c1 < o1 and c1 < l2:
            pa_tag = "1M_MICRO_CHoCH_BREAK"
        elif c1 < o1 and c1 <= min(c2, o2) and body1 >= abs(c2 - o2):
            pa_tag = "1M_BEARISH_ENGULFING"
        elif (c1 <= o1 or c1 <= c2) and upper_wick1 >= 0.35 and (h1 - c1) / rng1 >= 0.55:
            pa_tag = "1M_WICK_REJECTION_SWEEP" if swept else "1M_SHOOTING_STAR_REJECT"

    if pa_tag == "NONE":
        return {
            "triggered": False,
            "k": round(k1, 2),
            "d": round(d1, 2),
            "rsi": round(rsi_val, 2),
            "reason": "Awaiting 1m candle reclaim/rejection confirmation",
        }

    hidden_div: Optional[str] = None
    if len(k_clean) >= 12 and len(lows) >= 12:
        k_rec, k_pri = k_clean.iloc[-4:], k_clean.iloc[-12:-4]
        if (
            is_bull
            and float(lows.iloc[-4:].min()) > float(lows.iloc[-12:-4].min())
            and float(k_rec.min()) < float(k_pri.min()) - 4.0
        ):
            hidden_div = "HIDDEN_BULLISH_DIV"
        elif (
            (not is_bull)
            and float(highs.iloc[-4:].max()) < float(highs.iloc[-12:-4].max())
            and float(k_rec.max()) > float(k_pri.max()) + 4.0
        ):
            hidden_div = "HIDDEN_BEARISH_DIV"

    return {
        "triggered": True,
        "k": round(k1, 2),
        "d": round(d1, 2),
        "rsi": round(rsi_val, 2),
        "pa_tag": pa_tag,
        "hidden_div": hidden_div,
        "swept": swept,
        "sweep_low": float(min(l1, l2)),
        "sweep_high": float(max(h1, h2)),
    }


def _evaluate_candidate_direction(
    *,
    symbol: str,
    direction: str,
    spot: float,
    df_1m: pd.DataFrame,
    df_zone: pd.DataFrame,
    reg_zone: dict[str, Any],
    htf_regime: str,
    is_neutral_regime: bool,
    vwap: Optional[float],
    df_15m: Optional[pd.DataFrame],
    daily_levels: Optional[dict[str, Any]],
    option_walls: Optional[dict[str, Any]],
    min_runway_rr: float,
) -> MTFOTEStochEvaluation:
    """Evaluate a single candidate direction symmetrically (BULLISH or BEARISH)."""
    is_bull = direction == "BULLISH"
    tier_rule = resolve_price_tier(spot)

    if (not is_neutral_regime) and (
        (is_bull and htf_regime == "BEARISH") or ((not is_bull) and htf_regime == "BULLISH")
    ):
        return MTFOTEStochEvaluation(
            symbol=symbol,
            status="NO_TRADE",
            market_regime=reg_zone["regime"],
            htf_regime=htf_regime,
            direction="NEUTRAL",
            setup_mode="NONE",
            capture_profile="NONE",
            reject_reasons=[f"Counter-15m HTF alignment veto ({direction} vs 15m {htf_regime})"],
            summary=f"StochRSI/OTE {direction} skipped: 15m HTF regime is {htf_regime}.",
        )

    zone_info = evaluate_value_location_and_zones(
        direction=direction,
        spot=spot,
        df_zone=df_zone,
        reg_zone=reg_zone,
        vwap=vwap,
        is_neutral_regime=is_neutral_regime,
    )
    setup_mode = zone_info["setup_mode"]
    if setup_mode == "NONE" or zone_info["vol_dryup_veto"]:
        reason = (
            "Heavy breakdown/liquidation volume into zone"
            if zone_info["vol_dryup_veto"]
            else "Price not in OTE/Demand/Supply or valid EMA trend pullback zone"
        )
        return MTFOTEStochEvaluation(
            symbol=symbol,
            status="NO_TRADE",
            market_regime=reg_zone["regime"],
            htf_regime=htf_regime,
            direction="NEUTRAL",
            setup_mode="NONE",
            capture_profile="NONE",
            retrace_fib=zone_info["retrace_depth"],
            pullback_vol_ratio=zone_info["pullback_vol_ratio"],
            reject_reasons=[reason],
            summary=f"{symbol} {direction}: {reason}.",
        )

    if setup_mode == "NEUTRAL_RANGE_EXTREME":
        stoch_thresh = 18.0 if is_bull else 82.0
    elif setup_mode == "SHALLOW_TREND_CONTINUATION":
        stoch_thresh = 38.0 if is_bull else 62.0
    else:
        stoch_thresh = 24.0 if is_bull else 76.0

    trig = _evaluate_1m_stoch_trigger(df_1m, direction=direction, stoch_threshold=stoch_thresh)
    if not trig.get("triggered"):
        return MTFOTEStochEvaluation(
            symbol=symbol,
            status="NO_TRADE",
            market_regime=reg_zone["regime"],
            htf_regime=htf_regime,
            direction="NEUTRAL",
            setup_mode=setup_mode,
            capture_profile="NONE",
            stoch_k_1m=trig.get("k"),
            stoch_d_1m=trig.get("d"),
            rsi_1m=trig.get("rsi"),
            retrace_fib=zone_info["retrace_depth"],
            pullback_vol_ratio=zone_info["pullback_vol_ratio"],
            reject_reasons=[str(trig.get("reason") or "1m trigger inactive")],
            summary=f"{symbol} {direction} [{setup_mode}]: {trig.get('reason')}.",
        )

    atr_1m_s = atr(df_1m, period=14).dropna()
    atr_1m = float(atr_1m_s.iloc[-1]) if not atr_1m_s.empty else max(spot * 0.0008, 0.25)
    atr_5m = float(reg_zone.get("atr_val") or (atr_1m * 2.236))

    vix_floor_scale = 1.0
    min_sl_pts = max(
        tier_rule.abs_min_risk_pts * vix_floor_scale,
        0.85 * atr_1m,
        0.65 * atr_5m,
        spot * 0.0005,
    )
    max_sl_pts = max(min_sl_pts * 1.5, 2.2 * atr_5m)
    sl_pad = 0.25 * atr_1m

    if is_bull:
        raw_anchor = float(trig["sweep_low"])
        if zone_info["zone_anchor_stop"] is not None and zone_info["zone_anchor_stop"] < spot:
            raw_anchor = min(raw_anchor, float(zone_info["zone_anchor_stop"]))
        spot_risk = max(min_sl_pts, min(max_sl_pts, spot - (raw_anchor - sl_pad)))
        stop_loss = round(spot - spot_risk, 2)
    else:
        raw_anchor = float(trig["sweep_high"])
        if zone_info["zone_anchor_stop"] is not None and zone_info["zone_anchor_stop"] > spot:
            raw_anchor = max(raw_anchor, float(zone_info["zone_anchor_stop"]))
        spot_risk = max(min_sl_pts, min(max_sl_pts, (raw_anchor + sl_pad) - spot))
        stop_loss = round(spot + spot_risk, 2)

    barriers = collect_opposing_barriers(
        direction=direction,
        entry_price=spot,
        atr_1m=atr_1m,
        is_neutral_regime=is_neutral_regime,
        zone_info=zone_info,
        df_15m=df_15m,
        vwap=vwap,
        daily_levels=daily_levels,
        option_walls=option_walls,
    )

    nearest_label, nearest_price, runway_pts, runway_rr = None, None, None, None
    if barriers:
        nearest_label, nearest_price = (
            min(barriers, key=lambda b: b[1]) if is_bull else max(barriers, key=lambda b: b[1])
        )
        runway_pts = round((nearest_price - spot) if is_bull else (spot - nearest_price), 2)
        runway_rr = round(runway_pts / max(1e-6, spot_risk), 2)
        if runway_rr < min_runway_rr:
            return MTFOTEStochEvaluation(
                symbol=symbol,
                status="BLOCKED_NO_FREE_RUNAWAY",
                market_regime=reg_zone["regime"],
                htf_regime=htf_regime,
                direction="NEUTRAL",
                setup_mode=setup_mode,
                capture_profile="NONE",
                entry_price=round(spot, 2),
                stop_loss=stop_loss,
                spot_risk_pts=round(spot_risk, 2),
                nearest_barrier_label=nearest_label,
                nearest_barrier_price=round(nearest_price, 2),
                runway_pts=runway_pts,
                runway_rr=runway_rr,
                stoch_k_1m=trig["k"],
                stoch_d_1m=trig["d"],
                rsi_1m=trig["rsi"],
                adx_5m=reg_zone.get("adx"),
                chop_5m=reg_zone.get("chop"),
                retrace_fib=zone_info["retrace_depth"],
                pullback_vol_ratio=zone_info["pullback_vol_ratio"],
                hidden_divergence=trig.get("hidden_div"),
                price_action_trigger=trig["pa_tag"],
                anchor_tags=zone_info["tags"],
                reject_reasons=[
                    f"Runway blocked by {nearest_label} at {nearest_price:.2f} ({runway_rr:.2f}R < {min_runway_rr:.1f}R)"
                ],
                atr_1m=round(atr_1m, 3),
                atr_5m=round(atr_5m, 3),
                summary=f"{symbol} {direction} rejected: insufficient free runway ({runway_rr:.2f}R to {nearest_label}).",
            )

    fib = zone_info["fib"]
    htf_aligned = (is_bull and htf_regime == "BULLISH") or (
        (not is_bull) and htf_regime == "BEARISH"
    )
    if is_neutral_regime:
        capture_profile, t1_mult, t2_mult, run_mult = "SCALP_RANGE_BOUND", 2.0, 2.6, 3.0
    elif htf_aligned:
        capture_profile, t1_mult, t2_mult, run_mult = "MTF_TREND_EXPANSION", 2.2, 3.8, 5.5
    else:
        capture_profile, t1_mult, t2_mult, run_mult = "INTRADAY_5M_SWING", 2.0, 3.2, 4.8

    if is_bull:
        target_1 = round(spot + t1_mult * spot_risk, 2)
        target_2 = round(
            max(spot + t2_mult * spot_risk, fib.ext_1618 if htf_aligned else fib.ext_1272), 2
        )
        runner_target = round(max(spot + run_mult * spot_risk, fib.ext_2000), 2)
        if is_neutral_regime and nearest_price is not None:
            cap = round(nearest_price - 0.1 * atr_1m, 2)
            if cap >= spot + 2.0 * spot_risk:
                target_2 = min(target_2, cap)
                runner_target = min(runner_target, cap)
        elif nearest_price is not None and nearest_price < runner_target:
            runner_target = round(max(target_1, nearest_price - 0.1 * atr_1m), 2)
        no_chase = round(spot + 0.35 * spot_risk, 2)
    else:
        target_1 = round(spot - t1_mult * spot_risk, 2)
        target_2 = round(
            min(spot - t2_mult * spot_risk, fib.ext_1618 if htf_aligned else fib.ext_1272), 2
        )
        runner_target = round(min(spot - run_mult * spot_risk, fib.ext_2000), 2)
        if is_neutral_regime and nearest_price is not None:
            cap = round(nearest_price + 0.1 * atr_1m, 2)
            if cap <= spot - 2.0 * spot_risk:
                target_2 = max(target_2, cap)
                runner_target = max(runner_target, cap)
        elif nearest_price is not None and nearest_price > runner_target:
            runner_target = round(min(target_1, nearest_price + 0.1 * atr_1m), 2)
        no_chase = round(spot - 0.35 * spot_risk, 2)

    rr_t1 = round(abs(target_1 - spot) / max(1e-6, spot_risk), 2)
    rr_t2 = round(abs(target_2 - spot) / max(1e-6, spot_risk), 2)

    conf = 72
    conf += (
        6
        if "GOLDEN_POCKET_OTE" in zone_info["tags"]
        else (4 if "OTE_ZONE" in zone_info["tags"] else 0)
    )
    conf += 5 if ("DEMAND_OB" in zone_info["tags"] or "SUPPLY_OB" in zone_info["tags"]) else 0
    conf += 3 if ("FVG_DISCOUNT" in zone_info["tags"] or "FVG_PREMIUM" in zone_info["tags"]) else 0
    conf += 4 if "VOL_DRYUP" in zone_info["tags"] else 0
    conf += 5 if htf_aligned else 0
    conf += 4 if trig.get("hidden_div") else 0
    conf += 3 if trig.get("swept") else 0
    conf += 3 if (runway_rr is None or runway_rr >= 3.0) else 0
    if is_neutral_regime:
        conf = min(conf, 84)
    conf = max(65, min(95, conf))

    return MTFOTEStochEvaluation(
        symbol=symbol,
        status="SIGNAL",
        market_regime=reg_zone["regime"],
        htf_regime=htf_regime,
        direction=direction,
        setup_mode=setup_mode,
        capture_profile=capture_profile,
        entry_price=round(spot, 2),
        stop_loss=stop_loss,
        target_1=target_1,
        target_2=target_2,
        runner_target=runner_target,
        no_chase_boundary=no_chase,
        spot_risk_pts=round(spot_risk, 2),
        rr_t1=rr_t1,
        rr_t2=rr_t2,
        nearest_barrier_label=nearest_label,
        nearest_barrier_price=round(nearest_price, 2) if nearest_price is not None else None,
        runway_pts=runway_pts,
        runway_rr=runway_rr,
        stoch_k_1m=trig["k"],
        stoch_d_1m=trig["d"],
        rsi_1m=trig["rsi"],
        adx_5m=reg_zone.get("adx"),
        chop_5m=reg_zone.get("chop"),
        retrace_fib=zone_info["retrace_depth"],
        pullback_vol_ratio=zone_info["pullback_vol_ratio"],
        hidden_divergence=trig.get("hidden_div"),
        price_action_trigger=trig["pa_tag"],
        anchor_tags=zone_info["tags"],
        confidence=conf,
        atr_1m=round(atr_1m, 3),
        atr_5m=round(atr_5m, 3),
        summary=(
            f"{symbol} {direction} [{setup_mode} | {capture_profile}]: 1m StochRSI({trig['k']:.1f}/{trig['d']:.1f}) "
            f"reversed on {trig['pa_tag']} inside {zone_info['retrace_depth']:.2f} Fib zone. "
            f"Entry ₹{spot:,.2f}, SL ₹{stop_loss:,.2f}, T1 ₹{target_1:,.2f} (1:{rr_t1:.1f}), T2 ₹{target_2:,.2f} (1:{rr_t2:.1f})."
        ),
    )


def evaluate_mtf_ote_stoch_setup(
    symbol: str,
    *,
    ohlcv_1m: Optional[pd.DataFrame],
    ohlcv_3m: Optional[pd.DataFrame] = None,
    ohlcv_5m: Optional[pd.DataFrame] = None,
    ohlcv_15m: Optional[pd.DataFrame] = None,
    ltp: float = 0.0,
    vwap: Optional[float] = None,
    daily_levels: Optional[dict[str, Any]] = None,
    option_walls: Optional[dict[str, Any]] = None,
    min_runway_rr: float = 2.0,
) -> MTFOTEStochEvaluation:
    """Evaluate Bullish, Bearish, and Neutral setups cleanly across 1m / 3m / 5m (+ optional 15m HTF)."""
    df_1m = normalize_ohlcv(ohlcv_1m)
    if df_1m is None or len(df_1m) < 18:
        return MTFOTEStochEvaluation(
            symbol=symbol,
            status="UNAVAILABLE",
            market_regime="NEUTRAL",
            htf_regime="UNAVAILABLE",
            direction="NEUTRAL",
            setup_mode="NONE",
            capture_profile="NONE",
            reject_reasons=["Insufficient 1m OHLCV bars (need >= 18)"],
            summary=f"{symbol}: insufficient 1m data for causal MTF StochRSI/OTE evaluation.",
        )

    spot = float(ltp) if (ltp and ltp > 0) else float(df_1m["close"].iloc[-1])
    if spot <= 0 or not math.isfinite(spot):
        return MTFOTEStochEvaluation(
            symbol=symbol,
            status="UNAVAILABLE",
            market_regime="NEUTRAL",
            htf_regime="UNAVAILABLE",
            direction="NEUTRAL",
            setup_mode="NONE",
            capture_profile="NONE",
            reject_reasons=["Invalid non-positive spot/close price"],
            summary=f"{symbol}: invalid spot price.",
        )

    df_3m = normalize_ohlcv(ohlcv_3m)
    if df_3m is None:
        df_3m = resample_causal_bars(df_1m, 3)

    df_5m = normalize_ohlcv(ohlcv_5m)
    if df_5m is None:
        df_5m = resample_causal_bars(df_1m, 5)

    df_15m = normalize_ohlcv(ohlcv_15m)
    if df_15m is None and len(df_1m) >= 180:
        df_15m = resample_causal_bars(df_1m, 15)

    df_trend = df_5m if (df_5m is not None and len(df_5m) >= 12) else df_3m
    if df_trend is None or len(df_trend) < 10:
        return MTFOTEStochEvaluation(
            symbol=symbol,
            status="UNAVAILABLE",
            market_regime="NEUTRAL",
            htf_regime="UNAVAILABLE",
            direction="NEUTRAL",
            setup_mode="NONE",
            capture_profile="NONE",
            reject_reasons=["Insufficient 3m/5m trend bars"],
            summary=f"{symbol}: insufficient 3m/5m bars for trend regime classification.",
        )

    df_zone = df_3m if (df_3m is not None and len(df_3m) >= 12) else df_trend
    reg_trend = classify_timeframe_regime(df_trend, vwap=vwap, swing_window=2)
    reg_zone = (
        classify_timeframe_regime(df_zone, vwap=vwap, swing_window=2)
        if df_zone is not df_trend
        else reg_trend
    )
    reg_15m = (
        classify_timeframe_regime(df_15m, vwap=vwap, swing_window=2)
        if df_15m is not None
        else {"regime": "UNAVAILABLE"}
    )
    htf_regime = str(reg_15m.get("regime") or "UNAVAILABLE")

    in_wide_cpr = False
    if isinstance(daily_levels, dict):
        cpr = daily_levels.get("cpr") or {}
        tc = max(float(cpr.get("tc") or 0.0), float(cpr.get("bc") or 0.0))
        bc = min(float(cpr.get("tc") or 0.0), float(cpr.get("bc") or 0.0))
        if (
            (bool(cpr.get("is_wide")) or float(cpr.get("width_pct") or 0.0) >= 0.40)
            and tc > bc > 0
            and bc <= spot <= tc
        ):
            in_wide_cpr = True

    primary_regime = reg_trend["regime"]
    if primary_regime == "NEUTRAL" or in_wide_cpr:
        best_neutral, last_blocked = None, None
        for cand_dir in ("BULLISH", "BEARISH"):
            ev = _evaluate_candidate_direction(
                symbol=symbol,
                direction=cand_dir,
                spot=spot,
                df_1m=df_1m,
                df_zone=df_zone,
                reg_zone={**reg_trend, "regime": "NEUTRAL"},
                htf_regime=htf_regime,
                is_neutral_regime=True,
                vwap=vwap,
                df_15m=df_15m,
                daily_levels=daily_levels,
                option_walls=option_walls,
                min_runway_rr=min_runway_rr,
            )
            if ev.status == "SIGNAL" and (
                best_neutral is None or ev.confidence > best_neutral.confidence
            ):
                best_neutral = ev
            elif ev.status == "BLOCKED_NO_FREE_RUNAWAY":
                last_blocked = ev

        if best_neutral is not None:
            return best_neutral
        if last_blocked is not None:
            return last_blocked
        return MTFOTEStochEvaluation(
            symbol=symbol,
            status="NO_TRADE",
            market_regime="NEUTRAL",
            htf_regime=htf_regime,
            direction="NEUTRAL",
            setup_mode="NEUTRAL_CHOP_HANDOFF",
            capture_profile="NONE",
            handoff_strategy="DEFINED_RISK_NEUTRAL",
            adx_5m=reg_trend.get("adx"),
            chop_5m=reg_trend.get("chop"),
            reject_reasons=["Mid-range choppy/neutral regime — stand down directional scalps"],
            summary=(
                f"{symbol} in NEUTRAL/chop regime (ADX={reg_trend.get('adx')}, "
                f"Chop={reg_trend.get('chop')}). Holding directional scalps; favor DEFINED_RISK_NEUTRAL."
            ),
        )

    return _evaluate_candidate_direction(
        symbol=symbol,
        direction=primary_regime,
        spot=spot,
        df_1m=df_1m,
        df_zone=df_zone if reg_zone["regime"] != "UNAVAILABLE" else df_trend,
        reg_zone=reg_trend,
        htf_regime=htf_regime,
        is_neutral_regime=False,
        vwap=vwap,
        df_15m=df_15m,
        daily_levels=daily_levels,
        option_walls=option_walls,
        min_runway_rr=min_runway_rr,
    )
