"""Canonical immutable decision contracts shared across engines, API, UI, and Telegram."""

from engine.contracts.decision_envelope import (
    CoherenceViolation,
    DecisionEnvelope,
    GovernanceVerdict,
    MarketStateSnapshot,
    MetricValue,
    VehicleSpec,
    build_envelope_from_alert,
    validate_decision_envelope,
)

__all__ = [
    "CoherenceViolation",
    "DecisionEnvelope",
    "GovernanceVerdict",
    "MarketStateSnapshot",
    "MetricValue",
    "VehicleSpec",
    "build_envelope_from_alert",
    "validate_decision_envelope",
]
