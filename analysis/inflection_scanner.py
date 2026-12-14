"""
analysis/inflection_scanner.py
───────────────────────────────
Institutional High-Performance Inflection Point & Multibagger Screener.

Identifies the precise inflection point where high-growth, high-asymmetry moves are about
to ignite before they become obvious to retail participants.

Evaluates 5 Quantitative Inflection Archetypes:
  1. VCP_PIVOT_BREAKOUT: Minervini Volatility Contraction Pattern with tightest contraction (< 3.5%),
     volume drying up before volume explosion.
  2. TTM_SQUEEZE_EXPLOSION: Bollinger Bands (20, 2.0) compressed inside Keltner Channels (20, 1.5)
     for >= 5 bars with Linear Regression Momentum turning bullish.
  3. STAGE_1_TO_2_EXPANSION: Stan Weinstein Stage 1 accumulation base breakout, 50 SMA slope rising,
     150 & 200 SMA reclaimed, 52-week high proximity.
  4. SMC_SPRING_SWEEP: Wyckoff Spring / Liquidity Sweep below recent support base + Bullish CHoCH +
     retest of unmitigated Demand Order Block at 50% OTE (Optimal Trade Entry discount).
  5. RRG_SECTOR_ROTATION: Sector accelerating from Improving into Leading quadrant with stock
     exhibiting top-decile Relative Strength (RS-Ratio >= 100, RS-Momentum >= 100).

Timing Radar Classification:
  - "TRIGGER_NOW": Volume surge (RVOL >= 1.8x), breakout candle forming right at pivot.
  - "COILING_IMMINENT": Deep volatility compression (Squeeze ON, VCP tight, volume dry), stalk for 1–3 sessions.
  - "PULLBACK_RETEST": Breakout occurred, retesting breakout level / Order Block with declining volume.
"""

from __future__ import annotations
import logging

logger = logging.getLogger("analysis.inflection_scanner")


import concurrent.futures
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import os
import sys
import time
from typing import Any, Optional

# UTF-8 console output for Windows
if sys.platform == "win32":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )

import numpy as np
import pandas as pd

from analysis.big_move import compute_ttm_squeeze
from analysis.forensic import audit_company_forensics
from analysis.market_structure import analyze_market_structure
from analysis.multibagger import (
    classify_weinstein_stage,
    detect_vcp,
    evaluate_trend_template,
)
from analysis.institutional_catalysts import (
    get_institutional_catalysts,
)
from engine.alert_identity import canonical_alert_symbol
from analysis.sector_rotation import get_stock_tailwind
from analysis.universe import (
    THEMATIC_PRESETS,
    get_stock_name,
    get_stock_sector,
    resolve_dynamic_universe,
)


@dataclass
class InflectionSetup:
    symbol: str
    name: str
    sector: str
    sector_icon: str
    ltp: float
    day_change_pct: float
    inflection_score: int  # 0 to 100
    primary_archetype: str  # "VCP_PIVOT_BREAKOUT" | "TTM_SQUEEZE_EXPLOSION" | "STAGE_1_TO_2_EXPANSION" | "SMC_SPRING_SWEEP" | "RRG_SECTOR_ROTATION"
    archetype_label: str
    timing_state: str  # "TRIGGER_NOW" | "COILING_IMMINENT" | "PULLBACK_RETEST"
    timing_label: str
    weinstein_stage: str
    vcp_detected: bool
    vcp_tightness_pct: float
    vcp_pivot_price: float
    squeeze_state: str  # "COILING" | "FIRED" | "NORMAL"
    squeeze_duration: int
    rvol_20d: float
    trend_template_passed: int  # 0 to 8
    sector_tailwind_score: int  # 0 to 100
    rrg_quadrant: str
    forensic_safe: bool
    smc_regime: str
    smc_setup: str
    entry_price: float
    stop_loss: float
    target_1: float  # +2R Breakeven scale-out
    target_2: float  # +3.5R Swing Target
    target_moonshot: float  # +6R to +10R Generational Target
    risk_reward_ratio: float
    risk_pts: float
    reward_pts: float
    confluence_factors: list[str] = field(default_factory=list)
    catalyst_summary: str = ""
    suggested_action: str = ""
    execution_ticket: dict[str, Any] = field(default_factory=dict)
    turnover_20d_cr: float = 0.0
    cap_tier: str = "SMALL"  # "LARGE" | "MID" | "SMALL" | "MICRO"
    circuit_state: str = "NORMAL"  # "NORMAL" | "NEAR_UPPER_CIRCUIT" | "UPPER_CIRCUIT_LOCKED"
    weekly_stage: str = "STAGE_2_MARKUP"
    dist_52w_high_pct: float = 0.0
    dist_52w_low_pct: float = 0.0
    is_fo: bool = False
    technical_score: int = 0  # 0 to 40
    sector_score: int = 0  # 0 to 30
    quality_score: int = 0  # 0 to 30
    confluence_score: int = 0  # 0 to 100
    executive_verdict: str = "👀 WATCHLIST"
    executive_summary: str = ""
    data_quality_label: str = "💾 0ms Local Cache"

    # Multi-Horizon & Cycle ETA Retention
    horizon: str = "MID_TERM"  # "SHORT_TERM" | "MID_TERM" | "LONG_TERM"
    cycle_state: str = "COILING_PIVOT"  # "TRIGGER_READY" | "COILING_PIVOT" | "STAGE_1_ACCUMULATION" | "PULLBACK_RETEST" | "STAGE_2_MARKUP"
    eta_days: int = 3
    eta_label: str = "2–5 Sessions"
    catalyst_badges: list[str] = field(default_factory=list)
    institutional_catalysts: dict[str, Any] = field(default_factory=dict)

    # Anti-FOMO Structural Entry Anchoring
    is_extended: bool = False
    extension_status: str = "AT_PIVOT"
    no_chase_boundary: float = 0.0
    pullback_limit_entry: float = 0.0
    dist_ema20_atr: float = 0.0
    avwap_anchor: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class InflectionScanResult:
    universe_id: str
    universe_name: str
    archetype_filter: str
    timing_filter: str
    horizon_filter: str = "ALL"
    total_scanned: int = 0
    total_qualified: int = 0
    candidates: list[InflectionSetup] = field(default_factory=list)
    archetype_counts: dict[str, int] = field(default_factory=dict)
    timing_counts: dict[str, int] = field(default_factory=dict)
    horizon_counts: dict[str, int] = field(default_factory=dict)
    top_sectors: list[dict[str, Any]] = field(default_factory=list)
    scan_timestamp: str = ""
    execution_time_seconds: float = 0.0
    cache_state: str = "LOCAL_SQLITE_EOD"
    filtered_out_liquidity_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "universe_id": self.universe_id,
            "universe_name": self.universe_name,
            "archetype_filter": self.archetype_filter,
            "timing_filter": self.timing_filter,
            "horizon_filter": self.horizon_filter,
            "total_scanned": self.total_scanned,
            "total_qualified": self.total_qualified,
            "candidates": [c.to_dict() for c in self.candidates],
            "archetype_counts": self.archetype_counts,
            "timing_counts": self.timing_counts,
            "horizon_counts": self.horizon_counts,
            "top_sectors": self.top_sectors,
            "scan_timestamp": self.scan_timestamp,
            "execution_time_seconds": self.execution_time_seconds,
            "cache_state": self.cache_state,
            "filtered_out_liquidity_count": self.filtered_out_liquidity_count,
        }


# ── Sector Icon Mapping ──────────────────────────────────────────────

