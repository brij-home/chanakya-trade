"""
analysis/gex.py
───────────────
Institutional Options Gamma Exposure (GEX) & Dealer Zero-Gamma Levels Engine.

Quantitative Foundation:
  - Market Makers (Dealers) are assumed net short retail/client options orders.
  - Positive GEX (Dealer Long Gamma): Dealers hedge delta by selling into rallies and buying into dips,
    dampening market volatility and creating pinning magnets near High-GEX strikes / Max Pain.
  - Negative GEX (Dealer Short Gamma): Dealers hedge delta by buying into rallies and selling into dips,
    accelerating directional momentum and creating explosive volatility breakouts.
  - Zero-Gamma Level (Gamma Flip): The exact price level where Net Dealer Gamma transitions from
    volatility-dampening positive territory to volatility-accelerating negative territory.

Formulas (Crores of Rupee Gamma per 1% underlying move):
  d1 = (ln(Spot / Strike) + (r + 0.5 * sigma^2) * T) / (sigma * sqrt(T))
  Gamma = exp(-0.5 * d1^2) / (Spot * sigma * sqrt(2 * pi * T))
  Call GEX (Cr) = 0.5 * Gamma * (Spot^2) * Call_OI * Lot_Size / 1e7
  Put GEX (Cr)  = -0.5 * Gamma * (Spot^2) * Put_OI * Lot_Size / 1e7
  Net GEX (Cr)  = Call GEX + Put GEX
"""

from __future__ import annotations
import logging

logger = logging.getLogger("analysis.gex")


from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from rich.console import Console
from rich.panel import Panel

console = Console()

from config.constants import (
    FNO_INDEX_ROOTS,
    IST,
    RISK_FREE_RATE,
)  # 6.5% RBI repo rate benchmark SSOT
from market.option_pricing_kernel import black_scholes_greeks_raw
from market.rule_schedule import derivative_close


def _bs_gamma(
    spot: float, strike: float, dte_days: float, iv_pct: float, rate: float = RISK_FREE_RATE
) -> float:
    """Analytical Black-Scholes gamma delegating to canonical pricing kernel (supports fractional 0DTE)."""
    if spot <= 0 or strike <= 0:
        return 0.0
    t_years = max(0.05 / 365.0, float(dte_days) / 365.0)
    sigma = max(0.05, min(3.0, (iv_pct / 100.0) if iv_pct > 0 else 0.15))
    return black_scholes_greeks_raw(
        spot, strike, t_years, sigma, rate=rate, option_type="CE", min_t=1e-5, min_sigma=0.05
    )["gamma"]


def _bs_vanna(
    spot: float, strike: float, dte_days: float, iv_pct: float, rate: float = RISK_FREE_RATE
) -> float:
    """Analytical Black-Scholes Vanna (dDelta/dVol) delegating to canonical pricing kernel."""
    if spot <= 0 or strike <= 0:
        return 0.0
    t_years = max(0.05 / 365.0, float(dte_days) / 365.0)
    sigma = max(0.05, min(3.0, (iv_pct / 100.0) if iv_pct > 0 else 0.15))
    # Kernel returns vanna per +1% IV move; scale back by 100 for dDelta/dSigma unit convention
    return (
        black_scholes_greeks_raw(
            spot, strike, t_years, sigma, rate=rate, option_type="CE", min_t=1e-5, min_sigma=0.05
        )["vanna"]
        * 100.0
    )


