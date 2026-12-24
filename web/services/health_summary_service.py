"""web/services/health_summary_service.py — Compact (<2 KB) operational status & health summary (SSOT)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from config.constants import get_alert_broker_tariff, get_alert_reference_capital_inr
from config.discovery_policy import get_discovery_policy
from config.runtime_profile import check_host_readiness, get_memory_pressure_snapshot
from engine.modes import get_trading_mode

logger = logging.getLogger("chanakya.health_summary")


def build_health_summary_payload() -> dict[str, Any]:
    """Build a lean (<2 KB) status payload without dumping 48 cache dicts or full incident logs."""
    ui_mode_map = {"OBSERVE": "DEMO", "SIMULATE": "PAPER", "EXECUTE": "LIVE"}
    mode_info = get_trading_mode()
    policy = get_discovery_policy()
    mem = get_memory_pressure_snapshot()
    host = check_host_readiness()

    code_stale = False
    stale_count = 0
    git_commit = None
    try:
        from engine.code_provenance import get_code_provenance

        prov = get_code_provenance(force_refresh=False).to_dict()
        code_stale = bool(prov.get("is_stale_in_memory", False))
        stale_count = int(prov.get("stale_files_count", 0) or 0)
        git_commit = prov.get("git_commit")
    except Exception as exc_prov:
        logger.debug("[health_summary] Code provenance unavailable: %s", exc_prov)

    cusum_state = "UNAVAILABLE"
    cusum_warn = 0
    cusum_alarm = 0
    cusum_warmup_drift = 0
    try:
        from engine.cusum_watchdog import cusum_watchdog

        cs = cusum_watchdog.get_status_report()
        cusum_state = str(cs.get("overall_state", "UNKNOWN"))
        cusum_warn = int(cs.get("warning_count", 0) or 0)
        cusum_alarm = int(cs.get("alarmed_count", 0) or 0)
        cusum_warmup_drift = int(cs.get("warmup_drift_count", 0) or 0)
    except Exception as exc_cusum:
        logger.debug("[health_summary] CUSUM status unavailable: %s", exc_cusum)

    e_proc_brief: dict[str, Any] = {"detectors_tracked": 0, "decay_alert_count": 0}
    try:
        from engine.e_process_monitor import get_e_process_monitor

        ep = get_e_process_monitor().get_summary()
        e_proc_brief = {
            "detectors_tracked": int(ep.get("detectors_tracked", 0) or 0),
            "decay_alert_count": int(ep.get("decay_alert_count", 0) or 0),
            "candidate_edge_count": int(ep.get("candidate_edge_count", 0) or 0),
        }
    except Exception as exc_ep:
        logger.debug("[health_summary] E-process summary unavailable: %s", exc_ep)

    providers_brief: dict[str, dict[str, Any]] = {}
    overall_provider_health = "UNKNOWN"
    try:
        from engine.observability import get_registry

        ph = get_registry().get_provider_health()
        overall_provider_health = str(ph.get("overall_health", "UNKNOWN"))
        for name, rec in (ph.get("providers") or {}).items():
            providers_brief[name] = {
                "health": rec.get("health"),
                "age_sec": round(float(rec["age_seconds"]), 2)
                if rec.get("age_seconds") is not None
                else None,
                "rest_requests": int(rec.get("total_requests", 0) or 0),
                "ws_ticks": int(rec.get("total_ticks", 0) or 0),
                "rest_error_rate_pct": rec.get("error_rate_pct", 0.0),
            }
    except Exception as exc_prov_h:
        logger.debug("[health_summary] Provider health unavailable: %s", exc_prov_h)

    overall = (
        "DEGRADED"
        if (
            code_stale
            or not host.get("ok", True)
            or overall_provider_health in ("DEGRADED", "UNHEALTHY")
        )
        else ("WARNING" if cusum_alarm > 0 else "HEALTHY")
    )
    return {
        "status": overall,
        "as_of": datetime.now(timezone.utc).isoformat(),
        "mode": ui_mode_map[mode_info.mode.value],
        "backend_mode": mode_info.mode.value,
        "discovery_profile": policy.profile,
        "reference_capital_inr": get_alert_reference_capital_inr(),
        "broker_tariff": get_alert_broker_tariff(),
        "git_commit": git_commit,
        "code_stale": code_stale,
        "stale_files_count": stale_count,
        "control_rss_mb": mem.get("process_rss_mb"),
        "combined_rss_warn_mb": (mem.get("runtime_profile") or {}).get("combined_rss_warn_mb"),
        "system_free_ram_gb": host.get("free_ram_gb"),
        "host_ok": host.get("ok"),
        "host_warnings": host.get("warnings"),
        "provider_overall": overall_provider_health,
        "providers": providers_brief,
        "cusum": {
            "state": cusum_state,
            "warning_count": cusum_warn,
            "alarmed_count": cusum_alarm,
            "warmup_drift_count": cusum_warmup_drift,
        },
        "e_process": e_proc_brief,
    }


_FOUNDATION_CACHE = None


async def get_cached_foundation_integrity(*, refresh: bool = False) -> dict[str, Any]:
    """Single-flight + SWR wrapper around `run_foundation_integrity_audit`."""
    import asyncio
    from engine.foundation_integrity import run_foundation_integrity_audit
    from market.single_flight_cache import SingleFlightCache

    global _FOUNDATION_CACHE
    if _FOUNDATION_CACHE is None:
        _FOUNDATION_CACHE = SingleFlightCache(
            soft_ttl=30.0,
            hard_ttl=300.0,
            max_size=2,
            flight_timeout=15.0,
            name="foundation_integrity_api",
        )
    return await _FOUNDATION_CACHE.get_or_fetch_async(
        "latest",
        lambda: asyncio.to_thread(run_foundation_integrity_audit),
        force_refresh=refresh,
    )
