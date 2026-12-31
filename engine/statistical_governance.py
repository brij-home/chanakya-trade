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
    z_stat: float | None = None  # Underlying PSR/DSR-L z-statistic (sr_obs - sr_star) / SE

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
        z_stat=round(z_stat, 4),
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


def compute_venn_abers_bounds(
    cal_probs: Sequence[float],
    cal_labels: Sequence[int | float],
    query_probs: Sequence[float],
) -> list[tuple[float, float]]:
    """Inductive Venn-Abers Predictor returning finite-sample calibrated bounds [p0, p1].

    Fits two isotonic regressions per query point (assuming label 0 and label 1)
    so width ``p1 - p0`` honestly measures epistemic calibration uncertainty.
    """
    from sklearn.isotonic import IsotonicRegression

    p_c = np.clip(np.asarray(cal_probs, dtype=np.float64), 1e-4, 1.0 - 1e-4)
    y_c = np.asarray(cal_labels, dtype=np.float64)
    n = min(len(p_c), len(y_c))
    q_arr = np.clip(np.asarray(query_probs, dtype=np.float64), 1e-4, 1.0 - 1e-4)
    if n < 12 or len(np.unique(y_c[:n])) < 2:
        return [(0.0, 1.0) for _ in q_arr]
    p_c, y_c = p_c[:n], y_c[:n]

    bounds: list[tuple[float, float]] = []
    iso0 = IsotonicRegression(out_of_bounds="clip")
    iso1 = IsotonicRegression(out_of_bounds="clip")
    for q in q_arr:
        p_ext = np.append(p_c, q)
        p0 = float(iso0.fit(p_ext, np.append(y_c, 0.0)).predict([q])[0])
        p1 = float(iso1.fit(p_ext, np.append(y_c, 1.0)).predict([q])[0])
        lo, hi = min(p0, p1), max(p0, p1)
        bounds.append((round(max(0.0, lo), 6), round(min(1.0, hi), 6)))
    return bounds


def compute_population_stability_index(
    expected: Sequence[float],
    actual: Sequence[float],
    *,
    n_bins: int = 10,
    eps: float = 1e-4,
) -> dict[str, Any]:
    """Compute Population Stability Index (PSI) across quantile bins of reference distribution."""
    exp_a = np.asarray(
        [float(v) for v in expected if v is not None and math.isfinite(float(v))], dtype=np.float64
    )
    act_a = np.asarray(
        [float(v) for v in actual if v is not None and math.isfinite(float(v))], dtype=np.float64
    )
    if len(exp_a) < 10 or len(act_a) < 10:
        return {"status": "INSUFFICIENT_SAMPLE", "psi": None, "drift_level": "UNKNOWN"}
    edges = np.unique(np.quantile(exp_a, np.linspace(0.0, 1.0, max(3, int(n_bins)) + 1)))
    if len(edges) < 3:
        return {"status": "ZERO_VARIANCE", "psi": None, "drift_level": "UNKNOWN"}
    edges[0] = -np.inf
    edges[-1] = np.inf
    e_cnt, _ = np.histogram(exp_a, bins=edges)
    a_cnt, _ = np.histogram(act_a, bins=edges)
    e_pct = np.maximum(eps, e_cnt / float(len(exp_a)))
    a_pct = np.maximum(eps, a_cnt / float(len(act_a)))
    psi = float(np.sum((a_pct - e_pct) * np.log(a_pct / e_pct)))
    level = "SIGNIFICANT" if psi >= 0.25 else ("MODERATE" if psi >= 0.10 else "NONE")
    return {
        "status": "OK",
        "psi": round(psi, 4),
        "drift_level": level,
        "n_ref": len(exp_a),
        "n_cur": len(act_a),
    }


def compute_ks_drift_test(
    reference: Sequence[float],
    current: Sequence[float],
    *,
    alpha: float = 0.05,
) -> dict[str, Any]:
    """Two-sample Kolmogorov-Smirnov distribution drift test (scipy.stats.ks_2samp)."""
    from scipy.stats import ks_2samp

    ref_a = np.asarray(
        [float(v) for v in reference if v is not None and math.isfinite(float(v))], dtype=np.float64
    )
    cur_a = np.asarray(
        [float(v) for v in current if v is not None and math.isfinite(float(v))], dtype=np.float64
    )
    if len(ref_a) < 5 or len(cur_a) < 5:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "statistic": None,
            "p_value": None,
            "drift_detected": False,
        }
    res = ks_2samp(ref_a, cur_a)
    stat = float(res.statistic)
    pval = float(res.pvalue)
    return {
        "status": "OK",
        "statistic": round(stat, 4),
        "p_value": round(pval, 6),
        "drift_detected": bool(pval < float(alpha)),
        "n_ref": len(ref_a),
        "n_cur": len(cur_a),
    }


