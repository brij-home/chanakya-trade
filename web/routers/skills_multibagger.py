"""
web/routers/skills_multibagger.py
─────────────────────────────────
Multibagger screener, accumulation radar, order inflows, block deals,
capex inflections, RRG/order-book convergence, insider radar, and master
institutional edge matrix skill endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from web.routers.common import skill_err as _err, skill_ok as _ok

logger = logging.getLogger("chanakya.web.skills.multibagger")
router = APIRouter()


class MultibaggerSkillRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"


class MultibaggerScanSkillRequest(BaseModel):
    universe: str = "multibagger_hunters"
    horizon: str = "ALL_HORIZONS"  # "SHORT_TERM" | "MID_TERM" | "LONG_TERM" | "ALL_HORIZONS"
    min_conviction: int = 50
    max_results: int = 25
    exchange: str = "NSE"


@router.post("/multibagger")
@router.post("/multibagger_analyze")
async def skill_multibagger(req: MultibaggerSkillRequest):
    """
    Minervini 8-Point Trend Template, Weinstein Stage Analysis, VCP Detection,
    3-Horizon Potential, and Execution Tickets.
    """
    try:
        from analysis.multibagger import scan_multibagger_opportunity

        report = await asyncio.to_thread(
            scan_multibagger_opportunity, req.symbol, exchange=req.exchange
        )
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.post("/multibagger_scan")
async def skill_multibagger_scan(req: MultibaggerScanSkillRequest):
    """
    Parallel multi-threaded scanner across NIFTY 500, Microcap 250, BSE High Growth,
    or thematic universes.
    """

    def _scan():
        from analysis.multibagger_scanner import scan_multibagger_universe

        return scan_multibagger_universe(
            universe=req.universe,
            horizon=req.horizon,
            min_conviction=req.min_conviction,
            max_results=req.max_results,
            exchange=req.exchange,
        )

    try:
        result = await asyncio.to_thread(_scan)
        return _ok(result.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger_universes")
@router.post("/multibagger_universes")
def skill_multibagger_universes():
    """Returns available universe presets for multibagger scanning."""
    try:
        from analysis.universe import THEMATIC_PRESETS

        universes = [
            {
                "id": k,
                "name": v.get("name", k),
                "description": v.get("description", ""),
                "count": len(v.get("symbols", [])),
                "is_dynamic": "Dynamic" in v.get("name", ""),
            }
            for k, v in THEMATIC_PRESETS.items()
        ]
        return _ok({"universes": universes, "total_universes": len(universes)})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger_alerts")
@router.post("/multibagger_alerts")
def skill_multibagger_alerts(horizon: Optional[str] = None, limit: int = 50):
    """Retrieves triggered real-time multibagger catalyst alerts."""
    try:
        from engine.multibagger_alerts import get_alert_manager

        mgr = get_alert_manager()
        alerts = mgr.get_recent_alerts(limit=limit, horizon=horizon)
        return _ok({"alerts": [a.to_dict() for a in alerts], "count": len(alerts)})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger/accumulation_radar")
@router.post("/multibagger/accumulation_radar")
def skill_accumulation_radar(symbols: Optional[str] = None, limit: int = 30):
    """Scans for institutional stealth accumulation & floating supply exhaustion (CFAI)."""
    try:
        from analysis.delivery_accumulation import compute_cfai
        from market.history import get_ohlcv

        if symbols:
            target_syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
        else:
            target_syms = [
                "MAZDOCK",
                "COCHINSHIP",
                "GRSE",
                "TITAGARH",
                "HAL",
                "BEL",
                "BDL",
                "TRENT",
                "DIXON",
                "KAYNES",
                "INOXWIND",
                "BHEL",
                "RVNL",
                "POLYCAB",
                "KEC",
            ]

        results = []
        for sym in target_syms[:limit]:
            try:
                df = get_ohlcv(sym, interval="day", days=90)
                rep = compute_cfai(sym, df=df)
                results.append(rep.to_dict())
            except Exception as e_sym:
                logger.debug(f"[skills_multibagger] accumulation_radar skipped {sym}: {e_sym}")
                continue

        results.sort(key=lambda r: r.get("cfai_pct", 0.0), reverse=True)
        return _ok({"accumulation_radar": results, "count": len(results)})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger/order_inflows")
@router.post("/multibagger/order_inflows")
def skill_order_inflows(symbol: Optional[str] = None, announcement_text: Optional[str] = None):
    """Retrieves Book-to-Bill order-book titans and evaluates contract win impact ratios."""
    try:
        from analysis.order_book_catalyst import (
            analyze_order_book_catalyst,
            get_top_order_book_titans,
        )

        if symbol:
            rep = analyze_order_book_catalyst(symbol, latest_announcement_text=announcement_text)
            return _ok({"order_book_report": rep.to_dict()})

        titans = get_top_order_book_titans(min_book_to_bill=1.5)
        return _ok({"titans": [t.to_dict() for t in titans], "count": len(titans)})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger/block_deals")
@router.post("/multibagger/block_deals")
async def skill_block_deals(symbol: str, days: int = 30):
    """Evaluates institutional block deal absorption vs distribution anchoring."""
    try:
        from analysis.block_deal_analyzer import analyze_block_deal_absorption
        from market.quotes import get_quote

        exch = "BSE" if symbol.upper() in ("SENSEX", "BANKEX") else "NSE"
        q_map = await asyncio.to_thread(get_quote, [f"{exch}:{symbol}", symbol])
        q_obj = (
            q_map.get(f"{exch}:{symbol}") or q_map.get(symbol) or next(iter(q_map.values()), None)
            if isinstance(q_map, dict)
            else None
        )
        ltp = float(getattr(q_obj, "ltp", 0.0) or getattr(q_obj, "last_price", 0.0) or 0.0)
        if ltp <= 0:
            return _ok(
                {
                    "status": "UNAVAILABLE",
                    "symbol": symbol,
                    "error": f"Live quote unavailable for block deal anchoring on {symbol}.",
                }
            )
        rep = await asyncio.to_thread(
            analyze_block_deal_absorption, symbol, current_price=ltp, days=days
        )
        return _ok({"block_deal_report": rep.to_dict()})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger/capex_inflections")
@router.post("/multibagger/capex_inflections")
async def skill_capex_inflections(symbol: Optional[str] = None):
    """Evaluates Capex & CWIP-to-Gross-Block commercialization inflections and capacity ramp-ups."""
    try:
        from analysis.capex_inflection import (
            analyze_capex_inflection,
            scan_capex_inflection_universe,
        )

        if symbol:
            rep = await asyncio.to_thread(analyze_capex_inflection, symbol)
            return _ok({"capex_inflection": rep.to_dict()})

        universe = await asyncio.to_thread(scan_capex_inflection_universe)
        return _ok({"capex_inflections": [u.to_dict() for u in universe], "count": len(universe)})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger/rrg_orderbook_convergence")
@router.post("/multibagger/rrg_orderbook_convergence")
async def skill_rrg_orderbook_convergence(symbol: Optional[str] = None):
    """Evaluates convergence of Sector RRG Momentum with Micro Order-Book backlog."""
    try:
        from analysis.rrg_orderbook_convergence import (
            evaluate_rrg_orderbook_convergence,
            scan_rrg_orderbook_matrix,
        )

        if symbol:
            rep = await asyncio.to_thread(evaluate_rrg_orderbook_convergence, symbol)
            return _ok({"convergence_report": rep.to_dict()})

        matrix = await asyncio.to_thread(scan_rrg_orderbook_matrix)
        return _ok({"convergence_matrix": [m.to_dict() for m in matrix], "count": len(matrix)})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger/insider_radar")
@router.post("/multibagger/insider_radar")
async def skill_insider_radar(symbol: Optional[str] = None):
    """Evaluates promoter de-pledging trajectory and open-market insider purchases (SEBI SAST Reg 29)."""
    try:
        from analysis.insider_radar import analyze_insider_activity, scan_insider_radar

        if symbol:
            rep = await asyncio.to_thread(analyze_insider_activity, symbol)
            return _ok({"insider_report": rep.to_dict()})

        radar = await asyncio.to_thread(scan_insider_radar)
        return _ok({"insider_radar": [r.to_dict() for r in radar], "count": len(radar)})
    except Exception as e:
        raise _err(str(e))


@router.get("/multibagger/institutional_edge_radar")
@router.post("/multibagger/institutional_edge_radar")
async def skill_institutional_edge_radar(symbol: Optional[str] = None):
    """Unified Master Institutional Edge Matrix combining all 6 pillars into a single conviction ranker."""
    try:
        from analysis.institutional_convergence import (
            evaluate_master_institutional_convergence,
            scan_master_institutional_radar,
        )

        if symbol:
            rep = await asyncio.to_thread(evaluate_master_institutional_convergence, symbol)
            return _ok({"institutional_edge": rep.to_dict()})

        radar = await asyncio.to_thread(scan_master_institutional_radar)
        return _ok({"institutional_edge_radar": [r.to_dict() for r in radar], "count": len(radar)})
    except Exception as e:
        raise _err(str(e))
