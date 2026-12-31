"""
engine/pipeline/record_stages.py
────────────────────────────────
Pre-scrutiny validation, calibration, and normalization stages extracted from
`AutoAlertEngine._record_alert_impl()`.

Stages executed in deterministic order before Tier-1 Perimeter Gate (00e):
  1. `00-RUNWAY`: Synchronous session runway & regime timing gate.
  2. `00-REGIME`: Centralized CPR geometry, session regime hydration & chase veto.
  3. `00`: Degenerate headline/summary repair.
  4. `00b / 00b-1 / 00b-2`: Broker provenance, market status & real-time feed integrity.
  5. `00c / 00d`: Quantitative state snapshot & anti-whipsaw stop-loss noise floor.
  6. `00d2 / 00d-3`: Position sizing & No-Chase boundary standardization.
"""

from __future__ import annotations

from datetime import datetime
import logging
import os
import re
import time
from typing import Any, Optional

from config.constants import (
    DEFINED_RISK_SPREAD_ALERT_TYPES,
    FNO_INDEX_ROOTS,
    IST,
    is_bearish_direction,
    is_bullish_direction,
)
from engine.alert_expiry import is_alert_option_premium_level
from market.instruments import format_strike
import threading

_PREDATOR_WARN_LOCK = threading.Lock()
_PREDATOR_WARN_LAST: dict[tuple[str, str], float] = {}


def _should_log_predator_cap_warning(
    idx_name: str, direction: str, *, cooldown_sec: float = 600.0
) -> bool:
    """Rate-limit repeated Predator Index lock warnings per (index, direction)."""
    now_m = time.monotonic()
    k = (str(idx_name or "").upper(), str(direction or "").upper())
    with _PREDATOR_WARN_LOCK:
        last = _PREDATOR_WARN_LAST.get(k)
        if last is not None and (now_m - last) < cooldown_sec:
            return False
        _PREDATOR_WARN_LAST[k] = now_m
        return True


def clear_predator_cap_warn_cache() -> None:
    """Reset Predator lock warning throttle cache (for tests / singleton resets)."""
    with _PREDATOR_WARN_LOCK:
        _PREDATOR_WARN_LAST.clear()


_OPPOSING_QUARANTINE_TTL_SEC: float = 1200.0
_SAME_DIR_LOCKOUT_TTL_SEC: float = 1800.0
_TERMINAL_INACTIVE_STAGES: frozenset[str] = frozenset(
    {
        "INVALIDATED",
        "COMPLETED",
        "EXPIRED",
        "TARGET_ACHIEVED",
        "RUNNER_EXIT",
        "TIME_STOP_EXIT",
        "TIME_STOP_SCRATCH",
        "CANCELLED",
        "DISQUALIFIED",
        "SETUP_DISQUALIFIED",
        "STOPPED_OUT",
        "SESSION_CLOSE_EXIT",
    }
)

logger = logging.getLogger("engine.auto_alert_engine")


def _sync_recalibrated_targets(
    alert: Any,
    *,
    min_t1: float,
    min_t2: float,
    final_tgt: float,
    risk_pts: float,
    is_option: bool,
) -> None:
    """Propagate recalibrated SL/targets uniformly across alert, actionable_plan, and metrics."""
    alert.target_level = min_t1
    alert.tactical_sl = alert.stop_loss
    if not isinstance(getattr(alert, "actionable_plan", None), dict):
        alert.actionable_plan = {}
    plan = alert.actionable_plan
    if isinstance(plan, dict):
        plan["stop_loss"] = f"₹{alert.stop_loss:,.1f}"
        plan["tactical_sl"] = f"₹{alert.stop_loss:,.1f}"
        plan["target_1"] = f"₹{min_t1:,.1f}"
        plan["target_2"] = f"₹{min_t2:,.1f}"
        plan["target_3"] = f"₹{final_tgt:,.1f}"
        plan["runner_target"] = f"₹{final_tgt:,.1f}"
        plan["target"] = f"₹{min_t1:,.1f}"
        plan["risk_reward"] = f"1:{round(abs((min_t1 - alert.ltp)) / max(1e-6, risk_pts), 1)}"
        plan["profit_rule"] = (
            f"Scale Blueprint: Book 50% at Target 1 (₹{min_t1:,.1f}) and trail SL to Cost/Breakeven. "
            f"Book 25% at Target 2 (₹{min_t2:,.1f}). Hold 25% runner trailing on EMA."
        )
        if is_option:
            plan["target_0_5"] = f"₹{round(alert.ltp + (1.15 * risk_pts), 1):,.1f}"
            plan["target_moonshot"] = f"₹{final_tgt:,.1f}"
            plan["option_sl"] = f"₹{alert.stop_loss:,.1f}"
            plan["option_target"] = f"₹{min_t1:,.1f}"
            plan["option_target_1"] = f"₹{min_t1:,.1f}"
            plan["option_target_2"] = f"₹{min_t2:,.1f}"
            plan["option_target_3"] = f"₹{final_tgt:,.1f}"
            plan["option_runner_target"] = f"₹{final_tgt:,.1f}"
            _lot_sz_val = int(getattr(alert, "lot_size", None) or plan.get("lot_size") or 0)
            if _lot_sz_val > 0:
                synced_loss = round(risk_pts * _lot_sz_val, 0)
                plan["max_loss_rupees"] = synced_loss
                if "max_loss_capped" in plan:
                    plan["max_loss_capped"] = synced_loss
            if isinstance(plan.get("option_plan"), dict):
                opt_p_ref = plan["option_plan"]
                opt_p_ref["sl_premium"] = alert.stop_loss
                opt_p_ref["t1_premium"] = min_t1
                opt_p_ref["t2_premium"] = min_t2
                opt_p_ref["t3_premium"] = final_tgt
        else:
            is_bull = alert.direction in ("BULLISH", "LONG", "BUY")
            pullback_entry = round(alert.ltp * (0.994 if is_bull else 1.006), 1)
            plan["entry_breakout"] = f"₹{alert.ltp:,.1f}"
            plan["entry_pullback_limit"] = f"₹{pullback_entry:,.1f}"
            plan["entry_style"] = "TIER_A_BREAKOUT | TIER_B_PULLBACK_LIMIT"

        if isinstance(plan.get("trade_plan"), dict):
            tp_ref = plan["trade_plan"]
            tp_ref["invalidation_stop"] = alert.stop_loss
            tp_ref["target_1"] = min_t1
            tp_ref["target_2"] = min_t2
            tp_ref["target_3"] = final_tgt
            if not is_option:
                tp_ref["entry_breakout"] = alert.ltp
                tp_ref["entry_pullback_limit"] = plan.get("entry_pullback_limit")
                try:
                    tp_ref["entry_pullback_limit"] = round(
                        alert.ltp * (0.994 if is_bullish_direction(alert.direction) else 1.006),
                        1,
                    )
                except Exception as e_pb:
                    logger.debug(f"[AutoAlertEngine] Pullback numeric sync note: {e_pb}")

    if isinstance(alert.metrics, dict):
        alert.metrics["tactical_sl"] = alert.stop_loss
        alert.metrics["target_1"] = min_t1
        alert.metrics["target_2"] = min_t2
        alert.metrics["target_3"] = final_tgt


def cap_apex_confluence_confidence(
    alert: Any,
    candidate_confidence: float,
    *,
    cb_multiplier: Optional[float] = None,
    apply_cb: bool = True,
) -> int:
    """Enforce confidence_calibrator caps (HALTED/PROBATION/UNCALIBRATED <3 pillars) and apply CB strictly ONCE."""
    max_cap = 98
    eff_cb_m = cb_multiplier
    try:
        from engine.detector_circuit_breaker import detector_circuit_breaker

        atype = str(getattr(alert, "alert_type", "") or "").upper().strip()
        metrics = getattr(alert, "metrics", None) or {}
        if not isinstance(metrics, dict):
            metrics = {}
        pillars = metrics.get("confluence_pillars") or []
        pillar_cnt = len(pillars) if isinstance(pillars, (list, tuple, set)) else 0
        if atype:
            dm = detector_circuit_breaker.get_metrics(atype)
            status = str(dm.status)
            if eff_cb_m is None:
                eff_cb_m = float(getattr(dm, "confidence_multiplier", 1.0))
            if status == "HALTED":
                max_cap = min(max_cap, 40)
            elif status == "PROBATION":
                max_cap = min(max_cap, 74)
            elif status == "UNCALIBRATED" and pillar_cnt < 3:
                max_cap = min(max_cap, 84)
    except Exception as exc_cap:
        logger.debug(f"[AutoAlertEngine] APEX confidence cap check skipped: {exc_cap}")
    cand = int(round(float(candidate_confidence)))
    if apply_cb and eff_cb_m is not None:
        m = max(0.0, float(eff_cb_m))
        if m <= 0.0:
            return 0
        if m < 1.0:
            cand = max(1, int(round(cand * m)))
    return int(max(0, min(max_cap, cand)))


