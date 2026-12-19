"""analysis/spot_shifted_gex.py — Vectorized Spot-Shifted Zero-Gamma Flip & Sensitivity Band.

Unlike naive per-strike cumulative GEX crossing checks, this module re-evaluates aggregate
Black-76 dealer gamma across a hypothetical spot grid S' in [0.95*S, 1.05*S] (51 points)
and solves Net_GEX(S') = 0 directly, reporting both dealer-positioning assumptions honestly.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Optional, Sequence

import numpy as np

from config.quant_policy import get_risk_free_rate


@dataclass(frozen=True)
class SpotShiftedGEXResult:
    spot: float
    zero_gamma_short_both: Optional[float]
    zero_gamma_long_call_short_put: Optional[float]
    net_gex_cr_at_spot_short_both: float
    net_gex_cr_at_spot_lcsp: float
    regime_short_both: str
    regime_lcsp: str
    assumption_note: str = (
        "Public OI cannot identify true dealer inventory; both sign conventions are reported "
        "as scenario sensitivity bands, never as verified institutional positioning."
    )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _bs_gamma_grid(
    spots: np.ndarray,
    strikes: np.ndarray,
    t_years: np.ndarray,
    sigmas: np.ndarray,
    rate: float,
) -> np.ndarray:
    """Compute Gamma matrix of shape (len(spots), len(contracts)) using Black-76 carry."""
    s = spots[:, None]
    k = strikes[None, :]
    t = np.maximum(1e-5, t_years[None, :])
    sig = np.maximum(1e-4, sigmas[None, :])
    sqrt_t = np.sqrt(t)
    sig_sqrt_t = sig * sqrt_t
    d1 = (np.log(s / k) + 0.5 * sig * sig * t) / sig_sqrt_t
    pdf_d1 = np.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    disc = np.exp(-rate * t)
    return (disc * pdf_d1) / (s * sig_sqrt_t)


def _find_zero_crossing(grid: np.ndarray, vals: np.ndarray) -> Optional[float]:
    for i in range(1, len(vals)):
        v0, v1 = float(vals[i - 1]), float(vals[i])
        if (v0 < 0.0 <= v1) or (v0 > 0.0 >= v1):
            denom = abs(v0) + abs(v1)
            frac = (abs(v0) / denom) if denom > 0 else 0.5
            return round(float(grid[i - 1] + frac * (grid[i] - grid[i - 1])), 2)
    return None


def compute_spot_shifted_zero_gamma(
    contracts: Sequence[dict[str, Any]],
    spot: float,
    *,
    grid_span_pct: float = 0.05,
    num_grid_points: int = 51,
    risk_free_rate: Optional[float] = None,
) -> Optional[SpotShiftedGEXResult]:
    """Compute vectorized spot-shifted Net GEX curves & Zero-Gamma flips across both dealer proxies.

    Each contract dict requires: strike, option_type ('CE'|'PE'), oi, iv_decimal, t_years, lot_size.
    Missing or invalid IV contracts are skipped honestly (zero synthetic 0.15 IV fabrication!).
    """
    if spot <= 0 or not contracts:
        return None
    r = get_risk_free_rate() if risk_free_rate is None else float(risk_free_rate)

    strikes_l, is_call_l, oi_l, iv_l, t_l, lot_l = [], [], [], [], [], []
    for c in contracts:
        try:
            k = float(c.get("strike") or 0.0)
            oi = float(c.get("oi") or 0.0)
            iv = float(c.get("iv_decimal") or 0.0)
            t = float(c.get("t_years") or 0.0)
            lot = float(c.get("lot_size") or 0.0)
            opt_t = str(c.get("option_type") or "").upper()
        except (TypeError, ValueError):
            continue
        if k <= 0 or oi <= 0 or iv <= 0 or t <= 0 or lot <= 0 or opt_t not in ("CE", "PE"):
            continue
        strikes_l.append(k)
        is_call_l.append(1.0 if opt_t == "CE" else -1.0)
        oi_l.append(oi)
        iv_l.append(iv)
        t_l.append(t)
        lot_l.append(lot)

    if len(strikes_l) < 2:
        return None

    spots = np.linspace(
        spot * (1.0 - grid_span_pct), spot * (1.0 + grid_span_pct), max(11, num_grid_points)
    )
    strikes = np.asarray(strikes_l, dtype=np.float64)
    sign_lcsp = np.asarray(is_call_l, dtype=np.float64)  # +1 calls, -1 puts
    oi_arr = np.asarray(oi_l, dtype=np.float64)
    iv_arr = np.asarray(iv_l, dtype=np.float64)
    t_arr = np.asarray(t_l, dtype=np.float64)
    lot_arr = np.asarray(lot_l, dtype=np.float64)

    gamma_mat = _bs_gamma_grid(spots, strikes, t_arr, iv_arr, r)
    # Rupee GEX in Crores per 1% spot move
    gex_unsigned = gamma_mat * ((spots[:, None] ** 2) * 0.01) * (oi_arr * lot_arr)[None, :] / 1e7

    curve_lcsp = np.sum(gex_unsigned * sign_lcsp[None, :], axis=1)
    # Short both sides: dealers carry negative gamma on both calls and puts
    curve_short_both = -np.sum(gex_unsigned, axis=1)

    mid_idx = int(np.argmin(np.abs(spots - spot)))
    net_lcsp = round(float(curve_lcsp[mid_idx]), 2)
    net_sb = round(float(curve_short_both[mid_idx]), 2)

    def _reg(val: float) -> str:
        return "POSITIVE" if val > 1.0 else ("NEGATIVE" if val < -1.0 else "BALANCED")

    return SpotShiftedGEXResult(
        spot=round(float(spot), 2),
        zero_gamma_short_both=_find_zero_crossing(spots, curve_short_both),
        zero_gamma_long_call_short_put=_find_zero_crossing(spots, curve_lcsp),
        net_gex_cr_at_spot_short_both=net_sb,
        net_gex_cr_at_spot_lcsp=net_lcsp,
        regime_short_both=_reg(net_sb),
        regime_lcsp=_reg(net_lcsp),
    )
