"""
web/routers/skills_research.py
──────────────────────────────
RRG sector rotation, forensic audit, position sizing, Smart Funnel,
market structure (SMC), and volume profile (VPA) OpenClaw skill endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from web.routers.common import skill_err as _err, skill_ok as _ok

logger = logging.getLogger("chanakya.web.skills.research")
router = APIRouter()


class RRGSkillRequest(BaseModel):
    symbol: Optional[str] = None


@router.get("/rrg")
@router.post("/rrg")
async def skill_rrg(req: Optional[RRGSkillRequest] = None):
    """Get Relative Rotation Graph (RRG) sector momentum matrix and stock alignment."""

    def _compute_rrg():
        from analysis.sector_rotation import get_sector_rrg_matrix, get_stock_sector_alignment

        points = get_sector_rrg_matrix()
        stock_align = None
        if req and req.symbol:
            stock_align = get_stock_sector_alignment(req.symbol)
        return points, stock_align

    try:
        points, stock_align = await asyncio.to_thread(_compute_rrg)
        stock_align_dict = None
        if stock_align:
            stock_align_dict = (
                stock_align.to_dict()
                if hasattr(stock_align, "to_dict")
                else (stock_align.as_dict() if hasattr(stock_align, "as_dict") else stock_align)
            )
        return _ok(
            {
                "sectors": [p.as_dict() for p in points],
                "leading_sectors": [p.sector for p in points if p.quadrant == "LEADING"],
                "improving_sectors": [p.sector for p in points if p.quadrant == "IMPROVING"],
                "stock_alignment": stock_align_dict,
            }
        )
    except Exception as e:
        raise _err(str(e))


class ForensicSkillRequest(BaseModel):
    symbol: str


@router.post("/forensic")
async def skill_forensic(req: ForensicSkillRequest):
    """Get Beneish M-Score, Altman Z''-Score, Piotroski 9-Point F-Score, and governance audit."""
    try:
        from analysis.forensic import audit_forensics

        res = await asyncio.to_thread(audit_forensics, req.symbol)
        return _ok(res.as_dict())
    except Exception as e:
        raise _err(str(e))


class PositionSizeSkillRequest(BaseModel):
    symbol: str = "NIFTY"
    entry_price: Optional[float] = None
    stop_loss: Optional[float] = None
    capital: float = 100000.0
    target_price: Optional[float] = None
    max_risk_pct: float = 1.5
    sizing_model: str = "atr_volatility"
    is_fno: bool = False


@router.post("/position_size")
async def skill_position_size(req: PositionSizeSkillRequest):
    """Calculate volatility risk-parity, half-kelly, or fixed fractional position sizing."""
    try:
        from engine.position_sizer import calculate_position_size

        entry = req.entry_price
        if entry is None or entry <= 0:
            try:
                from market.quotes import get_ltp

                exch = "BSE" if str(req.symbol).upper() in ("SENSEX", "BANKEX") else "NSE"
                ltp_val = await asyncio.to_thread(get_ltp, req.symbol, exchange=exch)
                if ltp_val and float(ltp_val) > 0:
                    entry = float(ltp_val)
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        if not entry or entry <= 0:
            return _ok(
                {
                    "status": "UNAVAILABLE",
                    "symbol": req.symbol,
                    "error": f"Live entry price unavailable for {req.symbol}; provide entry_price explicitly.",
                }
            )

        if req.stop_loss is None or req.stop_loss <= 0:
            return _ok(
                {
                    "status": "UNAVAILABLE",
                    "symbol": req.symbol,
                    "error": f"Explicit positive stop_loss is required to size {req.symbol}.",
                }
            )
        sl = float(req.stop_loss)
        res = calculate_position_size(
            symbol=req.symbol,
            entry_price=entry,
            stop_loss=sl,
            capital=req.capital,
            target_price=req.target_price,
            max_risk_pct=req.max_risk_pct,
            sizing_model=req.sizing_model,
            is_fno=req.is_fno,
        )
        return _ok(res.as_dict())
    except Exception as e:
        raise _err(str(e))


class FunnelSkillRequest(BaseModel):
    symbols: list[str] | str = "nifty_50"
    exchange: str = "NSE"
    top_n: int = 2


@router.post("/funnel")
async def skill_funnel(req: FunnelSkillRequest):
    """Execute 3-stage Smart Funnel screening + multi-agent debate synthesis."""
    try:
        from agent.smart_funnel import SmartFunnel

        funnel = SmartFunnel(verbose=False)
        result = await asyncio.to_thread(
            funnel.run, symbols=req.symbols, exchange=req.exchange, top_n=req.top_n
        )
        return _ok(result.as_dict())
    except Exception as e:
        raise _err(str(e))


class MarketStructureSkillRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"
    timeframe: str = "day"


@router.post("/market_structure")
async def skill_market_structure(req: MarketStructureSkillRequest):
    """Smart Money Concepts (SMC): Swing Pivots, MSS/CHoCH, BOS, Order Blocks, FVGs, and Sweeps."""
    try:
        from analysis.market_structure import analyze_market_structure

        report = await asyncio.to_thread(
            analyze_market_structure,
            req.symbol,
            exchange=req.exchange,
            timeframe=req.timeframe,
        )
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))


class VolumeProfileSkillRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"
    timeframe: str = "day"


@router.post("/volume_profile")
async def skill_volume_profile(req: VolumeProfileSkillRequest):
    """Volume Profile (POC, VAH, VAL), Relative Volume (RVOL), and Volume Spread Analysis (VSA)."""
    try:
        from analysis.volume_profile import analyze_volume_profile

        report = await asyncio.to_thread(
            analyze_volume_profile, req.symbol, exchange=req.exchange, timeframe=req.timeframe
        )
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))