SECTOR_ICONS: dict[str, str] = {
    "Banking & Financial Services": "🏦",
    "IT & Software Services": "💻",
    "Automotive & Ancillaries": "🚗",
    "Defence & Aerospace": "🛡️",
    "Energy & Utilities": "⚡",
    "Metals & Mining": "⛏️",
    "Pharma & Healthcare": "💊",
    "FMCG & Consumption": "🛒",
    "Infrastructure & Real Estate": "🏗️",
    "Chemicals & Fertilizers": "🧪",
    "Capital Goods & Industrial": "🏭",
    "Telecom & Media": "📡",
}


def _get_sector_icon(sector_name: str) -> str:
    for key, icon in SECTOR_ICONS.items():
        if key.lower() in sector_name.lower() or sector_name.lower() in key.lower():
            return icon
    return "🏢"


# ── Single Stock Inflection Evaluator ────────────────────────────────


def evaluate_single_stock_inflection(
    symbol: str,
    df: Optional[pd.DataFrame] = None,
    exchange: str = "NSE",
    sector_override: Optional[str] = None,
    min_turnover_cr: float = 0.0,
    cap_tier_override: Optional[str] = None,
    allow_network: bool = True,
    rrg_matrix: Optional[dict[str, Any]] = None,
    use_forensic_cache_only: bool = True,
    forensics_data: Optional[dict[str, Any]] = None,
) -> Optional[InflectionSetup]:
    """
    Evaluates whether a single stock is at an inflection point ready for a big or multibagger move.
    """
    clean_sym = canonical_alert_symbol(symbol)

    if df is None or len(df) == 0:
        try:
            from engine.eod_store import get_cached_ohlcv

            df = get_cached_ohlcv(clean_sym, days=504)
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )

    if (df is None or len(df) == 0) and allow_network:
        try:
            from market.history import get_ohlcv

            df = get_ohlcv(clean_sym, exchange=exchange, interval="day", days=730)
        except Exception:
            df = None

    if df is None or len(df) < 25:
        return None

    closes = df["close"].values
    highs = df["high"].values
    lows = df["low"].values
    volumes = df["volume"].values
    ltp = float(closes[-1])
    if ltp <= 0:
        return None

    # 0. Liquidity Control: 20-Day Median Turnover in ₹ Crores (turnover = close * volume / 10^7)
    lookback_20 = min(len(closes), 20)
    turnover_vals = (closes[-lookback_20:] * volumes[-lookback_20:]) / 1e7
    turnover_20d_cr = round(float(np.median(turnover_vals)), 2) if len(turnover_vals) > 0 else 0.0

    if min_turnover_cr > 0 and turnover_20d_cr < min_turnover_cr:
        return None

    prev_close = float(closes[-2]) if len(closes) >= 2 else ltp
    day_change_pct = round(((ltp - prev_close) / prev_close) * 100.0, 2) if prev_close > 0 else 0.0

    # 1. Minervini Trend Template & Weinstein Stage
    trend_passed, _ = evaluate_trend_template(df)
    weinstein_stage, stage_conf = classify_weinstein_stage(df)

    # 2. VCP Contraction Detection
    is_vcp, vcp_contractions, vcp_pivot = detect_vcp(df)
    vcp_tightness = (
        round(vcp_contractions[-1].depth_pct, 1) if (is_vcp and vcp_contractions) else 0.0
    )

    # 3. TTM Squeeze Detection
    squeeze = compute_ttm_squeeze(df)
    squeeze_status = "NORMAL"
    if squeeze.is_squeeze_on:
        squeeze_status = "COILING"
    elif squeeze.squeeze_fired and squeeze.momentum_value > 0:
        squeeze_status = "FIRED"

    # Fast RVOL estimate
    avg_vol_20 = float(np.mean(volumes[-lookback_20:])) if lookback_20 > 0 else 1.0
    fast_rvol = round(float(volumes[-1]) / max(1.0, avg_vol_20), 2)

    # ─────────────────────────────────────────────────────────────────
    # FAST ZERO-TOKEN PRE-GATE FILTER:
    # A stock MUST possess at least one technical setup catalyst to justify heavy SMC,
    # Volume Profile, and Weekly resampling computations.
    # If a stock is in Stage 3 distribution or Stage 4 markdown, has < 4/8 Minervini criteria,
    # no VCP, no squeeze, and no volume surge, it mathematically CANNOT achieve score >= 40.
    # ─────────────────────────────────────────────────────────────────
    has_catalyst = (
        is_vcp
        or squeeze.is_squeeze_on
        or (squeeze.squeeze_fired and squeeze.momentum_value > 0)
        or weinstein_stage == "STAGE_2_MARKUP"
        or (weinstein_stage == "STAGE_1_BASE" and trend_passed >= 4)
        or trend_passed >= 5
        or fast_rvol >= 1.6
    )
    if not has_catalyst:
        return None

    # 4. Sector RRG Tailwind & Governance Forensics (Fast in-memory matrix lookup)
    sec_info = get_stock_sector(clean_sym)
    sec_desc = sec_info[1] if isinstance(sec_info, tuple) else str(sec_info)
    sector_name = sector_override or sec_desc
    sector_tailwind = 60
    rrg_quadrant = "IMPROVING"
    forensic_safe = True

    if not os.environ.get("CHANAKYA_TESTING"):
        try:
            tailwind = get_stock_tailwind(clean_sym, rrg_matrix=rrg_matrix)
            if tailwind.quadrant and tailwind.quadrant != "UNAVAILABLE":
                rrg_quadrant = tailwind.quadrant
                sector_tailwind = tailwind.tailwind_score
            if sector_name in ("Broad Market", "BROAD_MARKET") and tailwind.sector:
                sector_name = tailwind.sector
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )

        try:
            if forensics_data:
                forensic_safe = forensics_data.get("overall_forensic_verdict") in (
                    "CLEAN_PASS",
                    "MILD_WARNING",
                ) or (
                    not forensics_data.get("is_manipulator_risk")
                    and forensics_data.get("distress_zone") != "DISTRESS"
                )
            elif use_forensic_cache_only:
                forensic_safe = True
            else:
                f_audit = audit_company_forensics(clean_sym)
                forensic_safe = f_audit.overall_forensic_verdict in ("CLEAN_PASS", "MILD_WARNING")
        except Exception:
            forensic_safe = True
            pass

    # 5. Fast Tentative Archetype Pre-Scoring (Zero-Cost Funnel Gate)
    prelim_vcp = 0
    if is_vcp and vcp_pivot > 0:
        prelim_vcp = 60
        if vcp_tightness > 0 and vcp_tightness <= 4.0:
            prelim_vcp += 20
        elif vcp_tightness <= 7.0:
            prelim_vcp += 10
        pivot_dist_pct = abs(ltp - vcp_pivot) / vcp_pivot * 100.0
        if pivot_dist_pct <= 3.0:
            prelim_vcp += 15

    prelim_sq = 0
    if squeeze.is_squeeze_on or squeeze_status == "FIRED":
        prelim_sq = 55
        if squeeze.is_squeeze_on:
            prelim_sq += 15
            if squeeze.momentum_value > 0:
                prelim_sq += 10
        elif squeeze_status == "FIRED" and squeeze.momentum_value > 0:
            prelim_sq += 25

    prelim_stage = 0
    if weinstein_stage == "STAGE_2_MARKUP":
        prelim_stage = 60 + int(trend_passed * 3.5)
        if trend_passed >= 6:
            prelim_stage += 10
    elif weinstein_stage == "STAGE_1_BASE" and trend_passed >= 4:
        prelim_stage = 50 + int(trend_passed * 3)

    prelim_rrg = 0
    if rrg_quadrant in ("LEADING", "IMPROVING"):
        prelim_rrg = 45 + int(sector_tailwind * 0.4)
        if rrg_quadrant == "LEADING":
            prelim_rrg += 10
        else:
            prelim_rrg += 5

    # SMC Spring / Sweep candidate potential check
    candle_span = max(0.01, highs[-1] - lows[-1])
    is_rejection_candle = (closes[-1] - lows[-1]) / candle_span >= 0.55
    potential_smc = fast_rvol >= 1.5 or is_rejection_candle or day_change_pct >= 2.0

    max_prelim_score = max(
        prelim_vcp, prelim_sq, prelim_stage, prelim_rrg, 50 if potential_smc else 0
    )
    # If the stock mathematically cannot achieve score >= 40 across any archetype, skip heavy SMC & VPA
    if max_prelim_score < 40:
        return None

    # 6. Deep SMC & Volume Profile (Computed ONLY for qualified contenders)
    smc_rep = None
    try:
        smc_rep = analyze_market_structure(clean_sym, df=df)
    except Exception as e_suppressed:
        logger.debug(
            f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
        )

    smc_regime = smc_rep.regime if smc_rep else "CONSOLIDATION"
    smc_setup = smc_rep.setup_type if smc_rep else "RANGE_BOUND"
    has_choch = bool(smc_rep and smc_rep.choch_detected)
    has_spring = bool(smc_rep and "SPRING" in str(smc_setup).upper())

    rvol_20d = fast_rvol

    # ─────────────────────────────────────────────────────────────────
    # 7. ARCHETYPE IDENTIFICATION & SCORING
    # ─────────────────────────────────────────────────────────────────
    confluence_factors: list[str] = []
    archetype_scores: dict[str, int] = {
        "VCP_PIVOT_BREAKOUT": prelim_vcp,
        "TTM_SQUEEZE_EXPLOSION": prelim_sq,
        "STAGE_1_TO_2_EXPANSION": prelim_stage,
        "SMC_SPRING_SWEEP": 0,
        "RRG_SECTOR_ROTATION": prelim_rrg,
    }

    # Archetype 1 Confluence factors
    if is_vcp and vcp_pivot > 0:
        if vcp_tightness > 0 and vcp_tightness <= 4.0:
            confluence_factors.append(f"VCP Tight Contraction ({vcp_tightness}% pivot risk)")
        elif vcp_tightness <= 7.0:
            confluence_factors.append(f"VCP Contraction ({vcp_tightness}%)")
        pivot_dist_pct = abs(ltp - vcp_pivot) / vcp_pivot * 100.0
        if pivot_dist_pct <= 3.0:
            confluence_factors.append(
                f"At VCP Pivot ₹{vcp_pivot:.1f} (within {pivot_dist_pct:.1f}%)"
            )

    # Archetype 2 Confluence factors
    if squeeze.is_squeeze_on:
        confluence_factors.append(f"TTM Squeeze Coiling ({squeeze.squeeze_duration_bars} bars)")
        if squeeze.momentum_value > 0:
            confluence_factors.append("Squeeze Momentum Rising (+)")
    elif squeeze_status == "FIRED" and squeeze.momentum_value > 0:
        confluence_factors.append("TTM Squeeze Volatility Explosion FIRED")

    # Archetype 3 Confluence factors
    if weinstein_stage == "STAGE_2_MARKUP":
        confluence_factors.append(f"Weinstein Stage 2 Markup ({trend_passed}/8 Minervini)")
    elif weinstein_stage == "STAGE_1_BASE" and trend_passed >= 4:
        confluence_factors.append(f"Stage 1 Accumulation Base Transition ({trend_passed}/8)")

    # Archetype 4: SMC Spring & Liquidity Sweep (Enriched)
    if has_choch or has_spring or smc_regime == "BULLISH":
        base_smc = 50
        if has_spring:
            base_smc += 25
            confluence_factors.append("Wyckoff Spring / Liquidity Sweep confirmed")
        if has_choch:
            base_smc += 15
            confluence_factors.append("Bullish Change of Character (CHoCH)")
        if smc_setup == "DEMAND_OTE_RETEST":
            base_smc += 10
            confluence_factors.append("Demand Order Block OTE 50% discount retest")
        archetype_scores["SMC_SPRING_SWEEP"] = base_smc

    # Archetype 5 Confluence factors
    if rrg_quadrant == "LEADING":
        confluence_factors.append(f"Sector {sector_name} LEADING Benchmark ({sector_tailwind}/100)")
    elif rrg_quadrant == "IMPROVING":
        confluence_factors.append(f"Sector {sector_name} IMPROVING into Leading")

    # Volume confluence
    if rvol_20d >= 1.8:
        confluence_factors.append(f"Institutional Volume Surge (RVOL {rvol_20d}x)")
    elif rvol_20d < 0.6 and (is_vcp or squeeze.is_squeeze_on):
        confluence_factors.append("Volume Dry-up / Supply Exhaustion before explosion")

    # Forensic check
    if not forensic_safe:
        confluence_factors.append("⚠️ Forensic Caution: Elevated governance / audit flags")

    # Institutional Catalysts & Credit Ratings Check
    inst_report = get_institutional_catalysts(clean_sym)
    catalyst_badges = list(inst_report.catalyst_badges)
    for b in catalyst_badges[:2]:
        if b not in confluence_factors:
            confluence_factors.append(b)

    # Circuit Lock Detection
    is_uc_locked = False
    is_near_uc = False
    if len(highs) >= 1:
        candle_range = highs[-1] - lows[-1]
        if candle_range < (0.002 * ltp) and day_change_pct >= 4.5:
            is_uc_locked = True
        elif (highs[-1] - ltp) < (0.003 * ltp) and day_change_pct >= 4.5:
            is_near_uc = True

    circuit_state = (
        "UPPER_CIRCUIT_LOCKED"
        if is_uc_locked
        else ("NEAR_UPPER_CIRCUIT" if is_near_uc else "NORMAL")
    )
    if is_uc_locked:
        confluence_factors.append("🔒 Upper Circuit Locked (0 Sellers)")
    elif is_near_uc:
        confluence_factors.append("⚠️ Near Upper Circuit (Circuit Band Proximity)")

    # 52-Week High & Low Distances
    lookback_52w = min(len(highs), 250)
    high_52w = float(np.max(highs[-lookback_52w:]))
    low_52w = float(np.min(lows[-lookback_52w:]))
    dist_52w_high = round(((high_52w - ltp) / max(0.01, high_52w)) * 100.0, 1)
    dist_52w_low = round(((ltp - low_52w) / max(0.01, low_52w)) * 100.0, 1)

    # Determine Best Primary Archetype (Early Gate)
    primary_archetype = max(archetype_scores, key=archetype_scores.get)
    max_archetype_score = archetype_scores[primary_archetype]

    # If no criteria hit at all, score is low — skip weekly resampling and exit immediately
    if max_archetype_score < 40:
        return None

    # Multi-Timeframe Weekly Alignment — Real Weinstein Stage on weekly bars
    # Fetches actual weekly OHLCV and classifies Weinstein Stage for high-timeframe context.
    # Stocks in weekly Stage 3 (distribution) or Stage 4 (markdown) are killed immediately
    # regardless of daily signal quality — weekly > daily in Minervini/Weinstein methodology.
    weekly_stage = "NEUTRAL"
    try:
        weekly_df = None
        # 1. Prefer resampling provided daily df to respect caller's backtest/test data
        if df is not None and len(df) >= 100:
            try:
                if isinstance(df.index, pd.DatetimeIndex):
                    weekly_df = (
                        df.resample("W-FRI")
                        .agg(
                            {
                                "open": "first",
                                "high": "max",
                                "low": "min",
                                "close": "last",
                                "volume": "sum",
                            }
                        )
                        .dropna()
                    )
                else:
                    _d = df.copy()
                    _d.index = pd.to_datetime(_d.index)
                    weekly_df = (
                        _d.resample("W-FRI")
                        .agg(
                            {
                                "open": "first",
                                "high": "max",
                                "low": "min",
                                "close": "last",
                                "volume": "sum",
                            }
                        )
                        .dropna()
                    )
            except Exception:
                weekly_df = None

        # 2. If weekly_df not generated from df and network is allowed, fetch from history
        if (
            (weekly_df is None or len(weekly_df) < 25)
            and allow_network
            and not os.environ.get("CHANAKYA_TESTING")
        ):
            try:
                from market.history import get_ohlcv

                weekly_df = get_ohlcv(clean_sym, interval="week", days=520)  # ~2Y of weekly bars
            except Exception as e_suppressed:
                logger.debug(
                    f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
                )

        if weekly_df is not None and len(weekly_df) >= 25:
            _ws, _wc = classify_weinstein_stage(weekly_df)

            # HARD KILL: Weekly Stage 3/4 — never enter a distribution or markdown on weekly chart
            if _ws in ("STAGE_3_DISTRIBUTION", "STAGE_4_MARKDOWN"):
                return None  # Drop before scoring — weekly timeframe overrides all daily signals

            if _ws == "STAGE_2_MARKUP":
                weekly_stage = "WEEKLY_STAGE_2"
                confluence_factors.append(
                    f"👑 Weekly Weinstein Stage 2 Markup (confidence {_wc}/8)"
                )
            elif _ws == "STAGE_1_BASE" and _wc >= 3:
                weekly_stage = "WEEKLY_STAGE_1"
                confluence_factors.append(
                    f"📐 Weekly Stage 1 Accumulation Base (late stage, conf {_wc}/8)"
                )
    except Exception as e_suppressed:
        logger.debug(
            f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
        )

    # ─────────────────────────────────────────────────────────────────
    # 8. TIMING STATE CLASSIFICATION
    # ─────────────────────────────────────────────────────────────────
    # TRIGGER_NOW requires kinetic volume spark (RVOL >= 1.5x) or confirmed fired squeeze
    if (rvol_20d >= 1.5 and day_change_pct >= 0.8) or squeeze_status == "FIRED":
        timing_state = "TRIGGER_NOW"
        timing_label = "🔥 Trigger Now"
    elif squeeze.is_squeeze_on or (is_vcp and vcp_tightness <= 5.0 and rvol_20d <= 1.1):
        timing_state = "COILING_IMMINENT"
        timing_label = "⏳ Coiling (1–3d)"
    else:
        timing_state = "PULLBACK_RETEST"
        timing_label = "🎯 Retest Zone"

    # ─────────────────────────────────────────────────────────────────
    # 9. COMPOSITE INFLECTION CONFLUENCE SCORE (0–100)
    # ─────────────────────────────────────────────────────────────────
    score = int(max_archetype_score * 0.50)

    # Volume contribution
    if rvol_20d >= 2.0:
        score += 15
    elif rvol_20d >= 1.4:
        score += 10
    elif rvol_20d < 0.6 and timing_state == "COILING_IMMINENT":
        score += 8  # Dry volume in contraction is bullish

    # Sector contribution
    if rrg_quadrant == "LEADING":
        score += 12
    elif rrg_quadrant == "IMPROVING":
        score += 8

    # Minervini / Stage contribution
    if trend_passed >= 7:
        score += 12
    elif trend_passed >= 5:
        score += 8

    # Weekly Alignment Bonus
    if weekly_stage == "WEEKLY_STAGE_2":
        score += 8

    # Forensic bonus / penalty
    if forensic_safe:
        score += 5
    else:
        score -= 20

    # ── Swingscape Flow & Momentum Confirmation (OBV + Triple-DMI + VSA) ──
    try:
        from analysis.obv import analyse_obv
        from analysis.dmi_filter import evaluate_triple_dmi
        from analysis.vsa import analyse_vsa

        _obv = analyse_obv(df, is_intraday=False)
        _dmi = evaluate_triple_dmi(df, is_intraday=False)
        _vsa = analyse_vsa(df, symbol=clean_sym, is_intraday=False)

        # 1. Granville On Balance Volume (OBV)
        if _obv.divergence == "BULLISH_DIVERGENCE":
            score += 10
            confluence_factors.append(
                "🐋 OBV Bullish Accumulation Divergence (Smart Money Accumulating)"
            )
        elif _obv.divergence == "BULLISH_CONVERGENCE":
            score += 7
            confluence_factors.append("📈 OBV Bullish Convergence (Healthy Volume Trend)")
        elif _obv.is_pivot_breakout:
            score += 6
            confluence_factors.append("📈 OBV Swing Pivot Breakout Confirmed")
        elif _obv.divergence == "BEARISH_DIVERGENCE":
            score -= 15
            confluence_factors.append(
                "⚠️ OBV Bearish Distribution Divergence (Smart Money Distributing)"
            )

        # 2. Swingscape Triple-Filtered DMI Model
        if _dmi.verdict == "TRIPLE_BULLISH_CONFIRMED":
            score += 10
            confluence_factors.append(
                "🎯 Triple-DMI Momentum Breakout Confirmed (+DI > 25 & -DI Pivot Breached)"
            )
        elif _dmi.verdict == "BULLISH_ESTABLISHED":
            score += 5
            confluence_factors.append("🎯 DMI Bullish Momentum Established (+DI Dominant)")

        # 3. Wyckoff Volume Spread Analysis (VSA)
        if _vsa.vsa_signal == "ABSORPTION_BREAKOUT":
            score += 7
            confluence_factors.append("📊 VSA Absorption Breakout (High Volume Spread Expansion)")
        elif _vsa.vsa_signal == "STOPPING_VOLUME":
            score += 6
            confluence_factors.append("🛡️ VSA Stopping Volume Support (Demand Absorbing Supply)")
        elif _vsa.vsa_signal == "EFFORT_VS_RESULT_BEARISH_CLIMAX":
            score -= 12
            confluence_factors.append(
                "⚠️ VSA Effort vs Result Bearish Climax (High Volume Churning at Resistance)"
            )
    except Exception as _e_flow:
        logger.debug(f"[analysis.inflection_scanner] Flow analysis non-fatal: {_e_flow}")

    score = max(10, min(99, score))

    # ─────────────────────────────────────────────────────────────────
    # 10. DYNAMIC ATR RISK-BOUNDED TRADE TICKET
    # ─────────────────────────────────────────────────────────────────
    atr = ltp * 0.025
    if len(df) >= 14:
        tr = np.maximum(
            highs[-14:] - lows[-14:],
            np.abs(highs[-14:] - closes[-15:-1]),
        )
        atr = float(np.mean(tr))

    # Institutional Volatility Noise Floor:
    # Swing setups must enforce at least 1.25x ATR stop-loss buffer to eliminate sub-ATR noise whipsaws
    min_sl_buffer = max(1.0, 1.25 * atr)

    from analysis.pullback_engine import check_base_quality_and_supply, evaluate_anti_fomo_entry

    anti_fomo = evaluate_anti_fomo_entry(
        df,
        ltp,
        pivot_price=vcp_pivot if (is_vcp and vcp_pivot > 0) else 0.0,
        direction="BULLISH",
        symbol=clean_sym,
    )

    if anti_fomo.is_extended:
        timing_state = "PULLBACK_RETEST"
        timing_label = (
            f"⏳ OVEREXTENDED ({anti_fomo.dist_ema20_atr:.1f}x ATR from 20EMA) "
            f"— WAIT PULLBACK ₹{anti_fomo.pullback_limit_entry:,.2f}"
        )
        entry_price = round(anti_fomo.pullback_limit_entry, 2)
        stop_loss = round(max(0.1, entry_price - min_sl_buffer), 2)
    elif timing_state == "TRIGGER_NOW":
        entry_price = round(ltp, 2)
        stop_loss = round(max(0.1, entry_price - min_sl_buffer), 2)
    elif is_vcp and vcp_pivot > 0:
        entry_price = round(
            min(vcp_pivot, anti_fomo.pullback_limit_entry)
            if (timing_state == "PULLBACK_RETEST" and anti_fomo.pullback_limit_entry > 0)
            else vcp_pivot,
            2,
        )
        stop_loss = round(max(0.1, entry_price - min_sl_buffer), 2)
    else:
        entry_price = round(
            anti_fomo.recommended_entry if anti_fomo.recommended_entry > 0 else ltp,
            2,
        )
        stop_loss = round(max(0.1, entry_price - min_sl_buffer), 2)

    risk_per_share = max(0.5, entry_price - stop_loss)

    base_q = check_base_quality_and_supply(
        df,
        entry_price,
        risk_per_share,
        pivot_price=vcp_pivot,
    )
    if base_q.get("is_tight_flag"):
        score = min(99, score + 4)
        confluence_factors.append("🧲 3-Weeks-Tight / Tight Flag Base Contraction")
    if base_q.get("has_pocket_pivot"):
        score = min(99, score + 4)
        confluence_factors.append("💎 Pocket Pivot Institutional Accumulation")
    if not base_q.get("has_clear_runway", True) and base_q.get("overhead_supply_r") is not None:
        score = max(10, score - 6)
        confluence_factors.append(
            f"⚠️ Overhead Supply at ₹{base_q['nearest_overhead_resistance']:,.2f} ({base_q['overhead_supply_r']:.1f}R runway)"
        )

    target_1 = round(entry_price + (2.0 * risk_per_share), 2)
    target_2 = round(entry_price + (3.5 * risk_per_share), 2)
    target_moonshot = round(entry_price + (6.5 * risk_per_share), 2)
    risk_reward = round((target_2 - entry_price) / risk_per_share, 1)

    ticket = {
        "action": "LONG (BUY)",
        "entry_price": entry_price,
        "pullback_limit_entry": anti_fomo.pullback_limit_entry,
        "no_chase_boundary": anti_fomo.no_chase_boundary,
        "is_extended": anti_fomo.is_extended,
        "extension_status": anti_fomo.extension_status,
        "dist_ema20_atr": anti_fomo.dist_ema20_atr,
        "avwap_anchor": anti_fomo.avwap_anchor,
        "has_clear_runway": base_q.get("has_clear_runway", True),
        "overhead_supply_r": base_q.get("overhead_supply_r"),
        "stop_loss": stop_loss,
        "target_1": target_1,
        "target_2": target_2,
        "target_moonshot": target_moonshot,
        "risk_reward_ratio": f"1:{risk_reward} (T2 3.5R) / 1:2.0 (T1 scale) / 1:6.5 (Moonshot)",
        "trailing_rule": "Scale 40-50% at Target 1 (+2R) -> Shift SL to Breakeven (+0.2% costs) -> Trail balance along 20-EMA / Swing Higher Lows.",
        "risk_pts": round(risk_per_share, 2),
        "reward_pts": round(target_2 - entry_price, 2),
        "circuit_state": circuit_state,
        "is_executable": circuit_state != "UPPER_CIRCUIT_LOCKED",
        "turnover_20d_cr": turnover_20d_cr,
        "atr_14d": round(atr, 2),
        "min_noise_sl_pts": round(min_sl_buffer, 2),
    }

    # Labels and catalysts
    labels = {
        "VCP_PIVOT_BREAKOUT": "VCP Volatility Pivot Breakout",
        "TTM_SQUEEZE_EXPLOSION": "TTM Squeeze Volatility Explosion",
        "STAGE_1_TO_2_EXPANSION": "Weinstein Stage 1→2 Markup Expansion",
        "SMC_SPRING_SWEEP": "Smart Money Liquidity Sweep & CHoCH",
        "RRG_SECTOR_ROTATION": "RRG Sector Momentum Leading Rotation",
    }
    archetype_label = labels.get(primary_archetype, primary_archetype)

    catalyst_summary = (
        f"{clean_sym} at high-conviction inflection ({archetype_label} | Timing: {timing_label}). "
        f"Score: {score}/100. Sector {sector_name} ({rrg_quadrant}). "
        f"Turnover: ₹{turnover_20d_cr:.1f} Cr. Confluences: {', '.join(confluence_factors[:3])}."
    )

    if is_uc_locked:
        action = f"⚠️ Stock is Upper Circuit Locked at ₹{ltp:.2f} with 0 sellers. Do NOT place market orders. Wait for circuit expansion or place GTT/limit buy orders."
    elif timing_state == "TRIGGER_NOW":
        action = f"Immediate market/limit entry at ₹{entry_price:.2f}. Stop-loss ₹{stop_loss:.2f}. Scale 50% at Target 1 ₹{target_1:.2f}."
    elif timing_state == "COILING_IMMINENT":
        action = f"Stalk pivot ₹{entry_price:.2f}. Place GTT buy stop above pivot or enter early in compression base with tight SL at ₹{stop_loss:.2f}."
    else:
        action = f"Wait for minor pullback to ₹{entry_price:.2f} (Order Block / retest zone) before initiating long position. SL at ₹{stop_loss:.2f}."

    company_name = get_stock_name(clean_sym)
    sector_icon = _get_sector_icon(sector_name)

    from analysis.universe import get_stock_cap_tier

    cap_tier = cap_tier_override or get_stock_cap_tier(clean_sym)
    is_fo = clean_sym in THEMATIC_PRESETS.get("fno_universe", {}).get("symbols", [])

    # 3-Pillar Unified Matrix Scores
    tech_score = int(
        min(
            40,
            (max_archetype_score * 0.22)
            + (trend_passed * 1.5)
            + (8 if weekly_stage == "WEEKLY_STAGE_2" else 0)
            + (4 if is_vcp or squeeze.is_squeeze_on else 0),
        )
    )
    sec_score = int(
        min(
            30,
            (15 if rrg_quadrant == "LEADING" else (10 if rrg_quadrant == "IMPROVING" else 4))
            + (sector_tailwind * 0.15),
        )
    )
    qual_score = int(
        min(
            30,
            (20 if forensic_safe else 0)
            + (10 if turnover_20d_cr >= 1.0 else (6 if turnover_20d_cr >= 0.5 else 2)),
        )
    )
    confluence_total = int(min(99, tech_score + sec_score + qual_score))

    # Multi-Horizon Classification
    # 1. LONG_TERM (Multibagger Compounder 1-3Y):
    #    Qualified institutional catalysts (CRISIL upgrade / FII-DII influx / zero pledge),
    #    clean forensics, high moonshot asymmetry (+6R+), or established Stage 2 compounder.
    if (
        inst_report.is_multibagger_catalyst_qualified
        or (
            forensic_safe
            and (target_moonshot / max(0.1, entry_price)) >= 1.5
            and primary_archetype in ("STAGE_1_TO_2_EXPANSION", "RRG_SECTOR_ROTATION")
        )
        or (score >= 70 and dist_52w_high <= 20.0 and trend_passed >= 6 and qual_score >= 18)
    ):
        horizon = "LONG_TERM"
    elif (
        primary_archetype in ("TTM_SQUEEZE_EXPLOSION", "SMC_SPRING_SWEEP")
        or timing_state == "TRIGGER_NOW"
        or rvol_20d >= 1.8
    ):
        horizon = "SHORT_TERM"
    else:
        horizon = "MID_TERM"

    # Cycle State & Precise ETA Window
    if timing_state == "TRIGGER_NOW":
        cycle_state = "TRIGGER_READY"
        eta_days = 0
        eta_label = "🔥 TODAY (Trigger Ready)"
    elif timing_state == "COILING_IMMINENT":
        cycle_state = "COILING_PIVOT"
        eta_days = 3
        eta_label = "⏳ 2–5 Sessions (Coiling)"
    elif timing_state == "PULLBACK_RETEST":
        cycle_state = "PULLBACK_RETEST"
        eta_days = 2
        eta_label = "🎯 1–3 Sessions (Retest Zone)"
    elif primary_archetype == "STAGE_1_TO_2_EXPANSION" and trend_passed < 6:
        cycle_state = "STAGE_1_ACCUMULATION"
        eta_days = 20
        eta_label = "📐 2–4 Weeks (Accumulation)"
    elif weekly_stage == "WEEKLY_STAGE_2":
        cycle_state = "STAGE_2_MARKUP"
        eta_days = 0
        eta_label = "🚀 Active Markup (Stage 2)"
    else:
        cycle_state = "COILING_PIVOT"
        eta_days = 5
        eta_label = "⏳ Stalking Pivot"

    # Executive Action Verdict
    if is_uc_locked:
        exec_verdict = "🔒 CIRCUIT LOCKED"
    elif anti_fomo.is_extended:
        exec_verdict = "⏳ WAIT FOR PULLBACK (NO CHASE)"
    elif score >= 75 and timing_state == "TRIGGER_NOW" and forensic_safe:
        exec_verdict = "🔥 STRONG BUY"
    elif timing_state == "COILING_IMMINENT":
        exec_verdict = "⏳ ACCUMULATE (COILING)"
    elif timing_state == "PULLBACK_RETEST":
        exec_verdict = "🎯 RETEST ENTRY"
    else:
        exec_verdict = "👀 WATCHLIST"

    # 1-Sentence Executive Summary for rapid 10-second decisions
    exec_summary = (
        f"{clean_sym}: {archetype_label} with 1:{risk_reward} R/R. "
        f"Confluence: Tech {tech_score}/40, Sector {sector_name} ({rrg_quadrant}) {sec_score}/30, Quality {qual_score}/30. "
        f"Hard stop ₹{stop_loss:.2f}."
    )

    return InflectionSetup(
        symbol=clean_sym,
        name=company_name,
        sector=sector_name,
        sector_icon=sector_icon,
        ltp=round(ltp, 2),
        day_change_pct=day_change_pct,
        inflection_score=score,
        primary_archetype=primary_archetype,
        archetype_label=archetype_label,
        timing_state=timing_state,
        timing_label=timing_label,
        weinstein_stage=weinstein_stage,
        vcp_detected=is_vcp,
        vcp_tightness_pct=vcp_tightness,
        vcp_pivot_price=round(vcp_pivot, 2),
        squeeze_state=squeeze_status,
        squeeze_duration=squeeze.squeeze_duration_bars,
        rvol_20d=rvol_20d,
        trend_template_passed=trend_passed,
        sector_tailwind_score=sector_tailwind,
        rrg_quadrant=rrg_quadrant,
        forensic_safe=forensic_safe,
        smc_regime=smc_regime,
        smc_setup=smc_setup,
        entry_price=entry_price,
        stop_loss=stop_loss,
        target_1=target_1,
        target_2=target_2,
        target_moonshot=target_moonshot,
        risk_reward_ratio=risk_reward,
        risk_pts=round(risk_per_share, 2),
        reward_pts=round(target_2 - entry_price, 2),
        confluence_factors=confluence_factors,
        catalyst_summary=catalyst_summary,
        suggested_action=action,
        execution_ticket=ticket,
        turnover_20d_cr=turnover_20d_cr,
        cap_tier=cap_tier,
        circuit_state=circuit_state,
        weekly_stage=weekly_stage,
        dist_52w_high_pct=dist_52w_high,
        dist_52w_low_pct=dist_52w_low,
        is_fo=is_fo,
        technical_score=tech_score,
        sector_score=sec_score,
        quality_score=qual_score,
        confluence_score=confluence_total,
        executive_verdict=exec_verdict,
        executive_summary=exec_summary,
        data_quality_label="💾 0ms Local Cache",
        horizon=horizon,
        cycle_state=cycle_state,
        eta_days=eta_days,
        eta_label=eta_label,
        catalyst_badges=catalyst_badges,
        institutional_catalysts=inst_report.to_dict(),
        is_extended=anti_fomo.is_extended,
        extension_status=anti_fomo.extension_status,
        no_chase_boundary=anti_fomo.no_chase_boundary,
        pullback_limit_entry=anti_fomo.pullback_limit_entry,
        dist_ema20_atr=anti_fomo.dist_ema20_atr,
        avwap_anchor=anti_fomo.avwap_anchor,
    )


