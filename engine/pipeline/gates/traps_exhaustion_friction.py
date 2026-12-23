"""
engine/pipeline/gates/traps_exhaustion_friction.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging
from typing import Any

from config.constants import (
    SWING_ALERT_TYPES,
    SWING_HORIZONS,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_traps_exhaustion_friction_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 traps_exhaustion_friction validation gates."""
    alert = ctx.alert
    _msg = ctx._msg
    _ok = ctx._ok
    alert_time = ctx.alert_time
    atype = ctx.atype
    clean_sym = ctx.clean_sym
    direction = ctx.direction
    dl = ctx.dl
    entry_anchor = ctx.entry_anchor
    flags = ctx.flags
    is_bull = ctx.is_bull
    is_futures = ctx.is_futures
    is_hedged_spread = ctx.is_hedged_spread
    is_option_premium_levels = ctx.is_option_premium_levels
    ltp = ctx.ltp
    metrics = ctx.metrics
    metrics_d = ctx.metrics_d
    opt_risk = ctx.opt_risk
    plan = ctx.plan
    rvol_val = ctx.rvol_val
    sl = ctx.sl
    t1 = ctx.t1
    time_horizon = ctx.time_horizon
    underlying_idx = ctx.underlying_idx
    # 16. Directional Momentum & Velocity Sanctity Gate (ROC & Premium Velocity)
    # When underlying ROC velocity is actively accelerating against trade direction, or option premium
    # is in rapid liquidation bleed, reject early at Tier-1 math/momentum boundary.
    metrics_v = getattr(alert, "metrics", {}) or {}
    if not isinstance(metrics_v, dict) and isinstance(alert, dict):
        metrics_v = alert.get("metrics", {}) or {}
    roc_dict = (
        metrics_v.get("roc_momentum")
        or (
            metrics_v.get("signal_tags", {}).get("roc_momentum")
            if isinstance(metrics_v.get("signal_tags"), dict)
            else None
        )
        if isinstance(metrics_v, dict)
        else None
    )
    prem_vel = (
        metrics_v.get("premium_velocity")
        or (
            metrics_v.get("signal_tags", {}).get("premium_velocity")
            if isinstance(metrics_v.get("signal_tags"), dict)
            else None
        )
        if isinstance(metrics_v, dict)
        else None
    )
    dir_str = str(direction or "").upper()
    opt_side_str = str(
        getattr(alert, "option_type", "")
        or (alert.get("option_type", "") if isinstance(alert, dict) else "")
    ).upper()
    _is_bull_roc = dir_str in ("BULLISH", "BUY", "LONG") or opt_side_str == "CE"
    _is_bear_roc = dir_str in ("BEARISH", "SELL", "SHORT") or opt_side_str == "PE"
    if _is_bull_roc and not _is_bear_roc:
        if (
            roc_dict
            and roc_dict.get("is_accelerating_down")
            and float(roc_dict.get("roc_3bar", 0.0) or 0.0) <= -0.10
        ):
            flags["velocity_sustainable"] = False
            return (
                False,
                f"Downside ROC acceleration veto ({roc_dict.get('summary', 'negative ROC')})",
                flags,
            )
        if prem_vel is not None and float(prem_vel) <= -10.0:
            flags["velocity_sustainable"] = False
            return (
                False,
                f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                flags,
            )
    elif _is_bear_roc and not _is_bull_roc:
        if (
            roc_dict
            and roc_dict.get("is_accelerating_up")
            and float(roc_dict.get("roc_3bar", 0.0) or 0.0) >= 0.10
        ):
            flags["velocity_sustainable"] = False
            return (
                False,
                f"Upside ROC acceleration veto ({roc_dict.get('summary', 'positive ROC')})",
                flags,
            )
        if prem_vel is not None and float(prem_vel) <= -10.0:
            flags["velocity_sustainable"] = False
            return (
                False,
                f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                flags,
            )

    def _safe_level_float(raw_v: Any) -> float:
        if raw_v is None:
            return 0.0
        if isinstance(raw_v, (int, float)):
            return float(raw_v)
        s = str(raw_v).strip()
        if not s:
            return 0.0
        s_clean = s.split()[0].replace("₹", "").replace(",", "")
        try:
            return float(s_clean)
        except (TypeError, ValueError):
            return 0.0

    # Resolve underlying spot coordinates once so both Trap Invalidator and Exhaustion Radar
    # compare spot-to-spot against daily_levels instead of mixing option premiums with spot levels.
    eval_entry = entry_anchor
    eval_sl = sl
    eval_t1 = t1
    eval_ltp = ltp
    if is_option_premium_levels:
        spot_px = _safe_level_float(
            (metrics.get("underlying_spot") if isinstance(metrics, dict) else None)
            or (metrics.get("spot") if isinstance(metrics, dict) else None)
            or getattr(alert, "underlying_spot", None)
            or getattr(alert, "spot_price", None)
        )
        if spot_px > 0:
            eval_entry = spot_px
            eval_ltp = spot_px
            plan = getattr(alert, "actionable_plan", {}) or {}
            explicit_spot_sl = _safe_level_float(
                plan.get("spot_invalidation_anchor")
                or plan.get("underlying_sl")
                or (metrics.get("underlying_sl") if isinstance(metrics, dict) else None)
            )
            if explicit_spot_sl > 0:
                eval_sl = explicit_spot_sl
            else:
                opt_risk = max(0.5, abs(entry_anchor - sl))
                est_spot_risk = opt_risk / 0.50
                eval_sl = (
                    spot_px - est_spot_risk
                    if direction in ("BULLISH", "LONG", "BUY")
                    else spot_px + est_spot_risk
                )

            explicit_spot_t1 = _safe_level_float(
                plan.get("spot_target_1")
                or plan.get("underlying_target")
                or (metrics.get("underlying_target") if isinstance(metrics, dict) else None)
                or plan.get("target_1")
            )
            is_bull = direction in ("BULLISH", "LONG", "BUY")
            if (is_bull and explicit_spot_t1 > spot_px) or (
                not is_bull and 0 < explicit_spot_t1 < spot_px
            ):
                eval_t1 = explicit_spot_t1
            else:
                opt_reward = max(1.0, abs(t1 - entry_anchor))
                est_spot_reward = opt_reward / 0.50
                eval_t1 = spot_px + est_spot_reward if is_bull else spot_px - est_spot_reward

    trap_df_bars = None
    try:
        from engine.market_matrix import get_market_matrix

        mm_df = get_market_matrix().get_candles_df(clean_sym, timeframe="5m", limit=30)
        if mm_df is not None and len(mm_df) >= 10:
            trap_df_bars = mm_df
    except Exception as e_mm_trap:
        logger.debug(f"[AlertScrutiny] Trap MarketMatrix bars lookup skipped: {e_mm_trap}")

    trap_chain = metrics.get("option_chain") if isinstance(metrics, dict) else None

    # ── 15. Institutional Adversarial Trap Invalidator Gate ─────────
    _skip_dir_trap = bool(
        direction in ("NEUTRAL", "IRON_CONDOR")
        or getattr(alert, "derivative_type", "") == "SPREAD"
        or atype
        in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "CREDIT_SPREAD", "CREDIT_VERTICAL_SPREAD")
    )
    if _skip_dir_trap:
        flags["trap_invalidation_clean"] = True
    else:
        try:
            from engine.trap_invalidator import audit_trade_for_traps
            from engine.daily_levels import daily_levels_store

            # Resolve session date if explicit on alert, otherwise None (defaults to today's date)
            alert_s_date = None
            if hasattr(alert, "created_at") and alert.created_at:
                try:
                    alert_s_date = str(alert.created_at)[:10]
                except Exception as e_d1:
                    logger.debug(f"[AlertScrutiny] created_at session parse error: {e_d1}")
            elif hasattr(alert, "expiry_date") and alert.expiry_date:
                try:
                    alert_s_date = str(alert.expiry_date)[:10]
                except Exception as e_d2:
                    logger.debug(f"[AlertScrutiny] expiry_date session parse error: {e_d2}")
            dl = daily_levels_store.get_levels(
                clean_sym, session_date=alert_s_date, compute_if_missing=False
            )
            trap_audit = audit_trade_for_traps(
                symbol=clean_sym,
                direction=direction,
                entry_price=eval_entry,
                stop_loss=eval_sl,
                target_1=eval_t1,
                df_bars=trap_df_bars,
                daily_levels=dl,
                chain=trap_chain,
                is_0dte=bool(metrics.get("is_0dte", False)),
            )
            if trap_audit.is_trap and trap_audit.severity == "CRITICAL_INVALIDATION":
                # If collision is structural but setup is an explosive momentum/squeeze breakout
                # (RVOL >= 1.8x or active OI unwind punch-through right at the barrier),
                # institutional flow punches through the barrier rather than bouncing off it.
                rvol_val = (
                    float(metrics.get("rvol", 0.0) or 0.0) if isinstance(metrics, dict) else 0.0
                )
                sig_tags = (
                    set(metrics.get("signals", []) or []) if isinstance(metrics, dict) else set()
                )
                has_squeeze_unwind = bool(
                    sig_tags & {"SHORT_SQUEEZE_UNWIND", "LONG_UNWINDING_FLUSH"}
                )
                has_thrust_tag = bool(
                    (
                        sig_tags
                        & {
                            "DAY_HIGH_BREAKOUT",
                            "DAY_LOW_BREAKDOWN",
                            "CAMARILLA_H4_BREAKOUT",
                            "CAMARILLA_L4_BREAKDOWN",
                            "INSTITUTIONAL_EXPANSION_THRUST",
                            "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                        }
                    )
                    and rvol_val >= 1.8
                )
                is_spark_or_breakout = (
                    "SPARK" in atype
                    or "BREAKOUT" in atype
                    or "BREAKDOWN" in atype
                    or "ORB" in atype
                    or has_squeeze_unwind
                    or has_thrust_tag
                )
                has_wick_veto = bool(
                    set(getattr(trap_audit, "flags", []) or [])
                    & {"LONG_EXHAUSTION_REJECTION_WICK", "SHORT_EXHAUSTION_REJECTION_WICK"}
                )
                if (
                    trap_audit.trap_type == "RESISTANCE_COLLISION"
                    and not has_wick_veto
                    and ((is_spark_or_breakout and rvol_val >= 1.8) or has_squeeze_unwind)
                ):
                    flags["adversarial_trap_warning"] = True
                    if isinstance(metrics, dict):
                        metrics["trap_audit"] = trap_audit.to_dict()
                else:
                    if isinstance(metrics, dict):
                        metrics["trap_audit"] = trap_audit.to_dict()
                    flags["trap_invalidation_clean"] = False
                    return (
                        False,
                        f"Adversarial Trap Invalidator Veto: {trap_audit.falsification_evidence}",
                        flags,
                    )
            elif trap_audit.is_trap:
                flags["adversarial_trap_warning"] = True
                if isinstance(metrics, dict):
                    metrics["trap_audit"] = trap_audit.to_dict()
                if (
                    trap_audit.recommended_action == "DEMOTE_TO_LIMIT_RETEST"
                    and not isinstance(alert, dict)
                    and str(getattr(alert, "stage", "") or "").upper() == "IGNITED"
                    and str(getattr(alert, "entry_type", "") or "").upper() != "LIMIT_ON_PULLBACK"
                    and "SPREAD" not in str(getattr(alert, "instrument_type", "") or "").upper()
                    and direction in ("BULLISH", "BEARISH")
                    and eval_entry > 0
                    and eval_sl > 0
                ):
                    _plan_obj = getattr(alert, "actionable_plan", None)
                    _is_opt = bool(getattr(alert, "option_type", None) in ("CE", "PE"))
                    _payoff_up = _is_opt or direction == "BULLISH"
                    _cand_pb = 0.0
                    if isinstance(_plan_obj, dict) and _plan_obj.get("fractal_limit_opt_entry"):
                        try:
                            _cand_pb = float(_plan_obj["fractal_limit_opt_entry"])
                        except (TypeError, ValueError):
                            _cand_pb = 0.0
                    if _cand_pb <= 0:
                        _base_px = entry_anchor if _is_opt else eval_entry
                        _base_sl_chk = sl if _is_opt else eval_sl
                        _base_t1_chk = t1 if _is_opt else eval_t1
                        _cand_pb = round(
                            (_base_px * (0.94 if _is_opt else 0.996))
                            if _payoff_up
                            else (_base_px * 1.004),
                            2 if not _is_opt else 1,
                        )
                    else:
                        _base_sl_chk = sl if _is_opt else eval_sl
                        _base_t1_chk = t1 if _is_opt else eval_t1
                    _safe_room = (
                        (
                            _cand_pb > _base_sl_chk * 1.03
                            and (_base_t1_chk <= 0 or _base_t1_chk > _cand_pb)
                        )
                        if _payoff_up
                        else (
                            _cand_pb < _base_sl_chk * 0.97
                            and (_base_t1_chk <= 0 or _base_t1_chk < _cand_pb)
                        )
                    )
                    if _cand_pb > 0 and _safe_room:
                        alert.stage = "PRIMED"
                        alert.entry_type = "LIMIT_ON_PULLBACK"
                        alert.trigger_level = _cand_pb
                        if int(getattr(alert, "ttl_seconds", 0) or 0) <= 0:
                            alert.ttl_seconds = 900
                        flags["trap_demoted_to_limit_retest"] = True
                        if isinstance(metrics, dict):
                            metrics["trap_demoted_to_limit_retest"] = True
                        if isinstance(_plan_obj, dict):
                            _plan_obj["confirmation_rule"] = "LIMIT_ON_PULLBACK_OTE"
                            if _is_opt:
                                _plan_obj["broker_order_type"] = "BUY LIMIT"
                            _plan_obj["execution_trigger"] = f"LIMIT_ON_PULLBACK_₹{_cand_pb:,.1f}"
                        _trail = getattr(alert, "audit_trail", None)
                        if isinstance(_trail, list):
                            _trail.append(
                                {
                                    "event_type": "TRAP_DEMOTE_LIMIT_RETEST",
                                    "message": f"Auto-demoted to PRIMED LIMIT_ON_PULLBACK @ ₹{_cand_pb:,.1f} ({trap_audit.trap_type})",
                                }
                            )
        except Exception as e_trap:
            logger.warning(f"[AlertScrutiny] Adversarial trap audit failed closed: {e_trap}")
            flags["trap_invalidation_clean"] = False
            return (
                False,
                f"Adversarial Trap Invalidator unavailable: {e_trap}",
                flags,
            )

    # ── 15b. Institutional Exhaustion & Anti-Chase Radar Gate ─────────
    try:
        from analysis.exhaustion_radar import evaluate_exhaustion

        eval_sym = underlying_idx if underlying_idx else clean_sym

        is_pullback_setup = bool(
            "PULLBACK" in atype or "RETEST" in atype or "DIP" in atype or "SMC_OB" in atype
        )
        vpin_val = (
            float(metrics.get("vpin", 0.0) or 0.0)
            if isinstance(metrics, dict) and metrics.get("vpin")
            else None
        )
        vwap_val = (
            float(metrics.get("vwap", 0.0) or 0.0)
            if isinstance(metrics, dict) and metrics.get("vwap")
            else None
        )

        is_neutral_strat = direction == "NEUTRAL" or atype in (
            "DEFINED_RISK_NEUTRAL",
            "IRON_CONDOR",
            "CREDIT_SPREAD",
            "SHORT_STRADDLE",
            "SHORT_STRANGLE",
        )
        if not is_neutral_strat:
            exhaustion_verdict = evaluate_exhaustion(
                symbol=eval_sym,
                direction=direction,
                ltp=eval_ltp,
                entry_price=eval_entry,
                stop_loss=eval_sl,
                target_1=eval_t1,
                daily_levels=dl,
                chain=getattr(alert, "chain", None)
                or (metrics.get("chain") if isinstance(metrics, dict) else None),
                vpin=vpin_val,
                vwap=vwap_val,
                is_pullback=is_pullback_setup,
                current_hour=alert_time.hour if alert_time else None,
                current_minute=alert_time.minute if alert_time else None,
            )

            if isinstance(metrics, dict):
                metrics["exhaustion_radar"] = exhaustion_verdict.to_dict()
        else:
            exhaustion_verdict = None

        if (
            exhaustion_verdict is not None
            and exhaustion_verdict.is_exhausted
            and exhaustion_verdict.recommended_action == "HARD_VETO"
        ):
            rvol_val = float(metrics.get("rvol", 0.0) or 0.0) if isinstance(metrics, dict) else 0.0
            sig_list = metrics.get("signals", []) if isinstance(metrics, dict) else []
            is_spark_or_breakout = (
                "SPARK" in atype
                or "BREAKOUT" in atype
                or "BREAKDOWN" in atype
                or "ORB" in atype
                or "REVERSAL" in atype
                or "INTERCEPTION" in atype
                or bool(
                    metrics.get("is_institutional_thrust") if isinstance(metrics, dict) else False
                )
                or any(
                    tok in s
                    for s in sig_list
                    for tok in ("REJECTION", "BREAKDOWN", "BREAKOUT", "THRUST", "UNWIND")
                )
            )
            is_hedged_spread = bool(
                (getattr(alert, "actionable_plan", {}) or {}).get("hedged_spread")
                or (
                    isinstance(metrics, dict)
                    and (metrics.get("actionable_plan") or {}).get("hedged_spread")
                )
                or getattr(alert, "spread_details", None)
                or (getattr(alert, "actionable_plan", {}) or {}).get("instrument_type")
                in ("OPTION_SPREAD", "SPREAD")
                or "SPREAD" in str(getattr(alert, "headline", "") or "").upper()
            )
            spread_obj_ex = (
                (getattr(alert, "actionable_plan", {}) or {}).get("hedged_spread")
                or (metrics.get("hedged_spread") if isinstance(metrics, dict) else None)
                or (getattr(alert, "actionable_plan", {}) or {}).get("hedge_plan")
            )
            spread_rr_ok = False
            if isinstance(spread_obj_ex, dict):
                try:
                    _sr = float(spread_obj_ex.get("risk_reward_ratio") or 0.0)
                    if _sr <= 0:
                        _mp = float(spread_obj_ex.get("max_profit") or 0.0)
                        _ml = float(spread_obj_ex.get("max_loss") or 0.0)
                        _sr = (_mp / _ml) if (_mp > 0 and _ml > 0) else 0.0
                    spread_rr_ok = _sr >= 1.25
                except (TypeError, ValueError):
                    spread_rr_ok = False
            # Allow bypass only when a viable spread (R:R >= 1.25) monetizes capped range OR verified volume thrust (RVOL >= 1.8) clears the wall.
            if exhaustion_verdict.trap_type == "CHOKED_HEADROOM" and (
                (is_hedged_spread and spread_rr_ok) or (is_spark_or_breakout and rvol_val >= 1.8)
            ):
                flags["exhaustion_warning"] = True
            else:
                flags["exhaustion_clean"] = False
                return (
                    False,
                    f"Institutional Exhaustion Radar Veto: {exhaustion_verdict.rationale}",
                    flags,
                )
        elif exhaustion_verdict is not None and exhaustion_verdict.is_exhausted:
            flags["exhaustion_warning"] = True
    except Exception as e_exh:
        logger.debug(f"[AlertScrutiny] Exhaustion radar check non-fatal: {e_exh}")

    # 4c-v. Institutional Statutory Friction & Net Expectancy Gate
    _is_swing = bool(time_horizon in SWING_HORIZONS or atype in SWING_ALERT_TYPES)
    _ok, _msg, flags = scrutiny_facade().validate_statutory_friction_expectancy(
        alert=alert,
        metrics_dict=metrics_d,
        clean_sym=clean_sym,
        atype=atype,
        direction=direction,
        time_horizon=time_horizon,
        entry_anchor=entry_anchor,
        t1=t1,
        sl=sl,
        is_option_premium_levels=is_option_premium_levels,
        is_futures=is_futures,
        is_swing_setup=_is_swing,
        flags=flags,
    )
    if not _ok:
        return False, _msg, flags

    return True, "", flags
