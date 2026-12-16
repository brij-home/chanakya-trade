"""
web/routers/system_health_router.py
───────────────────────────────────
Health probes, telemetry, Fyers diagnostics, mode control, and OpsDeck endpoints.
Extracted from web/api.py to maintain <800L modular separation.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from web.services.auth_oauth_service import _has_mstock
from web.services.health_hub_service import (
    _GRADUATION_TTL_CACHE,
    _TELEMETRY_RED_TTL_CACHE,
    build_health_hub_response,
    collect_telemetry_red_sync,
    gather_diagnostics_sync,
)

logger = logging.getLogger("chanakya.web.system_health")

router = APIRouter()


@router.get("/health", tags=["System"])
async def health():
    """Health check for the Electron desktop app sidecar."""
    from engine.observability import get_registry

    return get_registry().get_liveness()


@router.get("/health/live", tags=["System"])
async def health_liveness():
    """P3-A Liveness probe: Is the process alive?"""
    from engine.observability import get_registry

    result = get_registry().get_liveness()
    return JSONResponse(result, status_code=200)


@router.get("/health/ready", tags=["System"])
async def health_readiness():
    """P3-A Readiness probe: Checks provider health."""
    from engine.observability import get_registry

    result = get_registry().get_readiness()
    status_code = 200 if result.get("status") == "ready" else 503
    return JSONResponse(result, status_code=status_code)


def _collect_telemetry_health_sync() -> dict[str, Any]:
    from brokers.session import get_data_broker_key, get_execution_broker_key
    from engine.memory_guard import get_memory_status
    from engine.modes import get_trading_mode
    from market.quotes import _QUOTE_CACHE, _quote_cache_lock

    mem_status = get_memory_status().to_dict()
    with _quote_cache_lock:
        cache_size = len(_QUOTE_CACHE)

    crypto_connected = False
    try:
        from market.crypto_stream import crypto_stream

        crypto_connected = bool(crypto_stream.is_connected)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    mstock_ws_connected = False
    if _has_mstock():
        try:
            from market.mstock_websocket import get_mstock_websocket

            ws = get_mstock_websocket()
            mstock_ws_connected = bool(ws and ws.is_connected)
        except Exception as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    fyers_ws_connected = False
    try:
        from market.websocket import ws_manager

        fyers_ws_connected = bool(ws_manager.connected)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    mode_info = get_trading_mode()
    llm_cache = {}
    try:
        from agent.token_efficiency import get_cache_telemetry_summary

        llm_cache = get_cache_telemetry_summary()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] LLM cache telemetry skipped: {e_suppressed}")

    return {
        "status": "HEALTHY",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "memory": mem_status,
        "quotes": {
            "cache_entries": cache_size,
            "cache_ttl_seconds": 3.0,
        },
        "streams": {
            "binance_crypto_connected": crypto_connected,
            "mstock_ws_connected": mstock_ws_connected,
            "fyers_ws_connected": fyers_ws_connected,
        },
        "brokers": {
            "data": get_data_broker_key(),
            "execution": get_execution_broker_key(),
        },
        "trading_mode": {
            "mode": mode_info.mode.name,
            "is_live_allowed": mode_info.is_execute,
            "description": mode_info.description,
        },
        "llm_cache": llm_cache,
    }


@router.get("/api/telemetry/health", tags=["System"])
async def telemetry_health():
    """Comprehensive institutional telemetry snapshot offloaded to thread pool."""
    return JSONResponse(await asyncio.to_thread(_collect_telemetry_health_sync))


@router.get("/api/diagnostics/fyers-budget", tags=["System"])
async def api_fyers_budget():
    """Real-time Fyers API budget governor, rate gate telemetry, and circuit breaker status."""

    def _collect():
        from config.runtime_profile import get_process_role
        from market.fyers_circuit_breaker import get_fyers_circuit_breaker
        from market.fyers_rate_gate import get_fyers_rate_gate
        from market.vwap_session_cache import get_vwap_session_cache
        from market.ws_subscription_manager import get_ws_subscription_manager

        rate_diag = get_fyers_rate_gate().get_diagnostics()
        cb_diag = get_fyers_circuit_breaker().get_diagnostics()
        ws_mgr = get_ws_subscription_manager()
        all_subs = ws_mgr.get_all_desired_subscriptions()
        cached_vwap_count = get_vwap_session_cache().get_cached_count()
        ws_diag = ws_mgr.get_diagnostics()
        compute_worker_meta = None
        if get_process_role() == "control":
            try:
                from engine.compute_telemetry import (
                    merge_circuit_breaker_diagnostics,
                    merge_rate_gate_diagnostics,
                    read_fresh_compute_telemetry,
                )

                comp = read_fresh_compute_telemetry()
                if comp:
                    rate_diag = merge_rate_gate_diagnostics(rate_diag, comp.get("rate_gate"))
                    cb_diag = merge_circuit_breaker_diagnostics(
                        cb_diag, comp.get("circuit_breaker")
                    )
                    cached_vwap_count = max(
                        int(cached_vwap_count or 0), int(comp.get("vwap_cached_count") or 0)
                    )
                    compute_worker_meta = {
                        "active": True,
                        "pid": comp.get("pid"),
                        "age_sec": comp.get("age_sec"),
                    }
            except Exception as e_ct:
                logger.debug(f"[FyersBudget] Compute telemetry merge skipped: {e_ct}")

        out = {
            "status": "HEALTHY" if not cb_diag["is_tripped"] else "DEGRADED",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "rate_gate": rate_diag,
            "circuit_breaker": cb_diag,
            "websocket_subscriptions": {
                "total_count": len(all_subs),
                "max_limit": ws_mgr._max_subscriptions,
                "core_count": ws_diag.get("core_count", 0),
                "dynamic_count": ws_diag.get("dynamic_count", 0),
                "utilization_pct": ws_diag.get("utilization_pct", 0.0),
                "anchored_spots": ws_diag.get("anchored_spots", {}),
                "symbols": all_subs,
            },
            "vwap_session_cache": {
                "cached_symbols_count": cached_vwap_count,
            },
        }
        if compute_worker_meta is not None:
            out["compute_worker"] = compute_worker_meta
        return out

    return JSONResponse(await asyncio.to_thread(_collect))


@router.post("/api/diagnostics/fyers-recalibrate", tags=["System"])
async def api_fyers_recalibrate(plan: str = "PRIME", reset_exhaustion: bool = True):
    """Recalibrate Fyers rate gate and circuit breaker to PRIME or STANDARD."""

    def _do():
        from market.fyers_circuit_breaker import get_fyers_circuit_breaker
        from market.fyers_rate_gate import get_fyers_rate_gate

        gate = get_fyers_rate_gate()
        gate.recalibrate(plan=plan)
        if reset_exhaustion:
            gate.reset_daily_quota(requests=0)
            get_fyers_circuit_breaker().reset()
        try:
            from market.ws_subscription_manager import get_ws_subscription_manager

            get_ws_subscription_manager().recalibrate_capacity()
        except Exception as exc_wsm:
            logger.debug(f"[FyersRecalibrate] WS capacity sync skipped: {exc_wsm}")

        return {
            "status": "SUCCESS",
            "plan": gate.plan,
            "max_per_sec": gate._max_per_sec,
            "max_per_min": gate._max_per_min,
            "max_per_day": gate._max_per_day,
            "quotes_chunk_size": gate.quotes_chunk_size,
            "data_socket_symbols": gate.data_socket_symbols,
            "tbt_socket_symbols": gate.tbt_socket_symbols,
            "circuit_breaker_state": get_fyers_circuit_breaker().state.value,
        }

    return JSONResponse(await asyncio.to_thread(_do))


@router.post("/api/market/subscriptions/cleanse", tags=["Market"])
async def api_market_subscriptions_cleanse():
    """Sanitize WebSocket subscription registry and RAM tick cache."""

    def _do():
        from market.websocket import ws_manager
        from market.ws_subscription_manager import get_ws_subscription_manager

        sub_mgr = get_ws_subscription_manager()
        purged_contracts = sub_mgr.cleanse_expired_derivatives(ws_client=ws_manager)
        purged_stale_ticks = ws_manager.cleanse_stale_ticks()
        diag = sub_mgr.get_diagnostics()
        return {
            "status": "SUCCESS",
            "purged_contracts_count": len(purged_contracts),
            "purged_contracts": purged_contracts,
            "purged_stale_ticks_count": purged_stale_ticks,
            "current_total_subscribed": diag["total_subscribed"],
            "utilization_pct": diag["utilization_pct"],
        }

    return JSONResponse(await asyncio.to_thread(_do))


@router.post("/api/market/subscriptions/revolve", tags=["Market"])
async def api_market_subscriptions_revolve(drift_pct: float = 1.0):
    """Revolve active Index Options grid around current spot levels."""

    def _do():
        from market.websocket import ws_manager
        from market.ws_subscription_manager import get_ws_subscription_manager

        sub_mgr = get_ws_subscription_manager()
        result = sub_mgr.revolve_active_derivatives(
            ws_client=ws_manager, drift_pct_threshold=drift_pct
        )
        return {"status": "SUCCESS", **result}

    return JSONResponse(await asyncio.to_thread(_do))


@router.get("/api/market/dynamics", tags=["Market"])
async def api_market_dynamics(symbol: Optional[str] = None):
    """Unified Market Dynamics & Context-Adaptive Calibration Telemetry API."""

    def _do():
        from engine.market_dynamics_governor import get_market_dynamics_governor

        gov = get_market_dynamics_governor()
        diag = gov.get_diagnostics()
        target_sym = symbol or "NIFTY"
        calib = gov.get_calibration(target_sym)
        return {
            **diag,
            "target_symbol": target_sym,
            "calibration": calib.to_dict(),
        }

    return JSONResponse(await asyncio.to_thread(_do))


@router.get("/api/mode", tags=["System"])
async def api_mode():
    """Server-authoritative operating mode (OBSERVE->DEMO, SIMULATE->PAPER, EXECUTE->LIVE)."""
    from config.discovery_policy import get_discovery_policy
    from engine.modes import get_trading_mode

    mode_info = get_trading_mode()
    _UI_MODE_MAP = {
        "OBSERVE": "DEMO",
        "SIMULATE": "PAPER",
        "EXECUTE": "LIVE",
    }
    try:
        ui_mode = _UI_MODE_MAP[mode_info.mode.value]
    except KeyError as exc:
        raise RuntimeError(
            f"Unsupported backend trading mode '{mode_info.mode.value}'. Refusing to mislabel it as PAPER."
        ) from exc
    return JSONResponse(
        {
            "mode": ui_mode,
            "backend_mode": mode_info.mode.value,
            "allowed_modes": list(_UI_MODE_MAP.values()),
            "description": mode_info.description,
            "discovery_policy": get_discovery_policy().to_dict(),
        }
    )


@router.post("/api/mode", tags=["System"])
async def set_mode(payload: dict[str, Any]):
    """Set server-authoritative trading mode dynamically."""
    from config.discovery_policy import get_discovery_policy
    from engine.modes import get_trading_mode
    from web.sse import event_bus

    raw_mode = str(payload.get("mode") or "").strip().upper()
    _PARSE_MAP = {
        "DEMO": "OBSERVE",
        "OBSERVE": "OBSERVE",
        "PAPER": "SIMULATE",
        "SIMULATE": "SIMULATE",
        "LIVE": "EXECUTE",
        "EXECUTE": "EXECUTE",
    }
    if raw_mode not in _PARSE_MAP:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode '{raw_mode}'. Allowed: DEMO, PAPER, LIVE",
        )

    target_backend_mode = _PARSE_MAP[raw_mode]
    old_mode_info = get_trading_mode()
    if target_backend_mode == "EXECUTE":
        from engine.modes import assert_live_execution_allowed

        try:
            assert_live_execution_allowed()
        except PermissionError as e_live:
            raise HTTPException(
                status_code=403,
                detail=f"Switching to LIVE mode blocked: {e_live}",
            )

    os.environ["TRADING_MODE"] = target_backend_mode
    mode_info = get_trading_mode()
    _UI_MODE_MAP = {
        "OBSERVE": "DEMO",
        "SIMULATE": "PAPER",
        "EXECUTE": "LIVE",
    }
    ui_mode = _UI_MODE_MAP[mode_info.mode.value]

    try:
        from engine.security_audit import record_audit_event

        await asyncio.to_thread(
            record_audit_event,
            event_type="MODE_CHANGED",
            mode=target_backend_mode,
            details={
                "from": old_mode_info.mode.value,
                "to": target_backend_mode,
                "ui_mode": ui_mode,
            },
        )
    except Exception as e_audit:
        logger.debug(f"[web.api] Mode audit record non-fatal error: {e_audit}")

    try:
        await event_bus.broadcast(
            {
                "type": "mode_changed",
                "mode": ui_mode,
                "backend_mode": mode_info.mode.value,
            }
        )
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    return JSONResponse(
        {
            "status": "SUCCESS",
            "mode": ui_mode,
            "backend_mode": mode_info.mode.value,
            "description": mode_info.description,
            "discovery_policy": get_discovery_policy().to_dict(),
        }
    )


@router.post("/api/discovery-policy", tags=["System"])
async def api_set_discovery_policy(payload: dict[str, Any]):
    """Set discovery policy profile (INDEX_GG4_DESK, INDEX_SCREENER_DESK, FNO_ONLY, FNO_PRIORITY, BALANCED)."""
    from config.discovery_policy import set_discovery_policy

    profile = str(payload.get("profile") or payload.get("focus_mode") or "").strip().upper()
    try:
        policy = set_discovery_policy(profile)
        return JSONResponse({"status": "SUCCESS", "discovery_policy": policy.to_dict()})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/slo", tags=["Observability"])
async def get_slo_report(journey_id: str = None):
    """P3-A SLO Report: Compliance status for critical user journeys."""
    from engine.observability import get_registry

    return get_registry().get_slo_report(journey_id=journey_id)


@router.get("/api/diagnostics", tags=["Observability"])
async def get_system_diagnostics():
    """Comprehensive System Diagnostics & Health Report."""
    return JSONResponse(await asyncio.to_thread(gather_diagnostics_sync))


@router.get("/api/system/graduation", tags=["Observability", "Operations"])
async def get_system_graduation_scorecard(
    account_id: Optional[str] = None,
    min_shadow_trades: int = 30,
):
    """Read-only Phase 6 Paper-to-Live Graduation Readiness Scorecard."""
    from engine.graduation_gate import evaluate_live_graduation_scorecard

    eff_acct = account_id.strip() if account_id and account_id.strip() else None
    eff_min = int(min_shadow_trades)
    cache_key = (eff_acct, eff_min)
    is_test = "PYTEST_CURRENT_TEST" in os.environ
    if not is_test:
        hit = _GRADUATION_TTL_CACHE.get(cache_key)
        if hit is not None:
            return hit

    res = await asyncio.to_thread(
        evaluate_live_graduation_scorecard,
        account_id=eff_acct,
        min_shadow_trades=eff_min,
    )
    payload = res.to_dict()
    if not is_test:
        _GRADUATION_TTL_CACHE.set(cache_key, payload)
    return payload


@router.get("/api/system/telemetry-red", tags=["Observability", "Operations"])
async def get_system_telemetry_red(window_seconds: float = 900.0):
    """Read-only RED metrics, queue-age alerts, host memory pressure, RuntimeProfile & SLOs."""
    win_sec = float(window_seconds)
    cache_key = int(round(win_sec))
    is_test = "PYTEST_CURRENT_TEST" in os.environ
    if not is_test:
        hit = _TELEMETRY_RED_TTL_CACHE.get(cache_key)
        if hit is not None:
            return hit

    payload = await asyncio.to_thread(collect_telemetry_red_sync, win_sec, is_test)
    if not is_test:
        _TELEMETRY_RED_TTL_CACHE.set(cache_key, payload)
    return payload


@router.get("/api/system/health-hub", tags=["Observability", "Operations"])
async def get_system_health_hub(
    request: Request,
    priority: Optional[str] = None,
    component: Optional[str] = None,
    limit: int = 100,
    since_boot: bool = False,
):
    """Unified Operations & Maintenance Health Hub (OpsDeck) API."""
    return await build_health_hub_response(
        request=request,
        priority=priority,
        component=component,
        limit=limit,
        since_boot=since_boot,
    )


@router.get("/api/system/code-provenance", tags=["Observability", "Operations"])
async def get_system_code_provenance(force_refresh: bool = False):
    """Runtime Code Provenance & Bytecode Staleness Sentinel."""
    from engine.code_provenance import get_code_provenance

    prov = await asyncio.to_thread(get_code_provenance, force_refresh=force_refresh)
    return JSONResponse(prov.to_dict())


@router.get("/api/system/deployment-qualification", tags=["Observability", "Operations"])
async def get_system_deployment_qualification():
    """Return loaded revision, policy version, and effective-dated broker/venue qualification matrix."""
    from market.deployment_qualification import get_deployment_qualification_snapshot

    snap = await asyncio.to_thread(get_deployment_qualification_snapshot)
    return JSONResponse(snap)


@router.get("/api/system/shadow-attribution", tags=["Observability", "Operations"])
async def get_system_shadow_attribution():
    """Return closed-loop shadow outcome attribution by veto gate and 6-state directional regime."""
    from config.constants import IST_ZONE
    from engine.shadow_evaluator import shadow_candidate_evaluator

    def _compute():
        report = shadow_candidate_evaluator.get_shadow_regime_attribution()
        ablation = shadow_candidate_evaluator.get_suppressor_ablation_summary()
        return {
            "status": "AVAILABLE",
            "as_of": datetime.now(IST_ZONE).isoformat(),
            **report,
            "suppressor_ablation": ablation,
        }

    return JSONResponse(await asyncio.to_thread(_compute))


@router.get("/api/system/regime", tags=["Observability", "Operations"])
async def get_system_regime():
    """Return live 3-state & 6-state directional market regime posteriors and adaptive sizing policy."""
    from analysis.regime_governor import classify_market_regime
    from config.constants import IST_ZONE

    def _compute():
        nifty_spot = None
        nifty_chg_pct = None
        try:
            from market.quotes import get_quote

            q_map = get_quote("NSE:NIFTY50-INDEX")
            q_obj = None
            if isinstance(q_map, dict):
                q_obj = q_map.get("NSE:NIFTY50-INDEX")
                if q_obj is None and "change_pct" not in q_map and q_map:
                    q_obj = next(iter(q_map.values()), None)
                elif q_obj is None:
                    q_obj = q_map
            if q_obj is not None:
                raw_chg = (
                    q_obj.get("change_pct")
                    if isinstance(q_obj, dict)
                    else getattr(q_obj, "change_pct", None)
                )
                raw_spot = (
                    q_obj.get("last_price")
                    if isinstance(q_obj, dict)
                    else getattr(q_obj, "last_price", None)
                )
                if raw_chg is not None:
                    nifty_chg_pct = float(raw_chg)
                if raw_spot is not None and float(raw_spot) > 0:
                    nifty_spot = float(raw_spot)
        except Exception:
            nifty_chg_pct = None

        adx_14 = chop_14 = ema_slope_atr = rsi_14 = obi_cvd_div = None
        try:
            from engine.feature_bus import compute_shared_features
            from engine.market_matrix import get_market_matrix

            df_5m = get_market_matrix().get_candles_df("NIFTY", timeframe="5m", limit=40)
            if df_5m is not None and len(df_5m) >= 20:
                feats = compute_shared_features("NIFTY", df_5m, timeframe="5m")
                if isinstance(feats, dict) and feats.get("status") == "AVAILABLE":
                    adx_14 = feats.get("adx_14")
                    chop_14 = feats.get("chop_14")
                    ema_slope_atr = feats.get("ema20_slope_atr")
                    rsi_14 = feats.get("rsi_14")
                    obi_cvd_div = feats.get("obi_cvd_divergence")
        except Exception as exc_fb:
            logger.debug("[API] NIFTY 5m regime feature hydration skipped: %s", exc_fb)

        cls_res = classify_market_regime(
            nifty_spot=nifty_spot,
            nifty_chg_pct=nifty_chg_pct,
            adx_14=adx_14,
            chop_14=chop_14,
            ema_slope_atr=ema_slope_atr,
            rsi_14=rsi_14,
            obi_cvd_divergence=obi_cvd_div,
        )
        payload = cls_res.to_dict()
        payload["status"] = getattr(cls_res, "data_status", "UNAVAILABLE")
        payload["as_of"] = datetime.now(IST_ZONE).isoformat()
        return payload

    return JSONResponse(await asyncio.to_thread(_compute))
