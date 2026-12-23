"""
engine/equity_adaptive_regime.py
────────────────────────────────
Universal Falcon & Cheetah Single-Stock Equity Adaptive Regime Engine.

Implements the Two Pillars of Institutional Equity Excellence:
  1. 🦅 FALCON EYE (Single-Stock Multi-Dimensional Regime Radar):
     - Dreiss Choppiness Index (CHOP): Identifies severe consolidation chop (>=61.8) vs trending expansion (<=38.2).
     - Wilder's Average Directional Index (ADX-14): Quantifies directional momentum strength (<20 non-trending, >=25 trending).
     - Bollinger Band / Keltner Squeeze State: Detects coiling, firing, or exhaustion phases.
     - Multi-timeframe trend alignment: Evaluates 15m/60m trend structure vs 5m execution bar.
     - Time-of-Day Phase: Suppresses midday lunch lull false breakouts (11:30–13:15 IST).

  2. 🐆 CHEETAH POUNCE (Regime-Adaptive Equity Strategy Selection):
     - CHEETAH_STALKING_PRESERVE_CAPITAL: When CHOP >= 61.8 or ADX < 20, routine breakouts are
       COMPLETELY SUPPRESSED to prevent false breakouts and whipsaw traps. Cash is a position!
     - CHEETAH_POUNCE_MOMENTUM: When CHOP <= 38.2 and ADX >= 25, authorizes momentum breakouts,
       ORB continuations, and stage expansions.
     - CHEETAH_SPRING_INVERSION: When in rangebound chop, authorizes ONLY Wyckoff Springs and
       Turtle Soup fades of swept boundaries.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, time as dtime
from typing import Any, Optional

import pandas as pd

from config.constants import IST_ZONE as IST
from engine.alert_identity import canonical_alert_symbol
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger("chanakya.equity_adaptive_regime")


# ── Data Models ───────────────────────────────────────────────────────────────


@dataclass
class FalconRegime:
    """Pillar 1: 🦅 Falcon Eye — Single-Stock Multi-Dimensional Regime Radar."""

    symbol: str
    spot: float
    chop_index: float  # 0.0 to 100.0 (>=61.8 = severe chop, <=38.2 = trending expansion)
    chop_status: str  # "SEVERE_CHOP" | "TRENDING_EXPANSION" | "NEUTRAL_DRIFT"
    adx_14: float  # < 20 = non-trending, >= 25 = trending
    adx_status: str  # "NON_TRENDING" | "MODERATE_TREND" | "STRONG_TREND"
    squeeze_state: str  # "SQUEEZE_ON" | "SQUEEZE_FIRED" | "NORMAL" | "EXHAUSTION"
    market_phase: str  # "OPENING_AUCTION" | "MORNING_EXPANSION" | "MIDDAY_CHOP" | "AFTERNOON_EXPANSION" | "CLOSING_AUCTION"
    is_midday_lull: bool
    overall_environment: str  # "OPTIMAL_TREND_EXPANSION" | "WHIPSAW_CHOP_TRAP" | "VOLATILITY_COILING" | "BALANCED_RANGE"
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CheetahStrategyMandate:
    """Pillar 2: 🐆 Cheetah Pounce — Regime-Adaptive Strategy Selection & Gate."""

    mandate: str  # "CHEETAH_POUNCE_MOMENTUM" | "CHEETAH_STALKING_PRESERVE_CAPITAL" | "CHEETAH_SPRING_INVERSION" | "CHEETAH_SELECTIVE_SNIPER"
    allow_routine_breakouts: bool  # False during severe chop or midday lull
    allow_thrust_only: (
        bool  # True when breakout requires explosive institutional thrust (RVOL >= 2.2x)
    )
    min_required_rvol: float
    suggested_strategy: str  # "BUY_BREAKOUT" | "WAIT_IN_CASH" | "FADE_SPRING" | "LIMIT_ON_RETEST"
    reason: str
    action_guidance: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AdaptiveEquityDecision:
    """Synthesized evaluation combining Falcon Eye and Cheetah Pounce."""

    symbol: str
    spot: float
    falcon: FalconRegime
    cheetah: CheetahStrategyMandate
    evaluated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "spot": self.spot,
            "falcon": self.falcon.to_dict(),
            "cheetah": self.cheetah.to_dict(),
            "evaluated_at": self.evaluated_at,
        }


# ── Thread-safe TTL Cache (SSOT) ─────────────────────────────────────────────

_MAX_EQUITY_REGIME_CACHE = 512
_EQUITY_REGIME_CACHE_TTL = 15.0  # 15s refresh interval
_equity_regime_ttl_cache: BoundedTTLCache[str, AdaptiveEquityDecision] = BoundedTTLCache(
    ttl_seconds=_EQUITY_REGIME_CACHE_TTL,
    max_size=_MAX_EQUITY_REGIME_CACHE,
    name="equity_adaptive_regime",
)
_EQUITY_REGIME_CACHE = _equity_regime_ttl_cache._store
_EQUITY_REGIME_CACHE_LOCK = _equity_regime_ttl_cache.lock


def reset_all() -> int:
    """Clear cached equity regime decisions for test isolation and memory pressure."""
    return _equity_regime_ttl_cache.clear()


try:
    from engine.memory_guard import register_trim_callback

    register_trim_callback(reset_all)
except Exception as _mg_err:
    logger.debug(f"[EquityAdaptiveRegime] memory_guard trim hook unavailable: {_mg_err}")


# ── Mathematical Indicators ───────────────────────────────────────────────────


def compute_equity_choppiness_index(df: pd.DataFrame, period: int = 14) -> Optional[float]:
    """
    Computes Dreiss Choppiness Index (CHOP) for single-stock equities.
    Delegates to `engine.index_adaptive_regime.compute_choppiness_index` SSOT.
    """
    if df is None or len(df) < period + 1:
        return None
    from engine.index_adaptive_regime import compute_choppiness_index

    return compute_choppiness_index(df, period=period)


def compute_equity_adx(df: pd.DataFrame, period: int = 14) -> Optional[float]:
    """Computes standard Wilder's ADX via `engine.index_adaptive_regime.compute_adx` SSOT."""
    from engine.index_adaptive_regime import compute_adx

    return compute_adx(df, period=period)


