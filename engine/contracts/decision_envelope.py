"""
engine/contracts/decision_envelope.py
─────────────────────────────────────
Single Authoritative DecisionEnvelope Contract & Cross-Field Coherence Validator.

Eliminates multi-layer drift by representing every trade alert, options-desk verdict,
Telegram card, and UI panel through ONE immutable, provenance-tagged contract:
  1. `MetricValue`      — typed value + status (LIVE | PROXY | STALE | UNAVAILABLE)
  2. `MarketStateSnapshot` — single spot, prev_close, VWAP, CPR (top/bottom normalized),
                             RVOL status, regime, and GEX window vs chain totals
  3. `VehicleSpec`      — single spot invalidation anchor, vehicle SL, monotonic targets,
                          cost-consistent R:R, and honest execution mode
  4. `GovernanceVerdict` — final verdict (TRADE | WATCH | STAND_DOWN | BLOCKED),
                           hard-veto audit, and fail-closed `is_do_not_miss`
  5. `validate_decision_envelope()` — deterministic invariant check catching ANY
                                      internal contradiction before dispatch or render
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Optional

MetricStatus = Literal["LIVE", "PROXY", "STALE", "UNAVAILABLE"]
VerdictKind = Literal["TRADE", "WATCH", "STAND_DOWN", "BLOCKED"]
VehicleKind = Literal[
    "NONE",
    "LONG_OPTION",
    "DEBIT_SPREAD",
    "CREDIT_SPREAD",
    "IRON_FLY",
    "IRON_CONDOR",
    "CASH",
    "FUTURES",
]
SeverityKind = Literal["P0", "P1", "P2"]


@dataclass(frozen=True)
class MetricValue:
    """Provenance-tagged numeric metric preventing UNAVAILABLE/PROXY misinterpretation."""

    value: Optional[float]
    status: MetricStatus = "UNAVAILABLE"
    source: str = ""
    as_of: str = ""

    @property
    def is_usable_live(self) -> bool:
        return self.status == "LIVE" and self.value is not None


@dataclass(frozen=True)
class CoherenceViolation:
    """Single deterministic cross-field contradiction inside a DecisionEnvelope."""

    code: str
    severity: SeverityKind
    message: str
    fields: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MarketStateSnapshot:
    spot: Optional[float] = None
    prev_close: Optional[float] = None
    spot_change: Optional[float] = None
    spot_change_pct: Optional[float] = None
    vwap: Optional[float] = None
    cpr_top: Optional[float] = None
    cpr_bottom: Optional[float] = None
    cpr_position: str = "UNKNOWN"  # "ABOVE_CPR" | "INSIDE_CPR" | "BELOW_CPR" | "UNKNOWN"
    rvol: MetricValue = field(default_factory=MetricValue)
    regime: str = "UNAVAILABLE"
    gex_window_net_cr: Optional[float] = None
    gex_chain_net_cr: Optional[float] = None
    gex_flip: Optional[float] = None
    is_transition_zone: bool = False
    vpoc_source: str = ""
    vpoc_badge: str = ""


@dataclass(frozen=True)
class VehicleSpec:
    kind: VehicleKind = "NONE"
    direction: str = "NEUTRAL"  # "BULLISH" | "BEARISH" | "NEUTRAL"
    spot_invalidation: Optional[float] = None
    raw_invalidation_spot: Optional[float] = None
    vehicle_sl: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    target_runner: Optional[float] = None
    max_profit: Optional[float] = None
    max_loss: Optional[float] = None
    reported_rr: Optional[float] = None
    spread_rr: Optional[float] = None
    ev_r: Optional[float] = None
    execution_mode: str = "NONE"  # "SEQUENTIAL_MANUAL_LIMIT" | "SINGLE_LEG_LIMIT" | "NONE"
    has_spread_legs: bool = False


@dataclass(frozen=True)
class GovernanceVerdict:
    verdict: VerdictKind = "STAND_DOWN"
    confidence: float = 0.0
    conviction_tier: str = "LOW_CONVICTION"
    execution_mandate: str = "STANDARD"
    is_do_not_miss: bool = False
    conformal_abstain: bool = False
    trap_hard_veto: bool = False
    exhaustion_hard_veto: bool = False
    mtscm_tier: str = ""
    cb_sample_count: int = 0
    cb_payoff_ratio: Optional[float] = None
    # 4-output decoupled envelope (non-probabilistic quality rank vs fill-proven calibrated edge)
    setup_quality_rank: Optional[float] = None
    edge_status: str = "UNCALIBRATED"  # "CALIBRATED" | "UNQUALIFIED_NO_EDGE" | "UNCALIBRATED"
    calibrated_prob_lower: Optional[float] = None
    calibrated_prob_upper: Optional[float] = None
    expected_net_r: Optional[float] = None
    eligibility_reasons: tuple[str, ...] = ()
    coaching_notes: tuple[str, ...] = ()
    veto_reasons: tuple[str, ...] = ()
    data_provenance: str = "UNKNOWN"


@dataclass(frozen=True)
class DecisionEnvelope:
    """Single immutable authority for any signal, alert, UI verdict, or Telegram card."""

    envelope_id: str
    symbol: str
    detector_type: str
    stage: str
    status: str
    market: MarketStateSnapshot
    vehicle: VehicleSpec
    governance: GovernanceVerdict

    def validate(self) -> tuple[CoherenceViolation, ...]:
        return validate_decision_envelope(self)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_first_float(text: Any) -> Optional[float]:
    if text is None:
        return None
    m = re.findall(r"-?[\d.]+", str(text).replace(",", ""))
    if not m:
        return None
    try:
        return float(m[0])
    except ValueError:
        return None


def build_envelope_from_alert(raw: dict[str, Any]) -> DecisionEnvelope:
    """Project a serialized AutoAlert dictionary into a canonical DecisionEnvelope."""
    metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    plan = raw.get("actionable_plan") if isinstance(raw.get("actionable_plan"), dict) else {}
    hedged_spread = (
        plan.get("hedged_spread")
        if isinstance(plan.get("hedged_spread"), dict)
        else (
            metrics.get("hedged_spread") if isinstance(metrics.get("hedged_spread"), dict) else None
        )
    )
    trap_d = metrics.get("trap_audit") if isinstance(metrics.get("trap_audit"), dict) else {}
    exh_d = (
        metrics.get("exhaustion_radar") if isinstance(metrics.get("exhaustion_radar"), dict) else {}
    )
    qg_d = (
        metrics.get("quality_gate_verdict")
        if isinstance(metrics.get("quality_gate_verdict"), dict)
        else {}
    )
    qg_metrics = qg_d.get("metrics") if isinstance(qg_d.get("metrics"), dict) else {}
    mtscm_d = qg_metrics.get("mtscm") if isinstance(qg_metrics.get("mtscm"), dict) else {}
    cb_d = (
        metrics.get("circuit_breaker") if isinstance(metrics.get("circuit_breaker"), dict) else {}
    )
    vp_d = metrics.get("vpoc_speedway") if isinstance(metrics.get("vpoc_speedway"), dict) else {}
    cpr_d = metrics.get("cpr") if isinstance(metrics.get("cpr"), dict) else {}
    scale_out = plan.get("scale_out_plan") if isinstance(plan.get("scale_out_plan"), dict) else {}

    spot = _to_float(raw.get("underlying_spot") or metrics.get("spot"))
    prev_close = _to_float(metrics.get("prev_close"))
    spot_chg = round(spot - prev_close, 2) if (spot and prev_close) else None
    spot_chg_pct = (
        round((spot - prev_close) / prev_close * 100.0, 2)
        if (spot and prev_close and prev_close > 0)
        else None
    )

    tc = _to_float(cpr_d.get("tc"))
    bc = _to_float(cpr_d.get("bc"))
    cpr_top = _to_float(cpr_d.get("top")) or (max(tc, bc) if (tc and bc) else None)
    cpr_btm = _to_float(cpr_d.get("bottom")) or (min(tc, bc) if (tc and bc) else None)
    cpr_pos = "UNKNOWN"
    if spot and cpr_top and cpr_btm:
        if spot > cpr_top:
            cpr_pos = "ABOVE_CPR"
        elif spot < cpr_btm:
            cpr_pos = "BELOW_CPR"
        else:
            cpr_pos = "INSIDE_CPR"

    rvol_raw = _to_float(metrics.get("rvol"))
    if rvol_raw is None:
        rvol_mv = MetricValue(value=None, status="UNAVAILABLE", source="alert.metrics.rvol")
    elif rvol_raw < 0.15:
        rvol_mv = MetricValue(
            value=rvol_raw, status="UNAVAILABLE", source="early_session_or_missing_volume"
        )
    else:
        rvol_mv = MetricValue(
            value=rvol_raw,
            status="LIVE",
            source=str(metrics.get("rvol_source") or "live_feed"),
        )

    mandate = str(
        raw.get("execution_style_mandate")
        or metrics.get("execution_style_mandate")
        or plan.get("execution_style_mandate")
        or "STANDARD"
    ).upper()

    is_spread = isinstance(hedged_spread, dict) and bool(hedged_spread)
    spread_rr: Optional[float] = None
    max_profit: Optional[float] = None
    max_loss: Optional[float] = None
    if is_spread and hedged_spread is not None:
        spread_rr = _to_float(hedged_spread.get("risk_reward_ratio"))
        max_profit = _to_float(hedged_spread.get("max_profit"))
        max_loss = _to_float(hedged_spread.get("max_loss"))
        if spread_rr is None and max_profit and max_loss and max_loss > 0:
            spread_rr = round(max_profit / max_loss, 2)

    if is_spread:
        flow_type = str((hedged_spread or {}).get("flow_type") or "").upper()
        strat_name = str((hedged_spread or {}).get("strategy_name") or "").upper()
        if "IRON_FLY" in strat_name:
            v_kind: VehicleKind = "IRON_FLY"
        elif "IRON_CONDOR" in strat_name:
            v_kind = "IRON_CONDOR"
        elif "CREDIT" in flow_type:
            v_kind = "CREDIT_SPREAD"
        else:
            v_kind = "DEBIT_SPREAD"
        exec_mode = "SEQUENTIAL_MANUAL_LIMIT"
    elif raw.get("option_type") in ("CE", "PE") or raw.get("strike"):
        v_kind = "LONG_OPTION"
        exec_mode = "SINGLE_LEG_LIMIT"
    else:
        v_kind = "CASH"
        exec_mode = "SINGLE_LEG_LIMIT"

    t2_val = _parse_first_float(scale_out.get("Target_2 (+4.0R)"))
    runner_val = _parse_first_float(scale_out.get("Target_Runner"))

    reported_rr: Optional[float] = None
    if is_spread and spread_rr is not None:
        reported_rr = spread_rr
    elif plan.get("risk_reward"):
        m_rr = re.findall(r"[\d.]+", str(plan["risk_reward"]))
        if m_rr:
            reported_rr = _to_float(m_rr[-1])

    stage_u = str(raw.get("stage") or "").upper()
    status_u = str(raw.get("status") or "").upper()
    trap_hard = bool(
        trap_d.get("is_trap") and str(trap_d.get("recommended_action") or "").upper() == "HARD_VETO"
    )
    exh_hard = bool(
        exh_d.get("is_exhausted")
        and str(exh_d.get("recommended_action") or "").upper() == "HARD_VETO"
    )
    conformal_abstain = bool(metrics.get("conformal_abstain"))
    qg_vetoed = bool(qg_d.get("is_vetoed"))

    if qg_vetoed or trap_hard or exh_hard:
        verdict: VerdictKind = "BLOCKED"
    elif conformal_abstain:
        verdict = "STAND_DOWN"
    elif stage_u in ("IGNITED", "TRIGGERED", "READY") and status_u in (
        "ACTIVE",
        "READY",
        "IGNITED",
        "TRIGGERED",
        "",
    ):
        verdict = "TRADE"
    elif stage_u in ("PRIMED", "WATCH", "STALK"):
        verdict = "WATCH"
    else:
        verdict = "STAND_DOWN"

    veto_reasons: list[str] = []
    if qg_vetoed:
        veto_reasons.append(str(qg_d.get("veto_reason") or "QUALITY_GATE_VETO"))
    if trap_hard:
        veto_reasons.append(f"TRAP_HARD_VETO:{trap_d.get('trap_type', 'UNKNOWN')}")
    if exh_hard:
        veto_reasons.append(f"EXHAUSTION_HARD_VETO:{exh_d.get('trap_type', 'UNKNOWN')}")
    if conformal_abstain:
        veto_reasons.append("CONFORMAL_ABSTAIN")

    notes_raw = metrics.get("coaching_notes") or []
    notes_tuple = tuple(str(x) for x in notes_raw) if isinstance(notes_raw, list) else ()

    # Derive honest 4-output GovernanceVerdict fields (never treat uncalibrated score as win prob)
    ortho_d = (
        metrics.get("orthogonal_score") if isinstance(metrics.get("orthogonal_score"), dict) else {}
    )
    setup_q_rank = _to_float(ortho_d.get("conviction_score"))
    meta_d = metrics.get("meta_label") if isinstance(metrics.get("meta_label"), dict) else {}
    raw_edge_st = str(meta_d.get("status") or metrics.get("edge_status") or "UNCALIBRATED").upper()
    edge_st = (
        raw_edge_st
        if raw_edge_st in ("CALIBRATED", "UNQUALIFIED_NO_EDGE", "UNCALIBRATED")
        else "UNCALIBRATED"
    )
    p_lo = _to_float(
        meta_d.get("conformal_p_lower")
        if "conformal_p_lower" in meta_d
        else metrics.get("conformal_p_lower")
    )
    p_hi = _to_float(
        meta_d.get("conformal_p_upper")
        if "conformal_p_upper" in meta_d
        else metrics.get("conformal_p_upper")
    )
    exp_net_r = _to_float(
        meta_d.get("expected_net_r")
        if "expected_net_r" in meta_d
        else metrics.get("expected_value_r")
    )
    if edge_st != "CALIBRATED":
        # Non-calibrated artifacts never masquerade as fill-proven probabilities in the envelope
        p_lo = None
        p_hi = None

    return DecisionEnvelope(
        envelope_id=str(raw.get("alert_id") or ""),
        symbol=str(raw.get("symbol") or "").upper(),
        detector_type=str(raw.get("alert_type") or "").upper(),
        stage=stage_u,
        status=status_u,
        market=MarketStateSnapshot(
            spot=spot,
            prev_close=prev_close,
            spot_change=spot_chg,
            spot_change_pct=spot_chg_pct,
            vwap=_to_float(metrics.get("vwap")),
            cpr_top=cpr_top,
            cpr_bottom=cpr_btm,
            cpr_position=cpr_pos,
            rvol=rvol_mv,
            regime=str(metrics.get("unified_regime") or "UNAVAILABLE"),
            vpoc_source=str(vp_d.get("poc_source") or ""),
            vpoc_badge=str(vp_d.get("summary_badge") or ""),
        ),
        vehicle=VehicleSpec(
            kind=v_kind,
            direction=str(raw.get("direction") or "NEUTRAL").upper(),
            spot_invalidation=_to_float(raw.get("structural_spot_sl")),
            raw_invalidation_spot=_to_float(metrics.get("invalidation_spot")),
            vehicle_sl=_to_float(raw.get("stop_loss")),
            target_1=_to_float(raw.get("target_level")),
            target_2=t2_val,
            target_runner=runner_val,
            max_profit=max_profit,
            max_loss=max_loss,
            reported_rr=reported_rr,
            spread_rr=spread_rr,
            ev_r=_to_float(metrics.get("expected_value_r")),
            execution_mode=exec_mode,
            has_spread_legs=bool(is_spread and (hedged_spread or {}).get("legs")),
        ),
        governance=GovernanceVerdict(
            verdict=verdict,
            confidence=float(raw.get("confidence") or 0.0),
            conviction_tier=str(
                raw.get("conviction_tier") or metrics.get("conviction_tier") or ""
            ).upper(),
            execution_mandate=mandate,
            is_do_not_miss=bool(raw.get("is_do_not_miss")),
            conformal_abstain=conformal_abstain,
            trap_hard_veto=trap_hard,
            exhaustion_hard_veto=exh_hard,
            mtscm_tier=str(mtscm_d.get("tier") or "").upper(),
            cb_sample_count=int(cb_d.get("sample_count") or 0),
            cb_payoff_ratio=_to_float(cb_d.get("payoff_ratio")),
            setup_quality_rank=setup_q_rank,
            edge_status=edge_st,
            calibrated_prob_lower=p_lo,
            calibrated_prob_upper=p_hi,
            expected_net_r=exp_net_r,
            eligibility_reasons=tuple(veto_reasons),
            coaching_notes=notes_tuple,
            veto_reasons=tuple(veto_reasons),
            data_provenance=str(metrics.get("data_provenance") or "UNKNOWN"),
        ),
    )


def validate_decision_envelope(env: DecisionEnvelope) -> tuple[CoherenceViolation, ...]:
    """Check every cross-field coherence & truthfulness invariant on a DecisionEnvelope."""
    v: list[CoherenceViolation] = []
    m, veh, gov = env.market, env.vehicle, env.governance

    # 1. Single immutable spot invalidation anchor
    if veh.spot_invalidation is not None and veh.raw_invalidation_spot is not None:
        if abs(veh.spot_invalidation - veh.raw_invalidation_spot) > 1.0:
            v.append(
                CoherenceViolation(
                    code="SPOT_SL_MISMATCH",
                    severity="P0",
                    message=(
                        f"structural_spot_sl ({veh.spot_invalidation}) diverges from "
                        f"invalidation_spot ({veh.raw_invalidation_spot})"
                    ),
                    fields=("vehicle.spot_invalidation", "vehicle.raw_invalidation_spot"),
                )
            )

    # 2. DO NOT MISS integrity guards
    if gov.is_do_not_miss:
        if gov.conviction_tier in ("DEFINED_RISK_ONLY", "LOW_CONVICTION", "REJECTED"):
            v.append(
                CoherenceViolation(
                    code="DNM_ON_DOWNGRADED_TIER",
                    severity="P0",
                    message=f"DO NOT MISS set on downgraded tier {gov.conviction_tier}",
                    fields=("governance.is_do_not_miss", "governance.conviction_tier"),
                )
            )
        if gov.conformal_abstain:
            v.append(
                CoherenceViolation(
                    code="DNM_WITH_CONFORMAL_ABSTAIN",
                    severity="P0",
                    message="DO NOT MISS set while conformal_abstain=True",
                    fields=("governance.is_do_not_miss", "governance.conformal_abstain"),
                )
            )
        if gov.trap_hard_veto or gov.exhaustion_hard_veto:
            v.append(
                CoherenceViolation(
                    code="DNM_WITH_HARD_VETO",
                    severity="P0",
                    message="DO NOT MISS set alongside an active HARD_VETO",
                    fields=("governance.is_do_not_miss", "governance.veto_reasons"),
                )
            )
        if gov.mtscm_tier in ("INSUFFICIENT_TELEMETRY", "DEFENSIVE_VETO"):
            v.append(
                CoherenceViolation(
                    code="DNM_WITH_BAD_MTSCM",
                    severity="P0",
                    message=f"DO NOT MISS set with MTSCM tier {gov.mtscm_tier}",
                    fields=("governance.is_do_not_miss", "governance.mtscm_tier"),
                )
            )
        if (
            gov.cb_sample_count >= 10
            and gov.cb_payoff_ratio is not None
            and gov.cb_payoff_ratio < 1.0
        ):
            v.append(
                CoherenceViolation(
                    code="DNM_WITH_REVERSE_PAYOFF",
                    severity="P0",
                    message=f"DO NOT MISS on reverse-payoff detector ({gov.cb_payoff_ratio:.2f} over n={gov.cb_sample_count})",
                    fields=("governance.is_do_not_miss", "governance.cb_payoff_ratio"),
                )
            )
        if veh.spread_rr is not None and veh.spread_rr < 2.5:
            v.append(
                CoherenceViolation(
                    code="DNM_WITH_LOW_SPREAD_RR",
                    severity="P0",
                    message=f"DO NOT MISS set with spread R:R {veh.spread_rr:.2f} (< 2.50)",
                    fields=("governance.is_do_not_miss", "vehicle.spread_rr"),
                )
            )

    # 3. Spread R:R parity & debit floor
    if veh.kind == "DEBIT_SPREAD" and veh.spread_rr is not None and veh.spread_rr < 1.0:
        v.append(
            CoherenceViolation(
                code="DEBIT_SPREAD_RR_LT_1",
                severity="P1",
                message=f"Debit spread R:R {veh.spread_rr:.2f} is below 1:1.0 floor",
                fields=("vehicle.kind", "vehicle.spread_rr"),
            )
        )

    # 4. Monotonic fractal target ordering
    if veh.target_2 is not None and veh.target_runner is not None:
        if ("BULL" in veh.direction and veh.target_runner < veh.target_2) or (
            "BEAR" in veh.direction and veh.target_runner > veh.target_2
        ):
            v.append(
                CoherenceViolation(
                    code="INVERTED_TARGET_RUNNER",
                    severity="P1",
                    message=f"Target_Runner ({veh.target_runner}) violates {veh.direction} ordering vs T2 ({veh.target_2})",
                    fields=("vehicle.target_2", "vehicle.target_runner"),
                )
            )

    # 5. Missing/near-zero RVOL never claimed as confirmed quiet absorption
    if m.rvol.status == "UNAVAILABLE" and any(
        "Quiet volume contraction" in n for n in gov.coaching_notes
    ):
        v.append(
            CoherenceViolation(
                code="ZERO_RVOL_FAKE_ABSORPTION",
                severity="P1",
                message=f"Unavailable RVOL ({m.rvol.value}) claimed as confirmed quiet volume contraction",
                fields=("market.rvol", "governance.coaching_notes"),
            )
        )

    # 6. DAILY_PROXY VPOC must never be labeled Virgin POC
    if m.vpoc_source == "DAILY_PROXY" and "Virgin POC" in m.vpoc_badge:
        v.append(
            CoherenceViolation(
                code="VPOC_PROXY_MISLABELED",
                severity="P2",
                message="DAILY_PROXY (H+L+C)/3 level labeled as 'Virgin POC'",
                fields=("market.vpoc_source", "market.vpoc_badge"),
            )
        )

    # 7. Negative EV cannot carry active TRADE verdict
    if veh.ev_r is not None and veh.ev_r < 0 and gov.verdict == "TRADE":
        v.append(
            CoherenceViolation(
                code="NEGATIVE_EV_ACTIVE",
                severity="P0",
                message=f"Negative expected value ({veh.ev_r:.2f}R) with TRADE verdict",
                fields=("vehicle.ev_r", "governance.verdict"),
            )
        )

    return tuple(v)
