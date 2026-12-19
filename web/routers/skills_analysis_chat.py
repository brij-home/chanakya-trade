"""
web/routers/skills_analysis_chat.py
───────────────────────────────────
Multi-agent analyze/deep_analyze, SSE analyze stream, morning brief,
pre-market battle plan, EOD report, session-aware chat, and quick_analyze skills.
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent.tools import _serialise
from web.routers.common import (
    normalize_symbol_and_exchange as _normalize_symbol_and_exchange,
    skill_err as _err,
)
from web.schemas import AnalyzeRequest, ChatRequest, HintRequest
from web.services.chat_sessions import (
    _ActiveAnalysisHub,
    _active_streams,
    _chat_sessions,
    _in_flight_hubs,
    _in_flight_hubs_lock,
)

logger = logging.getLogger("chanakya.web.skills.analysis_chat")
router = APIRouter()


@router.post("/analyze")
async def skill_analyze(req: AnalyzeRequest):
    """
    7-analyst multi-agent analysis with bull/bear debate and 3 trade plans.

    Pipeline:
      Phase 1 — 7 analysts (Technical, Fundamental, Options, News/Macro,
                 Sentiment, Sector Rotation, Risk) run in parallel
      Phase 2 — Bull vs Bear researcher debate (2 rounds)
      Phase 3 — Fund Manager synthesizes final verdict + recommendation

    Returns the full text report plus structured trade plans.
    NOTE: Involves multiple LLM calls. Expect 30-90 seconds.
    """
    try:
        from engine.analysis_cache import analysis_cache

        sym, exch = _normalize_symbol_and_exchange(req.symbol, req.exchange)

        # Check cache immediately if not forcing fresh run (0 tokens, <1ms)
        if not req.force:
            cached = analysis_cache.get_analysis(sym, exch, req.channel)
            if cached:
                return {
                    "status": "ok",
                    "data": {
                        "symbol": sym,
                        "exchange": exch,
                        "channel": req.channel,
                        "report": cached["report"],
                        "trade_plans": cached["trade_plans"],
                        "cached": True,
                        "age_seconds": cached["age_seconds"],
                        "tokens_saved": 4500,
                    },
                }

        # Check spot price for fresh run
        spot = None
        try:
            from market.quotes import get_quote

            q = await asyncio.to_thread(get_quote, [f"{exch}:{sym}"])
            if q:
                spot = list(q.values())[0].last_price
            if exch == "NSE" and (not spot or spot <= 0):
                # Cross-exchange fallback: if no quote on NSE, try BSE
                q_bse = await asyncio.to_thread(get_quote, [f"BSE:{sym}"])
                if q_bse and list(q_bse.values())[0].last_price > 0:
                    exch = "BSE"
                    spot = list(q_bse.values())[0].last_price
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        from agent.tools import build_registry
        from agent.core import get_deep_provider, get_fast_provider
        from agent.multi_agent import MultiAgentAnalyzer
        from agent.prompts import get_channel_hint

        registry = build_registry()
        deep_provider = get_deep_provider(registry=registry)
        fast_provider = get_fast_provider(registry=registry, deep_provider=deep_provider)
        analyzer = MultiAgentAnalyzer(
            registry=registry,
            llm_provider=deep_provider,
            fast_llm_provider=fast_provider,
            verbose=False,
        )

        # Inject channel format hint before analysis (#179)
        channel_hint = get_channel_hint(req.channel)
        analyzer.user_hints.put(channel_hint)

        report = await asyncio.to_thread(analyzer.analyze, sym, exch)
        trade_plans = _serialise(getattr(analyzer, "last_trade_plans", {}))

        # Save to persistent cache with 15-minute TTL
        try:
            analysis_cache.save_analysis(
                symbol=sym,
                exchange=exch,
                channel=req.channel,
                spot_price=spot or 0.0,
                report=report,
                trade_plans=trade_plans,
                analyst_signals=_serialise(getattr(analyzer, "last_signals", [])),
                ttl_minutes=15,
            )
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        return {
            "status": "ok",
            "data": {
                "symbol": sym,
                "exchange": exch,
                "channel": req.channel,
                "report": report,
                "trade_plans": trade_plans,
                "cached": False,
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.get("/analyze/ping")
async def skill_analyze_ping():
    """Quick SSE test — emits 3 events then closes."""

    async def _gen():
        for i in range(3):
            yield f"data: {json.dumps({'type': 'ping', 'i': i})}\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/analyze/stream")
async def skill_analyze_stream(symbol: str, exchange: str = "NSE", force: bool = False):
    """
    SSE stream of multi-agent analysis progress with smart caching.

    Events (text/event-stream):
      {"type":"started","symbol":"...","exchange":"...","stream_id":"..."}
      {"type":"cached","message":"...","age_seconds":120,"tokens_saved":4500}
      {"type":"analyst","name":"...","verdict":"...","confidence":70,"score":0.6,"error":null}
      {"type":"phase","phase":"debate"}
      {"type":"hint_ack","hint":"..."}
      {"type":"hint_applied","hint_text":"..."}
      {"type":"phase","phase":"synthesis"}
      {"type":"done","symbol":"...","exchange":"...","report":"...","trade_plans":{...},"cached":bool}
      {"type":"error","message":"..."}
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    sym, exch = _normalize_symbol_and_exchange(symbol, exchange)
    stream_id = f"{sym}_{exch}_{uuid4().hex[:8]}"

    hub_key = f"{sym}_{exch}"
    async with _in_flight_hubs_lock:
        is_leader = False
        if not force and hub_key in _in_flight_hubs:
            hub = _in_flight_hubs[hub_key]
            hub.subscribers.add(queue)
            if hub.analyzer:
                _active_streams[stream_id] = hub.analyzer
        else:
            hub = _ActiveAnalysisHub(sym, exch, stream_id)
            _in_flight_hubs[hub_key] = hub
            hub.subscribers.add(queue)
            is_leader = True

    def _cb(event: dict):
        hub.history.append(event)
        for q in list(hub.subscribers):
            asyncio.run_coroutine_threadsafe(q.put(event), loop)

    def _run():
        """Runs entirely in a background thread — no event loop blocking."""
        nonlocal exch
        try:
            import os as _os
            from engine.analysis_cache import analysis_cache
            from market.quotes import get_quote

            # Suppress interactive stdin prompts: if provider setup needs stdin, fail fast.
            _os.environ.setdefault("_CLI_BATCH_MODE", "1")

            # Check cache immediately if not forcing refresh (0 tokens, <1ms)
            if not force:
                cached = analysis_cache.get_analysis(sym, exch, "api")
                if cached:
                    _cb(
                        {
                            "type": "cached",
                            "message": f"⚡ Instant cache hit ({cached['age_seconds']}s old | 0 AI tokens used)",
                            "age_seconds": cached["age_seconds"],
                            "tokens_saved": 4500,
                        }
                    )
                    _cb(
                        {
                            "type": "done",
                            "symbol": sym,
                            "exchange": exch,
                            "report": cached["report"],
                            "trade_plans": cached["trade_plans"],
                            "cached": True,
                        }
                    )
                    return

            spot = None
            try:
                q = get_quote([f"{exch}:{sym}"])
                if q:
                    spot = list(q.values())[0].last_price
                if exch == "NSE" and (not spot or spot <= 0):
                    q_bse = get_quote([f"BSE:{sym}"])
                    if q_bse and list(q_bse.values())[0].last_price > 0:
                        exch = "BSE"
                        spot = list(q_bse.values())[0].last_price
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

            from agent.tools import build_registry
            from agent.core import get_deep_provider, get_fast_provider
            from agent.multi_agent import MultiAgentAnalyzer as _MAA

            registry = build_registry()
            deep_provider = get_deep_provider(registry=registry)
            fast_provider = get_fast_provider(registry=registry, deep_provider=deep_provider)
            analyzer = _MAA(
                registry=registry,
                llm_provider=deep_provider,
                fast_llm_provider=fast_provider,
                verbose=False,
                progress_callback=_cb,
            )

            hub.analyzer = analyzer
            # Register for mid-stream context injection (#113)
            _active_streams[stream_id] = analyzer
            _active_streams[hub.stream_id] = analyzer

            report = analyzer.analyze(sym, exch)
            trade_plans = _serialise(getattr(analyzer, "last_trade_plans", {}))

            # Save to persistent analysis cache
            try:
                analysis_cache.save_analysis(
                    symbol=sym,
                    exchange=exch,
                    channel="api",
                    spot_price=spot or 0.0,
                    report=report,
                    trade_plans=trade_plans,
                    analyst_signals=_serialise(getattr(analyzer, "last_signals", [])),
                    ttl_minutes=15,
                )
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

            _cb(
                {
                    "type": "done",
                    "symbol": sym,
                    "exchange": exch,
                    "report": report,
                    "trade_plans": trade_plans,
                    "cached": False,
                }
            )
        except Exception as exc:
            import traceback

            tb = traceback.format_exc()
            logger.error(f"Multi-Agent Analysis stream error for {sym}:\n{tb}")
            _cb({"type": "error", "message": str(exc), "detail": str(tb)})
        finally:

            async def _cleanup():
                async with _in_flight_hubs_lock:
                    _in_flight_hubs.pop(hub_key, None)
                _active_streams.pop(stream_id, None)
                _active_streams.pop(hub.stream_id, None)
                for q in list(hub.subscribers):
                    await q.put(None)

            asyncio.run_coroutine_threadsafe(_cleanup(), loop)

    async def _generator():
        try:
            if not is_leader:
                # Catch up the concurrent follower with already emitted events
                for past_event in list(hub.history):
                    yield f"data: {json.dumps(past_event)}\n\n"
            else:
                yield f"data: {json.dumps({'type': 'started', 'symbol': sym, 'exchange': exch, 'stream_id': stream_id})}\n\n"
                asyncio.ensure_future(loop.run_in_executor(None, _run))

            while True:
                event = await queue.get()
                if event is None:
                    break
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            hub.subscribers.discard(queue)

    return StreamingResponse(
        _generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/analyze/hint")
def skill_analyze_hint(req: HintRequest):
    """
    Inject user context into a running analysis (#113).

    If the analysis is still in analysts/debate phase, the hint is queued
    and will be included in the synthesis prompt. If synthesis has already
    started or the stream is gone, returns 'expired'.
    """
    hint = req.hint.strip()
    if not hint:
        return {"status": "ignored"}

    analyzer = _active_streams.get(req.stream_id)
    if not analyzer:
        return {"status": "expired"}

    if getattr(analyzer, "_synthesis_started", False):
        return {"status": "expired"}

    analyzer.user_hints.put(hint)
    if analyzer.progress_callback:
        analyzer.progress_callback({"type": "hint_ack", "hint": hint})
    return {"status": "queued"}


@router.post("/deep_analyze")
async def skill_deep_analyze(req: AnalyzeRequest):
    """
    11-LLM deep analysis — every analyst uses AI (not just Python rules).
    More thorough than /analyze but takes several minutes.
    NOTE: 11+ LLM calls. Expect 3-8 minutes.
    """
    try:
        from agent.tools import build_registry
        from agent.core import get_provider
        from agent.deep_agent import DeepAnalyzer

        sym, exch = _normalize_symbol_and_exchange(req.symbol, req.exchange)

        registry = build_registry()
        provider = get_provider(registry=registry)
        analyzer = DeepAnalyzer(registry, provider, verbose=False)
        report = await asyncio.to_thread(analyzer.analyze, sym, exch)

        return {
            "status": "ok",
            "data": {
                "symbol": sym,
                "exchange": exch,
                "report": report,
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/morning_brief")
async def skill_morning_brief():
    """
    Daily market brief: NIFTY snapshot, FII/DII flows, top news, breadth, events.
    Returns structured JSON — no AI narrative layer (fast, no LLM calls).
    """
    try:
        from market.indices import get_market_snapshot
        from market.flow_intel import get_flow_analysis
        from market.news import get_market_news
        from market.sentiment import get_market_breadth
        from market.events import get_upcoming_events

        def _fetch_brief():
            snap = get_market_snapshot()
            fl = get_flow_analysis()
            nw = get_market_news(n=5)
            br = get_market_breadth()
            ev = get_upcoming_events(days=7)
            gift = None
            try:
                from market.gift_nifty import get_gift_nifty

                gift = get_gift_nifty()
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
            battle_plan = None
            try:
                from market.indices import get_premarket_battle_plan

                battle_plan = get_premarket_battle_plan()
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
            return snap, fl, nw, br, ev, gift, battle_plan

        snapshot, flows, news, breadth, events, gift, battle_plan = await asyncio.to_thread(
            _fetch_brief
        )

        return {
            "status": "ok",
            "data": {
                "market_snapshot": _serialise(snapshot),
                "institutional_flows": _serialise(flows),
                "top_news": _serialise(news),
                "market_breadth": _serialise(breadth),
                "upcoming_events": _serialise(events),
                "premarket_bias": {
                    "gift_nifty": _serialise(gift) if gift else None,
                    "implied_gap_pct": getattr(gift, "implied_gap_pct", 0.0) if gift else 0.0,
                },
                "battle_plan": battle_plan or {},
            },
        }
    except Exception as e:
        raise _err(str(e))


@router.get("/premarket_battle_plan")
@router.post("/premarket_battle_plan")
async def skill_premarket_battle_plan():
    """
    Computes institutional Pre-Market Battle Plan for benchmark and major indices.
    Calculates Virgin CPR (Pivot, BC, TC, width %), Camarilla Pivots (H4, H3, L3, L4),
    and Previous Day Levels (PDH, PDL, PDC) with actionable trade blueprints before 09:15.
    """
    try:
        from config.constants import IST
        from market.indices import get_premarket_battle_plan

        plan = await asyncio.to_thread(get_premarket_battle_plan)
        return {
            "status": "ok",
            "data": {
                "battle_plan": plan,
                "as_of_ist": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            },
        }
    except Exception as e:
        raise _err(str(e))


class EODReportRequest(BaseModel):
    date: Optional[str] = None
    dispatch_telegram: bool = False
    chat_id: Optional[str] = None


@router.get("/eod_report")
@router.post("/eod_report")
async def skill_eod_report(req: Optional[EODReportRequest] = None):
    """
    Comprehensive End-Of-Day (EOD) institutional post-market audit report.
    Pillars: Scorecard & What Went Well, What Went Bad & RCA, What Could Have Been Better,
             Algorithmic Improvements, and Tomorrow's Strategic Recommendations.
    """
    try:
        import asyncio
        from engine.eod_report_generator import EODReportGenerator

        target_date = req.date if req else None
        dispatch = req.dispatch_telegram if req else False
        chat_id = req.chat_id if req else None

        def _generate():
            gen = EODReportGenerator()
            rep = gen.generate(target_date)
            json_p, md_p = gen.save_to_disk(rep)
            dispatched = False
            if dispatch:
                dispatched = gen.dispatch_to_telegram(rep, chat_id=chat_id)
            return rep.to_dict(), str(md_p), dispatched

        data, md_file, dispatched = await asyncio.to_thread(_generate)
        return {
            "status": "ok",
            "data": data,
            "markdown_path": md_file,
            "telegram_dispatched": dispatched,
        }
    except Exception as e:
        raise _err(str(e))


@router.post("/chat")
async def skill_chat(req: ChatRequest):
    """
    Multi-turn AI chat with the trading agent.

    The agent has access to all market tools (quotes, technicals, fundamentals,
    options, flows, news, portfolio) and can call them during the conversation.

    Sessions are keyed by session_id — use the same ID across calls to keep
    conversation context. Use a new ID (or call /chat/reset) to start fresh.

    Example:
        {"message": "Analyse RELIANCE for me", "session_id": "user-123"}
        {"message": "What does the options chain say?", "session_id": "user-123"}
    """
    try:
        import asyncio
        from agent.core import TradingAgent

        if _chat_sessions.get(req.session_id) is None:
            _chat_sessions.set(
                req.session_id,
                await asyncio.to_thread(TradingAgent, stream=False),
            )

        agent = _chat_sessions.get(req.session_id)
        response = await asyncio.to_thread(agent.chat, req.message)

        return {
            "status": "ok",
            "data": {
                "session_id": req.session_id,
                "response": response,
                "history_length": len(agent._history),
            },
        }
    except Exception as e:
        # Fallback to direct quantitative response
        try:
            from agent.core import TradingAgent

            fallback_agent = TradingAgent(stream=False)
            fallback_response = fallback_agent._fallback_chat(req.message, str(e))
        except Exception:
            fallback_response = (
                f"> ⚠️ **AI Assistant Notice**\n\n"
                f"Encountered temporary issue: `{str(e)}`\n\n"
                f"Please verify your AI API key in Settings or try a specific command like `analyze {req.message.upper()}`."
            )
        return {
            "status": "ok",
            "data": {
                "session_id": req.session_id,
                "response": fallback_response,
                "history_length": 1,
            },
        }


class ChatResetRequest(BaseModel):
    session_id: str = "default"


@router.post("/chat/reset")
def skill_chat_reset(req: ChatResetRequest):
    """Clear conversation history for a session (start fresh)."""
    _chat_sessions.delete(req.session_id)
    return {"status": "ok", "data": {"session_id": req.session_id, "cleared": True}}


# ── Quick Analyze (#153) ─────────────────────────────────────


class QuickAnalyzeRequest(BaseModel):
    symbol: str
    exchange: str = "NSE"


@router.post("/quick_analyze")
def skill_quick_analyze(req: QuickAnalyzeRequest):
    """
    Fast single-agent analysis — 1 LLM call, 3-5 seconds.
    Returns verdict, confidence, reasons, entry/SL/target.
    """
    try:
        from agent.quick_scan import QuickScanner

        scanner = QuickScanner()
        result = scanner.scan(req.symbol.upper(), req.exchange.upper())
        return {
            "status": "ok",
            "data": {
                "symbol": result.symbol,
                "verdict": result.verdict,
                "confidence": result.confidence,
                "reasons": result.reasons,
                "entry": result.entry,
                "sl": result.sl,
                "target": result.target,
                "ltp": result.ltp,
                "elapsed_ms": result.elapsed_ms,
                "error": result.error,
            },
        }
    except Exception as e:
        raise _err(str(e))
