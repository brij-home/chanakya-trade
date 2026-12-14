"""
market/order_book.py
────────────────────
Real-Time Order Book Imbalance (OBI) & Market Microstructure Analytics.

Computes:
  1. Multi-Level Order Book Imbalance (OBI):
     OBI_N = (Sum(Bid_Qty) - Sum(Ask_Qty)) / (Sum(Bid_Qty) + Sum(Ask_Qty))
     Normalized from -1.0 (100% Ask Wall / Heavy Supply) to +1.0 (100% Bid Wall / Heavy Demand).
  2. Distance-Weighted OBI:
     Assigns exponential decay weights to levels closer to the inside spread to avoid spoofing tricks
     at outer levels.
  3. Iceberg / Hidden Order Detection:
     Compares traded volume at specific price levels against visible book quantity.
     If Traded_Volume >> Displayed_Depth_Quantity, an institutional execution algo is passively absorbing orders.
  4. Bid-Ask Spread Dynamics:
     Flags Spread Expansion Shock when spread widens beyond 3x normal, signalling market makers withdrawing quotes.
"""

from __future__ import annotations

import logging
import threading
import time


logger = logging.getLogger("market.order_book")

from market.instruments import canonical_symbol
from market.single_flight_cache import BoundedTTLCache

_DEPTH_BOOKS: dict[str, BisectDepthBook] = {}
_DEPTH_LOCK = threading.Lock()
_fut_proxy_ttl_cache: BoundedTTLCache[str, str] = BoundedTTLCache(
    ttl_seconds=60.0,
    max_size=32,
    name="orderbook_fut_proxy",
)
_INDEX_FUT_PROXY_CACHE = _fut_proxy_ttl_cache._store
_BSE_PROXY_INDEX_ROOTS = frozenset({"SENSEX", "BANKEX", "BSESN"})
_NSE_PROXY_INDEX_ROOTS = frozenset({"NIFTY", "BANKNIFTY", "MIDCPNIFTY", "FINNIFTY"})


def _resolve_index_fut_proxy_unlocked(canonical: str) -> str:
    """Resolve an index's near-month future outside _DEPTH_LOCK so streaming workers never stall."""
    cached_fut = _fut_proxy_ttl_cache.get(canonical)
    if cached_fut is not None:
        return cached_fut
    fut_name = ""
    if canonical in ("SENSEX", "BANKEX", "BSESN"):
        try:
            from engine.index_flow_proxy import resolve_front_month_index_future

            fut_name = str(resolve_front_month_index_future(canonical) or "")
        except Exception as e_fut_bse:
            logger.debug(f"[market.order_book] BSE/BFO fallback fut book suppressed: {e_fut_bse}")
    elif canonical in _NSE_PROXY_INDEX_ROOTS or canonical.endswith("INDEX"):
        try:
            from market.fyers_tbt_manager import resolve_tradable_tbt_symbol

            fut_name = str(resolve_tradable_tbt_symbol(canonical) or "")
        except Exception as e_fut_sample:
            logger.debug(f"[market.order_book] Fallback fut book suppressed: {e_fut_sample}")
    fut_clean = canonical_symbol(fut_name) if fut_name else ""
    if fut_clean == canonical:
        fut_clean = ""
    ttl_sec = 60.0 if fut_clean else 5.0
    _fut_proxy_ttl_cache.set(canonical, fut_clean, timestamp=time.time() - (60.0 - ttl_sec))
    return fut_clean


def get_depth_book(symbol: str, max_depth: int = 50) -> BisectDepthBook:
    """
    Retrieve or initialize the high-frequency in-memory BisectDepthBook for a symbol.
    Maintains L2/L3 order book state streamed directly via WebSocket feeds.
    """
    canonical = canonical_symbol(str(symbol))
    with _DEPTH_LOCK:
        if canonical not in _DEPTH_BOOKS:
            book_inst = BisectDepthBook(max_depth=max_depth)
            book_inst.symbol = canonical
            _DEPTH_BOOKS[canonical] = book_inst
        book = _DEPTH_BOOKS[canonical]
        needs_proxy = book.total_bid_qty == 0 and book.total_ask_qty == 0
    # Benchmark Spot Indices (-INDEX) lack exchange order books; link to near-month futures
    # outside _DEPTH_LOCK so contract-master/SQLite lookups never freeze WS/TBT threads.
    if needs_proxy and (
        canonical in _BSE_PROXY_INDEX_ROOTS
        or canonical in _NSE_PROXY_INDEX_ROOTS
        or canonical.endswith("INDEX")
    ):
        fut_clean = _resolve_index_fut_proxy_unlocked(canonical)
        if fut_clean:
            with _DEPTH_LOCK:
                fut_book = _DEPTH_BOOKS.get(fut_clean)
                if fut_book is not None and (
                    fut_book.total_bid_qty > 0 or fut_book.total_ask_qty > 0
                ):
                    return fut_book
    return book


def clear_depth_books() -> int:
    """Clear all registered in-memory depth books (primarily for test isolation)."""
    cleared = _fut_proxy_ttl_cache.clear()
    with _DEPTH_LOCK:
        cleared += len(_DEPTH_BOOKS)
        _DEPTH_BOOKS.clear()
    return cleared


def reset_all() -> int:
    """Uniform SSOT cache reset hook for tests and memory guard."""
    return clear_depth_books()


try:
    from engine.memory_guard import register_trim_callback as _register_trim_callback

    _register_trim_callback(clear_depth_books)
except Exception as exc:
    logger.debug("OrderBook memory_guard registration skipped: %s", exc)


from market.order_book_analytics import (
    analyze_symbol_order_book,
    compute_order_book_metrics,
    fetch_order_book_metrics,
    resolve_option_greeks,
)
from market.order_book_depth import (
    BisectDepthBook,
    DepthLevel,
    OrderBookSnapshot,
    validate_hawkes_params,
)

__all__ = [
    "BisectDepthBook",
    "DepthLevel",
    "OrderBookSnapshot",
    "_DEPTH_BOOKS",
    "_DEPTH_LOCK",
    "_fut_proxy_ttl_cache",
    "_resolve_index_fut_proxy_unlocked",
    "analyze_symbol_order_book",
    "clear_depth_books",
    "compute_order_book_metrics",
    "fetch_order_book_metrics",
    "get_depth_book",
    "reset_all",
    "resolve_option_greeks",
    "validate_hawkes_params",
]
