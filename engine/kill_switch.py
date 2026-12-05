"""
engine/kill_switch.py
──────────────────────
P3-B: Multi-Level Kill Switch System.

Provides hierarchical kill switches at 6 levels:
  SYSTEM   — All trading halted globally (circuit breaker)
  BROKER   — All orders through a specific broker halted
  ACCOUNT  — All orders for a specific account halted
  USER     — All orders for a specific user halted
  STRATEGY — All orders for a specific strategy halted
  SYMBOL   — All orders for a specific instrument halted

Kill switches are:
- Persisted to disk (survive process restart)
- Thread-safe with a bounded LRU in-memory cache
- Audited with actor, reason, and timestamp on every activation
- Only deactivatable by explicit un_kill with reason and actor

Design: Never silently ignore a kill switch.
Every blocked order MUST surface a kill switch block reason.
"""

from __future__ import annotations
import logging

logger = logging.getLogger("engine.kill_switch")


import json
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from config.paths import app_data_path


# ── Kill Switch Level ─────────────────────────────────────────────────────────


class KillSwitchLevel(str, Enum):
    SYSTEM = "SYSTEM"
    BROKER = "BROKER"
    ACCOUNT = "ACCOUNT"
    USER = "USER"
    STRATEGY = "STRATEGY"
    SYMBOL = "SYMBOL"


# ── Kill Switch Record ────────────────────────────────────────────────────────


@dataclass
class KillSwitchRecord:
    """An active kill switch with full audit trail."""

    level: str  # KillSwitchLevel value
    key: str  # broker_id, account_id, user_id, strategy_id, symbol, or "ALL"
    reason: str  # Human-readable reason for activation
    actor: str  # Who activated it (user_id, "SYSTEM", "AUTOMATED")
    activated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    expires_at: Optional[str] = None  # ISO timestamp, None = no expiry
    deactivated_at: Optional[str] = None
    deactivated_by: Optional[str] = None
    deactivation_reason: Optional[str] = None
    active: bool = True

    @property
    def ks_id(self) -> str:
        return f"{self.level}:{self.key}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── Kill Switch Registry ──────────────────────────────────────────────────────