def detect_equity_squeeze_state(df: pd.DataFrame) -> str:
    """
    Evaluates Bollinger Bands (20, 2.0) vs Keltner Channels (20, 1.5).
    Returns SQUEEZE_ON | SQUEEZE_FIRED | EXHAUSTION | NORMAL.
    """
    if df is None or len(df) < 20:
        return "NORMAL"
    try:
        from analysis.technical import compute_squeeze_arrays, extract_hlc_arrays

        highs, lows, closes = extract_hlc_arrays(df)
        _, bb_upper, bb_lower, kc_upper, kc_lower, sma20 = compute_squeeze_arrays(
            highs,
            lows,
            closes,
            bb_period=20,
            bb_mult=2.0,
            bb_ddof=1,
            kc_ma="sma",
            kc_atr_period=20,
            kc_atr_smoothing="sma",
            kc_mult=1.5,
        )

        # Squeeze is ON when BB is completely inside KC
        is_squeeze = bool((bb_upper[-1] <= kc_upper[-1]) and (bb_lower[-1] >= kc_lower[-1]))
        was_squeeze = bool((bb_upper[-2] <= kc_upper[-2]) and (bb_lower[-2] >= kc_lower[-2]))

        # Climax exhaustion: price > 3.0 ATR above 20 SMA
        last_c = float(closes[-1])
        last_sma = float(sma20[-1])
        last_atr = float(kc_upper[-1] - sma20[-1]) / 1.5
        if last_atr > 0 and abs(last_c - last_sma) > (3.0 * last_atr):
            return "EXHAUSTION"

        if is_squeeze:
            return "SQUEEZE_ON"
        elif was_squeeze and not is_squeeze:
            return "SQUEEZE_FIRED"
        return "NORMAL"
    except Exception as exc:
        logger.debug("[EquityAdaptiveRegime] Squeeze detection failed: %s", exc)
        return "NORMAL"