def check_session_runway_gate(alert: Any, *, clean_target: str, is_sim: bool) -> bool:
    """Stage 00-RUNWAY: Synchronous pre-LLM session runway & timing gate."""
    if is_sim:
        return True
    try:
        from engine.session_runway import evaluate_session_runway

        horizon = getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY"
        segment = getattr(alert, "segment", "") or ""
        metrics_dict = getattr(alert, "metrics", {}) or {}
        if not isinstance(metrics_dict, dict):
            metrics_dict = {}

        raw_rvol = (
            metrics_dict.get("rvol")
            if metrics_dict.get("rvol") is not None
            else (
                metrics_dict.get("rvol_val")
                if metrics_dict.get("rvol_val") is not None
                else getattr(alert, "rvol", None)
            )
        )
        alert_rvol = float(raw_rvol) if raw_rvol is not None else 0.0
        rvol_measured = raw_rvol is not None and float(raw_rvol or 0.0) > 0.0

        try:
            _vol_oi_val = float(metrics_dict.get("vol_oi_ratio") or 0.0)
        except (TypeError, ValueError):
            _vol_oi_val = 0.0
        try:
            _opt_pch_val = abs(float(metrics_dict.get("option_pchange") or 0.0))
        except (TypeError, ValueError):
            _opt_pch_val = 0.0
        _sig_set = (
            set(metrics_dict.get("signals") or [])
            if isinstance(metrics_dict.get("signals"), (list, tuple, set))
            else set()
        )
        has_option_flow = bool(
            _vol_oi_val >= 1.15
            or _opt_pch_val >= 8.0
            or "VOL_OI_SURGE" in _sig_set
            or (
                alert.alert_type in ("INDEX_MICRO_SCALP", "FNO_STOCK_MICRO_SCALP")
                and getattr(alert, "option_type", None) in ("CE", "PE")
            )
        )
        is_hedged_spread = bool(
            getattr(alert, "hedged_spread", None)
            or getattr(alert, "derivative_type", "") == "SPREAD"
            or getattr(alert, "alert_type", "") in DEFINED_RISK_SPREAD_ALERT_TYPES
            or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
            or (getattr(alert, "actionable_plan", {}) or {}).get("execution_style_mandate")
            == "HEDGED_SPREAD_MANDATORY"
        )
        is_apex = bool(
            getattr(alert, "confidence", 0) >= 90
            or metrics_dict.get("conviction_tier") in ("APEX_CONFLUENCE", "SUPERPERFORMER")
        )
        runway_eval = evaluate_session_runway(
            symbol=clean_target,
            alert_type=alert.alert_type,
            time_horizon=horizon,
            segment=segment,
            rvol=alert_rvol,
            direction=alert.direction,
            is_hedged_spread=is_hedged_spread,
            is_apex=is_apex,
            has_option_flow=has_option_flow,
            rvol_measured=rvol_measured,
        )
        if not runway_eval.is_allowed:
            logger.info(
                f"[AutoAlertEngine] 🛑 Synchronous Session Runway VETO for {clean_target} ({alert.alert_type}): {runway_eval.veto_reason}"
            )
            return False
    except Exception as e_runway:
        logger.debug(f"[AutoAlertEngine] Synchronous session runway check skipped: {e_runway}")
    return True


def hydrate_session_regime_and_cpr(
    alert: Any, *, clean_target: str, underlying_sym: Optional[str], is_sim: bool
) -> bool:
    """Stage 00-REGIME: Hydrate CPR geometry/session regime & enforce chop breakout-chase veto."""
    try:
        from engine.daily_levels import get_daily_levels
        from engine.session_regime_sentinel import check_alert_session_regime

        regime_res = check_alert_session_regime(alert)
        if not isinstance(alert.metrics, dict):
            alert.metrics = {}

        if regime_res:
            alert.metrics["cpr"] = regime_res.cpr.to_dict()
            alert.metrics["session_regime"] = regime_res.regime
            alert.metrics["cpr_type"] = regime_res.cpr.cpr_type
            alert.metrics["cpr_width_pct"] = regime_res.cpr.cpr_width_pct
            alert.metrics["adr_exhaustion_pct"] = regime_res.adr_exhaustion_pct
            if regime_res.regime == "CHOP_MEAN_REVERSION":
                alert.metrics["is_chop_regime"] = True
            elif regime_res.regime == "TREND_EXPANSION":
                alert.metrics["is_trend_expansion_regime"] = True

            if (
                not is_sim or os.environ.get("FORCE_REGIME_CHECK") == "1"
            ) and regime_res.veto_breakout_chase:
                _breakout_chase_types = (
                    "INTRADAY_BREAKOUT_SPARK",
                    "INTRADAY_BREAKDOWN_SPARK",
                    "THEMATIC_SYMPATHY_IGNITION",
                    "PRECURSOR_RADAR",
                )
                if alert.alert_type in _breakout_chase_types and not getattr(
                    alert, "bypass_regime_veto", False
                ):
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Session Regime VETO for {clean_target} ({alert.alert_type}): "
                        f"{regime_res.rationale}"
                    )
                    return False

        elif "cpr" not in alert.metrics:
            dl = get_daily_levels(underlying_sym or clean_target)
            ref_p = float(getattr(alert, "ltp", 0.0) or alert.trigger_level or 0.0)
            scale_ok = True
            if dl and ref_p > 0 and getattr(dl, "pdc", 0.0) > 0:
                scale_ok = (abs(dl.pdc - ref_p) / ref_p) <= 0.25
            if dl and dl.cpr and scale_ok:
                alert.metrics["cpr"] = dict(dl.cpr)
                alert.metrics["cpr_type"] = dl.cpr.get("cpr_type", "AVERAGE")
                alert.metrics["cpr_width_pct"] = float(dl.cpr.get("width_pct", 0.0) or 0.0)
                if dl.cpr.get("is_wide"):
                    alert.metrics["is_chop_regime"] = True
                elif dl.cpr.get("is_narrow"):
                    alert.metrics["is_trend_expansion_regime"] = True
    except Exception as e_sreg:
        logger.debug(
            f"[AutoAlertEngine] Session regime hydration error for {clean_target}: {e_sreg}"
        )

    # Canonical continuous regime state + advisory index payoff routing (zero synthetic defaults)
    try:
        from engine.unified_regime_state import update_unified_regime_state

        _m_ur = alert.metrics if isinstance(alert.metrics, dict) else {}
        _ur_sym = str(underlying_sym or clean_target or "").upper().strip()
        _vix_ur = _m_ur.get("india_vix") or _m_ur.get("vix")
        _vix_f = (
            float(_vix_ur) if isinstance(_vix_ur, (int, float)) and float(_vix_ur) > 0 else None
        )
        if _vix_f is None:
            try:
                from market.indices import get_cached_live_vix

                _live_vix = get_cached_live_vix()
                if _live_vix is not None and float(_live_vix) > 0:
                    _vix_f = float(_live_vix)
                    _m_ur["india_vix"] = round(_vix_f, 2)
                    from config.quant_policy import classify_vix_regime

                    _m_ur.setdefault("vix_regime", classify_vix_regime(_vix_f))
            except Exception as _e_vix_ur:
                logger.debug(
                    "[AutoAlertEngine] Cache-only VIX read skipped in 00-REGIME: %s", _e_vix_ur
                )
        _raw_sr = _m_ur.get("session_regime")
        _sr_label = (
            _raw_sr.get("regime")
            if isinstance(_raw_sr, dict)
            else (_raw_sr if isinstance(_raw_sr, str) else None)
        )
        _adx_ur = _m_ur.get("adx_14") if _m_ur.get("adx_14") is not None else _m_ur.get("adx")
        _adx_f = float(_adx_ur) if isinstance(_adx_ur, (int, float)) else None
        _chop_ur = (
            _m_ur.get("chop_index")
            if _m_ur.get("chop_index") is not None
            else _m_ur.get("choppiness")
        )
        _chop_f = float(_chop_ur) if isinstance(_chop_ur, (int, float)) else None
        _adr_ur = _m_ur.get("adr_exhaustion_pct")
        _adr_f = float(_adr_ur) if isinstance(_adr_ur, (int, float)) else None
        _gex_ur = _m_ur.get("net_gex_regime") or _m_ur.get("gex_regime")
        _snap = update_unified_regime_state(
            _ur_sym,
            day_archetype=_m_ur.get("day_archetype") or _sr_label,
            cpr_type=_m_ur.get("cpr_type"),
            adx_14=_adx_f,
            chop_index=_chop_f,
            adr_exhaustion_pct=_adr_f,
            net_gex_regime=str(_gex_ur) if _gex_ur else None,
            live_vix=_vix_f,
            event_shield_active=bool(_m_ur.get("event_shield_active", False)),
        )
        _m_ur["unified_regime_state"] = _snap.state
        _m_ur["unified_regime_probs"] = dict(_snap.regime_probs)
        _m_ur["unified_allowed_sleeves"] = list(_snap.allowed_sleeves)
        _m_ur["prefer_defined_risk_spread"] = bool(_snap.prefer_defined_risk_spread)

        # Attach advisory payoff structure for all index alerts (no BS preview / zero latency hit)
        if (
            _ur_sym in FNO_INDEX_ROOTS
            and str(getattr(alert, "alert_type", "") or "").upper()
            not in ("INDEX_POSITIONAL_SPREAD", "DEFINED_RISK_NEUTRAL")
            and "optimal_index_payoff" not in _m_ur
        ):
            from engine.index_payoff_router import select_optimal_index_payoff

            _vrp_raw = _m_ur.get("vrp")
            _ts_raw = _m_ur.get("term_structure_slope")
            _dte_raw = (
                _m_ur.get("dte") if _m_ur.get("dte") is not None else getattr(alert, "dte", None)
            )
            if _dte_raw is None and getattr(alert, "expiry_date", None):
                try:
                    _exp_dt = datetime.strptime(str(alert.expiry_date)[:10], "%Y-%m-%d").date()
                    _dte_raw = max(0, (_exp_dt - datetime.now(IST).date()).days)
                    _m_ur["dte"] = int(_dte_raw)
                except ValueError:
                    _dte_raw = None
            _payoff = select_optimal_index_payoff(
                symbol=_ur_sym,
                direction=str(getattr(alert, "direction", "NEUTRAL") or "NEUTRAL"),
                alert_type=str(getattr(alert, "alert_type", "") or ""),
                spot=float(getattr(alert, "underlying_spot", 0.0) or _m_ur.get("spot") or 0.0),
                vix=_vix_f,
                vrp=float(_vrp_raw) if isinstance(_vrp_raw, (int, float)) else None,
                term_structure_slope=float(_ts_raw) if isinstance(_ts_raw, (int, float)) else None,
                gex_regime=str(_gex_ur or ""),
                zero_gamma_level=(
                    float(_m_ur["zero_gamma_level"])
                    if isinstance(_m_ur.get("zero_gamma_level"), (int, float))
                    else None
                ),
                dte=int(_dte_raw) if isinstance(_dte_raw, (int, float)) else 5,
                is_event_window=bool(_m_ur.get("event_shield_active", False)),
                mandate_spread=bool(_snap.prefer_defined_risk_spread),
                build_spread_preview=False,
            )
            _payoff_d = _payoff.to_dict()
            _payoff_d["dte_provenance"] = (
                "EXPLICIT" if isinstance(_dte_raw, (int, float)) else "UNAVAILABLE"
            )
            _m_ur["optimal_index_payoff"] = _payoff_d
        alert.metrics = _m_ur
    except Exception as e_ur:
        logger.debug(
            f"[AutoAlertEngine] Unified regime/payoff hydration skipped for {clean_target}: {e_ur}"
        )
    return True


