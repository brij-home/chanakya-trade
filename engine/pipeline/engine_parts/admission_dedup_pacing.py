"""
engine/pipeline/engine_parts/admission_dedup_pacing.py — Daily/hourly pacing limits and market-cap/sector diversity caps.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any, Optional

from config.constants import (
    IST,
)
from engine.pipeline.engine_parts._facade import aae_facade

if TYPE_CHECKING:
    pass

logger = logging.getLogger("engine.auto_alert_engine")


class EngineAdmissionDedupPacingMixin:
    def _adm_dedup_pacing(self, state: Any) -> Optional[bool]:
        alert = state.alert
        clean_target = state.clean_target
        get_stock_sector = state.get_stock_sector
        is_index_trade = state.is_index_trade
        is_locked = state.is_locked
        is_sim = state.is_sim
        lock_reason = state.lock_reason
        pattern_learning_engine = state.pattern_learning_engine
        sec_id = state.sec_id
        sec_name = state.sec_name
        to_dispatch = state.to_dispatch
        if not is_sim and alert.stage in ("IGNITED", "EARLY_WARNING") and not is_index_trade:
            try:
                from analysis.universe import get_stock_sector

                sec_id, sec_name = get_stock_sector(clean_target)

                if sec_id and sec_id not in (
                    "index",
                    "general",
                    "commodities",
                    "currencies",
                    "crypto",
                    "broad_market",
                ):
                    if not isinstance(alert.metrics, dict):
                        alert.metrics = {}

                    alert.metrics["sector_id"] = sec_id

                    alert.metrics["sector_name"] = sec_name

                    # Count active trades in this sector

                    active_sec_count = 0

                    for a in self._get_active_alerts_unlocked():
                        if a.alert_id != alert.alert_id and a.is_active and not a.is_invalidated:
                            if a.stage in (
                                "IGNITED",
                                "EARLY_WARNING",
                                "ACTIVE",
                                "TRAILING_UPDATE",
                            ):
                                a_sec = (a.metrics or {}).get("sector_id")

                                if a_sec == sec_id:
                                    active_sec_count += 1

                    if active_sec_count >= 2:
                        alert.metrics["sector_cluster_cap_reached"] = True

                        alert.metrics["sector_concurrency_count"] = active_sec_count

                        alert.metrics["sector_concurrency_note"] = (
                            f"Sector cluster limit reached ({sec_name}: {active_sec_count} active). "
                            f"Defined-risk hedge/spread recommended."
                        )

                        if alert.actionable_plan and isinstance(alert.actionable_plan, dict):
                            alert.actionable_plan["sector_concurrency_warning"] = alert.metrics[
                                "sector_concurrency_note"
                            ]

                            alert.actionable_plan["execution_style_mandate"] = (
                                "HEDGED_SPREAD_MANDATORY"
                            )

                        logger.info(
                            f"[AutoAlertEngine] ⚠️ Sector concurrency limit for {sec_name} reached "
                            f"({active_sec_count} active). Defined-risk hedge attached."
                        )

            except Exception as _e_sec:
                logger.debug(f"[AutoAlertEngine] Sector concurrency check error: {_e_sec}")

        # 2bc. Strict 'On/Before Time' No-Chase Guard:

        # Disqualify setups where the market price has already run past the defined no-chase boundary.

        if (
            not is_sim
            and not to_dispatch
            and alert.no_chase_boundary
            and alert.ltp > 0
            and alert.stage in ("IGNITED", "EARLY_WARNING")
        ):
            is_plan_opt = (alert.actionable_plan or {}).get("instrument_type") == "OPTION"

            is_opt_prem = aae_facade().is_alert_option_premium_level(alert) or (
                is_plan_opt
                and alert.option_premium
                and abs(alert.trigger_level - alert.option_premium) < 0.01
            )

            act_str = str((alert.actionable_plan or {}).get("action", "")).strip().upper()

            if is_opt_prem:
                # In option premium space (trading contract premium), long option buys (CE or PE)
                # profit on premium expansion upwards; only net option sellers profit on premium dropping.
                is_short_pos = (
                    act_str.startswith("SELL") or "SHORT" in act_str or "WRITE" in act_str
                ) and "BUY" not in act_str
            elif act_str.startswith("SELL") or "SHORT" in act_str or "WRITE" in act_str:
                is_short_pos = True
            elif act_str in ("BUY_PE", "BUY_PUT"):
                # Buying a put while tracking underlying spot: underlying target is downward
                is_short_pos = True
            elif alert.target_level > 0 and alert.target_level != alert.trigger_level:
                is_short_pos = alert.target_level < alert.trigger_level
            else:
                is_short_pos = alert.direction in ("BEARISH", "SHORT", "SELL")

            if not is_short_pos and alert.ltp > alert.no_chase_boundary:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Disqualified chased entry for {clean_target} ({alert.alert_type}): "
                    f"LTP ₹{alert.ltp:,.1f} has surged past no-chase boundary ₹{alert.no_chase_boundary:,.1f}."
                )

                return False

            elif is_short_pos and alert.ltp < alert.no_chase_boundary:
                logger.info(
                    f"[AutoAlertEngine] 🛑 Disqualified chased short entry for {clean_target} ({alert.alert_type}): "
                    f"LTP ₹{alert.ltp:,.1f} has dropped past short no-chase boundary ₹{alert.no_chase_boundary:,.1f}."
                )

                return False

        # 2c. Learning Engine Invalidation Lockout Gate:

        # Prevent re-triggering on assets that were stopped out / invalidated in the current session

        if not is_sim and not to_dispatch:
            try:
                from engine.learning_engine import (
                    is_alert_exempt_from_symbol_lockout,
                    pattern_learning_engine,
                )

                if not is_alert_exempt_from_symbol_lockout(alert):
                    is_locked, lock_reason = pattern_learning_engine.is_symbol_locked_out(
                        clean_target, direction=alert.direction, ltp=alert.ltp
                    )

                    if is_locked:
                        logger.info(
                            f"[AutoAlertEngine] 🛑 Suppressed alert for {clean_target} ({alert.direction}): "
                            f"Negative learning lockout active ({lock_reason})"
                        )

                        return False

            except Exception as e:
                logger.debug(f"[AutoAlertEngine] Error checking learning lockout: {e}")

        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "is_plan_opt" in locals():
            state.is_plan_opt = locals()["is_plan_opt"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "to_dispatch" in locals():
            state.to_dispatch = locals()["to_dispatch"]
        return None

    def _adm_quality_and_hierarchy(self, state: Any) -> Optional[bool]:
        """Run heavy Quality Gate & Hierarchical Pipeline evaluations outside self._lock."""
        alert = state.alert
        clean_target = state.clean_target
        is_sim = state.is_sim
        if state.to_dispatch:
            return None

        # 2bg. Institutional Quality Gate & Hard Veto Matrix:

        # Enforces zero-noise institutional filtering:

        # - Headroom & Opposing Barrier Collision Veto (R:R < 1:1.8 floor rejected)

        # - Time-of-Day Theta Trap Veto (Lunchtime & EOD)

        # - Multi-Timeframe Trend & VWAP Anchor Alignment

        # - Session Trap Pivot Memory Proximity

        # - 3-Tier Conviction Classification (APEX / HIGH / DEFINED_RISK / REJECTED)

        if not is_sim and alert.stage in ("IGNITED", "EARLY_WARNING"):
            try:
                from engine.quality_gate import evaluate_institutional_quality_gate

                q_verdict = evaluate_institutional_quality_gate(alert, current_ltp=alert.ltp)

                if q_verdict.is_vetoed:
                    alert.record_audit(
                        event_type="QUALITY_GATE_VETOED",
                        message=q_verdict.veto_reason,
                        actor="QUALITY_GATE",
                        details=q_verdict.to_dict(),
                    )

                    logger.info(
                        f"[AutoAlertEngine] 🛑 Quality Gate Veto for {clean_target} ({alert.alert_type}): "
                        f"{q_verdict.veto_reason}"
                    )

                    return False

                # Attach verdict attributes

                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}

                alert.metrics["conviction_tier"] = q_verdict.conviction_tier

                alert.metrics["quality_gate_verdict"] = q_verdict.to_dict()

                if q_verdict.execution_mandate == "HEDGED_SPREAD_MANDATORY":
                    alert.metrics["execution_style_mandate"] = "HEDGED_SPREAD_MANDATORY"

                    if not alert.actionable_plan or not isinstance(alert.actionable_plan, dict):
                        alert.actionable_plan = {}

                    alert.actionable_plan["execution_style_mandate"] = "HEDGED_SPREAD_MANDATORY"

                    alert.actionable_plan["hedged_spread_required"] = True

                    try:
                        from engine.defined_risk_spreads import build_defined_risk_spread
                        from engine.index_payoff_router import select_optimal_index_payoff

                        is_bear = alert.direction in (
                            "BEARISH",
                            "SHORT",
                            "SELL",
                        ) or getattr(alert, "option_type", "") in ("PE", "PUT")

                        _metrics = getattr(alert, "metrics", {}) or {}
                        _vrp_cur = _metrics.get("vrp")
                        _ts_slope = _metrics.get("term_structure_slope")
                        _gex_cur = str(
                            _metrics.get("net_gex_regime")
                            or _metrics.get("gamma_regime")
                            or _metrics.get("gex_regime")
                            or ""
                        ).upper()
                        _zero_g = _metrics.get("zero_gamma_level") or _metrics.get(
                            "gex_flip_strike"
                        )
                        _dte_cur = (
                            _metrics.get("dte")
                            if _metrics.get("dte") is not None
                            else getattr(alert, "dte", 5)
                        )
                        _is_evt_cur = bool(_metrics.get("is_event_window", False))
                        _vix_cur = _metrics.get("india_vix") or _metrics.get("vix")
                        _is_comp = bool(
                            _metrics.get("kc_squeeze_on")
                            or _metrics.get("nr7")
                            or _metrics.get("is_compressed")
                        )

                        _payoff_rec = select_optimal_index_payoff(
                            symbol=str(alert.symbol),
                            direction=str(alert.direction),
                            alert_type=str(alert.alert_type or ""),
                            spot=float(
                                (alert.underlying_spot or 0.0)
                                or _metrics.get("spot_at_sweep")
                                or _metrics.get("spot")
                                or 0.0
                            ),
                            vix=float(_vix_cur) if _vix_cur else None,
                            vrp=float(_vrp_cur) if _vrp_cur is not None else None,
                            term_structure_slope=float(_ts_slope)
                            if _ts_slope is not None
                            else None,
                            gex_regime=_gex_cur,
                            zero_gamma_level=float(_zero_g) if _zero_g else None,
                            dte=int(_dte_cur if _dte_cur is not None else 5),
                            is_event_window=_is_evt_cur,
                            is_compressed=_is_comp,
                            mandate_spread=True,
                            build_spread_preview=False,
                        )
                        spread_strat = (
                            _payoff_rec.structure
                            if _payoff_rec.structure != "NAKED_OPTION"
                            else ("BEAR_PUT_SPREAD" if is_bear else "BULL_CALL_SPREAD")
                        )
                        alert.metrics["optimal_payoff"] = _payoff_rec.to_dict()

                        # Resolve true underlying spot — NEVER use option premium as proxy.

                        # Priority: underlying_spot → metrics.spot_at_sweep → day_high →

                        #           sibling_spot → metrics.spot

                        # Guard: spot_p must be > 1000 to be a real index/equity price.

                        spot_p = float(
                            (alert.underlying_spot or 0.0)
                            or _metrics.get("spot_at_sweep")
                            or _metrics.get("day_high")
                            or _metrics.get("sibling_spot")
                            or _metrics.get("spot")
                            or 0.0
                        )

                        clean_sym_for_spot = aae_facade().canonical_alert_symbol(alert.symbol)
                        is_idx_spot = clean_sym_for_spot in (
                            "NIFTY",
                            "BANKNIFTY",
                            "FINNIFTY",
                            "MIDCPNIFTY",
                            "SENSEX",
                            "BANKEX",
                        )
                        is_invalid_spot = (
                            spot_p <= 0
                            or (is_idx_spot and spot_p < 5000)
                            or (not is_idx_spot and spot_p < 5.0)
                        )

                        if is_invalid_spot:
                            logger.warning(
                                f"[AutoAlertEngine] Skipping hedge spread for {alert.alert_id}: "
                                f"could not resolve a valid underlying spot (got {spot_p!r}). "
                                f"underlying_spot={alert.underlying_spot!r}, "
                                f"metrics.spot_at_sweep={_metrics.get('spot_at_sweep')!r}"
                            )

                        else:
                            # Resolve primary strike & premium ONLY when this alert actually carries
                            # an options contract leg — never pass underlying stock/futures entry_price
                            # as an ATM option premium.

                            _primary_strike = float(getattr(alert, "strike", None) or 0) or None

                            _opt_prem_raw = getattr(alert, "option_premium", None)
                            if _opt_prem_raw and float(_opt_prem_raw) > 0:
                                _primary_prem = float(_opt_prem_raw)
                            elif _primary_strike and getattr(alert, "entry_price", None):
                                _ep = float(getattr(alert, "entry_price", 0) or 0)
                                _primary_prem = _ep if (_ep > 0 and _ep < spot_p * 0.45) else None
                            else:
                                _primary_prem = None

                            _spread_exp = getattr(alert, "expiry_date", None)
                            _spread_dte = 7
                            if _spread_exp:
                                try:
                                    from datetime import date as _s_date

                                    _exp_d = _s_date.fromisoformat(str(_spread_exp)[:10])
                                    _spread_dte = max(
                                        1, (_exp_d - aae_facade().datetime.now(IST).date()).days
                                    )
                                except Exception as e_exp_parse:
                                    logger.debug(
                                        f"[AutoAlertEngine] Spread expiry parse fallback: {e_exp_parse}"
                                    )
                                    _spread_dte = 7

                            spread_obj = build_defined_risk_spread(
                                underlying=clean_sym_for_spot,
                                spot_price=spot_p,
                                strategy=spread_strat,
                                dte=_spread_dte,
                                primary_strike=_primary_strike,
                                primary_premium=_primary_prem,
                                expiry_date=_spread_exp,
                            )

                            _min_spread_rr = (
                                0.25
                                if str(getattr(spread_obj, "flow_type", "") or "").upper()
                                == "NET_CREDIT"
                                else 0.60
                            )
                            _is_viable_spread = bool(
                                spread_obj
                                and spread_obj.max_profit > 0
                                and spread_obj.risk_reward_ratio >= _min_spread_rr
                            )
                            if _is_viable_spread:
                                from engine.defined_risk_spreads import (
                                    annotate_spread_net_delta_and_scalp_viability,
                                )

                                _sp_dict = spread_obj.to_dict()
                                _is_scalp_sp = (
                                    str(getattr(alert, "time_horizon", "") or "").upper() == "SCALP"
                                    or "MICRO_SCALP"
                                    in str(getattr(alert, "alert_type", "") or "").upper()
                                )
                                _nd = annotate_spread_net_delta_and_scalp_viability(
                                    spread_obj,
                                    _sp_dict,
                                    spot_price=spot_p,
                                    dte=_spread_dte,
                                    is_scalp=_is_scalp_sp,
                                )
                                if _is_scalp_sp and _nd is not None and abs(_nd) < 0.22:
                                    alert.actionable_plan["execution_style_mandate"] = (
                                        "SIZE_HAIRCUT_50PCT"
                                    )
                                    alert.actionable_plan["hedged_spread_required"] = False
                                    alert.actionable_plan["risk_mandate_note"] = (
                                        f"Multi-week debit spread ({_spread_dte} DTE, "
                                        f"Net Delta {_nd:+.2f}) loses fast-scalp convexity; "
                                        f"execute naked option at 50% size with strict SL."
                                    )
                                    alert.metrics["execution_style_mandate"] = "SIZE_HAIRCUT_50PCT"

                                alert.metrics["hedged_spread"] = _sp_dict

                                alert.actionable_plan["hedged_spread"] = _sp_dict

                                alert.actionable_plan["recommended_action"] = (
                                    f"Execute {spread_obj.strategy_name}: {spread_obj.thesis}"
                                )
                            elif spread_obj:
                                alert.metrics["hedged_spread_unviable"] = True
                                _log_fn = logger.info if is_idx_spot else logger.debug
                                _log_fn(
                                    f"[AutoAlertEngine] Skipped unviable optional hedged spread for {alert.alert_id}: "
                                    f"max_profit={spread_obj.max_profit:.2f}, rr={spread_obj.risk_reward_ratio:.2f}"
                                )

                    except Exception as _e_spread:
                        logger.warning(
                            f"[AutoAlertEngine] Defined risk spread construction failed "
                            f"for {getattr(alert, 'alert_id', '?')}: {_e_spread}",
                            exc_info=True,
                        )

                if (
                    str(getattr(alert, "segment", "") or "").upper() in ("FNO_INDEX", "FNO_STOCK")
                    and "optimal_payoff" not in alert.metrics
                ):
                    try:
                        from engine.index_payoff_router import select_optimal_index_payoff

                        _m_opt = alert.metrics
                        _payoff_std = select_optimal_index_payoff(
                            symbol=str(alert.symbol),
                            direction=str(alert.direction),
                            alert_type=str(alert.alert_type or ""),
                            spot=float((alert.underlying_spot or 0.0) or _m_opt.get("spot") or 0.0),
                            vix=float(_m_opt.get("india_vix") or _m_opt.get("vix"))
                            if (_m_opt.get("india_vix") or _m_opt.get("vix"))
                            else None,
                            vrp=float(_m_opt["vrp"]) if _m_opt.get("vrp") is not None else None,
                            term_structure_slope=float(_m_opt["term_structure_slope"])
                            if _m_opt.get("term_structure_slope") is not None
                            else None,
                            gex_regime=str(
                                _m_opt.get("gamma_regime") or _m_opt.get("net_gex_regime") or ""
                            ),
                            zero_gamma_level=float(_m_opt["zero_gamma_level"])
                            if _m_opt.get("zero_gamma_level")
                            else None,
                            dte=int(_m_opt.get("dte") if _m_opt.get("dte") is not None else 5),
                            is_event_window=bool(_m_opt.get("is_event_window", False)),
                            is_compressed=bool(_m_opt.get("kc_squeeze_on") or _m_opt.get("nr7")),
                            mandate_spread=False,
                            build_spread_preview=False,
                        )
                        alert.metrics["optimal_payoff"] = _payoff_std.to_dict()
                        if _payoff_std.free_roll_trigger_r is not None:
                            alert.metrics["free_roll_trigger_r"] = _payoff_std.free_roll_trigger_r
                    except Exception as _e_pr:
                        logger.debug(f"[AutoAlertEngine] Payoff router advisory note: {_e_pr}")

                if q_verdict.coaching_notes:
                    alert.metrics["coaching_notes"] = q_verdict.coaching_notes

                alert.record_audit(
                    event_type="QUALITY_GATE_PASSED",
                    message=f"Tier: {q_verdict.conviction_tier} | Mandate: {q_verdict.execution_mandate}",
                    actor="QUALITY_GATE",
                    details=q_verdict.to_dict(),
                )

            except Exception as _e_qg:
                logger.debug(f"[AutoAlertEngine] Quality gate evaluation error: {_e_qg}")

        # 2bh. Hierarchical Quantitative Decision Pipeline (3Cs Context -> 5Ws Setup -> Execution How):
        if not is_sim and alert.stage in ("IGNITED", "EARLY_WARNING", "PRIMED"):
            try:
                from engine.pipeline.hierarchical_engine import hierarchical_pipeline

                h_verdict = hierarchical_pipeline.evaluate(alert)
                if not isinstance(alert.metrics, dict):
                    alert.metrics = {}
                alert.metrics["hierarchical_pipeline"] = h_verdict.to_dict()
                alert.metrics["composite_confluence_score"] = h_verdict.composite_confluence_score

                if (
                    not h_verdict.passed
                    and not is_sim
                    and os.environ.get("CHANAKYA_TESTING") != "1"
                ):
                    alert.record_audit(
                        event_type="HIERARCHICAL_PIPELINE_VETOED",
                        message=h_verdict.primary_reason,
                        actor="HIERARCHICAL_PIPELINE",
                        details=h_verdict.to_dict(),
                    )
                    logger.info(
                        f"[AutoAlertEngine] 🛑 Hierarchical Pipeline Veto for {clean_target} ({alert.alert_type}): "
                        f"{h_verdict.primary_reason}"
                    )
                    return False

                alert.record_audit(
                    event_type="HIERARCHICAL_PIPELINE_PASSED",
                    message=h_verdict.summary,
                    actor="HIERARCHICAL_PIPELINE",
                    details=h_verdict.to_dict(),
                )
            except Exception as _e_hp:
                logger.debug(f"[AutoAlertEngine] Hierarchical pipeline evaluation error: {_e_hp}")
        if "clean_target" in locals():
            state.clean_target = locals()["clean_target"]
        if "is_plan_opt" in locals():
            state.is_plan_opt = locals()["is_plan_opt"]
        if "is_sim" in locals():
            state.is_sim = locals()["is_sim"]
        if "to_dispatch" in locals():
            state.to_dispatch = locals()["to_dispatch"]
        return None
