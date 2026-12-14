"""
web/services/options_desk_radar.py
──────────────────────────────────
Gamma Blast & Squeeze Radar outlier detector extracted from options_desk_service.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("chanakya.web.services.options_desk_radar")


def build_blast_radar_entries(
    *,
    clean_sym: str,
    spot: float,
    strikes: list[float],
    strike_map: dict[float, dict[str, Any]],
    active_expiry: str,
    dte_days: float | None,
    atm_strike: float,
    pcr_val: float,
    lot_sz: int,
    source_info: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[float, dict[str, Any]], dict[float, dict[str, Any]]]:
    # ── Institutional Gamma Blast & Squeeze Detection (Top Outliers Only) ───
    raw_candidates_ce = []
    raw_candidates_pe = []

    MIN_BASE_OI = 35000
    MIN_BASE_VOL = 40000

    for k in strikes:
        if spot > 0 and abs(k - spot) > (spot * 0.012):
            continue

        row_legs = strike_map[k]
        ce = row_legs.get("CE")
        pe = row_legs.get("PE")

        if ce:
            if spot > 0 and k < (spot * 0.992):
                pass
            else:
                ce_vol = getattr(ce, "volume", 0) or 0
                ce_oi = getattr(ce, "oi", 0) or 0
                ce_oi_chg = getattr(ce, "oi_change", 0) or 0
                ce_buy_q = getattr(ce, "total_buy_qty", 0) or 0
                ce_sell_q = getattr(ce, "total_sell_qty", 0) or 0
                ce_imb = (ce_buy_q / max(1, ce_sell_q)) if ce_sell_q > 0 else 1.0
                vol_oi = round(ce_vol / max(1, ce_oi), 2)
                oi_chg_pct = (
                    round((ce_oi_chg / max(1, ce_oi - ce_oi_chg)) * 100.0, 1)
                    if (ce_oi - ce_oi_chg) > 0
                    else 0.0
                )

                if ce_oi >= MIN_BASE_OI and ce_vol >= MIN_BASE_VOL:
                    is_panic = ce_oi_chg < 0 and (oi_chg_pct <= -12.0 or abs(ce_oi_chg) >= 30000)
                    is_imb = ce_imb >= 2.5 and ce_vol >= 50000

                    if (is_panic or is_imb) and vol_oi >= 2.5:
                        ce_bid = getattr(ce, "bid", None) or getattr(ce, "last_price", 0.0)
                        ce_ask = getattr(ce, "ask", None) or getattr(ce, "last_price", 0.0)
                        score = int(
                            min(
                                98,
                                60
                                + min(20, vol_oi * 3)
                                + (min(18, abs(oi_chg_pct)) if is_panic else min(15, ce_imb * 3)),
                            )
                        )
                        subtype = "SHORT_SQUEEZE" if is_panic else "BUY_AGGRESSION"
                        reason = (
                            f"Call writers shedding {abs(ce_oi_chg):,} OI ({oi_chg_pct:.1f}%) with {vol_oi:.1f}x Vol/OI turnover"
                            if is_panic
                            else f"Heavy Call Buy Aggression ({ce_imb:.1f}x Bids) with {vol_oi:.1f}x Vol/OI turnover"
                        )

                        real_quote_prem = float(
                            ce_ask or ce_bid or getattr(ce, "last_price", 0.0) or 0.0
                        )
                        if real_quote_prem <= 0.0:
                            continue

                        prem = round(real_quote_prem, 2)
                        entry_low = round(max(0.5, prem * 0.95), 2)
                        entry_high = round(prem * 1.03, 2)
                        entry_range = f"₹{entry_low:,.2f} – ₹{entry_high:,.2f}"
                        sl_prem = round(max(0.5, prem * 0.75), 2)
                        sl_pct = round(((prem - sl_prem) / max(0.1, prem)) * 100.0, 1)
                        risk_pts = max(1.0, round(prem - sl_prem, 2))
                        t1_prem = round(prem + (risk_pts * 1.8), 2)
                        t1_pct = round(((t1_prem - prem) / max(0.1, prem)) * 100.0, 1)
                        t2_prem = round(prem + (risk_pts * 3.2), 2)
                        t2_pct = round(((t2_prem - prem) / max(0.1, prem)) * 100.0, 1)
                        rr_val = "1:3.2"
                        spot_sup = round(spot - (spot * 0.0035), 1) if spot > 0 else 0.0
                        is_mkt_open = bool(source_info.get("is_market_open", False))
                        action_title = f"BUY {clean_sym} {int(k)} CE"
                        action_label = (
                            ("CALL SQUEEZE SURGE" if is_panic else "CALL BUY AGGRESSION")
                            if is_mkt_open
                            else ("CALL SQUEEZE (PREV EOD)" if is_panic else "CALL BUY (PREV EOD)")
                        )

                        raw_candidates_ce.append(
                            {
                                "strike": k,
                                "type": "CE",
                                "option_type": "CE",
                                "contract": f"{clean_sym} {int(k)} CE",
                                "title": f"₹{int(k):,} CE • {action_label}",
                                "score": score,
                                "subtype": subtype,
                                "blast_reason": reason if is_mkt_open else f"[PREV EOD] {reason}",
                                "reason": reason if is_mkt_open else f"[PREV EOD] {reason}",
                                "imbalance_ratio": round(ce_imb, 1),
                                "side": "BUY",
                                "action": "BUY",
                                "bid": round(ce_bid, 2) if ce_bid else 0.0,
                                "ask": round(ce_ask, 2) if ce_ask else 0.0,
                                "volume": ce_vol,
                                "oi": ce_oi,
                                "oi_change": ce_oi_chg,
                                "oi_change_pct": oi_chg_pct,
                                "vol_oi_ratio": vol_oi,
                                "impact_thesis": f"Call writers in retreat ({abs(ce_oi_chg):,} contracts liquidated). High probability of sharp gamma acceleration above {int(k):,}.",
                                "action_title": action_title,
                                "action_type": "BUY_CALL",
                                "action_recommendation": "BUY (CALL MOMENTUM)"
                                if is_mkt_open
                                else "WATCH (PREV EOD MOMENTUM)",
                                "premium": prem,
                                "entry_price": prem,
                                "entry_range": entry_range,
                                "entry_low": entry_low,
                                "entry_high": entry_high,
                                "stop_loss": sl_prem,
                                "stop_loss_pct": f"-{sl_pct}%",
                                "target_1": t1_prem,
                                "target_1_pct": f"+{t1_pct}%",
                                "target_2": t2_prem,
                                "target_2_pct": f"+{t2_pct}%",
                                "risk_reward": rr_val,
                                "risk_points": risk_pts,
                                "spot_support": spot_sup,
                                "when_to_buy": f"Enter on Ask/Retest ({entry_range}) while Spot holds > ₹{spot_sup:,.1f}",
                                "when_to_hold": f"Hold while contract respects ₹{round(prem * 0.88, 1):,} and Spot advances",
                                "when_to_wait": f"DO NOT CHASE if premium > ₹{round(prem * 1.15, 1):,}. Wait for pullback to ₹{entry_low:,.2f}",
                                "profit_rule": f"Book 50% profit at Target 1 (₹{t1_prem:,.2f}), trail Stop Loss to Cost for Target 2 (₹{t2_prem:,.2f})",
                                "is_realtime": source_info.get("is_realtime", True) and is_mkt_open,
                                "environment": "LIVE"
                                if (source_info.get("is_realtime", True) and is_mkt_open)
                                else "OFF_MARKET",
                            }
                        )

        if pe:
            if spot > 0 and k > (spot * 1.008):
                pass
            else:
                pe_vol = getattr(pe, "volume", 0) or 0
                pe_oi = getattr(pe, "oi", 0) or 0
                pe_oi_chg = getattr(pe, "oi_change", 0) or 0
                pe_buy_q = getattr(pe, "total_buy_qty", 0) or 0
                pe_sell_q = getattr(pe, "total_sell_qty", 0) or 0
                pe_imb = (pe_buy_q / max(1, pe_sell_q)) if pe_sell_q > 0 else 1.0
                vol_oi = round(pe_vol / max(1, pe_oi), 2)
                oi_chg_pct = (
                    round((pe_oi_chg / max(1, pe_oi - pe_oi_chg)) * 100.0, 1)
                    if (pe_oi - pe_oi_chg) > 0
                    else 0.0
                )

                if pe_oi >= MIN_BASE_OI and pe_vol >= MIN_BASE_VOL:
                    is_panic = pe_oi_chg < 0 and (oi_chg_pct <= -12.0 or abs(pe_oi_chg) >= 30000)
                    is_imb = pe_imb >= 2.5 and pe_vol >= 50000

                    if (is_panic or is_imb) and vol_oi >= 2.5:
                        pe_bid = getattr(pe, "bid", None) or getattr(pe, "last_price", 0.0)
                        pe_ask = getattr(pe, "ask", None) or getattr(pe, "last_price", 0.0)
                        score = int(
                            min(
                                98,
                                60
                                + min(20, vol_oi * 3)
                                + (min(18, abs(oi_chg_pct)) if is_panic else min(15, pe_imb * 3)),
                            )
                        )
                        subtype = "PANIC_UNWIND" if is_panic else "PUT_DEMAND"
                        reason = (
                            f"Put writers shedding {abs(pe_oi_chg):,} OI ({oi_chg_pct:.1f}%) with {vol_oi:.1f}x Vol/OI turnover"
                            if is_panic
                            else f"Heavy Put Buying Pressure ({pe_imb:.1f}x Bids) with {vol_oi:.1f}x Vol/OI turnover"
                        )

                        real_quote_prem = float(
                            pe_ask or pe_bid or getattr(pe, "last_price", 0.0) or 0.0
                        )
                        if real_quote_prem <= 0.0:
                            continue

                        prem = round(real_quote_prem, 2)
                        entry_low = round(max(0.5, prem * 0.95), 2)
                        entry_high = round(prem * 1.03, 2)
                        entry_range = f"₹{entry_low:,.2f} – ₹{entry_high:,.2f}"
                        sl_prem = round(max(0.5, prem * 0.75), 2)
                        sl_pct = round(((prem - sl_prem) / max(0.1, prem)) * 100.0, 1)
                        risk_pts = max(1.0, round(prem - sl_prem, 2))
                        t1_prem = round(prem + (risk_pts * 1.8), 2)
                        t1_pct = round(((t1_prem - prem) / max(0.1, prem)) * 100.0, 1)
                        t2_prem = round(prem + (risk_pts * 3.2), 2)
                        t2_pct = round(((t2_prem - prem) / max(0.1, prem)) * 100.0, 1)
                        rr_val = "1:3.2"
                        spot_res = round(spot + (spot * 0.0035), 1) if spot > 0 else 0.0
                        is_mkt_open = bool(source_info.get("is_market_open", False))
                        action_title = f"BUY {clean_sym} {int(k)} PE"
                        action_label = (
                            ("PUT PANIC BREAKDOWN" if is_panic else "PUT BUY PRESSURE")
                            if is_mkt_open
                            else ("PUT PANIC (PREV EOD)" if is_panic else "PUT DEMAND (PREV EOD)")
                        )

                        raw_candidates_pe.append(
                            {
                                "strike": k,
                                "type": "PE",
                                "option_type": "PE",
                                "contract": f"{clean_sym} {int(k)} PE",
                                "title": f"₹{int(k):,} PE • {action_label}",
                                "score": score,
                                "subtype": subtype,
                                "blast_reason": reason if is_mkt_open else f"[PREV EOD] {reason}",
                                "reason": reason if is_mkt_open else f"[PREV EOD] {reason}",
                                "imbalance_ratio": round(pe_imb, 1),
                                "side": "BUY",
                                "action": "BUY",
                                "bid": round(pe_bid, 2) if pe_bid else 0.0,
                                "ask": round(pe_ask, 2) if pe_ask else 0.0,
                                "volume": pe_vol,
                                "oi": pe_oi,
                                "oi_change": pe_oi_chg,
                                "oi_change_pct": oi_chg_pct,
                                "vol_oi_ratio": vol_oi,
                                "impact_thesis": f"Put support collapsing ({abs(pe_oi_chg):,} contracts liquidated). Downside breakdown risk if spot slips below {int(k):,}.",
                                "action_title": action_title,
                                "action_type": "BUY_PUT",
                                "action_recommendation": "BUY (PUT BREAKDOWN)"
                                if is_mkt_open
                                else "WATCH (PREV EOD MOMENTUM)",
                                "premium": prem,
                                "entry_price": prem,
                                "entry_range": entry_range,
                                "entry_low": entry_low,
                                "entry_high": entry_high,
                                "stop_loss": sl_prem,
                                "stop_loss_pct": f"-{sl_pct}%",
                                "target_1": t1_prem,
                                "target_1_pct": f"+{t1_pct}%",
                                "target_2": t2_prem,
                                "target_2_pct": f"+{t2_pct}%",
                                "risk_reward": rr_val,
                                "risk_points": risk_pts,
                                "spot_resistance": spot_res,
                                "when_to_buy": f"Enter on Ask/Retest ({entry_range}) while Spot breaks below ₹{spot_res:,.1f}",
                                "when_to_hold": f"Hold while contract respects ₹{round(prem * 0.88, 1):,} and Spot drifts lower",
                                "when_to_wait": f"DO NOT CHASE if premium > ₹{round(prem * 1.15, 1):,}. Wait for pullback to ₹{entry_low:,.2f}",
                                "profit_rule": f"Book 50% profit at Target 1 (₹{t1_prem:,.2f}), trail Stop Loss to Cost for Target 2 (₹{t2_prem:,.2f})",
                                "is_realtime": source_info.get("is_realtime", True) and is_mkt_open,
                                "environment": "LIVE"
                                if (source_info.get("is_realtime", True) and is_mkt_open)
                                else "OFF_MARKET",
                            }
                        )

    raw_candidates_ce.sort(key=lambda x: (x["score"], -abs(x["strike"] - spot)), reverse=True)
    raw_candidates_pe.sort(key=lambda x: (x["score"], -abs(x["strike"] - spot)), reverse=True)

    top_ce_map: dict[float, dict[str, Any]] = {}
    for c in raw_candidates_ce:
        if c["score"] >= 82 and len(top_ce_map) == 0:
            top_ce_map[c["strike"]] = c

    top_pe_map: dict[float, dict[str, Any]] = {}
    for p in raw_candidates_pe:
        if p["score"] >= 82 and len(top_pe_map) == 0:
            top_pe_map[p["strike"]] = p

    blast_radar = list(top_ce_map.values()) + list(top_pe_map.values())
    blast_radar.sort(key=lambda x: x["score"], reverse=True)
    return blast_radar, top_ce_map, top_pe_map
