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

from collections import deque
import bisect
from dataclasses import asdict, dataclass, field
from datetime import datetime
import logging
import math
import threading
import time
from typing import Any, Optional, Union

from engine.ring_buffer import RollingTickBuffer

logger = logging.getLogger("market.order_book")

from config.constants import IST
from market.instruments import canonical_symbol

_DEPTH_BOOKS: dict[str, BisectDepthBook] = {}
_DEPTH_LOCK = threading.Lock()
_INDEX_FUT_PROXY_CACHE: dict[str, tuple[float, str]] = {}
_BSE_PROXY_INDEX_ROOTS = frozenset({"SENSEX", "BANKEX", "BSESN"})
_NSE_PROXY_INDEX_ROOTS = frozenset({"NIFTY", "BANKNIFTY", "MIDCPNIFTY", "FINNIFTY"})


def _resolve_index_fut_proxy_unlocked(canonical: str) -> str:
    """Resolve an index's near-month future outside _DEPTH_LOCK so streaming workers never stall."""
    now_m = time.monotonic()
    cached = _INDEX_FUT_PROXY_CACHE.get(canonical)
    if cached is not None:
        ttl = 60.0 if cached[1] else 5.0
        if (now_m - cached[0]) < ttl:
            return cached[1]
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
    _INDEX_FUT_PROXY_CACHE[canonical] = (now_m, fut_clean)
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


def clear_depth_books() -> None:
    """Clear all registered in-memory depth books (primarily for test isolation)."""
    with _DEPTH_LOCK:
        _DEPTH_BOOKS.clear()
        _INDEX_FUT_PROXY_CACHE.clear()


@dataclass
class DepthLevel:
    price: float
    quantity: int
    orders: int = 1

    @property
    def qty(self) -> int:
        return self.quantity


def validate_hawkes_params(
    mu: float,
    alpha: float,
    beta: float,
    *,
    clamp: bool = True,
) -> tuple[float, float, float]:
    """Validate self-exciting Hawkes parameters and enforce stationarity (alpha / beta < 1)."""
    mu_v = float(mu)
    alpha_v = float(alpha)
    beta_v = float(beta)
    if mu_v <= 0.0:
        raise ValueError(f"Hawkes baseline intensity mu must be > 0 (got {mu_v})")
    if beta_v <= 0.0:
        raise ValueError(f"Hawkes decay rate beta must be > 0 (got {beta_v})")
    if alpha_v < 0.0:
        raise ValueError(f"Hawkes excitation alpha must be >= 0 (got {alpha_v})")
    if alpha_v >= beta_v:
        if not clamp:
            raise ValueError(
                f"Non-stationary Hawkes parameters: branching ratio alpha/beta={alpha_v / beta_v:.4f} >= 1.0"
            )
        alpha_v = round(0.98 * beta_v, 6)
    return mu_v, alpha_v, beta_v


