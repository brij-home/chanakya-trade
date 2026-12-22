"""
engine/council/
───────────────
Unified, honest, F&O-first Council architecture (Dec 2026 redesign).

Layers:
  0. ``evidence_packet`` — Immutable, provenance-tagged ``EvidencePacket``
     consolidating effective-dated rules (CAS Dec 7 2026, Jan 2027 SENSEX
     20->25 lot switch, Apr 2026 STT, FutEq MWPL 60/80/95%, BFO vs NFO depth,
     live VIX <=30s, IV/VRP, event shield, episodic analogues, risk_gate).
  1. ``seats`` — 6 orthogonal F&O Desk seats returning structured
     ``EvidenceBallot`` records (zero LLM tokens for Seats 1-5; optional
     independent Red-Team critic for Seat 6).
  2. ``debate`` — Heterogeneous cross-model adaptive adversarial debate
     (distinct provider families, blind Round 1, evidence-grounded Round 2,
     anti-sycophancy rule, position-debiased judge with NO_TRADE honesty,
     disagreement entropy, and deterministic sizing matrix).
  3. ``aggregator`` — Calibrated verdict synthesizer + hermetic ``reset_all()``.
"""

from __future__ import annotations

from engine.council.aggregator import CouncilDecision, reset_all, run_fno_council
from engine.council.debate import (
    compute_disagreement_entropy,
    compute_sizing_matrix,
    resolve_heterogeneous_providers,
    run_heterogeneous_debate,
)
from engine.council.evidence_packet import (
    EvidencePacket,
    build_evidence_packet,
    sanitize_untrusted_text,
)
from engine.council.seats import (
    FNO_SEAT_IDS,
    EvidenceBallot,
    evaluate_all_fno_seats,
)

__all__ = [
    "CouncilDecision",
    "EvidenceBallot",
    "EvidencePacket",
    "FNO_SEAT_IDS",
    "build_evidence_packet",
    "compute_disagreement_entropy",
    "compute_sizing_matrix",
    "evaluate_all_fno_seats",
    "reset_all",
    "resolve_heterogeneous_providers",
    "run_fno_council",
    "run_heterogeneous_debate",
    "sanitize_untrusted_text",
]
