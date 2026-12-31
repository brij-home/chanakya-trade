"""
engine/pipeline/engine_parts/admission_dedup_consolidation.py — Option setup consolidation and same-direction re-ignition throttle.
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


def maybe_dispatch_upgraded_alert_to_telegram(
    engine_owner: Any,
    alert: Any,
    prev_conf: float,
    new_conf: float,
) -> bool:
    """
    Re-evaluate Telegram eligibility once when APEX_CONFLUENCE_UPGRADE lifts an
    active, never-dispatched IGNITED alert across the preference confidence bar.
    Preserves Signal-Once, Zero-Ghost, and hard pre-dispatch safety vetoes.
    """
    if new_conf <= prev_conf:
        return False
    if getattr(alert, "telegram_dispatched", False):
        return False
    if getattr(alert, "telegram_delivery_status", None) not in ("HELD", "HELD_RADAR", None, ""):
        return False
    if (
        not getattr(alert, "is_active", False)
        or getattr(alert, "is_archived", False)
        or getattr(alert, "is_invalidated", False)
    ):
        return False
    if str(getattr(alert, "target_status", "") or "").upper() in (
        "SETUP_DISQUALIFIED",
        "DISQUALIFIED",
        "CANCELLED",
    ):
        return False
    if str(getattr(alert, "stage", "") or "").upper() not in ("IGNITED", "ACTIVE", "ACTIONABLE"):
        return False
    if isinstance(getattr(alert, "metrics", None), dict) and alert.metrics.get(
        "_pre_dispatch_held"
    ):
        return False

    from engine.alert_preferences import alert_preferences

    if not alert_preferences.is_alert_allowed(alert, channel="telegram"):
        return False

    from engine.pipeline.alert_dispatcher import dispatch_alert

    logger.info(
        f"[AutoAlertEngine] Re-evaluating Telegram dispatch for {alert.symbol} "
        f"({alert.alert_id}) after confluence upgrade ({prev_conf:.0f}% -> {new_conf:.0f}%)."
    )
    dispatch_alert(engine_owner, alert, datetime_cls=aae_facade().datetime, telegram_only=True)
    return bool(getattr(alert, "telegram_dispatched", False))


class EngineAdmissionDedupConsolidationMixin:
    def _adm_dedup_consolidation(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _is_same_session = state._is_same_session
        alert_dt_date = state.alert_dt_date
        classify_alert_segment = state.classify_alert_segment
        clean_target = state.clean_target
        is_idx_target = state.is_idx_target
        is_sim = state.is_sim
        now_iso = state.now_iso
        prior_sig_ref = state.prior_sig_ref
        prior_tg_root = state.prior_tg_root
        record_signal_message_id = state.record_signal_message_id
        from engine.alert_preferences import alert_preferences

        options_or_index_alert_types = frozenset(
            {
                "OPTIONS_MOMENTUM",
                "GAMMA_BLAST",
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
                "INDEX_MICRO_SCALP",
            }
        )

        is_opt_or_idx_consolidation = (
            alert.alert_type in options_or_index_alert_types
            or is_idx_target
            or bool(alert.strike and getattr(alert, "option_type", None))
        )

        if is_opt_or_idx_consolidation and not is_sim:
            existing_opt = next(
                (
                    a
                    for a in self._get_alerts_by_underlying_unlocked(clean_target)
                    if (
                        self._clean_sym(a.symbol) == clean_target
                        or (getattr(a, "metrics", {}) or {}).get("underlying") == clean_target
                        or (
                            clean_target in aae_facade()._INDEX_SYMS_SET
                            and self._clean_sym(a.symbol).startswith(clean_target)
                        )
                    )
                    and (
                        a.alert_type == alert.alert_type
                        or (
                            a.alert_type in options_or_index_alert_types
                            and alert.alert_type in options_or_index_alert_types
                        )
                    )
                    and (a.direction or "").upper() == (alert.direction or "").upper()
                    and not a.is_invalidated
                    and a.stage
                    not in (
                        "INVALIDATED",
                        "COMPLETED",
                        "EXPIRED",
                        "TARGET_ACHIEVED",
                        "RUNNER_EXIT",
                        "TIME_STOP_EXIT",
                        "TIME_STOP_SCRATCH",
                        "CANCELLED",
                        "DISQUALIFIED",
                        "SETUP_DISQUALIFIED",
                        "STOPPED_OUT",
                        "SESSION_CLOSE_EXIT",
                    )
                    and (_is_same_session(a, alert_dt_date))
                ),
                None,
            )

            if existing_opt:
                if not isinstance(existing_opt.metrics, dict):
                    existing_opt.metrics = {}

                rel_strikes = existing_opt.metrics.setdefault("related_strikes", [])

                c_tag = alert.contract_symbol or f"{alert.strike}{alert.option_type}"

                if c_tag not in rel_strikes:
                    rel_strikes.append(c_tag)

                # Trade Immutability Invariant:

                # If existing_opt is already IGNITED or tracking live milestones (stage != EARLY_WARNING)

                # or has achieved milestones / target_status, NEVER mutate its contract symbol, strike, or entry!

                is_active_trade = (
                    existing_opt.stage not in ("EARLY_WARNING",)
                    or bool(existing_opt.achieved_milestones)
                    or bool(existing_opt.target_status)
                )

                if is_active_trade:
                    logger.info(
                        f"[AutoAlertEngine] Active option/index trade already running for {clean_target} "
                        f"({existing_opt.contract_symbol or existing_opt.symbol} stage={existing_opt.stage}). "
                        f"Preserving active trade and suppressing alternate strike {c_tag}."
                    )

                    self._save()

                    return False

                inc_vol_oi = float((alert.metrics or {}).get("vol_oi_ratio", 0.0) or 0.0)

                cur_vol_oi = float((existing_opt.metrics or {}).get("vol_oi_ratio", 0.0) or 0.0)

                if alert.confidence > existing_opt.confidence or inc_vol_oi > (cur_vol_oi * 1.25):
                    now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

                    existing_opt.contract_symbol = alert.contract_symbol

                    existing_opt.strike = alert.strike

                    existing_opt.option_type = alert.option_type

                    existing_opt.ltp = alert.ltp

                    existing_opt.trigger_level = alert.trigger_level

                    existing_opt.target_level = alert.target_level

                    existing_opt.stop_loss = alert.stop_loss

                    existing_opt.option_premium = alert.option_premium or alert.ltp

                    existing_opt.underlying_spot = alert.underlying_spot

                    existing_opt.headline = alert.headline

                    existing_opt.summary = alert.summary

                    existing_opt.actionable_plan = alert.actionable_plan

                    existing_opt.confidence = max(existing_opt.confidence, alert.confidence)

                    existing_opt.created_at = alert.created_at or now_iso
                    existing_opt.created_epoch = (
                        float(getattr(alert, "created_epoch", 0.0) or 0.0)
                        or aae_facade().time.time()
                    )

                    existing_opt.timestamp = alert.created_at or now_iso

                    prior_tg_root = getattr(
                        existing_opt, "telegram_root_message_id", None
                    ) or getattr(existing_opt, "telegram_message_id", None)

                    prior_sig_ref = existing_opt.signal_ref

                    existing_opt.signal_ref = None

                    existing_opt.achieved_milestones = []

                    existing_opt.target_status = None

                    existing_opt.trailing_stop = None

                    existing_opt.metrics["vol_oi_ratio"] = inc_vol_oi

                    if "strike" in existing_opt.metrics:
                        existing_opt.metrics["strike"] = alert.strike

                    if "spot" in existing_opt.metrics and "spot" in (alert.metrics or {}):
                        existing_opt.metrics["spot"] = alert.metrics["spot"]

                    if prior_tg_root:
                        existing_opt.telegram_root_message_id = prior_tg_root

                        if prior_sig_ref:
                            try:
                                from bot.telegram_bot import record_signal_message_id

                                from engine.alert_preferences import classify_alert_segment

                                record_signal_message_id(
                                    prior_sig_ref,
                                    prior_tg_root,
                                    chat_id=alert_preferences.get_telegram_chat_id(
                                        classify_alert_segment(existing_opt)
                                    ),
                                    alert_id=existing_opt.alert_id,
                                )

                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                                )

                self._save()

                return False

        # 1b-2. Universal Stock & Equity Cross-Detector Confluence Upgrade:

        # If an active alert in the same direction is already running on this stock/instrument,

        # a second detector firing on the same thesis does NOT create a duplicate alert card;

        # instead, it executes an Apex Confluence Upgrade (+10% confidence, merges confluences).

        if not is_sim:
            existing_same_thesis = next(
                (
                    a
                    for a in self._get_alerts_by_symbol_unlocked(clean_target)
                    if self._clean_sym(a.symbol) == clean_target
                    and (a.direction or "").upper() == (alert.direction or "").upper()
                    and a.alert_type != alert.alert_type
                    and not a.is_invalidated
                    and a.stage
                    not in (
                        "INVALIDATED",
                        "COMPLETED",
                        "EXPIRED",
                        "TARGET_ACHIEVED",
                        "RUNNER_EXIT",
                        "TIME_STOP_EXIT",
                        "TIME_STOP_SCRATCH",
                        "CANCELLED",
                        "DISQUALIFIED",
                        "SETUP_DISQUALIFIED",
                        "STOPPED_OUT",
                        "SESSION_CLOSE_EXIT",
                    )
                    and _is_same_session(a, alert_dt_date)
                ),
                None,
            )

            if existing_same_thesis:
                active_atype = existing_same_thesis.alert_type

                new_atype = alert.alert_type

                existing_confluences = set(
                    (existing_same_thesis.metrics or {}).get("confluence_detectors")
                    or [active_atype]
                )

                if new_atype not in existing_confluences:
                    # Drawdown Guard: NEVER boost conviction into an active trade suffering negative drawdown (>= 2% loss)

                    cur_entry = float(
                        getattr(existing_same_thesis, "initial_entry_premium", 0.0)
                        or existing_same_thesis.trigger_level
                        or existing_same_thesis.ltp
                        or 0.0
                    )

                    cur_ltp = float(getattr(existing_same_thesis, "ltp", 0.0) or cur_entry)

                    cur_pnl = float(getattr(existing_same_thesis, "pnl_pct", 0.0) or 0.0)

                    is_deep_drawdown = cur_pnl <= -2.0 or (
                        cur_entry > 0 and cur_ltp < (cur_entry * 0.98)
                    )

                    if is_deep_drawdown:
                        logger.info(
                            f"[AutoAlertEngine] 🛡️ Confluence boost suppressed for {existing_same_thesis.symbol}: "
                            f"Active trade is in drawdown ({cur_pnl:+.1f}%, LTP ₹{cur_ltp} vs Entry ₹{cur_entry})."
                        )

                        return False

                    existing_confluences.add(new_atype)

                    if not isinstance(existing_same_thesis.metrics, dict):
                        existing_same_thesis.metrics = {}

                    existing_same_thesis.metrics["confluence_detectors"] = sorted(
                        list(existing_confluences)
                    )

                    existing_same_thesis.metrics["is_apex_confluence"] = True

                    existing_same_thesis.metrics["conviction_tier"] = "APEX_CONFLUENCE"

                    from engine.pipeline.record_stages import cap_apex_confluence_confidence

                    prev_conf = float(existing_same_thesis.confidence or 0.0)
                    _d_ex = getattr(existing_same_thesis, "details", None)
                    _base_ex = (
                        int(_d_ex["_raw_base_confidence"])
                        if isinstance(_d_ex, dict) and _d_ex.get("_raw_base_confidence") is not None
                        else int(existing_same_thesis.confidence or 0)
                    )
                    _d_in = getattr(alert, "details", None)
                    _base_in = (
                        int(_d_in["_raw_base_confidence"])
                        if isinstance(_d_in, dict) and _d_in.get("_raw_base_confidence") is not None
                        else int(alert.confidence or 0)
                    )
                    boosted_conf = cap_apex_confluence_confidence(
                        existing_same_thesis,
                        max(_base_ex, _base_in) + 5,
                        apply_cb=True,
                    )

                    existing_same_thesis.confidence = boosted_conf

                    existing_signals = set(
                        (existing_same_thesis.metrics or {}).get("signals") or []
                    )

                    new_signals = set((alert.metrics or {}).get("signals") or [new_atype])

                    existing_same_thesis.metrics["signals"] = sorted(
                        list(existing_signals | new_signals)
                    )

                    if hasattr(existing_same_thesis, "record_audit"):
                        existing_same_thesis.record_audit(
                            "APEX_CONFLUENCE_UPGRADE",
                            f"Multi-detector confluence confirmed by {new_atype}. Conviction boosted to {boosted_conf}%.",
                            actor="APEX_ARBITRATOR",
                            details={
                                "added_detector": new_atype,
                                "total_confluences": len(existing_confluences),
                                "confluence_detectors": existing_same_thesis.metrics[
                                    "confluence_detectors"
                                ],
                                "new_confidence": boosted_conf,
                            },
                        )

                    logger.info(
                        f"[AutoAlertEngine] ⚡ APEX CONFLUENCE UPGRADE for {clean_target}: "
                        f"Active alert {existing_same_thesis.alert_id} ({active_atype}) confirmed by {new_atype}! "
                        f"Confidence upgraded to {boosted_conf}%, conviction_tier=APEX_CONFLUENCE."
                    )

                    try:
                        from engine.alert_preferences import classify_alert_segment
                        from web.sse import event_bus

                        upgrade_payload = existing_same_thesis.to_dict()
                        try:
                            from engine.alert_view_models.desktop_vm import build_alert_view_model

                            upgrade_payload["vm"] = build_alert_view_model(upgrade_payload)
                        except Exception as exc_vm_u:
                            logger.debug(f"[AutoAlertEngine] Upgrade VM attach skipped: {exc_vm_u}")
                        upgrade_payload.setdefault(
                            "segment", classify_alert_segment(existing_same_thesis)
                        )
                        upgrade_payload["timestamp"] = (
                            aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
                        )
                        event_bus.publish_sync(
                            "alert",
                            upgrade_payload,
                        )

                    except Exception as _e_sse:
                        logger.debug(
                            f"[AutoAlertEngine] SSE confluence upgrade broadcast error: {_e_sse}"
                        )

                    self._save()

                    maybe_dispatch_upgraded_alert_to_telegram(
                        self, existing_same_thesis, prev_conf, float(boosted_conf)
                    )

                    return False

                else:
                    return False

        # 1c. Directional Whiplash Guard:

        # Prevent conflicting bull/bear flip-flops on the same stock within the same session

        # unless there is an explicit structural trend reversal (CHoCH / MSS / Break of Structure)
        if "_is_same_session" in locals():
            state._is_same_session = locals()["_is_same_session"]
        if "alert_dt_date" in locals():
            state.alert_dt_date = locals()["alert_dt_date"]
        if "c_tag" in locals():
            state.c_tag = locals()["c_tag"]
        if "classify_alert_segment" in locals():
            state.classify_alert_segment = locals()["classify_alert_segment"]
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "event_bus" in locals():
            state.event_bus = locals()["event_bus"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "now_iso" in locals():
            state.now_iso = locals()["now_iso"]
        return None
