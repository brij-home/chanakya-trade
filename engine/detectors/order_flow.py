"""
engine/detectors/order_flow.py
──────────────────────────────
Institutional Order Flow & Multi-Bar Cumulative Volume Delta (CVD) Divergence Detector.

Detects hidden institutional accumulation and distribution across real tick-level
and multi-bar delta structures:
1. BULLISH_ABSORPTION_DIVERGENCE:
   Price retests or sweeps a prior swing low while multi-bar CVD forms a Higher Low
   and short-horizon bar delta slope flips positive (passive limit bids absorbing selling).
2. BEARISH_EXHAUSTION_DIVERGENCE:
   Price pushes to or sweeps a prior swing high while multi-bar CVD forms a Lower High
   and short-horizon bar delta slope turns negative (smart money distribution).
3. EFFORT_VS_RESULT_ABSORPTION:
   Abnormal |bar_delta| on narrow-spread candle at structural swing boundary.

Zero Fabrication & Zero-Volume Spot Guard:
  - Fails closed (`delta_source="NONE"`) when bars contain zero traded volume.
  - Explicitly distinguishes `"REAL_TAKER_DELTA"` (tick/aggressor classified columns)
    from `"OHLCV_CLV_PROXY"` (candle microstructure approximation).
  - For zero-volume Spot Indices (`NIFTY`, `BANKNIFTY`, `SENSEX`, etc.), resolves
    read-only Front-Month Futures + Constituent flow via `engine.index_flow_proxy`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

import numpy as np
import pandas as pd

from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import AutoAlert
from engine.option_resolver import is_index_symbol, resolve_option_contract

if TYPE_CHECKING:
    from engine.detection_context import DetectionContext

logger = logging.getLogger("engine.detectors.order_flow")


def compute_bar_volume_delta(
    open_p: float, high_p: float, low_p: float, close_p: float, volume: float
) -> tuple[float, float, float]:
    """
    Computes aggressive buyer vs seller volume decomposition from candle OHLCV proxy.
    Respects body closing direction when upper/lower wicks do not show counter-absorption.
    Returns: (buyer_volume, seller_volume, net_delta)
    """
    if volume <= 0:
        return 0.0, 0.0, 0.0

    candle_range = max(0.01, high_p - low_p)
    clv_buy = max(0.05, min(0.95, (close_p - low_p) / candle_range))
    clv_sell = max(0.05, min(0.95, (high_p - close_p) / candle_range))

    # Penalize strong directional red bars that close lower without significant lower-wick rejection
    lower_wick_ratio = max(0.0, min(open_p, close_p) - low_p) / candle_range
    upper_wick_ratio = max(0.0, high_p - max(open_p, close_p)) / candle_range
    if close_p < open_p and lower_wick_ratio < 0.25:
        clv_sell = max(clv_sell, 0.65)
        clv_buy = min(clv_buy, 0.35)
    elif close_p > open_p and upper_wick_ratio < 0.25:
        clv_buy = max(clv_buy, 0.65)
        clv_sell = min(clv_sell, 0.35)

    norm = clv_buy + clv_sell
    b_vol = volume * (clv_buy / norm)
    s_vol = volume * (clv_sell / norm)
    net_delta = b_vol - s_vol
    return b_vol, s_vol, net_delta


def _causal_pivot_extremes(
    highs: np.ndarray, lows: np.ndarray, end_idx: int, window: int = 2
) -> tuple[list[int], list[int]]:
    """Return causally confirmed swing high & low indices strictly <= end_idx (pivot_idx + window <= end_idx)."""
    swing_highs: list[int] = []
    swing_lows: list[int] = []
    max_pivot = end_idx - window
    for p in range(window, max_pivot + 1):
        w_h = highs[p - window : p + window + 1]
        w_l = lows[p - window : p + window + 1]
        if highs[p] == float(np.max(w_h)) and float(np.sum(w_h == highs[p])) == 1:
            swing_highs.append(p)
        if lows[p] == float(np.min(w_l)) and float(np.sum(w_l == lows[p])) == 1:
            swing_lows.append(p)
    return swing_highs, swing_lows


def compute_order_flow_cvd_divergence(
    df: pd.DataFrame,
    curr_p: float,
    lookback_bars: int = 12,
    symbol: Optional[str] = None,
) -> dict[str, Any]:
    """
    Institutional Multi-Bar Cumulative Volume Delta (CVD) Divergence & Absorption Engine.
    Uses real Lee-Ready taker delta columns when present; falls back cleanly to explicitly
    tagged `OHLCV_CLV_PROXY` only when non-zero traded volume exists (never fakes delta on zero volume).
    """
    empty_res: dict[str, Any] = {
        "is_bullish_absorption": False,
        "is_bearish_exhaustion": False,
        "cvd_divergence_ratio": 1.0,
        "current_cvd": 0.0,
        "prior_cvd": 0.0,
        "prior_low_p": 0.0,
        "prior_high_p": 0.0,
        "delta_source": "NONE",
        "delta_provenance": "UNAVAILABLE",
        "last_delta": 0.0,
        "cvd_slope_3b": 0.0,
        "cvd_slope_5b": 0.0,
        "effort_vs_result_ratio": 1.0,
        "multi_bar_delta_turn": "NONE",
    }
    if df is None or len(df) < 12:
        return empty_res

    work_df = df
    flow_prov = ""
    if symbol and is_index_symbol(canonical_alert_symbol(symbol)):
        try:
            from engine.index_flow_proxy import resolve_index_flow_dataframe

            work_df, flow_prov, _ = resolve_index_flow_dataframe(
                symbol, df, allow_rest_futures=True
            )
            if work_df is None or len(work_df) < 12:
                return empty_res
        except Exception:
            work_df = df

    cols = {str(c).lower(): c for c in work_df.columns}
    if not all(k in cols for k in ("open", "high", "low", "close", "volume")):
        return empty_res

    o = work_df[cols["open"]].to_numpy(dtype=float)
    h = work_df[cols["high"]].to_numpy(dtype=float)
    l = work_df[cols["low"]].to_numpy(dtype=float)
    c = work_df[cols["close"]].to_numpy(dtype=float)
    v = work_df[cols["volume"]].to_numpy(dtype=float)

    if float(np.sum(np.clip(v, 0.0, None))) <= 0.0:
        return empty_res

    n = len(c)
    has_real_delta = False
    deltas = np.zeros(n)

    if "delta" in cols:
        delta_vals = work_df[cols["delta"]].to_numpy(dtype=float)
        if np.any(delta_vals != 0):
            deltas = delta_vals
            has_real_delta = True
    elif "buy_volume" in cols and "sell_volume" in cols:
        b_vals = work_df[cols["buy_volume"]].to_numpy(dtype=float)
        s_vals = work_df[cols["sell_volume"]].to_numpy(dtype=float)
        delta_vals = b_vals - s_vals
        if np.any(delta_vals != 0):
            deltas = delta_vals
            has_real_delta = True

    if not has_real_delta:
        for i in range(n):
            _, _, d = compute_bar_volume_delta(o[i], h[i], l[i], c[i], v[i])
            deltas[i] = d

    if "cvd" in cols and has_real_delta:
        cvd_raw = work_df[cols["cvd"]].to_numpy(dtype=float)
        cvd = cvd_raw if np.any(cvd_raw != 0) else np.cumsum(deltas)
    else:
        cvd = np.cumsum(deltas)

    # Multi-bar delta slopes & effort-vs-result
    cvd_slope_3b = round(float(np.sum(deltas[-3:])), 2) if n >= 3 else round(float(deltas[-1]), 2)
    cvd_slope_5b = round(float(np.sum(deltas[-5:])), 2) if n >= 5 else cvd_slope_3b
    prior_3b = float(np.sum(deltas[-6:-3])) if n >= 6 else 0.0

    delta_turn = "NONE"
    if prior_3b < 0 and cvd_slope_3b > 0:
        delta_turn = "BULLISH_DELTA_TURN"
    elif prior_3b > 0 and cvd_slope_3b < 0:
        delta_turn = "BEARISH_DELTA_TURN"

    bodies = np.abs(c - o)
    avg_body = float(np.mean(bodies[max(0, n - 12) : n])) or 1.0
    avg_abs_delta = float(np.mean(np.abs(deltas[max(0, n - 12) : n]))) or 1.0
    rel_delta = abs(float(deltas[-1])) / max(1e-6, avg_abs_delta)
    rel_body = abs(float(c[-1] - o[-1])) / max(1e-6, avg_body)
    effort_vs_result = round(rel_delta / max(0.25, rel_body), 2)

    lookback = min(max(lookback_bars, 8), n - 2)
    recent_low_idx = int(np.argmin(l[-lookback:-1])) + (n - lookback)
    recent_high_idx = int(np.argmax(h[-lookback:-1])) + (n - lookback)

    # Refine prior pivot using strictly causal confirmed swing pivots when >= 2 pivots exist
    piv_h, piv_l = _causal_pivot_extremes(h, l, end_idx=n - 1, window=2)
    ref_low_idx = piv_l[-1] if (piv_l and (n - 1 - piv_l[-1]) >= 2) else recent_low_idx
    ref_high_idx = piv_h[-1] if (piv_h and (n - 1 - piv_h[-1]) >= 2) else recent_high_idx
    # Include the lowest/highest prior extreme so single sharp sweeps in shorter buffers are also caught cleanly
    if l[recent_low_idx] <= l[ref_low_idx]:
        ref_low_idx = recent_low_idx
    if h[recent_high_idx] >= h[ref_high_idx]:
        ref_high_idx = recent_high_idx

    curr_cvd = float(cvd[-1])
    prior_low_p = float(l[ref_low_idx])
    prior_low_cvd = float(cvd[ref_low_idx])
    prior_high_p = float(h[ref_high_idx])
    prior_high_cvd = float(cvd[ref_high_idx])

    is_bull = False
    is_bear = False
    cvd_ratio = 1.0

    # Bullish Absorption Divergence: price tests/sweeps prior low, CVD prints Higher Low & recent flow stabilizes
    if curr_p <= prior_low_p * 1.002 and curr_cvd > prior_low_cvd:
        has_recent_buy_impulse = (
            float(deltas[-1]) > 0 or cvd_slope_3b > 0 or effort_vs_result >= 1.5
        )
        if prior_low_cvd < 0:
            delta_improvement = curr_cvd - prior_low_cvd
            absorption_pct = delta_improvement / max(1.0, abs(prior_low_cvd))
            cvd_ratio = round(1.0 + absorption_pct, 2)
            if has_recent_buy_impulse and (
                absorption_pct >= 0.20 or curr_cvd > 0 or has_real_delta
            ):
                is_bull = True
        else:
            cvd_ratio = round(curr_cvd / max(1.0, prior_low_cvd), 2)
            if has_recent_buy_impulse and (cvd_ratio >= 1.20 or (has_real_delta and curr_cvd > 0)):
                is_bull = True

    # Bearish Exhaustion Divergence: price tests/sweeps prior high, CVD prints Lower High & recent flow turns heavy
    if curr_p >= prior_high_p * 0.998 and curr_cvd < prior_high_cvd:
        has_recent_sell_impulse = (
            float(deltas[-1]) < 0 or cvd_slope_3b < 0 or effort_vs_result >= 1.5
        )
        if prior_high_cvd > 0:
            delta_decay = prior_high_cvd - curr_cvd
            exhaustion_pct = delta_decay / max(1.0, abs(prior_high_cvd))
            if not is_bull:
                cvd_ratio = round(1.0 + exhaustion_pct, 2)
            if has_recent_sell_impulse and (
                exhaustion_pct >= 0.15 or curr_cvd < 0 or has_real_delta
            ):
                is_bear = True
        elif has_recent_sell_impulse:
            is_bear = True

    is_proxy_prov = "PROXY" in str(flow_prov or "").upper()
    if has_real_delta and not is_proxy_prov:
        delta_source = "REAL_TAKER_DELTA"
        delta_prov = flow_prov or "REAL_TAKER_DELTA"
    else:
        delta_source = "ESTIMATED_WICK_MICROSTRUCTURE"
        delta_prov = flow_prov or "OHLCV_CLV_PROXY"

    return {
        "is_bullish_absorption": is_bull,
        "is_bearish_exhaustion": is_bear,
        "cvd_divergence_ratio": cvd_ratio,
        "current_cvd": round(curr_cvd, 2),
        "prior_cvd": round(prior_low_cvd if is_bull else prior_high_cvd, 2),
        "prior_low_p": prior_low_p,
        "prior_high_p": prior_high_p,
        "delta_source": delta_source,
        "delta_provenance": delta_prov,
        "last_delta": round(float(deltas[-1]), 2),
        "cvd_slope_3b": cvd_slope_3b,
        "cvd_slope_5b": cvd_slope_5b,
        "effort_vs_result_ratio": effort_vs_result,
        "multi_bar_delta_turn": delta_turn,
    }


def detect_order_flow_divergence(ctx: DetectionContext) -> list[AutoAlert]:
    """
    Evaluates 5-minute / 15-minute candles for institutional Multi-Bar CVD divergence,
    backed by Spot-Index Futures proxy for zero-volume indices and mapped cleanly to Option contracts for F&O.
    """
    canonical_sym = canonical_alert_symbol(ctx.symbol)
    raw_df = (
        ctx.candles_5m
        if ctx.candles_5m is not None and len(ctx.candles_5m) >= 12
        else ctx.candles_15m
    )

    df = raw_df
    proxy_prov = ""
    if is_index_symbol(canonical_sym):
        from engine.index_flow_proxy import resolve_index_flow_dataframe

        df, proxy_prov, _ = resolve_index_flow_dataframe(canonical_sym, raw_df, timeframe="5m")

    if df is None or len(df) < 12:
        return []

    curr_p = (
        ctx.ltp
        if ctx.ltp > 0
        else float(df["close" if "close" in df.columns else "Close"].iloc[-1])
    )
    of_data = compute_order_flow_cvd_divergence(df, curr_p, symbol=canonical_sym)
    if of_data.get("delta_source") == "NONE":
        return []

    alerts: list[AutoAlert] = []
    is_fno = ctx.segment in ("FNO_INDEX", "FNO_STOCK", "NFO", "BFO") or is_index_symbol(
        canonical_sym
    )

    def _build_div_alert(is_bull_sig: bool) -> AutoAlert:
        direction = "BULLISH" if is_bull_sig else "BEARISH"
        variant = "bull-absorb" if is_bull_sig else "bear-exhaust"
        pattern = "BULLISH_ABSORPTION" if is_bull_sig else "BEARISH_EXHAUSTION"
        prior_lvl = of_data["prior_low_p"] if is_bull_sig else of_data["prior_high_p"]
        prior_cvd = of_data["prior_cvd"]
        curr_cvd = of_data["current_cvd"]
        cvd_div_ratio = of_data["cvd_divergence_ratio"]

        sl_spot = ctx.get_dynamic_stop_loss(direction=direction, multiplier=1.2)
        risk_spot = max(0.5, (curr_p - sl_spot) if is_bull_sig else (sl_spot - curr_p))
        t1_spot = (
            round(curr_p + (2.0 * risk_spot), 2)
            if is_bull_sig
            else round(curr_p - (2.0 * risk_spot), 2)
        )
        t2_spot = (
            round(curr_p + (4.0 * risk_spot), 2)
            if is_bull_sig
            else round(curr_p - (4.0 * risk_spot), 2)
        )
        runner_spot = (
            round(curr_p + (6.0 * risk_spot), 2)
            if is_bull_sig
            else round(curr_p - (6.0 * risk_spot), 2)
        )

        opt_plan = None
        if is_fno:
            try:
                opt_plan = resolve_option_contract(
                    symbol=canonical_sym,
                    spot=curr_p,
                    direction=direction,
                    underlying_sl=sl_spot,
                    underlying_target=t1_spot,
                    prefer_options=True,
                )
            except Exception as e_opt:
                logger.debug(
                    f"[OrderFlowDivergence] Option resolution skipped for {canonical_sym}: {e_opt}"
                )

        has_opt = opt_plan is not None and getattr(opt_plan, "entry_premium", 0) > 0
        exec_ltp = opt_plan.entry_premium if has_opt else curr_p
        exec_sl = opt_plan.sl_premium if has_opt else sl_spot
        exec_t1 = opt_plan.t1_premium if has_opt else t1_spot
        exec_t2 = opt_plan.t2_premium if has_opt else t2_spot
        exec_runner = opt_plan.t3_premium if has_opt else runner_spot

        ticket = ctx.build_execution_ticket(
            stop_loss=sl_spot,
            target_price=t1_spot,
            direction=direction,
            alert_type="ORDER_FLOW_DIVERGENCE",
        )
        conf_base = 86.0 if is_bull_sig else 84.0
        if (
            of_data.get("delta_provenance") in ("OHLCV_CLV_PROXY", "UNAVAILABLE")
            or of_data.get("delta_source") == "ESTIMATED_WICK_MICROSTRUCTURE"
        ):
            conf_base -= 4.0

        alert_id = generate_alert_id(canonical_sym, "ORDER_FLOW_DIVERGENCE", variant=variant)
        return AutoAlert(
            alert_id=alert_id,
            symbol=ctx.symbol,
            exchange=("BFO" if canonical_sym in ("SENSEX", "BANKEX") else "NFO")
            if has_opt
            else ctx.exchange,
            segment=ctx.segment,
            alert_type="ORDER_FLOW_DIVERGENCE",
            stage="IGNITED",
            direction=direction,
            headline=(
                f"{canonical_sym} Institutional {'Bullish Absorption' if is_bull_sig else 'Bearish Exhaustion'} "
                f"(Multi-Bar CVD Divergence)"
            ),
            summary=(
                f"Price tested swing {'low' if is_bull_sig else 'high'} {prior_lvl:.2f} while multi-bar CVD printed "
                f"{'Higher Low' if is_bull_sig else 'Lower High'} (ratio {cvd_div_ratio:.2f}x, "
                f"slope_3b={of_data['cvd_slope_3b']:+.0f}, prov={proxy_prov or of_data['delta_provenance']})."
            ),
            ltp=exec_ltp,
            underlying_spot=curr_p,
            trigger_level=exec_ltp,
            target_level=exec_t1,
            stop_loss=exec_sl,
            contract_symbol=opt_plan.contract_symbol if has_opt else None,
            strike=opt_plan.strike if has_opt else None,
            option_type=opt_plan.option_type if has_opt else None,
            option_premium=exec_ltp if has_opt else None,
            lot_size=opt_plan.lot_size if has_opt else 1,
            confidence=conf_base,
            metrics={
                "cvd_divergence_ratio": cvd_div_ratio,
                "current_cvd": round(curr_cvd, 1),
                "prior_cvd": round(prior_cvd, 1),
                "cvd_slope_3b": of_data["cvd_slope_3b"],
                "cvd_slope_5b": of_data["cvd_slope_5b"],
                "effort_vs_result_ratio": of_data["effort_vs_result_ratio"],
                "multi_bar_delta_turn": of_data["multi_bar_delta_turn"],
                "delta_source": of_data["delta_source"],
                "delta_provenance": proxy_prov or of_data["delta_provenance"],
                "structural_location": [
                    "SWING_LOW_SWEEP" if is_bull_sig else "SWING_HIGH_SWEEP",
                    "MULTI_BAR_CVD_PIVOT",
                ],
                "underlying_sl": sl_spot,
                "underlying_target": t1_spot,
                "pattern": pattern,
                "r_multiple_t1": 2.0,
                "r_multiple_t2": 4.0,
            },
            actionable_plan={
                "action": ("BUY CE" if is_bull_sig else "BUY PE")
                if has_opt
                else ("BUY" if is_bull_sig else "SELL"),
                "instrument_type": "OPTION" if has_opt else "SPOT",
                "contract": opt_plan.contract_symbol if has_opt else None,
                "entry_zone": (
                    f"{exec_ltp:.2f} - {exec_ltp * 1.003:.2f}"
                    if is_bull_sig
                    else f"{exec_ltp * 0.997:.2f} - {exec_ltp:.2f}"
                ),
                "invalidation_stop": exec_sl,
                "spot_invalidation_anchor": sl_spot,
                "target_1": exec_t1,
                "target_2": exec_t2,
                "runner_target": exec_runner,
                "execution_ticket": ticket,
            },
        )

    if of_data["is_bullish_absorption"]:
        alerts.append(_build_div_alert(is_bull_sig=True))

    if of_data["is_bearish_exhaustion"]:
        alerts.append(_build_div_alert(is_bull_sig=False))

    return alerts


class OrderFlowDivergenceDetector:
    """Class wrapper conforming to the BaseDetector protocol."""

    detector_slug: str = "order_flow_divergence"
    detector_name: str = "Institutional Order Flow & Multi-Bar CVD Divergence Detector"
    supported_segments: tuple[str, ...] = (
        "FNO_INDEX",
        "FNO_STOCK",
        "EQUITY",
        "NFO",
        "COMMODITY",
        "CRYPTO",
    )

    def detect(self, ctx: DetectionContext) -> list[AutoAlert]:
        return detect_order_flow_divergence(ctx)
