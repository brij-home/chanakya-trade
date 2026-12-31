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
from web.fast_json import FastJSONResponse as JSONResponse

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
        from config.runtime_profile import is_broker_ws_delegated_to_compute
        from market.websocket import ws_manager

        if is_broker_ws_delegated_to_compute():
            from engine.compute_telemetry import read_fresh_compute_telemetry

            comp_tel = read_fresh_compute_telemetry()
            comp_slots = (
                ((comp_tel or {}).get("ws_arbiter") or {}).get("active_slots")
                if isinstance(comp_tel, dict)
                else None
            )
            fyers_ws_connected = bool(isinstance(comp_slots, list) and "L1_DATA" in comp_slots)
        else:
            fyers_ws_connected = bool(ws_manager.connected)
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    mode_info = get_trading_mode()
    llm_cache = {}
    llm_cost = {}
    try:
        from agent.token_efficiency import get_cache_cost_summary, get_cache_telemetry_summary

        llm_cache = get_cache_telemetry_summary()
        llm_cost = get_cache_cost_summary()
    except Exception as e_suppressed:
        logger.debug(f"[web.api] LLM cache telemetry skipped: {e_suppressed}")

    from market.quotes import _QUOTE_TTL_SECONDS as _ACTUAL_QUOTE_TTL

    _overall_status = "HEALTHY" if fyers_ws_connected else "DEGRADED"
    return {
        "status": _overall_status,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "memory": mem_status,
        "quotes": {
            "cache_entries": cache_size,
            "cache_ttl_seconds": float(_ACTUAL_QUOTE_TTL),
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
        "llm_cost": llm_cost,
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
        ws_subs = {
            "total_count": len(all_subs),
            "max_limit": ws_mgr._max_subscriptions,
            "core_count": ws_diag.get("core_count", 0),
            "dynamic_count": ws_diag.get("dynamic_count", 0),
            "utilization_pct": ws_diag.get("utilization_pct", 0.0),
            "anchored_spots": ws_diag.get("anchored_spots", {}),
            "by_purpose": ws_diag.get("by_purpose", {}),
            "retained_out_of_scope_symbols": ws_diag.get("retained_out_of_scope_symbols", []),
            "telemetry_source": "LOCAL",
            "symbols": all_subs,
        }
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
                    comp_ws = comp.get("ws_diagnostics")
                    if isinstance(comp_ws, dict) and int(comp_ws.get("total_subscribed") or 0) > 0:
                        ws_subs.update(
                            total_count=int(comp_ws["total_subscribed"]),
                            max_limit=int(comp_ws.get("max_capacity", ws_mgr._max_subscriptions)),
                            core_count=comp_ws.get("core_count", 0),
                            dynamic_count=comp_ws.get("dynamic_count", 0),
                            utilization_pct=comp_ws.get("utilization_pct", 0.0),
                            anchored_spots=comp_ws.get("anchored_spots", {}),
                            by_purpose=comp_ws.get("by_purpose", {}),
                            retained_out_of_scope_symbols=comp_ws.get(
                                "retained_out_of_scope_symbols", []
                            ),
                            telemetry_source="SPLIT_COMPUTE",
                            symbols=list(comp_ws.get("recent_symbols") or []),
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
            "websocket_subscriptions": ws_subs,
            "vwap_session_cache": {"cached_symbols_count": cached_vwap_count},
        }
        if compute_worker_meta is not None:
            out["compute_worker"] = compute_worker_meta
        return out

    return JSONResponse(await asyncio.to_thread(_collect))


@router.post("/api/diagnostics/fyers-recalibrate", tags=["System"])
async def api_fyers_recalibrate(plan: str = "PRIME", reset_exhaustion: bool = True):
    """Recalibrate Fyers rate gate and circuit breaker to PRIME or STANDARD."""

    def _do():
        from engine.compute_telemetry import (
            enqueue_compute_command_if_delegated,
            execute_fyers_recalibrate,
        )

        payload = execute_fyers_recalibrate(plan=plan, reset_exhaustion=reset_exhaustion)
        payload["delegated_to_compute"] = enqueue_compute_command_if_delegated(
            "fyers_recalibrate",
            {"plan": plan, "reset_exhaustion": reset_exhaustion},
        )
        return payload

    return JSONResponse(await asyncio.to_thread(_do))


@router.post("/api/market/subscriptions/cleanse", tags=["Market"])
async def api_market_subscriptions_cleanse():
    """Sanitize WebSocket subscription registry and RAM tick cache."""

    def _do():
        from engine.compute_telemetry import (
            enqueue_compute_command_if_delegated,
            execute_ws_cleanse,
        )

        payload = execute_ws_cleanse()
        payload["delegated_to_compute"] = enqueue_compute_command_if_delegated("ws_cleanse")
        return payload

    return JSONResponse(await asyncio.to_thread(_do))


@router.post("/api/market/subscriptions/revolve", tags=["Market"])
async def api_market_subscriptions_revolve(drift_pct: float = 1.0):
    """Revolve active Index Options grid around current spot levels."""

    def _do():
        from engine.compute_telemetry import (
            enqueue_compute_command_if_delegated,
            execute_ws_revolve,
        )

        payload = execute_ws_revolve(drift_pct=drift_pct)
        payload["delegated_to_compute"] = enqueue_compute_command_if_delegated(
            "ws_revolve", {"drift_pct": drift_pct}
        )
        return payload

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


@router.get("/api/market/schedule", tags=["Market"])
async def api_market_schedule(as_of: Optional[str] = None):
    """Authoritative effective-dated NSE/BSE/MCX session & square-off windows from market.rule_schedule."""

    def _build_schedule() -> dict[str, Any]:
        from config.constants import IST
        from market.rule_schedule import (
            JAN_2027_LOT_EFFECTIVE_DATE,
            JAN_2027_LOT_REVISIONS,
            bot_mis_squareoff_buffer_cutoff,
            cas_phase,
            cash_continuous_close,
            cds_close,
            closing_vwap_window,
            derivative_close,
            fno_preopen_phase,
            fyers_mis_auto_squareoff,
            intraday_entry_cutoff,
            is_cas_derivative_dispersion_window,
            is_cas_order_transition_active,
            is_cas_window,
            is_expiring_index_contract,
            mcx_close,
        )

        if as_of:
            raw_as_of = as_of.strip().replace("Z", "+00:00")
            # Tolerate unencoded '+' decoded as space in query string (e.g. '...T15:35:00 05:30')
            if "T" in raw_as_of and " " in raw_as_of:
                raw_as_of = raw_as_of.replace(" ", "+", 1)
            parsed = datetime.fromisoformat(raw_as_of)
            now_ist = (
                parsed.replace(tzinfo=IST) if parsed.tzinfo is None else parsed.astimezone(IST)
            )
        else:
            now_ist = datetime.now(IST)

        today = now_ist.date()
        is_weekday = today.weekday() < 5
        t_str = lambda val: val.strftime("%H:%M")  # noqa: E731

        cash_close = cash_continuous_close(today, cas_eligible=True)
        cash_non_cas_close = cash_continuous_close(today, cas_eligible=False)
        deriv_exp_close = derivative_close(today, expiring_index=True)
        deriv_non_exp_close = derivative_close(today, expiring_index=False)

        cas_start_str = "15:30" if today >= datetime(2026, 12, 7).date() else "15:15"
        cas_end_str = "15:40" if today >= datetime(2026, 12, 7).date() else "15:25"
        cas_active = is_weekday and is_cas_window(now_ist)
        cas_dispersion = is_weekday and is_cas_derivative_dispersion_window(now_ist)
        cur_cas_phase = cas_phase(now_ist) if is_weekday else "CLOSED"

        expiry_today = {
            idx: is_expiring_index_contract(idx, today)
            for idx in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
        }
        any_index_expiry_today = is_weekday and any(expiry_today.values())
        vwap_active = is_weekday and closing_vwap_window(now_ist, is_expiry=any_index_expiry_today)

        hhmm = now_ist.hour * 100 + now_ist.minute
        mcx_close_t = mcx_close(today)
        mcx_close_str = t_str(mcx_close_t)
        mcx_close_hhmm = mcx_close_t.hour * 100 + mcx_close_t.minute
        preopen_info = fno_preopen_phase(now_ist, instrument_type="FUT")
        if not is_weekday:
            active_phase = "CLOSED_WEEKEND"
        elif hhmm < 900:
            active_phase = "PRE_MARKET"
        elif 900 <= hhmm < 915:
            active_phase = "PRE_OPEN"
        elif vwap_active:
            active_phase = "EXPIRY_VWAP"
        elif hhmm < (cash_close.hour * 100 + cash_close.minute):
            active_phase = "CASH_CONTINUOUS"
        elif cas_active:
            active_phase = "CAS_AUCTION"
        elif hhmm < (deriv_non_exp_close.hour * 100 + deriv_non_exp_close.minute):
            active_phase = "DERIV_TAIL"
        elif hhmm < mcx_close_hhmm:
            active_phase = "MCX_ONLY"
        else:
            active_phase = "CLOSED"

        fyers_mis_deriv = fyers_mis_auto_squareoff(today, is_derivative=True, is_fno_stock=False)
        fyers_mis_eq = fyers_mis_auto_squareoff(today, is_derivative=False, is_fno_stock=False)
        bot_mis_deriv = bot_mis_squareoff_buffer_cutoff(
            today, is_derivative=True, is_fno_stock=False
        )
        bot_mis_eq = bot_mis_squareoff_buffer_cutoff(today, is_derivative=False, is_fno_stock=False)

        return {
            "status": "OK",
            "as_of_ist": now_ist.isoformat(),
            "date_ist": today.isoformat(),
            "is_weekday": is_weekday,
            "active_phase": active_phase,
            "windows": {
                "equity_cash_continuous": {"open": "09:15", "close": t_str(cash_non_cas_close)},
                "fno_stock_cas": {
                    "open": cas_start_str,
                    "close": cas_end_str,
                    "matching_end": "15:45" if today >= datetime(2026, 12, 7).date() else "15:30",
                    "active": cas_active,
                    "dispersion_window_active": cas_dispersion,
                    "phase": cur_cas_phase,
                    "phase2_order_transition_active": is_cas_order_transition_active(today),
                    "phase2_effective_date": "2027-02-08",
                },
                "expiring_index_fno": {"open": "09:15", "close": t_str(deriv_exp_close)},
                "expiry_settlement_vwap": {
                    "open": "15:00",
                    "close": "15:30",
                    "active": vwap_active,
                },
                "non_expiring_index_fno": {"open": "09:15", "close": t_str(deriv_non_exp_close)},
                "stock_fno": {"open": "09:15", "close": t_str(deriv_non_exp_close)},
                "mcx": {
                    "open": "09:00",
                    "close": mcx_close_str,
                    "squareoff_cutoff": "23:15",
                    "us_dst_summer_close": "23:30",
                    "us_std_winter_close": "23:55",
                },
                "cds": {"open": "09:00", "close": t_str(cds_close(today))},
                "fno_preopen": preopen_info,
            },
            "cutoffs_ist": {
                "intraday_entry_cash": t_str(intraday_entry_cutoff(today, is_derivative=False)),
                "intraday_entry_expiring_index": t_str(
                    intraday_entry_cutoff(today, is_derivative=True, expiring_index=True)
                ),
                "intraday_entry_non_expiring_fno": t_str(
                    intraday_entry_cutoff(today, is_derivative=True, expiring_index=False)
                ),
                "broker_mis_auto_squareoff": {
                    "fyers": {
                        "derivatives": t_str(fyers_mis_deriv),
                        "equity_cash": t_str(fyers_mis_eq),
                    },
                    "internal_bot_buffer": {
                        "derivatives": t_str(bot_mis_deriv),
                        "equity_cash": t_str(bot_mis_eq),
                    },
                },
            },
            "expiry_today": expiry_today,
            "any_index_expiry_today": any_index_expiry_today,
            "lot_revisions": {
                "effective_date": JAN_2027_LOT_EFFECTIVE_DATE.isoformat(),
                "sensex_current": 20,
                "sensex_jan2027_plus": JAN_2027_LOT_REVISIONS["SENSEX"],
                "revised_symbols_count": len(JAN_2027_LOT_REVISIONS),
            },
        }

    try:
        return JSONResponse(await asyncio.to_thread(_build_schedule))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid as_of timestamp: {exc}") from exc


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
    since_today: bool = False,
):
    """Unified Operations & Maintenance Health Hub (OpsDeck) API."""
    return await build_health_hub_response(
        request=request,
        priority=priority,
        component=component,
        limit=limit,
        since_boot=since_boot,
        since_today=since_today,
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
                is_q_dict = isinstance(q_obj, dict)
                _qg = (lambda k: q_obj.get(k)) if is_q_dict else (lambda k: getattr(q_obj, k, None))
                raw_chg, raw_spot = _qg("change_pct"), _qg("last_price")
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
                    adx_14, chop_14 = feats.get("adx_14"), feats.get("chop_14")
                    ema_slope_atr, rsi_14 = feats.get("ema20_slope_atr"), feats.get("rsi_14")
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


@router.get("/api/system/foundation-integrity", tags=["System"])
async def get_foundation_integrity(request: Request) -> JSONResponse:
    """Read-only Foundation Integrity Sentinel verdict across L1-L6 (single-flight + SWR)."""
    from web.services.health_summary_service import get_cached_foundation_integrity

    refresh = request.query_params.get("refresh") in ("1", "true")
    return JSONResponse(await get_cached_foundation_integrity(refresh=refresh))


@router.get("/api/system/status", tags=["System"])
@router.get("/api/system/health-summary", tags=["System"])
async def get_system_health_summary() -> JSONResponse:
    """Compact (<2 KB) status & health summary (also serves /api/system/status)."""
    from web.services.health_summary_service import build_health_summary_payload

    return JSONResponse(await asyncio.to_thread(build_health_summary_payload))
