"""
engine/detectors/index_directional_stages/select_and_risk.py
────────────────────────────────────────────────────────────
Stage 5 of unified CE/PE index setup detection:
- Select top-ranked option contract & resolve Greeks/DTE
- Score confidence + premium velocity bleed veto + counter-trend / counter-VWAP vetoes
- Compute execution trade plan, VIX-adaptive net-after-cost R:R & spot-anchored stop loss
- Evaluate velocity regime, cross-index divergence, screener alignment, headline & liquidity
"""

from __future__ import annotations

import logging
from datetime import time as dtime

from engine.alert_expiry import classify_expiry_type
from engine.detectors.index_directional_chain import resolve_contract_greeks_and_dte
from engine.detectors.index_directional_gates import (
    check_cross_index_divergence_guard,
    get_cached_screener_alignment,
)
from engine.detectors.index_directional_risk import (
    audit_directional_option_liquidity_and_friction,
    compute_synthetic_spot_anchored_stop,
    dampen_choppy_directional_confidence,
    evaluate_institutional_flow_confluence,
)
from engine.detectors.index_directional_spec import DirectionSpec, DirectionalEvalState
from engine.detectors.index_directional_stages.headline_summary import (
    build_directional_headline_and_summary,
)
from engine.detectors.index_option_common import (
    apply_0dte_opening_whipsaw_guard,
    calibrate_index_option_risk_and_targets,
    normalize_primed_stage_and_confidence,
)
from engine.index_velocity import calculate_premium_velocity
from market.instruments import format_strike

logger = logging.getLogger(__name__)


