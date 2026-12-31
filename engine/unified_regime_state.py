"""engine/unified_regime_state.py — Continuous Regime State Machine with 2-Bar Hysteresis.

Unifies the 3 existing regime lenses (`daily_levels.day_archetype`, `index_adaptive_regime`,
`session_regime_sentinel`) plus optional BOCPD & VIX/Event inputs into ONE authoritative
state per symbol, mapping cleanly onto canonical GG4 sleeves (S1..S4) without creating a
competing taxonomy.
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass
from typing import Any, Literal, Optional

from config.quant_policy import (
    ADX_CHOP_MAX,
    ADX_STRONG_TREND_MIN,
    CHOP_SEVERE_MIN,
    CHOP_TRENDING_MAX,
    VIX_ELEVATED_MAX,
    VIX_NORMAL_MAX,
)
from market.single_flight_cache import BoundedTTLCache

RegimeStateName = Literal[
    "BALANCE", "BREAKOUT_TRANSITION", "TREND", "EXHAUSTION", "SHOCK_EVENT", "UNAVAILABLE"
]

_REGIME_CACHE: BoundedTTLCache = BoundedTTLCache(
    ttl_seconds=1800.0, max_size=256, name="unified_regime_state"
)
_STATE_LOCK = threading.RLock()
_HYSTERESIS_TRACKER: dict[str, dict[str, Any]] = {}

# Canonical GG4 + orthogonal SHADOW carry sleeve routing (SSOT: config/constants.py & quant_policy.py)
_SLEEVES_BY_REGIME: dict[str, tuple[str, ...]] = {
    "TREND": ("S1_0DTE_BO_EMA", "S2_PM_PB_CR", "GAMMA_BLAST_30M_CARRY"),
    "BREAKOUT_TRANSITION": ("S1_0DTE_BO_EMA", "GAMMA_BLAST_30M_CARRY"),
    "BALANCE": ("S3_0DTE_GEX_FLY", "S4_0DTE_CONDOR_COMB"),
    "EXHAUSTION": ("S3_0DTE_GEX_FLY",),
    "SHOCK_EVENT": ("S2_PM_PB_CR",),
    "UNAVAILABLE": (),
}


def canonical_regime_bucket(raw_regime: Optional[str]) -> str:
    """Map diverse regime labels onto one canonical contextual bucket for CB/bandit lookups."""
    u = str(raw_regime or "").upper().strip()
    if not u or u in ("UNAVAILABLE", "UNKNOWN"):
        return "UNKNOWN"
    if any(k in u for k in ("SHOCK", "CRASH", "EXTREME", "TAIL", "EVENT")):
        return "SHOCK"
    if "EXHAUST" in u:
        return "EXHAUSTION"
    if any(k in u for k in ("TREND", "BREAKOUT", "EXPANSION", "ACCUMULATION", "DISTRIBUTION")):
        return "TREND"
    return "BALANCE"


def _compute_soft_regime_probs(
    *,
    active_state: RegimeStateName,
    adx_14: Optional[float] = None,
    chop_index: Optional[float] = None,
    net_gex_regime: Optional[str] = None,
    live_vix: Optional[float] = None,
    bocpd_break: bool = False,
    event_shield_active: bool = False,
) -> dict[str, float]:
    """Compute smooth continuous regime probabilities (TREND, BALANCE, SHOCK) summing to 1.0."""
    if active_state == "UNAVAILABLE":
        return {}
    if event_shield_active:
        return {"TREND": 0.05, "BALANCE": 0.05, "SHOCK": 0.90}

    p_trend = 0.0
    p_bal = 0.0
    p_shock = 0.0
    if adx_14 is not None:
        t_sig = max(
            0.0,
            min(
                1.0, (float(adx_14) - ADX_CHOP_MAX) / max(1.0, ADX_STRONG_TREND_MIN - ADX_CHOP_MAX)
            ),
        )
        p_trend += 1.2 * t_sig
        p_bal += 1.2 * (1.0 - t_sig)
    if chop_index is not None:
        c_sig = max(
            0.0,
            min(
                1.0,
                (CHOP_SEVERE_MIN - float(chop_index))
                / max(1.0, CHOP_SEVERE_MIN - CHOP_TRENDING_MAX),
            ),
        )
        p_trend += 1.0 * c_sig
        p_bal += 1.0 * (1.0 - c_sig)
    gex_u = str(net_gex_regime or "").upper()
    if gex_u == "NEGATIVE":
        p_trend += 0.7
    elif gex_u == "POSITIVE":
        p_bal += 0.7
    if bocpd_break:
        p_trend += 0.6
        p_shock += 0.3
    if live_vix is not None and live_vix > 0:
        if live_vix > VIX_ELEVATED_MAX:
            p_shock += 2.0
        elif live_vix > VIX_NORMAL_MAX:
            p_shock += 0.6 * (
                (float(live_vix) - VIX_NORMAL_MAX) / max(1.0, VIX_ELEVATED_MAX - VIX_NORMAL_MAX)
            )
    # Fallback anchor strictly from active discrete state when continuous metrics are sparse
    if (p_trend + p_bal + p_shock) <= 1e-6:
        if active_state in ("TREND", "BREAKOUT_TRANSITION"):
            p_trend = 1.0
        elif active_state == "SHOCK_EVENT":
            p_shock = 1.0
        else:
            p_bal = 1.0
    tot = p_trend + p_bal + p_shock
    return {
        "TREND": round(p_trend / tot, 3),
        "BALANCE": round(p_bal / tot, 3),
        "SHOCK": round(p_shock / tot, 3),
    }


@dataclass(frozen=True)
class UnifiedRegimeSnapshot:
    symbol: str
    state: RegimeStateName
    raw_candidate: RegimeStateName
    confirm_streak: int
    transitioned: bool
    allowed_sleeves: tuple[str, ...]
    prefer_defined_risk_spread: bool
    allow_counter_trend_fade: bool
    allow_breakout_chase: bool
    reason: str
    regime_probs: dict[str, float] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.regime_probs is None:
            object.__setattr__(self, "regime_probs", {})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def reset_all() -> None:
    """Clear singleton hysteresis and cache state cleanly (test/session reset)."""
    with _STATE_LOCK:
        _HYSTERESIS_TRACKER.clear()
        _REGIME_CACHE.clear()


def _classify_raw_regime(
    *,
    day_archetype: Optional[str] = None,
    cpr_type: Optional[str] = None,
    adx_14: Optional[float] = None,
    chop_index: Optional[float] = None,
    adr_exhaustion_pct: Optional[float] = None,
    net_gex_regime: Optional[str] = None,
    live_vix: Optional[float] = None,
    bocpd_break: bool = False,
    event_shield_active: bool = False,
) -> tuple[RegimeStateName, str]:
    if event_shield_active or (live_vix is not None and live_vix > VIX_ELEVATED_MAX):
        return "SHOCK_EVENT", "Event shield or extreme VIX regime active."

    # Insufficient quantitative context fails closed UNAVAILABLE
    if (
        adx_14 is None
        and chop_index is None
        and not day_archetype
        and not cpr_type
        and net_gex_regime in (None, "", "UNAVAILABLE")
    ):
        return "UNAVAILABLE", "Insufficient regime inputs."

    if adr_exhaustion_pct is not None and adr_exhaustion_pct >= 85.0:
        return "EXHAUSTION", f"ADR exhaustion {adr_exhaustion_pct:.0f}% >= 85%."

    is_narrow = str(cpr_type or "").upper() == "NARROW"
    is_wide = str(cpr_type or "").upper() == "WIDE"
    arch_u = str(day_archetype or "").upper()
    gex_u = str(net_gex_regime or "").upper()

    is_strong_trend = (
        arch_u == "TREND_DAY"
        or (adx_14 is not None and adx_14 >= ADX_STRONG_TREND_MIN)
        or (chop_index is not None and chop_index <= CHOP_TRENDING_MAX)
    )
    is_chop = (
        (adx_14 is not None and adx_14 < ADX_CHOP_MAX)
        or (chop_index is not None and chop_index >= CHOP_SEVERE_MIN)
        or is_wide
    )

    if bocpd_break and not is_chop:
        return "BREAKOUT_TRANSITION", "BOCPD changepoint shift out of compression."
    if is_strong_trend and not is_wide:
        if gex_u == "NEGATIVE" or is_narrow or arch_u == "TREND_DAY":
            return "TREND", "Directional trend expansion aligned with CPR/GEX/ADX."
        return "BREAKOUT_TRANSITION", "ADX/CHOP trending; awaiting GEX/structure follow-through."
    if is_chop or gex_u == "POSITIVE":
        return "BALANCE", "Wide CPR / elevated CHOP / positive GEX pinning regime."
    return "BALANCE", "Default balanced posture pending directional expansion."


def update_unified_regime_state(
    symbol: str,
    *,
    day_archetype: Optional[str] = None,
    cpr_type: Optional[str] = None,
    adx_14: Optional[float] = None,
    chop_index: Optional[float] = None,
    adr_exhaustion_pct: Optional[float] = None,
    net_gex_regime: Optional[str] = None,
    live_vix: Optional[float] = None,
    bocpd_break: bool = False,
    event_shield_active: bool = False,
    confirm_bars: int = 2,
) -> UnifiedRegimeSnapshot:
    """Evaluate and transition continuous regime state with anti-whipsaw hysteresis."""
    clean = str(symbol or "").upper().strip()
    raw_state, reason = _classify_raw_regime(
        day_archetype=day_archetype,
        cpr_type=cpr_type,
        adx_14=adx_14,
        chop_index=chop_index,
        adr_exhaustion_pct=adr_exhaustion_pct,
        net_gex_regime=net_gex_regime,
        live_vix=live_vix,
        bocpd_break=bocpd_break,
        event_shield_active=event_shield_active,
    )

    req_confirm = max(1, int(confirm_bars))
    with _STATE_LOCK:
        entry = _HYSTERESIS_TRACKER.get(clean)
        if entry is None:
            active_state = raw_state
            streak = 1
            transitioned = False
            _HYSTERESIS_TRACKER[clean] = {
                "state": active_state,
                "pending": raw_state,
                "streak": streak,
            }
        elif raw_state in ("SHOCK_EVENT", "UNAVAILABLE"):
            # Safety shocks override hysteresis immediately (fail-safe).
            transitioned = entry["state"] != raw_state
            active_state = raw_state
            streak = req_confirm
            entry.update({"state": active_state, "pending": raw_state, "streak": streak})
        elif raw_state == entry["state"]:
            active_state = entry["state"]
            streak = req_confirm
            transitioned = False
            entry.update({"pending": raw_state, "streak": streak})
        else:
            if entry["pending"] == raw_state:
                streak = int(entry["streak"]) + 1
            else:
                streak = 1
            if streak >= req_confirm:
                active_state = raw_state
                transitioned = True
                entry.update({"state": active_state, "pending": raw_state, "streak": streak})
            else:
                active_state = entry["state"]
                transitioned = False
                entry.update({"pending": raw_state, "streak": streak})
                reason = f"Hysteresis holding {active_state} ({streak}/{req_confirm} toward {raw_state})."

    prefer_spread = bool(
        active_state in ("SHOCK_EVENT", "EXHAUSTION")
        or (live_vix is not None and live_vix >= VIX_NORMAL_MAX)
    )
    soft_probs = _compute_soft_regime_probs(
        active_state=active_state,
        adx_14=adx_14,
        chop_index=chop_index,
        net_gex_regime=net_gex_regime,
        live_vix=live_vix,
        bocpd_break=bocpd_break,
        event_shield_active=event_shield_active,
    )
    snap = UnifiedRegimeSnapshot(
        symbol=clean,
        state=active_state,
        raw_candidate=raw_state,
        confirm_streak=streak,
        transitioned=transitioned,
        allowed_sleeves=_SLEEVES_BY_REGIME.get(active_state, ()),
        prefer_defined_risk_spread=prefer_spread,
        allow_counter_trend_fade=active_state in ("BALANCE", "EXHAUSTION"),
        allow_breakout_chase=active_state in ("TREND", "BREAKOUT_TRANSITION"),
        reason=reason,
        regime_probs=soft_probs,
    )
    _REGIME_CACHE.set(clean, snap)
    return snap


def get_cached_unified_regime(symbol: str) -> Optional[UnifiedRegimeSnapshot]:
    return _REGIME_CACHE.get(str(symbol or "").upper().strip())
