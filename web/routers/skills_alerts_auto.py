"""
web/routers/skills_alerts_auto.py
─────────────────────────────────
Auto-alert engine, preferences, scans, lifecycle & circuit-breaker OpenClaw skills.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional, Union

from fastapi import APIRouter, HTTPException, Response

from engine.shared_executors import get_io_executor
from web.routers.common import skill_err as _err
from web.schemas import (
    AlertInvalidateRequest,
    AlertPreferencesUpdateRequest,
    AutoAlertArchiveRequest,
    AutoAlertCleanupRequest,
    AutoAlertsListRequest,
    AutoAlertTargetTestRequest,
    AutoAlertTestRequest,
)

logger = logging.getLogger("chanakya.web.skills.alerts_auto")
router = APIRouter()


@router.post("/alerts/auto/list")
async def skill_auto_alerts_list(req: Optional[AutoAlertsListRequest] = None):
    """List auto-detected real-time alerts (Gamma Blasts, Squeeze Breakouts, Circuits, SMC)."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        limit = req.limit if req and req.limit else 300
        alert_type = req.alert_type if req else None
        stage = req.stage if req else None
        environment = req.environment if req else None
        is_invalidated = req.is_invalidated if req else None
        target_status = req.target_status if req else None
        view_mode = (req.view_mode or "ACTIVE") if req else "ACTIVE"
        is_archived = req.is_archived if req else None
        segment = req.segment if req else None
        horizon = req.horizon if req else None
        vehicle = getattr(req, "vehicle", None) if req else None

        alerts = auto_alert_engine.get_alerts(
            limit=limit,
            alert_type=alert_type,
            stage=stage,
            environment=environment,
            is_invalidated=is_invalidated,
            target_status=target_status,
            view_mode=view_mode,
            is_archived=is_archived,
            segment=segment,
            horizon=horizon,
            vehicle=vehicle,
        )
        counts = auto_alert_engine.get_counts()

        try:
            import orjson as _orjson
        except ImportError:
            _orjson = None  # type: ignore[assignment]

        def _encode_payload(alts, cnts):
            payload = {"status": "ok", "data": [a.to_dict() for a in alts], "counts": cnts}
            if _orjson is not None:
                return _orjson.dumps(payload, default=str)
            return json.dumps(payload, default=str).encode("utf-8")

        loop = asyncio.get_running_loop()
        raw_bytes = await loop.run_in_executor(get_io_executor(), _encode_payload, alerts, counts)
        return Response(content=raw_bytes, media_type="application/json")
    except Exception as e:
        raise _err(str(e))


