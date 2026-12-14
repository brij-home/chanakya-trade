"""
engine/pipeline/engine_parts/early_warning_state.py — Shared state for early-warning ignition evaluation.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


from dataclasses import dataclass


@dataclass
class EarlyWarningState:
    """Per-alert early-warning and Strike Clock evaluation state."""

    alert: Any
    ew_ltp_batch: dict[str, Any]
    ignited_alerts: list[Any]
    now_ist: Any
    cur_ltp: Any = None
    dist_ratio: Any = None
    has_ignited: Any = None
    is_opt: Any = None
    is_opt_sell: Any = None
    is_payoff_up: Any = None
    is_pullback: Any = None
    trigger: Any = None
