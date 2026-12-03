"""
engine/mtf_context_engine.py — Top-Down HTF -> MTF -> LTF & Three-Candle Theory Engine
=======================================================================================
Enforces institutional trade choreography instead of single-timeframe shape guessing:
  1. Tier 1 (HTF Context / Bias): Daily/1H Structure, BOS/CHoCH, Dealing Range
     Discount/Premium & EMA trend alignment ("Trend is Friend" / Draw on Liquidity).
  2. Tier 2 (MTF Location / POI): Valid OB, IFVG, Breaker, BPR, FVG, Fib OTE,
     AMT Value Area (VAH/VAL/POC), VWAP/PDH/PDL, or Darvas Box boundary.
  3. Tier 3 (LTF Execution Trigger + Follow-Through): Three-Candle Theory
     (C1 Bias -> C2 Sweep/Setup -> C3 CISD Entry) + Real Volume / Multi-Bar CVD
     follow-through + strict Anti-FOMO chase protection.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class MTFHierarchyReport:
    symbol: str
    ltp: float
    direction: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    htf_bias: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    dealing_zone: str  # "DISCOUNT" | "PREMIUM" | "EQUILIBRIUM"
    context_aligned: bool
    mtf_location_valid: bool
    mtf_location_tags: list[str] = field(default_factory=list)
    mtf_location_score: int = 0
    ltf_trigger_confirmed: bool = False
    ltf_trigger_reason: str = ""
    follow_through_verified: bool = False
    rvol: float = 0.0
    cvd_aligned: bool = False
    is_chased: bool = False
    chase_distance_pct: float = 0.0
    pillars: list[str] = field(default_factory=list)
    alignment_score: int = 0
    summary: str = ""
    same_frame_fallback: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ThreeCandleReport:
    symbol: str
    direction: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    valid: bool
    c1_bias: str
    c2_sweep_level: float
    c2_reclaimed: bool
    c3_cisd_confirmed: bool
    entry_price: float
    stop_loss: float
    target_1: float
    target_2: float
    risk_reward_ratio: float
    location_tags: list[str] = field(default_factory=list)
    location_score: int = 0
    follow_through_verified: bool = False
    is_chased: bool = False
    confidence: int = 0
    pillars: list[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_cols(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if df is None or len(df) == 0:
        return None
    out = df.copy()
    out.columns = [str(c).lower() for c in out.columns]
    for c in ("open", "high", "low", "close"):
        if c not in out.columns:
            return None
    if "volume" not in out.columns:
        out["volume"] = 0.0
    return out


def _infer_htf_bias(htf_df: Optional[pd.DataFrame], symbol: str) -> tuple[str, str, str]:
    """Infer causal HTF bias, dealing zone, and BOS/CHoCH summary."""
    if htf_df is None or len(htf_df) < 10:
        return "NEUTRAL", "EQUILIBRIUM", "Insufficient HTF bars"
    try:
        from analysis.market_structure import analyze_market_structure

        ms = analyze_market_structure(symbol, htf_df)
        close = htf_df["close"].astype(float)
        ema20 = float(close.ewm(span=min(20, len(close)), adjust=False).mean().iloc[-1])
        ltp = float(close.iloc[-1])
        if ms.regime == "BULLISH" or (ms.structure_score >= 20 and ltp >= ema20):
            htf_bias = "BULLISH"
        elif ms.regime == "BEARISH" or (ms.structure_score <= -20 and ltp <= ema20):
            htf_bias = "BEARISH"
        elif ltp > ema20 * 1.002 and ms.bos_type == "BULLISH_BOS":
            htf_bias = "BULLISH"
        elif ltp < ema20 * 0.998 and ms.bos_type == "BEARISH_BOS":
            htf_bias = "BEARISH"
        else:
            htf_bias = "NEUTRAL"

        if getattr(ms, "dealing_range_equilibrium", 0.0) > 0:
            dealing_zone = "DISCOUNT" if ms.in_discount_zone else "PREMIUM"
        else:
            dealing_zone = "EQUILIBRIUM"
        desc = ms.bos_type or ms.choch_type or ms.regime
        return htf_bias, dealing_zone, str(desc)
    except Exception:
        return "NEUTRAL", "EQUILIBRIUM", "HTF error"


def evaluate_mtf_hierarchy(
    htf_df: Optional[pd.DataFrame],
    mtf_df: Optional[pd.DataFrame] = None,
    ltf_df: Optional[pd.DataFrame] = None,
    *,
    symbol: str = "UNKNOWN",
    direction: str = "AUTO",
    ltp: float = 0.0,
    gex_data: Optional[dict[str, Any]] = None,
) -> MTFHierarchyReport:
    """
    Top-Down 3-Tier Institutional Check:
      Tier 1: HTF Context (Trend + Dealing Range Discount/Premium)
      Tier 2: MTF Location (OB / IFVG / Breaker / FVG / Sweep / Fib / AMT / VWAP)
      Tier 3: LTF Trigger + Volume/CVD Follow-Through + Non-Chased Entry
    """
    h_df = _norm_cols(htf_df)
    m_df = _norm_cols(mtf_df)
    l_df = _norm_cols(ltf_df)

    exec_df = (
        l_df
        if (l_df is not None and len(l_df) >= 5)
        else (m_df if (m_df is not None and len(m_df) >= 5) else h_df)
    )
    same_frame_fallback = bool(
        l_df is None or len(l_df) < 5 or (mtf_df is not None and ltf_df is mtf_df)
    )
    loc_df = (
        m_df
        if (m_df is not None and len(m_df) >= 12)
        else (l_df if (l_df is not None and len(l_df) >= 12) else h_df)
    )
    if exec_df is None or len(exec_df) < 4:
        return MTFHierarchyReport(
            symbol=symbol,
            ltp=ltp,
            direction="NEUTRAL",
            htf_bias="NEUTRAL",
            dealing_zone="EQUILIBRIUM",
            context_aligned=False,
            mtf_location_valid=False,
            summary="Insufficient multi-timeframe data.",
            same_frame_fallback=same_frame_fallback,
        )

    px = float(ltp if ltp > 0 else exec_df["close"].iloc[-1])
    htf_bias, dealing_zone, htf_desc = _infer_htf_bias(h_df, symbol)

    dir_u = str(direction or "AUTO").upper()
    if dir_u not in ("BULLISH", "BEARISH"):
        dir_u = (
            htf_bias
            if htf_bias in ("BULLISH", "BEARISH")
            else (
                "BULLISH"
                if float(exec_df["close"].iloc[-1]) >= float(exec_df["open"].iloc[-1])
                else "BEARISH"
            )
        )
    is_bull = dir_u == "BULLISH"

    # Tier 1 context alignment ("Trend + Location is Friend", allowing discount/premium reversal at extremes)
    context_aligned = bool(
        htf_bias == dir_u
        or (
            htf_bias == "NEUTRAL"
            and (
                (is_bull and dealing_zone == "DISCOUNT")
                or ((not is_bull) and dealing_zone == "PREMIUM")
            )
        )
    )

    # Tier 2 Location
    loc_tags: list[str] = []
    loc_score = 0
    loc_valid = False
    if loc_df is not None and len(loc_df) >= 8:
        try:
            from analysis.market_structure import evaluate_structural_location

            loc_res = evaluate_structural_location(
                loc_df,
                spot=px,
                direction=dir_u,
                htf_df=h_df,
                gex_data=gex_data,
            )
            loc_tags = list(loc_res.location_tags or [])
            loc_score = int(loc_res.location_score or 0)
            loc_valid = bool(loc_res.is_valid_location and not loc_res.has_opposing_wall)
        except Exception:
            loc_valid = False

    # Tier 3 LTF Trigger + Volume/CVD Follow-Through + Anti-Chase
    trig_ok = False
    trig_reason = ""
    try:
        from analysis.market_structure import (
            detect_confirmation_candle,
            detect_inversion_fvgs,
        )

        cc = detect_confirmation_candle(exec_df, dir_u)
        if cc and cc.get("confirmed"):
            trig_ok = True
            trig_reason = str(cc.get("pattern") or "CANDLE_CONFIRMATION")
        ifvgs = detect_inversion_fvgs(exec_df)
        want_iv = "BULLISH_IFVG" if is_bull else "BEARISH_IFVG"
        if any((not iv.invalidated) and iv.type == want_iv for iv in ifvgs[-3:]):
            trig_ok = True
            trig_reason = trig_reason or want_iv
    except (ImportError, ValueError, TypeError, AttributeError) as exc_trig:
        logger.debug(f"[mtf_context_engine] LTF trigger/IFVG evaluation skipped: {exc_trig}")

    vols = exec_df["volume"].astype(float).values
    avg_vol = float(np.mean(vols[-21:-1])) if len(vols) >= 6 else 0.0
    rvol = round(float(vols[-1]) / avg_vol, 2) if avg_vol > 0 and vols[-1] > 0 else 0.0
    cvd_aligned = False
    if "delta" in exec_df.columns and len(exec_df) >= 3:
        d3 = float(exec_df["delta"].astype(float).iloc[-3:].sum())
        cvd_aligned = (d3 > 0) if is_bull else (d3 < 0)
    follow_through = bool((avg_vol > 0 and rvol >= 1.15) or cvd_aligned)

    # Anti-FOMO Chase check vs recent 5-bar structural anchor
    atr_span = float(np.mean((exec_df["high"].tail(14) - exec_df["low"].tail(14)).values))
    atr_pct = (atr_span / px * 100.0) if px > 0 else 1.0
    anchor = (
        float(exec_df["low"].tail(5).min()) if is_bull else float(exec_df["high"].tail(5).max())
    )
    chase_pct = (
        round(((px - anchor) / px) * 100.0, 2)
        if is_bull and px > anchor
        else (round(((anchor - px) / px) * 100.0, 2) if (not is_bull) and anchor > px else 0.0)
    )
    is_chased = bool(chase_pct > max(1.8, atr_pct * 2.2))

    pillars = [
        name
        for name, ok in (
            ("CONTEXT", context_aligned),
            ("LOCATION", loc_valid),
            ("TRIGGER", trig_ok),
            ("FOLLOW_THROUGH_FLOW", follow_through),
        )
        if ok
    ]

    score = 0
    if context_aligned:
        score += 30
    if loc_valid:
        score += min(30, 15 + loc_score // 2)
    if trig_ok:
        score += 20
    if follow_through:
        score += 20
    if is_chased:
        score = max(0, score - 25)

    return MTFHierarchyReport(
        symbol=symbol,
        ltp=round(px, 2),
        direction=dir_u,
        htf_bias=htf_bias,
        dealing_zone=dealing_zone,
        context_aligned=context_aligned,
        mtf_location_valid=loc_valid,
        mtf_location_tags=loc_tags,
        mtf_location_score=loc_score,
        ltf_trigger_confirmed=trig_ok,
        ltf_trigger_reason=trig_reason,
        follow_through_verified=follow_through,
        rvol=rvol,
        cvd_aligned=cvd_aligned,
        is_chased=is_chased,
        chase_distance_pct=chase_pct,
        pillars=pillars,
        alignment_score=min(100, score),
        summary=(
            f"{symbol} MTF ({dir_u}): HTF={htf_bias}/{dealing_zone} ({htf_desc}), "
            f"Loc={loc_tags[:2]}, Trig={trig_reason or 'PENDING'}, "
            f"Flow={'VERIFIED' if follow_through else 'UNVERIFIED'}, Pillars={len(pillars)}/4"
        ),
        same_frame_fallback=same_frame_fallback,
    )


def evaluate_three_candle_setup(
    htf_df: Optional[pd.DataFrame] = None,
    mtf_df: Optional[pd.DataFrame] = None,
    ltf_df: Optional[pd.DataFrame] = None,
    *,
    symbol: str = "UNKNOWN",
    direction: str = "AUTO",
    ltp: float = 0.0,
) -> ThreeCandleReport:
    """
    Unified Institutional Three-Candle Theory (C1 Bias -> C2 Sweep & Reclaim -> C3 CISD Entry).
    Works identically on both Bullish and Bearish reversals/continuations at structural POIs.
    """
    exec_df = _norm_cols(ltf_df)
    if exec_df is None or len(exec_df) < 5:
        exec_df = _norm_cols(mtf_df)
    if exec_df is None or len(exec_df) < 5:
        exec_df = _norm_cols(htf_df)

    if exec_df is None or len(exec_df) < 5:
        return ThreeCandleReport(
            symbol=symbol,
            direction="NEUTRAL",
            valid=False,
            c1_bias="NEUTRAL",
            c2_sweep_level=0.0,
            c2_reclaimed=False,
            c3_cisd_confirmed=False,
            entry_price=0.0,
            stop_loss=0.0,
            target_1=0.0,
            target_2=0.0,
            risk_reward_ratio=0.0,
            summary="Insufficient bars for 3-candle analysis.",
        )

    c1 = exec_df.iloc[-3]
    c2 = exec_df.iloc[-2]
    c3 = exec_df.iloc[-1]

    c1_o, c1_h, c1_l, c1_c = (
        float(c1["open"]),
        float(c1["high"]),
        float(c1["low"]),
        float(c1["close"]),
    )
    c2_o, c2_h, c2_l, c2_c = (
        float(c2["open"]),
        float(c2["high"]),
        float(c2["low"]),
        float(c2["close"]),
    )
    c3_o, c3_h, c3_l, c3_c = (
        float(c3["open"]),
        float(c3["high"]),
        float(c3["low"]),
        float(c3["close"]),
    )

    px = float(ltp if ltp > 0 else c3_c)
    atr_span = float(np.mean((exec_df["high"].tail(14) - exec_df["low"].tail(14)).values))
    atr_val = max(atr_span, px * 0.005, 1e-4)

    c2_rng = max(c2_h - c2_l, 1e-6)
    c3_rng = max(c3_h - c3_l, 1e-6)

    c1_bias = "BULLISH" if c1_c > c1_o else ("BEARISH" if c1_c < c1_o else "NEUTRAL")

    # Evaluate Bullish 3-Candle: C2 sweeps <= C1 low (or prior lows) + lower wick reclaim; C3 closes > C2 open (CISD)
    prior_low = float(exec_df["low"].iloc[-min(len(exec_df), 8) : -2].min())
    prior_high = float(exec_df["high"].iloc[-min(len(exec_df), 8) : -2].max())

    bull_c2_sweep = c2_l < min(c1_l, prior_low) or (
        c2_l < c1_l * 1.0005 and (min(c2_o, c2_c) - c2_l) / c2_rng >= 0.30
    )
    bull_c2_reclaim = c2_c >= min(c1_l, prior_low) and (c2_c - c2_l) / c2_rng >= 0.40
    bull_c3_cisd = c3_c > max(c2_o, c2_c) and c3_c > c3_o and ((c3_c - c3_l) / c3_rng) >= 0.55

    bear_c2_sweep = c2_h > max(c1_h, prior_high) or (
        c2_h > c1_h * 0.9995 and (c2_h - max(c2_o, c2_c)) / c2_rng >= 0.30
    )
    bear_c2_reclaim = c2_c <= max(c1_h, prior_high) and (c2_h - c2_c) / c2_rng >= 0.40
    bear_c3_cisd = c3_c < min(c2_o, c2_c) and c3_c < c3_o and ((c3_h - c3_c) / c3_rng) >= 0.55

    dir_req = str(direction or "AUTO").upper()
    cand_dir = "NEUTRAL"
    if (dir_req in ("AUTO", "BULLISH")) and bull_c2_sweep and bull_c2_reclaim and bull_c3_cisd:
        cand_dir = "BULLISH"
    elif (dir_req in ("AUTO", "BEARISH")) and bear_c2_sweep and bear_c2_reclaim and bear_c3_cisd:
        cand_dir = "BEARISH"

    if cand_dir == "NEUTRAL":
        return ThreeCandleReport(
            symbol=symbol,
            direction="NEUTRAL",
            valid=False,
            c1_bias=c1_bias,
            c2_sweep_level=0.0,
            c2_reclaimed=False,
            c3_cisd_confirmed=False,
            entry_price=round(px, 2),
            stop_loss=0.0,
            target_1=0.0,
            target_2=0.0,
            risk_reward_ratio=0.0,
            summary=f"{symbol} Three-Candle: No C2 sweep + C3 CISD sequence completed.",
        )

    is_bull = cand_dir == "BULLISH"
    mtf = evaluate_mtf_hierarchy(
        htf_df=htf_df if htf_df is not None else exec_df,
        mtf_df=mtf_df if mtf_df is not None else exec_df,
        ltf_df=exec_df,
        symbol=symbol,
        direction=cand_dir,
        ltp=px,
    )

    if is_bull:
        sweep_lvl = min(c1_l, prior_low)
        stop_loss = round(min(c2_l, c3_l) - 0.15 * atr_val, 2)
        risk = max(0.05, px - stop_loss)
        t1 = round(px + 2.0 * risk, 2)
        t2 = round(px + 3.5 * risk, 2)
        anchor = max(c2_o, c2_c)
        chase_pct = ((px - anchor) / anchor) * 100.0 if anchor > 0 and px > anchor else 0.0
    else:
        sweep_lvl = max(c1_h, prior_high)
        stop_loss = round(max(c2_h, c3_h) + 0.15 * atr_val, 2)
        risk = max(0.05, stop_loss - px)
        t1 = round(px - 2.0 * risk, 2)
        t2 = round(px - 3.5 * risk, 2)
        anchor = min(c2_o, c2_c)
        chase_pct = ((anchor - px) / anchor) * 100.0 if anchor > 0 and anchor > px else 0.0

    rr = round(abs(t1 - px) / risk, 2)
    atr_pct = (atr_val / px) * 100.0 if px > 0 else 1.0
    is_chased = bool(chase_pct > max(1.2, atr_pct * 1.1))

    # Require follow-through if volume data exists; if spot zero volume, mark follow_through False honestly
    vols = exec_df["volume"].astype(float).values
    avg_v = float(np.mean(vols[-min(len(vols), 21) : -1])) if len(vols) >= 6 else 0.0
    vol_ok = bool(avg_v > 0 and vols[-1] >= avg_v * 1.10)
    follow_ok = bool(mtf.follow_through_verified or vol_ok)

    pillars = list(
        {p for p in (mtf.pillars + ["TRIGGER"] + (["FOLLOW_THROUGH_FLOW"] if follow_ok else []))}
    )
    # Valid institutional 3-candle requires C2 sweep + C3 CISD + not chased + (>=2 pillars or strong location)
    valid = bool((not is_chased) and rr >= 1.5 and (len(pillars) >= 2 or mtf.mtf_location_valid))

    conf = 72
    if mtf.context_aligned:
        conf += 8
    if mtf.mtf_location_valid:
        conf += 8
    if follow_ok:
        conf += 6
    conf = min(96, conf)

    return ThreeCandleReport(
        symbol=symbol,
        direction=cand_dir,
        valid=valid,
        c1_bias=c1_bias,
        c2_sweep_level=round(sweep_lvl, 2),
        c2_reclaimed=True,
        c3_cisd_confirmed=True,
        entry_price=round(px, 2),
        stop_loss=stop_loss,
        target_1=t1,
        target_2=t2,
        risk_reward_ratio=rr,
        location_tags=mtf.mtf_location_tags,
        location_score=mtf.mtf_location_score,
        follow_through_verified=follow_ok,
        is_chased=is_chased,
        confidence=conf,
        pillars=sorted(pillars),
        summary=(
            f"{symbol} Three-Candle ({cand_dir}): C2 swept ₹{sweep_lvl:.2f}, C3 CISD @ ₹{px:.2f}, "
            f"SL ₹{stop_loss:.2f}, T1 ₹{t1:.2f} (1:{rr:.1f}), Pillars={sorted(pillars)}"
        ),
    )
