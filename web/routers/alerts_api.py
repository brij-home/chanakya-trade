"""
web/routers/alerts_api.py
─────────────────────────
Dedicated router for Auto-Alerts, Manual Alerts, Audit Trail, and Telegram dispatch.
All synchronous engine and file operations are offloaded via asyncio.to_thread.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Response

from config.constants import IST
from web.response_contract import iso_ist_now
from web.schemas import (
    AlertInvalidateRequest,
    AlertPreferencesResponse,
    AlertPreferencesUpdateRequest,
    AlertRescrutinizeRequest,
    AutoAlertArchiveRequest,
    AutoAlertCleanupRequest,
    AutoAlertsListResponse,
    CircuitBreakerResetRequest,
    CircuitBreakersStatusResponse,
    DataDictEnvelopeResponse,
    DataListEnvelopeResponse,
    EodSessionScorecardResponse,
    HierarchicalMarketContextResponse,
    TelegramDestinationsResponse,
)

logger = logging.getLogger("chanakya.web.routers.alerts")
router = APIRouter(tags=["Alerts"])

_alerts_router_serializer_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="AlertsRouterSerializer"
)


@router.get("/api/alerts/auto", response_model=AutoAlertsListResponse)
async def get_auto_alerts(
    limit: int = 300,
    alert_type: Optional[str] = None,
    stage: Optional[str] = None,
    environment: Optional[str] = None,
    is_invalidated: Optional[bool] = None,
    target_status: Optional[str] = None,
    view_mode: str = "ACTIVE",  # "ACTIVE" | "ARCHIVED" | "ALL"
    is_archived: Optional[bool] = None,
    horizon: Optional[str] = None,
    segment: Optional[str] = None,
    vehicle: Optional[str] = None,
):
    """
    Get real-time auto-detected alerts with active/archived partitioning and horizon differentiation.
    Offloaded to thread pool to prevent event loop blocking.
    """
    from engine.auto_alert_engine import auto_alert_engine

    # Offload snapshot filtering cleanly so large history queries never block the asyncio loop
    alerts = await asyncio.to_thread(
        auto_alert_engine.get_alerts,
        limit=limit,
        alert_type=alert_type,
        stage=stage,
        environment=environment,
        is_invalidated=is_invalidated,
        target_status=target_status,
        view_mode=view_mode,
        is_archived=is_archived,
        horizon=horizon,
        segment=segment,
        vehicle=vehicle,
    )

    def _encode_payload(alts):
        from engine.alert_view_models.desktop_vm import build_alert_view_model

        out = []
        for a in alts:
            d = a.to_dict()
            try:
                d["vm"] = build_alert_view_model(d)
            except Exception as exc_vm:
                logger.debug(f"[AlertsAPI] VM attach skipped for {d.get('alert_id')}: {exc_vm}")
            out.append(d)
        return json.dumps({"status": "ok", "data": out}, default=str).encode("utf-8")

    loop = asyncio.get_running_loop()
    raw_bytes = await loop.run_in_executor(_alerts_router_serializer_pool, _encode_payload, alerts)
    return Response(content=raw_bytes, media_type="application/json")


@router.post("/api/alerts/auto/archive", response_model=DataDictEnvelopeResponse)
async def archive_auto_alert(payload: AutoAlertArchiveRequest):
    """Archive or restore an alert by ID."""
    from engine.auto_alert_engine import auto_alert_engine

    alert_id = payload.alert_id
    archive = payload.archive
    reason = payload.reason
    if not alert_id:
        raise HTTPException(status_code=400, detail="Missing alert_id")

    alert = await asyncio.to_thread(
        auto_alert_engine.archive_alert_by_id, alert_id, archive=archive, reason=reason
    )
    if not alert:
        raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")

    try:
        from web.sse import event_bus

        event_bus.publish_sync(
            "alert",
            {
                "type": "auto_alert_archived",
                "alert_id": alert_id,
                "is_archived": archive,
                "reason": reason,
                "timestamp": iso_ist_now(),
            },
        )
    except Exception as e_suppressed:
        logger.debug(f"[web.routers.alerts_api] Non-fatal exception suppressed: {e_suppressed}")
    return {"status": "ok", "data": alert.to_dict()}


@router.post("/api/alerts/auto/cleanup", response_model=DataDictEnvelopeResponse)
async def cleanup_auto_alerts(payload: Optional[AutoAlertCleanupRequest] = None):
    """Cleanup archived alerts older than max_age_days (default 3 days)."""
    from engine.auto_alert_engine import auto_alert_engine

    days = int(payload.max_age_days) if payload else 3
    if days < 0 or days > 3650:
        raise HTTPException(status_code=400, detail="max_age_days must be between 0 and 3650")
    purged = await asyncio.to_thread(auto_alert_engine.cleanup_archived_records, max_age_days=days)
    surviving = await asyncio.to_thread(auto_alert_engine.get_alerts, limit=500)
    return {
        "status": "ok",
        "data": {
            "purged_count": purged,
            "remaining_count": len(surviving),
            "max_age_days": days,
        },
    }


@router.post("/api/alerts/auto/invalidate", response_model=DataDictEnvelopeResponse)
async def invalidate_auto_alert_endpoint(payload: AlertInvalidateRequest):
    """Explicitly invalidate an auto alert with a specific rationale."""
    from engine.auto_alert_engine import auto_alert_engine

    alert_id = payload.alert_id
    reason = payload.reason or "Manually invalidated by user"
    if not alert_id:
        raise HTTPException(status_code=400, detail="Missing alert_id")

    alert = await asyncio.to_thread(
        auto_alert_engine.invalidate_alert_by_id, alert_id, reason=reason
    )
    if not alert:
        raise HTTPException(
            status_code=404, detail=f"Alert {alert_id} not found or already invalidated"
        )
    return {"status": "ok", "data": alert.to_dict()}


@router.post("/api/alerts/manual/invalidate", response_model=DataDictEnvelopeResponse)
async def invalidate_manual_alert_endpoint(payload: AlertInvalidateRequest):
    """Explicitly invalidate a manual alert with a specific rationale."""
    from engine.alerts import alert_manager

    alert_id = payload.alert_id
    reason = payload.reason or "Manually invalidated by user"
    if not alert_id:
        raise HTTPException(status_code=400, detail="Missing alert_id")

    alert = await asyncio.to_thread(alert_manager.invalidate_alert, alert_id, reason=reason)
    if not alert:
        raise HTTPException(
            status_code=404, detail=f"Manual alert {alert_id} not found or already invalidated"
        )
    return {"status": "ok", "data": alert_manager.public_dict(alert)}


@router.post("/api/alerts/auto/rescrutinize", response_model=DataDictEnvelopeResponse)
async def rescrutinize_auto_alert(payload: AlertRescrutinizeRequest):
    """Re-scrutinize an active alert on demand with AI Chief Risk Officer Devil's Advocate."""
    from engine.auto_alert_engine import auto_alert_engine
    from engine.alert_scrutiny import alert_scrutiny_auditor

    alert_id = payload.alert_id
    if not alert_id:
        raise HTTPException(status_code=400, detail="Missing alert_id")

    alerts = await asyncio.to_thread(auto_alert_engine.get_alerts, limit=200, view_mode="ALL")
    target = next((a for a in alerts if a.alert_id == alert_id), None)
    if not target:
        raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")

    scrutiny = await asyncio.to_thread(alert_scrutiny_auditor.scrutinize_alert, target, timeout=3.5)

    saved_dict = await asyncio.to_thread(
        auto_alert_engine.apply_manual_rescrutiny, alert_id, scrutiny
    )
    if saved_dict is None:
        raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")
    return {"status": "ok", "data": saved_dict, "scrutiny": scrutiny.to_dict()}


