"""
market/order_book_depth.py
──────────────────────────
L3 BisectDepthBook (up to 50 levels), Cont-Kukanov-Stoikov OFI,
recursive O(1) volume-scaled Hawkes arrival intensities, and OrderBookSnapshot.
"""

from __future__ import annotations

import bisect
import logging
import math
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from engine.ring_buffer import RollingTickBuffer

logger = logging.getLogger(__name__)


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
      6. Integrated RollingTickBuffer + incremental Hawkes self-exciting arrivals.
    """

    def __init__(
        self,
        max_depth: int = 50,
        tick_buffer_capacity: int = 1000,
        *,
        symbol: str = "",
        hawkes_mu: float = 0.25,
        hawkes_alpha: float = 0.60,
        hawkes_beta: float = 1.00,
        hawkes_surge_threshold: float = 2.25,
        clamp_hawkes: bool = True,
    ) -> None:
        self.symbol = str(symbol or "")
        self.max_depth = int(max_depth)
        self._lock = threading.RLock()
        self._bids: list[tuple[float, float, int, int]] = []
        self._asks: list[tuple[float, int, int]] = []
        self._total_bid_qty = 0
        self._total_ask_qty = 0
        self._tick_buffer = RollingTickBuffer(capacity=tick_buffer_capacity)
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
        self._in_batch: bool = False

    def _current_top_tuple(self) -> Optional[tuple[float, int, float, int]]:
        if self._bids and self._asks:
            return (self._bids[0][1], self._bids[0][2], self._asks[0][0], self._asks[0][1])
        return None

    def update_level(
        self,
        side: str,
        price: float,
        quantity: int,
        orders: int = 1,
        *,
        timestamp: Optional[float] = None,
    ) -> None:
        """Update or remove a price level in O(log K) and advance incremental Hawkes state on standalone top moves."""
        with self._lock:
            p = float(price)
            q = int(quantity)
            o = int(orders)
            if p <= 0:
                return

            prev_top = (self._current_top_tuple() or self._prev_top) if not self._in_batch else None
            is_bid = str(side).upper() in ("BUY", "BID", "1")

            if is_bid:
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

            if not self._in_batch:
                cur_top = self._current_top_tuple()
                if cur_top is not None and cur_top != prev_top:
                    self._record_ofi_transition(prev_top=prev_top, timestamp=timestamp)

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
            prev_top = self._current_top_tuple() or self._prev_top
            self._in_batch = True
            try:
                self.clear_levels()
                for b in bids:
                    p = float(b.get("price") or b.get("bp") or 0.0)
                    q = int(
                        b.get("quantity") or b.get("qty") or b.get("bq") or b.get("volume") or 0
                    )
                    o = int(b.get("orders") or b.get("ord") or b.get("bno") or 1)
                    if p > 0 and q > 0:
                        self.update_level("BUY", p, q, o)
                for a in asks:
                    p = float(a.get("price") or a.get("sp") or 0.0)
                    q = int(
                        a.get("quantity") or a.get("qty") or a.get("sq") or a.get("volume") or 0
                    )
                    o = int(a.get("orders") or a.get("ord") or a.get("sno") or 1)
                    if p > 0 and q > 0:
                        self.update_level("SELL", p, q, o)
                self._record_ofi_transition(prev_top=prev_top, timestamp=timestamp)
            finally:
                self._in_batch = False

    def _record_ofi_transition(
        self,
        *,
        prev_top: Optional[tuple[float, int, float, int]],
        timestamp: Optional[float] = None,
    ) -> None:
        """Compute Cont-Kukanov-Stoikov L1 OFI & volume-scaled Hawkes self-exciting arrival intensities."""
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

            # True volume-scaled Hawkes excitation weighted by log1p(|OFI| / median_top_depth)
            med_d = (
                sorted(self._top_depth_window)[len(self._top_depth_window) // 2]
                if self._top_depth_window
                else top_depth
            )
            hawkes_jump = (
                max(0.5, min(3.0, math.log1p(abs(ofi_raw) / max(1.0, float(med_d)))))
                if ofi_raw != 0
                else 0.0
            )
            if ofi_raw > 0:
                self._hawkes_r_buy = min(100.0, self._hawkes_r_buy + hawkes_jump)
            elif ofi_raw < 0:
                self._hawkes_r_sell = min(100.0, self._hawkes_r_sell + hawkes_jump)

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
            recent = list(self._ofi_window)[-15:]
            weights = [0.85 ** (len(recent) - 1 - i) for i in range(len(recent))]
            ew_ofi = sum(w * v for w, v in zip(weights, recent)) / max(1e-6, sum(weights))
            depths = sorted(self._top_depth_window)
            med_depth = depths[len(depths) // 2] if depths else 1.0
            ofi_norm = max(-1.0, min(1.0, ew_ofi / max(1.0, med_depth)))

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

    def compute_mlofi_bands(self) -> dict[str, Any]:
        """Compute 5-band Multi-Level Order Book Imbalance (Cont-Cucuringu-Zhang bands) & micro-price drift."""
        bands = (
            ("L1", 0, 1),
            ("L2_5", 1, 5),
            ("L6_15", 5, 15),
            ("L16_30", 15, 30),
            ("L31_50", 30, 50),
        )
        # Empirically decaying weights emphasizing near-touch depth without ignoring deeper walls
        band_weights = {"L1": 0.40, "L2_5": 0.28, "L6_15": 0.16, "L16_30": 0.10, "L31_50": 0.06}
        with self._lock:
            band_obi: dict[str, Optional[float]] = {}
            weighted_sum = 0.0
            weight_used = 0.0
            for label, start, end in bands:
                b_slice = self._bids[start:end]
                a_slice = self._asks[start:end]
                if not b_slice and not a_slice:
                    band_obi[label] = None
                    continue
                bq = float(sum(int(row[2]) for row in b_slice))
                aq = float(sum(int(row[1]) for row in a_slice))
                tot = bq + aq
                val = round((bq - aq) / tot, 4) if tot > 0 else 0.0
                band_obi[label] = val
                w = band_weights[label]
                weighted_sum += w * val
                weight_used += w

            composite = round(weighted_sum / weight_used, 4) if weight_used > 0 else None
            micro_drift_bps: Optional[float] = None
            if self._bids and self._asks:
                bb, bq1 = float(self._bids[0][1]), float(self._bids[0][2])
                ba, aq1 = float(self._asks[0][0]), float(self._asks[0][1])
                mid = 0.5 * (bb + ba)
                if mid > 0 and (bq1 + aq1) > 0:
                    micro = (bb * aq1 + ba * bq1) / (bq1 + aq1)
                    micro_drift_bps = round(((micro - mid) / mid) * 10000.0, 2)

            return {
                "bands": band_obi,
                "mlofi_composite": composite,
                "micro_price_drift_bps": micro_drift_bps,
                "bid_levels": len(self._bids),
                "ask_levels": len(self._asks),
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
        with self._lock:
            if self._bids and self._asks:
                return (self._bids[0][1] + self._asks[0][0]) / 2.0
            return self.best_bid or self.best_ask or 0.0

    @property
    def micro_price(self) -> float:
        with self._lock:
            if not self._bids or not self._asks:
                return self.best_bid or self.best_ask or 0.0
            bb, ba = self._bids[0][1], self._asks[0][0]
            bq, aq = self._bids[0][2], self._asks[0][1]
            denom = bq + aq
            return ((bb * aq + ba * bq) / denom) if denom > 0 else ((bb + ba) / 2.0)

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
        with self._lock:
            b_vol = sum(b[2] for b in self._bids[:n])
            a_vol = sum(a[1] for a in self._asks[:n])
            tot = b_vol + a_vol
            return round((b_vol - a_vol) / tot, 4) if tot > 0 else 0.0

    def multi_layer_obi(self) -> dict[str, float]:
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

        remaining, accum_cost, filled, levels_swept, worst_p = target_qty, 0.0, 0, 0, benchmark_p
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
            "price_impact": round(abs(worst_p - benchmark_p), 4),
            "worst_price": worst_p,
        }

    def simulate_market_order(self, side: str, quantity: int) -> dict[str, Any]:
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
        return self._tick_buffer.vwap

    @property
    def rolling_tick_volatility(self) -> float:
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
    obi_5: float
    obi_weighted: float
    bias: str
    iceberg_detected: bool = False
    iceberg_side: Optional[str] = None
    iceberg_price: Optional[float] = None
    absorption_score: int = 50
    liquidity_status: str = "NORMAL"
    live_broker_connected: bool = False
    provenance: str = "LIVE_BROKER_L2"
    bids: list[dict[str, Any]] = field(default_factory=list)
    asks: list[dict[str, Any]] = field(default_factory=list)
    captured_at: str = ""
    rolling_tick_vwap: Optional[float] = None
    rolling_tick_volatility: Optional[float] = None
    has_resting_wall: bool = False
    wall_side: Optional[str] = None
    wall_price: Optional[float] = None
    wall_qty: int = 0
    wall_ratio: float = 1.0
    greeks: Optional[dict[str, Any]] = None
    tbt_supported: bool = True
    depth_levels: int = 5
    depth_capability: str = "L2_5_DEPTH"

    def simulate_sweep(self, side: str, quantity: int) -> dict[str, Any]:
        book = BisectDepthBook(max_depth=50)
        book.batch_update(self.bids, self.asks)
        return book.simulate_sweep(side, quantity)

    def __post_init__(self) -> None:
        if not self.captured_at:
            self.captured_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
