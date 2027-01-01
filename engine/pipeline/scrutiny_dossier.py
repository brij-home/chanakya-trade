"""
engine/pipeline/scrutiny_dossier.py — Predatory pipeline dossier compiler & prompt builder.
"""

from __future__ import annotations

from datetime import datetime, time as dtime
import logging
import time
from typing import Any, Optional

from config.constants import IST

logger = logging.getLogger("engine.alert_scrutiny")


def compile_predatory_pipeline_dossier(alert: Any, flags: dict[str, Any]) -> dict[str, Any]:
    """
    Compiles the comprehensive 6-seat Predatory Execution Pipeline dossier:
      🦅 EAGLE: Macro trend + Sector Rotation filter (Vetoes longs if Nifty < -0.50% / -0.60%).
      🐅 TIGER: Stalking phase in tight base (VCP / Squeeze) & Kill Zone (±0.35% proximity).
      🧠 CHANAKYA: De-trapping: Vetoes >40% upper wick, opposing OI walls, 0DTE afternoon theta traps.
      🎯 SNIPER: Laser entry, strict R:R >= 1:2.5, no chasing > 0.5% above trigger, structural SL.
      🐆 CHEETAH: Target 1 (+1.5R to +2.0R) bank 50% profit & shift SL to Cost (+0.2%) -> 100% Risk-Free.
      🐘 ELEPHANT: Institutional footprints: Unmitigated OB, FVG, Volume POC clearance, RVOL >= 2.0x.
    """
    metrics = getattr(alert, "metrics", {}) or {}
    if not isinstance(metrics, dict):
        metrics = alert.get("metrics", {}) if isinstance(alert, dict) else {}
    if not isinstance(metrics, dict):
        metrics = {}

    ltp = float(
        getattr(alert, "ltp", 0.0)
        or (alert.get("ltp", 0.0) if isinstance(alert, dict) else 0.0)
        or 0.0
    )
    trigger = float(
        getattr(alert, "trigger_level", 0.0)
        or (alert.get("trigger_level", 0.0) if isinstance(alert, dict) else 0.0)
        or ltp
    )
    sl = float(
        getattr(alert, "stop_loss", 0.0)
        or (alert.get("stop_loss", 0.0) if isinstance(alert, dict) else 0.0)
        or 0.0
    )
    t1 = float(
        getattr(alert, "target_level", 0.0)
        or (alert.get("target_level", 0.0) if isinstance(alert, dict) else 0.0)
        or 0.0
    )

    # Never fabricate reward_pts=2.5 / risk_pts=1.0 when SL or T1 is absent
    risk_pts = abs(ltp - sl) if (ltp > 0 and sl > 0) else 0.0
    reward_pts = abs(t1 - ltp) if (ltp > 0 and t1 > 0) else 0.0

    # Coordinate Consistency: When an executable spread or option plan is attached,
    # compute Sniper R:R and Expected Value (EV) in that exact ticket's payoff space
    # so EV never mismatches the displayed vehicle R:R.
    act_p = getattr(alert, "actionable_plan", None) or (
        alert.get("actionable_plan") if isinstance(alert, dict) else None
    )
    hedge_p = (act_p.get("hedge_plan") if isinstance(act_p, dict) else None) or metrics.get(
        "hedge_plan"
    )
    inst_type = str((act_p.get("instrument_type") if isinstance(act_p, dict) else "") or "").upper()
    pref_veh = str(
        (
            (hedge_p.get("preferred_vehicle") if isinstance(hedge_p, dict) else None)
            or (act_p.get("preferred_vehicle") if isinstance(act_p, dict) else None)
            or getattr(alert, "preferred_vehicle", None)
            or ""
        )
    ).upper()
    is_spread_ticket = bool(
        isinstance(hedge_p, dict)
        and float(hedge_p.get("net_debit_per_share", 0.0) or 0.0) > 0.0
        and float(hedge_p.get("max_profit", 0.0) or 0.0) > 0.0
        and (
            inst_type == "OPTION_SPREAD"
            or pref_veh == "SPREAD_ONLY"
            or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
        )
    )
    opt_p = act_p.get("option_plan") if isinstance(act_p, dict) else None
    opt_e = float(
        getattr(alert, "option_premium", 0.0)
        or (opt_p.get("entry_premium", 0.0) if isinstance(opt_p, dict) else 0.0)
        or 0.0
    )
    opt_s = float(
        getattr(alert, "option_stop_loss", 0.0)
        or (opt_p.get("sl_premium", 0.0) if isinstance(opt_p, dict) else 0.0)
        or 0.0
    )
    opt_t = float(
        getattr(alert, "option_target_level", 0.0)
        or (opt_p.get("t1_premium", 0.0) if isinstance(opt_p, dict) else 0.0)
        or 0.0
    )
    if is_spread_ticket:
        sp_max_l = float(hedge_p.get("max_loss", 0.0) or 0.0)
        sp_max_p = float(hedge_p.get("max_profit", 0.0) or 0.0)
        if sp_max_l > 0 and sp_max_p > 0:
            risk_pts = sp_max_l
            reward_pts = sp_max_p
        else:
            sp_deb = float(hedge_p.get("net_debit_per_share", 0.0) or 0.0)
            sp_width = float(hedge_p.get("strike_width", 0.0) or 0.0)
            if sp_deb > 0 and sp_width > sp_deb:
                risk_pts = sp_deb
                reward_pts = sp_width - sp_deb
    elif opt_e > 0 and opt_s > 0 and opt_t > opt_e > opt_s:
        risk_pts = abs(opt_e - opt_s)
        reward_pts = abs(opt_t - opt_e)
    else:
        from engine.options_hedging import resolve_credit_spread_payoff

        _cs_d = resolve_credit_spread_payoff(alert)
        if _cs_d is not None:
            risk_pts = _cs_d["max_loss"]
            reward_pts = _cs_d["max_profit"]

    rr_val: Optional[float] = round(reward_pts / risk_pts, 2) if risk_pts > 0 else None

    # 1. 🦅 EAGLE (direction-symmetric macro alignment)
    nifty_c = flags.get("nifty_change_pct")
    if nifty_c is None:
        nifty_c = metrics.get("nifty_change_pct")
    if nifty_c is None:
        try:
            from engine.market_matrix import get_market_matrix

            _n_stats = get_market_matrix().get_quant_stats("NIFTY")
            _n_pct = _n_stats.get("day_chg_pct") if isinstance(_n_stats, dict) else None
            if _n_pct is not None:
                nifty_c = round(float(_n_pct), 2)
        except Exception as e_mm_n:
            logger.debug("[scrutiny_dossier] RAM NIFTY day_chg_pct skipped: %s", e_mm_n)
    raw_dir = str(
        getattr(alert, "direction", "")
        or (alert.get("direction", "") if isinstance(alert, dict) else "")
        or ""
    ).upper()
    is_bearish_dir = raw_dir in ("BEARISH", "SELL", "SHORT", "PUT", "PE")
    is_bullish_dir = raw_dir in ("BULLISH", "BUY", "LONG", "CALL", "CE") or (
        not is_bearish_dir and raw_dir not in ("NEUTRAL", "SIDEWAYS", "IRON_CONDOR", "IRON_FLY")
    )
    sec_phase = flags.get("sector_rrg_phase") or metrics.get("sector_rrg_phase") or "ALIGNED"
    is_eagle_aligned = True
    if nifty_c is not None and flags.get("decoupler_status") != "VERIFIED_DECOUPLER":
        nc_f = float(nifty_c)
        if is_bullish_dir and nc_f <= -0.50:
            is_eagle_aligned = False
        elif is_bearish_dir and nc_f >= 0.50:
            is_eagle_aligned = False

    # Macro Lead-Lag Cross-Asset Fast-Pulse Check
    lead_lag_shock = None
    try:
        from market.cross_asset_lead_lag import cross_asset_lead_lag_sentinel

        clean_und_sym = str(
            getattr(alert, "symbol", "")
            or (alert.get("symbol", "") if isinstance(alert, dict) else "")
        )
        trade_dir = str(
            getattr(alert, "direction", "BULLISH")
            or (alert.get("direction", "BULLISH") if isinstance(alert, dict) else "BULLISH")
        )
        lead_lag_shock = cross_asset_lead_lag_sentinel.evaluate_lead_lag_shock(
            symbol=clean_und_sym, direction=trade_dir
        )
        flags["lead_lag_shock"] = lead_lag_shock.to_dict()
        metrics["lead_lag_shock"] = lead_lag_shock.to_dict()
        if lead_lag_shock.veto_recommended:
            is_eagle_aligned = False
    except Exception as e_ll:
        logger.debug(f"[Eagle] Cross-asset lead-lag check non-fatal: {e_ll}")

    # 2. 🐅 TIGER
    prox_pct = round(abs(ltp - trigger) / trigger * 100.0, 2) if trigger > 0 else 0.0
    in_kill_zone = prox_pct <= 0.35
    tiger_status = "KILL_ZONE_LOCKED" if in_kill_zone else "STALKING_COIL"
    squeeze_phase = metrics.get("squeeze_state") or flags.get("squeeze_state") or "SQUEEZE_ON"

    # 3. 🧠 CHANAKYA (direction-symmetric wick rejection: upper wick for longs, lower wick for shorts)
    if is_bearish_dir:
        wick_ratio = float(
            metrics.get("lower_wick_ratio", 0.0) or metrics.get("lower_wick_pct", 0.0) or 0.0
        )
    else:
        wick_ratio = float(
            metrics.get("upper_wick_ratio", 0.0) or metrics.get("upper_wick_pct", 0.0) or 0.0
        )
    oi_clear = flags.get("obstacle_runway_clear", True) and not flags.get(
        "trap_immediate_resistance", False
    )
    theta_safe = not flags.get("trap_afternoon_0dte", False)
    chanakya_de_trapped = (wick_ratio < 0.40) and oi_clear and theta_safe

    # 4. 🎯 SNIPER & Mathematical Expected Value (EV >= +0.85R) — direction-symmetric chase %
    no_chase_ok = flags.get("no_chase", True)
    if trigger > 0:
        if is_bearish_dir and ltp <= trigger:
            chase_pct = round((1.0 - (ltp / trigger)) * 100.0, 2)
        elif not is_bearish_dir and ltp >= trigger:
            chase_pct = round(((ltp / trigger) - 1.0) * 100.0, 2)
        else:
            chase_pct = 0.0
    else:
        chase_pct = 0.0
    sniper_confirmed = (
        rr_val is not None and (rr_val >= 2.0 or flags.get("staged_rr_scaleout", False))
    ) and no_chase_ok

    # Mathematical Expected Value (EV) Gate — strictly calibrated only (no assumed win-rate floor)
    # EV = (P_win * Payoff_R) - ((1 - P_win) * 1.0) - Friction_drag
    alert_type = str(getattr(alert, "alert_type", "") or "")
    p_win: Optional[float] = None
    cb_summary: dict[str, Any] = {}
    try:
        from engine.detector_circuit_breaker import detector_circuit_breaker

        cb_m = detector_circuit_breaker.get_metrics(alert_type)
        cb_summary = cb_m.to_dict()
        if (
            getattr(cb_m, "calibration_status", "UNCALIBRATED") == "CALIBRATED"
            and cb_m.sample_count >= 5
            and cb_m.win_rate is not None
            and 0.0 <= float(cb_m.win_rate) <= 1.0
        ):
            p_win = float(cb_m.win_rate)
    except Exception as e_suppressed:
        logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    # Friction drag (bid-ask slippage + statutory STT/exchange transaction fees)
    is_fno = bool(
        getattr(alert, "contract_symbol", None)
        or getattr(alert, "option_type", None)
        or "OPTIONS" in alert_type
        or "GAMMA" in alert_type
    )
    friction_drag = 0.15 if is_fno else 0.08
    friction_source = "ESTIMATED_DEFAULT"
    try:
        _lot = int(getattr(alert, "lot_size", 0) or metrics.get("lot_size") or 0)
        if _lot <= 0 and is_fno:
            from market.instruments import get_fno_lot_size

            _sym_l = str(
                getattr(alert, "symbol", "")
                or (alert.get("symbol", "") if isinstance(alert, dict) else "")
                or ""
            ).upper()
            _exp_l = getattr(alert, "expiry_date", None) or metrics.get("expiry_date")
            if _sym_l:
                _lot = int(get_fno_lot_size(_sym_l, expiry_date=_exp_l) or 0)
        _ent = float(opt_e if (is_fno and opt_e > 0) else (trigger or ltp or 0.0))
        _risk = float(risk_pts or 0.0)
        if _ent > 0 and _risk > 0 and _lot > 0:
            from engine.charges import calculate_roundtrip_charges

            _, _, _total_chg = calculate_roundtrip_charges(
                entry_price=_ent,
                exit_price=_ent,
                quantity=_lot,
                segment="OPTIONS" if is_fno else "EQUITY_INTRADAY",
            )
            _total_inr = float(_total_chg or 0.0)
            if _total_inr > 0:
                friction_drag = round(_total_inr / (_risk * _lot), 3)
                friction_source = "ENGINE_CHARGES"
    except Exception as e_chg:
        logger.debug("[scrutiny_dossier] Charges friction fallback: %s", e_chg)

    ev_r: Optional[float] = (
        round((p_win * rr_val) - ((1.0 - p_win) * 1.0) - friction_drag, 2)
        if (p_win is not None and rr_val is not None)
        else None
    )

    # 5. 🐆 CHEETAH
    cheetah_mandate = (
        flags.get("cheetah_mandate") or metrics.get("cheetah_mandate") or "CHEETAH_POUNCE_MOMENTUM"
    )

    # 6. 🐘 ELEPHANT
    rvol_val = float(
        flags.get("rvol", 0.0)
        or metrics.get("rvol", 0.0)
        or metrics.get("rvol_val", 0.0)
        or getattr(alert, "rvol", 1.0)
        or 1.0
    )
    cvd_ratio = float(
        flags.get("cvd_ratio", 0.0)
        or metrics.get("cvd_ratio", 0.0)
        or metrics.get("cvd_divergence_ratio", 0.0)
        or 1.0
    )
    has_ob = bool(
        metrics.get("order_block")
        or metrics.get("bullish_ob")
        or metrics.get("bearish_ob")
        or "OB" in str(metrics.get("signals", []))
    )
    has_fvg = bool(
        metrics.get("fvg")
        or metrics.get("fair_value_gap")
        or "FVG" in str(metrics.get("signals", []))
    )
    poc_clear = flags.get("lvn_vacuum_clear", True) and not flags.get("hvn_congestion_risk", False)

    # Check VPOC Liquidity Vacuum Speedway
    speedway = flags.get("vpoc_speedway") or metrics.get("vpoc_speedway")
    if not speedway:
        try:
            from analysis.vpoc_speedway import check_alert_speedway

            speedway = check_alert_speedway(alert)
            if speedway:
                flags["vpoc_speedway"] = speedway
                metrics["vpoc_speedway"] = speedway
        except Exception as e_speedway:
            logger.debug(
                f"[compile_predatory_pipeline_dossier] Speedway check non-fatal: {e_speedway}"
            )

    if speedway:
        poc_clear = True

    is_elephant_footprint = (
        (rvol_val >= 1.8 and cvd_ratio >= 1.5)
        or (rvol_val >= 2.0)
        or has_ob
        or has_fvg
        or bool(speedway)
    )

    # Check Autonomous Intraday Regime Shift (CPR & ADR Exhaustion)
    regime_shift = flags.get("session_regime") or metrics.get("session_regime")
    if not regime_shift:
        try:
            from engine.session_regime_sentinel import check_alert_session_regime

            reg_obj = check_alert_session_regime(alert)
            if reg_obj:
                regime_shift = reg_obj.to_dict()
                flags["session_regime"] = regime_shift
                # SSOT contract: metrics["session_regime"] is strictly the string label;
                # full structured dict lives in metrics["session_regime_detail"].
                metrics["session_regime"] = reg_obj.regime
                metrics["session_regime_detail"] = regime_shift
                if not metrics.get("cpr_type") and getattr(reg_obj, "cpr", None) is not None:
                    metrics["cpr_type"] = reg_obj.cpr.cpr_type
        except Exception as e_reg:
            logger.debug(f"[Pipeline] Session regime check non-fatal: {e_reg}")

    # Check Institutional Event Volatility & Hedging Architecture
    event_hedge = flags.get("event_hedge_plan") or metrics.get("event_hedge_plan")
    if not event_hedge:
        try:
            from analysis.event_volatility import evaluate_event_volatility_strategy

            clean_und_sym = str(
                getattr(alert, "symbol", "")
                or (alert.get("symbol", "") if isinstance(alert, dict) else "")
            )
            trade_dir = str(
                getattr(alert, "direction", "BULLISH")
                or (alert.get("direction", "BULLISH") if isinstance(alert, dict) else "BULLISH")
            )
            ev_plan = evaluate_event_volatility_strategy(
                symbol=clean_und_sym,
                spot=ltp,
                direction=trade_dir,
            )
            if ev_plan:
                event_hedge = ev_plan.to_dict()
                flags["event_hedge_plan"] = event_hedge
                metrics["event_hedge_plan"] = event_hedge
        except Exception as e_ev:
            logger.debug(f"[Pipeline] Event volatility check non-fatal: {e_ev}")

    # 7. 🏛️ CROSS-DESK CALIBRATION & PREDATORY STRIKE CLOCK
    from market.rule_schedule import intraday_entry_cutoff

    _now_ist_dt = datetime.now(IST)
    now_time = _now_ist_dt.time()
    _clk_cutoff = intraday_entry_cutoff(_now_ist_dt.date(), is_derivative=bool(is_fno))
    if dtime(9, 20) <= now_time <= dtime(10, 45):
        strike_zone = "MORNING_EXPANSION_KILL_ZONE"
        is_kz = True
        timing_eff = 98
        clock_action = "Prime expansion window: Maximum institutional follow-through."
    elif dtime(11, 30) <= now_time <= dtime(12, 45):
        strike_zone = "LUNCHTIME_CHOP_ZONE"
        is_kz = False
        timing_eff = 65
        clock_action = "Midday turnover vacuum: High chop trap probability; selective sizing."
    elif dtime(12, 45) <= now_time <= dtime(13, 45):
        strike_zone = "EUROPEAN_OPEN_INFLECTION"
        is_kz = True
        timing_eff = 90
        clock_action = "European session open: Trap inversion & trend resumption inflection."
    elif dtime(13, 45) <= now_time <= _clk_cutoff:
        is_fno_derivative = is_fno or any(
            idx in str(getattr(alert, "symbol", "") or "").upper()
            for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCP", "SENSEX", "BANKEX")
        )
        if now_time >= dtime(14, 45) and not is_fno_derivative:
            strike_zone = "SESSION_RUNWAY_EXHAUSTION"
            is_kz = False
            timing_eff = 40
            clock_action = "Late afternoon session cutoff risk (<35m remaining). Intraday equities face square-off liquidation."
        else:
            strike_zone = "AFTERNOON_GAMMA_POWER_HOUR"
            is_kz = True
            timing_eff = 96
            clock_action = "Power Hour: Gamma blasts & institutional settlement drive."
    else:
        strike_zone = "OFF_PEAK_AUCTION"
        is_kz = False
        timing_eff = 75
        clock_action = "Standard execution: Strict trigger validation required."

    nifty_posture = "BALANCED"
    if nifty_c is not None:
        if float(nifty_c) <= -0.50:
            nifty_posture = "LIQUIDATION_DUMP"
        elif float(nifty_c) >= 0.50:
            nifty_posture = "MARKUP_RALLY"

    hbcm_valid = flags.get("heavyweight_confluence_valid", True)
    if not hbcm_valid:
        cd_status = "HBCM_CONTRADICTION_HOLD"
        cd_summary = (
            "Constituent heavyweights contradict setup direction; waiting for locomotive alignment."
        )
    elif not is_eagle_aligned:
        cd_status = "INDEX_HEADWIND_THROTTLED"
        cd_summary = f"Primary benchmark NIFTY ({nifty_c}%) in liquidation; equity long throttled unless decoupled."
    elif is_kz:
        cd_status = "OPTIMAL_KILL_ZONE_EXECUTION"
        cd_summary = f"Prime {strike_zone} active with verified cross-desk alignment ({timing_eff}% efficiency)."
    else:
        cd_status = "STANDARD_CROSS_DESK_CALIBRATED"
        cd_summary = "Cross-desk inter-market parameters calibrated and approved."

    dossier_status = (
        "APPROVED_PREDATORY_SANCTIONED"
        if (is_eagle_aligned and chanakya_de_trapped and sniper_confirmed)
        else "CAUTION_OR_VETOED"
    )
    return {
        "status": dossier_status,
        "expected_value_r": ev_r,
        "circuit_breaker": cb_summary,
        "session_regime": regime_shift,
        "eagle": {
            "seat": "🦅 EAGLE",
            "status": "ALIGNED" if is_eagle_aligned else "HEADWIND_VETO",
            "nifty_change_pct": nifty_c,
            "sector_rrg_phase": sec_phase,
            "macro_aligned": is_eagle_aligned,
            "lead_lag_shock": lead_lag_shock.to_dict() if lead_lag_shock else None,
        },
        "tiger": {
            "seat": "🐅 TIGER",
            "status": tiger_status,
            "proximity_pct": prox_pct,
            "in_kill_zone": in_kill_zone,
            "squeeze_phase": squeeze_phase,
        },
        "chanakya": {
            "seat": "🧠 CHANAKYA",
            "status": "DE_TRAPPED" if chanakya_de_trapped else "SCRUTINIZED",
            "upper_wick_ratio": wick_ratio,
            "obstacle_runway_clear": oi_clear,
            "theta_safe": theta_safe,
        },
        "sniper": {
            "seat": "🎯 SNIPER",
            "status": "LASER_ENTRY"
            if (sniper_confirmed and ev_r is not None and ev_r >= 0.85)
            else ("MODERATE_EV" if sniper_confirmed else "STANDARD"),
            "rr_ratio": rr_val,
            "chase_pct": chase_pct,
            "no_chase_passed": no_chase_ok,
            "expected_value_r": ev_r,
            "p_win_est": round(p_win, 2) if p_win is not None else None,
            "friction_drag_r": friction_drag,
            "friction_source": friction_source,
        },
        "cheetah": {
            "seat": "🐆 CHEETAH",
            "status": "FREE_ROLL_READY",
            "mandate": cheetah_mandate,
            "t1_action": "Bank 50% profit at T1 (+1.5R to +2.0R)",
            "sl_ratchet": "Shift SL to Cost (+0.2%) -> Trade becomes 100% Risk-Free",
        },
        "elephant": {
            "seat": "🐘 ELEPHANT",
            "status": "INSTITUTIONAL_FOOTPRINT" if is_elephant_footprint else "STANDARD",
            "rvol": rvol_val,
            "cvd_ratio": round(cvd_ratio, 2),
            "poc_clear": poc_clear,
            "has_order_block": has_ob,
            "has_fair_value_gap": has_fvg,
        },
        "cross_desk": {
            "seat": "🏛️ CROSS-DESK CALIBRATION",
            "status": cd_status,
            "summary": cd_summary,
            "nifty_posture": nifty_posture,
            "nifty_change_pct": nifty_c,
            "hbcm_aligned": hbcm_valid,
            "strike_clock_zone": strike_zone,
            "kill_zone_active": is_kz,
            "strike_clock_efficiency": timing_eff,
            "clock_action": clock_action,
        },
        "event_hedge": event_hedge,
    }


