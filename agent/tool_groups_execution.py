"""Smart Orders, GTT, IV Surface, FnO Edge, Watchdog & Graduation tool registrations."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

import brokers.session as _bs

if TYPE_CHECKING:
    from agent.tools import ToolRegistry

logger = logging.getLogger("agent.tools.execution")


def register_execution_tools(reg: "ToolRegistry") -> None:
    """Register Fyers smart/GTT orders, IV surface, edge brief, TCO, and graduation tools."""

    def _safe_exec_broker():
        try:
            return _bs.get_execution_broker()
        except Exception:
            return None

    def _get_fyers_smart_orders(
        flowtype: Optional[list[int]] = None,
        exchange: Optional[list[str]] = None,
        search: str = "",
        page_no: int = 1,
        page_size: int = 25,
    ) -> dict:
        brk = _safe_exec_broker()
        if not brk or not hasattr(brk, "get_smart_orders"):
            return {
                "status": "UNAVAILABLE",
                "message": "Execution broker does not support smart orderbook lookup",
                "orders": [],
            }
        flt: dict[str, Any] = {
            "page_no": int(page_no),
            "page_size": max(1, min(100, int(page_size))),
        }
        if flowtype:
            flt["flowtype"] = [int(x) for x in flowtype]
        if exchange:
            flt["exchange"] = [str(x).upper() for x in exchange]
        if search:
            flt["search"] = str(search).strip()
        return brk.get_smart_orders(filters=flt)

    reg.register(
        name="get_fyers_smart_orders",
        description="Read-only audit of FYERS Smart Orderbook (Step, Limit, Peg, Trail, SIP orders) with optional filters.",
        parameters={
            "type": "object",
            "properties": {
                "flowtype": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "3=Step, 4=Limit, 5=Peg, 6=Trail, 7=SIP",
                },
                "exchange": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "NSE, BSE, MCX",
                },
                "search": {"type": "string", "default": ""},
                "page_no": {"type": "integer", "default": 1},
                "page_size": {"type": "integer", "default": 25},
            },
        },
        fn=_get_fyers_smart_orders,
    )

    def _get_fyers_tx_audit(
        from_date: str = "",
        to_date: str = "",
        symbol: str = "",
        page_no: int = 1,
        page_size: int = 100,
    ) -> dict:
        from engine.fyers_tx_audit import fetch_fyers_tx_audit_snapshot

        return fetch_fyers_tx_audit_snapshot(
            from_date=str(from_date or "").strip(),
            to_date=str(to_date or "").strip(),
            symbol=str(symbol or "").strip(),
            page_no=max(1, int(page_no)),
            page_size=max(1, min(200, int(page_size))),
        )

    reg.register(
        name="get_fyers_tx_audit",
        description="Read-only Fyers Prime TX_AUX historical order and trade execution audit lookup (zero mutations).",
        parameters={
            "type": "object",
            "properties": {
                "from_date": {"type": "string", "default": ""},
                "to_date": {"type": "string", "default": ""},
                "symbol": {"type": "string", "default": ""},
                "page_no": {"type": "integer", "default": 1},
                "page_size": {"type": "integer", "default": 100},
            },
        },
        fn=_get_fyers_tx_audit,
    )

    def _get_fyers_gtt_orders() -> dict:
        brk = _safe_exec_broker()
        if brk and hasattr(brk, "get_gtt_orders"):
            return {"status": "ok", "orders": brk.get_gtt_orders()}
        return {
            "status": "UNAVAILABLE",
            "message": "Execution broker does not support GTT audit",
            "orders": [],
        }

    reg.register(
        name="get_fyers_gtt_orders",
        description="Read-only audit of server-side GTT orders held on FYERS.",
        parameters={"type": "object", "properties": {}},
        fn=_get_fyers_gtt_orders,
    )

    def _get_fyers_smartexit_triggers() -> dict:
        brk = _safe_exec_broker()
        if brk and hasattr(brk, "get_smartexit_triggers"):
            return {"status": "ok", "triggers": brk.get_smartexit_triggers()}
        return {
            "status": "UNAVAILABLE",
            "message": "Execution broker does not support smart exit audit",
            "triggers": [],
        }

    reg.register(
        name="get_fyers_smartexit_triggers",
        description="Read-only audit of active server-side FYERS Smart Exit triggers.",
        parameters={"type": "object", "properties": {}},
        fn=_get_fyers_smartexit_triggers,
    )

    def _get_deployment_qualification() -> dict:
        from market.deployment_qualification import get_deployment_qualification_snapshot

        return get_deployment_qualification_snapshot()

    reg.register(
        name="get_deployment_qualification",
        description="Inspect runtime code provenance, policy version, and effective-dated broker/venue/order-type qualification matrix.",
        parameters={"type": "object", "properties": {}},
        fn=_get_deployment_qualification,
    )

    def _get_iv_surface_snapshot(symbol: str = "NIFTY", date_str: str = "") -> dict:
        from engine.iv_surface import (
            build_iv_surface_from_warehouse,
            classify_vrp_strategy_envelope,
        )

        snap = build_iv_surface_from_warehouse(
            symbol,
            date_str=date_str or None,
            persist=False,
        )
        env = classify_vrp_strategy_envelope(snap)
        return {
            "surface": snap.to_dict() if hasattr(snap, "to_dict") else snap,
            "vrp_envelope": env,
        }

    reg.register(
        name="get_iv_surface_snapshot",
        description=(
            "Build an honest as-of option IV surface & VRP strategy envelope from archived TickWarehouse "
            "snapshots. Fails closed with UNAVAILABLE when empirical option-chain history is absent."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "default": "NIFTY"},
                "date_str": {"type": "string", "description": "Optional YYYY-MM-DD partition"},
            },
        },
        fn=_get_iv_surface_snapshot,
    )

    def _get_fno_desk_edge_brief(
        symbols: Optional[list[str]] = None,
        top_n: int = 10,
        include_eod_screener: bool = False,
    ) -> dict:
        from engine.fno_edge_synthesis import synthesize_fno_desk_edge

        return synthesize_fno_desk_edge(
            symbols=symbols,
            top_n=top_n,
            include_eod_screener=include_eod_screener,
        )

    reg.register(
        name="get_fno_desk_edge_brief",
        description=(
            "Synthesize causal multi-layer F&O desk confluence (Screener v3 + NFO 50-depth TBT / BFO L2 + "
            "as-of IV/VRP envelope + effective-dated session & live VIX regime + active alerts) honoring FNO_ONLY."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbols": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional F&O root symbols (defaults to index options first, then Screener v3 leaders)",
                },
                "top_n": {"type": "integer", "default": 10},
                "include_eod_screener": {"type": "boolean", "default": False},
            },
        },
        fn=_get_fno_desk_edge_brief,
    )

    def _get_event_risk_shield(
        symbols: Optional[list[str]] = None,
        include_network_calendar: bool = False,
    ) -> dict:
        from engine.event_risk_shield import get_market_event_shield_overview

        return get_market_event_shield_overview(
            symbols=symbols,
            include_network_calendar=include_network_calendar,
        )

    reg.register(
        name="get_event_risk_shield",
        description=(
            "Evaluate free official-exchange risk gates Fyers API omits: NSE F&O ban/MWPL tier, "
            "physical-delivery settlement quarantine, confirmed NSE events, RBI calendar, and Participant OI."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbols": {"type": "array", "items": {"type": "string"}},
                "include_network_calendar": {"type": "boolean", "default": False},
            },
        },
        fn=_get_event_risk_shield,
    )

    def _check_feed_watchdog(
        instruments: Optional[list[str]] = None,
        divergence_bps_threshold: float = 25.0,
    ) -> dict:
        from market.feed_watchdog import check_feed_watchdog

        return check_feed_watchdog(
            instruments=instruments,
            divergence_bps_threshold=divergence_bps_threshold,
        )

    reg.register(
        name="check_feed_watchdog",
        description=(
            "Compare primary data broker (Fyers) vs authenticated standby broker on exact instruments "
            "for outage or divergence detection without averaging feeds or switching execution."
        ),
        parameters={
            "type": "object",
            "properties": {
                "instruments": {"type": "array", "items": {"type": "string"}},
                "divergence_bps_threshold": {"type": "number", "default": 25.0},
            },
        },
        fn=_check_feed_watchdog,
    )

    def _get_execution_tco_summary(account_id: str = "", symbol: str = "", limit: int = 50) -> dict:
        from storage.state_db import summarize_execution_tco

        return summarize_execution_tco(
            account_id=account_id.strip() or None,
            symbol=symbol.strip() or None,
            limit=int(limit),
        )

    reg.register(
        name="get_execution_tco_summary",
        description=(
            "Read-only post-trade Execution Implementation Shortfall (IS bps) and Fyers Prime "
            "Total Cost of Ownership (brokerage + STT + statutory charges) audit summary."
        ),
        parameters={
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "default": ""},
                "symbol": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 50},
            },
        },
        fn=_get_execution_tco_summary,
    )

    def _get_telemetry_red_report(window_seconds: float = 900.0) -> dict:
        from engine.observability import get_registry

        obs = get_registry()
        return {
            "red": obs.get_red_metrics_report(window_seconds=float(window_seconds)),
            "slos": obs.get_slo_report(window_seconds=float(window_seconds)),
            "readiness": obs.get_readiness(),
        }

    reg.register(
        name="get_telemetry_red_report",
        description=(
            "Inspect per-journey and per-provider RED telemetry (rate, errors, p50/p95/p99 latency), "
            "queue-age saturation alerts, SLO error budgets, and readiness checks."
        ),
        parameters={
            "type": "object",
            "properties": {
                "window_seconds": {"type": "number", "default": 900.0},
            },
        },
        fn=_get_telemetry_red_report,
    )

    def _get_portfolio_sleeve_allocation(
        total_capital_inr: float = 500_000.0, is_expiry_day: bool = False
    ) -> dict:
        from alpha.portfolio_allocator import build_live_portfolio_allocation_snapshot

        return build_live_portfolio_allocation_snapshot(
            total_capital_inr=float(total_capital_inr),
            is_expiry_day=bool(is_expiry_day),
        )

    reg.register(
        name="get_portfolio_sleeve_allocation",
        description=(
            "Inspect deterministic multi-sleeve capital budgets, regime heat scalars, "
            "ZERO_FUTURES_POLICY blocks, and dynamic high-water MTM profit-lock status (read-only)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "total_capital_inr": {"type": "number", "default": 500000.0},
                "is_expiry_day": {"type": "boolean", "default": False},
            },
        },
        fn=_get_portfolio_sleeve_allocation,
    )

    def _get_live_graduation_scorecard(account_id: str = "", min_shadow_trades: int = 30) -> dict:
        from engine.graduation_gate import evaluate_live_graduation_scorecard

        return evaluate_live_graduation_scorecard(
            account_id=account_id.strip() or None,
            min_shadow_trades=int(min_shadow_trades),
        ).to_dict()

    reg.register(
        name="get_live_graduation_scorecard",
        description=(
            "Read-only Paper-to-Live graduation scorecard auditing OMS WAL integrity, reconciliation, "
            "Fyers Prime TCO slippage parity, SEBI algo preflight, and RED queue-age health."
        ),
        parameters={
            "type": "object",
            "properties": {
                "account_id": {"type": "string", "default": ""},
                "min_shadow_trades": {"type": "integer", "default": 30},
            },
        },
        fn=_get_live_graduation_scorecard,
    )
