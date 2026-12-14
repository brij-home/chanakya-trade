"""
web/routers/market_fyers_router.py
───────────────────────────────
Sub-router extracted from web/routers/market_data.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Request


logger = logging.getLogger("chanakya.web.routers.market_data")
router = APIRouter(tags=["Market Intelligence", "Market Data"])
from web.routers.market_flow_router import _reject_unmanaged_broker_mutation


@router.get("/api/market/fyers/status", tags=["Broker Diagnostics"])
async def get_fyers_status_endpoint():
    """
    Returns Fyers API v3 institutional integration status:
    authentication, profile, funds, websocket connectivity, and role assignment.
    """
    from brokers.session import get_all_brokers, get_data_broker_key, get_execution_broker_key
    from market.websocket import ws_manager

    all_brokers = get_all_brokers()
    fyers = all_brokers.get("fyers")
    if not fyers:
        return {
            "connected": False,
            "error": "Fyers broker not registered or session not active",
        }

    is_auth = False
    profile = {}
    funds = {}
    try:
        is_auth = fyers.is_authenticated()
        if is_auth:
            profile = await asyncio.to_thread(fyers.get_profile)
            funds = await asyncio.to_thread(fyers.get_funds)
    except Exception as e:
        logger.debug("Fyers diagnostics error: %s", e)

    return {
        "connected": True,
        "authenticated": is_auth,
        "roles": {
            "is_data_primary": get_data_broker_key() == "fyers",
            "is_execution_primary": get_execution_broker_key() == "fyers",
        },
        "websocket": {
            "connected": bool(ws_manager.connected),
            "cached_ticks_count": len(ws_manager.get_all_ticks()),
        },
        "profile": {
            "name": getattr(profile, "name", "")
            if hasattr(profile, "name")
            else (profile.get("name", "") if isinstance(profile, dict) else ""),
            "fy_id": getattr(profile, "user_id", "")
            if hasattr(profile, "user_id")
            else (profile.get("fy_id", "") if isinstance(profile, dict) else ""),
            "email": getattr(profile, "email", "")
            if hasattr(profile, "email")
            else (profile.get("email", "") if isinstance(profile, dict) else ""),
        },
        "funds": {
            "available_cash": getattr(funds, "available_cash", 0.0)
            if hasattr(funds, "available_cash")
            else (funds.get("available_cash", 0.0) if isinstance(funds, dict) else 0.0),
            "used_margin": getattr(funds, "used_margin", 0.0)
            if hasattr(funds, "used_margin")
            else (funds.get("used_margin", 0.0) if isinstance(funds, dict) else 0.0),
            "total_balance": getattr(funds, "total_balance", 0.0)
            if hasattr(funds, "total_balance")
            else (funds.get("total_balance", 0.0) if isinstance(funds, dict) else 0.0),
        },
    }


@router.get("/api/flattrade/status", tags=["Flattrade Integration"])
async def get_flattrade_status_endpoint():
    """
    Returns Flattrade Pi Connect institutional integration status:
    authentication, profile, funds, and role assignment.
    """
    from brokers.session import get_all_brokers, get_data_broker_key, get_execution_broker_key

    all_brokers = get_all_brokers()
    flattrade = all_brokers.get("flattrade")
    if not flattrade:
        try:
            from brokers.flattrade import FlattradeAPI
            from brokers.session import register_broker

            b = FlattradeAPI()
            if b.is_authenticated():
                register_broker("flattrade", b)
                flattrade = b
        except Exception as e_reg:
            logger.debug("Flattrade lazy registration error: %s", e_reg)

    if not flattrade:
        return {
            "connected": False,
            "error": "Flattrade broker not registered or session not active",
        }

    is_auth = False
    profile = {}
    funds = {}
    try:
        is_auth = flattrade.is_authenticated()
        if is_auth:
            profile = await asyncio.to_thread(flattrade.get_profile)
            funds = await asyncio.to_thread(flattrade.get_funds)
    except Exception as e:
        logger.debug("Flattrade diagnostics error: %s", e)

    from market.streaming import market_streams

    stream_status = market_streams.status("flattrade")
    ws_sock = getattr(getattr(flattrade, "_ws", None), "sock", None)
    ws_connected = bool(ws_sock and getattr(ws_sock, "connected", False))
    subscriptions = list(getattr(flattrade, "_subscriptions", set()))

    return {
        "connected": True,
        "authenticated": is_auth,
        "roles": {
            "is_data_primary": get_data_broker_key() == "flattrade",
            "is_execution_primary": get_execution_broker_key() == "flattrade",
        },
        "websocket": {
            "connected": ws_connected,
            "state": stream_status.state,
            "subscriptions_count": len(subscriptions),
            "last_event_at": stream_status.last_event_at,
            "dropped_events": stream_status.dropped_events,
            "subscriptions": subscriptions[:50],
        },
        "profile": {
            "name": getattr(profile, "name", "")
            if hasattr(profile, "name")
            else (profile.get("name", "") if isinstance(profile, dict) else ""),
            "user_id": getattr(profile, "user_id", "")
            if hasattr(profile, "user_id")
            else (profile.get("user_id", "") if isinstance(profile, dict) else ""),
            "account_id": getattr(flattrade, "account_id", ""),
            "email": getattr(profile, "email", "")
            if hasattr(profile, "email")
            else (profile.get("email", "") if isinstance(profile, dict) else ""),
        },
        "funds": {
            "available_cash": getattr(funds, "available_cash", 0.0)
            if hasattr(funds, "available_cash")
            else (funds.get("available_cash", 0.0) if isinstance(funds, dict) else 0.0),
            "used_margin": getattr(funds, "used_margin", 0.0)
            if hasattr(funds, "used_margin")
            else (funds.get("used_margin", 0.0) if isinstance(funds, dict) else 0.0),
            "total_balance": getattr(funds, "total_balance", 0.0)
            if hasattr(funds, "total_balance")
            else (funds.get("total_balance", 0.0) if isinstance(funds, dict) else 0.0),
        },
    }


@router.get("/api/fyers/gtt", tags=["Fyers Advanced"])
async def get_fyers_gtt_orders_endpoint():
    """Retrieve active Good-Till-Triggered (GTT) orders held on Fyers servers."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if brk and hasattr(brk, "get_gtt_orders"):
        orders = await asyncio.to_thread(brk.get_gtt_orders)
        return {"status": "ok", "orders": orders}
    return {"status": "error", "error": "Execution broker does not support GTT orders"}


