"""
alpha/meta_model_trainer.py
───────────────────────────
Purged Walk-Forward LightGBM Stratified Ensemble Training & Regularized Platt Calibration.
Split out from ``alpha/meta_model.py`` to satisfy strict <800L modular discipline.
"""

from __future__ import annotations

import inspect
import logging
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Mapping, Optional, Sequence

try:
    import lightgbm as lgb
except ImportError:  # pragma: no cover - optional training dependency
    lgb = None  # type: ignore[assignment]
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold

from analysis.ml_analyst import purged_walk_forward_splits
from config.constants import IST
from config.runtime_profile import RuntimeProfile
from engine.meta_labeler import (
    META_FEATURE_NAMES,
    MIN_META_CALIBRATION_TRADES,
    MIN_SIDE_COUNT,
    extract_meta_feature_vector,
)

logger = logging.getLogger("alpha.meta_model")

_PROB_CLIP_LO = 0.05
_PROB_CLIP_HI = 0.95
_LR_USES_ALPHA = "alpha" in inspect.signature(LogisticRegression.__init__).parameters


def _make_logistic_regression(c_val: float, **kwargs: Any) -> LogisticRegression:
    """Instantiate LogisticRegression using `alpha=1/C` on sklearn 1.10+ (zero FutureWarning)."""
    if _LR_USES_ALPHA:
        return LogisticRegression(alpha=1.0 / float(c_val), **kwargs)
    return LogisticRegression(C=float(c_val), **kwargs)


@dataclass
class LGBMPurgedMetaArtifact:
    status: str  # "CALIBRATED" | "UNCALIBRATED"
    sample_count: int
    win_count: int
    loss_count: int
    avg_win_r: float
    avg_loss_r: float
    oos_folds_evaluated: int
    oos_brier_lgbm: float
    oos_brier_baseline: float
    beats_baseline: bool
    feature_names: tuple[str, ...] = META_FEATURE_NAMES
    trained_at: str = ""
    provenance: str = "RESEARCH_ONLY_LGBM_PURGED_WF"
    profit_factor_after_tco: Optional[float] = None
    max_drawdown_pct: Optional[float] = None
    sharpe: Optional[float] = None
    promoted_sleeves: tuple[str, ...] = ()
    parked_sleeves: tuple[str, ...] = ()
    sleeve_summary: dict[str, dict[str, Any]] = field(default_factory=dict)
    oos_brier_constant: Optional[float] = None
    brier_skill_score: Optional[float] = None
    brier_skill_score_causal: Optional[float] = None
    expected_calibration_error: Optional[float] = None
    sleeve_calibration: dict[str, dict[str, Any]] = field(default_factory=dict)
    conformal_q: float = 0.14
    outcomes_already_net_of_cost: bool = False
    _model: Any = field(default=None, repr=False)
    _calibrator: Any = field(default=None, repr=False)
    _means: Optional[np.ndarray] = field(default=None, repr=False)


def _uncalibrated_artifact(
    n: int,
    ref_now: str,
    provenance: str,
    wins: int = 0,
    losses: int = 0,
    avg_win: float = 0.0,
    avg_loss: float = 0.0,
) -> LGBMPurgedMetaArtifact:
    return LGBMPurgedMetaArtifact(
        status="UNCALIBRATED",
        sample_count=n,
        win_count=wins,
        loss_count=losses,
        avg_win_r=round(avg_win, 4),
        avg_loss_r=round(avg_loss, 4),
        oos_folds_evaluated=0,
        oos_brier_lgbm=1.0,
        oos_brier_baseline=1.0,
        beats_baseline=False,
        trained_at=ref_now,
        provenance=provenance,
    )


def _compute_ece(p_cal: np.ndarray, y_true: np.ndarray, n_bins: int = 10) -> float:
    """Compute Expected Calibration Error (ECE) over equal-mass predicted probability quantile bins."""
    n_obs = len(y_true)
    if n_obs == 0:
        return 0.0
    eff_bins = max(1, min(int(n_bins), n_obs if n_obs < 10 else max(2, n_obs // 3)))
    order = np.argsort(p_cal, kind="mergesort")
    ece = 0.0
    for chunk in np.array_split(order, eff_bins):
        if len(chunk) == 0:
            continue
        ece += (len(chunk) / float(n_obs)) * abs(
            float(np.mean(p_cal[chunk])) - float(np.mean(y_true[chunk]))
        )
    return float(ece)


def _clip_prob(p: Any) -> Any:
    return np.clip(p, _PROB_CLIP_LO, _PROB_CLIP_HI)


def _prob_to_logit(p: Any) -> Any:
    pc = _clip_prob(p)
    return np.log(pc / (1.0 - pc))


def _logit_to_prob(z: Any) -> Any:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -12.0, 12.0)))


