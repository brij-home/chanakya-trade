"""engine/pipeline/gates/context.py — Shared Tier1Context and Stage-0 integrity/bypass gate."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from config.constants import IST
from engine.pipeline.gates._facade import scrutiny_facade

logger = logging.getLogger("engine.alert_scrutiny")


@dataclass
class Tier1Context:
    """Mutable per-evaluation state carried sequentially through Tier-1 gates."""

    auditor: Any
    alert: Any
    short_circuit: Optional[tuple[bool, str, dict[str, bool]]] = None
    _is_idx_flag: bool = False
    _is_neutral_spread: bool = False
    _msg: Any = None
    _ok: Any = None
    act_plan: dict[str, Any] = field(default_factory=dict)
    alert_dt: Any = None
    alert_time: Any = None
    ask_val: Any = None
    atype: Any = None
    b: Any = None
    bid_val: Any = None
    call_wall: Any = None
    clean_sym: Any = None
    clean_ts: Any = None
    dh: Any = None
    direction: Any = None
    dl: Any = None
    entry_anchor: Any = None
    exch_str: Any = None
    exp_date_str: Any = None
    flags: dict[str, bool] = field(default_factory=dict)
    has_opt_marker: bool = False
    is_breakout_type: bool = False
    is_bull: bool = False
    is_commodity_or_curr: bool = False
    is_futures: bool = False
    is_hedged_spread: bool = False
    is_index: bool = False
    is_index_sym: bool = False
    is_intentional_bear_breakdown: bool = False
    is_intentional_bull_breakout: bool = False
    is_non_equity_desk: bool = False
    is_option_premium_levels: bool = False
    is_pullback: bool = False
    is_pullback_attr: bool = False
    is_spread: bool = False
    is_test_runner: bool = False
    is_thrust: bool = False
    k: Any = None
    ltp: Any = None
    metrics: dict[str, Any] = field(default_factory=dict)
    metrics_d: dict[str, Any] = field(default_factory=dict)
    metrics_dict: dict[str, Any] = field(default_factory=dict)
    n_chg: Any = None
    n_chg_f: Any = None
    n_ltp: Any = None
    n_vwap: Any = None
    opt_risk: Any = None
    opt_vol: Any = None
    pdh: Any = None
    pdl: Any = None
    plan: dict[str, Any] = field(default_factory=dict)
    plan_dict: dict[str, Any] = field(default_factory=dict)
    put_wall: Any = None
    raw_atype: Any = None
    raw_ts: Any = None
    reward_pts: Any = None
    risk_pts: Any = None
    rvol_val: Any = None
    s: Any = None
    seg_str: Any = None
    sig: Any = None
    sl: Any = None
    spread_pct: Any = None
    sym: Any = None
    t1: Any = None
    time_horizon: Any = None
    trigger: Any = None
    u_spot: Any = None
    u_vwap: Any = None
    underlying_idx: Any = None
    vix_val: Any = None


def run_init_integrity_gate(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Stage 0: Mock bypass, signal data integrity check, circuit breaker, and symbol metadata."""
    self = ctx.auditor
    alert = ctx.alert
    flags: dict[str, bool] = {
        "level_coherence": False,
        "rr_valid": False,
        "risk_within_bounds": False,
        "no_chase": False,
        "order_book_sanctity_valid": True,
        "trap_invalidation_clean": True,
        "exhaustion_clean": True,
        "friction_valid": True,
    }

    # Bypass strict sanity for simulation/test alerts only when non-live and not in test runner
    is_test_runner = (
        os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ
    )
    env_u = str(getattr(alert, "environment", "") or "").upper()
    aid_s = str(getattr(alert, "alert_id", "") or "")
    is_explicit_mock = (
        env_u in ("TEST", "SIMULATION")
        or aid_s.startswith(("test-", "sim-"))
        or (env_u != "PAPER" and not getattr(alert, "is_live", True))
    )
    if not is_test_runner and is_explicit_mock:
        flags["level_coherence"] = True
        flags["rr_valid"] = True
        flags["risk_within_bounds"] = True
        flags["no_chase"] = True
        ctx.flags = flags
        ctx.short_circuit = (True, "", flags)
        return True, "", flags

    ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
    sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
    t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
    direction = str(getattr(alert, "direction", "BULLISH")).upper()
    trigger = float(getattr(alert, "trigger_level", 0.0) or ltp)
    metrics_d = getattr(alert, "metrics", {}) or {}
    if not isinstance(metrics_d, dict):
        metrics_d = {}
    # 0. Centralized Signal Data Integrity Invariant Gate
    if hasattr(alert, "validate_data_integrity") and callable(
        getattr(alert, "validate_data_integrity")
    ):
        try:
            res = alert.validate_data_integrity()
            if isinstance(res, (tuple, list)) and len(res) >= 2:
                is_data_valid, val_reason = res[0], res[1]
                if not is_data_valid:
                    return False, f"Signal Data Integrity Veto: {val_reason}", flags
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    # 0.5. Closed-Loop Detector Degradation Circuit Breaker Enforcement
    raw_atype = str(getattr(alert, "alert_type", "") or "")
    if raw_atype:
        try:
            from engine.detector_circuit_breaker import detector_circuit_breaker

            cb_allowed, cb_mult, cb_msg = detector_circuit_breaker.evaluate_alert_allowed(raw_atype)
            if not cb_allowed:
                flags["circuit_breaker_valid"] = False
                return False, f"Detector Circuit Breaker Tripped: {cb_msg}", flags
            flags["circuit_breaker_valid"] = True
            if cb_mult < 1.0:
                flags["circuit_breaker_probation"] = True
        except Exception as e_cb:
            logger.warning(f"[AlertScrutiny] Detector circuit breaker failed closed: {e_cb}")
            flags["circuit_breaker_valid"] = False
            return False, f"Detector Circuit Breaker unavailable: {e_cb}", flags

    # 1. Non-zero price check
    if ltp <= 0 or sl <= 0 or t1 <= 0:
        return False, f"Incomplete price levels (LTP={ltp}, SL={sl}, T1={t1})", flags

    alert_time = None
    if getattr(alert, "created_at", None):
        try:
            clean_ts = str(alert.created_at).replace(" IST", "").strip()
            alert_time = scrutiny_facade().datetime.fromisoformat(clean_ts).time()
        except Exception as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
    if alert_time is None:
        alert_time = scrutiny_facade().datetime.now(IST).time()

    # Detect whether levels represent an option contract premium (Long CE or Long PE premium)
    sym = str(
        getattr(alert, "symbol", "") or (alert.get("symbol", "") if isinstance(alert, dict) else "")
    ).upper()
    clean_sym = (
        sym.replace(".NS", "")
        .replace(".BO", "")
        .replace("NSE:", "")
        .replace("BSE:", "")
        .replace("MCX:", "")
        .replace("NFO:", "")
        .replace("CDS:", "")
        .strip()
    )
    underlying_idx = clean_sym if clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS else None
    if not underlying_idx:
        for idx_k in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
            if clean_sym.startswith(idx_k):
                underlying_idx = idx_k
                break
    is_index_sym = bool(clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS or underlying_idx)
    if "alert_time" in locals():
        ctx.alert_time = locals()["alert_time"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "clean_ts" in locals():
        ctx.clean_ts = locals()["clean_ts"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_index_sym" in locals():
        ctx.is_index_sym = locals()["is_index_sym"]
    if "is_test_runner" in locals():
        ctx.is_test_runner = locals()["is_test_runner"]
    if "ltp" in locals():
        ctx.ltp = locals()["ltp"]
    if "metrics_d" in locals():
        ctx.metrics_d = locals()["metrics_d"]
    if "raw_atype" in locals():
        ctx.raw_atype = locals()["raw_atype"]
    if "sl" in locals():
        ctx.sl = locals()["sl"]
    if "sym" in locals():
        ctx.sym = locals()["sym"]
    if "t1" in locals():
        ctx.t1 = locals()["t1"]
    if "trigger" in locals():
        ctx.trigger = locals()["trigger"]
    if "underlying_idx" in locals():
        ctx.underlying_idx = locals()["underlying_idx"]
    return True, "", ctx.flags
