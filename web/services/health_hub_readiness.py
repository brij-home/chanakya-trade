"""web/services/health_hub_readiness.py — Single-source readiness merge helper across control/compute."""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("chanakya.web.health_hub")


def merge_readiness_with_compute(obs: Any, readiness: dict[str, Any]) -> dict[str, Any]:
    """Merge compute-plane provider health into control-plane readiness (matches health-hub SSOT)."""
    try:
        from engine.compute_telemetry import merge_provider_health, read_fresh_compute_telemetry

        compute_snap = read_fresh_compute_telemetry()
        if not (
            isinstance(compute_snap, dict) and isinstance(compute_snap.get("provider_health"), dict)
        ):
            return readiness
        merged_ph = merge_provider_health(
            obs.get_provider_health(), compute_snap.get("provider_health")
        )
        provs = (merged_ph or {}).get("providers") or {}
        unhealthy = [p for p, info in provs.items() if info.get("health") == "UNHEALTHY"]
        degraded = [p for p, info in provs.items() if info.get("health") == "DEGRADED"]
        checks = dict(readiness.get("checks") or {})
        checks["unhealthy_providers"] = unhealthy
        checks["degraded_providers"] = degraded
        checks["provider_health"] = (
            "pass"
            if (not unhealthy and not degraded)
            else ("degraded" if not unhealthy else "unhealthy")
        )
        checks["provider_health_source"] = "MERGED_SPLIT_COMPUTE"
        return {**readiness, "checks": checks}
    except Exception as exc_mph:
        logger.debug("[TelemetryRED] Provider health merge skipped: %s", exc_mph)
        return readiness
