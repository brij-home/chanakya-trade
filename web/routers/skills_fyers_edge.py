"""
web/routers/skills_fyers_edge.py
────────────────────────────────
Fyers Prime, IV Surface & Causal F&O Edge Parity OpenClaw skills router.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from fastapi import APIRouter

router = APIRouter()


@router.post("/fyers_focus_shortlist")
async def skill_fyers_focus_shortlist(req: Optional[dict[str, Any]] = None):
    """Mission-partitioned Fyers Screener v3 F&O Focus Shortlist."""
    from market.fyers_screener_funnel import (
        get_fyers_focus_targets,
        get_fyers_screener_focus_snapshot,
    )

    body = req or {}
    bucket = str(body.get("bucket") or "intraday_movers")
    top_n = max(1, min(50, int(body.get("top_n", 25))))
    force_refresh = bool(body.get("force_refresh", False))
    snap = await asyncio.to_thread(
        get_fyers_screener_focus_snapshot, force_refresh=force_refresh, include_eod=True
    )
    selected = await asyncio.to_thread(get_fyers_focus_targets, bucket, top_n=top_n)
    details = [snap.candidates[s].to_dict() for s in selected if s in snap.candidates]
    return {
        "status": "ok" if snap.provenance != "UNAVAILABLE" else "unavailable",
        "data": {
            "provenance": snap.provenance,
            "as_of": snap.as_of,
            "bucket": bucket,
            "count": len(selected),
            "symbols": selected,
            "details": details,
        },
    }


@router.post("/fyers_telemetry")
async def skill_fyers_telemetry():
    """Fyers Prime RateGate budgets, WebSocket slots, and 50-level TBT allocation."""
    from brokers.session import get_data_broker
    from market.fyers_rate_gate import get_fyers_rate_gate
    from market.fyers_tbt_manager import fyers_tbt_manager
    from market.ws_subscription_manager import get_ws_subscription_manager

    try:
        brk = get_data_broker()
    except Exception:
        brk = None
    cap = (
        await asyncio.to_thread(brk.get_fyers_capability_status)
        if brk and hasattr(brk, "get_fyers_capability_status")
        else {"status": "UNAVAILABLE", "authenticated": False}
    )
    return {
        "status": "ok",
        "data": {
            "capabilities": cap,
            "rate_gate": get_fyers_rate_gate().get_diagnostics(),
            "ws_subscriptions": get_ws_subscription_manager().get_diagnostics(),
            "tbt_slots": fyers_tbt_manager.get_active_slots_status(),
        },
    }


@router.post("/fyers_killswitch_status")
async def skill_fyers_killswitch_status():
    """Read-only check of Fyers account kill-switch status, open positions, and pending orders."""
    from brokers.session import get_execution_broker

    try:
        brk = get_execution_broker()
    except Exception as exc:
        return {"status": "unavailable", "data": {"status": "UNAVAILABLE", "message": str(exc)}}
    if brk and hasattr(brk, "get_killswitch_status"):
        res = await asyncio.to_thread(brk.get_killswitch_status)
        return {"status": "ok", "data": res}
    return {
        "status": "unavailable",
        "data": {"status": "UNAVAILABLE", "message": "Killswitch status unsupported"},
    }


@router.post("/fyers_smart_orders")
async def skill_fyers_smart_orders(req: Optional[dict[str, Any]] = None):
    """Read-only audit of Fyers Smart Orderbook (Step, Limit, Peg, Trail, SIP)."""
    from brokers.session import get_execution_broker

    body = req or {}
    try:
        brk = get_execution_broker()
    except Exception as exc:
        return {
            "status": "unavailable",
            "data": {"status": "UNAVAILABLE", "message": str(exc), "orders": []},
        }
    if brk and hasattr(brk, "get_smart_orders"):
        flt: dict[str, Any] = {
            "page_no": int(body.get("page_no", 1)),
            "page_size": max(1, min(100, int(body.get("page_size", 25)))),
        }
        if body.get("search"):
            flt["search"] = str(body["search"]).strip()
        res = await asyncio.to_thread(brk.get_smart_orders, filters=flt)
        return {"status": res.get("status", "ok"), "data": res}
    return {"status": "unavailable", "data": {"status": "UNAVAILABLE", "orders": []}}


@router.post("/fyers_tx_audit")
async def skill_fyers_tx_audit(req: Optional[dict[str, Any]] = None):
    """Read-only Fyers Prime TX_AUX historical order & trade audit lookup (zero mutations)."""
    from engine.fyers_tx_audit import fetch_fyers_tx_audit_snapshot

    body = req or {}
    res = await asyncio.to_thread(
        fetch_fyers_tx_audit_snapshot,
        from_date=str(body.get("from_date") or "").strip(),
        to_date=str(body.get("to_date") or "").strip(),
        symbol=str(body.get("symbol") or "").strip(),
        page_no=max(1, int(body.get("page_no", 1))),
        page_size=max(1, min(200, int(body.get("page_size", 100)))),
    )
    return {"status": res.get("status", "UNAVAILABLE"), "data": res}


@router.post("/iv_surface")
async def skill_iv_surface(req: Optional[dict[str, Any]] = None):
    """As-of option IV surface & VRP strategy envelope from TickWarehouse snapshots."""
    from engine.iv_surface import build_iv_surface_from_warehouse, classify_vrp_strategy_envelope

    body = req or {}
    sym = str(body.get("symbol") or "NIFTY").strip().upper()
    date_str = str(body.get("date_str") or "").strip() or None
    snap = await asyncio.to_thread(
        build_iv_surface_from_warehouse, sym, date_str=date_str, persist=False
    )
    env = classify_vrp_strategy_envelope(snap)
    return {
        "status": "ok" if snap.status == "AVAILABLE" else "unavailable",
        "data": {
            "surface": snap.to_dict() if hasattr(snap, "to_dict") else snap,
            "vrp_envelope": env,
        },
    }


@router.post("/fno_edge_brief")
async def skill_fno_edge_brief(req: Optional[dict[str, Any]] = None):
    """Causal multi-layer F&O desk confluence brief (Screener v3 + TBT/L2 + IV/VRP + Regime)."""
    from engine.fno_edge_synthesis import synthesize_fno_desk_edge

    body = req or {}
    raw_syms = body.get("symbols")
    sym_list = [str(s).strip() for s in raw_syms] if isinstance(raw_syms, list) else None
    top_n = max(1, min(30, int(body.get("top_n", 10))))
    include_eod = bool(body.get("include_eod_screener", False))
    brief = await asyncio.to_thread(
        synthesize_fno_desk_edge,
        symbols=sym_list,
        top_n=top_n,
        include_eod_screener=include_eod,
    )
    return {"status": "ok", "data": brief}


@router.post("/deployment_qualification")
async def skill_deployment_qualification():
    """Runtime code revision, policy version, and effective-dated venue qualification matrix."""
    from market.deployment_qualification import get_deployment_qualification_snapshot

    snap = await asyncio.to_thread(get_deployment_qualification_snapshot)
    return {"status": "ok", "data": snap}


@router.post("/event_risk_shield")
async def skill_event_risk_shield(req: Optional[dict[str, Any]] = None):
    """Official-exchange F&O ban/MWPL tier, settlement quarantine, Participant OI, and RBI/NSE shield."""
    from engine.event_risk_shield import get_market_event_shield_overview

    body = req or {}
    raw_syms = body.get("symbols")
    sym_list = [str(s).strip() for s in raw_syms] if isinstance(raw_syms, list) else None
    include_net = bool(body.get("include_network_calendar", False))
    res = await asyncio.to_thread(
        get_market_event_shield_overview,
        symbols=sym_list,
        include_network_calendar=include_net,
    )
    return {"status": "ok", "data": res}


@router.post("/feed_watchdog")
async def skill_feed_watchdog(req: Optional[dict[str, Any]] = None):
    """Compare Fyers Primary vs authenticated standby broker for outage/divergence detection."""
    from market.feed_watchdog import check_feed_watchdog

    body = req or {}
    raw_inst = body.get("instruments")
    inst_list = [str(s).strip() for s in raw_inst] if isinstance(raw_inst, list) else None
    bps = float(body.get("divergence_bps_threshold", 25.0))
    res = await asyncio.to_thread(
        check_feed_watchdog,
        instruments=inst_list,
        divergence_bps_threshold=bps,
    )
    return {"status": "ok", "data": res}