def sanitize_alert_headline_and_summary(alert: Any, *, clean_target: str) -> None:
    """Stage 00: Intercept and repair degenerate or placeholder headline/summary fields."""
    raw_hl = (alert.headline or "").strip()
    if not raw_hl or len(raw_hl) <= 3 or raw_hl.lower() in ("h", "test", "dummy"):
        is_opt_instrument = is_alert_option_premium_level(alert)
        c_tag = (
            f" {format_strike(alert.strike)} {alert.option_type}"
            if alert.strike and alert.option_type and is_opt_instrument
            else ""
        )
        is_bear = (
            is_bearish_direction(getattr(alert, "direction", ""), getattr(alert, "option_type", ""))
            or "DOWN" in alert.alert_type
            or "DROP" in alert.alert_type
        )
        hl_icon = "🔴" if is_bear else "🟢"
        lot_tag = ""
        hl_lot = getattr(alert, "lot_size", None)
        if not hl_lot:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(alert.symbol, expiry_date=getattr(alert, "expiry_date", None))
                if ls and ls > 1:
                    hl_lot = ls
            except Exception as e_lot:
                logger.debug(f"[AutoAlertEngine] Headline lot lookup note: {e_lot}")
                hl_lot = None
        if hl_lot and hl_lot > 1:
            lot_tag = f" (Lot: {hl_lot})"
        alert.headline = (
            f"{hl_icon} [{alert.environment}] {alert.alert_type.replace('_', ' ')}: "
            f"{clean_target}{c_tag} @ ₹{alert.ltp:,.1f}{lot_tag}"
        )

    raw_sm = (alert.summary or "").strip()
    if not raw_sm or len(raw_sm) <= 3 or raw_sm.lower() in ("s", "test", "dummy"):
        scrutiny = (
            (alert.metrics or {}).get("scrutiny", {}) if isinstance(alert.metrics, dict) else {}
        )
        logic_conf = scrutiny.get("logic_confirmation") if isinstance(scrutiny, dict) else None
        if logic_conf and len(str(logic_conf).strip()) > 5:
            alert.summary = str(logic_conf).strip()
        else:
            is_opt_instrument = is_alert_option_premium_level(alert)
            c_tag = (
                f"{clean_target} {format_strike(alert.strike)} {alert.option_type}"
                if alert.strike and alert.option_type and is_opt_instrument
                else clean_target
            )
            alert.summary = (
                f"Institutional momentum surge on {c_tag}. "
                f"Invalidation anchor: ₹{alert.stop_loss:,.1f}."
            )


def calibrate_broker_provenance_and_feed_integrity(
    alert: Any, *, clean_target: str, is_sim: bool
) -> bool:
    """Stages 00b, 00b-1, 00b-2: Tag feed provenance, market status, and block delayed feeds."""
    if not getattr(alert, "order_flow_signals", None) or not alert.order_flow_signals.get(
        "provenance"
    ):
        try:
            from brokers.session import get_all_brokers

            all_b = get_all_brokers()
            is_live_b = any(
                k != "mock" and getattr(b, "is_authenticated", lambda: True)()
                for k, b in all_b.items()
            )
            if not getattr(alert, "order_flow_signals", None):
                alert.order_flow_signals = {}
            alert.order_flow_signals.setdefault("live_broker_connected", is_live_b)
            alert.order_flow_signals.setdefault(
                "provenance", "LIVE_BROKER_FEED" if is_live_b else "REAL_MARKET_FEED"
            )
            alert.order_flow_signals.setdefault(
                "broker_depth_status", "LIVE_L2" if is_live_b else "LIVE_REST"
            )
        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

    if alert.environment == "LIVE" and not is_sim:
        try:
            from market.calendar import is_market_open

            if is_market_open(alert.exchange or "NSE"):
                alert.market_status = "LIVE"
                alert.is_live = True
        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")

    is_testing_env = bool(os.getenv("CHANAKYA_TESTING") == "1" or os.getenv("PYTEST_CURRENT_TEST"))
    if not is_sim and not is_testing_env:
        try:
            from market.quotes import get_quote

            probe_quotes = get_quote(clean_target)
            q_probe = probe_quotes.get(clean_target) or probe_quotes.get(alert.symbol)
            if q_probe and (
                getattr(q_probe, "provider", "") == "yfinance"
                or "DELAYED_SOURCE" in getattr(q_probe, "quality_flags", ())
            ):
                fresh_quotes = get_quote(clean_target, bypass_cache=True)
                fresh_q = fresh_quotes.get(clean_target) or fresh_quotes.get(alert.symbol)
                if fresh_q and getattr(fresh_q, "provider", "") != "yfinance":
                    q_probe = fresh_q

            if q_probe:
                q_flags = tuple(getattr(q_probe, "quality_flags", ()) or ())
                q_state = getattr(q_probe, "data_state", "")
                q_prov = getattr(q_probe, "provider", "")
                q_src = getattr(q_probe, "source", "")
                if (
                    "DELAYED_SOURCE" in q_flags
                    or q_state == "DELAYED"
                    or (q_prov == "yfinance" and q_src == "FALLBACK")
                    or q_prov == "synthetic_fut"
                ):
                    logger.debug(
                        f"[AutoAlertEngine] 🛑 Delayed/Synthetic Feed Veto for {clean_target} ({alert.alert_type}): "
                        f"Feed={q_prov} state={q_state} flags={q_flags}"
                    )
                    return False
        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")
    return True


