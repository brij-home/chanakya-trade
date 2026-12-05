"""
alpha/
──────
Phase 3 Multi-Sleeve Quantitative Alpha Factory:
- `regime_hmm`: Causal Markov-smoothed Gaussian Mixture market regime classifier
- `vrp`: Volatility Risk Premium F&O option sleeve (strictly defined-risk options)
- `dispersion`: Index vs Constituent dispersion sleeve (CAS-frozen cash protection)
- `pairs_kalman`: Causal state-space Kalman hedge-ratio pairs + Engle-Granger ADF
- `meta_model`: LightGBM purged walk-forward meta-labeler & Half-Kelly 0-lot cost gate
"""

from alpha.dispersion import DispersionSleeveSignal, evaluate_dispersion_sleeve
from alpha.meta_model import (
    LGBMPurgedMetaArtifact,
    LGBMScoreResult,
    score_sleeve_with_lgbm,
    synthesize_alpha_sleeves,
    train_lgbm_purged_meta_model,
)
from alpha.pairs_kalman import KalmanPairResult, evaluate_kalman_pair, run_kalman_hedge_filter
from alpha.regime_hmm import CausalMarkovRegimeModel, RegimeStateSnapshot, extract_regime_features
from alpha.vrp import VRPSleeveSignal, evaluate_vrp_sleeve

__all__ = [
    "CausalMarkovRegimeModel",
    "DispersionSleeveSignal",
    "KalmanPairResult",
    "LGBMPurgedMetaArtifact",
    "LGBMScoreResult",
    "RegimeStateSnapshot",
    "VRPSleeveSignal",
    "evaluate_dispersion_sleeve",
    "evaluate_kalman_pair",
    "evaluate_vrp_sleeve",
    "extract_regime_features",
    "run_kalman_hedge_filter",
    "score_sleeve_with_lgbm",
    "synthesize_alpha_sleeves",
    "train_lgbm_purged_meta_model",
]
