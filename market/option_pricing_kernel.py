"""
market/option_pricing_kernel.py
──────────────────────────────
Canonical Pure-Math Option Pricing, Greeks & Implied Volatility Kernel (SSOT).

Consolidates duplicate scalar Black-Scholes-Merton, Black-76 (futures options),
and implied-volatility root-finding implementations previously duplicated across
`analysis/options.py`, `analysis/gex.py`, `engine/greeks_manager.py`,
`engine/options_backtest.py`, `engine/options_optimizer.py`,
`engine/option_target_calibration.py`, and `engine/iv_history_backfill.py`.

Conventions:
  - Interest rates in decimals (defaults to `config.constants.RISK_FREE_RATE`).
  - Volatility `sigma` in decimals (e.g. 0.15 for 15% IV).
  - `theta` is 1-day calendar decay (`annual_theta / theta_days_basis`).
  - `vega` is rupee change per +1.0% (+0.01) IV move.
  - `vanna` is Delta change per +1.0% (+0.01) IV move (`dDelta/dSigma * 0.01`).
  - `charm` is 1-day Delta decay (`dDelta/dt / theta_days_basis`).
  - `rho` is rupee change per +1.0% (+0.01) interest rate move.
"""

from __future__ import annotations

import math
from typing import Optional

from config.constants import RISK_FREE_RATE

_INV_SQRT_2PI: float = 1.0 / math.sqrt(2.0 * math.pi)
_SQRT_2: float = math.sqrt(2.0)