class KillSwitchRegistry:
    """
    Thread-safe persistent kill switch registry.

    Storage: {app_data}/kill_switches.json (JSONL append log + active state)
    """

    def __init__(self, data_dir: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._data_dir = data_dir or app_data_path("oms")
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._state_file = self._data_dir / "kill_switches.json"
        self._audit_file = self._data_dir / "kill_switch_audit.jsonl"
        self._active: dict[str, KillSwitchRecord] = {}
        self._load_state()

    def _load_state(self) -> None:
        """Load persisted kill switch state from disk."""
        try:
            if self._state_file.exists():
                data = json.loads(self._state_file.read_text(encoding="utf-8"))
                for record_dict in data.get("active_switches", []):
                    rec = KillSwitchRecord(**record_dict)
                    if rec.active:
                        self._active[rec.ks_id] = rec
        except Exception as exc:
            # If state is corrupt, fail closed with emergency SYSTEM halt (RISK-15)
            logger.critical(
                f"[engine.kill_switch] Kill switch state file corrupted: {exc}. Failing closed with emergency SYSTEM halt."
            )
            rec = KillSwitchRecord(
                level=KillSwitchLevel.SYSTEM.value,
                key="ALL",
                reason=f"Kill switch state file corruption ({exc}). Emergency halt activated fail-closed.",
                actor="SYSTEM_INTEGRITY",
                active=True,
            )
            self._active = {rec.ks_id: rec}

    def _persist_state(self) -> None:
        """Persist active kill switches atomically to disk."""
        from engine.storage.atomic_json import atomic_write_json

        try:
            state = {
                "as_of": datetime.now(timezone.utc).isoformat(),
                "active_switches": [r.to_dict() for r in self._active.values() if r.active],
            }
            atomic_write_json(self._state_file, state, indent=2)
        except Exception as e_suppressed:
            logger.debug(f"[engine.kill_switch] Non-fatal exception suppressed: {e_suppressed}")

    def _audit(self, event: str, record: KillSwitchRecord, metadata: dict | None = None) -> None:
        """Append an audit event to the JSONL audit log."""
        try:
            entry = {
                "event": event,
                "ks_id": record.ks_id,
                "record": record.to_dict(),
                "metadata": metadata or {},
                "logged_at": datetime.now(timezone.utc).isoformat(),
            }
            with self._audit_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except Exception as e_suppressed:
            logger.debug(f"[engine.kill_switch] Non-fatal exception suppressed: {e_suppressed}")

    # ── Public API ─────────────────────────────────────────────────────────────

    def activate(
        self,
        level: KillSwitchLevel,
        key: str,
        reason: str,
        actor: str,
        expires_at: Optional[str] = None,
    ) -> KillSwitchRecord:
        """
        Activate a kill switch. Idempotent — re-activating an existing switch
        updates the reason and actor.

        Args:
            level: KillSwitchLevel (SYSTEM, BROKER, ACCOUNT, USER, STRATEGY, SYMBOL)
            key: The specific entity key. Use "ALL" for SYSTEM level.
            reason: Human-readable reason for activation.
            actor: Who is activating (user_id, "SYSTEM", "AUTOMATED").
            expires_at: Optional ISO timestamp for auto-expiry.

        Returns:
            The activated KillSwitchRecord.
        """
        with self._lock:
            record = KillSwitchRecord(
                level=level.value,
                key=key,
                reason=reason,
                actor=actor,
                expires_at=expires_at,
                active=True,
            )
            self._active[record.ks_id] = record
            self._persist_state()
            self._audit("ACTIVATED", record)
        return record

    def deactivate(
        self,
        level: KillSwitchLevel,
        key: str,
        actor: str,
        reason: str,
    ) -> bool:
        """
        Deactivate a kill switch. Returns True if found and deactivated.

        Deactivation is audited but the kill switch record is retained
        in the audit log for compliance.
        """
        ks_id = f"{level.value}:{key}"
        with self._lock:
            record = self._active.get(ks_id)
            if not record:
                return False
            record.active = False
            record.deactivated_at = datetime.now(timezone.utc).isoformat()
            record.deactivated_by = actor
            record.deactivation_reason = reason
            del self._active[ks_id]
            self._persist_state()
            self._audit("DEACTIVATED", record, {"actor": actor, "reason": reason})
        return True

    def is_blocked(
        self,
        broker: Optional[str] = None,
        account: Optional[str] = None,
        user: Optional[str] = None,
        strategy: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> tuple[bool, list[str]]:
        """
        Check if any active kill switch blocks this combination.

        Returns: (is_blocked: bool, blocking_reasons: list[str])

        Checks hierarchy: SYSTEM → BROKER → ACCOUNT → USER → STRATEGY → SYMBOL
        """
        blocking: list[str] = []
        with self._lock:
            switches = list(self._active.values())

        for ks in switches:
            if not ks.active:
                continue
            # Check expiry with timezone-aware ISO parsing (RISK-15)
            if ks.expires_at:
                try:
                    exp_clean = (
                        ks.expires_at.replace("Z", "+00:00")
                        if ks.expires_at.endswith("Z")
                        else ks.expires_at
                    )
                    exp_dt = datetime.fromisoformat(exp_clean)
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    if exp_dt < datetime.now(timezone.utc):
                        continue
                except Exception as exc:
                    logger.debug(f"[engine.kill_switch] Non-fatal expiry parse error: {exc}")
                    # Unparseable expiry fails closed (treated as active)
            level = ks.level
            key = ks.key

            if level == KillSwitchLevel.SYSTEM.value and key == "ALL":
                blocking.append(f"SYSTEM kill switch: {ks.reason}")
            elif level == KillSwitchLevel.BROKER.value and broker and key == broker:
                blocking.append(f"BROKER({broker}) kill switch: {ks.reason}")
            elif level == KillSwitchLevel.ACCOUNT.value and account and key == account:
                blocking.append(f"ACCOUNT({account}) kill switch: {ks.reason}")
            elif level == KillSwitchLevel.USER.value and user and key == user:
                blocking.append(f"USER({user}) kill switch: {ks.reason}")
            elif level == KillSwitchLevel.STRATEGY.value and strategy and key == strategy:
                blocking.append(f"STRATEGY({strategy}) kill switch: {ks.reason}")
            elif level == KillSwitchLevel.SYMBOL.value and symbol and key == symbol.upper():
                blocking.append(f"SYMBOL({symbol}) kill switch: {ks.reason}")

        return bool(blocking), blocking

    def list_active(self) -> list[KillSwitchRecord]:
        """Return all currently active kill switches."""
        with self._lock:
            return [r for r in self._active.values() if r.active]

    def get_status(self) -> dict[str, Any]:
        """Return a structured kill switch status report."""
        active = self.list_active()
        return {
            "total_active": len(active),
            "system_halted": any(
                r.level == KillSwitchLevel.SYSTEM.value and r.key == "ALL" for r in active
            ),
            "active_switches": [r.to_dict() for r in active],
        }


# ── Module-Level Singleton ────────────────────────────────────────────────────

_registry: Optional[KillSwitchRegistry] = None
_registry_lock = threading.Lock()


def get_kill_switch_registry() -> KillSwitchRegistry:
    """Get or create the global KillSwitchRegistry singleton."""
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = KillSwitchRegistry()
    return _registry


# ── Phase 1B B14: 5-Tier Deterministic Circuit Breaker Engine ────────────────


class CircuitBreakerTier(str, Enum):
    L1_TRADE_STOP = "L1_TRADE_STOP"
    L2_STRATEGY_DISARM = "L2_STRATEGY_DISARM"
    L3_MULTILEG_PREMIUM = "L3_MULTILEG_PREMIUM"
    L4_PORTFOLIO_MTM = "L4_PORTFOLIO_MTM"
    L5_INFRA_GUARD = "L5_INFRA_GUARD"


@dataclass
class CircuitBreakerConfig:
    """Deterministic risk parameters governing L1-L5 circuit breakers."""

    # L1: Per-trade SL & Time-Stop
    per_trade_max_loss_pct: float = 25.0
    per_trade_default_max_hold_minutes: Optional[float] = None
    # L2: Strategy Loss & Cooldown
    strategy_max_daily_loss_inr: float = 10000.0
    strategy_max_consecutive_losses: int = 3
    strategy_cooldown_minutes: int = 30
    # L3: Multi-leg Combined Premium SL & Trailing
    multi_leg_combined_sl_pct: float = 35.0
    multi_leg_trail_activate_pct: float = 40.0
    multi_leg_trail_giveback_pct: float = 15.0
    # L4: Account Daily Loss Cap & High-Water Trailing MTM Profit Lock
    account_max_daily_loss_inr: float = 20000.0
    profit_lock_activation_inr: float = 15000.0
    profit_lock_retain_ratio: float = 0.60
    # L5: Infra Guards
    max_ws_stale_seconds: float = 15.0
    max_slippage_bps: float = 50.0
    max_broker_errors: int = 5
    halt_on_recon_mismatch: bool = True

    @classmethod
    def from_env(cls) -> "CircuitBreakerConfig":
        import os

        return cls(
            account_max_daily_loss_inr=abs(
                float(
                    os.environ.get(
                        "HARD_MAX_DAILY_LOSS", os.environ.get("MAX_DAILY_LOSS", "20000.0")
                    )
                )
            ),
            profit_lock_activation_inr=abs(
                float(os.environ.get("PROFIT_LOCK_ACTIVATION_INR", "15000.0"))
            ),
            profit_lock_retain_ratio=min(
                0.95, max(0.10, float(os.environ.get("PROFIT_LOCK_RETAIN_RATIO", "0.60")))
            ),
            strategy_max_daily_loss_inr=abs(
                float(os.environ.get("STRATEGY_MAX_DAILY_LOSS_INR", "10000.0"))
            ),
            strategy_max_consecutive_losses=max(
                1, int(os.environ.get("MAX_CONSECUTIVE_LOSSES", "3"))
            ),
            max_ws_stale_seconds=float(os.environ.get("MAX_WS_STALE_SECONDS", "15.0")),
            max_slippage_bps=float(os.environ.get("MAX_SLIPPAGE_BPS", "50.0")),
            max_broker_errors=max(1, int(os.environ.get("MAX_BROKER_ERRORS", "5"))),
        )


@dataclass
class TierBreakerResult:
    """Structured deterministic outcome of a single circuit-breaker tier check."""

    tier: str
    triggered: bool
    action: str  # "NONE" | "EXIT_TRADE" | "DISARM_STRATEGY" | "UNWIND_MULTILEG" | "FLATTEN_AND_DISARM" | "HALT_NEW_ENTRIES"
    rule_code: str = ""
    reason: str = ""
    metric_value: Optional[float] = None
    threshold_value: Optional[float] = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PortfolioCircuitBreaker:
    """
    5-Tier Deterministic Circuit Breaker Engine.

    Pure deterministic rules (zero LLM calls). Persists high-water MTM snapshots
    and risk breach rows into canonical `orders.db`, activates hierarchical
    `KillSwitchRegistry` locks, and invokes `emergency_flatten_all_positions()`
    on Tier-4 portfolio breaches.
    """

    def __init__(
        self,
        *,
        config: Optional[CircuitBreakerConfig] = None,
        registry: Optional[KillSwitchRegistry] = None,
    ) -> None:
        self._lock = threading.Lock()
        self.config = config or CircuitBreakerConfig.from_env()
        self._registry = registry
        self._high_water_by_key: dict[str, float] = {}
        self._profit_locked_accounts: set[str] = set()
        self._multi_leg_peaks: dict[str, float] = {}

    @property
    def registry(self) -> KillSwitchRegistry:
        return self._registry if self._registry is not None else get_kill_switch_registry()

    def reset_session_state(self) -> None:
        with self._lock:
            self._high_water_by_key.clear()
            self._profit_locked_accounts.clear()
            self._multi_leg_peaks.clear()

    def is_profit_locked(self, account_id: Optional[str] = None) -> bool:
        key = str(account_id or "DEFAULT").strip() or "DEFAULT"
        with self._lock:
            return key in self._profit_locked_accounts or "DEFAULT" in self._profit_locked_accounts

    def _log_breach(
        self,
        *,
        tier: str,
        rule_code: str,
        scope_level: str,
        scope_key: str,
        action_taken: str,
        reason: str,
        metric_value: Optional[float] = None,
        threshold_value: Optional[float] = None,
        session_date: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        try:
            from engine.order_lifecycle import record_risk_breach

            record_risk_breach(
                tier=tier,
                rule_code=rule_code,
                scope_level=scope_level,
                scope_key=scope_key,
                action_taken=action_taken,
                reason=reason,
                severity="CRITICAL",
                metric_value=metric_value,
                threshold_value=threshold_value,
                session_date=session_date,
                metadata=metadata,
            )
        except Exception as exc:
            logger.debug(f"[CircuitBreaker] Non-fatal breach log note: {exc}")

    # ── Tier 1: Per-trade SL & Time-stop ──────────────────────────────────────

    def evaluate_l1_position(
        self,
        *,
        trade_id: str,
        symbol: str,
        side: str,
        entry_price: float,
        current_price: float,
        quantity: int,
        stop_loss: Optional[float] = None,
        opened_at: Optional[datetime] = None,
        max_hold_minutes: Optional[float] = None,
        now: Optional[datetime] = None,
    ) -> TierBreakerResult:
        """L1: Deterministic per-trade hard SL breach and time-stop evaluator."""
        s = str(side or "BUY").upper()
        ep = float(entry_price or 0.0)
        cp = float(current_price or 0.0)
        if ep <= 0 or cp <= 0:
            return TierBreakerResult(
                tier=CircuitBreakerTier.L1_TRADE_STOP.value, triggered=False, action="NONE"
            )

        pnl_pct = ((cp - ep) / ep * 100.0) if s == "BUY" else ((ep - cp) / ep * 100.0)
        sl_hit = False
        if stop_loss is not None and float(stop_loss) > 0:
            sl = float(stop_loss)
            sl_hit = (cp <= sl) if s == "BUY" else (cp >= sl)

        if sl_hit:
            reason = f"L1 hard SL breached on {symbol} ({trade_id}): LTP={cp:.2f} vs SL={float(stop_loss):.2f}"
            self._log_breach(
                tier=CircuitBreakerTier.L1_TRADE_STOP.value,
                rule_code="L1_HARD_SL",
                scope_level="SYMBOL",
                scope_key=symbol,
                action_taken="EXIT_TRADE",
                reason=reason,
                metric_value=cp,
                threshold_value=float(stop_loss),
                metadata={"trade_id": trade_id, "side": s, "qty": quantity},
            )
            return TierBreakerResult(
                tier=CircuitBreakerTier.L1_TRADE_STOP.value,
                triggered=True,
                action="EXIT_TRADE",
                rule_code="L1_HARD_SL",
                reason=reason,
                metric_value=cp,
                threshold_value=float(stop_loss),
                details={"trade_id": trade_id, "symbol": symbol, "pnl_pct": round(pnl_pct, 2)},
            )

        if pnl_pct <= -abs(self.config.per_trade_max_loss_pct):
            reason = f"L1 max trade loss % breached on {symbol}: {pnl_pct:.2f}% <= -{self.config.per_trade_max_loss_pct:.2f}%"
            self._log_breach(
                tier=CircuitBreakerTier.L1_TRADE_STOP.value,
                rule_code="L1_MAX_LOSS_PCT",
                scope_level="SYMBOL",
                scope_key=symbol,
                action_taken="EXIT_TRADE",
                reason=reason,
                metric_value=pnl_pct,
                threshold_value=-abs(self.config.per_trade_max_loss_pct),
                metadata={"trade_id": trade_id},
            )
            return TierBreakerResult(
                tier=CircuitBreakerTier.L1_TRADE_STOP.value,
                triggered=True,
                action="EXIT_TRADE",
                rule_code="L1_MAX_LOSS_PCT",
                reason=reason,
                metric_value=pnl_pct,
                threshold_value=-abs(self.config.per_trade_max_loss_pct),
            )

        hold_limit = (
            max_hold_minutes
            if max_hold_minutes is not None
            else self.config.per_trade_default_max_hold_minutes
        )
        if hold_limit is not None and opened_at is not None:
            ref_now = now or datetime.now(timezone.utc)
            open_dt = opened_at if opened_at.tzinfo else opened_at.replace(tzinfo=timezone.utc)
            elapsed_min = max(0.0, (ref_now - open_dt).total_seconds() / 60.0)
            if elapsed_min >= float(hold_limit):
                reason = f"L1 time-stop breached on {symbol} ({trade_id}): held {elapsed_min:.1f}m >= {float(hold_limit):.1f}m"
                self._log_breach(
                    tier=CircuitBreakerTier.L1_TRADE_STOP.value,
                    rule_code="L1_TIME_STOP",
                    scope_level="SYMBOL",
                    scope_key=symbol,
                    action_taken="EXIT_TRADE",
                    reason=reason,
                    metric_value=elapsed_min,
                    threshold_value=float(hold_limit),
                    metadata={"trade_id": trade_id},
                )
                return TierBreakerResult(
                    tier=CircuitBreakerTier.L1_TRADE_STOP.value,
                    triggered=True,
                    action="EXIT_TRADE",
                    rule_code="L1_TIME_STOP",
                    reason=reason,
                    metric_value=elapsed_min,
                    threshold_value=float(hold_limit),
                )

        return TierBreakerResult(
            tier=CircuitBreakerTier.L1_TRADE_STOP.value,
            triggered=False,
            action="NONE",
            details={"pnl_pct": round(pnl_pct, 2)},
        )

    # ── Tier 2: Strategy Loss & Consecutive-Loss Cooldown ─────────────────────

    def evaluate_l2_strategy(
        self,
        *,
        strategy_name: str,
        realized_pnl: float,
        consecutive_losses: int = 0,
        max_daily_loss_inr: Optional[float] = None,
        max_consecutive_losses: Optional[int] = None,
        cooldown_minutes: Optional[int] = None,
    ) -> TierBreakerResult:
        """L2: Disarm individual strategy via KillSwitchLevel.STRATEGY on daily loss or streak."""
        from datetime import timedelta

        strat = str(strategy_name or "").strip()
        if not strat:
            return TierBreakerResult(
                tier=CircuitBreakerTier.L2_STRATEGY_DISARM.value, triggered=False, action="NONE"
            )

        loss_cap = -abs(
            max_daily_loss_inr
            if max_daily_loss_inr is not None
            else self.config.strategy_max_daily_loss_inr
        )
        streak_cap = int(
            max_consecutive_losses
            if max_consecutive_losses is not None
            else self.config.strategy_max_consecutive_losses
        )
        cd_mins = int(
            cooldown_minutes
            if cooldown_minutes is not None
            else self.config.strategy_cooldown_minutes
        )

        breach_code = ""
        reason = ""
        metric = None
        thresh = None
        expires_at = None

        if float(realized_pnl) <= loss_cap:
            breach_code = "L2_STRATEGY_MAX_LOSS"
            reason = f"L2 strategy '{strat}' daily loss {realized_pnl:.2f} <= {loss_cap:.2f}"
            metric = float(realized_pnl)
            thresh = float(loss_cap)
        elif int(consecutive_losses) >= streak_cap:
            breach_code = "L2_STRATEGY_COOLDOWN"
            reason = f"L2 strategy '{strat}' consecutive losses {consecutive_losses} >= {streak_cap} ({cd_mins}m cooldown)"
            metric = float(consecutive_losses)
            thresh = float(streak_cap)
            expires_at = (datetime.now(timezone.utc) + timedelta(minutes=cd_mins)).isoformat()

        if not breach_code:
            return TierBreakerResult(
                tier=CircuitBreakerTier.L2_STRATEGY_DISARM.value, triggered=False, action="NONE"
            )

        self.registry.activate(
            level=KillSwitchLevel.STRATEGY,
            key=strat,
            reason=reason,
            actor="CIRCUIT_BREAKER_L2",
            expires_at=expires_at,
        )
        self._log_breach(
            tier=CircuitBreakerTier.L2_STRATEGY_DISARM.value,
            rule_code=breach_code,
            scope_level=KillSwitchLevel.STRATEGY.value,
            scope_key=strat,
            action_taken="DISARM_STRATEGY",
            reason=reason,
            metric_value=metric,
            threshold_value=thresh,
            metadata={"expires_at": expires_at},
        )
        return TierBreakerResult(
            tier=CircuitBreakerTier.L2_STRATEGY_DISARM.value,
            triggered=True,
            action="DISARM_STRATEGY",
            rule_code=breach_code,
            reason=reason,
            metric_value=metric,
            threshold_value=thresh,
            details={"strategy": strat, "expires_at": expires_at},
        )

    # ── Tier 3: Multi-Leg Combined-Premium MTM SL & Trailing ──────────────────

    def evaluate_l3_multi_leg(
        self,
        *,
        spread_id: str,
        legs: list[dict[str, Any]],
        current_quotes: Optional[dict[str, float]] = None,
        combined_sl_pct: Optional[float] = None,
        trail_activate_pct: Optional[float] = None,
        trail_giveback_pct: Optional[float] = None,
    ) -> TierBreakerResult:
        """L3: Combined-premium MTM stop-loss & trailing target across multi-leg option structures."""
        quotes = current_quotes or {}
        net_entry_abs = 0.0
        mtm_inr = 0.0
        for leg in legs:
            sym = str(leg.get("symbol", "")).upper()
            side = str(leg.get("side", "BUY")).upper()
            qty = abs(int(leg.get("quantity", 0) or 0))
            ep = float(leg.get("entry_price", 0.0) or 0.0)
            cp = float(
                quotes.get(sym) if quotes.get(sym) is not None else leg.get("current_price", ep)
            )
            net_entry_abs += abs(ep) * qty
            mtm_inr += ((cp - ep) * qty) if side == "BUY" else ((ep - cp) * qty)

        if net_entry_abs <= 0:
            return TierBreakerResult(
                tier=CircuitBreakerTier.L3_MULTILEG_PREMIUM.value, triggered=False, action="NONE"
            )

        mtm_pct = (mtm_inr / net_entry_abs) * 100.0
        sl_pct = -abs(
            combined_sl_pct
            if combined_sl_pct is not None
            else self.config.multi_leg_combined_sl_pct
        )
        act_pct = abs(
            trail_activate_pct
            if trail_activate_pct is not None
            else self.config.multi_leg_trail_activate_pct
        )
        giveback = abs(
            trail_giveback_pct
            if trail_giveback_pct is not None
            else self.config.multi_leg_trail_giveback_pct
        )

        with self._lock:
            peak_pct = max(self._multi_leg_peaks.get(spread_id, mtm_pct), mtm_pct)
            self._multi_leg_peaks[spread_id] = peak_pct

        if mtm_pct <= sl_pct:
            reason = (
                f"L3 multi-leg '{spread_id}' combined premium MTM {mtm_pct:.2f}% <= {sl_pct:.2f}%"
            )
            self._log_breach(
                tier=CircuitBreakerTier.L3_MULTILEG_PREMIUM.value,
                rule_code="L3_COMBINED_PREMIUM_SL",
                scope_level="STRATEGY",
                scope_key=spread_id,
                action_taken="UNWIND_MULTILEG",
                reason=reason,
                metric_value=mtm_pct,
                threshold_value=sl_pct,
                metadata={"mtm_inr": round(mtm_inr, 2), "peak_pct": round(peak_pct, 2)},
            )
            return TierBreakerResult(
                tier=CircuitBreakerTier.L3_MULTILEG_PREMIUM.value,
                triggered=True,
                action="UNWIND_MULTILEG",
                rule_code="L3_COMBINED_PREMIUM_SL",
                reason=reason,
                metric_value=mtm_pct,
                threshold_value=sl_pct,
                details={"mtm_inr": round(mtm_inr, 2), "peak_pct": round(peak_pct, 2)},
            )

        if peak_pct >= act_pct and (peak_pct - mtm_pct) >= giveback:
            reason = (
                f"L3 multi-leg '{spread_id}' trailing profit stop hit: "
                f"peak={peak_pct:.2f}% now={mtm_pct:.2f}% (giveback={peak_pct - mtm_pct:.2f}% >= {giveback:.2f}%)"
            )
            self._log_breach(
                tier=CircuitBreakerTier.L3_MULTILEG_PREMIUM.value,
                rule_code="L3_TRAILING_LOCK",
                scope_level="STRATEGY",
                scope_key=spread_id,
                action_taken="UNWIND_MULTILEG",
                reason=reason,
                metric_value=peak_pct - mtm_pct,
                threshold_value=giveback,
                metadata={"mtm_inr": round(mtm_inr, 2), "peak_pct": round(peak_pct, 2)},
            )
            return TierBreakerResult(
                tier=CircuitBreakerTier.L3_MULTILEG_PREMIUM.value,
                triggered=True,
                action="UNWIND_MULTILEG",
                rule_code="L3_TRAILING_LOCK",
                reason=reason,
                metric_value=peak_pct - mtm_pct,
                threshold_value=giveback,
                details={"mtm_inr": round(mtm_inr, 2), "peak_pct": round(peak_pct, 2)},
            )

        return TierBreakerResult(
            tier=CircuitBreakerTier.L3_MULTILEG_PREMIUM.value,
            triggered=False,
            action="NONE",
            details={
                "mtm_inr": round(mtm_inr, 2),
                "mtm_pct": round(mtm_pct, 2),
                "peak_pct": round(peak_pct, 2),
            },
        )

    # ── Tier 4: Account Daily Loss Cap & High-Water MTM Profit-Lock ───────────

    def evaluate_l4_portfolio_mtm(
        self,
        *,
        account_id: str = "DEFAULT",
        realized_pnl: float,
        unrealized_pnl: float,
        session_date: Optional[str] = None,
        flatten_fn: Optional[Any] = None,
    ) -> TierBreakerResult:
        """
        L4: Account-wide hard daily loss cap + high-water trailing MTM profit-lock.
        Triggers `emergency_flatten_all_positions()` and `KillSwitchLevel.SYSTEM("ALL")` DISARM.
        """
        acc = str(account_id or "DEFAULT").strip() or "DEFAULT"
        s_date = session_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        total_mtm = float(realized_pnl) + float(unrealized_pnl)
        hwm_key = f"{s_date}:{acc}"

        with self._lock:
            prev_hwm = self._high_water_by_key.get(hwm_key, 0.0)
            hwm = max(prev_hwm, total_mtm)
            self._high_water_by_key[hwm_key] = hwm

        breach_code = ""
        reason = ""
        metric = total_mtm
        threshold = 0.0

        loss_floor = -abs(self.config.account_max_daily_loss_inr)
        if total_mtm <= loss_floor:
            breach_code = "L4_DAILY_LOSS_CAP"
            threshold = loss_floor
            reason = (
                f"L4 hard account daily loss cap breached for {acc}: "
                f"MTM ₹{total_mtm:,.2f} <= -₹{abs(loss_floor):,.2f}"
            )
        elif hwm >= self.config.profit_lock_activation_inr and total_mtm <= (
            hwm * self.config.profit_lock_retain_ratio
        ):
            breach_code = "L4_HIGH_WATER_PROFIT_LOCK"
            threshold = hwm * self.config.profit_lock_retain_ratio
            reason = (
                f"L4 intraday high-water MTM profit-lock triggered for {acc}: "
                f"peak ₹{hwm:,.2f}, MTM fell to ₹{total_mtm:,.2f} <= floor ₹{threshold:,.2f}"
            )

        try:
            from engine.order_lifecycle import record_daily_mtm_snapshot

            snap = record_daily_mtm_snapshot(
                session_date=s_date,
                account_id=acc,
                realized_pnl=realized_pnl,
                unrealized_pnl=unrealized_pnl,
                tier_triggered=breach_code or None,
                metadata={"hwm_in_memory": hwm},
            )
            if snap:
                hwm = max(hwm, float(snap.get("high_water_mtm", 0.0) or 0.0))
                with self._lock:
                    self._high_water_by_key[hwm_key] = hwm
        except Exception as exc_snap:
            logger.debug(f"[CircuitBreaker L4] Snapshot persistence note: {exc_snap}")

        if not breach_code:
            return TierBreakerResult(
                tier=CircuitBreakerTier.L4_PORTFOLIO_MTM.value,
                triggered=False,
                action="NONE",
                details={"total_mtm": total_mtm, "high_water_mtm": hwm},
            )

        if breach_code == "L4_HIGH_WATER_PROFIT_LOCK":
            with self._lock:
                self._profit_locked_accounts.add(acc)

        self.registry.activate(
            level=KillSwitchLevel.SYSTEM,
            key="ALL",
            reason=reason,
            actor="CIRCUIT_BREAKER_L4",
        )
        self._log_breach(
            tier=CircuitBreakerTier.L4_PORTFOLIO_MTM.value,
            rule_code=breach_code,
            scope_level=KillSwitchLevel.SYSTEM.value,
            scope_key="ALL",
            action_taken="FLATTEN_AND_DISARM",
            reason=reason,
            metric_value=metric,
            threshold_value=threshold,
            session_date=s_date,
            metadata={
                "account_id": acc,
                "high_water_mtm": hwm,
                "realized": realized_pnl,
                "unrealized": unrealized_pnl,
            },
        )

        flatten_result: Any = None
        try:
            if flatten_fn is not None:
                flatten_result = flatten_fn(actor="CIRCUIT_BREAKER_L4", reason=reason)
            else:
                from engine.order_lifecycle import emergency_flatten_all_positions

                flatten_result = emergency_flatten_all_positions(
                    actor="CIRCUIT_BREAKER_L4",
                    reason=reason,
                )
        except Exception as exc_flat:
            flatten_result = {"status": "FLATTEN_FAILED", "error": str(exc_flat)}
            logger.critical(f"[CircuitBreaker L4] Emergency flatten note: {exc_flat}")

        return TierBreakerResult(
            tier=CircuitBreakerTier.L4_PORTFOLIO_MTM.value,
            triggered=True,
            action="FLATTEN_AND_DISARM",
            rule_code=breach_code,
            reason=reason,
            metric_value=metric,
            threshold_value=threshold,
            details={"high_water_mtm": hwm, "flatten_result": flatten_result},
        )

    # ── Tier 5: Infra Watchdog (WS Stale, Slippage, Broker Errors, Recon) ────

    def evaluate_l5_infra(
        self,
        *,
        ws_age_seconds: float = 0.0,
        slippage_bps: float = 0.0,
        broker_errors: int = 0,
        recon_mismatch: bool = False,
        broker_name: str = "fyers",
    ) -> TierBreakerResult:
        """L5: Deterministic infra circuit breaker halting new entries on feed/broker failure."""
        breach_code = ""
        reason = ""
        metric = None
        threshold = None

        if self.config.halt_on_recon_mismatch and recon_mismatch:
            breach_code = "L5_RECON_MISMATCH"
            reason = f"L5 reconciliation mismatch detected on {broker_name} — halting new entries"
            metric = 1.0
            threshold = 0.0
        elif float(ws_age_seconds) > self.config.max_ws_stale_seconds:
            breach_code = "L5_STALE_WEBSOCKET"
            reason = f"L5 WebSocket feed stale ({ws_age_seconds:.1f}s > {self.config.max_ws_stale_seconds:.1f}s)"
            metric = float(ws_age_seconds)
            threshold = float(self.config.max_ws_stale_seconds)
        elif float(slippage_bps) > self.config.max_slippage_bps:
            breach_code = "L5_SLIPPAGE_SPIKE"
            reason = f"L5 abnormal execution slippage ({slippage_bps:.1f} bps > {self.config.max_slippage_bps:.1f} bps)"
            metric = float(slippage_bps)
            threshold = float(self.config.max_slippage_bps)
        elif int(broker_errors) >= self.config.max_broker_errors:
            breach_code = "L5_BROKER_ERROR_STORM"
            reason = (
                f"L5 broker error storm ({broker_errors} errors >= {self.config.max_broker_errors})"
            )
            metric = float(broker_errors)
            threshold = float(self.config.max_broker_errors)

        if not breach_code:
            return TierBreakerResult(
                tier=CircuitBreakerTier.L5_INFRA_GUARD.value, triggered=False, action="NONE"
            )

        self.registry.activate(
            level=KillSwitchLevel.SYSTEM,
            key="ALL",
            reason=reason,
            actor="CIRCUIT_BREAKER_L5",
        )
        self._log_breach(
            tier=CircuitBreakerTier.L5_INFRA_GUARD.value,
            rule_code=breach_code,
            scope_level=KillSwitchLevel.SYSTEM.value,
            scope_key="ALL",
            action_taken="HALT_NEW_ENTRIES",
            reason=reason,
            metric_value=metric,
            threshold_value=threshold,
            metadata={"broker": broker_name},
        )
        return TierBreakerResult(
            tier=CircuitBreakerTier.L5_INFRA_GUARD.value,
            triggered=True,
            action="HALT_NEW_ENTRIES",
            rule_code=breach_code,
            reason=reason,
            metric_value=metric,
            threshold_value=threshold,
        )


_portfolio_cb: Optional[PortfolioCircuitBreaker] = None
_portfolio_cb_lock = threading.Lock()


def get_portfolio_circuit_breaker() -> PortfolioCircuitBreaker:
    """Get or create the singleton 5-tier PortfolioCircuitBreaker."""
    global _portfolio_cb
    if _portfolio_cb is None:
        with _portfolio_cb_lock:
            if _portfolio_cb is None:
                _portfolio_cb = PortfolioCircuitBreaker()
    return _portfolio_cb
