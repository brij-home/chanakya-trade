"""
web/routers/skills_quant_risk.py
────────────────────────────────
Quant analytics, volatility, hedging, reconciliation, backtest, memory & audit OpenClaw skills.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from agent.tools import _serialise
from web.routers.common import skill_err as _err

logger = logging.getLogger("chanakya.web.skills.quant_risk")
router = APIRouter()


class IVSmileRequest(BaseModel):
    symbol: str
    expiry: Optional[str] = None


@router.post("/iv_smile")
async def skill_iv_smile(req: IVSmileRequest):
    """IV smile across strikes for a given expiry."""
    try:
        from analysis.volatility_surface import compute_iv_smile

        df = await asyncio.to_thread(compute_iv_smile, req.symbol.upper(), req.expiry)
        if df is None:
            return {
                "status": "ok",
                "data": {"rows": [], "symbol": req.symbol, "error": "No data available"},
            }
        rows = df.to_dict(orient="records")
        return {
            "status": "ok",
            "data": {"rows": rows, "symbol": req.symbol.upper(), "expiry": req.expiry},
        }
    except Exception as e:
        raise _err(str(e))


class GEXRequest(BaseModel):
    symbol: str
    expiry: Optional[str] = None


@router.post("/gex")
async def skill_gex(req: GEXRequest):
    """Gamma Exposure analysis for an underlying."""
    try:
        from analysis.gex import get_gex_analysis

        result = await asyncio.to_thread(get_gex_analysis, req.symbol.upper(), req.expiry)
        return {"status": "ok", "data": result}
    except Exception as e:
        raise _err(str(e))


@router.post("/delta_hedge")
async def skill_delta_hedge():
    """Delta hedging suggestions based on current portfolio or institutional baseline."""
    try:
        from brokers.session import get_broker
        from engine.greeks_manager import compute_delta_hedge

        broker_connected = True
        try:
            get_broker()
        except RuntimeError:
            broker_connected = False

        if broker_connected:
            from engine.portfolio import get_position_greeks

            pg = await asyncio.to_thread(get_position_greeks)
            hedge = compute_delta_hedge(
                net_delta=pg.net_delta,
                target_delta=0.0,
            )
            data_dict = _serialise(hedge)
            data_dict["demo"] = False
            return {"status": "ok", "data": data_dict}

        from market.instruments import get_fno_lot_size
        from market.quotes import get_ltp

        lot_size = int(get_fno_lot_size("NIFTY") or 65)
        live_spot = 0.0
        try:
            live_spot = float((await asyncio.to_thread(get_ltp, "NIFTY", exchange="NSE")) or 0.0)
        except Exception as exc_spot:
            logger.debug("[skills.delta_hedge] Baseline spot lookup unavailable: %s", exc_spot)
            live_spot = 0.0
        hedge = compute_delta_hedge(
            net_delta=round(0.42 * lot_size, 2),
            target_delta=0.0,
            lot_size=lot_size,
            underlying="NIFTY",
            spot_price=live_spot if live_spot > 0 else 0.0,
        )
        data_dict = _serialise(hedge)
        data_dict["demo"] = True
        data_dict["provenance"] = "PAPER_BASELINE_SIMULATION"
        data_dict["message"] = "Paper simulation mode: showing 1-lot institutional baseline hedge."
        return {"status": "ok", "data": data_dict}
    except Exception as e:
        raise _err(str(e))


@router.post("/risk_report")
async def skill_risk_report():
    """Portfolio VaR, volatility, and concentration risk metrics."""
    try:
        from brokers.session import get_broker

        try:
            get_broker()
        except RuntimeError:
            return {
                "status": "ok",
                "data": {"demo": True, "message": "Connect a broker to see risk metrics"},
            }
        from engine.risk_metrics import compute_portfolio_risk

        report = await asyncio.to_thread(compute_portfolio_risk)
        return {"status": "ok", "data": _serialise(report)}
    except Exception as e:
        raise _err(str(e))


class ReconcileRequest(BaseModel):
    internal_positions: Optional[list[dict[str, Any]]] = None
    broker_positions: Optional[list[dict[str, Any]]] = None
    internal_cash: Optional[float] = None
    broker_cash: Optional[float] = None
    broker_name: Optional[str] = None


@router.post("/reconcile", operation_id="skill_reconcile_post")
@router.get("/reconcile", operation_id="skill_reconcile_get")
def skill_reconcile(req: Optional[ReconcileRequest] = None):
    """Reconcile two explicitly supplied, independently sourced snapshots."""
    try:
        from engine.provenance import attach_provenance
        from engine.reconciliation import reconcile_ledger

        required = (
            req is not None
            and req.internal_positions is not None
            and req.broker_positions is not None
            and req.internal_cash is not None
            and req.broker_cash is not None
        )
        if not required:
            return {
                "status": "UNAVAILABLE",
                "reason": (
                    "Provide independent internal_positions, broker_positions, internal_cash, and broker_cash. "
                    "The reconciliation skill never duplicates one input as the other."
                ),
            }

        broker_name = req.broker_name or "EXTERNAL_BROKER_SNAPSHOT"
        report = reconcile_ledger(
            internal_positions=req.internal_positions,
            broker_positions=req.broker_positions,
            internal_cash=req.internal_cash,
            broker_cash=req.broker_cash,
            broker_name=broker_name,
        )
        data = attach_provenance(
            report.to_dict(),
            source="LIVE_BROKER" if broker_name != "PAPER_SIMULATOR" else "FALLBACK_CACHE",
        )
        return {"status": "ok", "data": data}
    except Exception as e:
        raise _err(str(e))


class WalkForwardRequest(BaseModel):
    symbol: str
    strategy: str = "rsi"
    window_months: int = 6
    total_period: str = "3y"


@router.post("/walkforward")
async def skill_walkforward(req: WalkForwardRequest):
    """Walk-forward backtest across rolling windows to test strategy consistency."""
    try:
        from engine.backtest import walk_forward_test

        result = await asyncio.to_thread(
            walk_forward_test,
            symbol=req.symbol.upper(),
            strategy_name=req.strategy,
            total_period=req.total_period,
            window_months=req.window_months,
        )
        return {"status": "ok", "data": _serialise(result)}
    except Exception as e:
        raise _err(str(e))


class WhatIfRequest(BaseModel):
    scenario: str = "market"
    symbol: Optional[str] = None
    nifty_change: Optional[float] = None
    stock_change: Optional[float] = None
    custom_moves: Optional[dict] = None


@router.post("/whatif")
def skill_whatif(req: WhatIfRequest):
    """What-if scenario analysis on your portfolio."""
    try:
        from brokers.session import get_broker

        try:
            get_broker()
        except RuntimeError:
            return {
                "status": "ok",
                "data": {
                    "demo": True,
                    "message": "Connect a broker to run what-if scenarios",
                },
            }
        from engine.simulator import Simulator

        sim = Simulator()
        if req.scenario == "market" and req.nifty_change is not None:
            result = sim.scenario_market_move(req.nifty_change)
        elif req.scenario == "stock" and req.symbol and req.stock_change is not None:
            result = sim.scenario_stock_move(req.symbol.upper(), req.stock_change)
        elif req.scenario == "custom" and req.custom_moves:
            result = sim.scenario_custom(req.custom_moves)
        else:
            results = [
                sim.scenario_market_move(-5.0),
                sim.scenario_market_move(0.0),
                sim.scenario_market_move(5.0),
            ]
            return {"status": "ok", "data": {"scenarios": _serialise(results), "multi": True}}
        return {"status": "ok", "data": _serialise(result)}
    except Exception as e:
        raise _err(str(e))


class StrategyRequest(BaseModel):
    symbol: str
    view: str
    dte: int = 30
    capital: Optional[float] = None


@router.post("/strategy")
async def skill_strategy(req: StrategyRequest):
    """Recommend ranked options strategies for a symbol and market view."""
    try:
        from engine.strategy import recommend
        from market.quotes import get_ltp

        spot = await asyncio.to_thread(get_ltp, f"NSE:{req.symbol.upper()}")
        if spot <= 0:
            raise _err(f"Could not get spot price for {req.symbol}")
        report = await asyncio.to_thread(
            recommend,
            symbol=req.symbol.upper(),
            view=req.view.upper(),
            spot=spot,
            dte=req.dte,
            capital=req.capital,
        )
        return {"status": "ok", "data": _serialise(report)}
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


@router.post("/drift")
async def skill_drift():
    """Detect model/analyst accuracy drift over time from trade memory."""
    try:
        from engine.drift import detect_drift

        report = await asyncio.to_thread(detect_drift)
        return {"status": "ok", "data": _serialise(report)}
    except Exception as e:
        raise _err(str(e))


class MemoryQueryRequest(BaseModel):
    symbol: Optional[str] = None
    verdict: Optional[str] = None
    limit: int = 20
    days_back: Optional[int] = None


@router.post("/memory")
def skill_memory():
    """Trade memory stats and recent analyses."""
    try:
        from engine.memory import trade_memory

        stats = trade_memory.get_stats()
        records = trade_memory.query(limit=20)
        return {"status": "ok", "data": {"stats": stats, "records": _serialise(records)}}
    except Exception as e:
        raise _err(str(e))


@router.post("/memory/query")
def skill_memory_query(req: MemoryQueryRequest):
    """Query trade memory with filters."""
    try:
        from engine.memory import trade_memory

        records = trade_memory.query(
            symbol=req.symbol.upper() if req.symbol else None,
            verdict=req.verdict,
            limit=req.limit,
            days_back=req.days_back,
        )
        return {"status": "ok", "data": {"records": _serialise(records)}}
    except Exception as e:
        raise _err(str(e))


class AuditRequest(BaseModel):
    trade_id: str


@router.post("/audit")
def skill_audit(req: AuditRequest):
    """Post-mortem audit of a specific trade from memory."""
    try:
        from engine.audit import audit_trade

        report = audit_trade(req.trade_id)
        return {"status": "ok", "data": _serialise(report)}
    except Exception as e:
        raise _err(str(e))
