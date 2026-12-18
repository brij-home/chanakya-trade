"""
Alert target milestone tracking, invalidation evaluation, and decisive trailing stop calculation.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from engine.alert_expiry import is_alert_option_premium_level

logger = logging.getLogger(__name__)
from config.constants import FNO_INDEX_ROOTS, IST


def evaluate_alert_invalidation(
    alert: Any,
    current_ltp: Optional[float] = None,
    current_vwap: Optional[float] = None,
) -> Optional[str]:
    """
    Evaluates if an active AutoAlert has become invalidated.
    Returns the specific invalidation reason string if invalidated, or None if still valid.
    """
    if getattr(alert, "is_invalidated", False) or getattr(alert, "stage", "") == "INVALIDATED":
        return None

    exch = (getattr(alert, "exchange", "NSE") or "NSE").upper()

    # 0. Session Cutoff & Time-Stop Horizon Invalidation
    is_test_runner = (
        (getattr(alert, "environment", "LIVE") == "TEST")
        or (not getattr(alert, "is_live", True))
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
        or ("PYTEST_CURRENT_TEST" in os.environ)
    ) and not getattr(alert, "_force_test_expiry", False)

    created_str = getattr(alert, "created_at", "")
    created_dt = None
    if created_str:
        clean_ts = created_str.replace(" IST", "").strip()[:19]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                created_dt = datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)
                break
            except ValueError as e_suppressed:
                logger.debug(
                    f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                )

    if not is_test_runner and created_dt:
        now_ist = datetime.now(IST)
        th = (getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper()

        # 0a. Hard Intraday Cutoff (15:15 IST NSE/BSE/NFO, 23:15 IST MCX; Crypto is 24x7 rolling)
        # Enforce unconditionally on all INTRADAY setups (equity & derivatives) to eliminate zombie in-flight positions.
        if th == "INTRADAY" and getattr(alert, "stage", "") not in (
            "EARLY_WARNING",
            "STALK",
            "PRIMED",
        ):
            from market.rule_schedule import (
                intraday_squareoff_cutoff,
                is_expiring_index_contract,
            )

            exch = (getattr(alert, "exchange", "NSE") or "NSE").upper()
            _seg_u = str(getattr(alert, "segment", "") or "").upper()
            _is_deriv = (
                exch in ("NFO", "BFO") or "FNO" in _seg_u or is_alert_option_premium_level(alert)
            )
            _exp_dt = None
            _raw_exp = getattr(alert, "expiry_date", None) or (
                (getattr(alert, "metrics", {}) or {}).get("expiry")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
            if _raw_exp:
                try:
                    _exp_dt = datetime.fromisoformat(str(_raw_exp).strip()[:10]).date()
                except Exception:
                    _exp_dt = None
            _is_exp_idx = bool(
                _is_deriv
                and is_expiring_index_contract(
                    str(getattr(alert, "contract_symbol", None) or getattr(alert, "symbol", "")),
                    now_ist.date(),
                    expiry_date=_exp_dt,
                )
            )
            _sq_t = intraday_squareoff_cutoff(
                now_ist.date(), is_derivative=_is_deriv, expiring_index=_is_exp_idx
            )
            cutoff_time = "23:15" if exch == "MCX" else _sq_t.strftime("%H:%M")
            cutoff_reached = False
            if exch in ("CRYPTO", "BINANCE", "DERIBIT"):
                # Crypto is 24x7; intraday alerts have a 24-hour rolling expiry window
                elapsed_sec = (now_ist - created_dt).total_seconds()
                if elapsed_sec >= 86400:
                    return "24x7 Crypto session expired (24h rolling limit reached). Trade closed."
            elif created_dt.date() < now_ist.date():
                cutoff_reached = True
            elif exch == "MCX":
                cutoff_reached = now_ist.hour > 23 or (now_ist.hour == 23 and now_ist.minute >= 15)
            else:
                cutoff_reached = now_ist.time() >= _sq_t
            if cutoff_reached:
                return f"Intraday session expired ({cutoff_time} IST cutoff reached). Trade closed."

    # 0a-2. Expired Derivative Contract / Spread Leg Guard (applies across all horizons)
    if not is_test_runner or getattr(alert, "_force_test_expiry", False):
        try:
            from engine.alert_expiry import get_expiry_metadata

            _metrics = (
                getattr(alert, "metrics", None)
                if isinstance(getattr(alert, "metrics", None), dict)
                else {}
            )
            _plan = (
                getattr(alert, "actionable_plan", None)
                if isinstance(getattr(alert, "actionable_plan", None), dict)
                else {}
            )
            _spread = (
                getattr(alert, "hedged_spread", None)
                or _plan.get("hedged_spread")
                or _metrics.get("hedged_spread")
                or {}
            )
            _candidates: list[tuple[Optional[str], Optional[str]]] = [
                (
                    getattr(alert, "expiry_date", None) or _metrics.get("expiry"),
                    getattr(alert, "contract_symbol", None),
                )
            ]
            if isinstance(_spread, dict):
                for _leg in _spread.get("legs") or []:
                    if isinstance(_leg, dict):
                        _candidates.append((_leg.get("expiry"), _leg.get("symbol")))
            _sym_base = getattr(alert, "symbol", None)
            for _exp_s, _csym in _candidates:
                if not _exp_s and not _csym:
                    continue
                _meta = get_expiry_metadata(_exp_s, symbol=_sym_base, contract_symbol=_csym)
                _dte = _meta.get("dte")
                if _dte is not None and int(_dte) < 0:
                    return f"Derivative contract expired ({_meta.get('raw_date') or _csym or _exp_s}). Trade closed."
        except Exception as e_exp_chk:
            logger.debug(f"[engine.alert_evaluator] Contract expiry guard note: {e_exp_chk}")

    is_option = is_alert_option_premium_level(alert)

    session_low: Optional[float] = None
    session_high: Optional[float] = None

    # Determine current LTP if not provided
    if current_ltp is None:
        lookup_sym = ""
        try:
            from market.quotes import get_quote, get_ltp

            if is_option:
                lookup_sym = getattr(alert, "contract_symbol", None) or (
                    f"{alert.exchange}:{alert.symbol}" if ":" not in alert.symbol else alert.symbol
                )
            else:
                lookup_sym = (
                    f"{alert.exchange}:{alert.symbol}" if ":" not in alert.symbol else alert.symbol
                )
            q = get_quote(lookup_sym)
            q_obj = q.get(lookup_sym) or (list(q.values())[0] if q else None)
            if q_obj:
                current_ltp = getattr(q_obj, "last_price", None) or getattr(q_obj, "price", None)
                session_low = getattr(q_obj, "low", None)
                session_high = getattr(q_obj, "high", None)
            else:
                current_ltp = get_ltp(lookup_sym)
        except Exception:
            try:
                from market.quotes import get_ltp

                current_ltp = get_ltp(lookup_sym) if lookup_sym else None
            except Exception:
                current_ltp = None

    if current_ltp is None or current_ltp <= 0:
        return None  # Cannot evaluate without live price quote

    # Check Market Hours: outside active market hours and weekends, static closing quotes cannot trigger live stop losses
    if not is_test_runner and not getattr(alert, "_force_test_expiry", False):
        try:
            from market.calendar import is_market_open

            if not is_market_open(exch):
                return None
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}")

    # 0b. Time-Stop for unignited EARLY_WARNING setups (Requires live market quote due diligence)
    if (
        (not is_test_runner or getattr(alert, "_force_test_expiry", False))
        and created_dt
        and getattr(alert, "stage", "") in ("EARLY_WARNING", "STALK", "PRIMED")
    ):
        now_ist = datetime.now(IST)
        elapsed_sec = (now_ist - created_dt).total_seconds()
        th = (getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper()
        if th == "INTRADAY":
            default_ttl = 3600
        elif th == "SWING_SHORT":
            default_ttl = 86400 * 10
        elif th in ("SWING_MID", "SWING"):
            default_ttl = 86400 * 25
        elif th == "POSITIONAL":
            default_ttl = 86400 * 60
        elif th in ("MULTIBAGGER", "LONG_TERM"):
            default_ttl = 86400 * 180
        else:
            default_ttl = 86400 * 14
        ttl_sec = getattr(alert, "ttl_seconds", None) or default_ttl

        if elapsed_sec >= ttl_sec:
            # Due Diligence: Verify whether the setup actually triggered or hit targets during the session
            trigger_p = float(
                getattr(alert, "trigger_level", 0.0) or getattr(alert, "entry_price", 0.0) or 0.0
            )
            target_1_p = float(
                getattr(alert, "target_1", 0.0) or getattr(alert, "target_level", 0.0) or 0.0
            )

            act = str((getattr(alert, "actionable_plan", None) or {}).get("action", "")).upper()
            is_opt_sell = act in ("SELL", "WRITE", "SHORT")
            if is_option:
                is_payoff_up = not is_opt_sell
            else:
                is_payoff_up = (alert.direction or "BULLISH").upper() == "BULLISH"

            # Check if setup triggered or hit targets
            triggered = False
            if trigger_p > 0:
                if is_payoff_up:
                    triggered = (current_ltp >= trigger_p) or (
                        session_high is not None and session_high >= trigger_p
                    )
                else:
                    triggered = (current_ltp <= trigger_p) or (
                        session_low is not None and session_low <= trigger_p
                    )

            target_hit = False
            if target_1_p > 0:
                if is_payoff_up:
                    target_hit = (current_ltp >= target_1_p) or (
                        session_high is not None and session_high >= target_1_p
                    )
                else:
                    target_hit = (current_ltp <= target_1_p) or (
                        session_low is not None and session_low <= target_1_p
                    )

            if triggered or target_hit:
                logger.info(
                    f"[AlertEvaluator] Prevented false Time-Stop expiry for {alert.symbol} ({alert.alert_id}): "
                    f"Setup triggered (LTP={current_ltp}, High={session_high}, Low={session_low}, Trigger={trigger_p}, T1={target_1_p}). "
                    f"Allowing tracking engine to advance stage."
                )
                return None

            days = int(ttl_sec / 86400)
            mins = int(ttl_sec / 60)
            dur_str = f"{days}-day" if days >= 1 else f"{mins}-minute"
            return f"Time-Stop expired: Setup did not trigger within {dur_str} momentum window."

    # 0c. Velocity Stagnation Time-Stop for Intraday Option Campaigns
    # If an intraday option setup has been active for >= 45m without reaching +0.5R (+12%),
    # and momentum/volume has dried up with LTP at or below entry, exit at scratch before theta collapse.
    if (
        (not is_test_runner or getattr(alert, "_force_test_expiry", False))
        and is_option
        and created_dt
        and (getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper() == "INTRADAY"
        and (
            getattr(alert, "has_triggered", False)
            or getattr(alert, "stage", "") in ("IGNITED", "TRIGGERED", "OPEN", "ACTIVE", "TRAILING")
        )
    ):
        now_ist = datetime.now(IST)
        elapsed_sec = (now_ist - created_dt).total_seconds()
        has_hit_any_target = bool(
            any(
                m in (getattr(alert, "achieved_milestones", []) or [])
                for m in (
                    "T0_5_ACHIEVED",
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "BREAKEVEN_LOCKED",
                )
            )
            or getattr(alert, "target_status", "")
            in (
                "T0_5_ACHIEVED",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "TARGET_ACHIEVED",
                "BREAKEVEN_LOCKED",
            )
        )
        if elapsed_sec >= 1800 and not has_hit_any_target:
            ref_entry = float(
                getattr(alert, "initial_entry_premium", None)
                or getattr(alert, "entry_price", None)
                or getattr(alert, "option_premium", None)
                or getattr(alert, "trigger_level", None)
                or 0.0
            )
            sl_level = float(getattr(alert, "stop_loss", 0.0) or 0.0)
            from engine.alert_expiry import is_option_seller

            is_opt_sell = is_option_seller(alert)

            # Invariant: If stop-loss is breached or drawdown exceeds 15%, do NOT intercept as a stagnation scratch!
            # Allow Section 1 (Stop-Loss Invalidation) to execute the proper structural SL exit.
            is_sl_breached = (
                (
                    (current_ltp <= sl_level)
                    if not is_opt_sell
                    else (current_ltp >= sl_level and sl_level > 0)
                )
                if sl_level > 0
                else False
            )
            is_deep_drawdown = (
                (ref_entry > 0 and ((ref_entry - current_ltp) / ref_entry) >= 0.15)
                if not is_opt_sell
                else False
            )

            if not is_sl_breached and not is_deep_drawdown:
                if ref_entry > 0 and current_ltp <= (ref_entry * 1.02):
                    metrics_d = getattr(alert, "metrics", None)
                    if not isinstance(metrics_d, dict):
                        metrics_d = {}
                        try:
                            alert.metrics = metrics_d
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    prev_peak = metrics_d.get("high_since_entry")
                    try:
                        prev_peak_f = float(prev_peak) if prev_peak is not None else 0.0
                    except (TypeError, ValueError):
                        prev_peak_f = 0.0
                    # Track peak strictly after entry (never confuse an earlier morning session_high with post-entry gain)
                    peak_high = max(prev_peak_f, float(current_ltp), float(ref_entry))
                    try:
                        metrics_d["high_since_entry"] = round(peak_high, 2)
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                        )
                    max_gain_pct = (
                        ((peak_high - ref_entry) / ref_entry) * 100.0 if ref_entry > 0 else 0.0
                    )
                    if max_gain_pct < 12.0:
                        rvol = float((getattr(alert, "metrics", {}) or {}).get("rvol", 1.0) or 1.0)
                        drawdown_pct = ((ref_entry - current_ltp) / ref_entry) * 100.0
                        # Adaptive Time-Stop:
                        # 1. Fast cut at 30m+ if fading >= 8% on dead volume (rvol < 0.75)
                        # 2. Grace extension to 75m in morning (<13:00 IST) if rvol >= 1.25 and drawdown <= 4%
                        # 3. Standard 45m check otherwise
                        is_dead_fade = not is_opt_sell and drawdown_pct >= 8.0 and rvol < 0.75
                        is_morning_healthy_coil = (
                            now_ist.hour < 13
                            and rvol >= 1.25
                            and drawdown_pct <= 4.0
                            and elapsed_sec < 4500
                        )
                        if (is_dead_fade or elapsed_sec >= 2700) and not is_morning_healthy_coil:
                            is_afternoon_decay = (
                                now_ist.hour >= 13
                                or elapsed_sec >= 3600
                                or rvol < 0.90
                                or is_dead_fade
                            )
                            if is_afternoon_decay:
                                mins_stalled = int(elapsed_sec / 60)
                                exit_mode_desc = (
                                    f"near scratch level ₹{current_ltp:.1f}"
                                    if abs(drawdown_pct) <= 3.0
                                    else f"at early cut CMP ₹{current_ltp:.1f} (-{drawdown_pct:.1f}%)"
                                )
                                return (
                                    f"Velocity Stagnation Time-Stop: Option momentum stalled for {mins_stalled}m "
                                    f"without reaching +0.5R expansion. Exited {exit_mode_desc} to prevent theta decay."
                                )

    # 1. Stop-Loss Invalidation
    if alert.stop_loss and alert.stop_loss > 0:
        if is_option:
            # Check if option writing / selling position:
            from engine.alert_expiry import is_option_seller

            is_option_sell = is_option_seller(alert)

            if is_option_sell:
                # Option writing / selling (Short CE / Short PE):
                # Stop-loss is above entry. Breached IF AND ONLY IF premium surges above SL + noise margin.
                opt_noise_margin = (
                    max(0.10, min(1.0, alert.stop_loss * 0.025)) if alert.stop_loss > 0 else 0.10
                )
                if current_ltp > (alert.stop_loss + opt_noise_margin):
                    opt_desc = (
                        "Call"
                        if (alert.option_type == "CE" or alert.direction == "BULLISH")
                        else "Put"
                    )
                    return (
                        f"Option premium surged to ₹{current_ltp:.1f} "
                        f"(breached stop-loss ₹{alert.stop_loss:.1f}). {opt_desc} writing thesis invalidated."
                    )
            else:
                # Option buying (Long CE / Long PE):
                # Guard against inverted/corrupted SL in incoming alert:
                ref_entry = (
                    (
                        alert.trigger_level
                        if is_alert_option_premium_level(alert) and alert.trigger_level
                        else None
                    )
                    or getattr(alert, "entry_price", None)
                    or alert.option_premium
                    or alert.ltp
                    or 0.0
                )
                has_ratcheted_sl = (
                    getattr(alert, "target_status", "")
                    in (
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "RUNNER_CLOSED",
                        "FINAL_TARGET",
                        "TARGET_ACHIEVED",
                        "DE_RISK_0_5R",
                        "BREAKEVEN_LOCKED",
                    )
                    or any(
                        m in (getattr(alert, "achieved_milestones", None) or [])
                        for m in ("T1_ACHIEVED", "DE_RISK_0_5R", "BREAKEVEN_LOCKED")
                    )
                    or getattr(alert, "stage", "")
                    in (
                        "TARGET_1",
                        "T1_ACHIEVED",
                        "TARGET_2",
                        "RUNNER_EXIT",
                        "FINAL_TARGET",
                        "TARGET_ACHIEVED",
                        "DE_RISK_0_5R",
                        "BREAKEVEN_LOCKED",
                    )
                    or getattr(alert, "should_trail", False)
                    or (
                        getattr(alert, "initial_stop_loss", None) is not None
                        and alert.stop_loss
                        and alert.stop_loss > alert.initial_stop_loss + 0.05
                    )
                )
                if (
                    not has_ratcheted_sl
                    and alert.stop_loss
                    and ref_entry > 0
                    and alert.stop_loss >= ref_entry
                ):
                    logger.warning(
                        f"[AlertEvaluator] Inverted stop-loss detected for {alert.symbol} ({alert.alert_id}): "
                        f"SL ₹{alert.stop_loss:.2f} >= Entry ₹{ref_entry:.2f}. Suppressing invalidation."
                    )
                    return None

                # Evaluate Synthetic Spot-Anchored Stop Loss Engine
                try:
                    from engine.synthetic_sl import evaluate_synthetic_spot_sl

                    synth_eval = evaluate_synthetic_spot_sl(alert, current_option_ltp=current_ltp)
                    if synth_eval.is_freak_wick_shielded:
                        # Underlying structure is completely intact! Suppress premature stop-out from freak option wick.
                        return None
                    if synth_eval.is_invalidated and synth_eval.rejection_reason:
                        return synth_eval.rejection_reason
                except Exception as e_synth:
                    logger.debug(
                        f"[AlertEvaluator] Synthetic SL check bypassed for {alert.symbol}: {e_synth}"
                    )

                # Resolve genuine milestone progression (T1+ vs Cost-BE vs sub-BE risk compression)
                has_hit_t1_plus = bool(
                    any(
                        m in (getattr(alert, "achieved_milestones", []) or [])
                        for m in (
                            "T1_ACHIEVED",
                            "T2_ACHIEVED",
                            "T3_ACHIEVED",
                            "TARGET_ACHIEVED",
                        )
                    )
                    or getattr(alert, "target_status", "")
                    in (
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "FINAL_TARGET",
                        "TARGET_ACHIEVED",
                        "RUNNER_CLOSED",
                    )
                    or getattr(alert, "stage", "")
                    in (
                        "TARGET_1",
                        "T1_ACHIEVED",
                        "TARGET_2",
                        "FINAL_TARGET",
                        "TARGET_ACHIEVED",
                    )
                )
                has_hit_target = bool(
                    has_hit_t1_plus
                    or any(
                        m in (getattr(alert, "achieved_milestones", []) or [])
                        for m in (
                            "T0_5_ACHIEVED",
                            "BREAKEVEN_LOCKED",
                        )
                    )
                    or getattr(alert, "target_status", "")
                    in (
                        "T0_5_ACHIEVED",
                        "BREAKEVEN_LOCKED",
                    )
                    or getattr(alert, "stage", "")
                    in (
                        "T0_5_ACHIEVED",
                        "BREAKEVEN_LOCKED",
                    )
                )
                has_hit_breakeven_milestone = bool(has_hit_t1_plus or has_hit_target)
                opt_entry = float(
                    ref_entry
                    or getattr(alert, "entry_price", None)
                    or getattr(alert, "option_premium", None)
                    or getattr(alert, "ltp", 0.0)
                    or 0.0
                )
                # Strict Trailing Breakeven Gate: If T1 was achieved, the ratcheted stop
                # MUST be >= opt_entry (breakeven). Enforce breakeven floor before checking stop breach!
                if has_hit_breakeven_milestone and opt_entry > 0 and alert.stop_loss < opt_entry:
                    logger.info(
                        f"[AlertEvaluator] Enforcing breakeven floor for option {getattr(alert, 'symbol', '')} "
                        f"({getattr(alert, 'alert_id', '')}): T1 achieved, ratcheting stop_loss from {alert.stop_loss:.2f} "
                        f"to breakeven entry {opt_entry:.2f}."
                    )
                    alert.stop_loss = opt_entry

                init_sl_val = getattr(alert, "initial_stop_loss", None)
                is_ratcheted = (
                    (opt_entry > 0 and alert.stop_loss >= opt_entry - 0.5)
                    or (init_sl_val is not None and alert.stop_loss > init_sl_val + 0.05)
                    or has_hit_target
                )

                # The stop-loss on the option premium is breached IF AND ONLY IF premium drops below SL - noise margin.
                opt_noise_margin = (
                    max(0.10, min(1.0, alert.stop_loss * 0.025)) if alert.stop_loss > 0 else 0.10
                )
                if current_ltp < (alert.stop_loss - opt_noise_margin):
                    opt_desc = (
                        "Call"
                        if (alert.option_type == "CE" or alert.direction == "BULLISH")
                        else "Put"
                    )
                    if is_ratcheted:
                        init_sl_str = (
                            f" · original initial SL was ₹{init_sl_val:,.1f}" if init_sl_val else ""
                        )
                        # Honest Runner P&L Badge: determine whether exit is genuine profit,
                        # scratch/breakeven, or a loss (tightened risk curtailed loss before initial SL).
                        runner_pnl = current_ltp - opt_entry if opt_entry > 0 else None
                        if runner_pnl is not None and runner_pnl >= -0.5:
                            # LTP is at or above entry (profit or true scratch/breakeven)
                            if runner_pnl > 0.5:
                                tgt_note = (
                                    "Target profit secured; runner also closed in profit."
                                    if has_hit_t1_plus
                                    else "Profit secured."
                                )
                                prefix_lbl = "Trailing runner stop"
                            else:
                                tgt_note = (
                                    "T1 profit banked earlier; runner stopped at scratch/breakeven."
                                    if has_hit_t1_plus
                                    else "Runner stopped out at scratch/breakeven (capital protected)."
                                )
                                prefix_lbl = "Trailing breakeven stop"
                        elif has_hit_t1_plus:
                            tgt_note = "T1 profit banked earlier; runner closed below breakeven."
                            prefix_lbl = "Trailing runner stop"
                        elif alert.stop_loss >= opt_entry - 0.5:
                            tgt_note = "Stopped out at breakeven (capital protected)."
                            prefix_lbl = "Trailing breakeven stop"
                        else:
                            tgt_note = "Protective stop triggered (tightened risk curtailed loss before initial SL)."
                            prefix_lbl = "Protective stop-loss"
                        return (
                            f"{prefix_lbl} triggered at ₹{current_ltp:.1f} "
                            f"(breached stop ₹{alert.stop_loss:.1f}{init_sl_str}). {opt_desc} {tgt_note}"
                        )
                    if not getattr(alert, "has_triggered", True) and getattr(
                        alert, "stage", ""
                    ) in (
                        "STALK",
                        "EARLY_WARNING",
                        "PRIMED",
                    ):
                        return (
                            f"Setup invalidated prior to trigger: Option premium dropped to ₹{current_ltp:.1f} "
                            f"(breached stop-loss ₹{alert.stop_loss:.1f}) before trigger was reached. Trade was never entered. {opt_desc} gamma thesis invalidated."
                        )
                    return (
                        f"Option premium collapsed to ₹{current_ltp:.1f} "
                        f"(breached stop-loss ₹{alert.stop_loss:.1f}). {opt_desc} gamma thesis invalidated."
                    )
        else:
            # Non-option instruments (Equities / Futures / Crypto)
            curr_sym = "$" if exch in ("CRYPTO", "BINANCE", "DERIBIT") else "₹"
            if exch in ("CRYPTO", "BINANCE", "DERIBIT"):
                # Tight, institutional noise margin for crypto assets
                vol_noise_margin = (
                    max(0.01, min(1.0, alert.stop_loss * 0.0001)) if alert.stop_loss > 0 else 0.01
                )
            else:
                # Dynamic Volatility Noise Margin (0.15x ATR or 0.25% floor)
                # Prevents premature panic invalidations on single-tick 10-paise / sub-cent micro-chop.
                atr_val = 0.0
                if alert.metrics and isinstance(alert.metrics, dict):
                    atr_val = float(alert.metrics.get("atr_14d") or alert.metrics.get("atr") or 0.0)
                if atr_val <= 0 and alert.stop_loss > 0:
                    atr_val = alert.stop_loss * 0.012

                vol_noise_margin = (
                    max(0.05, min(alert.stop_loss * 0.003, 0.15 * atr_val))
                    if alert.stop_loss > 0
                    else 0.10
                )

            has_hit_target = bool(
                any(
                    m in (getattr(alert, "achieved_milestones", []) or [])
                    for m in (
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "T3_ACHIEVED",
                        "TARGET_ACHIEVED",
                        "T0_5_ACHIEVED",
                        "BREAKEVEN_LOCKED",
                        "DE_RISK_0_5R",
                    )
                )
                or getattr(alert, "target_status", "")
                in (
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "FINAL_TARGET",
                    "TARGET_ACHIEVED",
                    "T0_5_ACHIEVED",
                    "BREAKEVEN_LOCKED",
                    "RUNNER_CLOSED",
                )
                or getattr(alert, "stage", "")
                in (
                    "TARGET_1",
                    "T1_ACHIEVED",
                    "TARGET_2",
                    "FINAL_TARGET",
                    "TARGET_ACHIEVED",
                    "T0_5_ACHIEVED",
                    "BREAKEVEN_LOCKED",
                    "RUNNER_EXIT",
                )
            )
            has_hit_breakeven_milestone = bool(
                any(
                    m in (getattr(alert, "achieved_milestones", []) or [])
                    for m in (
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "T3_ACHIEVED",
                        "TARGET_ACHIEVED",
                        "BREAKEVEN_LOCKED",
                    )
                )
                or getattr(alert, "target_status", "")
                in (
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "FINAL_TARGET",
                    "TARGET_ACHIEVED",
                    "BREAKEVEN_LOCKED",
                    "RUNNER_CLOSED",
                )
                or getattr(alert, "stage", "")
                in (
                    "TARGET_1",
                    "T1_ACHIEVED",
                    "TARGET_2",
                    "FINAL_TARGET",
                    "TARGET_ACHIEVED",
                    "BREAKEVEN_LOCKED",
                    "RUNNER_EXIT",
                )
            )
            init_sl_val = getattr(alert, "initial_stop_loss", None)
            from engine.alert_expiry import is_option_seller

            is_neutral_or_seller = (alert.direction == "NEUTRAL") or is_option_seller(alert)

            if is_neutral_or_seller:
                ref_entry = (
                    getattr(alert, "entry_price", None)
                    or alert.trigger_level
                    or (init_sl_val if init_sl_val else 0.0)
                )
                if alert.stop_loss and alert.stop_loss > 0:
                    if ref_entry > 0 and alert.stop_loss >= ref_entry:
                        # Upper range stop boundary breached
                        if current_ltp > (alert.stop_loss + vol_noise_margin):
                            return (
                                f"Price surged to {curr_sym}{current_ltp:,.1f} "
                                f"(breached upper boundary {curr_sym}{alert.stop_loss:,.1f}). Neutral thesis invalidated."
                            )
                    elif ref_entry > 0 and alert.stop_loss < ref_entry:
                        # Lower range stop boundary breached
                        if current_ltp < (alert.stop_loss - vol_noise_margin):
                            return (
                                f"Price dropped to {curr_sym}{current_ltp:,.1f} "
                                f"(breached lower boundary {curr_sym}{alert.stop_loss:,.1f}). Neutral thesis invalidated."
                            )
            elif alert.direction == "BEARISH":
                # For short positions, stop loss is moved downward below entry
                ref_entry = (
                    getattr(alert, "entry_price", None)
                    or alert.trigger_level
                    or (init_sl_val * 0.95 if init_sl_val else 0.0)
                )
                is_ratcheted = (ref_entry > 0 and alert.stop_loss < ref_entry) or (
                    init_sl_val is not None and alert.stop_loss < init_sl_val - 0.05
                )
                # Strict Trailing Breakeven Gate (BEARISH): If T1 was achieved, the ratcheted
                # stop MUST be <= ref_entry (breakeven for shorts). Enforce breakeven floor.
                if has_hit_breakeven_milestone and ref_entry > 0 and alert.stop_loss > ref_entry:
                    logger.info(
                        f"[AlertEvaluator] Enforcing breakeven floor (BEARISH) for {getattr(alert, 'symbol', '')} "
                        f"({getattr(alert, 'alert_id', '')}): T1 achieved, ratcheting stop_loss from {alert.stop_loss:.2f} "
                        f"to breakeven entry {ref_entry:.2f}."
                    )
                    alert.stop_loss = ref_entry
                    is_ratcheted = True

                baseline_p = ref_entry
                if (
                    not is_ratcheted
                    and alert.stop_loss
                    and baseline_p > 0
                    and alert.stop_loss <= baseline_p
                ):
                    logger.warning(
                        f"[AlertEvaluator] Inverted stop-loss detected for {alert.symbol} ({alert.alert_id}): "
                        f"SL {curr_sym}{alert.stop_loss:.2f} <= Baseline {curr_sym}{baseline_p:.2f}. Suppressing invalidation."
                    )
                    return None

                if current_ltp > (alert.stop_loss + vol_noise_margin):
                    if is_ratcheted:
                        init_sl_str = (
                            f" · original initial SL was {curr_sym}{init_sl_val:,.1f}"
                            if init_sl_val
                            else ""
                        )
                        # Honest Runner P&L Badge for BEARISH: runner exit pnl = entry - current_ltp
                        runner_pnl = (ref_entry - current_ltp) if ref_entry > 0 else None
                        if runner_pnl is not None and runner_pnl > 0:
                            tgt_note = (
                                "Target 1 profit secured; runner also closed in profit."
                                if has_hit_target
                                else "Profit secured."
                            )
                        elif has_hit_target:
                            tgt_note = (
                                "T1 profit banked earlier; runner stopped at scratch/breakeven."
                            )
                        else:
                            tgt_note = "Runner stopped out (capital returned)."
                        return (
                            f"Trailing runner stop triggered at {curr_sym}{current_ltp:,.1f} "
                            f"(breached ratcheted stop {curr_sym}{alert.stop_loss:,.1f}{init_sl_str}). {tgt_note}"
                        )
                    if has_hit_target:
                        return (
                            f"Stop triggered at {curr_sym}{current_ltp:,.1f} "
                            f"(breached stop-loss {curr_sym}{alert.stop_loss:,.1f}). Target 1 profit was banked; runner closed."
                        )
                    if not getattr(alert, "has_triggered", True) and getattr(
                        alert, "stage", ""
                    ) in (
                        "STALK",
                        "EARLY_WARNING",
                        "PRIMED",
                    ):
                        return (
                            f"Setup invalidated prior to trigger: Price surged to {curr_sym}{current_ltp:,.1f} "
                            f"(breached stop-loss {curr_sym}{alert.stop_loss:,.1f}) before trigger was reached. Trade was never entered. Bearish thesis invalidated."
                        )
                    return (
                        f"Price surged to {curr_sym}{current_ltp:,.1f} "
                        f"(breached stop-loss {curr_sym}{alert.stop_loss:,.1f}). Bearish thesis invalidated."
                    )
            else:
                # Bullish / Neutral long positions: stop loss moved upward above entry
                # Use initial_stop_loss to derive original entry proxy; alert.ltp is the
                # LIVE ticker (not entry) and must NOT be used as entry reference here.
                ref_entry = (
                    getattr(alert, "entry_price", None)
                    or alert.trigger_level
                    or (init_sl_val * 1.05 if init_sl_val else 0.0)
                )
                is_ratcheted = (
                    init_sl_val is not None and alert.stop_loss > init_sl_val + 0.05
                ) or has_hit_target
                # Strict Trailing Breakeven Gate (BULLISH): Once T1 is achieved, the ratcheted
                # stop MUST be >= entry_price (breakeven). Enforce breakeven floor.
                if has_hit_breakeven_milestone and ref_entry > 0 and alert.stop_loss < ref_entry:
                    logger.info(
                        f"[AlertEvaluator] Enforcing breakeven floor (BULLISH) for {getattr(alert, 'symbol', '')} "
                        f"({getattr(alert, 'alert_id', '')}): T1 achieved, ratcheting stop_loss from {alert.stop_loss:.2f} "
                        f"to breakeven entry {ref_entry:.2f}."
                    )
                    alert.stop_loss = ref_entry
                    is_ratcheted = True

                baseline_p = ref_entry
                if (
                    not is_ratcheted
                    and alert.stop_loss
                    and baseline_p > 0
                    and alert.stop_loss >= baseline_p
                ):
                    logger.warning(
                        f"[AlertEvaluator] Inverted stop-loss detected for {alert.symbol} ({alert.alert_id}): "
                        f"SL {curr_sym}{alert.stop_loss:.2f} >= Baseline {curr_sym}{baseline_p:.2f}. Suppressing invalidation."
                    )
                    return None

                if current_ltp < (alert.stop_loss - vol_noise_margin):
                    if is_ratcheted:
                        init_sl_str = (
                            f" · original initial SL was {curr_sym}{init_sl_val:,.1f}"
                            if init_sl_val
                            else ""
                        )
                        # Honest Runner P&L Badge for BULLISH: runner exit pnl = current_ltp - entry
                        # entry is best approximated by trigger_level or initial_sl * 1.05
                        runner_pnl = (current_ltp - ref_entry) if ref_entry > 0 else None
                        if runner_pnl is not None and runner_pnl > 0:
                            tgt_note = (
                                "Target 1 profit secured; runner also closed in profit."
                                if has_hit_target
                                else "Profit secured."
                            )
                        elif has_hit_target:
                            tgt_note = (
                                "T1 profit banked earlier; runner stopped at scratch/breakeven."
                            )
                        else:
                            tgt_note = "Runner stopped out (capital returned)."
                        return (
                            f"Trailing runner stop triggered at {curr_sym}{current_ltp:,.1f} "
                            f"(breached ratcheted stop {curr_sym}{alert.stop_loss:,.1f}{init_sl_str}). {tgt_note}"
                        )
                    if has_hit_target:
                        return (
                            f"Stop triggered at {curr_sym}{current_ltp:,.1f} "
                            f"(breached stop-loss {curr_sym}{alert.stop_loss:,.1f}). Target 1 profit was banked; runner closed."
                        )
                    if not getattr(alert, "has_triggered", True) and getattr(
                        alert, "stage", ""
                    ) in (
                        "STALK",
                        "EARLY_WARNING",
                        "PRIMED",
                    ):
                        return (
                            f"Setup invalidated prior to trigger: Price dropped to {curr_sym}{current_ltp:,.1f} "
                            f"(breached stop-loss {curr_sym}{alert.stop_loss:,.1f}) before trigger was reached. Trade was never entered. Bullish thesis invalidated."
                        )
                    return (
                        f"Price dropped to {curr_sym}{current_ltp:,.1f} "
                        f"(breached stop-loss {curr_sym}{alert.stop_loss:,.1f}). Bullish thesis invalidated."
                    )

    # 2. Detector-Specific Structural Breakdown
    if alert.alert_type == "SQUEEZE_BREAKOUT":
        if alert.trigger_level > 0 and current_ltp < (alert.trigger_level * 0.965):
            retreat_pct = round(
                ((alert.trigger_level - current_ltp) / alert.trigger_level) * 100, 1
            )
            return (
                f"Price retreated {retreat_pct}% below breakout pivot ₹{alert.trigger_level:,.1f} "
                f"(LTP ₹{current_ltp:,.1f}). Squeeze compression lost momentum."
            )
        sma20 = alert.metrics.get("sma20") if alert.metrics else None
        if sma20:
            # Add dynamic noise margin (minimum 0.08% or 0.20 pts) to prevent single-tick 20-paise invalidations on indices
            sma_noise_margin = max(0.20, sma20 * 0.0008)
            if current_ltp < (sma20 - sma_noise_margin):
                return f"Price broke down below 20-SMA base support ₹{sma20:,.1f} (LTP ₹{current_ltp:,.1f}). Squeeze invalidated."

    elif alert.alert_type == "CIRCUIT_WARNING":
        upper_circuit = alert.trigger_level or (
            alert.metrics.get("upper_circuit", 0.0) if alert.metrics else 0.0
        )
        if upper_circuit > 0:
            dist_to_uc = ((upper_circuit - current_ltp) / upper_circuit) * 100.0
            if dist_to_uc > 3.0:
                return (
                    f"Price backed off {dist_to_uc:.1f}% from upper circuit ceiling ₹{upper_circuit:,.1f} "
                    f"(LTP ₹{current_ltp:,.1f}). Circuit lock threat subsided."
                )

    elif alert.alert_type == "GAMMA_BLAST":
        # Ensure underlying spot price is used for VWAP comparison, not option premium
        underlying_price = None
        if is_option:
            underlying_price = getattr(alert, "underlying_spot", None) or (
                alert.metrics.get("spot") if alert.metrics else None
            )
            if not underlying_price or underlying_price <= 0:
                try:
                    from market.quotes import get_ltp, normalize_instrument

                    underlying_price = get_ltp(normalize_instrument(alert.symbol))
                except Exception:
                    underlying_price = None
        else:
            underlying_price = current_ltp

        if underlying_price and underlying_price > 0 and current_vwap and current_vwap > 0:
            if alert.direction == "BULLISH" and underlying_price < (current_vwap * 0.992):
                return (
                    f"Underlying broke below intraday VWAP ₹{current_vwap:,.1f} "
                    f"(Spot ₹{underlying_price:,.1f}). Long gamma setup invalidated."
                )
            elif alert.direction == "BEARISH" and underlying_price > (current_vwap * 1.008):
                return (
                    f"Underlying reclaimed above intraday VWAP ₹{current_vwap:,.1f} "
                    f"(Spot ₹{underlying_price:,.1f}). Short gamma setup invalidated."
                )

    return None


@dataclass
class TargetTrailingEvaluation:
    new_milestone: Optional[str] = (
        None  # "T1_ACHIEVED" | "TARGET_ACHIEVED" | "TRAILING_UPDATE" | None
    )
    target_status: str = "PENDING"
    should_trail: bool = False
    trailing_decision: str = "DO_NOT_TRAIL_HOLD_STOP"
    recommended_stop: float = 0.0
    trailing_rationale: str = ""
    locked_profit_pts: float = 0.0
    locked_profit_pct: float = 0.0
    r_multiple: float = 0.0
    pnl_pct: float = 0.0
    is_superperforming: bool = False
    strike_roll_recommendation: Optional[dict[str, Any]] = None
    should_roll_strike: bool = False
    is_risk_compression: bool = False
    risk_reduction_pct: float = 0.0
    recommended_spot_stop: Optional[float] = None
    target_level: Optional[float] = None

    @property
    def new_stop_loss(self) -> float:
        return self.recommended_stop

    @property
    def is_t0_5_hit(self) -> bool:
        return self.new_milestone == "T0_5_ACHIEVED"

    @property
    def is_t1_hit(self) -> bool:
        return self.new_milestone == "T1_ACHIEVED"

    @property
    def is_t2_hit(self) -> bool:
        return self.new_milestone == "T2_ACHIEVED"

    @property
    def is_target_hit(self) -> bool:
        return self.new_milestone in ("TARGET_ACHIEVED", "FINAL_ACHIEVED")

    @property
    def trailing_ratcheted(self) -> bool:
        return (
            self.new_milestone
            in (
                "TRAILING_UPDATE",
                "DE_RISK_0_5R",
                "BREAKEVEN_LOCKED",
                "TRAIL_POST_SWEEP",
                "COMPRESS_STALL_RISK",
                "TIME_STOP_SCRATCH",
            )
            or self.should_trail
        )

    @property
    def new_trailing_stop(self) -> float:
        return self.recommended_stop

    @property
    def action_decision(self) -> str:
        return self.trailing_decision

    @property
    def rationale(self) -> str:
        return self.trailing_rationale


def calculate_strike_roll_recommendation(
    alert: Any,
    current_ltp: float,
    pnl_pct: float,
    is_bullish: bool,
) -> Optional[dict[str, Any]]:
    """
    Computes institutional strike roll / revolve recommendation for active options.
    Delegates to engine.strike_revolver.evaluate_strike_revolving to guarantee:
      1. Gamma & convexity reset (Delta 0.72+ -> ATM Delta ~0.50).
      2. Extraction of locked profits with 100% risk-free compounding.
      3. Strict bid-ask spread liquidity gating (<=3.0%).
      4. 0DTE afternoon rollover protection.
    """
    try:
        from engine.strike_revolver import evaluate_strike_revolving

        advisory = evaluate_strike_revolving(
            alert=alert,
            current_ltp=current_ltp,
            pnl_pct=pnl_pct,
            is_bullish=is_bullish,
        )
        if advisory:
            res_dict = advisory.to_dict()
            if hasattr(alert, "revolve_advisory"):
                setattr(alert, "revolve_advisory", res_dict)
            if hasattr(alert, "strike_roll_recommendation"):
                setattr(alert, "strike_roll_recommendation", res_dict)
            return res_dict
    except Exception as e:
        logger.warning(f"[AlertEvaluator] Strike revolve evaluation error: {e}", exc_info=True)

    return None


def resolve_iceberg_trailing_anchor(
    symbol: str,
    direction_is_bullish: bool,
    current_ltp: float,
    current_stop: float,
) -> tuple[Optional[float], Optional[str]]:
    """
    Inspects Fyers TBT 50-Depth for resting institutional iceberg walls between current_stop
    and current_ltp to anchor trailing stops with physical depth armor.
    Returns (anchored_stop_level, rationale_note).
    """
    try:
        from market.fyers_tbt_manager import FyersTbtManager, resolve_tradable_tbt_symbol

        tbt_mgr = FyersTbtManager()
        if not tbt_mgr.is_connected:
            return None, None

        lookup = resolve_tradable_tbt_symbol(symbol) or symbol
        depth = tbt_mgr.get_50_depth(lookup)
        if not depth or depth.get("status") in ("UNAVAILABLE", None):
            return None, None

        if direction_is_bullish:
            bid_walls = depth.get("bid_walls", [])
            valid_walls = [
                w for w in bid_walls if current_stop < float(w["price"]) <= (current_ltp * 0.9995)
            ]
            if valid_walls:
                top_wall = max(valid_walls, key=lambda w: float(w["price"]))
                wall_p = float(top_wall["price"])
                wall_q = int(top_wall["qty"])
                anchored_stop = round(wall_p * 0.999, 2)
                note = f"🧱 Institutional Bid Wall Shield: Trailed behind {wall_q:,} resting contracts at ₹{wall_p:,.2f}"
                return anchored_stop, note
        else:
            ask_walls = depth.get("ask_walls", [])
            valid_walls = [
                w for w in ask_walls if (current_ltp * 1.0005) <= float(w["price"]) < current_stop
            ]
            if valid_walls:
                top_wall = min(valid_walls, key=lambda w: float(w["price"]))
                wall_p = float(top_wall["price"])
                wall_q = int(top_wall["qty"])
                anchored_stop = round(wall_p * 1.001, 2)
                note = f"🧱 Institutional Ask Wall Shield: Trailed behind {wall_q:,} resting contracts at ₹{wall_p:,.2f}"
                return anchored_stop, note
    except Exception as e:
        logger.debug(f"[AlertEvaluator] Iceberg anchor resolution skipped: {e}")

    return None, None


def _resolve_cost_aware_breakeven_stop(
    alert: Any,
    entry: float,
    *,
    is_option: bool,
    is_bullish: bool,
    tick_buffer: int = 1,
) -> float:
    """Compute breakeven stop net of statutory charges (Apr-2026 STT/GST/brokerage) and slippage ticks."""
    if not entry or entry <= 0:
        return 0.0
    if not (is_option and is_bullish):
        return round(entry * 1.002 if is_bullish else max(0.05, entry * 0.998), 2)

    tick = 0.05
    exch_raw = str(getattr(alert, "exchange", "NFO") or "NFO").upper()
    exch = "BSE" if exch_raw in ("BSE", "BFO") else "NSE"
    sym = str(getattr(alert, "symbol", "") or "")
    lot_sz = 0
    try:
        lot_sz = int(getattr(alert, "lot_size", 0) or 0)
    except (TypeError, ValueError):
        lot_sz = 0
    if lot_sz <= 0:
        try:
            plan_d = getattr(alert, "actionable_plan", None) or {}
            lot_sz = int(plan_d.get("lot_size") or 0)
        except (TypeError, ValueError):
            lot_sz = 0
    if lot_sz <= 0:
        try:
            from engine.alert_identity import canonical_alert_symbol
            from engine.position_sizer import resolve_option_lot_size

            clean_u = canonical_alert_symbol(sym)
            lot_sz = int(resolve_option_lot_size(clean_u, exchange=exch_raw) or 0)
        except Exception:
            lot_sz = 0
    if lot_sz <= 0:
        lot_sz = 65

    try:
        from engine.charges import calculate_transaction_charges
        from engine.executable_risk_reward import calculate_cost_aware_breakeven_tick

        buy_charges = float(
            calculate_transaction_charges(
                price=entry,
                quantity=lot_sz,
                side="BUY",
                segment="OPTIONS",
                exchange=exch,
            ).total_charges
        )
        total_entry_cost = (entry * lot_sz) + buy_charges
        cost_be = calculate_cost_aware_breakeven_tick(
            remaining_qty=lot_sz,
            remaining_cost_basis=total_entry_cost,
            total_entry_cost=total_entry_cost,
            prior_net_exit_proceeds=0.0,
            tick_size=tick,
            segment="OPTIONS",
            exchange=exch,
        )
        if cost_be is not None and cost_be > entry:
            be_with_slip = round(float(cost_be) + max(0, int(tick_buffer)) * tick, 2)
            metrics_d = getattr(alert, "metrics", None)
            if isinstance(metrics_d, dict):
                metrics_d["cost_be_price"] = be_with_slip
            return be_with_slip
    except Exception as exc_be:
        logger.debug(f"[AlertEvaluator] Cost-BE fallback for {sym}: {exc_be}")

    fallback_be = round(entry * 1.008 + max(0, int(tick_buffer)) * tick, 2)
    metrics_d = getattr(alert, "metrics", None)
    if isinstance(metrics_d, dict):
        metrics_d["cost_be_price"] = fallback_be
    return fallback_be


_PHANTOM_WARN_LOCK = threading.Lock()
_PHANTOM_WARN_LAST: dict[tuple[str, str], float] = {}


def _should_log_phantom_warning(
    alert_id: str, side_key: str, *, cooldown_sec: float = 60.0
) -> bool:
    """Rate-limit repeated identical phantom-tick warnings per alert and direction."""
    now_m = time.monotonic()
    k = (str(alert_id or ""), str(side_key or ""))
    with _PHANTOM_WARN_LOCK:
        last = _PHANTOM_WARN_LAST.get(k)
        if last is not None and (now_m - last) < cooldown_sec:
            return False
        if len(_PHANTOM_WARN_LAST) >= 256:
            oldest_k = min(_PHANTOM_WARN_LAST, key=_PHANTOM_WARN_LAST.get)  # type: ignore[arg-type]
            _PHANTOM_WARN_LAST.pop(oldest_k, None)
        _PHANTOM_WARN_LAST[k] = now_m
        return True


def _resolve_live_exchange_hl(
    alert: Any,
    lookup_sym: str,
    day_high: float,
    day_low: float,
    current_ltp: float,
    *,
    is_bullish: bool,
    is_coherent: bool,
    is_testing_env: bool,
) -> tuple[float, float]:
    """Refresh stale creation-time alert high/low from live quotes & L2 book before rejecting ticks."""
    clean_s = lookup_sym.split(":", 1)[-1].strip()
    exch_sym_cands = [lookup_sym]
    if clean_s:
        for pref in (
            clean_s,
            f"NFO:{clean_s}",
            f"NSE:{clean_s}",
            f"BFO:{clean_s}",
            f"BSE:{clean_s}",
        ):
            if pref not in exch_sym_cands:
                exch_sym_cands.append(pref)

    # 1. Zero-latency WS/cache quote high/low refresh
    try:
        from market.quotes import get_quote

        ws_q = get_quote(exch_sym_cands, ws_only=True) or {}
        if isinstance(ws_q, dict):
            for c in exch_sym_cands:
                q_obj = ws_q.get(c)
                if q_obj is not None:
                    qh = float(getattr(q_obj, "high", 0.0) or 0.0)
                    ql = float(getattr(q_obj, "low", 0.0) or 0.0)
                    if qh > day_high:
                        day_high = qh
                    if ql > 0 and (day_low <= 0 or ql < day_low):
                        day_low = ql
                    if qh > 0 or ql > 0:
                        break
    except Exception as exc_ws_hl:
        logger.debug(f"[AlertEvaluator] WS OHLC refresh skipped for {lookup_sym}: {exc_ws_hl}")

    needs_bull_check = bool(
        is_bullish and day_high > 0 and is_coherent and current_ltp > day_high * 1.02
    )
    needs_bear_check = bool(
        (not is_bullish) and day_low > 0 and is_coherent and current_ltp < day_low * 0.98
    )

    # 2. Fresh OHLC lookup when threshold exceeded or missing in live runtime (fixes stale alert.metrics['high'])
    if (
        needs_bull_check or needs_bear_check or day_high <= 0 or day_low <= 0
    ) and not is_testing_env:
        try:
            from market.quotes import get_ohlc

            ohlc = get_ohlc(lookup_sym)
            if isinstance(ohlc, dict):
                lh = float(ohlc.get("high") or 0.0)
                ll = float(ohlc.get("low") or 0.0)
                if lh > day_high:
                    day_high = lh
                if ll > 0 and (day_low <= 0 or ll < day_low):
                    day_low = ll
        except Exception as exc_ohlc:
            logger.debug(
                f"[AlertEvaluator] Live get_ohlc fallback skipped for {lookup_sym}: {exc_ohlc}"
            )

    # 3. Fast-tick lag corroborate via live L2 order book before flagging phantom tick
    if not is_testing_env and is_coherent:
        still_above = bool(is_bullish and day_high > 0 and current_ltp > day_high * 1.02)
        still_below = bool((not is_bullish) and day_low > 0 and current_ltp < day_low * 0.98)
        if still_above or still_below:
            best_bid = 0.0
            best_ask = 0.0
            try:
                from market.order_book import get_depth_book

                for c in exch_sym_cands:
                    db = get_depth_book(c)
                    if db and (getattr(db, "best_bid", 0.0) or getattr(db, "best_ask", 0.0)):
                        best_bid = float(getattr(db, "best_bid", 0.0) or 0.0)
                        best_ask = float(getattr(db, "best_ask", 0.0) or 0.0)
                        break
            except Exception as exc_db:
                logger.debug(
                    f"[AlertEvaluator] Depth book sanity lookup skipped for {lookup_sym}: {exc_db}"
                )
            if best_bid <= 0 and best_ask <= 0:
                try:
                    from market.fyers_tbt_manager import fyers_tbt_manager

                    d_tbt = fyers_tbt_manager.get_depth(lookup_sym)
                    if isinstance(d_tbt, dict):
                        bids = d_tbt.get("bids") or []
                        asks = d_tbt.get("asks") or []
                        if bids:
                            best_bid = float(bids[0].get("price", 0.0) or 0.0)
                        if asks:
                            best_ask = float(asks[0].get("price", 0.0) or 0.0)
                except Exception as exc_tbt:
                    logger.debug(
                        f"[AlertEvaluator] TBT depth sanity skipped for {lookup_sym}: {exc_tbt}"
                    )

            ref_lo = best_bid if best_bid > 0 else best_ask
            ref_hi = best_ask if best_ask > 0 else best_bid
            if ref_lo > 0 and ref_hi > 0 and (ref_lo * 0.975 <= current_ltp <= ref_hi * 1.025):
                if still_above:
                    day_high = max(day_high, float(current_ltp))
                if still_below:
                    day_low = (
                        min(day_low, float(current_ltp)) if day_low > 0 else float(current_ltp)
                    )

    # Sync validated exchange extremes back to alert metadata so subsequent ticks stay fast & accurate
    metrics_ref = getattr(alert, "metrics", None)
    if isinstance(metrics_ref, dict):
        if day_high > float(metrics_ref.get("high") or 0.0):
            metrics_ref["high"] = day_high
        if day_low > 0 and (
            float(metrics_ref.get("low") or 0.0) <= 0
            or day_low < float(metrics_ref.get("low") or 0.0)
        ):
            metrics_ref["low"] = day_low
    if hasattr(alert, "high") and day_high > float(getattr(alert, "high", 0.0) or 0.0):
        try:
            alert.high = day_high
        except Exception as exc_sh:
            logger.debug(f"[AlertEvaluator] alert.high update skipped: {exc_sh}")
    if hasattr(alert, "low") and day_low > 0:
        try:
            cur_al = float(getattr(alert, "low", 0.0) or 0.0)
            if cur_al <= 0 or day_low < cur_al:
                alert.low = day_low
        except Exception as exc_sl:
            logger.debug(f"[AlertEvaluator] alert.low update skipped: {exc_sl}")
    return day_high, day_low


def evaluate_alert_targets_and_trailing(
    alert: Any,
    current_ltp: Optional[float] = None,
    current_volume_ratio: Optional[float] = None,
    exchange_day_high: Optional[float] = None,
    exchange_day_low: Optional[float] = None,
) -> Optional[TargetTrailingEvaluation]:
    """
    Evaluates an active AutoAlert against current market price to determine:
      1. Target milestones reached (Target 1 / 2R Breakeven vs Final Target).
      2. Clear, decisive trailing stop recommendation: WHETHER TO TRAIL OR NOT.
      3. Exact price level to trail stop loss to and profit locked.
    """
    stage_u = str(getattr(alert, "stage", "") or "").upper()
    if getattr(alert, "is_invalidated", False) or stage_u in (
        "INVALIDATED",
        "COMPLETED",
        "EXPIRED",
        "CANCELLED",
        "RUNNER_EXIT",
        "TIME_STOP_EXIT",
        "STALK",
        "PRIMED",
        "RADAR",
    ):
        return None

    if not getattr(alert, "has_triggered", True):
        return None

    dir_u = str(getattr(alert, "direction", "") or "").upper()
    atype_u = str(getattr(alert, "alert_type", "") or "").upper()
    if dir_u == "NEUTRAL" or atype_u in (
        "DEFINED_RISK_NEUTRAL",
        "IRON_CONDOR",
        "SHORT_STRADDLE",
        "SHORT_STRANGLE",
        "CREDIT_SPREAD",
    ):
        return None

    is_option = is_alert_option_premium_level(alert)
    raw_sym = str(getattr(alert, "symbol", "") or "")
    c_sym = str(getattr(alert, "contract_symbol", "") or "")
    exch = getattr(alert, "exchange", "NSE") or "NSE"

    if is_option and c_sym:
        opt_exch = (
            "BFO"
            if str(exch).upper() in ("BSE", "BFO")
            else ("NFO" if str(exch).upper() in ("NSE", "NFO") else exch)
        )
        lookup_sym = c_sym if ":" in c_sym else f"{opt_exch}:{c_sym}"
    else:
        lookup_sym = f"{exch}:{raw_sym}" if (raw_sym and ":" not in raw_sym) else raw_sym

    if current_ltp is None or current_ltp <= 0:
        try:
            from market.quotes import get_ltp

            current_ltp = get_ltp(lookup_sym)
        except Exception:
            current_ltp = None

    if current_ltp is None or current_ltp <= 0:
        return None

    is_option_sell = False
    if is_option:
        # Check if option buyer or option writer/seller:
        act = str((getattr(alert, "actionable_plan", None) or {}).get("action", "")).upper()
        is_option_sell = act in ("SELL", "WRITE", "SHORT")
        if not is_option_sell and alert.stop_loss and alert.target_level:
            ref_entry = (
                getattr(alert, "option_premium", None)
                or getattr(alert, "trigger_level", None)
                or getattr(alert, "entry_price", None)
                or alert.ltp
            )
            # Only if both SL > ref_entry and Target < ref_entry from inception (writing premium for decay)
            if (
                ref_entry
                and alert.stop_loss > ref_entry * 1.05
                and alert.target_level < ref_entry * 0.95
            ):
                has_ratcheted = getattr(alert, "should_trail", False) or any(
                    m in (getattr(alert, "achieved_milestones", []) or [])
                    for m in ("T0_5_ACHIEVED", "T1_ACHIEVED", "TRAILING_UPDATE", "BREAKEVEN_LOCKED")
                )
                if not has_ratcheted:
                    is_option_sell = True

        # For option buyers (both Calls and Puts), payoff is upward (is_bullish = True, profit on premium expansion).
        # For option writers/sellers, payoff is downward (is_bullish = False, profit on premium decay).
        is_bullish = not is_option_sell

        # Canonical entry resolution for options:
        # Prioritize immutable creation-time premium anchors (`initial_entry_premium`,
        # `option_plan.entry_premium`, `trigger_level`, `entry_price`) BEFORE OTE pullback
        # suggestions (`plan.recommended_entry` / `entry_range`) and mutable live quotes
        # (`option_premium`, `alert.ltp`).
        entry = None
        plan = getattr(alert, "actionable_plan", None)
        spot_ref_entry = float(getattr(alert, "underlying_spot", 0.0) or 0.0)
        strike_ref = getattr(alert, "strike", None)

        def _is_coherent_opt_entry(val: Optional[float]) -> bool:
            if not val or val <= 0:
                return False
            if strike_ref and abs(val - float(strike_ref)) < 1e-6:
                return False
            if spot_ref_entry > 0 and abs(val - spot_ref_entry) / spot_ref_entry < 0.15:
                return False
            return True

        if isinstance(plan, dict):
            opt_plan = plan.get("option_plan")
            if isinstance(opt_plan, dict) and opt_plan.get("entry_premium") is not None:
                try:
                    op_ent = float(opt_plan["entry_premium"])
                    if _is_coherent_opt_entry(op_ent):
                        entry = op_ent
                except (TypeError, ValueError) as e_suppressed:
                    logger.debug(
                        f"[alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if not entry:
            trig = getattr(alert, "trigger_level", None)
            if trig is not None:
                try:
                    trig_f = float(trig)
                    if _is_coherent_opt_entry(trig_f):
                        entry = trig_f
                except (TypeError, ValueError) as e_suppressed:
                    logger.debug(
                        f"[alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if not entry:
            init_prem = getattr(alert, "initial_entry_premium", None)
            if init_prem is not None:
                try:
                    init_prem_f = float(init_prem)
                    if _is_coherent_opt_entry(init_prem_f):
                        entry = init_prem_f
                except (TypeError, ValueError) as e_suppressed:
                    logger.debug(
                        f"[alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if not entry:
            ep_attr = getattr(alert, "entry_price", None)
            if ep_attr is not None:
                try:
                    ep_f = float(ep_attr)
                    if _is_coherent_opt_entry(ep_f):
                        entry = ep_f
                except (TypeError, ValueError) as e_suppressed:
                    logger.debug(
                        f"[alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if not entry and plan:
            rec_entry = plan.get("recommended_entry", "")
            m = re.search(r"[\d,]+(?:\.\d+)?", str(rec_entry))
            if m:
                try:
                    cand = float(m.group(0).replace(",", ""))
                    if _is_coherent_opt_entry(cand):
                        entry = cand
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if not entry and plan.get("entry_range"):
                matches = re.findall(r"[\d,]+(?:\.\d+)?", str(plan["entry_range"]))
                if len(matches) >= 2:
                    try:
                        cand = round(
                            (
                                float(matches[0].replace(",", ""))
                                + float(matches[1].replace(",", ""))
                            )
                            / 2.0,
                            2,
                        )
                        if _is_coherent_opt_entry(cand):
                            entry = cand
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                        )
                elif len(matches) == 1:
                    try:
                        cand = float(matches[0].replace(",", ""))
                        if _is_coherent_opt_entry(cand):
                            entry = cand
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                        )
        if not entry:
            if getattr(alert, "option_premium", None) and alert.option_premium > 0:
                entry = alert.option_premium
            elif (
                alert.ltp
                and alert.ltp > 0
                and (not getattr(alert, "strike", None) or alert.ltp != alert.strike)
            ):
                entry = alert.ltp
            else:
                # Honest missing-entry handling: never fabricate entry from stop_loss * 1.4.
                logger.warning(
                    f"[AlertEvaluator] Option entry unavailable (current_ltp={current_ltp:.2f}) for "
                    f"{getattr(alert, 'symbol', '')} ({getattr(alert, 'alert_id', '')}): "
                    f"initial_entry_premium, option_premium, trigger_level, and ltp are unset. "
                    f"Setting entry=current_ltp to keep pnl_pts=0 and avoid synthetic target fabrication."
                )
                entry = current_ltp
    else:
        entry = None
        plan = getattr(alert, "actionable_plan", None)
        # 1. Canonical numeric fields on alert and trade_plan have highest authority
        if getattr(alert, "entry_price", None) and alert.entry_price > 0:
            entry = float(alert.entry_price)
        elif getattr(alert, "trigger_level", None) and alert.trigger_level > 0:
            entry = float(alert.trigger_level)
        elif plan and isinstance(plan, dict):
            tp = plan.get("trade_plan")
            if isinstance(tp, dict) and tp.get("entry_price") and float(tp["entry_price"]) > 0:
                entry = float(tp["entry_price"])

        if (
            not entry
            and plan
            and (
                plan.get("instrument_type") == "OPTION"
                or plan.get("preferred_vehicle") == "DEFINED_RISK_OPTION"
            )
        ):
            fut_ref = plan.get("futures_reference")
            if fut_ref and isinstance(fut_ref, dict) and fut_ref.get("entry"):
                entry = float(fut_ref["entry"])
            else:
                entry = alert.trigger_level or alert.ltp or current_ltp
        elif not entry and plan:
            rec_entry = plan.get("recommended_entry", "")
            m = re.search(r"[\d,]+(?:\.\d+)?", str(rec_entry))
            if m:
                try:
                    entry = float(m.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if not entry and plan.get("entry_range"):
                matches = re.findall(r"[\d,]+(?:\.\d+)?", str(plan["entry_range"]))
                if len(matches) >= 2:
                    try:
                        entry = round(
                            (
                                float(matches[0].replace(",", ""))
                                + float(matches[1].replace(",", ""))
                            )
                            / 2.0,
                            2,
                        )
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                        )
                elif len(matches) == 1:
                    try:
                        entry = float(matches[0].replace(",", ""))
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                        )
        if not entry and getattr(alert, "trigger_level", None) and alert.trigger_level > 0:
            entry = alert.trigger_level
        if not entry:
            entry = alert.ltp if alert.ltp > 0 else current_ltp
        is_bullish = alert.direction.upper() != "BEARISH"

    # Reference stop loss
    stop = None
    plan = getattr(alert, "actionable_plan", None)
    _opt_spot_ref = float(getattr(alert, "underlying_spot", 0.0) or 0.0)
    _opt_strike_ref = getattr(alert, "strike", None)

    def _is_coherent_stop(val: Optional[float]) -> bool:
        if not val or val <= 0:
            return False
        if not is_option:
            return True
        if _opt_strike_ref and abs(val - float(_opt_strike_ref)) < 1e-6:
            return False
        if _opt_spot_ref > 0 and (
            abs(val - _opt_spot_ref) / _opt_spot_ref < 0.20 or val >= _opt_spot_ref * 0.35
        ):
            return False
        if not is_option_sell and entry and entry > 0 and val >= entry * 2.5:
            return False
        return True

    if is_option:
        # For options, check option-native SL fields BEFORE trade_plan.invalidation_stop (which can hold spot SL)
        for _cand_raw in (
            getattr(alert, "initial_stop_loss", None),
            (plan.get("option_plan") or {}).get("sl_premium")
            if isinstance(plan, dict) and isinstance(plan.get("option_plan"), dict)
            else None,
            getattr(alert, "stop_loss", None),
            plan.get("stop_loss") if isinstance(plan, dict) else None,
            plan.get("invalidation_stop") if isinstance(plan, dict) else None,
            (plan.get("trade_plan") or {}).get("invalidation_stop")
            if isinstance(plan, dict) and isinstance(plan.get("trade_plan"), dict)
            else None,
        ):
            if _cand_raw is None:
                continue
            try:
                if isinstance(_cand_raw, str):
                    _m_c = re.search(r"[\d,]+(?:\.\d+)?", _cand_raw)
                    _cand_f = float(_m_c.group(0).replace(",", "")) if _m_c else 0.0
                else:
                    _cand_f = float(_cand_raw)
            except (ValueError, TypeError):
                continue
            if _is_coherent_stop(_cand_f):
                stop = _cand_f
                break
    else:
        # Check canonical trade_plan invalidation_stop first for equity/futures
        if plan and isinstance(plan, dict):
            tp = plan.get("trade_plan")
            if isinstance(tp, dict) and tp.get("invalidation_stop"):
                try:
                    stop = float(tp["invalidation_stop"])
                except (ValueError, TypeError):
                    stop = None
        if not stop and getattr(alert, "initial_stop_loss", None) and alert.initial_stop_loss > 0:
            stop = float(alert.initial_stop_loss)
        if not stop and getattr(alert, "stop_loss", None) and alert.stop_loss > 0:
            stop = float(alert.stop_loss)
        if (
            not stop
            and plan
            and (
                plan.get("instrument_type") == "OPTION"
                or plan.get("preferred_vehicle") == "DEFINED_RISK_OPTION"
            )
        ):
            fut_ref = plan.get("futures_reference")
            if fut_ref and isinstance(fut_ref, dict) and fut_ref.get("stop_loss"):
                stop = float(fut_ref["stop_loss"])
            elif alert.stop_loss and alert.stop_loss > 0:
                stop = alert.stop_loss
        elif not stop and plan and plan.get("stop_loss"):
            m_sl = re.search(r"[\d,]+(?:\.\d+)?", str(plan["stop_loss"]))
            if m_sl:
                try:
                    stop = float(m_sl.group(0).replace(",", ""))
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                    )
    if not stop:
        stop = round(entry * 0.98 if is_bullish else entry * 1.02, 2)

    # Sanity guard against unit-scale corruption (e.g. comparing spot price ₹1,442 against option entry ₹16)
    if entry > 0 and current_ltp > 0:
        ratio = current_ltp / entry
        is_multibagger = (
            getattr(alert, "alert_type", "") == "MULTIBAGGER"
            or getattr(alert, "segment", "") == "EQUITY_MULTIBAGGER"
        )
        max_ratio = 3.5 if is_multibagger else 1.60
        min_ratio = 0.30 if is_multibagger else 0.60
        if not is_option and (ratio > max_ratio or ratio < min_ratio):
            logger.warning(
                f"[AlertEvaluator] Spot/futures price scale mismatch for {getattr(alert, 'symbol', '')} "
                f"({getattr(alert, 'alert_id', '')}): current_ltp={current_ltp} vs entry={entry} (ratio={ratio:.2f}x). "
                f"Suppressing false evaluation."
            )
            return None
        elif is_option:
            spot_ref = getattr(alert, "underlying_spot", None)
            is_spot_leak = False
            if spot_ref and spot_ref > 0:
                # If current_ltp is within 15% of spot_ref, the quote resolved to spot instead of option premium
                if abs(current_ltp - spot_ref) / spot_ref < 0.15:
                    is_spot_leak = True

            if (ratio > 3.5 or ratio < 0.10) or is_spot_leak:
                logger.warning(
                    f"[AlertEvaluator] Option premium price scale mismatch for {getattr(alert, 'symbol', '')} "
                    f"({getattr(alert, 'alert_id', '')}): current_ltp={current_ltp} vs entry={entry} "
                    f"(ratio={ratio:.2f}x, spot_leak={is_spot_leak}). Suppressing false evaluation."
                )
                return None

    initial_sl_val = (
        getattr(alert, "initial_stop_loss", None)
        or (getattr(alert, "actionable_plan", {}) or {}).get("initial_sl")
        or (getattr(alert, "actionable_plan", {}) or {}).get("initial_stop_loss")
        or (getattr(alert, "actionable_plan", {}) or {}).get("initial_invalidation_stop")
        or (getattr(alert, "metrics", {}) or {}).get("initial_sl")
    )
    if initial_sl_val:
        m_isl = re.search(r"[\d,]+(?:\.\d+)?", str(initial_sl_val))
        try:
            initial_stop = float(m_isl.group(0).replace(",", "")) if m_isl else stop
        except ValueError:
            initial_stop = stop
    else:
        initial_stop = stop

    # Institutional min-risk floor: guard against micro-risk denominator collapse (Invariant 10 & 11)
    min_risk_pct = 0.04 if is_option else 0.003
    min_risk_pts = max(0.20, entry * min_risk_pct) if entry > 0 else 0.50
    raw_risk = abs(entry - initial_stop)

    tp_dist = None
    if not is_option and plan and isinstance(plan, dict):
        tp = plan.get("trade_plan")
        if isinstance(tp, dict) and tp.get("stop_distance_pts"):
            try:
                tp_dist = float(tp["stop_distance_pts"])
            except (ValueError, TypeError):
                tp_dist = None

    if is_option:
        # Universal Scale Separation (Invariant 14.1):
        # For option setups, initial_risk MUST be strictly in OPTION PREMIUM scale, never underlying spot space!
        opt_plan = (plan.get("option_plan") if isinstance(plan, dict) else None) or {}
        opt_init_sl = (
            opt_plan.get("initial_sl_premium")
            or opt_plan.get("sl_premium")
            or (getattr(alert, "metrics", {}) or {}).get("option_stop_loss")
        )
        try:
            opt_init_sl_f = float(opt_init_sl) if opt_init_sl else 0.0
        except (ValueError, TypeError):
            opt_init_sl_f = 0.0

        if opt_init_sl_f > 0 and 0 < abs(entry - opt_init_sl_f) < (entry * 0.85):
            initial_risk = abs(entry - opt_init_sl_f)
        elif 0 < raw_risk < (entry * 0.85):
            initial_risk = raw_risk
        else:
            # Institutional risk corridor: 22% for stock options, 25% for index options
            is_idx = bool(
                getattr(alert, "is_index", False)
                or str(getattr(alert, "symbol", "")).upper() in FNO_INDEX_ROOTS
            )
            initial_risk = max(min_risk_pts, entry * (0.25 if is_idx else 0.22))
    elif tp_dist and tp_dist >= min_risk_pts:
        initial_risk = tp_dist
    elif raw_risk >= min_risk_pts:
        initial_risk = raw_risk
    else:
        initial_risk = min_risk_pts

    # PnL & R-multiple
    if is_bullish:
        pnl_pts = current_ltp - entry
        pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
        r_multiple = pnl_pts / initial_risk
    else:
        pnl_pts = entry - current_ltp
        pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
        r_multiple = pnl_pts / initial_risk

    # Defensive sanity guard against wild R-multiple spikes (Invariant 10 & 16)
    if r_multiple > 25.0:
        logger.warning(
            f"[AlertEvaluator] Extreme r_multiple ({r_multiple:.2f}R) detected for {getattr(alert, 'symbol', '')} "
            f"(entry={entry}, initial_stop={initial_stop}, risk={initial_risk}). Suppressing false evaluation."
        )
        return None
    elif r_multiple < -5.0:
        r_multiple = -5.0

    # Real-Time MFE / MAE Excursion Tracking on active setup
    cur_mfe = float(getattr(alert, "peak_mfe_r", 0.0) or 0.0)
    cur_mae = float(getattr(alert, "peak_mae_r", 0.0) or 0.0)
    if r_multiple > cur_mfe:
        alert.peak_mfe_r = round(r_multiple, 2)
    if r_multiple < 0 and abs(r_multiple) > cur_mae:
        alert.peak_mae_r = round(abs(r_multiple), 2)

    # Target levels resolution
    plan_t0_5 = None
    plan_t1 = None
    plan_t2 = None
    plan_t3 = None
    if plan and isinstance(plan, dict):
        if not is_option and (
            plan.get("instrument_type") == "OPTION"
            or plan.get("preferred_vehicle") == "DEFINED_RISK_OPTION"
        ):
            fut_ref = plan.get("futures_reference")
            if fut_ref and isinstance(fut_ref, dict):
                if fut_ref.get("target_1"):
                    plan_t1 = float(fut_ref["target_1"])
                if fut_ref.get("target_2"):
                    plan_t2 = float(fut_ref["target_2"])
        if is_option:
            opt_plan = plan.get("option_plan")
            if isinstance(opt_plan, dict):
                if opt_plan.get("t0_5_premium"):
                    plan_t0_5 = float(opt_plan["t0_5_premium"])
                if opt_plan.get("t1_premium"):
                    plan_t1 = float(opt_plan["t1_premium"])
                if opt_plan.get("t2_premium"):
                    plan_t2 = float(opt_plan["t2_premium"])
                if opt_plan.get("t3_premium"):
                    plan_t3 = float(opt_plan["t3_premium"])

        trade_plan = plan.get("trade_plan")
        if isinstance(trade_plan, dict):
            if trade_plan.get("target_0_5") and not plan_t0_5:
                plan_t0_5 = float(trade_plan["target_0_5"])
            if trade_plan.get("target_1") and not plan_t1:
                plan_t1 = float(trade_plan["target_1"])
            if trade_plan.get("target_2") and not plan_t2:
                plan_t2 = float(trade_plan["target_2"])
            if trade_plan.get("target_3") and not plan_t3:
                plan_t3 = float(trade_plan["target_3"])

        if "target_0_5" in plan and not plan_t0_5:
            m_t0_5 = re.search(r"[\d,]+(?:\.\d+)?", str(plan["target_0_5"]))
            if m_t0_5:
                plan_t0_5 = float(m_t0_5.group(0).replace(",", ""))

        if "target_1" in plan and not plan_t1:
            m_t1 = re.search(r"[\d,]+(?:\.\d+)?", str(plan["target_1"]))
            if m_t1:
                plan_t1 = float(m_t1.group(0).replace(",", ""))
        elif "target" in plan and not plan_t1:
            m_t1 = re.search(r"[\d,]+(?:\.\d+)?", str(plan["target"]))
            if m_t1:
                plan_t1 = float(m_t1.group(0).replace(",", ""))

        if "target_2" in plan and not plan_t2:
            m_t2 = re.search(r"[\d,]+(?:\.\d+)?", str(plan["target_2"]))
            if m_t2:
                plan_t2 = float(m_t2.group(0).replace(",", ""))

        if "target_3" in plan and not plan_t3:
            m_t3 = re.search(r"[\d,]+(?:\.\d+)?", str(plan["target_3"]))
            if m_t3:
                plan_t3 = float(m_t3.group(0).replace(",", ""))

    # Sanity filter for options to prevent spot price pollution
    if is_option and entry > 0:
        if plan_t0_5 and plan_t0_5 > entry * 10:
            plan_t0_5 = None
        if plan_t1 and plan_t1 > entry * 10:
            plan_t1 = None
        if plan_t2 and plan_t2 > entry * 10:
            plan_t2 = None
        if plan_t3 and plan_t3 > entry * 10:
            plan_t3 = None
    elif not is_option and entry > 0:
        # Sanity filter for cash equity / futures: discard option premium pollution
        # Option premium targets (e.g. ₹20-50 for an ₹1,000 stock) must never contaminate equity targets!
        def _is_invalid_equity_target(tgt: Optional[float]) -> bool:
            if tgt is None or tgt <= 0:
                return True
            if is_bullish:
                if tgt <= entry * 0.5 or (initial_stop and tgt < initial_stop):
                    return True
            else:
                if tgt >= entry * 1.5 or (initial_stop and tgt > initial_stop):
                    return True
            return False

        if _is_invalid_equity_target(plan_t0_5):
            plan_t0_5 = None
        if _is_invalid_equity_target(plan_t1):
            plan_t1 = None
        if _is_invalid_equity_target(plan_t2):
            plan_t2 = None
        if _is_invalid_equity_target(plan_t3):
            plan_t3 = None

        if plan and isinstance(plan, dict):
            underlying_t3 = plan.get("underlying_target_3") or plan.get("underlying_target")
            if underlying_t3:
                m_ut3 = re.search(r"[\d,]+(?:\.\d+)?", str(underlying_t3))
                if m_ut3:
                    try:
                        parsed_ut3 = float(m_ut3.group(0).replace(",", ""))
                        if not _is_invalid_equity_target(parsed_ut3):
                            plan_t3 = parsed_ut3
                    except ValueError as e_val:
                        logger.debug(
                            "Failed parsing underlying_target_3 (%s): %s", underlying_t3, e_val
                        )

    valid_alert_tgt = None
    if getattr(alert, "target_level", 0) and alert.target_level > 0:
        raw_tgt = float(alert.target_level)
        if is_option and entry > 0:
            if is_bullish and entry < raw_tgt <= entry * 10:
                valid_alert_tgt = raw_tgt
            elif not is_bullish and 0.05 <= raw_tgt < entry:
                valid_alert_tgt = raw_tgt
        elif not is_option:
            if is_bullish and (entry <= 0 or raw_tgt > entry * 0.8):
                valid_alert_tgt = raw_tgt
            elif not is_bullish and (entry <= 0 or raw_tgt < entry * 1.2):
                valid_alert_tgt = raw_tgt

    if valid_alert_tgt and is_bullish and valid_alert_tgt > (plan_t2 or 0):
        target_final = valid_alert_tgt
    elif valid_alert_tgt and not is_bullish and valid_alert_tgt < (plan_t2 or 1e9):
        target_final = valid_alert_tgt
    elif plan_t3:
        target_final = plan_t3
    elif plan_t2:
        target_final = plan_t2
    elif valid_alert_tgt:
        target_final = valid_alert_tgt
    elif is_option:
        # For options, if target was not specified, compute a distinct 6.0R runner final target
        target_final = round(
            entry + (initial_risk * 6.0) if is_bullish else max(0.05, entry - (initial_risk * 6.0)),
            2,
        )
    else:
        target_final = round(
            entry + (initial_risk * 6.0) if is_bullish else entry - (initial_risk * 6.0),
            2,
        )

    # ── Regime-Adaptive Target Calibration (CPR & ADR Exhaustion) ──
    alert_metrics = getattr(alert, "metrics", {}) or {}
    session_regime = alert_metrics.get("session_regime")
    cpr_type = alert_metrics.get("cpr_type")
    is_chop_regime = bool(
        alert_metrics.get("is_chop_regime")
        or session_regime == "CHOP_MEAN_REVERSION"
        or cpr_type == "WIDE"
        or (float(alert_metrics.get("adr_exhaustion_pct", 0.0) or 0.0) >= 70.0)
    )

    # 1. Target 1 (Regime-Adaptive: +1.2R in Chop/Wide-CPR, +2.0R in Trend): Book 50% & lock Breakeven
    t1_r_mult = 1.2 if is_chop_regime else 2.0
    if is_chop_regime and entry > 0:
        # In Chop / Wide CPR regime, compress T1 to +1.2R (+18% options) to harvest profits before mean reversion
        if is_option:
            opt_chop_mult = 1.18 if is_bullish else 0.82
            chop_t1 = round(
                entry * opt_chop_mult if is_bullish else max(0.05, entry * opt_chop_mult), 2
            )
            t1_level = (
                min(plan_t1, chop_t1)
                if (plan_t1 and is_bullish)
                else (max(plan_t1, chop_t1) if plan_t1 else chop_t1)
            )
        elif is_bullish:
            chop_t1 = round(entry + (initial_risk * 1.2), 2)
            t1_level = min(plan_t1, chop_t1) if plan_t1 else chop_t1
        else:
            chop_t1 = round(entry - (initial_risk * 1.2), 2)
            t1_level = max(plan_t1, chop_t1) if plan_t1 else chop_t1
    elif plan_t1:
        t1_level = plan_t1
    elif is_option and entry > 0:
        opt_t1_pct = 1.35
        t1_level = round(
            entry * opt_t1_pct if is_bullish else max(0.05, entry * (2.0 - opt_t1_pct)), 2
        )
    elif is_bullish:
        t1_level = round(entry + (initial_risk * t1_r_mult), 2)
        if target_final > entry and t1_level >= target_final:
            t1_level = round(entry + (target_final - entry) * 0.5, 2)
    else:
        t1_level = round(entry - (initial_risk * t1_r_mult), 2)
        if target_final < entry and t1_level <= target_final:
            t1_level = round(entry - (entry - target_final) * 0.5, 2)

    # 2. Target 2 (+4R Milestone): Lock SL to +2R (T1) level
    t2_level = plan_t2
    if not t2_level:
        if is_bullish:
            t2_level = round(entry + (initial_risk * 4.0), 2)
            if target_final > t1_level and t2_level >= target_final:
                t2_level = round(t1_level + (target_final - t1_level) * 0.5, 2)
        else:
            t2_level = round(entry - (initial_risk * 4.0), 2)
            if target_final < t1_level and t2_level <= target_final:
                t2_level = round(t1_level - (t1_level - target_final) * 0.5, 2)

    # Track monotonic post-entry high/low excursion and true Cost-BE anchor in alert.metrics
    _m_ref = getattr(alert, "metrics", None)
    if isinstance(_m_ref, dict) and entry and entry > 0:
        if is_bullish:
            _prev_hi = _m_ref.get("high_since_entry")
            try:
                _prev_hi_f = float(_prev_hi) if _prev_hi is not None else 0.0
            except (TypeError, ValueError):
                _prev_hi_f = 0.0
            _m_ref["high_since_entry"] = round(max(_prev_hi_f, float(current_ltp), float(entry)), 2)
        if is_option and is_bullish:
            _resolve_cost_aware_breakeven_stop(
                alert, float(entry), is_option=True, is_bullish=True, tick_buffer=1
            )

    # 3. Target 0.5 (Scale 1 / De-Risk): Delay option breakeven trigger to +1.15R so normal
    # 1m pullbacks do not suffocate winners before T1 (+2.0R).
    t0_5_level = plan_t0_5
    if not t0_5_level:
        t0_5_r = 1.15 if (is_option and is_bullish) else (0.70 if is_chop_regime else 0.80)
        if is_bullish:
            t0_5_level = round(entry + (initial_risk * t0_5_r), 2)
        else:
            t0_5_level = round(entry - (initial_risk * t0_5_r), 2)

    # Ensure t0_5_level sits strictly between entry and t1_level
    if is_bullish:
        if not (entry < t0_5_level < t1_level):
            t0_5_level = round(entry + (t1_level - entry) * 0.5, 2) if t1_level > entry else None
    else:
        if not (t1_level < t0_5_level < entry):
            t0_5_level = round(entry - (entry - t1_level) * 0.5, 2) if t1_level < entry else None

    achieved = set(getattr(alert, "achieved_milestones", None) or [])
    if getattr(alert, "stage", None):
        achieved.add(alert.stage)
    if getattr(alert, "target_status", None):
        achieved.add(alert.target_status)

    # Volume / Momentum check for extension (guard against explicit None values in metrics)
    _raw_vol_ratio = current_volume_ratio
    if _raw_vol_ratio is None and alert.metrics:
        _raw_vol_ratio = alert.metrics.get("vol_oi_ratio")
        if _raw_vol_ratio is None:
            _raw_vol_ratio = alert.metrics.get("rvol")
    try:
        vol_ratio = float(_raw_vol_ratio) if _raw_vol_ratio is not None else 1.0
    except (TypeError, ValueError):
        vol_ratio = 1.0
    conf = getattr(alert, "confidence", 75) or 75
    is_superperforming = (vol_ratio >= 2.0) or (conf >= 88 and r_multiple >= 2.5)

    # Hard Profitability Invariant: A target milestone (T1, T2 or Final) CAN NEVER be reached
    # if the position is sitting at or below entry price (loss or breakeven).
    if is_bullish:
        if current_ltp <= entry or pnl_pts <= 0 or t1_level <= entry:
            is_final_hit = False
            is_t2_hit = False
            is_t1_hit = False
            is_t0_5_hit = False
        else:
            is_final_hit = current_ltp >= target_final
            is_t2_hit = bool(t2_level and current_ltp >= t2_level and t2_level > t1_level)
            is_t1_hit = current_ltp >= t1_level
            is_t0_5_hit = bool(t0_5_level and current_ltp >= t0_5_level and t0_5_level < t1_level)
    else:
        if current_ltp >= entry or pnl_pts <= 0 or t1_level >= entry:
            is_final_hit = False
            is_t2_hit = False
            is_t1_hit = False
            is_t0_5_hit = False
        else:
            is_final_hit = current_ltp <= target_final
            is_t2_hit = bool(t2_level and current_ltp <= t2_level and t2_level < t1_level)
            is_t1_hit = current_ltp <= t1_level
            is_t0_5_hit = bool(t0_5_level and current_ltp <= t0_5_level and t0_5_level > t1_level)

    # Exchange High/Low & Dirty Tick Sanity Filter:
    # Discard unverified phantom spikes where current_ltp violates verified live exchange high/low.
    # Refreshes stale creation-time alert.high/low against live quote & L2 depth before rejecting genuine runners.
    alert_day_high = float(
        getattr(alert, "high", 0.0) or (getattr(alert, "metrics", {}) or {}).get("high", 0.0) or 0.0
    )
    alert_day_low = float(
        getattr(alert, "low", 0.0) or (getattr(alert, "metrics", {}) or {}).get("low", 0.0) or 0.0
    )
    day_high = max(alert_day_high, float(exchange_day_high or 0.0))
    ex_low_in = float(exchange_day_low or 0.0)
    day_low = (
        min(v for v in (alert_day_low, ex_low_in) if v > 0)
        if (alert_day_low > 0 or ex_low_in > 0)
        else 0.0
    )

    if is_t1_hit or is_t2_hit or is_final_hit:
        try:
            is_testing_env = (
                (os.environ.get("CHANAKYA_TESTING") == "1")
                or (os.environ.get("DEPLOY_MODE") == "test")
                or ("PYTEST_CURRENT_TEST" in os.environ)
                or (getattr(alert, "environment", "LIVE") == "TEST")
                or (not getattr(alert, "is_live", True))
            )
            is_coherent = (entry <= 0) or (0.4 * entry <= (day_high or entry) <= 2.5 * entry)
            day_high, day_low = _resolve_live_exchange_hl(
                alert,
                lookup_sym,
                day_high,
                day_low,
                float(current_ltp),
                is_bullish=is_bullish,
                is_coherent=is_coherent,
                is_testing_env=is_testing_env,
            )
            is_coherent = (entry <= 0) or (0.4 * entry <= day_high <= 2.5 * entry)
            aid_s = str(getattr(alert, "alert_id", "") or getattr(alert, "symbol", ""))
            is_opt_contract = bool(
                getattr(alert, "option_type", None)
                or getattr(alert, "strike", None)
                or str(getattr(alert, "derivative_type", "") or "").upper()
                in ("CE", "PE", "OPTION")
            )
            tol_up = 1.10 if is_opt_contract else 1.02
            tol_dn = 0.90 if is_opt_contract else 0.98
            tol_label = "10%" if is_opt_contract else "2%"

            if is_bullish and day_high > 0 and is_coherent:
                if current_ltp > day_high * tol_up:
                    if _should_log_phantom_warning(aid_s, "HIGH"):
                        logger.warning(
                            f"[AlertEvaluator] Discarded phantom dirty tick for {alert.symbol}: "
                            f"current_ltp={current_ltp} exceeds exchange day_high={day_high} by >{tol_label}."
                        )
                    current_ltp = day_high
                    pnl_pts = current_ltp - entry
                    pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
                    r_multiple = pnl_pts / initial_risk
                    is_t1_hit = current_ltp >= t1_level
                    is_t0_5_hit = bool(
                        t0_5_level and current_ltp >= t0_5_level and t0_5_level < t1_level
                    )
                    is_t2_hit = bool(t2_level and current_ltp >= t2_level and t2_level > t1_level)
                    is_final_hit = current_ltp >= target_final
            elif not is_bullish and day_low > 0 and is_coherent:
                if current_ltp < day_low * tol_dn:
                    if _should_log_phantom_warning(aid_s, "LOW"):
                        logger.warning(
                            f"[AlertEvaluator] Discarded phantom dirty tick for {alert.symbol}: "
                            f"current_ltp={current_ltp} below exchange day_low={day_low} by >{tol_label}."
                        )
                    current_ltp = day_low
                    pnl_pts = entry - current_ltp
                    pnl_pct = (pnl_pts / entry) * 100 if entry > 0 else 0.0
                    r_multiple = pnl_pts / initial_risk
                    is_t1_hit = current_ltp <= t1_level
                    is_t0_5_hit = bool(
                        t0_5_level and current_ltp <= t0_5_level and t0_5_level > t1_level
                    )
                    is_t2_hit = bool(t2_level and current_ltp <= t2_level and t2_level < t1_level)
                    is_final_hit = current_ltp <= target_final
        except Exception as e:
            logger.debug(f"[AlertEvaluator] OHLC sanity check error: {e}")

    # 1. Final Target (T3 or Primary Target) Hit
    if is_final_hit and pnl_pts > 0 and "TARGET_ACHIEVED" not in achieved:
        roll_rec = (
            calculate_strike_roll_recommendation(alert, current_ltp, pnl_pct, is_bullish)
            if is_option
            else None
        )
        if is_superperforming:
            # Superperforming momentum: do NOT exit all, trail runner with Chandelier ATR
            if is_bullish:
                rec_stop = max(t1_level, round(current_ltp - (initial_risk * 1.5), 2))
                locked_pts = rec_stop - entry
            else:
                rec_stop = min(t1_level, round(current_ltp + (initial_risk * 1.5), 2))
                locked_pts = entry - rec_stop

            locked_pct = round((locked_pts / entry) * 100, 2)
            rationale = (
                f"Primary target ₹{target_final:,.2f} reached (+{pnl_pct:.1f}%, +{r_multiple:.1f}R) with runaway volume ({vol_ratio:.1f}x). "
                f"DECISION: TRAIL STOP-LOSS TO ₹{rec_stop:,.2f} (Chandelier ATR Trail). "
                f"DO NOT FULLY EXIT RUNNER — Heavy institutional flow is extending breakout. Let runners ride!"
            )
            if roll_rec:
                rationale += f" | 🔄 OPTION ROLL: {roll_rec['reason']}"
            return TargetTrailingEvaluation(
                new_milestone="TARGET_ACHIEVED",
                target_status="TARGET_ACHIEVED",
                should_trail=True,
                trailing_decision="TRAIL_DYNAMIC_ATR",
                recommended_stop=rec_stop,
                trailing_rationale=rationale,
                locked_profit_pts=round(locked_pts, 2),
                locked_profit_pct=locked_pct,
                r_multiple=round(r_multiple, 2),
                pnl_pct=round(pnl_pct, 2),
                is_superperforming=True,
                strike_roll_recommendation=roll_rec,
                should_roll_strike=bool(roll_rec),
            )
        else:
            # Normal target hit: resistance reached, book full profit! Do not trail.
            rec_stop = current_ltp
            locked_pts = pnl_pts
            locked_pct = round(pnl_pct, 2)
            rationale = (
                f"Final target ₹{target_final:,.2f} reached (+{pnl_pct:.1f}%, +{r_multiple:.1f}R). "
                f"DECISION: FULL PROFIT BOOKING RECOMMENDED. Close all open positions at market. "
                f"DO NOT TRAIL FURTHER — high probability of mean-reversion exhaustion at major resistance."
            )
            if roll_rec:
                rationale += f" | 🔄 OPTION ROLL: {roll_rec['reason']}"
            return TargetTrailingEvaluation(
                new_milestone="TARGET_ACHIEVED",
                target_status="TARGET_ACHIEVED",
                should_trail=False,
                trailing_decision="BOOK_FULL_PROFIT_NO_TRAIL",
                recommended_stop=rec_stop,
                trailing_rationale=rationale,
                locked_profit_pts=round(locked_pts, 2),
                locked_profit_pct=locked_pct,
                r_multiple=round(r_multiple, 2),
                pnl_pct=round(pnl_pct, 2),
                is_superperforming=False,
                strike_roll_recommendation=roll_rec,
                should_roll_strike=bool(roll_rec),
                target_level=target_final,
            )

    # 2. Target 2 (T2) Check - Target 2 at +4R (lock SL to +2R / T1 level)
    # Physical Price Invariant: Target 2 is only achieved if price actually reached t2_level
    if (
        is_t2_hit
        and pnl_pts > 0
        and t2_level
        and (target_final > t2_level if is_bullish else target_final < t2_level)
        and "T2_ACHIEVED" not in achieved
        and "TARGET_ACHIEVED" not in achieved
    ):
        # T2 reached (+4R) -> Trail SL to T1 level (Guarantees +2R / T1 profit locked)
        roll_rec = (
            calculate_strike_roll_recommendation(alert, current_ltp, pnl_pct, is_bullish)
            if is_option
            else None
        )
        rec_stop = t1_level
        locked_pts = abs(rec_stop - entry)
        locked_pct = round((locked_pts / entry) * 100, 2) if entry > 0 else 0.0
        rationale = (
            f"Target 2 (+4R Milestone) reached at ₹{current_ltp:,.2f} (+{pnl_pct:.1f}%, +{r_multiple:.1f}R). "
            f"DECISION: TRAIL STOP-LOSS TO T1 / +2R (₹{rec_stop:,.2f}) LOCKING +{locked_pct:.1f}% PROFIT. "
            f"Hold runner position for Runner Target (₹{target_final:,.2f})."
        )
        if roll_rec:
            rationale += f" | 🔄 OPTION ROLL: {roll_rec['reason']}"
        return TargetTrailingEvaluation(
            new_milestone="T2_ACHIEVED",
            target_status="T2_ACHIEVED",
            should_trail=True,
            trailing_decision="TRAIL_LOCK_T1",
            recommended_stop=rec_stop,
            trailing_rationale=rationale,
            locked_profit_pts=round(locked_pts, 2),
            locked_profit_pct=locked_pct,
            r_multiple=round(r_multiple, 2),
            pnl_pct=round(pnl_pct, 2),
            is_superperforming=is_superperforming,
            strike_roll_recommendation=roll_rec,
            should_roll_strike=bool(roll_rec),
            target_level=t2_level,
        )

    # 3. Target 1 (T1) Check - Auto-partial at +2R (close 50%, lock SL to Breakeven)
    # Physical Price Invariant: Target 1 is only achieved if price actually reached t1_level
    if (
        is_t1_hit
        and pnl_pts > 0
        and r_multiple >= 0.5
        and "T1_ACHIEVED" not in achieved
        and "T2_ACHIEVED" not in achieved
        and "TARGET_ACHIEVED" not in achieved
    ):
        # T1 reached (+2R) -> Book 50% & Lock SL
        from datetime import time as dtime

        is_0dte = bool(
            (getattr(alert, "metrics", {}) or {}).get("is_0dte")
            or getattr(alert, "dte", 1) == 0
            or getattr(alert, "expiry_date", "") == datetime.now(IST).strftime("%Y-%m-%d")
        )
        now_t = datetime.now(IST).time()
        is_0dte_afternoon = is_0dte and now_t >= dtime(13, 30)

        if is_0dte_afternoon and is_option:
            # 0DTE Afternoon Expiry Ratchet: Lock +0.5R minimum on runner instead of flat breakeven!
            # Protects against terminal theta collapse and sudden afternoon whipsaws.
            if is_bullish:
                rec_stop = round(entry + (initial_risk * 0.5), 2)
                locked_pts = rec_stop - entry
            else:
                rec_stop = round(max(0.05, entry - (initial_risk * 0.5)), 2)
                locked_pts = entry - rec_stop
            locked_pct = round((locked_pts / entry) * 100, 2)
        else:
            be_stop = _resolve_cost_aware_breakeven_stop(
                alert, entry, is_option=is_option, is_bullish=is_bullish, tick_buffer=1
            )
            rec_stop = be_stop
            locked_pts = abs(rec_stop - entry)
            locked_pct = round((locked_pts / entry) * 100, 2) if entry > 0 else 0.0

        # Dynamic TBT Resting Iceberg Liquidity Wall Stop Anchoring
        iceberg_stop, iceberg_note = resolve_iceberg_trailing_anchor(
            lookup_sym, is_bullish, current_ltp=current_ltp, current_stop=rec_stop
        )
        if iceberg_stop:
            if is_bullish and iceberg_stop > rec_stop:
                rec_stop = iceberg_stop
                locked_pts = rec_stop - entry
                locked_pct = round((locked_pts / entry) * 100, 2)
            elif not is_bullish and iceberg_stop < rec_stop:
                rec_stop = iceberg_stop
                locked_pts = entry - rec_stop
                locked_pct = round((locked_pts / entry) * 100, 2)

        next_tgt = t2_level or target_final

        roll_rec = (
            calculate_strike_roll_recommendation(alert, current_ltp, pnl_pct, is_bullish)
            if is_option
            else None
        )

        # Trailed spot stop resolution for structural traders
        rec_spot_stop = None
        spot_anchor_raw = getattr(alert, "structural_spot_sl", None) or (
            (getattr(alert, "metrics", {}) or {}).get("spot_invalidation_anchor")
        )
        spot_entry_raw = getattr(alert, "underlying_spot", None) or (
            (getattr(alert, "actionable_plan", {}) or {}).get("spot_trigger")
        )
        if spot_anchor_raw and spot_entry_raw:
            try:
                rec_spot_stop = float(
                    re.findall(r"[\d.]+", str(spot_entry_raw).replace(",", ""))[0]
                )
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_evaluator] Non-fatal exception suppressed: {e_suppressed}"
                )

        spot_trail_note = f" | 🏛️ Spot Trail: {rec_spot_stop:,.1f}" if rec_spot_stop else ""
        trail_label = (
            f"LOCKED +0.5R PROFIT (₹{rec_stop:,.2f})"
            if is_0dte_afternoon and is_option
            else f"BREAKEVEN (₹{rec_stop:,.2f})"
        )
        rationale = (
            f"Target 1 (+2R Milestone) reached at ₹{current_ltp:,.2f} (+{pnl_pct:.1f}%, +{r_multiple:.1f}R). "
            f"DECISION: BOOK 50% PARTIAL PROFIT NOW & TRAIL STOP-LOSS TO {trail_label}{spot_trail_note}. "
            f"Trade is now 100% risk-free. Hold remaining 50% runner for Target 2 (+4R / ₹{next_tgt:,.2f})."
        )
        if iceberg_note:
            rationale += f" | {iceberg_note}"
        if roll_rec:
            rationale += f" | 🔄 OPTION ROLL: {roll_rec['reason']}"

        return TargetTrailingEvaluation(
            new_milestone="T1_ACHIEVED",
            target_status="T1_ACHIEVED",
            should_trail=True,
            trailing_decision="BOOK_50_TRAIL_BREAKEVEN",
            recommended_stop=rec_stop,
            trailing_rationale=rationale,
            locked_profit_pts=round(locked_pts, 2),
            locked_profit_pct=locked_pct,
            r_multiple=round(r_multiple, 2),
            pnl_pct=round(pnl_pct, 2),
            is_superperforming=is_superperforming,
            recommended_spot_stop=rec_spot_stop,
            strike_roll_recommendation=roll_rec,
            should_roll_strike=bool(roll_rec),
            target_level=t1_level,
        )

    # 4. Target 0.5 (T0.5 / Scale 1) Check - Delay option BE choke to +1.15R; sub-1.15R compresses SL to -0.25R
    min_t0_5_r = 1.15 if (is_option and is_bullish) else (0.65 if is_chop_regime else 0.75)
    if (
        (is_t0_5_hit or r_multiple >= min_t0_5_r)
        and pnl_pts > 0
        and "T0_5_ACHIEVED" not in achieved
        and "T1_ACHIEVED" not in achieved
        and "T2_ACHIEVED" not in achieved
        and "TARGET_ACHIEVED" not in achieved
    ):
        if is_option and is_bullish and r_multiple < 1.15:
            # Cushion explicit sub-1.15R T0.5 option triggers at -0.25R; >= +1.15R locks Cost-Aware BE.
            cushioned_sl = round(entry - (initial_risk * 0.25), 2)
            rec_stop = max(float(stop or 0.0), cushioned_sl)
            locked_pts = 0.0
            locked_pct = 0.0
            sl_desc = f"-0.25R RISK COMPRESSED (₹{rec_stop:,.2f})"
            red_pct = 75.0
        else:
            rec_stop = _resolve_cost_aware_breakeven_stop(
                alert, entry, is_option=is_option, is_bullish=is_bullish, tick_buffer=1
            )
            locked_pts = abs(rec_stop - entry)
            locked_pct = round((locked_pts / entry) * 100, 2) if entry > 0 else 0.0
            sl_desc = f"COST-AWARE BREAKEVEN (₹{rec_stop:,.2f})"
            red_pct = 100.0
        next_tgt = t1_level or target_final
        regime_tag = " [CHOP/WIDE-CPR REGIME: Early De-Risk]" if is_chop_regime else ""
        rationale = (
            f"Target 0.5 (Scale 1) reached at ₹{current_ltp:,.2f} (+{pnl_pct:.1f}%, +{r_multiple:.1f}R){regime_tag}. "
            f"DECISION: SCALE 35% PARTIAL PROFIT & TRAIL STOP-LOSS TO {sl_desc}. "
            f"Hold remaining 65% runner for Target 1 (₹{next_tgt:,.2f})."
        )
        return TargetTrailingEvaluation(
            new_milestone="T0_5_ACHIEVED",
            target_status="T0_5_ACHIEVED",
            should_trail=True,
            trailing_decision="SCALE_35_TRAIL_BREAKEVEN",
            recommended_stop=rec_stop,
            trailing_rationale=rationale,
            locked_profit_pts=round(locked_pts, 2),
            locked_profit_pct=locked_pct,
            r_multiple=round(r_multiple, 2),
            pnl_pct=round(pnl_pct, 2),
            is_superperforming=is_superperforming,
            is_risk_compression=True,
            risk_reduction_pct=red_pct,
            target_level=t0_5_level,
        )

    # 5. Trailing Stop Ratchet Higher (Dynamic Trail)
    # Never ratchet dynamically while underwater or before +1.15R (options) / +0.80R (equity/fut) or T1/BE lock
    _min_trail_r = 1.15 if (is_option and is_bullish) else 0.80
    _has_trail_milestone = any(
        m in achieved
        for m in (
            "T0_5_ACHIEVED",
            "T1_ACHIEVED",
            "T2_ACHIEVED",
            "TARGET_ACHIEVED",
            "BREAKEVEN_LOCKED",
        )
    )
    if (
        getattr(alert, "should_trail", False)
        and getattr(alert, "trailing_stop", None)
        and alert.trailing_stop > 0
        and getattr(alert, "stage", "") != "COMPLETED"
        and pnl_pts > 0
        and (r_multiple >= _min_trail_r or _has_trail_milestone)
    ):
        # Dynamic ATR Trailing Buffer: scale buffer by 1.5x ATR if available to prevent noise whipsaws
        atr_val = (
            (getattr(alert, "metrics", {}) or {}).get("atr")
            or (getattr(alert, "metrics", {}) or {}).get("atr_14")
            or getattr(alert, "atr", None)
        )
        if atr_val and float(atr_val) > 0:
            trail_dist = round(float(atr_val) * 1.5, 2)
        else:
            trail_dist = round(initial_risk * 1.8, 2)

        if is_bullish:
            # High-Watermark Guaranteed Profit Floor for Options & High-R Trades:
            # Prevents large unrealized gains (+1.8R to +4R) from round-tripping back to mere Breakeven.
            guaranteed_floor = alert.trailing_stop
            if r_multiple >= 3.5:
                # Up 3.5R+: lock in at least +2.0R (T1 level profit guaranteed)
                guaranteed_floor = max(guaranteed_floor, round(entry + (initial_risk * 2.0), 2))
            elif r_multiple >= 2.5:
                # Up 2.5R+: lock in at least +1.0R (50% risk unit permanently locked)
                guaranteed_floor = max(guaranteed_floor, round(entry + (initial_risk * 1.0), 2))
            elif r_multiple >= 1.8:
                # Up 1.8R+: lock in at least +0.5R
                guaranteed_floor = max(guaranteed_floor, round(entry + (initial_risk * 0.5), 2))
            elif r_multiple >= 1.55 and is_option:
                # Option up 1.55R+: lock in at least +0.25R hard profit floor without choking +1.0R..+1.5R waves
                guaranteed_floor = max(guaranteed_floor, round(entry + (initial_risk * 0.25), 2))

            higher_trail = round(max(guaranteed_floor, current_ltp - trail_dist), 2)
            iceberg_stop, iceberg_note = resolve_iceberg_trailing_anchor(
                lookup_sym, is_bullish, current_ltp=current_ltp, current_stop=higher_trail
            )
            if iceberg_stop and iceberg_stop > higher_trail:
                if is_option and current_ltp > 0:
                    # Keep at least 2% option breathing room unless guaranteed profit floor sits higher
                    max_opt_iceberg = max(guaranteed_floor, round(current_ltp * 0.980, 2))
                    iceberg_stop = min(iceberg_stop, max_opt_iceberg)
                if iceberg_stop > higher_trail:
                    higher_trail = iceberg_stop
                else:
                    iceberg_note = None

            min_dist = 0.5 if is_option else 2.0
            if (
                higher_trail >= round(alert.trailing_stop * 1.0075, 2)
                and (higher_trail - alert.trailing_stop) >= min_dist
            ):
                locked_pts = higher_trail - entry
                locked_pct = round((locked_pts / entry) * 100, 2)
                unit_str = "pts" if is_option else "/sh"
                wall_text = f" | {iceberg_note}" if iceberg_note else ""
                if locked_pts > 0:
                    rationale = (
                        f"Price expanded to ₹{current_ltp:,.2f}. "
                        f"DECISION: RATCHET TRAILING STOP HIGHER from ₹{alert.trailing_stop:,.2f} to ₹{higher_trail:,.2f}{wall_text}. "
                        f"Guaranteed locked profit increased to +₹{locked_pts:,.2f} {unit_str} (+{locked_pct:.1f}%)."
                    )
                else:
                    risk_rem = abs(locked_pts)
                    risk_pct = abs(locked_pct)
                    rationale = (
                        f"Price expanded to ₹{current_ltp:,.2f}. "
                        f"DECISION: RATCHET TRAILING STOP HIGHER from ₹{alert.trailing_stop:,.2f} to ₹{higher_trail:,.2f}{wall_text}. "
                        f"Downside risk compressed to ₹{risk_rem:,.2f} {unit_str} (-{risk_pct:.1f}% max loss from entry)."
                    )
                return TargetTrailingEvaluation(
                    new_milestone="TRAILING_UPDATE",
                    target_status=getattr(alert, "target_status", None) or "T1_ACHIEVED",
                    should_trail=True,
                    trailing_decision="TRAIL_DYNAMIC_ATR",
                    recommended_stop=higher_trail,
                    trailing_rationale=rationale,
                    locked_profit_pts=max(0.0, round(locked_pts, 2)),
                    locked_profit_pct=max(0.0, locked_pct),
                    r_multiple=round(r_multiple, 2),
                    pnl_pct=round(pnl_pct, 2),
                    is_superperforming=is_superperforming,
                )
        else:
            guaranteed_floor = alert.trailing_stop
            if r_multiple >= 3.5:
                guaranteed_floor = min(guaranteed_floor, round(entry - (initial_risk * 2.0), 2))
            elif r_multiple >= 2.5:
                guaranteed_floor = min(guaranteed_floor, round(entry - (initial_risk * 1.0), 2))
            elif r_multiple >= 1.8:
                guaranteed_floor = min(guaranteed_floor, round(entry - (initial_risk * 0.3), 2))

            lower_trail = round(min(guaranteed_floor, current_ltp + trail_dist), 2)
            iceberg_stop, iceberg_note = resolve_iceberg_trailing_anchor(
                lookup_sym, is_bullish, current_ltp=current_ltp, current_stop=lower_trail
            )
            if iceberg_stop and iceberg_stop < lower_trail:
                lower_trail = iceberg_stop

            min_dist = 0.5 if is_option else 2.0
            if (
                lower_trail <= round(alert.trailing_stop * 0.9925, 2)
                and (alert.trailing_stop - lower_trail) >= min_dist
            ):
                locked_pts = entry - lower_trail
                locked_pct = round((locked_pts / entry) * 100, 2)
                unit_str = "pts" if is_option else "/sh"
                wall_text = f" | {iceberg_note}" if iceberg_note else ""
                if locked_pts > 0:
                    rationale = (
                        f"Price dropped to ₹{current_ltp:,.2f}. "
                        f"DECISION: RATCHET TRAILING STOP LOWER from ₹{alert.trailing_stop:,.2f} to ₹{lower_trail:,.2f}{wall_text}. "
                        f"Guaranteed locked profit increased to +₹{locked_pts:,.2f} {unit_str} (+{locked_pct:.1f}%)."
                    )
                else:
                    risk_rem = abs(locked_pts)
                    risk_pct = abs(locked_pct)
                    rationale = (
                        f"Price dropped to ₹{current_ltp:,.2f}. "
                        f"DECISION: RATCHET TRAILING STOP LOWER from ₹{alert.trailing_stop:,.2f} to ₹{lower_trail:,.2f}{wall_text}. "
                        f"Downside risk compressed to ₹{risk_rem:,.2f} {unit_str} (-{risk_pct:.1f}% max loss from entry)."
                    )
                return TargetTrailingEvaluation(
                    new_milestone="TRAILING_UPDATE",
                    target_status=getattr(alert, "target_status", None) or "T1_ACHIEVED",
                    should_trail=True,
                    trailing_decision="TRAIL_DYNAMIC_ATR",
                    recommended_stop=lower_trail,
                    trailing_rationale=rationale,
                    locked_profit_pts=max(0.0, round(locked_pts, 2)),
                    locked_profit_pct=max(0.0, locked_pct),
                    r_multiple=round(r_multiple, 2),
                    pnl_pct=round(pnl_pct, 2),
                    is_superperforming=is_superperforming,
                )

    # 4. Dynamic Risk Compression (DRC) — Pre-T1 & Sub-1.5R Logical Management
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
            be_stop = _resolve_cost_aware_breakeven_stop(
                alert, entry, is_option=is_option, is_bullish=is_bullish, tick_buffer=1
            )
            # Only trail if be_stop is tighter than current stop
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
                return TargetTrailingEvaluation(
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
            # Compress SL from -1.0R to -0.35R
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
                return TargetTrailingEvaluation(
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
        if _is_coherent_stop(ps_sl) and (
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
            return TargetTrailingEvaluation(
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
                    # Midday window: 12:00 to 14:15 IST (compress risk between 35m and 45m before time stop exit)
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
                            return TargetTrailingEvaluation(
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
    # 1. Defined-risk spreads (Bull Call / Bear Put) are theta-hedged by their short leg and strictly exempt from velocity scratches.
    # 2. Explicit Fast Scalps (time_stop_mins defined) are strictly exited at their configured limit (e.g. 20m).
    # 3. Standard Intraday Options: At 20m, if structure is intact (spot holding VWAP), compress risk and advise in-flight spread conversion,
    #    granting 45m runway for base expansion. Scratch exit only if 45m elapses or structure breaks below VWAP.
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

                        # Structural health check
                        spot = float(alert.underlying_spot or 0.0)
                        metrics_d = alert.metrics if isinstance(alert.metrics, dict) else {}
                        vwap = float(
                            getattr(alert, "vwap", 0.0)
                            or metrics_d.get("vwap", 0.0)
                            or metrics_d.get("spot_vwap", 0.0)
                            or 0.0
                        )

                        # Stock Options Runway Invariant:
                        # Non-0DTE stock options (DTE >= 3) holding structural support must not be strangled by a 20m timer.
                        # Equity options consolidate for 30m-45m during midday lull before afternoon expansion.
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

                        # Institutional Regime-Adaptive Time-Stop Guardrail:
                        # On confirmed Trend Days (Narrow CPR, CHOP <= 38.2, ADX >= 25, or directional impulse),
                        # if the underlying is holding structural alignment (Spot < VWAP for Put / Spot > VWAP for Call),
                        # do NOT scratch early via time stop. Extend runway to allow secondary expansions!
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
                            # 0-DTE Expiry Day: Theta accelerates aggressively; strictly cap time stop at 20m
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

                        # Institutional Session Horizon Boundary:
                        # For INTRADAY setups, consolidation runway must never extend past the effective-dated session cutoff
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

                        # Tier 1: Coiling Base Risk Compression (30m+) for structurally healthy setups
                        # (On 0-DTE, skip extension and enforce 20m scratch directly)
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
                                return TargetTrailingEvaluation(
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

                        # Tier 2: Final Time-Stop Exit (if time limit reached OR structure broke after 25m, or 0-DTE >= 20m)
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
                            return TargetTrailingEvaluation(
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

    # ── Rule 4E: 60-Minute "Dead-Money" Dynamic Ratchet to Breakeven ──
    # For directional trades (option buyers, cash equity, futures breakouts):
    # If a trade stalls in low-amplitude drift (r_multiple >= 0.35 or pnl_pct >= 3.0) for >= 60 minutes
    # without reaching T0.5 or T1, holding exposes it to severe theta decay or midday reversal.
    # Automatically ratchet stop-loss to Breakeven (+0.2% fee cushion) to permanently eliminate downside risk.
    # Non-directional option sellers & defined-risk neutral spreads are strictly exempted.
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
        and (r_multiple >= (0.25 if is_option else 0.35) or pnl_pct >= (2.5 if is_option else 3.0))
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

                    # 45-minute cutoff for options (to defeat theta decay); 60-minute cutoff for cash/futures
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
                            return TargetTrailingEvaluation(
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

    # Fallback: Early Sub-Target Phase (< 1.5R, No compression conditions met)
    rationale = (
        f"Payoff is +{r_multiple:.1f}R (+{pnl_pct:.1f}%). "
        f"DECISION: DO NOT TRAIL YET. Maintain initial Stop Loss at ₹{stop:,.2f}. "
        f"Premature trailing in early stage causes whipsaws and unnecessary shakeouts."
    )
    return TargetTrailingEvaluation(
        new_milestone=None,
        target_status=getattr(alert, "target_status", None) or "PENDING",
        should_trail=False,
        trailing_decision="DO_NOT_TRAIL_HOLD_STOP",
        recommended_stop=stop,
        trailing_rationale=rationale,
        locked_profit_pts=0.0,
        locked_profit_pct=0.0,
        r_multiple=round(r_multiple, 2),
        pnl_pct=round(pnl_pct, 2),
        is_superperforming=False,
    )

    return None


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

        if is_afternoon_0dte:
            stagnation_threshold_secs = 480.0  # 8 minutes
            decay_profile = "0DTE_AFTERNOON_THETA_CLIFF"
        elif is_0dte:
            stagnation_threshold_secs = 600.0  # 10 minutes
            decay_profile = "0DTE_INTRADAY_DECAY"
        elif spot_struct_ok:
            stagnation_threshold_secs = 2100.0  # 35 minutes (grant coiling base runway)
            decay_profile = "THETA_STAGNATION"
        else:
            stagnation_threshold_secs = 900.0  # 15 minutes
            decay_profile = "THETA_STAGNATION"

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


# Canonical and backward-compatible alias for alert milestone & trailing progress evaluation
evaluate_alert_progress = evaluate_alert_targets_and_trailing
