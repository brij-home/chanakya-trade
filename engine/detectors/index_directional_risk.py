"""
engine/detectors/index_directional_risk.py — Option risk sizing, institutional flow, liquidity audit & spot-anchored SL.
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime
from typing import Any, Literal, Optional

Direction = Literal["BULLISH", "BEARISH"]
logger = logging.getLogger(__name__)


from engine.detectors.index_directional_chain import refine_index_fractal_entry


def compute_coherent_option_risk(
    *,
    clean_sym: str,
    direction: str,
    spot: float,
    opt_ltp: float,
    bid: float,
    ask: float,
    opt_delta: Optional[float],
    ohlcv_1m: Any,
    ohlcv_5m: Any,
    vwap: Optional[float],
    day_high: Optional[float],
    day_low: Optional[float],
    lot_sz: int,
    opt_exchange: str,
    pct_risk: float,
    min_risk: float,
    now_dt: Optional[datetime] = None,
    max_risk_pct: float = 0.30,
) -> dict[str, Any]:
    """Compute L2-ask entry anchor and VIX x |Delta| x ATR x Spot-Structure coherent scalp SL/targets."""
    from engine.detectors.index_option_common import calibrate_index_option_risk_and_targets

    # Anchor option entry on liquid best_ask when quoted reasonably close to LTP
    entry_anchor = round(float(opt_ltp or 0.0), 1)
    if ask and ask > 0 and opt_ltp > 0 and ask <= (opt_ltp * 1.03):
        entry_anchor = round(max(float(opt_ltp), float(ask)), 1)

    eff_delta = abs(float(opt_delta)) if (opt_delta and abs(float(opt_delta)) > 0) else 0.58
    eff_delta = max(0.35, min(0.85, eff_delta))

    # Extract true intraday ATR (5m preferred, else 1m scaled by sqrt(5))
    atr_5m = 0.0
    for df_cand, scale in ((ohlcv_5m, 1.0), (ohlcv_1m, 2.236)):
        if df_cand is not None and not getattr(df_cand, "empty", True) and len(df_cand) >= 2:
            try:
                h_col = "high" if "high" in df_cand.columns else "High"
                l_col = "low" if "low" in df_cand.columns else "Low"
                rng = (df_cand[h_col].astype(float) - df_cand[l_col].astype(float)).tail(14)
                val = float(rng.mean() or 0.0) * scale
                if val > 0:
                    atr_5m = round(val, 2)
                    break
            except Exception:
                continue

    vix_val: Optional[float] = None
    try:
        import os

        if not (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CHANAKYA_TESTING") == "1"):
            from market.quotes import get_vix

            _v = get_vix()
            if _v and float(_v) > 0:
                vix_val = float(_v)
    except Exception:
        vix_val = None

    # Compute coherent spot structure risk translated to option points via |Delta|
    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    spot_risk_pts = 0.0
    for df_s in (ohlcv_5m, ohlcv_1m):
        if df_s is not None and not getattr(df_s, "empty", True) and len(df_s) >= 2:
            try:
                if is_bull:
                    l_col = "low" if "low" in df_s.columns else "Low"
                    swing_lvl = float(df_s[l_col].tail(4).min())
                    spot_risk_pts = max(0.0, spot - swing_lvl)
                else:
                    h_col = "high" if "high" in df_s.columns else "High"
                    swing_lvl = float(df_s[h_col].tail(4).max())
                    spot_risk_pts = max(0.0, swing_lvl - spot)
                if atr_5m > 0:
                    spot_risk_pts = min(max(spot_risk_pts, atr_5m * 0.60), atr_5m * 2.0)
                break
            except Exception:
                spot_risk_pts = 0.0

    if spot_risk_pts <= 0 and vwap and vwap > 0 and spot > 0:
        vwap_dist = (spot - float(vwap)) if is_bull else (float(vwap) - spot)
        if vwap_dist > 0:
            spot_risk_pts = min(vwap_dist + (atr_5m * 0.25), max(12.0, spot * 0.0022))

    # Bound coherent delta-translated SL so noisy ticks don't clip good trades
    idx_risk_cap = 26.0 if clean_sym in ("NIFTY", "FINNIFTY", "MIDCPNIFTY") else 68.0
    max_risk_pts = max(min_risk, min(round(entry_anchor * 0.20, 1), idx_risk_cap))
    delta_opt_risk = round(spot_risk_pts * eff_delta, 1) if spot_risk_pts > 0 else 0.0
    raw_floor_pts = max(min_risk, round(entry_anchor * pct_risk, 1))
    coherent_risk_pts = min(max_risk_pts, max(raw_floor_pts, delta_opt_risk))

    raw_sl = round(max(1.0, entry_anchor - coherent_risk_pts), 1)
    cal_scalp = calibrate_index_option_risk_and_targets(
        clean_sym=clean_sym,
        opt_ltp=entry_anchor,
        sl_premium=raw_sl,
        t0_5_premium=round(entry_anchor + (coherent_risk_pts * 0.90), 1),
        t1_premium=round(entry_anchor + (coherent_risk_pts * 2.0), 1),
        t2_premium=round(entry_anchor + (coherent_risk_pts * 3.5), 1),
        t3_premium=round(entry_anchor + (coherent_risk_pts * 5.5), 1),
        opt_delta=eff_delta,
        vix_val=vix_val,
        atr_5m=atr_5m,
        lot_sz=lot_sz,
        exchange=opt_exchange,
        bid=bid if bid > 0 else None,
        ask=ask if ask > 0 else None,
        default_risk_pct=pct_risk,
        preserve_raw_risk=bool(atr_5m <= 0),
        max_risk_pct=max_risk_pct,
    )
    return {
        "entry_anchor": entry_anchor,
        "atr_5m": atr_5m,
        "vix_val": vix_val,
        "eff_delta": eff_delta,
        "spot_risk_pts": round(spot_risk_pts, 1),
        "coherent_risk_pts": coherent_risk_pts,
        "cal_scalp": cal_scalp,
    }


def build_delta_translated_spot_trigger(
    *,
    spot: float,
    spot_pivot: float,
    direction: str,
    opt_ltp: float,
    ask: float = 0.0,
    eff_delta: float = 0.5,
    opt_gamma: float = 0.0,
) -> tuple[float, float, str]:
    """Translate an underlying spot pivot distance into an option BUY SL-LIMIT trigger via Delta+Gamma."""
    base_px = float(
        ask if (ask and ask > 0 and opt_ltp > 0 and ask <= opt_ltp * 1.03) else (opt_ltp or 0.0)
    )
    if base_px <= 0:
        return 0.0, 0.0, "ON_TRIGGER"

    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    dx = (
        ((spot_pivot - spot) if is_bull else (spot - spot_pivot))
        if (spot_pivot and spot_pivot > 0 and spot > 0)
        else 0.0
    )
    abs_d = max(0.30, min(0.85, abs(float(eff_delta or 0.5))))
    gamma_v = max(0.0, float(opt_gamma or 0.0))

    if dx > 0:
        move_opt = (abs_d * dx) + (0.5 * gamma_v * (dx**2)) + max(0.5, base_px * 0.004)
        min_trig = round(base_px * 1.004, 1)
        max_trig = round(base_px * 1.08, 1)
        trig = round(min(max_trig, max(min_trig, base_px + move_opt)), 1)
        side_word = "ABOVE" if is_bull else "BELOW"
        exec_str = f"SPOT_{side_word}_{spot_pivot:,.1f}_OPT_ABOVE_₹{trig:,.1f}"
    else:
        trig = round(max(base_px * 1.008, base_px + 0.5), 1)
        exec_str = f"ABOVE_₹{trig:,.1f}_ON_1M_CLOSE"

    lim_px = round(trig * 1.012, 1)
    return trig, lim_px, exec_str


def evaluate_institutional_flow_confluence(
    *,
    active_ohlcv: Any,
    clean_sym: str,
    spot: float,
    direction: Direction,
    curr_time: dtime,
    logger: logging.Logger,
) -> tuple[str, str, str, str, int, int]:
    """Evaluate symmetric OBV, Triple-DMI, VSA & AVWAP confluence for CE/PE index setups.

    Returns `(vsa_signal_val, avwap_bias_val, obv_div_val, dmi_model_val, conf_bonus, flow_penalty)`.
    """
    vsa_signal_val = "NEUTRAL"
    avwap_bias_val = "NEUTRAL"
    obv_div_val = "NONE"
    dmi_model_val = "NEUTRAL"
    conf_bonus = 0
    flow_penalty = 0

    min_flow_bars = 5 if direction == "BULLISH" else (2 if curr_time <= dtime(9, 45) else 5)
    if active_ohlcv is None or len(active_ohlcv) < min_flow_bars:
        return vsa_signal_val, avwap_bias_val, obv_div_val, dmi_model_val, conf_bonus, flow_penalty

    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"
    try:
        from analysis.anchored_vwap import detect_intraday_anchors
        from analysis.dmi_filter import evaluate_triple_dmi
        from analysis.obv import analyse_obv
        from analysis.vsa import analyse_vsa

        _obv = analyse_obv(active_ohlcv, is_intraday=True)
        obv_div_val = _obv.divergence
        aligned_obv = (
            ("BULLISH_DIVERGENCE", "BULLISH_CONVERGENCE")
            if is_bull
            else ("BEARISH_DIVERGENCE", "BEARISH_CONVERGENCE")
        )
        opposing_obv = "BEARISH_DIVERGENCE" if is_bull else "BULLISH_DIVERGENCE"
        if _obv.divergence in aligned_obv:
            conf_bonus += 6
        elif _obv.divergence == opposing_obv:
            flow_penalty += 10

        _dmi = evaluate_triple_dmi(active_ohlcv, is_intraday=True)
        dmi_model_val = _dmi.verdict
        aligned_dmi = (
            ("TRIPLE_BULLISH_CONFIRMED", "BULLISH_ESTABLISHED")
            if is_bull
            else ("TRIPLE_BEARISH_CONFIRMED", "BEARISH_ESTABLISHED")
        )
        opposing_dmi = "TRIPLE_BEARISH_CONFIRMED" if is_bull else "TRIPLE_BULLISH_CONFIRMED"
        if _dmi.verdict in aligned_dmi:
            conf_bonus += 6
        elif _dmi.verdict == opposing_dmi:
            flow_penalty += 10

        _vsa = analyse_vsa(active_ohlcv, symbol=clean_sym, is_intraday=True)
        vsa_signal_val = _vsa.vsa_signal
        if _vsa.bias == direction:
            conf_bonus += min(8, max(4, _vsa.conviction_modifier))
        elif _vsa.is_fake_breakout_risk:
            flow_penalty += 8

        _avwap = detect_intraday_anchors(active_ohlcv, spot_price=spot)
        avwap_bias_val = _avwap.get("bias", "NEUTRAL")
        if avwap_bias_val == direction:
            conf_bonus += 5
    except Exception as e_flow:
        logger.debug(f"{tag} Flow analysis skipped: {e_flow}")

    return vsa_signal_val, avwap_bias_val, obv_div_val, dmi_model_val, conf_bonus, flow_penalty


def dampen_choppy_directional_confidence(
    *,
    confidence: int,
    signals: list[str],
    eagle_regime: Any,
    direction: Direction,
    curr_time: dtime,
    is_institutional_thrust: bool,
) -> int:
    """Apply symmetric balanced/chop regime confidence cap unless fade/thrust exempt."""
    is_range_boundary_fade = any(
        s in signals
        for s in (
            "DISTRIBUTION_TOP",
            "ACCUMULATION_BOTTOM",
            "LONG_UNWINDING_FLUSH",
            "SHORT_SQUEEZE_UNWIND",
            "SUPPLY_ZONE_SWEEP",
            "DEMAND_ZONE_SWEEP",
            "INTRADAY_CAPITULATION_REVERSAL",
            "FAILED_DAY_HIGH_BREAKOUT",
            "FAILED_DAY_LOW_BREAKDOWN",
        )
    )
    thrust_tag = (
        "INSTITUTIONAL_EXPANSION_THRUST"
        if direction == "BULLISH"
        else "INSTITUTIONAL_EXPANSION_BREAKDOWN"
    )
    opening_exempt = direction == "BEARISH" and curr_time <= dtime(9, 45) and len(signals) >= 3
    if (
        eagle_regime is not None
        and not is_range_boundary_fade
        and not is_institutional_thrust
        and thrust_tag not in signals
        and not opening_exempt
    ):
        raw_adx = getattr(eagle_regime, "adx_14", None)
        raw_chop = getattr(eagle_regime, "chop_index", None)
        low_adx = raw_adx is not None and 0 < float(raw_adx) < 22.0
        high_chop = raw_chop is not None and float(raw_chop) >= 50.0
        if (
            high_chop
            or eagle_regime.overall_environment in ("WHIPSAW_CHOP_TRAP", "BALANCED_RANGE")
            or low_adx
        ):
            confidence = min(78, max(50, confidence - 10))
    return confidence


def audit_directional_option_liquidity_and_friction(
    *,
    best_contract: Any,
    underlying: str,
    clean_sym: str,
    direction: Direction,
    lot_sz: int,
    opt_ltp: float,
    t1_premium: float,
    sl_premium: float,
    is_test_runner: bool,
    logger: logging.Logger,
) -> tuple[dict[str, Any], float, str, Optional[str], Optional[str]]:
    """Run unified option liquidity + Apr-2026 friction viability check for CE/PE index setups.

    Returns `(liq_audit, bid_ask_spread_pct, liquidity_status, friction_badge, veto_reason)`.
    """
    side_label = "call" if direction == "BULLISH" else "put"
    try:
        from market.options import audit_option_liquidity

        liq_audit = audit_option_liquidity(best_contract, underlying=underlying, lot_size=lot_sz)
    except Exception as e_liq:
        logger.debug(f"[{clean_sym}] Option liquidity audit fallback: {e_liq}")
        liq_audit = {"liquidity_status": "UNKNOWN", "bid_ask_spread_pct": 0.0}

    bid_ask_spread_pct = (
        float(liq_audit.get("bid_ask_spread_pct"))
        if liq_audit.get("bid_ask_spread_pct") is not None
        else 0.0
    )
    liquidity_status = str(liq_audit.get("liquidity_status") or "UNKNOWN")

    if not is_test_runner and (
        liquidity_status == "ILLIQUID"
        or (liq_audit.get("bid_ask_spread_pct") is not None and bid_ask_spread_pct > 6.0)
    ):
        msg = (
            f"[{clean_sym}] Index {side_label} setup rejected due to illiquid option contract: "
            f"status={liquidity_status}, spread={bid_ask_spread_pct:.1f}%"
        )
        logger.warning(msg)
        return liq_audit, bid_ask_spread_pct, liquidity_status, None, msg

    if not is_test_runner and opt_ltp > 0 and t1_premium > opt_ltp and 0 < sl_premium < opt_ltp:
        try:
            from engine.option_target_calibration import evaluate_option_friction_viability

            _bid = float(
                getattr(best_contract, "best_bid", 0.0) or getattr(best_contract, "bid", 0.0) or 0.0
            )
            _ask = float(
                getattr(best_contract, "best_ask", 0.0) or getattr(best_contract, "ask", 0.0) or 0.0
            )
            _fric = evaluate_option_friction_viability(
                entry_price=opt_ltp,
                target_1=t1_premium,
                stop_loss=sl_premium,
                quantity=lot_sz,
                bid=_bid,
                ask=_ask,
                segment="OPTIONS",
                max_spread_pct=5.5,
                max_friction_drag_pct=28.0,
                min_net_rr=1.05,
            )
            if not _fric["viable"]:
                msg = (
                    f"[{clean_sym}] Index {side_label} setup rejected pre-creation on friction/spread: "
                    f"{_fric['reason']}"
                )
                logger.info(msg)
                return liq_audit, bid_ask_spread_pct, liquidity_status, None, msg
        except Exception as _e_fric:
            logger.debug(f"[{clean_sym}] Index {side_label} friction check skipped: {_e_fric}")

    execution_friction_badge = (
        f"⚠️ WIDE SPREAD ({bid_ask_spread_pct:.1f}%) — STRICT LIMIT ONLY"
        if bid_ask_spread_pct > 2.5
        else None
    )
    return liq_audit, bid_ask_spread_pct, liquidity_status, execution_friction_badge, None


def compute_synthetic_spot_anchored_stop(
    *,
    clean_sym: str,
    direction: Direction,
    spot: float,
    strike: float,
    opt_ltp: float,
    opt_delta: Optional[float],
    opt_gamma: Optional[float],
    calc_risk: float,
    vix_val: Optional[float],
    atr_14_local: float,
    daily_levels: Any,
    day_low: Optional[float],
    day_high: Optional[float],
    prev_day_low: Optional[float],
    prev_day_high: Optional[float],
    effective_vwap: float,
    signals: list[str],
    active_ohlcv: Any,
    curr_time: dtime,
    lot_sz: int,
    opt_exchange: str,
    best_contract: Any,
    stage: str,
    has_prox_cue: bool,
    is_institutional_thrust: bool,
    logger: logging.Logger,
) -> dict[str, Any]:
    """Compute symmetric spot-anchored structural SL, fractal pullback & delta-harmonized option targets."""
    from engine.detectors.index_option_common import calibrate_index_option_risk_and_targets

    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"

    has_qualified_delta = bool(
        opt_delta and (float(opt_delta) > 0 if is_bull else float(opt_delta) != 0)
    )
    eff_delta = abs(float(opt_delta)) if has_qualified_delta else 0.50
    spot_risk_pts = round(calc_risk / max(0.20, eff_delta), 1)

    if not (vix_val and float(vix_val) > 0):
        try:
            from engine.market_regime_gate import get_cached_regime

            _reg_v = get_cached_regime()
            if _reg_v and getattr(_reg_v, "vix", None) and float(_reg_v.vix) > 0:
                vix_val = float(_reg_v.vix)
        except Exception as e_vix:
            logger.debug(f"{tag} Regime VIX fallback: {e_vix}")
            vix_val = None
    from analysis.dmi_filter import compute_vix_regime_scalar

    vix_scalar = compute_vix_regime_scalar(vix_val)
    effective_atr_5m = atr_14_local if (atr_14_local and atr_14_local > 0) else 0.0
    if effective_atr_5m <= 0 and daily_levels and getattr(daily_levels, "atr_14", None):
        effective_atr_5m = float(daily_levels.atr_14) * 0.12

    if effective_atr_5m > 0:
        dynamic_spot_sl_floor = round(max(effective_atr_5m * 0.85 * vix_scalar, spot * 0.0015), 1)
        dynamic_buffer = round(max(effective_atr_5m * 0.25, spot * 0.0008), 1)
    else:
        dynamic_spot_sl_floor = round(spot * 0.0018 * vix_scalar, 1)
        dynamic_buffer = round(spot * 0.0010, 1)

    effective_spot_risk = max(spot_risk_pts, dynamic_spot_sl_floor)
    max_allowable_spot_risk = max(effective_spot_risk * 1.6, spot * 0.005)

    if is_bull:
        underlying_spot_sl = round(spot - effective_spot_risk, 1)
        if day_low and day_low > 0 and day_low < spot:
            buffered_dl = round(day_low - dynamic_buffer, 1)
            if (spot - buffered_dl) <= max_allowable_spot_risk:
                underlying_spot_sl = min(buffered_dl, round(spot - dynamic_spot_sl_floor, 1))
            else:
                local_swing_l = spot - effective_spot_risk
                if (
                    active_ohlcv is not None
                    and hasattr(active_ohlcv, "iloc")
                    and len(active_ohlcv) >= 3
                ):
                    try:
                        col_l = "low" if "low" in active_ohlcv.columns else "Low"
                        local_swing_l = float(active_ohlcv[col_l].iloc[-4:].min()) - dynamic_buffer
                    except Exception as e_swing:
                        logger.debug(f"{tag} Local swing calculation fallback: {e_swing}")
                underlying_spot_sl = round(
                    max(
                        spot - max_allowable_spot_risk,
                        min(local_swing_l, spot - dynamic_spot_sl_floor),
                    ),
                    1,
                )
        if (
            0 < effective_vwap < spot
            and "VWAP_BREAKOUT" in signals
            and not any(
                s in signals
                for s in ("ACCUMULATION_BOTTOM", "FAILED_DAY_LOW_BREAKDOWN", "PDL_DEMAND_REJECTION")
            )
        ):
            vwap_sl_floor = round(
                min(spot - dynamic_spot_sl_floor, effective_vwap - dynamic_buffer), 1
            )
            underlying_spot_sl = max(underlying_spot_sl, vwap_sl_floor)
        htf_target = day_high if (day_high and day_high > spot) else prev_day_high
    else:
        underlying_spot_sl = round(spot + effective_spot_risk, 1)
        if day_high and day_high > 0 and day_high > spot:
            buffered_dh = round(day_high + dynamic_buffer, 1)
            if (buffered_dh - spot) <= max_allowable_spot_risk:
                underlying_spot_sl = max(buffered_dh, round(spot + dynamic_spot_sl_floor, 1))
            else:
                local_swing_h = spot + effective_spot_risk
                if (
                    active_ohlcv is not None
                    and hasattr(active_ohlcv, "iloc")
                    and len(active_ohlcv) >= 3
                ):
                    try:
                        col_h = "high" if "high" in active_ohlcv.columns else "High"
                        local_swing_h = float(active_ohlcv[col_h].iloc[-4:].max()) + dynamic_buffer
                    except Exception as e_swing:
                        logger.debug(f"{tag} Local swing calculation fallback: {e_swing}")
                underlying_spot_sl = round(
                    min(
                        spot + max_allowable_spot_risk,
                        max(local_swing_h, spot + dynamic_spot_sl_floor),
                    ),
                    1,
                )
        if (
            effective_vwap > spot
            and "VWAP_BREAKDOWN" in signals
            and not any(
                s in signals
                for s in ("DISTRIBUTION_TOP", "FAILED_DAY_HIGH_BREAKOUT", "PDH_SUPPLY_REJECTION")
            )
        ):
            vwap_sl_cap = round(
                max(spot + dynamic_spot_sl_floor, effective_vwap + dynamic_buffer), 1
            )
            underlying_spot_sl = min(underlying_spot_sl, vwap_sl_cap)
        htf_target = day_low if (day_low and day_low < spot) else prev_day_low

    fractal_info = refine_index_fractal_entry(
        clean_sym=clean_sym,
        direction=direction,
        spot=spot,
        underlying_spot_sl=underlying_spot_sl,
        htf_target=htf_target,
        df_ltf=active_ohlcv,
        atr_5m=effective_atr_5m,
        dynamic_spot_sl_floor=dynamic_spot_sl_floor,
        opt_ltp=opt_ltp,
        eff_delta=eff_delta,
        opt_gamma=opt_gamma or 0.0,
        logger=logger,
    )
    if fractal_info.get("refined_spot_sl", 0.0) > 0:
        underlying_spot_sl = fractal_info["refined_spot_sl"]

    actual_spot_risk = max(
        1.0, (spot - underlying_spot_sl) if is_bull else (underlying_spot_sl - spot)
    )
    delta_derived_opt_risk = round(actual_spot_risk * eff_delta, 1)

    from config.quant_policy import compute_spread_mandate_spot_limit

    max_naked_spot_distance = compute_spread_mandate_spot_limit(spot, live_vix=vix_val)
    if max_naked_spot_distance is None:
        max_naked_spot_distance = round(spot * 0.0025, 2)
    is_wide_spot_risk = bool(
        actual_spot_risk > max_naked_spot_distance or delta_derived_opt_risk > (opt_ltp * 0.28)
    )

    afternoon_scale = 0.75 if curr_time >= dtime(14, 0) else 1.0
    max_opt_risk = min(
        max(2.0, round(opt_ltp * 0.25, 1)),
        round(max(calc_risk, delta_derived_opt_risk) * afternoon_scale, 1),
    )
    min_opt_risk = min(max_opt_risk, max(3.0, round(opt_ltp * 0.08, 1)))
    eff_opt_risk = (
        max(min_opt_risk, delta_derived_opt_risk)
        if is_wide_spot_risk
        else max(min_opt_risk, min(delta_derived_opt_risk, max_opt_risk))
    )
    cal_final = calibrate_index_option_risk_and_targets(
        clean_sym=clean_sym,
        opt_ltp=opt_ltp,
        sl_premium=round(max(0.5, opt_ltp - eff_opt_risk), 1),
        t0_5_premium=round(opt_ltp + (eff_opt_risk * 1.15), 1),
        t1_premium=round(opt_ltp + (eff_opt_risk * 2.0), 1),
        t2_premium=round(opt_ltp + (eff_opt_risk * 3.5), 1),
        t3_premium=round(opt_ltp + (eff_opt_risk * 5.5), 1),
        opt_delta=eff_delta,
        vix_val=vix_val,
        atr_5m=effective_atr_5m,
        lot_sz=lot_sz,
        exchange=opt_exchange,
        bid=getattr(best_contract, "bid", None),
        ask=getattr(best_contract, "ask", None),
        preserve_raw_risk=True,
    )
    sl_premium = cal_final["sl_premium"]
    calc_risk_out = cal_final["calc_risk"]
    t0_5_premium = cal_final["t0_5_premium"]
    t1_premium = cal_final["t1_premium"]
    t2_premium = cal_final["t2_premium"]
    t3_premium = cal_final["t3_premium"]
    rr_str = cal_final["rr_str"]
    net_rr_str = cal_final["net_rr_str"]
    max_loss_rupees = round(max(0.1, opt_ltp - sl_premium) * lot_sz, 0)
    t1_pct = round(((t1_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else 20.0
    sl_pct = round(((sl_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else -12.0

    ext_atr = float(fractal_info.get("extension_atr") or 0.0)
    is_limit_pullback = bool(
        stage == "IGNITED"
        and not has_prox_cue
        and fractal_info.get("pullback_recommended")
        and (not is_institutional_thrust or ext_atr > 0.65)
        and float(fractal_info.get("limit_opt_entry") or 0.0)
        > (sl_premium + max(3.0, opt_ltp * 0.05))
    )
    effective_entry_type = "MOMENTUM_BREAKOUT" if is_bull else "MOMENTUM_BREAKDOWN"
    effective_trigger_opt = opt_ltp if (opt_ltp and opt_ltp > 0) else strike
    out_stage = stage
    if is_limit_pullback:
        pb_entry = round(float(fractal_info["limit_opt_entry"]), 1)
        pb_risk = max(3.0, round(pb_entry - sl_premium, 1))
        t0_5_premium = round(pb_entry + (pb_risk * 1.15), 1)
        t1_premium = round(pb_entry + (pb_risk * 2.0), 1)
        t2_premium = round(pb_entry + (pb_risk * 3.5), 1)
        t3_premium = round(pb_entry + (pb_risk * 5.5), 1)
        calc_risk_out = pb_risk
        out_stage = "PRIMED"
        effective_entry_type = "LIMIT_ON_PULLBACK"
        effective_trigger_opt = pb_entry
        max_loss_rupees = round(max(0.1, pb_entry - sl_premium) * lot_sz, 0)
        t1_pct = round(((t1_premium - pb_entry) / max(0.1, pb_entry)) * 100, 1)
        sl_pct = round(((sl_premium - pb_entry) / max(0.1, pb_entry)) * 100, 1)

    return {
        "fractal_info": fractal_info,
        "has_qualified_delta": has_qualified_delta,
        "vix_val": vix_val,
        "eff_delta": eff_delta,
        "effective_atr_5m": effective_atr_5m,
        "dynamic_spot_sl_floor": dynamic_spot_sl_floor,
        "dynamic_buffer": dynamic_buffer,
        "underlying_spot_sl": underlying_spot_sl,
        "actual_spot_risk": actual_spot_risk,
        "delta_derived_opt_risk": delta_derived_opt_risk,
        "is_wide_spot_risk": is_wide_spot_risk,
        "sl_premium": sl_premium,
        "calc_risk": calc_risk_out,
        "t0_5_premium": t0_5_premium,
        "t1_premium": t1_premium,
        "t2_premium": t2_premium,
        "t3_premium": t3_premium,
        "rr_str": rr_str,
        "net_rr_str": net_rr_str,
        "max_loss_rupees": max_loss_rupees,
        "t1_pct": t1_pct,
        "sl_pct": sl_pct,
        "stage": out_stage,
        "is_limit_pullback": is_limit_pullback,
        "effective_entry_type": effective_entry_type,
        "effective_trigger_opt": effective_trigger_opt,
    }
