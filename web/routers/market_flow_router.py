"""
web/routers/market_flow_router.py
───────────────────────────────
Sub-router extracted from web/routers/market_data.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse


logger = logging.getLogger("chanakya.web.routers.market_data")
router = APIRouter(tags=["Market Intelligence", "Market Data"])


def _reject_unmanaged_broker_mutation(operation: str) -> None:
    """Keep legacy broker-specific mutations outside the order authority disabled."""
    raise HTTPException(
        status_code=409,
        detail=(
            f"{operation} is disabled because this broker-specific route bypasses the "
            "previewed order lifecycle and its durable reconciliation ledger. Use the "
            "central OMS for supported orders; manage existing broker-side triggers "
            "in the broker app and reconcile their status."
        ),
    )


from web.schemas import (
    AsymmetricScanRequest,
    BatchQuotesRequest,
    DataDictEnvelopeResponse,
    DataListEnvelopeResponse,
    MarketRegimeGateResponse,
    MoverAutopsyRunRequest,
    TickerSnapshotResponse,
)


@router.get("/api/market/participant-oi", response_model=DataDictEnvelopeResponse)
async def get_participant_oi_endpoint():
    """Returns the latest official NSE Participant-wise Open Interest metrics."""
    from market.participant_oi import get_latest_participant_oi

    data = await asyncio.to_thread(get_latest_participant_oi)
    return {"status": "ok", "data": data.to_dict()}


@router.get("/api/market/order-book/{symbol}", response_model=DataDictEnvelopeResponse)
async def get_order_book_endpoint(symbol: str):
    """Returns real-time Order Book Imbalance (OBI) and depth analytics."""
    from market.order_book import analyze_symbol_order_book

    # Auto-sample user inspected symbol into TBT Scout pool asynchronously (never block event loop)
    def _warm_tbt_sample() -> None:
        try:
            from market.fyers_tbt_manager import fyers_tbt_manager, is_tbt_eligible_symbol
            from market.calendar import is_market_open

            if (is_tbt_eligible_symbol(symbol) or "-EQ" in symbol) and is_market_open("NSE"):
                fyers_tbt_manager.sample_symbol(symbol, duration_sec=120.0, async_sync=True)
        except Exception as e_tbt:
            logger.debug(
                f"[web.routers.market_data] Order book TBT sample notice for {symbol}: {e_tbt}"
            )

    await asyncio.to_thread(_warm_tbt_sample)
    snapshot = await asyncio.to_thread(analyze_symbol_order_book, symbol, allow_rest_fallback=True)
    return {"status": "ok", "data": snapshot.to_dict()}


@router.get("/api/market/order-book/{symbol}/stream")
async def stream_order_book_endpoint(symbol: str):
    """
    Sub-100ms real-time SSE stream of L2/L3 order book depth, OBI, resting walls, and Greeks.
    Yields initial snapshot immediately upon connect, then streams reactive updates.
    """
    from market.order_book import analyze_symbol_order_book

    # Warm TBT 50-depth and WebSocket L2 subscriptions off the event loop so first SSE frame never stalls
    def _warm_stream_subscriptions() -> None:
        try:
            from market.fyers_tbt_manager import fyers_tbt_manager
            from market.calendar import is_market_open

            if symbol.startswith("NSE:") and is_market_open("NSE"):
                fyers_tbt_manager.sample_symbol(symbol, duration_sec=300.0, async_sync=True)
        except Exception as e_tbt:
            logger.debug(f"[web.routers.market_data] TBT auto-sample notice for {symbol}: {e_tbt}")

        try:
            from market.websocket import ws_manager

            if getattr(ws_manager, "connected", False):
                ws_manager.subscribe([symbol])
        except Exception as e_ws:
            logger.debug(f"[web.routers.market_data] WS L2 auto-sub notice for {symbol}: {e_ws}")

    import threading

    threading.Thread(target=_warm_stream_subscriptions, daemon=True, name="ob-stream-warm").start()

    async def _book_generator():
        last_hash = None
        # Push initial snapshot immediately
        poll_interval = 0.5
        try:
            initial_snap = await asyncio.to_thread(
                analyze_symbol_order_book, symbol, allow_rest_fallback=True
            )
            snap_dict = initial_snap.to_dict()
            last_hash = (
                snap_dict.get("ltp"),
                snap_dict.get("spread"),
                snap_dict.get("obi_5"),
                snap_dict.get("has_resting_wall"),
                len(snap_dict.get("bids", [])),
            )
            prov = snap_dict.get("provenance", "")
            if prov not in ("LIVE_STREAM_TBT_50", "LIVE_STREAM_L2"):
                poll_interval = 2.5
            yield f"data: {json.dumps({'status': 'ok', 'data': snap_dict})}\n\n"
        except Exception as e:
            logger.warning(
                f"[web.routers.market_data] Initial depth stream error for {symbol}: {e}"
            )

        is_mcx_live = False
        try:
            from market.calendar import is_market_open

            is_mcx_live = bool(symbol.upper().startswith("MCX:") and is_market_open("MCX"))
        except Exception as e:
            logger.debug(f"[web.routers.market_data] MCX calendar check suppressed: {e}")

        # Stream reactive delta updates (WS ticks in RAM; coalesced depth refresh for active MCX)
        while True:
            try:
                await asyncio.sleep(poll_interval)
                snap = await asyncio.to_thread(
                    analyze_symbol_order_book, symbol, allow_rest_fallback=is_mcx_live
                )
                snap_dict = snap.to_dict()
                curr_hash = (
                    snap_dict.get("ltp"),
                    snap_dict.get("spread"),
                    snap_dict.get("obi_5"),
                    snap_dict.get("has_resting_wall"),
                    len(snap_dict.get("bids", [])),
                )
                if curr_hash != last_hash:
                    last_hash = curr_hash
                    yield f"data: {json.dumps({'status': 'ok', 'data': snap_dict})}\n\n"
                else:
                    yield ": heartbeat\n\n"

                prov = snap_dict.get("provenance", "")
                if prov in ("LIVE_STREAM_TBT_50", "LIVE_STREAM_L2"):
                    poll_interval = 0.5
                elif is_mcx_live:
                    poll_interval = 3.0
                else:
                    poll_interval = 2.5
            except asyncio.CancelledError:
                break
            except Exception as e_suppressed:
                logger.debug(
                    f"[web.routers.market_data] Stream heartbeat error for {symbol}: {e_suppressed}"
                )
                yield ": heartbeat\n\n"

    return StreamingResponse(
        _book_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/api/market/whale-deals", response_model=DataDictEnvelopeResponse)
async def get_whale_deals_endpoint(min_deal_cr: float = 0.0, investor: Optional[str] = None):
    """Returns marquee superstar investor and institutional bulk/block deals."""
    from analysis.whale_tracker import get_whale_flows

    flows = await asyncio.to_thread(
        get_whale_flows, investor_filter=investor, min_deal_cr=min_deal_cr
    )
    return {"status": "ok", "data": flows}


@router.get("/api/market/regime", response_model=MarketRegimeGateResponse)
async def get_market_regime():
    """
    Institutional Market Regime Gate.
    Returns the current EDGELESS CHOP / LOW VIX state for UI banner display.
    """
    try:
        from engine.market_regime_gate import evaluate_market_regime

        snap = await asyncio.to_thread(evaluate_market_regime)
        gov_dict = None
        try:
            from analysis.regime_governor import classify_market_regime
            from market.quotes import get_quote

            def _classify_live_gov():
                n_spot = None
                n_chg = None
                try:
                    q_keys = ("NSE:NIFTY 50", "NSE:NIFTY50-INDEX", "NIFTY")
                    q_map = get_quote(list(q_keys), ws_only=True) or {}
                    nq = next((q_map[k] for k in q_keys if q_map.get(k) is not None), None)
                    if nq is None:
                        q_map = get_quote(["NSE:NIFTY 50"]) or {}
                        nq = next((q_map[k] for k in q_keys if q_map.get(k) is not None), None)
                    if nq is not None:
                        ltp = float(
                            getattr(nq, "last_price", 0.0) or getattr(nq, "ltp", 0.0) or 0.0
                        )
                        if ltp > 0:
                            n_spot = ltp
                        raw_chg = getattr(nq, "change_pct", None)
                        if raw_chg is not None:
                            n_chg = float(raw_chg)
                except Exception as exc_nq:
                    logger.debug(
                        "[web.routers.market_data] Live NIFTY context for regime governor unavailable: %s",
                        exc_nq,
                    )
                return classify_market_regime(
                    vix=snap.vix
                    if getattr(snap, "vix_status", "UNAVAILABLE") != "UNAVAILABLE"
                    else None,
                    nifty_spot=n_spot,
                    nifty_chg_pct=n_chg,
                )

            gov = await asyncio.to_thread(_classify_live_gov)
            gov_dict = {
                "regime": gov.regime,
                "vix": gov.vix,
                "is_orb_trapped": gov.is_orb_trapped,
                "is_expiry_session": gov.is_expiry_session,
                "min_scrutiny_score": gov.min_scrutiny_score,
                "dominant_bias": gov.dominant_bias,
                "guidance": gov.guidance,
                "summary": gov.guidance,
                "active_detectors": gov.active_detectors,
                "suppressed_detectors": gov.suppressed_detectors,
                "classified_at": gov.classified_at,
                "data_status": gov.data_status,
                "unavailable_reasons": gov.unavailable_reasons,
                "regime_posteriors": getattr(gov, "regime_posteriors", {}),
                "regime_confidence": getattr(gov, "regime_confidence", None),
                "directional_regime": getattr(gov, "directional_regime", "UNAVAILABLE"),
                "directional_posteriors": getattr(gov, "directional_posteriors", {}),
                "adaptive_size_multiplier": getattr(gov, "adaptive_size_multiplier", 1.0),
                "recommended_vehicle": getattr(gov, "recommended_vehicle", "UNAVAILABLE"),
            }
        except Exception as e_suppressed:
            logger.debug(
                f"[web.routers.market_data] Non-fatal exception suppressed: {e_suppressed}"
            )

        return {
            "status": "ok",
            "is_edgeless": snap.is_edgeless,
            "prefer_spreads": snap.prefer_spreads,
            "banner": snap.banner,
            "vix": snap.vix,
            "ad_ratio": snap.ad_ratio,
            "vix_status": snap.vix_status,
            "ad_status": snap.ad_status,
            "data_quality": snap.data_quality,
            "reason": snap.reason,
            "is_locomotive_polarized": getattr(snap, "is_locomotive_polarized", False),
            "locomotive_detail": getattr(snap, "locomotive_detail", ""),
            "governor": gov_dict,
        }
    except Exception as exc:
        return {
            "status": "UNAVAILABLE",
            "is_edgeless": False,
            "prefer_spreads": False,
            "banner": "",
            "data_quality": "UNAVAILABLE",
            "reason": f"Regime gate unavailable: {exc}",
        }


@router.get("/api/market/council-sotd", response_model=DataListEnvelopeResponse)
async def get_council_sotd():
    """
    Multi-Agent Council Setup of the Day (SOTD) winners.
    Returns the Top 2-3 setups selected by the 10-minute council arbitration cycle.
    """
    try:
        from engine.council_arbitrator import get_last_winners
        from engine.auto_alert_engine import auto_alert_engine

        winner_ids = await asyncio.to_thread(get_last_winners)
        all_alerts = await asyncio.to_thread(auto_alert_engine.get_alerts)
        winners = []
        for a in all_alerts:
            if getattr(a, "alert_id", "") in winner_ids:
                d = a.to_dict()
                d["_is_council_winner"] = True
                winners.append(d)

        winners.sort(key=lambda x: (x.get("actionable_plan") or {}).get("council_rank", 99))
        return {"status": "ok", "count": len(winners), "data": winners}
    except Exception as exc:
        return {"status": "UNAVAILABLE", "count": 0, "data": [], "error": str(exc)}


@router.get(
    "/api/movers/autopsy", tags=["Movers & Autopsy"], response_model=DataDictEnvelopeResponse
)
async def get_mover_autopsy(date: Optional[str] = None, segment: Optional[str] = None):
    """
    Get daily top gainers & losers forensic autopsy dossier.
    Includes 5-dimensional causal factor decomposition and control cohort contrast.
    """
    from engine.mover_autopsy import mover_autopsy_engine

    if date:
        autopsy = await asyncio.to_thread(mover_autopsy_engine.get_autopsy_by_date, date)
    else:
        autopsy = await asyncio.to_thread(mover_autopsy_engine.get_latest_autopsy)

    if not autopsy:
        autopsy = await asyncio.to_thread(mover_autopsy_engine.run_daily_autopsy, segment=segment)

    if autopsy and segment and segment.upper() not in ("ALL", ""):
        seg_upper = segment.upper().replace("CASH", "NON_FNO")
        autopsy_dict = autopsy.to_dict()
        autopsy_dict["gainers"] = [
            g
            for g in autopsy_dict.get("gainers", [])
            if g.get("segment") == seg_upper or (seg_upper == "FNO" and g.get("is_fo"))
        ]
        autopsy_dict["losers"] = [
            l
            for l in autopsy_dict.get("losers", [])
            if l.get("segment") == seg_upper or (seg_upper == "FNO" and l.get("is_fo"))
        ]
        return {"status": "ok", "data": autopsy_dict}

    return {"status": "ok", "data": autopsy.to_dict() if autopsy else None}


@router.post(
    "/api/movers/autopsy/run", tags=["Movers & Autopsy"], response_model=DataDictEnvelopeResponse
)
async def run_mover_autopsy(payload: Optional[MoverAutopsyRunRequest] = None):
    """Trigger an on-demand forensic autopsy across top movers and control cohort."""
    from engine.mover_autopsy import mover_autopsy_engine

    top_n = payload.top_n if payload else 10
    target_date = payload.date if payload else None
    segment = payload.segment if payload else None

    autopsy = await asyncio.to_thread(
        mover_autopsy_engine.run_daily_autopsy,
        target_date=target_date,
        segment=segment,
        top_n=top_n,
    )

    try:
        from web.sse import event_bus

        event_bus.publish_sync(
            "system",
            {
                "type": "mover_autopsy_completed",
                "date": autopsy.date,
                "segment": segment or "ALL",
                "market_regime": autopsy.market_regime,
                "gainers_count": len(autopsy.gainers),
                "losers_count": len(autopsy.losers),
                "traps_filtered": autopsy.traps_filtered,
            },
        )
    except Exception as e_suppressed:
        logger.debug(f"[web.routers.market_data] Non-fatal exception suppressed: {e_suppressed}")

    return {"status": "ok", "data": autopsy.to_dict()}


@router.get(
    "/api/movers/precursors", tags=["Movers & Autopsy"], response_model=DataListEnvelopeResponse
)
async def get_mover_precursors(limit: int = 5, segment: Optional[str] = None):
    """Scan liquid universe and return high-conviction pre-ignition candidates."""
    from engine.precursor_radar import precursor_radar

    candidates = await asyncio.to_thread(
        precursor_radar.scan_precursors, segment=segment, top_n=limit
    )
    return {"status": "ok", "data": [c.to_dict() for c in candidates]}


@router.get(
    "/api/opportunities/asymmetric",
    tags=["Asymmetric Opportunities"],
    response_model=DataListEnvelopeResponse,
)
async def get_asymmetric_opportunities(
    limit: int = 8,
    segment: Optional[str] = None,
    setup_type: Optional[str] = None,
):
    """Returns active high-asymmetry (low risk : high reward) trade setups."""
    from engine.asymmetric_radar import asymmetric_radar

    opps = await asyncio.to_thread(
        asymmetric_radar.scan_asymmetric_opportunities,
        segment=segment,
        top_n=limit,
    )
    if setup_type and setup_type.upper() not in ("ALL", ""):
        st_upper = setup_type.upper()
        opps = [o for o in opps if o.setup_type == st_upper]

    return {"status": "ok", "data": [o.to_dict() for o in opps]}


@router.post(
    "/api/opportunities/asymmetric/scan",
    tags=["Asymmetric Opportunities"],
    response_model=DataListEnvelopeResponse,
)
async def run_asymmetric_opportunities_scan(payload: Optional[AsymmetricScanRequest] = None):
    """Trigger on-demand sweep across market universes for low-risk, high-reward setups."""
    from engine.asymmetric_radar import asymmetric_radar

    top_n = payload.top_n if payload else 8
    segment = payload.segment if payload else None
    setup_type = payload.setup_type if payload else None

    opps = await asyncio.to_thread(
        asymmetric_radar.scan_asymmetric_opportunities,
        segment=segment,
        top_n=top_n,
    )
    if setup_type and setup_type.upper() not in ("ALL", ""):
        st_upper = setup_type.upper()
        opps = [o for o in opps if o.setup_type == st_upper]

    try:
        from web.sse import event_bus

        event_bus.publish_sync(
            "system",
            {
                "type": "asymmetric_scan_completed",
                "segment": segment or "ALL",
                "count": len(opps),
                "top_opportunity": opps[0].symbol if opps else None,
            },
        )
    except Exception as e_suppressed:
        logger.debug(f"[web.routers.market_data] Non-fatal exception suppressed: {e_suppressed}")

    return {"status": "ok", "data": [o.to_dict() for o in opps]}


@router.post("/api/quotes/batch", tags=["Market Data"])
async def api_quotes_batch(req: BatchQuotesRequest):
    """Sidecar batch quote query endpoint."""
    from web.skills import skill_quotes_batch

    return await skill_quotes_batch(req)


@router.get("/api/ticker/snapshot", tags=["Market Data"], response_model=TickerSnapshotResponse)
async def get_ticker_snapshot():
    """Get current snapshot of major Indian and Global indices."""
    from market.ticker_stream import ticker_stream, compute_ribbon_tickers

    snap = ticker_stream.get_snapshot()
    if not snap.get("tickers"):
        tickers = await asyncio.to_thread(compute_ribbon_tickers)
        ticker_stream._cached_ribbon_tickers = tickers
        snap["tickers"] = tickers
    return snap


@router.get(
    "/api/market/depth/{symbol}", tags=["Market Data"], response_model=DataDictEnvelopeResponse
)
async def get_market_depth_endpoint(symbol: str):
    """
    Returns real-time Level 2 Market Depth (5 bids / 5 asks), ATP (VWAP),
    circuit limits, and Order Book Imbalance (OBI).
    """
    from brokers.session import get_data_broker, get_execution_broker

    clean = symbol.strip()
    brk = None
    try:
        brk = get_data_broker()
    except Exception as e_suppressed:
        logger.debug(f"[web.routers.market_data] Non-fatal exception suppressed: {e_suppressed}")
    if not brk:
        try:
            brk = get_execution_broker()
        except Exception as e_suppressed:
            logger.debug(
                f"[web.routers.market_data] Non-fatal exception suppressed: {e_suppressed}"
            )

    if brk and hasattr(brk, "get_market_depth"):
        depth = await asyncio.to_thread(brk.get_market_depth, clean)
        if depth and depth.get("status") == "ok":
            return depth

    # Fallback to order book analytics
    from market.order_book import analyze_symbol_order_book

    snap = await asyncio.to_thread(analyze_symbol_order_book, clean)
    return {"status": "ok", "data": snap.to_dict()}


@router.get(
    "/api/market/exchange-status", tags=["Market Data"], response_model=DataDictEnvelopeResponse
)
async def get_exchange_market_status_endpoint():
    """
    Returns live exchange market status across Equity, F&O, Commodity, and Currency.
    """
    from brokers.session import get_data_broker

    try:
        brk = get_data_broker()
        if brk and hasattr(brk, "get_market_status"):
            res = await asyncio.to_thread(brk.get_market_status)
            return {"status": "ok", "data": res}
    except Exception as e:
        logger.debug("Failed fetching market status from broker: %s", e)

    from market.calendar import is_market_open

    return {
        "status": "ok",
        "data": {
            "NSE_EQUITY": "OPEN" if is_market_open("NSE") else "CLOSED",
            "NSE_FNO": "OPEN" if is_market_open("NFO") else "CLOSED",
            "BSE_EQUITY": "OPEN" if is_market_open("BSE") else "CLOSED",
            "MCX_COMMODITY": "OPEN" if is_market_open("MCX") else "CLOSED",
        },
    }
