"""
engine/detectors/index_option_common.py
─────────────────────────────────────────
Shared symmetric quantitative helpers for Index Option setup detectors
(INDEX_CALL_SETUP, INDEX_PUT_SETUP, INDEX_MICRO_SCALP, GAMMA_BLAST).

Eliminates CE/PE drift and enforces:
1. GEX Positive-Gamma / Static OI Wall Collision Veto & Remaining ADR >= 1.6x SL Runway.
2. Symmetric 0DTE opening-hour whipsaw confirmation guard (09:25–10:15 IST).
3. Symmetric PRIMED stage normalization across CE and PE detectors.
4. VIX × |Delta| × 5m-ATR adaptive stop sizing with real net-after-cost R:R check (Apr-2026 STT).
5. Structural Spot Sniper anchors (zero hardcoded spot * 0.996 / 1.008 multiples).
"""

from __future__ import annotations

from datetime import time as dtime
from typing import Any, Optional


def detect_wall_collision_and_squeeze(
    *,
    direction: str,
    spot: float,
    max_call_oi_strike: Optional[float],
    max_put_oi_strike: Optional[float],
    max_ce_oi_change: int = 0,
    max_pe_oi_change: int = 0,
    gex_regime: str = "NEUTRAL",
    curr_time: Optional[dtime] = None,
) -> dict[str, Any]:
    """Symmetrically detect Call/Put Wall collisions & squeeze/flush unwinds.

    Crucially blocks chases right on top of a Positive-Gamma Pin / Wall even when
    BFO/SENSEX incremental oi_change == 0, unless writers are actively unwinding (< 0).
    """
    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    out: dict[str, Any] = {
        "is_wall_collision": False,
        "should_veto": False,
        "veto_reason": "",
        "is_squeeze_unwind": False,
        "wall_strike": None,
        "wall_dist_pct": None,
    }
    if spot <= 0:
        return out

    is_pos_gex = str(gex_regime or "").upper() == "POSITIVE_GAMMA_PIN"
    after_1330 = bool(curr_time and curr_time >= dtime(13, 30))

    if is_bull:
        wall = float(max_call_oi_strike or 0.0)
        oi_chg = int(max_ce_oi_change or 0)
        out["wall_strike"] = wall or None
        if wall > 0:
            dist_pct = round(((wall - spot) / spot) * 100.0, 3)
            out["wall_dist_pct"] = dist_pct
            if 0.0 < dist_pct <= 0.35 and (oi_chg > 0 or (oi_chg >= 0 and is_pos_gex)):
                out["is_wall_collision"] = True
                if dist_pct <= 0.15 or (after_1330 and dist_pct <= 0.25):
                    out["should_veto"] = True
                    out["veto_reason"] = (
                        f"Spot ₹{spot:,.1f} sits {dist_pct:.2f}% below Call Wall ₹{wall:,.0f} "
                        f"(ΔOI={oi_chg:+,}, GEX={gex_regime})."
                    )
            elif spot >= wall and oi_chg < 0:
                out["is_squeeze_unwind"] = True
    else:
        wall = float(max_put_oi_strike or 0.0)
        oi_chg = int(max_pe_oi_change or 0)
        out["wall_strike"] = wall or None
        if wall > 0:
            dist_pct = round(((spot - wall) / spot) * 100.0, 3)
            out["wall_dist_pct"] = dist_pct
            if 0.0 < dist_pct <= 0.35 and (oi_chg > 0 or (oi_chg >= 0 and is_pos_gex)):
                out["is_wall_collision"] = True
                if dist_pct <= 0.15 or (after_1330 and dist_pct <= 0.25):
                    out["should_veto"] = True
                    out["veto_reason"] = (
                        f"Spot ₹{spot:,.1f} sits {dist_pct:.2f}% above Put Wall ₹{wall:,.0f} "
                        f"(ΔOI={oi_chg:+,}, GEX={gex_regime})."
                    )
            elif spot <= wall and oi_chg < 0:
                out["is_squeeze_unwind"] = True
    return out


