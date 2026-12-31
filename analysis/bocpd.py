"""analysis/bocpd.py — Lightweight Causal Bayesian Online Changepoint Detection (BOCPD).

Implements Adams & MacKay (2007) Student-t conjugate predictive online run-length filtering
with constant hazard rate H = 1 / expected_regime_len.

Detects intraday structural shifts (chop -> breakout, trend -> exhaustion) causally on the
exact bar it occurs—eliminating the 5–10 bar lag inherent to rolling ADX/CHOP indicators.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Sequence

import numpy as np


@dataclass(frozen=True)
class BOCPDState:
    status: str  # OK | INSUFFICIENT_DATA
    expected_run_length: float
    map_run_length: int
    changepoint_prob_recent: float  # P(run_length <= recent_window)
    regime_break_detected: bool
    observations: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _student_t_pdf(
    x: float, mu: np.ndarray, kappa: np.ndarray, alpha: np.ndarray, beta: np.ndarray
) -> np.ndarray:
    """Vectorized Student-t predictive density for Normal-Inverse-Gamma conjugate prior."""
    from scipy.special import gammaln

    df = 2.0 * alpha
    scale_sq = (beta * (kappa + 1.0)) / (alpha * kappa)
    z_sq = ((x - mu) ** 2) / (df * np.maximum(1e-12, scale_sq))
    log_c = (
        gammaln(0.5 * (df + 1.0))
        - gammaln(0.5 * df)
        - 0.5 * np.log(df * math.pi * np.maximum(1e-12, scale_sq))
    )
    log_p = log_c - 0.5 * (df + 1.0) * np.log1p(z_sq)
    return np.exp(np.clip(log_p, -60.0, 60.0))


def run_bocpd(
    series: Sequence[float],
    *,
    hazard_lambda: float = 25.0,
    mu0: float = 0.0,
    kappa0: float = 0.5,
    alpha0: float = 2.5,
    beta0: float = 2.0,
    recent_window: int = 3,
    break_threshold: float = 0.45,
    max_run_length: int = 120,
) -> BOCPDState:
    """Run strictly causal online Student-t BOCPD over a 1D return/feature sequence."""
    vals = [float(v) for v in series if v is not None and math.isfinite(float(v))]
    if len(vals) < 6:
        return BOCPDState(
            status="INSUFFICIENT_DATA",
            expected_run_length=0.0,
            map_run_length=0,
            changepoint_prob_recent=0.0,
            regime_break_detected=False,
            observations=len(vals),
        )

    hazard = 1.0 / max(2.0, float(hazard_lambda))
    r_probs = np.array([1.0], dtype=np.float64)
    mu = np.array([float(mu0)], dtype=np.float64)
    kappa = np.array([float(kappa0)], dtype=np.float64)
    alpha = np.array([float(alpha0)], dtype=np.float64)
    beta = np.array([float(beta0)], dtype=np.float64)

    for x in vals:
        pred = _student_t_pdf(x, mu, kappa, alpha, beta)
        growth = r_probs * pred * (1.0 - hazard)
        cp_mass = float(np.sum(r_probs * pred * hazard))

        new_r = np.empty(min(max_run_length, len(growth) + 1), dtype=np.float64)
        new_r[0] = cp_mass
        tail_n = len(new_r) - 1
        new_r[1:] = growth[:tail_n]
        # Preserve truncated tail probability mass in final bin rather than inflating r=0
        if len(growth) > tail_n:
            new_r[-1] += float(np.sum(growth[tail_n:]))
        total = float(np.sum(new_r))
        if total > 0 and math.isfinite(total):
            r_probs = new_r / total
        else:
            r_probs = np.zeros_like(new_r)
            r_probs[0] = 1.0

        # Conjugate Normal-Inverse-Gamma hyperparameter update
        new_kappa = kappa + 1.0
        new_mu = (kappa * mu + x) / new_kappa
        new_alpha = alpha + 0.5
        new_beta = beta + (kappa * (x - mu) ** 2) / (2.0 * new_kappa)

        mu = np.concatenate(([mu0], new_mu))[: len(r_probs)]
        kappa = np.concatenate(([kappa0], new_kappa))[: len(r_probs)]
        alpha = np.concatenate(([alpha0], new_alpha))[: len(r_probs)]
        beta = np.concatenate(([beta0], new_beta))[: len(r_probs)]

    run_lengths = np.arange(len(r_probs), dtype=np.float64)
    exp_rl = float(np.sum(run_lengths * r_probs))
    map_rl = int(np.argmax(r_probs))
    win = max(1, min(len(r_probs), int(recent_window) + 1))
    cp_recent = float(np.sum(r_probs[:win]))

    return BOCPDState(
        status="OK",
        expected_run_length=round(exp_rl, 2),
        map_run_length=map_rl,
        changepoint_prob_recent=round(cp_recent, 4),
        regime_break_detected=bool(cp_recent >= break_threshold),
        observations=len(vals),
    )
