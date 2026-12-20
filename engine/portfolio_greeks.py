"""
engine/portfolio_greeks.py
──────────────────────────
Unified Institutional Greek Portfolio Risk Surface & Stress Testing Engine.

Aggregates individual position Greeks (Delta, Gamma, Theta, Vega) across Equity and F&O derivatives
into a cohesive portfolio-level risk surface.

Capabilities:
1. Net Greek Aggregation:
   - Net Delta: Expressed in canonical benchmark contract equivalents (e.g. NIFTY units).
   - Net Gamma: Acceleration risk to market gapping.
   - Net Theta: Daily portfolio theta bleed / collection in INR.
   - Net Vega: INR sensitivity per 1.0 point India VIX shock.
2. Multi-Scenario Stress Testing:
   - Index gap shocks: -2.5%, -1.5%, +1.5%, +2.5%.
   - Volatility shock: +25% VIX spike (Black Swan), -15% IV crush.
3. Autonomous Delta-Neutral Hedging Advisory:
   - Generates exact counter-trend defined-risk spread parameters to neutralize excessive delta exposure.
"""

from __future__ import annotations

import re

from dataclasses import asdict, dataclass, field
import logging
import math
from typing import Any, Literal, Optional

logger = logging.getLogger("engine.portfolio_greeks")

DeltaPosture = Literal["BULLISH", "BEARISH", "NEUTRAL", "EXTREME_LONG", "EXTREME_SHORT"]
ThetaStatus = Literal["HEALTHY_INCOME", "ACCEPTABLE_DECAY", "HAZARDOUS_THETA_CLIFF"]


@dataclass
class PositionGreek:
    """Individual position Greek profile."""

    symbol: str
    underlying: str
    instrument_type: str  # "EQUITY" | "CE" | "PE" | "FUT"
    quantity: int
    lots: int
    delta: float
    gamma: float
    theta_daily_inr: float
    vega_inr: float
    ltp: float


@dataclass
class PortfolioGreekSnapshot:
    """Consolidated institutional Greek surface and stress test report."""

    net_delta_nifty_eq: float
    net_gamma: float
    net_theta_daily_inr: float
    net_vega_inr: float
    total_capital_deployed_inr: float
    positions_count: int
    delta_posture: DeltaPosture
    theta_status: ThetaStatus
    stress_tests: dict[str, Optional[float]] = field(default_factory=dict)
    hedging_recommendation: Optional[dict[str, Any]] = None
    positions: list[PositionGreek] = field(default_factory=list)
    vix_used: Optional[float] = None
    vix_source: str = "UNAVAILABLE"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["positions"] = [asdict(p) for p in self.positions]
        return d


def estimate_contract_delta(
    instrument_type: str,
    spot_price: float,
    strike: Optional[float] = None,
    dte: int = 7,
    iv: float = 0.15,
) -> tuple[float, float, float, float]:
    """Compute European Black-Scholes Greeks via ``market.option_pricing_kernel`` SSOT."""
    norm_type = instrument_type.upper().strip()
    if norm_type in ("EQUITY", "EQ", "FUT", "FUTURES"):
        return 1.0, 0.0, 0.0, 0.0

    if not strike or strike <= 0 or spot_price <= 0:
        return 0.5 if norm_type == "CE" else -0.5, 0.001, -2.5, 12.0

    from config.constants import RISK_FREE_RATE
    from market.option_pricing_kernel import black_scholes_greeks_raw

    try:
        t_years = max(0.5, float(dte)) / 365.0
        vol = max(0.05, float(iv))
        raw = black_scholes_greeks_raw(
            spot_price,
            float(strike),
            t_years,
            vol,
            rate=RISK_FREE_RATE,
            option_type=norm_type,
        )
        return (
            round(float(raw["delta"]), 3),
            round(float(raw["gamma"]), 5),
            round(float(raw["theta"]), 2),
            round(float(raw["vega"]), 2),
        )
    except Exception as exc_bs:
        logger.warning(f"[PortfolioGreeks] Black-Scholes calculation failed: {exc_bs}")
        return 0.0, 0.0, 0.0, 0.0


