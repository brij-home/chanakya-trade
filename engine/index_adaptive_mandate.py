"""
engine/index_adaptive_mandate.py
────────────────────────────────
Pillar 2 (Tiger Stalking Strategy Mandate) extracted from
`engine/index_adaptive_regime.py` to keep both modules cleanly under 800 lines.
"""

from __future__ import annotations

from typing import Any


def evaluate_tiger_mandate(
    eagle: Any,
    is_institutional_thrust: bool = False,
    is_liquidity_sweep: bool = False,
) -> Any:
    """
    Determines the operational trading mandate under the Tiger Stalking discipline.

    Rules:
      1. Institutional Expansion Thrust: Tiger Pounces immediately regardless of chop.
      2. Midday Theta Window (11:30 - 13:15 IST) or Severe Chop (CHOP >= 58 or ADX < 18):
         STALK ONLY. Suppress routine breakout setups to prevent whipsaw bleeding!
      3. Extreme Range Boundary Sweep (Turtle Soup): Allow boundary fades back to VWAP.
      4. Strong Trend: Execute Momentum Breakout & Retest cleanly.
    """
    from engine.index_adaptive_regime import TigerStrategyMandate

    # Rule 1: Exceptional Institutional Thrust Override — The Tiger Pounces!
    if is_institutional_thrust:
        return TigerStrategyMandate(
            mandate="MOMENTUM_EXPANSION",
            allow_routine_breakouts=True,
            allow_thrust_only=False,
            suggested_strategy="BUY_MOMENTUM",
            reason="🚀 Verified Institutional Expansion Thrust: High-velocity volume & ATR expansion ignited.",
            action_guidance="Tiger Pounce: Instant execution authorized with tight structural invalidation.",
        )

    # Rule 2: Liquidity Sweep of extreme boundaries in chop — Turtle Soup Reversal
    if is_liquidity_sweep and (eagle.chop_status == "SEVERE_CHOP" or eagle.is_midday_chop_window):
        return TigerStrategyMandate(
            mandate="TURTLE_SOUP_RANGE_FADE",
            allow_routine_breakouts=False,
            allow_thrust_only=False,
            suggested_strategy="FADE_BOUNDARY",
            reason="⚡ Range Boundary Sweep (Turtle Soup): False breakout rejected with absorption wick.",
            action_guidance="Execute mean-reversion scalp back to VWAP with stop just beyond the sweep wick.",
        )

    # Rule 3: Tiger Stalking & Capital Preservation Filter (Midday Lull or Severe Chop)
    _chop_hi = eagle.chop_index is not None and eagle.chop_index >= 58.0
    _adx_lo = eagle.adx_14 is not None and eagle.adx_14 < 18.0
    if eagle.is_midday_chop_window or _chop_hi or _adx_lo:
        reason_parts = []
        if eagle.is_midday_chop_window:
            reason_parts.append("Midday Lull Window (11:30–13:15 IST) theta sink")
        if _chop_hi and eagle.chop_index is not None:
            reason_parts.append(f"Choppiness Index elevated ({eagle.chop_index:.1f} >= 58.0)")
        if _adx_lo and eagle.adx_14 is not None:
            reason_parts.append(f"ADX directional strength depleted ({eagle.adx_14:.1f} < 18.0)")
        if eagle.heavyweights_alignment == "POLARIZED_DIVIDED":
            reason_parts.append("Heavyweights in tug-of-war polarization")

        combined_reason = "; ".join(reason_parts)
        return TigerStrategyMandate(
            mandate="TIGER_STALKING_PRESERVE_CAPITAL",
            allow_routine_breakouts=False,
            allow_thrust_only=True,
            suggested_strategy="WAIT_IN_CASH",
            reason=combined_reason,
            action_guidance=(
                "🐅 Tiger Stalking: Market in non-trending / chop duration. "
                "Routine breakout entries suspended to prevent whipsaw bleeding. "
                "Wait patiently for verified institutional expansion thrust or range boundary sweep."
            ),
        )

    # Rule 4: Low VIX Mandatory Spreads (when market is active/trending, naked buying is prohibited)
    if eagle.vix_regime == "LOW_VIX_THETA_BURDEN":
        return TigerStrategyMandate(
            mandate="DEFINED_RISK_SPREAD_ONLY",
            allow_routine_breakouts=True,
            allow_thrust_only=False,
            suggested_strategy="HEDGED_SPREAD",
            reason="🛡️ Low-VIX Regime (India VIX < 13.0): Naked option buying prohibited due to theta decay.",
            action_guidance="Execute defined-risk vertical debit spread only (Bull Call / Bear Put Spread).",
        )

    # Rule 5: Healthy Trending Phase
    if (
        eagle.chop_status == "TRENDING_EXPANSION"
        or (eagle.adx_14 is not None and eagle.adx_14 >= 24.0)
        or eagle.multi_tf.bias in ("BULLISH_ALIGNED", "BEARISH_ALIGNED")
    ):
        _chop_s = f"{eagle.chop_index:.1f}" if eagle.chop_index is not None else "N/A"
        _adx_s = f"{eagle.adx_14:.1f}" if eagle.adx_14 is not None else "N/A"
        return TigerStrategyMandate(
            mandate="MOMENTUM_EXPANSION",
            allow_routine_breakouts=True,
            allow_thrust_only=False,
            suggested_strategy="BUY_MOMENTUM",
            reason=f"Strong Trending Expansion (CHOP={_chop_s}, ADX={_adx_s}, Multi-TF={eagle.multi_tf.bias})",
            action_guidance="Eagle Eye confirms directional impulse. Execute on OTE pullback with asymmetric targets.",
        )

    # Rule 6: Normal Adaptive Mode
    return TigerStrategyMandate(
        mandate="NORMAL_ADAPTIVE",
        allow_routine_breakouts=True,
        allow_thrust_only=False,
        suggested_strategy="SELECTIVE_SNIPER",
        reason="Normal market fluidity; standard confluence checks active.",
        action_guidance="Execute only with verified OTE pullback limit and strict zero-chase discipline.",
    )