class BisectDepthBook:
    """
    High-frequency L3 (up to 50 levels) depth book utilizing binary search insertion.

    Invariants:
      1. Bids maintained in strictly descending price order (index 0 = best bid).
      2. Asks maintained in strictly ascending price order (index 0 = best ask).
      3. Quantity <= 0 deletes the level in O(log K).
      4. Incremental running totals for total_bid_qty and total_ask_qty in O(1).
      5. Bounded capacity: keeps at most max_depth (e.g. 50) levels per side.
      6. Integrated RollingTickBuffer for O(1) online rolling VWAP & tick volatility.
    """

    def __init__(
        self,
        max_depth: int = 50,
        tick_buffer_capacity: int = 1000,
        *,
        hawkes_mu: float = 0.25,
        hawkes_alpha: float = 0.60,
        hawkes_beta: float = 1.00,
        hawkes_surge_threshold: float = 2.25,
        clamp_hawkes: bool = True,
    ) -> None:
        self.max_depth = int(max_depth)
        self._lock = threading.RLock()
        # Bids stored as (-price, price, quantity, orders) so bisect_left sorts highest price first
        self._bids: list[tuple[float, float, int, int]] = []
        # Asks stored as (price, quantity, orders) so bisect_left sorts lowest price first
        self._asks: list[tuple[float, int, int]] = []
        self._total_bid_qty = 0
        self._total_ask_qty = 0
        self._tick_buffer = RollingTickBuffer(capacity=tick_buffer_capacity)
        # Dynamic Cont-Kukanov-Stoikov OFI & O(1) recursive self-exciting Hawkes kernel state
        self._prev_top: Optional[tuple[float, int, float, int]] = None
        self._ofi_window: deque[float] = deque(maxlen=60)
        self._top_depth_window: deque[float] = deque(maxlen=60)
        mu_v, alpha_v, beta_v = validate_hawkes_params(
            hawkes_mu, hawkes_alpha, hawkes_beta, clamp=clamp_hawkes
        )
        self._hawkes_mu: float = mu_v
        self._hawkes_alpha: float = alpha_v
        self._hawkes_beta: float = beta_v
        self._hawkes_branching_ratio: float = alpha_v / beta_v
        self._hawkes_surge_threshold: float = max(1.05, float(hawkes_surge_threshold))
        self._hawkes_r_buy: float = 0.0
        self._hawkes_r_sell: float = 0.0
        self._hawkes_buy: float = 0.0
        self._hawkes_sell: float = 0.0
        self._hawkes_last_ts: Optional[float] = None
        self._hawkes_wall_clock: bool = False
        self._hawkes_peak_surge: float = 1.0
        self._hawkes_peak_side: str = "NONE"
        self._hawkes_peak_price: float = 0.0
        self._hawkes_trough_price: float = 0.0
        self._last_ofi_raw: float = 0.0

    def update_level(self, side: str, price: float, quantity: int, orders: int = 1) -> None:
        """Update or remove a price level in O(log K) + bounded O(K) where K <= 50."""
        with self._lock:
            p = float(price)
            q = int(quantity)
            o = int(orders)
            if p <= 0:
                return

            is_bid = str(side).upper() in ("BUY", "BID", "1")

            if is_bid:
                # Evict crossed ask levels so incremental L1 updates cannot invert best_bid >= best_ask
                while self._asks and self._asks[0][0] <= p:
                    evicted_ask = self._asks.pop(0)
                    self._total_ask_qty = max(0, self._total_ask_qty - evicted_ask[1])
                key = -p
                idx = bisect.bisect_left(self._bids, (key, p, -1, -1))
                if idx < len(self._bids) and self._bids[idx][1] == p:
                    old_q = self._bids[idx][2]
                    self._total_bid_qty -= old_q
                    if q <= 0:
                        del self._bids[idx]
                    else:
                        self._bids[idx] = (key, p, q, o)
                        self._total_bid_qty += q
                elif q > 0:
                    self._bids.insert(idx, (key, p, q, o))
                    self._total_bid_qty += q
                    if len(self._bids) > self.max_depth:
                        evicted = self._bids.pop()
                        self._total_bid_qty -= evicted[2]
            else:
                # Evict crossed bid levels so incremental L1 updates cannot invert best_bid >= best_ask
                while self._bids and self._bids[0][1] >= p:
                    evicted_bid = self._bids.pop(0)
                    self._total_bid_qty = max(0, self._total_bid_qty - evicted_bid[2])
                idx = bisect.bisect_left(self._asks, (p, -1, -1))
                if idx < len(self._asks) and self._asks[idx][0] == p:
                    old_q = self._asks[idx][1]
                    self._total_ask_qty -= old_q
                    if q <= 0:
                        del self._asks[idx]
                    else:
                        self._asks[idx] = (p, q, o)
                        self._total_ask_qty += q
                elif q > 0:
                    self._asks.insert(idx, (p, q, o))
                    self._total_ask_qty += q
                    if len(self._asks) > self.max_depth:
                        evicted = self._asks.pop()
                        self._total_ask_qty -= evicted[1]

    def clear_levels(self) -> None:
        """Clear bid/ask depth levels while preserving accumulated rolling tick buffer."""
        with self._lock:
            self._bids.clear()
            self._asks.clear()
            self._total_bid_qty = 0
            self._total_ask_qty = 0

    def batch_update(
        self,
        bids: list[dict[str, Any]],
        asks: list[dict[str, Any]],
        *,
        timestamp: Optional[float] = None,
    ) -> None:
        """Atomically batch update depth levels without wiping accumulated rolling tick stats."""
        with self._lock:
            prev_top = (
                (self._bids[0][1], self._bids[0][2], self._asks[0][0], self._asks[0][1])
                if (self._bids and self._asks)
                else self._prev_top
            )
            self.clear_levels()
            for b in bids:
                p = float(b.get("price") or b.get("bp") or 0.0)
                q = int(b.get("quantity") or b.get("qty") or b.get("bq") or b.get("volume") or 0)
                o = int(b.get("orders") or b.get("ord") or b.get("bno") or 1)
                if p > 0 and q > 0:
                    self.update_level("BUY", p, q, o)
            for a in asks:
                p = float(a.get("price") or a.get("sp") or 0.0)
                q = int(a.get("quantity") or a.get("qty") or a.get("sq") or a.get("volume") or 0)
                o = int(a.get("orders") or a.get("ord") or a.get("sno") or 1)
                if p > 0 and q > 0:
                    self.update_level("SELL", p, q, o)
            self._record_ofi_transition(prev_top=prev_top, timestamp=timestamp)

    def _record_ofi_transition(
        self,
        *,
        prev_top: Optional[tuple[float, int, float, int]],
        timestamp: Optional[float] = None,
    ) -> None:
        """Compute Cont-Kukanov-Stoikov L1 OFI & Hawkes self-exciting arrival intensities."""
        if not self._bids or not self._asks:
            return
        bb, bq = self._bids[0][1], int(self._bids[0][2])
        ba, aq = self._asks[0][0], int(self._asks[0][1])
        cur_top = (bb, bq, ba, aq)
        top_depth = max(1.0, float(bq + aq) * 0.5)
        self._top_depth_window.append(top_depth)

        if prev_top is not None:
            p_bb, p_bq, p_ba, p_aq = prev_top
            if bb > p_bb:
                delta_b = float(bq)
            elif bb == p_bb:
                delta_b = float(bq - p_bq)
            else:
                delta_b = -float(p_bq)

            if ba > p_ba:
                delta_a = -float(p_aq)
            elif ba == p_ba:
                delta_a = float(aq - p_aq)
            else:
                delta_a = float(aq)

            ofi_raw = delta_b - delta_a
            self._last_ofi_raw = ofi_raw
            self._ofi_window.append(ofi_raw)

            now_ts = float(timestamp) if timestamp is not None else time.time()
            self._hawkes_wall_clock = timestamp is None
            if self._hawkes_last_ts is not None and now_ts >= self._hawkes_last_ts:
                dt = min(300.0, now_ts - self._hawkes_last_ts)
                decay = math.exp(-self._hawkes_beta * dt)
                self._hawkes_r_buy *= decay
                self._hawkes_r_sell *= decay
                self._hawkes_peak_surge = max(
                    1.0,
                    1.0
                    + (self._hawkes_peak_surge - 1.0) * math.exp(-0.05 * self._hawkes_beta * dt),
                )
            self._hawkes_last_ts = now_ts

            if ofi_raw > 0:
                self._hawkes_r_buy = min(100.0, self._hawkes_r_buy + 1.0)
            elif ofi_raw < 0:
                self._hawkes_r_sell = min(100.0, self._hawkes_r_sell + 1.0)

            self._hawkes_buy = self._hawkes_alpha * self._hawkes_r_buy
            self._hawkes_sell = self._hawkes_alpha * self._hawkes_r_sell

            cur_mid = (bb + ba) * 0.5
            lam_buy = self._hawkes_mu + self._hawkes_buy
            lam_sell = self._hawkes_mu + self._hawkes_sell
            surge_now = (lam_buy + lam_sell) / (2.0 * self._hawkes_mu)
            if surge_now >= self._hawkes_peak_surge:
                self._hawkes_peak_surge = surge_now
                self._hawkes_peak_side = "BUY" if lam_buy >= lam_sell else "SELL"
                if cur_mid > 0:
                    self._hawkes_peak_price = cur_mid
                    self._hawkes_trough_price = cur_mid
            elif cur_mid > 0:
                if self._hawkes_peak_price <= 0 or cur_mid > self._hawkes_peak_price:
                    self._hawkes_peak_price = cur_mid
                if self._hawkes_trough_price <= 0 or cur_mid < self._hawkes_trough_price:
                    self._hawkes_trough_price = cur_mid

        self._prev_top = cur_top

    def compute_ofi_metrics(self, as_of: Optional[float] = None) -> dict[str, Any]:
        """Return normalized multi-tick Cont-Kukanov-Stoikov OFI and O(1) Hawkes intensity metrics."""
        with self._lock:
            n_obs = len(self._ofi_window)
            if n_obs == 0:
                base_lam = round(self._hawkes_mu, 4)
                return {
                    "ofi_raw": 0.0,
                    "ofi_normalized": 0.0,
                    "hawkes_buy": 0.0,
                    "hawkes_sell": 0.0,
                    "hawkes_imbalance": 0.0,
                    "hawkes_lambda_buy": base_lam,
                    "hawkes_lambda_sell": base_lam,
                    "hawkes_surge_ratio": 1.0,
                    "hawkes_branching_ratio": round(self._hawkes_branching_ratio, 4),
                    "hawkes_ignition": False,
                    "hawkes_exhaustion_divergence": False,
                    "sample_count": 0,
                }
            # Exponentially decay recent OFI events across the window
            recent = list(self._ofi_window)[-15:]
            weights = [0.85 ** (len(recent) - 1 - i) for i in range(len(recent))]
            ew_ofi = sum(w * v for w, v in zip(weights, recent)) / max(1e-6, sum(weights))
            depths = sorted(self._top_depth_window)
            med_depth = depths[len(depths) // 2] if depths else 1.0
            ofi_norm = max(-1.0, min(1.0, ew_ofi / max(1.0, med_depth)))

            # Apply passive exponential decay on read
            dt_read = 0.0
            if self._hawkes_last_ts is not None:
                if as_of is not None:
                    dt_read = max(0.0, float(as_of) - self._hawkes_last_ts)
                elif self._hawkes_wall_clock:
                    dt_read = max(0.0, time.time() - self._hawkes_last_ts)
            read_decay = math.exp(-self._hawkes_beta * min(300.0, dt_read)) if dt_read > 0 else 1.0

            r_buy = self._hawkes_r_buy * read_decay
            r_sell = self._hawkes_r_sell * read_decay
            exc_buy = self._hawkes_alpha * r_buy
            exc_sell = self._hawkes_alpha * r_sell
            lam_buy = self._hawkes_mu + exc_buy
            lam_sell = self._hawkes_mu + exc_sell
            lam_total = lam_buy + lam_sell
            mu_total = 2.0 * self._hawkes_mu
            surge_ratio = lam_total / max(1e-9, mu_total)
            h_imb = ((lam_buy - lam_sell) / lam_total) if lam_total > 1e-9 else 0.0
            hawkes_ignition = bool(surge_ratio >= self._hawkes_surge_threshold)

            cur_mid = (
                (self._bids[0][1] + self._asks[0][0]) * 0.5 if (self._bids and self._asks) else 0.0
            )
            pressing_extreme = (
                self._hawkes_peak_side == "BUY" and cur_mid >= self._hawkes_peak_price > 0
            ) or (self._hawkes_peak_side == "SELL" and 0 < cur_mid <= self._hawkes_trough_price)
            hawkes_exhaustion_divergence = bool(
                self._hawkes_peak_surge >= self._hawkes_surge_threshold
                and surge_ratio <= 0.72 * self._hawkes_peak_surge
                and pressing_extreme
            )

            return {
                "ofi_raw": round(self._last_ofi_raw, 2),
                "ofi_normalized": round(ofi_norm, 4),
                "hawkes_buy": round(exc_buy, 4),
                "hawkes_sell": round(exc_sell, 4),
                "hawkes_imbalance": round(max(-1.0, min(1.0, h_imb)), 4),
                "hawkes_lambda_buy": round(lam_buy, 4),
                "hawkes_lambda_sell": round(lam_sell, 4),
                "hawkes_surge_ratio": round(surge_ratio, 4),
                "hawkes_branching_ratio": round(self._hawkes_branching_ratio, 4),
                "hawkes_ignition": hawkes_ignition,
                "hawkes_exhaustion_divergence": hawkes_exhaustion_divergence,
                "sample_count": n_obs,
            }

    @property
    def best_bid(self) -> float:
        with self._lock:
            return self._bids[0][1] if self._bids else 0.0

    @property
    def best_ask(self) -> float:
        with self._lock:
            return self._asks[0][0] if self._asks else 0.0

    @property
    def spread(self) -> float:
        with self._lock:
            if self._bids and self._asks:
                return max(0.0, self._asks[0][0] - self._bids[0][1])
            return 0.0

    @property
    def mid_price(self) -> float:
        """Arithmetic midpoint of best bid and best ask."""
        with self._lock:
            if self._bids and self._asks:
                return (self._bids[0][1] + self._asks[0][0]) / 2.0
            return self.best_bid or self.best_ask or 0.0

    @property
    def micro_price(self) -> float:
        """Volume-weighted micro-price based on top of book."""
        with self._lock:
            if not self._bids or not self._asks:
                return self.best_bid or self.best_ask or 0.0
            bb = self._bids[0][1]
            ba = self._asks[0][0]
            bq = self._bids[0][2]
            aq = self._asks[0][1]
            denom = bq + aq
            if denom <= 0:
                return (bb + ba) / 2.0
            return (bb * aq + ba * bq) / denom

    @property
    def total_bid_qty(self) -> int:
        with self._lock:
            return self._total_bid_qty

    @property
    def total_ask_qty(self) -> int:
        with self._lock:
            return self._total_ask_qty

    @property
    def bids(self) -> list[DepthLevel]:
        with self._lock:
            return [DepthLevel(price=b[1], quantity=b[2], orders=b[3]) for b in self._bids]

    @property
    def asks(self) -> list[DepthLevel]:
        with self._lock:
            return [DepthLevel(price=a[0], quantity=a[1], orders=a[2]) for a in self._asks]

    def obi(self, n: int = 5) -> float:
        """Calculate Order Book Imbalance across top N levels."""
        with self._lock:
            top_bids = self._bids[:n]
            top_asks = self._asks[:n]
            b_vol = sum(b[2] for b in top_bids)
            a_vol = sum(a[1] for a in top_asks)
            tot = b_vol + a_vol
            if tot <= 0:
                return 0.0
            return round((b_vol - a_vol) / tot, 4)

    def multi_layer_obi(self) -> dict[str, float]:
        """Compute multi-layer OBI across L1-5, L6-25, L26-50 plus weighted microprice.

        Helps distinguish top-of-book spoofing from deep institutional resting walls on 50-depth TBT.
        """
        with self._lock:

            def _slice_obi(start: int, end: int) -> float:
                b_vol = sum(b[2] for b in self._bids[start:end])
                a_vol = sum(a[1] for a in self._asks[start:end])
                tot = b_vol + a_vol
                return round((b_vol - a_vol) / tot, 4) if tot > 0 else 0.0

            l1_5 = _slice_obi(0, 5)
            l6_25 = _slice_obi(5, 25)
            l26_50 = _slice_obi(25, 50)
            deep_available = len(self._bids) > 5 or len(self._asks) > 5

            # Depth-weighted multi-level microprice across top 5 levels
            w_sum = 0.0
            v_sum = 0.0
            for lvl in range(min(5, len(self._bids), len(self._asks))):
                decay = 1.0 / (lvl + 1.0)
                bp, bq = self._bids[lvl][1], self._bids[lvl][2]
                ap, aq = self._asks[lvl][0], self._asks[lvl][1]
                if bq + aq > 0:
                    w_sum += decay * (bp * aq + ap * bq)
                    v_sum += decay * (bq + aq)
            weighted_mp = round(w_sum / v_sum, 4) if v_sum > 0 else self.micro_price

            return {
                "obi_l1_5": l1_5,
                "obi_l6_25": l6_25,
                "obi_l26_50": l26_50,
                "weighted_micro_price": weighted_mp,
                "deep_wall_skew": round(l6_25 - l1_5, 4) if deep_available else 0.0,
                "has_50_depth": bool(deep_available),
            }

    def get_imbalance(self, n: int = 5) -> float:
        """Alias for obi(n) to maintain backward-compatibility with OMS order preview."""
        return self.obi(n=n)

    def get_bids(self, n: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"level": i + 1, "price": b[1], "quantity": b[2], "orders": b[3]}
                for i, b in enumerate(self._bids[:n])
            ]

    def get_asks(self, n: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"level": i + 1, "price": a[0], "quantity": a[1], "orders": a[2]}
                for i, a in enumerate(self._asks[:n])
            ]

    def simulate_sweep(self, side: str, quantity: int) -> dict[str, Any]:
        """
        Simulate an aggressive market order sweeping the depth book up to 50 levels.

        Args:
            side: "BUY" (sweeps ask levels starting from lowest ask)
                  or "SELL" (sweeps bid levels starting from highest bid).
            quantity: Number of units/shares to execute.

        Returns:
            Dict containing:
              - requested_qty: original target quantity
              - filled_qty: total quantity filled by depth
              - unfilled_qty: shortfall if quantity exceeds available depth
              - sweep_vwap: volume-weighted average execution price
              - benchmark_price: best inside price (best ask for BUY, best bid for SELL)
              - slippage_abs: absolute difference between sweep_vwap and benchmark_price
              - slippage_bps: slippage in basis points (1 bps = 0.01%)
              - levels_swept: count of price tiers consumed
              - is_fully_fillable: True if filled_qty == requested_qty
              - price_impact: worst price level touched vs benchmark price
        """
        target_qty = int(quantity)
        if target_qty <= 0:
            return {
                "requested_qty": 0,
                "filled_qty": 0,
                "unfilled_qty": 0,
                "sweep_vwap": 0.0,
                "benchmark_price": 0.0,
                "slippage_abs": 0.0,
                "slippage_bps": 0.0,
                "levels_swept": 0,
                "is_fully_fillable": True,
                "price_impact": 0.0,
            }

        is_buy = str(side).upper() in ("BUY", "B", "1")
        with self._lock:
            levels = list(self._asks) if is_buy else [(b[0], b[1], b[2], b[3]) for b in self._bids]
            benchmark_p = self.best_ask if is_buy else self.best_bid
        if not levels:
            return {
                "requested_qty": target_qty,
                "filled_qty": 0,
                "unfilled_qty": target_qty,
                "sweep_vwap": 0.0,
                "benchmark_price": 0.0,
                "slippage_abs": 0.0,
                "slippage_bps": 0.0,
                "levels_swept": 0,
                "is_fully_fillable": False,
                "price_impact": 0.0,
            }

        remaining = target_qty
        accum_cost = 0.0
        filled = 0
        levels_swept = 0
        worst_p = benchmark_p

        for lvl in levels:
            p = lvl[0] if is_buy else lvl[1]
            q = lvl[1] if is_buy else lvl[2]
            if q <= 0:
                continue

            levels_swept += 1
            worst_p = p
            take = min(remaining, q)
            accum_cost += p * take
            filled += take
            remaining -= take
            if remaining <= 0:
                break

        sweep_vwap = round(accum_cost / filled, 4) if filled > 0 else 0.0
        slippage_abs = round(abs(sweep_vwap - benchmark_p), 4) if filled > 0 else 0.0
        slippage_bps = (
            round((slippage_abs / benchmark_p) * 10000.0, 2)
            if benchmark_p > 0 and filled > 0
            else 0.0
        )
        price_impact = round(abs(worst_p - benchmark_p), 4)

        return {
            "side": "BUY" if is_buy else "SELL",
            "requested_qty": target_qty,
            "filled_qty": filled,
            "unfilled_qty": remaining,
            "sweep_vwap": sweep_vwap,
            "benchmark_price": benchmark_p,
            "slippage_abs": slippage_abs,
            "slippage_bps": slippage_bps,
            "levels_swept": levels_swept,
            "is_fully_fillable": remaining == 0,
            "price_impact": price_impact,
            "worst_price": worst_p,
        }

    def simulate_market_order(self, side: str, quantity: int) -> dict[str, Any]:
        """Alias for simulate_sweep for compatibility with pretrade validation."""
        return self.simulate_sweep(side=side, quantity=quantity)

    def record_tick(
        self,
        price: float,
        volume: int = 1,
        timestamp: Optional[float] = None,
        *,
        best_bid: Optional[float] = None,
        best_ask: Optional[float] = None,
    ) -> None:
        """Record a price/volume tick into the internal circular ring buffer and CVD engine in O(1)."""
        if price > 0:
            self._tick_buffer.append(price, volume, timestamp)
            sym = getattr(self, "symbol", "")
            if sym:
                try:
                    from engine.cvd_engine import record_market_trade

                    eff_bid = float(best_bid) if (best_bid and best_bid > 0) else self.best_bid
                    eff_ask = float(best_ask) if (best_ask and best_ask > 0) else self.best_ask
                    record_market_trade(
                        symbol=sym,
                        price=price,
                        volume=volume,
                        best_bid=eff_bid,
                        best_ask=eff_ask,
                        timestamp=timestamp,
                    )
                except Exception as _e_cvd:
                    logger.debug(f"[record_tick] CVD ingestion note for {sym}: {_e_cvd}")

    @property
    def rolling_tick_vwap(self) -> float:
        """O(1) online rolling VWAP of recent ticks."""
        return self._tick_buffer.vwap

    @property
    def rolling_tick_volatility(self) -> float:
        """O(1) online standard deviation of recent ticks via Welford algorithm."""
        return self._tick_buffer.std_dev

    def clear(self) -> None:
        self.clear_levels()
        self._tick_buffer.clear()