def _solve_implied_vol_bisect(
    opt_type: str,
    spot_price: float,
    strike: float,
    dte: int,
    market_price: float,
) -> Optional[float]:
    """Derive implied volatility delegating to ``market.option_pricing_kernel`` SSOT."""
    if spot_price <= 0 or strike <= 0 or market_price <= 0:
        return None
    try:
        from config.constants import RISK_FREE_RATE
        from market.option_pricing_kernel import solve_implied_vol_black76

        t_years = max(0.5, float(dte)) / 365.0
        forward = float(spot_price) * math.exp(RISK_FREE_RATE * t_years)
        iv = solve_implied_vol_black76(
            market_price,
            forward,
            strike,
            max(0.5, float(dte)),
            option_type=opt_type,
            risk_free_rate=RISK_FREE_RATE,
            min_sigma=0.03,
            max_sigma=2.00,
        )
        return round(float(iv), 4) if iv is not None else None
    except Exception:
        return None


def calculate_portfolio_greeks(
    positions: list[dict[str, Any]],
    spot_map: Optional[dict[str, float]] = None,
    vix: Optional[float] = None,
    nifty_spot: Optional[float] = None,
) -> PortfolioGreekSnapshot:
    """
    Aggregates open positions into a unified Greek risk surface.
    Resolves live VIX dynamically when omitted; never substitutes hardcoded VIX defaults.
    """
    resolved_vix: Optional[float] = None
    vix_source = "UNAVAILABLE"
    if vix is not None and float(vix) > 0:
        resolved_vix = float(vix)
        vix_source = "EXPLICIT"
    else:
        try:
            from market.quotes import get_quote

            q_vix = get_quote(["NSE:INDIAVIX-INDEX"], ws_only=True, auto_subscribe=False) or {}
            vq = q_vix.get("NSE:INDIAVIX-INDEX") or next(iter(q_vix.values()), None)
            val = float(getattr(vq, "last_price", 0.0) or 0.0) if vq else 0.0
            if val <= 0:
                from market.indices import get_vix

                val = float(get_vix() or 0.0)
            if val > 0:
                resolved_vix = val
                vix_source = "LIVE"
        except Exception as e_vix:
            logger.debug(f"[PortfolioGreeks] Live India VIX unavailable: {e_vix}")
    if nifty_spot is None or nifty_spot <= 0:
        try:
            from market.contract_selection import fresh_underlying_price

            dyn_nifty = fresh_underlying_price("NIFTY")
            nifty_spot = float(dyn_nifty) if dyn_nifty and dyn_nifty > 0 else 0.0
        except Exception:
            nifty_spot = 0.0
        if nifty_spot <= 0 and spot_map:
            nifty_spot = float(spot_map.get("NIFTY") or 0.0)

    spots = spot_map or {}
    parsed_positions: list[PositionGreek] = []

    total_capital = 0.0
    agg_delta_value = 0.0
    agg_gamma = 0.0
    agg_theta_daily_inr = 0.0
    agg_vega_inr = 0.0

    for pos in positions:
        sym = str(pos.get("symbol") or "").upper()
        underlying = str(pos.get("underlying") or sym).upper()
        sym_up = sym.upper()
        explicit_type = pos.get("instrument_type") or pos.get("option_type")
        if explicit_type:
            inst_type = str(explicit_type).upper()
        elif re.search(r"\d+(CE|PE)$", sym_up):
            inst_type = "CE" if sym_up.endswith("CE") else "PE"
        elif sym_up.endswith("FUT"):
            inst_type = "FUT"
        else:
            inst_type = "EQUITY"
        qty = int(pos.get("quantity") or pos.get("shares") or 0)
        lots = int(pos.get("lots") or 1)
        ltp = float(pos.get("ltp") or pos.get("price") or 0.0)
        strike = float(pos.get("strike") or 0.0) if pos.get("strike") else None
        dte = int(pos.get("dte") or 7)
        raw_iv = pos.get("iv")
        iv: Optional[float] = float(raw_iv) if raw_iv is not None and float(raw_iv) > 0 else None
        if iv is None and resolved_vix is not None and resolved_vix > 0:
            iv = resolved_vix / 100.0

        # Resolve underlying spot price accurately
        spot_p = spots.get(underlying) or spots.get(sym)
        if not spot_p or spot_p <= 0:
            try:
                from market.contract_selection import fresh_underlying_price

                resolved_spot = fresh_underlying_price(underlying) or fresh_underlying_price(sym)
                if resolved_spot and resolved_spot > 0:
                    spot_p = float(resolved_spot)
            except Exception as e_spot:
                logger.debug(f"[portfolio_greeks] Underlying spot resolution suppressed: {e_spot}")
        if not spot_p or spot_p <= 0:
            if strike and strike > 0:
                spot_p = strike  # ATM proxy
            elif ("NIFTY" in underlying or "NIFTY" in sym) and nifty_spot and nifty_spot > 0:
                spot_p = nifty_spot
            else:
                spot_p = ltp or nifty_spot or 1.0

        if (
            iv is None
            and inst_type in ("CE", "PE")
            and ltp > 0
            and strike
            and strike > 0
            and spot_p > 0
        ):
            iv = _solve_implied_vol_bisect(inst_type, spot_p, strike, dte, ltp)

        d, g, th, vg = estimate_contract_delta(
            instrument_type=inst_type,
            spot_price=spot_p,
            strike=strike,
            dte=dte,
            iv=iv if iv is not None and iv > 0 else 0.15,
        )

        pos_capital = abs(qty) * ltp
        total_capital += pos_capital

        pos_theta_inr = th * qty
        pos_vega_inr = vg * qty

        # Delta exposure in INR
        delta_inr = d * qty * spot_p
        agg_delta_value += delta_inr
        agg_gamma += g * qty
        agg_theta_daily_inr += pos_theta_inr
        agg_vega_inr += pos_vega_inr

        parsed_positions.append(
            PositionGreek(
                symbol=sym,
                underlying=underlying,
                instrument_type=inst_type,
                quantity=qty,
                lots=lots,
                delta=d,
                gamma=g,
                theta_daily_inr=round(pos_theta_inr, 2),
                vega_inr=round(pos_vega_inr, 2),
                ltp=ltp,
            )
        )

    # Convert Net Delta Value into NIFTY contract equivalents using canonical exchange lot master
    try:
        from market.instruments import get_fno_lot_size

        nifty_lot_size = float(get_fno_lot_size("NIFTY") or 0.0)
    except Exception as e_lot:
        logger.debug(f"[PortfolioGreeks] Canonical NIFTY lot lookup unavailable: {e_lot}")
        nifty_lot_size = 0.0
    nifty_lot_val = nifty_lot_size * nifty_spot
    net_delta_nifty_eq = round(agg_delta_value / nifty_lot_val, 2) if nifty_lot_val > 0 else 0.0

    # Classify Posture
    if net_delta_nifty_eq > 5.0:
        delta_posture: DeltaPosture = "EXTREME_LONG"
    elif net_delta_nifty_eq > 1.2:
        delta_posture = "BULLISH"
    elif net_delta_nifty_eq < -5.0:
        delta_posture = "EXTREME_SHORT"
    elif net_delta_nifty_eq < -1.2:
        delta_posture = "BEARISH"
    else:
        delta_posture = "NEUTRAL"

    # Classify Theta burn
    if agg_theta_daily_inr > 0:
        theta_status: ThetaStatus = "HEALTHY_INCOME"
    elif agg_theta_daily_inr < -3000.0:
        theta_status = "HAZARDOUS_THETA_CLIFF"
    else:
        theta_status = "ACCEPTABLE_DECAY"

    # 4-Scenario Shock Stress Test (P&L impact)
    stress_tests: dict[str, Optional[float]] = {
        "gap_down_2_5_pct": round(
            agg_delta_value * -0.025 + (0.5 * agg_gamma * (nifty_spot * -0.025) ** 2), 2
        ),
        "gap_down_1_5_pct": round(agg_delta_value * -0.015, 2),
        "gap_up_1_5_pct": round(agg_delta_value * 0.015, 2),
        "gap_up_2_5_pct": round(
            agg_delta_value * 0.025 + (0.5 * agg_gamma * (nifty_spot * 0.025) ** 2), 2
        ),
        "vix_spike_25_pct": (
            round(agg_vega_inr * (resolved_vix * 0.25), 2)
            if resolved_vix is not None and resolved_vix > 0
            else None
        ),
        "iv_crush_15_pct": (
            round(agg_vega_inr * (resolved_vix * -0.15), 2)
            if resolved_vix is not None and resolved_vix > 0
            else None
        ),
    }

    # Hedging Recommendation if exposure is extreme
    hedge_rec: Optional[dict[str, Any]] = None
    if delta_posture in ("EXTREME_LONG", "EXTREME_SHORT"):
        is_long = delta_posture == "EXTREME_LONG"
        from market.instruments import get_fno_lot_size

        _nifty_lot = max(1, int(get_fno_lot_size("NIFTY") or 65))
        hedge_lots = max(1, int(abs(net_delta_nifty_eq)))
        hedge_rec = {
            "underlying": "NIFTY",
            "action": "BUY_BEAR_PUT_SPREAD" if is_long else "BUY_BULL_CALL_SPREAD",
            "lots": hedge_lots,
            "shares": hedge_lots * _nifty_lot,
            "target_delta_neutralization": -net_delta_nifty_eq,
            "urgency": "HIGH",
            "rationale": (
                f"Net Delta exposure is {net_delta_nifty_eq:+.1f} NIFTY contract equivalents. "
                f"A 2.5% adverse gap causes ~₹{abs(stress_tests['gap_down_2_5_pct'] if is_long else stress_tests['gap_up_2_5_pct']):,.0f} loss. "
                f"Deploy {hedge_lots} lots of defined-risk spread to immunize delta."
            ),
        }

    return PortfolioGreekSnapshot(
        net_delta_nifty_eq=net_delta_nifty_eq,
        net_gamma=round(agg_gamma, 5),
        net_theta_daily_inr=round(agg_theta_daily_inr, 2),
        net_vega_inr=round(agg_vega_inr, 2),
        total_capital_deployed_inr=round(total_capital, 2),
        positions_count=len(parsed_positions),
        delta_posture=delta_posture,
        theta_status=theta_status,
        stress_tests=stress_tests,
        hedging_recommendation=hedge_rec,
        positions=parsed_positions,
        vix_used=round(resolved_vix, 2) if resolved_vix is not None else None,
        vix_source=vix_source,
    )


