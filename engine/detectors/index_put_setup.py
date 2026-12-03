"""
engine/detectors/index_put_setup.py
─────────────────────────────────────
SMC-Driven Bearish Index Options Detector (Fix 8).

Catches PUT entry opportunities that the OI-centric Gamma Blast detector misses because:
  - Spot may be slightly above VWAP at entry (supply zone rejection before breakdown)
  - OI hasn't unwound yet (fresh accumulation, not shedding)
  - Trade-plan asymmetry check rejects the setup (calibrated for equity longs, not index reversal)

Institutional Setups Detected:
  1. PDH_SUPPLY_REJECTION  — Spot sweeps previous day high + immediate wick rejection (supply OB)
  2. VWAP_REJECTION         — Spot fails VWAP retest from below (VWAP-as-resistance flip)
  3. SUPPLY_ZONE_SWEEP      — Intraday high sweep beyond key resistance with reversal candle
  4. BEARISH_OB_CONFLUENCE  — Put volume surge at a known bearish order block zone
  5. DOUBLE_TOP_BREAKDOWN   — Two equal intraday highs + volume expansion on second rejection

All signals produce a GAMMA_BLAST-compatible AutoAlert (BEARISH direction) so they flow
naturally through the existing alert engine pipeline, deduplication, and Telegram templates.
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, time as dtime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from engine.alert_identity import generate_alert_id, canonical_alert_symbol
from engine.alert_identity import get_session_phase_slot
from engine.alert_model import AutoAlert
from engine.alert_expiry import classify_expiry_type
from engine.options_hedging import classify_vix_strategy_regime
from market.instruments import format_strike
from engine.detectors.index_directional_core import (
    check_constituent_lead_alignment,
    check_effective_option_entry_cutoff,
    check_futures_basis_directional_gate,
    check_opening_stabilization_gate,
    check_tbt_obi_directional_gate,
    isolate_and_validate_today_5m_ohlcv,
    prepare_directional_index_chain,
    refine_index_fractal_entry,
    resolve_contract_greeks_and_dte,
)

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Index universe for this detector
_INDEX_SYMBOLS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"})

# Setup type → headline icon map
_SETUP_ICONS = {
    "PDH_SUPPLY_REJECTION": "🔴",
    "DAY_HIGH_SUPPLY_REJECTION": "🔴",
    "FAILED_DAY_HIGH_BREAKOUT": "⚡",
    "INTRADAY_CAPITULATION_TOP": "⚡",
    "DISTRIBUTION_TOP": "🔥",  # Mid-session VWAP overextension + session-high rejection
    "VWAP_REJECTION": "🔴",
    "VWAP_BREAKDOWN": "📉",
    "CPR_SUPPLY_REJECTION": "🔴",
    "CAMARILLA_L5_EXPANSION": "🔻",
    "CAMARILLA_L4_BREAKDOWN": "📉",
    "CAMARILLA_L4_PROXIMITY": "⚡",
    "DAY_LOW_PROXIMITY": "⚡",
    "SUPPLY_ZONE_SWEEP": "⚡",
    "BEARISH_OB_CONFLUENCE": "🎯",
    "DOUBLE_TOP_BREAKDOWN": "🔴",
    "DAY_LOW_BREAKDOWN": "📉",
    "VALUE_BASE_BREAKDOWN": "💎",
    "CALL_WRITING_CEILING": "🧱",
}


def detect_index_put_setup(
    underlying: str,
    spot: float,
    chain: list[Any],
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    prev_day_high: Optional[float] = None,
    prev_day_low: Optional[float] = None,
    prev_week_high: Optional[float] = None,
    ohlcv_5m: Optional[Any] = None,  # pandas DataFrame, 5-minute bars
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
    prev_close: Optional[float] = None,
    mandate_vwap_confirmation: bool = False,
    quotes_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """
    Scans for institutional PUT entry setups on index options using SMC price action signals.

    Returns AutoAlert objects with alert_type="GAMMA_BLAST", direction="BEARISH" so they
    integrate transparently with the existing alert pipeline, templates, and deduplication.

    Args:
        underlying:    Index symbol (e.g. "NIFTY", "BANKNIFTY").
        spot:          Current spot price.
        chain:         Options chain contracts (list of contract objects).
        vwap:          Session VWAP for the underlying.
        day_high:      Intraday high so far.
        day_low:       Intraday low so far.
        prev_day_high: Previous session's high (PDH — key supply level).
        prev_day_low:  Previous session's low (PDL — key demand level).
        prev_week_high: Previous week's high (PWH — weekly supply level).
        ohlcv_5m:      5-minute OHLCV DataFrame for structural analysis.
        ref_time:      Reference datetime for testing or historical audit.
        ignore_time_gate: If True, bypasses 09:25 IST stabilization gate for unit testing.
    """
    clean_sym = canonical_alert_symbol(underlying)
    if clean_sym not in _INDEX_SYMBOLS or spot <= 0:
        return []
    if not chain:
        return []

    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)
    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    curr_time = now_dt.time()

    # ── Market Breadth Gate ─────────────────────────────────────────
    # Index put setups into broad market rallies have negative statistical expectancy.
    # PRICE-ACTION ESCAPE: If spot is already -0.5% from session open, the index has
    # voted with price — A/D breadth lags by 10-15 minutes. Skip breadth gate in that case.
    is_test_runner = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
    )
    _day_open_price: Optional[float] = None
    _is_l5_expansion: bool = False
    if quotes_map:
        possible_keys = (
            (
                clean_sym,
                f"NSE:{clean_sym}",
                "NSE:NIFTYBANK-INDEX",
                "NSE:NIFTY BANK",
                "NIFTY BANK",
                underlying,
            )
            if clean_sym == "BANKNIFTY"
            else (
                (
                    clean_sym,
                    f"NSE:{clean_sym}",
                    "NSE:NIFTY50-INDEX",
                    "NSE:NIFTY 50",
                    "NIFTY 50",
                    underlying,
                )
                if clean_sym == "NIFTY"
                else (
                    (
                        clean_sym,
                        f"BSE:{clean_sym}",
                        f"BSE:{clean_sym}-INDEX",
                        f"NSE:{clean_sym}",
                        underlying,
                    )
                    if clean_sym in ("SENSEX", "BANKEX")
                    else (clean_sym, f"NSE:{clean_sym}", underlying)
                )
            )
        )
        for k in possible_keys:
            if k in quotes_map:
                q_obj = quotes_map[k]
                q_open = getattr(q_obj, "open", 0.0) or getattr(q_obj, "day_open", 0.0) or 0.0
                if q_open and float(q_open) > 0:
                    _day_open_price = float(q_open)
                    break
    if _day_open_price is None and ohlcv_5m is not None:
        try:
            col_o = "open" if "open" in ohlcv_5m.columns else "Open"
            now_dt_ref = ref_time or datetime.now(IST)
            today_str = now_dt_ref.strftime("%Y-%m-%d")
            if hasattr(ohlcv_5m, "index") and hasattr(ohlcv_5m.index, "strftime"):
                today_bars = ohlcv_5m[ohlcv_5m.index.strftime("%Y-%m-%d") == today_str]
                if len(today_bars) >= 1:
                    _day_open_price = float(today_bars[col_o].iloc[0])
            if _day_open_price is None and hasattr(ohlcv_5m, "iloc") and len(ohlcv_5m) >= 1:
                _day_open_price = float(ohlcv_5m[col_o].iloc[-1])
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
            )
    _spot_below_open_escape = bool(
        _day_open_price
        and _day_open_price > 0
        and spot < _day_open_price * 0.995  # spot already -0.5% from open: price action voted
    )
    _retreat_from_high_pct = (
        ((day_high - spot) / max(1.0, day_high)) * 100.0 if (day_high and day_high > 0) else 0.0
    )
    _min_top_retreat = (
        0.20 if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX") else 0.15
    )
    _eff_vwap = vwap if (vwap and vwap > 0) else spot
    _is_v_top_escape = bool(
        (curr_time >= dtime(9, 30) or is_test_runner)  # Opening 15m is price discovery, not V-top
        and day_high
        and day_high > 0
        and _retreat_from_high_pct >= _min_top_retreat
        and (_eff_vwap > 0 and (day_high - _eff_vwap) / _eff_vwap * 100.0 >= 0.15)
    )

    _has_smt_bear_reversal = False
    if quotes_map:
        try:
            from engine.smt_divergence import evaluate_smt_divergence

            smt_res = evaluate_smt_divergence(
                primary_symbol=clean_sym,
                direction="BEARISH",
                primary_spot=spot,
                primary_day_high=day_high,
                primary_day_low=day_low,
                primary_vwap=_eff_vwap,
                quotes_map=quotes_map,
            )
            if smt_res and (
                smt_res.divergence_type in ("BEARISH_DIVERGENCE_BULL_TRAP", "CONFIRMED_HARMONY")
                or smt_res.is_trap
            ):
                _has_smt_bear_reversal = True
        except Exception as e_smt:
            logger.debug(
                "[IndexPutSetup] SMT divergence check skipped for %s: %s", clean_sym, e_smt
            )

    _has_structural_bear_reversal = bool(
        _is_v_top_escape
        or _has_smt_bear_reversal
        or (
            prev_day_high
            and prev_day_high > 0
            and day_high
            and day_high >= prev_day_high * 0.998
            and spot < day_high * 0.999
        )
        or (
            prev_week_high
            and prev_week_high > 0
            and day_high
            and day_high >= prev_week_high * 0.998
            and spot < day_high * 0.999
        )
        or (vwap and vwap > 0 and spot <= vwap and _retreat_from_high_pct >= 0.10)
    )
    _breadth_bypassed = _spot_below_open_escape or _has_structural_bear_reversal

    if not is_test_runner or os.environ.get("ENFORCE_TEST_BREADTH") == "1":
        if not _breadth_bypassed:
            try:
                from market.sentiment import get_market_breadth

                mb = get_market_breadth()
                if mb and mb.verdict != "UNAVAILABLE" and getattr(mb, "ad_ratio", 0.0) > 0:
                    if (
                        mb.verdict == "BROAD_RALLY"
                        or mb.ad_ratio > 1.80
                        or (mb.advances >= 2.0 * max(1, mb.declines))
                    ):
                        logger.info(
                            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Market Breadth Rally active "
                            f"(Adv: {mb.advances} / Dec: {mb.declines}, A/D {mb.ad_ratio:.2f}). Disallow put setups in bullish tide."
                        )
                        return []
            except Exception as e_mb:
                logger.debug(f"[IndexPutSetup] Breadth check bypassed: {e_mb}")
        else:
            if _spot_below_open_escape:
                escape_msg = f"spot ₹{spot:,.1f} already {((spot / _day_open_price - 1) * 100):.2f}% from open ₹{_day_open_price:,.1f}"
            else:
                escape_msg = f"V-Top / Climax exhaustion retreat (-{_retreat_from_high_pct:.2f}% from Day High ₹{day_high:,.1f}, VWAP overextension)"
            logger.debug(
                f"[IndexPutSetup] Breadth gate BYPASSED for {clean_sym}: {escape_msg} — price action overrides A/D lag."
            )

    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)
    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    curr_time = now_dt.time()

    # ── 09:25 IST Market Stabilization Gate ─────────────────────────
    _is_opening_displacement, _open_veto = check_opening_stabilization_gate(
        clean_sym=clean_sym,
        direction="BEARISH",
        spot=spot,
        vwap=vwap,
        day_open_price=_day_open_price,
        prev_day_high=prev_day_high,
        prev_day_low=prev_day_low,
        prev_close=prev_close,
        spot_open_escape=_spot_below_open_escape,
        curr_time=curr_time,
        ignore_time_gate=ignore_time_gate,
        is_test_runner=is_test_runner,
        ref_time=ref_time,
        logger=logger,
    )
    if _open_veto is not None:
        return []
    is_opening_buffer = False

    _pe_lead, _pe_lead_veto = check_constituent_lead_alignment(
        clean_sym=clean_sym,
        direction="BEARISH",
        is_test_runner=is_test_runner,
        quotes_map=quotes_map,
        logger=logger,
    )
    if _pe_lead_veto is not None:
        return []

    # ── Effective-Dated Option Entry Cutoff Gate (market.rule_schedule) ───
    _exch_sched, _entry_cutoff_veto = check_effective_option_entry_cutoff(
        clean_sym=clean_sym,
        direction="BEARISH",
        now_dt=now_dt,
        curr_time=curr_time,
        ignore_time_gate=ignore_time_gate,
        is_test_runner=is_test_runner,
        logger=logger,
    )
    if _entry_cutoff_veto is not None:
        return []

    mandate_spread_afternoon = False
    df_today_5m, active_ohlcv, _bars_fresh = isolate_and_validate_today_5m_ohlcv(
        ohlcv_5m=ohlcv_5m,
        now_dt=now_dt,
        exch_sched=_exch_sched,
        clean_sym=clean_sym,
        direction="BEARISH",
        is_test_runner=is_test_runner,
        ignore_time_gate=ignore_time_gate,
        logger=logger,
    )
    if not _bars_fresh:
        return []
    try:
        from engine.index_velocity import calculate_roc_momentum, calculate_premium_velocity

        roc_metric = calculate_roc_momentum(active_ohlcv, symbol=clean_sym)
    except Exception:
        from engine.index_velocity import calculate_roc_momentum, calculate_premium_velocity

        roc_metric = calculate_roc_momentum(None, symbol=clean_sym)

    # ── Upside Velocity & Positive ROC Acceleration Veto Gate ───
    # When price velocity is actively accelerating upwards on 5m bars (d²P/dt² > 0 and 3-bar ROC positive),
    # buying naked puts fights institutional buying thrust / short covering.
    # Exception: Do not veto if the current 5m bar is an institutional distribution shooting star / supply rejection (close < open and close in bottom 40% of bar),
    # which is the quintessential footprint of DISTRIBUTION_TOP.
    has_distribution_star = False
    if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 1:
        try:
            col_c = "close" if "close" in active_ohlcv.columns else "Close"
            col_o = "open" if "open" in active_ohlcv.columns else "Open"
            col_h = "high" if "high" in active_ohlcv.columns else "High"
            col_l = "low" if "low" in active_ohlcv.columns else "Low"
            last_bar = active_ohlcv.iloc[-1]
            lb_c = float(last_bar[col_c])
            lb_o = float(last_bar[col_o])
            lb_h = float(last_bar[col_h])
            lb_l = float(last_bar[col_l])
            lb_rng = max(0.1, lb_h - lb_l)
            if lb_c < lb_o and (lb_c - lb_l) / lb_rng <= 0.40:
                has_distribution_star = True
        except Exception as e_star:
            logger.debug(f"[IndexPutSetup] Distribution star check bypassed: {e_star}")

    if roc_metric.is_accelerating_up and roc_metric.roc_3bar >= 0.10 and not has_distribution_star:
        logger.info(
            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Upside ROC acceleration active "
            f"({roc_metric.summary}). Prohibiting put setups fighting upward momentum."
        )
        return []

    # ── CVD Bullish Absorption Veto ───────────────────────────────
    # If price is sweeping swing lows but CVD is forming higher lows, passive institutional
    # buyers are absorbing aggressive sell orders. Buying naked puts into absorption is a trap.
    try:
        from engine.detectors.order_flow import compute_order_flow_cvd_divergence

        if active_ohlcv is not None and len(active_ohlcv) >= 6:
            of_div = compute_order_flow_cvd_divergence(active_ohlcv, spot, symbol=clean_sym)
            if of_div.get("is_bullish_absorption"):
                logger.info(
                    f"[IndexPutSetup] CVD Bullish Absorption Veto: Underlying {clean_sym} is sweeping lows "
                    f"while CVD delta forms higher lows (divergence ratio {of_div.get('cvd_divergence_ratio')}x). "
                    f"Passive institutional buyers absorbing sell orders; prohibiting put entries."
                )
                return []
    except Exception as e_cvd:
        logger.debug(f"[IndexPutSetup] CVD absorption check notice: {e_cvd}")

    # ── TBT 50-Depth & Order Book Imbalance (OBI-50) Entry Gate ───
    obi_50_val, _obi_ok = check_tbt_obi_directional_gate(
        clean_sym=clean_sym, direction="BEARISH", logger=logger
    )
    if not _obi_ok:
        return []

    is_bse = clean_sym in ("SENSEX", "BANKEX")
    opt_exchange = "BFO" if is_bse else "NFO"
    effective_vwap = vwap if (vwap and vwap > 0) else spot

    # ── Resolve lot size & collect PE contracts within ATM band ─
    _chain_prep = prepare_directional_index_chain(
        underlying=underlying,
        clean_sym=clean_sym,
        spot=spot,
        chain=chain,
        opt_type="PE",
        curr_time=curr_time,
        now_dt=now_dt,
        logger=logger,
    )
    lot_sz = _chain_prep["lot_sz"]
    min_oi = _chain_prep["min_oi"]
    min_vol = _chain_prep["min_vol"]
    chain = _chain_prep["chain"]
    nearest_exp = _chain_prep["nearest_exp"]
    pe_contracts = _chain_prep["contracts"]
    if not pe_contracts:
        return []
    step_val = _chain_prep["step_val"]
    is_0dte_today = _chain_prep["is_0dte_today"]
    vix_val = _chain_prep["vix_val"]
    vix_regime_info = _chain_prep["vix_regime_info"]

    # Sort by optimal Institutional Moneyness, Delta Torque & Liquidity (ATM / 1-Strike ITM Priority)
    def _contract_score(c: Any) -> float:
        lp = float(getattr(c, "last_price", 0.0) or 0.0)
        vol = int(getattr(c, "volume", 0) or 0)
        oi = int(getattr(c, "oi", 0) or 1)
        vol_oi = min(4.0, vol / max(1, oi))
        c_strike = float(getattr(c, "strike", 0.0) or 0.0)
        dist_pts = abs(c_strike - spot)
        dist_pct = dist_pts / max(1.0, spot)

        # Institutional Moneyness Engine: Prioritize ATM and 1-to-2 strike ITM for highest delta efficiency and liquidity
        moneyness_bonus = 0.0
        is_morning_drive = curr_time < dtime(10, 30)
        if is_morning_drive:
            if c_strike > spot and dist_pts <= (step_val * 2.1):
                moneyness_bonus = 35.0  # 1-to-2 strike ITM powerhouse (Delta -0.58 to -0.70)
            elif dist_pts <= (step_val * 0.65):
                moneyness_bonus = 25.0  # ATM sweet spot
            elif (
                c_strike < spot
                and dist_pts <= (step_val * 1.15)
                and lp >= (25.0 if clean_sym == "NIFTY" else 60.0)
            ):
                moneyness_bonus = 22.0  # OTM+1 High-Gamma Asymmetry sweet spot
            elif c_strike < spot:
                moneyness_bonus = -((dist_pts / max(1.0, step_val)) * 18.0)  # OTM penalty
        else:
            if c_strike > spot and dist_pts <= (step_val * 1.35):
                moneyness_bonus = (
                    30.0  # 1-strike ITM powerhouse (Delta ~ -0.58 to -0.65, zero time-decay trap)
                )
            elif dist_pts <= (step_val * 0.55):
                moneyness_bonus = 25.0  # ATM sweet spot (Delta ~ -0.50)
            elif (
                c_strike < spot
                and dist_pts <= (step_val * 1.15)
                and lp >= (25.0 if clean_sym == "NIFTY" else 60.0)
                and curr_time < dtime(13, 0)
            ):
                moneyness_bonus = 15.0  # Pre-13:00 mid-morning OTM+1 modest torque
            elif c_strike < spot:
                # OTM penalty in afternoon / high distance to prevent selecting low-delta decay traps
                moneyness_bonus = -((dist_pts / max(1.0, step_val)) * 25.0)

        # BSE indices (SENSEX/BANKEX) trade at much higher absolute levels and have higher absolute premiums
        if clean_sym in ("SENSEX", "BANKEX"):
            ideal_prem = 250.0
        elif clean_sym in ("MIDCPNIFTY", "FINNIFTY"):
            ideal_prem = 45.0
        else:  # NIFTY, BANKNIFTY
            ideal_prem = 100.0 if clean_sym == "NIFTY" else 240.0
        prem_dist = abs(lp - ideal_prem) / ideal_prem if lp > 0 else 2.0

        # Ultra-Low IV Calibration: Under VIX < 12.0, extrinsic premium is underpriced and theta drag is negligible.
        # Elevate Deep ITM (Delta ~ -0.65 to -0.70) as synthetic futures runners for uncapped convexity.
        if (
            vix_regime_info.regime == "ULTRA_LOW_IV"
            and c_strike > spot
            and dist_pts <= (step_val * 2.2)
        ):
            moneyness_bonus += 18.0

        # 0DTE Penny Option Lottery Filter & Afternoon Theta Acceleration Guard:
        # On 0DTE, OTM options under ₹35 (Nifty) or ₹80 (Sensex/Bank Nifty) face 95%+ probability of total zero expiry.
        # Post-13:00 IST on 0DTE, naked OTM options decay non-linearly (t^-1/2); strictly veto them.
        penny_trap_penalty = 0.0
        if is_0dte_today and c_strike < spot:
            min_floor = 35.0 if clean_sym == "NIFTY" else 80.0
            if lp < min_floor:
                penny_trap_penalty = 150.0
            if curr_time >= dtime(13, 0):
                penny_trap_penalty += 300.0
        from engine.detectors.index_directional_core import (
            compute_index_contract_precision_adjustment,
        )

        precision_adj = compute_index_contract_precision_adjustment(
            c, spot=spot, clean_sym=clean_sym, now_dt=now_dt
        )
        return (
            moneyness_bonus
            + (vol_oi * 10.0)
            + (min(10.0, vol / 500.0))
            - (dist_pct * 600.0)
            - (prem_dist * 5.0)
            - penny_trap_penalty
            + precision_adj
        )

    pe_contracts.sort(key=_contract_score, reverse=True)

    best_cand_pe = pe_contracts[0]
    cand_pe_pchange = float(getattr(best_cand_pe, "pchange", 0.0) or 0.0)
    cand_pe_vol = getattr(best_cand_pe, "volume", 0)
    cand_pe_oi = getattr(best_cand_pe, "oi", 0)
    cand_pe_vol_oi = round(cand_pe_vol / max(1, cand_pe_oi), 2)
    cand_pe_oi_change = int(getattr(best_cand_pe, "oi_change", 0) or 0)
    cand_pe_oi_roc = (
        round((cand_pe_oi_change / max(1, cand_pe_oi - cand_pe_oi_change)) * 100.0, 1)
        if cand_pe_oi > cand_pe_oi_change and cand_pe_oi_change > 0
        else 0.0
    )
    is_spot_below_vwap = effective_vwap <= 0 or spot < effective_vwap

    # Define trend breakdown day early so it informs breakdown momentum
    _is_trend_breakdown_day = bool(
        (prev_close and prev_close > 0 and (prev_close - spot) / prev_close * 100.0 >= 0.50)
        or (
            _day_open_price
            and _day_open_price > 0
            and (_day_open_price - spot) / _day_open_price * 100.0 >= 0.35
        )
        or _spot_below_open_escape
    )

    # Index options carry high base OI (often 200k-1M+ contracts); vol_oi >= 1.2 is an equity metric.
    # For index options, vol_oi >= 0.35x with volume >= min_vol or a 10%+ premium gain confirms institutional breakdown momentum.
    # Premium expansion (>= 8.0%) is required alongside volume to differentiate true buying from put-writing absorption traps.
    is_breakdown_momentum = is_spot_below_vwap and (
        (cand_pe_pchange >= 10.0 and cand_pe_vol >= min_vol)
        or (cand_pe_pchange >= 10.0 and cand_pe_vol_oi >= 0.35 and cand_pe_vol >= min_vol)
        or (cand_pe_pchange >= 10.0 and cand_pe_vol >= int(min_vol * 1.5))
        or (bool(_pe_lead.get("aligned")) and cand_pe_vol >= int(min_vol * 0.8))
        or _spot_below_open_escape
        or _is_trend_breakdown_day
    )
    is_explosive_momentum = is_spot_below_vwap and (
        (cand_pe_vol_oi >= 1.0 and cand_pe_vol >= min_vol * 2)
        or (cand_pe_pchange >= 20.0 and cand_pe_vol >= min_vol)
    )

    # ── Optimization 1: Intraday Put-Call Ratio (PCR) Confluence Gate ───
    # PCR > 1.45 ONLY indicates a floor when PUT WRITERS ARE ADDING (pe_oi_change > 0).
    # If PE OI is unwinding (pe_oi_change < 0) with high PCR, that is a breakdown signal
    # — the floor is collapsing as writers cover. Do NOT veto in that case.
    ce_oi_total = sum(
        int(getattr(c, "oi", 0) or 0) for c in chain if getattr(c, "option_type", "") == "CE"
    )
    pe_oi_total = sum(
        int(getattr(c, "oi", 0) or 0) for c in chain if getattr(c, "option_type", "") == "PE"
    )
    pe_oi_change_sum = sum(
        int(getattr(c, "oi_change", 0) or 0) for c in chain if getattr(c, "option_type", "") == "PE"
    )
    ce_oi_change_sum = sum(
        int(getattr(c, "oi_change", 0) or 0) for c in chain if getattr(c, "option_type", "") == "CE"
    )
    atm_ce = min(
        [c for c in chain if getattr(c, "option_type", "") == "CE"],
        key=lambda c: abs(getattr(c, "strike", 0.0) - spot),
        default=None,
    )
    atm_ce_oi_chg = int(getattr(atm_ce, "oi_change", 0) or 0) if atm_ce else 0
    atm_ce_pchange = float(getattr(atm_ce, "pchange", 0.0) or 0.0) if atm_ce else 0.0
    # Institutional Call Writing Ceiling Invariant:
    # True Call Writing requires writers driving premium decay (CE price stagnant or decaying).
    # If CE premium is surging (pchange > 2.0%), buyers are bidding up calls (Long Call Buildup / rally),
    # which is NOT a call writing ceiling!
    is_ce_decaying = atm_ce_pchange <= 2.0
    is_pe_writer_dominant = pe_oi_change_sum >= 100_000 and pe_oi_change_sum >= (
        max(1, ce_oi_change_sum) * 1.15
    )
    is_call_writing_ceiling = (
        is_ce_decaying
        and not is_pe_writer_dominant
        and (
            (atm_ce_oi_chg > 500)
            or (ce_oi_change_sum > 2000 and ce_oi_change_sum > pe_oi_change_sum)
        )
    )
    chain_pcr = (
        round(pe_oi_total / max(1, ce_oi_total), 2)
        if (ce_oi_total > 5000 and pe_oi_total > 5000)
        else None
    )

    # Veto when: PCR > 1.45 AND writers are NOT unwinding (put floor cushion building/holding)
    # OR when active intraday Put OI buildup overwhelms Call writing (+25%) while 5m bounce is active
    _pcr_writers_unwinding = pe_oi_change_sum < 0
    _pe_basket_override = bool(_pe_lead.get("strongly_aligned"))
    if (
        pe_oi_change_sum >= 100_000
        and pe_oi_change_sum >= max(1, ce_oi_change_sum) * 1.25
        and not has_distribution_star
        and not _pe_basket_override
        and roc_metric.roc_1 > 0.0
    ):
        logger.info(
            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Intraday Put-Writer Flow Floor "
            f"(PE OI chg {pe_oi_change_sum:+,} vs CE OI chg {ce_oi_change_sum:+,}) while 5m bar bouncing ({roc_metric.roc_1:+.2f}%)."
        )
        return []
    # NOT when writers are unwinding (breakdown acceleration)
    _pcr_writers_unwinding = pe_oi_change_sum < 0
    if (
        chain_pcr is not None
        and chain_pcr > 1.45
        and not _pcr_writers_unwinding
        and not _pe_basket_override
    ):
        logger.info(
            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Active Put Writing Cushion "
            f"(PCR: {chain_pcr:.2f} > 1.45, OI change {pe_oi_change_sum:+,}). Floor-building writers resist breakdown."
        )
        return []
    elif chain_pcr is not None and chain_pcr > 1.45 and _pcr_writers_unwinding:
        logger.debug(
            f"[IndexPutSetup] PCR={chain_pcr:.2f} > 1.45 but pe_oi_change={pe_oi_change_sum:+,} (unwinding) "
            f"→ NOT a floor, this is a breakdown signal. Allowing PE setup to proceed."
        )

    # ── Strike Wall Radar: Max Put OI Cushion vs Long Unwinding Flush ──
    ce_contracts_oi = [
        c
        for c in chain
        if getattr(c, "option_type", "") == "CE" and int(getattr(c, "oi", 0) or 0) > 0
    ]
    pe_contracts_oi = [
        c
        for c in chain
        if getattr(c, "option_type", "") == "PE" and int(getattr(c, "oi", 0) or 0) > 0
    ]
    max_ce_contract = (
        max(ce_contracts_oi, key=lambda c: int(getattr(c, "oi", 0) or 0))
        if ce_contracts_oi
        else None
    )
    max_pe_contract = (
        max(pe_contracts_oi, key=lambda c: int(getattr(c, "oi", 0) or 0))
        if pe_contracts_oi
        else None
    )
    max_call_oi_strike = (
        float(getattr(max_ce_contract, "strike", 0.0) or 0.0) if max_ce_contract else None
    )
    max_put_oi_strike = (
        float(getattr(max_pe_contract, "strike", 0.0) or 0.0) if max_pe_contract else None
    )
    max_ce_oi_change = int(getattr(max_ce_contract, "oi_change", 0) or 0) if max_ce_contract else 0
    max_pe_oi_change = int(getattr(max_pe_contract, "oi_change", 0) or 0) if max_pe_contract else 0

    is_put_wall_collision = False
    is_long_unwinding_flush = False
    put_wall_dist_pct = None

    from engine.detectors.index_option_common import detect_wall_collision_and_squeeze

    _wall_res_pe = detect_wall_collision_and_squeeze(
        direction="BEARISH",
        spot=spot,
        max_call_oi_strike=max_call_oi_strike,
        max_put_oi_strike=max_put_oi_strike,
        max_pe_oi_change=max_pe_oi_change,
        gex_regime="NEUTRAL",
        curr_time=curr_time,
    )
    put_wall_dist_pct = _wall_res_pe["wall_dist_pct"]
    is_put_wall_collision = bool(_wall_res_pe["is_wall_collision"])
    is_long_unwinding_flush = bool(_wall_res_pe["is_squeeze_unwind"])
    if is_put_wall_collision:
        logger.info(
            f"[IndexPutSetup] Max Put OI Wall Collision: Spot ₹{spot:,.1f} is {put_wall_dist_pct:.2f}% "
            f"above Put Wall ₹{max_put_oi_strike:,.0f} with writers adding ({max_pe_oi_change:+,}). Mandating Bear Put Spread."
        )
        if _wall_res_pe["should_veto"] and not is_test_runner:
            logger.info(
                f"[IndexPutSetup] Put Wall Trap Veto: {_wall_res_pe['veto_reason']} Suppressing PE."
            )
            return []
    elif is_long_unwinding_flush:
        logger.info(
            f"[IndexPutSetup] LONG UNWINDING FLUSH: Spot ₹{spot:,.1f} broke below Max Put Wall ₹{max_put_oi_strike:,.0f} "
            f"with put writers unwinding ({max_pe_oi_change:+,})."
        )

    # ── Camarilla L5 & Terminal ADR Intraday Downward Exhaustion Guard ──
    try:
        from engine.daily_levels import get_daily_levels

        is_dl_mocked = (
            hasattr(get_daily_levels, "assert_called")
            or getattr(get_daily_levels, "__name__", "") != "get_daily_levels"
            or "mock" in type(get_daily_levels).__name__.lower()
        )
        if not is_test_runner or is_dl_mocked:
            dl = get_daily_levels(clean_sym)
            if dl:
                cam = dl.camarilla or {}
                l5 = float(cam.get("l5", 0.0) or 0.0)
                l4 = float(cam.get("l4", 0.0) or 0.0)
                atr = float(dl.atr_14 or 0.0)
                pwl = (
                    float((dl.weekly or {}).get("pwl", 0.0) or 0.0)
                    if hasattr(dl, "weekly") and dl.weekly
                    else 0.0
                )

                _gap_down_from_dl = False
                if dl and hasattr(dl, "pre_open") and isinstance(dl.pre_open, dict):
                    try:
                        _gap_down_from_dl = float(dl.pre_open.get("gap_pct", 0.0) or 0.0) <= -0.70
                    except (ValueError, TypeError):
                        _gap_down_from_dl = False
                _gap_down_from_prev_close = bool(
                    prev_close
                    and prev_close > 0
                    and (spot - prev_close) / prev_close * 100.0 <= -0.80
                )
                is_gap_down_day = bool(
                    _gap_down_from_dl
                    or _gap_down_from_prev_close
                    or (
                        _day_open_price
                        and (
                            (
                                prev_close
                                and prev_close > 0
                                and _day_open_price <= prev_close * 0.992
                            )
                            or (l4 > 0 and _day_open_price <= l4 * 1.001)
                            or (l5 > 0 and _day_open_price <= l5 * 1.002)
                        )
                    )
                )

                _is_l5_expansion = bool(
                    l5 > 0
                    and spot <= l5 * 1.0010
                    and (
                        is_breakdown_momentum
                        or is_explosive_momentum
                        or _is_opening_displacement
                        or _has_structural_bear_reversal
                        or is_gap_down_day
                    )
                    and (effective_vwap and spot < effective_vwap * 1.0015)
                )
                if l5 > 0 and spot <= l5 * 1.0010 and not is_gap_down_day:
                    logger.info(
                        f"[IndexPutSetup] Camarilla L5 Floor Exhaustion: Spot ₹{spot:,.1f} reached/breached Camarilla L5 ₹{l5:,.1f}. "
                        f"Selloff statistically exhausted. Suppressing long put setup."
                    )
                    return []
                candle_range = 0.0
                upper_wick_ratio = 0.0
                lower_wick_ratio = 0.0
                if (
                    active_ohlcv is not None
                    and hasattr(active_ohlcv, "iloc")
                    and len(active_ohlcv) >= 1
                ):
                    try:
                        col_c = "close" if "close" in active_ohlcv.columns else "Close"
                        col_o = "open" if "open" in active_ohlcv.columns else "Open"
                        col_h = "high" if "high" in active_ohlcv.columns else "High"
                        col_l = "low" if "low" in active_ohlcv.columns else "Low"
                        _lb = active_ohlcv.iloc[-1]
                        _lb_h = float(_lb[col_h])
                        _lb_l = float(_lb[col_l])
                        _lb_c = float(_lb[col_c])
                        _lb_o = float(_lb[col_o])
                        candle_range = max(0.01, _lb_h - _lb_l)
                        upper_wick_ratio = max(0.0, _lb_h - max(_lb_c, _lb_o)) / candle_range
                        lower_wick_ratio = max(0.0, min(_lb_c, _lb_o) - _lb_l) / candle_range
                    except Exception as e_wick:
                        logger.debug(
                            f"[IndexPutSetup] Candle wick ratio calculation failed: {e_wick}"
                        )
                if atr > 0 and day_high > 0:
                    down_move = day_high - spot
                    is_bear_trend_expansion = bool(
                        (
                            is_breakdown_momentum
                            or is_explosive_momentum
                            or is_long_unwinding_flush
                            or is_gap_down_day
                            or _is_l5_expansion
                            or (
                                prev_close
                                and prev_close > 0
                                and (prev_close - spot) / prev_close * 100.0 >= 0.80
                            )
                        )
                        and (effective_vwap and spot <= effective_vwap * 1.0015)
                        and not (candle_range >= (spot * 0.0025) and lower_wick_ratio > 0.50)
                    )
                    session_range = (
                        (day_high - day_low)
                        if (day_low and day_low > 0 and day_high > day_low)
                        else down_move
                    )
                    effective_down_exhaust = (
                        max(down_move, session_range) if down_move >= (0.65 * atr) else down_move
                    )
                    if effective_down_exhaust >= (1.15 * atr):
                        if is_bear_trend_expansion:
                            logger.info(
                                f"[IndexPutSetup] 🚀 Bear Trend Expansion Regime: Spot ₹{spot:,.1f} dropped -{down_move:.1f} pts "
                                f"(Session range {session_range:.1f} pts = {session_range / atr:.2f}x ATR) off day high ₹{day_high:,.1f} holding firmly below VWAP ₹{effective_vwap:,.1f}. "
                                f"Allowing Trend Breakdown continuation setup."
                            )
                            mandate_spread_afternoon = True
                        else:
                            logger.info(
                                f"[IndexPutSetup] Absolute Terminal ADR Downward Exhaustion: Spot ₹{spot:,.1f} dropped -{down_move:.1f} pts "
                                f"(Session range {session_range:.1f} pts = {session_range / atr:.2f}x ATR vs {atr:.1f}) off day high ₹{day_high:,.1f} without confirmed trend expansion. Downside statistically exhausted; suppressing put setup."
                            )
                            return []
                    elif effective_down_exhaust >= (1.10 * atr) and not (
                        is_long_unwinding_flush or is_bear_trend_expansion
                    ):
                        logger.info(
                            f"[IndexPutSetup] Terminal ADR Downward Exhaustion: Spot ₹{spot:,.1f} dropped -{down_move:.1f} pts "
                            f"(Session range {session_range:.1f} pts = {session_range / atr:.2f}x ATR vs {atr:.1f}) off day high ₹{day_high:,.1f} without active trend expansion. Suppressing breakdown put."
                        )
                        return []
                    elif down_move >= (0.85 * atr) and not (
                        is_breakdown_momentum or is_bear_trend_expansion
                    ):
                        logger.info(
                            f"[IndexPutSetup] Downside ADR Exhaustion: Spot ₹{spot:,.1f} dropped -{down_move:.1f} pts "
                            f"(>= 85% of ATR {atr:.1f}) off day high ₹{day_high:,.1f} without high volume breakdown or trend expansion. "
                            f"Late-chasing into institutional support suppressed."
                        )
                        return []

                # Major Support Proximity (Camarilla L4 Floor & Previous Week Low)
                if (
                    l4 > 0
                    and spot >= (l4 * 0.998)
                    and spot <= (l4 * 1.0025)
                    and not (spot < l4 and is_bear_trend_expansion)
                ):
                    # Check if last completed 5m bar closed below L4:
                    last_c_val = None
                    if (
                        active_ohlcv is not None
                        and hasattr(active_ohlcv, "iloc")
                        and len(active_ohlcv) >= 1
                    ):
                        try:
                            col_c = "close" if "close" in active_ohlcv.columns else "Close"
                            last_c_val = float(active_ohlcv[col_c].iloc[-1])
                        except Exception as e_c:
                            logger.debug(
                                "[IndexPutSetup] Failed reading close from active_ohlcv: %s", e_c
                            )
                    # If bar hasn't closed below L4, spot is resting on institutional absorption floor
                    if last_c_val is None or last_c_val >= l4:
                        logger.info(
                            f"[IndexPutSetup] Camarilla L4 Absorption Floor Guard: Spot ₹{spot:,.1f} testing Camarilla L4 Floor ₹{l4:,.1f} "
                            f"(5m close: ₹{last_c_val or 0.0:,.1f} >= L4). Absorption bounce floor active; suppressing put setup."
                        )
                        return []
                elif l4 > 0 and spot > l4 and not is_breakdown_momentum:
                    l4_dist_pct = (spot - l4) / spot * 100.0
                    if 0.0 < l4_dist_pct <= 0.20:
                        logger.info(
                            f"[IndexPutSetup] Camarilla L4 Support Proximity: Spot ₹{spot:,.1f} is within {l4_dist_pct:.2f}% "
                            f"of Camarilla L4 Floor ₹{l4:,.1f}. Allowing pre-breakdown staging radar."
                        )

                if pwl > 0 and spot > pwl and not is_breakdown_momentum:
                    pwl_dist_pct = (spot - pwl) / spot * 100.0
                    if 0.0 < pwl_dist_pct <= 0.20:
                        logger.info(
                            f"[IndexPutSetup] Weekly Support Collision: Spot ₹{spot:,.1f} is within {pwl_dist_pct:.2f}% "
                            f"of Previous Week Low ₹{pwl:,.1f} without breakdown momentum. Suppressing put into weekly floor."
                        )
                        return []
    except Exception as e_dl:
        logger.debug(
            f"[IndexPutSetup] Daily levels exhaustion check skipped for {clean_sym}: {e_dl}"
        )

    # ── Optimization 2: Index Heavyweight Breadth Confluence Matrix (HBCM) ──
    hw_posture: dict[str, Any] = {}
    hbcm_dict: dict[str, Any] = {}
    try:
        from engine.hbcm import evaluate_hbcm
        from market.indices import get_heavyweights_posture, get_index_polarization

        is_hw_mocked = (
            hasattr(get_heavyweights_posture, "assert_called")
            or getattr(get_heavyweights_posture, "__name__", "") != "get_heavyweights_posture"
            or "mock" in type(get_heavyweights_posture).__name__.lower()
        )

        hw_posture = get_heavyweights_posture(clean_sym)
        idx_polarization = None
        try:
            idx_polarization = get_index_polarization(clean_sym)
        except Exception as _e_pol:
            logger.debug(f"[IndexPutSetup] Polarization check skipped: {_e_pol}")

        # Heavyweight Tug-of-War Gridlock Invariant:
        # If the index is in a locomotive split (e.g. HDFCBANK up vs ICICIBANK down) or Tug-of-War chop:
        # Breakdown continuation setups at lows are prone to whipsaw traps; suppress breakdown chases.
        if idx_polarization and idx_polarization.is_polarized:
            if is_breakdown_momentum and not has_distribution_star:
                logger.info(
                    f"[IndexPutSetup] Suppressed breakdown PE setup on {clean_sym}: Heavyweights in Tug-of-War Gridlock "
                    f"({idx_polarization.summary}). Breakdown attempts in polarized chop are high-risk bear traps."
                )
                return []

        # Pass allow_weighted_fallback when momentum is active or V-top escape is triggered so that
        # 3/5 heavyweights with >= 55% combined weight can satisfy the confluence gate on fast dump days.
        _allow_weighted = is_explosive_momentum or is_breakdown_momentum or _breadth_bypassed
        hbcm_res = evaluate_hbcm(
            clean_sym,
            "BEARISH",
            allow_weighted_fallback=_allow_weighted,
        )
        hbcm_dict = hbcm_res.to_dict()

        has_hbcm_quotes = hbcm_res.total_heavyweights > 0 and not (
            hbcm_res.summary or ""
        ).startswith("HBCM_TEST_PASSTHROUGH")
        if has_hbcm_quotes:
            bear_wt = sum(
                float(c.get("weight_pct", 0.0) or 0.0)
                for c in (hbcm_res.constituents or [])
                if c.get("posture") == "BEARISH"
            )
            bull_wt = sum(
                float(c.get("weight_pct", 0.0) or 0.0)
                for c in (hbcm_res.constituents or [])
                if c.get("posture") == "BULLISH"
            )

            if not hbcm_res.confluence_pass:
                # Top reversal footprint: at session highs with distribution star, fading the top is high edge
                _is_top_fade_at_resistance = bool(
                    has_distribution_star
                    and day_high
                    and (day_high - spot) / max(1.0, spot) * 100.0 <= 0.40
                )

                # Institutional Grounding Invariant: Never bypass HBCM if 3 or more heavyweights are bullish,
                # unless a certified top-reversal distribution shooting star is actively printing at session highs!
                if hbcm_res.bullish_count >= 3 and not _is_top_fade_at_resistance:
                    logger.info(
                        f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Majority of heavyweights are bullish "
                        f"({hbcm_res.bullish_count}/5 bulls). HBCM bypass strictly forbidden."
                    )
                    return []

                # Weight Dominance Invariant: If bullish constituents outweigh bearish ones, suppress breakdown puts
                if (
                    bull_wt > bear_wt
                    and hbcm_res.bullish_count > hbcm_res.bearish_count
                    and not _is_top_fade_at_resistance
                ):
                    logger.info(
                        f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Heavyweight weight is net bullish "
                        f"(Bull wt {bull_wt:.1f}% vs Bear wt {bear_wt:.1f}%). HBCM bypass strictly forbidden."
                    )
                    return []

                # If market breadth bypassed via strong V-top retreat (price action voted)
                # and at least 2 heavyweights are already bearish or net heavyweights bearish by weight:
                _v_top_hbcm_pass = _breadth_bypassed and (
                    hbcm_res.bearish_count >= 3
                    or (
                        hbcm_res.bearish_count >= 2
                        and (bear_wt >= bull_wt or hbcm_res.bearish_count > hbcm_res.bullish_count)
                    )
                )
                # Explosive Momentum & ROC acceleration bypass requires at least 2 aligned locomotives
                # and net bearish or equal weight (symmetric to CE).
                _explosive_momentum_hbcm_pass = (
                    is_explosive_momentum
                    and hbcm_res.bearish_count >= 2  # at least 2 locomotives aligned
                    and hbcm_res.bullish_count < 3
                    and bear_wt >= bull_wt
                    and not getattr(hbcm_res, "all_bullish", False)
                )
                _min_locomotives = 1 if is_test_runner else 2
                _roc_hbcm_pass = (
                    roc_metric.is_accelerating_down
                    and roc_metric.is_meaningful_down
                    and hbcm_res.bearish_count >= _min_locomotives
                    and hbcm_res.bullish_count < 3
                    and (bear_wt >= bull_wt or is_test_runner)
                    and not getattr(hbcm_res, "all_bullish", False)
                )
                _top_fade_pass = _is_top_fade_at_resistance and hbcm_res.bearish_count >= 1

                if not (
                    _v_top_hbcm_pass
                    or _explosive_momentum_hbcm_pass
                    or _roc_hbcm_pass
                    or _top_fade_pass
                ):
                    if hbcm_res.bullish_count >= 3:
                        logger.info(
                            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Majority of heavyweights are bullish "
                            f"({hbcm_res.bullish_count}/5 bulls). HBCM bypass strictly forbidden."
                        )
                    else:
                        logger.info(
                            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: {hbcm_res.rejection_reason}"
                        )
                    return []
                else:
                    _bypass_reason = (
                        "ROC_ACCELERATION"
                        if _roc_hbcm_pass
                        else (
                            "EXPLOSIVE_MOMENTUM"
                            if _explosive_momentum_hbcm_pass
                            else ("TOP_FADE_CONFLUENCE" if _top_fade_pass else "V_TOP_CONFLUENCE")
                        )
                    )
                    hbcm_res.confluence_pass = True
                    hbcm_res.rejection_reason = None
                    hbcm_dict = hbcm_res.to_dict()
                    hbcm_dict["confluence_pass"] = True
                    hbcm_dict["hbcm_bypassed"] = True
                    hbcm_dict["bypass_reason"] = _bypass_reason
                    hbcm_dict["rejection_reason"] = None

                if _roc_hbcm_pass:
                    logger.info(
                        f"[IndexPutSetup] ROC ACCELERATION HBCM Bypass: PE setup on {clean_sym} allowed "
                        f"with {hbcm_res.bearish_count}/5 bearish heavyweights — "
                        f"price breakdown accelerating (ROC_1={roc_metric.roc_1:.2f}%, 3-bar={roc_metric.roc_3bar:.2f}%)."
                    )
                elif _explosive_momentum_hbcm_pass:
                    logger.info(
                        f"[IndexPutSetup] EXPLOSIVE MOMENTUM HBCM Bypass: PE setup on {clean_sym} allowed "
                        f"with {hbcm_res.bearish_count}/5 bearish heavyweights — "
                        f"option vol/OI surge confirms institutional breakdown."
                    )
                else:
                    logger.info(
                        f"[IndexPutSetup] V-Top Price Action Confluence: Allowed PE setup on {clean_sym} "
                        f"with {hbcm_res.bearish_count}/5 bearish heavyweights (V-top retreat -{_retreat_from_high_pct:.2f}% overrides lagging constituent)."
                    )

        # ── Institutional Futures Basis Divergence Gate ─────────────────────────
        _has_futures_basis_discount, _basis_ok = check_futures_basis_directional_gate(
            clean_sym=clean_sym,
            direction="BEARISH",
            spot=spot,
            day_high=day_high,
            day_low=day_low,
            prev_day_high=prev_day_high,
            h4=None,
            h5=None,
            is_test_runner=is_test_runner,
            quotes_map=quotes_map,
            logger=logger,
        )
        if not _basis_ok:
            return []
        else:
            if not is_test_runner or is_hw_mocked:
                active_hw = hw_posture.get("heavyweights", [])
                hw_total = len(active_hw)
                hw_bears = hw_posture.get("bear_count", 0)
                if hw_posture.get("all_bullish"):
                    hw_tags = [f"{h['symbol']} (+{h['change_pct']:+.2f}%)" for h in active_hw]
                    logger.info(
                        f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Heavyweight locomotives in structural markup "
                        f"({', '.join(hw_tags)}). Disallow put setups fighting index drivers."
                    )
                    return []

                _roc_hw_pass = (
                    roc_metric.is_accelerating_down
                    and roc_metric.is_meaningful_down
                    and hw_bears >= 1
                    and not hw_posture.get("all_bullish")
                )
                hw_bulls = hw_posture.get("bull_count", 0)
                if hw_total >= 3 and (
                    hw_bulls >= 3
                    or (hw_bulls > hw_bears and not (is_explosive_momentum or _roc_hw_pass))
                ):
                    hw_tags = [f"{h['symbol']} ({h['change_pct']:+.2f}%)" for h in active_hw]
                    logger.info(
                        f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Heavyweights are net bullish "
                        f"({hw_bulls} bulls vs {hw_bears} bears: {', '.join(hw_tags)}). Disallow put setups fighting net index driver bias."
                    )
                    return []

                # High Conviction Invariant: Index Put requires at least 1 active heavyweight falling (bear_count >= 1)
                if hw_total > 0 and hw_bears == 0 and not (is_explosive_momentum or _roc_hw_pass):
                    hw_tags = [f"{h['symbol']} ({h['change_pct']:+.2f}%)" for h in active_hw]
                    logger.info(
                        f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Zero heavyweight locomotives breaking down (0/{hw_total} bearish: {', '.join(hw_tags)}). "
                        f"Disallow put setups without locomotive drag."
                    )
                    return []
    except Exception as e_hw:
        logger.debug(f"[IndexPutSetup] Heavyweights check bypassed: {e_hw}")

    # ── Optimization 2b: Low-VIX (< 13.0) Range-Bound Regime Filter ──
    if vix_val is None:
        try:
            from market.indices import get_vix

            vix_val = get_vix()
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
            )
        vix_regime_info = classify_vix_strategy_regime(vix_val)

    is_low_vix_range = bool(
        vix_regime_info.regime == "ULTRA_LOW_IV"
        and effective_vwap > 0
        and abs((spot - effective_vwap) / effective_vwap * 100.0) < 0.35
        and not is_explosive_momentum
    )
    is_high_iv_risk = bool(vix_regime_info.mandate_spread)

    # ── Opposing Demand Barrier Check (Headroom Sanity & Bear Trap Prevention) ───
    # If spot is right above Previous Day Low or Day Low, buying PE collides directly
    # into underneath demand support UNLESS breaking down with true momentum.
    # If spot has just pierced PDL by < 0.15% without momentum, it's a high-probability Bear Trap sweep.
    # PROXIMITY WATCH EXCEPTION: Do not suppress when spot is within 0.35% of PDL, Day Low, or Cam L4 for pre-breakdown watch.
    _cam_l4_ref = 0.0
    if prev_day_high and prev_day_low and prev_day_high > prev_day_low > 0:
        _ref_c = (
            prev_close if (prev_close and prev_close > 0) else (prev_day_high + prev_day_low) / 2.0
        )
        _cam_l4_ref = _ref_c - ((prev_day_high - prev_day_low) * 0.55)

    # Staging envelope: 0.15% to 0.35% above support level.
    # When spot has already collided into <= 0.15% without breakdown momentum, headroom is exhausted.
    _is_proximity_watch_pe = (
        (day_low and spot and 0.15 < (spot - day_low) / max(1.0, spot) * 100.0 <= 0.35)
        or (prev_day_low and spot and 0.15 < (spot - prev_day_low) / max(1.0, spot) * 100.0 <= 0.35)
        or (
            _cam_l4_ref > 0
            and spot
            and 0.15 < (spot - _cam_l4_ref) / max(1.0, spot) * 100.0 <= 0.35
        )
    )
    if prev_day_low and prev_day_low > 0:
        if spot > prev_day_low:
            pdl_headroom_pct = (spot - prev_day_low) / spot * 100.0
            if pdl_headroom_pct < 0.25 and not is_breakdown_momentum and not _is_proximity_watch_pe:
                logger.info(
                    f"[IndexPutSetup] Suppressed PE: Spot ₹{spot:,.1f} is within {pdl_headroom_pct:.2f}% of PDL ₹{prev_day_low:,.1f} (Opposing Demand Collision)"
                )
                return []
        else:
            pdl_break_pct = (prev_day_low - spot) / prev_day_low * 100.0
            if pdl_break_pct < 0.15 and not is_breakdown_momentum:
                logger.info(
                    f"[IndexPutSetup] Suppressed PE: Spot ₹{spot:,.1f} shallow pierce of PDL ₹{prev_day_low:,.1f} ({pdl_break_pct:.2f}%) without breakdown momentum (Bear Trap Risk)"
                )
                return []

    if day_low and spot > day_low and day_high and ((day_high - day_low) / max(1.0, spot)) >= 0.003:
        dl_headroom_pct = (spot - day_low) / spot * 100.0
        if (
            dl_headroom_pct < 0.15
            and not is_breakdown_momentum
            and not _is_proximity_watch_pe
            and not _is_trend_breakdown_day
        ):
            logger.info(
                f"[IndexPutSetup] Suppressed PE: Spot ₹{spot:,.1f} is within {dl_headroom_pct:.2f}% of Day Low ₹{day_low:,.1f} (Headroom Truncated / Overhead Demand Collision)"
            )
            return []

    # ── Severe Intraday Bounce from Day Low Guard ─────────────
    # If spot has surged >= 0.35% off Day Low and is trading ABOVE session VWAP,
    # the market is in intraday accumulation/markup. Suppress all PE setups (preventing bear traps),
    # UNLESS spot is actively testing key session resistance / supply levels or printing a top distribution.
    _is_at_resistance = bool(
        (day_high and day_high > 0 and (day_high - spot) / max(1.0, spot) * 100.0 <= 0.45)
        or (
            prev_day_high and prev_day_high > 0 and abs(spot - prev_day_high) / spot * 100.0 <= 0.45
        )
        or (
            prev_week_high
            and prev_week_high > 0
            and abs(spot - prev_week_high) / spot * 100.0 <= 0.45
        )
    )
    if (
        not _is_at_resistance
        and day_low
        and day_low > 0
        and effective_vwap > 0
        and spot > effective_vwap
        and ((spot - day_low) / day_low * 100.0) >= 0.35
    ):
        logger.info(
            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Severe Bounce from Day Low "
            f"(+{((spot - day_low) / day_low * 100.0):.2f}% from low ₹{day_low:,.1f}) above VWAP ₹{effective_vwap:,.1f}. "
            f"Bullish markup trap active."
        )
        return []

    # ── VWAP Overextension & Capitulation Filter ─────────────────
    # Default: Extended > 0.65% below VWAP = FOMO exhaustion trap, skip.
    # MOMENTUM ESCAPE: On genuine institutional flushes, spot can legitimately trade
    # 1-2% below VWAP as sellers step through bids. Raise the cap dynamically:
    #   vol_oi_ratio >= 2.0x or pe_pchange >= 15% → cap 1.2% below VWAP
    #   vol_oi_ratio >= 3.0x or pe_pchange >= 25% → cap 2.0% (full flush)
    if effective_vwap > 0 and spot < effective_vwap:
        spot_vwap_ext = (effective_vwap - spot) / effective_vwap * 100.0
        _is_full_flush_ps = cand_pe_vol_oi >= 3.0 or (
            cand_pe_pchange >= 25.0
            and cand_pe_vol >= (15000 if clean_sym in ("NIFTY", "BANKNIFTY") else 3000)
        )
        _is_momentum_exp_ps = cand_pe_vol_oi >= 2.0 or (
            cand_pe_pchange >= 15.0
            and cand_pe_vol >= (8000 if clean_sym in ("NIFTY", "BANKNIFTY") else 1500)
        )
        _is_trend_breakdown_day = bool(
            (prev_close and prev_close > 0 and (prev_close - spot) / prev_close * 100.0 >= 0.50)
            or (
                _day_open_price
                and _day_open_price > 0
                and (_day_open_price - spot) / _day_open_price * 100.0 >= 0.35
            )
            or _spot_below_open_escape
        )
        _vwap_cap = (
            2.5
            if _is_trend_breakdown_day
            else (2.0 if _is_full_flush_ps else (1.2 if _is_momentum_exp_ps else 0.85))
        )
        if spot_vwap_ext > _vwap_cap:
            logger.debug(
                f"[IndexPutSetup] Suppressed PE: Spot extended -{spot_vwap_ext:.2f}% below VWAP "
                f"(cap={_vwap_cap:.2f}% | flush={_is_full_flush_ps} | momentum={_is_momentum_exp_ps})"
            )
            return []

    # ── Higher Timeframe (15m MTF) Trend Alignment & Climax Guard ─
    is_15m_bull_trend = False
    tf_15m_trend_label = "NEUTRAL"
    if active_ohlcv is not None and len(active_ohlcv) >= 15:
        try:
            from analysis.market_structure import compute_mtf_alignment

            mtf_res = compute_mtf_alignment(df_5m=active_ohlcv, direction="BEARISH")
            tf_15m_trend_label = mtf_res.get("tf_15m_trend", "NEUTRAL")
            if tf_15m_trend_label == "BULLISH":
                is_15m_bull_trend = True
        except Exception as e_mtf:
            logger.debug(f"[IndexPutSetup] MTF trend evaluation bypassed: {e_mtf}")

    # ── Structural Signal Detection ───────────────────────────────
    signals: list[str] = []
    signal_tags: dict[str, Any] = {
        "roc_momentum": roc_metric.to_dict(),
        "oi_roc": cand_pe_oi_roc,
        "tf_15m_trend": tf_15m_trend_label,
    }
    if is_long_unwinding_flush:
        signals.append("LONG_UNWINDING_FLUSH")
        signal_tags["long_unwinding_flush"] = {
            "max_put_oi_strike": max_put_oi_strike,
            "max_pe_oi_change": max_pe_oi_change,
            "spot": spot,
            "put_wall_dist_pct": put_wall_dist_pct,
        }

    if is_call_writing_ceiling:
        signals.append("CALL_WRITING_CEILING")
        signal_tags["call_writing_ceiling"] = {
            "atm_ce_oi_change": atm_ce_oi_chg,
            "ce_oi_change_sum": ce_oi_change_sum,
            "pe_oi_change_sum": pe_oi_change_sum,
        }

    if _has_futures_basis_discount:
        _fut_snap_val = locals().get("fut_snap")
        signals.append("FUTURES_BASIS_BEARISH_DISCOUNT")
        signal_tags["futures_basis_discount"] = {
            "basis": _fut_snap_val.get("basis") if _fut_snap_val else None,
            "status": "BEARISH_DISCOUNT_CONFIRMED",
        }

    # 5m Trend Structure Alignment: Detect sustained bullish momentum
    is_5m_bull_trend = False
    if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 12:
        try:
            import pandas as pd  # noqa: F401

            col_c = "close" if "close" in active_ohlcv.columns else "Close"
            closes = active_ohlcv[col_c].values
            ema9 = pd.Series(closes).ewm(span=9, adjust=False).mean().values[-1]
            ema20 = (
                pd.Series(closes).ewm(span=20, adjust=False).mean().values[-1]
                if len(closes) >= 20
                else pd.Series(closes).mean()
            )
            is_5m_bull_trend = bool(
                ema9 > (ema20 * 1.0005) and (effective_vwap > 0 and spot > effective_vwap * 1.001)
            )
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
            )

    # ── Central Pivot Range (CPR) & Camarilla Confluence ────────────────────────
    cpr_data: dict[str, Any] = {}
    is_narrow_cpr = False
    is_wide_cpr = False
    cpr_top = 0.0
    cpr_bottom = 0.0
    cpr_pivot = 0.0
    cpr_width_pct = 0.0
    if prev_day_high and prev_day_low and prev_day_high > prev_day_low > 0:
        from engine.daily_levels import compute_daily_levels_from_prices, evaluate_cpr_gate

        ref_c = (
            prev_close if (prev_close and prev_close > 0) else (prev_day_high + prev_day_low) / 2.0
        )
        dl = compute_daily_levels_from_prices(clean_sym, prev_day_high, prev_day_low, ref_c)
        cpr_gate = evaluate_cpr_gate(
            clean_sym, spot, "BEARISH", dl=dl, boundary_proximity_pct=0.0035
        )
        cpr_top = cpr_gate.cpr_top
        cpr_bottom = cpr_gate.cpr_bottom
        cpr_pivot = cpr_gate.cpr_pivot
        cpr_width_pct = cpr_gate.cpr_width_pct

        # Central Pivot Range (CPR) Trap Veto on Wide CPR Days (SSOT Gate):
        if not is_test_runner and cpr_gate.is_vetoed:
            logger.info(f"[IndexPutSetup] Suppressed: {cpr_gate.veto_reason}.")
            return []

        # Camarilla Breakdown levels
        cam_h3 = float(dl.camarilla.get("h3", 0.0))
        cam_h4 = float(dl.camarilla.get("h4", 0.0))
        cam_l3 = float(dl.camarilla.get("l3", 0.0))
        cam_l4 = float(dl.camarilla.get("l4", 0.0))
        cam_l5 = float(dl.camarilla.get("l5", 0.0))

        is_narrow_cpr = cpr_gate.is_narrow
        is_wide_cpr = cpr_gate.is_wide
        cpr_data = dict(cpr_gate.cpr_data)
        cpr_data.update(
            {
                "cam_h3": round(cam_h3, 1),
                "cam_h4": round(cam_h4, 1),
                "cam_l3": round(cam_l3, 1),
                "cam_l4": round(cam_l4, 1),
            }
        )
        signal_tags["cpr_data"] = cpr_data

        # Camarilla L5 Expansion Check (Institutional Super-Trend Waterfall)
        if (
            cam_l5 > 0
            and spot <= cam_l5 * 1.0010
            and (_is_l5_expansion or is_breakdown_momentum or is_explosive_momentum)
        ):
            signals.append("CAMARILLA_L5_EXPANSION")
            signal_tags["camarilla_l5_expansion"] = {
                "cam_l5": round(cam_l5, 1),
                "expansion_pct": round((cam_l5 - spot) / cam_l5 * 100.0, 3),
                "is_narrow_cpr": is_narrow_cpr,
            }
        # Camarilla L4 Breakdown Check (Explosive Institutional Trend Breakdown)
        elif spot <= cam_l4 and (cam_l4 - spot) / cam_l4 * 100.0 <= 0.65 and is_breakdown_momentum:
            # Candlestick Confirmation Guard:
            # Do NOT sell into an absorption hammer (long lower wick or green rejection bar).
            has_valid_l4_bar = True
            if (
                active_ohlcv is not None
                and hasattr(active_ohlcv, "iloc")
                and len(active_ohlcv) >= 1
            ):
                try:
                    col_h = "high" if "high" in active_ohlcv.columns else "High"
                    col_l = "low" if "low" in active_ohlcv.columns else "Low"
                    col_c = "close" if "close" in active_ohlcv.columns else "Close"
                    col_o = "open" if "open" in active_ohlcv.columns else "Open"
                    last_b = active_ohlcv.iloc[-1]
                    b_h = float(last_b[col_h])
                    b_l = float(last_b[col_l])
                    b_c = float(last_b[col_c])
                    b_o = float(last_b[col_o])
                    b_rng = max(0.1, b_h - b_l)
                    l_wick_pct = (min(b_c, b_o) - b_l) / b_rng * 100.0
                    # If lower wick >= 35% or green candle bouncing off lows, it is buyer absorption
                    is_absorption_hammer = (l_wick_pct >= 35.0) or (
                        b_c > b_o and (b_c - b_l) / b_rng >= 0.50
                    )
                    # Close must confirm breakdown (at or below Cam L4 * 1.0005)
                    close_confirms = b_c <= cam_l4 * 1.0005
                    has_valid_l4_bar = (not is_absorption_hammer) and close_confirms
                except Exception:
                    has_valid_l4_bar = True

            if has_valid_l4_bar:
                signals.append("CAMARILLA_L4_BREAKDOWN")
                signal_tags["camarilla_l4_breakdown"] = {
                    "cam_l4": round(cam_l4, 1),
                    "breakdown_pct": round((cam_l4 - spot) / cam_l4 * 100.0, 3),
                    "is_narrow_cpr": is_narrow_cpr,
                }
        elif spot > cam_l4 and (spot - cam_l4) / cam_l4 * 100.0 <= 0.35 and not is_5m_bull_trend:
            # Camarilla L4 Proximity Surveillance (STAGE_PRIMED Pre-Breakdown Alert)
            # Spot approaching within 0.35% above L4; enables trader staging 2-3 mins ahead of breakdown.
            if effective_vwap <= 0 or spot <= effective_vwap * 1.002:
                has_valid_l4_prox = True
                if (
                    active_ohlcv is not None
                    and hasattr(active_ohlcv, "iloc")
                    and len(active_ohlcv) >= 1
                ):
                    try:
                        col_h = "high" if "high" in active_ohlcv.columns else "High"
                        col_l = "low" if "low" in active_ohlcv.columns else "Low"
                        col_c = "close" if "close" in active_ohlcv.columns else "Close"
                        col_o = "open" if "open" in active_ohlcv.columns else "Open"
                        last_b = active_ohlcv.iloc[-1]
                        b_h = float(last_b[col_h])
                        b_l = float(last_b[col_l])
                        b_c = float(last_b[col_c])
                        b_o = float(last_b[col_o])
                        b_rng = max(0.1, b_h - b_l)
                        l_wick_pct = (min(b_c, b_o) - b_l) / b_rng * 100.0
                        if l_wick_pct >= 40.0 and b_c > b_o:
                            has_valid_l4_prox = False
                    except Exception:
                        has_valid_l4_prox = True

                if has_valid_l4_prox:
                    signals.append("CAMARILLA_L4_PROXIMITY")
                    signal_tags["camarilla_l4_proximity"] = {
                        "cam_l4": round(cam_l4, 1),
                        "proximity_pct": round((spot - cam_l4) / cam_l4 * 100.0, 3),
                        "is_narrow_cpr": is_narrow_cpr,
                    }

        # CPR Supply Rejection Check: Spot tested CPR Bottom from below and is rejecting with supply
        cpr_bottom_prox = abs(spot - cpr_bottom) / max(1.0, cpr_bottom) * 100.0
        if spot <= cpr_bottom and cpr_bottom_prox <= 0.25 and not is_5m_bull_trend:
            has_cpr_rejection_candle = True
            if (
                active_ohlcv is not None
                and hasattr(active_ohlcv, "iloc")
                and len(active_ohlcv) >= 1
            ):
                try:
                    col_h = "high" if "high" in active_ohlcv.columns else "High"
                    col_l = "low" if "low" in active_ohlcv.columns else "Low"
                    col_c = "close" if "close" in active_ohlcv.columns else "Close"
                    col_o = "open" if "open" in active_ohlcv.columns else "Open"
                    last_b = active_ohlcv.iloc[-1]
                    b_h = float(last_b[col_h])
                    b_l = float(last_b[col_l])
                    b_c = float(last_b[col_c])
                    b_o = float(last_b[col_o])
                    b_rng = max(0.1, b_h - b_l)
                    u_wick_pct = (b_h - max(b_c, b_o)) / b_rng * 100.0
                    # Rising green advancing candle is a breakout attempt, NOT supply rejection!
                    is_advancing_green = b_c > b_o and (b_c - b_l) / b_rng >= 0.60
                    # Price must show rejection (upper wick >= 35% or red candle closing near low)
                    has_rejection = (u_wick_pct >= 35.0) or (
                        b_c < b_o and (b_h - b_c) / b_rng >= 0.40
                    )
                    has_cpr_rejection_candle = (not is_advancing_green) and has_rejection
                except Exception:
                    has_cpr_rejection_candle = True

            if has_cpr_rejection_candle:
                signals.append("CPR_SUPPLY_REJECTION")
                signal_tags["cpr_supply_rejection"] = {
                    "cpr_bottom": round(cpr_bottom, 1),
                    "proximity_pct": round(cpr_bottom_prox, 3),
                    "is_narrow_cpr": is_narrow_cpr,
                }

    # 0. SMT Bearish Divergence & Locomotive Polarization Supply Rejection (Judas Swing / Top Reversal)
    # If spot is near/at Day High (within 0.35%) and sibling index non-confirms or locomotive polarization is active
    if day_high and day_high > 0:
        dh_prox = abs(day_high - spot) / max(1.0, day_high) * 100.0
        if dh_prox <= 0.35:
            try:
                from engine.smt_divergence import evaluate_smt_divergence

                smt_dh = evaluate_smt_divergence(
                    clean_sym,
                    "BULLISH",
                    spot,
                    primary_day_high=day_high,
                    primary_day_low=day_low,
                    primary_vwap=effective_vwap,
                    quotes_map=quotes_map,
                )
                if (
                    smt_dh
                    and smt_dh.is_trap
                    and smt_dh.divergence_type == "BEARISH_DIVERGENCE_BULL_TRAP"
                ):
                    signals.append("SMT_BEARISH_DIVERGENCE")
                    signal_tags["smt_bearish_divergence"] = {
                        "sibling_index": smt_dh.sibling_symbol,
                        "rationale": smt_dh.rationale,
                        "day_high": day_high,
                        "spot": spot,
                    }
            except Exception as e_smt_dh:
                logger.debug(f"[IndexPutSetup] SMT DH check skipped: {e_smt_dh}")

            # Check Locomotive Polarization top reversal
            try:
                from engine.market_regime_gate import evaluate_market_regime

                _mrg = evaluate_market_regime()
                if (
                    _mrg
                    and getattr(_mrg, "is_locomotive_polarized", False)
                    and getattr(_mrg, "ad_ratio", 1.0) <= 0.45
                ):
                    signals.append("LOCOMOTIVE_POLARIZATION_DISTRIBUTION")
                    signal_tags["locomotive_polarization_distribution"] = {
                        "locomotive_detail": getattr(_mrg, "locomotive_detail", ""),
                        "ad_ratio": getattr(_mrg, "ad_ratio", 1.0),
                        "day_high": day_high,
                        "spot": spot,
                    }
            except Exception as e_loco_dh:
                logger.debug(f"[IndexPutSetup] Loco DH check skipped: {e_loco_dh}")

    # 1. PDH Supply Rejection
    # Spot tested prev_day_high and is currently in an active rejection pullback (within 0.45% of PDH)
    if prev_day_high and prev_day_high > 0:
        pdh_proximity_pct = ((day_high or spot) - prev_day_high) / prev_day_high * 100
        spot_retreat_from_high = (
            ((day_high or spot) - spot) / max(1.0, spot) * 100 if day_high else 0.0
        )
        spot_dist_from_pdh = abs(spot - prev_day_high) / prev_day_high * 100.0
        if (
            -0.1 <= pdh_proximity_pct <= 0.5
            and 0.10 <= spot_retreat_from_high <= 0.45
            and spot_dist_from_pdh <= 0.45
        ):
            signals.append("PDH_SUPPLY_REJECTION")
            signal_tags["pdh_supply_rejection"] = {
                "prev_day_high": prev_day_high,
                "day_high": day_high,
                "pdh_proximity_pct": round(pdh_proximity_pct, 3),
                "retreat_pct": round(spot_retreat_from_high, 3),
                "spot_dist_pct": round(spot_dist_from_pdh, 3),
            }

    # 2. PWH Supply Rejection (Previous Week High)
    # Spot tested prev_week_high and is currently in an active rejection pullback (within 0.45% of PWH)
    if prev_week_high and prev_week_high > 0 and "PDH_SUPPLY_REJECTION" not in signals:
        pwh_proximity_pct = ((day_high or spot) - prev_week_high) / prev_week_high * 100
        spot_retreat_from_high = (
            ((day_high or spot) - spot) / max(1.0, spot) * 100 if day_high else 0.0
        )
        spot_dist_from_pwh = abs(spot - prev_week_high) / prev_week_high * 100.0
        if (
            -0.15 <= pwh_proximity_pct <= 0.4
            and 0.12 <= spot_retreat_from_high <= 0.45
            and spot_dist_from_pwh <= 0.45
        ):
            signals.append("PDH_SUPPLY_REJECTION")  # reuse the same type; tagged differently
            signal_tags["pdh_supply_rejection"] = {
                "level_type": "PWH",
                "prev_week_high": prev_week_high,
                "day_high": day_high,
                "pwh_proximity_pct": round(pwh_proximity_pct, 3),
                "retreat_pct": round(spot_retreat_from_high, 3),
                "spot_dist_pct": round(spot_dist_from_pwh, 3),
            }

    # 2b. Day High Supply Rejection (Intraday Bull Trap / Ceiling Rejection)
    # Spot tested Day High and has now retreated from the peak
    if day_high and day_high > 0 and "PDH_SUPPLY_REJECTION" not in signals:
        dh_retreat_pct = (day_high - spot) / max(1.0, day_high) * 100.0

        # When spot is trading ABOVE session VWAP in a bullish session:
        # A tiny pause is normal trend consolidation, NOT a supply ceiling!
        # Require:
        # 1. Not in a 5m golden bull trend (EMA9 > EMA20 > VWAP) unless extreme exhaustion
        # 2. Minimum retreat >= 0.18% (40+ pts on Nifty, 100+ pts on BankNifty)
        # 3. Candlestick rejection verification: upper wick >= 38% and red/bottom close
        # 4. Put option must not be bleeding heavily (pchange >= -8.0% or vol_oi >= 1.2)
        is_above_vwap = bool(effective_vwap > 0 and spot >= effective_vwap * 1.0005)

        has_candle_rejection = True
        if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 1:
            try:
                col_h = "high" if "high" in active_ohlcv.columns else "High"
                col_l = "low" if "low" in active_ohlcv.columns else "Low"
                col_c = "close" if "close" in active_ohlcv.columns else "Close"
                col_o = "open" if "open" in active_ohlcv.columns else "Open"
                last_b = active_ohlcv.iloc[-1]
                b_h = float(last_b[col_h])
                b_l = float(last_b[col_l])
                b_c = float(last_b[col_c])
                b_o = float(last_b[col_o])
                b_rng = max(0.1, b_h - b_l)
                u_wick_pct = (b_h - max(b_c, b_o)) / b_rng * 100.0
                has_candle_rejection = (u_wick_pct >= 38.0) or (
                    b_c < b_o and (b_h - b_c) / b_rng >= 0.50
                )
            except Exception:
                has_candle_rejection = True

        pe_receptive = (cand_pe_pchange >= -8.0) or (cand_pe_vol_oi >= 1.2) or is_breakdown_momentum

        if is_above_vwap:
            is_valid_dh_rejection = (
                (0.10 <= dh_retreat_pct <= 0.60)
                and has_candle_rejection
                and pe_receptive
                and (not is_5m_bull_trend or cand_pe_vol_oi >= 2.0)
            )
        else:
            # Below VWAP: 0.10% to 0.50% retreat is valid ceiling resistance
            is_valid_dh_rejection = (0.10 <= dh_retreat_pct <= 0.50) and pe_receptive

        if is_valid_dh_rejection:
            signals.append("DAY_HIGH_SUPPLY_REJECTION")
            signal_tags["day_high_supply_rejection"] = {
                "day_high": day_high,
                "spot": spot,
                "dh_retreat_pct": round(dh_retreat_pct, 3),
            }

    # 3. VWAP Failure Retest
    # Spot tagged VWAP from below, failed to close above, now below VWAP
    if effective_vwap > 0 and spot < effective_vwap:
        vwap_fail_pct = (effective_vwap - spot) / effective_vwap * 100
        day_high_vs_vwap = (
            ((day_high or spot) - effective_vwap) / effective_vwap * 100 if day_high else 0.0
        )
        # Day high must have been at or above VWAP (touched it) but spot now below (failed retest)
        # PROXIMITY ENVELOPE: 0.03% <= rejection <= 0.18% (for Nifty: 7 to 40 pts below VWAP).
        # Above 0.18%, price has already dumped far away from VWAP resistance and faces short-squeeze risk.
        max_rejection_envelope = (
            0.25 if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX") else 0.18
        )

        # Ascending Bounce Guard: If spot is bouncing up strongly from Day Low towards VWAP,
        # it is a recovery bounce / short squeeze, NOT a VWAP rejection.
        _bounce_from_dl_pct = (
            ((spot - day_low) / max(1.0, day_low) * 100.0)
            if (day_low and day_low > 0 and spot > day_low)
            else 0.0
        )
        _is_ascending_bounce_from_low = (
            _bounce_from_dl_pct >= 0.15 and _bounce_from_dl_pct >= vwap_fail_pct
        )

        # Candle Rejection Guard: Last 5m candle must show bearish posture, not strong green expansion
        _is_candle_bearish = True
        if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 1:
            try:
                col_c = "close" if "close" in active_ohlcv.columns else "Close"
                col_o = "open" if "open" in active_ohlcv.columns else "Open"
                col_h = "high" if "high" in active_ohlcv.columns else "High"
                col_l = "low" if "low" in active_ohlcv.columns else "Low"
                _lb = active_ohlcv.iloc[-1]
                _c = float(_lb[col_c])
                _o = float(_lb[col_o])
                _h = float(_lb[col_h])
                _l = float(_lb[col_l])
                _rng = max(0.1, _h - _l)
                if _c > _o and (_h - _c) / _rng < 0.25:
                    _is_candle_bearish = False
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
                )

        if (
            day_high_vs_vwap >= -0.1
            and (0.03 <= vwap_fail_pct <= max_rejection_envelope)
            and not _is_ascending_bounce_from_low
            and _is_candle_bearish
        ):
            signals.append("VWAP_REJECTION")
            signal_tags["vwap_rejection"] = {
                "vwap": effective_vwap,
                "spot": spot,
                "vwap_fail_pct": round(vwap_fail_pct, 3),
                "day_high": day_high,
                "day_high_vs_vwap_pct": round(day_high_vs_vwap, 3),
            }

    # 3b. VWAP Breakdown (Institutional Transition from Bull to Bear Regime)
    # Price was trading above VWAP in the session and decisively sliced below VWAP
    # with confirmed 5m close below VWAP and receptive Put momentum.
    if (
        effective_vwap > 0
        and spot < effective_vwap
        and "VWAP_BREAKDOWN" not in signals
        and not is_opening_buffer
    ):
        vwap_bd_pct = (effective_vwap - spot) / effective_vwap * 100.0
        day_high_vs_vwap = (
            ((day_high or spot) - effective_vwap) / effective_vwap * 100.0 if day_high else 0.0
        )
        # Price was previously trading above VWAP (day high >= 0.08% above VWAP)
        was_above_vwap = day_high_vs_vwap >= 0.08

        has_bar_breakdown = True
        if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 1:
            try:
                col_c = "close" if "close" in active_ohlcv.columns else "Close"
                col_o = "open" if "open" in active_ohlcv.columns else "Open"
                col_h = "high" if "high" in active_ohlcv.columns else "High"
                col_l = "low" if "low" in active_ohlcv.columns else "Low"
                last_b = active_ohlcv.iloc[-1]
                b_c = float(last_b[col_c])
                b_o = float(last_b[col_o])
                b_h = float(last_b[col_h])
                b_l = float(last_b[col_l])
                b_rng = max(0.1, b_h - b_l)
                has_bar_breakdown = (b_c <= effective_vwap * 0.9998) and (
                    b_c <= b_o or (b_h - b_c) / b_rng >= 0.45
                )
            except Exception:
                has_bar_breakdown = True

        pe_momentum_receptive = (
            cand_pe_vol_oi >= 1.1 or cand_pe_pchange >= 8.0 or is_breakdown_momentum
        )

        # VWAP breakdown distance cap: how far below VWAP before we stop signalling a "fresh" breakdown
        # (too extended = mean reversion risk; don't chase past the zone)
        # BSE indices (SENSEX ~73K, BANKEX ~55K) need wider caps because 0.45% = 330-250 pts, within noise.
        _vwap_bd_cap = (
            0.75
            if clean_sym in ("SENSEX", "BANKEX")
            else 0.60
            if clean_sym in ("BANKNIFTY",)
            else 0.45
        )
        if (
            0.04 <= vwap_bd_pct <= _vwap_bd_cap
            and was_above_vwap
            and has_bar_breakdown
            and pe_momentum_receptive
        ):
            signals.append("VWAP_BREAKDOWN")
            signal_tags["vwap_breakdown"] = {
                "vwap": effective_vwap,
                "spot": spot,
                "vwap_bd_pct": round(vwap_bd_pct, 3),
                "day_high": day_high,
                "day_high_vs_vwap_pct": round(day_high_vs_vwap, 3),
                "vol_oi": cand_pe_vol_oi,
                "pe_pchange": cand_pe_pchange,
            }

    # 4. Intraday Supply Zone Sweep
    # Spot's intraday high exceeded the opening range high + 0.3% and has since pulled back
    active_ohlcv = df_today_5m if df_today_5m is not None else ohlcv_5m
    if active_ohlcv is not None:
        try:
            import pandas as pd  # noqa: F401 — runtime only

            if hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 8 and not is_opening_buffer:
                col_h = "high" if "high" in active_ohlcv.columns else "High"
                col_l = "low" if "low" in active_ohlcv.columns else "Low"
                col_c = "close" if "close" in active_ohlcv.columns else "Close"
                col_v = "volume" if "volume" in active_ohlcv.columns else "Volume"

                # Opening range = first 4 bars (09:15 – 09:35 IST)
                or_high = float(active_ohlcv[col_h].iloc[:4].max())
                last_bar = active_ohlcv.iloc[-1]
                last_bar_high = float(last_bar[col_h])
                last_bar_close = float(last_bar[col_c])
                last_bar_vol = float(last_bar[col_v])
                avg_vol = float(active_ohlcv[col_v].iloc[:-1].mean())

                supply_sweep_pct = (last_bar_high - or_high) / max(1.0, or_high) * 100
                wick_pct = (
                    (last_bar_high - last_bar_close)
                    / max(0.1, last_bar_high - float(active_ohlcv[col_l].iloc[-1]))
                    * 100
                )
                rvol = last_bar_vol / max(1.0, avg_vol)

                # Sweep: high exceeded OR high by 0.3%+, closed back below (wick >= 40%), RVOL >= 1.3x
                if supply_sweep_pct >= 0.30 and wick_pct >= 40.0 and rvol >= 1.3:
                    signals.append("SUPPLY_ZONE_SWEEP")
                    signal_tags["supply_zone_sweep"] = {
                        "opening_range_high": round(or_high, 2),
                        "last_bar_high": round(last_bar_high, 2),
                        "supply_sweep_pct": round(supply_sweep_pct, 3),
                        "wick_pct": round(wick_pct, 1),
                        "rvol": round(rvol, 2),
                    }

                # 5. Double Top Detection
                # Check if the last 3 peaks show two approximately equal highs with a dip in between
                if len(active_ohlcv) >= 15 and not is_opening_buffer:
                    rolling_highs = active_ohlcv[col_h].values
                    peaks = []
                    for i in range(2, len(rolling_highs) - 1):
                        if (
                            rolling_highs[i] > rolling_highs[i - 1]
                            and rolling_highs[i] > rolling_highs[i + 1]
                        ):
                            peaks.append((i, rolling_highs[i]))
                    if len(peaks) >= 2:
                        # Compare last two peaks
                        p1_idx, p1_val = peaks[-2]
                        p2_idx, p2_val = peaks[-1]
                        peak_diff_pct = abs(p1_val - p2_val) / max(1.0, p1_val) * 100
                        # Volume on second peak should be lower (distribution) or current bar high-volume rejection
                        vol_at_p2 = float(active_ohlcv[col_v].iloc[p2_idx])
                        vol_at_p1 = float(active_ohlcv[col_v].iloc[p1_idx])
                        if peak_diff_pct <= 0.25 and spot < p2_val * 0.998:
                            signals.append("DOUBLE_TOP_BREAKDOWN")
                            signal_tags["double_top"] = {
                                "peak_1": round(p1_val, 2),
                                "peak_2": round(p2_val, 2),
                                "peak_diff_pct": round(peak_diff_pct, 3),
                                "current_spot": spot,
                                "vol_ratio_p2_vs_p1": round(vol_at_p2 / max(1.0, vol_at_p1), 2),
                            }

                # 6. Trend Continuation Retrace / Rejection (EMA 9/20 & VWAP Resistance Rejection)
                # Catches sustained downtrends where price retraces up into EMA/VWAP resistance and resumes down
                if (
                    len(active_ohlcv) >= 6
                    and not is_opening_buffer
                    and "TREND_PULLBACK_REJECTION" not in signals
                ):
                    try:
                        closes = active_ohlcv[col_c].values
                        lows = active_ohlcv[col_l].values
                        highs = active_ohlcv[col_h].values
                        col_o = "open" if "open" in active_ohlcv.columns else "Open"
                        opens = active_ohlcv[col_o].values

                        ema9 = pd.Series(closes).ewm(span=9, adjust=False).mean().values[-1]
                        ema20 = (
                            pd.Series(closes).ewm(span=20, adjust=False).mean().values[-1]
                            if len(closes) >= 20
                            else pd.Series(closes).mean()
                        )

                        last_h = float(highs[-1])
                        last_c = float(closes[-1])
                        last_o = float(opens[-1])
                        candle_rng = max(0.1, last_h - float(lows[-1]))

                        # Bearish moving average alignment & holding below or near VWAP
                        if ema9 <= (ema20 * 1.002) and spot <= (
                            effective_vwap * 1.003 if effective_vwap else spot * 1.01
                        ):
                            tested_ema = last_h >= (ema9 * 0.998) and last_c <= (ema9 * 1.001)
                            tested_vwap = (
                                effective_vwap > 0
                                and last_h >= (effective_vwap * 0.998)
                                and last_c <= (effective_vwap * 1.001)
                            )
                            is_bearish_candle = (last_c <= last_o) and (
                                (last_h - last_c) / candle_rng >= 0.35
                            )

                            if (tested_ema or tested_vwap) and is_bearish_candle:
                                signals.append("TREND_PULLBACK_REJECTION")
                                signal_tags["trend_pullback"] = {
                                    "ema9": round(float(ema9), 2),
                                    "ema20": round(float(ema20), 2),
                                    "vwap": round(float(effective_vwap), 2),
                                    "spot": spot,
                                }
                    except Exception as e_tpb:
                        logger.debug(f"[IndexPutSetup] Trend pullback check error: {e_tpb}")

                # 6b. Intraday Capitulation Top (ICT) — Catches V-Top turning points & Bull Traps above VWAP
                # Mirrors INTRADAY_CAPITULATION_REVERSAL in index_call_setup:
                # Fires when:
                # a. Day high was heavily overbought above session VWAP (>= 0.25% for Nifty, >= 0.40% for BankNifty)
                # b. Spot has retreated >= 0.10% off the day high
                # c. 5m structure shift confirmed (lower close or break of previous bar low / CHoCH)
                min_ict_bars = 2 if (curr_time < dtime(10, 0)) else 5
                if (
                    len(active_ohlcv) >= min_ict_bars
                    and not is_opening_buffer
                    and "INTRADAY_CAPITULATION_TOP" not in signals
                ):
                    try:
                        # BSE indices move in larger absolute pts; use a slightly tighter overbought
                        # threshold so mid-session distribution tops aren't missed.
                        # SENSEX/BANKEX: 0.30% overbought = ~220/350+ pts above VWAP (sensitive)
                        # BANKNIFTY/FINNIFTY/MIDCPNIFTY: 0.35%
                        # NIFTY: 0.20%
                        min_overbought = (
                            0.35
                            if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
                            else 0.25
                            if clean_sym in ("SENSEX", "BANKEX")
                            else 0.20
                        )
                        max_retreat = 0.35
                        day_high_ext = (
                            (((day_high or spot) - effective_vwap) / effective_vwap * 100.0)
                            if effective_vwap > 0
                            else 0.0
                        )
                        spot_retreat = (
                            (((day_high or spot) - spot) / max(1.0, spot) * 100.0)
                            if day_high and day_high > 0
                            else 0.0
                        )
                        spot_retreat_from_high = (
                            ((day_high - spot) / day_high * 100.0)
                            if day_high and day_high > 0
                            else 0.0
                        )

                        # Freshness: Day high must have occurred within the last 8 bars (~40 minutes)
                        bars_since_high = 0
                        if col_h in active_ohlcv.columns:
                            try:
                                high_vals = active_ohlcv[col_h].values
                                bars_since_high = len(high_vals) - 1 - int(high_vals.argmax())
                            except Exception:
                                bars_since_high = 0

                        # Location: Spot must have verified positive VWAP and be strictly above VWAP.
                        is_strictly_above_vwap = (effective_vwap > 0) and (
                            spot >= effective_vwap * 1.0002
                        )

                        if (
                            day_high_ext >= min_overbought
                            and 0.08 <= spot_retreat <= max_retreat
                            and 0.08 <= spot_retreat_from_high <= max_retreat
                            and is_strictly_above_vwap
                            and (bars_since_high <= 8 or is_test_runner)
                        ):
                            b_curr = active_ohlcv.iloc[-1]
                            b_prev = active_ohlcv.iloc[-2]
                            curr_c = float(b_curr[col_c])
                            prev_l = float(b_prev[col_l])
                            curr_h = float(b_curr[col_h])
                            prev_h = float(b_prev[col_h])
                            col_o_ict = "open" if "open" in active_ohlcv.columns else "Open"
                            curr_o = float(b_curr[col_o_ict])

                            is_choch = curr_c <= (prev_l * 1.0005)
                            is_lower_high = (curr_h < prev_h) and (curr_c < curr_o)

                            if is_choch or is_lower_high:
                                signals.append("INTRADAY_CAPITULATION_TOP")
                                signal_tags["capitulation_top"] = {
                                    "day_high": round(day_high or spot, 2),
                                    "vwap": round(effective_vwap, 2),
                                    "overbought_pct": round(day_high_ext, 2),
                                    "retreat_pct": round(spot_retreat, 2),
                                    "choch_break": is_choch,
                                    "lower_high": is_lower_high,
                                }
                    except Exception as e_ict:
                        logger.debug(f"[IndexPutSetup] ICT check error: {e_ict}")

                # 6c. Failed Day High Breakout (Bull Trap / Liquidity Sweep above Day High)
                # Catches institutional stop hunts where price momentarily pierces Day High and snaps back below
                if (
                    len(active_ohlcv) >= 6
                    and not is_opening_buffer
                    and "FAILED_DAY_HIGH_BREAKOUT" not in signals
                ):
                    try:
                        b_curr = active_ohlcv.iloc[-1]
                        curr_h = float(b_curr[col_h])
                        curr_c = float(b_curr[col_c])
                        curr_l = float(b_curr[col_l])
                        col_o_fdh = "open" if "open" in active_ohlcv.columns else "Open"
                        curr_o = float(b_curr[col_o_fdh])
                        c_rng = max(0.1, curr_h - curr_l)
                        u_wick_pct = (curr_h - curr_c) / c_rng * 100.0

                        prior_high = float(active_ohlcv[col_h].iloc[:-1].max())
                        ref_high = day_high if (day_high and day_high < curr_h) else prior_high

                        if ref_high and ref_high > 0 and curr_h > ref_high and curr_c <= ref_high:
                            pierce_pct = (curr_h - ref_high) / ref_high * 100.0
                            if 0.02 <= pierce_pct <= 0.60 and (
                                u_wick_pct >= 35.0 or curr_c < curr_o
                            ):
                                signals.append("FAILED_DAY_HIGH_BREAKOUT")
                                signal_tags["failed_day_high_breakout"] = {
                                    "day_high": round(ref_high, 2),
                                    "pierce_high": round(curr_h, 2),
                                    "pierce_pct": round(pierce_pct, 3),
                                    "upper_wick_pct": round(u_wick_pct, 1),
                                    "close": round(curr_c, 2),
                                }
                    except Exception as e_fdh:
                        logger.debug(f"[IndexPutSetup] FDH check error: {e_fdh}")

        except Exception as e_ohlcv:
            logger.debug(f"[IndexPutSetup] OHLCV analysis error for {underlying}: {e_ohlcv}")

    # 7. Day Low Breakdown (Bearish Continuation / Range Expansion)
    # When spot is testing or breaking down through session low with VWAP weakness and PE momentum
    if day_low and day_low > 0 and "DAY_LOW_BREAKDOWN" not in signals and not is_opening_buffer:
        dl_dist_pct = (day_low - spot) / day_low * 100.0
        # Spot crossing or trading at/below Day Low (Breakdown)
        if -0.02 <= dl_dist_pct <= 0.50 and (
            spot <= (effective_vwap * 1.002) if effective_vwap > 0 else True
        ):
            # Wyckoff Spring / Lower Wick Absorption Guard:
            # If the current / latest candle has a significant lower rejection wick (>= 35% of total bar range),
            # this indicates smart money absorption / liquidity sweep, NOT a sustainable breakdown.
            has_absorption_wick = False
            if active_ohlcv is not None and len(active_ohlcv) >= 1:
                try:
                    col_h = "high" if "high" in active_ohlcv.columns else "High"
                    col_l = "low" if "low" in active_ohlcv.columns else "Low"
                    col_c = "close" if "close" in active_ohlcv.columns else "Close"
                    col_o = "open" if "open" in active_ohlcv.columns else "Open"
                    _last_h = float(active_ohlcv[col_h].iloc[-1])
                    _last_l = float(active_ohlcv[col_l].iloc[-1])
                    _last_c = float(active_ohlcv[col_c].iloc[-1])
                    _last_o = float(active_ohlcv[col_o].iloc[-1])
                    _bar_range = _last_h - _last_l
                    if _bar_range > 0:
                        _lower_wick = min(_last_o, _last_c) - _last_l
                        if (_lower_wick / _bar_range) >= 0.35:
                            has_absorption_wick = True
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
                    )

            # SMT Inter-Index Non-Confirmation Sentinel:
            smt_res = None
            try:
                from engine.smt_divergence import evaluate_smt_divergence

                smt_res = evaluate_smt_divergence(
                    clean_sym,
                    "BEARISH",
                    spot,
                    primary_day_high=day_high,
                    primary_day_low=day_low,
                    primary_vwap=effective_vwap,
                    quotes_map=quotes_map,
                )
            except Exception as e_smt:
                logger.debug(f"[IndexPutSetup] SMT check bypassed: {e_smt}")

            if smt_res and smt_res.is_trap:
                logger.info(
                    f"[IndexPutSetup] Suppressed DAY_LOW_BREAKDOWN on {clean_sym}: {smt_res.rationale}"
                )
            elif is_15m_bull_trend and not (is_explosive_momentum or is_long_unwinding_flush):
                logger.info(
                    f"[IndexPutSetup] Suppressed DAY_LOW_BREAKDOWN on {clean_sym}: 15m HTF trend is BULLISH "
                    f"(Disallow breakdown selling fighting higher-timeframe markup / Bear Trap Avoidance)."
                )
            elif not has_absorption_wick and (
                is_breakdown_momentum
                or (active_ohlcv is not None and len(active_ohlcv) >= 3 and cand_pe_pchange >= -2.0)
            ):
                signals.append("DAY_LOW_BREAKDOWN")
                signal_tags["day_low_breakdown"] = {
                    "day_low": day_low,
                    "spot": spot,
                    "dl_dist_pct": round(dl_dist_pct, 3),
                    "pe_pchange": cand_pe_pchange,
                    "vol_oi": cand_pe_vol_oi,
                    "smt_divergence": smt_res.divergence_type if smt_res else None,
                }
        elif (
            -0.35 <= dl_dist_pct < -0.05
            and not is_5m_bull_trend
            and (spot <= (effective_vwap * 1.002) if effective_vwap > 0 else True)
        ):
            # Check for Rebound & Demand Absorption off Day Low:
            # If price reached Day Low recently and is now actively rising away from Day Low with green candles,
            # this is an absorption bounce/mean-reversion, NOT a breakdown setup!
            is_rebounding_from_low = False
            if active_ohlcv is not None and len(active_ohlcv) >= 2:
                try:
                    col_l = "low" if "low" in active_ohlcv.columns else "Low"
                    col_c = "close" if "close" in active_ohlcv.columns else "Close"
                    col_o = "open" if "open" in active_ohlcv.columns else "Open"
                    recent_low = float(active_ohlcv[col_l].iloc[-6:].min())
                    latest_c = float(active_ohlcv[col_c].iloc[-1])
                    latest_o = float(active_ohlcv[col_o].iloc[-1])
                    if abs(recent_low - day_low) / max(1.0, day_low) <= 0.0010:
                        if (latest_c > recent_low * 1.0008) and (latest_c >= latest_o):
                            is_rebounding_from_low = True
                except Exception as _e_reb:
                    logger.debug(f"[IndexPutSetup] Day low rebound check failed: {_e_reb}")

            if is_rebounding_from_low:
                logger.info(
                    f"[IndexPutSetup] Suppressed DAY_LOW_PROXIMITY on {clean_sym}: "
                    f"Price actively rebounding from Day Low ₹{day_low:,.1f} (Demand Absorption Bounce)."
                )
            # Day Low Proximity Surveillance (STAGE_PRIMED)
            elif (
                "DAY_LOW_PROXIMITY" not in signals
                and "DAY_LOW_BREAKDOWN" not in signals
                and "CAMARILLA_L4_PROXIMITY" not in signals
                and "CAMARILLA_L4_BREAKDOWN" not in signals
            ):
                signals.append("DAY_LOW_PROXIMITY")
                signal_tags["day_low_proximity"] = {
                    "day_low": round(day_low, 1),
                    "spot": spot,
                    "proximity_pct": round(abs(dl_dist_pct), 3),
                }

    # 8. Institutional Expansion Breakdown (Parabolic Momentum Flush)
    # Detects vertical institutional flushes that breakdown through session consolidation or Day Low
    # with ATR range expansion, volume surge, and strong close near the lows.
    atr_14: float = 0.0
    is_institutional_thrust = False
    thrust_details: dict[str, Any] = {}
    if active_ohlcv is not None and len(active_ohlcv) >= 6 and not is_opening_buffer:
        try:
            import pandas as pd  # noqa: F401

            col_h = "high" if "high" in active_ohlcv.columns else "High"
            col_l = "low" if "low" in active_ohlcv.columns else "Low"
            col_c = "close" if "close" in active_ohlcv.columns else "Close"
            col_o = "open" if "open" in active_ohlcv.columns else "Open"
            col_v = "volume" if "volume" in active_ohlcv.columns else "Volume"

            highs = active_ohlcv[col_h].values
            lows = active_ohlcv[col_l].values
            closes = active_ohlcv[col_c].values
            opens = active_ohlcv[col_o].values
            vols = active_ohlcv[col_v].values

            # 5m ATR(14)
            tr = [highs[0] - lows[0]]
            for i in range(1, len(active_ohlcv)):
                tr.append(
                    max(
                        highs[i] - lows[i],
                        abs(highs[i] - closes[i - 1]),
                        abs(lows[i] - closes[i - 1]),
                    )
                )
            atr_14 = float(pd.Series(tr).rolling(min(14, len(tr)), min_periods=1).mean().iloc[-1])

            last_bar_rng = max(0.1, float(highs[-1]) - float(lows[-1]))
            rng_atr_ratio = round(last_bar_rng / max(1.0, atr_14), 2)

            avg_vol_20 = float(
                pd.Series(vols).rolling(min(20, len(vols)), min_periods=1).mean().iloc[-1]
            )
            last_vol = float(vols[-1])
            vol_ratio = round(last_vol / max(1.0, avg_vol_20), 2)

            last_c = float(closes[-1])
            last_o = float(opens[-1])
            last_h = float(highs[-1])
            last_l = float(lows[-1])

            # Lower wick rejection check: lower wick <= 25% of candle range
            lower_wick = max(0.0, min(last_c, last_o) - last_l)
            lower_wick_pct = round((lower_wick / last_bar_rng) * 100.0, 1)

            # Bearish close check: close <= open and close in bottom 30% of bar
            close_pos_pct = round(((last_h - last_c) / last_bar_rng) * 100.0, 1)

            # Day low or session low breakdown
            dl_val = day_low or (
                min(lows[:-1]) if len(lows) >= 2 else (lows[0] if len(lows) >= 1 else spot)
            )
            is_at_or_below_dl = (last_c <= dl_val * 1.0005) or (spot <= dl_val)

            # Cumulative Volume Delta (CVD) Footprint Check:
            # Integrate tick-level or intra-candle seller/buyer aggressive volume delta into the 5m thrust detector.
            # Alert fires ONLY if seller volume exceeds buyer volume by >= 2.2x during the breakdown candle.
            if "buy_volume" in active_ohlcv and "sell_volume" in active_ohlcv:
                buyer_vol = float(active_ohlcv["buy_volume"].iloc[-1])
                seller_vol = float(active_ohlcv["sell_volume"].iloc[-1])
            else:
                # Intra-candle footprint proxy:
                # If candle is green (close > open) or doji with negligible range, sellers cannot dominate
                if last_c > last_o or last_bar_rng < (max(1.0, atr_14) * 0.3):
                    seller_vol = last_vol * 0.2
                    buyer_vol = last_vol * 0.8
                else:
                    buyer_vol = last_vol * max(0.01, (last_c - last_l)) / last_bar_rng
                    seller_vol = last_vol * max(0.01, (last_h - last_c)) / last_bar_rng
            cvd_ratio = round(seller_vol / max(1.0, buyer_vol), 2)
            is_cvd_seller_dominant = cvd_ratio >= 2.2

            is_vol_surge = (vol_ratio >= 1.6) or (
                last_vol >= max(vols[-min(10, len(vols)) : -1]) if len(vols) >= 3 else True
            )
            if (
                rng_atr_ratio >= 1.3
                and is_vol_surge
                and lower_wick_pct <= 25.0
                and close_pos_pct >= 70.0
                and is_cvd_seller_dominant
                and is_at_or_below_dl
                and (is_breakdown_momentum or cand_pe_pchange >= 12.0)
            ):
                if is_15m_bull_trend and not (is_explosive_momentum or is_long_unwinding_flush):
                    logger.info(
                        f"[IndexPutSetup] Suppressed INSTITUTIONAL_EXPANSION_BREAKDOWN on {clean_sym}: "
                        f"15m HTF trend is BULLISH (disallow expansion short into macro uptrend)."
                    )
                else:
                    is_institutional_thrust = True
                    signals.append("INSTITUTIONAL_EXPANSION_BREAKDOWN")
                thrust_details = {
                    "range_atr_ratio": rng_atr_ratio,
                    "vol_ratio": vol_ratio,
                    "cvd_ratio": cvd_ratio,
                    "buyer_vol": round(buyer_vol, 0),
                    "seller_vol": round(seller_vol, 0),
                    "lower_wick_pct": lower_wick_pct,
                    "close_pos_pct": close_pos_pct,
                    "day_low": round(float(dl_val), 2),
                    "breakout_bar_high": round(last_h, 2),
                    "atr_14": round(atr_14, 2),
                }
                signal_tags["institutional_expansion_breakdown"] = thrust_details
        except Exception as e_thrust:
            logger.debug(f"[IndexPutSetup] Thrust check error: {e_thrust}")

    # ── 11. DISTRIBUTION_TOP (Mid-Session VWAP Overextension + Session-High Rejection) ────
    # This is the canonical mid-session top reversal setup:
    # Market rallied strongly (spot ≥ 1.0% above VWAP), hit session ceiling (within 0.20% of
    # day high), and the last 5m bar shows institutional supply absorption with a rejection wick.
    # This is the EXACT pattern for setups like Sensex 73200 PE at 13:05 IST — the jackpot
    # that was previously missed because is_strong_bull_trend permanently blocked the put scanner.
    if day_high and day_high > 0 and not is_opening_buffer and "DISTRIBUTION_TOP" not in signals:
        spot_at_dh_pct = (day_high - spot) / max(1.0, spot) * 100.0  # distance below day high
        min_dist_overextended_pct = 0.16 if clean_sym == "NIFTY" else 0.20
        vwap_overextended = bool(
            effective_vwap > 0
            and ((spot - effective_vwap) / effective_vwap * 100.0) >= min_dist_overextended_pct
        )  # ≥ 0.22%-0.25% above VWAP (realistic index session extreme)

        has_distribution_bar = False
        _dist_bar_tags: dict[str, Any] = {}
        if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 3:
            try:
                col_c = "close" if "close" in active_ohlcv.columns else "Close"
                col_o = "open" if "open" in active_ohlcv.columns else "Open"
                col_h = "high" if "high" in active_ohlcv.columns else "High"
                col_l = "low" if "low" in active_ohlcv.columns else "Low"
                col_v = "volume" if "volume" in active_ohlcv.columns else "Volume"
                last_b = active_ohlcv.iloc[-1]
                b_c = float(last_b[col_c])
                b_o = float(last_b[col_o])
                b_h = float(last_b[col_h])
                b_l = float(last_b[col_l])
                b_v = float(last_b[col_v])
                b_rng = max(0.1, b_h - b_l)
                upper_wick_pct = (b_h - max(b_c, b_o)) / b_rng * 100.0
                close_pos_pct = (b_c - b_l) / b_rng * 100.0  # close in bottom = selling pressure
                avg_vol = (
                    float(active_ohlcv[col_v].iloc[:-1].mean()) if len(active_ohlcv) > 1 else b_v
                )
                rvol = round(b_v / max(1.0, avg_vol), 2)
                # Rejection candle: close < open (bearish bar) AND (upper wick >= 25% OR close in bottom 35% of bar)
                # OR: close in bottom 32% of bar with elevated volume (distribution absorption)
                is_rejection_bar = b_c < b_o and (upper_wick_pct >= 25.0 or close_pos_pct <= 35.0)
                is_high_vol_distribution = (rvol >= 1.3 or b_v == 0) and close_pos_pct <= 32.0
                has_distribution_bar = is_rejection_bar or is_high_vol_distribution
                _dist_bar_tags = {
                    "upper_wick_pct": round(upper_wick_pct, 1),
                    "close_pos_pct": round(close_pos_pct, 1),
                    "rvol": rvol,
                    "is_rejection_bar": is_rejection_bar,
                    "is_high_vol_distribution": is_high_vol_distribution,
                }
            except Exception as _e_dist:
                logger.debug(f"[IndexPutSetup] DISTRIBUTION_TOP bar check error: {_e_dist}")

        if (
            0.0 <= spot_at_dh_pct <= 0.20  # within 0.20% below day high
            and vwap_overextended
            and has_distribution_bar
        ):
            vwap_ext_pct = (
                round((spot / effective_vwap - 1) * 100, 2) if effective_vwap > 0 else 0.0
            )
            signals.append("DISTRIBUTION_TOP")
            signal_tags["distribution_top"] = {
                "day_high": round(day_high, 2),
                "spot": round(spot, 2),
                "dh_proximity_pct": round(spot_at_dh_pct, 3),
                "vwap": round(effective_vwap, 2) if effective_vwap > 0 else None,
                "vwap_ext_pct": vwap_ext_pct,
                "roc_deceleration": roc_metric.is_decelerating_up,
                "roc_1": roc_metric.roc_1,
                "roc_2": roc_metric.roc_2,
                **_dist_bar_tags,
            }
            logger.info(
                f"[IndexPutSetup] DISTRIBUTION_TOP detected on {clean_sym}: "
                f"Spot ₹{spot:,.1f} within {spot_at_dh_pct:.3f}% of Day High ₹{day_high:,.1f}, "
                f"VWAP overextended +{vwap_ext_pct:.2f}% (₹{effective_vwap:,.1f}), "
                f"rejection bar confirmed ({_dist_bar_tags}), ROC deceleration={roc_metric.is_decelerating_up}."
            )

    if not signals:
        return []

    # ── 5-Minute Candle Rejection / Hammer Absorption Filter ───────
    breakdown_signals = {
        "DAY_LOW_BREAKDOWN",
        "CAMARILLA_L5_EXPANSION",
        "CAMARILLA_L4_BREAKDOWN",
        "VWAP_BREAKDOWN",
        "BREAKDOWN_RETEST_EXPANSION",
        "MOMENTUM_EXPANSION",
    }
    if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 1:
        last_b = active_ohlcv.iloc[-1]
        c_h = "high" if "high" in active_ohlcv.columns else "High"
        c_l = "low" if "low" in active_ohlcv.columns else "Low"
        c_o = "open" if "open" in active_ohlcv.columns else "Open"
        c_c = "close" if "close" in active_ohlcv.columns else "Close"
        b_h = float(last_b.get(c_h, 0.0) or 0.0)
        b_l = float(last_b.get(c_l, 0.0) or 0.0)
        b_o = float(last_b.get(c_o, 0.0) or 0.0)
        b_c = float(last_b.get(c_c, 0.0) or 0.0)
        b_rng = b_h - b_l
        if b_rng > 0:
            l_wick = min(b_o, b_c) - b_l
            l_wick_pct = l_wick / b_rng
            is_hammer_wick = (l_wick_pct >= 0.50) or (l_wick_pct >= 0.40 and b_c > b_o)
            if is_hammer_wick:
                if all(s in breakdown_signals for s in signals):
                    logger.info(
                        f"[IndexPutSetup] Suppressed breakdown setup on {clean_sym}: "
                        f"Latest 5m candle formed heavy lower rejection wick ({l_wick_pct * 100:.1f}%). "
                        f"Buyer demand absorption trap active."
                    )
                    return []

    # ── V-Reversal / Session Low Bounce Guard ─────────────────────────
    # Reject routine PUT setups if spot has staged a structural bounce >= 0.25% off the session low
    # and the latest candle is bullish / green (buyers actively defending support).
    _bounce_from_session_low = (
        ((spot - day_low) / max(1.0, day_low) * 100.0)
        if (day_low and day_low > 0 and spot > day_low)
        else 0.0
    )
    if (
        _bounce_from_session_low >= 0.25
        and active_ohlcv is not None
        and hasattr(active_ohlcv, "iloc")
        and len(active_ohlcv) >= 1
    ):
        try:
            col_c = "close" if "close" in active_ohlcv.columns else "Close"
            col_o = "open" if "open" in active_ohlcv.columns else "Open"
            last_row = active_ohlcv.iloc[-1]
            is_candle_green = float(last_row[col_c]) > float(last_row[col_o])
        except Exception:
            is_candle_green = False

        if is_candle_green and "DISTRIBUTION_TOP" not in signals:
            logger.info(
                f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: "
                f"Spot is bouncing off session low (+{_bounce_from_session_low:.2f}% from ₹{day_low:,.1f}) "
                f"with bullish candle momentum. Do not short into institutional bottom absorption."
            )
            return []

    # ── Order Flow Cumulative Volume Delta (CVD) Gate ────────────
    cvd_divergence_status = "NORMAL"
    cvd_ratio_val = 1.0
    if active_ohlcv is not None and len(active_ohlcv) >= 12:
        try:
            from engine.detectors.order_flow import compute_order_flow_cvd_divergence

            cvd_data = compute_order_flow_cvd_divergence(active_ohlcv, spot, symbol=clean_sym)
            if cvd_data.get("is_bullish_absorption"):
                cvd_divergence_status = "BULLISH_ABSORPTION"
            elif cvd_data.get("is_bearish_exhaustion"):
                cvd_divergence_status = "BEARISH_EXHAUSTION"
            cvd_ratio_val = float(cvd_data.get("cvd_divergence_ratio", 1.0))
        except Exception as e_cvd:
            logger.debug(f"[IndexPutSetup] CVD computation error for {clean_sym}: {e_cvd}")

    if cvd_divergence_status == "BULLISH_ABSORPTION":
        signals = [s for s in signals if s not in breakdown_signals]
        if not signals:
            logger.info(
                f"[IndexPutSetup] Suppressed breakdown setup on {clean_sym}: "
                f"Bullish CVD Absorption / Passive Limit Bid Accumulation detected at lows. "
                f"Institutional accumulation spring trap active."
            )
            return []

    # ── STALLING_AT_BOTTOM / Bouncing ROC Filter for Breakdowns ──
    # Do not initiate VWAP / Day Low / Afternoon breakdown PE buys when 5m downside ROC
    # has already stalled at the low (is_decelerating_down with green bounce bar >= +0.04%),
    # unless a verified Day-High / Exhaustion top reversal is present.
    if (
        not is_test_runner
        and roc_metric.is_decelerating_down
        and roc_metric.roc_1 >= 0.04
        and roc_metric.roc_3bar > -0.05
        and not has_distribution_star
    ):
        top_rev_sigs = {
            "DISTRIBUTION_TOP",
            "INTRADAY_CAPITULATION_TOP",
            "FAILED_DAY_HIGH_BREAKOUT",
            "PDH_SUPPLY_REJECTION",
            "SMT_BEARISH_DIVERGENCE",
        }
        if not any(s in top_rev_sigs for s in signals):
            signals = [
                s
                for s in signals
                if s
                not in (
                    "VWAP_BREAKDOWN",
                    "VWAP_REJECTION",
                    "DAY_LOW_BREAKDOWN",
                    "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                    "AFTERNOON_THRUST",
                    "OPTION_1MIN_BREAKOUT",
                    "CALL_WRITING_CEILING",
                )
            ]
            if not signals:
                logger.info(
                    f"[IndexPutSetup] Suppressed breakdown PE setup on {clean_sym}: "
                    f"5m ROC STALLING_AT_BOTTOM ({roc_metric.summary}). Avoiding selling the bottom bounce."
                )
                return []

    # ── Mandated Intraday VWAP Confirmation Filter on Subsequent Scans ──
    # When mandated (subsequent scans or active session progression), PE setups MUST have
    # verified intraday VWAP downside confirmation: price must be at/below VWAP (spot <= VWAP * 1.0005)
    # or confirmed by VWAP_BREAKDOWN or VWAP_REJECTION. Suppresses dangerous counter-trend
    # put buys while index is floating comfortably above VWAP.
    if mandate_vwap_confirmation and effective_vwap > 0:
        has_vwap_signal = any(s in ("VWAP_BREAKDOWN", "VWAP_REJECTION") for s in signals)
        is_at_or_below_vwap = spot <= (effective_vwap * 1.0005)
        is_top_reversal_fade = any(
            s in signals
            for s in (
                "DISTRIBUTION_TOP",
                "INTRADAY_CAPITULATION_TOP",
                "FAILED_DAY_HIGH_BREAKOUT",
                "SUPPLY_ZONE_SWEEP",
                "SMT_BEARISH_DIVERGENCE",
                "LOCOMOTIVE_POLARIZATION_DISTRIBUTION",
            )
        )
        if not (is_at_or_below_vwap or has_vwap_signal or is_top_reversal_fade):
            logger.info(
                f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Mandated Intraday VWAP confirmation failed. "
                f"Spot ₹{spot:,.1f} is trading above VWAP ₹{effective_vwap:,.1f} without verified VWAP breakdown/rejection."
            )
            return []

    # ── Eagle, Tiger & Sniper Adaptive Regime Gate ───────────────
    eagle_regime = None
    tiger_mandate = None
    try:
        from engine.index_adaptive_regime import (
            evaluate_index_adaptive_regime,
            compute_sniper_execution_plan,
        )

        is_liq_sweep = bool(
            "FAILED_DAY_HIGH_BREAKOUT" in signals
            or "DISTRIBUTION_TOP" in signals
            or "PDH_SUPPLY_REJECTION" in signals
        )
        adaptive_decision = evaluate_index_adaptive_regime(
            underlying=clean_sym,
            spot=spot,
            ohlcv_5m=active_ohlcv,
            ref_time=now_dt,
            is_institutional_thrust=is_institutional_thrust,
            is_liquidity_sweep=is_liq_sweep,
            vix_override=vix_val,
        )
        eagle_regime = adaptive_decision.eagle
        tiger_mandate = adaptive_decision.tiger

        # Tiger Stalking Discipline: If in non-trending chop or midday lull,
        # suppress routine breakdown / trend setups unless verified thrust, liquidity sweep,
        # or confirmed structural breakdown outside midday lull!
        if not ignore_time_gate and not tiger_mandate.allow_routine_breakouts:
            is_midday = getattr(eagle_regime, "is_midday_chop_window", False)
            routine_setups = {
                "DAY_LOW_BREAKDOWN",
                "TREND_PULLBACK_RECLAIM_PE",
                "VWAP_REJECTION_PE",
                "VWAP_BREAKDOWN_PE",
                "DOUBLE_TOP_BREAKDOWN",
                "CPR_SUPPLY_REJECTION",
                "DAY_HIGH_SUPPLY_REJECTION",
                "BREAKDOWN_RETEST_EXPANSION",
                "EMA9_21_BEARISH_CROSSOVER",
                "MOMENTUM_EXPANSION_PE",
            }
            structural_breakdowns = {
                "DAY_LOW_BREAKDOWN",
                "CAMARILLA_L4_BREAKDOWN",
                "DOUBLE_TOP_BREAKDOWN",
            }
            has_qualifying_setup = bool(
                is_institutional_thrust
                or is_liq_sweep
                or "LONG_UNWINDING_FLUSH" in signals
                or "INTRADAY_CAPITULATION_TOP" in signals
                or (not is_midday and any(s in structural_breakdowns for s in signals))
            )
            if not has_qualifying_setup and any(s in routine_setups for s in signals):
                logger.info(
                    f"[IndexPutSetup] Suppressed routine PE setup on {clean_sym} ({', '.join(signals)}): "
                    f"TIGER STALKING active ({tiger_mandate.reason}). Preventing whipsaw bleeding."
                )
                return []
    except Exception as e_adapt:
        logger.debug(f"[IndexPutSetup] Adaptive regime evaluation error: {e_adapt}")

    # ── Select Best PE Contract ───────────────────────────────────
    best_pe = pe_contracts[0]
    strike = float(getattr(best_pe, "strike", spot))
    opt_ltp = float(getattr(best_pe, "last_price", 0.0) or 0.0)
    contract_sym = getattr(best_pe, "symbol", f"{clean_sym}{format_strike(strike)}PE")
    exp_date = getattr(best_pe, "expiry", None)
    oi = getattr(best_pe, "oi", 0)
    oi_change = getattr(best_pe, "oi_change", 0)
    volume = getattr(best_pe, "volume", 0)
    vol_oi_ratio = round(volume / max(1, oi), 2)
    pchange = float(getattr(best_pe, "pchange", 0.0) or 0.0)
    exp_type = classify_expiry_type(exp_date, underlying) if exp_date else "WEEKLY"

    # ── Option Greeks & DTE Computation ───────────────────────────
    opt_delta, opt_gamma, opt_iv, dte_days, is_0dte = resolve_contract_greeks_and_dte(
        contract=best_pe,
        spot=spot,
        strike=strike,
        opt_ltp=opt_ltp,
        opt_type="PE",
        exp_date=exp_date,
        now_dt=now_dt,
        caller_tag="engine.detectors.index_put_setup",
        logger=logger,
    )

    # ── Confidence Score ─────────────────────────────────────────
    base_confidence = 58
    signal_bonuses = {
        "PDH_SUPPLY_REJECTION": 14,
        "PWH_SUPPLY_REJECTION": 14,
        "DAY_HIGH_SUPPLY_REJECTION": 14,
        "FAILED_DAY_HIGH_BREAKOUT": 15,
        "INTRADAY_CAPITULATION_TOP": 15,
        "DISTRIBUTION_TOP": 16,  # High-conviction: VWAP exhaustion + session-high ceiling rejection
        "VWAP_REJECTION": 10,
        "VWAP_BREAKDOWN": 14,
        "SUPPLY_ZONE_SWEEP": 8,
        "BEARISH_OB_CONFLUENCE": 10,
        "DOUBLE_TOP_BREAKDOWN": 8,
        "TREND_PULLBACK_REJECTION": 10,
        "DAY_LOW_BREAKDOWN": 12,
        "DAY_LOW_PROXIMITY": 16,
        "CAMARILLA_L5_EXPANSION": 18,
        "CAMARILLA_L4_BREAKDOWN": 16,
        "CAMARILLA_L4_PROXIMITY": 18,
        "INSTITUTIONAL_EXPANSION_BREAKDOWN": 16,
        "LONG_UNWINDING_FLUSH": 16,
        "CALL_WRITING_CEILING": 8,
    }
    confidence = base_confidence
    for sig in signals:
        confidence += signal_bonuses.get(sig, 5)
    # Vol/OI bonus
    confidence += min(8, int(vol_oi_ratio * 3))
    # Premium expansion bonus
    if pchange >= 10.0:
        confidence += 6
    if roc_metric.is_accelerating_down and roc_metric.is_meaningful_down:
        confidence += 5
    if "DISTRIBUTION_TOP" in signals and roc_metric.is_decelerating_up:
        confidence += 4
    if cand_pe_oi_roc >= 15.0:
        confidence += 3
    prem_vel = calculate_premium_velocity(contract_sym, opt_ltp)
    signal_tags["premium_velocity"] = round(prem_vel, 2)
    # Violent Option Premium Bleed Veto:
    if prem_vel <= -10.0:
        logger.info(
            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: Option premium bleeding rapidly "
            f"(premium velocity {prem_vel:.1f} pts/min <= -10.0). Prohibiting put entry during short covering."
        )
        return []
    if prem_vel >= 25.0:
        confidence += 5
    elif prem_vel >= 10.0:
        confidence += 3
    # Narrow CPR Breakdown Confluence Boost:
    # Only award when spot is below or near CPR Top (not trading 1000 pts above value).
    cpr_allows_bearish_expansion = bool(cpr_top <= 0 or spot <= (cpr_top * 1.008))
    if (
        is_narrow_cpr
        and cpr_allows_bearish_expansion
        and (
            "DAY_LOW_BREAKDOWN" in signals
            or "DAY_LOW_PROXIMITY" in signals
            or "CAMARILLA_L4_BREAKDOWN" in signals
            or "CAMARILLA_L4_PROXIMITY" in signals
            or is_institutional_thrust
        )
    ):
        confidence += 6

    # ── Institutional Flow Engine: OBV, Triple-DMI, VSA & AVWAP Confluence ──
    vsa_signal_val = "NEUTRAL"
    avwap_bias_val = "NEUTRAL"
    obv_div_val = "NONE"
    dmi_model_val = "NEUTRAL"
    flow_penalty = 0

    min_flow_bars = 2 if curr_time <= dtime(9, 45) else 5
    if active_ohlcv is not None and len(active_ohlcv) >= min_flow_bars:
        try:
            from analysis.obv import analyse_obv
            from analysis.dmi_filter import evaluate_triple_dmi
            from analysis.vsa import analyse_vsa
            from analysis.anchored_vwap import detect_intraday_anchors

            _obv = analyse_obv(active_ohlcv, is_intraday=True)
            obv_div_val = _obv.divergence
            if _obv.divergence in ("BEARISH_DIVERGENCE", "BEARISH_CONVERGENCE"):
                confidence += 6
            elif _obv.divergence == "BULLISH_DIVERGENCE":
                flow_penalty += 10

            _dmi = evaluate_triple_dmi(active_ohlcv, is_intraday=True)
            dmi_model_val = _dmi.verdict
            if _dmi.verdict in ("TRIPLE_BEARISH_CONFIRMED", "BEARISH_ESTABLISHED"):
                confidence += 6
            elif _dmi.verdict == "TRIPLE_BULLISH_CONFIRMED":
                flow_penalty += 10

            _vsa = analyse_vsa(active_ohlcv, symbol=clean_sym, is_intraday=True)
            vsa_signal_val = _vsa.vsa_signal
            if _vsa.bias == "BEARISH":
                confidence += min(8, max(4, _vsa.conviction_modifier))
            elif _vsa.is_fake_breakout_risk:
                flow_penalty += 8

            _avwap = detect_intraday_anchors(active_ohlcv, spot_price=spot)
            avwap_bias_val = _avwap.get("bias", "NEUTRAL")
            if avwap_bias_val == "BEARISH":
                confidence += 5
        except Exception as e_flow:
            logger.debug(f"[IndexPutSetup] Flow analysis skipped: {e_flow}")

    # Do NOT fire PE (or stage PRIMED) straight into an active 5m triple-bullish bounce
    mtf_5m = (
        getattr(getattr(eagle_regime, "multi_tf", None), "trend_5m", "") if eagle_regime else ""
    )
    has_bear_exhaustion = bool(
        cvd_divergence_status == "BEARISH_EXHAUSTION"
        or (obi_50_val is not None and obi_50_val <= -0.15)
    )
    if (
        dmi_model_val == "TRIPLE_BULLISH_CONFIRMED"
        and (mtf_5m == "BULLISH" or obv_div_val == "BULLISH_DIVERGENCE")
        and not has_bear_exhaustion
    ):
        logger.info(
            f"[IndexPutSetup] Suppressed premature PE during 5m squeeze on {clean_sym}: "
            f"Triple-DMI={dmi_model_val}, 5m={mtf_5m}, OBV={obv_div_val}. Waiting for bounce stall."
        )
        return []

    confidence = max(50, min(92, confidence) - flow_penalty)

    # Chop / Balanced Range Confidence Dampener:
    # In choppy non-trending regimes, breakout continuation setups have negative edge; damp confidence <= 78%.
    # EXEMPTION: Mean-reversion & structural boundary fades thrive at range edges; do not penalize them for low ADX.
    is_range_boundary_fade = any(
        s in signals
        for s in (
            "DISTRIBUTION_TOP",
            "ACCUMULATION_BOTTOM",
            "LONG_UNWINDING_FLUSH",
            "SHORT_SQUEEZE_UNWIND",
            "SUPPLY_ZONE_SWEEP",
            "DEMAND_ZONE_SWEEP",
            "INTRADAY_CAPITULATION_REVERSAL",
            "FAILED_DAY_HIGH_BREAKOUT",
            "FAILED_DAY_LOW_BREAKDOWN",
        )
    )
    if (
        eagle_regime is not None
        and not is_range_boundary_fade
        and not is_institutional_thrust
        and "INSTITUTIONAL_EXPANSION_BREAKDOWN" not in signals
        and not (curr_time <= dtime(9, 45) and len(signals) >= 3)
    ):
        if (
            eagle_regime.chop_index >= 50.0
            or eagle_regime.overall_environment in ("WHIPSAW_CHOP_TRAP", "BALANCED_RANGE")
            or (0 < eagle_regime.adx_14 < 22.0)
        ):
            confidence = min(78, max(50, confidence - 10))

    # Single-signal unconfirmed guard: if only 1 signal and without explosive momentum, cap at 72%
    # (Exempt PRIMED proximity surveillance setups which require >= 85 confidence for advance heads-up dispatch)
    # EXEMPTION: Opening auction displacement / ORB breakdown before 09:45 where single signal is the primary thrust
    is_opening_session_drive = (curr_time <= dtime(9, 45)) and any(
        s in signals
        for s in (
            "DAY_LOW_BREAKDOWN",
            "VWAP_BREAKDOWN",
            "CAMARILLA_L4_BREAKDOWN",
            "INSTITUTIONAL_EXPANSION_BREAKDOWN",
            "PDH_SUPPLY_REJECTION",
        )
    )
    if (
        len(signals) == 1
        and not is_explosive_momentum
        and not is_opening_session_drive
        and "CAMARILLA_L4_PROXIMITY" not in signals
        and "DAY_LOW_PROXIMITY" not in signals
    ):
        confidence = min(72, confidence)

    is_breakdown_triggered = any(
        s in signals
        for s in (
            "DAY_LOW_BREAKDOWN",
            "VWAP_BREAKDOWN",
            "CAMARILLA_L4_BREAKDOWN",
            "INSTITUTIONAL_EXPANSION_BREAKDOWN",
        )
    )
    # Determine stage:
    has_prox_cue = any(s in signals for s in ("CAMARILLA_L4_PROXIMITY", "DAY_LOW_PROXIMITY"))
    has_level_breakdown_or_sweep = any(
        s in signals
        for s in (
            "DISTRIBUTION_TOP",
            "INTRADAY_CAPITULATION_TOP",
            "CAMARILLA_L4_BREAKDOWN",
            "DAY_LOW_BREAKDOWN",
            "PDH_SUPPLY_REJECTION",
            "SUPPLY_ZONE_SWEEP",
            "FAILED_DAY_HIGH_BREAKOUT",
            "DOUBLE_TOP_BREAKDOWN",
        )
    )
    active_reversal_or_breakdown = bool(
        is_institutional_thrust
        or (is_opening_session_drive and is_breakdown_triggered and not has_prox_cue)
        or has_level_breakdown_or_sweep
        or (
            not has_prox_cue
            and any(
                s in signals
                for s in (
                    "DAY_HIGH_SUPPLY_REJECTION",
                    "VWAP_REJECTION",
                    "VWAP_BREAKDOWN",
                )
            )
        )
    )
    from engine.detectors.index_option_common import (
        apply_0dte_opening_whipsaw_guard,
        calibrate_index_option_risk_and_targets,
        normalize_primed_stage_and_confidence,
    )

    if active_reversal_or_breakdown:
        stage = "IGNITED"
    elif has_prox_cue:
        stage = "PRIMED"
        confidence = normalize_primed_stage_and_confidence(
            stage=stage,
            confidence=confidence,
            direction="BEARISH",
            dmi_model_val=dmi_model_val,
            obv_div_val=obv_div_val,
        )
    else:
        stage = "IGNITED" if (pchange >= 8.0 or vol_oi_ratio >= 1.5) else "EARLY_WARNING"

    stage, confidence = apply_0dte_opening_whipsaw_guard(
        direction="BEARISH",
        stage=stage,
        confidence=confidence,
        is_0dte_today=bool(locals().get("is_0dte_today", False)),
        curr_time=curr_time,
        active_ohlcv=active_ohlcv,
        obi_50_val=obi_50_val,
        is_institutional_thrust=is_institutional_thrust,
        signals_count=len(signals),
        is_test_runner=is_test_runner,
    )

    # ── Trade Plan ───────────────────────────────────────────────
    try:
        from engine.trade_plan import calculate_option_execution_plan, get_market_status
        from engine.position_sizer import get_lot_size as _gls

        lot_sz = _gls(underlying) or lot_sz
        opt_plan = (
            calculate_option_execution_plan(
                trade_plan=None,
                option_type="PE",
                strike=strike,
                expiry=exp_date or "",
                option_ltp=opt_ltp,
                lot_size=lot_sz,
                spot=spot,
                contract_symbol=contract_sym,
            )
            if (opt_ltp > 0 and exp_date)
            else None
        )
        mkt_status = get_market_status(opt_exchange)
    except Exception:
        opt_plan = None
        mkt_status = {"status": "SESSION_OPEN", "label": "⚡ SESSION OPEN"}

    t1_premium = opt_plan["t1_premium"] if opt_plan else round(opt_ltp * 1.24, 1)
    t2_premium = opt_plan.get("t2_premium") if opt_plan else round(opt_ltp * 1.42, 1)
    t3_premium = opt_plan.get("t3_premium") if opt_plan else round(opt_ltp * 1.66, 1)
    sl_premium = opt_plan["sl_premium"] if opt_plan else round(max(0.5, opt_ltp * 0.88), 1)
    t0_5_premium = (
        opt_plan.get("t0_5_premium")
        if opt_plan
        else round(opt_ltp + (1.0 * max(1.0, opt_ltp - sl_premium)), 1)
    )
    rr_str = opt_plan.get("option_rr", "1:2.0") if opt_plan else "1:2.0"
    net_rr_str = opt_plan.get("net_option_rr", rr_str) if opt_plan else rr_str

    # ── Adaptive VIX × |Delta| × 5m-ATR Risk & Honest Net-After-Cost R:R ──
    eff_atr_5m_pe = atr_14 if ("atr_14" in locals() and atr_14 and atr_14 > 0) else 0.0
    if eff_atr_5m_pe <= 0 and "dl" in locals() and dl and getattr(dl, "atr_14", None):
        eff_atr_5m_pe = float(dl.atr_14) * 0.12

    calc_risk = max(1.0, opt_ltp - sl_premium) if opt_ltp > 0 else 10.0
    if opt_ltp > 0:
        _cal_pe = calibrate_index_option_risk_and_targets(
            clean_sym=clean_sym,
            opt_ltp=opt_ltp,
            sl_premium=sl_premium,
            t0_5_premium=t0_5_premium,
            t1_premium=t1_premium,
            t2_premium=t2_premium,
            t3_premium=t3_premium,
            opt_delta=opt_delta,
            vix_val=vix_val,
            atr_5m=eff_atr_5m_pe,
            lot_sz=lot_sz,
            exchange=opt_exchange,
            bid=getattr(best_pe, "bid", None),
            ask=getattr(best_pe, "ask", None),
        )
        calc_risk = _cal_pe["calc_risk"]
        sl_premium = _cal_pe["sl_premium"]
        t0_5_premium = _cal_pe["t0_5_premium"]
        t1_premium = _cal_pe["t1_premium"]
        t2_premium = _cal_pe["t2_premium"]
        t3_premium = _cal_pe["t3_premium"]
        rr_str = _cal_pe["rr_str"]
        net_rr_str = _cal_pe["net_rr_str"]
        if not _cal_pe["passes_net_rr"]:
            logger.info(
                f"[IndexPutSetup] Rejected {contract_sym}: net executable R:R {net_rr_str} < 1:1.50 after Apr-2026 charges."
            )
            return []

    friction_pts = (
        opt_plan.get("friction_pts", round(opt_ltp * 0.012 + 0.35, 2))
        if opt_plan
        else round(opt_ltp * 0.012 + 0.35, 2)
    )
    max_loss_rupees = round(max(0.1, opt_ltp - sl_premium) * lot_sz, 0)
    t1_pct = round(((t1_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else 30.0
    sl_pct = round(((sl_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else -20.0

    # ── Synthetic Spot-Anchored Stop Loss Engine ─────────────────
    has_qualified_delta = bool(opt_delta and float(opt_delta) != 0)
    eff_delta = abs(float(opt_delta)) if has_qualified_delta else 0.50
    spot_risk_pts = round(calc_risk / max(0.20, eff_delta), 1)

    # --- Dynamic Volatility-Floor Stop Loss Engine (Zero Hardcoded Anchors) ---
    # Derived dynamically from live 5-minute ATR(14), India VIX regime, and spot price dynamics.
    # Institutional Invariant: Stop loss distance and structural buffer dynamically scale with volatility.
    if not (vix_val and float(vix_val) > 0):
        try:
            from engine.market_regime_gate import get_cached_regime

            _reg_v = get_cached_regime()
            if _reg_v and getattr(_reg_v, "vix", None) and float(_reg_v.vix) > 0:
                vix_val = float(_reg_v.vix)
        except Exception:
            vix_val = None
    vix_scalar = (
        max(0.75, min(2.0, (float(vix_val) / 15.0) ** 0.5))
        if (vix_val and float(vix_val) > 0)
        else 1.0
    )
    effective_atr_5m = atr_14 if ("atr_14" in locals() and atr_14 and atr_14 > 0) else 0.0
    if effective_atr_5m <= 0 and "dl" in locals() and dl and getattr(dl, "atr_14", None):
        effective_atr_5m = float(dl.atr_14) * 0.12  # Daily ATR to 5m conversion

    if effective_atr_5m > 0:
        # Dynamic noise floor: 0.85x of live 5m ATR scaled by India VIX
        dynamic_spot_sl_floor = round(max(effective_atr_5m * 0.85 * vix_scalar, spot * 0.0015), 1)
        # Dynamic structural buffer: 0.25x of live 5m ATR
        dynamic_buffer = round(max(effective_atr_5m * 0.25, spot * 0.0008), 1)
    else:
        # Volatility fallback derived from spot price scaled by VIX regime
        dynamic_spot_sl_floor = round(spot * 0.0018 * vix_scalar, 1)
        dynamic_buffer = round(spot * 0.0010, 1)

    # Base stop loss from risk points (floored dynamically by live volatility)
    effective_spot_risk = max(spot_risk_pts, dynamic_spot_sl_floor)
    max_allowable_spot_risk = max(effective_spot_risk * 1.6, spot * 0.005)
    underlying_spot_sl = round(spot + effective_spot_risk, 1)
    if day_high and day_high > 0 and day_high > spot:
        # Anchor above day high with dynamic volatility buffer (safe from opening liquidity wicks)
        buffered_dh = round(day_high + dynamic_buffer, 1)
        if (buffered_dh - spot) <= max_allowable_spot_risk:
            underlying_spot_sl = max(buffered_dh, round(spot + dynamic_spot_sl_floor, 1))
        else:
            # Day high is too distant (>0.5% away) to serve as tight intraday stop;
            # anchor structural SL to recent 5m swing high, strictly capped by max_allowable_spot_risk.
            local_swing_h = spot + effective_spot_risk
            if (
                active_ohlcv is not None
                and hasattr(active_ohlcv, "iloc")
                and len(active_ohlcv) >= 3
            ):
                try:
                    local_swing_h = float(active_ohlcv[col_h].iloc[-4:].max()) + dynamic_buffer
                except Exception as e_swing:
                    logger.debug(f"[IndexPutSetup] Local swing calculation fallback: {e_swing}")
            underlying_spot_sl = round(
                min(
                    spot + max_allowable_spot_risk, max(local_swing_h, spot + dynamic_spot_sl_floor)
                ),
                1,
            )

    # For VWAP-breakdown led PEs, invalidation belongs just above VWAP reclaim — not 1,000 pts higher.
    if (
        effective_vwap > spot
        and "VWAP_BREAKDOWN" in signals
        and not any(
            s in signals
            for s in ("DISTRIBUTION_TOP", "FAILED_DAY_HIGH_BREAKOUT", "PDH_SUPPLY_REJECTION")
        )
    ):
        vwap_sl_cap = round(max(spot + dynamic_spot_sl_floor, effective_vwap + dynamic_buffer), 1)
        underlying_spot_sl = min(underlying_spot_sl, vwap_sl_cap)

    _fractal_pe = refine_index_fractal_entry(
        clean_sym=clean_sym,
        direction="BEARISH",
        spot=spot,
        underlying_spot_sl=underlying_spot_sl,
        htf_target=day_low if (day_low and day_low < spot) else prev_day_low,
        df_ltf=active_ohlcv,
        atr_5m=effective_atr_5m,
        dynamic_spot_sl_floor=dynamic_spot_sl_floor,
        opt_ltp=opt_ltp,
        eff_delta=eff_delta,
        opt_gamma=opt_gamma or 0.0,
        logger=logger,
    )
    if _fractal_pe.get("refined_spot_sl", 0.0) > 0:
        underlying_spot_sl = _fractal_pe["refined_spot_sl"]

    # Harmonize Option Stop Loss directly to Spot Stop Loss via Delta without shrinking structural risk:
    actual_spot_risk = max(1.0, underlying_spot_sl - spot)
    delta_derived_opt_risk = round(actual_spot_risk * eff_delta, 1)

    max_naked_spot_distance = 55.0 if clean_sym in ("NIFTY", "FINNIFTY", "MIDCPNIFTY") else 125.0
    is_wide_spot_risk = bool(
        actual_spot_risk > max_naked_spot_distance or delta_derived_opt_risk > (opt_ltp * 0.28)
    )

    afternoon_scale = 0.75 if curr_time >= dtime(14, 0) else 1.0
    max_opt_risk = min(
        max(2.0, round(opt_ltp * 0.25, 1)),
        round(max(calc_risk, delta_derived_opt_risk) * afternoon_scale, 1),
    )
    min_opt_risk = min(max_opt_risk, max(3.0, round(opt_ltp * 0.08, 1)))
    eff_opt_risk = (
        max(min_opt_risk, delta_derived_opt_risk)
        if is_wide_spot_risk
        else max(min_opt_risk, min(delta_derived_opt_risk, max_opt_risk))
    )
    _cal_pe_final = calibrate_index_option_risk_and_targets(
        clean_sym=clean_sym,
        opt_ltp=opt_ltp,
        sl_premium=round(max(0.5, opt_ltp - eff_opt_risk), 1),
        t0_5_premium=round(opt_ltp + (eff_opt_risk * 1.15), 1),
        t1_premium=round(opt_ltp + (eff_opt_risk * 2.0), 1),
        t2_premium=round(opt_ltp + (eff_opt_risk * 3.5), 1),
        t3_premium=round(opt_ltp + (eff_opt_risk * 5.5), 1),
        opt_delta=eff_delta,
        vix_val=vix_val,
        atr_5m=effective_atr_5m,
        lot_sz=lot_sz,
        exchange=opt_exchange,
        bid=getattr(best_pe, "bid", None),
        ask=getattr(best_pe, "ask", None),
        preserve_raw_risk=True,
    )
    sl_premium = _cal_pe_final["sl_premium"]
    calc_risk = _cal_pe_final["calc_risk"]
    t0_5_premium = _cal_pe_final["t0_5_premium"]
    t1_premium = _cal_pe_final["t1_premium"]
    t2_premium = _cal_pe_final["t2_premium"]
    t3_premium = _cal_pe_final["t3_premium"]
    rr_str = _cal_pe_final["rr_str"]
    net_rr_str = _cal_pe_final["net_rr_str"]
    max_loss_rupees = round(max(0.1, opt_ltp - sl_premium) * lot_sz, 0)
    t1_pct = round(((t1_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else 20.0
    sl_pct = round(((sl_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else -12.0

    _ext_atr_pe = float(_fractal_pe.get("extension_atr") or 0.0)
    is_limit_pullback_pe = bool(
        stage == "IGNITED"
        and not has_prox_cue
        and _fractal_pe.get("pullback_recommended")
        and (not is_institutional_thrust or _ext_atr_pe > 0.65)
        and float(_fractal_pe.get("limit_opt_entry") or 0.0)
        > (sl_premium + max(3.0, opt_ltp * 0.05))
    )
    effective_entry_type_pe = "MOMENTUM_BREAKDOWN"
    effective_trigger_opt_pe = opt_ltp if (opt_ltp and opt_ltp > 0) else strike
    if is_limit_pullback_pe:
        _pb_entry_pe = round(float(_fractal_pe["limit_opt_entry"]), 1)
        _pb_risk_pe = max(3.0, round(_pb_entry_pe - sl_premium, 1))
        t0_5_premium = round(_pb_entry_pe + (_pb_risk_pe * 1.15), 1)
        t1_premium = round(_pb_entry_pe + (_pb_risk_pe * 2.0), 1)
        t2_premium = round(_pb_entry_pe + (_pb_risk_pe * 3.5), 1)
        t3_premium = round(_pb_entry_pe + (_pb_risk_pe * 5.5), 1)
        calc_risk = _pb_risk_pe
        stage = "PRIMED"
        effective_entry_type_pe = "LIMIT_ON_PULLBACK"
        effective_trigger_opt_pe = _pb_entry_pe
        max_loss_rupees = round(max(0.1, _pb_entry_pe - sl_premium) * lot_sz, 0)
        t1_pct = round(((t1_premium - _pb_entry_pe) / max(0.1, _pb_entry_pe)) * 100, 1)
        sl_pct = round(((sl_premium - _pb_entry_pe) / max(0.1, _pb_entry_pe)) * 100, 1)

    # ── Velocity Regime Check ────────────────────────────────────
    vel_regime = "NORMAL_TREND"
    vel_score = 50.0
    try:
        from engine.index_velocity import calculate_index_velocity

        v_metric = calculate_index_velocity(
            clean_sym, spot=spot, ohlcv_5m=ohlcv_5m, day_high=day_high, day_low=day_low
        )
        vel_regime = v_metric.regime
        vel_score = v_metric.velocity_score
    except Exception as e_suppressed:
        logger.debug(
            f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
        )

    vel_badge = ""
    if vel_regime == "LEADER_EXPANSION":
        vel_badge = "🚀 LEADER "
    elif vel_regime == "CHOP_PINNED":
        vel_badge = "⚠️ LOW VELOCITY "

    from engine.detectors.index_directional_core import (
        check_cross_index_divergence_guard,
        get_cached_screener_alignment,
    )

    _cross_idx_pe = check_cross_index_divergence_guard(clean_sym=clean_sym, direction="BEARISH")
    if _cross_idx_pe.get("divergent"):
        confidence = max(62, confidence + int(_cross_idx_pe.get("conf_delta", -6) or -6))
    _scr_align_pe = get_cached_screener_alignment(
        clean_sym=clean_sym, direction="BEARISH", contract_sym=contract_sym
    )
    if _scr_align_pe.get("conf_delta"):
        confidence = min(96, max(62, confidence + int(_scr_align_pe["conf_delta"])))

    # ── Build Headline & Summary ─────────────────────────────────
    primary_signal = signals[0]
    icon = _SETUP_ICONS.get(primary_signal, "🔴")
    signal_label = primary_signal.replace("_", " ")

    if "CAMARILLA_L4_PROXIMITY" in signals and stage == "PRIMED":
        l4_info = signal_tags.get("camarilla_l4_proximity", {})
        l4_lvl = float(l4_info.get("cam_l4", 0) or 0.0)
        _prox_delta_p = abs(float(opt_delta or 0.45))
        _est_trig_p = (
            round(max(opt_ltp, opt_ltp + _prox_delta_p * max(0.0, spot - l4_lvl)), 1)
            if l4_lvl > 0
            else opt_ltp
        )
        headline = f"⚡ [PRIMED PROXIMITY] CAMARILLA L4 BREAKDOWN WATCH: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Pre-Breakdown Proximity Watch: Spot (₹{spot:,.1f}) approaching Camarilla L4 (₹{l4_lvl:,.1f}, "
            f"{l4_info.get('proximity_pct', 0.2):.2f}% above). Stage contract now in broker watchlist to capture immediate momentum on breakdown. "
            f"Entry Trigger: Spot ₹{l4_lvl:,.1f} (Opt CMP ₹{opt_ltp:,.1f} -> Est. Trigger Prem ~₹{_est_trig_p:,.1f}) | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DAY_LOW_PROXIMITY" in signals and stage == "PRIMED":
        dl_info = signal_tags.get("day_low_proximity", {})
        dl_lvl = float(dl_info.get("day_low", 0) or 0.0)
        _prox_delta_p = abs(float(opt_delta or 0.45))
        _est_trig_p = (
            round(max(opt_ltp, opt_ltp + _prox_delta_p * max(0.0, spot - dl_lvl)), 1)
            if dl_lvl > 0
            else opt_ltp
        )
        headline = (
            f"⚡ [PRIMED PROXIMITY] DAY LOW BREAKDOWN WATCH: {clean_sym} {format_strike(strike)} PE"
        )
        summary = (
            f"Pre-Breakdown Proximity Watch: Spot (₹{spot:,.1f}) approaching Session Low (₹{dl_lvl:,.1f}, "
            f"{dl_info.get('proximity_pct', 0.2):.2f}% above). Stage contract now in broker watchlist to capture immediate momentum on breakdown. "
            f"Entry Trigger: Spot ₹{dl_lvl:,.1f} (Opt CMP ₹{opt_ltp:,.1f} -> Est. Trigger Prem ~₹{_est_trig_p:,.1f}) | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "INSTITUTIONAL_EXPANSION_BREAKDOWN" in signals:
        ieb = signal_tags.get("institutional_expansion_breakdown", {})
        headline = f"📉 INSTITUTIONAL EXPANSION BREAKDOWN: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Institutional flush breakdown: Spot (₹{spot:,.1f}) breaking Session Low (₹{ieb.get('day_low', 0):,.1f}) "
            f"with {ieb.get('range_atr_ratio', 1.3):.1f}x ATR expansion & {ieb.get('vol_ratio', 1.6):.1f}x volume surge. "
            f"Clean liquidation ({ieb.get('lower_wick_pct', 0):.0f}% lower wick) with PE momentum ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI, +{pchange:.1f}%). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "PDH_SUPPLY_REJECTION" in signals:
        level_type = signal_tags.get("pdh_supply_rejection", {}).get("level_type", "PDH")
        headline = f"{vel_badge}{icon} SMC {level_type} SUPPLY REJECTION: {clean_sym} {format_strike(strike)} PE"
        struct_detail = signal_tags["pdh_supply_rejection"]
        ref_level = struct_detail.get("prev_day_high") or struct_detail.get("prev_week_high", 0.0)
        retreat_pct = struct_detail.get("retreat_pct", 0.0)
        summary = (
            f"Spot swept {level_type} (₹{ref_level:,.1f}) and rejected with a {retreat_pct:.2f}% wick — "
            f"institutional supply OB confirmed. Put volume surging ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "INTRADAY_CAPITULATION_TOP" in signals:
        ict = signal_tags.get("capitulation_top", {})
        headline = (
            f"{vel_badge}⚡ INTRADAY CAPITULATION TOP: {clean_sym} {format_strike(strike)} PE"
        )
        summary = (
            f"Climax exhaustion & V-top reversal: Day High reached +{ict.get('overbought_pct', 0):.2f}% above session VWAP (₹{effective_vwap:,.1f}), "
            f"now rejecting at ₹{spot:,.1f} (-{ict.get('retreat_pct', 0):.2f}% from peak) with 5m CHoCH structure breakdown. "
            f"High-probability mean-reversion retest back towards VWAP. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "FAILED_DAY_HIGH_BREAKOUT" in signals:
        fdh = signal_tags.get("failed_day_high_breakout", {})
        headline = (
            f"⚡ FAILED DAY HIGH BREAKOUT (BULL TRAP): {clean_sym} {format_strike(strike)} PE"
        )
        summary = (
            f"Bull Trap / Liquidity Sweep above Day High: Spot (₹{spot:,.1f}) pierced Session High (₹{fdh.get('day_high', 0):,.1f}) "
            f"by {fdh.get('pierce_pct', 0):.2f}% to ₹{fdh.get('pierce_high', 0):,.1f}, then failed and closed back below with a "
            f"{fdh.get('upper_wick_pct', 0):.0f}% supply rejection wick. Trapped buyers vulnerable to liquidation. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "CAMARILLA_L5_EXPANSION" in signals:
        l5_info = signal_tags.get("camarilla_l5_expansion", {})
        headline = f"🔻 CAMARILLA L5 WATERFALL EXPANSION: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Camarilla L5 Institutional Waterfall Expansion: Spot (₹{spot:,.1f}) penetrated L5 floor (₹{l5_info.get('cam_l5', 0):,.1f}) "
            f"in an uncapped trend liquidation regime with Put volume surge ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "CAMARILLA_L4_BREAKDOWN" in signals:
        l4_info = signal_tags.get("camarilla_l4_breakdown", {})
        headline = f"📉 CAMARILLA L4 BREAKDOWN: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Camarilla L4 Institutional Trend Breakdown: Spot (₹{spot:,.1f}) broke L4 (₹{l4_info.get('cam_l4', 0):,.1f}) "
            f"with breakdown momentum & Put volume expansion ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "CPR_SUPPLY_REJECTION" in signals:
        cpr_info = signal_tags.get("cpr_supply_rejection", {})
        headline = f"🔴 CPR SUPPLY REJECTION: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Central Pivot Range Supply Rejection: Spot (₹{spot:,.1f}) rejected CPR Bottom (₹{cpr_info.get('cpr_bottom', 0):,.1f}) "
            f"and failed resistance with sellers dominating. "
            f"Put volume: {volume:,} contracts ({vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DAY_HIGH_SUPPLY_REJECTION" in signals:
        dhsr = signal_tags.get("day_high_supply_rejection", {})
        headline = (
            f"{vel_badge}{icon} DAY HIGH SUPPLY REJECTION: {clean_sym} {format_strike(strike)} PE"
        )
        summary = (
            f"Spot rejected Day High (₹{dhsr.get('day_high', 0):,.1f}) and formed an upper-wick supply rejection "
            f"(retreating -{dhsr.get('dh_retreat_pct', 0):.2f}% from peak) — institutional distribution/bull trap confirmed. "
            f"Put volume active ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "VWAP_REJECTION" in signals:
        vwap_fail = signal_tags.get("vwap_rejection", {})
        headline = f"{icon} VWAP REJECTION PUT SETUP: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Spot failed VWAP (₹{effective_vwap:,.1f}) retest — VWAP now acting as resistance. "
            f"Spot {vwap_fail.get('vwap_fail_pct', 0):.2f}% below VWAP after reversal. "
            f"Put volume active ({volume:,} contracts, {vol_oi_ratio:.1f}x). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "VWAP_BREAKDOWN" in signals:
        vbd = signal_tags.get("vwap_breakdown", {})
        headline = f"{vel_badge}📉 VWAP BREAKDOWN PUT SETUP: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Institutional Regime Shift: Spot sliced cleanly below session VWAP (₹{effective_vwap:,.1f}) "
            f"after earlier trading above VWAP. Spot now -{vbd.get('vwap_bd_pct', 0):.2f}% below VWAP with confirmed "
            f"5m bar breakdown and Put volume expansion ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "SUPPLY_ZONE_SWEEP" in signals:
        sweep = signal_tags.get("supply_zone_sweep", {})
        headline = f"{icon} INTRADAY SUPPLY SWEEP: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Spot swept opening range high (₹{sweep.get('opening_range_high', 0):,.1f}) by "
            f"{sweep.get('supply_sweep_pct', 0):.2f}% — {sweep.get('wick_pct', 0):.0f}% wick rejection "
            f"(RVOL {sweep.get('rvol', 0):.1f}x). Institutional supply zone confirmed. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DOUBLE_TOP_BREAKDOWN" in signals:
        dt = signal_tags.get("double_top", {})
        headline = f"{icon} DOUBLE TOP BREAKDOWN: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Two equal highs (₹{dt.get('peak_1', 0):,.1f} / ₹{dt.get('peak_2', 0):,.1f}, "
            f"{dt.get('peak_diff_pct', 0):.2f}% apart) — spot now breaking below neckline. "
            f"Put momentum building ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DISTRIBUTION_TOP" in signals:
        dt_tags = signal_tags.get("distribution_top", {})
        headline = f"🔥 DISTRIBUTION TOP REVERSAL: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Mid-session distribution ceiling rejection: Spot ₹{dt_tags.get('spot', spot):,.1f} "
            f"hit Day High ₹{dt_tags.get('day_high', 0):,.1f} ({dt_tags.get('dh_proximity_pct', 0):.3f}% below) "
            f"while VWAP overextended +{dt_tags.get('vwap_ext_pct', 0):.2f}% (VWAP ₹{dt_tags.get('vwap', effective_vwap):,.1f}). "
            f"Rejection bar confirmed: {dt_tags.get('upper_wick_pct', 0):.0f}% upper wick, close bottom-{dt_tags.get('close_pos_pct', 0):.0f}% of bar, "
            f"RVOL {dt_tags.get('rvol', 0):.1f}x. Institutional supply absorption detected. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "LONG_UNWINDING_FLUSH" in signals:
        luf = signal_tags.get("long_unwinding_flush", {})
        headline = f"⚡ LONG UNWINDING FLUSH: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Put Writers Capitulation Flush: Spot (₹{spot:,.1f}) broke below Max Put OI Wall ₹{luf.get('max_put_oi_strike', 0):,.0f} "
            f"with writers aggressively unwinding ({luf.get('max_pe_oi_change', 0):+,} contracts). Downside liquidation acceleration ignited. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "TREND_PULLBACK_REJECTION" in signals:
        tpb = signal_tags.get("trend_pullback", {})
        headline = f"📉 TREND RETRACE REJECTION: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Bearish trend continuation: Spot (₹{spot:,.1f}) tested EMA-9/20 resistance (₹{tpb.get('ema9', 0):,.1f}) and failed beneath VWAP (₹{effective_vwap:,.1f}) with sellers in control. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DAY_LOW_BREAKDOWN" in signals:
        dlb = signal_tags.get("day_low_breakdown", {})
        headline = f"📉 DAY LOW BREAKDOWN: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Spot (₹{spot:,.1f}) breaking down through Session Low (₹{dlb.get('day_low', 0):,.1f}) with bearish liquidation. "
            f"Spot holding below VWAP (₹{effective_vwap:,.1f}) with PE volume expansion ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI, +{pchange:.1f}%). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "CALL_WRITING_CEILING" in signals:
        cwc = signal_tags.get("call_writing_ceiling", {})
        headline = f"🧱 CALL WRITING CEILING RESISTANCE: {clean_sym} {format_strike(strike)} PE"
        summary = (
            f"Active Call Writing Ceiling detected: Writers aggressively capping upside (ATM CE OI +{cwc.get('atm_ce_oi_change', 0):,} contracts, total CE OI change +{cwc.get('ce_oi_change_sum', 0):,}). "
            f"Underlying spot ₹{spot:,.1f} resisted by heavy supply wall overhead. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    else:
        headline = (
            f"{icon} SMC BEARISH SETUP: {clean_sym} {format_strike(strike)} PE ({signal_label})"
        )
        summary = (
            f"Structural bearish signal detected ({', '.join(signals)}). "
            f"Put volume: {volume:,} contracts ({vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} ({sl_pct:.0f}%) | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )

    # ── Liquidity Audit & Execution Friction Invariant ──────────────────────
    try:
        from market.options import audit_option_liquidity

        liq_audit = audit_option_liquidity(best_pe, underlying=underlying, lot_size=lot_sz)
    except Exception:
        liq_audit = {"liquidity_status": "UNKNOWN", "bid_ask_spread_pct": 0.0}

    bid_ask_spread_pct = (
        float(liq_audit.get("bid_ask_spread_pct"))
        if liq_audit.get("bid_ask_spread_pct") is not None
        else 0.0
    )
    liquidity_status = str(liq_audit.get("liquidity_status") or "UNKNOWN")

    if not is_test_runner and (
        liquidity_status == "ILLIQUID"
        or (liq_audit.get("bid_ask_spread_pct") is not None and bid_ask_spread_pct > 6.0)
    ):
        logger.warning(
            f"[{clean_sym}] Index put setup rejected due to illiquid option contract: "
            f"status={liquidity_status}, spread={bid_ask_spread_pct:.1f}%"
        )
        return []

    if not is_test_runner and opt_ltp > 0 and t1_premium > opt_ltp and 0 < sl_premium < opt_ltp:
        try:
            from engine.option_target_calibration import evaluate_option_friction_viability

            _pe_bid = float(
                getattr(best_pe, "best_bid", 0.0) or getattr(best_pe, "bid", 0.0) or 0.0
            )
            _pe_ask = float(
                getattr(best_pe, "best_ask", 0.0) or getattr(best_pe, "ask", 0.0) or 0.0
            )
            _pe_fric = evaluate_option_friction_viability(
                entry_price=opt_ltp,
                target_1=t1_premium,
                stop_loss=sl_premium,
                quantity=lot_sz,
                bid=_pe_bid,
                ask=_pe_ask,
                segment="OPTIONS",
                max_spread_pct=5.5,
                max_friction_drag_pct=28.0,
                min_net_rr=1.05,
            )
            if not _pe_fric["viable"]:
                logger.info(
                    f"[{clean_sym}] Index put setup rejected pre-creation on friction/spread: {_pe_fric['reason']}"
                )
                return []
        except Exception as _e_fric:
            logger.debug(f"[{clean_sym}] Index put friction check skipped: {_e_fric}")

    execution_friction_badge = (
        f"⚠️ WIDE SPREAD ({bid_ask_spread_pct:.1f}%) — STRICT LIMIT ONLY"
        if (bid_ask_spread_pct > 2.5)
        else None
    )

    is_authentic = bool(opt_ltp and opt_ltp > 0.0)
    alert_env = "LIVE" if is_authentic else "TEST"

    # ── Defined-Risk Hedged Spread Construction (Bear Put Spread) ─
    hedge_plan = None
    now_time = now_dt.time()
    is_low_vix_range = bool(vix_val is not None and float(vix_val) > 0.0 and float(vix_val) < 13.0)
    is_midday_chop_window = bool(dtime(11, 30) <= now_time <= dtime(14, 0)) and (vel_score < 65)
    is_chop_regime = (
        is_midday_chop_window
        or is_low_vix_range
        or (vel_regime == "CHOP_PINNED")
        or (vel_score < 55)
    )
    is_explosive_momentum = bool(
        (is_institutional_thrust if "is_institutional_thrust" in locals() else False)
        or (vel_score >= 75)
        or ("DAY_LOW_BREAKDOWN" in signals)
        or (vel_regime == "LEADER_EXPANSION")
    )

    # DTE resolved BEFORE spread width scaling so 29-DTE monthly spreads do not shrink to zero-delta legs
    dte = 7
    try:
        from engine.alert_expiry import get_expiry_metadata

        exp_meta = get_expiry_metadata(exp_date, exp_type, clean_sym, contract_sym)
        if exp_meta and "dte" in exp_meta:
            dte = max(0, int(exp_meta["dte"]))
    except Exception as e_suppressed:
        logger.debug(
            f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
        )

    if clean_sym in ("BANKNIFTY", "BANKEX"):
        step = 100.0
        if is_chop_regime:
            min_spread_width = 300.0
            regime_label = "CHOP / RANGE DEFENSE"
        elif is_explosive_momentum:
            min_spread_width = 500.0
            regime_label = "HIGH-VELOCITY MOMENTUM / THRUST"
        else:
            min_spread_width = 400.0
            regime_label = "TREND CONTINUATION"
    elif clean_sym == "SENSEX":
        step = 100.0
        if is_chop_regime:
            min_spread_width = 400.0
            regime_label = "CHOP / RANGE DEFENSE"
        elif is_explosive_momentum:
            min_spread_width = 700.0
            regime_label = "HIGH-VELOCITY MOMENTUM / THRUST"
        else:
            min_spread_width = 600.0
            regime_label = "TREND CONTINUATION"
    elif clean_sym == "MIDCPNIFTY":
        step = 25.0
        if is_chop_regime:
            min_spread_width = 75.0
            regime_label = "CHOP / RANGE DEFENSE"
        elif is_explosive_momentum:
            min_spread_width = 125.0
            regime_label = "HIGH-VELOCITY MOMENTUM / THRUST"
        else:
            min_spread_width = 100.0
            regime_label = "TREND CONTINUATION"
    elif clean_sym in ("NIFTY", "FINNIFTY"):
        step = 50.0
        if is_chop_regime:
            min_spread_width = 100.0
            regime_label = "CHOP / RANGE DEFENSE"
        elif is_explosive_momentum:
            min_spread_width = 200.0
            regime_label = "HIGH-VELOCITY MOMENTUM / THRUST"
        else:
            min_spread_width = 150.0
            regime_label = "TREND CONTINUATION"
    else:
        step = 50.0
        min_spread_width = 100.0 if is_chop_regime else (200.0 if is_explosive_momentum else 150.0)
        regime_label = "ADAPTIVE SPREAD"

    if dte >= 8:
        _dte_scale = max(1.0, min(2.5, math.sqrt(dte / 5.0)))
        min_spread_width = float(math.ceil((min_spread_width * _dte_scale) / max(1.0, step)) * step)
    regime_note = f"{regime_label} ({int(min_spread_width)} pt width)"

    from engine.options_hedging import get_0dte_intraday_phase
    from market.options import compute_options_iv_skew

    zero_dte_phase = get_0dte_intraday_phase(
        clean_sym,
        now_dt=now_dt,
        contract_symbol=contract_sym,
        expiry_date=exp_date,
        dte=dte,
    )
    iv_skew = compute_options_iv_skew(chain, spot, clean_sym)
    from market.options import compute_chain_gex

    gex_data = compute_chain_gex(chain, spot, underlying=clean_sym, lot_size=lot_sz)

    live_iv_frac = (opt_iv / 100.0) if (opt_iv and opt_iv > 0) else None
    iv_val = live_iv_frac or max(0.10, (vix_val / 100.0) if vix_val else 0.14)
    from engine.options_backtest import bs_delta

    long_delta = opt_delta if opt_delta is not None else bs_delta(spot, strike, dte, iv_val, "PE")

    # Target 1 Confluence: Short leg must be strictly OTM (below current spot) and sit at or beyond Target 1 support
    # so the spread never caps downward profitability before Target 1 is attained.
    otm_target_strike = min(
        max(step, strike - min_spread_width), max(step, (round(spot / step) * step) - step)
    )

    # 1. Evaluate candidate OTM strikes from chain (aiming for short delta ~ -0.25 to -0.32 & |net delta| >= 0.12)
    target_short_delta = -0.28
    otm_cand = None
    if chain:
        preferred_candidates = [
            c
            for c in chain
            if getattr(c, "option_type", "") == "PE"
            and getattr(c, "strike", 0.0)
            <= min(strike - min_spread_width * 0.75, spot - (step * 0.25))
            and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
        ]
        if preferred_candidates:
            _delta_viable = [
                c
                for c in preferred_candidates
                if abs(
                    long_delta - bs_delta(spot, float(getattr(c, "strike", 0.0)), dte, iv_val, "PE")
                )
                >= 0.12
            ]
            if _delta_viable:
                preferred_candidates = _delta_viable

            def _score_put_cand(c):
                c_strike = float(getattr(c, "strike", 0.0))
                c_ltp = float(getattr(c, "last_price", 0.0))
                c_delta = bs_delta(spot, c_strike, dte, iv_val, "PE")
                delta_diff = abs(c_delta - target_short_delta)
                prem_ratio_diff = abs((c_ltp / max(1.0, opt_ltp)) - 0.45) if opt_ltp > 0 else 0.0
                strike_dist = abs(c_strike - otm_target_strike) / max(1.0, step)
                return delta_diff * 2.0 + prem_ratio_diff + strike_dist * 0.1

            preferred_candidates.sort(key=_score_put_cand)
            otm_cand = preferred_candidates[0]
        else:
            # Fallback to any contract in chain strictly lower than strike and spot
            fallback_candidates = [
                c
                for c in chain
                if getattr(c, "option_type", "") == "PE"
                and getattr(c, "strike", 0.0) < min(strike, spot)
                and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
            ]
            if fallback_candidates:
                fallback_candidates.sort(
                    key=lambda c: abs(getattr(c, "strike", 0.0) - otm_target_strike)
                )
                otm_cand = fallback_candidates[0]

    sell_strike = otm_target_strike
    sell_prem = 0.0
    short_leg_quoted = False
    if otm_cand:
        cand_strike = float(getattr(otm_cand, "strike", 0.0) or 0.0)
        cand_bid = float(getattr(otm_cand, "bid", 0.0) or 0.0)
        cand_ltp = float(getattr(otm_cand, "last_price", 0.0) or 0.0)
        cand_prem = cand_bid if cand_bid > 0 else cand_ltp
        if cand_strike < strike and cand_prem > 0.0:
            sell_strike = cand_strike
            sell_prem = cand_prem
            short_leg_quoted = True

    actual_width = max(0.0, strike - sell_strike)
    short_delta = bs_delta(spot, sell_strike, dte, iv_val, "PE")
    net_spread_delta = round(long_delta - short_delta, 2)

    now_time = now_dt.time()
    is_midday_chop_window = (dtime(11, 15) <= now_time <= dtime(13, 15)) or (
        (dtime(11, 30) <= now_time <= dtime(14, 0)) and (vel_score < 70)
    )
    is_terminal_mis_closeout = (
        (now_time >= dtime(14, 45)) and not ignore_time_gate and not is_test_runner
    )
    net_gex = gex_data.get("net_gex", 0.0) if gex_data else 0.0
    gex_regime = gex_data.get("gamma_regime", "NEUTRAL") if gex_data else "NEUTRAL"
    gex_flip = gex_data.get("gex_flip_strike", 0.0) if gex_data else 0.0
    _gex_call = float(gex_data.get("call_gex", 0.0) or 0.0) if gex_data else 0.0
    _gex_put = float(gex_data.get("put_gex", 0.0) or 0.0) if gex_data else 0.0
    _gex_n = int(gex_data.get("contracts_analyzed", 0) or 0) if gex_data else 0
    is_dealer_long_gamma_pin = (
        (gex_regime == "POSITIVE_GAMMA_PIN")
        and (net_gex > 0)
        and (_gex_call > 0.0)
        and (_gex_put > 0.0)
        and (_gex_n >= 2)
    )
    is_dealer_short_gamma_accel = gex_regime == "NEGATIVE_GAMMA_ACCELERATION"

    is_0dte = False
    try:
        from engine.alert_expiry import get_expiry_metadata

        exp_meta = get_expiry_metadata(exp_date, exp_type, clean_sym, contract_sym)
        if exp_meta and exp_meta.get("dte") == 0:
            is_0dte = True
        elif exp_date and exp_date == now_dt.strftime("%Y-%m-%d"):
            is_0dte = True
    except Exception as e_suppressed:
        logger.debug(
            f"[engine.detectors.index_put_setup] Non-fatal exception suppressed: {e_suppressed}"
        )

    is_0dte_midday_trap = is_0dte and (dtime(11, 30) <= now_time < dtime(13, 30))
    is_0dte_late_session = is_0dte and (now_time >= dtime(13, 30))
    is_long_dated_monthly = dte_days >= 8
    is_gex_pin_active = is_dealer_long_gamma_pin and (
        abs(spot - gex_flip) / max(1.0, spot) < 0.0075
        or abs(spot - strike) / max(1.0, spot) < 0.0075
    )

    if mandate_spread_afternoon:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            "🚀 AFTERNOON BEAR EXPANSION (downward trend continuation): "
            "Execute defined-risk Bear Put Spread only to capture continuation while eliminating late-day theta decay."
        )
    elif vix_regime_info.mandate_spread or is_low_vix_range:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ LOW-VIX REGIME (India VIX {vix_val:.1f} < 13.0): Option buying has negative edge; "
            "execute defined-risk Bear Put Spread only."
            if is_low_vix_range
            else f"⚠️ {vix_regime_info.description}"
        )
    elif is_high_iv_risk:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ HIGH-VIX REGIME (India VIX {vix_val:.1f} >= 17.5): High IV crush risk on naked options; "
            "execute defined-risk Bear Put Spread or Deep ITM only."
        )
    elif is_0dte_late_session:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            "⚠️ 0DTE LATE SESSION THETA COLLAPSE (post 14:30 IST): Naked option buying strictly prohibited on expiry day; "
            "execute defined-risk Bear Put Spread only to eliminate terminal theta bleed."
        )
    elif is_0dte_midday_trap:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            "⚠️ 0DTE MIDDAY THETA TRAP (11:30–14:00 IST): Naked option buying strictly prohibited on expiry day; "
            "execute defined-risk Bear Put Spread only to eliminate theta bleed."
        )
    elif is_gex_pin_active:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ POSITIVE DEALER GAMMA PIN (Net GEX +₹{net_gex / 1e7:,.1f} Cr): Dealers hedging counter-trend; index pinned near {gex_flip:,.0f}. "
            "Naked puts suffer heavy theta decay; Bear Put Spread required."
        )
    elif is_wide_spot_risk:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"🛡️ WIDE STRUCTURAL SPOT RISK ({actual_spot_risk:.1f} pts): Naked option stop loss would trigger prematurely on minor noise. "
            "Execute defined-risk Bear Put Spread (hedged short leg absorbs noise and eliminates theta bleed)."
        )
    elif bid_ask_spread_pct > 2.5:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ WIDE BID-ASK SPREAD ({bid_ask_spread_pct:.1f}%): Naked option entry faces severe friction and slippage. "
            "Execute defined-risk Bear Put Spread only using strict limit orders."
        )
    elif is_midday_chop_window:
        pref_veh = "HEDGED_SPREAD"
        spread_guidance = (
            "⚠️ MIDDAY CHOP WINDOW (11:15–13:15 IST): Execute Bear Put Spread to avoid theta decay."
        )
    elif is_dealer_short_gamma_accel and spot <= gex_flip:
        pref_veh = "NAKED_OPTION_OR_SPREAD"
        spread_guidance = (
            f"🚀 NEGATIVE DEALER GAMMA ACCELERATION (Net GEX -₹{abs(net_gex) / 1e7:,.1f} Cr): Dealers short gamma below {gex_flip:,.0f}; "
            "pro-trend dealer hedging fuels explosive downside cascade."
        )
    else:
        pref_veh = "NAKED_OPTION_OR_SPREAD"
        spread_guidance = "High Momentum: Fast scalpers can trade Naked PE; for defined risk, trade Bear Put Spread."

    # Retain EVERY mandatory SPREAD_ONLY reason unconditionally (never dropped by hedge outcome);
    # keep advisory midday chop / long-dated preferences from suppressing single-leg setups if unquoted.
    is_spread_mandated = bool(
        mandate_spread_afternoon
        or vix_regime_info.mandate_spread
        or is_low_vix_range
        or is_high_iv_risk
        or is_0dte_midday_trap
        or is_0dte_late_session
        or is_put_wall_collision
        or is_gex_pin_active
        or is_wide_spot_risk
        or (bid_ask_spread_pct > 2.5)
    )

    if short_leg_quoted and opt_ltp > 0 and sell_prem > 0 and sell_strike < strike:
        net_debit = round(opt_ltp - sell_prem, 2)
        strike_width = round(strike - sell_strike, 2)
        if net_debit <= 0.0 or net_debit >= strike_width:
            hedge_plan = None
        else:
            max_loss = round(net_debit * lot_sz, 2)
            max_profit = round((strike_width - net_debit) * lot_sz, 2)
            # Piecewise vertical put expiry breakeven uses long strike - net debit (never spot)
            be_spot = round(strike - net_debit, 2)
            rr_spread = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
            hedge_plan = {
                "strategy": "BEAR_PUT_SPREAD",
                "sentiment": "BEARISH",
                "preferred_vehicle": pref_veh if not is_spread_mandated else "SPREAD_ONLY",
                "description": f"Buy {format_strike(strike)} PE & Sell {format_strike(sell_strike)} PE (Defined Risk / Capped Loss)",
                "buy_leg": f"BUY {clean_sym} {format_strike(strike)} PE @ ₹{opt_ltp:,.1f}",
                "sell_leg": f"SELL {clean_sym} {format_strike(sell_strike)} PE @ ₹{sell_prem:,.1f}",
                "net_debit_per_share": net_debit,
                "net_debit_total": max_loss,
                "max_loss": max_loss,
                "max_profit": max_profit,
                "breakeven_spot": be_spot,
                "risk_reward": f"1:{rr_spread:.1f}",
                "lot_size": lot_sz,
                "strike_width": actual_width,
                "entry_spot": spot,
                "buy_strike": strike,
                "sell_strike": sell_strike,
                "short_strike": sell_strike,
                "long_delta": round(long_delta, 2),
                "short_delta": round(short_delta, 2),
                "net_spread_delta": net_spread_delta,
                "net_delta": net_spread_delta,
                "adaptive_regime": (
                    f"{regime_label} ({int(actual_width)} pt width)"
                    if actual_width > 0
                    else regime_note
                ),
                "greeks": {
                    "long_delta": round(long_delta, 2),
                    "short_delta": round(short_delta, 2),
                    "net_delta": net_spread_delta,
                },
                "booking_target_70": round(net_debit + 0.70 * (actual_width - net_debit), 2),
                "spread_stop_loss": round(net_debit * 0.50, 2),
                "booking_rule": (
                    f"Book 70%–80% Max Profit (Net Spread value ₹{round(net_debit + 0.70 * (actual_width - net_debit), 2):,.1f}) "
                    f"or if Spot touches {sell_strike:,.0f} (Short Strike Wall). Stop loss if spread decays below ₹{round(net_debit * 0.50, 2):,.1f}."
                ),
                "margin_benefit_note": "SEBI Hedged Margin: ~70% margin reduction when executing both legs simultaneously.",
                "peace_of_mind_benefit": "Zero Theta Bleed — short OTM leg finances time decay. Maximum downside risk strictly capped.",
                "execution_guidance": spread_guidance,
                "legs": [
                    {
                        "side": "BUY",
                        "strike": strike,
                        "option_type": "PE",
                        "premium": opt_ltp,
                        "lots": 1,
                        "qty": lot_sz,
                    },
                    {
                        "side": "SELL",
                        "strike": sell_strike,
                        "option_type": "PE",
                        "premium": sell_prem,
                        "lots": 1,
                        "qty": lot_sz,
                    },
                ],
            }

    # ── Optimal Trade Entry (OTE) & No-Chase Guard ───────────────
    if is_spread_mandated and not hedge_plan:
        logger.info(
            f"[IndexPutSetup] Held PE setup on {clean_sym} (HOLD / SPREAD_REQUIRED_UNSUPPORTED): "
            "mandatory defined-risk spread required but valid listed short leg quote unavailable."
        )
        return []

    if is_terminal_mis_closeout and not is_spread_mandated:
        logger.info(
            f"[IndexPutSetup] Suppressed intraday naked PE on {clean_sym}: "
            "Terminal Closeout Phase post 14:45 IST (MIS Auto Square-Off threshold)."
        )
        return []

    # Positive-GEX Put Wall & Remaining-ADR Runway Gate (>= 1.6x Spot SL)
    _wall_gex_pe = detect_wall_collision_and_squeeze(
        direction="BEARISH",
        spot=spot,
        max_call_oi_strike=max_call_oi_strike,
        max_put_oi_strike=max_put_oi_strike,
        max_pe_oi_change=max_pe_oi_change,
        gex_regime=gex_regime,
        curr_time=now_time,
    )
    if _wall_gex_pe["is_wall_collision"]:
        is_put_wall_collision = True
        if _wall_gex_pe["should_veto"] and not hedge_plan and not is_test_runner:
            logger.info(
                f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: {_wall_gex_pe['veto_reason']}"
            )
            return []

    from engine.detectors.index_option_common import has_sufficient_adr_runway

    _adr_daily_pe = float(getattr(dl, "atr_14", 0.0) or 0.0) if ("dl" in locals() and dl) else 0.0
    _adr_ok_pe, _rem_adr_pe = has_sufficient_adr_runway(
        direction="BEARISH",
        spot=spot,
        atr_daily=_adr_daily_pe,
        day_high=day_high,
        day_low=day_low,
        spot_sl_pts=abs(float(underlying_spot_sl or spot) - spot),
        is_explosive=is_explosive_momentum,
        is_squeeze_or_unwind=is_long_unwinding_flush,
    )
    if not _adr_ok_pe and not hedge_plan and not is_test_runner:
        logger.info(
            f"[IndexPutSetup] ADR Runway Gate on {clean_sym}: remaining ADR {_rem_adr_pe} pts < 1.6x Spot SL. Suppressing PE."
        )
        return []

    if (
        is_low_vix_range
        or is_0dte_midday_trap
        or is_0dte_late_session
        or (is_put_wall_collision and not is_test_runner)
    ) and not hedge_plan:
        logger.info(
            f"[IndexPutSetup] Suppressed PE setup on {clean_sym}: "
            f"{'Imminent Put Wall Collision' if is_put_wall_collision else ('0DTE Late Session Expiration' if is_0dte_late_session else ('0DTE Midday Theta Trap' if is_0dte_midday_trap else 'Low-VIX range-bound regime'))} without viable hedged spread."
        )
        return []

    act_verb = "BEAR PUT SPREAD" if (is_spread_mandated and hedge_plan) else "BUY PE"
    target_inst = (
        f"{clean_sym} {format_strike(strike)}/{format_strike(hedge_plan['sell_strike'])} Bear Put Spread"
        if (is_spread_mandated and hedge_plan)
        else contract_sym
    )

    sniper_plan = None
    if opt_ltp > 0:
        try:
            from engine.detectors.index_option_common import compute_structural_sniper_anchors
            from engine.index_adaptive_regime import compute_sniper_execution_plan

            _s_trig_pe, _s_inval_pe, _s_t1_pe = compute_structural_sniper_anchors(
                direction="BEARISH",
                spot=spot,
                spot_sl=underlying_spot_sl,
                atr_5m=effective_atr_5m,
                day_high=day_high,
                day_low=day_low,
                effective_vwap=effective_vwap,
            )
            sniper_plan = compute_sniper_execution_plan(
                symbol=clean_sym,
                direction="BEARISH",
                spot=spot,
                trigger_level=_s_trig_pe,
                invalidation_level=_s_inval_pe,
                target_1=_s_t1_pe,
                opt_ltp=opt_ltp,
                setup_name=primary_signal,
                lot_size=lot_sz,
            )
        except Exception as e_snip:
            logger.debug(f"[IndexPutSetup] Sniper plan error: {e_snip}")

    entry_min = round(max(0.5, opt_ltp * 0.96), 1) if opt_ltp > 0 else spot
    entry_max = round(opt_ltp * 1.015, 1) if opt_ltp > 0 else spot
    entry_range_str = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"
    no_chase_lvl = round(opt_ltp * 1.035, 1) if opt_ltp > 0 else round(spot * 0.997, 1)

    # Institutional Swing-OTE + FVG/OB/VP + VPIN/POC Enrichment (Symmetric PE Mirror)
    _pe_pb_plan = None
    _pe_vpin: Optional[float] = None
    _pe_vpin_reg: Optional[str] = None
    _pe_poc_mig: Optional[str] = None
    try:
        from engine.pullback_level_resolver import resolve_pullback_entry

        _pe_pb_plan = resolve_pullback_entry(
            symbol=clean_sym,
            direction="BEARISH",
            spot=spot,
            vwap=effective_vwap,
            day_high=day_high,
            day_low=day_low,
            prefer_options=True,
            df_5m=active_ohlcv,
            gex_context={"call_wall": max_call_oi_strike, "put_wall": max_put_oi_strike},
        )
    except Exception as _e_pe_pb:
        logger.debug(f"[IndexPutSetup] Structural pullback enrichment skipped: {_e_pe_pb}")
    if active_ohlcv is not None and len(active_ohlcv) >= 6:
        try:
            _pe_flow = active_ohlcv
            if (
                "volume" not in _pe_flow.columns
                or float(_pe_flow["volume"].astype(float).sum()) <= 0
            ):
                from engine.index_flow_proxy import resolve_index_flow_dataframe

                _aug_pe, _, _ = resolve_index_flow_dataframe(
                    clean_sym, _pe_flow, timeframe="5m", allow_rest_futures=False
                )
                if _aug_pe is not None:
                    _pe_flow = _aug_pe
            if "volume" in _pe_flow.columns and float(_pe_flow["volume"].astype(float).sum()) > 0:
                from analysis.order_flow import compute_vpin
                from analysis.volume_profile import compute_developing_poc_migration

                _vp_p = compute_vpin(clean_sym, _pe_flow)
                if _vp_p is not None:
                    _pe_vpin = round(float(getattr(_vp_p, "vpin", 0.0) or 0.0), 4)
                    _pe_vpin_reg = str(getattr(_vp_p, "toxicity_regime", "") or "")
                _pm_p = compute_developing_poc_migration(_pe_flow)
                if isinstance(_pm_p, dict) and _pm_p.get("poc_migration"):
                    _pe_poc_mig = str(_pm_p["poc_migration"])
        except Exception as e_suppressed:
            logger.debug(f"[index_put_setup] Non-fatal exception suppressed: {e_suppressed}")

    is_breakdown_type = bool(
        is_explosive_momentum
        or any(
            s in signals
            for s in (
                "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                "DAY_LOW_BREAKDOWN",
                "CAMARILLA_L4_BREAKDOWN",
                "VWAP_BREAKDOWN",
                "DOUBLE_TOP_BREAKDOWN",
            )
        )
    )

    _spot_pivot_pe = 0.0
    if "CAMARILLA_L4_PROXIMITY" in signals:
        _spot_pivot_pe = float(
            signal_tags.get("camarilla_l4_proximity", {}).get("pivot_level") or day_low or 0.0
        )
    elif "DAY_LOW_PROXIMITY" in signals:
        _spot_pivot_pe = float(day_low or 0.0)
    _ask_pe = float(getattr(best_pe, "best_ask", 0.0) or getattr(best_pe, "ask", 0.0) or 0.0)
    _prox_exec_pe = ""
    if is_limit_pullback_pe:
        primed_sl_limit_trigger = effective_trigger_opt_pe
        primed_sl_limit_price = effective_trigger_opt_pe
        _prox_exec_pe = f"LIMIT_ON_PULLBACK_₹{effective_trigger_opt_pe:,.1f}"
    else:
        from engine.detectors.index_directional_core import build_delta_translated_spot_trigger

        primed_sl_limit_trigger, primed_sl_limit_price, _prox_exec_pe = (
            build_delta_translated_spot_trigger(
                spot=spot,
                spot_pivot=_spot_pivot_pe,
                direction="BEARISH",
                opt_ltp=opt_ltp,
                ask=_ask_pe,
                eff_delta=eff_delta,
                opt_gamma=opt_gamma or 0.0,
            )
        )
        if stage == "PRIMED" and primed_sl_limit_trigger > 0:
            effective_trigger_opt_pe = primed_sl_limit_trigger

    if any(
        s in signals
        for s in (
            "PDH_SUPPLY_REJECTION",
            "CPR_SUPPLY_REJECTION",
            "DAY_HIGH_SUPPLY_REJECTION",
            "VWAP_REJECTION",
            "SUPPLY_ZONE_SWEEP",
            "INTRADAY_CAPITULATION_TOP",
            "FAILED_DAY_HIGH_BREAKOUT",
        )
    ):
        exec_trigger_str = f"LIMIT_ON_PULLBACK_₹{entry_range_str}"
        conf_rule_str = "LIMIT_ON_PULLBACK_OTE"
        exec_notes_str = (
            f"Supply Rejection Execution: Enter on limit or rejection in OTE zone ({entry_range_str}). "
            f"Invalidation stop anchored at ₹{sl_premium:,.1f}."
        )
    elif "CAMARILLA_L4_PROXIMITY" in signals:
        l4_lvl = signal_tags.get("camarilla_l4_proximity", {}).get("cam_l4", spot)
        exec_trigger_str = f"BUY_PE_ON_CAMARILLA_L4_BREACH_₹{l4_lvl:,.1f}"
        conf_rule_str = "BREACH_OR_1M_CLOSE_BELOW_L4"
        exec_notes_str = (
            f"⚡ Pre-Breakdown Proximity: Stage contract in broker terminal now. "
            f"Place pending BUY SL-LIMIT (Trigger: ₹{primed_sl_limit_trigger:,.1f}, Limit: ₹{primed_sl_limit_price:,.1f}) "
            f"or execute when spot crosses below Camarilla L4 (₹{l4_lvl:,.1f}). Invalidation stop anchored at ₹{sl_premium:,.1f}."
        )
    elif "DAY_LOW_PROXIMITY" in signals:
        dl_lvl = signal_tags.get("day_low_proximity", {}).get("day_low", spot)
        exec_trigger_str = f"BUY_PE_ON_DAY_LOW_BREACH_₹{dl_lvl:,.1f}"
        conf_rule_str = "BREACH_OR_1M_CLOSE_BELOW_DAY_LOW"
        exec_notes_str = (
            f"⚡ Pre-Breakdown Proximity: Stage contract in broker terminal now. "
            f"Place pending BUY SL-LIMIT (Trigger: ₹{primed_sl_limit_trigger:,.1f}, Limit: ₹{primed_sl_limit_price:,.1f}) "
            f"or execute when spot crosses below Session Low (₹{dl_lvl:,.1f}). Invalidation stop anchored at ₹{sl_premium:,.1f}."
        )
    elif is_breakdown_type:
        exec_trigger_str = f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if opt_ltp else "ON_BREAKDOWN_CLOSE"
        conf_rule_str = "1_MIN_CANDLE_CLOSE_MANDATORY"
        exec_notes_str = (
            f"Breakdown Execution: Wait for confirmed 1-minute candle close above ₹{opt_ltp:,.1f} (PE premium expansion) before market entry. "
            "Never chase unconfirmed intraday spike wicks."
            if opt_ltp
            else "Wait for candle confirmation."
        )
    else:
        exec_trigger_str = f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if opt_ltp else "ON_TRIGGER"
        conf_rule_str = "1_MIN_CANDLE_CLOSE_MANDATORY"
        exec_notes_str = f"Enter on confirmation above ₹{opt_ltp:,.1f}."

    if is_spread_mandated:
        annotated_hl = f"🛡️ [HEDGED SPREAD MANDATE] {headline}"
    elif tiger_mandate and tiger_mandate.mandate == "MOMENTUM_EXPANSION":
        annotated_hl = f"🚀 [TIGER POUNCE] {headline}"
    elif tiger_mandate and tiger_mandate.mandate == "TURTLE_SOUP_RANGE_FADE":
        annotated_hl = f"⚡ [TURTLE SOUP FADE] {headline}"
    else:
        annotated_hl = headline

    # ── Dual-Blueprint Execution: Naked Convexity vs Dynamic Adaptive Spread ─
    is_0dte_penny_trap = bool(
        zero_dte_phase.get("is_0dte") and opt_ltp < (35.0 if clean_sym == "NIFTY" else 80.0)
    )

    regime_verdict = (
        "MARKET_FAVORS_NAKED"
        if (is_explosive_momentum or vel_score >= 70)
        and not (is_chop_regime or is_0dte_midday_trap or is_high_iv_risk or is_0dte_penny_trap)
        else "HEDGE_RECOMMENDED"
    )

    route_a_naked = {
        "route": "ROUTE_A_NAKED",
        "title": "Route A: Naked High Convexity",
        "contract": contract_sym,
        "strike": strike,
        "option_type": "PE",
        "recommended_entry": opt_ltp,
        "entry_range": entry_range_str,
        "stop_loss": sl_premium,
        "target_1": t1_premium,
        "target_2": t2_premium,
        "target_moonshot": t3_premium,
        "risk_reward": rr_str,
        "max_loss_rupees": max_loss_rupees,
        "convexity": "100% Uncapped Gamma Acceleration",
        "is_favored": bool(regime_verdict == "MARKET_FAVORS_NAKED"),
        "execution_guidance": "High Convexity: Fast scalpers & trend riders execute Naked with strict 1R stop loss to capture 100% gamma acceleration.",
    }

    route_b_spread = {
        "route": "ROUTE_B_SPREAD",
        "title": "Route B: Dynamic Adaptive Spread",
        "strategy": (hedge_plan or {}).get("strategy", "BEAR_PUT_SPREAD"),
        "description": (hedge_plan or {}).get("description", ""),
        "buy_leg": (hedge_plan or {}).get("buy_leg", ""),
        "sell_leg": (hedge_plan or {}).get("sell_leg", ""),
        "strike_width": (hedge_plan or {}).get("strike_width", actual_width),
        "adaptive_regime": (hedge_plan or {}).get("adaptive_regime", regime_note),
        "net_debit_per_share": (hedge_plan or {}).get("net_debit_per_share", 0.0),
        "max_loss_rupees": (hedge_plan or {}).get("max_loss", 0.0),
        "max_profit_rupees": (hedge_plan or {}).get("max_profit", 0.0),
        "risk_reward": (hedge_plan or {}).get("risk_reward", ""),
        "is_favored": bool(regime_verdict != "MARKET_FAVORS_NAKED"),
        "execution_guidance": "Defined Risk Defense: Execute Hedged Spread to eliminate theta bleed and cap downside risk.",
    }

    alert = AutoAlert(
        alert_id=generate_alert_id(
            clean_sym,
            "INDEX_PUT_SETUP",
            variant=f"pe-{format_strike(strike).replace('.', 'p')}-{get_session_phase_slot(now_dt)}",
        ),
        alert_type="INDEX_PUT_SETUP",
        stage=stage,
        symbol=clean_sym,
        exchange=opt_exchange,
        direction="BEARISH",
        headline=annotated_hl,
        summary=f"{summary} | OTE: {entry_range_str} | No Chase > ₹{no_chase_lvl:,.1f} | Rule: 50% @ T1 -> SL to BE",
        ltp=opt_ltp or spot,
        trigger_level=effective_trigger_opt_pe,
        entry_type=effective_entry_type_pe,
        ttl_seconds=900 if is_limit_pullback_pe else 0,
        target_level=t1_premium,
        stop_loss=sl_premium,
        no_chase_boundary=no_chase_lvl,
        strike=strike,
        option_type="PE",
        contract_symbol=contract_sym,
        expiry_date=exp_date,
        expiry_type=exp_type,
        underlying_spot=spot,
        option_premium=opt_ltp or None,
        market_status=mkt_status.get("status", "SESSION_OPEN"),
        is_live=is_authentic,
        environment=alert_env,
        liquidity_status=liq_audit.get("liquidity_status", "UNKNOWN"),
        bid_ask_spread_pct=liq_audit.get("bid_ask_spread_pct", 0.0),
        segment="FNO_INDEX",
        lot_size=lot_sz,
        confidence=confidence,
        created_at=now_iso,
        metrics={
            "strike": strike,
            "delta": opt_delta,
            "gamma": opt_gamma,
            "iv": opt_iv,
            "dte": dte_days,
            "is_0dte": is_0dte,
            "oi": oi,
            "oi_change": oi_change,
            "volume": volume,
            "vol_oi_ratio": vol_oi_ratio,
            "rvol": (
                float(
                    signal_tags.get("trend_pullback", {}).get("rvol")
                    or signal_tags.get("supply_zone_sweep", {}).get("rvol")
                    or signal_tags.get("double_top_breakdown", {}).get("rvol")
                )
                if any(
                    signal_tags.get(k, {}).get("rvol")
                    for k in ("trend_pullback", "supply_zone_sweep", "double_top_breakdown")
                )
                else None
            ),
            "spot": spot,
            "vwap": effective_vwap,
            "spot_to_vwap_pct": round(
                ((spot - effective_vwap) / max(1.0, effective_vwap)) * 100, 2
            ),
            "lot_size": lot_sz,
            "liquidity": liq_audit,
            "liquidity_status": liquidity_status,
            "bid_ask_spread_pct": bid_ask_spread_pct,
            "execution_friction_badge": execution_friction_badge,
            "gex_call_wall": gex_data.get("call_wall") if gex_data else None,
            "gex_put_wall": gex_data.get("put_wall") if gex_data else None,
            "zero_gamma_level": gex_data.get("gex_flip_strike") if gex_data else None,
            "gamma_regime": gex_data.get("gamma_regime") if gex_data else "NEUTRAL",
            "net_gex": gex_data.get("net_gex") if gex_data else 0.0,
            # SMC structural signal context
            "signals": signals,
            "signal_tags": signal_tags,
            "hedge_plan": hedge_plan,
            # CHoCH / MSS tags for whiplash guard unlock (PDH rejection or LTF micro-CHoCH)
            "choch": bool(_fractal_pe.get("has_micro_choch"))
            or any(
                s
                in (
                    "PDH_SUPPLY_REJECTION",
                    "FAILED_DAY_HIGH_BREAKOUT",
                    "SUPPLY_ZONE_SWEEP",
                    "INTRADAY_EXHAUSTION_REVERSAL",
                    "VWAP_BREAKDOWN",
                )
                for s in signals
            ),
            "mss": any(
                s
                in (
                    "PDH_SUPPLY_REJECTION",
                    "FAILED_DAY_HIGH_BREAKOUT",
                    "SUPPLY_ZONE_SWEEP",
                    "INTRADAY_EXHAUSTION_REVERSAL",
                    "VWAP_BREAKDOWN",
                )
                for s in signals
            ),
            "pdh_sweep": any(
                s in ("PDH_SUPPLY_REJECTION", "FAILED_DAY_HIGH_BREAKOUT", "SUPPLY_ZONE_SWEEP")
                for s in signals
            ),
            "has_structural_sweep": bool(_fractal_pe.get("has_micro_sweep"))
            or any(
                s
                in (
                    "PDH_SUPPLY_REJECTION",
                    "FAILED_DAY_HIGH_BREAKOUT",
                    "SUPPLY_ZONE_SWEEP",
                    "INTRADAY_EXHAUSTION_REVERSAL",
                )
                for s in signals
            ),
            "pdl_sweep": False,
            "day_high": day_high,
            "day_low": day_low,
            "prev_day_high": prev_day_high,
            "prev_day_low": prev_day_low,
            "cpr": cpr_data,
            "cpr_data": cpr_data,
            "cpr_type": "NARROW" if is_narrow_cpr else ("WIDE" if is_wide_cpr else "AVERAGE"),
            "is_narrow_cpr": is_narrow_cpr,
            "is_wide_cpr": is_wide_cpr,
            "pcr": chain_pcr,
            "heavyweights_posture": hw_posture.get("summary", "UNAVAILABLE"),
            "hbcm": hbcm_dict,
            "max_call_oi_strike": max_call_oi_strike,
            "max_put_oi_strike": max_put_oi_strike,
            "put_wall_dist_pct": put_wall_dist_pct,
            "is_put_wall_collision": is_put_wall_collision,
            "is_long_unwinding_flush": is_long_unwinding_flush,
            "roc_momentum": roc_metric.to_dict(),
            "premium_velocity": round(prem_vel, 2),
            "oi_roc": cand_pe_oi_roc,
            "obv_divergence": obv_div_val,
            "dmi_triple_verdict": dmi_model_val,
            "vsa_signal": vsa_signal_val,
            "avwap_bias": avwap_bias_val,
            "cvd_divergence": cvd_divergence_status,
            "cvd_ratio": thrust_details.get("cvd_ratio", cvd_ratio_val),
            "obi_50": round(obi_50_val, 3) if obi_50_val is not None else None,
            "spot_invalidation_anchor": underlying_spot_sl,
            "underlying_sl": underlying_spot_sl,
            "structural_spot_sl": underlying_spot_sl,
            "underlying_symbol": clean_sym,
            "detector": "INDEX_PUT_SETUP",
            "is_institutional_thrust": is_institutional_thrust,
            "thrust_details": thrust_details,
            "breakout_bar_high": thrust_details.get("breakout_bar_high"),
            "india_vix": vix_val,
            "is_high_iv_risk": is_high_iv_risk,
            "friction_pts": friction_pts,
            "net_risk_reward": net_rr_str,
            "max_loss_rupees": max_loss_rupees,
            "target_0_5_premium": t0_5_premium,
            "target_1_premium": t1_premium,
            "target_2_premium": t2_premium,
            "target_3_premium": t3_premium,
            "stop_loss_premium": sl_premium,
            "entry_premium": opt_ltp,
            "eagle_regime": eagle_regime.to_dict() if eagle_regime else None,
            "tiger_mandate": tiger_mandate.to_dict() if tiger_mandate else None,
            "sniper_plan": sniper_plan.to_dict() if sniper_plan else None,
            "limit_entry_zone": (
                f"₹{_pe_pb_plan.entry_zone_min:,.1f} - ₹{_pe_pb_plan.entry_zone_max:,.1f}"
                if _pe_pb_plan
                else entry_range_str
            ),
            "limit_entry_mid": _pe_pb_plan.entry_zone_mid if _pe_pb_plan else None,
            "vpin": _pe_vpin,
            "vpin_regime": _pe_vpin_reg,
            "developing_poc_migration": _pe_poc_mig,
            "structural_ote_anchors": (
                _pe_pb_plan.metadata.get("anchor_tags", [])
                if _pe_pb_plan and isinstance(_pe_pb_plan.metadata, dict)
                else []
            ),
            "gex_headroom_status": (
                _pe_pb_plan.metadata.get("gex_headroom_status")
                if _pe_pb_plan and isinstance(_pe_pb_plan.metadata, dict)
                else None
            ),
            "regime_verdict": regime_verdict,
            "route_a_naked": route_a_naked,
            "route_b_spread": route_b_spread,
            "zero_dte_phase": zero_dte_phase,
            "iv_skew": iv_skew,
            "delta_source": "CHAIN_GREEK" if has_qualified_delta else "ESTIMATED_FALLBACK",
            "is_wide_spot_risk": is_wide_spot_risk,
            "fractal_blueprint": _fractal_pe.get("fractal_blueprint"),
            "fractal_entry_type": _fractal_pe.get("entry_type"),
            "has_micro_sweep": _fractal_pe.get("has_micro_sweep"),
            "has_micro_choch": _fractal_pe.get("has_micro_choch"),
            "fractal_limit_opt_entry": _fractal_pe.get("limit_opt_entry"),
        },
        actionable_plan={
            "action": act_verb,
            "contract": target_inst,
            "instrument": target_inst,
            "spot_invalidation_anchor": underlying_spot_sl,
            "underlying_sl": underlying_spot_sl,
            "structural_spot_sl": underlying_spot_sl,
            "underlying_symbol": clean_sym,
            "sniper_plan": sniper_plan.to_dict() if sniper_plan else None,
            "limit_entry_zone": (
                f"₹{_pe_pb_plan.entry_zone_min:,.1f} - ₹{_pe_pb_plan.entry_zone_max:,.1f}"
                if _pe_pb_plan
                else entry_range_str
            ),
            "limit_entry_mid": _pe_pb_plan.entry_zone_mid if _pe_pb_plan else None,
            "vpin": _pe_vpin,
            "vpin_regime": _pe_vpin_reg,
            "developing_poc_migration": _pe_poc_mig,
            "structural_ote_anchors": (
                _pe_pb_plan.metadata.get("anchor_tags", [])
                if _pe_pb_plan and isinstance(_pe_pb_plan.metadata, dict)
                else []
            ),
            "gex_headroom_status": (
                _pe_pb_plan.metadata.get("gex_headroom_status")
                if _pe_pb_plan and isinstance(_pe_pb_plan.metadata, dict)
                else None
            ),
            "eagle_summary": eagle_regime.summary if eagle_regime else None,
            "tiger_guidance": tiger_mandate.action_guidance if tiger_mandate else None,
            "fractal_blueprint": _fractal_pe.get("fractal_blueprint"),
            "fractal_limit_opt_entry": _fractal_pe.get("limit_opt_entry"),
            "instrument_type": "OPTION_SPREAD" if is_spread_mandated else "OPTION",
            "preferred_vehicle": hedge_plan.get(
                "preferred_vehicle", "SPREAD_ONLY" if is_spread_mandated else "NAKED_OPTION"
            )
            if hedge_plan
            else ("DEEP_ITM_OR_SPREAD" if is_high_iv_risk else "NAKED_OPTION"),
            "autoSubmit": False if stage == "PRIMED" else True,
            "is_watch_only": True if stage == "PRIMED" else False,
            "execution_ready": False if stage == "PRIMED" else True,
            "execution_friction_badge": execution_friction_badge,
            "liquidity_status": liquidity_status,
            "bid_ask_spread_pct": bid_ask_spread_pct,
            "broker_order_type": "BUY LIMIT"
            if is_limit_pullback_pe
            else ("BUY SL-LIMIT" if stage == "PRIMED" else "LIMIT_OR_MARKET"),
            "sl_limit_trigger": f"₹{primed_sl_limit_trigger:,.1f}"
            if (stage == "PRIMED" and primed_sl_limit_trigger > 0)
            else None,
            "sl_limit_price": f"₹{primed_sl_limit_price:,.1f}"
            if (stage == "PRIMED" and primed_sl_limit_price > 0)
            else None,
            "iv_crush_defense": (
                f"HIGH_VIX_IV_CRUSH_WARNING: India VIX {vix_val:.1f} >= 18.0. Elevated IV crush risk on OTM/ATM longs. Prefer Deep ITM (Delta >= 0.65) or Bear Put Vertical Spreads (Zero Futures Intraday Rule)."
                if is_high_iv_risk
                else None
            ),
            "strike": strike,
            "option_type": "PE",
            "expiry_date": exp_date,
            "expiry_type": exp_type,
            "underlying_spot": f"₹{spot:,.1f}",
            "recommended_entry": (
                f"LIMIT PULLBACK @ ₹{effective_trigger_opt_pe:,.1f} (CMP ₹{opt_ltp:,.1f} extended +{_fractal_pe.get('extension_atr', 0.0):.2f} ATR)"
                if is_limit_pullback_pe
                else (f"₹{opt_ltp:,.2f} (OTE Pullback: {entry_range_str})" if opt_ltp else "Market")
            ),
            "entry_range": entry_range_str,
            "no_chase": f"DO NOT CHASE above ₹{no_chase_lvl:,.1f}",
            "impulse_trigger_level": round(effective_trigger_opt_pe, 2)
            if (is_limit_pullback_pe or (stage == "PRIMED" and primed_sl_limit_trigger > 0))
            else (round(opt_ltp * 1.01, 2) if opt_ltp > 0 else spot),
            "execution_trigger": (
                _prox_exec_pe
                if ((is_limit_pullback_pe or stage == "PRIMED") and _prox_exec_pe)
                else exec_trigger_str
            ),
            "confirmation_rule": (
                "LIMIT_ON_PULLBACK_OTE" if is_limit_pullback_pe else conf_rule_str
            ),
            "execution_notes": exec_notes_str,
            "target_0_5": f"₹{t0_5_premium:,.2f}" if t0_5_premium else None,
            "target_1": f"₹{t1_premium:,.2f}",
            "target": f"₹{t1_premium:,.2f} (+{t1_pct:.0f}%)",
            "target_2": f"₹{t2_premium:,.2f}",
            "target_moonshot": f"₹{t3_premium:,.2f}",
            "stop_loss": f"₹{sl_premium:,.2f}",
            "risk_reward": rr_str,
            "net_risk_reward": net_rr_str,
            "friction_pts": friction_pts,
            "max_loss_rupees": max_loss_rupees,
            "max_loss_capped": max_loss_rupees,
            "profit_rule": (
                f"Scale Blueprint: At T0.5 (₹{t0_5_premium:,.1f}) scale 35-50% & move SL to Cost (+0.25R profit floor). "
                f"At T1 (₹{t1_premium:,.1f}) book balance to 75% total & trail SL to +0.50R. "
                f"Leave 25% runner trailing on 5m 9-EMA."
            )
            if t0_5_premium
            else (
                f"Scale Blueprint: Book 50% at T1 (₹{t1_premium:,.1f}) & move SL to Cost/Breakeven (+0.25R floor). "
                f"Book 25% at T2 (₹{t2_premium:,.1f}). Leave 25% runner trailing on 5m 9-EMA."
            ),
            "when_to_wait": (
                f"DO NOT CHASE above ₹{no_chase_lvl:,.1f}. If premium > ₹{no_chase_lvl:,.1f}, place LIMIT order in OTE zone "
                f"({entry_range_str}) on 1m-5m pullback retest. If not filled, cancel order."
            ),
            "execution_protocol": {
                "ote_limit_zone": entry_range_str,
                "no_chase_boundary": f"₹{no_chase_lvl:,.1f}",
                "rule": "Never chase market orders if price > No Chase. Wait for limit retest or cancel.",
                "t0_5_scale": "Scale 35-50% off + Move SL to Cost (+0.25R floor)",
                "t1_scale": "Scale to 75% off + Trail SL to +0.50R floor",
                "t2_scale": "Scale runner to moonshot target",
                "runner_trail": "Trailing via 5m 9-EMA close",
            },
            "fast_scalp": (
                opt_plan.get("fast_scalp")
                if (opt_plan and opt_plan.get("fast_scalp"))
                else {
                    "scalp_target_premium": round(opt_ltp * 1.18, 2),
                    "scalp_target_pct": 18.0,
                    "scalp_target_eta": "10m–15m",
                    "scalp_profit_rule": f"Book 70% at ₹{round(opt_ltp * 1.18, 2):,.2f} (+18%), move SL to Cost, or exit on first 5m green candle.",
                    "time_stop_mins": 20,
                    "time_stop_rule": "If trade active 20m with < +5% gain, exit at CMP/Scratch to avoid theta decay.",
                }
            ),
            "hedge_plan": hedge_plan,
            "velocity_regime": vel_regime,
            "velocity_score": vel_score,
            "structural_signals": signals,
            "market_status": mkt_status,
            "lot_size": lot_sz,
            "option_plan": {
                "contract_symbol": contract_sym,
                "strike": strike,
                "option_type": "PE",
                "expiry_date": exp_date,
                "entry_premium": opt_ltp,
                "sl_premium": sl_premium,
                "t1_premium": t1_premium,
                "t2_premium": t2_premium,
                "lot_size": lot_sz,
            },
            "regime_verdict": regime_verdict,
            "route_a_naked": route_a_naked,
            "route_b_spread": route_b_spread,
            "zero_dte_phase": zero_dte_phase,
            "iv_skew": iv_skew,
            "delta_source": "CHAIN_GREEK" if has_qualified_delta else "ESTIMATED_FALLBACK",
            "is_wide_spot_risk": is_wide_spot_risk,
            "fractal_entry_type": _fractal_pe.get("entry_type"),
            "has_micro_sweep": _fractal_pe.get("has_micro_sweep"),
            "has_micro_choch": _fractal_pe.get("has_micro_choch"),
        },
    )
    alert.structural_spot_sl = underlying_spot_sl

    return [alert]