@dataclass
class OrderBookSnapshot:
    symbol: str
    ltp: float
    spread: float
    spread_pct: float
    total_bid_qty: int
    total_ask_qty: int
    obi_5: float  # -1.0 to +1.0
    obi_weighted: float  # -1.0 to +1.0 with distance decay
    bias: str  # "HEAVY_ACCUMULATION" | "BUY_LEAN" | "BALANCED" | "SELL_LEAN" | "HEAVY_DISTRIBUTION"
    iceberg_detected: bool = False
    iceberg_side: Optional[str] = None  # "BUY" | "SELL"
    iceberg_price: Optional[float] = None
    absorption_score: int = 50  # 0 to 100
    liquidity_status: str = "NORMAL"  # "NORMAL" | "SPREAD_SHOCK" | "THIN_BOOK"
    live_broker_connected: bool = False
    provenance: str = "LIVE_BROKER_L2"  # "LIVE_BROKER_L2" | "FEED_L1_DEPTH" | "SYNTHETIC_L1_DISCONNECTED" | "DISCONNECTED"
    bids: list[dict[str, Any]] = field(default_factory=list)
    asks: list[dict[str, Any]] = field(default_factory=list)
    captured_at: str = ""
    rolling_tick_vwap: Optional[float] = None
    rolling_tick_volatility: Optional[float] = None
    has_resting_wall: bool = False
    wall_side: Optional[str] = None  # "BID" | "ASK"
    wall_price: Optional[float] = None
    wall_qty: int = 0
    wall_ratio: float = 1.0
    greeks: Optional[dict[str, Any]] = None
    tbt_supported: bool = True
    depth_levels: int = 5
    depth_capability: str = "L2_5_DEPTH"

    def simulate_sweep(self, side: str, quantity: int) -> dict[str, Any]:
        """Simulate pre-trade slippage and market sweep across snapshot depth."""
        book = BisectDepthBook(max_depth=50)
        book.batch_update(self.bids, self.asks)
        return book.simulate_sweep(side, quantity)

    def __post_init__(self) -> None:
        if not self.captured_at:
            self.captured_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
        from market.quotes import get_quote

        strike = float(match.group(1))
        opt_type = match.group(2)
        prefix_part = clean[: match.start()].strip()
        _INDEX_PREFIXES = ("BANKNIFTY", "MIDCPNIFTY", "FINNIFTY", "BANKEX", "NIFTY", "SENSEX")
        matched_idx = next((idx for idx in _INDEX_PREFIXES if prefix_part.startswith(idx)), None)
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

        from datetime import date

        from market.calendar import get_active_derivative_expiry

        today = date.today()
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
    """
    Computes institutional microstructure metrics from standard broker 5-depth or 20-depth dict,
    or directly from a live streaming BisectDepthBook instance.
    raw_depth format (if dict):
      {
        "buy": [{"price": 100.5, "quantity": 500, "orders": 3}, ...],
        "sell": [{"price": 100.6, "quantity": 300, "orders": 2}, ...]
      }
    """
    if isinstance(raw_depth, BisectDepthBook):
        book = raw_depth
    else:
        bids_raw = raw_depth.get("buy", []) or raw_depth.get("bids", [])
        asks_raw = raw_depth.get("sell", []) or raw_depth.get("asks", [])
        book = BisectDepthBook(max_depth=50)
        book.batch_update(bids_raw, asks_raw)

    bids = [
        DepthLevel(
            price=b["price"],
            quantity=b["quantity"],
            orders=b["orders"],
        )
        for b in book.get_bids(50)
    ]

    asks = [
        DepthLevel(
            price=a["price"],
            quantity=a["quantity"],
            orders=a["orders"],
        )
        for a in book.get_asks(50)
    ]

    # Best bid & best ask
    best_bid = book.best_bid if book.best_bid > 0 else ltp
    best_ask = book.best_ask if book.best_ask > 0 else ltp
    calc_ltp = (
        ltp if ltp > 0 else ((best_bid + best_ask) / 2.0 if best_bid > 0 and best_ask > 0 else 0.0)
    )

    spread = book.spread if best_ask > 0 and best_bid > 0 else 0.0
    spread_pct = round((spread / calc_ltp * 100), 3) if calc_ltp > 0 else 0.0

    tot_bid_qty = book.total_bid_qty
    tot_ask_qty = book.total_ask_qty
    tot_depth = tot_bid_qty + tot_ask_qty

    # 1. Simple OBI across available levels (typically 5 levels)
    if tot_depth > 0:
        obi_5 = round((tot_bid_qty - tot_ask_qty) / tot_depth, 3)
    else:
        obi_5 = 0.0

    # 2. Distance-Weighted OBI: Closer levels have higher weight (w_1=1.0, w_2=0.8, w_3=0.6, w_4=0.4, w_5=0.2)
    weights = [1.0, 0.8, 0.6, 0.4, 0.2]
    weighted_bid = sum(
        b.quantity * (weights[i] if i < len(weights) else 0.1) for i, b in enumerate(bids)
    )
    weighted_ask = sum(
        a.quantity * (weights[i] if i < len(weights) else 0.1) for i, a in enumerate(asks)
    )
    w_tot = weighted_bid + weighted_ask
    obi_weighted = round((weighted_bid - weighted_ask) / max(1.0, w_tot), 3) if w_tot > 0 else 0.0

    # 3. Bias classification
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

    # 4. Iceberg / Hidden Order Detection
    iceberg_detected = False
    iceberg_side = None
    iceberg_price = None
    absorption_score = int(min(100, max(0, 50 + int(obi_weighted * 50))))

    if recent_trades_volume is not None and recent_trades_volume > 0:
        # If traded volume on bid tick is > 3x average bid depth, hidden bid is absorbing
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

    # 5. Liquidity status check
    if spread_pct > 0.4:
        liq_status = "SPREAD_SHOCK"
    elif tot_depth < 100:
        liq_status = "THIN_BOOK"
    else:
        liq_status = "NORMAL"

    # 6. Resting fortress wall detection (>= 2.8x average depth)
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
            wall_side = "BID"
            wall_qty = b.quantity
            wall_price = b.price
            wall_ratio = round(b.quantity / avg_bid_depth, 1)
            break
    if not has_resting_wall:
        for a in asks:
            if avg_ask_depth > 0 and a.quantity / avg_ask_depth >= 2.8 and a.quantity >= 100:
                has_resting_wall = True
                wall_side = "ASK"
                wall_qty = a.quantity
                wall_price = a.price
                wall_ratio = round(a.quantity / avg_ask_depth, 1)
                break

    # Read-only order book analysis must never inject synthetic microprice/1-unit ticks
    # into RollingTickBuffer or CVD trackers; only genuine trade events feed CVD.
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


