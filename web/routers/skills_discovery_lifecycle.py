"""
web/routers/skills_discovery_lifecycle.py
─────────────────────────────────────────
Magic Trend, thematic baskets, portfolio doctor, proven prompts, trade lifecycle
& trailing ratchet, high-conviction scanner, taxonomy, big move, execution gate,
Telegram opportunity dispatch, sector drilldown, and trending market movers.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from config.constants import IST_ZONE
from web.routers.common import skill_err as _err, skill_ok as _ok

logger = logging.getLogger("chanakya.web.skills.discovery")
router = APIRouter()


class MagicTrendSkillRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"


class ThematicBasketScanSkillRequest(BaseModel):
    basket_id: str = "mayer_100_baggers"
    min_score: int = 50
    max_results: int = 15
    exchange: str = "NSE"


@router.post("/magic_trend")
def skill_magic_trend(req: MagicTrendSkillRequest):
    """3-Axis (X: Quality, Y: Growth, Z: Timing/Value) Super-Investor & Magic Trend evaluation."""
    try:
        from analysis.magic_trend import calculate_magic_trend_score

        report = calculate_magic_trend_score(req.symbol, exchange=req.exchange)
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.post("/thematic_baskets/scan")
def skill_thematic_baskets_scan(req: ThematicBasketScanSkillRequest):
    """Scans institutional thematic baskets (100-Baggers, Lynch GARP, Capex, CAN SLIM)."""
    try:
        from analysis.thematic_baskets import scan_thematic_basket

        result = scan_thematic_basket(
            basket_id=req.basket_id,
            min_score=req.min_score,
            max_results=req.max_results,
            exchange=req.exchange,
        )
        return _ok(result.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.get("/thematic_baskets/list")
@router.post("/thematic_baskets/list")
def skill_thematic_baskets_list():
    """Lists all 6 institutional thematic baskets with philosophy, target CAGR, and criteria."""
    try:
        from analysis.thematic_baskets import list_all_thematic_baskets

        baskets = list_all_thematic_baskets()
        return _ok({"baskets": baskets, "total_baskets": len(baskets)})
    except Exception as e:
        raise _err(str(e))


@router.get("/portfolio/doctor")
@router.post("/portfolio/doctor")
async def skill_portfolio_doctor():
    """
    Full AI Health Diagnosis on connected broker holdings:
    Stage 4 dead-money detection, HHI concentration risks, tax-loss harvesting, and rebalancing.
    """
    try:
        from engine.portfolio_doctor import diagnose_portfolio

        report = await asyncio.to_thread(diagnose_portfolio)
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.get("/prompts/proven")
@router.post("/prompts/proven")
def skill_prompts_proven():
    """Returns curated, proven institutional super-investor prompts for 1-click execution."""
    try:
        prompts = [
            {
                "category": "💎 100-Baggers & Compounders",
                "title": "Christopher Mayer 100-Baggers Screen",
                "prompt": "Scan NIFTY Microcap 250 for Christopher Mayer 100-Bagger candidates with ROCE > 20% and small market cap runway.",
                "action": "thematic_baskets_scan",
                "basket_id": "mayer_100_baggers",
            },
            {
                "category": "🚀 Growth at Reasonable Price (GARP)",
                "title": "Peter Lynch Fast-Growers",
                "prompt": "Find top Peter Lynch GARP stocks with PEG < 1.0, EPS growth > 25%, and VCP pivot breakout.",
                "action": "thematic_baskets_scan",
                "basket_id": "lynch_garp_fast_growers",
            },
            {
                "category": "🏗️ Capex & Order Books",
                "title": "Mega Order-Book Titans",
                "prompt": "Show companies with Order Book to Market Cap > 1.5x in Defence, Railways, and Power Grid with clean forensics.",
                "action": "thematic_baskets_scan",
                "basket_id": "order_book_powerhouses",
            },
            {
                "category": "🛡️ Portfolio Optimization",
                "title": "Run AI Portfolio Doctor",
                "prompt": "Diagnose my connected broker portfolio for Stage 4 dead-money holdings, concentration risk, and tax-loss harvesting opportunities.",
                "action": "portfolio_doctor",
            },
            {
                "category": "📈 Momentum & Breakouts",
                "title": "William O'Neil CAN SLIM Leaders",
                "prompt": "Scan for CAN SLIM momentum leaders trading within 15% of 52-week new highs with institutional volume surges.",
                "action": "thematic_baskets_scan",
                "basket_id": "canslim_high_momentum",
            },
        ]
        return _ok({"prompts": prompts, "total_prompts": len(prompts)})
    except Exception as e:
        raise _err(str(e))


class LifecycleSkillRequest(BaseModel):
    symbol: str
    entry_price: float
    initial_stop_loss: float
    current_ltp: Optional[float] = None
    position_type: str = "LONG"
    exchange: str = "NSE"
    mode: str = "SWING"
    is_0dte: bool = False


@router.post("/lifecycle")
def skill_lifecycle(req: LifecycleSkillRequest):
    """Audit active trade health, R-multiple payoff, 2R breakeven shift, and trailing stops."""
    try:
        from engine.trade_lifecycle import audit_position_lifecycle

        curr_hour = datetime.now(IST_ZONE).hour
        report = audit_position_lifecycle(
            symbol=req.symbol,
            entry_price=req.entry_price,
            initial_stop_loss=req.initial_stop_loss,
            current_ltp=req.current_ltp,
            position_type=req.position_type,
            exchange=req.exchange,
            mode=req.mode,
            is_0dte=req.is_0dte,
            current_hour=curr_hour,
        )
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))


class RatchetTrailSkillRequest(BaseModel):
    symbol: str
    current_price: float
    entry_price: float
    initial_stop_loss: float
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    atr_14: Optional[float] = None
    high_watermark: Optional[float] = None
    low_watermark: Optional[float] = None
    position_type: str = "LONG"
    atr_multiplier: float = 2.5
    current_stop: Optional[float] = None
    cost_buffer_pct: float = 0.002
    is_option: Optional[bool] = None
    option_wick_buffer_pct: float = 0.025
    actor: str = "API_USER"


@router.post("/lifecycle/ratchet_trail")
def skill_lifecycle_ratchet_trail(req: RatchetTrailSkillRequest):
    """Automated multi-stage trailing stop-loss ratchet (T1 -> BE, T2 -> T1, Runner -> ATR)."""
    try:
        from engine.trade_lifecycle import auto_ratchet_chandelier_trailing_stop

        res = auto_ratchet_chandelier_trailing_stop(
            symbol=req.symbol,
            current_price=req.current_price,
            entry_price=req.entry_price,
            initial_stop_loss=req.initial_stop_loss,
            target_1=req.target_1,
            target_2=req.target_2,
            atr_14=req.atr_14,
            high_watermark=req.high_watermark,
            low_watermark=req.low_watermark,
            position_type=req.position_type,
            atr_multiplier=req.atr_multiplier,
            current_stop=req.current_stop,
            cost_buffer_pct=req.cost_buffer_pct,
            is_option=req.is_option,
            option_wick_buffer_pct=req.option_wick_buffer_pct,
            actor=req.actor,
        )
        return _ok(res)
    except Exception as e:
        raise _err(str(e))


class TopConvictionSkillRequest(BaseModel):
    universe: str = "auto_market_aware"
    exchange: str = "NSE"
    top_n: int = 10
    refresh: bool = False


@router.post("/top_conviction")
@router.post("/high_conviction")
async def skill_top_conviction(req: TopConvictionSkillRequest):
    """Scan universe and return Top N high-conviction opportunities across SMC, VPA, Minervini, and RRG."""
    try:
        from analysis.high_conviction import scan_high_conviction_opportunities

        res = await asyncio.to_thread(
            scan_high_conviction_opportunities,
            universe=req.universe,
            exchange=req.exchange,
            top_n=req.top_n,
            use_cache=not req.refresh,
        )
        return _ok(res.to_dict())
    except Exception as e:
        raise _err(str(e))


@router.get("/universe_categories")
@router.get("/taxonomy")
@router.post("/universe_categories")
@router.post("/taxonomy")
def skill_universe_categories():
    """Get all structured institutional equity sectors and thematic presets with counts and icons."""
    try:
        from analysis.universe import get_taxonomy_categories

        categories = get_taxonomy_categories()
        return _ok({"categories": categories})
    except Exception as e:
        raise _err(str(e))


class BigMoveSkillRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"


@router.post("/big_move")
def skill_big_move(req: BigMoveSkillRequest):
    """Predict high-probability large move direction using TTM Squeeze, Options OI, and Volume Expansion."""
    try:
        from analysis.big_move import predict_large_move

        report = predict_large_move(symbol=req.symbol.upper(), exchange=req.exchange)
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))


class ExecutionGateSkillRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"
    notify_telegram: bool = False


@router.post("/execution_gate")
async def skill_execution_gate(req: ExecutionGateSkillRequest):
    """Evaluate strategic setup quality vs tactical execution readiness."""
    try:
        from analysis.execution_gate import evaluate_execution_gate

        report = await asyncio.to_thread(
            evaluate_execution_gate,
            symbol=req.symbol.upper(),
            exchange=req.exchange,
            notify_telegram=req.notify_telegram,
        )
        return _ok(report.to_dict())
    except Exception as e:
        raise _err(str(e))


class ScanAlertSkillRequest(BaseModel):
    universe: str = "auto_market_aware"
    top_n: int = 5
    exchange: str = "NSE"
    notify_telegram: bool = True


@router.post("/scan_and_alert")
async def skill_scan_and_alert(req: ScanAlertSkillRequest):
    """Scan universe, evaluate two-tier execution readiness, and push Telegram notifications."""
    try:
        from analysis.execution_gate import scan_and_alert_execution_candidates

        candidates = await asyncio.to_thread(
            scan_and_alert_execution_candidates,
            universe=req.universe,
            top_n=req.top_n,
            exchange=req.exchange,
            notify_telegram=req.notify_telegram,
        )
        return _ok(
            {
                "universe": req.universe,
                "total_candidates": len(candidates),
                "candidates": [c.to_dict() for c in candidates],
            }
        )
    except Exception as e:
        raise _err(str(e))


class SendOpportunityTelegramRequest(BaseModel):
    opportunity: dict[str, object] = {}


@router.post("/send_opportunity_telegram")
@router.post("/telegram/send_opportunity")
async def skill_send_opportunity_telegram(req: SendOpportunityTelegramRequest):
    """Format and dispatch an actionable High-Conviction Opportunity alert to Telegram."""
    try:
        from bot.telegram_bot import dispatch_audited_system_push
        from engine.auto_alert_engine import auto_alert_engine

        ingested = None
        try:
            ingested = await asyncio.to_thread(
                auto_alert_engine.ingest_execution_gate_report, req.opportunity
            )
        except Exception as e_suppressed:
            logger.debug(
                f"[skills_discovery] AutoAlert ingestion skipped on manual opportunity push: {e_suppressed}"
            )

        sym = req.opportunity.get("symbol", "")
        summary_msg = (
            f"🎯 <b>High-Conviction Opportunity</b>: <code>{sym}</code> | "
            f"Bias={req.opportunity.get('direction') or req.opportunity.get('verdict', 'N/A')} | "
            f"Entry={req.opportunity.get('entry_price') or req.opportunity.get('entry', 'N/A')} | "
            f"SL={req.opportunity.get('stop_loss', 'N/A')} | "
            f"Target={req.opportunity.get('target_1') or req.opportunity.get('target', 'N/A')}"
        )
        sent = await asyncio.to_thread(
            dispatch_audited_system_push,
            summary_msg,
            channel_source="web.skills.send_opportunity_telegram",
            parse_mode="HTML",
            alert_id=getattr(ingested, "alert_id", None),
        )
        return _ok(
            {
                "status": "sent" if sent else "suppressed",
                "symbol": sym,
                "alert_id": getattr(ingested, "alert_id", None),
            }
        )
    except Exception as e:
        raise _err(str(e))


class SectorDrilldownSkillRequest(BaseModel):
    sector: str
    exchange: str = "NSE"
    refresh: bool = False


@router.post("/sector_drilldown")
@router.post("/sector_stocks")
@router.post("/sector_breakdown")
async def skill_sector_drilldown(req: SectorDrilldownSkillRequest):
    """Quantitative Sector Deep Dive: parent sector RRG + constituent stock diagnostics."""

    def _compute_sector_drilldown():
        from analysis.high_conviction import scan_high_conviction_opportunities
        from analysis.sector_rotation import get_sector_rrg_matrix
        from analysis.universe import resolve_sector_taxonomy

        canonical_key, sector_info = resolve_sector_taxonomy(req.sector)
        rrg_matrix = get_sector_rrg_matrix(use_cache=not req.refresh)
        rrg_list = rrg_matrix.sectors if hasattr(rrg_matrix, "sectors") else rrg_matrix
        sector_rrg = None
        if isinstance(rrg_list, list):
            for s in rrg_list:
                s_dict = s.as_dict() if hasattr(s, "as_dict") else s if isinstance(s, dict) else {}
                sec_name = s_dict.get("sector", "").lower()
                sec_sym = s_dict.get("symbol", "")
                if (
                    sec_name == canonical_key
                    or canonical_key in sec_name
                    or sec_sym == sector_info.get("index_symbol")
                ):
                    sector_rrg = s_dict
                    break

        if not sector_rrg:
            sector_rrg = {
                "sector": sector_info["name"],
                "symbol": sector_info.get("index_symbol", "^NSEI"),
                "rs_ratio": None,
                "rs_momentum": None,
                "quadrant": "UNAVAILABLE",
                "day_change_pct": None,
                "benchmark_change_pct": None,
                "relative_strength": None,
                "available": False,
                "reason": "Sufficient benchmark and sector price history was not available.",
            }

        scan_res = scan_high_conviction_opportunities(
            universe=canonical_key, top_n=30, use_cache=not req.refresh
        )
        opportunities = [opp.to_dict() for opp in scan_res.opportunities]
        total_stocks = len(opportunities)
        ready_count = sum(1 for o in opportunities if o.get("eligibility_status") == "READY")
        stalk_count = sum(1 for o in opportunities if o.get("eligibility_status") == "STALK")
        stand_down_count = sum(
            1 for o in opportunities if o.get("eligibility_status") == "STAND_DOWN"
        )
        stage_2_count = sum(
            1 for o in opportunities if o.get("weinstein_stage") == "STAGE_2_MARKUP"
        )
        stage_2_pct = round((stage_2_count / max(1, total_stocks)) * 100, 1)
        return {
            "sector_id": canonical_key,
            "sector_name": sector_info["name"],
            "sector_icon": sector_info.get("icon", "🏢"),
            "index_symbol": sector_info.get("index_symbol", ""),
            "description": sector_info.get("description", ""),
            "rrg": sector_rrg,
            "breadth": {
                "total_stocks": total_stocks,
                "ready_count": ready_count,
                "stalk_count": stalk_count,
                "stand_down_count": stand_down_count,
                "stage_2_pct": stage_2_pct,
            },
            "data_source": scan_res.data_source,
            "opportunities": opportunities,
        }

    try:
        result = await asyncio.to_thread(_compute_sector_drilldown)
        return _ok(result)
    except Exception as e:
        logger.exception(f"[skills_discovery] sector_drilldown failed for {req.sector}: {e}")
        raise _err(str(e))


class TrendingSkillRequest(BaseModel):
    limit: int = 10
    refresh: bool = False


@router.get("/trending")
@router.post("/trending")
@router.get("/market_movers")
@router.post("/market_movers")
async def skill_trending(req: Optional[TrendingSkillRequest] = None):
    """Dynamic live/EOD trending market tickers combining index anchors and screener movers."""
    try:
        from engine.analysis_cache import cache_get, cache_set
        from market.quotes import get_quote

        limit = req.limit if req else 10
        refresh = req.refresh if req else False

        if not refresh:
            cached = await asyncio.to_thread(
                cache_get, "dynamic_trending_tickers", namespace="market", max_age_seconds=300
            )
            if cached and isinstance(cached, list) and len(cached) > 0:
                return _ok({"items": cached[:limit]})

        candidates_meta = [
            {
                "symbol": "NIFTY",
                "inst": "NSE:NIFTY 50",
                "name": "NIFTY 50",
                "cmd": "quote NIFTY",
                "tag": "INDEX",
                "is_index": True,
            },
            {
                "symbol": "BANKNIFTY",
                "inst": "NSE:NIFTY BANK",
                "name": "BANK NIFTY",
                "cmd": "quote BANKNIFTY",
                "tag": "INDEX",
                "is_index": True,
            },
        ]
        try:
            from market.fyers_screener_funnel import get_fyers_screener_focus_snapshot

            scr_snap = await asyncio.to_thread(get_fyers_screener_focus_snapshot, include_eod=False)
            if scr_snap and scr_snap.provenance != "UNAVAILABLE":
                for sym in list(scr_snap.intraday_movers or [])[: max(limit, 8)]:
                    if sym in ("NIFTY", "BANKNIFTY"):
                        continue
                    cand = (scr_snap.candidates or {}).get(sym)
                    tag = (
                        cand.fut_oi_bias.replace("_", " ")
                        if (cand and getattr(cand, "fut_oi_bias", ""))
                        else (cand.direction if cand else "MOVER")
                    )
                    candidates_meta.append(
                        {
                            "symbol": sym,
                            "inst": f"NSE:{sym}",
                            "name": sym,
                            "cmd": f"analyze {sym}",
                            "tag": tag,
                            "is_index": False,
                        }
                    )
        except Exception as e_scr:
            logger.debug(f"[skills_discovery] Trending live screener lookup skipped: {e_scr}")

        if len(candidates_meta) <= 2:
            try:
                from market.active_stocks import get_most_active

                act = await asyncio.to_thread(get_most_active, by="turnover", limit=6)
                for a in act or []:
                    sym = getattr(a, "symbol", "")
                    if sym and sym not in ("NIFTY", "BANKNIFTY"):
                        candidates_meta.append(
                            {
                                "symbol": sym,
                                "inst": f"NSE:{sym}",
                                "name": sym,
                                "cmd": f"analyze {sym}",
                                "tag": "MOST ACTIVE",
                                "is_index": False,
                            }
                        )
            except Exception as e_act:
                logger.debug(f"[skills_discovery] Trending active_stocks fallback skipped: {e_act}")

        instruments = [c["inst"] for c in candidates_meta]
        quotes = {}
        try:
            quotes = await asyncio.to_thread(get_quote, instruments)
        except Exception as e_suppressed:
            logger.debug(f"[skills_discovery] Trending quotes fetch failed: {e_suppressed}")

        items = []
        for c in candidates_meta:
            q = quotes.get(c["inst"])
            ltp = float(q.last_price) if q and q.last_price else 0.0
            chg_pct = float(q.change_pct) if q and q.change_pct is not None else 0.0
            items.append(
                {
                    "symbol": c["symbol"],
                    "name": c["name"],
                    "ltp": round(ltp, 2),
                    "change_pct": round(chg_pct, 2),
                    "tag": c["tag"],
                    "cmd": c["cmd"],
                    "is_index": c["is_index"],
                }
            )

        if items:
            await asyncio.to_thread(
                cache_set, "dynamic_trending_tickers", items, namespace="market", ttl_minutes=5
            )

        return _ok({"items": items[:limit]})
    except Exception as e:
        logger.exception(f"[skills_discovery] trending failed: {e}")
        raise _err(str(e))
