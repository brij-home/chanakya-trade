"""
engine/alert_decay_evaluator.py
───────────────────────────────
In-flight danger-zone proximity, theta decay stagnation, and bailout warning
evaluation for active alerts.
Extracted cleanly from ``engine/alert_evaluator.py`` (re-exported there for compatibility).
Routes ``datetime`` lookup through ``engine.alert_evaluator`` so test clock patches stay live.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

from config.constants import IST
from engine.alert_expiry import is_alert_option_premium_level

logger = logging.getLogger("engine.alert_evaluator")


@dataclass
class InFlightWarningEvaluation:
    triggered: bool = False
    warning_type: str = ""  # "DANGER_ZONE" | "THETA_STAGNATION"
    reason: str = ""
    coaching_decision: str = ""  # "SCRATCH_OR_TIGHTEN_STOP" | "EXIT_STAGNANT_OPTION"
    current_ltp: float = 0.0
    entry_price: float = 0.0
    stop_loss: float = 0.0
    risk_consumed_pct: float = 0.0
    pnl_pct: float = 0.0
    headline: str = ""
    summary: str = ""
    hedge_plan: Optional[dict[str, Any]] = None


def evaluate_alert_in_flight_decay(
    alert: Any,
    current_ltp: Optional[float] = None,
    current_vwap: Optional[float] = None,
) -> Optional[InFlightWarningEvaluation]:
    """
    Proactively evaluates active trade setups to detect:
      1. Danger Zone Proximity: >= 70% of risk budget consumed or within <= 1.5% of Stop-Loss.
      2. Theta Decay Stagnation: Options positions open >= 15 minutes with no momentum (P&L <= 0%).

    Empowers the trader with high-priority advisory friction to scratch at breakeven
    or tighten stops BEFORE suffering a full 100% loss.
    """
    from engine import alert_evaluator as _ae

    datetime = _ae.datetime
    if (
        getattr(alert, "is_invalidated", False)
        or getattr(alert, "stage", "")
        in ("INVALIDATED", "COMPLETED", "IN_FLIGHT_WARNING", "EARLY_WARNING")
        or getattr(alert, "in_flight_warning_sent", False)
        or getattr(alert, "target_status", "")
        in ("T0_5_ACHIEVED", "T1_ACHIEVED", "T2_ACHIEVED", "FINAL_ACHIEVED", "TARGET_ACHIEVED")
        or any(
            m in (getattr(alert, "achieved_milestones", []) or [])
            for m in ("T0_5_ACHIEVED", "T1_ACHIEVED", "T2_ACHIEVED", "DE_RISK_0_5R")
        )
        or (
            not getattr(alert, "triggered_at", None)
            and getattr(alert, "stage", "") not in ("IGNITED", "TRAILING_UPDATE")
        )
    ):
        return None

    exch = (getattr(alert, "exchange", "NSE") or "NSE").upper()
    is_test = (getattr(alert, "environment", "LIVE") == "TEST") or (
        not getattr(alert, "is_live", True)
    )
    is_test_runner = (
        is_test
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )

    # In live trading, in-flight decay and danger zones ONLY evaluate during active market sessions
    if not is_test_runner:
        from market.calendar import is_market_open

        if not is_market_open(exch):
            return None

    is_option = is_alert_option_premium_level(alert)

    # 1. Resolve current quote LTP if not passed
    if current_ltp is None or current_ltp <= 0:
        try:
            from market.quotes import get_ltp

            if is_option:
                lookup_sym = getattr(alert, "contract_symbol", None) or (
                    f"{alert.exchange}:{alert.symbol}" if ":" not in alert.symbol else alert.symbol
                )
            else:
                lookup_sym = (
                    f"{alert.exchange}:{alert.symbol}" if ":" not in alert.symbol else alert.symbol
                )
            current_ltp = get_ltp(lookup_sym)
        except Exception:
            current_ltp = None

    if current_ltp is None or current_ltp <= 0:
        return None

    is_test = (getattr(alert, "environment", "LIVE") == "TEST") or (
        not getattr(alert, "is_live", True)
    )
    env_tag = "[TEST]" if is_test else "[LIVE]"

    # 2. Extract Entry Price
    entry = None
    if is_option:
        entry = (
            getattr(alert, "option_premium", None)
            or getattr(alert, "trigger_level", None)
            or getattr(alert, "ltp", None)
        )
    else:
        # Non-option (Underlying Spot setup): canonical entry is trigger_level, entry_price, or spot from plan
        if getattr(alert, "trigger_level", None) and alert.trigger_level > 0:
            entry = alert.trigger_level
        elif getattr(alert, "entry_price", None) and alert.entry_price > 0:
            entry = alert.entry_price

        plan = getattr(alert, "actionable_plan", None)
        if not entry and plan:
            if plan.get("optimal_entry_limit"):
                try:
                    entry = float(plan["optimal_entry_limit"])
                except (ValueError, TypeError) as e_conv:
                    logger.debug(
                        f"[alert_evaluator] optimal_entry_limit float parse note: {e_conv}"
                    )
            elif plan.get("underlying_spot"):
                m_spot = re.search(r"[\d,]+(?:\.\d+)?", str(plan["underlying_spot"]))
                if m_spot:
                    try:
                        entry = float(m_spot.group(0).replace(",", ""))
                    except ValueError as e_conv:
                        logger.debug(
                            f"[alert_evaluator] underlying_spot float parse note: {e_conv}"
                        )
            elif plan.get("recommended_entry"):
                # Only use recommended_entry if it matches current_ltp scale (not an option premium recommendation)
                m_ent = re.findall(r"[\d,]+(?:\.\d+)?", str(plan["recommended_entry"]))
                if m_ent:
                    try:
                        cand = float(m_ent[0].replace(",", ""))
                        if current_ltp and 0.25 <= (cand / current_ltp) <= 4.0:
                            entry = cand
                    except ValueError as e_conv:
                        logger.debug(
                            f"[alert_evaluator] recommended_entry float parse note: {e_conv}"
                        )
        if not entry:
            entry = alert.ltp if getattr(alert, "ltp", 0) > 0 else current_ltp

    if not entry or entry <= 0:
        entry = current_ltp

    # Intercept spot price scale contamination for option setups
    if is_option and entry and entry > 0 and current_ltp and current_ltp > 0:
        spot_ref = getattr(alert, "underlying_spot", None)
        is_spot_scale = (current_ltp > entry * 3.5) or (
            spot_ref and abs(current_ltp - spot_ref) / max(1.0, spot_ref) < 0.15
        )
        if is_spot_scale:
            c_sym = getattr(alert, "contract_symbol", None)
            resolved_opt_ltp = None
            if c_sym:
                try:
                    from market.quotes import get_ltp

                    raw_opt_p = get_ltp(c_sym)
                    if raw_opt_p and 0 < raw_opt_p <= (entry * 3.5):
                        resolved_opt_ltp = raw_opt_p
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if resolved_opt_ltp:
                current_ltp = resolved_opt_ltp
            else:
                logger.warning(
                    f"[evaluate_alert_in_flight_decay] Suppressed evaluation for {getattr(alert, 'symbol', '')}: "
                    f"Scale mismatch (quote LTP ₹{current_ltp:,.2f} vs option entry ₹{entry:,.2f})"
                )
                return None

    # 3. Extract Stop Loss
    stop = None
    plan = getattr(alert, "actionable_plan", None)
    if is_option:
        if plan and plan.get("stop_loss"):
            m_sl = re.search(r"[\d,]+(?:\.\d+)?", str(plan["stop_loss"]))
            if m_sl:
                try:
                    stop = float(m_sl.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )
        if not stop and getattr(alert, "stop_loss", None) and alert.stop_loss > 0:
            stop = alert.stop_loss
    else:
        # Non-option (Underlying Spot): SL MUST be spot scale
        if getattr(alert, "stop_loss", None) and alert.stop_loss > 0:
            cand_sl = alert.stop_loss
            if (
                current_ltp
                and current_ltp > 50
                and (cand_sl < current_ltp * 0.50 or cand_sl > current_ltp * 1.60)
            ):
                cand_sl = None
            stop = cand_sl
        if plan:
            if not stop or (current_ltp and abs(stop - current_ltp) / current_ltp > 0.35):
                und_sl = plan.get("underlying_sl") or plan.get("spot_invalidation_anchor")
                if und_sl:
                    m_und = re.search(r"[\d,]+(?:\.\d+)?", str(und_sl))
                    if m_und:
                        try:
                            cand = float(m_und.group(0).replace(",", ""))
                            if current_ltp and (
                                cand >= current_ltp * 0.50 and cand <= current_ltp * 1.60
                            ):
                                stop = cand
                        except ValueError as e_conv:
                            logger.debug(
                                f"[alert_evaluator] underlying_sl float parse note: {e_conv}"
                            )
            if not stop and plan.get("stop_loss"):
                m_sl = re.search(r"[\d,]+(?:\.\d+)?", str(plan["stop_loss"]))
                if m_sl:
                    try:
                        cand = float(m_sl.group(0).replace(",", ""))
                        if current_ltp and 0.50 <= (cand / current_ltp) <= 1.60:
                            stop = cand
                    except ValueError as e_conv:
                        logger.debug(f"[alert_evaluator] stop_loss float parse note: {e_conv}")

    # Universal Scale Separation Guard (Invariant 14.1):
    # If entry or stop is on a totally different scale than current_ltp, suppress evaluation!
    if not is_option:
        if current_ltp and current_ltp > 50:
            if entry and (entry < current_ltp * 0.50 or entry > current_ltp * 1.60):
                logger.warning(
                    f"[evaluate_alert_in_flight_decay] Suppressed evaluation for {getattr(alert, 'symbol', '')}: "
                    f"Scale mismatch (quote LTP ₹{current_ltp:,.2f} vs entry ₹{entry:,.2f})"
                )
                return None
            raw_sl = getattr(alert, "stop_loss", None)
            if (stop and (stop < current_ltp * 0.50 or stop > current_ltp * 1.60)) or (
                raw_sl and (raw_sl < current_ltp * 0.50 or raw_sl > current_ltp * 1.60)
            ):
                logger.warning(
                    f"[evaluate_alert_in_flight_decay] Suppressed evaluation for {getattr(alert, 'symbol', '')}: "
                    f"Scale mismatch (quote LTP ₹{current_ltp:,.2f} vs stop ₹{(stop or raw_sl):,.2f})"
                )
                return None
    else:
        if current_ltp and entry and (current_ltp > entry * 4.0 or entry > current_ltp * 4.0):
            logger.warning(
                f"[evaluate_alert_in_flight_decay] Suppressed evaluation for {getattr(alert, 'symbol', '')}: "
                f"Scale mismatch (quote LTP ₹{current_ltp:,.2f} vs entry ₹{entry:,.2f})"
            )
            return None
        if current_ltp and stop and (current_ltp > stop * 4.0 or stop > current_ltp * 4.0):
            logger.warning(
                f"[evaluate_alert_in_flight_decay] Suppressed evaluation for {getattr(alert, 'symbol', '')}: "
                f"Scale mismatch (quote LTP ₹{current_ltp:,.2f} vs stop ₹{stop:,.2f})"
            )
            return None

    is_bullish = str(getattr(alert, "direction", "BULLISH")).upper() != "BEARISH"
    from engine.alert_expiry import is_option_seller

    is_option_sell = is_option and is_option_seller(alert)

    # 4. Compute Risk Budget & Payoff
    if is_option and not is_option_sell:
        initial_risk = max(0.1, (entry - stop)) if stop and entry > stop else max(0.1, entry * 0.25)
        pnl_pts = current_ltp - entry
        pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
        risk_consumed_pts = entry - current_ltp
        risk_consumed_pct = (risk_consumed_pts / initial_risk) * 100 if initial_risk > 0 else 0.0
        dist_to_sl_pct = (
            ((current_ltp - stop) / current_ltp) * 100 if (stop and current_ltp > 0) else 999.0
        )
    elif is_option_sell:
        initial_risk = max(0.1, (stop - entry)) if stop and stop > entry else max(0.1, entry * 0.35)
        pnl_pts = entry - current_ltp
        pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
        risk_consumed_pts = current_ltp - entry
        risk_consumed_pct = (risk_consumed_pts / initial_risk) * 100 if initial_risk > 0 else 0.0
        dist_to_sl_pct = (
            ((stop - current_ltp) / current_ltp) * 100 if (stop and current_ltp > 0) else 999.0
        )
    elif is_bullish:
        initial_risk = (
            max(0.01, (entry - stop)) if stop and entry > stop else max(0.01, entry * 0.02)
        )
        pnl_pts = current_ltp - entry
        pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
        risk_consumed_pts = entry - current_ltp
        risk_consumed_pct = (risk_consumed_pts / initial_risk) * 100 if initial_risk > 0 else 0.0
        dist_to_sl_pct = (
            ((current_ltp - stop) / current_ltp) * 100 if (stop and current_ltp > 0) else 999.0
        )
    else:
        initial_risk = (
            max(0.01, (stop - entry)) if stop and stop > entry else max(0.01, entry * 0.02)
        )
        pnl_pts = entry - current_ltp
        pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
        risk_consumed_pts = current_ltp - entry
        risk_consumed_pct = (risk_consumed_pts / initial_risk) * 100 if initial_risk > 0 else 0.0
        dist_to_sl_pct = (
            ((stop - current_ltp) / current_ltp) * 100 if (stop and current_ltp > 0) else 999.0
        )

    # Defensive boundary clamping
    pnl_pct = max(-100.0, min(1000.0, pnl_pct))
    risk_consumed_pct = max(-500.0, min(500.0, risk_consumed_pct))

    # 5. Trigger A: Danger Zone Warning (>= 70% Risk Consumed OR within 1.5% of SL)
    # INVARIANT: Danger Zone STRICTLY applies to positions in an active LOSS.
    # A position in profit (pnl_pts >= 0, pnl_pct >= 0, or risk_consumed_pct <= 0) can NEVER be in the Danger Zone!
    is_in_loss = (pnl_pts < 0.0) or (pnl_pct < 0.0) or (risk_consumed_pct > 0.0)
    is_profitable = (pnl_pts >= 0.0) and (pnl_pct >= 0.0) and (risk_consumed_pct <= 0.0)

    if stop and is_in_loss and not is_profitable:
        # Trigger if >= 70% of risk budget is eroded, OR if within 1.5% of SL with >= 50% risk consumed
        is_danger = (risk_consumed_pct >= 70.0) or (
            (0.0 < dist_to_sl_pct <= 1.5) and (risk_consumed_pct >= 50.0)
        )
        if is_danger:
            eff_consumed = max(50.0, min(99.0, risk_consumed_pct))
            headline = f"⚠️ {env_tag} IN-FLIGHT WARNING: {alert.symbol} (Danger Zone: {eff_consumed:.0f}% Risk Consumed)"

            # Check spot structural health for danger zone context
            spot_val = float(getattr(alert, "underlying_spot", 0.0) or 0.0)
            metrics_dict = alert.metrics if isinstance(alert.metrics, dict) else {}
            spot_anchor_val = float(
                metrics_dict.get("spot_anchor", 0.0)
                or metrics_dict.get("support_anchor", 0.0)
                or 0.0
            )
            vwap_val = float(
                current_vwap
                or getattr(alert, "vwap", 0.0)
                or metrics_dict.get("vwap", 0.0)
                or metrics_dict.get("spot_vwap", 0.0)
                or 0.0
            )
            opt_t = str(getattr(alert, "option_type", "") or "").upper()
            is_bullish_dir = (
                False
                if opt_t == "PE"
                else (
                    True
                    if opt_t == "CE"
                    else (getattr(alert, "direction", "").upper() != "BEARISH")
                )
            )
            spot_holding = False
            if spot_val > 0:
                if spot_anchor_val > 0:
                    spot_holding = (
                        (spot_val >= spot_anchor_val * 0.998)
                        if is_bullish_dir
                        else (spot_val <= spot_anchor_val * 1.002)
                    )
                elif vwap_val > 0:
                    spot_holding = (
                        (spot_val >= vwap_val * 0.997)
                        if is_bullish_dir
                        else (spot_val <= vwap_val * 1.003)
                    )

            if spot_holding:
                coaching_dec = "HOLD_AND_MONITOR_SPOT"
                summary = (
                    f"LTP ₹{current_ltp:,.2f} is within {dist_to_sl_pct:.1f}% of Stop-Loss (₹{stop:,.2f}). "
                    f"{eff_consumed:.0f}% of risk budget is eroded (P&L: {pnl_pct:+.1f}%). "
                    f"Underlying spot is holding structural support above anchor. "
                    f"DECISION: HOLD BASE PARAMETERS — DO NOT PANIC SCRATCH AT LIQUIDITY RETEST. Honor planned SL."
                )
            else:
                coaching_dec = "SCRATCH_OR_TIGHTEN_STOP"
                summary = (
                    f"LTP ₹{current_ltp:,.2f} is within {dist_to_sl_pct:.1f}% of Stop-Loss (₹{stop:,.2f}). "
                    f"{eff_consumed:.0f}% of risk budget is eroded (P&L: {pnl_pct:+.1f}%). "
                    f"DECISION: SCRATCH POSITION AT MARKET OR TIGHTEN STOP TO PREVENT FULL CAPITAL LOSS."
                )
            return InFlightWarningEvaluation(
                triggered=True,
                warning_type="DANGER_ZONE",
                reason=f"DANGER ZONE: {eff_consumed:.0f}% risk budget consumed. LTP ₹{current_ltp:,.2f} near SL ₹{stop:,.2f}",
                coaching_decision=coaching_dec,
                current_ltp=current_ltp,
                entry_price=entry,
                stop_loss=stop,
                risk_consumed_pct=round(eff_consumed, 1),
                pnl_pct=round(pnl_pct, 1),
                headline=headline,
                summary=summary,
            )

    # Compute trade elapsed lifespan
    created_dt = None
    elapsed_secs = 0.0
    clean_ts = (
        (
            getattr(alert, "original_call_time", None)
            or getattr(alert, "triggered_at", None)
            or getattr(alert, "created_at", "")
            or ""
        )
        .replace(" IST", "")
        .strip()[:19]
    )
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            created_dt = datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)
            break
        except ValueError as e_suppressed:
            logger.debug(f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}")

    if created_dt:
        now_dt = datetime.now(IST)
        if is_test_runner:
            elapsed_secs = (now_dt - created_dt).total_seconds()
        else:
            from market.calendar import get_trading_minutes_elapsed

            elapsed_secs = get_trading_minutes_elapsed(created_dt, now_dt, exchange=exch) * 60.0

    # 6. Trigger B: In-Flight Theta Decay & Stagnation (Option Greeks-Aware Horizon)
    is_deriv_alert = bool(
        is_option
        or getattr(alert, "option_type", None)
        or getattr(alert, "contract_symbol", None)
        or getattr(alert, "alert_type", "")
        in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "OPTIONS_MOMENTUM_BREAKOUT")
    )
    if is_deriv_alert and not is_option_sell and created_dt:
        # Detect 0DTE (Same-Day Expiry) status
        is_0dte = False
        exp_raw = getattr(alert, "expiry_date", None) or (
            alert.metrics.get("expiry_date") if isinstance(alert.metrics, dict) else None
        )
        has_future_exp = False
        if exp_raw:
            for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d%b%Y"):
                try:
                    exp_d = datetime.strptime(str(exp_raw).strip(), fmt).date()
                    if exp_d == now_dt.date():
                        is_0dte = True
                    elif exp_d > now_dt.date():
                        has_future_exp = True
                    break
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if not is_0dte and not has_future_exp:
            # A weekday/calendar guess is not evidence that this listed contract
            # expires today (holidays and contract-specific schedules matter).
            # Only explicit DTE metadata can establish same-day expiry here.
            explicit_dte = getattr(alert, "dte", None)
            is_0dte = explicit_dte == 0 or getattr(alert, "is_0dte", False)

        # Dynamic Greeks-Aware Decay Horizon
        # On 0DTE after 13:30 IST, gamma flip and rapid theta acceleration demand an 8-minute exit window.
        # On 0DTE morning/midday, compress to 10 minutes.
        # On standard weekly/monthly contracts, if underlying spot is holding structural support (VWAP/anchor),
        # grant a 35-minute runway for base consolidation to prevent premature shakeouts!
        # Only collapse to 15m if spot structure is deteriorating or unverified.
        is_afternoon_0dte = is_0dte and (
            now_dt.hour > 13 or (now_dt.hour == 13 and now_dt.minute >= 30)
        )
        spot_ref_val = float(
            getattr(alert, "effective_spot", 0.0) or getattr(alert, "underlying_spot", 0.0) or 0.0
        )
        vwap_ref_val = float(
            current_vwap
            or getattr(alert, "vwap", 0.0)
            or (alert.metrics.get("vwap", 0.0) if isinstance(alert.metrics, dict) else 0.0)
            or (alert.metrics.get("spot_vwap", 0.0) if isinstance(alert.metrics, dict) else 0.0)
            or 0.0
        )
        opt_t_upper = str(getattr(alert, "option_type", "") or "").upper()
        is_bull_opt = False if opt_t_upper == "PE" else True
        spot_struct_ok = False
        if spot_ref_val > 0 and vwap_ref_val > 0:
            spot_struct_ok = (
                (spot_ref_val >= vwap_ref_val * 0.998)
                if is_bull_opt
                else (spot_ref_val <= vwap_ref_val * 1.002)
            )

        from engine.smart_exit_policy import compute_theta_scaled_time_stop_secs

        _metrics_d = getattr(alert, "metrics", None)
        _metrics_d = _metrics_d if isinstance(_metrics_d, dict) else {}
        _is_spread_pos = bool(
            str(getattr(alert, "derivative_type", "") or "").upper() == "SPREAD"
            or "SPREAD" in str(getattr(alert, "alert_type", "") or "").upper()
        )
        _entry_f = float(entry or 0.0)
        _stop_f = float(stop or 0.0)
        _risk_pts_d = abs(_entry_f - _stop_f) if (_entry_f > 0 and _stop_f > 0) else None
        _theta_day_raw = _metrics_d.get("theta")
        _dte_raw = getattr(alert, "dte", None)
        stagnation_threshold_secs, decay_profile = compute_theta_scaled_time_stop_secs(
            is_0dte=is_0dte,
            is_afternoon_0dte=is_afternoon_0dte,
            is_spread=_is_spread_pos,
            spot_struct_ok=spot_struct_ok,
            dte_days=int(_dte_raw) if isinstance(_dte_raw, (int, float)) else None,
            theta_per_day=(
                float(_theta_day_raw) if isinstance(_theta_day_raw, (int, float)) else None
            ),
            unit_risk_pts=_risk_pts_d,
        )

        max_gain = float(getattr(alert, "max_potential_gain_pct", 0.0) or 0.0)
        pnl_stagnant = (pnl_pct <= 0.0) if is_0dte else (pnl_pct <= -2.0)

        if elapsed_secs >= stagnation_threshold_secs and pnl_stagnant and max_gain < 10.0:
            elapsed_mins = int(elapsed_secs // 60)
            extra_vwap = ""
            if (
                current_vwap
                and getattr(alert, "underlying_spot", None)
                and alert.underlying_spot < current_vwap
            ):
                extra_vwap = f" Spot ₹{alert.underlying_spot:,.1f} trapped below intraday VWAP ₹{current_vwap:,.1f}."

            # Formulate In-Flight Defined-Risk Hedge Plan (Theta Freeze Defense)
            hedge_plan = None
            try:
                plan = getattr(alert, "actionable_plan", {}) or {}
                precomputed_spread = plan.get("hedged_spread")
                if precomputed_spread:
                    hedge_plan = dict(precomputed_spread)
                    hedge_plan["hedge_type"] = "IN_FLIGHT_THETA_FREEZE"
                    hedge_plan["guidance"] = (
                        f"Sell {hedge_plan.get('short_symbol')} @ ~₹{hedge_plan.get('short_premium_est', 0):,.1f} to "
                        f"reduce theta decay by {hedge_plan.get('theta_reduction_pct', 75):.0f}% and freeze risk at ₹{hedge_plan.get('max_risk_pts', 0):,.1f}."
                    )
                else:
                    opt_type = (
                        getattr(alert, "option_type", "") or ("CE" if is_bullish else "PE")
                    ).upper()
                    strike = getattr(alert, "strike", None)
                    clean_sym = str(getattr(alert, "symbol", "")).upper()
                    step = (
                        50
                        if ("NIFTY" in clean_sym and "BANK" not in clean_sym)
                        else (100 if "BANK" in clean_sym else 50)
                    )
                    if strike and strike > 0:
                        short_strike = (strike + step) if opt_type == "CE" else (strike - step)
                        short_prem_est = round(max(1.0, current_ltp * 0.40), 1)
                        net_debit = round(max(0.1, current_ltp - short_prem_est), 1)
                        hedge_plan = {
                            "hedge_type": "IN_FLIGHT_THETA_FREEZE",
                            "action": "SELL_OTM_HEDGE",
                            "short_strike": short_strike,
                            "short_option_type": opt_type,
                            "short_symbol": f"{clean_sym} {short_strike} {opt_type}",
                            "short_premium_est": short_prem_est,
                            "net_risk_pts": net_debit,
                            "theta_reduction_pct": 75.0,
                            "guidance": (
                                f"Sell {clean_sym} {short_strike} {opt_type} @ ~₹{short_prem_est:,.1f} to "
                                f"reduce theta decay by 75% and freeze risk at ₹{net_debit:,.1f}."
                            ),
                        }
            except Exception as _e_hedge:
                logger.debug(
                    f"[evaluate_alert_in_flight_decay] Hedge plan formulation error: {_e_hedge}"
                )
                hedge_plan = None

            if is_afternoon_0dte:
                if elapsed_secs >= 900.0:
                    headline = f"⚡ {env_tag} [THETA SCRATCH BAILOUT] {alert.symbol}: Post-13:30 Stagnation Scratch ({elapsed_mins}m)"
                    summary = (
                        f"0DTE afternoon theta cliff: Position active for {elapsed_mins}m post-13:30 IST with spot stagnant (±0.15%) without reaching T1.{extra_vwap} "
                        f"DECISION: THETA_STAGNATION_SCRATCH. Scratch trade immediately at {pnl_pct:+.1f}% (-5% to -10%) to prevent terminal pin-risk premium evaporation."
                    )
                    decision_action = "THETA_STAGNATION_SCRATCH"
                    decay_profile = "THETA_STAGNATION_SCRATCH"
                else:
                    headline = f"⏳ {env_tag} IN-FLIGHT WARNING: {alert.symbol} (0DTE Theta Cliff: {elapsed_mins}m No Progress)"
                    summary = (
                        f"0DTE option position active for {elapsed_mins}m post-13:30 IST with zero momentum (P&L: {pnl_pct:+.1f}%).{extra_vwap} "
                        f"Rapid afternoon pin-risk & gamma collapse underway. "
                        f"DECISION: EXIT 0DTE OPTION IMMEDIATELY TO AVOID PIN-RISK PREMIUM EVAPORATION."
                    )
                    decision_action = "EXIT_0DTE_OPTION_IMMEDIATELY"
            elif is_0dte:
                headline = f"⏳ {env_tag} IN-FLIGHT WARNING: {alert.symbol} (0DTE Decay: {elapsed_mins}m No Progress)"
                summary = (
                    f"0DTE option position active for {elapsed_mins}m on expiry day with zero momentum (P&L: {pnl_pct:+.1f}%).{extra_vwap} "
                    f"Intraday theta decay accelerating before afternoon session. "
                    f"DECISION: SCRATCH / EXIT AT BREAKEVEN BEFORE AFTERNOON THETA ACCELERATION."
                )
                decision_action = "EXIT_0DTE_STAGNANT_OPTION"
            else:
                headline = f"⏳ {env_tag} IN-FLIGHT WARNING: {alert.symbol} (Theta Stagnation: {elapsed_mins}m No Progress)"
                summary = (
                    f"Option position active for {elapsed_mins}m without upside momentum (P&L: {pnl_pct:+.1f}%).{extra_vwap} "
                    f"Accelerating theta decay threatens capital. "
                    f"DECISION: SCRATCH / EXIT AT MARKET BEFORE THETA EROSION REACHES STOP-LOSS."
                )
                decision_action = "EXIT_STAGNANT_OPTION"

            if hedge_plan:
                summary += f" HEDGE DEFENSE: {hedge_plan['guidance']}"

            return InFlightWarningEvaluation(
                triggered=True,
                warning_type=decay_profile,
                reason=f"{decay_profile}: {elapsed_mins}m elapsed without momentum (P&L: {pnl_pct:+.1f}%).",
                coaching_decision=decision_action,
                current_ltp=current_ltp,
                entry_price=entry,
                stop_loss=stop or 0.0,
                risk_consumed_pct=round(risk_consumed_pct, 1),
                pnl_pct=round(pnl_pct, 1),
                headline=headline,
                summary=summary,
                hedge_plan=hedge_plan,
            )

    # 7. Trigger C: Institutional VWAP Band Reversion Alert (±1.0σ Band Breach)
    # Detects when underlying asset breaks below the intraday Volume-Weighted Standard Deviation floor,
    # confirming institutional order flow abandonment BEFORE nominal Stop-Loss is breached.
    # Guard: Trigger C is strictly an INTRADAY order flow check. Positional, Swing, and Multibagger
    # setups must NOT be warned or scratched by 1-minute/session VWAP fluctuations.
    alert_type_upper = str(getattr(alert, "alert_type", "")).upper()
    timeframe_upper = str(getattr(alert, "timeframe", "")).upper()
    time_horizon_upper = str(getattr(alert, "time_horizon", "")).upper()
    if (
        "MULTIBAGGER" in alert_type_upper
        or "COMPOUNDER" in alert_type_upper
        or "SWING" in timeframe_upper
        or "POSITIONAL" in timeframe_upper
        or "DAILY" in timeframe_upper
        or "WEEKLY" in timeframe_upper
        or time_horizon_upper in ("SWING", "POSITIONAL", "LONG_TERM", "MULTIBAGGER")
    ):
        return None

    spot_price = None
    if is_option:
        spot_price = getattr(alert, "underlying_spot", None) or (
            alert.metrics.get("spot") if isinstance(alert.metrics, dict) else None
        )
        if not spot_price or spot_price <= 0:
            try:
                from market.quotes import get_ltp, normalize_instrument
                from market.indices import INDEX_INSTRUMENTS

                raw_sym = str(getattr(alert, "symbol", "")).upper()
                clean_sym = (
                    raw_sym.replace("NSE:", "").replace("BSE:", "").replace("NFO:", "").strip()
                )
                lookup = INDEX_INSTRUMENTS.get(clean_sym, normalize_instrument(raw_sym))
                spot_price = get_ltp(lookup)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                )
    else:
        spot_price = current_ltp

    effective_vwap = current_vwap
    if not effective_vwap or effective_vwap <= 0:
        alert_v = float(getattr(alert, "vwap", 0.0) or 0.0)
        if alert_v > 0:
            effective_vwap = alert_v
        elif isinstance(alert.metrics, dict) and (
            alert.metrics.get("vwap") or alert.metrics.get("spot_vwap")
        ):
            try:
                effective_vwap = float(
                    alert.metrics.get("vwap") or alert.metrics.get("spot_vwap") or 0.0
                )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not effective_vwap or effective_vwap <= 0:
            try:
                from market.quotes import get_quote, normalize_instrument
                from market.indices import INDEX_INSTRUMENTS

                raw_sym = str(getattr(alert, "symbol", "")).upper()
                clean_sym = (
                    raw_sym.replace("NSE:", "").replace("BSE:", "").replace("NFO:", "").strip()
                )
                lookup = INDEX_INSTRUMENTS.get(clean_sym, normalize_instrument(raw_sym))
                q_res = get_quote([lookup])
                if q_res and getattr(q_res.get(lookup), "vwap", 0):
                    effective_vwap = float(q_res[lookup].vwap)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                )

    if spot_price and spot_price > 0 and effective_vwap and effective_vwap > 0:
        # Cross-Sanity Feed Guard:
        # Intraday VWAP for Indian indices or liquid equities cannot diverge by > 5.0%
        # from spot in normal market sessions (exchange circuit filter is 10%).
        # A divergence > 5.0% signals symbol cross-contamination or corrupted feed
        # (e.g. Midcap spot compared against FinNifty VWAP).
        divergence_ratio = abs(spot_price - effective_vwap) / effective_vwap
        if divergence_ratio > 0.05:
            logger.warning(
                f"[AlertEvaluator] Suppressed bogus VWAP band warning for {alert.symbol}: "
                f"Spot ₹{spot_price:,.2f} deviates {divergence_ratio * 100:.1f}% from VWAP ₹{effective_vwap:,.2f} (> 5% max tolerance). "
                f"Likely symbol cross-contamination or stale feed."
            )
            return None
        # Option Strike Sanity Guard:
        # If alert is an option setup with a recorded strike price, underlying spot cannot
        # diverge by > 15% from option strike (ATM/OTM setups never trade with underlying 50% away).
        if is_option:
            alert_strike = float(
                getattr(alert, "strike", 0.0)
                or (alert.metrics.get("strike") if isinstance(alert.metrics, dict) else 0.0)
                or 0.0
            )
            if alert_strike > 0:
                strike_divergence = abs(spot_price - alert_strike) / alert_strike
                if strike_divergence > 0.15:
                    logger.warning(
                        f"[AlertEvaluator] Suppressed bogus VWAP band warning for option {alert.symbol}: "
                        f"Underlying spot ₹{spot_price:,.2f} deviates {strike_divergence * 100:.1f}% from strike ₹{alert_strike:,.2f} (> 15% max tolerance). "
                        f"Likely alien feed or strike mismatch."
                    )
                    return None

        # Incubation Guard:
        # In live trading, require trade to have been active for at least 180s (3 mins) before
        # issuing a VWAP band breakdown warning, preventing trigger-happy false positives on entry spikes.
        if not is_test_runner and elapsed_secs > 0 and elapsed_secs < 180.0:
            return None

        vwap_std = 0.0
        if isinstance(alert.metrics, dict):
            vwap_std = float(
                alert.metrics.get("vwap_std") or alert.metrics.get("vwap_sigma") or 0.0
            )
        if vwap_std <= 0:
            atr_val = float(
                (alert.metrics or {}).get("atr") or (alert.metrics or {}).get("atr_14d") or 0.0
            )
            vwap_std = (atr_val * 0.50) if atr_val > 0 else (effective_vwap * 0.006)

        if is_bullish:
            lower_band = round(effective_vwap - vwap_std, 2)
            if spot_price < lower_band:
                dev_pct = round(((effective_vwap - spot_price) / effective_vwap) * 100, 2)
                headline = f"⚠️ {env_tag} IN-FLIGHT WARNING: {alert.symbol} (VWAP -1.0σ Institutional Band Breakdown)"
                summary = (
                    f"Price ₹{spot_price:,.2f} crossed below intraday VWAP -1.0σ band (₹{lower_band:,.2f}, VWAP ₹{effective_vwap:,.2f}, -{dev_pct:.1f}%). "
                    f"Institutional order flow distribution confirmed before nominal Stop-Loss (₹{stop:,.2f}) is hit. "
                    f"DECISION: SCRATCH POSITION AT MARKET OR TIGHTEN STOP TO VWAP LOWER BAND (₹{lower_band:,.2f})."
                )
                return InFlightWarningEvaluation(
                    triggered=True,
                    warning_type="VWAP_BAND_BREAKDOWN",
                    reason=f"VWAP BAND BREAKDOWN: Price ₹{spot_price:,.2f} broke below -1.0σ band (₹{lower_band:,.2f}).",
                    coaching_decision="SCRATCH_OR_TIGHTEN_TO_VWAP",
                    current_ltp=current_ltp,
                    entry_price=entry,
                    stop_loss=stop or 0.0,
                    risk_consumed_pct=round(risk_consumed_pct, 1),
                    pnl_pct=round(pnl_pct, 1),
                    headline=headline,
                    summary=summary,
                )
        else:
            upper_band = round(effective_vwap + vwap_std, 2)
            if spot_price > upper_band:
                dev_pct = round(((spot_price - effective_vwap) / effective_vwap) * 100, 2)
                headline = f"⚠️ {env_tag} IN-FLIGHT WARNING: {alert.symbol} (VWAP +1.0σ Institutional Band Breakout)"
                summary = (
                    f"Price ₹{spot_price:,.2f} surged above intraday VWAP +1.0σ band (₹{upper_band:,.2f}, VWAP ₹{effective_vwap:,.2f}, +{dev_pct:.1f}%). "
                    f"Bearish thesis invalidated by institutional buying surge before nominal Stop-Loss (₹{stop:,.2f}) is hit. "
                    f"DECISION: SCRATCH POSITION AT MARKET OR TIGHTEN STOP TO VWAP UPPER BAND (₹{upper_band:,.2f})."
                )
                return InFlightWarningEvaluation(
                    triggered=True,
                    warning_type="VWAP_BAND_BREAKDOWN",
                    reason=f"VWAP BAND BREAKOUT: Price ₹{spot_price:,.2f} broke above +1.0σ band (₹{upper_band:,.2f}).",
                    coaching_decision="SCRATCH_OR_TIGHTEN_TO_VWAP",
                    current_ltp=current_ltp,
                    entry_price=entry,
                    stop_loss=stop or 0.0,
                    risk_consumed_pct=round(risk_consumed_pct, 1),
                    pnl_pct=round(pnl_pct, 1),
                    headline=headline,
                    summary=summary,
                )

    return None
