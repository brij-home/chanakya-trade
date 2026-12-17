"""
engine/ops_telemetry_brief.py
─────────────────────────────
Read-only FYERS MCP & RED Telemetry bridge for Pre-Market (08:45 IST) and
EOD Forensics (16:00 IST) briefings. Strictly zero write/order-mutation tools.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from config.constants import IST

logger = logging.getLogger("engine.ops_telemetry_brief")


def collect_readonly_fyers_ops_snapshot() -> dict[str, Any]:
    """Assemble read-only host RAM, RED queue telemetry, Fyers MCP telemetry, and Graduation progress."""
    snapshot: dict[str, Any] = {
        "captured_at": datetime.now(IST).isoformat(),
        "read_only": True,
    }
    try:
        from config.runtime_profile import get_memory_pressure_snapshot

        snapshot["memory_pressure"] = get_memory_pressure_snapshot()
    except Exception as exc_mem:
        logger.debug("[OpsBrief] Memory snapshot unavailable: %s", exc_mem)
        snapshot["memory_pressure"] = {}

    try:
        from engine.observability import get_registry

        reg = get_registry()
        red = reg.get_red_metrics_report(window_seconds=900.0)
        red_session = reg.get_red_metrics_report(window_seconds=25200.0)
        slo = reg.get_slo_report(window_seconds=None)
        snapshot["queues_observed"] = len(red.get("queues") or {})
        snapshot["queue_age_alerts"] = list(red.get("queue_age_alerts") or [])
        snapshot["red_status"] = str(red.get("overall_status") or "HEALTHY")
        snapshot["red_by_journey"] = dict(red.get("by_journey") or {})
        snapshot["red_session_by_journey"] = dict(red_session.get("by_journey") or {})
        snapshot["slo_report"] = {
            "overall_status": slo.get("overall_status", "OK"),
            "uptime_seconds": slo.get("uptime_seconds"),
            "journeys": dict(slo.get("journeys") or {}),
        }
        oc_session = snapshot["red_session_by_journey"].get("options_chain") or {}
        oc_slo = snapshot["slo_report"]["journeys"].get("options_chain") or {}
        snapshot["options_chain_p99_ms"] = (
            oc_slo.get("p99_latency_ms")
            if oc_slo.get("p99_latency_ms") is not None
            else oc_session.get("p99_ms")
        )
    except Exception as exc_red:
        logger.debug("[OpsBrief] RED metrics unavailable: %s", exc_red)
        snapshot["queues_observed"] = 0
        snapshot["queue_age_alerts"] = []
        snapshot["red_status"] = "UNAVAILABLE"
        snapshot["red_by_journey"] = {}
        snapshot["red_session_by_journey"] = {}
        snapshot["slo_report"] = {}
        snapshot["options_chain_p99_ms"] = None

    try:
        from agent.tools import build_registry
        from web.mcp import MCPServer

        mcp_srv = MCPServer(registry=build_registry())
        snapshot["fyers_mcp_telemetry"] = mcp_srv.read_resource("chanakya://fyers/telemetry")
    except Exception as exc_mcp:
        logger.debug("[OpsBrief] Read-only FYERS MCP telemetry note: %s", exc_mcp)
        snapshot["fyers_mcp_telemetry"] = {}

    try:
        from engine.graduation_gate import evaluate_live_graduation_scorecard

        card = evaluate_live_graduation_scorecard(verify_live_sebi_preflight=False)
        by_id = {c.check_id: c for c in card.checks}
        tco_det = (
            (by_id.get("execution_tco_slippage_parity") or {}).details
            if by_id.get("execution_tco_slippage_parity")
            else {}
        )
        snapshot["graduation"] = {
            "tco_trades": int(tco_det.get("trade_count", 0)),
            "tco_required": int(tco_det.get("required_trades", 30)),
            "avg_slippage_bps": float(tco_det.get("avg_slippage_bps", 0.0)),
            "avg_total_tco_bps": float(tco_det.get("avg_total_tco_bps", 0.0)),
            "can_unlock_live_options": bool(card.can_unlock_live_options),
            "zero_futures_policy_active": bool(card.zero_futures_policy_active),
        }
    except Exception as exc_grad:
        logger.debug("[OpsBrief] Graduation scorecard note: %s", exc_grad)
        snapshot["graduation"] = {}

    try:
        from engine.cusum_watchdog import get_cusum_watchdog

        wd = get_cusum_watchdog()
        wd.ingest_execution_tco_logs(limit=100)
        snapshot["cusum_drift"] = wd.get_status_report()
    except Exception as exc_cusum:
        logger.debug("[OpsBrief] CUSUM watchdog snapshot note: %s", exc_cusum)
        snapshot["cusum_drift"] = {}

    return snapshot


def format_premarket_ops_appendix(snapshot: dict[str, Any] | None = None) -> str:
    """Render concise HTML/text telemetry appendix for 08:45/09:10 IST pre-market brief."""
    snap = snapshot if snapshot is not None else collect_readonly_fyers_ops_snapshot()
    mem = snap.get("memory_pressure") or {}
    grad = snap.get("graduation") or {}
    rss = int(round(float(mem.get("process_rss_mb") or mem.get("rss_mb") or 0.0)))
    ram_pct = float(mem.get("system_ram_pct") or mem.get("system_used_pct") or 0.0)
    tco_n = int(grad.get("tco_trades", 0))
    tco_req = int(grad.get("tco_required", 30))
    q_cnt = int(snap.get("queues_observed", 0))
    q_al = len(snap.get("queue_age_alerts") or [])
    cusum = snap.get("cusum_drift") or {}
    cusum_st = str(cusum.get("overall_state") or "NORMAL")
    return (
        "\n\n📡 <b>Read-Only FYERS MCP & Ops Telemetry</b>\n"
        f"• Host RAM: <code>{rss} MB RSS</code> ({ram_pct:.1f}% sys)\n"
        f"• Burn-In TCO: <code>{tco_n}/{tco_req}</code> | RED Queues: <code>{q_cnt}</code> ({q_al} alerts)\n"
        f"• CUSUM Drift: <code>{cusum_st}</code> ({int(cusum.get('alarmed_count', 0))} alarms) | Guardrails: <code>ZERO_FUTURES={'ON' if grad.get('zero_futures_policy_active', True) else 'OFF'}</code>"
    )


def format_eod_ops_appendix(snapshot: dict[str, Any] | None = None) -> str:
    """Render concise HTML telemetry & TCO forensics footer for 16:00 IST EOD scorecard."""
    snap = snapshot if snapshot is not None else collect_readonly_fyers_ops_snapshot()
    grad = snap.get("graduation") or {}
    mem = snap.get("memory_pressure") or {}
    cusum = snap.get("cusum_drift") or {}
    oc_p99 = snap.get("options_chain_p99_ms")
    oc_part = f" | OC p99 <code>{float(oc_p99):.0f}ms</code>" if oc_p99 is not None else ""
    return (
        f"🛡️ <b>Burn-In Forensics (Read-Only Telemetry):</b> "
        f"TCO <code>{int(grad.get('tco_trades', 0))}/{int(grad.get('tco_required', 30))}</code> | "
        f"Avg Slip <code>{float(grad.get('avg_slippage_bps', 0.0)):.1f} bps</code> | "
        f"Avg TCO <code>{float(grad.get('avg_total_tco_bps', 0.0)):.1f} bps</code> | "
        f"RSS <code>{int(round(float(mem.get('process_rss_mb') or mem.get('rss_mb') or 0.0)))} MB</code>{oc_part} | "
        f"CUSUM <code>{cusum.get('overall_state', 'NORMAL')}</code> | "
        f"Queue Alerts <code>{len(snap.get('queue_age_alerts') or [])}</code>"
    )
