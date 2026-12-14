"""
engine/pipeline/engine_parts/exit_execution.py — Time-stop, post-target, hard-stop exit execution and orchestrator.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineExitExecutionMixin:
    def _exit_exec_time_stop(self, state: Any) -> Optional[bool]:
        alert = state.alert
        reason = state.reason
        now_iso = state.now_iso
        loop_context = state.loop_context
        tag = state.tag
        with self._lock:
            alert.is_invalidated = False

            alert.stage = "EXPIRED"

            alert.target_status = "TIME_EXPIRED"

            alert.is_active = False

            alert.should_trail = False

            alert.trailing_decision = "TIME_EXPIRED"

            alert.is_archived = True

            alert.archived_at = now_iso

            alert.archive_reason = reason

            alert.invalidation_reason = reason

            alert.r_multiple = 0.0

            alert.pnl_pct = 0.0

            if alert.achieved_milestones is None:
                alert.achieved_milestones = []

            if "TIME_EXPIRED" not in alert.achieved_milestones:
                alert.achieved_milestones.append("TIME_EXPIRED")

            alert.headline = f"⏱️ {tag} TIME-STOP EXPIRED: {alert.symbol}"

            alert.summary = reason

            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "TIME_STOP_EXPIRED",
                    reason,
                    actor="TIME_STOP_ENGINE",
                    details={"reason": reason},
                )

            self._save()

        self._dispatch(alert)

        logger.info(
            f"[AutoAlertEngine] Alert {alert.alert_id} TIME-STOP EXPIRED ({loop_context}): {reason}"
        )
        if "tag" in locals():
            state.tag = locals()["tag"]
        return True

    def _exit_exec_post_target(self, state: Any) -> Optional[bool]:
        alert = state.alert
        reason = state.reason
        now_iso = state.now_iso
        loop_context = state.loop_context
        exit_p = state.exit_p
        tag = state.tag
        with self._lock:
            alert.is_invalidated = True

            alert.stage = "EXPIRED"

            alert.target_status = "SETUP_DISQUALIFIED"

            alert.is_active = False

            alert.should_trail = False

            alert.trailing_decision = "SETUP_DISQUALIFIED"

            alert.is_archived = True

            alert.archived_at = now_iso

            alert.archive_reason = f"Setup Disqualified: Anchor breached before trigger was reached. Trade was never entered ({reason})."

            alert.invalidation_reason = alert.archive_reason

            alert.r_multiple = None

            alert.pnl_pct = None

            if alert.achieved_milestones is None:
                alert.achieved_milestones = []

            if "SETUP_DISQUALIFIED" not in alert.achieved_milestones:
                alert.achieved_milestones.append("SETUP_DISQUALIFIED")

            alert.headline = (
                f"🛑 {tag} SETUP DISQUALIFIED: {alert.symbol} (Untriggered Invalidation)"
            )

            alert.summary = alert.archive_reason

            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "SETUP_DISQUALIFIED",
                    alert.archive_reason,
                    actor="INTERCEPTION_RADAR",
                    details={
                        "reason": reason,
                        "exit_price": exit_p,
                        "r_multiple": 0.0,
                        "pnl_pct": 0.0,
                    },
                )

            self._save(single_alert=alert)

        self._dispatch(alert)

        logger.info(
            f"[AutoAlertEngine] Alert {alert.alert_id} SETUP DISQUALIFIED ({loop_context}): {reason} (Trade was never entered, PnL=0.0R)"
        )

        return True
        if "exit_p" in locals():
            state.exit_p = locals()["exit_p"]
        if "tag" in locals():
            state.tag = locals()["tag"]
        return True

    def _exit_exec_hard_stop(self, state: Any) -> Optional[bool]:
        alert = state.alert
        reason = state.reason
        now_iso = state.now_iso
        loop_context = state.loop_context
        calculate_blended_forward_outcome = state.calculate_blended_forward_outcome
        exit_p = state.exit_p
        m = state.m
        pct = state.pct
        r_mult = state.r_mult
        record_terminal_forward_outcome = state.record_terminal_forward_outcome
        tag = state.tag
        exit_micro = None

        try:
            from market.order_book import get_depth_book

            lookup_sym = getattr(alert, "contract_symbol", None) or getattr(alert, "symbol", "")

            depth = get_depth_book(lookup_sym)

            if depth and (depth.best_bid > 0 or depth.best_ask > 0):
                spread_bps = (
                    round(
                        ((depth.best_ask - depth.best_bid) / max(0.01, depth.mid_price)) * 10000,
                        1,
                    )
                    if depth.mid_price > 0
                    else 0.0
                )

                bids = getattr(depth, "bids", []) or []

                asks = getattr(depth, "asks", []) or []

                is_bull = (
                    alert.direction in ("BULLISH", "LONG", "BUY")
                    or getattr(alert, "option_type", "") == "CE"
                )

                target_levels = asks if is_bull else bids

                wall_detected = False

                wall_side = None

                wall_qty = 0

                wall_price = 0.0

                wall_ratio = 1.0

                if target_levels:
                    qtys = [float(lvl.qty) for lvl in target_levels[:5]]

                    avg_q = sum(qtys) / max(1, len(qtys))

                    max_q = max(qtys)

                    if avg_q > 0 and (max_q / avg_q >= 2.8) and max_q >= 100:
                        wall_detected = True

                        wall_side = "ASK" if is_bull else "BID"

                        wall_qty = int(max_q)

                        wall_ratio = round(max_q / avg_q, 2)

                        wall_lvl = next(
                            (lvl for lvl in target_levels[:5] if lvl.qty == max_q), None
                        )

                        if wall_lvl:
                            wall_price = float(wall_lvl.price)

                exit_micro = {
                    "symbol": lookup_sym,
                    "captured_at": now_iso,
                    "best_bid": float(depth.best_bid),
                    "best_ask": float(depth.best_ask),
                    "mid_price": float(depth.mid_price),
                    "spread_bps": spread_bps,
                    "obi_5": float(depth.obi(5)),
                    "obi_50": float(depth.obi(50)),
                    "has_resting_wall": wall_detected,
                    "wall_side": wall_side,
                    "wall_qty": wall_qty,
                    "wall_price": wall_price,
                    "wall_ratio": wall_ratio,
                }

                alert.exit_microstructure = exit_micro

                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}

                alert.metrics["exit_microstructure"] = exit_micro

        except Exception as e_depth:
            logger.debug(f"[AutoAlertEngine] Depth capture error for {alert.symbol}: {e_depth}")

        pm_dict = None

        try:
            from engine.learning_engine import pattern_learning_engine

            pm = pattern_learning_engine.conduct_invalidation_post_mortem(
                alert, exit_price=exit_p, exchange=alert.exchange
            )

            pm_dict = pm.to_dict()

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Post-mortem error for {alert.symbol}: {e}")

        with self._lock:
            alert.is_invalidated = True

            alert.is_active = False

            alert.invalidation_reason = reason

            alert.invalidated_at = now_iso

            alert.stage = "INVALIDATED"

            alert.target_status = "INVALIDATED"

            clean_sym = self._clean_sym(alert.symbol)

            self._directional_quarantine[clean_sym] = (aae_facade().time.time(), alert.direction)

            underlying = (
                (alert.metrics or {}).get("underlying") if isinstance(alert.metrics, dict) else None
            )

            if not underlying:
                for idx_k in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                ):
                    if clean_sym.startswith(idx_k):
                        underlying = idx_k

                        break

            if not underlying:
                try:
                    from market.quotes import _OPTION_PATTERN

                    m = _OPTION_PATTERN.match(clean_sym)

                    if m:
                        underlying = m.group(1)

                except Exception as e:
                    logger.debug(f"[AutoAlertEngine] Option pattern match suppressed: {e}")

            if underlying:
                und_str = str(underlying).upper()

                self._directional_quarantine[und_str] = (
                    aae_facade().time.time(),
                    alert.direction,
                )

            # Track failure history for directional circuit breaker

            if not hasattr(self, "_directional_failure_history"):
                self._directional_failure_history = {}

            d_key = (clean_sym, (alert.direction or "").upper())

            if d_key not in self._directional_failure_history:
                self._directional_failure_history[d_key] = []

            self._directional_failure_history[d_key].append(aae_facade().time.time())

            if underlying:
                und_key = (str(underlying).upper(), (alert.direction or "").upper())

                if und_key not in self._directional_failure_history:
                    self._directional_failure_history[und_key] = []

                self._directional_failure_history[und_key].append(aae_facade().time.time())

            # Post-stop specific strike lockout (120 minutes)

            if not hasattr(self, "_stopped_strike_quarantine"):
                self._stopped_strike_quarantine = {}

            if alert.strike and getattr(alert, "option_type", None):
                opt_tag = f"{str(underlying).upper() if underlying else clean_sym}_{aae_facade().format_strike(alert.strike).replace('.', 'p')}_{alert.option_type.upper()}"

                self._stopped_strike_quarantine[opt_tag] = aae_facade().time.time()

            if alert.contract_symbol:
                self._stopped_strike_quarantine[alert.contract_symbol.upper()] = (
                    aae_facade().time.time()
                )

            if alert.achieved_milestones is None:
                alert.achieved_milestones = []

            if "INVALIDATED" not in alert.achieved_milestones:
                alert.achieved_milestones.append("INVALIDATED")

            alert.should_trail = False

            alert.trailing_decision = "INVALIDATED"

            alert.pnl_pct = pct

            alert.r_multiple = r_mult if r_mult is not None else -1.0

            alert.is_archived = True

            alert.archived_at = now_iso

            alert.archive_reason = reason

            if pm_dict:
                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}

                alert.metrics["post_mortem"] = pm_dict

            alert.headline = (
                f"⚠️ {tag} VIEW INVALIDATED: {alert.symbol} {alert.alert_type.replace('_', ' ')}"
            )

            alert.summary = reason

            if hasattr(alert, "record_audit"):
                inv_details = {
                    "exit_price": exit_p,
                    "pnl_pct": alert.pnl_pct,
                    "r_multiple": alert.r_multiple,
                    "reason": reason,
                }

                if exit_micro:
                    inv_details["exit_microstructure"] = exit_micro

                alert.record_audit(
                    "INVALIDATED",
                    reason,
                    actor="INVALIDATION_ENGINE",
                    details=inv_details,
                )

                if exit_micro:
                    alert.record_audit(
                        "EXIT_MICROSTRUCTURE",
                        f"Microstructure at SL: OBI50={exit_micro['obi_50']:+.2f}, Spread={exit_micro['spread_bps']:.1f}bps, Wall={exit_micro['has_resting_wall']}",
                        actor="L2_L3_PROFILER",
                        details=exit_micro,
                    )

            self._save(single_alert=alert)

        # Invalidate any recorded pattern outcomes

        try:
            from engine.learning_engine import pattern_learning_engine

            pattern_learning_engine.invalidate_alert_outcomes(alert.alert_id, reason=reason)

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] Error invalidating pattern outcomes: {e}")

        # Record outcome in detector circuit breaker via terminal outcome validator
        try:
            from engine.alert_outcomes import (
                calculate_blended_forward_outcome,
                record_terminal_forward_outcome,
            )

            _cb_inv_out = calculate_blended_forward_outcome(alert, exit_p)
            record_terminal_forward_outcome(alert, _cb_inv_out, event="INVALIDATED")
        except Exception as e_cb:
            logger.debug(
                f"[AutoAlertEngine] Error recording outcome to detector circuit breaker: {e_cb}"
            )

        self._dispatch(alert)

        logger.warning(
            f"[AutoAlertEngine] Alert {alert.alert_id} INVALIDATED ({loop_context}): {reason}"
        )

        # Evaluate Wyckoff Trap Inversion (Spring / Turtle Soup)

        try:
            self._evaluate_wyckoff_trap_inversion(alert, reason, exit_p, now_iso)

        except Exception as e_inv:
            logger.debug(f"[AutoAlertEngine] Wyckoff trap inversion evaluation bypassed: {e_inv}")

        return True

    def _execute_alert_exit_body(
        self,
        alert: AutoAlert,
        reason: str,
        current_ltp: Optional[float] = None,
        now_iso: Optional[str] = None,
        loop_context: str = "Batch",
    ) -> bool:
        """Classify and execute terminal or trailing alert exit lifecycle transitions."""
        from engine.pipeline.engine_parts.exit_state import ExitExecState

        state = ExitExecState(
            alert=alert,
            reason=reason,
            current_ltp=current_ltp,
            now_iso=now_iso,
            loop_context=loop_context,
        )
        self._exit_classify(state)
        is_trailing_exit = state.is_trailing_exit
        is_stagnation_exit = state.is_stagnation_exit
        is_session_close = state.is_session_close
        is_time_stop = state.is_time_stop
        has_hit_target = state.has_hit_target
        if is_trailing_exit:
            return bool(self._exit_exec_trailing(state))
        if is_stagnation_exit:
            return bool(self._exit_exec_stagnation(state))
        if is_session_close:
            return bool(self._exit_exec_session_close(state))
        if is_time_stop:
            return bool(self._exit_exec_time_stop(state))
        if (
            "invalidated prior to trigger" in reason.lower()
            or "never entered" in reason.lower()
            or (
                not getattr(alert, "has_triggered", True)
                and alert.stage in ("STALK", "EARLY_WARNING", "PRIMED")
                and (not has_hit_target)
            )
        ):
            return bool(self._exit_exec_post_target(state))
        return bool(self._exit_exec_hard_stop(state))
