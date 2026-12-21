"""
TradeLifecycleManager — Institutional Trade Lifecycle & Milestone Subsystem.

Manages milestone hit verification (T0.5, T1, T2, Runner, Final Target),
fail-closed milestone integrity gates, dynamic ratcheting trailing stop-loss,
and trade outcome recording in the pattern learning engine.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional, Tuple

from engine.alert_expiry import is_alert_option_premium_level, is_option_seller
from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.lifecycle.trade_lifecycle_manager")


class TradeLifecycleManager:
    """
    Autonomous trade lifecycle manager governing milestone progression,
    trailing stop ratchets, and fail-closed price integrity.
    """

    def validate_milestone_integrity(
        self,
        alert: AutoAlert,
        cur_quote_ltp: Optional[float] = None,
        milestone: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """
        Institutional Invariant Gate: Pure Provenance & Mathematical Truthfulness (Rule 10 & Rule 23).
        Enforces that any target milestone (T0.5, T1, T2, Final Target) claimed by an alert
        has been physically and mathematically reached or crossed by current market price (LTP).
        Fails closed: Returns (False, reason) if price has not reached the target level.
        """
        cur_ltp = float(cur_quote_ltp or alert.ltp or getattr(alert, "current_ltp", 0.0) or 0.0)
        if cur_ltp <= 0:
            return False, "Current LTP is zero or missing"

        dir_str = str(getattr(alert, "direction", "BULLISH")).upper()
        plan = getattr(alert, "actionable_plan", {}) or {}
        is_opt = is_alert_option_premium_level(alert)

        if is_opt:
            # Option writing / selling profits on premium decay (downward)
            # Option buying (both Call CE and Put PE) profits on premium expansion (upward)
            is_opt_sell = is_option_seller(alert)
            is_payoff_upward = not is_opt_sell

            # Scale Sanity Gate (Invariants 10 & 23):
            # Guard against unit-scale cross-contamination (e.g. comparing spot price ₹1,420 or underlying ₹13,750 against option premium ₹168)
            ref_entry = float(
                alert.option_premium
                or (alert.actionable_plan or {}).get("trade_plan", {}).get("entry_price")
                or alert.trigger_level
                or 0.0
            )
            if ref_entry > 0:
                ratio = cur_ltp / ref_entry
                if ratio > 3.5 or ratio < 0.10:
                    return (
                        False,
                        f"Option premium unit-scale mismatch: cur_ltp={cur_ltp:,.2f} vs expected entry={ref_entry:,.2f} (ratio={ratio:.2f}x)",
                    )

            spot_ref = getattr(alert, "underlying_spot", None)
            if spot_ref and spot_ref > 0 and abs(cur_ltp - spot_ref) / spot_ref < 0.15:
                return (
                    False,
                    f"Spot price contamination detected in option premium: cur_ltp={cur_ltp:,.2f} matches spot={spot_ref:,.2f}",
                )
        else:
            is_payoff_upward = dir_str not in ("BEARISH", "SELL", "SHORT")
            ref_entry = float(alert.trigger_level or alert.ltp or 0.0)
            if ref_entry > 0:
                ratio = cur_ltp / ref_entry
                is_mb = (
                    getattr(alert, "alert_type", "") == "MULTIBAGGER"
                    or getattr(alert, "segment", "") == "EQUITY_MULTIBAGGER"
                )
                max_r = 3.5 if is_mb else 1.60
                min_r = 0.30 if is_mb else 0.60
                if ratio > max_r or ratio < min_r:
                    return (
                        False,
                        f"Equity/spot price scale mismatch: cur_ltp={cur_ltp:,.2f} vs expected entry={ref_entry:,.2f} (ratio={ratio:.2f}x)",
                    )

        def _extract_num(val: Any) -> Optional[float]:
            if val is None:
                return None
            if isinstance(val, (int, float)):
                return float(val) if val > 0 else None
            m = re.search(r"[\d,]+(?:\.\d+)?", str(val))
            if m:
                try:
                    f = float(m.group(0).replace(",", ""))
                    return f if f > 0 else None
                except ValueError:
                    return None
            return None

        opt_plan = plan.get("option_plan", {}) if isinstance(plan.get("option_plan"), dict) else {}

        check_stage = milestone or alert.stage or ""
        check_status = alert.target_status or ""

        # 1. Target 1 Check
        if check_stage in ("T1_ACHIEVED", "TARGET_1", "TARGET_1_HIT") or "T1" in check_status:
            t1_raw = (
                (opt_plan.get("t1_premium") if is_opt else None)
                or getattr(alert, "target_1", None)
                or plan.get("target_1")
            )
            t1_val = _extract_num(t1_raw)
            if not t1_val:
                entry = float(alert.trigger_level or alert.ltp or 0.0)
                sl = float(alert.stop_loss or 0.0)
                risk = abs(entry - sl) if entry > 0 and sl > 0 else 0.0
                if risk > 0:
                    t1_val = round(
                        entry + (risk * 2.0) if is_payoff_upward else entry - (risk * 2.0), 2
                    )
                    tgt_lvl = float(alert.target_level or 0.0)
                    if tgt_lvl > 0:
                        if is_payoff_upward and tgt_lvl > entry and t1_val >= tgt_lvl:
                            t1_val = round(entry + (tgt_lvl - entry) * 0.5, 2)
                        elif not is_payoff_upward and tgt_lvl < entry and t1_val <= tgt_lvl:
                            t1_val = round(entry - (entry - tgt_lvl) * 0.5, 2)
                elif alert.target_level:
                    t1_val = float(alert.target_level)
            if t1_val and t1_val > 0:
                if is_payoff_upward and cur_ltp < t1_val * 0.998:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is below Target 1 {t1_val:,.2f} (deficit: {t1_val - cur_ltp:,.2f})",
                    )
                if not is_payoff_upward and cur_ltp > t1_val * 1.002:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is above Target 1 {t1_val:,.2f} (deficit: {cur_ltp - t1_val:,.2f})",
                    )

        # 2. Target 2 Check
        if check_stage in ("T2_ACHIEVED", "TARGET_2", "TARGET_2_HIT") or "T2" in check_status:
            t2_raw = (
                (opt_plan.get("t2_premium") if is_opt else None)
                or getattr(alert, "target_2", None)
                or plan.get("target_2")
            )
            t2_val = _extract_num(t2_raw)
            if not t2_val:
                entry = float(alert.trigger_level or alert.ltp or 0.0)
                sl = float(alert.stop_loss or 0.0)
                risk = abs(entry - sl) if entry > 0 and sl > 0 else 0.0
                if risk > 0:
                    t2_val = round(
                        entry + (risk * 4.0) if is_payoff_upward else entry - (risk * 4.0), 2
                    )
                    tgt_lvl = float(alert.target_level or 0.0)
                    if tgt_lvl > 0:
                        if is_payoff_upward and tgt_lvl > entry and t2_val >= tgt_lvl:
                            t2_val = tgt_lvl
                        elif not is_payoff_upward and tgt_lvl < entry and t2_val <= tgt_lvl:
                            t2_val = tgt_lvl
                elif alert.target_level:
                    t2_val = float(alert.target_level)
            if t2_val and t2_val > 0:
                if is_payoff_upward and cur_ltp < t2_val * 0.998:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is below Target 2 {t2_val:,.2f} (deficit: {t2_val - cur_ltp:,.2f})",
                    )
                if not is_payoff_upward and cur_ltp > t2_val * 1.002:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is above Target 2 {t2_val:,.2f} (deficit: {cur_ltp - t2_val:,.2f})",
                    )

        # 3. Final Target Check
        if (
            check_stage in ("TARGET_ACHIEVED", "COMPLETED", "FINAL_TARGET")
            or "FINAL" in check_status
        ):
            tf_raw = (
                (opt_plan.get("t3_premium") if is_opt else None)
                or alert.target_level
                or plan.get("target_3")
                or plan.get("runner_target")
                or plan.get("target")
            )
            tf_val = _extract_num(tf_raw)
            if tf_val and tf_val > 0:
                if is_payoff_upward and cur_ltp < tf_val * 0.998:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is below Final Target {tf_val:,.2f} (deficit: {tf_val - cur_ltp:,.2f})",
                    )
                if not is_payoff_upward and cur_ltp > tf_val * 1.002:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is above Final Target {tf_val:,.2f} (deficit: {cur_ltp - tf_val:,.2f})",
                    )

        # 4. Target 0.5 Check
        if check_stage in ("T0_5_ACHIEVED", "TARGET_0_5") or "T0_5" in check_status:
            t0_5_raw = (
                (opt_plan.get("t0_5_premium") if is_opt else None)
                or getattr(alert, "target_0_5", None)
                or plan.get("target_0_5")
            )
            t0_5_val = _extract_num(t0_5_raw)
            if t0_5_val and t0_5_val > 0:
                if is_payoff_upward and cur_ltp < t0_5_val * 0.998:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is below Target 0.5 {t0_5_val:,.2f} (deficit: {t0_5_val - cur_ltp:,.2f})",
                    )
                if not is_payoff_upward and cur_ltp > t0_5_val * 1.002:
                    return (
                        False,
                        f"CMP {cur_ltp:,.2f} is above Target 0.5 {t0_5_val:,.2f} (deficit: {cur_ltp - t0_5_val:,.2f})",
                    )

        return True, "PASSED_MILESTONE_INTEGRITY_GATE"

    def validate_milestone_integrity_for_target(
        self, alert: AutoAlert, target_type: str
    ) -> Tuple[bool, str]:
        """Validates whether current LTP reaches the specified target level (T0_5, T1, T2, FINAL)."""
        cur_ltp = float(alert.ltp or getattr(alert, "current_ltp", 0.0) or 0.0)
        if cur_ltp <= 0:
            return False, "LTP missing or <= 0"
        dir_str = str(getattr(alert, "direction", "BULLISH")).upper()
        plan = getattr(alert, "actionable_plan", {}) or {}
        is_opt = is_alert_option_premium_level(alert)

        if is_opt:
            is_opt_sell = is_option_seller(alert)
            is_payoff_upward = not is_opt_sell

            # Scale Sanity Gate (Invariants 10 & 23):
            ref_entry = float(
                alert.option_premium
                or (alert.actionable_plan or {}).get("trade_plan", {}).get("entry_price")
                or alert.trigger_level
                or 0.0
            )
            if ref_entry > 0:
                ratio = cur_ltp / ref_entry
                if ratio > 3.5 or ratio < 0.10:
                    return (
                        False,
                        f"Option premium unit-scale mismatch: cur_ltp={cur_ltp:,.2f} vs expected entry={ref_entry:,.2f} (ratio={ratio:.2f}x)",
                    )

            spot_ref = getattr(alert, "underlying_spot", None)
            if spot_ref and spot_ref > 0 and abs(cur_ltp - spot_ref) / spot_ref < 0.15:
                return (
                    False,
                    f"Spot price contamination detected in option premium: cur_ltp={cur_ltp:,.2f} matches spot={spot_ref:,.2f}",
                )
        else:
            is_payoff_upward = dir_str not in ("BEARISH", "SELL", "SHORT")
            ref_entry = float(alert.trigger_level or alert.ltp or 0.0)
            if ref_entry > 0:
                ratio = cur_ltp / ref_entry
                is_mb = (
                    getattr(alert, "alert_type", "") == "MULTIBAGGER"
                    or getattr(alert, "segment", "") == "EQUITY_MULTIBAGGER"
                )
                max_r = 3.5 if is_mb else 1.60
                min_r = 0.30 if is_mb else 0.60
                if ratio > max_r or ratio < min_r:
                    return (
                        False,
                        f"Equity/spot price scale mismatch: cur_ltp={cur_ltp:,.2f} vs expected entry={ref_entry:,.2f} (ratio={ratio:.2f}x)",
                    )

        def _extract_num(val: Any) -> Optional[float]:
            if val is None:
                return None
            if isinstance(val, (int, float)):
                return float(val) if val > 0 else None
            m = re.search(r"[\d,]+(?:\.\d+)?", str(val))
            if m:
                try:
                    f = float(m.group(0).replace(",", ""))
                    return f if f > 0 else None
                except ValueError:
                    return None
            return None

        opt_plan = plan.get("option_plan", {}) if isinstance(plan.get("option_plan"), dict) else {}

        if target_type == "T0_5":
            val = _extract_num(
                (opt_plan.get("t0_5_premium") if is_opt else None)
                or getattr(alert, "target_0_5", None)
                or plan.get("target_0_5")
            )
            if not val:
                entry = float(alert.trigger_level or alert.ltp or 0.0)
                sl = float(alert.stop_loss or 0.0)
                risk = abs(entry - sl) if entry > 0 and sl > 0 else 0.0
                if risk > 0:
                    val = entry + risk if is_payoff_upward else entry - risk
            if val and val > 0:
                if is_payoff_upward and cur_ltp >= val * 0.998:
                    return True, "T0_5 satisfied"
                if not is_payoff_upward and cur_ltp <= val * 1.002:
                    return True, "T0_5 satisfied"
                return False, "T0_5 not satisfied"
            return False, "T0_5 level unresolved"

        elif target_type == "T1":
            val = _extract_num(
                (opt_plan.get("t1_premium") if is_opt else None)
                or getattr(alert, "target_1", None)
                or plan.get("target_1")
            )
            if not val:
                entry = float(alert.trigger_level or alert.ltp or 0.0)
                sl = float(alert.stop_loss or 0.0)
                risk = abs(entry - sl) if entry > 0 and sl > 0 else 0.0
                if risk > 0:
                    val = round(
                        entry + (risk * 2.0) if is_payoff_upward else entry - (risk * 2.0), 2
                    )
                    tgt_lvl = float(alert.target_level or 0.0)
                    if tgt_lvl > 0:
                        if is_payoff_upward and tgt_lvl > entry and val >= tgt_lvl:
                            val = round(entry + (tgt_lvl - entry) * 0.5, 2)
                        elif not is_payoff_upward and tgt_lvl < entry and val <= tgt_lvl:
                            val = round(entry - (entry - tgt_lvl) * 0.5, 2)
                elif alert.target_level:
                    val = float(alert.target_level)
            if val and val > 0:
                if is_payoff_upward and cur_ltp >= val * 0.998:
                    return True, "T1 satisfied"
                if not is_payoff_upward and cur_ltp <= val * 1.002:
                    return True, "T1 satisfied"
                return False, "T1 not satisfied"
            return False, "T1 level unresolved"

        elif target_type == "T2":
            val = _extract_num(
                (opt_plan.get("t2_premium") if is_opt else None)
                or getattr(alert, "target_2", None)
                or plan.get("target_2")
            )
            if not val:
                entry = float(alert.trigger_level or alert.ltp or 0.0)
                sl = float(alert.stop_loss or 0.0)
                risk = abs(entry - sl) if entry > 0 and sl > 0 else 0.0
                if risk > 0:
                    val = round(
                        entry + (risk * 4.0) if is_payoff_upward else entry - (risk * 4.0), 2
                    )
                    tgt_lvl = float(alert.target_level or 0.0)
                    if tgt_lvl > 0:
                        if is_payoff_upward and tgt_lvl > entry and val >= tgt_lvl:
                            val = tgt_lvl
                        elif not is_payoff_upward and tgt_lvl < entry and val <= tgt_lvl:
                            val = tgt_lvl
                elif alert.target_level:
                    val = float(alert.target_level)
            if val and val > 0:
                if is_payoff_upward and cur_ltp >= val * 0.998:
                    return True, "T2 satisfied"
                if not is_payoff_upward and cur_ltp <= val * 1.002:
                    return True, "T2 satisfied"
                return False, "T2 not satisfied"
            return False, "T2 level unresolved"

        elif target_type in ("FINAL", "FINAL_TARGET", "TARGET"):
            val = _extract_num(
                (opt_plan.get("t3_premium") if is_opt else None)
                or alert.target_level
                or plan.get("target_3")
                or plan.get("runner_target")
                or plan.get("target")
            )
            if val and val > 0:
                if is_payoff_upward and cur_ltp >= val * 0.998:
                    return True, "FINAL satisfied"
                if not is_payoff_upward and cur_ltp <= val * 1.002:
                    return True, "FINAL satisfied"
                return False, "FINAL not satisfied"
            return False, "FINAL level unresolved"

        return False, "Unknown target type"

    def apply_milestone_state(
        self,
        alert: AutoAlert,
        eval_res: Any,
        cur_quote_ltp: float,
        now_ts: float,
        now_str: str,
    ) -> None:
        """
        Updates alert attributes for the evaluated milestone, calculates ratcheted trailing stops,
        and registers the outcome with the pattern learning engine.
        """
        alert.updated_at = now_str
        if not getattr(alert, "triggered_at", None):
            alert.triggered_at = now_str
        alert.current_ltp = cur_quote_ltp
        alert.ltp = cur_quote_ltp
        alert.should_trail = eval_res.should_trail
        alert.trailing_decision = eval_res.trailing_decision
        alert.trailing_stop = eval_res.recommended_stop

        if eval_res.recommended_stop and eval_res.should_trail:
            if getattr(alert, "initial_stop_loss", None) is None and getattr(
                alert, "stop_loss", None
            ):
                alert.initial_stop_loss = alert.stop_loss

            rec_stop = eval_res.recommended_stop
            _is_opt_rec = is_alert_option_premium_level(alert)
            _spot_rec = float(getattr(alert, "underlying_spot", 0.0) or 0.0)
            if _is_opt_rec and _spot_rec > 0 and float(rec_stop) >= (_spot_rec * 0.35):
                logger.warning(
                    f"[TradeLifecycleManager] Blocked spot-scale stop leakage (₹{rec_stop}) "
                    f"for option {getattr(alert, 'alert_id', '')}; retaining ₹{alert.stop_loss}."
                )
                rec_stop = float(
                    getattr(alert, "stop_loss", 0.0)
                    or getattr(alert, "initial_stop_loss", 0.0)
                    or 0.0
                )
                eval_res.recommended_stop = rec_stop
                alert.trailing_stop = rec_stop

            if eval_res.new_milestone in (
                "T1_ACHIEVED",
                "T0_5_ACHIEVED",
                "BREAKEVEN_LOCKED",
                "DEAD_MONEY_BREAKEVEN",
            ):
                if _is_opt_rec:
                    # Option breakeven floor MUST anchor to immutable entry premium,
                    # NEVER mutable alert.option_premium (which tracks live LTP on every tick).
                    plan_d = getattr(alert, "actionable_plan", None) or {}
                    opt_plan_d = plan_d.get("option_plan") if isinstance(plan_d, dict) else None
                    opt_plan_entry = (
                        opt_plan_d.get("entry_premium") if isinstance(opt_plan_d, dict) else None
                    )
                    ref_entry = float(
                        getattr(alert, "initial_entry_premium", None)
                        or opt_plan_entry
                        or alert.trigger_level
                        or getattr(alert, "entry_price", None)
                        or getattr(alert, "option_premium", None)
                        or 0.0
                    )
                else:
                    ref_entry = float(
                        alert.trigger_level or getattr(alert, "entry_price", None) or 0.0
                    )
                if ref_entry > 0:
                    # Apr 2026 STT + Prime/Exchange cost-aware breakeven offset (never bare entry)
                    cost_offset = 0.0
                    try:
                        from engine.charges import calculate_roundtrip_charges

                        qty_be = max(1, int(getattr(alert, "lot_size", 1) or 1))
                        seg_be = "OPTIONS" if _is_opt_rec else "FUTURES"
                        exch_be = (
                            "BFO"
                            if any(
                                k in str(getattr(alert, "symbol", "") or "").upper()
                                for k in ("SENSEX", "BANKEX")
                            )
                            else "NFO"
                        )
                        rt_chg = float(
                            calculate_roundtrip_charges(
                                entry_price=ref_entry,
                                exit_price=ref_entry,
                                quantity=qty_be,
                                segment=seg_be,
                                exchange=exch_be,
                            ).total_charges
                        )
                        cost_offset = round((rt_chg / qty_be) + 0.05, 2)
                    except Exception as exc_be_chg:
                        logger.debug(
                            "[TradeLifecycleManager] Cost-aware BE offset skipped: %s", exc_be_chg
                        )
                        cost_offset = 0.0

                    dir_str = str(getattr(alert, "direction", "BULLISH")).upper()
                    if dir_str == "BEARISH" and not _is_opt_rec:
                        be_floor = round(ref_entry - cost_offset, 2)
                        clamped = min(rec_stop, be_floor)
                        if not (
                            eval_res.new_milestone == "DEAD_MONEY_BREAKEVEN"
                            and cur_quote_ltp > 0
                            and clamped <= cur_quote_ltp
                        ):
                            rec_stop = clamped
                    else:
                        be_floor = round(ref_entry + cost_offset, 2)
                        # Only lock cost+charges floor when current LTP safely clears it
                        eff_floor = (
                            be_floor
                            if (cur_quote_ltp <= 0 or cur_quote_ltp > be_floor)
                            else ref_entry
                        )
                        clamped = max(rec_stop, eff_floor)
                        if not (
                            eval_res.new_milestone == "DEAD_MONEY_BREAKEVEN"
                            and cur_quote_ltp > 0
                            and clamped >= cur_quote_ltp
                        ):
                            rec_stop = clamped

            alert.stop_loss = rec_stop
            alert.last_trail_alert_time = now_ts
            if alert.actionable_plan:
                if (
                    "initial_invalidation_stop" not in alert.actionable_plan
                    and alert.actionable_plan.get("invalidation_stop")
                ):
                    alert.actionable_plan["initial_invalidation_stop"] = alert.actionable_plan[
                        "invalidation_stop"
                    ]
                alert.actionable_plan["invalidation_stop"] = eval_res.recommended_stop
                if isinstance(alert.actionable_plan.get("option_plan"), dict):
                    if "initial_sl_premium" not in alert.actionable_plan[
                        "option_plan"
                    ] and alert.actionable_plan["option_plan"].get("sl_premium"):
                        alert.actionable_plan["option_plan"]["initial_sl_premium"] = (
                            alert.actionable_plan["option_plan"]["sl_premium"]
                        )
                    alert.actionable_plan["option_plan"]["sl_premium"] = eval_res.recommended_stop

            # Automated Server-Side Stop-Loss Ratcheting
            # Automatically modifies resting stop-loss orders in the order ledger to protect gains
            try:
                from engine.order_lifecycle import ratchet_stop_loss_on_milestone

                csym = getattr(alert, "contract_symbol", "") or alert.symbol
                ratchet_stop_loss_on_milestone(
                    symbol=csym,
                    new_stop_loss=float(rec_stop),
                    milestone=str(eval_res.new_milestone),
                    actor="TRADE_LIFECYCLE_MANAGER",
                )
            except Exception as e_ratchet:
                logger.debug(f"[TradeLifecycleManager] Non-fatal order ratchet sync: {e_ratchet}")

        if getattr(eval_res, "recommended_spot_stop", None):
            alert.trailing_spot_sl = eval_res.recommended_spot_stop
            if alert.metrics is None or not isinstance(alert.metrics, dict):
                alert.metrics = {}
            alert.metrics["spot_invalidation_anchor"] = eval_res.recommended_spot_stop
            if alert.actionable_plan and isinstance(alert.actionable_plan, dict):
                alert.actionable_plan["underlying_sl"] = eval_res.recommended_spot_stop

        alert.trailing_rationale = eval_res.trailing_rationale
        alert.locked_profit_pts = eval_res.locked_profit_pts
        alert.locked_profit_pct = eval_res.locked_profit_pct
        alert.target_status = eval_res.target_status
        alert.r_multiple = eval_res.r_multiple
        alert.pnl_pct = eval_res.pnl_pct
        eval_pnl_pts = getattr(eval_res, "pnl_pts", None)
        if eval_pnl_pts is not None:
            alert.pnl_pts = eval_pnl_pts
        elif cur_quote_ltp and cur_quote_ltp > 0:
            is_opt_m = is_alert_option_premium_level(alert)
            ref_e_m = float(
                getattr(alert, "initial_entry_premium", None)
                or getattr(alert, "entry_price", None)
                or (getattr(alert, "option_premium", None) if is_opt_m else None)
                or getattr(alert, "trigger_level", None)
                or 0.0
            )
            if ref_e_m > 0:
                if is_opt_m:
                    from engine.alert_expiry import is_option_seller

                    is_sell_m = is_option_seller(alert)
                    alert.pnl_pts = round(
                        (ref_e_m - cur_quote_ltp) if is_sell_m else (cur_quote_ltp - ref_e_m), 2
                    )
                else:
                    is_short_m = str(getattr(alert, "direction", "BULLISH")).upper() in (
                        "BEARISH",
                        "SHORT",
                        "SELL",
                    )
                    alert.pnl_pts = round(
                        (ref_e_m - cur_quote_ltp) if is_short_m else (cur_quote_ltp - ref_e_m), 2
                    )
        if getattr(eval_res, "strike_roll_recommendation", None):
            roll_rec = eval_res.strike_roll_recommendation
            alert.strike_roll_recommendation = roll_rec
            alert.revolve_advisory = roll_rec
            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "STRIKE_REVOLVE_ADVISORY",
                    f"Strike Revolve Recommended: {roll_rec.get('action', 'ROLL')} to {roll_rec.get('recommended_contract')}",
                    actor="StrikeRevolver",
                    details={
                        "milestone": getattr(eval_res, "new_milestone", ""),
                        "action": roll_rec.get("action"),
                        "current_strike": roll_rec.get("current_strike"),
                        "recommended_strike": roll_rec.get("recommended_strike"),
                        "recommended_contract": roll_rec.get("recommended_contract"),
                        "reinvest_capital_pts": roll_rec.get("reinvest_capital_pts"),
                        "locked_profit_pts": roll_rec.get("locked_profit_pts"),
                        "risk_free_guarantee": roll_rec.get("risk_free_guarantee"),
                        "target_delta": roll_rec.get("target_delta"),
                    },
                )

        env_tag = "[TEST]" if (alert.environment == "TEST" or not alert.is_live) else "[LIVE]"
        is_crypto = (
            getattr(alert, "exchange", "").upper() in ("BINANCE", "CRYPTO", "DERIBIT")
            or "CRYPTO" in getattr(alert, "alert_type", "").upper()
            or getattr(alert, "symbol", "").upper().endswith("USDT")
        )
        cs = "$" if is_crypto else "₹"
        cur_disp_p = cur_quote_ltp or alert.ltp or 0.0

        if alert.achieved_milestones is None:
            alert.achieved_milestones = []

        if eval_res.new_milestone in (
            "T0_5_ACHIEVED",
            "T1_ACHIEVED",
            "T2_ACHIEVED",
            "TARGET_ACHIEVED",
            "DE_RISK_0_5R",
            "BREAKEVEN_LOCKED",
            "DEAD_MONEY_BREAKEVEN",
            "TRAIL_POST_SWEEP",
            "COMPRESS_STALL_RISK",
            "TIME_STOP_SCRATCH",
        ):
            if eval_res.new_milestone not in alert.achieved_milestones:
                alert.achieved_milestones.append(eval_res.new_milestone)
                if eval_res.new_milestone == "DEAD_MONEY_BREAKEVEN":
                    alert.is_breakeven_ratcheted = True
                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "DEAD_MONEY_BREAKEVEN_RATCHET",
                            f"60-minute consolidation dead-money ratchet to breakeven ({cs}{eval_res.recommended_stop:,.2f})",
                            actor="TradeLifecycleManager",
                            details={
                                "recommended_stop": eval_res.recommended_stop,
                                "pnl_pct": eval_res.pnl_pct,
                                "r_multiple": eval_res.r_multiple,
                            },
                        )
                elif eval_res.new_milestone == "T1_ACHIEVED":
                    if alert.metrics is None or not isinstance(alert.metrics, dict):
                        alert.metrics = {}
                    alert.metrics["free_roll_locked"] = True
                    pred_pipe = alert.metrics.setdefault("predatory_pipeline", {})
                    if isinstance(pred_pipe, dict):
                        cheetah = pred_pipe.setdefault("cheetah", {})
                        if isinstance(cheetah, dict):
                            cheetah["status"] = "FREE_ROLL_ACTIVE"
                            cheetah["locked_stop"] = eval_res.recommended_stop
                    if alert.actionable_plan and isinstance(alert.actionable_plan, dict):
                        alert.actionable_plan["free_roll_active"] = True
                        alert.actionable_plan["stop_loss"] = eval_res.recommended_stop

                    # Institutional OMS ratchet: update resting broker stop-loss orders to breakeven
                    try:
                        from engine.order_lifecycle import ratchet_stop_loss_on_milestone

                        if eval_res.recommended_stop:
                            ratchet_stop_loss_on_milestone(
                                symbol=alert.symbol,
                                new_stop_loss=float(eval_res.recommended_stop),
                                milestone="T1_ACHIEVED",
                            )
                    except Exception as e_ratchet:
                        logger.warning(
                            f"[TradeLifecycleManager] Could not ratchet broker SL for {alert.symbol}: {e_ratchet}"
                        )

                # A target milestone is an observation, not a completed trade
                # result. Record only a terminal final-target path, and let the
                # evidence gate reject partial-scale alerts without fill data.
                if eval_res.new_milestone == "TARGET_ACHIEVED" and not eval_res.should_trail:
                    try:
                        from engine.alert_outcomes import (
                            calculate_terminal_forward_outcome,
                            record_terminal_forward_outcome,
                        )

                        terminal_outcome = calculate_terminal_forward_outcome(alert, cur_quote_ltp)
                        record_terminal_forward_outcome(
                            alert, terminal_outcome, event="FINAL_TARGET"
                        )
                    except Exception as e_outcome:
                        logger.error(
                            "[TradeLifecycleManager] Could not process terminal forward outcome "
                            "for %s: %s",
                            alert.alert_id,
                            e_outcome,
                            exc_info=True,
                        )

                try:
                    from engine.learning_engine import pattern_learning_engine

                    outcome_map = {
                        "T0_5_ACHIEVED": "WIN_T0_5",
                        "T1_ACHIEVED": "WIN_T1",
                        "T2_ACHIEVED": "WIN_T2",
                        "TARGET_ACHIEVED": "WIN_TARGET",
                        "BREAKEVEN_LOCKED": "BREAKEVEN",
                        "DEAD_MONEY_BREAKEVEN": "BREAKEVEN",
                        "DE_RISK_0_5R": "DE_RISK",
                        "TRAIL_POST_SWEEP": "SWEEP_TRAIL",
                        "COMPRESS_STALL_RISK": "STALL_COMPRESS",
                        "TIME_STOP_SCRATCH": "TIME_STOP_SCRATCH",
                    }
                    outcome_str = outcome_map.get(eval_res.new_milestone, "WIN_TARGET")
                    observed_r = float(eval_res.r_multiple or 0.0)
                    is_opt_trade = (
                        is_alert_option_premium_level(alert)
                        or (alert.actionable_plan or {}).get("instrument_type") == "OPTION"
                    )
                    if is_opt_trade:
                        # Prioritize immutable entry levels over mutable live fields (alert.option_premium is updated on live ticks)
                        plan_dict = alert.actionable_plan or {}
                        trade_plan = (
                            plan_dict.get("trade_plan", {}) if isinstance(plan_dict, dict) else {}
                        )
                        metrics_dict = alert.metrics or {}
                        trade_entry = float(
                            alert.trigger_level
                            or plan_dict.get("trigger_level")
                            or trade_plan.get("entry_price")
                            or metrics_dict.get("entry_premium")
                            or alert.option_premium
                            or cur_disp_p
                        )
                    else:
                        trade_entry = float(alert.trigger_level or alert.ltp or cur_disp_p)

                    m_factors = (
                        (alert.metrics or {}).get("matched_factors")
                        or (alert.metrics or {}).get("confluence_types")
                        or [alert.alert_type]
                    )
                    pattern_learning_engine.record_trade_outcome(
                        alert_id=alert.alert_id,
                        symbol=alert.symbol,
                        archetype=alert.alert_type,
                        entry_price=trade_entry,
                        exit_price=float(cur_disp_p),
                        outcome=outcome_str,
                        realized_rr=observed_r,
                        factors_present=m_factors,
                    )
                except Exception as e_learn:
                    logger.debug(
                        f"[TradeLifecycleManager] Error recording milestone outcome to learning engine: {e_learn}"
                    )

        inst_label = alert.symbol
        if alert.contract_symbol:
            from bot.alert_templates import format_contract_display

            inst_label = format_contract_display(alert.contract_symbol)
        elif getattr(alert, "strike", None) and getattr(alert, "option_type", None):
            inst_label = f"{alert.symbol} {int(alert.strike)} {alert.option_type}".strip()

        if eval_res.new_milestone == "TARGET_ACHIEVED":
            if not eval_res.should_trail:
                alert.stage = "COMPLETED"
                alert.is_active = False
                alert.headline = (
                    f"🏁 {env_tag} FINAL TARGET ACHIEVED: {inst_label} ({cs}{cur_disp_p:,.2f})"
                )
                alert.is_archived = True
                alert.archived_at = now_str
                alert.archive_reason = "Final target achieved"
            else:
                alert.stage = "TARGET_ACHIEVED"
                alert.headline = (
                    f"🎯 {env_tag} FINAL TARGET ACHIEVED: {inst_label} ({cs}{cur_disp_p:,.2f})"
                )
        elif eval_res.new_milestone == "T2_ACHIEVED":
            alert.stage = "T2_ACHIEVED"
            alert.headline = f"🎯 {env_tag} TARGET 2 ACHIEVED: {inst_label} ({cs}{cur_disp_p:,.2f})"
        elif eval_res.new_milestone == "T1_ACHIEVED":
            alert.stage = "T1_ACHIEVED"
            alert.headline = f"🎯 {env_tag} TARGET 1 ACHIEVED: {inst_label} ({cs}{cur_disp_p:,.2f})"
        elif eval_res.new_milestone == "T0_5_ACHIEVED":
            alert.stage = "T0_5_ACHIEVED"
            alert.headline = (
                f"🎯 {env_tag} TARGET 0.5 (SCALE 1) ACHIEVED: {inst_label} ({cs}{cur_disp_p:,.2f})"
            )
        elif eval_res.new_milestone == "TRAILING_UPDATE":
            alert.last_trail_alert_time = now_ts
            alert.stage = "TRAILING_UPDATE"
            alert.headline = f"📈 {env_tag} TRAILING STOP UPDATED: {inst_label} → {cs}{eval_res.recommended_stop:,.2f}"
        elif eval_res.new_milestone == "BREAKEVEN_LOCKED":
            alert.stage = "BREAKEVEN_LOCKED"
            alert.headline = f"🛡️ {env_tag} BREAKEVEN LOCKED (+0.8R FREE ROLL): {inst_label} SL → {cs}{eval_res.recommended_stop:,.2f} (Downside Eliminated)"
        elif eval_res.new_milestone == "DEAD_MONEY_BREAKEVEN":
            alert.stage = "BREAKEVEN_LOCKED"
            alert.headline = f"🛡️ {env_tag} 60-MIN DEAD-MONEY RATCHET: {inst_label} SL → {cs}{eval_res.recommended_stop:,.2f} (Downside Eliminated)"
        elif eval_res.new_milestone == "DE_RISK_0_5R":
            alert.stage = "DE_RISK_0_5R"
            red_pct = getattr(eval_res, "risk_reduction_pct", 65.0)
            alert.headline = f"🛡️ {env_tag} RISK COMPRESSED (+0.5R DE-RISK): {inst_label} SL → {cs}{eval_res.recommended_stop:,.2f} (-{red_pct:.0f}% Risk)"
        elif eval_res.new_milestone == "TRAIL_POST_SWEEP":
            alert.stage = "TRAIL_POST_SWEEP"
            red_pct = getattr(eval_res, "risk_reduction_pct", 40.0)
            alert.headline = f"🛡️ {env_tag} SMC SWEEP TRAIL: {inst_label} SL → {cs}{eval_res.recommended_stop:,.2f} (-{red_pct:.0f}% Risk)"
        elif eval_res.new_milestone == "COMPRESS_STALL_RISK":
            alert.stage = "COMPRESS_STALL_RISK"
            red_pct = getattr(eval_res, "risk_reduction_pct", 35.0)
            alert.headline = f"🛡️ {env_tag} THETA STALL COMPRESSION: {inst_label} SL → {cs}{eval_res.recommended_stop:,.2f} (-{red_pct:.0f}% Risk)"
        elif eval_res.new_milestone == "TIME_STOP_SCRATCH":
            alert.target_status = "TIME_STOP_EXIT"
            has_profit = (
                (alert.pnl_pct or 0.0) >= 1.0
                or (eval_res.pnl_pct or 0.0) >= 1.0
                or alert.target_status in ("TARGET_ACHIEVED", "T1_ACHIEVED")
            )
            if has_profit:
                alert.stage = "COMPLETED"
                alert.is_invalidated = False
                alert.invalidation_reason = None
                alert.is_archived = True
                alert.archived_at = now_str
                alert.archive_reason = "Velocity Time-Stop Reached (Profit Secured at CMP)"
                best_pnl = max(alert.pnl_pct or 0.0, eval_res.pnl_pct or 0.0)
                alert.headline = (
                    f"🎯 {env_tag} TIME-STOP PROFIT SECURED (+{best_pnl:.1f}%): {inst_label}"
                )
            else:
                alert.stage = "TIME_STOP_EXIT"
                alert.is_invalidated = True
                alert.invalidation_reason = eval_res.trailing_rationale
                alert.invalidated_at = now_str
                alert.is_archived = True
                alert.archived_at = now_str
                alert.archive_reason = "Velocity Time-Stop Reached (Stagnation Scratch Exit)"
                alert.headline = f"⏱️ {env_tag} VELOCITY TIME-STOP EXIT: {inst_label} (Close at CMP)"
        alert.summary = eval_res.trailing_rationale

        # Attach pure, side-effect-safe Smart Exit Advisories (wall, IV-crush, 0DTE expiry VWAP^3)
        try:
            self._attach_smart_exit_advisories(
                alert, cur_quote_ltp=cur_quote_ltp, eval_res=eval_res
            )
        except Exception as exc_se:
            logger.debug("[TradeLifecycleManager] Smart exit advisory note: %s", exc_se)

    def _attach_smart_exit_advisories(
        self, alert: AutoAlert, *, cur_quote_ltp: float, eval_res: Any
    ) -> None:
        """Evaluate regime-aware wall exit, IV-crush erosion, and 0DTE cubic VWAP pin tightening."""
        from engine.smart_exit_policy import (
            evaluate_expiry_vwap_exit_tightening,
            evaluate_iv_crush_deterioration,
            evaluate_microstructure_stop_contraction,
            evaluate_regime_aware_wall_exit,
            evaluate_vanna_charm_exit_adjustment,
        )

        metrics = alert.metrics if isinstance(alert.metrics, dict) else {}
        if alert.metrics is None or not isinstance(alert.metrics, dict):
            alert.metrics = metrics
        plan = alert.actionable_plan if isinstance(alert.actionable_plan, dict) else {}
        advisories: dict[str, Any] = {}

        # 1. Regime-conditional opposing OI/structural wall exit (when live inputs exist)
        spot_val = float(getattr(alert, "underlying_spot", 0.0) or cur_quote_ltp or 0.0)
        wall_px = metrics.get("opposing_oi_wall") or plan.get("opposing_oi_wall")
        atr_15m = metrics.get("atr_15m") or metrics.get("atr_14")
        if wall_px and atr_15m and spot_val > 0:
            uni_reg = metrics.get("unified_regime") or {}
            gex_reg = str(
                metrics.get("net_gex_regime")
                or (uni_reg.get("net_gex_regime") if isinstance(uni_reg, dict) else None)
                or "UNAVAILABLE"
            )
            wall_dec = evaluate_regime_aware_wall_exit(
                direction=str(getattr(alert, "direction", "BULLISH")),
                spot=spot_val,
                wall_price=float(wall_px),
                atr_15m=float(atr_15m),
                net_gex_regime=gex_reg,
                wall_oi_change=metrics.get("opposing_wall_oi_change"),
                mlofi_aligned=metrics.get("mlofi_aligned"),
            )
            if wall_dec.action != "UNAVAILABLE":
                advisories["wall_exit"] = wall_dec.to_dict()

        # 2. IV-crush deterioration check for long option positions
        is_opt = is_alert_option_premium_level(alert)
        if is_opt and not is_option_seller(alert):
            entry_iv = metrics.get("entry_iv") or (plan.get("option_plan") or {}).get("iv")
            curr_iv = metrics.get("current_iv") or getattr(alert, "iv", None)
            if entry_iv and curr_iv:
                iv_dec = evaluate_iv_crush_deterioration(
                    entry_iv=float(entry_iv),
                    current_iv=float(curr_iv),
                    pnl_pct=float(getattr(eval_res, "pnl_pct", 0.0) or 0.0),
                    is_option_buyer=True,
                )
                if iv_dec.get("status") != "UNAVAILABLE":
                    advisories["iv_crush"] = iv_dec

        # 3. Post-Dec-7 0DTE 15:00-15:30 IST expiry VWAP^3 convergence tightening
        is_0dte = bool(
            metrics.get("is_0dte")
            or str(getattr(alert, "expiry_type", "") or "").upper() in ("0DTE", "EXPIRY_DAY")
        )
        if is_0dte and spot_val > 0:
            exp_dec = evaluate_expiry_vwap_exit_tightening(
                str(getattr(alert, "symbol", "") or ""),
                live_spot=spot_val,
                is_expiry=True,
                in_profit=float(getattr(eval_res, "pnl_pct", 0.0) or 0.0) > 0.0,
            )
            if exp_dec.get("action") != "NONE":
                advisories["expiry_vwap"] = exp_dec

        # 4. Second-order Vanna/Charm drift bias (model scenario assumption when live Greeks/IV exist)
        opt_plan_d = plan.get("option_plan") if isinstance(plan.get("option_plan"), dict) else {}
        strike_v = getattr(alert, "strike", None) or opt_plan_d.get("strike")
        opt_t = getattr(alert, "option_type", None) or opt_plan_d.get("option_type")
        curr_iv_v = (
            metrics.get("current_iv") or metrics.get("entry_iv") or getattr(alert, "iv", None)
        )
        dte_v = metrics.get("dte") or metrics.get("dte_days")
        if is_opt and spot_val > 0 and strike_v and opt_t and curr_iv_v and dte_v is not None:
            e_iv_v = metrics.get("entry_iv") or curr_iv_v
            vc_dec = evaluate_vanna_charm_exit_adjustment(
                spot=spot_val,
                strike=float(strike_v),
                dte_days=max(0.05, float(dte_v)),
                iv_pct=float(curr_iv_v),
                option_type=str(opt_t),
                direction=str(getattr(alert, "direction", "BULLISH")),
                iv_change_pct=float(curr_iv_v) - float(e_iv_v),
            )
            if vc_dec.get("bias") != "UNAVAILABLE":
                advisories["vanna_charm"] = vc_dec

        # 5. Causal VPIN / OFI microstructure stop contraction (zero fabricated defaults)
        ofi_v = metrics.get("ofi_imbalance")
        vpin_v = (
            metrics.get("vpin") if metrics.get("vpin") is not None else metrics.get("vpin_toxicity")
        )
        if ofi_v is not None or vpin_v is not None:
            ms_dec = evaluate_microstructure_stop_contraction(
                direction=str(getattr(alert, "direction", "BULLISH")),
                ofi_imbalance=float(ofi_v) if ofi_v is not None else None,
                vpin_toxicity=float(vpin_v) if vpin_v is not None else None,
                in_profit=float(getattr(eval_res, "pnl_pct", 0.0) or 0.0) > 0.0,
            )
            if ms_dec.get("action") != "HOLD":
                advisories["microstructure_stop"] = ms_dec

        if not advisories:
            return

        prev_adv = metrics.get("smart_exit_advisory") or {}
        metrics["smart_exit_advisory"] = advisories
        # Emit immutable audit trail only on actionable state transitions
        if hasattr(alert, "record_audit"):
            for k, payload in advisories.items():
                cur_act = payload.get("action") or payload.get("status")
                prev_act = (
                    (prev_adv.get(k) or {}).get("action") or (prev_adv.get(k) or {}).get("status")
                    if isinstance(prev_adv, dict)
                    else None
                )
                if cur_act and cur_act not in ("HOLD", "OK", "NONE") and cur_act != prev_act:
                    alert.record_audit(
                        f"SMART_EXIT_{k.upper()}_{cur_act}",
                        str(payload.get("reason") or f"Smart exit advisory: {cur_act}"),
                        actor="SmartExitPolicy",
                        details=payload,
                    )


# Global singleton instance
trade_lifecycle_manager = TradeLifecycleManager()
