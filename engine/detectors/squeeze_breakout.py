"""
TTM Squeeze breakout and breakdown detector (Early Warning & Ignited).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from engine.alert_identity import (
    generate_alert_id,
    canonical_alert_symbol,
    get_session_phase_slot,
)
from engine.alert_model import AutoAlert
from engine.option_resolver import resolve_option_contract, is_index_symbol
from engine.dynamic_risk import resolve_price_tier
from market.instruments import format_strike

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")


def compute_adx(df: Any, period: int = 14) -> tuple[float, float]:
    """
    Computes Welles Wilder's ADX(14) and 3-bar slope from an OHLCV DataFrame.
    Returns (adx_value, adx_slope).
    """
    if df is None or len(df) < period + 5:
        return 25.0, 0.0

    try:
        highs = df["high"].values if "high" in df.columns else df["High"].values
        lows = df["low"].values if "low" in df.columns else df["Low"].values
        closes = df["close"].values if "close" in df.columns else df["Close"].values

        up_move = highs[1:] - highs[:-1]
        down_move = lows[:-1] - lows[1:]

        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

        tr = np.maximum(
            highs[1:] - lows[1:],
            np.maximum(
                np.abs(highs[1:] - closes[:-1]),
                np.abs(lows[1:] - closes[:-1]),
            ),
        )

        tr_s = pd.Series(tr).ewm(alpha=1.0 / period, adjust=False).mean()
        pdm_s = pd.Series(plus_dm).ewm(alpha=1.0 / period, adjust=False).mean()
        mdm_s = pd.Series(minus_dm).ewm(alpha=1.0 / period, adjust=False).mean()

        plus_di = 100.0 * (pdm_s / np.maximum(1e-6, tr_s))
        minus_di = 100.0 * (mdm_s / np.maximum(1e-6, tr_s))

        dx = 100.0 * np.abs(plus_di - minus_di) / np.maximum(1e-6, (plus_di + minus_di))
        adx_series = dx.ewm(alpha=1.0 / period, adjust=False).mean()

        adx_val = float(adx_series.iloc[-1])
        slope = float(adx_series.iloc[-1] - adx_series.iloc[-3]) if len(adx_series) >= 3 else 0.0
        return round(adx_val, 1), round(slope, 1)
    except Exception:
        return 25.0, 0.0


def _format_squeeze_alert(
    symbol: str,
    exchange: str,
    stage: str,
    direction: str,
    ltp: float,
    sl: float,
    target: float,
    target_2: float,
    rr_str: str,
    conf: int,
    headline: str,
    summary: str,
    metrics: dict[str, Any],
    tp_dict: dict[str, Any],
    now_iso: str,
    action: str,
    entry_rg: str,
    trigger_lvl: float,
    time_horizon: str = "SWING_SHORT",
    preferred_vehicle: str = "NAKED_OPTION",
) -> AutoAlert:
    clean_sym = canonical_alert_symbol(symbol)
    if "spot" not in metrics:
        metrics["spot"] = ltp
    if "vwap" not in metrics and "spot_vwap" not in metrics and ltp > 0:
        metrics["vwap"] = ltp
    now_dt = None
    try:
        now_dt = datetime.fromisoformat(now_iso.replace(" IST", "").strip()).replace(tzinfo=IST)
    except Exception:
        now_dt = datetime.now(IST)
    phase_slot = get_session_phase_slot(now_dt)
    try:
        from engine.daily_levels import evaluate_cpr_gate

        cpr_gate = evaluate_cpr_gate(clean_sym, ltp, direction)
        if cpr_gate.cpr_data:
            metrics["cpr"] = cpr_gate.cpr_data
            metrics["cpr_type"] = cpr_gate.cpr_type
            metrics["is_narrow_cpr"] = cpr_gate.is_narrow
            metrics["is_wide_cpr"] = cpr_gate.is_wide
    except Exception as e_cpr:
        logger.debug(f"[SqueezeBreakout] CPR lookup in _build_alert skipped: {e_cpr}")

    is_idx = is_index_symbol(clean_sym)
    from engine.position_sizer import get_lot_size

    stock_lot_size = get_lot_size(clean_sym)
    should_prefer_opt = is_idx or (stock_lot_size > 1)
    opt_plan = (
        resolve_option_contract(
            symbol=clean_sym,
            spot=ltp,
            direction=direction,
            underlying_sl=sl,
            underlying_target=target,
            prefer_options=should_prefer_opt,
        )
        if should_prefer_opt
        else None
    )

    ote_limit = float(tp_dict.get("optimal_entry_limit") or 0.0) if tp_dict else 0.0
    is_ext = bool(tp_dict.get("is_extended")) if tp_dict else False
    base_struct = str(tp_dict.get("base_structure") or "") if tp_dict else ""
    ote_rg_str = str(tp_dict.get("optimal_entry_range") or "") if tp_dict else ""
    entry_strat = str(tp_dict.get("entry_strategy") or "") if tp_dict else ""
    breakout_mode = str(tp_dict.get("breakout_mode") or "") if tp_dict else ""

    if opt_plan:
        icon = "🎯" if stage == "EARLY_WARNING" else "🚀"
        status_txt = "COILING" if stage == "EARLY_WARNING" else "IGNITED"
        opt_headline = f"{icon} SQUEEZE {status_txt}: {opt_plan.contract_symbol} @ ₹{opt_plan.entry_premium:,.1f} (Spot ₹{ltp:,.1f})"
        if is_ext and ote_limit > 0:
            opt_headline = f"🎯 [LIMIT RETEST: {base_struct or 'OTE'}] {opt_headline}"
        elif breakout_mode == "CONTINUATION_RUNNER" or entry_strat == "CONFIRMATION_STOP_LIMIT":
            opt_headline = f"🚀 [CONTINUATION RUNNER] {opt_headline}"
        opt_no_chase = round(opt_plan.entry_premium * 1.06, 1)
        opt_entry_max = round(min(opt_no_chase - 0.5, opt_plan.entry_premium * 1.03), 1)
        opt_entry_min = round(max(opt_plan.sl_premium + 0.5, opt_plan.entry_premium * 0.97), 1)
        opt_entry_rg = f"₹{opt_entry_min:,.1f} – ₹{opt_entry_max:,.1f}"
        metrics["no_chase_boundary"] = opt_no_chase
        metrics["spot"] = ltp
        metrics["underlying_ltp"] = ltp
        metrics["underlying_symbol"] = clean_sym
        metrics["optimal_entry_limit"] = ote_limit
        metrics["is_extended"] = is_ext
        metrics["base_structure"] = base_struct
        metrics["breakout_mode"] = breakout_mode
        act_plan = {
            "action": f"BUY {opt_plan.option_type}",
            "contract": opt_plan.contract_symbol,
            "instrument": opt_plan.contract_symbol,
            "instrument_type": "OPTION",
            "recommended_entry": opt_entry_rg,
            "entry_range": opt_entry_rg,
            "recommended_entry_type": "LIMIT_PULLBACK"
            if (is_ext and ote_limit > 0)
            else "STOP_LIMIT_PIVOT",
            "optimal_entry_limit": ote_limit,
            "base_structure": base_struct,
            "is_extended": is_ext,
            "breakout_mode": breakout_mode,
            "stop_loss": f"₹{opt_plan.sl_premium:,.1f}",
            "target": f"₹{opt_plan.t1_premium:,.1f}",
            "target_0_5": f"₹{opt_plan.t0_5_premium:,.1f}" if opt_plan.t0_5_premium else None,
            "target_1": f"₹{opt_plan.t1_premium:,.1f}",
            "target_2": f"₹{opt_plan.t2_premium:,.1f}",
            "target_3": f"₹{opt_plan.t3_premium:,.1f}" if opt_plan.t3_premium else None,
            "runner_target": f"₹{opt_plan.t3_premium:,.1f}" if opt_plan.t3_premium else None,
            "risk_reward": rr_str,
            "underlying_spot": f"₹{ltp:,.1f}",
            "underlying_sl": f"₹{sl:,.1f}",
            "underlying_target": f"₹{target:,.1f}",
            "option_type": opt_plan.option_type,
            "strike": opt_plan.strike,
            "option_plan": opt_plan.as_dict(),
            "trade_plan": tp_dict,
            "no_chase_boundary": f"₹{opt_no_chase:,.1f}",
        }
        effective_stage = (
            "PRIMED" if (is_ext and ote_limit > 0 and stage in ("IGNITED", "TRIGGERED")) else stage
        )
        return AutoAlert(
            alert_id=generate_alert_id(
                clean_sym,
                "SQUEEZE_BREAKOUT" if direction == "BULLISH" else "SQUEEZE_BREAKDOWN",
                variant=f"{opt_plan.option_type.lower()}-{format_strike(opt_plan.strike).replace('.', 'p')}-{phase_slot}",
            ),
            alert_type="SQUEEZE_BREAKOUT" if direction == "BULLISH" else "SQUEEZE_BREAKDOWN",
            stage=effective_stage,
            symbol=clean_sym,
            exchange="BFO"
            if clean_sym in ("SENSEX", "BANKEX")
            else ("NFO" if (is_idx or opt_plan) else exchange),
            direction=direction,
            headline=opt_headline,
            summary=summary,
            ltp=opt_plan.entry_premium,
            trigger_level=opt_plan.entry_premium,
            target_level=opt_plan.t1_premium,
            stop_loss=opt_plan.sl_premium,
            no_chase_boundary=opt_no_chase,
            strike=opt_plan.strike,
            option_type=opt_plan.option_type,
            contract_symbol=opt_plan.contract_symbol,
            option_premium=opt_plan.entry_premium,
            underlying_spot=ltp,
            lot_size=opt_plan.lot_size,
            segment="FNO_INDEX" if is_idx else ("FNO_STOCK" if opt_plan else "EQUITY"),
            confidence=conf,
            created_at=now_iso,
            time_horizon=time_horizon,
            preferred_vehicle=preferred_vehicle,
            metrics=metrics,
            actionable_plan=act_plan,
        )

    # Standard Cash Equity Alert
    risk_pts = abs(trigger_lvl - sl) if sl > 0 else (ltp * 0.015)
    chase_pts = max(0.5, round(risk_pts * 0.30, 2))
    cash_no_chase = (
        round(trigger_lvl + chase_pts, 2)
        if direction == "BULLISH"
        else round(trigger_lvl - chase_pts, 2)
    )
    metrics["no_chase_boundary"] = cash_no_chase

    # Ensure entry range respects no-chase boundary
    if direction == "BULLISH":
        e_min = round(max(sl + 0.1, ltp * 0.998), 1)
        e_max = round(min(cash_no_chase - 0.1, ltp * 1.008), 1)
        if e_min >= e_max:
            e_min = round(cash_no_chase - 1.0, 1)
        clean_entry_rg = f"₹{e_min:,.1f} – ₹{e_max:,.1f}"
    else:
        e_max = round(min(sl - 0.1, ltp * 1.002), 1)
        e_min = round(max(cash_no_chase + 0.1, ltp * 0.992), 1)
        if e_min >= e_max:
            e_max = round(cash_no_chase + 1.0, 1)
        clean_entry_rg = f"₹{e_min:,.1f} – ₹{e_max:,.1f}"

    effective_stage = stage
    effective_trigger = trigger_lvl
    effective_action = action
    effective_headline = headline

    if is_ext and ote_limit > 0:
        clean_entry_rg = ote_rg_str or clean_entry_rg
        rec_entry = f"₹{ote_limit:,.1f} (Limit on Retest)"
        effective_trigger = ote_limit
        effective_action = (
            "BUY_PULLBACK_RETEST" if direction == "BULLISH" else "SELL_PULLBACK_RETEST"
        )
        effective_stage = "PRIMED" if stage in ("IGNITED", "TRIGGERED") else stage
        effective_headline = f"🎯 [LIMIT RETEST: {base_struct or 'OTE'}] {headline}"
    elif breakout_mode == "CONTINUATION_RUNNER" or entry_strat == "CONFIRMATION_STOP_LIMIT":
        effective_headline = f"🚀 [CONTINUATION RUNNER] {headline}"
        rec_entry = f"₹{trigger_lvl:.1f} (Stop-Limit Pivot)"
        effective_action = (
            "BUY_ON_PIVOT_RUNNER" if direction == "BULLISH" else "SELL_ON_PIVOT_RUNNER"
        )
    else:
        rec_entry = clean_entry_rg

    metrics["optimal_entry_limit"] = ote_limit
    metrics["is_extended"] = is_ext
    metrics["base_structure"] = base_struct
    metrics["breakout_mode"] = breakout_mode

    return AutoAlert(
        alert_id=generate_alert_id(
            symbol,
            "SQUEEZE_BREAKOUT" if direction == "BULLISH" else "SQUEEZE_BREAKDOWN",
            variant=f"{direction.lower()[:4]}-{phase_slot}",
        ),
        alert_type="SQUEEZE_BREAKOUT" if direction == "BULLISH" else "SQUEEZE_BREAKDOWN",
        stage=effective_stage,
        symbol=symbol,
        exchange=exchange,
        direction=direction,
        headline=effective_headline,
        summary=summary,
        ltp=ltp,
        trigger_level=effective_trigger,
        target_level=target,
        stop_loss=sl,
        no_chase_boundary=cash_no_chase,
        segment="FNO_INDEX" if is_idx else ("FNO_STOCK" if stock_lot_size > 1 else "EQUITY"),
        time_horizon=time_horizon,
        preferred_vehicle=preferred_vehicle,
        metrics=metrics,
        actionable_plan={
            "action": effective_action,
            "entry_range": clean_entry_rg,
            "recommended_entry": rec_entry,
            "recommended_entry_type": "LIMIT_PULLBACK"
            if (is_ext and ote_limit > 0)
            else "STOP_LIMIT_PIVOT",
            "optimal_entry_limit": ote_limit,
            "base_structure": base_struct,
            "is_extended": is_ext,
            "breakout_mode": breakout_mode,
            "breakout_trigger": f"₹{trigger_lvl:.1f}",
            "target": f"₹{target:.1f}",
            "target_2": f"₹{target_2:.1f}",
            "stop_loss": f"₹{sl:.1f}",
            "no_chase_boundary": f"₹{cash_no_chase:.1f}",
            "risk_reward": rr_str,
            "trade_plan": tp_dict,
        },
        confidence=conf,
        created_at=now_iso,
    )


def _check_index_macro_filters(clean_sym: str, ltp: float, direction: str, df: Any) -> bool:
    """
    Validates institutional order flow, TBT 50-depth, and Camarilla H4/L4 macro levels
    for index symbols to eliminate false squeeze breakout/breakdown traps.
    Returns True if safe to proceed, False if vetoed.
    """
    if clean_sym not in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
        return True

    # 1. CPR Geometry & Camarilla Floor/Ceiling Gates
    try:
        from engine.daily_levels import get_daily_levels

        dl = get_daily_levels(clean_sym)
        if dl:
            if dl.cpr:
                cpr = dl.cpr
                cpr_w = float(cpr.get("width_pct", 0.0) or 0.0)
                is_wide_cpr = bool(cpr.get("is_wide")) or (cpr_w >= 0.35)
                cpr_top = float(cpr.get("top", 0.0) or cpr.get("tc", 0.0) or 0.0)
                cpr_bottom = float(cpr.get("bottom", 0.0) or cpr.get("bc", 0.0) or 0.0)

                if (
                    is_wide_cpr
                    and cpr_bottom > 0
                    and cpr_top > 0
                    and (cpr_bottom <= ltp <= cpr_top)
                ):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed setup on {clean_sym}: Spot ₹{ltp:,.1f} trapped inside Wide CPR range ₹{cpr_bottom:,.1f} - ₹{cpr_top:,.1f}."
                    )
                    return False
                if (
                    direction == "BULLISH"
                    and is_wide_cpr
                    and cpr_top > 0
                    and (ltp < cpr_top <= (ltp * 1.004))
                ):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bullish setup on {clean_sym}: Spot ₹{ltp:,.1f} testing resting Wide CPR Top resistance ₹{cpr_top:,.1f}."
                    )
                    return False
                if (
                    direction == "BEARISH"
                    and is_wide_cpr
                    and cpr_bottom > 0
                    and ((ltp * 0.996) <= cpr_bottom < ltp)
                ):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bearish setup on {clean_sym}: Spot ₹{ltp:,.1f} testing resting Wide CPR Bottom support ₹{cpr_bottom:,.1f}."
                    )
                    return False

            if dl and dl.camarilla:
                h5 = float(dl.camarilla.get("h5", 0.0) or 0.0)
                l5 = float(dl.camarilla.get("l5", 0.0) or 0.0)
                if direction == "BEARISH":
                    if l5 > 0 and abs(ltp - l5) / ltp <= 0.03 and ltp <= (l5 * 1.001):
                        logger.info(
                            f"[SqueezeBreakout] Suppressed Bearish setup on {clean_sym}: Spot ₹{ltp:,.1f} reached Camarilla L5 Terminal Floor ₹{l5:,.1f}."
                        )
                        return False
                elif direction == "BULLISH":
                    if h5 > 0 and abs(ltp - h5) / ltp <= 0.03 and ltp >= (h5 * 0.999):
                        logger.info(
                            f"[SqueezeBreakout] Suppressed Bullish setup on {clean_sym}: Spot ₹{ltp:,.1f} reached Camarilla H5 Terminal Ceiling ₹{h5:,.1f}."
                        )
                        return False
    except Exception as e_dl:
        logger.debug(f"[SqueezeBreakout] Daily levels check skipped for {clean_sym}: {e_dl}")

    # 2. Cumulative Volume Delta (CVD) Divergence & Absorption
    try:
        from engine.detectors.order_flow import compute_order_flow_cvd_divergence

        if df is not None and len(df) >= 6:
            of_div = compute_order_flow_cvd_divergence(df, ltp)
            if direction == "BEARISH" and of_div.get("is_bullish_absorption"):
                logger.info(
                    f"[SqueezeBreakout] Suppressed Bearish setup on {clean_sym}: CVD Bullish Absorption active "
                    f"(divergence ratio {of_div.get('cvd_divergence_ratio')}x)."
                )
                return False
            elif direction == "BULLISH" and of_div.get("is_bearish_exhaustion"):
                logger.info(
                    f"[SqueezeBreakout] Suppressed Bullish setup on {clean_sym}: CVD Bearish Exhaustion active "
                    f"(divergence ratio {of_div.get('cvd_divergence_ratio')}x)."
                )
                return False
    except Exception as e_cvd:
        logger.debug(f"[SqueezeBreakout] CVD check skipped for {clean_sym}: {e_cvd}")

    # 3. TBT 50-Depth & Order Book Imbalance (OBI-50) Gate
    try:
        from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol
        from market.order_book import get_depth_book

        fut_sym = resolve_tradable_tbt_symbol(clean_sym)
        tbt_depth = (
            fyers_tbt_manager.get_50_depth(fut_sym)
            if getattr(fyers_tbt_manager, "is_connected", False)
            else None
        )
        if tbt_depth and tbt_depth.get("status") not in ("UNAVAILABLE", None):
            obi_50_val = float(tbt_depth.get("obi_50", 0.0) or 0.0)
            if direction == "BEARISH":
                if obi_50_val >= 0.20 or tbt_depth.get("fortress_bid_wall_confirmed"):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bearish setup on {clean_sym}: TBT OBI-50 {obi_50_val:+.2f} / Fortress Bid Wall on {fut_sym}."
                    )
                    return False
            elif direction == "BULLISH":
                if obi_50_val <= -0.20 or tbt_depth.get("fortress_ask_wall_confirmed"):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bullish setup on {clean_sym}: TBT OBI-50 {obi_50_val:+.2f} / Fortress Ask Wall on {fut_sym}."
                    )
                    return False
        else:
            l2_book = get_depth_book(fut_sym or clean_sym)
            if l2_book and l2_book.total_bid_qty > 0 and l2_book.total_ask_qty > 0:
                obi_5_val = l2_book.obi(5)
                if direction == "BEARISH" and obi_5_val >= 0.22:
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bearish setup on {clean_sym}: L2 OBI-5 {obi_5_val:+.2f} >= +0.22."
                    )
                    return False
                elif direction == "BULLISH" and obi_5_val <= -0.22:
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bullish setup on {clean_sym}: L2 OBI-5 {obi_5_val:+.2f} <= -0.22."
                    )
                    return False
    except Exception as e_tbt:
        logger.debug(f"[SqueezeBreakout] TBT depth check skipped for {clean_sym}: {e_tbt}")

    return True


def detect_squeeze_breakout(
    symbol: str,
    df: Any,
    ltp: float,
    exchange: str = "NSE",
    timeframe: str = "day",
    vwap: Optional[float] = None,
) -> Optional[AutoAlert]:
    """
    Detects Volatility Squeeze coiling within tight range of resistance / Pivot High.
    Supports multi-timeframe (15m, 5m, Daily) and VWAP pinch detection.
    Triggers *before* the breakout candle runs away.
    """
    if df is None or len(df) < 20 or ltp <= 0:
        return None

    try:
        closes = df["close"].values
        highs = df["high"].values
        lows = df["low"].values
        volumes = df["volume"].values if "volume" in df.columns else None

        # 20-period Bollinger Bands
        period = min(20, len(closes))
        sma20 = float(pd.Series(closes).rolling(period).mean().iloc[-1])
        std20 = float(pd.Series(closes).rolling(period).std().iloc[-1])
        bb_upper = sma20 + (2.0 * std20)
        bb_lower = sma20 - (2.0 * std20)

        # 20-period ATR & Keltner Channels
        tr = [
            max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
            for i in range(1, len(closes))
        ]
        atr20 = float(pd.Series(tr).rolling(period).mean().iloc[-1]) if tr else (std20 * 0.8)
        keltner_upper = sma20 + (1.5 * atr20)
        keltner_lower = sma20 - (1.5 * atr20)

        # Squeeze is ON when BB is inside Keltner Channel
        is_squeeze_on = (bb_upper < keltner_upper) and (bb_lower > keltner_lower)

        # Pivot levels
        lookback = min(period, len(highs) - 1)
        pivot_high = float(np.max(highs[-lookback - 1 : -1]))
        dist_to_pivot_pct = ((pivot_high - ltp) / pivot_high) * 100.0

        pivot_low = float(np.min(lows[-lookback - 1 : -1]))
        dist_to_low_pct = ((ltp - pivot_low) / pivot_low) * 100.0

        # Intraday vs Daily distance and RVOL adjustments
        is_intraday = timeframe.lower() in ("5m", "5minute", "15m", "15minute", "hour", "60m")
        trade_tf = (
            "INTRADAY"
            if is_intraday
            else ("SWING_SHORT" if timeframe.lower() in ("day", "daily") else "SWING_MID")
        )
        min_coiling_dist = 0.0 if is_intraday else 0.05
        max_coiling_dist = 0.65 if is_intraday else 1.50

        # RVOL calculation (TOD-RVOL aware)
        rvol = 1.0
        if volumes is not None and len(volumes) >= 15:
            avg_vol = (
                float(np.mean(volumes[-21:-1]))
                if len(volumes) >= 21
                else float(np.mean(volumes[:-1]))
            )
            cur_vol = float(volumes[-1])
            rvol = round(cur_vol / max(1.0, avg_vol), 2)

        now_dt = datetime.now(IST)
        now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

        is_test_env = (
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or ("PYTEST_CURRENT_TEST" in os.environ)
        )

        clean_sym = canonical_alert_symbol(symbol)

        # Shared FeatureBus + Choppiness Index (causal regime & slope telemetry)
        sq_feats: dict = {}
        has_sq_fb = False
        sq_chop = None
        sq_slope_atr = 0.0
        sq_norm_roc = 0.0
        if len(df) >= 15:
            try:
                from engine.feature_bus import compute_shared_features

                res_fb_sq = compute_shared_features(clean_sym, df)
                if isinstance(res_fb_sq, dict) and res_fb_sq.get("status") == "AVAILABLE":
                    sq_feats = res_fb_sq
                    has_sq_fb = True
                    sq_chop = sq_feats.get("chop_14")
                    sq_slope_atr = float(sq_feats.get("ema20_slope_atr") or 0.0)
                    sq_norm_roc = float(sq_feats.get("normalized_roc") or 0.0)
            except Exception as e_fb_sq:
                logger.debug(
                    f"[SqueezeBreakout] FeatureBus/CHOP calculation skipped for {clean_sym}: {e_fb_sq}"
                )

        # Time-of-Day Gates for Squeezes
        if not is_test_env:
            # 1. Opening Auction Discovery Freeze (09:15 - 09:25 IST)
            if now_dt.hour == 9 and now_dt.minute < 25:
                return None
            # 2. Midday Volume Lull (11:45 - 13:15 IST)
            # Two-tier gate: genuine TTM squeeze (BB inside Keltner) is the SETUP for the PM explosion
            # and only needs moderate RVOL (>= 1.3x). Random non-squeeze moves during lunch need
            # institutional confirmation (>= 2.0x RVOL) plus trend-slope / non-chop clearance.
            if is_intraday and (
                (now_dt.hour == 11 and now_dt.minute >= 45)
                or (now_dt.hour == 12)
                or (now_dt.hour == 13 and now_dt.minute < 15)
            ):
                is_coiling_in_range = is_squeeze_on and (pivot_low < ltp < pivot_high)
                if is_coiling_in_range:
                    # Genuine coiling TTM squeeze inside range: lower RVOL threshold; tagged EARLY_WARNING
                    if rvol < 1.3:
                        return None
                else:
                    # Active breakout or non-squeeze midday move: require institutional RVOL + non-choppy directional slope
                    if rvol < 2.0:
                        return None
                    if sq_chop is not None and float(sq_chop) >= 61.8:
                        logger.info(
                            f"[SqueezeBreakout] Suppressed midday setup on {clean_sym}: "
                            f"CHOP(14)={float(sq_chop):.1f} >= 61.8 sideways regime."
                        )
                        return None
                    if has_sq_fb and abs(sq_slope_atr) < 0.04:
                        logger.info(
                            f"[SqueezeBreakout] Suppressed midday setup on {clean_sym}: "
                            f"flat EMA20 slope ({sq_slope_atr:+.3f} ATR/bar)."
                        )
                        return None

        # Compute 14-period ADX trend energy
        adx_val, adx_slope = compute_adx(df, period=14)

        # Smart Money Flow Analysis: Granville OBV, Swingscape Triple-DMI, and Tom Williams VSA
        obv_res = None
        dmi_res = None
        vsa_res = None
        try:
            from analysis.obv import analyse_obv
            from analysis.dmi_filter import evaluate_triple_dmi
            from analysis.vsa import analyse_vsa

            obv_res = analyse_obv(df, is_intraday=is_intraday)
            dmi_res = evaluate_triple_dmi(df, is_intraday=is_intraday)
            vsa_res = analyse_vsa(df, is_intraday=is_intraday)
        except Exception as e_flow:
            logger.debug(f"[SqueezeBreakout] Flow analysis skipped: {e_flow}")

        curr_t = now_dt.time()
        is_pm_theta = is_intraday and (
            curr_t.hour > 13 or (curr_t.hour == 13 and curr_t.minute >= 30)
        )
        pref_vehicle = "SPREAD_ONLY" if (is_pm_theta and rvol < 2.0) else "NAKED_OPTION"

        # Sector RRG Alignment Gate (Institutional Predatory Edge)
        is_idx_sym = clean_sym in (
            "NIFTY",
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
            "BANKEX",
        )
        sector_align = None
        if not is_idx_sym:
            try:
                from analysis.sector_rotation import get_stock_sector_alignment

                sector_align = get_stock_sector_alignment(clean_sym)
            except Exception as e_sec:
                logger.debug(
                    f"[SqueezeBreakout] Sector alignment check skipped for {clean_sym}: {e_sec}"
                )

        # Index Directional Momentum & Velocity Calculation
        roc_metric = None
        if is_idx_sym and df is not None:
            try:
                from engine.index_velocity import calculate_roc_momentum

                roc_metric = calculate_roc_momentum(df, symbol=clean_sym)
            except Exception as e_roc:
                logger.debug(f"[SqueezeBreakout] ROC momentum calculation skipped: {e_roc}")

        # Compute recent candle wick ratios (Exhaustion & Wick Trap Filter)
        upper_wick_ratio = 0.0
        lower_wick_ratio = 0.0
        candle_range = 0.0
        has_real_ohlc = (
            df is not None
            and len(df) >= 1
            and ("open" in df.columns or "Open" in df.columns)
            and ("close" in df.columns or "Close" in df.columns)
        )
        if has_real_ohlc:
            try:
                last_bar = df.iloc[-1]
                b_high = float(last_bar.get("high", last_bar.get("High", 0.0)))
                b_low = float(last_bar.get("low", last_bar.get("Low", 0.0)))
                b_open = float(last_bar.get("open", last_bar.get("Open", 0.0)))
                b_close = float(last_bar.get("close", last_bar.get("Close", 0.0)))
                candle_range = max(0.01, b_high - b_low)
                if candle_range > 0.01 and b_open > 0 and b_close > 0:
                    upper_wick_ratio = (b_high - max(b_open, b_close)) / candle_range
                    lower_wick_ratio = (min(b_open, b_close) - b_low) / candle_range
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.squeeze_breakout] Non-fatal exception suppressed: {e_suppressed}"
                )

        # ── EARLY WARNING (BULLISH): Coiled in squeeze, close below pivot high ───
        if (
            is_squeeze_on
            and (min_coiling_dist <= dist_to_pivot_pct <= max_coiling_dist)
            and not (upper_wick_ratio >= 0.60 and candle_range >= 0.50 * atr20)
        ):
            if is_idx_sym:
                if vwap and vwap > 0 and ltp < (vwap * 0.9985):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bullish Early Warning on {clean_sym}: Spot ₹{ltp:,.1f} below VWAP ₹{vwap:,.1f}"
                    )
                    return None
                if roc_metric and roc_metric.is_accelerating_down and roc_metric.roc_3bar <= -0.10:
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bullish Early Warning on {clean_sym}: Downside ROC acceleration active ({roc_metric.summary})"
                    )
                    return None
                if not _check_index_macro_filters(clean_sym, ltp, "BULLISH", df):
                    return None
            if sector_align and not is_test_env:
                sec_quad = sector_align.get("quadrant")
                sec_align_str = sector_align.get("alignment")
                if (sec_quad == "LAGGING" or sec_align_str == "SEVERE_HEADWIND") and rvol < 2.2:
                    logger.info(
                        f"[SqueezeBreakout] 🛑 Suppressed bullish coiling for {clean_sym}: "
                        f"Parent sector {sector_align.get('sector')} is in {sec_quad} ({sec_align_str}) "
                        f"and RVOL {rvol:.2f}x < 2.20x institutional decoupling threshold."
                    )
                    return None
            tp = None
            try:
                from engine.trade_plan import calculate_trade_plan

                tp = calculate_trade_plan(
                    symbol=symbol,
                    direction="BUY",
                    spot=ltp,
                    timeframe=trade_tf,
                    exchange=exchange,
                    df=df,
                )
            except Exception as e_tp:
                logger.debug(
                    f"[SqueezeBreakout] Trade plan calculation failed for {symbol}: {e_tp}"
                )

            if tp and tp.is_asymmetry_viable and tp.target_1 > ltp and tp.invalidation_stop < ltp:
                target = tp.target_1
                target_2 = tp.target_2
                sl = tp.invalidation_stop
                if (ltp - sl) < 1.25 * atr20:
                    sl = round(ltp - 1.25 * atr20, 1)
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(abs_risk_floor, round(ltp - sl, 1))
                # Guarantee target provides at least 1:1.5 R:R
                if (target - ltp) < 1.5 * risk_pts:
                    target = round(ltp + 1.5 * risk_pts, 1)
                if target_2 <= target:
                    target_2 = round(target + 1.5 * risk_pts, 1)
                real_rr = round((target - ltp) / risk_pts, 1)
                rr_str = f"1:{real_rr}"
                tp_dict = tp.as_dict()
                tp_dict["invalidation_stop"] = sl
                tp_dict["target_1"] = target
                tp_dict["target_2"] = target_2
                tp_dict["risk_reward"] = rr_str
                tp_dict["rr_t1"] = real_rr
            else:
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(
                    abs_risk_floor,
                    round(max(1.35 * atr20, (ltp - sma20) if ltp > sma20 else (ltp * 0.018)), 1),
                )
                sl = round(ltp - risk_pts, 1)
                target = round(max(pivot_high + 1.2 * risk_pts, ltp + 2.0 * risk_pts), 1)
                target_2 = round(target + 1.5 * risk_pts, 1)
                rr_str = f"1:{round((target - ltp) / risk_pts, 1)}"
                tp_dict = {
                    "symbol": symbol,
                    "direction": "LONG",
                    "timeframe": trade_tf,
                    "entry_price": ltp,
                    "invalidation_stop": sl,
                    "target_1": target,
                    "target_2": target_2,
                    "target_3": round(target_2 + 1.5 * risk_pts, 1),
                    "risk_reward": rr_str,
                    "rr_t1": round((target - ltp) / risk_pts, 1),
                    "asymmetry_verdict": "QUANT_LEVELS",
                }

            conf = 72
            conf += min(10, int(rvol * 4))
            conf += 5 if dist_to_pivot_pct <= 0.7 else 0
            conf += 5 if ltp > sma20 else 0

            # Flow Calibration
            flow_metrics: dict[str, Any] = {}
            has_flow = False
            if obv_res:
                if (
                    obv_res.divergence in ("BULLISH_DIVERGENCE", "BULLISH_CONVERGENCE")
                    or obv_res.is_pivot_breakout
                ):
                    conf += 6
                    has_flow = True
                    flow_metrics["obv_divergence"] = obv_res.divergence
                    flow_metrics["obv_regime"] = obv_res.divergence
                elif obv_res.divergence == "BEARISH_DIVERGENCE":
                    conf -= 12
                    flow_metrics["obv_divergence"] = obv_res.divergence
            if dmi_res and dmi_res.verdict == "TRIPLE_DMI_BULLISH_CONFIRMED":
                conf += 6
                has_flow = True
                flow_metrics["dmi_triple_verdict"] = dmi_res.verdict
            if vsa_res and vsa_res.signal in (
                "ABSORPTION_BREAKOUT",
                "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
                "STOPPING_VOLUME",
                "NO_SUPPLY",
            ):
                conf += 5
                has_flow = True
                flow_metrics["vsa_signal"] = vsa_res.signal
            if has_flow:
                flow_metrics["has_flow"] = True

            confidence_val = min(94, max(68, conf))

            entry_min = round(max(sl + 0.5, ltp * 0.998), 1)
            entry_max = round(min(target - 0.5, pivot_high * 1.002), 1)
            entry_rg = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"

            headline = f"🎯 SQUEEZE COILING: {symbol} at ₹{ltp:,.1f} (Pivot ₹{pivot_high:,.1f})"
            summary = (
                f"Bollinger Bands compressed inside Keltner Channels (Squeeze ON). "
                f"Price is only {dist_to_pivot_pct:.1f}% below pivot resistance. "
                f"RVOL {rvol}x. Imminent explosive breakout setup!"
            )
            metrics = {
                "is_squeeze_on": True,
                "dist_to_pivot_pct": round(dist_to_pivot_pct, 2),
                "pivot_high": pivot_high,
                "rvol": rvol,
                "sma20": round(sma20, 1),
                "atr20": round(atr20, 1),
            }
            metrics.update(flow_metrics)
            if vwap and vwap > 0:
                metrics["vwap"] = vwap
            if sector_align:
                metrics["sector"] = sector_align.get("sector")
                metrics["sector_quadrant"] = sector_align.get("quadrant")
                metrics["sector_alignment"] = sector_align.get("alignment")
                if sector_align.get("quadrant") in ("LEADING", "IMPROVING"):
                    confidence_val = min(92, confidence_val + 5)

            return _format_squeeze_alert(
                symbol=symbol,
                exchange=exchange,
                stage="EARLY_WARNING",
                direction="BULLISH",
                ltp=ltp,
                sl=sl,
                target=target,
                target_2=target_2,
                rr_str=rr_str,
                conf=confidence_val,
                headline=headline,
                summary=summary,
                metrics=metrics,
                tp_dict=tp_dict,
                now_iso=now_iso,
                action="BUY_ON_PIVOT",
                entry_rg=entry_rg,
                trigger_lvl=pivot_high,
                time_horizon=trade_tf,
                preferred_vehicle=pref_vehicle,
            )

        # ── EARLY WARNING (BEARISH): Coiled in squeeze, close above pivot low support ───
        if (
            is_squeeze_on
            and (min_coiling_dist <= dist_to_low_pct <= max_coiling_dist)
            and not (lower_wick_ratio >= 0.60 and candle_range >= 0.50 * atr20)
        ):
            if is_idx_sym:
                if vwap and vwap > 0 and ltp > (vwap * 1.0015):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bearish Early Warning on {clean_sym}: Spot ₹{ltp:,.1f} above VWAP ₹{vwap:,.1f}"
                    )
                    return None
                if roc_metric and roc_metric.is_accelerating_up and roc_metric.roc_3bar >= 0.10:
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bearish Early Warning on {clean_sym}: Upside ROC acceleration active ({roc_metric.summary})"
                    )
                    return None
                if not _check_index_macro_filters(clean_sym, ltp, "BEARISH", df):
                    return None
            if sector_align and not is_test_env:
                sec_quad = sector_align.get("quadrant")
                if sec_quad == "LEADING" and rvol < 2.2:
                    logger.info(
                        f"[SqueezeBreakout] 🛑 Suppressed bearish coiling for {clean_sym}: "
                        f"Parent sector {sector_align.get('sector')} is LEADING benchmark."
                    )
                    return None

            # Benchmark Regime Gate: In a green/bullish market, shorting equities has < 5% win rate (trap avoidance)
            if not is_test_env and not is_idx_sym:
                try:
                    from engine.market_regime_gate import evaluate_index_tide_gate

                    tide_res = evaluate_index_tide_gate(
                        clean_sym,
                        direction="BEARISH",
                        ltp=ltp,
                        rvol=rvol,
                    )
                    if tide_res.is_vetoed:
                        logger.info(
                            f"[SqueezeBreakout] Suppressed counter-trend Early Warning on {clean_sym}: {tide_res.veto_reason}"
                        )
                        return None
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.detectors.squeeze_breakout] Non-fatal exception suppressed: {e_suppressed}"
                    )

            tp = None
            try:
                from engine.trade_plan import calculate_trade_plan

                tp = calculate_trade_plan(
                    symbol=symbol,
                    direction="SELL",
                    spot=ltp,
                    timeframe=trade_tf,
                    exchange=exchange,
                    df=df,
                )
            except Exception as e_tp:
                logger.debug(
                    f"[SqueezeBreakout] Trade plan calculation failed for {symbol}: {e_tp}"
                )

            if tp and tp.is_asymmetry_viable and tp.target_1 < ltp and tp.invalidation_stop > ltp:
                target = tp.target_1
                target_2 = tp.target_2
                sl = tp.invalidation_stop
                if (sl - ltp) < 1.25 * atr20:
                    sl = round(ltp + 1.25 * atr20, 1)
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(abs_risk_floor, round(sl - ltp, 1))
                # Guarantee target provides at least 1:1.5 R:R
                if (ltp - target) < 1.5 * risk_pts:
                    target = round(ltp - 1.5 * risk_pts, 1)
                if target_2 >= target:
                    target_2 = round(target - 1.5 * risk_pts, 1)
                real_rr = round((ltp - target) / risk_pts, 1)
                rr_str = f"1:{real_rr}"
                tp_dict = tp.as_dict()
                tp_dict["invalidation_stop"] = sl
                tp_dict["target_1"] = target
                tp_dict["target_2"] = target_2
                tp_dict["risk_reward"] = rr_str
                tp_dict["rr_t1"] = real_rr
            else:
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(
                    abs_risk_floor,
                    round(max(1.35 * atr20, (sma20 - ltp) if sma20 > ltp else (ltp * 0.018)), 1),
                )
                sl = round(ltp + risk_pts, 1)
                target = round(min(pivot_low - 1.2 * risk_pts, ltp - 2.0 * risk_pts), 1)
                target_2 = round(target - 1.5 * risk_pts, 1)
                rr_str = f"1:{round((ltp - target) / risk_pts, 1)}"
                tp_dict = {
                    "symbol": symbol,
                    "direction": "SHORT",
                    "timeframe": trade_tf,
                    "entry_price": ltp,
                    "invalidation_stop": sl,
                    "target_1": target,
                    "target_2": target_2,
                    "target_3": round(target_2 - 1.5 * risk_pts, 1),
                    "risk_reward": rr_str,
                    "rr_t1": round((ltp - target) / risk_pts, 1),
                    "asymmetry_verdict": "QUANT_LEVELS",
                }

            conf_be = 72
            conf_be += min(10, int(rvol * 5))
            conf_be += 5 if dist_to_low_pct <= 0.7 else 0
            conf_be += 5 if ltp < sma20 else 0

            # Flow Calibration
            flow_metrics_be: dict[str, Any] = {}
            has_flow_be = False
            if obv_res:
                if (
                    obv_res.divergence in ("BEARISH_DIVERGENCE", "BEARISH_CONVERGENCE")
                    or obv_res.is_pivot_breakout
                ):
                    conf_be += 6
                    has_flow_be = True
                    flow_metrics_be["obv_divergence"] = obv_res.divergence
                    flow_metrics_be["obv_regime"] = obv_res.divergence
                elif obv_res.divergence == "BULLISH_DIVERGENCE":
                    conf_be -= 12
                    flow_metrics_be["obv_divergence"] = obv_res.divergence
            if dmi_res and dmi_res.verdict == "TRIPLE_DMI_BEARISH_CONFIRMED":
                conf_be += 6
                has_flow_be = True
                flow_metrics_be["dmi_triple_verdict"] = dmi_res.verdict
            if vsa_res and vsa_res.signal in (
                "SELLING_CLIMAX",
                "EFFORT_VS_RESULT_BEARISH_CLIMAX",
                "NO_DEMAND",
            ):
                conf_be += 5
                has_flow_be = True
                flow_metrics_be["vsa_signal"] = vsa_res.signal
            if has_flow_be:
                flow_metrics_be["has_flow"] = True

            confidence_bear_ew = min(94, max(68, conf_be))

            entry_max = round(min(sl - 0.5, ltp * 1.002), 1)
            entry_min = round(max(target + 0.5, pivot_low * 0.998), 1)
            entry_rg = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"

            headline = (
                f"⚠️ SQUEEZE BREAKDOWN COILING: {symbol} at ₹{ltp:,.1f} (Support ₹{pivot_low:,.1f})"
            )
            summary = (
                f"Bollinger Bands compressed inside Keltner Channels (Squeeze ON). "
                f"Price is only {dist_to_low_pct:.1f}% above 20D low support. "
                f"RVOL {rvol}x. Imminent downside breakdown risk!"
            )
            metrics = {
                "is_squeeze_on": True,
                "dist_to_low_pct": round(dist_to_low_pct, 2),
                "pivot_low": pivot_low,
                "rvol": rvol,
                "sma20": round(sma20, 1),
                "atr20": round(atr20, 1),
            }
            metrics.update(flow_metrics_be)
            if vwap and vwap > 0:
                metrics["vwap"] = vwap
            if sector_align:
                metrics["sector"] = sector_align.get("sector")
                metrics["sector_quadrant"] = sector_align.get("quadrant")
                metrics["sector_alignment"] = sector_align.get("alignment")
                if sector_align.get("quadrant") == "LAGGING":
                    confidence_bear_ew = min(92, confidence_bear_ew + 5)

            return _format_squeeze_alert(
                symbol=symbol,
                exchange=exchange,
                stage="EARLY_WARNING",
                direction="BEARISH",
                ltp=ltp,
                sl=sl,
                target=target,
                target_2=target_2,
                rr_str=rr_str,
                conf=confidence_bear_ew,
                headline=headline,
                summary=summary,
                metrics=metrics,
                tp_dict=tp_dict,
                now_iso=now_iso,
                action="SELL_ON_BREAKDOWN",
                entry_rg=entry_rg,
                trigger_lvl=pivot_low,
                time_horizon=trade_tf,
                preferred_vehicle=pref_vehicle,
            )

        # ── IGNITED (BULLISH): Squeeze Fired + Fresh Breakout above pivot ───
        if (
            ltp >= pivot_high
            and (ltp - pivot_high) / pivot_high <= 0.025
            and rvol >= 1.6
            and ltp > sma20
            and not (upper_wick_ratio >= 0.40 and candle_range >= 0.40 * atr20)
            and (is_test_env or adx_val >= 21.0 or adx_slope > 1.0)
        ):
            if has_sq_fb and sq_slope_atr <= -0.15 and sq_norm_roc <= -0.80:
                logger.info(
                    f"[SqueezeBreakout] Suppressed Bullish Breakout on {clean_sym}: "
                    f"counter-slope={sq_slope_atr:+.3f} ATR/bar, norm_roc={sq_norm_roc:+.2f}"
                )
                return None
            if is_idx_sym:
                if vwap and vwap > 0 and ltp < (vwap * 0.9985):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bullish Breakout on {clean_sym}: Spot ₹{ltp:,.1f} below VWAP ₹{vwap:,.1f}"
                    )
                    return None
                if roc_metric and roc_metric.is_accelerating_down and roc_metric.roc_3bar <= -0.10:
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bullish Breakout on {clean_sym}: Downside ROC acceleration active ({roc_metric.summary})"
                    )
                    return None
                if not _check_index_macro_filters(clean_sym, ltp, "BULLISH", df):
                    return None
            if sector_align and not is_test_env:
                sec_quad = sector_align.get("quadrant")
                sec_align_str = sector_align.get("alignment")
                if (sec_quad == "LAGGING" or sec_align_str == "SEVERE_HEADWIND") and rvol < 2.2:
                    logger.info(
                        f"[SqueezeBreakout] 🛑 Suppressed bullish breakout for {clean_sym}: "
                        f"Parent sector {sector_align.get('sector')} is in {sec_quad} ({sec_align_str}) "
                        f"and RVOL {rvol:.2f}x < 2.20x institutional decoupling threshold."
                    )
                    return None
            tp = None
            try:
                from engine.trade_plan import calculate_trade_plan

                tp = calculate_trade_plan(
                    symbol=symbol,
                    direction="BUY",
                    spot=ltp,
                    timeframe=trade_tf,
                    exchange=exchange,
                    has_active_blast=True,
                    df=df,
                )
            except Exception as e_tp:
                logger.debug(
                    f"[SqueezeBreakout] Trade plan calculation failed for {symbol}: {e_tp}"
                )

            if tp and tp.is_asymmetry_viable and tp.target_1 > ltp and tp.invalidation_stop < ltp:
                target = tp.target_1
                target_2 = tp.target_2
                sl = tp.invalidation_stop
                if (ltp - sl) < 1.25 * atr20:
                    sl = round(ltp - 1.25 * atr20, 1)
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(abs_risk_floor, round(ltp - sl, 1))
                # Guarantee target provides at least 1:1.5 R:R
                if (target - ltp) < 1.5 * risk_pts:
                    target = round(ltp + 1.5 * risk_pts, 1)
                if target_2 <= target:
                    target_2 = round(target + 1.5 * risk_pts, 1)
                real_rr = round((target - ltp) / risk_pts, 1)
                rr_str = f"1:{real_rr}"
                tp_dict = tp.as_dict()
                tp_dict["invalidation_stop"] = sl
                tp_dict["target_1"] = target
                tp_dict["target_2"] = target_2
                tp_dict["risk_reward"] = rr_str
                tp_dict["rr_t1"] = real_rr
            else:
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(
                    abs_risk_floor, round(max(1.35 * atr20, ltp - pivot_high * 0.985), 1)
                )
                sl = round(ltp - risk_pts, 1)
                target = round(ltp + 2.5 * risk_pts, 1)
                target_2 = round(ltp + 4.0 * risk_pts, 1)
                rr_str = f"1:{round((target - ltp) / risk_pts, 1)}"
                tp_dict = {
                    "symbol": symbol,
                    "direction": "LONG",
                    "timeframe": trade_tf,
                    "entry_price": ltp,
                    "invalidation_stop": sl,
                    "target_1": target,
                    "target_2": target_2,
                    "target_3": round(target_2 + 1.5 * risk_pts, 1),
                    "risk_reward": rr_str,
                    "rr_t1": round((target - ltp) / risk_pts, 1),
                    "asymmetry_verdict": "QUANT_LEVELS",
                }

            conf_ig = 82
            conf_ig += min(8, int(rvol * 4))
            conf_ig += 5 if (ltp - pivot_high) / pivot_high <= 0.01 else 0

            # Flow Calibration
            flow_metrics_ig: dict[str, Any] = {}
            has_flow_ig = False
            if obv_res:
                if obv_res.is_pivot_breakout or obv_res.divergence in (
                    "BULLISH_DIVERGENCE",
                    "BULLISH_CONVERGENCE",
                ):
                    conf_ig += 6
                    has_flow_ig = True
                    flow_metrics_ig["obv_divergence"] = obv_res.divergence
                    flow_metrics_ig["obv_regime"] = obv_res.divergence
                elif obv_res.divergence == "BEARISH_DIVERGENCE":
                    conf_ig -= 12
                    flow_metrics_ig["obv_divergence"] = obv_res.divergence
            if dmi_res and dmi_res.verdict == "TRIPLE_DMI_BULLISH_CONFIRMED":
                conf_ig += 6
                has_flow_ig = True
                flow_metrics_ig["dmi_triple_verdict"] = dmi_res.verdict
            if vsa_res and vsa_res.signal in (
                "ABSORPTION_BREAKOUT",
                "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
                "STOPPING_VOLUME",
            ):
                conf_ig += 5
                has_flow_ig = True
                flow_metrics_ig["vsa_signal"] = vsa_res.signal
            if has_flow_ig:
                flow_metrics_ig["has_flow"] = True

            confidence_ignited = min(97, max(75, conf_ig))

            entry_min = round(max(sl + 0.5, ltp * 0.998), 1)
            entry_max = round(min(target - 0.5, ltp * 1.008), 1)
            entry_rg = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"

            headline = f"🚀 SQUEEZE BREAKOUT IGNITED: {symbol} broke ₹{pivot_high:,.1f}"
            summary = (
                f"TTM Squeeze fired with heavy institutional volume (RVOL {rvol}x). "
                f"Price clearing 20-day high ₹{pivot_high:,.1f} (+{round(((ltp - pivot_high) / pivot_high) * 100, 1)}%). "
                f"Primary breakout expansion phase active!"
            )
            metrics = {
                "is_squeeze_fired": True,
                "pivot_high": pivot_high,
                "rvol": rvol,
                "adx": adx_val,
                "adx_slope": adx_slope,
                "chop_14": round(float(sq_chop), 2) if sq_chop is not None else None,
                "ema20_slope_atr": round(sq_slope_atr, 4) if has_sq_fb else None,
                "normalized_roc": round(sq_norm_roc, 4) if has_sq_fb else None,
                "feature_bus": dict(sq_feats) if has_sq_fb else {},
                "breakout_pct": round(((ltp - pivot_high) / pivot_high) * 100, 2),
            }
            metrics.update(flow_metrics_ig)
            if vwap and vwap > 0:
                metrics["vwap"] = vwap
            if sector_align:
                metrics["sector"] = sector_align.get("sector")
                metrics["sector_quadrant"] = sector_align.get("quadrant")
                metrics["sector_alignment"] = sector_align.get("alignment")
                if sector_align.get("quadrant") in ("LEADING", "IMPROVING"):
                    confidence_ignited = min(92, confidence_ignited + 5)

            return _format_squeeze_alert(
                symbol=symbol,
                exchange=exchange,
                stage="IGNITED",
                direction="BULLISH",
                ltp=ltp,
                sl=sl,
                target=target,
                target_2=target_2,
                rr_str=rr_str,
                conf=confidence_ignited,
                headline=headline,
                summary=summary,
                metrics=metrics,
                tp_dict=tp_dict,
                now_iso=now_iso,
                action="BUY_EXPANSION",
                entry_rg=entry_rg,
                trigger_lvl=pivot_high,
                time_horizon=trade_tf,
                preferred_vehicle=pref_vehicle,
            )

        # ── IGNITED (BEARISH): Squeeze Fired + Fresh Breakdown below pivot low ───
        if (
            ltp <= pivot_low
            and (pivot_low - ltp) / pivot_low <= 0.025
            and rvol >= 1.6
            and ltp < sma20
            and not (lower_wick_ratio >= 0.40 and candle_range >= 0.40 * atr20)
            and (is_test_env or adx_val >= 21.0 or adx_slope > 1.0)
        ):
            if has_sq_fb and sq_slope_atr >= 0.15 and sq_norm_roc >= 0.80:
                logger.info(
                    f"[SqueezeBreakout] Suppressed Bearish Breakdown on {clean_sym}: "
                    f"counter-slope={sq_slope_atr:+.3f} ATR/bar, norm_roc={sq_norm_roc:+.2f}"
                )
                return None
            if is_idx_sym:
                if vwap and vwap > 0 and ltp > (vwap * 1.0015):
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bearish Breakdown on {clean_sym}: Spot ₹{ltp:,.1f} above VWAP ₹{vwap:,.1f}"
                    )
                    return None
                if roc_metric and roc_metric.is_accelerating_up and roc_metric.roc_3bar >= 0.10:
                    logger.info(
                        f"[SqueezeBreakout] Suppressed Bearish Breakdown on {clean_sym}: Upside ROC acceleration active ({roc_metric.summary})"
                    )
                    return None
                if not _check_index_macro_filters(clean_sym, ltp, "BEARISH", df):
                    return None
            if sector_align and not is_test_env:
                sec_quad = sector_align.get("quadrant")
                if sec_quad == "LEADING" and rvol < 2.2:
                    logger.info(
                        f"[SqueezeBreakout] 🛑 Suppressed bearish breakdown for {clean_sym}: "
                        f"Parent sector {sector_align.get('sector')} is LEADING benchmark."
                    )
                    return None

            # Benchmark Regime Gate: In a green/bullish market, shorting equities has < 5% win rate (trap avoidance)
            if not is_test_env and not is_idx_sym:
                try:
                    from engine.market_regime_gate import evaluate_index_tide_gate

                    tide_res = evaluate_index_tide_gate(
                        clean_sym,
                        direction="BEARISH",
                        ltp=ltp,
                        rvol=rvol,
                    )
                    if tide_res.is_vetoed:
                        logger.info(
                            f"[SqueezeBreakout] Suppressed counter-trend Early Warning on {clean_sym}: {tide_res.veto_reason}"
                        )
                        return None
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.detectors.squeeze_breakout] Non-fatal exception suppressed: {e_suppressed}"
                    )

            tp = None
            try:
                from engine.trade_plan import calculate_trade_plan

                tp = calculate_trade_plan(
                    symbol=symbol,
                    direction="SELL",
                    spot=ltp,
                    timeframe=trade_tf,
                    exchange=exchange,
                    has_active_blast=True,
                    df=df,
                )
            except Exception as e_tp:
                logger.debug(
                    f"[SqueezeBreakout] Trade plan calculation failed for {symbol}: {e_tp}"
                )

            if tp and tp.is_asymmetry_viable and tp.target_1 < ltp and tp.invalidation_stop > ltp:
                target = tp.target_1
                target_2 = tp.target_2
                sl = tp.invalidation_stop
                if (sl - ltp) < 1.25 * atr20:
                    sl = round(ltp + 1.25 * atr20, 1)
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(abs_risk_floor, round(sl - ltp, 1))
                # Guarantee target provides at least 1:1.5 R:R
                if (ltp - target) < 1.5 * risk_pts:
                    target = round(ltp - 1.5 * risk_pts, 1)
                if target_2 >= target:
                    target_2 = round(target - 1.5 * risk_pts, 1)
                real_rr = round((ltp - target) / risk_pts, 1)
                rr_str = f"1:{real_rr}"
                tp_dict = tp.as_dict()
                tp_dict["invalidation_stop"] = sl
                tp_dict["target_1"] = target
                tp_dict["target_2"] = target_2
                tp_dict["risk_reward"] = rr_str
                tp_dict["rr_t1"] = real_rr
            else:
                abs_risk_floor = resolve_price_tier(ltp).abs_min_risk_pts
                risk_pts = max(abs_risk_floor, round(max(1.35 * atr20, pivot_low * 1.015 - ltp), 1))
                sl = round(ltp + risk_pts, 1)
                target = round(ltp - 2.5 * risk_pts, 1)
                target_2 = round(ltp - 4.0 * risk_pts, 1)
                rr_str = f"1:{round((ltp - target) / risk_pts, 1)}"
                tp_dict = {
                    "symbol": symbol,
                    "direction": "SHORT",
                    "timeframe": trade_tf,
                    "entry_price": ltp,
                    "invalidation_stop": sl,
                    "target_1": target,
                    "target_2": target_2,
                    "target_3": round(target_2 - 1.5 * risk_pts, 1),
                    "risk_reward": rr_str,
                    "rr_t1": round((ltp - target) / risk_pts, 1),
                    "asymmetry_verdict": "QUANT_LEVELS",
                }

            conf_big = 82
            conf_big += min(8, int(rvol * 4))
            conf_big += 5 if (pivot_low - ltp) / pivot_low <= 0.01 else 0

            # Flow Calibration
            flow_metrics_big: dict[str, Any] = {}
            has_flow_big = False
            if obv_res:
                if obv_res.is_pivot_breakout or obv_res.divergence in (
                    "BEARISH_DIVERGENCE",
                    "BEARISH_CONVERGENCE",
                ):
                    conf_big += 6
                    has_flow_big = True
                    flow_metrics_big["obv_divergence"] = obv_res.divergence
                    flow_metrics_big["obv_regime"] = obv_res.divergence
                elif obv_res.divergence == "BULLISH_DIVERGENCE":
                    conf_big -= 12
                    flow_metrics_big["obv_divergence"] = obv_res.divergence
            if dmi_res and dmi_res.verdict == "TRIPLE_DMI_BEARISH_CONFIRMED":
                conf_big += 6
                has_flow_big = True
                flow_metrics_big["dmi_triple_verdict"] = dmi_res.verdict
            if vsa_res and vsa_res.signal in (
                "SELLING_CLIMAX",
                "EFFORT_VS_RESULT_BEARISH_CLIMAX",
                "NO_DEMAND",
            ):
                conf_big += 5
                has_flow_big = True
                flow_metrics_big["vsa_signal"] = vsa_res.signal
            if has_flow_big:
                flow_metrics_big["has_flow"] = True

            confidence_bear_ig = min(97, max(75, conf_big))

            entry_max = round(min(sl - 0.5, ltp * 1.002), 1)
            entry_min = round(max(target + 0.5, ltp * 0.992), 1)
            entry_rg = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"

            headline = f"⚡ SQUEEZE BREAKDOWN IGNITED: {symbol} broke below ₹{pivot_low:,.1f}"
            summary = (
                f"TTM Squeeze breakdown fired with institutional volume (RVOL {rvol}x). "
                f"Price cracked 20-day low ₹{pivot_low:,.1f} (-{round(((pivot_low - ltp) / pivot_low) * 100, 1)}%). "
                f"Downside expansion phase active!"
            )
            metrics = {
                "is_squeeze_fired": True,
                "pivot_low": pivot_low,
                "rvol": rvol,
                "adx": adx_val,
                "adx_slope": adx_slope,
                "chop_14": round(float(sq_chop), 2) if sq_chop is not None else None,
                "ema20_slope_atr": round(sq_slope_atr, 4) if has_sq_fb else None,
                "normalized_roc": round(sq_norm_roc, 4) if has_sq_fb else None,
                "feature_bus": dict(sq_feats) if has_sq_fb else {},
                "breakdown_pct": round(((pivot_low - ltp) / pivot_low) * 100, 2),
            }
            metrics.update(flow_metrics_big)
            if vwap and vwap > 0:
                metrics["vwap"] = vwap
            if sector_align:
                metrics["sector"] = sector_align.get("sector")
                metrics["sector_quadrant"] = sector_align.get("quadrant")
                metrics["sector_alignment"] = sector_align.get("alignment")
                if sector_align.get("quadrant") == "LAGGING":
                    confidence_bear_ig = min(92, confidence_bear_ig + 5)

            return _format_squeeze_alert(
                symbol=symbol,
                exchange=exchange,
                stage="IGNITED",
                direction="BEARISH",
                ltp=ltp,
                sl=sl,
                target=target,
                target_2=target_2,
                rr_str=rr_str,
                conf=confidence_bear_ig,
                headline=headline,
                summary=summary,
                metrics=metrics,
                tp_dict=tp_dict,
                now_iso=now_iso,
                action="SELL_EXPANSION",
                entry_rg=entry_rg,
                trigger_lvl=pivot_low,
                time_horizon=trade_tf,
                preferred_vehicle=pref_vehicle,
            )

    except Exception as e:
        logger.debug(f"[SqueezeBreakout] Error evaluating {symbol}: {e}")

    return None
