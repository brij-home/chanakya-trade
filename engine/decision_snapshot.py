"""
engine/decision_snapshot.py
───────────────────────────
Immutable Context-First Signal Decision Snapshot (P1 Architecture).

Separates raw feature collection from gate judgment:
  1. ``FeatureSnapshot`` freezes structured market, liquidity, regime, structure,
     and flow inputs at decision formation time with explicit source provenance.
  2. ``PillarEvidence`` models each evaluation pillar with explicit four-state
     epistemic status (``PRESENT`` | ``UNAVAILABLE`` | ``CONTRADICTED`` |
     ``NOT_APPLICABLE``) so missing telemetry can never pass as neutral or clean.
  3. ``DecisionSnapshot`` captures one immutable pre-policy snapshot per episode
     version and produces a deterministic ``snapshot_hash`` for replay and audit parity.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Literal, Optional

from config.constants import IST
from engine.alert_identity import canonical_alert_symbol

EvidenceState = Literal["PRESENT", "UNAVAILABLE", "CONTRADICTED", "NOT_APPLICABLE"]


@dataclass(frozen=True)
class PillarEvidence:
    """Explicit epistemic status of one structured signal evaluation pillar."""

    name: str
    state: EvidenceState
    source: str = ""
    as_of: Optional[str] = None
    detail: str = ""

    @property
    def is_present(self) -> bool:
        return self.state == "PRESENT"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FeatureSnapshot:
    """Frozen structured feature snapshot captured prior to signal policy evaluation."""

    spot: Optional[float] = None
    vwap: Optional[float] = None
    atr_5m: Optional[float] = None
    atr_daily: Optional[float] = None
    rvol_ratio: Optional[float] = None
    rvol_source: str = "UNAVAILABLE"
    volume_verified: bool = False
    vix: Optional[float] = None
    vix_source: str = "UNAVAILABLE"
    vix_age_seconds: Optional[float] = None
    regime: str = "UNKNOWN"
    htf_bias: str = "UNKNOWN"
    mtf_status: str = "UNAVAILABLE"
    same_frame_fallback: bool = False
    nearest_demand_ob: Optional[float] = None
    nearest_supply_ob: Optional[float] = None
    delta_provenance: str = "UNAVAILABLE"
    liquidity_status: str = "UNKNOWN"
    bid_ask_spread_pct: Optional[float] = None
    option_chain_available: bool = False
    data_provenance: str = "UNKNOWN_PROVENANCE"
    adx_14: Optional[float] = None
    chop_14: Optional[float] = None
    er_12: Optional[float] = None
    atm_iv: Optional[float] = None
    vrp: Optional[float] = None
    net_gex_regime: str = "UNKNOWN"
    gex_call_wall: Optional[float] = None
    gex_put_wall: Optional[float] = None
    dte: Optional[float] = None
    execution_structure: str = "UNKNOWN"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DecisionSnapshot:
    """Immutable P1 decision snapshot binding episode, features, and 4 pillar verdicts."""

    snapshot_id: str
    episode_id: str
    decision_version: int
    symbol: str
    canonical_symbol: str
    exchange: str
    segment: str
    direction: str
    alert_type: str
    as_of: str
    policy_version: str
    features: FeatureSnapshot
    context_pillar: PillarEvidence
    location_pillar: PillarEvidence
    trigger_pillar: PillarEvidence
    flow_pillar: PillarEvidence
    snapshot_hash: str
    extra: dict[str, Any] = field(default_factory=dict)

    def present_core_pillars(self) -> list[str]:
        out: list[str] = []
        for pname, pev in (
            ("LOCATION", self.location_pillar),
            ("TRIGGER", self.trigger_pillar),
            ("FLOW", self.flow_pillar),
        ):
            if pev.state == "PRESENT":
                out.append(pname)
        return out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _to_opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return f


def build_decision_snapshot_from_alert(
    alert: Any,
    *,
    policy_version: str = "2026.12.01",
    feature_bundle: Optional[dict[str, Any]] = None,
) -> DecisionSnapshot:
    """Construct an immutable DecisionSnapshot purely from structured alert/feature fields."""
    raw_sym = str(getattr(alert, "symbol", "") or "")
    canon_sym = canonical_alert_symbol(raw_sym) or raw_sym.upper()
    exch = str(getattr(alert, "exchange", "NSE") or "NSE").upper()
    seg = str(getattr(alert, "segment", "EQUITY") or "EQUITY").upper()
    dir_u = str(getattr(alert, "direction", "NEUTRAL") or "NEUTRAL").upper()
    atype = str(getattr(alert, "alert_type", "GENERIC") or "GENERIC").upper()
    aid = str(getattr(alert, "alert_id", "") or getattr(alert, "id", "") or "EP")
    episode_id = str(getattr(alert, "episode_id", "") or f"{aid}-ep1")
    decision_ver = int(getattr(alert, "decision_version", 1) or 1)
    as_of = str(
        getattr(alert, "timestamp", None)
        or getattr(alert, "created_at", None)
        or datetime.now(IST).isoformat()
    )

    metrics = dict(getattr(alert, "metrics", None) or {})
    if feature_bundle and isinstance(feature_bundle, dict):
        for k, v in feature_bundle.items():
            metrics.setdefault(k, v)
    plan = getattr(alert, "actionable_plan", None) or {}
    sigs = {str(s).upper() for s in (metrics.get("signals") or []) if s}
    sigs_joined = " ".join(sorted(sigs))
    mtf_ctx = metrics.get("mtf_context") if isinstance(metrics.get("mtf_context"), dict) else {}

    prov = str(
        getattr(alert, "data_provenance", None)
        or metrics.get("data_provenance")
        or "UNKNOWN_PROVENANCE"
    ).upper()

    features = FeatureSnapshot(
        spot=_to_opt_float(getattr(alert, "underlying_spot", None) or getattr(alert, "ltp", None)),
        vwap=_to_opt_float(metrics.get("vwap") or getattr(alert, "vwap", None)),
        atr_5m=_to_opt_float(metrics.get("atr_5m") or metrics.get("atr")),
        atr_daily=_to_opt_float(metrics.get("atr_daily") or metrics.get("daily_atr")),
        rvol_ratio=_to_opt_float(metrics.get("rvol") or metrics.get("hybrid_rvol")),
        rvol_source=str(
            metrics.get("rvol_source") or ("MEASURED" if metrics.get("rvol") else "UNAVAILABLE")
        ),
        volume_verified=bool(
            metrics.get("volume_verified", bool(_to_opt_float(metrics.get("rvol"))))
        ),
        vix=_to_opt_float(metrics.get("india_vix") or metrics.get("vix")),
        vix_source=str(
            metrics.get("vix_source")
            or (
                "EXPLICIT_OR_LIVE"
                if metrics.get("india_vix") or metrics.get("vix")
                else "UNAVAILABLE"
            )
        ),
        vix_age_seconds=_to_opt_float(metrics.get("vix_age_seconds")),
        regime=str(
            metrics.get("regime")
            or metrics.get("market_regime")
            or getattr(alert, "regime", None)
            or "UNKNOWN"
        ),
        htf_bias=str(
            metrics.get("htf_bias")
            or mtf_ctx.get("htf_bias")
            or getattr(alert, "htf_bias", None)
            or "UNKNOWN"
        ),
        mtf_status=str(metrics.get("mtf_status") or ("AVAILABLE" if mtf_ctx else "UNAVAILABLE")),
        same_frame_fallback=bool(
            metrics.get("same_frame_mtf_fallback") or mtf_ctx.get("same_frame_fallback", False)
        ),
        nearest_demand_ob=_to_opt_float(metrics.get("nearest_demand_ob")),
        nearest_supply_ob=_to_opt_float(metrics.get("nearest_supply_ob")),
        delta_provenance=str(metrics.get("delta_provenance") or "UNAVAILABLE"),
        liquidity_status=str(
            plan.get("liquidity_status") or metrics.get("liquidity_status") or "UNKNOWN"
        ),
        bid_ask_spread_pct=_to_opt_float(
            plan.get("bid_ask_spread_pct") or metrics.get("bid_ask_spread_pct")
        ),
        option_chain_available=bool(metrics.get("option_chain_available", False)),
        data_provenance=prov,
        adx_14=_to_opt_float(metrics.get("adx_14") or metrics.get("adx")),
        chop_14=_to_opt_float(metrics.get("chop_14") or metrics.get("chop")),
        er_12=_to_opt_float(metrics.get("er_12")),
        atm_iv=_to_opt_float(metrics.get("iv_atm") or metrics.get("atm_iv")),
        vrp=_to_opt_float(metrics.get("vrp")),
        net_gex_regime=str(metrics.get("net_gex_regime") or metrics.get("gex_regime") or "UNKNOWN"),
        gex_call_wall=_to_opt_float(metrics.get("gex_call_wall")),
        gex_put_wall=_to_opt_float(metrics.get("gex_put_wall")),
        dte=_to_opt_float(metrics.get("dte") or getattr(alert, "dte", None)),
        execution_structure=str(
            plan.get("execution_structure") or metrics.get("execution_structure") or "UNKNOWN"
        ),
    )

    # 1. Context Pillar
    htf_u = features.htf_bias.upper()
    context_contradicted = (
        dir_u in ("BULLISH", "BUY", "LONG")
        and htf_u == "BEARISH"
        and not metrics.get("reversal_mode")
    ) or (
        dir_u in ("BEARISH", "SELL", "SHORT")
        and htf_u == "BULLISH"
        and not metrics.get("reversal_mode")
    )
    has_ctx = bool(
        metrics.get("htf_alignment")
        or (htf_u not in ("", "UNKNOWN", "NEUTRAL", "UNAVAILABLE"))
        or (features.regime.upper() not in ("", "UNKNOWN", "UNAVAILABLE"))
        or bool(metrics.get("is_index_macro_aligned"))
    )
    ctx_state: EvidenceState = (
        "CONTRADICTED" if context_contradicted else ("PRESENT" if has_ctx else "UNAVAILABLE")
    )
    context_pillar = PillarEvidence(
        name="CONTEXT",
        state=ctx_state,
        source=features.mtf_status,
        as_of=as_of,
        detail=f"regime={features.regime},htf={features.htf_bias}",
    )

    # 2. Location Pillar (structured price/level evidence ONLY)
    has_vwap = features.vwap is not None and features.vwap > 0
    has_ob = any(
        _to_opt_float(metrics.get(k)) is not None and _to_opt_float(metrics.get(k)) > 0
        for k in ("nearest_demand_ob", "nearest_supply_ob", "nearest_ob_zone")
    )
    has_struct_anchor = bool(
        has_vwap
        or has_ob
        or any(
            metrics.get(k)
            for k in (
                "in_ote_zone",
                "location_score",
                "at_key_level",
                "structural_zone",
                "has_key_level",
                "nearest_pdh",
                "nearest_pdl",
                "cpr_level",
                "structural_location",
                "volume_profile_tags",
                "fib_retracement_pct",
                "gex_call_wall",
                "gex_put_wall",
                "box_top",
            )
        )
        or (metrics.get("cpr_type") in ("NARROW", "AVERAGE"))
        or any(
            k in sigs_joined
            for k in (
                "VWAP",
                "OB",
                "DEMAND",
                "SUPPLY",
                "PDL",
                "PDH",
                "CPR",
                "IFVG",
                "FVG",
                "ORB",
                "DARVAS",
                "VCP",
                "VAL",
                "VAH",
                "POC",
            )
        )
    )
    location_pillar = PillarEvidence(
        name="LOCATION",
        state="PRESENT" if has_struct_anchor else "UNAVAILABLE",
        source="STRUCTURED_LEVELS",
        as_of=as_of,
        detail=f"vwap={has_vwap},ob={has_ob}",
    )

    # 3. Trigger Pillar (structured state/trigger confirmation ONLY; never bare numeric trigger_level)
    trig_val = _to_opt_float(getattr(alert, "trigger_level", None))
    stage_u = str(getattr(alert, "stage", "") or "").upper()
    has_trig = bool(
        metrics.get("trigger_confirmed")
        or metrics.get("c3_cisd_confirmed")
        or metrics.get("ifvg_confirmed")
        or stage_u in ("TRAILING_UPDATE", "T0_5_ACHIEVED", "T1_ACHIEVED")
        or any(
            k in sigs_joined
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
    trigger_pillar = PillarEvidence(
        name="TRIGGER",
        state="PRESENT" if has_trig else "UNAVAILABLE",
        source="STRUCTURED_TRIGGER",
        as_of=as_of,
        detail=f"trigger={trig_val},stage={stage_u}",
    )

    # 4. Flow Pillar
    rvol_v = features.rvol_ratio or 0.0
    voi_v = (
        _to_opt_float(metrics.get("vol_oi_ratio") or getattr(alert, "vol_oi_ratio", None)) or 0.0
    )
    delta_turn = str(metrics.get("multi_bar_delta_turn") or "").upper().strip()
    obi_v = _to_opt_float(metrics.get("obi_50"))
    has_obi = bool(
        obi_v is not None
        and (
            (dir_u in ("BULLISH", "BUY", "LONG") and obi_v >= 0.15)
            or (dir_u in ("BEARISH", "SELL", "SHORT") and obi_v <= -0.15)
        )
    )
    has_flow = bool(
        rvol_v >= 1.25
        or voi_v >= 1.2
        or metrics.get("has_flow")
        or metrics.get("follow_through_verified")
        or metrics.get("cvd_aligned")
        or (delta_turn not in ("", "NONE", "NEUTRAL", "FALSE", "0", "UNAVAILABLE"))
        or metrics.get("is_volume_dryup")
        or has_obi
        or (
            metrics.get("obv_divergence")
            and str(metrics.get("obv_divergence")).upper() not in ("NONE", "NEUTRAL", "UNAVAILABLE")
        )
        or (
            metrics.get("vsa_signal")
            and str(metrics.get("vsa_signal")).upper()
            not in ("NONE", "NEUTRAL", "VSA_UNAVAILABLE", "UNAVAILABLE")
        )
        or any(
            k in sigs_joined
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
    flow_pillar = PillarEvidence(
        name="FLOW",
        state="PRESENT" if has_flow else "UNAVAILABLE",
        source=features.delta_provenance,
        as_of=as_of,
        detail=f"rvol={rvol_v},voi={voi_v},obi={obi_v}",
    )

    canonical_payload = {
        "episode_id": episode_id,
        "decision_version": decision_ver,
        "symbol": raw_sym,
        "canonical_symbol": canon_sym,
        "exchange": exch,
        "segment": seg,
        "direction": dir_u,
        "alert_type": atype,
        "policy_version": policy_version,
        "features": asdict(features),
        "pillars": {
            "context": asdict(context_pillar),
            "location": asdict(location_pillar),
            "trigger": asdict(trigger_pillar),
            "flow": asdict(flow_pillar),
        },
    }
    snap_hash = hashlib.sha256(
        json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    ).hexdigest()[:20]

    return DecisionSnapshot(
        snapshot_id=f"ds-{snap_hash[:12]}",
        episode_id=episode_id,
        decision_version=decision_ver,
        symbol=raw_sym,
        canonical_symbol=canon_sym,
        exchange=exch,
        segment=seg,
        direction=dir_u,
        alert_type=atype,
        as_of=as_of,
        policy_version=policy_version,
        features=features,
        context_pillar=context_pillar,
        location_pillar=location_pillar,
        trigger_pillar=trigger_pillar,
        flow_pillar=flow_pillar,
        snapshot_hash=snap_hash,
    )
