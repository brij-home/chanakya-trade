"""
web/routers/stream_router.py
────────────────────────────
SSE & WebSocket real-time streaming endpoints (/stream/prices, /stream/alerts,
/api/ticker/stream, /ws/ticker, /api/system/stream, /api/dashboard/stream)
extracted from web/api.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from web.services.portfolio_service import compute_status_sync
from web.sse import event_bus as _event_bus

logger = logging.getLogger("chanakya.web.stream")

router = APIRouter()

_price_poll_symbols: set[str] = set()
_price_poll_task = None


async def _price_poll_loop() -> None:
    """Background task: poll prices every 30s and publish to 'price' channel."""
    while True:
        await asyncio.sleep(30)
        symbols = list(_price_poll_symbols)
        if not symbols:
            continue
        try:
            from market import quotes as _quotes

            result = await asyncio.to_thread(_quotes.get_quote, symbols)
            ts = datetime.now(timezone.utc).isoformat()
            for sym, q in result.items():
                _event_bus.publish_sync(
                    "price",
                    {
                        "symbol": sym,
                        "ltp": q.last_price,
                        "change_pct": q.change_pct,
                        "ts": ts,
                    },
                )
        except Exception as exc:
            logger.debug("[sse] price poll error: %s", exc)


@router.get("/stream/prices", tags=["SSE"])
async def stream_prices(symbols: str = ""):
    """SSE stream of live price ticks with background polling."""
    global _price_poll_task

    if symbols:
        for sym in symbols.split(","):
            sym = sym.strip()
            if sym:
                _price_poll_symbols.add(sym)

    if _price_poll_task is None or _price_poll_task.done():
        _price_poll_task = asyncio.create_task(_price_poll_loop())

    return StreamingResponse(
        _event_bus.subscribe("price"),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/stream/alerts", tags=["SSE"])
async def stream_alerts(request: Request):
    """SSE stream of triggered alerts with monotonic Last-Event-ID replay support."""
    raw_last_id = request.headers.get("last-event-id") or request.headers.get("Last-Event-ID")
    last_id: Optional[int] = None
    if raw_last_id and raw_last_id.strip().isdigit():
        last_id = int(raw_last_id.strip())
    return StreamingResponse(
        _event_bus.subscribe("alert", last_event_id=last_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/ticker/stream", tags=["SSE"])
@router.get("/stream/ticker", tags=["SSE"])
async def stream_ticker():
    """SSE stream of real-time Indian & Global market index updates."""
    from market.ticker_stream import ticker_stream

    ticker_stream.start(poll_interval_seconds=3.0)

    async def _ticker_generator():
        snap = ticker_stream.get_snapshot()
        tickers = snap.get("tickers", [])
        if not tickers:
            try:
                from market.ticker_stream import compute_ribbon_tickers

                tickers = await asyncio.to_thread(compute_ribbon_tickers)
                ticker_stream._cached_ribbon_tickers = tickers
                snap["tickers"] = tickers
            except Exception as e_suppressed:
                logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

        yield f"data: {json.dumps({'type': 'ticker_snapshot', 'data': snap, 'tickers': tickers})}\n\n"

        async for chunk in _event_bus.subscribe("ticker"):
            yield chunk

    return StreamingResponse(
        _ticker_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.websocket("/ws/ticker")
@router.websocket("/api/ticker/ws")
async def websocket_ticker(ws: WebSocket):
    """WebSocket endpoint for sub-second real-time market ticks."""
    deploy_mode = os.environ.get("DEPLOY_MODE", "")
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    if is_hosted:
        session_id = ws.cookies.get("__Host-session_id") or ws.cookies.get("session_id")
        api_mod = sys.modules.get("web.api")
        get_sess = getattr(api_mod, "get_session", None) if api_mod else None
        if get_sess is None:
            from web.auth import get_session as get_sess
        session = get_sess(session_id) if session_id else None
        if not session:
            await ws.close(code=1008, reason="Unauthorized")
            return

    if len(_event_bus._channels.get("ticker", [])) >= getattr(
        _event_bus, "MAX_SUBSCRIBERS_PER_CHANNEL", 50
    ):
        await ws.close(code=1013, reason="Channel subscriber capacity reached")
        return

    await ws.accept()
    from market.ticker_stream import ticker_stream

    ticker_stream.start(poll_interval_seconds=3.0)
    snap = ticker_stream.get_snapshot()
    tickers = snap.get("tickers", [])
    await ws.send_text(json.dumps({"type": "ticker_snapshot", "data": snap, "tickers": tickers}))

    try:
        async for chunk in _event_bus.subscribe("ticker"):
            if chunk.startswith("data: "):
                raw = chunk[6:].strip()
                await ws.send_text(raw)
            elif not chunk.startswith(":"):
                await ws.send_text(chunk)
    except WebSocketDisconnect as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
    except Exception as e_suppressed:
        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")


@router.get("/api/system/stream", tags=["SSE"])
async def stream_system_status():
    """SSE stream pushing system status, broker auth, trading mode, pilot, and code provenance."""

    async def _system_generator():
        try:
            from engine.modes import get_trading_mode

            def _gather_system_snap():
                broker_statuses = compute_status_sync()
                mode_info = get_trading_mode()
                _UI_MODE_MAP = {"OBSERVE": "DEMO", "SIMULATE": "PAPER", "EXECUTE": "LIVE"}
                ui_mode = _UI_MODE_MAP.get(mode_info.mode.value, "PAPER")

                pilot = None
                try:
                    from engine.pilot import get_pilot_status

                    pilot = get_pilot_status()
                    if hasattr(pilot, "__dict__"):
                        pilot = vars(pilot)
                except Exception as e_suppressed:
                    logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

                code_prov = None
                try:
                    from engine.code_provenance import get_code_provenance

                    code_prov = get_code_provenance().to_dict()
                except Exception as e_suppressed:
                    logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

                return {
                    "type": "system_status",
                    "broker_statuses": broker_statuses,
                    "mode": ui_mode,
                    "backend_mode": mode_info.mode.value,
                    "pilot": pilot,
                    "code_provenance": code_prov,
                    "ts": time.time(),
                }

            snapshot = await asyncio.to_thread(_gather_system_snap)
            yield f"data: {json.dumps(snapshot)}\n\n"
        except Exception:
            yield ": system_stream_ready\n\n"

        async for chunk in _event_bus.subscribe("system"):
            yield chunk

    return StreamingResponse(
        _system_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/api/dashboard/stream", tags=["SSE"])
async def stream_dashboard_snapshot(symbol: str = "NIFTY", exchange: str = ""):
    """Symbol-keyed SSE stream for the Strategic Quant Terminal."""
    _resolved_exchange = exchange or ""
    if not _resolved_exchange:
        try:
            from analysis.universe import normalize_symbol_exchange

            _resolved_exchange = normalize_symbol_exchange(symbol).exchange
        except Exception:
            _resolved_exchange = "NSE"

    async def _dashboard_generator():
        last_ltp = None
        last_push_ts = 0.0
        PRICE_THRESHOLD = 0.001
        KEEPALIVE_INTERVAL = 30.0

        try:
            from web.skills import _get_dashboard_snapshot_data

            snap = await asyncio.to_thread(
                _get_dashboard_snapshot_data, symbol, _resolved_exchange, "15m"
            )
            if snap:
                snap["type"] = "dashboard_snapshot"
                last_ltp = snap.get("ltp")
                last_push_ts = time.time()
                yield f"data: {json.dumps(snap)}\n\n"
            else:
                yield f": dashboard_stream_ready symbol={symbol}\n\n"
        except Exception:
            yield f": dashboard_stream_ready symbol={symbol}\n\n"

        try:
            async for raw_chunk in _event_bus.subscribe("ticker"):
                if raw_chunk.startswith("data: "):
                    try:
                        payload = json.loads(raw_chunk[6:])
                        tickers = payload.get("tickers", payload.get("data", {}).get("tickers", []))
                        target = next(
                            (t for t in tickers if t.get("symbol", "").upper() == symbol.upper()),
                            None,
                        )
                        if target:
                            new_ltp = target.get("ltp")
                            now = time.time()
                            should_push = new_ltp and (
                                last_ltp is None
                                or abs(new_ltp - last_ltp) / max(last_ltp, 1) >= PRICE_THRESHOLD
                                or now - last_push_ts >= KEEPALIVE_INTERVAL
                            )
                            if should_push:
                                try:
                                    from web.skills import _get_dashboard_snapshot_data

                                    snap = await asyncio.to_thread(
                                        _get_dashboard_snapshot_data,
                                        symbol,
                                        _resolved_exchange,
                                        "15m",
                                    )
                                    if snap:
                                        snap["type"] = "dashboard_snapshot"
                                        last_ltp = snap.get("ltp", new_ltp)
                                        last_push_ts = now
                                        yield f"data: {json.dumps(snap)}\n\n"
                                except Exception as e_suppressed:
                                    logger.debug(
                                        f"[web.api] Non-fatal exception suppressed: {e_suppressed}"
                                    )
                    except (json.JSONDecodeError, Exception) as e_suppressed:
                        logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")
                elif raw_chunk.startswith(":"):
                    yield f": keepalive symbol={symbol}\n\n"
        except asyncio.CancelledError as e_suppressed:
            logger.debug(f"[web.api] Non-fatal exception suppressed: {e_suppressed}")

    return StreamingResponse(
        _dashboard_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
