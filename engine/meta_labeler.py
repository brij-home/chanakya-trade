"""
engine/meta_labeler.py
──────────────────────
Purged Walk-Forward Meta-Labeling (`P(Net Win)`), Half-Kelly `0-lot` Cost Gate,
and Closed-Loop Forward-Path vs Fill Telemetry Separation.

Institutional Guarantees (docs/SAFETY_CONTRACTS.md #9, #17-#20):
  1. Strict Causal Features (`as_of <= trigger_time`): all 19 orthogonal features
     represent pre-trigger market state, flow, GEX, IV/VRP, and spreads.
  2. Purged & Embargoed Walk-Forward Training: chronological folds with explicit
     purge & embargo gaps prevent label-overlap leakage; outputs regularized L2
     logistic probabilities with empirical quantile MAE/MFE bounds.
  3. Uncalibrated Zero-Bonus Invariant: `< 30` non-overlapping OOS observations OR
     one-sided samples (`wins < 5` or `losses < 5`) stay `UNCALIBRATED`, yielding
     `calibrated_win_probability = None`, `half_kelly_fraction = 0.0`, and `lots = 0`.
  4. Cost-Gated Zero-Lot Floor: never applies a 1-lot floor when net expectancy
     after Apr-2026 statutory charges + bid-ask spread is `<= 0`.
  5. Telemetry Separation: `FORWARD_PATH_OBSERVATION` records never fabricate
     `VERIFIED_BROKER_FILL` or grant positive Kelly multipliers.
"""

from __future__ import annotations

import json
import logging
import math
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import numpy as np

from config.constants import IST
from config.paths import app_data_path

logger = logging.getLogger("engine.meta_labeler")

META_FEATURE_NAMES: tuple[str, ...] = (
    "dist_to_level_atr",
    "extension_from_vwap_atr",
    "squeeze_duration_bars",
    "tod_rvol",
    "constituent_lead_impulse",
    "index_ad_ratio",
    "pct_above_vwap",
    "delta_cvd_slope",
    "obi_5_persistence",
    "spread_bps",
    "net_gex_regime_num",
    "dist_to_gamma_flip_pct",
    "pcr_change",
    "futures_basis_bps",
    "dte",
    "iv_atm",
    "vrp",
    "session_bucket_num",
    "is_event_window",
    "ofi_imbalance",
    "vpin_toxicity",
    "charm_decay_pressure",
    "iv_skew_25d",
)

EXTENDED_META_FEATURE_NAMES: tuple[str, ...] = (
    "adx_14",
    "chop_14",
    "er_12",
    "htf_ema_diff_atr",
)
ALL_META_FEATURE_NAMES: tuple[str, ...] = META_FEATURE_NAMES + EXTENDED_META_FEATURE_NAMES

MIN_META_CALIBRATION_TRADES = 30
MIN_SIDE_COUNT = 5


def _default_meta_model_path() -> Path:
    return app_data_path("meta_label_model.json")


def _default_telemetry_path() -> Path:
    return app_data_path("stage_telemetry.jsonl")


def _sigmoid(z: np.ndarray | float) -> np.ndarray | float:
    clipped = np.clip(z, -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-clipped))


def extract_meta_feature_vector(features: dict[str, Any]) -> tuple[np.ndarray, float]:
    """Convert causal feature dict into ordered numpy vector and non-null coverage ratio."""
    vec = np.zeros(len(META_FEATURE_NAMES), dtype=float)
    present = 0
    for idx, name in enumerate(META_FEATURE_NAMES):
        raw = features.get(name)
        if name == "net_gex_regime_num" and raw is None:
            gex_str = str(features.get("net_gex_regime") or "").upper()
            if "POSITIVE" in gex_str:
                raw = 1.0
            elif "NEGATIVE" in gex_str:
                raw = -1.0
            elif gex_str:
                raw = 0.0
        if name == "session_bucket_num" and raw is None:
            sb = str(features.get("session_bucket") or "").upper()
            bucket_map = {
                "09:15-10:15": 1.0,
                "10:15-11:30": 2.0,
                "11:30-13:15": 3.0,
                "13:15-15:15": 4.0,
                "15:15-15:45": 5.0,
            }
            if sb in bucket_map:
                raw = bucket_map[sb]
        if raw is None:
            if name == "ofi_imbalance":
                raw = (
                    features.get("order_book_imbalance")
                    if features.get("order_book_imbalance") is not None
                    else (
                        features.get("ofi")
                        if features.get("ofi") is not None
                        else features.get("obi_5")
                    )
                )
            elif name == "vpin_toxicity":
                raw = (
                    features.get("vpin")
                    if features.get("vpin") is not None
                    else features.get("flow_toxicity")
                )
            elif name == "charm_decay_pressure":
                raw = (
                    features.get("charm_risk")
                    if features.get("charm_risk") is not None
                    else features.get("theta_pct")
                )
            elif name == "iv_skew_25d":
                raw = (
                    features.get("iv_skew")
                    if features.get("iv_skew") is not None
                    else features.get("put_call_skew")
                )
        if raw is None or isinstance(raw, bool) and name != "is_event_window":
            if isinstance(raw, bool) and name == "is_event_window":
                vec[idx] = 1.0 if raw else 0.0
                present += 1
            else:
                vec[idx] = float("nan")
            continue
        try:
            val = float(raw)
            if math.isfinite(val):
                vec[idx] = val
                present += 1
            else:
                vec[idx] = float("nan")
        except (TypeError, ValueError):
            vec[idx] = float("nan")
    coverage = round(present / float(len(META_FEATURE_NAMES)), 3)
    return vec, coverage


def extract_extended_meta_feature_vector(features: dict[str, Any]) -> np.ndarray:
    """Extract 27-dim feature vector (23 canonical + 4 regime/HTF) for non-linear GBDT scoring."""
    base_vec, _ = extract_meta_feature_vector(features)
    ext = np.full(len(EXTENDED_META_FEATURE_NAMES), np.nan, dtype=float)
    for idx, name in enumerate(EXTENDED_META_FEATURE_NAMES):
        raw = features.get(name)
        if name == "adx_14" and raw is None:
            raw = features.get("adx")
        elif name == "chop_14" and raw is None:
            raw = features.get("chop")
        if raw is None or isinstance(raw, bool):
            continue
        try:
            f = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(f):
            ext[idx] = f
    return np.concatenate([base_vec, ext])


