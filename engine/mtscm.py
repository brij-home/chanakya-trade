"""
engine/mtscm.py
───────────────
Universal Multi-Timeframe Structural Confluence Matrix (MTSCM 3-Tier Score) Engine.

Institutional Confluence Protocol:
Trades must NOT trigger on isolated single-timeframe spikes or unconfirmed indicators.
The MTSCM systematically evaluates structural confluence across three distinct analytical horizons:

1. TIER 1: HIGHER TIMEFRAME (HTF - Daily / 60m Structural Trend) [Weight: 40%]
   - Macro Trend & Moving Average Stack (Daily 200-EMA, 50-EMA) [15 pts]
   - Market Structure & Swing Architecture (BOS / Higher Highs & Lows) [15 pts]
   - Sector Rotation / RRG Alignment (Leading / Improving vs Lagging) [10 pts]

2. TIER 2: INTERMEDIATE TIMEFRAME (ITF - 15m Execution Structure) [Weight: 35%]
   - Smart Money Institutional Zones (Unmitigated Order Block / FVG Clearance) [12 pts]
   - Auction Market Theory (Value Area Acceptance above d-VAL/POC or below d-VAH/POC) [13 pts]
   - Volatility Regime & Squeeze Mechanics (VCP / Squeeze Expansion) [10 pts]

3. TIER 3: LOWER TIMEFRAME (LTF - 5m / 1m Microstructure Trigger) [Weight: 25%]
   - Order Flow Cumulative Volume Delta (CVD Delta Aggression Ratio >= 2.0x) [10 pts]
   - Institutional VWAP Positioning & Slope [8 pts]
   - Level-2 Order Book Depth Imbalance (Bids absorbing Asks / Dominance >= 1.8x) [7 pts]

Composite Confluence Tiers:
  - APEX_CONFLUENCE (Score 85-100%, coverage >= 60%, zero headwinds) -> 1.25x
  - STRATEGIC_MOMENTUM (Score >= 65% with 0 headwinds, or >= 70% with <=1 headwind) -> 1.00x
  - DEFENSIVE_VETO (Headwinds >= 2 or < 65% with headwinds) -> 0.65x
  - INSUFFICIENT_TELEMETRY (Available inputs < 30 pts with 0 headwinds) -> 0.65x
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import pandas as pd

from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("chanakya.mtscm")


@dataclass
class MTSCMResult:
    """Quantitative result from Multi-Timeframe Structural Confluence Matrix."""

    symbol: str
    direction: str  # "BULLISH" | "BEARISH"
    total_score: float  # 0.0 to 100.0
    tier: str  # "APEX_CONFLUENCE" | "STRATEGIC_MOMENTUM" | "DEFENSIVE_VETO" | "INSUFFICIENT_TELEMETRY"
    lot_multiplier: float  # 1.25 | 1.00 | 0.65

    htf_score: float  # 0 to 40
    itf_score: float  # 0 to 35
    ltf_score: float  # 0 to 25

    confluences: list[str] = field(default_factory=list)
    headwinds: list[str] = field(default_factory=list)
    summary: str = ""
    available_max_score: float = 100.0
    telemetry_coverage_pct: float = 0.0
    status: str = "AVAILABLE"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _enrich_metrics_from_frames(
    m: dict[str, Any],
    htf_df: Optional[pd.DataFrame],
    itf_df: Optional[pd.DataFrame],
    ltf_df: Optional[pd.DataFrame],
) -> dict[str, Any]:
    """Derive missing structural/EMA/VWAP telemetry causally from DataFrames when supplied."""
    out = dict(m)
    if htf_df is not None and len(htf_df) >= 20:
        c_col = "close" if "close" in htf_df.columns else "Close"
        h_col = "high" if "high" in htf_df.columns else "High"
        l_col = "low" if "low" in htf_df.columns else "Low"
        if c_col in htf_df.columns:
            closes = htf_df[c_col].astype(float)
            if not out.get("daily_50_ema") and len(closes) >= 20:
                out["daily_50_ema"] = float(
                    closes.ewm(span=min(50, len(closes)), adjust=False).mean().iloc[-1]
                )
            if not out.get("daily_200_ema") and len(closes) >= 60:
                out["daily_200_ema"] = float(
                    closes.ewm(span=min(200, len(closes)), adjust=False).mean().iloc[-1]
                )
            if (
                not out.get("market_structure")
                and h_col in htf_df.columns
                and l_col in htf_df.columns
                and len(closes) >= 12
            ):
                prev_h = float(htf_df[h_col].iloc[-12:-2].max())
                prev_l = float(htf_df[l_col].iloc[-12:-2].min())
                last_c = float(closes.iloc[-1])
                if last_c > prev_h:
                    out["market_structure"] = "BULLISH_EXPANSION"
                    out["htf_bos"] = True
                elif last_c < prev_l:
                    out["market_structure"] = "BEARISH_LIQUIDATION"
                    out["htf_bos"] = True

    if itf_df is not None and len(itf_df) >= 15:
        try:
            from engine.feature_bus import compute_shared_features

            fb = compute_shared_features("", itf_df)
            if isinstance(fb, dict) and fb.get("status") == "AVAILABLE":
                if "chop_index" not in out and fb.get("chop_14") is not None:
                    out["chop_index"] = float(fb["chop_14"])
                if not out.get("squeeze_state") and fb.get("kc_squeeze_on") is not None:
                    out["squeeze_state"] = "COILING" if fb["kc_squeeze_on"] else ""
        except Exception as e_itf:
            logger.debug(f"[mtscm] ITF DataFrame derivation skipped: {e_itf}")

    if ltf_df is not None and len(ltf_df) >= 5:
        c_col = "close" if "close" in ltf_df.columns else "Close"
        h_col = "high" if "high" in ltf_df.columns else "High"
        l_col = "low" if "low" in ltf_df.columns else "Low"
        v_col = "volume" if "volume" in ltf_df.columns else "Volume"
        if not out.get("vwap") and all(
            col in ltf_df.columns for col in (h_col, l_col, c_col, v_col)
        ):
            vols = ltf_df[v_col].astype(float).clip(lower=0.0)
            v_sum = float(vols.sum())
            if v_sum > 0:
                tp = (
                    ltf_df[h_col].astype(float)
                    + ltf_df[l_col].astype(float)
                    + ltf_df[c_col].astype(float)
                ) / 3.0
                out["vwap"] = float((tp * vols).sum() / v_sum)
    return out


def evaluate_mtscm(
    symbol: str,
    ltp: float,
    direction: str = "BULLISH",
    metrics: Optional[dict[str, Any]] = None,
    htf_df: Optional[pd.DataFrame] = None,
    itf_df: Optional[pd.DataFrame] = None,
    ltf_df: Optional[pd.DataFrame] = None,
) -> MTSCMResult:
    """
    Evaluates institutional multi-timeframe structural confluence score (0–100).
    Uses provided DataFrames and coverage-aware scoring; never awards free points
    for missing telemetry.
    """
    clean_sym = canonical_alert_symbol(symbol)
    m = _enrich_metrics_from_frames(metrics or {}, htf_df, itf_df, ltf_df)
    dir_upper = str(direction).upper()
    is_bull = dir_upper in ("BULLISH", "LONG", "BUY")

    htf_pts = 0.0
    htf_avail = 0.0
    itf_pts = 0.0
    itf_avail = 0.0
    ltf_pts = 0.0
    ltf_avail = 0.0
    confluences: list[str] = []
    headwinds: list[str] = []

    # 1. TIER 1: HTF Structural Trend (Max weight: 40 pts)
    d200 = float(m.get("daily_200_ema") or m.get("ema_200") or 0.0)
    d50 = float(m.get("daily_50_ema") or m.get("ema_50") or 0.0)
    if d200 > 0:
        htf_avail += 8.0
        if (is_bull and ltp > d200) or (not is_bull and ltp < d200):
            htf_pts += 8.0
            confluences.append(f"Price {'>' if is_bull else '<'} Daily 200-EMA (₹{d200:,.1f})")
        elif (is_bull and ltp < d200) or (not is_bull and ltp > d200):
            headwinds.append(
                f"Trading {'below' if is_bull else 'above'} Daily 200-EMA (₹{d200:,.1f})"
            )

    if d50 > 0:
        htf_avail += 7.0
        if (is_bull and ltp > d50) or (not is_bull and ltp < d50):
            htf_pts += 7.0
            confluences.append(f"Price {'>' if is_bull else '<'} Daily 50-EMA (₹{d50:,.1f})")
        elif (is_bull and ltp < d50) or (not is_bull and ltp > d50):
            headwinds.append(
                f"Trading {'below' if is_bull else 'above'} Daily 50-EMA (₹{d50:,.1f})"
            )

    has_bos_flag = any(
        k in m and m.get(k) is not None for k in ("htf_bos", "daily_bos", "trend_aligned")
    )
    htf_bos = bool(m.get("htf_bos") or m.get("daily_bos") or m.get("trend_aligned"))
    structure_phase = str(m.get("market_structure") or m.get("structure") or "").upper()
    if has_bos_flag or structure_phase:
        htf_avail += 15.0
        if is_bull:
            if htf_bos or "BULLISH" in structure_phase or "EXPANSION" in structure_phase:
                htf_pts += 15.0
                confluences.append("HTF Bullish Market Structure (BOS/Higher Highs)")
            elif "BEARISH" in structure_phase:
                headwinds.append("HTF Bearish Market Structure Conflict")
        else:
            if htf_bos or "BEARISH" in structure_phase or "DISTRIBUTION" in structure_phase:
                htf_pts += 15.0
                confluences.append("HTF Bearish Market Structure (BOS/Lower Lows)")
            elif "BULLISH" in structure_phase:
                headwinds.append("HTF Bullish Market Structure Conflict")

    rrg_phase = str(m.get("sector_rrg_phase") or m.get("rrg_quadrant") or "").upper()
    if rrg_phase:
        htf_avail += 10.0
        if is_bull:
            if rrg_phase in ("LEADING", "IMPROVING"):
                htf_pts += 10.0
                confluences.append(f"Sector RRG Tailwind ({rrg_phase})")
            elif rrg_phase == "LAGGING":
                headwinds.append("Sector RRG Lagging Headwind")
        else:
            if rrg_phase in ("LAGGING", "WEAKENING"):
                htf_pts += 10.0
                confluences.append(f"Sector RRG Distribution ({rrg_phase})")
            elif rrg_phase == "LEADING":
                headwinds.append("Sector RRG Leading Counter-Trend Headwind")

    # 2. TIER 2: ITF 15m Execution Structure (Max weight: 35 pts)
    has_ob = bool(
        m.get("order_block")
        or m.get("bullish_ob" if is_bull else "bearish_ob")
        or "OB" in str(m.get("signals", []))
    )
    has_fvg = bool(m.get("fvg") or m.get("fair_value_gap") or "FVG" in str(m.get("signals", [])))
    if has_ob:
        itf_avail += 7.0
        itf_pts += 7.0
        confluences.append("Institutional Order Block Zone Reclaimed")
    if has_fvg:
        itf_avail += 5.0
        itf_pts += 5.0
        confluences.append("Fair Value Gap (FVG) Liquidity Vacuum Cleared")

    poc = float(m.get("d_poc") or m.get("poc") or 0.0)
    val = float(m.get("d_val") or m.get("val") or 0.0)
    vah = float(m.get("d_vah") or m.get("vah") or 0.0)
    poc_mig = str(m.get("poc_migration") or m.get("developing_poc_migration") or "").upper()

    if poc > 0:
        itf_avail += 7.0
        if (is_bull and ltp >= poc) or (not is_bull and ltp <= poc):
            itf_pts += 7.0
            confluences.append(
                f"Holding {'above' if is_bull else 'below'} Volume POC (₹{poc:,.1f})"
            )
    elif (is_bull and val > 0) or (not is_bull and vah > 0):
        itf_avail += 4.0
        if (is_bull and ltp >= val) or (not is_bull and ltp <= vah):
            itf_pts += 4.0

    if poc_mig:
        itf_avail += 6.0
        if is_bull:
            if poc_mig in ("ASCENDING", "HIGHER"):
                itf_pts += 6.0
                confluences.append("Developing POC Migrating Higher (AMT Value Acceptance)")
            elif poc_mig in ("DESCENDING", "STAGNANT_LOW"):
                headwinds.append("Developing POC Stagnant / Non-Acceptance")
            elif poc_mig == "STABLE":
                itf_pts += 3.0
        else:
            if poc_mig in ("DESCENDING", "LOWER"):
                itf_pts += 6.0
                confluences.append("Developing POC Migrating Lower (AMT Value Acceptance)")
            elif poc_mig in ("ASCENDING", "STAGNANT_HIGH"):
                headwinds.append("Developing POC Stagnant / Non-Acceptance Lower")
            elif poc_mig == "STABLE":
                itf_pts += 3.0

    squeeze_state = str(m.get("squeeze_state") or "").upper()
    raw_chop = m.get("chop_index")
    chop_idx: Optional[float] = float(raw_chop) if raw_chop is not None else None
    if squeeze_state or chop_idx is not None:
        itf_avail += 10.0
        if "FIRED" in squeeze_state or "RELEASE" in squeeze_state:
            itf_pts += 10.0
            confluences.append("Volatility Squeeze Fired into Momentum Expansion")
        elif chop_idx is not None and chop_idx <= 38.2:
            itf_pts += 8.0
            confluences.append(f"Falcon Trending Expansion (CHOP {chop_idx:.1f} <= 38.2)")
        elif chop_idx is not None and chop_idx >= 61.8:
            headwinds.append(f"Falcon Severe Consolidation Chop (CHOP {chop_idx:.1f} >= 61.8)")
        elif chop_idx is not None:
            itf_pts += 6.0

    # 3. TIER 3: LTF 5m/1m Microstructure Trigger (Max weight: 25 pts)
    raw_cvd_ratio = (
        m.get("cvd_ratio") if m.get("cvd_ratio") is not None else m.get("cvd_divergence_ratio")
    )
    cvd_div = str(m.get("cvd_divergence") or "").upper()
    if raw_cvd_ratio is not None or cvd_div:
        cvd_ratio = float(raw_cvd_ratio or 1.0)
        ltf_avail += 10.0
        if is_bull:
            if cvd_ratio >= 2.0:
                ltf_pts += 10.0
                confluences.append(f"Buyer CVD Delta Aggression ({cvd_ratio:.1f}x)")
            elif cvd_ratio >= 1.4 or "BULLISH" in cvd_div:
                ltf_pts += 7.0
                confluences.append("Positive Cumulative Volume Delta Flow")
            elif "BEARISH_EXHAUSTION" in cvd_div or cvd_ratio < 0.60:
                headwinds.append("Bearish CVD Limit Ask Absorption Overhang")
            else:
                ltf_pts += 4.0
        else:
            if cvd_ratio >= 2.0:
                ltf_pts += 10.0
                confluences.append(f"Seller CVD Delta Aggression ({cvd_ratio:.1f}x)")
            elif cvd_ratio >= 1.4 or "BEARISH" in cvd_div:
                ltf_pts += 7.0
                confluences.append("Negative Cumulative Volume Delta Flow")
            elif "BULLISH_ABSORPTION" in cvd_div or cvd_ratio < 0.60:
                headwinds.append("Bullish CVD Limit Bid Absorption Floor")
            else:
                ltf_pts += 4.0

    vwap = float(m.get("vwap") or 0.0)
    raw_vwap_slope = m.get("vwap_slope_atr")
    if raw_vwap_slope is None:
        raw_vwap_slope = m.get("vwap_slope")
    vwap_slope_val: Optional[float] = None
    if raw_vwap_slope is not None:
        try:
            vwap_slope_val = float(raw_vwap_slope)
        except (TypeError, ValueError):
            vwap_slope_val = None
    sess_bars = int(m.get("session_bar_count") or 0)
    slope_active = vwap_slope_val is not None and (sess_bars == 0 or sess_bars >= 4)

    if vwap > 0:
        ltf_avail += 8.0
        if is_bull and ltp >= vwap:
            if slope_active and vwap_slope_val <= -0.05:
                ltf_pts += 4.0
                headwinds.append(
                    f"Session VWAP slope opposing bullish bias ({vwap_slope_val:+.2f} ATR)"
                )
            else:
                ltf_pts += 8.0
                slope_note = (
                    f", slope {vwap_slope_val:+.2f} ATR"
                    if (slope_active and vwap_slope_val >= 0.03)
                    else ""
                )
                confluences.append(f"Holding firmly above VWAP (₹{vwap:,.1f}{slope_note})")
        elif not is_bull and ltp <= vwap:
            if slope_active and vwap_slope_val >= 0.05:
                ltf_pts += 4.0
                headwinds.append(
                    f"Session VWAP slope opposing bearish bias ({vwap_slope_val:+.2f} ATR)"
                )
            else:
                ltf_pts += 8.0
                slope_note = (
                    f", slope {vwap_slope_val:+.2f} ATR"
                    if (slope_active and vwap_slope_val <= -0.03)
                    else ""
                )
                confluences.append(f"Holding firmly below VWAP (₹{vwap:,.1f}{slope_note})")
        else:
            headwinds.append("Trapped on wrong side of session VWAP")

    b_qty = float(m.get("total_buy_qty") or m.get("total_buy_quantity") or 0.0)
    s_qty = float(m.get("total_sell_qty") or m.get("total_sell_quantity") or 0.0)
    if b_qty > 0 and s_qty > 0:
        ltf_avail += 7.0
        if is_bull and b_qty >= (1.5 * s_qty):
            ltf_pts += 7.0
            confluences.append(f"Order Book Bid Dominance ({(b_qty / s_qty):.1f}x Buy Pressure)")
        elif not is_bull and s_qty >= (1.5 * b_qty):
            ltf_pts += 7.0
            confluences.append(f"Order Book Ask Dominance ({(s_qty / b_qty):.1f}x Sell Pressure)")
        elif is_bull and s_qty >= (2.0 * b_qty):
            headwinds.append("Heavy Order Book Sell Overhang (Asks outnumber Bids >2x)")
        elif not is_bull and b_qty >= (2.0 * s_qty):
            headwinds.append("Heavy Order Book Buy Floor (Bids outnumber Asks >2x)")
        else:
            ltf_pts += 3.5

    raw_earned = htf_pts + itf_pts + ltf_pts
    available_max = htf_avail + itf_avail + ltf_avail
    coverage_pct = round(min(100.0, available_max), 1) if available_max > 0 else 0.0

    if available_max < 30.0 and len(headwinds) == 0:
        total_score = 0.0
        tier = "INSUFFICIENT_TELEMETRY"
        multiplier = 0.65
        status = "UNAVAILABLE"
    else:
        denom = max(30.0, available_max)
        total_score = round(min(100.0, max(0.0, (raw_earned / denom) * 100.0)), 1)
        status = "AVAILABLE"
        if total_score >= 85.0 and len(headwinds) == 0 and coverage_pct >= 75.0:
            tier = "APEX_CONFLUENCE"
            multiplier = 1.25
        elif len(headwinds) >= 2:
            tier = "DEFENSIVE_VETO"
            multiplier = 0.65
        elif (total_score >= 65.0 and len(headwinds) == 0) or (
            total_score >= 70.0 and len(headwinds) <= 1
        ):
            tier = "STRATEGIC_MOMENTUM"
            multiplier = 1.00
        elif total_score < 65.0 and len(headwinds) >= 1:
            tier = "DEFENSIVE_VETO"
            multiplier = 0.65
        else:
            tier = "DEFENSIVE_CAUTION"
            multiplier = 0.85

    summary = (
        f"MTSCM Score: {total_score:.1f}/100 [{tier}, cov={coverage_pct:.0f}%] · "
        f"HTF: {htf_pts:.1f}/{htf_avail:.0f} | "
        f"ITF: {itf_pts:.1f}/{itf_avail:.0f} | LTF: {ltf_pts:.1f}/{ltf_avail:.0f} · "
        f"Confluences: {len(confluences)} | Headwinds: {len(headwinds)}"
    )

    return MTSCMResult(
        symbol=clean_sym,
        direction="BULLISH" if is_bull else "BEARISH",
        total_score=total_score,
        tier=tier,
        lot_multiplier=multiplier,
        htf_score=round(htf_pts, 1),
        itf_score=round(itf_pts, 1),
        ltf_score=round(ltf_pts, 1),
        confluences=confluences,
        headwinds=headwinds,
        summary=summary,
        available_max_score=round(available_max, 1),
        telemetry_coverage_pct=coverage_pct,
        status=status,
    )
