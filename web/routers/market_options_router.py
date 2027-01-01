"""
web/routers/market_options_router.py
───────────────────────────────
Sub-router extracted from web/routers/market_data.py.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException


logger = logging.getLogger("chanakya.web.routers.market_data")
router = APIRouter(tags=["Market Intelligence", "Market Data"])


from web.schemas import DataDictEnvelopeResponse, OptionsGexResponse


@router.get(
    "/api/options/gex/{symbol}", tags=["Options & Derivatives"], response_model=OptionsGexResponse
)
async def get_options_gex_endpoint(symbol: str, expiry: Optional[str] = None):
    """
    Returns total Net Market Gamma, Dealer Zero-Gamma Level, Call Wall,
    Put Wall, and Volatility Breakout Zones across the strike strip.
    """
    from analysis.gex import get_gex_analysis

    res = await asyncio.to_thread(get_gex_analysis, symbol, expiry)
    return res


@router.post("/api/options/gex", tags=["Options & Derivatives"])
async def post_options_gex_endpoint(req: dict[str, Any]):
    """Compute GEX analysis from POST payload with symbol and optional expiry."""
    from analysis.gex import get_gex_analysis

    symbol = req.get("symbol", "NIFTY")
    expiry = req.get("expiry")
    res = await asyncio.to_thread(get_gex_analysis, symbol, expiry)
    return res


@router.post("/api/options/payoff", tags=["Options & Derivatives", "Analytics"])
async def post_options_payoff_endpoint(req: dict[str, Any]):
    """
    Computes institutional multi-leg option payoff:
    - At-Expiry P&L curve and theoretical T+0 curve (Black-Scholes with IV shift)
    - Breakeven points, Max Profit, Max Loss, and net return
    - Roundtrip statutory friction breakdown (STT, GST, exchange charges, brokerage)
    - Aggregated portfolio Greeks (Delta, Gamma, Theta, Vega)
    """
    from analysis.options import PayoffLeg, payoff
    from market.quotes import get_ltp

    underlying = str(req.get("underlying", "NIFTY")).upper()
    spot = float(req.get("spot", 0.0) or 0.0)
    if spot <= 0:
        try:
            spot = float(await asyncio.to_thread(get_ltp, underlying) or 0.0)
        except Exception:
            spot = 0.0

    raw_legs = req.get("legs", [])
    if not raw_legs:
        return {"status": "ERROR", "message": "No strategy legs provided"}

    legs = []
    for l in raw_legs:
        legs.append(
            PayoffLeg(
                option_type=str(l.get("option_type", "CE")).upper(),
                transaction=str(l.get("transaction", "BUY")).upper(),
                strike=float(l.get("strike", spot or 100.0)),
                premium=float(l.get("premium", 0.0)),
                lot_size=int(l.get("lot_size", 1)),
                lots=int(l.get("lots", 1)),
                iv=float(l["iv"]) if "iv" in l and l["iv"] is not None else None,
                dte=int(l["dte"]) if "dte" in l and l["dte"] is not None else None,
            )
        )

    steps = int(req.get("steps", 50))
    iv_shift = float(req.get("iv_shift_pct", 0.0))
    spot_range = None
    if "min_spot" in req and "max_spot" in req:
        spot_range = (float(req["min_spot"]), float(req["max_spot"]))

    res = await asyncio.to_thread(
        payoff,
        legs=legs,
        spot_range=spot_range,
        steps=steps,
        iv_shift_pct=iv_shift,
    )

    return {
        "status": "ok",
        "underlying": underlying,
        "spot": spot,
        "max_profit": res.max_profit,
        "max_loss": res.max_loss,
        "net_max_profit": res.net_max_profit,
        "net_max_loss": res.net_max_loss,
        "breakevens": res.breakevens,
        "friction_breakdown": res.friction_breakdown,
        "net_greeks": res.net_greeks,
        "payoff": [{"spot": p.spot, "pnl": p.pnl, "t0_pnl": p.t0_pnl} for p in res.payoff],
    }


@router.post("/api/options/optimize-spreads", tags=["Options & Derivatives", "Analytics"])
@router.post(
    "/api/options/optimize_spreads",
    tags=["Options & Derivatives", "Analytics"],
    deprecated=True,
    operation_id="post_options_optimize_spreads_legacy",
)
async def post_options_optimize_spreads_endpoint(req: dict[str, Any]):
    """
    Evaluates and ranks institutional defined-risk options strategies:
    - Bull Call Spread, Bear Put Spread, Bull Put Credit Spread, Bear Call Credit Spread, Iron Condor, Iron Butterfly
    - Returns net cashflow, max profit, max loss, risk:reward, breakevens, Greeks, POP, and regime suitability score.
    """
    from analysis.options import optimize_defined_risk_strategies
    from market.quotes import get_ltp
    from market.symbol_master import get_lot_size

    underlying = (
        str(req.get("underlying", "NIFTY"))
        .upper()
        .replace("NSE:", "")
        .replace("BSE:", "")
        .replace("-INDEX", "")
    )
    spot = float(req.get("spot", 0.0) or 0.0)
    if spot <= 0:
        try:
            spot = float(await asyncio.to_thread(get_ltp, underlying) or 0.0)
        except Exception:
            spot = 0.0

    lot_size = int(req.get("lot_size", 0) or 0)
    if lot_size <= 0:
        try:
            from datetime import datetime as _dt_m, timedelta as _td_m
            from config.constants import IST as _IST_M
            from market.rule_schedule import effective_lot_size

            _req_exp = req.get("expiry_date")
            if not _req_exp and req.get("dte_days") is not None:
                try:
                    _req_exp = (
                        _dt_m.now(_IST_M).date() + _td_m(days=max(0, int(req["dte_days"])))
                    ).isoformat()
                except (TypeError, ValueError):
                    _req_exp = None
            _base_lot = int(get_lot_size(underlying) or 0)
            lot_size = int(
                effective_lot_size(underlying, expiry_date=_req_exp, default_lot=_base_lot)
                if _base_lot > 0
                else 0
            )
        except Exception as e_lot:
            raise HTTPException(
                status_code=422,
                detail=f"Canonical lot_size unavailable for '{underlying}': {e_lot}",
            ) from e_lot
    if lot_size <= 0:
        raise HTTPException(
            status_code=422,
            detail=f"Canonical lot_size unavailable for '{underlying}'. Supply explicit lot_size or sync master.",
        )

    regime = str(req.get("regime", "NEUTRAL")).upper()
    dte_days = int(req.get("dte_days", 5) or 5)
    _raw_iv = req.get("iv_atm")
    iv_atm: Optional[float] = (
        float(_raw_iv) if (_raw_iv not in (None, "") and float(_raw_iv) > 0) else None
    )
    if iv_atm is None:
        try:
            from market.indices import get_vix

            _live_vix = get_vix()
            if _live_vix is not None and float(_live_vix) > 0:
                iv_atm = float(_live_vix)
        except Exception as e_vix:
            logger.debug(f"[optimize_spreads] Live VIX lookup unavailable: {e_vix}")
    if iv_atm is None or iv_atm <= 0:
        raise HTTPException(
            status_code=422,
            detail="Live iv_atm / India VIX unavailable; supply explicit iv_atm > 0.",
        )
    strike_step = req.get("strike_step")
    chain = req.get("chain")

    # If chain not provided in request, attempt to fetch live option chain
    if not chain:
        try:
            from market.options import get_options_chain

            inst_chain = await asyncio.to_thread(get_options_chain, underlying)
            if inst_chain and hasattr(inst_chain, "contracts"):
                chain = [
                    {
                        "strike_price": c.strike,
                        "option_type": c.option_type,
                        "last_price": c.ltp,
                    }
                    for c in inst_chain.contracts
                ]
        except Exception as e_chain:
            logger.debug(f"[optimize_spreads] Live chain lookup fallback: {e_chain}")

    res = await asyncio.to_thread(
        optimize_defined_risk_strategies,
        underlying=underlying,
        spot=spot,
        lot_size=lot_size,
        chain=chain,
        regime=regime,
        dte_days=dte_days,
        iv_atm=iv_atm,
        strike_step=float(strike_step) if strike_step else None,
    )

    return {"status": "ok", **res}


from web.schemas import SmtDivergencesResponse


@router.get(
    "/api/scanner/smt-divergences",
    tags=["Market Intelligence", "Smart Money Concepts"],
    response_model=SmtDivergencesResponse,
)
@router.post(
    "/api/scanner/smt-divergences",
    tags=["Market Intelligence", "Smart Money Concepts"],
    response_model=SmtDivergencesResponse,
)
@router.get(
    "/api/scanner/smt_divergences",
    tags=["Market Intelligence", "Smart Money Concepts"],
    response_model=SmtDivergencesResponse,
    deprecated=True,
    operation_id="get_smt_divergences_legacy",
)
@router.post(
    "/api/scanner/smt_divergences",
    tags=["Market Intelligence", "Smart Money Concepts"],
    response_model=SmtDivergencesResponse,
    deprecated=True,
    operation_id="post_smt_divergences_legacy",
)
async def get_smt_divergences_endpoint():
    """
    Cross-Market Smart Money Technique (SMT) Divergence Scanner:
    Monitors NIFTY vs BANKNIFTY, FINNIFTY vs BANKNIFTY, SENSEX vs BANKEX,
    GOLD vs SILVER, and CRUDE vs NATURAL GAS for institutional accumulation,
    distribution (Judas swings), polarization conflict, and harmonious trend flow.
    """
    from analysis.smt_scanner import scan_cross_market_smt_divergences

    res = await asyncio.to_thread(scan_cross_market_smt_divergences)
    return res


@router.get(
    "/api/options/surface/{symbol}",
    tags=["Options & Derivatives", "Analytics"],
    response_model=DataDictEnvelopeResponse,
)
async def get_options_surface_endpoint(symbol: str):
    """
    Returns authentic constant-tenor 30-day IV surface snapshot, 25-delta Risk Reversal Skew,
    and empirical IV Rank/Percentile without synthetic defaults.
    """
    from market.options import get_iv_surface_snapshot

    clean = symbol.upper().replace("NSE:", "").replace("NFO:", "").strip()
    snap = await asyncio.to_thread(get_iv_surface_snapshot, clean)
    return {"status": "ok", "data": snap.to_dict()}


# ── 2. Order Flow & Cumulative Volume Delta (CVD) Divergence ───────────────


# ── 2b. Microstructure Order Flow Toxicity (VPIN) ───────────────────────────
@router.get(
    "/api/order-flow/vpin/{symbol}",
    tags=["Order Flow & Depth", "Market Microstructure"],
    response_model=DataDictEnvelopeResponse,
)
async def get_order_flow_vpin_endpoint(symbol: str, num_buckets: int = 20):
    """
    Computes Volume-Synchronized Probability of Toxicity (VPIN) using Bulk Volume Classification.
    Measures informed aggressive institutional order flow and adverse selection risk.
    """
    from analysis.order_flow import compute_vpin
    from market.history import get_historical_data

    clean = symbol.upper().replace("NSE:", "").replace(".NS", "").strip()
    df = await asyncio.to_thread(get_historical_data, clean, "5m", 3)
    res = await asyncio.to_thread(compute_vpin, clean, df, num_buckets)
    return {"status": "ok", "data": res.to_dict()}


# ── 2c. Test-Time Reasoning Trajectory Simulator (Agentic MCTS) ────────────
@router.get("/api/analysis/trajectories", tags=["Market Intelligence", "Scenario Simulation"])
async def get_trajectory_simulation_endpoint(
    symbol: str,
    direction: str = "LONG",
    spot: float = 0.0,
    entry: float = 0.0,
    sl: float = 0.0,
    t1: float = 0.0,
    t2: Optional[float] = None,
    vix: Optional[float] = None,
    vpin: float = 0.50,
    archetype: str = "NORMAL_DAY",
    rvol: float = 1.0,
):
    """
    Simulates multi-branch forward price trajectories (Expansion, Pullback/Retest, SFP Trap)
    over 15m, 30m, and 60m horizons to compute expected payoff (EV).
    """
    from analysis.trajectory_search import simulate_trade_trajectories
    from market.indices import get_vix
    from market.quotes import get_ltp

    clean = symbol.upper().replace("NSE:", "").replace(".NS", "").strip()
    current_spot = (
        float(spot) if spot > 0 else float((await asyncio.to_thread(get_ltp, clean)) or 0.0)
    )
    if current_spot <= 0:
        return {
            "status": "UNAVAILABLE",
            "reason": f"Live spot unavailable for {clean}",
            "data": None,
        }
    eff_vix = (
        float(vix)
        if (vix is not None and vix > 0)
        else float((await asyncio.to_thread(get_vix)) or 0.0)
    )
    if eff_vix <= 0:
        return {
            "status": "UNAVAILABLE",
            "reason": "Live India VIX unavailable for trajectory simulation",
            "data": None,
        }
    entry_px = entry if entry > 0 else current_spot
    sl_px = (
        sl if sl > 0 else (entry_px * 0.995 if direction.upper() == "LONG" else entry_px * 1.005)
    )
    t1_px = t1 if t1 > 0 else (entry_px * 1.01 if direction.upper() == "LONG" else entry_px * 0.99)

    res = await asyncio.to_thread(
        simulate_trade_trajectories,
        symbol=clean,
        direction=direction,
        spot=current_spot,
        entry_price=entry_px,
        stop_loss=sl_px,
        target_1=t1_px,
        target_2=t2,
        vix=eff_vix,
        vpin=vpin,
        day_archetype=archetype,
        rvol=rvol,
    )
    return {"status": "ok", "data": res.to_dict()}


# ── 2d. Episodic Trade Memory & Historical Analogies ─────────────────────────
@router.get("/api/memory/episodes/analogies", tags=["Market Intelligence", "Episodic Memory"])
async def get_episodic_analogies_endpoint(
    symbol: str,
    direction: str = "LONG",
    vix_regime: str = "NORMAL_IV",
    day_archetype: str = "NORMAL_DAY",
    vpin_regime: str = "MODERATE_TOXICITY",
    top_k: int = 5,
):
    """
    Retrieves top K most analogous historical market setups from Episodic Trade Memory
    and surfaces empirical win rates, average MFE/MAE drawdowns, and actionable lessons.
    """
    from engine.episodic_memory import get_episodic_memory_store

    store = get_episodic_memory_store()
    res = await asyncio.to_thread(
        store.query_analogous_episodes,
        symbol=symbol,
        direction=direction,
        vix_regime=vix_regime,
        day_archetype=day_archetype,
        vpin_regime=vpin_regime,
        top_k=top_k,
    )
    return {"status": "ok", "data": res.to_dict()}


# ── 2e. Cross-Asset Intermarket Lead-Lag Transmission ─────────────────
@router.get(
    "/api/analysis/intermarket-transmission", tags=["Market Intelligence", "Macro Transmission"]
)
async def get_intermarket_transmission_endpoint():
    """
    Computes real-time cross-asset lead-lag transmission matrix (Brent Crude, US 10Y Yield,
    DXY Dollar Index, USDINR, GIFT Nifty) across watched Indian sectors and heavyweights.
    """
    from analysis.intermarket_transmission import compute_intermarket_transmission_matrix

    res = await asyncio.to_thread(compute_intermarket_transmission_matrix)
    return {"status": "ok", "data": res.to_dict()}


@router.get(
    "/api/analysis/intermarket-transmission/{symbol}",
    tags=["Market Intelligence", "Macro Transmission"],
)
async def get_symbol_macro_transmission_endpoint(symbol: str):
    """
    Returns specific macro spillover transmission, beta sensitivities, and actionable bias
    for an individual equity or index symbol.
    """
    from analysis.intermarket_transmission import compute_symbol_transmission

    res = await asyncio.to_thread(compute_symbol_transmission, symbol)
    return {"status": "ok", "data": res.to_dict()}


# ── 2f. SEBI Physical Delivery & Market-On-Close (MOC) Risk Sentinel ──
@router.get("/api/risk/physical-delivery", tags=["Risk & Governance", "Compliance"])
async def get_physical_delivery_risk_endpoint():
    """
    Audits active derivative positions for SEBI mandatory physical delivery obligations
    and escalating expiry week margin requirements.
    """
    from engine.eod_rebalancer import audit_open_positions_for_physical_delivery

    res = await asyncio.to_thread(audit_open_positions_for_physical_delivery)
    return {"status": "ok", "data": [item.to_dict() for item in res]}


@router.get("/api/risk/moc-guardian", tags=["Risk & Governance", "Execution Safety"])
async def get_moc_guardian_endpoint():
    """
    Evaluates 15:15–15:30 IST Market-On-Close state, scanning for pending intraday MIS
    orders and critical delivery risks requiring immediate square-off before broker RMS.
    """
    from engine.eod_rebalancer import run_moc_guardian_audit

    rep = await asyncio.to_thread(run_moc_guardian_audit)
    return {"status": "ok", "data": rep.to_dict()}


# ── 2g. Real-Time 25-Delta Volatility Skew & Surface Analysis ─────────
@router.get("/api/options/vol-skew/{symbol}", tags=["Options & Volatility", "Market Intelligence"])
async def get_volatility_skew_endpoint(symbol: str, expiry: Optional[str] = None):
    """
    Computes 25-Delta Risk Reversal Skew, 25-Delta Butterfly Smile Curvature,
    and Volatility Risk Premium (VRP) to identify institutional crash hedging or short squeezes.
    """
    from analysis.volatility_surface import compute_25delta_skew_and_vrp

    clean = symbol.upper().replace("NSE:", "").strip()
    res = await asyncio.to_thread(compute_25delta_skew_and_vrp, clean, expiry)
    if not res:
        return {
            "status": "UNAVAILABLE",
            "message": f"Options chain or volatility surface unavailable for {clean}",
        }
    return {"status": "ok", "data": res.to_dict()}


# ── 2h. Episodic Memory Quarter-Kelly Optimal Position Sizing ────────
@router.post("/api/risk/position-size/episodic-kelly", tags=["Risk & Governance", "Capital Sizing"])
async def post_episodic_kelly_position_size_endpoint(req: dict[str, Any]):
    """
    Computes research Quarter-Kelly position sizing grounded in Episodic Memory empirical outcomes
    using explicit caller inputs without fabricating missing capital/price/stop inputs.
    """
    from fastapi import HTTPException
    from engine.position_sizer import calculate_episodic_kelly_position_size

    symbol = str(req.get("symbol") or "").strip()
    if (
        not symbol
        or req.get("entry_price") is None
        or req.get("stop_loss") is None
        or req.get("capital") is None
    ):
        raise HTTPException(
            status_code=400, detail="symbol, entry_price, stop_loss, and capital are required"
        )
    direction = str(req.get("direction") or "BULLISH")
    entry_price = float(req["entry_price"])
    stop_loss = float(req["stop_loss"])
    target_price = float(req["target_price"]) if req.get("target_price") is not None else None
    capital = float(req["capital"])
    day_archetype = str(req.get("day_archetype") or "NORMAL_DAY")
    vix_regime = str(req.get("vix_regime") or "NORMAL_IV")
    vpin_regime = str(req.get("vpin_regime") or "LOW_TOXICITY")
    max_risk_pct = float(req["max_risk_pct"]) if req.get("max_risk_pct") is not None else 1.5
    is_fno = bool(req.get("is_fno", False))
    alert_type = str(req.get("alert_type") or "MOMENTUM")

    res = await asyncio.to_thread(
        calculate_episodic_kelly_position_size,
        symbol=symbol,
        direction=direction,
        entry_price=entry_price,
        stop_loss=stop_loss,
        target_price=target_price,
        capital=capital,
        day_archetype=day_archetype,
        vix_regime=vix_regime,
        vpin_regime=vpin_regime,
        max_risk_pct=max_risk_pct,
        is_fno=is_fno,
        alert_type=alert_type,
    )
    return {"status": "ok", "data": res.to_dict()}


@router.get("/api/order-flow/cvd/{symbol}", tags=["Order Flow & Depth"])
async def get_order_flow_cvd_endpoint(symbol: str, timeframe: str = "5m"):
    """
    Computes Level 2 Bid/Ask order book delta imbalances and multi-bar
    Cumulative Volume Delta (CVD) to identify institutional absorption and exhaustion tops/bottoms.
    """
    from analysis.order_flow import analyze_order_flow

    snap = await asyncio.to_thread(analyze_order_flow, symbol, timeframe)
    return {"status": "ok", "data": snap.to_dict()}


@router.post("/api/order-flow/analyze", tags=["Order Flow & Depth"])
async def post_order_flow_analyze_endpoint(req: dict[str, Any]):
    """Analyze order flow and CVD from POST payload."""
    from analysis.order_flow import analyze_order_flow

    symbol = req.get("symbol", "NIFTY")
    timeframe = req.get("timeframe", "5m")
    snap = await asyncio.to_thread(analyze_order_flow, symbol, timeframe)
    return {"status": "ok", "data": snap.to_dict()}


# ── 3. Automated Volatility Risk-Parity Position Sizing ──────────────────────
@router.get("/api/risk/size/{symbol}", tags=["Risk & Sizing"])
async def get_volatility_risk_parity_size_endpoint(
    symbol: str,
    capital: Optional[float] = None,
    risk_pct: float = 1.0,
    max_margin_pct: float = 25.0,
    entry_price: Optional[float] = None,
    stop_loss: Optional[float] = None,
    is_fno: Optional[bool] = None,
    alert_type: Optional[str] = None,
):
    """
    Automated Volatility Risk-Parity sizing engine. Equalizes rupee risk contribution
    using 14-period ATR and margin utilization limits.
    """
    from engine.position_sizer import calculate_volatility_risk_parity_size

    res = await asyncio.to_thread(
        calculate_volatility_risk_parity_size,
        symbol=symbol,
        entry_price=entry_price,
        stop_loss=stop_loss,
        capital=capital,
        target_risk_pct=risk_pct,
        max_margin_pct=max_margin_pct,
        is_fno=is_fno,
        alert_type=alert_type,
    )
    return {"status": "ok", "data": res.as_dict()}


@router.post("/api/risk/size", tags=["Risk & Sizing"])
async def post_volatility_risk_parity_size_endpoint(req: dict[str, Any]):
    """Automated Volatility Risk-Parity sizing engine via POST."""
    from engine.position_sizer import calculate_volatility_risk_parity_size

    symbol = req.get("symbol", "NIFTY")
    capital = float(req["capital"]) if "capital" in req and req["capital"] else None
    risk_pct = float(req.get("risk_pct", 1.0))
    max_margin_pct = float(req.get("max_margin_pct", 25.0))
    entry_price = float(req["entry_price"]) if "entry_price" in req and req["entry_price"] else None
    stop_loss = float(req["stop_loss"]) if "stop_loss" in req and req["stop_loss"] else None
    is_fno = bool(req["is_fno"]) if "is_fno" in req else None
    alert_type = req.get("alert_type")

    res = await asyncio.to_thread(
        calculate_volatility_risk_parity_size,
        symbol=symbol,
        entry_price=entry_price,
        stop_loss=stop_loss,
        capital=capital,
        target_risk_pct=risk_pct,
        max_margin_pct=max_margin_pct,
        is_fno=is_fno,
        alert_type=alert_type,
    )
    return {"status": "ok", "data": res.as_dict()}


# ── 4. Broker Margin Pre-Flight Estimator ────────────────────────────────────
