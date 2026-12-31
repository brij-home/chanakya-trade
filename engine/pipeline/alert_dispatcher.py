"""
engine/pipeline/alert_dispatcher.py
───────────────────────────────────
Extracted provenance & lifecycle tagger for multi-channel alert dispatch.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional

from config.constants import FNO_INDEX_ROOTS

_INDEX_SYMS_SET = FNO_INDEX_ROOTS


@dataclass(frozen=True)
class DispatchClassification:
    env_tag: str  # "[TEST]" | "[OFF-MARKET/EOD]" | "[LIVE]"
    is_test: bool
    in_market: bool
    is_update: bool
    is_runner_exit: bool
    is_t0_5: bool
    is_t1: bool
    is_t2: bool
    is_final: bool
    is_target: bool
    is_session_exit: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_alert_dispatch(alert: Any, *, in_market: bool) -> DispatchClassification:
    """Classify provenance tag and lifecycle milestone flags deterministically."""
    aid = str(getattr(alert, "alert_id", "") or "")
    id_prefix_is_test = aid.startswith("test-") or aid.startswith("mock-")
    _metrics_a = getattr(alert, "metrics", None)
    _metrics_dict = _metrics_a if isinstance(_metrics_a, dict) else {}
    _bad_sources = {"SYNTHETIC", "MOCK", "TEST", "PAPER_SIM"}
    _src_vals = {
        str(getattr(alert, "provenance", "") or "").upper(),
        str(getattr(alert, "data_source", "") or "").upper(),
        str(_metrics_dict.get("source", "") or "").upper(),
        str(_metrics_dict.get("provenance", "") or "").upper(),
    }
    _env_u = str(getattr(alert, "environment", "") or "").upper()
    is_test = (
        _env_u in ("TEST", "SIMULATION", "PAPER")
        or (not getattr(alert, "is_live", False))
        or id_prefix_is_test
        or bool(getattr(alert, "is_mock", False) or _metrics_dict.get("is_mock"))
        or bool(_src_vals & _bad_sources)
    )
    if is_test:
        env_tag = "[TEST]"
    elif not in_market:
        env_tag = "[OFF-MARKET/EOD]"
    else:
        env_tag = "[LIVE]"

    stage = str(getattr(alert, "stage", "") or "")
    t_status = str(getattr(alert, "target_status", "") or "")
    arch_reason = str(getattr(alert, "archive_reason", "") or "").lower()

    is_update = bool(
        getattr(alert, "telegram_dispatched", False)
        or getattr(alert, "is_invalidated", False)
        or t_status
    )

    is_runner_exit = stage in (
        "RUNNER_EXIT",
        "PROFIT_SECURED",
        "BREAKEVEN_EXIT",
        "RUNNER_CLOSED",
    ) or t_status in ("RUNNER_CLOSED", "RUNNER_EXIT", "PROFIT_SECURED")

    is_t0_5 = (
        stage in ("T0_5_ACHIEVED", "DE_RISK_0_5R")
        or "T0_5" in t_status
        or "T0.5" in t_status
        or "TARGET_0_5" in t_status
    )
    is_t1 = "T1" in t_status or stage == "T1_ACHIEVED"
    is_t2 = stage == "T2_ACHIEVED" or "T2" in t_status or "TARGET_2" in t_status

    is_session_exit = (
        stage in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED")
        or t_status
        in (
            "SESSION_CLOSE_EXIT",
            "SESSION_EXPIRED",
            "TIME_STOP_EXIT",
            "TIME_STOP_SCRATCH",
            "TIME_EXPIRED",
            "STAGNATION_SCRATCH",
            "SCRATCH",
            "STOP_LOSS_EXIT",
            "STOP_LOSS",
            "INVALIDATED",
        )
        or "session close" in arch_reason
        or "session expired" in arch_reason
    )
    is_final = (not is_session_exit) and (
        stage in ("TARGET_ACHIEVED", "FINAL_TARGET", "FINAL_TARGET_HIT")
        or (stage == "COMPLETED" and "TARGET" in t_status.upper())
        or "FINAL" in t_status
        or ("TARGET" in t_status and "PENDING" not in t_status and not (is_t0_5 or is_t1 or is_t2))
    )
    is_target = is_t0_5 or is_t1 or is_t2 or is_final

    return DispatchClassification(
        env_tag=env_tag,
        is_test=is_test,
        in_market=in_market,
        is_update=is_update,
        is_runner_exit=is_runner_exit,
        is_t0_5=is_t0_5,
        is_t1=is_t1,
        is_t2=is_t2,
        is_final=is_final,
        is_target=is_target,
        is_session_exit=is_session_exit,
    )


def dispatch_alert(
    engine_owner: Any,
    alert: Any,
    *,
    datetime_cls: Any = None,
    telegram_only: bool = False,
) -> None:
    """Broadcasts alert across SSE, desktop, Telegram, and terminal channels."""
    import logging
    import os
    import sys
    import time
    from datetime import datetime, time as dtime

    _dt_cls = datetime_cls or datetime
    logger = logging.getLogger("engine.auto_alert_engine")
    from config.constants import IST

    if not telegram_only and (
        getattr(alert, "telegram_dispatched", False)
        or getattr(alert, "is_invalidated", False)
        or getattr(alert, "target_status", None)
    ):
        alert.update_count = getattr(alert, "update_count", 0) + 1

    from engine.alerts import _is_market_hours

    in_market = _is_market_hours(alert.exchange)
    _dc = classify_alert_dispatch(alert, in_market=in_market)
    is_test = _dc.is_test
    env_tag = _dc.env_tag
    is_runner_exit = _dc.is_runner_exit
    is_t0_5 = _dc.is_t0_5
    is_t1 = _dc.is_t1
    is_t2 = _dc.is_t2
    is_final = _dc.is_final
    is_target = _dc.is_target

    is_time_stop_exit = (
        alert.stage
        in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "EXPIRED", "STAGNATION_SCRATCH", "SCRATCH")
        or alert.target_status
        in (
            "TIME_STOP_EXIT",
            "TIME_STOP_SCRATCH",
            "TIME_EXPIRED",
            "STAGNATION_SCRATCH",
            "SCRATCH",
        )
        or "time-stop" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "stagnation" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "scratch" in str(getattr(alert, "archive_reason", "") or "").lower()
        or "time-stop" in str(getattr(alert, "invalidation_reason", "") or "").lower()
        or "stagnation" in str(getattr(alert, "invalidation_reason", "") or "").lower()
        or "time-stop" in str(getattr(alert, "summary", "") or "").lower()
        or "stagnation" in str(getattr(alert, "summary", "") or "").lower()
    )

    is_trail = (
        alert.stage
        in (
            "TRAILING_UPDATE",
            "DE_RISK_0_5R",
            "BREAKEVEN_LOCKED",
            "TRAIL_POST_SWEEP",
            "COMPRESS_STALL_RISK",
        )
        and not is_time_stop_exit
    )

    is_spread_milestone = (
        str(alert.stage or "").startswith("SPREAD_")
        or str(alert.target_status or "").startswith("SPREAD_")
        or str(getattr(alert, "milestone_type", "") or "").startswith("SPREAD_")
        or alert.stage
        in (
            "FREE_ROLL_UNLOCKED",
            "SPREAD_FREE_ROLL",
            "SPREAD_PROFIT_70",
            "SPREAD_SHORT_STRIKE_TOUCH",
            "SPREAD_STOP_LOSS",
        )
    )

    # Zero False Updates / Mathematical Integrity Gate (Invariants 10 & 23):

    # Enforce that price has physically/mathematically reached the claimed target level!

    # Prevents any false "TARGET 1 HIT", "TARGET 2 HIT", or "FINAL TARGET HIT" from ever being broadcast.

    if is_t1 or is_t2 or is_final or is_t0_5:
        is_valid, veto_reason = engine_owner.validate_milestone_integrity(alert)

        if not is_valid:
            logger.error(
                f"[AutoAlertEngine] 🚨 MILESTONE INTEGRITY VETO for {alert.symbol} ({alert.alert_id}): {veto_reason}!"
            )

            with engine_owner.lock_guard():
                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "MILESTONE_VETOED",
                        f"Milestone Integrity Gate VETO: {veto_reason}",
                        actor="INTEGRITY_GATE",
                        details={
                            "reason": veto_reason,
                            "stage": alert.stage,
                            "target_status": alert.target_status,
                            "ltp": alert.ltp,
                        },
                    )

                # Demote / rectify stage if it was falsely marked as T1

                if alert.stage in ("T1_ACHIEVED", "TARGET_1", "TARGET_1_HIT"):
                    if "T1_ACHIEVED" in (alert.achieved_milestones or []):
                        alert.achieved_milestones.remove("T1_ACHIEVED")

                    is_t0_5_valid, _ = engine_owner.validate_milestone_integrity_for_target(
                        alert, "T0_5"
                    )

                    if is_t0_5_valid:
                        alert.stage = "T0_5_ACHIEVED"

                        alert.target_status = "T0_5_ACHIEVED"

                        if "T0_5_ACHIEVED" not in (alert.achieved_milestones or []):
                            alert.achieved_milestones.append("T0_5_ACHIEVED")

                    else:
                        alert.stage = "TRAILING_UPDATE"

                        alert.target_status = "PENDING"

                elif alert.stage in ("T2_ACHIEVED", "TARGET_2", "TARGET_2_HIT"):
                    if "T2_ACHIEVED" in (alert.achieved_milestones or []):
                        alert.achieved_milestones.remove("T2_ACHIEVED")

                    is_t1_valid, _ = engine_owner.validate_milestone_integrity_for_target(
                        alert, "T1"
                    )

                    if is_t1_valid:
                        alert.stage = "T1_ACHIEVED"

                        alert.target_status = "T1_ACHIEVED"

                    else:
                        alert.stage = "TRAILING_UPDATE"

                        alert.target_status = "PENDING"

                elif is_final or alert.stage in (
                    "TARGET_ACHIEVED",
                    "FINAL_TARGET",
                    "FINAL_TARGET_HIT",
                ):
                    for m in ("FINAL_TARGET", "FINAL_ACHIEVED", "TARGET_ACHIEVED"):
                        if m in (alert.achieved_milestones or []):
                            alert.achieved_milestones.remove(m)

                    is_t2_valid, _ = engine_owner.validate_milestone_integrity_for_target(
                        alert, "T2"
                    )

                    if is_t2_valid:
                        alert.stage = "T2_ACHIEVED"

                        alert.target_status = "T2_ACHIEVED"

                    else:
                        is_t1_valid, _ = engine_owner.validate_milestone_integrity_for_target(
                            alert, "T1"
                        )

                        if is_t1_valid:
                            alert.stage = "T1_ACHIEVED"

                            alert.target_status = "T1_ACHIEVED"

                        else:
                            alert.stage = "TRAILING_UPDATE"

                            alert.target_status = "PENDING"

                elif alert.stage in ("T0_5_ACHIEVED", "DE_RISK_0_5R"):
                    if "T0_5_ACHIEVED" in (alert.achieved_milestones or []):
                        alert.achieved_milestones.remove("T0_5_ACHIEVED")

                    alert.stage = "TRAILING_UPDATE"

                    alert.target_status = "PENDING"

                engine_owner._save()

            return

    # Update Post-Target Winner Fatigue Cooldown for Index Assets

    if (is_t1 or is_final) and alert.direction:
        _raw_sym = getattr(alert, "contract_symbol", "") or alert.symbol or ""

        _clean = engine_owner._clean_sym(alert.symbol)

        _underlying = (
            (alert.metrics or {}).get("underlying") if isinstance(alert.metrics, dict) else None
        )

        _idx_cand = (
            _clean
            if _clean in _INDEX_SYMS_SET
            else (_underlying if _underlying in _INDEX_SYMS_SET else None)
        )

        if not _idx_cand:
            for _idx_k in _INDEX_SYMS_SET:
                if _idx_k in _raw_sym.upper():
                    _idx_cand = _idx_k

                    break

        if _idx_cand:
            engine_owner._winner_cooldowns[(_idx_cand, alert.direction.upper())] = time.time()

            # Clear directional failure count on target achievement — successful thesis

            if hasattr(engine_owner, "_directional_failure_history"):
                engine_owner._directional_failure_history.pop(
                    (_idx_cand, alert.direction.upper()), None
                )

                if _clean:
                    engine_owner._directional_failure_history.pop(
                        (_clean, alert.direction.upper()), None
                    )

            logger.info(
                f"[AutoAlertEngine] 🏆 Post-Target Winner Cooldown initiated for {_idx_cand} {alert.direction.upper()}: "
                f"Prior trade hit {'Target 1' if is_t1 else 'Final Target'}. 15-minute fatigue cooldown activated."
            )

    from engine.alert_preferences import alert_preferences, classify_alert_segment

    ui_allowed = alert_preferences.is_alert_allowed(alert, channel="ui")

    desktop_allowed = alert_preferences.is_alert_allowed(alert, channel="desktop")

    sound_allowed = alert_preferences.is_alert_allowed(alert, channel="sound")

    telegram_allowed = alert_preferences.is_alert_allowed(alert, channel="telegram")

    tg_pref_reason = ""

    if not telegram_allowed and hasattr(alert_preferences, "explain_alert_allowed"):
        try:
            _, tg_pref_reason = alert_preferences.explain_alert_allowed(alert, channel="telegram")

        except Exception:
            tg_pref_reason = ""

    alert_dict = alert.to_dict()
    try:
        from engine.alert_view_models.desktop_vm import build_alert_view_model

        alert_dict["vm"] = build_alert_view_model(alert_dict)
    except Exception as exc_vm_d:
        logger.debug(f"[AlertDispatcher] VM attach skipped: {exc_vm_d}")

    alert_dict["segment"] = classify_alert_segment(alert)

    alert_dict["ui_allowed"] = ui_allowed

    alert_dict["sound_allowed"] = sound_allowed

    alert_dict["env_tag"] = env_tag

    alert_dict["is_live"] = not is_test

    alert_dict["environment"] = "TEST" if is_test else ("EOD" if not in_market else "LIVE")

    alert_dict["is_target"] = is_target

    alert_dict["is_trail"] = is_trail

    now_ts_str = (
        alert.invalidated_at
        or alert.created_at
        or _dt_cls.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    )

    alert_dict["timestamp"] = now_ts_str

    # 1. Server-Sent Events (SSE) stream -> pushes to React UI Toast & Alerts View

    if not telegram_only:
        try:
            from web.sse import event_bus

            sys_type = "market_alert"

            if alert.is_invalidated:
                sys_type = "invalidation_alert"

            elif is_runner_exit:
                sys_type = "runner_exit_achieved"

            elif is_time_stop_exit:
                sys_type = "time_stop_expired"

            elif is_t0_5:
                sys_type = "target_0_5_achieved"

            elif is_t1:
                sys_type = "target_1_achieved"

            elif is_t2:
                sys_type = "target_2_achieved"

            elif is_target:
                sys_type = "target_achieved"

            from web.domain_events import create_alert_domain_event

            evt_type = "ALERT_CREATED"

            if alert.is_invalidated:
                evt_type = "ALERT_INVALIDATED"

            elif is_runner_exit:
                evt_type = "RUNNER_CLOSED"

            elif is_t1 or is_t2 or is_target or is_t0_5:
                evt_type = "MILESTONE_ACHIEVED"

            elif is_trail:
                evt_type = "TRAILING_STOP_UPDATE"

            elif getattr(alert, "is_ignited", False):
                evt_type = "ALERT_IGNITED"

            domain_evt = create_alert_domain_event(alert, event_type=evt_type)

            event_bus.publish_domain_event(domain_evt)

            event_bus.publish_sync("alert", alert_dict)

            event_bus.publish_sync(
                "system",
                {
                    "type": sys_type,
                    "alert": alert_dict,
                    "is_invalidated": alert.is_invalidated,
                    "is_runner_exit": is_runner_exit,
                    "is_target": is_target,
                    "is_trail": is_trail,
                    "environment": alert.environment,
                    "segment": alert_dict["segment"],
                    "ui_allowed": ui_allowed,
                    "sound_allowed": sound_allowed,
                },
            )

            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "SSE_BROADCAST",
                    f"Broadcast to UI clients via SSE ({alert.stage})",
                    actor="DISPATCH_GATE",
                    details={"sys_type": sys_type, "ui_allowed": ui_allowed},
                )

        except Exception as e:
            logger.debug(f"[AutoAlertEngine] SSE publish error: {e}")

    # 2. Desktop notification

    if not telegram_only:
        try:
            if desktop_allowed:
                from engine.alerts import _desktop_notify

                ts_short = now_ts_str.split(" ")[-2] if " " in now_ts_str else now_ts_str

                item_label = alert.contract_symbol or alert.symbol

                if alert.is_invalidated:
                    desktop_title = f"⚠️ {env_tag} [{ts_short}] VIEW INVALIDATED: {item_label}"

                    desktop_msg = alert.invalidation_reason or alert.summary

                elif is_runner_exit:
                    desktop_title = (
                        f"🏁 {env_tag} [{ts_short}] RUNNER EXIT (PROFIT SECURED): {item_label}"
                    )

                    desktop_msg = (
                        alert.archive_reason
                        or alert.summary
                        or "Trailing stop triggered, profit secured."
                    )

                elif is_time_stop_exit:
                    desktop_title = (
                        f"⏱️ {env_tag} [{ts_short}] SETUP EXPIRED (TIME-STOP): {item_label}"
                    )

                    desktop_msg = (
                        alert.archive_reason
                        or alert.invalidation_reason
                        or alert.summary
                        or "Setup did not trigger within momentum window."
                    )

                elif is_t0_5:
                    desktop_title = (
                        f"🎯 {env_tag} [{ts_short}] TARGET 0.5 (SCALE 1) HIT: {item_label}"
                    )

                    desktop_msg = f"{alert.trailing_decision or 'SCALE 35% & TRAIL TO COST'}: {alert.trailing_rationale or alert.summary}"

                elif is_t1:
                    desktop_title = f"🎯 {env_tag} [{ts_short}] TARGET 1 HIT: {item_label}"

                    desktop_msg = f"{alert.trailing_decision or 'BOOK 50% & TRAIL TO BREAKEVEN'}: {alert.trailing_rationale or alert.summary}"

                elif is_t2:
                    desktop_title = f"🚀 {env_tag} [{ts_short}] TARGET 2 HIT: {item_label}"

                    desktop_msg = f"{alert.trailing_decision or 'SCALE FURTHER / TRAIL RUNNER'}: {alert.trailing_rationale or alert.summary}"

                elif is_target:
                    desktop_title = f"🏁 {env_tag} [{ts_short}] FINAL TARGET HIT: {item_label}"

                    desktop_msg = f"{alert.trailing_decision or 'TARGET ACHIEVED'}: {alert.trailing_rationale or alert.summary}"

                elif is_trail:
                    desktop_title = f"📈 {env_tag} [{ts_short}] TRAIL STOP: {item_label} → ₹{alert.trailing_stop or 0:,.2f}"

                    desktop_msg = alert.trailing_rationale or alert.summary

                else:
                    desktop_title = f"{env_tag} [{ts_short}] {alert.headline}"

                    desktop_msg = alert.summary

                _desktop_notify(
                    title=desktop_title,
                    message=desktop_msg,
                )

        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

    # 3. Telegram push with multi-layer deduplication & decisive institutional formatting

    try:
        # STRICT PROVENANCE ISOLATION: Never push TEST, mock, or simulated alerts to user's real Telegram

        if (
            is_test
            or getattr(alert, "environment", "LIVE") == "TEST"
            or not getattr(alert, "is_live", True)
            or alert.alert_id.startswith("test-")
            or alert.alert_id.startswith("mock-")
        ):
            return

        is_disqualified = bool(
            alert.stage in ("CANCELLED", "DISQUALIFIED", "SETUP_DISQUALIFIED")
            or alert.target_status in ("SETUP_DISQUALIFIED", "DISQUALIFIED", "CANCELLED")
            or "SETUP DISQUALIFIED" in (getattr(alert, "headline", "") or "").upper()
            or "PRE-TRADE VETO" in (getattr(alert, "headline", "") or "").upper()
        )

        is_milestone = (
            alert.is_invalidated
            or is_disqualified
            or is_runner_exit
            or is_time_stop_exit
            or is_spread_milestone
            or alert.stage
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
                "IN_FLIGHT_WARNING",
                "T0_5_ACHIEVED",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "TARGET_ACHIEVED",
                "COMPLETED",
                "SESSION_CLOSE_EXIT",
                "SPREAD_FREE_ROLL",
                "SPREAD_PROFIT_70",
                "SPREAD_SHORT_STRIKE_TOUCH",
                "SPREAD_STOP_LOSS",
                "FREE_ROLL_UNLOCKED",
                "DE_RISK_0_5R",
                "TARGET_0_5",
                "T0.5_ACHIEVED",
                "SCALE_1_ACHIEVED",
                "DE_RISK",
                "BREAKEVEN_LOCKED",
            )
            or alert.target_status
            in (
                "TIME_EXPIRED",
                "TIME_STOP_EXIT",
                "TIME_STOP_SCRATCH",
                "SETUP_DISQUALIFIED",
                "DE_RISK_0_5R",
                "TARGET_0_5",
                "T0.5_ACHIEVED",
                "SCALE_1_ACHIEVED",
                "DE_RISK",
            )
            or is_t0_5
            or is_t1
            or is_t2
            or is_target
            or is_trail
        )

        def _suppress_tg(reason: str) -> None:

            logger.info(
                f"[AutoAlertEngine] 🛑 Telegram suppressed for {alert.symbol} ({alert.alert_id}): {reason}"
            )

            aid = getattr(alert, "alert_id", "")

            is_radar = (
                "radar" in reason.lower()
                or "early warning" in reason.lower()
                or "primed" in reason.lower()
                or "coiling" in reason.lower()
                or getattr(alert, "stage", "") in ("EARLY_WARNING", "PRIMED", "COILING")
            )

            status_tag = "HELD_RADAR" if is_radar else "HELD"

            with engine_owner.lock_guard():
                if not is_milestone:
                    alert.telegram_delivery_status = status_tag

                    alert.telegram_suppression_reason = reason

                    alert.telegram_dispatched = False

                    engine_owner._dispatched_milestones.discard(f"{aid}:PRIMARY_SETUP")

                else:
                    if not getattr(alert, "telegram_dispatched", False):
                        alert.telegram_delivery_status = status_tag

                    existing_suppr = getattr(alert, "telegram_suppression_reason", None)
                    if (
                        existing_suppr
                        and not getattr(alert, "telegram_dispatched", False)
                        and "zero-ghost" in reason.lower()
                    ):
                        if "zero-ghost" not in str(existing_suppr).lower():
                            alert.telegram_suppression_reason = (
                                f"{existing_suppr} | Milestone held (Zero-Ghost)"
                            )
                    else:
                        alert.telegram_suppression_reason = reason

                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "TELEGRAM_HELD",
                        f"Held from Telegram: {reason}",
                        actor="TELEGRAM_GATE",
                        details={
                            "reason": reason,
                            "stage": alert.stage,
                            "confidence": alert.confidence,
                        },
                    )

                engine_owner._save()

            try:
                from web.sse import event_bus

                _upd_dict = alert.to_dict()
                try:
                    from engine.alert_view_models.desktop_vm import build_alert_view_model

                    _upd_dict["vm"] = build_alert_view_model(_upd_dict)
                except Exception as exc_vm_u1:
                    logger.debug(f"[AlertDispatcher] Update VM attach skipped: {exc_vm_u1}")
                event_bus.publish_sync(
                    "alerts",
                    {"type": "alert_updated", "alert": _upd_dict},
                )

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        # Ad-hoc / Scratch Script Protection:

        # Prevent python -c or scratch one-liners from broadcasting live Telegram messages

        # unless ALLOW_MANUAL_TELEGRAM_DISPATCH=1 is explicitly set in environment.

        is_cli_adhoc = bool(sys.argv and sys.argv[0] == "-c")

        if is_cli_adhoc and os.environ.get("ALLOW_MANUAL_TELEGRAM_DISPATCH", "0").lower() not in (
            "1",
            "true",
        ):
            _suppress_tg("Ad-hoc script run (ALLOW_MANUAL_TELEGRAM_DISPATCH disabled)")

            return

        # Check Alert Preferences routing gate

        if not telegram_allowed:
            _tg_enabled = bool(
                getattr(getattr(alert_preferences, "telegram", None), "enabled", True)
            )
            if not _tg_enabled:
                _pref_msg = (
                    f"Telegram notifications disabled in preferences ({tg_pref_reason})"
                    if tg_pref_reason
                    else "Telegram notifications disabled in preferences"
                )
            else:
                _pref_msg = (
                    f"Held by Telegram preference policy: {tg_pref_reason}"
                    if tg_pref_reason
                    else "Held by Telegram preference policy"
                )
            _suppress_tg(_pref_msg)

            return

        # OPTION B: Curated Post-Market Telegram Discipline

        # When the market is closed for this asset's exchange (e.g. NSE/BSE/NFO outside 09:15-15:30 IST):

        # 1. Strictly suppress intraday fast-derivatives / scalps (Gamma Blasts, Options Momentum, Intraday Sparks, Circuit Proximity).

        # 2. Only permit high-conviction positional swing setups (Precursor Radar, Asymmetric Opportunity, Squeeze) with confidence >= 90%.

        # 3. Existing position lifecycle updates (Invalidations, Targets, Trailing stops, In-flight warnings, Disqualifications)

        # ZERO-GHOST LIFECYCLE INVARIANT:

        # Downstream lifecycle updates (Invalidations, Targets, Trailing stops, In-flight warnings)

        # must NEVER be dispatched to Telegram if the original signal was not dispatched to Telegram!

        if is_milestone:
            has_sent_setup = getattr(alert, "telegram_dispatched", False) and getattr(
                alert, "telegram_delivery_status", None
            ) not in ("HELD", "HELD_RADAR", "SUPPRESSED")

            if not has_sent_setup:
                if is_disqualified:
                    _dq_reason = (
                        getattr(alert, "archive_reason", None)
                        or getattr(alert, "invalidation_reason", None)
                        or f"Setup disqualified ({alert.target_status or alert.stage})"
                    )
                    _suppress_tg(f"Setup disqualified before Telegram dispatch: {_dq_reason}")
                else:
                    _suppress_tg(
                        f"Lifecycle milestone ({alert.stage} / is_invalidated={alert.is_invalidated}) held: Original signal was not broadcast to Telegram"
                    )

                return

            # Suppress non-actionable chatter milestones from Telegram

            if alert.stage in ("SPREAD_SHORT_STRIKE_TOUCH",):
                _suppress_tg(f"Milestone {alert.stage} held in Terminal UI only")

                return

        # "SIGNAL ONCE" DISCIPLINE:

        # An alert setup card is dispatched to Telegram ONCE. All subsequent Telegram notifications

        # for this alert must strictly be verified lifecycle milestones (T0_5, T1, T2, FINAL, TRAIL, RUNNER_EXIT, INVALIDATED).

        if not is_milestone and getattr(alert, "telegram_dispatched", False):
            logger.info(
                f"[AutoAlertEngine] 🛑 Suppressed duplicate {alert.stage} Telegram card for {alert.symbol} ({alert.alert_id}): "
                f"Primary trade setup was already dispatched once on Telegram."
            )

            return

        if not is_milestone:
            _pre_held = (
                (alert.metrics or {}).get("_pre_dispatch_held")
                if isinstance(getattr(alert, "metrics", None), dict)
                else None
            )
            if _pre_held:
                _suppress_tg(str(_pre_held))
                return
            if not is_test and not getattr(alert, "telegram_dispatched", False):
                _ws_q_disp = None
                try:
                    from market.quotes import get_quote as _gq_disp

                    _q_sym_d = getattr(alert, "contract_symbol", None) or alert.symbol
                    if _q_sym_d:
                        _qm_d = _gq_disp([_q_sym_d], ws_only=True) or {}
                        _qo_d = _qm_d.get(_q_sym_d) or (
                            next(iter(_qm_d.values())) if _qm_d else None
                        )
                        if _qo_d is not None:
                            _ws_q_disp = {
                                "ltp": getattr(_qo_d, "last_price", None)
                                or getattr(_qo_d, "ltp", 0.0),
                                "ask": getattr(_qo_d, "ask", None),
                                "bid": getattr(_qo_d, "bid", None),
                                "timestamp": getattr(_qo_d, "received_at", None)
                                or getattr(_qo_d, "timestamp", None),
                            }
                except Exception:
                    _ws_q_disp = None
                import os as _os_disp

                _is_test_disp = bool(
                    _os_disp.environ.get("CHANAKYA_TESTING") == "1"
                    or "PYTEST_CURRENT_TEST" in _os_disp.environ
                )
                _is_live_disp = bool(
                    getattr(alert, "is_live", False) and getattr(alert, "environment", "") == "LIVE"
                )
                _disp_ok, _disp_reason = engine_owner.revalidate_pre_dispatch(
                    alert,
                    current_quote=_ws_q_disp,
                    require_quote=bool(not _is_test_disp and _is_live_disp and in_market),
                )
                if not _disp_ok:
                    _suppress_tg(f"Pre-dispatch gate held Telegram dispatch: {_disp_reason}")
                    return

            passes_apex, apex_reason = engine_owner._eval_telegram_apex_gate(
                alert, in_market=in_market
            )

            if not passes_apex:
                _suppress_tg(apex_reason)

                return

        from engine.alert_preferences import classify_alert_segment

        target_seg = classify_alert_segment(alert)

        alert.segment = target_seg

        # Anti-flood / deduplication filter for Telegram channel

        now_ts = time.time()

        with engine_owner.lock_guard():
            aid = getattr(alert, "alert_id", "")

            c_tag = getattr(alert, "contract_symbol", "") or alert.symbol

            clean_sym = engine_owner._clean_sym(alert.symbol)

            cur_stage = getattr(alert, "stage", "")

            cur_target_status = getattr(alert, "target_status", "")

            # Re-evaluate is_milestone under lock to guarantee state coherence against concurrent background evaluation

            if not is_milestone and (
                cur_stage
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
                    "IN_FLIGHT_WARNING",
                    "T0_5_ACHIEVED",
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "COMPLETED",
                    "SESSION_CLOSE_EXIT",
                    "SPREAD_FREE_ROLL",
                    "SPREAD_PROFIT_70",
                    "SPREAD_SHORT_STRIKE_TOUCH",
                    "SPREAD_STOP_LOSS",
                    "FREE_ROLL_UNLOCKED",
                    "DE_RISK_0_5R",
                    "TARGET_0_5",
                    "T0.5_ACHIEVED",
                    "SCALE_1_ACHIEVED",
                    "DE_RISK",
                    "BREAKEVEN_LOCKED",
                )
                or cur_target_status
                in (
                    "TIME_EXPIRED",
                    "TIME_STOP_EXIT",
                    "TIME_STOP_SCRATCH",
                    "SETUP_DISQUALIFIED",
                    "DE_RISK_0_5R",
                    "TARGET_0_5",
                    "T0.5_ACHIEVED",
                    "SCALE_1_ACHIEVED",
                    "DE_RISK",
                )
            ):
                is_milestone = True

            # ZERO-GHOST LIFECYCLE INVARIANT (Under Lock):

            # If this is a milestone but the original setup was not dispatched to Telegram, suppress immediately!

            if is_milestone:
                has_sent_setup_locked = getattr(alert, "telegram_dispatched", False) and getattr(
                    alert, "telegram_delivery_status", None
                ) not in (
                    "HELD",
                    "HELD_RADAR",
                    "SUPPRESSED",
                )

                if not has_sent_setup_locked:
                    if is_disqualified or cur_target_status in (
                        "SETUP_DISQUALIFIED",
                        "DISQUALIFIED",
                        "CANCELLED",
                    ):
                        _dq_reason_lk = (
                            getattr(alert, "archive_reason", None)
                            or getattr(alert, "invalidation_reason", None)
                            or f"Setup disqualified ({cur_target_status or cur_stage})"
                        )
                        _suppress_tg(
                            f"Setup disqualified before Telegram dispatch: {_dq_reason_lk}"
                        )
                    else:
                        _suppress_tg(
                            f"Lifecycle milestone ({cur_stage} / is_invalidated={alert.is_invalidated}) held: Original signal was not broadcast to Telegram"
                        )

                    return

            # 1. Post-Terminal Shield: If terminal exit already fired for this alert ID, suppress EVERYTHING!

            m_key_terminal = f"{aid}:TERMINAL_EXIT"

            if m_key_terminal in engine_owner._dispatched_milestones:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Suppressed post-terminal Telegram dispatch for {alert.symbol} ({aid}): "
                    f"Terminal exit already dispatched to Telegram."
                )

                return

            # 2. Universal "Signal Once" Latch (Inside Lock):

            # An alert's primary setup card must NEVER be dispatched to Telegram more than once.

            m_key_primary = f"{aid}:PRIMARY_SETUP"

            if not is_milestone:
                if (
                    getattr(alert, "telegram_dispatched", False)
                    or m_key_primary in engine_owner._dispatched_milestones
                ):
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Suppressed duplicate Telegram card for {alert.symbol} ({aid}) in stage {cur_stage}: "
                        f"Primary trade setup was already dispatched once on Telegram."
                    )

                    return

                # Latch in-flight reservation so concurrent threads do not double-dispatch

                engine_owner._dispatched_milestones.add(m_key_primary)

            # Atomic milestone / exit re-evaluation under lock to eliminate race conditions

            cur_is_runner_exit = (
                is_runner_exit
                or cur_stage
                in (
                    "RUNNER_EXIT",
                    "PROFIT_SECURED",
                    "BREAKEVEN_EXIT",
                    "RUNNER_CLOSED",
                )
                or cur_target_status in ("RUNNER_CLOSED", "RUNNER_EXIT", "PROFIT_SECURED")
            )

            is_session_close = (
                cur_target_status == "SESSION_CLOSE_EXIT"
                or cur_stage in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED")
                or "session close exit" in (getattr(alert, "archive_reason", "") or "").lower()
                or "session expired" in (getattr(alert, "archive_reason", "") or "").lower()
            )

            cur_is_time_stop = (
                is_time_stop_exit
                or cur_stage
                in (
                    "TIME_STOP_EXIT",
                    "TIME_STOP_SCRATCH",
                    "EXPIRED",
                )
                or cur_target_status in ("TIME_STOP_EXIT", "TIME_STOP_SCRATCH", "TIME_EXPIRED")
            )

            cur_is_invalidated = alert.is_invalidated or cur_stage == "INVALIDATED"

            if cur_is_runner_exit:
                # Fix 1: TERMINAL_EXIT is the shared canonical key covering BOTH

                # RUNNER_EXIT and INVALIDATED paths — prevents cross-path dual dispatch

                m_key1 = f"{alert.symbol}:{alert.alert_type}:RUNNER_EXIT"

                m_key2 = f"{c_tag}:{aid}:RUNNER_EXIT"

                if (
                    m_key_terminal in engine_owner._dispatched_milestones
                    or m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key_terminal)

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

            elif is_session_close:
                m_key1 = f"{alert.symbol}:{alert.alert_type}:SESSION_CLOSE"

                m_key2 = f"{c_tag}:{aid}:SESSION_CLOSE"

                if (
                    m_key_terminal in engine_owner._dispatched_milestones
                    or m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key_terminal)

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

            elif cur_is_time_stop:
                m_key1 = f"{alert.symbol}:{alert.alert_type}:TIME_STOP"

                m_key2 = f"{c_tag}:{aid}:TIME_STOP"

                if (
                    m_key_terminal in engine_owner._dispatched_milestones
                    or m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key_terminal)

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

            elif is_disqualified:
                m_key1 = f"{alert.symbol}:{alert.alert_type}:DISQUALIFIED"

                m_key2 = f"{c_tag}:{aid}:DISQUALIFIED"

                if (
                    m_key_terminal in engine_owner._dispatched_milestones
                    or m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key_terminal)

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

            elif cur_is_invalidated:
                # Fix 1: Check TERMINAL_EXIT dedup key first to block if RUNNER_EXIT already fired

                m_key1 = f"{alert.symbol}:{alert.alert_type}:INVALIDATED"

                m_key2 = f"{c_tag}:{aid}:INVALIDATED"

                if (
                    m_key_terminal in engine_owner._dispatched_milestones
                    or m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key_terminal)

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

            elif is_t0_5:
                m_key1 = f"{alert.symbol}:{alert.alert_type}:T0_5"

                m_key2 = f"{c_tag}:{aid}:T0_5"

                m_key3 = f"{c_tag}:{alert.alert_type}:T0_5"

                if (
                    m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                    or m_key3 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

                engine_owner._dispatched_milestones.add(m_key3)

            elif is_t1:
                m_key1 = f"{alert.symbol}:{alert.alert_type}:T1"

                m_key2 = f"{c_tag}:{aid}:T1"

                m_key3 = f"{c_tag}:{alert.alert_type}:T1"

                if (
                    m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                    or m_key3 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

                engine_owner._dispatched_milestones.add(m_key3)

            elif is_t2:
                m_key1 = f"{alert.symbol}:{alert.alert_type}:T2"

                m_key2 = f"{c_tag}:{aid}:T2"

                m_key3 = f"{c_tag}:{alert.alert_type}:T2"

                if (
                    m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                    or m_key3 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

                engine_owner._dispatched_milestones.add(m_key3)

            elif is_target:
                m_key1 = f"{alert.symbol}:{alert.alert_type}:FINAL"

                m_key2 = f"{c_tag}:{aid}:FINAL"

                m_key3 = f"{c_tag}:{alert.alert_type}:FINAL"

                if (
                    m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                    or m_key3 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

                engine_owner._dispatched_milestones.add(m_key3)

            elif is_trail:
                # Significant Updates Only: Intermediate trail ratchets are kept in Terminal UI

                # and silenced on Telegram unless explicitly enabled by user preference

                allow_trails = getattr(
                    alert_preferences.telegram, "allow_intermediate_trails", False
                ) or (
                    os.environ.get("TELEGRAM_ALLOW_TRAILING_UPDATES", "0").lower() in ("1", "true")
                )

                if not allow_trails:
                    return

                m_key = f"{c_tag}:{alert.alert_type}:TRAIL"

                last_t = engine_owner._dispatch_cooldowns.get(m_key, 0.0)

                if (now_ts - last_t) < 900.0:  # 15 min cooldown
                    return

                engine_owner._dispatch_cooldowns[m_key] = now_ts

            elif alert.stage in ("PRIMED", "ACTIONABLE"):
                c_key_suffix = (
                    f":{alert.contract_symbol}"
                    if getattr(alert, "contract_symbol", None)
                    else (
                        f":{alert.strike}:{alert.option_type}"
                        if getattr(alert, "strike", None)
                        else ""
                    )
                )

                v_suffix = ":v2" if "-v2" in aid else ""

                m_key = f"{alert.symbol}:{alert.alert_type}{c_key_suffix}{v_suffix}:{alert.stage}"

                last_stage_t = engine_owner._dispatch_cooldowns.get(m_key, 0.0)

                is_idx_or_apex = bool(
                    target_seg == "FNO_INDEX"
                    or alert.confidence >= 95
                    or getattr(alert, "conviction_tier", "")
                    in ("APEX_CONFLUENCE", "SUPERPERFORMER")
                )

                stage_cooldown = 180.0 if is_idx_or_apex else 1800.0

                if (now_ts - last_stage_t) < stage_cooldown:
                    _suppress_tg(
                        f"{alert.stage} cooldown active ({int(now_ts - last_stage_t)}s < {int(stage_cooldown)}s)"
                    )

                    return

                engine_owner._dispatch_cooldowns[m_key] = now_ts

            elif alert.stage == "EARLY_WARNING":
                c_key_suffix = (
                    f":{alert.contract_symbol}"
                    if getattr(alert, "contract_symbol", None)
                    else (
                        f":{alert.strike}:{alert.option_type}"
                        if getattr(alert, "strike", None)
                        else ""
                    )
                )

                v_suffix = ":v2" if "-v2" in aid else ""

                m_key = f"{alert.symbol}:{alert.alert_type}{c_key_suffix}{v_suffix}:EARLY"

                last_e = engine_owner._dispatch_cooldowns.get(m_key, 0.0)

                is_idx_or_apex = bool(
                    target_seg == "FNO_INDEX"
                    or alert.confidence >= 95
                    or getattr(alert, "conviction_tier", "")
                    in ("APEX_CONFLUENCE", "SUPERPERFORMER")
                )

                ew_cooldown = 180.0 if is_idx_or_apex else 1800.0

                if (now_ts - last_e) < ew_cooldown:
                    _suppress_tg(
                        f"Early warning cooldown active ({int(now_ts - last_e)}s < {int(ew_cooldown)}s)"
                    )

                    return

                engine_owner._dispatch_cooldowns[m_key] = now_ts

            elif alert.stage in ("IGNITED", "ACTIONABLE"):
                # Index Directional Mutex:

                # For index assets or index setups, prevent dispatching back-to-back primary calls

                # in the same direction across different strikes within 15 minutes (900s).

                is_idx_asset = bool(
                    target_seg == "FNO_INDEX"
                    or clean_sym in _INDEX_SYMS_SET
                    or alert.alert_type
                    in ("INDEX_CALL_SETUP", "INDEX_PUT_SETUP", "INDEX_MICRO_SCALP")
                )

                if is_idx_asset:
                    m_key = f"{clean_sym}:{alert.direction}:INDEX_DIR_IGNITED"

                    ignited_cooldown = 900.0  # 15 min directional lock

                else:
                    c_key_suffix = (
                        f":{alert.contract_symbol}"
                        if getattr(alert, "contract_symbol", None)
                        else (
                            f":{alert.strike}:{alert.option_type}"
                            if getattr(alert, "strike", None)
                            else ""
                        )
                    )

                    v_suffix = ":v2" if "-v2" in aid else ""

                    m_key = f"{alert.symbol}:{alert.alert_type}{c_key_suffix}{v_suffix}:IGNITED"

                    is_apex = bool(
                        alert.confidence >= 95
                        or getattr(alert, "conviction_tier", "")
                        in ("APEX_CONFLUENCE", "SUPERPERFORMER")
                    )

                    ignited_cooldown = 180.0 if is_apex else 1800.0

                last_i = engine_owner._dispatch_cooldowns.get(m_key, 0.0)

                if (now_ts - last_i) < ignited_cooldown:
                    _suppress_tg(
                        f"Ignited cooldown active ({int(now_ts - last_i)}s < {int(ignited_cooldown)}s)"
                    )

                    return

                engine_owner._dispatch_cooldowns[m_key] = now_ts

            elif alert.stage == "IN_FLIGHT_WARNING":
                m_key1 = f"{alert.symbol}:{aid}:IN_FLIGHT_WARNING"

                m_key2 = f"{c_tag}:{aid}:IN_FLIGHT_WARNING"

                if (
                    m_key1 in engine_owner._dispatched_milestones
                    or m_key2 in engine_owner._dispatched_milestones
                ):
                    return

                engine_owner._dispatched_milestones.add(m_key1)

                engine_owner._dispatched_milestones.add(m_key2)

        if is_milestone:
            # Fix 5: Increment and persist telegram_update_count ATOMICALLY under lock

            # before rendering, so concurrent dispatches cannot both read count=0 and

            # both produce UPDATE #1. This is the "compare-and-increment before render" pattern.

            with engine_owner.lock_guard():
                next_tg_up = getattr(alert, "telegram_update_count", 0) + 1

                alert.telegram_update_count = next_tg_up

                alert.updated_at = _dt_cls.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

            alert.update_number = next_tg_up

        from bot.alert_templates import render_auto_alert

        from engine.alert_preferences import classify_alert_segment

        tg_msg = render_auto_alert(alert, in_market=in_market)

        # Channel Anchoring: primary signals determine target segment;

        # lifecycle milestones MUST remain anchored to the original chat_id (Invariant 19)

        if not is_milestone:
            target_seg = classify_alert_segment(alert)

            alert.segment = target_seg

            tg_target_chat_id = alert_preferences.get_telegram_chat_id(target_seg)

        else:
            orig_chat = getattr(alert, "telegram_chat_id", None)

            if orig_chat:
                tg_target_chat_id = orig_chat

                target_seg = alert.segment or classify_alert_segment(alert)

            else:
                target_seg = classify_alert_segment(alert)

                tg_target_chat_id = alert_preferences.get_telegram_chat_id(target_seg)

        fno_index_chat_id = alert_preferences.get_telegram_chat_id("FNO_INDEX")

        # F&O Index Telegram Whitelist:

        # Strictly restrict TELEGRAM_FNO_INDEX_CHAT_ID to Nifty, Banknifty, Midcp, and Sensex

        if target_seg == "FNO_INDEX" or (
            tg_target_chat_id
            and fno_index_chat_id
            and str(tg_target_chat_id) == str(fno_index_chat_id)
        ):
            if not alert_preferences.is_fno_index_symbol_allowed(alert.symbol):
                _suppress_tg(
                    f"Suppressed index signal for '{alert.symbol}': restricted to Nifty, Banknifty, Midcp, and Sensex"
                )

                return

        sig_id = (
            getattr(alert, "signal_ref", None)
            or getattr(alert, "signal_id", None)
            or getattr(alert, "alert_id", None)
        )

        m_type = getattr(alert, "milestone_type", None) or getattr(alert, "target_status", None)

        disable_notification = True if m_type == "TRAIL_RATCHET" else None

        # Thread Partitioning: wire root message ID for updates/milestones so downstream messages thread as replies

        reply_to_message_id = None

        if is_milestone:
            reply_to_message_id = getattr(alert, "telegram_root_message_id", None) or getattr(
                alert, "telegram_message_id", None
            )

            if not reply_to_message_id:
                try:
                    from bot.telegram_bot import get_signal_message_id

                    reply_to_message_id = get_signal_message_id(
                        sig_id,
                        chat_id=tg_target_chat_id,
                        alert_id=getattr(alert, "alert_id", None),
                    )

                except Exception as e_suppressed:
                    logger.debug(
                        f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                    )

            # ZERO-GHOST STANDALONE UPDATE GUARD (Invariant 6 & Invariant 19):

            # An update/milestone MUST strictly thread under its parent signal in the exact same channel.

            # If initial signal was not dispatched to Telegram or no parent Telegram message ID

            # could be resolved for this channel, fail closed and SUPPRESS!

            if not getattr(alert, "telegram_dispatched", False) or getattr(
                alert, "telegram_delivery_status", None
            ) in ("HELD", "HELD_RADAR", "SUPPRESSED"):
                _suppress_tg(
                    f"Lifecycle milestone ({alert.stage}) held: Initial signal was not dispatched to Telegram."
                )

                return

            if not reply_to_message_id:
                _suppress_tg(
                    f"Lifecycle milestone ({alert.stage}) held: No Telegram parent message ID found in chat {tg_target_chat_id or 'default'} to thread reply under."
                )

                return

        def _on_tg_sent(msg_id: int) -> None:

            try:
                with engine_owner.lock_guard():
                    if not is_milestone:
                        # Primary trade call anchors all future downstream milestones

                        alert.telegram_root_message_id = int(msg_id)

                        alert.telegram_chat_id = str(tg_target_chat_id or "")

                    elif not getattr(alert, "telegram_root_message_id", None):
                        if getattr(alert, "telegram_dispatched", False) and getattr(
                            alert, "telegram_delivery_status", None
                        ) not in ("HELD", "HELD_RADAR", "SUPPRESSED"):
                            alert.telegram_root_message_id = int(msg_id)

                    if not getattr(alert, "telegram_chat_id", None) and tg_target_chat_id:
                        alert.telegram_chat_id = str(tg_target_chat_id)

                    alert.telegram_message_id = int(msg_id)

                    alert.telegram_delivery_status = "SENT"

                    if hasattr(alert, "record_audit"):
                        alert.record_audit(
                            "TELEGRAM_SENT",
                            f"Dispatched to Telegram chat {tg_target_chat_id or 'default'} (msg {msg_id})",
                            actor="TELEGRAM_GATE",
                            details={
                                "chat_id": str(tg_target_chat_id or ""),
                                "message_id": int(msg_id),
                                "stage": alert.stage,
                            },
                        )

                    if hasattr(engine_owner._repository, "acknowledge_outbox_by_alert_channel"):
                        engine_owner._repository.acknowledge_outbox_by_alert_channel(
                            aid, "TELEGRAM"
                        )

                    engine_owner._save(single_alert=alert)

            except Exception as e_suppressed:
                logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

        # Never block the real-time UI/execution critical path up to 25s waiting on Telegram HTTPS;
        # send_push dispatches non-blocking on background thread + on_success callback (opt-in sync via SYNC_TELEGRAM_WAIT=1).
        sync_root_wait = os.environ.get("SYNC_TELEGRAM_WAIT", "").strip() == "1"
        from engine.outbox_worker import dispatch_telegram_text

        tg_notify_res: Optional[bool] = dispatch_telegram_text(
            tg_msg,
            chat_id=tg_target_chat_id or None,
            signal_id=sig_id,
            disable_notification=disable_notification,
            reply_to_message_id=reply_to_message_id,
            on_success=_on_tg_sent,
            alert_id=getattr(alert, "alert_id", None),
            is_update=bool(is_milestone),
            wait=sync_root_wait,
        )

        # Recover root Telegram message ID from thread registry if on_success was bypassed (e.g., digest dedup)
        if not is_milestone and not getattr(alert, "telegram_root_message_id", None):
            try:
                from bot.telegram_bot import get_signal_message_id

                rec_root_id = get_signal_message_id(
                    sig_id,
                    chat_id=tg_target_chat_id,
                    alert_id=aid,
                ) or get_signal_message_id(
                    sig_id,
                    chat_id=None,
                    alert_id=aid,
                )
                if rec_root_id:
                    with engine_owner.lock_guard():
                        alert.telegram_root_message_id = int(rec_root_id)
                        if not getattr(alert, "telegram_message_id", None):
                            alert.telegram_message_id = int(rec_root_id)
                        engine_owner._save(single_alert=alert)
            except Exception as e_rec_tg:
                logger.debug(
                    f"[AutoAlertEngine] Root Telegram message_id recovery skipped: {e_rec_tg}"
                )

        # Do not falsify SENT provenance when synchronous push explicitly returned False with no root ID
        if (
            not is_milestone
            and tg_notify_res is False
            and not getattr(alert, "telegram_root_message_id", None)
            and not getattr(alert, "telegram_message_id", None)
        ):
            with engine_owner.lock_guard():
                alert.telegram_dispatched = False
                alert.telegram_delivery_status = "FAILED"
                alert.telegram_suppression_reason = (
                    "Telegram delivery failed or returned no message ID"
                )
                if hasattr(alert, "record_audit"):
                    alert.record_audit(
                        "TELEGRAM_FAILED",
                        "Primary Telegram push returned failure without parent message_id",
                        actor="TELEGRAM_GATE",
                        details={"chat_id": str(tg_target_chat_id or ""), "stage": alert.stage},
                    )
                engine_owner._save(single_alert=alert)
            return

        # Secondary Multi-Channel Routing: Free Index Signals Channel (t.me/IndiaIndexSignals)

        # Separate router & SEBI-compliant message formatter for community index channel

        try:
            from engine.free_index_router import free_index_router

            if free_index_router.is_candidate(alert):
                free_cid = free_index_router.get_chat_id()

                if free_cid and str(free_cid) != str(tg_target_chat_id):
                    free_index_router.dispatch(
                        alert,
                        in_market=in_market,
                        is_milestone=is_milestone,
                        sig_id=sig_id,
                        disable_notification=disable_notification,
                        repository=engine_owner._repository,
                    )

        except Exception as e:
            logger.warning(
                f"[AutoAlertEngine] Free index router dispatch failed for {getattr(alert, 'symbol', '')}: {e}",
                exc_info=True,
            )

        # Record channel delivery provenance, segment pacing timestamp, and sector Telegram ledger

        with engine_owner.lock_guard():
            alert.telegram_dispatched = True

            alert.telegram_suppression_reason = None

            if not is_milestone:
                alert.telegram_delivery_status = "SENT"

                alert.telegram_chat_id = str(tg_target_chat_id or "")

                engine_owner._dispatched_milestones.add(f"{aid}:PRIMARY_SETUP")

            if hasattr(alert, "record_audit"):
                alert.record_audit(
                    "TELEGRAM_SENT",
                    f"Dispatched to Telegram channel (confidence: {alert.confidence}%)",
                    actor="TELEGRAM_GATE",
                    details={"confidence": alert.confidence, "stage": alert.stage},
                )

            if not isinstance(alert.dispatched_channels, list):
                alert.dispatched_channels = []

            if "telegram" not in alert.dispatched_channels:
                alert.dispatched_channels.append("telegram")

            if not is_milestone:
                seg_lbl = alert_dict.get("segment") or "GENERAL"

                engine_owner._dispatch_cooldowns[f"PACING:{seg_lbl}"] = now_ts

                engine_owner._dispatch_cooldowns[f"PACING:{seg_lbl}:{alert.symbol}"] = now_ts

                # Update rolling hourly pacing tracker

                _clean_t = engine_owner._clean_sym(alert.symbol)

                is_idx_tg = (
                    seg_lbl == "FNO_INDEX"
                    or _clean_t in engine_owner._watched_indices
                    or any(
                        k in (alert.contract_symbol or alert.symbol).upper()
                        for k in (
                            "NIFTY",
                            "BANKNIFTY",
                            "MIDCP",
                            "SENSEX",
                            "FINNIFTY",
                            "BANKEX",
                        )
                    )
                )

                _today_tg = _dt_cls.now(IST).strftime("%Y-%m-%d")

                _now_time_tg = _dt_cls.now(IST).time()

                if is_idx_tg:
                    engine_owner._hourly_telegram_dispatches["INDEX"].append(now_ts)

                    a_dir_tg = (getattr(alert, "direction", "") or "BULLISH").upper()

                    getattr(engine_owner, "_hourly_index_directional", []).append(
                        (now_ts, a_dir_tg)
                    )

                    engine_owner._daily_index_telegram[_today_tg] = (
                        engine_owner._daily_index_telegram.get(_today_tg, 0) + 1
                    )

                    _half_k = "FIRST_HALF" if _now_time_tg < dtime(12, 30) else "SECOND_HALF"

                    engine_owner._index_half_telegram[_today_tg][_half_k] = (
                        engine_owner._index_half_telegram[_today_tg].get(_half_k, 0) + 1
                    )

                else:
                    engine_owner._hourly_telegram_dispatches.setdefault("STOCKS", []).append(now_ts)

                    is_fno_tg = (seg_lbl == "FNO_STOCK") or bool(
                        alert.contract_symbol
                        and any(x in alert.contract_symbol for x in ("CE", "PE"))
                    )

                    if is_fno_tg:
                        engine_owner._hourly_telegram_dispatches.setdefault("FNO_STOCK", []).append(
                            now_ts
                        )

                        a_dir_tg = (getattr(alert, "direction", "") or "BULLISH").upper()

                        getattr(engine_owner, "_hourly_fno_stock_directional", []).append(
                            (now_ts, a_dir_tg)
                        )

                    else:
                        engine_owner._hourly_telegram_dispatches.setdefault("EQUITY", []).append(
                            now_ts
                        )

                # Update per-sector Telegram dispatch counter and sector hourly pacing

                _sec_tg = (
                    (getattr(alert, "metrics", {}) or {}).get("sector_id")
                    or (getattr(alert, "metrics", {}) or {}).get("sector")
                    or getattr(alert, "sector", None)
                )

                if not _sec_tg:
                    try:
                        from analysis.universe import get_stock_sector

                        _sec_tg, _ = get_stock_sector(alert.symbol)

                    except Exception:
                        _sec_tg = None

                is_stock_opt_tg = (seg_lbl == "FNO_STOCK") or (
                    alert.symbol not in engine_owner._watched_indices
                    and (
                        alert.alert_type in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                        or bool(
                            alert.contract_symbol
                            or alert.strike
                            or getattr(alert, "option_type", None)
                        )
                    )
                )

                if _sec_tg and str(_sec_tg).lower() != "index":
                    clean_sec = str(_sec_tg).lower()

                    sec_key_str = f"fno:{clean_sec}" if is_stock_opt_tg else f"eq:{clean_sec}"

                    engine_owner._sector_daily_telegram[_today_tg][sec_key_str] = (
                        engine_owner._sector_daily_telegram[_today_tg].get(sec_key_str, 0) + 1
                    )

                    engine_owner._sector_daily_telegram[_today_tg][clean_sec] = (
                        engine_owner._sector_daily_telegram[_today_tg].get(clean_sec, 0) + 1
                    )

                    engine_owner._sector_hourly_telegram[sec_key_str].append(now_ts)

                    engine_owner._sector_hourly_telegram[clean_sec].append(now_ts)

            engine_owner._save()

        try:
            from web.sse import event_bus

            _upd_dict2 = alert.to_dict()
            try:
                from engine.alert_view_models.desktop_vm import build_alert_view_model

                _upd_dict2["vm"] = build_alert_view_model(_upd_dict2)
            except Exception as exc_vm_u2:
                logger.debug(f"[AlertDispatcher] Update VM2 attach skipped: {exc_vm_u2}")
            event_bus.publish_sync(
                "alerts",
                {"type": "alert_updated", "alert": _upd_dict2},
            )

        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

    except Exception as e:
        logger.warning(f"[AutoAlertEngine] Telegram dispatch failed: {e}", exc_info=True)

    # 4. Terminal Notification (Rich Panel)

    try:
        from rich.console import Console

        from rich.panel import Panel

        _console = Console()

        if alert.is_invalidated:
            panel_title = f"[bold red]⚠️ {env_tag} ALERT / VIEW INVALIDATED[/bold red]"

            border_color = "red"

        elif alert.stage == "IN_FLIGHT_WARNING":
            panel_title = f"[bold yellow]⚠️ {env_tag} IN-FLIGHT WARNING / DECAY[/bold yellow]"

            border_color = "yellow"

        elif is_target:
            panel_title = f"[bold cyan]🎯 {env_tag} TARGET ACHIEVED[/bold cyan]"

            border_color = "cyan"

        elif is_trail:
            panel_title = f"[bold blue]📈 {env_tag} TRAILING STOP UPDATE[/bold blue]"

            border_color = "blue"

        else:
            panel_title = f"[bold {'magenta' if is_test else 'green'}]🔔 {env_tag} ALERT TRIGGERED[/bold {'magenta' if is_test else 'green'}]"

            border_color = "magenta" if is_test else "green"

        _console.print()

        _console.print(
            Panel(
                f"[bold white]{alert.headline}[/bold white]\n"
                f"{alert.summary}\n\n"
                f"[bold yellow]DECISION:[/bold yellow] {alert.trailing_decision or 'MONITOR_SETUP'} | "
                f"[bold yellow]TRAIL SL:[/bold yellow] ₹{alert.trailing_stop or alert.stop_loss:,.2f}\n"
                f"[dim]🕒 Timestamp: {now_ts_str}[/dim]",
                title=panel_title,
                border_style=border_color,
            )
        )

        print("\a", end="", flush=True)  # Audio chime

    except Exception as e_suppressed:
        logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")
