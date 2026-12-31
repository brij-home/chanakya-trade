"""
engine/index_payoff_router.py
─────────────────────────────
Dynamic Multi-Payoff Strategy Router for NIFTY, BANKNIFTY, SENSEX, and MIDCPNIFTY.

Selects the highest-expectancy option structure per signal from empirical
multi-payoff matrix insights (VRP, Term Structure, GEX Regime, VIX, DTE, and
detector microstructure):
  - NAKED_OPTION (+ auto Free-Roll Wing-Lock @ +1.0R) for low-VIX / 0DTE gamma-unpin / HTF-LTF impulse
  - BULL_CALL_SPREAD / BEAR_PUT_SPREAD for moderate/elevated IV directional trends
  - BULL_PUT_SPREAD / BEAR_CALL_SPREAD for high-VRP (+2.5+) supportive trend / positive GEX
  - IRON_FLY / IRON_CONDOR for pinned positive-GEX / chop / high-VRP ranges
  - CALENDAR_SPREAD for steep term-structure contango when non-0DTE (SEBI compliant)
  - RATIO_BACKSPREAD for ultra-compressed / pre-event convexity breakouts
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any, Optional

from config.quant_policy import VIX_NORMAL_MAX
from engine.alert_identity import canonical_alert_symbol

logger = logging.getLogger("engine.index_payoff_router")

_INDEX_ROOTS: frozenset[str] = frozenset(
    {"NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY", "FINNIFTY", "BANKEX"}
)


@dataclass(frozen=True)
class PayoffRecommendation:
    underlying: str
    direction: str
    structure: str  # StrategyName or "NAKED_OPTION"
    rationale: str
    execution_mandate: str  # "NAKED_WITH_FREEROLL" | "HEDGED_SPREAD_MANDATORY" | "SPREAD_PREFERRED"
    free_roll_trigger_r: Optional[float] = None
    spread_payload: Optional[dict[str, Any]] = None
    pricing_provenance: str = "UNAVAILABLE"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def select_optimal_index_payoff(
    *,
    symbol: str,
    direction: str,
    alert_type: str = "",
    spot: float = 0.0,
    vix: Optional[float] = None,
    vrp: Optional[float] = None,
    term_structure_slope: Optional[float] = None,
    gex_regime: str = "",
    zero_gamma_level: Optional[float] = None,
    dte: int = 5,
    is_event_window: bool = False,
    is_compressed: bool = False,
    primary_strike: Optional[float] = None,
    primary_premium: Optional[float] = None,
    expiry_date: Optional[str] = None,
    mandate_spread: bool = False,
    build_spread_preview: bool = True,
) -> PayoffRecommendation:
    """Choose the optimal option payoff structure for an index signal without inventing prices."""
    clean = canonical_alert_symbol(symbol).upper()
    dir_u = str(direction or "NEUTRAL").upper().strip()
    atype_u = str(alert_type or "").upper().strip()
    gex_u = str(gex_regime or "").upper().strip()
    is_bear = dir_u in ("BEARISH", "SHORT", "SELL")
    dte_val = max(0, int(dte if dte is not None else 5))

    near_zero_gamma = bool(
        spot > 0
        and zero_gamma_level
        and float(zero_gamma_level) > 0
        and abs(float(spot) - float(zero_gamma_level)) / float(spot) <= 0.0035
    )

    chosen = "NAKED_OPTION"
    mandate = "NAKED_WITH_FREEROLL"
    free_roll_r: Optional[float] = 1.0
    rationale = "Trend / low-IV momentum captures open convexity; convert to Free-Roll at +1.0R."

    # 1. Neutral / Range-Bound structures
    if dir_u == "NEUTRAL" or atype_u in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR", "IRON_FLY"):
        mandate = "HEDGED_SPREAD_MANDATORY"
        free_roll_r = None
        if "POSITIVE" in gex_u and near_zero_gamma and (vrp is None or float(vrp) >= 1.5):
            chosen = "IRON_FLY"
            rationale = (
                "Positive GEX pin near Zero-Gamma Flip with elevated premium favors tight IRON_FLY."
            )
        else:
            chosen = "IRON_CONDOR"
            rationale = "Range-bound / non-directional regime favors wide-wing IRON_CONDOR income."

    # 2. High VRP (+2.5+ above realized vol) on non-0DTE supportive GEX -> Harvest credit vertical
    elif (
        vrp is not None
        and float(vrp) >= 2.5
        and not is_event_window
        and dte_val >= 1
        and "NEGATIVE" not in gex_u
        and atype_u not in ("0DTE_GAMMA_UNPIN", "GAMMA_UNPIN", "INDEX_MICRO_SCALP")
    ):
        chosen = "BEAR_CALL_SPREAD" if is_bear else "BULL_PUT_SPREAD"
        mandate = "HEDGED_SPREAD_MANDATORY" if mandate_spread else "SPREAD_PREFERRED"
        free_roll_r = None
        rationale = f"Rich VRP (+{float(vrp):.2f} vol pts) without negative GEX -> harvest theta via {chosen}."

    # 3. Steep positive term structure on cheap near-term vol (non-0DTE per SEBI calendar margin rules)
    elif (
        term_structure_slope is not None
        and float(term_structure_slope) >= 2.0
        and dte_val >= 2
        and (vix is None or float(vix) <= 16.0)
        and is_compressed
    ):
        chosen = "CALENDAR_SPREAD"
        mandate = "SPREAD_PREFERRED"
        free_roll_r = None
        rationale = (
            f"Compressed range + contango term structure (+{float(term_structure_slope):.2f}) -> "
            "CALENDAR_SPREAD (must close/roll before expiry day)."
        )

    # 4. Event shock / Ultra-compressed coil with low/moderate IV -> 1x2 Ratio Backspread
    elif (
        is_event_window
        and is_compressed
        and dte_val >= 2
        and (vix is None or float(vix) <= VIX_NORMAL_MAX)
    ):
        chosen = "RATIO_BACKSPREAD"
        mandate = "SPREAD_PREFERRED"
        free_roll_r = None
        rationale = (
            "Pre-event volatility compression -> 1x2 RATIO_BACKSPREAD for convex breakout tail."
        )

    # 5. Breakouts/Squeezes under chop, high VIX, or explicit spread mandate -> Debit Vertical
    # Fast scalps and 0DTE gamma unpins retain naked convexity unless explicitly mandated or VIX >= 19.0.
    elif (
        mandate_spread
        or (
            vix is not None
            and float(vix)
            >= (
                19.0
                if atype_u
                in ("0DTE_GAMMA_UNPIN", "GAMMA_UNPIN", "INDEX_MICRO_SCALP", "FNO_STOCK_MICRO_SCALP")
                else 17.0
            )
        )
        or (
            atype_u in ("ORB_BREAKOUT", "ORB_BREAKDOWN", "SQUEEZE_BREAKOUT")
            and "NEGATIVE" not in gex_u
        )
    ):
        chosen = "BEAR_PUT_SPREAD" if is_bear else "BULL_CALL_SPREAD"
        mandate = "HEDGED_SPREAD_MANDATORY" if mandate_spread else "SPREAD_PREFERRED"
        free_roll_r = None
        _vix_lbl = f"India VIX {float(vix):.1f}" if vix is not None else "VIX unavailable"
        if vix is not None and float(vix) >= 17.0:
            rationale = (
                f"Elevated IV ({_vix_lbl}) -> defined-risk {chosen} reduces vega/theta drag."
            )
        elif mandate_spread:
            rationale = (
                f"Risk-governor spread mandate ({_vix_lbl}) -> defined-risk {chosen} caps max loss."
            )
        else:
            rationale = f"Capped-momentum breakout regime ({_vix_lbl}) -> defined-risk {chosen}."

    spread_payload: Optional[dict[str, Any]] = None
    prov = "UNAVAILABLE"

    is_idx_valid = clean not in _INDEX_ROOTS or spot >= 5000.0
    if build_spread_preview and spot > 0 and is_idx_valid:
        spread_strategy = (
            chosen
            if chosen != "NAKED_OPTION"
            else ("BEAR_PUT_SPREAD" if is_bear else "BULL_CALL_SPREAD")
        )
        try:
            from engine.defined_risk_spreads import build_defined_risk_spread

            eff_iv = max(0.10, min(0.65, float(vix) / 100.0)) if (vix and float(vix) > 0) else 0.15
            # Keep bearish hint on Ratio Backspread / Calendar via primary_strike if absent
            eff_primary = primary_strike
            if (
                eff_primary is None
                and chosen in ("RATIO_BACKSPREAD", "CALENDAR_SPREAD")
                and is_bear
            ):
                eff_primary = round(spot * 0.995, 1)

            sp = build_defined_risk_spread(
                underlying=clean,
                spot_price=float(spot),
                strategy=spread_strategy,  # type: ignore[arg-type]
                iv=eff_iv,
                dte=max(1, dte_val),
                primary_strike=eff_primary,
                primary_premium=primary_premium
                if spread_strategy in ("BULL_CALL_SPREAD", "BEAR_PUT_SPREAD")
                else None,
                expiry_date=expiry_date,
                direction=dir_u,
            )
            if sp and sp.max_profit > 0 and sp.risk_reward_ratio >= 0.25:
                spread_payload = sp.to_dict()
                prov = str(sp.pricing_provenance or "BS_SYNTHETIC_ESTIMATE")
        except Exception as exc_sp:
            logger.debug(
                "[IndexPayoffRouter] Spread preview build skipped for %s: %s", clean, exc_sp
            )

    return PayoffRecommendation(
        underlying=clean,
        direction=dir_u,
        structure=chosen,
        rationale=rationale,
        execution_mandate=mandate,
        free_roll_trigger_r=free_roll_r,
        spread_payload=spread_payload,
        pricing_provenance=prov,
    )
