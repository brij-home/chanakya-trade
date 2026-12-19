"""
web/routers/skills_incubation_compounders.py
────────────────────────────────────────────
Cycle incubation pipeline, institutional catalysts, century compounders,
cross-market SMT divergences, and pre-inflection dry-up early warning endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from market.instruments import canonical_symbol
from web.routers.common import skill_err as _err, skill_ok as _ok

logger = logging.getLogger("chanakya.web.skills.incubation")
router = APIRouter()


class IncubationAddSkillRequest(BaseModel):
    symbol: str
    name: Optional[str] = None
    sector: Optional[str] = "Broad Market"
    horizon: str = "MID_TERM"  # "SHORT_TERM" | "MID_TERM" | "LONG_TERM"
    cycle_state: str = "COILING_PIVOT"
    eta_days: int = 3
    eta_label: str = "2–5 Sessions"
    entry_pivot: float = 0.0
    current_price: float = 0.0
    stop_loss: float = 0.0
    target_1: float = 0.0
    target_2: float = 0.0
    target_moonshot: float = 0.0
    risk_reward_ratio: float = 2.5
    conviction_score: int = 75
    primary_archetype: str = "VCP_PIVOT_BREAKOUT"
    catalyst_badges: list[str] = []
    catalyst_summary: str = ""
    user_notes: str = ""


class IncubationPipelineSkillRequest(BaseModel):
    horizon: Optional[str] = "ALL"
    cycle_state: Optional[str] = "ALL"


class IncubationRemoveSkillRequest(BaseModel):
    symbol: str


class InstitutionalCatalystSkillRequest(BaseModel):
    symbol: str


@router.get("/incubation_pipeline")
@router.post("/incubation_pipeline")
def skill_incubation_pipeline(req: Optional[IncubationPipelineSkillRequest] = None):
    """
    Retrieves all retained setups in the persistent cycle incubation pipeline,
    optionally filtered by Horizon or Cycle State.
    """
    try:
        from engine.incubation_radar import get_incubated_candidates

        h = req.horizon if req else "ALL"
        c = req.cycle_state if req else "ALL"
        candidates = get_incubated_candidates(horizon_filter=h, cycle_state_filter=c)
        return _ok(
            {
                "total": len(candidates),
                "candidates": [item.to_dict() for item in candidates],
            }
        )
    except Exception as e:
        raise _err(str(e))


@router.post("/incubation_add")
def skill_incubation_add(req: IncubationAddSkillRequest):
    """Retains or updates a candidate setup in the persistent cycle incubation pipeline."""
    try:
        from engine.incubation_radar import add_to_incubation

        saved = add_to_incubation(req.model_dump())
        return _ok(saved.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.post("/incubation_remove")
def skill_incubation_remove(req: IncubationRemoveSkillRequest):
    """Removes a setup from the persistent cycle incubation pipeline."""
    try:
        from engine.incubation_radar import remove_from_incubation

        success = remove_from_incubation(req.symbol)
        return _ok({"symbol": req.symbol, "removed": success})
    except Exception as e:
        raise _err(str(e))


@router.post("/incubation_evaluate")
def skill_incubation_evaluate():
    """
    Evaluates all incubated candidates against latest price/volume milestones,
    auto-promoting coiling candidates to TRIGGER_READY upon breakout.
    """
    try:
        from engine.incubation_radar import evaluate_incubated_pipeline

        res = evaluate_incubated_pipeline()
        return _ok(res)
    except Exception as e:
        raise _err(str(e))


@router.get("/institutional_catalysts/{symbol}")
@router.post("/institutional_catalysts")
def skill_institutional_catalysts(
    symbol: Optional[str] = None,
    req: Optional[InstitutionalCatalystSkillRequest] = None,
):
    """
    Evaluates credit rating upgrades, FII/DII QoQ interest, promoter creeping acquisition,
    and de-pledging trajectory for an Indian equity ticker.
    """
    target_sym = (req.symbol if req and req.symbol else symbol or "").strip()
    if not target_sym:
        raise _err("symbol is required", 400)
    try:
        from analysis.institutional_catalysts import get_institutional_catalysts

        rep = get_institutional_catalysts(target_sym)
        return _ok(rep.to_dict())
    except Exception as e:
        raise _err(str(e))


class CenturyCompounderSkillRequest(BaseModel):
    symbol: Optional[str] = None
    universe: Optional[str | list[str]] = None
    min_score: int = 65
    top_n: int = 20
    use_cache: bool = True
    refresh: bool = False


class CenturySyncMarketSkillRequest(BaseModel):
    universe: str = "microcap250"


class PreInflectionEarlyWarningRequest(BaseModel):
    universe: Optional[str | list[str]] = None
    top_n: int = 10


@router.get("/century_compounders")
@router.post("/century_compounders")
async def skill_century_compounders(req: Optional[CenturyCompounderSkillRequest] = None):
    """
    Evaluates or scans for 100x+ Century Compounders using the Twin Engines model
    (PAT Growth × PE Expansion) and the 7 Dalal Street pillars.
    """
    try:
        from analysis.century_compounder import (
            evaluate_century_compounder,
            scan_century_compounders,
        )

        target_sym = req.symbol if req and req.symbol else None
        if target_sym:
            rep = await asyncio.to_thread(evaluate_century_compounder, target_sym)
            return _ok(rep.to_dict())

        universe = req.universe if req and req.universe else None
        min_score = req.min_score if req else 65
        top_n = req.top_n if req else 20
        use_cache = req.use_cache if req else True
        refresh = req.refresh if req else False
        reps = await asyncio.to_thread(
            scan_century_compounders,
            universe=universe,
            min_score=min_score,
            top_n=top_n,
            use_cache=use_cache,
            refresh=refresh,
        )
        return _ok({"candidates": [r.to_dict() for r in reps], "count": len(reps)})
    except Exception as e:
        logger.warning(f"[skills_incubation] century_compounders error: {e}")
        raise _err(str(e))


@router.post("/century_sync_market")
async def skill_century_sync_market(req: Optional[CenturySyncMarketSkillRequest] = None):
    """Syncs EOD/fundamentals and precomputes Century Compounder ratings into SQLite."""
    try:
        from analysis.century_compounder import sync_and_precompute_market_compounders

        u_name = req.universe if req else "microcap250"
        res = await asyncio.to_thread(sync_and_precompute_market_compounders, universe_name=u_name)
        return _ok(res)
    except Exception as e:
        raise _err(str(e))


@router.get("/scanner/smt_divergences")
@router.post("/scanner/smt_divergences")
async def skill_smt_divergences():
    """Cross-Market Smart Money Technique (SMT) Divergence Scanner."""
    try:
        from analysis.smt_scanner import scan_cross_market_smt_divergences

        res = await asyncio.to_thread(scan_cross_market_smt_divergences)
        return _ok(res)
    except Exception as e:
        raise _err(str(e))


@router.get("/pre_inflection_early_warning")
@router.post("/pre_inflection_early_warning")
async def skill_pre_inflection_early_warning(
    req: Optional[PreInflectionEarlyWarningRequest] = None,
):
    """Scans for early-warning Volume Dry-Up and Range Compression at Fair Value."""
    try:
        from engine.detectors.pre_inflection_dryup import detect_pre_inflection_dryup
        from market.history import get_ohlcv

        u_raw = req.universe if req and req.universe else None
        if isinstance(u_raw, str):
            from analysis.universe import resolve_dynamic_universe

            universe, _ = resolve_dynamic_universe(u_raw, max_stocks=100)
        elif isinstance(u_raw, list) and u_raw:
            universe = u_raw
        else:
            universe = [
                "TRENT",
                "DIXON",
                "KAYNES",
                "PREMIERENE",
                "WAAREEENER",
                "INOXWIND",
                "KPITTECH",
                "ZENTEC",
                "DATAPATTNS",
                "ARE&M",
                "NEWGEN",
                "RATEGAIN",
                "ASTRAL",
                "POLYCAB",
                "KALYANKJIL",
                "CDSL",
                "BSE",
                "MCX",
            ]
        top_n = req.top_n if req else 10

        def _do_early_warning_scan():
            alerts = []
            for sym in universe:
                clean_sym = canonical_symbol(sym)
                df = get_ohlcv(clean_sym, exchange="NSE", interval="day", days=60)
                if df is not None and len(df) >= 25:
                    ltp = float(df["close"].iloc[-1])
                    alt = detect_pre_inflection_dryup(clean_sym, df, ltp)
                    if alt:
                        alerts.append(alt.to_dict())
            return alerts[:top_n]

        alerts = await asyncio.to_thread(_do_early_warning_scan)
        return _ok({"alerts": alerts, "count": len(alerts)})
    except Exception as e:
        raise _err(str(e))
