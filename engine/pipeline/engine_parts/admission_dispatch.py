"""
engine/pipeline/engine_parts/admission_dispatch.py — Async Tier-2 enrichment, Telegram Apex Gate & milestone integrity helpers.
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


class EngineAdmissionDispatchMixin:
    def _async_enrich_scrutiny(self, alert: AutoAlert) -> None:
        """Asynchronously runs Tier-2 AI Scrutiny bound to the originating episode and version."""
        if not isinstance(getattr(alert, "details", None), dict):
            alert.details = {}
        origin_ep = str(
            alert.details.get("_episode_id")
            or getattr(alert, "correlation_id", None)
            or f"{alert.alert_id}:{getattr(alert, 'created_at', '')}:{getattr(alert, 'trigger_level', 0.0)}"
        )
        alert.details["_episode_id"] = origin_ep
        origin_ver = alert.details.get("_decision_version")
        if origin_ver is None:
            origin_ver = int(getattr(alert, "update_count", 0) or 0)
            alert.details["_decision_version"] = origin_ver

        def _worker():

            try:
                from engine.alert_scrutiny import alert_scrutiny_auditor

                try:
                    scrutiny = alert_scrutiny_auditor.scrutinize_alert(
                        alert, timeout=6.0, bypass_cache=True
                    )
                except TypeError:
                    scrutiny = alert_scrutiny_auditor.scrutinize_alert(alert, timeout=6.0)

                if scrutiny and scrutiny.status != "REJECTED":
                    try:
                        from engine.detector_circuit_breaker import detector_circuit_breaker

                        cb_ok, cb_m, cb_reason = detector_circuit_breaker.evaluate_alert_allowed(
                            alert.alert_type
                        )
                    except Exception as e_cb_async:
                        logger.warning(
                            f"[AutoAlertEngine] Async scrutiny breaker failed closed for {alert.alert_id}: {e_cb_async}"
                        )
                        cb_ok, cb_m, cb_reason = False, 0.0, f"Breaker error: {e_cb_async}"

                    if not cb_ok:
                        self.disqualify_alert_by_id(
                            alert.alert_id,
                            reason=f"Detector breaker halted during async scrutiny: {cb_reason}",
                            expected_episode_id=origin_ep,
                            expected_decision_version=origin_ver,
                        )
                        return

                    raw_base_async = int(
                        (getattr(alert, "details", None) or {}).get(
                            "_raw_base_confidence", alert.confidence or 0
                        )
                    )
                    _aud_pre = str(getattr(scrutiny, "auditor_model", "") or "").upper()
                    best_async = (
                        raw_base_async
                        if "FALLBACK" in _aud_pre
                        else min(raw_base_async, int(scrutiny.score))
                    )
                    from engine.pipeline.record_stages import cap_apex_confluence_confidence

                    adj_score = cap_apex_confluence_confidence(
                        alert, best_async, cb_multiplier=cb_m, apply_cb=True
                    )
                    final_sse_confidence = adj_score
                    applied_to_target = False

                    with self._lock:
                        target = self._get_alert_by_id_unlocked(alert.alert_id)

                        if target:
                            _t_stage_u = str(getattr(target, "stage", "") or "").upper()
                            _t_ms = set(getattr(target, "achieved_milestones", None) or [])
                            if (
                                _t_stage_u in ("CANCELLED", "INVALIDATED", "EXPIRED")
                                or bool(getattr(target, "is_invalidated", False))
                                or "SETUP_DISQUALIFIED" in _t_ms
                            ):
                                logger.info(
                                    f"[AutoAlertEngine] Discarding stale async scrutiny for terminal/cancelled alert {alert.alert_id} (stage={_t_stage_u})"
                                )
                                return
                            t_details = getattr(target, "details", None) or {}
                            t_ep = t_details.get("_episode_id")
                            t_ver = t_details.get("_decision_version")
                            if (t_ep is not None and str(t_ep) != origin_ep) or (
                                t_ver is not None and t_ver != origin_ver
                            ):
                                logger.info(
                                    f"[AutoAlertEngine] Discarding stale async scrutiny for {alert.alert_id}: "
                                    f"origin=({origin_ep}, v={origin_ver}) vs active=({t_ep}, v={t_ver})"
                                )
                                return

                            if not isinstance(target.metrics, dict):
                                target.metrics = {}

                            target.metrics["scrutiny"] = scrutiny.to_dict()
                            raw_base_t = int(
                                t_details.get("_raw_base_confidence", target.confidence or 0)
                            )
                            _aud_u = str(getattr(scrutiny, "auditor_model", "") or "").upper()
                            # Never let QUANT_FALLBACK or uncalibrated LLM scores silently inflate confidence upward
                            if "FALLBACK" in _aud_u:
                                best_t = raw_base_t
                            else:
                                best_t = min(raw_base_t, int(scrutiny.score))
                            from engine.pipeline.record_stages import (
                                cap_apex_confluence_confidence,
                            )

                            # Single-application CB multiplier inside cap_apex_confluence_confidence (no double-discount)
                            target.confidence = cap_apex_confluence_confidence(
                                target, best_t, cb_multiplier=cb_m, apply_cb=True
                            )
                            final_sse_confidence = target.confidence
                            applied_to_target = True

                            self._save()

                    if not applied_to_target:
                        return

                    # Broadcast SSE update so React UI updates in place

                    try:
                        from web.sse import event_bus

                        event_bus.publish_sync(
                            "system",
                            {
                                "type": "alert_scrutiny_update",
                                "alert_id": alert.alert_id,
                                "symbol": alert.symbol,
                                "scrutiny": scrutiny.to_dict(),
                                "confidence": final_sse_confidence,
                                "episode_id": origin_ep,
                                "decision_version": origin_ver,
                                "timestamp": aae_facade()
                                .datetime.now(IST)
                                .strftime("%Y-%m-%d %H:%M:%S IST"),
                            },
                        )

                    except Exception as e_suppressed:
                        logger.debug(
                            f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}"
                        )

                elif scrutiny and scrutiny.status == "REJECTED":
                    veto_reason = (
                        getattr(scrutiny, "trap_risk_warning", None)
                        or getattr(scrutiny, "rejection_reason", None)
                        or "Tier-2 AI Scrutiny detected trap"
                    )

                    logger.warning(
                        f"[AutoAlertEngine] Tier-2 AI Scrutiny VETOED active alert {alert.alert_id} for {alert.symbol}: {veto_reason}"
                    )

                    self.disqualify_alert_by_id(
                        alert.alert_id,
                        reason=f"Tier-2 Scrutiny Veto: {veto_reason}",
                        expected_episode_id=origin_ep,
                        expected_decision_version=origin_ver,
                    )

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Async scrutiny error for {alert.alert_id}: {e}")

        from engine.shared_executors import submit_ai_bounded

        submit_ai_bounded(_worker, max_pending=16)

    def _eval_telegram_apex_gate(
        self, alert: AutoAlert, in_market: bool = True, now_ts: Optional[float] = None
    ) -> tuple[bool, str]:
        """Apex Telegram Channel Gatekeeper (delegates to engine.pipeline.telegram_gate)."""
        from engine.pipeline.telegram_gate import evaluate_telegram_apex_gate

        return evaluate_telegram_apex_gate(
            self,
            alert,
            in_market=in_market,
            now_ts=now_ts,
            datetime_cls=aae_facade().datetime,
        )

    def validate_milestone_integrity(
        self,
        alert: AutoAlert,
        cur_quote_ltp: Optional[float] = None,
        milestone: Optional[str] = None,
    ) -> tuple[bool, str]:
        """

        Institutional Invariant Gate: Pure Provenance & Mathematical Truthfulness (Rule 10 & Rule 23).

        Delegates milestone integrity verification to TradeLifecycleManager.

        """

        return self._lifecycle.validate_milestone_integrity(
            alert, cur_quote_ltp=cur_quote_ltp, milestone=milestone
        )

    def validate_milestone_integrity_for_target(
        self, alert: AutoAlert, target_type: str
    ) -> tuple[bool, str]:
        """Validates whether current LTP reaches the specified target level (T0_5, T1, T2, FINAL)."""

        return self._lifecycle.validate_milestone_integrity_for_target(alert, target_type)

    def _dispatch(self, alert: AutoAlert) -> None:
        """Broadcasts alert across all communication channels (delegates to alert_dispatcher)."""
        from engine.pipeline.alert_dispatcher import dispatch_alert

        dispatch_alert(self, alert, datetime_cls=aae_facade().datetime)
