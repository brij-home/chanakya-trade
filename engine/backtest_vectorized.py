"""
engine/backtest_vectorized.py
──────────────────────────────
Backward-compatible facade delegating to ``engine/replay/vectorized.py`` (Polars + DuckDB).
"""

from __future__ import annotations

from analysis.technical import rsi_array
from engine.replay.vectorized import (
    _STRATEGY_MAP,
    _calc_cagr,
    _calc_max_drawdown,
    _calc_sharpe,
    _fetch_ohlcv,
    _normalize_lake_df,
    _signals_bollinger,
    _signals_ma_cross,
    _signals_macd,
    _signals_rsi,
    run_vectorized_backtest,
    vectorized_backtest,
)

__all__ = [
    "_STRATEGY_MAP",
    "_calc_cagr",
    "_calc_max_drawdown",
    "_calc_sharpe",
    "_fetch_ohlcv",
    "_normalize_lake_df",
    "_signals_bollinger",
    "_signals_ma_cross",
    "_signals_macd",
    "_signals_rsi",
    "rsi_array",
    "run_vectorized_backtest",
    "vectorized_backtest",
]
