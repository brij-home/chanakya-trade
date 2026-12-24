"""Dynamic Risk Compression (Rule 4A-4E) evaluator extracted from `engine/alert_evaluator.py`.

Handles pre-T1 step-ladder breakeven/de-risk compression (4A), post-sweep pivot trailing (4B),
midday stall theta guard (4C), velocity time-stop & coiling protocol (4D), and 45m/60m
dead-money breakeven ratchet (4E). Accepts `eval_cls` and closure callbacks to avoid circular
imports with `engine/alert_evaluator.py`.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional

from config.constants import IST
from engine.alert_expiry import is_alert_option_premium_level

logger = logging.getLogger("engine.alert_evaluator")


def evaluate_dynamic_risk_compression(
    *,
    alert: Any,
    achieved: set[str] | list[str],
    current_ltp: float,
    entry: float,
    exch: str,
    initial_risk: float,
    is_bullish: bool,
    is_option: bool,
    is_option_sell: bool,
    is_superperforming: bool,
    pnl_pct: float,
    pnl_pts: float,
    r_multiple: float,
    stop: float,
    eval_cls: type[Any],
    is_coherent_stop_fn: Callable[[float], bool],
    resolve_cost_aware_be_fn: Callable[..., float],
    datetime_cls: Any = None,
) -> Optional[Any]:
    """Evaluate Rules 4A-4E; return a TargetTrailingEvaluation decision or None."""
    if datetime_cls is None:
        from datetime import datetime as datetime_cls
    datetime = datetime_cls  # noqa: N806
    # Rule 4A: Pre-T1 Step-Ladder (+0.5R to +1.5R)
    if 0.5 <= r_multiple < 1.5 and pnl_pts > 0:
        cur_trail = getattr(alert, "trailing_stop", None) or stop

        de_risk_thresh = 0.50 if is_option else 0.65
        be_lock_thresh = 1.15 if (is_option and is_bullish) else 0.80
        _is_spread_only = False
        if is_option:
            try:
                from engine.options_hedging import resolve_spread_only_plan

                _is_spread_only = resolve_spread_only_plan(alert) is not None
            except (ImportError, AttributeError, TypeError, ValueError) as e_sp:
                logger.debug(f"[alert_evaluator] Spread vehicle check skipped: {e_sp}")
                _is_spread_only = (
                    str(getattr(alert, "preferred_vehicle", "") or "").upper() == "SPREAD_ONLY"
                )
        _initial_risk_ratio = (initial_risk / entry) if entry > 0 else 0.0
        _allow_half_r_de_risk = not _is_spread_only and (
            not is_option or _initial_risk_ratio >= 0.12
        )
        if (
            be_lock_thresh <= r_multiple < 1.5
            and "BREAKEVEN_LOCKED" not in achieved
            and "T0_5_ACHIEVED" not in achieved
            and "T1_ACHIEVED" not in achieved
        ):
            be_stop = resolve_cost_aware_be_fn(
                alert, entry, is_option=is_option, is_bullish=is_bullish, tick_buffer=1
            )
            if (is_bullish and be_stop > cur_trail) or (not is_bullish and be_stop < cur_trail):
                locked_pts = abs(be_stop - entry)
                locked_pct = round((locked_pts / entry) * 100, 2) if entry > 0 else 0.0
                curr_sym = (
                    "$"
                    if (
                        getattr(alert, "segment", "") == "CRYPTO"
                        or "CRYPTO" in str(getattr(alert, "alert_type", "")).upper()
                        or str(getattr(alert, "symbol", ""))
                        .upper()
                        .endswith(("USDT", "USDC", "BTC"))
                    )
                    else "₹"
                )
                rationale = (
                    f"Payoff reached +{r_multiple:.1f}R (+{pnl_pct:.1f}%). "
                    f"DECISION: LOCK COST-AWARE BREAKEVEN ({curr_sym}{be_stop:,.2f}). "
                    f"Charges & slippage buffered. Downside risk eliminated!"
                )
                return eval_cls(
                    new_milestone="BREAKEVEN_LOCKED",
                    target_status=getattr(alert, "target_status", None) or "BREAKEVEN_LOCKED",
                    should_trail=True,
                    trailing_decision="TRAIL_BREAKEVEN",
                    recommended_stop=be_stop,
                    trailing_rationale=rationale,
                    locked_profit_pts=round(locked_pts, 2),
                    locked_profit_pct=locked_pct,
                    r_multiple=round(r_multiple, 2),
                    pnl_pct=round(pnl_pct, 2),
                    is_superperforming=is_superperforming,
                    is_risk_compression=True,
                    risk_reduction_pct=100.0,
                )

        elif (
            _allow_half_r_de_risk
            and de_risk_thresh <= r_multiple < be_lock_thresh
            and "DE_RISK_0_5R" not in achieved
            and "BREAKEVEN_LOCKED" not in achieved
            and "T0_5_ACHIEVED" not in achieved
        ):
            compressed_stop = round(
                entry - (initial_risk * 0.35) if is_bullish else entry + (initial_risk * 0.35), 2
            )
            if (is_bullish and compressed_stop > cur_trail) or (
                not is_bullish and compressed_stop < cur_trail
            ):
                risk_saved = abs(compressed_stop - stop)
                risk_reduction = (risk_saved / initial_risk) * 100.0 if initial_risk > 0 else 65.0
                rationale = (
                    f"Payoff expanded to +{r_multiple:.1f}R (+{pnl_pct:.1f}%). "
                    f"DECISION: DE-RISK TRADE EARLY. Trail Stop-Loss from ₹{stop:,.2f} to ₹{compressed_stop:,.2f} (-0.35R). "
                    f"Downside risk compressed by {risk_reduction:.0f}%!"
                )
                return eval_cls(
                    new_milestone="DE_RISK_0_5R",
                    target_status=getattr(alert, "target_status", None) or "DE_RISKED",
                    should_trail=True,
                    trailing_decision="TRAIL_DE_RISK_HALF",
                    recommended_stop=compressed_stop,
                    trailing_rationale=rationale,
                    locked_profit_pts=0.0,
                    locked_profit_pct=0.0,
                    r_multiple=round(r_multiple, 2),
                    pnl_pct=round(pnl_pct, 2),
                    is_superperforming=is_superperforming,
                    is_risk_compression=True,
                    risk_reduction_pct=round(risk_reduction, 1),
                )

    # Rule 4B: SMC Post-Sweep Pivot Trailing (Structural Liquidity Trail)
    post_sweep_sl = (
        (getattr(alert, "metrics", {}) or {}).get("post_sweep_sl")
        if getattr(alert, "metrics", None)
        else None
    )
    if post_sweep_sl and "TRAIL_POST_SWEEP" not in achieved:
        cur_trail = getattr(alert, "trailing_stop", None) or stop
        ps_sl = float(post_sweep_sl)
        if is_coherent_stop_fn(ps_sl) and (
            (is_bullish and ps_sl > cur_trail and ps_sl < current_ltp)
            or (not is_bullish and ps_sl < cur_trail and ps_sl > current_ltp)
        ):
            risk_saved = abs(ps_sl - stop)
            risk_reduction = (risk_saved / initial_risk) * 100.0 if initial_risk > 0 else 40.0
            rationale = (
                f"SMC Liquidity Sweep confirmed on underlying. "
                f"DECISION: TIGHTEN STOP-LOSS TO POST-SWEEP FLOOR ₹{ps_sl:,.2f}. "
                f"Max potential loss cut by {risk_reduction:.0f}% while preserving 100% upside."
            )
            return eval_cls(
                new_milestone="TRAIL_POST_SWEEP",
                target_status=getattr(alert, "target_status", None) or "POST_SWEEP_TIGHTENED",
                should_trail=True,
                trailing_decision="TRAIL_POST_SWEEP",
                recommended_stop=ps_sl,
                trailing_rationale=rationale,
                locked_profit_pts=0.0,
                locked_profit_pct=0.0,
                r_multiple=round(r_multiple, 2),
                pnl_pct=round(pnl_pct, 2),
                is_superperforming=is_superperforming,
                is_risk_compression=True,
                risk_reduction_pct=round(risk_reduction, 1),
            )

    # Rule 4C: Midday Stall & Bleed Guard (Theta Decay Protection)
    if (
        is_option
        and "COMPRESS_STALL_RISK" not in achieved
        and "DE_RISK_0_5R" not in achieved
        and "BREAKEVEN_LOCKED" not in achieved
        and r_multiple < 0.35
        and pnl_pct < 6.0
    ):
        created_str = getattr(alert, "triggered_at", None) or getattr(alert, "created_at", "")
        if created_str:
            clean_ts = created_str.replace(" IST", "").strip()[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    c_dt = datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)
                    now_ist = datetime.now(IST)
                    if c_dt.date() != now_ist.date():
                        break
                    elapsed_mins = (now_ist - c_dt).total_seconds() / 60.0
                    if 35.0 <= elapsed_mins < 45.0 and (
                        12 <= now_ist.hour < 14 or (now_ist.hour == 14 and now_ist.minute <= 15)
                    ):
                        cur_trail = getattr(alert, "trailing_stop", None) or stop
                        stall_stop = round(
                            entry - (initial_risk * 0.65)
                            if is_bullish
                            else entry + (initial_risk * 0.65),
                            2,
                        )
                        if (is_bullish and stall_stop > cur_trail) or (
                            not is_bullish and stall_stop < cur_trail
                        ):
                            risk_saved = abs(stall_stop - stop)
                            risk_reduction = (
                                (risk_saved / initial_risk) * 100.0 if initial_risk > 0 else 35.0
                            )
                            rationale = (
                                f"Trade in consolidation for {int(elapsed_mins)} mins during midday lull without expansion. "
                                f"DECISION: COMPRESS RISK AGAINST THETA BLEED. Tighten SL from ₹{stop:,.2f} to ₹{stall_stop:,.2f}. "
                                f"Downside risk cut by {risk_reduction:.0f}%."
                            )
                            return eval_cls(
                                new_milestone="COMPRESS_STALL_RISK",
                                target_status=getattr(alert, "target_status", None)
                                or "STALL_COMPRESSED",
                                should_trail=True,
                                trailing_decision="COMPRESS_STALL_RISK",
                                recommended_stop=stall_stop,
                                trailing_rationale=rationale,
                                locked_profit_pts=0.0,
                                locked_profit_pct=0.0,
                                r_multiple=round(r_multiple, 2),
                                pnl_pct=round(pnl_pct, 2),
                                is_superperforming=is_superperforming,
                                is_risk_compression=True,
                                risk_reduction_pct=round(risk_reduction, 1),
                            )
                    break
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )

    # Rule 4D: Velocity Time-Stop & Coiling Stagnation Protocol
    plan = getattr(alert, "actionable_plan", {}) or {}
    is_spread = bool(
        getattr(alert, "hedged_spread", None)
        or plan.get("hedged_spread")
        or plan.get("instrument_type") == "OPTION_SPREAD"
        or str(plan.get("action", "")).upper()
        in (
            "BULL_CALL_SPREAD",
            "BEAR_PUT_SPREAD",
            "BULL CALL SPREAD",
            "BEAR PUT SPREAD",
            "SPREAD",
        )
    )

    if (
        is_option
        and not is_spread
        and "TIME_STOP_SCRATCH" not in achieved
        and "TIME_STOP_EXIT" not in achieved
        and "T1_ACHIEVED" not in achieved
        and "T2_ACHIEVED" not in achieved
        and "TARGET_ACHIEVED" not in achieved
        and getattr(alert, "stage", "")
        not in ("T1_ACHIEVED", "T2_ACHIEVED", "TARGET_ACHIEVED", "FINAL_TARGET", "COMPLETED")
        and r_multiple < 0.40
        and pnl_pct < 5.0
        and r_multiple > -1.0
        and pnl_pct > -15.0
    ):
        created_str = getattr(alert, "triggered_at", None) or getattr(alert, "created_at", "")
        if created_str:
            clean_ts = created_str.replace(" IST", "").strip()[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    c_dt = datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)
                    now_ist = datetime.now(IST)
                    if (
                        c_dt.date() == now_ist.date()
                        or 0 <= (now_ist - c_dt).total_seconds() < 86400
                    ):
                        elapsed_mins = (now_ist - c_dt).total_seconds() / 60.0
                        fast_scalp = plan.get("fast_scalp", {}) or {}
                        is_micro_explicit = bool(
                            fast_scalp.get("is_micro_scalp")
                            or getattr(alert, "alert_type", "")
                            in (
                                "INDEX_MICRO_SCALP",
                                "FNO_STOCK_MICRO_SCALP",
                                "FAST_SCALP",
                                "INTRADAY_SPARK",
                            )
                        )
                        is_explicit_scalp = is_micro_explicit or bool(
                            fast_scalp.get("time_stop_mins")
                        )
                        raw_ts_val = (
                            fast_scalp.get("time_stop_mins")
                            if is_explicit_scalp
                            else (plan.get("time_stop_limit") if isinstance(plan, dict) else None)
                        )
                        if raw_ts_val is None and isinstance(plan, dict):
                            raw_ts_val = plan.get("time_stop_limit")
                        try:
                            raw_time_stop = (
                                float(raw_ts_val)
                                if raw_ts_val is not None
                                else (20.0 if is_micro_explicit else 45.0)
                            )
                        except (TypeError, ValueError):
                            raw_time_stop = 20.0 if is_micro_explicit else 45.0

                        spot = float(alert.underlying_spot or 0.0)
                        metrics_d = alert.metrics if isinstance(alert.metrics, dict) else {}
                        vwap = float(
                            getattr(alert, "vwap", 0.0)
                            or metrics_d.get("vwap", 0.0)
                            or metrics_d.get("spot_vwap", 0.0)
                            or 0.0
                        )

                        dte_val = metrics_d.get("dte")
                        is_stock_option = not bool(
                            getattr(alert, "is_index", False)
                            or str(getattr(alert, "symbol", "")).upper()
                            in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                        )
                        if (
                            is_stock_option
                            and (dte_val is None or dte_val >= 3)
                            and not is_micro_explicit
                        ):
                            time_stop_limit = max(45.0, raw_time_stop)
                        else:
                            time_stop_limit = raw_time_stop
                        spot_anchor = float(
                            metrics_d.get("spot_anchor", 0.0)
                            or metrics_d.get("support_anchor", 0.0)
                            or (plan.get("spot_anchor") if isinstance(plan, dict) else 0.0)
                            or 0.0
                        )
                        opt_t = str(getattr(alert, "option_type", "") or "").upper()
                        is_spot_bullish = (
                            False
                            if opt_t == "PE"
                            else (True if opt_t == "CE" else (alert.direction.upper() != "BEARISH"))
                        )

                        is_struct_intact = True
                        if spot > 0:
                            if spot_anchor > 0:
                                if is_spot_bullish and spot < (spot_anchor * 0.998):
                                    is_struct_intact = False
                                elif not is_spot_bullish and spot > (spot_anchor * 1.002):
                                    is_struct_intact = False
                            elif vwap > 0:
                                if is_spot_bullish and spot < (vwap * 0.995):
                                    is_struct_intact = False
                                elif not is_spot_bullish and spot > (vwap * 1.005):
                                    is_struct_intact = False
                        if stop and stop > 0 and current_ltp <= (stop * 1.01):
                            is_struct_intact = False

                        is_trend_day = bool(
                            metrics_d.get("is_narrow_cpr")
                            or "NARROW_CPR" in str(metrics_d.get("cpr_regime", "")).upper()
                            or float(metrics_d.get("chop_index") or 100.0) <= 38.2
                            or str(metrics_d.get("chop_status", "")).upper() == "TRENDING_EXPANSION"
                            or float(metrics_d.get("adx") or 0.0) >= 25.0
                            or metrics_d.get("is_trend_day") is True
                            or metrics_d.get("trend_day") is True
                            or str(metrics_d.get("market_regime", "")).upper()
                            in ("TRENDING_EXPANSION", "STRONG_TREND", "SUPER_TREND")
                        )
                        is_dir_aligned = False
                        if spot > 0 and vwap > 0:
                            if is_spot_bullish and spot >= (vwap * 0.999):
                                is_dir_aligned = True
                            elif not is_spot_bullish and spot <= (vwap * 1.001):
                                is_dir_aligned = True

                        from engine.synthetic_sl import extract_dte

                        dte = extract_dte(alert)
                        is_0dte = (dte == 0) if dte is not None else False

                        effective_time_limit = time_stop_limit
                        has_spot_structure = spot > 0 and (spot_anchor > 0 or vwap > 0)
                        if is_0dte:
                            effective_time_limit = min(20.0, time_stop_limit)
                        elif is_micro_explicit:
                            effective_time_limit = time_stop_limit
                        elif (
                            is_trend_day
                            or is_dir_aligned
                            or (has_spot_structure and is_struct_intact)
                        ) and pnl_pct >= -12.0:
                            effective_time_limit = max(
                                45.0, time_stop_limit * (2.5 if is_trend_day else 2.0)
                            )

                        th_str = str(
                            getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY"
                        ).upper()
                        if th_str == "INTRADAY":
                            exch_str = str(getattr(alert, "exchange", "NSE") or "NSE").upper()
                            if exch_str == "MCX":
                                cutoff_hour, cutoff_min = (23, 15)
                            else:
                                from market.rule_schedule import intraday_squareoff_cutoff

                                _seg_u = str(getattr(alert, "segment", "") or "").upper()
                                _is_deriv_eval = (
                                    exch_str in ("NFO", "BFO")
                                    or "FNO" in _seg_u
                                    or is_alert_option_premium_level(alert)
                                )
                                _sq_eval = intraday_squareoff_cutoff(
                                    c_dt.date(), is_derivative=_is_deriv_eval
                                )
                                cutoff_hour, cutoff_min = _sq_eval.hour, _sq_eval.minute
                            cutoff_dt = c_dt.replace(
                                hour=cutoff_hour, minute=cutoff_min, second=0, microsecond=0
                            )
                            if cutoff_dt > c_dt:
                                remaining_to_cutoff = max(
                                    1.0, (cutoff_dt - c_dt).total_seconds() / 60.0
                                )
                                effective_time_limit = min(
                                    effective_time_limit, remaining_to_cutoff
                                )

                        # Tier 1: Coiling Base Risk Compression (30m+)
                        if (
                            not is_0dte
                            and 30.0 <= elapsed_mins < effective_time_limit
                            and is_struct_intact
                            and "COMPRESS_STALL_RISK" not in achieved
                            and "DE_RISK_0_5R" not in achieved
                            and "BREAKEVEN_LOCKED" not in achieved
                        ):
                            cur_trail = getattr(alert, "trailing_stop", None) or stop
                            risk_factor = 0.85 if (is_option and is_dir_aligned) else 0.65
                            stall_stop = round(
                                entry - (initial_risk * risk_factor)
                                if is_bullish
                                else entry + (initial_risk * risk_factor),
                                2,
                            )
                            if (is_bullish and stall_stop > cur_trail) or (
                                not is_bullish and stall_stop < cur_trail
                            ):
                                risk_saved = abs(stall_stop - stop)
                                risk_reduction = (
                                    (risk_saved / initial_risk) * 100.0
                                    if initial_risk > 0
                                    else (25.0 if (is_option and is_dir_aligned) else 40.0)
                                )

                                strike_val = getattr(alert, "strike", None)
                                opt_type = getattr(alert, "option_type", "CE")
                                hedge_advice = ""
                                if strike_val:
                                    otm_offset = (strike_val * 0.01) if strike_val > 1000 else 50
                                    hedge_strike = int(
                                        round(
                                            (
                                                strike_val + otm_offset
                                                if is_bullish
                                                else strike_val - otm_offset
                                            )
                                            / 50
                                        )
                                        * 50
                                    )
                                    hedge_advice = f" | 🛡️ HEDGE OPTION: Sell 1x {hedge_strike} {opt_type} to convert to vertical spread and freeze theta."

                                rationale = (
                                    f"⏱️ 20M CONSOLIDATION COIL: Underlying holding structure ({'above' if is_bullish else 'below'} VWAP). "
                                    f"DECISION: COMPRESS RISK & HOLD BASE. Tighten SL from ₹{stop:,.2f} to ₹{stall_stop:,.2f} "
                                    f"(-{risk_reduction:.0f}% risk). Extending runway to {int(effective_time_limit)}m for breakout expansion{hedge_advice}."
                                )
                                return eval_cls(
                                    new_milestone="COMPRESS_STALL_RISK",
                                    target_status=getattr(alert, "target_status", None)
                                    or "STALL_COMPRESSED",
                                    should_trail=True,
                                    trailing_decision="COMPRESS_STALL_RISK",
                                    recommended_stop=stall_stop,
                                    trailing_rationale=rationale,
                                    locked_profit_pts=0.0,
                                    locked_profit_pct=0.0,
                                    r_multiple=round(r_multiple, 2),
                                    pnl_pct=round(pnl_pct, 2),
                                    is_superperforming=is_superperforming,
                                    is_risk_compression=True,
                                    risk_reduction_pct=round(risk_reduction, 1),
                                )

                        # Tier 2: Final Time-Stop Exit
                        if (
                            elapsed_mins >= effective_time_limit
                            or (
                                not is_explicit_scalp
                                and elapsed_mins >= 25.0
                                and not is_struct_intact
                            )
                            or (is_0dte and elapsed_mins >= 20.0)
                        ):
                            if pnl_pct > 0.0:
                                rationale = (
                                    f"⏱️ VELOCITY TIME-STOP: Trade active for {int(elapsed_mins)}m without secondary expansion "
                                    f"(P&L: {pnl_pct:+.1f}%, {r_multiple:+.2f}R). "
                                    f"DECISION: TIME-STOP SCRATCH EXIT. Close at CMP ₹{current_ltp:,.2f} to protect capital "
                                    f"and reallocate to active Leaders."
                                )
                            else:
                                if is_0dte:
                                    reason_desc = f"0-DTE Theta Expiry ({int(elapsed_mins)}m without reaching T1)"
                                elif not is_struct_intact:
                                    reason_desc = "Structure broken below VWAP"
                                else:
                                    reason_desc = f"{int(elapsed_mins)}m time limit reached"
                                rationale = (
                                    f"⏱️ VELOCITY TIME-STOP: {reason_desc} without momentum expansion "
                                    f"(P&L: {pnl_pct:+.1f}%, {r_multiple:+.2f}R). Theta decay risk accelerating. "
                                    f"DECISION: TIME-STOP SCRATCH EXIT. Close at CMP ₹{current_ltp:,.2f} to protect capital "
                                    f"and reallocate to active Leaders."
                                )
                            pnl_pts_real = (
                                round(current_ltp - entry, 2)
                                if is_bullish
                                else round(entry - current_ltp, 2)
                            )
                            return eval_cls(
                                new_milestone="TIME_STOP_SCRATCH",
                                target_status="TIME_STOP_EXIT",
                                should_trail=True,
                                trailing_decision="TIME_STOP_SCRATCH",
                                recommended_stop=current_ltp,
                                trailing_rationale=rationale,
                                locked_profit_pts=max(0.0, pnl_pts_real),
                                locked_profit_pct=max(0.0, round(pnl_pct, 2)),
                                r_multiple=round(r_multiple, 2),
                                pnl_pct=round(pnl_pct, 2),
                                is_superperforming=False,
                                is_risk_compression=True,
                                risk_reduction_pct=100.0,
                            )
                    break
                except Exception as e:
                    logger.warning(
                        f"[AlertEvaluator] Velocity time-stop evaluation failed for {getattr(alert, 'alert_id', 'unknown')}: {e}",
                        exc_info=True,
                    )

    # Rule 4E: 45m/60m "Dead-Money" Dynamic Ratchet to Breakeven
    atype_u = str(getattr(alert, "alert_type", "") or "").upper()
    is_non_directional = is_option_sell or atype_u in (
        "DEFINED_RISK_NEUTRAL",
        "IRON_CONDOR",
        "SHORT_STRADDLE",
        "SHORT_STRANGLE",
    )
    if (
        not is_non_directional
        and not getattr(alert, "is_breakeven_ratcheted", False)
        and "DEAD_MONEY_BREAKEVEN" not in achieved
        and "BREAKEVEN_LOCKED" not in achieved
        and "T0_5_ACHIEVED" not in achieved
        and "T1_ACHIEVED" not in achieved
        and "T2_ACHIEVED" not in achieved
        and "TARGET_ACHIEVED" not in achieved
        and (
            (r_multiple >= 0.55 and pnl_pct >= 8.0)
            if is_option
            else (r_multiple >= 0.35 or pnl_pct >= 3.0)
        )
    ):
        is_test_runner = (
            (getattr(alert, "environment", "LIVE") == "TEST")
            or (not getattr(alert, "is_live", True))
            or (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )
        created_str = (
            getattr(alert, "triggered_at", None)
            or getattr(alert, "original_call_time", None)
            or getattr(alert, "created_at", "")
        )
        if created_str:
            clean_ts = created_str.replace(" IST", "").strip()[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    c_dt = datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)
                    now_ist = datetime.now(IST)
                    if is_test_runner:
                        elapsed_s = (now_ist - c_dt).total_seconds()
                    else:
                        from market.calendar import get_trading_minutes_elapsed

                        elapsed_s = get_trading_minutes_elapsed(c_dt, now_ist, exchange=exch) * 60.0

                    min_dead_money_s = 2700.0 if is_option else 3600.0
                    if elapsed_s >= min_dead_money_s:
                        be_stop = round(entry * 1.002 if is_bullish else entry * 0.998, 2)
                        cur_trail = getattr(alert, "trailing_stop", None) or stop
                        has_room_to_be = (
                            (be_stop < current_ltp) if is_bullish else (be_stop > current_ltp)
                        )
                        if has_room_to_be and (
                            (is_bullish and be_stop > cur_trail)
                            or (not is_bullish and be_stop < cur_trail)
                        ):
                            locked_pts = abs(be_stop - entry)
                            curr_sym = (
                                "$"
                                if (
                                    getattr(alert, "segment", "") == "CRYPTO"
                                    or "CRYPTO" in str(getattr(alert, "alert_type", "")).upper()
                                    or str(getattr(alert, "symbol", ""))
                                    .upper()
                                    .endswith(("USDT", "USDC", "BTC"))
                                )
                                else "₹"
                            )
                            period_label = (
                                "45-minute option momentum time-stop"
                                if is_option
                                else "60-minute consolidation dead-money ratchet"
                            )
                            rationale = (
                                f"{period_label}: Position active for {int(elapsed_s // 60)}m "
                                f"with modest profit (+{r_multiple:.1f}R / +{pnl_pct:.1f}%). "
                                f"DECISION: RATCHET STOP TO BREAKEVEN ({curr_sym}{be_stop:,.2f}) to eliminate downside ruin risk and theta drain."
                            )
                            return eval_cls(
                                new_milestone="DEAD_MONEY_BREAKEVEN",
                                target_status=getattr(alert, "target_status", None)
                                or "BREAKEVEN_LOCKED",
                                should_trail=True,
                                trailing_decision="TRAIL_DEAD_MONEY_BREAKEVEN",
                                recommended_stop=be_stop,
                                trailing_rationale=rationale,
                                locked_profit_pts=round(locked_pts, 2),
                                locked_profit_pct=0.2,
                                r_multiple=round(r_multiple, 2),
                                pnl_pct=round(pnl_pct, 2),
                                is_superperforming=is_superperforming,
                                is_risk_compression=True,
                                risk_reduction_pct=100.0,
                            )
                    break
                except Exception as e_dead_money:
                    logger.debug(f"[AlertEvaluator] Dead-money evaluation note: {e_dead_money}")

    return None