def capture_quant_snapshot_and_noise_floor(alert: Any) -> None:
    """Stages 00c + 00d: Capture VIX/provenance snapshot and enforce SL noise-floor hierarchy."""
    if not getattr(alert, "quant_snapshot", None):
        vix_val = None
        try:
            from market.indices import get_cached_live_vix

            vix_val = get_cached_live_vix()
        except Exception as e_suppressed:
            logger.debug(f"[AutoAlertEngine] Non-fatal exception suppressed: {e_suppressed}")
        alert.quant_snapshot = {
            "ltp": alert.ltp,
            "trigger_level": alert.trigger_level,
            "stop_loss": alert.stop_loss,
            "target_level": alert.target_level,
            "vix": vix_val,
            "feed_provenance": (alert.order_flow_signals or {}).get("provenance", "LIVE_FEED"),
            "recorded_at": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
        }
        # Mirror verified live VIX & expiry-derived DTE straight into alert.metrics (SSOT)
        if not isinstance(alert.metrics, dict):
            alert.metrics = {}
        if vix_val is not None and float(vix_val) > 0:
            alert.metrics.setdefault("india_vix", round(float(vix_val), 2))
            try:
                from config.quant_policy import classify_vix_regime

                alert.metrics.setdefault("vix_regime", classify_vix_regime(float(vix_val)))
            except Exception as _e_vr:
                logger.debug("[AutoAlertEngine] VIX regime classify skipped: %s", _e_vr)
        if alert.metrics.get("dte") is None and getattr(alert, "expiry_date", None):
            try:
                _e_dt = datetime.strptime(str(alert.expiry_date)[:10], "%Y-%m-%d").date()
                alert.metrics["dte"] = max(0, (_e_dt - datetime.now(IST).date()).days)
            except ValueError as _e_dte_parse:
                logger.debug("[AutoAlertEngine] Expiry DTE parse skipped in 00c: %s", _e_dte_parse)

    if alert.ltp and alert.ltp > 0 and alert.stop_loss and alert.stop_loss > 0:
        opt_prem = getattr(alert, "option_premium", None)
        is_opt = bool(
            alert.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
            or (alert.alert_type == "GAMMA_BLAST" and alert.option_type)
            or (
                opt_prem is not None
                and abs(alert.ltp - float(opt_prem)) < max(1.0, float(opt_prem) * 0.15)
            )
        )
        is_micro_scalp = bool(
            getattr(alert, "alert_type", "") in ("INDEX_MICRO_SCALP", "MICRO_SCALP")
            or getattr(alert, "time_horizon", "") == "SCALP"
            or (
                alert.actionable_plan
                and isinstance(alert.actionable_plan, dict)
                and "1m Micro" in str(getattr(alert, "headline", "") or "")
            )
        )

        if is_opt and not is_micro_scalp:
            opt_risk_pts = abs(alert.ltp - alert.stop_loss)
            opt_risk_pct = (opt_risk_pts / alert.ltp) * 100.0
            _exp_dte = None
            try:
                if getattr(alert, "expiry_date", None):
                    _exp_dte = (
                        datetime.strptime(str(alert.expiry_date)[:10], "%Y-%m-%d").date()
                        - datetime.now(IST).date()
                    ).days
            except Exception as e_dte:
                logger.debug(f"[AutoAlertEngine] Option expiry DTE parse note: {e_dte}")
                _exp_dte = None
            is_high_prem_or_monthly = bool(
                alert.ltp >= 350.0 or (_exp_dte is not None and _exp_dte >= 10)
            )
            min_opt_risk_pct = 3.5 if is_high_prem_or_monthly else 10.0
            min_opt_risk_pts = 25.0 if alert.ltp >= 350.0 else 0.2

            if opt_risk_pct < min_opt_risk_pct or opt_risk_pts < min_opt_risk_pts:
                target_floor_pct = 0.94 if is_high_prem_or_monthly else 0.85
                alert.stop_loss = round(
                    min(alert.ltp - min_opt_risk_pts, max(0.1, alert.ltp * target_floor_pct)), 1
                )
                new_opt_risk = max(0.2, alert.ltp - alert.stop_loss)
                min_t1 = round(alert.ltp + 2.0 * new_opt_risk, 1)
                min_t2 = round(alert.ltp + 3.5 * new_opt_risk, 1)
                min_t3 = round(alert.ltp + 5.5 * new_opt_risk, 1)
                final_opt_tgt = round(max(alert.target_level, min_t3), 1)
                _sync_recalibrated_targets(
                    alert,
                    min_t1=min_t1,
                    min_t2=min_t2,
                    final_tgt=final_opt_tgt,
                    risk_pts=new_opt_risk,
                    is_option=True,
                )

        elif (
            not is_opt
            and str(getattr(alert, "direction", "") or "").upper() != "NEUTRAL"
            and str(getattr(alert, "alert_type", "") or "").upper()
            not in DEFINED_RISK_SPREAD_ALERT_TYPES
        ):
            from engine.option_resolver import is_index_symbol

            _clean_sym = str(getattr(alert, "symbol", "") or "").split(":")[-1].strip().upper()
            _is_idx_spot = is_index_symbol(_clean_sym)
            eq_risk_pct = (abs(alert.ltp - alert.stop_loss) / alert.ltp) * 100.0
            if _is_idx_spot:
                # Index spot stops are ATR-bounded (system quality gate rejects > 0.60% index risk).
                # Only widen sub-noise stops (< 0.15%) to a realistic intraday floor (max(0.25% spot, 1.2 * 5m ATR)).
                if eq_risk_pct < 0.15:
                    is_bull = is_bullish_direction(alert.direction)
                    _metrics = getattr(alert, "metrics", None) or {}
                    _atr_5m = 0.0
                    try:
                        _atr_5m = float(_metrics.get("atr_5m") or _metrics.get("atr_14") or 0.0)
                    except (TypeError, ValueError):
                        _atr_5m = 0.0
                    _idx_floor = max(alert.ltp * 0.0025, 1.2 * _atr_5m)
                    alert.stop_loss = round(
                        alert.ltp - _idx_floor if is_bull else alert.ltp + _idx_floor, 1
                    )
                    new_eq_risk = abs(alert.ltp - alert.stop_loss)
                    min_t1 = round(
                        alert.ltp + (2.0 * new_eq_risk if is_bull else -2.0 * new_eq_risk), 1
                    )
                    min_t2 = round(
                        alert.ltp + (3.5 * new_eq_risk if is_bull else -3.5 * new_eq_risk), 1
                    )
                    min_t3 = round(
                        alert.ltp + (5.5 * new_eq_risk if is_bull else -5.5 * new_eq_risk), 1
                    )
                    final_eq_tgt = (
                        max(alert.target_level, min_t3)
                        if is_bull
                        else min(alert.target_level, min_t3)
                    )
                    _sync_recalibrated_targets(
                        alert,
                        min_t1=min_t1,
                        min_t2=min_t2,
                        final_tgt=final_eq_tgt,
                        risk_pts=new_eq_risk,
                        is_option=False,
                    )
            elif eq_risk_pct < 0.60:
                is_bull = is_bullish_direction(alert.direction)
                alert.stop_loss = round(alert.ltp * (0.988 if is_bull else 1.012), 1)
                new_eq_risk = abs(alert.ltp - alert.stop_loss)
                min_t1 = round(
                    alert.ltp + (2.0 * new_eq_risk if is_bull else -2.0 * new_eq_risk), 1
                )
                min_t2 = round(
                    alert.ltp + (3.5 * new_eq_risk if is_bull else -3.5 * new_eq_risk), 1
                )
                min_t3 = round(
                    alert.ltp + (5.5 * new_eq_risk if is_bull else -5.5 * new_eq_risk), 1
                )
                final_eq_tgt = (
                    max(alert.target_level, min_t3) if is_bull else min(alert.target_level, min_t3)
                )
                _sync_recalibrated_targets(
                    alert,
                    min_t1=min_t1,
                    min_t2=min_t2,
                    final_tgt=final_eq_tgt,
                    risk_pts=new_eq_risk,
                    is_option=False,
                )

        if hasattr(alert, "normalize_target_hierarchy") and callable(
            getattr(alert, "normalize_target_hierarchy")
        ):
            alert.normalize_target_hierarchy()


