"""
engine/options_backtest.py
──────────────────────────
Backward-compatible facade delegating to ``engine/replay/options_bs|strategies|simulator.py``.
"""

from __future__ import annotations

from config.constants import RISK_FREE_RATE
from engine.replay.options_bs import (
    _eff_dte,
    bs_all_greeks,
    bs_charm,
    bs_delta,
    bs_gamma,
    bs_iv,
    bs_premium,
    bs_theta,
    bs_vanna,
    bs_vega,
    vectorized_bs_premium_grid,
)
from engine.replay.options_simulator import (
    OPTIONS_STRATEGIES,
    OptionsBacktester,
    run_options_backtest,
)
from engine.replay.options_strategies import (
    CoveredCallStrategy,
    IronCondorStrategy,
    OptionsBacktestResult,
    OptionsLeg,
    OptionsStrategy,
    OptionsTrade,
    ProtectivePutStrategy,
    ShortStraddleStrategy,
    ShortStrangleStrategy,
    StraddleStrategy,
    _get_expiries,
    _get_weekly_expiries,
    _nearest_expiry,
    _round_strike,
)
from market.instruments import STANDARD_LOT_SIZES

LOT_SIZES = STANDARD_LOT_SIZES

__all__ = [
    "CoveredCallStrategy",
    "IronCondorStrategy",
    "LOT_SIZES",
    "OPTIONS_STRATEGIES",
    "OptionsBacktestResult",
    "OptionsBacktester",
    "OptionsLeg",
    "OptionsStrategy",
    "OptionsTrade",
    "ProtectivePutStrategy",
    "RISK_FREE_RATE",
    "ShortStraddleStrategy",
    "ShortStrangleStrategy",
    "StraddleStrategy",
    "_eff_dte",
    "_get_expiries",
    "_get_weekly_expiries",
    "_nearest_expiry",
    "_round_strike",
    "bs_all_greeks",
    "bs_charm",
    "bs_delta",
    "bs_gamma",
    "bs_iv",
    "bs_premium",
    "bs_theta",
    "bs_vanna",
    "bs_vega",
    "run_options_backtest",
    "vectorized_bs_premium_grid",
]