def compute_overlapping_label_uniqueness(
    intervals: Sequence[tuple[int, int]],
) -> np.ndarray:
    """Compute Lopez de Prado average uniqueness weights w_i = mean_{t in [s_i, e_i]}(1 / c_t)."""
    n = len(intervals)
    if n == 0:
        return np.array([], dtype=np.float64)
    min_t = min(int(s) for s, _ in intervals)
    max_t = max(int(e) for _, e in intervals)
    span = max(1, max_t - min_t + 1)
    conc = np.zeros(span, dtype=np.float64)
    for s, e in intervals:
        s_i = int(s) - min_t
        e_i = max(s_i, int(e) - min_t)
        conc[s_i : e_i + 1] += 1.0
    weights = np.zeros(n, dtype=np.float64)
    for i, (s, e) in enumerate(intervals):
        s_i = int(s) - min_t
        e_i = max(s_i, int(e) - min_t)
        seg = conc[s_i : e_i + 1]
        weights[i] = float(np.mean(1.0 / np.maximum(seg, 1.0)))
    return weights


def compute_hansen_spa_pvalue(
    excess_returns_matrix: Sequence[Sequence[float]] | np.ndarray,
    *,
    n_bootstrap: int = 500,
    block_len: int = 5,
    seed: int = 42,
) -> dict[str, Any]:
    """Hansen (2005) Superior Predictive Ability (SPA_c) stationary-bootstrap p-value.

    Tests H0: max_{k=1..K} E[d_{k,t}] <= 0 across K candidate strategies vs benchmark.
    """
    d = np.asarray(excess_returns_matrix, dtype=np.float64)
    if d.ndim == 1:
        d = d.reshape(1, -1)
    if d.ndim != 2 or d.shape[1] < 10 or d.shape[0] < 1:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "p_value": None,
            "t_spa": None,
            "rejects_null_p05": False,
        }
    d = np.where(np.isfinite(d), d, 0.0)
    k_strat, t_obs = d.shape
    means = np.mean(d, axis=1)
    stds = np.std(d, axis=1, ddof=1)
    if not np.any(stds > 1e-12):
        return {
            "status": "ZERO_VARIANCE",
            "p_value": None,
            "t_spa": None,
            "rejects_null_p05": False,
        }
    omega = np.maximum(stds, 1e-12)
    t_stats = math.sqrt(float(t_obs)) * (means / omega)
    t_spa = max(0.0, float(np.max(t_stats)))

    # Studentized consistent recentering threshold (Hansen 2005 SPA_c)
    recenter_thr = -omega * math.sqrt(
        2.0 * math.log(max(math.e, math.log(float(t_obs)))) / float(t_obs)
    )
    mu_c = np.where(means >= recenter_thr, means, 0.0).reshape(-1, 1)
    centered = d - means.reshape(-1, 1) + mu_c

    rng = np.random.default_rng(int(seed))
    p_geom = 1.0 / max(1.0, float(block_len))
    n_boot = max(50, int(n_bootstrap))
    exceed = 0
    for _ in range(n_boot):
        idx = np.empty(t_obs, dtype=np.int64)
        idx[0] = int(rng.integers(0, t_obs))
        jumps = rng.random(t_obs - 1) < p_geom
        for t in range(1, t_obs):
            idx[t] = int(rng.integers(0, t_obs)) if jumps[t - 1] else (idx[t - 1] + 1) % t_obs
        b_means = np.mean(centered[:, idx], axis=1)
        b_stat = max(0.0, float(np.max(math.sqrt(float(t_obs)) * (b_means / omega))))
        if b_stat >= t_spa:
            exceed += 1
    p_val = float(exceed + 1) / float(n_boot + 1)
    return {
        "status": "OK",
        "t_spa": round(t_spa, 4),
        "p_value": round(p_val, 6),
        "rejects_null_p05": bool(p_val < 0.05),
        "n_strategies": int(k_strat),
        "n_obs": int(t_obs),
    }


