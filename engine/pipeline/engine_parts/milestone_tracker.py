"""
engine/pipeline/engine_parts/milestone_tracker.py — Target achievement tracking and trailing stop ratcheting.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineMilestoneTrackerMixin:
    def _apply_milestone_evaluation(
        self,
        alert: AutoAlert,
        eval_res: Any,
        cur_quote_ltp: float,
        now_ts: float,
    ) -> bool:
        """

        Atomically applies, records, logs, and dispatches an alert milestone evaluation.

        Delegates milestone integrity and state transitions to TradeLifecycleManager.

        """

        if not eval_res or not eval_res.new_milestone:
            return False

        # Fail-closed milestone integrity check

        is_valid, veto_reason = self.validate_milestone_integrity(
            alert, cur_quote_ltp=cur_quote_ltp, milestone=eval_res.new_milestone
        )

        if not is_valid:
            last_rejection = getattr(alert, "_last_integrity_veto_ts", 0.0)

            if (now_ts - last_rejection) >= 300.0:
                alert._last_integrity_veto_ts = now_ts

                logger.info(
                    f"[AutoAlertEngine] 🛡️ Milestone {eval_res.new_milestone} held by integrity gate for {alert.symbol} (LTP: {cur_quote_ltp}): {veto_reason}"
                )

            return False

        # Cooldown check for trailing updates (suppress repeat within 5 minutes)

        if eval_res.new_milestone == "TRAILING_UPDATE":
            last_alert_time = alert.last_trail_alert_time or 0.0

            if (now_ts - last_alert_time) < 300.0:
                return False

        with self._lock:
            now_str = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

            self._lifecycle.apply_milestone_state(
                alert, eval_res, cur_quote_ltp=cur_quote_ltp, now_ts=now_ts, now_str=now_str
            )

            try:
                self._save(single_alert=alert)

            except TypeError:
                self._save()

        self._dispatch(alert)

        logger.info(
            f"[AutoAlertEngine] Alert {alert.alert_id} milestone {eval_res.new_milestone}: {eval_res.trailing_decision}"
        )

        return True

    def check_and_alert_targets_and_trailing(
        self,
        exchanges: Optional[list[str]] = None,
        quotes_map: Optional[dict[str, float]] = None,
        skip_early_warning_check: bool = False,
    ) -> list[AutoAlert]:
        """

        Scans all active (non-invalidated, non-completed) alerts against live quotes to evaluate:

          1. Target milestones (Target 1 / Breakeven vs Final Target).

          2. Trailing stop ratchets.

        Dispatches high-priority target & trailing alerts with strict deduplication.

        Optionally filters by list of active exchange names (e.g. ['NSE', 'NFO']).

        """

        # First, check and ignite any pending early warnings that crossed trigger levels

        if not skip_early_warning_check:
            self.check_and_ignite_early_warnings(exchanges=exchanges, quotes_map=quotes_map)

        now_ts = aae_facade().time.time()

        is_test_runner = (
            ("PYTEST_CURRENT_TEST" in os.environ)
            or (os.environ.get("CHANAKYA_TESTING") == "1")
            or (os.environ.get("DEPLOY_MODE") == "test")
        )

        # Throttled session boundary reviews (run at most once per 60 seconds in live trading)

        if not is_test_runner and (now_ts - getattr(self, "_last_session_check_ts", 0.0)) > 60.0:
            self._last_session_check_ts = now_ts

            # Automatically resolve expired intraday alerts if session has closed (post 15:30 IST)

            self.resolve_session_end_alerts()

            try:
                from engine.paper import PaperBroker

                PaperBroker().square_off_intraday_positions()

            except Exception as e_paper_sq:
                logger.debug(f"[AutoAlertEngine] Paper auto-square-off check: {e_paper_sq}")

            # Check and broadcast 15:10 IST pre-squareoff advisory for open intraday positions

            self.check_session_closing_warning()

            # Check and broadcast 15:35 IST automated EOD session performance review

            self.check_eod_session_review()

        updated_alerts: list[AutoAlert] = []

        exch_filter = {e.upper() for e in exchanges} if exchanges else None

        with self._lock:
            active_alerts = [
                a
                for a in self._alerts
                if not a.is_invalidated
                and not a.is_archived
                and a.stage
                not in (
                    "INVALIDATED",
                    "COMPLETED",
                    "EXPIRED",
                    "TARGET_ACHIEVED",
                    "RUNNER_EXIT",
                )
                and not (a.environment == "TEST" or not a.is_live)
                and (not exch_filter or (a.exchange or "NSE").upper() in exch_filter)
            ]

        # Batch-refresh all unique symbols in ONE get_quote() call before the loop if not provided.

        # Both underlying symbol and option contract_symbol are fetched in the same batch.

        tgt_ltp_batch = (
            quotes_map if quotes_map is not None else self._batch_refresh_quotes(active_alerts)
        )

        for alert in active_alerts:
            try:
                # Resolve LTP from pre-fetched batch map — O(1), no network call

                lookup_sym = self._lookup_sym(alert)

                cur_quote_ltp = tgt_ltp_batch.get(lookup_sym)

                if cur_quote_ltp and cur_quote_ltp > 0:
                    alert.ltp = cur_quote_ltp

                # Also refresh option premium if contract_symbol is present on an underlying alert

                if alert.contract_symbol and not aae_facade().is_alert_option_premium_level(alert):
                    opt_ltp = tgt_ltp_batch.get(alert.contract_symbol)

                    if opt_ltp and opt_ltp > 0:
                        alert.option_premium = opt_ltp

                        if alert.no_chase_boundary and alert.no_chase_boundary > (opt_ltp * 1.35):
                            if getattr(alert, "spot_no_chase_boundary", None) is None:
                                alert.spot_no_chase_boundary = alert.no_chase_boundary

                            is_buy = str(alert.direction).upper() in ("BULLISH", "BUY") or (
                                getattr(alert, "option_type", None) == "CE"
                            )

                            alert.no_chase_boundary = (
                                round(opt_ltp * 1.05, 2) if is_buy else round(opt_ltp * 0.95, 2)
                            )

                elif aae_facade().is_alert_option_premium_level(alert):
                    if cur_quote_ltp and cur_quote_ltp > 0:
                        alert.option_premium = cur_quote_ltp

                        if alert.no_chase_boundary and alert.no_chase_boundary > (
                            cur_quote_ltp * 1.35
                        ):
                            if getattr(alert, "spot_no_chase_boundary", None) is None:
                                alert.spot_no_chase_boundary = alert.no_chase_boundary

                            is_buy = str(alert.direction).upper() in ("BULLISH", "BUY") or (
                                getattr(alert, "option_type", None) == "CE"
                            )

                            alert.no_chase_boundary = (
                                round(cur_quote_ltp * 1.05, 2)
                                if is_buy
                                else round(cur_quote_ltp * 0.95, 2)
                            )

                    u_sym = (
                        (alert.symbol or "")
                        .replace("NIFTY 50", "NIFTY")
                        .replace("NIFTY BANK", "BANKNIFTY")
                        .strip()
                    )

                    exch = alert.exchange or "NSE"

                    live_spot = (
                        tgt_ltp_batch.get(f"{exch}:{u_sym}")
                        or tgt_ltp_batch.get(u_sym)
                        or tgt_ltp_batch.get(alert.symbol)
                    )

                    if live_spot and live_spot > 0:
                        alert.underlying_spot = live_spot

                # Spread-specific in-flight lifecycle evaluation

                has_hedge = bool(
                    (alert.actionable_plan or {}).get("hedge_plan")
                    or (alert.metrics or {}).get("hedge_plan")
                )

                if has_hedge:
                    try:
                        from engine.options_hedging import evaluate_spread_in_flight

                        # Resolve live underlying spot

                        u_sym = (
                            (alert.symbol or "")
                            .replace("NIFTY 50", "NIFTY")
                            .replace("NIFTY BANK", "BANKNIFTY")
                            .strip()
                        )

                        exch = alert.exchange or "NSE"

                        live_spot = (
                            tgt_ltp_batch.get(f"{exch}:{u_sym}")
                            or tgt_ltp_batch.get(u_sym)
                            or tgt_ltp_batch.get(alert.symbol)
                        )

                        if live_spot and live_spot > 0:
                            alert.underlying_spot = live_spot

                        spread_res = evaluate_spread_in_flight(
                            alert,
                            current_ltp=live_spot or cur_quote_ltp,
                            quotes_map=tgt_ltp_batch,
                        )

                        if (
                            spread_res
                            and spread_res.triggered
                            and spread_res.milestone_type not in (alert.achieved_milestones or [])
                        ):
                            with self._lock:
                                now_str = (
                                    aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
                                )

                                alert.updated_at = now_str

                                if not getattr(alert, "triggered_at", None):
                                    alert.triggered_at = now_str

                                if alert.achieved_milestones is None:
                                    alert.achieved_milestones = []

                                alert.achieved_milestones.append(spread_res.milestone_type)

                                alert.stage = spread_res.milestone_type

                                alert.target_status = spread_res.milestone_type

                                alert.headline = spread_res.headline

                                alert.summary = spread_res.summary

                                alert.trailing_decision = spread_res.coaching_decision

                                alert.pnl_pts = spread_res.pnl_pts

                                alert.pnl_pct = spread_res.pnl_pct

                                alert.spread_net_value = spread_res.current_net_value

                                self._save()

                            self._dispatch(alert)

                            updated_alerts.append(alert)

                            logger.info(
                                f"[AutoAlertEngine] Alert {alert.alert_id} spread milestone {spread_res.milestone_type}: {spread_res.coaching_decision}"
                            )

                            continue

                    except Exception as e_sp:
                        logger.debug(
                            f"[AutoAlertEngine] Spread eval error for {alert.symbol}: {e_sp}"
                        )

                else:
                    # In-flight dynamic evaluation for naked options (Pillar 1: Free-Roll Conversion)

                    is_opt = (
                        aae_facade().is_alert_option_premium_level(alert)
                        or bool(getattr(alert, "option_type", None))
                        or any(
                            x in str(getattr(alert, "contract_symbol", "") or "")
                            for x in ("CE", "PE")
                        )
                    )

                    if is_opt and "CONVERT_TO_FREE_ROLL" not in (alert.achieved_milestones or []):
                        try:
                            from engine.options_hedging import evaluate_naked_option_free_roll

                            u_sym = (
                                (alert.symbol or "")
                                .replace("NIFTY 50", "NIFTY")
                                .replace("NIFTY BANK", "BANKNIFTY")
                                .strip()
                            )

                            exch = alert.exchange or "NSE"

                            live_spot = (
                                tgt_ltp_batch.get(f"{exch}:{u_sym}")
                                or tgt_ltp_batch.get(u_sym)
                                or tgt_ltp_batch.get(alert.symbol)
                                or getattr(alert, "underlying_spot", 0.0)
                                or 0.0
                            )

                            free_roll_res = evaluate_naked_option_free_roll(
                                alert,
                                current_ltp=cur_quote_ltp,
                                spot_price=live_spot,
                            )

                            if free_roll_res and free_roll_res.get("eligible"):
                                with self._lock:
                                    now_str = (
                                        aae_facade()
                                        .datetime.now(IST)
                                        .strftime("%Y-%m-%d %H:%M:%S IST")
                                    )

                                    alert.updated_at = now_str

                                    if not getattr(alert, "triggered_at", None):
                                        alert.triggered_at = now_str

                                    if alert.achieved_milestones is None:
                                        alert.achieved_milestones = []

                                    alert.achieved_milestones.append("CONVERT_TO_FREE_ROLL")

                                    alert.stage = "CONVERT_TO_FREE_ROLL"

                                    alert.target_status = "CONVERT_TO_FREE_ROLL"

                                    _is_free_roll_zero_risk = bool(
                                        free_roll_res.get("is_guaranteed_profit")
                                    )
                                    _net_locked = float(
                                        free_roll_res.get("net_locked_profit_pts", 0.0) or 0.0
                                    )
                                    _max_payoff = float(
                                        free_roll_res.get("max_upside_profit_pts", 0.0) or 0.0
                                    )

                                    alert.headline = (
                                        f"🛡️ Free-Roll Wing Lock: Convert {alert.symbol} naked option into zero-downside spread"
                                        if _is_free_roll_zero_risk
                                        else f"🛡️ Free-Roll Wing Lock: Convert {alert.symbol} naked option to de-risked vertical spread"
                                    )

                                    alert.summary = free_roll_res.get("recommendation", "")

                                    alert.trailing_decision = (
                                        f"CONVERT TO SPREAD: Sell {free_roll_res.get('short_strike_candidate', 0):,.0f} "
                                        f"{free_roll_res.get('option_type', '')} @ ~₹{free_roll_res.get('estimated_credit_collected', 0):,.1f} "
                                        + (
                                            f"to lock +₹{_net_locked:,.1f}/sh profit with zero downside risk (Max payoff: ₹{_max_payoff:,.1f}/sh)."
                                            if _is_free_roll_zero_risk
                                            else f"reducing remaining max risk to ₹{abs(_net_locked):,.1f}/sh (Max payoff: ₹{_max_payoff:,.1f}/sh)."
                                        )
                                    )

                                    alert.pnl_pts = free_roll_res.get("pnl_pts", 0.0)

                                    alert.pnl_pct = free_roll_res.get("pnl_pct", 0.0)

                                    alert.locked_profit_pts = free_roll_res.get(
                                        "net_locked_profit_pts", 0.0
                                    )

                                    alert.locked_profit_pct = free_roll_res.get("pnl_pct", 0.0)

                                    if not alert.actionable_plan:
                                        alert.actionable_plan = {}

                                    alert.actionable_plan["free_roll_plan"] = free_roll_res

                                    c_strike = free_roll_res.get("short_strike_candidate", 0)

                                    c_opt = free_roll_res.get("option_type", "")

                                    alert.actionable_plan["hedge_ticket"] = {
                                        "action": "SELL",
                                        "symbol": f"{u_sym}{c_strike:,.0f}{c_opt}".replace(",", ""),
                                        "strike": c_strike,
                                        "option_type": c_opt,
                                        "limit_price": free_roll_res.get(
                                            "estimated_credit_collected", 0.0
                                        ),
                                        "order_type": "LIMIT",
                                        "shares": getattr(alert, "shares", 0)
                                        or getattr(alert, "lot_size", 1),
                                    }

                                    if not alert.metrics:
                                        alert.metrics = {}

                                    alert.metrics["free_roll_conversion"] = free_roll_res

                                    if hasattr(alert, "record_audit"):
                                        alert.record_audit(
                                            event_type="FREE_ROLL_WING_LOCK_ELIGIBLE",
                                            message=free_roll_res.get("recommendation", ""),
                                            actor="AUTO_ALERT_ENGINE",
                                            details={
                                                "eligible": True,
                                                "action": "CONVERT_TO_FREE_ROLL",
                                            },
                                        )

                                    self._save()

                                self._dispatch(alert)

                                updated_alerts.append(alert)

                                logger.info(
                                    f"[AutoAlertEngine] Alert {alert.alert_id} free-roll milestone: {free_roll_res.get('recommendation')}"
                                )

                                continue

                        except Exception as e_fr:
                            logger.debug(
                                f"[AutoAlertEngine] Free-roll eval error for {alert.symbol}: {e_fr}"
                            )

                # Fast delta filter: skip redundant evaluation if price hasn't shifted significantly

                # and price is far from stop_loss and target levels

                last_eval_ltp = getattr(alert, "_last_eval_ltp", None)

                if last_eval_ltp is not None and cur_quote_ltp:
                    rel_diff = abs(cur_quote_ltp - last_eval_ltp) / max(last_eval_ltp, 1e-6)

                    if rel_diff < 0.0005:
                        near_sl = alert.stop_loss and (
                            abs(cur_quote_ltp - alert.stop_loss) / max(cur_quote_ltp, 1e-6) < 0.003
                        )

                        near_tgt = alert.target_level and (
                            abs(cur_quote_ltp - alert.target_level) / max(cur_quote_ltp, 1e-6)
                            < 0.003
                        )

                        if not (near_sl or near_tgt):
                            continue

                alert._last_eval_ltp = cur_quote_ltp

                eval_res = aae_facade().evaluate_alert_targets_and_trailing(
                    alert, current_ltp=cur_quote_ltp
                )

                if not eval_res or not eval_res.new_milestone:
                    continue

                if self._apply_milestone_evaluation(
                    alert, eval_res, cur_quote_ltp=cur_quote_ltp, now_ts=now_ts
                ):
                    updated_alerts.append(alert)

            except Exception as e:
                logger.warning(
                    f"[AutoAlertEngine] Target eval error for {alert.symbol} ({getattr(alert, 'alert_id', '')}): {e}",
                    exc_info=True,
                )

        try:
            from engine.paper_shadow_executor import manage_shadow_paper_exits

            with self._lock:
                _all_alerts_map = {
                    a.alert_id: a for a in self._alerts if getattr(a, "alert_id", None)
                }
            manage_shadow_paper_exits(alerts_by_id=_all_alerts_map, quotes_map=quotes_map)
        except Exception as exc_pse_exit:
            logger.warning(
                f"[AutoAlertEngine] Shadow paper exit check failed: {exc_pse_exit}",
                exc_info=True,
            )

        return updated_alerts