def _bs_charm(
    spot: float,
    strike: float,
    dte_days: float,
    iv_pct: float,
    is_call: bool,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Analytical Black-Scholes Charm (daily dDelta/dt) delegating to canonical pricing kernel."""
    if spot <= 0 or strike <= 0:
        return 0.0
    t_years = max(0.05 / 365.0, float(dte_days) / 365.0)
    sigma = max(0.05, min(3.0, (iv_pct / 100.0) if iv_pct > 0 else 0.15))
    return black_scholes_greeks_raw(
        spot,
        strike,
        t_years,
        sigma,
        rate=rate,
        option_type="CE" if is_call else "PE",
        min_t=1e-5,
        min_sigma=0.05,
    )["charm"]


def _bs_delta(
    spot: float,
    strike: float,
    dte_days: float,
    iv_pct: float,
    is_call: bool,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Analytical Black-Scholes Delta delegating to canonical pricing kernel."""
    if spot <= 0 or strike <= 0:
        return 0.0
    t_years = max(0.05 / 365.0, float(dte_days) / 365.0)
    sigma = max(0.05, min(3.0, (iv_pct / 100.0) if iv_pct > 0 else 0.15))
    return black_scholes_greeks_raw(
        spot,
        strike,
        t_years,
        sigma,
        rate=rate,
        option_type="CE" if is_call else "PE",
        min_t=1e-5,
        min_sigma=0.05,
    )["delta"]


def compute_dex_at_strike(
    oi: int,
    delta: float,
    spot: float,
    lot_size: int,
    is_call: bool,
) -> float:
    """
    Compute Rupee Dealer Delta Exposure (DEX) in Crores for a single strike.

    Dealers take the opposing side of client positions:
      - Call: Client is long call (+delta), dealer is short call (-delta).
        Dealer DEX (Cr) = -delta * spot * oi * lot_size / 1e7
      - Put: Client is long put (negative delta), dealer is short put (-delta > 0).
        Dealer DEX (Cr) = -delta * spot * oi * lot_size / 1e7
    """
    if oi <= 0 or spot <= 0 or lot_size <= 0:
        return 0.0
    dealer_delta = -delta
    dex_cr = dealer_delta * spot * oi * lot_size / 1e7
    return round(dex_cr, 2)


def find_dex_neutral(dex_by_strike: List[Tuple[float, float]]) -> Optional[float]:
    """Find the interpolated strike level where cumulative dealer delta crosses zero."""
    if len(dex_by_strike) < 2:
        return None
    for i in range(1, len(dex_by_strike)):
        prev_strike, prev_dex = dex_by_strike[i - 1]
        curr_strike, curr_dex = dex_by_strike[i]
        if (prev_dex > 0 and curr_dex <= 0) or (prev_dex < 0 and curr_dex >= 0):
            if prev_dex != curr_dex:
                ratio = abs(prev_dex) / (abs(prev_dex) + abs(curr_dex))
                return round(prev_strike + ratio * (curr_strike - prev_strike), 1)
            return round(curr_strike, 1)
    return None


def classify_dex_regime(total_dex: float, threshold: float = 50.0) -> str:
    """Classify institutional dealer delta hedging regime."""
    if total_dex > threshold:
        return "DEALER_NET_LONG_DELTA"
    elif total_dex < -threshold:
        return "DEALER_NET_SHORT_DELTA"
    return "DEALER_DELTA_NEUTRAL"


def compute_gex_at_strike(
    oi: int,
    gamma: float,
    spot: float,
    lot_size: int,
    is_call: bool,
) -> float:
    """Compute Rupee GEX in Crores per 1% spot move for a single strike option contract.

    Aligned with ``market.vectorized_greeks``: gamma * spot^2 * 0.01 * oi * lot_size / 1e7.
    Dealer short-call/long-put proxy uses +1 for calls and -1 for puts.
    """
    if oi <= 0 or gamma <= 0 or spot <= 0 or lot_size <= 0:
        return 0.0
    # Rupee GEX in Crores (1e7) per 1% underlying move
    gex_cr = gamma * (spot**2) * 0.01 * oi * lot_size / 1e7
    return round(gex_cr, 2) if is_call else round(-gex_cr, 2)


def compute_vex_at_strike(
    oi: int,
    vanna: float,
    spot: float,
    lot_size: int,
    is_call: bool,
) -> float:
    """Compute Rupee Vanna Exposure (VEX) in Crores per 1 vol point move.

    With zero dividend yield, call vanna == put vanna (d(delta)/d(sigma));
    dealers short both calls and puts carry -vanna on both sides.
    """
    if oi <= 0 or abs(vanna) <= 0 or spot <= 0 or lot_size <= 0:
        return 0.0
    vex_cr = (-vanna * spot * oi * lot_size * 0.01) / 1e7
    return round(vex_cr, 2)


def compute_cex_at_strike(
    oi: int,
    charm_daily: float,
    spot: float,
    lot_size: int,
    is_call: bool,
) -> float:
    """Compute Rupee Charm Exposure (CEX) in Crores of daily dealer delta bleed.

    With zero dividend yield, call charm == put charm (d(delta)/d(t));
    dealers short both calls and puts carry -charm_daily on both sides.
    """
    if oi <= 0 or abs(charm_daily) <= 0 or spot <= 0 or lot_size <= 0:
        return 0.0
    cex_cr = (-charm_daily * spot * oi * lot_size) / 1e7
    return round(cex_cr, 2)


def find_gex_flip(gex_by_strike: List[Tuple[float, float]]) -> Optional[float]:
    """
    Find the exact interpolated Gamma Flip / Dealer Zero-Gamma level.
    Identifies where Net GEX crosses the zero line from positive to negative.
    """
    if len(gex_by_strike) < 2:
        return None

    for i in range(1, len(gex_by_strike)):
        prev_strike, prev_gex = gex_by_strike[i - 1]
        curr_strike, curr_gex = gex_by_strike[i]

        # Crossing from positive to negative or vice versa
        if (prev_gex > 0 and curr_gex <= 0) or (prev_gex < 0 and curr_gex >= 0):
            if prev_gex != curr_gex:
                ratio = abs(prev_gex) / (abs(prev_gex) + abs(curr_gex))
                return round(prev_strike + ratio * (curr_strike - prev_strike), 1)
            return round(curr_strike, 1)

    return None


def classify_gex_regime(total_gex: float, threshold: float = 25.0) -> str:
    """Classify institutional dealer gamma regime."""
    if total_gex > threshold:
        return "POSITIVE"  # Volatility dampener / mean-reverting / pinning
    elif total_gex < -threshold:
        return "NEGATIVE"  # Volatility accelerator / trending / breakout risk
    return "NEUTRAL"


def get_gex_analysis(underlying: str, expiry: Optional[str] = None) -> Dict[str, Any]:
    """
    Compute comprehensive institutional Gamma Exposure (GEX) analysis.
    Identifies Dealer Zero-Gamma Levels, Call Wall, Put Wall, and Volatility Breakout Zones.
    """
    try:
        from market.options import get_options_chain
        from market.quotes import get_ltp, get_quote
        from market.instruments import STANDARD_LOT_SIZES

        raw_sym = str(underlying).upper().strip()
        clean = (
            raw_sym.replace("NSE:", "")
            .replace("BSE:", "")
            .replace("NFO:", "")
            .replace("MCX:", "")
            .replace("CDS:", "")
            .strip()
        )

        # 1. Resolve canonical spot ticker
        if clean in ("NIFTY", "NIFTY 50", "NIFTY50"):
            clean = "NIFTY"
            spot_key = "NSE:NIFTY 50"
        elif clean in ("BANKNIFTY", "NIFTY BANK"):
            clean = "BANKNIFTY"
            spot_key = "NSE:NIFTY BANK"
        elif clean in ("FINNIFTY", "NIFTY FIN SERVICE"):
            clean = "FINNIFTY"
            spot_key = "NSE:NIFTY FIN SERVICE"
        elif clean in ("MIDCPNIFTY", "NIFTY MIDCAP SELECT", "NIFTY MID SELECT", "MIDCAP"):
            clean = "MIDCPNIFTY"
            spot_key = "NSE:NIFTY MID SELECT"
        elif clean in ("SENSEX", "BSE SENSEX"):
            clean = "SENSEX"
            spot_key = "BSE:SENSEX"
        else:
            spot_key = f"NSE:{clean}"

        # 2. Retrieve live spot quote
        spot = float(get_ltp(spot_key) or get_ltp(clean) or 0.0)
        if spot <= 0 and clean == "MIDCPNIFTY":
            spot = float(get_ltp("NSE:MIDCPNIFTY") or 0.0)
        elif spot <= 0 and clean == "SENSEX":
            spot = float(get_ltp("BSE:SENSEX-INDEX") or 0.0)
        if spot <= 0:
            q_dict = get_quote(spot_key)
            if spot_key in q_dict and q_dict[spot_key].last_price:
                spot = float(q_dict[spot_key].last_price)

        # 3. Retrieve options chain
        chain = get_options_chain(clean, expiry)
        if not chain:
            return {
                "status": "UNAVAILABLE",
                "error": f"No options chain data available for {clean}",
                "underlying": clean,
            }

        if spot <= 0:
            return {
                "status": "UNAVAILABLE",
                "error": "Could not determine live spot price for GEX analysis",
                "underlying": clean,
                "gex_assumption": "DEALER_LONG_CALL_SHORT_PUT_PROXY",
            }

        # 4. Determine continuous fractional Days to Expiry (DTE) & effective-dated lot size
        first_exp = getattr(chain[0], "expiry", None) if chain else None
        first_exp = first_exp or expiry or ""
        from market.rule_schedule import effective_lot_size

        raw_lot = STANDARD_LOT_SIZES.get(clean, getattr(chain[0], "lot_size", 0) or 0)
        lot_size = effective_lot_size(
            clean,
            expiry_date=first_exp or None,
            default_lot=int(raw_lot or 1),
        )
        dte_days: float = 4.0  # Default near-week
        if first_exp:
            try:
                exp_date = datetime.strptime(str(first_exp)[:10], "%Y-%m-%d").date()
                now_ist = datetime.now(IST)
                close_t = derivative_close(exp_date, expiring_index=(clean in FNO_INDEX_ROOTS))
                exp_dt = datetime.combine(exp_date, close_t, tzinfo=IST)
                dte_days = max(0.05, (exp_dt - now_ist).total_seconds() / 86400.0)
            except Exception as e_suppressed:
                logger.debug(f"[analysis.gex] Non-fatal exception suppressed: {e_suppressed}")

        # 6. Aggregate by strike without zero-filling or defaulting NULL Greeks
        strike_map: Dict[float, Dict[str, Any]] = {}
        skipped_null_greek_strikes = 0
        for c in chain:
            raw_k = getattr(c, "strike", None)
            if raw_k is None or float(raw_k or 0.0) <= 0:
                continue
            k = float(raw_k)
            if k not in strike_map:
                strike_map[k] = {
                    "strike": k,
                    "ce_oi": 0,
                    "pe_oi": 0,
                    "ce_iv": None,
                    "pe_iv": None,
                    "ce_gamma": None,
                    "pe_gamma": None,
                    "ce_delta": None,
                    "pe_delta": None,
                    "ce_price": 0.0,
                    "pe_price": 0.0,
                }
            opt_type = str(getattr(c, "option_type", "") or "").upper()
            raw_oi = getattr(c, "oi", 0)
            oi = int(raw_oi or 0) if raw_oi is not None else 0
            raw_iv = getattr(c, "iv", None)
            iv_val: Optional[float] = None
            if raw_iv is not None:
                try:
                    iv_cand = float(raw_iv)
                    if iv_cand > 0:
                        iv_val = iv_cand
                except (TypeError, ValueError):
                    iv_val = None
            raw_gamma = getattr(c, "gamma", None)
            gamma_val: Optional[float] = None
            if raw_gamma is not None:
                try:
                    g_cand = float(raw_gamma)
                    if g_cand > 0:
                        gamma_val = g_cand
                except (TypeError, ValueError):
                    gamma_val = None
            raw_delta = getattr(c, "delta", None)
            delta_val: Optional[float] = None
            if raw_delta is not None:
                try:
                    delta_val = float(raw_delta)
                except (TypeError, ValueError):
                    delta_val = None
            ltp = float(getattr(c, "last_price", 0.0) or 0.0)

            if opt_type == "CE":
                strike_map[k]["ce_oi"] = oi
                strike_map[k]["ce_price"] = ltp
                strike_map[k]["ce_iv"] = iv_val
                strike_map[k]["ce_gamma"] = gamma_val
                strike_map[k]["ce_delta"] = delta_val
            elif opt_type == "PE":
                strike_map[k]["pe_oi"] = oi
                strike_map[k]["pe_price"] = ltp
                strike_map[k]["pe_iv"] = iv_val
                strike_map[k]["pe_gamma"] = gamma_val
                strike_map[k]["pe_delta"] = delta_val

        # 7. Compute GEX, VEX & Greeks per strike (skip NULL Greeks cleanly without zero-filling)
        strikes_sorted = sorted(strike_map.keys())
        gex_strip: List[Dict[str, Any]] = []

        for k in strikes_sorted:
            row = strike_map[k]
            valid_ivs = [v for v in (row["ce_iv"], row["pe_iv"]) if v is not None and v > 0]
            ce_gamma = (
                row["ce_gamma"]
                if row["ce_gamma"] is not None
                else (_bs_gamma(spot, k, dte_days, row["ce_iv"]) if row["ce_iv"] else None)
            )
            pe_gamma = (
                row["pe_gamma"]
                if row["pe_gamma"] is not None
                else (_bs_gamma(spot, k, dte_days, row["pe_iv"]) if row["pe_iv"] else None)
            )
            ce_delta = (
                row["ce_delta"]
                if row["ce_delta"] is not None
                else (
                    _bs_delta(spot, k, dte_days, row["ce_iv"], is_call=True)
                    if row["ce_iv"]
                    else None
                )
            )
            pe_delta = (
                row["pe_delta"]
                if row["pe_delta"] is not None
                else (
                    _bs_delta(spot, k, dte_days, row["pe_iv"], is_call=False)
                    if row["pe_iv"]
                    else None
                )
            )
            if ce_gamma is None and pe_gamma is None:
                skipped_null_greek_strikes += 1
                continue

            avg_iv = (sum(valid_ivs) / len(valid_ivs)) if valid_ivs else None
            gamma_for_mix = ce_gamma if ce_gamma is not None else pe_gamma
            vanna = _bs_vanna(spot, k, dte_days, avg_iv) if avg_iv else 0.0
            call_charm = (
                _bs_charm(spot, k, dte_days, row["ce_iv"], is_call=True) if row["ce_iv"] else 0.0
            )
            put_charm = (
                _bs_charm(spot, k, dte_days, row["pe_iv"], is_call=False) if row["pe_iv"] else 0.0
            )

            call_gex = (
                compute_gex_at_strike(row["ce_oi"], ce_gamma, spot, lot_size, is_call=True)
                if ce_gamma is not None
                else 0.0
            )
            put_gex = (
                compute_gex_at_strike(row["pe_oi"], pe_gamma, spot, lot_size, is_call=False)
                if pe_gamma is not None
                else 0.0
            )
            net_gex = round(call_gex + put_gex, 2)

            call_dex = (
                compute_dex_at_strike(row["ce_oi"], ce_delta, spot, lot_size, is_call=True)
                if ce_delta is not None
                else 0.0
            )
            put_dex = (
                compute_dex_at_strike(row["pe_oi"], pe_delta, spot, lot_size, is_call=False)
                if pe_delta is not None
                else 0.0
            )
            net_dex = round(call_dex + put_dex, 2)

            call_vex = (
                compute_vex_at_strike(row["ce_oi"], vanna, spot, lot_size, is_call=True)
                if avg_iv
                else 0.0
            )
            put_vex = (
                compute_vex_at_strike(row["pe_oi"], vanna, spot, lot_size, is_call=False)
                if avg_iv
                else 0.0
            )
            net_vex = round(call_vex + put_vex, 2)

            call_cex = (
                compute_cex_at_strike(row["ce_oi"], call_charm, spot, lot_size, is_call=True)
                if row["ce_iv"]
                else 0.0
            )
            put_cex = (
                compute_cex_at_strike(row["pe_oi"], put_charm, spot, lot_size, is_call=False)
                if row["pe_iv"]
                else 0.0
            )
            net_cex = round(call_cex + put_cex, 2)

            dist_pct = round(((k - spot) / spot) * 100.0, 2)

            gex_strip.append(
                {
                    "strike": k,
                    "distance_pct": dist_pct,
                    "gamma": float(f"{gamma_for_mix:.6f}") if gamma_for_mix is not None else None,
                    "vanna": float(f"{vanna:.6f}"),
                    "call_charm": float(f"{call_charm:.6f}"),
                    "put_charm": float(f"{put_charm:.6f}"),
                    "ce_oi": row["ce_oi"],
                    "pe_oi": row["pe_oi"],
                    "call_delta": float(f"{ce_delta:.4f}") if ce_delta is not None else None,
                    "put_delta": float(f"{pe_delta:.4f}") if pe_delta is not None else None,
                    "call_gex_cr": call_gex,
                    "put_gex_cr": put_gex,
                    "net_gex_cr": net_gex,
                    "call_dex_cr": call_dex,
                    "put_dex_cr": put_dex,
                    "net_dex_cr": net_dex,
                    "call_vex_cr": call_vex,
                    "put_vex_cr": put_vex,
                    "net_vex_cr": net_vex,
                    "call_cex_cr": call_cex,
                    "put_cex_cr": put_cex,
                    "net_cex_cr": net_cex,
                    "avg_iv": round(avg_iv, 1) if avg_iv is not None else None,
                }
            )

        if not gex_strip:
            return {
                "status": "UNAVAILABLE",
                "error": "No valid option strikes with non-null Greeks/IV for GEX analysis",
                "underlying": clean,
                "skipped_null_greek_strikes": skipped_null_greek_strikes,
                "gex_assumption": "DEALER_LONG_CALL_SHORT_PUT_PROXY",
            }

        # 8. Key Institutional Levels
        total_call_gex = round(sum(s["call_gex_cr"] for s in gex_strip), 2)
        total_put_gex = round(sum(s["put_gex_cr"] for s in gex_strip), 2)
        total_net_gex = round(total_call_gex + total_put_gex, 2)

        total_call_dex = round(sum(s["call_dex_cr"] for s in gex_strip), 2)
        total_put_dex = round(sum(s["put_dex_cr"] for s in gex_strip), 2)
        total_net_dex = round(total_call_dex + total_put_dex, 2)
        dex_regime = classify_dex_regime(total_net_dex)
        dex_tuples = [(s["strike"], s["net_dex_cr"]) for s in gex_strip]
        dex_neutral = find_dex_neutral(dex_tuples)

        total_call_vex = round(sum(s["call_vex_cr"] for s in gex_strip), 2)
        total_put_vex = round(sum(s["put_vex_cr"] for s in gex_strip), 2)
        total_net_vex = round(total_call_vex + total_put_vex, 2)

        total_call_cex = round(sum(s["call_cex_cr"] for s in gex_strip), 2)
        total_put_cex = round(sum(s["put_cex_cr"] for s in gex_strip), 2)
        total_net_cex = round(total_call_cex + total_put_cex, 2)
        charm_bias = (
            "CHARM_BUY_UNWIND"
            if total_net_cex > 5.0
            else ("CHARM_SELL_UNWIND" if total_net_cex < -5.0 else "BALANCED")
        )

        vanna_bias = (
            "EXPANSIVE_SQUEEZE"
            if total_net_vex > 5.0
            else ("DAMPENING_DROP" if total_net_vex < -5.0 else "BALANCED")
        )

        # Call Wall (Maximum positive Call GEX — strong dealer selling resistance)
        call_wall_entry = max(gex_strip, key=lambda x: x["call_gex_cr"]) if gex_strip else None
        call_wall = call_wall_entry["strike"] if call_wall_entry else None

        # Put Wall (Maximum absolute Put GEX — strong dealer buying support)
        put_wall_entry = min(gex_strip, key=lambda x: x["put_gex_cr"]) if gex_strip else None
        put_wall = put_wall_entry["strike"] if put_wall_entry else None

        # Absolute Net Gamma Magnet
        max_gex_entry = max(gex_strip, key=lambda x: abs(x["net_gex_cr"])) if gex_strip else None
        max_gamma_strike = max_gex_entry["strike"] if max_gex_entry else None

        # Gamma Flip / Dealer Zero-Gamma Level
        gex_tuples = [(s["strike"], s["net_gex_cr"]) for s in gex_strip]
        zero_gamma = find_gex_flip(gex_tuples)

        # Regime classification
        regime = classify_gex_regime(total_net_gex)

        # Volatility acceleration zones
        volatility_zones = {
            "dampening_zone": f"Between {put_wall:,.0f} and {call_wall:,.0f}"
            if (put_wall and call_wall)
            else "Pending",
            "upside_acceleration": f"Above {call_wall:,.0f} (Dealers forced to cover shorts, explosive squeeze)"
            if call_wall
            else "Pending",
            "downside_acceleration": f"Below {zero_gamma:,.0f} (Negative Gamma cascade, volatility expansion)"
            if zero_gamma
            else "Pending",
        }

        # Actionable Dealer Positioning Interpretation
        interpretation = _interpret_institutional_gex(
            regime, zero_gamma, call_wall, put_wall, spot, total_net_vex
        )

        return {
            "status": "ok",
            "underlying": clean,
            "spot": round(spot, 2),
            "lot_size": lot_size,
            "expiry": first_exp,
            "dte_days": round(float(dte_days), 3),
            "regime": regime,
            "gex_assumption": "DEALER_LONG_CALL_SHORT_PUT_PROXY",
            "gex_sign_convention": "DEALER_LONG_CALL_SHORT_PUT_STANDARD",
            "skipped_null_greek_strikes": skipped_null_greek_strikes,
            "total_net_gex_cr": total_net_gex,
            "total_call_gex_cr": total_call_gex,
            "total_put_gex_cr": total_put_gex,
            "total_net_dex_cr": total_net_dex,
            "total_call_dex_cr": total_call_dex,
            "total_put_dex_cr": total_put_dex,
            "dex_regime": dex_regime,
            "dex_neutral_level": dex_neutral,
            "total_net_vex_cr": total_net_vex,
            "total_call_vex_cr": total_call_vex,
            "total_put_vex_cr": total_put_vex,
            "vanna_bias": vanna_bias,
            "total_net_cex_cr": total_net_cex,
            "total_call_cex_cr": total_call_cex,
            "total_put_cex_cr": total_put_cex,
            "charm_bias": charm_bias,
            "zero_gamma_level": zero_gamma,
            "gamma_flip": zero_gamma,
            "call_wall": call_wall,
            "put_wall": put_wall,
            "max_gamma_strike": max_gamma_strike,
            "volatility_acceleration_zones": volatility_zones,
            "interpretation": interpretation,
            "strikes": gex_strip,
        }

    except Exception as e:
        return {"status": "error", "error": str(e), "underlying": underlying}


def _interpret_institutional_gex(
    regime: str,
    zero_gamma: Optional[float],
    call_wall: Optional[float],
    put_wall: Optional[float],
    spot: float,
    total_net_vex: float = 0.0,
) -> str:
    """Generate crisp, actionable dealer positioning blueprint with second-order Greek integration."""
    vanna_note = ""
    if total_net_vex > 10.0:
        vanna_note = f" ⚡ Net Dealer Vanna is strongly positive (+{total_net_vex:,.1f} Cr/vol pt). Afternoon IV crush forces dealers to BUY underlying delta, catalyzing a 0DTE short squeeze bias."
    elif total_net_vex < -10.0:
        vanna_note = f" 🔻 Net Dealer Vanna is negative ({total_net_vex:,.1f} Cr/vol pt). Implied volatility compression forces dealers to SELL underlying delta, creating downward friction."

    if regime == "POSITIVE":
        msg = "POSITIVE DEALER GAMMA (Long Gamma Regime). Market makers dampen volatility by selling rallies and buying dips. Expect mean-reverting price action and pinning."
        if put_wall and call_wall:
            msg += f" Institutional corridor: {put_wall:,.0f} (Put Wall Support) to {call_wall:,.0f} (Call Wall Resistance)."
        if zero_gamma and spot < zero_gamma:
            msg += f" Caution: Spot ({spot:,.0f}) is below Zero-Gamma ({zero_gamma:,.0f}) — dealer hedging could abruptly flip to volatility acceleration."
        return msg + vanna_note
    elif regime == "NEGATIVE":
        msg = "NEGATIVE DEALER GAMMA (Short Gamma Regime). Market makers accelerate volatility by chasing price directionally. High probability of trending expansion and violent breakout moves."
        if zero_gamma:
            msg += (
                f" Gamma Flip pivot is {zero_gamma:,.0f}. Stability requires reclaiming this level."
            )
        return msg + vanna_note

    return f"BALANCED DEALER GAMMA. Gamma profile is neutral across strikes. Directional follow-through will be dictated by cash delivery and macro flows rather than dealer rehedging.{vanna_note}"


def print_gex(underlying: str, expiry: Optional[str] = None) -> None:
    """Display Rich terminal GEX dashboard."""
    data = get_gex_analysis(underlying, expiry)
    if data.get("status") != "ok":
        console.print(f"[red]{data.get('error', 'Error generating GEX')}[/red]")
        return

    lines = [
        f"  Underlying: [bold white]{data['underlying']}[/bold white] | Spot: ₹{data['spot']:,.2f} | DTE: {data['dte_days']}d",
        f"  Total Net GEX: [bold {'green' if data['total_net_gex_cr'] > 0 else 'red'}]{data['total_net_gex_cr']:+,.2f} Cr[/bold]",
        f"  Dealer Regime: [bold cyan]{data['regime']}[/bold cyan]",
    ]
    if data.get("total_net_vex_cr") is not None:
        lines.append(
            f"  Total Net VEX: [bold {'green' if data['total_net_vex_cr'] > 0 else 'red'}]{data['total_net_vex_cr']:+,.2f} Cr/vol pt[/bold] ({data.get('vanna_bias', 'BALANCED')})"
        )
    if data.get("zero_gamma_level"):
        lines.append(
            f"  Zero-Gamma Level (Flip): [bold yellow]₹{data['zero_gamma_level']:,.1f}[/bold yellow]"
        )
    if data.get("call_wall"):
        lines.append(f"  Call Wall (Resistance): [bold red]₹{data['call_wall']:,.0f}[/bold red]")
    if data.get("put_wall"):
        lines.append(f"  Put Wall (Support): [bold green]₹{data['put_wall']:,.0f}[/bold green]")
    lines.append(f"\n  [italic]{data['interpretation']}[/italic]")

    console.print(
        Panel(
            "\n".join(lines),
            title=f"[bold cyan]⚡ Institutional Options Gamma Exposure (GEX) — {data['underlying']}[/bold cyan]",
            border_style="cyan",
        )
    )
