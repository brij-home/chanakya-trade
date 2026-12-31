"""
engine/pipeline/gates/vix_and_options.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging
import re

from config.constants import (
    IST,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_vix_and_options_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 vix_and_options validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    atype = ctx.atype
    clean_sym = ctx.clean_sym
    clean_ts = ctx.clean_ts
    direction = ctx.direction
    flags = ctx.flags
    is_bull = ctx.is_bull
    is_option_premium_levels = ctx.is_option_premium_levels
    ltp = ctx.ltp
    metrics = ctx.metrics
    metrics_d = ctx.metrics_d
    reward_pts = ctx.reward_pts
    risk_pts = ctx.risk_pts
    sl = ctx.sl
    t1 = ctx.t1
    trigger = ctx.trigger
    # 4. Dynamic VIX Regime Adaptation & Mathematical Risk:Reward Asymmetry
    vix_val = None
    try:
        from market.indices import get_vix

        vix_raw = get_vix()
        if hasattr(vix_raw, "ltp"):
            vix_val = float(vix_raw.ltp)
        elif isinstance(vix_raw, dict):
            vix_val = float(
                vix_raw.get("ltp") or vix_raw.get("value") or vix_raw.get("close") or 0.0
            )
        elif isinstance(vix_raw, (int, float)):
            vix_val = float(vix_raw)
        else:
            vix_val = None
    except Exception:
        vix_val = None

    drift_rr = scrutiny_facade()._active_drift_min_rr_override()
    active_min_rr = max(self.min_rr_ratio, drift_rr) if drift_rr > 0 else self.min_rr_ratio
    req_rr = active_min_rr
    if vix_val and vix_val > 0:
        if vix_val > 18.0:
            req_rr = max(active_min_rr, 1.8)
        elif vix_val < 11.5:
            req_rr = min(active_min_rr, 1.3)
    plan_vix_d = getattr(alert, "actionable_plan", None) or {}
    if not isinstance(plan_vix_d, dict):
        plan_vix_d = {}
    is_spread_vehicle_rr = bool(
        getattr(alert, "derivative_type", "") == "SPREAD"
        or getattr(ctx, "is_defined_risk_spread", False)
        or atype
        in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "CREDIT_SPREAD", "CREDIT_VERTICAL_SPREAD")
        or "SPREAD" in str(getattr(alert, "alert_type", ""))
        or direction in ("NEUTRAL", "IRON_CONDOR")
        or str(plan_vix_d.get("instrument_type", "")).upper() == "OPTION_SPREAD"
        or str(plan_vix_d.get("preferred_vehicle", "")).upper() == "SPREAD_ONLY"
    )
    if is_spread_vehicle_rr:
        _strat_u = str((metrics_d or {}).get("strategy") or "").upper()
        _spread_nc = float(
            (metrics_d or {}).get("net_cashflow_rupees")
            or ((metrics_d or {}).get("hedged_spread") or {}).get("net_cashflow")
            or 0.0
        )
        is_credit_like = bool(
            direction in ("NEUTRAL", "IRON_CONDOR")
            or atype
            in (
                "DEFINED_RISK_NEUTRAL",
                "IRON_CONDOR",
                "IRON_FLY",
                "CREDIT_SPREAD",
                "CREDIT_VERTICAL_SPREAD",
            )
            or _strat_u in ("BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "IRON_CONDOR", "IRON_FLY")
            or float((metrics_d or {}).get("net_credit", 0.0) or 0.0) > 0.0
            or _spread_nc < 0.0
        )
        req_rr = 0.25 if is_credit_like else min(req_rr, 1.0)

    # Extreme Tail Risk Gate: If VIX > canonical VIX_ELEVATED_MAX (24.0), naked option buying carries extreme IV crush hazard
    from config.quant_policy import VIX_ELEVATED_MAX

    if vix_val and vix_val > VIX_ELEVATED_MAX and is_option_premium_levels:
        act = str((getattr(alert, "actionable_plan", None) or {}).get("action", "")).upper()
        if "BUY" in act and "SPREAD" not in act:
            return (
                False,
                f"VIX Tail Risk Veto: India VIX {vix_val:.1f} > {VIX_ELEVATED_MAX:.1f} (Extreme IV crush risk on naked option buying). Mandate defined-risk spread structure.",
                flags,
            )

    rr_ratio = reward_pts / risk_pts if risk_pts > 0 else 0.0
    if rr_ratio < req_rr:
        # Multi-Target / Staged Scale-Out Evaluation:
        # In institutional execution plans (e.g. Gamma Blast, Breakout, SMC), T1 is often anchored
        # to the immediate structural barrier (e.g. Strike Wall, PDH/PDL, Local POC) where 50% profits
        # are banked and stop-loss is trailed to breakeven, while T2 / Moonshot captures the full extension.
        # If T1 offers at least 1:1.0 and T2 expansion provides adequate asymmetry, approve the trade plan.
        staged_approved = False
        t2_val = None
        plan = getattr(alert, "actionable_plan", {}) or {}
        if isinstance(plan, dict):
            # Scale Isolation Invariant: Only inspect option_plan for option-scale setups
            if is_option_premium_levels:
                opt_p = plan.get("option_plan")
                if isinstance(opt_p, dict) and opt_p.get("t2_premium"):
                    try:
                        t2_val = float(opt_p["t2_premium"])
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )
            if t2_val is None and "target_2" in plan:
                raw_t2 = plan["target_2"]
                if isinstance(raw_t2, (int, float)):
                    t2_val = float(raw_t2)
                elif isinstance(raw_t2, str):
                    clean_t2 = re.sub(r"[^\d.]", "", raw_t2)
                    if clean_t2:
                        try:
                            t2_val = float(clean_t2)
                        except ValueError as e_suppressed:
                            logger.debug(
                                f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                            )
            if t2_val is None:
                tp_dict = plan.get("trade_plan")
                if isinstance(tp_dict, dict) and tp_dict.get("target_2"):
                    try:
                        t2_val = float(tp_dict["target_2"])
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )

        if t2_val is None and is_option_premium_levels:
            metrics = getattr(alert, "metrics", {}) or {}
            if isinstance(metrics, dict) and metrics.get("t2_premium"):
                try:
                    t2_val = float(metrics["t2_premium"])
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

        # Defensive Scale Sanity Verification
        if t2_val is not None:
            if not is_option_premium_levels and ltp > 50:
                # Spot stock / index: target_2 cannot be an option premium (< 40% of spot or > 250% of spot)
                if t2_val < (ltp * 0.40) or t2_val > (ltp * 2.50):
                    t2_val = None
            elif is_option_premium_levels and ltp > 0:
                # Option contract: target cannot be negative, zero, or 15x entry
                if t2_val <= 0 or t2_val > (ltp * 15.0):
                    t2_val = None

        if t2_val is not None and risk_pts > 0 and rr_ratio >= 1.0:
            if is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY"):
                reward_pts_t2 = t2_val - ltp
            else:
                reward_pts_t2 = ltp - t2_val

            if reward_pts_t2 > 0:
                rr_t2 = reward_pts_t2 / risk_pts
                blended_rr = (0.5 * rr_ratio) + (0.5 * rr_t2)
                if rr_t2 >= max(req_rr, 1.5) or blended_rr >= req_rr:
                    staged_approved = True
                    flags["staged_rr_scaleout"] = True
                    flags["blended_rr"] = round(blended_rr, 2)
                    flags["t2_rr"] = round(rr_t2, 2)

        if not staged_approved:
            return (
                False,
                f"Unfavorable Risk:Reward ratio (1:{rr_ratio:.2f} < 1:{req_rr:.1f})",
                flags,
            )
    flags["rr_valid"] = True

    # 4b. Underlying Trade Plan Asymmetry Sanity Check
    plan = getattr(alert, "actionable_plan", {}) or {}
    tp_dict = plan.get("trade_plan") if isinstance(plan, dict) else None
    if isinstance(tp_dict, dict):
        if tp_dict.get("asymmetry_verdict") != "SMC_MOMENTUM_OVERRIDE" and (
            tp_dict.get("is_asymmetry_viable") is False
            or str(tp_dict.get("asymmetry_verdict", "")).upper() == "POOR_ASYMMETRY_REJECTED"
        ):
            flags["rr_valid"] = False
            return (
                False,
                f"Sanity Veto: Underlying trade plan rejected for poor asymmetry ({tp_dict.get('asymmetry_note') or 'Unfavorable structural R:R'})",
                flags,
            )

    # 4c-iv. Physical Settlement Expiry Week Warning for Single-Stock Options & Futures
    sym_raw = str(getattr(alert, "symbol", "") or "").upper()
    is_futures = "FUT" in sym_raw or str(getattr(alert, "instrument_type", "")).upper() == "FUTURE"
    if (
        is_option_premium_levels or is_futures
    ) and clean_sym not in scrutiny_facade().INDEX_MIN_SL_FLOORS:
        exp_str = getattr(alert, "expiry_date", None)
        metrics = getattr(alert, "metrics", {}) or {}
        if not exp_str and isinstance(metrics, dict):
            exp_str = metrics.get("expiry") or metrics.get("expiry_date")
        try:
            from engine.alert_expiry import is_monthly_physical_expiry_week

            if is_monthly_physical_expiry_week(exp_str, symbol=clean_sym):
                flags["physical_settlement_week"] = True
                is_rollover = isinstance(metrics, dict) and (
                    metrics.get("rollover_series") == "NEXT_MONTH"
                    or metrics.get("is_rollover_recommended") is True
                )
                if is_rollover:
                    flags["rollover_protected"] = True
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    # 4d. MCX High-Impact Scheduled Inventory Blackout Gate
    if clean_sym in ("CRUDEOIL", "CRUDEOILM", "NATURALGAS", "NATGASMINI"):
        alert_dt = None
        raw_ts = (
            getattr(alert, "created_at", None)
            or getattr(alert, "timestamp", None)
            or (
                alert.get("created_at") or alert.get("timestamp")
                if isinstance(alert, dict)
                else None
            )
        )
        if raw_ts and isinstance(raw_ts, str):
            try:
                clean_ts = raw_ts.replace(" IST", "").strip()
                try:
                    alert_dt = (
                        scrutiny_facade()
                        .datetime.strptime(clean_ts, "%Y-%m-%d %H:%M:%S")
                        .replace(tzinfo=IST)
                    )
                except ValueError:
                    alert_dt = (
                        scrutiny_facade()
                        .datetime.fromisoformat(clean_ts.replace("Z", "+00:00"))
                        .astimezone(IST)
                    )
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not alert_dt:
            alert_dt = scrutiny_facade().datetime.now(IST)

        from zoneinfo import ZoneInfo

        et_now = alert_dt.astimezone(ZoneInfo("America/New_York"))
        et_mins = et_now.hour * 60 + et_now.minute
        et_wday = et_now.weekday()
        # EIA releases at 10:30 AM US Eastern (20:00 IST during US DST, 21:00 IST during US winter standard time)
        in_eia_window = (10 * 60 + 25) <= et_mins <= (10 * 60 + 45)
        hh, mm = alert_dt.hour, alert_dt.minute

        # Wednesday EIA Weekly Petroleum Status Report (Crude)
        if clean_sym in ("CRUDEOIL", "CRUDEOILM") and et_wday == 2 and in_eia_window:
            return (
                False,
                f"EIA Crude Inventory Blackout: High-impact US weekly petroleum status report release active ({hh:02d}:{mm:02d} IST). Disallow fresh breakout entries.",
                flags,
            )

        # Thursday EIA Natural Gas Storage Report
        if clean_sym in ("NATURALGAS", "NATGASMINI") and et_wday == 3 and in_eia_window:
            return (
                False,
                f"EIA Natural Gas Storage Blackout: High-impact US gas storage report release active ({hh:02d}:{mm:02d} IST). Disallow fresh breakout entries.",
                flags,
            )

    # 4e. Global Macro Divergence Gate for MCX Bullion & Energy (Futures)
    if not is_option_premium_levels and clean_sym in (
        "GOLD",
        "GOLDM",
        "SILVER",
        "SILVERM",
        "CRUDEOIL",
        "CRUDEOILM",
        "NATURALGAS",
        "NATGASMINI",
    ):
        try:
            from market.macro import get_macro_snapshot

            macro_snap = get_macro_snapshot()
            if macro_snap:
                # Gold/Silver vs DXY
                if (
                    clean_sym in ("GOLD", "GOLDM", "SILVER", "SILVERM")
                    and macro_snap.dxy_change is not None
                ):
                    dxy_c = float(macro_snap.dxy_change)
                    if direction in ("BULLISH", "LONG", "BUY") and dxy_c >= 0.35:
                        return (
                            False,
                            f"Global Macro Divergence: US Dollar Index (DXY) surging +{dxy_c:.2f}% creates heavy headwind for bullion longs.",
                            flags,
                        )
                    elif direction in ("BEARISH", "SHORT", "SELL") and dxy_c <= -0.35:
                        return (
                            False,
                            f"Global Macro Divergence: US Dollar Index (DXY) dumping {dxy_c:.2f}% creates heavy short squeeze risk for bullion shorts.",
                            flags,
                        )
                # Crude Oil vs Brent
                elif clean_sym in ("CRUDEOIL", "CRUDEOILM") and macro_snap.crude_change is not None:
                    brent_c = float(macro_snap.crude_change)
                    if direction in ("BULLISH", "LONG", "BUY") and brent_c <= -1.5:
                        return (
                            False,
                            f"Global Macro Divergence: Global Brent crude selling off {brent_c:.2f}% disallows domestic MCX longs.",
                            flags,
                        )
                    elif direction in ("BEARISH", "SHORT", "SELL") and brent_c >= 1.5:
                        return (
                            False,
                            f"Global Macro Divergence: Global Brent crude surging +{brent_c:.2f}% disallows domestic MCX shorts.",
                            flags,
                        )
                # Natural Gas vs Henry Hub
                elif (
                    clean_sym in ("NATURALGAS", "NATGASMINI")
                    and getattr(macro_snap, "natural_gas_change", None) is not None
                ):
                    ng_c = float(macro_snap.natural_gas_change)
                    if direction in ("BULLISH", "LONG", "BUY") and ng_c <= -2.0:
                        return (
                            False,
                            f"Global Macro Divergence: Henry Hub Natural Gas dumping {ng_c:.2f}% disallows domestic MCX longs.",
                            flags,
                        )
                    elif direction in ("BEARISH", "SHORT", "SELL") and ng_c >= 2.0:
                        return (
                            False,
                            f"Global Macro Divergence: Henry Hub Natural Gas surging +{ng_c:.2f}% disallows domestic MCX shorts.",
                            flags,
                        )
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    # 4f. Obstacle Runway Gate (Eliminate Stuck Signals hitting immediate brick walls)
    # Verifies that Target 1 is not obstructed by an immediate heavy resistance / Max OI wall
    # closer than 1.25x risk distance.
    metrics = getattr(alert, "metrics", {}) or {}
    if isinstance(metrics, dict) and not is_option_premium_levels:
        call_wall = metrics.get("max_call_oi_strike") or metrics.get("call_oi_wall")
        put_wall = metrics.get("max_put_oi_strike") or metrics.get("put_oi_wall")
        pdh = metrics.get("pdh") or metrics.get("prior_high")
        pdl = metrics.get("pdl") or metrics.get("prior_low")

        is_bull = direction in ("BULLISH", "LONG", "BUY")
        if is_bull:
            obstacles = [float(o) for o in (call_wall, pdh) if o and float(o) > ltp]
            if obstacles:
                nearest_obs = min(obstacles)
                obs_dist = nearest_obs - ltp
                # If an obstacle lies within 1.25x of the risk distance, the trade will stall at the wall
                if obs_dist < (1.25 * risk_pts) and obs_dist < (0.75 * reward_pts):
                    flags["obstacle_runway_clear"] = False
                    flags["trap_immediate_resistance"] = True
                    logger.debug(
                        f"[AlertScrutiny] Obstacle Runway Trap: {clean_sym} Bullish setup obstructed by wall at ₹{nearest_obs:.1f} (only {obs_dist:.1f} pts away vs {risk_pts:.1f} pts risk)"
                    )
        else:
            obstacles = [float(o) for o in (put_wall, pdl) if o and float(o) < ltp]
            if obstacles:
                nearest_obs = max(obstacles)
                obs_dist = ltp - nearest_obs
                if obs_dist < (1.25 * risk_pts) and obs_dist < (0.75 * reward_pts):
                    flags["obstacle_runway_clear"] = False
                    flags["trap_immediate_support"] = True
                    logger.debug(
                        f"[AlertScrutiny] Obstacle Runway Trap: {clean_sym} Bearish setup obstructed by floor at ₹{nearest_obs:.1f} (only {obs_dist:.1f} pts away vs {risk_pts:.1f} pts risk)"
                    )

        # Reward-to-Obstacle (R:Obs >= 2.0R) Structural Headroom Gate:
        # Rejects setups where nearest major structural obstacle (Daily 200/50-EMA, Supply/Demand OB,
        # Options Call/Put OI Wall, PDH/PDL, or Value Area VAH/VAL) truncates available runway before Target 1 (+2.0R).
        overhead_candidates = [
            metrics.get("nearest_resistance"),
            metrics.get("overhead_resistance"),
            metrics.get("daily_200_ema"),
            metrics.get("daily_50_ema"),
            metrics.get("supply_order_block"),
            metrics.get("call_oi_wall"),
            metrics.get("highest_call_oi"),
            metrics.get("call_wall"),
            metrics.get("max_pain_strike"),
            metrics.get("pdh"),
            metrics.get("prior_day_high"),
            metrics.get("d_vah"),
            metrics.get("vah"),
            metrics.get("nearest_virgin_poc"),
            metrics.get("virgin_poc"),
            metrics.get("pd_poc"),
            metrics.get("camarilla_h4"),
            metrics.get("vwap"),
        ]
        underlying_candidates = [
            metrics.get("nearest_support"),
            metrics.get("underlying_support"),
            metrics.get("daily_200_ema_sup"),
            metrics.get("daily_50_ema_sup"),
            metrics.get("demand_order_block"),
            metrics.get("put_oi_wall"),
            metrics.get("highest_put_oi"),
            metrics.get("put_wall"),
            metrics.get("max_pain_strike"),
            metrics.get("pdl"),
            metrics.get("prior_day_low"),
            metrics.get("d_val"),
            metrics.get("val"),
            metrics.get("nearest_virgin_poc"),
            metrics.get("virgin_poc"),
            metrics.get("pd_poc"),
            metrics.get("camarilla_l4"),
            metrics.get("vwap"),
        ]

        valid_res = []
        for oc in overhead_candidates:
            if oc is not None:
                try:
                    f_oc = float(oc)
                    if f_oc > ltp:
                        valid_res.append(f_oc)
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

        valid_sup = []
        for uc in underlying_candidates:
            if uc is not None:
                try:
                    f_uc = float(uc)
                    if 0 < f_uc < ltp:
                        valid_sup.append(f_uc)
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )

        nearest_res = min(valid_res) if valid_res else None
        nearest_sup = max(valid_sup) if valid_sup else None

        is_intentional_breakout = (
            atype
            in (
                "BREAKOUT",
                "ORB_BREAKOUT",
                "ORB_BREAKDOWN",
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
            )
            or "BREAKOUT" in atype
            or "BREAKDOWN" in atype
        )
        target_rr = (reward_pts / risk_pts) if risk_pts > 0 else 2.0
        req_headroom = 2.00 if target_rr >= 2.0 else max(1.40, round(target_rr, 2))
        if is_bull and nearest_res is not None:
            res_f = float(nearest_res)
            if res_f > ltp and risk_pts > 0:
                obs_dist = res_f - ltp
                r_obs = obs_dist / risk_pts
                flags["nearest_obstacle"] = res_f
                flags["r_obs"] = round(r_obs, 2)
                if (
                    r_obs < req_headroom
                    and obs_dist < (0.90 * reward_pts)
                    and not (is_intentional_breakout and abs(ltp - res_f) / ltp < 0.005)
                ):
                    flags["obstacle_runway_clear"] = False
                    flags["trap_immediate_resistance"] = True
                    return (
                        False,
                        f"Truncated Obstacle Headroom Veto: Nearest major obstacle at ₹{res_f:,.1f} provides only {r_obs:.2f}R headroom (< {req_headroom:.2f}R required). Insufficient runway to achieve asymmetric Target 1.",
                        flags,
                    )
        elif not is_bull and nearest_sup is not None:
            sup_f = float(nearest_sup)
            if sup_f < ltp and risk_pts > 0:
                obs_dist = ltp - sup_f
                r_obs = obs_dist / risk_pts
                flags["nearest_obstacle"] = sup_f
                flags["r_obs"] = round(r_obs, 2)
                if (
                    r_obs < req_headroom
                    and obs_dist < (0.90 * reward_pts)
                    and not (is_intentional_breakout and abs(ltp - sup_f) / ltp < 0.005)
                ):
                    flags["obstacle_runway_clear"] = False
                    flags["trap_immediate_support"] = True
                    return (
                        False,
                        f"Truncated Obstacle Headroom Veto: Nearest major obstacle at ₹{sup_f:,.1f} provides only {r_obs:.2f}R headroom (< {req_headroom:.2f}R required). Insufficient runway to achieve asymmetric Target 1.",
                        flags,
                    )

        # Unified Net-After-TCO Obstruction Gate (Fyers Prime TCO + live spread deduction)
        active_barriers = valid_res if is_bull else valid_sup
        if active_barriers and risk_pts > 0 and not is_intentional_breakout:
            from engine.level_state_machine import evaluate_unified_obstruction_gate

            obs_gate = evaluate_unified_obstruction_gate(
                symbol=clean_sym,
                direction=direction,
                entry_price=ltp,
                stop_loss=sl,
                target_price=t1,
                explicit_barriers=active_barriers,
                spread_pts=float(metrics.get("spread") or 0.0),
                lot_size=int(getattr(alert, "lot_size", 0) or 65),
                segment="OPTIONS" if getattr(alert, "contract_symbol", None) else "EQUITY_INTRADAY",
                min_net_rr=1.8,
            )
            if obs_gate.get("net_rr_after_tco") is not None:
                flags["net_rr_after_tco"] = obs_gate["net_rr_after_tco"]
            if obs_gate.get("vetoed") and not (
                obs_gate.get("headroom_pts") is not None
                and float(obs_gate["headroom_pts"]) >= 0.90 * reward_pts
            ):
                flags["obstacle_runway_clear"] = False
                flags["veto_reason"] = obs_gate.get("veto_reason")
                return (
                    False,
                    str(obs_gate.get("veto_reason") or "Truncated Net-After-TCO Obstruction Veto"),
                    flags,
                )

        # 4g. Volume Profile Airspace Clearance (LVN vs HVN Congestion Check)
        # Identifies whether Target 1 enters clean Low Volume Node (LVN) airspace or risks stalling at Volume POC
        poc_val = metrics.get("poc") or metrics.get("point_of_control")
        if poc_val and ltp > 0:
            try:
                poc_f = float(poc_val)
                # If target is on POC within 0.3%, price risks getting trapped at equilibrium
                if abs(t1 - poc_f) / ltp < 0.003 and abs(ltp - poc_f) / ltp > 0.005:
                    flags["hvn_congestion_risk"] = True
                else:
                    flags["lvn_vacuum_clear"] = True
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        elif metrics.get("is_lvn_vacuum"):
            flags["lvn_vacuum_clear"] = True

    # 5. Strict "No Chase" Gate (Anti-FOMO Invariant 12)
    # Disqualify if price has already blown past explicit no_chase_boundary or trigger extension
    # Scale Isolation Invariant: Ensure boundary coordinate matches ltp coordinate space
    plan_d = getattr(alert, "actionable_plan", {}) or {}
    if not isinstance(plan_d, dict):
        plan_d = {}
    metrics_d = getattr(alert, "metrics", {}) or {}
    if not isinstance(metrics_d, dict):
        metrics_d = {}

    no_chase_bound = None
    if is_option_premium_levels:
        no_chase_bound = (
            getattr(alert, "no_chase_boundary", None)
            or plan_d.get("option_no_chase_boundary")
            or plan_d.get("no_chase_boundary")
            or metrics_d.get("option_no_chase_boundary")
            or metrics_d.get("no_chase_boundary")
        )
    else:
        no_chase_bound = (
            metrics_d.get("spot_no_chase_boundary")
            or plan_d.get("spot_no_chase_boundary")
            or getattr(alert, "spot_no_chase_boundary", None)
            or getattr(alert, "no_chase_boundary", None)
            or plan_d.get("no_chase_boundary")
            or metrics_d.get("no_chase_boundary")
            or metrics_d.get("no_chase_limit")
        )

    if isinstance(no_chase_bound, str):
        clean_bound = re.sub(r"[^\d.]", "", no_chase_bound)
        try:
            no_chase_bound = float(clean_bound) if clean_bound else None
        except ValueError:
            no_chase_bound = None
    elif not isinstance(no_chase_bound, (int, float)):
        no_chase_bound = None

    # Cross-Scale Contamination Guard:
    if no_chase_bound is not None and ltp > 0:
        if not is_option_premium_levels:
            # If evaluating underlying equity/spot, but boundary is tiny (< 30% of ltp),
            # an option premium boundary has leaked into spot space.
            if no_chase_bound < (ltp * 0.30):
                spot_fallback = metrics_d.get("spot_no_chase_boundary") or plan_d.get(
                    "spot_no_chase_boundary"
                )
                if isinstance(spot_fallback, str):
                    clean_fb = re.sub(r"[^\d.]", "", spot_fallback)
                    spot_fallback = float(clean_fb) if clean_fb else None
                if isinstance(spot_fallback, (int, float)) and float(spot_fallback) >= (ltp * 0.30):
                    no_chase_bound = float(spot_fallback)
                else:
                    no_chase_bound = None
        else:
            # If evaluating option premium space, but boundary is massive (> 3x ltp and > 500),
            # a spot boundary has leaked into option space.
            if no_chase_bound > (ltp * 3.0) and no_chase_bound > 500.0:
                opt_fallback = plan_d.get("option_no_chase_boundary") or metrics_d.get(
                    "option_no_chase_boundary"
                )
                if isinstance(opt_fallback, str):
                    clean_fb = re.sub(r"[^\d.]", "", opt_fallback)
                    opt_fallback = float(clean_fb) if clean_fb else None
                if isinstance(opt_fallback, (int, float)) and float(opt_fallback) <= (ltp * 3.0):
                    no_chase_bound = float(opt_fallback)
                else:
                    no_chase_bound = None

    if no_chase_bound is not None and no_chase_bound > 0:
        pullback_anchor = (
            plan_d.get("pullback_limit_entry")
            or metrics_d.get("pullback_limit_entry")
            or (round(float(trigger), 2) if trigger > 0 else round(float(no_chase_bound), 2))
        )
        if (
            is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY")
        ) and ltp > no_chase_bound:
            flags["no_chase"] = False
            flags["action_directive"] = "LIMIT_ON_PULLBACK"
            flags["pullback_limit_entry"] = pullback_anchor
            chase_pct = ((ltp / trigger) - 1.0) * 100.0 if trigger > 0 else 0.0
            return (
                False,
                f"No-Chase Violation (FOMO Trap Veto): Live price ₹{ltp:,.2f} has already exceeded No-Chase Boundary ₹{no_chase_bound:,.2f} "
                f"(+{chase_pct:.2f}% from trigger). Do not chase climax breakouts; wait for pullback limit (₹{pullback_anchor:,.2f}).",
                flags,
            )
        elif (
            direction in ("BEARISH", "SHORT", "SELL")
            and not is_option_premium_levels
            and ltp < no_chase_bound
        ):
            flags["no_chase"] = False
            flags["action_directive"] = "LIMIT_ON_PULLBACK"
            flags["pullback_limit_entry"] = pullback_anchor
            chase_pct = ((trigger / ltp) - 1.0) * 100.0 if ltp > 0 else 0.0
            return (
                False,
                f"No-Chase Violation (FOMO Trap Veto): Live price ₹{ltp:,.2f} has dropped below No-Chase Boundary ₹{no_chase_bound:,.2f} "
                f"(-{chase_pct:.2f}% from trigger). Do not chase extended selloffs; wait for pullback limit (₹{pullback_anchor:,.2f}).",
                flags,
            )
    elif trigger > 0 and ltp > 0:
        # Fallback when explicit no_chase_boundary was unpopulated: max 1.25% for equity, 2.5% for options
        max_pct = 0.025 if is_option_premium_levels else 0.0125
        pullback_anchor = round(float(trigger), 2)
        if (is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY")) and ltp > (
            trigger * (1.0 + max_pct)
        ):
            flags["no_chase"] = False
            flags["action_directive"] = "LIMIT_ON_PULLBACK"
            flags["pullback_limit_entry"] = pullback_anchor
            return (
                False,
                f"No-Chase Violation: Price already extended {((ltp / trigger) - 1) * 100:.2f}% above trigger (limit {max_pct * 100:.1f}%); wait for pullback near ₹{pullback_anchor:,.2f}",
                flags,
            )
        elif (
            direction in ("BEARISH", "SHORT", "SELL")
            and not is_option_premium_levels
            and ltp < (trigger * (1.0 - max_pct))
        ):
            flags["no_chase"] = False
            flags["action_directive"] = "LIMIT_ON_PULLBACK"
            flags["pullback_limit_entry"] = pullback_anchor
            return (
                False,
                f"No-Chase Violation: Price already extended {((trigger / ltp) - 1) * 100:.2f}% below trigger (limit {max_pct * 100:.1f}%); wait for pullback near ₹{pullback_anchor:,.2f}",
                flags,
            )

    flags["no_chase"] = True
    if "alert_dt" in locals():
        ctx.alert_dt = locals()["alert_dt"]
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "call_wall" in locals():
        ctx.call_wall = locals()["call_wall"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "clean_ts" in locals():
        ctx.clean_ts = locals()["clean_ts"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_bull" in locals():
        ctx.is_bull = locals()["is_bull"]
    if "is_futures" in locals():
        ctx.is_futures = locals()["is_futures"]
    if "is_option_premium_levels" in locals():
        ctx.is_option_premium_levels = locals()["is_option_premium_levels"]
    if "ltp" in locals():
        ctx.ltp = locals()["ltp"]
    if "metrics" in locals():
        ctx.metrics = locals()["metrics"]
    if "metrics_d" in locals():
        ctx.metrics_d = locals()["metrics_d"]
    if "pdh" in locals():
        ctx.pdh = locals()["pdh"]
    if "pdl" in locals():
        ctx.pdl = locals()["pdl"]
    if "plan" in locals():
        ctx.plan = locals()["plan"]
    if "put_wall" in locals():
        ctx.put_wall = locals()["put_wall"]
    if "raw_ts" in locals():
        ctx.raw_ts = locals()["raw_ts"]
    if "risk_pts" in locals():
        ctx.risk_pts = locals()["risk_pts"]
    if "sl" in locals():
        ctx.sl = locals()["sl"]
    if "t1" in locals():
        ctx.t1 = locals()["t1"]
    if "vix_val" in locals():
        ctx.vix_val = locals()["vix_val"]
    return True, "", flags
