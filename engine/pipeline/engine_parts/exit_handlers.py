"""
engine/pipeline/engine_parts/exit_handlers.py — Exit classification, trailing, stagnation, and session-close exit handlers.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineExitHandlersMixin:
    def _exit_classify(self, state: Any) -> Optional[bool]:
        alert = state.alert
        reason = state.reason
        now_iso = state.now_iso
        loop_context = state.loop_context
        current_ltp = state.current_ltp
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

        from engine.alert_expiry import is_option_seller

        is_opt = aae_facade().is_alert_option_premium_level(alert)

        exit_p = current_ltp or alert.ltp or 0.0

        is_bullish = str(getattr(alert, "direction", "BULLISH")).upper() != "BEARISH"

        if is_opt:
            entry_p = (
                getattr(alert, "initial_entry_premium", None)
                or getattr(alert, "option_premium", None)
                or getattr(alert, "trigger_level", None)
                or getattr(alert, "entry_price", None)
                or 0.0
            )

            is_opt_sell = is_option_seller(alert)

            pts = (
                round(entry_p - exit_p if is_opt_sell else exit_p - entry_p, 2)
                if (entry_p > 0 and exit_p > 0)
                else 0.0
            )

        else:
            entry_p = (
                getattr(alert, "trigger_level", None) or getattr(alert, "entry_price", None) or 0.0
            )

            if not entry_p and alert.actionable_plan:
                if alert.actionable_plan.get("optimal_entry_limit"):
                    try:
                        entry_p = float(alert.actionable_plan["optimal_entry_limit"])

                    except (ValueError, TypeError) as e_conv:
                        logger.debug(
                            f"[auto_alert_engine] optimal_entry_limit float parse error: {e_conv}"
                        )

            if not entry_p:
                entry_p = alert.ltp or 0.0

            pts = (
                round(exit_p - entry_p if is_bullish else entry_p - exit_p, 2)
                if (entry_p > 0 and exit_p > 0)
                else 0.0
            )

        pct = round((pts / entry_p) * 100.0, 1) if entry_p > 0 else 0.0

        is_opt_sell = is_option_seller(alert) if is_opt else False
        is_payoff_up = (not is_opt_sell) if is_opt else is_bullish

        has_trailed_sl = (
            bool(alert.stop_loss and (alert.stop_loss >= entry_p - 0.5))
            if is_payoff_up
            else bool(alert.stop_loss and (alert.stop_loss <= entry_p + 0.5))
        )

        is_breakeven_or_profit_exit = (pts >= -0.5) if (entry_p > 0 and exit_p > 0) else False

        is_neutral_strategy = str(
            getattr(alert, "direction", "") or ""
        ).upper() == "NEUTRAL" or str(getattr(alert, "alert_type", "") or "").upper() in (
            "DEFINED_RISK_NEUTRAL",
            "IRON_CONDOR",
            "CREDIT_SPREAD",
            "SHORT_STRADDLE",
            "SHORT_STRANGLE",
        )
        is_stagnation_exit = (
            "velocity stagnation" in reason.lower() or "stagnation scratch" in reason.lower()
        )

        _reason_low = reason.lower()
        _is_explicit_be_protection = "breakeven protection triggered" in _reason_low
        _is_thesis_invalidation_msg = any(
            tok in _reason_low
            for tok in (
                "thesis failed",
                "thesis invalidated",
                "breached thesis invalidation",
                "catastrophic drawdown",
                "option premium collapsed",
            )
        )
        is_loss_or_thesis_breach = (
            "invalidated" in _reason_low
            or _is_thesis_invalidation_msg
            or (
                entry_p > 0
                and exit_p > 0
                and pts < -0.5
                and not has_hit_t1_plus
                and not has_trailed_sl
                and not _is_explicit_be_protection
            )
        )

        is_trailing_exit = (
            not is_neutral_strategy
            and not is_stagnation_exit
            and bool(getattr(alert, "has_triggered", True))
            and (
                has_hit_t1_plus
                or _is_explicit_be_protection
                or (
                    not is_loss_or_thesis_breach
                    and (
                        has_hit_target
                        or "trailing runner stop" in _reason_low
                        or "trailing stop" in _reason_low
                        or "profit secured" in _reason_low
                        or "breakeven" in _reason_low
                        or (
                            entry_p > 0
                            and exit_p > 0
                            and is_breakeven_or_profit_exit
                            and has_trailed_sl
                        )
                    )
                )
            )
        )

        is_session_close = (
            "session expired" in _reason_low
            or "session cutoff" in _reason_low
            or "cutoff reached" in _reason_low
        )

        is_time_stop = "time-stop expired" in _reason_low

        is_test = (alert.environment == "TEST") or (not alert.is_live)

        tag = "[TEST]" if is_test else "[LIVE]"

        inst_label = (
            alert.contract_symbol
            or f"{alert.symbol} {getattr(alert, 'strike', '') or ''} {getattr(alert, 'option_type', '') or ''}".strip()
        )

        init_sl = (
            getattr(alert, "initial_stop_loss", None) or getattr(alert, "stop_loss", None) or 0.0
        )

        has_anchored_entry = bool(
            (getattr(alert, "trigger_level", None) or 0.0) > 0
            or (getattr(alert, "initial_entry_premium", None) or 0.0) > 0
            or (getattr(alert, "option_premium", None) or 0.0) > 0
        )

        risk = abs(entry_p - init_sl) if (init_sl > 0 and has_anchored_entry) else 0.0

        r_mult = round(pts / risk, 2) if risk > 0 else None
        if "entry_p" in locals():
            state.entry_p = locals()["entry_p"]
        if "exit_p" in locals():
            state.exit_p = locals()["exit_p"]
        if "has_anchored_entry" in locals():
            state.has_anchored_entry = locals()["has_anchored_entry"]
        if "has_hit_t1_plus" in locals():
            state.has_hit_t1_plus = locals()["has_hit_t1_plus"]
        if "inst_label" in locals():
            state.inst_label = locals()["inst_label"]
        if "m" in locals():
            state.m = locals()["m"]
        if "pct" in locals():
            state.pct = locals()["pct"]
        if "pts" in locals():
            state.pts = locals()["pts"]
        if "r_mult" in locals():
            state.r_mult = locals()["r_mult"]
        if "tag" in locals():
            state.tag = locals()["tag"]
        if "has_hit_target" in locals():
            state.has_hit_target = locals()["has_hit_target"]
        if "is_trailing_exit" in locals():
            state.is_trailing_exit = locals()["is_trailing_exit"]
        if "is_stagnation_exit" in locals():
            state.is_stagnation_exit = locals()["is_stagnation_exit"]
        if "is_session_close" in locals():
            state.is_session_close = locals()["is_session_close"]
        if "is_time_stop" in locals():
            state.is_time_stop = locals()["is_time_stop"]
        return None

    def _exit_exec_trailing(self, state: Any) -> Optional[bool]:
        alert = state.alert
        reason = state.reason
        now_iso = state.now_iso
        loop_context = state.loop_context
        exit_p = state.exit_p
        has_anchored_entry = state.has_anchored_entry
        has_hit_t1_plus = state.has_hit_t1_plus
        inst_label = state.inst_label
        pct = state.pct
        pts = state.pts
        r_mult = state.r_mult
        tag = state.tag
        is_profitable_or_t1 = bool(pts > 0 or has_hit_t1_plus)
        with self._lock:
            alert.is_invalidated = False

            alert.stage = "RUNNER_EXIT"

            alert.target_status = "RUNNER_CLOSED" if is_profitable_or_t1 else "BREAKEVEN_CLOSED"

            alert.is_active = False

            alert.should_trail = False

            alert.trailing_decision = "RUNNER_CLOSED" if is_profitable_or_t1 else "BREAKEVEN_CLOSED"

            alert.is_archived = True

            alert.archived_at = now_iso

            alert.archive_reason = reason

            if alert.achieved_milestones is None:
                alert.achieved_milestones = []

            term_ms = "RUNNER_EXIT" if is_profitable_or_t1 else "BREAKEVEN_EXIT"
            if term_ms not in alert.achieved_milestones:
                alert.achieved_milestones.append(term_ms)

            if alert.pnl_pct is None or alert.pnl_pct == 0.0:
                alert.pnl_pct = pct

            alert.locked_profit_pts = max(0.0, pts)

            alert.locked_profit_pct = max(0.0, pct)

            if r_mult is not None and (alert.r_multiple is None or alert.r_multiple == 0.0):
                alert.r_multiple = r_mult

            if is_profitable_or_t1:
                alert.headline = f"🏁 {tag} RUNNER CLOSED (PROFIT SECURED): {inst_label}"

            else:
                alert.headline = f"🛡️ {tag} BREAKEVEN PROTECTION EXIT: {inst_label}"

            alert.summary = reason

            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "RUNNER_CLOSED" if is_profitable_or_t1 else "BREAKEVEN_EXIT",
                    reason,
                    actor="TRAILING_ENGINE",
                    details={
                        "exit_price": exit_p,
                        "pnl_pct": alert.pnl_pct,
                        "r_multiple": alert.r_multiple,
                    },
                )

            self._save(single_alert=alert)

        # Record terminal forward outcome cleanly via single authoritative validator
        if has_anchored_entry:
            try:
                from engine.alert_outcomes import (
                    calculate_blended_forward_outcome,
                    record_terminal_forward_outcome,
                )

                _cb_runner_out = calculate_blended_forward_outcome(alert, exit_p)
                record_terminal_forward_outcome(alert, _cb_runner_out, event="RUNNER_EXIT")
            except Exception as e_cb:
                logger.debug(
                    f"[AutoAlertEngine] Error recording runner exit to detector circuit breaker: {e_cb}"
                )

        self._dispatch(alert)

        logger.info(
            f"[AutoAlertEngine] Alert {alert.alert_id} RUNNER EXIT ({loop_context}): {reason}"
        )

        return False
        if "calculate_blended_forward_outcome" in locals():
            state.calculate_blended_forward_outcome = locals()["calculate_blended_forward_outcome"]
        if "exit_p" in locals():
            state.exit_p = locals()["exit_p"]
        if "inst_label" in locals():
            state.inst_label = locals()["inst_label"]
        if "pct" in locals():
            state.pct = locals()["pct"]
        if "r_mult" in locals():
            state.r_mult = locals()["r_mult"]
        if "record_terminal_forward_outcome" in locals():
            state.record_terminal_forward_outcome = locals()["record_terminal_forward_outcome"]
        if "tag" in locals():
            state.tag = locals()["tag"]
        return True

    def _exit_exec_stagnation(self, state: Any) -> Optional[bool]:
        alert = state.alert
        reason = state.reason
        now_iso = state.now_iso
        loop_context = state.loop_context
        calculate_blended_forward_outcome = state.calculate_blended_forward_outcome
        entry_p = state.entry_p
        exit_p = state.exit_p
        inst_label = state.inst_label
        pct = state.pct
        r_mult = state.r_mult
        record_terminal_forward_outcome = state.record_terminal_forward_outcome
        tag = state.tag
        with self._lock:
            alert.is_invalidated = False

            alert.stage = "TIME_STOP_EXIT"

            alert.target_status = "STAGNATION_SCRATCH"

            alert.milestone_type = "TIME_STOP_EXIT"

            alert.is_active = False

            alert.should_trail = False

            alert.trailing_decision = "STAGNATION_SCRATCH"

            alert.is_archived = True

            alert.archived_at = now_iso

            alert.archive_reason = reason

            alert.invalidation_reason = reason

            if alert.achieved_milestones is None:
                alert.achieved_milestones = []

            if "STAGNATION_SCRATCH" not in alert.achieved_milestones:
                alert.achieved_milestones.append("STAGNATION_SCRATCH")

            if exit_p > 0 and entry_p > 0:
                alert.pnl_pct = pct
            elif alert.pnl_pct is None:
                alert.pnl_pct = pct

            if r_mult is not None:
                alert.r_multiple = r_mult

            pnl_str = f" ({alert.pnl_pct:+.1f}%)" if alert.pnl_pct is not None else ""

            is_stagnation_loss = bool(
                (alert.pnl_pct is not None and alert.pnl_pct <= -15.0)
                or (r_mult is not None and r_mult <= -0.8)
            )
            if is_stagnation_loss:
                alert.headline = f"⏱️ {tag} VELOCITY TIME-STOP LOSS{pnl_str}: {inst_label}"
                alert.target_status = "VELOCITY_LOSS"
                alert.trailing_decision = "VELOCITY_LOSS"
            else:
                alert.headline = f"⏱️ {tag} VELOCITY STAGNATION SCRATCH{pnl_str}: {inst_label}"

            alert.summary = reason

            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "TIME_STOP_EXIT",
                    reason,
                    actor="VELOCITY_ENGINE",
                    details={
                        "exit_price": exit_p,
                        "pnl_pct": alert.pnl_pct,
                        "r_multiple": alert.r_multiple,
                    },
                )

            self._save(single_alert=alert)

        # Record outcome in detector circuit breaker via terminal outcome validator
        try:
            from engine.alert_outcomes import (
                calculate_blended_forward_outcome,
                record_terminal_forward_outcome,
            )

            _cb_ts_out = calculate_blended_forward_outcome(alert, exit_p)
            record_terminal_forward_outcome(alert, _cb_ts_out, event="TIME_STOP_EXIT")
        except Exception as e_cb:
            logger.debug(f"[AutoAlertEngine] Circuit breaker recording error: {e_cb}")

        self._dispatch(alert)

        logger.info(
            f"[AutoAlertEngine] Alert {alert.alert_id} STAGNATION EXIT ({loop_context}): {reason}"
        )

        return is_stagnation_loss
        if "calculate_blended_forward_outcome" in locals():
            state.calculate_blended_forward_outcome = locals()["calculate_blended_forward_outcome"]
        if "entry_p" in locals():
            state.entry_p = locals()["entry_p"]
        if "exit_p" in locals():
            state.exit_p = locals()["exit_p"]
        if "inst_label" in locals():
            state.inst_label = locals()["inst_label"]
        if "pct" in locals():
            state.pct = locals()["pct"]
        if "pnl_str" in locals():
            state.pnl_str = locals()["pnl_str"]
        if "r_mult" in locals():
            state.r_mult = locals()["r_mult"]
        if "record_terminal_forward_outcome" in locals():
            state.record_terminal_forward_outcome = locals()["record_terminal_forward_outcome"]
        if "tag" in locals():
            state.tag = locals()["tag"]
        return True

    def _exit_exec_session_close(self, state: Any) -> Optional[bool]:
        alert = state.alert
        reason = state.reason
        now_iso = state.now_iso
        loop_context = state.loop_context
        calculate_blended_forward_outcome = state.calculate_blended_forward_outcome
        entry_p = state.entry_p
        exit_p = state.exit_p
        inst_label = state.inst_label
        pct = state.pct
        pnl_str = state.pnl_str
        r_mult = state.r_mult
        record_terminal_forward_outcome = state.record_terminal_forward_outcome
        tag = state.tag
        with self._lock:
            alert.is_invalidated = False

            alert.stage = "SESSION_CLOSE_EXIT"

            alert.target_status = "SESSION_CLOSE_EXIT"

            alert.milestone_type = "SESSION_CLOSE_EXIT"

            alert.is_active = False

            alert.should_trail = False

            alert.trailing_decision = "SESSION_CLOSE_EXIT"

            alert.is_archived = True

            alert.archived_at = now_iso

            alert.archive_reason = reason

            if alert.achieved_milestones is None:
                alert.achieved_milestones = []

            if "SESSION_CLOSE_EXIT" not in alert.achieved_milestones:
                alert.achieved_milestones.append("SESSION_CLOSE_EXIT")

            if exit_p > 0 and entry_p > 0:
                alert.pnl_pct = pct
            elif alert.pnl_pct is None:
                alert.pnl_pct = pct

            if r_mult is not None:
                alert.r_multiple = r_mult

            pnl_str = f" ({alert.pnl_pct:+.1f}%)" if alert.pnl_pct is not None else ""

            alert.headline = f"🌙 {tag} INTRADAY SESSION CLOSE EXIT{pnl_str}: {inst_label}"

            alert.summary = reason

            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "SESSION_CLOSE_EXIT",
                    reason,
                    actor="SESSION_ENGINE",
                    details={
                        "exit_price": exit_p,
                        "pnl_pct": alert.pnl_pct,
                        "r_multiple": alert.r_multiple,
                    },
                )

            self._save(single_alert=alert)

        # Record terminal forward outcome on session close exit
        try:
            from engine.alert_outcomes import (
                calculate_blended_forward_outcome,
                record_terminal_forward_outcome,
            )

            _cb_sc_out = calculate_blended_forward_outcome(alert, exit_p)
            record_terminal_forward_outcome(alert, _cb_sc_out, event="SESSION_CLOSE_EXIT")
        except Exception as e_cb:
            logger.debug(f"[AutoAlertEngine] Session close circuit breaker recording error: {e_cb}")

        self._dispatch(alert)

        logger.info(
            f"[AutoAlertEngine] Alert {alert.alert_id} SESSION CLOSE EXIT ({loop_context}): {reason}"
        )

        return False
        if "calculate_blended_forward_outcome" in locals():
            state.calculate_blended_forward_outcome = locals()["calculate_blended_forward_outcome"]
        if "exit_p" in locals():
            state.exit_p = locals()["exit_p"]
        if "pct" in locals():
            state.pct = locals()["pct"]
        if "r_mult" in locals():
            state.r_mult = locals()["r_mult"]
        if "record_terminal_forward_outcome" in locals():
            state.record_terminal_forward_outcome = locals()["record_terminal_forward_outcome"]
        if "tag" in locals():
            state.tag = locals()["tag"]
        return True
