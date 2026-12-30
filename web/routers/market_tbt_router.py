"""
web/routers/market_tbt_router.py
───────────────────────────────
Sub-router extracted from web/routers/market_data.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from market.instruments import canonical_symbol

logger = logging.getLogger("chanakya.web.routers.market_data")
router = APIRouter(tags=["Market Intelligence", "Market Data"])


@router.get("/api/fyers/margin-check", tags=["Fyers Advanced", "Risk & Sizing"])
async def get_fyers_margin_check_endpoint(
    symbol: str,
    qty: int = 1,
    side: str = "BUY",
    product_type: str = "INTRADAY",
    price: Optional[float] = None,
):
    """
    Pre-flight margin calculation and net transaction charges estimation.
    Queries official Fyers Multi-Order Margin API and SEBI statutory rates.
    """
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if not brk or not hasattr(brk, "check_order_margin"):
        return {
            "status": "error",
            "error": "Execution broker does not support pre-flight margin checks",
        }

    order_payload = [
        {
            "symbol": symbol,
            "qty": qty,
            "side": side,
            "product_type": product_type,
            "price": price or 0.0,
        }
    ]
    res = await asyncio.to_thread(brk.check_order_margin, order_payload)
    return res


@router.post("/api/fyers/margin-check", tags=["Fyers Advanced", "Risk & Sizing"])
@router.post("/skills/fyers/margin-check", tags=["Fyers Advanced", "Risk & Sizing"])
async def post_fyers_margin_check_endpoint(req: dict[str, Any]):
    """
    Pre-flight multi-order margin calculation and net transaction charges estimation.
    """
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if not brk or not hasattr(brk, "check_order_margin"):
        return {
            "status": "error",
            "error": "Execution broker does not support pre-flight margin checks",
        }

    orders = req.get("orders", [])
    if not orders and "symbol" in req:
        orders = [req]

    res = await asyncio.to_thread(brk.check_order_margin, orders)
    return res


# ── Fyers Institutional 50-Level Depth (TBT) Endpoints ───────────


@router.get("/api/fyers/tbt-depth/{symbol}", tags=["Fyers 50-Depth TBT"])
async def get_fyers_50_depth_endpoint(symbol: str):
    """
    Retrieve real-time 50-level Depth of Market (DOM) from Fyers TBT feed.
    Includes OBI-50, resting iceberg walls, and density score.
    """
    from config.runtime_profile import is_broker_ws_delegated_to_compute
    from engine.compute_telemetry import (
        enqueue_compute_command_if_delegated,
        get_bridged_tbt_depth,
    )
    from market.fyers_tbt_manager import fyers_tbt_manager

    from config.constants import BSE_INDEX_OPTION_ROOTS, FNO_INDEX_ROOTS

    _raw_up = str(symbol or "").strip().upper()
    _clean_tbt = _raw_up.split(":")[-1].strip()
    if _raw_up.startswith(("BSE:", "BFO:")) or _clean_tbt in BSE_INDEX_OPTION_ROOTS:
        return {
            "status": "ok",
            "data": {
                "symbol": _clean_tbt,
                "status": "UNSUPPORTED_EXCHANGE",
                "fallback_depth": "WS_DEPTH_5",
                "message": "Fyers 50-depth TBT supports NSE/NFO only; use 5-level WS depth for BSE/BFO.",
                "bids": [],
                "asks": [],
                "bid_walls": [],
                "ask_walls": [],
            },
        }
    if is_broker_ws_delegated_to_compute():
        bridged = await asyncio.to_thread(get_bridged_tbt_depth, symbol)
        if bridged:
            return {"status": "ok", "data": bridged}
        if _clean_tbt not in FNO_INDEX_ROOTS:
            await asyncio.to_thread(
                enqueue_compute_command_if_delegated, "tbt_subscribe", {"symbols": [symbol]}
            )
        data = await asyncio.to_thread(fyers_tbt_manager.get_50_depth, symbol)
        return {"status": "ok", "data": data}
    # Auto-subscribe so subsequent queries stay warm
    fyers_tbt_manager.subscribe([symbol])
    data = await asyncio.to_thread(fyers_tbt_manager.get_50_depth, symbol)
    return {"status": "ok", "data": data}


@router.post("/api/fyers/tbt-audit", tags=["Fyers 50-Depth TBT"])
@router.post("/skills/fyers/tbt-audit", tags=["Fyers 50-Depth TBT"])
async def post_fyers_tbt_audit_endpoint(req: dict[str, Any]):
    """
    Tier 2 Institutional Gatekeeper:
    Audits candidate setup order book conviction, resting walls, and slippage.
    """
    from market.fyers_tbt_manager import fyers_tbt_manager

    symbol = req.get("symbol", "")
    if not symbol:
        return {"status": "error", "error": "Symbol is required"}
    side = req.get("side", "BUY")
    lot_size = int(req.get("lot_size", 65))

    audit = await asyncio.to_thread(
        fyers_tbt_manager.audit_candidate_depth, symbol, side=side, lot_size=lot_size
    )
    return {"status": "ok", "audit": audit}


@router.post("/api/fyers/tbt-subscribe", tags=["Fyers 50-Depth TBT"])
async def post_fyers_tbt_subscribe_endpoint(req: dict[str, Any]):
    """Dynamically register active symbol for 50-depth streaming."""
    from engine.compute_telemetry import enqueue_compute_command_if_delegated
    from market.fyers_tbt_manager import fyers_tbt_manager

    symbols = req.get("symbols", [])
    if isinstance(symbols, str):
        symbols = [symbols]
    if "symbol" in req and req["symbol"] not in symbols:
        symbols.append(req["symbol"])

    if await asyncio.to_thread(
        enqueue_compute_command_if_delegated, "tbt_subscribe", {"symbols": symbols}
    ):
        return {"status": "ok", "subscribed": symbols, "delegated_to_compute": True}

    await asyncio.to_thread(fyers_tbt_manager.subscribe, symbols)
    return {"status": "ok", "subscribed": symbols}


@router.get("/api/fyers/tbt-status", tags=["Fyers 50-Depth TBT"])
async def get_fyers_tbt_status_endpoint():
    """Returns real-time 15-slot allocation and status of Fyers TBT depth engine."""
    from config.runtime_profile import is_broker_ws_delegated_to_compute
    from market.fyers_tbt_manager import fyers_tbt_manager

    if is_broker_ws_delegated_to_compute():
        from engine.compute_telemetry import get_bridged_tbt_status

        bridged = await asyncio.to_thread(get_bridged_tbt_status)
        if bridged:
            return {"status": "ok", "data": bridged, "telemetry_source": "SPLIT_COMPUTE"}

    status = await asyncio.to_thread(fyers_tbt_manager.get_active_slots_status)
    return {"status": "ok", "data": status}


@router.post("/api/fyers/tbt-evict", tags=["Fyers 50-Depth TBT"])
async def post_fyers_tbt_evict_endpoint(
    req: Optional[dict[str, Any]] = None,
    symbol: Optional[str] = None,
    cooldown_seconds: float = 60.0,
):
    """
    Manually evict a symbol/strike from 15-slot TBT market depth.
    Unsubscribes from WebSocket and applies an eviction cooldown.
    """
    from engine.compute_telemetry import enqueue_compute_command_if_delegated
    from market.fyers_tbt_manager import fyers_tbt_manager

    target = symbol or (req.get("symbol") if req else None) or ""
    if not target:
        raise HTTPException(status_code=400, detail="Symbol is required for eviction")

    cd = float(
        req.get("cooldown_seconds") if req and "cooldown_seconds" in req else cooldown_seconds
    )
    if await asyncio.to_thread(
        enqueue_compute_command_if_delegated,
        "tbt_evict",
        {"symbol": target, "cooldown_seconds": cd},
    ):
        return {"status": "ok", "evicted": target, "delegated_to_compute": True}

    res = await asyncio.to_thread(fyers_tbt_manager.evict_symbol, target, cooldown_sec=cd)
    return res


@router.post("/api/fyers/tbt-clear-cooldowns", tags=["Fyers 50-Depth TBT"])
async def post_fyers_tbt_clear_cooldowns_endpoint(req: Optional[dict[str, Any]] = None):
    """
    Manually clear all eviction cooldowns (or for a specific symbol) to instantly liberate slots.
    """
    from engine.compute_telemetry import enqueue_compute_command_if_delegated
    from market.fyers_tbt_manager import fyers_tbt_manager

    target = (req.get("symbol") if req else None) or None
    if await asyncio.to_thread(
        enqueue_compute_command_if_delegated, "tbt_clear_cooldowns", {"symbol": target}
    ):
        return {"status": "ok", "cleared": target or "ALL", "delegated_to_compute": True}

    res = await asyncio.to_thread(fyers_tbt_manager.clear_eviction_cooldowns, symbol=target)
    return res


@router.post("/api/fyers/tbt-rebalance", tags=["Fyers 50-Depth TBT"])
async def post_fyers_tbt_rebalance_endpoint(req: Optional[dict[str, Any]] = None):
    """Manually rebalance the 15-slot TBT grid and cleanse stale scouts."""
    from engine.compute_telemetry import enqueue_compute_command_if_delegated
    from market.fyers_tbt_manager import fyers_tbt_manager

    session = req.get("session") if req else None
    if await asyncio.to_thread(
        enqueue_compute_command_if_delegated, "tbt_rebalance", {"session": session}
    ):
        return {"status": "ok", "delegated_to_compute": True}

    res = await asyncio.to_thread(fyers_tbt_manager.rebalance_grid_now, session=session)
    return res


@router.post("/api/fyers/tbt-focus", tags=["Fyers 50-Depth TBT"])
async def post_fyers_tbt_focus_endpoint(req: dict[str, Any]):
    """Set primary focus index for TBT depth ('NIFTY', 'BANKNIFTY', 'SENSEX', or null/balanced)."""
    from engine.compute_telemetry import (
        enqueue_compute_command_if_delegated,
        get_bridged_tbt_status,
    )
    from market.fyers_tbt_manager import fyers_tbt_manager

    focus = req.get("focus") or req.get("index") or None
    if await asyncio.to_thread(enqueue_compute_command_if_delegated, "tbt_focus", {"focus": focus}):
        status = await asyncio.to_thread(get_bridged_tbt_status) or {}
        return {
            "status": "ok",
            "primary_focus": focus,
            "data": status,
            "delegated_to_compute": True,
        }

    await asyncio.to_thread(fyers_tbt_manager.set_primary_focus, index_name=focus)
    status = await asyncio.to_thread(fyers_tbt_manager.get_active_slots_status)
    return {"status": "ok", "primary_focus": focus, "data": status}


@router.get("/api/fyers/rate-gate-status", tags=["Fyers Prime Rate Gate"])
async def get_fyers_rate_gate_status_endpoint():
    """Returns real-time Fyers sliding-window rate limit consumption (merged Control+Compute)."""
    from config.runtime_profile import get_process_role
    from market.fyers_rate_gate import get_fyers_rate_gate

    diag = get_fyers_rate_gate().get_diagnostics()
    if get_process_role() == "control":
        try:
            from engine.compute_telemetry import (
                merge_rate_gate_diagnostics,
                read_fresh_compute_telemetry,
            )

            comp = await asyncio.to_thread(read_fresh_compute_telemetry)
            if isinstance(comp, dict) and comp.get("rate_gate"):
                diag = merge_rate_gate_diagnostics(diag, comp.get("rate_gate"))
        except Exception as e_rg:
            logger.debug("[RateGateStatus] Compute telemetry merge skipped: %s", e_rg)
    return {"status": "ok", "data": diag}


@router.get("/api/market/symbol/search", tags=["Symbol Master"])
async def search_symbols_endpoint(q: str, limit: int = 10):
    """Fast token-free symbol search across public Fyers master."""
    from market.symbol_master import get_symbol_master

    sm = get_symbol_master()
    res = await asyncio.to_thread(sm.search_symbols, q, limit=limit)
    return {"status": "ok", "query": q, "count": len(res), "data": res}


@router.get("/api/market/symbol/info", tags=["Symbol Master"])
async def get_symbol_info_endpoint(symbol: str):
    """Returns lot size, tick size, and validity for a symbol."""
    from market.symbol_master import get_symbol_master

    sm = get_symbol_master()
    info = await asyncio.to_thread(sm.get_symbol_info, symbol)
    return {"status": "ok", "symbol": symbol, "data": info}


@router.get("/api/indices/regime", tags=["Index Adaptive Intelligence"])
@router.get("/api/indices/regime/{symbol}", tags=["Index Adaptive Intelligence"])
async def get_index_adaptive_regime_endpoint(symbol: Optional[str] = "NIFTY"):
    """
    Eagle Eye, Tiger Stalking & Sniper Execution Adaptive Regime Engine.
    Evaluates:
      1. Choppiness Index (CHOP) & Wilder's ADX trend strength
      2. Time-of-Day phase (Opening Discovery, Midday Theta Trap, Power Hour)
      3. Higher Timeframe 15m/1h Trend & 20-EMA slope
      4. Heavyweight Locomotive Confluence & Breadth
      5. Tiger Strategy Mandate (MOMENTUM_EXPANSION vs PRESERVE_CAPITAL vs TURTLE_SOUP)
      6. Sniper Blueprint (No-Chase limit, tight OTE bracket, structure SL, 20m time-stop)
    """
    from engine.index_adaptive_regime import evaluate_index_adaptive_regime
    from market.quotes import get_quote
    from market.history import get_ohlcv

    target_sym = (symbol or "NIFTY").upper().strip()
    if target_sym in ("ALL", "MAJOR", "OVERVIEW"):
        symbols = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]
    else:
        symbols = [target_sym]

    def _eval_single(sym: str) -> dict[str, Any]:
        clean = canonical_symbol(sym)
        # Fetch spot quote
        quote_sym = f"NSE:{clean}" if clean != "SENSEX" else "BSE:SENSEX"
        q_map = get_quote([quote_sym])
        spot = float(getattr(q_map.get(quote_sym), "last_price", 0.0) or 0.0)
        # Fetch 5m intraday OHLCV
        df_5m = None
        try:
            df_5m = get_ohlcv(clean, days=5, timeframe="5m")
        except Exception as e_suppressed:
            logger.debug(
                f"[web.routers.market_data] Non-fatal exception suppressed: {e_suppressed}"
            )

        decision = evaluate_index_adaptive_regime(
            underlying=clean,
            spot=spot,
            ohlcv_5m=df_5m,
        )
        return decision.to_dict()

    results = {}
    for s in symbols:
        results[s] = await asyncio.to_thread(_eval_single, s)

    if len(symbols) == 1:
        return {"status": "ok", "symbol": symbols[0], "regime": results[symbols[0]]}
    return {"status": "ok", "regimes": results}


@router.get("/api/levels/daily", tags=["Market Levels"])
async def get_daily_levels_all_endpoint(session_date: Optional[str] = None):
    """
    Returns all pre-computed and persisted daily reference levels (CPR, Camarilla, Classical, Weekly, Gap %)
    for today's session. Sub-millisecond in-memory response.
    """
    from engine.daily_levels import daily_levels_store

    levels_map = await asyncio.to_thread(daily_levels_store.get_all_for_today, session_date)
    return {
        "status": "ok",
        "count": len(levels_map),
        "levels": {sym: dl.to_dict() for sym, dl in levels_map.items()},
    }


@router.get("/api/levels/daily/{symbol}", tags=["Market Levels"])
async def get_daily_levels_symbol_endpoint(symbol: str, session_date: Optional[str] = None):
    """
    Returns institutional daily reference levels for a specific symbol.
    Includes CPR, Camarilla Pivots, Classical Pivots, Weekly High/Low, Pre-Market Gap %,
    and Actionable Execution Blueprint.
    """
    from engine.daily_levels import daily_levels_store

    clean = symbol.upper().strip()
    dl = await asyncio.to_thread(daily_levels_store.get_levels, clean, session_date)
    if not dl:
        raise HTTPException(status_code=404, detail=f"Daily levels not found for {clean}")
    return {"status": "ok", "symbol": clean, "levels": dl.to_dict()}


@router.post("/api/levels/prime", tags=["Market Levels"])
async def prime_daily_levels_endpoint(payload: Optional[dict] = None):
    """
    Primes and persists daily levels on demand for benchmark indices and watchlist symbols.
    """
    from engine.daily_levels import daily_levels_store

    symbols = payload.get("symbols") if isinstance(payload, dict) else None
    results = await asyncio.to_thread(daily_levels_store.prime_universe, symbols)
    return {
        "status": "ok",
        "primed_count": len(results),
        "symbols": list(results.keys()),
    }


@router.get("/api/market/indicators", tags=["Quantitative Indicators"])
@router.get("/api/market/indicators/{symbol}", tags=["Quantitative Indicators"])
async def get_indicator_snapshot_endpoint(
    symbol: Optional[str] = "NIFTY",
    exchange: Optional[str] = "NSE",
    time_horizon: Optional[str] = "INTRADAY",
    force_refresh: bool = False,
):
    """
    Single Source of Truth (SSOT) Institutional Indicator Snapshot Endpoint.
    Aggregates ATR, ADX, ROC, Greeks, PDH/PDL/PDC, CMP, CPR, and Index Futures Volume
    with strict per-field provenance tagging (REAL_LIVE, DEGRADED_CACHED, COMPUTED_ESTIMATE, UNAVAILABLE).
    """
    from engine.indicator_snapshot import get_indicator_snapshot

    clean = (symbol or "NIFTY").upper().strip()
    snap = await asyncio.to_thread(
        get_indicator_snapshot,
        symbol=clean,
        exchange=exchange or "NSE",
        time_horizon=time_horizon or "INTRADAY",
        force_refresh=force_refresh,
    )
    return {
        "status": "ok",
        "symbol": clean,
        "indicators": snap.to_flat_dict(),
        "snapshot": snap.to_dict(),
    }


@router.get("/api/market/depth-radar", tags=["Market Data", "Market Intelligence"])
async def get_depth_radar_endpoint(
    request: Request,
    segment: Optional[str] = "ALL",
    query: Optional[str] = None,
    limit: int = 60,
    allow_rest: bool = False,
):
    """
    Returns real-time L2 Market Depth Radar across curated market universe.
    Includes OBI, micro-price skew, spread friction, depth notional (₹ Cr),
    resting walls, and actionable decision blueprints.
    """
    from config.discovery_policy import get_discovery_policy
    from market.universe_depth_radar import get_universe_depth_radar

    policy = get_discovery_policy()
    rows = await asyncio.to_thread(
        get_universe_depth_radar,
        segment=segment or "ALL",
        query=query,
        limit=min(100, max(10, limit)),
        allow_rest_fallback=allow_rest,
    )
    payload = {
        "status": "ok",
        "segment": segment,
        "discovery_profile": policy.profile,
        "fno_only": policy.fno_only,
        "count": len(rows),
        "data": rows,
    }
    body_bytes = json.dumps(payload, default=str).encode("utf-8")
    etag = f'W/"{hashlib.blake2b(body_bytes, digest_size=8).hexdigest()}"'
    inm = (request.headers.get("if-none-match") or "").strip() if request else ""
    if inm and inm == etag:
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": "no-cache"},
        )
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


@router.get("/api/market/strategic-horizon", tags=["Market Intelligence", "Market Data"])
async def get_strategic_horizon_endpoint(symbol: Optional[str] = "NIFTY"):
    """
    Returns proactive, forward-looking Strategic Horizon battleground synthesis for an index.
    Synthesizes live coordinates, SMT alignment, Locomotive Polarization, option walls,
    and key structural invalidation levels.
    """
    from engine.strategic_horizon import generate_strategic_horizon

    clean = (symbol or "NIFTY").upper().strip()
    report = await asyncio.to_thread(generate_strategic_horizon, clean)
    return {
        "status": "ok",
        "data": report.to_dict(),
    }


@router.get("/api/backtest/smt-benchmark", tags=["Market Intelligence", "Backtesting"])
async def get_smt_benchmark_endpoint(
    symbol: Optional[str] = "NIFTY",
    sibling: Optional[str] = None,
    period: Optional[str] = "1y",
    capital: float = 100000.0,
):
    """
    Returns quantitative backtest benchmark comparing SMT Sweep against
    baseline strategies (Turtle Soup, Donchian, EMA Cross, RSI, Buy & Hold).
    Includes post-October 2024 statutory charges, dual win-rates, and risk-adjusted metrics.
    """
    from engine.smt_benchmark import run_smt_benchmark

    clean_symbol = (symbol or "NIFTY").upper().strip()
    clean_sibling = sibling.upper().strip() if sibling else None
    period_str = (period or "1y").lower().strip()

    benchmark = await asyncio.to_thread(
        run_smt_benchmark,
        symbol=clean_symbol,
        sibling_symbol=clean_sibling,
        period=period_str,
        capital=max(10000.0, capital),
    )
    return {
        "status": "ok",
        "data": benchmark.to_dict(),
    }


@router.get("/api/fyers/smart-orders", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_smart_orders_endpoint(
    search: str = "",
    page_no: int = 1,
    page_size: int = 25,
):
    """Read-only audit of Fyers Smart Orderbook (Step, Limit, Peg, Trail, SIP)."""
    from brokers.session import get_execution_broker

    try:
        brk = get_execution_broker()
    except Exception as exc:
        return {
            "status": "UNAVAILABLE",
            "message": str(exc),
            "orders": [],
        }
    if brk and hasattr(brk, "get_smart_orders"):
        flt: dict[str, Any] = {"page_no": page_no, "page_size": max(1, min(100, page_size))}
        if search.strip():
            flt["search"] = search.strip()
        return await asyncio.to_thread(brk.get_smart_orders, filters=flt)
    return {
        "status": "UNAVAILABLE",
        "message": "Execution broker does not support smart orderbook lookup",
        "orders": [],
    }


@router.get("/api/fyers/tx-audit", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_tx_audit_endpoint(
    from_date: str = "",
    to_date: str = "",
    symbol: str = "",
    page_no: int = 1,
    page_size: int = 100,
):
    """Read-only Fyers Prime TX_AUX historical order & trade audit lookup (zero mutations)."""
    from engine.fyers_tx_audit import fetch_fyers_tx_audit_snapshot

    return await asyncio.to_thread(
        fetch_fyers_tx_audit_snapshot,
        from_date=from_date.strip(),
        to_date=to_date.strip(),
        symbol=symbol.strip(),
        page_no=max(1, page_no),
        page_size=max(1, min(200, page_size)),
    )


@router.get("/api/fyers/qualification", tags=["Fyers Advanced", "Safety"])
async def get_fyers_qualification_endpoint():
    """Return runtime code provenance and effective-dated broker/venue qualification matrix."""
    from market.deployment_qualification import get_deployment_qualification_snapshot

    snap = await asyncio.to_thread(get_deployment_qualification_snapshot)
    return {"status": "ok", "data": snap}


@router.get("/api/fyers/edge-brief", tags=["Fyers Advanced", "Market Intelligence"])
async def get_fyers_edge_brief_endpoint(
    symbols: Optional[str] = None,
    top_n: int = 10,
    include_eod: bool = False,
):
    """Causal multi-layer F&O desk confluence brief (Screener v3 + TBT/L2 + IV/VRP + Regime)."""
    from engine.fno_edge_synthesis import synthesize_fno_desk_edge

    sym_list = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None
    brief = await asyncio.to_thread(
        synthesize_fno_desk_edge,
        symbols=sym_list,
        top_n=max(1, min(30, top_n)),
        include_eod_screener=include_eod,
    )
    return brief


@router.get("/api/market/event-shield", tags=["Market Data", "Safety"])
async def get_market_event_shield_endpoint(
    symbols: Optional[str] = None,
    include_network: bool = False,
):
    """Official-exchange & regulatory risk shield (NSE F&O ban/MWPL, quarantine, Participant OI, RBI/NSE)."""
    from engine.event_risk_shield import get_market_event_shield_overview

    sym_list = [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None
    return await asyncio.to_thread(
        get_market_event_shield_overview,
        symbols=sym_list,
        include_network_calendar=include_network,
    )


@router.get("/api/market/feed-watchdog", tags=["Market Data", "Broker Diagnostics"])
async def get_feed_watchdog_endpoint(
    instruments: Optional[str] = None,
    divergence_bps: float = 25.0,
):
    """Cross-feed outage & reference-price divergence watchdog (never averages or switches execution)."""
    from market.feed_watchdog import check_feed_watchdog

    inst_list = [s.strip() for s in instruments.split(",") if s.strip()] if instruments else None
    return await asyncio.to_thread(
        check_feed_watchdog,
        instruments=inst_list,
        divergence_bps_threshold=divergence_bps,
    )
