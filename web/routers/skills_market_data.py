"""
web/routers/skills_market_data.py
─────────────────────────────────
Flows history, options chain, FII/DII flows, earnings, macro, bulk deals,
strategy backtest, and pair-trading skill endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter

from web.routers.common import skill_err as _err, skill_ok as _ok
from web.schemas import (
    BacktestRequest,
    DealsRequest,
    EarningsRequest,
    FlowsHistoryRequest,
    MacroRequest,
    PairsRequest,
    SymbolRequest,
)

logger = logging.getLogger("chanakya.web.skills.market_data")
router = APIRouter()


@router.post("/flows_history")
async def skill_flows_history(req: FlowsHistoryRequest):
    """Historical FII / DII net cash flows + trends."""
    import asyncio

    def _fetch():
        from market.sentiment import get_fii_dii_data

        return get_fii_dii_data(days=req.days)

    try:
        data = await asyncio.to_thread(_fetch)
        records = [
            {
                "date": d.date,
                "fii_buy": round(d.fii_buy, 2),
                "fii_sell": round(d.fii_sell, 2),
                "fii_net": round(d.fii_net, 2),
                "dii_buy": round(d.dii_buy, 2),
                "dii_sell": round(d.dii_sell, 2),
                "dii_net": round(d.dii_net, 2),
                "verdict": d.verdict,
            }
            for d in data
        ]
        return _ok({"history": records})
    except Exception as e:
        raise _err(str(e))


@router.post("/options_chain")
async def skill_options_chain(req: SymbolRequest):
    """Full options chain for a symbol (all strikes and expiries)."""
    try:
        from market.options import get_options_chain

        chain = await asyncio.to_thread(get_options_chain, req.symbol.upper(), None)
        return _ok(chain)
    except Exception as e:
        raise _err(str(e))


@router.post("/flows")
async def skill_flows():
    """FII/DII institutional flow data with buy/sell signals."""
    try:
        from market.flow_intel import get_flow_analysis

        report = await asyncio.to_thread(get_flow_analysis)
        return _ok(report)
    except Exception as e:
        raise _err(str(e))


@router.post("/earnings")
def skill_earnings(req: EarningsRequest):
    """Upcoming earnings calendar, optionally filtered by symbol list."""
    try:
        from market.earnings import get_earnings_calendar

        events = get_earnings_calendar()
        if req.symbols:
            syms = {s.upper() for s in req.symbols}
            events = [e for e in events if any(s in str(e).upper() for s in syms)]
        return _ok(events)
    except Exception as e:
        raise _err(str(e))


@router.post("/macro")
async def skill_macro(req: MacroRequest):
    """Macro snapshot: USD/INR, crude oil, gold, US 10Y yield."""
    try:
        from market.macro import get_macro_snapshot

        snap = await asyncio.to_thread(get_macro_snapshot)
        return _ok(snap)
    except Exception as e:
        raise _err(str(e))


@router.post("/deals")
async def skill_deals(req: DealsRequest):
    """Bulk and block deals from NSE, optionally filtered by symbol."""
    import asyncio

    try:
        from market.bulk_deals import get_bulk_deals

        deals = await asyncio.to_thread(get_bulk_deals, days=req.days, symbol=req.symbol)
        return _ok(deals)
    except Exception as e:
        raise _err(str(e))


@router.post("/backtest")
async def skill_backtest(req: BacktestRequest):
    """
    Backtest a trading strategy on historical data.
    Strategies: rsi, ma, ema, macd, bb (Bollinger Bands)
    """
    import asyncio

    def _run_backtest_sync():
        if req.fast:
            from engine.backtest_vectorized import run_vectorized_backtest

            return run_vectorized_backtest(
                req.symbol.upper(), req.strategy, period=req.period, exchange=req.exchange
            )
        else:
            from engine.backtest import run_backtest

            kwargs = {"period": req.period}
            cap = req.capital or req.initial_capital
            if cap:
                kwargs["capital"] = cap
            return run_backtest(req.symbol.upper(), req.strategy, **kwargs)

    try:
        result = await asyncio.to_thread(_run_backtest_sync)
        return _ok(result)
    except Exception as e:
        raise _err(str(e))


@router.post("/pairs")
async def skill_pairs(req: PairsRequest):
    """Pair trading analysis: correlation, spread, mean reversion signals."""
    import asyncio

    try:
        from engine.pairs import analyze_pair

        result = await asyncio.to_thread(analyze_pair, req.stock_a.upper(), req.stock_b.upper())
        return _ok(result)
    except Exception as e:
        raise _err(str(e))
