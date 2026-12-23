"""
web/services/health_hub_service.py
──────────────────────────────────
System Telemetry RED, Graduation Scorecard, Diagnostics, and Health Hub (OpsDeck)
aggregation services extracted from web/api.py.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import functools
import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from starlette.responses import Response

from config.constants import IST
from market.single_flight_cache import BoundedTTLCache

_HH_EXEC_LOCK = threading.Lock()
_HH_EXECUTOR: Optional[ThreadPoolExecutor] = None


def _get_health_hub_executor() -> ThreadPoolExecutor:
    """Dedicated bounded executor so HealthHub diagnostics never queue behind scanner I/O."""
    global _HH_EXECUTOR
    if _HH_EXECUTOR is None or getattr(_HH_EXECUTOR, "_shutdown", False):
        with _HH_EXEC_LOCK:
            if _HH_EXECUTOR is None or getattr(_HH_EXECUTOR, "_shutdown", False):
                _HH_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="CT-HealthHub")
    return _HH_EXECUTOR


from web.services.auth_oauth_service import _has_flattrade
from web.services.health_hub_readiness import merge_readiness_with_compute
from web.services.portfolio_service import compute_status_sync

logger = logging.getLogger("chanakya.web.health_hub")

_TELEMETRY_RED_TTL_CACHE: BoundedTTLCache[int, dict[str, Any]] = BoundedTTLCache(
    ttl_seconds=2.0, max_size=16, name="diag_telemetry_red"
)
_GRADUATION_TTL_CACHE: BoundedTTLCache[tuple[Optional[str], int], dict[str, Any]] = BoundedTTLCache(
    ttl_seconds=5.0, max_size=32, name="diag_graduation"
)
_HEALTH_HUB_TTL_CACHE: BoundedTTLCache[tuple[bool, bool, int, str, str], dict[str, Any]] = (
    BoundedTTLCache(ttl_seconds=2.0, max_size=24, name="diag_health_hub")
)
_DIAG_CACHE_LOCK = _HEALTH_HUB_TTL_CACHE.lock
_TELEMETRY_RED_CACHE = _TELEMETRY_RED_TTL_CACHE._store
_GRADUATION_CACHE = _GRADUATION_TTL_CACHE._store
_HEALTH_HUB_CACHE = _HEALTH_HUB_TTL_CACHE._store


def gather_diagnostics_sync() -> dict[str, Any]:
    """Gather comprehensive hardware, storage, SQLite, preflight, and telemetry diagnostics."""
    from engine.maintenance import get_storage_breakdown
    from engine.memory_guard import get_memory_status
    from engine.preflight import run_preflight
    from engine.telemetry import get_telemetry_summary

    preflight_rep = run_preflight(verbose=False, stale_ok=True)
    mem_status = get_memory_status(stale_ok=True)
    storage_bd = get_storage_breakdown(stale_ok=True)
    telem_summary = get_telemetry_summary()
    return {
        "status": "HEALTHY" if preflight_rep.healthy else "DEGRADED",
        "mode": preflight_rep.mode,
        "memory": mem_status.to_dict(),
        "storage": storage_bd.to_dict(),
        "telemetry": telem_summary,
        "preflight": preflight_rep.to_dict(),
    }


def collect_telemetry_red_sync(win_sec: float, is_test: bool) -> dict[str, Any]:
    """Collect RED metrics, SLOs, readiness, host memory pressure, and CUSUM drift."""
    from config.runtime_profile import RuntimeProfile, get_memory_pressure_snapshot
    from engine.cusum_watchdog import get_cusum_watchdog
    from engine.observability import get_registry

    obs = get_registry()
    mem_snap = get_memory_pressure_snapshot()
    rp_summary = mem_snap.get("runtime_profile")
    if not isinstance(rp_summary, dict):
        rp_summary = RuntimeProfile.detect(mode="LIVE").to_summary_dict(
            process_rss_mb=mem_snap.get("process_rss_mb")
        )
    cusum_wd = get_cusum_watchdog()
    cusum_wd.ingest_execution_tco_logs(limit=100, min_interval_sec=0.0 if is_test else 15.0)
    return {
        "red": obs.get_red_metrics_report(window_seconds=win_sec),
        "slos": obs.get_slo_report(window_seconds=win_sec),
        "readiness": merge_readiness_with_compute(obs, obs.get_readiness()),
        "memory_pressure": mem_snap,
        "runtime_profile": rp_summary,
        "cusum_drift": cusum_wd.get_status_report(),
    }


def _build_status_diagnostics(
    incidents: list[dict[str, Any]],
    active_counts: dict[str, int],
    cb_diag: dict[str, Any],
    provider_health: dict[str, Any],
    rate_gate_diag: dict[str, Any],
    slo_report: dict[str, Any],
    *,
    queue_alerts: Optional[list[dict[str, Any]]] = None,
    compute_stale: bool = False,
    tbt_diag: Optional[dict[str, Any]] = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Evaluate prioritized OpsDeck diagnostics and derive unified overall_status."""
    status_diagnostics: list[dict[str, Any]] = []
    latest_p0 = next((i for i in incidents if i.get("priority") == "P0"), None)
    latest_p1 = next((i for i in incidents if i.get("priority") == "P1"), None)

    if active_counts.get("P0", 0) > 0:
        sample_p0 = (
            f"{latest_p0.get('component', 'SYSTEM')}: {str(latest_p0.get('reason', ''))[:100]}"
            if latest_p0
            else "Inspect Incidents Matrix"
        )
        status_diagnostics.append(
            {
                "code": "P0_ACTIVE",
                "severity": "CRITICAL",
                "title": f"Active P0 incidents ({active_counts['P0']}) in last 15m",
                "detail": sample_p0,
                "target_tab": "incidents",
                "action": "view_incidents",
            }
        )

    if cb_diag.get("state") == "OPEN":
        status_diagnostics.append(
            {
                "code": "BREAKER_OPEN",
                "severity": "CRITICAL",
                "title": f"Fyers circuit breaker OPEN ({cb_diag.get('last_trip_reason') or 'cooldown active'})",
                "detail": (
                    f"Cooldown {round(cb_diag.get('remaining_cooldown_seconds') or 0)}s remaining"
                    + (
                        f" • open planes: {', '.join(cb_diag.get('open_planes') or [])}"
                        if cb_diag.get("open_planes")
                        else ""
                    )
                ),
                "target_tab": "feeds",
                "action": "check_breaker",
            }
        )
    elif cb_diag.get("state") == "HALF_OPEN":
        status_diagnostics.append(
            {
                "code": "BREAKER_HALF_OPEN",
                "severity": "DEGRADED",
                "title": "Fyers circuit breaker in HALF_OPEN probe",
                "detail": cb_diag.get("last_trip_reason")
                or "Awaiting successful probe request to return CLOSED",
                "target_tab": "feeds",
                "action": "check_breaker",
            }
        )

    prov_overall = provider_health.get("overall_health")
    if prov_overall in ("DEGRADED", "UNHEALTHY"):
        bad_provs = []
        for p, info in (provider_health.get("providers") or {}).items():
            if info.get("health") in ("DEGRADED", "UNHEALTHY"):
                age_s = round(info.get("age_seconds") or 0)
                errs = info.get("consecutive_errors") or 0
                why = (
                    f"{errs} consecutive errors"
                    if errs > 0
                    else f"stale ({age_s}s since last update)"
                )
                bad_provs.append(f"{p}: {why}")
        status_diagnostics.append(
            {
                "code": "PROVIDER_UNHEALTHY"
                if prov_overall == "UNHEALTHY"
                else "PROVIDER_DEGRADED",
                "severity": "CRITICAL" if prov_overall == "UNHEALTHY" else "DEGRADED",
                "title": f"Provider health {prov_overall}"
                + (f" [{', '.join(bad_provs)}]" if bad_provs else ""),
                "detail": ", ".join(bad_provs)
                if bad_provs
                else "Primary data provider reported degraded freshness",
                "target_tab": "feeds",
                "action": "check_gateway",
            }
        )

    rg_status = rate_gate_diag.get("status")
    if rg_status in ("EXHAUSTED", "SATURATED"):
        status_diagnostics.append(
            {
                "code": "RATE_GATE_EXHAUSTED"
                if rg_status == "EXHAUSTED"
                else "RATE_GATE_SATURATED",
                "severity": "CRITICAL" if rg_status == "EXHAUSTED" else "DEGRADED",
                "title": f"Rate gate {rg_status}",
                "detail": f"{rate_gate_diag.get('requests_last_min', 0)}/{round(rate_gate_diag.get('max_per_min') or 500)} rpm",
                "target_tab": "capacity",
                "action": "check_capacity",
            }
        )

    if active_counts.get("P1", 0) > 0:
        sample_p1 = (
            f"{latest_p1.get('component', 'SYSTEM')}: {str(latest_p1.get('reason', ''))[:100]}"
            if latest_p1
            else "Inspect P1 incidents"
        )
        status_diagnostics.append(
            {
                "code": "P1_ACTIVE",
                "severity": "DEGRADED",
                "title": f"Active P1 incidents ({active_counts['P1']}) in last 15m",
                "detail": sample_p1,
                "target_tab": "incidents",
                "action": "view_incidents",
            }
        )

    if slo_report.get("overall_status") == "BREACHED":
        breached_details = []
        breached = []
        for jid, jinfo in (slo_report.get("journeys") or {}).items():
            if jinfo.get("slo_breach"):
                breached.append(jid)
                breached_details.append(
                    f"{jid} (avail={jinfo.get('availability_pct')}%, p95={jinfo.get('p95_latency_ms')}ms)"
                )
        status_diagnostics.append(
            {
                "code": "SLO_BREACHED",
                "severity": "DEGRADED",
                "title": "SLO breached" + (f" ({', '.join(breached)})" if breached else ""),
                "detail": ", ".join(breached_details)
                if breached_details
                else "Rolling 15m availability/latency target breached",
                "target_tab": "feeds",
                "action": "check_slo",
            }
        )

    if compute_stale:
        status_diagnostics.append(
            {
                "code": "COMPUTE_TELEMETRY_STALE",
                "severity": "DEGRADED",
                "title": "Compute worker telemetry stale or offline",
                "detail": "Split compute worker has not published a fresh telemetry snapshot within 30s.",
                "target_tab": "feeds",
                "action": "check_compute_worker",
            }
        )

    breached_queues = [q for q in (queue_alerts or []) if q.get("queue_age_breach")]
    if breached_queues:
        q_names = ", ".join(str(q.get("queue_name") or "queue") for q in breached_queues)
        q_detail = "; ".join(
            f"{q.get('queue_name')} ({q.get('depth')}/{q.get('capacity')}, {q.get('utilization_pct')}%)"
            for q in breached_queues
        )
        status_diagnostics.append(
            {
                "code": "QUEUE_AGE_BREACH",
                "severity": "DEGRADED",
                "title": f"Queue saturation / age breach ({q_names})",
                "detail": q_detail,
                "target_tab": "capacity",
                "action": "check_capacity",
            }
        )

    tbt_429_workers = [
        w.get("worker_id")
        for w in ((tbt_diag or {}).get("pool_status") or [])
        if isinstance(w, dict) and w.get("status") == "DEGRADED_429"
    ]
    if tbt_429_workers:
        status_diagnostics.append(
            {
                "code": "TBT_429_DEGRADED",
                "severity": "DEGRADED",
                "title": f"Fyers TBT worker(s) {tbt_429_workers} in 429 backoff",
                "detail": "WebSocket handshake 429 cap triggered; check split-process socket ownership.",
                "target_tab": "feeds",
                "action": "check_tbt",
            }
        )

    status_reasons = [d["title"] for d in status_diagnostics]
    if (
        active_counts.get("P0", 0) > 0
        or cb_diag.get("state") == "OPEN"
        or prov_overall == "UNHEALTHY"
        or rg_status == "EXHAUSTED"
    ):
        overall_status = "CRITICAL"
    elif (
        active_counts.get("P1", 0) > 0
        or cb_diag.get("state") == "HALF_OPEN"
        or prov_overall == "DEGRADED"
        or slo_report.get("overall_status") == "BREACHED"
        or rg_status == "SATURATED"
        or compute_stale
        or bool(breached_queues)
        or bool(tbt_429_workers)
    ):
        overall_status = "DEGRADED"
    else:
        overall_status = "HEALTHY"

    return overall_status, status_diagnostics, status_reasons


