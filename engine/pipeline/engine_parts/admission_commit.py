"""
engine/pipeline/engine_parts/admission_commit.py — Pre-commit revalidation, atomic outbox staging, dispatch, and admission orchestrator.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAdmissionCommitMixin:
    def _adm_commit_and_outbox(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _alert_date = state._alert_date
        _deferred_supremacy_targets = state._deferred_supremacy_targets
        _is_market_hours = state._is_market_hours
        _is_same_session = state._is_same_session
        alert_dt_date = state.alert_dt_date
        build_signal_ref = state.build_signal_ref
        classify_alert_segment = state.classify_alert_segment
        clean_target = state.clean_target
        is_sim = state.is_sim
        now = state.now
        sig = state.sig
        sym_count = state.sym_count
        sym_session_key = state.sym_session_key
        sym_sig = state.sym_sig
        _pre_rev_ok, _pre_rev_reason = True, ""
        _is_initial_pre = not getattr(alert, "telegram_dispatched", False)
        _is_milestone_pre = bool(
            getattr(alert, "achieved_milestones", None)
            or getattr(alert, "is_invalidated", False)
            or getattr(alert, "should_trail", False)
            or getattr(alert, "stage", "")
            in (
                "INVALIDATED",
                "EXPIRED",
                "CANCELLED",
                "DISQUALIFIED",
                "SETUP_DISQUALIFIED",
                "TIME_STOP_EXIT",
                "TIME_STOP_SCRATCH",
                "RUNNER_EXIT",
                "PROFIT_SECURED",
                "BREAKEVEN_EXIT",
                "T0_5_ACHIEVED",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "T3_ACHIEVED",
                "COMPLETED",
                "SUPERSEDED",
            )
        )
        if (
            not is_sim
            and _is_initial_pre
            and not _is_milestone_pre
            and getattr(alert, "is_live", False)
            and getattr(alert, "environment", "") == "LIVE"
        ):
            _live_q_pre = getattr(alert, "_live_quote_snapshot", None)
            _spot_q_pre = None
            try:
                from market.quotes import get_quote

                _q_sym_pre = getattr(alert, "contract_symbol", None) or alert.symbol
                _sym_reqs = [_q_sym_pre] if _q_sym_pre else []
                _u_sym_pre = (
                    f"{self._resolve_index_exchange(clean_target)}:{clean_target}"
                    if clean_target
                    in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
                    else clean_target
                )
                if _u_sym_pre and _u_sym_pre not in _sym_reqs:
                    _sym_reqs.append(_u_sym_pre)
                _q_map_pre = (
                    (get_quote(_sym_reqs, ws_only=True) or get_quote(_sym_reqs))
                    if _sym_reqs
                    else {}
                )
                if not isinstance(_live_q_pre, dict) and _q_sym_pre:
                    _qo_pre = _q_map_pre.get(_q_sym_pre) or _q_map_pre.get(
                        str(_q_sym_pre).split(":")[-1]
                    )
                    if _qo_pre is not None:
                        _live_q_pre = {
                            "ltp": getattr(_qo_pre, "last_price", None)
                            or getattr(_qo_pre, "ltp", 0.0),
                            "ask": getattr(_qo_pre, "ask", None),
                            "bid": getattr(_qo_pre, "bid", None),
                            "timestamp": getattr(_qo_pre, "received_at", None)
                            or getattr(_qo_pre, "timestamp", None),
                        }
                _uo_pre = _q_map_pre.get(_u_sym_pre) or _q_map_pre.get(clean_target)
                if _uo_pre is not None:
                    _spot_q_pre = getattr(_uo_pre, "last_price", None) or getattr(
                        _uo_pre, "ltp", None
                    )
            except Exception as e_suppressed:
                logger.debug(f"[auto_alert_engine] Non-fatal exception suppressed: {e_suppressed}")
            if isinstance(_live_q_pre, dict) and _spot_q_pre and float(_spot_q_pre) > 0:
                _live_q_pre = dict(_live_q_pre)
                _live_q_pre.setdefault("underlying_spot", float(_spot_q_pre))
            import os as _os_pre

            _in_test_pre = bool(
                _os_pre.environ.get("CHANAKYA_TESTING") == "1"
                or "PYTEST_CURRENT_TEST" in _os_pre.environ
            )
            _pre_rev_ok, _pre_rev_reason = self.revalidate_pre_dispatch(
                alert,
                current_quote=_live_q_pre if isinstance(_live_q_pre, dict) else None,
                require_quote=bool(not _in_test_pre and _is_market_hours),
            )
            if isinstance(getattr(alert, "metrics", None), dict):
                alert.metrics["_pre_dispatch_checked"] = True
            if not _pre_rev_ok:
                _low_r = _pre_rev_reason.lower()
                if any(
                    tok in _low_r
                    for tok in (
                        "stale",
                        "breached stop-loss",
                        "collapsed",
                        "flipped",
                        "breached pe spot sl",
                        "breached ce spot sl",
                    )
                ):
                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "PRE_DISPATCH_ABORTED",
                            _pre_rev_reason,
                            actor="PRE_DISPATCH_REVALIDATOR",
                        )
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Aborted dead/stale setup {clean_target} ({alert.alert_type}) before commit: {_pre_rev_reason}"
                    )
                    return False

        # 5. Insert alert into active list (fast under lock, zero network I/O)

        with self._lock:
            self._cooldowns[sig] = now

            if sym_sig is not None:
                self._cooldowns[sym_sig] = now

            if sym_session_key is not None and sym_count is not None:
                self._cooldowns[sym_session_key] = sym_count + 1

            # Retire prior-session alerts for the same underlying when a fresh session alert arrives

            for a in self._get_alerts_by_symbol_unlocked(clean_target):
                if (
                    self._clean_sym(a.symbol) == clean_target
                    and a.alert_id != alert.alert_id
                    and not getattr(a, "is_invalidated", False)
                    and a.stage not in ("INVALIDATED", "CLOSED", "COMPLETED", "RUNNER_EXIT")
                    and _alert_date(a) is not None
                    and _alert_date(a) < alert_dt_date
                    and not _is_same_session(a, alert_dt_date)
                ):
                    a.stage = "EXPIRED"

                    a.is_archived = True

                    a.archive_reason = f"Superseded by fresh session alert {alert.alert_id}"

            self._alerts = [
                a
                for a in self._alerts
                if not (
                    self._clean_sym(a.symbol) == clean_target
                    and not a.is_active
                    and _alert_date(a) is not None
                    and _alert_date(a) < alert_dt_date
                    and not _is_same_session(a, alert_dt_date)
                )
            ]
            self._rebuild_alert_indexes_unlocked()

            # Multi-Horizon Confluence Alignment Check (Recommendation 6)

            try:
                aligned_horizons = {alert.time_horizon} if alert.time_horizon else set()

                for existing in self._get_alerts_by_symbol_unlocked(clean_target):
                    if (
                        existing.is_active
                        and not existing.is_invalidated
                        and existing.alert_id != alert.alert_id
                        and existing.alert_type != alert.alert_type
                        and self._clean_sym(existing.symbol) == clean_target
                        and existing.direction == alert.direction
                        and existing.time_horizon
                    ):
                        aligned_horizons.add(existing.time_horizon)

                _raw_cb_m = alert.details.get("_cb_multiplier")
                _cb_m_final = float(_raw_cb_m) if _raw_cb_m is not None else 1.0
                if (
                    "INTRADAY" in aligned_horizons
                    and "SWING_MID" in aligned_horizons
                    and "MULTIBAGGER" in aligned_horizons
                ):
                    alert.details["confluence_alignment"] = "TRIPLE_HORIZON"

                    _raw_c = int(
                        alert.details.get(
                            "_raw_base_confidence",
                            alert.confidence if alert.confidence is not None else 75,
                        )
                    )
                    _boosted_c = min(99, max(_raw_c, int(alert.confidence or 75)) + 5)
                    alert.confidence = (
                        max(1, min(92, int(round(_boosted_c * _cb_m_final))))
                        if _cb_m_final < 1.0
                        else _boosted_c
                    )

                    alert.record_audit(
                        "CONFLUENCE_BOOST",
                        f"👑 TRIPLE-HORIZON CONFLUENCE: Intraday, Swing, and Multibagger flows mutually aligned in {alert.direction}.",
                    )

                elif len(aligned_horizons) >= 2:
                    alert.details["confluence_alignment"] = "DUAL_HORIZON"

                    _raw_c = int(
                        alert.details.get(
                            "_raw_base_confidence",
                            alert.confidence if alert.confidence is not None else 75,
                        )
                    )
                    _boosted_c = min(98, max(_raw_c, int(alert.confidence or 75)) + 3)
                    alert.confidence = (
                        max(1, min(92, int(round(_boosted_c * _cb_m_final))))
                        if _cb_m_final < 1.0
                        else _boosted_c
                    )

                    alert.record_audit(
                        "CONFLUENCE_BOOST",
                        f"⚡ DUAL-HORIZON CONFLUENCE: Multi-timeframe alignment across {', '.join(sorted(aligned_horizons))}.",
                    )

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

            if hasattr(alert, "ensure_initial_stage_history"):
                alert.ensure_initial_stage_history(
                    reason=f"Registered at stage {getattr(alert, 'stage', 'EARLY_WARNING')}",
                    actor="RECORD_ALERT",
                )

            # Stamp manual-alert capital-aware economics (SSOT: reference capital + tariff + lot size).
            try:
                from datetime import date as _date_eco
                from engine.alert_economics import evaluate_option_vehicle_economics
                from engine.alert_expiry import is_alert_option_premium_level

                if is_alert_option_premium_level(alert):
                    _m_eco = alert.metrics if isinstance(alert.metrics, dict) else {}
                    _prem_eco = float(
                        getattr(alert, "trigger_level", 0.0) or getattr(alert, "ltp", 0.0) or 0.0
                    )
                    _sl_lvl_eco = float(getattr(alert, "stop_loss", 0.0) or 0.0)
                    _sl_pts_eco = abs(_prem_eco - _sl_lvl_eco)
                    _exp_raw_eco = getattr(alert, "expiry_date", None)
                    _exp_d_eco = (
                        _date_eco.fromisoformat(str(_exp_raw_eco)[:10]) if _exp_raw_eco else None
                    )
                    if _prem_eco > 0 and _sl_pts_eco > 0:
                        _hz_eco = str(
                            getattr(alert, "time_horizon", None)
                            or _m_eco.get("horizon")
                            or "INTRADAY"
                        ).upper()
                        _vix_raw_eco = _m_eco.get("india_vix") or _m_eco.get("vix")
                        _vix_eco = float(_vix_raw_eco) if _vix_raw_eco else None
                        _eco_verdict = evaluate_option_vehicle_economics(
                            symbol=str(getattr(alert, "symbol", "")),
                            option_premium=_prem_eco,
                            option_sl_pts=_sl_pts_eco,
                            horizon=_hz_eco,
                            expiry_date=_exp_d_eco,
                            vix=_vix_eco,
                            dte=_m_eco.get("dte"),
                        )
                        if not isinstance(alert.metrics, dict):
                            alert.metrics = {}
                        alert.metrics["alert_economics"] = _eco_verdict.to_dict()
            except Exception as _eco_exc:
                logger.debug("[AutoAlertEngine] Alert economics stamp skipped: %s", _eco_exc)

            # Commit any deferred Directional Supremacy Reversals only now that the incoming alert passed all gates
            for (
                _sup_a,
                _sup_derisked,
                _sup_dir,
                _sup_inc,
                _sup_act,
                _sup_sigs,
            ) in _deferred_supremacy_targets:
                if not getattr(_sup_a, "is_active", True) or getattr(
                    _sup_a, "is_invalidated", False
                ):
                    continue
                _sup_a_dir = (getattr(_sup_a, "direction", "") or "").upper()
                if _sup_derisked:
                    _sup_a.is_active = False
                    _sup_a.target_status = "TARGET_ACHIEVED"
                    _sup_a.stage = "RUNNER_EXIT"
                    _bank_msg = (
                        f"Runner banked: Predatory trend transition to {_sup_dir} reversal "
                        f"({alert.alert_type}: {', '.join(_sup_sigs or [alert.alert_type])})"
                    )
                    _sup_a.invalidation_reason = _bank_msg
                    if hasattr(_sup_a, "record_audit"):
                        _sup_a.record_audit("RUNNER_BANKED", _bank_msg, actor="DISPATCH_GATE")
                else:
                    _sup_a.is_invalidated = True
                    _sup_a.is_active = False
                    _sup_a.invalidation_reason = (
                        f"Superseded by higher conviction {_sup_dir} reversal {alert.alert_id} "
                        f"(score {_sup_inc:.0f} vs {_sup_a_dir} score {_sup_act:.0f})"
                    )
                    _sup_a.invalidated_at = (
                        aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
                    )
                    _sup_a.stage = "INVALIDATED"
                    if hasattr(_sup_a, "record_audit"):
                        _sup_a.record_audit(
                            "REVERSAL_INVALIDATED",
                            _sup_a.invalidation_reason,
                            actor="DISPATCH_GATE",
                        )
                if clean_target in getattr(self, "_directional_quarantine", {}):
                    try:
                        del self._directional_quarantine[clean_target]
                    except Exception as e_qdel:
                        logger.debug(
                            f"[AutoAlertEngine] Quarantine key removal skipped for {clean_target}: {e_qdel}"
                        )
                self._save(single_alert=_sup_a)
                logger.info(
                    f"[AutoAlertEngine] 🔄 Directional Supremacy Reversal: {alert.alert_id} ({_sup_dir}) "
                    f"superseded prior {_sup_a.alert_id} ({_sup_a_dir}). Prior alert invalidated cleanly."
                )

            setattr(alert, "_recorded_epoch", aae_facade().time.time())

            self._alerts.insert(0, alert)
            self._index_add_alert_unlocked(alert, prepend=True)

            if len(self._alerts) > self._max_buffer:
                evicted = self._alerts.pop()
                self._index_remove_alert_unlocked(evicted)

            # Executable R:R and friction computation

            act_plan = getattr(alert, "actionable_plan", {}) or {}

            qty = act_plan.get("recommended_shares")

            if qty is None:
                qty = act_plan.get("recommended_lots", 1) * act_plan.get("lot_size", 1)

            qty = int(qty or 0)

            if qty > 0:
                try:
                    from engine.executable_risk_reward import calculate_net_executable_rr

                    quote_snap = getattr(alert, "_live_quote_snapshot", None)

                    rr_metrics = calculate_net_executable_rr(
                        alert=alert,
                        quantity=qty,
                        quote_snapshot=quote_snap,
                    )

                    if rr_metrics and rr_metrics.executable_indicative_rr is not None:
                        alert.metrics["net_executable_rr"] = rr_metrics.executable_indicative_rr

                        alert.metrics["executable_rr_metrics"] = rr_metrics.to_dict()

                except Exception as e_rr:
                    logger.debug(f"[AutoAlertEngine] Executable R:R calculation note: {e_rr}")

            # Stage to outbox atomically via repository

            if hasattr(self._repository, "save_alert_with_outbox"):
                current_v = int(
                    getattr(alert, "version", None) or getattr(alert, "event_version", None) or 1
                )

                if hasattr(self._repository, "get_latest_outbox_version"):
                    try:
                        latest_v = self._repository.get_latest_outbox_version(alert.alert_id)

                        if latest_v >= current_v:
                            current_v = latest_v + 1

                            alert.version = current_v

                    except Exception as e_v:
                        logger.debug(f"[AutoAlertEngine] Outbox version check note: {e_v}")

                from engine.alert_preferences import alert_preferences, classify_alert_segment

                target_seg = classify_alert_segment(alert)

                target_chat_id = alert_preferences.get_telegram_chat_id(target_seg)

                # Build rich payload preserving full live alert context so downstream renderers

                # do not fall back to synthetic tags or headline spot approximations.

                alert_payload = alert.to_dict() if hasattr(alert, "to_dict") else {}

                alert_payload["executable_rr"] = (
                    alert.metrics.get("net_executable_rr")
                    if isinstance(alert.metrics, dict)
                    else None
                )

                alert_payload["segment"] = target_seg

                alert_payload["chat_id"] = target_chat_id

                alert_payload["target_chat_id"] = target_chat_id

                outbox_entries = [
                    {
                        "channel": "SSE",
                        "event_version": current_v,
                        "payload": alert_payload,
                    },
                ]

                # Gated Staging: Only stage for Telegram if alert passes the Apex Channel Gate
                # and Telegram notifications are enabled in preferences.
                from engine.alerts import _is_market_hours

                in_mkt = _is_market_hours(alert.exchange)
                passes_apex, _ = self._eval_telegram_apex_gate(alert, in_market=in_mkt)
                tg_pref_allowed = alert_preferences.is_alert_allowed(alert, channel="telegram")

                # "SIGNAL ONCE" DISCIPLINE: An alert setup card is dispatched to Telegram ONCE.
                # Subsequent outbox staging for Telegram must strictly be verified lifecycle milestones.
                is_initial_tg = not getattr(alert, "telegram_dispatched", False)
                is_milestone_event = bool(
                    getattr(alert, "achieved_milestones", None)
                    or getattr(alert, "is_invalidated", False)
                    or getattr(alert, "should_trail", False)
                    or getattr(alert, "stage", "")
                    in (
                        "INVALIDATED",
                        "EXPIRED",
                        "CANCELLED",
                        "DISQUALIFIED",
                        "SETUP_DISQUALIFIED",
                        "TIME_STOP_EXIT",
                        "TIME_STOP_SCRATCH",
                        "RUNNER_EXIT",
                        "PROFIT_SECURED",
                        "BREAKEVEN_EXIT",
                        "TRAILING_STOP_EXIT",
                        "IN_FLIGHT_WARNING",
                        "T0_5_ACHIEVED",
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "T3_ACHIEVED",
                        "TRAIL_UPDATE",
                        "STOP_LOSS_HIT",
                        "SPREAD_FREE_ROLL",
                        "SPREAD_PROFIT_70",
                        "SPREAD_SHORT_STRIKE_TOUCH",
                        "SPREAD_STOP_LOSS",
                        "FREE_ROLL_UNLOCKED",
                        "COMPLETED",
                        "SUPERSEDED",
                    )
                )

                if passes_apex and tg_pref_allowed and (is_initial_tg or is_milestone_event):
                    rev_ok, rev_reason = _pre_rev_ok, _pre_rev_reason
                    if (
                        is_initial_tg
                        and not is_milestone_event
                        and isinstance(getattr(alert, "_live_quote_snapshot", None), dict)
                        and rev_ok
                    ):
                        rev_ok, rev_reason = self.revalidate_pre_dispatch(
                            alert, current_quote=alert._live_quote_snapshot
                        )
                    if not rev_ok:
                        if hasattr(alert, "record_audit"):
                            alert.record_audit(
                                "TELEGRAM_PRE_DISPATCH_HELD",
                                rev_reason,
                                actor="PRE_DISPATCH_REVALIDATOR",
                            )
                        alert.telegram_suppression_reason = rev_reason
                        if isinstance(getattr(alert, "metrics", None), dict):
                            alert.metrics["_pre_dispatch_held"] = rev_reason
                    else:
                        # Ensure permanent signal_ref is latched into alert and payload
                        if not getattr(alert, "signal_ref", None):
                            from bot.alert_templates import build_signal_ref

                            alert.signal_ref = build_signal_ref(
                                symbol=alert.symbol,
                                alert_id=alert.alert_id,
                                contract=getattr(alert, "contract_symbol", "") or "",
                                created_at=getattr(alert, "created_at", "") or "",
                            )
                        alert_payload["signal_ref"] = alert.signal_ref
                        if is_milestone_event:
                            alert_payload["is_update"] = True
                            if not alert_payload.get("update_number"):
                                alert_payload["update_number"] = getattr(
                                    alert, "update_number", None
                                ) or (int(getattr(alert, "telegram_update_count", 0) or 0) + 1)

                        outbox_entries.append(
                            {
                                "channel": "TELEGRAM",
                                "event_version": current_v,
                                "payload": alert_payload,
                            }
                        )

                try:
                    self._repository.save_alert_with_outbox(alert, outbox_entries)

                    alert.publication_status = "STAGED"

                except Exception as e_stage:
                    logger.error(f"[AutoAlertEngine] Failed to stage alert in outbox: {e_stage}")
                    alert.publication_status = "FAILED_STAGING"
                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "OUTBOX_STAGING_FAILED",
                            f"Outbox staging failed: {e_stage}",
                            actor="AUTO_ALERT_ENGINE",
                        )
                    if alert in self._alerts:
                        self._alerts.remove(alert)
                        self._index_remove_alert_unlocked(alert)
                    to_dispatch = None
                    return False

            outbox_staged = hasattr(self._repository, "save_alert_with_outbox")
            try:
                if outbox_staged:
                    self._save()
                else:
                    self._save(single_alert=alert)
            except TypeError:
                self._save()
            to_dispatch = alert
        if "to_dispatch" in locals():
            state.to_dispatch = locals()["to_dispatch"]
        return None

    def _adm_dispatch_tail(self, state: Any) -> Optional[bool]:
        collect_spread_leg_symbols = state.collect_spread_leg_symbols
        maybe_execute_shadow_paper_entry = state.maybe_execute_shadow_paper_entry
        thematic_sympathy_engine = state.thematic_sympathy_engine
        to_dispatch = state.to_dispatch
        if to_dispatch:
            # Auto-subscribe active alert symbol, option contract, and all spread legs
            from engine.paper_shadow_executor import collect_spread_leg_symbols

            to_sub = [to_dispatch.symbol]
            if getattr(to_dispatch, "contract_symbol", None):
                to_sub.append(to_dispatch.contract_symbol)
            to_sub.extend(collect_spread_leg_symbols(to_dispatch))
            self._auto_subscribe_stream(list(dict.fromkeys(to_sub)))

            try:
                from engine.thematic_peer_sympathy import thematic_sympathy_engine

                thematic_sympathy_engine.record_leader_alert(to_dispatch)

            except Exception as e_symp:
                logger.debug(f"[AutoAlertEngine] Sympathy leader registration error: {e_symp}")

            self._dispatch(to_dispatch)
            try:
                from engine.paper_shadow_executor import maybe_execute_shadow_paper_entry

                maybe_execute_shadow_paper_entry(to_dispatch)
            except Exception as exc_pse:
                logger.warning(
                    f"[AutoAlertEngine] Shadow paper entry failed: {exc_pse}",
                    exc_info=True,
                )
            return True

        return False

        return None

    def _record_alert_impl(
        self,
        alert: Any,
        skip_post_mortem: bool = False,
        bypass_tier1: bool = False,
    ) -> bool:
        """Thread-safe alert admission pipeline: prefilter -> lock dedup -> outside-lock scrutiny -> WAL commit & dispatch."""
        from engine.pipeline.engine_parts.admission_state import AdmissionState

        state = AdmissionState(
            alert=alert,
            skip_post_mortem=skip_post_mortem,
            bypass_tier1=bypass_tier1,
        )
        for stage_fn in (
            self._adm_prefilter,
            self._adm_cluster_and_conflicts,
            self._adm_session_and_lockout,
        ):
            outcome = stage_fn(state)
            if outcome is not None:
                return bool(outcome)

        with self._lock:
            outcome = self._adm_dedup_id_and_lookup(state)
            if outcome is not None:
                return bool(outcome)
            if state.existing_active:
                outcome = self._adm_dedup_upgrade(state)
                if outcome is not None:
                    return bool(outcome)
            else:
                for dedup_fn in (
                    self._adm_dedup_consolidation,
                    self._adm_dedup_lockout,
                    self._adm_dedup_cooldowns,
                    self._adm_dedup_pacing,
                ):
                    outcome = dedup_fn(state)
                    if outcome is not None:
                        return bool(outcome)

        outcome = self._adm_quality_and_hierarchy(state)
        if outcome is not None:
            return bool(outcome)
        outcome = self._adm_scrutiny_pre(state)
        if outcome is not None:
            return bool(outcome)
        if not state.to_dispatch:
            for body_fn in (self._adm_scrutiny_enrich, self._adm_commit_and_outbox):
                outcome = body_fn(state)
                if outcome is not None:
                    return bool(outcome)
        outcome = self._adm_dispatch_tail(state)
        if outcome is not None:
            return bool(outcome)
        return False
