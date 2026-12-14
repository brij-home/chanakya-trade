"""
engine/backtest.py
──────────────────
Backward-compatible facade delegating to ``engine/replay/equity_*.py`` (Stage 3C).
Preserves all legacy imports, classes, and ``normalize_ohlcv_df`` SSOT marker.
"""

from __future__ import annotations

from market.ohlcv_utils import normalize_ohlcv_df

from engine.replay.equity_backtester import Backtester
from engine.replay.equity_models import (
    BacktestResult,
    DatasetManifest,
    Trade,
    _coerce_naive_ts,
    _fetch_backtest_ohlcv,
    generate_dataset_manifest,
)
from engine.replay.equity_strategies import (
    STRATEGIES,
    BollingerStrategy,
    DonchianStrategy,
    DualMomentumStrategy,
    HeikinAshiStrategy,
    InsideBarStrategy,
    KeltnerStrategy,
    MACDStrategy,
    MACrossStrategy,
    MTFOTEStochStrategy,
    ParabolicSARStrategy,
    RSIStrategy,
    SMCStrategy,
    SMTSweepStrategy,
    Strategy,
    SupertrendStrategy,
    TurtleSoupStrategy,
    ZScoreStrategy,
)
from engine.replay.equity_walkforward import (
    MultiBacktester,
    MultiBacktestResult,
    PairTrade,
    TradeLeg,
    WalkForwardResult,
    run_backtest,
    walk_forward_test,
)

__all__ = [
    "BacktestResult",
    "Backtester",
    "BollingerStrategy",
    "DatasetManifest",
    "DonchianStrategy",
    "DualMomentumStrategy",
    "HeikinAshiStrategy",
    "InsideBarStrategy",
    "KeltnerStrategy",
    "MACDStrategy",
    "MACrossStrategy",
    "MTFOTEStochStrategy",
    "MultiBacktestResult",
    "MultiBacktester",
    "PairTrade",
    "ParabolicSARStrategy",
    "RSIStrategy",
    "SMCStrategy",
    "SMTSweepStrategy",
    "STRATEGIES",
    "Strategy",
    "SupertrendStrategy",
    "Trade",
    "TradeLeg",
    "TurtleSoupStrategy",
    "WalkForwardResult",
    "ZScoreStrategy",
    "_coerce_naive_ts",
    "_fetch_backtest_ohlcv",
    "generate_dataset_manifest",
    "normalize_ohlcv_df",
    "run_backtest",
    "walk_forward_test",
]
