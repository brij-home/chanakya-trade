"""
web/routers/skills_broker_market.py
───────────────────────────────────
Broker account and market-data OpenClaw skill endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from agent.tools import _serialise
from web.routers.common import skill_err as _err, skill_ok as _ok

router = APIRouter()

_DEMO_PROFILE = {
    "name": "Demo User",
    "user_id": "DEMO",
    "email": "",
    "broker": "demo",
    "demo": True,
    "note": "No broker connected — connect one via the Broker panel.",
}
_DEMO_FUNDS = {
    "available_cash": 0.0,
    "used_margin": 0.0,
    "total_balance": 0.0,
    "demo": True,
    "note": "No broker connected.",
}


@router.post("/holdings")
async def skill_holdings():
    """Return current broker holdings as structured JSON."""
    try:
        from brokers.session import get_broker

        try:
            broker = get_broker()
        except RuntimeError:
            return {"status": "ok", "data": {"holdings": [], "demo": True}}
        holdings = await asyncio.to_thread(broker.get_holdings)
        return {"status": "ok", "data": {"holdings": _serialise(holdings)}}
    except Exception as e:
        raise _err(str(e))


@router.post("/positions")
async def skill_positions():
    """Return current broker positions as structured JSON."""
    try:
        from brokers.session import get_broker

        try:
            broker = get_broker()
        except RuntimeError:
            return {"status": "ok", "data": {"positions": [], "demo": True}}
        positions = await asyncio.to_thread(broker.get_positions)
        return {"status": "ok", "data": {"positions": _serialise(positions)}}
    except Exception as e:
        raise _err(str(e))


@router.post("/profile")
async def skill_profile():
    """Return the connected broker's user profile (name, client_id, email, broker)."""
    try:
        from brokers.session import get_broker

        try:
            broker = get_broker()
        except RuntimeError:
            return {"status": "ok", "data": _DEMO_PROFILE}
        prof = await asyncio.to_thread(broker.get_profile)
        return {"status": "ok", "data": _serialise(prof)}
    except Exception as e:
        raise _err(str(e))


@router.post("/funds")
async def skill_funds():
    """Return available cash, used margin, and total balance from the connected broker."""
    try:
        from brokers.session import get_broker

        try:
            broker = get_broker()
        except RuntimeError:
            return {"status": "ok", "data": _DEMO_FUNDS}
        funds = await asyncio.to_thread(broker.get_funds)
        return {"status": "ok", "data": _serialise(funds)}
    except Exception as e:
        raise _err(str(e))


@router.post("/orders")
async def skill_orders():
    """Return today's orders from the connected broker."""
    try:
        from brokers.session import get_broker

        try:
            broker = get_broker()
        except RuntimeError:
            return {
                "status": "ok",
                "data": {"orders": [], "demo": True, "note": "No broker connected."},
            }
        orders = await asyncio.to_thread(broker.get_orders)
        return {"status": "ok", "data": {"orders": _serialise(orders)}}
    except Exception as e:
        raise _err(str(e))


class OIProfileRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"


@router.post("/oi_profile")
async def skill_oi_profile(req: OIProfileRequest):
    """
    OI profile for an underlying: per-strike call/put OI, PCR, max pain,
    resistance (max call OI strike) and support (max put OI strike).
    """
    try:
        from market.oi_profile import get_oi_profile

        data = await asyncio.to_thread(get_oi_profile, req.symbol.upper())
        if "error" in data:
            raise _err(data["error"], 502)
        return _ok(data)
    except HTTPException:
        raise
    except Exception as e:
        raise _err(str(e))


class PatternsRequest(BaseModel):
    symbol: str | None = None


@router.post("/patterns")
async def skill_patterns(req: PatternsRequest):
    """
    Active India-specific market patterns (seasonal, calendar, event-driven).
    Each pattern includes name, impact (BULLISH/BEARISH/VOLATILE/NEUTRAL),
    confidence %, description, and suggested action.
    """
    try:
        from engine.patterns import get_active_patterns

        patterns = await asyncio.to_thread(get_active_patterns)
        return _ok([_serialise(p) for p in patterns])
    except Exception as e:
        raise _err(str(e))


class GreeksRequest(BaseModel):
    symbol: Optional[str] = None
    exchange: str = "NSE"


@router.post("/greeks")
async def skill_greeks(req: GreeksRequest):
    """
    Portfolio Greeks aggregated from all open options positions
    (net delta, theta, vega, gamma) plus per-position breakdown.
    """
    try:
        from brokers.session import get_broker

        try:
            get_broker()
        except RuntimeError:
            return {
                "status": "ok",
                "data": {
                    "net": {"delta": 0.0, "theta": 0.0, "vega": 0.0, "gamma": 0.0},
                    "positions": [],
                    "warnings": [],
                    "demo": True,
                },
            }
        from engine.greeks_manager import build_dashboard
        from engine.portfolio import get_position_greeks

        pg = await asyncio.to_thread(get_position_greeks)
        dash = build_dashboard(pg.net_delta, pg.net_theta, pg.net_vega, pg.net_gamma)
        return {
            "status": "ok",
            "data": {
                "net_delta": pg.net_delta,
                "net_theta": pg.net_theta,
                "net_vega": pg.net_vega,
                "net_gamma": pg.net_gamma,
                "positions_with_greeks": _serialise(pg.positions_with_greeks),
                "by_underlying": _serialise(pg.by_underlying),
                "warnings": _serialise(dash.warnings),
            },
        }
    except Exception as e:
        raise _err(str(e))


class ScanRequest(BaseModel):
    scan_type: str = "options"
    filters: dict = Field(default_factory=dict)


@router.post("/scan")
async def skill_scan(req: ScanRequest):
    """Options market scan across the F&O universe."""
    try:
        from market.options_scanner import scan_options

        symbols = req.filters.get("symbols") or None
        if isinstance(symbols, list):
            symbols = [s.upper() for s in symbols]
        quick = bool(req.filters.get("quick", False))

        results = await asyncio.to_thread(scan_options, symbols=symbols, quick=quick)
        return _ok(results)
    except Exception as e:
        raise _err(str(e))


@router.post("/alerts/check")
def skill_alerts_check():
    """Manually evaluate all active alerts right now."""
    try:
        from engine.alerts import alert_manager

        triggered = alert_manager.check_alerts()
        return {
            "status": "ok",
            "data": {
                "triggered": _serialise(triggered),
                "active_remaining": alert_manager.active_count(),
            },
        }
    except Exception as e:
        raise _err(str(e))
