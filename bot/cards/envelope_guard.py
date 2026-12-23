"""
bot/cards/envelope_guard.py — Single DecisionEnvelope adapter & fail-closed card guard.

Provides ONE canonical projection from any AutoAlert, dict, _DictAlertProxy, FNOAlertData,
or EquityAlertData into `DecisionEnvelope`, ensuring Telegram card renderers never bypass
cross-field coherence checks or re-invent `DO NOT MISS` locally.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from engine.contracts.decision_envelope import (
    CoherenceViolation,
    DecisionEnvelope,
    build_envelope_from_alert,
    validate_decision_envelope,
)

logger = logging.getLogger("bot.cards.envelope_guard")

_BLOCKED_TIERS = frozenset(("DEFINED_RISK_ONLY", "LOW_CONVICTION", "REJECTED"))


def _alert_to_dict(alert_or_dict: Any) -> dict[str, Any]:
    if isinstance(alert_or_dict, dict):
        return alert_or_dict
    to_dict = getattr(alert_or_dict, "to_dict", None)
    if callable(to_dict):
        try:
            d = to_dict()
            if isinstance(d, dict):
                return d
        except Exception as exc:
            logger.debug("[envelope_guard] to_dict failed: %s", exc)
    if hasattr(alert_or_dict, "__dict__"):
        return dict(alert_or_dict.__dict__)
    return {}


def build_card_envelope(
    alert_or_dict: Any,
) -> tuple[Optional[DecisionEnvelope], tuple[CoherenceViolation, ...]]:
    """Project an alert payload into a DecisionEnvelope and validate cross-field invariants."""
    try:
        raw = _alert_to_dict(alert_or_dict)
        if not raw:
            return None, ()
        env = build_envelope_from_alert(raw)
        violations = validate_decision_envelope(env)
        return env, violations
    except Exception as exc:
        logger.debug("[envelope_guard] Envelope projection skipped: %s", exc)
        return None, ()


def resolve_card_dnm_allowed(
    alert_or_dict: Any,
    *,
    env: Optional[DecisionEnvelope] = None,
    violations: Optional[tuple[CoherenceViolation, ...]] = None,
    fallback_flag: bool = False,
) -> bool:
    """Fail-closed `DO NOT MISS` gate shared across all Telegram card renderers.

    Blocks the `DO NOT MISS` banner whenever DecisionEnvelope detects any P0 violation,
    hard veto, conformal abstention, downgraded tier, or non-TRADE/WATCH verdict.
    """
    if env is None:
        env, proj_violations = build_card_envelope(alert_or_dict)
        if violations is None:
            violations = proj_violations
    elif violations is None:
        violations = validate_decision_envelope(env)

    if env is None:
        return bool(fallback_flag)

    if any(v.severity == "P0" for v in violations):
        return False

    gov = env.governance
    raw_d = _alert_to_dict(alert_or_dict)
    is_display_dto = not raw_d.get("stage") and not raw_d.get("alert_id")
    if gov.verdict == "BLOCKED":
        return False
    if gov.verdict == "STAND_DOWN" and not (is_display_dto and fallback_flag):
        return False
    if gov.conformal_abstain or gov.trap_hard_veto or gov.exhaustion_hard_veto:
        return False
    if gov.conviction_tier in _BLOCKED_TIERS:
        return False

    return bool(gov.is_do_not_miss or fallback_flag)


def envelope_has_usable_rvol(env: Optional[DecisionEnvelope]) -> bool:
    """Return True only when RVOL is LIVE and usable (never early-session/missing 0.0x)."""
    if env is None:
        return False
    return bool(env.market.rvol.is_usable_live)