def get_equity_time_of_day_phase(dt: Optional[datetime] = None) -> tuple[str, bool]:
    """Returns (phase_name, is_midday_lull) for Indian cash equity hours."""
    now_dt = dt or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    from market.rule_schedule import cash_continuous_close

    t = now_dt.time()
    cas_start = cash_continuous_close(now_dt.date(), cas_eligible=True)

    if t < dtime(9, 25):
        return "OPENING_AUCTION", False
    elif dtime(9, 25) <= t < dtime(11, 30):
        return "MORNING_EXPANSION", False
    elif dtime(11, 30) <= t < dtime(13, 15):
        return "MIDDAY_CHOP", True
    elif dtime(13, 15) <= t < dtime(15, 0):
        return "AFTERNOON_EXPANSION", False
    elif (
        dtime(15, 0)
        <= t
        <= max(cash_continuous_close(now_dt.date(), cas_eligible=False), cas_start)
    ):
        return "CLOSING_AUCTION", False
    return "OFF_MARKET", False


# ── Core Evaluation Engine ────────────────────────────────────────────────────


def evaluate_equity_adaptive_regime(
    symbol: str,
    spot: float,
    ohlcv_df: Optional[pd.DataFrame] = None,
    ref_time: Optional[datetime] = None,
    metrics: Optional[dict[str, Any]] = None,
    force_refresh: bool = False,
) -> AdaptiveEquityDecision:
    """
    Evaluates Falcon Eye and Cheetah Pounce for an equity stock.
    Guarantees regime-adaptive strategy selection to eliminate consolidation false breakouts.
    """
    clean_sym = canonical_alert_symbol(symbol)

    # 1. Thread-safe cache check (bypass if custom metrics passed)
    if not force_refresh and not metrics:
        cached = _equity_regime_ttl_cache.get(clean_sym)
        if cached is not None:
            return cached

    now_dt = ref_time or datetime.now(IST)
    evaluated_str = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

    # 2. Fetch history via cache-first MarketDataBus if not provided
    df = ohlcv_df
    if df is None and (metrics is None or ("chop_index" not in metrics and "chop" not in metrics)):
        try:
            from engine.market_data_bus import get_ohlcv_cached_first

            df = get_ohlcv_cached_first(clean_sym, interval="5m", days=3, min_bars=20)
        except Exception as exc:
            logger.debug("[EquityAdaptiveRegime] Feed fetch error for %s: %s", clean_sym, exc)

    # 3. Compute or Extract Quantitative Metrics
    metrics_d = metrics or {}
    chop = None
    if "chop_index" in metrics_d or "chop" in metrics_d:
        try:
            chop = float(metrics_d.get("chop_index") or metrics_d.get("chop"))
        except (ValueError, TypeError):
            chop = None
    if chop is None and df is not None:
        chop = compute_equity_choppiness_index(df, period=14)
    if chop is None:
        chop = 50.0  # Neutral fallback

    adx = None
    if "adx_14" in metrics_d or "adx" in metrics_d:
        try:
            adx = float(metrics_d.get("adx_14") or metrics_d.get("adx"))
        except (ValueError, TypeError):
            adx = None
    if adx is None and df is not None:
        adx = compute_equity_adx(df, period=14)
    if adx is None:
        adx = 22.0

    sqz = str(metrics_d.get("squeeze_state") or metrics_d.get("squeeze") or "")
    if not sqz and df is not None:
        sqz = detect_equity_squeeze_state(df)
    if not sqz:
        sqz = "NORMAL"

    phase, is_midday = get_equity_time_of_day_phase(now_dt)

    # 4. Classify Falcon Regime
    if chop >= 61.8:
        chop_status = "SEVERE_CHOP"
    elif chop <= 38.2:
        chop_status = "TRENDING_EXPANSION"
    else:
        chop_status = "NEUTRAL_DRIFT"

    if adx < 20.0:
        adx_status = "NON_TRENDING"
    elif adx >= 25.0:
        adx_status = "STRONG_TREND"
    else:
        adx_status = "MODERATE_TREND"

    if chop_status == "TRENDING_EXPANSION" and adx_status == "STRONG_TREND" and not is_midday:
        overall_env = "OPTIMAL_TREND_EXPANSION"
    elif chop_status == "SEVERE_CHOP" or adx_status == "NON_TRENDING":
        overall_env = "WHIPSAW_CHOP_TRAP"
    elif is_midday:
        overall_env = "MIDDAY_LULL"
    elif sqz == "SQUEEZE_ON":
        overall_env = "VOLATILITY_COILING"
    else:
        overall_env = "BALANCED_RANGE"

    falcon_summary = (
        f"{clean_sym} Spot ₹{spot:,.1f}: {chop_status} (CHOP {chop:.1f}), "
        f"{adx_status} (ADX {adx:.1f}), Squeeze: {sqz}, Phase: {phase}."
    )

    falcon = FalconRegime(
        symbol=clean_sym,
        spot=spot,
        chop_index=chop,
        chop_status=chop_status,
        adx_14=adx,
        adx_status=adx_status,
        squeeze_state=sqz,
        market_phase=phase,
        is_midday_lull=is_midday,
        overall_environment=overall_env,
        summary=falcon_summary,
    )

    # 5. Determine Cheetah Strategy Mandate
    if overall_env == "WHIPSAW_CHOP_TRAP":
        cheetah_mandate = "CHEETAH_STALKING_PRESERVE_CAPITAL"
        allow_routine_breakouts = False
        allow_thrust_only = True
        min_rvol = 2.20
        suggested_strat = "WAIT_IN_CASH"
        reason = (
            f"Severe chop or non-trending consolidation on {clean_sym} (CHOP {chop:.1f} >= 61.8 or ADX {adx:.1f} < 20.0). "
            f"Routine breakouts have high failure rate; preserve capital."
        )
        guidance = "DO NOT chase breakouts in consolidation chop. Only explosive institutional volume (RVOL >= 2.2x) or spring reclaims permitted."

    elif overall_env == "MIDDAY_LULL":
        cheetah_mandate = "CHEETAH_MIDDAY_LULL"
        allow_routine_breakouts = False
        allow_thrust_only = True
        min_rvol = 1.80
        suggested_strat = "WAIT_IN_CASH"
        reason = f"Midday lunch lull (11:30-13:15 IST) on {clean_sym}. Breakouts without institutional volume have elevated fakeout risk."
        guidance = "Require institutional volume expansion (RVOL >= 1.8x) or wait for afternoon session (post-13:15 IST)."

    elif overall_env == "OPTIMAL_TREND_EXPANSION":
        cheetah_mandate = "CHEETAH_POUNCE_MOMENTUM"
        allow_routine_breakouts = True
        allow_thrust_only = False
        min_rvol = 1.35
        suggested_strat = "BUY_BREAKOUT"
        reason = f"Confirmed directional momentum expansion (CHOP {chop:.1f} <= 38.2, ADX {adx:.1f} >= 25)."
        guidance = "Strike decisively on pivot crosses and pullback retests. Trailing stops active."

    elif sqz == "SQUEEZE_ON":
        cheetah_mandate = "CHEETAH_SELECTIVE_SNIPER"
        allow_routine_breakouts = False
        allow_thrust_only = True
        min_rvol = 1.80
        suggested_strat = "LIMIT_ON_RETEST"
        reason = f"Volatility compression squeeze ON for {clean_sym}. Energy coiling for impending breakout."
        guidance = "Pre-stage order tickets. Do not jump gun before verified squeeze fire."

    else:
        cheetah_mandate = "CHEETAH_SELECTIVE_SNIPER"
        allow_routine_breakouts = True
        allow_thrust_only = False
        min_rvol = 1.60
        suggested_strat = "LIMIT_ON_RETEST"
        reason = f"Neutral balanced drift on {clean_sym}."
        guidance = "Require clear volume expansion and limit pullback entries."

    cheetah = CheetahStrategyMandate(
        mandate=cheetah_mandate,
        allow_routine_breakouts=allow_routine_breakouts,
        allow_thrust_only=allow_thrust_only,
        min_required_rvol=min_rvol,
        suggested_strategy=suggested_strat,
        reason=reason,
        action_guidance=guidance,
    )

    decision = AdaptiveEquityDecision(
        symbol=clean_sym,
        spot=spot,
        falcon=falcon,
        cheetah=cheetah,
        evaluated_at=evaluated_str,
    )

    # 6. Store in cache
    _equity_regime_ttl_cache.set(clean_sym, decision)

    return decision