def std_norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function using exact stdlib erf."""
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def std_norm_pdf(x: float) -> float:
    """Standard normal probability density function."""
    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)


def is_call_type(option_type: str) -> bool:
    """Normalize CE/PE option identifiers to boolean call flag."""
    return str(option_type or "CE").upper().strip() in ("CE", "CALL", "C")


def black_scholes_greeks_raw(
    spot: float,
    strike: float,
    t_years: float,
    sigma: float,
    *,
    rate: float = RISK_FREE_RATE,
    option_type: str = "CE",
    min_t: Optional[float] = 1e-5,
    min_sigma: Optional[float] = 1e-4,
    theta_days_basis: float = 365.0,
) -> dict[str, float]:
    """
    Compute exact unrounded European Black-Scholes-Merton price and 1st/2nd-order Greeks.

    When `min_t` is None and `t_years <= 0` (or when `spot/strike/sigma` are non-positive
    and `min_sigma` is None), returns intrinsic payoff with boundary deltas and zero time Greeks.
    """
    is_call = is_call_type(option_type)
    S = float(spot)
    K = float(strike)
    r = float(rate)

    if S <= 0.0 or K <= 0.0:
        intrinsic = max(0.0, S - K) if is_call else max(0.0, K - S)
        delta_edge = 1.0 if (is_call and S > K) else (-1.0 if (not is_call and S < K) else 0.0)
        return {
            "price": intrinsic,
            "delta": delta_edge,
            "gamma": 0.0,
            "theta": 0.0,
            "vega": 0.0,
            "rho": 0.0,
            "vanna": 0.0,
            "charm": 0.0,
            "d1": 0.0,
            "d2": 0.0,
        }

    t_in = float(t_years)
    sig_in = float(sigma)
    if (min_t is None and t_in <= 0.0) or (min_sigma is None and sig_in <= 0.0):
        intrinsic = max(0.0, S - K) if is_call else max(0.0, K - S)
        delta_edge = 1.0 if (is_call and S > K) else (-1.0 if (not is_call and S < K) else 0.0)
        return {
            "price": intrinsic,
            "delta": delta_edge,
            "gamma": 0.0,
            "theta": 0.0,
            "vega": 0.0,
            "rho": 0.0,
            "vanna": 0.0,
            "charm": 0.0,
            "d1": 0.0,
            "d2": 0.0,
        }

    T = max(float(min_t) if min_t is not None else 1e-8, t_in)
    sig = max(float(min_sigma) if min_sigma is not None else 1e-6, sig_in)

    sqrt_T = math.sqrt(T)
    sig_sqrt_T = sig * sqrt_T
    d1 = (math.log(S / K) + (r + 0.5 * sig * sig) * T) / sig_sqrt_T
    d2 = d1 - sig_sqrt_T

    pdf_d1 = std_norm_pdf(d1)
    cdf_d1 = std_norm_cdf(d1)
    cdf_d2 = std_norm_cdf(d2)
    discount = math.exp(-r * T)

    if is_call:
        price = max(0.0, S * cdf_d1 - K * discount * cdf_d2)
        delta = cdf_d1
        theta_annual = -(S * pdf_d1 * sig) / (2.0 * sqrt_T) - r * K * discount * cdf_d2
        rho = (K * T * discount * cdf_d2) / 100.0
    else:
        cdf_neg_d1 = std_norm_cdf(-d1)
        cdf_neg_d2 = std_norm_cdf(-d2)
        price = max(0.0, K * discount * cdf_neg_d2 - S * cdf_neg_d1)
        delta = cdf_d1 - 1.0
        theta_annual = -(S * pdf_d1 * sig) / (2.0 * sqrt_T) + r * K * discount * cdf_neg_d2
        rho = (-K * T * discount * cdf_neg_d2) / 100.0

    gamma = pdf_d1 / (S * sig_sqrt_T)
    vega = (S * sqrt_T * pdf_d1) / 100.0
    theta_daily = theta_annual / theta_days_basis
    vanna = -(pdf_d1 * d2) / (sig * 100.0)
    # Exact q=0 Euler/calendar time decay of delta (identical d(N(d1))/dt for CE and PE)
    charm_daily = (pdf_d1 * (d2 / (2.0 * T) - r / sig_sqrt_T)) / theta_days_basis

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta": theta_daily,
        "vega": vega,
        "rho": rho,
        "vanna": vanna,
        "charm": charm_daily,
        "d1": d1,
        "d2": d2,
    }


def black76_greeks_raw(
    forward: float,
    strike: float,
    t_years: float,
    sigma: float,
    *,
    rate: float = RISK_FREE_RATE,
    option_type: str = "CE",
    min_t: float = 1e-5,
    min_sigma: float = 0.01,
    theta_days_basis: float = 365.0,
) -> dict[str, float]:
    """Compute exact unrounded Black-76 (futures option) price and 1st-order Greeks."""
    F = max(0.001, float(forward))
    K = max(0.001, float(strike))
    T = max(float(min_t), float(t_years))
    r = float(rate)
    sig = max(float(min_sigma), float(sigma))
    is_call = is_call_type(option_type)

    sqrt_T = math.sqrt(T)
    sig_sqrt_T = sig * sqrt_T
    d1 = (math.log(F / K) + 0.5 * sig * sig * T) / sig_sqrt_T
    d2 = d1 - sig_sqrt_T

    pdf_d1 = std_norm_pdf(d1)
    discount = math.exp(-r * T)

    if is_call:
        cdf_d1 = std_norm_cdf(d1)
        cdf_d2 = std_norm_cdf(d2)
        undisc = F * cdf_d1 - K * cdf_d2
        delta = discount * cdf_d1
    else:
        cdf_neg_d1 = std_norm_cdf(-d1)
        cdf_neg_d2 = std_norm_cdf(-d2)
        undisc = K * cdf_neg_d2 - F * cdf_neg_d1
        delta = -discount * cdf_neg_d1

    price = max(0.0, discount * undisc)
    theta_annual = -(discount * F * sig * pdf_d1) / (2.0 * sqrt_T) + r * discount * undisc
    gamma = (discount * pdf_d1) / (F * sig_sqrt_T)
    vega = (discount * F * sqrt_T * pdf_d1) / 100.0
    theta_daily = theta_annual / theta_days_basis

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta": theta_daily,
        "vega": vega,
        "d1": d1,
        "d2": d2,
    }


def solve_implied_vol_black76(
    market_price: float,
    forward: float,
    strike: float,
    dte_days: float,
    *,
    option_type: str = "CE",
    risk_free_rate: float = RISK_FREE_RATE,
    min_sigma: float = 0.02,
    max_sigma: float = 3.00,
    tol: float = 1e-5,
    max_iter: int = 60,
) -> Optional[float]:
    """Invert exact Black-76 price to decimal annualized IV via bounded bisection."""
    if (
        not math.isfinite(market_price)
        or not math.isfinite(forward)
        or not math.isfinite(strike)
        or not math.isfinite(dte_days)
        or market_price <= 0.0
        or forward <= 0.0
        or strike <= 0.0
        or dte_days <= 0.0
    ):
        return None

    # Allow intraday 0DTE inversion down to ~5 minutes (0.0035 days) without blowing up
    eff_dte_days = max(5.0 / (24.0 * 60.0), float(dte_days))
    t_years = eff_dte_days / 365.0
    df = math.exp(-risk_free_rate * t_years)
    is_call = is_call_type(option_type)
    disc_intrinsic = df * (max(0.0, forward - strike) if is_call else max(0.0, strike - forward))
    if market_price <= disc_intrinsic + 0.02:
        return None

    low = float(min_sigma)
    high = float(max_sigma)
    p_low = black76_greeks_raw(
        forward, strike, t_years, low, rate=risk_free_rate, option_type=option_type
    )["price"]
    p_high = black76_greeks_raw(
        forward, strike, t_years, high, rate=risk_free_rate, option_type=option_type
    )["price"]
    if market_price < p_low or market_price > p_high:
        return None

    for _ in range(max_iter):
        mid = 0.5 * (low + high)
        p_mid = black76_greeks_raw(
            forward, strike, t_years, mid, rate=risk_free_rate, option_type=option_type
        )["price"]
        if abs(p_mid - market_price) < tol or (high - low) < 1e-6:
            return round(mid, 6)
        if p_mid < market_price:
            low = mid
        else:
            high = mid
    return round(0.5 * (low + high), 6)


def solve_implied_vol_spot(
    market_price: float,
    spot: float,
    strike: float,
    dte_days: float,
    *,
    option_type: str = "CE",
    risk_free_rate: float = RISK_FREE_RATE,
    min_sigma: float = 0.005,
    max_sigma: float = 4.0,
    tol: float = 1e-4,
    max_iter: int = 25,
) -> Optional[float]:
    """Invert European spot Black-Scholes price to decimal IV via hybrid Newton/bisection."""
    if market_price <= 0.05 or spot <= 0.0 or strike <= 0.0 or dte_days <= 0.0:
        return None

    is_call = is_call_type(option_type)
    intrinsic = max(0.0, (spot - strike) if is_call else (strike - spot))
    if market_price < intrinsic * 0.995:
        return None

    t_years = float(dte_days) / 365.0
    sigma = 0.20
    low = float(min_sigma)
    high = float(max_sigma)

    for _ in range(max_iter):
        g = black_scholes_greeks_raw(
            spot,
            strike,
            t_years,
            sigma,
            rate=risk_free_rate,
            option_type=option_type,
            min_t=1e-6,
            min_sigma=min_sigma,
        )
        diff = g["price"] - market_price
        if abs(diff) < tol:
            return round(sigma, 4)

        vega_1pct = g["vega"]
        if vega_1pct > 1e-4:
            # g['vega'] is per 1% IV move -> dPrice/dSigma = vega_1pct * 100
            new_sigma = sigma - diff / (vega_1pct * 100.0)
            if low < new_sigma < high:
                sigma = new_sigma
                continue

        if diff > 0:
            high = sigma
        else:
            low = sigma
        sigma = 0.5 * (low + high)
        if abs(high - low) < tol:
            return round(sigma, 4)

    return round(sigma, 4) if (0.01 <= sigma <= 3.5) else None


def black76_higher_order_greeks(
    forward: float,
    strike: float,
    t_years: float,
    sigma: float,
    *,
    rate: float = RISK_FREE_RATE,
    option_type: str = "CE",
) -> dict[str, float]:
    """Closed-form Black-76 second/third-order Greeks: Vanna, Charm (daily), Vomma, Zomma.

    Conventions:
      - vanna: d(delta)/d(sigma) (decimal sigma)
      - charm_daily: -d(delta)/d(T) / 365.0 (daily delta drift toward expiry)
      - vomma: d(vega)/d(sigma) where vega is per 1.0 decimal sigma
      - zomma: d(gamma)/d(sigma)
    """
    F = max(1e-6, float(forward))
    K = max(1e-6, float(strike))
    T = max(1e-6, float(t_years))
    sig = max(1e-4, float(sigma))
    r = float(rate)

    sqrt_T = math.sqrt(T)
    sig_sqrt_T = sig * sqrt_T
    d1 = (math.log(F / K) + 0.5 * sig * sig * T) / sig_sqrt_T
    d2 = d1 - sig_sqrt_T
    pdf_d1 = std_norm_pdf(d1)
    disc = math.exp(-r * T)
    is_call = is_call_type(option_type)

    vega_raw = disc * F * sqrt_T * pdf_d1
    gamma = (disc * pdf_d1) / (F * sig_sqrt_T)
    vanna = -disc * pdf_d1 * (d2 / sig)
    vomma = vega_raw * ((d1 * d2) / sig)
    zomma = gamma * ((d1 * d2 - 1.0) / sig)

    cdf_d1 = std_norm_cdf(d1) if is_call else std_norm_cdf(-d1)
    dd1_dT = -math.log(F / K) / (2.0 * sig * T * sqrt_T) + sig / (4.0 * sqrt_T)
    if is_call:
        ddelta_dT = -r * disc * cdf_d1 + disc * pdf_d1 * dd1_dT
    else:
        ddelta_dT = r * disc * cdf_d1 + disc * pdf_d1 * dd1_dT
    charm_daily = -ddelta_dT / 365.0

    return {
        "vanna": vanna,
        "charm_daily": charm_daily,
        "vomma": vomma,
        "zomma": zomma,
    }
