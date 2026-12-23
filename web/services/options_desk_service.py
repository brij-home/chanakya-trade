"""
web/services/options_desk_service.py
────────────────────────────────────
Synchronous analytics computation for ``/skills/gex_snapshot`` offloaded via ``asyncio.to_thread``.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any, Optional

from config.constants import IST

logger = logging.getLogger("chanakya.web.services.options_desk")


def compute_gex_snapshot_core(
    *,
    clean_sym: str,
    spot: float,
    quote: Any,
    contracts: list[Any],
    expiries: list[str],
    source_info: dict[str, Any],
    req_exp: Optional[str],
) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    """Build full GEX/IV/Blast/Delta-Hedge snapshot payload + bg conviction inputs."""
    prev_close_val: Optional[float] = None
    if quote is not None:
        _q_pc = getattr(quote, "prev_close", None)
        if _q_pc is not None:
            try:
                _pc_f = float(_q_pc)
                if _pc_f > 0:
                    prev_close_val = _pc_f
            except (TypeError, ValueError):
                prev_close_val = None
    if prev_close_val is None and spot > 0:
        try:
            from engine.daily_levels import get_daily_levels

            _dl_pc = get_daily_levels(clean_sym)
            if _dl_pc and getattr(_dl_pc, "prev_close", None) and float(_dl_pc.prev_close) > 0:
                prev_close_val = float(_dl_pc.prev_close)
        except Exception:
            prev_close_val = None

    raw_q_chg = getattr(quote, "change", None) if quote is not None else None
    raw_q_pct = getattr(quote, "change_pct", None) if quote is not None else None
    chg_val = float(raw_q_chg) if raw_q_chg is not None else 0.0
    chg_pct = float(raw_q_pct) if raw_q_pct is not None else 0.0
    if chg_val == 0.0 and prev_close_val and prev_close_val > 0 and spot > 0:
        chg_val = spot - prev_close_val
        chg_pct = (chg_val / prev_close_val) * 100.0
    chg_sign = "+" if chg_val >= 0 else ""
    now_time = source_info.get("as_of_display") or datetime.now(IST).strftime("%I:%M:%S %p IST")
    active_expiry = req_exp or (expiries[0] if expiries else "")

    from market.instruments import get_fno_lot_size

    parsed_exp_date = None
    for _exp_fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%Y%m%d"):
        try:
            parsed_exp_date = datetime.strptime(str(active_expiry or "").strip(), _exp_fmt).date()
            break
        except Exception:
            continue

    lot_sz = (
        1
        if clean_sym in ("BTC", "ETH", "SOL")
        else get_fno_lot_size(clean_sym, expiry_date=parsed_exp_date)
    )

    # Venue-specific check if no contracts exist
    if not contracts:
        is_crypto = clean_sym in ("BTC", "ETH", "SOL")
        is_bse = clean_sym in ("SENSEX", "BANKEX")
        return (
            {
                "underlying": clean_sym,
                "exchange": "DERIBIT" if is_crypto else ("BSE" if is_bse else "NSE"),
                "expiry": active_expiry,
                "expiries": expiries,
                "spot_price": round(spot, 2),
                "spot_change": f"{chg_sign}{round(chg_val, 2)}",
                "spot_change_pct": f"{chg_sign}{round(chg_pct, 2)}%",
                "time": now_time,
                "as_of": source_info.get("as_of"),
                "as_of_display": now_time,
                "data_state": "BROKER_REQUIRED"
                if is_bse
                else source_info.get("data_state", "UNAVAILABLE"),
                "data_source": "bse_live" if is_bse else source_info.get("provider", "none"),
                "source_label": (
                    "Broker Required for BFO"
                    if is_bse
                    else source_info.get("source_label", "Data Unavailable")
                ),
                "is_realtime": source_info.get("is_realtime", False),
                "message": (
                    f"Option chain for BSE {clean_sym} requires a connected broker (Zerodha, Dhan, Shoonya, Fyers) with BSE Derivatives (BFO) permissions. Spot price and candlestick chart are streaming live."
                    if is_bse
                    else f"Live option chain for {clean_sym} is currently unavailable outside market hours or contract refresh window. Spot price and candlestick chart are live."
                ),
                "lot_size": lot_sz,
                "dte_days": None,
                "pcr": None,
                "pcr_sentiment": "UNAVAILABLE",
                "max_pain": None,
                "total_call_oi": "0",
                "total_put_oi": "0",
                "net_oi_change": "0",
                "zero_gamma": None,
                "call_wall": None,
                "put_support": None,
                "gex_profile": [],
                "delta_hedge": None,
                "iv_skew": [],
                "options_chain": [],
                "blast_radar": [],
            },
            None,
        )

    # 2. Group contracts by strike & tally real OI
    strike_map: dict[float, dict[str, Any]] = {}
    tot_call_oi = 0
    tot_put_oi = 0
    tot_call_oichg = 0
    tot_put_oichg = 0

    for c in contracts:
        stk = float(c.strike)
        if stk not in strike_map:
            strike_map[stk] = {}
        strike_map[stk][c.option_type] = c
        if c.option_type == "CE":
            tot_call_oi += c.oi
            tot_call_oichg += c.oi_change
        elif c.option_type == "PE":
            tot_put_oi += c.oi
            tot_put_oichg += c.oi_change

    pcr_val = round(tot_put_oi / max(1, tot_call_oi), 3)
    pcr_sentiment = (
        "BULLISH (Put Writing Support)"
        if pcr_val >= 1.10
        else "BEARISH (Call Writing Resistance)"
        if pcr_val <= 0.85
        else "NEUTRAL / BALANCED"
    )
    if pcr_val > 1.40:
        pcr_sentiment = "EXTREME BULLISH / SHORT SQUEEZE ALERT"
    elif pcr_val < 0.60:
        pcr_sentiment = "EXTREME BEARISH / GAMMA BLAST ALERT"

    strikes = sorted(strike_map.keys())
    atm_strike = (
        min(strikes, key=lambda k: abs(k - spot))
        if strikes and spot > 0
        else (strikes[len(strikes) // 2] if strikes else 0.0)
    )

    # Calculate DTE from real expiry (never invent a synthetic 4-day DTE)
    dte_days: Optional[float] = None
    for _exp_fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%Y%m%d"):
        try:
            exp_dt = datetime.strptime(str(active_expiry or "").strip(), _exp_fmt)
            diff = (exp_dt.date() - datetime.now(IST).date()).days
            dte_days = max(1.0, float(diff))
            break
        except Exception:
            continue
    from config.constants import RISK_FREE_RATE

    T = (dte_days / 365.0) if (dte_days is not None and dte_days > 0) else 0.0
    sqrtT = math.sqrt(T) if T > 0 else 0.0
    r = RISK_FREE_RATE

    gex_profile = []
    chain_rows = []
    iv_skew = []

    for k in strikes:
        row_legs = strike_map[k]
        ce = row_legs.get("CE")
        pe = row_legs.get("PE")

        ce_iv_raw = float(ce.iv) if (ce and ce.iv and float(ce.iv) > 0) else 0.0
        pe_iv_raw = float(pe.iv) if (pe and pe.iv and float(pe.iv) > 0) else 0.0
        if ce_iv_raw > 0 and pe_iv_raw > 0:
            avg_iv = ((ce_iv_raw + pe_iv_raw) / 2.0) / 100.0
        elif ce_iv_raw > 0 or pe_iv_raw > 0:
            avg_iv = max(ce_iv_raw, pe_iv_raw) / 100.0
        else:
            avg_iv = 0.0

        gamma = 0.0
        if avg_iv > 0 and spot > 0 and k > 0 and sqrtT > 0:
            d1 = (math.log(spot / k) + (r + 0.5 * avg_iv * avg_iv) * T) / (avg_iv * sqrtT)
            pdf_d1 = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
            gamma = pdf_d1 / (spot * avg_iv * sqrtT)

        c_oi = ce.oi if ce else 0
        p_oi = pe.oi if pe else 0

        # GEX in Crores (Rs. 10M) per 1% spot move; OI is already share-denominated
        call_gex = 0.01 * gamma * (spot**2) * c_oi / 1e7
        put_gex = -0.01 * gamma * (spot**2) * p_oi / 1e7
        net_gex = call_gex + put_gex

        gex_profile.append(
            {
                "strike": k,
                "call_gex": round(call_gex, 2),
                "put_gex": round(put_gex, 2),
                "net_gex": round(net_gex, 2),
            }
        )

        if avg_iv > 0:
            iv_skew.append(
                {
                    "strike": k,
                    "iv": round(avg_iv * 100, 1),
                    "is_atm": (k == atm_strike),
                }
            )

    from web.services.options_desk_radar import build_blast_radar_entries

    blast_radar, top_ce_map, top_pe_map = build_blast_radar_entries(
        clean_sym=clean_sym,
        spot=spot,
        strikes=strikes,
        strike_map=strike_map,
        active_expiry=active_expiry,
        dte_days=dte_days,
        atm_strike=atm_strike,
        pcr_val=pcr_val,
        lot_sz=lot_sz,
        source_info=source_info,
    )

    for k in strikes:
        row_legs = strike_map[k]
        ce = row_legs.get("CE")
        pe = row_legs.get("PE")

        ce_vol = getattr(ce, "volume", 0) or 0
        ce_oi = getattr(ce, "oi", 0) or 0
        ce_lp = getattr(ce, "last_price", 0.0) or 0.0
        ce_bid = getattr(ce, "bid", None) or ce_lp
        ce_ask = getattr(ce, "ask", None) or ce_lp
        ce_buy_q = getattr(ce, "total_buy_qty", 0) or 0
        ce_sell_q = getattr(ce, "total_sell_qty", 0) or 0
        ce_imb = (ce_buy_q / max(1, ce_sell_q)) if ce_sell_q > 0 else 1.0
        ce_sym = getattr(ce, "symbol", "") or ""
        ce_delta = getattr(ce, "delta", None)
        ce_gamma = getattr(ce, "gamma", None)
        ce_theta = getattr(ce, "theta", None)
        ce_vega = getattr(ce, "vega", None)
        ce_ref_px = ce_lp if ce_lp > 0 else (ce_ask or ce_bid or 0.0)
        ce_turnover_cr = (
            round((ce_vol * ce_ref_px) / 1e7, 2) if (ce_vol > 0 and ce_ref_px > 0) else 0.0
        )
        ce_spread_pct = (
            round(((ce_ask - ce_bid) / ce_ask) * 100.0, 2)
            if (ce_bid and ce_ask and ce_ask > ce_bid > 0)
            else 0.0
        )

        pe_vol = getattr(pe, "volume", 0) or 0
        pe_oi = getattr(pe, "oi", 0) or 0
        pe_lp = getattr(pe, "last_price", 0.0) or 0.0
        pe_bid = getattr(pe, "bid", None) or pe_lp
        pe_ask = getattr(pe, "ask", None) or pe_lp
        pe_buy_q = getattr(pe, "total_buy_qty", 0) or 0
        pe_sell_q = getattr(pe, "total_sell_qty", 0) or 0
        pe_imb = (pe_buy_q / max(1, pe_sell_q)) if pe_sell_q > 0 else 1.0
        pe_sym = getattr(pe, "symbol", "") or ""
        pe_delta = getattr(pe, "delta", None)
        pe_gamma = getattr(pe, "gamma", None)
        pe_theta = getattr(pe, "theta", None)
        pe_vega = getattr(pe, "vega", None)
        pe_ref_px = pe_lp if pe_lp > 0 else (pe_ask or pe_bid or 0.0)
        pe_turnover_cr = (
            round((pe_vol * pe_ref_px) / 1e7, 2) if (pe_vol > 0 and pe_ref_px > 0) else 0.0
        )
        pe_spread_pct = (
            round(((pe_ask - pe_bid) / pe_ask) * 100.0, 2)
            if (pe_bid and pe_ask and pe_ask > pe_bid > 0)
            else 0.0
        )

        call_gex = 0.0
        put_gex = 0.0
        for gp in gex_profile:
            if gp["strike"] == k:
                call_gex = gp["call_gex"]
                put_gex = gp["put_gex"]
                break

        ce_blast = k in top_ce_map
        pe_blast = k in top_pe_map
        ce_meta = top_ce_map.get(k)
        pe_meta = top_pe_map.get(k)

        is_atm = k == atm_strike
        chain_rows.append(
            {
                "strike": k,
                "is_atm": is_atm,
                "calls_oi": f"{round(ce_oi / 100000, 2)}L"
                if ce_oi >= 100000
                else f"{round(ce_oi / 1000, 1)}k",
                "calls_oi_num": ce_oi,
                "calls_oi_chg": f"{'+' if (ce and ce.oi_change >= 0) else ''}{round((ce.oi_change if ce else 0) / 1000, 1)}k",
                "calls_gex": f"{'+' if call_gex >= 0 else ''}{round(call_gex, 1)}Cr",
                "calls_iv": f"{round(ce.iv, 1)}%" if (ce and ce.iv) else None,
                "calls_ltp": round(ce_lp, 2) if ce_lp else (round(ce_bid, 2) if ce_bid else 0.0),
                "calls_symbol": ce_sym,
                "calls_delta": round(ce_delta, 3) if ce_delta is not None else None,
                "calls_gamma": round(ce_gamma, 4) if ce_gamma is not None else None,
                "calls_theta": round(ce_theta, 2) if ce_theta is not None else None,
                "calls_vega": round(ce_vega, 2) if ce_vega is not None else None,
                "calls_turnover_cr": ce_turnover_cr,
                "calls_spread_pct": ce_spread_pct,
                "calls_bid": round(ce_bid, 2) if ce_bid else 0.0,
                "calls_ask": round(ce_ask, 2) if ce_ask else 0.0,
                "calls_bid_qty": getattr(ce, "bid_qty", 0),
                "calls_ask_qty": getattr(ce, "ask_qty", 0),
                "calls_buy_aggression": round(ce_imb, 2),
                "calls_blast": ce_blast,
                "calls_blast_data": ce_meta if ce_blast else None,
                "calls_blast_reason": ce_meta["blast_reason"] if ce_meta else "",
                "calls_blast_score": ce_meta["score"] if ce_meta else None,
                "calls_blast_metric": f"{ce_meta['vol_oi_ratio']:.1f}x Vol/OI" if ce_meta else "",
                "puts_ltp": round(pe_lp, 2) if pe_lp else (round(pe_bid, 2) if pe_bid else 0.0),
                "puts_symbol": pe_sym,
                "puts_delta": round(pe_delta, 3) if pe_delta is not None else None,
                "puts_gamma": round(pe_gamma, 4) if pe_gamma is not None else None,
                "puts_theta": round(pe_theta, 2) if pe_theta is not None else None,
                "puts_vega": round(pe_vega, 2) if pe_vega is not None else None,
                "puts_turnover_cr": pe_turnover_cr,
                "puts_spread_pct": pe_spread_pct,
                "puts_bid": round(pe_bid, 2) if pe_bid else 0.0,
                "puts_ask": round(pe_ask, 2) if pe_ask else 0.0,
                "puts_bid_qty": getattr(pe, "bid_qty", 0),
                "puts_ask_qty": getattr(pe, "ask_qty", 0),
                "puts_buy_aggression": round(pe_imb, 2),
                "puts_blast": pe_blast,
                "puts_blast_data": pe_meta if pe_blast else None,
                "puts_blast_reason": pe_meta["blast_reason"] if pe_meta else "",
                "puts_blast_score": pe_meta["score"] if pe_meta else None,
                "puts_blast_metric": f"{pe_meta['vol_oi_ratio']:.1f}x Vol/OI" if pe_meta else "",
                "puts_iv": f"{round(pe.iv, 1)}%" if (pe and pe.iv) else None,
                "puts_gex": f"{round(put_gex, 1)}Cr",
                "puts_oi_chg": f"{'+' if (pe and pe.oi_change >= 0) else ''}{round((pe.oi_change if pe else 0) / 1000, 1)}k",
                "puts_oi": f"{round(pe_oi / 100000, 2)}L"
                if pe_oi >= 100000
                else f"{round(pe_oi / 1000, 1)}k",
                "puts_oi_num": pe_oi,
            }
        )

    call_wall_strike = (
        max(strikes, key=lambda k: strike_map[k].get("CE").oi if strike_map[k].get("CE") else 0)
        if strikes
        else atm_strike
    )
    put_wall_strike = (
        max(strikes, key=lambda k: strike_map[k].get("PE").oi if strike_map[k].get("PE") else 0)
        if strikes
        else atm_strike
    )

    zero_gamma = atm_strike
    flip_candidates: list[float] = []
    for i in range(len(gex_profile) - 1):
        g0 = gex_profile[i]["net_gex"]
        g1 = gex_profile[i + 1]["net_gex"]
        if (g0 <= 0 and g1 > 0) or (g0 >= 0 and g1 < 0):
            s0 = gex_profile[i]["strike"]
            s1 = gex_profile[i + 1]["strike"]
            denom = abs(g0) + abs(g1)
            interp = s0 + (abs(g0) / denom) * (s1 - s0) if denom > 0 else s0
            flip_candidates.append(round(interp, 1))
    if flip_candidates:
        zero_gamma = (
            min(flip_candidates, key=lambda fk: abs(fk - spot)) if spot > 0 else flip_candidates[0]
        )

    pain_by_strike = {}
    for test_k in strikes:
        tot_loss = 0.0
        for s, legs in strike_map.items():
            ce = legs.get("CE")
            pe = legs.get("PE")
            if ce and test_k < s:
                tot_loss += (s - test_k) * ce.oi
            if pe and test_k > s:
                tot_loss += (test_k - s) * pe.oi
        pain_by_strike[test_k] = tot_loss
    max_pain = min(pain_by_strike, key=pain_by_strike.get) if pain_by_strike else atm_strike

    atm_ce = (strike_map.get(atm_strike) or {}).get("CE")
    atm_delta_raw = getattr(atm_ce, "delta", None) if atm_ce else None
    atm_gamma_raw = getattr(atm_ce, "gamma", None) if atm_ce else None
    unit_delta = round(float(atm_delta_raw), 4) if atm_delta_raw is not None else 0.5
    net_gamma_val = round(float(atm_gamma_raw), 6) if atm_gamma_raw is not None else None
    delta_provenance = "HYPOTHETICAL_1LOT_ATM_BENCHMARK"
    try:
        from engine.portfolio import get_position_greeks

        pg = get_position_greeks()
        by_u = getattr(pg, "by_underlying", None) or {}
        if clean_sym in by_u and isinstance(by_u[clean_sym], dict):
            unit_delta = float(by_u[clean_sym].get("net_delta", unit_delta))
            net_gamma_val = by_u[clean_sym].get("net_gamma", net_gamma_val)
            delta_provenance = "LIVE_PORTFOLIO_GREEKS"
    except Exception as e_suppressed:
        logger.debug(f"[options_desk_api] Non-fatal exception suppressed: {e_suppressed}")

    pos_delta = (
        round(unit_delta * lot_sz, 2)
        if delta_provenance != "LIVE_PORTFOLIO_GREEKS"
        else round(unit_delta, 2)
    )
    pts_1pct = round(spot * 0.01, 1)
    cash_sens = round(pos_delta * pts_1pct)
    margin_est = round(spot * lot_sz * 0.11)

    delta_hedge = {
        "provenance": delta_provenance,
        "spot": round(spot, 2),
        "net_delta": unit_delta,
        "net_delta_qty": pos_delta,
        "net_gamma": net_gamma_val,
        "lot_size": lot_sz,
        "hedge_lots": 1,
        "hedge_action": "SELL",
        "hedge_instrument": f"{clean_sym} FUT",
        "actionable_state": "HEDGE REQUIRED: NEUTRAL",
        "recommendation": f"SELL 1 Lot ({lot_sz} Qty) {clean_sym} FUT at Rs. {round(spot, 2):,}",
        "rebalance_trigger": f"When Spot drifts > +/-0.75% (+/-{round(spot * 0.0075)} pts) or Net Delta > +/-0.15",
        "cash_sensitivity": cash_sens,
        "margin_estimate": margin_est,
        "why": f"Portfolio/benchmark directional exposure (+{pos_delta} qty). A 1% drop in {clean_sym} (~Rs. {pts_1pct} pts) impacts ~Rs. {abs(cash_sens):,}.",
        "when": f"Rebalance when {clean_sym} breaks structure or during active momentum shifts.",
        "how": f"Place LIMIT SELL order for 1 Lot ({lot_sz} Qty) of {clean_sym} Futures near Rs. {round(spot, 2):,} (Est. Margin: Rs. {margin_est:,}).",
    }

    _total_net_gex = sum(g.get("net_gex", 0) for g in gex_profile)
    _max_abs_gex = max((abs(g.get("net_gex", 0)) for g in gex_profile), default=1) or 1
    _spot_below_flip = bool(spot > 0 and zero_gamma and spot < zero_gamma)
    if _spot_below_flip or _total_net_gex < 0:
        _gex_pct = abs(_total_net_gex) / _max_abs_gex * 100
        _gex_posture = (
            "EXTREME_NEGATIVE"
            if (_gex_pct > 80 or (_spot_below_flip and _total_net_gex < 0))
            else "NEGATIVE"
        )
    else:
        _gex_pct = _total_net_gex / _max_abs_gex * 100
        _gex_posture = "EXTREME_POSITIVE" if _gex_pct > 80 else "POSITIVE"
    conv_ctx = {
        "sym": clean_sym,
        "sp": spot,
        "pcr": pcr_val,
        "gex_post": _gex_posture,
        "tb": blast_radar[0] if blast_radar else None,
        "skew": iv_skew if iv_skew else [],
        "mp": max_pain,
        "dstate": source_info.get("data_state"),
    }
    conviction_data = None
    _total_call_gex_cr = round(sum(g.get("call_gex", 0.0) for g in gex_profile), 1)
    _total_put_gex_cr = round(sum(g.get("put_gex", 0.0) for g in gex_profile), 1)
    _total_net_gex_cr = round(_total_call_gex_cr + _total_put_gex_cr, 1)
    if gex_profile:
        _gex_center = (
            min(
                range(len(gex_profile)),
                key=lambda i: abs(float(gex_profile[i].get("strike", 0.0)) - spot),
            )
            if spot > 0
            else len(gex_profile) // 2
        )
        _gex_win = gex_profile[max(0, _gex_center - 4) : min(len(gex_profile), _gex_center + 5)]
        _gex_window_net_cr = round(sum(float(g.get("net_gex", 0.0)) for g in _gex_win), 1)
    else:
        _gex_window_net_cr = 0.0
    _flip_dist_pct = (
        round(abs(spot - float(zero_gamma)) / spot * 100.0, 3)
        if (spot > 0 and zero_gamma and float(zero_gamma) > 0)
        else None
    )
    _is_transition_zone = bool(_flip_dist_pct is not None and _flip_dist_pct <= 0.15)
    _atm_row_legs = strike_map.get(atm_strike) or {}
    _atm_ce_leg = _atm_row_legs.get("CE")
    _atm_pe_leg = _atm_row_legs.get("PE")
    _atm_ce_px = (
        float(getattr(_atm_ce_leg, "last_price", 0.0) or getattr(_atm_ce_leg, "ask", 0.0) or 0.0)
        if _atm_ce_leg
        else 0.0
    )
    _atm_pe_px = (
        float(getattr(_atm_pe_leg, "last_price", 0.0) or getattr(_atm_pe_leg, "ask", 0.0) or 0.0)
        if _atm_pe_leg
        else 0.0
    )
    _atm_straddle = (
        round(_atm_ce_px + _atm_pe_px, 2) if (_atm_ce_px > 0 and _atm_pe_px > 0) else None
    )
    _atm_straddle_pct = (
        round((_atm_straddle / spot) * 100.0, 2) if (_atm_straddle and spot > 0) else None
    )

    # Exact statutory roundtrip cost estimate for 1-lot 2-leg ATM option spread (Apr 2026 STT)
    _spread_rt_charges_rs: Optional[float] = None
    try:
        if _atm_ce_px > 0 and _atm_pe_px > 0 and lot_sz > 0:
            from engine.charges import calculate_roundtrip_charges

            _exch_chg = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
            _, _, _tot_c1 = calculate_roundtrip_charges(
                entry_price=_atm_ce_px,
                exit_price=_atm_ce_px,
                quantity=lot_sz,
                segment="OPTIONS",
                entry_side="BUY",
                exchange=_exch_chg,
            )
            _, _, _tot_c2 = calculate_roundtrip_charges(
                entry_price=round(_atm_ce_px * 0.5, 2),
                exit_price=round(_atm_ce_px * 0.5, 2),
                quantity=lot_sz,
                segment="OPTIONS",
                entry_side="SELL",
                exchange=_exch_chg,
            )
            _spread_rt_charges_rs = round(float(_tot_c1 + _tot_c2), 2)
    except Exception as _e_chg:
        logger.debug(f"[options_desk_service] Spread charge estimate skipped: {_e_chg}")

    return (
        {
            "underlying": clean_sym,
            "exchange": "DERIBIT"
            if clean_sym in ("BTC", "ETH", "SOL")
            else ("BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"),
            "expiry": active_expiry,
            "expiries": expiries[:8] if expiries else [],
            "lot_size": lot_sz,
            "dte_days": dte_days,
            "spot_price": round(spot, 2),
            "prev_close": round(prev_close_val, 2) if prev_close_val is not None else None,
            "spot_change": f"{chg_sign}{round(chg_val, 2)}",
            "spot_change_pct": f"{chg_sign}{round(chg_pct, 2)}%",
            "spot_is_positive": bool(chg_val >= 0),
            "time": now_time,
            "as_of": source_info.get("as_of"),
            "as_of_display": now_time,
            "data_state": source_info.get("data_state", "UNVERIFIED"),
            "data_source": source_info.get("provider", "unknown"),
            "source": source_info.get("source", ""),
            "is_broker": bool(
                source_info.get("source") == "BROKER_REST"
                or source_info.get("provider")
                in ("fyers", "zerodha", "angelone", "shoonya", "mstock")
            ),
            "source_label": source_info.get("source_label", "Unverified Feed"),
            "is_realtime": source_info.get("is_realtime", False),
            "is_market_open": source_info.get("is_market_open", False),
            "market_status": "OPEN"
            if source_info.get("is_market_open", False)
            else "CLOSED (Pre-Market / Off-Hours)",
            "pcr": pcr_val,
            "pcr_sentiment": pcr_sentiment,
            "max_pain": max_pain,
            "total_call_oi": f"{round(tot_call_oi / 100000, 2)}L"
            if tot_call_oi >= 100000
            else f"{tot_call_oi:,}",
            "total_put_oi": f"{round(tot_put_oi / 100000, 2)}L"
            if tot_put_oi >= 100000
            else f"{tot_put_oi:,}",
            "net_oi_change": f"{'+' if tot_put_oichg >= tot_call_oichg else ''}{round((tot_put_oichg - tot_call_oichg) / 100000, 2)}L",
            "zero_gamma": zero_gamma,
            "call_wall": call_wall_strike,
            "put_support": put_wall_strike,
            "total_call_gex_cr": _total_call_gex_cr,
            "total_put_gex_cr": _total_put_gex_cr,
            "total_net_gex_cr": _total_net_gex_cr,
            "gex_window_net_cr": _gex_window_net_cr,
            "gamma_flip_dist_pct": _flip_dist_pct,
            "is_transition_zone": _is_transition_zone,
            "estimated_2leg_charges_rs": _spread_rt_charges_rs,
            "atm_straddle": _atm_straddle,
            "atm_straddle_pct": _atm_straddle_pct,
            "gex_profile": gex_profile,
            "delta_hedge": delta_hedge,
            "iv_skew": iv_skew,
            "options_chain": chain_rows,
            "blast_radar": blast_radar,
            "conviction_score": conviction_data,
        },
        conv_ctx,
    )