def populate_position_sizing_and_no_chase(alert: Any, *, clean_target: str) -> None:
    """Stages 00d2 + 00d-3: Populate contract-scoped sizing and universal No-Chase boundary."""
    try:
        from engine.position_sizer import calculate_position_size, is_fno_symbol

        ep_val = float(alert.trigger_level or alert.entry_price or alert.ltp or 0.0)
        sl_val = float(alert.stop_loss or 0.0)
        opt_prem = getattr(alert, "option_premium", None)
        is_opt_flag = bool(
            alert.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
            or (alert.alert_type == "GAMMA_BLAST" and alert.option_type)
            or (
                getattr(alert, "option_type", None) in ("CE", "PE")
                and bool(getattr(alert, "contract_symbol", None) or getattr(alert, "strike", None))
            )
            or (
                opt_prem is not None
                and bool(
                    getattr(alert, "contract_symbol", None) or getattr(alert, "option_type", None)
                )
                and abs(ep_val - float(opt_prem)) < max(1.0, float(opt_prem) * 0.15)
            )
        )
        is_fno_sym = is_fno_symbol(clean_target)
        is_fno_scope = (
            str(getattr(alert, "exchange", "") or "").upper() in ("NFO", "BFO")
            or str(getattr(alert, "segment", "") or "").upper() in ("FNO", "FNO_STOCK", "FNO_INDEX")
            or is_opt_flag
        )
        exact_contract = getattr(alert, "contract_symbol", None) or (
            alert.actionable_plan.get("contract")
            if isinstance(alert.actionable_plan, dict)
            else None
        )
        if is_fno_scope and not exact_contract:
            if alert.actionable_plan is not None and isinstance(alert.actionable_plan, dict):
                alert.actionable_plan["lot_size"] = 0
                alert.actionable_plan["recommended_lots"] = 0
                alert.actionable_plan["recommended_shares"] = 0
                alert.actionable_plan["sizing_status"] = "UNAVAILABLE_EXACT_CONTRACT"
        elif ep_val > 0 and sl_val > 0 and ep_val != sl_val:
            sizing_target = exact_contract if (is_fno_scope and exact_contract) else clean_target
            sizing_res = calculate_position_size(
                symbol=sizing_target,
                entry_price=ep_val,
                stop_loss=sl_val,
                target_price=float(alert.target_level or (ep_val * 1.05)),
                is_fno=is_opt_flag or is_fno_sym,
            )
            if (
                sizing_res
                and alert.actionable_plan is not None
                and isinstance(alert.actionable_plan, dict)
            ):
                from market.instruments import get_fno_lot_size

                _exp_s = getattr(alert, "expiry_date", None)
                fno_lots = (
                    get_fno_lot_size(sizing_target, expiry_date=_exp_s)
                    if (is_opt_flag or is_fno_sym)
                    else 1
                )
                alert.actionable_plan.setdefault("lot_size", fno_lots)
                alert.actionable_plan.setdefault("recommended_lots", sizing_res.lots)
                alert.actionable_plan.setdefault("recommended_shares", sizing_res.shares)
                alert.actionable_plan.setdefault(
                    "capital_at_risk",
                    f"₹{sizing_res.risk_amount:,.0f} ({sizing_res.risk_pct:.1f}% risk)",
                )
    except Exception as e:
        logger.debug(f"[AutoAlertEngine] Position sizing calculation failed: {e}")

    if alert.no_chase_boundary is None and alert.ltp and alert.ltp > 0:
        plan = alert.actionable_plan if isinstance(alert.actionable_plan, dict) else {}
        met = alert.metrics if isinstance(alert.metrics, dict) else {}
        raw_nc = (
            plan.get("no_chase_boundary")
            or met.get("no_chase_boundary")
            or met.get("no_chase_limit")
        )
        if isinstance(raw_nc, str):
            c_nc = re.sub(r"[^\d.]", "", raw_nc)
            if c_nc:
                try:
                    alert.no_chase_boundary = float(c_nc)
                except ValueError as e:
                    logger.debug(
                        f"[AutoAlertEngine] No chase boundary float conversion suppressed: {e}"
                    )
        elif isinstance(raw_nc, (int, float)) and raw_nc > 0:
            alert.no_chase_boundary = float(raw_nc)

        if alert.no_chase_boundary is None:
            ep_val = float(alert.trigger_level or alert.ltp)
            sl_val = float(alert.stop_loss or 0.0)
            is_bull = alert.direction in ("BULLISH", "LONG", "BUY")
            opt_prem = getattr(alert, "option_premium", None)
            is_opt_cand = bool(
                alert.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
                or (alert.alert_type == "GAMMA_BLAST" and alert.option_type)
                or (
                    opt_prem is not None
                    and abs(alert.ltp - float(opt_prem)) < max(1.0, float(opt_prem) * 0.15)
                )
            )
            if ep_val > 0 and sl_val > 0:
                r_pts = abs(ep_val - sl_val)
                if is_opt_cand:
                    alert.no_chase_boundary = round(ep_val + 0.35 * r_pts, 2)
                elif is_bull:
                    nc_pts = min(0.35 * r_pts, ep_val * 0.008)
                    alert.no_chase_boundary = round(ep_val + nc_pts, 2)
                else:
                    nc_pts = min(0.35 * r_pts, ep_val * 0.008)
                    alert.no_chase_boundary = round(ep_val - nc_pts, 2)

    if alert.no_chase_boundary and isinstance(alert.actionable_plan, dict):
        alert.actionable_plan.setdefault("no_chase_boundary", f"₹{alert.no_chase_boundary:,.1f}")

    # Populate spot_no_chase_boundary on contracted option alerts (fixes 68/77 gap)
    _has_opt_meta = bool(
        getattr(alert, "contract_symbol", None)
        and str(getattr(alert, "contract_symbol")).upper().endswith(("CE", "PE"))
    ) or getattr(alert, "option_type", None) in ("CE", "PE")
    if (
        _has_opt_meta
        and getattr(alert, "spot_no_chase_boundary", None) is None
        and getattr(alert, "underlying_spot", None)
    ):
        try:
            _u_spot = float(alert.underlying_spot)
            _u_sl = float(
                getattr(alert, "structural_spot_sl", None)
                or getattr(alert, "underlying_sl", None)
                or (alert.metrics or {}).get("underlying_sl")
                or 0.0
            )
            if _u_spot > 0:
                _is_bull_s = is_bullish_direction(getattr(alert, "direction", "BULLISH"))
                _s_risk = abs(_u_spot - _u_sl) if _u_sl > 0 else (_u_spot * 0.003)
                _s_nc_pts = min(0.35 * _s_risk, _u_spot * 0.005)
                _spot_nc = round(_u_spot + _s_nc_pts if _is_bull_s else _u_spot - _s_nc_pts, 1)
                alert.spot_no_chase_boundary = _spot_nc
                if isinstance(alert.metrics, dict):
                    alert.metrics.setdefault("spot_no_chase_boundary", _spot_nc)
                if isinstance(alert.actionable_plan, dict):
                    alert.actionable_plan.setdefault("spot_no_chase_boundary", _spot_nc)
        except (TypeError, ValueError) as exc_snc:
            logger.debug(f"[AutoAlertEngine] spot_no_chase_boundary derivation skipped: {exc_snc}")


