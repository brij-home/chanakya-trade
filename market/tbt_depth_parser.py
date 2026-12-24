"""Pure 50-level TBT DOM parsing, OBI-50, wall classification & durability/spoof audit.

Extracted cleanly from `market/fyers_tbt_manager.py` (which keeps thin delegator
methods so all existing external callers and monkeypatch targets stay intact).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from engine.ring_buffer import RollingTickBuffer

logger = logging.getLogger("market.fyers_tbt")


def audit_wall_durability(
    wall_history: dict[str, dict[str, Any]],
    symbol: str,
    ltp: float,
    bid_walls: list[dict[str, Any]],
    ask_walls: list[dict[str, Any]],
    bids: Optional[list[dict[str, Any]]] = None,
    asks: Optional[list[dict[str, Any]]] = None,
    executed_qty_since_last: Optional[int] = None,
) -> dict[str, Any]:
    """Audit wall duration, resting absorption, and fleeing/spoof behavior.

    Detects phantom walls (bluffs that cancel as spot approaches) vs fortress absorption.
    """
    now = time.time()
    state = wall_history.setdefault(
        symbol,
        {
            "active_walls": {},  # key: f"{side}:{price}" -> dict
            "recent_fleeing": [],  # list of recent fleeing events
        },
    )
    sym_u = str(symbol or "").upper()
    level_qtys = sorted(
        int(r.get("qty", 0) or r.get("quantity", 0) or 0)
        for r in ((bids or [])[:25] + (asks or [])[:25])
        if int(r.get("qty", 0) or r.get("quantity", 0) or 0) > 0
    )
    lot_floor = 1000
    try:
        from market.instruments import get_fno_lot_size

        lot_sz = int(get_fno_lot_size(sym_u) or 0)
        if lot_sz > 1:
            lot_floor = lot_sz * (35 if "FUT" in sym_u else 15)
    except Exception as exc_lot:
        logger.debug("[TBT] Lot size fallback for %s: %s", sym_u, exc_lot)
        lot_floor = 2500 if "FUT" in sym_u else 1500
    if level_qtys:
        med_q = level_qtys[len(level_qtys) // 2]
        prev_ema = float(state.get("ema_wall_floor") or med_q * 2.5)
        ema_floor = 0.85 * prev_ema + 0.15 * (med_q * 2.5)
        state["ema_wall_floor"] = ema_floor
        spoof_min_qty = max(lot_floor, int(round(ema_floor)))
    else:
        spoof_min_qty = max(lot_floor, int(state.get("ema_wall_floor") or lot_floor))
    top2_bid_floor = (
        min(float(r["price"]) for r in (bids or [])[:2] if float(r.get("price", 0) or 0) > 0)
        if bids
        else None
    )
    top2_ask_ceil = (
        max(float(r["price"]) for r in (asks or [])[:2] if float(r.get("price", 0) or 0) > 0)
        if asks
        else None
    )

    active = state["active_walls"]
    current_keys: set[str] = set()

    for side_label, walls in (("BID", bid_walls), ("ASK", ask_walls)):
        for w in walls:
            p = round(float(w["price"]), 2)
            k = f"{side_label}:{p:.2f}"
            current_keys.add(k)
            q = int(w["qty"])
            dist = float(w.get("distance_pct", 0.0))
            st = str(w.get("strength", "MODERATE"))
            if k in active:
                rec = active[k]
                rec["last_seen"] = now
                rec["last_qty"] = q
                if q > rec["peak_qty"]:
                    rec["peak_qty"] = q
                rec["distance_pct"] = dist
                rec["duration"] = round(now - rec["first_seen"], 2)
                rec["strength"] = st
            else:
                active[k] = {
                    "side": side_label,
                    "price": p,
                    "first_seen": now,
                    "last_seen": now,
                    "peak_qty": q,
                    "last_qty": q,
                    "distance_pct": dist,
                    "duration": 0.0,
                    "strength": st,
                }

    # Check for walls that just disappeared (potential fleeing / spoof)
    for k in [key for key in list(active.keys()) if key not in current_keys]:
        rec = active[k]
        w_side = rec.get("side", "")
        w_price = float(rec.get("price", 0.0) or 0.0)
        promoted_to_top2 = (
            w_side == "BID" and top2_bid_floor is not None and w_price >= top2_bid_floor
        ) or (w_side == "ASK" and top2_ask_ceil is not None and w_price <= top2_ask_ceil)
        if (
            not promoted_to_top2
            and rec["peak_qty"] >= spoof_min_qty
            and rec.get("distance_pct", 1.0) <= 0.15
        ):
            peak_q = int(rec["peak_qty"])
            if executed_qty_since_last is not None and executed_qty_since_last >= 0:
                consumed_q = min(peak_q, int(executed_qty_since_last))
                canceled_q = max(0, peak_q - consumed_q)
                cancel_ratio: Optional[float] = round(canceled_q / max(1, peak_q), 4)
                event_kind = "ABSORBED_BY_FILL" if cancel_ratio < 0.65 else "LIQUIDITY_WITHDRAWN"
            else:
                consumed_q = None
                canceled_q = None
                cancel_ratio = None
                event_kind = "LIQUIDITY_WITHDRAWN"

            if event_kind == "LIQUIDITY_WITHDRAWN":
                _unattributed_flicker = (
                    executed_qty_since_last is None and float(rec.get("duration", 0.0) or 0.0) < 2.0
                )
                if not _unattributed_flicker:
                    flee_evt = {
                        "side": rec["side"],
                        "price": rec["price"],
                        "qty": peak_q,
                        "consumed_qty": consumed_q,
                        "canceled_qty": canceled_q,
                        "cancel_ratio": cancel_ratio,
                        "event_type": event_kind,
                        "timestamp": now,
                        "duration": rec.get("duration", 0.0),
                    }
                    state["recent_fleeing"].append(flee_evt)
                    logger.info(
                        f"[TbtManager] LIQUIDITY_WITHDRAWN on {symbol}: {rec['side']} wall of {peak_q:,} @ ₹{rec['price']} "
                        f"(cancel_ratio={cancel_ratio}) at distance {rec.get('distance_pct', 0):.2f}%"
                    )
            else:
                logger.debug(
                    f"[TbtManager] ABSORBED_BY_FILL on {symbol}: {rec['side']} wall of {peak_q:,} @ ₹{rec['price']} "
                    f"(consumed={consumed_q:,}, cancel_ratio={cancel_ratio})"
                )
        del active[k]

    # Prune events older than 20s (prevents stale fleeing walls from blocking new impulses)
    state["recent_fleeing"] = [e for e in state["recent_fleeing"] if (now - e["timestamp"]) <= 20.0]

    top_fortress_bid = next(
        (
            rec
            for rec in active.values()
            if rec["side"] == "BID"
            and rec.get("duration", 0.0) >= 15.0
            and rec.get("strength") in ("FORTRESS", "STRONG")
        ),
        None,
    )
    top_fortress_ask = next(
        (
            rec
            for rec in active.values()
            if rec["side"] == "ASK"
            and rec.get("duration", 0.0) >= 15.0
            and rec.get("strength") in ("FORTRESS", "STRONG")
        ),
        None,
    )
    fortress_bid = top_fortress_bid is not None
    fortress_ask = top_fortress_ask is not None

    fleeing_bid = any(e["side"] == "BID" for e in state["recent_fleeing"])
    fleeing_ask = any(e["side"] == "ASK" for e in state["recent_fleeing"])
    recent_fleeing_evt = state["recent_fleeing"][-1] if state["recent_fleeing"] else None

    spoof_warning = None
    if fleeing_bid:
        spoof_warning = (
            "BID_SPOOF_RUGPULL_RISK: Substantial resting bid wall fled as price approached"
        )
    elif fleeing_ask:
        spoof_warning = (
            "ASK_SPOOF_BEARTRAP_RISK: Substantial resting ask wall fled as price approached"
        )

    absorption_note = None
    if fortress_bid:
        absorption_note = "FORTRESS_BID_ABSORPTION: Resting institutional bid floor holding >15s"
    elif fortress_ask:
        absorption_note = "FORTRESS_ASK_ABSORPTION: Resting institutional ask ceiling holding >15s"

    return {
        "fleeing_bid_wall_detected": fleeing_bid,
        "fleeing_ask_wall_detected": fleeing_ask,
        "fortress_bid_wall_confirmed": fortress_bid,
        "fortress_ask_wall_confirmed": fortress_ask,
        "recent_fleeing_count": len(state["recent_fleeing"]),
        "spoof_trap_warning": spoof_warning,
        "absorption_note": absorption_note,
        "active_fortress_bid": top_fortress_bid,
        "active_fortress_ask": top_fortress_ask,
        "recent_fleeing_event": recent_fleeing_evt,
    }


def parse_depth_object(
    symbol: str,
    depth: Any,
    *,
    tick_buffers: dict[str, RollingTickBuffer],
    wall_history: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Convert SDK Depth protobuf object to structured institutional dict."""
    bid_prices = list(getattr(depth, "bidprice", []))
    ask_prices = list(getattr(depth, "askprice", []))
    bid_qtys = list(getattr(depth, "bidqty", []))
    ask_qtys = list(getattr(depth, "askqty", []))
    bid_orders = list(getattr(depth, "bidordn", []))
    ask_orders = list(getattr(depth, "askordn", []))

    bids = []
    asks = []
    tot_bid_q = 0
    tot_ask_q = 0

    for i in range(min(50, len(bid_prices))):
        bp = float(bid_prices[i] or 0.0)
        bq = int(bid_qtys[i] or 0)
        bo = int(bid_orders[i] or 0)
        if bp > 0 and bq > 0:
            bids.append({"level": i + 1, "price": bp, "qty": bq, "orders": bo})
            tot_bid_q += bq

    for i in range(min(50, len(ask_prices))):
        ap = float(ask_prices[i] or 0.0)
        aq = int(ask_qtys[i] or 0)
        ao = int(ask_orders[i] or 0)
        if ap > 0 and aq > 0:
            asks.append({"level": i + 1, "price": ap, "qty": aq, "orders": ao})
            tot_ask_q += aq

    tbq = int(getattr(depth, "tbq", tot_bid_q) or tot_bid_q)
    tsq = int(getattr(depth, "tsq", tot_ask_q) or tot_ask_q)

    denom = tbq + tsq
    obi_50 = round((tbq - tsq) / max(1, denom), 4) if denom > 0 else 0.0
    density_score = round(((len(bids) + len(asks)) / 100.0) * 100, 1)

    is_commodity_sym = symbol.startswith("MCX:") or any(
        c in symbol.upper()
        for c in ("CRUDE", "NATURAL", "GOLD", "SILVER", "COPPER", "ZINC", "ALUMINIUM")
    )
    min_wall_qty = 10 if is_commodity_sym else 2500

    avg_bid_q = (tot_bid_q / max(1, len(bids))) if bids else 0
    avg_ask_q = (tot_ask_q / max(1, len(asks))) if asks else 0

    explicit_ltp = (
        getattr(depth, "ltp", None)
        or getattr(depth, "last_price", None)
        or getattr(depth, "last_traded_price", None)
    )
    ltp = float(explicit_ltp) if explicit_ltp is not None and float(explicit_ltp) > 0 else None
    ref_px = (
        ltp
        if ltp is not None
        else (bids[0]["price"] if bids else (asks[0]["price"] if asks else 0.0))
    )

    def _classify_wall(row: dict[str, Any], tot_q: int, avg_q: float) -> Optional[dict[str, Any]]:
        lvl = row["level"]
        if lvl <= 2:
            return None
        qty = row["qty"]
        price = row["price"]
        orders = row.get("orders", 1)

        book_share_pct = round((qty / max(1, tot_q)) * 100, 2)
        multiple_of_avg = round(qty / max(1.0, avg_q), 2)
        notional = round(qty * price, 2)
        dist_pct = round(abs(price - ref_px) / max(0.01, ref_px) * 100, 3) if ref_px > 0 else 0.0

        if (qty < max(min_wall_qty, avg_q * 2.5)) and book_share_pct < 8.0:
            return None
        if multiple_of_avg < 2.5 and qty < min_wall_qty:
            return None

        if (book_share_pct >= 20.0 and multiple_of_avg >= 4.0) or (
            orders >= 2 and book_share_pct >= 15.0 and multiple_of_avg >= 3.5
        ):
            strength = "FORTRESS"
        elif (book_share_pct >= 12.0 and multiple_of_avg >= 3.0) or (
            multiple_of_avg >= 3.0 and qty >= min_wall_qty
        ):
            strength = "STRONG"
        else:
            strength = "MODERATE"

        return {
            "level": lvl,
            "price": price,
            "qty": qty,
            "orders": orders,
            "book_share_pct": book_share_pct,
            "multiple_of_avg": multiple_of_avg,
            "notional_value": notional,
            "strength": strength,
            "distance_pct": dist_pct,
        }

    bid_walls = [w for b in bids if (w := _classify_wall(b, tot_bid_q, avg_bid_q)) is not None]
    ask_walls = [w for a in asks if (w := _classify_wall(a, tot_ask_q, avg_ask_q)) is not None]
    bid_walls.sort(key=lambda x: (x["book_share_pct"], x["qty"]), reverse=True)
    ask_walls.sort(key=lambda x: (x["book_share_pct"], x["qty"]), reverse=True)

    strongest_bid_wall = bid_walls[0] if bid_walls else None
    strongest_ask_wall = ask_walls[0] if ask_walls else None

    spread = round(asks[0]["price"] - bids[0]["price"], 2) if bids and asks else 0.0
    micro_price = (
        round(
            (bids[0]["price"] * asks[0]["qty"] + asks[0]["price"] * bids[0]["qty"])
            / max(1, bids[0]["qty"] + asks[0]["qty"]),
            4,
        )
        if bids and asks
        else (ltp or ref_px)
    )

    buf = tick_buffers.setdefault(symbol, RollingTickBuffer(capacity=1000))
    if micro_price and micro_price > 0:
        buf.append(micro_price, max(1, tbq + tsq))

    rolling_vwap = round(buf.vwap, 4) if buf.count > 0 else (micro_price or 0.0)
    rolling_vol = round(buf.std_dev, 4) if buf.count > 1 else 0.0

    micro_price_skew_bps = (
        round(((micro_price - ref_px) / max(0.01, ref_px)) * 10000.0, 2)
        if ref_px > 0 and micro_price is not None
        else 0.0
    )
    flow_posture = (
        "BULLISH_PRESSURE"
        if micro_price_skew_bps >= 0.25
        else ("BEARISH_PRESSURE" if micro_price_skew_bps <= -0.25 else "BALANCED")
    )

    exec_qty_delta: Optional[int] = None
    _cum_vol_raw = (
        getattr(depth, "vol_traded_today", None)
        or getattr(depth, "vtt", None)
        or getattr(depth, "volume", None)
    )
    if _cum_vol_raw is not None:
        try:
            _cum_vol = int(_cum_vol_raw)
            if _cum_vol >= 0:
                _wh = wall_history.setdefault(symbol, {"active_walls": {}, "recent_fleeing": []})
                _prev_vol = _wh.get("last_cum_vol")
                _wh["last_cum_vol"] = _cum_vol
                if _prev_vol is not None and _cum_vol >= int(_prev_vol):
                    exec_qty_delta = _cum_vol - int(_prev_vol)
        except (TypeError, ValueError):
            exec_qty_delta = None

    wall_audit = audit_wall_durability(
        wall_history,
        symbol,
        ref_px,
        bid_walls,
        ask_walls,
        bids=bids,
        asks=asks,
        executed_qty_since_last=exec_qty_delta,
    )

    return {
        "symbol": symbol,
        "status": "LIVE",
        "timestamp": getattr(depth, "timestamp", int(time.time())),
        "received_at": time.time(),
        "ltp": ltp,
        "micro_price": micro_price,
        "micro_price_skew_bps": micro_price_skew_bps,
        "order_flow_posture": flow_posture,
        "fleeing_bid_wall_detected": wall_audit["fleeing_bid_wall_detected"],
        "fleeing_ask_wall_detected": wall_audit["fleeing_ask_wall_detected"],
        "fortress_bid_wall_confirmed": wall_audit["fortress_bid_wall_confirmed"],
        "fortress_ask_wall_confirmed": wall_audit["fortress_ask_wall_confirmed"],
        "spoof_trap_warning": wall_audit["spoof_trap_warning"],
        "absorption_note": wall_audit["absorption_note"],
        "rolling_tick_vwap": rolling_vwap,
        "rolling_tick_volatility": rolling_vol,
        "spread": spread,
        "tbq": tbq,
        "tsq": tsq,
        "obi_50": obi_50,
        "density_score": density_score,
        "bids_count": len(bids),
        "asks_count": len(asks),
        "bids": bids,
        "asks": asks,
        "bid_walls": bid_walls,
        "ask_walls": ask_walls,
        "strongest_bid_wall": strongest_bid_wall,
        "strongest_ask_wall": strongest_ask_wall,
        "has_bid_wall": len(bid_walls) > 0,
        "has_ask_wall": len(ask_walls) > 0,
    }
