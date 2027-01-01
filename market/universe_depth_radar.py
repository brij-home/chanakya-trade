"""
market/universe_depth_radar.py
──────────────────────────────
Institutional L2 Market Depth Radar & Universe Aggregator.

Provides broad-spectrum order book scanning (5/20 depth) across:
  1. Liquid Index F&O (NIFTY, BANKNIFTY, SENSEX, MIDCPNIFTY + ATM Options).
  2. Top liquid high-beta F&O Equities.
  3. Active Setup / Radar candidates from engine storage (auto_alerts.json).

Features:
  - Order Book Imbalance (OBI) spectrum & directional bias.
  - Micro-price skew (leading price direction indicator).
  - Spread friction in basis points (bps) & execution safety rating.
  - Depth capital notional (₹ Crores) & Bid/Ask asymmetry ratio.
  - Resting liquidity pocket & fortress wall detection.
  - Sub-second thread-locked in-memory caching to prevent broker overload.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Optional

logger = logging.getLogger("market.universe_depth_radar")
_last_radar_tbt_warm_ts: float = 0.0

# ── Curated Universe Tiers ──────────────────────────────────────────

CORE_INDICES = [
    "NIFTY",
    "BANKNIFTY",
    "SENSEX",
    "MIDCPNIFTY",
]

CORE_COMMODITIES = [
    "CRUDEOIL",
    "NATURALGAS",
    "GOLD",
    "SILVER",
    "COPPER",
    "ZINC",
    "ALUMINIUM",
]

CORE_CURRENCIES = [
    "USDINR",
    "EURINR",
    "GBPINR",
    "JPYINR",
]

from config.market_universes import FNO_EQUITY_SYMBOLS

LIQUID_FNO_LEADERS = [
    "RELIANCE",
    "HDFCBANK",
    "ICICIBANK",
    "INFY",
    "TCS",
    "SBIN",
    "BHARTIARTL",
    "LT",
    "AXISBANK",
    "KOTAKBANK",
    "ITC",
    "SUNPHARMA",
    "TATASTEEL",
    "TITAN",
    "BAJFINANCE",
    "MARUTI",
    "M&M",
    "NTPC",
    "COALINDIA",
    "ONGC",
    "POWERGRID",
    "ADANIENT",
    "JSWSTEEL",
    "HINDALCO",
    "HAL",
    "BEL",
    "DLF",
    "PERSISTENT",
    "DIXON",
]

TOP_FNO_STOCKS: list[str] = LIQUID_FNO_LEADERS + [
    s for s in sorted(FNO_EQUITY_SYMBOLS) if s not in set(LIQUID_FNO_LEADERS)
]

from market.single_flight_cache import BoundedTTLCache

_MAX_RADAR_CACHE = 64
_RADAR_CACHE_TTL = 10.0  # 10.0s soft TTL (zero REST during UI polling)
_RADAR_HARD_TTL = 120.0  # 120.0s hard SWR ceiling for instant non-blocking refresh
_radar_ttl_cache: BoundedTTLCache[str, list[dict[str, Any]]] = BoundedTTLCache(
    ttl_seconds=_RADAR_HARD_TTL,
    max_size=_MAX_RADAR_CACHE,
    name="universe_depth_radar",
)
_RADAR_CACHE = _radar_ttl_cache._store
_RADAR_CACHE_LOCK = _radar_ttl_cache.lock
_BG_RADAR_LOCK = threading.Lock()
_BG_RADAR_REFRESH_KEYS: set[str] = set()


def clear_radar_cache() -> int:
    """Hermetically purge the in-memory Universe Depth Radar cache for test isolation."""
    global _ACTIVE_RADAR_SYMBOLS_CACHE
    with _BG_RADAR_LOCK:
        _BG_RADAR_REFRESH_KEYS.clear()
    with _ACTIVE_RADAR_SYMBOLS_LOCK:
        _ACTIVE_RADAR_SYMBOLS_CACHE = (0.0, [])
    return _radar_ttl_cache.clear()


def reset_all() -> int:
    """Uniform test/memory reset entrypoint."""
    return clear_radar_cache()


try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(clear_radar_cache)
except Exception as _mg_err:
    logger.debug(f"[universe_depth_radar] memory_guard trim hook unavailable: {_mg_err}")


def _get_active_commodity_symbols() -> list[str]:
    """Retrieve active near-month contracts for core MCX commodities."""
    try:
        from brokers.fyers import _resolve_commodity_contract

        return [_resolve_commodity_contract(c) for c in CORE_COMMODITIES]
    except Exception as e:
        logger.debug(f"[universe_depth_radar] Commodity contract resolution error: {e}")
        return [f"MCX:{c}FUT" for c in CORE_COMMODITIES]


def _get_active_currency_symbols() -> list[str]:
    """Retrieve active near-month contracts for core CDS currencies."""
    try:
        from brokers.fyers import _resolve_currency_contract

        return [_resolve_currency_contract(c).replace("NSE:", "CDS:") for c in CORE_CURRENCIES]
    except Exception as e:
        logger.debug(f"[universe_depth_radar] Currency contract resolution error: {e}")
        return [f"CDS:{c}FUT" for c in CORE_CURRENCIES]


_ACTIVE_FNO_SYMBOLS_CACHE: tuple[float, list[str]] = (0.0, [])
_ACTIVE_FNO_SYMBOLS_LOCK = threading.Lock()
_BG_WS_SUB_LOCK = threading.Lock()
_BG_WS_SUB_RUNNING = False
_BG_WS_SUB_PENDING: list[str] = []


def _schedule_ws_subscribe_async(symbols: list[str]) -> None:
    """Coalesce and dispatch WebSocket subscription warming asynchronously without blocking HTTP polls."""
    global _BG_WS_SUB_RUNNING
    if not symbols:
        return
    with _BG_WS_SUB_LOCK:
        seen = set(_BG_WS_SUB_PENDING)
        for s in symbols:
            if s not in seen:
                _BG_WS_SUB_PENDING.append(s)
                seen.add(s)
        if _BG_WS_SUB_RUNNING:
            return
        _BG_WS_SUB_RUNNING = True

    def _ws_sub_worker() -> None:
        global _BG_WS_SUB_RUNNING
        while True:
            with _BG_WS_SUB_LOCK:
                if not _BG_WS_SUB_PENDING:
                    _BG_WS_SUB_RUNNING = False
                    return
                batch = list(_BG_WS_SUB_PENDING[:50])
                del _BG_WS_SUB_PENDING[:50]
            try:
                from market.websocket import ws_manager

                if ws_manager.connected:
                    ws_manager.subscribe(batch)
            except Exception as e_sub:
                logger.debug(f"[universe_depth_radar] Async WS subscribe error: {e_sub}")

    from engine.shared_executors import get_scan_executor

    get_scan_executor().submit(_ws_sub_worker)


def _get_active_fno_stock_symbols() -> list[str]:
    """Retrieve active near-month contracts prioritizing cached Fyers Screener v3 F&O leaders without blocking."""
    global _ACTIVE_FNO_SYMBOLS_CACHE
    now = time.time()
    with _ACTIVE_FNO_SYMBOLS_LOCK:
        ts, cached = _ACTIVE_FNO_SYMBOLS_CACHE
        if cached and (now - ts) < 180.0:
            return list(cached)

    base_equities = list(TOP_FNO_STOCKS)
    ordered_equities = base_equities
    screener_prioritized = False
    try:
        from market.fyers_screener_funnel import merge_screener_priority

        ordered_equities = merge_screener_priority(
            base_equities, top_screener_n=35, non_blocking=True
        )
        screener_prioritized = ordered_equities[:35] != base_equities[:35]
    except Exception as e_scr:
        logger.debug(f"[universe_depth_radar] Screener priority skipped: {e_scr}")

    try:
        from market.fyers_tbt_manager import resolve_stock_future

        res = [resolve_stock_future(s) or f"NSE:{s}-EQ" for s in ordered_equities]
    except Exception as e:
        logger.debug(f"[universe_depth_radar] Stock future resolution error: {e}")
        res = [f"NSE:{s}-EQ" for s in ordered_equities]

    # When screener snapshot was still warming/cold, use a short 15s cache window so the
    # next poll picks up screener-ranked F&O leaders once background warming completes.
    cache_ts = now if screener_prioritized else (now - 165.0)
    with _ACTIVE_FNO_SYMBOLS_LOCK:
        _ACTIVE_FNO_SYMBOLS_CACHE = (cache_ts, res)
    return list(res)


_ACTIVE_RADAR_SYMBOLS_CACHE: tuple[float, list[str]] = (0.0, [])
_ACTIVE_RADAR_SYMBOLS_LOCK = threading.Lock()


def _get_active_radar_symbols() -> list[str]:
    """Retrieve symbols from active alerts via alert_repository (15s RAM cache)."""
    global _ACTIVE_RADAR_SYMBOLS_CACHE
    now = time.time()
    with _ACTIVE_RADAR_SYMBOLS_LOCK:
        ts, cached = _ACTIVE_RADAR_SYMBOLS_CACHE
        if ts > 0.0 and (now - ts) < 15.0:
            return list(cached)

    active_syms: list[str] = []
    try:
        from engine.storage.alert_repository import alert_repository

        alerts = alert_repository.load()
        for a in alerts:
            status = getattr(a, "status", "")
            sym = getattr(a, "canonical_symbol", "") or getattr(a, "symbol", "")
            if status in ("VALID_UNTRIGGERED", "TRIGGERED", "RUNNING") and sym:
                # Keep canonical prefix intact (e.g. NSE:RELIANCE26OCTFUT)
                clean = sym.strip().upper()
                if clean not in active_syms:
                    active_syms.append(clean)
    except Exception as e:
        logger.debug(f"[universe_depth_radar] Alert symbol resolution: {e}")

    result = active_syms[:15]
    with _ACTIVE_RADAR_SYMBOLS_LOCK:
        _ACTIVE_RADAR_SYMBOLS_CACHE = (now, result)
    return list(result)


def _build_l2_decision_intel(
    symbol: str,
    ltp: float,
    obi: float,
    spread_bps: float,
    micro_skew_bps: float,
    has_resting_wall: bool,
    wall_side: Optional[str],
    wall_price: Optional[float],
    wall_ratio: float,
    iceberg_detected: bool,
    iceberg_side: Optional[str],
    tbt_depth: Optional[dict[str, Any]] = None,
    *,
    is_market_open: bool = True,
    provenance: str = "LIVE_STREAM_L2",
    bid_notional_cr: Optional[float] = None,
    ask_notional_cr: Optional[float] = None,
) -> dict[str, Any]:
    """
    Translates raw L2 metrics correlated with L3 TBT order flow into structured,
    actionable institutional intelligence without false signal contradictions.
    """
    if not is_market_open or str(provenance or "").upper() == "EOD_SETTLEMENT":
        depth_summary = (
            f"Bid ₹{bid_notional_cr:.2f}Cr / Ask ₹{ask_notional_cr:.2f}Cr"
            if (bid_notional_cr is not None and ask_notional_cr is not None)
            else f"OBI {obi * 100:+.1f}%"
        )
        return {
            "bias": "NEUTRAL",
            "badge": "🕰️ EOD SETTLEMENT SNAPSHOT",
            "tag": "MARKET CLOSED",
            "headline": f"Frozen Closing Book ({depth_summary})",
            "meaning": (
                f"Session closed ({provenance}). Closing-auction resting orders show OBI {obi * 100:+.1f}% "
                f"and spread {spread_bps:.1f} bps; bids/asks reflect end-of-day settlement rather than live flow."
            ),
            "decision": (
                "MARKET CLOSED: Wait for next live session open before acting on order book depth or resting walls."
            ),
        }

    # 0. L3 Order Flow Precedence (Catches Spoofing & Liquidity Rugpulls)
    if isinstance(tbt_depth, dict) and tbt_depth.get("status") != "UNAVAILABLE":
        spoof_msg = tbt_depth.get("spoof_trap_warning")
        fleeing_bid = bool(tbt_depth.get("fleeing_bid_wall_detected", False)) or (
            bool(spoof_msg and "BID_SPOOF" in str(spoof_msg))
        )
        fleeing_ask = bool(tbt_depth.get("fleeing_ask_wall_detected", False)) or (
            bool(spoof_msg and "ASK_SPOOF" in str(spoof_msg))
        )
        obi_50 = float(tbt_depth.get("obi_50", 0.0) or 0.0)

        # L3 Bid Spoof / Bull Trap Override:
        # A resting buy wall fled as price approached. The L2 "Buy Floor" is an illusion.
        if fleeing_bid:
            f_p = wall_price or (tbt_depth.get("recent_fleeing_event") or {}).get("price")
            p_txt = f" near ₹{float(f_p):,.2f}" if f_p else ""
            return {
                "bias": "CAUTION_BEAR",
                "badge": "⚠️ BULL TRAP / RUGPULL RISK",
                "tag": "BID SPOOF (L3)",
                "headline": f"Fake Bids Pulled{p_txt} (L3 Negates L2 Wall)",
                "meaning": (
                    f"A large resting buy wall vanished the moment spot approached{p_txt}. "
                    f"L3 Tick-by-Tick depth confirms fake liquidity intended to lure retail longs. "
                    f"Net 50-depth OBI is {obi_50:+.2f}."
                ),
                "decision": (
                    "DO NOT CHASE LONGS. High probability of a swift downward dump now that fake support is gone. "
                    "Favor Put setups or await genuine structural absorption."
                ),
            }

        # L3 Ask Spoof / Bear Trap Override:
        # Only honor when NOT contradicted by negative L2 AND L3 depth
        if fleeing_ask and not (obi <= -0.25 and obi_50 <= -0.25):
            f_p = wall_price or (tbt_depth.get("recent_fleeing_event") or {}).get("price")
            p_txt = f" near ₹{float(f_p):,.2f}" if f_p else ""
            return {
                "bias": "BULLISH",
                "badge": "🚀 BEAR TRAP / SHORT SQUEEZE",
                "tag": "ASK SPOOF (L3)",
                "headline": f"Fake Asks Pulled{p_txt} (L3 Negates L2 Wall)",
                "meaning": (
                    f"A large resting sell wall vanished as spot approached{p_txt}. "
                    f"Bluffing short sellers pulled their orders, removing overhead resistance."
                ),
                "decision": (
                    "FAVOR LONGS / CALLS. The overhead ceiling was an illusion. Expect accelerated upward "
                    "breakout as trapped shorts are forced to cover."
                ),
            }

        # L3 Net Distribution Override:
        # If L3 50-depth OBI is heavily negative (<= -0.30), a local 5-depth bid wall is fragile bait.
        if has_resting_wall and wall_side == "BID" and obi_50 <= -0.30:
            return {
                "bias": "CAUTION_BEAR",
                "badge": "⚠️ FRAGILE BID WALL / TRAP",
                "tag": f"WALL BID ({wall_ratio}x) + L3 NET SELL",
                "headline": f"Resting Buy Floor @ ₹{wall_price:,.2f} under Heavy Supply (OBI-50: {obi_50:+.2f})",
                "meaning": (
                    f"Substantial bids clustered at ₹{wall_price:,.2f}, BUT broad 50-level book is overwhelmingly "
                    f"dominated by sellers (OBI-50: {obi_50:+.2f}). High risk of bid wall collapse."
                ),
                "decision": (
                    "AVOID LONGS: Isolated bid floor will likely be overwhelmed by persistent institutional ask distribution. "
                    "Watch for breakdown continuation."
                ),
            }

        # L3 Net Accumulation Override:
        # Symmetric check: if L3 50-depth OBI is heavily positive (>= +0.30), a local 5-depth ask wall is squeeze fuel.
        if has_resting_wall and wall_side == "ASK" and obi_50 >= 0.30:
            return {
                "bias": "BULLISH",
                "badge": "⚠️ FRAGILE ASK WALL / SQUEEZE",
                "tag": f"WALL ASK ({wall_ratio}x) + L3 NET BUY",
                "headline": f"Overhead Sell Wall @ ₹{wall_price:,.2f} under Heavy Demand (OBI-50: {obi_50:+.2f})",
                "meaning": (
                    f"Substantial offers clustered at ₹{wall_price:,.2f}, BUT broad 50-level book is overwhelmingly "
                    f"dominated by buyers (OBI-50: {obi_50:+.2f}). High probability of wall sweep / short squeeze."
                ),
                "decision": (
                    "DO NOT SHORT: Overhead supply is likely passive absorption fuel against strong buyer flow. "
                    "Watch for breakout above this level."
                ),
            }

    # 1. Wall presence with OBI Consistency Check
    if has_resting_wall and wall_price:
        if wall_side == "BID":
            # Conflict Check: If L2 overall OBI is negative (<= -0.15), Asks outweigh Bids despite the local cluster
            if obi <= -0.15:
                return {
                    "bias": "CAUTION_BEAR",
                    "badge": "⚠️ FRAGILE BID WALL / TRAP",
                    "tag": f"WALL BID ({wall_ratio}x) + SUPPLY OVERHANG",
                    "headline": f"Isolated Buy Floor @ ₹{wall_price:,.2f} under Heavy Supply ({obi * 100:+.1f}% OBI)",
                    "meaning": (
                        f"Limit bids clustered at ₹{wall_price:,.2f}, BUT overall order book imbalance is negative "
                        f"({obi * 100:+.1f}%). High risk of absorption failure against broad selling volume."
                    ),
                    "decision": (
                        "AVOID CALLS / WATCH FOR BREAKDOWN: Do not buy into an isolated bid wall against broad supply overhang. "
                        "If price breaches this floor, expect rapid downward cascade."
                    ),
                }
            _obi_dir_lbl = (
                "positive" if obi > 0.01 else ("slightly negative" if obi < -0.01 else "balanced")
            )
            return {
                "bias": "BULLISH",
                "badge": "🛡️ BULLISH DEMAND FLOOR",
                "tag": f"WALL BID ({wall_ratio}x)",
                "headline": f"Resting Buy Floor @ ₹{wall_price:,.2f} ({wall_ratio}x depth)",
                "meaning": (
                    f"Substantial institutional limit bids clustered at ₹{wall_price:,.2f} absorbing sell volume. "
                    f"OBI is {_obi_dir_lbl} at {obi * 100:+.1f}%."
                ),
                "decision": (
                    f"FAVOR CALLS / LONGS: Dips toward ₹{wall_price:,.2f} are high-probability bounce zones. "
                    f"Anchor Invalidation Stop-Loss immediately below this floor."
                ),
            }
        elif wall_side == "ASK":
            # Conflict Check: If L2 overall OBI is positive (>= +0.15), Bids outweigh Asks despite the local cluster
            if obi >= 0.15:
                return {
                    "bias": "BULLISH",
                    "badge": "⚠️ FRAGILE ASK WALL / SQUEEZE",
                    "tag": f"WALL ASK ({wall_ratio}x) + DEMAND SURGE",
                    "headline": f"Isolated Sell Wall @ ₹{wall_price:,.2f} under Heavy Demand ({obi * 100:+.1f}% OBI)",
                    "meaning": (
                        f"Limit offers clustered at ₹{wall_price:,.2f}, BUT overall order book imbalance is positive "
                        f"({obi * 100:+.1f}%). High risk of ask blowout / short squeeze."
                    ),
                    "decision": (
                        "DO NOT SHORT: Overhead wall is vulnerable to upside squeeze against aggressive buying. "
                        "Wait for genuine ceiling or trade the breakout."
                    ),
                }
            _ask_obi_lbl = (
                "negative" if obi < -0.01 else ("slightly positive" if obi > 0.01 else "balanced")
            )
            return {
                "bias": "BEARISH",
                "badge": "🏰 BEARISH SUPPLY CEILING",
                "tag": f"WALL ASK ({wall_ratio}x)",
                "headline": f"Resting Sell Wall @ ₹{wall_price:,.2f} ({wall_ratio}x depth)",
                "meaning": (
                    f"Heavy institutional limit sell orders clustered at ₹{wall_price:,.2f} capping upside. "
                    f"OBI skew is {_ask_obi_lbl} at {obi * 100:+.1f}%."
                ),
                "decision": (
                    f"FAVOR PUTS / SHORTS: Take profit on longs. Do not chase breakouts directly into ₹{wall_price:,.2f} "
                    f"without confirmed absorption."
                ),
            }

    # 2. Iceberg absorption
    if iceberg_detected:
        if iceberg_side == "BUY":
            return {
                "bias": "BULLISH",
                "badge": "🧊 STEALTH BUY ABSORPTION",
                "tag": "ICEBERG BUY",
                "headline": "Hidden Institutional Accumulation Detected",
                "meaning": "Traded market volume on the bid tick significantly exceeds visible book depth. Large passive buyers absorbing liquidity.",
                "decision": "FAVOR LONGS: Follow smart money accumulation. Tighten SL as price gathers upward momentum.",
            }
        elif iceberg_side == "SELL":
            return {
                "bias": "BEARISH",
                "badge": "🧊 STEALTH SELL DISTRIBUTION",
                "tag": "ICEBERG SELL",
                "headline": "Hidden Institutional Distribution Detected",
                "meaning": "Large hidden sell orders are passively liquidating into market buy orders without displaying in the top book.",
                "decision": "FAVOR SHORTS / PROTECT LONGS: Prepare for rapid downside once aggressive buying halts.",
            }

    # 3. Spread shock / Illiquidity friction
    if spread_bps > 5.0:
        return {
            "bias": "CAUTION",
            "badge": "⚠️ SPREAD FRICTION SHOCK",
            "tag": f"SPREAD {spread_bps:.1f} bps",
            "headline": f"Wide Spread ({spread_bps:.1f} bps) — Liquidity Vacuum",
            "meaning": "Market makers have pulled bid/ask quotes, resulting in high slippage costs for aggressive market orders.",
            "decision": "AVOID MARKET ORDERS: High slippage friction. Use strictly limit orders or wait for spread contraction.",
        }

    # 4. Pure OBI & Micro-Price Skew
    if obi >= 0.40:
        return {
            "bias": "BULLISH",
            "badge": "🟢 AGGRESSIVE BUY PRESSURE",
            "tag": f"OBI {obi * 100:+.0f}%",
            "headline": f"Buyers Stacking Bids ({obi * 100:+.1f}% OBI, Micro-Skew {micro_skew_bps:+.1f} bps)",
            "meaning": (
                f"Bids heavily dominate asks across top 5 depth levels. "
                f"Micro-price is pulling {micro_skew_bps:+.1f} bps above LTP, signaling imminent ask lift."
            ),
            "decision": "FAVOR LONGS / MOMENTUM: Breakout probability is elevated. Trail stops tightly below VWAP.",
        }
    elif obi <= -0.40:
        return {
            "bias": "BEARISH",
            "badge": "🔴 AGGRESSIVE SELL PRESSURE",
            "tag": f"OBI {obi * 100:+.0f}%",
            "headline": f"Heavy Supply Overhang ({obi * 100:+.1f}% OBI, Micro-Skew {micro_skew_bps:+.1f} bps)",
            "meaning": (
                f"Offers heavily dominate bids across top 5 depth levels. "
                f"Micro-price is pulling {micro_skew_bps:+.1f} bps below LTP, signaling downward pressure."
            ),
            "decision": "FAVOR SHORTS / EXIT LONGS: Selling pressure is persistent. Look for breakdown continuation.",
        }
    elif obi >= 0.15:
        return {
            "bias": "BULLISH",
            "badge": "🟢 MILD BUY ACCUMULATION",
            "tag": f"OBI {obi * 100:+.0f}%",
            "headline": f"Mild Buyer Dominance ({obi * 100:+.1f}% OBI)",
            "meaning": "Bids moderately exceed asks; order flow leans positive with standard spread stability.",
            "decision": "BULLISH TILT: Support holding well; look for long pullbacks to key levels.",
        }
    elif obi <= -0.15:
        return {
            "bias": "BEARISH",
            "badge": "🔴 MILD SELL DISTRIBUTION",
            "tag": f"OBI {obi * 100:+.0f}%",
            "headline": f"Mild Supply Tilt ({obi * 100:+.1f}% OBI)",
            "meaning": "Asks moderately exceed bids; upside moves are meeting resting limit resistance.",
            "decision": "BEARISH TILT: Resistance active; favor selling on rallies or waiting for clarity.",
        }

    # 5. Equilibrium
    return {
        "bias": "NEUTRAL",
        "badge": "⚖️ BALANCED AUCTION",
        "tag": "EQUILIBRIUM",
        "headline": "Two-Sided Symmetric Order Book",
        "meaning": "Bids and asks are evenly matched with minimal depth skew. Market is in balanced price discovery.",
        "decision": "TRADE PRICE ACTION: No order book distortion detected. Rely on standard VWAP and technical levels.",
    }


def get_universe_depth_radar(
    segment: str = "ALL",
    query: Optional[str] = None,
    limit: int = 60,
    allow_rest_fallback: bool = False,
    *,
    _skip_swr: bool = False,
) -> list[dict[str, Any]]:
    """
    Main aggregator returning rich L2 Depth Radar metrics across curated market symbols.
    """
    now_wall = time.time()
    norm_seg = (segment or "ALL").upper().strip()
    norm_query = (query or "").upper().strip()
    base_limit = max(100, int(limit))
    cache_key = f"{norm_seg}_{norm_query}_{base_limit}_{allow_rest_fallback}"
    row_slice = max(10, int(limit))

    if not _skip_swr:
        swr_rows: Optional[list[dict[str, Any]]] = None
        with _RADAR_CACHE_LOCK:
            if cache_key in _RADAR_CACHE:
                ts, cached_rows = _RADAR_CACHE[cache_key]
                age = now_wall - ts
                if cached_rows and age < _RADAR_CACHE_TTL:
                    _RADAR_CACHE.move_to_end(cache_key)
                    return cached_rows[:row_slice]
                if (
                    cached_rows
                    and age < _RADAR_HARD_TTL
                    and not os.environ.get("CHANAKYA_TESTING")
                    and "PYTEST_CURRENT_TEST" not in os.environ
                ):
                    _RADAR_CACHE.move_to_end(cache_key)
                    swr_rows = cached_rows
        if swr_rows is not None:
            with _BG_RADAR_LOCK:
                spawn = cache_key not in _BG_RADAR_REFRESH_KEYS
                if spawn:
                    _BG_RADAR_REFRESH_KEYS.add(cache_key)
            if spawn:

                def _bg_refresh_radar() -> None:
                    try:
                        get_universe_depth_radar(
                            segment=segment,
                            query=query,
                            limit=base_limit,
                            allow_rest_fallback=allow_rest_fallback,
                            _skip_swr=True,
                        )
                    except Exception as exc_bg:
                        logger.debug(f"[universe_depth_radar] SWR refresh error: {exc_bg}")
                    finally:
                        with _BG_RADAR_LOCK:
                            _BG_RADAR_REFRESH_KEYS.discard(cache_key)

                from engine.shared_executors import get_scan_executor

                get_scan_executor().submit(_bg_refresh_radar)
            return swr_rows[:row_slice]

    # 1. Resolve candidate symbols
    candidates: list[tuple[str, str]] = []  # (symbol, segment_tag)

    from config.discovery_policy import allows_context_symbol, get_discovery_policy

    policy = get_discovery_policy()

    try:
        from market.calendar import is_market_open

        mcx_open = is_market_open("MCX")
        nse_open = is_market_open("NSE")
    except Exception:
        mcx_open = True
        nse_open = True

    is_evening_session = bool(mcx_open and not nse_open)

    # In evening session or when explicitly requested, prioritize MCX Commodities and CDS Currencies
    if is_evening_session:
        # ── Evening Session (15:30 - 23:30 IST): Active MCX Commodities & CDS Currencies ────
        if norm_seg in ("ALL", "COMMODITIES", "COMMODITY", "MCX"):
            for sym in _get_active_commodity_symbols():
                candidates.append((sym, "COMMODITY_MCX"))

        if norm_seg in ("ALL", "CURRENCY", "CURRENCIES", "CDS"):
            for sym in _get_active_currency_symbols():
                candidates.append((sym, "CURRENCY_CDS"))

        if norm_seg in ("ALL", "ACTIVE_RADAR", "ALERTS"):
            for sym in _get_active_radar_symbols():
                if not any(c[0] == sym for c in candidates):
                    candidates.append((sym, "ACTIVE_RADAR"))

        # In evening, include daytime equities/indices for ALL or when specifically selected
        if norm_seg in ("ALL", "INDICES"):
            from market.fyers_tbt_manager import resolve_tradable_tbt_symbol
            from engine.index_flow_proxy import resolve_front_month_index_future

            for sym in CORE_INDICES:
                fut_sym = (
                    resolve_tradable_tbt_symbol(sym) or resolve_front_month_index_future(sym) or sym
                )
                if not any(c[0] == fut_sym for c in candidates):
                    candidates.append((fut_sym, "INDEX_FUT"))

        if norm_seg in ("ALL", "STOCK_FNO", "STOCKS"):
            for sym in _get_active_fno_stock_symbols():
                if not any(c[0] == sym for c in candidates):
                    candidates.append((sym, "STOCK_FNO"))

    else:
        # ── Daytime Session (09:15 - 15:30 IST): Full Indian Market Universe ───────────────
        if norm_seg in ("BSE", "BFO"):
            from engine.index_flow_proxy import resolve_front_month_index_future

            for sym in ("SENSEX", "BANKEX"):
                fut_sym = resolve_front_month_index_future(sym) or f"BSE:{sym}-INDEX"
                if not any(c[0] == fut_sym for c in candidates):
                    candidates.append((fut_sym, "BSE_BFO_L2"))

        if norm_seg in ("ALL", "FNO", "INDICES"):
            from market.fyers_tbt_manager import resolve_tradable_tbt_symbol
            from engine.index_flow_proxy import resolve_front_month_index_future

            for sym in CORE_INDICES:
                fut_sym = (
                    resolve_tradable_tbt_symbol(sym) or resolve_front_month_index_future(sym) or sym
                )
                candidates.append((fut_sym, "INDEX_FUT"))

        if norm_seg in ("STOCK_FNO", "STOCKS") or (
            norm_seg == "ALL" and (not policy.index_gg4_desk or bool(query))
        ):
            for sym in _get_active_fno_stock_symbols():
                candidates.append((sym, "STOCK_FNO"))

        if norm_seg in ("ALL", "ACTIVE_RADAR", "ALERTS"):
            for sym in _get_active_radar_symbols():
                if not any(c[0] == sym for c in candidates):
                    candidates.append((sym, "ACTIVE_RADAR"))

        if norm_seg in ("ALL", "COMMODITIES", "COMMODITY", "MCX"):
            for sym in _get_active_commodity_symbols():
                if not any(c[0] == sym for c in candidates):
                    candidates.append((sym, "COMMODITY_MCX"))

        if norm_seg in ("ALL", "CURRENCY", "CURRENCIES", "CDS"):
            for sym in _get_active_currency_symbols():
                if not any(c[0] == sym for c in candidates):
                    candidates.append((sym, "CURRENCY_CDS"))

    # Also check active Fyers TBT slots during daytime to include live ATM strikes
    # (Never leak NSE TBT slots into explicit BSE/BFO, STOCKS, MCX, or CDS filters.)
    if nse_open and norm_seg in (
        "ALL",
        "FNO",
        "INDICES",
        "ACTIVE_RADAR",
        "ALERTS",
        "TBT",
        "BSE",
        "BFO",
    ):
        try:
            from config.runtime_profile import get_process_role
            from market.fyers_tbt_manager import fyers_tbt_manager

            active_status = None
            if get_process_role() == "control":
                from engine.compute_telemetry import get_bridged_tbt_status

                active_status = get_bridged_tbt_status()
            if active_status is None:
                active_status = fyers_tbt_manager.get_active_slots_status()
            slots_list = (
                active_status.get("slots", [])
                if isinstance(active_status, dict)
                else (active_status or [])
            )
            for slot in slots_list:
                sym = slot.get("symbol")
                if not sym:
                    continue
                if norm_seg in ("BSE", "BFO") and not str(sym).upper().startswith(("BSE:", "BFO:")):
                    continue
                if not any(c[0] == sym for c in candidates):
                    role = slot.get("role", "TBT_STREAM")
                    tag = "ACTIVE_TBT" if role != "PRIMARY_CORE" else "INDEX_CORE"
                    candidates.append((sym, tag))
        except Exception as e_tbt:
            logger.debug(f"[universe_depth_radar] TBT slot lookup: {e_tbt}")

    # Apply symbol search query filter if provided
    if query:
        q_upper = query.upper().strip()
        if q_upper == "TATAMOTORS":
            q_upper = "TMPV"
        candidates = [c for c in candidates if q_upper in c[0].upper()]

    candidates = candidates[:base_limit]

    is_testing_env = bool(
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )

    # Auto-subscribe candidates to WebSocket data socket asynchronously so HTTP polls never stall
    try:
        from market.websocket import ws_manager

        if ws_manager.connected:
            unsubbed = [
                c[0] for c in candidates if c[0] not in getattr(ws_manager, "_subscribed", set())
            ]
            if unsubbed:
                if is_testing_env:
                    ws_manager.subscribe(unsubbed[:base_limit])
                else:
                    _schedule_ws_subscribe_async(unsubbed[:base_limit])
    except Exception as e_sub:
        logger.debug(f"[universe_depth_radar] Auto-subscribe error: {e_sub}")

    # Auto-subscribe eligible candidate futures/equities to Fyers TBT Scout pool ONLY when free slots remain
    # (Skip on control plane where WS/TBT ownership is delegated to compute worker.)
    if nse_open:
        global _last_radar_tbt_warm_ts
        now_tbt_w = time.time()
        try:
            from config.runtime_profile import is_broker_ws_delegated_to_compute

            _tbt_delegated = bool(is_broker_ws_delegated_to_compute())
        except Exception:
            _tbt_delegated = False
        if not _tbt_delegated and (now_tbt_w - _last_radar_tbt_warm_ts) >= 30.0:
            try:
                from market.fyers_tbt_manager import (
                    MAX_TBT_SYMBOLS,
                    fyers_tbt_manager,
                    is_tbt_eligible_symbol,
                )

                active_subscribed = set(getattr(fyers_tbt_manager, "_subscribed", set()))
                free_slots = max(0, MAX_TBT_SYMBOLS - len(active_subscribed))
                if free_slots > 0:
                    tbt_cand = [
                        c[0]
                        for c in candidates
                        if c[0] not in active_subscribed
                        and is_tbt_eligible_symbol(c[0])
                        and not c[0].startswith(("MCX:", "CDS:", "BSE:", "BFO:"))
                        and c[1] != "CURRENCY_CDS"
                        and (not policy.index_gg4_desk or allows_context_symbol(c[0]))
                    ]
                    if tbt_cand:
                        _last_radar_tbt_warm_ts = now_tbt_w
                        fyers_tbt_manager.subscribe(tbt_cand[:free_slots], async_sync=True)
            except Exception as e_tbt_sub:
                logger.debug(f"[universe_depth_radar] TBT auto-subscribe error: {e_tbt_sub}")

    # Bulk Quote Pre-Warming in RAM:
    # Instead of making N separate single-symbol REST calls, pre-warm missing candidate quotes
    # in ONE grouped bulk HTTP request leveraging Fyers Prime's 500,000 req/day bulk quota.
    try:
        from market.quotes import get_quote

        if candidates and not os.environ.get("CHANAKYA_TESTING"):
            get_quote(
                [c[0] for c in candidates[:base_limit]],
                ws_only=(not allow_rest_fallback),
                auto_subscribe=False,
            )
    except Exception as e_warm:
        logger.debug(f"[universe_depth_radar] Bulk quotes pre-warm: {e_warm}")

    from market.order_book import analyze_symbol_order_book

    # Broad multi-symbol universe sweeps strictly run on streaming ticks and TBT cache (zero REST depth calls).
    # REST depth fallback is permitted exclusively for targeted single-scrip lookups (len(candidates) <= 1)
    # to protect Fyers API from multi-symbol /depth bursts.
    effective_allow_rest = bool(allow_rest_fallback and len(candidates) <= 1)
    rest_warm_budget = [1] if effective_allow_rest else [0]
    rest_budget_lock = threading.Lock()

    def _process_candidate(cand: tuple[str, str], idx: int = 0) -> Optional[dict[str, Any]]:
        sym, seg_tag = cand
        try:
            # 1. Fast in-memory check (TBT stream, TBT cache, or broker depth cache)
            # Subscriptions are already batched asynchronously above; never emit N 1-by-1 subscribes.
            snap = analyze_symbol_order_book(sym, allow_rest_fallback=False)

            # 2. If depth is absent in RAM and single-scrip REST fallback is explicitly permitted
            if (
                effective_allow_rest
                and not snap.bids
                and not snap.asks
                and snap.total_bid_qty == 0
                and snap.total_ask_qty == 0
            ):
                should_warm = False
                with rest_budget_lock:
                    if rest_warm_budget[0] > 0:
                        rest_warm_budget[0] -= 1
                        should_warm = True
                if should_warm:
                    try:
                        snap = analyze_symbol_order_book(sym, allow_rest_fallback=True)
                    except Exception as e_warm:
                        logger.debug(
                            f"[universe_depth_radar] REST depth warming notice for {sym}: {e_warm}"
                        )

            bids = snap.bids or []
            asks = snap.asks or []
            ltp = round(float(snap.ltp or 0.0), 2)
            spread = float(snap.spread or 0.0)
            has_two_sided_book = bool(
                bids
                and asks
                and float(bids[0].get("price", 0.0)) > 0
                and float(asks[0].get("price", 0.0)) > 0
            )
            spread_bps = (
                round((spread / ltp * 10000), 1) if (ltp > 0 and has_two_sided_book) else None
            )
            spread_status = (
                "UNAVAILABLE"
                if spread_bps is None
                else ("TIGHT" if spread_bps <= 2.0 else "MODERATE" if spread_bps <= 5.0 else "WIDE")
            )

            tot_bid_qty = int(snap.total_bid_qty or 0)
            tot_ask_qty = int(snap.total_ask_qty or 0)
            bid_notional_cr = round((tot_bid_qty * ltp) / 10000000.0, 2)
            ask_notional_cr = round((tot_ask_qty * ltp) / 10000000.0, 2)
            notional_ratio = round(bid_notional_cr / max(0.01, ask_notional_cr), 2)

            obi = float(snap.obi_weighted if snap.obi_weighted is not None else (snap.obi_5 or 0.0))
            obi_pct = round(obi * 100.0, 1)

            # Micro price skew (strictly require two-sided book — never fabricate 1.0 qty / ltp)
            micro_price: Optional[float] = None
            micro_skew_bps: Optional[float] = None
            if has_two_sided_book and ltp > 0:
                best_bid_p = float(bids[0].get("price", 0.0))
                best_ask_p = float(asks[0].get("price", 0.0))
                best_bid_q = float(bids[0].get("quantity", bids[0].get("qty", 0)) or 0.0)
                best_ask_q = float(asks[0].get("quantity", asks[0].get("qty", 0)) or 0.0)
                if (best_bid_q + best_ask_q) > 0 and best_ask_p > 0 and best_bid_p > 0:
                    micro_price = round(
                        (best_bid_q * best_ask_p + best_ask_q * best_bid_p)
                        / (best_bid_q + best_ask_q),
                        2,
                    )
                    micro_skew_bps = round(((micro_price - ltp) / ltp * 10000), 1)

            # Resting wall
            has_wall = bool(getattr(snap, "has_resting_wall", False))
            wall_side = getattr(snap, "wall_side", None)
            wall_price = getattr(snap, "wall_price", None)
            wall_qty = int(getattr(snap, "wall_qty", 0) or 0)
            wall_ratio = float(getattr(snap, "wall_ratio", 1.0) or 1.0)

            # Iceberg
            iceberg_detected = bool(getattr(snap, "iceberg_detected", False))
            iceberg_side = getattr(snap, "iceberg_side", None)
            iceberg_price = getattr(snap, "iceberg_price", None)

            # Query Level-3 TBT order flow status only if fresh (ignore stale 120s+ TBT cache)
            tbt_depth = None
            try:
                from config.runtime_profile import get_process_role
                from market.fyers_tbt_manager import fyers_tbt_manager, is_fresh_tbt_depth

                cand_tbt = None
                if get_process_role() == "control":
                    from engine.compute_telemetry import get_bridged_tbt_depth

                    cand_tbt = get_bridged_tbt_depth(sym)
                if cand_tbt is None:
                    cand_tbt = fyers_tbt_manager.get_50_depth(sym)
                if cand_tbt and is_fresh_tbt_depth(cand_tbt):
                    tbt_depth = cand_tbt
            except Exception as e_tbt_lookup:
                logger.debug(f"[universe_depth_radar] TBT lookup notice for {sym}: {e_tbt_lookup}")

            is_open = (
                nse_open
                if seg_tag in ("INDEX_FUT", "STOCK_FNO", "INDEX_CORE", "ACTIVE_TBT", "BSE_BFO_L2")
                else mcx_open
            )
            provenance_val = getattr(snap, "provenance", "BROKER_L2")
            if not is_open:
                provenance_val = "EOD_SETTLEMENT"

            depth_tier = (
                "L3_50" if (tbt_depth is not None or len(bids) > 5 or len(asks) > 5) else "L2_5"
            )

            # Decision intel correlated with L3 TBT order flow (respecting session closed state)
            decision_intel = _build_l2_decision_intel(
                symbol=sym,
                ltp=ltp,
                obi=obi,
                spread_bps=float(spread_bps or 0.0),
                micro_skew_bps=float(micro_skew_bps or 0.0),
                has_resting_wall=has_wall,
                wall_side=wall_side,
                wall_price=wall_price,
                wall_ratio=wall_ratio,
                iceberg_detected=iceberg_detected,
                iceberg_side=iceberg_side,
                tbt_depth=tbt_depth,
                is_market_open=is_open,
                provenance=provenance_val,
                bid_notional_cr=bid_notional_cr,
                ask_notional_cr=ask_notional_cr,
            )

            # Top 5 bids & asks formatted for DepthLadderWidget compatibility
            formatted_bids = [
                {
                    "price": float(b.get("price", 0.0)),
                    "quantity": int(b.get("quantity", b.get("qty", 0))),
                    "orders": int(b.get("orders", b.get("ord", 1))),
                }
                for b in bids[:5]
            ]
            formatted_asks = [
                {
                    "price": float(a.get("price", 0.0)),
                    "quantity": int(a.get("quantity", a.get("qty", 0))),
                    "orders": int(a.get("orders", a.get("ord", 1))),
                }
                for a in asks[:5]
            ]

            return {
                "symbol": sym,
                "segment": seg_tag,
                "is_market_open": is_open,
                "depth_tier": depth_tier,
                "ltp": ltp,
                "spread": round(spread, 2),
                "spread_bps": spread_bps,
                "spread_status": spread_status,
                "total_bid_qty": tot_bid_qty,
                "total_ask_qty": tot_ask_qty,
                "bid_notional_cr": bid_notional_cr,
                "ask_notional_cr": ask_notional_cr,
                "notional_ratio": notional_ratio,
                "obi": obi,
                "obi_pct": obi_pct,
                "micro_price": micro_price,
                "micro_skew_bps": micro_skew_bps,
                "has_resting_wall": has_wall,
                "wall_side": wall_side,
                "wall_price": wall_price,
                "wall_qty": wall_qty,
                "wall_ratio": wall_ratio,
                "iceberg_detected": iceberg_detected,
                "iceberg_side": iceberg_side,
                "iceberg_price": iceberg_price,
                "decision_intel": decision_intel,
                "bids": formatted_bids,
                "asks": formatted_asks,
                "provenance": provenance_val,
                "updated_at": time.strftime("%H:%M:%S"),
            }
        except Exception as e_row:
            logger.debug(f"[universe_depth_radar] Error computing depth for {sym}: {e_row}")
            return None

    indexed_candidates = list(enumerate(candidates))

    def _worker(item: tuple[int, tuple[str, str]]) -> Optional[dict[str, Any]]:
        idx, cand = item
        return _process_candidate(cand, idx=idx)

    # All multi-symbol depth-radar sweeps are pure RAM lookups (effective_allow_rest is only True
    # for len(candidates) <= 1). Execute inline so _bg_refresh_radar() running inside CT-Scan
    # never self-deadlocks via nested get_scan_executor().map().
    computed = [_worker(item) for item in indexed_candidates]

    rows = [r for r in computed if r is not None]

    if rows:
        _radar_ttl_cache.set(cache_key, rows)

    return rows[:row_slice]