def run_pre_scrutiny_record_stages(
    alert: Any,
    *,
    clean_target: str,
    underlying_sym: Optional[str],
    is_sim: bool,
) -> bool:
    """Execute pre-Tier-1 validation, regime hydration, feed integrity, and normalization stages."""
    if not check_session_runway_gate(alert, clean_target=clean_target, is_sim=is_sim):
        return False
    if not hydrate_session_regime_and_cpr(
        alert, clean_target=clean_target, underlying_sym=underlying_sym, is_sim=is_sim
    ):
        return False
    sanitize_alert_headline_and_summary(alert, clean_target=clean_target)
    if not calibrate_broker_provenance_and_feed_integrity(
        alert, clean_target=clean_target, is_sim=is_sim
    ):
        return False
    capture_quant_snapshot_and_noise_floor(alert)
    populate_position_sizing_and_no_chase(alert, clean_target=clean_target)
    return True


def evaluate_post_stop_and_quarantine_gates(
    engine_owner: Any,
    alert: Any,
    *,
    clean_target: str,
    underlying_sym: Optional[str],
    is_sim: bool,
    now_ts: float,
) -> tuple[bool, bool]:
    """Stages 00f-0 through 00f-1d: strike lockout, directional quarantine, failure breaker, and thesis shield.

    Returns `(allowed, is_idx_target)`.
    """
    # 00f-0. Post-Stop Specific Strike Lockout (120-minute anti-revenge trap with structural breakout override)
    if not is_sim and alert.strike and getattr(alert, "option_type", None):
        opt_tag = f"{underlying_sym or clean_target}_{format_strike(alert.strike).replace('.', 'p')}_{alert.option_type.upper()}"
        stopped_t = getattr(engine_owner, "_stopped_strike_quarantine", {}).get(opt_tag, 0.0)
        if not stopped_t and alert.contract_symbol:
            stopped_t = getattr(engine_owner, "_stopped_strike_quarantine", {}).get(
                alert.contract_symbol.upper(), 0.0
            )
        if stopped_t > 0 and (now_ts - stopped_t) < 7200.0:
            metrics_dict = getattr(alert, "metrics", {}) or {}
            sig_list = metrics_dict.get("signals") or []
            is_apex = bool(
                metrics_dict.get("is_apex_confluence")
                or getattr(alert, "confidence", 0) >= 90
                or (metrics_dict.get("conviction_tier") == "APEX_CONFLUENCE")
            )
            is_structural_breakout = any(
                s
                in (
                    "DAY_HIGH_BREAKOUT",
                    "DAY_LOW_BREAKDOWN",
                    "CAMARILLA_H4_BREAKOUT",
                    "CAMARILLA_L4_BREAKDOWN",
                    "INSTITUTIONAL_EXPANSION_THRUST",
                )
                for s in sig_list
            )
            if (is_structural_breakout or is_apex) and (now_ts - stopped_t) >= 900.0:
                logger.info(
                    f"[AutoAlertEngine] 🚀 Strike Lockout Override for {opt_tag}: "
                    f"Post-stop quarantine bypassed after {(now_ts - stopped_t) / 60:.1f}m due to verified structural breakout / Apex confluence."
                )
            else:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Post-Stop Strike Lockout ACTIVE for {opt_tag}: "
                    f"Exact strike stopped out {(now_ts - stopped_t) / 60:.1f}m ago (< 120m lockout). "
                    f"Suppressing repeat loss trap."
                )
                return False, False

    # 00f. Directional Quarantine Gate (Post-Invalidation / Post-Stop Whipsaw Shield)
    quarantine_keys = [clean_target]
    if underlying_sym and underlying_sym != clean_target:
        quarantine_keys.append(underlying_sym)

    for qk in quarantine_keys:
        if not is_sim and qk in getattr(engine_owner, "_directional_quarantine", {}):
            inval_time, inval_dir = engine_owner._directional_quarantine[qk]
            elapsed_quarantine = time.time() - inval_time

            if alert.direction != inval_dir and elapsed_quarantine < _OPPOSING_QUARANTINE_TTL_SEC:
                is_reversal_flip = False
                spot_val = float(alert.underlying_spot or alert.ltp or 0.0)
                metrics_dict = getattr(alert, "metrics", {}) or {}
                sig_list = metrics_dict.get("signals") or []
                has_sweep_reversal = bool(
                    metrics_dict.get("choch")
                    or metrics_dict.get("mss")
                    or metrics_dict.get("pdl_sweep")
                    or metrics_dict.get("pdh_sweep")
                    or metrics_dict.get("has_structural_sweep")
                    or alert.alert_type in ("SMT_SWEEP", "INDEX_CONTAGION", "TURTLE_SOUP_SWEEP")
                    or any(
                        s
                        in (
                            "PDL_DEMAND_REJECTION",
                            "PDH_SUPPLY_REJECTION",
                            "FAILED_DAY_LOW_BREAKDOWN",
                            "FAILED_DAY_HIGH_BREAKOUT",
                            "VWAP_RECLAIM",
                            "VWAP_BREAKDOWN",
                            "DEMAND_ZONE_SWEEP",
                            "SUPPLY_ZONE_SWEEP",
                        )
                        for s in sig_list
                    )
                )
                if has_sweep_reversal:
                    is_reversal_flip = True
                elif is_bullish_direction(alert.direction):
                    day_low_val = float(metrics_dict.get("day_low") or 0.0)
                    if day_low_val > 0 and spot_val > day_low_val:
                        bounce_pct = (spot_val - day_low_val) / day_low_val * 100.0
                        if bounce_pct >= 0.15:
                            is_reversal_flip = True
                elif is_bearish_direction(alert.direction):
                    day_high_val = float(metrics_dict.get("day_high") or 0.0)
                    if day_high_val > 0 and spot_val < day_high_val:
                        drop_pct = (day_high_val - spot_val) / day_high_val * 100.0
                        if drop_pct >= 0.15:
                            is_reversal_flip = True

                if is_reversal_flip:
                    logger.info(
                        f"[AutoAlertEngine] 🔄 Dynamic Reversal Override: Bypassing opposing quarantine for {qk} "
                        f"{alert.direction} setup — verified structural reversal active."
                    )
                    try:
                        if qk in engine_owner._directional_quarantine:
                            del engine_owner._directional_quarantine[qk]
                    except Exception as e_del:
                        logger.debug(
                            "[AutoAlertEngine] Error clearing directional quarantine for %s: %s",
                            qk,
                            e_del,
                        )
                else:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Directional Quarantine Active for {qk}: "
                        f"Suppressed opposing {alert.direction} alert ({alert.alert_type}). "
                        f"{inval_dir} view was invalidated {elapsed_quarantine / 60:.1f}m ago (< 20.0m quarantine). "
                        f"Protecting trader from chop whipsaw."
                    )
                    return False, False

            if alert.direction == inval_dir and elapsed_quarantine < _SAME_DIR_LOCKOUT_TTL_SEC:
                metrics_dict = getattr(alert, "metrics", {}) or {}
                sig_list = metrics_dict.get("signals") or []
                is_apex = bool(
                    metrics_dict.get("is_apex_confluence")
                    or getattr(alert, "confidence", 0) >= 90
                    or (metrics_dict.get("conviction_tier") == "APEX_CONFLUENCE")
                )
                is_structural_breakout = bool(
                    any(
                        s
                        in (
                            "DAY_HIGH_BREAKOUT",
                            "DAY_LOW_BREAKDOWN",
                            "CAMARILLA_H4_BREAKOUT",
                            "CAMARILLA_L4_BREAKDOWN",
                            "INSTITUTIONAL_EXPANSION_THRUST",
                            "TREND_DAY_PULLBACK",
                        )
                        for s in sig_list
                    )
                    or (alert.alert_type in ("TREND_DAY_PULLBACK", "ORB_BREAKOUT", "ORB_BREAKDOWN"))
                )
                _rv_rs = metrics_dict.get("rvol")
                rvol_val = float(_rv_rs) if _rv_rs not in (None, "") else 0.0
                if (is_structural_breakout or is_apex) and (rvol_val >= 1.25 or is_apex):
                    logger.info(
                        f"[AutoAlertEngine] 🚀 Structural Breakout Override: Bypassing same-direction post-stop "
                        f"lockout for {qk} {alert.direction} ({alert.alert_type}) — confirmed trend expansion active."
                    )
                else:
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Post-Stop Lockout Active for {qk}: "
                        f"Suppressed repeat {alert.direction} alert ({alert.alert_type}). "
                        f"Prior {inval_dir} trade was stopped out {elapsed_quarantine / 60:.1f}m ago (< 30.0m lockout). "
                        f"Preventing post-stop revenge churn."
                    )
                    return False, False

    is_idx_target = (clean_target in FNO_INDEX_ROOTS) or (underlying_sym in FNO_INDEX_ROOTS)

    # 00f-1b. Consecutive Directional Failure Circuit Breaker Gate
    if not is_sim and not is_idx_target:
        check_dir_keys = [(clean_target, (alert.direction or "").upper())]
        if underlying_sym and underlying_sym != clean_target:
            check_dir_keys.append((underlying_sym, (alert.direction or "").upper()))
        for d_key in check_dir_keys:
            failures = [
                t
                for t in getattr(engine_owner, "_directional_failure_history", {}).get(d_key, [])
                if (now_ts - t) < 2700.0
            ]
            if len(failures) >= 2:
                last_fail = max(failures)
                elapsed_fail = now_ts - last_fail
                if elapsed_fail < 2700.0:
                    is_apex = bool(
                        (alert.metrics or {}).get("is_apex_confluence")
                        or getattr(alert, "confidence", 0) >= 90
                        or ((alert.metrics or {}).get("conviction_tier") == "APEX_CONFLUENCE")
                    )
                    rvol_val = float(
                        (alert.metrics or {}).get("tod_rvol")
                        or (alert.metrics or {}).get("rvol")
                        or 1.0
                    )
                    if is_apex or rvol_val >= 2.5:
                        logger.info(
                            f"[AutoAlertEngine] 🚀 Directional Failure Override for {d_key[0]} ({alert.direction}): "
                            f"Bypassed directional breaker due to verified Apex/Volume."
                        )
                    else:
                        logger.warning(
                            f"[AutoAlertEngine] 🛡️ Directional Failure Circuit Breaker ACTIVE for {d_key[0]} ({alert.direction}): "
                            f"{len(failures)} failures in the last 45m (last {elapsed_fail / 60:.1f}m ago). "
                            f"Suppressing new {alert.direction} alert ({alert.alert_type}). Protecting trader from repeat losses."
                        )
                        return False, is_idx_target

    # 00f-1c. Predator Index Directional Attempt Cap
    if not is_sim and is_idx_target:
        idx_name = clean_target if clean_target in FNO_INDEX_ROOTS else underlying_sym
        today_start_ts = (
            datetime.combine(datetime.now(IST).date(), datetime.min.time())
            .replace(tzinfo=IST)
            .timestamp()
        )
        idx_d_key = (idx_name, (alert.direction or "").upper())
        raw_fails = getattr(engine_owner, "_directional_failure_history", {}).get(idx_d_key, [])
        recent_idx_fails = [
            t
            for t in raw_fails
            if (now_ts - t) < 3600.0
            or (t >= today_start_ts and os.environ.get("CHANAKYA_TESTING") == "1")
        ]
        if len(recent_idx_fails) >= 2:
            last_idx_fail = max(recent_idx_fails)
            elapsed_idx_fail = now_ts - last_idx_fail
            is_lockout_active = (elapsed_idx_fail < 3600.0) or (
                os.environ.get("CHANAKYA_TESTING") == "1"
            )
            if is_lockout_active:
                is_apex = bool(
                    (alert.metrics or {}).get("is_apex_confluence")
                    or getattr(alert, "confidence", 0) >= 90
                    or ((alert.metrics or {}).get("conviction_tier") == "APEX_CONFLUENCE")
                )
                rvol_val = float(
                    (alert.metrics or {}).get("tod_rvol")
                    or (alert.metrics or {}).get("rvol")
                    or 1.0
                )
                huge_vol = rvol_val >= 2.5
                if is_apex or huge_vol:
                    override_reason = (
                        "Apex Confluence"
                        if is_apex
                        else f"Huge Volume (RVOL {rvol_val:.1f}x >= 2.5x)"
                    )
                    logger.info(
                        f"[AutoAlertEngine] 🚀 Predator Attempt Override: 1-hour index lockout bypassed for {idx_name} "
                        f"({alert.direction}) due to verified {override_reason}."
                    )
                else:
                    msg = (
                        f"[AutoAlertEngine] 🛡️ Predator Index Directional Attempt Cap REACHED for {idx_name} ({alert.direction}): "
                        f"{len(recent_idx_fails)} stopped attempts in the last hour. 1-hour directional lock active "
                        f"(elapsed {elapsed_idx_fail / 60:.1f}m < 60m). "
                        f"Suppressing {alert.alert_type} ({alert.symbol}). Halting counter-trend index attempts to preserve capital."
                    )
                    if _should_log_predator_cap_warning(idx_name, str(alert.direction or "")):
                        logger.warning(msg)
                    else:
                        logger.debug(msg)
                    return False, is_idx_target

    # 00f-1d. In-Flight Index Thesis Shield & Pacing Governor
    if not is_sim and is_idx_target:
        idx_name = clean_target if clean_target in FNO_INDEX_ROOTS else underlying_sym
        with engine_owner.lock_guard():

            def _matches_index(a_item: Any) -> bool:
                a_clean = engine_owner._clean_sym(a_item.symbol)
                if a_clean == idx_name:
                    return True
                a_und = (
                    (a_item.metrics or {}).get("underlying")
                    if isinstance(a_item.metrics, dict)
                    else None
                )
                if a_und == idx_name:
                    return True
                if (idx_name and a_clean.startswith(idx_name)) or (
                    idx_name and (getattr(a_item, "contract_symbol", "") or "").startswith(idx_name)
                ):
                    return True
                return False

            active_same_dir_list = [
                a
                for a in engine_owner._alerts
                if _matches_index(a)
                and (a.direction or "").upper() == (alert.direction or "").upper()
                and not a.is_invalidated
                and a.stage not in _TERMINAL_INACTIVE_STAGES
                and a.alert_id != alert.alert_id
            ]
            active_same_dir = next(iter(active_same_dir_list), None)
            if active_same_dir:
                active_atype = active_same_dir.alert_type
                new_atype = alert.alert_type
                existing_confluences = set(
                    (active_same_dir.metrics or {}).get("confluence_detectors") or [active_atype]
                )
                if new_atype != active_atype and new_atype not in existing_confluences:
                    cur_entry = float(
                        getattr(active_same_dir, "initial_entry_premium", 0.0)
                        or active_same_dir.trigger_level
                        or active_same_dir.ltp
                        or 0.0
                    )
                    cur_ltp = float(getattr(active_same_dir, "ltp", 0.0) or cur_entry)
                    cur_pnl = float(getattr(active_same_dir, "pnl_pct", 0.0) or 0.0)
                    is_deep_drawdown = cur_pnl <= -2.0 or (
                        cur_entry > 0 and cur_ltp < (cur_entry * 0.98)
                    )
                    if is_deep_drawdown:
                        logger.info(
                            f"[AutoAlertEngine] 🛡️ Confluence boost suppressed for {active_same_dir.symbol}: "
                            f"Active trade is in drawdown ({cur_pnl:+.1f}%, LTP ₹{cur_ltp} vs Entry ₹{cur_entry})."
                        )
                        return False, is_idx_target

                    existing_confluences.add(new_atype)
                    if not isinstance(active_same_dir.metrics, dict):
                        active_same_dir.metrics = {}
                    active_same_dir.metrics["confluence_detectors"] = sorted(
                        list(existing_confluences)
                    )
                    active_same_dir.metrics["is_apex_confluence"] = True
                    active_same_dir.metrics["conviction_tier"] = "APEX_CONFLUENCE"
                    prev_conf = float(active_same_dir.confidence or 0.0)
                    _details_a = getattr(active_same_dir, "details", None)
                    _base_a = (
                        int(_details_a["_raw_base_confidence"])
                        if isinstance(_details_a, dict)
                        and _details_a.get("_raw_base_confidence") is not None
                        else int(active_same_dir.confidence or 0)
                    )
                    _details_in = getattr(alert, "details", None)
                    _base_in = (
                        int(_details_in["_raw_base_confidence"])
                        if isinstance(_details_in, dict)
                        and _details_in.get("_raw_base_confidence") is not None
                        else int(alert.confidence or 0)
                    )
                    boosted_conf = cap_apex_confluence_confidence(
                        active_same_dir,
                        max(_base_a, _base_in) + 5,
                        apply_cb=True,
                    )
                    active_same_dir.confidence = boosted_conf
                    existing_signals = set((active_same_dir.metrics or {}).get("signals") or [])
                    new_signals = set((alert.metrics or {}).get("signals") or [new_atype])
                    active_same_dir.metrics["signals"] = sorted(
                        list(existing_signals | new_signals)
                    )
                    if hasattr(active_same_dir, "record_audit"):
                        active_same_dir.record_audit(
                            "APEX_CONFLUENCE_UPGRADE",
                            f"Multi-detector confluence confirmed by {new_atype}. Conviction boosted to {boosted_conf}%.",
                            actor="APEX_ARBITRATOR",
                            details={
                                "added_detector": new_atype,
                                "total_confluences": len(existing_confluences),
                                "confluence_detectors": active_same_dir.metrics[
                                    "confluence_detectors"
                                ],
                                "new_confidence": boosted_conf,
                            },
                        )
                    logger.info(
                        f"[AutoAlertEngine] ⚡ APEX CONFLUENCE UPGRADE for {idx_name}: "
                        f"Active alert {active_same_dir.alert_id} ({active_atype}) confirmed by {new_atype}! "
                        f"Confidence upgraded to {boosted_conf}%, conviction_tier=APEX_CONFLUENCE."
                    )
                    try:
                        from web.sse import event_bus

                        event_bus.publish_sync("alert", active_same_dir.to_dict())
                    except Exception as _e_sse:
                        logger.debug(
                            f"[AutoAlertEngine] SSE confluence upgrade broadcast error: {_e_sse}"
                        )
                    engine_owner._save()
                    from engine.pipeline.engine_parts.admission_dedup_consolidation import (
                        maybe_dispatch_upgraded_alert_to_telegram,
                    )

                    maybe_dispatch_upgraded_alert_to_telegram(
                        engine_owner, active_same_dir, prev_conf, float(boosted_conf)
                    )
                    return False, is_idx_target

                strike_diff = (
                    abs(alert.strike - active_same_dir.strike)
                    if (alert.strike and active_same_dir.strike)
                    else 0.0
                )
                ref_strike = max(1.0, active_same_dir.strike or alert.strike or 1.0)
                strike_diff_pct = strike_diff / ref_strike
                is_adjacent_strike = bool(
                    strike_diff > 0 and (strike_diff_pct <= 0.015 or strike_diff <= 100)
                )
                is_same_or_drift = (
                    is_adjacent_strike
                    or (
                        alert.strike
                        and active_same_dir.strike
                        and alert.strike == active_same_dir.strike
                    )
                    or (
                        alert.contract_symbol
                        and alert.contract_symbol == active_same_dir.contract_symbol
                    )
                )
                if is_same_or_drift:
                    if not isinstance(active_same_dir.metrics, dict):
                        active_same_dir.metrics = {}
                    rel_strikes = active_same_dir.metrics.setdefault("related_strikes", [])
                    c_tag = alert.contract_symbol or (
                        f"{alert.strike}{alert.option_type}" if alert.strike else ""
                    )
                    if c_tag and c_tag not in rel_strikes:
                        rel_strikes.append(c_tag)
                    logger.info(
                        f"[AutoAlertEngine] 🛡️ In-Flight Index Thesis Shield for {idx_name}: "
                        f"Active {active_same_dir.direction} alert running ({active_same_dir.alert_id}, {active_same_dir.contract_symbol or active_same_dir.symbol}). "
                        f"Suppressing concurrent strike-drift duplicate alert ({alert.alert_id}, {alert.contract_symbol or alert.symbol})."
                    )
                    engine_owner._save()
                    return False, is_idx_target

    return True, is_idx_target


