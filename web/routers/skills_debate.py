"""
web/routers/skills_debate.py
────────────────────────────
Multi-Agent Adversarial Debate Arena snapshot endpoint.
Extracted cleanly from ``web/skills.py`` with truthfulness & TZ hardening:
- Uses ``config.constants.IST_ZONE`` (no host-local clock).
- Derives ``market_status`` from ``market.calendar.is_market_open()``.
- Never fabricates bullish narratives when FII/DII, SMC, Minervini, or Forensic
  feeds are unavailable.
- Routes unexpected errors through ``logger.exception`` instead of raw stderr tracebacks.
"""

from __future__ import annotations

import asyncio
import logging
import time as _time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from config.constants import IST_ZONE
from engine.shared_executors import get_io_executor
from web.routers.common import skill_err as _err, skill_ok as _ok

logger = logging.getLogger("chanakya.web.skills.debate")
router = APIRouter()


class DebateSnapshotRequest(BaseModel):
    symbol: Optional[str] = "RELIANCE"
    exchange: Optional[str] = "NSE"


@router.post("/debate")
@router.get("/debate_snapshot")
@router.post("/debate_snapshot")
async def skill_debate_snapshot(req: Optional[DebateSnapshotRequest] = None):
    try:
        return await asyncio.wait_for(asyncio.to_thread(_debate_snapshot_sync, req), timeout=16.0)
    except asyncio.TimeoutError:
        raise _err("Debate snapshot timed out waiting for market data feeds.", 504)


