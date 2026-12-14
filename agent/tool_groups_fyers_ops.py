"""Orderbook Depth, Margin, Futures Chain, Microstructure & Trap tool registrations."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import brokers.session as _bs

if TYPE_CHECKING:
    from agent.tools import ToolRegistry

logger = logging.getLogger("agent.tools.fyers_ops")


def register_fyers_ops_tools(reg: "ToolRegistry") -> None:
    """Register Fyers depth, margin, SPAN, expired F&O, and microstructure tools."""

    def _simulate_order_book_sweep(symbol: str, side: str = "BUY", quantity: int = 100) -> dict:
        from market.order_book import analyze_symbol_order_book

        snap = analyze_symbol_order_book(symbol)
        sweep = snap.simulate_sweep(side, quantity)
        return {
            "symbol": snap.symbol,
            "ltp": snap.ltp,
            "provenance": snap.provenance,
            "sweep": sweep,
        }

    reg.register(
        name="simulate_order_book_sweep",
        description=(
            "Simulate an aggressive market order sweeping the depth book up to 50 levels. "
            "Returns exact volume-weighted average execution price (sweep VWAP), "
            "slippage in basis points (bps), levels consumed, and fillability."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Stock or derivative symbol, e.g. RELIANCE, NIFTY",
                },
                "side": {
                    "type": "string",
                    "enum": ["BUY", "SELL"],
                    "default": "BUY",
                    "description": "Order side (BUY sweeps asks, SELL sweeps bids)",
                },
                "quantity": {
                    "type": "integer",
                    "default": 100,
                    "description": "Target quantity to simulate sweeping through the book",
                },
            },
            "required": ["symbol"],
        },
        fn=_simulate_order_book_sweep,
    )

    def _get_fyers_depth_50(symbol: str, allow_rest_fallback: bool = False) -> dict:
        from market.fyers_tbt_manager import fyers_tbt_manager

        return fyers_tbt_manager.get_50_depth(symbol, allow_rest_fallback=allow_rest_fallback)

    reg.register(
        name="get_fyers_depth_50",
        description=(
            "Retrieve live Fyers 50-level Tick-By-Tick (TBT) market depth, OBI-50 imbalance, "
            "Fortress/Spoof institutional wall detection, and Sentinel decision intelligence."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "NSE/NFO symbol e.g. NIFTY26DECFUT, RELIANCE",
                },
                "allow_rest_fallback": {"type": "boolean", "default": False},
            },
            "required": ["symbol"],
        },
        fn=_get_fyers_depth_50,
    )

    def _check_order_margin(orders: list[dict]) -> dict:
        brk = _bs.get_execution_broker() or _bs.get_data_broker()
        if brk and hasattr(brk, "check_order_margin"):
            return brk.check_order_margin(orders)
        return {
            "status": "UNAVAILABLE",
            "message": "Active broker does not support margin calculation",
        }

    reg.register(
        name="check_order_margin",
        description=(
            "Pre-flight margin & statutory charges calculation via Fyers Multi-Order Margin API "
            "(includes Apr-2026 STT, GST, SEBI fees, and stamp duty)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "orders": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of order dicts with symbol, qty, side (BUY/SELL), product_type, limit_price",
                },
            },
            "required": ["orders"],
        },
        fn=_check_order_margin,
    )

    def _get_futures_chain(underlying: str) -> dict:
        brk = _bs.get_data_broker()
        if brk and hasattr(brk, "get_futures_chain"):
            return brk.get_futures_chain(underlying)
        return {
            "status": "UNAVAILABLE",
            "message": "Data broker does not support futures_chain",
            "contracts": [],
        }

    reg.register(
        name="get_futures_chain",
        description="Fetch live near/next/far futures contracts, LTP, OI, and volume for an underlying via Fyers.",
        parameters={
            "type": "object",
            "properties": {
                "underlying": {
                    "type": "string",
                    "description": "Underlying symbol e.g. NIFTY, BANKNIFTY, RELIANCE",
                },
            },
            "required": ["underlying"],
        },
        fn=_get_futures_chain,
    )

    def _get_fyers_telemetry() -> dict:
        from market.fyers_rate_gate import get_fyers_rate_gate
        from market.fyers_tbt_manager import fyers_tbt_manager
        from market.ws_subscription_manager import get_ws_subscription_manager

        try:
            brk = _bs.get_data_broker()
        except Exception:
            brk = None
        cap = (
            brk.get_fyers_capability_status()
            if brk and hasattr(brk, "get_fyers_capability_status")
            else {"status": "UNAVAILABLE", "authenticated": False}
        )
        return {
            "capabilities": cap,
            "rate_gate": get_fyers_rate_gate().get_diagnostics(),
            "ws_subscriptions": get_ws_subscription_manager().get_diagnostics(),
            "tbt_slots": fyers_tbt_manager.get_active_slots_status(),
        }

    reg.register(
        name="get_fyers_telemetry",
        description="Inspect Fyers Prime RateGate budgets (DATA vs TX), WebSocket 5,000-slot usage, and 15-slot TBT coverage.",
        parameters={"type": "object", "properties": {}},
        fn=_get_fyers_telemetry,
    )

    def _get_expired_fno_history(
        symbol: str,
        exchange: str = "NFO",
        interval: str = "day",
        from_date: str = "",
        to_date: str = "",
        include_oi: bool = True,
        include_greeks: bool = True,
    ) -> dict:
        from datetime import datetime

        brk = _bs.get_data_broker()
        if not brk or not hasattr(brk, "get_expired_fno_history"):
            return {"status": "UNAVAILABLE", "research_only": True, "rows": []}
        dt_from = datetime.fromisoformat(from_date) if from_date else None
        dt_to = datetime.fromisoformat(to_date) if to_date else None
        rows = brk.get_expired_fno_history(
            symbol=symbol,
            exchange=exchange,
            interval=interval,
            from_date=dt_from,
            to_date=dt_to,
            include_oi=include_oi,
            include_greeks=include_greeks,
        )
        return {
            "status": "ok" if rows else "UNAVAILABLE",
            "research_only": True,
            "caveat": "Expired-contract history only; preserves null provider Greeks and does not establish constant-tenor IV rank.",
            "count": len(rows),
            "rows": rows[:500],
        }

    reg.register(
        name="get_expired_fno_history",
        description=(
            "Research-only loader for Fyers Prime expired F&O OHLCV, OI, and optional Greeks. "
            "Preserves null fields; does not construct live IV rank."
        ),
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Expired contract symbol e.g. NSE:NIFTY25JAN22000CE",
                },
                "exchange": {"type": "string", "default": "NFO"},
                "interval": {"type": "string", "default": "day"},
                "from_date": {"type": "string", "description": "YYYY-MM-DD (optional)"},
                "to_date": {"type": "string", "description": "YYYY-MM-DD (optional)"},
                "include_oi": {"type": "boolean", "default": True},
                "include_greeks": {"type": "boolean", "default": True},
            },
            "required": ["symbol"],
        },
        fn=_get_expired_fno_history,
    )

    reg.register(
        name="get_fyers_screener_config",
        description="Inspect available FYERS Screeners API v3 screener_ids, universes, expiries, fields, and timeframes.",
        parameters={
            "type": "object",
            "properties": {
                "force_refresh": {"type": "boolean", "default": False},
            },
        },
        fn=lambda force_refresh=False: (
            _bs.get_data_broker().get_screener_config(force_refresh=force_refresh)
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_screener_config")
            else {"s": "error", "message": "Data broker does not support screener config"}
        ),
        is_read_only=True,
        is_destructive=False,
    )

    reg.register(
        name="fyers_standard_screener",
        description=(
            "Run FYERS Oct-2026 Standard Screener (/api/v3/screeners/standard) across equities (cs004=F&O), "
            "futures (fw001/fw002), commodities (cw001), or options (ow001/ow002) using screener_ids and "
            "expiry epochs from get_fyers_screener_config."
        ),
        parameters={
            "type": "object",
            "properties": {
                "screener_id": {
                    "type": "string",
                    "description": "Standard screener_id from get_fyers_screener_config",
                },
                "universe": {"type": "string", "default": ""},
                "fields": {"type": "string", "default": ""},
                "order_by": {"type": "string", "default": ""},
                "order": {"type": "string", "default": ""},
                "timeframe": {"type": "string", "default": ""},
                "expiry": {
                    "type": "integer",
                    "description": "Optional expiry epoch from get_fyers_screener_config expiries map",
                },
                "option_type": {"type": "string", "default": ""},
            },
            "required": ["screener_id"],
        },
        fn=lambda screener_id, universe="", fields="", order_by="", order="", timeframe="", expiry=None, option_type="": (
            _bs.get_data_broker().get_screener_standard(
                screener_id=screener_id,
                universe=universe,
                fields=fields,
                order_by=order_by,
                order=order,
                timeframe=timeframe,
                expiry=expiry,
                option_type=option_type,
            )
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_screener_standard")
            else {"s": "error", "message": "Data broker does not support standard screeners"}
        ),
        is_read_only=True,
        is_destructive=False,
    )

    def _get_fyers_focus_shortlist(
        bucket: str = "intraday_movers", top_n: int = 25, force_refresh: bool = False
    ) -> dict:
        from market.fyers_screener_funnel import (
            get_fyers_focus_targets,
            get_fyers_screener_focus_snapshot,
        )

        snap = get_fyers_screener_focus_snapshot(force_refresh=force_refresh, include_eod=True)
        selected = get_fyers_focus_targets(bucket, top_n=max(1, min(50, int(top_n))))
        details = [snap.candidates[s].to_dict() for s in selected if s in snap.candidates]
        out = {
            "provenance": snap.provenance,
            "as_of": snap.as_of,
            "bucket": bucket,
            "count": len(selected),
            "symbols": selected,
            "details": details,
            "bullish_count": snap.bullish_count,
            "bearish_count": snap.bearish_count,
        }
        try:
            from engine.streaming_screener import get_streaming_screener

            ss_snap = get_streaming_screener().evaluate(top_n=max(1, min(50, int(top_n))))
            if ss_snap.provenance != "UNAVAILABLE":
                out["streaming_screener"] = ss_snap.to_dict(top_n=max(1, min(50, int(top_n))))
                out["local_screener_latency_ms"] = round(float(ss_snap.latency_ms), 2)
                out["streamed_spots_count"] = int(ss_snap.streamed_spots_count)
                out["streamed_futures_count"] = int(ss_snap.streamed_futures_count)
                out["anomaly_scout_age_sec"] = ss_snap.anomaly_scout_age_sec
                out["ban_filtered_count"] = max(
                    int(getattr(snap, "ban_filtered_count", 0) or 0),
                    int(ss_snap.ban_filtered_count),
                )
        except Exception as exc_ss_mcp:
            logger.debug("[AgentTools] StreamingScreener focus attachment skipped: %s", exc_ss_mcp)
        return out

    reg.register(
        name="get_fyers_focus_shortlist",
        description=(
            "Return today's Fyers Screener v3 mission-curated F&O Focus Shortlist (~25-35 high-signal names) "
            "instead of scanning all 218 F&O stocks. Buckets: intraday_movers, liquid_leaders, "
            "derivatives_oi_leaders, coiling_near_pivot, options_hot_underlyings, commodity_movers, eod_swing_candidates."
        ),
        parameters={
            "type": "object",
            "properties": {
                "bucket": {
                    "type": "string",
                    "default": "intraday_movers",
                    "enum": [
                        "intraday_movers",
                        "liquid_leaders",
                        "opening_drive_candidates",
                        "coiling_near_pivot",
                        "neutral_range_candidates",
                        "derivatives_oi_leaders",
                        "options_hot_underlyings",
                        "commodity_movers",
                        "eod_swing_candidates",
                    ],
                },
                "top_n": {"type": "integer", "default": 25},
                "force_refresh": {"type": "boolean", "default": False},
            },
        },
        fn=_get_fyers_focus_shortlist,
        is_read_only=True,
        is_destructive=False,
    )

    reg.register(
        name="get_expired_fno_contracts",
        description="Discover expired F&O contract symbols for a given underlying and YYYY-MM-DD expiry date.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Underlying symbol e.g. NIFTY, BANKNIFTY",
                },
                "expiry_date": {
                    "type": "string",
                    "description": "Expiry date in YYYY-MM-DD format",
                },
            },
            "required": ["symbol", "expiry_date"],
        },
        fn=lambda symbol, expiry_date: (
            _bs.get_data_broker().get_expired_fno_contracts(symbol, expiry_date)
            if _bs.get_data_broker() and hasattr(_bs.get_data_broker(), "get_expired_fno_contracts")
            else {
                "s": "error",
                "message": "Data broker does not support expired contract lookup",
                "contracts": [],
            }
        ),
    )

    reg.register(
        name="get_fyers_killswitch_status",
        description="Read-only check of FYERS broker-level Kill Switch active state, open positions, and pending orders.",
        parameters={"type": "object", "properties": {}},
        fn=lambda: (
            _bs.get_execution_broker().get_killswitch_status()
            if _bs.get_execution_broker()
            and hasattr(_bs.get_execution_broker(), "get_killswitch_status")
            else {
                "status": "UNAVAILABLE",
                "message": "Execution broker does not support killswitch status",
            }
        ),
    )

    def _calculate_span_margin(orders: list[dict]) -> dict:
        brk = _bs.get_execution_broker() or _bs.get_data_broker()
        if brk and hasattr(brk, "calculate_span_margin"):
            return brk.calculate_span_margin(orders)
        return {
            "status": "UNAVAILABLE",
            "message": "Active broker does not support SPAN margin calculation",
        }

    reg.register(
        name="calculate_span_margin",
        description=(
            "Calculate combined F&O SPAN, exposure margin, and multi-leg hedge benefit "
            "via FYERS SPAN Margin API (up to 20 derivative contracts)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "orders": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "List of F&O legs with symbol, qty, side (BUY/SELL), product_type",
                },
            },
            "required": ["orders"],
        },
        fn=_calculate_span_margin,
    )

    def _get_symbol_bars(symbol: str, interval: str = "15m", days: int = 10):
        try:
            from engine.alert_identity import canonical_alert_symbol
            from engine.market_matrix import get_market_matrix

            clean = canonical_alert_symbol(symbol)
            if interval in ("5m", "15m"):
                ram_df = get_market_matrix().get_candles_cvd_df(
                    clean, timeframe=interval, limit=120
                )
                if ram_df is not None and len(ram_df) >= 12:
                    return ram_df
            from market.history import get_ohlcv

            return get_ohlcv(clean, interval=interval, days=days)
        except Exception:
            return None

    def _tool_analyze_auction_profile(symbol: str, interval: str = "15m") -> dict:
        df = _get_symbol_bars(symbol, interval=interval, days=5)
        if df is None or len(df) < 12:
            return {
                "status": "UNAVAILABLE",
                "symbol": symbol,
                "message": "Insufficient intraday OHLCV bars",
            }
        from analysis.auction_market_profile import analyze_market_profile
        from analysis.volume_profile import compute_volume_profile

        amt = analyze_market_profile(df, symbol=symbol)
        vp = compute_volume_profile(df)
        poc = float(vp[0]) if isinstance(vp, (tuple, list)) and len(vp) >= 3 else 0.0
        vah = float(vp[1]) if isinstance(vp, (tuple, list)) and len(vp) >= 3 else 0.0
        val = float(vp[2]) if isinstance(vp, (tuple, list)) and len(vp) >= 3 else 0.0
        out = amt.to_dict() if amt else {}
        out.update(
            {
                "status": "AVAILABLE",
                "poc": round(poc, 2),
                "vah": round(vah, 2),
                "val": round(val, 2),
            }
        )
        return out

    reg.register(
        name="analyze_auction_profile",
        description="Analyze Dalton Auction Market Theory day type, Initial Balance, poor highs/lows, and Volume Profile Value Area (POC/VAH/VAL).",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {
                    "type": "string",
                    "description": "Instrument symbol (e.g. NIFTY, RELIANCE)",
                },
                "interval": {"type": "string", "description": "Intraday timeframe (5m or 15m)"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_auction_profile,
    )

    def _tool_analyze_darvas_box(symbol: str, interval: str = "15m") -> dict:
        df = _get_symbol_bars(symbol, interval=interval, days=15 if interval != "day" else 120)
        if df is None or len(df) < 12:
            return {
                "status": "UNAVAILABLE",
                "symbol": symbol,
                "message": "Insufficient bars for Darvas Box",
            }
        from analysis.darvas_box import detect_darvas_boxes

        res = detect_darvas_boxes(df, symbol=symbol)
        return {
            "status": "AVAILABLE",
            "symbol": symbol,
            "bullish": res["BULLISH"].to_dict(),
            "bearish": res["BEARISH"].to_dict(),
        }

    reg.register(
        name="analyze_darvas_box",
        description="Analyze causal symmetric Bullish/Bearish Darvas Boxes, trailing box stop/ceiling, chase distance, and R:R.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "interval": {"type": "string", "description": "Bar interval (5m, 15m, day)"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_darvas_box,
    )

    def _tool_analyze_multi_bar_cvd(symbol: str, timeframe: str = "5m") -> dict:
        from engine.alert_identity import canonical_alert_symbol
        from engine.market_matrix import get_market_matrix
        from engine.option_resolver import is_index_symbol

        clean = canonical_alert_symbol(symbol)
        df = get_market_matrix().get_candles_cvd_df(clean, timeframe=timeframe, limit=60)
        if df is not None and len(df) >= 5 and "cvd" in df.columns:
            return {
                "status": "AVAILABLE",
                "symbol": clean,
                "timeframe": timeframe,
                "latest_delta": round(float(df["delta"].iloc[-1]), 2),
                "delta_3bar_sum": round(float(df["delta"].iloc[-3:].sum()), 2),
                "cvd": round(float(df["cvd"].iloc[-1]), 2),
                "provenance": str(df["delta_provenance"].iloc[-1])
                if "delta_provenance" in df.columns
                else "UNKNOWN_PROVENANCE",
            }
        if is_index_symbol(clean):
            from engine.index_flow_proxy import get_index_flow_proxy

            proxy = get_index_flow_proxy(clean, timeframe=timeframe)
            return {**proxy, "status": proxy.get("status", "UNAVAILABLE")}
        return {
            "status": "UNAVAILABLE",
            "symbol": clean,
            "message": "No real-time tick CVD or proxy flow available",
        }

    reg.register(
        name="analyze_multi_bar_cvd",
        description="Retrieve real multi-bar Lee-Ready tick CVD and spot-index futures+constituent flow proxy with strict provenance.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "timeframe": {"type": "string", "description": "1m or 5m"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_multi_bar_cvd,
    )

    def _tool_analyze_mtf_three_candle(symbol: str, direction: str = "AUTO") -> dict:
        htf = _get_symbol_bars(symbol, interval="day", days=60)
        mtf = _get_symbol_bars(symbol, interval="15m", days=10)
        ltf = _get_symbol_bars(symbol, interval="5m", days=5)
        if htf is None and mtf is None and ltf is None:
            return {
                "status": "UNAVAILABLE",
                "symbol": symbol,
                "message": "No multi-timeframe bars available",
            }
        from engine.mtf_context_engine import evaluate_mtf_hierarchy, evaluate_three_candle_setup

        hier = evaluate_mtf_hierarchy(htf, mtf, ltf, symbol=symbol, direction=direction)
        tc = evaluate_three_candle_setup(htf, mtf, ltf, symbol=symbol, direction=direction)
        return {"status": "AVAILABLE", "hierarchy": hier.to_dict(), "three_candle": tc.to_dict()}

    reg.register(
        name="analyze_mtf_three_candle",
        description="Run top-down HTF -> MTF -> LTF hierarchy and Three-Candle Theory (C1 Bias -> C2 Sweep -> C3 CISD) evaluation.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "direction": {"type": "string", "description": "AUTO, BULLISH, or BEARISH"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_mtf_three_candle,
    )

    def _tool_analyze_participant_positioning() -> dict:
        from market.participant_oi import get_latest_participant_oi

        snap = get_latest_participant_oi()
        return snap.to_dict() if hasattr(snap, "to_dict") else {"status": "UNAVAILABLE"}

    reg.register(
        name="analyze_participant_positioning",
        description="Retrieve NSE Participant-wise Open Interest (FII/Pro/Client/DII) positioning and crowding metrics.",
        parameters={"type": "object", "properties": {}},
        fn=_tool_analyze_participant_positioning,
    )

    def _tool_analyze_game_theory_traps(symbol: str, direction: str = "BULLISH") -> dict:
        df = _get_symbol_bars(symbol, interval="5m", days=5)
        if df is None or (hasattr(df, "empty") and df.empty):
            df = _get_symbol_bars(symbol, interval="15m", days=10)
        from engine.game_theory_trap import analyze_game_theory_traps
        from market.participant_oi import get_latest_participant_oi

        poi = get_latest_participant_oi()
        rep = analyze_game_theory_traps(
            symbol=symbol, direction=direction, df_bars=df, participant_oi=poi
        )
        return {"status": "AVAILABLE" if df is not None else "PARTIAL", **rep.to_dict()}

    reg.register(
        name="analyze_game_theory_traps",
        description="Detect bull/bear liquidity traps, trapped breakout cohorts, participant crowding, and assumption-tagged GEX pin hazards.",
        parameters={
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Instrument symbol"},
                "direction": {"type": "string", "description": "BULLISH or BEARISH"},
            },
            "required": ["symbol"],
        },
        fn=_tool_analyze_game_theory_traps,
    )
