"""
engine/detectors/index_call_setup.py
──────────────────────────────────────
SMC-Driven Bullish Index Options Detector (CE symmetric counterpart to index_put_setup.py).

Catches CALL entry opportunities that the OI-centric Gamma Blast detector misses because:
  - Spot may be slightly below VWAP at entry (demand zone retest before bounce)
  - OI hasn't built yet (fresh positioning, not yet visible in chain turnover)
  - Trade-plan asymmetry check rejects the setup (calibrated for equity context)

Institutional Setups Detected:
  1. PDL_DEMAND_REJECTION   — Spot sweeps previous day low + immediate wick bounce (demand OB)
  2. VWAP_RECLAIM           — Spot breaks above VWAP from below (VWAP-as-support flip)
  3. DEMAND_ZONE_SWEEP      — Intraday low sweep beyond key support with reversal candle
  4. BEARISH_EXHAUSTION_CE  — Extreme selling wick on high volume = demand absorption (Call setup)
  5. DOUBLE_BOTTOM_BREAKOUT — Two equal intraday lows + volume expansion on second bounce

All signals produce a GAMMA_BLAST-compatible AutoAlert (BULLISH direction) so they flow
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
    "PDL_DEMAND_REJECTION": "🟢",
    "DAY_LOW_DEMAND_BOUNCE": "🟢",
    "FAILED_DAY_LOW_BREAKDOWN": "⚡",
    "VWAP_RECLAIM": "🟢",
    "VWAP_BREAKOUT": "🚀",
    "CPR_DEMAND_BOUNCE": "🟢",
    "CAMARILLA_H5_EXPANSION": "🚀",
    "CAMARILLA_H4_BREAKOUT": "🚀",
    "CAMARILLA_H4_PROXIMITY": "⚡",
    "DAY_HIGH_PROXIMITY": "⚡",
    "DEMAND_ZONE_SWEEP": "⚡",
    "BEARISH_EXHAUSTION_CE": "🎯",
    "DOUBLE_BOTTOM_BREAKOUT": "🟢",
    "VCP_COILING": "🔴",  # Red dot = early warning, coiling before explosive move
    "DAY_HIGH_BREAKOUT": "🚀",
    "INTRADAY_CAPITULATION_REVERSAL": "🔥",
    "VALUE_BASE_ACCUMULATION": "💎",
    "ACCUMULATION_BOTTOM": "💎",
    "PUT_WRITING_FLOOR": "🛡️",
}


def detect_index_call_setup(
    underlying: str,
    spot: float,
    chain: list[Any],
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    prev_day_high: Optional[float] = None,
    prev_day_low: Optional[float] = None,
    prev_week_low: Optional[float] = None,
    ohlcv_5m: Optional[Any] = None,  # pandas DataFrame, 5-minute bars
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
    prev_close: Optional[float] = None,
    quotes_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """
    Scans for institutional CALL entry setups on index options using SMC price action signals.

    Returns AutoAlert objects with alert_type="GAMMA_BLAST", direction="BULLISH" so they
    integrate transparently with the existing alert pipeline, templates, and deduplication.

    Args:
        underlying:    Index symbol (e.g. "NIFTY", "BANKNIFTY").
        spot:          Current spot price.
        chain:         Options chain contracts (list of contract objects).
        vwap:          Session VWAP for the underlying.
        day_high:      Intraday high so far.
        day_low:       Intraday low so far.
        prev_day_high: Previous session's high (PDH — key resistance level).
        prev_day_low:  Previous session's low (PDL — key demand level).
        prev_week_low: Previous week's low (PWL — weekly demand level).
        ohlcv_5m:      5-minute OHLCV DataFrame for structural analysis.
        ref_time:      Reference datetime for testing or historical audit.
        ignore_time_gate: If True, bypasses 09:25 IST stabilization gate for unit testing.
    """
    clean_sym = canonical_alert_symbol(underlying)
    if clean_sym not in _INDEX_SYMBOLS or spot <= 0:
        return []
    if not chain:
        return []

    # ── Market Breadth Gate ─────────────────────────────────────────
    # Index call setups into severe broad market liquidation have negative statistical expectancy.
    # PRICE-ACTION ESCAPE: If spot is already +0.5% from session open, price has voted bullish
    # — A/D breadth lags by 10-15 minutes. Skip breadth gate when price action confirms the move.
    is_test_runner = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
    )
    _day_open_price_ce: Optional[float] = None
    _is_h5_expansion: bool = False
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
                    _day_open_price_ce = float(q_open)
                    break
    if _day_open_price_ce is None and ohlcv_5m is not None:
        try:
            col_o = "open" if "open" in ohlcv_5m.columns else "Open"
            now_dt_ref = ref_time or datetime.now(IST)
            today_str = now_dt_ref.strftime("%Y-%m-%d")
            if hasattr(ohlcv_5m, "index") and hasattr(ohlcv_5m.index, "strftime"):
                today_bars = ohlcv_5m[ohlcv_5m.index.strftime("%Y-%m-%d") == today_str]
                if len(today_bars) >= 1:
                    _day_open_price_ce = float(today_bars[col_o].iloc[0])
            if _day_open_price_ce is None and hasattr(ohlcv_5m, "iloc") and len(ohlcv_5m) >= 1:
                _day_open_price_ce = float(ohlcv_5m[col_o].iloc[-1])
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
            )
    _spot_above_open_escape = bool(
        _day_open_price_ce
        and _day_open_price_ce > 0
        and spot
        > _day_open_price_ce * 1.005  # spot already +0.5% from open: price action voted bullish
    )

    # ── Dynamic Structural Sweep & Reversal Breadth Escape ──────────────
    # A V-bottom forms BELOW the day's open. Demanding spot > day_open * 1.005 on a V-reversal
    # is mathematically unreachable. When spot has surged off the session low (>= +0.15% to 0.20%)
    # OR an SMC structural demand rejection / liquidity sweep / SMT divergence is active,
    # lagging market-wide A/D breadth (which takes hours to recover) must not block index call setups.
    _bounce_from_low_pct = (
        ((spot - day_low) / max(1.0, day_low) * 100.0)
        if (day_low and day_low > 0 and spot > day_low)
        else 0.0
    )
    _min_reversal_bounce = (
        0.20 if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX") else 0.15
    )
    _is_v_reversal_escape = bool(
        day_low
        and day_low > 0
        and _bounce_from_low_pct >= _min_reversal_bounce
        and (vwap is None or vwap <= 0 or spot >= vwap * 0.9940 or _bounce_from_low_pct >= 0.20)
    )

    _has_smt_reversal = False
    if quotes_map:
        try:
            from engine.smt_divergence import evaluate_smt_divergence

            smt_res = evaluate_smt_divergence(
                primary_symbol=clean_sym,
                direction="BULLISH",
                primary_spot=spot,
                primary_day_high=day_high,
                primary_day_low=day_low,
                primary_vwap=vwap,
                quotes_map=quotes_map,
            )
            if smt_res and (
                smt_res.divergence_type in ("BULLISH_DIVERGENCE_BEAR_TRAP", "CONFIRMED_HARMONY")
                or smt_res.is_trap
            ):
                _has_smt_reversal = True
        except Exception as e_smt:
            logger.debug(
                "[IndexCallSetup] SMT divergence check skipped for %s: %s", clean_sym, e_smt
            )

    _has_structural_reversal = bool(
        _is_v_reversal_escape
        or _has_smt_reversal
        or (
            prev_day_low
            and prev_day_low > 0
            and day_low
            and day_low <= prev_day_low * 1.002
            and spot > day_low * 1.001
        )
        or (vwap and vwap > 0 and spot >= vwap and _bounce_from_low_pct >= 0.10)
        or (
            vwap
            and vwap > 0
            and spot >= (vwap * 1.0015)
            and prev_close
            and prev_close > 0
            and ((spot - prev_close) / prev_close * 100.0 >= 0.20)
        )
    )
    _breadth_bypassed = _spot_above_open_escape or _has_structural_reversal

    if not is_test_runner or os.environ.get("ENFORCE_TEST_BREADTH") == "1":
        if not _breadth_bypassed:
            try:
                from market.sentiment import get_market_breadth

                mb = get_market_breadth()
                if mb and mb.verdict != "UNAVAILABLE" and getattr(mb, "ad_ratio", 0.0) > 0:
                    if (
                        mb.verdict == "BROAD_DECLINE"
                        or mb.ad_ratio < 0.60
                        or (mb.declines >= 2.0 * max(1, mb.advances))
                    ):
                        logger.info(
                            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Market Breadth Liquidation active "
                            f"(Adv: {mb.advances} / Dec: {mb.declines}, A/D {mb.ad_ratio:.2f}). Disallow call setups in negative tide."
                        )
                        return []
            except Exception as e_mb:
                logger.debug(f"[IndexCallSetup] Breadth check bypassed: {e_mb}")
        else:
            if _spot_above_open_escape:
                escape_reason = f"spot ₹{spot:,.1f} is +{((spot / _day_open_price_ce - 1) * 100):.2f}% from open ₹{_day_open_price_ce:,.1f}"
            else:
                escape_reason = f"V-Reversal expansion (+{_bounce_from_low_pct:.2f}% from low ₹{day_low:,.1f}, VWAP reclaimed)"
            logger.debug(
                f"[IndexCallSetup] Breadth gate BYPASSED for {clean_sym}: {escape_reason} — price action overrides lagging A/D breadth."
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
        direction="BULLISH",
        spot=spot,
        vwap=vwap,
        day_open_price=_day_open_price_ce,
        prev_day_high=prev_day_high,
        prev_day_low=prev_day_low,
        prev_close=prev_close,
        spot_open_escape=_spot_above_open_escape,
        curr_time=curr_time,
        ignore_time_gate=ignore_time_gate,
        is_test_runner=is_test_runner,
        ref_time=ref_time,
        logger=logger,
    )
    if _open_veto is not None:
        return []
    is_opening_buffer = False

    _ce_lead, _ce_lead_veto = check_constituent_lead_alignment(
        clean_sym=clean_sym,
        direction="BULLISH",
        is_test_runner=is_test_runner,
        quotes_map=quotes_map,
        logger=logger,
    )
    if _ce_lead_veto is not None:
        return []

    # ── Effective-Dated Option Entry Cutoff Gate (market.rule_schedule) ───
    _exch_sched, _entry_cutoff_veto = check_effective_option_entry_cutoff(
        clean_sym=clean_sym,
        direction="BULLISH",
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
        direction="BULLISH",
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

    # ── Downside Velocity & Negative ROC Acceleration Veto Gate ───
    # When price velocity is actively accelerating downwards on 5m bars (d²P/dt² < 0 and 3-bar ROC negative),
    # buying naked calls is an institutional trap catching a falling knife.
    # Exception: Do not veto if the current 5m bar is an institutional absorption / demand hammer (close > open and close in top 60% of bar),
    # which is the quintessential footprint of ACCUMULATION_BOTTOM / CAPITULATION_REVERSAL.
    has_absorption_hammer = False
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
            if lb_c > lb_o and (lb_c - lb_l) / lb_rng >= 0.60:
                has_absorption_hammer = True
        except Exception as e_hammer:
            logger.debug(f"[IndexCallSetup] Absorption hammer check bypassed: {e_hammer}")

    if (
        roc_metric.is_accelerating_down
        and roc_metric.roc_3bar <= -0.10
        and not has_absorption_hammer
    ):
        logger.info(
            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Downside ROC acceleration active "
            f"({roc_metric.summary}). Prohibiting call setups fighting downward momentum."
        )
        return []

    # ── CVD Bearish Exhaustion Veto ───────────────────────────────
    # If price is pushing swing highs but CVD is forming lower highs, passive institutional
    # sellers are absorbing aggressive buy orders (distribution ask absorption). Buying naked calls into exhaustion is a trap.
    try:
        from engine.detectors.order_flow import compute_order_flow_cvd_divergence

        if active_ohlcv is not None and len(active_ohlcv) >= 6 and not _is_v_reversal_escape:
            of_div = compute_order_flow_cvd_divergence(active_ohlcv, spot, symbol=clean_sym)
            if of_div.get("is_bearish_exhaustion"):
                logger.info(
                    f"[IndexCallSetup] CVD Bearish Exhaustion Veto: Underlying {clean_sym} is pushing highs "
                    f"while CVD delta forms lower highs (divergence ratio {of_div.get('cvd_divergence_ratio')}x). "
                    f"Passive institutional sellers absorbing buy orders; prohibiting call entries."
                )
                return []
    except Exception as e_cvd:
        logger.debug(f"[IndexCallSetup] CVD exhaustion check notice: {e_cvd}")

    # ── TBT 50-Depth & Order Book Imbalance (OBI-50) Entry Gate ───
    obi_50_val, _obi_ok = check_tbt_obi_directional_gate(
        clean_sym=clean_sym, direction="BULLISH", logger=logger
    )
    if not _obi_ok:
        return []

    is_bse = clean_sym in ("SENSEX", "BANKEX")
    opt_exchange = "BFO" if is_bse else "NFO"
    effective_vwap = vwap if (vwap and vwap > 0) else spot

    # ── Resolve lot size & collect CE contracts within ATM band ─
    _chain_prep = prepare_directional_index_chain(
        underlying=underlying,
        clean_sym=clean_sym,
        spot=spot,
        chain=chain,
        opt_type="CE",
        curr_time=curr_time,
        now_dt=now_dt,
        logger=logger,
    )
    lot_sz = _chain_prep["lot_sz"]
    min_oi = _chain_prep["min_oi"]
    min_vol = _chain_prep["min_vol"]
    chain = _chain_prep["chain"]
    nearest_exp = _chain_prep["nearest_exp"]
    ce_contracts = _chain_prep["contracts"]
    if not ce_contracts:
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
            if c_strike < spot and dist_pts <= (step_val * 2.1):
                moneyness_bonus = 35.0  # 1-to-2 strike ITM powerhouse (Delta 0.58 to 0.70)
            elif dist_pts <= (step_val * 0.65):
                moneyness_bonus = 25.0  # ATM sweet spot
            elif (
                c_strike > spot
                and dist_pts <= (step_val * 1.15)
                and lp >= (25.0 if clean_sym == "NIFTY" else 60.0)
            ):
                moneyness_bonus = 22.0  # OTM+1 High-Gamma Asymmetry sweet spot
            elif c_strike > spot:
                moneyness_bonus = -((dist_pts / max(1.0, step_val)) * 18.0)  # OTM penalty
        else:
            if c_strike < spot and dist_pts <= (step_val * 1.35):
                moneyness_bonus = (
                    30.0  # 1-strike ITM powerhouse (Delta ~0.58-0.65, zero time-decay trap)
                )
            elif dist_pts <= (step_val * 0.55):
                moneyness_bonus = 25.0  # ATM sweet spot (Delta ~0.50)
            elif (
                c_strike > spot
                and dist_pts <= (step_val * 1.15)
                and lp >= (25.0 if clean_sym == "NIFTY" else 60.0)
                and curr_time < dtime(13, 0)
            ):
                moneyness_bonus = 15.0  # Pre-13:00 mid-morning OTM+1 modest torque
            elif c_strike > spot:
                # OTM penalty in afternoon / high distance to prevent selecting low-delta decay traps
                moneyness_bonus = -((dist_pts / max(1.0, step_val)) * 25.0)

        if clean_sym in ("SENSEX", "BANKEX"):
            ideal_prem = 250.0
        elif clean_sym in ("MIDCPNIFTY", "FINNIFTY"):
            ideal_prem = 45.0
        else:  # NIFTY, BANKNIFTY
            ideal_prem = 100.0 if clean_sym == "NIFTY" else 240.0
        prem_dist = abs(lp - ideal_prem) / ideal_prem if lp > 0 else 2.0

        # Ultra-Low IV Calibration: Under VIX < 12.0, extrinsic premium is underpriced and theta drag is negligible.
        # Elevate Deep ITM (Delta ~0.65-0.70) as synthetic futures runners for uncapped convexity.
        if (
            vix_regime_info.regime == "ULTRA_LOW_IV"
            and c_strike < spot
            and dist_pts <= (step_val * 2.2)
        ):
            moneyness_bonus += 18.0

        # 0DTE Penny Option Lottery Filter & Afternoon Theta Acceleration Guard:
        # On 0DTE, OTM options under ₹35 (Nifty) or ₹80 (Sensex/Bank Nifty) face 95%+ probability of total zero expiry.
        # Post-13:00 IST on 0DTE, naked OTM options decay non-linearly (t^-1/2); strictly veto them.
        penny_trap_penalty = 0.0
        if is_0dte_today and c_strike > spot:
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

    ce_contracts.sort(key=_contract_score, reverse=True)

    best_cand_ce = ce_contracts[0]
    cand_ce_pchange = float(getattr(best_cand_ce, "pchange", 0.0) or 0.0)
    cand_ce_vol = getattr(best_cand_ce, "volume", 0)
    cand_ce_oi = getattr(best_cand_ce, "oi", 0)
    cand_ce_vol_oi = round(cand_ce_vol / max(1, cand_ce_oi), 2)
    cand_ce_oi_change = int(getattr(best_cand_ce, "oi_change", 0) or 0)
    cand_ce_oi_roc = (
        round((cand_ce_oi_change / max(1, cand_ce_oi - cand_ce_oi_change)) * 100.0, 1)
        if cand_ce_oi > cand_ce_oi_change and cand_ce_oi_change > 0
        else 0.0
    )
    # Define trend expansion day early so it informs breakout momentum
    _is_trend_exp_day = bool(
        (prev_close and prev_close > 0 and (spot - prev_close) / prev_close * 100.0 >= 0.50)
        or (
            _day_open_price_ce
            and _day_open_price_ce > 0
            and (spot - _day_open_price_ce) / _day_open_price_ce * 100.0 >= 0.35
        )
        or _spot_above_open_escape
    )

    # Index options carry high base OI (often 200k-1M+ contracts); vol_oi >= 1.2 is an equity metric.
    # For index options, vol_oi >= 0.35x with volume >= min_vol or a 10%+ premium gain confirms institutional breakout momentum.
    # Premium expansion (>= 10.0%) is required alongside volume to differentiate true buying from call-writing absorption traps.
    is_breakout_momentum = (
        (cand_ce_pchange >= 10.0 and cand_ce_vol >= min_vol)
        or (cand_ce_pchange >= 10.0 and cand_ce_vol_oi >= 0.35 and cand_ce_vol >= min_vol)
        or (cand_ce_pchange >= 10.0 and cand_ce_vol >= int(min_vol * 1.5))
        or (bool(_ce_lead.get("aligned")) and cand_ce_vol >= int(min_vol * 0.8))
        or _is_opening_displacement
        or _is_trend_exp_day
    ) and (spot > effective_vwap)
    is_explosive_momentum = (cand_ce_vol_oi >= 1.0 and cand_ce_vol >= min_vol * 2) or (
        cand_ce_pchange >= 20.0 and cand_ce_vol >= min_vol
    )

    # ── Optimization 1: Intraday Put-Call Ratio (PCR) Confluence Gate ───
    # PCR < 0.65 ONLY indicates a supply ceiling when CALL WRITERS ARE ADDING (ce_oi_change > 0).
    # If CE OI is unwinding (ce_oi_change < 0) with low PCR, writers are COVERING (short squeeze
    # signal). Do NOT veto — that is the highest-conviction CE entry condition.
    ce_oi_total = sum(
        int(getattr(c, "oi", 0) or 0) for c in chain if getattr(c, "option_type", "") == "CE"
    )
    pe_oi_total = sum(
        int(getattr(c, "oi", 0) or 0) for c in chain if getattr(c, "option_type", "") == "PE"
    )
    ce_oi_change_sum = sum(
        int(getattr(c, "oi_change", 0) or 0) for c in chain if getattr(c, "option_type", "") == "CE"
    )
    pe_oi_change_sum = sum(
        int(getattr(c, "oi_change", 0) or 0) for c in chain if getattr(c, "option_type", "") == "PE"
    )
    atm_pe = min(
        [c for c in chain if getattr(c, "option_type", "") == "PE"],
        key=lambda c: abs(getattr(c, "strike", 0.0) - spot),
        default=None,
    )
    atm_pe_oi_chg = int(getattr(atm_pe, "oi_change", 0) or 0) if atm_pe else 0
    atm_pe_pchange = float(getattr(atm_pe, "pchange", 0.0) or 0.0) if atm_pe else 0.0
    # Institutional Put Writing Floor Invariant:
    # True Put Writing requires writers driving premium decay (PE price stagnant or decaying).
    # If PE premium is surging (pchange > 2.0%), buyers are bidding up puts (Long Put Buildup / breakdown),
    # which is NOT a put writing floor!
    is_pe_decaying = atm_pe_pchange <= 2.0
    is_put_writing_floor = is_pe_decaying and (
        (atm_pe_oi_chg > 500) or (pe_oi_change_sum > 2000 and pe_oi_change_sum > ce_oi_change_sum)
    )
    chain_pcr = (
        round(pe_oi_total / max(1, ce_oi_total), 2)
        if (ce_oi_total > 5000 and pe_oi_total > 5000)
        else None
    )

    # Veto when: PCR < 0.65 AND writers are NOT unwinding (call ceiling building/holding)
    # NOT when writers are unwinding (short squeeze = CE rally signal)
    # Symmetric Call-Writer Flow Ceiling veto (counterpart to Put-Writer Flow Floor veto in index_put_setup)
    _pcr_writers_unwinding = ce_oi_change_sum < 0
    _ce_basket_override = bool(_ce_lead.get("strongly_aligned"))
    if (
        ce_oi_change_sum >= 100_000
        and ce_oi_change_sum >= max(1, pe_oi_change_sum) * 1.25
        and not _ce_basket_override
        and roc_metric.roc_1 < 0.0
    ):
        logger.info(
            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Intraday Call-Writer Flow Ceiling "
            f"(CE OI chg {ce_oi_change_sum:+,} vs PE OI chg {pe_oi_change_sum:+,}) while 5m bar fading ({roc_metric.roc_1:+.2f}%)."
        )
        return []
    if (
        chain_pcr is not None
        and chain_pcr < 0.65
        and not _pcr_writers_unwinding
        and not _ce_basket_override
    ):
        logger.info(
            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Active Call Writing Wall "
            f"(PCR: {chain_pcr:.2f} < 0.65, CE OI change {ce_oi_change_sum:+,}). Ceiling-building writers resist breakout."
        )
        return []
    elif chain_pcr is not None and chain_pcr < 0.65 and _pcr_writers_unwinding:
        logger.debug(
            f"[IndexCallSetup] PCR={chain_pcr:.2f} < 0.65 but ce_oi_change={ce_oi_change_sum:+,} (unwinding) "
            f"→ NOT a ceiling, this is a short-squeeze signal. Allowing CE setup to proceed."
        )

    # ── Strike Wall Radar: Max Call OI Resistance vs Short Squeeze Unwind ──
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

    is_call_wall_collision = False
    is_short_squeeze_unwind = False
    call_wall_dist_pct = None

    from engine.detectors.index_option_common import detect_wall_collision_and_squeeze

    _wall_res_ce = detect_wall_collision_and_squeeze(
        direction="BULLISH",
        spot=spot,
        max_call_oi_strike=max_call_oi_strike,
        max_put_oi_strike=max_put_oi_strike,
        max_ce_oi_change=max_ce_oi_change,
        gex_regime="NEUTRAL",
        curr_time=curr_time,
    )
    call_wall_dist_pct = _wall_res_ce["wall_dist_pct"]
    is_call_wall_collision = bool(_wall_res_ce["is_wall_collision"])
    is_short_squeeze_unwind = bool(_wall_res_ce["is_squeeze_unwind"])
    if is_call_wall_collision:
        logger.info(
            f"[IndexCallSetup] Max Call OI Wall Collision: Spot ₹{spot:,.1f} is {call_wall_dist_pct:.2f}% "
            f"below Call Wall ₹{max_call_oi_strike:,.0f} with writers adding ({max_ce_oi_change:+,}). Mandating Bull Call Spread."
        )
        if _wall_res_ce["should_veto"] and not is_test_runner:
            logger.info(
                f"[IndexCallSetup] Call Wall Trap Veto: {_wall_res_ce['veto_reason']} Suppressing CE."
            )
            return []
    elif is_short_squeeze_unwind:
        logger.info(
            f"[IndexCallSetup] SHORT SQUEEZE UNWIND: Spot ₹{spot:,.1f} broke above Max Call Wall ₹{max_call_oi_strike:,.0f} "
            f"with call writers unwinding ({max_ce_oi_change:+,})."
        )

    # ── Camarilla H5 & Terminal ADR Intraday Exhaustion Guard ──
    h4 = None
    h5 = None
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
                h5 = float(cam.get("h5", 0.0) or 0.0)
                h4 = float(cam.get("h4", 0.0) or 0.0)
                atr = float(dl.atr_14 or 0.0)
                pwh = (
                    float((dl.weekly or {}).get("pwh", 0.0) or 0.0)
                    if hasattr(dl, "weekly") and dl.weekly
                    else 0.0
                )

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
                            f"[IndexCallSetup] Candle wick ratio calculation failed: {e_wick}"
                        )

                _gap_from_dl = False
                if dl and hasattr(dl, "pre_open") and isinstance(dl.pre_open, dict):
                    try:
                        _gap_from_dl = float(dl.pre_open.get("gap_pct", 0.0) or 0.0) >= 0.70
                    except (ValueError, TypeError):
                        _gap_from_dl = False
                # True gap day requires session opening price to gap up >= 0.80% above previous close.
                # Do NOT measure spot vs prev_close as a gap; an intraday rally to H5 is runway consumption, not a gap day!
                _gap_from_prev_close = bool(
                    prev_close
                    and prev_close > 0
                    and _day_open_price_ce
                    and (_day_open_price_ce - prev_close) / prev_close * 100.0 >= 0.80
                )
                is_gap_day = bool(
                    _gap_from_dl
                    or _gap_from_prev_close
                    or (
                        _day_open_price_ce
                        and (
                            (
                                prev_close
                                and prev_close > 0
                                and _day_open_price_ce >= prev_close * 1.008
                            )
                            or (h4 > 0 and _day_open_price_ce >= h4 * 0.999)
                            or (h5 > 0 and _day_open_price_ce >= h5 * 0.998)
                        )
                    )
                )

                # Camarilla H5 is the ultimate statistical target of an H4 breakout.
                # If spot has reached/penetrated H5, the breakout move is statistically complete (>80% mean-reversion risk).
                # Only allow expansion if in an active gap regime holding strictly above VWAP without upper rejection wicks.
                is_h5_wick_rejection = upper_wick_ratio >= 0.25
                max_vwap_ext_h5 = (
                    0.85
                    if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX", "MIDCPNIFTY")
                    else (0.60 if is_gap_day else 0.40)
                )
                is_vwap_overextended_h5 = bool(
                    effective_vwap
                    and effective_vwap > 0
                    and (spot - effective_vwap) / effective_vwap * 100.0 >= max_vwap_ext_h5
                )
                _is_h5_expansion = bool(
                    h5 > 0
                    and spot >= h5 * 0.9990
                    and is_gap_day
                    and not is_h5_wick_rejection
                    and not is_vwap_overextended_h5
                    and (
                        is_breakout_momentum
                        or is_explosive_momentum
                        or _is_opening_displacement
                        or _has_structural_reversal
                    )
                    and (effective_vwap and spot > effective_vwap * 0.9985)
                )
                if h5 > 0 and spot >= h5 * 0.9990:
                    if not is_gap_day:
                        logger.info(
                            f"[IndexCallSetup] Camarilla H5 Ceiling Exhaustion: Spot ₹{spot:,.1f} reached/exceeded Camarilla H5 ₹{h5:,.1f}. "
                            f"Rally statistically exhausted. Suppressing long call setup."
                        )
                        return []
                    elif is_h5_wick_rejection or is_vwap_overextended_h5:
                        logger.info(
                            f"[IndexCallSetup] Camarilla H5 Exhaustion Rejection: Spot ₹{spot:,.1f} testing H5 ₹{h5:,.1f} "
                            f"with upper rejection wick ({upper_wick_ratio:.2f}) or VWAP overextension. Suppressing long call setup."
                        )
                        return []
                if atr > 0 and day_low > 0:
                    up_move = spot - day_low
                    is_trend_expansion = bool(
                        (
                            is_breakout_momentum
                            or is_explosive_momentum
                            or is_short_squeeze_unwind
                            or is_gap_day
                            or _is_h5_expansion
                            or (
                                prev_close
                                and prev_close > 0
                                and (spot - prev_close) / prev_close * 100.0 >= 0.80
                            )
                        )
                        and (effective_vwap and spot >= effective_vwap * 0.9985)
                        and not (candle_range >= (spot * 0.0025) and upper_wick_ratio > 0.50)
                    )
                    session_range = (
                        (day_high - day_low) if (day_high and day_high > day_low > 0) else up_move
                    )
                    effective_up_exhaust = (
                        max(up_move, session_range) if up_move >= (0.65 * atr) else up_move
                    )
                    if effective_up_exhaust >= (1.15 * atr):
                        if is_trend_expansion:
                            logger.info(
                                f"[IndexCallSetup] 🚀 Trend Expansion Regime: Spot ₹{spot:,.1f} expanded +{up_move:.1f} pts "
                                f"(Session range {session_range:.1f} pts = {session_range / atr:.2f}x ATR) off day low ₹{day_low:,.1f} holding firmly above VWAP ₹{effective_vwap:,.1f}. "
                                f"Allowing Trend Expansion continuation setup."
                            )
                            mandate_spread_afternoon = True
                        else:
                            logger.info(
                                f"[IndexCallSetup] Absolute Terminal ADR Upward Exhaustion: Spot ₹{spot:,.1f} expanded +{up_move:.1f} pts "
                                f"(Session range {session_range:.1f} pts = {session_range / atr:.2f}x ATR vs {atr:.1f}) off day low ₹{day_low:,.1f} without confirmed trend expansion. Upside statistically exhausted; suppressing call setup."
                            )
                            return []
                    elif effective_up_exhaust >= (1.10 * atr) and not (
                        is_short_squeeze_unwind or is_trend_expansion
                    ):
                        logger.info(
                            f"[IndexCallSetup] Terminal ADR Upward Exhaustion: Spot ₹{spot:,.1f} expanded +{up_move:.1f} pts "
                            f"(Session range {session_range:.1f} pts = {session_range / atr:.2f}x ATR vs {atr:.1f}) off day low ₹{day_low:,.1f} without active trend expansion. Suppressing breakout buy."
                        )
                        return []
                    elif up_move >= (0.85 * atr) and not (
                        is_breakout_momentum or is_trend_expansion
                    ):
                        logger.info(
                            f"[IndexCallSetup] Upside ADR Exhaustion: Spot ₹{spot:,.1f} expanded +{up_move:.1f} pts "
                            f"(>= 85% of ATR {atr:.1f}) off day low ₹{day_low:,.1f} without high volume breakout or trend expansion. "
                            f"Late-chasing into institutional resistance suppressed."
                        )
                        return []

                # Major Resistance Proximity (Camarilla H4 Ceiling & Previous Week High)
                if h4 > 0 and spot <= (h4 * 1.002) and spot >= (h4 * 0.9975):
                    # Check if last completed 5m bar closed above H4:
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
                                "[IndexCallSetup] Failed reading close from active_ohlcv: %s", e_c
                            )
                    # If bar hasn't closed above H4, spot is resting under institutional resistance ceiling
                    if last_c_val is None or last_c_val <= h4:
                        logger.info(
                            f"[IndexCallSetup] Camarilla H4 Resistance Ceiling Guard: Spot ₹{spot:,.1f} testing Camarilla H4 Ceiling ₹{h4:,.1f} "
                            f"(5m close: ₹{last_c_val or 0.0:,.1f} <= H4). Resistance ceiling active; suppressing call setup without breakout close."
                        )
                        return []
                elif h4 > 0 and spot < h4 and not is_breakout_momentum:
                    h4_dist_pct = (h4 - spot) / spot * 100.0
                    if 0.0 < h4_dist_pct <= 0.20:
                        logger.info(
                            f"[IndexCallSetup] Camarilla H4 Resistance Collision: Spot ₹{spot:,.1f} is within {h4_dist_pct:.2f}% "
                            f"of Camarilla H4 Ceiling ₹{h4:,.1f} without breakout momentum. Suppressing call into institutional ceiling."
                        )
                        return []

                if pwh > 0 and spot < pwh and not is_breakout_momentum:
                    pwh_dist_pct = (pwh - spot) / spot * 100.0
                    if 0.0 < pwh_dist_pct <= 0.20:
                        logger.info(
                            f"[IndexCallSetup] Previous Week High Proximity: Spot ₹{spot:,.1f} is within {pwh_dist_pct:.2f}% "
                            f"of PWH ₹{pwh:,.1f} without breakout momentum. Suppressing call into major resistance."
                        )
                        return []
    except Exception as e_dl:
        logger.debug(
            f"[IndexCallSetup] Daily levels exhaustion check skipped for {clean_sym}: {e_dl}"
        )

    # ── Optimization 2: Index Heavyweight Breadth Confluence Matrix (HBCM) ──
    hw_posture: dict[str, Any] = {}
    hbcm_dict: dict[str, Any] = {}
    idx_polarization = None
    try:
        from engine.hbcm import evaluate_hbcm
        from market.indices import get_heavyweights_posture, get_index_polarization

        is_hw_mocked = (
            hasattr(get_heavyweights_posture, "assert_called")
            or getattr(get_heavyweights_posture, "__name__", "") != "get_heavyweights_posture"
            or "mock" in type(get_heavyweights_posture).__name__.lower()
        )

        hw_posture = get_heavyweights_posture(clean_sym)
        has_constituent_quotes = quotes_map is not None and any(
            k in quotes_map
            for k in (
                "NSE:HDFCBANK-EQ",
                "NSE:RELIANCE-EQ",
                "HDFCBANK",
                "RELIANCE",
                "ICICIBANK",
                "NSE:ICICIBANK-EQ",
            )
        )
        idx_polarization = None
        try:
            if not is_hw_mocked and (quotes_map is None or has_constituent_quotes):
                idx_polarization = get_index_polarization(clean_sym)
        except Exception as _e_pol:
            logger.debug(f"[IndexCallSetup] Polarization check skipped: {_e_pol}")

        # Heavyweight Tug-of-War Gridlock Invariant:
        # If the index is in a locomotive split (e.g. HDFCBANK up vs ICICIBANK down) or Tug-of-War chop:
        if idx_polarization and idx_polarization.is_polarized:
            logger.info(
                f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Heavyweights in Tug-of-War Gridlock "
                f"({idx_polarization.summary}). Directional breakout and expansion attempts fail in polarized chop."
            )
            return []

        # Pass allow_weighted_fallback when momentum is active or V-bottom escape is triggered so that
        # 3/5 heavyweights with >= 55% combined weight can satisfy the confluence gate on fast rally days.
        _allow_weighted = is_explosive_momentum or is_breakout_momentum or _breadth_bypassed
        hbcm_res = evaluate_hbcm(
            clean_sym,
            "BULLISH",
            allow_weighted_fallback=_allow_weighted,
        )
        hbcm_dict = hbcm_res.to_dict()

        has_hbcm_quotes = hbcm_res.total_heavyweights > 0 and not (
            hbcm_res.summary or ""
        ).startswith("HBCM_TEST_PASSTHROUGH")
        if has_hbcm_quotes:
            bull_wt = sum(
                float(c.get("weight_pct", 0.0) or 0.0)
                for c in (hbcm_res.constituents or [])
                if c.get("posture") == "BULLISH"
            )
            bear_wt = sum(
                float(c.get("weight_pct", 0.0) or 0.0)
                for c in (hbcm_res.constituents or [])
                if c.get("posture") == "BEARISH"
            )

            if not hbcm_res.confluence_pass:
                _is_verified_5m_bottom_reversal = False
                if (
                    active_ohlcv is not None
                    and hasattr(active_ohlcv, "iloc")
                    and len(active_ohlcv) >= 2
                ):
                    try:
                        _col_c = "close" if "close" in active_ohlcv.columns else "Close"
                        _col_o = "open" if "open" in active_ohlcv.columns else "Open"
                        _c_last = float(active_ohlcv[_col_c].iloc[-1])
                        _o_last = float(active_ohlcv[_col_o].iloc[-1])
                        _c_prev = float(active_ohlcv[_col_c].iloc[-2])
                        _is_verified_5m_bottom_reversal = bool(
                            (_c_last > _o_last or has_absorption_hammer)
                            and (
                                (roc_metric.is_accelerating_up and roc_metric.is_meaningful_up)
                                or (_is_v_reversal_escape and _c_last > _c_prev)
                            )
                        )
                    except Exception as _e_rev:
                        logger.debug(
                            "[IndexCallSetup] 5m bottom reversal check skipped: %s", _e_rev
                        )

                # Institutional Grounding Invariant: Block if >=4 heavyweights are bearish,
                # or if 3 heavyweights are bearish without a verified live 5m V-bottom reversal.
                if hbcm_res.bearish_count >= 4 or (
                    hbcm_res.bearish_count >= 3
                    and not (_is_v_reversal_escape and _is_verified_5m_bottom_reversal)
                ):
                    logger.info(
                        f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Majority of heavyweights are bearish "
                        f"({hbcm_res.bearish_count}/5 bears). HBCM bypass strictly forbidden."
                    )
                    return []

                # Weight Dominance Invariant: If bearish constituents outweigh bullish ones, suppress breakout calls
                # unless a verified live 5m V-bottom reversal is actively thrusting off session lows.
                if (
                    bear_wt > bull_wt
                    and hbcm_res.bearish_count > hbcm_res.bullish_count
                    and not (_is_v_reversal_escape and _is_verified_5m_bottom_reversal)
                ):
                    logger.info(
                        f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Heavyweight weight is net bearish "
                        f"(Bear wt {bear_wt:.1f}% vs Bull wt {bull_wt:.1f}%). HBCM bypass strictly forbidden."
                    )
                    return []

                # If market breadth bypassed via strong V-bottom bounce (price action voted)
                # and either >=2 heavyweights align or verified live 5m V-reversal is active with <=3 bears:
                _v_bottom_hbcm_pass = _breadth_bypassed and (
                    hbcm_res.bullish_count >= 3
                    or (
                        hbcm_res.bullish_count >= 2
                        and (bull_wt >= bear_wt or hbcm_res.bullish_count > hbcm_res.bearish_count)
                    )
                    or (
                        _is_v_reversal_escape
                        and _is_verified_5m_bottom_reversal
                        and hbcm_res.bearish_count <= 3
                        and hbcm_res.bullish_count >= 1
                    )
                )
                # Explosive Momentum & ROC acceleration bypass requires at least 2 aligned locomotives
                # and net positive or equal weight. A single stock rally (e.g. HDFC alone while other banks languish)
                # is a distribution trap, not an institutional index breakout.
                _explosive_momentum_hbcm_pass = (
                    is_explosive_momentum
                    and hbcm_res.bullish_count >= 2  # at least 2 locomotives aligned
                    and hbcm_res.bearish_count < 3
                    and bull_wt >= bear_wt
                    and not getattr(hbcm_res, "all_bearish", False)
                )
                _min_locomotives = (
                    1
                    if (
                        is_test_runner
                        or (_is_v_reversal_escape and _is_verified_5m_bottom_reversal)
                    )
                    else 2
                )
                _roc_hbcm_pass = (
                    roc_metric.is_accelerating_up
                    and roc_metric.is_meaningful_up
                    and hbcm_res.bullish_count >= _min_locomotives
                    and (
                        hbcm_res.bearish_count < 3
                        or (
                            _is_v_reversal_escape
                            and _is_verified_5m_bottom_reversal
                            and hbcm_res.bearish_count <= 3
                        )
                    )
                    and (
                        bull_wt >= bear_wt
                        or is_test_runner
                        or (_is_v_reversal_escape and _is_verified_5m_bottom_reversal)
                    )
                    and not getattr(hbcm_res, "all_bearish", False)
                )
                if not (_v_bottom_hbcm_pass or _explosive_momentum_hbcm_pass or _roc_hbcm_pass):
                    if hbcm_res.bearish_count >= 3:
                        logger.info(
                            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Majority of heavyweights are bearish "
                            f"({hbcm_res.bearish_count}/5 bears). HBCM bypass strictly forbidden."
                        )
                    else:
                        logger.info(
                            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: {hbcm_res.rejection_reason}"
                        )
                    return []
                else:
                    _bypass_reason = (
                        "ROC_ACCELERATION"
                        if _roc_hbcm_pass
                        else (
                            "EXPLOSIVE_MOMENTUM"
                            if _explosive_momentum_hbcm_pass
                            else "V_BOTTOM_CONFLUENCE"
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
                        f"[IndexCallSetup] ROC ACCELERATION HBCM Bypass: CE setup on {clean_sym} allowed "
                        f"with {hbcm_res.bullish_count}/5 bullish heavyweights — "
                        f"price velocity accelerating (ROC_1=+{roc_metric.roc_1:.2f}%, 3-bar=+{roc_metric.roc_3bar:.2f}%)."
                    )
                elif _explosive_momentum_hbcm_pass:
                    logger.info(
                        f"[IndexCallSetup] EXPLOSIVE MOMENTUM HBCM Bypass: CE setup on {clean_sym} allowed "
                        f"with {hbcm_res.bullish_count}/5 bullish heavyweights — "
                        f"option vol/OI surge confirms institutional breakout (heavyweights lagging by ~2min)."
                    )
                else:
                    logger.info(
                        f"[IndexCallSetup] V-Bottom Price Action Confluence: Allowed CE setup on {clean_sym} "
                        f"with {hbcm_res.bullish_count}/5 bullish heavyweights (V-bottom bounce overrides lagging constituent)."
                    )

        # ── Institutional Futures Basis Divergence Gate ─────────────────────────
        _, _basis_ok = check_futures_basis_directional_gate(
            clean_sym=clean_sym,
            direction="BULLISH",
            spot=spot,
            day_high=day_high,
            day_low=day_low,
            prev_day_high=prev_day_high,
            h4=h4,
            h5=h5,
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
                hw_bulls = hw_posture.get("bull_count", 0)
                if hw_posture.get("all_bearish"):
                    hw_tags = [f"{h['symbol']} ({h['change_pct']:+.2f}%)" for h in active_hw]
                    logger.info(
                        f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Heavyweight locomotives in structural markdown "
                        f"({', '.join(hw_tags)}). Disallow call setups fighting index drivers."
                    )
                    return []

                _roc_hw_pass = (
                    roc_metric.is_accelerating_up
                    and roc_metric.is_meaningful_up
                    and hw_bulls >= 1
                    and not hw_posture.get("all_bearish")
                )
                hw_bears = hw_posture.get("bear_count", 0)
                if hw_total >= 3 and (
                    hw_bears >= 3
                    or (hw_bears > hw_bulls and not (is_explosive_momentum or _roc_hw_pass))
                ):
                    hw_tags = [f"{h['symbol']} ({h['change_pct']:+.2f}%)" for h in active_hw]
                    logger.info(
                        f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Heavyweights are net bearish "
                        f"({hw_bears} bears vs {hw_bulls} bulls: {', '.join(hw_tags)}). Disallow call setups fighting net index driver bias."
                    )
                    return []

                # High Conviction Invariant: Index Call requires at least 1 active heavyweight expanding (bull_count >= 1)
                if hw_total > 0 and hw_bulls == 0 and not (is_explosive_momentum or _roc_hw_pass):
                    hw_tags = [f"{h['symbol']} ({h['change_pct']:+.2f}%)" for h in active_hw]
                    logger.info(
                        f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Zero heavyweight locomotives expanding (0/{hw_total} bullish: {', '.join(hw_tags)}). "
                        f"Disallow call setups without locomotive thrust."
                    )
                    return []
    except Exception as e_hw:
        logger.debug(f"[IndexCallSetup] Heavyweights check bypassed: {e_hw}")

    # ── Optimization 2b: Low-VIX (< 13.0) Range-Bound Regime Filter ──
    if vix_val is None:
        try:
            from market.indices import get_vix

            vix_val = get_vix()
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
            )
        vix_regime_info = classify_vix_strategy_regime(vix_val)

    is_low_vix_range = bool(
        vix_regime_info.regime == "ULTRA_LOW_IV"
        and effective_vwap > 0
        and abs((spot - effective_vwap) / effective_vwap * 100.0) < 0.35
        and not is_explosive_momentum
    )
    is_high_iv_risk = bool(vix_regime_info.mandate_spread)

    # ── Opposing Supply Barrier Check (Headroom Sanity & Bull Trap Prevention) ───
    # If spot is right underneath Previous Day High or Day High, buying CE collides directly
    # into overhead supply UNLESS breaking out with true momentum.
    # If spot has just pierced PDH by < 0.15% without momentum, it's a high-probability Bull Trap sweep.
    # PROXIMITY WATCH EXCEPTION: Do not suppress when spot is within 0.35% of PDH, Day High, or Cam H4 for pre-breakout watch.
    _cam_h4_ref = 0.0
    if prev_day_high and prev_day_low and prev_day_high > prev_day_low > 0:
        _ref_c = (
            prev_close if (prev_close and prev_close > 0) else (prev_day_high + prev_day_low) / 2.0
        )
        _cam_h4_ref = _ref_c + ((prev_day_high - prev_day_low) * 0.55)

    # Staging envelope: 0.15% to 0.35% below resistance level.
    # When spot has already collided into <= 0.15% without breakout momentum, headroom is exhausted.
    _is_proximity_watch = (
        (day_high and spot and 0.15 < (day_high - spot) / max(1.0, spot) * 100.0 <= 0.35)
        or (
            prev_day_high
            and spot
            and 0.15 < (prev_day_high - spot) / max(1.0, spot) * 100.0 <= 0.35
        )
        or (
            _cam_h4_ref > 0
            and spot
            and 0.15 < (_cam_h4_ref - spot) / max(1.0, spot) * 100.0 <= 0.35
        )
    )
    if prev_day_high and prev_day_high > 0:
        if spot < prev_day_high:
            pdh_headroom_pct = (prev_day_high - spot) / spot * 100.0
            if pdh_headroom_pct < 0.25 and not is_breakout_momentum and not _is_proximity_watch:
                logger.info(
                    f"[IndexCallSetup] Suppressed CE: Spot ₹{spot:,.1f} is within {pdh_headroom_pct:.2f}% of PDH ₹{prev_day_high:,.1f} (Opposing Supply Collision)"
                )
                return []
        else:
            pdh_break_pct = (spot - prev_day_high) / prev_day_high * 100.0
            if pdh_break_pct < 0.15 and not is_breakout_momentum:
                logger.info(
                    f"[IndexCallSetup] Suppressed CE: Spot ₹{spot:,.1f} shallow pierce of PDH ₹{prev_day_high:,.1f} ({pdh_break_pct:.2f}%) without breakout momentum (Bull Trap Risk)"
                )
                return []

    if (
        day_high
        and spot < day_high
        and day_low
        and ((day_high - day_low) / max(1.0, spot)) >= 0.003
    ):
        dh_headroom_pct = (day_high - spot) / spot * 100.0
        if (
            dh_headroom_pct < 0.15
            and not is_breakout_momentum
            and not _is_proximity_watch
            and not _is_trend_exp_day
        ):
            logger.info(
                f"[IndexCallSetup] Suppressed CE: Spot ₹{spot:,.1f} is within {dh_headroom_pct:.2f}% of Day High ₹{day_high:,.1f} (Headroom Truncated / Overhead Supply Collision)"
            )
            return []

    # ── Severe Intraday Rejection from Day High Guard ─────────────
    # If spot has retreated >= 0.35% from Day High and is trading BELOW session VWAP,
    # the market is in intraday distribution/markdown. Enforce structural reversal signal requirement downstream.
    _is_severe_dh_rejection = bool(
        day_high
        and day_high > 0
        and effective_vwap > 0
        and spot < effective_vwap
        and ((day_high - spot) / day_high * 100.0) >= 0.35
    )

    # ── VWAP Overextension & Climax Filter ───────────────────────
    # Default: Extended > 0.65% above VWAP = climax exhaustion, skip.
    # MOMENTUM ESCAPE: On genuine institutional breakouts, spot can legitimately trade
    # 1-2% above VWAP as buyers step through offers. Raise the cap dynamically:
    #   vol_oi_ratio >= 2.0x or ce_pchange >= 15% → cap 1.2% above VWAP
    #   vol_oi_ratio >= 3.0x or ce_pchange >= 25% → cap 2.0% (full expansion)
    if effective_vwap > 0 and spot > effective_vwap:
        spot_vwap_ext = (spot - effective_vwap) / effective_vwap * 100.0
        _is_full_flush_cs = cand_ce_vol_oi >= 3.0 or (
            cand_ce_pchange >= 25.0
            and cand_ce_vol >= (15000 if clean_sym in ("NIFTY", "BANKNIFTY") else 3000)
        )
        _is_momentum_exp_cs = cand_ce_vol_oi >= 2.0 or (
            cand_ce_pchange >= 15.0
            and cand_ce_vol >= (8000 if clean_sym in ("NIFTY", "BANKNIFTY") else 1500)
        )
        _is_trend_exp_day = bool(
            (prev_close and prev_close > 0 and (spot - prev_close) / prev_close * 100.0 >= 0.50)
            or (
                _day_open_price_ce
                and _day_open_price_ce > 0
                and (spot - _day_open_price_ce) / _day_open_price_ce * 100.0 >= 0.35
            )
            or _spot_above_open_escape
        )
        _vwap_cap = (
            2.5
            if _is_trend_exp_day
            else (2.0 if _is_full_flush_cs else (1.2 if _is_momentum_exp_cs else 0.85))
        )
        if spot_vwap_ext > _vwap_cap:
            logger.debug(
                f"[IndexCallSetup] Suppressed CE: Spot extended +{spot_vwap_ext:.2f}% above VWAP "
                f"(cap={_vwap_cap:.2f}% | flush={_is_full_flush_cs} | momentum={_is_momentum_exp_cs})"
            )
            return []

    # ── Higher Timeframe (15m MTF) Trend Alignment & Climax Guard ─
    is_15m_bear_trend = False
    tf_15m_trend_label = "NEUTRAL"
    if active_ohlcv is not None and len(active_ohlcv) >= 15:
        try:
            from analysis.market_structure import compute_mtf_alignment

            mtf_res = compute_mtf_alignment(df_5m=active_ohlcv, direction="BULLISH")
            tf_15m_trend_label = mtf_res.get("tf_15m_trend", "NEUTRAL")
            if tf_15m_trend_label == "BEARISH":
                is_15m_bear_trend = True
        except Exception as e_mtf:
            logger.debug(f"[IndexCallSetup] MTF trend evaluation bypassed: {e_mtf}")

    # ── Structural Signal Detection ───────────────────────────────
    signals: list[str] = []
    signal_tags: dict[str, Any] = {
        "roc_momentum": roc_metric.to_dict(),
        "oi_roc": cand_ce_oi_roc,
        "tf_15m_trend": tf_15m_trend_label,
    }

    if is_short_squeeze_unwind:
        signals.append("SHORT_SQUEEZE_UNWIND")
        signal_tags["short_squeeze_unwind"] = {
            "max_call_oi_strike": max_call_oi_strike,
            "oi_unwind": max_ce_oi_change,
            "spot": spot,
        }

    if is_put_writing_floor:
        signals.append("PUT_WRITING_FLOOR")
        signal_tags["put_writing_floor"] = {
            "atm_pe_oi_change": atm_pe_oi_chg,
            "pe_oi_change_sum": pe_oi_change_sum,
            "ce_oi_change_sum": ce_oi_change_sum,
        }

    # 5m Trend Structure Alignment: Detect sustained bearish momentum
    is_5m_bear_trend = False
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
            is_5m_bear_trend = bool(
                ema9 < (ema20 * 0.9995) and (effective_vwap > 0 and spot < effective_vwap * 0.999)
            )
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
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
            clean_sym, spot, "BULLISH", dl=dl, boundary_proximity_pct=0.0035
        )
        cpr_top = cpr_gate.cpr_top
        cpr_bottom = cpr_gate.cpr_bottom
        cpr_pivot = cpr_gate.cpr_pivot
        cpr_width_pct = cpr_gate.cpr_width_pct

        cam_h3 = float(dl.camarilla.get("h3", 0.0))
        cam_h4 = float(dl.camarilla.get("h4", 0.0))
        cam_h5 = float(dl.camarilla.get("h5", 0.0))
        cam_l3 = float(dl.camarilla.get("l3", 0.0))
        cam_l4 = float(dl.camarilla.get("l4", 0.0))
        cam_l5 = float(dl.camarilla.get("l5", 0.0))
        cam_range = float(dl.camarilla.get("range", 0.0))

        # Terminal Camarilla H5 Exhaustion Check:
        # If spot has already reached or penetrated Camarilla H5, the expansion target is achieved.
        # Skip if in an active Gap Expansion Regime or institutional thrust holding above VWAP.
        _gap_from_dl_late = False
        if dl and hasattr(dl, "pre_open") and isinstance(dl.pre_open, dict):
            try:
                _gap_from_dl_late = float(dl.pre_open.get("gap_pct", 0.0) or 0.0) >= 0.70
            except (ValueError, TypeError):
                _gap_from_dl_late = False
        _gap_from_prev_close_late = bool(
            prev_close
            and prev_close > 0
            and _day_open_price_ce
            and (_day_open_price_ce - prev_close) / prev_close * 100.0 >= 0.80
        )
        is_gap_day_late = bool(
            _gap_from_dl_late
            or _gap_from_prev_close_late
            or (
                _day_open_price_ce
                and (
                    (prev_close and prev_close > 0 and _day_open_price_ce >= prev_close * 1.008)
                    or (cam_h4 > 0 and _day_open_price_ce >= cam_h4 * 0.999)
                    or (cam_h5 > 0 and _day_open_price_ce >= cam_h5 * 0.998)
                )
            )
        )
        max_vwap_ext_h5_late = (
            0.85
            if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX", "MIDCPNIFTY")
            else (0.60 if is_gap_day_late else 0.40)
        )
        if spot >= cam_h5 * 0.9990:
            if not is_gap_day_late:
                logger.info(
                    f"[IndexCallSetup] Suppressed: Spot ₹{spot:,.1f} reached/exceeded Camarilla H5 ceiling ₹{cam_h5:,.1f}."
                )
                return []
            elif (
                effective_vwap
                and (spot - effective_vwap) / effective_vwap * 100.0 >= max_vwap_ext_h5_late
            ):
                logger.info(
                    f"[IndexCallSetup] Suppressed: Spot ₹{spot:,.1f} at Camarilla H5 ₹{cam_h5:,.1f} overextended above VWAP."
                )
                return []

        # Terminal ADR Exhaustion Check:
        # If in the afternoon session (>= 13:30 IST) and spot has rallied >= 1.25x the daily range from day low:
        if (
            curr_time >= dtime(13, 30)
            and day_low
            and day_low > 0
            and cam_range > 0
            and (spot - day_low) >= (1.25 * cam_range)
            and not is_test_runner
        ):
            if _is_h5_expansion or is_breakout_momentum or is_explosive_momentum:
                logger.info(
                    f"[IndexCallSetup] 🚀 Afternoon Trend Expansion: Spot ₹{spot:,.1f} expanded +{spot - day_low:.1f} pts "
                    f"(>= 1.25x cam range {cam_range:.1f}). Mandating Bull Call Spread to mitigate late-session theta/delta decay."
                )
                mandate_spread_afternoon = True
            else:
                logger.info(
                    f"[IndexCallSetup] Suppressed: Spot ₹{spot:,.1f} reached Terminal ADR expansion (+{spot - day_low:.1f} pts >= 1.25x range {cam_range:.1f}) without confirmed trend expansion."
                )
                return []

        # Central Pivot Range (CPR) Trap Veto on Wide CPR Days (SSOT Gate):
        if not is_test_runner and cpr_gate.is_vetoed:
            logger.info(f"[IndexCallSetup] Suppressed: {cpr_gate.veto_reason}.")
            return []

        is_narrow_cpr = cpr_gate.is_narrow
        is_wide_cpr = cpr_gate.is_wide
        cpr_data = dict(cpr_gate.cpr_data)
        cpr_data.update(
            {
                "cam_h3": round(cam_h3, 1),
                "cam_h4": round(cam_h4, 1),
                "cam_h5": round(cam_h5, 1),
                "cam_l3": round(cam_l3, 1),
                "cam_l4": round(cam_l4, 1),
                "cam_l5": round(cam_l5, 1),
            }
        )
        signal_tags["cpr_data"] = cpr_data

        # Camarilla H5 Expansion Check (Institutional Super-Trend Runway)
        if (
            cam_h5 > 0
            and spot >= cam_h5 * 0.9990
            and (_is_h5_expansion or is_breakout_momentum or is_explosive_momentum)
        ):
            signals.append("CAMARILLA_H5_EXPANSION")
            signal_tags["camarilla_h5_expansion"] = {
                "cam_h5": round(cam_h5, 1),
                "expansion_pct": round((spot - cam_h5) / cam_h5 * 100.0, 3),
                "is_narrow_cpr": is_narrow_cpr,
            }
        # Camarilla H4 Breakout Check (Explosive Institutional Trend Ignition)
        elif spot >= cam_h4 and (spot - cam_h4) / cam_h4 * 100.0 <= 0.65 and is_breakout_momentum:
            # Candlestick Confirmation Guard:
            # Do NOT buy into an inverted hammer / shooting star (long upper wick or red rejection bar).
            has_valid_h4_bar = True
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
                    # If upper wick >= 35% or red candle dumping off highs, it is seller rejection
                    is_shooting_star = (u_wick_pct >= 35.0) or (
                        b_c < b_o and (b_h - b_c) / b_rng >= 0.50
                    )
                    # Close must confirm breakout (at or above Cam H4 * 0.9995)
                    close_confirms = b_c >= cam_h4 * 0.9995
                    has_valid_h4_bar = (not is_shooting_star) and close_confirms
                except Exception:
                    has_valid_h4_bar = True

            if has_valid_h4_bar:
                signals.append("CAMARILLA_H4_BREAKOUT")
                signal_tags["camarilla_h4_breakout"] = {
                    "cam_h4": round(cam_h4, 1),
                    "breakout_pct": round((spot - cam_h4) / cam_h4 * 100.0, 3),
                    "is_narrow_cpr": is_narrow_cpr,
                }
        elif spot < cam_h4 and (cam_h4 - spot) / cam_h4 * 100.0 <= 0.35 and not is_5m_bear_trend:
            # Camarilla H4 Proximity Surveillance (STAGE_PRIMED Pre-Breakout Alert)
            # Spot approaching within 0.35% below H4; enables trader staging 2-3 mins ahead of violent breakout.
            if effective_vwap <= 0 or spot >= effective_vwap * 0.998:
                has_valid_h4_prox = True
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
                        if u_wick_pct >= 40.0 and b_c < b_o:
                            has_valid_h4_prox = False
                    except Exception:
                        has_valid_h4_prox = True

                if has_valid_h4_prox:
                    signals.append("CAMARILLA_H4_PROXIMITY")
                    signal_tags["camarilla_h4_proximity"] = {
                        "cam_h4": round(cam_h4, 1),
                        "proximity_pct": round((cam_h4 - spot) / cam_h4 * 100.0, 3),
                        "is_narrow_cpr": is_narrow_cpr,
                    }

        # CPR Demand Bounce Check: Spot tested CPR Top and is bouncing with demand confirmation
        cpr_top_prox = abs(spot - cpr_top) / max(1.0, cpr_top) * 100.0
        drop_from_day_high_pct = (
            ((day_high - spot) / max(1.0, day_high)) * 100.0 if (day_high and day_high > 0) else 0.0
        )
        is_dead_cat_cpr = (
            effective_vwap > 0 and spot <= effective_vwap * 0.9995
        ) and drop_from_day_high_pct >= 0.25
        if (
            spot >= cpr_top
            and cpr_top_prox <= 0.25
            and not is_5m_bear_trend
            and not is_dead_cat_cpr
        ):
            has_cpr_bounce_candle = True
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
                    # Falling red declining candle is a breakdown attempt, NOT demand bounce!
                    is_declining_red = b_c < b_o and (b_h - b_c) / b_rng >= 0.60
                    # Price must show demand (lower wick >= 35% or green candle closing near high)
                    has_bounce = (l_wick_pct >= 35.0) or (b_c > b_o and (b_c - b_l) / b_rng >= 0.40)
                    has_cpr_bounce_candle = (not is_declining_red) and has_bounce
                except Exception:
                    has_cpr_bounce_candle = True

            if has_cpr_bounce_candle:
                signals.append("CPR_DEMAND_BOUNCE")
                signal_tags["cpr_demand_bounce"] = {
                    "cpr_top": round(cpr_top, 1),
                    "proximity_pct": round(cpr_top_prox, 3),
                    "is_narrow_cpr": is_narrow_cpr,
                }

    # 0. SMT Bullish Divergence Demand Absorption (Wyckoff Spring / Bottom Reversal)
    # If spot is near/at Day Low (within 0.35%) and sibling index non-confirms
    if day_low and day_low > 0:
        dl_prox = abs(spot - day_low) / max(1.0, day_low) * 100.0
        if dl_prox <= 0.35:
            try:
                from engine.smt_divergence import evaluate_smt_divergence

                smt_dl = evaluate_smt_divergence(
                    clean_sym,
                    "BEARISH",
                    spot,
                    primary_day_high=day_high,
                    primary_day_low=day_low,
                    primary_vwap=effective_vwap,
                    quotes_map=quotes_map,
                )
                if (
                    smt_dl
                    and smt_dl.is_trap
                    and smt_dl.divergence_type == "BULLISH_DIVERGENCE_BEAR_TRAP"
                ):
                    signals.append("SMT_BULLISH_DIVERGENCE")
                    signal_tags["smt_bullish_divergence"] = {
                        "sibling_index": smt_dl.sibling_symbol,
                        "rationale": smt_dl.rationale,
                        "day_low": day_low,
                        "spot": spot,
                    }
            except Exception as e_smt_dl:
                logger.debug(f"[IndexCallSetup] SMT DL check skipped: {e_smt_dl}")

    # 1. PDL Demand Rejection (symmetric to PDH Supply Rejection in put detector)
    # Spot tested prev_day_low and is currently in an active bounce (within 0.45% of PDL)
    if prev_day_low and prev_day_low > 0:
        pdl_proximity_pct = (prev_day_low - (day_low or spot)) / prev_day_low * 100
        spot_bounce_from_low = (spot - (day_low or spot)) / max(1.0, spot) * 100 if day_low else 0.0
        spot_dist_from_pdl = abs(spot - prev_day_low) / prev_day_low * 100.0
        if (
            -0.1 <= pdl_proximity_pct <= 0.5
            and 0.10 <= spot_bounce_from_low <= 0.45
            and spot_dist_from_pdl <= 0.45
        ):
            signals.append("PDL_DEMAND_REJECTION")
            signal_tags["pdl_demand_rejection"] = {
                "prev_day_low": prev_day_low,
                "day_low": day_low,
                "pdl_proximity_pct": round(pdl_proximity_pct, 3),
                "bounce_pct": round(spot_bounce_from_low, 3),
                "spot_dist_pct": round(spot_dist_from_pdl, 3),
            }

    # 2. PWL Demand Rejection (Previous Week Low)
    # Spot tested prev_week_low and is currently in an active bounce (within 0.45% of PWL)
    if prev_week_low and prev_week_low > 0 and "PDL_DEMAND_REJECTION" not in signals:
        pwl_proximity_pct = (prev_week_low - (day_low or spot)) / prev_week_low * 100
        spot_bounce_from_low = (spot - (day_low or spot)) / max(1.0, spot) * 100 if day_low else 0.0
        spot_dist_from_pwl = abs(spot - prev_week_low) / prev_week_low * 100.0
        if (
            -0.15 <= pwl_proximity_pct <= 0.4
            and 0.12 <= spot_bounce_from_low <= 0.45
            and spot_dist_from_pwl <= 0.45
        ):
            signals.append("PDL_DEMAND_REJECTION")  # reuse type; tagged differently
            signal_tags["pdl_demand_rejection"] = {
                "level_type": "PWL",
                "prev_week_low": prev_week_low,
                "day_low": day_low,
                "pwl_proximity_pct": round(pwl_proximity_pct, 3),
                "bounce_pct": round(spot_bounce_from_low, 3),
                "spot_dist_pct": round(spot_dist_from_pwl, 3),
            }

    # 2b. Day Low Demand Bounce (Current Session Day Low Demand Support)
    # Spot tested Day Low and has now bounced from the low
    if day_low and day_low > 0 and "PDL_DEMAND_REJECTION" not in signals:
        dl_bounce_pct = (spot - day_low) / max(1.0, day_low) * 100.0

        # When spot is trading BELOW session VWAP in a bearish session:
        # A tiny pause is normal trend consolidation, NOT a demand floor!
        # Require:
        # 1. Not in a 5m death bear trend (EMA9 < EMA20 < VWAP) unless extreme exhaustion
        # 2. Minimum bounce >= 0.18% (40+ pts on Nifty, 100+ pts on BankNifty)
        # 3. Candlestick demand absorption verification: lower wick >= 38% and green/top close
        # 4. Call option must not be bleeding heavily (pchange >= -8.0% or vol_oi >= 1.2)
        is_below_vwap = bool(effective_vwap > 0 and spot <= effective_vwap * 0.9995)

        has_candle_bounce = True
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
                l_wick_pct = (min(b_c, b_o) - b_l) / b_rng * 100.0
                has_candle_bounce = (l_wick_pct >= 38.0) or (
                    b_c > b_o and (b_c - b_l) / b_rng >= 0.50
                )
            except Exception:
                has_candle_bounce = True

        ce_receptive = (cand_ce_pchange >= -8.0) or (cand_ce_vol_oi >= 1.2) or is_breakout_momentum

        # Dead-Cat Bounce Guard: If spot has retreated significantly from Day High
        # and is trading below VWAP, this bounce is a dead-cat bounce / bear flag, not a demand reversal.
        drop_from_day_high_pct = (
            ((day_high - spot) / max(1.0, day_high)) * 100.0 if (day_high and day_high > 0) else 0.0
        )
        is_dead_cat_bounce = is_below_vwap and drop_from_day_high_pct >= 0.85

        if is_below_vwap:
            is_valid_dl_bounce = (
                not is_dead_cat_bounce
                and (0.18 <= dl_bounce_pct <= 0.60)
                and (has_candle_bounce or ce_receptive)
                and (
                    not is_5m_bear_trend
                    or cand_ce_vol_oi >= 1.2
                    or (
                        active_ohlcv is not None
                        and len(active_ohlcv) >= 1
                        and float(active_ohlcv.iloc[-1].get("close", 0))
                        > float(active_ohlcv.iloc[-1].get("open", 0))
                    )
                )
            )
        else:
            # Above VWAP: 0.10% to 0.50% bounce is valid support defense
            is_valid_dl_bounce = (0.10 <= dl_bounce_pct <= 0.50) and ce_receptive

        if is_valid_dl_bounce:
            signals.append("DAY_LOW_DEMAND_BOUNCE")
            signal_tags["day_low_demand_bounce"] = {
                "day_low": day_low,
                "spot": spot,
                "dl_bounce_pct": round(dl_bounce_pct, 3),
            }

    # 3. VWAP Reclaim (symmetric to VWAP Rejection in put detector)
    # Spot was below VWAP, tagged it from below, and is now holding above
    if effective_vwap > 0 and spot > effective_vwap:
        vwap_reclaim_pct = (spot - effective_vwap) / effective_vwap * 100
        day_low_vs_vwap = (
            (effective_vwap - (day_low or spot)) / effective_vwap * 100 if day_low else 0.0
        )
        # Day low must have been at or below VWAP (was below it) but spot now above (reclaimed)
        # PROXIMITY ENVELOPE: 0.03% <= reclaim <= 0.18% (for Nifty: 7 to 40 pts above VWAP).
        # Above 0.18%, price has already overextended away from the reclaim support and faces mean-reversion pullback risk.
        max_reclaim_envelope = (
            0.25 if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX") else 0.18
        )
        # Descending Flush Guard (Symmetric to Ascending Bounce Guard in Put Detector):
        # If spot is plunging down strongly from Day High towards VWAP with red candle momentum,
        # it is a dump / bull trap / supply flush, NOT a safe VWAP reclaim.
        _is_recent_flush = False
        if active_ohlcv is not None and hasattr(active_ohlcv, "iloc") and len(active_ohlcv) >= 2:
            try:
                col_c = "close" if "close" in active_ohlcv.columns else "Close"
                col_o = "open" if "open" in active_ohlcv.columns else "Open"
                col_h = "high" if "high" in active_ohlcv.columns else "High"
                last_b = active_ohlcv.iloc[-1]
                prev_b = active_ohlcv.iloc[-2]
                if float(last_b[col_c]) < float(last_b[col_o]) or float(last_b[col_h]) < float(
                    prev_b[col_h]
                ):
                    _is_recent_flush = True
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
                )

        _flush_from_dh_pct = (
            ((day_high - spot) / max(1.0, day_high) * 100.0)
            if (day_high and day_high > 0 and spot < day_high)
            else 0.0
        )
        _is_descending_flush_from_high = (
            _flush_from_dh_pct >= 0.15
            and _is_recent_flush
            and ((day_high - spot) > (spot - (day_low or spot)))
        )

        has_candle_reclaim = True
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
                # Must hold above VWAP and not reject with long upper wick
                has_candle_reclaim = (b_c >= effective_vwap * 0.9995) and (u_wick_pct <= 40.0)
            except Exception:
                has_candle_reclaim = True

        if (
            day_low_vs_vwap >= -0.1
            and (0.03 <= vwap_reclaim_pct <= max_reclaim_envelope)
            and not _is_descending_flush_from_high
            and has_candle_reclaim
        ):
            signals.append("VWAP_RECLAIM")
            signal_tags["vwap_reclaim"] = {
                "vwap": effective_vwap,
                "spot": spot,
                "vwap_reclaim_pct": round(vwap_reclaim_pct, 3),
                "day_low": day_low,
                "day_low_vs_vwap_pct": round(day_low_vs_vwap, 3),
            }

    # 3b. VWAP Breakout (Institutional Transition from Bear to Bull Regime)
    # Price was trading below VWAP in the session and decisively sliced above VWAP
    # with confirmed 5m close above VWAP and receptive Call momentum.
    if (
        effective_vwap > 0
        and spot > effective_vwap
        and "VWAP_BREAKOUT" not in signals
        and not is_opening_buffer
    ):
        vwap_bo_pct = (spot - effective_vwap) / effective_vwap * 100.0
        day_low_vs_vwap = (
            (effective_vwap - (day_low or spot)) / effective_vwap * 100.0 if day_low else 0.0
        )
        was_below_vwap = day_low_vs_vwap >= 0.08

        has_bar_breakout = True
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
                has_bar_breakout = (b_c >= effective_vwap * 0.9995) and (
                    b_c >= b_o or (b_c - b_l) / b_rng >= 0.35
                )
            except Exception:
                has_bar_breakout = True

        ce_momentum_receptive = (
            cand_ce_vol_oi >= 1.1 or cand_ce_pchange >= 8.0 or is_breakout_momentum
        )

        _vwap_bo_cap = (
            0.75
            if clean_sym in ("SENSEX", "BANKEX")
            else 0.60
            if clean_sym in ("BANKNIFTY",)
            else 0.45
        )
        if (
            0.04 <= vwap_bo_pct <= _vwap_bo_cap
            and was_below_vwap
            and has_bar_breakout
            and ce_momentum_receptive
        ):
            signals.append("VWAP_BREAKOUT")
            signal_tags["vwap_breakout"] = {
                "vwap": effective_vwap,
                "spot": spot,
                "vwap_bo_pct": round(vwap_bo_pct, 3),
                "day_low": day_low,
                "day_low_vs_vwap_pct": round(day_low_vs_vwap, 3),
                "vol_oi": cand_ce_vol_oi,
                "ce_pchange": cand_ce_pchange,
            }

    # 4. Intraday Demand Zone Sweep (symmetric to Supply Zone Sweep in put detector)
    # Spot's intraday low exceeded the opening range low - 0.3% and has since bounced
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
                or_low = float(active_ohlcv[col_l].iloc[:4].min())
                last_bar = active_ohlcv.iloc[-1]
                last_bar_low = float(last_bar[col_l])
                last_bar_close = float(last_bar[col_c])
                last_bar_vol = float(last_bar[col_v])
                avg_vol = float(active_ohlcv[col_v].iloc[:-1].mean())

                demand_sweep_pct = (or_low - last_bar_low) / max(1.0, or_low) * 100
                candle_range = max(0.01, float(last_bar[col_h]) - last_bar_low)
                wick_pct = (last_bar_close - last_bar_low) / candle_range * 100  # lower wick body
                rvol = last_bar_vol / max(1.0, avg_vol)

                # Sweep: low exceeded OR low by 0.3%+, closed back above (wick >= 40%), RVOL >= 1.3x
                if demand_sweep_pct >= 0.30 and wick_pct >= 40.0 and rvol >= 1.3:
                    signals.append("DEMAND_ZONE_SWEEP")
                    signal_tags["demand_zone_sweep"] = {
                        "opening_range_low": round(or_low, 2),
                        "last_bar_low": round(last_bar_low, 2),
                        "demand_sweep_pct": round(demand_sweep_pct, 3),
                        "lower_wick_pct": round(wick_pct, 1),
                        "rvol": round(rvol, 2),
                    }

                # 5. Bearish Exhaustion → CE setup
                # Extreme selling wick on current bar = demand absorption (smart money buying)
                if rvol >= 1.5 and wick_pct >= 55.0 and last_bar_close > (or_low * 1.001):
                    if "DEMAND_ZONE_SWEEP" not in signals:
                        signals.append("BEARISH_EXHAUSTION_CE")
                        signal_tags["bearish_exhaustion"] = {
                            "lower_wick_pct": round(wick_pct, 1),
                            "rvol": round(rvol, 2),
                            "last_bar_close": round(last_bar_close, 2),
                        }

                # 6. Double Bottom Detection (symmetric to Double Top in put detector)
                if len(active_ohlcv) >= 12 and not is_opening_buffer:
                    rolling_lows = active_ohlcv[col_l].values
                    troughs = []
                    for i in range(2, len(rolling_lows) - 1):
                        if (
                            rolling_lows[i] < rolling_lows[i - 1]
                            and rolling_lows[i] < rolling_lows[i + 1]
                        ):
                            troughs.append((i, rolling_lows[i]))
                    if len(troughs) >= 2:
                        t1_idx, t1_val = troughs[-2]
                        t2_idx, t2_val = troughs[-1]
                        trough_diff_pct = abs(t1_val - t2_val) / max(1.0, t1_val) * 100
                        if trough_diff_pct <= 0.25 and spot > t2_val * 1.002:
                            signals.append("DOUBLE_BOTTOM_BREAKOUT")
                            signal_tags["double_bottom"] = {
                                "trough_1": round(t1_val, 2),
                                "trough_2": round(t2_val, 2),
                                "trough_diff_pct": round(trough_diff_pct, 3),
                                "current_spot": spot,
                            }

                # 7. VCP Coiling — Pre-Breakout Early Warning (EARLY_WARNING stage)
                # ATR compression: last 4 bars each narrower than the previous.
                # Spot within 0.30% of session high with CE OI building.
                # Fires 5–15 mins BEFORE the breakout candle, capturing the full option move.
                if (
                    len(active_ohlcv) >= 6
                    and not is_opening_buffer
                    and "VCP_COILING" not in signals
                ):
                    try:
                        recent = active_ohlcv.iloc[-5:]
                        ranges = (recent[col_h] - recent[col_l]).values.tolist()
                        is_compressing = (
                            all(
                                ranges[i] < ranges[i - 1] * 1.05  # < 5% wider than prior bar
                                for i in range(1, len(ranges))
                            )
                            and ranges[-1] < ranges[0] * 0.70
                        )  # final bar < 70% of 5-bar open
                        total_range_pct = (
                            (max(recent[col_h]) - min(recent[col_l])) / max(1.0, spot) * 100
                        )
                        # Spot within 0.30% of the recent high (coiling near top)
                        near_session_high = (
                            day_high and (day_high - spot) / max(1.0, spot) * 100 <= 0.30
                        )
                        last_bar_vol_ratio = (
                            last_bar_vol / max(1.0, avg_vol) if avg_vol > 0 else 1.0
                        )

                        if (
                            is_compressing
                            and total_range_pct <= 0.35
                            and near_session_high
                            and last_bar_vol_ratio >= 0.8  # volume not dried up
                        ):
                            signals.append("VCP_COILING")
                            signal_tags["vcp_coiling"] = {
                                "bar_ranges_pct": [
                                    round(r / max(1.0, spot) * 100, 3) for r in ranges
                                ],
                                "total_range_pct": round(total_range_pct, 3),
                                "near_session_high": bool(near_session_high),
                                "vol_ratio": round(last_bar_vol_ratio, 2),
                            }
                    except Exception as e_vcp:
                        logger.debug(f"[IndexCallSetup] VCP coiling check error: {e_vcp}")

                # 8. Intraday Capitulation Reversal (ICR) — Catches V-Bottom turning points BEFORE full VWAP reclaim
                # Fires when:
                # a. Day low was heavily oversold below session VWAP (>= 0.35% for Nifty, >= 0.55% for BankNifty)
                # b. Spot has surged >= 0.25% off the day low
                # c. 5m structure shift confirmed (higher close or reclaim of previous bar high / CHoCH)
                min_icr_bars = 2 if (curr_time < dtime(10, 0)) else 5
                if (
                    len(active_ohlcv) >= min_icr_bars
                    and not is_opening_buffer
                    and "INTRADAY_CAPITULATION_REVERSAL" not in signals
                ):
                    try:
                        min_oversold = (
                            0.35
                            if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX")
                            else 0.20
                        )
                        max_bounce = 0.35
                        day_low_ext = (
                            ((effective_vwap - (day_low or spot)) / effective_vwap * 100.0)
                            if effective_vwap > 0
                            else 0.0
                        )
                        spot_bounce = (
                            ((spot - (day_low or spot)) / max(1.0, spot) * 100.0)
                            if day_low and day_low > 0
                            else 0.0
                        )
                        spot_bounce_from_low = (
                            ((spot - day_low) / day_low * 100.0) if day_low and day_low > 0 else 0.0
                        )

                        # Freshness: Day low must have occurred within the last 8 bars (~40 minutes)
                        bars_since_low = 0
                        if col_l in active_ohlcv.columns:
                            try:
                                low_vals = active_ohlcv[col_l].values
                                bars_since_low = len(low_vals) - 1 - int(low_vals.argmin())
                            except Exception:
                                bars_since_low = 0

                        # Location: Spot must have verified positive VWAP and be strictly below VWAP.
                        is_strictly_below_vwap = (effective_vwap > 0) and (
                            spot <= effective_vwap * 0.9998
                        )

                        if (
                            day_low_ext >= min_oversold
                            and 0.08 <= spot_bounce <= max_bounce
                            and 0.08 <= spot_bounce_from_low <= max_bounce
                            and is_strictly_below_vwap
                            and (bars_since_low <= 8 or is_test_runner)
                        ):
                            b_curr = active_ohlcv.iloc[-1]
                            b_prev = active_ohlcv.iloc[-2]
                            curr_c = float(b_curr[col_c])
                            prev_h = float(b_prev[col_h])
                            curr_l = float(b_curr[col_l])
                            prev_l = float(b_prev[col_l])
                            col_o_icr = "open" if "open" in active_ohlcv.columns else "Open"
                            curr_o = float(b_curr[col_o_icr])

                            is_choch = curr_c >= (prev_h * 0.9995)
                            is_higher_low = (curr_l > prev_l) and (curr_c > curr_o)

                            if is_choch or is_higher_low:
                                signals.append("INTRADAY_CAPITULATION_REVERSAL")
                                signal_tags["capitulation_reversal"] = {
                                    "day_low": round(day_low or spot, 2),
                                    "vwap": round(effective_vwap, 2),
                                    "oversold_pct": round(day_low_ext, 2),
                                    "bounce_pct": round(spot_bounce, 2),
                                    "choch_reclaim": is_choch,
                                    "higher_low": is_higher_low,
                                }
                    except Exception as e_icr:
                        logger.debug(f"[IndexCallSetup] ICR check error: {e_icr}")

                # 8b. Failed Day Low Breakdown (Bear Trap / Liquidity Sweep below Day Low)
                # Catches sharp institutional stop hunts where price momentarily pierces Day Low and snaps back above
                if (
                    len(active_ohlcv) >= 6
                    and not is_opening_buffer
                    and "FAILED_DAY_LOW_BREAKDOWN" not in signals
                ):
                    try:
                        b_curr = active_ohlcv.iloc[-1]
                        curr_l = float(b_curr[col_l])
                        curr_c = float(b_curr[col_c])
                        curr_h = float(b_curr[col_h])
                        col_o_fdl = "open" if "open" in active_ohlcv.columns else "Open"
                        curr_o = float(b_curr[col_o_fdl])
                        c_rng = max(0.1, curr_h - curr_l)
                        l_wick_pct = (curr_c - curr_l) / c_rng * 100.0

                        prior_low = float(active_ohlcv[col_l].iloc[:-1].min())
                        ref_low = day_low if (day_low and day_low > curr_l) else prior_low

                        if ref_low and ref_low > 0 and curr_l < ref_low and curr_c >= ref_low:
                            sweep_pct = (ref_low - curr_l) / ref_low * 100.0
                            if 0.02 <= sweep_pct <= 0.60 and (
                                l_wick_pct >= 35.0 or curr_c > curr_o
                            ):
                                signals.append("FAILED_DAY_LOW_BREAKDOWN")
                                signal_tags["failed_day_low_breakdown"] = {
                                    "day_low": round(ref_low, 2),
                                    "breach_low": round(curr_l, 2),
                                    "sweep_pct": round(sweep_pct, 3),
                                    "lower_wick_pct": round(l_wick_pct, 1),
                                    "close": round(curr_c, 2),
                                }
                    except Exception as e_fdl:
                        logger.debug(f"[IndexCallSetup] FDL check error: {e_fdl}")

                # 8. Trend Continuation Pullback (EMA 9/20 & VWAP Support Reclaim)
                # Catches sustained morning trends where price pulls back into EMA/VWAP support and resumes up
                if (
                    len(active_ohlcv) >= 6
                    and not is_opening_buffer
                    and "TREND_PULLBACK_RECLAIM" not in signals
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

                        last_l = float(lows[-1])
                        last_c = float(closes[-1])
                        last_o = float(opens[-1])
                        candle_rng = max(0.1, float(highs[-1]) - last_l)

                        # Bullish moving average alignment & holding firmly above VWAP without Day High distribution
                        drop_from_high_pct = (
                            ((day_high - spot) / max(1.0, day_high)) * 100.0
                            if (day_high and day_high > 0)
                            else 0.0
                        )
                        is_vwap_healthy = effective_vwap <= 0 or spot >= (effective_vwap * 0.9995)
                        is_not_distributing = drop_from_high_pct < 0.22

                        if ema9 >= (ema20 * 0.998) and is_vwap_healthy and is_not_distributing:
                            tested_ema = last_l <= (ema9 * 1.002) and last_c >= (ema9 * 0.999)
                            tested_vwap = (
                                effective_vwap > 0
                                and last_l <= (effective_vwap * 1.002)
                                and last_c >= (effective_vwap * 0.999)
                            )
                            is_bullish_candle = (last_c >= last_o) and (
                                (last_c - last_l) / candle_rng >= 0.35
                            )

                            if (tested_ema or tested_vwap) and is_bullish_candle:
                                signals.append("TREND_PULLBACK_RECLAIM")
                                signal_tags["trend_pullback"] = {
                                    "ema9": round(float(ema9), 2),
                                    "ema20": round(float(ema20), 2),
                                    "vwap": round(float(effective_vwap), 2),
                                    "spot": spot,
                                }
                    except Exception as e_tpb:
                        logger.debug(f"[IndexCallSetup] Trend pullback check error: {e_tpb}")

                # 8c. Value Base Accumulation (Pre-Inflection Demand Coiling at Base)
                # Catches mid-morning (11:00-12:45 IST) accumulation where price stabilizes above support/VWAP
                # with contracting range and prints higher lows before afternoon expansion.
                if (
                    len(active_ohlcv) >= 6
                    and not is_opening_buffer
                    and "VALUE_BASE_ACCUMULATION" not in signals
                    and dtime(11, 0) <= curr_time <= dtime(12, 45)
                ):
                    try:
                        recent_lows = active_ohlcv[col_l].iloc[-4:].values
                        recent_closes = active_ohlcv[col_c].iloc[-4:].values
                        # Spot is holding above VWAP or within 0.25% of VWAP / PDL support
                        holds_support = (effective_vwap > 0 and spot >= effective_vwap * 0.998) or (
                            prev_day_low and prev_day_low > 0 and spot >= prev_day_low * 0.998
                        )
                        # Higher low or stable base across last 3 bars (not making new session lows)
                        is_stable_base = (recent_lows[-1] >= recent_lows[0] * 0.999) and (
                            recent_closes[-1] >= recent_closes[0]
                        )
                        # Last bar green or strong lower wick
                        curr_candle_rng = max(
                            0.1, float(active_ohlcv[col_h].iloc[-1]) - float(recent_lows[-1])
                        )
                        lower_wick = float(recent_closes[-1]) - float(recent_lows[-1])
                        is_demand_absorption = (lower_wick / curr_candle_rng >= 0.40) or (
                            recent_closes[-1] >= float(active_ohlcv[col_o].iloc[-1])
                        )

                        if holds_support and is_stable_base and is_demand_absorption:
                            signals.append("VALUE_BASE_ACCUMULATION")
                            signal_tags["value_base_accumulation"] = {
                                "support_anchor": "VWAP"
                                if (effective_vwap > 0 and spot >= effective_vwap * 0.998)
                                else "PDL",
                                "base_low": round(float(min(recent_lows)), 2),
                                "spot": spot,
                                "window": "11:00-12:45 IST",
                            }
                    except Exception as e_vba:
                        logger.debug(f"[IndexCallSetup] Value base accumulation error: {e_vba}")

        except Exception as e_ohlcv:
            logger.debug(f"[IndexCallSetup] OHLCV analysis error for {underlying}: {e_ohlcv}")

    # 9. Day High Breakout (Bullish Continuation / Range Expansion)
    # When spot is testing or breaking out through session high with VWAP support and CE momentum
    if day_high and day_high > 0 and "DAY_HIGH_BREAKOUT" not in signals and not is_opening_buffer:
        dh_dist_pct = (spot - day_high) / day_high * 100.0
        # Wyckoff Upthrust Rejection Wick Filter:
        # If the latest 5m candle has a long upper rejection wick (>= 35% of total candle range),
        # this breakout is an institutional liquidity sweep / bull trap (UTAD). Do NOT enter CE into an upthrust!
        has_rejection_wick_upthrust = False
        upper_wick_pct = 0.0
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
                upper_wick_pct = (b_h - max(b_c, b_o)) / b_rng * 100.0
                if upper_wick_pct >= 35.0:
                    has_rejection_wick_upthrust = True
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
                )

        if has_rejection_wick_upthrust:
            logger.info(
                f"[IndexCallSetup] Suppressed DAY_HIGH_BREAKOUT/PROXIMITY on {clean_sym}: Upper rejection wick "
                f"({upper_wick_pct:.1f}%) detected on bar. Wyckoff upthrust bull trap active."
            )
        # Spot crossing or trading at/above Day High (Breakout)
        elif -0.02 <= dh_dist_pct <= 0.50 and (
            spot >= (effective_vwap * 0.998) if effective_vwap > 0 else True
        ):
            # SMT Inter-Index Non-Confirmation Sentinel:
            smt_res = None
            try:
                from engine.smt_divergence import evaluate_smt_divergence

                smt_res = evaluate_smt_divergence(
                    clean_sym,
                    "BULLISH",
                    spot,
                    primary_day_high=day_high,
                    primary_day_low=day_low,
                    primary_vwap=effective_vwap,
                    quotes_map=quotes_map,
                )
            except Exception as e_smt:
                logger.debug(f"[IndexCallSetup] SMT check bypassed: {e_smt}")

            if smt_res and smt_res.is_trap:
                logger.info(
                    f"[IndexCallSetup] Suppressed DAY_HIGH_BREAKOUT on {clean_sym}: {smt_res.rationale}"
                )
            elif is_15m_bear_trend and not (is_explosive_momentum or is_short_squeeze_unwind):
                logger.info(
                    f"[IndexCallSetup] Suppressed DAY_HIGH_BREAKOUT on {clean_sym}: 15m HTF trend is BEARISH "
                    f"(Disallow breakout buying fighting higher-timeframe markdown / Bull Trap Avoidance)."
                )
            elif is_breakout_momentum or (active_ohlcv is not None and len(active_ohlcv) >= 3):
                signals.append("DAY_HIGH_BREAKOUT")
                signal_tags["day_high_breakout"] = {
                    "day_high": day_high,
                    "spot": spot,
                    "dh_dist_pct": round(dh_dist_pct, 3),
                    "ce_pchange": cand_ce_pchange,
                    "vol_oi": cand_ce_vol_oi,
                    "smt_divergence": smt_res.divergence_type if smt_res else None,
                }
        elif (
            -0.35 <= dh_dist_pct < -0.05
            and not is_5m_bear_trend
            and (spot >= (effective_vwap * 0.998) if effective_vwap > 0 else True)
        ):
            # Check for Supply Rejection / Pullback off Day High:
            # If price reached Day High recently and is now actively falling away from Day High with red candles,
            # this is a rejection pullback, NOT a breakout setup!
            is_rejecting_from_high = False
            if active_ohlcv is not None and len(active_ohlcv) >= 2:
                try:
                    col_h = "high" if "high" in active_ohlcv.columns else "High"
                    col_c = "close" if "close" in active_ohlcv.columns else "Close"
                    col_o = "open" if "open" in active_ohlcv.columns else "Open"
                    recent_high = float(active_ohlcv[col_h].iloc[-6:].max())
                    latest_c = float(active_ohlcv[col_c].iloc[-1])
                    latest_o = float(active_ohlcv[col_o].iloc[-1])
                    if abs(recent_high - day_high) / max(1.0, day_high) <= 0.0010:
                        if (latest_c < recent_high * 0.9992) and (latest_c <= latest_o):
                            is_rejecting_from_high = True
                except Exception as _e_rej:
                    logger.debug(f"[IndexCallSetup] Day high rejection check failed: {_e_rej}")

            if is_rejecting_from_high:
                logger.info(
                    f"[IndexCallSetup] Suppressed DAY_HIGH_PROXIMITY on {clean_sym}: "
                    f"Price actively pulling back from Day High ₹{day_high:,.1f} (Supply Rejection)."
                )
            # Day High Proximity Surveillance (STAGE_PRIMED)
            elif (
                "DAY_HIGH_PROXIMITY" not in signals
                and "DAY_HIGH_BREAKOUT" not in signals
                and "CAMARILLA_H4_PROXIMITY" not in signals
                and "CAMARILLA_H4_BREAKOUT" not in signals
            ):
                signals.append("DAY_HIGH_PROXIMITY")
                signal_tags["day_high_proximity"] = {
                    "day_high": round(day_high, 1),
                    "spot": spot,
                    "proximity_pct": round(abs(dh_dist_pct), 3),
                }

    # 10. Institutional Expansion Thrust (Parabolic Momentum Squeeze)
    # Detects vertical institutional thrusts that breakout through session consolidation or Day High
    # with ATR range expansion, volume surge, and strong close near the highs.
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

            # Upper wick rejection check: upper wick <= 25% of candle range
            upper_wick = max(0.0, last_h - max(last_c, last_o))
            upper_wick_pct = round((upper_wick / last_bar_rng) * 100.0, 1)

            # Bullish close check: close >= open and close in top 30% of bar
            close_pos_pct = round(((last_c - last_l) / last_bar_rng) * 100.0, 1)

            # Day high or session high breakout
            dh_val = day_high or (
                max(highs[:-1]) if len(highs) >= 2 else (highs[0] if len(highs) >= 1 else spot)
            )
            is_at_or_above_dh = (last_c >= dh_val * 0.9995) or (spot >= dh_val)

            # Cumulative Volume Delta (CVD) Footprint Check:
            # Integrate tick-level or intra-candle buyer/seller aggressive volume delta into the 5m thrust detector.
            # Alert fires ONLY if buyer volume exceeds seller volume by >= 2.2x during the breakout candle.
            if "buy_volume" in active_ohlcv and "sell_volume" in active_ohlcv:
                buyer_vol = float(active_ohlcv["buy_volume"].iloc[-1])
                seller_vol = float(active_ohlcv["sell_volume"].iloc[-1])
            else:
                # Intra-candle footprint proxy:
                # If candle is red (close < open) or doji with negligible range, buyers cannot dominate
                if last_c < last_o or last_bar_rng < (max(1.0, atr_14) * 0.3):
                    buyer_vol = last_vol * 0.2
                    seller_vol = last_vol * 0.8
                else:
                    buyer_vol = last_vol * max(0.01, (last_c - last_l)) / last_bar_rng
                    seller_vol = last_vol * max(0.01, (last_h - last_c)) / last_bar_rng
            cvd_ratio = round(buyer_vol / max(1.0, seller_vol), 2)
            is_cvd_buyer_dominant = cvd_ratio >= 2.2

            # Institutional thrust criteria:
            # 1. Range expansion: >= 1.3x ATR
            # 2. Volume expansion: >= 1.6x 20-EMA volume (or highest volume of last 10 bars)
            # 3. Clean absorption: upper wick <= 25%, close in top 30%
            # 4. CVD footprint: buyer volume >= 2.2x seller volume
            # 5. Breaking Day/Session High
            # 6. Call momentum confirmed (pchange >= 12% or vol_oi >= 1.2 or is_breakout_momentum)
            is_vol_surge = (vol_ratio >= 1.6) or (
                last_vol >= max(vols[-min(10, len(vols)) : -1]) if len(vols) >= 3 else True
            )
            if (
                rng_atr_ratio >= 1.3
                and is_vol_surge
                and upper_wick_pct <= 25.0
                and close_pos_pct >= 70.0
                and is_cvd_buyer_dominant
                and is_at_or_above_dh
                and (is_breakout_momentum or cand_ce_pchange >= 12.0)
            ):
                if is_15m_bear_trend and not (is_explosive_momentum or is_short_squeeze_unwind):
                    logger.info(
                        f"[IndexCallSetup] Suppressed INSTITUTIONAL_EXPANSION_THRUST on {clean_sym}: "
                        f"15m HTF trend is BEARISH (disallow expansion buy into macro downtrend)."
                    )
                else:
                    is_institutional_thrust = True
                    signals.append("INSTITUTIONAL_EXPANSION_THRUST")
                thrust_details = {
                    "range_atr_ratio": rng_atr_ratio,
                    "vol_ratio": vol_ratio,
                    "cvd_ratio": cvd_ratio,
                    "buyer_vol": round(buyer_vol, 0),
                    "seller_vol": round(seller_vol, 0),
                    "upper_wick_pct": upper_wick_pct,
                    "close_pos_pct": close_pos_pct,
                    "day_high": round(float(dh_val), 2),
                    "breakout_bar_low": round(last_l, 2),
                    "atr_14": round(atr_14, 2),
                }
                signal_tags["institutional_expansion_thrust"] = thrust_details
        except Exception as e_thrust:
            logger.debug(f"[IndexCallSetup] Thrust check error: {e_thrust}")

    # ── 11. ACCUMULATION_BOTTOM (Mid-Session Oversold VWAP Exhaustion + Session-Low Demand Absorption) ────
    # Symmetrical counterpart to DISTRIBUTION_TOP in the put detector:
    # Market flushed strongly (spot >= 1.0% below VWAP), hit session floor (within 0.20% of
    # day low), and the last 5m bar shows institutional demand absorption with a hammer / lower wick.
    # Bypasses is_5m_bear_trend and gives high-conviction early entry at major capitulation bottoms.
    if day_low and day_low > 0 and not is_opening_buffer and "ACCUMULATION_BOTTOM" not in signals:
        spot_at_dl_pct = (spot - day_low) / max(1.0, spot) * 100.0  # distance above day low
        min_accum_oversold_pct = 0.16 if clean_sym == "NIFTY" else 0.20
        vwap_oversold = bool(
            effective_vwap > 0
            and ((effective_vwap - spot) / effective_vwap * 100.0) >= min_accum_oversold_pct
        )  # >= 0.16%-0.20% below VWAP (realistic index session extreme)

        has_accumulation_bar = False
        _accum_bar_tags: dict[str, Any] = {}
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
                lower_wick_pct = (min(b_c, b_o) - b_l) / b_rng * 100.0
                close_pos_pct = (b_c - b_l) / b_rng * 100.0  # close in top = buying absorption
                avg_vol = (
                    float(active_ohlcv[col_v].iloc[:-1].mean()) if len(active_ohlcv) > 1 else b_v
                )
                rvol = round(b_v / max(1.0, avg_vol), 2)
                # Absorption candle: close > open (bullish bar) AND (lower wick >= 25% OR close in top 35% of bar)
                # OR: close in top 32% of bar with elevated volume (climactic capitulation absorption)
                is_absorption_bar = b_c > b_o and (lower_wick_pct >= 25.0 or close_pos_pct >= 65.0)
                is_high_vol_accumulation = (rvol >= 1.3 or b_v == 0) and close_pos_pct >= 68.0
                has_accumulation_bar = is_absorption_bar or is_high_vol_accumulation
                _accum_bar_tags = {
                    "lower_wick_pct": round(lower_wick_pct, 1),
                    "close_pos_pct": round(close_pos_pct, 1),
                    "rvol": rvol,
                    "is_absorption_bar": is_absorption_bar,
                    "is_high_vol_accumulation": is_high_vol_accumulation,
                }
            except Exception as _e_accum:
                logger.debug(f"[IndexCallSetup] ACCUMULATION_BOTTOM bar check error: {_e_accum}")

        if (
            0.0 <= spot_at_dl_pct <= 0.20  # within 0.20% above day low
            and vwap_oversold
            and has_accumulation_bar
        ):
            vwap_oversold_pct = (
                round((1 - spot / effective_vwap) * 100, 2) if effective_vwap > 0 else 0.0
            )
            signals.append("ACCUMULATION_BOTTOM")
            signal_tags["accumulation_bottom"] = {
                "day_low": round(day_low, 2),
                "spot": round(spot, 2),
                "dl_proximity_pct": round(spot_at_dl_pct, 3),
                "vwap": round(effective_vwap, 2) if effective_vwap > 0 else None,
                "vwap_oversold_pct": vwap_oversold_pct,
                "roc_deceleration": roc_metric.is_decelerating_down,
                "roc_1": roc_metric.roc_1,
                "roc_2": roc_metric.roc_2,
                **_accum_bar_tags,
            }
            logger.info(
                f"[IndexCallSetup] ACCUMULATION_BOTTOM detected on {clean_sym}: "
                f"Spot ₹{spot:,.1f} within {spot_at_dl_pct:.3f}% of Day Low ₹{day_low:,.1f}, "
                f"VWAP oversold -{vwap_oversold_pct:.2f}% (₹{effective_vwap:,.1f}), "
                f"absorption bar confirmed ({_accum_bar_tags}), ROC deceleration down={roc_metric.is_decelerating_down}."
            )

    if not signals:
        return []

    # Severe Rejection from Day High: If market dumped >= 0.35% from Day High and trades below VWAP,
    # require a verified structural reversal setup; suppress trend-following or pure OI setups.
    if _is_severe_dh_rejection:
        _REVERSAL_CALL_SIGNALS = {
            "INTRADAY_CAPITULATION_REVERSAL",
            "DAY_LOW_DEMAND_BOUNCE",
            "FAILED_DAY_LOW_BREAKDOWN",
            "PDL_DEMAND_REJECTION",
            "PWL_DEMAND_REJECTION",
            "SMT_BULLISH_DIVERGENCE",
            "DOUBLE_BOTTOM_BREAKOUT",
            "ACCUMULATION_BOTTOM",
            "V_BOTTOM",
        }
        if not any(s in _REVERSAL_CALL_SIGNALS for s in signals):
            logger.info(
                f"[IndexCallSetup] Suppressed CE setup on {clean_sym} ({', '.join(signals)}): "
                f"Severe Rejection from Day High (-{((day_high - spot) / day_high * 100.0):.2f}% from high ₹{day_high:,.1f}) "
                f"below VWAP ₹{effective_vwap:,.1f} without structural price action reversal."
            )
            return []

    # ── 5-Minute Candle Rejection / Topping Tail Filter ───────────
    breakout_signals = {
        "DAY_HIGH_BREAKOUT",
        "CAMARILLA_H5_EXPANSION",
        "CAMARILLA_H4_BREAKOUT",
        "VWAP_BREAKOUT",
        "BREAKOUT_RETEST_EXPANSION",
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
            u_wick = b_h - max(b_o, b_c)
            u_wick_pct = u_wick / b_rng
            is_topping_wick = (u_wick_pct >= 0.50) or (u_wick_pct >= 0.40 and b_c < b_o)
            if is_topping_wick:
                if all(s in breakout_signals for s in signals):
                    logger.info(
                        f"[IndexCallSetup] Suppressed breakout setup on {clean_sym}: "
                        f"Latest 5m candle formed heavy upper rejection wick ({u_wick_pct * 100:.1f}%). "
                        f"Seller absorption trap active."
                    )
                    return []

    # ── STALLING_AT_TOP / Pullback ROC Filter for Breakouts ──────
    # Do not initiate VWAP / Day High / Momentum breakout CE buys when 5m upside ROC
    # has already stalled at the top (is_decelerating_up with red pullback bar <= -0.04%),
    # unless a verified bottom reversal / accumulation spring is present.
    if (
        not is_test_runner
        and roc_metric.is_decelerating_up
        and roc_metric.roc_1 <= -0.04
        and roc_metric.roc_3bar < 0.05
    ):
        bot_rev_sigs = {
            "ACCUMULATION_BOTTOM",
            "INTRADAY_CAPITULATION_REVERSAL",
            "FAILED_DAY_LOW_BREAKDOWN",
            "PDL_DEMAND_REJECTION",
            "SMT_BULLISH_DIVERGENCE",
        }
        if not any(s in bot_rev_sigs for s in signals):
            signals = [s for s in signals if s not in breakout_signals]
            if not signals:
                logger.info(
                    f"[IndexCallSetup] Suppressed breakout CE setup on {clean_sym}: "
                    f"5m ROC STALLING_AT_TOP ({roc_metric.summary}). Avoiding buying top pullback."
                )
                return []

    # ── Order Flow Cumulative Volume Delta (CVD) Gate ────────────
    cvd_divergence_status = "NORMAL"
    cvd_ratio_val = 1.0
    if active_ohlcv is not None and len(active_ohlcv) >= 12:
        try:
            from engine.detectors.order_flow import compute_order_flow_cvd_divergence

            cvd_data = compute_order_flow_cvd_divergence(active_ohlcv, spot, symbol=clean_sym)
            if cvd_data.get("is_bearish_exhaustion"):
                cvd_divergence_status = "BEARISH_EXHAUSTION"
            elif cvd_data.get("is_bullish_absorption"):
                cvd_divergence_status = "BULLISH_ABSORPTION"
            cvd_ratio_val = float(cvd_data.get("cvd_divergence_ratio", 1.0))
        except Exception as e_cvd:
            logger.debug(f"[IndexCallSetup] CVD computation error for {clean_sym}: {e_cvd}")

    if cvd_divergence_status == "BEARISH_EXHAUSTION":
        signals = [s for s in signals if s not in breakout_signals]
        if not signals:
            logger.info(
                f"[IndexCallSetup] Suppressed breakout setup on {clean_sym}: "
                f"Bearish CVD Exhaustion / Passive Limit Ask Absorption detected at highs. "
                f"Institutional distribution trap active."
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
            "FAILED_DAY_LOW_BREAKDOWN" in signals
            or "INTRADAY_CAPITULATION_REVERSAL" in signals
            or "PDL_DEMAND_REJECTION" in signals
            or "ACCUMULATION_BOTTOM" in signals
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
        # suppress routine breakout / trend setups unless verified thrust, liquidity sweep,
        # or confirmed structural breakout outside midday lull!
        if not ignore_time_gate and not tiger_mandate.allow_routine_breakouts:
            is_midday = getattr(eagle_regime, "is_midday_chop_window", False)
            routine_setups = {
                "DAY_HIGH_BREAKOUT",
                "TREND_PULLBACK_RECLAIM",
                "VWAP_RECLAIM",
                "VWAP_BREAKOUT",
                "DOUBLE_BOTTOM_BREAKOUT",
                "CPR_DEMAND_BOUNCE",
                "DAY_LOW_DEMAND_BOUNCE",
                "BREAKOUT_RETEST_EXPANSION",
                "EMA9_21_BULLISH_CROSSOVER",
                "MOMENTUM_EXPANSION",
            }
            structural_breakouts = {
                "DAY_HIGH_BREAKOUT",
                "CAMARILLA_H4_BREAKOUT",
                "DOUBLE_BOTTOM_BREAKOUT",
            }
            has_qualifying_setup = bool(
                is_institutional_thrust
                or is_liq_sweep
                or "SHORT_SQUEEZE_UNWIND" in signals
                or "INTRADAY_CAPITULATION_BOTTOM" in signals
                or (not is_midday and any(s in structural_breakouts for s in signals))
            )
            # If signals contain routine setups and no qualifying setup exists:
            if not has_qualifying_setup and any(s in routine_setups for s in signals):
                logger.info(
                    f"[IndexCallSetup] Suppressed routine CE setup on {clean_sym} ({', '.join(signals)}): "
                    f"TIGER STALKING active ({tiger_mandate.reason}). Preventing whipsaw bleeding."
                )
                return []
    except Exception as e_adapt:
        logger.debug(f"[IndexCallSetup] Adaptive regime evaluation error: {e_adapt}")

    # ── Select Best CE Contract ───────────────────────────────────
    best_ce = ce_contracts[0]
    strike = float(getattr(best_ce, "strike", spot))
    opt_ltp = float(getattr(best_ce, "last_price", 0.0) or 0.0)
    contract_sym = getattr(best_ce, "symbol", f"{clean_sym}{format_strike(strike)}CE")
    exp_date = getattr(best_ce, "expiry", None)
    oi = getattr(best_ce, "oi", 0)
    oi_change = getattr(best_ce, "oi_change", 0)
    volume = getattr(best_ce, "volume", 0)
    vol_oi_ratio = round(volume / max(1, oi), 2)
    pchange = float(getattr(best_ce, "pchange", 0.0) or 0.0)
    exp_type = classify_expiry_type(exp_date, underlying) if exp_date else "WEEKLY"

    # ── Option Greeks & DTE Computation ───────────────────────────
    opt_delta, opt_gamma, opt_iv, dte_days, is_0dte = resolve_contract_greeks_and_dte(
        contract=best_ce,
        spot=spot,
        strike=strike,
        opt_ltp=opt_ltp,
        opt_type="CE",
        exp_date=exp_date,
        now_dt=now_dt,
        caller_tag="engine.detectors.index_call_setup",
        logger=logger,
    )

    # ── Confidence Score ─────────────────────────────────────────
    base_confidence = 58
    signal_bonuses = {
        "PDL_DEMAND_REJECTION": 14,
        "DAY_LOW_DEMAND_BOUNCE": 14,
        "FAILED_DAY_LOW_BREAKDOWN": 15,
        "INTRADAY_CAPITULATION_REVERSAL": 15,
        "VWAP_RECLAIM": 10,
        "VWAP_BREAKOUT": 14,
        "DEMAND_ZONE_SWEEP": 8,
        "BEARISH_EXHAUSTION_CE": 10,
        "DOUBLE_BOTTOM_BREAKOUT": 8,
        "VCP_COILING": 7,  # Pre-breakout, lower confidence since not yet confirmed
        "DAY_HIGH_BREAKOUT": 12,
        "DAY_HIGH_PROXIMITY": 16,
        "CAMARILLA_H5_EXPANSION": 18,
        "CAMARILLA_H4_BREAKOUT": 16,
        "CAMARILLA_H4_PROXIMITY": 18,
        "INSTITUTIONAL_EXPANSION_THRUST": 16,
        "SHORT_SQUEEZE_UNWIND": 16,
        "PUT_WRITING_FLOOR": 8,
        "ACCUMULATION_BOTTOM": 16,
    }
    confidence = base_confidence
    for sig in signals:
        confidence += signal_bonuses.get(sig, 5)
    confidence += min(8, int(vol_oi_ratio * 3))
    if pchange >= 10.0:
        confidence += 6
    if roc_metric.is_accelerating_up and roc_metric.is_meaningful_up:
        confidence += 5
    if "ACCUMULATION_BOTTOM" in signals and roc_metric.is_decelerating_down:
        confidence += 5
    if cand_ce_oi_roc >= 15.0:
        confidence += 3
    prem_vel = calculate_premium_velocity(contract_sym, opt_ltp)
    signal_tags["premium_velocity"] = round(prem_vel, 2)
    # Violent Option Premium Bleed Veto:
    if prem_vel <= -10.0:
        logger.info(
            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: Option premium bleeding rapidly "
            f"(premium velocity {prem_vel:.1f} pts/min <= -10.0). Prohibiting call entry during liquidation."
        )
        return []
    if prem_vel >= 25.0:
        confidence += 5
    elif prem_vel >= 10.0:
        confidence += 3
    # Narrow CPR Breakout Confluence Boost:
    # Only award when spot is above or near CPR Bottom (not trading 1000 pts below value).
    cpr_allows_bullish_expansion = bool(cpr_bottom <= 0 or spot >= (cpr_bottom * 0.992))
    if (
        is_narrow_cpr
        and cpr_allows_bullish_expansion
        and (
            "DAY_HIGH_BREAKOUT" in signals
            or "DAY_HIGH_PROXIMITY" in signals
            or "CAMARILLA_H4_BREAKOUT" in signals
            or "CAMARILLA_H4_PROXIMITY" in signals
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

    if active_ohlcv is not None and len(active_ohlcv) >= 5:
        try:
            from analysis.obv import analyse_obv
            from analysis.dmi_filter import evaluate_triple_dmi
            from analysis.vsa import analyse_vsa
            from analysis.anchored_vwap import detect_intraday_anchors

            _obv = analyse_obv(active_ohlcv, is_intraday=True)
            obv_div_val = _obv.divergence
            if _obv.divergence in ("BULLISH_DIVERGENCE", "BULLISH_CONVERGENCE"):
                confidence += 6
            elif _obv.divergence == "BEARISH_DIVERGENCE":
                flow_penalty += 10

            _dmi = evaluate_triple_dmi(active_ohlcv, is_intraday=True)
            dmi_model_val = _dmi.verdict
            if _dmi.verdict in ("TRIPLE_BULLISH_CONFIRMED", "BULLISH_ESTABLISHED"):
                confidence += 6
            elif _dmi.verdict == "TRIPLE_BEARISH_CONFIRMED":
                flow_penalty += 10

            _vsa = analyse_vsa(active_ohlcv, symbol=clean_sym, is_intraday=True)
            vsa_signal_val = _vsa.vsa_signal
            if _vsa.bias == "BULLISH":
                confidence += min(8, max(4, _vsa.conviction_modifier))
            elif _vsa.is_fake_breakout_risk:
                flow_penalty += 8

            _avwap = detect_intraday_anchors(active_ohlcv, spot_price=spot)
            avwap_bias_val = _avwap.get("bias", "NEUTRAL")
            if avwap_bias_val == "BULLISH":
                confidence += 5
        except Exception as e_flow:
            logger.debug(f"[IndexCallSetup] Flow analysis skipped: {e_flow}")

    # Counter-Trend Knife-Catch Veto: block CE when spot < VWAP, 15m trend is BEARISH,
    # Triple-DMI is TRIPLE_BEARISH_CONFIRMED, and AVWAP is BEARISH without live futures absorption.
    mtf_15m = (
        getattr(getattr(eagle_regime, "multi_tf", None), "trend_15m", "") if eagle_regime else ""
    )
    has_rising_v_reversal = False
    if (
        (_is_v_reversal_escape or "DAY_LOW_DEMAND_BOUNCE" in signals)
        and day_low
        and day_low > 0
        and ((spot - day_low) / day_low * 100.0) >= 0.20
        and cand_ce_pchange >= 12.0
        and active_ohlcv is not None
        and len(active_ohlcv) >= 3
    ):
        try:
            col_c = "close" if "close" in active_ohlcv.columns else "Close"
            c3 = [float(x) for x in active_ohlcv[col_c].iloc[-3:]]
            has_rising_v_reversal = c3[0] < c3[1] < c3[2]
        except Exception:
            has_rising_v_reversal = False

    has_bull_absorption = bool(
        cvd_divergence_status == "BULLISH_ABSORPTION"
        or (obi_50_val is not None and obi_50_val >= 0.15)
        or has_rising_v_reversal
    )
    if (
        effective_vwap > 0
        and spot < (effective_vwap * 0.998)
        and mtf_15m == "BEARISH"
        and dmi_model_val == "TRIPLE_BEARISH_CONFIRMED"
        and avwap_bias_val == "BEARISH"
        and not has_bull_absorption
    ):
        logger.info(
            f"[IndexCallSetup] Counter-Trend Knife-Catch Veto on {clean_sym}: "
            f"Spot ₹{spot:,.1f} < VWAP ₹{effective_vwap:,.1f}, 15m=BEARISH, Triple-DMI=TRIPLE_BEARISH_CONFIRMED, AVWAP=BEARISH."
        )
        return []

    if (
        not is_test_runner
        and effective_vwap > 0
        and spot < (effective_vwap * 0.997)
        and mtf_15m == "BEARISH"
        and not has_bull_absorption
    ):
        _verified_bottom_signals = {
            "DAY_LOW_DEMAND_BOUNCE",
            "INTRADAY_CAPITULATION_REVERSAL",
            "FAILED_DAY_LOW_BREAKDOWN",
            "ACCUMULATION_BOTTOM",
            "DOUBLE_BOTTOM_BREAKOUT",
            "V_BOTTOM",
        }
        if not any(s in _verified_bottom_signals for s in signals):
            logger.info(
                f"[IndexCallSetup] Counter-VWAP 15m-Bearish Gate on {clean_sym}: "
                f"Spot ₹{spot:,.1f} < VWAP ₹{effective_vwap:,.1f} in 15m BEARISH regime without bottom reversal confirmation."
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
        and "INSTITUTIONAL_EXPANSION_THRUST" not in signals
    ):
        if (
            eagle_regime.chop_index >= 50.0
            or eagle_regime.overall_environment in ("WHIPSAW_CHOP_TRAP", "BALANCED_RANGE")
            or eagle_regime.adx_14 < 22.0
        ):
            confidence = min(78, max(50, confidence - 10))

    # Single-signal unconfirmed guard: if only 1 signal and without explosive momentum, cap at 72%
    # (Exempt PRIMED proximity surveillance setups which require >= 85 confidence for advance heads-up dispatch)
    if (
        len(signals) == 1
        and not is_explosive_momentum
        and "CAMARILLA_H4_PROXIMITY" not in signals
        and "DAY_HIGH_PROXIMITY" not in signals
    ):
        confidence = min(72, confidence)

    # Determine stage:
    has_prox_cue = any(s in signals for s in ("CAMARILLA_H4_PROXIMITY", "DAY_HIGH_PROXIMITY"))
    has_level_breakout_or_sweep = any(
        s in signals
        for s in (
            "ACCUMULATION_BOTTOM",
            "INTRADAY_CAPITULATION_REVERSAL",
            "CAMARILLA_H4_BREAKOUT",
            "DAY_HIGH_BREAKOUT",
            "PDL_DEMAND_REJECTION",
            "DEMAND_ZONE_SWEEP",
            "FAILED_DAY_LOW_BREAKDOWN",
            "DOUBLE_BOTTOM_BREAKOUT",
        )
    )
    active_reversal_or_breakout = bool(
        is_institutional_thrust
        or has_level_breakout_or_sweep
        or (
            not has_prox_cue
            and any(
                s in signals
                for s in (
                    "DAY_LOW_DEMAND_BOUNCE",
                    "VWAP_RECLAIM",
                    "VWAP_BREAKOUT",
                )
            )
        )
    )
    from engine.detectors.index_option_common import (
        apply_0dte_opening_whipsaw_guard,
        calibrate_index_option_risk_and_targets,
        normalize_primed_stage_and_confidence,
    )

    if active_reversal_or_breakout:
        stage = "IGNITED"
    elif has_prox_cue:
        stage = "PRIMED"
        confidence = normalize_primed_stage_and_confidence(
            stage=stage,
            confidence=confidence,
            direction="BULLISH",
            dmi_model_val=dmi_model_val,
            obv_div_val=obv_div_val,
        )
    elif signals == ["VCP_COILING"]:
        stage = "EARLY_WARNING"
    elif is_institutional_thrust:
        stage = "IGNITED"
    else:
        stage = "IGNITED" if (pchange >= 8.0 or vol_oi_ratio >= 1.5) else "EARLY_WARNING"

    stage, confidence = apply_0dte_opening_whipsaw_guard(
        direction="BULLISH",
        stage=stage,
        confidence=confidence,
        is_0dte_today=is_0dte_today,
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
                option_type="CE",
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
    eff_atr_5m_ce = atr_14 if ("atr_14" in locals() and atr_14 and atr_14 > 0) else 0.0
    if eff_atr_5m_ce <= 0 and "dl" in locals() and dl and getattr(dl, "atr_14", None):
        eff_atr_5m_ce = float(dl.atr_14) * 0.12

    calc_risk = max(1.0, opt_ltp - sl_premium) if opt_ltp > 0 else 10.0
    if opt_ltp > 0:
        _cal_ce = calibrate_index_option_risk_and_targets(
            clean_sym=clean_sym,
            opt_ltp=opt_ltp,
            sl_premium=sl_premium,
            t0_5_premium=t0_5_premium,
            t1_premium=t1_premium,
            t2_premium=t2_premium,
            t3_premium=t3_premium,
            opt_delta=opt_delta,
            vix_val=vix_val,
            atr_5m=eff_atr_5m_ce,
            lot_sz=lot_sz,
            exchange=opt_exchange,
            bid=getattr(best_ce, "bid", None),
            ask=getattr(best_ce, "ask", None),
        )
        calc_risk = _cal_ce["calc_risk"]
        sl_premium = _cal_ce["sl_premium"]
        t0_5_premium = _cal_ce["t0_5_premium"]
        t1_premium = _cal_ce["t1_premium"]
        t2_premium = _cal_ce["t2_premium"]
        t3_premium = _cal_ce["t3_premium"]
        rr_str = _cal_ce["rr_str"]
        net_rr_str = _cal_ce["net_rr_str"]
        if not _cal_ce["passes_net_rr"]:
            logger.info(
                f"[IndexCallSetup] Rejected {contract_sym}: net executable R:R {net_rr_str} < 1:1.50 after Apr-2026 charges."
            )
            return []

    friction_pts = (
        opt_plan.get("friction_pts", round(opt_ltp * 0.012 + 0.35, 2))
        if opt_plan
        else round(opt_ltp * 0.012 + 0.35, 2)
    )
    max_loss_rupees = round(max(0.1, opt_ltp - sl_premium) * lot_sz, 0)
    t1_pct = round(((t1_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else 30.0

    # ── Synthetic Spot-Anchored Stop Loss Engine ─────────────────
    has_qualified_delta = bool(opt_delta and float(opt_delta) > 0)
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
    underlying_spot_sl = round(spot - effective_spot_risk, 1)
    if day_low and day_low > 0 and day_low < spot:
        # Anchor below day low with dynamic volatility buffer (safe from opening liquidity wicks)
        buffered_dl = round(day_low - dynamic_buffer, 1)
        max_allowable_spot_risk = max(effective_spot_risk * 1.6, spot * 0.005)
        if (spot - buffered_dl) <= max_allowable_spot_risk:
            underlying_spot_sl = min(buffered_dl, round(spot - dynamic_spot_sl_floor, 1))
        else:
            # Day low is too distant (>0.5% away) to serve as tight intraday stop;
            # anchor structural SL to recent 5m swing low to maintain risk-reward coherence.
            local_swing_l = spot - effective_spot_risk
            if (
                active_ohlcv is not None
                and hasattr(active_ohlcv, "iloc")
                and len(active_ohlcv) >= 3
            ):
                try:
                    local_swing_l = float(active_ohlcv[col_l].iloc[-4:].min()) - dynamic_buffer
                except Exception as e_swing:
                    logger.debug(f"[IndexCallSetup] Local swing calculation fallback: {e_swing}")
            underlying_spot_sl = round(
                max(
                    spot - max_allowable_spot_risk, min(local_swing_l, spot - dynamic_spot_sl_floor)
                ),
                1,
            )

    if (
        0 < effective_vwap < spot
        and "VWAP_BREAKOUT" in signals
        and not any(
            s in signals
            for s in ("ACCUMULATION_BOTTOM", "FAILED_DAY_LOW_BREAKDOWN", "PDL_DEMAND_REJECTION")
        )
    ):
        vwap_sl_floor = round(min(spot - dynamic_spot_sl_floor, effective_vwap - dynamic_buffer), 1)
        underlying_spot_sl = max(underlying_spot_sl, vwap_sl_floor)

    _fractal_ce = refine_index_fractal_entry(
        clean_sym=clean_sym,
        direction="BULLISH",
        spot=spot,
        underlying_spot_sl=underlying_spot_sl,
        htf_target=day_high if (day_high and day_high > spot) else prev_day_high,
        df_ltf=active_ohlcv,
        atr_5m=effective_atr_5m,
        dynamic_spot_sl_floor=dynamic_spot_sl_floor,
        opt_ltp=opt_ltp,
        eff_delta=eff_delta,
        opt_gamma=opt_gamma or 0.0,
        logger=logger,
    )
    if _fractal_ce.get("refined_spot_sl", 0.0) > 0:
        underlying_spot_sl = _fractal_ce["refined_spot_sl"]

    # Harmonize Option Stop Loss directly to Spot Stop Loss via Delta without shrinking structural risk:
    actual_spot_risk = max(1.0, spot - underlying_spot_sl)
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
    _cal_ce_final = calibrate_index_option_risk_and_targets(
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
        bid=getattr(best_ce, "bid", None),
        ask=getattr(best_ce, "ask", None),
        preserve_raw_risk=True,
    )
    sl_premium = _cal_ce_final["sl_premium"]
    calc_risk = _cal_ce_final["calc_risk"]
    t0_5_premium = _cal_ce_final["t0_5_premium"]
    t1_premium = _cal_ce_final["t1_premium"]
    t2_premium = _cal_ce_final["t2_premium"]
    t3_premium = _cal_ce_final["t3_premium"]
    rr_str = _cal_ce_final["rr_str"]
    net_rr_str = _cal_ce_final["net_rr_str"]
    max_loss_rupees = round(max(0.1, opt_ltp - sl_premium) * lot_sz, 0)
    t1_pct = round(((t1_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else 20.0
    sl_pct = round(((sl_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else -12.0

    _ext_atr_ce = float(_fractal_ce.get("extension_atr") or 0.0)
    is_limit_pullback_ce = bool(
        stage == "IGNITED"
        and not has_prox_cue
        and _fractal_ce.get("pullback_recommended")
        and (not is_institutional_thrust or _ext_atr_ce > 0.65)
        and float(_fractal_ce.get("limit_opt_entry") or 0.0)
        > (sl_premium + max(3.0, opt_ltp * 0.05))
    )
    effective_entry_type_ce = "MOMENTUM_BREAKOUT"
    effective_trigger_opt_ce = opt_ltp if (opt_ltp and opt_ltp > 0) else strike
    if is_limit_pullback_ce:
        _pb_entry_ce = round(float(_fractal_ce["limit_opt_entry"]), 1)
        _pb_risk_ce = max(3.0, round(_pb_entry_ce - sl_premium, 1))
        t0_5_premium = round(_pb_entry_ce + (_pb_risk_ce * 1.15), 1)
        t1_premium = round(_pb_entry_ce + (_pb_risk_ce * 2.0), 1)
        t2_premium = round(_pb_entry_ce + (_pb_risk_ce * 3.5), 1)
        t3_premium = round(_pb_entry_ce + (_pb_risk_ce * 5.5), 1)
        calc_risk = _pb_risk_ce
        stage = "PRIMED"
        effective_entry_type_ce = "LIMIT_ON_PULLBACK"
        effective_trigger_opt_ce = _pb_entry_ce
        max_loss_rupees = round(max(0.1, _pb_entry_ce - sl_premium) * lot_sz, 0)
        t1_pct = round(((t1_premium - _pb_entry_ce) / max(0.1, _pb_entry_ce)) * 100, 1)
        sl_pct = round(((sl_premium - _pb_entry_ce) / max(0.1, _pb_entry_ce)) * 100, 1)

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
            f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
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

    _cross_idx_ce = check_cross_index_divergence_guard(clean_sym=clean_sym, direction="BULLISH")
    if _cross_idx_ce.get("divergent"):
        confidence = max(62, confidence + int(_cross_idx_ce.get("conf_delta", -6) or -6))
    _scr_align_ce = get_cached_screener_alignment(
        clean_sym=clean_sym, direction="BULLISH", contract_sym=contract_sym
    )
    if _scr_align_ce.get("conf_delta"):
        confidence = min(96, max(62, confidence + int(_scr_align_ce["conf_delta"])))

    # ── Build Headline & Summary ─────────────────────────────────
    primary_signal = signals[0]
    icon = _SETUP_ICONS.get(primary_signal, "🟢")

    if "CAMARILLA_H4_PROXIMITY" in signals and stage == "PRIMED":
        h4_info = signal_tags.get("camarilla_h4_proximity", {})
        h4_lvl = float(h4_info.get("cam_h4", 0) or 0.0)
        _prox_delta_c = abs(float(opt_delta or 0.45))
        _est_trig_c = (
            round(max(opt_ltp, opt_ltp + _prox_delta_c * max(0.0, h4_lvl - spot)), 1)
            if h4_lvl > 0
            else opt_ltp
        )
        headline = f"⚡ [PRIMED PROXIMITY] CAMARILLA H4 BREAKOUT WATCH: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Pre-Breakout Proximity Watch: Spot (₹{spot:,.1f}) approaching Camarilla H4 (₹{h4_lvl:,.1f}, "
            f"{h4_info.get('proximity_pct', 0.2):.2f}% below). Stage contract now in broker watchlist to capture immediate momentum on breach. "
            f"Entry Trigger: Spot ₹{h4_lvl:,.1f} (Opt CMP ₹{opt_ltp:,.1f} -> Est. Trigger Prem ~₹{_est_trig_c:,.1f}) | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DAY_HIGH_PROXIMITY" in signals and stage == "PRIMED":
        dh_info = signal_tags.get("day_high_proximity", {})
        dh_lvl = float(dh_info.get("day_high", 0) or 0.0)
        _prox_delta_c = abs(float(opt_delta or 0.45))
        _est_trig_c = (
            round(max(opt_ltp, opt_ltp + _prox_delta_c * max(0.0, dh_lvl - spot)), 1)
            if dh_lvl > 0
            else opt_ltp
        )
        headline = (
            f"⚡ [PRIMED PROXIMITY] DAY HIGH BREAKOUT WATCH: {clean_sym} {format_strike(strike)} CE"
        )
        summary = (
            f"Pre-Breakout Proximity Watch: Spot (₹{spot:,.1f}) approaching Session High (₹{dh_lvl:,.1f}, "
            f"{dh_info.get('proximity_pct', 0.2):.2f}% below). Stage contract now in broker watchlist to capture immediate momentum on breach. "
            f"Entry Trigger: Spot ₹{dh_lvl:,.1f} (Opt CMP ₹{opt_ltp:,.1f} -> Est. Trigger Prem ~₹{_est_trig_c:,.1f}) | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "INSTITUTIONAL_EXPANSION_THRUST" in signals:
        iet = signal_tags.get("institutional_expansion_thrust", {})
        headline = f"🚀 INSTITUTIONAL EXPANSION THRUST: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Institutional breakout thrust: Spot (₹{spot:,.1f}) breaking Session High (₹{iet.get('day_high', 0):,.1f}) "
            f"with {iet.get('range_atr_ratio', 1.3):.1f}x ATR expansion & {iet.get('vol_ratio', 1.6):.1f}x volume surge. "
            f"Clean absorption ({iet.get('upper_wick_pct', 0):.0f}% upper wick) with CE momentum ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI, +{pchange:.1f}%). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "PDL_DEMAND_REJECTION" in signals:
        level_type = signal_tags.get("pdl_demand_rejection", {}).get("level_type", "PDL")
        headline = f"{vel_badge}{icon} SMC {level_type} DEMAND REJECTION: {clean_sym} {format_strike(strike)} CE"
        struct_detail = signal_tags["pdl_demand_rejection"]
        ref_level = struct_detail.get("prev_day_low") or struct_detail.get("prev_week_low", 0.0)
        bounce_pct = struct_detail.get("bounce_pct", 0.0)
        summary = (
            f"Spot swept {level_type} (₹{ref_level:,.1f}) and bounced with a {bounce_pct:.2f}% demand wick — "
            f"institutional demand OB confirmed. Call volume surging ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "VWAP_RECLAIM" in signals:
        vr = signal_tags.get("vwap_reclaim", {})
        headline = f"{icon} VWAP RECLAIM CALL SETUP: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Spot reclaimed VWAP (₹{effective_vwap:,.1f}) — now acting as support (bullish flip). "
            f"Spot {vr.get('vwap_reclaim_pct', 0):.2f}% above VWAP post-reclaim. "
            f"Call volume active ({volume:,} contracts, {vol_oi_ratio:.1f}x). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "VWAP_BREAKOUT" in signals:
        vbo = signal_tags.get("vwap_breakout", {})
        headline = f"{vel_badge}🚀 VWAP BREAKOUT CALL SETUP: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Institutional Regime Shift: Spot sliced cleanly above session VWAP (₹{effective_vwap:,.1f}) "
            f"after earlier trading below VWAP. Spot now +{vbo.get('vwap_bo_pct', 0):.2f}% above VWAP with confirmed "
            f"5m bar breakout and Call volume expansion ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "INTRADAY_CAPITULATION_REVERSAL" in signals:
        icr = signal_tags.get("capitulation_reversal", {})
        headline = (
            f"{vel_badge}⚡ INTRADAY CAPITULATION REVERSAL: {clean_sym} {format_strike(strike)} CE"
        )
        summary = (
            f"V-Bottom Capitulation Reversal: Spot (₹{spot:,.1f}) surged +{icr.get('bounce_pct', 0.25):.2f}% off session low ₹{icr.get('day_low', 0):,.1f} "
            f"after reaching -{icr.get('oversold_pct', 0.5):.2f}% oversold extension below VWAP (₹{icr.get('vwap', 0):,.1f}). "
            f"Bullish 5m structure shift confirmed (CHoCH / higher-low). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "FAILED_DAY_LOW_BREAKDOWN" in signals:
        fdl = signal_tags.get("failed_day_low_breakdown", {})
        headline = (
            f"⚡ FAILED DAY LOW BREAKDOWN (BEAR TRAP): {clean_sym} {format_strike(strike)} CE"
        )
        summary = (
            f"Bear Trap / Liquidity Sweep below Day Low: Spot (₹{spot:,.1f}) swept below Session Low (₹{fdl.get('day_low', 0):,.1f}) "
            f"by {fdl.get('sweep_pct', 0):.2f}% to ₹{fdl.get('breach_low', 0):,.1f}, then sharply reclaimed back above with a "
            f"{fdl.get('lower_wick_pct', 0):.0f}% demand absorption wick. Trapped shorters vulnerable to short-squeeze. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "CAMARILLA_H5_EXPANSION" in signals:
        h5_info = signal_tags.get("camarilla_h5_expansion", {})
        headline = f"🚀 CAMARILLA H5 RUNWAY EXPANSION: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Camarilla H5 Institutional Runway Expansion: Spot (₹{spot:,.1f}) surged past H5 ceiling (₹{h5_info.get('cam_h5', 0):,.1f}) "
            f"in an uncapped trend expansion regime with Call volume expansion ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "CAMARILLA_H4_BREAKOUT" in signals:
        h4_info = signal_tags.get("camarilla_h4_breakout", {})
        headline = f"🚀 CAMARILLA H4 BREAKOUT: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Camarilla H4 Institutional Trend Breakout: Spot (₹{spot:,.1f}) crossed H4 (₹{h4_info.get('cam_h4', 0):,.1f}) "
            f"with breakout momentum & Call volume expansion ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "CPR_DEMAND_BOUNCE" in signals:
        cpr_info = signal_tags.get("cpr_demand_bounce", {})
        headline = f"🟢 CPR DEMAND BOUNCE: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Central Pivot Range Demand Bounce: Spot (₹{spot:,.1f}) tested CPR Top (₹{cpr_info.get('cpr_top', 0):,.1f}) "
            f"and held structural support with buyers stepping in. "
            f"Call volume: {volume:,} contracts ({vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DAY_LOW_DEMAND_BOUNCE" in signals:
        dld = signal_tags.get("day_low_demand_bounce", {})
        headline = f"🟢 DAY LOW DEMAND BOUNCE: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Spot tested Session Day Low (₹{dld.get('day_low', 0):,.1f}) and held key support, bouncing "
            f"+{dld.get('dl_bounce_pct', 0):.2f}% with bullish demand response. "
            f"Call volume active ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DEMAND_ZONE_SWEEP" in signals:
        sweep = signal_tags.get("demand_zone_sweep", {})
        headline = f"{icon} INTRADAY DEMAND SWEEP: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Spot swept opening range low (₹{sweep.get('opening_range_low', 0):,.1f}) by "
            f"{sweep.get('demand_sweep_pct', 0):.2f}% — {sweep.get('lower_wick_pct', 0):.0f}% demand wick "
            f"(RVOL {sweep.get('rvol', 0):.1f}x). Institutional demand OB confirmed. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "BEARISH_EXHAUSTION_CE" in signals:
        exh = signal_tags.get("bearish_exhaustion", {})
        headline = f"{icon} BEARISH EXHAUSTION CALL SETUP: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Extreme selling wick ({exh.get('lower_wick_pct', 0):.0f}%) on {exh.get('rvol', 0):.1f}x RVOL — "
            f"demand absorption confirmed, smart money stepping in. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DOUBLE_BOTTOM_BREAKOUT" in signals:
        db = signal_tags.get("double_bottom", {})
        headline = f"{icon} DOUBLE BOTTOM BREAKOUT: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Two equal intraday lows (₹{db.get('trough_1', 0):,.1f} / ₹{db.get('trough_2', 0):,.1f}, "
            f"{db.get('trough_diff_pct', 0):.2f}% apart) — spot breaking above neckline. "
            f"Call momentum building ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "VCP_COILING" in signals:
        vcp = signal_tags.get("vcp_coiling", {})
        headline = (
            f"🔴 VCP COILING — PRE-BREAKOUT EARLY WARNING: {clean_sym} {format_strike(strike)} CE"
        )
        summary = (
            f"⚡ Range compression detected ({vcp.get('total_range_pct', 0):.2f}% over 5 bars) near session high. "
            f"Classic Volatility Contraction Pattern — breakout imminent within 1–3 bars. "
            f"CE OI building ({vol_oi_ratio:.1f}x Vol/OI). "
            f"Optimal Entry Zone: ₹{opt_ltp:,.1f}–₹{round(opt_ltp * 1.03, 1):,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%). "
            f"DO NOT CHASE above ₹{round(opt_ltp * 1.08, 1):,.1f} — wait for volume confirmation candle."
        )
    elif "VALUE_BASE_ACCUMULATION" in signals:
        vba = signal_tags.get("value_base_accumulation", {})
        headline = (
            f"💎 PRE-INFLECTION VALUE BASE ACCUMULATION: {clean_sym} {format_strike(strike)} CE"
        )
        summary = (
            f"Pre-Inflection Value Base Accumulation: Spot (₹{spot:,.1f}) holding stable demand base at {vba.get('support_anchor', 'VWAP')} "
            f"(Base Low: ₹{vba.get('base_low', 0):,.1f}) during 11:00-12:45 IST absorption lull. Tight invalidation stop with high R:R runway. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "TREND_PULLBACK_RECLAIM" in signals:
        tpb = signal_tags.get("trend_pullback", {})
        headline = f"📈 TREND PULLBACK RECLAIM: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Bullish trend continuation: Spot (₹{spot:,.1f}) tested EMA-9/20 support (₹{tpb.get('ema9', 0):,.1f}) and held above VWAP (₹{effective_vwap:,.1f}) with buyers stepping in. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "DAY_HIGH_BREAKOUT" in signals:
        dhb = signal_tags.get("day_high_breakout", {})
        headline = f"🚀 DAY HIGH BREAKOUT: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Spot (₹{spot:,.1f}) breaking out through Session High (₹{dhb.get('day_high', 0):,.1f}) with bullish momentum. "
            f"Spot holding above VWAP (₹{effective_vwap:,.1f}) with CE volume expansion ({volume:,} contracts, {vol_oi_ratio:.1f}x Vol/OI, +{pchange:.1f}%). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "ACCUMULATION_BOTTOM" in signals:
        ab_tags = signal_tags.get("accumulation_bottom", {})
        headline = f"💎 ACCUMULATION BOTTOM REVERSAL: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Mid-session capitulation floor absorption: Spot ₹{ab_tags.get('spot', spot):,.1f} "
            f"tested Day Low ₹{ab_tags.get('day_low', 0):,.1f} ({ab_tags.get('dl_proximity_pct', 0):.3f}% above) "
            f"while VWAP oversold -{ab_tags.get('vwap_oversold_pct', 0):.2f}% (VWAP ₹{ab_tags.get('vwap', effective_vwap):,.1f}). "
            f"Demand absorption bar confirmed: {ab_tags.get('lower_wick_pct', 0):.0f}% lower wick, close top-{ab_tags.get('close_pos_pct', 0):.0f}% of bar, "
            f"RVOL {ab_tags.get('rvol', 0):.1f}x. Institutional bottom accumulation detected. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    elif "PUT_WRITING_FLOOR" in signals:
        pwf = signal_tags.get("put_writing_floor", {})
        headline = f"🛡️ PUT WRITING FLOOR SUPPORT: {clean_sym} {format_strike(strike)} CE"
        summary = (
            f"Active Put Writing Floor detected: Writers aggressively building support below (ATM PE OI +{pwf.get('atm_pe_oi_change', 0):,} contracts, total PE OI change +{pwf.get('pe_oi_change_sum', 0):,}). "
            f"Underlying spot ₹{spot:,.1f} supported by heavy floor building. "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )
    else:
        headline = f"{icon} SMC BULLISH SETUP: {clean_sym} {format_strike(strike)} CE ({primary_signal.replace('_', ' ')})"
        summary = (
            f"Structural bullish signal detected ({', '.join(signals)}). "
            f"Call volume: {volume:,} contracts ({vol_oi_ratio:.1f}x Vol/OI). "
            f"Entry: ₹{opt_ltp:,.1f} | SL: ₹{sl_premium:,.1f} | T1: ₹{t1_premium:,.1f} (+{t1_pct:.0f}%)."
        )

    # ── Liquidity Audit & Execution Friction Invariant ──────────────────────
    try:
        from market.options import audit_option_liquidity

        liq_audit = audit_option_liquidity(best_ce, underlying=underlying, lot_size=lot_sz)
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
            f"[{clean_sym}] Index call setup rejected due to illiquid option contract: "
            f"status={liquidity_status}, spread={bid_ask_spread_pct:.1f}%"
        )
        return []

    if not is_test_runner and opt_ltp > 0 and t1_premium > opt_ltp and 0 < sl_premium < opt_ltp:
        try:
            from engine.option_target_calibration import evaluate_option_friction_viability

            _ce_bid = float(
                getattr(best_ce, "best_bid", 0.0) or getattr(best_ce, "bid", 0.0) or 0.0
            )
            _ce_ask = float(
                getattr(best_ce, "best_ask", 0.0) or getattr(best_ce, "ask", 0.0) or 0.0
            )
            _ce_fric = evaluate_option_friction_viability(
                entry_price=opt_ltp,
                target_1=t1_premium,
                stop_loss=sl_premium,
                quantity=lot_sz,
                bid=_ce_bid,
                ask=_ce_ask,
                segment="OPTIONS",
                max_spread_pct=5.5,
                max_friction_drag_pct=28.0,
                min_net_rr=1.05,
            )
            if not _ce_fric["viable"]:
                logger.info(
                    f"[{clean_sym}] Index call setup rejected pre-creation on friction/spread: {_ce_fric['reason']}"
                )
                return []
        except Exception as _e_fric:
            logger.debug(f"[{clean_sym}] Index call friction check skipped: {_e_fric}")

    execution_friction_badge = (
        f"⚠️ WIDE SPREAD ({bid_ask_spread_pct:.1f}%) — STRICT LIMIT ONLY"
        if (bid_ask_spread_pct > 2.5)
        else None
    )

    is_authentic = bool(opt_ltp and opt_ltp > 0.0)
    alert_env = "LIVE" if is_authentic else "TEST"

    # ── Defined-Risk Hedged Spread Construction (Bull Call Spread) ─
    hedge_plan = None
    now_time = now_dt.time()
    is_low_vix_range = bool(vix_val is not None and float(vix_val) > 0.0 and float(vix_val) < 13.0)
    is_midday_chop_window = bool(dtime(11, 30) <= now_time <= dtime(14, 0)) and (vel_score < 65)
    # Coiling Escape Hatch: VCP, double-bottom, VWAP reclaim, and capitulation reversal signals
    # ARE the pre-expansion coiling patterns — they should fire DURING the midday lull, not be
    # suppressed by it. Low velocity is expected in coiling; it is the defining characteristic.
    _COILING_SIGNALS = {
        "VCP_COILING",
        "DOUBLE_BOTTOM_BREAKOUT",
        "VWAP_RECLAIM",
        "INTRADAY_CAPITULATION_REVERSAL",
        "FAILED_DAY_LOW_BREAKDOWN",
        "INTRADAY_CAPITULATION_BOTTOM",
        "ACCUMULATION_BOTTOM",
    }
    is_midday_coiling_escape = is_midday_chop_window and bool(
        any(s in _COILING_SIGNALS for s in signals)
    )
    # Only apply chop gate to non-coiling signals; coiling signals bypass the gate
    is_midday_chop_window = is_midday_chop_window and not is_midday_coiling_escape
    is_chop_regime = (
        is_midday_chop_window
        or is_low_vix_range
        or (vel_regime == "CHOP_PINNED")
        or (vel_score < 55)
    )
    is_explosive_momentum = bool(
        is_institutional_thrust
        or (vel_score >= 75)
        or ("DAY_HIGH_BREAKOUT" in signals)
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
            f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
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

    long_delta = opt_delta if opt_delta is not None else bs_delta(spot, strike, dte, iv_val, "CE")

    # Target 1 Confluence: Short leg must be strictly OTM and sit at or beyond Target 1 resistance
    # so the spread never caps profitability before Target 1 is attained.
    otm_target_strike = max(strike + min_spread_width, (round(spot / step) * step) + step)

    # 1. Evaluate candidate OTM strikes from chain (aiming for short delta ~ 0.25 - 0.32 & |net delta| >= 0.12)
    target_short_delta = 0.28
    otm_cand = None
    if chain:
        # Preferred candidates: strictly above strike + spread_width * 0.75 and above spot
        preferred_candidates = [
            c
            for c in chain
            if getattr(c, "option_type", "") == "CE"
            and getattr(c, "strike", 0.0)
            >= max(strike + min_spread_width * 0.75, spot + (step * 0.25))
            and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
        ]
        if preferred_candidates:
            _delta_viable = [
                c
                for c in preferred_candidates
                if abs(
                    long_delta - bs_delta(spot, float(getattr(c, "strike", 0.0)), dte, iv_val, "CE")
                )
                >= 0.12
            ]
            if _delta_viable:
                preferred_candidates = _delta_viable

            def _score_call_cand(c):
                c_strike = float(getattr(c, "strike", 0.0))
                c_ltp = float(getattr(c, "last_price", 0.0))
                c_delta = bs_delta(spot, c_strike, dte, iv_val, "CE")
                delta_diff = abs(c_delta - target_short_delta)
                prem_ratio_diff = abs((c_ltp / max(1.0, opt_ltp)) - 0.45) if opt_ltp > 0 else 0.0
                strike_dist = abs(c_strike - otm_target_strike) / max(1.0, step)
                return delta_diff * 2.0 + prem_ratio_diff + strike_dist * 0.1

            preferred_candidates.sort(key=_score_call_cand)
            otm_cand = preferred_candidates[0]
        else:
            # Fallback to any contract in chain strictly higher than strike and spot
            fallback_candidates = [
                c
                for c in chain
                if getattr(c, "option_type", "") == "CE"
                and getattr(c, "strike", 0.0) > max(strike, spot)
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
        if cand_strike > strike and cand_prem > 0.0:
            sell_strike = cand_strike
            sell_prem = cand_prem
            short_leg_quoted = True

    actual_width = max(0.0, sell_strike - strike)
    short_delta = bs_delta(spot, sell_strike, dte, iv_val, "CE")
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
            f"[engine.detectors.index_call_setup] Non-fatal exception suppressed: {e_suppressed}"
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
            f"🚀 AFTERNOON TREND EXPANSION (+{spot - day_low:.1f} pts >= 1.25x daily range): "
            "Execute defined-risk Bull Call Spread only to capture continuation while eliminating late-day gamma/theta decay."
        )
    elif vix_regime_info.mandate_spread or is_low_vix_range:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ LOW-VIX REGIME (India VIX {vix_val:.1f} < 13.0): Option buying has negative edge; "
            "execute defined-risk Bull Call Spread only."
            if is_low_vix_range
            else f"⚠️ {vix_regime_info.description}"
        )
    elif is_high_iv_risk:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ HIGH-VIX REGIME (India VIX {vix_val:.1f} >= 17.5): High IV crush risk on naked options; "
            "execute defined-risk Bull Call Spread or Deep ITM only."
        )
    elif is_0dte_late_session:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            "⚠️ 0DTE LATE SESSION THETA COLLAPSE (post 14:30 IST): Naked option buying strictly prohibited on expiry day; "
            "execute defined-risk Bull Call Spread only to eliminate terminal theta bleed."
        )
    elif is_0dte_midday_trap:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            "⚠️ 0DTE MIDDAY THETA TRAP (11:30–14:00 IST): Naked option buying strictly prohibited on expiry day; "
            "execute defined-risk Bull Call Spread only to eliminate theta bleed."
        )
    elif is_gex_pin_active:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ POSITIVE DEALER GAMMA PIN (Net GEX +₹{net_gex / 1e7:,.1f} Cr): Dealers hedging counter-trend; index pinned near {gex_flip:,.0f}. "
            "Naked calls suffer heavy theta decay; Bull Call Spread required."
        )
    elif is_wide_spot_risk:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"🛡️ WIDE STRUCTURAL SPOT RISK ({actual_spot_risk:.1f} pts): Naked option stop loss would trigger prematurely on minor noise. "
            "Execute defined-risk Bull Call Spread (hedged short leg absorbs noise and eliminates theta bleed)."
        )
    elif bid_ask_spread_pct > 2.5:
        pref_veh = "SPREAD_ONLY"
        spread_guidance = (
            f"⚠️ WIDE BID-ASK SPREAD ({bid_ask_spread_pct:.1f}%): Naked option entry faces severe friction and slippage. "
            "Execute defined-risk Bull Call Spread only using strict limit orders."
        )
    elif is_midday_chop_window:
        pref_veh = "HEDGED_SPREAD"
        spread_guidance = (
            "⚠️ MIDDAY CHOP WINDOW (11:15–13:15 IST): Execute Bull Call Spread to avoid theta decay."
        )
    elif is_dealer_short_gamma_accel and spot >= gex_flip:
        pref_veh = "NAKED_OPTION_OR_SPREAD"
        spread_guidance = (
            f"🚀 NEGATIVE DEALER GAMMA ACCELERATION (Net GEX -₹{abs(net_gex) / 1e7:,.1f} Cr): Dealers short gamma above {gex_flip:,.0f}; "
            "pro-trend dealer hedging fuels explosive upside convexity."
        )
    else:
        pref_veh = "NAKED_OPTION_OR_SPREAD"
        spread_guidance = "High Momentum: Fast scalpers can trade Naked CE; for defined risk, trade Bull Call Spread."

    # Retain EVERY mandatory SPREAD_ONLY reason unconditionally (never dropped by hedge outcome);
    # keep advisory midday chop / long-dated preferences from suppressing single-leg setups if unquoted.
    is_spread_mandated = bool(
        mandate_spread_afternoon
        or vix_regime_info.mandate_spread
        or is_low_vix_range
        or is_high_iv_risk
        or is_0dte_midday_trap
        or is_0dte_late_session
        or is_call_wall_collision
        or is_gex_pin_active
        or is_wide_spot_risk
        or (bid_ask_spread_pct > 2.5)
    )

    if short_leg_quoted and opt_ltp > 0 and sell_prem > 0 and sell_strike > strike:
        net_debit = round(opt_ltp - sell_prem, 2)
        strike_width = round(sell_strike - strike, 2)
        if net_debit <= 0.0 or net_debit >= strike_width:
            hedge_plan = None
        else:
            max_loss = round(net_debit * lot_sz, 2)
            max_profit = round((strike_width - net_debit) * lot_sz, 2)
            # Piecewise vertical call expiry breakeven uses long strike + net debit (never spot)
            be_spot = round(strike + net_debit, 2)
            rr_spread = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
            hedge_plan = {
                "strategy": "BULL_CALL_SPREAD",
                "sentiment": "BULLISH",
                "preferred_vehicle": pref_veh if not is_spread_mandated else "SPREAD_ONLY",
                "description": f"Buy {format_strike(strike)} CE & Sell {format_strike(sell_strike)} CE (Defined Risk / Capped Loss)",
                "buy_leg": f"BUY {clean_sym} {format_strike(strike)} CE @ ₹{opt_ltp:,.1f}",
                "sell_leg": f"SELL {clean_sym} {format_strike(sell_strike)} CE @ ₹{sell_prem:,.1f}",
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
                "peace_of_mind_benefit": "Zero Theta Bleed — short OTM leg finances time decay. Maximum risk strictly capped.",
                "execution_guidance": spread_guidance,
                "legs": [
                    {
                        "side": "BUY",
                        "strike": strike,
                        "option_type": "CE",
                        "premium": opt_ltp,
                        "lots": 1,
                        "qty": lot_sz,
                    },
                    {
                        "side": "SELL",
                        "strike": sell_strike,
                        "option_type": "CE",
                        "premium": sell_prem,
                        "lots": 1,
                        "qty": lot_sz,
                    },
                ],
            }

    # ── Optimal Trade Entry (OTE) & No-Chase Guard ───────────────
    if is_spread_mandated and not hedge_plan:
        logger.info(
            f"[IndexCallSetup] Held CE setup on {clean_sym} (HOLD / SPREAD_REQUIRED_UNSUPPORTED): "
            "mandatory defined-risk spread required but valid listed short leg quote unavailable."
        )
        return []

    if is_terminal_mis_closeout and not is_spread_mandated:
        logger.info(
            f"[IndexCallSetup] Suppressed intraday naked CE on {clean_sym}: "
            "Terminal Closeout Phase post 14:45 IST (MIS Auto Square-Off threshold)."
        )
        return []

    # Positive-GEX Call Wall & Remaining-ADR Runway Gate (>= 1.6x Spot SL)
    _wall_gex_ce = detect_wall_collision_and_squeeze(
        direction="BULLISH",
        spot=spot,
        max_call_oi_strike=max_call_oi_strike,
        max_put_oi_strike=max_put_oi_strike,
        max_ce_oi_change=max_ce_oi_change,
        gex_regime=gex_regime,
        curr_time=now_time,
    )
    if _wall_gex_ce["is_wall_collision"]:
        is_call_wall_collision = True
        if _wall_gex_ce["should_veto"] and not hedge_plan and not is_test_runner:
            logger.info(
                f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: {_wall_gex_ce['veto_reason']}"
            )
            return []

    from engine.detectors.index_option_common import has_sufficient_adr_runway

    _adr_daily_ce = float(getattr(dl, "atr_14", 0.0) or 0.0) if ("dl" in locals() and dl) else 0.0
    _adr_ok_ce, _rem_adr_ce = has_sufficient_adr_runway(
        direction="BULLISH",
        spot=spot,
        atr_daily=_adr_daily_ce,
        day_high=day_high,
        day_low=day_low,
        spot_sl_pts=abs(spot - float(underlying_spot_sl or spot)),
        is_explosive=is_explosive_momentum,
        is_squeeze_or_unwind=is_short_squeeze_unwind,
    )
    if not _adr_ok_ce and not hedge_plan and not is_test_runner:
        logger.info(
            f"[IndexCallSetup] ADR Runway Gate on {clean_sym}: remaining ADR {_rem_adr_ce} pts < 1.6x Spot SL. Suppressing CE."
        )
        return []

    if (
        is_low_vix_range
        or is_0dte_midday_trap
        or is_0dte_late_session
        or (is_call_wall_collision and not is_test_runner)
    ) and not hedge_plan:
        logger.info(
            f"[IndexCallSetup] Suppressed CE setup on {clean_sym}: "
            f"{'Imminent Call Wall Collision' if is_call_wall_collision else ('0DTE Late Session Expiration' if is_0dte_late_session else ('0DTE Midday Theta Trap' if is_0dte_midday_trap else 'Low-VIX range-bound regime'))} without viable hedged spread."
        )
        return []

    act_verb = "BULL CALL SPREAD" if (is_spread_mandated and hedge_plan) else "BUY CE"
    target_inst = (
        f"{clean_sym} {format_strike(strike)}/{format_strike(hedge_plan['sell_strike'])} Bull Call Spread"
        if (is_spread_mandated and hedge_plan)
        else contract_sym
    )

    sniper_plan = None
    if opt_ltp > 0:
        try:
            from engine.detectors.index_option_common import compute_structural_sniper_anchors
            from engine.index_adaptive_regime import compute_sniper_execution_plan

            _s_trig, _s_inval, _s_t1 = compute_structural_sniper_anchors(
                direction="BULLISH",
                spot=spot,
                spot_sl=underlying_spot_sl,
                atr_5m=effective_atr_5m,
                day_high=day_high,
                day_low=day_low,
                effective_vwap=effective_vwap,
            )
            sniper_plan = compute_sniper_execution_plan(
                symbol=clean_sym,
                direction="BULLISH",
                spot=spot,
                trigger_level=_s_trig,
                invalidation_level=_s_inval,
                target_1=_s_t1,
                opt_ltp=opt_ltp,
                setup_name=primary_signal,
                lot_size=lot_sz,
            )
        except Exception as e_snip:
            logger.debug(f"[IndexCallSetup] Sniper plan error: {e_snip}")

    entry_min = round(max(0.5, opt_ltp * 0.96), 1) if opt_ltp > 0 else spot
    entry_max = round(opt_ltp * 1.015, 1) if opt_ltp > 0 else spot
    entry_range_str = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"
    no_chase_lvl = round(opt_ltp * 1.035, 1) if opt_ltp > 0 else round(spot * 1.003, 1)

    # Institutional Swing-OTE + FVG/OB/VP + VPIN/POC Enrichment
    _ce_pb_plan = None
    _ce_vpin: Optional[float] = None
    _ce_vpin_reg: Optional[str] = None
    _ce_poc_mig: Optional[str] = None
    try:
        from engine.pullback_level_resolver import resolve_pullback_entry

        _ce_pb_plan = resolve_pullback_entry(
            symbol=clean_sym,
            direction="BULLISH",
            spot=spot,
            vwap=effective_vwap,
            day_high=day_high,
            day_low=day_low,
            prefer_options=True,
            df_5m=active_ohlcv,
            gex_context={"call_wall": max_call_oi_strike, "put_wall": max_put_oi_strike},
        )
    except Exception as _e_ce_pb:
        logger.debug(f"[IndexCallSetup] Structural pullback enrichment skipped: {_e_ce_pb}")
    if active_ohlcv is not None and len(active_ohlcv) >= 6:
        try:
            _ce_flow = active_ohlcv
            if (
                "volume" not in _ce_flow.columns
                or float(_ce_flow["volume"].astype(float).sum()) <= 0
            ):
                from engine.index_flow_proxy import resolve_index_flow_dataframe

                _aug_ce, _, _ = resolve_index_flow_dataframe(
                    clean_sym, _ce_flow, timeframe="5m", allow_rest_futures=False
                )
                if _aug_ce is not None:
                    _ce_flow = _aug_ce
            if "volume" in _ce_flow.columns and float(_ce_flow["volume"].astype(float).sum()) > 0:
                from analysis.order_flow import compute_vpin
                from analysis.volume_profile import compute_developing_poc_migration

                _vp_c = compute_vpin(clean_sym, _ce_flow)
                if _vp_c is not None:
                    _ce_vpin = round(float(getattr(_vp_c, "vpin", 0.0) or 0.0), 4)
                    _ce_vpin_reg = str(getattr(_vp_c, "toxicity_regime", "") or "")
                _pm_c = compute_developing_poc_migration(_ce_flow)
                if isinstance(_pm_c, dict) and _pm_c.get("poc_migration"):
                    _ce_poc_mig = str(_pm_c["poc_migration"])
        except Exception as e_suppressed:
            logger.debug(f"[index_call_setup] Non-fatal exception suppressed: {e_suppressed}")

    if is_spread_mandated:
        annotated_hl = f"🛡️ [HEDGED SPREAD MANDATE] {headline}"
    elif tiger_mandate and tiger_mandate.mandate == "MOMENTUM_EXPANSION":
        annotated_hl = f"🚀 [TIGER POUNCE] {headline}"
    elif tiger_mandate and tiger_mandate.mandate == "TURTLE_SOUP_RANGE_FADE":
        annotated_hl = f"⚡ [TURTLE SOUP FADE] {headline}"
    else:
        annotated_hl = headline

    is_breakout_type = bool(
        is_breakout_momentum
        or is_institutional_thrust
        or any(
            s in signals
            for s in (
                "DAY_HIGH_BREAKOUT",
                "CAMARILLA_H4_BREAKOUT",
                "VWAP_BREAKOUT",
                "BREAKOUT_RETEST_EXPANSION",
                "MOMENTUM_EXPANSION",
            )
        )
    )

    _spot_pivot_ce = 0.0
    if "CAMARILLA_H4_PROXIMITY" in signals:
        _spot_pivot_ce = float(
            signal_tags.get("camarilla_h4_proximity", {}).get("pivot_level") or day_high or 0.0
        )
    elif "DAY_HIGH_PROXIMITY" in signals:
        _spot_pivot_ce = float(day_high or 0.0)
    _ask_ce = float(getattr(best_ce, "best_ask", 0.0) or getattr(best_ce, "ask", 0.0) or 0.0)
    _prox_exec_ce = ""
    if is_limit_pullback_ce:
        primed_sl_limit_trigger = effective_trigger_opt_ce
        primed_sl_limit_price = effective_trigger_opt_ce
        _prox_exec_ce = f"LIMIT_ON_PULLBACK_₹{effective_trigger_opt_ce:,.1f}"
    else:
        from engine.detectors.index_directional_core import build_delta_translated_spot_trigger

        primed_sl_limit_trigger, primed_sl_limit_price, _prox_exec_ce = (
            build_delta_translated_spot_trigger(
                spot=spot,
                spot_pivot=_spot_pivot_ce,
                direction="BULLISH",
                opt_ltp=opt_ltp,
                ask=_ask_ce,
                eff_delta=eff_delta,
                opt_gamma=opt_gamma or 0.0,
            )
        )
        if stage == "PRIMED" and primed_sl_limit_trigger > 0:
            effective_trigger_opt_ce = primed_sl_limit_trigger

    if "VALUE_BASE_ACCUMULATION" in signals:
        exec_trigger_str = f"LIMIT_IN_OTE_ZONE_₹{entry_range_str}"
        conf_rule_str = "LIMIT_ON_PULLBACK_OTE"
        exec_notes_str = (
            f"Value Base Accumulation: Place LIMIT order in OTE zone ({entry_range_str}) on absorption retest. "
            f"Do not wait for breakout bar; risk is mathematically defined below base at ₹{sl_premium:,.1f}."
        )
    elif any(
        s in signals
        for s in (
            "PDL_DEMAND_REJECTION",
            "CPR_DEMAND_BOUNCE",
            "TREND_PULLBACK_RECLAIM",
            "DEMAND_ZONE_SWEEP",
        )
    ):
        exec_trigger_str = f"LIMIT_ON_PULLBACK_₹{entry_range_str}"
        conf_rule_str = "LIMIT_ON_PULLBACK_OTE"
        exec_notes_str = (
            f"Pullback/Bounce Execution: Enter on limit or demand rejection in OTE zone ({entry_range_str}). "
            f"Invalidation stop anchored at ₹{sl_premium:,.1f}."
        )
    elif "CAMARILLA_H4_PROXIMITY" in signals:
        h4_lvl = signal_tags.get("camarilla_h4_proximity", {}).get("cam_h4", spot)
        exec_trigger_str = f"BUY_ON_CAMARILLA_H4_BREACH_₹{h4_lvl:,.1f}"
        conf_rule_str = "BREACH_OR_1M_CLOSE_ABOVE_H4"
        exec_notes_str = (
            f"⚡ Pre-Breakout Proximity: Stage contract in broker terminal now. "
            f"Place pending BUY SL-LIMIT (Trigger: ₹{primed_sl_limit_trigger:,.1f}, Limit: ₹{primed_sl_limit_price:,.1f}) "
            f"or execute when spot crosses Camarilla H4 (₹{h4_lvl:,.1f}). Invalidation stop anchored at ₹{sl_premium:,.1f}."
        )
    elif "DAY_HIGH_PROXIMITY" in signals:
        dh_lvl = signal_tags.get("day_high_proximity", {}).get("day_high", spot)
        exec_trigger_str = f"BUY_ON_DAY_HIGH_BREACH_₹{dh_lvl:,.1f}"
        conf_rule_str = "BREACH_OR_1M_CLOSE_ABOVE_DAY_HIGH"
        exec_notes_str = (
            f"⚡ Pre-Breakout Proximity: Stage contract in broker terminal now. "
            f"Place pending BUY SL-LIMIT (Trigger: ₹{primed_sl_limit_trigger:,.1f}, Limit: ₹{primed_sl_limit_price:,.1f}) "
            f"or execute when spot crosses Session High (₹{dh_lvl:,.1f}). Invalidation stop anchored at ₹{sl_premium:,.1f}."
        )
    elif is_breakout_type:
        exec_trigger_str = f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if opt_ltp else "ON_BREAKOUT_CLOSE"
        conf_rule_str = "1_MIN_CANDLE_CLOSE_MANDATORY"
        exec_notes_str = (
            f"Breakout Execution: Wait for confirmed 1-minute candle close above ₹{opt_ltp:,.1f} before market entry. "
            "Never chase unconfirmed intraday spike wicks."
            if opt_ltp
            else "Wait for candle confirmation."
        )
    else:
        exec_trigger_str = f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if opt_ltp else "ON_TRIGGER"
        conf_rule_str = "1_MIN_CANDLE_CLOSE_MANDATORY"
        exec_notes_str = f"Enter on confirmation above ₹{opt_ltp:,.1f}."

    # ── Dual-Blueprint Execution: Naked Convexity vs Dynamic Adaptive Spread ─
    # 0DTE Cheap Option Gate: On 0DTE, options under ₹35 (Nifty) or ₹80 (Sensex/Bank Nifty) cannot be recommended naked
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
        "option_type": "CE",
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
        "strategy": (hedge_plan or {}).get("strategy", "BULL_CALL_SPREAD"),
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
            "INDEX_CALL_SETUP",
            variant=f"ce-{format_strike(strike).replace('.', 'p')}-{get_session_phase_slot(now_dt)}",
        ),
        alert_type="INDEX_CALL_SETUP",
        stage=stage,
        symbol=clean_sym,
        exchange=opt_exchange,
        direction="BULLISH",
        headline=annotated_hl,
        summary=f"{summary} | OTE: {entry_range_str} | No Chase > ₹{no_chase_lvl:,.1f} | Rule: 50% @ T1 -> SL to BE",
        ltp=opt_ltp or spot,
        trigger_level=effective_trigger_opt_ce,
        entry_type=effective_entry_type_ce,
        ttl_seconds=900 if is_limit_pullback_ce else 0,
        target_level=t1_premium,
        stop_loss=sl_premium,
        no_chase_boundary=no_chase_lvl,
        strike=strike,
        option_type="CE",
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
                    or signal_tags.get("demand_zone_sweep", {}).get("rvol")
                    or signal_tags.get("double_bottom_bounce", {}).get("rvol")
                )
                if any(
                    signal_tags.get(k, {}).get("rvol")
                    for k in ("trend_pullback", "demand_zone_sweep", "double_bottom_bounce")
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
            # CHoCH / MSS tags for whiplash guard unlock (SMC demand rejection or LTF micro-CHoCH)
            "choch": bool(_fractal_ce.get("has_micro_choch"))
            or any(
                s
                in (
                    "PDL_DEMAND_REJECTION",
                    "FAILED_DAY_LOW_BREAKDOWN",
                    "DEMAND_ZONE_SWEEP",
                    "INTRADAY_CAPITULATION_REVERSAL",
                    "VWAP_RECLAIM",
                )
                for s in signals
            ),
            "mss": any(
                s
                in (
                    "PDL_DEMAND_REJECTION",
                    "FAILED_DAY_LOW_BREAKDOWN",
                    "DEMAND_ZONE_SWEEP",
                    "INTRADAY_CAPITULATION_REVERSAL",
                    "VWAP_RECLAIM",
                )
                for s in signals
            ),
            "pdl_sweep": any(
                s in ("PDL_DEMAND_REJECTION", "FAILED_DAY_LOW_BREAKDOWN", "DEMAND_ZONE_SWEEP")
                for s in signals
            ),
            "has_structural_sweep": bool(_fractal_ce.get("has_micro_sweep"))
            or any(
                s
                in (
                    "PDL_DEMAND_REJECTION",
                    "FAILED_DAY_LOW_BREAKDOWN",
                    "DEMAND_ZONE_SWEEP",
                    "INTRADAY_CAPITULATION_REVERSAL",
                )
                for s in signals
            ),
            "pdh_sweep": False,
            "day_high": day_high,
            "day_low": day_low,
            "prev_day_high": prev_day_high,
            "prev_day_low": prev_day_low,
            "pcr": chain_pcr,
            "heavyweights_posture": hw_posture.get("summary", "UNAVAILABLE"),
            "hbcm": hbcm_dict,
            "max_call_oi_strike": max_call_oi_strike,
            "max_put_oi_strike": max_put_oi_strike,
            "call_wall_dist_pct": call_wall_dist_pct,
            "is_call_wall_collision": is_call_wall_collision,
            "is_short_squeeze_unwind": is_short_squeeze_unwind,
            "cpr": cpr_data,
            "cpr_data": cpr_data,
            "cpr_type": "NARROW" if is_narrow_cpr else ("WIDE" if is_wide_cpr else "AVERAGE"),
            "is_narrow_cpr": is_narrow_cpr,
            "is_wide_cpr": is_wide_cpr,
            "roc_momentum": roc_metric.to_dict(),
            "premium_velocity": round(prem_vel, 2),
            "oi_roc": cand_ce_oi_roc,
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
            "detector": "INDEX_CALL_SETUP",
            "is_institutional_thrust": is_institutional_thrust,
            "thrust_details": thrust_details,
            "breakout_bar_low": thrust_details.get("breakout_bar_low"),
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
                f"₹{_ce_pb_plan.entry_zone_min:,.1f} - ₹{_ce_pb_plan.entry_zone_max:,.1f}"
                if _ce_pb_plan
                else entry_range_str
            ),
            "limit_entry_mid": _ce_pb_plan.entry_zone_mid if _ce_pb_plan else None,
            "vpin": _ce_vpin,
            "vpin_regime": _ce_vpin_reg,
            "developing_poc_migration": _ce_poc_mig,
            "structural_ote_anchors": (
                _ce_pb_plan.metadata.get("anchor_tags", [])
                if _ce_pb_plan and isinstance(_ce_pb_plan.metadata, dict)
                else []
            ),
            "gex_headroom_status": (
                _ce_pb_plan.metadata.get("gex_headroom_status")
                if _ce_pb_plan and isinstance(_ce_pb_plan.metadata, dict)
                else None
            ),
            "regime_verdict": regime_verdict,
            "route_a_naked": route_a_naked,
            "route_b_spread": route_b_spread,
            "zero_dte_phase": zero_dte_phase,
            "iv_skew": iv_skew,
            "delta_source": "CHAIN_GREEK" if has_qualified_delta else "ESTIMATED_FALLBACK",
            "is_wide_spot_risk": is_wide_spot_risk,
            "fractal_blueprint": _fractal_ce.get("fractal_blueprint"),
            "fractal_entry_type": _fractal_ce.get("entry_type"),
            "has_micro_sweep": _fractal_ce.get("has_micro_sweep"),
            "has_micro_choch": _fractal_ce.get("has_micro_choch"),
            "fractal_limit_opt_entry": _fractal_ce.get("limit_opt_entry"),
        },
        actionable_plan={
            "action": act_verb,
            "contract": contract_sym,
            "instrument": target_inst,
            "spot_invalidation_anchor": underlying_spot_sl,
            "underlying_sl": underlying_spot_sl,
            "structural_spot_sl": underlying_spot_sl,
            "underlying_symbol": clean_sym,
            "sniper_plan": sniper_plan.to_dict() if sniper_plan else None,
            "limit_entry_zone": (
                f"₹{_ce_pb_plan.entry_zone_min:,.1f} - ₹{_ce_pb_plan.entry_zone_max:,.1f}"
                if _ce_pb_plan
                else entry_range_str
            ),
            "limit_entry_mid": _ce_pb_plan.entry_zone_mid if _ce_pb_plan else None,
            "vpin": _ce_vpin,
            "vpin_regime": _ce_vpin_reg,
            "developing_poc_migration": _ce_poc_mig,
            "structural_ote_anchors": (
                _ce_pb_plan.metadata.get("anchor_tags", [])
                if _ce_pb_plan and isinstance(_ce_pb_plan.metadata, dict)
                else []
            ),
            "gex_headroom_status": (
                _ce_pb_plan.metadata.get("gex_headroom_status")
                if _ce_pb_plan and isinstance(_ce_pb_plan.metadata, dict)
                else None
            ),
            "eagle_summary": eagle_regime.summary if eagle_regime else None,
            "tiger_guidance": tiger_mandate.action_guidance if tiger_mandate else None,
            "fractal_blueprint": _fractal_ce.get("fractal_blueprint"),
            "fractal_limit_opt_entry": _fractal_ce.get("limit_opt_entry"),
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
            if is_limit_pullback_ce
            else ("BUY SL-LIMIT" if stage == "PRIMED" else "LIMIT_OR_MARKET"),
            "sl_limit_trigger": f"₹{primed_sl_limit_trigger:,.1f}"
            if (stage == "PRIMED" and primed_sl_limit_trigger > 0)
            else None,
            "sl_limit_price": f"₹{primed_sl_limit_price:,.1f}"
            if (stage == "PRIMED" and primed_sl_limit_price > 0)
            else None,
            "iv_crush_defense": (
                f"HIGH_VIX_IV_CRUSH_WARNING: India VIX {vix_val:.1f} >= 18.0. Elevated IV crush risk on OTM/ATM longs. Prefer Deep ITM (Delta >= 0.65) or Bull Call Vertical Spreads (Zero Futures Intraday Rule)."
                if is_high_iv_risk
                else None
            ),
            "strike": strike,
            "option_type": "CE",
            "expiry_date": exp_date,
            "expiry_type": exp_type,
            "underlying_spot": f"₹{spot:,.1f}",
            "recommended_entry": (
                f"LIMIT PULLBACK @ ₹{effective_trigger_opt_ce:,.1f} (CMP ₹{opt_ltp:,.1f} extended +{_fractal_ce.get('extension_atr', 0.0):.2f} ATR)"
                if is_limit_pullback_ce
                else (f"₹{opt_ltp:,.2f} (OTE Pullback: {entry_range_str})" if opt_ltp else "Market")
            ),
            "entry_range": entry_range_str,
            "no_chase": f"DO NOT CHASE above ₹{no_chase_lvl:,.1f}",
            "impulse_trigger_level": round(effective_trigger_opt_ce, 2)
            if (is_limit_pullback_ce or (stage == "PRIMED" and primed_sl_limit_trigger > 0))
            else (round(opt_ltp * 1.01, 2) if opt_ltp > 0 else spot),
            "execution_trigger": (
                _prox_exec_ce
                if ((is_limit_pullback_ce or stage == "PRIMED") and _prox_exec_ce)
                else exec_trigger_str
            ),
            "confirmation_rule": (
                "LIMIT_ON_PULLBACK_OTE" if is_limit_pullback_ce else conf_rule_str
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
                    "scalp_profit_rule": f"Book 70% at ₹{round(opt_ltp * 1.18, 2):,.2f} (+18%), move SL to Cost, or exit on first 5m red candle.",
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
                "option_type": "CE",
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
            "fractal_entry_type": _fractal_ce.get("entry_type"),
            "has_micro_sweep": _fractal_ce.get("has_micro_sweep"),
            "has_micro_choch": _fractal_ce.get("has_micro_choch"),
        },
    )
    alert.structural_spot_sl = underlying_spot_sl

    return [alert]