@router.post("/api/alerts/auto/scan-multibaggers")
async def trigger_multibagger_scan_api(top_n: int = 10, min_conviction: int = 65):
    """
    Triggers an institutional compounder & multibagger breakout scan across 40+ growth leaders.
    Evaluates Minervini 8-point Trend Template, Stan Weinstein Stage 2 markup, and float absorption.
    """
    from engine.auto_alert_engine import auto_alert_engine

    fresh = await asyncio.to_thread(
        auto_alert_engine.scan_multibagger_compounders,
        top_n=top_n,
        min_conviction=min_conviction,
    )
    return {
        "status": "ok",
        "count": len(fresh),
        "data": [a.to_dict() for a in fresh],
    }


@router.get("/api/alerts/auto/audit-trail", response_model=DataListEnvelopeResponse)
async def get_alerts_audit_trail_api(
    alert_id: Optional[str] = None,
    symbol: Optional[str] = None,
    event_type: Optional[str] = None,
    limit: int = 50,
):
    """
    Query chronological audit trail events across one or all active/archived alerts.
    Enables rapid operational troubleshooting and end-to-end delivery traceability.
    """
    from engine.auto_alert_engine import auto_alert_engine

    events = await asyncio.to_thread(
        auto_alert_engine.get_audit_trail,
        alert_id=alert_id,
        symbol=symbol,
        event_type=event_type,
        limit=min(limit, 200),
    )
    return {"status": "ok", "count": len(events), "data": events}