_CORRELATED_CLUSTER_MAP: dict[str, str] = {
    sym: "INDEX_FINANCIAL_BETA"
    for sym in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "SENSEX",
        "BANKEX",
        "HDFCBANK",
        "ICICIBANK",
        "KOTAKBANK",
        "SBIN",
        "AXISBANK",
    )
}


def check_correlated_cluster_headroom(
    symbol: str,
    direction: str,
    proposed_risk_pct: float,
    open_positions: list[dict[str, Any]],
    *,
    max_cluster_risk_pct: float = 2.0,
) -> dict[str, Any]:
    """Enforce desk-wide correlated risk budget across index & bank beta clusters.

    Prevents stacking 4-5 identical-direction NIFTY/BANKNIFTY/SENSEX/HDFCBANK positions.
    """
    clean = str(symbol or "").upper().strip()
    cluster = _CORRELATED_CLUSTER_MAP.get(clean)
    dir_sign = 1.0 if str(direction or "BULLISH").upper() in ("BULLISH", "LONG", "BUY") else -1.0
    prop = max(0.0, float(proposed_risk_pct or 0.0))

    if not cluster:
        return {
            "allowed": True,
            "cluster": None,
            "existing_directional_risk_pct": 0.0,
            "headroom_pct": round(float(max_cluster_risk_pct), 4),
            "adjusted_risk_pct": round(prop, 4),
            "reason": "Symbol outside correlated index-financial cluster.",
        }

    existing_same_dir = 0.0
    for pos in open_positions or []:
        p_sym = str(pos.get("symbol") or "").upper().strip()
        if _CORRELATED_CLUSTER_MAP.get(p_sym) != cluster:
            continue
        p_dir = str(pos.get("direction") or "").upper()
        p_opt = str(pos.get("option_type") or "").upper()
        if p_dir in ("BEARISH", "SHORT", "SELL") or p_opt == "PE":
            p_sign = -1.0
        else:
            p_sign = 1.0
        if p_sign == dir_sign:
            existing_same_dir += max(0.0, float(pos.get("risk_pct", 0.5) or 0.0))

    headroom = max(0.0, float(max_cluster_risk_pct) - existing_same_dir)
    if headroom <= 1e-6:
        return {
            "allowed": False,
            "cluster": cluster,
            "existing_directional_risk_pct": round(existing_same_dir, 4),
            "headroom_pct": 0.0,
            "adjusted_risk_pct": 0.0,
            "reason": (
                f"Correlated cluster {cluster} saturated ({existing_same_dir:.2f}% >= {max_cluster_risk_pct:.2f}%)."
            ),
        }

    adj = min(prop, headroom)
    return {
        "allowed": True,
        "cluster": cluster,
        "existing_directional_risk_pct": round(existing_same_dir, 4),
        "headroom_pct": round(headroom, 4),
        "adjusted_risk_pct": round(adj, 4),
        "reason": "Cluster headroom available"
        if adj >= prop - 1e-6
        else f"Scaled down from {prop:.2f}% to {adj:.2f}% cluster headroom.",
    }
