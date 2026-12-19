"""analysis/ssvi_surface.py — Arbitrage-Free Gatheral & Jacquier (2014) SSVI Volatility Surface.

Implements global SSVI total implied variance parameterization across maturities:
    w(k, theta) = (theta / 2) * (1 + rho * phi(theta) * k + sqrt((phi(theta) * k + rho)^2 + 1 - rho^2))
with power-law mixing function:
    phi(theta) = eta / (theta^gamma * (1 + theta)^(1 - gamma))

Enforces strict static no-arbitrage bounds:
  - Calendar arbitrage-free: ATM total variance theta_t non-decreasing with expiry.
  - Butterfly arbitrage-free sufficient bound (Gatheral-Jacquier Theorem 4.2):
        eta * (1 + |rho|) <= 2  and  0 < gamma <= 0.5
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Optional, Sequence

import numpy as np
from scipy.optimize import minimize

from config.quant_policy import get_risk_free_rate


@dataclass(frozen=True)
class SSVIParameters:
    rho: float
    eta: float
    gamma: float
    rmse_total_var: float
    butterfly_arbitrage_free: bool
    calendar_arbitrage_free: bool
    converged: bool
    provenance: str = "GATHERAL_JACQUIER_SSVI"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_parity_forward(
    call_mid: float,
    put_mid: float,
    strike: float,
    t_years: float,
    risk_free_rate: Optional[float] = None,
) -> Optional[float]:
    """Compute implied forward price from Put-Call Parity: F = K + exp(r*T) * (C_mid - P_mid)."""
    if (
        call_mid <= 0.0
        or put_mid <= 0.0
        or strike <= 0.0
        or t_years < 0.0
        or not all(math.isfinite(x) for x in (call_mid, put_mid, strike, t_years))
    ):
        return None
    r = get_risk_free_rate() if risk_free_rate is None else float(risk_free_rate)
    fwd = float(strike) + math.exp(r * float(t_years)) * (float(call_mid) - float(put_mid))
    return float(fwd) if fwd > 0.0 and math.isfinite(fwd) else None


def ssvi_phi(theta: float, eta: float, gamma: float) -> float:
    """Power-law mixing function phi(theta) = eta / (theta^gamma * (1 + theta)^(1 - gamma))."""
    th = max(1e-8, float(theta))
    g = max(0.01, min(0.5, float(gamma)))
    return float(eta) / ((th**g) * ((1.0 + th) ** (1.0 - g)))


def ssvi_total_variance(
    log_moneyness: float | np.ndarray,
    theta: float,
    rho: float,
    eta: float,
    gamma: float,
) -> np.ndarray:
    """Evaluate SSVI total implied variance w(k, theta) = sigma_BS^2 * T."""
    k = np.asarray(log_moneyness, dtype=np.float64)
    th = max(1e-8, float(theta))
    phi = ssvi_phi(th, eta, gamma)
    pk = phi * k
    return 0.5 * th * (1.0 + rho * pk + np.sqrt((pk + rho) ** 2 + max(1e-10, 1.0 - rho * rho)))


def check_butterfly_arbitrage_free(eta: float, rho: float, gamma: float) -> bool:
    """Gatheral-Jacquier (2014) sufficient condition for zero butterfly arbitrage."""
    return bool(
        eta > 0.0 and 0.0 < gamma <= 0.5 and abs(rho) < 1.0 and eta * (1.0 + abs(rho)) <= 2.0
    )


def check_calendar_arbitrage_free(t_and_theta: Sequence[tuple[float, float]]) -> bool:
    """Verify ATM total variance theta is non-decreasing across sorted maturities."""
    if len(t_and_theta) < 2:
        return True
    ordered = sorted(t_and_theta, key=lambda pair: float(pair[0]))
    return all(
        float(ordered[i][1]) >= float(ordered[i - 1][1]) - 1e-8 for i in range(1, len(ordered))
    )


def calibrate_ssvi(
    observations: Sequence[tuple[float, float, float, float]],
) -> Optional[SSVIParameters]:
    """Fit global SSVI (rho, eta, gamma) under strict butterfly no-arbitrage bounds.

    Args:
        observations: Sequence of (log_moneyness_k, t_years, atm_total_var_theta, market_total_var_w).
    """
    valid = [
        (float(k), float(t), float(th), float(w))
        for k, t, th, w in observations
        if all(math.isfinite(x) for x in (k, t, th, w)) and t > 0.0 and th > 0.0 and w > 0.0
    ]
    if len(valid) < 4:
        return None

    k_arr = np.array([v[0] for v in valid], dtype=np.float64)
    th_arr = np.array([v[2] for v in valid], dtype=np.float64)
    w_arr = np.array([v[3] for v in valid], dtype=np.float64)

    # Unique (t, theta) pairs for calendar check
    tt_map: dict[float, float] = {}
    for _, t_v, th_v, _ in valid:
        tt_map[round(t_v, 6)] = th_v
    cal_ok = check_calendar_arbitrage_free(list(tt_map.items()))

    def _loss(params: np.ndarray) -> float:
        rho, eta_frac, gamma = float(params[0]), float(params[1]), float(params[2])
        # Parameterize eta = eta_frac * 2.0 / (1 + |rho|) so butterfly bound holds structurally
        max_eta = 2.0 / (1.0 + abs(rho))
        eta = max(1e-4, eta_frac * max_eta)
        phi_arr = np.array([ssvi_phi(th, eta, gamma) for th in th_arr], dtype=np.float64)
        pk = phi_arr * k_arr
        w_hat = (
            0.5 * th_arr * (1.0 + rho * pk + np.sqrt((pk + rho) ** 2 + max(1e-10, 1.0 - rho * rho)))
        )
        return float(np.mean((w_hat - w_arr) ** 2))

    res = minimize(
        _loss,
        x0=np.array([-0.35, 0.55, 0.35], dtype=np.float64),
        method="L-BFGS-B",
        bounds=[(-0.95, 0.95), (0.02, 0.999), (0.05, 0.50)],
    )
    rho_opt = float(res.x[0])
    eta_opt = float(res.x[1]) * (2.0 / (1.0 + abs(rho_opt)))
    gamma_opt = float(res.x[2])
    rmse = math.sqrt(max(0.0, float(res.fun)))
    bfly_ok = check_butterfly_arbitrage_free(eta_opt, rho_opt, gamma_opt)

    return SSVIParameters(
        rho=round(rho_opt, 6),
        eta=round(eta_opt, 6),
        gamma=round(gamma_opt, 6),
        rmse_total_var=round(rmse, 8),
        butterfly_arbitrage_free=bfly_ok,
        calendar_arbitrage_free=cal_ok,
        converged=bool(res.success),
    )


def compute_forward_volatility(
    t1_years: float,
    iv1_decimal: float,
    t2_years: float,
    iv2_decimal: float,
) -> Optional[float]:
    """Compute implied forward annualized volatility between expiries t1 < t2."""
    if t1_years <= 0 or t2_years <= t1_years or iv1_decimal <= 0 or iv2_decimal <= 0:
        return None
    w1 = (iv1_decimal**2) * t1_years
    w2 = (iv2_decimal**2) * t2_years
    if w2 < w1:
        # Calendar inversion detected — return None honestly instead of clamping to 0
        return None
    return float(math.sqrt((w2 - w1) / (t2_years - t1_years)))


def compute_25d_risk_reversal_and_butterfly(
    iv_25c: Optional[float],
    iv_25p: Optional[float],
    iv_atm: Optional[float],
) -> dict[str, Optional[float]]:
    """Compute standard 25-delta Risk Reversal (skew) and Butterfly (wings kurtosis)."""
    if (
        iv_25c is None
        or iv_25p is None
        or iv_atm is None
        or min(float(iv_25c), float(iv_25p), float(iv_atm)) <= 0
    ):
        return {"rr_25d": None, "rr_25d_norm": None, "bf_25d": None}
    c, p, a = float(iv_25c), float(iv_25p), float(iv_atm)
    rr = p - c
    bf = 0.5 * (p + c) - a
    return {
        "rr_25d": round(rr, 4),
        "rr_25d_norm": round(rr / a, 4),
        "bf_25d": round(bf, 4),
    }
