"""
market/order_book_analytics.py
──────────────────────────────
Institutional microstructure metrics, Greeks enrichment, and RAM-first
order-book snapshot resolution across live WebSocket, TBT 50-depth, and broker failover.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict
from typing import Any, Optional, Union

from config.constants import FNO_INDEX_ROOTS
from market.instruments import canonical_symbol
from market.order_book_depth import BisectDepthBook, DepthLevel, OrderBookSnapshot

logger = logging.getLogger(__name__)


def resolve_option_greeks(symbol: str, ltp: float = 0.0) -> Optional[dict[str, Any]]:
    """
    Resolve and compute option Greeks (delta, gamma, theta, vega, iv) if symbol is an option.
    Uses Black-Scholes analytical formulas with underlying spot resolution.
    """
    import re

    clean = canonical_symbol(symbol)
    match = re.search(r"(\d+(?:\.\d+)?)\s*(CE|PE)$", clean)
    if not match:
        return None
    try:
        from analysis.options import compute_greeks
        from market.calendar import get_active_derivative_expiry
        from market.quotes import get_quote

        strike = float(match.group(1))
        opt_type = match.group(2)
        prefix_part = clean[: match.start()].strip()
        index_prefixes = ("BANKNIFTY", "MIDCPNIFTY", "FINNIFTY", "BANKEX", "NIFTY", "SENSEX")
        matched_idx = next((idx for idx in index_prefixes if prefix_part.startswith(idx)), None)
        if matched_idx:
            und = matched_idx
        else:
            und_match = re.match(r"^([A-Za-z_&]+)", prefix_part)
            und = und_match.group(1).upper() if und_match else "NIFTY"

        spot_p = strike
        try:
            spot_q = get_quote([und], ws_only=True)
            q_obj = (
                spot_q.get(und)
                or spot_q.get(f"NSE:{und}")
                or spot_q.get(f"NSE:{und}50-INDEX")
                or spot_q.get(f"NSE:{und}BANK-INDEX")
            )
            if q_obj and getattr(q_obj, "ltp", 0.0) > 0:
                spot_p = float(q_obj.ltp)
        except Exception as e_suppressed:
            logger.debug(f"[market.order_book] Spot quote lookup suppressed: {e_suppressed}")

        from config.constants import now_ist

        today = now_ist().date()
        exp_d = get_active_derivative_expiry(clean, ref_date=today)
        exp_date = exp_d.isoformat()
        days_to_thu = max(0, (exp_d - today).days)

        eval_ltp = (
            ltp
            if ltp > 0
            else max(
                0.5,
                abs(spot_p - strike)
                if (opt_type == "CE" and spot_p > strike) or (opt_type == "PE" and spot_p < strike)
                else 20.0,
            )
        )

        g = compute_greeks(
            spot=spot_p, strike=strike, expiry=exp_date, option_type=opt_type, ltp=eval_ltp
        )
        return {
            "delta": round(g.delta, 3),
            "gamma": round(g.gamma, 5),
            "theta": round(g.theta, 2),
            "vega": round(g.vega, 2),
            "iv_pct": round(g.iv_pct, 1),
            "spot": spot_p,
            "strike": strike,
            "option_type": opt_type,
            "dte": days_to_thu,
        }
    except Exception as e:
        logger.debug(f"[market.order_book] Failed computing Greeks for {symbol}: {e}")
        return None


def compute_order_book_metrics(
    symbol: str,
    raw_depth: Union[dict[str, Any], BisectDepthBook],
    ltp: float = 0.0,
    recent_trades_volume: Optional[float] = None,
    live_broker_connected: bool = False,
    provenance: str = "LIVE_BROKER_L2",
    greeks: Optional[dict[str, Any]] = None,
) -> OrderBookSnapshot:
    """Compute institutional microstructure metrics from 5/20/50-depth dicts or BisectDepthBook."""
    if isinstance(raw_depth, BisectDepthBook):
        book = raw_depth
    else:
        bids_raw = raw_depth.get("buy", []) or raw_depth.get("bids", [])
        asks_raw = raw_depth.get("sell", []) or raw_depth.get("asks", [])
        book = BisectDepthBook(max_depth=50)
        book.batch_update(bids_raw, asks_raw)

    bids = [
        DepthLevel(price=b["price"], quantity=b["quantity"], orders=b["orders"])
        for b in book.get_bids(50)
    ]
    asks = [
        DepthLevel(price=a["price"], quantity=a["quantity"], orders=a["orders"])
        for a in book.get_asks(50)
    ]

    best_bid = book.best_bid if book.best_bid > 0 else ltp
    best_ask = book.best_ask if book.best_ask > 0 else ltp
    calc_ltp = (
        ltp if ltp > 0 else ((best_bid + best_ask) / 2.0 if best_bid > 0 and best_ask > 0 else 0.0)
    )

    spread = book.spread if best_ask > 0 and best_bid > 0 else 0.0
    spread_pct = round((spread / calc_ltp * 100), 3) if calc_ltp > 0 else 0.0

    # Full-book totals for iceberg/wall/liquidity analytics; true top-5 slice for obi_5
    tot_bid_qty = sum(b.quantity for b in bids)
    tot_ask_qty = sum(a.quantity for a in asks)
    tot_depth = tot_bid_qty + tot_ask_qty
    top5_bid_qty = sum(b.quantity for b in bids[:5])
    top5_ask_qty = sum(a.quantity for a in asks[:5])
    top5_depth = top5_bid_qty + top5_ask_qty
    obi_5 = round((top5_bid_qty - top5_ask_qty) / top5_depth, 3) if top5_depth > 0 else 0.0

    weights = [1.0, 0.8, 0.6, 0.4, 0.2]
    weighted_bid = sum(
        b.quantity * (weights[i] if i < len(weights) else 0.1) for i, b in enumerate(bids)
    )
    weighted_ask = sum(
        a.quantity * (weights[i] if i < len(weights) else 0.1) for i, a in enumerate(asks)
    )
    w_tot = weighted_bid + weighted_ask
    obi_weighted = round((weighted_bid - weighted_ask) / max(1.0, w_tot), 3) if w_tot > 0 else 0.0

    if obi_weighted >= 0.55:
        bias = "HEAVY_ACCUMULATION"
    elif obi_weighted >= 0.20:
        bias = "BUY_LEAN"
    elif obi_weighted <= -0.55:
        bias = "HEAVY_DISTRIBUTION"
    elif obi_weighted <= -0.20:
        bias = "SELL_LEAN"
    else:
        bias = "BALANCED"

    iceberg_detected = False
    iceberg_side = None
    iceberg_price = None
    absorption_score = int(min(100, max(0, 50 + int(obi_weighted * 50))))

    if recent_trades_volume is not None and recent_trades_volume > 0:
        avg_bid_depth = tot_bid_qty / max(1, len(bids))
        if (
            best_bid > 0
            and recent_trades_volume > (avg_bid_depth * 2.8)
            and best_bid >= calc_ltp * 0.999
        ):
            iceberg_detected = True
            iceberg_side = "BUY"
            iceberg_price = best_bid
            absorption_score = min(98, absorption_score + 25)
        elif best_ask > 0 and recent_trades_volume > ((tot_ask_qty / max(1, len(asks))) * 2.8):
            iceberg_detected = True
            iceberg_side = "SELL"
            iceberg_price = best_ask
            absorption_score = max(5, absorption_score - 25)

    if spread_pct > 0.4:
        liq_status = "SPREAD_SHOCK"
    elif tot_depth < 100:
        liq_status = "THIN_BOOK"
    else:
        liq_status = "NORMAL"

    has_resting_wall = False
    wall_side = None
    wall_qty = 0
    wall_price = None
    wall_ratio = 1.0
    avg_bid_depth = tot_bid_qty / max(1, len(bids)) if bids else 0
    avg_ask_depth = tot_ask_qty / max(1, len(asks)) if asks else 0
    for b in bids:
        if avg_bid_depth > 0 and b.quantity / avg_bid_depth >= 2.8 and b.quantity >= 100:
            has_resting_wall = True
            wall_side, wall_qty, wall_price = "BID", b.quantity, b.price
            wall_ratio = round(b.quantity / avg_bid_depth, 1)
            break
    if not has_resting_wall:
        for a in asks:
            if avg_ask_depth > 0 and a.quantity / avg_ask_depth >= 2.8 and a.quantity >= 100:
                has_resting_wall = True
                wall_side, wall_qty, wall_price = "ASK", a.quantity, a.price
                wall_ratio = round(a.quantity / avg_ask_depth, 1)
                break

    rolling_vwap = round(book.rolling_tick_vwap, 4) if book.rolling_tick_vwap > 0 else None
    rolling_vol = (
        round(book.rolling_tick_volatility, 4) if book.rolling_tick_volatility > 0 else 0.0
    )

    if greeks is None:
        greeks = resolve_option_greeks(symbol, calc_ltp)

    sym_u = str(symbol or "").upper()
    is_bse_cap = sym_u.startswith(("BSE:", "BFO:")) or any(k in sym_u for k in ("SENSEX", "BANKEX"))
    is_tbt_prov = "TBT" in str(provenance or "").upper()
    visible_levels = max(len(bids), len(asks))
    tbt_supported = not is_bse_cap
    if is_bse_cap:
        cap_label = "BSE_DATA_SOCKET_5_DEPTH"
        depth_levels = min(5, visible_levels) if visible_levels > 0 else 5
    elif is_tbt_prov or visible_levels > 5:
        cap_label = "NSE_TBT_50_DEPTH"
        depth_levels = max(visible_levels, 50 if is_tbt_prov else visible_levels)
    else:
        cap_label = "L2_5_DEPTH"
        depth_levels = visible_levels if visible_levels > 0 else 5

    return OrderBookSnapshot(
        symbol=symbol,
        ltp=calc_ltp,
        spread=round(spread, 2),
        spread_pct=spread_pct,
        total_bid_qty=tot_bid_qty,
        total_ask_qty=tot_ask_qty,
        obi_5=obi_5,
        obi_weighted=obi_weighted,
        bias=bias,
        iceberg_detected=iceberg_detected,
        iceberg_side=iceberg_side,
        iceberg_price=iceberg_price,
        absorption_score=absorption_score,
        liquidity_status=liq_status,
        live_broker_connected=live_broker_connected,
        provenance=provenance,
        bids=[asdict(b) for b in bids],
        asks=[asdict(a) for a in asks],
        rolling_tick_vwap=rolling_vwap,
        rolling_tick_volatility=rolling_vol,
        has_resting_wall=has_resting_wall,
        wall_side=wall_side,
        wall_price=wall_price,
        wall_qty=wall_qty,
        wall_ratio=wall_ratio,
        greeks=greeks,
        tbt_supported=tbt_supported,
        depth_levels=depth_levels,
        depth_capability=cap_label,
    )


def _fetch_rest_order_book_snapshot(
    symbol: str,
    query_sym: str,
    clean_sym: str,
    sym_to_report: str,
    is_index_spot: bool,
) -> Optional[OrderBookSnapshot]:
    try:
        from brokers.session import (
            get_all_brokers,
            get_data_broker,
            get_data_broker_key,
            get_execution_broker,
        )

        brk = None
        try:
            brk = get_data_broker()
        except Exception as e_sup:
            logger.debug(f"[market.order_book] get_data_broker note: {e_sup}")
        if not brk:
            try:
                brk = get_execution_broker()
            except Exception as e_sup:
                logger.debug(f"[market.order_book] get_execution_broker note: {e_sup}")

        skip_fyers_rest = False
        if brk and getattr(brk, "name", "").lower() == "fyers":
            try:
                from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

                if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_QUOTES):
                    skip_fyers_rest = True
            except Exception:
                skip_fyers_rest = False

        primary_raised = False
        if not skip_fyers_rest and not is_index_spot and brk and hasattr(brk, "get_market_depth"):
            try:
                depth_dict = brk.get_market_depth(query_sym)
            except Exception as e_pri_depth:
                primary_raised = True
                depth_dict = None
                logger.debug(
                    "[market.order_book] Primary depth fetch error for %s: %s",
                    query_sym,
                    e_pri_depth,
                )
            if depth_dict and (depth_dict.get("bids") or depth_dict.get("buy")):
                raw_depth = {
                    "buy": depth_dict.get("bids") or depth_dict.get("buy", []),
                    "sell": depth_dict.get("asks") or depth_dict.get("sell", []),
                }
                return compute_order_book_metrics(
                    sym_to_report,
                    raw_depth,
                    depth_dict.get("ltp", 0.0),
                    live_broker_connected=True,
                    provenance=f"LIVE_{brk.name.upper()}_L2"
                    if hasattr(brk, "name")
                    else "LIVE_BROKER_L2",
                )

        if (
            not skip_fyers_rest
            and not primary_raised
            and not is_index_spot
            and brk
            and hasattr(brk, "get_quote")
        ):
            try:
                q = brk.get_quote(query_sym)
                if q and hasattr(q, "depth") and q.depth:
                    return compute_order_book_metrics(
                        sym_to_report,
                        q.depth,
                        getattr(q, "last_price", 0.0),
                        live_broker_connected=True,
                        provenance="LIVE_BROKER_L2",
                    )
            except Exception as e_pri_q:
                primary_raised = True
                logger.debug(
                    "[market.order_book] Primary quote depth error for %s: %s", query_sym, e_pri_q
                )

        if not is_index_spot and (brk is None or skip_fyers_rest or primary_raised):
            _rem_dl_sec: Optional[float] = None
            try:
                from market.fyers_rate_gate import get_thread_rate_deadline

                _dl_sec = get_thread_rate_deadline()
                if _dl_sec is not None:
                    _rem_dl_sec = float(_dl_sec) - time.monotonic()
            except Exception:
                _rem_dl_sec = None

            if _rem_dl_sec is None or _rem_dl_sec >= 5.0:
                pri_key = get_data_broker_key() or "fyers"
                for sec_key, sec_broker in get_all_brokers().items():
                    if sec_key == pri_key or getattr(sec_broker, "_is_mock", False):
                        continue
                    if sec_key == "flattrade":
                        try:
                            from market.flattrade_rate_gate import get_flattrade_rate_gate

                            rg = get_flattrade_rate_gate()
                            if (
                                getattr(rg, "_cooldown_until", 0.0) > time.time()
                                or len(getattr(rg, "_waiters", ())) >= 2
                            ):
                                continue
                        except Exception as e_sup:
                            logger.debug(f"[order_book] Non-fatal exception suppressed: {e_sup}")
                    if hasattr(sec_broker, "get_market_depth"):
                        try:
                            sec_depth = sec_broker.get_market_depth(query_sym)
                            if sec_depth and (sec_depth.get("bids") or sec_depth.get("buy")):
                                raw_depth = {
                                    "buy": sec_depth.get("bids") or sec_depth.get("buy", []),
                                    "sell": sec_depth.get("asks") or sec_depth.get("sell", []),
                                }
                                return compute_order_book_metrics(
                                    sym_to_report,
                                    raw_depth,
                                    sec_depth.get("ltp", 0.0),
                                    live_broker_connected=True,
                                    provenance=f"LIVE_{sec_key.upper()}_L2",
                                )
                        except Exception as e_sec:
                            logger.debug(
                                f"[market.order_book] Secondary broker {sec_key} depth failed: {e_sec}"
                            )
    except Exception as e:
        logger.debug("Failed fetching broker depth for %s: %s", clean_sym, e)
    return None


def analyze_symbol_order_book(
    symbol: str,
    *,
    allow_rest_fallback: bool = False,
    auto_subscribe: Optional[bool] = None,
) -> OrderBookSnapshot:
    """Resolve real-time L2/L3 order-book snapshot from RAM first, with optional REST fallback."""
    from market.order_book import get_depth_book

    is_mcx = symbol.upper().startswith("MCX:")
    is_bse = symbol.upper().startswith("BSE:")
    is_cds = symbol.upper().startswith("CDS:")
    clean_sym = canonical_symbol(symbol)
    if is_mcx or clean_sym.startswith(
        ("CRUDEOIL", "NATURALGAS", "GOLD", "SILVER", "COPPER", "ZINC", "ALUMINIUM")
    ):
        is_mcx = True
        query_sym = f"MCX:{clean_sym}" if not symbol.upper().startswith("MCX:") else symbol
        sym_to_report = query_sym
    elif is_cds or clean_sym.startswith(("USDINR", "EURINR", "GBPINR", "JPYINR")):
        query_sym = symbol if symbol.upper().startswith(("NSE:", "CDS:")) else f"NSE:{clean_sym}"
        sym_to_report = symbol if symbol.upper().startswith("CDS:") else f"CDS:{clean_sym}"
    elif is_bse or symbol.upper().startswith("BSE:"):
        query_sym = symbol if symbol.upper().startswith("BSE:") else f"BSE:{clean_sym}"
        sym_to_report = clean_sym
    else:
        query_sym = symbol if symbol.upper().startswith("NSE:") else f"NSE:{clean_sym}"
        sym_to_report = clean_sym

    is_index_spot = (
        clean_sym in FNO_INDEX_ROOTS or clean_sym.endswith("-INDEX") or "-INDEX" in symbol.upper()
    )
    if is_index_spot:
        try:
            from market.fyers_tbt_manager import resolve_tradable_tbt_symbol

            fut_sym = resolve_tradable_tbt_symbol(clean_sym)
            if not fut_sym and clean_sym in ("SENSEX", "BANKEX"):
                from market.symbol_master import resolve_active_future

                fut_sym = resolve_active_future(clean_sym, exch="BSE")
            if fut_sym and fut_sym != symbol and fut_sym != clean_sym:
                snap = analyze_symbol_order_book(
                    fut_sym,
                    allow_rest_fallback=allow_rest_fallback,
                    **({"auto_subscribe": auto_subscribe} if auto_subscribe is not None else {}),
                )
                snap.symbol = clean_sym
                return snap
        except Exception as e_idx_proxy:
            logger.debug(
                f"[analyze_symbol_order_book] Index future resolution fallback: {e_idx_proxy}"
            )

    cached_book = get_depth_book(clean_sym)
    if not (cached_book.best_bid > 0 and cached_book.best_ask > 0):
        cached_book = get_depth_book(query_sym)
    if cached_book.best_bid > 0 and cached_book.best_ask > 0:
        stream_ltp = 0.0
        try:
            from market.websocket import ws_manager

            tk = (
                ws_manager.get_tick(query_sym)
                or ws_manager.get_tick(clean_sym)
                or ws_manager.get_tick(symbol)
            )
            if tk is not None and float(getattr(tk, "ltp", 0.0) or 0.0) > 0:
                stream_ltp = float(tk.ltp)
        except Exception as e_ws_ltp:
            logger.debug(f"[market.order_book] WS LTP lookup fallback: {e_ws_ltp}")
        if stream_ltp <= 0:
            stream_ltp = round((cached_book.best_bid + cached_book.best_ask) / 2.0, 2) or float(
                cached_book.rolling_tick_vwap or 0.0
            )
        return compute_order_book_metrics(
            sym_to_report,
            cached_book,
            ltp=stream_ltp,
            live_broker_connected=True,
            provenance="LIVE_STREAM_L2",
        )

    try:
        from market.fyers_tbt_manager import FyersTbtManager

        tbt = FyersTbtManager()
        with tbt._depth_lock:
            tbt_obj = (
                tbt._depth_cache.get(symbol)
                or tbt._depth_cache.get(query_sym)
                or tbt._depth_cache.get(clean_sym)
                or tbt._depth_cache.get(f"NSE:{clean_sym}")
                or tbt._depth_cache.get(f"BSE:{clean_sym}")
                or tbt._depth_cache.get(f"MCX:{clean_sym}")
                or tbt._depth_cache.get(f"CDS:{clean_sym}")
            )
            if not tbt_obj and not (
                clean_sym.endswith(("FUT", "CE", "PE")) and any(ch.isdigit() for ch in clean_sym)
            ):
                try:
                    from market.fyers_tbt_manager import resolve_stock_future

                    stk_fut = resolve_stock_future(clean_sym)
                    if stk_fut:
                        tbt_obj = tbt._depth_cache.get(stk_fut)
                except Exception as e_stk:
                    logger.debug(f"[market.order_book] resolve_stock_future suppressed: {e_stk}")
        if not tbt_obj:
            try:
                from config.runtime_profile import get_process_role

                if get_process_role() == "control":
                    from engine.compute_telemetry import get_bridged_tbt_depth
                    from market.fyers_tbt_manager import is_fresh_tbt_depth

                    for cand_k in (symbol, query_sym, clean_sym):
                        bridged = get_bridged_tbt_depth(cand_k)
                        if bridged and is_fresh_tbt_depth(bridged):
                            tbt_obj = bridged
                            break
            except Exception as e_bridge:
                logger.debug(f"[market.order_book] Bridged TBT lookup skipped: {e_bridge}")
        if tbt_obj and (tbt_obj.get("bids") or tbt_obj.get("asks")):
            raw_depth = {
                "buy": [
                    {"price": b["price"], "quantity": b["qty"], "orders": b.get("orders", 1)}
                    for b in tbt_obj.get("bids", [])
                ],
                "sell": [
                    {"price": a["price"], "quantity": a["qty"], "orders": a.get("orders", 1)}
                    for a in tbt_obj.get("asks", [])
                ],
            }
            return compute_order_book_metrics(
                sym_to_report,
                raw_depth,
                tbt_obj.get("ltp", 0.0),
                live_broker_connected=True,
                provenance="LIVE_STREAM_TBT_50",
            )
    except Exception as e_tbt:
        logger.debug(f"[market.order_book] TBT depth lookup suppressed: {e_tbt}")

    # Channel-12 5-level DepthUpdate WebSocket stream (for BFO SENSEX/BANKEX & non-TBT symbols)
    try:
        from config.runtime_profile import get_process_role
        from market.websocket import ws_manager

        d5_obj = None
        for cand_d5 in (symbol, query_sym, clean_sym):
            d5_obj = ws_manager.get_l2_depth(cand_d5, max_age_seconds=30.0)
            if d5_obj:
                break
        if not d5_obj and get_process_role() == "control":
            from engine.compute_telemetry import get_bridged_depth_5

            for cand_d5 in (symbol, query_sym, clean_sym):
                d5_obj = get_bridged_depth_5(cand_d5, max_age_sec=30.0)
                if d5_obj:
                    break
        if d5_obj and (d5_obj.get("bids") or d5_obj.get("asks")):
            raw_depth = {
                "buy": [
                    {
                        "price": b["price"],
                        "quantity": b.get("quantity", b.get("qty", 0)),
                        "orders": b.get("orders", 1),
                    }
                    for b in d5_obj.get("bids", [])
                ],
                "sell": [
                    {
                        "price": a["price"],
                        "quantity": a.get("quantity", a.get("qty", 0)),
                        "orders": a.get("orders", 1),
                    }
                    for a in d5_obj.get("asks", [])
                ],
            }
            return compute_order_book_metrics(
                sym_to_report,
                raw_depth,
                float(d5_obj.get("ltp") or 0.0),
                live_broker_connected=True,
                provenance="LIVE_WS_DEPTH_5",
            )
    except Exception as e_d5:
        logger.debug(f"[market.order_book] Ch-12 depth5 lookup suppressed: {e_d5}")

    try:
        from brokers.session import get_data_broker, get_execution_broker

        brk = None
        try:
            brk = get_data_broker()
        except Exception as e_db:
            logger.debug(f"[market.order_book] get_data_broker lookup suppressed: {e_db}")
        if not brk:
            try:
                brk = get_execution_broker()
            except Exception as e_eb:
                logger.debug(f"[market.order_book] get_execution_broker lookup suppressed: {e_eb}")
        if brk and hasattr(brk, "_depth_cache") and hasattr(brk, "_depth_cache_lock"):
            with brk._depth_cache_lock:
                cand_cached = (
                    brk._depth_cache.get(symbol)
                    or brk._depth_cache.get(query_sym)
                    or brk._depth_cache.get(clean_sym)
                    or brk._depth_cache.get(f"MCX:{clean_sym}")
                )
                if not cand_cached and not (
                    clean_sym.endswith(("FUT", "CE", "PE"))
                    and any(ch.isdigit() for ch in clean_sym)
                ):
                    try:
                        from market.fyers_tbt_manager import resolve_stock_future

                        stk_fut = resolve_stock_future(clean_sym)
                        if stk_fut:
                            cand_cached = brk._depth_cache.get(stk_fut)
                    except Exception as e_brk_stk:
                        logger.debug(
                            f"[market.order_book] brk resolve_stock_future suppressed: {e_brk_stk}"
                        )
                if cand_cached:
                    ts, depth_dict = cand_cached
                    if (
                        (time.monotonic() - ts) < 30.0
                        and depth_dict
                        and (depth_dict.get("bids") or depth_dict.get("buy"))
                    ):
                        raw_depth = {
                            "buy": depth_dict.get("bids") or depth_dict.get("buy", []),
                            "sell": depth_dict.get("asks") or depth_dict.get("sell", []),
                        }
                        return compute_order_book_metrics(
                            sym_to_report,
                            raw_depth,
                            depth_dict.get("ltp", 0.0),
                            live_broker_connected=True,
                            provenance=f"CACHED_{brk.name.upper()}_L2"
                            if hasattr(brk, "name")
                            else "CACHED_BROKER_L2",
                        )
    except Exception as e_cache:
        logger.debug(f"[market.order_book] Broker depth cache lookup error: {e_cache}")

    if allow_rest_fallback:
        rest_snap = _fetch_rest_order_book_snapshot(
            symbol, query_sym, clean_sym, sym_to_report, is_index_spot
        )
        if rest_snap is not None:
            return rest_snap

    try:
        from market.quotes import get_quote

        q_sym = symbol if is_mcx else (f"BSE:{clean_sym}" if is_bse else f"NSE:{clean_sym}")
        eff_auto_sub = allow_rest_fallback if auto_subscribe is None else bool(auto_subscribe)
        q_dict = get_quote(
            [q_sym],
            ws_only=(not allow_rest_fallback),
            auto_subscribe=eff_auto_sub,
        )
        q = q_dict.get(q_sym) or q_dict.get(clean_sym)
        if q:
            ltp = float(getattr(q, "last_price", 0.0) or 0.0)
            depth = getattr(q, "depth", None) or {}
            if depth:
                return compute_order_book_metrics(
                    clean_sym, depth, ltp, live_broker_connected=False, provenance="FEED_L1_DEPTH"
                )
            if ltp > 0:
                is_stream = getattr(q, "source", "") == "STREAM"
                bid_p = float(getattr(q, "bid", 0.0) or 0.0)
                ask_p = float(getattr(q, "ask", 0.0) or 0.0)
                return OrderBookSnapshot(
                    symbol=clean_sym,
                    ltp=ltp,
                    spread=max(0.0, ask_p - bid_p) if bid_p > 0 and ask_p >= bid_p else 0.0,
                    spread_pct=max(0.0, ask_p - bid_p) / ltp * 100
                    if bid_p > 0 and ask_p >= bid_p
                    else 0.0,
                    total_bid_qty=0,
                    total_ask_qty=0,
                    obi_5=0.0,
                    obi_weighted=0.0,
                    bias="BALANCED",
                    liquidity_status="THIN_BOOK",
                    live_broker_connected=is_stream,
                    provenance="LIVE_STREAM_L1" if is_stream else "CACHED_L1",
                    greeks=resolve_option_greeks(clean_sym, ltp),
                )
    except Exception as e:
        logger.debug("Quote depth fallback error for %s: %s", clean_sym, e)

    return OrderBookSnapshot(
        symbol=clean_sym,
        ltp=0.0,
        spread=0.0,
        spread_pct=0.0,
        total_bid_qty=0,
        total_ask_qty=0,
        obi_5=0.0,
        obi_weighted=0.0,
        bias="BALANCED",
        liquidity_status="THIN_BOOK",
        live_broker_connected=False,
        provenance="DISCONNECTED",
        greeks=resolve_option_greeks(clean_sym, 0.0),
    )


fetch_order_book_metrics = analyze_symbol_order_book
