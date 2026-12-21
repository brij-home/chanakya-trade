"""
alpha/portfolio_allocator.py
────────────────────────────
Phase 5 Deterministic Multi-Sleeve Capital Allocator & High-Water Profit Lock Coordinator.

Coordinates Phase 3 causal alpha sleeves (`TREND_OPTIONS`, `VRP_OPTIONS`, `DISPERSION`,
`PAIRS_KALMAN`) with:
  1. Strict `ZERO_FUTURES_POLICY` enforcement (read from deployment qualification).
  2. 0-lot LGBM cost-gate pass-through (uncalibrated or negative-expectancy sleeves get ₹0).
  3. Regime-conditioned gross heat scaling + SEBI Expiry Day 2% ELM capital reserve.
  4. Inverse-volatility × Half-Kelly weighting with correlation-group haircuts & single-sleeve caps.
  5. Hard daily MTM loss cap + dynamic High-Water Trailing Profit Lock evaluation.

Zero LLM calls and zero direct broker mutations.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import logging
from typing import Any, Optional

from config.constants import IST_ZONE

logger = logging.getLogger("alpha.portfolio_allocator")

REGIME_HEAT_SCALAR: dict[str, float] = {
    # Canonical regime_governor / regime_hmm labels
    "TREND_EXPANSION": 1.00,
    "INSTITUTIONAL_ACCUMULATION": 0.95,
    "INSTITUTIONAL_DISTRIBUTION": 0.90,
    "BALANCED_CHOP": 0.70,
    "VOLATILITY_EXPANSION_EXPIRY": 0.45,
    "MACRO_SHOCK": 0.20,
    # Backwards-compatible legacy aliases
    "TRENDING_UP": 1.00,
    "TRENDING_DOWN": 0.90,
    "RANGE_LOW_VOL": 0.85,
    "HIGH_VOL_CHOP": 0.50,
    "CRASH_EVENT": 0.20,
    "UNKNOWN": 0.60,
}


@dataclass
class SleeveBudgetInput:
    """Deterministic risk/sizing inputs produced by Phase 3 alpha sleeves."""

    sleeve_id: str
    realized_vol_pct: float = 15.0
    half_kelly_fraction: float = 0.05
    cost_gate_passed: bool = False
    recommended_lots: int = 0
    instrument_class: str = "OPTIONS"  # "OPTIONS" | "FUTURES" | "EQUITY"
    correlation_group: str = "INDEX_DIRECTIONAL"
    strategy_regime_affinity: float = 1.0  # [0.0, 1.5] multiplier


@dataclass
class SleeveAllocation:
    """Computed deterministic capital budget for a single sleeve."""

    sleeve_id: str
    instrument_class: str
    correlation_group: str
    status: str  # "ACTIVE" | "BLOCKED_COST_GATE" | "BLOCKED_ZERO_FUTURES" | "HALTED_MTM"
    weight_pct: float  # % of total_capital_inr
    allocated_capital_inr: float
    correlation_haircut_applied: bool = False
    reason: str = ""


@dataclass
class MTMProfitLockState:
    """Deterministic hard MTM loss cap & dynamic trailing high-water profit lock status."""

    current_mtm_inr: float
    high_water_mtm_inr: float
    max_daily_loss_inr: float
    lock_floor_inr: Optional[float]
    profit_lock_armed: bool
    allocation_halted: bool
    should_trigger_kill_switch: bool
    reason: str = "WITHIN_LIMITS"


@dataclass
class PortfolioAllocationPlan:
    """Complete multi-sleeve portfolio allocation & risk-budget snapshot."""

    as_of: str
    total_capital_inr: float
    regime_label: str
    zero_futures_policy: bool
    is_expiry_day: bool
    effective_max_heat_pct: float
    allocated_heat_pct: float
    reserved_cash_inr: float
    mtm_state: MTMProfitLockState
    sleeves: list[SleeveAllocation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "total_capital_inr": round(self.total_capital_inr, 2),
            "regime_label": self.regime_label,
            "zero_futures_policy": self.zero_futures_policy,
            "is_expiry_day": self.is_expiry_day,
            "effective_max_heat_pct": round(self.effective_max_heat_pct, 4),
            "allocated_heat_pct": round(self.allocated_heat_pct, 4),
            "reserved_cash_inr": round(self.reserved_cash_inr, 2),
            "mtm_state": asdict(self.mtm_state),
            "sleeves": [asdict(s) for s in self.sleeves],
        }


def evaluate_mtm_circuit_state(
    *,
    current_mtm_inr: float,
    high_water_mtm_inr: float,
    max_daily_loss_inr: float = 20_000.0,
    lock_activation_inr: float = 15_000.0,
    lock_retention_pct: float = 0.60,
) -> MTMProfitLockState:
    """
    Evaluate deterministic hard daily loss cap and high-water trailing profit lock.

    If `current_mtm_inr <= -abs(max_daily_loss_inr)` OR `high_water_mtm_inr >= lock_activation_inr`
    and `current_mtm_inr <= high_water_mtm_inr * lock_retention_pct`, signal halt + kill switch.
    """
    curr = float(current_mtm_inr)
    peak = max(float(high_water_mtm_inr), curr)
    loss_cap = abs(float(max_daily_loss_inr))
    act_thresh = max(1.0, float(lock_activation_inr))
    retain = min(0.95, max(0.10, float(lock_retention_pct)))

    if loss_cap > 0 and curr <= -loss_cap:
        return MTMProfitLockState(
            current_mtm_inr=round(curr, 2),
            high_water_mtm_inr=round(peak, 2),
            max_daily_loss_inr=round(loss_cap, 2),
            lock_floor_inr=None,
            profit_lock_armed=False,
            allocation_halted=True,
            should_trigger_kill_switch=True,
            reason="MAX_DAILY_LOSS_BREACHED",
        )

    armed = peak >= act_thresh
    lock_floor = round(peak * retain, 2) if armed else None
    if armed and lock_floor is not None and curr <= lock_floor:
        return MTMProfitLockState(
            current_mtm_inr=round(curr, 2),
            high_water_mtm_inr=round(peak, 2),
            max_daily_loss_inr=round(loss_cap, 2),
            lock_floor_inr=lock_floor,
            profit_lock_armed=True,
            allocation_halted=True,
            should_trigger_kill_switch=True,
            reason="HIGH_WATER_PROFIT_LOCK_TRIGGERED",
        )

    return MTMProfitLockState(
        current_mtm_inr=round(curr, 2),
        high_water_mtm_inr=round(peak, 2),
        max_daily_loss_inr=round(loss_cap, 2),
        lock_floor_inr=lock_floor,
        profit_lock_armed=armed,
        allocation_halted=False,
        should_trigger_kill_switch=False,
        reason="PROFIT_LOCK_ARMED" if armed else "WITHIN_LIMITS",
    )


def _resolve_zero_futures_policy(explicit_override: Optional[bool] = None) -> bool:
    if explicit_override is not None:
        return bool(explicit_override)
    try:
        from market.deployment_qualification import get_deployment_qualification_snapshot

        snap = get_deployment_qualification_snapshot() or {}
        if "zero_futures_policy" in snap:
            return bool(snap["zero_futures_policy"])
        z_gate = (
            snap.get("qualification_matrix", {})
            .get("global_safety_gates", {})
            .get("zero_futures_domestic", {})
        )
        if "qualified" in z_gate:
            return not bool(z_gate["qualified"])
    except Exception as exc:
        logger.debug("[portfolio_allocator] Deployment qualification lookup failed: %s", exc)
    return True


def allocate_portfolio_sleeves(
    sleeves: list[SleeveBudgetInput],
    *,
    total_capital_inr: float,
    regime_label: str = "RANGE_LOW_VOL",
    is_expiry_day: bool = False,
    zero_futures_policy: Optional[bool] = None,
    max_portfolio_heat_pct: float = 0.70,
    max_single_sleeve_pct: float = 0.40,
    expiry_elm_reserve_pct: float = 0.15,
    current_mtm_inr: float = 0.0,
    high_water_mtm_inr: float = 0.0,
    max_daily_loss_inr: float = 20_000.0,
    lock_activation_inr: float = 15_000.0,
    lock_retention_pct: float = 0.60,
    as_of: Optional[datetime] = None,
) -> PortfolioAllocationPlan:
    """
    Compute deterministic risk-parity + Half-Kelly capital allocations across alpha sleeves.
    """
    cap = max(0.0, float(total_capital_inr))
    if cap <= 0.0:
        raise ValueError("total_capital_inr must be positive")
    now_ist = (as_of or datetime.now(IST_ZONE)).astimezone(IST_ZONE)
    zfp = _resolve_zero_futures_policy(zero_futures_policy)
    reg_u = str(regime_label or "UNKNOWN").upper().strip()
    reg_scalar = REGIME_HEAT_SCALAR.get(reg_u, REGIME_HEAT_SCALAR["UNKNOWN"])

    mtm_state = evaluate_mtm_circuit_state(
        current_mtm_inr=current_mtm_inr,
        high_water_mtm_inr=high_water_mtm_inr,
        max_daily_loss_inr=max_daily_loss_inr,
        lock_activation_inr=lock_activation_inr,
        lock_retention_pct=lock_retention_pct,
    )

    base_heat = min(0.95, max(0.05, float(max_portfolio_heat_pct))) * reg_scalar
    if is_expiry_day:
        base_heat *= max(0.25, 1.0 - max(0.0, float(expiry_elm_reserve_pct)))
    effective_heat = round(min(0.95, base_heat), 4) if not mtm_state.allocation_halted else 0.0

    # Score eligible sleeves vs hard policy & 0-lot cost blocks
    raw_scores: dict[str, float] = {}
    blocked: dict[str, tuple[str, str]] = {}
    seen_corr_groups: dict[str, str] = {}

    for sl in sleeves:
        inst = str(sl.instrument_class or "OPTIONS").upper().strip()
        if mtm_state.allocation_halted:
            blocked[sl.sleeve_id] = ("HALTED_MTM", mtm_state.reason)
            continue
        if zfp and inst == "FUTURES":
            blocked[sl.sleeve_id] = (
                "BLOCKED_ZERO_FUTURES",
                "ZERO_FUTURES_POLICY prohibits FUTURES allocation.",
            )
            continue
        if (not sl.cost_gate_passed) or int(sl.recommended_lots) <= 0:
            blocked[sl.sleeve_id] = (
                "BLOCKED_COST_GATE",
                "Sleeve uncalibrated or failed 0-lot post-cost expectation gate.",
            )
            continue

        inv_vol = 1.0 / max(1.0, float(sl.realized_vol_pct))
        kelly = max(0.005, min(0.50, float(sl.half_kelly_fraction)))
        affinity = max(0.10, min(1.50, float(sl.strategy_regime_affinity)))
        raw_scores[sl.sleeve_id] = inv_vol * kelly * affinity

    # Correlation group haircut: primary sleeve in each group keeps 1.0x, duplicates keep 0.5x
    haircut_flags: dict[str, bool] = {}
    sorted_eligible = sorted(
        (sl for sl in sleeves if sl.sleeve_id in raw_scores),
        key=lambda x: raw_scores[x.sleeve_id],
        reverse=True,
    )
    for sl in sorted_eligible:
        grp = str(sl.correlation_group or "DEFAULT").upper().strip()
        if grp in seen_corr_groups:
            raw_scores[sl.sleeve_id] *= 0.5
            haircut_flags[sl.sleeve_id] = True
        else:
            seen_corr_groups[grp] = sl.sleeve_id
            haircut_flags[sl.sleeve_id] = False

    total_score = sum(raw_scores.values())
    single_cap = min(1.0, max(0.05, float(max_single_sleeve_pct)))
    allocations: list[SleeveAllocation] = []

    if total_score > 0.0 and effective_heat > 0.0:
        # Iterative water-filling under single-sleeve caps so total weight <= effective_heat
        weights: dict[str, float] = {}
        remaining_budget = effective_heat
        uncapped = dict(raw_scores)
        while uncapped and remaining_budget > 1e-9:
            rem_sum = sum(uncapped.values())
            if rem_sum <= 0:
                break
            newly_capped: list[str] = []
            for sid, sc in uncapped.items():
                provisional = remaining_budget * (sc / rem_sum)
                if provisional > single_cap:
                    weights[sid] = single_cap
                    newly_capped.append(sid)
            if not newly_capped:
                for sid, sc in uncapped.items():
                    weights[sid] = remaining_budget * (sc / rem_sum)
                break
            for sid in newly_capped:
                remaining_budget -= single_cap
                uncapped.pop(sid, None)
    else:
        weights = {}

    allocated_heat = 0.0
    for sl in sleeves:
        if sl.sleeve_id in blocked:
            st, rsn = blocked[sl.sleeve_id]
            allocations.append(
                SleeveAllocation(
                    sleeve_id=sl.sleeve_id,
                    instrument_class=sl.instrument_class,
                    correlation_group=sl.correlation_group,
                    status=st,
                    weight_pct=0.0,
                    allocated_capital_inr=0.0,
                    correlation_haircut_applied=False,
                    reason=rsn,
                )
            )
            continue

        w = round(float(weights.get(sl.sleeve_id, 0.0)), 4)
        rupees = round(cap * w, 2)
        allocated_heat += w
        allocations.append(
            SleeveAllocation(
                sleeve_id=sl.sleeve_id,
                instrument_class=sl.instrument_class,
                correlation_group=sl.correlation_group,
                status="ACTIVE" if w > 0 else "IDLE",
                weight_pct=w,
                allocated_capital_inr=rupees,
                correlation_haircut_applied=bool(haircut_flags.get(sl.sleeve_id, False)),
                reason=(
                    f"Regime {reg_u} scalar={reg_scalar:.2f}; "
                    f"corr_haircut={haircut_flags.get(sl.sleeve_id, False)}"
                ),
            )
        )

    reserved_cash = round(max(0.0, cap * (1.0 - min(1.0, allocated_heat))), 2)
    return PortfolioAllocationPlan(
        as_of=now_ist.isoformat(),
        total_capital_inr=cap,
        regime_label=reg_u,
        zero_futures_policy=zfp,
        is_expiry_day=bool(is_expiry_day),
        effective_max_heat_pct=effective_heat,
        allocated_heat_pct=round(allocated_heat, 4),
        reserved_cash_inr=reserved_cash,
        mtm_state=mtm_state,
        sleeves=allocations,
    )


def compute_drawdown_heat_scalar(drawdown_pct: float) -> float:
    """Progressive portfolio-level drawdown throttle (never widens risk during drawdown)."""
    dd = abs(float(drawdown_pct or 0.0))
    if dd >= 8.0:
        return 0.0
    if dd >= 5.0:
        return 0.25
    if dd >= 3.0:
        return 0.50
    return 1.0


def compute_effective_edge_to_cost_ratio(
    expected_move_rs: float,
    estimated_cost_rs: float,
    *,
    realized_slippage_bps: Optional[float] = None,
    baseline_slippage_bps: float = 12.0,
) -> float:
    """Adjust expected-move-to-cost ratio using live realized slippage telemetry (online TCO loop)."""
    if expected_move_rs <= 0 or estimated_cost_rs <= 0:
        return 0.0
    mult = 1.0
    if realized_slippage_bps is not None and baseline_slippage_bps > 0:
        mult = max(0.75, min(3.0, float(realized_slippage_bps) / float(baseline_slippage_bps)))
    return round(float(expected_move_rs) / max(1e-6, float(estimated_cost_rs) * mult), 3)


def build_live_portfolio_allocation_snapshot(
    *,
    total_capital_inr: float = 500_000.0,
    is_expiry_day: bool = False,
) -> dict[str, Any]:
    """Read-only diagnostic snapshot combining latest MTM state and real promoted F&O sleeves."""
    curr_mtm = 0.0
    hw_mtm = 0.0
    try:
        from storage.state_db import query_recent_daily_mtm_snapshots

        snaps = query_recent_daily_mtm_snapshots(limit=1)
        if snaps:
            curr_mtm = float(snaps[0].get("total_mtm") or 0.0)
            hw_mtm = float(snaps[0].get("high_water_mtm") or curr_mtm)
    except Exception as exc:
        logger.debug("[portfolio_allocator] Live MTM lookup skipped: %s", exc)

    regime_label = "RANGE_LOW_VOL"
    try:
        from analysis.regime_governor import get_current_regime

        reg = get_current_regime()
        if isinstance(reg, dict) and reg.get("regime"):
            regime_label = str(reg["regime"])
        elif hasattr(reg, "regime"):
            regime_label = str(getattr(reg, "regime"))
    except Exception as exc:
        logger.debug("[portfolio_allocator] Regime lookup fell back to default: %s", exc)

    from config.quant_policy import GAMMA_BLAST_30M_RISK_WEIGHT, is_gamma_blast_carry_enabled

    # Pull honest persisted GG4 sleeve promotion states (fail-closed if artifact missing)
    promoted_set: set[str] = set()
    try:
        from alpha.meta_model import load_persisted_meta_artifact

        art = load_persisted_meta_artifact()
        if art is not None:
            promoted_set = {str(s).upper() for s in (art.promoted_sleeves or ())}
    except Exception as exc:
        logger.debug("[portfolio_allocator] Persisted meta artifact lookup skipped: %s", exc)

    gb_on = is_gamma_blast_carry_enabled()
    ref_sleeves = [
        SleeveBudgetInput(
            sleeve_id="S1_0DTE_BO_EMA",
            realized_vol_pct=18.0,
            half_kelly_fraction=0.06,
            cost_gate_passed=("S1_0DTE_BO_EMA" in promoted_set),
            recommended_lots=1 if "S1_0DTE_BO_EMA" in promoted_set else 0,
            instrument_class="OPTIONS",
            correlation_group="0DTE_DIRECTIONAL",
        ),
        SleeveBudgetInput(
            sleeve_id="S2_PM_PB_CR",
            realized_vol_pct=14.0,
            half_kelly_fraction=0.05,
            cost_gate_passed=("S2_PM_PB_CR" in promoted_set),
            recommended_lots=1 if "S2_PM_PB_CR" in promoted_set else 0,
            instrument_class="OPTIONS",
            correlation_group="INDEX_CREDIT_PULLBACK",
        ),
        SleeveBudgetInput(
            sleeve_id="S3_0DTE_GEX_FLY",
            realized_vol_pct=14.0,
            half_kelly_fraction=0.06,
            cost_gate_passed=("S3_0DTE_GEX_FLY" in promoted_set),
            recommended_lots=1 if "S3_0DTE_GEX_FLY" in promoted_set else 0,
            instrument_class="OPTIONS",
            correlation_group="0DTE_THETA",
        ),
        SleeveBudgetInput(
            sleeve_id="S4_0DTE_CONDOR_COMB",
            realized_vol_pct=15.0,
            half_kelly_fraction=0.05,
            cost_gate_passed=("S4_0DTE_CONDOR_COMB" in promoted_set),
            recommended_lots=1 if "S4_0DTE_CONDOR_COMB" in promoted_set else 0,
            instrument_class="OPTIONS",
            correlation_group="0DTE_THETA",
        ),
        SleeveBudgetInput(
            sleeve_id="GAMMA_BLAST_30M_CARRY",
            realized_vol_pct=20.0,
            half_kelly_fraction=0.05 * GAMMA_BLAST_30M_RISK_WEIGHT,
            cost_gate_passed=gb_on,
            recommended_lots=1 if gb_on else 0,
            instrument_class="OPTIONS",
            correlation_group="DTE1PLUS_CARRY",
            strategy_regime_affinity=GAMMA_BLAST_30M_RISK_WEIGHT,
        ),
    ]
    return allocate_portfolio_sleeves(
        ref_sleeves,
        total_capital_inr=total_capital_inr,
        regime_label=regime_label,
        is_expiry_day=is_expiry_day,
        current_mtm_inr=curr_mtm,
        high_water_mtm_inr=hw_mtm,
    ).to_dict()
