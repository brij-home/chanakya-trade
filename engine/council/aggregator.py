"""
engine/council/aggregator.py
────────────────────────────
Layer 3: Calibrated aggregator combining ``EvidencePacket``, 6 orthogonal
F&O Desk ``EvidenceBallot`` records, and optional heterogeneous debate into one
unified ``CouncilDecision`` (plus backward-compatible ``to_council_response()``
matching ``CouncilCard.jsx`` / ``DebateArenaView.jsx`` contracts).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from engine.council.debate import (
    DebateOutcome,
    compute_disagreement_entropy,
    compute_sizing_matrix,
    run_heterogeneous_debate,
)
from engine.council.evidence_packet import EvidencePacket, build_evidence_packet
from engine.council.seats import EvidenceBallot, evaluate_all_fno_seats

logger = logging.getLogger("engine.council.aggregator")

_STANCE_SCORE = {
    "BULLISH": 100.0,
    "NEUTRAL": 50.0,
    "BEARISH": 0.0,
    "NO_TRADE": 50.0,
}
_META_SEAT_IDS = frozenset({"calibration_memory", "red_team_critic"})

# Small bounded decision cache for fast repeated UI polls
_DECISION_CACHE_MAX = 32
_decision_cache: dict[str, "CouncilDecision"] = {}


@dataclass
class CouncilDecision:
    decision_id: str
    symbol: str
    exchange: str
    council: str
    consensus_verdict: str  # STRONG_BUY|BUY|HOLD|SELL|STRONG_SELL|NO_TRADE|UNAVAILABLE
    consensus_score: Optional[float]
    disagreement_entropy: float
    hard_vetoes: list[str]
    ballots: list[EvidenceBallot]
    packet: EvidencePacket
    debate: Optional[DebateOutcome] = None
    sizing_matrix: dict[str, Any] = field(default_factory=dict)
    actionable: bool = False  # Advisory research/gating only — never bypasses OMS
    provenance: str = "FNO_DESK_6SEAT_COUNCIL"

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "symbol": self.symbol,
            "exchange": self.exchange,
            "council": self.council,
            "consensus_verdict": self.consensus_verdict,
            "consensus_score": self.consensus_score,
            "disagreement_entropy": self.disagreement_entropy,
            "hard_vetoes": self.hard_vetoes,
            "ballots": [b.to_dict() for b in self.ballots],
            "packet": self.packet.to_dict(),
            "debate": self.debate.to_dict() if self.debate else None,
            "sizing_matrix": self.sizing_matrix,
            "actionable": self.actionable,
            "provenance": self.provenance,
        }

    def to_council_response(self) -> dict[str, Any]:
        """Schema-compatible payload for ``CouncilCard.jsx`` & ``/skills/persona/council``."""
        stance_to_verdict = {
            "BULLISH": "BUY",
            "BEARISH": "SELL",
            "NEUTRAL": "HOLD",
            "NO_TRADE": "HOLD",
            "UNAVAILABLE": "UNAVAILABLE",
        }
        signals = [
            {
                "persona": b.seat_id,
                "name": b.seat_name,
                "verdict": stance_to_verdict.get(b.stance, "UNAVAILABLE"),
                "confidence": int(b.confidence) if b.confidence is not None else 0,
                "rationale": list(b.rationale),
                "key_metrics": {k: str(v) for k, v in (b.metrics or {}).items() if v is not None},
                "hard_veto": b.hard_veto,
                "veto_code": b.veto_code,
            }
            for b in self.ballots
        ]
        avail_count = sum(1 for b in self.ballots if b.stance != "UNAVAILABLE")
        out = {
            "council": self.council,
            "decision_id": self.decision_id,
            "symbol": self.symbol,
            "exchange": self.exchange,
            "consensus_verdict": self.consensus_verdict,
            "consensus_score": self.consensus_score,
            "disagreement_entropy": self.disagreement_entropy,
            "hard_vetoes": self.hard_vetoes,
            "cas_phase": self.packet.cas_phase,
            "resolved_lot_size": self.packet.resolved_lot_size,
            "depth_capability": self.packet.depth_capability,
            "heterogeneous_debate": bool(self.debate.heterogeneous) if self.debate else False,
            "provider_families": self.debate.provider_families if self.debate else {},
            "sizing_matrix": self.sizing_matrix,
            "signals": signals,
            "member_count": len(signals),
            "available_member_count": avail_count,
            "actionable": False,
            "provenance": self.provenance,
        }
        return out


def _tracker_weight(seat_id: str, regime: Optional[str]) -> float:
    try:
        from agent.persona_tracker import get_persona_tracker

        rec = get_persona_tracker().get_track_record(seat_id, regime=regime)
        return float(getattr(rec, "dynamic_weight_multiplier", 1.0) or 1.0)
    except Exception:
        return 1.0


def run_fno_council(
    symbol: str,
    exchange: str = "NSE",
    *,
    horizon: str = "INTRADAY",
    direction_hint: str = "NEUTRAL",
    expiry_date: Optional[str] = None,
    alert_type: str = "",
    overrides: Optional[dict[str, Any]] = None,
    news_headlines: Optional[list[str]] = None,
    llm_provider: Any = None,
    enable_debate: bool = False,
    allow_network: bool = True,
) -> CouncilDecision:
    """Execute the full 6-seat F&O Desk Council pipeline and return a ``CouncilDecision``."""
    pkt = build_evidence_packet(
        symbol,
        exchange,
        horizon=horizon,
        direction_hint=direction_hint,
        expiry_date=expiry_date,
        alert_type=alert_type,
        news_headlines=news_headlines,
        overrides=overrides,
        allow_network=allow_network,
    )
    ballots = evaluate_all_fno_seats(pkt)
    entropy = compute_disagreement_entropy(ballots)
    hard_vetoes = [b.veto_code or b.seat_id for b in ballots if b.hard_veto]

    debate_out: Optional[DebateOutcome] = None
    if enable_debate and not hard_vetoes:
        debate_out = run_heterogeneous_debate(
            pkt, ballots, llm_provider=llm_provider, enable_debate=True
        )
        sizing = debate_out.sizing_matrix
    else:
        sizing = compute_sizing_matrix(pkt, disagreement_entropy=entropy)

    # Score consensus strictly across directional seats; meta-seats act via hard vetoes & sizing discounts
    # so STRONG_BUY (>=76) and STRONG_SELL (<=24) are algebraically reachable on unanimous direction.
    avail = [
        b
        for b in ballots
        if b.seat_id not in _META_SEAT_IDS
        and b.stance in _STANCE_SCORE
        and b.confidence is not None
    ]
    if hard_vetoes:
        verdict = "HOLD"
        score: Optional[float] = 0.0
    elif not avail:
        verdict = "UNAVAILABLE"
        score = None
    else:
        regime_key = pkt.vix_regime if pkt.vix_regime != "UNAVAILABLE" else None
        w_sum = 0.0
        s_sum = 0.0
        for b in avail:
            w = (float(b.confidence or 0) / 100.0) * _tracker_weight(b.seat_id, regime_key)
            s_sum += _STANCE_SCORE[b.stance] * w
            w_sum += w
        score = round(s_sum / max(1e-6, w_sum), 1)
        if debate_out and debate_out.judge_verdict == "NO_TRADE":
            verdict = "HOLD"
        elif debate_out and debate_out.judge_verdict == "UNAVAILABLE":
            verdict = "UNAVAILABLE"
            score = None
        elif entropy >= 0.85:
            verdict = "HOLD"
        elif score >= 76:
            verdict = "STRONG_BUY"
        elif score >= 63:
            verdict = "BUY"
        elif score <= 24:
            verdict = "STRONG_SELL"
        elif score <= 37:
            verdict = "SELL"
        else:
            verdict = "HOLD"

    decision = CouncilDecision(
        decision_id=pkt.decision_id,
        symbol=pkt.symbol,
        exchange=pkt.exchange,
        council="fno_desk",
        consensus_verdict=verdict,
        consensus_score=score,
        disagreement_entropy=entropy,
        hard_vetoes=hard_vetoes,
        ballots=ballots,
        packet=pkt,
        debate=debate_out,
        sizing_matrix=sizing,
        actionable=False,
    )
    if len(_decision_cache) >= _DECISION_CACHE_MAX:
        _decision_cache.pop(next(iter(_decision_cache)), None)
    _decision_cache[pkt.decision_id] = decision
    return decision


def reset_all() -> None:
    """Hermetic test reset hook clearing in-memory council decision cache."""
    _decision_cache.clear()
    try:
        from engine.council.debate import reset_provider_cache

        reset_provider_cache()
    except Exception as exc_rst:
        logger.debug("[CouncilAggregator] Provider cache reset skipped: %s", exc_rst)
