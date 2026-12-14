"""
engine/options_replay.py
────────────────────────
Backward-compatible facade delegating to ``engine/replay/options_*.py`` (Stage 3C).
Preserves all public functions, staged ablation, triple-barrier evaluator & ``atr_array`` SSOT.
"""

from __future__ import annotations

from analysis.technical import atr_array
from engine.replay.options_ablation import (
    _compute_causal_rvol_array,
    _compute_option_cost_be_price,
    evaluate_option_greek_barrier_outcomes,
    run_detector_ablation_comparison,
    run_staged_detector_ablation,
)
from engine.replay.options_event_replay import (
    _chain_leg_quote,
    _side_quote_map,
    build_option_chain_snapshots,
    evaluate_option_chain_payoffs,
    load_warehouse_option_chain_snapshots_batch,
    replay_bars_through_bus,
    replay_option_chain_through_bus,
)
from engine.replay.options_triple_barrier import (
    combinatorial_purged_cv_pbo,
    evaluate_triple_barrier_outcomes,
    is_canonical_option_contract_symbol,
    load_expired_option_bars,
    load_warehouse_option_bars,
    load_warehouse_option_bars_batch,
    purged_walk_forward_score,
)

__all__ = [
    "_chain_leg_quote",
    "_compute_causal_rvol_array",
    "_compute_option_cost_be_price",
    "_side_quote_map",
    "atr_array",
    "build_option_chain_snapshots",
    "combinatorial_purged_cv_pbo",
    "evaluate_option_chain_payoffs",
    "evaluate_option_greek_barrier_outcomes",
    "evaluate_triple_barrier_outcomes",
    "is_canonical_option_contract_symbol",
    "load_expired_option_bars",
    "load_warehouse_option_bars",
    "load_warehouse_option_bars_batch",
    "load_warehouse_option_chain_snapshots_batch",
    "purged_walk_forward_score",
    "replay_bars_through_bus",
    "replay_option_chain_through_bus",
    "run_detector_ablation_comparison",
    "run_staged_detector_ablation",
]
