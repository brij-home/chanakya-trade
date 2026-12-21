"""
engine/pipeline/engine_parts/early_warning_commit.py — Early-warning ignition commit and orchestrator.
"""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineEarlyWarningCommitMixin:
    def _ew_commit_ignition(self, state: Any) -> Optional[bool]:
        alert = state.alert
        ignited_alerts = state.ignited_alerts
        cur_ltp = state.cur_ltp
        has_ignited = state.has_ignited
        is_opt = state.is_opt
        is_opt_sell = state.is_opt_sell
        is_payoff_up = state.is_payoff_up
        is_pullback = state.is_pullback
        trigger = state.trigger
        if has_ignited:
            # Strict No-Chase Distance Guard:

            # If price has already extended past trigger without entry fill, do not chase.

            # Equity shares: 2.5% max chase. Options: 6.0% max chase (options have higher beta and tick jumps).

            if trigger > 0:
                dist_past = (
                    ((cur_ltp - trigger) / trigger)
                    if is_payoff_up
                    else ((trigger - cur_ltp) / trigger)
                )

                is_opt_instrument = bool(
                    alert.strike
                    or alert.option_type
                    or alert.contract_symbol
                    or getattr(alert, "asset_type", "") == "OPTION"
                )

                max_chase_pct = 0.060 if is_opt_instrument else 0.025

                if dist_past > max_chase_pct:
                    with self._lock:
                        alert.is_invalidated = True

                        alert.stage = "EXPIRED"

                        alert.invalidation_reason = (
                            f"No-Chase Violation: Price extended {dist_past * 100:.1f}% "
                            f"past trigger ₹{trigger:,.1f} (max={max_chase_pct * 100:.1f}%). Chase strictly prohibited."
                        )

                        self._save()

                    logger.info(
                        f"[AutoAlertEngine] 🛑 Suppressed early warning ignition for {alert.symbol}: "
                        f"Extended {dist_past * 100:.1f}% past trigger. Marked EXPIRED."
                    )

                    return False

            # Directional Whiplash / Conflict Guard on Ignition:

            # Prevent igniting an early warning if an opposing active ignited trade is already running

            # on the same underlying, unless incoming alert has confirmed structural CHoCH / MSS.

            clean_sym = (
                (alert.symbol or "")
                .replace("NSE:", "")
                .replace("BSE:", "")
                .replace("MCX:", "")
                .replace("NFO:", "")
                .strip()
                .upper()
            )

            with self._lock:
                opp_active = next(
                    (
                        a
                        for a in self._alerts
                        if a.alert_id != alert.alert_id
                        and a.symbol.replace("NSE:", "")
                        .replace("BSE:", "")
                        .replace("MCX:", "")
                        .replace("NFO:", "")
                        .strip()
                        .upper()
                        == clean_sym
                        and a.is_active
                        and not a.is_invalidated
                        and a.stage
                        not in (
                            "EARLY_WARNING",
                            "STALK",
                            "PRIMED",
                            "INVALIDATED",
                            "COMPLETED",
                            "EXPIRED",
                            "RUNNER_EXIT",
                            "PROFIT_SECURED",
                        )
                        and a.direction != alert.direction
                        and a.direction in ("BULLISH", "BEARISH")
                    ),
                    None,
                )

            if opp_active:
                # Check for structural reversal to allow flip

                metrics_d = alert.metrics if isinstance(alert.metrics, dict) else {}

                has_reversal = bool(
                    metrics_d.get("choch")
                    or metrics_d.get("mss")
                    or metrics_d.get("pdl_sweep")
                    or metrics_d.get("pdh_sweep")
                )

                if not has_reversal:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Suppressed early warning ignition for {alert.symbol} ({alert.direction}): "
                        f"Active {opp_active.direction} trade ({opp_active.symbol} stage={opp_active.stage}) in flight without structural reversal."
                    )

                    return False

                else:
                    # Reversal supersedes older opposing alert

                    with self._lock:
                        opp_active.is_invalidated = True

                        opp_active.is_active = False

                        opp_active.stage = "INVALIDATED"

                        opp_active.invalidation_reason = f"Superseded by structural {alert.direction} reversal ignition ({alert.alert_type})"

                        self._save(single_alert=opp_active)
                        self._save()

            # Re-validate PRIMED -> IGNITED promotions via HierarchicalPipeline so stale/conflicting setups cannot ignite
            is_sim_prom = getattr(alert, "environment", "") in (
                "TEST",
                "SIMULATION",
            ) or bool((getattr(alert, "metrics", {}) or {}).get("is_test"))
            if not is_sim_prom and os.environ.get("CHANAKYA_TESTING") != "1":
                try:
                    from engine.pipeline.hierarchical_engine import hierarchical_pipeline

                    h_prom = hierarchical_pipeline.evaluate(alert)
                    if not isinstance(alert.metrics, dict):
                        alert.metrics = {}
                    alert.metrics["hierarchical_pipeline"] = h_prom.to_dict()
                    alert.metrics["composite_confluence_score"] = h_prom.composite_confluence_score
                    if not h_prom.passed:
                        with self._lock:
                            alert.is_active = False
                            alert.is_archived = True
                            alert.target_status = "SETUP_DISQUALIFIED"
                            alert.is_invalidated = False
                            alert.invalidation_reason = (
                                f"Hierarchical veto on ignition: {h_prom.primary_reason}"
                            )
                            alert.archive_reason = alert.invalidation_reason
                            alert.promote_stage(
                                "SETUP_DISQUALIFIED",
                                reason=alert.invalidation_reason,
                                ltp=cur_ltp,
                                actor="HIERARCHICAL_VETO",
                            )
                            self._save(single_alert=alert)
                            self._save()
                        logger.info(
                            f"[AutoAlertEngine] 🛑 PRIMED->IGNITED disqualified by HierarchicalPipeline for {alert.symbol}: {h_prom.primary_reason}"
                        )
                        return False
                except Exception as _e_hprom:
                    logger.debug(
                        f"[AutoAlertEngine] Hierarchical promotion check error: {_e_hprom}"
                    )

            with self._lock:
                is_actual_cross = (is_payoff_up and cur_ltp >= trigger) or (
                    not is_payoff_up and cur_ltp <= trigger
                )

                if is_pullback:
                    prom_reason = f"Limit entry ₹{trigger:,.2f} filled at LTP ₹{cur_ltp:,.2f}"

                elif not is_actual_cross:
                    prom_reason = f"Pre-ignition trigger at LTP ₹{cur_ltp:,.2f} (within 0.25% proximity to trigger ₹{trigger:,.2f})"

                else:
                    prom_reason = f"Trigger level ₹{trigger:,.2f} crossed by LTP ₹{cur_ltp:,.2f}"

                alert.promote_stage(
                    "IGNITED",
                    reason=prom_reason,
                    ltp=cur_ltp,
                    actor="INTERCEPTION_TRIGGER",
                )

                env_tag = (
                    "[TEST]" if (alert.environment == "TEST" or not alert.is_live) else "[LIVE]"
                )

                inst_label = alert.symbol

                if alert.contract_symbol:
                    from bot.alert_templates import format_contract_display

                    inst_label = format_contract_display(alert.contract_symbol)

                elif (
                    getattr(alert, "strike", None)
                    and getattr(alert, "option_type", None)
                    and is_opt
                ):
                    inst_label = f"{alert.symbol} {aae_facade().format_strike(alert.strike)} {alert.option_type}".strip()

                if is_opt:
                    if alert.option_type == "PE":
                        dir_str = "PUT BREAKDOWN" if not is_opt_sell else "PUT WRITING"

                    else:
                        dir_str = "CALL BREAKOUT" if not is_opt_sell else "CALL WRITING"

                else:
                    dir_str = "BREAKOUT" if is_payoff_up else "BREAKDOWN"

                if is_actual_cross:
                    alert.headline = f"🔥 {env_tag} {dir_str} IGNITED: {inst_label} crossed ₹{trigger:,.1f} (LTP: ₹{cur_ltp:,.1f})"

                elif is_pullback:
                    alert.headline = f"🔥 {env_tag} {dir_str} IGNITED: {inst_label} limit filled at ₹{cur_ltp:,.1f} (Plan: ₹{trigger:,.1f})"

                else:
                    alert.headline = f"🔥 {env_tag} {dir_str} IGNITED: {inst_label} triggered at ₹{cur_ltp:,.1f} (Trigger: ₹{trigger:,.1f})"

                _prev_thesis = re.sub(
                    r"\s*\|?\s*(?:OTE|No\s+Chase|Rule|Entry\s+Trigger):.*$",
                    "",
                    str(alert.summary or ""),
                    flags=re.IGNORECASE,
                )
                _prev_thesis = re.sub(
                    r"\bPre-(?:Breakdown|Breakout)\s+Proximity\s+Watch:\s*",
                    "",
                    _prev_thesis,
                    flags=re.IGNORECASE,
                )
                _prev_thesis = re.sub(
                    r"\.?\s*Stage contract now in broker watchlist[^.]*\.?",
                    "",
                    _prev_thesis,
                    flags=re.IGNORECASE,
                )
                _prev_thesis = re.sub(
                    r"\.?\s*(?:⚠️\s*)?WATCHLIST\s+RADAR[^.]*\.?",
                    "",
                    _prev_thesis,
                    flags=re.IGNORECASE,
                ).strip(" .|")
                alert.summary = (
                    f"Confirmed {dir_str.lower()} past ₹{trigger:,.1f} (Live ₹{cur_ltp:,.1f}). "
                    + (
                        _prev_thesis
                        if _prev_thesis and "triggered" not in _prev_thesis.lower()
                        else ""
                    )
                ).strip()

                if isinstance(getattr(alert, "actionable_plan", None), dict):
                    wtb_raw = str(alert.actionable_plan.get("when_to_buy") or "")
                    if wtb_raw:
                        wtb_clean = re.sub(
                            r"⚡?\s*Pre-(?:Breakdown|Breakout)\s+Proximity:\s*Stage contract in broker terminal now\.?\s*",
                            "",
                            wtb_raw,
                            flags=re.IGNORECASE,
                        ).strip()
                        alert.actionable_plan["when_to_buy"] = (
                            wtb_clean
                            or f"Triggered at ₹{cur_ltp:,.1f} (Plan: ₹{trigger:,.1f}). Execute with invalidation stop."
                        )

                self._save()

            # Retry F&O contract enrichment once after PRIMED->IGNITED if an earlier attempt
            # was held (e.g. transient STALE_SNAPSHOT) so active F&O alerts don't stay uncontracted.
            if (
                not getattr(alert, "contract_symbol", None)
                and not getattr(alert, "strike", None)
                and (
                    str(getattr(alert, "exchange", "") or "").upper() in ("NFO", "BFO")
                    or str(getattr(alert, "segment", "") or "").upper()
                    in ("FNO", "FNO_INDEX", "FNO_STOCK")
                )
            ):
                try:
                    self._enrich_fno_contract_if_applicable(alert)
                    if getattr(alert, "contract_symbol", None):
                        from engine.pipeline.record_stages import (
                            populate_position_sizing_and_no_chase,
                        )

                        clean_tgt = self._clean_sym(alert.symbol)
                        populate_position_sizing_and_no_chase(alert, clean_target=clean_tgt)
                        with self._lock:
                            self._save()
                except Exception as _e_retry_enr:
                    logger.debug(
                        f"[AutoAlertEngine] Ignition F&O enrichment retry note for {alert.symbol}: {_e_retry_enr}"
                    )

            self._dispatch(alert)

            ignited_alerts.append(alert)

            logger.info(
                f"[AutoAlertEngine] Alert {alert.alert_id} IGNITED: {alert.symbol} crossed trigger {trigger} (LTP={cur_ltp})"
            )
        return None

    def check_and_ignite_early_warnings(
        self,
        exchanges: Optional[list[str]] = None,
        quotes_map: Optional[dict[str, float]] = None,
        target_symbol: Optional[str] = None,
    ) -> list[AutoAlert]:
        """Promote coiled EARLY_WARNING/PRIMED alerts on trigger proximity or breakout ignition."""
        ignited_alerts: list[AutoAlert] = []

        exch_filter = {e.upper() for e in exchanges} if exchanges else None

        target_clean = self._clean_sym(target_symbol) if target_symbol else None

        with self._lock:
            early_alerts = [
                a
                for a in self._alerts
                if not a.is_invalidated
                and a.stage in ("EARLY_WARNING", "STALK", "PRIMED")
                and not (a.environment == "TEST" or not a.is_live)
                and (not exch_filter or (a.exchange or "NSE").upper() in exch_filter)
                and (
                    not target_clean
                    or self._clean_sym(a.symbol) == target_clean
                    or self._clean_sym(getattr(a, "contract_symbol", "") or "") == target_clean
                )
            ]

        # Batch-refresh all early-warning symbols using shared quotes_map, fetching any missing symbols in ONE batch

        ew_ltp_batch = dict(quotes_map) if quotes_map is not None else {}

        missing_early = [
            a
            for a in early_alerts
            if not (
                ew_ltp_batch.get(self._lookup_sym(a))
                or ew_ltp_batch.get(f"{a.exchange}:{a.symbol}")
                or ew_ltp_batch.get(a.symbol)
            )
        ]

        if missing_early:
            try:
                missing_quotes = self._batch_refresh_quotes(
                    missing_early, priority="URGENT", ws_only=bool(quotes_map is not None)
                )

            except TypeError:
                missing_quotes = self._batch_refresh_quotes(missing_early)

            ew_ltp_batch.update(missing_quotes)
        now_ist = aae_facade().datetime.now(IST)
        from engine.pipeline.engine_parts.early_warning_state import EarlyWarningState

        for alert in early_alerts:
            try:
                st = EarlyWarningState(
                    alert=alert,
                    ew_ltp_batch=ew_ltp_batch,
                    ignited_alerts=ignited_alerts,
                    now_ist=now_ist,
                )
                if self._ew_eval_triggers(st) is False:
                    continue
                if getattr(alert, "stage", "") in ("PRIMED", "EARLY_WARNING"):
                    try:
                        from engine.micro_acceptance_feed import evaluate_primed_micro_acceptance

                        _spot_micro = float(getattr(st, "cur_ltp", 0.0) or 0.0) or None
                        _micro = evaluate_primed_micro_acceptance(alert, spot=_spot_micro)
                        if isinstance(getattr(alert, "metrics", None), dict):
                            alert.metrics["micro_acceptance"] = _micro.to_dict()
                        if _micro.status == "BLOCKED":
                            logger.info(
                                f"[AutoAlertEngine] MicroAcceptance toxic-flow hold on {alert.symbol}: {_micro.reason}"
                            )
                            continue
                        if not getattr(st, "has_ignited", False) and _micro.promoted:
                            st.has_ignited = True
                            st.ignited_ltp = float(
                                _spot_micro or getattr(alert, "trigger_level", 0.0) or 0.0
                            )
                            st.ignition_reason = _micro.reason
                    except Exception as exc_micro:
                        logger.debug(
                            f"[AutoAlertEngine] MicroAcceptance skipped for {alert.alert_id}: {exc_micro}"
                        )
                if not getattr(st, "has_ignited", False):
                    if self._ew_handle_strike_clock(st) is False:
                        continue
                if getattr(st, "has_ignited", False):
                    if self._ew_commit_ignition(st) is False:
                        continue
            except Exception as e:
                logger.debug(
                    f"[AutoAlertEngine] Error checking early warning alert {alert.alert_id}: {e}"
                )
        return ignited_alerts
