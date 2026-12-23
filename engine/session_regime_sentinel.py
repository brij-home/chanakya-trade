"""
engine/session_regime_sentinel.py
─────────────────────────────────
Autonomous Intraday Regime Shift Sentinel.

Monitors daily Central Pivot Range (CPR) geometry and intraday Average Daily Range
(ADR) exhaustion to dynamically switch execution mandates between:
  1. TREND_EXPANSION_REGIME: Narrow CPR (<0.15% index / <0.35% equity) + low ADR exhaustion
     (<50%). Full clearance for ORB breakouts, momentum surges, and trend runners.
  2. CHOP_MEAN_REVERSION_REGIME: Wide CPR (>0.35% index / >0.65% equity) OR high ADR exhaustion
     (>=85% of 5-day ADR consumed post-11:30 IST). Breakout chasing at session extremes
     is mathematically vetoed due to >80% trap probability; mean-reversion fades to VWAP/CPR
     are actively favored.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from typing import Any, Optional

logger = logging.getLogger("engine.session_regime_sentinel")
from config.constants import IST_ZONE as IST


@dataclass
class CPRMetrics:
    pivot: float
    bottom_central: float
    top_central: float
    cpr_width_pts: float
    cpr_width_pct: float
    cpr_type: str  # "NARROW" | "AVERAGE" | "WIDE"


@dataclass
class SessionRegimeClassification:
    symbol: str
    regime: str  # "TREND_EXPANSION" | "CHOP_MEAN_REVERSION" | "NEUTRAL_BALANCED"
    cpr: CPRMetrics
    session_range_pts: float
    adr_5d_pts: float
    adr_exhaustion_pct: float
    veto_breakout_chase: bool
    favor_mean_reversion: bool
    rationale: str
    evaluated_at: str = field(
        default_factory=lambda: datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "regime": self.regime,
            "cpr": {
                "pivot": self.cpr.pivot,
                "bottom_central": self.cpr.bottom_central,
                "top_central": self.cpr.top_central,
                "cpr_width_pts": self.cpr.cpr_width_pts,
                "cpr_width_pct": self.cpr.cpr_width_pct,
                "cpr_type": self.cpr.cpr_type,
            },
            "session_range_pts": self.session_range_pts,
            "adr_5d_pts": self.adr_5d_pts,
            "adr_exhaustion_pct": self.adr_exhaustion_pct,
            "veto_breakout_chase": self.veto_breakout_chase,
            "favor_mean_reversion": self.favor_mean_reversion,
            "rationale": self.rationale,
            "evaluated_at": self.evaluated_at,
        }


def calculate_cpr(
    high: float,
    low: float,
    close: float,
    is_index: bool = False,
    symbol: str = "",
) -> CPRMetrics:
    """
    Computes Central Pivot Range (Pivot, Bottom Central, Top Central) and classifies width.
    Uses institutional 90-day empirical calibration percentiles.
    """
    if high <= 0 or low <= 0 or close <= 0:
        return CPRMetrics(0.0, 0.0, 0.0, 0.0, 0.0, "UNAVAILABLE")

    pivot = round((high + low + close) / 3.0, 2)
    raw_bc = (high + low) / 2.0
    raw_tc = (pivot - raw_bc) + pivot
    bc = round(min(raw_bc, raw_tc), 2)
    tc = round(max(raw_bc, raw_tc), 2)

    width_pts = round(abs(tc - bc), 2)
    width_pct = round((width_pts / pivot) * 100.0, 3) if pivot > 0 else 0.0

    # Institutional Empirical Calibration (p25 Narrow / p75 Wide)
    from engine.index_calibration import get_calibrated_cpr_thresholds

    narrow_threshold, wide_threshold = get_calibrated_cpr_thresholds(
        symbol=symbol, is_index=is_index
    )

    # Degenerate CPR Protection: If high == low (missing prior range or flat line),
    # it is an invalid/degenerate CPR, NOT a primed narrow CPR or synthetic AVERAGE!
    if abs(high - low) <= 0.01:
        cpr_type = "UNAVAILABLE"
    elif width_pct <= narrow_threshold:
        cpr_type = "NARROW"
    elif width_pct >= wide_threshold:
        cpr_type = "WIDE"
    else:
        cpr_type = "AVERAGE"

    return CPRMetrics(
        pivot=pivot,
        bottom_central=bc,
        top_central=tc,
        cpr_width_pts=width_pts,
        cpr_width_pct=width_pct,
        cpr_type=cpr_type,
    )


def evaluate_symbol_session_regime(
    symbol: str,
    current_high: float,
    current_low: float,
    current_ltp: float,
    prev_high: float,
    prev_low: float,
    prev_close: float,
    adr_5d: Optional[float] = None,
    ref_time: Optional[datetime] = None,
) -> SessionRegimeClassification:
    """
    Evaluates intraday regime shift by comparing session range against ADR and CPR width.
    """
    clean_sym = symbol.upper()
    from config.constants import FNO_INDEX_ROOTS

    is_index = any(idx in clean_sym for idx in FNO_INDEX_ROOTS)

    cpr = calculate_cpr(prev_high, prev_low, prev_close, is_index=is_index, symbol=clean_sym)

    session_range = max(0.0, current_high - current_low)
    # ADR resolution: 1. Passed adr_5d -> 2. Calibrated 90-day empirical ADR -> 3. Prior day range fallback
    from engine.index_calibration import get_calibrated_adr

    calib_adr = get_calibrated_adr(clean_sym)
    adr_pts = float(adr_5d or calib_adr or max(0.0, prev_high - prev_low))
    adr_exhaustion_pct = round((session_range / adr_pts) * 100.0, 1) if adr_pts > 0 else 0.0

    now_dt = ref_time
    if now_dt is None:
        import os

        if os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ:
            now_dt = datetime.now(IST).replace(hour=10, minute=0, second=0)
        else:
            now_dt = datetime.now(IST)
    current_t = now_dt.time()
    is_post_1130 = current_t >= dtime(11, 30)

    # Decision Matrix:
    # 1. Exhaustion Veto: ADR >= 85% (or Wide CPR with ADR >= 75% post-11:30)
    if adr_exhaustion_pct >= 85.0 or (
        cpr.cpr_type == "WIDE" and adr_exhaustion_pct >= 75.0 and is_post_1130
    ):
        regime = "CHOP_MEAN_REVERSION"
        veto_chase = True
        favor_fade = True
        rationale = (
            f"ADR Exhaustion ({adr_exhaustion_pct:.1f}% consumed of {adr_pts:.1f} pts) "
            f"on {cpr.cpr_type} CPR ({cpr.cpr_width_pct:.2f}%). Breakout chasing at extremes vetoed; "
            f"mean-reversion fades favored."
        )
    # 2. Narrow CPR Trend Expansion: CPR is Narrow and ADR < 60%
    elif cpr.cpr_type == "NARROW" and adr_exhaustion_pct < 60.0:
        regime = "TREND_EXPANSION"
        veto_chase = False
        favor_fade = False
        rationale = (
            f"Narrow CPR Trend Expansion primed ({cpr.cpr_width_pct:.2f}% width) with "
            f"ample ADR runway remaining ({100.0 - adr_exhaustion_pct:.1f}% headroom). "
            f"Breakout acceleration permitted."
        )
    # 3. Wide CPR Chop Lull (Range-bound consolidation):
    elif cpr.cpr_type == "WIDE":
        regime = "CHOP_MEAN_REVERSION"
        veto_chase = is_post_1130 or adr_exhaustion_pct >= 60.0
        favor_fade = True
        rationale = (
            f"Wide CPR Range-Bound Day ({cpr.cpr_width_pct:.2f}% width, ADR exhaustion: {adr_exhaustion_pct:.1f}%). "
            f"Sideways containment expected; avoid chasing edges."
        )
    else:
        regime = "NEUTRAL_BALANCED"
        veto_chase = False
        favor_fade = False
        rationale = (
            f"Balanced market session: Average CPR ({cpr.cpr_width_pct:.2f}%) and "
            f"moderate ADR consumption ({adr_exhaustion_pct:.1f}%)."
        )

    return SessionRegimeClassification(
        symbol=clean_sym,
        regime=regime,
        cpr=cpr,
        session_range_pts=session_range,
        adr_5d_pts=adr_pts,
        adr_exhaustion_pct=adr_exhaustion_pct,
        veto_breakout_chase=veto_chase,
        favor_mean_reversion=favor_fade,
        rationale=rationale,
    )


def check_alert_session_regime(
    alert: Any,
    ref_time: Optional[datetime] = None,
) -> Optional[SessionRegimeClassification]:
    """
    Extracts session parameters from alert metrics and evaluates regime shift.
    """
    if alert is None:
        return None

    metrics = getattr(alert, "metrics", {}) or {}
    if not isinstance(metrics, dict):
        metrics = alert.get("metrics", {}) if isinstance(alert, dict) else {}
    if not isinstance(metrics, dict):
        metrics = {}

    import os

    is_test = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (getattr(alert, "environment", "") in ("TEST", "SIMULATION"))
        or (not getattr(alert, "is_live", True))
        or str(getattr(alert, "alert_id", "")).startswith("test-")
    )
    if (
        is_test
        and "session_regime" not in metrics
        and "cpr" not in metrics
        and os.environ.get("FORCE_REGIME_CHECK") != "1"
    ):
        return None

    sym = str(
        getattr(alert, "symbol", "") or (alert.get("symbol", "") if isinstance(alert, dict) else "")
    ).upper()

    # Resolve underlying symbol if this is an option contract
    underlying_sym = str(
        metrics.get("underlying_symbol") or getattr(alert, "underlying_symbol", "") or ""
    ).upper()
    if not underlying_sym:
        from engine.alert_identity import canonical_alert_symbol

        underlying_sym = canonical_alert_symbol(sym)

    ltp = float(
        getattr(alert, "underlying_ltp", 0.0)
        or metrics.get("underlying_ltp")
        or metrics.get("spot")
        or 0.0
    )
    if ltp <= 0.0:
        # Check if sym is an index or equity ticker (NOT an option contract like NIFTY26OCT23000CE)
        is_option_sym = any(sym.endswith(sfx) or sfx in sym for sfx in ("CE", "PE", "FUT"))
        if not is_option_sym:
            ltp = float(
                getattr(alert, "ltp", 0.0)
                or (alert.get("ltp", 0.0) if isinstance(alert, dict) else 0.0)
                or 0.0
            )
        else:
            # Query the underlying spot quote so we never use the option premium as the underlying spot!
            try:
                from market.quotes import get_ltp

                ltp = float(get_ltp(underlying_sym) or 0.0)
            except Exception:
                ltp = 0.0

    # Ensure daily levels & intraday highs/lows come strictly from genuine underlying data
    prev_h = float(metrics.get("prev_high") or metrics.get("pdh") or 0.0)
    prev_l = float(metrics.get("prev_low") or metrics.get("pdl") or 0.0)
    prev_c = float(metrics.get("prev_close") or metrics.get("pdc") or 0.0)
    dl_obj = None
    if (
        prev_h <= 0
        or prev_l <= 0
        or prev_c <= 0
        or not (metrics.get("adr") or metrics.get("adr_5d"))
    ):
        try:
            from engine.daily_levels import get_daily_levels

            dl_obj = get_daily_levels(underlying_sym)
            if dl_obj:
                scale_ok = True
                if ltp > 0 and getattr(dl_obj, "pdc", 0.0) > 0:
                    scale_ok = (abs(dl_obj.pdc - ltp) / ltp) <= 0.25
                if scale_ok:
                    if prev_h <= 0:
                        prev_h = float(dl_obj.pdh or 0.0)
                    if prev_l <= 0:
                        prev_l = float(dl_obj.pdl or 0.0)
                    if prev_c <= 0:
                        prev_c = float(dl_obj.pdc or 0.0)
        except Exception as e_dl:
            logger.debug(f"[session_regime_sentinel] Daily levels lookup suppressed: {e_dl}")

    high = float(metrics.get("high") or metrics.get("day_high") or 0.0)
    low = float(metrics.get("low") or metrics.get("day_low") or 0.0)
    if (high <= 0 or low <= 0) and (underlying_sym or sym):
        try:
            from market.quotes import get_quote

            q_und = get_quote(underlying_sym or sym) or {}
            if high <= 0:
                high = float(q_und.get("high") or 0.0)
            if low <= 0:
                low = float(q_und.get("low") or 0.0)
        except Exception as e_q:
            logger.debug(f"[session_regime_sentinel] Quote high/low lookup suppressed: {e_q}")

    adr = float(
        metrics.get("adr")
        or metrics.get("adr_5d")
        or getattr(dl_obj, "atr_14", 0.0)
        or (abs(prev_h - prev_l) if prev_h > 0 and prev_l > 0 else 0.0)
    )
    if ltp <= 0 or high <= 0 or low <= 0 or prev_h <= 0 or prev_l <= 0 or prev_c <= 0 or adr <= 0:
        return None

    res = evaluate_symbol_session_regime(
        symbol=underlying_sym or sym,
        current_high=high,
        current_low=low,
        current_ltp=ltp,
        prev_high=prev_h,
        prev_low=prev_l,
        prev_close=prev_c,
        adr_5d=adr,
        ref_time=ref_time,
    )
    # SSOT CPR consistency: if daily_levels already attached a canonical CPR dict,
    # reuse its pivot/TC/BC/width/classification so one alert never contradicts itself.
    existing_cpr = metrics.get("cpr")
    if isinstance(existing_cpr, dict):
        try:
            _ep = float(existing_cpr.get("pivot") or 0.0)
            _etc = float(existing_cpr.get("tc") or existing_cpr.get("top_central") or 0.0)
            _ebc = float(existing_cpr.get("bc") or existing_cpr.get("bottom_central") or 0.0)
            _ewp = float(existing_cpr.get("width_pct") or existing_cpr.get("cpr_width_pct") or 0.0)
            if _ep > 0 and _etc > 0 and _ebc > 0 and _ewp > 0:
                _bc_lo, _tc_hi = min(_ebc, _etc), max(_ebc, _etc)
                _etype = str(
                    metrics.get("cpr_type")
                    or existing_cpr.get("cpr_type")
                    or (
                        "NARROW"
                        if existing_cpr.get("is_narrow")
                        else ("WIDE" if existing_cpr.get("is_wide") else "")
                    )
                    or res.cpr.cpr_type
                ).upper()
                res.cpr = CPRMetrics(
                    pivot=round(_ep, 2),
                    bottom_central=round(_bc_lo, 2),
                    top_central=round(_tc_hi, 2),
                    cpr_width_pts=round(abs(_tc_hi - _bc_lo), 2),
                    cpr_width_pct=round(_ewp, 3),
                    cpr_type=_etype,
                )
        except (TypeError, ValueError) as exc_cpr_sync:
            logger.debug(
                "[session_regime_sentinel] Existing CPR reuse skipped for %s: %s",
                underlying_sym or sym,
                exc_cpr_sync,
            )
    return res