def analyze_symbol_order_book(
    symbol: str,
    *,
    allow_rest_fallback: bool = False,
) -> OrderBookSnapshot:
    """
    Fetches real-time quote depth for symbol from in-memory stream, active broker integration, or market engine.
    Prioritizes sub-millisecond in-memory streaming depth book populated by WebSocket ticks.

    Args:
        symbol: Ticker or canonical exchange symbol (e.g. "RELIANCE", "MCX:CRUDEOIL26NOVFUT").
        allow_rest_fallback: If False (institutional default), resolves strictly from RAM (WebSocket
            BisectDepthBook, TBT 50-level cache, or in-memory quote cache) with ZERO REST API consumption.
            Set to True only on deliberate single-symbol user requests.
    """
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
        is_cds = True
        query_sym = symbol if symbol.upper().startswith(("NSE:", "CDS:")) else f"NSE:{clean_sym}"
        sym_to_report = symbol if symbol.upper().startswith("CDS:") else f"CDS:{clean_sym}"
    elif is_bse or symbol.upper().startswith("BSE:"):
        query_sym = symbol if symbol.upper().startswith("BSE:") else f"BSE:{clean_sym}"
        sym_to_report = clean_sym
    else:
        query_sym = symbol if symbol.upper().startswith("NSE:") else f"NSE:{clean_sym}"
        sym_to_report = clean_sym

    # 0. Canonical Spot Index Resolution:
    # Benchmark indices (NIFTY 50, BANK NIFTY, SENSEX, etc.) are synthetic mathematical calculations;
    # they do not have an exchange order book (no limit bids or asks).
    # To obtain real institutional market depth, transparently resolve to the benchmark's
    # active near-month Futures contract.
    is_index_spot = (
        clean_sym
        in (
            "NIFTY",
            "BANKNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
            "FINNIFTY",
            "BANKEX",
        )
        or clean_sym.endswith("-INDEX")
        or "-INDEX" in symbol.upper()
    )
    if is_index_spot:
        try:
            from market.fyers_tbt_manager import resolve_tradable_tbt_symbol

            fut_sym = resolve_tradable_tbt_symbol(clean_sym)
            if not fut_sym and clean_sym in ("SENSEX", "BANKEX"):
                from market.symbol_master import resolve_active_future

                fut_sym = resolve_active_future(clean_sym, exch="BSE")
            if fut_sym and fut_sym != symbol and fut_sym != clean_sym:
                snap = analyze_symbol_order_book(fut_sym, allow_rest_fallback=allow_rest_fallback)
                snap.symbol = clean_sym
                return snap
        except Exception as e_idx_proxy:
            logger.debug(
                f"[analyze_symbol_order_book] Index future resolution fallback: {e_idx_proxy}"
            )

    # 1. Fast in-memory check: Sub-millisecond live WebSocket streaming BisectDepthBook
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

    # 1b. Check Fyers TBT 50-Level Depth cache (sub-millisecond L3 memory resolution, 0 REST calls)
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
            if not tbt_obj:
                try:
                    from market.fyers_tbt_manager import resolve_stock_future

                    stk_fut = resolve_stock_future(clean_sym)
                    if stk_fut:
                        tbt_obj = tbt._depth_cache.get(stk_fut)
                except Exception as e_stk_resolve:
                    logger.debug(
                        f"[market.order_book] resolve_stock_future suppressed: {e_stk_resolve}"
                    )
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

    # 1c. Broker in-memory depth cache lookup (0 REST calls, checks RAM cache)
    try:
        from brokers.session import get_data_broker, get_execution_broker

        brk = None
        try:
            brk = get_data_broker()
        except Exception as e:
            logger.debug(f"[market.order_book] get_data_broker lookup suppressed: {e}")
        if not brk:
            try:
                brk = get_execution_broker()
            except Exception as e:
                logger.debug(f"[market.order_book] get_execution_broker lookup suppressed: {e}")
        if brk and hasattr(brk, "_depth_cache") and hasattr(brk, "_depth_cache_lock"):
            with brk._depth_cache_lock:
                cand_cached = (
                    brk._depth_cache.get(symbol)
                    or brk._depth_cache.get(query_sym)
                    or brk._depth_cache.get(clean_sym)
                    or brk._depth_cache.get(f"MCX:{clean_sym}")
                )
                if not cand_cached:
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
                    import time as _t

                    # Accept cached depth if within 30.0s
                    if (
                        (_t.monotonic() - ts) < 30.0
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

    # 2. Broker REST fallback — ONLY if explicitly requested (e.g. single-symbol manual inspection)
    if allow_rest_fallback:
        try:
            from brokers.session import get_data_broker, get_execution_broker

            brk = None
            try:
                brk = get_data_broker()
            except Exception as e_suppressed:
                logger.debug(f"[market.order_book] Non-fatal exception suppressed: {e_suppressed}")
            if not brk:
                try:
                    brk = get_execution_broker()
                except Exception as e_suppressed:
                    logger.debug(
                        f"[market.order_book] Non-fatal exception suppressed: {e_suppressed}"
                    )

            skip_fyers_rest = False
            if brk and getattr(brk, "name", "").lower() == "fyers":
                try:
                    from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

                    if get_fyers_circuit_breaker().is_tripped(CircuitPlane.DATA_QUOTES):
                        skip_fyers_rest = True
                except Exception:
                    skip_fyers_rest = False

            is_index_spot = query_sym.endswith("-INDEX") or clean_sym in (
                "NIFTY",
                "BANKNIFTY",
                "FINNIFTY",
                "MIDCPNIFTY",
                "SENSEX",
                "BANKEX",
            )
            primary_raised = False
            if (
                not skip_fyers_rest
                and not is_index_spot
                and brk
                and hasattr(brk, "get_market_depth")
            ):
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
                        "[market.order_book] Primary quote depth error for %s: %s",
                        query_sym,
                        e_pri_q,
                    )

            # Secondary broker depth failover (e.g. Flattrade) ONLY when primary failed/tripped
            # or is disconnected — never stampede Flattrade SearchScrip when Fyers is healthy.
            should_failover_sec = bool(
                not is_index_spot and (brk is None or skip_fyers_rest or primary_raised)
            )
            if should_failover_sec:
                _rem_dl_sec: Optional[float] = None
                try:
                    from market.fyers_rate_gate import get_thread_rate_deadline

                    _dl_sec = get_thread_rate_deadline()
                    if _dl_sec is not None:
                        _rem_dl_sec = float(_dl_sec) - time.monotonic()
                except Exception:
                    _rem_dl_sec = None

                if _rem_dl_sec is None or _rem_dl_sec >= 5.0:
                    from brokers.session import get_all_brokers, get_data_broker_key

                    pri_key = get_data_broker_key() or "fyers"
                    all_brks = get_all_brokers()
                    for sec_key, sec_broker in all_brks.items():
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
                            except Exception as e_suppressed:
                                logger.debug(
                                    f"[order_book] Non-fatal exception suppressed: {e_suppressed}"
                                )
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

    # 3. Fast in-memory quote / tick fallback (WS-only if allow_rest_fallback is False)
    try:
        from market.quotes import get_quote

        q_sym = symbol if is_mcx else (f"BSE:{clean_sym}" if is_bse else f"NSE:{clean_sym}")
        q_dict = get_quote([q_sym], ws_only=(not allow_rest_fallback))
        q = q_dict.get(q_sym) or q_dict.get(clean_sym)
        if q:
            ltp = float(getattr(q, "last_price", 0.0) or 0.0)
            depth = getattr(q, "depth", None) or {}
            if depth:
                return compute_order_book_metrics(
                    clean_sym,
                    depth,
                    ltp,
                    live_broker_connected=False,
                    provenance="FEED_L1_DEPTH",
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
