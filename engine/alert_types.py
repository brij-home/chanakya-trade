"""
engine/alert_types.py
─────────────────────
Pure core alert enums, stage constants, blueprint dataclass, and timestamp
parsing helpers extracted from `engine/alert_model.py` to shrink the
second-largest module in the repo while keeping all facade imports intact.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Optional

from config.constants import IST_ZONE as IST


class AlertStage(StrEnum):
    """Canonical AutoAlert lifecycle & interception pipeline stages."""

    STALK = "STALK"  # Radar tracking & coiling base identified
    PRIMED = "PRIMED"  # High-frequency surveillance (within ±0.35% of trigger)
    EARLY_WARNING = "EARLY_WARNING"  # Backward-compatible early warning
    IGNITED = "IGNITED"  # Trigger level crossed with micro-confirmation
    INVALIDATED = "INVALIDATED"  # Stop-loss breached or setup structure broken
    EXPIRED = "EXPIRED"  # Session or TTL expired
    COMPLETED = "COMPLETED"  # Final profit targets or runner exited


STAGE_STALK: str = AlertStage.STALK
STAGE_PRIMED: str = AlertStage.PRIMED
STAGE_EARLY_WARNING: str = AlertStage.EARLY_WARNING
STAGE_IGNITED: str = AlertStage.IGNITED
STAGE_INVALIDATED: str = AlertStage.INVALIDATED
STAGE_EXPIRED: str = AlertStage.EXPIRED
STAGE_COMPLETED: str = AlertStage.COMPLETED

PULLBACK_ABSORPTION_ALERT_TYPES: frozenset[str] = frozenset(
    {
        "TREND_DAY_PULLBACK",
        "TREND-PULLBACK",
        "SMC_OB_RETEST",
        "SMC_ORDERBLOCK_RETEST",
        "PRE_INFLECTION_DRYUP",
        "TURTLE_SOUP",
        "TURTLE_SOUP_RETEST",
        "TURTLE_SOUP_SWEEP",
        "LIQUIDITY_SWEEP",
        "SMT_SWEEP",
        "SMC_SPRING_SWEEP",
        "PREDATOR_SWEEP",
        "SWING_INFLECTION",
        "PATTERN_COILING",
        "PULLBACK_RETEST",
        "BREAKOUT_RETEST",
        "VWAP_BOUNCE",
        "TREND_PULLBACK_BOUNCE",
        "LIMIT_ON_PULLBACK",
        "LIMIT_ON_RETEST",
        "MTF_OTE_STOCH_SCALP",
    }
)


def is_pullback_or_absorption_setup(alert_or_type: Any) -> bool:
    """
    Returns True if the alert or setup represents a pullback, structural retest,
    or low-volume accumulation/absorption setup rather than an aggressive momentum breakout chase.
    """
    if not alert_or_type:
        return False

    if isinstance(alert_or_type, str):
        val = alert_or_type.upper().replace(" ", "_")
        return val in PULLBACK_ABSORPTION_ALERT_TYPES or any(
            k in val for k in ("PULLBACK", "RETEST", "DRYUP", "ABSORPTION", "COILING")
        )

    atype = str(getattr(alert_or_type, "alert_type", "") or "").upper()
    if atype in PULLBACK_ABSORPTION_ALERT_TYPES or any(
        k in atype for k in ("PULLBACK", "RETEST", "DRYUP", "ABSORPTION", "COILING")
    ):
        return True

    plan = getattr(alert_or_type, "actionable_plan", None) or {}
    entry_style = str(
        getattr(alert_or_type, "entry_type", "")
        or plan.get("entry_type", "")
        or plan.get("setup_style", "")
        or plan.get("action", "")
        or ""
    ).upper()
    if any(
        k in entry_style
        for k in ("PULLBACK", "RETEST", "LIMIT_ON_PULLBACK", "LIMIT_ON_RETEST", "DRYUP")
    ):
        return True

    m = getattr(alert_or_type, "metrics", None) or {}
    if (
        m.get("is_pullback")
        or m.get("is_retest")
        or m.get("is_volume_dryup")
        or (m.get("vol_dryup_ratio") is not None and float(m.get("vol_dryup_ratio") or 0.0) <= 0.85)
        or (
            m.get("pullback_vol_ratio") is not None
            and float(m.get("pullback_vol_ratio") or 0.0) <= 1.25
        )
    ):
        return True

    return False


@dataclass
class ActionableBlueprint:
    """
    Institutional Single Source of Truth (SSOT) Actionable Blueprint (Invariants 12 & 20).
    Every trade setup, radar candidate, or alert must provide this complete actionable contract:
    Exact Entry Zone, Invalidation Stop-Loss, Target 1 (+2R Scale 50% & SL to Breakeven),
    Target 2 (+4R Extension), Runner (+6R+), R:R >= 1:3.0, and explicit NO CHASE boundary.
    """

    action: str  # "BUY" | "SELL" | "BUY_CALL" | "BUY_PUT" | "BEAR_PUT_SPREAD" | "BULL_CALL_SPREAD"
    entry_range: str  # e.g. "₹2,450.0 – ₹2,470.0"
    trigger_level: float
    invalidation_stop: float
    target_1: float  # +2R Scale 50% & SL to Breakeven
    target_2: float  # +4R Extension
    runner_target: Optional[float] = None  # +6R Runner
    risk_reward: str = "1:2.0"
    no_chase_boundary: Optional[float] = None
    execution_style: str = "BREAKOUT_STOP"
    lot_size: int = 1
    when_to_buy: str = ""
    when_to_wait: str = ""
    profit_rule: str = ""
    segment: str = "EQUITY"
    contract: Optional[str] = None
    strike: Optional[float] = None
    option_type: Optional[str] = None
    expiry_date: Optional[str] = None
    hedged_spread: Optional[dict[str, Any]] = None
    tactical_sl: Optional[str] = None
    structural_spot_sl: Optional[str] = None
    disaster_stop_floor: Optional[str] = None
    dual_invalidation: Optional[dict[str, Any]] = None
    execution_friction_badge: Optional[str] = None
    bid_ask_spread_pct: Optional[float] = None
    estimated_slippage_bps: Optional[float] = None
    order_book_depth_imbalance: Optional[float] = None
    extra_details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serializes blueprint to a dictionary with complete backward compatibility."""
        curr = "$" if self.segment == "CRYPTO" else "₹"
        d: dict[str, Any] = {
            "action": self.action,
            "entry_range": self.entry_range,
            "trigger_level": self.trigger_level,
            "stop_loss": f"{curr}{self.invalidation_stop:,.2f}",
            "invalidation_stop": self.invalidation_stop,
            "initial_invalidation_stop": self.invalidation_stop,
            "target": f"{curr}{self.target_1:,.2f}",
            "target_1": f"{curr}{self.target_1:,.2f}",
            "target_2": f"{curr}{self.target_2:,.2f}",
            "runner_target": f"{curr}{self.runner_target:,.2f}" if self.runner_target else None,
            "risk_reward": self.risk_reward,
            "no_chase_boundary": self.no_chase_boundary,
            "execution_style_mandate": self.execution_style,
            "lot_size": self.lot_size,
            "when_to_buy": self.when_to_buy,
            "when_to_wait": self.when_to_wait,
            "profit_rule": self.profit_rule,
            "segment": self.segment,
            "contract": self.contract,
            "strike": self.strike,
            "option_type": self.option_type,
            "expiry_date": self.expiry_date,
            "hedged_spread": self.hedged_spread,
            "tactical_sl": self.tactical_sl,
            "structural_spot_sl": self.structural_spot_sl,
            "disaster_stop_floor": self.disaster_stop_floor,
            "dual_invalidation": self.dual_invalidation,
            "execution_friction_badge": self.execution_friction_badge,
            "bid_ask_spread_pct": self.bid_ask_spread_pct,
            "estimated_slippage_bps": self.estimated_slippage_bps,
            "order_book_depth_imbalance": self.order_book_depth_imbalance,
        }
        if self.extra_details:
            d.update(self.extra_details)
        return d


def parse_alert_epoch(raw: Any) -> float:
    """Parse an alert timestamp string into Unix epoch seconds (0.0 if empty/invalid)."""
    if not raw:
        return 0.0
    try:
        clean = str(raw).replace(" IST", "").strip()
        if clean.endswith("Z"):
            return datetime.fromisoformat(clean.replace("Z", "+00:00")).timestamp()
        if "+" in clean[10:] or ("-" in clean[10:] and clean.rfind("-") > 10):
            return datetime.fromisoformat(clean).timestamp()
        return datetime.fromisoformat(clean.replace(" ", "T")[:19]).replace(tzinfo=IST).timestamp()
    except (ValueError, TypeError):
        return 0.0