def record_aci_interval_observation(
    *,
    y_obs: float,
    p_lower: float,
    p_upper: float,
    regime: str = "GLOBAL",
    sleeve: str | None = None,
    aci_state_path: Any = None,
) -> bool:
    """Update ACI strictly with true interval coverage I(y_obs in [p_lower, p_upper])."""
    from engine.meta_labeler import update_aci_coverage

    lo = min(float(p_lower), float(p_upper))
    hi = max(float(p_lower), float(p_upper))
    covered = bool(lo <= float(y_obs) <= hi)
    update_aci_coverage(was_covered=covered, regime=regime, sleeve=sleeve, path=aci_state_path)
    return covered


def sync_aci_from_recent_outcomes(*, alerts_db_path: Any = None, aci_state_path: Any = None) -> int:
    """Incrementally feed ONLY verified conformal-interval coverage events into ACI.

    Never feeds raw trade win/loss or R-multiples as ``was_covered`` (Gibbs & Candes 2021):
    rows lacking explicit ``conformal_p_lower`` / ``conformal_p_upper`` bounds are skipped cleanly.
    """
    import json
    from pathlib import Path
    from config.paths import app_data_path
    from engine.db_pool import managed_sqlite_connection
    from engine.storage.atomic_json import atomic_write_json

    db_p = Path(alerts_db_path) if alerts_db_path is not None else app_data_path("alerts.db")
    if not db_p.exists():
        return 0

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

    rows: list[tuple[str, float, float, float, str, str | None]] = []
    with managed_sqlite_connection(db_p, timeout_sec=5.0) as conn:
        tbls = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        # Only consume tables that actually persist explicit predicted conformal bounds
        if "conformal_predictions" in tbls:
            for obs_id, y_obs, p_lo, p_hi, reg, slv in conn.execute(
                """
                SELECT obs_id, y_obs, p_lower, p_upper, regime, sleeve
                FROM conformal_predictions
                WHERE y_obs IS NOT NULL AND p_lower IS NOT NULL AND p_upper IS NOT NULL
                ORDER BY recorded_at DESC
                LIMIT 200
                """
            ).fetchall():
                if obs_id and str(obs_id) not in seen_ids:
                    rows.append(
                        (
                            str(obs_id),
                            float(y_obs),
                            float(p_lo),
                            float(p_hi),
                            str(reg or "GLOBAL").upper(),
                            str(slv).upper() if slv else None,
                        )
                    )
        elif "trade_episodes" in tbls:
            ep_cols = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(trade_episodes)").fetchall()
            }
            if {"conformal_p_lower", "conformal_p_upper"}.issubset(ep_cols):
                where_parts = [
                    "r_multiple IS NOT NULL",
                    "conformal_p_lower IS NOT NULL",
                    "conformal_p_upper IS NOT NULL",
                    "ABS(r_multiple) <= 10.0",
                ]
                if "provenance" in ep_cols:
                    where_parts.append("COALESCE(provenance, '') != 'CORRUPTED_TRAILED_SL'")
                arch_sel = "day_archetype" if "day_archetype" in ep_cols else "'UNAVAILABLE'"
                for ep_id, win_loss, r_mult, p_lo, p_hi, vix_reg, day_arch in conn.execute(
                    f"""
                    SELECT episode_id, win_loss, r_multiple, conformal_p_lower, conformal_p_upper,
                           vix_regime, {arch_sel}
                    FROM trade_episodes
                    WHERE {" AND ".join(where_parts)}
                    ORDER BY created_at DESC
                    LIMIT 200
                    """
                ).fetchall():
                    if ep_id and str(ep_id) not in seen_ids:
                        y_bin = (
                            1.0
                            if (str(win_loss or "").upper() == "WIN" or float(r_mult or 0.0) > 0.0)
                            else 0.0
                        )
                        vix_part = str(vix_reg or "UNAVAILABLE").upper()
                        arch_part = str(day_arch or "UNAVAILABLE").upper()
                        vol_bucket = (
                            "VOLATILE"
                            if (
                                "ELEVATED" in vix_part
                                or "HIGH" in vix_part
                                or "EXTREME" in vix_part
                            )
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
                        rows.append((str(ep_id), y_bin, float(p_lo), float(p_hi), bucket, None))

    if not rows:
        return 0

    applied = 0
    for obs_id, y_obs, p_lo, p_hi, bucket, slv in reversed(rows):
        record_aci_interval_observation(
            y_obs=y_obs,
            p_lower=p_lo,
            p_upper=p_hi,
            regime=bucket,
            sleeve=slv,
            aci_state_path=aci_state_path,
        )
        seen_ids.add(obs_id)
        applied += 1

    cursor_p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(cursor_p, {"processed_ids": sorted(seen_ids)[-2000:]}, indent=2)
    return applied
