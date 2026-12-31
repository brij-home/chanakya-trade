"""
engine/options_backtest.py
──────────────────────────
Options-specific backtester — test straddles, iron condors, covered calls,
and protective puts on historical data.

Uses Black-Scholes to estimate option premiums from historical spot price
and India VIX (or realized volatility as IV proxy).

Usage:
    backtest NIFTY straddle --period 1y
    backtest NIFTY iron-condor --delta 0.20
    backtest NIFTY protective-put --period 2y
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.options_backtest")


import math
from typing import Any, Optional

import numpy as np

from rich.console import Console

console = Console()

from config.constants import RISK_FREE_RATE  # 6.5% RBI repo rate SSOT
from market.option_pricing_kernel import (
    black_scholes_greeks_raw,
    solve_implied_vol_spot,
)


def bs_premium(
    spot: float,
    strike: float,
    dte: int,
    iv: float,
    option_type: str,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute Black-Scholes option premium delegating to canonical pricing kernel."""
    is_call = option_type.upper() == "CE"
    if dte <= 0:
        return max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    try:
        return black_scholes_greeks_raw(
            spot,
            strike,
            float(dte) / 365.0,
            iv,
            rate=rate,
            option_type=option_type,
            min_t=1e-6,
            min_sigma=None,
        )["price"]
    except Exception:
        intrinsic = max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
        return intrinsic + spot * iv * math.sqrt(dte / 365.0) * 0.4


def vectorized_bs_premium_grid(
    spots: Any,
    strikes: Any,
    dte: Any,
    ivs: Any,
    option_type: str = "CE",
    rate: float = RISK_FREE_RATE,
) -> np.ndarray:
    """Batch Black-Scholes pricing delegating to market.vectorized_greeks."""
    from market.vectorized_greeks import vectorized_black_scholes_prices

    is_call = str(option_type).upper().strip() == "CE"
    return vectorized_black_scholes_prices(
        spots=spots,
        strikes=strikes,
        dte=dte,
        sigmas=ivs,
        r=rate,
        is_call=is_call,
    )


def bs_iv(
    price: float,
    spot: float,
    strike: float,
    dte: int,
    option_type: str,
    rate: float = RISK_FREE_RATE,
    max_iter: int = 25,
    tolerance: float = 1e-4,
) -> Optional[float]:
    """Invert Black-Scholes formula delegating to canonical pricing kernel."""
    return solve_implied_vol_spot(
        price,
        spot,
        strike,
        float(dte),
        option_type=option_type,
        risk_free_rate=rate,
        max_iter=max_iter,
        tol=tolerance,
    )


def _eff_dte(dte: int | float) -> float:
    return 5.0 if dte < 0 else (0.5 if dte == 0 else float(dte))