def _export_gbdt_model(clf: Any) -> dict[str, Any]:
    """Export sklearn GradientBoostingClassifier into pure JSON tree arrays (no pickle)."""
    p_prior = float(np.clip(clf.init_.class_prior_[1], 1e-6, 1.0 - 1e-6))
    init_lo = math.log(p_prior / (1.0 - p_prior))
    trees = []
    for est in clf.estimators_[:, 0]:
        tr = est.tree_
        trees.append(
            {
                "cl": [int(x) for x in tr.children_left.tolist()],
                "cr": [int(x) for x in tr.children_right.tolist()],
                "f": [int(x) for x in tr.feature.tolist()],
                "th": [round(float(x), 6) for x in tr.threshold.tolist()],
                "v": [round(float(x), 6) for x in tr.value[:, 0, 0].tolist()],
            }
        )
    return {
        "init_log_odds": round(init_lo, 6),
        "learning_rate": float(clf.learning_rate),
        "trees": trees,
    }


def _eval_gbdt_model(exported: dict[str, Any], row: np.ndarray) -> float:
    """Evaluate exported JSON tree ensemble on a single imputed 1D feature array."""
    lo = float(exported.get("init_log_odds", 0.0))
    lr = float(exported.get("learning_rate", 0.05))
    acc = 0.0
    for tree in exported.get("trees") or ():
        cl = tree["cl"]
        cr = tree["cr"]
        f_idx = tree["f"]
        th = tree["th"]
        node = 0
        while cl[node] != -1:
            feat_v = row[f_idx[node]]
            node = cl[node] if feat_v <= th[node] else cr[node]
        acc += float(tree["v"][node])
    lo += lr * acc
    return float(1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, lo)))))