# ── Full Universe Batch Scanner ──────────────────────────────────────


def scan_inflections_universe(
    universe: str = "multibagger_hunters",
    archetype_filter: str = "ALL",
    timing_filter: str = "ALL",
    horizon_filter: str = "ALL",
    min_score: int = 45,
    max_results: int = 40,
    min_turnover_cr: float = 0.0,
    cap_tier_filter: str = "ALL",
    use_local_cache: bool = True,
    bypass_inflection_cache: bool = False,
    sync_missing: bool = True,
    exchange: str = "NSE",
    parallel_workers: int = 24,
    df_cache: Optional[dict[str, pd.DataFrame]] = None,
    screener_prefilter: bool = False,
) -> InflectionScanResult:
    """
    Executes a parallel multi-threaded scan across the requested universe,
    identifying high-asymmetry inflection setups and ranking candidates.
    Supports instant local SQLite EOD reading across 500+ stocks, plus optional
    Fyers Screener v3 EOD prioritization/prefiltering.
    """
    t0 = time.perf_counter()
    timestamp_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # 1. Resolve Universe Symbols
    if df_cache:
        symbols = list(df_cache.keys())
        u_name = "In-Memory Cached Universe"
    else:
        # Increase max_stocks to 3000 to cover NIFTY 500, Microcap 250, and All NSE Liquid
        symbols, universe_desc = resolve_dynamic_universe(universe, max_stocks=3000)
        if not symbols:
            symbols = THEMATIC_PRESETS.get("multibagger_hunters", {}).get(
                "symbols", ["TRENT", "DIXON", "HAL", "BEL", "BSE", "COFORGE"]
            )
        u_name = THEMATIC_PRESETS.get(universe.lower(), {}).get("name", universe_desc)

        if len(symbols) > 40 and "PYTEST_CURRENT_TEST" not in os.environ:
            try:
                from market.fyers_screener_funnel import (
                    get_fyers_focus_targets,
                    merge_screener_priority,
                )

                if screener_prefilter:
                    eod_hits = get_fyers_focus_targets(
                        "eod_swing_candidates", top_n=40, candidate_pool=symbols
                    )
                    coil_hits = get_fyers_focus_targets(
                        "coiling_near_pivot", top_n=25, candidate_pool=symbols
                    )
                    merged_eod = list(dict.fromkeys(eod_hits + coil_hits))
                    if merged_eod:
                        symbols = merged_eod
                else:
                    symbols = merge_screener_priority(
                        symbols, top_screener_n=40, bucket="eod_swing_candidates"
                    )
            except Exception as e_inf_scr:
                logger.debug(
                    f"[InflectionScanner] EOD screener prioritization skipped: {e_inf_scr}"
                )

    norm_archetype = archetype_filter.upper().strip()
    norm_timing = timing_filter.upper().strip()
    norm_horizon = horizon_filter.upper().strip()
    norm_cap_tier = cap_tier_filter.upper().strip()

    # 0. Check SQLite Daily Precomputed Inflection Cache (< 20ms response)
    if use_local_cache and df_cache is None and not bypass_inflection_cache:
        try:
            from engine.eod_store import count_cached_inflections, get_cached_inflections_batch

            is_broad = universe.lower() in ("all_nse_liquid", "nifty_total_market", "nifty500")
            if count_cached_inflections(max_age_hours=24.0) >= 20:
                cached_data = get_cached_inflections_batch(
                    symbols=None if is_broad else symbols,
                    min_score=min_score,
                    min_turnover_cr=min_turnover_cr,
                    archetype=norm_archetype,
                    timing=norm_timing,
                    horizon=norm_horizon,
                    cap_tier=norm_cap_tier,
                    limit=max_results,
                    max_age_hours=24.0,
                )
                if cached_data:
                    reconstructed = []
                    arch_cnts = {}
                    tim_cnts = {}
                    hor_cnts = {}
                    for d in cached_data:
                        arch = d.get("primary_archetype", "VCP_PIVOT_BREAKOUT")
                        tim = d.get("timing_state", "TRIGGER_NOW")
                        hor = d.get("horizon", "MID_TERM")
                        arch_cnts[arch] = arch_cnts.get(arch, 0) + 1
                        tim_cnts[tim] = tim_cnts.get(tim, 0) + 1
                        hor_cnts[hor] = hor_cnts.get(hor, 0) + 1
                        valid_fields = {
                            k: v for k, v in d.items() if k in InflectionSetup.__dataclass_fields__
                        }
                        reconstructed.append(InflectionSetup(**valid_fields))

                    t1 = time.perf_counter()
                    sector_counts = {}
                    for c in reconstructed:
                        sector_counts[c.sector] = sector_counts.get(c.sector, 0) + 1
                    top_sectors = [
                        {"sector": sec, "count": count, "icon": _get_sector_icon(sec)}
                        for sec, count in sorted(
                            sector_counts.items(), key=lambda x: x[1], reverse=True
                        )[:5]
                    ]
                    return InflectionScanResult(
                        universe_id=universe,
                        universe_name=u_name,
                        archetype_filter=norm_archetype,
                        timing_filter=norm_timing,
                        horizon_filter=norm_horizon,
                        total_scanned=len(symbols),
                        total_qualified=len(reconstructed),
                        candidates=reconstructed[:max_results],
                        archetype_counts=arch_cnts,
                        timing_counts=tim_cnts,
                        horizon_counts=hor_cnts,
                        top_sectors=top_sectors,
                        scan_timestamp=timestamp_str,
                        execution_time_seconds=round(t1 - t0, 3),
                        cache_state="SQLITE_DAILY_PRECOMPUTED (<20ms)",
                        filtered_out_liquidity_count=0,
                    )
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )

    # Fast Liquidity & Minimum Bar Pre-Filter via SQLite Metadata (3ms)
    filtered_out_liquidity_count = 0
    if df_cache is None and use_local_cache and len(symbols) > 80:
        try:
            from engine.eod_store import get_symbol_meta_batch

            meta_map = get_symbol_meta_batch(symbols)
            if meta_map:
                active_symbols = []
                for s in symbols:
                    clean_s = canonical_alert_symbol(s)
                    m = meta_map.get(clean_s)
                    if m:
                        if m.get("bar_count", 0) < 25:
                            filtered_out_liquidity_count += 1
                            continue
                        if (
                            min_turnover_cr > 0
                            and (m.get("median_turnover_20d") or 0.0) < min_turnover_cr
                        ):
                            filtered_out_liquidity_count += 1
                            continue
                    active_symbols.append(s)
                symbols = active_symbols
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )

    cache_state = "REST_DIRECT"
    if df_cache is None and use_local_cache:
        try:
            from engine.eod_store import get_cached_ohlcv_batch, sync_universe_eod

            df_cache = get_cached_ohlcv_batch(symbols, days=504, copy=False)
            cache_state = "LOCAL_SQLITE_EOD"

            if sync_missing:
                missing = [
                    s for s in symbols if s not in df_cache and not s.upper().startswith("DUMMY")
                ]
                # Auto-sync up to 60 missing symbols synchronously only for focused universes (<= 100 stocks)
                # to prevent broad scans (2,000+ stocks) from blocking on obsolete/unlisted tickers
                if missing and len(missing) <= 60 and len(symbols) <= 100:
                    sync_universe_eod(missing, exchange=exchange)
                    newly_cached = get_cached_ohlcv_batch(missing, days=504, copy=False)
                    df_cache.update(newly_cached)
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )

    # Pre-fetch sector RRG matrix once to avoid hundreds of repetitive SQLite queries
    rrg_matrix: Optional[dict[str, Any]] = None
    try:
        from analysis.sector_rotation import get_sector_rrg_matrix

        rrg_matrix = {p.sector: p for p in get_sector_rrg_matrix()}
    except Exception:
        rrg_matrix = None

    # Pre-fetch forensic audits in batch from local store (30-day freshness)
    forensics_cache_map: dict[str, Any] = {}
    try:
        from engine.eod_store import get_cached_forensics_batch

        forensics_cache_map = get_cached_forensics_batch(symbols, max_age_days=30)
    except Exception as e_suppressed:
        logger.debug(
            f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
        )

    # 2. Parallel Evaluation
    candidates: list[InflectionSetup] = []

    def _worker(sym: str) -> Optional[InflectionSetup]:
        try:
            cached_df = df_cache.get(sym) if df_cache else None
            # If scanning via local cache and this symbol has no cached bars, do NOT block on slow REST calls
            if use_local_cache and (cached_df is None or len(cached_df) < 25):
                return None
            return evaluate_single_stock_inflection(
                sym,
                df=cached_df,
                exchange=exchange,
                min_turnover_cr=min_turnover_cr,
                allow_network=not use_local_cache,
                rrg_matrix=rrg_matrix,
                use_forensic_cache_only=True,
                forensics_data=forensics_cache_map.get(sym),
            )
        except Exception:
            return None

    from engine.shared_executors import get_scan_executor

    future_map = {
        get_scan_executor(max_workers=parallel_workers).submit(_worker, s): s for s in symbols
    }
    for future in concurrent.futures.as_completed(future_map):
        setup = future.result()
        if setup and setup.inflection_score >= min_score:
            candidates.append(setup)

    # Auto-save qualified setups into SQLite Daily Cache for instant < 20ms future hits
    if candidates and use_local_cache:
        try:
            from engine.eod_store import save_cached_inflections_batch

            save_cached_inflections_batch([c.to_dict() for c in candidates])
        except Exception as e_suppressed:
            logger.debug(
                f"[analysis.inflection_scanner] Non-fatal exception suppressed: {e_suppressed}"
            )

    # 3. Apply Filters
    filtered: list[InflectionSetup] = []
    archetype_counts: dict[str, int] = {}
    timing_counts: dict[str, int] = {}
    horizon_counts: dict[str, int] = {}

    for c in candidates:
        # Tally counts
        archetype_counts[c.primary_archetype] = archetype_counts.get(c.primary_archetype, 0) + 1
        timing_counts[c.timing_state] = timing_counts.get(c.timing_state, 0) + 1
        horizon_counts[c.horizon] = horizon_counts.get(c.horizon, 0) + 1

        # Check archetype filter
        if norm_archetype != "ALL" and c.primary_archetype != norm_archetype:
            continue

        # Check timing filter
        if norm_timing != "ALL" and c.timing_state != norm_timing:
            continue

        # Check horizon filter
        if norm_horizon != "ALL" and c.horizon != norm_horizon:
            continue

        # Check market cap tier filter
        if norm_cap_tier != "ALL" and c.cap_tier != norm_cap_tier:
            continue

        filtered.append(c)

    # 4. Sort descending by Inflection Score
    filtered.sort(key=lambda x: x.inflection_score, reverse=True)
    final_candidates = filtered[:max_results]

    # Sector summary
    sector_counts: dict[str, int] = {}
    for c in final_candidates:
        sector_counts[c.sector] = sector_counts.get(c.sector, 0) + 1

    top_sectors = [
        {"sector": sec, "count": count, "icon": _get_sector_icon(sec)}
        for sec, count in sorted(sector_counts.items(), key=lambda x: x[1], reverse=True)[:5]
    ]

    t1 = time.perf_counter()

    return InflectionScanResult(
        universe_id=universe,
        universe_name=u_name,
        archetype_filter=norm_archetype,
        timing_filter=norm_timing,
        horizon_filter=norm_horizon,
        total_scanned=len(symbols),
        total_qualified=len(final_candidates),
        candidates=final_candidates,
        archetype_counts=archetype_counts,
        timing_counts=timing_counts,
        horizon_counts=horizon_counts,
        top_sectors=top_sectors,
        scan_timestamp=timestamp_str,
        execution_time_seconds=round(t1 - t0, 3),
        cache_state=cache_state,
        filtered_out_liquidity_count=len(symbols) - len(candidates),
    )


