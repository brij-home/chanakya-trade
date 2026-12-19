"""
market/tbt_intel.py
───────────────────
Level-3 DOM decision intelligence (Fortress Walls, Spoof Traps, OBI-50) and
real-time 50-DOM × GEX/DEX wall-conviction fusion helpers.
Extracted cleanly from ``market/fyers_tbt_manager.py`` (re-exported there for compatibility).
"""

from __future__ import annotations

import logging
from typing import Any, Optional

logger = logging.getLogger("market.fyers_tbt")


def build_sentinel_decision_intel(depth_data: dict[str, Any]) -> dict[str, Any]:
    """
    Translates raw Level-3 market depth signals (Fortress Walls, Spoof Traps, OBI-50)
    into plain, decisive institutional trading intelligence.
    Explains the exact microstructure event and gives concrete trading rules (Bull / Bear / Neutral).
    """
    if not isinstance(depth_data, dict):
        depth_data = {}

    fortress_bid = bool(depth_data.get("fortress_bid_wall_confirmed", False))
    fortress_ask = bool(depth_data.get("fortress_ask_wall_confirmed", False))
    spoof_warning = depth_data.get("spoof_trap_warning")
    bid_spoof = bool(depth_data.get("fleeing_bid_wall_detected", False)) or (
        bool(spoof_warning and "BID_SPOOF" in str(spoof_warning))
    )
    ask_spoof = bool(depth_data.get("fleeing_ask_wall_detected", False)) or (
        bool(spoof_warning and "ASK_SPOOF" in str(spoof_warning))
    )

    strongest_bid = (
        depth_data.get("strongest_bid_wall") or depth_data.get("active_fortress_bid") or {}
    )
    strongest_ask = (
        depth_data.get("strongest_ask_wall") or depth_data.get("active_fortress_ask") or {}
    )
    flee_evt = depth_data.get("recent_fleeing_event") or {}

    obi = float(depth_data.get("obi_50", 0.0) or 0.0)
    density = float(depth_data.get("density_score", 0.0) or 0.0)
    depth_status = str(depth_data.get("status") or "").upper()

    if depth_status in ("PENDING_TBT", "WS_L1", "UNAVAILABLE"):
        return {
            "bias": "PENDING",
            "badge": "⏳ AWAITING L3 TBT",
            "tag": "PENDING TBT",
            "color": "slate",
            "headline": "Awaiting First 50-Depth TBT Packet",
            "meaning": "Slot subscription is active or warm in L1 quotes, but no L3 50-level market depth packet has arrived yet.",
            "decision": "WAIT FOR FIRST TBT SNAPSHOT: Price (LTP) may stream from L1 while L3 depth and OBI-50 initialize.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    if depth_data.get("is_stale"):
        age_s = float(depth_data.get("last_packet_age_seconds") or 0.0)
        return {
            "bias": "STALE",
            "badge": "⏸️ STALE TBT FEED",
            "tag": "STALE TBT",
            "color": "slate",
            "headline": f"TBT Feed Stale ({age_s:.0f}s)" if age_s > 0 else "TBT Feed Stale",
            "meaning": "No fresh L3 50-depth tick packets received within the freshness window; cached resting order-book features are frozen and muted.",
            "decision": "HOLD / AWAIT RE-SYNC: Do not act on stale depth metrics until the TBT worker stream resumes fresh packets.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    if depth_status == "DATA_SOCKET_5L":
        return {
            "bias": "L2_PROXY",
            "badge": "📡 L2 5-DEPTH PROXY",
            "tag": "5L FALLBACK",
            "color": "amber",
            "headline": "Using L2 5-Level WS Proxy (Awaiting 50-Depth TBT)",
            "meaning": "50-level TBT packets have not arrived for this slot yet. Displayed depth imbalance is computed from 5-level DataSocket quotes, not full institutional L3 depth.",
            "decision": "AWAIT L3 CONFIRMATION: Treat 5-level OBI as a short-range proxy only; spoof and fortress-wall checks require live 50-depth TBT packets.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 1. Bid Spoof Detected (Bull Trap / Rugpull Risk)
    if bid_spoof:
        f_p = flee_evt.get("price") or strongest_bid.get("price")
        f_q = flee_evt.get("qty") or strongest_bid.get("qty")
        price_txt = f" near ₹{float(f_p):,.2f}" if f_p else ""
        qty_txt = f" ({int(f_q):,} lots)" if f_q else ""
        return {
            "bias": "CAUTION_BEAR",
            "badge": "⚠️ BULL TRAP / RUGPULL RISK",
            "tag": "BID SPOOF",
            "color": "rose",
            "headline": f"Fake Bids Pulled{price_txt}",
            "meaning": f"A massive resting buy wall{qty_txt} vanished the moment price approached{price_txt}. This was deceptive liquidity intended to lure retail buyers into long positions.",
            "decision": "DO NOT CHASE LONGS. High probability of a swift downward dump now that fake support is gone. Wait for real absorption or look for put entries.",
            "wall_price": float(f_p) if f_p else None,
            "wall_qty": int(f_q) if f_q else None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 2. Ask Spoof Detected (Bear Trap / Short Squeeze Fuel)
    if ask_spoof and obi > -0.25:
        f_p = flee_evt.get("price") or strongest_ask.get("price")
        f_q = flee_evt.get("qty") or strongest_ask.get("qty")
        price_txt = f" near ₹{float(f_p):,.2f}" if f_p else ""
        qty_txt = f" ({int(f_q):,} lots)" if f_q else ""
        return {
            "bias": "BULLISH",
            "badge": "🚀 BEAR TRAP / SHORT SQUEEZE",
            "tag": "ASK SPOOF",
            "color": "emerald",
            "headline": f"Fake Asks Pulled{price_txt}",
            "meaning": f"A large resting sell wall{qty_txt} vanished as price approached{price_txt}. Bluffing short sellers cancelled, removing overhead resistance.",
            "decision": "FAVOR LONGS / CALLS. The overhead ceiling was an illusion. Expect accelerated upward breakout as trapped shorts are forced to cover.",
            "wall_price": float(f_p) if f_p else None,
            "wall_qty": int(f_q) if f_q else None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 3. Fortress Bid Wall Confirmed (Institutional Demand Floor)
    if fortress_bid and strongest_bid:
        p = float(strongest_bid.get("price", 0.0))
        q = int(strongest_bid.get("qty", 0))
        sh = float(strongest_bid.get("book_share_pct", 0.0))
        mult = float(strongest_bid.get("multiple_of_avg", 0.0))
        dur = float(strongest_bid.get("duration", 15.0))
        p_txt = f" @ ₹{p:,.2f}" if p > 0 else ""
        if obi <= -0.25:
            return {
                "bias": "CAUTION",
                "badge": "⚠️ FRAGILE BID FLOOR / SUPPLY",
                "tag": "FRAGILE BID",
                "color": "amber",
                "headline": f"Bid Wall Tested Under Supply{p_txt} (OBI {obi:+.2f})",
                "meaning": f"A resting buy block{p_txt} ({q:,} lots, {sh:.1f}% book share) is absorbing active sell-side pressure (OBI-50: {obi:+.2f}).",
                "decision": f"AWAIT DEFENSE HOLD: Do not blindly buy calls into negative OBI-50 until buyers reclaim control above ₹{p:,.2f}."
                if p > 0
                else "AWAIT DEFENSE HOLD: Resting floor is currently under heavy selling pressure.",
                "wall_price": p if p > 0 else None,
                "wall_qty": q if q > 0 else None,
                "book_share_pct": sh,
                "duration_seconds": dur,
            }
        return {
            "bias": "BULLISH",
            "badge": "🛡️ BULLISH DEMAND FLOOR",
            "tag": "FORTRESS BID",
            "color": "emerald",
            "headline": f"Buyer Fortress{p_txt} ({q:,} lots)",
            "meaning": f"Institutions have committed a massive resting buy block ({q:,} contracts, {sh:.1f}% of entire book, {mult:.1f}x avg depth) holding stubbornly for {dur:.0f}s+ without cancelling.",
            "decision": f"FAVOR CALLS / LONGS: Dips into ₹{p:,.2f} are high-probability bounce zones. Anchor your Invalidation Stop-Loss just below ₹{p:,.2f}."
            if p > 0
            else "FAVOR CALLS / LONGS: Institutional floor confirmed.",
            "wall_price": p if p > 0 else None,
            "wall_qty": q if q > 0 else None,
            "book_share_pct": sh,
            "duration_seconds": dur,
        }

    # 4. Fortress Ask Wall Confirmed (Institutional Supply Ceiling)
    if fortress_ask and strongest_ask:
        p = float(strongest_ask.get("price", 0.0))
        q = int(strongest_ask.get("qty", 0))
        sh = float(strongest_ask.get("book_share_pct", 0.0))
        mult = float(strongest_ask.get("multiple_of_avg", 0.0))
        dur = float(strongest_ask.get("duration", 15.0))
        p_txt = f" @ ₹{p:,.2f}" if p > 0 else ""
        if obi >= 0.25:
            return {
                "bias": "CAUTION",
                "badge": "⚠️ FRAGILE ASK WALL / SQUEEZE",
                "tag": "FRAGILE ASK",
                "color": "amber",
                "headline": f"Ask Wall Absorbed By Buyers{p_txt} (OBI {obi:+.2f})",
                "meaning": f"A resting sell wall{p_txt} ({q:,} lots, {sh:.1f}% book share) is facing heavy buy-side depth (OBI-50: {obi:+.2f}).",
                "decision": f"SQUEEZE WATCH: Do not short blindly while OBI-50 is +{obi:.2f}. If ₹{p:,.2f} clears, expect rapid short covering."
                if p > 0
                else "SQUEEZE WATCH: Overhead ask wall is being pressured by strong bid depth.",
                "wall_price": p if p > 0 else None,
                "wall_qty": q if q > 0 else None,
                "book_share_pct": sh,
                "duration_seconds": dur,
            }
        return {
            "bias": "BEARISH",
            "badge": "🏰 BEARISH SUPPLY CEILING",
            "tag": "FORTRESS ASK",
            "color": "rose",
            "headline": f"Seller Fortress{p_txt} ({q:,} lots)",
            "meaning": f"Institutions have erected an immovable sell wall ({q:,} contracts, {sh:.1f}% of entire book, {mult:.1f}x avg depth) capping the upside for {dur:.0f}s+ without cancelling.",
            "decision": f"FAVOR PUTS / SHORTS: Take profit on calls approaching ₹{p:,.2f}. DO NOT buy breakouts until this wall is completely swept and cleared."
            if p > 0
            else "FAVOR PUTS / SHORTS: Overhead institutional ceiling confirmed.",
            "wall_price": p if p > 0 else None,
            "wall_qty": q if q > 0 else None,
            "book_share_pct": sh,
            "duration_seconds": dur,
        }

    # 5. Strong Order Book Imbalance (> +0.25)
    if obi >= 0.25:
        return {
            "bias": "BULLISH",
            "badge": "📈 NET BUY PRESSURE",
            "tag": f"OBI +{int(obi * 100)}%",
            "color": "emerald",
            "headline": f"Deep Bid Absorption (OBI: +{obi:.2f})",
            "meaning": f"Buyers command {round((1 + obi) / 2 * 100)}% of total 50-level liquidity depth. Consistent bid layering indicates institutional accumulation.",
            "decision": "BULLISH ACCUMULATION: Order flow supports upward drift. Favorable backdrop for trend continuation long trades.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 6. Strong Order Book Imbalance (< -0.25)
    if obi <= -0.25:
        return {
            "bias": "BEARISH",
            "badge": "📉 NET SELL PRESSURE",
            "tag": f"OBI {int(obi * 100)}%",
            "color": "rose",
            "headline": f"Heavy Ask Distribution (OBI: {obi:.2f})",
            "meaning": f"Sellers command {round((1 - obi) / 2 * 100)}% of total 50-level liquidity depth. Persistent ask stacking indicates institutional distribution.",
            "decision": "BEARISH DISTRIBUTION: Heavy overhead supply. Favorable backdrop for put setups; exercise extreme caution on long positions.",
            "wall_price": None,
            "wall_qty": None,
            "book_share_pct": None,
            "duration_seconds": None,
        }

    # 7. Balanced Auction / Neutral
    return {
        "bias": "NEUTRAL",
        "badge": "⚖️ BALANCED AUCTION",
        "tag": f"DENSITY {density:.0f}%",
        "color": "muted",
        "headline": "Symmetric Two-Sided Depth",
        "meaning": "Bids and asks are evenly matched across the 50 depth levels with no predatory resting walls or fleeing orders.",
        "decision": "TRADE PRICE ACTION: No order book distortion detected. Rely on standard VWAP, Camarilla pivots, and candlestick price action.",
        "wall_price": None,
        "wall_qty": None,
        "book_share_pct": None,
        "duration_seconds": None,
    }


def get_realtime_orderbook_greeks(
    symbol: str,
    spot: Optional[float] = None,
    allow_rest_fallback: bool = False,
) -> dict[str, Any]:
    """
    Fuses real-time Fyers 50-level Level-3 Depth (DOM) with Gamma Exposure (GEX)
    and Dealer Delta Exposure (DEX) to compute Institutional Microstructure Wall Conviction.

    Cross-correlates:
      1. DOM Resting Bid Walls vs GEX Put Walls (Support Confluence).
      2. DOM Resting Ask Walls vs GEX Call Walls (Resistance Confluence).
      3. OBI-50 Order Book Imbalance vs DEX Net Delta Regime (Short-covering / Cascade risk).
    """
    from engine.alert_identity import canonical_alert_symbol
    from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

    clean_sym = canonical_alert_symbol(symbol)
    spot_val = float(spot or 0.0)

    # Resolve spot if not supplied
    if spot_val <= 0:
        try:
            from market.quotes import get_quote

            q = get_quote([clean_sym])
            q_obj = q.get(clean_sym) or (list(q.values())[0] if q else None)
            if q_obj:
                spot_val = float(
                    getattr(q_obj, "ltp", 0.0) or getattr(q_obj, "last_price", 0.0) or 0.0
                )
        except Exception as e_spot:
            logger.debug(f"[get_realtime_orderbook_greeks] Spot lookup note: {e_spot}")

    # Step 1: Query DOM 50-Depth
    depth_data = fyers_tbt_manager.get_50_depth(clean_sym, allow_rest_fallback=allow_rest_fallback)
    if (
        not depth_data or depth_data.get("status") == "UNAVAILABLE" or not depth_data.get("bids")
    ) and clean_sym in ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"):
        fut_sym = resolve_tradable_tbt_symbol(clean_sym)
        if fut_sym:
            depth_data = fyers_tbt_manager.get_50_depth(
                fut_sym, allow_rest_fallback=allow_rest_fallback
            )

    bids = depth_data.get("bids", []) or []
    asks = depth_data.get("asks", []) or []

    # Extract dominant resting walls
    bid_wall = None
    ask_wall = None
    if bids:
        bid_wall = max(bids, key=lambda b: (int(b.get("qty", 0)), int(b.get("orders", 1))))
    if asks:
        ask_wall = max(asks, key=lambda a: (int(a.get("qty", 0)), int(a.get("orders", 1))))

    obi_50 = float(depth_data.get("obi_50", 0.0) or 0.0)
    density_score = float(depth_data.get("density_score", 0.0) or 0.0)
    fortress_bid = bool(depth_data.get("fortress_bid_wall_confirmed", False))
    fortress_ask = bool(depth_data.get("fortress_ask_wall_confirmed", False))

    # Step 2: Query GEX & DEX Analysis
    call_wall = 0.0
    put_wall = 0.0
    gamma_flip = 0.0
    dex_regime = "BALANCED"
    dex_neutral = 0.0
    net_gex_cr = 0.0
    net_dex_cr = 0.0

    try:
        from analysis.gex import get_gex_analysis

        gex_res = get_gex_analysis(clean_sym)
        if isinstance(gex_res, dict) and gex_res.get("status") not in ("UNAVAILABLE", "error"):
            call_wall = float(gex_res.get("call_wall") or 0.0)
            put_wall = float(gex_res.get("put_wall") or 0.0)
            gamma_flip = float(gex_res.get("gamma_flip") or gex_res.get("zero_gamma_level") or 0.0)
            dex_regime = str(gex_res.get("dex_regime") or "BALANCED")
            dex_neutral = float(gex_res.get("dex_neutral_level") or 0.0)
            net_gex_cr = float(gex_res.get("total_net_gex_cr") or 0.0)
            net_dex_cr = float(gex_res.get("total_net_dex_cr") or 0.0)
    except Exception as e_gex:
        logger.warning(
            f"[get_realtime_orderbook_greeks] GEX lookup failed for {clean_sym}: {e_gex}"
        )

    # Step 3: Compute Confluence between DOM walls and GEX walls
    bid_confluence = False
    ask_confluence = False
    step = 100.0 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else 50.0

    if bid_wall and put_wall > 0:
        bid_p = float(bid_wall.get("price", 0.0))
        if abs(bid_p - put_wall) <= step * 1.2:
            bid_confluence = True

    if ask_wall and call_wall > 0:
        ask_p = float(ask_wall.get("price", 0.0))
        if abs(ask_p - call_wall) <= step * 1.2:
            ask_confluence = True

    # Step 4: Microstructure Wall Conviction Score (0 to 100)
    conviction = 50
    if bid_confluence:
        conviction += 20
    if ask_confluence:
        conviction += 20
    if fortress_bid or fortress_ask:
        conviction += 10
    if obi_50 > 0.25 and "SHORT_DELTA" in dex_regime:
        conviction += 12
    elif obi_50 < -0.25 and "LONG_DELTA" in dex_regime:
        conviction += 12
    conviction = max(10, min(98, conviction))

    # Step 5: Wall Bias & Actionable plain Synthesis
    if bid_confluence and obi_50 >= 0:
        wall_bias = "STRONG_SUPPORT_CONFIRMED"
        synthesis = (
            f"CONFLUENCE: Resting DOM Bid Wall at ₹{bid_wall.get('price', 0):,.1f} reinforces GEX Put Wall ₹{put_wall:,.0f}. "
            f"Institutional buyers provide solid double-layer cushion against downside."
        )
    elif ask_confluence and obi_50 <= 0:
        wall_bias = "STRONG_RESISTANCE_CONFIRMED"
        synthesis = (
            f"CONFLUENCE: Resting DOM Ask Wall at ₹{ask_wall.get('price', 0):,.1f} reinforces GEX Call Wall ₹{call_wall:,.0f}. "
            f"Heavy institutional sell supply acts as overhead ceiling."
        )
    elif obi_50 > 0.20 and "SHORT_DELTA" in dex_regime:
        wall_bias = "SQUEEZE_ALERT"
        synthesis = (
            f"SQUEEZE FUEL: Order book heavily bid (OBI {obi_50:+.2f}) with Dealer Short Delta ({net_dex_cr:+.1f} Cr). "
            f"Short covering squeeze likely on push above Call Wall ₹{call_wall:,.0f}."
        )
    elif obi_50 < -0.20 and "LONG_DELTA" in dex_regime:
        wall_bias = "CASCADE_ALERT"
        synthesis = (
            f"CASCADE RISK: Order book heavily offered (OBI {obi_50:+.2f}) with Dealer Long Delta ({net_dex_cr:+.1f} Cr). "
            f"Long liquidation cascade likely on breakdown below Put Wall ₹{put_wall:,.0f}."
        )
    else:
        wall_bias = "BALANCED_RANGE"
        synthesis = (
            f"BALANCED MICROSTRUCTURE: OBI {obi_50:+.2f} | Put Wall: ₹{put_wall:,.0f} | "
            f"Call Wall: ₹{call_wall:,.0f} | Gamma Flip: ₹{gamma_flip:,.0f}."
        )

    return {
        "symbol": clean_sym,
        "spot": spot_val,
        "dom_status": depth_data.get("status", "OK"),
        "obi_50": round(obi_50, 4),
        "density_score": round(density_score, 1),
        "dom_bid_wall": bid_wall,
        "dom_ask_wall": ask_wall,
        "fortress_bid_wall": fortress_bid,
        "fortress_ask_wall": fortress_ask,
        "gex_call_wall": call_wall,
        "gex_put_wall": put_wall,
        "gex_gamma_flip": gamma_flip,
        "dex_regime": dex_regime,
        "dex_neutral_level": dex_neutral,
        "total_net_gex_cr": round(net_gex_cr, 2),
        "total_net_dex_cr": round(net_dex_cr, 2),
        "bid_confluence": bid_confluence,
        "ask_confluence": ask_confluence,
        "microstructure_wall_conviction": conviction,
        "wall_bias": wall_bias,
        "synthesis": synthesis,
    }