def run_select_and_risk(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Execute Stage 5 (Contract Selection -> Confidence/Flow -> Risk/Stop/SL -> Headline/Liq)."""
    best = st.contracts[0]
    spot = st.spot
    clean_sym = st.clean_sym
    opt_type = spec.option_type
    signals = st.signals
    signal_tags = st.signal_tags
    eff_vwap = st.effective_vwap
    curr_time = st.curr_time

    strike = float(getattr(best, "strike", spot))
    opt_ltp = float(getattr(best, "last_price", 0.0) or 0.0)
    contract_sym = getattr(best, "symbol", f"{clean_sym}{format_strike(strike)}{opt_type}")
    exp_date = getattr(best, "expiry", None)
    oi = int(getattr(best, "oi", 0) or 0)
    oi_change = int(getattr(best, "oi_change", 0) or 0)
    volume = int(getattr(best, "volume", 0) or 0)
    vol_oi_ratio = round(volume / max(1, oi), 2)
    pchange = float(getattr(best, "pchange", 0.0) or 0.0)
    exp_type = classify_expiry_type(exp_date, st.underlying) if exp_date else "WEEKLY"

    opt_delta, opt_gamma, opt_iv, dte_days, is_0dte = resolve_contract_greeks_and_dte(
        contract=best,
        spot=spot,
        strike=strike,
        opt_ltp=opt_ltp,
        opt_type=opt_type,
        exp_date=exp_date,
        now_dt=st.now_dt,
        caller_tag=spec.caller_tag,
        logger=logger,
    )

    # Confidence scoring
    confidence = 58
    for sig in signals:
        confidence += spec.signal_bonuses.get(sig, 5)
    confidence += min(8, int(vol_oi_ratio * 3))
    if pchange >= 10.0:
        confidence += 6
    if spec.is_bullish:
        if st.roc_metric.is_accelerating_up and st.roc_metric.is_meaningful_up:
            confidence += 5
        if "ACCUMULATION_BOTTOM" in signals and st.roc_metric.is_decelerating_down:
            confidence += 5
    else:
        if st.roc_metric.is_accelerating_down and st.roc_metric.is_meaningful_down:
            confidence += 5
        if "DISTRIBUTION_TOP" in signals and st.roc_metric.is_decelerating_up:
            confidence += 4
    if st.cand_oi_roc >= 15.0:
        confidence += 3

    prem_vel = calculate_premium_velocity(contract_sym, opt_ltp)
    signal_tags["premium_velocity"] = round(prem_vel, 2)
    if prem_vel <= -10.0:
        logger.info(
            "%s Suppressed %s on %s: Option premium bleeding rapidly (%.1f).",
            spec.log_tag,
            opt_type,
            clean_sym,
            prem_vel,
        )
        return False
    if prem_vel >= 25.0:
        confidence += 5
    elif prem_vel >= 10.0:
        confidence += 3

    if spec.is_bullish:
        cpr_pivot_ref = st.cpr_pivot if st.cpr_pivot > 0 else st.cpr_bottom
        cpr_ok = bool(cpr_pivot_ref <= 0 or spot >= (cpr_pivot_ref * 0.9995))
        cpr_sigs = (
            "DAY_HIGH_BREAKOUT",
            "DAY_HIGH_PROXIMITY",
            "CAMARILLA_H4_BREAKOUT",
            "CAMARILLA_H4_PROXIMITY",
        )
        counter_cpr_headwind = bool(st.cpr_bottom > 0 and spot < (st.cpr_bottom * 0.996))
    else:
        cpr_pivot_ref = st.cpr_pivot if st.cpr_pivot > 0 else st.cpr_top
        cpr_ok = bool(cpr_pivot_ref <= 0 or spot <= (cpr_pivot_ref * 1.0005))
        cpr_sigs = (
            "DAY_LOW_BREAKDOWN",
            "DAY_LOW_PROXIMITY",
            "CAMARILLA_L4_BREAKDOWN",
            "CAMARILLA_L4_PROXIMITY",
        )
        counter_cpr_headwind = bool(st.cpr_top > 0 and spot > (st.cpr_top * 1.004))
    if (
        st.is_narrow_cpr
        and cpr_ok
        and (st.is_institutional_thrust or any(s in signals for s in cpr_sigs))
    ):
        confidence += 6
    elif counter_cpr_headwind:
        confidence -= 8

    vsa_sig, avwap_bias, obv_div, dmi_model, flow_bonus, flow_penalty = (
        evaluate_institutional_flow_confluence(
            active_ohlcv=st.active_ohlcv,
            clean_sym=clean_sym,
            spot=spot,
            direction=spec.direction,
            curr_time=curr_time,
            logger=logger,
        )
    )
    confidence += flow_bonus

    eagle = getattr(st.adaptive_regime, "eagle", None) if st.adaptive_regime else None
    if spec.is_bullish:
        mtf_15m = getattr(getattr(eagle, "multi_tf", None), "trend_15m", "") if eagle else ""
        rising_v = False
        if (
            (st.is_reversal_escape or "DAY_LOW_DEMAND_BOUNCE" in signals)
            and st.day_low
            and st.day_low > 0
            and ((spot - st.day_low) / st.day_low * 100.0) >= 0.20
            and st.cand_pchange >= 12.0
            and st.active_ohlcv is not None
            and len(st.active_ohlcv) >= 3
        ):
            try:
                cc = "close" if "close" in st.active_ohlcv.columns else "Close"
                c3 = [float(x) for x in st.active_ohlcv[cc].iloc[-3:]]
                rising_v = c3[0] < c3[1] < c3[2]
            except Exception:
                rising_v = False
        has_abs = bool(
            st.cvd_divergence_status == "BULLISH_ABSORPTION"
            or (st.obi_50_val is not None and st.obi_50_val >= 0.15)
            or rising_v
        )
        if (
            eff_vwap > 0
            and spot < (eff_vwap * 0.998)
            and mtf_15m == "BEARISH"
            and dmi_model == "TRIPLE_BEARISH_CONFIRMED"
            and avwap_bias == "BEARISH"
            and not has_abs
        ):
            return False
        if (
            not st.is_test_runner
            and eff_vwap > 0
            and spot < (eff_vwap * 0.997)
            and mtf_15m == "BEARISH"
            and not has_abs
        ):
            v_bot = {
                "DAY_LOW_DEMAND_BOUNCE",
                "INTRADAY_CAPITULATION_REVERSAL",
                "FAILED_DAY_LOW_BREAKDOWN",
                "ACCUMULATION_BOTTOM",
                "DOUBLE_BOTTOM_BREAKOUT",
                "V_BOTTOM",
            }
            if not any(s in v_bot for s in signals):
                return False
    else:
        mtf_15m_pe = getattr(getattr(eagle, "multi_tf", None), "trend_15m", "") if eagle else ""
        mtf_5m = getattr(getattr(eagle, "multi_tf", None), "trend_5m", "") if eagle else ""
        has_exh = bool(
            st.cvd_divergence_status == "BEARISH_EXHAUSTION"
            or (st.obi_50_val is not None and st.obi_50_val <= -0.15)
        )
        if (
            dmi_model == "TRIPLE_BULLISH_CONFIRMED"
            and (mtf_15m_pe == "BULLISH" or mtf_5m == "BULLISH" or obv_div == "BULLISH_DIVERGENCE")
            and not has_exh
        ):
            return False

    confidence = max(50, min(92, confidence) - flow_penalty)
    confidence = dampen_choppy_directional_confidence(
        confidence=confidence,
        signals=signals,
        eagle_regime=eagle,
        direction=spec.direction,
        curr_time=curr_time,
        is_institutional_thrust=st.is_institutional_thrust,
    )

    _open_drive_sigs = (
        (
            "DAY_HIGH_BREAKOUT",
            "VWAP_BREAKOUT",
            "CAMARILLA_H4_BREAKOUT",
            "INSTITUTIONAL_EXPANSION_BREAKOUT",
            "PDL_DEMAND_REJECTION",
        )
        if spec.is_bullish
        else (
            "DAY_LOW_BREAKDOWN",
            "VWAP_BREAKDOWN",
            "CAMARILLA_L4_BREAKDOWN",
            "INSTITUTIONAL_EXPANSION_BREAKDOWN",
            "PDH_SUPPLY_REJECTION",
        )
    )
    is_open_drive = (curr_time <= dtime(9, 45)) and any(s in signals for s in _open_drive_sigs)
    prox_tuple = (
        ("CAMARILLA_H4_PROXIMITY", "DAY_HIGH_PROXIMITY")
        if spec.is_bullish
        else ("CAMARILLA_L4_PROXIMITY", "DAY_LOW_PROXIMITY")
    )
    if (
        len(signals) == 1
        and not st.is_explosive_momentum
        and not is_open_drive
        and not any(p in signals for p in prox_tuple)
    ):
        confidence = min(72, confidence)

    has_prox_cue = any(s in signals for s in prox_tuple)
    if spec.is_bullish:
        lvl_brk = any(
            s in signals
            for s in (
                "ACCUMULATION_BOTTOM",
                "INTRADAY_CAPITULATION_REVERSAL",
                "CAMARILLA_H4_BREAKOUT",
                "DAY_HIGH_BREAKOUT",
                "PDL_DEMAND_REJECTION",
                "DEMAND_ZONE_SWEEP",
                "FAILED_DAY_LOW_BREAKDOWN",
                "DOUBLE_BOTTOM_BREAKOUT",
            )
        )
        rev_brk = (
            st.is_institutional_thrust
            or lvl_brk
            or (
                not has_prox_cue
                and any(
                    s in signals for s in ("DAY_LOW_DEMAND_BOUNCE", "VWAP_RECLAIM", "VWAP_BREAKOUT")
                )
            )
        )
    else:
        is_bd_trig = any(
            s in signals
            for s in (
                "DAY_LOW_BREAKDOWN",
                "VWAP_BREAKDOWN",
                "CAMARILLA_L4_BREAKDOWN",
                "INSTITUTIONAL_EXPANSION_BREAKDOWN",
            )
        )
        lvl_brk = any(
            s in signals
            for s in (
                "DISTRIBUTION_TOP",
                "INTRADAY_CAPITULATION_TOP",
                "CAMARILLA_L4_BREAKDOWN",
                "DAY_LOW_BREAKDOWN",
                "PDH_SUPPLY_REJECTION",
                "SUPPLY_ZONE_SWEEP",
                "FAILED_DAY_HIGH_BREAKOUT",
                "DOUBLE_TOP_BREAKDOWN",
            )
        )
        rev_brk = (
            st.is_institutional_thrust
            or (is_open_drive and is_bd_trig and not has_prox_cue)
            or lvl_brk
            or (
                not has_prox_cue
                and any(
                    s in signals
                    for s in ("DAY_HIGH_SUPPLY_REJECTION", "VWAP_REJECTION", "VWAP_BREAKDOWN")
                )
            )
        )

    if rev_brk:
        stage = "IGNITED"
    elif has_prox_cue:
        stage = "PRIMED"
        confidence = normalize_primed_stage_and_confidence(
            stage=stage,
            confidence=confidence,
            direction=spec.direction,
            dmi_model_val=dmi_model,
            obv_div_val=obv_div,
        )
    elif signals == ["VCP_COILING"] or st.extra.get("is_vcp_early_warning"):
        stage = "EARLY_WARNING"
    elif st.is_institutional_thrust:
        stage = "IGNITED"
    else:
        stage = "IGNITED" if (pchange >= 8.0 or vol_oi_ratio >= 1.5) else "EARLY_WARNING"

    stage, confidence = apply_0dte_opening_whipsaw_guard(
        direction=spec.direction,
        stage=stage,
        confidence=confidence,
        is_0dte_today=st.is_0dte_today,
        curr_time=curr_time,
        active_ohlcv=st.active_ohlcv,
        obi_50_val=st.obi_50_val,
        is_institutional_thrust=st.is_institutional_thrust,
        signals_count=len(signals),
        is_test_runner=st.is_test_runner,
    )

    try:
        from engine.trade_plan import calculate_option_execution_plan, get_market_status
        from engine.position_sizer import get_lot_size as _gls

        st.lot_sz = _gls(st.underlying) or st.lot_sz
        opt_plan = (
            calculate_option_execution_plan(
                trade_plan=None,
                option_type=opt_type,
                strike=strike,
                expiry=exp_date or "",
                option_ltp=opt_ltp,
                lot_size=st.lot_sz,
                spot=spot,
                contract_symbol=contract_sym,
            )
            if (opt_ltp > 0 and exp_date)
            else None
        )
        mkt_status = get_market_status(st.opt_exchange)
    except Exception:
        opt_plan = None
        mkt_status = {"status": "SESSION_OPEN", "label": "⚡ SESSION OPEN"}

    t1_prem = opt_plan["t1_premium"] if opt_plan else round(opt_ltp * 1.24, 1)
    t2_prem = opt_plan.get("t2_premium") if opt_plan else round(opt_ltp * 1.42, 1)
    t3_prem = opt_plan.get("t3_premium") if opt_plan else round(opt_ltp * 1.66, 1)
    sl_prem = opt_plan["sl_premium"] if opt_plan else round(max(0.5, opt_ltp * 0.88), 1)
    t0_5_prem = (
        opt_plan.get("t0_5_premium")
        if opt_plan
        else round(opt_ltp + max(1.0, opt_ltp - sl_prem), 1)
    )
    rr_str = opt_plan.get("option_rr", "1:2.0") if opt_plan else "1:2.0"
    net_rr_str = opt_plan.get("net_option_rr", rr_str) if opt_plan else rr_str

    dl = st.extra.get("dl")
    eff_atr_5m = st.atr_5m if (st.atr_5m and st.atr_5m > 0) else 0.0
    if eff_atr_5m <= 0 and dl and getattr(dl, "atr_14", None):
        eff_atr_5m = float(dl.atr_14) * 0.12

    calc_risk = max(1.0, opt_ltp - sl_prem) if opt_ltp > 0 else 10.0
    if opt_ltp > 0:
        cal = calibrate_index_option_risk_and_targets(
            clean_sym=clean_sym,
            opt_ltp=opt_ltp,
            sl_premium=sl_prem,
            t0_5_premium=t0_5_prem,
            t1_premium=t1_prem,
            t2_premium=t2_prem,
            t3_premium=t3_prem,
            opt_delta=opt_delta,
            vix_val=st.vix_val,
            atr_5m=eff_atr_5m,
            lot_sz=st.lot_sz,
            exchange=st.opt_exchange,
            bid=getattr(best, "bid", None),
            ask=getattr(best, "ask", None),
        )
        calc_risk = cal["calc_risk"]
        sl_prem = cal["sl_premium"]
        t0_5_prem = cal["t0_5_premium"]
        t1_prem = cal["t1_premium"]
        t2_prem = cal["t2_premium"]
        t3_prem = cal["t3_premium"]
        rr_str = cal["rr_str"]
        net_rr_str = cal["net_rr_str"]
        if not cal["passes_net_rr"]:
            logger.info(
                "%s Rejected %s: net R:R %s < 1:1.50.", spec.log_tag, contract_sym, net_rr_str
            )
            return False

    friction_pts = (
        opt_plan.get("friction_pts", round(opt_ltp * 0.012 + 0.35, 2))
        if opt_plan
        else round(opt_ltp * 0.012 + 0.35, 2)
    )

    sl_res = compute_synthetic_spot_anchored_stop(
        clean_sym=clean_sym,
        direction=spec.direction,
        spot=spot,
        strike=strike,
        opt_ltp=opt_ltp,
        opt_delta=opt_delta,
        opt_gamma=opt_gamma,
        calc_risk=calc_risk,
        vix_val=st.vix_val,
        atr_14_local=st.atr_5m or 0.0,
        daily_levels=dl,
        day_low=st.day_low,
        day_high=st.day_high,
        prev_day_low=st.prev_day_low,
        prev_day_high=st.prev_day_high,
        effective_vwap=eff_vwap,
        signals=signals,
        active_ohlcv=st.active_ohlcv,
        curr_time=curr_time,
        lot_sz=st.lot_sz,
        opt_exchange=st.opt_exchange,
        best_contract=best,
        stage=stage,
        has_prox_cue=has_prox_cue,
        is_institutional_thrust=st.is_institutional_thrust,
        logger=logger,
    )
    st.vix_val = sl_res["vix_val"]
    stage = sl_res["stage"]
    st.stage = stage

    vel_regime = "NORMAL_TREND"
    vel_score = 50.0
    try:
        from engine.index_velocity import calculate_index_velocity

        vm = calculate_index_velocity(
            clean_sym, spot=spot, ohlcv_5m=st.ohlcv_5m, day_high=st.day_high, day_low=st.day_low
        )
        vel_regime, vel_score = vm.regime, vm.velocity_score
    except Exception as e_vel:
        logger.debug("%s Velocity check suppressed: %s", spec.log_tag, e_vel)

    vel_badge = (
        "🚀 LEADER "
        if vel_regime == "LEADER_EXPANSION"
        else ("⚠️ LOW VELOCITY " if vel_regime == "CHOP_PINNED" else "")
    )
    cross_idx = check_cross_index_divergence_guard(clean_sym=clean_sym, direction=spec.direction)
    if cross_idx.get("divergent"):
        confidence = max(62, confidence + int(cross_idx.get("conf_delta", -6) or -6))
    scr_align = get_cached_screener_alignment(
        clean_sym=clean_sym, direction=spec.direction, contract_sym=contract_sym
    )
    if scr_align.get("conf_delta"):
        confidence = min(96, max(62, confidence + int(scr_align["conf_delta"])))

    st.extra.update(
        {
            "best": best,
            "strike": strike,
            "opt_ltp": opt_ltp,
            "contract_sym": contract_sym,
            "exp_date": exp_date,
            "exp_type": exp_type,
            "oi": oi,
            "oi_change": oi_change,
            "volume": volume,
            "vol_oi_ratio": vol_oi_ratio,
            "pchange": pchange,
            "opt_delta": opt_delta,
            "opt_gamma": opt_gamma,
            "opt_iv": opt_iv,
            "dte_days": dte_days,
            "is_0dte": is_0dte,
            "prem_vel": prem_vel,
            "vsa_signal_val": vsa_sig,
            "avwap_bias_val": avwap_bias,
            "obv_div_val": obv_div,
            "dmi_model_val": dmi_model,
            "confidence": confidence,
            "opt_plan": opt_plan,
            "mkt_status": mkt_status,
            "friction_pts": friction_pts,
            "vel_regime": vel_regime,
            "vel_score": vel_score,
            "vel_badge": vel_badge,
            "fractal_info": sl_res["fractal_info"],
            "has_qualified_delta": sl_res["has_qualified_delta"],
            "eff_delta": sl_res["eff_delta"],
            "effective_atr_5m": sl_res["effective_atr_5m"],
            "underlying_spot_sl": sl_res["underlying_spot_sl"],
            "actual_spot_risk": sl_res["actual_spot_risk"],
            "is_wide_spot_risk": sl_res["is_wide_spot_risk"],
            "sl_premium": sl_res["sl_premium"],
            "calc_risk": sl_res["calc_risk"],
            "t0_5_premium": sl_res["t0_5_premium"],
            "t1_premium": sl_res["t1_premium"],
            "t2_premium": sl_res["t2_premium"],
            "t3_premium": sl_res["t3_premium"],
            "rr_str": sl_res["rr_str"],
            "net_rr_str": sl_res["net_rr_str"],
            "max_loss_rupees": sl_res["max_loss_rupees"],
            "t1_pct": sl_res["t1_pct"],
            "sl_pct": sl_res["sl_pct"],
            "is_limit_pullback": sl_res["is_limit_pullback"],
            "effective_entry_type": sl_res["effective_entry_type"],
            "effective_trigger_opt": sl_res["effective_trigger_opt"],
        }
    )

    headline, summary = build_directional_headline_and_summary(spec, st)
    liq_audit, bid_ask_spread_pct, liq_status, exec_badge, liq_veto = (
        audit_directional_option_liquidity_and_friction(
            best_contract=best,
            underlying=st.underlying,
            clean_sym=clean_sym,
            direction=spec.direction,
            lot_sz=st.lot_sz,
            opt_ltp=opt_ltp,
            t1_premium=sl_res["t1_premium"],
            sl_premium=sl_res["sl_premium"],
            is_test_runner=st.is_test_runner,
            logger=logger,
        )
    )
    if liq_veto is not None:
        return False

    st.mkt_status = mkt_status
    st.is_authentic = bool(opt_ltp and opt_ltp > 0.0)
    st.alert_env = "LIVE" if st.is_authentic else "TEST"
    st.extra.update(
        {
            "headline": headline,
            "summary": summary,
            "liq_audit": liq_audit,
            "bid_ask_spread_pct": bid_ask_spread_pct,
            "liquidity_status": liq_status,
            "execution_friction_badge": exec_badge,
        }
    )
    return True
