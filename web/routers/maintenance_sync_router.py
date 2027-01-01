"""
web/routers/maintenance_sync_router.py
──────────────────────────────────────
System maintenance, data sync, daily levels, preflight, charges, CSRF, pilot/audit,
OpenClaw manifest, and compounder/multibagger endpoints extracted from web/api.py.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import logging
import os
import sys
from datetime import datetime
from web.response_contract import iso_ist_now
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from web.fast_json import FastJSONResponse as JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from engine.shared_executors import get_scan_executor
from web.openclaw import MANIFEST as _MANIFEST
from web.services.auth_oauth_service import _has_fyers

logger = logging.getLogger("chanakya.web.maintenance")

router = APIRouter()


class CalculateChargesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    price: float = Field(gt=0)
    quantity: int = Field(ge=1)
    segment: str = "EQUITY_DELIVERY"
    side: str = "BUY"
    brokerage_rate: Optional[float] = Field(default=None, ge=0)
    broker_flat_fee: float = Field(default=20.0, ge=0)

    @field_validator("segment", "side")
    @classmethod
    def normalize_choice(cls, value: str, info):
        if not isinstance(value, str):
            raise ValueError(f"{info.field_name} must be a string")
        normalized = value.strip().upper()
        allowed = {
            "segment": {"EQUITY_DELIVERY", "EQUITY_INTRADAY", "FUTURES", "OPTIONS"},
            "side": {"BUY", "SELL"},
        }[info.field_name]
        if normalized not in allowed:
            raise ValueError(f"Unsupported {info.field_name}: {value!r}")
        return normalized


@router.post("/api/system/reload", tags=["Observability", "Operations"])
async def reload_system_service():
    """Trigger a graceful reload/restart of the backend service."""
    from engine.code_provenance import get_code_provenance

    prov = await asyncio.to_thread(get_code_provenance, force_refresh=True)

    async def _graceful_exit():
        await asyncio.sleep(0.5)
        logger.warning(
            "[web.api] Graceful reload triggered via /api/system/reload. Exiting process..."
        )
        if sys.platform == "win32":
            os._exit(0)
        else:
            import signal

            os.kill(os.getpid(), signal.SIGTERM)

    asyncio.create_task(_graceful_exit())
    return JSONResponse(
        {
            "status": "RELOADING",
            "message": "Graceful server reload initiated. Process exiting to reload fresh bytecode from disk.",
            "provenance_before_reload": prov.to_dict(),
        }
    )


@router.post("/api/maintenance/circuit-breaker/reset", tags=["Maintenance", "Operations"])
async def reset_circuit_breaker_endpoint():
    """Manually reset the Fyers API circuit breaker to CLOSED state."""
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker

    cb = get_fyers_circuit_breaker()
    cb.reset()
    return JSONResponse(
        {
            "status": "SUCCESS",
            "message": "Circuit breaker manually reset to CLOSED",
            "diagnostics": cb.get_diagnostics(),
        }
    )


@router.post("/api/maintenance/circuit-breaker/probe", tags=["Maintenance", "Operations"])
async def probe_circuit_breaker_endpoint():
    """Transition Fyers circuit breaker to HALF_OPEN and dispatch an active probe."""
    from brokers.session import get_registered_brokers
    from market.fyers_circuit_breaker import CircuitState, get_fyers_circuit_breaker

    cb = get_fyers_circuit_breaker()
    cb.probe()

    msg = "Circuit breaker set to HALF_OPEN for probing"
    fyers_brk = get_registered_brokers().get("fyers")
    if fyers_brk and fyers_brk.is_authenticated():
        try:
            await asyncio.to_thread(fyers_brk.get_funds, bypass_cache=True)
            msg = "Live probe succeeded: funds verified and circuit breaker reset to CLOSED"
        except Exception as exc:
            msg = f"Live probe call failed: {exc}"
            logger.warning("[probe_circuit_breaker] Live probe failed: %s", exc)
    elif _has_fyers():
        try:
            api_mod = sys.modules.get("web.api")
            restore_fn = getattr(api_mod, "_auto_restore_brokers_sync", None) if api_mod else None
            if restore_fn is not None:
                await asyncio.to_thread(restore_fn)
            b2 = get_registered_brokers().get("fyers")
            if b2 and b2.is_authenticated():
                cb.record_auth_success()
                msg = "Fyers session auto-restored successfully and circuit breaker reset to CLOSED"
            else:
                msg = "Fyers unauthenticated: auto-restore attempted but session could not be established"
        except Exception as exc:
            msg = f"Auto-restore failed: {exc}"

    return JSONResponse(
        {
            "status": "SUCCESS" if cb.state == CircuitState.CLOSED else "HALF_OPEN",
            "message": msg,
            "diagnostics": cb.get_diagnostics(),
        }
    )


@router.post("/api/maintenance/incidents/clear", tags=["Maintenance", "Operations"])
async def clear_incidents_endpoint():
    """Clear in-memory and disk telemetry error logs."""
    from engine.observability import get_registry
    from engine.telemetry import clear_telemetry

    await asyncio.to_thread(clear_telemetry)
    get_registry().clear_metrics()
    return JSONResponse(
        {"status": "SUCCESS", "message": "Telemetry incidents cleared successfully"}
    )


@router.get("/api/diagnostics/errors", tags=["Observability"])
async def get_error_logs(limit: int = 50):
    """Retrieve recent structured error and exception incidents."""
    from engine.telemetry import get_error_incidents

    incidents = await asyncio.to_thread(get_error_incidents, limit=limit)
    return JSONResponse({"total": len(incidents), "incidents": incidents})


@router.get("/api/diagnostics/metrics", tags=["Observability", "Operations"])
async def get_recent_metrics(
    journey_id: Optional[str] = None,
    failed_only: bool = False,
    limit: int = 50,
):
    """Retrieve recent structured SLO metric measurements for diagnostic inspection."""
    from engine.observability import get_registry

    obs = get_registry()
    events = obs.get_metrics_snapshot()
    if journey_id:
        events = [e for e in events if e.journey_id == journey_id]
    if failed_only:
        events = [e for e in events if not e.success]
    sliced = events[-limit:]
    return JSONResponse([e.to_dict() for e in sliced])


@router.get("/api/diagnostics/errors/history", tags=["Observability", "Operations"])
async def get_historical_error_logs(
    limit: int = 100,
    priority: Optional[str] = None,
    component: Optional[str] = None,
    event_type: Optional[str] = None,
):
    """Retrieve historical incidents and errors persisted to disk across rotated events.jsonl files."""
    from engine.telemetry import query_historical_events

    incidents = await asyncio.to_thread(
        query_historical_events,
        limit=limit,
        priority=priority,
        component=component,
        event_type=event_type,
    )
    return JSONResponse(
        {
            "total": len(incidents),
            "incidents": incidents,
            "as_of": iso_ist_now(),
        }
    )


@router.post("/api/maintenance/purge", tags=["Maintenance"])
async def trigger_maintenance_purge(
    request: Request,
    raw_tick_retention_days: int = 7,
    disk_cache_retention_days: int = 7,
    export_retention_days: int = 14,
    vacuum_databases: bool = False,
):
    """Execute storage maintenance purge across ephemeral and diagnostic tiers."""
    body = {}
    try:
        body = await request.json()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    if isinstance(body, dict):
        if "raw_tick_retention_days" in body:
            raw_tick_retention_days = int(body["raw_tick_retention_days"])
        if "disk_cache_retention_days" in body:
            disk_cache_retention_days = int(body["disk_cache_retention_days"])
        if "export_retention_days" in body:
            export_retention_days = int(body["export_retention_days"])
        if "vacuum_databases" in body:
            vacuum_databases = bool(body["vacuum_databases"])

    from engine.maintenance import run_maintenance_purge

    report = await asyncio.to_thread(
        run_maintenance_purge,
        raw_tick_retention_days=raw_tick_retention_days,
        disk_cache_retention_days=disk_cache_retention_days,
        export_retention_days=export_retention_days,
        vacuum_databases=vacuum_databases,
    )
    return JSONResponse(report.to_dict())


@router.get("/api/maintenance/storage-breakdown", tags=["Maintenance"])
async def get_storage_allocation():
    """Retrieve real-time storage footprint across tiers along with SSD free space."""
    from engine.maintenance import get_storage_breakdown

    bd = await asyncio.to_thread(get_storage_breakdown)
    return JSONResponse(bd.to_dict())


@router.post("/api/maintenance/reconcile-subscriptions", tags=["Maintenance"])
async def reconcile_ws_subscriptions(request: Request):
    """Reconcile WS subscription purposes against active exposures."""
    body: dict = {}
    try:
        body = await request.json()
    except Exception:
        body = {}

    allow_local_only = (
        bool(body.get("allow_local_only", False)) if isinstance(body, dict) else False
    )
    from market.ws_subscription_manager import get_ws_subscription_manager

    result = await asyncio.to_thread(
        get_ws_subscription_manager().reconcile_and_prune_out_of_scope,
        allow_local_only=allow_local_only,
    )
    return JSONResponse(result)


@router.post("/api/maintenance/purge-poisoned-compounders", tags=["Maintenance"])
async def purge_poisoned_century_compounders_endpoint():
    """Audit and purge century_compounder_cache records with sentinel fair_value_anchor=100.0."""
    from engine.eod_store import purge_poisoned_century_compounders

    result = await asyncio.to_thread(purge_poisoned_century_compounders)
    return JSONResponse(result)


@router.get("/api/maintenance/sync-status", tags=["Maintenance"])
async def get_data_sync_status():
    """Retrieve operational state and last run timestamps of periodic data synchronization."""
    from config.runtime_profile import is_broker_ws_delegated_to_compute
    from engine.data_sync_scheduler import data_sync_scheduler

    if is_broker_ws_delegated_to_compute():
        try:
            from engine.compute_telemetry import read_fresh_compute_telemetry

            comp_tel = await asyncio.to_thread(read_fresh_compute_telemetry)
            comp_sync = comp_tel.get("sync_status") if isinstance(comp_tel, dict) else None
            if isinstance(comp_sync, dict):
                return JSONResponse({**comp_sync, "telemetry_source": "SPLIT_COMPUTE"})
        except Exception as exc_sync:
            logger.debug("[MaintenanceSync] Compute telemetry sync-status fallback: %s", exc_sync)

    local_sync = await asyncio.to_thread(data_sync_scheduler.get_sync_status)
    return JSONResponse({**local_sync, "telemetry_source": "LOCAL"})


@router.post("/api/maintenance/sync-premarket", tags=["Maintenance"])
async def trigger_premarket_sync(force: bool = False, session_date: Optional[str] = None):
    """Pre-Market Level Priming (CPR, Camarilla, Classic Pivots, ATR-14, Straddle Bounds)."""
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(
        data_sync_scheduler.sync_premarket_levels, force=force, session_date=session_date
    )
    return JSONResponse(result)


@router.get("/api/levels/benchmarks", tags=["Daily Levels"])
async def get_benchmark_daily_levels(session_date: Optional[str] = None):
    """Return pre-computed Daily Levels for all 5 core benchmark indices."""
    from engine.daily_levels import get_daily_levels_store

    store = get_daily_levels_store()
    indices = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]

    def _fetch_all():
        out = {}
        for idx in indices:
            dl = store.get_levels(idx, session_date=session_date, compute_if_missing=True)
            if dl:
                out[idx] = dl.to_dict()
        return out

    res = await asyncio.to_thread(_fetch_all)
    return JSONResponse(
        {"session_date": session_date or store._get_today_session_date(), "indices": res}
    )


@router.get("/api/levels/{symbol}", tags=["Daily Levels"])
async def get_symbol_daily_levels(symbol: str, session_date: Optional[str] = None):
    """Return pre-computed or on-demand institutional Daily Levels for a symbol."""
    from engine.daily_levels import get_daily_levels_store

    store = get_daily_levels_store()
    dl = await asyncio.to_thread(
        store.get_levels, symbol, session_date=session_date, compute_if_missing=True
    )
    if not dl:
        raise HTTPException(
            status_code=404,
            detail=f"Daily levels not found or could not be computed for {symbol}",
        )
    return JSONResponse(dl.to_dict())


@router.post("/api/maintenance/sync-eod", tags=["Maintenance"])
async def trigger_eod_sync(universe: str = "NIFTY500", force: bool = False):
    """On-demand or scheduled post-market EOD bar synchronization."""
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(
        data_sync_scheduler.sync_daily_eod, force=force, universe=universe
    )
    return JSONResponse(result)


@router.post("/api/maintenance/sync-fundamentals", tags=["Maintenance"])
async def trigger_fundamentals_sync(limit: int = 50, force: bool = False):
    """Weekly or on-demand balance sheet fundamentals and forensic audit sync."""
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(
        data_sync_scheduler.sync_weekly_fundamentals, limit=limit, force=force
    )
    return JSONResponse(result)


@router.post("/api/maintenance/sync-full", tags=["Maintenance"])
async def trigger_full_system_resync(universe: str = "NIFTY500"):
    """Deep system recalibration across multi-year bars, compounders, and SQLite VACUUM."""
    from engine.data_sync_scheduler import data_sync_scheduler

    result = await asyncio.to_thread(data_sync_scheduler.run_full_system_resync, universe=universe)
    return JSONResponse(result)


from web.schemas import (
    CorrelationIdsResponse,
    EodQualityResponse,
    PreflightResponse,
    ProviderHealthResponse,
    SyncRunsResponse,
)


@router.get("/api/provider-health", tags=["Observability"], response_model=ProviderHealthResponse)
@router.get(
    "/api/provider_health",
    tags=["Observability"],
    response_model=ProviderHealthResponse,
    deprecated=True,
    operation_id="get_provider_health_legacy",
)
async def get_provider_health():
    """P3-A Provider Health: Unified Control + Compute data source freshness & stale-rate monitoring."""
    from engine.compute_telemetry import merge_provider_health, read_fresh_compute_telemetry
    from engine.observability import get_registry

    local_health = get_registry().get_provider_health()
    comp_tel = await asyncio.to_thread(read_fresh_compute_telemetry)
    if isinstance(comp_tel, dict) and isinstance(comp_tel.get("provider_health"), dict):
        merged = merge_provider_health(local_health, comp_tel["provider_health"])
        if isinstance(merged, dict):
            merged.setdefault("telemetry_source", "SPLIT_CONTROL_PLUS_COMPUTE")
        return merged
    return local_health


@router.get("/api/correlation-ids", tags=["Observability"], response_model=CorrelationIdsResponse)
@router.get(
    "/api/correlation_ids",
    tags=["Observability"],
    response_model=CorrelationIdsResponse,
    deprecated=True,
    operation_id="get_correlation_ids_legacy",
)
async def get_correlation_ids(limit: int = 20):
    """P3-A Correlation IDs: Recent request correlation IDs for tracing."""
    from engine.observability import get_registry

    return {"correlation_ids": get_registry().recent_correlation_ids(limit=limit)}


@router.get("/.well-known/openclaw.json", tags=["OpenClaw"])
async def openclaw_manifest(request: Request):
    """OpenClaw skill discovery manifest — lists all available skills and their input schemas."""
    manifest = copy.deepcopy(_MANIFEST)
    manifest["base_url"] = str(request.base_url).rstrip("/")
    return manifest


@router.get("/api/preflight", tags=["System"], response_model=PreflightResponse)
async def get_preflight_diagnostics(force_db_check: bool = False):
    """Return system readiness, port status, and masked environment report."""
    from engine.preflight import run_preflight

    report = await asyncio.to_thread(
        run_preflight,
        verbose=False,
        force_db_check=force_db_check,
        stale_ok=not force_db_check,
    )
    return JSONResponse(report.to_dict())


@router.post("/api/charges/calculate", tags=["Trading Engine"])
async def api_calculate_charges(req: CalculateChargesRequest):
    """Calculate exact statutory Indian transaction costs for an order leg."""
    from engine.charges import calculate_transaction_charges

    breakdown = calculate_transaction_charges(
        price=req.price,
        quantity=req.quantity,
        segment=req.segment,  # type: ignore
        side=req.side,  # type: ignore
        brokerage_rate=req.brokerage_rate,
        broker_flat_fee=req.broker_flat_fee,
    )
    return JSONResponse(breakdown.to_dict())


@router.get("/api/csrf-token", tags=["Security"])
async def api_csrf_token(request: Request):
    """Issue a CSRF token for the current session (reads __Host-session_id first)."""
    session_id = request.cookies.get("__Host-session_id") or request.cookies.get("session_id") or ""
    deploy_mode = os.environ.get("DEPLOY_MODE", "").strip().lower()
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    if is_hosted and not session_id:
        raise HTTPException(status_code=401, detail="Authentication required for CSRF token")
    api_mod = sys.modules.get("web.api")
    get_secret = getattr(api_mod, "get_csrf_secret", None) if api_mod else None
    if get_secret is None:
        raise HTTPException(status_code=500, detail="CSRF secret provider unavailable")
    csrf_secret = get_secret()
    token = hmac.new(csrf_secret.encode(), session_id.encode(), hashlib.sha256).hexdigest()
    return JSONResponse({"csrf_token": token})


@router.get("/api/pilot/status")
async def api_pilot_status():
    """Return the active pilot guardrails for an honest, visible UI banner."""
    from brokers.session import get_data_broker_key, get_execution_broker_key
    from engine.pilot_safety import get_pilot_safety_profile

    return {
        "status": "ok",
        "profile": get_pilot_safety_profile().to_dict(),
        "data_provider": get_data_broker_key() or None,
        "execution_provider": get_execution_broker_key() or None,
    }


@router.get("/api/audit/logs")
async def api_audit_logs(limit: int = 50, event_type: Optional[str] = None):
    """Retrieve immutable security and financial audit trail."""
    from engine.security_audit import get_audit_logs

    logs = await asyncio.to_thread(
        get_audit_logs, limit=min(200, max(1, limit)), event_type=event_type
    )
    return JSONResponse({"status": "ok", "count": len(logs), "logs": logs})


@router.get("/api/audit/verify")
async def api_audit_verify():
    """Verify SHA-256 cryptographic chain integrity across audit records."""
    from engine.security_audit import verify_audit_integrity

    res = await asyncio.to_thread(verify_audit_integrity)
    return JSONResponse(res)


@router.get("/api/compounder/roster", tags=["Compounder & Multibagger"])
async def get_compounder_roster(horizon: str = "ALL"):
    """Return decoupled compounder rosters for SHORT_TERM, MID_TERM, and LONG_TERM."""
    from engine.compounder_scanner import compounder_scanner

    return JSONResponse(await asyncio.to_thread(compounder_scanner.get_roster, horizon))


@router.post("/api/compounder/scan", tags=["Compounder & Multibagger"])
async def trigger_compounder_scan(background: bool = True):
    """Trigger autonomous batch screening sweep across the 750-stock universe."""
    from engine.compounder_scanner import compounder_scanner

    if background:
        get_scan_executor().submit(compounder_scanner.scan_universe_batch)
        return JSONResponse(
            {
                "status": "SCAN_INITIATED",
                "message": "Batch scan started in background across 750 equities.",
            }
        )
    roster = await asyncio.to_thread(compounder_scanner.scan_universe_batch)
    return JSONResponse({"status": "SUCCESS", "data": roster.to_dict()})


@router.get("/api/compounder/lifecycle/{symbol}", tags=["Compounder & Multibagger"])
async def get_compounder_lifecycle(
    symbol: str,
    entry: float = 0.0,
    sl: float = 0.0,
    mode: str = "STAGE_2_COMPOUNDER",
    ltp: Optional[float] = None,
    is_0dte: bool = False,
):
    """Audit position health with multi-mode lifecycle rules."""
    from config.constants import IST_ZONE
    from engine.alert_identity import canonical_alert_symbol
    from engine.trade_lifecycle import audit_position_lifecycle

    from fastapi import HTTPException

    clean_sym = canonical_alert_symbol(symbol)
    if entry <= 0 or sl <= 0:
        raise HTTPException(
            status_code=422,
            detail="Both 'entry' and 'sl' must be strictly positive real trade levels.",
        )
    entry_p = float(entry)
    sl_p = float(sl)
    curr_hour = datetime.now(IST_ZONE).hour

    report = await asyncio.to_thread(
        audit_position_lifecycle,
        symbol=clean_sym,
        entry_price=entry_p,
        initial_stop_loss=sl_p,
        current_ltp=ltp,
        mode=mode,
        is_0dte=is_0dte,
        current_hour=curr_hour,
    )
    return JSONResponse(report.to_dict())


@router.get("/api/compounder/multibagger/{symbol}", tags=["Compounder & Multibagger"])
async def get_multibagger_analysis(symbol: str):
    """Run full institutional multibagger analysis and return tiered tickets."""
    from analysis.multibagger import scan_multibagger_opportunity
    from market.instruments import canonical_symbol

    clean_sym = canonical_symbol(symbol)
    report = await asyncio.to_thread(scan_multibagger_opportunity, clean_sym)
    return JSONResponse(report.to_dict())


@router.get("/api/system/data-health", tags=["Observability", "Maintenance"])
async def get_system_data_health_endpoint():
    """Read-only 9-point DataHealthContract manifest auditing silent drift across stores."""
    from engine.data_health_contract import evaluate_data_health_contract

    manifest = await asyncio.to_thread(evaluate_data_health_contract)
    return JSONResponse(manifest)


@router.get(
    "/api/eod/quality", tags=["Observability", "Maintenance"], response_model=EodQualityResponse
)
async def get_eod_quality_endpoint(since_date: str = "2026-01-01"):
    """Read-only EOD data quality scorecard (NIFTY500 freshness, jumps, provenance, quarantine)."""
    from engine.eod_quality import audit_eod_quality

    report = await asyncio.to_thread(audit_eod_quality, since_date=since_date)
    return JSONResponse(report)


from web.schemas import FoundationIntegrityResponse


@router.get(
    "/api/foundation/integrity",
    tags=["Observability", "Maintenance"],
    response_model=FoundationIntegrityResponse,
)
async def get_foundation_integrity_endpoint(force: bool = False, refresh: bool = False):
    """Read-only L1-L6 Foundation Integrity Sentinel (single-flight + SWR SSOT)."""
    from web.services.health_summary_service import get_cached_foundation_integrity

    report = await get_cached_foundation_integrity(
        refresh=(refresh or force), force_quick_check=force
    )
    return JSONResponse(report)


@router.post("/api/maintenance/reconcile-eod", tags=["Maintenance"])
async def trigger_eod_udiff_reconcile(trade_date: Optional[str] = None):
    """Explicitly reconcile eod_bars.db equity bars against official NSE udiff_cm Parquet."""
    from engine.eod_quality import reconcile_eod_with_udiff_cm

    dates = [trade_date] if trade_date else None
    result = await asyncio.to_thread(reconcile_eod_with_udiff_cm, trade_dates=dates)
    return JSONResponse(result)


@router.get(
    "/api/maintenance/sync-runs",
    tags=["Observability", "Maintenance"],
    response_model=SyncRunsResponse,
)
async def get_sync_runs_endpoint(limit: int = 50):
    """Durable data_sync_runs audit history persisted in platform.db."""
    from engine.eod_quality import get_recent_sync_runs

    runs = await asyncio.to_thread(get_recent_sync_runs, limit=limit)
    return JSONResponse({"count": len(runs), "runs": runs})