def has_sufficient_adr_runway(
    *,
    direction: str,
    spot: float,
    atr_daily: float,
    day_high: Optional[float],
    day_low: Optional[float],
    spot_sl_pts: float,
    is_explosive: bool = False,
    is_squeeze_or_unwind: bool = False,
) -> tuple[bool, Optional[float]]:
    """Verify remaining daily ATR expansion runway >= 1.6x structural spot SL distance."""
    if atr_daily <= 0 or spot <= 0 or spot_sl_pts <= 0:
        return True, None
    dh = float(day_high or 0.0)
    dl = float(day_low or 0.0)
    if dh <= 0 or dl <= 0 or dh <= dl:
        return True, None

    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    used_move = (spot - dl) if is_bull else (dh - spot)
    remaining_adr = max(0.0, (atr_daily * 1.15) - max(0.0, used_move))
    if is_explosive or is_squeeze_or_unwind:
        return True, round(remaining_adr, 1)
    if remaining_adr < (spot_sl_pts * 1.6):
        return False, round(remaining_adr, 1)
    return True, round(remaining_adr, 1)


def apply_0dte_opening_whipsaw_guard(
    *,
    direction: str,
    stage: str,
    confidence: int,
    is_0dte_today: bool,
    curr_time: dtime,
    active_ohlcv: Any,
    obi_50_val: Optional[float],
    is_institutional_thrust: bool,
    signals_count: int,
    is_test_runner: bool = False,
) -> tuple[str, int]:
    """Symmetric 09:25–10:15 IST 0DTE opening-hour whipsaw confirmation guard."""
    if (
        not is_0dte_today
        or is_test_runner
        or stage != "IGNITED"
        or not (dtime(9, 25) <= curr_time < dtime(10, 15))
    ):
        return stage, confidence

    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    has_two_dir_bars = False
    if active_ohlcv is not None and len(active_ohlcv) >= 2:
        try:
            col_o = "open" if "open" in active_ohlcv.columns else "Open"
            col_c = "close" if "close" in active_ohlcv.columns else "Close"
            o2 = [float(x) for x in active_ohlcv[col_o].iloc[-2:]]
            c2 = [float(x) for x in active_ohlcv[col_c].iloc[-2:]]
            if is_bull:
                has_two_dir_bars = (c2[0] > o2[0]) and (c2[1] > o2[1])
            else:
                has_two_dir_bars = (c2[0] < o2[0]) and (c2[1] < o2[1])
        except Exception:
            has_two_dir_bars = False

    has_obi_confirm = obi_50_val is not None and (
        (is_bull and obi_50_val >= 0.12) or (not is_bull and obi_50_val <= -0.12)
    )
    if not (is_institutional_thrust or has_obi_confirm or has_two_dir_bars or signals_count >= 2):
        return "EARLY_WARNING", min(confidence, 78)
    return stage, confidence


def normalize_primed_stage_and_confidence(
    *,
    stage: str,
    confidence: int,
    direction: str,
    dmi_model_val: str = "NEUTRAL",
    obv_div_val: str = "NONE",
) -> int:
    """Symmetric PRIMED confidence floor rejecting conflicting HTF DMI/OBV flow."""
    if stage != "PRIMED":
        return confidence
    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    if is_bull:
        if dmi_model_val != "TRIPLE_BEARISH_CONFIRMED" and obv_div_val != "BEARISH_DIVERGENCE":
            return max(85, confidence)
        return min(confidence, 76)
    if dmi_model_val != "TRIPLE_BULLISH_CONFIRMED" and obv_div_val != "BULLISH_DIVERGENCE":
        return max(85, confidence)
    return min(confidence, 76)