def _debate_snapshot_sync(req: Optional[DebateSnapshotRequest] = None):
    """
    Snapshot for the Multi-Agent Adversarial Debate Arena:
    Evaluates real quant engines (SMC market structure, Volume Profile, forensic accounting,
    and institutional flows) to produce conviction scores, Bull vs Bear arguments, and consensus trade levels.
    """
    try:
        from analysis.forensic import audit_forensics
        from analysis.market_structure import analyze_market_structure
        from analysis.multibagger import scan_multibagger_opportunity
        from analysis.volume_profile import analyze_volume_profile
        from market.calendar import is_market_open
        from market.indices import INDEX_INSTRUMENTS
        from market.quotes import get_ltp, get_quote
        from market.sentiment import get_fii_dii_data

        sym = (req.symbol if req and req.symbol else "RELIANCE").upper().strip()
        exch = (req.exchange if req and req.exchange else "NSE").upper().strip()
        is_index = sym in INDEX_INSTRUMENTS
        quote_sym = INDEX_INSTRUMENTS.get(sym, f"{exch}:{sym}")

        cache_key = f"debate_snapshot_{sym}_{exch}"
        try:
            from engine.analysis_cache import analysis_cache

            cached = analysis_cache.get_macro(cache_key)
            if cached and isinstance(cached, dict) and cached.get("symbol") == sym:
                return _ok(cached)
        except Exception as e_suppressed:
            logger.debug(f"[skills_debate] Macro cache read skipped: {e_suppressed}")

        quote_map = get_quote(quote_sym) or {}
        q_obj = (
            quote_map.get(quote_sym)
            or quote_map.get(f"{exch}:{sym}")
            or quote_map.get(sym)
            or (next(iter(quote_map.values()), None) if isinstance(quote_map, dict) else quote_map)
        )
        ltp = (
            (q_obj.get("ltp") or q_obj.get("last_price"))
            if isinstance(q_obj, dict)
            else (getattr(q_obj, "ltp", 0.0) or getattr(q_obj, "last_price", 0.0))
        ) or get_ltp(quote_sym)
        if not ltp or ltp <= 0:
            from market.indices import get_index

            try:
                idx = get_index(sym)
                if idx and getattr(idx, "last_price", 0) > 0:
                    ltp = float(idx.last_price)
            except Exception as e_suppressed:
                logger.debug(f"[skills_debate] Index LTP fallback failed: {e_suppressed}")

            if not ltp or ltp <= 0:
                from market.history import get_ohlcv

                df_last = get_ohlcv(sym, exchange=exch, interval="day", days=5)
                if df_last is not None and not df_last.empty and "close" in df_last.columns:
                    ltp = float(df_last["close"].iloc[-1])

        if not ltp or ltp <= 0:
            return _err(
                f"Market quote and price history unavailable for {exch}:{sym}. Real-time quote required.",
                404,
            )

        ms = None
        vp = None
        fa = None
        mb = None
        flows = None

        executor = get_io_executor()
        deadline = _time.monotonic() + 5.5
        fut_ms = executor.submit(analyze_market_structure, sym, exchange=exch)
        fut_vp = executor.submit(analyze_volume_profile, sym, exchange=exch)
        fut_fa = None if is_index else executor.submit(audit_forensics, sym)
        fut_mb = (
            None if is_index else executor.submit(scan_multibagger_opportunity, sym, exchange=exch)
        )
        fut_flows = executor.submit(get_fii_dii_data, days=1)

        def _wait(fut, cap=4.5):
            if fut is None:
                return None
            rem = max(0.05, min(cap, deadline - _time.monotonic()))
            return fut.result(timeout=rem)

        for attr_name, fut, cap in (
            ("ms", fut_ms, 4.5),
            ("vp", fut_vp, 4.5),
            ("fa", fut_fa, 4.0),
            ("mb", fut_mb, 4.0),
            ("flows", fut_flows, 3.0),
        ):
            if fut is None:
                continue
            try:
                res = _wait(fut, cap)
                if attr_name == "ms":
                    ms = res
                elif attr_name == "vp":
                    vp = res
                elif attr_name == "fa":
                    fa = res
                elif attr_name == "mb":
                    mb = res
                elif attr_name == "flows" and res:
                    flows = res[0]
            except Exception as e_suppressed:
                logger.debug(
                    f"[skills_debate] Non-fatal {attr_name} timeout/error suppressed: {e_suppressed}"
                )

        # Compute dynamic conviction score strictly from observed engines
        base_score = 50
        if ms:
            ms_score = getattr(ms, "structure_score", None)
            if ms_score is not None:
                base_score += int(ms_score * 0.25)
        if fa and (getattr(fa, "manipulation_risk", "") or "") == "LOW":
            base_score += 8
        elif fa and (getattr(fa, "manipulation_risk", "") or "") == "HIGH":
            base_score -= 15
        if mb and (
            getattr(mb, "weinstein_stage", "") == "STAGE_2_MARKUP"
            or getattr(mb, "trend_template_qualified", False)
        ):
            base_score += 7
        conviction_score = max(20, min(95, base_score))

        # Truthful Bull Case (no fabricated claims when upstream feeds are missing)
        fii_verdict = getattr(flows, "verdict", None) if flows else None
        if ms and ms.active_demand_zones:
            top_ob = ms.active_demand_zones[0]
            ob_bot = getattr(top_ob, "bottom", None)
            ob_top = getattr(top_ob, "top", None)
            if ob_bot is not None and ob_top is not None:
                flow_desc = (
                    f"Unmitigated Demand Order Block at Rs. {ob_bot:.2f}-Rs. {ob_top:.2f} "
                    "indicates structural buyer defense."
                )
            else:
                flow_desc = "Unmitigated Demand Order Block identified from market structure."
        else:
            flow_desc = (
                "No active unmitigated Demand Order Block detected in current structure."
                if ms
                else "Market structure Order Block data unavailable."
            )

        if mb:
            stage_str = getattr(mb, "weinstein_stage", "UNAVAILABLE").replace("_", " ")
            passed_count = getattr(mb, "trend_template_passed", 0) or 0
            tech_desc = f"Stock is in {stage_str}. Passing {passed_count}/8 Minervini Trend Template criteria."
        else:
            tech_desc = "Trend template and Weinstein stage evaluation unavailable."

        fa_altman = getattr(fa, "altman_z_score", None) if fa else None
        if fii_verdict and fa_altman is not None and float(fa_altman) > 2.6:
            inst_desc = (
                f"Institutional flows indicate {fii_verdict}. "
                f"Altman Z-Score of {float(fa_altman):.2f} is in the safe credit zone (>2.6)."
            )
        elif fii_verdict:
            inst_desc = (
                f"Institutional flows indicate {fii_verdict}. "
                "Altman Z-Score unavailable or not above safe-zone threshold (>2.6)."
            )
        elif fa_altman is not None and float(fa_altman) > 2.6:
            inst_desc = (
                "FII/DII flow snapshot unavailable. "
                f"Altman Z-Score of {float(fa_altman):.2f} is in the safe credit zone (>2.6)."
            )
        else:
            inst_desc = "FII/DII flow snapshot and safe-zone Altman Z-Score are unavailable."

        bull_case = [
            {
                "category": "TECHNICAL",
                "title": "Technical Structure",
                "desc": tech_desc,
                "avatar": "robot-tech",
            },
            {
                "category": "ORDER FLOW",
                "title": "Order Flow & OB",
                "desc": flow_desc,
                "avatar": "robot-flow",
            },
            {
                "category": "INSTITUTIONAL",
                "title": "Quality & Flows",
                "desc": inst_desc,
                "avatar": "robot-inst",
            },
        ]

        # Truthful Bear Case
        if fa:
            m_score = getattr(fa, "beneish_m_score", None)
            pledged = getattr(fa, "promoter_pledged_pct", None)
            m_risk = getattr(fa, "manipulation_risk", "UNKNOWN") or "UNKNOWN"
            pledged_str = f"{float(pledged):.1f}%" if pledged is not None else "N/A"
            if m_score is not None:
                forensic_desc = (
                    f"Beneish M-Score is {float(m_score):.2f} ({m_risk} manipulation risk). "
                    f"Promoter pledging stands at {pledged_str}."
                )
            else:
                forensic_desc = f"Beneish M-Score unavailable for {sym}. Promoter pledging stands at {pledged_str}."
        else:
            forensic_desc = f"Corporate accounting forensic audit data unavailable for {sym}."

        if vp and getattr(vp, "vah_price", None) is not None:
            vah_val = float(vp.vah_price)
            val_desc = (
                f"Value Area High (VAH) overhead supply at Rs. {vah_val:,.2f} "
                "presents potential resistance."
            )
        else:
            val_desc = "Volume profile Value Area High (VAH) data unavailable."

        if ms and getattr(ms, "invalidation_level", None) is not None:
            sl_val = float(ms.invalidation_level)
            sent_desc = (
                f"Structural invalidation level at Rs. {sl_val:,.2f}. "
                "A breakdown below this pivot invalidates the setup."
            )
        else:
            sent_desc = "Structural invalidation pivot level not established from market structure."

        bear_case = [
            {
                "category": "FORENSIC",
                "title": "Forensic Accruals",
                "desc": forensic_desc,
                "avatar": "robot-forensic",
            },
            {
                "category": "VALUATION",
                "title": "Overhead Supply",
                "desc": val_desc,
                "avatar": "robot-val",
            },
            {
                "category": "SENTIMENT",
                "title": "Invalidation Risk",
                "desc": sent_desc,
                "avatar": "robot-news",
            },
        ]

        # Consensus Trade Levels with Real Market Structure & ATR
        atr_px = None
        try:
            from analysis.technical import atr as calc_atr
            from market.history import get_ohlcv

            df_hist = get_ohlcv(sym, exchange=exch, interval="day", days=30)
            if df_hist is not None and len(df_hist) >= 14:
                atr_s = calc_atr(df_hist, period=14)
                if not atr_s.dropna().empty:
                    val = float(atr_s.dropna().iloc[-1])
                    if val > 0:
                        atr_px = val
        except Exception as e_suppressed:
            logger.debug(f"[skills_debate] ATR computation skipped: {e_suppressed}")

        ms_structure_score = getattr(ms, "structure_score", None) if ms else None
        is_bull = (
            bool(ms_structure_score is not None and ms_structure_score >= 0)
            if ms
            else (conviction_score >= 55)
        )

        entry_px = None
        sl_px = None
        tgt_px = None
        rr_ratio = None
        verdict_bias = "BULLISH" if is_bull else "BEARISH"

        if is_bull:
            ms_support = getattr(ms, "nearest_support", None) if ms else None
            ms_inv = getattr(ms, "invalidation_level", None) if ms else None
            if ms_support is not None and ms_inv is not None and ms_support > ms_inv:
                entry_px = float(ms_support)
                sl_px = float(ms_inv)
                risk_u = entry_px - sl_px
                tgt_px = entry_px + (risk_u * 2.0)
                rr_ratio = 2.0
                verdict_str = (
                    "READY (BUY)"
                    if conviction_score >= 75
                    else ("STALK (BUY)" if conviction_score >= 55 else "STAND DOWN")
                )
            elif atr_px is not None and ms_support is not None:
                entry_px = float(ms_support)
                sl_px = round(entry_px - (1.5 * atr_px), 2)
                risk_u = entry_px - sl_px
                tgt_px = round(entry_px + (risk_u * 2.0), 2)
                rr_ratio = 2.0
                verdict_str = "STALK (BUY)" if conviction_score >= 55 else "STAND DOWN"
            else:
                verdict_str = "STAND DOWN"
        else:
            ms_resistance = getattr(ms, "nearest_resistance", None) if ms else None
            ms_inv = getattr(ms, "invalidation_level", None) if ms else None
            if ms_resistance is not None and ms_inv is not None and ms_inv > ms_resistance:
                entry_px = float(ms_resistance)
                sl_px = float(ms_inv)
                risk_u = sl_px - entry_px
                tgt_px = entry_px - (risk_u * 2.0)
                rr_ratio = 2.0
                verdict_str = (
                    "READY (SELL)"
                    if conviction_score >= 75
                    else ("STALK (SELL)" if conviction_score >= 55 else "STAND DOWN")
                )
            elif atr_px is not None and ms_resistance is not None:
                entry_px = float(ms_resistance)
                sl_px = round(entry_px + (1.5 * atr_px), 2)
                risk_u = sl_px - entry_px
                tgt_px = round(entry_px - (risk_u * 2.0), 2)
                rr_ratio = 2.0
                verdict_str = "STALK (SELL)" if conviction_score >= 55 else "STAND DOWN"
            else:
                verdict_str = "STAND DOWN"

        if entry_px is not None and sl_px is not None and tgt_px is not None:
            summary_str = (
                f"Structural invalidation at Rs. {sl_px:,.2f} yields a {rr_ratio}R setup "
                f"targeting Rs. {tgt_px:,.2f}."
            )
        else:
            summary_str = (
                "Clean structural levels not established from market structure. "
                "Stand down until verified order block or swing pivot forms."
            )

        consensus = {
            "verdict": verdict_str,
            "verdict_bias": verdict_bias if entry_px is not None else "NEUTRAL",
            "entry": round(entry_px, 2) if entry_px is not None else None,
            "stop_loss": round(sl_px, 2) if sl_px is not None else None,
            "target": round(tgt_px, 2) if tgt_px is not None else None,
            "risk_reward": rr_ratio,
            "summary": summary_str,
        }

        venue = "MCX" if exch == "MCX" else ("BSE" if sym in ("SENSEX", "BANKEX") else "NSE")
        try:
            market_status = "OPEN" if is_market_open(venue) else "CLOSED"
        except Exception as e_cal:
            logger.debug(f"[skills_debate] Market calendar check failed for {venue}: {e_cal}")
            market_status = "UNAVAILABLE"

        now_time = datetime.now(IST_ZONE).strftime("%H:%M:%S IST")

        # Unified 6-seat F&O Desk Council snapshot (zero LLM tokens, fail-honest)
        fno_council_payload = None
        try:
            from engine.council.aggregator import run_fno_council

            _d_res = run_fno_council(
                symbol=sym,
                exchange=exch,
                direction_hint=verdict_bias if entry_px is not None else "NEUTRAL",
                overrides={
                    "ltp": round(ltp, 2),
                    "ltp_provenance": "LIVE_QUOTE" if market_status == "OPEN" else "EOD_OR_LAST",
                    "structure_score": int(ms_structure_score)
                    if ms_structure_score is not None
                    else None,
                    "structure_regime": getattr(ms, "regime", "UNAVAILABLE")
                    if ms
                    else "UNAVAILABLE",
                    "stop_loss": round(sl_px, 2) if sl_px is not None else None,
                    "net_rr": rr_ratio,
                },
                enable_debate=False,
                allow_network=True,
            )
            fno_council_payload = _d_res.to_council_response()
        except Exception as exc_fc:
            logger.debug("[skills_debate] F&O 6-seat council enrichment skipped: %s", exc_fc)

        payload = {
            "symbol": sym,
            "exchange": exch,
            "ltp": round(ltp, 2),
            "conviction_score": conviction_score,
            "conviction_tier": "HIGH"
            if conviction_score >= 75
            else ("MODERATE" if conviction_score >= 55 else "LOW"),
            "bull_case": bull_case,
            "bear_case": bear_case,
            "facilitator_consensus": consensus,
            "fno_council": fno_council_payload,
            "market_status": market_status,
            "timestamp": now_time,
        }

        try:
            from engine.analysis_cache import analysis_cache

            analysis_cache.save_macro(cache_key, payload, ttl_minutes=15)
        except Exception as e_suppressed:
            logger.debug(f"[skills_debate] Macro cache write skipped: {e_suppressed}")

        return _ok(payload)
    except Exception as e:
        logger.exception(f"[skills_debate] debate snapshot failed: {e}")
        raise _err(str(e))
