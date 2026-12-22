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
from typing import Any, Optional

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from web.services.portfolio_service import compute_status_sync
from web.sse import _dumps_compact as _dumps_fast
from web.sse import event_bus as _event_bus

try:
    import orjson as _orjson
except ImportError:
    _orjson = None  # type: ignore[assignment]


def _loads_fast(raw: str | bytes) -> Any:
    if _orjson is not None:
        return _orjson.loads(raw)
    return json.loads(raw)


logger = logging.getLogger("chanakya.web.stream")

router = APIRouter()

_MAX_PRICE_POLL_SYMBOLS = 200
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
            if sym and (
                sym in _price_poll_symbols or len(_price_poll_symbols) < _MAX_PRICE_POLL_SYMBOLS
            ):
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

        yield f"data: {_dumps_fast({'type': 'ticker_snapshot', 'data': snap, 'tickers': tickers})}\n\n"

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


async def _authorize_ws_if_hosted(ws: WebSocket) -> bool:
    """Enforce Origin/Host checks (CSWSH defense) and session auth on WebSocket endpoints."""
    deploy_mode = os.environ.get("DEPLOY_MODE", "").strip().lower()
    is_hosted = deploy_mode not in ("", "desktop", "local", "test")
    origin = (ws.headers.get("origin") or "").strip().lower()
    if origin:
        from urllib.parse import urlparse

        parsed = urlparse(origin)
        host = (parsed.hostname or "").lower()
        if not is_hosted and origin not in ("null", ""):
            if host not in ("127.0.0.1", "localhost", "::1"):
                await ws.close(code=1008, reason="Forbidden Origin")
                return False
        elif is_hosted:
            req_host = (ws.headers.get("host") or "").split(":", 1)[0].strip().lower()
            raw_cors = os.environ.get("CORS_ALLOWED_ORIGINS") or os.environ.get(
                "ALLOWED_ORIGINS", ""
            )
            allowed_origins = {
                o.strip().lower().rstrip("/") for o in raw_cors.split(",") if o.strip()
            }
            if origin.rstrip("/") not in allowed_origins and host != req_host:
                await ws.close(code=1008, reason="Forbidden Origin")
                return False
    if not is_hosted:
        return True
    session_id = ws.cookies.get("__Host-session_id") or ws.cookies.get("session_id")
    api_mod = sys.modules.get("web.api")
    get_sess = getattr(api_mod, "get_session", None) if api_mod else None
    if get_sess is None:
        from web.auth import get_session as get_sess
    session = get_sess(session_id) if session_id else None
    if not session:
        await ws.close(code=1008, reason="Unauthorized")
        return False
    return True


def _build_system_status_snapshot() -> dict:
    """Gather current broker status, mode, pilot guard, and code provenance."""
    from engine.modes import get_trading_mode

    broker_statuses = compute_status_sync()
    mode_info = get_trading_mode()
    _UI_MODE_MAP = {"OBSERVE": "DEMO", "SIMULATE": "PAPER", "EXECUTE": "LIVE"}
    ui_mode = _UI_MODE_MAP.get(mode_info.mode.value, "UNKNOWN")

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

    exchange_offset_ms = 0
    try:
        from market.clock_sync import get_exchange_clock_offset_ms

        exchange_offset_ms = int(get_exchange_clock_offset_ms())
    except Exception:
        exchange_offset_ms = 0

    trading_holidays: list[str] = []
    try:
        from market.calendar import get_equity_holiday_iso_list

        trading_holidays = get_equity_holiday_iso_list()
    except Exception:
        trading_holidays = []

    return {
        "type": "system_status",
        "broker_statuses": broker_statuses,
        "mode": ui_mode,
        "backend_mode": mode_info.mode.value,
        "pilot": pilot,
        "code_provenance": code_prov,
        "exchange_clock_offset_ms": exchange_offset_ms,
        "trading_holidays": trading_holidays,
        "ts": time.time(),
    }


@router.websocket("/ws/ticker")
@router.websocket("/api/ticker/ws")
async def websocket_ticker(ws: WebSocket):
    """WebSocket endpoint for sub-second real-time market ticks."""
    if not await _authorize_ws_if_hosted(ws):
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
    await ws.send_text(_dumps_fast({"type": "ticker_snapshot", "data": snap, "tickers": tickers}))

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