@router.get("/api/alerts/auto/{alert_id}/audit", response_model=DataDictEnvelopeResponse)
async def get_alert_audit_detail_api(alert_id: str):
    """
    Get complete audit lifecycle trail and delivery diagnostics for a specific alert.
    """
    from engine.auto_alert_engine import auto_alert_engine

    alert = await asyncio.to_thread(auto_alert_engine.get_alert_by_id, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")

    return {
        "status": "ok",
        "data": {
            "alert_id": alert.alert_id,
            "trace_id": alert.trace_id,
            "symbol": alert.symbol,
            "exchange": alert.exchange,
            "stage": alert.stage,
            "created_at": alert.created_at,
            "current_status": {
                "ltp": alert.ltp,
                "is_active": alert.is_active,
                "is_invalidated": alert.is_invalidated,
                "is_archived": alert.is_archived,
                "telegram_dispatched": alert.telegram_dispatched,
                "telegram_suppression_reason": alert.telegram_suppression_reason,
                "achieved_milestones": alert.achieved_milestones or [],
            },
            "audit_trail": getattr(alert, "audit_trail", []) or [],
        },
    }


@router.get("/api/alerts/auto/{alert_id}/hierarchical", response_model=DataDictEnvelopeResponse)
async def get_alert_hierarchical_breakdown_api(alert_id: str):
    """
    Get full 3-Tier Hierarchical breakdown (Level 1: 3Cs Context -> Level 2: 5Ws Setup -> Level 3: Execution How)
    for a specific alert. Provides complete mathematical and institutional provenance for the terminal UI.
    """
    from engine.auto_alert_engine import auto_alert_engine
    from engine.pipeline.hierarchical_engine import hierarchical_pipeline

    alert = await asyncio.to_thread(auto_alert_engine.get_alert_by_id, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")

    metrics = getattr(alert, "metrics", {}) or {}
    h_data = metrics.get("hierarchical_pipeline")
    if not h_data:
        verdict = await asyncio.to_thread(hierarchical_pipeline.evaluate, alert)
        h_data = verdict.to_dict()

    return {
        "status": "ok",
        "data": {
            "alert_id": alert.alert_id,
            "symbol": alert.symbol,
            "headline": alert.headline,
            "summary": alert.summary,
            "stage": alert.stage,
            "confidence": alert.confidence,
            "hierarchical_breakdown": h_data,
        },
    }


@router.get(
    "/api/pipeline/hierarchical-market-context", response_model=HierarchicalMarketContextResponse
)
async def get_hierarchical_market_context_api(symbol: str = "NIFTY", exchange: str = "NSE"):
    """
    Get real-time Level 1 Market Context (Modernized 3Cs) snapshot:
    - C1 Customers: Participant OI bias, Order Book Imbalance (OBI-50), TOD-RVOL
    - C2 Competitors: Global Macro posture, GIFT Nifty gap, Sector RRG quadrant
    - C3 Company: Volatility regime, India VIX edgeless chop, CPR geometry & ADR runway
    """
    from engine.pipeline.hierarchical_engine import hierarchical_pipeline

    ctx = await asyncio.to_thread(
        hierarchical_pipeline.evaluate_market_context_3cs,
        symbol=symbol,
        exchange=exchange,
    )
    return {
        "status": "ok",
        "symbol": symbol,
        "exchange": exchange,
        "market_context_3cs": ctx.to_dict(),
    }


@router.get("/api/alerts/auto/telegram-destinations", response_model=TelegramDestinationsResponse)
async def get_telegram_destinations_api():
    """
    Get available Telegram destinations (default private chat ID, channel ID if configured).
    """
    from bot.telegram_bot import get_telegram_destinations

    dests = await asyncio.to_thread(get_telegram_destinations)
    return {"status": "ok", "data": dests}


@router.get("/api/alerts/preferences", response_model=AlertPreferencesResponse)
async def get_alert_preferences_api():
    """
    Get active alert routing and segment subscription matrix.
    """
    from engine.alert_preferences import alert_preferences

    prefs = await asyncio.to_thread(alert_preferences.get_preferences)
    return {"status": "ok", "data": prefs}


@router.post("/api/alerts/preferences", response_model=AlertPreferencesResponse)
async def update_alert_preferences_api(payload: AlertPreferencesUpdateRequest):
    """
    Update alert routing and segment subscription matrix. Emits SSE broadcast.
    """
    from engine.alert_preferences import alert_preferences

    updated = await asyncio.to_thread(
        alert_preferences.update_preferences, payload.model_dump(exclude_none=True)
    )

    # Emit SSE broadcast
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
        logger.debug(f"[web.routers.alerts_api] Non-fatal exception suppressed: {e_suppressed}")

    return {"status": "ok", "data": updated}


@router.post("/api/alerts/auto/send-telegram")
async def send_alert_to_telegram(payload: dict):
    """
    Dispatch a specific alert to the configured Telegram chat, group, or channel.
    Runs the canonical render_auto_alert() template and sends via send_push().
    """
    from engine.auto_alert_engine import auto_alert_engine
    from bot.alert_templates import render_auto_alert
    from market.calendar import is_market_open

    alert_id = payload.get("alert_id")
    chat_id = payload.get("chat_id")
    if chat_id is not None and isinstance(chat_id, str):
        chat_id = chat_id.strip() or None
    if not alert_id:
        raise HTTPException(status_code=400, detail="Missing alert_id")

    alerts = await asyncio.to_thread(auto_alert_engine.get_alerts, limit=500, view_mode="ALL")
    target = next((a for a in alerts if a.alert_id == alert_id), None)
    if not target:
        raise HTTPException(status_code=404, detail=f"Alert {alert_id} not found")

    now = datetime.now(IST)
    in_market = is_market_open("NSE", ref_dt=now)

    try:
        rendered_msg = render_auto_alert(target, in_market=in_market)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to render alert message: {e}")

    is_milestone = bool(
        getattr(target, "is_milestone", False)
        or getattr(target, "is_invalidated", False)
        or getattr(target, "stage", "")
        in (
            "TARGET_ACHIEVED",
            "COMPLETED",
            "T0_5_ACHIEVED",
            "T1_ACHIEVED",
            "T2_ACHIEVED",
            "RUNNER_EXIT",
            "PROFIT_SECURED",
            "BREAKEVEN_EXIT",
            "TRAILING_UPDATE",
            "INVALIDATED",
        )
    )
    reply_to = getattr(target, "telegram_root_message_id", None) if is_milestone else None

    try:
        from bot.telegram_bot import dispatch_audited_system_push

        await asyncio.to_thread(
            dispatch_audited_system_push,
            rendered_msg,
            channel_source="web.routers.alerts_api",
            parse_mode="HTML",
            bypass_dedup=True,
            chat_id=chat_id,
            reply_to_message_id=reply_to,
            signal_id=getattr(target, "signal_ref", None),
            alert_id=getattr(target, "alert_id", None),
            is_update=is_milestone,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Telegram send failed: {e}")

    # Mark alert as dispatched to Telegram and record audit trail under engine lock
    try:
        await asyncio.to_thread(
            auto_alert_engine.record_manual_telegram_dispatch,
            alert_id,
            chat_id=chat_id,
        )
    except Exception as e_audit:
        logger.debug(f"[API] Failed to record manual Telegram dispatch state: {e_audit}")

    preview = rendered_msg[:800] if len(rendered_msg) > 800 else rendered_msg
    return {
        "status": "ok",
        "alert_id": alert_id,
        "chat_id": chat_id or "DEFAULT_CHAT",
        "message_preview": preview,
        "in_market": in_market,
        "sent_at": now.strftime("%Y-%m-%d %H:%M:%S IST"),
    }


@router.post("/api/alerts/scan/swing")
async def scan_swing_trades(
    universe: str = "nifty_total_market",
    min_score: int = 60,
    limit: int = 40,
    min_turnover_cr: float = 0.5,
    bypass_cache: bool = False,
    exchange: str = "NSE",
):
    """
    On-demand sweep for institutional Swing & Positional trades across NSE and BSE universe.
    Evaluates Minervini VCP, John Carter TTM Squeeze, Stan Weinstein Stage 1-to-2 markup,
    Wyckoff SMC springs, and JdK RRG sector leaders with forensic accounting verification.
    Records new setups directly into AutoAlertEngine and broadcasts via SSE to Alert Manager UI.
    """
    from engine.auto_alert_engine import auto_alert_engine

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

    try:
        from web.sse import event_bus

        for a in alerts:
            event_bus.publish_sync(
                "alert",
                {
                    "type": "auto_alert_new",
                    "alert": a.to_dict(),
                    "timestamp": iso_ist_now(),
                },
            )
    except Exception as e_suppressed:
        logger.debug(f"[web.routers.alerts_api] Non-fatal exception suppressed: {e_suppressed}")

    return {
        "status": "ok",
        "universe": universe,
        "count": len(alerts),
        "data": [a.to_dict() for a in alerts],
    }


@router.post("/api/alerts/auto/scan-fno-swing")
async def scan_fno_stock_swings(
    min_score: int = 65,
    limit: int = 25,
    min_turnover_cr: float = 1.0,
    bypass_cache: bool = False,
    exchange: str = "NSE",
):
    """
    On-demand sweep for institutional F&O Stock Swing & Positional setups under FNO_STOCK desk authority.
    Scans liquid NSE F&O underlying equities and resolves actionable monthly options (product='NRML') and futures.
    Permitted under strict SESSION_FOCUS_MODE='FNO_ONLY'.
    """
    from engine.auto_alert_engine import auto_alert_engine

    alerts = await asyncio.to_thread(
        auto_alert_engine.scan_fno_stock_swing_setups,
        min_score=min_score,
        top_n=limit,
        min_turnover_cr=min_turnover_cr,
        use_local_cache=not bypass_cache,
        bypass_inflection_cache=bypass_cache,
        exchange=exchange,
    )

    try:
        from web.sse import event_bus

        for a in alerts:
            event_bus.publish_sync(
                "alert",
                {
                    "type": "auto_alert_new",
                    "alert": a.to_dict(),
                    "timestamp": iso_ist_now(),
                },
            )
    except Exception as e_suppressed:
        logger.debug(f"[web.routers.alerts_api] Non-fatal exception suppressed: {e_suppressed}")

    return {
        "status": "ok",
        "universe": "fno",
        "count": len(alerts),
        "data": [a.to_dict() for a in alerts],
    }


@router.post("/api/alerts/auto/eod-review")
async def trigger_eod_session_review(force: bool = True, broadcast: bool = True):
    """
    On-demand trigger for End-Of-Day (EOD) quantitative session review and performance attribution.
    Computes win rate, profit factor, best setup, and recalibrates factor weights.
    """
    from engine.alert_postmortem_runner import run_eod_alert_postmortems

    report = await asyncio.to_thread(
        run_eod_alert_postmortems,
        force=force,
        broadcast=broadcast,
    )
    return report


@router.get("/api/alerts/auto/eod-scorecard", response_model=EodSessionScorecardResponse)
async def get_eod_session_scorecard():
    """
    Retrieve current session quantitative scorecard (wins, losses, win rate, profit factor, net R).
    """
    from engine.auto_alert_engine import auto_alert_engine
    from engine.alert_postmortem_runner import generate_session_scorecard

    alerts = await asyncio.to_thread(auto_alert_engine.get_alerts, limit=500)
    now_ist = datetime.now(IST)
    today_date = now_ist.strftime("%Y-%m-%d")

    today_alerts = [
        a for a in alerts if (getattr(a, "created_at", "") or "").startswith(today_date)
    ]
    scorecard = await asyncio.to_thread(
        generate_session_scorecard, today_alerts, session_date=today_date
    )
    return scorecard


@router.get(
    "/api/alerts/auto/circuit-breakers/status", response_model=CircuitBreakersStatusResponse
)
async def get_circuit_breakers_status():
    """Retrieve current status, metrics, and health of all detector circuit breakers."""
    from engine.detector_circuit_breaker import detector_circuit_breaker

    metrics = await asyncio.to_thread(detector_circuit_breaker.get_all_metrics)
    return {
        "status": "ok",
        "detectors": metrics,
    }


@router.post("/api/alerts/auto/circuit-breakers/reset")
async def reset_circuit_breakers(payload: Optional[CircuitBreakerResetRequest] = None):
    """
    Requalify a degraded detector into audited PROBATION while preserving full outcome history.
    """
    from engine.detector_circuit_breaker import detector_circuit_breaker

    atype = payload.alert_type if payload else None
    reviewer = str((payload.reviewer if payload else None) or "operator")
    reason = str((payload.reason if payload else None) or "Audited API requalification")
    if atype:
        await asyncio.to_thread(
            detector_circuit_breaker.requalify_detector,
            atype,
            reviewer=reviewer,
            reason=reason,
        )
        msg = f"Detector '{atype}' entered audited PROBATION epoch (history preserved)"
    else:
        await asyncio.to_thread(
            detector_circuit_breaker.requalify_all,
            reviewer=reviewer,
            reason=reason,
        )
        msg = "All detectors entered audited PROBATION epoch (history preserved)"

    try:
        from engine.security_audit import record_audit_event

        record_audit_event(
            event_type="DETECTOR_CIRCUIT_RESET",
            actor=reviewer,
            details={"alert_type": atype or "ALL", "reason": reason},
        )
    except Exception as e_aud:
        logger.debug(f"[web.routers.alerts_api] Audit record skipped on reset: {e_aud}")

    metrics = await asyncio.to_thread(detector_circuit_breaker.get_all_metrics)
    return {
        "status": "ok",
        "message": msg,
        "detectors": metrics,
    }
