"""
engine/detectors/index_directional.py
─────────────────────────────────────
Unified Parameterized Bidirectional Index Options Setup Detector (`BULLISH` CE / `BEARISH` PE).

Consolidates `index_call_setup.py` + `index_put_setup.py` onto `DirectionSpec` and six `<750L`
stage modules (`pre_gates` -> `regime_and_barriers` -> `patterns_reversal` -> `patterns_breakout`
-> `select_and_risk` -> `spread_and_emit`), resolving CVD-escape and gap-day/weekly symmetries
while keeping every exported setup helper intact.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from config.constants import FNO_INDEX_ROOTS
from engine.alert_identity import canonical_alert_symbol
from engine.alert_model import AutoAlert
from engine.detectors.index_directional_spec import (
    Direction,
    DirectionSpec,
    DirectionalEvalState,
    get_direction_spec,
)
from engine.detectors.index_directional_stages.patterns_breakout import run_patterns_breakout
from engine.detectors.index_directional_stages.patterns_reversal import run_patterns_reversal
from engine.detectors.index_directional_stages.pre_gates import run_pre_gates
from engine.detectors.index_directional_stages.regime_and_barriers import run_regime_and_barriers
from engine.detectors.index_directional_stages.select_and_risk import run_select_and_risk
from engine.detectors.index_directional_stages.spread_and_emit import run_spread_and_emit


def detect_index_directional(
    direction: Direction | DirectionSpec,
    underlying: str,
    spot: float,
    chain: list[Any],
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    prev_day_high: Optional[float] = None,
    prev_day_low: Optional[float] = None,
    prev_week_level: Optional[float] = None,
    ohlcv_5m: Optional[Any] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
    prev_close: Optional[float] = None,
    mandate_vwap_confirmation: bool = False,
    quotes_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """Run unified parameterized CE/PE institutional SMC detection pipeline."""
    spec = get_direction_spec(direction)
    clean_sym = canonical_alert_symbol(underlying)
    if clean_sym not in FNO_INDEX_ROOTS or spot <= 0 or not chain:
        return []

    st = DirectionalEvalState(
        underlying=underlying,
        clean_sym=clean_sym,
        spot=spot,
        chain=chain,
        vwap=vwap,
        day_high=day_high,
        day_low=day_low,
        prev_day_high=prev_day_high,
        prev_day_low=prev_day_low,
        prev_week_level=prev_week_level,
        ohlcv_5m=ohlcv_5m,
        ref_time=ref_time,
        ignore_time_gate=ignore_time_gate,
        prev_close=prev_close,
        mandate_vwap_confirmation=mandate_vwap_confirmation,
        quotes_map=quotes_map,
    )

    for stage_fn in (
        run_pre_gates,
        run_regime_and_barriers,
        run_patterns_reversal,
        run_patterns_breakout,
        run_select_and_risk,
        run_spread_and_emit,
    ):
        if not stage_fn(spec, st):
            return []

    return st.result_alerts
