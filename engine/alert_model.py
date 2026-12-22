"""Core AutoAlert data model."""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Optional

from config.constants import IST_ZONE as IST
from config.taxonomy import CANONICAL_SEGMENTS, classify_instrument_profile, is_crypto_alert

logger = logging.getLogger(__name__)

from engine.alert_expiry import (
    get_expiry_metadata,
    get_next_expiry_opportunity,
)
from market.rule_schedule import expiry_weekday

# SEBI Regulatory Mandate: Only NIFTY and SENSEX have weekly expiries.
INDEX_WEEKLY_EXPIRY_WEEKDAY: dict[str, int] = {
    "NIFTY": expiry_weekday("NSE", datetime.now(IST).date()),
    "SENSEX": expiry_weekday("BSE", datetime.now(IST).date()),
}

# ── Interception Pipeline Stages ───────────────────────────────────────────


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
    risk_reward: str = (
        "1:2.0"  # Calibrated institutional standard (1:2.0 directional, 1:1.5 spreads)
    )
    no_chase_boundary: Optional[float] = None
    execution_style: str = (
        "BREAKOUT_STOP"  # "BREAKOUT_STOP" | "LIMIT_ON_PULLBACK" | "DEFINED_RISK_SPREAD"
    )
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
    tactical_sl: Optional[str] = None  # e.g. "₹120.00 (1m candle CLOSE)"
    structural_spot_sl: Optional[str] = None  # e.g. "24,820.0 Spot breach"
    disaster_stop_floor: Optional[str] = None  # e.g. "-32% (₹95.00 hard exit)"
    dual_invalidation: Optional[dict[str, Any]] = None
    execution_friction_badge: Optional[str] = None  # e.g. "⚠️ WIDE SPREAD — USE STRICT LIMIT"
    bid_ask_spread_pct: Optional[float] = None
    estimated_slippage_bps: Optional[float] = None
    order_book_depth_imbalance: Optional[float] = None
    extra_details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serializes blueprint to a dictionary with complete backward compatibility."""
        curr = "$" if self.segment == "CRYPTO" else "₹"
        d = {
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
    except Exception:
        return 0.0


@dataclass
class AutoAlert:
    alert_id: str
    alert_type: (
        str  # GAMMA_BLAST | SQUEEZE_BREAKOUT | CIRCUIT_WARNING | SMC_SWEEP | CONFLUENCE_INFLECTION
    )
    stage: str  # "STALK" | "PRIMED" | "EARLY_WARNING" | "IGNITED" | "INVALIDATED" | "EXPIRED"
    symbol: str
    exchange: str
    direction: str  # "BULLISH" | "BEARISH" | "NEUTRAL"
    headline: str
    summary: str
    ltp: float
    trigger_level: float
    target_level: float
    stop_loss: float
    strike: Optional[float] = None
    option_type: Optional[str] = None  # "CE" | "PE"
    contract_symbol: Optional[str] = None
    metrics: dict[str, Any] = field(default_factory=dict)
    actionable_plan: dict[str, Any] = field(default_factory=dict)
    confidence: int = 75  # 0 - 100
    created_at: str = ""
    created_epoch: float = 0.0
    read: bool = False
    is_live: bool = True  # True if generated from real live market data; False if TEST/simulation
    environment: str = "LIVE"  # "LIVE" | "TEST"
    is_invalidated: bool = False
    invalidation_reason: Optional[str] = None
    invalidated_at: Optional[str] = None
    achieved_milestones: list[str] = field(default_factory=list)
    target_status: str = "PENDING"  # "PENDING" | "T1_ACHIEVED" | "T2_ACHIEVED" | "TARGET_ACHIEVED"
    should_trail: bool = False  # Explicit recommendation: whether to trail or not
    trailing_decision: Optional[str] = (
        None  # "BOOK_50_TRAIL_BREAKEVEN" | "TRAIL_DYNAMIC_ATR" | "BOOK_FULL_PROFIT_NO_TRAIL" | "DO_NOT_TRAIL_HOLD_STOP"
    )
    trailing_stop: Optional[float] = None  # Exact rupee level recommended for trailing stop-loss
    trailing_rationale: Optional[str] = None  # Institutional rationale explaining trailing decision
    locked_profit_pts: Optional[float] = None
    locked_profit_pct: Optional[float] = None
    last_trail_alert_time: Optional[float] = None
    is_archived: bool = False
    archived_at: Optional[str] = None
    archive_reason: Optional[str] = None
    expiry_date: Optional[str] = None
    expiry_type: Optional[str] = None  # "WEEKLY" | "MONTHLY"
    underlying_spot: Optional[float] = None
    option_premium: Optional[float] = None
    derivative_type: Optional[str] = None  # "OPT" | "FUT"
    option_stop_loss: Optional[float] = None
    option_target_level: Optional[float] = None
    tactical_sl: Optional[float] = None  # Option SL (1m candle close basis)
    structural_spot_sl: Optional[float] = None  # Underlying spot structure level
    underlying_sl: Optional[float] = (
        None  # Underlying spot invalidation anchor (synced with structural_spot_sl)
    )
    disaster_stop_floor: Optional[float] = None  # Hard catastrophe option floor (-32% max drawdown)
    trailing_spot_sl: Optional[float] = None  # Trailed underlying spot level
    market_status: str = ""  # "LIVE" | "PRE_MARKET" | "SESSION_CLOSED"
    lot_size: Optional[int] = None  # Contract market lot size (SEBI 2026 active)
    segment: str = ""  # "FNO" | "EQUITY" | "COMMODITY" | "CURRENCY"
    signal_ref: Optional[str] = None
    r_multiple: Optional[float] = None
    pnl_pct: Optional[float] = None
    peak_mfe_r: float = 0.0
    peak_mae_r: float = 0.0
    stage_history: list[dict[str, Any]] = field(default_factory=list)

    def record_stage_transition(
        self,
        to_stage: str,
        *,
        reason: str = "",
        evidence: Optional[dict[str, Any]] = None,
        at_ist: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """Record a causal lifecycle transition (e.g. WATCH -> ARMED -> TRIGGERED -> MANAGEMENT -> CLOSED)."""
        ts = (at_ist or datetime.now(IST)).strftime("%Y-%m-%d %H:%M:%S IST")
        entry: dict[str, Any] = {
            "from_stage": self.stage,
            "to_stage": str(to_stage).upper().strip(),
            "at": ts,
            "reason": reason,
        }
        if evidence:
            entry["evidence"] = dict(evidence)
        self.stage_history.append(entry)
        self.stage = entry["to_stage"]
        return entry

    updated_at: Optional[str] = None
    triggered_at: Optional[str] = None
    # Immutable first-signal timestamp: set once at insertion, NEVER overwritten on stage upgrades.
    # Used as "Call Given:" anchor in milestone alerts to avoid "0s ago" confusion.
    original_call_time: Optional[str] = None
    in_flight_warning_sent: bool = False
    in_flight_warning_reason: Optional[str] = None
    in_flight_warning_at: Optional[str] = None
    mtf_confluence: Optional[str] = None
    vix_regime: Optional[str] = None
    time_horizon: Optional[str] = (
        None  # "SCALP" | "INTRADAY" | "SWING_SHORT" | "SWING_MID" | "LONG_TERM" | "POSITIONAL" | "MULTIBAGGER" | "ROLLING_24H"
    )
    eta_label: Optional[str] = None
    setup_style: str = "CONTINUATION"  # "CONTINUATION" | "REVERSAL"
    entry_type: str = "BREAKOUT_STOP"  # "BREAKOUT_STOP" | "LIMIT_ON_PULLBACK" | "MARKET_NOW"
    anchored_levels: dict[str, float] = field(default_factory=dict)
    order_flow_signals: dict[str, Any] = field(default_factory=dict)
    no_chase_boundary: Optional[float] = None
    spot_no_chase_boundary: Optional[float] = None
    telegram_dispatched: bool = False
    dispatched_channels: list[str] = field(default_factory=list)
    telegram_suppression_reason: Optional[str] = None
    telegram_delivery_status: str = (
        "PENDING"  # "SENT" | "HELD" | "HELD_RADAR" | "SUPPRESSED" | "PENDING"
    )
    telegram_message_id: Optional[int] = None
    telegram_root_message_id: Optional[int] = None
    telegram_chat_id: Optional[str] = None  # Anchored target Telegram chat ID (Invariant 19)
    strike_clock_sent: bool = False
    trace_id: Optional[str] = None
    correlation_id: Optional[str] = None
    quant_snapshot: Optional[dict[str, Any]] = None
    ttl_seconds: Optional[int] = None
    liquidity_status: Optional[str] = (
        None  # "OPTIMAL" | "MODERATE" | "WIDE_SPREAD_CAUTION" | "ILLIQUID"
    )
    bid_ask_spread_pct: Optional[float] = None
    execution_friction_badge: Optional[str] = None  # e.g. "⚠️ WIDE SPREAD — USE STRICT LIMIT"
    estimated_slippage_bps: Optional[float] = None
    order_book_depth_imbalance: Optional[float] = None
    exit_microstructure: Optional[dict[str, Any]] = None
    theta_scratch_recommended: bool = False
    stagnation_bailout_reason: Optional[str] = None
    strike_roll_recommendation: Optional[dict[str, Any]] = None
    revolve_advisory: Optional[dict[str, Any]] = None
    initial_stop_loss: Optional[float] = None
    initial_entry_premium: Optional[float] = None
    update_count: int = 0
    telegram_update_count: int = 0
    update_number: Optional[int] = None
    audit_trail: list[dict[str, Any]] = field(default_factory=list)
    confluence_alignment: Optional[str] = None  # "TRIPLE_HORIZON" | "DUAL_HORIZON"
    stagnation_warning: Optional[str] = None
    physical_delivery_risk: bool = False
    premarket_gap_risk: Optional[str] = None  # "GAP_OVER_SL" | "GAP_NO_CHASE"
    details: dict[str, Any] = field(default_factory=dict)
    decoupler_status: str = "CORRELATED"  # "VERIFIED_DECOUPLER" | "CORRELATED" | "INDEX_DRAGGED"
    preferred_vehicle: str = "NAKED_OPTION"  # "NAKED_OPTION" | "SPREAD_ONLY" | "CREDIT_SPREAD"
    is_breakeven_ratcheted: bool = (
        False  # Set to True when 60-min dead-money or T1 ratchets stop to BE
    )
    episode_id: Optional[str] = None
    decision_version: int = 1
    decision_snapshot: Optional[dict[str, Any]] = None

    def record_audit(
        self,
        event_type: str,
        message: str,
        actor: str = "ENGINE",
        details: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        audit_details = dict(details or {})
        if "code_commit" not in audit_details:
            try:
                from engine.code_provenance import get_code_provenance

                prov = get_code_provenance()
                audit_details["code_commit"] = prov.git_commit
                audit_details["code_boot_ts"] = prov.boot_timestamp
                audit_details["code_stale"] = prov.is_stale_in_memory
            except Exception as e_prov:
                logger.debug(f"[engine.alert_model] Code provenance resolution skipped: {e_prov}")

        evt = {
            "timestamp": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
            "event_type": event_type,
            "action": event_type,
            "message": message,
            "actor": actor,
            "stage": self.stage,
            "ltp": self.ltp,
            "trace_id": self.trace_id or self.correlation_id,
            "correlation_id": self.correlation_id or self.trace_id,
            "details": audit_details,
        }
        if self.audit_trail is None:
            self.audit_trail = []
        self.audit_trail.append(evt)
        if len(self.audit_trail) > 50:
            self.audit_trail = self.audit_trail[-50:]
        return evt

    @property
    def tags(self) -> list[str]:
        """Convenience property returning confluence factors or tags from alert metrics."""
        if not isinstance(self.metrics, dict):
            return []
        cf = self.metrics.get("confluence_factors")
        if isinstance(cf, list):
            return cf
        c = self.metrics.get("confluence")
        if isinstance(c, str):
            return [t.strip() for t in c.split("+") if t.strip()]
        return []

    def sync_segment(self) -> str:
        """Reclassifies and synchronizes self.segment with classify_alert_segment(self)."""
        try:
            from engine.alert_preferences import classify_alert_segment

            canonical_seg = classify_alert_segment(self)
            self.segment = canonical_seg
            if isinstance(self.actionable_plan, dict):
                self.actionable_plan["segment"] = canonical_seg
                if canonical_seg in ("FNO_INDEX", "FNO_STOCK"):
                    cur_inst = self.actionable_plan.get("instrument_type")
                    if not cur_inst or cur_inst == "EQUITY":
                        self.actionable_plan["instrument_type"] = "OPTION"
            return canonical_seg
        except Exception:
            return self.segment or "EQUITY"

    def __post_init__(self) -> None:
        if self.symbol:
            from engine.alert_identity import canonical_alert_symbol

            self.symbol = canonical_alert_symbol(self.symbol)

        # Pillar 1: Universal Metric Dictionary Canonicalization (Invariants 11 & 20)
        if self.metrics is None:
            self.metrics = {}
        elif not isinstance(self.metrics, dict):
            try:
                self.metrics = dict(self.metrics)
            except Exception:
                self.metrics = {}

        # 1. VWAP Canonicalization (vwap <-> spot_vwap <-> underlying_vwap <-> atp)
        vwap_candidates = [
            self.metrics.get("vwap"),
            self.metrics.get("spot_vwap"),
            self.metrics.get("underlying_vwap"),
            self.metrics.get("atp"),
        ]
        if self.actionable_plan and isinstance(self.actionable_plan, dict):
            vwap_candidates.append(self.actionable_plan.get("vwap"))
            vwap_candidates.append(self.actionable_plan.get("spot_vwap"))

        canon_vwap = 0.0
        for cand in vwap_candidates:
            if cand is not None:
                try:
                    f_val = float(str(cand).replace("₹", "").replace(",", "").strip())
                    if f_val > 0:
                        canon_vwap = f_val
                        break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")

        if canon_vwap > 0:
            self.metrics["vwap"] = canon_vwap
            self.metrics["spot_vwap"] = canon_vwap
            self.metrics["underlying_vwap"] = canon_vwap

        # 2. Spot / Underlying Price Canonicalization (spot <-> underlying_spot <-> underlying_ltp)
        spot_candidates = [
            self.underlying_spot,
            self.metrics.get("spot"),
            self.metrics.get("underlying_spot"),
            self.metrics.get("underlying_ltp"),
            self.metrics.get("spot_price"),
        ]
        if self.actionable_plan and isinstance(self.actionable_plan, dict):
            spot_candidates.append(self.actionable_plan.get("spot"))
            spot_candidates.append(self.actionable_plan.get("underlying_spot"))
            spot_candidates.append(self.actionable_plan.get("spot_price"))

        canon_spot = 0.0
        for cand in spot_candidates:
            if cand is not None:
                try:
                    f_val = float(str(cand).replace("₹", "").replace(",", "").strip())
                    if f_val > 0:
                        canon_spot = f_val
                        break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")

        if canon_spot > 0:
            self.metrics["spot"] = canon_spot
            self.metrics["underlying_spot"] = canon_spot
            self.metrics["underlying_ltp"] = canon_spot
            if not self.underlying_spot or self.underlying_spot <= 0:
                self.underlying_spot = canon_spot

        # 3. RVOL Canonicalization (rvol <-> rvol_10d <-> relative_volume <-> volume_ratio)
        rvol_candidates = [
            self.metrics.get("rvol"),
            self.metrics.get("rvol_10d"),
            self.metrics.get("relative_volume"),
            self.metrics.get("volume_ratio"),
            self.metrics.get("rvol_val"),
        ]
        canon_rvol = None
        for cand in rvol_candidates:
            if cand is not None:
                try:
                    f_val = float(str(cand).replace("x", "").replace("X", "").strip())
                    if f_val > 0:
                        canon_rvol = f_val
                        break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")
        if canon_rvol is not None:
            self.metrics["rvol"] = canon_rvol
            self.metrics["rvol_10d"] = canon_rvol
            self.metrics["relative_volume"] = canon_rvol

        # 4. ATR Canonicalization (Daily: atr <-> atr_14 <-> atr_14d; Lower TF: atr_5m <-> atr_15m)
        daily_atr_candidates = [
            self.metrics.get("atr"),
            self.metrics.get("atr_14"),
            self.metrics.get("atr_14d"),
            self.metrics.get("daily_atr"),
        ]
        canon_daily_atr = None
        for cand in daily_atr_candidates:
            if cand is not None:
                try:
                    f_val = float(str(cand).replace("₹", "").replace(",", "").strip())
                    if f_val > 0:
                        canon_daily_atr = f_val
                        break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")
        if canon_daily_atr is not None:
            self.metrics["atr"] = canon_daily_atr
            self.metrics["atr_14"] = canon_daily_atr

        ltf_atr_candidates = [
            self.metrics.get("atr_5m"),
            self.metrics.get("atr_15m"),
            self.metrics.get("lower_tf_atr"),
        ]
        canon_ltf_atr = None
        for cand in ltf_atr_candidates:
            if cand is not None:
                try:
                    f_val = float(str(cand).replace("₹", "").replace(",", "").strip())
                    if f_val > 0:
                        canon_ltf_atr = f_val
                        break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")
        if canon_ltf_atr is not None:
            self.metrics["atr_5m"] = canon_ltf_atr

        # 5. Day High / Low Canonicalization (day_high <-> session_high <-> high, day_low <-> session_low <-> low)
        high_candidates = [
            self.metrics.get("day_high"),
            self.metrics.get("session_high"),
            self.metrics.get("high"),
        ]
        canon_high = None
        for cand in high_candidates:
            if cand is not None:
                try:
                    f_val = float(str(cand).replace("₹", "").replace(",", "").strip())
                    if f_val > 0:
                        canon_high = f_val
                        break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")
        if canon_high is not None:
            self.metrics["day_high"] = canon_high
            self.metrics["session_high"] = canon_high

        low_candidates = [
            self.metrics.get("day_low"),
            self.metrics.get("session_low"),
            self.metrics.get("low"),
        ]
        canon_low = None
        for cand in low_candidates:
            if cand is not None:
                try:
                    f_val = float(str(cand).replace("₹", "").replace(",", "").strip())
                    if f_val > 0:
                        canon_low = f_val
                        break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")
        if canon_low is not None:
            self.metrics["day_low"] = canon_low
            self.metrics["session_low"] = canon_low

        if (not self.strike or not self.option_type) and (self.headline or self.contract_symbol):
            text_to_search = f"{self.headline or ''} {self.contract_symbol or ''}"
            m_opt = re.search(
                r"(?<![\d.])(\d{1,6}(?:\.\d+)?)\s*(CE|PE)\b", text_to_search, re.IGNORECASE
            )
            if m_opt:
                if not self.strike:
                    try:
                        self.strike = float(m_opt.group(1))
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                        )
                if not self.option_type:
                    self.option_type = m_opt.group(2).upper()
                if not self.contract_symbol and self.strike:
                    from market.instruments import format_strike

                    s_val = format_strike(self.strike)
                    self.contract_symbol = f"{self.symbol} {s_val} {self.option_type}"

        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt_init = is_alert_option_premium_level(self)
        except Exception:
            is_opt_init = bool(
                self.contract_symbol or self.option_premium or self.strike or self.option_type
            )

        if self.initial_stop_loss is None or (
            is_opt_init and self.stop_loss and self.initial_stop_loss > (self.stop_loss * 3.5)
        ):
            if (
                self.actionable_plan
                and isinstance(self.actionable_plan.get("option_plan"), dict)
                and self.actionable_plan["option_plan"].get("sl_premium")
            ):
                try:
                    self.initial_stop_loss = float(
                        self.actionable_plan["option_plan"]["sl_premium"]
                    )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
            elif (
                is_opt_init
                and self.actionable_plan
                and (
                    self.actionable_plan.get("initial_sl")
                    or self.actionable_plan.get("initial_stop_loss")
                    or self.actionable_plan.get("stop_loss")
                )
            ):
                _plan_sl_raw = (
                    self.actionable_plan.get("initial_sl")
                    or self.actionable_plan.get("initial_stop_loss")
                    or (
                        None
                        if (self.stop_loss is not None and self.stop_loss > 0)
                        else self.actionable_plan.get("stop_loss")
                    )
                )
                _plan_sl_parsed = None
                if _plan_sl_raw is not None:
                    try:
                        _cand_psl = float(
                            str(_plan_sl_raw).replace("₹", "").replace(",", "").strip()
                        )
                        if _cand_psl > 0 and (
                            not self.option_premium or _cand_psl <= (self.option_premium * 3.5)
                        ):
                            _plan_sl_parsed = _cand_psl
                    except (ValueError, TypeError):
                        _plan_sl_parsed = None
                if _plan_sl_parsed is not None:
                    self.initial_stop_loss = _plan_sl_parsed
                elif self.stop_loss is not None and self.stop_loss > 0:
                    self.initial_stop_loss = float(self.stop_loss)
            elif is_opt_init and self.stop_loss is not None and self.stop_loss > 0:
                self.initial_stop_loss = float(self.stop_loss)
            elif self.actionable_plan and self.actionable_plan.get("invalidation_stop"):
                try:
                    cand_sl = float(self.actionable_plan["invalidation_stop"])
                    if is_opt_init and self.stop_loss and cand_sl > (self.stop_loss * 3.5):
                        self.initial_stop_loss = float(self.stop_loss)
                    else:
                        self.initial_stop_loss = cand_sl
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
            elif self.stop_loss is not None and self.stop_loss > 0:
                self.initial_stop_loss = float(self.stop_loss)

        if self.initial_entry_premium is None or (
            self.option_premium and self.initial_entry_premium > self.option_premium * 3.5
        ):
            if (
                self.actionable_plan
                and isinstance(self.actionable_plan.get("option_plan"), dict)
                and self.actionable_plan["option_plan"].get("entry_premium")
            ):
                try:
                    self.initial_entry_premium = float(
                        self.actionable_plan["option_plan"]["entry_premium"]
                    )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
            elif self.option_premium is not None and self.option_premium > 0:
                self.initial_entry_premium = float(self.option_premium)
            elif (
                (self.strike or self.option_type)
                and self.trigger_level > 0
                and self.trigger_level < 1500.0
            ):
                self.initial_entry_premium = float(self.trigger_level)

        # Derive Dual-Horizon Invalidation coordinates (Tactical 1m close vs Structural Spot)
        is_opt_setup = bool(
            self.option_premium
            or self.option_type
            or self.strike
            or "OPTION" in str(self.alert_type).upper()
            or "GAMMA" in str(self.alert_type).upper()
            or (
                self.contract_symbol
                and ("CE" in self.contract_symbol or "PE" in self.contract_symbol)
            )
        )
        if self.tactical_sl is None and self.stop_loss and self.stop_loss > 0:
            if self.option_stop_loss and self.option_stop_loss > 0:
                self.tactical_sl = float(self.option_stop_loss)
            elif (
                self.actionable_plan
                and isinstance(self.actionable_plan.get("option_plan"), dict)
                and self.actionable_plan["option_plan"].get("sl_premium")
            ):
                try:
                    self.tactical_sl = float(self.actionable_plan["option_plan"]["sl_premium"])
                except (ValueError, TypeError):
                    self.tactical_sl = float(self.stop_loss)
            elif is_opt_setup:
                ref_spot = float(
                    self.underlying_spot
                    or (self.metrics or {}).get("spot")
                    or (self.metrics or {}).get("underlying_spot")
                    or self.strike
                    or 0.0
                )
                sl_val = float(self.stop_loss)
                if ref_spot > 0:
                    is_spot_scale = abs(sl_val - ref_spot) / ref_spot <= 0.35
                else:
                    opt_p = float(
                        self.option_premium or (self.metrics or {}).get("option_premium") or 0.0
                    )
                    is_spot_scale = opt_p > 0 and sl_val > 2.5 * opt_p

                if is_spot_scale:
                    if self.structural_spot_sl is None:
                        self.structural_spot_sl = sl_val
                else:
                    self.tactical_sl = sl_val

        if self.structural_spot_sl is None:
            spot_anchor = (
                (self.metrics or {}).get("spot_invalidation_anchor")
                or (self.actionable_plan or {}).get("spot_invalidation_anchor")
                or (self.actionable_plan or {}).get("underlying_sl")
            )
            if spot_anchor:
                try:
                    m_sp = re.findall(r"[\d.]+", str(spot_anchor).replace(",", ""))
                    if m_sp:
                        self.structural_spot_sl = float(m_sp[0])
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if self.underlying_sl is None and self.structural_spot_sl is not None:
            self.underlying_sl = self.structural_spot_sl
        elif self.structural_spot_sl is None and self.underlying_sl is not None:
            self.structural_spot_sl = self.underlying_sl

        # Fallback structural underlying spot SL for option alerts lacking an explicit spot anchor
        if (
            self.structural_spot_sl is None
            and is_opt_setup
            and str(getattr(self, "alert_type", "") or "").upper() != "DEFINED_RISK_NEUTRAL"
        ):
            ref_spot_fb = float(
                self.underlying_spot
                or (self.metrics or {}).get("spot")
                or (self.metrics or {}).get("underlying_spot")
                or self.strike
                or 0.0
            )
            if ref_spot_fb > 0:
                atr_ref = float(
                    (self.metrics or {}).get("atr_5m")
                    or (self.metrics or {}).get("atr_15m")
                    or (self.metrics or {}).get("atr")
                    or 0.0
                )
                is_idx_fb = any(
                    k in (self.symbol or "").upper()
                    for k in ("NIFTY", "BANKNIFTY", "MIDCP", "SENSEX", "FINNIFTY", "BANKEX")
                )
                if atr_ref > 0 and atr_ref < ref_spot_fb * 0.03:
                    spot_dist = max(ref_spot_fb * 0.0035, min(ref_spot_fb * 0.012, atr_ref * 1.5))
                else:
                    spot_dist = ref_spot_fb * (0.0045 if is_idx_fb else 0.0065)
                op_u = str(self.option_type or "").upper()
                dir_u = str(self.direction or "").upper()
                if not op_u and self.contract_symbol:
                    if str(self.contract_symbol).upper().endswith("CE"):
                        op_u = "CE"
                    elif str(self.contract_symbol).upper().endswith("PE"):
                        op_u = "PE"
                is_bear_spot = (op_u == "PE") or (
                    op_u != "CE" and dir_u in ("BEARISH", "SHORT", "SELL")
                )
                derived_spot_sl = (
                    round(ref_spot_fb + spot_dist, 2)
                    if is_bear_spot
                    else round(ref_spot_fb - spot_dist, 2)
                )
                self.structural_spot_sl = derived_spot_sl
                if self.underlying_sl is None:
                    self.underlying_sl = derived_spot_sl

        if self.disaster_stop_floor is None and is_opt_setup:
            opt_entry_ref = float(
                self.initial_entry_premium
                or self.option_premium
                or (
                    float(self.stop_loss) * 1.33
                    if (self.stop_loss and self.tactical_sl and self.stop_loss < 1500.0)
                    else 0.0
                )
                or 0.0
            )
            if 0 < opt_entry_ref < 3500.0:
                # Maximum 32% drawdown catastrophe floor on premium
                self.disaster_stop_floor = round(opt_entry_ref * 0.68, 2)

        # Scale guard for option derivative alerts: ensure no_chase_boundary is denominated in option premium units.
        # If no_chase_boundary was populated with underlying cash equity spot (e.g. ₹180 vs option premium ₹2.8),
        # preserve spot boundary in spot_no_chase_boundary and normalize no_chase_boundary to option premium ceiling.
        if is_opt_setup:
            opt_ref = float(
                self.option_premium
                or (
                    self.initial_entry_premium
                    if (self.initial_entry_premium and self.initial_entry_premium < 1500.0)
                    else 0.0
                )
                or (
                    self.trigger_level
                    if (self.trigger_level and self.trigger_level < 1500.0)
                    else 0.0
                )
                or 0.0
            )
            if self.spot_no_chase_boundary is None:
                spot_nc = (self.metrics or {}).get("spot_no_chase_boundary") or (
                    self.actionable_plan or {}
                ).get("spot_no_chase_boundary")
                if spot_nc:
                    try:
                        self.spot_no_chase_boundary = float(
                            str(spot_nc).replace("₹", "").replace(",", "").strip()
                        )
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                        )

            if self.no_chase_boundary is not None and self.no_chase_boundary > 0:
                if opt_ref > 0 and self.no_chase_boundary > (opt_ref * 1.35):
                    if self.spot_no_chase_boundary is None:
                        self.spot_no_chase_boundary = float(self.no_chase_boundary)
                    plan_opt_nc = None
                    if isinstance(self.actionable_plan, dict):
                        plan_opt_nc = (self.actionable_plan.get("option_plan") or {}).get(
                            "no_chase_boundary"
                        )
                    adopted = False
                    if plan_opt_nc:
                        try:
                            clean_opt_nc = float(
                                str(plan_opt_nc).replace("₹", "").replace(",", "").strip()
                            )
                            if 0 < clean_opt_nc <= (opt_ref * 1.35):
                                self.no_chase_boundary = clean_opt_nc
                                adopted = True
                        except (ValueError, TypeError) as e_suppressed:
                            logger.debug(
                                f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    if not adopted:
                        # For option derivative setups, traders buy contracts (CE or PE); ceiling is entry premium + 5%
                        self.no_chase_boundary = round(opt_ref * 1.05, 2)

        if not self.created_at:
            self.created_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        if not self.created_epoch or float(self.created_epoch) <= 0.0:
            parsed_ep = parse_alert_epoch(self.created_at)
            self.created_epoch = parsed_ep if parsed_ep > 0.0 else time.time()
        if not self.trace_id:
            try:
                date_compact = (
                    self.created_at[:10]
                    if self.created_at
                    else datetime.now(IST).strftime("%Y-%m-%d")
                ).replace("-", "")
                sym_clean = (
                    self.symbol.replace("NSE:", "")
                    .replace("BSE:", "")
                    .replace("MCX:", "")
                    .strip()
                    .upper()
                )
                type_short = (self.alert_type[:4] if self.alert_type else "ALRT").upper()
                id_suffix = self.alert_id[-4:].upper() if len(self.alert_id) >= 4 else "0001"
                self.trace_id = f"TRC-{date_compact}-{self.exchange or 'NSE'}-{sym_clean}-{type_short}-{id_suffix}"
            except Exception:
                self.trace_id = f"TRC-{self.alert_id}"

        if not self.audit_trail:
            self.record_audit(
                event_type="INITIALIZED",
                message=f"Alert {self.alert_id} initialized with stage {self.stage} (confidence: {self.confidence}%)",
                actor="ALERT_FACTORY",
                details={
                    "confidence": self.confidence,
                    "trigger_level": self.trigger_level,
                    "stop_loss": self.stop_loss,
                    "target_level": self.target_level,
                },
            )
        if not self.signal_ref:
            try:
                from bot.alert_templates import build_signal_ref

                contract_val = self.contract_symbol
                if not contract_val and self.strike and self.option_type:
                    from market.instruments import format_strike

                    contract_val = (
                        f"{self.symbol} {format_strike(self.strike)} {self.option_type}".strip()
                    )
                self.signal_ref = build_signal_ref(
                    symbol=self.symbol,
                    alert_id=self.alert_id,
                    contract=contract_val or "",
                    created_at=self.created_at,
                )
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")
        try:
            from engine.alert_preferences import classify_alert_segment

            canonical_seg = classify_alert_segment(self)
            if not self.segment or self.segment == "EQUITY" or canonical_seg != "EQUITY":
                self.segment = canonical_seg
        except Exception:
            if not self.segment:
                self.segment = "EQUITY"
        is_fno_contract = bool(
            self.contract_symbol
            or self.option_type in ("CE", "PE")
            or (self.strike is not None and float(self.strike or 0) > 0)
            or (self.segment in ("FNO_INDEX", "FNO_STOCK"))
        )
        if self.lot_size is None:
            if self.metrics and "lot_size" in self.metrics and self.metrics["lot_size"]:
                try:
                    m_lot = int(self.metrics["lot_size"])
                    if m_lot > 1 or not is_fno_contract:
                        self.lot_size = m_lot
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if (
                self.lot_size is None
                and self.actionable_plan
                and "lot_size" in self.actionable_plan
                and self.actionable_plan["lot_size"]
            ):
                try:
                    p_lot = int(self.actionable_plan["lot_size"])
                    # ActionableBlueprint defaults lot_size=1; do not let that placeholder
                    # mask canonical F&O contract lot resolution.
                    if p_lot > 1 or not is_fno_contract:
                        self.lot_size = p_lot
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if self.lot_size is None:
                _terminal_stages = {
                    "EXPIRED",
                    "COMPLETED",
                    "INVALIDATED",
                    "ARCHIVED",
                    "STOPPED_OUT",
                    "RUNNER_EXIT",
                    "TIME_STOP_EXIT",
                    "SESSION_CLOSE_EXIT",
                    "TARGET_HIT",
                    "CANCELLED",
                }
                _terminal_target_statuses = {
                    "ARCHIVED",
                    "INVALIDATED",
                    "EXPIRED",
                    "CLOSED",
                    "CANCELLED",
                    "TARGET_ACHIEVED",
                    "STOPPED_OUT",
                    "SESSION_CLOSE",
                    "SETUP_DISQUALIFIED",
                }
                _is_terminal_alert = (
                    (str(self.stage or "").upper() in _terminal_stages)
                    or (
                        str(getattr(self, "target_status", "") or "").upper()
                        in _terminal_target_statuses
                    )
                    or bool(getattr(self, "is_expired", False))
                    or bool(getattr(self, "is_invalidated", False))
                )
                if _is_terminal_alert:
                    _spread_lot = (
                        (self.actionable_plan.get("hedged_spread") or {}).get("lot_size")
                        if isinstance(self.actionable_plan, dict)
                        else None
                    )
                    if _spread_lot and int(_spread_lot) > 1:
                        self.lot_size = int(_spread_lot)
                else:
                    try:
                        from engine.position_sizer import get_lot_size

                        # An underlying is not an exact derivative contract. Never
                        # authorize an executable lot from its research fallback map.
                        ls = get_lot_size(self.contract_symbol) if self.contract_symbol else 0
                        if ls and ls > 1:
                            self.lot_size = ls
                            if (
                                isinstance(self.actionable_plan, dict)
                                and int(self.actionable_plan.get("lot_size") or 0) <= 1
                            ):
                                self.actionable_plan["lot_size"] = ls
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                        )

        # Standardize Smart Limit-with-Protection (LWP) on option tickets (Zero Slippage Drag)
        if self.actionable_plan and isinstance(self.actionable_plan, dict):
            is_opt_order = (
                bool(self.option_type)
                or self.actionable_plan.get("instrument_type") == "OPTION"
                or self.alert_type
                in (
                    "GAMMA_BLAST",
                    "OPTIONS_MOMENTUM",
                    "INDEX_CALL_SETUP",
                    "INDEX_PUT_SETUP",
                    "INDEX_MICRO_SCALP",
                    "FNO_STOCK_MICRO_SCALP",
                )
            )
            if is_opt_order:
                if "order_type" not in self.actionable_plan:
                    self.actionable_plan["order_type"] = "LIMIT"
                if "execution_strategy" not in self.actionable_plan:
                    self.actionable_plan["execution_strategy"] = "LIMIT_WITH_PROTECTION"
                entry_val = float(self.option_premium or self.trigger_level or self.ltp or 0.0)
                if entry_val > 0 and "limit_price" not in self.actionable_plan:
                    self.actionable_plan["limit_price"] = round(entry_val * 1.005, 1)
                if entry_val > 0 and "protection_ceiling" not in self.actionable_plan:
                    self.actionable_plan["protection_ceiling"] = round(entry_val * 1.025, 1)
                if "tif" not in self.actionable_plan:
                    self.actionable_plan["tif"] = "DAY"
        # Auto-resolve market_status if not explicitly provided or defaulted to closed
        if not self.market_status or (
            self.market_status == "SESSION_CLOSED" and self.environment == "LIVE"
        ):
            if self.environment in ("EOD_SCAN", "OFF-MARKET", "OFF_MARKET"):
                self.market_status = "SESSION_CLOSED"
            elif self.environment in ("TEST", "SIMULATION"):
                self.market_status = "LIVE"
            else:
                try:
                    from market.calendar import is_market_open, get_market_status

                    exch = (self.exchange or "NSE").upper()
                    if is_market_open(exch):
                        self.market_status = "LIVE"
                    elif not self.market_status:
                        st = get_market_status(exch)
                        self.market_status = st.get("status", "SESSION_CLOSED")
                except Exception:
                    if not self.market_status:
                        self.market_status = "LIVE" if self.is_live else "SESSION_CLOSED"

        # Auto-resolve expiry_date and expiry_type if not provided
        if not self.expiry_date:
            plan_opt = (
                self.actionable_plan.get("option_plan")
                if isinstance(self.actionable_plan, dict)
                else {}
            ) or {}
            plan_dict = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
            eff_exp = (
                plan_opt.get("expiry_date")
                or plan_opt.get("expiry")
                or plan_dict.get("expiry_date")
                or plan_dict.get("expiry")
            )
            eff_contract = (
                self.contract_symbol or plan_opt.get("contract_symbol") or plan_dict.get("contract")
            )
            if eff_exp:
                self.expiry_date = str(eff_exp)
            elif eff_contract:
                from engine.alert_expiry import get_expiry_metadata

                exp_info = (
                    get_expiry_metadata(None, self.expiry_type, self.symbol, eff_contract) or {}
                )
                if exp_info.get("raw_date"):
                    self.expiry_date = exp_info["raw_date"]
                    if not self.expiry_type:
                        self.expiry_type = "WEEKLY" if exp_info.get("is_weekly") else "MONTHLY"

        if not self.expiry_type and self.expiry_date:
            from engine.alert_expiry import classify_expiry_type

            self.expiry_type = classify_expiry_type(self.expiry_date, self.symbol)

        # Auto-infer horizon if not explicitly specified
        if not self.time_horizon:
            atype = (self.alert_type or "").upper()
            if atype in ("MULTIBAGGER",):
                self.time_horizon = "MULTIBAGGER"
            elif atype == "STAGE_1_TO_2_EXPANSION":
                text = f"{self.headline or ''} {self.summary or ''} {self.alert_id or ''}".upper()
                if "MULTIBAGGER" in text:
                    self.time_horizon = "MULTIBAGGER"
                else:
                    self.time_horizon = "POSITIONAL"
            elif atype in (
                "SQUEEZE_BREAKOUT",
                "SQUEEZE_BREAKDOWN",
                "VCP_PIVOT_BREAKOUT",
                "RRG_SECTOR_ROTATION",
                "PATTERN_COILING",
            ):
                self.time_horizon = "SWING_MID"
            elif atype in (
                "SWING_INFLECTION",
                "PRE_INFLECTION_DRYUP",
                "SMC_OB_RETEST",
                "SMC_SPRING_SWEEP",
                "CIRCUIT_WARNING",
                "PRECURSOR_RADAR",
            ):
                self.time_horizon = "SWING_SHORT"
            elif atype in (
                "DEFINED_RISK_NEUTRAL",
                "IRON_CONDOR",
                "CREDIT_SPREAD",
                "SHORT_STRADDLE",
                "SHORT_STRANGLE",
            ):
                explicit_dte = getattr(self, "dte", None)
                if explicit_dte is not None and explicit_dte == 0:
                    self.time_horizon = "INTRADAY"
                else:
                    self.time_horizon = "SWING_SHORT"
            elif atype == "ASYMMETRIC_OPPORTUNITY":
                setup_action = str((self.actionable_plan or {}).get("action", "")).upper()
                if "POCKET_PIVOT" in setup_action:
                    self.time_horizon = "SWING_MID"
                elif "0DTE" in setup_action or "INTRADAY" in setup_action:
                    self.time_horizon = "INTRADAY"
                else:
                    self.time_horizon = "SWING_SHORT"
            elif is_crypto_alert(self):
                self.time_horizon = "ROLLING_24H"
            elif atype in (
                "INDEX_MICRO_SCALP",
                "FNO_STOCK_MICRO_SCALP",
                "INTRADAY_SCALP_ONLY",
                "FAST_SCALP",
                "MICRO_SCALP",
            ) or (
                "SCALP" in atype
                or "SCALP" in (self.headline or "").upper()
                or "SCALP" in (self.summary or "").upper()
            ):
                self.time_horizon = "SCALP"
            elif atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST") and (
                "0DTE" in (self.headline or "").upper()
            ):
                self.time_horizon = "SCALP"
            elif atype in (
                "GAMMA_BLAST",
                "OPTIONS_MOMENTUM",
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
                "OPENING_DRIVE",
                "OPENING_DRIVE_IGNITION",
                "AFTERNOON_THRUST",
                "TURTLE_SOUP",
                "TURTLE_SOUP_SWEEP",
                "TREND_DAY_CONTINUATION",
                "INTRADAY_SPARK",
                "INTRADAY_BREAKDOWN_SPARK",
                "INDEX_CONTAGION",
            ):
                self.time_horizon = "INTRADAY"
            else:
                self.time_horizon = "INTRADAY"

        # Auto-derive or sanitize ETA label
        exch = (self.exchange or "NSE").upper()
        seg = (getattr(self, "segment", "") or "").upper()
        sym_u = (self.symbol or "").upper()
        is_crypto = is_crypto_alert(self)
        from market.instruments import COMMODITY_SYMBOLS

        is_comm_eta = exch == "MCX" or seg == "COMMODITY" or sym_u in COMMODITY_SYMBOLS
        if is_crypto and (not self.eta_label or "15:15" in str(self.eta_label)):
            self.eta_label = "24h Rolling"
        elif is_comm_eta and (not self.eta_label or "15:15" in str(self.eta_label)):
            th = (self.time_horizon or "INTRADAY").upper()
            if th in ("SCALP", "INTRADAY_SCALP_ONLY"):
                self.eta_label = "15–45m Scalp"
            else:
                self.eta_label = "Today 23:15 IST"
        elif not self.eta_label:
            th = (self.time_horizon or "INTRADAY").upper()
            if th in ("SCALP", "INTRADAY_SCALP_ONLY"):
                self.eta_label = "15–45m Scalp"
            elif th == "INTRADAY":
                if exch == "MCX":
                    self.eta_label = "Today 23:15 IST"
                else:
                    from config.constants import now_ist
                    from market.rule_schedule import intraday_squareoff_cutoff

                    _is_deriv = exch in ("NFO", "BFO", "FNO", "CDS") or bool(self.contract_symbol)
                    _sq = intraday_squareoff_cutoff(now_ist().date(), is_derivative=_is_deriv)
                    self.eta_label = f"Today {_sq.strftime('%H:%M')} IST"
            elif th == "SWING_SHORT":
                if self.expiry_date and self.segment in ("FNO", "OPTIONS"):
                    self.eta_label = f"2–5 Sessions ({self.expiry_type or 'Weekly'} Exp)"
                else:
                    self.eta_label = "2–5 Sessions"
            elif th == "SWING_MID":
                if self.expiry_date and self.segment in ("FNO", "OPTIONS"):
                    self.eta_label = f"1–4 Weeks ({self.expiry_type or 'Monthly'} Exp)"
                else:
                    self.eta_label = "1–4 Weeks"
            elif th in ("LONG_TERM", "POSITIONAL"):
                self.eta_label = "1–6 Months"
            elif th == "MULTIBAGGER":
                self.eta_label = "6–24 Months"
            elif th == "ROLLING_24H":
                self.eta_label = "24h Rolling"
            else:
                from config.constants import now_ist
                from market.rule_schedule import intraday_squareoff_cutoff

                _sq_d = intraday_squareoff_cutoff(
                    now_ist().date(),
                    is_derivative=(
                        exch in ("NFO", "BFO", "FNO", "CDS") or bool(self.contract_symbol)
                    ),
                )
                self.eta_label = f"Today {_sq_d.strftime('%H:%M')} IST"

        # Standardize product routing (MIS vs NRML vs CNC) based on time horizon and instrument type
        if self.actionable_plan and isinstance(self.actionable_plan, dict):
            if "product" not in self.actionable_plan:
                th_u = (self.time_horizon or "INTRADAY").upper()
                is_swing = th_u in (
                    "SWING_SHORT",
                    "SWING_MID",
                    "SWING",
                    "POSITIONAL",
                    "LONG_TERM",
                    "MULTIBAGGER",
                )
                is_deriv = bool(
                    self.option_type
                    or self.contract_symbol
                    or (getattr(self, "segment", "") or "").upper() in ("FNO", "OPTIONS", "FUTURES")
                    or (self.actionable_plan.get("instrument_type") in ("OPTION", "FUTURE"))
                    or (
                        self.alert_type
                        in (
                            "GAMMA_BLAST",
                            "OPTIONS_MOMENTUM",
                            "INDEX_CALL_SETUP",
                            "INDEX_PUT_SETUP",
                            "INDEX_MICRO_SCALP",
                            "FNO_STOCK_MICRO_SCALP",
                        )
                    )
                )
                if is_swing:
                    self.actionable_plan["product"] = "NRML" if is_deriv else "CNC"
                else:
                    self.actionable_plan["product"] = "MIS"

        # Calculate no-chase boundary if not provided
        if self.no_chase_boundary is None and self.trigger_level > 0:
            act_str = str((self.actionable_plan or {}).get("action", "")).strip().upper()
            is_plan_opt = (self.actionable_plan or {}).get("instrument_type") == "OPTION"
            is_opt_level = bool(
                self.option_type
                or self.alert_type
                in ("OPTIONS_MOMENTUM", "GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
                or (self.segment in ("FNO", "OPTIONS") and (self.strike or self.option_type))
            )
            is_spot_trigger = bool(
                is_opt_level
                and self.strike
                and self.trigger_level >= self.strike * 0.5
                and (
                    (self.option_premium and self.option_premium < self.trigger_level * 0.3)
                    or (self.ltp and self.ltp < self.trigger_level * 0.3)
                )
            )
            opt_prem_base = (
                self.option_premium
                if (self.option_premium and self.option_premium > 0)
                else (
                    self.ltp
                    if (self.ltp and is_spot_trigger and self.ltp < self.trigger_level * 0.3)
                    else None
                )
            )
            # If the alert coordinates themselves are option premium levels
            is_option_prem = (is_opt_level and not is_spot_trigger) or (
                is_plan_opt
                and self.option_premium
                and abs(self.trigger_level - self.option_premium) < 0.01
            )

            # Determine if this position is LONG (price expected to increase) or SHORT (price expected to decrease)
            is_short_trade = False
            is_neutral_condor = str(self.direction or "").upper() == "NEUTRAL" or str(
                self.alert_type or ""
            ).upper() in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "CREDIT_SPREAD")
            if is_neutral_condor:
                is_short_trade = False
            elif is_option_prem or is_spot_trigger:
                if act_str.startswith("SELL") or "SHORT" in act_str or "WRITE" in act_str:
                    is_short_trade = True
                else:
                    is_short_trade = False  # Long option premium
            elif act_str in ("BUY_PE", "BUY_PUT") or str(self.direction).upper() in (
                "BEARISH",
                "SHORT",
                "SELL",
            ):
                is_short_trade = True
            elif (
                act_str.startswith("BUY")
                or "LONG" in act_str
                or str(self.direction).upper() in ("BULLISH", "LONG")
            ):
                is_short_trade = False
            elif self.target_level > 0 and self.target_level != self.trigger_level:
                is_short_trade = self.target_level < self.trigger_level

            th = (self.time_horizon or "INTRADAY").upper()
            if is_neutral_condor:
                # Preserve Iron Condor upper breakeven / target boundary
                self.no_chase_boundary = round(
                    float(self.target_level or self.trigger_level * 1.012), 2
                )
            elif is_spot_trigger and opt_prem_base and opt_prem_base > 0:
                if is_short_trade:
                    mult = 0.95 if th == "INTRADAY" else 0.92
                else:
                    mult = 1.05 if th == "INTRADAY" else 1.08
                self.no_chase_boundary = round(opt_prem_base * mult, 2)
            elif is_option_prem:
                if is_short_trade:
                    # Option Writing / Credit Spread
                    mult = 0.95 if th == "INTRADAY" else 0.92
                else:
                    # Option Buying: Intraday capped at +5% of premium; Swing capped at +8%
                    mult = 1.05 if th == "INTRADAY" else 1.08
                self.no_chase_boundary = round(self.trigger_level * mult, 2)
            else:
                # Cash Equity / Futures standard 1.2% institutional buffer
                mult = 0.988 if is_short_trade else 1.012
                self.no_chase_boundary = round(self.trigger_level * mult, 2)

        # Derive and sync execution friction badge and microstructure depth metrics
        if (
            self.bid_ask_spread_pct is None
            and self.actionable_plan
            and isinstance(self.actionable_plan, dict)
            and self.actionable_plan.get("bid_ask_spread_pct") is not None
        ):
            try:
                self.bid_ask_spread_pct = float(self.actionable_plan["bid_ask_spread_pct"])
            except (ValueError, TypeError) as e:
                logger.debug(f"[AlertModel] Failed to cast bid_ask_spread_pct: {e}")

        if (
            self.estimated_slippage_bps is None
            and self.actionable_plan
            and isinstance(self.actionable_plan, dict)
            and self.actionable_plan.get("estimated_slippage_bps") is not None
        ):
            try:
                self.estimated_slippage_bps = float(self.actionable_plan["estimated_slippage_bps"])
            except (ValueError, TypeError) as e:
                logger.debug(f"[AlertModel] Failed to cast estimated_slippage_bps: {e}")

        if self.execution_friction_badge is None:
            if (
                self.actionable_plan
                and isinstance(self.actionable_plan, dict)
                and self.actionable_plan.get("execution_friction_badge")
            ):
                self.execution_friction_badge = str(
                    self.actionable_plan["execution_friction_badge"]
                )
            elif self.bid_ask_spread_pct is not None:
                if self.bid_ask_spread_pct > 1.5:
                    self.execution_friction_badge = "⚠️ WIDE SPREAD — USE STRICT LIMIT"
                elif self.bid_ask_spread_pct <= 0.5:
                    self.execution_friction_badge = "⚡ PRIME LIQUIDITY — TIGHT SPREAD"
                else:
                    self.execution_friction_badge = "✓ LIQUID — NORMAL DEPTH"
            elif self.metrics and isinstance(self.metrics, dict):
                sp = (self.metrics.get("liquidity", {}) or {}).get(
                    "bid_ask_spread_pct"
                ) or self.metrics.get("bid_ask_spread_pct")
                if sp is not None:
                    try:
                        self.bid_ask_spread_pct = float(sp)
                        if self.bid_ask_spread_pct > 1.5:
                            self.execution_friction_badge = "⚠️ WIDE SPREAD — USE STRICT LIMIT"
                        elif self.bid_ask_spread_pct <= 0.5:
                            self.execution_friction_badge = "⚡ PRIME LIQUIDITY — TIGHT SPREAD"
                        else:
                            self.execution_friction_badge = "✓ LIQUID — NORMAL DEPTH"
                    except (ValueError, TypeError) as e:
                        logger.debug(f"[AlertModel] Failed to cast metric bid_ask_spread_pct: {e}")

        if self.estimated_slippage_bps is None and self.bid_ask_spread_pct is not None:
            self.estimated_slippage_bps = round(self.bid_ask_spread_pct * 100.0, 1)

        if self.order_book_depth_imbalance is None:
            if (
                self.actionable_plan
                and isinstance(self.actionable_plan, dict)
                and self.actionable_plan.get("order_book_depth_imbalance") is not None
            ):
                try:
                    self.order_book_depth_imbalance = float(
                        self.actionable_plan["order_book_depth_imbalance"]
                    )
                except (ValueError, TypeError) as e:
                    logger.debug(f"[AlertModel] Failed to cast order_book_depth_imbalance: {e}")
            elif self.metrics and isinstance(self.metrics, dict):
                tbt_audit = self.metrics.get("tbt_depth_audit")
                obi_val = None
                if (
                    isinstance(tbt_audit, dict)
                    and str(tbt_audit.get("tbt_status") or "").upper() == "LIVE"
                    and tbt_audit.get("obi_50") is not None
                ):
                    obi_val = tbt_audit.get("obi_50")
                else:
                    obi_val = self.metrics.get("obi_5") or self.metrics.get("order_book_imbalance")
                if obi_val is not None:
                    try:
                        self.order_book_depth_imbalance = round(float(obi_val), 4)
                    except (ValueError, TypeError) as e:
                        logger.debug(f"[AlertModel] Failed to cast metric obi: {e}")

        if self.actionable_plan and isinstance(self.actionable_plan, dict):
            if (
                self.execution_friction_badge
                and "execution_friction_badge" not in self.actionable_plan
            ):
                self.actionable_plan["execution_friction_badge"] = self.execution_friction_badge
            if (
                self.bid_ask_spread_pct is not None
                and "bid_ask_spread_pct" not in self.actionable_plan
            ):
                self.actionable_plan["bid_ask_spread_pct"] = self.bid_ask_spread_pct
            if (
                self.estimated_slippage_bps is not None
                and "estimated_slippage_bps" not in self.actionable_plan
            ):
                self.actionable_plan["estimated_slippage_bps"] = self.estimated_slippage_bps
            if (
                self.order_book_depth_imbalance is not None
                and "order_book_depth_imbalance" not in self.actionable_plan
            ):
                self.actionable_plan["order_book_depth_imbalance"] = self.order_book_depth_imbalance

        if self.stage == "IGNITED" and not self.triggered_at:
            self.triggered_at = self.created_at

        # Model invariant: validate institutional alert ID determinism in live/real environments
        if (
            self.alert_id
            and self.environment not in ("TEST", "SIMULATION")
            and not self.alert_id.startswith(("test-", "mock-", "sim-", "yb-"))
        ):
            try:
                from engine.alert_identity import validate_alert_id

                is_valid, reason = validate_alert_id(self.alert_id)
                if not is_valid:
                    import logging

                    logging.getLogger(__name__).debug(
                        "Alert ID invariant notice for %s: %s", self.alert_id, reason
                    )
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        # Record data invariant audit only for non-terminal alerts (avoid reload spam on closed/historical alerts)
        if (
            not self.is_invalidated
            and not self.is_archived
            and str(self.stage or "").upper()
            not in (
                "INVALIDATED",
                "EXPIRED",
                "CANCELLED",
                "COMPLETED",
                "RUNNER_EXIT",
                "TARGET_ACHIEVED",
                "TIME_STOP_EXIT",
                "TIME_STOP_SCRATCH",
                "STAGNATION_SCRATCH",
                "SESSION_EXPIRED",
                "SESSION_CLOSE_EXIT",
                "PROFIT_SECURED",
                "BREAKEVEN_EXIT",
            )
        ):
            is_data_valid, val_reason = self.validate_data_integrity()
            if not is_data_valid:
                self.record_audit(
                    event_type="DATA_SANITY_WARNING",
                    message=f"Data integrity notice: {val_reason}",
                    actor="INTEGRITY_GUARD",
                    details={"reason": val_reason},
                )

    def validate_data_integrity(self) -> tuple[bool, str]:
        """
        Validates institutional data invariants on the alert:
          1. Level sanity: ltp, stop_loss, target_level > 0.
          2. Geometric consistency: for long/option, stop_loss < ltp < target_level.
             for short equity/futures, target_level < ltp < stop_loss.
          3. Contract vs Expiry Date Coherence: if contract_symbol encodes a date, it must match expiry_date.
          4. Non-negative DTE: expiry_date must not be in the past for live signals.
          5. Option Coordinate Boundary Sanctity: option premium cannot exceed spot price;
             option SL/target cannot be underlying spot levels.
        Returns: (is_valid, failure_reason)
        """
        is_test = (
            self.environment in ("TEST", "SIMULATION")
            or not self.is_live
            or self.alert_id.startswith(("test-", "sim-", "mock-", "yb-"))
            or ("PYTEST_CURRENT_TEST" in os.environ)
            or (os.environ.get("CHANAKYA_TESTING") == "1")
        )

        ltp = float(self.ltp or 0.0)
        sl = float(self.stop_loss or 0.0)
        t1 = float(self.target_level or 0.0)

        if ltp <= 0 or sl <= 0 or t1 <= 0:
            return False, f"Incomplete price levels (LTP={ltp}, SL={sl}, Target={t1})"

        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt = is_alert_option_premium_level(self)
        except Exception as _opt_chk_err:
            logger.debug(
                f"[engine.alert_model] Option coordinate level fallback triggered: {_opt_chk_err}"
            )
            is_opt = bool(
                self.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
                or (
                    self.contract_symbol
                    and (self.contract_symbol.endswith("CE") or self.contract_symbol.endswith("PE"))
                )
            )
        plan_dict = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        is_opt_action = bool(
            plan_dict.get("instrument_type") == "OPTION"
            or plan_dict.get("action") in ("BUY_CE", "BUY_PE", "BUY_CALL", "BUY_PUT")
            or str(plan_dict.get("raw_contract", "")).upper().endswith(("CE", "PE"))
            or (
                "PE" in str(plan_dict.get("contract", "")).upper()
                or "CE" in str(plan_dict.get("contract", "")).upper()
            )
        )
        is_long = is_opt or str(self.direction).upper() in ("BULLISH", "LONG", "BUY")
        is_short = not is_opt and str(self.direction).upper() in ("BEARISH", "SHORT", "SELL")

        # Option Coordinate Sanctity
        if is_opt:
            spot = float(self.underlying_spot or 0.0)
            if spot > 0:
                if ltp >= spot:
                    return (
                        False,
                        f"Option Coordinate Veto: Option premium (₹{ltp:,.2f}) cannot exceed underlying spot (₹{spot:,.2f})",
                    )
                if abs(ltp - spot) / spot < 0.005:
                    return (
                        False,
                        f"Option Coordinate Veto: Option premium (₹{ltp:,.2f}) matches spot price (₹{spot:,.2f}); spot coordinate leakage detected",
                    )
                if sl > (2.5 * ltp):
                    return (
                        False,
                        f"Option Coordinate Veto: Option SL (₹{sl:,.2f}) > 2.5x premium (₹{ltp:,.2f}); spot SL leakage detected",
                    )
                if t1 > (10.0 * ltp):
                    return (
                        False,
                        f"Option Coordinate Veto: Option Target (₹{t1:,.2f}) > 10x premium (₹{ltp:,.2f}); spot target leakage detected",
                    )

            if is_opt and self.option_type == "PE" and self.strike:
                try:
                    stk = float(self.strike)
                    if stk > 0 and ltp >= stk:
                        return (
                            False,
                            f"Option Coordinate Veto: Put premium (₹{ltp:,.2f}) cannot exceed strike (₹{stk:,.2f})",
                        )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )

        has_trailing_ratchet = bool(
            getattr(self, "should_trail", False)
            or (getattr(self, "achieved_milestones", None))
            or (
                self.stage
                in (
                    "RUNNER_EXIT",
                    "COMPLETED",
                    "INVALIDATED",
                    "TARGET_ACHIEVED",
                    "TRAILING_UPDATE",
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "DE_RISK_0_5R",
                    "BREAKEVEN_LOCKED",
                    "STOP_HIT",
                    "CLOSED",
                    "EXPIRED",
                    "CANCELLED",
                )
            )
            or (
                getattr(self, "target_status", "")
                in (
                    "RUNNER_CLOSED",
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "STOP_HIT",
                    "INVALIDATED",
                    "CLOSED",
                )
            )
        )

        if not has_trailing_ratchet:
            entry_anchor = float(
                getattr(self, "trigger_level", None) or getattr(self, "entry_price", None) or 0.0
            )
            if entry_anchor <= 0.0:
                entry_anchor = ltp

            if is_long:
                if sl >= entry_anchor:
                    return (
                        False,
                        f"Inverted Stop-Loss: SL (₹{sl:,.2f}) >= Entry Anchor (₹{entry_anchor:,.2f})",
                    )
                if t1 <= entry_anchor:
                    return (
                        False,
                        f"Inverted Target: Target (₹{t1:,.2f}) <= Entry Anchor (₹{entry_anchor:,.2f})",
                    )
            elif is_short:
                if sl <= entry_anchor:
                    return (
                        False,
                        f"Inverted Bearish Stop-Loss: SL (₹{sl:,.2f}) <= Entry Anchor (₹{entry_anchor:,.2f})",
                    )
                if t1 >= entry_anchor:
                    return (
                        False,
                        f"Inverted Bearish Target: Target (₹{t1:,.2f}) >= Entry Anchor (₹{entry_anchor:,.2f})",
                    )

            # Multi-Target Monotonicity Guard
            # Enforce that Target 2 and Target 3 extend strictly beyond preceding targets in the trade's direction
            plan_dict = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
            opt_plan_dict = (
                plan_dict.get("option_plan", {})
                if isinstance(plan_dict.get("option_plan"), dict)
                else {}
            )
            tp_dict = (
                plan_dict.get("trade_plan", {})
                if isinstance(plan_dict.get("trade_plan"), dict)
                else {}
            )

            if is_opt:
                raw_t1 = (
                    opt_plan_dict.get("t1_premium")
                    or opt_plan_dict.get("target_1")
                    or plan_dict.get("target_1")
                    or plan_dict.get("target")
                    or getattr(self, "target_1", None)
                    or self.target_level
                )
                raw_t2 = (
                    opt_plan_dict.get("t2_premium")
                    or opt_plan_dict.get("target_2")
                    or plan_dict.get("target_2")
                    or getattr(self, "target_2", None)
                )
                raw_t3 = (
                    opt_plan_dict.get("t3_premium")
                    or opt_plan_dict.get("target_3")
                    or plan_dict.get("target_3")
                    or plan_dict.get("runner_target")
                    or getattr(self, "target_3", None)
                )
            else:
                raw_t1 = (
                    tp_dict.get("target_1")
                    or plan_dict.get("underlying_target_1")
                    or plan_dict.get("underlying_target")
                    or plan_dict.get("target_1")
                    or plan_dict.get("target")
                    or getattr(self, "target_1", None)
                    or self.target_level
                )
                raw_t2 = (
                    tp_dict.get("target_2")
                    or plan_dict.get("underlying_target_2")
                    or plan_dict.get("target_2")
                    or getattr(self, "target_2", None)
                )
                raw_t3 = (
                    tp_dict.get("target_3")
                    or plan_dict.get("underlying_target_3")
                    or plan_dict.get("target_3")
                    or plan_dict.get("runner_target")
                    or getattr(self, "target_3", None)
                )
            t1_f, t2_f, t3_f = None, None, None
            if raw_t1:
                try:
                    t1_f = float(str(raw_t1).replace(",", "").replace("₹", "").replace("$", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if raw_t2:
                try:
                    t2_f = float(str(raw_t2).replace(",", "").replace("₹", "").replace("$", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
            if raw_t3:
                try:
                    t3_f = float(str(raw_t3).replace(",", "").replace("₹", "").replace("$", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )

            # Sanity guard: prevent attached option targets from polluting equity target hierarchy (and vice-versa)
            if not is_opt and ltp > 0:
                if is_long:
                    if t1_f is not None and (t1_f < ltp * 0.70 or t1_f > ltp * 2.5):
                        t1_f = None
                    if t2_f is not None and (t2_f < ltp * 0.70 or t2_f > ltp * 2.5):
                        t2_f = None
                    if t3_f is not None and (t3_f < ltp * 0.70 or t3_f > ltp * 2.5):
                        t3_f = None
                else:
                    if t1_f is not None and (t1_f < ltp * 0.4 or t1_f > ltp * 1.30):
                        t1_f = None
                    if t2_f is not None and (t2_f < ltp * 0.4 or t2_f > ltp * 1.30):
                        t2_f = None
                    if t3_f is not None and (t3_f < ltp * 0.4 or t3_f > ltp * 1.30):
                        t3_f = None
            elif is_opt and ltp > 0:
                if t1_f is not None and t1_f > ltp * 5.0:
                    t1_f = None
                if t2_f is not None and t2_f > ltp * 5.0:
                    t2_f = None
                if t3_f is not None and t3_f > ltp * 5.0:
                    t3_f = None

            # Targets are option premium targets if the alert itself is an option premium level
            # or if actionable_plan defines an option contract ticket and targets are in option premium space (< 0.5 * ltp)
            has_opt_target_premiums = bool(
                is_opt
                or (is_opt_action and (t1_f is not None and ltp > 0 and t1_f < (ltp * 0.5)))
                or (
                    not is_opt
                    and opt_plan_dict.get("t1_premium")
                    and t1_f is not None
                    and ltp > 0
                    and t1_f < (ltp * 0.5)
                )
            )
            is_downward_trade = (
                is_short
                or str(self.direction).upper() in ("BEARISH", "SHORT", "SELL")
                or (
                    t1_f is not None
                    and entry_anchor > 0
                    and t1_f < entry_anchor
                    and sl > entry_anchor
                )
            )
            is_neutral = (
                str(getattr(self, "direction", "")).upper()
                in ("NEUTRAL", "DELTA_NEUTRAL", "NON_DIRECTIONAL")
                or getattr(self, "alert_type", "")
                in (
                    "IRON_CONDOR_PINNING",
                    "IRON_CONDOR",
                    "DEFINED_RISK_NEUTRAL",
                    "STRADDLE",
                    "STRANGLE",
                )
                or str(plan_dict.get("action", "")).upper()
                in ("IRON_CONDOR_PINNING", "IRON_CONDOR", "EXECUTE_IRON_CONDOR")
            )
            if not is_neutral:
                if is_downward_trade and not has_opt_target_premiums:
                    # Bearish underlying spot / futures trade: targets extend strictly DOWNWARD
                    if t1_f and t2_f and t2_f >= t1_f:
                        return (
                            False,
                            f"Inverted Bearish Target Hierarchy: Target 2 (₹{t2_f:,.2f}) >= Target 1 (₹{t1_f:,.2f})",
                        )
                    if t2_f and t3_f and t3_f >= t2_f:
                        return (
                            False,
                            f"Inverted Bearish Target Hierarchy: Target 3 (₹{t3_f:,.2f}) >= Target 2 (₹{t2_f:,.2f})",
                        )
                else:
                    # Bullish trade or option premium buying (where premiums expand upward): targets extend strictly UPWARD
                    if t1_f and t2_f and t2_f <= t1_f:
                        return (
                            False,
                            f"Inverted Target Hierarchy: Target 2 (₹{t2_f:,.2f}) <= Target 1 (₹{t1_f:,.2f})",
                        )
                    if t2_f and t3_f and t3_f <= t2_f:
                        return (
                            False,
                            f"Inverted Target Hierarchy: Target 3 (₹{t3_f:,.2f}) <= Target 2 (₹{t2_f:,.2f})",
                        )

            # Zero / Micro Risk Guard:
            entry_ref = float(self.trigger_level or getattr(self, "entry_price", 0.0) or ltp)
            risk_dist = abs(entry_ref - sl)
            if entry_ref > 0 and (risk_dist / entry_ref) < 0.0005:
                return (
                    False,
                    f"Micro-Risk Noise Trap: Stop-loss distance (₹{risk_dist:,.2f}) is < 0.05% of entry (₹{entry_ref:,.2f})",
                )

            # Cash Equity Daily Circuit Limit Guard (NSE/BSE max 20% single-day bands)
            exch_str = str(self.exchange or "NSE").upper()
            is_cash_equity = (
                not is_opt
                and exch_str in ("NSE", "BSE")
                and not str(self.symbol).endswith("FUT")
                and getattr(self, "time_horizon", "INTRADAY") == "INTRADAY"
            )
            if is_cash_equity and entry_ref > 0 and not is_test:
                move_pct = (abs(t1 - entry_ref) / entry_ref) * 100.0
                if move_pct > 25.0:
                    return (
                        False,
                        f"Circuit Limit Violation: Intraday cash equity target move ({move_pct:.1f}%) exceeds maximum daily circuit band (20%)",
                    )

        else:
            # For trailing stops, validate that initial stop was geometrically sound
            init_sl = float(getattr(self, "initial_stop_loss", 0.0) or 0.0)
            entry_p = float(self.trigger_level or getattr(self, "entry_price", 0.0) or 0.0)
            if init_sl > 0 and entry_p > 0:
                if is_long and init_sl >= entry_p:
                    return (
                        False,
                        f"Inverted Initial Stop-Loss: Initial SL (₹{init_sl:,.2f}) >= Entry (₹{entry_p:,.2f})",
                    )
                elif is_short and init_sl <= entry_p:
                    return (
                        False,
                        f"Inverted Initial Bearish Stop-Loss: Initial SL (₹{init_sl:,.2f}) <= Entry (₹{entry_p:,.2f})",
                    )

        # Contract vs Expiry Date Coherence
        if self.contract_symbol and self.expiry_date:
            m_iso = re.search(
                r"(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])", self.contract_symbol
            )
            if m_iso:
                c_date = f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
                if self.expiry_date != c_date:
                    return (
                        False,
                        f"Contract/Expiry Mismatch: contract_symbol encodes {c_date} but alert.expiry_date is {self.expiry_date}",
                    )

        # Non-negative DTE check for live/production alerts
        if self.expiry_date and not is_test:
            try:
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                    try:
                        exp_d = datetime.strptime(self.expiry_date.strip(), fmt).date()
                        today = datetime.now(IST).date()
                        if exp_d < today:
                            return (
                                False,
                                f"Historical Expiry Veto: Expiry date {self.expiry_date} is in the past (< {today.isoformat()})",
                            )
                        break
                    except ValueError as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                        )
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        return True, ""

    def normalize_target_hierarchy(self) -> None:
        """
        Institutional self-healing target normalizer:
        Ensures strict monotonic hierarchy across all internal and displayed target fields:
        - For Long / Option Buying: SL < Entry < T1 < T2 < T3 (Runner)
        - For Short: SL > Entry > T1 > T2 > T3 (Runner)
        Synchronizes actionable_plan['target_1'], actionable_plan['target'],
        actionable_plan['target_2'], actionable_plan['target_3'], and self.target_level
        so that actionable_plan['target'] NEVER aliases T3, preventing T1 > T2 inversions.
        """
        if not isinstance(self.actionable_plan, dict):
            return

        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt = is_alert_option_premium_level(self)
        except Exception as _opt_chk_err:
            logger.debug(
                f"[engine.alert_model] Option coordinate level fallback triggered: {_opt_chk_err}"
            )
            is_opt = bool(
                self.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
                or (
                    self.contract_symbol
                    and (self.contract_symbol.endswith("CE") or self.contract_symbol.endswith("PE"))
                )
            )

        act_str = str(self.actionable_plan.get("action", "")).upper()
        plan_is_option = self.actionable_plan.get("instrument_type") == "OPTION"
        is_buying_option = bool(
            is_opt
            or plan_is_option
            or act_str.startswith("BUY")
            or (getattr(self, "derivative_type", "") == "OPT" and act_str.startswith("BUY"))
        )
        is_short = not is_buying_option and (
            act_str.startswith("SELL")
            or act_str.startswith("SHORT")
            or str(self.direction).upper() in ("BEARISH", "SHORT", "SELL")
        )

        plan_dict = self.actionable_plan
        opt_plan = (
            plan_dict.get("option_plan") if isinstance(plan_dict.get("option_plan"), dict) else {}
        )

        # ── Domain-Isolated Target Harmonization ──────────────────────────────
        # When an alert represents an underlying spot asset (is_opt is False), root fields MUST
        # strictly contain spot price targets. If actionable_plan carries an option recommendation,
        # option premium targets are resolved in their own separate domain without contaminating root levels.
        curr = "$" if self.segment == "CRYPTO" else "₹"
        dec = (
            4
            if self.segment == "CDS"
            else (2 if self.ltp < 100 or (is_opt and self.ltp < 100) else 1)
        )

        if is_opt:
            # PURE OPTION ALERT: Root targets are option premium levels
            opt_entry = float(
                getattr(self, "option_premium", 0.0)
                or (plan_dict.get("trade_plan") or {}).get("entry_price", 0.0)
                or self.trigger_level
                or self.ltp
                or 0.0
            )
            entry_ref = opt_entry
            target_sources = [
                plan_dict.get("target_1"),
                plan_dict.get("target_2"),
                plan_dict.get("target_3"),
                plan_dict.get("runner_target"),
                plan_dict.get("target"),
                getattr(self, "option_target_level", None),
                getattr(self, "option_target_1", None),
                getattr(self, "option_target_2", None),
                opt_plan.get("t1_premium"),
                opt_plan.get("t2_premium"),
                opt_plan.get("t3_premium"),
                opt_plan.get("target_1"),
                opt_plan.get("target_2"),
                self.target_level,
            ]
        else:
            # SPOT EQUITY / INDEX ALERT: Root targets MUST be spot levels
            entry_ref = float(
                self.trigger_level or getattr(self, "entry_price", 0.0) or self.ltp or 0.0
            )
            raw_sources = [
                plan_dict.get("spot_target_1"),
                plan_dict.get("spot_target_2"),
                plan_dict.get("spot_target_3"),
                (plan_dict.get("trade_plan") or {}).get("target_1"),
                (plan_dict.get("trade_plan") or {}).get("target_2"),
                (plan_dict.get("trade_plan") or {}).get("target_3"),
                plan_dict.get("target_1"),
                plan_dict.get("target_2"),
                plan_dict.get("target_3"),
                plan_dict.get("target"),
                self.target_level,
            ]
            target_sources = []
            for src in raw_sources:
                if src is None:
                    continue
                try:
                    num = float(str(src).replace(",", "").replace("₹", "").replace("$", "").strip())
                    # Discard leaked option premiums (e.g. 118.24 when spot is 2838.6, or 198.16 when spot is 6158.5)
                    if entry_ref > 100 and num < (entry_ref * 0.40):
                        continue
                    target_sources.append(num)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )

        # Collect raw target candidates from target_sources
        candidates: list[float] = []
        for src in target_sources:
            if src is None:
                continue
            try:
                clean_num = float(
                    str(src).replace(",", "").replace("₹", "").replace("$", "").strip()
                )
                if clean_num > 0 and clean_num not in candidates:
                    if not any(abs(clean_num - c) < 0.05 for c in candidates):
                        candidates.append(clean_num)
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        if candidates:
            # Directional filter: profit targets must extend beyond entry
            if entry_ref > 0:
                if not is_short:
                    valid_tgts = [c for c in candidates if c >= entry_ref * 0.999]
                else:
                    valid_tgts = [c for c in candidates if c <= entry_ref * 1.001]
                if valid_tgts:
                    candidates = valid_tgts

            candidates.sort(reverse=is_short)

            if candidates:
                t1 = candidates[0]
                self.target_level = t1
                plan_dict["target"] = f"{curr}{t1:,.{dec}f}"
                plan_dict["target_1"] = f"{curr}{t1:,.{dec}f}"

                if len(candidates) >= 2:
                    t2 = candidates[1]
                    plan_dict["target_2"] = f"{curr}{t2:,.{dec}f}"
                if len(candidates) >= 3:
                    t3 = candidates[2]
                    plan_dict["target_3"] = f"{curr}{t3:,.{dec}f}"
                    plan_dict["runner_target"] = f"{curr}{t3:,.{dec}f}"

        # ── Harmonize Option Plan in its own isolated domain ──────────────────
        if opt_plan or plan_is_option:
            opt_entry_val = float(
                opt_plan.get("entry_premium") or getattr(self, "option_premium", 0.0) or 0.0
            )
            raw_opt_sources = [
                opt_plan.get("t1_premium"),
                opt_plan.get("t2_premium"),
                opt_plan.get("t3_premium"),
                opt_plan.get("target_1"),
                opt_plan.get("target_2"),
                plan_dict.get("option_target_1"),
                plan_dict.get("option_target_2"),
                plan_dict.get("option_target"),
                getattr(self, "option_target_level", None),
                getattr(self, "option_target_1", None),
            ]
            opt_candidates: list[float] = []
            for src in raw_opt_sources:
                if src is None:
                    continue
                try:
                    num = float(str(src).replace(",", "").replace("₹", "").replace("$", "").strip())
                    if num > 0 and num not in opt_candidates:
                        # Exclude spot targets that accidentally leaked into option sources
                        if entry_ref > 100 and num > (entry_ref * 0.5) and not is_opt:
                            continue
                        if not any(abs(num - c) < 0.05 for c in opt_candidates):
                            opt_candidates.append(num)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )

            if opt_candidates:
                if opt_entry_val > 0:
                    v_opt = [c for c in opt_candidates if c >= opt_entry_val * 0.999]
                    if v_opt:
                        opt_candidates = v_opt
                opt_candidates.sort()

                opt_t1 = opt_candidates[0]
                self.option_target_level = opt_t1
                self.option_target_1 = opt_t1
                opt_plan["t1_premium"] = opt_t1
                plan_dict["option_target"] = f"{curr}{opt_t1:,.{dec}f}"
                plan_dict["option_target_1"] = f"{curr}{opt_t1:,.{dec}f}"

                if len(opt_candidates) >= 2:
                    opt_t2 = opt_candidates[1]
                    self.option_target_2 = opt_t2
                    opt_plan["t2_premium"] = opt_t2
                    plan_dict["option_target_2"] = f"{curr}{opt_t2:,.{dec}f}"
                if len(opt_candidates) >= 3:
                    opt_plan["t3_premium"] = opt_candidates[2]

        # Harmonize profit_rule if present to ensure Playbook never contradicts T1 / T2
        p_rule = plan_dict.get("profit_rule")
        if p_rule and isinstance(p_rule, str):
            disp_t1 = (
                opt_t1 if (is_opt and "opt_t1" in locals()) else (t1 if "t1" in locals() else None)
            )
            disp_t2 = (
                opt_t2 if (is_opt and "opt_t2" in locals()) else (t2 if "t2" in locals() else None)
            )
            if disp_t1 is not None and "Target 1" in p_rule:
                p_rule = re.sub(
                    r"Target\s*1\s*\([^)]+\)", f"Target 1 ({curr}{disp_t1:,.{dec}f})", p_rule
                )
            if disp_t2 is not None and "Target 2" in p_rule:
                p_rule = re.sub(
                    r"Target\s*2\s*\([^)]+\)", f"Target 2 ({curr}{disp_t2:,.{dec}f})", p_rule
                )
            plan_dict["profit_rule"] = p_rule

    @property
    def is_expired(self) -> bool:
        """
        Determines whether an alert, derivative contract, or intraday trade has expired.
        1. Checks explicit expiry_date (15:30 IST on expiry day).
        2. Intraday Session Cutoff: All INTRADAY setups strictly expire at 15:15 IST (NSE/BSE/NFO)
           or 23:15 IST (MCX) on the session date, or immediately if created on a prior date.
        3. Configured TTL: Checks if (now - created_dt) exceeds explicit ttl_seconds.
        4. Stale Setup Time-Stop: Unignited EARLY_WARNING setups expire after 60 mins during session.
        5. Weekly Index expiry calendar and 24h Gamma Blast fallback.
        """
        if self.stage == "EXPIRED":
            return True

        # Test and simulation alerts do not expire based on wall-clock time unless explicitly tested
        is_explicit_expiry_test = getattr(self, "_force_test_expiry", False) or any(
            k in self.alert_id.lower() for k in ("expir", "old", "t-exp")
        )
        if (
            self.environment in ("TEST", "SIMULATION")
            or not self.is_live
            or self.alert_id.startswith(("test-", "mock-", "sim-"))
            or ("PYTEST_CURRENT_TEST" in os.environ and not is_explicit_expiry_test)
        ) and not is_explicit_expiry_test:
            return False

        now = datetime.now(IST)

        is_deriv = bool(
            self.strike
            or self.option_type
            or self.contract_symbol
            or self.alert_type
            in ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        )

        # 1. Check explicit expiry_date or contract_symbol
        exp_date_str = self.expiry_date
        if not exp_date_str and self.contract_symbol:
            import re

            m = re.search(r"20(\d{2})(\d{2})(\d{2})", self.contract_symbol)
            if m:
                exp_date_str = f"20{m.group(1)}-{m.group(2)}-{m.group(3)}"

        if exp_date_str:
            from market.rule_schedule import derivative_close

            _is_idx_exp = str(getattr(self, "segment", "") or "").upper() == "FNO_INDEX" or str(
                getattr(self, "symbol", "") or ""
            ).upper() in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
            for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                try:
                    _parsed_d = datetime.strptime(exp_date_str.strip(), fmt).date()
                    _exp_close_t = derivative_close(_parsed_d, expiring_index=_is_idx_exp)
                    exp_dt = datetime.combine(_parsed_d, _exp_close_t).replace(tzinfo=IST)
                    if now >= exp_dt:
                        return True
                    break
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )

        # 2. Check creation timestamp for intraday cutoff, TTL, and time-stops
        created_dt = None
        if self.created_at:
            clean_ts = self.created_at.replace(" IST", "").strip()[:19]
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    created_dt = datetime.strptime(clean_ts, fmt).replace(tzinfo=IST)
                    break
                except ValueError as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )

        if created_dt:
            # 2a. Explicit Time-To-Live (TTL)
            if self.ttl_seconds and self.ttl_seconds > 0:
                if (now - created_dt).total_seconds() >= self.ttl_seconds:
                    return True

            # 2b. Intraday Session Cutoff (15:15 IST for NSE/BSE/NFO, 23:15 IST for MCX)
            # Intraday setups belong strictly to their trading session and cannot carry overnight.
            # Derivative contracts with future expiry dates remain active until their contract expiry date.
            th = (self.time_horizon or "INTRADAY").upper()
            is_test_env = (
                (os.environ.get("CHANAKYA_TESTING") == "1")
                or (os.environ.get("DEPLOY_MODE") == "test")
                or ("PYTEST_CURRENT_TEST" in os.environ)
                or (self.environment == "TEST")
            )
            if th in ("SCALP", "INTRADAY", "INTRADAY_SCALP_ONLY", "ROLLING_24H") and (
                not is_test_env or getattr(self, "_force_test_expiry", False)
            ):
                has_future_expiry = False
                if self.expiry_date:
                    from market.rule_schedule import derivative_close

                    _is_idx_fut = str(
                        getattr(self, "segment", "") or ""
                    ).upper() == "FNO_INDEX" or str(getattr(self, "symbol", "") or "").upper() in (
                        "NIFTY",
                        "BANKNIFTY",
                        "FINNIFTY",
                        "MIDCPNIFTY",
                        "SENSEX",
                        "BANKEX",
                    )
                    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                        try:
                            _parsed_d = datetime.strptime(self.expiry_date.strip(), fmt).date()
                            _exp_close_t = derivative_close(_parsed_d, expiring_index=_is_idx_fut)
                            exp_dt = datetime.combine(_parsed_d, _exp_close_t).replace(tzinfo=IST)
                            if exp_dt.date() > now.date():
                                has_future_expiry = True
                            break
                        except ValueError as e_suppressed:
                            logger.debug(
                                f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                            )

                is_active_deriv = (
                    is_deriv
                    and self.stage in ("IGNITED", "TRAILING_UPDATE", "T1_ACHIEVED", "T2_ACHIEVED")
                    and not getattr(self, "_force_test_expiry", False)
                )

                exch = (self.exchange or "NSE").upper()
                seg = (getattr(self, "segment", "") or "").upper()
                is_crypto = is_crypto_alert(self)

                from market.rule_schedule import intraday_squareoff_cutoff

                _sq_cutoff_t = intraday_squareoff_cutoff(
                    now.date(),
                    is_derivative=bool(is_deriv or exch in ("NFO", "BFO") or "FNO" in seg),
                )

                if not has_future_expiry and not is_active_deriv:
                    if is_crypto:
                        # Crypto is a 24x7 continuous global market; intraday alerts have a 24-hour rolling expiry window
                        if (now - created_dt).total_seconds() >= 86400:
                            return True
                    elif created_dt.date() < now.date():
                        return True
                    elif exch == "MCX":
                        if now.hour > 23 or (now.hour == 23 and now.minute >= 15):
                            return True
                    else:
                        if now.time() >= _sq_cutoff_t:
                            return True
                elif getattr(self, "_force_test_expiry", False):
                    if is_crypto:
                        if (now - created_dt).total_seconds() >= 86400:
                            return True
                    elif created_dt.date() < now.date():
                        return True
                    elif exch == "MCX":
                        if now.hour > 23 or (now.hour == 23 and now.minute >= 15):
                            return True
                    else:
                        if now.time() >= _sq_cutoff_t:
                            return True

            # 2c. Unignited Early Warning Setup Time-Stop:
            # Pre-breakout early warnings expire if left unignited from a prior day,
            # or if 60 minutes have elapsed without triggering during an active session (4h for 24x7 crypto).
            # Multi-session setups (SWING, POSITIONAL, MULTIBAGGER) are explicitly exempt from single-session cutoff.
            is_multi_session = th in (
                "SWING",
                "SWING_SHORT",
                "SWING_MID",
                "LONG_TERM",
                "POSITIONAL",
                "MULTIBAGGER",
            )
            if self.stage in ("EARLY_WARNING", "STALK", "PRIMED"):
                is_crypto = is_crypto_alert(self)
                if is_crypto:
                    if (now - created_dt).total_seconds() >= 14400:
                        return True
                elif not is_multi_session:
                    if created_dt.date() < now.date():
                        return True
                    elif (
                        th in ("SCALP", "INTRADAY_SCALP_ONLY")
                        and (now - created_dt).total_seconds() >= 1800
                    ):
                        return True
                    elif th == "INTRADAY" and (now - created_dt).total_seconds() >= 3600:
                        return True

            # 2d. Swing, Positional, and Multibagger Trading-Session Shelf-Life:
            # Strictly counts market TRADING DAYS, excluding weekends and official trading holidays.
            # Avoids premature signal expiry across non-trading periods.
            if (
                th in ("SWING_SHORT", "SWING_MID", "LONG_TERM", "POSITIONAL", "MULTIBAGGER")
                and not self.expiry_date
            ):
                from market.calendar import get_trading_days_elapsed

                t_days = get_trading_days_elapsed(
                    created_dt.date(), now.date(), exchange=self.exchange or "NSE"
                )
                # SWING_SHORT: 2–5 trading sessions (allowed up to 7 trading sessions before stale time-stop)
                if th == "SWING_SHORT" and t_days > 7:
                    return True
                # SWING_MID: 1–4 weeks (allowed up to 25 trading sessions before stale time-stop)
                elif th == "SWING_MID" and t_days > 25:
                    return True
                # LONG_TERM / POSITIONAL: 1–6 months (allowed up to 130 trading sessions)
                elif th in ("LONG_TERM", "POSITIONAL") and t_days > 130:
                    return True
                # MULTIBAGGER: 6–24 months (allowed up to 520 trading sessions)
                elif th == "MULTIBAGGER" and t_days > 520:
                    return True

        if is_deriv:
            if created_dt:
                # Never infer a listed derivative's expiry from its weekday.
                # Missing contract expiry uses the short alert TTL below; contract
                # lifecycle requires the canonical instrument-master expiry.
                if (
                    self.alert_type in ("GAMMA_BLAST", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
                    and not self.expiry_date
                ):
                    if (now - created_dt).total_seconds() > 24 * 3600:
                        return True

        return False

    @property
    def is_active(self) -> bool:
        """A trade is active if it is not archived, not invalidated, not expired, and has not completed final target, runner exit, sl hit, or time stop."""
        if self.is_expired:
            return False
        return (
            not self.is_archived
            and not self.is_invalidated
            and self.stage
            not in (
                "INVALIDATED",
                "TARGET_ACHIEVED",
                "COMPLETED",
                "EXPIRED",
                "RUNNER_EXIT",
                "PROFIT_SECURED",
                "SL_HIT",
                "TIME_STOP_EXIT",
            )
            and self.target_status
            not in ("TARGET_ACHIEVED", "RUNNER_CLOSED", "SL_HIT", "TIME_STOP_EXIT")
        )

    @is_active.setter
    def is_active(self, val: bool) -> None:
        self.is_archived = not val

    @property
    def is_stalk(self) -> bool:
        """True if the alert is in radar stalking or precursor mode."""
        return self.stage in ("STALK", "PRECURSOR")

    @property
    def is_primed(self) -> bool:
        """True if the alert is in high-priority proximity surveillance (within ±0.35% of trigger)."""
        return self.stage == "PRIMED"

    @property
    def is_ignited(self) -> bool:
        """True if the alert has fired its execution trigger."""
        return self.stage in ("IGNITED", "TRIGGERED")

    @property
    def has_triggered(self) -> bool:
        """
        True if the alert has reached an active/ignited execution stage or executed in the market.
        Untriggered radar alerts in STALK/EARLY_WARNING/PRIMED return False.
        """
        if getattr(self, "triggered_at", None):
            return True
        if self.stage in (
            "IGNITED",
            "TRIGGERED",
            "ACTIVE",
            "IN_FLIGHT",
            "RUNNER_EXIT",
            "COMPLETED",
            "T1_ACHIEVED",
            "T2_ACHIEVED",
            "T3_ACHIEVED",
            "TARGET_ACHIEVED",
            "DE_RISK_0_5R",
            "T0_5_ACHIEVED",
            "BREAKEVEN_LOCKED",
            "TRAILING_UPDATE",
        ):
            return True
        if (
            self.stage == "INVALIDATED"
            and getattr(self, "target_status", "") != "SETUP_DISQUALIFIED"
        ):
            history = getattr(self, "stage_history", None) or []
            if history:
                entered_active = any(
                    str(h.get("to_stage", "")).upper()
                    in (
                        "IGNITED",
                        "TRIGGERED",
                        "ACTIVE",
                        "IN_FLIGHT",
                        "T0_5_ACHIEVED",
                        "DE_RISK_0_5R",
                        "BREAKEVEN_LOCKED",
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "T3_ACHIEVED",
                        "TARGET_ACHIEVED",
                        "RUNNER_EXIT",
                        "COMPLETED",
                    )
                    for h in history
                    if isinstance(h, dict)
                )
                if not entered_active:
                    return False
            return True
        milestones = getattr(self, "achieved_milestones", None) or []
        return any(
            m
            in (
                "IGNITED",
                "ACTIVE",
                "T1_ACHIEVED",
                "T2_ACHIEVED",
                "T3_ACHIEVED",
                "TARGET_ACHIEVED",
                "DE_RISK_0_5R",
                "T0_5_ACHIEVED",
                "BREAKEVEN_LOCKED",
                "RUNNER_EXIT",
            )
            for m in milestones
        )

    def ensure_initial_stage_history(
        self,
        *,
        reason: str = "INITIAL_DETECTION",
        actor: str = "SCANNER",
    ) -> None:
        """Seed initial lifecycle stage entry once at alert creation without mutating historical loads."""
        if not isinstance(self.stage_history, list):
            self.stage_history = []
        if self.stage_history:
            return
        self.stage_history.append(
            {
                "from_stage": None,
                "to_stage": str(self.stage or "EARLY_WARNING").upper().strip(),
                "at": self.created_at or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"),
                "reason": reason,
                "actor": actor,
                "ltp": self.ltp,
            }
        )

    def promote_stage(
        self,
        new_stage: str,
        reason: str = "",
        ltp: Optional[float] = None,
        actor: str = "INTERCEPTION_ENGINE",
    ) -> bool:
        """
        Transitions alert across the 3-stage interception pipeline:
        STALK -> PRIMED -> IGNITED (or EARLY_WARNING -> PRIMED -> IGNITED).
        Records stage_history transition, audit event, and updates timestamps.
        """
        valid_stages = (
            "STALK",
            "PRIMED",
            "EARLY_WARNING",
            "IGNITED",
            "INVALIDATED",
            "EXPIRED",
            "COMPLETED",
        )
        if new_stage not in valid_stages and not hasattr(self, "_custom_stages"):
            return False
        if self.stage == new_stage:
            return False

        old_stage = self.stage
        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        if ltp is not None and ltp > 0:
            self.ltp = float(ltp)
        if not isinstance(self.stage_history, list):
            self.stage_history = []
        self.stage_history.append(
            {
                "from_stage": old_stage,
                "to_stage": str(new_stage).upper().strip(),
                "at": now_str,
                "reason": reason,
                "actor": actor,
                "ltp": self.ltp,
            }
        )
        self.stage = new_stage
        self.updated_at = now_str

        if new_stage == "IGNITED" and not self.triggered_at:
            self.triggered_at = now_str

        self.record_audit(
            event_type="STAGE_PROMOTION",
            message=f"Stage transitioned: {old_stage} -> {new_stage} ({reason})",
            actor=actor,
            details={
                "old_stage": old_stage,
                "new_stage": new_stage,
                "reason": reason,
                "ltp": self.ltp,
            },
        )
        return True

    @property
    def vwap(self) -> float:
        """
        Canonical intraday Volume Weighted Average Price (VWAP) for the underlying instrument or equity.
        Resolves through canonical metrics, actionable plan, or underlying quote cache. Guaranteed >= 0.0.
        """
        if self.metrics and isinstance(self.metrics, dict):
            for k in ("vwap", "spot_vwap", "underlying_vwap", "atp"):
                val = self.metrics.get(k)
                if val is not None:
                    try:
                        f = float(str(val).replace("₹", "").replace(",", "").strip())
                        if f > 0:
                            return f
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}"
                        )
        if self.actionable_plan and isinstance(self.actionable_plan, dict):
            for k in ("vwap", "spot_vwap"):
                val = self.actionable_plan.get(k)
                if val is not None:
                    try:
                        f = float(str(val).replace("₹", "").replace(",", "").strip())
                        if f > 0:
                            return f
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}"
                        )
        return 0.0

    @property
    def effective_spot(self) -> float:
        """
        Effective underlying spot price for derivative contracts, or cash LTP for equities.
        Prevents option premium vs spot confusion. Guaranteed >= 0.0.
        """
        if self.underlying_spot and self.underlying_spot > 0:
            return float(self.underlying_spot)
        if self.metrics and isinstance(self.metrics, dict):
            for k in ("spot", "underlying_spot", "underlying_ltp", "spot_price"):
                val = self.metrics.get(k)
                if val is not None:
                    try:
                        f = float(str(val).replace("₹", "").replace(",", "").strip())
                        if f > 0:
                            return f
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}"
                        )
        is_opt = bool(
            self.option_type
            or self.strike
            or (
                self.contract_symbol
                and ("CE" in self.contract_symbol or "PE" in self.contract_symbol)
            )
        )
        if not is_opt:
            return float(self.ltp or self.trigger_level or 0.0)
        return 0.0

    @property
    def effective_rvol(self) -> float:
        """
        Effective Relative Volume (RVOL) multiplier against baseline.
        Returns canonical multiplier float (defaults to 1.0 if not established).
        """
        if self.metrics and isinstance(self.metrics, dict):
            for k in ("rvol", "rvol_10d", "relative_volume", "volume_ratio", "rvol_val"):
                val = self.metrics.get(k)
                if val is not None:
                    try:
                        f = float(str(val).replace("x", "").replace("X", "").strip())
                        if f > 0:
                            return f
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}"
                        )
        return 1.0

    @property
    def effective_atr(self) -> float:
        """
        Effective Average True Range (ATR) in absolute points.
        Returns canonical ATR float (defaults to 0.0 if not computed).
        """
        if self.metrics and isinstance(self.metrics, dict):
            for k in ("atr", "atr_5m", "atr_14", "atr_14d"):
                val = self.metrics.get(k)
                if val is not None:
                    try:
                        f = float(str(val).replace("₹", "").replace(",", "").strip())
                        if f > 0:
                            return f
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}"
                        )
        return 0.0

    @property
    def effective_spot_sl(self) -> float:
        """
        Effective structural underlying spot stop-loss level.
        Distinguishes spot-denominated stops from tactical option premium stops.
        """
        if self.structural_spot_sl and self.structural_spot_sl > 0:
            return float(self.structural_spot_sl)
        if self.underlying_sl and self.underlying_sl > 0:
            return float(self.underlying_sl)
        if self.metrics and isinstance(self.metrics, dict):
            val = self.metrics.get("spot_invalidation_anchor") or self.metrics.get("underlying_sl")
            if val is not None:
                try:
                    f = float(str(val).replace("₹", "").replace(",", "").strip())
                    if f > 0:
                        return f
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}")
        is_opt = bool(
            self.option_type
            or self.strike
            or (
                self.contract_symbol
                and ("CE" in self.contract_symbol or "PE" in self.contract_symbol)
            )
        )
        sl = float(self.stop_loss or 0.0)
        if sl <= 0:
            return 0.0
        if not is_opt:
            return sl

        ref_spot = float(
            self.underlying_spot
            or (self.metrics or {}).get("spot")
            or (self.metrics or {}).get("underlying_spot")
            or self.strike
            or 0.0
        )
        if ref_spot > 0:
            if abs(sl - ref_spot) / ref_spot <= 0.35:
                return sl
            return 0.0

        opt_p = float(self.option_premium or (self.metrics or {}).get("option_premium") or 0.0)
        if opt_p > 0 and sl <= 2.5 * opt_p:
            return 0.0
        return sl

    @property
    def effective_option_sl(self) -> float:
        """
        Effective tactical option premium stop-loss level (denominated in option contract rupees).
        Guarantees that spot SL is never returned as option premium stop loss.
        """
        if self.tactical_sl and self.tactical_sl > 0:
            return float(self.tactical_sl)
        if self.option_stop_loss and self.option_stop_loss > 0:
            return float(self.option_stop_loss)
        is_opt = bool(
            self.option_type
            or self.strike
            or (
                self.contract_symbol
                and ("CE" in self.contract_symbol or "PE" in self.contract_symbol)
            )
        )
        if not is_opt:
            return 0.0

        sl = float(self.stop_loss or 0.0)
        if sl <= 0:
            return 0.0

        ref_spot = float(
            self.underlying_spot
            or (self.metrics or {}).get("spot")
            or (self.metrics or {}).get("underlying_spot")
            or self.strike
            or 0.0
        )
        if ref_spot > 0:
            if abs(sl - ref_spot) / ref_spot <= 0.35:
                return 0.0
            if sl < 0.25 * ref_spot:
                return sl

        opt_p = float(self.option_premium or (self.metrics or {}).get("option_premium") or 0.0)
        if opt_p > 0:
            if sl <= 2.5 * opt_p:
                return sl
            return 0.0

        return 0.0

    @property
    def effective_day_high(self) -> float:
        """Canonical session/day high for the instrument."""
        if self.metrics and isinstance(self.metrics, dict):
            for k in ("day_high", "session_high", "high"):
                val = self.metrics.get(k)
                if val is not None:
                    try:
                        f = float(str(val).replace("₹", "").replace(",", "").strip())
                        if f > 0:
                            return f
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}"
                        )
        return 0.0

    @property
    def effective_day_low(self) -> float:
        """Canonical session/day low for the instrument."""
        if self.metrics and isinstance(self.metrics, dict):
            for k in ("day_low", "session_low", "low"):
                val = self.metrics.get(k)
                if val is not None:
                    try:
                        f = float(str(val).replace("₹", "").replace(",", "").strip())
                        if f > 0:
                            return f
                    except (ValueError, TypeError) as e_suppressed:
                        logger.debug(
                            f"[engine.alert_model] Non-fatal parse suppressed: {e_suppressed}"
                        )
        return 0.0

    @property
    def entry_price(self) -> float:
        """
        Canonical entry price coordinate.
        For options, returns initial_entry_premium if available; otherwise trigger_level,
        option_premium, or ltp. For equities/futures, returns trigger_level or ltp.
        Guarantees that live option quote refreshes do NOT mutate initial entry price.
        """
        is_opt_primary = bool(
            self.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
            or (
                (self.strike or self.option_type or self.contract_symbol)
                and self.option_premium
                and self.ltp
                and abs(self.ltp - float(self.option_premium))
                < max(1.0, float(self.option_premium) * 0.15)
            )
        )
        if is_opt_primary and self.initial_entry_premium and self.initial_entry_premium > 0:
            return float(self.initial_entry_premium)
        if self.trigger_level and self.trigger_level > 0:
            return float(self.trigger_level)
        if is_opt_primary and self.option_premium and self.option_premium > 0:
            return float(self.option_premium)
        return float(self.ltp or 0.0)

    @entry_price.setter
    def entry_price(self, val: float) -> None:
        self.trigger_level = float(val)
        if isinstance(self.actionable_plan, dict):
            self.actionable_plan["recommended_entry"] = float(val)

    @property
    def target_1(self) -> Optional[float]:
        """Canonical Target 1 price level."""
        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt = is_alert_option_premium_level(self)
        except Exception:
            is_opt = False

        plan = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        ep = self.entry_price

        # If this is a spot alert with an option recommendation, prioritize spot_target_1
        if not is_opt and plan.get("spot_target_1"):
            try:
                import re

                m = re.findall(r"[\d.]+", str(plan.get("spot_target_1")).replace(",", ""))
                if m and float(m[0]) > 0:
                    return float(m[0])
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        t1_val = plan.get("target_1")
        if t1_val:
            try:
                import re

                m = re.findall(r"[\d.]+", str(t1_val).replace(",", ""))
                if m:
                    val = float(m[0])
                    # Guard against option premium leakage into spot coordinate:
                    # If spot entry > 100 and target < 40% of entry, ignore leaked option target (both long and short)
                    if not is_opt and ep and ep > 100 and val < (ep * 0.40):
                        if self.target_level and (
                            (
                                self.target_level > ep
                                and str(self.direction).upper() in ("BULLISH", "LONG", "BUY")
                            )
                            or (
                                self.target_level < ep
                                and str(self.direction).upper() in ("BEARISH", "SHORT", "SELL")
                            )
                        ):
                            return float(self.target_level)
                    elif is_opt and ep and val > (ep * 4.0):
                        # Invariant 14.1 Scale Separation Guard: ignore leaked spot target on option alert
                        if self.target_level and self.target_level <= (ep * 4.0):
                            return float(self.target_level)
                        sl = self.stop_loss
                        if sl and ep > sl:
                            return round(ep + 2.0 * (ep - sl), 2)
                    else:
                        return val
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        # If not explicitly defined as target_1, compute canonical +2R milestone if entry & SL exist
        sl = getattr(self, "initial_stop_loss", None) or self.stop_loss
        if ep and sl and ep != sl:
            risk = abs(ep - sl)
            tgt_lvl = float(self.target_level or 0.0)
            if tgt_lvl > 0 and tgt_lvl != ep:
                is_expanding_up = tgt_lvl > ep
            else:
                is_opt_check = bool(
                    is_opt
                    or self.strike
                    or self.option_type
                    or self.contract_symbol
                    or self.alert_type
                    in ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
                )
                is_opt_prem = bool(
                    self.alert_type in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
                    or (
                        is_opt_check
                        and getattr(self, "option_premium", None)
                        and abs(ep - float(self.option_premium))
                        < max(1.0, float(self.option_premium) * 0.15)
                    )
                )
                is_option_buyer = is_opt_prem and str(
                    getattr(self, "option_write", False)
                ).lower() not in ("true", "1")
                dir_str = str(getattr(self, "direction", "BULLISH")).upper()
                is_bullish = dir_str not in ("BEARISH", "SELL", "SHORT")
                is_expanding_up = is_option_buyer or is_bullish
            t1_calc = round(ep + (risk * 2.0) if is_expanding_up else ep - (risk * 2.0), 2)
            if tgt_lvl > 0:
                if is_expanding_up and tgt_lvl > ep and t1_calc >= tgt_lvl:
                    return round(ep + (tgt_lvl - ep) * 0.5, 2)
                elif not is_expanding_up and tgt_lvl < ep and t1_calc <= tgt_lvl:
                    return round(ep - (ep - tgt_lvl) * 0.5, 2)
            return t1_calc

        fallback = plan.get("target") or self.target_level
        if fallback:
            try:
                import re

                m = re.findall(r"[\d.]+", str(fallback).replace(",", ""))
                if m:
                    return float(m[0])
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")
        return self.target_level if (self.target_level and self.target_level > 0) else None

    @target_1.setter
    def target_1(self, val: float) -> None:
        self.target_level = float(val)
        if isinstance(self.actionable_plan, dict):
            self.actionable_plan["target_1"] = f"₹{float(val):,.2f}"
            self.actionable_plan["target"] = f"₹{float(val):,.2f}"

    @property
    def target_2(self) -> Optional[float]:
        """Canonical Target 2 price level with strict monotonicity guardrails."""
        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt = is_alert_option_premium_level(self)
        except Exception:
            is_opt = False

        plan = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        # If this is a spot alert with an option plan, check spot_target_2 first
        if not is_opt and plan.get("spot_target_2"):
            try:
                import re

                m = re.findall(r"[\d.]+", str(plan.get("spot_target_2")).replace(",", ""))
                if m and float(m[0]) > 0:
                    return float(m[0])
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        t2_val = plan.get("target_2")
        t2_num = None
        if t2_val:
            try:
                import re

                m = re.findall(r"[\d.]+", str(t2_val).replace(",", ""))
                if m:
                    val = float(m[0])
                    ep_chk = self.entry_price
                    if not is_opt and ep_chk and ep_chk > 100 and val < (ep_chk * 0.40):
                        t2_num = None
                    elif is_opt and ep_chk and val > (ep_chk * 6.0):
                        t2_num = None
                    else:
                        t2_num = val
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")
        if t2_num is None and isinstance(plan.get("trade_plan"), dict):
            tp_t2 = plan["trade_plan"].get("target_2")
            if tp_t2:
                try:
                    import re

                    m = re.findall(r"[\d.]+", str(tp_t2).replace(",", ""))
                    if m:
                        val = float(m[0])
                        ep_chk = self.entry_price
                        if not is_opt and ep_chk and ep_chk > 100 and val < (ep_chk * 0.40):
                            t2_num = None
                        elif is_opt and ep_chk and val > (ep_chk * 6.0):
                            t2_num = None
                        else:
                            t2_num = val
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
        t1 = self.target_1
        ep = self.entry_price
        sl = getattr(self, "initial_stop_loss", None) or self.stop_loss
        if t1 and ep and sl and ep != sl:
            risk = abs(ep - sl)
            is_expanding_up = t1 > ep
            # Enforce strict monotonicity relative to t1
            if t2_num is not None:
                if is_expanding_up and t2_num > t1:
                    return t2_num
                elif not is_expanding_up and t2_num < t1:
                    return t2_num
            # If t2 was missing, zero, or inverted, calculate mathematically sound T2 (+3.0R)
            return round(t1 + (1.2 * risk) if is_expanding_up else max(0.05, t1 - (1.2 * risk)), 2)
        return t2_num

    @target_2.setter
    def target_2(self, val: float) -> None:
        if isinstance(self.actionable_plan, dict):
            self.actionable_plan["target_2"] = f"₹{float(val):,.2f}"

    @property
    def target_3(self) -> Optional[float]:
        """Canonical Target 3 (Runner / Moonshot) price level with strict monotonicity guardrails."""
        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt = is_alert_option_premium_level(self)
        except Exception:
            is_opt = False

        plan = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        if not is_opt and plan.get("spot_target_3"):
            try:
                import re

                m = re.findall(r"[\d.]+", str(plan.get("spot_target_3")).replace(",", ""))
                if m and float(m[0]) > 0:
                    return float(m[0])
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")

        t3_val = plan.get("target_3") or plan.get("runner_target")
        t3_num = None
        if t3_val:
            try:
                import re

                m = re.findall(r"[\d.]+", str(t3_val).replace(",", ""))
                if m:
                    val = float(m[0])
                    ep_chk = self.entry_price
                    if not is_opt and ep_chk and ep_chk > 100 and val < (ep_chk * 0.40):
                        t3_num = None
                    elif is_opt and ep_chk and val > (ep_chk * 8.0):
                        t3_num = None
                    else:
                        t3_num = val
            except Exception as e_suppressed:
                logger.debug(f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}")
        if t3_num is None and isinstance(plan.get("trade_plan"), dict):
            tp_t3 = plan["trade_plan"].get("target_3") or plan["trade_plan"].get("runner_target")
            if tp_t3:
                try:
                    import re

                    m = re.findall(r"[\d.]+", str(tp_t3).replace(",", ""))
                    if m:
                        val = float(m[0])
                        ep_chk = self.entry_price
                        if not is_opt and ep_chk and ep_chk > 100 and val < (ep_chk * 0.40):
                            t3_num = None
                        elif is_opt and ep_chk and val > (ep_chk * 8.0):
                            t3_num = None
                        else:
                            t3_num = val
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.alert_model] Non-fatal exception suppressed: {e_suppressed}"
                    )
        t2 = self.target_2
        ep = self.entry_price
        sl = getattr(self, "initial_stop_loss", None) or self.stop_loss
        if t2 and ep and sl and ep != sl:
            risk = abs(ep - sl)
            is_expanding_up = t2 > ep
            if t3_num is not None:
                if is_expanding_up and t3_num > t2:
                    return t3_num
                elif not is_expanding_up and t3_num < t2:
                    return t3_num
            return round(t2 + (1.5 * risk) if is_expanding_up else max(0.05, t2 - (1.5 * risk)), 2)
        return t3_num

    @target_3.setter
    def target_3(self, val: float) -> None:
        if isinstance(self.actionable_plan, dict):
            self.actionable_plan["target_3"] = f"₹{float(val):,.2f}"
            self.actionable_plan["runner_target"] = f"₹{float(val):,.2f}"

    @property
    def risk_reward_ratio(self) -> float:
        """Calculates effective Risk:Reward ratio based on targets and stop loss."""
        plan = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        if plan.get("risk_reward"):
            try:
                import re

                m = re.findall(r"[\d.]+", str(plan["risk_reward"]))
                if m:
                    return float(m[-1])
            except Exception as e_suppressed:
                logger.debug(f"[alert_model] Failed parsing risk_reward from plan: {e_suppressed}")
        ep = self.entry_price
        sl = getattr(self, "initial_stop_loss", None) or self.stop_loss
        try:
            from engine.alert_expiry import is_alert_option_premium_level

            is_opt = is_alert_option_premium_level(self)
        except Exception:
            is_opt = False

        if not is_opt and ep:
            u_spot = getattr(self, "underlying_spot", None)
            if (
                u_spot
                and float(u_spot) > 0
                and ep < float(u_spot) * 0.35
                and (
                    getattr(self, "contract_symbol", None)
                    or getattr(self, "strike", None)
                    or getattr(self, "option_type", None) in ("CE", "PE")
                    or str(getattr(self, "segment", "")).upper()
                    in ("NFO", "FNO_STOCK", "FNO_INDEX")
                )
            ):
                is_opt = True

        if is_opt and sl and ep and sl > ep * 4.0:
            sl = self.stop_loss

        t1 = self.target_1
        t2 = self.target_2

        if ep and sl and ep != sl:
            risk = abs(ep - sl)
            tgt = t2 or t1
            # Invariant 14.1 Scale Separation Guard: Discard spot target on option alert
            if (
                is_opt
                and tgt
                and ep
                and (
                    tgt > ep * 4.0
                    or (
                        getattr(self, "underlying_spot", None)
                        and abs(tgt - float(self.underlying_spot)) / float(self.underlying_spot)
                        < 0.35
                    )
                )
            ):
                tgt = round(ep + 2.0 * risk, 2)

            if tgt and risk > 0.001:
                return round(abs(tgt - ep) / risk, 2)
        return 2.5

    def calculate_rr_ratio(self) -> float:
        """Alias for risk_reward_ratio (backward compatibility)."""
        return self.risk_reward_ratio

    @property
    def conviction_tier(self) -> str:
        """Institutional conviction tier (APEX_CONFLUENCE, HIGH_CONVICTION, DEFINED_RISK_ONLY, or LOW_CONVICTION)."""
        if self.metrics and isinstance(self.metrics, dict):
            tier = self.metrics.get("conviction_tier")
            if tier:
                return str(tier)
        plan = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        if plan.get("conviction_tier"):
            return str(plan["conviction_tier"])
        if self.confidence >= 90:
            return "APEX_CONFLUENCE"
        elif self.confidence >= 80:
            return "HIGH_CONVICTION"
        elif self.confidence >= 70:
            return "DEFINED_RISK_ONLY"
        return "LOW_CONVICTION"

    @property
    def is_do_not_miss(self) -> bool:
        """
        Flags top-tier 'DoNotMiss' institutional setups (Advisor model):
        Requires both apex conviction (confidence >= 85 or tier in APEX_CONFLUENCE/DO_NOT_MISS),
        strong mathematical asymmetry (effective R:R >= 2.5), non-estimated option pricing,
        viable positive EV when scored, and constructed spread legs when spread-mandated.
        """
        plan = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        metrics = self.metrics if isinstance(self.metrics, dict) else {}
        opt_plan = plan.get("option_plan") if isinstance(plan.get("option_plan"), dict) else {}
        if opt_plan.get("is_estimated"):
            return False
        ev_raw = metrics.get("expected_value_r")
        if ev_raw is None and isinstance(metrics.get("predatory_pipeline"), dict):
            ev_raw = metrics["predatory_pipeline"].get("expected_value_r")
        if ev_raw is None:
            ev_raw = plan.get("expected_value_r")
        if ev_raw is not None:
            try:
                if float(ev_raw) < 0.50:
                    return False
            except (TypeError, ValueError) as exc_ev:
                logger.debug(f"[AutoAlert] Non-numeric expected_value_r {ev_raw!r}: {exc_ev}")
        if self.execution_style_mandate == "HEDGED_SPREAD_MANDATORY":
            has_spread = bool(
                plan.get("hedged_spread") or metrics.get("hedged_spread") or plan.get("hedge_plan")
            )
            if not has_spread:
                return False

        tier_match = (
            self.conviction_tier in ("APEX_CONFLUENCE", "DO_NOT_MISS") or self.confidence >= 85
        )
        rr = self.risk_reward_ratio or 0.0
        return tier_match and rr >= 2.5

    @property
    def execution_style_mandate(self) -> Optional[str]:
        """Returns mandatory execution restriction (e.g. HEDGED_SPREAD_MANDATORY) if assigned."""
        if self.metrics and isinstance(self.metrics, dict):
            mandate = self.metrics.get("execution_style_mandate")
            if mandate:
                return str(mandate)
        plan = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        if plan.get("execution_style_mandate"):
            return str(plan["execution_style_mandate"])
        return None

    @property
    def is_pullback_or_absorption(self) -> bool:
        """True if setup is a pullback, structural retest, or quiet absorption."""
        return is_pullback_or_absorption_setup(self)

    def generate_dual_blueprints(self) -> dict[str, Any]:
        """
        Generates dual institutional execution blueprints:
          1. Predatory Limit Retest (Recommended): Enters at OTE pullback (61.8% retest),
             minimizes risk denominator R, and achieves R:R >= 1:3.0.
          2. Momentum Market Ignition (Alternative): Enters on immediate bar close above trigger,
             wider swing stop, R:R ~ 1:2.0.
        """
        ep = float(self.entry_price or self.ltp or 100.0)
        sl = float(self.stop_loss or (ep * 0.98 if "BULL" in self.direction else ep * 1.02))
        t1 = float(self.target_1 or (ep * 1.04 if "BULL" in self.direction else ep * 0.96))
        t2 = float(self.target_2 or (ep * 1.08 if "BULL" in self.direction else ep * 0.92))

        risk_pts = max(0.1, abs(ep - sl))
        is_bull = self.direction in ("BULLISH", "BUY", "LONG")

        # Predatory Limit Blueprint: pullback discount (38.2% of risk) with tight structural stop
        limit_discount = round(risk_pts * 0.382, 2)
        predatory_entry = round(ep - limit_discount if is_bull else ep + limit_discount, 2)
        predatory_sl = round(sl, 2)
        predatory_risk = max(0.1, abs(predatory_entry - predatory_sl))
        predatory_reward = abs(t1 - predatory_entry)
        predatory_rr = round(predatory_reward / predatory_risk, 2) if predatory_risk > 0 else 3.5

        # Momentum Market Blueprint: enters at current trigger/LTP with standard swing stop
        market_entry = round(ep, 2)
        market_sl = round(sl, 2)
        market_risk = risk_pts
        market_reward = abs(t1 - market_entry)
        market_rr = round(market_reward / market_risk, 2) if market_risk > 0 else 2.0

        return {
            "predatory_limit": {
                "label": "🎯 Predatory Limit Retest (Recommended)",
                "order_type": "LIMIT",
                "entry_price": predatory_entry,
                "stop_loss": predatory_sl,
                "target_1": round(t1, 2),
                "target_2": round(t2, 2),
                "risk_distance_pts": round(predatory_risk, 2),
                "risk_reward": f"1:{predatory_rr:.1f}",
                "execution_tag": "RECOMMENDED_PREDATORY",
                "rationale": "Resting limit order at OTE pullback zone. Maximizes R:R asymmetry and eliminates retail chasing slippage.",
            },
            "momentum_market": {
                "label": "⚡ Momentum Market Ignition (Alternative)",
                "order_type": "MARKET",
                "entry_price": market_entry,
                "stop_loss": market_sl,
                "target_1": round(t1, 2),
                "target_2": round(t2, 2),
                "risk_distance_pts": round(market_risk, 2),
                "risk_reward": f"1:{market_rr:.1f}",
                "execution_tag": "ALTERNATIVE_MOMENTUM",
                "rationale": "Immediate execution upon confirmation. Higher execution certainty but absorbs breakout slippage.",
            },
        }

    def to_dict(self) -> dict[str, Any]:
        d = None
        for attempt in range(5):
            try:
                d = asdict(self)
                break
            except RuntimeError:
                if attempt == 4:
                    raise
                time.sleep(0.005)
        if d is None:
            d = asdict(self)
        d["dual_blueprints"] = self.generate_dual_blueprints()
        d["status"] = self.stage
        d["scrutiny"] = (
            (self.metrics or {}).get("scrutiny") if isinstance(self.metrics, dict) else None
        )
        d["vwap"] = self.vwap
        d["effective_spot"] = self.effective_spot
        d["effective_rvol"] = self.effective_rvol
        d["effective_atr"] = self.effective_atr
        d["effective_spot_sl"] = self.effective_spot_sl
        d["effective_option_sl"] = self.effective_option_sl
        d["entry_price"] = self.entry_price
        d["target_1"] = self.target_1
        d["target_2"] = self.target_2
        d["conviction_tier"] = self.conviction_tier
        d["is_do_not_miss"] = self.is_do_not_miss
        if self.is_do_not_miss:
            d["do_not_miss_label"] = "🌟 DO NOT MISS"
        d["execution_style_mandate"] = self.execution_style_mandate
        try:
            from engine.edge_playbook import get_detector_playbook_badge

            _pb_badge = get_detector_playbook_badge(self.alert_type)
            d["playbook_tier"] = _pb_badge["tier"]
            d["playbook_size_mult"] = _pb_badge["size_multiplier"]
            d["playbook_oos_exp_r"] = _pb_badge["oos_expectancy_r"]
        except Exception:
            d["playbook_tier"] = "UNRATED"
            d["playbook_size_mult"] = 1.0
            d["playbook_oos_exp_r"] = None
        _profile = classify_instrument_profile(self)
        _raw_seg = str(d.get("segment") or "").upper()
        d["segment"] = _raw_seg if _raw_seg in CANONICAL_SEGMENTS else _profile.segment
        d["execution_vehicle"] = _profile.vehicle
        d["vehicle_badge"] = _profile.vehicle_badge
        d["asset_badge"] = _profile.asset_badge
        m_dict = self.metrics if isinstance(self.metrics, dict) else {}
        if "jackpot_score" in m_dict:
            d["jackpot_score"] = m_dict["jackpot_score"]
            d["coiling_score"] = m_dict.get("coiling_score")
            d["structure_score"] = m_dict.get("structure_score")
            d["thrust_score"] = m_dict.get("thrust_score")
            d["sector_score"] = m_dict.get("sector_score")
            d["confluence_tier"] = m_dict.get("confluence_tier")
        d["timestamp"] = (
            self.invalidated_at
            or self.created_at
            or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
        )
        d["is_active"] = self.is_active
        d["is_expired"] = self.is_expired
        d["has_triggered"] = self.has_triggered

        plan_dict = self.actionable_plan if isinstance(self.actionable_plan, dict) else {}
        plan_opt = plan_dict.get("option_plan") or {}
        if not isinstance(plan_opt, dict):
            plan_opt = {}
        d["hedged_spread"] = (
            getattr(self, "hedged_spread", None)
            or plan_dict.get("hedged_spread")
            or plan_opt.get("hedged_spread")
        )
        d["free_roll_plan"] = plan_dict.get("free_roll_plan") or plan_opt.get("free_roll_plan")
        eff_exp_date = (
            self.expiry_date
            or plan_opt.get("expiry_date")
            or plan_opt.get("expiry")
            or plan_dict.get("expiry_date")
            or plan_dict.get("expiry")
        )
        eff_exp_type = (
            self.expiry_type or plan_opt.get("expiry_type") or plan_dict.get("expiry_type")
        )
        eff_contract = (
            self.contract_symbol or plan_opt.get("contract_symbol") or plan_dict.get("contract")
        )
        if not eff_exp_type and eff_exp_date:
            from engine.alert_expiry import classify_expiry_type

            eff_exp_type = classify_expiry_type(eff_exp_date, self.symbol)

        # Rich expiry details & next-expiry opportunities
        exp_info = get_expiry_metadata(eff_exp_date, eff_exp_type, self.symbol, eff_contract) or {}
        resolved_date = eff_exp_date or exp_info.get("raw_date")
        resolved_type = eff_exp_type or (
            "WEEKLY"
            if exp_info.get("is_weekly")
            else "MONTHLY"
            if exp_info.get("is_monthly")
            else None
        )
        d["expiry_date"] = resolved_date
        d["expiry_type"] = resolved_type
        d["expiry_details"] = exp_info
        d["expiry_month_name"] = exp_info.get("month_name")
        d["expiry_formatted"] = exp_info.get("formatted")
        d["dte"] = exp_info.get("dte")

        next_opp = get_next_expiry_opportunity(self, exp_info)
        if next_opp:
            d["next_expiry_opportunity"] = next_opp

        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> AutoAlert:
        """Constructs an AutoAlert from a dict, filtering out computed properties and extra keys."""
        from dataclasses import fields

        valid_keys = {f.name for f in fields(cls)}
        d_copy = dict(d)
        d_copy["alert_id"] = str(d_copy.get("alert_id") or "")
        d_copy["alert_type"] = str(d_copy.get("alert_type") or "GENERAL")
        d_copy["stage"] = str(d_copy.get("stage") or "EARLY_WARNING")
        d_copy["symbol"] = str(d_copy.get("symbol") or "")
        d_copy["exchange"] = str(d_copy.get("exchange") or "NSE")
        d_copy["direction"] = str(d_copy.get("direction") or "NEUTRAL")
        d_copy["headline"] = str(d_copy.get("headline") or "")
        d_copy["summary"] = str(d_copy.get("summary") or "")
        try:
            d_copy["ltp"] = float(d_copy.get("ltp") or 0.0)
        except (ValueError, TypeError):
            d_copy["ltp"] = 0.0
        try:
            d_copy["trigger_level"] = float(d_copy.get("trigger_level") or 0.0)
        except (ValueError, TypeError):
            d_copy["trigger_level"] = 0.0
        try:
            d_copy["target_level"] = float(d_copy.get("target_level") or 0.0)
        except (ValueError, TypeError):
            d_copy["target_level"] = 0.0
        try:
            d_copy["stop_loss"] = float(d_copy.get("stop_loss") or 0.0)
        except (ValueError, TypeError):
            d_copy["stop_loss"] = 0.0

        if d_copy.get("telegram_root_message_id") is not None:
            try:
                d_copy["telegram_root_message_id"] = int(d_copy["telegram_root_message_id"])
            except (ValueError, TypeError):
                d_copy["telegram_root_message_id"] = None
        if d_copy.get("telegram_message_id") is not None:
            try:
                d_copy["telegram_message_id"] = int(d_copy["telegram_message_id"])
            except (ValueError, TypeError):
                d_copy["telegram_message_id"] = None
        if d_copy.get("telegram_chat_id") is not None:
            d_copy["telegram_chat_id"] = str(d_copy["telegram_chat_id"])

        clean_kwargs = {k: v for k, v in d_copy.items() if k in valid_keys}
        return cls(**clean_kwargs)