_FAST_SCALP_ALERT_TYPES: tuple[str, ...] = (
    "INDEX_MICRO_SCALP",
    "MTF_OTE_STOCH_SCALP",
    "PREDATOR_SWEEP",
    "LIQUIDITY_INVERSION",
    "OPENING_DRIVE_IGNITION",
)


def record_candidates_with_budget(
    engine_owner: Any,
    candidates: list[Any],
    *,
    effective_timeout: float = 10.0,
    label: str = "",
    on_recorded: Any = None,
) -> list[Any]:
    """Record highest-conviction candidate alerts first within a strict post-pool deadline."""
    import time as _t_mod

    if not candidates:
        return []
    candidates_sorted = sorted(
        [c for c in candidates if c is not None],
        key=lambda a: float(getattr(a, "confidence", 0) or 0),
        reverse=True,
    )
    if not candidates_sorted:
        return []

    pool_tls = getattr(engine_owner, "_pool_tls", None)
    outer_deadline = getattr(pool_tls, "deadline", None) if pool_tls is not None else None
    record_deadline = _t_mod.monotonic() + max(4.0, min(10.0, float(effective_timeout) * 0.75))
    if outer_deadline is not None:
        record_deadline = min(record_deadline, float(outer_deadline) - 10.0)

    found: list[Any] = []
    for idx_cand, alert in enumerate(candidates_sorted):
        if outer_deadline is not None and _t_mod.monotonic() >= (float(outer_deadline) - 10.0):
            logger.debug(
                f"[AutoAlertEngine] {label} outer scan budget guard reached before {idx_cand}/{len(candidates_sorted)} candidates"
            )
            break
        if idx_cand > 0 and _t_mod.monotonic() >= record_deadline:
            logger.debug(
                f"[AutoAlertEngine] {label} recording budget reached after {idx_cand}/{len(candidates_sorted)} candidates"
            )
            break
        if engine_owner.record_alert(alert):
            found.append(alert)
            if on_recorded is not None:
                try:
                    on_recorded(alert)
                except Exception as e_cb:
                    logger.debug(f"[AutoAlertEngine] {label} on_recorded hook skipped: {e_cb}")
    return found


