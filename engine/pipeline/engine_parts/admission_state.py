"""
engine/pipeline/engine_parts/admission_state.py — Shared AdmissionState dataclass for _record_alert_impl pipeline.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


from dataclasses import dataclass


@dataclass
class AdmissionState:
    """Mutable candidate evaluation state across prefilter, dedup, scrutiny, and commit."""

    alert: Any
    skip_post_mortem: bool = False
    bypass_tier1: bool = False
    _OPTION_PATTERN: Any = None
    _alert_date: Any = None
    _deferred_supremacy_targets: Any = None
    _idx_k: Any = None
    _is_market_hours: Any = None
    _is_same_session: Any = None
    _pre_policy_fp: Any = None
    _pre_policy_res: Any = None
    alert_dt_date: Any = None
    build_signal_ref: Any = None
    c_str: Any = None
    c_tag: Any = None
    classify_alert_segment: Any = None
    clean_target: Any = None
    collect_spread_leg_symbols: Any = None
    compute_alert_policy_fingerprint: Any = None
    conf: Any = None
    detector_circuit_breaker: Any = None
    enrich_alert_with_feature_bus: Any = None
    event_bus: Any = None
    existing_active: Any = None
    failure_reason: Any = None
    get_stock_sector: Any = None
    incoming_rvol: Any = None
    is_fresh_setup: Any = None
    is_idx_target: Any = None
    is_index_trade: Any = None
    is_locked: Any = None
    is_plan_opt: Any = None
    is_sim: Any = None
    is_test_runner: Any = None
    lock_reason: Any = None
    m: Any = None
    maybe_execute_shadow_paper_entry: Any = None
    now: Any = None
    now_iso: Any = None
    now_ist: Any = None
    now_t: Any = None
    passed: Any = None
    pattern_learning_engine: Any = None
    prior_sig_ref: Any = None
    prior_tg_root: Any = None
    record_signal_message_id: Any = None
    reward: Any = None
    risk: Any = None
    rr: Any = None
    sanity_flags: Any = None
    sec_id: Any = None
    sec_name: Any = None
    shadow_evaluator: Any = None
    sig: Any = None
    sym_count: Any = None
    sym_session_key: Any = None
    sym_sig: Any = None
    t: Any = None
    thematic_sympathy_engine: Any = None
    to_dispatch: Any = None
    underlying_sym: Any = None
    v: Any = None