def _extract_sleeve_name(rec: Mapping[str, Any], fd: Optional[Mapping[str, Any]] = None) -> str:
    raw = (
        rec.get("sleeve")
        or rec.get("strategy")
        or rec.get("strategy_family")
        or ((fd or {}).get("sleeve") if isinstance(fd, Mapping) else None)
        or ((fd or {}).get("strategy") if isinstance(fd, Mapping) else None)
        or "GLOBAL"
    )
    return str(raw).upper().strip() or "GLOBAL"


def _build_meta_lgbm_classifier(
    n_rows: int,
    runtime_profile: RuntimeProfile,
    *,
    max_depth: int = 1,
    num_leaves: int = 2,
    min_split_gain: float = 0.08,
    reg_lambda: float = 2.0,
) -> Any:
    """Build regularized monotone-friendly GBDT meta-classifier sized cleanly for F&O cohorts."""
    meta_mod = sys.modules.get("alpha.meta_model")
    eff_lgb = getattr(meta_mod, "lgb", lgb) if meta_mod is not None else lgb
    if eff_lgb is None:
        raise ImportError(
            "lightgbm is required for meta-model training (_build_meta_lgbm_classifier)."
        )
    return eff_lgb.LGBMClassifier(
        n_estimators=55,
        max_depth=max_depth,
        num_leaves=num_leaves,
        learning_rate=0.07,
        subsample=0.85,
        subsample_freq=1,
        colsample_bytree=1.0,
        min_child_samples=max(6, int(n_rows) // 10),
        min_split_gain=min_split_gain,
        reg_lambda=reg_lambda,
        reg_alpha=0.2,
        random_state=42,
        n_jobs=runtime_profile.lgbm_n_jobs,
        device_type=runtime_profile.lgbm_device_type,
        verbosity=-1,
    )


def _fit_stratified_ensemble(
    X_raw: np.ndarray,
    y_arr: np.ndarray,
    sleeves: Sequence[str],
    priors: Mapping[str, float],
    p_global: float,
    runtime_profile: RuntimeProfile,
    sample_weight: Optional[np.ndarray] = None,
) -> dict[str, Any]:
    """Fit pooled + per-sleeve LGBM and regularized L2 Logistic models with sleeve-prior logit."""
    tr_mask = np.isfinite(X_raw)
    tr_cnt = tr_mask.sum(axis=0)
    means = np.where(
        tr_cnt > 0, np.where(tr_mask, X_raw, 0.0).sum(axis=0) / np.maximum(tr_cnt, 1), 0.0
    )
    X_clean = np.where(tr_mask, X_raw, means)
    pri_col = np.array(
        [_prob_to_logit(priors.get(s, p_global)) for s in sleeves], dtype=np.float64
    ).reshape(-1, 1)
    X_aug = np.hstack([X_clean, pri_col])

    sw_norm: Optional[np.ndarray] = None
    if sample_weight is not None and len(sample_weight) == len(y_arr):
        sw_raw = np.clip(np.asarray(sample_weight, dtype=np.float64), 0.01, 1.0)
        sw_mean = float(np.mean(sw_raw))
        if math.isfinite(sw_mean) and sw_mean > 0.0:
            sw_norm = sw_raw / sw_mean

    sw_kw = {"sample_weight": sw_norm} if sw_norm is not None else {}
    pool_lgbm = _build_meta_lgbm_classifier(len(y_arr), runtime_profile)
    pool_lgbm.fit(X_aug, y_arr, **sw_kw)

    aug_means = np.mean(X_aug, axis=0)
    aug_stds = np.std(X_aug, axis=0)
    aug_stds = np.where(aug_stds > 1e-6, aug_stds, 1.0)
    pool_log = _make_logistic_regression(0.10, max_iter=300, random_state=42)
    pool_log.fit((X_aug - aug_means) / aug_stds, y_arr, **sw_kw)

    sleeve_models: dict[str, tuple[Any, Any, np.ndarray, np.ndarray]] = {}
    for s in sorted(set(sleeves)):
        if s == "GLOBAL":
            continue
        ms = np.array([sv == s for sv in sleeves])
        if int(ms.sum()) >= 25 and int(y_arr[ms].sum()) >= 5 and int((1 - y_arr[ms]).sum()) >= 5:
            s_lgbm = _build_meta_lgbm_classifier(
                int(ms.sum()),
                runtime_profile,
                max_depth=1,
                num_leaves=2,
                min_split_gain=0.20,
                reg_lambda=4.0,
            )
            sw_s = sw_norm[ms] if sw_norm is not None else None
            if sw_s is not None and float(np.mean(sw_s)) > 0.0:
                sw_s = sw_s / float(np.mean(sw_s))
            sw_s_kw = {"sample_weight": sw_s} if sw_s is not None else {}
            s_lgbm.fit(X_clean[ms], y_arr[ms], **sw_s_kw)
            xs = X_clean[ms]
            s_mean = np.mean(xs, axis=0)
            s_std = np.where(np.std(xs, axis=0) > 1e-6, np.std(xs, axis=0), 1.0)
            s_log = _make_logistic_regression(0.08, max_iter=300, random_state=42)
            s_log.fit((xs - s_mean) / s_std, y_arr[ms], **sw_s_kw)
            sleeve_models[s] = (s_lgbm, s_log, s_mean, s_std)

    return {
        "means": means,
        "aug_means": aug_means,
        "aug_stds": aug_stds,
        "pool_lgbm": pool_lgbm,
        "pool_log": pool_log,
        "sleeve_models": sleeve_models,
        "priors": dict(priors),
        "p_global": float(p_global),
    }


def _predict_stratified_raw(
    X_q: np.ndarray,
    sleeves_q: Sequence[str],
    ensemble: Mapping[str, Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    means = ensemble["means"]
    aug_means = ensemble["aug_means"]
    aug_stds = ensemble["aug_stds"]
    pool_lgbm = ensemble["pool_lgbm"]
    pool_log = ensemble["pool_log"]
    sleeve_models = ensemble["sleeve_models"]
    priors = ensemble["priors"]
    p_glob = float(ensemble["p_global"])

    Xc = np.where(np.isfinite(X_q), X_q, means)
    pri_arr = np.array([priors.get(s, p_glob) for s in sleeves_q], dtype=np.float64)
    X_aug = np.hstack([Xc, _prob_to_logit(pri_arr).reshape(-1, 1)])

    pl_pool = pool_lgbm.predict_proba(X_aug)[:, 1]
    pg_pool = pool_log.predict_proba((X_aug - aug_means) / aug_stds)[:, 1]
    pl = np.copy(pl_pool)
    pg = np.copy(pg_pool)
    for i, s in enumerate(sleeves_q):
        if s in sleeve_models:
            s_lgbm, s_log, s_mean, s_std = sleeve_models[s]
            pl[i] = 0.65 * float(s_lgbm.predict_proba(Xc[i : i + 1])[0, 1]) + 0.35 * pl_pool[i]
            pg[i] = (
                0.65 * float(s_log.predict_proba((Xc[i : i + 1] - s_mean) / s_std)[0, 1])
                + 0.35 * pg_pool[i]
            )
    return _clip_prob(pl), _clip_prob(pg), _clip_prob(pri_arr)


def _compute_sleeve_priors(
    y_vec: np.ndarray,
    sleeves_vec: Sequence[str],
    p_glob: float,
    prior_strength: float,
    *,
    halflife_trades: float = 25.0,
    ewma_weight: float = 0.0,
) -> dict[str, float]:
    """Compute expanding Beta-Binomial sleeve priors (zero streak-chasing EWMA by default)."""
    priors: dict[str, float] = {}
    decay = 0.5 ** (1.0 / max(5.0, float(halflife_trades)))
    lam = min(1.0, max(0.0, float(ewma_weight)))
    for s in sorted(set(sleeves_vec)):
        ms = np.array([sv == s for sv in sleeves_vec])
        ys = y_vec[ms]
        n_s = len(ys)
        p_full = (float(ys.sum()) + prior_strength * p_glob) / (n_s + prior_strength)
        ws = np.array([decay ** (n_s - 1 - k) for k in range(n_s)], dtype=np.float64)
        p_ewma = ((ws * ys).sum() + prior_strength * p_glob) / (ws.sum() + prior_strength)
        priors[s] = float(_clip_prob((1.0 - lam) * p_full + lam * p_ewma))
    return priors


def _fit_fold_calibrated_bundle(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    sleeves_tr: Sequence[str],
    runtime_profile: RuntimeProfile,
    *,
    prior_strength: float = 45.0,
    sample_weight: Optional[np.ndarray] = None,
) -> dict[str, Any]:
    """Fit per-sleeve priors, stratified ensemble, and inner-OOF regularized logit-shrinkage weights."""
    p_glob = float(_clip_prob(np.mean(y_tr)))
    priors = _compute_sleeve_priors(y_tr, sleeves_tr, p_glob, prior_strength)

    n_tr = len(y_tr)
    min_cls = min(int(y_tr.sum()), int((1 - y_tr).sum()))
    oof_pl = np.full(n_tr, p_glob, dtype=np.float64)
    oof_pg = np.full(n_tr, p_glob, dtype=np.float64)
    oof_pp = np.array([priors.get(s, p_glob) for s in sleeves_tr], dtype=np.float64)
    oof_mask = np.zeros(n_tr, dtype=bool)

    inner_splits: Any = ()
    check_min = False
    if n_tr >= 120 and min_cls >= 4:
        inner_splits = purged_walk_forward_splits(
            n_tr, n_splits=min(4, max(2, n_tr // 35)), purge_gap=2, embargo=2
        )
        check_min = True
    elif min(5, min_cls) >= 2 and n_tr >= 20:
        inner_splits = StratifiedKFold(n_splits=min(5, min_cls), shuffle=False).split(X_tr, y_tr)
    for itr, ival in inner_splits:
        if check_min and (len(itr) < 15 or len(ival) < 3 or len(np.unique(y_tr[itr])) < 2):
            continue
        y_in = y_tr[itr]
        sv_in = [sleeves_tr[k] for k in itr]
        sv_val = [sleeves_tr[k] for k in ival]
        pg_in = float(_clip_prob(np.mean(y_in)))
        priors_in = _compute_sleeve_priors(y_in, sv_in, pg_in, prior_strength)
        m_in = _fit_stratified_ensemble(
            X_tr[itr],
            y_in,
            sv_in,
            priors_in,
            pg_in,
            runtime_profile,
            sample_weight=sample_weight[itr] if sample_weight is not None else None,
        )
        pl_i, pg_i, pp_i = _predict_stratified_raw(X_tr[ival], sv_val, m_in)
        oof_pl[ival], oof_pg[ival], oof_pp[ival] = pl_i, pg_i, pp_i
        oof_mask[ival] = True

    full_ensemble = _fit_stratified_ensemble(
        X_tr,
        y_tr,
        sleeves_tr,
        priors,
        p_glob,
        runtime_profile,
        sample_weight=sample_weight,
    )

    def _fit_shrinkage(
        zl: np.ndarray,
        zg: np.ndarray,
        zp: np.ndarray,
        yt: np.ndarray,
        *,
        min_gain: float = 6e-3,
        max_sum: float = 1.25,
    ) -> tuple[float, float]:
        best_w = (0.0, 0.0)
        best_b = float(np.mean((_clip_prob(_logit_to_prob(zp)) - yt) ** 2))
        base_b = best_b
        thirds = np.array_split(np.arange(len(yt)), 3) if len(yt) >= 30 else []
        for wl in (0.0, 0.20, 0.40, 0.65, 0.90, 1.15):
            for wg in (0.0, 0.20, 0.40, 0.65, 0.90):
                if (wl == 0.0 and wg == 0.0) or (wl + wg) > max_sum:
                    continue
                pt = _clip_prob(_logit_to_prob(zp + wl * (zl - zp) + wg * (zg - zp)))
                bt = float(np.mean((pt - yt) ** 2))
                if bt < min(best_b - 5e-4, base_b - min_gain):
                    if thirds:
                        p0 = _clip_prob(_logit_to_prob(zp))
                        wins_blk = sum(
                            1
                            for idx_blk in thirds
                            if len(idx_blk) >= 5
                            and float(np.mean((pt[idx_blk] - yt[idx_blk]) ** 2))
                            < float(np.mean((p0[idx_blk] - yt[idx_blk]) ** 2))
                        )
                        if wins_blk < 2:
                            continue
                    best_b, best_w = bt, (wl, wg)
        return best_w

    global_weights = (0.0, 0.0)
    global_platt: Optional[LogisticRegression] = None
    sleeve_weights: dict[str, tuple[float, float]] = {}
    n_oof = int(oof_mask.sum())
    if n_oof >= 20 and len(np.unique(y_tr[oof_mask])) >= 2:
        zl_oof = _prob_to_logit(oof_pl[oof_mask])
        zg_oof = _prob_to_logit(oof_pg[oof_mask])
        zp_oof = _prob_to_logit(oof_pp[oof_mask])
        y_oof = y_tr[oof_mask]
        sv_oof = [sleeves_tr[k] for k in np.flatnonzero(oof_mask)]
        global_weights = _fit_shrinkage(zl_oof, zg_oof, zp_oof, y_oof)
        if (global_weights[0] + global_weights[1]) > 0.0:
            z_ens_oof = (
                zp_oof
                + global_weights[0] * (zl_oof - zp_oof)
                + global_weights[1] * (zg_oof - zp_oof)
            )
            b_pre = float(np.mean((_clip_prob(_logit_to_prob(z_ens_oof)) - y_oof) ** 2))
            platt_try = _make_logistic_regression(1.0, max_iter=200, random_state=42)
            platt_try.fit(z_ens_oof.reshape(-1, 1), y_oof)
            if float(platt_try.coef_[0, 0]) > 0.0:
                p_platt_oof = _clip_prob(platt_try.predict_proba(z_ens_oof.reshape(-1, 1))[:, 1])
                b_post = float(np.mean((p_platt_oof - y_oof) ** 2))
                if b_post < b_pre - 1e-4:
                    global_platt = platt_try
        for s in sorted(set(sleeves_tr)):
            ms_oof = np.array([sv == s for sv in sv_oof])
            n_s_oof = int(ms_oof.sum())
            if s != "GLOBAL" and n_s_oof >= 75 and len(np.unique(y_oof[ms_oof])) >= 2:
                req_gain = 1.2e-2 if n_s_oof < 110 else 6e-3
                sleeve_weights[s] = _fit_shrinkage(
                    zl_oof[ms_oof],
                    zg_oof[ms_oof],
                    zp_oof[ms_oof],
                    y_oof[ms_oof],
                    min_gain=req_gain,
                    max_sum=0.80,
                )
            else:
                sleeve_weights[s] = global_weights if s == "GLOBAL" else (0.0, 0.0)

    return {
        "kind": "stratified_platt_shrinkage_v1",
        "ensemble": full_ensemble,
        "global_weights": global_weights,
        "global_platt": global_platt,
        "sleeve_weights": sleeve_weights,
    }


def _predict_bundle(
    X_q: np.ndarray,
    sleeves_q: Sequence[str],
    bundle: Mapping[str, Any],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return `(p_calibrated, p_lgbm_raw, p_logistic_base, p_sleeve_prior)` clipped to `[0.05, 0.95]`."""
    pl_te, pg_te, pp_te = _predict_stratified_raw(X_q, sleeves_q, bundle["ensemble"])
    g_wl, g_wg = bundle["global_weights"]
    g_platt = bundle.get("global_platt")
    s_ws = bundle["sleeve_weights"]
    p_cal = np.copy(pp_te)
    for i, s in enumerate(sleeves_q):
        wl, wg = s_ws.get(s, (g_wl, g_wg) if s == "GLOBAL" else (0.0, 0.0))
        if (wl + wg) <= 0.0:
            p_cal[i] = float(_clip_prob(pp_te[i]))
            continue
        zp = float(_prob_to_logit(pp_te[i]))
        z = (
            zp
            + wl * (float(_prob_to_logit(pl_te[i])) - zp)
            + wg * (float(_prob_to_logit(pg_te[i])) - zp)
        )
        if g_platt is not None and s == "GLOBAL":
            p_pl = float(g_platt.predict_proba(np.array([[z]], dtype=np.float64))[0, 1])
            p_cal[i] = float(_clip_prob(0.75 * p_pl + 0.25 * float(_logit_to_prob(z))))
        else:
            p_cal[i] = float(_clip_prob(_logit_to_prob(z)))
    return p_cal, pl_te, pg_te, pp_te


def train_lgbm_purged_meta_model(
    records: Sequence[dict[str, Any]],
    *,
    n_splits: int = 4,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    min_samples: int = MIN_META_CALIBRATION_TRADES,
    now_dt: Optional[datetime] = None,
    provenance: str = "RESEARCH_ONLY_LGBM_PURGED_WF",
    runtime_mode: Literal["LIVE", "RESEARCH"] = "RESEARCH",
    outcomes_already_net_of_cost: bool = False,
    initial_capital_inr: float = 500_000.0,
) -> LGBMPurgedMetaArtifact:
    """Train purged walk-forward stratified LightGBM meta-labeler with regularized Platt calibration."""
    ref_now = (now_dt or datetime.now(IST)).isoformat()
    runtime_profile = RuntimeProfile.detect(mode=runtime_mode)

    valid: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict) or rec.get("censored"):
            continue
        if str(rec.get("status") or "").upper() in ("OPEN", "PENDING", "CENSORED"):
            continue
        raw_nr = rec.get("net_r")
        if raw_nr is None or isinstance(raw_nr, bool):
            continue
        try:
            nr_val = float(raw_nr)
        except (TypeError, ValueError):
            continue
        if math.isfinite(nr_val):
            valid.append(rec)

    ordered = sorted(valid, key=lambda r: str(r.get("trigger_time") or r.get("timestamp") or ""))
    n = len(ordered)
    if n < min_samples:
        return _uncalibrated_artifact(n, ref_now, provenance)

    X = np.zeros((n, len(META_FEATURE_NAMES)), dtype=np.float64)
    y = np.zeros(n, dtype=np.int32)
    net_rs = np.zeros(n, dtype=np.float64)
    sample_weights = np.ones(n, dtype=np.float64)
    sleeves: list[str] = []
    for i, rec in enumerate(ordered):
        fd = rec.get("features") if isinstance(rec.get("features"), dict) else rec
        vec, _ = extract_meta_feature_vector(fd)
        X[i] = vec
        nr = float(rec["net_r"])
        net_rs[i] = nr
        y[i] = 1 if nr > 0.0 else 0
        raw_uw = rec.get("uniqueness_weight")
        if raw_uw is not None and not isinstance(raw_uw, bool):
            try:
                uw = float(raw_uw)
                if math.isfinite(uw) and uw > 0.0:
                    sample_weights[i] = max(0.01, min(1.0, uw))
            except (TypeError, ValueError):
                sample_weights[i] = 1.0
        sleeves.append(_extract_sleeve_name(rec, fd))
    has_nonunit_weights = bool(np.any(np.abs(sample_weights - 1.0) > 1e-6))
    sw_all: Optional[np.ndarray] = sample_weights if has_nonunit_weights else None

    wins = int(np.sum(y == 1))
    losses = int(n - wins)
    avg_win = float(np.mean(net_rs[y == 1])) if wins > 0 else 0.0
    avg_loss = float(np.mean(net_rs[y == 0])) if losses > 0 else 0.0

    if wins < MIN_SIDE_COUNT or losses < MIN_SIDE_COUNT:
        return _uncalibrated_artifact(n, ref_now, provenance, wins, losses, avg_win, avg_loss)

    splits = purged_walk_forward_splits(
        n,
        n_splits=max(2, min(n_splits, max(2, n // 15))),
        purge_gap=purge_bars,
        embargo=embargo_bars,
    )
    oos_cal: list[float] = []
    oos_raw: list[float] = []
    oos_base: list[float] = []
    oos_fold_const: list[float] = []
    oos_y: list[int] = []
    oos_sleeves: list[str] = []
    folds_eval = 0

    for train_idx, test_idx in splits:
        if len(train_idx) < 15 or len(test_idx) < 3:
            continue
        y_tr = y[train_idx]
        if len(np.unique(y_tr)) < 2:
            continue
        sv_tr = [sleeves[k] for k in train_idx]
        sv_te = [sleeves[k] for k in test_idx]
        sw_tr = sw_all[train_idx] if sw_all is not None else None
        fold_bundle = _fit_fold_calibrated_bundle(
            X[train_idx], y_tr, sv_tr, runtime_profile, sample_weight=sw_tr
        )
        p_cal, p_raw, _, _ = _predict_bundle(X[test_idx], sv_te, fold_bundle)
        tr_mask_n = np.isfinite(X[train_idx])
        tr_means_n = fold_bundle["ensemble"]["means"]
        X_tr_n = np.where(tr_mask_n, X[train_idx], tr_means_n)
        X_te_n = np.where(np.isfinite(X[test_idx]), X[test_idx], tr_means_n)
        tr_stds_n = np.std(X_tr_n, axis=0)
        tr_stds_n = np.where(tr_stds_n > 1e-6, tr_stds_n, 1.0)
        naive_clf = _make_logistic_regression(0.5, max_iter=300, random_state=42)
        sw_tr_norm = (
            (sw_tr / float(np.mean(sw_tr)))
            if (sw_tr is not None and float(np.mean(sw_tr)) > 0.0)
            else None
        )
        naive_kw = {"sample_weight": sw_tr_norm} if sw_tr_norm is not None else {}
        naive_clf.fit((X_tr_n - tr_means_n) / tr_stds_n, y_tr, **naive_kw)
        p_base = naive_clf.predict_proba((X_te_n - tr_means_n) / tr_stds_n)[:, 1]
        p_const_tr = float(np.mean(y_tr))

        oos_cal.extend([float(v) for v in p_cal])
        oos_raw.extend([float(v) for v in p_raw])
        oos_base.extend([float(v) for v in p_base])
        oos_fold_const.extend([p_const_tr] * len(test_idx))
        oos_y.extend([int(v) for v in y[test_idx]])
        oos_sleeves.extend(sv_te)
        folds_eval += 1

    if folds_eval < 1 or len(oos_y) < 5:
        return _uncalibrated_artifact(n, ref_now, provenance, wins, losses, avg_win, avg_loss)

    y_arr = np.array(oos_y, dtype=np.float64)
    p_cal_arr = np.array(oos_cal, dtype=np.float64)
    p_raw_arr = np.array(oos_raw, dtype=np.float64)
    p_base_arr = np.array(oos_base, dtype=np.float64)
    p_fold_const_arr = np.array(oos_fold_const, dtype=np.float64)

    brier_lgbm = float(np.mean((p_cal_arr - y_arr) ** 2))
    brier_log = float(np.mean((p_base_arr - y_arr) ** 2))
    brier_const_causal = float(np.mean((p_fold_const_arr - y_arr) ** 2))
    p_oos_mean = float(np.mean(y_arr))
    brier_const_oos = float(p_oos_mean * (1.0 - p_oos_mean))
    brier_baseline = min(brier_log, brier_const_causal)
    bss_causal = (1.0 - brier_lgbm / brier_const_causal) if brier_const_causal > 1e-9 else 0.0
    bss_oos = (1.0 - brier_lgbm / brier_const_oos) if brier_const_oos > 1e-9 else 0.0
    ece_bins = max(3, min(10, len(y_arr) // 35))
    ece_oos = _compute_ece(p_cal_arr, y_arr, n_bins=ece_bins)

    sleeve_calibration: dict[str, dict[str, Any]] = {}
    for sv in sorted(set(oos_sleeves)):
        ms = np.array([s == sv for s in oos_sleeves])
        ys = y_arr[ms]
        if len(ys) == 0:
            continue
        p_sv_mean = float(np.mean(ys))
        b_sv_model = float(np.mean((p_cal_arr[ms] - ys) ** 2))
        b_sv_const = float(p_sv_mean * (1.0 - p_sv_mean))
        b_sv_causal = float(np.mean((p_fold_const_arr[ms] - ys) ** 2))
        bss_sv = (1.0 - b_sv_model / b_sv_const) if b_sv_const > 1e-9 else 0.0
        bss_sv_causal = (1.0 - b_sv_model / b_sv_causal) if b_sv_causal > 1e-9 else 0.0
        va_width: Optional[float] = None
        if len(ys) >= 10:
            try:
                from engine.statistical_governance import compute_venn_abers_bounds

                va_b = compute_venn_abers_bounds(p_cal_arr[ms], ys, p_cal_arr[ms])
                if va_b:
                    va_width = round(float(np.mean([hi - lo for lo, hi in va_b])), 4)
            except Exception as exc_va:
                logger.debug(
                    "[alpha.meta_model] Venn-Abers diagnostic skipped for %s: %s", sv, exc_va
                )
        sleeve_calibration[sv] = {
            "n_oos": int(len(ys)),
            "win_rate": round(p_sv_mean, 4),
            "brier_model": round(b_sv_model, 4),
            "brier_constant_base_rate": round(b_sv_const, 4),
            "brier_constant_causal": round(b_sv_causal, 4),
            "brier_skill_score": round(bss_sv, 4),
            "brier_skill_score_causal": round(bss_sv_causal, 4),
            "venn_abers_avg_width": va_width,
        }

    logger.info(
        "[alpha.meta_model] OOS Calibration (%s, n_oos=%d): brier=%.4f, log=%.4f, const_causal=%.4f, "
        "const_oos=%.4f, BSS_causal=%+.4f, BSS_oos=%+.4f, ECE=%.4f",
        provenance,
        len(y_arr),
        brier_lgbm,
        brier_log,
        brier_const_causal,
        brier_const_oos,
        bss_causal,
        bss_oos,
        ece_oos,
    )

    conformal_q = 0.14
    if len(y_arr) >= 10:
        n_oos = len(y_arr)
        n_bins = max(3, min(6, n_oos // 15))
        order = np.argsort(p_cal_arr)
        bin_errs = np.zeros(n_oos, dtype=np.float64)
        for chunk in np.array_split(order, n_bins):
            if len(chunk) == 0:
                continue
            p_m = float(np.mean(p_cal_arr[chunk]))
            y_m = float(np.mean(y_arr[chunk]))
            se = float(np.sqrt(max(0.01, p_m * (1.0 - p_m)) / max(1, len(chunk))))
            ep = np.abs(p_raw_arr[chunk] - p_base_arr[chunk])
            bin_errs[chunk] = np.sqrt(0.5 * ((y_m - p_m) ** 2 + se**2) + (0.35 * ep) ** 2)
        conformal_q = round(float(np.clip(np.quantile(bin_errs, 0.80), 0.06, 0.28)), 4)

    pf_after_tco: Optional[float] = None
    mdd_pct_val: Optional[float] = None
    sharpe_val: Optional[float] = None
    if outcomes_already_net_of_cost and all(
        r.get("net_pnl_inr") is not None and not isinstance(r.get("net_pnl_inr"), bool)
        for r in ordered
    ):
        try:
            pnl_arr = np.array([float(r["net_pnl_inr"]) for r in ordered], dtype=np.float64)
            if len(pnl_arr) > 0 and np.all(np.isfinite(pnl_arr)):
                w_sum = float(np.sum(pnl_arr[pnl_arr > 0]))
                l_abs = float(abs(np.sum(pnl_arr[pnl_arr <= 0])))
                pf_after_tco = round(
                    w_sum / l_abs if l_abs > 1e-6 else (99.0 if w_sum > 0 else 0.0), 3
                )
                cap = max(1.0, float(initial_capital_inr))
                eq = cap + np.cumsum(pnl_arr)
                pks = np.maximum.accumulate(np.insert(eq, 0, cap))[1:]
                dds = np.where(pks > 0, ((pks - eq) / pks) * 100.0, 0.0)
                mdd_pct_val = round(float(np.max(dds)) if len(dds) else 0.0, 2)
                rets = pnl_arr / cap
                sd = float(np.std(rets, ddof=1)) if len(rets) > 1 else 0.0
                # Derive actual trades/year from trade timestamps when spanned >= 7 days
                # instead of hardcoding sqrt(52) regardless of trading frequency.
                ann_factor = 0.0
                ts_vals: list[datetime] = []
                for _rec_ts in ordered:
                    _raw_ts = (
                        str(_rec_ts.get("trigger_time") or _rec_ts.get("timestamp") or "")
                        .replace(" IST", "")
                        .strip()
                    )
                    if _raw_ts:
                        try:
                            ts_vals.append(datetime.fromisoformat(_raw_ts))
                        except ValueError:
                            logger.debug(
                                "[alpha.meta_model] Skipping malformed timestamp %r", _raw_ts
                            )
                if len(ts_vals) >= 2:
                    span_days = max(0.0, (max(ts_vals) - min(ts_vals)).total_seconds() / 86400.0)
                    if span_days >= 7.0:
                        tpy = max(1.0, min(252.0 * 4.0, len(rets) * (365.25 / span_days)))
                        ann_factor = math.sqrt(tpy)
                sharpe_val = (
                    round(float((np.mean(rets) / sd) * ann_factor), 3)
                    if (sd > 1e-9 and ann_factor > 0.0)
                    else None
                )
        except (TypeError, ValueError) as exc_pnl:
            logger.debug("[alpha.meta_model] Optional OOS PnL summary skipped: %s", exc_pnl)

    from alpha.meta_model import compute_allowed_ece_ceiling

    ece_ceiling = compute_allowed_ece_ceiling(n)
    beats_all = bool(
        brier_lgbm < 0.25
        and brier_lgbm < brier_const_oos
        and brier_lgbm < brier_const_causal
        and brier_lgbm <= brier_log
        and ece_oos <= ece_ceiling
    )
    model_status = "CALIBRATED" if beats_all else "UNQUALIFIED_NO_EDGE"
    final_bundle = _fit_fold_calibrated_bundle(X, y, sleeves, runtime_profile, sample_weight=sw_all)
    return LGBMPurgedMetaArtifact(
        status=model_status,
        sample_count=n,
        win_count=wins,
        loss_count=losses,
        avg_win_r=round(avg_win, 4),
        avg_loss_r=round(avg_loss, 4),
        oos_folds_evaluated=folds_eval,
        oos_brier_lgbm=round(brier_lgbm, 4),
        oos_brier_baseline=round(brier_baseline, 4),
        beats_baseline=beats_all,
        profit_factor_after_tco=pf_after_tco,
        max_drawdown_pct=mdd_pct_val,
        sharpe=sharpe_val,
        oos_brier_constant=round(brier_const_oos, 4),
        brier_skill_score=round(bss_oos, 4),
        brier_skill_score_causal=round(bss_causal, 4),
        expected_calibration_error=round(ece_oos, 4),
        sleeve_calibration=sleeve_calibration,
        conformal_q=conformal_q,
        outcomes_already_net_of_cost=bool(outcomes_already_net_of_cost),
        trained_at=ref_now,
        provenance=provenance,
        _model=final_bundle["ensemble"]["pool_lgbm"],
        _calibrator=final_bundle,
        _means=final_bundle["ensemble"]["means"],
    )
