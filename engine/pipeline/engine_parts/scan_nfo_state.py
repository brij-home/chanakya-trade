"""
engine/pipeline/engine_parts/scan_nfo_state.py — Shared cycle state between NFO scan prep and concurrent detector runner.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional


if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


from dataclasses import dataclass


@dataclass
class NfoScanState:
    """Cycle targets and cached market maps prepared for scan_equity_nfo_now."""

    targets: Optional[list[str]] = None
    _cycle_policy: Any = None
    _cycle_t0: Any = None
    _is_gg4_desk: Any = None
    _is_screener_desk: Any = None
    _stage_timings: Any = None
    _t_stage: Any = None
    active_cycle_targets: Any = None
    chains_map: Any = None
    is_test: Any = None
    ohlcv_map: Any = None
    pre_armed_results: Any = None
    quotes_map: Any = None
