"""
web/services/dashboard_snapshot/context.py
──────────────────────────────────────────
SMC setup framing, institutional flow context, sector RRG matrix, multi-timeframe
confluence, global macro report, and final dashboard snapshot payload assembly.
Extracted cleanly from ``web/skills.py`` with ``IST_ZONE`` and live-calendar honesty.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from config.constants import IST_ZONE

logger = logging.getLogger("chanakya.web.dashboard_snapshot.context")


def build_context_and_assemble_payload(
    *,
    atr_val: float | None,
    cache_key: str,
    councils: list[dict[str, Any]],
    cur_ltp: float,
    cur_vwap: float | None,
    df: Any,
    effective_atr: float,
    exch: str,
    live_tickers: list[dict[str, Any]],
    max_pain_val: float | None,
    ms_report: Any,
    pcr_val: float | None,
    persona_lookup: dict[str, dict[str, Any]],
    personas: list[dict[str, Any]],
    q_obj: Any,
    quotes_map: dict[str, Any],
    setup_sym: str,
    sym: str,
    tf: str,
    vp_report: Any,
    watchlist: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble SMC setup, flows, RRG, MTF, macro, and final terminal snapshot payload."""
    from market.calendar import is_market_open

    _venue = "MCX" if exch == "MCX" else ("BSE" if sym in ("SENSEX", "BANKEX") else "NSE")
    try:
        _market_is_open = bool(is_market_open(_venue))
    except Exception as e_cal:
        logger.debug(f"[dashboard_snapshot.context] Calendar check skipped for {_venue}: {e_cal}")
        _market_is_open = False
    # 3. Market Structure & SMC Setup for target symbol
    is_bullish = bool(ms_report and ms_report.structure_score >= 0) if ms_report else True
    action_type = "LONG (BUY)" if is_bullish else "SHORT (SELL)"

    timeline_map = {
        "5m": "1-2 Trading Sessions (Scalp / Intraday)",
        "15m": "1-3 Trading Sessions (Intraday Swing)",
        "1h": "2-5 Trading Days (Swing Pivot)",
        "day": "5-15 Trading Days (Positional Markup)",
        "1D": "5-15 Trading Days (Positional Markup)",
        "week": "3-8 Weeks (Trend Continuation)",
        "1W": "3-8 Weeks (Trend Continuation)",
        "month": "3-12 Months (Secular Macro Cycle)",
        "1M": "3-12 Months (Secular Macro Cycle)",
    }
    timeline_str = timeline_map.get(str(tf).lower(), "5-15 Trading Days (Positional Markup)")

    vp_data = None
    if vp_report:
        vp_data = {
            "poc": round(float(vp_report.poc_price), 2),
            "vah": round(float(vp_report.vah_price), 2),
            "val": round(float(vp_report.val_price), 2),
            "rvol": round(float(vp_report.rvol_20d), 1),
            "bias": getattr(vp_report, "footprint_bias", "NEUTRAL"),
        }

    ob_data = None
    if ms_report and getattr(ms_report, "active_demand_zones", None) and is_bullish:
        top_ob = ms_report.active_demand_zones[-1]
        ob_data = {
            "bottom": round(float(top_ob.bottom), 2),
            "top": round(float(top_ob.top), 2),
            "type": "DEMAND",
        }
    elif ms_report and getattr(ms_report, "active_supply_zones", None) and not is_bullish:
        top_ob = ms_report.active_supply_zones[-1]
        ob_data = {
            "bottom": round(float(top_ob.bottom), 2),
            "top": round(float(top_ob.top), 2),
            "type": "SUPPLY",
        }
    elif ms_report and getattr(ms_report, "active_demand_zones", None):
        top_ob = ms_report.active_demand_zones[-1]
        ob_data = {
            "bottom": round(float(top_ob.bottom), 2),
            "top": round(float(top_ob.top), 2),
            "type": "DEMAND",
        }

    automated_setup = None
    if cur_ltp > 0:
        entry_val = round(cur_ltp, 2)
        setup_type = (
            getattr(ms_report, "setup_type", "CONSOLIDATION") if ms_report else "CONSOLIDATION"
        )
        struct_score = getattr(ms_report, "structure_score", 0) if ms_report else 0

        # Determine genuine trigger based on price location relative to Order Blocks & Market Structure
        in_demand_ob = bool(
            ms_report
            and getattr(ms_report, "active_demand_zones", None)
            and ms_report.active_demand_zones[-1].bottom
            <= cur_ltp
            <= ms_report.active_demand_zones[-1].top * 1.01
        )
        in_supply_ob = bool(
            ms_report
            and getattr(ms_report, "active_supply_zones", None)
            and ms_report.active_supply_zones[-1].bottom * 0.99
            <= cur_ltp
            <= ms_report.active_supply_zones[-1].top
        )

        if is_bullish:
            if in_demand_ob:
                trigger_name = "Demand OB Retest"
            elif setup_type == "BREAKOUT_EXPANSION":
                trigger_name = "Bullish BOS Breakout"
            elif setup_type == "BOTTOM_FISHING_SPRING":
                trigger_name = "Liquidity Sweep Spring"
            elif setup_type == "PULLBACK_RETEST":
                trigger_name = "Pullback Retest"
            else:
                trigger_name = "Structural Momentum (Bullish)"

            # Structural stop loss below nearest support / swing low
            supports = []
            if ms_report and getattr(ms_report, "active_demand_zones", None):
                supports += [
                    float(ob.top) for ob in ms_report.active_demand_zones if float(ob.top) < cur_ltp
                ]
            if df is not None and not df.empty and "low" in df.columns:
                supports += [float(l) for l in df["low"].tail(10).tolist() if float(l) < cur_ltp]
            nearest_sup = max(supports) if supports else (cur_ltp - 1.5 * effective_atr)

            min_risk = max(cur_ltp * 0.0035, effective_atr * 0.8)
            max_risk = max(cur_ltp * 0.025, effective_atr * 2.5)
            raw_risk = max(cur_ltp - nearest_sup * 0.998, min_risk)
            risk_unit = min(raw_risk, max_risk)

            sl_val = round(cur_ltp - risk_unit, 2)
            tgt1_val = round(cur_ltp + (risk_unit * 2.0), 2)
            tgt2_val = round(cur_ltp + (risk_unit * 3.5), 2)
            rr_val = 2.0
            thesis_txt = f"Bullish market structure with invalidation below swing support at Rs. {sl_val:.2f}. Long entry near CMP (Rs. {cur_ltp:.2f}) with {((risk_unit / cur_ltp) * 100):.1f}% risk invalidation."
        else:
            if in_supply_ob:
                trigger_name = "Supply OB Rejection"
            elif setup_type == "BREAKDOWN_EXPANSION":
                trigger_name = "Bearish BOS Breakdown"
            elif setup_type == "TOP_FISHING_UTAD":
                trigger_name = "UTAD Liquidity Sweep"
            elif setup_type == "PULLBACK_RETEST":
                trigger_name = "Pullback Retest"
            else:
                trigger_name = "Structural Breakdown (Bearish)"

            # Structural stop loss above nearest resistance / swing high
            resistances = []
            if ms_report and getattr(ms_report, "active_supply_zones", None):
                resistances += [
                    float(ob.bottom)
                    for ob in ms_report.active_supply_zones
                    if float(ob.bottom) > cur_ltp
                ]
            if df is not None and not df.empty and "high" in df.columns:
                resistances += [
                    float(h) for h in df["high"].tail(10).tolist() if float(h) > cur_ltp
                ]
            nearest_res = min(resistances) if resistances else (cur_ltp + 1.5 * effective_atr)

            min_risk = max(cur_ltp * 0.0035, effective_atr * 0.8)
            max_risk = max(cur_ltp * 0.025, effective_atr * 2.5)
            raw_risk = max(nearest_res * 1.002 - cur_ltp, min_risk)
            risk_unit = min(raw_risk, max_risk)

            sl_val = round(cur_ltp + risk_unit, 2)
            tgt1_val = round(cur_ltp - (risk_unit * 2.0), 2)
            tgt2_val = round(cur_ltp - (risk_unit * 3.5), 2)
            rr_val = 2.0
            thesis_txt = f"Bearish market structure with invalidation above swing resistance at Rs. {sl_val:.2f}. Short entry near CMP (Rs. {cur_ltp:.2f}) with {((risk_unit / cur_ltp) * 100):.1f}% risk invalidation."

        is_ready = (
            abs(struct_score) >= 20
            or setup_type
            in (
                "BREAKDOWN_EXPANSION",
                "BREAKOUT_EXPANSION",
                "PULLBACK_RETEST",
                "BOTTOM_FISHING_SPRING",
                "TOP_FISHING_UTAD",
            )
            or in_demand_ob
            or in_supply_ob
        )

        q_src = getattr(q_obj, "source", None)
        q_prov = getattr(q_obj, "provider", None)
        q_state = getattr(q_obj, "data_state", None)
        is_live = bool(
            q_state == "LIVE"
            or (q_src in ("STREAM", "REST") and q_prov not in ("yfinance", "disk_cache", None))
        )

        valid_persona_confs = [
            float(p["confidence"])
            for p in persona_lookup.values()
            if isinstance(p, dict)
            and isinstance(p.get("confidence"), (int, float))
            and not isinstance(p.get("confidence"), bool)
        ]

        automated_setup = {
            "symbol": f"{setup_sym} ({exch})",
            "action": action_type,
            "trigger": trigger_name,
            "entry": round(entry_val, 2),
            "stop_loss": round(sl_val, 2),
            "target_1": round(tgt1_val, 2),
            "target_2": round(tgt2_val, 2),
            "risk_reward": rr_val,
            "risk_points": round(abs(entry_val - sl_val), 2),
            "risk_pct": round((abs(entry_val - sl_val) / entry_val) * 100, 2),
            "reward_points": round(abs(tgt1_val - entry_val), 2),
            "reward_pct": round((abs(tgt1_val - entry_val) / entry_val) * 100, 2),
            "timeline": timeline_str,
            "thesis": thesis_txt,
            "status": "READY" if is_ready else "MONITOR",
            "status_label": "High Conviction Institutional Setup"
            if is_ready
            else "Awaiting Structural Expansion",
            "progress": min(
                100,
                (
                    45  # Baseline quant edge
                    + (10 if vp_report and float(vp_report.rvol_20d) >= 1.2 else 0)
                    + (
                        10
                        if vp_report
                        and getattr(vp_report, "footprint_bias", "")
                        == ("BULLISH" if is_bullish else "BEARISH")
                        else 0
                    )
                    + (
                        10
                        if ms_report and abs(float(ms_report.structure_score)) >= 3
                        else (5 if ms_report and abs(float(ms_report.structure_score)) >= 1 else 0)
                    )
                    + (
                        10
                        if valid_persona_confs
                        and (sum(valid_persona_confs) / len(valid_persona_confs)) >= 65
                        else 0
                    )
                    + (15 if rr_val >= 2.5 else (8 if rr_val >= 2.0 else 0))
                ),
            ),
            "order_block": ob_data,
            "volume_profile": vp_data,
            "trailing_stop": "2R Breakeven (0.2% buffer), Chandelier ATR 3x",
            "provenance": {
                "data_source": q_prov or ("LIVE_TICK" if quotes_map else "EOD_HISTORICAL"),
                "data_state": q_state or ("LIVE" if is_live else "DELAYED"),
                "is_real_time": is_live,
                "is_fallback": bool(q_src == "FALLBACK" or q_prov in ("yfinance", "disk_cache")),
                "as_of": getattr(q_obj, "received_at", None)
                or f"{datetime.now(IST_ZONE).strftime('%d %b %Y, %I:%M %p IST')}",
                "dataset_timeline": f"{'Real-Time Broker Stream' if is_live else 'Exchange Delayed Fallback'} & {timeline_str}",
            },
        }

    # 4. Institutional Flows (DLY + Multi-Day Intelligence)
    flow_ana = None
    flows = None
    try:
        from market.flow_intel import get_flow_analysis

        flow_ana = get_flow_analysis()
    except Exception as e_suppressed:
        logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

    has_flows = (
        flow_ana is not None and getattr(flow_ana, "raw_data", None) and len(flow_ana.raw_data) > 0
    )
    if has_flows:
        fii_net = float(flow_ana.fii_net_today)
        dii_net = float(flow_ana.dii_net_today)
        total_net = round(fii_net + dii_net, 2)

        absorption_pct = 0.0
        if fii_net < 0 and dii_net > 0:
            absorption_pct = round((dii_net / abs(fii_net)) * 100, 1)
        elif fii_net >= 0 and dii_net >= 0:
            absorption_pct = 100.0

        if fii_net > 500 and dii_net > 500:
            regime = "TWIN_BUYING"
            regime_label = "Twin Institutional Inflow"
        elif fii_net < -500 and dii_net < -500:
            regime = "TWIN_SELLING"
            regime_label = "Institutional Risk-Off Exit"
        elif fii_net < 0 and dii_net > abs(fii_net):
            regime = "DII_ABSORPTION"
            regime_label = "DII Shielding FII Selling"
        elif fii_net < 0 and dii_net > 0:
            regime = "PARTIAL_ABSORPTION"
            regime_label = "Partial DII Absorption"
        elif fii_net > 0 and dii_net < 0:
            regime = "FII_ACCUMULATION"
            regime_label = "FII Accumulating / DII Profit-Booking"
        else:
            regime = "BALANCED"
            regime_label = "Institutional Balance"

        flows = {
            "fii_net": round(fii_net, 2),
            "dii_net": round(dii_net, 2),
            "net_total": total_net,
            "label": "DLY + 5D",
            "fii_streak": flow_ana.fii_streak,
            "dii_streak": flow_ana.dii_streak,
            "fii_streak_total": round(flow_ana.fii_streak_total, 2),
            "dii_streak_total": round(flow_ana.dii_streak_total, 2),
            "fii_5d_net": round(flow_ana.fii_5d_net, 2),
            "dii_5d_net": round(flow_ana.dii_5d_net, 2),
            "fii_momentum": flow_ana.fii_momentum,
            "absorption_pct": absorption_pct,
            "regime": regime,
            "regime_label": regime_label,
            "signal": flow_ana.signal,
            "signal_reason": (
                flow_ana.signal_reason
                if flow_ana and flow_ana.signal_reason
                else f"DII absorbed {absorption_pct}% of foreign outflows."
            ),
            "verdict": (
                flow_ana.signal_reason
                if flow_ana and flow_ana.signal_reason
                else f"{regime_label} ({'+' if total_net >= 0 else ''}Rs. {total_net:,.0f} Cr)"
            ),
        }

    # 5. Sector Rotation Matrix & RRG 2D Momentum
    sector_items = []
    rrg_sectors = []
    try:
        from analysis.sector_rotation import get_sector_rrg_matrix

        points = get_sector_rrg_matrix(use_cache=True)
        for p in points:
            p_dict = p.as_dict()
            rrg_sectors.append(p_dict)
            sector_items.append(
                {
                    "code": p.sector,
                    "name": p.sector,
                    "full_name": f"NIFTY {p.sector}",
                    "change_pct": p.day_change_pct,
                    "rs_ratio": p.rs_ratio,
                    "rs_momentum": p.rs_momentum,
                    "quadrant": p.quadrant,
                    "trail": p.trail,
                    "top_stocks": p.top_stocks,
                    "factor_drivers": p.factor_drivers,
                }
            )
    except Exception as e_suppressed:
        logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

    # 6. Multi-Timeframe Technical Confluence (15m, 1h, 1D)
    multi_tf = None
    try:
        from analysis.multi_timeframe import multi_timeframe_analysis

        mtf_res = multi_timeframe_analysis(setup_sym, exch)
        if mtf_res and mtf_res.signals:
            multi_tf = mtf_res.to_dict()
    except Exception:
        multi_tf = None

    # Global Macro Correlation Report
    global_macro_data = None
    try:
        from market.global_macro import fetch_global_macro_report

        global_macro_rep = fetch_global_macro_report(
            nifty_spot=cur_ltp if "NIFTY" in sym else None,
            use_cache=True,
        )
        if global_macro_rep:
            global_macro_data = global_macro_rep.to_dict()
    except Exception as e_suppressed:
        logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

    # Portfolio Heat — derived from India VIX level (live watchlist quote).
    # VIX 10 → heat 0%; VIX 40+ → heat 100%. Clamped [0, 100].
    # Returns None (not 0%) if VIX quote is missing to preserve data-truthfulness.
    portfolio_heat: Optional[float] = None
    vix_q = None
    for vix_key in ("NSE:INDIA VIX", "INDIA VIX"):
        vix_q = quotes_map.get(vix_key)
        if vix_q and vix_q.last_price:
            break
    if vix_q and vix_q.last_price:
        vix_level = float(vix_q.last_price)
        heat_raw = (vix_level - 10.0) / 30.0  # 10→0, 40→1
        portfolio_heat = round(max(0.0, min(100.0, heat_raw * 100)), 1)

    # ATR-14 for the active symbol — computed earlier in the pipeline.
    # Send as float (Rs.  absolute, not %) for the frontend ATR trail widget.
    atr_14: Optional[float] = round(atr_val, 2) if atr_val and atr_val > 0 else None

    payload = {
        "terminal_contract_version": 2,
        "symbol": sym,
        "exchange": exch,
        "timeframe": tf,
        "ltp": round(cur_ltp, 2),
        "vwap": round(float(cur_vwap), 2) if cur_vwap and cur_vwap > 0 else None,
        "pcr": pcr_val,
        "max_pain": max_pain_val,
        "watchlist": watchlist,
        "live_tickers": live_tickers,
        "personas": personas,
        "councils": councils,
        "setup": automated_setup,
        "automated_setup": automated_setup,
        "volume_profile": vp_data,
        "order_block": ob_data,
        "flows": flows,
        "sector_matrix": sector_items,
        "rrg_sectors": rrg_sectors or sector_items,
        "multi_tf": multi_tf,
        "global_macro": global_macro_data,
        "portfolio_heat": portfolio_heat,
        "atr_14": atr_14,
        "provenance": {
            "data_source": "LIVE_TICK" if quotes_map else "EOD_HISTORICAL",
            "as_of": f"{datetime.now(IST_ZONE).strftime('%d %b %Y, %I:%M %p IST')} • {'Live Market Session' if _market_is_open else 'Off-Market / Snapshot Context'}",
            "dataset_timeline": "250D Daily Historical Bars & 15m SMC Order Blocks",
        },
    }

    try:
        from engine.analysis_cache import analysis_cache

        analysis_cache.save_macro(cache_key, payload, ttl_minutes=15)
    except Exception as e_suppressed:
        logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

    return payload