def build_scrutiny_prompt(auditor: Any, alert: Any) -> str:
    """Constructs a compact, high-signal institutional JSON audit prompt.

    For COMMODITY_MOMENTUM and CURRENCY_BREAKOUT alerts a macro-aware
    prompt is emitted that checks DXY alignment, MCX session traps,
    domestic basis risk and geopolitical headline noise — instead of
    the equity-derivative checks used for equity alerts.
    """
    ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
    sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
    t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
    direction = getattr(alert, "direction", "BULLISH")
    sym = getattr(alert, "symbol", "UNKNOWN")
    alert_type = getattr(alert, "alert_type", "SETUP")
    headline = getattr(alert, "headline", "")
    summary = getattr(alert, "summary", "")
    metrics = getattr(alert, "metrics", {}) or {}

    act_plan = getattr(alert, "actionable_plan", {}) or {}
    action = str(act_plan.get("action", "") if isinstance(act_plan, dict) else "").upper()
    opt_type = str(getattr(alert, "option_type", "") or "").upper()
    contract = str(getattr(alert, "contract_symbol", "") or "")
    trade_desc = action if action else ("BUY " + opt_type if opt_type else direction)

    # Scale Separation Invariant: Clamp option target in scrutiny prompt
    try:
        from engine.alert_expiry import is_alert_option_premium_level

        is_opt_prem = is_alert_option_premium_level(alert)
    except Exception:
        is_opt_prem = bool(opt_type or contract)

    if is_opt_prem and ltp > 0:
        u_spot = getattr(alert, "underlying_spot", None)
        if t1 > ltp * 4.0 or (u_spot and abs(t1 - float(u_spot)) / float(u_spot) < 0.35):
            t1 = round(ltp + 2.0 * max(0.5, abs(ltp - sl)), 1)

    # Coordinate Payoff Parity: when SPREAD_ONLY / OPTION_SPREAD is active, show the
    # executable spread's net debit, spread SL, 70% target, and spread R:R to Tier-2 LLM.
    hedge_p = (act_plan.get("hedge_plan") if isinstance(act_plan, dict) else None) or (
        metrics.get("hedge_plan") if isinstance(metrics, dict) else None
    )
    inst_type_u = str(
        (act_plan.get("instrument_type") if isinstance(act_plan, dict) else "") or ""
    ).upper()
    pref_veh_u = str(
        (
            (hedge_p.get("preferred_vehicle") if isinstance(hedge_p, dict) else None)
            or (act_plan.get("preferred_vehicle") if isinstance(act_plan, dict) else None)
            or getattr(alert, "preferred_vehicle", None)
            or ""
        )
    ).upper()
    is_spread_prompt = bool(
        isinstance(hedge_p, dict)
        and float(hedge_p.get("net_debit_per_share", 0.0) or 0.0) > 0.0
        and float(hedge_p.get("max_profit", 0.0) or 0.0) > 0.0
        and (inst_type_u == "OPTION_SPREAD" or pref_veh_u == "SPREAD_ONLY")
    )
    if is_spread_prompt:
        ltp = float(hedge_p.get("net_debit_per_share", ltp) or ltp)
        sl = float(hedge_p.get("spread_stop_loss", sl) or sl)
        t1 = float(hedge_p.get("booking_target_70", t1) or t1)
        sp_max_l = float(hedge_p.get("max_loss", 0.0) or 0.0)
        sp_max_p = float(hedge_p.get("max_profit", 0.0) or 0.0)
        risk_pts = sp_max_l if sp_max_l > 0 else max(0.01, abs(ltp - sl))
        reward_pts = sp_max_p if sp_max_p > 0 else abs(t1 - ltp)
    else:
        from engine.options_hedging import resolve_credit_spread_payoff

        _cs_p = resolve_credit_spread_payoff(alert)
        if _cs_p is not None:
            ltp = _cs_p["per_share_credit"]
            sl = _cs_p["per_share_sl"]
            t1 = _cs_p["per_share_t1"]
            risk_pts = _cs_p["max_loss"]
            reward_pts = _cs_p["max_profit"]
        else:
            risk_pts = abs(ltp - sl)
            reward_pts = abs(t1 - ltp)
    rr_str = f"1:{reward_pts / risk_pts:.2f}" if risk_pts > 0 else "N/A"

    # ── Macro-Aware Prompt for Commodity and Currency Alerts ──────────────
    is_commodity = alert_type == "COMMODITY_MOMENTUM"
    is_currency = alert_type == "CURRENCY_BREAKOUT"

    if is_commodity:
        chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
        vwap = float(getattr(alert, "vwap", 0.0) or metrics.get("vwap", ltp) or ltp)
        has_opt_chain = bool(metrics.get("has_options_chain", False))

        macro_ctx = "Live global macro metrics unavailable"
        try:
            from market.macro import get_macro_snapshot

            snap = get_macro_snapshot()
            if snap:
                dxy_s = f"DXY: {snap.dxy or 'N/A'} ({snap.dxy_change or 0.0:+.2f}%)"
                brent_s = f"Brent: ${snap.crude_oil or 'N/A'} ({snap.crude_change or 0.0:+.2f}%)"
                gold_s = f"COMEX Gold: ${snap.gold or 'N/A'} ({snap.gold_change or 0.0:+.2f}%)"
                us10y_s = f"US 10Y: {snap.us_10y or 'N/A'}%"
                usdinr_s = f"USD/INR: ₹{snap.usdinr or 'N/A'}"
                macro_ctx = f"{dxy_s} | {brent_s} | {gold_s} | {us10y_s} | {usdinr_s}"
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

        return f"""You are a senior commodity macro trader and CRO at an institutional MCX desk.
Perform strict pre-dispatch scrutiny of this LIVE MCX commodity momentum alert:

COMMODITY: {sym} | ACTION: {trade_desc} | DIRECTION: {direction}
CMP: ₹{ltp:,.2f} | VWAP: ₹{vwap:,.2f} | Session Change: {chg_pct:+.2f}%
STOP LOSS: ₹{sl:,.2f} | TARGET 1: ₹{t1:,.2f} | R:R: {rr_str}
GLOBAL MACRO: {macro_ctx}
OPTIONS CHAIN AVAILABLE: {has_opt_chain}
HEADLINE: {headline}
SUMMARY: {summary}

Perform 3 Institutional Commodity Scrutiny Tests:
1. MACRO ALIGNMENT: Is this move backed by genuine macro driver (DXY reversal, API crude build/draw, COMEX gold accumulation, LME copper demand) — or is it a late-session MCX rollover artifact or thin-market echo?
2. DEVIL'S ADVOCATE: Identify the #1 trap: (e.g., MCX session closing gap vs COMEX, pre-weekend position squaring, domestic INR basis distortion, stop-hunt sweep without fundamental follow-through).
3. VERDICT: "APPROVED" (real macro-backed move, Score >= 75), "CONDITIONAL" (Score 70-74, enter only on 5m candle confirmation), or "REJECTED" (session trap / basis distortion, Score < 70).

Respond STRICTLY in valid JSON:
STRICT OUTPUT CONSTRAINT: Keep the entire JSON response compact and strictly under 250 tokens / 150 words total. Do NOT output markdown formatting or conversational commentary outside the JSON object.
{{
  "verdict": "APPROVED" | "CONDITIONAL" | "REJECTED",
  "score": <integer 40-95>,
  "logic_confirmation": "<one crisp sentence: why this commodity move has genuine macro institutional backing>",
  "trap_risk_warning": "<one crisp sentence: #1 commodity-specific trap or session artifact to watch>",
  "actionable_guidance": "<one crisp sentence: exact MCX entry discipline and trailing stop rule>"
}}"""

    if is_currency:
        chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
        return f"""You are a senior FX macro strategist and CRO at an institutional currency derivatives desk.
Perform strict pre-dispatch scrutiny of this LIVE NSE CDS currency breakout alert:

PAIR: {sym} | ACTION: {trade_desc} | DIRECTION: {direction}
CMP: ₹{ltp:.4f} | Session Change: {chg_pct:+.3f}%
STOP LOSS: ₹{sl:.4f} | TARGET 1: ₹{t1:.4f} | R:R: {rr_str}
HEADLINE: {headline}
SUMMARY: {summary}

Perform 3 Institutional FX Scrutiny Tests:
1. MACRO ALIGNMENT: Is this INR move driven by genuine macro catalyst (RBI policy, global risk-off/on, crude oil import bill, FII equity flow reversal) — or is it a post-equity thin-market fixup or squaring artifact?
2. DEVIL'S ADVOCATE: Identify the #1 trap: (e.g., RBI intervention band proximity, expiry settlement squaring, US session liquidity vacuum creating false breakout, INR correlation with equity reversal).
3. VERDICT: "APPROVED" (genuine macro catalyst, Score >= 75), "CONDITIONAL" (Score 70-74), or "REJECTED" (thin-market artifact, Score < 70).

Respond STRICTLY in valid JSON:
STRICT OUTPUT CONSTRAINT: Keep the entire JSON response compact and strictly under 250 tokens / 150 words total. Do NOT output markdown formatting or conversational commentary outside the JSON object.
{{
  "verdict": "APPROVED" | "CONDITIONAL" | "REJECTED",
  "score": <integer 40-95>,
  "logic_confirmation": "<one crisp sentence: why this currency move reflects genuine macro institutional flow>",
  "trap_risk_warning": "<one crisp sentence: #1 FX-specific trap or post-equity artifact to watch>",
  "actionable_guidance": "<one crisp sentence: exact CDS entry discipline with spread and trailing stop rule>"
}}"""

    time_horizon = getattr(alert, "time_horizon", "INTRADAY")
    setup_style = getattr(alert, "setup_style", "CONTINUATION")

    # ── Unified Floor Council Deterministic Feature Extraction (0 Tokens) ──
    # 1. Macro & Regime Vector
    regime_ctx = "NORMAL"
    try:
        now_ts = time.time()
        if auditor._regime_cache and (now_ts - auditor._regime_cache[0]) < 15.0:
            regime_ctx = auditor._regime_cache[1]
        else:
            from analysis.regime_governor import classify_market_regime

            r_obj = classify_market_regime()
            regime_ctx = (
                f"{r_obj.regime} (India VIX {r_obj.vix:.1f}, Trend {r_obj.trend_score:.1f})"
            )
            auditor._regime_cache = (now_ts, regime_ctx)
    except Exception as e_suppressed:
        logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    # 2. SMC & Market Structure Vector
    smc_features = []
    if isinstance(metrics, dict):
        if metrics.get("pdh_sweep"):
            smc_features.append("PDH_LIQUIDITY_SWEEP")
        if metrics.get("pdl_sweep"):
            smc_features.append("PDL_LIQUIDITY_SWEEP")
        if metrics.get("day_high_sweep"):
            smc_features.append("DAY_HIGH_LIQUIDITY_SWEEP")
        if metrics.get("day_low_sweep"):
            smc_features.append("DAY_LOW_LIQUIDITY_SWEEP")
        if metrics.get("choch"):
            smc_features.append("CHOCH_REVERSAL")
        if metrics.get("mss"):
            smc_features.append("MSS_STRUCTURE_SHIFT")
        cpr_d = metrics.get("cpr_data") or metrics.get("cpr")
        u_spot_m = float(metrics.get("spot") or getattr(alert, "underlying_spot", 0.0) or 0.0)
        if (
            isinstance(cpr_d, dict)
            and u_spot_m > 0
            and (
                (cpr_d.get("top") and cpr_d.get("bottom")) or (cpr_d.get("bc") and cpr_d.get("tc"))
            )
        ):
            _raw_bc = float(cpr_d.get("bc") or 0.0)
            _raw_tc = float(cpr_d.get("tc") or 0.0)
            cpr_top_v = float(cpr_d.get("top") or max(_raw_bc, _raw_tc))
            cpr_btm_v = float(cpr_d.get("bottom") or min(_raw_bc, _raw_tc))
            cpr_pos = (
                "ABOVE_CPR"
                if u_spot_m > cpr_top_v
                else ("BELOW_CPR" if u_spot_m < cpr_btm_v else "INSIDE_CPR")
            )
            cpr_pct = (
                ((u_spot_m - cpr_btm_v) / cpr_btm_v * 100.0)
                if u_spot_m < cpr_btm_v
                else (((u_spot_m - cpr_top_v) / cpr_top_v * 100.0) if u_spot_m > cpr_top_v else 0.0)
            )
            smc_features.append(
                f"CPR_{metrics.get('cpr_type', 'NORMAL')}: {cpr_pos} ({cpr_pct:+.2f}%)"
            )
        if metrics.get("order_block"):
            smc_features.append(f"OB: {metrics['order_block']}")
        if metrics.get("fvg"):
            smc_features.append("FAIR_VALUE_GAP")
        if metrics.get("vpoc_speedway"):
            sp = metrics["vpoc_speedway"]
            smc_features.append(
                f"VPOC_SPEEDWAY (Target ₹{sp.get('target_vpoc')} {sp.get('vacuum_spread_pct')}%)"
            )
    smc_summary = (
        ", ".join(smc_features) if smc_features else "Standard Price Action / VWAP Expansion"
    )

    # 3. Derivatives & Volatility Architecture Vector
    is_opt = bool(opt_type or contract or "OPTION" in alert_type or "GAMMA" in alert_type)
    if is_opt:
        mandate = (
            "DEFINED_RISK_SPREAD_MANDATED"
            if (
                "SPREAD" in str(act_plan.get("preferred_vehicle", "")).upper()
                or "CHOP" in regime_ctx
            )
            else "NAKED_OPTION_PERMITTED"
        )
        ivp = metrics.get("iv_percentile") or metrics.get("iv") or "N/A"
        delta = metrics.get("delta") or "N/A"
        gex_cw = metrics.get("gex_call_wall")
        gex_pw = metrics.get("gex_put_wall")
        gex_note = (
            f" | GEX Walls: Put ₹{float(gex_pw):,.0f} / Call ₹{float(gex_cw):,.0f} ({metrics.get('gamma_regime', '')})"
            if (gex_cw and gex_pw)
            else ""
        )
        deriv_summary = f"Structure: {mandate} | Delta: {delta} | IV: {ivp}{gex_note}"
    else:
        deriv_summary = "Cash Equity / Futures Order Flow"

    # 4. Floor Risk & Asymmetry Vector (grounded spot/VWAP/RVOL/veto facts to prevent hallucinations)
    risk_summary = f"Payoff R:R {rr_str} | Invalidation Distance: ₹{risk_pts:,.2f} ({((risk_pts / ltp) * 100.0) if ltp > 0 else 0.0:.2f}%)"
    fact_items: list[str] = []
    if isinstance(metrics, dict):
        _u_spot = float(metrics.get("spot") or getattr(alert, "underlying_spot", 0.0) or 0.0)
        _u_vwap = float(metrics.get("vwap") or 0.0)
        if _u_spot > 0 and _u_vwap > 0:
            _sv_pts = _u_spot - _u_vwap
            _sv_side = "ABOVE" if _sv_pts >= 0 else "BELOW"
            fact_items.append(
                f"Spot ₹{_u_spot:,.1f} is {_sv_pts:+.1f} pts {_sv_side} VWAP ₹{_u_vwap:,.1f}"
            )
        _rv_raw = metrics.get("rvol")
        if _rv_raw is not None:
            try:
                _rv_f = float(_rv_raw)
                fact_items.append(
                    f"RVOL {_rv_f:.2f}x (UNAVAILABLE/EARLY_SESSION — not confirmed absorption)"
                    if _rv_f < 0.15
                    else f"RVOL {_rv_f:.2f}x"
                )
            except (TypeError, ValueError) as exc_rvol:
                logger.debug("[ScrutinyDossier] Invalid rvol metric %r: %s", _rv_raw, exc_rvol)
        if metrics.get("htf_bias"):
            fact_items.append(f"HTF Bias: {metrics['htf_bias']}")
        if metrics.get("invalidation_spot"):
            fact_items.append(
                f"Spot Invalidation Anchor: ₹{float(metrics['invalidation_spot']):,.1f}"
            )
        if metrics.get("obi") is not None:
            fact_items.append(f"OBI: {float(metrics['obi']):+.2f}")
        if metrics.get("er_12") is not None:
            fact_items.append(f"Efficiency ER12: {float(metrics['er_12']):.2f}")
        if metrics.get("conformal_abstain"):
            fact_items.append("CONFORMAL_ABSTAIN=TRUE")
        _ta = metrics.get("trap_audit")
        if isinstance(_ta, dict) and _ta.get("is_trap"):
            fact_items.append(
                f"TRAP_AUDIT={_ta.get('recommended_action')} ({_ta.get('trap_type')})"
            )
        _er = metrics.get("exhaustion_radar")
        if isinstance(_er, dict) and _er.get("is_exhausted"):
            fact_items.append(
                f"EXHAUSTION={_er.get('recommended_action')} ({_er.get('trap_type')})"
            )
        _hs = act_plan.get("hedged_spread") or metrics.get("hedged_spread")
        if isinstance(_hs, dict) and _hs.get("risk_reward_ratio") is not None:
            fact_items.append(f"SPREAD_RR={float(_hs['risk_reward_ratio']):.2f}:1")
    grounding_facts = " | ".join(fact_items) if fact_items else "No extra intraday facts attached"

    # ── Unified Floor Council Scrutiny Prompt ─────────────────────────────
    return f"""You are the Unified Floor Council (Chief Risk Officer, SMC Liquidity Hunter, and Derivatives Architect) at an institutional quant trading desk.
Perform a strict pre-dispatch scrutiny of this real-time Indian market trade setup. Use ONLY the verified facts below; NEVER contradict Spot-vs-VWAP position, CPR position, RVOL availability, or active HARD_VETO/CONFORMAL_ABSTAIN flags:

SYMBOL: {sym} | CONTRACT: {contract or sym} | ACTION: {trade_desc} | DIRECTION: {direction} | TYPE: {alert_type}
HORIZON: {time_horizon} | SETUP STYLE: {setup_style}
LTP / PREMIUM: ₹{ltp:,.2f} | STOP LOSS: ₹{sl:,.2f} | TARGET 1: ₹{t1:,.2f} | R:R: {rr_str}
HEADLINE: {headline}
SUMMARY: {summary}

PRE-COMPUTED FLOOR DOSSIER:
• REGIME CONTEXT: {regime_ctx}
• SMC LIQUIDITY & STRUCTURE: {smc_summary}
• DERIVATIVES ARCHITECTURE: {deriv_summary}
• RISK ASYMMETRY: {risk_summary}
• VERIFIED FACTS (IMMUTABLE): {grounding_facts}

Perform 3 Institutional Council Tests:
1. ORDER FLOW & TRAP CHECK: Does this setup represent genuine institutional expansion, or a retail trap into supply/demand?
2. DEVIL'S ADVOCATE & VEHICLE: Identify the #1 failure mode (e.g. overhead supply, midday theta bleed). Specify whether execution should be naked or defined-risk spread.
3. VERDICT: "APPROVED" (Score >= 75), "CONDITIONAL" (Score 70-74), or "REJECTED" (Score < 70).

Respond STRICTLY in valid JSON matching this schema.
STRICT OUTPUT CONSTRAINT: Keep the entire JSON response compact and strictly under 250 tokens / 150 words total. Do NOT output markdown formatting, preamble, or conversational commentary outside the JSON object.
{{
  "verdict": "APPROVED" | "CONDITIONAL" | "REJECTED",
  "score": <integer 40-95>,
  "logic_confirmation": "<one crisp institutional sentence explaining why the setup has statistical and order-flow edge>",
  "trap_risk_warning": "<one crisp sentence highlighting the #1 Devil's Advocate trap or failure mode to watch>",
  "actionable_guidance": "<one crisp sentence on precise execution vehicle, scale 50% at T1, and trailing stop discipline>"
}}"""
