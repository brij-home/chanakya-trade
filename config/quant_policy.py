"""config/quant_policy.py — Effective-dated Quantitative, Macro & Liquidity Policy SSOT.

Single authoritative owner for cross-module thresholds so detectors, gates,
risk sizing, options pricing, and regime classification share identical definitions.

All regulatory and macro entries carry explicit effective dates and primary sources:
  - RBI MPC (Dec 2–4, 2026): Repo 6.00%, SDF 5.75%, MSF 6.25%, 91d T-bill ~6.12%
    (6.11% late Dec 2026), 10Y G-Sec ~7.22% -> ~7.29% on 29 Dec 2026 (rbi.org.in).
  - SEBI CAS Overhaul (Oct 15, 2026; eff. Dec 7, 2026; Phase 2 eff. Feb 8, 2027).
  - BSE Notice 20260930-58 / NSE 134/2026 (SENSEX 20->25 Jan 2027+).
  - BSE Notices 20261217-21 & 20261217-22 (eff. Jan 1, 2027 cash/options fee update).
  - FYERS Notice Board (eff. Dec 24, 2026 Prime API brokerage ₹15->₹10).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

from config.constants import IST


@dataclass(frozen=True)
class MacroRateSnapshot:
    effective_date: date
    repo_rate: float
    tbill_91d: float
    gsec_10y_pct: float
    source: str


_MACRO_RATE_SCHEDULE: tuple[MacroRateSnapshot, ...] = (
    MacroRateSnapshot(
        effective_date=date(2026, 12, 29),
        repo_rate=0.0600,
        tbill_91d=0.0611,
        gsec_10y_pct=7.29,
        source="RBI 91d T-bill & 10Y G-Sec closing curve, 29 Dec 2026 (rbi.org.in / CCIL)",
    ),
    MacroRateSnapshot(
        effective_date=date(2026, 12, 4),
        repo_rate=0.0600,
        tbill_91d=0.0612,
        gsec_10y_pct=7.22,
        source="RBI MPC Dec 2-4, 2026 (rbi.org.in)",
    ),
    MacroRateSnapshot(
        effective_date=date(2026, 1, 1),
        repo_rate=0.0550,
        tbill_91d=0.0565,
        gsec_10y_pct=6.95,
        source="Historical pre-Dec-2026 baseline",
    ),
)


def get_macro_rates(as_of: Optional[date] = None) -> MacroRateSnapshot:
    """Return effective-dated RBI benchmark rates as of ``as_of`` (IST today by default)."""
    ref = as_of or datetime.now(IST).date()
    for snap in _MACRO_RATE_SCHEDULE:
        if ref >= snap.effective_date:
            return snap
    return _MACRO_RATE_SCHEDULE[-1]


def get_risk_free_rate(as_of: Optional[date] = None) -> float:
    """Return annualized decimal risk-free rate (91-day T-bill proxy) for option pricing."""
    return get_macro_rates(as_of).tbill_91d


# ── Unified Regime Bands (Single Source across Policy, Gates & Sizing) ────────

VIX_COMPRESSED_MAX: float = 12.5
VIX_NORMAL_MAX: float = 17.5
VIX_ELEVATED_MAX: float = 24.0
VIX_SPIKE_PCT_INTRADAY: float = 5.0
VIX_REGIME_HYSTERESIS: float = 0.30


def classify_vix_regime_with_hysteresis(
    vix: Optional[float],
    *,
    prev_regime: Optional[str] = None,
    hysteresis: float = VIX_REGIME_HYSTERESIS,
) -> tuple[str, Optional[float], bool]:
    """Hysteresis-aware India VIX regime classifier built on the canonical policy bands.

    Returns ``(regime, vix_value, is_unavailable)`` where ``regime`` is one of:
      - ``VIX_UNAVAILABLE`` (missing/non-positive/non-finite VIX — fail closed)
      - ``LOW_VIX``         (< VIX_COMPRESSED_MAX = 12.5; theta-drag / defined-risk spreads)
      - ``NORMAL_VIX``      ([12.5, 17.5]; standard directional momentum)
      - ``ELEVATED_VIX``    ((17.5, 24.0]; wider stops / defined-risk spreads)
      - ``CRISIS_VIX``      (> 24.0; deep ITM or defined-risk spreads, size haircut)

    When ``prev_regime`` is supplied, a boundary must be crossed by ``hysteresis``
    points before transitioning, preventing regime flip-flopping on noisy 1m prints.
    """
    import math

    if vix is None:
        return "VIX_UNAVAILABLE", None, True
    try:
        val = float(vix)
    except (TypeError, ValueError):
        return "VIX_UNAVAILABLE", None, True
    if not math.isfinite(val) or val <= 0.0:
        return "VIX_UNAVAILABLE", None, True

    h = max(0.0, float(hysteresis))
    prev = str(prev_regime or "").upper().strip()
    if prev == "LOW_VIX":
        if val < (VIX_COMPRESSED_MAX + h):
            return "LOW_VIX", val, False
    elif prev == "NORMAL_VIX":
        if (VIX_COMPRESSED_MAX - h) <= val <= (VIX_NORMAL_MAX + h):
            return "NORMAL_VIX", val, False
    elif prev == "ELEVATED_VIX":
        if (VIX_NORMAL_MAX - h) < val <= (VIX_ELEVATED_MAX + h):
            return "ELEVATED_VIX", val, False
    elif prev == "CRISIS_VIX":
        if val > (VIX_ELEVATED_MAX - h):
            return "CRISIS_VIX", val, False

    if val < VIX_COMPRESSED_MAX:
        return "LOW_VIX", val, False
    if val <= VIX_NORMAL_MAX:
        return "NORMAL_VIX", val, False
    if val <= VIX_ELEVATED_MAX:
        return "ELEVATED_VIX", val, False
    return "CRISIS_VIX", val, False


ADX_CHOP_MAX: float = 18.0
ADX_STRONG_TREND_MIN: float = 25.0
CHOP_TRENDING_MAX: float = 38.2
CHOP_SEVERE_MIN: float = 61.8

# ── Option Liquidity, Microstructure & Expectancy Policy ─────────────────────

MIN_OPTION_TURNOVER_CR_INDEX: float = 10.0
MIN_OPTION_TURNOVER_CR_STOCK: float = 2.0
MIN_OPTION_VOL_OI_RATIO: float = 1.0

MAX_OPTION_SPREAD_PCT_INDEX: float = 2.5
MAX_OPTION_SPREAD_PCT_STOCK: float = 4.5

VPIN_TOXIC_VETO: float = 0.70
ADR_EXHAUSTION_PCT: float = 85.0
WIDE_CPR_PCT_FALLBACK: float = 0.40
WIDE_CPR_PERCENTILE_MIN: float = 75.0
MIN_NET_RR_ASYMMETRIC: float = 3.0
MIN_NET_RR_INTRADAY_FLOOR: float = 1.50
MAX_OPTION_RISK_PCT_OF_PREMIUM: float = 28.0
MAX_SPOT_RISK_FRAC_EXPECTED_MOVE: float = 0.35
BENCHMARK_HEADWIND_VETO_PCT: float = 0.50

# ── Canonical OI-PCR Interpretation Bands (Single Source for agent/ & engine/) ─
PCR_EXTREME_CALL_HEAVY: float = 0.55
PCR_CALL_WRITING_MAX: float = 0.85
PCR_PUT_WRITING_MIN: float = 1.15
PCR_EXTREME_PUT_HEAVY: float = 1.50


def interpret_oi_pcr(
    pcr: Optional[float],
    *,
    is_index: bool = True,
) -> tuple[str, int, str, str]:
    """Single-source OI Put-Call Ratio interpretation (eliminates sign inversions).

    Returns ``(regime_label, score_bias, verdict, explanation)`` where:
      - ``score_bias`` is in [-25, +25]
      - ``verdict`` is one of ``BULLISH``, ``BEARISH``, ``NEUTRAL``, ``UNAVAILABLE``
    Note: Public OI cannot prove dealer inventory direction; labels represent
    standard Indian F&O put/call writing pressure bands with extreme-zone caution.
    """
    if pcr is None or pcr <= 0:
        return ("UNAVAILABLE", 0, "UNAVAILABLE", "OI PCR unavailable or zero.")
    val = float(pcr)
    scope = "index" if is_index else "stock"
    if val >= PCR_EXTREME_PUT_HEAVY:
        return (
            "EXTREME_PUT_HEAVY",
            10,
            "BULLISH",
            f"PCR {val:.2f} (heavy {scope} put base; bullish floor with overbought exhaustion caution)",
        )
    if val >= PCR_PUT_WRITING_MIN:
        return (
            "PUT_WRITING_SUPPORT",
            20,
            "BULLISH",
            f"PCR {val:.2f} (healthy {scope} put-writing support)",
        )
    if val <= PCR_EXTREME_CALL_HEAVY:
        return (
            "EXTREME_CALL_HEAVY",
            -10,
            "BEARISH",
            f"PCR {val:.2f} (heavy {scope} call overhang; bearish pressure with short-covering snapback risk)",
        )
    if val <= PCR_CALL_WRITING_MAX:
        return (
            "CALL_WRITING_PRESSURE",
            -20,
            "BEARISH",
            f"PCR {val:.2f} (call-writing resistance overhead)",
        )
    return (
        "BALANCED_OI",
        0,
        "NEUTRAL",
        f"PCR {val:.2f} (balanced {scope} put/call OI)",
    )


# ── GG4 Calibrated Multi-Leg Spread Policy (280-expiry DuckDB lake ablation) ──
# S2_PM_PB_CR SL 0.70x dominated 0.55x and 0.90x across PF (1.584), Sharpe (1.265),
# DSR-L/LS (0.435/0.447), portfolio DSR-L (0.907), and LightGBM BSS_causal (+0.0091).
S2_SL_CREDIT_MULT: float = 0.70

# Multi-leg net-credit TCO discipline: block penny-wing condors/flies whose total round-trip
# brokerage + Apr-2026 STT + tick spread consumes >12.5% of gross credit (credit / TCO < 8x).
MIN_SPREAD_CREDIT_TO_TCO_RATIO: float = 8.0
MIN_SPREAD_SHORT_LEG_PREMIUM: float = 5.0
MIN_SPREAD_LONG_WING_PREMIUM: float = 2.0


def get_min_spread_long_wing_premium() -> float:
    """Return minimum acceptable protective BUY-wing premium (INR) to block dust-wing brokerage drag."""
    import os

    raw = os.environ.get("GG4_MIN_LONG_WING_PREMIUM", "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0.0:
                return val
        except ValueError:
            pass
    return MIN_SPREAD_LONG_WING_PREMIUM


def get_min_spread_credit_to_tco_ratio() -> float:
    """Return minimum acceptable net_credit / est_roundtrip_tco ratio for credit spreads."""
    import os

    raw = os.environ.get("GG4_MIN_CREDIT_TO_TCO_RATIO", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return MIN_SPREAD_CREDIT_TO_TCO_RATIO


# ── Orthogonal DTE>=1 GAMMA_BLAST 30m Carry Sleeve (Default-OFF SHADOW Flag) ──
# Deduplicated 280-expiry check (GG4=356 exact; t=4, w=0.35 cuts DD 10.5% -> 6.49%, PF 1.556,
# Sharpe 3.00, 1.5x stress PF 1.544; DSR-L 0.932-0.944 / DSR-LS 0.876-0.890 vs M=4).
GAMMA_BLAST_30M_MIN_DTE: int = 1
GAMMA_BLAST_30M_LONG_DELTA: float = 0.60
GAMMA_BLAST_30M_SHORT_DELTA: float = 0.25
GAMMA_BLAST_30M_SL_FRAC: float = 0.55
GAMMA_BLAST_30M_TP_MULT: float = 2.35
GAMMA_BLAST_30M_TRAIL_BARS: int = 4
GAMMA_BLAST_30M_RISK_WEIGHT: float = 0.35


def is_gamma_blast_carry_enabled() -> bool:
    """Default-OFF feature flag guarding SHADOW-only GAMMA_BLAST_30M_CARRY emission."""
    import os

    return str(os.environ.get("GAMMA_BLAST_30M_CARRY_ENABLED", "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


# ── MWPL FutEq Ban-Approach Tiers (market/fno_ban.py SSOT) ───────────────────

MWPL_WATCH_PCT: float = 60.0
MWPL_ELEVATED_PCT: float = 75.0
MWPL_IMMINENT_PCT: float = 85.0
MWPL_BAN_ENTRY_PCT: float = 95.0
MWPL_BAN_EXIT_PCT: float = 80.0

# ── Canonical Intraday Regime Windows (HHMM IST; close cutoffs via rule_schedule) ─

OPENING_STABILIZATION_END_HHMM: int = 925
MIDDAY_LULL_START_HHMM: int = 1130
MIDDAY_LULL_END_HHMM: int = 1315


def classify_vix_regime(vix: Optional[float]) -> str:
    """Classify India VIX using the single canonical policy table (fail-closed on missing)."""
    if vix is None or vix <= 0:
        return "UNAVAILABLE"
    if vix < VIX_COMPRESSED_MAX:
        return "LOW_VOL_COMPRESSED"
    if vix <= VIX_NORMAL_MAX:
        return "NORMAL"
    if vix <= VIX_ELEVATED_MAX:
        return "ELEVATED"
    return "EXTREME_TAIL"


def compute_spread_mandate_spot_limit(
    spot: float,
    *,
    daily_iv_decimal: Optional[float] = None,
    atr_daily: Optional[float] = None,
    live_vix: Optional[float] = None,
) -> Optional[float]:
    """Volatility-normalized max spot SL distance before mandating a defined-risk spread.

    Replaces static 55/125 pt literals with 0.35x expected daily move across all indices/stocks.
    Returns None when neither IV, VIX, nor ATR is available (caller checks option risk % directly).
    """
    if spot <= 0:
        return None
    expected_move: Optional[float] = None
    if daily_iv_decimal is not None and daily_iv_decimal > 0:
        expected_move = spot * daily_iv_decimal
    elif atr_daily is not None and atr_daily > 0:
        expected_move = atr_daily
    elif live_vix is not None and live_vix > 0:
        import math

        expected_move = spot * (float(live_vix) / (100.0 * math.sqrt(252.0)))
    if expected_move is None or expected_move <= 0:
        return None
    return round(expected_move * MAX_SPOT_RISK_FRAC_EXPECTED_MOVE, 2)


def is_option_spread_acceptable(
    bid: float,
    ask: float,
    *,
    is_index: bool,
    expected_move_to_t1: Optional[float] = None,
) -> bool:
    """Validate two-sided bid/ask spread against policy cap and (optionally) target reward."""
    if bid <= 0 or ask < bid:
        return False
    mid = 0.5 * (bid + ask)
    if mid <= 0:
        return False
    spread_pct = ((ask - bid) / mid) * 100.0
    cap = MAX_OPTION_SPREAD_PCT_INDEX if is_index else MAX_OPTION_SPREAD_PCT_STOCK
    if spread_pct > cap:
        return False
    if expected_move_to_t1 is not None and expected_move_to_t1 > 0:
        return (ask - bid) <= (0.08 * expected_move_to_t1)
    return True
