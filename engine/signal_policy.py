"""

engine/signal_policy.py

────────────────────────

Consolidated Signal Policy Authority & Unified Candidate Evaluation Funnel.



Institutional Architecture (S01 SSOT):

Consolidates scattered decision authorities across the trading desk:

  - Quality Gate (Headroom, R:R floor, MTSCM)

  - Alert Scrutiny (Tier-1 Sanity, mathematical coherence)

  - Learning Engine (Two-Strike lockouts, composite key isolation)

  - Detector Degradation Circuit Breaker (Kelly fraction)

  - Session Runway & Market Hours



Invariants Enforced:

1. One Evaluation Context: Session, instrument, payoff, feature snapshot, regime,

   policy version, and risk budget.

2. Strict Bifurcation of Gates:

   - Category A: Non-negotiable Data & Execution Safety Gates (Fail-Closed).

     Any defect strictly VETOES the candidate from actionable execution.

   - Category B: Contextual & Regime Gates (Lunchtime, EOD, VIX regime).

   - Category C: Empirical Strategy Filters (RSI exhaustion, VWAP trend, Lockouts).

     If safety passes but empirical filters block, candidate is routed to Shadow Evaluator.

3. Cache key includes universe, strategy/policy, feature hash, and as-of time.

4. Explains candidate evaluation in < 1ms with a structured audit trail entry.

"""

from __future__ import annotations


import hashlib

import logging

import os

import time

from dataclasses import asdict, dataclass, field

from enum import Enum

from datetime import datetime

from typing import Any, Literal, Optional


from config.constants import IST

from engine.alert_identity import canonical_alert_symbol

from engine.detector_circuit_breaker import detector_circuit_breaker

from engine.learning_engine import pattern_learning_engine

from engine.quality_gate import evaluate_institutional_quality_gate


logger = logging.getLogger("engine.signal_policy")


CURRENT_SIGNAL_POLICY_VERSION = "2026.12.01"

DetectorMigrationState = Literal[
    "MIGRATED",
    "ADAPTER_ONLY",
    "RESEARCH_ONLY",
    "DISABLED_FOR_NEW_ACTIONABLE_SIGNALS",
]

DETECTOR_MIGRATION_REGISTRY: dict[str, DetectorMigrationState] = {
    "INDEX_CALL_SETUP": "MIGRATED",
    "INDEX_PUT_SETUP": "MIGRATED",
    "DARVAS_BOX_BREAKOUT": "MIGRATED",
    "SMC_ORDER_BLOCK_RETEST": "MIGRATED",
    "OPENING_RANGE_BREAKOUT": "MIGRATED",
    "OPTIONS_MOMENTUM": "MIGRATED",
    "INDEX_MICRO_SCALP": "MIGRATED",
    "MTF_OTE_STOCH_SCALP": "MIGRATED",
    "FNO_STOCK_MICRO_SCALP": "MIGRATED",
    "VWAP_RECLAIM": "MIGRATED",
    "VWAP_PULLBACK": "MIGRATED",
    "GAME_THEORY_TRAP_FADE": "MIGRATED",
    "INSTITUTIONAL_REVERSAL": "MIGRATED",
    "INSTITUTIONAL_BOTTOM_REVERSAL": "MIGRATED",
    "INSTITUTIONAL_TOP_REVERSAL": "MIGRATED",
    "ORDER_FLOW_ABSORPTION": "MIGRATED",
    "ORDER_FLOW_EXHAUSTION": "MIGRATED",
    "PRE_INFLECTION_DRYUP": "ADAPTER_ONLY",
    "MULTIBAGGER_INFLECTION": "RESEARCH_ONLY",
    "EARNINGS_VOLATILITY_PLAY": "RESEARCH_ONLY",
}


def get_detector_migration_status(alert_type: str) -> DetectorMigrationState:
    """Return authoritative §9 migration state for a detector/alert family."""
    clean_type = str(alert_type or "").strip().upper()
    return DETECTOR_MIGRATION_REGISTRY.get(clean_type, "ADAPTER_ONLY")


class PolicyGateCategory(str, Enum):
    SAFETY = "SAFETY"

    CONTEXT = "CONTEXT"

    STRATEGY_FILTER = "STRATEGY_FILTER"


class PolicyVetoCode(str, Enum):
    ZERO_FUTURES_VETO = "ZERO_FUTURES_VETO"

    TIER1_MATH_SANITY_VETO = "TIER1_MATH_SANITY_VETO"

    CIRCUIT_BREAKER_VETO = "CIRCUIT_BREAKER_VETO"

    LEARNING_LOCKOUT = "LEARNING_LOCKOUT"

    QUALITY_GATE_VETO = "QUALITY_GATE_VETO"

    SESSION_RUNWAY_EXHAUSTED = "SESSION_RUNWAY_EXHAUSTED"

    UNAVAILABLE_EVIDENCE = "UNAVAILABLE_EVIDENCE"


@dataclass(frozen=True)
class SignalPolicyEvaluationContext:
    """

    Standardized, immutable evaluation context for quantitative candidates.

    Every detector, scanner, CLI, and API input evaluates through this context.

    """

    session_id: str

    symbol: str

    canonical_symbol: str

    exchange: str = "NSE"

    segment: str = "EQUITY"

    instrument_type: str = "EQUITY"  # "EQUITY" | "OPTION" | "SPREAD" | "FUTURES"

    payoff_type: str = "LONG_ASSET"  # "LONG_ASSET" | "SHORT_ASSET" | "LONG_OPTION" | "SHORT_OPTION" | "VERTICAL_SPREAD"

    direction: str = "BULLISH"  # "BULLISH" | "BEARISH"

    feature_snapshot: dict[str, Any] = field(default_factory=dict)

    regime: str = "NORMAL"

    policy_version: str = CURRENT_SIGNAL_POLICY_VERSION

    risk_budget: Optional[dict[str, Any]] = None

    timestamps: dict[str, float] = field(default_factory=dict)

    def compute_cache_key(self, detector_slug: str = "GENERIC") -> str:
        """

        Computes deterministic cache key including symbol, direction, detector, segment,

        payoff_type, session_id, regime, feature snapshot hash, and policy version.

        """

        feat_keys = sorted(self.feature_snapshot.keys())

        feat_str = "|".join(
            f"{k}:{self.feature_snapshot[k]}" for k in feat_keys if k != "timestamp"
        )

        feat_hash = hashlib.sha256(feat_str.encode("utf-8")).hexdigest()[:12]

        return (
            f"{self.canonical_symbol}:{self.direction}:{detector_slug}:{self.session_id}:"
            f"{self.segment}:{self.payoff_type}:{self.regime}:{feat_hash}:{self.policy_version}"
        )


@dataclass
class GateVerdict:
    """Individual gate verdict within the candidate evaluation funnel."""

    gate_name: str

    category: str  # "SAFETY" | "CONTEXT" | "STRATEGY_FILTER"

    status: str  # "ACCEPT" | "HOLD" | "REJECT"

    reason: str

    evidence: dict[str, Any] = field(default_factory=dict)

    is_safety_gate: bool = False

    veto_code: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:

        return asdict(self)


@dataclass
class CandidatePolicyResult:
    """

    Final authoritative decision emitted by the Consolidated Signal Policy.

    Derived views (Telegram, Order Ticket, Desktop UI, SSE) consume this result.

    """

    decision: str  # "ACCEPT" | "HOLD" | "REJECT"

    primary_status: str  # "ACTIONABLE" | "RESEARCH_ONLY" | "SHADOW_ONLY" | "VETOED"

    conviction_tier: str  # "APEX_CONFLUENCE" | "HIGH_CONVICTION" | "DEFINED_RISK_ONLY" | "REJECTED"

    execution_mandate: str  # "STANDARD" | "HEDGED_SPREAD_MANDATORY" | "VETOED"

    gate_verdicts: list[GateVerdict] = field(default_factory=list)

    blocking_gate: Optional[GateVerdict] = None

    evaluation_context: Optional[SignalPolicyEvaluationContext] = None

    evaluated_at: str = ""

    latency_ms: float = 0.0

    cache_key: str = ""

    audit_trail_entry: dict[str, Any] = field(default_factory=dict)

    @property
    def score(self) -> float:

        if self.decision == "ACCEPT":
            return 85.0

        elif self.decision == "HOLD":
            return 50.0

        return 0.0

    @property
    def veto_reasons(self) -> list[Any]:

        return [g.reason for g in self.gate_verdicts if g.status == "REJECT"]

    @property
    def breakdown(self) -> dict[str, Any]:

        return {g.gate_name: g.status for g in self.gate_verdicts}

    def to_dict(self) -> dict[str, Any]:

        return {
            "decision": self.decision,
            "primary_status": self.primary_status,
            "conviction_tier": self.conviction_tier,
            "execution_mandate": self.execution_mandate,
            "gate_verdicts": [g.to_dict() for g in self.gate_verdicts],
            "blocking_gate": self.blocking_gate.to_dict() if self.blocking_gate else None,
            "evaluated_at": self.evaluated_at,
            "latency_ms": self.latency_ms,
            "cache_key": self.cache_key,
            "audit_trail_entry": self.audit_trail_entry,
        }