def bs_delta(
    spot: float,
    strike: float,
    dte: int,
    iv: float,
    option_type: str,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute Black-Scholes option delta delegating to canonical pricing kernel."""
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.5 if option_type.upper() == "CE" else -0.5
    effective_dte = _eff_dte(dte)
    try:
        return round(
            black_scholes_greeks_raw(
                spot,
                strike,
                effective_dte / 365.0,
                iv,
                rate=rate,
                option_type=option_type,
                min_t=1e-4,
                min_sigma=None,
            )["delta"],
            4,
        )
    except Exception:
        moneyness = (spot - strike) / max(1.0, (spot * iv * math.sqrt(effective_dte / 365.0)))
        approx = 1.0 / (1.0 + math.exp(-1.7 * moneyness))
        return round(approx if option_type.upper() == "CE" else approx - 1.0, 4)


def bs_gamma(
    spot: float,
    strike: float,
    dte: int | float,
    iv: float,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute Black-Scholes option gamma delegating to canonical pricing kernel."""
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    try:
        return round(
            black_scholes_greeks_raw(
                spot,
                strike,
                _eff_dte(dte) / 365.0,
                iv,
                rate=rate,
                option_type="CE",
                min_t=1e-4,
                min_sigma=None,
            )["gamma"],
            6,
        )
    except Exception:
        return 0.0


def bs_vega(
    spot: float,
    strike: float,
    dte: int | float,
    iv: float,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute Black-Scholes option vega delegating to canonical pricing kernel."""
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    try:
        return round(
            black_scholes_greeks_raw(
                spot,
                strike,
                _eff_dte(dte) / 365.0,
                iv,
                rate=rate,
                option_type="CE",
                min_t=1e-4,
                min_sigma=None,
            )["vega"],
            4,
        )
    except Exception:
        return 0.0


def bs_theta(
    spot: float,
    strike: float,
    dte: int | float,
    iv: float,
    option_type: str,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute Black-Scholes 1-day calendar theta decay delegating to canonical kernel."""
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    try:
        return round(
            black_scholes_greeks_raw(
                spot,
                strike,
                _eff_dte(dte) / 365.0,
                iv,
                rate=rate,
                option_type=option_type,
                min_t=1e-4,
                min_sigma=None,
            )["theta"],
            4,
        )
    except Exception:
        return 0.0


def bs_vanna(
    spot: float,
    strike: float,
    dte: int | float,
    iv: float,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute Black-Scholes Vanna delegating to canonical pricing kernel."""
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    try:
        return round(
            black_scholes_greeks_raw(
                spot,
                strike,
                _eff_dte(dte) / 365.0,
                iv,
                rate=rate,
                option_type="CE",
                min_t=1e-4,
                min_sigma=None,
            )["vanna"],
            6,
        )
    except Exception:
        return 0.0


def bs_charm(
    spot: float,
    strike: float,
    dte: int | float,
    iv: float,
    option_type: str,
    rate: float = RISK_FREE_RATE,
) -> float:
    """Compute Black-Scholes Charm delegating to canonical pricing kernel."""
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    try:
        return round(
            black_scholes_greeks_raw(
                spot,
                strike,
                _eff_dte(dte) / 365.0,
                iv,
                rate=rate,
                option_type=option_type,
                min_t=1e-4,
                min_sigma=None,
            )["charm"],
            6,
        )
    except Exception:
        return 0.0


def bs_all_greeks(
    spot: float,
    strike: float,
    dte: int | float,
    iv: float,
    option_type: str,
    rate: float = RISK_FREE_RATE,
) -> dict[str, Any]:
    """
    Comprehensive First- and Second-Order Black-Scholes Greeks Engine:
      - Price, Delta, Gamma, Vega (1% IV), Theta (daily)
      - Second-Order Cross Greeks: Vanna (1% IV), Charm (daily delta decay)
      - Risk Guard Advisory Flags:
          * charm_decay_risk: True if OTM option loses >0.010 delta/day purely from time
          * vanna_collapse_risk: True if delta drops sharply under post-open IV crush
    """
    int_dte = int(dte) if isinstance(dte, (int, float)) else 1
    prem = bs_premium(spot, strike, int_dte, iv, option_type, rate)
    delta = bs_delta(spot, strike, int_dte, iv, option_type, rate)
    gamma = bs_gamma(spot, strike, dte, iv, rate)
    vega = bs_vega(spot, strike, dte, iv, rate)
    theta = bs_theta(spot, strike, dte, iv, option_type, rate)
    vanna = bs_vanna(spot, strike, dte, iv, rate)
    charm = bs_charm(spot, strike, dte, iv, option_type, rate)

    is_call = option_type.upper() in ("CE", "CALL", "C")
    moneyness = (spot / strike) if is_call else (strike / spot)
    is_otm = moneyness < 0.985

    charm_decay_risk = is_otm and abs(charm) >= 0.01
    # Call vanna > 0 and Put vanna < 0 both collapse |delta| toward 0 during IV crush
    vanna_collapse_risk = is_otm and (
        (is_call and vanna > 0.005) or ((not is_call) and vanna < -0.005)
    )

    return {
        "premium": prem,
        "delta": delta,
        "gamma": gamma,
        "vega": vega,
        "theta": theta,
        "vanna": vanna,
        "charm": charm,
        "is_otm": is_otm,
        "charm_decay_risk": charm_decay_risk,
        "vanna_collapse_risk": vanna_collapse_risk,
        "risk_advisory": (
            "HIGH CHARM / VANNA DECAY: Holding OTM contract faces rapid delta collapse from time decay & IV crush."
            if (charm_decay_risk or vanna_collapse_risk)
            else "ACCEPTABLE GREEKS PROFILE"
        ),
    }