@router.post("/api/fyers/gtt", tags=["Fyers Advanced"])
async def place_fyers_gtt_order_endpoint(req: dict):
    """Block untracked broker-side GTT creation."""
    _reject_unmanaged_broker_mutation("Direct GTT placement")


@router.delete("/api/fyers/gtt/{order_id}", tags=["Fyers Advanced"])
async def cancel_fyers_gtt_order_endpoint(order_id: str):
    """Block GTT cancellation until its protection/entry lifecycle is tracked."""
    _reject_unmanaged_broker_mutation(f"Direct GTT cancellation for {order_id}")


@router.post("/api/fyers/smart-trail", tags=["Fyers Advanced"])
async def place_fyers_smart_trail_endpoint(req: dict):
    """Block broker-specific trailing orders until the OMS tracks their lifecycle."""
    _reject_unmanaged_broker_mutation("Direct smart-trailing order placement")


@router.post("/api/fyers/exit-all", tags=["Fyers Advanced"])
@router.post("/api/fyers/panic-exit", tags=["Fyers Advanced"])
async def fyers_panic_exit_endpoint(req: Optional[dict] = None):
    """Route panic exit through the audited central emergency coordinator."""
    from engine.order_lifecycle import emergency_flatten_all_positions

    segment = req.get("segment") if req else None
    try:
        return await asyncio.to_thread(
            emergency_flatten_all_positions,
            actor="FYERS_ADVANCED_API",
            reason="USER_PANIC_EXIT",
            segment=segment,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.patch("/api/fyers/orders/{order_id}", tags=["Fyers Advanced"])
async def patch_fyers_order_endpoint(order_id: str, req: dict):
    """Modify only orders that already exist in the central OMS ledger."""
    price = float(req["price"]) if "price" in req and req["price"] is not None else None
    qty = int(req["qty"]) if "qty" in req and req["qty"] is not None else None
    trigger_price = (
        float(req["trigger_price"])
        if "trigger_price" in req and req["trigger_price"] is not None
        else None
    )
    order_type = req.get("order_type")
    if order_type is not None:
        raise HTTPException(422, "Changing order type is not supported by the central OMS.")

    from engine.order_lifecycle import modify_order_intent

    try:
        res = await asyncio.to_thread(
            modify_order_intent,
            order_id,
            new_price=price,
            new_quantity=qty,
            new_trigger_price=trigger_price,
            actor="FYERS_ADVANCED_API",
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "status": "ok",
        "order": res.to_dict(),
    }


@router.get("/api/fyers/trades", tags=["Fyers Advanced"])
async def get_fyers_trades_endpoint():
    """Retrieve execution tradebook history for institutional audit."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if brk and hasattr(brk, "get_trade_history"):
        trades = await asyncio.to_thread(brk.get_trade_history)
        return {"status": "ok", "trades": trades}
    return {"status": "error", "error": "Execution broker does not support trade history"}


@router.get("/api/fyers/screener/{screener_id}", tags=["Fyers Advanced"])
@router.get("/api/fyers/screeners/technical", tags=["Fyers Advanced"])
async def get_fyers_screener_endpoint(
    screener_id: Optional[str] = None, screener: Optional[str] = None
):
    """Query Fyers native server-side technical screener (e.g. macd_crossed_above_signal_line)."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    eff_screener = screener or screener_id or "macd_crossed_above_signal_line"
    if brk and hasattr(brk, "get_screener_technical"):
        data = await asyncio.to_thread(brk.get_screener_technical, eff_screener)
        ok = not isinstance(data, dict) or data.get("s", "ok") == "ok"
        return {"status": "ok" if ok else "error", "data": data, "s": "ok" if ok else "error"}
    return {"status": "error", "error": "Data broker does not support Fyers screeners"}


@router.post("/api/fyers/multileg", tags=["Fyers Advanced"])
async def place_fyers_multileg_endpoint(req: dict):
    """Block untracked broker baskets; broker support does not imply atomic fills."""
    _reject_unmanaged_broker_mutation("Direct multi-leg order placement")


@router.get("/api/fyers/alerts", tags=["Fyers Advanced"])
async def get_fyers_alerts_endpoint(archive: int = 0):
    """Retrieve 24x7 server-side exchange price alerts."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    if brk and hasattr(brk, "get_server_alerts"):
        alerts = await asyncio.to_thread(brk.get_server_alerts, archive=archive)
        return {"status": "ok", "alerts": alerts}
    return {"status": "error", "error": "Broker does not support server alerts"}


@router.post("/api/fyers/alerts", tags=["Fyers Advanced"])
async def create_fyers_alert_endpoint(req: dict):
    """Deploy a 24x7 price trigger directly on Fyers exchange infrastructure."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    if not brk or not hasattr(brk, "create_server_alert"):
        return {"status": "error", "error": "Broker does not support server alerts"}

    symbol = req.get("symbol", "")
    name = req.get("name", f"Alert-{symbol}")
    target_price = float(req.get("target_price", 0.0))
    condition = req.get("condition", "GT")
    comparison_type = req.get("comparison_type", "LTP")
    notes = req.get("notes", "")

    res = await asyncio.to_thread(
        brk.create_server_alert,
        symbol=symbol,
        name=name,
        target_price=target_price,
        condition=condition,
        comparison_type=comparison_type,
        notes=notes,
    )
    return {"status": "ok", "response": res}


@router.delete("/api/fyers/alerts/{alert_id}", tags=["Fyers Advanced"])
async def delete_fyers_alert_endpoint(alert_id: str):
    """Delete a server-side price trigger."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    if brk and hasattr(brk, "delete_server_alert"):
        ok = await asyncio.to_thread(brk.delete_server_alert, alert_id)
        return {"status": "ok" if ok else "error", "deleted": ok}
    return {"status": "error", "error": "Broker does not support server alerts"}


@router.get("/api/fyers/screener/candlestick/{pattern}", tags=["Fyers Advanced"])
@router.get("/api/fyers/screeners/candlestick", tags=["Fyers Advanced"])
async def get_fyers_candlestick_screener_endpoint(pattern: Optional[str] = "hammer"):
    """Query native Fyers server-side candlestick pattern recognizer."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    eff_pattern = pattern or "hammer"
    if brk and hasattr(brk, "get_screener_candlestick"):
        data = await asyncio.to_thread(brk.get_screener_candlestick, eff_pattern)
        if isinstance(data, dict):
            s_val = data.get("s", "ok")
            return {"status": "ok" if s_val == "ok" else "error", "s": s_val, "data": data}
        return {"status": "ok", "s": "ok", "data": data}
    return {"status": "error", "error": "Data broker does not support candlestick screeners"}


@router.get("/api/fyers/sector-heatmap", tags=["Fyers Advanced"])
async def get_fyers_sector_heatmap_endpoint():
    """Retrieve real-time Sector Heatmap & Relative Strength Breadth Matrix."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    if brk and hasattr(brk, "get_sector_heatmap"):
        heatmap = await asyncio.to_thread(brk.get_sector_heatmap)
        if heatmap is not None:
            return heatmap
    return {"status": "unavailable", "error": "Data broker does not support sector heatmap"}


@router.post("/api/fyers/positions/attach-legs", tags=["Fyers Advanced"])
async def attach_fyers_position_legs_endpoint(req: dict):
    """Block unattached protection changes until position-to-order linkage exists."""
    _reject_unmanaged_broker_mutation("Direct position bracket modification")


@router.post("/api/fyers/positions/convert", tags=["Fyers Advanced"])
async def convert_fyers_position_endpoint(req: dict):
    """Block account product conversion until account-scoped lifecycle tracking exists."""
    _reject_unmanaged_broker_mutation("Direct position product conversion")


@router.post("/api/fyers/smart-orders/limit", tags=["Fyers Advanced"])
async def place_fyers_smart_limit_endpoint(req: dict):
    """Block broker-hosted orders that cannot be reconciled by the central OMS."""
    _reject_unmanaged_broker_mutation("Direct smart-limit order placement")


@router.post("/api/fyers/smart-orders/step", tags=["Fyers Advanced"])
async def place_fyers_smart_step_endpoint(req: dict):
    """Block broker-hosted accumulation orders until child order tracking exists."""
    _reject_unmanaged_broker_mutation("Direct smart-step order placement")


@router.get("/api/fyers/smart-exit/triggers", tags=["Fyers Advanced"])
async def get_fyers_smartexit_triggers_endpoint():
    """Retrieve active server-side Smart Exit triggers."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if brk and hasattr(brk, "get_smartexit_triggers"):
        triggers = await asyncio.to_thread(brk.get_smartexit_triggers)
        return {"status": "ok", "triggers": triggers}
    return {"status": "error", "error": "Execution broker does not support smart exit triggers"}


@router.post("/api/fyers/smart-exit/triggers", tags=["Fyers Advanced"])
async def create_fyers_smartexit_trigger_endpoint(req: dict):
    """Block unlinked broker-side exit triggers until open positions are tracked."""
    _reject_unmanaged_broker_mutation("Direct smart-exit trigger creation")


# ── Fyers Post-Trade Accounting & Auditing ────────────────────


@router.get("/api/fyers/charges", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_charges_endpoint(
    from_date: str = "",
    to_date: str = "",
    page_size: int = 100,
    page_no: int = 1,
    segment_type: int = 0,
    exchange_type: int = 0,
    report_type: int = 1,
):
    """Query official Fyers charges history for institutional brokerage and statutory fee audit."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if not brk or not hasattr(brk, "get_charges_history"):
        return {"status": "error", "error": "Execution broker does not support charges history"}

    res = await asyncio.to_thread(
        brk.get_charges_history,
        from_date=from_date,
        to_date=to_date,
        page_size=page_size,
        page_no=page_no,
        segment_type=segment_type,
        exchange_type=exchange_type,
        report_type=report_type,
    )
    return {"status": "ok", "data": res}


@router.get("/api/fyers/realised-pnl", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_realised_pnl_endpoint(
    from_date: str = "",
    to_date: str = "",
    page_size: int = 100,
    page_no: int = 1,
):
    """Retrieve realized P&L records directly from Fyers server."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if not brk or not hasattr(brk, "get_realised_pnl_history"):
        return {
            "status": "error",
            "error": "Execution broker does not support realised P&L history",
        }

    res = await asyncio.to_thread(
        brk.get_realised_pnl_history,
        from_date=from_date,
        to_date=to_date,
        page_size=page_size,
        page_no=page_no,
    )
    return {"status": "ok", "data": res}


@router.get("/api/fyers/tax-pnl", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_tax_pnl_endpoint(
    from_date: str = "",
    to_date: str = "",
    page_size: int = 100,
    page_no: int = 1,
):
    """Retrieve audited tax P&L report breakdown from Fyers server."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if not brk or not hasattr(brk, "get_tax_pnl_history"):
        return {"status": "error", "error": "Execution broker does not support tax P&L history"}

    res = await asyncio.to_thread(
        brk.get_tax_pnl_history,
        from_date=from_date,
        to_date=to_date,
        page_size=page_size,
        page_no=page_no,
    )
    return {"status": "ok", "data": res}


@router.get("/api/fyers/ledger", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_ledger_endpoint(
    from_date: str = "",
    to_date: str = "",
    page_size: int = 100,
    page_no: int = 1,
):
    """Retrieve financial ledger accounting journal directly from Fyers server."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if not brk or not hasattr(brk, "get_ledger_history"):
        return {"status": "error", "error": "Execution broker does not support ledger history"}

    res = await asyncio.to_thread(
        brk.get_ledger_history,
        from_date=from_date,
        to_date=to_date,
        page_size=page_size,
        page_no=page_no,
    )
    return {"status": "ok", "data": res}


@router.get("/api/fyers/screeners/config", tags=["Fyers Advanced"])
async def get_fyers_screeners_config_endpoint():
    """Retrieve FYERS Screeners API configuration (universes, screener_ids, fields)."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    if brk and hasattr(brk, "get_screener_config"):
        data = await asyncio.to_thread(brk.get_screener_config)
        return {"status": "ok" if data.get("s") == "ok" else "error", "data": data}
    return {"status": "error", "error": "Data broker does not support Fyers screener config"}


@router.get("/api/fyers/screeners/standard", tags=["Fyers Advanced"])
async def get_fyers_standard_screener_endpoint(
    screener_id: str,
    universe: str = "",
    fields: str = "",
    order_by: str = "",
    order: str = "",
    timeframe: str = "",
    expiry: Optional[int] = None,
    option_type: str = "",
):
    """Run a FYERS Oct-2026 Standard Screener query (/api/v3/screeners/standard)."""
    from brokers.session import get_data_broker
    from config.discovery_policy import get_discovery_policy

    policy = get_discovery_policy()
    if policy.fno_only and str(universe or "").lower().startswith("cw"):
        return {
            "status": "error",
            "error": "Commodity universe blocked under strict FNO_ONLY discovery policy",
        }

    brk = get_data_broker()
    if brk and hasattr(brk, "get_screener_standard"):
        data = await asyncio.to_thread(
            brk.get_screener_standard,
            screener_id=screener_id,
            universe=universe,
            fields=fields,
            order_by=order_by,
            order=order,
            timeframe=timeframe,
            expiry=expiry,
            option_type=option_type,
        )
        return {"status": "ok" if data.get("s") == "ok" else "error", "data": data}
    return {"status": "error", "error": "Data broker does not support Fyers standard screeners"}


@router.get("/api/fyers/screeners/focus", tags=["Fyers Advanced"])
async def get_fyers_screener_focus_endpoint(
    force_refresh: bool = False,
    top_n: int = 120,
    bucket: Optional[str] = None,
):
    """Return the mission-partitioned Fyers Screener v3 Focus Shortlist & live telemetry."""
    from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot

    snap = await asyncio.to_thread(
        get_fyers_screener_focus_snapshot,
        force_refresh=force_refresh,
        include_eod=True,
    )
    payload = snap.to_dict(top_candidates=max(5, min(200, int(top_n))), bucket=bucket)
    try:
        from engine.streaming_screener import get_streaming_screener

        stream_snap = await asyncio.to_thread(
            lambda: get_streaming_screener().evaluate(top_n=max(5, min(200, int(top_n))))
        )
        if isinstance(payload, dict) and stream_snap is not None:
            payload["streaming_screener"] = stream_snap.to_dict(top_n=max(5, min(200, int(top_n))))
            payload["local_screener_latency_ms"] = round(float(stream_snap.latency_ms), 2)
            payload["streamed_spots_count"] = int(stream_snap.streamed_spots_count)
            payload["streamed_futures_count"] = int(stream_snap.streamed_futures_count)
            payload["anomaly_scout_age_sec"] = stream_snap.anomaly_scout_age_sec
            payload["ban_filtered_count"] = max(
                int(payload.get("ban_filtered_count", 0) or 0),
                int(stream_snap.ban_filtered_count),
            )
    except Exception as exc_ss_ep:
        logger.debug("[MarketDataAPI] StreamingScreener telemetry skipped: %s", exc_ss_ep)
    return {
        "status": "ok" if snap.provenance != "UNAVAILABLE" else "unavailable",
        "data": payload,
    }


@router.get("/api/fyers/expired-contracts", tags=["Fyers Advanced", "F&O Research"])
async def get_fyers_expired_contracts_endpoint(symbol: str, expiry_date: str):
    """Step-2 Expired F&O contract discovery (history_underlying_symbols) for backtesting."""
    from brokers.session import get_data_broker

    brk = get_data_broker()
    if brk and hasattr(brk, "get_expired_fno_contracts"):
        data = await asyncio.to_thread(brk.get_expired_fno_contracts, symbol, expiry_date)
        return {
            "status": "ok" if data.get("s") == "ok" else "error",
            "research_only": True,
            "data": data,
        }
    return {
        "status": "error",
        "error": "Data broker does not support expired F&O contract discovery",
    }


@router.get("/api/fyers/killswitch", tags=["Fyers Advanced", "Safety"])
async def get_fyers_killswitch_status_endpoint():
    """Read-only check of FYERS broker account Kill Switch status, open positions, and pending orders."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if brk and hasattr(brk, "get_killswitch_status"):
        return await asyncio.to_thread(brk.get_killswitch_status)
    return {
        "status": "UNAVAILABLE",
        "message": "Execution broker does not support killswitch status",
    }


@router.get("/api/fyers/order-history", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_order_history_endpoint(
    symbol: str = "",
    from_date: str = "",
    to_date: str = "",
    page_no: int = 1,
    page_size: int = 100,
    segment_type: int = 0,
    exchange_type: int = 0,
    status: int = 0,
):
    """Retrieve paginated historical order records from Fyers server."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if brk and hasattr(brk, "get_order_history"):
        res = await asyncio.to_thread(
            brk.get_order_history,
            symbol=symbol,
            from_date=from_date,
            to_date=to_date,
            page_no=page_no,
            page_size=page_size,
            segment_type=segment_type,
            exchange_type=exchange_type,
            status=status,
        )
        return {"status": "ok" if res.get("s") == "ok" else "error", "data": res}
    return {"status": "error", "error": "Execution broker does not support order history"}


@router.get("/api/fyers/trade-history", tags=["Fyers Advanced", "Audit & Accounting"])
async def get_fyers_trade_history_report_endpoint(
    symbol: str = "",
    from_date: str = "",
    to_date: str = "",
    page_no: int = 1,
    page_size: int = 100,
    segment_type: int = 0,
    exchange_type: int = 0,
):
    """Retrieve paginated historical trade records from Fyers server."""
    from brokers.session import get_execution_broker

    brk = get_execution_broker()
    if brk and hasattr(brk, "get_historical_trade_history"):
        res = await asyncio.to_thread(
            brk.get_historical_trade_history,
            symbol=symbol,
            from_date=from_date,
            to_date=to_date,
            page_no=page_no,
            page_size=page_size,
            segment_type=segment_type,
            exchange_type=exchange_type,
        )
        return {"status": "ok" if res.get("s") == "ok" else "error", "data": res}
    return {
        "status": "error",
        "error": "Execution broker does not support historical trade history",
    }


@router.post("/api/fyers/span-margin", tags=["Fyers Advanced", "Margin"])
async def calculate_fyers_span_margin_endpoint(req: dict):
    """Calculate combined SPAN + exposure margin and hedge benefit via FYERS span_margin API (max 20 F&O legs)."""
    from brokers.session import get_execution_broker, get_data_broker

    orders = req.get("orders", req.get("data", [])) if isinstance(req, dict) else []
    brk = get_execution_broker() or get_data_broker()
    if brk and hasattr(brk, "calculate_span_margin"):
        return await asyncio.to_thread(brk.calculate_span_margin, orders)
    return {"status": "error", "error": "Active broker does not support SPAN margin calculation"}


@router.post("/api/fyers/postback", tags=["Fyers Advanced", "Webhooks"])
@router.post("/fyers/postback", tags=["Fyers Advanced", "Webhooks"])
async def fyers_postback_webhook_endpoint(request: Request):
    """
    Webhook postback receiver for real-time Fyers order and trade status updates.
    Validates HMAC-SHA256 signature against FYERS_SECRET_KEY / FYERS_WEBHOOK_SECRET.
    Broadcasts state transitions to web SSE event bus and logs incoming execution data.
    """
    from web.sse import event_bus
    import hmac
    from fastapi import HTTPException

    raw_body = await request.body()
    secret = os.environ.get("FYERS_SECRET_KEY", "") or os.environ.get("FYERS_WEBHOOK_SECRET", "")
    signature = (
        request.headers.get("X-Fyers-Signature")
        or request.headers.get("X-Signature")
        or request.query_params.get("signature", "")
    )
    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")

    if secret:
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(signature, expected):
            raise HTTPException(
                status_code=401, detail="Invalid or missing Fyers webhook signature"
            )
    elif is_hosted:
        raise HTTPException(
            status_code=403, detail="Webhook signature verification required in hosted deployments"
        )

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    try:
        order_info = payload.get("order", payload)
        order_id = (
            order_info.get("id")
            or order_info.get("order_id")
            or order_info.get("orderNum")
            or "UNKNOWN"
        )
        status = order_info.get("status")
        symbol = order_info.get("symbol", "")

        event_bus.publish_sync(
            "orders",
            {
                "source": "fyers_webhook_postback",
                "order_id": order_id,
                "status": status,
                "symbol": symbol,
                "raw": payload,
            },
        )
        try:
            from engine.order_lifecycle import apply_fyers_stream_order_update

            await asyncio.to_thread(apply_fyers_stream_order_update, payload)
        except Exception as e_oms:
            logger.debug(f"Fyers postback OMS reconciliation note: {e_oms}")
    except Exception as e:
        logger.warning(f"Error broadcasting Fyers postback webhook: {e}")

    return {"status": "ok", "message": "Postback received and processed"}


# ── 1. Options Gamma Exposure (GEX) & Dealer Zero-Gamma Levels ─────────────