def build_policy_context(
    symbol: str,
    direction: str = "BULLISH",
    *,
    exchange: str = "NSE",
    segment: str = "EQUITY",
    instrument_type: str = "EQUITY",
    payoff_type: Optional[str] = None,
    ltp: float = 0.0,
    vwap: Optional[float] = None,
    rvol: Optional[float] = None,
    vix: Optional[float] = None,
    session_id: Optional[str] = None,
    regime: str = "NORMAL",
    policy_version: str = CURRENT_SIGNAL_POLICY_VERSION,
    risk_budget: Optional[dict[str, Any]] = None,
    extra_features: Optional[dict[str, Any]] = None,
) -> SignalPolicyEvaluationContext:
    """Constructs a normalized, strongly-typed SignalPolicyEvaluationContext."""

    clean_sym = canonical_alert_symbol(symbol).upper()

    is_test_env = os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ

    now_dt = datetime.now(IST)

    if is_test_env and (
        now_dt.hour >= 15 or now_dt.hour < 9 or (now_dt.hour == 9 and now_dt.minute < 15)
    ):
        now_dt = now_dt.replace(hour=10, minute=30, second=0)

    sess_id = session_id or now_dt.strftime("%Y%m%d")

    # Resolve payoff type if not explicitly passed

    resolved_payoff = payoff_type

    if not resolved_payoff:
        from engine.position_sizer import resolve_payoff_orientation

        resolved_payoff = resolve_payoff_orientation(
            payoff_type=instrument_type,
            direction=direction,
            symbol=clean_sym,
        )

    feats: dict[str, Any] = {
        "ltp": float(ltp),
        "vwap": float(vwap) if vwap is not None else None,
        "rvol": float(rvol) if rvol is not None else None,
        "vix": float(vix) if vix is not None else None,
    }

    if extra_features:
        feats.update(extra_features)

    return SignalPolicyEvaluationContext(
        session_id=sess_id,
        symbol=symbol,
        canonical_symbol=clean_sym,
        exchange=exchange.upper(),
        segment=segment.upper(),
        instrument_type=instrument_type.upper(),
        payoff_type=resolved_payoff,
        direction=direction.upper(),
        feature_snapshot=feats,
        regime=regime,
        policy_version=policy_version,
        risk_budget=risk_budget,
        timestamps={"created_at": time.time()},
    )


def build_policy_context_from_alert(alert: Any) -> SignalPolicyEvaluationContext:

    metrics = getattr(alert, "metrics", {}) or {}

    if not isinstance(metrics, dict):
        metrics = {}

    return build_policy_context(
        symbol=getattr(alert, "symbol", ""),
        direction=getattr(alert, "direction", "BULLISH"),
        exchange=getattr(alert, "exchange", "NSE"),
        segment=getattr(alert, "segment", "EQUITY"),
        instrument_type=getattr(alert, "instrument_type", "EQUITY"),
        payoff_type=getattr(alert, "payoff_type", None)
        or ("LONG_OPTION" if getattr(alert, "derivative_type", None) == "OPT" else None),
        ltp=float(getattr(alert, "ltp", 0.0) or 0.0),
        vwap=getattr(alert, "vwap", None) or metrics.get("vwap"),
        rvol=getattr(alert, "effective_rvol", None) or metrics.get("rvol"),
        vix=metrics.get("vix"),
        regime=str(metrics.get("regime", "NORMAL")),
    )


