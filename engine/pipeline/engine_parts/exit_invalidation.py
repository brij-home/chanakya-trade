"""
engine/pipeline/engine_parts/exit_invalidation.py — Stop/thesis invalidation, EOD squareoffs, and explicit invalidation/disqualification.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineExitInvalidationMixin:
    def check_and_alert_invalidations(
        self,
        exchanges: Optional[list[str]] = None,
        quotes_map: Optional[dict[str, float]] = None,
    ) -> list[AutoAlert]:
        """

        Scans all active (non-invalidated) alerts to check if their trade thesis

        or levels have been invalidated by recent market price action.

        Dispatches high-priority Invalidation Alerts across all channels.

        Optionally filters by list of active exchange names (e.g. ['NSE', 'NFO']).

        """

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        invalidated_alerts: list[AutoAlert] = []

        exch_filter = {e.upper() for e in exchanges} if exchanges else None

        with self._lock:
            # Exclude synthetic TEST alerts from live market price invalidation checks!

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

        ltp_batch = (
            quotes_map if quotes_map is not None else self._batch_refresh_quotes(active_alerts)
        )

        # Sub-second ignition evaluation for early warning / primed candidates

        early_candidates = [
            a for a in active_alerts if a.stage in ("EARLY_WARNING", "STALK", "PRIMED")
        ]

        if early_candidates:
            try:
                self.check_and_ignite_early_warnings(quotes_map=ltp_batch)

            except Exception as e_ign:
                logger.debug(f"[AutoAlertEngine] Early warnings ignition check error: {e_ign}")

        for alert in active_alerts:
            # Refresh alert.ltp from the batch map so evaluate_alert_invalidation() sees fresh price

            lookup_sym = self._lookup_sym(alert)

            fresh_ltp = ltp_batch.get(lookup_sym)

            if fresh_ltp and fresh_ltp > 0:
                synth_set = getattr(self, "_synthetic_quote_symbols", set())
                is_synth_quote = bool(
                    synth_set
                    and (
                        lookup_sym in synth_set
                        or (":" in lookup_sym and lookup_sym.split(":", 1)[1] in synth_set)
                    )
                )
                if is_synth_quote:
                    setattr(alert, "_last_price_provenance", "SYNTHETIC_BS_PROXY")
                    continue
                setattr(alert, "_last_price_provenance", "REAL")
                is_opt = bool(alert.strike or alert.option_type or alert.contract_symbol)

                clean_lookup = lookup_sym.split(":", 1)[1] if ":" in lookup_sym else lookup_sym

                clean_contract = (
                    alert.contract_symbol.split(":", 1)[1]
                    if (alert.contract_symbol and ":" in alert.contract_symbol)
                    else (alert.contract_symbol or "")
                )

                is_contract_quote = bool(
                    alert.contract_symbol
                    and (clean_lookup == clean_contract or lookup_sym == alert.contract_symbol)
                )

                if is_opt and not is_contract_quote:
                    clean_u = self._clean_sym(alert.symbol)

                    if (
                        clean_u
                        in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                        and fresh_ltp < 5000
                    ):
                        logger.warning(
                            f"[AutoAlertEngine] 🛑 Spot coordinate protection: Ignored quote {fresh_ltp} < 5,000 "
                            f"for underlying_spot on index alert {alert.alert_id}"
                        )

                    else:
                        alert.underlying_spot = fresh_ltp

                else:
                    if is_contract_quote:
                        _ref_px = float(
                            getattr(alert, "entry_price", 0.0)
                            or getattr(alert, "trigger_level", 0.0)
                            or getattr(alert, "ltp", 0.0)
                            or 0.0
                        )
                        if _ref_px > 0 and (
                            fresh_ltp < (_ref_px * 0.12) or fresh_ltp > (_ref_px * 4.5)
                        ):
                            logger.warning(
                                f"[AutoAlertEngine] DISCARDED PHANTOM DIRTY TICK for {alert.symbol} "
                                f"({alert.contract_symbol}): tick ₹{fresh_ltp:.2f} vs entry ₹{_ref_px:.2f} outside 0.12x-4.5x sanity band"
                            )
                            continue

                        # Sudden >=25% single-poll drop guard: verify against live L2/depth best_bid
                        _prev_ltp = float(getattr(alert, "ltp", 0.0) or _ref_px or 0.0)
                        if _prev_ltp > 0 and fresh_ltp < (_prev_ltp * 0.75):
                            try:
                                from market.order_book import get_depth_book

                                _db_chk = get_depth_book(lookup_sym)
                                if (
                                    _db_chk
                                    and _db_chk.best_bid
                                    and _db_chk.best_bid > 0
                                    and fresh_ltp < (_db_chk.best_bid * 0.85)
                                ):
                                    logger.warning(
                                        f"[AutoAlertEngine] DISCARDED UNCONFIRMED OPTION DROP TICK for {alert.symbol} "
                                        f"({alert.contract_symbol}): tick ₹{fresh_ltp:.2f} vs prev ₹{_prev_ltp:.2f} & live best_bid ₹{_db_chk.best_bid:.2f}"
                                    )
                                    continue
                            except Exception as _e_drop_chk:
                                logger.debug(
                                    f"[AutoAlertEngine] Drop-tick depth check skipped: {_e_drop_chk}"
                                )

                    alert.ltp = fresh_ltp

                    if is_contract_quote:
                        alert.option_premium = fresh_ltp

                        if alert.no_chase_boundary and alert.no_chase_boundary > (fresh_ltp * 1.35):
                            if getattr(alert, "spot_no_chase_boundary", None) is None:
                                alert.spot_no_chase_boundary = alert.no_chase_boundary

                            is_buy = str(alert.direction).upper() in ("BULLISH", "BUY") or (
                                getattr(alert, "option_type", None) == "CE"
                            )

                            alert.no_chase_boundary = (
                                round(fresh_ltp * 1.05, 2) if is_buy else round(fresh_ltp * 0.95, 2)
                            )

            reason = aae_facade().evaluate_alert_invalidation(alert, current_ltp=fresh_ltp)

            if reason:
                is_inv = self._handle_alert_exit(
                    alert,
                    reason,
                    current_ltp=fresh_ltp,
                    now_iso=now_iso,
                    loop_context="Batch",
                )

                if is_inv:
                    invalidated_alerts.append(alert)

        return invalidated_alerts

    def sweep_intraday_eod_squareoffs(self) -> list[AutoAlert]:
        """

        Post-market sweep to ensure all intraday positions are squared off cleanly at EOD.

        Converts any remaining in-flight intraday setups to SESSION_CLOSE_EXIT.

        """

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        now_dt = aae_facade().datetime.now(IST)
        closed_alerts: list[AutoAlert] = []

        from engine.alert_expiry import is_option_seller

        with self._lock:
            candidates = [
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
                    "CANCELLED",
                    "SETUP_DISQUALIFIED",
                )
                and (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper() == "INTRADAY"
                and not is_option_seller(a)
                and getattr(a, "alert_type", "")
                not in (
                    "DEFINED_RISK_NEUTRAL",
                    "IRON_CONDOR",
                    "SHORT_STRADDLE",
                    "SHORT_STRANGLE",
                )
                and (a.exchange or "NSE").upper() not in ("CRYPTO", "BINANCE", "DERIBIT")
                and not (a.environment == "TEST" or not a.is_live)
            ]

        from market.rule_schedule import resolve_sweep_squareoff_cutoff

        for alert in candidates:
            _plan = getattr(alert, "actionable_plan", None) or {}
            _prod_u = str(
                getattr(alert, "product", "")
                or (_plan.get("product") if isinstance(_plan, dict) else "")
                or ""
            )
            _sq_t = resolve_sweep_squareoff_cutoff(
                now_dt.date(),
                symbol=str(getattr(alert, "symbol", "")),
                exchange=(alert.exchange or "NSE"),
                segment=str(getattr(alert, "segment", "") or ""),
                product=_prod_u,
                contract_symbol=getattr(alert, "contract_symbol", None),
            )
            cutoff_reached = now_dt.time() >= _sq_t
            cutoff_str = _sq_t.strftime("%H:%M")

            if cutoff_reached:
                self._handle_alert_exit(
                    alert,
                    f"Intraday session expired ({cutoff_str} IST cutoff reached). Trade closed.",
                    current_ltp=alert.ltp,
                    now_iso=now_iso,
                    loop_context="EODSweep",
                )

                closed_alerts.append(alert)

        if closed_alerts:
            logger.info(
                f"[AutoAlertEngine] 🌙 EOD Sweep squared off {len(closed_alerts)} intraday positions."
            )

        return closed_alerts

    def invalidate_alert_by_id(
        self,
        alert_id: str,
        reason: str = "Manually invalidated by user",
        *,
        dispatch: bool = True,
    ) -> Optional[AutoAlert]:
        """Manually invalidates an alert and broadcasts the invalidation warning."""

        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.0)

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        target_alert: Optional[AutoAlert] = None

        with self._lock:
            for alert in self._alerts:
                if alert.alert_id == alert_id and not alert.is_invalidated:
                    alert.is_invalidated = True

                    alert.invalidation_reason = reason

                    alert.invalidated_at = now_iso

                    alert.stage = "INVALIDATED"

                    alert.target_status = "INVALIDATED"

                    from market.instruments import strip_exchange_prefix

                    clean_sym = strip_exchange_prefix(alert.symbol)

                    self._directional_quarantine[clean_sym] = (
                        aae_facade().time.time(),
                        alert.direction,
                    )

                    underlying = (
                        (alert.metrics or {}).get("underlying")
                        if isinstance(alert.metrics, dict)
                        else None
                    )

                    if underlying:
                        self._directional_quarantine[str(underlying).upper()] = (
                            aae_facade().time.time(),
                            alert.direction,
                        )

                    is_corruption = any(
                        k in reason.lower()
                        for k in (
                            "corrupt",
                            "phantom",
                            "uncalibrated",
                            "mismatch",
                            "false alert",
                            "unit scale",
                        )
                    )

                    if is_corruption:
                        alert.achieved_milestones = []

                    else:
                        if alert.achieved_milestones is None:
                            alert.achieved_milestones = []

                        if "INVALIDATED" not in alert.achieved_milestones:
                            alert.achieved_milestones.append("INVALIDATED")

                    alert.should_trail = False

                    alert.trailing_decision = "INVALIDATED"

                    alert.r_multiple = None

                    alert.pnl_pct = None

                    alert.is_archived = True

                    alert.archived_at = now_iso

                    alert.archive_reason = reason

                    # Invalidate any recorded pattern outcomes so it is never counted as a win

                    try:
                        from engine.learning_engine import pattern_learning_engine

                        pattern_learning_engine.invalidate_alert_outcomes(
                            alert.alert_id, reason=reason
                        )

                    except Exception as e:
                        logger.debug(f"[AutoAlertEngine] Error invalidating pattern outcomes: {e}")

                    if not is_corruption:
                        try:
                            from engine.learning_engine import pattern_learning_engine

                            pm = pattern_learning_engine.conduct_invalidation_post_mortem(
                                alert, exit_price=alert.ltp, exchange=alert.exchange
                            )

                            alert.metrics["post_mortem"] = pm.to_dict()

                        except Exception as e:
                            logger.debug(
                                f"[AutoAlertEngine] Error in manual invalidation post-mortem: {e}"
                            )

                    is_test = (alert.environment == "TEST") or (not alert.is_live)

                    tag = "[TEST]" if is_test else "[LIVE]"

                    alert.headline = f"⚠️ {tag} VIEW INVALIDATED: {alert.symbol} {alert.alert_type.replace('_', ' ')}"

                    alert.summary = reason

                    target_alert = alert

                    try:
                        from market.oc_manager import get_oc_manager

                        has_other = any(
                            a.symbol == alert.symbol and not a.is_invalidated and not a.is_archived
                            for a in self._alerts
                            if a.alert_id != alert.alert_id
                        )
                        if not has_other:
                            get_oc_manager().unsubscribe(self._clean_sym(alert.symbol))
                    except Exception as e_unsub:
                        logger.debug(f"[AutoAlertEngine] OCM unsubscribe note: {e_unsub}")

                    break

            if target_alert:
                self._save()

        if target_alert:
            from engine.compute_telemetry import enqueue_compute_command_if_delegated

            enqueue_compute_command_if_delegated(
                "alert_invalidate",
                {"alert_id": alert_id, "reason": reason},
            )
            if dispatch:
                self._dispatch(target_alert)

        return target_alert

    def disqualify_alert_by_id(
        self,
        alert_id: str,
        reason: str = "Pre-trade AI Scrutiny Veto",
        *,
        expected_episode_id: Optional[str] = None,
        expected_decision_version: Optional[int] = None,
        dispatch: bool = True,
    ) -> Optional[AutoAlert]:
        """

        Disqualifies/cancels an alert prior to trade commitment (zero capital risked).

        Does NOT record a stop-loss loss in circuit breakers or trading journals.

        """

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        target_alert: Optional[AutoAlert] = None

        with self._lock:
            for alert in self._alerts:
                if alert.alert_id == alert_id and not alert.is_invalidated:
                    if expected_episode_id is not None or expected_decision_version is not None:
                        a_details = getattr(alert, "details", None) or {}
                        a_ep = a_details.get("_episode_id")
                        a_ver = a_details.get("_decision_version")
                        if (
                            expected_episode_id is not None
                            and a_ep is not None
                            and str(a_ep) != str(expected_episode_id)
                        ):
                            continue
                        if (
                            expected_decision_version is not None
                            and a_ver is not None
                            and a_ver != expected_decision_version
                        ):
                            continue
                    alert.is_invalidated = False

                    alert.invalidation_reason = f"Pre-trade veto: {reason} (0 capital risked)"

                    alert.invalidated_at = now_iso

                    alert.stage = "CANCELLED"

                    alert.target_status = "SETUP_DISQUALIFIED"

                    if alert.achieved_milestones is None:
                        alert.achieved_milestones = []

                    if "SETUP_DISQUALIFIED" not in alert.achieved_milestones:
                        alert.achieved_milestones.append("SETUP_DISQUALIFIED")

                    alert.should_trail = False

                    alert.trailing_decision = "SETUP_DISQUALIFIED"

                    alert.r_multiple = None

                    alert.pnl_pct = None

                    alert.is_archived = True

                    alert.archived_at = now_iso

                    alert.archive_reason = reason

                    is_test = (alert.environment == "TEST") or (not alert.is_live)

                    tag = "[TEST]" if is_test else "[LIVE]"

                    alert.headline = f"🛡️ {tag} PRE-TRADE VETO: {alert.symbol} {alert.alert_type.replace('_', ' ')}"

                    alert.summary = f"Pre-trade risk veto: {reason}. Zero capital risked."

                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "SETUP_DISQUALIFIED",
                            reason,
                            actor="SCRUTINY_AUDITOR",
                            details={"reason": reason, "r_multiple": None, "capital_risked": 0.0},
                        )

                    target_alert = alert

                    try:
                        from market.oc_manager import get_oc_manager

                        has_other = any(
                            a.symbol == alert.symbol and not a.is_invalidated and not a.is_archived
                            for a in self._alerts
                            if a.alert_id != alert.alert_id
                        )
                        if not has_other:
                            get_oc_manager().unsubscribe(self._clean_sym(alert.symbol))
                    except Exception as e_unsub:
                        logger.debug(f"[AutoAlertEngine] OCM unsubscribe note: {e_unsub}")

                    break

            if target_alert:
                self._save()

        if target_alert:
            from engine.compute_telemetry import enqueue_compute_command_if_delegated

            enqueue_compute_command_if_delegated(
                "alert_disqualify",
                {
                    "alert_id": alert_id,
                    "reason": reason,
                    "expected_episode_id": expected_episode_id,
                    "expected_decision_version": expected_decision_version,
                },
            )
            if dispatch:
                self._dispatch(target_alert)

        return target_alert
