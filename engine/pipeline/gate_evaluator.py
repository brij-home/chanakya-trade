"""
engine/pipeline/gate_evaluator.py
─────────────────────────────────
Unified Gate Evaluator consolidating SignalPolicy, ConfidenceCalibrator,
Meta-Labeler Half-Kelly 0-lot cost gate, and CoherenceGate.
"""

from __future__ import annotations

import logging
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


def evaluate_unified_candidate_gates(
    alert: Any,
    *,
    meta_features: Optional[dict[str, Any]] = None,
    budget_lots: int = 1,
    sl_r_distance: float = 1.0,
    enforce_calibrated_meta_gate: bool = False,
    require_reconciled_fills: Optional[bool] = None,
    enforce_tournament_quarantine: bool = True,
) -> UnifiedGateDecision:
    """Run SignalPolicy -> ConfidenceCalibrator -> Tournament Governance -> MetaLabeler Half-Kelly gate."""
    ctx = build_policy_context_from_alert(alert)
    pol_res = evaluate_candidate_policy(ctx, alert)
    cal_res = calibrate_alert_confidence(alert)
    t_gov = "UNCALIBRATED"
    t_family = ""
    t_gov_info: dict[str, Any] = {}
    try:
        from engine.detector_tournament import get_tournament_governance_status

        atype = str(getattr(alert, "alert_type", "") or "").upper()
        if atype:
            t_gov_info = get_tournament_governance_status(atype)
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
        accepted = False
        lots = 0
        shadow_quarantined = True
        exp_val = t_gov_info.get("net_expectancy_r")
        exp_txt = f" (OOS net_exp={exp_val:+.2f}R)" if isinstance(exp_val, (int, float)) else ""
        quarantine_reason = f"Tournament SHADOW_QUARANTINE on {t_family or getattr(alert, 'alert_type', 'UNKNOWN')}{exp_txt}: restricted to shadow tracking."
        reason = quarantine_reason
    elif accepted and t_gov == "PROBATION" and lots > 0:
        lots = max(1, int(round(lots * max(0.25, min(0.75, bandit_weight)))))
        reason = f"Policy ACCEPTED (Bandit PROBATION sizing {bandit_weight:.2f}x on {t_family or getattr(alert, 'alert_type', 'UNKNOWN')})"
    elif (
        enforce_calibrated_meta_gate
        and meta_res.status == "CALIBRATED"
        and not meta_res.cost_gate_passed
    ):
        accepted = False
        lots = 0
        reason = meta_res.reason
    elif (
        enforce_calibrated_meta_gate
        and research_meta_res is not None
        and research_meta_res.status == "CALIBRATED"
        and not research_meta_res.cost_gate_passed
    ):
        accepted = False
        lots = 0
        reason = f"Shadow MetaModel Veto: {research_meta_res.reason}"
    elif meta_res.status == "CALIBRATED":
        lots = meta_res.recommended_lots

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
    )
