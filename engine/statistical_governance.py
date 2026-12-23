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
    dsr_probability: float | None  # P(SR_true > SR_star) in [0, 1] (DSR-L, Bailey-LdP 2014)
    sr_observed: float | None
    sr_benchmark: float | None
    skewness: float | None
    kurtosis_pearson: float | None
    n_obs: int
    n_trials: int
    passes_p05: bool
    dsr_ls_probability: float | None = None  # DSR-LS (Location-Scale, LdP & Porcu 2026)
    min_trl: int | None = None  # Minimum Track Record Length to clear DSR-L >= 0.95

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _expected_max_z(m: float) -> float:
    """Euler-Mascheroni GEV location approximation for E[max of M standard normals]."""
    eff_m = max(1.0, float(m))
    if eff_m <= 1.0 + 1e-9:
        return 0.0
    return float(
        (1.0 - _EULER_GAMMA) * _norm_ppf(1.0 - 1.0 / eff_m)
        + _EULER_GAMMA * _norm_ppf(1.0 - 1.0 / (eff_m * math.e))
    )


def _max_order_stat_var(m: float) -> float:
    """Approximate GEV variance factor of max of M standard normals (scale term for DSR-LS)."""
    eff_m = max(1.0, float(m))
    if eff_m <= 1.0 + 1e-9:
        return 0.0
    # Gumbel scaling parameter a_M ≈ 1 / sqrt(2 * ln(M)); Var[max] ≈ (pi^2 / 6) * a_M^2
    denom = max(0.5, 2.0 * math.log(eff_m))
    return float((math.pi**2 / 6.0) / denom)


def estimate_min_track_record_length(
    sr_observed: float,
    *,
    n_trials: float = 1.0,
    skewness: float = 0.0,
    kurtosis_pearson: float = 3.0,
    confidence: float = 0.95,
) -> int | None:
    """Estimate Minimum Track Record Length (observations) required for DSR-L >= confidence."""
    sr = float(sr_observed)
    if not math.isfinite(sr) or sr <= 1e-9:
        return None
    z_req = _norm_ppf(max(0.51, min(0.9999, float(confidence))))
    denom_inner = max(
        1e-9, 1.0 - float(skewness) * sr + ((float(kurtosis_pearson) - 1.0) / 4.0) * (sr**2)
    )
    e_max = _expected_max_z(n_trials)
    n_req = ((z_req * math.sqrt(denom_inner) + e_max) / sr) ** 2 + 1.0
    if not math.isfinite(n_req) or n_req > 1e8:
        return None
    return int(math.ceil(n_req))


def compute_effective_num_trials(
    returns_matrix: Sequence[Sequence[float]] | np.ndarray,
    *,
    method: str = "participation_ratio",
) -> float:
    """Compute effective independent trial count N_eff from correlated strategy return streams.

    Supports eigenvalue participation ratio ((sum λ)^2 / sum λ^2) and Shannon entropy
    (exp(-sum p_i ln p_i)) on the empirical correlation matrix (LdP & Porcu 2026 clustering).
    """
    arr = np.asarray(returns_matrix, dtype=np.float64)
    if arr.ndim != 2:
        return 1.0
    k_trials, t_obs = arr.shape
    if k_trials <= 1 or t_obs < 3:
        return float(max(1, k_trials))

    arr = np.where(np.isfinite(arr), arr, 0.0)
    stds = np.std(arr, axis=1, ddof=1)
    active = stds > 1e-12
    if int(np.sum(active)) <= 1:
        return 1.0
    sub = arr[active]
    corr = np.corrcoef(sub)
    if corr.ndim < 2 or not np.all(np.isfinite(corr)):
        corr = np.where(np.isfinite(corr), corr, 0.0)
        np.fill_diagonal(corr, 1.0)
    eigvals = np.maximum(np.linalg.eigvalsh(corr), 0.0)
    eig_sum = float(np.sum(eigvals))
    if eig_sum <= 1e-12:
        return 1.0

    if str(method).lower().strip() == "entropy":
        probs = eigvals / eig_sum
        probs = probs[probs > 1e-12]
        n_eff = float(np.exp(-np.sum(probs * np.log(probs))))
    else:
        n_eff = (eig_sum**2) / max(float(np.sum(eigvals**2)), 1e-12)
    return round(float(max(1.0, min(float(k_trials), n_eff))), 3)


