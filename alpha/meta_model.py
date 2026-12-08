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
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression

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


def _build_meta_lgbm_classifier(
    n_rows: int,
    runtime_profile: RuntimeProfile,
) -> lgb.LGBMClassifier:
    """Build regularized monotone-friendly GBDT meta-classifier sized cleanly for F&O cohorts."""
    return lgb.LGBMClassifier(
        n_estimators=55,
        max_depth=1,
        num_leaves=2,
        learning_rate=0.07,
        subsample=0.85,
        subsample_freq=1,
        colsample_bytree=1.0,
        min_child_samples=max(6, int(n_rows) // 10),
        min_split_gain=0.35,
        reg_lambda=2.5,
        reg_alpha=0.25,
        random_state=42,
        n_jobs=runtime_profile.lgbm_n_jobs,
        device_type=runtime_profile.lgbm_device_type,
        verbosity=-1,
    )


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
    """Train purged walk-forward LightGBM meta-labeler + Isotonic probability calibration."""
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
    for i, rec in enumerate(ordered):
        fd = rec.get("features") if isinstance(rec.get("features"), dict) else rec
        vec, _ = extract_meta_feature_vector(fd)
        X[i] = vec
        nr = float(rec["net_r"])
        net_rs[i] = nr
        y[i] = 1 if nr > 0.0 else 0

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
    oos_lgb: list[float] = []
    oos_base: list[float] = []
    oos_y: list[int] = []
    folds_eval = 0

    for train_idx, test_idx in splits:
        if len(train_idx) < 15 or len(test_idx) < 3:
            continue
        y_tr = y[train_idx]
        if len(np.unique(y_tr)) < 2:
            continue

        X_tr_raw = X[train_idx]
        tr_mask = np.isfinite(X_tr_raw)
        tr_cnt = tr_mask.sum(axis=0)
        tr_means = np.where(
            tr_cnt > 0, np.where(tr_mask, X_tr_raw, 0.0).sum(axis=0) / np.maximum(tr_cnt, 1), 0.0
        )
        X_tr = np.where(tr_mask, X_tr_raw, tr_means)
        X_te = np.where(np.isfinite(X[test_idx]), X[test_idx], tr_means)

        clf = _build_meta_lgbm_classifier(len(train_idx), runtime_profile)
        clf.fit(X_tr, y_tr)
        p_lgb = clf.predict_proba(X_te)[:, 1]

        tr_stds = np.std(X_tr, axis=0)
        tr_stds = np.where(tr_stds > 1e-6, tr_stds, 1.0)
        base_clf = LogisticRegression(C=0.5, max_iter=300, random_state=42)
        base_clf.fit((X_tr - tr_means) / tr_stds, y_tr)
        p_base = base_clf.predict_proba((X_te - tr_means) / tr_stds)[:, 1]

        oos_lgb.extend([float(v) for v in p_lgb])
        oos_base.extend([float(v) for v in p_base])
        oos_y.extend([int(v) for v in y[test_idx]])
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
    p_lgb_arr = np.array(oos_lgb, dtype=np.float64)
    p_base_arr = np.array(oos_base, dtype=np.float64)
    brier_lgbm = float(np.mean((p_lgb_arr - y_arr) ** 2))
    brier_base = float(np.mean((p_base_arr - y_arr) ** 2))

    # Fit Isotonic probability calibration on strictly OOS probabilities + split conformal quantile
    calibrator = None
    conformal_q = 0.14
    p_cal_arr = p_lgb_arr
    if len(np.unique(y_arr)) >= 2 and len(y_arr) >= 10:
        iso = IsotonicRegression(out_of_bounds="clip")
        iso.fit(p_lgb_arr, y_arr)
        calibrator = iso
        p_iso_arr = np.clip(iso.predict(p_lgb_arr), 0.01, 0.99)
        # Anchor OOS calibration consistently with inference-time probability (0.60*iso + 0.40*raw)
        p_cal_arr = 0.60 * p_iso_arr + 0.40 * p_lgb_arr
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
            ep = np.abs(p_lgb_arr[chunk] - p_cal_arr[chunk])
            bin_errs[chunk] = np.sqrt((y_m - p_m) ** 2 + se**2 + (0.50 * ep) ** 2)
        conformal_q = round(float(np.clip(np.quantile(bin_errs, 0.80), 0.06, 0.28)), 4)

    full_mask = np.isfinite(X)
    full_cnt = full_mask.sum(axis=0)
    full_means = np.where(
        full_cnt > 0, np.where(full_mask, X, 0.0).sum(axis=0) / np.maximum(full_cnt, 1), 0.0
    )
    X_full = np.where(full_mask, X, full_means)
    final_clf = _build_meta_lgbm_classifier(n, runtime_profile)
    final_clf.fit(X_full, y)

    return LGBMPurgedMetaArtifact(
        status="CALIBRATED",
        sample_count=n,
        win_count=wins,
        loss_count=losses,
        avg_win_r=round(avg_win, 4),
        avg_loss_r=round(avg_loss, 4),
        oos_folds_evaluated=folds_eval,
        oos_brier_lgbm=round(brier_lgbm, 4),
        oos_brier_baseline=round(brier_base, 4),
        beats_baseline=(brier_lgbm <= brier_base),
        conformal_q=conformal_q,
        outcomes_already_net_of_cost=bool(outcomes_already_net_of_cost),
        trained_at=ref_now,
        provenance=provenance,
        _model=final_clf,
        _calibrator=calibrator,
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
    raw_p = float(artifact._model.predict_proba(vec.reshape(1, -1))[0, 1])
    if artifact._calibrator is not None:
        iso_p = float(artifact._calibrator.predict([raw_p])[0])
        # Anchor isotonic step-curve smoothly toward regularized tree output to prevent boundary collapse
        cal_p = float(0.60 * iso_p + 0.40 * raw_p)
    else:
        cal_p = raw_p
    cal_p = float(np.clip(cal_p, 0.01, 0.99))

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
        epistemic_spread=abs(raw_p - cal_p),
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
