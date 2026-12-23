"""
engine/pipeline/engine_parts/early_warning_triggers.py — Early-warning trigger evaluation and Strike Clock heads-up dispatch.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineEarlyWarningTriggersMixin:
    def _ew_eval_triggers(self, state: Any) -> Optional[bool]:
        alert = state.alert
        ew_ltp_batch = state.ew_ltp_batch

        is_opt = aae_facade().is_alert_option_premium_level(alert)

        lookup_sym = self._lookup_sym(alert)

        cur_ltp = ew_ltp_batch.get(lookup_sym)

        if not cur_ltp and not is_opt:
            cur_ltp = ew_ltp_batch.get(
                f"{alert.exchange}:{alert.symbol}" if ":" not in alert.symbol else alert.symbol
            )

        if not cur_ltp or cur_ltp <= 0:
            return False

        trigger = float(alert.trigger_level or 0.0)

        if trigger <= 0:
            return False

        is_opt = aae_facade().is_alert_option_premium_level(alert)

        act = str((getattr(alert, "actionable_plan", None) or {}).get("action", "")).upper()

        is_opt_sell = act in ("SELL", "WRITE", "SHORT")

        # Payoff direction resolution:

        # For equity longs and option buyers (Long CE / Long PE), ignition occurs when cur_ltp >= trigger.

        # For equity shorts and option sellers (Short CE / Short PE), ignition occurs when cur_ltp <= trigger.

        if is_opt:
            is_payoff_up = not is_opt_sell

        else:
            is_payoff_up = (alert.direction or "BULLISH").upper() == "BULLISH"

        # Target-Overshoot Guard:

        # If market price has already reached or surpassed Target 1 before ignition, the entry was missed.

        # Never ignite or keep an early warning active when the price already completed Target 1.

        t1_val = getattr(alert, "target_1", None)

        if not t1_val:
            plan = getattr(alert, "actionable_plan", None) or {}

            if isinstance(plan, dict):
                t1_val = (
                    plan.get("target_1")
                    or plan.get("target1")
                    or plan.get("t1")
                    or plan.get("Target 1")
                )

        if not t1_val and hasattr(alert, "targets") and alert.targets:
            t1_val = alert.targets[0]

        if t1_val is not None:
            try:
                t1_f = float(t1_val)

                if t1_f > 0:
                    is_target_surpassed = (cur_ltp >= t1_f) if is_payoff_up else (cur_ltp <= t1_f)

                    if is_target_surpassed:
                        with self._lock:
                            alert.is_invalidated = True

                            alert.stage = "EXPIRED"

                            alert.invalidation_reason = (
                                f"Entry missed: Price reached Target 1 (₹{cur_ltp:,.2f} vs T1 ₹{t1_f:,.2f}) "
                                f"before execution trigger. Chase strictly prohibited."
                            )

                            self._save()

                        logger.info(
                            f"[AutoAlertEngine] 🛑 Suppressed early warning ignition for {alert.symbol}: "
                            f"Price already reached Target 1 (LTP={cur_ltp} vs T1={t1_f}). Marked EXPIRED."
                        )

                        return False

            except (ValueError, TypeError) as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        entry_style = str(
            alert.entry_type
            or (getattr(alert, "actionable_plan", None) or {}).get("entry_type", "")
        ).upper()
        _plan_d = getattr(alert, "actionable_plan", None) or {}
        _sig_tags = (getattr(alert, "metrics", None) or {}).get("signals") or []
        _is_proximity_watch = str(getattr(alert, "stage", "") or "").upper() == "PRIMED" and (
            bool(_plan_d.get("is_watch_only", False))
            or "PROXIMITY" in str(getattr(alert, "headline", "") or "").upper()
            or any(s in ("DAY_LOW_PROXIMITY", "DAY_HIGH_PROXIMITY") for s in _sig_tags)
        )

        is_pullback = (
            entry_style in ("LIMIT_ON_PULLBACK", "PULLBACK", "LIMIT")
            and alert.alert_type not in ("ORB_PRIMED", "ORB_BREAKOUT", "ORB_BREAKDOWN")
            and not _is_proximity_watch
        )

        has_ignited = False

        sl = float(alert.stop_loss or 0.0)

        if is_pullback:
            # Limit on Pullback: Fill occurs when price trades within the intended limit entry zone,

            # provided it remains strictly within structural safety (above SL for long / below SL for short).

            if is_payoff_up:
                # For long options / long asset:

                # 1. Price cannot have collapsed below trigger by > 5.0% (adverse momentum failure)

                # 2. Remaining risk runway to SL must cover capped safety cushion (never exceeding 45% of planned SL risk so tight limits can fill)

                adverse_slip_limit = trigger * 0.95

                planned_risk = (trigger - sl) if (sl > 0 and trigger > sl) else 0.0
                base_cushion = max(cur_ltp * 0.08, 3.0 if is_opt else 2.0)
                min_risk_cushion = (
                    min(base_cushion, max(1.0 if is_opt else 0.5, planned_risk * 0.45))
                    if planned_risk > 0
                    else base_cushion
                )

                remaining_buffer = cur_ltp - sl if sl > 0 else 999.0

                if cur_ltp < adverse_slip_limit:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Limit pullback entry disqualified for {alert.symbol} ({alert.alert_id}): "
                        f"LTP ₹{cur_ltp:,.2f} fell > 5% below trigger ₹{trigger:,.2f} (Adverse Momentum Slip)."
                    )

                    with self._lock:
                        alert.is_invalidated = True

                        alert.stage = "EXPIRED"

                        alert.invalidation_reason = f"Adverse Momentum Slip: LTP ₹{cur_ltp:,.2f} fell > 5% below trigger ₹{trigger:,.2f}"

                        self._save()

                    return False

                elif remaining_buffer < min_risk_cushion:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Limit entry held for {alert.symbol} ({alert.alert_id}): "
                        f"Remaining risk buffer ₹{remaining_buffer:,.1f} < minimum safety cushion ₹{min_risk_cushion:,.1f} to SL ₹{sl:,.1f}."
                    )

                elif cur_ltp <= (trigger * 1.002):
                    has_ignited = True

            else:
                adverse_slip_limit = trigger * 1.05

                planned_risk = (sl - trigger) if (sl > trigger and trigger > 0) else 0.0
                base_cushion = max(cur_ltp * 0.08, 3.0 if is_opt else 2.0)
                min_risk_cushion = (
                    min(base_cushion, max(1.0 if is_opt else 0.5, planned_risk * 0.45))
                    if planned_risk > 0
                    else base_cushion
                )

                remaining_buffer = sl - cur_ltp if sl > 0 else 999.0

                if cur_ltp > adverse_slip_limit:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Short limit entry disqualified for {alert.symbol} ({alert.alert_id}): "
                        f"LTP ₹{cur_ltp:,.2f} rose > 5% above trigger ₹{trigger:,.2f}."
                    )

                    with self._lock:
                        alert.is_invalidated = True

                        alert.stage = "EXPIRED"

                        alert.invalidation_reason = f"Adverse Momentum Slip: LTP ₹{cur_ltp:,.2f} rose > 5% above trigger ₹{trigger:,.2f}"

                        self._save()

                    return False

                elif remaining_buffer < min_risk_cushion:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Short limit entry held for {alert.symbol}: remaining buffer ₹{remaining_buffer:,.1f} < ₹{min_risk_cushion:,.1f}"
                    )

                elif cur_ltp >= (trigger * 0.998):
                    has_ignited = True

        else:
            # Breakout / Momentum Stop-Limit: Fires when price crosses through the structural trigger level
            # Never ignite PRE_INFLECTION_DRYUP at fair_value mid-coil; require actual pivot_trigger breakout.
            if str(getattr(alert, "alert_type", "") or "").upper() == "PRE_INFLECTION_DRYUP":
                _dry_pivot = (getattr(alert, "metrics", None) or {}).get("pivot_trigger")
                try:
                    _dry_pivot_f = float(_dry_pivot) if _dry_pivot is not None else 0.0
                except (TypeError, ValueError):
                    _dry_pivot_f = 0.0
                _spot_px = float(
                    ew_ltp_batch.get(aae_facade().canonical_alert_symbol(alert.symbol), 0.0)
                    or ew_ltp_batch.get(
                        f"NSE:{aae_facade().canonical_alert_symbol(alert.symbol)}", 0.0
                    )
                    or cur_ltp
                )
                if _dry_pivot_f > 0:
                    if is_payoff_up and _spot_px >= _dry_pivot_f:
                        has_ignited = True
                    elif not is_payoff_up and _spot_px <= _dry_pivot_f:
                        has_ignited = True
            elif is_payoff_up and cur_ltp >= trigger:
                from engine.detectors.index_directional_core import (
                    confirm_1m_close_for_breakout_ignition,
                )

                _ok_1m, _reason_1m = confirm_1m_close_for_breakout_ignition(alert, cur_ltp, trigger)
                if _ok_1m:
                    has_ignited = True
                else:
                    logger.debug(f"[AutoAlert] Holding ignition on {alert.symbol}: {_reason_1m}")

            elif not is_payoff_up and cur_ltp <= trigger:
                has_ignited = True

        # Decoupling / Relative Strength Ignition in PRIMED stage (excluding ORB_PRIMED, which must break range):

        # If an alert is in PRIMED (within 0.25% of trigger) and demonstrates strong relative strength

        # (e.g. RS >= 0.80% or asymmetric base coiling holding above SL), ignite entry.

        if not has_ignited and alert.stage == "PRIMED" and trigger > 0:
            dist_ratio = abs(cur_ltp - trigger) / trigger

            rs_score = float((alert.metrics or {}).get("relative_strength_score", 0.0) or 0.0)

            is_asym_setup = alert.alert_type in (
                "ASYMMETRIC_OPPORTUNITY",
                "POCKET_PIVOT",
            )

            _is_opt_or_fno = bool(
                getattr(alert, "option_type", None) in ("CE", "PE")
                or str(getattr(alert, "segment", "") or "").upper() in ("FNO_INDEX", "FNO_STOCK")
            )
            if (
                not _is_opt_or_fno
                and dist_ratio <= 0.0025
                and str(getattr(alert, "alert_type", "") or "").upper() != "ORB_PRIMED"
            ):
                if is_payoff_up and (sl <= 0 or cur_ltp > sl):
                    if rs_score >= 0.80 or is_asym_setup:
                        has_ignited = True

                elif not is_payoff_up and (sl <= 0 or cur_ltp < sl):
                    if rs_score <= -0.80 or is_asym_setup:
                        has_ignited = True

        if has_ignited:
            # Predator Microstructure & Order Book Imbalance (OBI) Gate:

            # At the moment of trigger breach, inspect visible order book depth.

            # If bullish and OBI <= -0.45 (severe ask wall / passive absorption) with low RVOL (< 1.30x),

            # or bearish and OBI >= +0.45 (severe bid wall) with low RVOL (< 1.30x):

            # Hold ignition in PRIMED until aggressive market orders absorb the wall.

            try:
                from market.order_book import get_depth_book

                depth_book = get_depth_book(alert.symbol)

                if (depth_book.total_bid_qty + depth_book.total_ask_qty) > 0:
                    current_obi = depth_book.obi(n=5)

                    if alert.metrics is None:
                        alert.metrics = {}

                    alert.metrics["obi_at_ignition"] = current_obi

                    _rv_ew = (alert.metrics or {}).get("rvol")
                    rvol = float(_rv_ew) if _rv_ew not in (None, "") else None

                    is_bullish_blocked = (
                        is_payoff_up and current_obi <= -0.45 and (rvol is None or rvol < 1.30)
                    )

                    is_bearish_blocked = (
                        (not is_payoff_up) and current_obi >= 0.45 and (rvol is None or rvol < 1.30)
                    )

                    if is_bullish_blocked or is_bearish_blocked:
                        wall_side = "Ask Wall (Supply)" if is_payoff_up else "Bid Wall (Demand)"

                        logger.info(
                            f"[AutoAlertEngine] 🛡️ Ignition held by Microstructure OBI for {alert.symbol}: "
                            f"Severe adverse {wall_side} (OBI={current_obi:+.2f}, RVOL={f'{rvol:.2f}x' if rvol is not None else 'UNAVAILABLE'}). "
                            f"Awaiting aggressive market absorption before entry."
                        )

                        has_ignited = False

                        alert.metrics["microstructure_status"] = (
                            f"WALL_RESISTANCE (OBI {current_obi:+.2f})"
                        )
                    elif depth_book.best_bid > 0 and depth_book.best_ask >= depth_book.best_bid:
                        mid_spr = (depth_book.best_bid + depth_book.best_ask) / 2.0
                        spr_ratio = (
                            (depth_book.best_ask - depth_book.best_bid) / mid_spr
                            if mid_spr > 0
                            else 0.0
                        )
                        max_spr_ig = (
                            0.025 if getattr(alert, "exchange", "") in ("NFO", "BFO") else 0.045
                        )
                        if spr_ratio > max_spr_ig:
                            logger.info(
                                f"[AutoAlertEngine] 🛡️ Ignition held by wide live spread on {alert.symbol}: "
                                f"{spr_ratio * 100:.2f}% > {max_spr_ig * 100:.1f}%."
                            )
                            has_ignited = False
                            alert.metrics["microstructure_status"] = (
                                f"WIDE_SPREAD_HOLD ({spr_ratio * 100:.2f}%)"
                            )

            except Exception as e_obi:
                logger.debug(f"[AutoAlertEngine] OBI microstructure check skipped: {e_obi}")
        if "cur_ltp" in locals():
            state.cur_ltp = locals()["cur_ltp"]
        if "dist_ratio" in locals():
            state.dist_ratio = locals()["dist_ratio"]
        if "has_ignited" in locals():
            state.has_ignited = locals()["has_ignited"]
        if "is_opt" in locals():
            state.is_opt = locals()["is_opt"]
        if "is_opt_sell" in locals():
            state.is_opt_sell = locals()["is_opt_sell"]
        if "is_payoff_up" in locals():
            state.is_payoff_up = locals()["is_payoff_up"]
        if "is_pullback" in locals():
            state.is_pullback = locals()["is_pullback"]
        if "trigger" in locals():
            state.trigger = locals()["trigger"]
        return None

    def _ew_handle_strike_clock(self, state: Any) -> Optional[bool]:
        alert = state.alert
        cur_ltp = state.cur_ltp
        dist_ratio = state.dist_ratio
        has_ignited = state.has_ignited
        trigger = state.trigger
        if not has_ignited:
            # High-Precision Proximity Surveillance (STALK / EARLY_WARNING -> PRIMED transition):

            # When price approaches within ±0.35% of the trigger level, promote to PRIMED.

            dist_ratio = abs(cur_ltp - trigger) / trigger if trigger > 0 else 1.0

            if dist_ratio <= 0.0035 and alert.stage in ("EARLY_WARNING", "STALK"):
                promoted = False

                with self._lock:
                    if alert.promote_stage(
                        "PRIMED",
                        reason=f"LTP ₹{cur_ltp:,.2f} within {dist_ratio * 100.0:.2f}% of trigger ₹{trigger:,.2f}",
                        ltp=cur_ltp,
                        actor="INTERCEPTION_RADAR",
                    ):
                        self._save()

                        promoted = True

                if promoted:
                    try:
                        from web.sse import event_bus

                        event_bus.publish_sync(
                            "alerts",
                            {
                                "type": "alert_primed",
                                "alert": alert.to_dict(),
                                "proximity_pct": round(dist_ratio * 100.0, 3),
                            },
                        )

                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                    # Frontier 3: Elastic L3 50-Depth TBT Scout Slot Promotion
                    try:
                        from market.fyers_tbt_manager import (
                            fyers_tbt_manager,
                            resolve_tradable_tbt_symbol,
                        )

                        target_tbt_sym = getattr(
                            alert, "contract_symbol", None
                        ) or resolve_tradable_tbt_symbol(alert.symbol)
                        if target_tbt_sym:
                            fyers_tbt_manager.promote_jit_scout(
                                target_tbt_sym,
                                duration_sec=90.0,
                                reason=f"INTERCEPTION_PRIMED:{alert.alert_id}",
                            )
                            logger.info(
                                f"[AutoAlertEngine] Promoted PRIMED alert {alert.alert_id} ({target_tbt_sym}) to L3 50-Depth TBT Scout slot"
                            )
                    except Exception as e_tbt_prime:
                        logger.debug(
                            f"[AutoAlertEngine] PRIMED TBT scout promotion suppressed: {e_tbt_prime}"
                        )

                    # Predator Strike Clock Heads-Up Dispatch (T-60s pre-ignition alert)

                    if not getattr(alert, "strike_clock_sent", False):
                        is_test = (
                            (getattr(alert, "environment", "LIVE") == "TEST")
                            or (not getattr(alert, "is_live", True))
                            or (alert.alert_id or "").startswith(("test-", "mock-", "sim-"))
                        )

                        if not is_test:
                            try:
                                from bot.alert_templates import (
                                    render_primed_strike_clock_alert,
                                )

                                from engine.alerts import _is_market_hours
                                from engine.outbox_worker import dispatch_telegram_text

                                in_mkt = _is_market_hours(alert.exchange)
                                tg_msg = render_primed_strike_clock_alert(alert, in_market=in_mkt)
                                sc_chat_id = getattr(alert, "telegram_chat_id", None)
                                sc_reply_id = getattr(
                                    alert, "telegram_root_message_id", None
                                ) or getattr(alert, "telegram_message_id", None)
                                dispatch_telegram_text(
                                    tg_msg,
                                    chat_id=sc_chat_id,
                                    reply_to_message_id=sc_reply_id,
                                    alert_id=alert.alert_id,
                                    is_update=True,
                                )

                                with self._lock:
                                    alert.strike_clock_sent = True

                                    if hasattr(alert, "record_audit"):
                                        alert.record_audit(
                                            "STRIKE_CLOCK_DISPATCHED",
                                            f"Predator Strike Clock T-60s dispatched (LTP within {dist_ratio * 100.0:.2f}% of trigger)",
                                            actor="INTERCEPTION_RADAR",
                                            details={
                                                "dist_ratio": dist_ratio,
                                                "ltp": cur_ltp,
                                                "trigger": trigger,
                                            },
                                        )

                                    self._save()

                                logger.info(
                                    f"[AutoAlertEngine] 🎯 Predator Strike Clock T-60s heads-up dispatched for {alert.symbol} ({alert.alert_id})"
                                )

                            except Exception as e_sc:
                                logger.warning(
                                    f"[AutoAlertEngine] Strike clock dispatch failed for {alert.symbol}: {e_sc}",
                                    exc_info=True,
                                )

            return False
        if "cur_ltp" in locals():
            state.cur_ltp = locals()["cur_ltp"]
        if "has_ignited" in locals():
            state.has_ignited = locals()["has_ignited"]
        if "trigger" in locals():
            state.trigger = locals()["trigger"]
        return None
