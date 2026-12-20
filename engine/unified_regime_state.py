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

# Canonical GG4 sleeve routing (SSOT: config/constants.py GG4_INDEX_SLEEVES)
_SLEEVES_BY_REGIME: dict[str, tuple[str, ...]] = {
    "TREND": ("S1_0DTE_BO_EMA", "S2_PM_PB_CR"),
    "BREAKOUT_TRANSITION": ("S1_0DTE_BO_EMA",),
    "BALANCE": ("S3_0DTE_GEX_FLY", "S4_0DTE_CONDOR_COMB"),
    "EXHAUSTION": ("S3_0DTE_GEX_FLY",),
    "SHOCK_EVENT": ("S2_PM_PB_CR",),
    "UNAVAILABLE": (),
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
        active_state in ("SHOCK_EVENT", "EXHAUSTION") or (live_vix is not None and live_vix >= 17.5)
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
    )
    _REGIME_CACHE.set(clean, snap)
    return snap


def get_cached_unified_regime(symbol: str) -> Optional[UnifiedRegimeSnapshot]:
    return _REGIME_CACHE.get(str(symbol or "").upper().strip())
