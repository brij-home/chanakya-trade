"""
analysis/order_flow.py
──────────────────────
Institutional Order Flow & Cumulative Volume Delta (CVD) Divergence Engine.

Detects institutional absorption, exhaustion, and aggressive market-order aggression
using Fyers Level 2 5-deep market order book ticks and intraday volume delta streams.

Core Quantitative Concepts:
  1. Bid-Ask Delta Imbalance (OBI):
     OBI = (Total_Buy_Qty - Total_Sell_Qty) / (Total_Buy_Qty + Total_Sell_Qty)
     Ranges from -1.0 (100% Sell Dominated) to +1.0 (100% Buy Dominated).

  2. Micro-Price (Order Book Equilibrium):
     P_micro = (Ask0 * Qty_bid0 + Bid0 * Qty_ask0) / (Qty_bid0 + Qty_ask0)
     Gives the true fair value weighted by top-of-book liquidity pressure.

  3. Cumulative Volume Delta (CVD):
     For each intraday bar, delta is estimated from volume traded at the ask vs bid:
     Delta_t = Volume_t * (2 * ((Close_t - Low_t) / Range_t) - 1)
     CVD_t = Sum(Delta_i, i=1..t)

  4. Order Flow Divergences:
     - Bullish Absorption: Price makes lower lows or retests support, but CVD makes higher lows.
       (Smart money passively absorbing aggressive retail sell orders with institutional limit bids).
     - Bearish Exhaustion: Price makes higher highs or retests resistance, but CVD makes lower highs.
       (Aggressive buyers running into heavy institutional passive limit sell walls).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np

logger = logging.getLogger("chanakya.analysis.order_flow")


import math
import pandas as pd


@dataclass
class VPINResult:
    """Volume-Synchronized Probability of Toxicity (VPIN) metrics."""

    symbol: str
    vpin: float  # 0.0 to 1.0
    toxicity_regime: (
        str  # "LOW_TOXICITY" | "MODERATE_TOXICITY" | "HIGH_TOXICITY" | "EXTREME_TOXICITY"
    )
    bucket_size: float  # Volume per bucket V
    num_buckets: int  # N buckets evaluated
    directional_bias: str  # "BUY_DOMINATED" | "SELL_DOMINATED" | "BALANCED"
    adverse_selection_risk: float  # 0.0 to 1.0 (risk to passive limit orders)
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "vpin": round(self.vpin, 4),
            "toxicity_regime": self.toxicity_regime,
            "bucket_size": round(self.bucket_size, 1),
            "num_buckets": self.num_buckets,
            "directional_bias": self.directional_bias,
            "adverse_selection_risk": round(self.adverse_selection_risk, 2),
            "summary": self.summary,
        }


@dataclass
class OrderFlowSnapshot:
    """Institutional Order Flow and CVD metrics."""

    symbol: str
    ltp: float
    market_state: str  # LIVE | DEGRADED | SIMULATED
    # Level 2 Depth Metrics
    total_buy_qty: int
    total_sell_qty: int
    order_book_imbalance: float  # -1.0 to +1.0
    bid_ask_ratio: float
    micro_price: float
    spread: float
    spread_pct: float
    top_bids: List[Dict[str, Any]]
    top_asks: List[Dict[str, Any]]
    # CVD & Footprint Metrics
    current_cvd: float
    cvd_slope_5bar: float
    cvd_divergence: str  # BULLISH_ABSORPTION | BEARISH_EXHAUSTION | AGGRESSIVE_BUYING | AGGRESSIVE_SELLING | NEUTRAL
    absorption_detected: bool
    conviction_score: int  # 0 to 100
    recommendation: str
    vpin: float = 0.50
    toxicity_regime: str = "MODERATE_TOXICITY"
    multi_layer_obi: Dict[str, Any] = field(default_factory=dict)
    cvd_series: List[Dict[str, Any]] = field(default_factory=list)
    hawkes_lambda_buy: float = 0.0
    hawkes_lambda_sell: float = 0.0
    hawkes_surge_ratio: float = 1.0
    hawkes_branching_ratio: float = 0.0
    hawkes_ignition: bool = False
    hawkes_exhaustion_divergence: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "ltp": round(self.ltp, 2),
            "market_state": self.market_state,
            "total_buy_qty": self.total_buy_qty,
            "total_sell_qty": self.total_sell_qty,
            "order_book_imbalance": round(self.order_book_imbalance, 3),
            "bid_ask_ratio": round(self.bid_ask_ratio, 2),
            "micro_price": round(self.micro_price, 2),
            "spread": round(self.spread, 2),
            "spread_pct": round(self.spread_pct, 4),
            "top_bids": self.top_bids,
            "top_asks": self.top_asks,
            "current_cvd": round(self.current_cvd, 1),
            "cvd_slope_5bar": round(self.cvd_slope_5bar, 2),
            "cvd_divergence": self.cvd_divergence,
            "absorption_detected": self.absorption_detected,
            "conviction_score": self.conviction_score,
            "recommendation": self.recommendation,
            "vpin": round(float(self.vpin), 4),
            "toxicity_regime": self.toxicity_regime,
            "multi_layer_obi": self.multi_layer_obi,
            "cvd_series": self.cvd_series,
            "hawkes_lambda_buy": round(float(self.hawkes_lambda_buy), 4),
            "hawkes_lambda_sell": round(float(self.hawkes_lambda_sell), 4),
            "hawkes_surge_ratio": round(float(self.hawkes_surge_ratio), 4),
            "hawkes_branching_ratio": round(float(self.hawkes_branching_ratio), 4),
            "hawkes_ignition": bool(self.hawkes_ignition),
            "hawkes_exhaustion_divergence": bool(self.hawkes_exhaustion_divergence),
        }


def compute_vpin(
    symbol: str,
    df_bars: Optional[pd.DataFrame] = None,
    num_buckets: int = 20,
    volume_per_bucket: Optional[float] = None,
) -> VPINResult:
    """
    Computes Volume-Synchronized Probability of Toxicity (VPIN) using Bulk Volume Classification (BVC).
    Easley, Lopez de Prado, O'Hara (2012).

    Measures the frequency and intensity of informed traders hitting bids or lifting asks:
      - VPIN < 0.40: LOW_TOXICITY (balanced flow, safe for limit orders)
      - 0.40 <= VPIN <= 0.65: MODERATE_TOXICITY (normal intraday flow)
      - 0.65 < VPIN <= 0.80: HIGH_TOXICITY (informed institutional flow; breakout expansion favored)
      - VPIN > 0.80: EXTREME_TOXICITY (extreme adverse selection; market maker step-aside danger)
    """
    clean_sym = symbol.upper().replace("NSE:", "").replace("BSE:", "").replace(".NS", "").strip()
    if df_bars is None or len(df_bars) < 5:
        return VPINResult(
            symbol=clean_sym,
            vpin=0.50,
            toxicity_regime="MODERATE_TOXICITY",
            bucket_size=0.0,
            num_buckets=0,
            directional_bias="BALANCED",
            adverse_selection_risk=0.50,
            summary="Insufficient volume bars for VPIN toxicity computation.",
        )

    col_c = "close" if "close" in df_bars.columns else "Close"
    col_v = "volume" if "volume" in df_bars.columns else "Volume"

    closes = df_bars[col_c].astype(float).values
    volumes = df_bars[col_v].astype(float).values

    # 1. Causal Price Changes & Expanding/Rolling Standard Deviation (zero look-ahead)
    delta_p = np.diff(closes, prepend=closes[0])
    dp_series = pd.Series(delta_p, dtype=float)
    rolling_std_arr = dp_series.expanding(min_periods=2).std(ddof=0).to_numpy(dtype=float)
    bootstrap_std = np.maximum(np.abs(delta_p) * 0.5, 1.0)
    sigma_dp_arr = np.maximum(
        np.where(np.isnan(rolling_std_arr), bootstrap_std, rolling_std_arr),
        1e-6,
    )

    # 2. Causal Bulk Volume Classification (BVC) using Standard Normal CDF
    z = delta_p / sigma_dp_arr
    frac_buy = np.array([0.5 * (1.0 + math.erf(float(val) / math.sqrt(2.0))) for val in z])
    buy_vol = volumes * frac_buy
    sell_vol = volumes * (1.0 - frac_buy)

    total_vol = float(np.sum(volumes))
    if total_vol <= 0:
        return VPINResult(
            symbol=clean_sym,
            vpin=0.50,
            toxicity_regime="MODERATE_TOXICITY",
            bucket_size=0.0,
            num_buckets=0,
            directional_bias="BALANCED",
            adverse_selection_risk=0.50,
            summary="Zero traded volume recorded.",
        )

    n_buckets = max(5, min(num_buckets, 50))
    if volume_per_bucket and volume_per_bucket > 0:
        v_bucket = float(volume_per_bucket)
    else:
        # Causal bucket size calibrated solely from prefix baseline (never using tail total)
        prefix_bars = max(2, min(len(volumes), max(3, len(volumes) // 2)))
        prefix_mean_vol = float(np.mean(volumes[:prefix_bars]))
        bars_per_bucket = max(1.0, len(volumes) / float(n_buckets))
        v_bucket = prefix_mean_vol * bars_per_bucket
    if v_bucket <= 0:
        v_bucket = 1000.0

    # 3. Synchronize Volume into Equal-Size Buckets
    bucket_imbalances = []
    curr_b_vol = 0.0
    curr_s_vol = 0.0
    curr_rem = v_bucket

    for b_v, s_v, v in zip(buy_vol, sell_vol, volumes):
        rem_v = v
        while rem_v > 0:
            take = min(rem_v, curr_rem)
            frac = take / max(1.0, v)
            curr_b_vol += b_v * frac
            curr_s_vol += s_v * frac
            rem_v -= take
            curr_rem -= take

            if curr_rem <= 1e-4:
                bucket_imbalances.append(abs(curr_b_vol - curr_s_vol))
                curr_b_vol = 0.0
                curr_s_vol = 0.0
                curr_rem = v_bucket

    if not bucket_imbalances:
        bucket_imbalances.append(abs(np.sum(buy_vol) - np.sum(sell_vol)))

    # 4. Compute VPIN = Sum(|V_b - V_s|) / (N * V_bucket)
    eval_buckets = bucket_imbalances[-n_buckets:]
    vpin_val = float(np.sum(eval_buckets) / (len(eval_buckets) * v_bucket))
    vpin_val = max(0.0, min(1.0, round(vpin_val, 4)))

    # 5. Regime Classification
    if vpin_val < 0.40:
        regime = "LOW_TOXICITY"
    elif vpin_val <= 0.65:
        regime = "MODERATE_TOXICITY"
    elif vpin_val <= 0.80:
        regime = "HIGH_TOXICITY"
    else:
        regime = "EXTREME_TOXICITY"

    net_delta = float(np.sum(buy_vol) - np.sum(sell_vol))
    if net_delta > total_vol * 0.15:
        bias = "BUY_DOMINATED"
    elif net_delta < -total_vol * 0.15:
        bias = "SELL_DOMINATED"
    else:
        bias = "BALANCED"

    adverse_risk = round(vpin_val, 2)
    summary = (
        f"VPIN Toxicity: {vpin_val:.2%} ({regime}). Flow Bias: {bias}. "
        f"Adverse selection risk to resting limit orders: {adverse_risk:.0%}."
    )

    return VPINResult(
        symbol=clean_sym,
        vpin=vpin_val,
        toxicity_regime=regime,
        bucket_size=round(v_bucket, 1),
        num_buckets=len(eval_buckets),
        directional_bias=bias,
        adverse_selection_risk=adverse_risk,
        summary=summary,
    )


def analyze_order_flow(
    symbol: str, timeframe: str = "5m", allow_rest_depth: bool = False
) -> OrderFlowSnapshot:
    """
    Compute full order flow and Cumulative Volume Delta (CVD) analysis for any instrument.
    Leverages Fyers Level 2 5-deep market depth and intraday price-action delta.
    """
    from brokers.session import get_data_broker
    from market.history import get_historical_data
    from market.quotes import get_ltp

    clean_sym = symbol.upper().replace(".NS", "").replace("NSE:", "").replace("BSE:", "").strip()

    # 1. Fetch live LTP
    ltp = float(get_ltp(symbol) or get_ltp(f"NSE:{clean_sym}") or get_ltp(clean_sym) or 0.0)

    market_state = "OFFLINE"
    total_buy = 0
    total_sell = 0
    top_bids: list[dict[str, Any]] = []
    top_asks: list[dict[str, Any]] = []
    micro_price = ltp
    spread = 0.0
    spread_pct = 0.0
    imbalance = 0.0
    layer_obi: Dict[str, Any] = {}
    hawkes_metrics: Dict[str, Any] = {}

    # 2. Check live streaming BisectDepthBook in RAM first (sub-millisecond streaming depth)
    try:
        from market.order_book import get_depth_book

        live_book = get_depth_book(clean_sym)
        if hasattr(live_book, "compute_ofi_metrics"):
            hawkes_metrics = live_book.compute_ofi_metrics()
        if live_book.best_bid > 0 and live_book.best_ask > 0:
            market_state = "LIVE"
            total_buy = live_book.total_bid_qty
            total_sell = live_book.total_ask_qty
            top_bids = [
                {"price": b["price"], "volume": b["quantity"], "orders": b["orders"]}
                for b in live_book.get_bids(5)
            ]
            top_asks = [
                {"price": a["price"], "volume": a["quantity"], "orders": a["orders"]}
                for a in live_book.get_asks(5)
            ]
            micro_price = live_book.micro_price
            spread = live_book.spread
            spread_pct = (spread / live_book.best_bid) * 100.0 if live_book.best_bid > 0 else 0.0
            imbalance = live_book.obi(5)
            if hasattr(live_book, "multi_layer_obi"):
                layer_obi = live_book.multi_layer_obi()
                if layer_obi.get("weighted_micro_price"):
                    micro_price = float(layer_obi["weighted_micro_price"])
            # Never overwrite traded LTP with rolling_tick_vwap (breaks spot vs VWAP integrity)
            if ltp <= 0 and live_book.best_bid > 0 and live_book.best_ask > 0:
                ltp = (live_book.best_bid + live_book.best_ask) / 2.0
    except Exception as e_mem:
        logger.debug(f"Failed querying in-memory depth book for {clean_sym}: {e_mem}")

    # 2b. Check streaming quote L1 cache (zero REST calls)
    if market_state != "LIVE":
        try:
            from market.quotes import get_quote

            norm_q = symbol if ":" in symbol else f"NSE:{clean_sym}"
            q_map = get_quote([norm_q], ws_only=True)
            q = q_map.get(norm_q) or q_map.get(clean_sym)
            if q and getattr(q, "bid", None) and getattr(q, "ask", None):
                bid_p = float(q.bid)
                ask_p = float(q.ask)
                if bid_p > 0 and ask_p > 0:
                    bid_q = float(getattr(q, "bid_qty", 0.0) or 0.0)
                    ask_q = float(getattr(q, "ask_qty", 0.0) or 0.0)
                    has_l1_sizes = bid_q > 0 or ask_q > 0
                    market_state = "LIVE"
                    top_bids = [
                        {"price": bid_p, "volume": bid_q if has_l1_sizes else None, "orders": 1}
                    ]
                    top_asks = [
                        {"price": ask_p, "volume": ask_q if has_l1_sizes else None, "orders": 1}
                    ]
                    spread = max(0.0, ask_p - bid_p)
                    spread_pct = (spread / bid_p) * 100.0
                    total_buy = int(bid_q) if has_l1_sizes else 0
                    total_sell = int(ask_q) if has_l1_sizes else 0
                    tot_l1 = total_buy + total_sell
                    if tot_l1 > 0:
                        imbalance = (total_buy - total_sell) / tot_l1
                        micro_price = (ask_p * bid_q + bid_p * ask_q) / tot_l1
                    else:
                        imbalance = 0.0
                        micro_price = (bid_p + ask_p) / 2.0
        except Exception as e_q:
            logger.debug(f"[analysis.order_flow] Quote fallback notice: {e_q}")

    # Fallback to REST broker depth ONLY if explicitly requested
    if market_state != "LIVE" and allow_rest_depth:
        broker = None
        try:
            broker = get_data_broker()
        except Exception as e_suppressed:
            logger.debug(f"[analysis.order_flow] Non-fatal exception suppressed: {e_suppressed}")

        if broker and hasattr(broker, "get_market_depth"):
            try:
                depth_data = broker.get_market_depth(clean_sym)
                if depth_data.get("status") == "ok":
                    market_state = "LIVE"
                    total_buy = int(depth_data.get("total_buy_qty", 0) or 0)
                    total_sell = int(depth_data.get("total_sell_qty", 0) or 0)
                    top_bids = depth_data.get("bids", [])[:5]
                    top_asks = depth_data.get("asks", [])[:5]

                    if depth_data.get("ltp") and depth_data["ltp"] > 0:
                        ltp = float(depth_data["ltp"])

                    # Calculate Micro-Price & Spread
                    if top_bids and top_asks:
                        best_bid = float(top_bids[0].get("price", 0.0) or 0.0)
                        best_ask = float(top_asks[0].get("price", 0.0) or 0.0)
                        bid_vol = float(top_bids[0].get("volume", 1.0) or 1.0)
                        ask_vol = float(top_asks[0].get("volume", 1.0) or 1.0)

                        if best_bid > 0 and best_ask > 0:
                            spread = max(0.0, best_ask - best_bid)
                            spread_pct = (spread / best_bid) * 100.0 if best_bid > 0 else 0.0
                            tot_vol = bid_vol + ask_vol
                            micro_price = (
                                (best_ask * bid_vol + best_bid * ask_vol) / tot_vol
                                if tot_vol > 0
                                else ltp
                            )

                    tot_depth = total_buy + total_sell
                    if tot_depth > 0:
                        imbalance = (total_buy - total_sell) / tot_depth
            except Exception as e:
                logger.warning(f"Error reading depth for {clean_sym}: {e}")

    bid_ask_ratio = round(total_buy / max(1, total_sell), 2) if total_sell > 0 else 1.0

    # 3. Retrieve Real Tick CVD from MarketMatrix first, then fall back to Intraday OHLCV CLV
    df = None
    using_real_tick_cvd = False
    try:
        from engine.market_matrix import get_market_matrix

        inv_mm = "5m" if "5" in str(timeframe) else ("15m" if "15" in str(timeframe) else "1m")
        mm_cvd = get_market_matrix().get_candles_cvd_df(clean_sym, timeframe=inv_mm, limit=30)
        if mm_cvd is not None and len(mm_cvd) >= 5 and "delta" in mm_cvd.columns:
            df = mm_cvd
            using_real_tick_cvd = True
    except Exception as e_mm_cvd:
        logger.debug(
            f"[analysis.order_flow] MarketMatrix CVD lookup skipped for {clean_sym}: {e_mm_cvd}"
        )

    if df is None:
        try:
            inv = "5m" if "5" in str(timeframe) else ("15m" if "15" in str(timeframe) else "1m")
            df = get_historical_data(clean_sym, interval=inv, days=3)
        except Exception as e:
            logger.warning(f"Error fetching historical bars for CVD: {e}")

    cvd_series: List[Dict[str, Any]] = []
    current_cvd = 0.0
    cvd_slope = 0.0
    cvd_divergence = "NEUTRAL"
    absorption_detected = False
    conviction = 50

    if df is not None and len(df) >= 5:
        if using_real_tick_cvd:
            deltas = [float(x) for x in df["delta"].iloc[-30:].tolist()]
            recent_df = df.iloc[-len(deltas) :]
        else:
            deltas = []
            n_bars = min(len(df), 30)
            recent_df = df.iloc[-n_bars:]

            for i in range(len(recent_df)):
                row = recent_df.iloc[i]
                h = float(row.get("high", row.get("close", 0.0)))
                l = float(row.get("low", row.get("close", 0.0)))
                c = float(row.get("close", 0.0))
                v = float(row.get("volume", 0.0) or 0.0)

                # Flat/doji bar (h == l): neutral 0 delta instead of attributing 100% volume to SELL
                if (h - l) <= 1e-6:
                    delta_est = 0.0
                else:
                    pos = (c - l) / (h - l)
                    delta_est = v * (2.0 * pos - 1.0)
                deltas.append(delta_est)

        cum_deltas = np.cumsum(deltas)
        current_cvd = float(cum_deltas[-1])

        # Generate series for UI charting
        for idx, (dt, row) in enumerate(recent_df.iterrows()):
            time_str = str(dt.strftime("%H:%M") if hasattr(dt, "strftime") else dt)
            cvd_series.append(
                {
                    "time": time_str,
                    "price": round(float(row.get("close", 0.0)), 2),
                    "volume": int(row.get("volume", 0)),
                    "delta": round(float(deltas[idx]), 1),
                    "cvd": round(float(cum_deltas[idx]), 1),
                }
            )

        # 4. Multi-bar CVD divergence analysis
        # Compare last 5 bars vs prior 10 bars
        if len(recent_df) >= 10:
            price_recent_change = float(recent_df["close"].iloc[-1]) - float(
                recent_df["close"].iloc[-6]
            )
            cvd_recent_change = float(cum_deltas[-1]) - float(cum_deltas[-6])
            cvd_slope = cvd_recent_change / 5.0

            # Divergence logic:
            # Case A: Bullish Absorption (Price down/flat, but CVD surging up + limit bids heavy)
            if price_recent_change <= 0 and cvd_recent_change > 0:
                cvd_divergence = "BULLISH_ABSORPTION"
                absorption_detected = True
                conviction = 85 if imbalance > 0.15 else 75

            # Case B: Bearish Exhaustion (Price up/flat, but CVD falling + limit asks heavy)
            elif price_recent_change >= 0 and cvd_recent_change < 0:
                cvd_divergence = "BEARISH_EXHAUSTION"
                absorption_detected = True
                conviction = 85 if imbalance < -0.15 else 75

            # Case C: Aggressive Directional Expansion
            elif price_recent_change > 0 and cvd_recent_change > 0 and imbalance > 0.20:
                cvd_divergence = "AGGRESSIVE_BUYING"
                conviction = 80
            elif price_recent_change < 0 and cvd_recent_change < 0 and imbalance < -0.20:
                cvd_divergence = "AGGRESSIVE_SELLING"
                conviction = 80

    # 5. Formulate actionable recommendation
    if cvd_divergence == "BULLISH_ABSORPTION":
        recommendation = (
            f"BULLISH ABSORPTION DETECTED on {clean_sym}: Aggressive sell market orders are being passively absorbed "
            f"by institutional limit bids (L2 Imbalance: {imbalance:+.2%}). High probability bottom reversal / spring."
        )
    elif cvd_divergence == "BEARISH_EXHAUSTION":
        recommendation = (
            f"BEARISH EXHAUSTION DETECTED on {clean_sym}: Aggressive buyers failing to advance price into heavy institutional "
            f"limit asks (CVD declining while price tests highs). High probability exhaustion top / upthrust."
        )
    elif cvd_divergence == "AGGRESSIVE_BUYING":
        recommendation = (
            f"INSTITUTIONAL AGGRESSIVE BUYING on {clean_sym}: High volume delta expansion ({current_cvd:+,.0f}) "
            f"aligned with rising price and strong bid depth ({bid_ask_ratio:.1f}x). Trend continuation favored."
        )
    elif cvd_divergence == "AGGRESSIVE_SELLING":
        recommendation = (
            f"INSTITUTIONAL AGGRESSIVE SELLING on {clean_sym}: Strong negative delta pressure ({current_cvd:+,.0f}) "
            f"and ask depth dominance. Downside trend continuation favored."
        )
    else:
        recommendation = f"Balanced order flow on {clean_sym}. Bid/Ask depth and Cumulative Volume Delta show equilibrium."

    # Compute causal BVC VPIN from available bars instead of leaving static 0.50 default
    vpin_val: Optional[float] = None
    vpin_regime = "UNAVAILABLE"
    if df is not None and len(df) >= 5:
        try:
            _vpin_res = compute_vpin(clean_sym, df_bars=df)
            if _vpin_res and _vpin_res.num_buckets > 0:
                vpin_val = float(_vpin_res.vpin)
                vpin_regime = str(_vpin_res.toxicity_regime)
        except Exception as _e_vpin:
            logger.debug(
                f"[analysis.order_flow] VPIN calculation skipped for {clean_sym}: {_e_vpin}"
            )

    return OrderFlowSnapshot(
        symbol=clean_sym,
        ltp=ltp,
        market_state=market_state,
        total_buy_qty=total_buy,
        total_sell_qty=total_sell,
        order_book_imbalance=imbalance,
        bid_ask_ratio=bid_ask_ratio,
        micro_price=micro_price,
        spread=spread,
        spread_pct=spread_pct,
        top_bids=top_bids,
        top_asks=top_asks,
        current_cvd=current_cvd,
        cvd_slope_5bar=cvd_slope,
        cvd_divergence=cvd_divergence,
        absorption_detected=absorption_detected,
        conviction_score=conviction,
        recommendation=recommendation,
        vpin=vpin_val if vpin_val is not None else float("nan"),
        toxicity_regime=vpin_regime,
        multi_layer_obi=layer_obi,
        cvd_series=cvd_series,
        hawkes_lambda_buy=float(hawkes_metrics.get("hawkes_lambda_buy", 0.0) or 0.0),
        hawkes_lambda_sell=float(hawkes_metrics.get("hawkes_lambda_sell", 0.0) or 0.0),
        hawkes_surge_ratio=float(hawkes_metrics.get("hawkes_surge_ratio", 1.0) or 1.0),
        hawkes_branching_ratio=float(hawkes_metrics.get("hawkes_branching_ratio", 0.0) or 0.0),
        hawkes_ignition=bool(hawkes_metrics.get("hawkes_ignition", False)),
        hawkes_exhaustion_divergence=bool(
            hawkes_metrics.get("hawkes_exhaustion_divergence", False)
        ),
    )
