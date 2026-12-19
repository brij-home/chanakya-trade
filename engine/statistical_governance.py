"""engine/statistical_governance.py — True Bailey-Lopez de Prado DSR & Small-Sample Calibration.

Provides:
  1. Exact Deflated Sharpe Ratio (DSR, Bailey & Lopez de Prado 2014) adjusting for
     sample length, skewness, Pearson kurtosis, and multiple-testing trial count M.
  2. Sample-size-aware probability calibrator exporting a monotone (iso_x, iso_y) lookup:
     Platt logistic scaling when N < 250 (prevents isotonic step overfitting),
     IsotonicRegression when N >= 250.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Sequence

import numpy as np

_EULER_GAMMA = 0.5772156649015329


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam-free binary search inverse standard normal CDF (accurate to <1e-7)."""
    q = max(1e-9, min(1.0 - 1e-9, float(p)))
    lo, hi = -8.0, 8.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if _norm_cdf(mid) < q:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


@dataclass(frozen=True)
class DSRResult:
    status: str  # OK | INSUFFICIENT_SAMPLE | ZERO_VARIANCE
    dsr_probability: float | None  # P(SR_true > SR_star) in [0, 1]
    sr_observed: float | None
    sr_benchmark: float | None
    skewness: float | None
    kurtosis_pearson: float | None
    n_obs: int
    n_trials: int
    passes_p05: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_deflated_sharpe_ratio(
    returns: Sequence[float],
    *,
    n_trials: int = 1,
    sr_trials_std: float | None = None,
    min_obs: int = 20,
) -> DSRResult:
    """Compute exact Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio (non-annualized per-period)."""
    arr = np.asarray(
        [float(r) for r in returns if r is not None and math.isfinite(float(r))],
        dtype=np.float64,
    )
    n = int(len(arr))
    m = max(1, int(n_trials))
    if n < max(5, int(min_obs)):
        return DSRResult(
            status="INSUFFICIENT_SAMPLE",
            dsr_probability=None,
            sr_observed=None,
            sr_benchmark=None,
            skewness=None,
            kurtosis_pearson=None,
            n_obs=n,
            n_trials=m,
            passes_p05=False,
        )

    mu = float(np.mean(arr))
    std = float(np.std(arr, ddof=1))
    if std <= 1e-12:
        return DSRResult(
            status="ZERO_VARIANCE",
            dsr_probability=None,
            sr_observed=None,
            sr_benchmark=None,
            skewness=None,
            kurtosis_pearson=None,
            n_obs=n,
            n_trials=m,
            passes_p05=False,
        )

    sr_obs = mu / std
    z = (arr - mu) / std
    skew = float(np.mean(z**3))
    kurt = float(np.mean(z**4))  # Pearson kurtosis (3.0 for Gaussian)

    # Expected maximum Sharpe across M independent trials
    if m > 1:
        sr_std = (
            float(sr_trials_std)
            if (sr_trials_std is not None and sr_trials_std > 0)
            else math.sqrt(1.0 / max(1, n - 1))
        )
        sr_star = sr_std * (
            (1.0 - _EULER_GAMMA) * _norm_ppf(1.0 - 1.0 / m)
            + _EULER_GAMMA * _norm_ppf(1.0 - 1.0 / (m * math.e))
        )
    else:
        sr_star = 0.0

    # Variance adjustment for non-normality (Lo 2002 / Mertens 2002 / Bailey-LdP 2014)
    denom_inner = 1.0 - skew * sr_obs + ((kurt - 1.0) / 4.0) * (sr_obs**2)
    if denom_inner <= 1e-9:
        denom_inner = 1e-9
    z_stat = ((sr_obs - sr_star) * math.sqrt(max(1, n - 1))) / math.sqrt(denom_inner)
    dsr_prob = _norm_cdf(z_stat)

    return DSRResult(
        status="OK",
        dsr_probability=round(dsr_prob, 6),
        sr_observed=round(sr_obs, 6),
        sr_benchmark=round(sr_star, 6),
        skewness=round(skew, 4),
        kurtosis_pearson=round(kurt, 4),
        n_obs=n,
        n_trials=m,
        passes_p05=bool(dsr_prob >= 0.95),
    )


def fit_monotone_calibrator(
    probs: Sequence[float],
    labels: Sequence[int | float],
    *,
    isotonic_min_samples: int = 250,
) -> tuple[list[float], list[float], str]:
    """Fit Platt scaling (N < 250) or IsotonicRegression (N >= 250), exported as monotone (x, y) grid.

    Returns:
        (x_grid, y_grid, method_name) where method_name in {"PLATT", "ISOTONIC", "IDENTITY"}.
    """
    p = np.clip(np.asarray(probs, dtype=np.float64), 1e-4, 1.0 - 1e-4)
    y = np.asarray(labels, dtype=np.float64)
    n = min(len(p), len(y))
    if n < 12 or len(np.unique(y[:n])) < 2:
        return [0.0, 1.0], [0.0, 1.0], "IDENTITY"
    p, y = p[:n], y[:n]

    if n >= int(isotonic_min_samples):
        from sklearn.isotonic import IsotonicRegression

        iso = IsotonicRegression(out_of_bounds="clip")
        iso.fit(p, y)
        return (
            [round(float(v), 6) for v in iso.X_thresholds_.tolist()],
            [round(float(v), 6) for v in iso.y_thresholds_.tolist()],
            "ISOTONIC",
        )

    # Platt logistic scaling on logit(p) for small calibration samples
    from sklearn.linear_model import LogisticRegression

    logits = np.log(p / (1.0 - p)).reshape(-1, 1)
    lr = LogisticRegression(C=1.0, solver="lbfgs")
    lr.fit(logits, y.astype(int))
    grid_p = np.linspace(0.02, 0.98, 25, dtype=np.float64)
    grid_logits = np.log(grid_p / (1.0 - grid_p)).reshape(-1, 1)
    cal_y = lr.predict_proba(grid_logits)[:, 1]
    # Enforce monotonicity defensively (slope >= 0)
    if float(lr.coef_[0][0]) < 0.0:
        return [0.0, 1.0], [0.0, 1.0], "IDENTITY"
    return (
        [round(float(v), 6) for v in grid_p.tolist()],
        [round(float(v), 6) for v in cal_y.tolist()],
        "PLATT",
    )
