"""
web/routers/portfolio_router.py
───────────────────────────────
Broker status, portfolio aggregation, Greeks, smart routing, vol-surface,
tick warehouse, EOD reports, and paper square-off endpoints extracted from web/api.py.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from web.services.auth_oauth_service import (
    _angelone_auth,
    _env,
    _flattrade_auth,
    _fyers_auth,
    _groww_auth,
    _has_angelone,
    _has_flattrade,
    _has_fyers,
    _has_groww,
    _has_kotak,
    _has_mstock,
    _has_shoonya,
    _has_stoxkart,
    _has_upstox,
    _has_zerodha,
    _invalidate_auth_cache,
    _kotak_auth,
    _mstock_auth,
    _page,
    _shoonya_auth,
    _stoxkart_auth,
    _upstox_auth,
    _zerodha_auth,
)
from web.services.portfolio_service import (
    _BROKER_SESSION_FILES,
    compute_portfolio_sync,
    compute_status_sync,
)

logger = logging.getLogger("chanakya.web.portfolio_router")

router = APIRouter()


def _call_require_localhost(request: Request) -> None:
    api_mod = sys.modules.get("web.api")
    fn = getattr(api_mod, "_require_localhost", None) if api_mod else None
    if fn is not None:
        fn(request)
        return
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(
            status_code=403,
            detail="This endpoint is only accessible from localhost.",
        )


def _call_compute_portfolio(source: str = "auto") -> Optional[dict]:
    api_mod = sys.modules.get("web.api")
    fn = getattr(api_mod, "_compute_portfolio", None) if api_mod else None
    if fn is not None and fn is not _call_compute_portfolio:
        return fn(source=source)
    return compute_portfolio_sync(source=source)


def _build_status_html_sync() -> str:
    _BROKERS = [
        (
            "zerodha",
            "Zerodha",
            "badge-zerodha",
            "/zerodha/login",
            "#58a6ff",
            _has_zerodha,
            _zerodha_auth,
        ),
        ("groww", "Groww", "badge-groww", "/groww/login", "#00c48c", _has_groww, _groww_auth),
        (
            "angelone",
            "Angel One",
            "badge-angel",
            "/angelone/login",
            "#ff6b35",
            _has_angelone,
            _angelone_auth,
        ),
        ("upstox", "Upstox", "badge-upstox", "/upstox/login", "#c4b5fd", _has_upstox, _upstox_auth),
        ("fyers", "Fyers", "badge-fyers", "/fyers/login", "#fed7aa", _has_fyers, _fyers_auth),
        (
            "stoxkart",
            "Stoxkart",
            "badge-stoxkart",
            "/stoxkart/login",
            "#06b6d4",
            _has_stoxkart,
            _stoxkart_auth,
        ),
        (
            "shoonya",
            "Shoonya",
            "badge-shoonya",
            "/shoonya/login",
            "#86efac",
            _has_shoonya,
            _shoonya_auth,
        ),
        (
            "mstock",
            "m.Stock",
            "badge-mstock",
            "/mstock/login",
            "#2563eb",
            _has_mstock,
            _mstock_auth,
        ),
        ("kotak", "Kotak Neo", "badge-kotak", "/kotak/login", "#dc2626", _has_kotak, _kotak_auth),
        (
            "flattrade",
            "Flattrade",
            "badge-flattrade",
            "/flattrade/login",
            "#10b981",
            _has_flattrade,
            _flattrade_auth,
        ),
    ]
    rows = []
    for _bkey, bname, badge_cls, login_path, color, has_fn, auth_fn in _BROKERS:
        badge = f'<span class="badge {badge_cls}">{bname}</span>'
        if has_fn():
            if auth_fn():
                rows.append(f"<li>{badge} ✅ Connected</li>")
            else:
                rows.append(
                    f'<li>{badge} Configured — <a href="{login_path}" style="color:{color}">Login →</a></li>'
                )
        else:
            rows.append(
                f'<li><span class="badge {badge_cls}" style="opacity:.5">{bname}</span> '
                f'<span style="color:#484f58">Not configured — '
                f'<a href="{login_path}" style="color:{color}">Setup →</a></span></li>'
            )

    return f"""<div class="card">
      <h2>Broker status</h2>
      <ul class="list">{"".join(rows)}</ul>
      <a href="/api/portfolio" class="btn btn-demo" style="margin-top:1rem">Portfolio JSON →</a>
      <a href="/" class="btn btn-back">← Back</a>
    </div>"""


@router.get("/status", response_class=HTMLResponse)
async def status_page():
    body = await asyncio.to_thread(_build_status_html_sync)
    return HTMLResponse(_page("Status", body))


from web.schemas import (
    BrokerStatusSummaryResponse,
    CacheStatsResponse,
    DataDictEnvelopeResponse,
    EodReportResponse,
    PortfolioGreeksResponse,
    PortfolioSnapshotResponse,
    WarehouseStatsResponse,
)


@router.get("/api/status", response_model=BrokerStatusSummaryResponse)
async def api_status(request: Request):
    _call_require_localhost(request)
    return await asyncio.to_thread(compute_status_sync)


@router.get("/api/reports/eod", response_model=EodReportResponse)
async def api_get_eod_report(date: Optional[str] = None, refresh: bool = False):
    """Fetch structured EOD report for specified date."""
    try:
        from engine.eod_report_generator import EODReportGenerator

        def _do():
            gen = EODReportGenerator()
            if not refresh:
                cached = gen.load_from_disk(target_date=date)
                if cached:
                    return cached
            rep = gen.generate(target_date=date, use_ai=False)
            _, md_p = gen.save_to_disk(rep)
            return {
                "status": "ok",
                "data": rep.to_dict(),
                "markdown_path": str(md_p),
            }

        return await asyncio.to_thread(_do)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/reports/eod/generate")
async def api_generate_eod_report(
    date: Optional[str] = None,
    dispatch_telegram: bool = False,
    chat_id: Optional[str] = None,
):
    """Force generate and optionally dispatch daily EOD report to Telegram."""
    try:
        from engine.eod_report_generator import EODReportGenerator

        def _do():
            gen = EODReportGenerator()
            rep = gen.generate(target_date=date, use_ai=dispatch_telegram)
            _, md_p = gen.save_to_disk(rep)
            dispatched = False
            if dispatch_telegram:
                dispatched = gen.dispatch_to_telegram(rep, chat_id=chat_id)
            return {
                "status": "ok",
                "data": rep.to_dict(),
                "markdown_path": str(md_p),
                "telegram_dispatched": dispatched,
            }

        return await asyncio.to_thread(_do)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/cache/stats", response_model=CacheStatsResponse)
async def api_cache_stats(request: Request):
    _call_require_localhost(request)
    from engine.analysis_cache import analysis_cache

    return await asyncio.to_thread(analysis_cache.get_stats)


@router.post("/api/cache/clear")
async def api_cache_clear(request: Request):
    _call_require_localhost(request)
    from engine.analysis_cache import analysis_cache

    cleared = await asyncio.to_thread(analysis_cache.invalidate)
    return {"status": "ok", "cleared_records": cleared}


class BrokerRoleRequest(BaseModel):
    broker: str
    role: str


@router.post("/api/broker/role")
async def set_broker_role_endpoint(req: BrokerRoleRequest, request: Request):
    """Set the role for a connected broker (data, execution, or both)."""
    _call_require_localhost(request)
    from brokers.session import get_all_brokers, set_broker_role

    _API_TO_SESSION = {
        "zerodha": "zerodha",
        "groww": "groww",
        "angel_one": "angelone",
        "upstox": "upstox",
        "fyers": "fyers",
        "stoxkart": "stoxkart",
        "shoonya": "shoonya",
        "mstock": "mstock",
        "kotak": "kotak",
        "flattrade": "flattrade",
    }
    session_key = _API_TO_SESSION.get(req.broker, req.broker)

    if session_key not in get_all_brokers():
        from brokers.session import register_broker

        if session_key == "fyers" and _has_fyers():
            try:
                from brokers.fyers import FyersAPI

                def _reg_fyers():
                    b = FyersAPI(_env("FYERS_APP_ID"), _env("FYERS_SECRET_KEY"))
                    if b.is_authenticated():
                        register_broker("fyers", b, primary=True, role=req.role)

                await asyncio.to_thread(_reg_fyers)
            except Exception as e_reg:
                logger.debug(f"[web.api] JIT broker registration failed for fyers: {e_reg}")
        elif session_key == "flattrade" and _has_flattrade():
            try:
                from brokers.flattrade import FlattradeAPI

                def _reg_ft():
                    b = FlattradeAPI()
                    if b.is_authenticated():
                        register_broker("flattrade", b, role=req.role)

                await asyncio.to_thread(_reg_ft)
            except Exception as e_reg:
                logger.debug(f"[web.api] JIT broker registration failed for flattrade: {e_reg}")

    if session_key not in get_all_brokers():
        raise HTTPException(status_code=404, detail=f"Broker not connected: {req.broker}")

    if req.role not in ("data", "execution", "both"):
        raise HTTPException(
            status_code=400, detail=f"Invalid role: {req.role}. Must be data, execution, or both."
        )

    set_broker_role(session_key, req.role)
    return {"ok": True, "broker": req.broker, "role": req.role}


@router.delete("/api/broker/{broker_key}")
async def broker_disconnect(broker_key: str, request: Request):
    """Delete saved session token for a broker and unregister it from memory."""
    _call_require_localhost(request)
    api_mod = sys.modules.get("web.api")
    files_map = (
        getattr(api_mod, "_BROKER_SESSION_FILES", _BROKER_SESSION_FILES)
        if api_mod
        else _BROKER_SESSION_FILES
    )
    path = files_map.get(broker_key)
    if path is None:
        raise HTTPException(status_code=404, detail=f"Unknown broker: {broker_key}")
    if path.exists():
        path.unlink()

    from brokers.session import unregister_broker

    _SESSION_KEY_MAP = {
        "zerodha": "zerodha",
        "groww": "groww",
        "angel_one": "angelone",
        "upstox": "upstox",
        "fyers": "fyers",
        "stoxkart": "stoxkart",
        "shoonya": "shoonya",
        "mstock": "mstock",
        "flattrade": "flattrade",
    }
    session_key = _SESSION_KEY_MAP.get(broker_key, broker_key)
    unregister_broker(session_key)
    _invalidate_auth_cache(broker_key)
    return {"ok": True, "broker": broker_key}


@router.get("/api/risk/status", response_model=DataDictEnvelopeResponse)
async def api_risk_status(request: Request):
    """Return current daily risk usage and configured limits."""
    _call_require_localhost(request)
    try:
        from engine.risk_limits import RiskLimits

        def _do():
            rl = RiskLimits()
            return {"status": "ok", "data": rl.get_status()}

        return await asyncio.to_thread(_do)
    except Exception as e:
        raise HTTPException(500, str(e))


@router.get("/api/portfolio", response_model=PortfolioSnapshotResponse)
async def api_portfolio(request: Request, source: str = "auto"):
    _call_require_localhost(request)
    result = await asyncio.to_thread(_call_compute_portfolio, source)
    if result is None:
        raise HTTPException(
            status_code=503,
            detail="Portfolio unavailable: connect an authenticated broker to view account data.",
        )
    return result


@router.get("/api/portfolio/greeks", response_model=PortfolioGreeksResponse)
async def api_portfolio_greeks(request: Request, source: str = "auto"):
    """Return consolidated portfolio Greek risk surface, stress tests, and hedging advice."""
    _call_require_localhost(request)
    port = await asyncio.to_thread(_call_compute_portfolio, source)
    positions = port.get("positions", []) if port else []

    from engine.portfolio_greeks import calculate_portfolio_greeks

    snapshot = await asyncio.to_thread(calculate_portfolio_greeks, positions)
    return snapshot.to_dict()


@router.post("/api/execution/smart-route")
async def api_smart_route(request: Request, body: dict):
    """Compute optimal execution plan (DIRECT_LIMIT, PASSIVE_PEG, ICEBERG)."""
    _call_require_localhost(request)
    from engine.smart_order_router import build_smart_execution_plan

    symbol = str(body.get("symbol", ""))
    side = str(body.get("side", "BUY"))
    qty = int(body.get("quantity", 1))
    ltp = float(body.get("ltp", 0.0))
    bid = float(body.get("bid_price", 0.0)) if body.get("bid_price") else None
    ask = float(body.get("ask_price", 0.0)) if body.get("ask_price") else None
    lot_size = int(body.get("lot_size", 1))
    urgency = str(body.get("urgency", "NORMAL"))
    routing_mode = body.get("routing_mode")
    duration_min = int(body.get("duration_minutes", 30))
    target_pov = float(body.get("target_pov_pct", 0.10))

    try:
        plan = await asyncio.to_thread(
            build_smart_execution_plan,
            symbol=symbol,
            side=side,
            total_quantity=qty,
            ltp=ltp,
            bid_price=bid,
            ask_price=ask,
            lot_size=lot_size,
            urgency=urgency,
            routing_mode_override=routing_mode,
            duration_minutes=duration_min,
            target_pov_pct=target_pov,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        logger.warning("[api_smart_route] Execution plan unavailable for %s: %s", symbol, exc)
        raise HTTPException(
            status_code=503,
            detail="Execution plan unavailable because current canonical instrument data could not be verified.",
        ) from exc
    return plan.to_dict()


@router.get("/api/options/vol-surface/{symbol}")
async def api_get_volatility_surface(
    symbol: str,
    request: Request,
    expiry: Optional[str] = None,
    beta: float = 0.7,
):
    """Calibrate Hagan's SABR (2002) Volatility Surface and flag strike mispricings."""
    _call_require_localhost(request)
    from web.fast_json import FastJSONResponse as JSONResponse
    from analysis.vol_surface import analyze_volatility_surface
    from market.instruments import canonical_symbol

    clean_sym = canonical_symbol(symbol)
    result = await asyncio.to_thread(analyze_volatility_surface, clean_sym, expiry, beta)
    if not result:
        return JSONResponse(
            status_code=404,
            content={
                "status": "UNAVAILABLE",
                "message": f"Options chain or quote unavailable for {clean_sym}",
            },
        )

    return {
        "status": "OK",
        "underlying": result.underlying,
        "forward_price": result.forward_price,
        "expiry_years": result.expiry_years,
        "dte_days": result.dte_days,
        "skew_verdict": result.skew_verdict,
        "parameters": {
            "alpha": round(result.parameters.alpha, 4),
            "beta": round(result.parameters.beta, 2),
            "rho": round(result.parameters.rho, 4),
            "nu": round(result.parameters.nu, 4),
            "rmse": result.parameters.rmse,
            "mae": result.parameters.mae,
            "converged": result.parameters.converged,
        },
        "mispricings": [
            {
                "strike": m.strike,
                "market_iv": m.market_iv,
                "sabr_iv": m.sabr_iv,
                "iv_edge_pts": m.iv_edge_pts,
                "edge_pct": m.edge_pct,
                "verdict": m.verdict,
                "recommendation": m.recommendation,
            }
            for m in result.mispricings
        ],
        "fitted_curve": [
            {"strike": round(k, 1), "iv": iv}
            for k, iv in zip(result.fitted_strikes, result.fitted_ivs)
        ],
    }