def _fit_gbdt_isotonic_bundle(
    X_raw_tr: np.ndarray,
    y_tr: np.ndarray,
    regimes_tr: Sequence[str],
    means_ext: np.ndarray,
    sample_weight: Optional[np.ndarray] = None,
) -> Optional[dict[str, Any]]:
    """Train dual-depth GradientBoosting + Isotonic calibrator + Mondrian Split Conformal quantiles."""
    n_tr = len(y_tr)
    if n_tr < 50 or len(np.unique(y_tr[: max(30, int(n_tr * 0.78))])) < 2:
        return None
    try:
        from sklearn.ensemble import GradientBoostingClassifier
    except Exception:
        return None

    X_imp = np.where(np.isfinite(X_raw_tr), X_raw_tr, means_ext)
    fit_end = max(35, int(n_tr * 0.78))
    if fit_end >= n_tr - 8 or len(np.unique(y_tr[fit_end:])) < 2:
        fit_end = n_tr

    gb1 = GradientBoostingClassifier(
        max_depth=3,
        n_estimators=55,
        learning_rate=0.05,
        subsample=0.8,
        min_samples_leaf=max(5, fit_end // 20),
        random_state=42,
    )
    gb2 = GradientBoostingClassifier(
        max_depth=2,
        n_estimators=40,
        learning_rate=0.05,
        subsample=0.8,
        min_samples_leaf=max(6, fit_end // 18),
        random_state=99,
    )
    sw_fit: Optional[np.ndarray] = None
    if sample_weight is not None and len(sample_weight) >= fit_end:
        sw_raw = np.clip(np.asarray(sample_weight[:fit_end], dtype=float), 0.01, 1.0)
        sw_m = float(np.mean(sw_raw))
        if math.isfinite(sw_m) and sw_m > 0.0:
            sw_fit = sw_raw / sw_m
    gb1.fit(X_imp[:fit_end], y_tr[:fit_end], sample_weight=sw_fit)
    gb2.fit(X_imp[:fit_end], y_tr[:fit_end], sample_weight=sw_fit)

    iso_x: list[float] = [0.0, 1.0]
    iso_y: list[float] = [0.0, 1.0]
    conformal_q_by_regime: dict[str, float] = {"GLOBAL": 0.14}

    cal_method = "IDENTITY"
    if fit_end < n_tr:
        from engine.statistical_governance import fit_monotone_calibrator

        p1_cal = gb1.predict_proba(X_imp[fit_end:])[:, 1]
        p2_cal = gb2.predict_proba(X_imp[fit_end:])[:, 1]
        iso_x, iso_y, cal_method = fit_monotone_calibrator(
            p1_cal, y_tr[fit_end:], isotonic_min_samples=250
        )
        p_cal = 0.7 * np.interp(p1_cal, iso_x, iso_y) + 0.3 * p2_cal
        # Empirical probability calibration error (quantile-bin |y_mean - p_mean| + SE)
        # combined with epistemic ensemble spread — never mixes raw binary {0,1} point residuals.
        p_cal_arr = np.asarray(p_cal, dtype=np.float64)
        y_cal_arr = np.asarray(y_tr[fit_end:], dtype=np.float64)
        n_cal_obs = len(y_cal_arr)
        n_cal_bins = max(2, min(6, n_cal_obs // 10))
        order_c = np.argsort(p_cal_arr)
        bin_err = np.zeros(n_cal_obs, dtype=np.float64)
        for chunk_c in np.array_split(order_c, n_cal_bins):
            if len(chunk_c) == 0:
                continue
            pm_c = float(np.mean(p_cal_arr[chunk_c]))
            ym_c = float(np.mean(y_cal_arr[chunk_c]))
            se_c = float(np.sqrt(max(1e-4, pm_c * (1.0 - pm_c)) / max(1, len(chunk_c))))
            bin_err[chunk_c] = abs(ym_c - pm_c) + se_c
        nonconf = np.maximum(bin_err, np.abs(p1_cal - p2_cal))
        conformal_q_by_regime["GLOBAL"] = round(
            float(np.clip(np.quantile(nonconf, 0.80), 0.04, 0.35)), 4
        )
        cal_regs = [normalize_conformal_regime_bucket(r) for r in regimes_tr[fit_end:]]
        for reg_name in ("TREND", "CHOP", "BALANCED", "VOLATILE"):
            idx_r = [k for k, rv in enumerate(cal_regs) if rv == reg_name]
            if len(idx_r) >= 10:
                q_r = float(np.quantile(nonconf[idx_r], 0.80))
                conformal_q_by_regime[reg_name] = round(float(np.clip(q_r, 0.04, 0.35)), 4)

    return {
        "gb1": _export_gbdt_model(gb1),
        "gb2": _export_gbdt_model(gb2),
        "iso_x": iso_x,
        "iso_y": iso_y,
        "cal_method": cal_method,
        "means_ext": [round(float(v), 6) for v in means_ext.tolist()],
        "conformal_q_by_regime": conformal_q_by_regime,
    }


def normalize_conformal_regime_bucket(regime: Optional[str]) -> str:
    """Map regime labels (or `SLEEVE|REGIME`) onto canonical conformal quantile buckets."""
    raw = str(regime or "GLOBAL").upper().strip()
    if "|" in raw:
        prefix, _, tail = raw.partition("|")
        norm_tail = normalize_conformal_regime_bucket(tail)
        clean_prefix = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in prefix.strip())
        if clean_prefix and clean_prefix not in ("GLOBAL", "UNAVAILABLE", "UNKNOWN"):
            return f"{clean_prefix}|{norm_tail}"
        return norm_tail
    if raw in (
        "TREND",
        "TREND_DAY",
        "TREND_EXPANSION",
        "BULL_TREND",
        "BEAR_TREND",
        "INSTITUTIONAL_ACCUMULATION",
        "INSTITUTIONAL_DISTRIBUTION",
        "BREAKOUT_TRANSITION",
    ):
        return "TREND"
    if raw in (
        "CHOP",
        "BALANCED_CHOP",
        "CHOP_MEAN_REV",
        "SIDEWAYS",
        "RANGE",
        "NORMAL_DAY",
    ):
        return "CHOP"
    if raw in (
        "VOLATILE",
        "HIGH_VOL",
        "ELEVATED",
        "INFLATED_IV",
        "TAIL_RISK",
        "SHOCK_EVENT",
        "VOLATILITY_EXPANSION_EXPIRY",
        "VOL_SHOCK_EXPIRY",
        "MACRO_SHOCK",
        "BULL_REVERSAL",
        "BEAR_REVERSAL",
    ):
        return "VOLATILE"
    if raw in ("BALANCED", "NORMAL", "NORMAL_VOL", "NORMAL_IV", "ULTRA_LOW_IV"):
        return "BALANCED"
    return "GLOBAL"


def _default_aci_state_path() -> Path:
    return app_data_path("calibration", "aci_state.json")


@dataclass
class AdaptiveConformalState:
    """Online Adaptive Conformal Inference (ACI) state for non-stationary coverage tracking."""

    target_alpha: float = 0.20
    alpha_by_regime: dict[str, float] = field(default_factory=lambda: {"GLOBAL": 0.20})
    updates_by_regime: dict[str, int] = field(default_factory=dict)
    gamma: float = 0.05
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AdaptiveConformalState":
        return cls(
            target_alpha=float(raw.get("target_alpha", 0.20) or 0.20),
            alpha_by_regime={
                str(k): float(v)
                for k, v in (raw.get("alpha_by_regime") or {"GLOBAL": 0.20}).items()
            },
            updates_by_regime={
                str(k): int(v) for k, v in (raw.get("updates_by_regime") or {}).items()
            },
            gamma=float(raw.get("gamma", 0.05) or 0.05),
            updated_at=str(raw.get("updated_at") or ""),
        )


def load_aci_state(path: Optional[Path] = None) -> AdaptiveConformalState:
    target = path or _default_aci_state_path()
    if not target.exists():
        return AdaptiveConformalState()
    try:
        return AdaptiveConformalState.from_dict(json.loads(target.read_text(encoding="utf-8")))
    except Exception:
        return AdaptiveConformalState()


def save_aci_state(state: AdaptiveConformalState, path: Optional[Path] = None) -> Path:
    from engine.storage.atomic_json import atomic_write_json

    target = path or _default_aci_state_path()
    return atomic_write_json(target, state.to_dict(), indent=2)


def update_aci_coverage(
    was_covered: bool,
    *,
    regime: str = "GLOBAL",
    sleeve: Optional[str] = None,
    path: Optional[Path] = None,
    gamma: float = 0.05,
    target_alpha: float = 0.20,
) -> AdaptiveConformalState:
    """Update online ACI miscoverage level: alpha_{t+1} = clip(alpha_t + gamma * (alpha - err_t))."""
    state = load_aci_state(path)
    raw_key = f"{sleeve}|{regime}" if (sleeve and str(sleeve).strip()) else regime
    bucket = normalize_conformal_regime_bucket(raw_key)
    err_t = 0.0 if was_covered else 1.0
    for key in {bucket, "GLOBAL"}:
        cur_a = float(state.alpha_by_regime.get(key, target_alpha))
        next_a = max(0.04, min(0.45, cur_a + gamma * (target_alpha - err_t)))
        state.alpha_by_regime[key] = round(next_a, 5)
        state.updates_by_regime[key] = int(state.updates_by_regime.get(key, 0)) + 1
    state.updated_at = datetime.now(IST).isoformat()
    save_aci_state(state, path)
    return state


def _compute_aci_volatility_multiplier(
    features: dict[str, Any],
    *,
    regime: str = "GLOBAL",
    aci_state: Optional[AdaptiveConformalState] = None,
) -> float:
    """Combine online ACI coverage adaptation with instant live-volatility scaling."""
    st = aci_state if aci_state is not None else load_aci_state()
    bucket = normalize_conformal_regime_bucket(regime)
    cur_alpha = float(
        st.alpha_by_regime.get(bucket, st.alpha_by_regime.get("GLOBAL", st.target_alpha))
    )
    aci_ratio = st.target_alpha / max(0.04, cur_alpha)

    vol_ratio = 1.0
    for vk in ("rv_20", "rv20", "vix", "india_vix", "iv_atm"):
        raw_v = features.get(vk)
        if raw_v is not None and not isinstance(raw_v, bool):
            try:
                v_f = float(raw_v)
                if math.isfinite(v_f) and v_f > 0:
                    # 0DTE annualized option IV inflates near expiry close; when falling back to iv_atm
                    # on DTE==0 with finite VRP, recover underlying realized vol proxy cleanly.
                    if vk == "iv_atm":
                        raw_dte = features.get("dte")
                        raw_vrp = features.get("vrp")
                        if (
                            raw_dte is not None
                            and raw_vrp is not None
                            and float(raw_dte) == 0.0
                            and math.isfinite(float(raw_vrp))
                        ):
                            v_f = max(8.0, min(v_f, v_f - float(raw_vrp)))
                    # Only scale UP above baseline (16%) on vol spikes to prevent premature shrinking
                    vol_ratio = max(1.0, min(1.85, (v_f / 16.0) ** 0.5))
                    break
            except (TypeError, ValueError) as exc_v:
                logger.debug("[MetaLabeler] Non-numeric volatility skipped: %s", exc_v)
    return round(max(0.75, min(2.0, aci_ratio * vol_ratio)), 4)


def compute_conformal_prediction_band(
    prob: float,
    conformal_q: float,
    *,
    features: Mapping[str, Any] | dict[str, Any] | None = None,
    regime: str = "GLOBAL",
    avg_win_r: float = 2.0,
    avg_loss_r: float = 1.0,
    epistemic_spread: float = 0.0,
    enable_abstain: bool = True,
) -> dict[str, Any]:
    """Canonical split-conformal + volatility-ACI probability band and no-trade abstention evaluator."""
    prob_clamped = float(np.clip(float(prob), 0.01, 0.99))
    feat_dict = dict(features or {})
    reg_u = str(regime or feat_dict.get("regime") or "GLOBAL").upper()
    aci_mult = _compute_aci_volatility_multiplier(feat_dict, regime=reg_u)
    half_band = float(
        np.clip(
            max(float(conformal_q or 0.14) * aci_mult, float(epistemic_spread) * 0.75), 0.03, 0.40
        )
    )
    p_lo = round(float(np.clip(prob_clamped - half_band, 0.01, prob_clamped)), 4)
    p_hi = round(float(np.clip(prob_clamped + half_band, prob_clamped, 0.99)), 4)
    conf_unc = round(p_hi - p_lo, 4)

    win_v = max(0.01, float(avg_win_r))
    loss_v = max(0.01, abs(float(avg_loss_r)))
    breakeven_wr = loss_v / max(1e-6, win_v + loss_v)
    abstain = bool(enable_abstain and p_lo < (breakeven_wr - 0.04) and conf_unc >= 0.18)
    return {
        "conformal_p_lower": p_lo,
        "conformal_p_upper": p_hi,
        "conformal_uncertainty": conf_unc,
        "abstain_recommended": abstain,
        "breakeven_win_rate": round(breakeven_wr, 4),
        "aci_multiplier": aci_mult,
    }


def _score_gbdt_isotonic_bundle(
    bundle: dict[str, Any],
    ext_vec: np.ndarray,
    *,
    regime: str = "GLOBAL",
    aci_multiplier: float = 1.0,
) -> tuple[float, float, float]:
    """Return (calibrated_prob, p_lower, p_upper) using pure-JSON GBDT + Isotonic + Volatility-ACI."""
    means = np.array(bundle.get("means_ext") or [0.0] * len(ext_vec), dtype=float)
    if len(means) != len(ext_vec):
        means = np.zeros(len(ext_vec), dtype=float)
    row = np.where(np.isfinite(ext_vec), ext_vec, means)
    p1_raw = _eval_gbdt_model(bundle["gb1"], row)
    p2_raw = _eval_gbdt_model(bundle["gb2"], row)
    iso_x = bundle.get("iso_x") or [0.0, 1.0]
    iso_y = bundle.get("iso_y") or [0.0, 1.0]
    p1_cal = float(np.interp(p1_raw, iso_x, iso_y))
    prob = float(np.clip(0.7 * p1_cal + 0.3 * p2_raw, 0.02, 0.98))
    q_map = bundle.get("conformal_q_by_regime") or {}
    reg_bucket = normalize_conformal_regime_bucket(regime)
    q_reg = float(
        q_map.get(reg_bucket, q_map.get(str(regime or "GLOBAL").upper(), q_map.get("GLOBAL", 0.14)))
    ) * float(aci_multiplier)
    epistemic = abs(p1_cal - p2_raw)
    half_band = float(np.clip(max(q_reg, epistemic * 0.75), 0.03, 0.40))
    p_lo = float(np.clip(prob - half_band, 0.01, prob))
    p_hi = float(np.clip(prob + half_band, prob, 0.99))
    return round(prob, 4), round(p_lo, 4), round(p_hi, 4)


@dataclass
class MetaLabelPrediction:
    status: str  # "CALIBRATED" | "UNCALIBRATED" | "DEGRADED"
    calibrated_win_probability: Optional[float]
    expected_net_r: Optional[float]
    avg_win_r: Optional[float]
    avg_loss_r: Optional[float]
    mae_p50_r: Optional[float]
    mfe_p50_r: Optional[float]
    half_kelly_fraction: float
    recommended_lots: int
    cost_gate_passed: bool
    sample_count: int
    oos_brier_score: Optional[float]
    feature_coverage: float
    reason: str
    as_of: str = ""
    provenance: str = "RESEARCH_ONLY_PURGED_WALK_FORWARD"
    is_research_only: bool = True
    conformal_p_lower: Optional[float] = None
    conformal_p_upper: Optional[float] = None
    conformal_uncertainty: Optional[float] = None
    abstain_recommended: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PurgedMetaModel:
    """Trained purged walk-forward Meta-Model artifact (L2 Logistic + GBDT Isotonic Conformal)."""

    weights: list[float]
    bias: float
    means: list[float]
    stds: list[float]
    sample_count: int
    win_count: int
    loss_count: int
    avg_win_r: float
    avg_loss_r: float
    mae_p50_r: float
    mfe_p50_r: float
    oos_brier_score: float
    status: str  # "CALIBRATED" | "UNCALIBRATED" | "UNQUALIFIED_NO_EDGE"
    trained_at: str
    provenance: str = "RESEARCH_ONLY_PURGED_WALK_FORWARD"
    oos_folds_evaluated: int = 0
    model_family: str = "l2_logistic"
    linear_baseline_oos_brier: Optional[float] = None
    base_rate_oos_brier: Optional[float] = None
    brier_skill_score: Optional[float] = None
    conformal_q_global: float = 0.14
    gbdt_bundle: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PurgedMetaModel":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


def _fit_l2_logistic(
    X: np.ndarray,
    y: np.ndarray,
    *,
    l2_reg: float = 2.0,
    lr: float = 0.15,
    steps: int = 350,
) -> tuple[np.ndarray, float]:
    n_samples, n_features = X.shape
    w = np.zeros(n_features, dtype=float)
    b = 0.0
    pos_rate = float(np.clip(np.mean(y), 0.05, 0.95))
    b = math.log(pos_rate / (1.0 - pos_rate))
    for _ in range(steps):
        logits = X @ w + b
        probs = _sigmoid(logits)
        err = probs - y
        grad_w = (X.T @ err) / n_samples + (l2_reg / n_samples) * w
        grad_b = float(np.mean(err))
        w -= lr * grad_w
        b -= lr * grad_b
    return w, float(b)


def train_purged_meta_model(
    records: Sequence[dict[str, Any]],
    *,
    n_splits: int = 4,
    purge_bars: int = 3,
    embargo_bars: int = 2,
    min_samples: int = MIN_META_CALIBRATION_TRADES,
    now_dt: Optional[datetime] = None,
    provenance: str = "RESEARCH_ONLY_PURGED_WALK_FORWARD",
) -> PurgedMetaModel:
    """Train a strictly chronological, purged & embargoed walk-forward Meta-Labeling scorer.

    Expected `records` fields:
      - `features`: dict matching META_FEATURE_NAMES
      - `net_r`: finite realized float net R-multiple after Apr-2026 charges + spread
      - `mae_r` (optional): float >= 0 adverse excursion in R
      - `mfe_r` (optional): float >= 0 favorable excursion in R
      - `timestamp` / `trigger_time` (optional): ISO string or epoch for sorting
    """
    ref_now = (now_dt or datetime.now(IST)).isoformat()
    n_feat = len(META_FEATURE_NAMES)

    # Reject censored/open records or missing/NaN net_r rather than imputing 0.0
    valid_records: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if rec.get("censored") or str(rec.get("status") or "").upper() in (
            "OPEN",
            "PENDING",
            "CENSORED",
        ):
            continue
        raw_nr = rec.get("net_r")
        if raw_nr is None or isinstance(raw_nr, bool):
            continue
        try:
            nr_val = float(raw_nr)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(nr_val):
            continue
        valid_records.append(rec)

    ordered = sorted(
        valid_records,
        key=lambda r: str(r.get("trigger_time") or r.get("timestamp") or ""),
    )
    n = len(ordered)

    if n < min_samples:
        return PurgedMetaModel(
            weights=[0.0] * n_feat,
            bias=0.0,
            means=[0.0] * n_feat,
            stds=[1.0] * n_feat,
            sample_count=n,
            win_count=0,
            loss_count=0,
            avg_win_r=0.0,
            avg_loss_r=0.0,
            mae_p50_r=0.0,
            mfe_p50_r=0.0,
            oos_brier_score=1.0,
            status="UNCALIBRATED",
            trained_at=ref_now,
            provenance=provenance,
            oos_folds_evaluated=0,
        )

    n_ext = len(ALL_META_FEATURE_NAMES)
    X_raw = np.zeros((n, n_feat), dtype=float)
    X_ext_raw = np.zeros((n, n_ext), dtype=float)
    regimes_ordered: list[str] = []
    y = np.zeros(n, dtype=float)
    net_rs = np.zeros(n, dtype=float)
    sample_weights = np.ones(n, dtype=float)
    maes: list[float] = []
    mfes: list[float] = []

    for i, rec in enumerate(ordered):
        feat_dict = rec.get("features") if isinstance(rec.get("features"), dict) else rec
        vec, _ = extract_meta_feature_vector(feat_dict)
        X_raw[i] = vec
        X_ext_raw[i] = extract_extended_meta_feature_vector(feat_dict)
        regimes_ordered.append(
            str(rec.get("regime") or feat_dict.get("regime") or "GLOBAL").upper()
        )
        nr = float(rec["net_r"])
        net_rs[i] = nr
        y[i] = 1.0 if nr > 0.0 else 0.0
        raw_uw = rec.get("uniqueness_weight")
        if raw_uw is not None and not isinstance(raw_uw, bool):
            try:
                uw = float(raw_uw)
                if math.isfinite(uw) and uw > 0.0:
                    sample_weights[i] = max(0.01, min(1.0, uw))
            except (TypeError, ValueError):
                sample_weights[i] = 1.0
        if rec.get("mae_r") is not None:
            maes.append(max(0.0, float(rec["mae_r"])))
        if rec.get("mfe_r") is not None:
            mfes.append(max(0.0, float(rec["mfe_r"])))
    sw_all: Optional[np.ndarray] = (
        sample_weights if bool(np.any(np.abs(sample_weights - 1.0) > 1e-6)) else None
    )

    win_cnt = int(np.sum(y > 0.5))
    loss_cnt = int(n - win_cnt)

    if win_cnt < MIN_SIDE_COUNT or loss_cnt < MIN_SIDE_COUNT:
        return PurgedMetaModel(
            weights=[0.0] * n_feat,
            bias=0.0,
            means=[0.0] * n_feat,
            stds=[1.0] * n_feat,
            sample_count=n,
            win_count=win_cnt,
            loss_count=loss_cnt,
            avg_win_r=round(float(np.mean(net_rs[y > 0.5])), 4) if win_cnt > 0 else 0.0,
            avg_loss_r=round(float(np.mean(net_rs[y <= 0.5])), 4) if loss_cnt > 0 else 0.0,
            mae_p50_r=round(float(np.median(maes)), 3) if maes else 0.0,
            mfe_p50_r=round(float(np.median(mfes)), 3) if mfes else 0.0,
            oos_brier_score=1.0,
            status="UNCALIBRATED",
            trained_at=ref_now,
            provenance=provenance,
            oos_folds_evaluated=0,
        )

    def _fit_impute_scale(arr: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        v_mask = np.isfinite(arr)
        c_cnt = v_mask.sum(axis=0)
        c_sum = np.where(v_mask, arr, 0.0).sum(axis=0)
        f_means = np.where(c_cnt > 0, c_sum / np.maximum(c_cnt, 1), 0.0)
        imp_arr = np.where(v_mask, arr, f_means)
        f_stds = np.std(imp_arr, axis=0)
        f_stds = np.where(f_stds > 1e-6, f_stds, 1.0)
        # Clip extreme heavy-tail outliers (e.g. tod_rvol / delta_cvd_slope spikes) to [-5, +5] sigma
        return f_means, f_stds, np.clip((imp_arr - f_means) / f_stds, -5.0, 5.0)

    # Chronological Purged & Embargoed Walk-Forward OOS Brier Validation (per-fold imputation & scaling)
    splits = max(2, min(n_splits, n // 10))
    fold_size = n // splits
    oos_probs: list[float] = []
    oos_lin_probs: list[float] = []
    oos_targets: list[float] = []
    oos_folds_evaluated = 0
    use_gbdt = bool(n >= 80 and win_cnt >= 10 and loss_cnt >= 10)

    for f_idx in range(1, splits):
        val_start = f_idx * fold_size
        val_end = n if f_idx == splits - 1 else (f_idx + 1) * fold_size
        train_end = max(0, val_start - max(1, purge_bars + embargo_bars))
        if train_end < 12 or val_end <= val_start:
            continue
        y_tr = y[:train_end]
        if len(np.unique(y_tr)) < 2:
            continue
        means_f, stds_f, X_tr_norm = _fit_impute_scale(X_raw[:train_end])
        X_val_raw = X_raw[val_start:val_end]
        X_val_imp = np.where(np.isfinite(X_val_raw), X_val_raw, means_f)
        X_val_norm = (X_val_imp - means_f) / stds_f
        w_f, b_f = _fit_l2_logistic(X_tr_norm, y_tr)
        p_lin_val = _sigmoid(X_val_norm @ w_f + b_f)
        oos_lin_probs.extend([float(x) for x in p_lin_val])

        fold_gb_bundle = None
        if use_gbdt and train_end >= 50:
            means_ext_f, _, _ = _fit_impute_scale(X_ext_raw[:train_end])
            fold_gb_bundle = _fit_gbdt_isotonic_bundle(
                X_ext_raw[:train_end],
                y_tr,
                regimes_ordered[:train_end],
                means_ext_f,
                sample_weight=sw_all[:train_end] if sw_all is not None else None,
            )
        if fold_gb_bundle is not None:
            p_gb_val = [
                _score_gbdt_isotonic_bundle(
                    fold_gb_bundle, X_ext_raw[idx_v], regime=regimes_ordered[idx_v]
                )[0]
                for idx_v in range(val_start, val_end)
            ]
            oos_probs.extend(p_gb_val)
        else:
            oos_probs.extend([float(x) for x in p_lin_val])
        oos_targets.extend([float(x) for x in y[val_start:val_end]])
        oos_folds_evaluated += 1

    avg_win = float(np.mean(net_rs[y > 0.5]))
    avg_loss = float(np.mean(net_rs[y <= 0.5]))
    if oos_folds_evaluated < 1 or len(oos_probs) < 5:
        return PurgedMetaModel(
            weights=[0.0] * n_feat,
            bias=0.0,
            means=[0.0] * n_feat,
            stds=[1.0] * n_feat,
            sample_count=n,
            win_count=win_cnt,
            loss_count=loss_cnt,
            avg_win_r=round(avg_win, 4),
            avg_loss_r=round(avg_loss, 4),
            mae_p50_r=round(float(np.median(maes)), 3) if maes else 0.0,
            mfe_p50_r=round(float(np.median(mfes)), 3) if mfes else 0.0,
            oos_brier_score=1.0,
            status="UNCALIBRATED",
            trained_at=ref_now,
            provenance=provenance,
            oos_folds_evaluated=0,
        )

    oos_t_arr = np.array(oos_targets, dtype=float)
    brier = float(np.mean((np.array(oos_probs) - oos_t_arr) ** 2))
    lin_brier = (
        float(np.mean((np.array(oos_lin_probs) - oos_t_arr) ** 2)) if oos_lin_probs else brier
    )
    # Naive constant base-rate benchmark on identical OOS labels: p*(1-p).
    # A model with Brier >= base_rate_brier (BSS <= 0) has zero probability skill!
    oos_base_p = float(np.mean(oos_t_arr))
    base_rate_brier = float(np.mean((oos_base_p - oos_t_arr) ** 2))
    bss = (1.0 - (brier / base_rate_brier)) if base_rate_brier > 1e-6 else -1.0
    model_status = (
        "CALIBRATED"
        if (base_rate_brier > 1e-6 and brier < base_rate_brier)
        else "UNQUALIFIED_NO_EDGE"
    )
    if model_status != "CALIBRATED":
        logger.warning(
            "[MetaLabeler] OOS Brier %.4f >= constant base-rate Brier %.4f (BSS=%+.4f): "
            "marking model UNQUALIFIED_NO_EDGE.",
            brier,
            base_rate_brier,
            bss,
        )
    means, stds, X_norm = _fit_impute_scale(X_raw)
    w_full, b_full = _fit_l2_logistic(X_norm, y)

    full_gbdt_bundle = None
    model_family = "l2_logistic"
    conf_q_global = float(
        np.clip(
            np.quantile(np.abs(oos_t_arr - np.array(oos_probs)), 0.75) * 0.30,
            0.04,
            0.25,
        )
    )
    if use_gbdt and n >= 80:
        means_ext_full, _, _ = _fit_impute_scale(X_ext_raw)
        full_gbdt_bundle = _fit_gbdt_isotonic_bundle(
            X_ext_raw, y, regimes_ordered, means_ext_full, sample_weight=sw_all
        )
        if full_gbdt_bundle is not None:
            model_family = "gbdt_isotonic_conformal"
            conf_q_global = float(
                (full_gbdt_bundle.get("conformal_q_by_regime") or {}).get("GLOBAL", conf_q_global)
            )

    return PurgedMetaModel(
        weights=[round(float(v), 6) for v in w_full],
        bias=round(float(b_full), 6),
        means=[round(float(v), 6) for v in means],
        stds=[round(float(v), 6) for v in stds],
        sample_count=n,
        win_count=win_cnt,
        loss_count=loss_cnt,
        avg_win_r=round(avg_win, 4),
        avg_loss_r=round(avg_loss, 4),
        mae_p50_r=round(float(np.median(maes)), 3) if maes else 0.0,
        mfe_p50_r=round(float(np.median(mfes)), 3) if mfes else 0.0,
        oos_brier_score=round(brier, 4),
        status=model_status,
        trained_at=ref_now,
        provenance=provenance,
        oos_folds_evaluated=oos_folds_evaluated,
        model_family=model_family,
        linear_baseline_oos_brier=round(lin_brier, 4),
        base_rate_oos_brier=round(base_rate_brier, 4),
        brier_skill_score=round(bss, 4),
        conformal_q_global=round(conf_q_global, 4),
        gbdt_bundle=full_gbdt_bundle,
    )


def save_meta_model(model: PurgedMetaModel, path: Optional[Path] = None) -> Path:
    from engine.storage.atomic_json import atomic_write_json

    target = path or _default_meta_model_path()
    return atomic_write_json(target, model.to_dict(), indent=2)


def load_meta_model(path: Optional[Path] = None) -> Optional[PurgedMetaModel]:
    target = path or _default_meta_model_path()
    if not target.exists():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return PurgedMetaModel.from_dict(raw)
    except Exception as exc:
        logger.debug(f"[MetaLabeler] Failed loading meta model: {exc}")
        return None


def score_meta_label_and_kelly(
    features: dict[str, Any],
    *,
    model: Optional[PurgedMetaModel] = None,
    budget_lots: int = 1,
    sl_r_distance: float = 1.0,
    min_calibrated_prob: float = 0.48,
    now_dt: Optional[datetime] = None,
    require_reconciled_fills: bool = False,
) -> MetaLabelPrediction:
    """Evaluate calibrated P(Net Win), expected net R, MAE/MFE bounds & Half-Kelly 0-lot gate."""
    ref_now = (now_dt or datetime.now(IST)).isoformat()
    vec, coverage = extract_meta_feature_vector(features)
    active_model = model if model is not None else load_meta_model()
    model_prov = str(
        getattr(active_model, "provenance", "RESEARCH_ONLY_PURGED_WALK_FORWARD") or "RESEARCH_ONLY"
    )
    is_research = "RECONCILED_ACCOUNT_FILLS" not in model_prov.upper()

    if (
        active_model is None
        or active_model.status != "CALIBRATED"
        or active_model.sample_count < MIN_META_CALIBRATION_TRADES
        or active_model.win_count < MIN_SIDE_COUNT
        or active_model.loss_count < MIN_SIDE_COUNT
        or int(getattr(active_model, "oos_folds_evaluated", 0) or 0) < 1
        or (require_reconciled_fills and is_research)
    ):
        cnt = active_model.sample_count if active_model is not None else 0
        raw_st = (
            getattr(active_model, "status", "UNCALIBRATED")
            if active_model is not None
            else "UNCALIBRATED"
        )
        why = (
            f"RESEARCH_ONLY model ({model_prov}) blocked from live sizing without RECONCILED_ACCOUNT_FILLS."
            if (active_model is not None and require_reconciled_fills and is_research)
            else (
                f"UNQUALIFIED_NO_EDGE meta-model (OOS Brier {getattr(active_model, 'oos_brier_score', None)} >= base-rate "
                f"{getattr(active_model, 'base_rate_oos_brier', None)}, BSS={getattr(active_model, 'brier_skill_score', None)}): zero alpha bonus."
                if raw_st == "UNQUALIFIED_NO_EDGE"
                else f"UNCALIBRATED meta-model (samples={cnt} < {MIN_META_CALIBRATION_TRADES}, folds={getattr(active_model, 'oos_folds_evaluated', 0) if active_model else 0} or one-sided): zero alpha bonus."
            )
        )
        return MetaLabelPrediction(
            status=raw_st if raw_st == "UNQUALIFIED_NO_EDGE" else "UNCALIBRATED",
            calibrated_win_probability=None,
            expected_net_r=None,
            avg_win_r=None,
            avg_loss_r=None,
            mae_p50_r=None,
            mfe_p50_r=None,
            half_kelly_fraction=0.0,
            recommended_lots=0,
            cost_gate_passed=False,
            sample_count=cnt,
            oos_brier_score=None,
            feature_coverage=coverage,
            reason=why,
            as_of=ref_now,
            provenance=model_prov,
            is_research_only=is_research,
        )

    n_v = len(vec)

    def _align_arr(vals: Sequence[float], fill: float) -> np.ndarray:
        arr = np.array(vals, dtype=float)
        if len(arr) == n_v:
            return arr
        if len(arr) < n_v:
            return np.pad(arr, (0, n_v - len(arr)), mode="constant", constant_values=fill)
        return arr[:n_v]

    gb_bundle = getattr(active_model, "gbdt_bundle", None)
    reg_u = str(features.get("regime") or "GLOBAL").upper()
    aci_mult = _compute_aci_volatility_multiplier(features, regime=reg_u)
    if (
        getattr(active_model, "model_family", "l2_logistic") == "gbdt_isotonic_conformal"
        and isinstance(gb_bundle, dict)
        and "gb1" in gb_bundle
        and "gb2" in gb_bundle
    ):
        ext_vec = extract_extended_meta_feature_vector(features)
        prob, p_lo, p_hi = _score_gbdt_isotonic_bundle(
            gb_bundle, ext_vec, regime=reg_u, aci_multiplier=aci_mult
        )
        conf_unc = round(p_hi - p_lo, 4)
        prob_for_kelly = float(0.65 * prob + 0.35 * p_lo)
    else:
        means = _align_arr(active_model.means, 0.0)
        stds = _align_arr(active_model.stds, 1.0)
        weights = _align_arr(active_model.weights, 0.0)
        imp = np.where(np.isfinite(vec), vec, means)
        x_norm = (imp - means) / np.where(stds > 1e-6, stds, 1.0)
        raw_prob = float(_sigmoid(float(x_norm @ weights + active_model.bias)))
        prob = round(float(np.clip(raw_prob, 0.02, 0.98)), 4)
        band = compute_conformal_prediction_band(
            prob,
            float(getattr(active_model, "conformal_q_global", 0.14) or 0.14),
            features=features,
            regime=reg_u,
            avg_win_r=float(active_model.avg_win_r),
            avg_loss_r=float(active_model.avg_loss_r),
            enable_abstain=False,
        )
        p_lo = float(band["conformal_p_lower"])
        p_hi = float(band["conformal_p_upper"])
        conf_unc = float(band["conformal_uncertainty"])
        prob_for_kelly = prob

    avg_win = max(0.01, float(active_model.avg_win_r))
    avg_loss = max(0.01, abs(float(active_model.avg_loss_r)))
    b_payoff = avg_win / avg_loss
    exp_net_r = round(prob * avg_win - (1.0 - prob) * avg_loss, 4)
    is_gbdt_model = (
        getattr(active_model, "model_family", "l2_logistic") == "gbdt_isotonic_conformal"
    )
    band_eval = compute_conformal_prediction_band(
        prob,
        max(0.03, conf_unc * 0.5),
        features=features,
        regime=reg_u,
        avg_win_r=avg_win,
        avg_loss_r=avg_loss,
        enable_abstain=is_gbdt_model,
    )
    breakeven_wr = float(band_eval["breakeven_win_rate"])
    conformal_abstain = bool(is_gbdt_model and p_lo < (breakeven_wr - 0.04) and conf_unc >= 0.18)

    raw_kelly = ((prob_for_kelly * b_payoff) - (1.0 - prob_for_kelly)) / b_payoff
    half_kelly = round(max(0.0, min(0.25, 0.5 * raw_kelly)), 4)

    noise_trap = active_model.mae_p50_r > 0 and sl_r_distance < active_model.mae_p50_r * 0.65
    passed = bool(
        exp_net_r > 0.0
        and prob >= min_calibrated_prob
        and half_kelly > 0.0
        and not noise_trap
        and not conformal_abstain
    )

    if passed and budget_lots > 0:
        # Quarter/Half-Kelly scales down budget_lots cleanly; never invents a 1-lot floor if <= 0.
        # Full budget allocation requires half_kelly >= FULL_SIZE_HALF_KELLY_REF (10% equity risk equivalent).
        FULL_SIZE_HALF_KELLY_REF = 0.10
        scaled = int(math.floor(budget_lots * min(1.0, half_kelly / FULL_SIZE_HALF_KELLY_REF)))
        rec_lots = max(0, scaled)
        if rec_lots == 0:
            passed = False
    else:
        rec_lots = 0

    if not passed:
        if conformal_abstain:
            reason = f"CONFORMAL_ABSTAIN: uncertainty band [{p_lo:.1%}, {p_hi:.1%}] spans below breakeven ({breakeven_wr:.1%})."
        elif noise_trap:
            reason = f"0-lot noise gate: stop {sl_r_distance:.2f}R inside median MAE ({active_model.mae_p50_r:.2f}R)."
        elif exp_net_r <= 0.0 or half_kelly <= 0.0:
            reason = f"0-lot cost gate: net expectancy E={exp_net_r:+.3f}R <= 0 (P={prob:.2%})."
        else:
            reason = f"0-lot cost gate: P(Net Win)={prob:.2%} < floor {min_calibrated_prob:.2%}."
    else:
        reason = f"Calibrated Half-Kelly {half_kelly:.2%} -> {rec_lots} lot(s) (P={prob:.2%} [{p_lo:.1%}..{p_hi:.1%}], E={exp_net_r:+.3f}R)."

    return MetaLabelPrediction(
        status="CALIBRATED",
        calibrated_win_probability=prob,
        expected_net_r=exp_net_r,
        avg_win_r=round(avg_win, 4),
        avg_loss_r=round(-avg_loss, 4),
        mae_p50_r=active_model.mae_p50_r,
        mfe_p50_r=active_model.mfe_p50_r,
        half_kelly_fraction=half_kelly,
        recommended_lots=rec_lots,
        cost_gate_passed=passed,
        sample_count=active_model.sample_count,
        oos_brier_score=active_model.oos_brier_score,
        feature_coverage=coverage,
        reason=reason,
        as_of=ref_now,
        provenance=model_prov,
        is_research_only=is_research,
        conformal_p_lower=p_lo,
        conformal_p_upper=p_hi,
        conformal_uncertainty=conf_unc,
        abstain_recommended=conformal_abstain,
    )


class StageTelemetryStore:
    """Separates point-in-time Forward-Path Staging Observations from Account-Scoped Broker Fills."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._records: list[dict[str, Any]] = []

    def _file_path(self) -> Path:
        return self._path or _default_telemetry_path()

    def record_stage_event(
        self,
        *,
        alert_id: str,
        symbol: str,
        stage: str,
        features: dict[str, Any],
        provenance_class: str = "FORWARD_PATH_OBSERVATION",
        armed_at: Optional[str] = None,
        triggered_at: Optional[str] = None,
        spot_at_event: Optional[float] = None,
        target_level: Optional[float] = None,
        stop_loss: Optional[float] = None,
        reason_code: Optional[str] = None,
        as_of: Optional[str] = None,
    ) -> dict[str, Any]:
        """Append immutable point-in-time feature & attribution snapshot cleanly."""
        if provenance_class not in ("FORWARD_PATH_OBSERVATION", "BROKER_RECONCILED_FILL"):
            raise ValueError(f"Unsupported provenance_class: {provenance_class}")

        lead_time_sec: Optional[float] = None
        if armed_at and triggered_at:
            try:
                t_a = datetime.fromisoformat(armed_at)
                t_t = datetime.fromisoformat(triggered_at)
                lead_time_sec = round(max(0.0, (t_t - t_a).total_seconds()), 2)
            except ValueError:
                lead_time_sec = None

        capturable_pct: Optional[float] = None
        if spot_at_event and target_level and spot_at_event > 0:
            capturable_pct = round(abs(target_level - spot_at_event) / spot_at_event * 100.0, 2)

        entry = {
            "timestamp": as_of or datetime.now(IST).isoformat(),
            "alert_id": str(alert_id),
            "symbol": str(symbol).upper(),
            "stage": str(stage).upper(),
            "provenance_class": provenance_class,
            "is_verified_broker_fill": provenance_class == "BROKER_RECONCILED_FILL",
            "lead_time_sec": lead_time_sec,
            "capturable_move_pct": capturable_pct,
            "spot_at_event": spot_at_event,
            "target_level": target_level,
            "stop_loss": stop_loss,
            "reason_code": reason_code,
            "features": dict(features),
        }
        with self._lock:
            self._records.append(entry)
            if len(self._records) > 2000:
                self._records = self._records[-1500:]
            fp = self._file_path()
            fp.parent.mkdir(parents=True, exist_ok=True)
            with open(fp, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        return entry

    def summary(self) -> dict[str, Any]:
        with self._lock:
            rows = list(self._records)
        if not rows and self._file_path().exists():
            try:
                lines = self._file_path().read_text(encoding="utf-8").splitlines()[-500:]
                rows = [json.loads(ln) for ln in lines if ln.strip()]
            except Exception:
                rows = []

        fwd = [r for r in rows if r.get("provenance_class") == "FORWARD_PATH_OBSERVATION"]
        fills = [r for r in rows if r.get("provenance_class") == "BROKER_RECONCILED_FILL"]
        leads = [r["lead_time_sec"] for r in rows if r.get("lead_time_sec") is not None]
        return {
            "total_events": len(rows),
            "forward_path_observations": len(fwd),
            "reconciled_broker_fills": len(fills),
            "avg_lead_time_sec": round(sum(leads) / len(leads), 2) if leads else None,
            "by_stage": {
                st: sum(1 for r in rows if r.get("stage") == st)
                for st in sorted({str(r.get("stage") or "UNKNOWN") for r in rows})
            },
        }


def is_meta_model_skill_qualified(
    model: Optional[PurgedMetaModel],
    *,
    min_bss: float = 0.0,
) -> tuple[bool, str]:
    """Return (qualified, reason) verifying the model beats the naive constant base-rate Brier score."""
    if model is None or model.status != "CALIBRATED":
        return False, "Meta-model missing or UNCALIBRATED"
    if (
        model.sample_count < MIN_META_CALIBRATION_TRADES
        or model.win_count < MIN_SIDE_COUNT
        or model.loss_count < MIN_SIDE_COUNT
        or int(getattr(model, "oos_folds_evaluated", 0) or 0) < 1
    ):
        return False, f"Insufficient OOS samples/folds (n={model.sample_count})"
    total = model.win_count + model.loss_count
    win_p = model.win_count / float(max(1, total))
    base_brier = win_p * (1.0 - win_p)
    brier = float(model.oos_brier_score)
    if not math.isfinite(brier) or base_brier <= 0:
        return False, "Invalid Brier score"
    bss = 1.0 - (brier / base_brier)
    if bss <= float(min_bss):
        return (
            False,
            f"Negative/zero Brier skill vs constant base rate (Brier={brier:.4f} >= {base_brier:.4f}, BSS={bss:+.4f})",
        )
    return True, f"Skill-qualified (Brier={brier:.4f} < {base_brier:.4f}, BSS={bss:+.4f})"


def evaluate_meta_promotion_gate(
    model: Optional[PurgedMetaModel] = None,
    *,
    min_expectancy_r: float = 0.15,
    max_brier: float = 0.20,
) -> tuple[bool, str]:
    """Verify strict OOS quality hurdle before promoting a meta-model/family beyond shadow."""
    m = model if model is not None else load_meta_model()
    if m is None or m.status != "CALIBRATED":
        return False, "Meta-model is UNCALIBRATED"
    if (
        m.sample_count < MIN_META_CALIBRATION_TRADES
        or int(getattr(m, "oos_folds_evaluated", 0) or 0) < 1
    ):
        return False, f"Insufficient OOS samples/folds ({m.sample_count})"
    if float(m.oos_brier_score) >= max_brier:
        return False, f"OOS Brier {m.oos_brier_score:.4f} >= threshold {max_brier:.2f}"
    total = max(1, m.win_count + m.loss_count)
    win_p = m.win_count / float(total)
    # Require strictly positive Brier Skill Score vs naive constant base-rate predictor p*(1-p)
    baseline_brier = win_p * (1.0 - win_p)
    if baseline_brier > 0 and float(m.oos_brier_score) >= baseline_brier:
        return (
            False,
            f"Negative/zero Brier Skill Score: OOS Brier {m.oos_brier_score:.4f} >= constant baseline {baseline_brier:.4f}",
        )
    exp_r = (win_p * float(m.avg_win_r)) - ((1.0 - win_p) * abs(float(m.avg_loss_r)))
    if exp_r <= min_expectancy_r:
        return False, f"Expected net R {exp_r:+.3f}R <= threshold +{min_expectancy_r:.2f}R"
    bss = 1.0 - (float(m.oos_brier_score) / baseline_brier) if baseline_brier > 0 else 0.0
    return (
        True,
        f"Meta promotion cleared (E={exp_r:+.3f}R, Brier={m.oos_brier_score:.4f}, BSS={bss:+.3f})",
    )


stage_telemetry_store = StageTelemetryStore()