# ── Universes Preset Metadata ────────────────────────────────────────


def get_inflection_universes() -> list[dict[str, Any]]:
    """Returns available universe presets with metadata and counts."""
    return [
        {
            "id": "multibagger_hunters",
            "name": "🚀 Multibagger Hunters (High ROCE & Growth)",
            "description": "High-growth compounders, Minervini trend candidates, and Kedia/Jhunjhunwala multibaggers.",
            "category": "ALPHA",
            "count": 45,
        },
        {
            "id": "momentum_breakouts",
            "name": "⚡ Momentum & Squeeze Breakouts",
            "description": "Volatility contractions, TTM squeezes coiling, and high RVOL volume expansion candidates.",
            "category": "ALPHA",
            "count": 50,
        },
        {
            "id": "nifty500",
            "name": "🇮🇳 NIFTY 500 (Complete 501 Stocks)",
            "description": "Top 500 Indian listed equities covering ~96% of total free-float market cap.",
            "category": "BROAD_MARKET",
            "count": 501,
        },
        {
            "id": "microcap_250",
            "name": "🌱 NIFTY Microcap 250 (High Asymmetry)",
            "description": "Nifty Microcap 250 emerging leaders before institutional discovery.",
            "category": "ALPHA",
            "count": 254,
        },
        {
            "id": "smallcap250",
            "name": "🚀 NIFTY Smallcap 250 Compounders",
            "description": "Nifty Smallcap 250 high-growth emerging corporate compounders.",
            "category": "GROWTH",
            "count": 251,
        },
        {
            "id": "midcap150",
            "name": "📈 NIFTY Midcap 150 Growth",
            "description": "Nifty Midcap 150 medium-sized industry champions.",
            "category": "CORE",
            "count": 150,
        },
        {
            "id": "nifty_total_market",
            "name": "🏛️ NIFTY Total Market (Top 750 Stocks)",
            "description": "Top 750 Indian listed equities across Large, Mid, Small, and Microcap spectrum.",
            "category": "BROAD_MARKET",
            "count": 755,
        },
        {
            "id": "all_nse_liquid",
            "name": "🇮🇳 All Liquid NSE Equities (~1,200+ Active)",
            "description": "Complete NSE actively listed Series EQ universe, dynamically turnover-filtered.",
            "category": "UNIVERSE",
            "count": 1250,
        },
        {
            "id": "auto_market_aware",
            "name": "🌐 Market-Aware (Top RRG Sectors)",
            "description": "Dynamically selects leading & improving sectors relative to NIFTY 50.",
            "category": "ADAPTIVE",
            "count": 60,
        },
        {
            "id": "nifty50",
            "name": "🏛️ NIFTY 50 (Large Cap Core)",
            "description": "India's top 50 blue chips with institutional derivatives & options liquidity.",
            "category": "BENCHMARK",
            "count": 50,
        },
        {
            "id": "fno_universe",
            "name": "⚡ Complete Liquid F&O Universe",
            "description": "All 217 liquid derivatives contracts eligible for single-stock futures & options.",
            "category": "DERIVATIVES",
            "count": 217,
        },
        {
            "id": "auto",
            "name": "🚗 Automobiles & Mobility",
            "description": "OEMs, 2-wheelers, commercial vehicles, EV supply chain & auto ancillaries.",
            "category": "SECTOR",
            "count": 21,
        },
        {
            "id": "metals",
            "name": "⛏️ Metals & Mining",
            "description": "Integrated steel, aluminium, copper rolling, zinc, and mining PSUs.",
            "category": "SECTOR",
            "count": 19,
        },
        {
            "id": "fmcg",
            "name": "🛒 FMCG, Retail & Consumption",
            "description": "Essential staples, packaged foods, apparel, quick-commerce, and retail chains.",
            "category": "SECTOR",
            "count": 28,
        },
        {
            "id": "infra",
            "name": "🏗️ Infrastructure & Capital Goods",
            "description": "Heavy electricals, power cables, automation, construction, and ports infrastructure.",
            "category": "SECTOR",
            "count": 47,
        },
        {
            "id": "realty",
            "name": "🏢 Real Estate & Housing",
            "description": "Top tier residential & commercial developers and REITs.",
            "category": "SECTOR",
            "count": 9,
        },
        {
            "id": "chemicals",
            "name": "🧪 Specialty Chemicals & Agri",
            "description": "Fluorochemicals, advanced intermediates, agrochemicals, and green chemistry.",
            "category": "SECTOR",
            "count": 24,
        },
        {
            "id": "telecom",
            "name": "📡 Telecom, Ports & Logistics",
            "description": "5G telecom carriers, optical fiber, seaport operators, and express logistics.",
            "category": "SECTOR",
            "count": 10,
        },
        {
            "id": "railways",
            "name": "🚆 Railways & Metro Infra",
            "description": "Vande Bharat Coaches, Freight Wagons, Metro Bogies, and Railway EPC (Titagarh, RVNL, IRFC).",
            "category": "THEMATIC",
            "count": 9,
        },
        {
            "id": "defence",
            "name": "🛡️ Defence & Aerospace",
            "description": "Indigenization compounders, HAL, BEL, Mazagon, Bharat Dynamics.",
            "category": "THEMATIC",
            "count": 13,
        },
        {
            "id": "energy",
            "name": "⚡ Energy & Power Transition",
            "description": "Power gen, transmission, renewable green energy, and PSU exploration.",
            "category": "SECTOR",
            "count": 24,
        },
        {
            "id": "it",
            "name": "💻 IT & Digital Engineering",
            "description": "Tier-1 & midcap IT services compounders tracking NASDAQ / global demand.",
            "category": "SECTOR",
            "count": 34,
        },
        {
            "id": "banking",
            "name": "🏦 Banking & Financial Services",
            "description": "Private Banks, PSU Banks, High-ROE NBFCs, and Capital Markets infrastructure.",
            "category": "SECTOR",
            "count": 26,
        },
        {
            "id": "pharma",
            "name": "💊 Pharma & Healthcare",
            "description": "CDMO, Active Pharmaceutical Ingredients (API), and domestic formulations.",
            "category": "SECTOR",
            "count": 44,
        },
        {
            "id": "commodities",
            "name": "🪙 MCX Commodities Futures",
            "description": "Gold, Silver, Crude Oil, Natural Gas, Copper, Zinc, Aluminium continuous futures.",
            "category": "COMMODITY",
            "count": 15,
        },
        {
            "id": "etfs",
            "name": "📊 Leading Exchange Traded Funds",
            "description": "Equity Index, Bullion, Sectoral and Global Tech ETFs.",
            "category": "ETF",
            "count": 12,
        },
        {
            "id": "currencies",
            "name": "💱 Currency Derivatives (CDS)",
            "description": "RBI-approved Indian currency pairs (USDINR, EURINR, GBPINR, JPYINR).",
            "category": "CURRENCY",
            "count": 4,
        },
    ]
