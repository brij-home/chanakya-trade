"""
engine/council/seats.py
───────────────────────
Layer 1: 6 orthogonal F&O Desk Council seats emitting strict ``EvidenceBallot`` records.

Seats 1-5 are pure deterministic Python (0 LLM tokens, ~1ms).
Seat 6 (``red_team_critic``) produces deterministic falsification checks and is
optionally upgraded by an independent-family LLM critic inside ``debate.py``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from config.quant_policy import (
    ADR_EXHAUSTION_PCT,
    BENCHMARK_HEADWIND_VETO_PCT,
    MAX_OPTION_SPREAD_PCT_INDEX,
    MAX_OPTION_SPREAD_PCT_STOCK,
    MIN_NET_RR_ASYMMETRIC,
    MIN_OPTION_TURNOVER_CR_INDEX,
    MIN_OPTION_TURNOVER_CR_STOCK,
    MIN_OPTION_VOL_OI_RATIO,
    MWPL_BAN_ENTRY_PCT,
    MWPL_WATCH_PCT,
    VPIN_TOXIC_VETO,
)
from engine.council.evidence_packet import EvidencePacket

FNO_SEAT_IDS: tuple[str, ...] = (
    "structure_timing",
    "volatility_payoff",
    "microstructure_execution",
    "macro_event",
    "calibration_memory",
    "red_team_critic",
)

VALID_STANCES: frozenset[str] = frozenset(
    {"BULLISH", "BEARISH", "NEUTRAL", "NO_TRADE", "UNAVAILABLE"}
)


@dataclass
class EvidenceBallot:
    """Structured ballot emitted by one orthogonal F&O Desk Council seat."""

    seat_id: str
    seat_name: str
    stance: str  # BULLISH | BEARISH | NEUTRAL | NO_TRADE | UNAVAILABLE
    confidence: Optional[int]  # 0-100 or None when UNAVAILABLE
    hard_veto: bool = False
    veto_code: Optional[str] = None
    veto_reason: Optional[str] = None
    key_evidence_refs: list[str] = field(default_factory=list)
    rationale: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _eval_structure_timing(pkt: EvidencePacket) -> EvidenceBallot:
    refs: list[str] = []
    notes: list[str] = []
    score = 0
    evidence_count = 0

    if pkt.ltp is None or pkt.ltp <= 0:
        return EvidenceBallot(
            seat_id="structure_timing",
            seat_name="Structure & Timing",
            stance="UNAVAILABLE",
            confidence=None,
            key_evidence_refs=["ltp"],
            rationale=["Spot/underlying price unavailable; structure cannot be evaluated."],
        )

    if pkt.vwap is not None and pkt.vwap > 0:
        evidence_count += 1
        refs.append("vwap")
        if pkt.ltp >= pkt.vwap:
            score += 20
            notes.append(f"Trading above session VWAP ({pkt.vwap:,.2f}).")
        else:
            score -= 20
            notes.append(f"Trading below session VWAP ({pkt.vwap:,.2f}).")

    if pkt.structure_score is not None:
        evidence_count += 1
        refs.append("structure_score")
        score += max(-30, min(30, pkt.structure_score * 10))
        notes.append(f"Market structure {pkt.structure_regime} (score {pkt.structure_score:+d}).")

    if pkt.adr_exhaustion_pct is not None and pkt.adr_exhaustion_pct >= ADR_EXHAUSTION_PCT:
        evidence_count += 1
        refs.append("adr_exhaustion_pct")
        notes.append(
            f"ADR exhausted ({pkt.adr_exhaustion_pct:.0f}% >= {ADR_EXHAUSTION_PCT:.0f}%): avoid breakout chase; prefer pullback."
        )
        score = int(score * 0.5)

    if pkt.cpr_type and pkt.cpr_type.upper() == "WIDE":
        evidence_count += 1
        refs.append("cpr_type")
        notes.append(
            "Wide CPR core detected: rotational chop risk unless supported by strong RVOL."
        )

    if pkt.tod_rvol is not None or pkt.bar_rvol is not None:
        evidence_count += 1
        refs.append("tod_rvol/bar_rvol")
        best_rv = max(pkt.tod_rvol or 0.0, pkt.bar_rvol or 0.0)
        if best_rv >= 1.5:
            notes.append(f"Healthy participation (TOD/bar RVOL peak {best_rv:.2f}x).")
        elif best_rv < 0.7:
            score = int(score * 0.6)
            notes.append(f"Thin participation (TOD/bar RVOL peak {best_rv:.2f}x).")

    if evidence_count == 0:
        return EvidenceBallot(
            seat_id="structure_timing",
            seat_name="Structure & Timing",
            stance="UNAVAILABLE",
            confidence=None,
            key_evidence_refs=["ltp"],
            rationale=["Only spot price present; VWAP, structure, and RVOL context unavailable."],
        )

    if score >= 15:
        stance = "BULLISH"
    elif score <= -15:
        stance = "BEARISH"
    else:
        stance = "NEUTRAL"
    conf = max(35, min(90, 50 + abs(score)))
    return EvidenceBallot(
        seat_id="structure_timing",
        seat_name="Structure & Timing",
        stance=stance,
        confidence=conf,
        key_evidence_refs=refs,
        rationale=notes,
        metrics={
            "structure_score": pkt.structure_score,
            "adr_exhaustion_pct": pkt.adr_exhaustion_pct,
        },
    )


def _eval_volatility_payoff(pkt: EvidencePacket) -> EvidenceBallot:
    refs: list[str] = []
    notes: list[str] = []
    hard_veto = False
    veto_code: Optional[str] = None
    veto_reason: Optional[str] = None

    if pkt.vix_status != "LIVE" or pkt.live_vix is None:
        return EvidenceBallot(
            seat_id="volatility_payoff",
            seat_name="Volatility & Payoff Engineer",
            stance="UNAVAILABLE",
            confidence=None,
            key_evidence_refs=["live_vix"],
            rationale=["Live India VIX (<=30s) unavailable; volatility pricing fails closed."],
        )

    refs.append("live_vix")
    notes.append(f"Live India VIX {pkt.live_vix:.2f} ({pkt.vix_regime}).")

    if pkt.lot_transition_note:
        refs.append("resolved_lot_size")
        notes.append(pkt.lot_transition_note)

    if pkt.expiry_2pct_elm_applicable:
        refs.append("expiry_2pct_elm_applicable")
        notes.append("Expiry day active: short options incur +2% ELM; calendar offsets removed.")

    if pkt.net_rr is not None:
        refs.append("net_rr")
        if pkt.net_rr < 1.5:
            hard_veto = True
            veto_code = "POOR_NET_PAYOFF_RR"
            veto_reason = f"Post-cost net R:R (1:{pkt.net_rr:.2f}) below executable floor (1:1.50)."
            notes.append(veto_reason)
        elif pkt.net_rr < MIN_NET_RR_ASYMMETRIC:
            notes.append(
                f"Net R:R 1:{pkt.net_rr:.2f} is below asymmetric ideal 1:{MIN_NET_RR_ASYMMETRIC:.1f}; favor defined-risk spread."
            )
        else:
            notes.append(f"Asymmetric net R:R 1:{pkt.net_rr:.2f} satisfies desk standard.")

    if pkt.iv_status == "AVAILABLE" and pkt.vrp is not None:
        refs.append("vrp")
        notes.append(
            f"30D IV {pkt.atm_iv_30d} vs 20D RV {pkt.realized_vol_20d} (VRP {pkt.vrp:+.2f}; bias {pkt.vrp_strategy_bias})."
        )
    else:
        notes.append("Constant-tenor IV surface UNAVAILABLE; avoid unhedged short-vega bets.")

    if pkt.estimated_roundtrip_charges_inr is not None:
        refs.append("estimated_roundtrip_charges_inr")
        notes.append(
            f"Post-Apr-2026 roundtrip statutory drag est. INR {pkt.estimated_roundtrip_charges_inr:,.0f}/lot."
        )

    if pkt.pcr_verdict in ("BULLISH", "BEARISH"):
        refs.append("pcr")
        notes.append(f"OI-PCR {pkt.pcr} ({pkt.pcr_regime}).")

    stance = (
        "NO_TRADE"
        if hard_veto
        else (pkt.pcr_verdict if pkt.pcr_verdict in ("BULLISH", "BEARISH") else "NEUTRAL")
    )
    conf = 85 if hard_veto else (70 if pkt.iv_status == "AVAILABLE" else 55)
    return EvidenceBallot(
        seat_id="volatility_payoff",
        seat_name="Volatility & Payoff Engineer",
        stance=stance,
        confidence=conf,
        hard_veto=hard_veto,
        veto_code=veto_code,
        veto_reason=veto_reason,
        key_evidence_refs=refs,
        rationale=notes,
        metrics={
            "vix_regime": pkt.vix_regime,
            "vrp": pkt.vrp,
            "net_rr": pkt.net_rr,
            "resolved_lot_size": pkt.resolved_lot_size,
        },
    )


def _eval_microstructure_execution(pkt: EvidencePacket) -> EvidenceBallot:
    refs: list[str] = ["depth_capability"]
    notes: list[str] = [f"Exchange capability: {pkt.depth_capability} ({pkt.depth_status})."]
    hard_veto = False
    veto_code: Optional[str] = None
    veto_reason: Optional[str] = None

    if pkt.in_fno_ban or (
        pkt.futeq_mwpl_pct is not None and pkt.futeq_mwpl_pct >= MWPL_BAN_ENTRY_PCT
    ):
        hard_veto = True
        veto_code = "FNO_BAN_OR_MWPL_95"
        veto_reason = f"{pkt.symbol} is in/at FutEq MWPL ban ({pkt.futeq_mwpl_pct}%)."
        refs.append("futeq_mwpl_pct")
        notes.append(veto_reason)
    elif pkt.futeq_mwpl_pct is not None and pkt.futeq_mwpl_pct >= MWPL_WATCH_PCT:
        refs.append("futeq_mwpl_pct")
        notes.append(
            f"Elevated FutEq MWPL utilization ({pkt.futeq_mwpl_pct:.1f}% >= {MWPL_WATCH_PCT:.0f}%)."
        )

    if pkt.in_cas_window:
        hard_veto = True
        veto_code = veto_code or "CAS_WINDOW_FROZEN"
        veto_reason = (
            veto_reason or f"Closing Auction Session ({pkt.cas_phase}) active; cash context frozen."
        )
        refs.append("cas_phase")
        notes.append(veto_reason)

    if pkt.physical_expiry_week and not pkt.is_index:
        hard_veto = True
        veto_code = veto_code or "PHYSICAL_SETTLEMENT_WEEK"
        veto_reason = (
            veto_reason
            or "Single-stock expiry week: route to next-month contract (physical delivery risk)."
        )
        refs.append("physical_expiry_week")
        notes.append(veto_reason)

    if pkt.causal_vpin is not None:
        refs.append("causal_vpin")
        if pkt.causal_vpin >= VPIN_TOXIC_VETO:
            hard_veto = True
            veto_code = veto_code or "VPIN_TOXIC_FLOW"
            veto_reason = (
                veto_reason
                or f"Causal VPIN toxicity {pkt.causal_vpin:.2f} >= {VPIN_TOXIC_VETO:.2f}."
            )
            notes.append(veto_reason)
        else:
            notes.append(f"Causal VPIN {pkt.causal_vpin:.2f} within acceptable flow regime.")

    if pkt.spread_bps is not None:
        refs.append("spread_bps")
        max_pct = MAX_OPTION_SPREAD_PCT_INDEX if pkt.is_index else MAX_OPTION_SPREAD_PCT_STOCK
        spr_pct = pkt.spread_bps / 100.0
        if spr_pct > max_pct:
            hard_veto = True
            veto_code = veto_code or "WIDE_BID_ASK_SPREAD"
            veto_reason = (
                veto_reason or f"Bid-ask spread {spr_pct:.2f}% exceeds {max_pct:.1f}% cap."
            )
            notes.append(veto_reason)

    if pkt.contract_turnover_cr is not None:
        refs.append("contract_turnover_cr")
        min_turn = MIN_OPTION_TURNOVER_CR_INDEX if pkt.is_index else MIN_OPTION_TURNOVER_CR_STOCK
        if pkt.contract_turnover_cr < min_turn:
            hard_veto = True
            veto_code = veto_code or "LOW_OPTION_TURNOVER"
            veto_reason = (
                veto_reason
                or f"Option turnover INR {pkt.contract_turnover_cr:.2f} Cr < {min_turn:.0f} Cr floor."
            )
            notes.append(veto_reason)

    if pkt.vol_oi_ratio is not None and pkt.vol_oi_ratio < MIN_OPTION_VOL_OI_RATIO:
        refs.append("vol_oi_ratio")
        notes.append(
            f"Low contract Vol/OI ratio ({pkt.vol_oi_ratio:.2f}x < {MIN_OPTION_VOL_OI_RATIO:.1f}x)."
        )

    if pkt.bfo_gtt_market_blocked:
        refs.append("bfo_gtt_market_blocked")
        notes.append("BFO rule active: GTT MARKET orders blocked (Nov 18, 2026); use LIMIT orders.")

    if pkt.obi_50 is not None:
        refs.append("obi_50")
        notes.append(f"NFO 50-depth OBI-50: {pkt.obi_50:+.2f}.")
    elif pkt.obi_5 is not None:
        refs.append("obi_5")
        notes.append(f"5-depth L2 OBI-5: {pkt.obi_5:+.2f} (not 50-depth TBT).")

    if pkt.spoof_warning:
        refs.append("spoof_warning")
        notes.append(
            f"Order-book wall shift advisory: {pkt.spoof_warning} (cancelled walls alone do not prove spoofing)."
        )

    stance = "NO_TRADE" if hard_veto else "NEUTRAL"
    if not hard_veto:
        obi_ref = pkt.obi_50 if pkt.obi_50 is not None else pkt.obi_5
        if obi_ref is not None:
            if obi_ref >= 0.20:
                stance = "BULLISH"
            elif obi_ref <= -0.20:
                stance = "BEARISH"
    return EvidenceBallot(
        seat_id="microstructure_execution",
        seat_name="Microstructure & Execution Auditor",
        stance=stance,
        confidence=90 if hard_veto else (65 if pkt.depth_status != "UNAVAILABLE" else 50),
        hard_veto=hard_veto,
        veto_code=veto_code,
        veto_reason=veto_reason,
        key_evidence_refs=refs,
        rationale=notes,
        metrics={
            "obi_5": pkt.obi_5,
            "obi_50": pkt.obi_50,
            "causal_vpin": pkt.causal_vpin,
            "futeq_mwpl_pct": pkt.futeq_mwpl_pct,
        },
    )


def _eval_macro_event(pkt: EvidencePacket) -> EvidenceBallot:
    refs: list[str] = []
    notes: list[str] = []
    hard_veto = False
    veto_code: Optional[str] = None
    veto_reason: Optional[str] = None
    score = 0

    if pkt.event_shield_level == "BLOCK_FRESH_ENTRY":
        hard_veto = True
        veto_code = "EVENT_SHIELD_BLOCK"
        veto_reason = "Event risk shield blocked fresh entry: " + "; ".join(
            pkt.event_reasons or ("active ban/filing",)
        )
        refs.append("event_shield_level")
        notes.append(veto_reason)
    elif pkt.event_shield_level == "ELEVATED_EVENT_RISK":
        refs.append("event_shield_level")
        notes.append("Elevated event risk: prefer defined-risk spreads or reduced sizing.")

    if pkt.nifty_change_pct is not None:
        refs.append("nifty_change_pct")
        nc = pkt.nifty_change_pct
        if nc >= BENCHMARK_HEADWIND_VETO_PCT:
            score += 20
            notes.append(f"Benchmark tailwind: NIFTY +{nc:.2f}%.")
        elif nc <= -BENCHMARK_HEADWIND_VETO_PCT:
            score -= 20
            notes.append(f"Benchmark headwind: NIFTY {nc:.2f}%.")
        else:
            notes.append(f"Benchmark flat/balanced: NIFTY {nc:+.2f}%.")

    if pkt.fii_net_cr is not None:
        refs.append("fii_net_cr")
        if pkt.fii_net_cr > 0:
            score += 10
            notes.append(f"FII net buyers: INR {pkt.fii_net_cr:,.0f} Cr.")
        elif pkt.fii_net_cr < 0:
            score -= 10
            notes.append(f"FII net sellers: INR {abs(pkt.fii_net_cr):,.0f} Cr.")

    if not refs:
        return EvidenceBallot(
            seat_id="macro_event",
            seat_name="Macro, Event & Intermarket",
            stance="UNAVAILABLE",
            confidence=None,
            key_evidence_refs=["macro"],
            rationale=["Macro flow, benchmark change, and event shield snapshots unavailable."],
        )

    stance = (
        "NO_TRADE"
        if hard_veto
        else ("BULLISH" if score >= 15 else ("BEARISH" if score <= -15 else "NEUTRAL"))
    )
    return EvidenceBallot(
        seat_id="macro_event",
        seat_name="Macro, Event & Intermarket",
        stance=stance,
        confidence=90 if hard_veto else max(45, min(85, 55 + abs(score))),
        hard_veto=hard_veto,
        veto_code=veto_code,
        veto_reason=veto_reason,
        key_evidence_refs=refs,
        rationale=notes,
        metrics={
            "nifty_change_pct": pkt.nifty_change_pct,
            "event_shield_level": pkt.event_shield_level,
        },
    )


def _eval_calibration_memory(pkt: EvidencePacket) -> EvidenceBallot:
    refs: list[str] = []
    notes: list[str] = []
    hard_veto = False
    veto_code: Optional[str] = None
    veto_reason: Optional[str] = None

    if pkt.detector_breaker_status.upper() == "HALTED":
        hard_veto = True
        veto_code = "DETECTOR_CIRCUIT_BREAKER_HALTED"
        veto_reason = "Detector circuit breaker is HALTED due to degraded realized performance."
        refs.append("detector_breaker_status")
        notes.append(veto_reason)
    elif pkt.detector_breaker_status.upper() == "PROBATION":
        refs.append("detector_breaker_status")
        notes.append(
            f"Detector in PROBATION ({pkt.detector_multiplier:.2f}x mandatory confidence discount)."
        )

    if pkt.meta_model_status == "CALIBRATED" and pkt.meta_model_prob is not None:
        refs.append("meta_model_prob")
        notes.append(f"Calibrated meta-model win probability: {pkt.meta_model_prob:.1%}.")
    else:
        notes.append("Meta-model uncalibrated (COLD_START): no synthetic win-rate assumed.")

    if pkt.episodic_sample_size > 0:
        refs.append("episodic_memory")
        notes.append(
            f"Episodic analogues (n={pkt.episodic_sample_size}, {pkt.episodic_provenance}): "
            f"WR={pkt.episodic_win_rate_pct}%, avg MAE={pkt.episodic_avg_mae_r}R, avg MFE={pkt.episodic_avg_mfe_r}R."
        )
        if pkt.episodic_avg_mae_r is not None and pkt.episodic_avg_mae_r >= 0.70:
            notes.append("High adverse excursion warning: prefer limit pullback over market chase.")

    if not refs and not pkt.risk_gate_allowed and pkt.risk_gate_reason:
        refs.append("risk_gate")
        notes.append(f"Risk gate blocked: {pkt.risk_gate_reason}")

    if (
        pkt.detector_breaker_status == "UNCALIBRATED"
        and pkt.episodic_sample_size == 0
        and pkt.meta_model_prob is None
    ):
        return EvidenceBallot(
            seat_id="calibration_memory",
            seat_name="Statistical Calibration & Memory",
            stance="UNAVAILABLE",
            confidence=None,
            key_evidence_refs=["calibration"],
            rationale=notes
            or ["No calibrated detector stats or historical analogues recorded yet."],
        )

    stance = "NO_TRADE" if hard_veto else "NEUTRAL"
    return EvidenceBallot(
        seat_id="calibration_memory",
        seat_name="Statistical Calibration & Memory",
        stance=stance,
        confidence=95 if hard_veto else 60,
        hard_veto=hard_veto,
        veto_code=veto_code,
        veto_reason=veto_reason,
        key_evidence_refs=refs,
        rationale=notes,
        metrics={
            "detector_breaker_status": pkt.detector_breaker_status,
            "detector_multiplier": pkt.detector_multiplier,
            "episodic_sample_size": pkt.episodic_sample_size,
        },
    )


def _eval_red_team_deterministic(
    pkt: EvidencePacket,
    peer_ballots: list[EvidenceBallot],
) -> EvidenceBallot:
    """Deterministic Red-Team falsification check (upgraded by LLM in debate.py)."""
    objections: list[str] = []
    refs: list[str] = []

    vetoed = [b for b in peer_ballots if b.hard_veto]
    if vetoed:
        codes = ", ".join(b.veto_code or b.seat_id for b in vetoed)
        return EvidenceBallot(
            seat_id="red_team_critic",
            seat_name="Red-Team / Devil's Advocate",
            stance="NO_TRADE",
            confidence=95,
            hard_veto=True,
            veto_code="RED_TEAM_UPHELD_VETO",
            veto_reason=f"Upheld binding seat vetoes: {codes}.",
            key_evidence_refs=[b.seat_id for b in vetoed],
            rationale=[b.veto_reason or f"{b.seat_name} vetoed" for b in vetoed],
        )

    if not pkt.risk_gate_allowed:
        objections.append(
            f"Risk Gate blocks execution: {pkt.risk_gate_reason or 'cap/price missing'}."
        )
        refs.append("risk_gate_allowed")

    unavail_count = sum(1 for b in peer_ballots if b.stance == "UNAVAILABLE")
    if unavail_count >= 3:
        objections.append(
            f"{unavail_count}/5 analytical seats are UNAVAILABLE; evidence coverage is thin."
        )
        refs.append("coverage")

    if (
        pkt.direction_hint == "BULLISH"
        and pkt.nifty_change_pct is not None
        and pkt.nifty_change_pct <= -BENCHMARK_HEADWIND_VETO_PCT
    ):
        objections.append(f"Fighting benchmark markdown (NIFTY {pkt.nifty_change_pct:.2f}%).")
        refs.append("nifty_change_pct")
    elif (
        pkt.direction_hint == "BEARISH"
        and pkt.nifty_change_pct is not None
        and pkt.nifty_change_pct >= BENCHMARK_HEADWIND_VETO_PCT
    ):
        objections.append(f"Fighting benchmark markup (NIFTY +{pkt.nifty_change_pct:.2f}%).")
        refs.append("nifty_change_pct")

    if pkt.iv_status != "AVAILABLE":
        objections.append("No verified constant-tenor IV surface: blind to IV crush risk.")
        refs.append("iv_status")

    if unavail_count >= 4 or (not pkt.risk_gate_allowed and pkt.ltp is None):
        return EvidenceBallot(
            seat_id="red_team_critic",
            seat_name="Red-Team / Devil's Advocate",
            stance="NO_TRADE",
            confidence=80,
            key_evidence_refs=refs or ["coverage"],
            rationale=objections or ["Insufficient verified evidence for actionable conviction."],
        )

    return EvidenceBallot(
        seat_id="red_team_critic",
        seat_name="Red-Team / Devil's Advocate",
        stance="NEUTRAL",
        confidence=60 if objections else 50,
        key_evidence_refs=refs or ["evidence_packet"],
        rationale=objections
        or ["No fatal deterministic flaw identified; keep defined-risk stop discipline."],
    )


def evaluate_all_fno_seats(pkt: EvidencePacket) -> list[EvidenceBallot]:
    """Evaluate all 6 orthogonal F&O Desk Council seats deterministically (0 LLM tokens)."""
    seats_1_to_5 = [
        _eval_structure_timing(pkt),
        _eval_volatility_payoff(pkt),
        _eval_microstructure_execution(pkt),
        _eval_macro_event(pkt),
        _eval_calibration_memory(pkt),
    ]
    seat_6 = _eval_red_team_deterministic(pkt, seats_1_to_5)
    return [*seats_1_to_5, seat_6]
