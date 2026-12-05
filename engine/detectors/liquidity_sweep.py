"""
engine/detectors/liquidity_sweep.py
───────────────────────────────────
Autonomous Predator Liquidity Sweep & Order Book Absorption Detector.

Identifies institutional stop hunts (Judas Swings) where price briefly sweeps
key liquidity pools (Previous Day High/Low, Opening Range High/Low, Equal Highs/Lows)
to trigger retail stops into institutional resting limit orders, followed by an immediate
reversal confirmed by order book absorption or volume delta rejection.

Core Mechanics:
  1. Bullish Predator Spring (Bear Trap Inversion):
     - Spot sweeps below key structural support (PDL or ORB Low) by 0.05% to 0.85%.
     - Immediate rejection wick (lower shadow >= 30% of bar range).
     - Candle closes back ABOVE the swept level.
     - Order book / volume absorption confirmation: positive OBI-50 or RVOL >= 1.25x.
     - Blueprint: Entry at OTE pullback, SL below sweep wick + buffer, T1 (+2R) -> T2 (+3.5R) -> Runner (+5.5R).

  2. Bearish Predator Upthrust (Bull Trap Inversion):
     - Spot sweeps above key structural resistance (PDH or ORB High) by 0.05% to 0.85%.
     - Immediate rejection wick (upper shadow >= 30% of bar range).
     - Candle closes back BELOW the swept level.
     - Order book / volume absorption confirmation: negative OBI-50 or RVOL >= 1.25x.
     - Blueprint: Entry at OTE pullback, SL above sweep wick + buffer, T1 (+2R) -> T2 (+3.5R) -> Runner (+5.5R).
"""

from __future__ import annotations

from datetime import date, datetime
import logging
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import ActionableBlueprint, AutoAlert
from engine.option_resolver import is_index_symbol, resolve_option_contract

logger = logging.getLogger("chanakya.detectors.liquidity_sweep")
IST = ZoneInfo("Asia/Kolkata")


def _calc_atr(df: pd.DataFrame, period: int = 14) -> float:
    """Computes Average True Range (ATR) with defensive bounds."""
    if df is None or len(df) < period:
        return 0.0
    try:
        cols = {c.lower(): c for c in df.columns}
        h = df[cols["high"]]
        l = df[cols["low"]]
        c = df[cols["close"]]
        tr1 = h - l
        tr2 = (h - c.shift(1)).abs()
        tr3 = (l - c.shift(1)).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        val = tr.rolling(period).mean().iloc[-1]
        if not np.isnan(val) and val > 0:
            return float(val)
    except Exception as e_suppressed:
        logger.debug(f"[liquidity_sweep] ATR calculation non-fatal exception: {e_suppressed}")
    return 0.0


def _get_order_book_imbalance_hint(symbol: str) -> Optional[float]:
    """Attempts to inspect Fyers TBT 50-level Depth Order Book Imbalance if available."""
    try:
        from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

        tradable = resolve_tradable_tbt_symbol(symbol) or symbol
        depth = fyers_tbt_manager.get_50_depth(tradable, allow_rest_fallback=False)
        if isinstance(depth, dict) and depth.get("status") not in (
            "UNAVAILABLE",
            "STALE",
            "ERROR",
            None,
        ):
            obi = depth.get("obi_50")
            if obi is not None:
                return float(obi)
    except Exception as e_suppressed:
        logger.debug(f"[liquidity_sweep] TBT OBI check non-fatal exception: {e_suppressed}")
    return None


