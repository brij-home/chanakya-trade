"""
engine/pipeline/gate_evaluator.py
─────────────────────────────────
Unified Gate Evaluator consolidating SignalPolicy, ConfidenceCalibrator,
Meta-Labeler Half-Kelly 0-lot cost gate, and CoherenceGate.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass
from typing import Any, Optional

from engine.confidence_calibrator import (
    CalibratedConfidenceReport,
    calibrate_alert_confidence,
)
from engine.meta_labeler import MetaLabelPrediction, score_meta_label_and_kelly
from engine.signal_policy import (
    CandidatePolicyResult,
    build_policy_context_from_alert,
    evaluate_candidate_policy,
)

logger = logging.getLogger("engine.pipeline.gate_evaluator")


@dataclass
class UnifiedGateDecision:
    policy_result: CandidatePolicyResult
    calibration_report: CalibratedConfidenceReport
    meta_prediction: MetaLabelPrediction
    accepted: bool
    recommended_lots: int
    reason: str
    tournament_governance: str = "UNCALIBRATED"
    staged_rr: Optional[dict[str, Any]] = None
    shadow_quarantined: bool = False
    quarantine_reason: str = ""
    tournament_family: str = ""
    research_meta_prediction: Optional[MetaLabelPrediction] = None
    bandit_weight: float = 1.0
    bandit_stage: str = "NORMAL"
    abstain_recommended: bool = False
    conformal_interval: Optional[tuple[float, float]] = None
    directional_regime: str = "UNAVAILABLE"
    regime_size_multiplier: float = 1.0
    recommended_vehicle: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "recommended_lots": self.recommended_lots,
            "reason": self.reason,
            "tournament_governance": self.tournament_governance,
            "tournament_family": self.tournament_family,
            "shadow_quarantined": self.shadow_quarantined,
            "quarantine_reason": self.quarantine_reason,
            "bandit_weight": self.bandit_weight,
            "bandit_stage": self.bandit_stage,
            "abstain_recommended": self.abstain_recommended,
            "conformal_interval": (
                list(self.conformal_interval) if self.conformal_interval is not None else None
            ),
            "directional_regime": self.directional_regime,
            "regime_size_multiplier": self.regime_size_multiplier,
            "recommended_vehicle": self.recommended_vehicle,
            "policy_decision": self.policy_result.decision,
            "calibration": self.calibration_report.to_dict(),
            "meta_label": self.meta_prediction.to_dict(),
            "research_meta_label": (
                self.research_meta_prediction.to_dict()
                if self.research_meta_prediction is not None
                else None
            ),
            "staged_rr": self.staged_rr,
        }


def _resolve_numeric_obi_cvd_divergence(feats: dict[str, Any]) -> Optional[float]:
    """Resolve numeric flow divergence safely without passing string labels to float()."""
    for key in ("obi_50", "obi", "cvd_slope"):
        val = feats.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                f = float(val)
                if f == f:
                    return f
            except (TypeError, ValueError) as exc_div:
                logger.debug("[GateEvaluator] Flow divergence parse skipped: %s", exc_div)
    raw_div = feats.get("cvd_divergence")
    if raw_div is None or isinstance(raw_div, bool):
        return None
    if isinstance(raw_div, (int, float)):
        f = float(raw_div)
        return f if f == f else None
    label = str(raw_div).upper().strip()
    if label == "BULLISH_ABSORPTION":
        return 0.35
    if label == "BEARISH_EXHAUSTION":
        return -0.35
    if label in ("ALIGNED", "NEUTRAL", "NONE", ""):
        return 0.0
    return None


def compute_alert_policy_fingerprint(alert: Any) -> tuple[Any, ...]:
    """Capture policy-relevant geometry/contract state to detect post-policy enrichment mutations."""
    plan = getattr(alert, "actionable_plan", None)
    plan_order_type = str(plan.get("order_type") or "") if isinstance(plan, dict) else ""
    metrics = getattr(alert, "metrics", None)
    margin_status = ""
    if isinstance(metrics, dict):
        margin_status = str(
            metrics.get("margin_status") or metrics.get("fno_margin_preflight_status") or ""
        )
    return (
        str(getattr(alert, "contract_symbol", "") or ""),
        round(float(getattr(alert, "ltp", 0.0) or 0.0), 4),
        round(float(getattr(alert, "trigger_level", 0.0) or 0.0), 4),
        round(float(getattr(alert, "stop_loss", 0.0) or 0.0), 4),
        round(float(getattr(alert, "target_level", 0.0) or 0.0), 4),
        plan_order_type,
        margin_status,
    )


def evaluate_unified_candidate_gates(
    alert: Any,
    *,
    meta_features: Optional[dict[str, Any]] = None,
    budget_lots: int = 1,
    sl_r_distance: float = 1.0,
    enforce_calibrated_meta_gate: bool = False,
    require_reconciled_fills: Optional[bool] = None,
    enforce_tournament_quarantine: bool = True,
    policy_result: Optional[CandidatePolicyResult] = None,
) -> UnifiedGateDecision:
    """Run SignalPolicy -> ConfidenceCalibrator -> Tournament Governance -> MetaLabeler Half-Kelly gate."""
    if policy_result is not None:
        pol_res = policy_result
    else:
        ctx = build_policy_context_from_alert(alert)
        pol_res = evaluate_candidate_policy(ctx, alert)
    cal_res = calibrate_alert_confidence(alert)
    t_gov = "UNCALIBRATED"
    t_family = ""
    t_gov_info: dict[str, Any] = {}
    try:
        from engine.detector_tournament import get_tournament_governance_status

        atype = str(getattr(alert, "alert_type", "") or "").upper()
        deriv_t = str(getattr(alert, "derivative_type", "") or "").upper()
        # Derive current IST session bucket for session-conditioned tournament governance
        from datetime import datetime as _dt
        from config.constants import IST as _IST

        _sess_bucket = "AFTERNOON_1330_1545"
        try:
            _ts_raw = getattr(alert, "created_at", None)
            if _ts_raw:
                _t_parsed = _dt.fromisoformat(str(_ts_raw).replace(" IST", "").strip()).time()
            else:
                _t_parsed = _dt.now(_IST).time()
            if _t_parsed.hour < 10 or (_t_parsed.hour == 10 and _t_parsed.minute < 30):
                _sess_bucket = "OPENING_0915_1030"
            elif _t_parsed.hour < 12:
                _sess_bucket = "MID_MORNING_1030_1200"
            elif _t_parsed.hour < 13 or (_t_parsed.hour == 13 and _t_parsed.minute < 30):
                _sess_bucket = "MIDDAY_1200_1330"
        except Exception:
            _sess_bucket = "AFTERNOON_1330_1545"
        if atype:
            t_gov_info = get_tournament_governance_status(
                atype, session_bucket=_sess_bucket, derivative_type=deriv_t or None
            )
            t_gov = str(t_gov_info.get("governance") or "UNCALIBRATED")
            t_family = str(t_gov_info.get("mapped_family") or atype)
    except Exception as exc:
        logger.debug("[GateEvaluator] Tournament governance lookup skipped: %s", exc)
        t_gov = "UNCALIBRATED"
    bandit_weight = float(
        t_gov_info.get("bandit_weight") if t_gov_info.get("bandit_weight") is not None else 1.0
    )
    bandit_stage = str(t_gov_info.get("bandit_stage") or "NORMAL")

    feats = dict(meta_features or {})
    metrics = getattr(alert, "metrics", None)
    if not feats and isinstance(metrics, dict):
        feats = dict(metrics)

    is_live_mode = os.environ.get("TRADING_MODE", "PAPER").strip().upper() in ("LIVE", "EXECUTE")
    is_live_signal = (
        bool(getattr(alert, "is_live", False))
        or str(getattr(alert, "environment", "") or "").strip().upper() == "LIVE"
    )
    req_fills = (
        bool(require_reconciled_fills)
        if require_reconciled_fills is not None
        else (is_live_mode or is_live_signal)
    )
    meta_res = score_meta_label_and_kelly(
        feats,
        budget_lots=budget_lots,
        sl_r_distance=sl_r_distance,
        require_reconciled_fills=req_fills,
    )
    research_meta_res: Optional[MetaLabelPrediction] = None
    if (
        req_fills
        and not is_live_mode
        and meta_res.status == "UNCALIBRATED"
        and meta_res.is_research_only
    ):
        # Advisory / shadow-veto evaluation for paper/live signal filtering without granting real-capital bonus
        research_meta_res = score_meta_label_and_kelly(
            feats,
            budget_lots=budget_lots,
            sl_r_distance=sl_r_distance,
            require_reconciled_fills=False,
        )

    accepted = pol_res.decision == "ACCEPT"
    lots = budget_lots
    reason = "Policy ACCEPTED"
    shadow_quarantined = False
    quarantine_reason = ""

    if not accepted:
        lots = 0
        reason = (
            pol_res.blocking_gate.reason if pol_res.blocking_gate else "Rejected by SignalPolicy"
        )
    elif (
        enforce_tournament_quarantine
        and t_gov == "SHADOW_QUARANTINE"
        and (is_live_mode or is_live_signal)
    ):
        exp_val = t_gov_info.get("net_expectancy_r")
        oos_trades = int(t_gov_info.get("trades") or 0)
        is_spread_setup = bool(
            deriv_t == "SPREAD"
            or "SPREAD" in atype
            or "SPREAD" in str(getattr(alert, "instrument_type", "") or "").upper()
        )
        # Strict empirical quarantine: statistically proven negative-EV detectors
        # (trades >= 50 and OOS net_exp < -0.10R) must never sneak through as naked longs.
        # Only mildly negative defined-risk spreads (>= -0.15R) or small-sample unverified
        # entries qualify for 0.50x ADAPTIVE_PROBATION.
        proven_negative_naked = bool(
            not is_spread_setup
            and isinstance(exp_val, (int, float))
            and oos_trades >= 50
            and float(exp_val) < -0.10
        )
        mild_spread_eligible = bool(
            is_spread_setup and ((exp_val is None) or (float(exp_val) >= -0.15))
        )
        if not proven_negative_naked and mild_spread_eligible:
            # Preserve 0-lot floor: floor() instead of max(1, round(...)) so 1-lot budgets aren't immune to 0.50x cuts
            lots = (
                int(math.floor(budget_lots * 0.50))
                if budget_lots >= 2
                else (1 if budget_lots == 1 and exp_val is None else 0)
            )
            shadow_quarantined = lots == 0
            exp_txt = f" (OOS net_exp={exp_val:+.2f}R)" if isinstance(exp_val, (int, float)) else ""
            if lots > 0:
                reason = (
                    f"Policy ACCEPTED (Adaptive PROBATION 0.50x on {t_family or atype}{exp_txt}: "
                    f"defined-risk spread)"
                )
                if isinstance(metrics, dict):
                    metrics["tournament_adaptation"] = "ADAPTIVE_PROBATION_REDUCED_SIZE"
            else:
                accepted = False
                quarantine_reason = f"0-lot reduction floor on {t_family or atype}{exp_txt}: 0.50x of budget {budget_lots} lot yields 0 lots."
                reason = quarantine_reason
        else:
            accepted = False
            lots = 0
            shadow_quarantined = True
            exp_txt = f" (OOS net_exp={exp_val:+.2f}R)" if isinstance(exp_val, (int, float)) else ""
            quarantine_reason = f"Tournament SHADOW_QUARANTINE on {t_family or getattr(alert, 'alert_type', 'UNKNOWN')}{exp_txt}: restricted to shadow tracking."
            reason = quarantine_reason
    elif accepted and t_gov == "PROBATION" and lots > 0:
        eff_mult = max(0.25, min(0.75, bandit_weight))
        lots = int(math.floor(lots * eff_mult)) if lots >= 2 else lots
        reason = f"Policy ACCEPTED (Bandit PROBATION sizing {eff_mult:.2f}x on {t_family or getattr(alert, 'alert_type', 'UNKNOWN')})"
    elif (
        enforce_calibrated_meta_gate
        and meta_res.status == "CALIBRATED"
        and not meta_res.cost_gate_passed
    ):
        from engine.meta_labeler import is_meta_model_skill_qualified, load_meta_model

        _m_ok, _m_why = is_meta_model_skill_qualified(load_meta_model())
        if _m_ok:
            accepted = False
            lots = 0
            reason = meta_res.reason
        else:
            if isinstance(metrics, dict):
                metrics["meta_gate_bypassed"] = _m_why
    elif (
        enforce_calibrated_meta_gate
        and research_meta_res is not None
        and research_meta_res.status == "CALIBRATED"
        and not research_meta_res.cost_gate_passed
    ):
        from engine.meta_labeler import is_meta_model_skill_qualified, load_meta_model

        _m_ok, _m_why = is_meta_model_skill_qualified(load_meta_model())
        if _m_ok:
            accepted = False
            lots = 0
            reason = f"Shadow MetaModel Veto: {research_meta_res.reason}"
        else:
            if isinstance(metrics, dict):
                metrics["meta_gate_bypassed"] = _m_why
    elif meta_res.status == "CALIBRATED":
        from engine.meta_labeler import is_meta_model_skill_qualified, load_meta_model

        _m_ok, _m_why = is_meta_model_skill_qualified(load_meta_model())
        if _m_ok:
            lots = meta_res.recommended_lots
        elif isinstance(metrics, dict):
            metrics["meta_gate_bypassed"] = _m_why

    staged_rr: Optional[dict[str, Any]] = None
    try:
        lot_sz = int(
            getattr(alert, "lot_size", 0)
            or (metrics.get("lot_size") if isinstance(metrics, dict) else 0)
            or 0
        )
        in_px = float(
            getattr(alert, "option_premium", None)
            or getattr(alert, "trigger_level", None)
            or getattr(alert, "ltp", 0.0)
            or 0.0
        )
        sl_px = float(
            getattr(alert, "option_stop_loss", None) or getattr(alert, "stop_loss", 0.0) or 0.0
        )
        tgt_px = float(
            getattr(alert, "option_target", None) or getattr(alert, "target_level", 0.0) or 0.0
        )
        plan_d = getattr(alert, "actionable_plan", None) or {}
        if isinstance(plan_d, dict):

            def _parse_plan_px(val: Any) -> float:
                if val is None:
                    return 0.0
                if isinstance(val, (int, float)):
                    return float(val)
                import re

                m_px = re.findall(r"[\d,]+(?:\.\d+)?", str(val))
                return float(m_px[0].replace(",", "")) if m_px else 0.0

            p_t1 = _parse_plan_px(plan_d.get("option_target_1") or plan_d.get("target_1"))
            p_t2 = _parse_plan_px(plan_d.get("option_target_2") or plan_d.get("target_2"))
        else:
            p_t1, p_t2 = 0.0, 0.0
        t1_px = p_t1 if p_t1 > in_px else tgt_px
        t2_px = p_t2 if p_t2 > t1_px else round(t1_px + max(0.05, t1_px - in_px), 4)
        if lots > 0 and lot_sz > 0 and t2_px > t1_px > in_px > sl_px > 0:
            from engine.executable_risk_reward import calculate_staged_net_rr

            exch_val = str(getattr(alert, "exchange", "NSE") or "NSE").upper()
            staged_rr = calculate_staged_net_rr(
                lots=lots,
                lot_size=lot_sz,
                entry_price=in_px,
                stop_price=sl_px,
                t1_price=t1_px,
                t2_price=t2_px,
                exchange="BSE" if exch_val in ("BSE", "BFO") else "NSE",
            )
    except Exception as exc_srr:
        logger.debug("[GateEvaluator] Staged R:R check skipped: %s", exc_srr)

    _active_meta_for_conformal = (
        research_meta_res
        if (research_meta_res is not None and meta_res.status != "CALIBRATED")
        else meta_res
    )
    _abstain_rec = bool(getattr(_active_meta_for_conformal, "abstain_recommended", False))
    _c_lo = getattr(_active_meta_for_conformal, "conformal_p_lower", None)
    _c_hi = getattr(_active_meta_for_conformal, "conformal_p_upper", None)
    _c_iv = (float(_c_lo), float(_c_hi)) if (_c_lo is not None and _c_hi is not None) else None

    # Contextual soft sizing & vehicle adaptation from Policy ADAPT verdicts + 6-state RegimeGovernor
    regime_size_mult = 1.0
    directional_regime = "UNAVAILABLE"
    rec_vehicle: Optional[str] = None
    for gv in getattr(pol_res, "gate_verdicts", ()) or ():
        if getattr(gv, "status", "") == "ADAPT" and isinstance(getattr(gv, "evidence", None), dict):
            ev_m = gv.evidence.get("size_multiplier")
            if ev_m is not None:
                try:
                    regime_size_mult = min(regime_size_mult, max(0.25, float(ev_m)))
                except (TypeError, ValueError) as exc_mult:
                    logger.debug("[GateEvaluator] Size multiplier parse skipped: %s", exc_mult)
            if gv.evidence.get("recommended_vehicle"):
                rec_vehicle = str(gv.evidence.get("recommended_vehicle"))

    _vix_obs = feats.get("vix") or feats.get("india_vix")
    if _vix_obs is not None:
        try:
            from analysis.regime_governor import classify_market_regime, evaluate_regime_adaptation

            _reg_cls = classify_market_regime(
                vix=float(_vix_obs),
                adx_14=feats.get("adx_14") or feats.get("adx"),
                chop_14=feats.get("chop_14"),
                nifty_chg_pct=feats.get("nifty_change_pct") or feats.get("change_pct"),
                ema_slope_atr=feats.get("ema20_slope_atr"),
                obi_cvd_divergence=_resolve_numeric_obi_cvd_divergence(feats),
                rsi_14=feats.get("rsi") or feats.get("rsi_14"),
            )
            if _reg_cls.data_status == "AVAILABLE":
                directional_regime = _reg_cls.directional_regime
                _raw_rv = (
                    feats.get("rvol") if feats.get("rvol") is not None else feats.get("tod_rvol")
                )
                _reg_ok, _reg_reason, _reg_mult, _reg_veh = evaluate_regime_adaptation(
                    alert_type=str(getattr(alert, "alert_type", "") or ""),
                    regime=_reg_cls,
                    rvol=float(_raw_rv) if _raw_rv not in (None, "") else 0.0,
                    has_structural_sweep=bool(
                        feats.get("has_structural_sweep") or feats.get("is_structural_reversal")
                    ),
                    direction=str(getattr(alert, "direction", "BULLISH") or "BULLISH"),
                    has_flow_confirmation=bool(feats.get("has_flow") or feats.get("cvd_confirmed")),
                    time_horizon=str(getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY"),
                    symbol=str(getattr(alert, "symbol", "") or ""),
                )
                if accepted and not _reg_ok:
                    accepted = False
                    lots = 0
                    reason = _reg_reason
                    regime_size_mult = 0.0
                else:
                    regime_size_mult = min(regime_size_mult, max(0.25, float(_reg_mult)))
                    if _reg_veh:
                        rec_vehicle = _reg_veh
        except Exception as exc_reg:
            logger.debug("[GateEvaluator] 6-state regime adaptation skipped: %s", exc_reg)

    if accepted and lots > 1 and regime_size_mult < 1.0:
        lots = max(1, int(round(lots * regime_size_mult)))

    return UnifiedGateDecision(
        policy_result=pol_res,
        calibration_report=cal_res,
        meta_prediction=meta_res,
        accepted=accepted,
        recommended_lots=lots,
        reason=reason,
        tournament_governance=t_gov,
        staged_rr=staged_rr,
        shadow_quarantined=shadow_quarantined,
        quarantine_reason=quarantine_reason,
        tournament_family=t_family,
        research_meta_prediction=research_meta_res,
        bandit_weight=bandit_weight,
        bandit_stage=bandit_stage,
        abstain_recommended=_abstain_rec,
        conformal_interval=_c_iv,
        directional_regime=directional_regime,
        regime_size_multiplier=round(regime_size_mult, 2),
        recommended_vehicle=rec_vehicle,
    )