def compute_deflated_sharpe_ratio(
    returns: Sequence[float],
    *,
    n_trials: float = 1,
    sr_trials_std: float | None = None,
    min_obs: int = 20,
) -> DSRResult:
    """Compute exact Bailey-LdP (2014) DSR-L and LdP-Porcu (2026) Location-Scale DSR-LS."""
    arr = np.asarray(
        [float(r) for r in returns if r is not None and math.isfinite(float(r))],
        dtype=np.float64,
    )
    n = int(len(arr))
    m_float = max(1.0, float(n_trials))
    m_int = max(1, int(round(m_float)))
    if n < max(5, int(min_obs)):
        return DSRResult(
            status="INSUFFICIENT_SAMPLE",
            dsr_probability=None,
            sr_observed=None,
            sr_benchmark=None,
            skewness=None,
            kurtosis_pearson=None,
            n_obs=n,
            n_trials=m_int,
            passes_p05=False,
            dsr_ls_probability=None,
            min_trl=None,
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
            n_trials=m_int,
            passes_p05=False,
            dsr_ls_probability=None,
            min_trl=None,
        )

    sr_obs = mu / std
    z = (arr - mu) / std
    skew = float(np.mean(z**3))
    kurt = float(np.mean(z**4))  # Pearson kurtosis (3.0 for Gaussian)

    # Expected maximum Sharpe across M (or effective N_eff) trials
    if m_float > 1.0 + 1e-9:
        sr_std = (
            float(sr_trials_std)
            if (sr_trials_std is not None and sr_trials_std > 0)
            else math.sqrt(1.0 / max(1, n - 1))
        )
        sr_star = sr_std * _expected_max_z(m_float)
        max_var_term = (sr_std**2) * _max_order_stat_var(m_float)
    else:
        sr_star = 0.0
        max_var_term = 0.0

    # Variance adjustment for non-normality (Lo 2002 / Mertens 2002 / Bailey-LdP 2014)
    denom_inner = 1.0 - skew * sr_obs + ((kurt - 1.0) / 4.0) * (sr_obs**2)
    if denom_inner <= 1e-9:
        denom_inner = 1e-9
    se_sr_sq = denom_inner / max(1, n - 1)
    z_stat = (sr_obs - sr_star) / math.sqrt(se_sr_sq)
    dsr_prob = _norm_cdf(z_stat)

    # Location-Scale DSR-LS (LdP & Porcu 2026): adds GEV dispersion of the max order statistic
    z_ls_stat = (sr_obs - sr_star) / math.sqrt(max(1e-12, se_sr_sq + max_var_term))
    dsr_ls_prob = _norm_cdf(z_ls_stat)

    min_trl = estimate_min_track_record_length(
        sr_obs, n_trials=m_float, skewness=skew, kurtosis_pearson=kurt, confidence=0.95
    )

    return DSRResult(
        status="OK",
        dsr_probability=round(dsr_prob, 6),
        sr_observed=round(sr_obs, 6),
        sr_benchmark=round(sr_star, 6),
        skewness=round(skew, 4),
        kurtosis_pearson=round(kurt, 4),
        n_obs=n,
        n_trials=m_int,
        passes_p05=bool(dsr_prob >= 0.95),
        dsr_ls_probability=round(dsr_ls_prob, 6),
        min_trl=min_trl,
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


def sync_aci_from_recent_outcomes(*, alerts_db_path: Any = None, aci_state_path: Any = None) -> int:
    """Incrementally feed resolved terminal trade outcomes from alerts.db into Adaptive Conformal (ACI)."""
    import json
    from config.paths import app_data_path
    from engine.db_pool import managed_sqlite_connection
    from engine.meta_labeler import update_aci_coverage
    from engine.storage.atomic_json import atomic_write_json

    db_p = alerts_db_path or app_data_path("alerts.db")
    if not db_p.exists():
        return 0

    from pathlib import Path

    cursor_p = (
        Path(aci_state_path).with_name("aci_sync_cursor.json")
        if aci_state_path is not None
        else app_data_path("calibration", "aci_sync_cursor.json")
    )
    seen_ids: set[str] = set()
    if cursor_p.exists():
        try:
            raw = json.loads(cursor_p.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("processed_ids"), list):
                seen_ids = {str(x) for x in raw["processed_ids"][-2000:]}
        except Exception:
            seen_ids = set()

    rows: list[tuple[str, str, float, str]] = []
    with managed_sqlite_connection(db_p, timeout_sec=5.0) as conn:
        tbls = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "trade_episodes" in tbls:
            ep_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(trade_episodes)").fetchall()
            }
            where_parts = ["r_multiple IS NOT NULL", "ABS(r_multiple) <= 10.0"]
            if "provenance" in ep_cols:
                where_parts.append("COALESCE(provenance, '') != 'CORRUPTED_TRAILED_SL'")
            arch_sel = "day_archetype" if "day_archetype" in ep_cols else "'UNAVAILABLE'"
            where_sql = " AND ".join(where_parts)
            for ep_id, win_loss, r_mult, vix_reg, day_arch in conn.execute(
                f"""
                SELECT episode_id, win_loss, r_multiple, vix_regime, {arch_sel}
                FROM trade_episodes
                WHERE {where_sql}
                ORDER BY created_at DESC
                LIMIT 200
                """
            ).fetchall():
                if ep_id and str(ep_id) not in seen_ids:
                    rows.append(
                        (
                            str(ep_id),
                            str(win_loss or "").upper(),
                            float(r_mult or 0.0),
                            f"{str(vix_reg or 'UNAVAILABLE').upper()}|{str(day_arch or 'UNAVAILABLE').upper()}",
                        )
                    )

    if not rows:
        return 0

    applied = 0
    for ep_id, win_loss, r_mult, reg_pair in reversed(rows):
        covered = bool(win_loss == "WIN" or r_mult > 0.0)
        vix_part, _, arch_part = reg_pair.partition("|")
        vol_bucket = (
            "VOLATILE"
            if ("ELEVATED" in vix_part or "HIGH" in vix_part or "EXTREME" in vix_part)
            else ("UNAVAILABLE" if vix_part in ("", "UNAVAILABLE") else "BALANCED")
        )
        arch_bucket = (
            "TREND"
            if "TREND" in arch_part
            else (
                "CHOP"
                if any(k in arch_part for k in ("NORMAL", "BALANCE", "VARIATION"))
                else "GLOBAL"
            )
        )
        bucket = (
            f"{vol_bucket}|{arch_bucket}"
            if (vol_bucket != "UNAVAILABLE" and arch_bucket != "GLOBAL")
            else (vol_bucket if vol_bucket != "UNAVAILABLE" else arch_bucket)
        )
        update_aci_coverage(was_covered=covered, regime=bucket, path=aci_state_path)
        seen_ids.add(ep_id)
        applied += 1

    cursor_p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(cursor_p, {"processed_ids": sorted(seen_ids)[-2000:]}, indent=2)
    return applied
