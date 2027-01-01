"""
alpha/meta_model.py
───────────────────
Phase 3 Purged Walk-Forward LightGBM Meta-Labeling & Sleeve Coordinator.
Delegates ensemble training to ``alpha/meta_model_trainer.py`` while preserving
all public imports and <800L modularity.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional

import numpy as np
import pandas as pd

from alpha.meta_model_trainer import (
    _PROB_CLIP_HI,
    _PROB_CLIP_LO,
    LGBMPurgedMetaArtifact,
    _build_meta_lgbm_classifier,
    _clip_prob,
    _compute_ece,
    _compute_sleeve_priors,
    _extract_sleeve_name,
    _fit_fold_calibrated_bundle,
    _fit_stratified_ensemble,
    _logit_to_prob,
    _predict_bundle,
    _predict_stratified_raw,
    _prob_to_logit,
    lgb as lgb,
    train_lgbm_purged_meta_model,
)
from config.constants import IST
from config.paths import app_data_path
from engine.charges import calculate_transaction_charges
from engine.meta_labeler import (
    MIN_META_CALIBRATION_TRADES,
    MIN_SIDE_COUNT,
    compute_conformal_prediction_band,
    extract_meta_feature_vector,
)

logger = logging.getLogger("alpha.meta_model")


def default_calibration_artifact_path() -> Path:
    """Canonical path for multi-sleeve (GG4) OOS replay calibration read by graduation_gate."""
    return app_data_path("calibration", "alpha_oos_calibration.json")


def default_tournament_calibration_artifact_path() -> Path:
    """Separate path for generic detector-tournament GLOBAL meta-model fits.

    Prevents periodic CalibrationRunner tournament fits (sleeve_summary={}) from
    overwriting the sleeve-level GG4 replay artifact in alpha_oos_calibration.json.
    """
    return app_data_path("calibration", "alpha_tournament_calibration.json")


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


def compute_allowed_ece_ceiling(sample_count: int) -> float:
    """Finite-sample ECE tolerance for 10-bin empirical calibration error (tightens to 0.05 at n>=2000)."""
    n = max(1, int(sample_count or 0))
    if n >= 2000:
        return 0.05
    if n >= 500:
        return 0.10
    return 0.12


def is_meta_artifact_skill_qualified(
    artifact: Optional[LGBMPurgedMetaArtifact],
    *,
    max_ece: Optional[float] = None,
    min_bss_causal: float = 0.0,
) -> tuple[bool, str]:
    """Return (qualified, reason) rejecting overfitted or miscalibrated OOS artifacts."""
    if artifact is None or artifact.status != "CALIBRATED":
        return False, "Meta artifact missing or UNCALIBRATED"
    eff_max_ece = (
        compute_allowed_ece_ceiling(int(artifact.sample_count or 0))
        if max_ece is None
        else float(max_ece)
    )
    if (
        int(artifact.oos_folds_evaluated or 0) < 1
        or int(artifact.sample_count or 0) < MIN_META_CALIBRATION_TRADES
    ):
        return (
            False,
            f"Insufficient OOS samples/folds (n={artifact.sample_count}, folds={artifact.oos_folds_evaluated})",
        )
    if not bool(artifact.beats_baseline):
        return (
            False,
            f"Model Brier {artifact.oos_brier_lgbm:.4f} does not beat baseline {artifact.oos_brier_baseline:.4f}",
        )
    bss_causal = getattr(artifact, "brier_skill_score_causal", None)
    if (
        bss_causal is not None
        and math.isfinite(float(bss_causal))
        and float(bss_causal) < float(min_bss_causal)
    ):
        return False, f"Negative causal BSS ({float(bss_causal):+.4f} < {min_bss_causal:+.4f})"
    bss_full = getattr(artifact, "brier_skill_score", None)
    if bss_full is not None and math.isfinite(float(bss_full)) and float(bss_full) < 0.0:
        return False, f"Negative BSS vs full base rate ({float(bss_full):+.4f})"
    ece = getattr(artifact, "expected_calibration_error", None)
    if ece is not None and math.isfinite(float(ece)) and float(ece) > float(eff_max_ece):
        return False, f"Miscalibrated ECE ({float(ece):.4f} > {eff_max_ece:.4f})"
    return True, "Meta artifact skill-qualified"


def is_sleeve_meta_qualified(
    artifact: Optional[LGBMPurgedMetaArtifact],
    sleeve: str,
    *,
    min_bss_causal: float = 0.0,
) -> tuple[bool, str]:
    """Per-sleeve causal Brier-skill gate: bypass ML resizing on sleeves where BSS_causal < 0."""
    slv_u = str(sleeve or "").upper().strip()
    if artifact is None or artifact.status != "CALIBRATED":
        return False, f"Meta artifact unavailable/uncalibrated for {slv_u or 'UNKNOWN'}"
    sc = (artifact.sleeve_calibration or {}).get(slv_u)
    if not isinstance(sc, dict):
        return False, f"No per-sleeve OOS calibration entry for {slv_u}"
    bss_c = sc.get("brier_skill_score_causal")
    if bss_c is None or not math.isfinite(float(bss_c)):
        return False, f"Missing causal BSS for {slv_u}"
    if float(bss_c) < float(min_bss_causal):
        return (
            False,
            f"Sleeve {slv_u} causal BSS {float(bss_c):+.4f} < {min_bss_causal:+.4f}: bypass ML resizing",
        )
    return True, f"Sleeve {slv_u} causal BSS {float(bss_c):+.4f} qualified"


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
    if artifact is None:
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
            reason="Meta-model UNCALIBRATED (missing artifact) -> 0 lots.",
            abstain_recommended=True,
        )

    qual_ok, qual_why = is_meta_artifact_skill_qualified(artifact)
    if not qual_ok:
        return LGBMScoreResult(
            status="UNQUALIFIED_NO_EDGE",
            calibrated_win_probability=None,
            expected_net_r=None,
            cost_r=0.0,
            half_kelly_fraction=0.0,
            recommended_lots=0,
            cost_gate_passed=False,
            oos_brier_lgbm=artifact.oos_brier_lgbm,
            beats_baseline=False,
            reason=f"Skill gate blocked meta-model: {qual_why}",
            abstain_recommended=True,
        )

    if (
        artifact.status != "CALIBRATED"
        or artifact._model is None
        or artifact.sample_count < MIN_META_CALIBRATION_TRADES
        or artifact.win_count < MIN_SIDE_COUNT
        or artifact.loss_count < MIN_SIDE_COUNT
        or artifact.oos_folds_evaluated < 1
    ):
        return LGBMScoreResult(
            status="UNQUALIFIED_NO_EDGE" if artifact.status != "UNCALIBRATED" else "UNCALIBRATED",
            calibrated_win_probability=None,
            expected_net_r=None,
            cost_r=0.0,
            half_kelly_fraction=0.0,
            recommended_lots=0,
            cost_gate_passed=False,
            oos_brier_lgbm=getattr(artifact, "oos_brier_lgbm", None),
            beats_baseline=False,
            reason="Meta-model UNCALIBRATED or UNQUALIFIED_NO_EDGE (< 30 OOS samples or missing estimator) -> 0 lots.",
            abstain_recommended=True,
        )

    vec, _ = extract_meta_feature_vector(dict(features))
    if artifact._means is not None:
        vec = np.where(np.isfinite(vec), vec, artifact._means)
    sv_name = str(sleeve or _extract_sleeve_name(features)).upper().strip() or "GLOBAL"
    # Wire per-sleeve causal BSS gate: if a sleeve has a persisted OOS calibration entry with
    # negative causal Brier skill (e.g. S3/S4), bypass ML resizing rather than degrading sizing.
    if sv_name in (artifact.sleeve_calibration or {}):
        _slv_ok, _slv_why = is_sleeve_meta_qualified(artifact, sv_name)
        if not _slv_ok:
            return LGBMScoreResult(
                status="UNQUALIFIED_NO_EDGE",
                calibrated_win_probability=None,
                expected_net_r=None,
                cost_r=0.0,
                half_kelly_fraction=0.0,
                recommended_lots=0,
                cost_gate_passed=False,
                oos_brier_lgbm=artifact.oos_brier_lgbm,
                beats_baseline=artifact.beats_baseline,
                reason=f"ML_RESIZING_BLOCKED_NO_SKILL: {_slv_why}",
                abstain_recommended=True,
            )
    if isinstance(artifact._calibrator, dict) and (
        artifact._calibrator.get("kind") == "stratified_platt_shrinkage_v1"
    ):
        p_cal_arr, p_raw_arr, p_base_arr, _ = _predict_bundle(
            vec.reshape(1, -1), [sv_name], artifact._calibrator
        )
        cal_p = float(p_cal_arr[0])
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
    # Preserve strict zero-lot floor: floor() down, never ceil() or force >=1 lot when Kelly is tiny
    lots = max(0, min(int(budget_lots), int(math.floor(budget_lots * min(1.0, half_kelly * 2.0)))))
    if lots == 0:
        return LGBMScoreResult(
            status="CALIBRATED",
            calibrated_win_probability=round(cal_p, 4),
            expected_net_r=round(expected_net_r, 4),
            cost_r=round(cost_r, 4),
            half_kelly_fraction=round(half_kelly, 4),
            recommended_lots=0,
            cost_gate_passed=False,
            oos_brier_lgbm=artifact.oos_brier_lgbm,
            beats_baseline=artifact.beats_baseline,
            reason=f"Zero-lot Kelly floor: Half-Kelly {half_kelly:.2%} yields 0 whole lots from budget={budget_lots}.",
            conformal_p_lower=p_lo,
            conformal_p_upper=p_hi,
            conformal_uncertainty=conf_unc,
            abstain_recommended=False,
        )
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
    """Coordinate multi-sleeve deterministic alpha signals under ZERO_FUTURES_POLICY."""
    from alpha.dispersion import evaluate_dispersion_sleeve
    from alpha.regime_hmm import CausalMarkovRegimeModel
    from alpha.vrp import evaluate_vrp_sleeve
    from market.deployment_qualification import get_broker_venue_qualification_matrix

    ref_dt = as_of or datetime.now(IST)
    rm = (
        CausalMarkovRegimeModel().fit(bars_df)
        if (regime_model is None and len(bars_df) >= 45)
        else regime_model
    )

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


__all__ = [
    "_PROB_CLIP_HI",
    "_PROB_CLIP_LO",
    "LGBMPurgedMetaArtifact",
    "LGBMScoreResult",
    "_build_meta_lgbm_classifier",
    "_clip_prob",
    "_compute_ece",
    "_compute_sleeve_priors",
    "_extract_sleeve_name",
    "_fit_fold_calibrated_bundle",
    "_fit_stratified_ensemble",
    "_logit_to_prob",
    "_predict_bundle",
    "_predict_stratified_raw",
    "_prob_to_logit",
    "default_calibration_artifact_path",
    "default_tournament_calibration_artifact_path",
    "is_meta_artifact_skill_qualified",
    "load_persisted_meta_artifact",
    "save_calibration_artifact",
    "score_sleeve_with_lgbm",
    "synthesize_alpha_sleeves",
    "train_lgbm_purged_meta_model",
]
