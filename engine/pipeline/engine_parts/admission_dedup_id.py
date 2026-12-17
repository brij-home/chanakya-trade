"""
engine/pipeline/engine_parts/admission_dedup_id.py — Alert ID deduplication and active alert confluence upgrade.
"""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
    MULTI_SESSION_HORIZONS,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAdmissionDedupIdMixin:
    def _adm_dedup_id_and_lookup(self, state: Any) -> Optional[bool]:
        alert = state.alert
        _is_same_session = state._is_same_session
        clean_target = state.clean_target
        is_idx_target = state.is_idx_target
        is_sim = state.is_sim
        from engine.alert_preferences import alert_preferences
        # Check for existing alert with identical ID

        existing_match = self._get_alert_by_id_unlocked(alert.alert_id)

        if existing_match:
            # If existing alert is still live or in-flight, suppress duplicate insertion!

            if existing_match.stage not in (
                "INVALIDATED",
                "COMPLETED",
                "EXPIRED",
                "RUNNER_EXIT",
            ):
                return False

            # Allow controlled in-session secondary re-entry if the prior alert

            # exited on a minor scratch / trailing breakeven runner stop,

            # provided that a structural reset buffer (>= 15 minutes) has elapsed:

            is_idx_scalp = alert.alert_type in (
                "INDEX_MICRO_SCALP",
                "INDEX_PUT_SETUP",
                "INDEX_CALL_SETUP",
                "GAMMA_BLAST",
            )

            if is_idx_scalp and "-v2" not in alert.alert_id:
                # Enforce structural reset: require at least 15m (900s) after exit

                exit_time_str = (
                    existing_match.archived_at
                    or existing_match.updated_at
                    or existing_match.invalidated_at
                    or ""
                )

                exit_age = 9999.0

                if exit_time_str and os.environ.get("CHANAKYA_TESTING") != "1":
                    try:
                        clean_exit_t = exit_time_str.replace(" IST", "").strip()

                        exit_dt = aae_facade().datetime.fromisoformat(clean_exit_t)

                        if exit_dt.tzinfo is None:
                            exit_dt = exit_dt.replace(tzinfo=IST)

                        exit_age = (aae_facade().datetime.now(IST) - exit_dt).total_seconds()

                    except Exception:
                        exit_age = 9999.0

                min_reentry_cooldown = 900.0  # 15 min structural reset buffer

                if exit_age < min_reentry_cooldown:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Suppressed premature in-session re-entry for {alert.symbol} ({alert.alert_id}): "
                        f"Prior trade exited {int(exit_age)}s ago (< {int(min_reentry_cooldown)}s structural reset buffer)."
                    )

                    return False

                v2_id = re.sub(r"-(\d{8})$", r"-v2-\1", alert.alert_id)

                if self._get_alert_by_id_unlocked(v2_id) is None:
                    logger.info(
                        f"[AutoAlertEngine] 🔄 Permitting in-session secondary re-entry for {alert.symbol} ({v2_id}) "
                        f"after previous {existing_match.stage} exit ({int(exit_age)}s elapsed)."
                    )

                    alert.alert_id = v2_id

                else:
                    return False

            else:
                return False

        else:
            # Cross-Strike Structural Re-Entry Guard for Index & Options Setups:

            # If a prior trade on this index/underlying in the same direction exited recently,

            # do NOT allow hopping to an alternate strike until the 15-minute structural reset has elapsed!

            is_idx_scalp = (
                alert.alert_type
                in (
                    "INDEX_MICRO_SCALP",
                    "INDEX_PUT_SETUP",
                    "INDEX_CALL_SETUP",
                    "GAMMA_BLAST",
                )
                or is_idx_target
            )

            if is_idx_scalp and not is_sim:
                recent_prior = next(
                    (
                        a
                        for a in reversed(self._get_alerts_by_underlying_unlocked(clean_target))
                        if (
                            self._clean_sym(a.symbol) == clean_target
                            or (getattr(a, "metrics", {}) or {}).get("underlying") == clean_target
                            or (
                                clean_target in aae_facade()._INDEX_SYMS_SET
                                and self._clean_sym(a.symbol).startswith(clean_target)
                            )
                        )
                        and (a.direction or "").upper() == (alert.direction or "").upper()
                        and a.stage in ("INVALIDATED", "COMPLETED", "EXPIRED", "RUNNER_EXIT")
                        and _is_same_session(
                            a, self._alert_date(alert) or aae_facade().datetime.now(IST).date()
                        )
                    ),
                    None,
                )

                if recent_prior:
                    exit_time_str = (
                        recent_prior.archived_at
                        or recent_prior.updated_at
                        or recent_prior.invalidated_at
                        or ""
                    )

                    exit_age = 9999.0

                    if exit_time_str and os.environ.get("CHANAKYA_TESTING") != "1":
                        try:
                            clean_exit_t = exit_time_str.replace(" IST", "").strip()
                            exit_dt = aae_facade().datetime.fromisoformat(clean_exit_t)
                            if exit_dt.tzinfo is None:
                                exit_dt = exit_dt.replace(tzinfo=IST)
                            exit_age = (aae_facade().datetime.now(IST) - exit_dt).total_seconds()
                        except Exception as e_exit_age:
                            logger.debug(
                                f"[AutoAlertEngine] Re-entry exit timestamp parse note: {e_exit_age}"
                            )
                            exit_age = 9999.0

                    if exit_age < 900.0:
                        logger.info(
                            f"[AutoAlertEngine] 🛑 Suppressed premature cross-strike re-entry for {alert.symbol}: "
                            f"Prior trade exited {int(exit_age)}s ago (< 900s)."
                        )
                        return False

            # Cross-detector & cross-index macro-impulse cluster coalescing (same direction & zone/120s impulse)
            if (
                not is_sim
                and not getattr(alert, "bypass_cluster_dedup", False)
                and alert.alert_type
                not in ("MULTIBAGGER", "PRECURSOR_RADAR", "DEFINED_RISK_NEUTRAL")
            ):
                try:
                    from engine.alert_identity import (
                        macro_impulse_cluster_key,
                        semantic_cluster_key,
                    )

                    c_key = semantic_cluster_key(
                        clean_target,
                        direction=alert.direction or "BULLISH",
                        horizon=getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY",
                        trigger_price=float(
                            getattr(alert, "trigger_level", 0.0)
                            or getattr(alert, "ltp", 0.0)
                            or 0.0
                        ),
                    )
                    macro_key = macro_impulse_cluster_key(
                        clean_target,
                        direction=alert.direction or "BULLISH",
                        window_sec=120,
                    )
                    if isinstance(alert.details, dict):
                        alert.details["cluster_key"] = c_key
                        if macro_key:
                            alert.details["macro_cluster_key"] = macro_key
                    cluster_leader = next(
                        (
                            a
                            for a in self._get_active_alerts_unlocked()
                            if a.is_active
                            and not getattr(a, "is_invalidated", False)
                            and a.alert_id != alert.alert_id
                            and not (getattr(a, "metrics", {}) or {}).get("shadow_only")
                            and alert_preferences.is_fno_index_symbol_allowed(
                                getattr(a, "symbol", "") or ""
                            )
                            and (
                                (
                                    a.alert_type != alert.alert_type
                                    and (getattr(a, "details", {}) or {}).get("cluster_key")
                                    == c_key
                                )
                                or (
                                    macro_key is not None
                                    and getattr(alert, "stage", "") == "IGNITED"
                                    and getattr(a, "stage", "") == "IGNITED"
                                    and self._clean_sym(a.symbol) != clean_target
                                    and (getattr(a, "details", {}) or {}).get("macro_cluster_key")
                                    == macro_key
                                )
                            )
                        ),
                        None,
                    )
                    if cluster_leader is not None:
                        if isinstance(cluster_leader.details, dict):
                            aligned = cluster_leader.details.setdefault("coalesced_detectors", [])
                            tag_lbl = (
                                f"{clean_target}:{alert.alert_type}"
                                if self._clean_sym(cluster_leader.symbol) != clean_target
                                else alert.alert_type
                            )
                            if tag_lbl not in aligned:
                                aligned.append(tag_lbl)
                        if (alert.confidence or 0) >= (cluster_leader.confidence or 0) + 5:
                            cluster_leader.confidence = min(99, int(alert.confidence))
                        logger.info(
                            f"[AutoAlertEngine] 🧩 Coalesced correlated {clean_target}:{alert.alert_type} into active {cluster_leader.symbol}:{cluster_leader.alert_type} ({macro_key or c_key})"
                        )
                        return False
                except Exception as e_cluster:
                    logger.debug(f"[AutoAlertEngine] Cluster dedup note: {e_cluster}")

        alert_dt_date = self._alert_date(alert) or aae_facade().datetime.now(IST).date()

        # 1a. Check for existing active (in-flight) alert on the same symbol and strategy

        existing_active = next(
            (
                a
                for a in self._get_alerts_by_symbol_unlocked(clean_target)
                if self._clean_sym(a.symbol) == clean_target
                and a.alert_type == alert.alert_type
                and a.direction == alert.direction
                and (
                    (a.contract_symbol or "") == (alert.contract_symbol or "")
                    or (
                        (a.strike or 0) == (alert.strike or 0)
                        and (a.option_type or "") == (alert.option_type or "")
                    )
                    or (not a.contract_symbol and not a.strike)
                    or (not alert.contract_symbol and not alert.strike)
                    or (a.stage == "EARLY_WARNING" and alert.stage == "IGNITED")
                )
                and not a.is_invalidated
                and a.stage
                not in ("INVALIDATED", "COMPLETED", "EXPIRED", "TARGET_ACHIEVED", "RUNNER_EXIT")
            ),
            None,
        )

        if existing_active:
            is_multi_session = (
                (getattr(existing_active, "time_horizon", "") or "").upper()
                in MULTI_SESSION_HORIZONS
                or (getattr(alert, "time_horizon", "") or "").upper() in MULTI_SESSION_HORIZONS
                or (getattr(existing_active, "setup_style", "") or "").upper()
                in ("SWING", "POSITIONAL")
                or (getattr(alert, "setup_style", "") or "").upper() in ("SWING", "POSITIONAL")
                or alert.alert_type
                in (
                    "STAGE_1_TO_2_EXPANSION",
                    "VCP_PIVOT_BREAKOUT",
                    "TTM_SQUEEZE_EXPLOSION",
                    "SMC_SPRING_SWEEP",
                    "RRG_SECTOR_ROTATION",
                    "MULTIBAGGER",
                )
            )

            ex_date = self._alert_date(existing_active)

            # Intraday alerts are retired if incoming alert is from a new official trading day.

            # Multi-session setups (Swing, Positional, Multibagger) span days/weeks and are NEVER retired

            # simply because a calendar session ended.

            from market.calendar import is_trading_day

            exch = (alert.exchange or existing_active.exchange or "NSE").upper()

            if (
                not is_multi_session
                and ex_date
                and ex_date < alert_dt_date
                and not _is_same_session(existing_active, alert_dt_date)
                and is_trading_day(alert_dt_date, exchange=exch)
            ):
                existing_active.stage = "EXPIRED"

                existing_active.is_archived = True

                existing_active.archive_reason = "Prior session record retired"

                existing_active = None
        if "_is_same_session" in locals():
            state._is_same_session = locals()["_is_same_session"]
        if "alert_dt_date" in locals():
            state.alert_dt_date = locals()["alert_dt_date"]
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "existing_active" in locals():
            state.existing_active = locals()["existing_active"]
        if "is_idx_target" in locals():
            state.is_idx_target = locals()["is_idx_target"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        return None

    def _adm_dedup_upgrade(self, state: Any) -> Optional[bool]:
        alert = state.alert
        existing_active = state.existing_active
        from engine.alert_preferences import alert_preferences

        if existing_active.stage == "EARLY_WARNING" and alert.stage == "IGNITED":
            now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

            # Preserve original call time BEFORE overwriting created_at (prevents '0s ago' bug)

            if not existing_active.original_call_time:
                existing_active.original_call_time = existing_active.created_at

            # Preserve Telegram message ID / root so ignited signals and downstream milestones thread correctly

            prior_tg_root = getattr(existing_active, "telegram_root_message_id", None) or getattr(
                existing_active, "telegram_message_id", None
            )

            prior_sig_ref = existing_active.signal_ref

            existing_active.stage = "IGNITED"

            existing_active.triggered_at = now_iso

            existing_active.created_at = now_iso  # Synchronize to exact ignition moment!
            existing_active.created_epoch = aae_facade().time.time()

            existing_active.timestamp = now_iso

            existing_active.headline = alert.headline

            existing_active.summary = alert.summary

            existing_active.ltp = alert.ltp

            existing_active.trigger_level = alert.trigger_level

            existing_active.target_level = alert.target_level

            existing_active.stop_loss = alert.stop_loss

            if alert.strike:
                existing_active.strike = alert.strike

            if alert.option_type:
                existing_active.option_type = alert.option_type

            if alert.contract_symbol:
                existing_active.contract_symbol = alert.contract_symbol

            existing_active.option_premium = alert.option_premium or alert.ltp

            existing_active.underlying_spot = alert.underlying_spot

            existing_active.metrics = alert.metrics

            existing_active.actionable_plan = alert.actionable_plan

            existing_active.confidence = max(existing_active.confidence, alert.confidence)

            # Generate fresh signal_ref for the ignited trade when transitioning from EARLY_WARNING
            if alert.signal_ref and alert.signal_ref != prior_sig_ref:
                existing_active.signal_ref = alert.signal_ref
            else:
                try:
                    from bot.alert_templates import build_signal_ref

                    existing_active.signal_ref = build_signal_ref(
                        symbol=existing_active.symbol,
                        alert_id=existing_active.alert_id,
                        contract=getattr(existing_active, "contract_symbol", "") or "",
                        created_at=now_iso,
                    )
                    alert.signal_ref = existing_active.signal_ref
                except Exception as e_sig:
                    logger.debug(f"[AutoAlertEngine] Signal ref generation error: {e_sig}")

            existing_active.achieved_milestones = []

            existing_active.target_status = "PENDING"

            existing_active.trailing_stop = None

            if prior_tg_root:
                existing_active.telegram_root_message_id = prior_tg_root

                if prior_sig_ref:
                    try:
                        from bot.telegram_bot import record_signal_message_id

                        from engine.alert_preferences import classify_alert_segment

                        record_signal_message_id(
                            prior_sig_ref,
                            prior_tg_root,
                            chat_id=alert_preferences.get_telegram_chat_id(
                                classify_alert_segment(existing_active)
                            ),
                            alert_id=existing_active.alert_id,
                        )

                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )

            self._save()

            to_dispatch = existing_active

        else:
            # Existing alert is already active/ignited/tracking targets -> suppress duplicate insertion!

            return False
        if "build_signal_ref" in locals():
            state.build_signal_ref = locals()["build_signal_ref"]
        if "classify_alert_segment" in locals():
            state.classify_alert_segment = locals()["classify_alert_segment"]
        if "now_iso" in locals():
            state.now_iso = locals()["now_iso"]
        if "prior_sig_ref" in locals():
            state.prior_sig_ref = locals()["prior_sig_ref"]
        if "prior_tg_root" in locals():
            state.prior_tg_root = locals()["prior_tg_root"]
        if "record_signal_message_id" in locals():
            state.record_signal_message_id = locals()["record_signal_message_id"]
        if "to_dispatch" in locals():
            state.to_dispatch = locals()["to_dispatch"]
        return None