def calibrate_index_option_risk_and_targets(
    *,
    clean_sym: str,
    opt_ltp: float,
    sl_premium: float,
    t0_5_premium: float,
    t1_premium: float,
    t2_premium: float,
    t3_premium: float,
    opt_delta: Optional[float],
    vix_val: Optional[float],
    atr_5m: float,
    lot_sz: int,
    exchange: str = "NFO",
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    default_risk_pct: float = 0.14,
    preserve_raw_risk: bool = False,
    max_risk_pct: float = 0.30,
) -> dict[str, Any]:
    """Calibrate option risk via VIX × |Delta| × 5m-ATR + verify net-after-cost R:R."""
    if opt_ltp <= 0:
        return {
            "sl_premium": sl_premium,
            "t0_5_premium": t0_5_premium,
            "t1_premium": t1_premium,
            "t2_premium": t2_premium,
            "t3_premium": t3_premium,
            "calc_risk": 1.0,
            "rr_str": "1:2.0",
            "net_rr_str": "1:0.0",
            "net_rr_float": 0.0,
            "passes_net_rr": False,
        }

    from analysis.dmi_filter import compute_vix_regime_scalar

    eff_delta = abs(float(opt_delta)) if (opt_delta and abs(float(opt_delta)) > 0) else 0.50
    eff_delta = max(0.25, min(0.85, eff_delta))
    vix_scalar = compute_vix_regime_scalar(vix_val)

    raw_risk = max(1.0, opt_ltp - float(sl_premium or 0.0))
    if preserve_raw_risk:
        calc_risk = round(raw_risk, 1)
    else:
        if atr_5m > 0:
            atr_opt_risk = round(atr_5m * eff_delta * 1.15 * vix_scalar, 1)
        else:
            atr_opt_risk = round(opt_ltp * default_risk_pct * vix_scalar, 1)

        min_risk = max(3.0, round(opt_ltp * 0.08, 1))
        max_risk = max(min_risk + 1.0, round(opt_ltp * float(max_risk_pct), 1))
        calc_risk = round(max(min_risk, min(max_risk, max(raw_risk, atr_opt_risk))), 1)

    new_sl = round(max(0.5, opt_ltp - calc_risk), 1)
    new_t0_5 = round(opt_ltp + (calc_risk * 1.15), 1)
    new_t1 = round(opt_ltp + (calc_risk * 2.0), 1)
    new_t2 = round(opt_ltp + (calc_risk * 3.5), 1)
    new_t3 = round(opt_ltp + (calc_risk * 5.5), 1)
    if t1_premium and t1_premium > new_t1:
        new_t1 = round(float(t1_premium), 1)
    if t2_premium and t2_premium > new_t1:
        new_t2 = round(float(t2_premium), 1)
    if t3_premium and t3_premium > new_t2:
        new_t3 = round(float(t3_premium), 1)

    gross_rr = round((new_t1 - opt_ltp) / max(0.1, opt_ltp - new_sl), 2)
    rr_str = f"1:{gross_rr:.1f}"

    net_rr_float = 0.0
    try:
        from engine.executable_risk_reward import calculate_net_executable_rr

        exch_norm = "BSE" if str(exchange or "").upper() in ("BSE", "BFO") else "NSE"
        rr_metrics = calculate_net_executable_rr(
            symbol=clean_sym,
            direction="BULLISH",
            entry_price=opt_ltp,
            stop_loss=new_sl,
            target_price=new_t1,
            quantity=max(1, int(lot_sz or 1)),
            segment="OPTIONS",
            payoff_type="LONG_OPTION",
            bid=bid if (bid and bid > 0) else None,
            ask=ask if (ask and ask > 0) else None,
            exchange=exch_norm,
        )
        raw_net = getattr(rr_metrics, "executable_indicative_rr_raw", None)
        if raw_net is None:
            raw_net = getattr(rr_metrics, "executable_indicative_rr", None)
        net_rr_float = round(float(raw_net or 0.0), 2)
    except Exception:
        est_fric = round(opt_ltp * 0.014 + 0.40, 2)
        net_rr_float = round(
            max(0.0, (new_t1 - opt_ltp) - est_fric) / max(0.1, calc_risk + est_fric),
            2,
        )

    return {
        "sl_premium": new_sl,
        "t0_5_premium": new_t0_5,
        "t1_premium": new_t1,
        "t2_premium": new_t2,
        "t3_premium": new_t3,
        "calc_risk": calc_risk,
        "rr_str": rr_str,
        "net_rr_str": f"1:{net_rr_float:.2f}",
        "net_rr_float": net_rr_float,
        "passes_net_rr": net_rr_float >= 1.50,
    }