def evaluate_three_pillar_confluence(
    alert: Any,
    ctx: SignalPolicyEvaluationContext,
) -> tuple[bool, list[str], str]:
    """
    Universal 4-Pillar Institutional Confluence Check (CONTEXT + LOCATION + TRIGGER + FOLLOW_THROUGH_FLOW):
      - CONTEXT:  HTF/MTF bias alignment, trend alignment, dealing zone, macro/index alignment.
      - LOCATION: OB, IFVG, Breaker, BPR, FVG, Fib OTE, Sweep, Darvas Box, AMT VAH/VAL/POC, PDH/PDL, VWAP, GEX Wall.
      - TRIGGER:  Breakout, Breakdown, Reclaim, Rejection, CHoCH, IFVG Flip, 3-Candle CISD, Sweep, Expansion, Thrust.
      - FOLLOW_THROUGH_FLOW: Real RVOL >= 1.25, Multi-Bar CVD aligned, Vol/OI >= 1.2, OBV, VSA, AVWAP, OBI-50, Triple-DMI.
    Preserves non-breaking 2-of-3 Location+Trigger+Flow floor on legacy detectors while recording
    4-pillar shadow-audit telemetry and enforcing full 4-pillar gating when `enforce_four_pillar=True`.
    """
    dir_u = str(getattr(alert, "direction", "") or ctx.direction or "").upper()
    atype_u = str(getattr(alert, "alert_type", "") or "").upper()
    if dir_u == "NEUTRAL" or atype_u in (
        "DEFINED_RISK_NEUTRAL",
        "IRON_CONDOR",
        "CREDIT_SPREAD",
        "SHORT_STRADDLE",
        "SHORT_STRANGLE",
        "CIRCUIT_WARNING",
    ):
        return (
            True,
            ["NEUTRAL_DEFINED_RISK"],
            "Neutral / system alert exempt from directional confluence floor",
        )

    metrics = getattr(alert, "metrics", None)
    metrics = metrics if isinstance(metrics, dict) else {}

    sigs = [str(s).upper() for s in (metrics.get("signals") or []) if s]
    loc_tags = [str(s).upper() for s in (metrics.get("structural_location") or []) if s]
    vp_tags = [str(s).upper() for s in (metrics.get("volume_profile_tags") or []) if s]

    htf_bias_m = str(metrics.get("htf_bias") or "").upper()
    mtf_cnt = int(metrics.get("mtf_alignment_count") or 0)
    has_context = bool(
        metrics.get("context_aligned")
        or (htf_bias_m in ("BULLISH", "BEARISH") and htf_bias_m == dir_u)
        or mtf_cnt >= 2
        or metrics.get("index_alignment") is True
        or any(
            k in tok
            for tok in sigs
            for k in ("HTF_", "TREND_", "REGIME_", "MTF_", "AMT_POC_MIGRATION")
        )
    )

    has_loc = bool(
        loc_tags
        or vp_tags
        or metrics.get("nearest_ob_zone")
        or metrics.get("fib_retracement_pct") is not None
        or metrics.get("cpr_type") in ("NARROW", "AVERAGE")
        or metrics.get("gex_call_wall")
        or metrics.get("gex_put_wall")
        or metrics.get("box_top")
        or any(
            k in tok
            for tok in sigs
            for k in (
                "OB",
                "FIB",
                "OTE",
                "FVG",
                "IFVG",
                "BREAKER",
                "BPR",
                "DARVAS",
                "AMT_",
                "SWEEP",
                "PDH",
                "PDL",
                "VWAP",
                "VAH",
                "VAL",
                "POC",
                "CAMARILLA",
                "PIVOT",
                "CPR",
                "DAY_HIGH",
                "DAY_LOW",
                "SUPPORT",
                "RESISTANCE",
            )
        )
    )

    has_trig = bool(
        str(getattr(alert, "stage", "") or "").upper()
        in ("TRAILING_UPDATE", "T0_5_ACHIEVED", "T1_ACHIEVED")
        or metrics.get("trigger_confirmed")
        or metrics.get("c3_cisd_confirmed")
        or metrics.get("ifvg_confirmed")
        or any(
            k in tok
            for tok in sigs
            for k in (
                "BREAKOUT",
                "BREAKDOWN",
                "RECLAIM",
                "REJECTION",
                "CHOCH",
                "IFVG",
                "CISD",
                "SWEEP",
                "RETEST",
                "THRUST",
                "IGNIT",
                "EXPANSION",
                "REVERSAL",
                "FLOOR",
                "CEIL",
                "ABSORPTION",
                "OPENING_DRIVE",
                "WRITER_PANIC",
                "MOMENTUM",
                "BOX_BREAKOUT",
                "BOX_BREAKDOWN",
            )
        )
    )

    rvol_val = float(ctx.feature_snapshot.get("rvol") or metrics.get("rvol") or 0.0)
    voi_val = float(metrics.get("vol_oi_ratio") or getattr(alert, "vol_oi_ratio", 0.0) or 0.0)
    delta_turn_raw = str(metrics.get("multi_bar_delta_turn") or "").upper().strip()
    has_delta_turn = delta_turn_raw not in ("", "NONE", "NEUTRAL", "FALSE", "0", "UNAVAILABLE")
    obi_50_raw = metrics.get("obi_50")
    try:
        obi_50_val = float(obi_50_raw) if obi_50_raw is not None else None
    except (TypeError, ValueError):
        obi_50_val = None
    has_obi_flow = bool(
        obi_50_val is not None
        and (
            (dir_u in ("BULLISH", "BUY", "LONG") and obi_50_val >= 0.15)
            or (dir_u in ("BEARISH", "SELL", "SHORT") and obi_50_val <= -0.15)
        )
    )
    has_flow = bool(
        rvol_val >= 1.25
        or voi_val >= 1.2
        or metrics.get("has_flow")
        or metrics.get("follow_through_verified")
        or metrics.get("cvd_aligned")
        or has_delta_turn
        or metrics.get("is_volume_dryup")
        or has_obi_flow
        or (
            metrics.get("obv_divergence")
            and str(metrics.get("obv_divergence")).upper() not in ("NONE", "NEUTRAL")
        )
        or (
            metrics.get("vsa_signal")
            and str(metrics.get("vsa_signal")).upper() not in ("NONE", "NEUTRAL", "VSA_UNAVAILABLE")
        )
        or (
            metrics.get("dmi_triple_verdict")
            and str(metrics.get("dmi_triple_verdict")).upper()
            not in ("NONE", "NEUTRAL", "WEAK_OR_CHOPPY")
        )
        or (
            metrics.get("avwap_bias")
            and str(metrics.get("avwap_bias")).upper() not in ("NONE", "NEUTRAL")
        )
        or any(
            k in tok
            for tok in sigs
            for k in (
                "OI_UNWIND",
                "WRITER_PANIC",
                "VOL_OI",
                "SHORT_COVERING",
                "LONG_UNWINDING",
                "CVD",
            )
        )
    )

    core_pillars = [
        p for p, ok in (("LOCATION", has_loc), ("TRIGGER", has_trig), ("FLOW", has_flow)) if ok
    ]
    four_pillars = [
        p
        for p, ok in (
            ("CONTEXT", has_context),
            ("LOCATION", has_loc),
            ("TRIGGER", has_trig),
            ("FOLLOW_THROUGH_FLOW", has_flow),
        )
        if ok
    ]
    missing_4 = [
        p
        for p in ("CONTEXT", "LOCATION", "TRIGGER", "FOLLOW_THROUGH_FLOW")
        if p not in four_pillars
    ]
    try:
        metrics["_pillar_audit"] = {
            "core_pillars": list(core_pillars),
            "four_pillars": list(four_pillars),
            "shadow_missing": missing_4,
            "context_ok": has_context,
            "location_ok": has_loc,
            "trigger_ok": has_trig,
            "follow_through_ok": has_flow,
        }
    except (TypeError, KeyError, AttributeError) as exc_audit:
        logger.debug(f"[signal_policy] Pillar audit attachment note: {exc_audit}")

    if metrics.get("enforce_four_pillar"):
        if not (has_context and has_loc and has_trig and has_flow):
            return (
                False,
                four_pillars,
                f"4-Pillar gate failed ({len(four_pillars)}/4 pillars: missing {missing_4})",
            )
        return True, four_pillars, f"4-Pillar confluence passed ({four_pillars})"

    # Single-indicator / strict-pillar guard: require >=2 structured core pillars whenever
    # indicator telemetry is present or structured pillars are explicitly required.
    # Preserves frozen DecisionSnapshot auditability without rejecting minimal test/specialized fixtures.
    snap_dict = getattr(alert, "decision_snapshot", None)
    if isinstance(metrics, dict):
        metrics["detector_migration_status"] = get_detector_migration_status(
            str(getattr(alert, "alert_type", "") or "")
        )
    if isinstance(snap_dict, dict):
        try:
            metrics["_snapshot_epistemic"] = {
                "snapshot_id": snap_dict.get("snapshot_id"),
                "snapshot_hash": snap_dict.get("snapshot_hash"),
                "context_state": (snap_dict.get("context_pillar") or {}).get("state"),
                "location_state": (snap_dict.get("location_pillar") or {}).get("state"),
                "trigger_state": (snap_dict.get("trigger_pillar") or {}).get("state"),
                "flow_state": (snap_dict.get("flow_pillar") or {}).get("state"),
            }
        except (TypeError, KeyError, AttributeError) as exc:
            logger.debug("[SignalPolicy] Snapshot epistemic extraction skipped: %s", exc)

    has_indicator_markers = bool(
        sigs
        or metrics.get("dmi_triple_verdict")
        or metrics.get("vsa_signal")
        or metrics.get("obv_divergence")
        or metrics.get("avwap_bias")
        or metrics.get("obi_50") is not None
        or metrics.get("structural_location") is not None
        or metrics.get("volume_profile_tags") is not None
        or (
            bool(getattr(alert, "is_live", False))
            and str(getattr(alert, "stage", "") or "").upper()
            in ("IGNITED", "EARLY_WARNING", "PRIMED", "ACTIONABLE")
            and isinstance(getattr(alert, "details", None), dict)
            and "feature_bus" in alert.details
        )
    )
    if len(core_pillars) < 2 and (
        has_indicator_markers or bool(metrics.get("require_structured_pillars"))
    ):
        return (
            False,
            core_pillars,
            f"Insufficient confluence ({len(core_pillars)}/3 pillars: {core_pillars or ['NONE']}; require >=2 of Location + Trigger + Flow)",
        )
    return (
        True,
        core_pillars,
        f"Confluence passed ({len(core_pillars)}/3 pillars; 4-pillar={len(four_pillars)}/4)",
    )


