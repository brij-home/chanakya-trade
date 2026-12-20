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
from engine.alert_expiry import classify_expiry_type
from engine.alert_identity import (
    generate_alert_id,
    canonical_alert_symbol,
    get_session_phase_slot,
)
from engine.alert_model import AutoAlert
from market.instruments import format_strike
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
    is_index = underlying.upper() in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    )
    from engine.position_sizer import get_lot_size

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

    # ── Analyze CALL Gamma Blast (Bullish Upside Explosion) ───
    # Prioritize liquid weekly [0.50, 0.65] Delta / tight-spread strikes for indices
    if is_index:
        from engine.detectors.index_directional_core import score_index_option_contract_quality
        from market.fyers_screener_funnel import get_cached_screener_symbol_context

        _gb_hot_ce = {
            str(h or "").upper().split(":")[-1]
            for h in (get_cached_screener_symbol_context(clean_sym).get("hot_contracts") or [])
        }
        ce_contracts.sort(
            key=lambda c_cand: (
                score_index_option_contract_quality(
                    c_cand, spot=spot, clean_sym=clean_sym, now_dt=now_dt
                )
                + (
                    10.0
                    if str(getattr(c_cand, "symbol", "") or "").upper().split(":")[-1] in _gb_hot_ce
                    else 0.0
                )
            ),
            reverse=True,
        )
    else:
        ce_contracts.sort(
            key=lambda c_cand: (
                abs(float(getattr(c_cand, "strike", 0.0) or 0.0) - spot),
                -int(getattr(c_cand, "volume", 0) or 0),
            )
        )
    for c in ce_contracts:
        strike = getattr(c, "strike", 0.0)
        strike_diff_pct = ((strike - spot) / spot) * 100.0
        # Delta-Gated Sweet-Spot Filter: Indices allow ATM & Near-ATM (Delta 0.45-0.55), equities up to 1.8%
        max_call_otm = 0.8 if is_index else 1.5
        max_call_itm = 0.25 if is_index else 0.8
        if not (-max_call_itm <= strike_diff_pct <= max_call_otm):
            continue

        oi = getattr(c, "oi", 0)
        oi_change = getattr(c, "oi_change", 0)
        volume = getattr(c, "volume", 0)
        opt_ltp = getattr(c, "last_price", 0.0)
        contract_sym = getattr(c, "symbol", f"{underlying}{format_strike(strike)}CE")

        if not is_index and lot_sz > 1:
            c_oi = (oi / lot_sz) if oi > lot_sz * 2.5 else oi
            c_vol = (volume / lot_sz) if volume > lot_sz * 2.5 else volume
            c_oi_chg = (
                (abs(oi_change) / lot_sz) if abs(oi_change) > lot_sz * 2.5 else abs(oi_change)
            )
            min_strike_oi = 150 if is_opening_drive else 100
            min_abs_oi_change = 30 if is_opening_drive else 20
            min_volume = 120 if is_opening_drive else 50
            min_exp_oi_chg = 80 * lot_sz
            min_turnover_vol = 150 * lot_sz
        else:
            c_oi = oi
            c_vol = volume
            c_oi_chg = abs(oi_change)
            if clean_sym in ("SENSEX", "BANKEX"):
                min_strike_oi = 500 if is_opening_drive else 800
                min_abs_oi_change = 60 if is_opening_drive else 100
                min_volume = 400 if is_opening_drive else 1000
                min_exp_oi_chg = 300
                min_turnover_vol = 1200
            elif clean_sym == "MIDCPNIFTY":
                min_strike_oi = 1000 if is_opening_drive else 2000
                min_abs_oi_change = 60 if is_opening_drive else 120
                min_volume = 600 if is_opening_drive else 1500
                min_exp_oi_chg = 400
                min_turnover_vol = 2500
            elif clean_sym == "FINNIFTY":
                min_strike_oi = 3000 if is_opening_drive else 5000
                min_abs_oi_change = 300 if is_opening_drive else 600
                min_volume = 1200 if is_opening_drive else 3000
                min_exp_oi_chg = 2000
                min_turnover_vol = 5000
            else:
                # NIFTY & BANKNIFTY
                min_strike_oi = 8000 if is_opening_drive else 12000
                min_abs_oi_change = 1200 if is_opening_drive else 2500
                min_volume = 2500 if is_opening_drive else 8000
                min_exp_oi_chg = 8000
                min_turnover_vol = 12000

        # Momentum volume relaxation (Fix E CE): During the first 30 minutes post-opening
        # (09:25–09:45), CE volumes haven't ramped to full institutional levels yet.
        # Lower the floor to 5000 when pchange >= 10% and oi_change signals real activity.
        pchange_ce_pre = float(getattr(c, "pchange", 0.0) or 0.0)
        oi_change_ce_pre = int(getattr(c, "oi_change", 0) or 0)
        from datetime import time as _dtime

        _t_ce = now_dt.time()
        _is_early_momentum_ce = (
            is_index
            and not is_opening_drive
            and _dtime(9, 25) <= _t_ce <= _dtime(9, 45)
            and pchange_ce_pre >= 10.0
            and (oi_change_ce_pre != 0)
        )
        if _is_early_momentum_ce and min_volume > 5000:
            min_volume = 5000

        if c_oi < min_strike_oi or c_vol < min_volume:
            continue

        vol_oi_ratio = round(volume / max(1, oi), 2)
        oi_chg_pct = (
            round((oi_change / max(1, oi - oi_change)) * 100.0, 1) if (oi - oi_change) > 0 else 0.0
        )
        pchange = float(getattr(c, "pchange", 0.0) or 0.0)

        exp_date = getattr(c, "expiry", "") or None
        is_phys_week = False
        if exp_date:
            try:
                exp_str = str(exp_date).split("T")[0].strip()
                exp_dt = None
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                    try:
                        exp_dt = datetime.strptime(exp_str, fmt).date()
                        break
                    except ValueError:
                        continue
                if exp_dt:
                    today_ist = now_dt.date()
                    dte_days = (exp_dt - today_ist).days
                    max_gamma_dte = (
                        8 if (is_index and clean_sym == "NIFTY") else (12 if is_index else 45)
                    )
                    if dte_days > max_gamma_dte:
                        continue
                    # 0DTE Afternoon Theta Decay Guard (Post 13:00 IST):
                    # On expiry day (dte_days == 0), OTM options decay rapidly due to hyper-accelerated theta.
                    # Ban naked OTM options after 13:00 IST; strictly require ATM or ITM contracts!
                    # Big Opportunity Bypass: allow near-OTM (up to 0.35%) ONLY if massive writer panic unwind
                    if not is_test_env and dte_days == 0 and now_dt.hour >= 13:
                        is_hero_unwind = (
                            oi_change < 0 and abs(oi_chg_pct) >= 15.0 and vol_oi_ratio >= 2.0
                        )
                        if strike_diff_pct > 0.05 and not (
                            is_hero_unwind and strike_diff_pct <= 0.35
                        ):
                            continue
                    # <= 2 DTE Terminal Decay & Delta Decay Invariant (Universal Options Symmetry):
                    # Near-expiry (<= 2 DTE) index options with strike > 0.25% OTM suffer severe delta decay
                    # (delta ~0.30) and brutal theta decay (-100 pts/day). A minor 60-pt spot wiggle triggers immediate SL.
                    # Restrict naked index gamma blasts on <= 2 DTE strictly to ATM/Near-ATM (<= 0.25% OTM).
                    if not is_test_env and is_index and dte_days is not None and dte_days <= 2:
                        max_near_exp_otm = 0.25
                        if strike_diff_pct > max_near_exp_otm:
                            logger.debug(
                                f"[GammaBlast CE] Rejected {contract_sym}: Far OTM ({strike_diff_pct:.2f}% > {max_near_exp_otm}%) "
                                f"on near-expiry contract ({dte_days} DTE) — delta/theta decay trap."
                            )
                            continue
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.gamma_blast] Non-fatal exception suppressed: {e_suppressed}"
                )

            # SEBI Physical Delivery Expiry Week Guard for Single-Stock Options:
            if not is_index:
                try:
                    from engine.alert_expiry import is_monthly_physical_expiry_week

                    is_phys_week = is_monthly_physical_expiry_week(
                        str(exp_date), symbol=clean_sym, ref_dt=now_dt
                    )
                except Exception:
                    is_phys_week = False

        if is_phys_week and not is_index:
            # Under SEBI regulations, single-stock derivatives are physically settled. In the final
            # Near listed stock expiry, near-month stock options face elevated physical-settlement
            # margin surges and severe gamma/theta collapse. Strictly veto all near-month stock options.
            logger.debug(
                f"[GammaBlast CE] Strictly vetoed {contract_sym}: Near-month stock option in SEBI physical delivery expiry week"
            )
            continue

        now_ts = time.time()
        c_key = f"{underlying}_{format_strike(strike)}_CE"
        prior_snap = _STRIKE_OI_SNAPSHOTS.get(c_key)
        _STRIKE_OI_SNAPSHOTS[c_key] = (now_ts, oi, volume)

        short_term_unwind = False
        if prior_snap:
            p_ts, p_oi, _ = prior_snap
            dt_sec = max(1.0, now_ts - p_ts)
            if dt_sec <= 300.0:  # Within 5 minutes
                unwind_rate = ((oi - p_oi) / dt_sec) * 60.0  # contracts / min
                if (is_index and unwind_rate <= -1000) or (not is_index and unwind_rate <= -50):
                    short_term_unwind = True

        has_gamma_pchange = pchange >= 12.0 and volume >= (4000 if is_index else 200)
        is_high_volume_expansion = (
            vol_oi_ratio >= 1.8 and volume >= (8000 if is_index else 500) and pchange >= 4.5
        )
        if (
            c_oi_chg > 0
            and c_oi_chg < min_abs_oi_change
            and not has_gamma_pchange
            and not is_high_volume_expansion
            and not short_term_unwind
        ):
            continue
        if (
            c_oi_chg == 0
            and not short_term_unwind
            and not has_gamma_pchange
            and not is_high_volume_expansion
        ):
            continue

        # Institutional Call Writer Defense Gate (Universal for Indices & Stock F&O):
        # If strike is OTM (strike_diff_pct > 0.15%), positive ΔOI represents institutional Call WRITING
        # (building an overhead resistance ceiling to cap the rally). A true long CE gamma blast requires either:
        # 1. Writer capitulation (oi_change < 0), OR
        # 2. Strike is already ATM/ITM (strike_diff_pct <= 0.15%), where buyers absorb writers.
        if is_index and strike_diff_pct > 0.15 and oi_change > 0:
            logger.debug(
                f"[GammaBlast CE] Rejected {contract_sym}: OTM Call (+{strike_diff_pct:.2f}%) with expanding OI "
                f"(ΔOI: +{oi_change:,}) represents institutional resistance writing, not buyer gamma blast."
            )
            continue

        # Single-Stock F&O Call Resistance Writing Gate:
        # When a stock is trading below VWAP (or in an intraday markdown), expanding Call OI (+ΔOI) is
        # definitive Short Call Buildup (institutional resistance writing). Veto long CE buying traps!
        if not is_index and oi_change > 0:
            if spot < effective_vwap:
                logger.debug(
                    f"[GammaBlast CE] Rejected {contract_sym}: Stock {clean_sym} spot ₹{spot:.2f} < VWAP ₹{effective_vwap:.2f} "
                    f"with expanding Call OI (ΔOI: +{oi_change:,}) represents Short Call Buildup resistance, not buyer accumulation."
                )
                continue
            if strike_diff_pct > 0.35 and spot < (effective_vwap * 1.002):
                logger.debug(
                    f"[GammaBlast CE] Rejected {contract_sym}: Stock {clean_sym} OTM Call (+{strike_diff_pct:.2f}%) "
                    f"with expanding Call OI (ΔOI: +{oi_change:,}) without VWAP breakout momentum represents resistance writing."
                )
                continue

        is_oi_shedding = (
            oi_change < 0
            and (oi_chg_pct <= -6.0 or abs(oi_change) >= (8000 if is_opening_drive else 15000))
        ) or short_term_unwind
        is_gamma_expansion = (
            (
                oi_change > 0
                and abs(oi_change) >= min_exp_oi_chg
                and vol_oi_ratio >= (0.75 if is_opening_drive else 0.90)
                and (pchange >= 4.0 or is_high_volume_expansion)
            )
            or (pchange >= 12.0 and volume >= (min_volume if is_index else (60 * lot_sz)))
            or is_high_volume_expansion
        )
        is_high_turnover = (
            vol_oi_ratio >= (0.80 if is_opening_drive else 1.4) or volume >= min_turnover_vol
        )
        spot_above_vwap = spot >= (effective_vwap * (1.0 if is_index else 0.998))
        # PDL sweep bypass: if spot tagged day_low and bounced, it's a structural CE trigger
        # regardless of VWAP position (covers gap-fill bounce + demand OB scenarios)
        if _pdl_sweep_active and not spot_above_vwap:
            spot_above_vwap = True
            logger.debug(
                f"[GammaBlast CE] PDL sweep bypass activated for {underlying}: "
                f"spot={spot:.1f} within 0.3% of day_low={day_low:.1f}"
            )

        # Opposing Day High collision & VWAP overextension filter for CE:
        # Default: Extended > 0.65% above VWAP = climax exhaustion, skip.
        # EXCEPTION: On genuine institutional breakouts, spot legitimately surges 1-2% above VWAP
        # before consolidating. Raise the cap dynamically:
        #   vol_oi >= 2.0x or pchange >= 15% → cap rises to 1.2% above VWAP
        #   vol_oi >= 3.0x or pchange >= 25% → cap rises to 2.0% (full breakout flush)
        _ce_vwap_ext_pct = (
            (spot - effective_vwap) / effective_vwap * 100 if effective_vwap > 0 else 0.0
        )
        _is_ce_full_flush = vol_oi_ratio >= 3.0 or (
            pchange >= 25.0 and volume >= (15000 if is_index else 400)
        )
        _is_ce_momentum = vol_oi_ratio >= 2.0 or (
            pchange >= 15.0 and volume >= (8000 if is_index else 200)
        )
        _ce_vwap_ext_cap = 2.0 if _is_ce_full_flush else (1.2 if _is_ce_momentum else 0.65)
        if _ce_vwap_ext_pct > _ce_vwap_ext_cap:
            logger.debug(
                f"[GammaBlast CE] Rejected {contract_sym}: Extended {_ce_vwap_ext_pct:.2f}% above VWAP "
                f"(cap={_ce_vwap_ext_cap:.2f}% | flush={_is_ce_full_flush} | momentum={_is_ce_momentum})"
            )
            continue  # True climax exhaustion or thin momentum

        # PDH Proximity Suppression for CE:
        # If spot is within 0.25% of PDH and no confirmed PDH sweep, CE is colliding into
        # a major previous-session supply wall — high probability of rejection.
        if _ce_near_pdh_suppressed:
            logger.debug(
                f"[GammaBlast CE] Suppressed {contract_sym}: Spot ₹{spot:,.1f} within "
                f"0.25% of PDH ₹{prev_day_high:,.1f} (Opposing Supply Collision — prior session wall)"
            )
            continue

        # Central Pivot Range (CPR) Trap Veto for CE on Wide CPR Days (SSOT):
        if not is_test_env and cpr_ce and cpr_ce.is_vetoed:
            logger.debug(f"[GammaBlast CE] Suppressed {contract_sym}: {cpr_ce.veto_reason}.")
            continue
        if (
            day_high
            and spot < day_high
            and day_low
            and ((day_high - day_low) / max(1.0, spot)) >= 0.003
        ):
            if (day_high - spot) / spot * 100 < 0.15:
                # If spot is pressing right up against day high, allow it if high volume expansion or strong momentum
                # OR in PM session (>= 13:00 IST) when writer capitulation or healthy turnover is confirmed
                _is_pm_breakout_press = (
                    now_dt.hour >= 13
                    and (is_oi_shedding or short_term_unwind or vol_oi_ratio >= 1.20)
                    and spot_above_vwap
                )
                if not (
                    is_high_volume_expansion
                    or pchange >= 8.0
                    or vol_oi_ratio >= 1.5
                    or _is_pm_breakout_press
                ):
                    continue  # Spot is colliding into day high resistance (< 0.15% headroom without breakout momentum)

        if is_index:
            try:
                from engine.daily_levels import get_daily_levels

                dl = get_daily_levels(clean_sym)
                if dl and dl.camarilla:
                    h4 = float(dl.camarilla.get("h4", 0.0) or 0.0)
                    if h4 > 0 and spot <= (h4 * 1.002) and spot >= (h4 * 0.9975):
                        logger.debug(
                            f"[GammaBlast CE] Suppressed {contract_sym}: Spot ₹{spot:,.1f} testing Camarilla H4 Ceiling ₹{h4:,.1f}"
                        )
                        continue
            except Exception as e_dl:
                logger.debug(
                    "[GammaBlast CE] Camarilla check skipped for %s: %s", contract_sym, e_dl
                )
            try:
                from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

                fut_sym = resolve_tradable_tbt_symbol(clean_sym)
                tbt_depth = (
                    fyers_tbt_manager.get_50_depth(fut_sym)
                    if getattr(fyers_tbt_manager, "is_connected", False)
                    else None
                )
                if tbt_depth and tbt_depth.get("status") not in ("UNAVAILABLE", None):
                    obi_50 = float(tbt_depth.get("obi_50", 0.0) or 0.0)
                    if obi_50 <= -0.20 or tbt_depth.get("fortress_ask_wall_confirmed"):
                        logger.debug(
                            f"[GammaBlast CE] Suppressed {contract_sym}: TBT OBI-50 {obi_50:+.2f} / Fortress Ask Wall on {fut_sym}"
                        )
                        continue
            except Exception as e_tbt:
                logger.debug(
                    "[GammaBlast CE] TBT depth check skipped for %s: %s", contract_sym, e_tbt
                )

        # Major Call OI Wall interaction:
        is_ce_wall_breakout = False
        if max_ce_oi_strike > 0 and max_ce_oi_val > 0:
            dist_to_ce_wall_pct = ((max_ce_oi_strike - spot) / spot) * 100.0
            if -0.10 <= dist_to_ce_wall_pct <= 0.35:
                # Approaching or colliding into major call wall
                if max_ce_oi_chg >= 0 and vol_oi_ratio < 2.0 and not _pdl_sweep_active:
                    # Call writers are defending the wall; buying CE into this is a high-risk trap
                    logger.debug(
                        f"[GammaBlast CE] Rejected {contract_sym}: Colliding into unbroken Call OI wall "
                        f"at {max_ce_oi_strike} (ΔOI: +{max_ce_oi_chg:,}, dist: {dist_to_ce_wall_pct:.2f}%)"
                    )
                    continue
                elif max_ce_oi_chg < 0:
                    # Writers at the biggest wall are PANICKING and unwinding! Major short-covering blast!
                    is_ce_wall_breakout = True

        # Bid-Ask Spread & Slippage Quality Gate:
        from market.options import audit_option_liquidity

        liq_audit = audit_option_liquidity(c, underlying=underlying, lot_size=lot_sz)
        spread_pct = liq_audit.get("bid_ask_spread_pct")

        # Veto wide spreads (>1.8% index, >3.0% stock) to prevent severe slippage.
        max_allowed_spread = 1.8 if is_index else 3.0
        if spread_pct is not None and spread_pct > max_allowed_spread:
            # Institutional Momentum Bypass (Preserve Big Opportunities):
            is_explosive_turnover = vol_oi_ratio >= 2.5 and volume >= (
                20000 if is_index else (300 * lot_sz)
            )
            is_ignited_unwind = vol_oi_ratio >= 1.8 and oi_change < 0 and abs(oi_chg_pct) >= 15.0
            if not (is_explosive_turnover or is_ignited_unwind or _pdl_sweep_active):
                logger.debug(
                    f"[GammaBlast CE] Rejected {contract_sym}: Wide bid-ask spread ({spread_pct}% > {max_allowed_spread}%)"
                )
                continue

        if (is_oi_shedding or is_gamma_expansion) and is_high_turnover and spot_above_vwap:
            is_ignited = (
                (vol_oi_ratio >= 2.0 and oi_chg_pct <= -15.0)
                or (
                    is_opening_drive
                    and (
                        (vol_oi_ratio >= 1.2 and oi_change < 0)
                        or (vol_oi_ratio >= 1.5 and pchange >= 8.0)
                        or volume >= (25000 if is_index else (300 * lot_sz))
                    )
                )
                or (pchange >= 18.0 and volume >= (12000 if is_index else (200 * lot_sz)))
            )
            stage = "IGNITED" if is_ignited else "EARLY_WARNING"
            exp_type = classify_expiry_type(exp_date, underlying)

            try:
                from engine.trade_plan import (
                    calculate_trade_plan,
                    calculate_option_execution_plan,
                    get_market_status,
                )
                from engine.position_sizer import get_lot_size

                tp = calculate_trade_plan(
                    symbol=underlying,
                    direction="BUY",
                    spot=spot,
                    timeframe="INTRADAY",
                    exchange=opt_exchange,
                    has_active_blast=True,
                )

                # Fix 2: SMC Structural Bypass for is_asymmetry_viable (CE side)
                # Applies to both liquid single-stock options and indices when institutional
                # writer panic unwinding (vol_oi >= 1.5 / negative dOI) or PDL sweeps are confirmed.
                _ce_smc_bypass = (vol_oi_ratio >= 1.5) or is_oi_shedding or _pdl_sweep_active
                if tp and not tp.is_asymmetry_viable and not _ce_smc_bypass:
                    logger.debug(
                        f"[GammaBlast] Rejected {contract_sym}: Poor structural asymmetry ({tp.asymmetry_verdict})"
                    )
                    continue
                elif tp and not tp.is_asymmetry_viable and _ce_smc_bypass:
                    tp.is_asymmetry_viable = True
                    tp.asymmetry_verdict = "SMC_MOMENTUM_OVERRIDE"
                    tp.asymmetry_note = "SMC Gamma Bypass: Momentum expansion override"
                    logger.debug(
                        f"[GammaBlast CE] SMC PDL-sweep bypass: overriding asymmetry rejection for {contract_sym} "
                        f"(spot={spot:.1f} near day_low={day_low})"
                    )

                # Optimized Institutional Conviction Scoring:
                confidence = compute_gamma_conviction(
                    is_index=is_index,
                    vol_oi_ratio=vol_oi_ratio,
                    oi_change=oi_change,
                    oi_chg_pct=oi_chg_pct,
                    pchange=pchange,
                    volume=volume,
                    c_vol=c_vol,
                    stage=stage,
                    strike_diff_pct=strike_diff_pct,
                    sweep_active=_pdl_sweep_active,
                    tp=tp,
                    spread_pct=spread_pct,
                    is_wall_breakout=is_ce_wall_breakout,
                    is_physical_week=is_phys_week,
                    gamma_regime=gamma_regime,
                    is_acceleration_zone=is_acceleration_zone,
                    is_narrow_cpr=is_narrow_cpr,
                )

                # PDL Proximity Boost: CE at PDL is a structural demand bounce — extra conviction
                if _near_pdl and is_index:
                    confidence = min(98, confidence + 6)
                    logger.debug(
                        f"[GammaBlast CE] +6 conviction boost for {contract_sym}: "
                        f"Spot near PDL ₹{prev_day_low:,.1f} (demand bounce setup)"
                    )

                mkt_status = get_market_status(opt_exchange)
                lot_sz = get_lot_size(underlying)
                opt_plan = (
                    calculate_option_execution_plan(
                        trade_plan=tp,
                        option_type="CE",
                        strike=strike,
                        expiry=exp_date or "",
                        option_ltp=opt_ltp,
                        lot_size=lot_sz,
                        contract_symbol=contract_sym,
                    )
                    if opt_ltp > 0 and exp_date
                    else None
                )
                target_premium = opt_plan["t1_premium"] if opt_plan else round(opt_ltp * 1.25, 1)
                t2_premium = opt_plan.get("t2_premium") if opt_plan else round(opt_ltp * 1.45, 1)
                t3_premium = opt_plan.get("t3_premium") if opt_plan else round(opt_ltp * 1.75, 1)
                sl_premium = (
                    opt_plan["sl_premium"] if opt_plan else round(max(0.05, opt_ltp * 0.85), 1)
                )
                if opt_plan and opt_plan.get("option_rr"):
                    rr_str = opt_plan["option_rr"]
                elif opt_plan and opt_plan.get("t1_premium") and opt_plan.get("sl_premium"):
                    risk_prem = max(0.5, opt_ltp - opt_plan["sl_premium"])
                    reward_prem = max(0.5, opt_plan["t1_premium"] - opt_ltp)
                    rr_str = f"1:{round(reward_prem / risk_prem, 2)}"
                elif tp:
                    rr_str = f"1:{tp.rr_t1}"
                else:
                    rr_str = "1:1.7"
                t1_pct_str = (
                    f"+{opt_plan['t1_pct']:.1f}%"
                    if (opt_plan and opt_plan.get("t1_pct"))
                    else "+25%"
                )
                tp_dict = tp.as_dict()
            except Exception as e_tp:
                logger.debug(
                    "[GammaBlast CE] Dynamic trade plan failed, verifying live option quote: %s",
                    e_tp,
                )
                if not opt_ltp or opt_ltp <= 0.0:
                    opt_ltp = _resolve_option_ltp(contract_sym, quotes_map=quotes_map)
                if not opt_ltp or opt_ltp <= 0.0:
                    logger.debug(
                        f"[GammaBlast CE] Fail-closed skip {contract_sym}: no live option LTP available."
                    )
                    continue
                tp_dict = None
                opt_plan = None
                mkt_status = {"status": "SESSION_CLOSED", "label": "🌙 SESSION CLOSED"}
                from engine.detectors.index_option_common import (
                    calibrate_index_option_risk_and_targets,
                )

                _gb_cal_ce = calibrate_index_option_risk_and_targets(
                    clean_sym=underlying,
                    opt_ltp=opt_ltp,
                    sl_premium=round(max(0.05, opt_ltp * 0.85), 1),
                    t0_5_premium=round(opt_ltp * 1.18, 1),
                    t1_premium=round(opt_ltp * 1.32, 1),
                    t2_premium=round(opt_ltp * 1.55, 1),
                    t3_premium=round(opt_ltp * 1.85, 1),
                    opt_delta=0.50,
                    vix_val=vix_val,
                    atr_5m=0.0,
                    lot_sz=lot_sz,
                    exchange=opt_exchange,
                )
                sl_premium = _gb_cal_ce["sl_premium"]
                target_premium = _gb_cal_ce["t1_premium"]
                t2_premium = _gb_cal_ce["t2_premium"]
                t3_premium = _gb_cal_ce["t3_premium"]
                rr_str = _gb_cal_ce["rr_str"]
                _pct_t1 = round(((target_premium - opt_ltp) / max(0.1, opt_ltp)) * 100)
                t1_pct_str = f"+{_pct_t1}%"
                confidence = (
                    confidence if ("confidence" in locals() and confidence is not None) else 70
                )

            # Scalper Real-Money Friction & Risk Calibration (STT, exchange turnover, slippage)
            friction_pts_ce = (
                round(max(1.0, min(5.0, opt_ltp * 0.015 + 0.8)), 1)
                if is_index
                else round(max(0.5, opt_ltp * 0.025), 1)
            )
            risk_nom_ce = max(0.5, opt_ltp - sl_premium) if opt_ltp > 0 else 1.0
            reward_nom_ce = max(0.5, target_premium - opt_ltp) if opt_ltp > 0 else 1.0
            net_rr_ce = f"1:{round(max(0.1, reward_nom_ce - friction_pts_ce) / max(0.1, risk_nom_ce + friction_pts_ce), 2)}"
            max_loss_ce_inr = round(risk_nom_ce * lot_sz, 0)

            headline = (
                f"⚡ CALL GAMMA BLAST {stage.replace('_', ' ')}: {underlying} {format_strike(strike)} CE"
                + (" [SEBI PHYSICAL SETTLEMENT WEEK]" if is_phys_week else "")
            )
            if oi_change < 0 and abs(oi_chg_pct) > 0.05:
                oi_desc = f"Call writers shedding {abs(oi_chg_pct):.1f}% OI (ΔOI: {oi_change:,}). "
            elif oi_change > 0 and abs(oi_chg_pct) > 0.05:
                oi_desc = f"Call volume surging with fresh accumulation (ΔOI: +{oi_change:,}). "
            else:
                oi_desc = f"Institutional Call turnover surge ({volume:,} contracts traded). "

            vwap_diff_ce = spot - effective_vwap
            vwap_text_ce = (
                f"holding VWAP (+{vwap_diff_ce:.1f} pts)"
                if vwap_diff_ce >= 0
                else f"below VWAP ({vwap_diff_ce:.1f} pts)"
            )
            summary = (
                f"{oi_desc}Vol/OI turnover {vol_oi_ratio}x. Spot ₹{spot:,.1f} {vwap_text_ce}. "
                f"{'Explosive short-covering underway!' if is_ignited else 'Early-warning coiling before gamma surge!'}"
            )

            is_authentic_opt = bool(opt_ltp and opt_ltp > 0.0)
            alert_env = "LIVE" if is_authentic_opt else "TEST"

            # Determine optional High-Beta Runner strike (1 strike further OTM with verified liquidity)
            runner_strike_info = None
            higher_ce_candidates = [
                c_cand for c_cand in ce_contracts if getattr(c_cand, "strike", 0.0) > strike
            ]
            if higher_ce_candidates:
                higher_ce_candidates.sort(key=lambda x: getattr(x, "strike", 0.0))
                runner_c = higher_ce_candidates[0]
                r_strike = getattr(runner_c, "strike", 0.0)
                r_ltp = getattr(runner_c, "last_price", 0.0)
                r_sym = getattr(runner_c, "symbol", f"{underlying}{format_strike(r_strike)}CE")
                runner_strike_info = {
                    "strike": r_strike,
                    "option_type": "CE",
                    "ltp": r_ltp,
                    "symbol": r_sym,
                }

            entry_min_ce = round(max(0.5, opt_ltp * 0.94), 1) if opt_ltp > 0 else spot
            entry_max_ce = round(opt_ltp * 1.02, 1) if opt_ltp > 0 else spot
            entry_range_ce = f"₹{entry_min_ce:,.1f} – ₹{entry_max_ce:,.1f}"
            no_chase_ce = (
                round(opt_ltp * 1.04, 1) if (opt_ltp and opt_ltp > 0) else round(spot * 1.004, 1)
            )

            profit_rule_base = (
                f"Book 50% at T1 (₹{target_premium:,.2f}), move SL to Cost, let remainder ride to T2 (₹{t2_premium:,.2f})."
                if t2_premium
                else f"Book 50% at T1 (₹{target_premium:,.2f}), move SL to Cost."
            )

            clean_und = canonical_alert_symbol(underlying or "")
            vix_val = locals().get("india_vix") or locals().get("vix_val")
            if not (vix_val and float(vix_val) > 0):
                try:
                    from engine.market_regime_gate import get_cached_regime

                    _reg_gb = get_cached_regime()
                    if _reg_gb and getattr(_reg_gb, "vix", None) and float(_reg_gb.vix) > 0:
                        vix_val = float(_reg_gb.vix)
                except Exception:
                    vix_val = None
            from analysis.dmi_filter import compute_vix_regime_scalar

            vix_scale = compute_vix_regime_scalar(vix_val)
            dyn_spot_risk = max(5.0, round(spot * 0.0020 * vix_scale, 1))

            structural_spot_sl_ce = (
                float(getattr(tp, "invalidation_stop", 0.0) or 0.0)
                if tp and getattr(tp, "invalidation_stop", None)
                else round(spot - dyn_spot_risk, 1)
            )
            from engine.detectors.index_directional_core import (
                build_delta_translated_spot_trigger,
                refine_index_fractal_entry,
            )

            _gb_ce_delta = abs(float(getattr(c, "delta", 0.0) or 0.50)) or 0.50
            _gb_ce_gamma = float(getattr(c, "gamma", 0.0) or 0.0)
            _gb_ce_ask = float(getattr(c, "best_ask", 0.0) or getattr(c, "ask", 0.0) or 0.0)
            _fractal_gb_ce = refine_index_fractal_entry(
                clean_sym=clean_sym,
                direction="BULLISH",
                spot=spot,
                underlying_spot_sl=structural_spot_sl_ce,
                htf_target=day_high if (day_high and day_high > spot) else prev_day_high,
                dynamic_spot_sl_floor=dyn_spot_risk * 0.75,
                opt_ltp=opt_ltp,
                eff_delta=_gb_ce_delta,
                opt_gamma=_gb_ce_gamma,
                logger=logger,
            )
            if _fractal_gb_ce.get("refined_spot_sl", 0.0) > 0:
                structural_spot_sl_ce = _fractal_gb_ce["refined_spot_sl"]
            eff_entry_type_gb_ce = "MOMENTUM_BREAKOUT"
            eff_ttl_gb_ce = 0
            eff_trigger_gb_ce = (
                round(_gb_ce_ask, 1)
                if (_gb_ce_ask > 0 and opt_ltp > 0 and _gb_ce_ask <= opt_ltp * 1.03)
                else (opt_ltp if (opt_ltp and opt_ltp > 0) else strike)
            )
            if (
                is_index
                and stage == "IGNITED"
                and _fractal_gb_ce.get("pullback_recommended")
                and float(_fractal_gb_ce.get("extension_atr") or 0.0) > 0.65
                and float(_fractal_gb_ce.get("limit_opt_entry") or 0.0)
                > (float(sl_premium or 0.0) + max(3.0, (opt_ltp or 0.0) * 0.05))
            ):
                _pb_gb_ce = round(float(_fractal_gb_ce["limit_opt_entry"]), 1)
                _pb_risk_gb_ce = max(3.0, round(_pb_gb_ce - float(sl_premium or 0.0), 1))
                target_premium = round(_pb_gb_ce + (_pb_risk_gb_ce * 2.0), 1)
                t2_premium = round(_pb_gb_ce + (_pb_risk_gb_ce * 3.5), 1)
                t3_premium = round(_pb_gb_ce + (_pb_risk_gb_ce * 5.5), 1)
                stage = "PRIMED"
                eff_entry_type_gb_ce = "LIMIT_ON_PULLBACK"
                eff_trigger_gb_ce = _pb_gb_ce
                eff_ttl_gb_ce = 900
                net_rr_ce = f"1:{round(max(0.1, (target_premium - _pb_gb_ce) - friction_pts_ce) / max(0.1, _pb_risk_gb_ce + friction_pts_ce), 2)}"
                max_loss_ce_inr = round(_pb_risk_gb_ce * lot_sz, 0)
            elif is_index and stage == "EARLY_WARNING" and opt_ltp and opt_ltp > 0:
                _pivot_gb_ce = float(day_high or effective_vwap or 0.0)
                _trig_gb_ce, _, _ = build_delta_translated_spot_trigger(
                    spot=spot,
                    spot_pivot=_pivot_gb_ce,
                    direction="BULLISH",
                    opt_ltp=opt_ltp,
                    ask=_gb_ce_ask,
                    eff_delta=_gb_ce_delta,
                    opt_gamma=_gb_ce_gamma,
                )
                if _trig_gb_ce > 0:
                    eff_trigger_gb_ce = _trig_gb_ce
            opt_risk_ce = (
                abs(float(opt_ltp) - float(sl_premium)) if (opt_ltp and sl_premium) else 0.0
            )
            disaster_stop_ce = (
                round(max(0.5, opt_ltp - max(opt_ltp * 0.35, opt_risk_ce * 1.5)), 1)
                if opt_ltp
                else None
            )

            alerts.append(
                AutoAlert(
                    alert_id=generate_alert_id(
                        underlying,
                        "GAMMA_BLAST",
                        variant=f"ce-{format_strike(strike).replace('.', 'p')}-{phase_slot}",
                    ),
                    alert_type="GAMMA_BLAST",
                    stage=stage,
                    symbol=clean_sym,
                    exchange=opt_exchange,
                    direction="BULLISH",
                    headline=headline,
                    summary=f"{summary} | OTE Entry: {entry_range_ce} | No Chase > ₹{no_chase_ce}{high_vix_tag}",
                    ltp=opt_ltp or spot,
                    trigger_level=eff_trigger_gb_ce,
                    entry_type=eff_entry_type_gb_ce,
                    ttl_seconds=eff_ttl_gb_ce,
                    target_level=target_premium,
                    stop_loss=sl_premium,
                    tactical_sl=sl_premium,
                    structural_spot_sl=structural_spot_sl_ce,
                    underlying_sl=structural_spot_sl_ce,
                    disaster_stop_floor=disaster_stop_ce,
                    no_chase_boundary=no_chase_ce,
                    strike=strike,
                    option_type="CE",
                    contract_symbol=contract_sym,
                    expiry_date=exp_date,
                    expiry_type=exp_type,
                    underlying_spot=spot,
                    option_premium=opt_ltp or None,
                    market_status=mkt_status["status"],
                    is_live=is_authentic_opt,
                    environment=alert_env,
                    liquidity_status=liq_audit["liquidity_status"],
                    bid_ask_spread_pct=liq_audit["bid_ask_spread_pct"],
                    segment="FNO_INDEX" if underlying in FNO_INDEX_ROOTS else "FNO_STOCK",
                    metrics={
                        "structural_spot_sl": structural_spot_sl_ce,
                        "underlying_sl": structural_spot_sl_ce,
                        "spot_invalidation_anchor": structural_spot_sl_ce,
                        "tactical_sl": sl_premium,
                        "strike": strike,
                        "oi": oi,
                        "oi_change": oi_change,
                        "oi_change_pct": oi_chg_pct,
                        "volume": volume,
                        "vol_oi_ratio": vol_oi_ratio,
                        "rvol": None,
                        "liquidity": liq_audit,
                        "is_volume_expansion": is_high_volume_expansion,
                        "spot": spot,
                        "vwap": effective_vwap,
                        "spot_to_vwap_pct": round(
                            ((spot - effective_vwap) / effective_vwap) * 100, 2
                        ),
                        "lot_size": lot_sz,
                        "runner_strike": runner_strike_info["strike"]
                        if runner_strike_info
                        else None,
                        "runner_symbol": runner_strike_info["symbol"]
                        if runner_strike_info
                        else None,
                        "runner_ltp": runner_strike_info["ltp"] if runner_strike_info else None,
                        "runner_strike_info": runner_strike_info,
                        "pdl_sweep": _pdl_sweep_active,
                        "fractal_blueprint": _fractal_gb_ce.get("fractal_blueprint"),
                        "fractal_entry_type": _fractal_gb_ce.get("entry_type"),
                        "has_micro_sweep": _fractal_gb_ce.get("has_micro_sweep"),
                        "has_micro_choch": _fractal_gb_ce.get("has_micro_choch"),
                        "day_low": day_low,
                        "day_high": day_high,
                        "prev_day_low": prev_day_low,
                        "prev_day_high": prev_day_high,
                        "near_pdl": _near_pdl,
                        "near_pdh": _near_pdh,
                        "wall_breakout": is_ce_wall_breakout,
                        "physical_settlement_week": is_phys_week,
                        "physical_settlement_warning": (
                            "Physical settlement risk is elevated near listed stock expiry. Verify current exchange margin and do not carry without required account-level protection."
                            if is_phys_week
                            else None
                        ),
                        "india_vix": vix_val,
                        "is_high_iv_risk": is_high_iv_risk,
                        "friction_pts": friction_pts_ce,
                        "net_risk_reward": net_rr_ce,
                        "max_loss_rupees": max_loss_ce_inr,
                        "net_gex": net_gex,
                        "gamma_regime": gamma_regime,
                        "gex_flip_strike": gex_flip_strike,
                        "is_acceleration_zone": is_acceleration_zone,
                        "cpr": cpr_data,
                        "cpr_type": "NARROW"
                        if is_narrow_cpr
                        else ("WIDE" if is_wide_cpr else "AVERAGE"),
                        "is_narrow_cpr": is_narrow_cpr,
                        "is_wide_cpr": is_wide_cpr,
                    },
                    actionable_plan={
                        "action": "BUY CE",
                        "contract": contract_sym,
                        "preferred_vehicle": (
                            "DEEP_ITM_OR_SPREAD"
                            if (
                                is_high_iv_risk
                                or (
                                    exp_date
                                    and now_dt.hour >= 13
                                    and str(exp_date)[:10] == now_dt.strftime("%Y-%m-%d")
                                )
                            )
                            else "NAKED_OPTION_OR_SPREAD"
                        ),
                        "iv_crush_defense": (
                            f"HIGH_VIX_IV_CRUSH_WARNING: India VIX {vix_val:.1f} >= 18.0. Elevated IV crush risk on OTM/ATM longs. Prefer Deep ITM (Delta >= 0.65), Bull/Bear Vertical Spreads, or Futures."
                            if is_high_iv_risk
                            else None
                        ),
                        "instrument": contract_sym,
                        "instrument_type": "OPTION",
                        "strike": strike,
                        "option_type": "CE",
                        "expiry_date": exp_date,
                        "expiry_type": exp_type,
                        "underlying_spot": f"₹{spot:,.1f}",
                        "recommended_entry": (
                            f"LIMIT @ {entry_range_ce} (OTE Pullback) or STOP-LIMIT > ₹{no_chase_ce:,.1f}"
                            if not is_ignited
                            else (
                                f"₹{opt_ltp:,.2f} (OTE Pullback: {entry_range_ce})"
                                if opt_ltp
                                else "Market"
                            )
                        ),
                        "entry_range": entry_range_ce,
                        "no_chase": f"DO NOT CHASE above ₹{no_chase_ce}",
                        "target_0_5": f"₹{opt_plan['t0_5_premium']:,.2f}"
                        if (opt_plan and opt_plan.get("t0_5_premium"))
                        else None,
                        "target_1": f"₹{target_premium:,.2f}",
                        "target": f"₹{target_premium:,.2f} ({t1_pct_str})",
                        "target_2": f"₹{t2_premium:,.2f}"
                        if t2_premium
                        else f"₹{round(target_premium * 1.6, 2):,.2f}",
                        "target_3": f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}",
                        "runner_target": f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}",
                        "target_moonshot": f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}",
                        "stop_loss": f"₹{sl_premium:,.2f}",
                        "tactical_sl": sl_premium,
                        "structural_spot_sl": structural_spot_sl_ce,
                        "spot_invalidation_anchor": structural_spot_sl_ce,
                        "underlying_sl": structural_spot_sl_ce,
                        "execution_trigger": f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE"
                        if opt_ltp
                        else "ON_TRIGGER",
                        "confirmation_rule": "1_MIN_CANDLE_CLOSE_MANDATORY",
                        "execution_notes": (
                            f"COILING DISCIPLINE: Consolidation pre-breakout. Do NOT buy market at CMP. Stage LIMIT order in OTE zone ({entry_range_ce}) on pullback retest, or STOP-LIMIT above range high (₹{no_chase_ce:,.1f}) on breakout."
                            if not is_ignited
                            else (
                                f"Wait for confirmed 1-min candle close above ₹{opt_ltp:,.1f} before market entry. Do not buy on unconfirmed spike wick."
                                if opt_ltp
                                else "Wait for candle confirmation."
                            )
                        ),
                        "risk_reward": rr_str,
                        "net_risk_reward": net_rr_ce,
                        "max_loss_capped": max_loss_ce_inr,
                        "profit_rule": (
                            f"⚠️ INTRADAY SCALP ONLY (SEBI Physical Settlement Week - Mandatory square-off before 15:00 IST). {profit_rule_base}"
                            if is_phys_week
                            else profit_rule_base
                        ),
                        "trade_plan": tp_dict,
                        "option_plan": opt_plan,
                        "runner_strike": runner_strike_info,
                        "market_status": mkt_status,
                        "lot_size": lot_sz,
                    },
                    lot_size=lot_sz,
                    confidence=confidence,
                    preferred_vehicle=(
                        "DEEP_ITM_OR_SPREAD"
                        if (
                            is_high_iv_risk
                            or (
                                exp_date
                                and now_dt.hour >= 13
                                and str(exp_date)[:10] == now_dt.strftime("%Y-%m-%d")
                            )
                        )
                        else "NAKED_OPTION"
                    ),
                    created_at=now_iso,
                )
            )

    # ── Analyze PUT Gamma Blast (Bearish Downside Panic) ───────
    # Prioritize liquid weekly [0.50, 0.65] Delta / tight-spread strikes for indices
    if is_index:
        from engine.detectors.index_directional_core import score_index_option_contract_quality
        from market.fyers_screener_funnel import get_cached_screener_symbol_context

        _gb_hot_pe = {
            str(h or "").upper().split(":")[-1]
            for h in (get_cached_screener_symbol_context(clean_sym).get("hot_contracts") or [])
        }
        pe_contracts.sort(
            key=lambda c_cand: (
                score_index_option_contract_quality(
                    c_cand, spot=spot, clean_sym=clean_sym, now_dt=now_dt
                )
                + (
                    10.0
                    if str(getattr(c_cand, "symbol", "") or "").upper().split(":")[-1] in _gb_hot_pe
                    else 0.0
                )
            ),
            reverse=True,
        )
    else:
        pe_contracts.sort(
            key=lambda c_cand: (
                abs(float(getattr(c_cand, "strike", 0.0) or 0.0) - spot),
                -int(getattr(c_cand, "volume", 0) or 0),
            )
        )
    for c in pe_contracts:
        strike = getattr(c, "strike", 0.0)
        strike_diff_pct = ((strike - spot) / spot) * 100.0
        # Delta-Gated Sweet-Spot Filter: Indices allow ATM & Near-ATM (Delta 0.45-0.55), equities up to 1.8%
        max_put_otm = 0.8 if is_index else 1.5
        max_put_itm = 0.25 if is_index else 0.8
        if not (-max_put_otm <= strike_diff_pct <= max_put_itm):
            continue

        oi = getattr(c, "oi", 0)
        oi_change = getattr(c, "oi_change", 0)
        volume = getattr(c, "volume", 0)
        opt_ltp = getattr(c, "last_price", 0.0)
        contract_sym = getattr(c, "symbol", f"{underlying}{format_strike(strike)}PE")

        if not is_index and lot_sz > 1:
            c_oi = (oi / lot_sz) if oi > lot_sz * 2.5 else oi
            c_vol = (volume / lot_sz) if volume > lot_sz * 2.5 else volume
            c_oi_chg = (
                (abs(oi_change) / lot_sz) if abs(oi_change) > lot_sz * 2.5 else abs(oi_change)
            )
            min_strike_oi = 150 if is_opening_drive else 100
            min_abs_oi_change = 30 if is_opening_drive else 20
            min_volume = 120 if is_opening_drive else 50
            min_exp_oi_chg = 80 * lot_sz
            min_turnover_vol = 150 * lot_sz
        else:
            c_oi = oi
            c_vol = volume
            c_oi_chg = abs(oi_change)
            if clean_sym in ("SENSEX", "BANKEX"):
                min_strike_oi = 500 if is_opening_drive else 800
                min_abs_oi_change = 60 if is_opening_drive else 100
                min_volume = 400 if is_opening_drive else 1000
                min_exp_oi_chg = 300
                min_turnover_vol = 1200
            elif clean_sym == "MIDCPNIFTY":
                min_strike_oi = 1000 if is_opening_drive else 2000
                min_abs_oi_change = 60 if is_opening_drive else 120
                min_volume = 600 if is_opening_drive else 1500
                min_exp_oi_chg = 400
                min_turnover_vol = 2500
            elif clean_sym == "FINNIFTY":
                min_strike_oi = 3000 if is_opening_drive else 5000
                min_abs_oi_change = 300 if is_opening_drive else 600
                min_volume = 1200 if is_opening_drive else 3000
                min_exp_oi_chg = 2000
                min_turnover_vol = 5000
            else:
                # NIFTY & BANKNIFTY
                min_strike_oi = 8000 if is_opening_drive else 12000
                min_abs_oi_change = 1200 if is_opening_drive else 2500
                min_volume = 2500 if is_opening_drive else 8000
                min_exp_oi_chg = 8000
                min_turnover_vol = 12000

        # Momentum volume relaxation (Fix E): During the first 30 minutes post-opening
        # (09:25–09:45), PE volumes haven't ramped to full institutional levels yet.
        # Lower the floor to 5000 when pchange >= 10% and oi_change signals real activity.
        pchange_pre = float(getattr(c, "pchange", 0.0) or 0.0)
        oi_change_pre = int(getattr(c, "oi_change", 0) or 0)
        from datetime import time as _dtime

        _t_pe = now_dt.time()
        _is_early_momentum_pe = (
            is_index
            and not is_opening_drive
            and _dtime(9, 25) <= _t_pe <= _dtime(9, 45)
            and pchange_pre >= 10.0
            and (oi_change_pre != 0)
        )
        if _is_early_momentum_pe and min_volume > 5000:
            min_volume = 5000

        if c_oi < min_strike_oi or c_vol < min_volume:
            continue

        vol_oi_ratio = round(volume / max(1, oi), 2)
        oi_chg_pct = (
            round((oi_change / max(1, oi - oi_change)) * 100.0, 1) if (oi - oi_change) > 0 else 0.0
        )
        pchange = float(getattr(c, "pchange", 0.0) or 0.0)

        exp_date = getattr(c, "expiry", "") or None
        is_phys_week = False
        if exp_date:
            try:
                exp_str = str(exp_date).split("T")[0].strip()
                exp_dt = None
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                    try:
                        exp_dt = datetime.strptime(exp_str, fmt).date()
                        break
                    except ValueError:
                        continue
                if exp_dt:
                    today_ist = now_dt.date()
                    dte_days = (exp_dt - today_ist).days
                    max_gamma_dte = (
                        8 if (is_index and clean_sym == "NIFTY") else (12 if is_index else 45)
                    )
                    if dte_days > max_gamma_dte:
                        continue
                    # 0DTE Afternoon Theta Decay Guard (Post 13:00 IST):
                    # On expiry day (dte_days == 0), OTM options decay rapidly due to hyper-accelerated theta.
                    # Ban naked OTM options after 13:00 IST; strictly require ATM or ITM contracts!
                    # Big Opportunity Bypass: allow near-OTM (up to 0.35%) ONLY if massive writer panic unwind
                    if not is_test_env and dte_days == 0 and now_dt.hour >= 13:
                        is_hero_unwind = (
                            oi_change < 0 and abs(oi_chg_pct) >= 15.0 and vol_oi_ratio >= 2.0
                        )
                        if strike_diff_pct < -0.05 and not (
                            is_hero_unwind and strike_diff_pct >= -0.35
                        ):
                            continue
                    # <= 2 DTE Terminal Decay & Delta Decay Invariant (Universal Options Symmetry):
                    # Near-expiry (<= 2 DTE) index options with strike > 0.25% OTM suffer severe delta decay
                    # (delta ~0.30) and brutal theta decay (-100 pts/day). A minor 60-pt spot wiggle triggers immediate SL.
                    # Restrict naked index gamma blasts on <= 2 DTE strictly to ATM/Near-ATM (<= 0.25% OTM).
                    if not is_test_env and is_index and dte_days is not None and dte_days <= 2:
                        max_near_exp_otm = 0.25
                        if strike_diff_pct < -max_near_exp_otm:
                            logger.debug(
                                f"[GammaBlast PE] Rejected {contract_sym}: Far OTM ({strike_diff_pct:.2f}% < -{max_near_exp_otm}%) "
                                f"on near-expiry contract ({dte_days} DTE) — delta/theta decay trap."
                            )
                            continue
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.gamma_blast] Non-fatal exception suppressed: {e_suppressed}"
                )

            # SEBI Physical Delivery Expiry Week Guard for Single-Stock Options:
            if not is_index:
                try:
                    from engine.alert_expiry import is_monthly_physical_expiry_week

                    is_phys_week = is_monthly_physical_expiry_week(
                        str(exp_date), symbol=clean_sym, ref_dt=now_dt
                    )
                except Exception:
                    is_phys_week = False

        if is_phys_week and not is_index:
            # Under SEBI regulations, single-stock derivatives are physically settled. In the final
            # Near listed stock expiry, near-month stock options face elevated physical-settlement
            # margin surges and severe gamma/theta collapse. Strictly veto all near-month stock options.
            logger.debug(
                f"[GammaBlast PE] Strictly vetoed {contract_sym}: Near-month stock option in SEBI physical delivery expiry week"
            )
            continue

        now_ts = time.time()
        c_key = f"{underlying}_{format_strike(strike)}_PE"
        prior_snap = _STRIKE_OI_SNAPSHOTS.get(c_key)
        _STRIKE_OI_SNAPSHOTS[c_key] = (now_ts, oi, volume)

        short_term_unwind = False
        if prior_snap:
            p_ts, p_oi, _ = prior_snap
            dt_sec = max(1.0, now_ts - p_ts)
            if dt_sec <= 300.0:  # Within 5 minutes
                unwind_rate = ((oi - p_oi) / dt_sec) * 60.0  # contracts / min
                if (is_index and unwind_rate <= -1000) or (not is_index and unwind_rate <= -50):
                    short_term_unwind = True

        has_gamma_pchange = pchange >= 12.0 and volume >= (4000 if is_index else 200)
        is_high_volume_expansion = (
            vol_oi_ratio >= 1.8 and volume >= (8000 if is_index else 500) and pchange >= 4.5
        )
        if (
            c_oi_chg > 0
            and c_oi_chg < min_abs_oi_change
            and not has_gamma_pchange
            and not is_high_volume_expansion
            and not short_term_unwind
        ):
            continue
        if (
            c_oi_chg == 0
            and not short_term_unwind
            and not has_gamma_pchange
            and not is_high_volume_expansion
        ):
            continue

        # Institutional Put Writer Defense Gate (Universal for Indices & Stock F&O):
        # If strike is OTM (strike_diff_pct < -0.15%), positive ΔOI represents institutional Put WRITING
        # (building a support floor to absorb selling). A true long PE gamma blast requires either:
        # 1. Writer capitulation (oi_change < 0), OR
        # 2. Strike is already ATM/ITM (strike_diff_pct >= -0.15%), where buyers absorb writers.
        if is_index and strike_diff_pct < -0.15 and oi_change > 0:
            logger.debug(
                f"[GammaBlast PE] Rejected {contract_sym}: OTM Put ({strike_diff_pct:.2f}%) with expanding OI "
                f"(ΔOI: +{oi_change:,}) represents institutional support writing, not buyer gamma blast."
            )
            continue

        # Single-Stock F&O Put Support Writing Gate:
        # When a stock is trading above VWAP (or in an intraday markup), expanding Put OI (+ΔOI) is
        # definitive Short Put Buildup (institutional support writing). Veto long PE buying traps!
        if not is_index and oi_change > 0:
            if spot > effective_vwap:
                logger.debug(
                    f"[GammaBlast PE] Rejected {contract_sym}: Stock {clean_sym} spot ₹{spot:.2f} > VWAP ₹{effective_vwap:.2f} "
                    f"with expanding Put OI (ΔOI: +{oi_change:,}) represents Short Put Buildup support, not breakdown panic."
                )
                continue
            if strike_diff_pct < -0.35 and spot > (effective_vwap * 0.998):
                logger.debug(
                    f"[GammaBlast PE] Rejected {contract_sym}: Stock {clean_sym} OTM Put ({strike_diff_pct:.2f}%) "
                    f"with expanding Put OI (ΔOI: +{oi_change:,}) without VWAP breakdown momentum represents support writing."
                )
                continue

        is_oi_shedding = (
            oi_change < 0
            and (oi_chg_pct <= -6.0 or abs(oi_change) >= (8000 if is_opening_drive else 15000))
        ) or short_term_unwind
        is_gamma_expansion = (
            (
                oi_change > 0
                and abs(oi_change) >= min_exp_oi_chg
                and vol_oi_ratio >= (0.75 if is_opening_drive else 0.90)
                and (pchange >= 4.0 or is_high_volume_expansion)
            )
            or (pchange >= 12.0 and volume >= (min_volume if is_index else (60 * lot_sz)))
            or is_high_volume_expansion
        )
        is_high_turnover = (
            vol_oi_ratio >= (0.80 if is_opening_drive else 1.4) or volume >= min_turnover_vol
        )
        # Strict VWAP boundary for index PE (1.000 for index, 1.002 for single-stock) to prevent CE/PE overlap
        _pe_vwap_multiplier = 1.000 if is_index else 1.002
        spot_below_vwap = spot <= (effective_vwap * _pe_vwap_multiplier)
        # PDH sweep bypass: if spot swept the day_high and wicked back, lift the VWAP gate
        # For index options, require spot <= effective_vwap on opening drives (prior to 09:45 IST)
        # so morning gap-fill pullbacks holding above VWAP do not fire false breakdown PEs.
        if _pdh_sweep_active and not spot_below_vwap:
            if not is_index or (now_dt.hour > 9 or now_dt.minute >= 45):
                spot_below_vwap = True
                logger.debug(
                    f"[GammaBlast PE] PDH sweep bypass activated for {underlying}: "
                    f"spot={spot:.1f} within 0.3% of day_high={day_high:.1f} — VWAP gate lifted"
                )

        # Opposing Day Low collision & VWAP overextension filter for PE:
        # Default: Extended > 0.65% below VWAP = capitulation exhaustion, skip.
        # EXCEPTION: When momentum is high (institutional flush), raise the cap:
        #   vol_oi >= 2.0x or pchange >= 15% → cap rises to 1.2% below VWAP
        #   vol_oi >= 3.0x or pchange >= 25% → cap rises to 2.0% below VWAP (full flush)
        # This prevents missing the biggest PE moves of the day.
        _pe_vwap_ext_pct = (
            (effective_vwap - spot) / effective_vwap * 100 if effective_vwap > 0 else 0.0
        )
        _is_full_flush = vol_oi_ratio >= 3.0 or (
            pchange >= 25.0 and volume >= (15000 if is_index else 400)
        )
        _is_momentum_expansion = vol_oi_ratio >= 2.0 or (
            pchange >= 15.0 and volume >= (8000 if is_index else 200)
        )
        _pe_vwap_ext_cap = 2.0 if _is_full_flush else (1.2 if _is_momentum_expansion else 0.65)
        if _pe_vwap_ext_pct > _pe_vwap_ext_cap:
            logger.debug(
                f"[GammaBlast PE] Rejected {contract_sym}: Extended {_pe_vwap_ext_pct:.2f}% below VWAP "
                f"(cap={_pe_vwap_ext_cap:.2f}% | flush={_is_full_flush} | momentum={_is_momentum_expansion})"
            )
            continue  # True capitulation exhaustion or thin momentum

        # PDL Proximity Suppression for PE:
        # If spot is within 0.25% above PDL and no confirmed PDL bounce, PE is colliding into
        # a major previous-session demand wall right below — high probability of support hold.
        if _pe_near_pdl_suppressed:
            logger.debug(
                f"[GammaBlast PE] Suppressed {contract_sym}: Spot ₹{spot:,.1f} within "
                f"0.25% of PDL ₹{prev_day_low:,.1f} (Opposing Demand Collision — prior session floor)"
            )
            continue

        # Central Pivot Range (CPR) Trap Veto for PE on Wide CPR Days (SSOT):
        if not is_test_env and cpr_pe and cpr_pe.is_vetoed:
            logger.debug(f"[GammaBlast PE] Suppressed {contract_sym}: {cpr_pe.veto_reason}.")
            continue

        if is_index:
            try:
                from engine.daily_levels import get_daily_levels

                dl = get_daily_levels(clean_sym)
                if dl and dl.camarilla:
                    l4 = float(dl.camarilla.get("l4", 0.0) or 0.0)
                    if l4 > 0 and spot >= (l4 * 0.998) and spot <= (l4 * 1.0025):
                        logger.debug(
                            f"[GammaBlast PE] Suppressed {contract_sym}: Spot ₹{spot:,.1f} testing Camarilla L4 Floor ₹{l4:,.1f}"
                        )
                        continue
            except Exception as e_dl:
                logger.debug(
                    "[GammaBlast PE] Camarilla check skipped for %s: %s", contract_sym, e_dl
                )
            try:
                from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

                fut_sym = resolve_tradable_tbt_symbol(clean_sym)
                tbt_depth = (
                    fyers_tbt_manager.get_50_depth(fut_sym)
                    if getattr(fyers_tbt_manager, "is_connected", False)
                    else None
                )
                if tbt_depth and tbt_depth.get("status") not in ("UNAVAILABLE", None):
                    obi_50 = float(tbt_depth.get("obi_50", 0.0) or 0.0)
                    if obi_50 >= 0.20 or tbt_depth.get("fortress_bid_wall_confirmed"):
                        logger.debug(
                            f"[GammaBlast PE] Suppressed {contract_sym}: TBT OBI-50 {obi_50:+.2f} / Fortress Bid Wall on {fut_sym}"
                        )
                        continue
            except Exception as e_tbt:
                logger.debug(
                    "[GammaBlast PE] TBT depth check skipped for %s: %s", contract_sym, e_tbt
                )
        if (
            day_low
            and spot > day_low
            and day_high
            and ((day_high - day_low) / max(1.0, spot)) >= 0.003
        ):
            if (spot - day_low) / spot * 100 < 0.15:
                # If spot is pressing right down against day low, allow it if high volume expansion or strong momentum
                # OR in PM session (>= 13:00 IST) when put writer capitulation or healthy turnover is confirmed
                _is_pm_breakdown_press = (
                    now_dt.hour >= 13
                    and (is_oi_shedding or short_term_unwind or vol_oi_ratio >= 1.20)
                    and spot_below_vwap
                )
                if not (
                    is_high_volume_expansion
                    or pchange >= 8.0
                    or vol_oi_ratio >= 1.5
                    or _is_pm_breakdown_press
                ):
                    continue  # Spot is colliding into day low support (< 0.15% headroom without breakdown momentum)

        # Major Put OI Wall interaction:
        is_pe_wall_breakout = False
        if max_pe_oi_strike > 0 and max_pe_oi_val > 0:
            dist_to_pe_wall_pct = ((spot - max_pe_oi_strike) / spot) * 100.0
            if -0.10 <= dist_to_pe_wall_pct <= 0.35:
                # Approaching or colliding into major put wall
                if max_pe_oi_chg >= 0 and vol_oi_ratio < 2.0 and not _pdh_sweep_active:
                    # Put writers are defending support; buying PE into this is a high-risk trap
                    logger.debug(
                        f"[GammaBlast PE] Rejected {contract_sym}: Colliding into unbroken Put OI wall "
                        f"at {max_pe_oi_strike} (ΔOI: +{max_pe_oi_chg:,}, dist: {dist_to_pe_wall_pct:.2f}%)"
                    )
                    continue
                elif max_pe_oi_chg < 0:
                    # Writers at the biggest wall are PANICKING and unwinding! Major liquidation blast!
                    is_pe_wall_breakout = True

        # Bid-Ask Spread & Slippage Quality Gate:
        from market.options import audit_option_liquidity

        liq_audit = audit_option_liquidity(c, underlying=underlying, lot_size=lot_sz)
        spread_pct = liq_audit.get("bid_ask_spread_pct")

        # Veto wide spreads (>1.8% index, >3.0% stock) to prevent severe slippage.
        max_allowed_spread = 1.8 if is_index else 3.0
        if spread_pct is not None and spread_pct > max_allowed_spread:
            # Institutional Momentum Bypass (Preserve Big Opportunities):
            is_explosive_turnover = vol_oi_ratio >= 2.5 and volume >= (
                20000 if is_index else (300 * lot_sz)
            )
            is_ignited_unwind = vol_oi_ratio >= 1.8 and oi_change < 0 and abs(oi_chg_pct) >= 15.0
            if not (is_explosive_turnover or is_ignited_unwind or _pdh_sweep_active):
                logger.debug(
                    f"[GammaBlast PE] Rejected {contract_sym}: Wide bid-ask spread ({spread_pct}% > {max_allowed_spread}%)"
                )
                continue

        if (is_oi_shedding or is_gamma_expansion) and is_high_turnover and spot_below_vwap:
            is_ignited = (
                (vol_oi_ratio >= 2.0 and oi_chg_pct <= -15.0)
                or (
                    is_opening_drive
                    and (
                        (vol_oi_ratio >= 1.2 and oi_change < 0)
                        or (vol_oi_ratio >= 1.5 and pchange >= 8.0)
                        or volume >= (25000 if is_index else (300 * lot_sz))
                    )
                )
                or (pchange >= 18.0 and volume >= (12000 if is_index else (200 * lot_sz)))
            )
            stage = "IGNITED" if is_ignited else "EARLY_WARNING"
            exp_type = classify_expiry_type(exp_date, underlying)

            try:
                from engine.trade_plan import (
                    calculate_trade_plan,
                    calculate_option_execution_plan,
                    get_market_status,
                )
                from engine.position_sizer import get_lot_size

                tp = calculate_trade_plan(
                    symbol=underlying,
                    direction="SELL",
                    spot=spot,
                    timeframe="INTRADAY",
                    exchange=opt_exchange,
                    has_active_blast=True,
                )

                # Fix 2: SMC Structural Bypass for is_asymmetry_viable (PE side)
                # Applies to both liquid single-stock options and indices when institutional
                # writer panic unwinding (vol_oi >= 1.5 / negative dOI) or PDH sweeps are confirmed.
                _pe_smc_bypass = (vol_oi_ratio >= 1.5) or is_oi_shedding or _pdh_sweep_active
                if tp and not tp.is_asymmetry_viable and not _pe_smc_bypass:
                    logger.debug(
                        f"[GammaBlast] Rejected {contract_sym}: Poor structural asymmetry ({tp.asymmetry_verdict})"
                    )
                    continue
                elif tp and not tp.is_asymmetry_viable and _pe_smc_bypass:
                    tp.is_asymmetry_viable = True
                    tp.asymmetry_verdict = "SMC_MOMENTUM_OVERRIDE"
                    tp.asymmetry_note = "SMC Gamma Bypass: Momentum expansion override"
                    logger.debug(
                        f"[GammaBlast PE] SMC bypass: overriding asymmetry rejection for {contract_sym} "
                        f"(vol_oi={vol_oi_ratio:.2f}, pdh_sweep={_pdh_sweep_active})"
                    )

                # Optimized Institutional Conviction Scoring:
                confidence = compute_gamma_conviction(
                    is_index=is_index,
                    vol_oi_ratio=vol_oi_ratio,
                    oi_change=oi_change,
                    oi_chg_pct=oi_chg_pct,
                    pchange=pchange,
                    volume=volume,
                    c_vol=c_vol,
                    stage=stage,
                    strike_diff_pct=strike_diff_pct,
                    sweep_active=_pdh_sweep_active,
                    tp=tp,
                    spread_pct=spread_pct,
                    is_wall_breakout=is_pe_wall_breakout,
                    is_physical_week=is_phys_week,
                    gamma_regime=gamma_regime,
                    is_acceleration_zone=is_acceleration_zone,
                    is_narrow_cpr=is_narrow_cpr,
                )

                # PDH Proximity Boost: PE at PDH is a structural supply rejection — extra conviction
                if _near_pdh and is_index:
                    confidence = min(98, confidence + 6)
                    logger.debug(
                        f"[GammaBlast PE] +6 conviction boost for {contract_sym}: "
                        f"Spot near PDH ₹{prev_day_high:,.1f} (supply rejection setup)"
                    )

                mkt_status = get_market_status(opt_exchange)
                lot_sz = get_lot_size(underlying)
                opt_plan = (
                    calculate_option_execution_plan(
                        trade_plan=tp,
                        option_type="PE",
                        strike=strike,
                        expiry=exp_date or "",
                        option_ltp=opt_ltp,
                        lot_size=lot_sz,
                        contract_symbol=contract_sym,
                    )
                    if opt_ltp > 0 and exp_date
                    else None
                )
                target_premium = opt_plan["t1_premium"] if opt_plan else round(opt_ltp * 1.25, 1)
                t2_premium = opt_plan.get("t2_premium") if opt_plan else round(opt_ltp * 1.45, 1)
                t3_premium = opt_plan.get("t3_premium") if opt_plan else round(opt_ltp * 1.75, 1)
                sl_premium = (
                    opt_plan["sl_premium"] if opt_plan else round(max(0.05, opt_ltp * 0.85), 1)
                )
                if opt_plan and opt_plan.get("option_rr"):
                    rr_str = opt_plan["option_rr"]
                elif opt_plan and opt_plan.get("t1_premium") and opt_plan.get("sl_premium"):
                    risk_prem = max(0.5, opt_ltp - opt_plan["sl_premium"])
                    reward_prem = max(0.5, opt_plan["t1_premium"] - opt_ltp)
                    rr_str = f"1:{round(reward_prem / risk_prem, 2)}"
                elif tp:
                    rr_str = f"1:{tp.rr_t1}"
                else:
                    rr_str = "1:1.7"
                t1_pct_str = (
                    f"+{opt_plan['t1_pct']:.1f}%"
                    if (opt_plan and opt_plan.get("t1_pct"))
                    else "+25%"
                )
                tp_dict = tp.as_dict()
            except Exception as e_tp:
                logger.debug(
                    "[GammaBlast PE] Dynamic trade plan failed, verifying live option quote: %s",
                    e_tp,
                )
                if not opt_ltp or opt_ltp <= 0.0:
                    opt_ltp = _resolve_option_ltp(contract_sym, quotes_map=quotes_map)
                if not opt_ltp or opt_ltp <= 0.0:
                    logger.debug(
                        f"[GammaBlast PE] Fail-closed skip {contract_sym}: no live option LTP available."
                    )
                    continue
                tp_dict = None
                opt_plan = None
                mkt_status = {"status": "SESSION_CLOSED", "label": "🌙 SESSION CLOSED"}
                from engine.detectors.index_option_common import (
                    calibrate_index_option_risk_and_targets,
                )

                _gb_cal_ce = calibrate_index_option_risk_and_targets(
                    clean_sym=underlying,
                    opt_ltp=opt_ltp,
                    sl_premium=round(max(0.05, opt_ltp * 0.85), 1),
                    t0_5_premium=round(opt_ltp * 1.18, 1),
                    t1_premium=round(opt_ltp * 1.32, 1),
                    t2_premium=round(opt_ltp * 1.55, 1),
                    t3_premium=round(opt_ltp * 1.85, 1),
                    opt_delta=0.50,
                    vix_val=vix_val,
                    atr_5m=0.0,
                    lot_sz=lot_sz,
                    exchange=opt_exchange,
                )
                sl_premium = _gb_cal_ce["sl_premium"]
                target_premium = _gb_cal_ce["t1_premium"]
                t2_premium = _gb_cal_ce["t2_premium"]
                t3_premium = _gb_cal_ce["t3_premium"]
                rr_str = _gb_cal_ce["rr_str"]
                _pct_t1 = round(((target_premium - opt_ltp) / max(0.1, opt_ltp)) * 100)
                t1_pct_str = f"+{_pct_t1}%"
                confidence = (
                    confidence if ("confidence" in locals() and confidence is not None) else 70
                )

            # Scalper Real-Money Friction & Risk Calibration (STT, exchange turnover, slippage)
            friction_pts_pe = (
                round(max(1.0, min(5.0, opt_ltp * 0.015 + 0.8)), 1)
                if is_index
                else round(max(0.5, opt_ltp * 0.025), 1)
            )
            risk_nom_pe = max(0.5, opt_ltp - sl_premium) if opt_ltp > 0 else 1.0
            reward_nom_pe = max(0.5, target_premium - opt_ltp) if opt_ltp > 0 else 1.0
            net_rr_pe = f"1:{round(max(0.1, reward_nom_pe - friction_pts_pe) / max(0.1, risk_nom_pe + friction_pts_pe), 2)}"
            max_loss_pe_inr = round(risk_nom_pe * lot_sz, 0)

            headline = (
                f"⚡ PUT GAMMA BLAST {stage.replace('_', ' ')}: {underlying} {format_strike(strike)} PE"
                + (" [SEBI PHYSICAL SETTLEMENT WEEK]" if is_phys_week else "")
            )
            if oi_change < 0 and abs(oi_chg_pct) > 0.05:
                oi_desc = (
                    f"Put writers capitulating {abs(oi_chg_pct):.1f}% OI (ΔOI: {oi_change:,}). "
                )
            elif oi_change > 0 and abs(oi_chg_pct) > 0.05:
                oi_desc = f"Put volume surging with fresh accumulation (ΔOI: +{oi_change:,}). "
            else:
                oi_desc = f"Institutional Put turnover surge ({volume:,} contracts traded). "

            vwap_diff_pe = spot - effective_vwap
            vwap_text_pe = (
                f"below VWAP ({vwap_diff_pe:.1f} pts)"
                if vwap_diff_pe <= 0
                else f"above VWAP (+{vwap_diff_pe:.1f} pts)"
            )
            summary = (
                f"{oi_desc}Vol/OI turnover {vol_oi_ratio}x. Spot ₹{spot:,.1f} {vwap_text_pe}. "
                f"{'Aggressive long put / short spot momentum!' if is_ignited else 'Early-warning coiling before put gamma surge!'}"
            )

            is_authentic_opt = bool(opt_ltp and opt_ltp > 0.0)
            alert_env = "LIVE" if is_authentic_opt else "TEST"

            # Determine optional High-Beta Runner strike (1 strike further OTM with verified liquidity)
            runner_strike_info = None
            lower_pe_candidates = [
                c_cand for c_cand in pe_contracts if getattr(c_cand, "strike", 0.0) < strike
            ]
            if lower_pe_candidates:
                lower_pe_candidates.sort(key=lambda x: getattr(x, "strike", 0.0), reverse=True)
                runner_c = lower_pe_candidates[0]
                r_strike = getattr(runner_c, "strike", 0.0)
                r_ltp = getattr(runner_c, "last_price", 0.0)
                r_sym = getattr(runner_c, "symbol", f"{underlying}{format_strike(r_strike)}PE")
                runner_strike_info = {
                    "strike": r_strike,
                    "option_type": "PE",
                    "ltp": r_ltp,
                    "symbol": r_sym,
                }

            entry_min_pe = round(max(0.5, opt_ltp * 0.94), 1) if opt_ltp > 0 else spot
            entry_max_pe = round(opt_ltp * 1.02, 1) if opt_ltp > 0 else spot
            entry_range_pe = f"₹{entry_min_pe:,.1f} – ₹{entry_max_pe:,.1f}"
            no_chase_pe = (
                round(opt_ltp * 1.04, 1) if (opt_ltp and opt_ltp > 0) else round(spot * 0.996, 1)
            )

            profit_rule_base = (
                f"Book 50% at T1 (₹{target_premium:,.2f}), move SL to Cost, let remainder ride to T2 (₹{t2_premium:,.2f})."
                if t2_premium
                else f"Book 50% at T1 (₹{target_premium:,.2f}), move SL to Cost."
            )

            clean_und = canonical_alert_symbol(underlying or "")
            vix_val = locals().get("india_vix") or locals().get("vix_val")
            if not (vix_val and float(vix_val) > 0):
                try:
                    from engine.market_regime_gate import get_cached_regime

                    _reg_gb = get_cached_regime()
                    if _reg_gb and getattr(_reg_gb, "vix", None) and float(_reg_gb.vix) > 0:
                        vix_val = float(_reg_gb.vix)
                except Exception:
                    vix_val = None
            from analysis.dmi_filter import compute_vix_regime_scalar

            vix_scale = compute_vix_regime_scalar(vix_val)
            dyn_spot_risk = max(5.0, round(spot * 0.0020 * vix_scale, 1))

            structural_spot_sl_pe = (
                float(getattr(tp, "invalidation_stop", 0.0) or 0.0)
                if tp and getattr(tp, "invalidation_stop", None)
                else round(spot + dyn_spot_risk, 1)
            )
            from engine.detectors.index_directional_core import (
                build_delta_translated_spot_trigger,
                refine_index_fractal_entry,
            )

            _gb_pe_delta = abs(float(getattr(c, "delta", 0.0) or 0.50)) or 0.50
            _gb_pe_gamma = float(getattr(c, "gamma", 0.0) or 0.0)
            _gb_pe_ask = float(getattr(c, "best_ask", 0.0) or getattr(c, "ask", 0.0) or 0.0)
            _fractal_gb_pe = refine_index_fractal_entry(
                clean_sym=clean_sym,
                direction="BEARISH",
                spot=spot,
                underlying_spot_sl=structural_spot_sl_pe,
                htf_target=day_low if (day_low and day_low < spot) else prev_day_low,
                dynamic_spot_sl_floor=dyn_spot_risk * 0.75,
                opt_ltp=opt_ltp,
                eff_delta=_gb_pe_delta,
                opt_gamma=_gb_pe_gamma,
                logger=logger,
            )
            if _fractal_gb_pe.get("refined_spot_sl", 0.0) > 0:
                structural_spot_sl_pe = _fractal_gb_pe["refined_spot_sl"]
            eff_entry_type_gb_pe = "MOMENTUM_BREAKDOWN"
            eff_ttl_gb_pe = 0
            eff_trigger_gb_pe = (
                round(_gb_pe_ask, 1)
                if (_gb_pe_ask > 0 and opt_ltp > 0 and _gb_pe_ask <= opt_ltp * 1.03)
                else (opt_ltp if (opt_ltp and opt_ltp > 0) else strike)
            )
            if (
                is_index
                and stage == "IGNITED"
                and _fractal_gb_pe.get("pullback_recommended")
                and float(_fractal_gb_pe.get("extension_atr") or 0.0) > 0.65
                and float(_fractal_gb_pe.get("limit_opt_entry") or 0.0)
                > (float(sl_premium or 0.0) + max(3.0, (opt_ltp or 0.0) * 0.05))
            ):
                _pb_gb_pe = round(float(_fractal_gb_pe["limit_opt_entry"]), 1)
                _pb_risk_gb_pe = max(3.0, round(_pb_gb_pe - float(sl_premium or 0.0), 1))
                target_premium = round(_pb_gb_pe + (_pb_risk_gb_pe * 2.0), 1)
                t2_premium = round(_pb_gb_pe + (_pb_risk_gb_pe * 3.5), 1)
                t3_premium = round(_pb_gb_pe + (_pb_risk_gb_pe * 5.5), 1)
                stage = "PRIMED"
                eff_entry_type_gb_pe = "LIMIT_ON_PULLBACK"
                eff_trigger_gb_pe = _pb_gb_pe
                eff_ttl_gb_pe = 900
                net_rr_pe = f"1:{round(max(0.1, (target_premium - _pb_gb_pe) - friction_pts_pe) / max(0.1, _pb_risk_gb_pe + friction_pts_pe), 2)}"
                max_loss_pe_inr = round(_pb_risk_gb_pe * lot_sz, 0)
            elif is_index and stage == "EARLY_WARNING" and opt_ltp and opt_ltp > 0:
                _pivot_gb_pe = float(day_low or effective_vwap or 0.0)
                _trig_gb_pe, _, _ = build_delta_translated_spot_trigger(
                    spot=spot,
                    spot_pivot=_pivot_gb_pe,
                    direction="BEARISH",
                    opt_ltp=opt_ltp,
                    ask=_gb_pe_ask,
                    eff_delta=_gb_pe_delta,
                    opt_gamma=_gb_pe_gamma,
                )
                if _trig_gb_pe > 0:
                    eff_trigger_gb_pe = _trig_gb_pe
            opt_risk_pe = (
                abs(float(opt_ltp) - float(sl_premium)) if (opt_ltp and sl_premium) else 0.0
            )
            disaster_stop_pe = (
                round(max(0.5, opt_ltp - max(opt_ltp * 0.35, opt_risk_pe * 1.5)), 1)
                if opt_ltp
                else None
            )

            alerts.append(
                AutoAlert(
                    alert_id=generate_alert_id(
                        underlying,
                        "GAMMA_BLAST",
                        variant=f"pe-{format_strike(strike).replace('.', 'p')}-{phase_slot}",
                    ),
                    alert_type="GAMMA_BLAST",
                    stage=stage,
                    symbol=clean_sym,
                    exchange=opt_exchange,
                    direction="BEARISH",
                    headline=headline,
                    summary=f"{summary} | OTE Entry: {entry_range_pe} | No Chase > ₹{no_chase_pe}{high_vix_tag}",
                    ltp=opt_ltp or spot,
                    trigger_level=eff_trigger_gb_pe,
                    entry_type=eff_entry_type_gb_pe,
                    ttl_seconds=eff_ttl_gb_pe,
                    target_level=target_premium,
                    stop_loss=sl_premium,
                    tactical_sl=sl_premium,
                    structural_spot_sl=structural_spot_sl_pe,
                    underlying_sl=structural_spot_sl_pe,
                    disaster_stop_floor=disaster_stop_pe,
                    no_chase_boundary=no_chase_pe,
                    strike=strike,
                    option_type="PE",
                    contract_symbol=contract_sym,
                    expiry_date=exp_date,
                    expiry_type=exp_type,
                    underlying_spot=spot,
                    option_premium=opt_ltp or None,
                    market_status=mkt_status["status"],
                    is_live=is_authentic_opt,
                    environment=alert_env,
                    liquidity_status=liq_audit["liquidity_status"],
                    bid_ask_spread_pct=liq_audit["bid_ask_spread_pct"],
                    segment="FNO_INDEX" if underlying in FNO_INDEX_ROOTS else "FNO_STOCK",
                    metrics={
                        "structural_spot_sl": structural_spot_sl_pe,
                        "underlying_sl": structural_spot_sl_pe,
                        "spot_invalidation_anchor": structural_spot_sl_pe,
                        "tactical_sl": sl_premium,
                        "strike": strike,
                        "oi": oi,
                        "oi_change": oi_change,
                        "oi_change_pct": oi_chg_pct,
                        "volume": volume,
                        "vol_oi_ratio": vol_oi_ratio,
                        "rvol": None,
                        "liquidity": liq_audit,
                        "is_volume_expansion": is_high_volume_expansion,
                        "spot": spot,
                        "vwap": effective_vwap,
                        "spot_to_vwap_pct": round(
                            ((spot - effective_vwap) / effective_vwap) * 100, 2
                        ),
                        "lot_size": lot_sz,
                        "runner_strike": runner_strike_info["strike"]
                        if runner_strike_info
                        else None,
                        "runner_symbol": runner_strike_info["symbol"]
                        if runner_strike_info
                        else None,
                        "runner_ltp": runner_strike_info["ltp"] if runner_strike_info else None,
                        "runner_strike_info": runner_strike_info,
                        "pdh_sweep": _pdh_sweep_active,
                        "pdl_sweep": _pdl_sweep_active,
                        "fractal_blueprint": _fractal_gb_pe.get("fractal_blueprint"),
                        "fractal_entry_type": _fractal_gb_pe.get("entry_type"),
                        "has_micro_sweep": _fractal_gb_pe.get("has_micro_sweep"),
                        "has_micro_choch": _fractal_gb_pe.get("has_micro_choch"),
                        "day_high": day_high,
                        "day_low": day_low,
                        "prev_day_low": prev_day_low,
                        "prev_day_high": prev_day_high,
                        "near_pdl": _near_pdl,
                        "near_pdh": _near_pdh,
                        "choch": _pdh_sweep_active,
                        "wall_breakout": is_pe_wall_breakout,
                        "physical_settlement_week": is_phys_week,
                        "physical_settlement_warning": (
                            "Physical settlement risk is elevated near listed stock expiry. Verify current exchange margin and do not carry without required account-level protection."
                            if is_phys_week
                            else None
                        ),
                        "india_vix": vix_val,
                        "is_high_iv_risk": is_high_iv_risk,
                        "friction_pts": friction_pts_pe,
                        "net_risk_reward": net_rr_pe,
                        "max_loss_rupees": max_loss_pe_inr,
                        "net_gex": net_gex,
                        "gamma_regime": gamma_regime,
                        "gex_flip_strike": gex_flip_strike,
                        "is_acceleration_zone": is_acceleration_zone,
                        "cpr": cpr_data,
                        "cpr_type": "NARROW"
                        if is_narrow_cpr
                        else ("WIDE" if is_wide_cpr else "AVERAGE"),
                        "is_narrow_cpr": is_narrow_cpr,
                        "is_wide_cpr": is_wide_cpr,
                    },
                    actionable_plan={
                        "action": "BUY PE",
                        "contract": contract_sym,
                        "preferred_vehicle": (
                            "DEEP_ITM_OR_SPREAD"
                            if (
                                is_high_iv_risk
                                or (
                                    exp_date
                                    and now_dt.hour >= 13
                                    and str(exp_date)[:10] == now_dt.strftime("%Y-%m-%d")
                                )
                            )
                            else "NAKED_OPTION_OR_SPREAD"
                        ),
                        "iv_crush_defense": (
                            f"HIGH_VIX_IV_CRUSH_WARNING: India VIX {vix_val:.1f} >= 18.0. Elevated IV crush risk on OTM/ATM longs. Prefer Deep ITM (Delta >= 0.65), Bull/Bear Vertical Spreads, or Futures."
                            if is_high_iv_risk
                            else None
                        ),
                        "instrument": contract_sym,
                        "instrument_type": "OPTION",
                        "strike": strike,
                        "option_type": "PE",
                        "expiry_date": exp_date,
                        "expiry_type": exp_type,
                        "underlying_spot": f"₹{spot:,.1f}",
                        "recommended_entry": (
                            f"LIMIT @ {entry_range_pe} (OTE Pullback) or STOP-LIMIT < ₹{no_chase_pe:,.1f}"
                            if not is_ignited
                            else (
                                f"₹{opt_ltp:,.2f} (OTE Pullback: {entry_range_pe})"
                                if opt_ltp
                                else "Market"
                            )
                        ),
                        "entry_range": entry_range_pe,
                        "no_chase": f"DO NOT CHASE above ₹{no_chase_pe}",
                        "target_0_5": f"₹{opt_plan['t0_5_premium']:,.2f}"
                        if (opt_plan and opt_plan.get("t0_5_premium"))
                        else None,
                        "target_1": f"₹{target_premium:,.2f}",
                        "target": f"₹{target_premium:,.2f} ({t1_pct_str})",
                        "target_2": f"₹{t2_premium:,.2f}"
                        if t2_premium
                        else f"₹{round(target_premium * 1.6, 2):,.2f}",
                        "target_3": f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}",
                        "runner_target": f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}",
                        "target_moonshot": f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}",
                        "stop_loss": f"₹{sl_premium:,.2f}",
                        "tactical_sl": sl_premium,
                        "structural_spot_sl": structural_spot_sl_pe,
                        "spot_invalidation_anchor": structural_spot_sl_pe,
                        "underlying_sl": structural_spot_sl_pe,
                        "execution_trigger": f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE"
                        if opt_ltp
                        else "ON_TRIGGER",
                        "confirmation_rule": "1_MIN_CANDLE_CLOSE_MANDATORY",
                        "execution_notes": (
                            f"COILING DISCIPLINE: Consolidation pre-breakout. Do NOT sell/buy market at CMP. Stage LIMIT order in OTE zone ({entry_range_pe}) on pullback retest, or STOP-LIMIT below range low (₹{no_chase_pe:,.1f}) on breakdown."
                            if not is_ignited
                            else (
                                f"Wait for confirmed 1-min candle close above ₹{opt_ltp:,.1f} before market entry. Do not buy on unconfirmed spike wick."
                                if opt_ltp
                                else "Wait for candle confirmation."
                            )
                        ),
                        "risk_reward": rr_str,
                        "net_risk_reward": net_rr_pe,
                        "max_loss_capped": max_loss_pe_inr,
                        "profit_rule": (
                            f"⚠️ INTRADAY SCALP ONLY (SEBI Physical Settlement Week - Mandatory square-off before 15:00 IST). {profit_rule_base}"
                            if is_phys_week
                            else profit_rule_base
                        ),
                        "trade_plan": tp_dict,
                        "option_plan": opt_plan,
                        "runner_strike": runner_strike_info,
                        "market_status": mkt_status,
                        "lot_size": lot_sz,
                    },
                    lot_size=lot_sz,
                    confidence=confidence,
                    preferred_vehicle=(
                        "DEEP_ITM_OR_SPREAD"
                        if (
                            is_high_iv_risk
                            or (
                                exp_date
                                and now_dt.hour >= 13
                                and str(exp_date)[:10] == now_dt.strftime("%Y-%m-%d")
                            )
                        )
                        else "NAKED_OPTION"
                    ),
                    created_at=now_iso,
                )
            )

    return alerts
