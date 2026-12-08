"""
alpha/meta_model.py
───────────────────
Phase 3 Purged Walk-Forward LightGBM Meta-Labeling & Sleeve Coordinator.

Enforces institutional invariants:
  - Uses strictly causal pre-trigger features (`META_FEATURE_NAMES`).
  - Evaluates chronological `purged_walk_forward_splits` with explicit purge & embargo
    gaps comparing `LGBMClassifier` OOS Brier score against an L2 logistic baseline.
  - Enforces UNCALIBRATED safety (`< 30` closed OOS samples or `< 5` wins/losses -> 0 lots).
  - Enforces Cost-Gated Zero-Lot Floor using `Fyers Prime` statutory charges + slippage.
  - Never executes orders directly; coordinates deterministic sleeve signals cleanly
    under `ZERO_FUTURES_POLICY` (`market/deployment_qualification.py`).
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Mapping, Optional, Sequence

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold

from analysis.ml_analyst import purged_walk_forward_splits
from config.constants import IST
from config.paths import app_data_path
from config.runtime_profile import RuntimeProfile
from engine.charges import calculate_transaction_charges
from engine.meta_labeler import (
    META_FEATURE_NAMES,
    MIN_META_CALIBRATION_TRADES,
    MIN_SIDE_COUNT,
    compute_conformal_prediction_band,
    extract_meta_feature_vector,
)

logger = logging.getLogger("alpha.meta_model")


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


def default_calibration_artifact_path() -> Path:
    return app_data_path("calibration", "alpha_oos_calibration.json")


def save_calibration_artifact(
    artifact: LGBMPurgedMetaArtifact,
    *,
    path: Optional[Path] = None,
) -> Path:
    """Persist quantitative OOS evaluation metrics atomically under DATA_ROOT/calibration/."""
    target = Path(path) if path else default_calibration_artifact_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": artifact.status,
        "sample_count": int(artifact.sample_count),
        "win_count": int(artifact.win_count),
        "loss_count": int(artifact.loss_count),
        "avg_win_r": float(artifact.avg_win_r),
        "avg_loss_r": float(artifact.avg_loss_r),
        "oos_folds_evaluated": int(artifact.oos_folds_evaluated),
        "fold_count": int(artifact.oos_folds_evaluated),
        "brier_score": float(artifact.oos_brier_lgbm),
        "baseline_brier": float(artifact.oos_brier_baseline),
        "oos_brier_lgbm": float(artifact.oos_brier_lgbm),
        "oos_brier_baseline": float(artifact.oos_brier_baseline),
        "beats_baseline": bool(artifact.beats_baseline),
        "profit_factor_after_tco": artifact.profit_factor_after_tco,
        "max_drawdown_pct": artifact.max_drawdown_pct,
        "sharpe": artifact.sharpe,
        "promoted_sleeves": list(artifact.promoted_sleeves),
        "parked_sleeves": list(artifact.parked_sleeves),
        "sleeve_summary": dict(artifact.sleeve_summary or {}),
        "oos_brier_constant": artifact.oos_brier_constant,
        "brier_skill_score": artifact.brier_skill_score,
        "brier_skill_score_causal": artifact.brier_skill_score_causal,
        "expected_calibration_error": artifact.expected_calibration_error,
        "sleeve_calibration": dict(artifact.sleeve_calibration or {}),
        "conformal_q": float(getattr(artifact, "conformal_q", 0.14) or 0.14),
        "outcomes_already_net_of_cost": bool(
            getattr(artifact, "outcomes_already_net_of_cost", False)
        ),
        "feature_names": list(artifact.feature_names),
        "trained_at": artifact.trained_at,
        "provenance": artifact.provenance,
    }
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, target)
    return target


def load_persisted_meta_artifact(
    *,
    path: Optional[Path] = None,
) -> Optional[LGBMPurgedMetaArtifact]:
    """Load persisted OOS evaluation metrics artifact cleanly (returns None if absent)."""
    target = Path(path) if path else default_calibration_artifact_path()
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        return LGBMPurgedMetaArtifact(
            status=str(raw.get("status", "UNCALIBRATED")).upper(),
            sample_count=int(raw.get("sample_count", 0)),
            win_count=int(raw.get("win_count", 0)),
            loss_count=int(raw.get("loss_count", 0)),
            avg_win_r=float(raw.get("avg_win_r", 0.0)),
            avg_loss_r=float(raw.get("avg_loss_r", 0.0)),
            oos_folds_evaluated=int(raw.get("oos_folds_evaluated", raw.get("fold_count", 0))),
            oos_brier_lgbm=float(raw.get("oos_brier_lgbm", raw.get("brier_score", 1.0))),
            oos_brier_baseline=float(raw.get("oos_brier_baseline", raw.get("baseline_brier", 1.0))),
            beats_baseline=bool(raw.get("beats_baseline", False)),
            profit_factor_after_tco=raw.get("profit_factor_after_tco"),
            max_drawdown_pct=raw.get("max_drawdown_pct"),
            sharpe=raw.get("sharpe"),
            promoted_sleeves=tuple(str(s).upper() for s in (raw.get("promoted_sleeves") or [])),
            parked_sleeves=tuple(str(s).upper() for s in (raw.get("parked_sleeves") or [])),
            sleeve_summary=dict(raw.get("sleeve_summary") or {}),
            oos_brier_constant=raw.get("oos_brier_constant"),
            brier_skill_score=raw.get("brier_skill_score"),
            brier_skill_score_causal=raw.get("brier_skill_score_causal"),
            expected_calibration_error=raw.get("expected_calibration_error"),
            sleeve_calibration=dict(raw.get("sleeve_calibration") or {}),
            conformal_q=float(raw.get("conformal_q", 0.14) or 0.14),
            outcomes_already_net_of_cost=bool(raw.get("outcomes_already_net_of_cost", False)),
            trained_at=str(raw.get("trained_at", "")),
            provenance=str(raw.get("provenance", "PERSISTED_OOS_CALIBRATION")),
        )
    except Exception as exc:
        logger.warning("[alpha.meta_model] Failed loading calibration artifact %s: %s", target, exc)
        return None


@dataclass(frozen=True)
class LGBMScoreResult:
    status: str  # "CALIBRATED" | "UNCALIBRATED"
    calibrated_win_probability: Optional[float]
    expected_net_r: Optional[float]
    cost_r: float
    half_kelly_fraction: float
    recommended_lots: int
    cost_gate_passed: bool
    oos_brier_lgbm: Optional[float]
    beats_baseline: bool
    reason: str
    conformal_p_lower: Optional[float] = None
    conformal_p_upper: Optional[float] = None
    conformal_uncertainty: Optional[float] = None
    abstain_recommended: bool = False


_PROB_CLIP_LO = 0.05
_PROB_CLIP_HI = 0.95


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
) -> lgb.LGBMClassifier:
    """Build regularized monotone-friendly GBDT meta-classifier sized cleanly for F&O cohorts."""
    return lgb.LGBMClassifier(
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

    pool_lgbm = _build_meta_lgbm_classifier(len(y_arr), runtime_profile)
    pool_lgbm.fit(X_aug, y_arr)

    aug_means = np.mean(X_aug, axis=0)
    aug_stds = np.std(X_aug, axis=0)
    aug_stds = np.where(aug_stds > 1e-6, aug_stds, 1.0)
    pool_log = LogisticRegression(C=0.10, max_iter=300, random_state=42)
    pool_log.fit((X_aug - aug_means) / aug_stds, y_arr)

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
            s_lgbm.fit(X_clean[ms], y_arr[ms])
            xs = X_clean[ms]
            s_mean = np.mean(xs, axis=0)
            s_std = np.where(np.std(xs, axis=0) > 1e-6, np.std(xs, axis=0), 1.0)
            s_log = LogisticRegression(C=0.08, max_iter=300, random_state=42)
            s_log.fit((xs - s_mean) / s_std, y_arr[ms])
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
    ewma_weight: float = 0.50,
) -> dict[str, float]:
    """Compute Beta-Binomial sleeve priors blending expanding mean and EWMA recency."""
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
    prior_strength: float = 30.0,
) -> dict[str, Any]:
    """Fit per-sleeve priors, stratified ensemble, and inner-OOF regularized logit-shrinkage weights."""
    p_glob = float(_clip_prob(np.mean(y_tr)))
    priors = _compute_sleeve_priors(y_tr, sleeves_tr, p_glob, prior_strength)

    n_tr = len(y_tr)
    min_cls = min(int(y_tr.sum()), int((1 - y_tr).sum()))
    k_skf = min(5, min_cls)
    oof_pl = np.full(n_tr, p_glob, dtype=np.float64)
    oof_pg = np.full(n_tr, p_glob, dtype=np.float64)
    oof_pp = np.array([priors.get(s, p_glob) for s in sleeves_tr], dtype=np.float64)

    if k_skf >= 2 and n_tr >= 20:
        skf = StratifiedKFold(n_splits=k_skf, shuffle=False)
        for itr, ival in skf.split(X_tr, y_tr):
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
            )
            pl_i, pg_i, pp_i = _predict_stratified_raw(X_tr[ival], sv_val, m_in)
            oof_pl[ival] = pl_i
            oof_pg[ival] = pg_i
            oof_pp[ival] = pp_i

    full_ensemble = _fit_stratified_ensemble(
        X_tr, y_tr, sleeves_tr, priors, p_glob, runtime_profile
    )

    def _fit_shrinkage(
        zl: np.ndarray,
        zg: np.ndarray,
        zp: np.ndarray,
        yt: np.ndarray,
        *,
        min_gain: float = 6e-3,
    ) -> tuple[float, float]:
        best_w = (0.0, 0.0)
        best_b = float(np.mean((_clip_prob(_logit_to_prob(zp)) - yt) ** 2))
        base_b = best_b
        thirds = np.array_split(np.arange(len(yt)), 3) if len(yt) >= 30 else []
        for wl in (0.0, 0.20, 0.40, 0.65, 0.90, 1.15):
            for wg in (0.0, 0.20, 0.40, 0.65, 0.90):
                if wl == 0.0 and wg == 0.0:
                    continue
                if (wl + wg) > 1.25:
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
    if n_tr >= 20 and len(np.unique(y_tr)) >= 2 and k_skf >= 2:
        zl_oof = _prob_to_logit(oof_pl)
        zg_oof = _prob_to_logit(oof_pg)
        zp_oof = _prob_to_logit(oof_pp)
        global_weights = _fit_shrinkage(zl_oof, zg_oof, zp_oof, y_tr)
        if (global_weights[0] + global_weights[1]) > 0.0:
            z_ens_oof = (
                zp_oof
                + global_weights[0] * (zl_oof - zp_oof)
                + global_weights[1] * (zg_oof - zp_oof)
            )
            b_pre = float(np.mean((_clip_prob(_logit_to_prob(z_ens_oof)) - y_tr) ** 2))
            platt_try = LogisticRegression(C=1.0, max_iter=200, random_state=42)
            platt_try.fit(z_ens_oof.reshape(-1, 1), y_tr)
            if float(platt_try.coef_[0, 0]) > 0.0:
                p_platt_oof = _clip_prob(platt_try.predict_proba(z_ens_oof.reshape(-1, 1))[:, 1])
                b_post = float(np.mean((p_platt_oof - y_tr) ** 2))
                if b_post < b_pre - 1e-4:
                    global_platt = platt_try
        for s in sorted(set(sleeves_tr)):
            ms = np.array([sv == s for sv in sleeves_tr])
            n_s = int(ms.sum())
            if s != "GLOBAL" and n_s >= 65 and len(np.unique(y_tr[ms])) >= 2:
                # Require stricter inner-CV margin on modest sleeve sample sizes to prevent negative-BSS drag
                req_gain = 1.2e-2 if n_s < 100 else 6e-3
                swl, swg = _fit_shrinkage(
                    zl_oof[ms],
                    zg_oof[ms],
                    zp_oof[ms],
                    y_tr[ms],
                    min_gain=req_gain,
                )
                sleeve_weights[s] = (swl, swg)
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
        return LGBMPurgedMetaArtifact(
            status="UNCALIBRATED",
            sample_count=n,
            win_count=0,
            loss_count=0,
            avg_win_r=0.0,
            avg_loss_r=0.0,
            oos_folds_evaluated=0,
            oos_brier_lgbm=1.0,
            oos_brier_baseline=1.0,
            beats_baseline=False,
            trained_at=ref_now,
            provenance=provenance,
        )

    X = np.zeros((n, len(META_FEATURE_NAMES)), dtype=np.float64)
    y = np.zeros(n, dtype=np.int32)
    net_rs = np.zeros(n, dtype=np.float64)
    sleeves: list[str] = []
    for i, rec in enumerate(ordered):
        fd = rec.get("features") if isinstance(rec.get("features"), dict) else rec
        vec, _ = extract_meta_feature_vector(fd)
        X[i] = vec
        nr = float(rec["net_r"])
        net_rs[i] = nr
        y[i] = 1 if nr > 0.0 else 0
        sleeves.append(_extract_sleeve_name(rec, fd))

    wins = int(np.sum(y == 1))
    losses = int(n - wins)
    avg_win = float(np.mean(net_rs[y == 1])) if wins > 0 else 0.0
    avg_loss = float(np.mean(net_rs[y == 0])) if losses > 0 else 0.0

    if wins < MIN_SIDE_COUNT or losses < MIN_SIDE_COUNT:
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
        fold_bundle = _fit_fold_calibrated_bundle(X[train_idx], y_tr, sv_tr, runtime_profile)
        p_cal, p_raw, _, _ = _predict_bundle(X[test_idx], sv_te, fold_bundle)
        tr_mask_n = np.isfinite(X[train_idx])
        tr_means_n = fold_bundle["ensemble"]["means"]
        X_tr_n = np.where(tr_mask_n, X[train_idx], tr_means_n)
        X_te_n = np.where(np.isfinite(X[test_idx]), X[test_idx], tr_means_n)
        tr_stds_n = np.std(X_tr_n, axis=0)
        tr_stds_n = np.where(tr_stds_n > 1e-6, tr_stds_n, 1.0)
        naive_clf = LogisticRegression(C=0.5, max_iter=300, random_state=42)
        naive_clf.fit((X_tr_n - tr_means_n) / tr_stds_n, y_tr)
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
    # True baseline floor is the stronger of the causal constant mean predictor and logistic baseline
    brier_baseline = min(brier_log, brier_const_causal)
    bss_causal = (1.0 - brier_lgbm / brier_const_causal) if brier_const_causal > 1e-9 else 0.0
    bss_oos = (1.0 - brier_lgbm / brier_const_oos) if brier_const_oos > 1e-9 else 0.0
    ece_oos = _compute_ece(p_cal_arr, y_arr, n_bins=10)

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
        sleeve_calibration[sv] = {
            "n_oos": int(len(ys)),
            "win_rate": round(p_sv_mean, 4),
            "brier_model": round(b_sv_model, 4),
            "brier_constant_base_rate": round(b_sv_const, 4),
            "brier_constant_causal": round(b_sv_causal, 4),
            "brier_skill_score": round(bss_sv, 4),
            "brier_skill_score_causal": round(bss_sv_causal, 4),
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

    final_bundle = _fit_fold_calibrated_bundle(X, y, sleeves, runtime_profile)
    full_means = final_bundle["ensemble"]["means"]
    final_clf = final_bundle["ensemble"]["pool_lgbm"]

    return LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=n,
        win_count=wins,
        loss_count=losses,
        avg_win_r=round(avg_win, 4),
        avg_loss_r=round(avg_loss, 4),
        oos_folds_evaluated=folds_eval,
        oos_brier_lgbm=round(brier_lgbm, 4),
        oos_brier_baseline=round(brier_baseline, 4),
        beats_baseline=(brier_lgbm <= brier_log and brier_lgbm <= brier_const_causal),
        oos_brier_constant=round(brier_const_oos, 4),
        brier_skill_score=round(bss_oos, 4),
        brier_skill_score_causal=round(bss_causal, 4),
        expected_calibration_error=round(ece_oos, 4),
        sleeve_calibration=sleeve_calibration,
        conformal_q=conformal_q,
        outcomes_already_net_of_cost=bool(outcomes_already_net_of_cost),
        trained_at=ref_now,
        provenance=provenance,
        _model=final_clf,
        _calibrator=final_bundle,
        _means=full_means,
    )


def score_sleeve_with_lgbm(
    features: Mapping[str, Any],
    *,
    artifact: Optional[LGBMPurgedMetaArtifact],
    entry_price: float = 150.0,
    lot_size: int = 65,
    risk_inr_per_lot: float = 2500.0,
    budget_lots: int = 2,
    segment: str = "FNO_OPTIONS",
    slippage_bps: float = 8.0,
    min_calibrated_prob: float = 0.48,
    outcomes_already_net_of_cost: Optional[bool] = None,
    sleeve: Optional[str] = None,
) -> LGBMScoreResult:
    """Score candidate with calibrated LightGBM probability and strict 0-lot Fyers Prime cost gate."""
    if (
        artifact is None
        or artifact.status != "CALIBRATED"
        or artifact._model is None
        or artifact.sample_count < MIN_META_CALIBRATION_TRADES
        or artifact.win_count < MIN_SIDE_COUNT
        or artifact.loss_count < MIN_SIDE_COUNT
        or artifact.oos_folds_evaluated < 1
    ):
        return LGBMScoreResult(
            status="UNCALIBRATED",
            calibrated_win_probability=None,
            expected_net_r=None,
            cost_r=0.0,
            half_kelly_fraction=0.0,
            recommended_lots=0,
            cost_gate_passed=False,
            oos_brier_lgbm=None,
            beats_baseline=False,
            reason="Meta-model UNCALIBRATED (< 30 OOS samples or < 5 wins/losses) -> 0 lots.",
        )

    vec, _ = extract_meta_feature_vector(dict(features))
    if artifact._means is not None:
        vec = np.where(np.isfinite(vec), vec, artifact._means)
    sv_name = str(sleeve or _extract_sleeve_name(features)).upper().strip() or "GLOBAL"
    ep_spread = 0.0
    if isinstance(artifact._calibrator, dict) and (
        artifact._calibrator.get("kind") == "stratified_platt_shrinkage_v1"
    ):
        p_cal_arr, p_raw_arr, p_base_arr, _ = _predict_bundle(
            vec.reshape(1, -1), [sv_name], artifact._calibrator
        )
        cal_p = float(p_cal_arr[0])
        raw_p = float(p_raw_arr[0])
        ep_spread = abs(float(p_raw_arr[0]) - float(p_base_arr[0]))
    else:
        raw_p = float(artifact._model.predict_proba(vec.reshape(1, -1))[0, 1])
        if artifact._calibrator is not None and hasattr(artifact._calibrator, "predict"):
            iso_p = float(artifact._calibrator.predict([raw_p])[0])
            cal_p = float(0.60 * iso_p + 0.40 * raw_p)
        else:
            cal_p = raw_p
        ep_spread = abs(raw_p - cal_p)
    cal_p = float(_clip_prob(cal_p))

    # Full Fyers Prime round-trip transaction cost + slippage translated to R-drag
    qty = max(1, int(lot_size))
    px = max(1.0, float(entry_price))
    buy_fee = float(
        calculate_transaction_charges(
            price=px, quantity=qty, segment=segment, side="BUY", broker="fyers", broker_plan="PRIME"
        ).total_charges
    )
    sell_fee = float(
        calculate_transaction_charges(
            price=px,
            quantity=qty,
            segment=segment,
            side="SELL",
            broker="fyers",
            broker_plan="PRIME",
        ).total_charges
    )
    slip_inr = px * qty * (max(0.0, float(slippage_bps)) / 10_000.0) * 2.0
    total_cost_inr = buy_fee + sell_fee + slip_inr
    cost_r = total_cost_inr / max(float(risk_inr_per_lot), 1.0)

    win_r = max(0.01, float(artifact.avg_win_r))
    loss_r = max(0.05, abs(float(artifact.avg_loss_r)))
    already_net = (
        bool(getattr(artifact, "outcomes_already_net_of_cost", False))
        if outcomes_already_net_of_cost is None
        else bool(outcomes_already_net_of_cost)
    )
    eff_cost_drag = 0.0 if already_net else cost_r
    expected_net_r = (cal_p * win_r) - ((1.0 - cal_p) * loss_r) - eff_cost_drag
    # Fail closed even on net-trained artifacts if live execution friction dwarfs risk budget
    if already_net and cost_r >= 0.35:
        expected_net_r = min(expected_net_r, -0.01)

    band = compute_conformal_prediction_band(
        cal_p,
        float(getattr(artifact, "conformal_q", 0.14) or 0.14),
        features=features,
        regime=str(features.get("regime") or "GLOBAL"),
        avg_win_r=win_r,
        avg_loss_r=loss_r + eff_cost_drag,
        epistemic_spread=ep_spread,
        enable_abstain=True,
    )
    p_lo = float(band["conformal_p_lower"])
    p_hi = float(band["conformal_p_upper"])
    conf_unc = float(band["conformal_uncertainty"])
    abstain_rec = bool(band["abstain_recommended"])

    if abstain_rec:
        return LGBMScoreResult(
            status="CALIBRATED",
            calibrated_win_probability=round(cal_p, 4),
            expected_net_r=round(expected_net_r, 4),
            cost_r=round(cost_r, 4),
            half_kelly_fraction=0.0,
            recommended_lots=0,
            cost_gate_passed=False,
            oos_brier_lgbm=artifact.oos_brier_lgbm,
            beats_baseline=artifact.beats_baseline,
            reason=(
                f"CONFORMAL_ABSTAIN: uncertainty band [{p_lo:.1%}, {p_hi:.1%}] spans "
                f"below breakeven ({float(band['breakeven_win_rate']):.1%})."
            ),
            conformal_p_lower=p_lo,
            conformal_p_upper=p_hi,
            conformal_uncertainty=conf_unc,
            abstain_recommended=True,
        )

    if expected_net_r <= 0.0 or cal_p < min_calibrated_prob:
        return LGBMScoreResult(
            status="CALIBRATED",
            calibrated_win_probability=round(cal_p, 4),
            expected_net_r=round(expected_net_r, 4),
            cost_r=round(cost_r, 4),
            half_kelly_fraction=0.0,
            recommended_lots=0,
            cost_gate_passed=False,
            oos_brier_lgbm=artifact.oos_brier_lgbm,
            beats_baseline=artifact.beats_baseline,
            reason=f"Zero-lot cost gate triggered (E[net R]={expected_net_r:.3f}, cost_R={cost_r:.3f}).",
            conformal_p_lower=p_lo,
            conformal_p_upper=p_hi,
            conformal_uncertainty=conf_unc,
            abstain_recommended=False,
        )

    b_payoff = win_r / loss_r
    prob_for_kelly = float(0.65 * cal_p + 0.35 * p_lo)
    kelly = max(0.0, (prob_for_kelly - (1.0 - prob_for_kelly) / max(b_payoff, 1e-6)))
    half_kelly = float(np.clip(0.5 * kelly, 0.0, 0.50))
    lots = max(1, min(int(budget_lots), int(math.ceil(budget_lots * min(1.0, half_kelly * 2.0)))))
    return LGBMScoreResult(
        status="CALIBRATED",
        calibrated_win_probability=round(cal_p, 4),
        expected_net_r=round(expected_net_r, 4),
        cost_r=round(cost_r, 4),
        half_kelly_fraction=round(half_kelly, 4),
        recommended_lots=lots,
        cost_gate_passed=True,
        oos_brier_lgbm=artifact.oos_brier_lgbm,
        beats_baseline=artifact.beats_baseline,
        reason="Positive net expectancy after Fyers Prime costs & slippage.",
        conformal_p_lower=p_lo,
        conformal_p_upper=p_hi,
        conformal_uncertainty=conf_unc,
        abstain_recommended=False,
    )


def synthesize_alpha_sleeves(
    *,
    symbol: str,
    bars_df: pd.DataFrame,
    iv_atm_30d: Optional[float],
    constituent_closes: Optional[Mapping[str, pd.Series]] = None,
    regime_model: Optional[Any] = None,
    lgbm_artifact: Optional[LGBMPurgedMetaArtifact] = None,
    meta_features: Optional[Mapping[str, Any]] = None,
    as_of: Optional[datetime] = None,
) -> dict[str, Any]:
    """
    Coordinate multi-sleeve deterministic alpha signals (Regime + VRP + Dispersion + Meta-Scorer).

    Enforces `ZERO_FUTURES_POLICY` from `market/deployment_qualification.py` (`NFO:FUT`/`BFO:FUT` blocked)
    and returns strictly advisory sleeve recommendations without executing broker orders.
    """
    from alpha.dispersion import evaluate_dispersion_sleeve
    from alpha.regime_hmm import CausalMarkovRegimeModel
    from alpha.vrp import evaluate_vrp_sleeve
    from market.deployment_qualification import get_broker_venue_qualification_matrix

    ref_dt = as_of or datetime.now(IST)
    if regime_model is None and len(bars_df) >= 45:
        rm = CausalMarkovRegimeModel().fit(bars_df)
    else:
        rm = regime_model

    if rm is not None:
        reg_snap = rm.classify_latest(bars_df)
        reg_label = reg_snap.regime
    else:
        reg_snap = None
        reg_label = "BALANCED_CHOP"

    vrp_sig = evaluate_vrp_sleeve(
        symbol=symbol, bars_df=bars_df, iv_atm_30d=iv_atm_30d, regime=reg_label
    )
    disp_sig = (
        evaluate_dispersion_sleeve(
            index_symbol=symbol,
            index_iv=iv_atm_30d,
            constituent_closes=constituent_closes,
            as_of=ref_dt,
        )
        if constituent_closes
        else None
    )

    qual = get_broker_venue_qualification_matrix(as_of=ref_dt.date())
    zf = (qual.get("global_safety_gates") or {}).get("zero_futures_domestic") or {}
    futures_allowed = bool(zf.get("qualified", False))

    meta_score = (
        score_sleeve_with_lgbm(meta_features or {}, artifact=lgbm_artifact)
        if meta_features is not None or lgbm_artifact is not None
        else None
    )

    return {
        "symbol": str(symbol).upper().strip(),
        "as_of": ref_dt.isoformat(),
        "futures_allowed": futures_allowed,
        "zero_futures_policy_active": not futures_allowed,
        "regime": asdict(reg_snap)
        if reg_snap is not None
        else {"regime": reg_label, "status": "FALLBACK"},
        "vrp_sleeve": asdict(vrp_sig),
        "dispersion_sleeve": asdict(disp_sig) if disp_sig is not None else None,
        "meta_score": asdict(meta_score) if meta_score is not None else None,
    }
