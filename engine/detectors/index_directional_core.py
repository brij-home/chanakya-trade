"""
engine/detectors/index_directional_core.py
──────────────────────────────────────────
Compatibility facade re-exporting bidirectional index setup gates, chain/Greeks
helpers, and risk/stop calculators from modular `<750L` submodules.
"""

from __future__ import annotations

from market.ohlcv_utils import isolate_session_bars  # noqa: F401
from engine.detectors.index_directional_gates import (  # noqa: F401
    Direction,
    check_constituent_lead_alignment,
    check_cross_index_divergence_guard,
    check_effective_option_entry_cutoff,
    check_futures_basis_directional_gate,
    check_opening_stabilization_gate,
    check_tbt_obi_directional_gate,
    confirm_1m_close_for_breakout_ignition,
    get_cached_screener_alignment,
    isolate_and_validate_today_5m_ohlcv,
)
from engine.detectors.index_directional_chain import (  # noqa: F401
    _prefer_1m_ltf_bars,
    _safe_contract_spread_pct,
    compute_index_contract_precision_adjustment,
    prepare_directional_index_chain,
    refine_index_fractal_entry,
    resolve_contract_greeks_and_dte,
    resolve_index_session_open_price,
    score_index_option_contract_quality,
)
from engine.detectors.index_directional_risk import (  # noqa: F401
    audit_directional_option_liquidity_and_friction,
    build_delta_translated_spot_trigger,
    compute_coherent_option_risk,
    compute_synthetic_spot_anchored_stop,
    dampen_choppy_directional_confidence,
    evaluate_institutional_flow_confluence,
)

__all__ = [
    "Direction",
    "isolate_session_bars",
    "check_opening_stabilization_gate",
    "check_constituent_lead_alignment",
    "check_effective_option_entry_cutoff",
    "isolate_and_validate_today_5m_ohlcv",
    "check_tbt_obi_directional_gate",
    "check_futures_basis_directional_gate",
    "confirm_1m_close_for_breakout_ignition",
    "check_cross_index_divergence_guard",
    "get_cached_screener_alignment",
    "prepare_directional_index_chain",
    "_safe_contract_spread_pct",
    "compute_index_contract_precision_adjustment",
    "score_index_option_contract_quality",
    "resolve_contract_greeks_and_dte",
    "_prefer_1m_ltf_bars",
    "refine_index_fractal_entry",
    "resolve_index_session_open_price",
    "compute_coherent_option_risk",
    "build_delta_translated_spot_trigger",
    "evaluate_institutional_flow_confluence",
    "dampen_choppy_directional_confidence",
    "audit_directional_option_liquidity_and_friction",
    "compute_synthetic_spot_anchored_stop",
]
