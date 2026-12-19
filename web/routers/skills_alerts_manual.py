"""
web/routers/skills_alerts_manual.py
───────────────────────────────────
Manual price, technical, and conditional alert OpenClaw skill endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException

from web.routers.common import skill_err as _err
from web.schemas import (
    AlertAddRequest,
    AlertInvalidateRequest,
    AlertRemoveRequest,
    AutoAlertCleanupRequest,
    ManualAlertTestRequest,
)

router = APIRouter()


@router.post("/alerts/add")
def skill_alerts_add(req: AlertAddRequest):
    """Create a price, technical, or conditional alert."""
    try:
        from engine.alerts import alert_manager, validate_webhook_url

        sym = req.symbol.upper()
        exch = req.exchange.upper()
        webhook_url = validate_webhook_url(req.webhook_url) if req.webhook_url else None

        if req.conditions:
            alert = alert_manager.add_conditional_alert(
                symbol=sym,
                conditions=req.conditions,
                exchange=exch,
                webhook_url=webhook_url,
            )
        elif req.indicator:
            if req.condition is None or req.threshold is None:
                raise _err("Technical alerts require condition and threshold", 400)
            alert = alert_manager.add_technical_alert(
                symbol=sym,
                indicator=req.indicator,
                condition=req.condition,
                threshold=req.threshold,
                exchange=exch,
                webhook_url=webhook_url,
            )
        elif req.condition and req.threshold is not None:
            alert = alert_manager.add_price_alert(
                symbol=sym,
                condition=req.condition,
                threshold=req.threshold,
                exchange=exch,
                webhook_url=webhook_url,
            )
        else:
            raise _err(
                "Provide condition+threshold (price), indicator+condition+threshold "
                "(technical), or conditions list (conditional).",
                400,
            )

        if req.invalidation_threshold is not None:
            alert.invalidation_threshold = float(req.invalidation_threshold)
            alert_manager._save()

        alert_manager.start_polling(interval=60)

        public_alert = alert_manager.public_dict(alert)
        if alert.webhook_secret:
            public_alert["webhook_signing_secret"] = alert.webhook_secret
        return {"status": "ok", "data": public_alert}
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/list")
def skill_alerts_list():
    """List all active (not yet triggered) alerts."""
    try:
        from engine.alerts import alert_manager

        alerts = alert_manager.list_alerts()
        return {"status": "ok", "data": alerts}
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/remove")
async def skill_alerts_remove(req: AlertRemoveRequest):
    """Remove an alert by its ID."""
    try:
        from engine.alerts import alert_manager

        removed = await asyncio.to_thread(alert_manager.remove_alert, req.alert_id)
        if not removed:
            raise _err(f"Alert {req.alert_id} not found", 404)
        return {"status": "ok", "data": {"alert_id": req.alert_id, "removed": True}}
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/invalidate")
async def skill_alerts_invalidate(req: AlertInvalidateRequest):
    """Invalidate a manual alert by ID with rationale."""
    try:
        from engine.alerts import alert_manager

        alert = await asyncio.to_thread(
            alert_manager.invalidate_alert,
            req.alert_id,
            req.reason or "Manually invalidated by user",
        )
        if not alert:
            raise _err(f"Alert {req.alert_id} not found or already invalidated", 404)
        return {"status": "ok", "data": alert_manager.public_dict(alert)}
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/clear_test")
def skill_manual_alerts_clear_test():
    """Clear all test/simulated manual price alerts from alert manager."""
    try:
        from engine.alerts import alert_manager

        purged = alert_manager.clear_test_alerts()
        return {"status": "ok", "data": {"cleared": True, "purged": purged}}
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/cleanup")
def skill_alerts_cleanup(req: Optional[AutoAlertCleanupRequest] = None):
    """Prunes old triggered/invalidated manual price alerts older than max_age_days (default 3 days)."""
    try:
        from engine.alerts import alert_manager

        days = req.max_age_days if req else 3
        purged = alert_manager.cleanup_archived_alerts(max_age_days=days)
        return {
            "status": "ok",
            "data": {
                "purged_count": purged,
                "max_age_days": days,
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/test")
def skill_manual_alerts_test(req: Optional[ManualAlertTestRequest] = None):
    """Trigger a simulated test manual price alert clearly tagged as [TEST]."""
    try:
        from engine.alerts import alert_manager

        symbol = req.symbol if req else "INFY"
        condition = req.condition if req else "ABOVE"
        threshold = req.threshold if req else 1850.0
        is_invalidation = req.is_invalidation if req else False

        alert = alert_manager.create_test_alert(
            symbol=symbol,
            condition=condition,
            threshold=threshold,
            is_invalidation=is_invalidation,
        )
        return {"status": "ok", "data": alert_manager.public_dict(alert)}
    except Exception as e:
        raise _err(str(e))
