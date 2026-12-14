"""
alpha/regime_hmm.py
───────────────────
Phase 3 Causal Markov-Smoothed Gaussian Mixture Regime Classifier.

Uses already-installed `scipy`, `numpy`, and `sklearn.mixture.GaussianMixture`
(never requiring `hmmlearn`) with strict causal forward Chapman-Kolmogorov
filtering (`P(s_t | x_{1:t})`) so zero future information leaks backward.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import numpy as np
import pandas as pd
from sklearn.mixture import GaussianMixture

CANONICAL_REGIME_LABELS: tuple[str, ...] = (
    "BALANCED_CHOP",
    "TREND_EXPANSION",
    "VOLATILITY_EXPANSION_EXPIRY",
    "MACRO_SHOCK",
)


@dataclass(frozen=True)
class RegimeStateSnapshot:
    regime: str
    confidence: float
    posteriors: dict[str, float]
    realized_vol_20d: float
    trend_strength: float
    range_compression: float
    status: str = "CALIBRATED"


def extract_regime_features(df: pd.DataFrame) -> pd.DataFrame:
    """Extract strictly causal regime feature matrix from OHLCV DataFrame (zero bfill)."""
    if df is None or len(df) < 25:
        raise ValueError("Need at least 25 bars for causal regime feature extraction.")
    cols = {str(c).lower(): c for c in df.columns}
    close = pd.to_numeric(df[cols["close"]], errors="coerce").astype(float)
    high = pd.to_numeric(df[cols.get("high", cols["close"])], errors="coerce").astype(float)
    low = pd.to_numeric(df[cols.get("low", cols["close"])], errors="coerce").astype(float)

    log_ret = np.log(close / close.shift(1)).replace([np.inf, -np.inf], np.nan)
    rv_20 = log_ret.rolling(20, min_periods=10).std() * np.sqrt(252.0) * 100.0
    ret_5 = close.pct_change(5) * 100.0
    trend_ratio = (ret_5.abs() / rv_20.clip(lower=1.0)).clip(0.0, 5.0)
    bar_range = ((high - low) / close.clip(lower=1e-6)) * 100.0
    range_ratio = (
        bar_range.rolling(5, min_periods=3).mean()
        / bar_range.rolling(20, min_periods=10).mean().clip(lower=1e-4)
    ).clip(0.2, 4.0)

    feat = pd.DataFrame(
        {
            "ret_5": ret_5,
            "rv_20": rv_20,
            "trend_ratio": trend_ratio,
            "range_ratio": range_ratio,
        },
        index=df.index,
    ).dropna()
    return feat


class CausalMarkovRegimeModel:
    """
    4-state Gaussian Mixture + empirical Markov forward-filter classifier.

    Fits GMM emission densities on a historical training slice `X[:fit_end]`
    and evaluates regime probabilities sequentially (`t = 0 .. N-1`) using
    strictly past/current observations (zero backward smoothing leakage).
    """

    def __init__(
        self,
        *,
        n_states: int = 4,
        transition_stickiness: float = 0.88,
        random_state: int = 42,
    ) -> None:
        self.n_states = max(2, min(4, int(n_states)))
        self.stickiness = float(np.clip(transition_stickiness, 0.50, 0.98))
        self.random_state = int(random_state)
        self._gmm: Optional[GaussianMixture] = None
        self._feat_mean: Optional[np.ndarray] = None
        self._feat_std: Optional[np.ndarray] = None
        self._state_to_label: dict[int, str] = {}
        self._transition_mat: Optional[np.ndarray] = None
        self._initial_prior: Optional[np.ndarray] = None

    def fit(self, df: pd.DataFrame) -> "CausalMarkovRegimeModel":
        feat_df = extract_regime_features(df)
        if len(feat_df) < max(20, self.n_states * 5):
            raise ValueError("Insufficient valid feature rows to fit CausalMarkovRegimeModel.")
        X = feat_df.to_numpy(dtype=np.float64)
        self._feat_mean = np.mean(X, axis=0)
        self._feat_std = np.where(np.std(X, axis=0) > 1e-6, np.std(X, axis=0), 1.0)
        X_norm = (X - self._feat_mean) / self._feat_std

        gmm = GaussianMixture(
            n_components=self.n_states,
            covariance_type="diag",
            reg_covar=1e-4,
            max_iter=200,
            random_state=self.random_state,
        )
        gmm.fit(X_norm)
        self._gmm = gmm

        # Assign interpretable canonical regime names deterministically from unscaled cluster centroids
        centroids_raw = gmm.means_ * self._feat_std + self._feat_mean
        # Order clusters primarily by realized vol (`rv_20` col=1) then trend (`trend_ratio` col=2)
        rv_order = np.argsort(centroids_raw[:, 1])  # ascending volatility
        label_map: dict[int, str] = {}
        if self.n_states == 4:
            # Lowest vol: CHOP or TREND depending on trend_ratio; highest vol: MACRO_SHOCK
            c_low = int(rv_order[0])
            c_mid1 = int(rv_order[1])
            c_mid2 = int(rv_order[2])
            c_high = int(rv_order[3])
            label_map[c_high] = "MACRO_SHOCK"
            if centroids_raw[c_mid1, 2] >= centroids_raw[c_low, 2]:
                label_map[c_low] = "BALANCED_CHOP"
                label_map[c_mid1] = "TREND_EXPANSION"
            else:
                label_map[c_mid1] = "BALANCED_CHOP"
                label_map[c_low] = "TREND_EXPANSION"
            label_map[c_mid2] = "VOLATILITY_EXPANSION_EXPIRY"
        else:
            for rank, comp_id in enumerate(rv_order):
                label_map[int(comp_id)] = CANONICAL_REGIME_LABELS[rank]
        self._state_to_label = label_map

        # Estimate empirical Markov transition matrix blended with prior stickiness
        raw_labels = gmm.predict(X_norm)
        counts = np.ones((self.n_states, self.n_states), dtype=np.float64) * 0.5
        for prev_s, nxt_s in zip(raw_labels[:-1], raw_labels[1:]):
            counts[int(prev_s), int(nxt_s)] += 1.0
        emp_t = counts / counts.sum(axis=1, keepdims=True)
        sticky = np.full(
            (self.n_states, self.n_states),
            (1.0 - self.stickiness) / max(1, self.n_states - 1),
            dtype=np.float64,
        )
        np.fill_diagonal(sticky, self.stickiness)
        self._transition_mat = 0.5 * emp_t + 0.5 * sticky
        self._transition_mat /= self._transition_mat.sum(axis=1, keepdims=True)
        self._initial_prior = np.bincount(raw_labels, minlength=self.n_states).astype(np.float64)
        self._initial_prior = np.maximum(self._initial_prior, 1.0)
        self._initial_prior /= self._initial_prior.sum()
        return self

    def predict_filter_series(self, df: pd.DataFrame) -> pd.DataFrame:
        """Causal forward filter P(s_t | y_{1:t}) row-by-row (zero lookahead)."""
        if self._gmm is None or self._feat_mean is None or self._feat_std is None:
            raise RuntimeError("CausalMarkovRegimeModel must be fitted first.")
        feat_df = extract_regime_features(df)
        X = feat_df.to_numpy(dtype=np.float64)
        X_norm = (X - self._feat_mean) / self._feat_std
        # Compute point-wise GMM emission probabilities cleanly without future smoothing
        emissions = np.maximum(self._gmm.predict_proba(X_norm), 1e-12)
        emissions /= np.maximum(emissions.sum(axis=1, keepdims=True), 1e-12)

        assert self._initial_prior is not None and self._transition_mat is not None
        belief = self._initial_prior.copy()
        rows: list[dict[str, Any]] = []
        for idx_t in range(len(emissions)):
            if idx_t > 0:
                belief = belief @ self._transition_mat
            belief = belief * emissions[idx_t]
            b_sum = float(belief.sum())
            if b_sum <= 1e-12:
                belief = np.full(self.n_states, 1.0 / self.n_states)
            else:
                belief = belief / b_sum

            best_comp = int(np.argmax(belief))
            post_by_label: dict[str, float] = {}
            for comp_id in range(self.n_states):
                lbl = self._state_to_label.get(comp_id, f"STATE_{comp_id}")
                post_by_label[lbl] = round(float(belief[comp_id]), 4)
            rows.append(
                {
                    "ts": feat_df.index[idx_t],
                    "regime": self._state_to_label.get(best_comp, "BALANCED_CHOP"),
                    "confidence": round(float(belief[best_comp]), 4),
                    "rv_20": round(float(feat_df.iloc[idx_t]["rv_20"]), 3),
                    "trend_ratio": round(float(feat_df.iloc[idx_t]["trend_ratio"]), 3),
                    "range_ratio": round(float(feat_df.iloc[idx_t]["range_ratio"]), 3),
                    "posteriors": post_by_label,
                }
            )
        return pd.DataFrame(rows).set_index("ts")

    def classify_latest(self, df: pd.DataFrame) -> RegimeStateSnapshot:
        filtered = self.predict_filter_series(df)
        last = filtered.iloc[-1]
        return RegimeStateSnapshot(
            regime=str(last["regime"]),
            confidence=float(last["confidence"]),
            posteriors=dict(last["posteriors"]),
            realized_vol_20d=float(last["rv_20"]),
            trend_strength=float(last["trend_ratio"]),
            range_compression=float(last["range_ratio"]),
            status="CALIBRATED",
        )