def compute_structural_sniper_anchors(
    *,
    direction: str,
    spot: float,
    spot_sl: Optional[float],
    atr_5m: float,
    day_high: Optional[float],
    day_low: Optional[float],
    effective_vwap: Optional[float],
) -> tuple[float, float, float]:
    """Compute structural spot (trigger, invalidation_level, target_1) without hardcoded percentages."""
    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    base_atr = max(atr_5m if atr_5m > 0 else 0.0, spot * 0.0012, 10.0)
    vwap_f = float(effective_vwap or 0.0)

    if is_bull:
        trig = min(spot, float(day_high)) if (day_high and day_high > 0) else spot
        if spot_sl and 0 < spot_sl < spot:
            inval = round(float(spot_sl), 1)
        else:
            anchor = min(vwap_f, spot) if vwap_f > 0 else spot
            inval = round(min(spot - base_atr * 1.4, anchor - base_atr * 0.5), 1)
        risk_d = max(base_atr, spot - inval)
        t1 = round(spot + (risk_d * 2.0), 1)
        return round(trig, 1), inval, t1

    trig = max(spot, float(day_low)) if (day_low and day_low > 0) else spot
    if spot_sl and spot_sl > spot:
        inval = round(float(spot_sl), 1)
    else:
        anchor = max(vwap_f, spot) if vwap_f > 0 else spot
        inval = round(max(spot + base_atr * 1.4, anchor + base_atr * 0.5), 1)
    risk_d = max(base_atr, inval - spot)
    t1 = round(spot - (risk_d * 2.0), 1)
    return round(trig, 1), inval, t1


def score_micro_scalp_confidence(
    *,
    spot_aligned: bool,
    c_vol_oi: float,
    c_pch: float,
    spread_pct: Optional[float],
    obi_val: Optional[float],
    vpin_val: Optional[float],
    vpin_regime: Optional[str],
    poc_mig: Optional[str],
    constituent_aligned: bool,
    two_bar_confirmed: bool,
) -> int:
    """Deterministic micro-scalp conviction score (bounded 65..92; replaces static 95)."""
    score = 68
    if spot_aligned:
        score += 8
    if two_bar_confirmed:
        score += 5
    if c_vol_oi >= 2.0:
        score += 7
    elif c_vol_oi >= 0.45:
        score += 4
    if c_pch >= 18.0:
        score += 5
    elif c_pch >= 10.0:
        score += 3
    if spread_pct is not None:
        if spread_pct <= 0.8:
            score += 4
        elif spread_pct <= 1.4:
            score += 2
    else:
        score += 1
    if obi_val is not None and abs(obi_val) >= 0.20:
        score += 4
    if vpin_regime == "LOW_TOXICITY" or (vpin_val is not None and vpin_val <= 0.55):
        score += 2
    elif vpin_regime in ("HIGH_TOXICITY", "EXTREME_TOXICITY"):
        score -= 5
    if poc_mig in ("MIGRATING_UP", "MIGRATING_DOWN"):
        score += 2
    if constituent_aligned:
        score += 3
    return max(65, min(92, int(score)))


__all__ = [
    "detect_wall_collision_and_squeeze",
    "has_sufficient_adr_runway",
    "apply_0dte_opening_whipsaw_guard",
    "normalize_primed_stage_and_confidence",
    "calibrate_index_option_risk_and_targets",
    "compute_structural_sniper_anchors",
    "score_micro_scalp_confidence",
]
