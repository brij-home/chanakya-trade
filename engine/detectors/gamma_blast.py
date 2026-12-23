"""
Options Gamma Blast detector (Early Warning & Ignited triggers on call/put writer capitulation).
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from typing import Any, Optional

from config.constants import FNO_INDEX_ROOTS, IST
from engine.alert_identity import (
    canonical_alert_symbol,
    get_session_phase_slot,
)
from engine.alert_model import AutoAlert
from market.single_flight_cache import BoundedTTLCache

logger = logging.getLogger(__name__)


class _BoundedStrikeSnapshotCache:
    """Thread-safe, LRU-bounded strike OI snapshot store backed by BoundedTTLCache (SSOT)."""

    def __init__(self, max_size: int = 4096) -> None:
        # Freshness window (<=300s) is checked against caller timestamp (supports mocked clocks).
        self._cache: BoundedTTLCache[str, tuple[float, int, int]] = BoundedTTLCache(
            ttl_seconds=None, max_size=max_size, name="gamma_blast_oi_snapshots"
        )

    def get(
        self, key: str, default: Optional[tuple[float, int, int]] = None
    ) -> Optional[tuple[float, int, int]]:
        val = self._cache.get(key)
        return val if val is not None else default

    def __getitem__(self, key: str) -> tuple[float, int, int]:
        val = self._cache.get(key)
        if val is None:
            raise KeyError(key)
        return val

    def __setitem__(self, key: str, value: tuple[float, int, int]) -> None:
        self._cache.set(key, value, timestamp=float(value[0]))

    def clear(self) -> int:
        return self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)


# Bounded strike snapshot cache: contract_key -> (timestamp, oi, volume)
_STRIKE_OI_SNAPSHOTS = _BoundedStrikeSnapshotCache(max_size=4096)


def reset_all() -> None:
    """Reset module-level strike OI snapshot cache (session/test reset hook)."""
    _STRIKE_OI_SNAPSHOTS.clear()


def compute_gamma_conviction(
    *,
    is_index: bool,
    vol_oi_ratio: float,
    oi_change: int,
    oi_chg_pct: float,
    pchange: float,
    volume: int,
    c_vol: float,
    stage: str,
    strike_diff_pct: float,
    sweep_active: bool,
    tp: Any = None,
    spread_pct: Optional[float] = None,
    is_wall_breakout: bool = False,
    is_physical_week: bool = False,
    gamma_regime: str = "NEUTRAL",
    is_acceleration_zone: bool = False,
    is_narrow_cpr: bool = False,
) -> int:
    """
    Computes institutional conviction score (60 - 98) for Gamma Blast setups.

    Quality Pillars:
      1. Base foundation: 62 pts
      2. True Writer Capitulation (ΔOI < 0): up to +18 pts based on % OI shedding
         - When ΔOI >= 0 (writers adding resistance): capped at max +6 pts only if pchange > 0
      3. Turnover Intensity (vol_oi_ratio): up to +15 pts
      4. Absolute Volume & Liquidity depth: up to +8 pts (filters illiquid contracts)
      5. Stage verification: +6 pts for IGNITED vs preliminary early warning
      6. Moneyness / Gamma Convexity sweet spot (ATM <= 0.35%): +5 pts, (Near-ATM <= 0.70%): +2 pts
      7. SMC Structural Anchor (PDL/PDH sweep + wick rejection): +6 pts
      8. Trade Plan Structural Asymmetry (R:R >= 1:2.0 viable): +5 pts
      9. Major OI Wall Breakout (+6 pts for breaking through max OI wall with negative ΔOI)
      10. Order Book Spread Audit (+3 pts for tight spread <= 1.0%, -4 pts for wide > 2.5%)
      11. SEBI Physical Settlement Week Friction (-4 pts for single stock near-month unless explosive)
      12. Institutional Dealer GEX Acceleration Zone (+4 pts for acceleration, -2 pts for pinning)
    """
    score = 62.0

    # 1. Writer capitulation vs supply resistance
    if oi_change < 0:
        # True writer panic/covering
        score += min(18.0, abs(oi_chg_pct) * 0.8)
    else:
        # Writers adding supply: only award if buyers are aggressively absorbing
        score += min(6.0, max(0.0, pchange * 0.5))

    # 2. Turnover intensity (vol / OI ratio)
    score += min(15.0, max(0.0, (vol_oi_ratio - 0.5) * 6.0))

    # 3. Absolute volume depth (institutional footprint)
    if is_index:
        score += min(8.0, volume / 10000.0)
    else:
        score += min(8.0, c_vol / 80.0)

    # 4. Stage verification
    if stage == "IGNITED":
        score += 6.0

    # 5. Moneyness (ATM gamma sweet spot has maximum gamma sensitivity)
    abs_diff = abs(strike_diff_pct)
    if abs_diff <= 0.35:
        score += 5.0
    elif abs_diff <= 0.70:
        score += 2.0

    # 6. SMC structural sweep
    if sweep_active:
        score += 6.0

    # 7. Trade plan asymmetry viability
    if tp and getattr(tp, "is_asymmetry_viable", False):
        score += 5.0

    # 8. Major OI Wall Breakout
    if is_wall_breakout:
        score += 6.0

    # 9. Bid-ask spread audit
    if spread_pct is not None and spread_pct > 0:
        if spread_pct <= 1.0:
            score += 3.0
        elif spread_pct > 2.5:
            score -= 4.0

    # 10. Physical settlement week penalty (single stock near-month)
    if is_physical_week and vol_oi_ratio < 2.0:
        score -= 4.0

    # 11. Institutional Dealer GEX Acceleration Zone
    if is_acceleration_zone or gamma_regime == "NEGATIVE_GAMMA_ACCELERATION":
        score += 4.0
    elif gamma_regime == "POSITIVE_GAMMA_PIN" and not sweep_active and vol_oi_ratio < 2.0:
        score -= 2.0

    # 12. Narrow CPR Trend Expansion Boost
    if is_narrow_cpr:
        score += 5.0

    return min(98, max(60, int(round(score))))


def _resolve_option_ltp(
    contract_sym: str,
    quotes_map: Optional[dict[str, Any]] = None,
) -> float:
    """Resolve option LTP from shared cycle quotes_map first, then quote cache/REST fallback."""
    if quotes_map and contract_sym:
        clean_k = contract_sym.split(":", 1)[-1].strip()
        q_hit = (
            quotes_map.get(contract_sym)
            or quotes_map.get(f"NFO:{clean_k}")
            or quotes_map.get(f"BFO:{clean_k}")
            or quotes_map.get(clean_k)
        )
        if q_hit is not None:
            val = float(getattr(q_hit, "last_price", 0.0) or getattr(q_hit, "ltp", 0.0) or 0.0)
            if val > 0.0:
                return val
    try:
        from market.quotes import get_ltp

        fetched = get_ltp(contract_sym)
        if fetched and fetched > 0:
            return float(fetched)
    except Exception as e_suppressed:
        logger.debug(f"[engine.detectors.gamma_blast] Quote fallback skipped: {e_suppressed}")
    return 0.0


def detect_gamma_blast(
    underlying: str,
    spot: float,
    chain: list[Any],
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    prev_day_high: Optional[float] = None,
    prev_day_low: Optional[float] = None,
    now_dt: Optional[datetime] = None,
    quotes_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """
    Evaluates options chain for explosive Gamma Blast early-warning and ignite triggers.

    Leading Indicators:
      - Negative Change in OI (Call/Put writers closing positions in panic).
      - Volume / OI Ratio >= 1.8x (massive intraday turnover vs accumulated open interest).
      - Spot price reclaiming or breaking away from intraday VWAP.
      - ATM & near-OTM strike proximity (within ±1.5% of spot).
      - PDH/PDL Liquidity Sweep + Wick Rejection (institutional supply/demand OB reversal).

    VWAP Gate Policy:
      - CE: spot must be >= vwap * 0.998 (spot holding or above VWAP = bullish).
      - PE: spot must be <= vwap * 1.008 (0.8% buffer — experts buy PEs at supply/OB rejection
            BEFORE spot actually breaks down; hard reject was causing systematic PE misses).
      - PDH Sweep bypass: if spot tagged day_high and rejected with a wick, the VWAP gate
            is lifted for PE — structural reversal signal supersedes VWAP position.
    """
    if not chain or spot <= 0:
        return []

    alerts: list[AutoAlert] = []
    now_dt = now_dt or datetime.now(IST)
    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    is_opening_drive = now_dt.hour == 9 and now_dt.minute <= 45
    clean_sym = canonical_alert_symbol(underlying)
    phase_slot = get_session_phase_slot(now_dt)
    is_test_env = os.environ.get("CHANAKYA_TESTING") == "1" or "PYTEST_CURRENT_TEST" in os.environ

    vix_val = None
    try:
        from market.indices import get_vix

        vix_val = get_vix()
    except Exception:
        vix_val = None
    is_high_iv_risk = bool(vix_val is not None and vix_val >= 18.0)
    high_vix_tag = (
        f" | ⚠️ HIGH VIX ({vix_val:.1f}): Elevated IV crush risk; prefer Deep ITM or Defined-Risk Spreads."
        if is_high_iv_risk
        else ""
    )

    # Institutional Liquidity & Significance Filters (SEBI / F&O standard):
    is_index = underlying.upper() in FNO_INDEX_ROOTS
    from engine.position_sizer import get_lot_size

    _first_c = chain[0] if chain else None
    _chain_exp = (
        getattr(_first_c, "expiry_date", None) or getattr(_first_c, "expiry", None)
        if _first_c is not None
        else None
    )
    try:
        lot_sz = (
            get_lot_size(underlying, expiry_date=_chain_exp)
            if _chain_exp
            else get_lot_size(underlying)
        ) or 1
    except TypeError:
        lot_sz = get_lot_size(underlying) or 1
    is_bse = underlying.upper() in ("SENSEX", "BANKEX")
    opt_exchange = "BFO" if is_bse else "NFO"

    ce_contracts = [c for c in chain if getattr(c, "option_type", "") == "CE"]
    pe_contracts = [c for c in chain if getattr(c, "option_type", "") == "PE"]

    effective_vwap = vwap if (vwap and vwap > 0) else spot

    # ── Institutional Dealer Gamma Exposure (GEX) Surface Analysis ─────────────
    from market.options import compute_chain_gex

    gex_data = compute_chain_gex(chain, spot, underlying=underlying, lot_size=lot_sz)
    net_gex = gex_data.get("net_gex", 0.0)
    gamma_regime = gex_data.get("gamma_regime", "NEUTRAL")
    gex_flip_strike = gex_data.get("gex_flip_strike", spot)
    is_acceleration_zone = gex_data.get("is_acceleration_zone", False)

    # ── PDH / PDL Liquidity Sweep Detection (Fix 3) ────────────────────────────
    # Detects when spot has swept previous session or intraday extreme and rejected/bounced
    # — the highest-conviction SMC reversal signal.
    # An active sweep REQUIRES:
    #   1. Extreme was tested (within 0.15% or pierced)
    #   2. Spot has actively bounced/pulled back >= 0.10% (cannot be resting at the extreme tick)
    #   3. Spot is holding on the safe side of the key reference level
    _spot_bounce_from_low = (
        ((spot - day_low) / max(1.0, spot) * 100) if (day_low and spot >= day_low) else 0.0
    )
    _spot_pullback_from_high = (
        ((day_high - spot) / max(1.0, spot) * 100) if (day_high and spot <= day_high) else 0.0
    )

    # ── PDH / PDL Liquidity Sweep Detection (Strict Fail-Closed) ───────────────
    # Detects when spot has swept previous session extreme (PDL/PDH) and rejected/bounced
    # — the highest-conviction SMC reversal signal.
    # An active PDL sweep REQUIRES:
    #   1. prev_day_low exists (> 0)
    #   2. day_low pierced or tested within 0.60% of prev_day_low
    #   3. Spot has bounced >= 0.10% off session low and reclaimed back above PDL (spot >= prev_day_low * 0.999)
    # Strict Fail-Closed: If prev_day_low is None/0, PDL sweep CANNOT be claimed!
    _pdl_tested = bool(
        prev_day_low
        and prev_day_low > 0
        and day_low
        and day_low <= (prev_day_low * 1.002)
        and (prev_day_low - day_low) / prev_day_low * 100 <= 0.60
    )

    _pdl_sweep_active = bool(
        _pdl_tested
        and prev_day_low
        and prev_day_low > 0
        and _spot_bounce_from_low >= 0.10  # Requires verified bounce off session low!
        and spot >= prev_day_low * 0.999  # Reclaiming back above PDL
    )

    _pdh_tested = bool(
        prev_day_high
        and prev_day_high > 0
        and day_high
        and day_high >= (prev_day_high * 0.998)
        and (day_high - prev_day_high) / prev_day_high * 100 <= 0.60
    )

    _pdh_sweep_active = bool(
        _pdh_tested
        and prev_day_high
        and prev_day_high > 0
        and _spot_pullback_from_high >= 0.10  # Requires verified rejection off session high!
        and spot <= prev_day_high * 1.001  # Holding back below PDH
    )

    # ── PDL / PDH Proximity Gates (Previous Session Levels) ─────────────────────
    # When current spot is very close to yesterday's key levels, the dynamics change:
    #
    # Near PDL (Previous Day Low):
    #   → Buying PE risks hitting a major demand wall right below → suppress PE (opposing demand)
    #   → CE bounce off PDL is a high-probability structural reversal → boost CE conviction
    #
    # Near PDH (Previous Day High):
    #   → Buying CE risks hitting a major supply wall right above → suppress CE (opposing supply)
    #   → PE rejection at PDH is a high-probability structural reversal → boost PE conviction
    #
    # Bypass: If a sweep is already confirmed (_pdl_sweep_active / _pdh_sweep_active),
    # these gates are skipped — the sweep itself confirms directional intent.
    pdl_proximity_threshold = 0.0025  # 0.25% of spot = "at PDL"
    pdh_proximity_threshold = 0.0025  # 0.25% of spot = "at PDH"

    _near_pdl = bool(
        prev_day_low
        and prev_day_low > 0
        and spot >= prev_day_low  # spot is above PDL (not broken yet)
        and (spot - prev_day_low) / spot <= pdl_proximity_threshold
    )
    _near_pdh = bool(
        prev_day_high
        and prev_day_high > 0
        and spot <= prev_day_high  # spot is below PDH (not broken yet)
        and (prev_day_high - spot) / spot <= pdh_proximity_threshold
    )

    # For PE: being at PDL means the demand wall is right below — extra headroom risk
    # Bypass when _pdl_sweep_active (spot has already swept and bounced: that IS the CE setup)
    _pe_near_pdl_suppressed = _near_pdl and not _pdl_sweep_active

    # For CE: being at PDH means the supply wall is right above — extra headroom risk
    # Bypass when _pdh_sweep_active (spot has already swept and wicked: that IS the PE setup)
    _ce_near_pdh_suppressed = _near_pdh and not _pdh_sweep_active

    if _near_pdl and is_index:
        logger.debug(
            f"[GammaBlast] {underlying}: Near PDL ₹{prev_day_low:,.1f} "  # type: ignore[str-format]
            f"(spot ₹{spot:,.1f}, gap {((spot - prev_day_low) / spot * 100):.3f}%). "
            f"PE suppressed={'Yes' if _pe_near_pdl_suppressed else 'No (sweep active)'}. "
            f"CE conviction boosted +6."
        )
    if _near_pdh and is_index:
        logger.debug(
            f"[GammaBlast] {underlying}: Near PDH ₹{prev_day_high:,.1f} "  # type: ignore[str-format]
            f"(spot ₹{spot:,.1f}, gap {((prev_day_high - spot) / spot * 100):.3f}%). "
            f"CE suppressed={'Yes' if _ce_near_pdh_suppressed else 'No (sweep active)'}. "
            f"PE conviction boosted +6."
        )

    # ── Central Pivot Range (CPR) Geometry & Daily Levels Overhead Gate (SSOT) ─
    cpr_data: dict[str, Any] = {}
    is_narrow_cpr = False
    is_wide_cpr = False
    cpr_ce = None
    cpr_pe = None
    try:
        from engine.daily_levels import evaluate_cpr_gate, get_daily_levels

        dl = get_daily_levels(underlying)
        cpr_ce = evaluate_cpr_gate(
            underlying, spot, "BULLISH", dl=dl, boundary_proximity_pct=0.0035
        )
        cpr_pe = evaluate_cpr_gate(
            underlying, spot, "BEARISH", dl=dl, boundary_proximity_pct=0.0035
        )
        cpr_data = cpr_ce.cpr_data
        is_narrow_cpr = cpr_ce.is_narrow
        is_wide_cpr = cpr_ce.is_wide
    except Exception as e_cpr:
        logger.debug(f"[GammaBlast] CPR lookup error for {clean_sym}: {e_cpr}")

    # ── Major Open Interest Concentration Walls ─────────────────────────────────
    # The strike with maximum Call OI acts as an institutional resistance ceiling.
    # The strike with maximum Put OI acts as an institutional support floor.
    max_ce_oi_strike = 0.0
    max_ce_oi_val = 0
    max_ce_oi_chg = 0
    for c_obj in ce_contracts:
        c_oi_val = int(getattr(c_obj, "oi", 0) or 0)
        if c_oi_val > max_ce_oi_val:
            max_ce_oi_val = c_oi_val
            max_ce_oi_strike = float(getattr(c_obj, "strike", 0.0) or 0.0)
            max_ce_oi_chg = int(getattr(c_obj, "oi_change", 0) or 0)

    max_pe_oi_strike = 0.0
    max_pe_oi_val = 0
    max_pe_oi_chg = 0
    for p_obj in pe_contracts:
        p_oi_val = int(getattr(p_obj, "oi", 0) or 0)
        if p_oi_val > max_pe_oi_val:
            max_pe_oi_val = p_oi_val
            max_pe_oi_strike = float(getattr(p_obj, "strike", 0.0) or 0.0)
            max_pe_oi_chg = int(getattr(p_obj, "oi_change", 0) or 0)

    from engine.detectors.gamma_blast_side import evaluate_gamma_side

    common_kwargs: dict[str, Any] = {
        "underlying": underlying,
        "clean_sym": clean_sym,
        "spot": spot,
        "effective_vwap": effective_vwap,
        "day_high": day_high,
        "day_low": day_low,
        "prev_day_high": prev_day_high,
        "prev_day_low": prev_day_low,
        "now_dt": now_dt,
        "now_iso": now_iso,
        "phase_slot": phase_slot,
        "is_opening_drive": is_opening_drive,
        "is_test_env": is_test_env,
        "is_index": is_index,
        "lot_sz": lot_sz,
        "opt_exchange": opt_exchange,
        "vix_val": vix_val,
        "is_high_iv_risk": is_high_iv_risk,
        "high_vix_tag": high_vix_tag,
        "net_gex": net_gex,
        "gamma_regime": gamma_regime,
        "gex_flip_strike": gex_flip_strike,
        "is_acceleration_zone": is_acceleration_zone,
        "pdl_sweep_active": _pdl_sweep_active,
        "pdh_sweep_active": _pdh_sweep_active,
        "near_pdl": _near_pdl,
        "near_pdh": _near_pdh,
        "cpr_data": cpr_data,
        "is_narrow_cpr": is_narrow_cpr,
        "is_wide_cpr": is_wide_cpr,
        "quotes_map": quotes_map,
        "snapshot_cache": _STRIKE_OI_SNAPSHOTS,
        "conviction_fn": compute_gamma_conviction,
        "resolve_ltp_fn": _resolve_option_ltp,
        "time_fn": time.time,
    }
    alerts.extend(
        evaluate_gamma_side(
            "CE",
            contracts=ce_contracts,
            near_wall_suppressed=_ce_near_pdh_suppressed,
            cpr_gate=cpr_ce,
            max_side_oi_strike=max_ce_oi_strike,
            max_side_oi_val=max_ce_oi_val,
            max_side_oi_chg=max_ce_oi_chg,
            **common_kwargs,
        )
    )
    alerts.extend(
        evaluate_gamma_side(
            "PE",
            contracts=pe_contracts,
            near_wall_suppressed=_pe_near_pdl_suppressed,
            cpr_gate=cpr_pe,
            max_side_oi_strike=max_pe_oi_strike,
            max_side_oi_val=max_pe_oi_val,
            max_side_oi_chg=max_pe_oi_chg,
            **common_kwargs,
        )
    )
    return alerts