@router.get("/alerts/preferences")
@router.get("/alerts/auto/preferences")
def skill_alert_preferences_get():
    """Get active alert routing and segment subscription matrix."""
    try:
        from engine.alert_preferences import alert_preferences

        return {"status": "ok", "data": alert_preferences.get_preferences()}
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/preferences")
@router.post("/alerts/auto/preferences")
def skill_alert_preferences_post(req: Optional[AlertPreferencesUpdateRequest] = None):
    """Update alert routing and segment subscription matrix. Emits SSE broadcast."""
    try:
        from engine.alert_preferences import alert_preferences

        data = req.model_dump(exclude_unset=True) if req else {}
        updated = alert_preferences.update_preferences(data)

        try:
            from web.sse import event_bus

            event_bus.publish_sync(
                "system",
                {
                    "type": "alert_preferences_updated",
                    "preferences": updated,
                },
            )
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        return {"status": "ok", "data": updated}
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/scan_now")
async def skill_auto_alerts_scan_now():
    """Trigger immediate diagnostic scan across all detectors and return fresh alerts."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        new_alerts = await asyncio.to_thread(auto_alert_engine.scan_all_now)
        all_alerts = await asyncio.to_thread(auto_alert_engine.get_alerts, 50)
        return {
            "status": "ok",
            "data": {
                "newly_detected": [a.to_dict() for a in new_alerts],
                "all_recent": [a.to_dict() for a in all_alerts],
                "count": len(all_alerts),
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/scan_swing")
async def skill_auto_alerts_scan_swing(req: Optional[dict[str, Any]] = None):
    """Trigger on-demand sweep for institutional Swing & Positional trades across NSE & BSE."""
    try:
        from config.discovery_policy import get_discovery_policy
        from engine.auto_alert_engine import auto_alert_engine

        d = req or {}
        policy = get_discovery_policy()
        universe = d.get("universe", "nifty_total_market")
        min_score = int(d.get("min_score", 60))
        limit = int(d.get("limit", 40))
        min_turnover_cr = float(d.get("min_turnover_cr", 0.5))
        bypass_cache = bool(d.get("bypass_cache", False))
        exchange = d.get("exchange", "NSE")

        is_fno_target = policy.fno_only or str(universe).lower() in (
            "fno",
            "fno_universe",
            "derivatives",
            "fno_stocks",
        )

        if is_fno_target:
            alerts = await asyncio.to_thread(
                auto_alert_engine.scan_fno_stock_swing_setups,
                min_score=min_score,
                top_n=limit,
                min_turnover_cr=min_turnover_cr,
                use_local_cache=not bypass_cache,
                bypass_inflection_cache=bypass_cache,
                exchange=exchange,
            )
            resp_universe = "fno"
        else:
            alerts = await asyncio.to_thread(
                auto_alert_engine.scan_swing_inflections,
                universe=universe,
                min_score=min_score,
                top_n=limit,
                min_turnover_cr=min_turnover_cr,
                use_local_cache=not bypass_cache,
                bypass_inflection_cache=bypass_cache,
                exchange=exchange,
            )
            resp_universe = universe

        return {
            "status": "ok",
            "universe": resp_universe,
            "count": len(alerts),
            "data": [a.to_dict() for a in alerts],
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/scan_fno_swing")
async def skill_auto_alerts_scan_fno_swing(req: Optional[dict[str, Any]] = None):
    """Trigger on-demand sweep for institutional F&O Stock Swing & Positional setups under FNO_STOCK desk authority."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        d = req or {}
        min_score = int(d.get("min_score", 65))
        limit = int(d.get("limit", 25))
        min_turnover_cr = float(d.get("min_turnover_cr", 1.0))
        bypass_cache = bool(d.get("bypass_cache", False))
        exchange = d.get("exchange", "NSE")

        alerts = await asyncio.to_thread(
            auto_alert_engine.scan_fno_stock_swing_setups,
            min_score=min_score,
            top_n=limit,
            min_turnover_cr=min_turnover_cr,
            use_local_cache=not bypass_cache,
            bypass_inflection_cache=bypass_cache,
            exchange=exchange,
        )
        return {
            "status": "ok",
            "universe": "fno",
            "count": len(alerts),
            "data": [a.to_dict() for a in alerts],
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/cleanup")
def skill_auto_alerts_cleanup(
    req: Optional[Union[AutoAlertCleanupRequest, dict[str, Any]]] = None,
):
    """Prune archived records older than max_age_days and reap expired contracts."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        if isinstance(req, AutoAlertCleanupRequest):
            max_age_days = req.max_age_days
        elif isinstance(req, dict):
            max_age_days = req.get("max_age_days") or 3
        else:
            max_age_days = 3
        reaped = auto_alert_engine.reap_expired_alerts()
        purged = auto_alert_engine.cleanup_archived_records(max_age_days=max_age_days)
        surviving = auto_alert_engine.get_alerts(limit=500)
        if reaped > 0 or purged > 0:
            try:
                from web.sse import event_bus

                event_bus.publish_sync(
                    "alert",
                    {
                        "type": "auto_alerts_sync",
                        "reason": "cleanup",
                        "reaped": reaped,
                        "purged": purged,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                )
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        return {
            "status": "ok",
            "data": {
                "purged_count": purged,
                "remaining_count": len(surviving),
                "reaped": reaped,
                "max_age_days": max_age_days,
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/cleanup_expired")
def skill_auto_alerts_cleanup_expired(req: Optional[dict] = None):
    """Reap and archive (or permanently purge) all expired derivative contracts."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        purge = bool(req and req.get("purge", True)) if req is not None else True
        if purge:
            purged = auto_alert_engine.purge_expired_alerts()
            reaped = purged
        else:
            reaped = auto_alert_engine.reap_expired_alerts()
        pruned = auto_alert_engine.cleanup_archived_records(max_age_days=3)
        if reaped > 0 or pruned > 0:
            try:
                from web.sse import event_bus

                event_bus.publish_sync(
                    "alert",
                    {
                        "type": "auto_alerts_sync",
                        "reason": "cleanup_expired",
                        "reaped": reaped,
                        "pruned": pruned,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                )
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        return {
            "status": "ok",
            "data": {
                "reaped": reaped,
                "purged": reaped if purge else 0,
                "pruned": pruned,
                "active_remaining": len(auto_alert_engine.get_alerts(view_mode="ACTIVE")),
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/purge_expired")
def skill_auto_alerts_purge_expired():
    """Permanently purge all expired derivative contracts from the store."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        purged = auto_alert_engine.purge_expired_alerts()
        if purged > 0:
            try:
                from web.sse import event_bus

                event_bus.publish_sync(
                    "alert",
                    {
                        "type": "auto_alerts_sync",
                        "reason": "purge_expired",
                        "purged": purged,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                )
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        return {
            "status": "ok",
            "data": {
                "purged": purged,
                "remaining_total": len(auto_alert_engine.get_alerts(view_mode="ALL")),
                "active_remaining": len(auto_alert_engine.get_alerts(view_mode="ACTIVE")),
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/clear")
async def skill_auto_alerts_clear():
    """Clear auto-detected alert history and reset anti-spam cooldowns."""
    try:
        from engine.auto_alert_engine import auto_alert_engine
        from web.sse import event_bus

        auto_alert_engine.clear_alerts()
        try:
            await event_bus.broadcast(
                {
                    "type": "auto_alerts_cleared",
                    "mode": "ALL",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        return {"status": "ok", "data": {"cleared": True}}
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/clear_test")
async def skill_auto_alerts_clear_test():
    """Clear all synthetic test/simulated alerts from engine buffer and broadcast purge."""
    try:
        from engine.alerts import alert_manager
        from engine.auto_alert_engine import auto_alert_engine
        from web.sse import event_bus

        purged_auto = auto_alert_engine.clear_test_alerts()
        purged_manual = alert_manager.clear_test_alerts()
        purged_count = purged_auto + purged_manual
        try:
            await event_bus.broadcast(
                {
                    "type": "auto_alerts_cleared",
                    "mode": "TEST_ONLY",
                    "purged_count": purged_count,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        return {
            "status": "ok",
            "data": {
                "cleared": True,
                "purged": purged_count,
                "purged_auto": purged_auto,
                "purged_manual": purged_manual,
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/test")
def skill_auto_alerts_test(req: Optional[AutoAlertTestRequest] = None):
    """Trigger a simulated test alert clearly tagged as [TEST]."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        alert_type = req.alert_type if req else "GAMMA_BLAST"
        stage = req.stage if req else "EARLY_WARNING"
        symbol = req.symbol if req else "RELIANCE"
        is_invalidation = req.is_invalidation if req else False

        alert = auto_alert_engine.create_test_alert(
            alert_type=alert_type,
            stage=stage,
            symbol=symbol,
            is_invalidation=is_invalidation,
        )
        return {"status": "ok", "data": alert.to_dict()}
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/test_target")
def skill_auto_alerts_test_target(req: Optional[AutoAlertTargetTestRequest] = None):
    """Trigger a simulated test target achieved or trailing stop alert clearly tagged as [TEST]."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        milestone = req.milestone if req else "T1"
        should_trail = req.should_trail if req else True
        symbol = req.symbol if req else "RELIANCE"

        alert = auto_alert_engine.create_test_target_alert(
            milestone=milestone,
            should_trail=should_trail,
            symbol=symbol,
        )
        return {"status": "ok", "data": alert.to_dict()}
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/check_invalidations")
def skill_auto_alerts_check_invalidations():
    """Check active alerts for structural or stop-loss invalidations and broadcast warnings."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        invalidated = auto_alert_engine.check_and_alert_invalidations()
        return {
            "status": "ok",
            "data": {
                "invalidated_count": len(invalidated),
                "invalidated": [a.to_dict() for a in invalidated],
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/check_targets")
def skill_auto_alerts_check_targets():
    """Check active alerts for target milestone progression and dynamic trailing stop updates."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        updated = auto_alert_engine.check_and_alert_targets_and_trailing()
        return {
            "status": "ok",
            "data": {
                "updated_count": len(updated),
                "updated": [a.to_dict() for a in updated],
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/invalidate")
def skill_auto_alerts_invalidate(req: AlertInvalidateRequest):
    """Manually invalidate an active alert by ID and broadcast the invalidation warning."""
    try:
        from engine.auto_alert_engine import auto_alert_engine

        alert = auto_alert_engine.invalidate_alert_by_id(req.alert_id, reason=req.reason)
        if not alert:
            raise _err(f"Alert {req.alert_id} not found or already invalidated", 404)
        return {"status": "ok", "data": alert.to_dict()}
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/archive")
async def skill_auto_alerts_archive(req: AutoAlertArchiveRequest):
    """Manually archive or unarchive an auto-alert by ID."""
    try:
        from engine.auto_alert_engine import auto_alert_engine
        from web.sse import event_bus

        alert = auto_alert_engine.archive_alert_by_id(
            req.alert_id, archive=req.archive, reason=req.reason
        )
        if not alert:
            raise _err(f"Alert {req.alert_id} not found", 404)

        try:
            await event_bus.broadcast(
                {
                    "type": "auto_alert_archived",
                    "alert_id": req.alert_id,
                    "is_archived": req.archive,
                    "reason": req.reason,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        return {"status": "ok", "data": alert.to_dict()}
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/archive_all_invalidated")
async def skill_auto_alerts_archive_all_invalidated():
    """Bulk archive all currently invalidated auto-alerts to historical storage."""
    try:
        from engine.auto_alert_engine import auto_alert_engine
        from web.sse import event_bus

        count = await asyncio.to_thread(auto_alert_engine.archive_all_invalidated)
        try:
            await event_bus.broadcast(
                {
                    "type": "auto_alerts_bulk_archived",
                    "archived_count": count,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        return {"status": "ok", "archived_count": count}
    except Exception as e:
        raise _err(str(e))


@router.get("/alerts/auto/post_mortems")
@router.post("/alerts/auto/post_mortems")
def skill_auto_alerts_post_mortems():
    """Returns retrospective forensic post-mortems and learning analytics on invalidated trade setups."""
    try:
        from engine.learning_engine import pattern_learning_engine

        analytics = pattern_learning_engine.get_learning_analytics()
        return {
            "status": "ok",
            "data": analytics,
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/lockouts/clear")
def skill_auto_alerts_clear_lockouts(req: Optional[dict[str, Any]] = None):
    """Clears invalidation lockouts and moves degraded detectors to audited PROBATION."""
    try:
        from engine.learning_engine import pattern_learning_engine

        sym = (req or {}).get("symbol")
        pattern_learning_engine.clear_symbol_lockout(symbol=sym)
        if (req or {}).get("reset_detectors") or (req or {}).get("requalify_detectors"):
            from engine.detector_circuit_breaker import detector_circuit_breaker

            reviewer = str((req or {}).get("reviewer") or "operator")
            reason = str((req or {}).get("reason") or "Audited skill lockout clear")
            detector_circuit_breaker.requalify_all(reviewer=reviewer, reason=reason)
        return {
            "status": "ok",
            "message": f"Lockouts cleared for {sym or 'all symbols (detectors entered audited PROBATION)'}",
            "active_lockouts": pattern_learning_engine.get_locked_out_symbols(),
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/auto/circuit-breakers/reset")
def skill_auto_alerts_reset_circuit_breakers(req: Optional[dict[str, Any]] = None):
    """Enters an audited requalification epoch in PROBATION while preserving history."""
    try:
        from engine.detector_circuit_breaker import detector_circuit_breaker

        atype = (req or {}).get("alert_type")
        reviewer = str((req or {}).get("reviewer") or "operator")
        reason = str((req or {}).get("reason") or "Audited operator requalification")
        if atype:
            detector_circuit_breaker.requalify_detector(atype, reviewer=reviewer, reason=reason)
            msg = f"Detector '{atype}' entered audited PROBATION epoch (history preserved)"
        else:
            detector_circuit_breaker.requalify_all(reviewer=reviewer, reason=reason)
            msg = "All detectors entered audited PROBATION epoch (history preserved)"

        return {
            "status": "ok",
            "message": msg,
            "detectors": detector_circuit_breaker.get_all_metrics(),
        }
    except Exception as e:
        raise _err(str(e))


@router.get("/alerts/auto/circuit-breakers/status")
def skill_auto_alerts_circuit_breakers_status():
    """Returns current status and metrics of all detector circuit breakers."""
    try:
        from engine.detector_circuit_breaker import detector_circuit_breaker

        return {
            "status": "ok",
            "detectors": detector_circuit_breaker.get_all_metrics(),
        }
    except Exception as e:
        raise _err(str(e))
