"""
Detector modules for ChanakyaTrade automated alert engine.
"""

from __future__ import annotations

from engine.detectors.circuit import detect_circuit_proximity
from engine.detectors.commodity import detect_commodity_breakouts
from engine.detectors.crypto import detect_crypto_signals, detect_single_crypto_symbol
from engine.detectors.currency import detect_currency_breakouts
from engine.detectors.gamma_blast import detect_gamma_blast
from engine.detectors.index_call_setup import detect_index_call_setup
from engine.detectors.index_put_setup import detect_index_put_setup
from engine.detectors.index_micro_scalp import detect_index_micro_scalp, detect_fno_micro_scalp
from engine.detectors.index_positional import detect_index_positional_setup
from engine.detectors.smt_sweep import detect_smt_sweep
from engine.detectors.intraday_spark import detect_intraday_mover_sparks
from engine.detectors.multibagger import detect_multibagger_breakouts, get_multibagger_universe
from engine.detectors.opening_drive import detect_opening_drive
from engine.detectors.afternoon_thrust import detect_afternoon_thrust
from engine.detectors.options_momentum import detect_options_momentum_breakouts
from engine.detectors.orb import detect_opening_range_breakout
from engine.detectors.order_flow import detect_order_flow_divergence, OrderFlowDivergenceDetector
from engine.detectors.pattern_coiling import detect_learned_pattern_coiling
from engine.detectors.pre_inflection_dryup import detect_pre_inflection_dryup
from engine.detectors.preopen_bias import detect_preopen_bias, detect_preopen_stock_catalyst
from engine.detectors.squeeze_breakout import detect_squeeze_breakout
from engine.detectors.smc_orderblock_retest import detect_smc_orderblock_retest
from engine.detectors.defined_risk_neutral import detect_defined_risk_neutral
from engine.detectors.pairs_arbitrage import detect_pairs_arbitrage
from engine.detectors.turtle_soup import detect_turtle_soup_sweep
from engine.detectors.liquidity_sweep import detect_predator_liquidity_sweep
from engine.detectors.swing_inflection import detect_swing_inflection_setups
from engine.detectors.order_book_thrust import detect_order_book_thrust, OrderBookThrustDetector
from engine.detectors.gamma_unpin_squeezer import (
    detect_0dte_gamma_unpin,
    GammaUnpinSqueezerDetector,
)
from engine.detectors.trend_day_continuation import detect_trend_day_pullback
from engine.detectors.initial_balance import detect_initial_balance_setups
from engine.detectors.liquidity_inversion import detect_liquidity_inversion
from engine.detectors.breakout_retest import detect_breakout_retest_setups
from engine.detectors.institutional_reversal import detect_institutional_reversals
from engine.detectors.tournament_winners import (
    detect_game_theory_trap_fade,
    detect_vwap_pullback,
)
from engine.detectors.chart_pattern_detector import detect_chart_pattern_setups
from engine.detectors.strat_scalper import detect_strat_scalp_setups
from engine.detectors.darvas_box import detect_darvas_box_setups, DarvasBoxDetector
from engine.detectors.mtf_ote_stoch_scalp import (
    detect_mtf_ote_stoch_scalps,
    MTFOTEStochScalpDetector,
)

from engine.detection_context import (
    BaseDetector,
    DetectionContext,
    DetectorRegistry,
    FunctionalDetectorAdapter,
    build_detection_context,
    detector_registry,
)

__all__ = [
    "BaseDetector",
    "DetectionContext",
    "DetectorRegistry",
    "FunctionalDetectorAdapter",
    "build_detection_context",
    "detector_registry",
    "detect_trend_day_pullback",
    "detect_initial_balance_setups",
    "detect_gamma_blast",
    "detect_index_call_setup",
    "detect_index_put_setup",
    "detect_index_micro_scalp",
    "detect_index_positional_setup",
    "detect_fno_micro_scalp",
    "detect_smt_sweep",
    "detect_opening_drive",
    "detect_afternoon_thrust",
    "detect_preopen_bias",
    "detect_preopen_stock_catalyst",
    "detect_squeeze_breakout",
    "detect_circuit_proximity",
    "detect_learned_pattern_coiling",
    "detect_pre_inflection_dryup",
    "detect_opening_range_breakout",
    "detect_options_momentum_breakouts",
    "detect_commodity_breakouts",
    "detect_currency_breakouts",
    "detect_crypto_signals",
    "detect_single_crypto_symbol",
    "detect_intraday_mover_sparks",
    "detect_multibagger_breakouts",
    "get_multibagger_universe",
    "detect_order_flow_divergence",
    "OrderFlowDivergenceDetector",
    "detect_smc_orderblock_retest",
    "detect_defined_risk_neutral",
    "detect_pairs_arbitrage",
    "detect_turtle_soup_sweep",
    "detect_predator_liquidity_sweep",
    "detect_swing_inflection_setups",
    "detect_order_book_thrust",
    "OrderBookThrustDetector",
    "detect_0dte_gamma_unpin",
    "GammaUnpinSqueezerDetector",
    "detect_liquidity_inversion",
    "detect_breakout_retest_setups",
    "detect_institutional_reversals",
    "detect_vwap_pullback",
    "detect_game_theory_trap_fade",
    "detect_chart_pattern_setups",
    "detect_strat_scalp_setups",
    "detect_darvas_box_setups",
    "DarvasBoxDetector",
    "detect_mtf_ote_stoch_scalps",
    "MTFOTEStochScalpDetector",
]
