"""
engine/replay/__init__.py
────────────────────────
Unified DuckDB/Polars & Event-Driven Replay Package (Stage 3C).
"""

from __future__ import annotations

from engine.replay.options_triple_barrier import (
    combinatorial_purged_cv_pbo,
    evaluate_triple_barrier_outcomes,
    purged_walk_forward_score,
)
from engine.replay.vectorized import run_vectorized_backtest, vectorized_backtest

__all__ = [
    "combinatorial_purged_cv_pbo",
    "evaluate_triple_barrier_outcomes",
    "purged_walk_forward_score",
    "run_vectorized_backtest",
    "vectorized_backtest",
]