def _build_health_hub_etag_response(
    payload: dict[str, Any],
    *,
    eff_limit: int,
    request: Any,
    elapsed_sec: Optional[float] = None,
) -> Response:
    """Serialize sliced Health Hub payload with ETag/304 negotiation."""
    incidents = payload.get("incidents") or []
    out_payload = (
        {**payload, "incidents": list(incidents[:eff_limit])}
        if eff_limit < len(incidents)
        else payload
    )
    body_bytes = json.dumps(out_payload, default=str).encode("utf-8")
    etag = f'W/"{hashlib.blake2b(body_bytes, digest_size=8).hexdigest()}"'
    if elapsed_sec is not None:
        logger.info(
            f"[HealthHub] Completed and serialized {len(body_bytes)} bytes in {elapsed_sec:.3f}s"
        )
    inm = (request.headers.get("if-none-match") or "").strip() if request else ""
    if inm and inm == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return Response(
        content=body_bytes,
        media_type="application/json",
        status_code=200,
        headers={
            "content-length": str(len(body_bytes)),
            "ETag": etag,
            "Cache-Control": "no-cache",
        },
    )


async def build_health_hub_response(
    request: Any,
    priority: Optional[str] = None,
    component: Optional[str] = None,
    limit: int = 100,
    since_boot: bool = False,
    since_today: bool = False,
) -> Response:
    """Aggregate OpsDeck Health Hub telemetry with ETag caching and parallel thread execution."""
    from brokers.session import (
        get_broker_role,
        get_data_broker,
        get_data_broker_key,
        get_execution_broker_key,
        get_registered_brokers,
    )
    from engine.code_provenance import get_code_provenance
    from engine.maintenance import get_storage_breakdown
    from engine.market_dynamics_governor import get_market_dynamics_governor
    from engine.memory_guard import get_memory_status
    from engine.observability import get_registry
    from engine.telemetry import get_health_incidents_snapshot, get_telemetry_summary
    from market.flattrade_rate_gate import get_flattrade_rate_gate
    from market.fyers_circuit_breaker import get_fyers_circuit_breaker
    from market.fyers_rate_gate import get_fyers_rate_gate
    from market.fyers_tbt_manager import fyers_tbt_manager
    from market.single_flight_cache import get_all_cache_stats
    from market.streaming import market_streams
    from market.ws_subscription_manager import get_ws_subscription_manager

    is_test = "PYTEST_CURRENT_TEST" in os.environ
    eff_limit = max(1, int(limit))
    base_hh_limit = max(150, eff_limit)
    hh_cache_key = (
        bool(since_boot),
        bool(since_today),
        base_hh_limit,
        (priority or "").strip().upper(),
        (component or "").strip().lower(),
    )
    if not is_test:
        cached_payload = _HEALTH_HUB_TTL_CACHE.get(hh_cache_key)
        if cached_payload is not None:
            return _build_health_hub_etag_response(
                cached_payload, eff_limit=eff_limit, request=request
            )

    _t_hh = time.time()
    _hh_timings: dict[str, float] = {}

    def _timed_run(label: str, fn, *args, **kwargs):
        _ts = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            _hh_timings[label] = time.perf_counter() - _ts

    logger.info("[HealthHub] Starting health-hub data aggregation")

    cb_diag = _timed_run("cb_diag", get_fyers_circuit_breaker().get_diagnostics)
    rate_gate_diag = _timed_run("rate_gate_diag", get_fyers_rate_gate().get_diagnostics)
    compute_snap = None
    try:
        from config.runtime_profile import get_process_role

        if get_process_role() == "control":
            from engine.compute_telemetry import (
                merge_cache_registry_stats,
                merge_circuit_breaker_diagnostics,
                merge_rate_gate_diagnostics,
                read_fresh_compute_telemetry,
            )

            compute_snap = _timed_run("compute_telemetry", read_fresh_compute_telemetry)
            if compute_snap:
                cb_diag = merge_circuit_breaker_diagnostics(
                    cb_diag, compute_snap.get("circuit_breaker")
                )
                rate_gate_diag = merge_rate_gate_diagnostics(
                    rate_gate_diag, compute_snap.get("rate_gate")
                )
    except Exception as e_csnap:
        logger.debug(f"[HealthHub] Compute telemetry load skipped: {e_csnap}")

    loop = asyncio.get_running_loop()

    _hub_exec = _get_health_hub_executor()
    (
        ws_diag,
        tbt_diag,
        market_dynamics_diag,
        broker_statuses,
        code_prov,
        storage_bd,
        mem_status_obj,
    ) = await asyncio.gather(
        loop.run_in_executor(
            _hub_exec,
            _timed_run,
            "ws_diag",
            get_ws_subscription_manager().get_diagnostics,
        ),
        loop.run_in_executor(
            _hub_exec,
            _timed_run,
            "tbt_diag",
            fyers_tbt_manager.get_active_slots_status,
        ),
        loop.run_in_executor(
            _hub_exec,
            _timed_run,
            "market_dynamics",
            get_market_dynamics_governor().get_diagnostics,
        ),
        loop.run_in_executor(
            _hub_exec,
            _timed_run,
            "broker_status",
            compute_status_sync,
        ),
        loop.run_in_executor(
            _hub_exec,
            _timed_run,
            "code_provenance",
            functools.partial(get_code_provenance, force_refresh=False, stale_ok=True),
        ),
        loop.run_in_executor(
            _hub_exec,
            _timed_run,
            "storage_breakdown",
            functools.partial(get_storage_breakdown, stale_ok=True),
        ),
        loop.run_in_executor(
            _hub_exec,
            _timed_run,
            "memory_status",
            functools.partial(get_memory_status, stale_ok=True),
        ),
    )
    obs_reg = get_registry()
    provider_health = _timed_run("provider_health", obs_reg.get_provider_health)
    if compute_snap and isinstance(compute_snap.get("market_dynamics"), dict):
        comp_md = compute_snap.get("market_dynamics")
        if (
            isinstance(market_dynamics_diag, dict)
            and market_dynamics_diag.get("india_vix") is None
            and comp_md.get("india_vix") is not None
        ):
            market_dynamics_diag = {**comp_md, "telemetry_source": "SPLIT_COMPUTE"}
    if compute_snap and isinstance(compute_snap.get("provider_health"), dict):
        try:
            from engine.compute_telemetry import merge_provider_health

            provider_health = _timed_run(
                "merge_provider_health",
                merge_provider_health,
                provider_health,
                compute_snap.get("provider_health"),
            )
        except Exception as e_mph:
            logger.debug(f"[HealthHub] Provider health merge skipped: {e_mph}")
    slo_report = _timed_run("slo_report", obs_reg.get_slo_report)
    telem_summary = _timed_run("telemetry_summary", get_telemetry_summary)
    code_prov_dict = _timed_run("code_prov_dict", code_prov.to_dict)
    if since_boot:
        since_ts = code_prov.boot_timestamp
    elif since_today:
        since_ts = (
            datetime.now(IST)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .astimezone(timezone.utc)
            .isoformat()
        )
    else:
        since_ts = None

    incident_counts, active_counts, incidents = await loop.run_in_executor(
        _hub_exec,
        _timed_run,
        "incidents_snapshot",
        functools.partial(
            get_health_incidents_snapshot,
            limit=base_hh_limit,
            priority=priority,
            component=component,
            since_timestamp=since_ts,
            active_window_minutes=15,
        ),
    )
    _hh_elapsed = time.time() - _t_hh
    if _hh_elapsed >= 2.0:
        slow_parts = {k: round(v, 3) for k, v in _hh_timings.items() if v >= 0.5}
        logger.warning(
            f"[HealthHub] Slow diagnostics aggregation: {_hh_elapsed:.2f}s (subtasks={slow_parts})"
        )
    mem_status = mem_status_obj.to_dict()

    all_brks = get_registered_brokers()
    flat_brk = all_brks.get("flattrade")
    flat_ws = getattr(flat_brk, "_ws", None)
    flat_sock = getattr(flat_ws, "sock", None) if flat_ws else None
    flat_ws_conn = bool(flat_sock and getattr(flat_sock, "connected", False))
    flat_stream = market_streams.status("flattrade")
    flat_subs = list(getattr(flat_brk, "_subscriptions", set())) if flat_brk else []
    flat_depth_subs = list(getattr(flat_brk, "_depth_subscriptions", set())) if flat_brk else []
    flat_rg_diag = get_flattrade_rate_gate().get_diagnostics()

    from engine.compute_telemetry import normalize_flattrade_ws_state

    flat_ws_payload: dict[str, Any] = {
        "connected": flat_ws_conn,
        "state": normalize_flattrade_ws_state(flat_ws_conn, flat_stream.state),
        "subscriptions_count": len(flat_subs),
        "depth_subscriptions_count": len(flat_depth_subs),
        "subscriptions": flat_subs[:60],
        "depth_subscriptions": flat_depth_subs[:60],
        "last_event_at": flat_stream.last_event_at,
        "dropped_events": flat_stream.dropped_events,
    }
    comp_ft_ws = (compute_snap or {}).get("flattrade_ws")
    if not flat_ws_conn and isinstance(comp_ft_ws, dict):
        flat_ws_payload = {
            **comp_ft_ws,
            "state": normalize_flattrade_ws_state(
                bool(comp_ft_ws.get("connected")), comp_ft_ws.get("state")
            ),
            "source": "COMPUTE_TELEMETRY",
        }

    flattrade_diag = {
        "configured": _has_flattrade(),
        "authenticated": bool((broker_statuses.get("flattrade") or {}).get("authenticated", False)),
        "role": get_broker_role("flattrade"),
        "user_id": getattr(flat_brk, "user_id", "") if flat_brk else "",
        "account_id": getattr(flat_brk, "account_id", "") if flat_brk else "",
        "token_date": getattr(flat_brk, "_token_date", "") if flat_brk else "",
        "auto_refresh_configured": bool(
            os.environ.get("FLATTRADE_USER_ID") and os.environ.get("FLATTRADE_TOTP_SECRET")
        ),
        "rate_gate": flat_rg_diag,
        "websocket": flat_ws_payload,
    }

    if code_prov.is_stale_in_memory:
        sample_path = code_prov.stale_files[0]["path"] if code_prov.stale_files else "unknown"
        incidents.insert(
            0,
            {
                "incident_id": f"INC-CODE-STALE-{code_prov.git_commit}",
                "priority": "P3",
                "severity": "INFO",
                "component": "RuntimeCodeProvenance",
                "action_taken": "Reload recommended when convenient",
                "reason": (
                    f"Stale in-memory bytecode: {code_prov.stale_files_count} file(s) modified on disk since boot "
                    f"(latest: {sample_path})"
                ),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "details": {
                    "boot_timestamp": code_prov.boot_timestamp,
                    "uptime_seconds": code_prov.uptime_seconds,
                    "stale_count": code_prov.stale_files_count,
                    "stale_files": code_prov.stale_files[:5],
                    "staleness_latency_seconds": code_prov.staleness_latency_seconds,
                },
            },
        )
        active_counts["P3"] = active_counts.get("P3", 0) + 1
        incident_counts["P3"] = incident_counts.get("P3", 0) + 1

    if compute_snap and isinstance(compute_snap.get("ws_diagnostics"), dict):
        ws_diag = {**compute_snap["ws_diagnostics"], "telemetry_source": "SPLIT_COMPUTE"}

    _tbt_bridged = compute_snap.get("tbt_status") if compute_snap else None
    if isinstance(_tbt_bridged, dict):
        tbt_diag = dict(_tbt_bridged)

    _is_control_role = False
    try:
        from config.runtime_profile import is_broker_ws_delegated_to_compute

        _is_control_role = is_broker_ws_delegated_to_compute()
    except Exception as exc_role:
        logger.debug(f"[HealthHub] Role delegation check skipped: {exc_role}")
        _is_control_role = False

    _red_queues = list((obs_reg.get_red_metrics_report().get("queues") or {}).values())
    overall_status, status_diagnostics, status_reasons = _build_status_diagnostics(
        incidents=incidents,
        active_counts=active_counts,
        cb_diag=cb_diag,
        provider_health=provider_health,
        rate_gate_diag=rate_gate_diag,
        slo_report=slo_report,
        queue_alerts=_red_queues,
        compute_stale=(_is_control_role and compute_snap is None),
        tbt_diag=tbt_diag if isinstance(tbt_diag, dict) else None,
    )

    _primary_data_key = get_data_broker_key()
    _exec_brk_key = get_execution_broker_key()
    _fyers_cb_state = cb_diag.get("state", "CLOSED")
    _ft_ready = bool(flattrade_diag.get("authenticated"))

    _tbt_active_total = (
        int(tbt_diag.get("active_total", 0) or 0) if isinstance(tbt_diag, dict) else 0
    )
    _tbt_workers_active = (
        int(tbt_diag.get("workers_active", 0) or 0) if isinstance(tbt_diag, dict) else 0
    )
    broker_failover = {
        "primary_data_broker": _primary_data_key,
        "execution_broker": _exec_brk_key,
        "fyers_circuit_state": _fyers_cb_state,
        "flattrade_standby_ready": _ft_ready,
        "failover_active": bool(
            (_fyers_cb_state == "OPEN" and _ft_ready) or _primary_data_key == "flattrade"
        ),
        "active_depth_tier": (
            "50-DEPTH"
            if (_tbt_workers_active > 0 and _tbt_active_total > 0 and _fyers_cb_state != "OPEN")
            else "5-DEPTH"
        ),
    }

    fyers_cap_diag: dict[str, Any] = {}
    try:
        fyers_brk = all_brks.get("fyers")
        if fyers_brk is None:
            data_brk = get_data_broker()
            if data_brk and hasattr(data_brk, "get_fyers_capability_status"):
                fyers_brk = data_brk
        if fyers_brk and hasattr(fyers_brk, "get_fyers_capability_status"):
            fyers_cap_diag = fyers_brk.get_fyers_capability_status()
            if compute_snap and isinstance(compute_snap.get("ws_arbiter"), dict):
                ws_arb_comp = dict(compute_snap["ws_arbiter"])
                fyers_cap_diag["ws_arbiter"] = ws_arb_comp
                fyers_cap_diag["order_socket_paused"] = bool(
                    ws_arb_comp.get(
                        "order_socket_paused", fyers_cap_diag.get("order_socket_paused", True)
                    )
                )
                fyers_cap_diag["order_socket_policy"] = str(
                    ws_arb_comp.get(
                        "order_socket_policy", fyers_cap_diag.get("order_socket_policy", "UNKNOWN")
                    )
                )
            if isinstance(rate_gate_diag, dict):
                fyers_cap_diag["rate_gate"] = {
                    **(fyers_cap_diag.get("rate_gate") or {}),
                    "status": rate_gate_diag.get(
                        "status", (fyers_cap_diag.get("rate_gate") or {}).get("status")
                    ),
                    "congestion_tier": rate_gate_diag.get("congestion_tier"),
                    "daily_requests": rate_gate_diag.get("daily_requests"),
                    "daily_data_requests": rate_gate_diag.get("daily_data_requests"),
                    "daily_tx_requests": rate_gate_diag.get("daily_tx_requests"),
                    "daily_budget_remaining": rate_gate_diag.get("daily_budget_remaining"),
                    "aimd_scale_data": rate_gate_diag.get("aimd_scale_data"),
                }
        elif bool((broker_statuses.get("fyers") or {}).get("configured")):
            from market.fyers_ws_arbiter import get_fyers_ws_arbiter

            ws_arb_status = (
                dict(compute_snap["ws_arbiter"])
                if (compute_snap and isinstance(compute_snap.get("ws_arbiter"), dict))
                else get_fyers_ws_arbiter().get_status()
            )
            fyers_cap_diag = {
                "authenticated": False,
                "sdk_available": True,
                "plan": rate_gate_diag.get("plan", "PRIME"),
                "quotes_v2_ready": False,
                "screeners_v3_ready": False,
                "futures_chain_ready": False,
                "order_socket_paused": bool(ws_arb_status.get("order_socket_paused", True)),
                "order_socket_policy": str(ws_arb_status.get("order_socket_policy", "UNKNOWN")),
                "ws_arbiter": ws_arb_status,
                "rate_gate": {
                    "status": rate_gate_diag.get("status"),
                    "daily_requests": rate_gate_diag.get("daily_requests"),
                    "daily_data_requests": rate_gate_diag.get("daily_data_requests"),
                    "daily_tx_requests": rate_gate_diag.get("daily_tx_requests"),
                    "daily_budget_remaining": rate_gate_diag.get("daily_budget_remaining"),
                    "aimd_scale_data": rate_gate_diag.get("aimd_scale_data"),
                },
            }
    except Exception as e_fcap:
        logger.debug(f"[HealthHub] fyers capability diag skipped: {e_fcap}")

    payload = {
        "overall_status": overall_status,
        "overall_status_reasons": status_reasons,
        "status_diagnostics": status_diagnostics,
        "incident_counts": incident_counts,
        "active_incident_counts": active_counts,
        "circuit_breaker": cb_diag,
        "rate_gate": rate_gate_diag,
        "fyers_capabilities": fyers_cap_diag,
        "tbt": tbt_diag,
        "broker_failover": broker_failover,
        "market_dynamics": market_dynamics_diag,
        "websocket": ws_diag,
        "brokers": broker_statuses,
        "flattrade": flattrade_diag,
        "provider_health": provider_health,
        "slo_report": slo_report,
        "telemetry_summary": telem_summary,
        "incidents": incidents,
        "memory": mem_status,
        "storage": storage_bd.to_dict() if hasattr(storage_bd, "to_dict") else storage_bd,
        "code_provenance": code_prov_dict,
        "cache_registry": (
            merge_cache_registry_stats(get_all_cache_stats(), compute_snap.get("cache_registry"))
            if compute_snap
            else get_all_cache_stats()
        ),
        **(
            {
                "compute_worker": {
                    "active": True,
                    "pid": compute_snap.get("pid"),
                    "age_sec": compute_snap.get("age_sec"),
                }
            }
            if compute_snap
            else {}
        ),
        "as_of": datetime.now(timezone.utc).isoformat(),
    }
    _hh_elapsed = time.time() - _t_hh
    if not is_test:
        _HEALTH_HUB_TTL_CACHE.set(hh_cache_key, payload)
    return _build_health_hub_etag_response(
        payload, eff_limit=eff_limit, request=request, elapsed_sec=_hh_elapsed
    )