def resolve_cycle_scrutiny_timeout(engine_owner: Any, alert: Any) -> tuple[float, bool]:
    """
    Bound synchronous Tier-2 Fast-LLM scrutiny strictly to cycle finalists.
    Fast scalps, active-cooldown states, low-budget tails, and post-budget candidates
    evaluate Tier-1 deterministic vetoes synchronously (timeout=0.0).
    """
    import time as _t_mod

    atype = str(getattr(alert, "alert_type", "") or "")
    is_fast_scalp = atype in _FAST_SCALP_ALERT_TYPES
    base_timeout = 2.5 if is_fast_scalp else 7.5

    try:
        from engine.llm_deadline import is_label_in_cooldown

        if is_label_in_cooldown("alert-scrutiny"):
            # Skip waiting AND skip async enqueue + finalist slot burn while all providers cool down.
            return 0.0, False
    except Exception as e_cd:
        logger.debug(f"[RecordStages] LLM cooldown probe skipped: {e_cd}")

    if os.environ.get("CHANAKYA_ASYNC_TIER2_SCRUTINY", "").strip() == "1":
        return 0.0, True

    outer_dl = getattr(getattr(engine_owner, "_pool_tls", None), "deadline", None)
    if outer_dl is None:
        return base_timeout, False

    rem_outer = float(outer_dl) - _t_mod.monotonic()
    if is_fast_scalp:
        return 0.0, True
    if rem_outer < 4.5 or float(getattr(alert, "confidence", 0) or 0) < 70.0:
        return 0.0, True

    cycle_budget = getattr(engine_owner, "_cycle_llm_scrutiny_budget", None)
    cycle_lock = getattr(engine_owner, "_cycle_llm_scrutiny_lock", None)
    if isinstance(cycle_budget, list) and cycle_lock is not None:
        with cycle_lock:
            if cycle_budget[0] > 0:
                cycle_budget[0] -= 1
                return min(base_timeout, max(1.5, rem_outer - 2.0)), False
        return 0.0, True
    return min(base_timeout, max(1.5, rem_outer - 1.5)), False
