"""
engine/pipeline/engine_parts/alerts_query.py — Alert buffer queries, counts, archival, expiration & manual controls.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    from engine.alert_model import AutoAlert

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAlertsQueryMixin:
    def get_alerts(
        self,
        limit: int = 300,
        alert_type: Optional[str] = None,
        stage: Optional[str] = None,
        environment: Optional[str] = None,
        is_invalidated: Optional[bool] = None,
        target_status: Optional[str] = None,
        view_mode: str = "ALL",  # "ACTIVE" | "ARCHIVED" | "ALL"
        is_archived: Optional[bool] = None,
        segment: Optional[str | list[str]] = None,
        horizon: Optional[str] = None,
        vehicle: Optional[str | list[str]] = None,
    ) -> list[AutoAlert]:
        """Returns buffered alerts with optional filtering and active/archived partitioning."""

        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.75)

        with self._lock:
            alerts_snapshot = list(self._alerts)

        seen_ids = set()

        res = []

        for a in alerts_snapshot:
            aid = a.alert_id or ""

            if aid and aid in seen_ids:
                continue

            if aid:
                seen_ids.add(aid)

            res.append(a)

        from engine.storage.alert_repository import alert_recency_epoch

        res.sort(
            key=lambda a: (
                alert_recency_epoch(a),
                float(getattr(a, "_recorded_epoch", 0.0) or 0.0),
            ),
            reverse=True,
        )

        if view_mode.upper() == "ACTIVE":
            res = [a for a in res if a.is_active]

        elif view_mode.upper() == "ARCHIVED":
            res = [a for a in res if not a.is_active]

        elif view_mode.upper() == "TODAY":
            from datetime import datetime

            from config.constants import IST

            today_str = datetime.now(IST).strftime("%Y-%m-%d")

            res = [a for a in res if (a.created_at or "").startswith(today_str)]

        if segment:
            from config.taxonomy import (
                CANONICAL_SEGMENTS,
                classify_alert_segment,
                normalize_segment_list,
            )

            allowed_segs = set(normalize_segment_list(segment))
            raw_tokens = (
                [segment.upper()] if isinstance(segment, str) else [str(s).upper() for s in segment]
            )
            if "ALL" not in raw_tokens:

                def _canonical_seg(al: Any) -> str:
                    raw = str(getattr(al, "segment", None) or "").upper()
                    return raw if raw in CANONICAL_SEGMENTS else classify_alert_segment(al)

                res = [a for a in res if _canonical_seg(a) in allowed_segs]

        if vehicle:
            from config.taxonomy import classify_execution_vehicle, normalize_vehicle_list

            allowed_vehs = set(normalize_vehicle_list(vehicle))
            raw_vtokens = (
                [vehicle.upper()] if isinstance(vehicle, str) else [str(v).upper() for v in vehicle]
            )
            if "ALL" not in raw_vtokens:
                res = [a for a in res if classify_execution_vehicle(a) in allowed_vehs]

        if horizon:
            h_upper = horizon.upper()

            if h_upper in ("INTRADAY", "INTRADAY_ALL", "ALL_INTRADAY"):
                res = [
                    a
                    for a in res
                    if (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                    in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY")
                ]

            elif h_upper in ("SWING", "SWING_ALL", "ALL_SWINGS"):
                res = [
                    a
                    for a in res
                    if (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                    in ("SWING", "SWING_SHORT", "SWING_MID")
                ]

            elif h_upper in ("LONG_TERM", "POSITIONAL"):
                res = [
                    a
                    for a in res
                    if (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                    in ("LONG_TERM", "POSITIONAL", "MULTIBAGGER")
                ]

            elif h_upper in ("MULTI_SESSION", "NON_INTRADAY"):
                res = [
                    a
                    for a in res
                    if (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                    in (
                        "SWING",
                        "SWING_SHORT",
                        "SWING_MID",
                        "LONG_TERM",
                        "POSITIONAL",
                        "MULTIBAGGER",
                    )
                ]

            elif h_upper == "SWING_SHORT":
                res = [
                    a
                    for a in res
                    if (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                    in ("SWING_SHORT", "SWING")
                ]

            else:
                res = [
                    a
                    for a in res
                    if (getattr(a, "time_horizon", "INTRADAY") or "INTRADAY").upper() == h_upper
                ]

        if is_archived is not None:
            res = [a for a in res if a.is_archived == is_archived]

        if alert_type:
            res = [a for a in res if a.alert_type.upper() == alert_type.upper()]

        if stage:
            res = [a for a in res if a.stage.upper() == stage.upper()]

        if environment:
            res = [a for a in res if a.environment.upper() == environment.upper()]

        if is_invalidated is not None:
            res = [a for a in res if a.is_invalidated == is_invalidated]

        if target_status:
            res = [a for a in res if a.target_status.upper() == target_status.upper()]

        return res[:limit]

    def get_alert_by_id(self, alert_id: str) -> Optional[AutoAlert]:
        """Returns a single alert by ID from O(1) index, or None if not found."""

        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.75)

        with self._lock:
            return self._get_alert_by_id_unlocked(alert_id)

    def get_audit_trail(
        self,
        alert_id: Optional[str] = None,
        symbol: Optional[str] = None,
        event_type: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Returns chronological audit trail events across one or all alerts."""

        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.75)

        with self._lock:
            alerts = list(self._alerts)

        if alert_id:
            alerts = [a for a in alerts if a.alert_id == alert_id]

        if symbol:
            clean_sym = symbol.replace("NSE:", "").replace("BSE:", "").strip().upper()

            alerts = [a for a in alerts if clean_sym in (a.symbol or "").upper()]

        events = []

        for a in alerts:
            for evt in getattr(a, "audit_trail", []) or []:
                if event_type and evt.get("event_type", "").upper() != event_type.upper():
                    continue

                evt_copy = dict(evt)

                evt_copy["alert_id"] = a.alert_id

                evt_copy["symbol"] = a.symbol

                events.append(evt_copy)

        events.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

        return events[:limit]

    def get_counts(self) -> dict[str, int]:
        """Returns accurate thread-safe counts of active, archived, today, and total buffered alerts."""

        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.75)

        with self._lock:
            alerts_copy = list(self._alerts)

        from datetime import datetime

        from config.constants import IST

        today_str = datetime.now(IST).strftime("%Y-%m-%d")

        seen_ids = set()

        active = 0

        archived = 0

        today = 0

        today_closed = 0

        for a in alerts_copy:
            aid = a.alert_id or ""

            if aid and aid in seen_ids:
                continue

            if aid:
                seen_ids.add(aid)

            is_tod = (a.created_at or "").startswith(today_str)

            if is_tod:
                today += 1

                if not a.is_active:
                    today_closed += 1

            if a.is_active:
                active += 1

            else:
                archived += 1

        return {
            "active": active,
            "archived": archived,
            "today": today,
            "today_closed": today_closed,
            "total": active + archived,
        }

    def archive_alert_by_id(
        self,
        alert_id: str,
        archive: bool = True,
        reason: Optional[str] = None,
    ) -> Optional[AutoAlert]:
        """Manually archives or unarchives an alert by ID."""

        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.0)

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        target_alert: Optional[AutoAlert] = None

        with self._lock:
            for alert in self._alerts:
                if alert.alert_id == alert_id:
                    alert.is_archived = archive

                    if archive:
                        alert.archived_at = now_iso

                        alert.archive_reason = reason or "Manually archived by user"

                    else:
                        alert.archived_at = None

                        alert.archive_reason = None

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
                "alert_archive",
                {"alert_id": alert_id, "archive": archive, "reason": reason},
            )

        return target_alert

    def archive_all_invalidated(self, reason: Optional[str] = None) -> int:
        """Bulk archives all currently invalidated auto-alerts."""

        now_iso = aae_facade().datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        archived_count = 0

        with self._lock:
            for alert in self._alerts:
                if (alert.is_invalidated or alert.stage == "INVALIDATED") and not alert.is_archived:
                    alert.is_archived = True

                    alert.archived_at = now_iso

                    alert.archive_reason = reason or "Bulk archived invalidated setups"

                    archived_count += 1

            if archived_count > 0:
                self._save()

        logger.info(f"[AutoAlertEngine] Bulk archived {archived_count} invalidated setups.")

        return archived_count

    def _prune_expired_archived_unlocked(self, max_age_days: int = 3) -> int:
        """

        Internal prune logic without acquiring lock (caller must hold self._lock).

        CRITICAL SAFETY RULE: Active valid trades (a.is_active == True) are NEVER purged.

        Delegates retention pruning policy to AlertRepository.

        """

        surviving, purged = self._repository.prune_expired_archived(
            self._alerts, max_age_days=max_age_days
        )

        if purged > 0:
            self._alerts = surviving
            self._rebuild_alert_indexes_unlocked()

            self._save()

            logger.info(
                f"[AutoAlertEngine] Cleaned up {purged} stale records older than {max_age_days}d. "
                f"Surviving: {len(surviving)}"
            )

        return purged

    def _reap_expired_alerts_unlocked(self, purge: bool = False) -> int:
        """

        Internal reap logic without acquiring lock (caller must hold self._lock).

        Delegates expiry evaluation to AlertRepository.

        """

        surviving, count = self._repository.reap_expired_alerts(self._alerts, purge=purge)

        if count > 0:
            self._alerts = surviving
            self._rebuild_alert_indexes_unlocked()

            self._save()

            action_desc = "Permanently purged" if purge else "Reaped"

            logger.info(f"[AutoAlertEngine] {action_desc} {count} expired alerts.")

        return count

    def reap_expired_alerts(self, purge: bool = False) -> int:
        """

        Public thread-safe method to reap and archive (or purge) expired derivative alerts.

        Returns count of reaped/purged alerts.

        """

        with self._lock:
            return self._reap_expired_alerts_unlocked(purge=purge)

    def purge_expired_alerts(self) -> int:
        """

        Public thread-safe method to permanently purge all expired alerts from memory and disk.

        Returns count of purged alerts.

        """

        with self._lock:
            return self._reap_expired_alerts_unlocked(purge=True)

    def cleanup_corrupted_test_alerts(self) -> int:
        """

        Removes or archives synthetic test alerts that were incorrectly marked invalidated

        by live market sweeps (e.g. test-target-0893fa).

        """

        with self._lock:
            surviving, purged = self._repository.cleanup_corrupted_test_alerts(self._alerts)

            if purged > 0:
                self._alerts = surviving
                self._rebuild_alert_indexes_unlocked()

                self._save()

                logger.info(f"[AutoAlertEngine] Purged {purged} corrupted synthetic test alerts.")

            return purged

    def clear_test_alerts(self) -> int:
        """

        Purges all synthetic test, simulated, or mock alerts from buffer and persistent storage.

        Guarantees zero contamination of live trading screens.

        """

        with self._lock:
            surviving, purged = self._repository.clear_test_alerts(self._alerts)

            if purged > 0 or len(surviving) != len(self._alerts):
                self._alerts = surviving
                self._rebuild_alert_indexes_unlocked()

                self._save()

                logger.info(
                    f"[AutoAlertEngine] Purged {purged} test/simulated alerts from engine memory and storage."
                )

            return purged

    def cleanup_archived_records(self, max_age_days: Optional[int] = None) -> int:
        """

        Public thread-safe method to prune archived records older than max_age_days.

        Defaults to 30 days in production or 3 days in test environment.

        Active valid trades are never deleted.

        Returns the number of purged records.

        """

        if max_age_days is None:
            is_test_env = (
                "PYTEST_CURRENT_TEST" in os.environ
                or "pytest" in sys.modules
                or os.environ.get("CHANAKYA_TESTING") == "1"
            )

            max_age_days = int(
                os.environ.get("ALERT_HISTORY_RETENTION_DAYS", "3" if is_test_env else "30")
            )

        with self._lock:
            return self._prune_expired_archived_unlocked(max_age_days=max_age_days)

    def apply_manual_rescrutiny(self, alert_id: str, scrutiny: Any) -> Optional[dict[str, Any]]:
        """Public thread-safe helper to apply manual rescrutiny verdict & probation scaling."""
        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.0)
        with self._lock:
            target = self._get_alert_by_id_unlocked(alert_id)
            if not target:
                return None
            if not isinstance(target.metrics, dict):
                target.metrics = {}
            target.metrics["scrutiny"] = scrutiny.to_dict()

            eff_score = float(scrutiny.score)
            try:
                from engine.detector_circuit_breaker import detector_circuit_breaker

                _, cb_mult, _ = detector_circuit_breaker.evaluate_alert_allowed(
                    getattr(target, "alert_type", "")
                )
                eff_score = eff_score * float(cb_mult)
            except Exception as e_cb:
                logger.debug(f"[AutoAlertEngine] Probation check skipped on rescrutinize: {e_cb}")

            if getattr(scrutiny, "status", "") == "REJECTED":
                target.confidence = int(round(min(float(target.confidence), eff_score)))
            else:
                target.confidence = int(
                    round(
                        min(
                            max(float(target.confidence), float(scrutiny.score)),
                            eff_score
                            if eff_score < float(scrutiny.score)
                            else max(float(target.confidence), eff_score),
                        )
                    )
                )
            self._save()
            from engine.compute_telemetry import enqueue_compute_command_if_delegated

            enqueue_compute_command_if_delegated(
                "alert_rescrutiny",
                {
                    "alert_id": alert_id,
                    "scrutiny": target.metrics.get("scrutiny"),
                    "confidence": target.confidence,
                },
            )
            return target.to_dict()

    def record_manual_telegram_dispatch(
        self, alert_id: str, *, chat_id: Optional[str] = None
    ) -> bool:
        """Public thread-safe helper to record manual UI Telegram dispatch state and audit entry."""
        if hasattr(self, "sync_from_wal_if_stale"):
            self.sync_from_wal_if_stale(min_interval_sec=0.0)
        with self._lock:
            target = self._get_alert_by_id_unlocked(alert_id)
            if not target:
                return False
            target.telegram_dispatched = True
            target.telegram_suppression_reason = None
            if not isinstance(getattr(target, "dispatched_channels", None), list):
                target.dispatched_channels = []
            if "telegram" not in target.dispatched_channels:
                target.dispatched_channels.append("telegram")
            if hasattr(target, "record_audit"):
                target.record_audit(
                    "TELEGRAM_SENT",
                    f"Manually dispatched to Telegram channel via UI (confidence: {target.confidence}%)",
                    actor="MANUAL_UI",
                    details={
                        "confidence": target.confidence,
                        "stage": target.stage,
                        "chat_id": chat_id or "DEFAULT_CHAT",
                    },
                )
            self._save()
            from engine.compute_telemetry import enqueue_compute_command_if_delegated

            enqueue_compute_command_if_delegated(
                "alert_telegram_sent",
                {"alert_id": alert_id, "chat_id": chat_id},
            )
            return True

    def apply_rescrutiny_result(
        self,
        alert_id: str,
        *,
        scrutiny: Optional[dict[str, Any]] = None,
        confidence: Optional[int] = None,
    ) -> bool:
        """Public thread-safe helper to apply a remote re-scrutiny update without exposing _lock."""
        with self._lock:
            target = self._get_alert_by_id_unlocked(alert_id)
            if target is None:
                return False
            if not isinstance(target.metrics, dict):
                target.metrics = {}
            if isinstance(scrutiny, dict):
                target.metrics["scrutiny"] = dict(scrutiny)
            if confidence is not None:
                target.confidence = int(confidence)
            return True

    def clear_alerts(self) -> None:
        """Clears all buffered alerts, cooldown signatures, and dispatch milestone latches."""

        with self._lock:
            self._alerts.clear()
            self._rebuild_alert_indexes_unlocked()

            self._cooldowns.clear()

            self._dispatched_milestones.clear()

            self._dispatch_cooldowns.clear()

            self._directional_quarantine.clear()

            self._directional_failure_history.clear()

            self._stopped_strike_quarantine.clear()

            self._winner_cooldowns.clear()

            self._sector_daily_dispatched.clear()

            self._sector_daily_telegram.clear()

            self._daily_index_telegram.clear()

            self._index_half_telegram.clear()

            self._sector_hourly_telegram.clear()

            for k in self._hourly_telegram_dispatches:
                self._hourly_telegram_dispatches[k].clear()

            self._hourly_index_directional.clear()

            self._hourly_fno_stock_directional.clear()

            try:
                if hasattr(self._repository, "clear"):
                    self._repository.clear()

                else:
                    from engine.sqlite_store import alert_sqlite_store

                    alert_sqlite_store.clear()

            except Exception as e_clear_sql:
                logger.debug(f"[AutoAlertEngine] clear SQLite error: {e_clear_sql}")

            self._save()
