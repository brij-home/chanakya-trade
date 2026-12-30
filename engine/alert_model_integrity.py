"""Pure integrity validation & target hierarchy normalization for `AutoAlert`.

Extracted from `engine/alert_model.py` (`AutoAlert.validate_data_integrity` and
`AutoAlert.normalize_target_hierarchy`) with zero behavior change. `AutoAlert`
delegates to these functions directly so callers remain untouched.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime
from typing import Any

from config.constants import IST_ZONE as IST

logger = logging.getLogger("engine.alert_model")


def validate_alert_data_integrity(alert: Any) -> tuple[bool, str]:
    """Validate institutional data invariants on an AutoAlert instance.

    1. Level sanity: ltp, stop_loss, target_level > 0.
    2. Geometric consistency: for long/option, stop_loss < ltp < target_level;
       for short equity/futures, target_level < ltp < stop_loss.
    3. Contract vs Expiry Date Coherence.
    4. Non-negative DTE for live signals.
    5. Option Coordinate Boundary Sanctity.
    """
    is_test = (
        alert.environment in ("TEST", "SIMULATION")
        or not alert.is_live
        or alert.alert_id.startswith(("test-", "sim-", "mock-", "yb-"))
        or ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
    )

    ltp = float(alert.ltp or 0.0)
    sl = float(alert.stop_loss or 0.0)
    t1 = float(alert.target_level or 0.0)

    if ltp <= 0 or sl <= 0 or t1 <= 0:
        return False, f"Incomplete price levels (LTP={ltp}, SL={sl}, Target={t1})"

    try:
        from engine.alert_expiry import is_alert_option_premium_level

        is_opt = is_alert_option_premium_level(alert)
    except Exception as _opt_chk_err:
        logger.debug(
            f"[engine.alert_model] Option coordinate level fallback triggered: {_opt_chk_err}"
        )
        is_opt = bool(
            alert.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
            or (
                alert.contract_symbol
                and (alert.contract_symbol.endswith("CE") or alert.contract_symbol.endswith("PE"))
            )
        )
    plan_dict = alert.actionable_plan if isinstance(alert.actionable_plan, dict) else {}
    is_opt_action = bool(
        plan_dict.get("instrument_type") == "OPTION"
        or plan_dict.get("action") in ("BUY_CE", "BUY_PE", "BUY_CALL", "BUY_PUT")
        or str(plan_dict.get("raw_contract", "")).upper().endswith(("CE", "PE"))
        or (
            "PE" in str(plan_dict.get("contract", "")).upper()
            or "CE" in str(plan_dict.get("contract", "")).upper()
        )
    )
    is_long = is_opt or str(alert.direction).upper() in ("BULLISH", "LONG", "BUY")
    is_short = not is_opt and str(alert.direction).upper() in ("BEARISH", "SHORT", "SELL")

    if is_opt:
        spot = float(alert.underlying_spot or 0.0)
        if spot > 0:
            if ltp >= spot:
                return (
                    False,
                    f"Option Coordinate Veto: Option premium (₹{ltp:,.2f}) cannot exceed underlying spot (₹{spot:,.2f})",
                )
            if abs(ltp - spot) / spot < 0.005:
                return (
                    False,
                    f"Option Coordinate Veto: Option premium (₹{ltp:,.2f}) matches spot price (₹{spot:,.2f}); spot coordinate leakage detected",
                )
            if sl > (2.5 * ltp):
                return (
                    False,
                    f"Option Coordinate Veto: Option SL (₹{sl:,.2f}) > 2.5x premium (₹{ltp:,.2f}); spot SL leakage detected",
                )
            if t1 > (10.0 * ltp):
                return (
                    False,
                    f"Option Coordinate Veto: Option Target (₹{t1:,.2f}) > 10x premium (₹{ltp:,.2f}); spot target leakage detected",
                )

        if is_opt and alert.option_type == "PE" and alert.strike:
            try:
                stk = float(alert.strike)
                if stk > 0 and ltp >= stk:
                    return (
                        False,
                        f"Option Coordinate Veto: Put premium (₹{ltp:,.2f}) cannot exceed strike (₹{stk:,.2f})",
                    )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

    has_trailing_ratchet = bool(
        getattr(alert, "should_trail", False)
        or (getattr(alert, "achieved_milestones", None))
        or (
            alert.stage
            in (
                "RUNNER_EXIT",
                "COMPLETED",
                "INVALIDATED",
                "TARGET_ACHIEVED",
                "TRAILING_UPDATE",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "DE_RISK_0_5R",
                "BREAKEVEN_LOCKED",
                "STOP_HIT",
                "CLOSED",
                "EXPIRED",
                "CANCELLED",
            )
        )
        or (
            getattr(alert, "target_status", "")
            in (
                "RUNNER_CLOSED",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "TARGET_ACHIEVED",
                "STOP_HIT",
                "INVALIDATED",
                "CLOSED",
            )
        )
    )

    if not has_trailing_ratchet:
        entry_anchor = float(
            getattr(alert, "trigger_level", None) or getattr(alert, "entry_price", None) or 0.0
        )
        if entry_anchor <= 0.0:
            entry_anchor = ltp

        if is_long:
            if sl >= entry_anchor:
                return (
                    False,
                    f"Inverted Stop-Loss: SL (₹{sl:,.2f}) >= Entry Anchor (₹{entry_anchor:,.2f})",
                )
            if t1 <= entry_anchor:
                return (
                    False,
                    f"Inverted Target: Target (₹{t1:,.2f}) <= Entry Anchor (₹{entry_anchor:,.2f})",
                )
        elif is_short:
            if sl <= entry_anchor:
                return (
                    False,
                    f"Inverted Bearish Stop-Loss: SL (₹{sl:,.2f}) <= Entry Anchor (₹{entry_anchor:,.2f})",
                )
            if t1 >= entry_anchor:
                return (
                    False,
                    f"Inverted Bearish Target: Target (₹{t1:,.2f}) >= Entry Anchor (₹{entry_anchor:,.2f})",
                )

        plan_dict = alert.actionable_plan if isinstance(alert.actionable_plan, dict) else {}
        opt_plan_dict = (
            plan_dict.get("option_plan", {})
            if isinstance(plan_dict.get("option_plan"), dict)
            else {}
        )
        tp_dict = (
            plan_dict.get("trade_plan", {}) if isinstance(plan_dict.get("trade_plan"), dict) else {}
        )

        if is_opt:
            raw_t1 = (
                opt_plan_dict.get("t1_premium")
                or opt_plan_dict.get("target_1")
                or plan_dict.get("target_1")
                or plan_dict.get("target")
                or getattr(alert, "target_1", None)
                or alert.target_level
            )
            raw_t2 = (
                opt_plan_dict.get("t2_premium")
                or opt_plan_dict.get("target_2")
                or plan_dict.get("target_2")
                or getattr(alert, "target_2", None)
            )
            raw_t3 = (
                opt_plan_dict.get("t3_premium")
                or opt_plan_dict.get("target_3")
                or plan_dict.get("target_3")
                or plan_dict.get("runner_target")
                or getattr(alert, "target_3", None)
            )
        else:
            raw_t1 = (
                tp_dict.get("target_1")
                or plan_dict.get("underlying_target_1")
                or plan_dict.get("underlying_target")
                or plan_dict.get("target_1")
                or plan_dict.get("target")
                or getattr(alert, "target_1", None)
                or alert.target_level
            )
            raw_t2 = (
                tp_dict.get("target_2")
                or plan_dict.get("underlying_target_2")
                or plan_dict.get("target_2")
                or getattr(alert, "target_2", None)
            )
            raw_t3 = (
                tp_dict.get("target_3")
                or plan_dict.get("underlying_target_3")
                or plan_dict.get("target_3")
                or plan_dict.get("runner_target")
                or getattr(alert, "target_3", None)
            )
        t1_f, t2_f, t3_f = None, None, None
        if raw_t1:
            try:
                t1_f = float(str(raw_t1).replace(",", "").replace("₹", "").replace("$", ""))
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")
        if raw_t2:
            try:
                t2_f = float(str(raw_t2).replace(",", "").replace("₹", "").replace("$", ""))
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")
        if raw_t3:
            try:
                t3_f = float(str(raw_t3).replace(",", "").replace("₹", "").replace("$", ""))
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        if not is_opt and ltp > 0:
            if is_long:
                if t1_f is not None and (t1_f < ltp * 0.70 or t1_f > ltp * 2.5):
                    t1_f = None
                if t2_f is not None and (t2_f < ltp * 0.70 or t2_f > ltp * 2.5):
                    t2_f = None
                if t3_f is not None and (t3_f < ltp * 0.70 or t3_f > ltp * 2.5):
                    t3_f = None
            else:
                if t1_f is not None and (t1_f < ltp * 0.4 or t1_f > ltp * 1.30):
                    t1_f = None
                if t2_f is not None and (t2_f < ltp * 0.4 or t2_f > ltp * 1.30):
                    t2_f = None
                if t3_f is not None and (t3_f < ltp * 0.4 or t3_f > ltp * 1.30):
                    t3_f = None
        elif is_opt and ltp > 0:
            if t1_f is not None and t1_f > ltp * 5.0:
                t1_f = None
            if t2_f is not None and t2_f > ltp * 5.0:
                t2_f = None
            if t3_f is not None and t3_f > ltp * 5.0:
                t3_f = None

        has_opt_target_premiums = bool(
            is_opt
            or (is_opt_action and (t1_f is not None and ltp > 0 and t1_f < (ltp * 0.5)))
            or (
                not is_opt
                and opt_plan_dict.get("t1_premium")
                and t1_f is not None
                and ltp > 0
                and t1_f < (ltp * 0.5)
            )
        )
        is_downward_trade = (
            is_short
            or str(alert.direction).upper() in ("BEARISH", "SHORT", "SELL")
            or (t1_f is not None and entry_anchor > 0 and t1_f < entry_anchor and sl > entry_anchor)
        )
        is_neutral = (
            str(getattr(alert, "direction", "")).upper()
            in ("NEUTRAL", "DELTA_NEUTRAL", "NON_DIRECTIONAL")
            or getattr(alert, "alert_type", "")
            in (
                "IRON_CONDOR_PINNING",
                "IRON_CONDOR",
                "DEFINED_RISK_NEUTRAL",
                "STRADDLE",
                "STRANGLE",
            )
            or str(plan_dict.get("action", "")).upper()
            in ("IRON_CONDOR_PINNING", "IRON_CONDOR", "EXECUTE_IRON_CONDOR")
        )
        if not is_neutral:
            if is_downward_trade and not has_opt_target_premiums:
                if t1_f and t2_f and t2_f >= t1_f:
                    return (
                        False,
                        f"Inverted Bearish Target Hierarchy: Target 2 (₹{t2_f:,.2f}) >= Target 1 (₹{t1_f:,.2f})",
                    )
                if t2_f and t3_f and t3_f >= t2_f:
                    return (
                        False,
                        f"Inverted Bearish Target Hierarchy: Target 3 (₹{t3_f:,.2f}) >= Target 2 (₹{t2_f:,.2f})",
                    )
            else:
                if t1_f and t2_f and t2_f <= t1_f:
                    return (
                        False,
                        f"Inverted Target Hierarchy: Target 2 (₹{t2_f:,.2f}) <= Target 1 (₹{t1_f:,.2f})",
                    )
                if t2_f and t3_f and t3_f <= t2_f:
                    return (
                        False,
                        f"Inverted Target Hierarchy: Target 3 (₹{t3_f:,.2f}) <= Target 2 (₹{t2_f:,.2f})",
                    )

        entry_ref = float(alert.trigger_level or getattr(alert, "entry_price", 0.0) or ltp)
        risk_dist = abs(entry_ref - sl)
        if entry_ref > 0 and (risk_dist / entry_ref) < 0.0005:
            return (
                False,
                f"Micro-Risk Noise Trap: Stop-loss distance (₹{risk_dist:,.2f}) is < 0.05% of entry (₹{entry_ref:,.2f})",
            )

        exch_str = str(alert.exchange or "NSE").upper()
        _sym_root = (
            str(alert.symbol or "")
            .upper()
            .replace("NSE:", "")
            .replace("BSE:", "")
            .replace("NFO:", "")
            .replace("BFO:", "")
            .strip()
        )
        _is_index_root = _sym_root in (
            "NIFTY",
            "NIFTY 50",
            "NIFTY50",
            "BANKNIFTY",
            "NIFTY BANK",
            "FINNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
            "BSE SENSEX",
            "BANKEX",
        )
        _dir_u = str(getattr(alert, "direction", "") or "").upper()
        _atype_u = str(getattr(alert, "alert_type", "") or "").upper()
        _is_neutral_or_spread = (
            _dir_u in ("NEUTRAL", "DELTA_NEUTRAL", "NON_DIRECTIONAL")
            or _atype_u
            in (
                "IRON_CONDOR_PINNING",
                "IRON_CONDOR",
                "DEFINED_RISK_NEUTRAL",
                "STRADDLE",
                "STRANGLE",
            )
            or bool(getattr(alert, "is_multileg", False))
        )
        is_cash_equity = (
            not is_opt
            and not _is_index_root
            and not _is_neutral_or_spread
            and exch_str in ("NSE", "BSE")
            and not _sym_root.endswith("FUT")
            and getattr(alert, "time_horizon", "INTRADAY") == "INTRADAY"
        )
        if is_cash_equity and entry_ref > 0 and not is_test:
            move_pct = (abs(t1 - entry_ref) / entry_ref) * 100.0
            if move_pct > 25.0:
                return (
                    False,
                    f"Circuit Limit Violation: Intraday cash equity target move ({move_pct:.1f}%) exceeds maximum daily circuit band (20%)",
                )

    else:
        init_sl = float(getattr(alert, "initial_stop_loss", 0.0) or 0.0)
        entry_p = float(alert.trigger_level or getattr(alert, "entry_price", 0.0) or 0.0)
        if init_sl > 0 and entry_p > 0:
            if is_long and init_sl >= entry_p:
                return (
                    False,
                    f"Inverted Initial Stop-Loss: Initial SL (₹{init_sl:,.2f}) >= Entry (₹{entry_p:,.2f})",
                )
            elif is_short and init_sl <= entry_p:
                return (
                    False,
                    f"Inverted Initial Bearish Stop-Loss: Initial SL (₹{init_sl:,.2f}) <= Entry (₹{entry_p:,.2f})",
                )

    if alert.contract_symbol and alert.expiry_date:
        m_iso = re.search(r"(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])", alert.contract_symbol)
        if m_iso:
            c_date = f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
            if alert.expiry_date != c_date:
                return (
                    False,
                    f"Contract/Expiry Mismatch: contract_symbol encodes {c_date} but alert.expiry_date is {alert.expiry_date}",
                )

    if alert.expiry_date and not is_test:
        try:
            for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                try:
                    exp_d = datetime.strptime(alert.expiry_date.strip(), fmt).date()
                    today = datetime.now(IST).date()
                    if exp_d < today:
                        return (
                            False,
                            f"Historical Expiry Veto: Expiry date {alert.expiry_date} is in the past (< {today.isoformat()})",
                        )
                    break
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

    return True, ""


def normalize_alert_target_hierarchy(alert: Any) -> None:
    """Self-healing monotonic target normalizer for AutoAlert instances."""
    if not isinstance(alert.actionable_plan, dict):
        return

    try:
        from engine.alert_expiry import is_alert_option_premium_level

        is_opt = is_alert_option_premium_level(alert)
    except Exception as _opt_chk_err:
        logger.debug(
            f"[engine.alert_model] Option coordinate level fallback triggered: {_opt_chk_err}"
        )
        is_opt = bool(
            alert.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
            or (
                alert.contract_symbol
                and (alert.contract_symbol.endswith("CE") or alert.contract_symbol.endswith("PE"))
            )
        )

    act_str = str(alert.actionable_plan.get("action", "")).upper()
    plan_is_option = alert.actionable_plan.get("instrument_type") == "OPTION"
    is_buying_option = bool(
        is_opt
        or plan_is_option
        or act_str.startswith("BUY")
        or (getattr(alert, "derivative_type", "") == "OPT" and act_str.startswith("BUY"))
    )
    is_short = not is_buying_option and (
        act_str.startswith("SELL")
        or act_str.startswith("SHORT")
        or str(alert.direction).upper() in ("BEARISH", "SHORT", "SELL")
    )

    plan_dict = alert.actionable_plan
    opt_plan = (
        plan_dict.get("option_plan") if isinstance(plan_dict.get("option_plan"), dict) else {}
    )

    curr = "$" if alert.segment == "CRYPTO" else "₹"
    dec = (
        4
        if alert.segment == "CDS"
        else (2 if alert.ltp < 100 or (is_opt and alert.ltp < 100) else 1)
    )

    if is_opt:
        opt_entry = float(
            getattr(alert, "option_premium", 0.0)
            or (plan_dict.get("trade_plan") or {}).get("entry_price", 0.0)
            or alert.trigger_level
            or alert.ltp
            or 0.0
        )
        entry_ref = opt_entry
        target_sources = [
            plan_dict.get("target_1"),
            plan_dict.get("target_2"),
            plan_dict.get("target_3"),
            plan_dict.get("runner_target"),
            plan_dict.get("target"),
            getattr(alert, "option_target_level", None),
            getattr(alert, "option_target_1", None),
            getattr(alert, "option_target_2", None),
            opt_plan.get("t1_premium"),
            opt_plan.get("t2_premium"),
            opt_plan.get("t3_premium"),
            opt_plan.get("target_1"),
            opt_plan.get("target_2"),
            alert.target_level,
        ]
    else:
        entry_ref = float(
            alert.trigger_level or getattr(alert, "entry_price", 0.0) or alert.ltp or 0.0
        )
        raw_sources = [
            plan_dict.get("spot_target_1"),
            plan_dict.get("spot_target_2"),
            plan_dict.get("spot_target_3"),
            (plan_dict.get("trade_plan") or {}).get("target_1"),
            (plan_dict.get("trade_plan") or {}).get("target_2"),
            (plan_dict.get("trade_plan") or {}).get("target_3"),
            plan_dict.get("target_1"),
            plan_dict.get("target_2"),
            plan_dict.get("target_3"),
            plan_dict.get("target"),
            alert.target_level,
        ]
        target_sources = []
        for src in raw_sources:
            if src is None:
                continue
            try:
                num = float(str(src).replace(",", "").replace("₹", "").replace("$", "").strip())
                if entry_ref > 100 and num < (entry_ref * 0.40):
                    continue
                target_sources.append(num)
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

    candidates: list[float] = []
    for src in target_sources:
        if src is None:
            continue
        try:
            clean_num = float(str(src).replace(",", "").replace("₹", "").replace("$", "").strip())
            if clean_num > 0 and clean_num not in candidates:
                if not any(abs(clean_num - c) < 0.05 for c in candidates):
                    candidates.append(clean_num)
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

    t1: float | None = None
    t2: float | None = None
    if candidates:
        if entry_ref > 0:
            if not is_short:
                valid_tgts = [c for c in candidates if c >= entry_ref * 0.999]
            else:
                valid_tgts = [c for c in candidates if c <= entry_ref * 1.001]
            if valid_tgts:
                candidates = valid_tgts

        candidates.sort(reverse=is_short)

        if candidates:
            t1 = candidates[0]
            alert.target_level = t1
            plan_dict["target"] = f"{curr}{t1:,.{dec}f}"
            plan_dict["target_1"] = f"{curr}{t1:,.{dec}f}"

            if len(candidates) >= 2:
                t2 = candidates[1]
                plan_dict["target_2"] = f"{curr}{t2:,.{dec}f}"
            if len(candidates) >= 3:
                t3 = candidates[2]
                plan_dict["target_3"] = f"{curr}{t3:,.{dec}f}"
                plan_dict["runner_target"] = f"{curr}{t3:,.{dec}f}"

    opt_t1: float | None = None
    opt_t2: float | None = None
    if opt_plan or plan_is_option:
        opt_entry_val = float(
            opt_plan.get("entry_premium") or getattr(alert, "option_premium", 0.0) or 0.0
        )
        raw_opt_sources = [
            opt_plan.get("t1_premium"),
            opt_plan.get("t2_premium"),
            opt_plan.get("t3_premium"),
            opt_plan.get("target_1"),
            opt_plan.get("target_2"),
            plan_dict.get("option_target_1"),
            plan_dict.get("option_target_2"),
            plan_dict.get("option_target"),
            getattr(alert, "option_target_level", None),
            getattr(alert, "option_target_1", None),
        ]
        opt_candidates: list[float] = []
        for src in raw_opt_sources:
            if src is None:
                continue
            try:
                num = float(str(src).replace(",", "").replace("₹", "").replace("$", "").strip())
                if num > 0 and num not in opt_candidates:
                    if entry_ref > 100 and num > (entry_ref * 0.5) and not is_opt:
                        continue
                    if not any(abs(num - c) < 0.05 for c in opt_candidates):
                        opt_candidates.append(num)
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        if opt_candidates:
            if opt_entry_val > 0:
                v_opt = [c for c in opt_candidates if c >= opt_entry_val * 0.999]
                if v_opt:
                    opt_candidates = v_opt
            opt_candidates.sort()

            opt_t1 = opt_candidates[0]
            alert.option_target_level = opt_t1
            alert.option_target_1 = opt_t1
            opt_plan["t1_premium"] = opt_t1
            plan_dict["option_target"] = f"{curr}{opt_t1:,.{dec}f}"
            plan_dict["option_target_1"] = f"{curr}{opt_t1:,.{dec}f}"

            if len(opt_candidates) >= 2:
                opt_t2 = opt_candidates[1]
                alert.option_target_2 = opt_t2
                opt_plan["t2_premium"] = opt_t2
                plan_dict["option_target_2"] = f"{curr}{opt_t2:,.{dec}f}"
            if len(opt_candidates) >= 3:
                opt_plan["t3_premium"] = opt_candidates[2]

    p_rule = plan_dict.get("profit_rule")
    if p_rule and isinstance(p_rule, str):
        disp_t1 = opt_t1 if is_opt else t1
        disp_t2 = opt_t2 if is_opt else t2
        if disp_t1 is not None and "Target 1" in p_rule:
            p_rule = re.sub(
                r"Target\s*1\s*\([^)]+\)", f"Target 1 ({curr}{disp_t1:,.{dec}f})", p_rule
            )
        if disp_t2 is not None and "Target 2" in p_rule:
            p_rule = re.sub(
                r"Target\s*2\s*\([^)]+\)", f"Target 2 ({curr}{disp_t2:,.{dec}f})", p_rule
            )
        plan_dict["profit_rule"] = p_rule
