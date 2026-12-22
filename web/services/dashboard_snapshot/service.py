"""
web/services/dashboard_snapshot/service.py
──────────────────────────────────────────
Orchestrator for the Strategic Quant Terminal snapshot (watchlist quotes, OHLCV,
parallel quant engine fetches, persona council synthesis, and context assembly).
Extracted cleanly from ``web/skills.py`` (re-exported there for backward compatibility).
"""

from __future__ import annotations

import concurrent.futures
import logging
from typing import Optional

from engine.shared_executors import get_io_executor
from web.routers.common import skill_err as _err
from web.schemas import DashboardSnapshotRequest
from web.services.dashboard_snapshot.context import build_context_and_assemble_payload
from web.services.dashboard_snapshot.personas import build_personas_and_councils

logger = logging.getLogger("chanakya.web.dashboard_snapshot")


def _get_dashboard_snapshot_data(symbol: str, exchange: str, timeframe: str = "15m") -> dict:
    """Positional-arg bridge called by /api/dashboard/stream SSE endpoint."""
    req = DashboardSnapshotRequest(symbol=symbol, exchange=exchange, timeframe=timeframe)
    return _compute_dashboard_snapshot_sync(req)


def _compute_dashboard_snapshot_sync(req: Optional[DashboardSnapshotRequest] = None) -> dict:
    """Comprehensive snapshot for the Strategic Quant Terminal."""
    try:
        from market.quotes import get_quote, get_ltp
        from analysis.market_structure import analyze_market_structure
        from analysis.volume_profile import analyze_volume_profile
        from market.indices import get_index
        from market.history import get_historical_data

        sym = (req.symbol if req and req.symbol else "NIFTY").upper().strip()
        exch = (req.exchange if req and req.exchange else "NSE").upper().strip()
        tf = req.timeframe if req and req.timeframe else "15m"

        # Belt-and-suspenders: re-normalize in case caller didn't pass exchange
        # (e.g. CRUDEOIL with no exchange → auto-detects MCX)
        from analysis.universe import normalize_symbol_exchange

        sym, exch = normalize_symbol_exchange(sym, exch)

        cache_key = f"dashboard_snapshot_v10_{sym}_{exch}_{tf}"
        force = bool(req and getattr(req, "force_refresh", False))
        if not force:
            try:
                from engine.analysis_cache import analysis_cache

                cached = analysis_cache.get_macro(cache_key)
                if (
                    cached
                    and isinstance(cached, dict)
                    and cached.get("symbol") == sym
                    and len(cached.get("watchlist", [])) >= 20
                    and cached.get("terminal_contract_version") == 2
                    and "automated_setup" in cached
                    and cached.get("councils") is not None
                    and len(cached.get("personas", [])) >= 13
                    and (cached.get("ltp") or 0) > 0
                    and "portfolio_heat" in cached  # v7 sentinel — rejects old v6 entries
                ):
                    return cached
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        # 1. Watchlist Quotes — comprehensive institutional universe (Equities, Indices, MCX Commodities, ETFs, Forex)
        watch_meta = [
            # Benchmark Indices
            {"symbol": "NIFTY 50", "inst": "NSE:NIFTY 50", "name": "NIFTY 50", "tag": "INDEX"},
            {"symbol": "BANKNIFTY", "inst": "NSE:NIFTY BANK", "name": "BANK NIFTY", "tag": "INDEX"},
            {
                "symbol": "FINNIFTY",
                "inst": "NSE:NIFTY FIN SERVICE",
                "name": "FIN NIFTY",
                "tag": "INDEX",
            },
            {"symbol": "SENSEX", "inst": "BSE:SENSEX", "name": "BSE SENSEX", "tag": "INDEX"},
            {"symbol": "INDIA VIX", "inst": "NSE:INDIA VIX", "name": "India VIX", "tag": "VIX"},
            # Banking & Financial Heavyweights
            {"symbol": "HDFCBANK", "inst": "NSE:HDFCBANK", "name": "HDFC Bank", "tag": "BANK"},
            {"symbol": "ICICIBANK", "inst": "NSE:ICICIBANK", "name": "ICICI Bank", "tag": "BANK"},
            {"symbol": "SBIN", "inst": "NSE:SBIN", "name": "State Bank of India", "tag": "BANK"},
            {
                "symbol": "KOTAKBANK",
                "inst": "NSE:KOTAKBANK",
                "name": "Kotak Mahindra",
                "tag": "BANK",
            },
            {"symbol": "AXISBANK", "inst": "NSE:AXISBANK", "name": "Axis Bank", "tag": "BANK"},
            {
                "symbol": "BAJFINANCE",
                "inst": "NSE:BAJFINANCE",
                "name": "Bajaj Finance",
                "tag": "FINANCE",
            },
            # Core Blue-Chips & Energy
            {"symbol": "RELIANCE", "inst": "NSE:RELIANCE", "name": "Reliance Ind", "tag": "ENERGY"},
            {"symbol": "LT", "inst": "NSE:LT", "name": "Larsen & Toubro", "tag": "INFRA"},
            {"symbol": "ITC", "inst": "NSE:ITC", "name": "ITC Ltd", "tag": "FMCG"},
            # Technology Leaders
            {"symbol": "INFY", "inst": "NSE:INFY", "name": "Infosys", "tag": "TECH"},
            {"symbol": "TCS", "inst": "NSE:TCS", "name": "Tata Consultancy", "tag": "TECH"},
            {"symbol": "HCLTECH", "inst": "NSE:HCLTECH", "name": "HCL Tech", "tag": "TECH"},
            {"symbol": "WIPRO", "inst": "NSE:WIPRO", "name": "Wipro Ltd", "tag": "TECH"},
            {"symbol": "COFORGE", "inst": "NSE:COFORGE", "name": "Coforge", "tag": "STAGE 2"},
            # Auto & Mobility
            {"symbol": "MARUTI", "inst": "NSE:MARUTI", "name": "Maruti Suzuki", "tag": "AUTO"},
            {"symbol": "M&M", "inst": "NSE:M&M", "name": "Mahindra & Mahindra", "tag": "AUTO"},
            # Telecom, Pharma, Consumer & Defense
            {
                "symbol": "BHARTIARTL",
                "inst": "NSE:BHARTIARTL",
                "name": "Bharti Airtel",
                "tag": "TELECOM",
            },
            {"symbol": "SUNPHARMA", "inst": "NSE:SUNPHARMA", "name": "Sun Pharma", "tag": "PHARMA"},
            {"symbol": "TITAN", "inst": "NSE:TITAN", "name": "Titan Company", "tag": "CONSUMER"},
            {"symbol": "TRENT", "inst": "NSE:TRENT", "name": "Trent Ltd", "tag": "STAGE 2"},
            {"symbol": "HAL", "inst": "NSE:HAL", "name": "Hindustan Aero", "tag": "DEFENSE"},
            {"symbol": "BEL", "inst": "NSE:BEL", "name": "Bharat Electronics", "tag": "DEFENSE"},
            {
                "symbol": "ADANIENT",
                "inst": "NSE:ADANIENT",
                "name": "Adani Enterprises",
                "tag": "STAGE 2",
            },
            # MCX Commodities (auto-converted to INR with quotation unit multipliers)
            {"symbol": "GOLD", "inst": "MCX:GOLD", "name": "MCX Gold Futures", "tag": "COMMODITY"},
            {
                "symbol": "SILVER",
                "inst": "MCX:SILVER",
                "name": "MCX Silver Futures",
                "tag": "COMMODITY",
            },
            {
                "symbol": "CRUDEOIL",
                "inst": "MCX:CRUDEOIL",
                "name": "MCX Crude Oil",
                "tag": "COMMODITY",
            },
            {
                "symbol": "NATURALGAS",
                "inst": "MCX:NATURALGAS",
                "name": "MCX Natural Gas",
                "tag": "COMMODITY",
            },
            {"symbol": "COPPER", "inst": "MCX:COPPER", "name": "MCX Copper", "tag": "COMMODITY"},
            # Benchmark ETFs
            {
                "symbol": "NIFTYBEES",
                "inst": "NSE:NIFTYBEES",
                "name": "Nippon Nifty ETF",
                "tag": "ETF",
            },
            {"symbol": "GOLDBEES", "inst": "NSE:GOLDBEES", "name": "Gold BeES ETF", "tag": "ETF"},
            {"symbol": "BANKBEES", "inst": "NSE:BANKBEES", "name": "Bank BeES ETF", "tag": "ETF"},
            # CDS Forex & Crypto
            {"symbol": "USDINR", "inst": "CDS:USDINR", "name": "USD/INR", "tag": "FOREX"},
            {"symbol": "BTC", "inst": "CRYPTO:BTC", "name": "Bitcoin", "tag": "CRYPTO"},
        ]
        # Dynamically inject the active symbol if not already covered
        setup_sym = sym.replace(" 50", "").strip()
        active_inst = f"{exch}:{setup_sym}"
        if not any(w["symbol"] == setup_sym or w["inst"] == active_inst for w in watch_meta):
            watch_meta.append(
                {"symbol": setup_sym, "inst": active_inst, "name": setup_sym, "tag": exch}
            )

        quotes_map = {}
        try:
            quotes_map = get_quote([w["inst"] for w in watch_meta])
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        def _resolve_quote(w: dict):
            """Try all key variants: inst → symbol → short symbol → stripped symbol."""
            for key in (
                w["inst"],
                w["symbol"],
                w["inst"].split(":")[-1],
                w["symbol"].replace(" 50", ""),
                w["symbol"].replace(" BANK", ""),
            ):
                q = quotes_map.get(key)
                if q and q.last_price:
                    return q
            return None

        watchlist = []
        for w in watch_meta:
            q = _resolve_quote(w)
            ltp = float(q.last_price) if q and q.last_price else 0.0
            chg = float(q.change) if q and q.change is not None else 0.0
            chg_pct = float(q.change_pct) if q and q.change_pct is not None else 0.0
            watchlist.append(
                {
                    "symbol": w["symbol"],
                    "name": w["name"],
                    "tag": w["tag"],
                    "ltp": round(ltp, 2),
                    "change": round(chg, 2),
                    "change_pct": round(chg_pct, 2),
                }
            )

        # Multi-Asset Live Ticker Ribbon (Indices, Commodities, Crypto)
        ribbon_spec = [
            {
                "symbol": "NIFTY",
                "display_name": "NIFTY 50",
                "inst": "NSE:NIFTY 50",
                "category": "INDEX",
                "unit": "Rs. ",
            },
            {
                "symbol": "BANKNIFTY",
                "display_name": "BANK NIFTY",
                "inst": "NSE:NIFTY BANK",
                "category": "INDEX",
                "unit": "Rs. ",
            },
            {
                "symbol": "SENSEX",
                "display_name": "SENSEX",
                "inst": "BSE:SENSEX",
                "category": "INDEX",
                "unit": "Rs. ",
            },
            {
                "symbol": "FINNIFTY",
                "display_name": "FIN NIFTY",
                "inst": "NSE:NIFTY FIN SERVICE",
                "category": "INDEX",
                "unit": "Rs. ",
            },
            {
                "symbol": "INDIA VIX",
                "display_name": "INDIA VIX",
                "inst": "NSE:INDIA VIX",
                "category": "VIX",
                "unit": "pts",
            },
            {
                "symbol": "CRUDEOIL",
                "display_name": "CRUDE OIL",
                "inst": "MCX:CRUDEOIL",
                "category": "COMMODITY",
                "unit": "Rs. /bbl",
            },
            {
                "symbol": "GOLD",
                "display_name": "GOLD",
                "inst": "MCX:GOLD",
                "category": "COMMODITY",
                "unit": "Rs. /10g",
            },
            {
                "symbol": "SILVER",
                "display_name": "SILVER",
                "inst": "MCX:SILVER",
                "category": "COMMODITY",
                "unit": "Rs. /kg",
            },
            {
                "symbol": "BTC",
                "display_name": "BITCOIN",
                "inst": "CRYPTO:BTC",
                "category": "CRYPTO",
                "unit": "$",
            },
        ]
        live_tickers = []
        for r in ribbon_spec:
            q = _resolve_quote(r)
            ltp = float(q.last_price) if q and q.last_price else 0.0
            chg = float(q.change) if q and q.change is not None else 0.0
            chg_pct = float(q.change_pct) if q and q.change_pct is not None else 0.0
            live_tickers.append(
                {
                    "symbol": r["symbol"],
                    "display_name": r["display_name"],
                    "inst": r["inst"],
                    "category": r["category"],
                    "unit": r["unit"],
                    "ltp": round(ltp, 2),
                    "change": round(chg, 2),
                    "change_pct": round(chg_pct, 2),
                    "direction": "up" if chg_pct > 0 else ("down" if chg_pct < 0 else "flat"),
                }
            )

        # Target Setup — quote specifically for the active sym (reuse from batch if already fetched)
        q_obj = (
            quotes_map.get(active_inst)
            or quotes_map.get(setup_sym)
            or (get_quote([active_inst]) or {}).get(active_inst)
        )
        cur_ltp = float(q_obj.last_price) if q_obj and q_obj.last_price else 0.0
        if not cur_ltp:
            cur_ltp = get_ltp(active_inst)

        cur_vwap = getattr(q_obj, "vwap", None) if q_obj else None
        if not cur_vwap or cur_vwap <= 0:
            from market.quotes import get_computed_vwap

            cur_vwap = get_computed_vwap(setup_sym, exchange=exch)

        # Fetch options snapshot and OHLCV history concurrently with a strict bounded deadline
        # so broker throttling/timeouts never push dashboard_snapshot past the UI 15s cutoff.
        pcr_val = None
        max_pain_val = None
        df = None
        tf_clean = str(tf).lower()
        inv = (
            "15m"
            if "15" in tf_clean
            else (
                "5m"
                if "5" in tf_clean
                else (
                    "1h"
                    if "1h" in tf_clean or "hour" in tf_clean
                    else (
                        "1w"
                        if "w" in tf_clean
                        else (
                            "1m"
                            if "m" in tf_clean and "15" not in tf_clean and "5" not in tf_clean
                            else "1d"
                        )
                    )
                )
            )
        )
        d_count = 15 if inv in ["5m", "15m"] else (90 if inv == "1h" else 365)

        def _fetch_opt_snap():
            try:
                from market.options import get_options_snapshot

                return get_options_snapshot(setup_sym)
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
                return None

        def _fetch_hist():
            try:
                return get_historical_data(setup_sym, interval=inv, days=d_count, exchange=exch)
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
                return None

        _io_exec = get_io_executor()
        _fut_opt = _io_exec.submit(_fetch_opt_snap)
        _fut_hist = _io_exec.submit(_fetch_hist)
        _done_data, _pending_data = concurrent.futures.wait([_fut_opt, _fut_hist], timeout=4.5)
        if _pending_data:
            logger.info(
                "[dashboard_snapshot] Bounded 4.5s data deadline reached for %s (%d pending); continuing with partial data.",
                setup_sym,
                len(_pending_data),
            )

        if _fut_opt in _done_data:
            opt_snap = _fut_opt.result()
            if opt_snap and opt_snap[0]:
                chain = opt_snap[0]
                ce_oi = sum(
                    int(getattr(c, "oi", 0) or 0)
                    for c in chain
                    if getattr(c, "option_type", "") == "CE"
                )
                pe_oi = sum(
                    int(getattr(c, "oi", 0) or 0)
                    for c in chain
                    if getattr(c, "option_type", "") == "PE"
                )
                if ce_oi > 0:
                    pcr_val = round(pe_oi / ce_oi, 2)
                strikes = sorted(
                    {
                        float(getattr(c, "strike", 0.0) or 0.0)
                        for c in chain
                        if getattr(c, "strike", 0.0)
                    }
                )
                if strikes:
                    loss_by_strike = {}
                    for s in strikes:
                        total_loss = 0.0
                        for c in chain:
                            stk = float(getattr(c, "strike", 0.0) or 0.0)
                            oi = int(getattr(c, "oi", 0) or 0)
                            if not oi or not stk:
                                continue
                            if getattr(c, "option_type", "") == "CE" and s > stk:
                                total_loss += (s - stk) * oi
                            elif getattr(c, "option_type", "") == "PE" and s < stk:
                                total_loss += (stk - s) * oi
                        loss_by_strike[s] = total_loss
                    if loss_by_strike:
                        max_pain_val = min(loss_by_strike, key=loss_by_strike.get)

        if _fut_hist in _done_data:
            df = _fut_hist.result()

        # Upsert active symbol into watchlist so frontend always gets live price
        # (handles non-standard symbols like MCX commodities that may not be in the fixed list)
        cur_chg_pct = float(q_obj.change_pct) if q_obj and q_obj.change_pct is not None else 0.0
        existing_idx = next((i for i, w in enumerate(watchlist) if w["symbol"] == setup_sym), None)
        active_entry = {
            "symbol": setup_sym,
            "name": setup_sym,
            "tag": exch,
            "ltp": round(cur_ltp, 2),
            "change": round(float(q_obj.change) if q_obj and q_obj.change is not None else 0.0, 2),
            "change_pct": round(cur_chg_pct, 2),
        }
        if existing_idx is not None:
            # Update in-place, preserving name/tag from watch_meta if we already have it
            existing = watchlist[existing_idx]
            watchlist[existing_idx] = {
                **existing,
                "ltp": active_entry["ltp"],
                "change": active_entry["change"],
                "change_pct": active_entry["change_pct"],
            }
        else:
            watchlist.append(active_entry)

        if not cur_ltp or cur_ltp <= 0:
            if df is not None and not df.empty and "close" in df.columns:
                cur_ltp = float(df["close"].iloc[-1])
            else:
                try:
                    idx = get_index(setup_sym)
                    if idx and idx.last_price > 0:
                        cur_ltp = float(idx.last_price)
                except Exception as e_suppressed:
                    logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
                if not cur_ltp or cur_ltp <= 0:
                    unavail_payload = {
                        "terminal_contract_version": 2,
                        "_status": "UNAVAILABLE",
                        "reason": "No current quote or verified historical close is available for this symbol.",
                        "symbol": sym,
                        "exchange": exch,
                        "timeframe": tf,
                        "ltp": 0.0,
                        "watchlist": watchlist,
                        "personas": [],
                        "automated_setup": None,
                        "flows": None,
                        "sector_matrix": [],
                        "rrg_sectors": [],
                        "multi_tf": None,
                        "global_macro": None,
                        "provenance": {"data_source": "UNAVAILABLE", "is_real_time": False},
                    }
                    return unavail_payload

        # Market Structure & Volume Profile for active symbol
        ms_report = None
        vp_report = None
        try:
            ms_report = analyze_market_structure(setup_sym, df=df, exchange=exch)
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
        try:
            vp_report = analyze_volume_profile(setup_sym, df=df, exchange=exch)
        except Exception as e_suppressed:
            logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        # Real quantitative analysis for setup_sym (executed concurrently for Indian equities)
        fund_snap = None
        forensic_rep = None
        mb_rep = None

        is_equity = exch in ("NSE", "BSE") and not any(
            idx in setup_sym for idx in ["NIFTY", "SENSEX", "BANKEX", "VIX", "BEES"]
        )

        if is_equity:

            def _fetch_fund():
                try:
                    from analysis.fundamental import analyse as analyse_fund

                    return analyse_fund(setup_sym)
                except Exception:
                    return None

            def _fetch_forensic():
                try:
                    from analysis.forensic import audit_forensics

                    return audit_forensics(setup_sym)
                except Exception:
                    return None

            def _fetch_mb():
                try:
                    from analysis.multibagger import scan_multibagger_opportunity

                    return scan_multibagger_opportunity(setup_sym)
                except Exception:
                    return None

            executor = get_io_executor()
            fut_fund = executor.submit(_fetch_fund)
            fut_forensic = executor.submit(_fetch_forensic)
            fut_mb = executor.submit(_fetch_mb)

            done, _ = concurrent.futures.wait([fut_fund, fut_forensic, fut_mb], timeout=2.0)
            if fut_fund in done:
                try:
                    fund_snap = fut_fund.result()
                except Exception as e_suppressed:
                    logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
            if fut_forensic in done:
                try:
                    forensic_rep = fut_forensic.result()
                except Exception as e_suppressed:
                    logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")
            if fut_mb in done:
                try:
                    mb_rep = fut_mb.result()
                except Exception as e_suppressed:
                    logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        # Technical setups require valid LTP. If df/ms_report/vp_report are not computed, synthesize sound fallback quant metrics
        if cur_ltp <= 0:
            unavail_payload = {
                "terminal_contract_version": 2,
                "_status": "UNAVAILABLE",
                "reason": "Historical OHLCV or real-time market quote is incomplete for this instrument.",
                "symbol": sym,
                "exchange": exch,
                "timeframe": tf,
                "ltp": 0.0,
                "watchlist": watchlist,
                "personas": [],
                "automated_setup": None,
                "flows": None,
                "sector_matrix": [],
                "rrg_sectors": [],
                "multi_tf": None,
                "global_macro": None,
                "provenance": {"data_source": "PARTIAL", "is_real_time": False},
            }
            return unavail_payload

        # Ensure market structure and volume profile entities exist for setup calculation
        # If analyzers returned None, derive genuine levels from real OHLCV if available
        if ms_report is None and df is not None and not df.empty:

            class _DynamicMS:
                regime = (
                    "BULLISH"
                    if float(df["close"].iloc[-1]) >= float(df["close"].iloc[0])
                    else "BEARISH"
                )
                structure_score = (
                    5 if float(df["close"].iloc[-1]) >= float(df["close"].iloc[0]) else -5
                )
                active_demand_zones = []
                active_supply_zones = []

            ms_report = _DynamicMS()

        if vp_report is None and df is not None and not df.empty:
            try:
                poc_idx = df["volume"].idxmax() if "volume" in df.columns else df.index[-1]
                poc_p = float(df.loc[poc_idx, "close"])
            except Exception:
                poc_p = cur_ltp
            try:
                avg_v = (
                    float(df["volume"].rolling(20, min_periods=3).mean().dropna().iloc[-1])
                    if len(df) >= 3
                    else 1.0
                )
                rvol_calc = float(round(df["volume"].iloc[-1] / max(1.0, avg_v), 2))
            except Exception:
                rvol_calc = 1.0

            class _DynamicVP:
                rvol_20d = rvol_calc
                poc_price = poc_p
                vah_price = float(df["high"].max())
                val_price = float(df["low"].min())
                footprint_bias = (
                    "ACCUMULATION"
                    if float(df["close"].iloc[-1]) >= float(df["open"].iloc[-1])
                    else "DISTRIBUTION"
                )

            vp_report = _DynamicVP()

        # Compute adaptive True Range / ATR from df for volatility risk models
        atr_val = None
        if df is not None and len(df) >= 14:
            try:
                from analysis.technical import atr as calc_atr

                atr_s = calc_atr(df, period=14)
                if not atr_s.dropna().empty:
                    val = float(atr_s.dropna().iloc[-1])
                    if val > 0:
                        atr_val = val
            except Exception as e_suppressed:
                logger.debug(f"[web.skills] Non-fatal exception suppressed: {e_suppressed}")

        effective_atr = (
            atr_val if (atr_val is not None and atr_val > 0) else max(cur_ltp * 0.015, 1.0)
        )

        personas, councils, persona_lookup = build_personas_and_councils(
            atr_val=atr_val,
            cur_ltp=cur_ltp,
            df=df,
            forensic_rep=forensic_rep,
            fund_snap=fund_snap,
            is_equity=is_equity,
            mb_rep=mb_rep,
            ms_report=ms_report,
            setup_sym=setup_sym,
            vp_report=vp_report,
        )
        return build_context_and_assemble_payload(
            atr_val=atr_val,
            cache_key=cache_key,
            councils=councils,
            cur_ltp=cur_ltp,
            cur_vwap=cur_vwap,
            df=df,
            effective_atr=effective_atr,
            exch=exch,
            live_tickers=live_tickers,
            max_pain_val=max_pain_val,
            ms_report=ms_report,
            pcr_val=pcr_val,
            persona_lookup=persona_lookup,
            personas=personas,
            q_obj=q_obj,
            quotes_map=quotes_map,
            setup_sym=setup_sym,
            sym=sym,
            tf=tf,
            vp_report=vp_report,
            watchlist=watchlist,
        )
    except Exception as e:
        logger.exception(f"[dashboard_snapshot] Failed to compute snapshot: {e}")
        raise _err(str(e))
