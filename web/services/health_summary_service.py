"""web/services/health_summary_service.py — Compact (<2 KB) operational status & health summary (SSOT)."""

from __future__ import annotations

import logging
from typing import Any

from config.constants import get_alert_broker_tariff, get_alert_reference_capital_inr
from config.discovery_policy import get_discovery_policy
from config.runtime_profile import check_host_readiness, get_memory_pressure_snapshot
from engine.modes import get_trading_mode
from web.response_contract import CANONICAL_MODE_MAP, iso_ist_now

logger = logging.getLogger("chanakya.health_summary")


def build_health_summary_payload() -> dict[str, Any]:
    """Build a lean (<2 KB) status payload without dumping 48 cache dicts or full incident logs."""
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
        from engine.cusum_watchdog import get_cusum_watchdog

        cs = get_cusum_watchdog().get_status_report()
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
        from config.runtime_profile import is_broker_ws_delegated_to_compute
        from engine.observability import get_registry

        ph = get_registry().get_provider_health()
        if is_broker_ws_delegated_to_compute():
            from engine.compute_telemetry import (
                merge_provider_health,
                read_fresh_compute_telemetry,
            )

            comp_snap = read_fresh_compute_telemetry()
            if isinstance(comp_snap, dict) and isinstance(comp_snap.get("provider_health"), dict):
                ph = merge_provider_health(ph, comp_snap.get("provider_health"))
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

    degraded_reasons: list[str] = []
    if code_stale:
        degraded_reasons.append(f"CODE_STALE({stale_count})")
    if not host.get("ok", True):
        degraded_reasons.append("HOST_NOT_READY")
    if overall_provider_health in ("DEGRADED", "UNHEALTHY"):
        degraded_reasons.append(f"PROVIDER_{overall_provider_health}")

    # Primary broker auth, circuit breaker & market-hours TBT honesty checks (non-blocking)
    fyers_configured = False
    fyers_authenticated: bool | None = None
    fyers_cb_tripped = False
    try:
        from brokers.session import get_registered_brokers
        from market.fyers_circuit_breaker import get_fyers_circuit_breaker
        from web.services.auth_oauth_service import _has_fyers

        fyers_configured = bool(_has_fyers())
        if fyers_configured:
            fyers_brk = get_registered_brokers().get("fyers")
            fyers_authenticated = bool(
                fyers_brk is not None and fyers_brk.is_authenticated(headless_retry=False)
            )
            if not fyers_authenticated:
                degraded_reasons.append("FYERS_UNAUTHENTICATED")
        cb = get_fyers_circuit_breaker()
        try:
            fyers_cb_tripped = bool(cb.is_tripped(consume_probe=False))
        except TypeError:
            fyers_cb_tripped = bool(cb.is_tripped())
        if fyers_cb_tripped:
            degraded_reasons.append("FYERS_CIRCUIT_BREAKER_TRIPPED")
    except Exception as exc_fy:
        logger.debug("[health_summary] Fyers auth/CB check unavailable: %s", exc_fy)

    tbt_session_state = "UNKNOWN"
    tbt_workers_active = 0
    try:
        from config.runtime_profile import is_broker_ws_delegated_to_compute
        from market.calendar import is_market_open

        tbt_snap = None
        if is_broker_ws_delegated_to_compute():
            from engine.compute_telemetry import get_bridged_tbt_status

            tbt_snap = get_bridged_tbt_status()
        else:
            from market.fyers_tbt_manager import fyers_tbt_manager

            tbt_snap = fyers_tbt_manager.get_active_slots_status()
        if isinstance(tbt_snap, dict):
            tbt_session_state = str(tbt_snap.get("session_state") or "UNKNOWN")
            tbt_workers_active = int(tbt_snap.get("workers_active", 0) or 0)
        if (
            fyers_configured
            and is_market_open("NSE")
            and tbt_session_state not in ("STREAMING_LIVE", "CONNECTED", "BUSY")
        ):
            degraded_reasons.append(f"TBT_{tbt_session_state}")
    except Exception as exc_tbt:
        logger.debug("[health_summary] TBT status check unavailable: %s", exc_tbt)

    overall = "DEGRADED" if degraded_reasons else ("WARNING" if cusum_alarm > 0 else "HEALTHY")
    return {
        "status": overall,
        "degraded_reasons": degraded_reasons,
        "as_of": iso_ist_now(),
        "mode": CANONICAL_MODE_MAP[mode_info.mode.value],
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
        "fyers_configured": fyers_configured,
        "fyers_authenticated": fyers_authenticated,
        "fyers_cb_tripped": fyers_cb_tripped,
        "tbt_session_state": tbt_session_state,
        "tbt_workers_active": tbt_workers_active,
        "cusum": {
            "state": cusum_state,
            "warning_count": cusum_warn,
            "alarmed_count": cusum_alarm,
            "warmup_drift_count": cusum_warmup_drift,
        },
        "e_process": e_proc_brief,
    }


_FOUNDATION_CACHE = None


async def get_cached_foundation_integrity(
    *, refresh: bool = False, force_quick_check: bool = False
) -> dict[str, Any]:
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
        lambda: asyncio.to_thread(
            run_foundation_integrity_audit, force_quick_check=force_quick_check
        ),
        force_refresh=(refresh or force_quick_check),
    )


def compute_system_regime_payload() -> dict[str, Any]:
    """Compute live 3-state & 6-state directional market regime posteriors and adaptive sizing policy."""
    from datetime import datetime

    from analysis.regime_governor import classify_market_regime
    from config.constants import IST_ZONE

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
        logger.debug("[health_summary] NIFTY 5m regime feature hydration skipped: %s", exc_fb)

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
