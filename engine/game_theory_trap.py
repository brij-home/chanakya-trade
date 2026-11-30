"""
engine/game_theory_trap.py — Institutional Game Theory, Trapped Cohort & Crowding Engine
=======================================================================================
Analyzes second-order market microstructure & positioning bottlenecks where one cohort
becomes forced liquidation fuel for the opposing side:
  1. Trapped Breakout Buyers / Panic Sellers (Sweep + Effort-vs-Result absorption + Delta divergence)
  2. Equal Highs/Lows Stop Clusters (BSL/SSL cascades mined by institutional sweeps)
  3. Order-Book Liquidity Mirages / Fleeing L2 Walls (optional live book state)
  4. Participant OI Crowding Extremes (market/participant_oi.py, FII vs Client divergence)
  5. VPIN Adverse Selection Toxicity
  6. GEX Pin / Negative-Gamma Fuel (explicitly tagged with dealer_inventory_assumption)

Strict Safety & Honesty:
  - Missing OHLCV/OI/VPIN feeds fail neutral/UNAVAILABLE; never fabricate crowding numbers.
  - Spot zero-volume bars skip volume-based effort-vs-result rather than guessing RVOL.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class GameTheoryTrapReport:
    symbol: str
    evaluated_direction: str  # "BULLISH" | "BEARISH"
    trap_detected: bool
    trap_score: int  # 0 to 100
    trapped_cohort: str
    fade_direction: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    recommended_action: str  # "PROCEED" | "CAUTION_DEMOTE" | "HARD_VETO_TRAP" | "FADE_OPPORTUNITY"
    crowding_status: str  # "AVAILABLE" | "UNAVAILABLE"
    assumption_tags: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    provenance: str = "REAL_OHLCV_AND_MICROSTRUCTURE"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def analyze_game_theory_traps(
    symbol: str,
    direction: str = "BULLISH",
    df_bars: Optional[pd.DataFrame] = None,
    *,
    participant_oi: Optional[Any] = None,
    gex_data: Optional[dict[str, Any]] = None,
    orderbook_snapshot: Optional[dict[str, Any]] = None,
    vpin_score: Optional[float] = None,
    spot: float = 0.0,
) -> GameTheoryTrapReport:
    """Evaluate trapped trader cohorts, crowding bottlenecks, and adverse-selection traps."""
    dir_u = "BEARISH" if str(direction).upper() in ("BEARISH", "SHORT", "SELL", "PE") else "BULLISH"
    is_bull = dir_u == "BULLISH"
    trap_score = 0
    flags: list[str] = []
    evidence: list[str] = []
    assumptions: list[str] = []
    trapped_cohort = "NONE"
    fade_dir = "NEUTRAL"
    crowding_status = "UNAVAILABLE"

    # 1. Price/Volume Sweep & Trapped Cohort Absorption
    if df_bars is not None and len(df_bars) >= 12:
        cols = {str(c).lower(): c for c in df_bars.columns}
        if {"open", "high", "low", "close"}.issubset(cols.keys()):
            o = df_bars[cols["open"]].astype(float).values
            h = df_bars[cols["high"]].astype(float).values
            l = df_bars[cols["low"]].astype(float).values
            c = df_bars[cols["close"]].astype(float).values
            v = (
                df_bars[cols["volume"]].astype(float).values
                if "volume" in cols
                else np.zeros(len(df_bars))
            )
            px = float(spot if spot > 0 else c[-1])

            prior_high = float(np.max(h[-12:-2]))
            prior_low = float(np.min(l[-12:-2]))
            last_h, last_l, last_o, last_c = float(h[-1]), float(l[-1]), float(o[-1]), float(c[-1])
            rng = max(last_h - last_l, 1e-6)
            body_ratio = abs(last_c - last_o) / rng

            avg_v = float(np.mean(v[-min(len(v), 21) : -1])) if len(v) >= 6 else 0.0
            has_vol = bool(avg_v > 0 and v[-1] > 0)
            vol_ratio = float(v[-1] / avg_v) if has_vol else 0.0

            # Bull Trap (Trapped Breakout Longs) hurting a BULLISH entry -> BEARISH fade
            upper_wick = (last_h - max(last_o, last_c)) / rng
            lower_wick = (min(last_o, last_c) - last_l) / rng
            bull_trap_sweep = last_h > prior_high and last_c <= prior_high and upper_wick >= 0.40
            bear_trap_sweep = last_l < prior_low and last_c >= prior_low and lower_wick >= 0.40

            has_delta = "delta" in cols and len(df_bars) >= 3
            delta_3b = (
                float(df_bars[cols["delta"]].astype(float).iloc[-3:].sum()) if has_delta else 0.0
            )

            if bull_trap_sweep:
                pts = 38 + (12 if (has_vol and vol_ratio >= 1.35) else 0)
                if is_bull:
                    trap_score += pts
                    flags.append("BULL_TRAP_SWEEP_ABSORPTION")
                    evidence.append(
                        f"Swelled above ₹{prior_high:,.2f} to ₹{last_h:,.2f} then closed back below "
                        f"(upper wick {upper_wick:.0%}) trapping breakout longs."
                    )
                    trapped_cohort = "TRAPPED_BREAKOUT_LONGS"
                    fade_dir = "BEARISH"
                else:
                    # Favorable for BEARISH short: trapped longs provide downward fuel!
                    flags.append("TRAPPED_LONGS_SHORT_FUEL")
                    evidence.append(
                        f"Trapped breakout longs above ₹{prior_high:,.2f} create forced liquidation fuel for shorts."
                    )
                    trapped_cohort = "TRAPPED_BREAKOUT_LONGS"
                    fade_dir = "BEARISH"

            if bear_trap_sweep:
                pts = 38 + (12 if (has_vol and vol_ratio >= 1.35) else 0)
                if not is_bull:
                    trap_score += pts
                    flags.append("BEAR_TRAP_SPRING_ABSORPTION")
                    evidence.append(
                        f"Swept below ₹{prior_low:,.2f} to ₹{last_l:,.2f} then closed back above "
                        f"(lower wick {lower_wick:.0%}) trapping panic shorts."
                    )
                    trapped_cohort = "TRAPPED_BREAKDOWN_SHORTS"
                    fade_dir = "BULLISH"
                else:
                    flags.append("TRAPPED_SHORTS_SQUEEZE_FUEL")
                    evidence.append(
                        f"Trapped breakdown shorts below ₹{prior_low:,.2f} create short-covering fuel for longs."
                    )
                    trapped_cohort = "TRAPPED_BREAKDOWN_SHORTS"
                    fade_dir = "BULLISH"

            # Effort-vs-Result Absorption + Divergent Delta against evaluated direction
            if has_vol and vol_ratio >= 1.5 and body_ratio <= 0.30:
                if is_bull and last_c >= prior_high * 0.995 and (not has_delta or delta_3b < 0):
                    trap_score += 20
                    flags.append("EFFORT_NO_RESULT_BULL_ABSORPTION")
                    evidence.append(
                        f"High volume ({vol_ratio:.1f}x) near resistance with compressed body ({body_ratio:.0%}) signals passive supply."
                    )
                elif (
                    (not is_bull)
                    and last_c <= prior_low * 1.005
                    and (not has_delta or delta_3b > 0)
                ):
                    trap_score += 20
                    flags.append("EFFORT_NO_RESULT_BEAR_ABSORPTION")
                    evidence.append(
                        f"High volume ({vol_ratio:.1f}x) near lows with compressed body ({body_ratio:.0%}) signals passive demand."
                    )

            # Adverse multi-bar delta divergence on breakout attempt
            if has_delta:
                if is_bull and last_c > float(c[-3]) and delta_3b < 0:
                    trap_score += 18
                    flags.append("NEGATIVE_DELTA_BREAKOUT_DIVERGENCE")
                    evidence.append(
                        "3-bar price pushed higher while cumulative delta remained negative."
                    )
                elif (not is_bull) and last_c < float(c[-3]) and delta_3b > 0:
                    trap_score += 18
                    flags.append("POSITIVE_DELTA_BREAKDOWN_DIVERGENCE")
                    evidence.append(
                        "3-bar price dropped while cumulative delta remained net positive."
                    )

            # Resting EQH/EQL pool hazard check
            try:
                from analysis.market_structure import detect_liquidity_pools, find_swing_points

                swings = find_swing_points(df_bars, window=2)
                pools = detect_liquidity_pools(swings, atr_val=rng)
                for p in pools:
                    if (
                        is_bull
                        and p.type == "EQH"
                        and px < p.level
                        and (p.level - px) / max(px, 1e-6) <= 0.0025
                    ):
                        flags.append("STOP_CLUSTER_EQH_MAGNET_AHEAD")
                    elif (
                        (not is_bull)
                        and p.type == "EQL"
                        and px > p.level
                        and (px - p.level) / max(px, 1e-6) <= 0.0025
                    ):
                        flags.append("STOP_CLUSTER_EQL_MAGNET_BELOW")
            except (ImportError, ValueError, TypeError, AttributeError) as exc_lp:
                logger.debug(f"[game_theory_trap] Liquidity pool check skipped: {exc_lp}")

    # 2. L2 Order Book Mirage / Fleeing Wall Check (Optional real snapshot only)
    if isinstance(orderbook_snapshot, dict) and orderbook_snapshot:
        if orderbook_snapshot.get("fleeing_bid_wall") and is_bull:
            trap_score += 22
            flags.append("L2_FLEEING_BID_MIRAGE")
            evidence.append(
                "L2 bid liquidity wall pulled while price probed highs (spoof support risk)."
            )
        elif orderbook_snapshot.get("fleeing_ask_wall") and not is_bull:
            trap_score += 22
            flags.append("L2_FLEEING_ASK_MIRAGE")
            evidence.append(
                "L2 ask liquidity wall pulled while price probed lows (spoof resistance risk)."
            )

    # 3. Participant OI Crowding (Strictly honest if UNAVAILABLE)
    if (
        participant_oi is not None
        and getattr(participant_oi, "status", "UNAVAILABLE") == "AVAILABLE"
    ):
        crowding_status = "AVAILABLE"
        fii_lr = float(getattr(participant_oi, "fii_index_long_ratio", 0.5) or 0.5)
        client_net = int(getattr(participant_oi, "client_net_index_futures", 0) or 0)
        pro_pcr = float(getattr(participant_oi, "pro_index_pcr", 1.0) or 1.0)
        client_pcr = float(getattr(participant_oi, "client_index_pcr", 1.0) or 1.0)

        if fii_lr >= 0.78 and not is_bull:
            flags.append("CROWDED_FII_LONGS_SHORT_EXPOSED")
            evidence.append(f"FII Index Long ratio overcrowded ({fii_lr:.0%}).")
        elif fii_lr >= 0.78 and is_bull and client_net > 0 and client_pcr < 0.75:
            trap_score += 18
            flags.append("CROWDED_RETAIL_AND_FII_EUPHORIA")
            trapped_cohort = (
                trapped_cohort if trapped_cohort != "NONE" else "CROWDED_RETAIL_CALL_BUYERS"
            )
            evidence.append(
                f"Crowded bullish consensus (FII Long={fii_lr:.0%}, Client PCR={client_pcr:.2f})."
            )
        elif fii_lr <= 0.22 and not is_bull:
            trap_score += 18
            flags.append("EXTREME_FII_SHORT_SQUEEZE_HAZARD")
            evidence.append(
                f"FII heavily net short ({fii_lr:.0%} long ratio) — short-squeeze asymmetry high."
            )
        if (pro_pcr - client_pcr) >= 0.35 and is_bull:
            trap_score += 12
            flags.append("PRO_VS_CLIENT_OPTION_DIVERGENCE")
            evidence.append(
                "Proprietary desks hedging puts while retail clients skew toward calls."
            )

    # 4. VPIN Adverse Selection Toxicity
    if vpin_score is not None and float(vpin_score) >= 0.72:
        trap_score += 20
        flags.append("HIGH_VPIN_ADVERSE_SELECTION")
        evidence.append(
            f"Elevated VPIN toxicity ({float(vpin_score):.2f} >= 0.72) signals informed order-flow imbalance."
        )

    # 5. GEX Pin / Gamma Regime (Explicit dealer inventory assumption tag)
    if isinstance(gex_data, dict) and gex_data:
        assumptions.append("dealer_inventory_assumption:DEALER_SHORT_RETAIL_OPTION_PROXY")
        g_reg = str(gex_data.get("gamma_regime") or "").upper()
        if "POSITIVE" in g_reg and (spot or 0.0) > 0:
            cw = float(gex_data.get("call_wall") or gex_data.get("gex_call_wall") or 0.0)
            pw = float(gex_data.get("put_wall") or gex_data.get("gex_put_wall") or 0.0)
            if is_bull and cw > spot and (cw - spot) / spot <= 0.0035:
                trap_score += 20
                flags.append("POSITIVE_GAMMA_CALL_PIN_TRAP")
                evidence.append(
                    f"Positive-GEX Call Wall ₹{cw:,.0f} (<0.35% overhead) creates dealer hedging pin."
                )
            elif (not is_bull) and pw > 0 and spot > pw and (spot - pw) / spot <= 0.0035:
                trap_score += 20
                flags.append("POSITIVE_GAMMA_PUT_PIN_TRAP")
                evidence.append(
                    f"Positive-GEX Put Wall ₹{pw:,.0f} (<0.35% below) creates dealer hedging floor."
                )

    trap_score = min(100, trap_score)
    trap_detected = bool(trap_score >= 38)
    if trap_score >= 60:
        rec = "HARD_VETO_TRAP"
    elif trap_detected:
        rec = "CAUTION_DEMOTE"
    elif fade_dir == dir_u and ("TRAPPED_" in trapped_cohort):
        rec = "FADE_OPPORTUNITY"
    else:
        rec = "PROCEED"

    return GameTheoryTrapReport(
        symbol=symbol,
        evaluated_direction=dir_u,
        trap_detected=trap_detected,
        trap_score=trap_score,
        trapped_cohort=trapped_cohort,
        fade_direction=fade_dir,
        recommended_action=rec,
        crowding_status=crowding_status,
        assumption_tags=assumptions,
        flags=flags,
        evidence=evidence or ["No active game-theory trap or crowding bottleneck detected."],
    )
