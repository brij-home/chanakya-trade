"""
engine/pipeline/evaluation_receipt.py
──────────────────────────────────────
Compact GateBitmask & EvaluationReceipt recording exact gate pass/fail
provenance and stage latencies per candidate without heavy diagnostic blobs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntFlag
import time
from typing import Any, Optional


class GateBitmask(IntFlag):
    """Bitwise mask of Tier-1 and record-pipeline validation stages."""

    NONE = 0
    INIT_AND_INTEGRITY = 1 << 0
    GEOMETRY_AND_SL = 1 << 1
    REGIME_AND_FLOW = 1 << 2
    VIX_AND_OPTIONS = 1 << 3
    OPTIONS_AND_ZONES = 1 << 4
    LIQUIDITY_AND_MTF = 1 << 5
    BENCHMARK_MACRO_EQUITY = 1 << 6
    BENCHMARK_MACRO_INDEX = 1 << 7
    ORDERFLOW_AND_ADR = 1 << 8
    TRAPS_EXHAUSTION_FRICTION = 1 << 9
    POLICY_AND_RUNWAY = 1 << 10
    TIER2_SCRUTINY = 1 << 11
    APEX_CHANNEL_GATE = 1 << 12


@dataclass(slots=True)
class EvaluationReceipt:
    """Compact deterministic audit receipt for a single alert evaluation."""

    alert_id: str
    symbol: str
    cycle_id: str = ""
    passed_mask: int = int(GateBitmask.NONE)
    failed_gate: Optional[str] = None
    failure_reason: Optional[str] = None
    tier1_passed: bool = False
    tier2_status: Optional[str] = None
    tier2_score: Optional[int] = None
    policy_fingerprint: Optional[str] = None
    stage_timings_ms: dict[str, float] = field(default_factory=dict)
    sanity_flags: dict[str, Any] = field(default_factory=dict)
    _t0_mono: float = field(default_factory=time.perf_counter, repr=False)

    def mark_gate_passed(self, bit: GateBitmask, stage_name: str, elapsed_ms: float) -> None:
        self.passed_mask |= int(bit)
        self.stage_timings_ms[stage_name] = round(elapsed_ms, 3)

    def mark_gate_failed(self, stage_name: str, reason: str, elapsed_ms: float) -> None:
        self.failed_gate = stage_name
        self.failure_reason = reason
        self.tier1_passed = False
        self.stage_timings_ms[stage_name] = round(elapsed_ms, 3)

    @property
    def total_elapsed_ms(self) -> float:
        return round((time.perf_counter() - self._t0_mono) * 1000.0, 3)

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "symbol": self.symbol,
            "cycle_id": self.cycle_id,
            "passed_mask": self.passed_mask,
            "failed_gate": self.failed_gate,
            "failure_reason": self.failure_reason,
            "tier1_passed": self.tier1_passed,
            "tier2_status": self.tier2_status,
            "tier2_score": self.tier2_score,
            "policy_fingerprint": self.policy_fingerprint,
            "total_elapsed_ms": self.total_elapsed_ms,
            "stage_timings_ms": dict(self.stage_timings_ms),
        }