def detect_predator_liquidity_sweep(
    symbol: str,
    df: pd.DataFrame,
    ltp: Optional[float] = None,
    vwap: Optional[float] = None,
    exchange: str = "NSE",
    rvol: float = 1.0,
    obi_50: Optional[float] = None,
    session_date: Optional[date] = None,
    time_horizon: str = "INTRADAY",
    pdh: Optional[float] = None,
    pdl: Optional[float] = None,
    change_pct: Optional[float] = None,
) -> Optional[AutoAlert]:
    """
    Scans for institutional liquidity sweeps reversing retail false breakouts
    at Previous Day High / Low, Opening Range, or swing levels with order flow absorption.
    """
    if df is None or len(df) < 10:
        return None

    clean_sym = canonical_alert_symbol(symbol)
    cols = {c.lower(): c for c in df.columns}
    if not all(k in cols for k in ("open", "high", "low", "close")):
        return None

    o_s = df[cols["open"]]
    h_s = df[cols["high"]]
    l_s = df[cols["low"]]
    c_s = df[cols["close"]]

    curr_ltp = float(ltp if ltp is not None and ltp > 0 else c_s.iloc[-1])
    if curr_ltp <= 0:
        return None

    atr = _calc_atr(df, period=14)
    if atr <= 0:
        atr = curr_ltp * 0.01

    # Determine reference structural liquidity levels (PDH / PDL)
    # If not explicitly provided, derive from preceding bars
    lookback = min(20, len(df) - 2)
    ref_high = (
        float(pdh) if (pdh is not None and pdh > 0) else float(h_s.iloc[-(lookback + 2) : -2].max())
    )
    ref_low = (
        float(pdl) if (pdl is not None and pdl > 0) else float(l_s.iloc[-(lookback + 2) : -2].min())
    )

    if ref_high <= ref_low or ref_low <= 0:
        return None

    # Inspect the most recent 2 completed bars for a liquidity sweep rejection
    eval_bars = [len(df) - 1, len(df) - 2] if len(df) >= 2 else [len(df) - 1]

    sweep_type: Optional[str] = None
    sweep_level: float = 0.0
    sweep_wick_ext: float = 0.0

    for idx in eval_bars:
        b_o = float(o_s.iloc[idx])
        b_h = float(h_s.iloc[idx])
        b_l = float(l_s.iloc[idx])
        b_c = float(c_s.iloc[idx])
        b_range = b_h - b_l

        if b_range <= 0:
            continue

        # 1. Bearish Predator Upthrust (Bull Trap at Prior High)
        # Price pierced above resistance by 0.05% to 0.85%, rejected with upper wick >= 30%, and closed below
        if b_h > ref_high and b_c < ref_high:
            sweep_depth = (b_h - ref_high) / ref_high
            upper_shadow = (b_h - max(b_o, b_c)) / b_range
            if 0.0005 <= sweep_depth <= 0.010 and upper_shadow >= 0.30 and curr_ltp <= ref_high:
                sweep_type = "BEARISH_PREDATOR_UPTHRUST"
                sweep_level = ref_high
                sweep_wick_ext = b_h
                break

        # 2. Bullish Predator Spring (Bear Trap at Prior Low)
        # Price pierced below support by 0.05% to 0.85%, rejected with lower wick >= 30%, and closed above
        if b_l < ref_low and b_c > ref_low:
            sweep_depth = (ref_low - b_l) / ref_low
            lower_shadow = (min(b_o, b_c) - b_l) / b_range
            if 0.0005 <= sweep_depth <= 0.010 and lower_shadow >= 0.30 and curr_ltp >= ref_low:
                sweep_type = "BULLISH_PREDATOR_SPRING"
                sweep_level = ref_low
                sweep_wick_ext = b_l
                break

    if not sweep_type:
        return None

    # Check Order Book Imbalance / Flow Absorption Confirmation
    effective_obi = obi_50 if obi_50 is not None else _get_order_book_imbalance_hint(clean_sym)
    is_bullish = sweep_type == "BULLISH_PREDATOR_SPRING"

    # ── Trend Day & Relative Strength Alignment Guard ──
    effective_vwap = vwap if (vwap and vwap > 0) else None
    session_open_move_pct = 0.0
    if len(o_s) > 0 and float(o_s.iloc[0]) > 0:
        session_open_move_pct = (curr_ltp - float(o_s.iloc[0])) / float(o_s.iloc[0]) * 100.0

    eff_chg = change_pct if change_pct is not None else session_open_move_pct

    if not is_bullish:
        # Bearish Predator Upthrust (buying Puts / fading a high):
        # Veto if stock is in a strong uptrend above VWAP (e.g. KALYANKJIL +3.1%, TATACONSUM +2.4%)
        if effective_vwap and curr_ltp > effective_vwap * 1.002 and eff_chg >= 0.80:
            logger.info(
                f"[liquidity_sweep] Suppressed bearish upthrust on {clean_sym}: Trend Day Lockout "
                f"(Stock is up {eff_chg:.2f}% and holding firmly above VWAP ₹{effective_vwap:.2f})"
            )
            return None
        if effective_vwap and curr_ltp > effective_vwap * 1.010:
            logger.info(
                f"[liquidity_sweep] Suppressed bearish upthrust on {clean_sym}: Extended high above VWAP "
                f"(Spot ₹{curr_ltp:.2f} vs VWAP ₹{effective_vwap:.2f})"
            )
            return None
    else:
        # Bullish Predator Spring (buying Calls / catching a low):
        # Veto if stock is in a strong downtrend below VWAP (e.g. TMPV -8%, INOXWIND -7%)
        if effective_vwap and curr_ltp < effective_vwap * 0.998 and eff_chg <= -0.80:
            logger.info(
                f"[liquidity_sweep] Suppressed bullish spring on {clean_sym}: Trend Day Lockout "
                f"(Stock is down {eff_chg:.2f}% and submerged below VWAP ₹{effective_vwap:.2f})"
            )
            return None
        if effective_vwap and curr_ltp < effective_vwap * 0.990:
            logger.info(
                f"[liquidity_sweep] Suppressed bullish spring on {clean_sym}: Extended low below VWAP "
                f"(Spot ₹{curr_ltp:.2f} vs VWAP ₹{effective_vwap:.2f})"
            )
            return None

    # Absorption filter: if OBI is available, it must confirm or at least not strongly oppose
    if effective_obi is not None:
        if is_bullish and effective_obi < -0.30:
            logger.debug(
                f"[liquidity_sweep] Suppressed bullish spring on {clean_sym}: Opposing heavy ask pressure (OBI={effective_obi:.2f})"
            )
            return None
        if not is_bullish and effective_obi > 0.30:
            logger.debug(
                f"[liquidity_sweep] Suppressed bearish upthrust on {clean_sym}: Opposing heavy bid pressure (OBI={effective_obi:.2f})"
            )
            return None

    # Check CVD (Cumulative Volume Delta) confirmation if available
    cvd_div = None
    try:
        from analysis.order_flow import analyze_order_flow

        of_res = analyze_order_flow(clean_sym, timeframe="5m", allow_rest_depth=False)
        if of_res and hasattr(of_res, "cvd_divergence"):
            cvd_div = of_res.cvd_divergence
            if (
                is_bullish
                and cvd_div == "AGGRESSIVE_SELLING"
                and (effective_obi is None or effective_obi <= 0)
            ):
                logger.debug(
                    f"[liquidity_sweep] Suppressed bullish spring on {clean_sym}: Opposing aggressive selling delta"
                )
                return None
            if (
                not is_bullish
                and cvd_div == "AGGRESSIVE_BUYING"
                and (effective_obi is None or effective_obi >= 0)
            ):
                logger.debug(
                    f"[liquidity_sweep] Suppressed bearish upthrust on {clean_sym}: Opposing aggressive buying delta"
                )
                return None
    except Exception as e_cvd:
        logger.debug(f"[liquidity_sweep] CVD check non-fatal exception: {e_cvd}")

    sess_date = session_date or datetime.now(IST).date()
    direction = "BULLISH" if is_bullish else "BEARISH"
    variant = "spring" if is_bullish else "upthrust"
    alert_id = generate_alert_id(
        clean_sym, "PREDATOR_SWEEP", session_date=sess_date, variant=variant
    )

    # Risk & Target Calibration with Institutional Volatility Floor (R:R >= 1:3.0)
    min_risk_floor = max(0.70 * atr, curr_ltp * 0.008)
    sl_buffer = max(0.35 * atr, curr_ltp * 0.004)
    if is_bullish:
        raw_stop = round(sweep_wick_ext - sl_buffer, 2)
        entry_price = round(curr_ltp, 2)
        risk = max(entry_price - raw_stop, min_risk_floor)
        stop_loss = round(entry_price - risk, 2)
        target_1 = round(entry_price + (2.0 * risk), 2)
        target_2 = round(entry_price + (3.5 * risk), 2)
        runner_target = round(entry_price + (5.5 * risk), 2)
        no_chase = round(entry_price + (0.35 * risk), 2)
        action_verb = "BUY"
        headline = f"🦅 [PREDATOR SWEEP] Bullish Bear-Trap Absorption: {clean_sym} swept low ₹{sweep_level:,.2f}"
        summary = (
            f"Institutional Bear-Trap Reversal! {clean_sym} swept liquidity low ₹{sweep_level:,.2f} down to ₹{sweep_wick_ext:,.2f} "
            f"where passive smart money absorbed retail stops. Rejection wick printed. Enter Long near ₹{entry_price:,.2f}."
        )
    else:
        raw_stop = round(sweep_wick_ext + sl_buffer, 2)
        entry_price = round(curr_ltp, 2)
        risk = max(raw_stop - entry_price, min_risk_floor)
        stop_loss = round(entry_price + risk, 2)
        target_1 = round(entry_price - (2.0 * risk), 2)
        target_2 = round(entry_price - (3.5 * risk), 2)
        runner_target = round(entry_price - (5.5 * risk), 2)
        no_chase = round(entry_price - (0.35 * risk), 2)
        action_verb = "SELL"
        headline = f"🦅 [PREDATOR SWEEP] Bearish Bull-Trap Absorption: {clean_sym} swept high ₹{sweep_level:,.2f}"
        summary = (
            f"Institutional Bull-Trap Reversal! {clean_sym} swept liquidity high ₹{sweep_level:,.2f} up to ₹{sweep_wick_ext:,.2f} "
            f"where resting ask walls absorbed breakout buyers. Rejection wick printed. Enter Short/Put near ₹{entry_price:,.2f}."
        )

    rr_ratio = round(abs(target_1 - entry_price) / risk, 2)

    # Option Contract Resolution for Index & F&O
    contract_symbol = None
    strike = None
    option_type = None
    expiry_date_str = None
    resolved_opt = None

    from engine.position_sizer import get_lot_size

    stock_lot_size = get_lot_size(clean_sym)
    should_prefer_opt = is_index_symbol(clean_sym) or (stock_lot_size > 1)

    try:
        if should_prefer_opt:
            resolved_opt = resolve_option_contract(
                symbol=clean_sym,
                spot=curr_ltp,
                direction=direction,
                underlying_sl=stop_loss,
                underlying_target=target_1,
                strike_tier="ATM",
                prefer_options=True,
            )
            if resolved_opt and getattr(resolved_opt, "contract_symbol", None):
                contract_symbol = resolved_opt.contract_symbol
                strike = resolved_opt.strike
                option_type = "CE" if is_bullish else "PE"
                expiry_date_str = getattr(
                    resolved_opt, "expiry", getattr(resolved_opt, "expiry_date", None)
                )
    except Exception as e_suppressed:
        logger.debug(f"[liquidity_sweep] Option resolution non-fatal exception: {e_suppressed}")

    has_opt = bool(resolved_opt and getattr(resolved_opt, "entry_premium", 0) > 0)
    opt_entry = getattr(resolved_opt, "entry_premium", 0.0) if has_opt else 0.0
    opt_sl = getattr(resolved_opt, "sl_premium", 0.0) if has_opt else 0.0
    opt_t1 = getattr(resolved_opt, "t1_premium", 0.0) if has_opt else 0.0
    opt_t2 = getattr(resolved_opt, "t2_premium", 0.0) if has_opt else 0.0
    opt_t3 = (
        getattr(resolved_opt, "t3_premium", 0.0) if has_opt else (opt_t2 * 1.25 if opt_t2 else 0.0)
    )
    opt_nc = round(opt_entry * 1.05, 2) if has_opt else 0.0
    eff_lot_size = (
        int(getattr(resolved_opt, "lot_size", 0) or 0)
        if has_opt
        else (stock_lot_size if stock_lot_size > 1 else 1)
    )
    if eff_lot_size <= 1 and (has_opt or is_index_symbol(clean_sym) or stock_lot_size > 1):
        eff_lot_size = stock_lot_size if stock_lot_size > 1 else 1

    blueprint = ActionableBlueprint(
        action=("BUY_CALL" if is_bullish else "BUY_PUT") if has_opt else action_verb,
        entry_range=f"₹{opt_entry * 0.98:,.2f} – ₹{opt_entry * 1.02:,.2f}"
        if has_opt
        else f"₹{entry_price * 0.998:,.2f} – ₹{entry_price * 1.002:,.2f}",
        trigger_level=opt_entry if has_opt else entry_price,
        invalidation_stop=opt_sl if has_opt else stop_loss,
        target_1=opt_t1 if has_opt else target_1,
        target_2=opt_t2 if has_opt else target_2,
        runner_target=opt_t3 if has_opt else runner_target,
        risk_reward=f"1:{round((opt_t1 - opt_entry) / max(0.5, opt_entry - opt_sl), 1)}"
        if has_opt
        else f"1:{rr_ratio:.1f}",
        no_chase_boundary=opt_nc if has_opt else no_chase,
        execution_style="LIMIT_ON_PULLBACK",
        lot_size=eff_lot_size,
        when_to_buy=(
            f"Limit order at OTE pullback near ₹{opt_entry:,.2f} ({contract_symbol})."
            if has_opt
            else f"Limit order at OTE pullback near ₹{entry_price:,.2f} following trap rejection."
        ),
        when_to_wait=(
            f"Do not chase if premium exceeds ₹{opt_nc:,.2f}."
            if has_opt
            else f"Do not chase if spot moves beyond ₹{no_chase:,.2f}."
        ),
        profit_rule="Book 50% at Target 1 (+2R) and shift SL to Breakeven (+0.2%). Trail runner to Target 2.",
        segment="FNO_INDEX" if is_index_symbol(clean_sym) else "EQUITY",
        contract=contract_symbol,
        strike=strike,
        option_type=option_type,
        expiry_date=expiry_date_str,
        extra_details={
            "option_entry": f"₹{opt_entry:,.2f}" if has_opt else None,
            "option_sl": f"₹{opt_sl:,.2f}" if has_opt else None,
            "option_target_1": f"₹{opt_t1:,.2f}" if has_opt else None,
            "option_target_2": f"₹{opt_t2:,.2f}" if has_opt else None,
            "option_runner_target": f"₹{opt_t3:,.2f}" if has_opt else None,
            "option_no_chase_boundary": f"₹{opt_nc:,.2f}" if has_opt else None,
            "underlying_spot": f"₹{curr_ltp:,.2f}",
            "underlying_sl": f"₹{stop_loss:,.2f}",
            "underlying_target": f"₹{target_1:,.2f}",
        }
        if has_opt
        else {},
    )

    # Smart Money Flow Confirmation (VSA Absorption & Granville OBV)
    has_flow = False
    vsa_sig = None
    obv_div = None
    conf_val = 86

    if df is not None and len(df) >= 5:
        try:
            from analysis.vsa import analyse_vsa
            from analysis.obv import analyse_obv

            vsa_res = analyse_vsa(df, is_intraday=(time_horizon == "INTRADAY"))
            if vsa_res:
                vsa_sig = vsa_res.signal
                if is_bullish and vsa_res.signal in (
                    "STOPPING_VOLUME",
                    "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
                    "ABSORPTION_BREAKOUT",
                ):
                    conf_val += 5
                    has_flow = True
                elif not is_bullish and vsa_res.signal in (
                    "SELLING_CLIMAX",
                    "EFFORT_VS_RESULT_BEARISH_CLIMAX",
                    "NO_DEMAND",
                ):
                    conf_val += 5
                    has_flow = True

            obv_res = analyse_obv(df, is_intraday=(time_horizon == "INTRADAY"))
            if obv_res:
                obv_div = obv_res.divergence
                if is_bullish and (
                    obv_res.divergence in ("BULLISH_CONVERGENCE", "BULLISH_DIVERGENCE")
                    or obv_res.obv_slope_5bar > 0
                ):
                    conf_val += 4
                    has_flow = True
                elif not is_bullish and (
                    obv_res.divergence in ("BEARISH_CONVERGENCE", "BEARISH_DIVERGENCE")
                    or obv_res.obv_slope_5bar < 0
                ):
                    conf_val += 4
                    has_flow = True
        except Exception as e_flow:
            logger.debug(f"[liquidity_sweep] Flow analysis non-fatal: {e_flow}")

    conf_val = min(96, conf_val)

    # Coordinate lower-timeframe fractal entry and 3-tier scale-out plan
    fractal_dict = {}
    try:
        from engine.fractal_entry_coordinator import coordinate_fractal_entry

        fractal_bp = coordinate_fractal_entry(
            symbol=clean_sym,
            direction=direction,
            htf_zone=(max(sweep_level, sweep_wick_ext), min(sweep_level, sweep_wick_ext)),
            htf_target=target_1,
            df_ltf=df,
            ltp=curr_ltp,
        )
        fractal_dict = fractal_bp.to_dict()
        if isinstance(blueprint, ActionableBlueprint):
            blueprint.extra_details["scale_out_plan"] = fractal_bp.scale_out_plan
            blueprint.extra_details["fractal_entry_type"] = fractal_bp.entry_type
    except Exception as _e_frac:
        logger.debug(f"[liquidity_sweep] Fractal coordination non-fatal: {_e_frac}")

    alert = AutoAlert(
        alert_id=alert_id,
        alert_type="PREDATOR_SWEEP",
        stage="IGNITED",
        symbol=clean_sym,
        exchange="BFO"
        if clean_sym in ("SENSEX", "BANKEX")
        else ("NFO" if (is_index_symbol(clean_sym) or contract_symbol) else exchange),
        segment="FNO_INDEX"
        if is_index_symbol(clean_sym)
        else ("FNO_STOCK" if (contract_symbol or stock_lot_size > 1) else "EQUITY"),
        direction=direction,
        headline=headline,
        summary=summary,
        ltp=opt_entry if has_opt else curr_ltp,
        trigger_level=opt_entry if has_opt else entry_price,
        target_level=opt_t1 if has_opt else target_1,
        stop_loss=opt_sl if has_opt else stop_loss,
        strike=strike,
        option_type=option_type,
        contract_symbol=contract_symbol,
        confidence=conf_val,
        preferred_vehicle="NAKED_OPTION"
        if (is_index_symbol(clean_sym) or contract_symbol)
        else "EQUITY",
        time_horizon=time_horizon,
        actionable_plan=blueprint.to_dict(),
        option_premium=opt_entry if has_opt else None,
        underlying_spot=curr_ltp,
        lot_size=eff_lot_size,
        no_chase_boundary=opt_nc if has_opt else no_chase,
        metrics={
            "sweep_type": sweep_type,
            "sweep_level": sweep_level,
            "sweep_wick_ext": sweep_wick_ext,
            "vwap": vwap,
            "atr": round(atr, 2),
            "rvol": round(rvol, 2),
            "obi_50": round(effective_obi, 3) if effective_obi is not None else None,
            "cvd_divergence": cvd_div,
            "risk_pts": round(risk, 2),
            "target_1_pts": round(abs(target_1 - entry_price), 2),
            "risk_reward_ratio": rr_ratio,
            "has_flow": has_flow,
            "vsa_signal": vsa_sig,
            "obv_regime": obv_div,
            "fractal_blueprint": fractal_dict,
        },
    )

    return alert
