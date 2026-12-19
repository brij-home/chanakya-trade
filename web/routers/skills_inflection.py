"""
web/routers/skills_inflection.py
────────────────────────────────
Inflection-point scanning, EOD cache sync/precompute, decision matrix, and
contextual follow-up chat skill endpoints.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from web.routers.common import skill_err as _err, skill_ok as _ok

logger = logging.getLogger("chanakya.web.skills.inflection")
router = APIRouter()


class InflectionScanSkillRequest(BaseModel):
    universe: str = "multibagger_hunters"
    archetype: str = "ALL"
    timing: str = "ALL"
    horizon: str = "ALL"
    min_score: int = 40
    max_results: int = 40
    min_turnover_cr: float = 0.5
    cap_tier: str = "ALL"
    use_local_cache: bool = True
    sync_missing: bool = True
    exchange: str = "NSE"
    refresh: bool = False


class InflectionSyncSkillRequest(BaseModel):
    universe: str = "nifty500"
    force: bool = False
    exchange: str = "NSE"


class InflectionPrecomputeSkillRequest(BaseModel):
    universe: str = "all_nse_liquid"
    min_turnover_cr: float = 0.5
    exchange: str = "NSE"
    force: bool = False


class InflectionDecisionSkillRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"
    force_refresh: bool = False


class InflectionChatSkillRequest(BaseModel):
    symbol: str
    question: str
    exchange: str = "NSE"
    matrix: Optional[dict[str, Any]] = None


_in_flight_inflection_scans: dict[str, Any] = {}
_in_flight_inflection_lock = asyncio.Lock()


@router.post("/inflection_scan")
@router.post("/scan_inflections")
async def skill_inflection_scan(req: InflectionScanSkillRequest):
    """
    Scan universe for stocks at high-asymmetry inflection points across VCP pivots,
    TTM squeezes, Stage 1->2 breakouts, SMC springs, and Sector RRG rotation.
    """
    from engine.analysis_cache import analysis_cache

    cache_key = (
        f"inflection_scan:{req.universe}:{req.archetype}:{req.timing}:{req.horizon}:"
        f"{req.min_score}:{req.max_results}:{req.min_turnover_cr}:{req.cap_tier}"
    )
    if req.use_local_cache and not req.refresh:
        cached = analysis_cache.get_macro(cache_key, max_age_seconds=300)
        if cached and isinstance(cached, dict):
            return _ok(cached)

    def _scan():
        from analysis.inflection_scanner import scan_inflections_universe

        res = scan_inflections_universe(
            universe=req.universe,
            archetype_filter=req.archetype,
            timing_filter=req.timing,
            horizon_filter=req.horizon,
            min_score=req.min_score,
            max_results=req.max_results,
            min_turnover_cr=req.min_turnover_cr,
            cap_tier_filter=req.cap_tier,
            use_local_cache=req.use_local_cache,
            bypass_inflection_cache=req.refresh,
            sync_missing=req.sync_missing and not req.refresh,
            exchange=req.exchange,
        )

        # Optional: Enrich top qualified candidates with live broker quotes if active
        try:
            from brokers.session import get_data_broker

            dbroker = get_data_broker()
            if dbroker and getattr(dbroker, "is_authenticated", lambda: False)():
                top_syms = [c.symbol for c in res.candidates[:15]]
                quotes = dbroker.get_quotes(top_syms)
                for c in res.candidates[:15]:
                    q = quotes.get(c.symbol) or quotes.get(f"NSE:{c.symbol}")
                    if q and getattr(q, "last_price", 0) > 0:
                        c.ltp = round(float(q.last_price), 2)
                        if hasattr(q, "change_pct") and q.change_pct is not None:
                            c.day_change_pct = round(float(q.change_pct), 2)
        except Exception as e_suppressed:
            logger.debug(f"[skills_inflection] Live quote enrichment skipped: {e_suppressed}")

        return res

    is_originator = False
    async with _in_flight_inflection_lock:
        if cache_key in _in_flight_inflection_scans:
            in_flight_task = _in_flight_inflection_scans[cache_key]
        else:
            in_flight_task = asyncio.create_task(asyncio.to_thread(_scan))
            _in_flight_inflection_scans[cache_key] = in_flight_task
            is_originator = True

    try:
        res = await in_flight_task
        res_dict = res.to_dict() if hasattr(res, "to_dict") else res
        if is_originator and req.use_local_cache:
            try:
                analysis_cache.save_macro(cache_key, res_dict, ttl_minutes=5)
            except Exception as e_suppressed:
                logger.debug(f"[skills_inflection] Macro cache write skipped: {e_suppressed}")
        return _ok(res_dict)
    except Exception as e:
        raise _err(str(e))
    finally:
        if is_originator:
            async with _in_flight_inflection_lock:
                _in_flight_inflection_scans.pop(cache_key, None)


@router.post("/inflection_sync")
async def skill_inflection_sync(req: InflectionSyncSkillRequest):
    """Synchronize EOD daily historical data for a universe into the local SQLite store."""

    def _sync():
        from analysis.universe import resolve_dynamic_universe
        from engine.eod_store import sync_universe_eod

        symbols, _ = resolve_dynamic_universe(req.universe, max_stocks=3000)
        return sync_universe_eod(symbols, force=req.force, exchange=req.exchange)

    try:
        res = await asyncio.to_thread(_sync)
        return _ok(res)
    except Exception as e:
        raise _err(str(e))


@router.post("/inflection_precompute")
@router.post("/precompute_inflections")
async def skill_inflection_precompute(req: Optional[InflectionPrecomputeSkillRequest] = None):
    """
    Precomputes the entire universe into the persistent SQLite inflection_daily_cache table
    for instant sub-25ms scans across 1,200+ liquid equities.
    """
    try:
        from analysis.inflection_scanner import scan_inflections_universe
        from engine.eod_store import count_cached_inflections

        u = req.universe if req else "all_nse_liquid"
        min_to = req.min_turnover_cr if req else 0.5
        exch = req.exchange if req else "NSE"

        def _do_precompute():
            return scan_inflections_universe(
                universe=u,
                archetype_filter="ALL",
                timing_filter="ALL",
                horizon_filter="ALL",
                min_score=40,
                max_results=150,
                min_turnover_cr=min_to,
                use_local_cache=True,
                sync_missing=False,
                exchange=exch,
            )

        res = await asyncio.to_thread(_do_precompute)
        cached_count = count_cached_inflections(max_age_hours=24.0)
        return _ok(
            {
                "status": "PRECOMPUTE_COMPLETE",
                "universe": u,
                "qualified_count": res.total_qualified,
                "total_cached": cached_count,
                "execution_time_seconds": res.execution_time_seconds,
                "cache_state": res.cache_state,
            }
        )
    except Exception as e:
        raise _err(str(e))


@router.get("/eod_store_status")
@router.post("/eod_store_status")
def skill_eod_store_status():
    """Returns high-level statistics and health of the local SQLite EOD & Fundamentals store."""
    try:
        from engine.eod_store import get_store_statistics

        stats = get_store_statistics()
        return _ok(stats)
    except Exception as e:
        raise _err(str(e))


@router.get("/inflection_universes")
@router.post("/inflection_universes")
def skill_inflection_universes():
    """Returns available universe presets for inflection scanning with stock counts."""
    try:
        from analysis.inflection_scanner import get_inflection_universes

        universes = get_inflection_universes()
        return _ok({"universes": universes, "total_universes": len(universes)})
    except Exception as e:
        raise _err(str(e))


@router.post("/inflection_decision")
async def skill_inflection_decision(req: InflectionDecisionSkillRequest):
    """Generate the AI 5W+H Conclusive Decision Matrix for a stock at an inflection point."""

    def _decision():
        from analysis.inflection_ai import generate_inflection_decision

        return generate_inflection_decision(
            symbol=req.symbol,
            exchange=req.exchange,
            force_refresh=req.force_refresh,
        )

    try:
        res = await asyncio.to_thread(_decision)
        return _ok(res.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.post("/inflection_chat")
async def skill_inflection_chat(req: InflectionChatSkillRequest):
    """Ask follow-up questions connecting macro, fundamental, and microstructural dots."""

    def _chat():
        from analysis.inflection_ai import answer_inflection_chat

        return answer_inflection_chat(
            symbol=req.symbol,
            question=req.question,
            matrix_data=req.matrix,
            exchange=req.exchange,
        )

    try:
        res = await asyncio.to_thread(_chat)
        return _ok(res)
    except Exception as e:
        raise _err(str(e))