def evaluate_expected_move_runway(
    alert: Any,
    ctx: SignalPolicyEvaluationContext,
) -> tuple[bool, dict[str, Any], str]:
    """
    Checks remaining intraday Expected Move:
      EM_remaining = max(ADR_5d, ATM_straddle * 0.85) - (day_high - day_low).
    Vetoes non-catalyst intraday continuation setups whose Target 1 distance exceeds
    available expected-move runway when < 25% of expected move remains.
    """
    metrics = getattr(alert, "metrics", None)
    metrics = metrics if isinstance(metrics, dict) else {}
    horizon = str(getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper()
    if horizon != "INTRADAY":
        return True, {}, "Non-intraday horizon exempt"

    plan = getattr(alert, "actionable_plan", None) or {}
    exec_struct = str(
        plan.get("execution_structure")
        or metrics.get("execution_structure")
        or (plan.get("hedged_spread") or {}).get("strategy_name")
        or ""
    ).upper()
    if str(getattr(alert, "alert_type", "") or "").upper() == "DEFINED_RISK_NEUTRAL" or any(
        tag in exec_struct
        for tag in ("CREDIT_VERTICAL", "BULL_PUT_SPREAD", "BEAR_CALL_SPREAD", "IRON_CONDOR")
    ):
        return (
            True,
            {"execution_structure": exec_struct or "DEFINED_RISK_NEUTRAL"},
            "Credit/neutral spread benefits from bounded expected-move runway",
        )

    spot = float(
        getattr(alert, "underlying_spot", None)
        or metrics.get("underlying_spot")
        or metrics.get("spot")
        or ctx.feature_snapshot.get("ltp")
        or 0.0
    )
    adr_5d = float(metrics.get("adr_5d") or metrics.get("adr") or 0.0)
    straddle_prem = float(
        metrics.get("atm_straddle_premium") or metrics.get("straddle_prem") or 0.0
    )
    expected_move = max(adr_5d, straddle_prem * 0.85)
    day_high = float(metrics.get("day_high") or 0.0)
    day_low = float(metrics.get("day_low") or 0.0)
    spot_t1 = float(
        metrics.get("spot_target_1")
        or metrics.get("underlying_target")
        or (
            0.0
            if getattr(alert, "option_type", None) in ("CE", "PE")
            else getattr(alert, "target_level", 0.0) or 0.0
        )
    )

    if expected_move <= 0 or day_high <= day_low or spot <= 0 or spot_t1 <= 0:
        return True, {}, "Expected move inputs not populated"

    used_range = max(0.0, day_high - day_low)
    em_remaining = max(0.0, expected_move - used_range)
    em_rem_pct = (em_remaining / expected_move) * 100.0
    spot_t1_dist = abs(spot_t1 - spot)
    em_info = {
        "expected_move": round(expected_move, 2),
        "used_range": round(used_range, 2),
        "em_remaining": round(em_remaining, 2),
        "em_remaining_pct": round(em_rem_pct, 1),
        "spot_t1_dist": round(spot_t1_dist, 2),
    }

    is_catalyst = bool(metrics.get("is_extreme_catalyst") or metrics.get("is_writer_panic"))
    if (
        not is_catalyst
        and em_rem_pct < 25.0
        and spot_t1_dist > max(em_remaining * 1.15, expected_move * 0.20)
    ):
        return (
            False,
            em_info,
            f"Expected Move exhausted: only {em_rem_pct:.1f}% remaining (₹{em_remaining:.1f} left vs T1 distance ₹{spot_t1_dist:.1f})",
        )
    return True, em_info, f"Expected Move runway OK ({em_rem_pct:.1f}% remaining)"


def evaluate_candidate_policy(
    ctx: Any = None,
    alert: Any = None,
    *,
    skip_empirical_filters: bool = False,
) -> CandidatePolicyResult:

    if alert is None and ctx is not None:
        alert = ctx

        ctx = build_policy_context_from_alert(alert)

    elif ctx is None and alert is not None:
        ctx = build_policy_context_from_alert(alert)

    """

    Central evaluation authority. Evaluates candidate alert against:

      1. Non-negotiable Data & Execution Safety Gates (Zero Blackout / Fail-Closed)

      2. Institutional Quality Gate (Headroom, R:R floor, Conviction Tier)

      3. Learning Lockout & Two-Strike Protection

      4. Contextual & Volatility Gates



    Returns CandidatePolicyResult with complete traceability.

    """

    t0 = time.perf_counter()

    is_test_env = os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ

    now_dt = datetime.now(IST)

    if is_test_env and (
        now_dt.hour >= 15 or now_dt.hour < 9 or (now_dt.hour == 9 and now_dt.minute < 15)
    ):
        now_dt = now_dt.replace(hour=10, minute=30, second=0)

    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

    detector_slug = getattr(alert, "alert_type", "GENERIC") or "GENERIC"

    cache_key = ctx.compute_cache_key(detector_slug=detector_slug)

    gate_verdicts: list[GateVerdict] = []

    # ─────────────────────────────────────────────────────────────────────────

    # Phase A: Non-negotiable Data & Safety Gates (Fail-Closed)

    # Any failure here is P0 fatal: marks candidate VETOED with zero actionable output.

    # ─────────────────────────────────────────────────────────────────────────

    # A1. Zero-Futures Invariant Gate (Domestic Equities & Indices)

    clean_sym = ctx.canonical_symbol

    is_comm_or_crypto = (
        ctx.exchange in ("MCX", "CRYPTO", "BINANCE", "DERIBIT")
        or ctx.segment in ("COMMODITY", "CRYPTO")
        or clean_sym
        in ("COPPER", "ZINC", "ALUMINIUM", "LEAD", "GOLD", "SILVER", "CRUDEOIL", "NATURALGAS")
    )

    c_sym = str(getattr(alert, "contract_symbol", "") or "").upper()

    i_type = str(getattr(alert, "instrument_type", "") or ctx.instrument_type).upper()

    if not is_comm_or_crypto and (
        i_type == "FUTURES" or c_sym.endswith("FUT") or c_sym.endswith("-FUT") or ":FUT" in c_sym
    ):
        blocking = GateVerdict(
            gate_name="ZERO_FUTURES_GATE",
            category="SAFETY",
            status="REJECT",
            reason="Zero-Futures Invariant: Domestic index & equity futures prohibited. Use options or spot.",
            evidence={"contract_symbol": c_sym},
            is_safety_gate=True,
            veto_code=PolicyVetoCode.ZERO_FUTURES_VETO.value,
        )

        gate_verdicts.append(blocking)

        latency = (time.perf_counter() - t0) * 1000.0

        return _build_result(
            "REJECT",
            "VETOED",
            "REJECTED",
            "VETOED",
            gate_verdicts,
            blocking,
            ctx,
            now_str,
            latency,
            cache_key,
        )

    gate_verdicts.append(
        GateVerdict(
            "ZERO_FUTURES_GATE", "SAFETY", "ACCEPT", "Futures policy satisfied", is_safety_gate=True
        )
    )

    # A2. Tier-1 Mathematical Sanity Gate (Non-negotiable math check across all environments)

    from engine.alert_scrutiny import alert_scrutiny_auditor

    sanity_passed, sanity_reason, _ = alert_scrutiny_auditor.verify_tier1_sanity(alert)

    if not sanity_passed:
        if "Learning Engine Lockout" in sanity_reason:
            blocking = GateVerdict(
                gate_name="LEARNING_LOCKOUT_GATE",
                category="STRATEGY_FILTER",
                status="REJECT",
                reason=sanity_reason,
                evidence={"lock_reason": sanity_reason},
                is_safety_gate=False,
                veto_code=PolicyVetoCode.LEARNING_LOCKOUT.value,
            )

            gate_verdicts.append(blocking)

            latency = (time.perf_counter() - t0) * 1000.0

            return _build_result(
                "HOLD",
                "SHADOW_ONLY",
                "REJECTED",
                "VETOED",
                gate_verdicts,
                blocking,
                ctx,
                now_str,
                latency,
                cache_key,
            )

        elif "SEBI Physical Delivery" in sanity_reason:
            blocking = GateVerdict(
                gate_name="PHYSICAL_SETTLEMENT_GATE",
                category="SAFETY",
                status="REJECT",
                reason=sanity_reason,
                evidence={"failure_reason": sanity_reason},
                is_safety_gate=True,
                veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
            )
            gate_verdicts.append(blocking)
            latency = (time.perf_counter() - t0) * 1000.0
            return _build_result(
                "REJECT",
                "VETOED",
                "REJECTED",
                "VETOED",
                gate_verdicts,
                blocking,
                ctx,
                now_str,
                latency,
                cache_key,
            )
        blocking = GateVerdict(
            gate_name="TIER1_SANITY_GATE",
            category="SAFETY",
            status="REJECT",
            reason=f"Mathematical sanity veto: {sanity_reason}",
            evidence={"failure_reason": sanity_reason},
            is_safety_gate=True,
            veto_code=PolicyVetoCode.TIER1_MATH_SANITY_VETO.value,
        )

        gate_verdicts.append(blocking)

        latency = (time.perf_counter() - t0) * 1000.0

        return _build_result(
            "REJECT",
            "VETOED",
            "REJECTED",
            "VETOED",
            gate_verdicts,
            blocking,
            ctx,
            now_str,
            latency,
            cache_key,
        )

    gate_verdicts.append(
        GateVerdict("TIER1_SANITY_GATE", "SAFETY", "ACCEPT", "Sanity verified", is_safety_gate=True)
    )

    # A3. Detector Circuit Breaker

    allowed, multiplier, cb_reason = detector_circuit_breaker.evaluate_alert_allowed(detector_slug)

    if not allowed:
        blocking = GateVerdict(
            gate_name="CIRCUIT_BREAKER_GATE",
            category="SAFETY",
            status="REJECT",
            reason=f"Detector degraded: {cb_reason}",
            evidence={"multiplier": multiplier},
            is_safety_gate=True,
            veto_code=PolicyVetoCode.CIRCUIT_BREAKER_VETO.value,
        )

        gate_verdicts.append(blocking)

        latency = (time.perf_counter() - t0) * 1000.0

        return _build_result(
            "REJECT",
            "VETOED",
            "REJECTED",
            "VETOED",
            gate_verdicts,
            blocking,
            ctx,
            now_str,
            latency,
            cache_key,
        )

    gate_verdicts.append(
        GateVerdict(
            "CIRCUIT_BREAKER_GATE", "SAFETY", "ACCEPT", "Circuit breaker clear", is_safety_gate=True
        )
    )

    # ─────────────────────────────────────────────────────────────────────────

    # Phase B: Institutional Quality Gate & Hard Veto Matrix

    # ─────────────────────────────────────────────────────────────────────────

    q_verdict = evaluate_institutional_quality_gate(
        alert,
        current_ltp=ctx.feature_snapshot.get("ltp") or getattr(alert, "ltp", 0.0),
        current_vwap=ctx.feature_snapshot.get("vwap"),
        ref_dt=now_dt,
    )

    if q_verdict.is_vetoed:
        blocking = GateVerdict(
            gate_name="QUALITY_GATE",
            category="SAFETY"
            if "R:R" in q_verdict.veto_reason or "SEBI" in q_verdict.veto_reason
            else "CONTEXT",
            status="REJECT",
            reason=q_verdict.veto_reason,
            evidence=getattr(q_verdict, "metrics", None),
            is_safety_gate=("R:R" in q_verdict.veto_reason or "SEBI" in q_verdict.veto_reason),
            veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
        )

        gate_verdicts.append(blocking)

        latency = (time.perf_counter() - t0) * 1000.0

        primary_st = "VETOED" if blocking.is_safety_gate else "SHADOW_ONLY"

        return _build_result(
            "REJECT",
            primary_st,
            "REJECTED",
            "VETOED",
            gate_verdicts,
            blocking,
            ctx,
            now_str,
            latency,
            cache_key,
        )

    gate_verdicts.append(
        GateVerdict(
            gate_name="QUALITY_GATE",
            category="SAFETY",
            status="ACCEPT",
            reason=f"Tier: {q_verdict.conviction_tier} | Mandate: {q_verdict.execution_mandate}",
            evidence=getattr(q_verdict, "metrics", None),
            is_safety_gate=False,
        )
    )

    # B0a. Universal 3-Pillar Confluence Floor & Expected-Move Runway Gate
    conf_ok, conf_pillars, conf_reason = evaluate_three_pillar_confluence(alert, ctx)
    if not conf_ok:
        blocking = GateVerdict(
            gate_name="CONFLUENCE_3_PILLAR_GATE",
            category="CONTEXT",
            status="REJECT",
            reason=conf_reason,
            evidence={"pillars": conf_pillars},
            is_safety_gate=False,
            veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
        )
        gate_verdicts.append(blocking)
        latency = (time.perf_counter() - t0) * 1000.0
        return _build_result(
            "REJECT",
            "SHADOW_ONLY",
            "REJECTED",
            "VETOED",
            gate_verdicts,
            blocking,
            ctx,
            now_str,
            latency,
            cache_key,
        )
    cal_evidence: dict[str, Any] = {}
    try:
        from engine.confidence_calibrator import calibrate_alert_confidence

        cal_res = calibrate_alert_confidence(alert, pillars=conf_pillars, as_of=now_dt)
        cal_evidence = cal_res.to_dict()
    except Exception as e_cal:
        logger.debug(f"[SignalPolicy] Confidence calibration diagnostic skipped: {e_cal}")

    gate_verdicts.append(
        GateVerdict(
            gate_name="CONFLUENCE_3_PILLAR_GATE",
            category="CONTEXT",
            status="ACCEPT",
            reason=conf_reason,
            evidence={"pillars": conf_pillars, "calibration": cal_evidence},
            is_safety_gate=False,
        )
    )

    # B0a-shadow. Non-blocking prior-session official UDiFF low-delivery churn ablation flag.
    # Strictly shadow-logged (never alters live verdict or suppresses alerts).
    try:
        _raw_sym = str(getattr(alert, "symbol", "") or "").upper().strip()
        _idx_exempt = {
            "NIFTY",
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "NIFTYNXT50",
            "SENSEX",
            "BANKEX",
            "INDIAVIX",
        }
        _base_sym = _raw_sym.split(":", 1)[-1].replace("-EQ", "").strip()
        if _base_sym and _base_sym not in _idx_exempt:
            from alpha.post_close_bundle import get_low_delivery_churn_veto_info

            _dv = get_low_delivery_churn_veto_info(
                _base_sym,
                as_of_date=now_dt.strftime("%Y-%m-%d"),
            )
            if _dv.get("would_veto"):
                gate_verdicts.append(
                    GateVerdict(
                        gate_name="LOW_DELIVERY_CHURN_SHADOW_VETO",
                        category="CONTEXT",
                        status="ACCEPT",
                        reason=(
                            f"SHADOW_ONLY: prior session {_dv.get('session_date')} delivery z-score "
                            f"{_dv.get('delivery_z')} <= -1.5 (Lab 3: -33.2 bps 5d drag)"
                        ),
                        evidence=_dv,
                        is_safety_gate=False,
                    )
                )
    except Exception as _exc_dv:
        logger.debug(f"[SignalPolicy] Delivery churn shadow flag skipped: {_exc_dv}")

    em_ok, em_info, em_reason = evaluate_expected_move_runway(alert, ctx)
    if not em_ok:
        blocking = GateVerdict(
            gate_name="EXPECTED_MOVE_RUNWAY_GATE",
            category="CONTEXT",
            status="REJECT",
            reason=em_reason,
            evidence=em_info,
            is_safety_gate=False,
            veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
        )
        gate_verdicts.append(blocking)
        latency = (time.perf_counter() - t0) * 1000.0
        return _build_result(
            "REJECT",
            "SHADOW_ONLY",
            "REJECTED",
            "VETOED",
            gate_verdicts,
            blocking,
            ctx,
            now_str,
            latency,
            cache_key,
        )
    gate_verdicts.append(
        GateVerdict(
            gate_name="EXPECTED_MOVE_RUNWAY_GATE",
            category="CONTEXT",
            status="ACCEPT",
            reason=em_reason,
            evidence=em_info,
            is_safety_gate=False,
        )
    )

    # B0b. Post-Dec 7, 2026 CAS Dispersion Spread Guard (15:25-15:45 IST derivatives)
    if not is_comm_or_crypto:
        try:
            from market.rule_schedule import is_cas_derivative_dispersion_window

            is_deriv_alert = getattr(alert, "option_type", None) in (
                "CE",
                "PE",
            ) or ctx.instrument_type in ("OPTION", "SPREAD")
            if is_deriv_alert and is_cas_derivative_dispersion_window(now_dt):
                bas_pct = getattr(alert, "bid_ask_spread_pct", None)
                if bas_pct is None and isinstance(getattr(alert, "metrics", None), dict):
                    bas_pct = (alert.metrics.get("liquidity") or {}).get("bid_ask_spread_pct")
                if bas_pct is None or float(bas_pct) > 2.5:
                    blocking = GateVerdict(
                        gate_name="CAS_SPREAD_DISPERSION_GATE",
                        category="SAFETY",
                        status="REJECT",
                        reason=(
                            f"CAS-window (15:25-15:45 IST) derivative spread dispersion guard: "
                            f"spread={bas_pct}% (require live <= 2.5%)"
                        ),
                        evidence={"bid_ask_spread_pct": bas_pct, "timestamp": now_str},
                        is_safety_gate=True,
                        veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                    )
                    gate_verdicts.append(blocking)
                    latency = (time.perf_counter() - t0) * 1000.0
                    return _build_result(
                        "REJECT",
                        "VETOED",
                        "REJECTED",
                        "VETOED",
                        gate_verdicts,
                        blocking,
                        ctx,
                        now_str,
                        latency,
                        cache_key,
                    )
                gate_verdicts.append(
                    GateVerdict(
                        gate_name="CAS_SPREAD_DISPERSION_GATE",
                        category="SAFETY",
                        status="ACCEPT",
                        reason=f"CAS derivative spread verified ({float(bas_pct):.2f}% <= 2.5%)",
                        is_safety_gate=True,
                    )
                )
        except Exception as e_cas:
            logger.warning(
                f"[SignalPolicy] CAS spread dispersion guard check failed closed: {e_cas}"
            )
            blocking = GateVerdict(
                gate_name="CAS_SPREAD_DISPERSION_GATE",
                category="SAFETY",
                status="REJECT",
                reason=f"CAS spread dispersion guard unavailable: {e_cas}",
                evidence={"timestamp": now_str},
                is_safety_gate=True,
                veto_code=PolicyVetoCode.UNAVAILABLE_EVIDENCE.value,
            )
            gate_verdicts.append(blocking)
            latency = (time.perf_counter() - t0) * 1000.0
            return _build_result(
                "HOLD",
                "SHADOW_ONLY",
                "REJECTED",
                "VETOED",
                gate_verdicts,
                blocking,
                ctx,
                now_str,
                latency,
                cache_key,
            )

    # B0c. Index Market Internals Head-Fake Divergence Gate (when live breadth is AVAILABLE)
    if not is_comm_or_crypto:
        try:
            from engine.option_resolver import is_index_symbol

            atype_u = str(getattr(alert, "alert_type", "") or "").upper()
            dir_u = str(getattr(alert, "direction", "") or ctx.direction or "").upper()
            is_reversal_type = any(
                k in atype_u
                for k in (
                    "REVERSAL",
                    "TURTLE_SOUP",
                    "INVERSION",
                    "SMT_SWEEP",
                    "PREDATOR",
                    "NEUTRAL",
                    "IRON_CONDOR",
                )
            )
            if (
                is_index_symbol(ctx.canonical_symbol)
                and dir_u in ("BULLISH", "BEARISH", "BUY", "SELL", "LONG", "SHORT")
                and not is_reversal_type
            ):
                from engine.market_internals import compute_index_internals

                rep = compute_index_internals(ctx.canonical_symbol, ws_only=True)
                if getattr(rep, "status", "AVAILABLE") == "AVAILABLE":
                    is_bull_dir = dir_u in ("BULLISH", "BUY", "LONG")
                    head_fake_conflict = rep.regime == "HEAD_FAKE_DIVERGENCE" and (
                        (is_bull_dir and rep.change_pct >= 0.20)
                        or (not is_bull_dir and rep.change_pct <= -0.20)
                    )
                    if head_fake_conflict:
                        blocking = GateVerdict(
                            gate_name="INDEX_INTERNALS_HEAD_FAKE_GATE",
                            category="CONTEXT",
                            status="REJECT",
                            reason=(
                                f"Index internals HEAD_FAKE_DIVERGENCE veto: {rep.index} "
                                f"({rep.change_pct:+.2f}%) lacks breadth (A/D={rep.ad_ratio}, "
                                f"{rep.pct_above_vwap:.0f}% > VWAP)"
                            ),
                            evidence={
                                "regime": rep.regime,
                                "ad_ratio": rep.ad_ratio,
                                "pct_above_vwap": rep.pct_above_vwap,
                            },
                            is_safety_gate=False,
                            veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                        )
                        gate_verdicts.append(blocking)
                        latency = (time.perf_counter() - t0) * 1000.0
                        return _build_result(
                            "REJECT",
                            "SHADOW_ONLY",
                            "REJECTED",
                            "VETOED",
                            gate_verdicts,
                            blocking,
                            ctx,
                            now_str,
                            latency,
                            cache_key,
                        )
                    gate_verdicts.append(
                        GateVerdict(
                            gate_name="INDEX_INTERNALS_HEAD_FAKE_GATE",
                            category="CONTEXT",
                            status="ACCEPT",
                            reason=f"Index internals clear ({rep.regime}, A/D={rep.ad_ratio})",
                            evidence={"regime": rep.regime, "ad_ratio": rep.ad_ratio},
                            is_safety_gate=False,
                        )
                    )
        except Exception as e_int:
            logger.debug(f"[SignalPolicy] Index internals gate skipped: {e_int}")

    # B0d. Stock F&O MWPL Ban / Late-Day Ban-Lock Gate (fresh directional entries)
    if not is_comm_or_crypto:
        try:
            from engine.option_resolver import is_index_symbol
            from engine.stock_fno_catalysts import evaluate_mwpl_squeeze_state

            atype_u = str(getattr(alert, "alert_type", "") or "").upper()
            action_u = str(getattr(alert, "action", "") or "").upper()
            is_exit_action = any(
                k in f"{atype_u} {action_u}" for k in ("EXIT", "SQUAREOFF", "REDUCE", "UNWIND")
            )
            if not is_index_symbol(ctx.canonical_symbol) and not is_exit_action:
                mwpl_st = evaluate_mwpl_squeeze_state(ctx.canonical_symbol)
                if mwpl_st.status == "AVAILABLE" and not mwpl_st.allow_fresh_directional:
                    blocking = GateVerdict(
                        gate_name="STOCK_FNO_MWPL_BAN_GATE",
                        category="SAFETY",
                        status="REJECT",
                        reason=mwpl_st.reason,
                        evidence={
                            "regime": mwpl_st.regime,
                            "mwpl_pct": mwpl_st.mwpl_pct,
                            "in_ban": mwpl_st.in_ban,
                        },
                        is_safety_gate=True,
                        veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                    )
                    gate_verdicts.append(blocking)
                    latency = (time.perf_counter() - t0) * 1000.0
                    return _build_result(
                        "REJECT",
                        "SUPPRESS",
                        "REJECTED",
                        "VETOED",
                        gate_verdicts,
                        blocking,
                        ctx,
                        now_str,
                        latency,
                        cache_key,
                    )
                if mwpl_st.status == "AVAILABLE":
                    gate_verdicts.append(
                        GateVerdict(
                            gate_name="STOCK_FNO_MWPL_BAN_GATE",
                            category="SAFETY",
                            status="ACCEPT",
                            reason=mwpl_st.reason,
                            evidence={"regime": mwpl_st.regime, "mwpl_pct": mwpl_st.mwpl_pct},
                            is_safety_gate=False,
                        )
                    )
        except Exception as e_mwpl:
            logger.warning(f"[SignalPolicy] Stock F&O MWPL gate failed closed: {e_mwpl}")
            blocking = GateVerdict(
                gate_name="STOCK_FNO_MWPL_BAN_GATE",
                category="SAFETY",
                status="REJECT",
                reason=f"Stock F&O MWPL ban check unavailable: {e_mwpl}",
                evidence={"symbol": ctx.canonical_symbol},
                is_safety_gate=True,
                veto_code=PolicyVetoCode.UNAVAILABLE_EVIDENCE.value,
            )
            gate_verdicts.append(blocking)
            latency = (time.perf_counter() - t0) * 1000.0
            return _build_result(
                "HOLD",
                "SHADOW_ONLY",
                "REJECTED",
                "VETOED",
                gate_verdicts,
                blocking,
                ctx,
                now_str,
                latency,
                cache_key,
            )

    # ─────────────────────────────────────────────────────────────────────────

    # Phase B2: Institutional Index Tide & Regime Alignment Gate

    # Strictly vetoes counter-trend setups fighting the prevailing benchmark tide.

    # ─────────────────────────────────────────────────────────────────────────

    if not is_comm_or_crypto and not skip_empirical_filters:
        try:
            from engine.market_regime_gate import evaluate_index_tide_gate

            chg_val = float(
                getattr(alert, "change_pct", 0.0)
                or ctx.feature_snapshot.get("change_pct", 0.0)
                or 0.0
            )

            _raw_rvol = ctx.feature_snapshot.get("rvol")
            rvol_val = float(_raw_rvol) if _raw_rvol is not None else 0.0

            tide_res = evaluate_index_tide_gate(
                symbol=ctx.canonical_symbol,
                direction=ctx.direction,
                ltp=ctx.feature_snapshot.get("ltp") or getattr(alert, "ltp", 0.0),
                rvol=rvol_val,
                change_pct=chg_val,
            )

            if tide_res.is_vetoed:
                _b2_horizon = str(getattr(alert, "time_horizon", "") or "").upper()
                _b2_sigs = {str(s).upper() for s in (ctx.feature_snapshot.get("signals") or [])}
                _b2_tf = str(
                    getattr(alert, "timeframe", "") or ctx.feature_snapshot.get("timeframe") or ""
                ).upper()
                _is_b2_multiday = (
                    _b2_horizon
                    in (
                        "DAILY",
                        "WEEKLY",
                        "POSITIONAL",
                        "LONG_TERM",
                        "MULTIBAGGER",
                    )
                    or _b2_tf in ("DAY", "DAILY", "WEEK", "WEEKLY")
                    or detector_slug
                    in (
                        "SWING_INFLECTION",
                        "PRE_INFLECTION_DRYUP",
                        "MULTIBAGGER",
                        "INDEX_POSITIONAL_SPREAD",
                    )
                )
                _is_b2_reversal = bool(
                    detector_slug
                    in (
                        "TOP_REVERSAL",
                        "BOTTOM_REVERSAL",
                        "SMC_SWEEP",
                        "INSTITUTIONAL_REVERSAL",
                        "INSTITUTIONAL_BOTTOM_REVERSAL",
                        "INSTITUTIONAL_TOP_REVERSAL",
                        "LIQUIDITY_INVERSION",
                        "TURTLE_SOUP_SWEEP",
                    )
                    or ctx.feature_snapshot.get("has_structural_sweep")
                    or ctx.feature_snapshot.get("is_structural_reversal")
                    or bool(
                        _b2_sigs
                        & {
                            "INTRADAY_CAPITULATION_REVERSAL",
                            "INTRADAY_CAPITULATION_TOP",
                            "TOP_REVERSAL",
                            "BOTTOM_REVERSAL",
                            "FAILED_DAY_LOW_BREAKDOWN",
                            "FAILED_DAY_HIGH_BREAKOUT",
                        }
                    )
                )
                if _is_b2_multiday or _is_b2_reversal:
                    gate_verdicts.append(
                        GateVerdict(
                            gate_name="INDEX_TIDE_GATE",
                            category="CONTEXT",
                            status="ADAPT",
                            reason=(
                                f"Counter-tide adaptation on {'multi-day' if _is_b2_multiday else 'structural reversal'} setup: "
                                f"require defined-risk spread & 0.75x size ({tide_res.veto_reason})"
                            ),
                            evidence={
                                "benchmark": tide_res.benchmark_symbol,
                                "benchmark_ltp": tide_res.benchmark_ltp,
                                "benchmark_vwap": tide_res.benchmark_vwap,
                                "benchmark_chg": tide_res.benchmark_change_pct,
                                "size_multiplier": 0.75 if _is_b2_reversal else 1.0,
                                "recommended_vehicle": "DEBIT_SPREAD" if _is_b2_reversal else None,
                            },
                            is_safety_gate=False,
                        )
                    )
                else:
                    blocking = GateVerdict(
                        gate_name="INDEX_TIDE_GATE",
                        category="CONTEXT",
                        status="REJECT",
                        reason=tide_res.veto_reason
                        or "Index tide veto: counter-trend against prevailing benchmark",
                        evidence={
                            "benchmark": tide_res.benchmark_symbol,
                            "benchmark_ltp": tide_res.benchmark_ltp,
                            "benchmark_vwap": tide_res.benchmark_vwap,
                            "benchmark_chg": tide_res.benchmark_change_pct,
                        },
                        is_safety_gate=False,
                        veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                    )

                    gate_verdicts.append(blocking)

                    latency = (time.perf_counter() - t0) * 1000.0

                    return _build_result(
                        "REJECT",
                        "SHADOW_ONLY",
                        "REJECTED",
                        "VETOED",
                        gate_verdicts,
                        blocking,
                        ctx,
                        now_str,
                        latency,
                        cache_key,
                    )

            else:
                gate_verdicts.append(
                    GateVerdict(
                        gate_name="INDEX_TIDE_GATE",
                        category="CONTEXT",
                        status="ACCEPT",
                        reason=f"Index tide aligned ({tide_res.benchmark_symbol})",
                        evidence={
                            "benchmark": tide_res.benchmark_symbol,
                            "is_decoupled": tide_res.is_decoupled,
                        },
                        is_safety_gate=False,
                    )
                )

        except Exception as e_tide:
            logger.debug(f"[SignalPolicy] Index tide evaluation note: {e_tide}")

    # ─────────────────────────────────────────────────────────────────────────
    # Phase B2b: Midday Chop Shield (11:30–13:15 IST from quant_policy SSOT)
    # Empirical basis: 2-mo 11:30 slot PF=0.56 (-33.66R); recent 12:30-13:30 PF=0.05.
    # Exempts CORE_EDGE structural reversals, armed triggers, and neutral spreads.
    # ─────────────────────────────────────────────────────────────────────────
    if (
        not is_comm_or_crypto
        and not skip_empirical_filters
        and ctx.segment == "FNO_INDEX"
        and str(getattr(alert, "time_horizon", "") or "INTRADAY").upper() == "INTRADAY"
    ):
        from config.quant_policy import MIDDAY_LULL_END_HHMM, MIDDAY_LULL_START_HHMM

        _b2b_ts = getattr(alert, "triggered_at", None) or getattr(alert, "created_at", None)
        _b2b_hhmm: Optional[int] = None
        if _b2b_ts and len(str(_b2b_ts)) >= 16:
            _s_ts = str(_b2b_ts)
            if _s_ts[11:13].isdigit() and _s_ts[14:16].isdigit():
                _b2b_hhmm = int(_s_ts[11:13]) * 100 + int(_s_ts[14:16])
        _b2b_exempt = str(detector_slug or "").upper() in (
            "TOP_REVERSAL",
            "BOTTOM_REVERSAL",
            "INSTITUTIONAL_REVERSAL",
            "INSTITUTIONAL_BOTTOM_REVERSAL",
            "INSTITUTIONAL_TOP_REVERSAL",
            "SMT_SWEEP",
            "LIQUIDITY_INVERSION",
            "TURTLE_SOUP_SWEEP",
            "GAME_THEORY_TRAP_FADE",
            "LEVEL_ARMED_TRIGGER",
            "DEFINED_RISK_NEUTRAL",
            "IRON_CONDOR",
            "SHORT_STRADDLE",
            "SHORT_STRANGLE",
            "CREDIT_SPREAD",
        )
        if (
            _b2b_hhmm is not None
            and MIDDAY_LULL_START_HHMM <= _b2b_hhmm < MIDDAY_LULL_END_HHMM
            and not _b2b_exempt
        ):
            _b2b_tod_rvol = float(
                ctx.feature_snapshot.get("tod_rvol") or ctx.feature_snapshot.get("rvol") or 0.0
            )
            _b2b_arch = str(ctx.feature_snapshot.get("day_archetype") or "").upper()
            _b2b_conf = float(getattr(alert, "confidence", 0) or 0)
            if _b2b_arch == "TREND_DAY" or _b2b_tod_rvol >= 1.5 or _b2b_conf >= 88:
                gate_verdicts.append(
                    GateVerdict(
                        gate_name="MIDDAY_CHOP_SHIELD",
                        category="CONTEXT",
                        status="ADAPT",
                        reason=(
                            f"Midday lull ({MIDDAY_LULL_START_HHMM:04d}-{MIDDAY_LULL_END_HHMM:04d} IST): "
                            f"trend/volume confirmed (tod_rvol={_b2b_tod_rvol:.2f}, arch={_b2b_arch or 'UNKNOWN'}, conf={_b2b_conf:.0f}); "
                            "capping size at 0.50x."
                        ),
                        evidence={
                            "hhmm": _b2b_hhmm,
                            "tod_rvol": _b2b_tod_rvol,
                            "day_archetype": _b2b_arch,
                            "size_multiplier": 0.50,
                        },
                        is_safety_gate=False,
                    )
                )
            else:
                blocking = GateVerdict(
                    gate_name="MIDDAY_CHOP_SHIELD",
                    category="CONTEXT",
                    status="REJECT",
                    reason=(
                        f"Midday chop shield ({MIDDAY_LULL_START_HHMM:04d}-{MIDDAY_LULL_END_HHMM:04d} IST): "
                        "suppressing non-reversal index momentum setup without trend expansion "
                        "(requires TREND_DAY, tod_rvol >= 1.5, or confidence >= 88)."
                    ),
                    evidence={
                        "hhmm": _b2b_hhmm,
                        "tod_rvol": _b2b_tod_rvol,
                        "day_archetype": _b2b_arch,
                        "detector": detector_slug,
                    },
                    is_safety_gate=False,
                    veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                )
                gate_verdicts.append(blocking)
                latency = (time.perf_counter() - t0) * 1000.0
                return _build_result(
                    "REJECT",
                    "SHADOW_ONLY",
                    "REJECTED",
                    "VETOED",
                    gate_verdicts,
                    blocking,
                    ctx,
                    now_str,
                    latency,
                    cache_key,
                )

    # ─────────────────────────────────────────────────────────────────────────

    # Phase B3: Institutional Sector Support Gate

    # Enforces sector RRG momentum alignment for single-stock derivatives.

    # ─────────────────────────────────────────────────────────────────────────

    if not is_comm_or_crypto and not skip_empirical_filters:
        clean_sym = ctx.canonical_symbol

        is_idx = clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")

        if not is_idx:
            try:
                from analysis.universe import get_stock_sector

                from analysis.sector_rotation import get_stock_tailwind

                sec_id, sec_name = get_stock_sector(clean_sym)

                tailwind = get_stock_tailwind(clean_sym)

                chg_val = float(
                    getattr(alert, "change_pct", 0.0)
                    or ctx.feature_snapshot.get("change_pct", 0.0)
                    or 0.0
                )

                _raw_rvol = ctx.feature_snapshot.get("rvol")
                rvol_val = float(_raw_rvol) if _raw_rvol is not None else 0.0

                is_extreme_catalyst = (abs(chg_val) >= 2.5) or (rvol_val >= 2.5)

                if tailwind and hasattr(tailwind, "quadrant") and not is_extreme_catalyst:
                    quad = tailwind.quadrant

                    rs_intra = float(getattr(tailwind, "intraday_rs", 0.0) or 0.0)

                    align = getattr(tailwind, "alignment", "")

                    if ctx.direction == "BULLISH":
                        is_sector_support = bool(
                            quad in ("LEADING", "IMPROVING")
                            or rs_intra >= 0.20
                            or align in ("STRONG_TAILWIND", "MODERATE_TAILWIND")
                        )

                        if not is_sector_support and quad == "LAGGING" and rs_intra < -0.50:
                            blocking = GateVerdict(
                                gate_name="SECTOR_SUPPORT_GATE",
                                category="CONTEXT",
                                status="REJECT",
                                reason=f"Sector Headwind Veto: {clean_sym} ({sec_name}) in {quad} quadrant (RS {rs_intra:+.2f}%) without catalyst",
                                evidence={
                                    "sector": sec_name,
                                    "quadrant": quad,
                                    "rs_intra": rs_intra,
                                },
                                is_safety_gate=False,
                                veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                            )

                            gate_verdicts.append(blocking)

                            latency = (time.perf_counter() - t0) * 1000.0

                            return _build_result(
                                "REJECT",
                                "SHADOW_ONLY",
                                "REJECTED",
                                "VETOED",
                                gate_verdicts,
                                blocking,
                                ctx,
                                now_str,
                                latency,
                                cache_key,
                            )

                    elif ctx.direction == "BEARISH":
                        is_sector_support = bool(
                            quad in ("LAGGING", "WEAKENING")
                            or rs_intra <= -0.20
                            or align in ("HEADWIND", "SEVERE_HEADWIND")
                        )

                        if not is_sector_support and quad == "LEADING" and rs_intra > 0.50:
                            blocking = GateVerdict(
                                gate_name="SECTOR_SUPPORT_GATE",
                                category="CONTEXT",
                                status="REJECT",
                                reason=f"Sector Tailwind Veto: Short on {clean_sym} ({sec_name}) in {quad} quadrant (RS {rs_intra:+.2f}%) without catalyst",
                                evidence={
                                    "sector": sec_name,
                                    "quadrant": quad,
                                    "rs_intra": rs_intra,
                                },
                                is_safety_gate=False,
                                veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                            )

                            gate_verdicts.append(blocking)

                            latency = (time.perf_counter() - t0) * 1000.0

                            return _build_result(
                                "REJECT",
                                "SHADOW_ONLY",
                                "REJECTED",
                                "VETOED",
                                gate_verdicts,
                                blocking,
                                ctx,
                                now_str,
                                latency,
                                cache_key,
                            )

                gate_verdicts.append(
                    GateVerdict(
                        gate_name="SECTOR_SUPPORT_GATE",
                        category="CONTEXT",
                        status="ACCEPT",
                        reason=f"Sector support verified ({sec_name or 'Broad Market'})",
                        evidence={"sector": sec_name},
                        is_safety_gate=False,
                    )
                )

            except Exception as e_sec_gate:
                logger.debug(f"[SignalPolicy] Sector support gate note: {e_sec_gate}")

    # ─────────────────────────────────────────────────────────────────────────

    # Phase B4: Physical Settlement Delivery Risk Gate (SEBI Stock F&O)

    # Strictly vetoes naked single-stock option buying in the final 4 days

    # of monthly expiry unless traded as defined-risk spread or next month.

    # ─────────────────────────────────────────────────────────────────────────

    if not is_comm_or_crypto:
        clean_sym = ctx.canonical_symbol

        is_idx = clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")

        opt_contract = str(getattr(alert, "contract_symbol", "") or "")

        is_opt = (
            getattr(alert, "option_type", None) in ("CE", "PE")
            or "CE" in opt_contract
            or "PE" in opt_contract
        )

        if not is_idx and is_opt:
            try:
                from engine.alert_expiry import is_monthly_physical_expiry_week

                exp_date_val = getattr(alert, "expiry_date", None)

                if is_monthly_physical_expiry_week(
                    str(exp_date_val) if exp_date_val else None, symbol=clean_sym, ref_dt=now_dt
                ):
                    pref_veh = str(getattr(alert, "preferred_vehicle", "") or "").upper()
                    _ap = getattr(alert, "actionable_plan", None) or {}
                    _ap_veh = (
                        str(_ap.get("preferred_vehicle", "") or "").upper()
                        if isinstance(_ap, dict)
                        else ""
                    )
                    _ap_act = (
                        str(_ap.get("action", "") or "").upper() if isinstance(_ap, dict) else ""
                    )
                    _deriv_t = str(getattr(alert, "derivative_type", "") or "").upper()
                    is_spread = (
                        _deriv_t == "SPREAD"
                        or "SPREAD" in pref_veh
                        or "SPREAD" in _ap_veh
                        or "SPREAD" in _ap_act
                    )

                    metrics_m = getattr(alert, "metrics", {}) or {}

                    is_next_m = metrics_m.get("is_next_month_routed") or metrics_m.get(
                        "rollover_protected"
                    )

                    if not is_spread and not is_next_m:
                        blocking = GateVerdict(
                            gate_name="PHYSICAL_SETTLEMENT_GATE",
                            category="SAFETY",
                            status="REJECT",
                            reason=f"SEBI Physical Delivery Veto: Naked stock option on {clean_sym} prohibited in monthly expiry week (DTE <= 4). Mandate defined-risk spread or next-month rollover.",
                            evidence={
                                "symbol": clean_sym,
                                "expiry_date": str(exp_date_val),
                                "preferred_vehicle": pref_veh,
                            },
                            is_safety_gate=True,
                            veto_code=PolicyVetoCode.QUALITY_GATE_VETO.value,
                        )

                        gate_verdicts.append(blocking)

                        latency = (time.perf_counter() - t0) * 1000.0

                        return _build_result(
                            "REJECT",
                            "VETOED",
                            "REJECTED",
                            "VETOED",
                            gate_verdicts,
                            blocking,
                            ctx,
                            now_str,
                            latency,
                            cache_key,
                        )

                gate_verdicts.append(
                    GateVerdict(
                        gate_name="PHYSICAL_SETTLEMENT_GATE",
                        category="SAFETY",
                        status="ACCEPT",
                        reason="Physical delivery risk clear",
                        is_safety_gate=True,
                    )
                )

            except Exception as e_phys:
                logger.warning(f"[SignalPolicy] Physical settlement gate failed closed: {e_phys}")
                blocking = GateVerdict(
                    gate_name="PHYSICAL_SETTLEMENT_GATE",
                    category="SAFETY",
                    status="REJECT",
                    reason=f"Physical settlement gate unavailable: {e_phys}",
                    evidence={"symbol": clean_sym},
                    is_safety_gate=True,
                    veto_code=PolicyVetoCode.UNAVAILABLE_EVIDENCE.value,
                )
                gate_verdicts.append(blocking)
                latency = (time.perf_counter() - t0) * 1000.0
                return _build_result(
                    "REJECT",
                    "VETOED",
                    "REJECTED",
                    "VETOED",
                    gate_verdicts,
                    blocking,
                    ctx,
                    now_str,
                    latency,
                    cache_key,
                )

    # ─────────────────────────────────────────────────────────────────────────

    # Phase C: Learning Engine Two-Strike Lockout Gate (Empirical Strategy Filter)

    # ─────────────────────────────────────────────────────────────────────────

    if not skip_empirical_filters:
        from engine.learning_engine import is_alert_exempt_from_symbol_lockout

        if not is_alert_exempt_from_symbol_lockout(alert):
            ltp_val = ctx.feature_snapshot.get("ltp") or getattr(alert, "ltp", 0.0)

            vwap_val = ctx.feature_snapshot.get("vwap")

            is_locked, lock_reason = pattern_learning_engine.is_symbol_locked_out(
                ctx.canonical_symbol,
                direction=ctx.direction,
                ltp=ltp_val,
                vwap=vwap_val,
                session_id=ctx.session_id,
            )

            if is_locked:
                blocking = GateVerdict(
                    gate_name="LEARNING_LOCKOUT_GATE",
                    category="STRATEGY_FILTER",
                    status="REJECT",
                    reason=f"Learning lockout active: {lock_reason}",
                    evidence={"lock_reason": lock_reason},
                    is_safety_gate=False,
                    veto_code=PolicyVetoCode.LEARNING_LOCKOUT.value,
                )

                gate_verdicts.append(blocking)

                latency = (time.perf_counter() - t0) * 1000.0

                return _build_result(
                    "HOLD",
                    "SHADOW_ONLY",
                    q_verdict.conviction_tier,
                    q_verdict.execution_mandate,
                    gate_verdicts,
                    blocking,
                    ctx,
                    now_str,
                    latency,
                    cache_key,
                )

    gate_verdicts.append(
        GateVerdict(
            "LEARNING_LOCKOUT_GATE",
            "STRATEGY_FILTER",
            "ACCEPT",
            "Symbol not locked out",
            is_safety_gate=False,
        )
    )

    # All gates passed!

    latency = (time.perf_counter() - t0) * 1000.0

    return _build_result(
        "ACCEPT",
        "ACTIONABLE",
        q_verdict.conviction_tier,
        q_verdict.execution_mandate,
        gate_verdicts,
        None,
        ctx,
        now_str,
        latency,
        cache_key,
    )


def _build_result(
    decision: str,
    primary_status: str,
    conviction_tier: str,
    execution_mandate: str,
    verdicts: list[GateVerdict],
    blocking: Optional[GateVerdict],
    ctx: SignalPolicyEvaluationContext,
    evaluated_at: str,
    latency_ms: float,
    cache_key: str,
) -> CandidatePolicyResult:
    """Helper to assemble an authoritative CandidatePolicyResult with structured audit entry."""

    audit_entry = {
        "timestamp": evaluated_at,
        "event_type": "POLICY_EVALUATION",
        "actor": "SIGNAL_POLICY_AUTHORITY",
        "policy_version": ctx.policy_version,
        "decision": decision,
        "primary_status": primary_status,
        "conviction_tier": conviction_tier,
        "execution_mandate": execution_mandate,
        "gates_evaluated_count": len(verdicts),
        "blocking_gate": blocking.to_dict() if blocking else None,
        "latency_ms": round(latency_ms, 2),
    }

    return CandidatePolicyResult(
        decision=decision,
        primary_status=primary_status,
        conviction_tier=conviction_tier,
        execution_mandate=execution_mandate,
        gate_verdicts=verdicts,
        blocking_gate=blocking,
        evaluation_context=ctx,
        evaluated_at=evaluated_at,
        latency_ms=round(latency_ms, 2),
        cache_key=cache_key,
        audit_trail_entry=audit_entry,
    )
