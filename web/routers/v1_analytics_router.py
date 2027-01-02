"""
web/routers/v1_analytics_router.py
──────────────────────────────────
Institutional Quant Analytics, Confluence, Options Optimization, Forensics,
and Calibration REST Endpoints (extracted from web/api.py; <550L, asyncio.to_thread offloaded).
"""

from __future__ import annotations

import asyncio
import json
import logging
from web.response_contract import iso_ist_now
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException as _HTTPException, Request as _Request
from web.schemas import (
    CalibrationMetricsResponse,
    CalibrationRunResponse,
    CalibrationStatusResponse,
    CoilingSqueezesResponse,
    DataDictEnvelopeResponse,
    DataListEnvelopeResponse,
    EdgePlaybookResponse,
    IndexInternalsResponse,
    MarketRrgResponse,
    SymbolConfluenceResponse,
)

logger = logging.getLogger("web.api.v1_analytics")

router = APIRouter()


@router.get("/api/v1/market/rrg", tags=["Analysis"], response_model=MarketRrgResponse)
async def get_market_rrg():
    """
    Get Relative Rotation Graph (RRG) sector momentum matrix for all NSE sectors
    with bidirectional constituents classification.
    """
    try:
        from analysis.sector_rotation import (
            get_directional_sector_constituents,
            get_sector_rrg_matrix,
        )

        points = await asyncio.to_thread(get_sector_rrg_matrix)
        dir_const = await asyncio.to_thread(get_directional_sector_constituents, points)
        return {
            "status": "success",
            "sectors": [p.as_dict() for p in points],
            "leading_sectors": [p.sector for p in points if p.quadrant == "LEADING"],
            "improving_sectors": [p.sector for p in points if p.quadrant == "IMPROVING"],
            "lagging_sectors": [p.sector for p in points if p.quadrant == "LAGGING"],
            "weakening_sectors": [p.sector for p in points if p.quadrant == "WEAKENING"],
            "directional_constituents": {
                "BULLISH": sorted(list(dir_const.get("BULLISH", set()))),
                "BEARISH": sorted(list(dir_const.get("BEARISH", set()))),
            },
        }
    except Exception as exc:
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/market/rs-rw-radar",
    tags=["Analysis", "Market"],
    response_model=DataDictEnvelopeResponse,
)
async def get_rs_rw_radar(
    universe: Optional[str] = None,
    benchmark: str = "NSE:NIFTY50-INDEX",
    top_n: int = 15,
    bypass_cache: bool = False,
):
    """
    Get real-time Intraday Relative Strength (RS) and Relative Weakness (RW) Radar
    comparing liquid underlying stocks against the benchmark index.
    """
    try:
        from analysis.relative_strength import compute_intraday_rs_rw
        from analysis.universe import resolve_dynamic_universe

        def _compute():
            univ_list = None
            if universe:
                univ_list, _ = resolve_dynamic_universe(universe)
            return compute_intraday_rs_rw(
                universe=univ_list,
                benchmark_symbol=benchmark,
                top_n=top_n,
                bypass_cache=bypass_cache,
            )

        report = await asyncio.to_thread(_compute)
        return {"status": "success", "data": report.to_dict()}
    except Exception as exc:
        logger.error(f"[API] Failed to compute RS/RW radar: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


def _evaluate_confluence_radar_sync(min_score: float, top_n: int, universe: str) -> list[dict]:
    from analysis.universe import resolve_dynamic_universe
    from engine.confluence_engine import evaluate_confluence
    from market.quotes import get_quote

    univ_list, _ = resolve_dynamic_universe(universe or "FNO")
    symbols_to_check = univ_list[: min(len(univ_list), 30)]
    formatted = [f"NSE:{s}" if ":" not in s else s for s in symbols_to_check]
    quotes_map = get_quote(formatted)

    results = []
    for s in symbols_to_check:
        clean_s = s.replace("NSE:", "").replace("BSE:", "").strip()
        q = quotes_map.get(f"NSE:{clean_s}") or quotes_map.get(clean_s)
        if not q or not getattr(q, "last_price", 0.0):
            continue
        ltp = float(q.last_price)
        vwap = float(getattr(q, "vwap", 0.0) or ltp)
        chg = float(getattr(q, "change_pct", 0.0) or 0.0)
        high = float(getattr(q, "high", ltp) or ltp)
        low = float(getattr(q, "low", ltp) or ltp)

        direction = "BULLISH" if (chg >= 0 and ltp >= vwap * 0.999) else "BEARISH"
        raw_rvol = getattr(q, "rvol", None)
        if not raw_rvol:
            raw_rvol = getattr(q, "tod_rvol", None)
        rvol = float(raw_rvol) if raw_rvol and float(raw_rvol) > 0 else None
        raw_gap = getattr(q, "pre_open_gap_pct", None)
        if raw_gap is None:
            raw_gap = getattr(q, "gap_pct", None)
        gap = float(raw_gap) if raw_gap is not None else None
        sec_q = getattr(q, "sector_quadrant", None)
        rep = evaluate_confluence(
            symbol=clean_s,
            direction=direction,
            ltp=ltp,
            vwap=vwap,
            rvol=rvol,
            change_pct=chg,
            pre_open_gap_pct=gap,
            sector_quadrant=sec_q,
            day_high=high,
            day_low=low,
            resolve_options=False,
        )
        if rep.total_score >= min_score or not min_score:
            results.append(
                {
                    "symbol": rep.symbol,
                    "direction": rep.direction,
                    "total_score": rep.total_score,
                    "is_qualified": rep.is_qualified,
                    "ltp": ltp,
                    "vwap": vwap,
                    "change_pct": chg,
                    "headline": rep.headline,
                    "summary": rep.summary,
                    "entry_zone_min": rep.pullback_plan.entry_zone_min
                    if rep.pullback_plan
                    else None,
                    "entry_zone_max": rep.pullback_plan.entry_zone_max
                    if rep.pullback_plan
                    else None,
                    "entry_zone_mid": rep.pullback_plan.entry_zone_mid
                    if rep.pullback_plan
                    else None,
                    "stop_loss": rep.pullback_plan.stop_loss if rep.pullback_plan else None,
                    "target_1": rep.pullback_plan.target_1 if rep.pullback_plan else None,
                    "target_2": rep.pullback_plan.target_2 if rep.pullback_plan else None,
                    "rr_t1": rep.pullback_plan.rr_t1 if rep.pullback_plan else None,
                    "rr_t2": rep.pullback_plan.rr_t2 if rep.pullback_plan else None,
                    "no_chase_price": rep.pullback_plan.no_chase_price
                    if rep.pullback_plan
                    else None,
                    "opt_symbol": rep.pullback_plan.opt_symbol if rep.pullback_plan else None,
                    "opt_entry_limit": rep.pullback_plan.opt_entry_limit
                    if rep.pullback_plan
                    else None,
                    "opt_sl": rep.pullback_plan.opt_sl if rep.pullback_plan else None,
                    "opt_t1": rep.pullback_plan.opt_t1 if rep.pullback_plan else None,
                    "factors": [
                        {
                            "name": f.name,
                            "score": f.score,
                            "max": f.max_score,
                            "status": f.status,
                            "details": f.details,
                        }
                        for f in rep.factors
                    ],
                }
            )

    results.sort(key=lambda r: r["total_score"], reverse=True)
    return results[:top_n]


@router.get(
    "/api/v1/market/confluence-radar",
    tags=["Analysis", "Market"],
    response_model=DataListEnvelopeResponse,
)
async def get_confluence_radar(
    min_score: float = 65.0,
    top_n: int = 20,
    universe: Optional[str] = "FNO",
):
    """
    Get real-time Multi-Factor Confluence Radar (0-100 Scoreboard)
    with Pullback-to-Value Limit Entry Bands and Asymmetric R:R.
    """
    try:
        results = await asyncio.to_thread(
            _evaluate_confluence_radar_sync, min_score, top_n, universe or "FNO"
        )
        return {"status": "success", "count": len(results), "data": results}
    except Exception as exc:
        logger.error(f"[API] Failed to compute confluence radar: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/market/confluence/{symbol}",
    tags=["Analysis", "Market"],
    response_model=SymbolConfluenceResponse,
)
async def get_symbol_confluence(symbol: str, direction: Optional[str] = None):
    """
    Get detailed 0-100 Multi-Factor Confluence evaluation & Pullback Limit Entry plan for a specific symbol.
    """
    try:
        from engine.confluence_engine import evaluate_confluence
        from market.quotes import get_quote

        clean_s = symbol.upper().replace("NSE:", "").replace("BSE:", "").strip()
        q_map = await asyncio.to_thread(get_quote, [f"NSE:{clean_s}"])
        q = q_map.get(f"NSE:{clean_s}") or q_map.get(clean_s)
        if not q or not getattr(q, "last_price", 0.0):
            raise _HTTPException(status_code=404, detail=f"Live quote unavailable for {symbol}")

        ltp = float(q.last_price)
        vwap = float(getattr(q, "vwap", 0.0) or ltp)
        chg = float(getattr(q, "change_pct", 0.0) or 0.0)
        high = float(getattr(q, "high", ltp) or ltp)
        low = float(getattr(q, "low", ltp) or ltp)

        dir_choice = (
            direction.upper().strip()
            if direction
            else ("BULLISH" if (chg >= 0 and ltp >= vwap * 0.999) else "BEARISH")
        )
        raw_rvol = getattr(q, "rvol", None)
        if not raw_rvol:
            raw_rvol = getattr(q, "tod_rvol", None)
        rvol = float(raw_rvol) if raw_rvol and float(raw_rvol) > 0 else None
        raw_gap = getattr(q, "pre_open_gap_pct", None)
        if raw_gap is None:
            raw_gap = getattr(q, "gap_pct", None)
        gap = float(raw_gap) if raw_gap is not None else None
        sec_q = getattr(q, "sector_quadrant", None)
        rep = await asyncio.to_thread(
            evaluate_confluence,
            symbol=clean_s,
            direction=dir_choice,
            ltp=ltp,
            vwap=vwap,
            rvol=rvol,
            change_pct=chg,
            pre_open_gap_pct=gap,
            sector_quadrant=sec_q,
            day_high=high,
            day_low=low,
        )
        return {
            "status": "success",
            "symbol": rep.symbol,
            "direction": rep.direction,
            "total_score": rep.total_score,
            "is_qualified": rep.is_qualified,
            "headline": rep.headline,
            "summary": rep.summary,
            "pullback_plan": rep.pullback_plan.__dict__ if rep.pullback_plan else None,
            "factors": [
                {
                    "name": f.name,
                    "score": f.score,
                    "max": f.max_score,
                    "status": f.status,
                    "details": f.details,
                }
                for f in rep.factors
            ],
        }
    except _HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[API] Failed to evaluate confluence for {symbol}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/options/optimize-strike",
    tags=["Analysis", "Options"],
    response_model=DataDictEnvelopeResponse,
)
async def get_options_optimization(
    symbol: str,
    direction: str = "BULLISH",
    spot: Optional[float] = None,
    regime: str = "MOMENTUM_BREAKOUT",
    iv: Optional[float] = None,
    iv_percentile: Optional[float] = None,
    dte_days: float = 6.0,
    target_delta: Optional[float] = None,
    lot_size: int = 1,
):
    """
    Dynamically optimize options strike, Greeks surface (Delta, Gamma, Vega, Theta),
    and spread structure (Naked Buy vs Vertical Debit Spread) based on live spot & IV regime.
    """
    try:
        from engine.options_optimizer import optimize_option_contract
        from market.quotes import get_ltp

        ref_spot = float(spot or 0.0)
        if ref_spot <= 0:
            ref_spot = float(await asyncio.to_thread(get_ltp, symbol) or 0.0)
        if ref_spot <= 0:
            raise _HTTPException(
                status_code=400, detail=f"Valid underlying spot price required for {symbol}"
            )

        plan = await asyncio.to_thread(
            optimize_option_contract,
            symbol=symbol,
            direction=direction,
            spot=ref_spot,
            regime=regime,
            iv=iv,
            iv_percentile=iv_percentile,
            dte_days=dte_days,
            target_delta=target_delta,
            lot_size=lot_size,
        )
        return {"status": "success", "data": plan.to_dict()}
    except _HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[API] Options strike optimization failed for {symbol}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/market/cvd/{symbol}",
    tags=["Market", "Microstructure"],
    response_model=DataDictEnvelopeResponse,
)
async def get_symbol_cvd(symbol: str):
    """
    Get real-time Cumulative Volume Delta (CVD) footprint metrics, slope, and institutional absorption traps.
    """
    try:
        from engine.cvd_engine import get_cvd_metrics

        metrics = await asyncio.to_thread(get_cvd_metrics, symbol)
        return {"status": "success", "data": metrics.to_dict()}
    except Exception as exc:
        logger.error(f"[API] Failed to get CVD metrics for {symbol}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/market/index-internals",
    tags=["Market", "Analysis"],
    response_model=IndexInternalsResponse,
)
async def get_index_market_internals(index: str = "NIFTY"):
    """
    Get real-time index market internals: Advance/Decline (A/D) ratio, % > VWAP breadth,
    weighted heavyweight point contributions, and regime classification (Broad vs Head-Fake).
    """
    try:
        from engine.market_internals import compute_index_internals

        report = await asyncio.to_thread(compute_index_internals, index)
        return {"status": "success", "data": report.to_dict()}
    except Exception as exc:
        logger.error(f"[API] Failed to compute index internals for {index}: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/analysis/forensics/{symbol}",
    tags=["Analysis"],
    response_model=DataDictEnvelopeResponse,
)
async def get_forensic_audit(symbol: str):
    """
    Get forensic accounting quality, Beneish M-Score, Altman Z''-Score, and governance audit.
    """
    try:
        from analysis.forensic import audit_forensics

        result = await asyncio.to_thread(audit_forensics, symbol)
        return {"status": "success", "data": result.as_dict()}
    except Exception as exc:
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/market/stock-profile/{symbol}",
    tags=["Market"],
    response_model=DataDictEnvelopeResponse,
)
async def get_stock_profile(symbol: str):
    """
    Get canonical multi-dimensional segment profile, sector mapping, cap tier, and F&O status
    for any Indian equity, commodity, or currency.
    """
    try:
        from analysis.universe import get_stock_segment_profile

        profile = await asyncio.to_thread(get_stock_segment_profile, symbol)
        return {"status": "success", "data": profile}
    except Exception as exc:
        raise _HTTPException(status_code=500, detail=str(exc))


