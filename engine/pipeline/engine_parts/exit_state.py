"""
engine/pipeline/engine_parts/exit_state.py — Shared ExitExecState for _execute_alert_exit_body.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional


if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


from dataclasses import dataclass


@dataclass
class ExitExecState:
    """State carried across alert exit classification and branch execution."""

    alert: Any
    reason: str
    current_ltp: Optional[float] = None
    now_iso: Optional[str] = None
    loop_context: str = "Batch"
    calculate_blended_forward_outcome: Any = None
    entry_p: Any = None
    exit_p: Any = None
    has_anchored_entry: Any = None
    has_hit_t1_plus: Any = None
    has_hit_target: Any = None
    is_trailing_exit: Any = None
    is_stagnation_exit: Any = None
    is_session_close: Any = None
    is_time_stop: Any = None
    inst_label: Any = None
    m: Any = None
    pct: Any = None
    pnl_str: Any = None
    pts: Any = None
    r_mult: Any = None
    record_terminal_forward_outcome: Any = None
    tag: Any = None