@router.websocket("/ws/stream")
@router.websocket("/api/ws/stream")
async def websocket_multiplex_stream(
    ws: WebSocket,
    channels: str = "tickers,alerts,system",
    last_seq: str = "",
):
    """
    Multiplexed WebSocket carrying `tickers`, `alerts`, `system`, and `dom:<sym>`
    with monotonic sequence IDs (`{channel, seq, data}`) over a single HTTP/1.1 connection.
    Supports dynamic client JSON messages:
      {"action": "subscribe", "channels": [...], "last_seq": {"alerts": 12}}
      {"action": "unsubscribe", "channels": [...]}
    """
    if not await _authorize_ws_if_hosted(ws):
        return

    await ws.accept()
    out_q: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
    channel_tasks: dict[str, asyncio.Task] = {}
    replayed_channels: set[str] = set()
    conn_seq = 0

    initial_last_seq: dict[str, int] = {}
    if last_seq:
        raw_ls = last_seq.strip()
        if raw_ls.startswith("{"):
            try:
                parsed_ls = _loads_fast(raw_ls)
                if isinstance(parsed_ls, dict):
                    for k, v in parsed_ls.items():
                        try:
                            initial_last_seq[str(k).strip()] = int(v)
                        except (TypeError, ValueError):
                            continue
            except Exception as e_ls:
                logger.debug("[ws/stream] invalid JSON last_seq query ignored: %s", e_ls)
        else:
            for item in raw_ls.split(","):
                if ":" in item:
                    k, v = item.split(":", 1)
                    try:
                        initial_last_seq[k.strip()] = int(v.strip())
                    except ValueError:
                        continue

    def _enqueue(channel_name: str, payload: dict, *, seq_override: Optional[int] = None) -> None:
        nonlocal conn_seq
        conn_seq += 1
        seq = seq_override if seq_override is not None else conn_seq
        msg = _dumps_fast({"channel": channel_name, "seq": seq, "data": payload})
        try:
            out_q.put_nowait(msg)
        except asyncio.QueueFull:
            try:
                out_q.get_nowait()
                out_q.put_nowait(msg)
            except Exception as e_q:
                logger.debug("[ws/stream] queue overflow drop skipped: %s", e_q)

    def _parse_sse_chunk(chunk: str) -> tuple[Optional[int], Optional[dict]]:
        seq_val: Optional[int] = None
        data_obj: Optional[dict] = None
        for line in chunk.splitlines():
            if line.startswith("id: "):
                try:
                    seq_val = int(line[4:].strip())
                except ValueError as e_seq:
                    logger.debug("[ws/stream] non-integer SSE seq ignored: %s", e_seq)
            elif line.startswith("data: "):
                try:
                    data_obj = _loads_fast(line[6:].strip())
                except Exception as e_json:
                    logger.debug("[ws/stream] non-JSON SSE frame ignored: %s", e_json)
        return seq_val, data_obj

    async def _pump_tickers() -> None:
        from market.ticker_stream import compute_ribbon_tickers, ticker_stream

        ticker_stream.start(poll_interval_seconds=3.0)
        snap = ticker_stream.get_snapshot()
        tickers = snap.get("tickers", [])
        if not tickers:
            try:
                tickers = await asyncio.to_thread(compute_ribbon_tickers)
                ticker_stream._cached_ribbon_tickers = tickers
                snap["tickers"] = tickers
            except Exception:
                tickers = []
        _enqueue("tickers", {"type": "ticker_snapshot", "data": snap, "tickers": tickers})
        async for chunk in _event_bus.subscribe("ticker"):
            seq_val, data_obj = _parse_sse_chunk(chunk)
            if data_obj is not None:
                _enqueue("tickers", data_obj, seq_override=seq_val)

    async def _pump_alerts(last_id: Optional[int]) -> None:
        async for chunk in _event_bus.subscribe("alert", last_event_id=last_id):
            seq_val, data_obj = _parse_sse_chunk(chunk)
            if data_obj is not None:
                _enqueue("alerts", data_obj, seq_override=seq_val)

    async def _pump_system() -> None:
        try:
            snap = await asyncio.to_thread(_build_system_status_snapshot)
            _enqueue("system", snap)
        except Exception as exc_sys:
            logger.debug("[ws/stream] initial system snapshot skipped: %s", exc_sys)
        async for chunk in _event_bus.subscribe("system"):
            seq_val, data_obj = _parse_sse_chunk(chunk)
            if data_obj is not None:
                _enqueue("system", data_obj, seq_override=seq_val)

    async def _pump_dom(channel_name: str, sym: str) -> None:
        from market.order_book import analyze_symbol_order_book

        last_sig = None
        while True:
            try:
                snap = await asyncio.to_thread(
                    analyze_symbol_order_book, sym, allow_rest_fallback=False
                )
                d = snap.to_dict() if hasattr(snap, "to_dict") else snap
                sig = (
                    d.get("ltp"),
                    d.get("spread"),
                    d.get("obi_5"),
                    d.get("has_resting_wall"),
                    len(d.get("bids", [])),
                )
                if sig != last_sig:
                    last_sig = sig
                    _enqueue(channel_name, {"type": "dom_snapshot", "data": d})
            except Exception as exc_dom:
                logger.debug("[ws/stream] dom poll error for %s: %s", sym, exc_dom)
            await asyncio.sleep(0.5)

    def _subscribe_channel(ch: str, last_id: Optional[int] = None) -> None:
        clean_ch = str(ch or "").strip()
        if not clean_ch:
            return
        if clean_ch in channel_tasks:
            if last_id is not None and clean_ch not in replayed_channels and clean_ch == "alerts":
                old_task = channel_tasks.pop(clean_ch)
                if not old_task.done():
                    old_task.cancel()
            else:
                return
        if last_id is not None:
            replayed_channels.add(clean_ch)
        if clean_ch == "tickers":
            channel_tasks[clean_ch] = asyncio.create_task(_pump_tickers())
        elif clean_ch == "alerts":
            channel_tasks[clean_ch] = asyncio.create_task(_pump_alerts(last_id))
        elif clean_ch == "system":
            channel_tasks[clean_ch] = asyncio.create_task(_pump_system())
        elif clean_ch.startswith("dom:") and len(clean_ch) > 4:
            active_dom_count = sum(1 for k in channel_tasks if k.startswith("dom:"))
            if active_dom_count >= 5:
                _enqueue(
                    "system",
                    {
                        "type": "subscription_rejected",
                        "channel": clean_ch,
                        "reason": "MAX_DOM_CHANNELS_EXCEEDED (5)",
                    },
                )
                return
            sym = clean_ch.split(":", 1)[1].strip()
            if sym:
                channel_tasks[clean_ch] = asyncio.create_task(_pump_dom(clean_ch, sym))

    def _unsubscribe_channel(ch: str) -> None:
        clean_ch = str(ch or "").strip()
        replayed_channels.discard(clean_ch)
        task = channel_tasks.pop(clean_ch, None)
        if task is not None and not task.done():
            task.cancel()

    for ch in (channels or "").split(","):
        clean_init = str(ch or "").strip()
        _subscribe_channel(clean_init, last_id=initial_last_seq.get(clean_init))

    async def _sender_loop() -> None:
        while True:
            try:
                raw_msg = await asyncio.wait_for(out_q.get(), timeout=15.0)
                await ws.send_text(raw_msg)
            except asyncio.TimeoutError:
                await ws.send_text(
                    _dumps_fast(
                        {
                            "channel": "system",
                            "seq": 0,
                            "data": {"type": "ping", "ts": time.time()},
                        }
                    )
                )

    sender_task = asyncio.create_task(_sender_loop())
    try:
        while True:
            raw_in = await ws.receive_text()
            try:
                cmd = _loads_fast(raw_in)
            except Exception:
                continue
            action = str(cmd.get("action") or "").lower().strip()
            targets = cmd.get("channels") or []
            last_seq_map = cmd.get("last_seq") or {}
            if action == "subscribe" and isinstance(targets, list):
                for ch in targets:
                    _subscribe_channel(ch, last_id=last_seq_map.get(ch))
            elif action == "unsubscribe" and isinstance(targets, list):
                for ch in targets:
                    _unsubscribe_channel(ch)
    except WebSocketDisconnect as e_disc:
        logger.debug("[ws/stream] client disconnected: %s", e_disc)
    except Exception as exc_ws:
        logger.debug("[ws/stream] multiplexed loop ended: %s", exc_ws)
    finally:
        sender_task.cancel()
        for task in channel_tasks.values():
            if not task.done():
                task.cancel()
        channel_tasks.clear()


@router.get("/api/system/stream", tags=["SSE"])
async def stream_system_status():
    """SSE stream pushing system status, broker auth, trading mode, pilot, and code provenance."""

    async def _system_generator():
        try:
            snapshot = await asyncio.to_thread(_build_system_status_snapshot)
            yield f"data: {_dumps_fast(snapshot)}\n\n"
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
                yield f"data: {_dumps_fast(snap)}\n\n"
            else:
                yield f": dashboard_stream_ready symbol={symbol}\n\n"
        except Exception:
            yield f": dashboard_stream_ready symbol={symbol}\n\n"

        try:
            async for raw_chunk in _event_bus.subscribe("ticker"):
                if raw_chunk.startswith("data: "):
                    try:
                        payload = _loads_fast(raw_chunk[6:])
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
                                        yield f"data: {_dumps_fast(snap)}\n\n"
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