def _resolve_index_calibration_path() -> Path:
    from config.paths import app_data_path

    cal_path = app_data_path("calibration", "index_calibration.json")
    if not cal_path.exists():
        repo_cal = (
            Path(__file__).resolve().parent.parent.parent
            / "data"
            / "calibration"
            / "index_calibration.json"
        )
        if repo_cal.exists():
            cal_path = repo_cal
    return cal_path


def _load_calibration_json_sync() -> Optional[dict]:
    cal_path = _resolve_index_calibration_path()
    if not cal_path.exists():
        return None
    with open(cal_path, "r", encoding="utf-8") as f:
        return json.load(f)


@router.get(
    "/api/scanners/coiling-squeezes",
    tags=["Scanners", "Quant"],
    response_model=CoilingSqueezesResponse,
)
async def get_coiling_squeezes():
    """
    Get top compressed F&O setups coiled in Bollinger-Keltner TTM Squeeze,
    calibrated from 95-day historical dataset and live intraday metrics.
    """
    try:
        cal_data = await asyncio.to_thread(_load_calibration_json_sync)
        squeezes = (cal_data or {}).get("fno_coiling_squeezes", [])
        gen_at = (cal_data or {}).get("generated_at")
        return {
            "status": "success",
            "total_coiling": len(squeezes),
            "candidates": squeezes,
            "generated_at": gen_at,
        }
    except Exception as exc:
        logger.error(f"[API] Failed to get coiling squeezes: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/calibration/metrics",
    tags=["Observability", "Quant"],
    response_model=CalibrationMetricsResponse,
)
async def get_calibration_metrics():
    """
    Get empirical 95-day historical calibration metrics including
    TOD volume profiles, CPR geometry distributions, ADRs, and 5m ATRs.
    """
    try:
        cal_data = await asyncio.to_thread(_load_calibration_json_sync)
        if cal_data is None:
            return {"status": "UNAVAILABLE", "message": "Calibration file not found"}
        return {
            "status": "success",
            "version": cal_data.get("version"),
            "generated_at": cal_data.get("generated_at"),
            "provenance": cal_data.get("provenance"),
            "indices": cal_data.get("indices"),
            "fno_stock_count": len(cal_data.get("fno_stocks", {})),
            "coiling_squeezes_count": len(cal_data.get("fno_coiling_squeezes", [])),
        }
    except Exception as exc:
        logger.error(f"[API] Failed to get calibration metrics: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.post(
    "/api/calibration/run", tags=["Maintenance", "Quant"], response_model=CalibrationRunResponse
)
async def trigger_calibration(force: bool = False):
    """
    Trigger 95-day Fyers walk-forward historical model calibration in background.
    Fits TOD volume accumulation curve, CPR width percentiles, ADR, and TTM Squeeze compression.
    """
    try:
        from engine.calibration_runner import calibration_runner

        started, msg = await asyncio.to_thread(
            calibration_runner.trigger_calibration_async, force=force
        )
        return {
            "status": "RUNNING" if started else "BUSY",
            "message": msg,
            "timestamp": iso_ist_now(),
        }
    except Exception as exc:
        logger.error(f"[API] Failed to trigger calibration: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/calibration/status",
    tags=["Observability", "Quant"],
    response_model=CalibrationStatusResponse,
)
async def get_calibration_status():
    """
    Get live progress state and latest execution report for model calibration.
    """
    try:
        from engine.calibration_runner import calibration_runner

        status = await asyncio.to_thread(calibration_runner.get_status)
        is_stale = await asyncio.to_thread(calibration_runner.is_calibration_stale)
        return {
            "status": "success",
            "data": status.to_dict(),
            "is_stale": is_stale,
        }
    except Exception as exc:
        logger.error(f"[API] Failed to get calibration status: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.post("/api/v1/tools/position-size", tags=["Tools"])
async def post_position_sizing(req: _Request):
    """
    Calculate volatility risk-parity, half-kelly, or fixed fractional position sizing
    using explicit caller inputs (never manufacturing synthetic symbol/price/capital defaults).
    """
    try:
        body = await req.json()
        symbol = str(body.get("symbol") or "").strip()
        if not symbol:
            raise ValueError("symbol is required")
        if (
            body.get("entry_price") is None
            or body.get("stop_loss") is None
            or body.get("capital") is None
        ):
            raise ValueError("entry_price, stop_loss, and capital are required")
        entry_price = float(body["entry_price"])
        stop_loss = float(body["stop_loss"])
        capital = float(body["capital"])
        target_price = float(body["target_price"]) if body.get("target_price") is not None else None
        max_risk_pct = float(body["max_risk_pct"]) if body.get("max_risk_pct") is not None else 1.5
        sizing_model = str(body.get("sizing_model") or "atr_volatility")

        from engine.position_sizer import calculate_position_size

        res = await asyncio.to_thread(
            calculate_position_size,
            symbol=symbol,
            entry_price=entry_price,
            stop_loss=stop_loss,
            capital=capital,
            target_price=target_price,
            max_risk_pct=max_risk_pct,
            sizing_model=sizing_model,
        )
        return {"status": "success", "data": res.as_dict()}
    except Exception as exc:
        raise _HTTPException(status_code=400, detail=str(exc))


@router.get(
    "/api/v1/analytics/edge-playbook",
    tags=["Analysis", "Calibration"],
    response_model=EdgePlaybookResponse,
)
async def get_edge_playbook():
    """
    Empirical Trader Edge Playbook derived strictly from workspace walk-forward
    tournament reports, detector_performance.json, alerts.db, and oms.db TCO logs.
    """
    try:
        from engine.edge_playbook import build_edge_playbook

        playbook = await asyncio.to_thread(build_edge_playbook)
        return {"status": "success", "data": playbook}
    except Exception as exc:
        logger.error(f"[API] Failed to build edge playbook: {exc}", exc_info=True)
        raise _HTTPException(status_code=500, detail=str(exc))


@router.get(
    "/api/v1/alpha/vol-core",
    tags=["Analysis", "Alpha"],
    response_model=DataDictEnvelopeResponse,
)
async def get_alpha_vol_core(preset: str = "GLOBAL_4"):
    """Read-only persisted post-close vol-managed ETF core weights (GLOBAL_4 or DOMESTIC_3)."""
    from alpha.post_close_bundle import load_post_close_alpha_snapshots

    key = str(preset or "GLOBAL_4").strip().upper()
    if key not in ("GLOBAL_4", "DOMESTIC_3"):
        raise _HTTPException(status_code=400, detail="preset must be GLOBAL_4 or DOMESTIC_3")
    bundle = await asyncio.to_thread(load_post_close_alpha_snapshots)
    vol_map = bundle.get("vol_core") if isinstance(bundle, dict) else None
    if not isinstance(vol_map, dict) or key not in vol_map:
        return {
            "status": "ok",
            "data": {
                "status": "UNAVAILABLE",
                "provenance": "RESEARCH_ONLY_READ_ONLY",
                "preset": key,
                "reason": bundle.get("reason", "Vol-core snapshot unavailable."),
            },
        }
    return {"status": "ok", "data": vol_map[key]}


@router.get(
    "/api/v1/alpha/delivery-panic",
    tags=["Analysis", "Alpha"],
    response_model=DataDictEnvelopeResponse,
)
async def get_alpha_delivery_panic():
    """Read-only persisted post-close official NSE UDiFF CM delivery spike / churn-veto scan."""
    from alpha.post_close_bundle import load_post_close_alpha_snapshots

    bundle = await asyncio.to_thread(load_post_close_alpha_snapshots)
    section = bundle.get("delivery_panic") if isinstance(bundle, dict) else None
    if not isinstance(section, dict):
        return {
            "status": "ok",
            "data": {
                "status": "UNAVAILABLE",
                "provenance": "RESEARCH_ONLY_READ_ONLY",
                "reason": bundle.get("reason", "Delivery panic snapshot unavailable."),
            },
        }
    return {"status": "ok", "data": section}


@router.get(
    "/api/v1/alpha/uptrend-panic",
    tags=["Analysis", "Alpha"],
    response_model=DataDictEnvelopeResponse,
)
async def get_alpha_uptrend_panic():
    """Read-only persisted post-close F&O uptrend panic reversal scan (FLUSH_Z3 <= -2.5 & >SMA200)."""
    from alpha.post_close_bundle import load_post_close_alpha_snapshots

    bundle = await asyncio.to_thread(load_post_close_alpha_snapshots)
    section = bundle.get("uptrend_panic") if isinstance(bundle, dict) else None
    if not isinstance(section, dict):
        return {
            "status": "ok",
            "data": {
                "status": "UNAVAILABLE",
                "provenance": "RESEARCH_ONLY_READ_ONLY",
                "reason": bundle.get("reason", "Uptrend panic snapshot unavailable."),
            },
        }
    return {"status": "ok", "data": section}