@router.get("/api/warehouse/stats", response_model=WarehouseStatsResponse)
async def api_get_warehouse_stats(request: Request):
    """Return local Columnar Parquet Tick Warehouse storage statistics."""
    _call_require_localhost(request)
    from engine.tick_warehouse import get_tick_warehouse

    wh = get_tick_warehouse()
    return await asyncio.to_thread(wh.get_storage_stats, max_cache_sec=30.0)


@router.post("/api/warehouse/purge")
async def api_purge_warehouse_partitions(request: Request, retention_days: Optional[int] = None):
    """Enforce retention by purging expired tick partitions older than retention_days."""
    _call_require_localhost(request)
    from engine.tick_warehouse import get_tick_warehouse

    wh = get_tick_warehouse()
    purged = await asyncio.to_thread(wh.purge_expired_partitions, retention_days)
    stats = await asyncio.to_thread(wh.get_storage_stats)
    return {"status": "OK", "purged_partitions": purged, "storage_stats": stats}


class PaperSquareOffRequest(BaseModel):
    symbol: str


@router.post("/api/paper/square-off")
async def api_paper_square_off(req: PaperSquareOffRequest, request: Request):
    """Square off an active paper position immediately."""
    _call_require_localhost(request)
    from engine.modes import get_trading_mode

    if get_trading_mode().mode.name != "SIMULATE":
        raise HTTPException(409, "Paper square-off is available only in SIMULATE mode.")
    from engine.paper import PaperBroker

    def _run_paper_square_off():
        pb = PaperBroker()
        positions = pb.get_positions()
        target = next(
            (p for p in positions if p.symbol.upper() == req.symbol.strip().upper()), None
        )
        if not target or target.quantity == 0:
            raise HTTPException(404, f"No open paper position found for {req.symbol}")

        side = "SELL" if target.quantity > 0 else "BUY"
        from engine.order_lifecycle import submit_simulated_order_intent
        from market.quotes import get_ltp

        reference_price = float(get_ltp(f"{target.exchange}:{target.symbol}") or 0.0)
        if reference_price <= 0:
            raise HTTPException(
                503, "Current market reference is unavailable; paper square-off was not submitted."
            )
        res = submit_simulated_order_intent(
            symbol=target.symbol,
            side=side,
            quantity=abs(target.quantity),
            price=reference_price,
            order_type="MARKET",
            product=target.product,
        )
        if res.status not in ("FILLED_PAPER", "OPEN"):
            raise HTTPException(
                409, f"Paper square-off was not completed: {res.rejection_reason or res.status}"
            )
        return {
            "status": res.status,
            "symbol": target.symbol,
            "squared_qty": target.quantity,
            "order_id": res.order_id,
            "message": f"Paper OMS square-off submitted for {target.symbol} ({target.quantity} qty).",
        }

    return await asyncio.to_thread(_run_paper_square_off)
