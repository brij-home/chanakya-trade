"""
engine/detectors/afternoon_thrust.py
───────────────────────────────────
Autonomous Afternoon Thrust & Power Hour Breakout Detector (13:00 - 15:15 IST).

Captures explosive second-half institutional thrusts, trend extensions, and short-covering rallies:
  1. Bullish Afternoon Thrust (PM Breakout):
     - Coiled base built during midday lull (11:30 - 13:00) holding above or reclaiming VWAP.
     - Breaking through / testing Day High or Midday Resistance.
     - Volume expansion (RVOL >= 1.25x vs midday average).
     - Higher lows sequence on 5m bars.
     - Stop Loss: Anchored strictly below midday coil swing low / VWAP support floor.
  2. Bearish Afternoon Flush (PM Liquidation):
     - Coiled base built during midday lull holding below VWAP.
     - Breaking through / testing Day Low or Midday Support.
     - Volume expansion (RVOL >= 1.25x vs midday average).
     - Lower highs sequence on 5m bars.
     - Stop Loss: Anchored strictly above midday coil swing high / VWAP resistance ceiling.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime
from typing import Any, Optional

import pandas as pd
import numpy as np

from config.constants import BSE_INDEX_OPTION_ROOTS, FNO_INDEX_ROOTS, IST
from engine.alert_identity import (
    generate_alert_id,
    canonical_alert_symbol,
    get_session_phase_slot,
)
from engine.alert_model import AutoAlert

logger = logging.getLogger("chanakya.detectors.afternoon_thrust")


def _calculate_5m_atr(df: Any, period: int = 14) -> float:
    """Calculate 5-minute ATR via analysis.technical SSOT."""
    from analysis.technical import compute_atr_value

    val = compute_atr_value(
        df,
        period=period,
        smoothing="wilder",
        min_bars=1,
        min_periods=1,
        allow_single_bar=True,
        default=0.0,
    )
    return float(val) if val is not None else 0.0


def _try_s1_0dte_afternoon_breakout(
    *,
    clean_sym: str,
    df_today: pd.DataFrame,
    ltp: float,
    vwap: Optional[float],
    now_dt: datetime,
    ignore_time_gate: bool,
    stock_lot_size: int,
    rvol: Optional[float] = None,
) -> Optional[AutoAlert]:
    """
    Verified Blind-OOS Sleeve S1 (`S1_0DTE_BO_EMA`):
      - 0DTE index expiry strictly between `12:35` and `13:55 IST`.
      - Spot breaks out of the `09:15–12:30 IST` morning session range with VWAP alignment
        and rising/falling 5m EMA20 (`ema20[-1]` vs `ema20[-4]`).
      - Builds `BULL_CALL_SPREAD` / `BEAR_PUT_SPREAD` (`0.60d` Long / `0.25d` Short, 2 lots),
        anchored to `5m EMA20` spot trail exit (`SPOT_TRAIL`), `-40%` spread SL, `+120%` TP.
    """
    curr_t = now_dt.time()
    if not ignore_time_gate and not (dtime(12, 35) <= curr_t <= dtime(13, 55)):
        return None

    from engine.gg4_trace import record_gg4_decision_trace

    def _trace_s1(reason: str, *, direction_hint: str = "NEUTRAL") -> None:
        record_gg4_decision_trace(
            sleeve="S1_0DTE_BO_EMA",
            underlying=clean_sym,
            dte_trading=0,
            skip_reason=reason,
            direction=direction_hint,
            spot=ltp,
            now_dt=now_dt,
        )

    if df_today is None or len(df_today) < 6:
        _trace_s1("AM_RANGE_UNAVAILABLE")
        return None

    col_h = "high" if "high" in df_today.columns else "High"
    col_l = "low" if "low" in df_today.columns else "Low"
    col_c = "close" if "close" in df_today.columns else "Close"
    col_v = (
        "volume"
        if "volume" in df_today.columns
        else ("Volume" if "Volume" in df_today.columns else None)
    )

    if not hasattr(df_today.index, "time"):
        _trace_s1("AM_RANGE_UNAVAILABLE")
        return None
    times = df_today.index.time
    df_am = df_today[(times >= dtime(9, 15)) & (times <= dtime(12, 30))]
    if df_am.empty:
        df_am = df_today[times <= dtime(12, 30)]
    if len(df_am) < 3:
        _trace_s1("AM_RANGE_UNAVAILABLE")
        return None

    noon_hi = float(df_am[col_h].max())
    noon_lo = float(df_am[col_l].min())
    closes = df_today[col_c].astype(float).to_numpy()
    from engine.feature_store import ema_values

    ema20_arr = ema_values(closes, span=20)
    ema_cur = float(ema20_arr[-1])
    ema_ref = float(ema20_arr[-4] if len(ema20_arr) >= 4 else ema20_arr[0])

    eff_vwap = float(vwap) if (vwap is not None and float(vwap) > 0) else 0.0
    if eff_vwap <= 0 and col_v and df_today[col_v].sum() > 0:
        highs = df_today[col_h].astype(float).to_numpy()
        lows = df_today[col_l].astype(float).to_numpy()
        vols = df_today[col_v].astype(float).to_numpy()
        tp_arr = (highs + lows + closes) / 3.0
        eff_vwap = float(np.sum(tp_arr * vols) / max(1.0, float(np.sum(vols))))
    if eff_vwap <= 0:
        try:
            from market.quotes import get_computed_vwap

            exch_vw = "BSE" if clean_sym in BSE_INDEX_OPTION_ROOTS else "NSE"
            eff_vwap = float(get_computed_vwap(clean_sym, exchange=exch_vw) or 0.0)
        except Exception as exc_vw:
            logger.debug("[AfternoonThrust] VWAP lookup skipped for %s: %s", clean_sym, exc_vw)
    if eff_vwap <= 0:
        _trace_s1("VWAP_UNAVAILABLE")
        return None

    prev_close = float(closes[-2]) if len(closes) >= 2 else ltp
    prev2_close = float(closes[-3]) if len(closes) >= 3 else prev_close
    bull_fresh_cross = prev_close <= noon_hi * 1.0015 or (
        prev2_close <= noon_hi * 1.0015 and ltp <= noon_hi * 1.0035
    )
    bear_fresh_cross = prev_close >= noon_lo * 0.9985 or (
        prev2_close >= noon_lo * 0.9985 and ltp >= noon_lo * 0.9965
    )
    is_bull = bool(ltp > noon_hi and bull_fresh_cross and ltp > eff_vwap and ema_cur > ema_ref)
    is_bear = bool(ltp < noon_lo and bear_fresh_cross and ltp < eff_vwap and ema_cur < ema_ref)
    if not is_bull and not is_bear:
        _trace_s1("NO_BREAKOUT_OR_EMA_SLOPE")
        return None

    direction = "BULLISH" if is_bull else "BEARISH"
    opt_type = "CE" if is_bull else "PE"
    sl_spot = round(ema_cur, 2)
    risk_spot = max(ltp * 0.0015, abs(ltp - sl_spot))
    t1_spot = round(ltp + (2.0 * risk_spot if is_bull else -2.0 * risk_spot), 2)
    t2_spot = round(ltp + (4.0 * risk_spot if is_bull else -4.0 * risk_spot), 2)
    t3_spot = round(ltp + (6.0 * risk_spot if is_bull else -6.0 * risk_spot), 2)
    no_chase_spot = round(ltp + (0.35 * risk_spot if is_bull else -0.35 * risk_spot), 2)

    from engine.position_sizer import get_lot_size
    from engine.option_resolver import resolve_option_contract
    from engine.defined_risk_spreads import (
        _fetch_chain_safe,
        build_defined_risk_spread,
        verify_spread_l2_quotes,
    )

    is_test = (
        (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )
    lot_sz = max(1, int(stock_lot_size or get_lot_size(clean_sym) or 1))
    resolved_opt = resolve_option_contract(
        symbol=clean_sym,
        spot=ltp,
        direction=direction,
        underlying_sl=sl_spot,
        underlying_target=t1_spot,
        prefer_options=True,
        strike_tier="ATM",
    )
    has_opt = (
        resolved_opt is not None and float(getattr(resolved_opt, "entry_premium", 0.0) or 0.0) > 0
    )
    resolved_exp = (getattr(resolved_opt, "expiry", None) if has_opt else None) or str(
        now_dt.date()
    )
    raw_vix = getattr(resolved_opt, "vix_value", None) if has_opt else None
    if raw_vix is None:
        try:
            from market.indices import get_vix

            raw_vix = get_vix()
        except Exception as exc_vix:
            logger.debug("[AfternoonThrust] VIX lookup skipped for %s: %s", clean_sym, exc_vix)
            raw_vix = None
    chain_list = _fetch_chain_safe(clean_sym)
    if (raw_vix is None or float(raw_vix) <= 0) and not is_test and not chain_list:
        _trace_s1("VIX_AND_CHAIN_UNAVAILABLE", direction_hint=direction)
        return None
    iv_dec = (
        max(0.10, min(0.45, float(raw_vix) / 100.0))
        if (raw_vix is not None and float(raw_vix) > 0)
        else 0.16
    )

    strat_name = "BULL_CALL_SPREAD" if is_bull else "BEAR_PUT_SPREAD"
    spread = build_defined_risk_spread(
        underlying=clean_sym,
        spot_price=ltp,
        strategy=strat_name,
        iv=iv_dec,
        dte=0,
        lot_size=lot_sz,
        num_lots=2,
        expiry_date=resolved_exp,
        long_delta=0.60,
        short_delta=0.25,
        chain_contracts=chain_list,
    )
    if not spread.legs:
        _trace_s1("SPREAD_BUILD_FAILED", direction_hint=direction)
        return None
    if not is_test:
        if spread.pricing_provenance != "LIVE_CHAIN":
            _trace_s1(
                f"SPREAD_NOT_LIVE_CHAIN:{spread.pricing_provenance}", direction_hint=direction
            )
            return None
        quotes_ok, l2_reason = verify_spread_l2_quotes(spread, chain_list, legs_filter="ALL")
        if not quotes_ok:
            _trace_s1(f"L2_QUOTES_UNCLEAN:{l2_reason}", direction_hint=direction)
            return None
    spread_dict = spread.to_dict()
    eff_qty = max(1, lot_sz * 2)
    debit_per_unit = round(max(1.0, abs(float(spread.net_debit_or_credit)) / eff_qty), 2)
    strike_width = (
        abs(float(spread.legs[0].strike) - float(spread.legs[1].strike))
        if len(spread.legs) >= 2
        else 0.0
    )
    max_spread_width = round(
        strike_width
        if strike_width > 0
        else debit_per_unit + max(0.0, float(spread.max_profit) / eff_qty),
        2,
    )
    headroom = round(max(0.0, max_spread_width - debit_per_unit), 2)
    if headroom <= 0.02:
        _trace_s1("SPREAD_ZERO_HEADROOM", direction_hint=direction)
        return None

    sl_prem = round(debit_per_unit * 0.60, 2)  # -40% spread SL
    t2_raw = min(max_spread_width, min(debit_per_unit * 2.20, debit_per_unit + headroom * 0.90))
    t2_prem = round(
        min(
            max_spread_width,
            max(t2_raw, debit_per_unit + min(headroom, max(0.02, headroom * 0.80))),
        ),
        2,
    )
    t1_raw = min(
        debit_per_unit * 1.80,
        max(debit_per_unit * 1.45, debit_per_unit + headroom * 0.55),
    )
    if t1_raw >= (t2_prem - 0.01):
        t1_prem = round(debit_per_unit + (t2_prem - debit_per_unit) * 0.55, 2)
    else:
        t1_prem = round(t1_raw, 2)
    if t1_prem <= debit_per_unit or t2_prem <= t1_prem:
        span = max(0.02, t2_prem - debit_per_unit)
        t1_prem = round(debit_per_unit + span * 0.55, 2)
        t2_prem = round(min(max_spread_width, debit_per_unit + span * 0.95), 2)
    opt_sym = getattr(resolved_opt, "contract_symbol", None) or (
        spread.legs[0].symbol if spread.legs else clean_sym
    )
    opt_strike = float(getattr(resolved_opt, "strike", 0.0) or spread.legs[0].strike)

    spread_dict["sl_debit_frac"] = 0.40
    spread_dict["tp_debit_mult"] = 1.20
    spread_dict["spot_trail_ema20"] = sl_spot
    spread_dict["spot_trail_bars"] = 3
    spread_dict["golden_goose_sleeve"] = "S1_0DTE_BO_EMA"

    phase_slot = get_session_phase_slot(now_dt)
    env_str = "TEST" if is_test else "LIVE"
    headline = f"⚡ [S1 0DTE BREAKOUT] {clean_sym} PM Range Break Debit Vertical (LTP ₹{ltp:,.1f})"
    summary = (
        f"Verified Blind-OOS S1_0DTE_BO_EMA ({strat_name}, 2L): Spot broke 09:15–12:30 range "
        f"({'above ₹' + f'{noon_hi:,.1f}' if is_bull else 'below ₹' + f'{noon_lo:,.1f}'}) aligned with VWAP (₹{eff_vwap:,.1f}) & rising 5m EMA20. "
        f"Debit ~₹{debit_per_unit:.1f}/unit | Exit if 5m Spot closes across EMA20 (₹{sl_spot:,.1f}) or -40% SL / +120% TP."
    )
    eff_rvol = float(rvol) if (rvol is not None and float(rvol) > 0) else 0.0
    if eff_rvol <= 0 and col_v and len(df_today) >= 4:
        try:
            v_arr = df_today[col_v].astype(float).to_numpy()
            cur_v = float(v_arr[-1])
            base_v = v_arr[:-1]
            if cur_v <= 0 and float(v_arr[-2]) > 0:
                cur_v = float(v_arr[-2])
                base_v = v_arr[:-2]
            pos_base = [float(x) for x in base_v if float(x) > 0]
            if pos_base and cur_v > 0:
                eff_rvol = round(cur_v / float(np.mean(pos_base)), 2)
        except Exception:
            eff_rvol = 0.0

    act_plan: dict[str, Any] = {
        "action": f"BUY {opt_type}",
        "contract": opt_sym,
        "instrument": opt_sym,
        "instrument_type": "OPTION",
        "preferred_vehicle": "SPREAD_ONLY",
        "strategy_type": strat_name,
        "golden_goose_sleeve": "S1_0DTE_BO_EMA",
        "hedged_spread": spread_dict,
        "recommended_entry": f"₹{debit_per_unit:,.2f}",
        "stop_loss": f"₹{sl_prem:,.2f}",
        "target": f"₹{t1_prem:,.2f}",
        "target_1": f"₹{t1_prem:,.2f}",
        "target_2": f"₹{t2_prem:,.2f}",
        "no_chase_boundary": f"₹{no_chase_spot:,.1f}",
        "spot_invalidation_anchor": f"₹{sl_spot:,.1f}",
        "underlying_sl": f"₹{sl_spot:,.1f}",
        "underlying_spot": f"₹{ltp:,.1f}",
        "underlying_target_2": f"₹{t2_spot:,.1f}",
        "underlying_runner": f"₹{t3_spot:,.1f}",
        "sl_debit_frac": 0.40,
        "tp_debit_mult": 1.20,
        "option_type": opt_type,
        "strike": opt_strike,
        "option_plan": {
            "contract_symbol": opt_sym,
            "strike": opt_strike,
            "option_type": opt_type,
            "entry_premium": debit_per_unit,
            "sl_premium": sl_prem,
            "t1_premium": t1_prem,
            "t2_premium": t2_prem,
            "lot_size": eff_qty,
            "expiry": resolved_exp,
            "expiry_date": resolved_exp,
        },
    }
    alert = AutoAlert(
        alert_id=generate_alert_id(
            clean_sym, "AFTERNOON_THRUST", variant=f"{direction.lower()[:4]}-{phase_slot}"
        ),
        alert_type="AFTERNOON_THRUST",
        stage="IGNITED",
        symbol=clean_sym,
        exchange="BFO" if clean_sym in BSE_INDEX_OPTION_ROOTS else "NFO",
        direction=direction,
        derivative_type="SPREAD",
        preferred_vehicle="SPREAD_ONLY",
        headline=headline,
        summary=summary,
        ltp=debit_per_unit,
        trigger_level=debit_per_unit,
        target_level=t1_prem,
        stop_loss=sl_prem,
        no_chase_boundary=no_chase_spot,
        spot_no_chase_boundary=no_chase_spot,
        strike=opt_strike,
        option_type=opt_type,
        contract_symbol=opt_sym,
        expiry_date=resolved_exp,
        lot_size=eff_qty,
        underlying_spot=ltp,
        option_premium=debit_per_unit,
        market_status="OPEN",
        is_live=True,
        environment=env_str,
        confidence=86,
        segment="FNO_INDEX",
        actionable_plan=act_plan,
        metrics={
            "setup": "AFTERNOON_THRUST",
            "strategy": strat_name,
            "strategy_type": strat_name,
            "golden_goose_sleeve": "S1_0DTE_BO_EMA",
            "calibration_tier": "GOLDEN_GOOSE_VERIFIED",
            "conviction_tier": "APEX_CONFLUENCE",
            "dte": 0,
            "signals": [
                "AFTERNOON_THRUST",
                "S1_0DTE_BO_EMA",
                "VWAP_BREAKOUT" if is_bull else "VWAP_BREAKDOWN",
            ],
            "spot_invalidation_anchor": sl_spot,
            "spot_trail_ema20": sl_spot,
            "spot_trail_bars": 3,
            "underlying_sl": sl_spot,
            "underlying_spot": ltp,
            "vwap": eff_vwap,
            "noon_high": noon_hi,
            "noon_low": noon_lo,
            "sl_debit_frac": 0.40,
            "tp_debit_mult": 1.20,
            "target_1": t1_prem,
            "target_2": t2_prem,
            "lot_size": eff_qty,
            "hedged_spread": spread_dict,
            **({"rvol": round(eff_rvol, 2)} if eff_rvol > 0 else {}),
        },
    )
    alert.hedged_spread = spread_dict
    return alert


def detect_afternoon_thrust(
    symbol: str,
    df_5m: pd.DataFrame,
    ltp: float,
    vwap: Optional[float] = None,
    rvol: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    ref_time: Optional[datetime] = None,
    prev_close: Optional[float] = None,
    prev_high: Optional[float] = None,
    prev_low: Optional[float] = None,
    ignore_time_gate: bool = False,
) -> Optional[AutoAlert]:
    """
    Evaluates 5-minute intraday bars for textbook Afternoon Thrust & PM Breakout patterns.
    Active primarily between 13:00 and 15:15 IST (European crossover & Power Hour).
    """
    if df_5m is None or len(df_5m) < 3 or ltp <= 0:
        return None

    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)

    clean_sym = canonical_alert_symbol(symbol)
    is_index = clean_sym in FNO_INDEX_ROOTS
    is_heavyweight = clean_sym in (
        "RELIANCE",
        "HDFCBANK",
        "ICICIBANK",
        "INFY",
        "TCS",
        "SBIN",
        "AXISBANK",
        "KOTAKBANK",
        "TATASTEEL",
        "LT",
        "BHARTIARTL",
        "ITC",
    )

    is_0dte = False
    if is_index:
        try:
            from market.calendar import get_nearest_weekly_expiry

            n_exp = get_nearest_weekly_expiry(
                clean_sym, ref_date=now_dt.date(), ref_time=now_dt.time()
            )
            is_0dte = bool(n_exp is not None and n_exp == now_dt.date())
        except Exception:
            is_0dte = False

    curr_t = now_dt.time()
    if not ignore_time_gate:
        from market.rule_schedule import intraday_entry_cutoff

        _at_cutoff = intraday_entry_cutoff(now_dt.date(), is_derivative=True)
        if is_index and is_0dte:
            # S1_0DTE_BO_EMA validated strictly on 12:35 - 13:55 IST (capped before 14:00 late chop)
            if curr_t < dtime(12, 35) or curr_t > min(_at_cutoff, dtime(13, 55)):
                return None
        elif curr_t < dtime(13, 15) or curr_t > _at_cutoff:
            return None

    col_o = "open" if "open" in df_5m.columns else "Open"
    col_h = "high" if "high" in df_5m.columns else "High"
    col_l = "low" if "low" in df_5m.columns else "Low"
    col_c = "close" if "close" in df_5m.columns else "Close"
    col_v = "volume" if "volume" in df_5m.columns else "Volume"

    # Filter df to today's IST bars cleanly via market.ohlcv_utils SSOT
    from market.ohlcv_utils import isolate_session_bars

    df_today = isolate_session_bars(
        df_5m,
        ref_dt=now_dt,
        tz_convert="Asia/Kolkata",
        fallback_to_input=True,
    )
    if df_today is None or len(df_today) == 0:
        df_today = df_5m

    # Verified Blind-OOS Sleeve S1 (`S1_0DTE_BO_EMA`): prioritizes defined-risk 0DTE range breakout
    # with 5m EMA20 invalidation and never falls through to generic AFTERNOON_THRUST on 0DTE index spot.
    if is_index and is_0dte and not ignore_time_gate:
        from engine.position_sizer import get_lot_size

        return _try_s1_0dte_afternoon_breakout(
            clean_sym=clean_sym,
            df_today=df_today,
            ltp=ltp,
            vwap=vwap,
            now_dt=now_dt,
            ignore_time_gate=ignore_time_gate,
            stock_lot_size=get_lot_size(clean_sym),
            rvol=rvol,
        )

    # Extract intraday session high and low
    hist_high = float(df_today[col_h].max()) if len(df_today) > 0 else ltp
    hist_low = float(df_today[col_l].min()) if len(df_today) > 0 else ltp
    session_high = max(float(day_high or 0.0), hist_high)
    session_low = min(float(day_low or 99999999.0), hist_low) if (day_low or hist_low) else ltp

    # Midday consolidation analysis (bars between 11:30 and 13:00 IST, or prior 12-18 bars)
    midday_high = session_high
    midday_low = session_low
    is_tight_coil = False
    try:
        if hasattr(df_today.index, "time") and len(df_today) >= 10:
            times = df_today.index.time
            mask_midday = (times >= dtime(11, 30)) & (times < dtime(13, 0))
            df_mid = df_today[mask_midday]
            if len(df_mid) >= 3:
                midday_high = float(df_mid[col_h].max())
                midday_low = float(df_mid[col_l].min())
            else:
                # Fallback to middle third of bars
                n = len(df_today)
                mid_slice = df_today.iloc[max(0, n // 3) : max(1, 2 * n // 3)]
                midday_high = float(mid_slice[col_h].max())
                midday_low = float(mid_slice[col_l].min())
        else:
            n = len(df_today)
            mid_slice = df_today.iloc[max(0, n // 3) : max(1, 2 * n // 3)] if n >= 6 else df_today
            midday_high = float(mid_slice[col_h].max())
            midday_low = float(mid_slice[col_l].min())

        mid_rng_pct = ((midday_high - midday_low) / max(1.0, ltp)) * 100.0
        max_coil_threshold = 0.8 if is_index else 1.5
        if mid_rng_pct <= max_coil_threshold:
            is_tight_coil = True
    except Exception as e_mid:
        logger.debug(f"[AfternoonThrust] Midday coil computation note for {clean_sym}: {e_mid}")

    # Volume & RVOL validation (no synthetic RVOL fabrication when telemetry is missing)
    rvol_val: Optional[float] = float(rvol) if (rvol is not None and rvol > 0) else None
    if col_v in df_today.columns and len(df_today) >= 3:
        try:
            vols = df_today[col_v].astype(float).values
            cur_v = float(vols[-1])
            avg_v = float(np.mean(vols[:-1]))
            if avg_v > 0 and cur_v > 0:
                bar_rvol = round(cur_v / avg_v, 2)
                rvol_val = max(rvol_val, bar_rvol) if rvol_val is not None else bar_rvol
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.detectors.afternoon_thrust] Non-fatal exception suppressed: {e_suppressed}"
            )
    if rvol_val is None:
        rvol_val = 0.0

    # Shared FeatureBus + Choppiness Index telemetry
    at_feats: dict[str, Any] = {}
    has_at_fb = False
    at_chop = None
    at_slope_atr = 0.0
    at_norm_roc = 0.0
    if len(df_today) >= 15:
        try:
            from engine.feature_bus import compute_shared_features

            res_fb_at = compute_shared_features(clean_sym, df_today)
            if isinstance(res_fb_at, dict) and res_fb_at.get("status") == "AVAILABLE":
                at_feats = res_fb_at
                has_at_fb = True
                at_chop = at_feats.get("chop_14")
                at_slope_atr = float(at_feats.get("ema20_slope_atr") or 0.0)
                at_norm_roc = float(at_feats.get("normalized_roc") or 0.0)
        except Exception as e_fb_at:
            logger.debug(f"[AfternoonThrust] FeatureBus check skipped for {clean_sym}: {e_fb_at}")

    if has_at_fb and not is_tight_coil and at_chop is not None and float(at_chop) >= 61.8:
        logger.debug(
            f"[AfternoonThrust] Suppressed choppy afternoon setup on {clean_sym}: "
            f"CHOP(14)={float(at_chop):.1f} >= 61.8 without tight midday coil."
        )
        return None

    # Recent candle momentum
    last_bar = df_today.iloc[-1]
    last_open = float(last_bar[col_o])
    last_close = float(last_bar[col_c])
    penult_bar = df_today.iloc[-2] if len(df_today) >= 2 else last_bar
    penult_low = float(penult_bar[col_l])
    last_low = float(last_bar[col_l])
    penult_high = float(penult_bar[col_h])
    last_high = float(last_bar[col_h])

    effective_vwap = vwap if (vwap and vwap > 0) else ltp

    # 1. Bullish Afternoon Thrust Setup:
    # Spot holding at/above VWAP, breaking/pressing Day High or Midday High, with higher lows
    is_bull_thrust = (
        ltp >= (effective_vwap * 0.9985)
        and (ltp >= session_high * 0.998 or ltp >= midday_high * 0.999)
        and (last_close >= last_open or last_low >= penult_low)
        and rvol_val >= 1.15
    )

    # 2. Bearish Afternoon Flush Setup:
    # Spot holding at/below VWAP, breaking/pressing Day Low or Midday Low, with lower highs
    is_bear_flush = (
        ltp <= (effective_vwap * 1.0015)
        and (ltp <= session_low * 1.002 or ltp <= midday_low * 1.001)
        and (last_close <= last_open or last_high <= penult_high)
        and rvol_val >= 1.15
    )

    if not is_bull_thrust and not is_bear_flush:
        return None

    # Mutual exclusion: prioritize stronger trend side
    if is_bull_thrust and is_bear_flush:
        if ltp >= effective_vwap:
            is_bear_flush = False
        else:
            is_bull_thrust = False

    direction = "BULLISH" if is_bull_thrust else "BEARISH"

    if has_at_fb:
        if direction == "BULLISH" and at_slope_atr <= -0.15 and at_norm_roc <= -0.80:
            logger.debug(
                f"[AfternoonThrust] Suppressed counter-slope bullish thrust on {clean_sym}: "
                f"slope={at_slope_atr:+.3f} ATR/bar, norm_roc={at_norm_roc:+.2f}"
            )
            return None
        if direction == "BEARISH" and at_slope_atr >= 0.15 and at_norm_roc >= 0.80:
            logger.debug(
                f"[AfternoonThrust] Suppressed counter-slope bearish flush on {clean_sym}: "
                f"slope={at_slope_atr:+.3f} ATR/bar, norm_roc={at_norm_roc:+.2f}"
            )
            return None

    # ── ROC Stalling Anti-Trap Filter ───────────────────────
    roc_metric = None
    try:
        from engine.index_velocity import calculate_roc_momentum

        roc_metric = calculate_roc_momentum(df_today, symbol=clean_sym)
        if not ignore_time_gate and roc_metric:
            if (
                direction == "BEARISH"
                and roc_metric.is_decelerating_down
                and roc_metric.roc_1 >= 0.04
                and roc_metric.roc_3bar > -0.05
                and last_close > last_open
            ):
                logger.debug(
                    f"[AfternoonThrust] Suppressed bearish flush on {clean_sym}: 5m ROC STALLING_AT_BOTTOM ({roc_metric.summary})"
                )
                return None
            if (
                direction == "BULLISH"
                and roc_metric.is_decelerating_up
                and roc_metric.roc_1 <= -0.04
                and roc_metric.roc_3bar < 0.05
                and last_close < last_open
            ):
                logger.debug(
                    f"[AfternoonThrust] Suppressed bullish thrust on {clean_sym}: 5m ROC STALLING_AT_TOP ({roc_metric.summary})"
                )
                return None
    except Exception as e_roc:
        logger.debug(f"[AfternoonThrust] ROC check non-fatal exception: {e_roc}")

    # ── Institutional Daily Levels: CPR Overhead & Camarilla Guard ──
    cpr_gate = None
    try:
        from engine.daily_levels import get_daily_levels, evaluate_cpr_gate

        dl = get_daily_levels(clean_sym, session_date=str(now_dt.date()))
        cpr_gate = evaluate_cpr_gate(
            clean_sym, ltp, direction, dl=dl, session_date=str(now_dt.date())
        )
        if cpr_gate.is_vetoed:
            logger.debug(
                f"[AfternoonThrust] Suppressed {'bullish thrust' if direction == 'BULLISH' else 'bearish flush'} on {clean_sym}: {cpr_gate.veto_reason}"
            )
            return None
        if cpr_gate.is_wide and not is_tight_coil and rvol_val < 1.25:
            logger.debug(
                f"[AfternoonThrust] Suppressed {direction.lower()} on {clean_sym}: Wide CPR requires RVOL >= 1.25x or tight midday coil (RVOL={rvol_val:.2f}x)"
            )
            return None

        if is_index and dl and dl.camarilla:
            cam = dl.camarilla
            h5 = float(cam.get("h5", 0.0) or 0.0)
            l5 = float(cam.get("l5", 0.0) or 0.0)
            float(cam.get("h4", 0.0) or 0.0)
            l4 = float(cam.get("l4", 0.0) or 0.0)

            # Camarilla levels must be within tight collision proximity (0.25%) of spot to be valid for intraday gate
            # Bullish afternoon breakout reaching Camarilla H5 terminal exhaustion
            if (
                direction == "BULLISH"
                and h5 > 0
                and abs(ltp - h5) / ltp <= 0.0025
                and ltp >= h5 * 0.999
            ):
                logger.debug(
                    f"[AfternoonThrust] Suppressed bullish thrust on {clean_sym}: "
                    f"Spot ₹{ltp:,.1f} reached Camarilla H5 ceiling ₹{h5:,.1f} (Terminal Exhaustion)"
                )
                return None

            # Bearish afternoon flush reaching Camarilla L5 terminal exhaustion
            if (
                direction == "BEARISH"
                and l5 > 0
                and abs(ltp - l5) / ltp <= 0.0025
                and ltp <= l5 * 1.001
            ):
                logger.debug(
                    f"[AfternoonThrust] Suppressed bearish flush on {clean_sym}: "
                    f"Spot ₹{ltp:,.1f} reached Camarilla L5 floor ₹{l5:,.1f} (Terminal Exhaustion)"
                )
                return None

            # Bearish flush colliding with un-breached Camarilla L4 floor
            if direction == "BEARISH" and l4 > 0 and abs(ltp - l4) / ltp <= 0.0025 and ltp >= l4:
                if col_c in df_today.columns:
                    last_c_val = float(df_today[col_c].iloc[-1])
                    if last_c_val >= l4:
                        logger.debug(
                            f"[AfternoonThrust] Suppressed bearish flush on {clean_sym}: "
                            f"Spot ₹{ltp:,.1f} / Close ₹{last_c_val:,.1f} has not closed below Camarilla L4 floor ₹{l4:,.1f}"
                        )
                        return None
    except Exception as e_dl:
        logger.debug(f"[AfternoonThrust] Daily levels check non-fatal exception: {e_dl}")

    # ── Microstructure / TBT 50-Depth Order Book Confirmation ──
    try:
        from market.fyers_tbt_manager import (
            fyers_tbt_manager,
            FyersTbtManager,
            resolve_tradable_tbt_symbol,
        )

        mgr = (
            fyers_tbt_manager
            if getattr(fyers_tbt_manager, "is_connected", False)
            else FyersTbtManager()
        )
        tradable = resolve_tradable_tbt_symbol(clean_sym)
        depth = mgr.get_50_depth(tradable or clean_sym)
        if depth and depth.get("status") not in ("UNAVAILABLE", None):
            obi_val = float(depth.get("obi_50", 0.0) or 0.0)
            fortress_bid = bool(depth.get("fortress_bid_wall_confirmed", False))
            fortress_ask = bool(depth.get("fortress_ask_wall_confirmed", False))

            if direction == "BULLISH" and (obi_val <= -0.25 or fortress_ask):
                logger.debug(
                    f"[AfternoonThrust] Suppressed bullish thrust on {clean_sym}: "
                    f"Overhead Fortress Ask Wall / heavy ask dominance (OBI={obi_val:.2f})"
                )
                return None
            if direction == "BEARISH" and (obi_val >= +0.25 or fortress_bid):
                logger.debug(
                    f"[AfternoonThrust] Suppressed bearish flush on {clean_sym}: "
                    f"Underlying Fortress Bid Wall / heavy bid dominance (OBI={obi_val:.2f})"
                )
                return None
    except Exception as e_tbt:
        logger.debug(f"[AfternoonThrust] TBT check non-fatal exception: {e_tbt}")

    # ── Benchmark Index Tide Gate ─────────────────────────
    if not is_index:
        try:
            from engine.market_regime_gate import evaluate_index_tide_gate

            tide_res = evaluate_index_tide_gate(
                clean_sym,
                direction=direction,
                ltp=ltp,
                rvol=rvol_val,
            )
            if tide_res.is_vetoed:
                logger.info(
                    f"[AfternoonThrust] Suppressed counter-trend {'thrust' if direction == 'BULLISH' else 'flush'} on {clean_sym}: {tide_res.veto_reason}"
                )
                return None
        except Exception as e_tide:
            logger.debug(f"[AfternoonThrust] Index tide check skipped: {e_tide}")

    # Stage determination:
    # IGNITED if spot has breached session extreme or surging with RVOL >= 1.35
    # PRIMED if coiled within 0.25% of extreme
    if is_bull_thrust:
        is_ignited = (ltp >= session_high) or (rvol_val >= 1.35 and ltp >= midday_high)
        stage = "IGNITED" if is_ignited else "PRIMED"
    else:
        is_ignited = (ltp <= session_low) or (rvol_val >= 1.35 and ltp <= midday_low)
        stage = "IGNITED" if is_ignited else "PRIMED"

    # Dynamic Brownian noise floor & Stop Loss calibration
    # Dynamic Brownian noise floor & Stop Loss calibration (Invariant 38 SSOT)
    atr_5m = _calculate_5m_atr(df_5m)
    from engine.dynamic_risk import get_dynamic_noise_floor

    min_sl_floor = get_dynamic_noise_floor(clean_sym, ltp=ltp, atr_5m=atr_5m, multiplier=1.20)

    if is_bull_thrust:
        # Anchor stop below midday consolidation low or VWAP support floor
        structural_sl = min(midday_low * 0.998, effective_vwap * 0.997)
        if (ltp - structural_sl) < min_sl_floor:
            sl_price = round(ltp - min_sl_floor, 2)
        else:
            # Prevent excessive risk width: cap at 2.5x min_sl_floor
            sl_price = round(max(structural_sl, ltp - 2.5 * min_sl_floor), 2)

        risk_pts = max(min_sl_floor, ltp - sl_price)
        t1_price = round(ltp + 2.0 * risk_pts, 2)
        t2_price = round(ltp + 4.0 * risk_pts, 2)
        t3_price = round(ltp + 6.0 * risk_pts, 2)
        no_chase_lvl = round(ltp + 0.35 * risk_pts, 2)
        headline = f"⚡ [AFTERNOON THRUST] {clean_sym} PM Power Hour Breakout (LTP ₹{ltp:,.1f})"
        summary = (
            f"{clean_sym} second-half Afternoon Thrust confirmed: spot holding above VWAP "
            f"(₹{effective_vwap:,.1f}) and breaking midday compression with RVOL {rvol_val:.1f}x. "
            f"Holding strictly above ₹{sl_price:,.1f}. NO CHASE above ₹{no_chase_lvl:,.1f}."
        )
    else:
        structural_sl = max(midday_high * 1.002, effective_vwap * 1.003)
        if (structural_sl - ltp) < min_sl_floor:
            sl_price = round(ltp + min_sl_floor, 2)
        else:
            sl_price = round(min(structural_sl, ltp + 2.5 * min_sl_floor), 2)

        risk_pts = max(min_sl_floor, sl_price - ltp)
        t1_price = round(ltp - 2.0 * risk_pts, 2)
        t2_price = round(ltp - 4.0 * risk_pts, 2)
        t3_price = round(ltp - 6.0 * risk_pts, 2)
        no_chase_lvl = round(ltp - 0.35 * risk_pts, 2)
        headline = f"🚨 [AFTERNOON FLUSH] {clean_sym} PM Liquidation Breakdown (LTP ₹{ltp:,.1f})"
        summary = (
            f"{clean_sym} second-half Afternoon Flush confirmed: spot breaking below VWAP "
            f"(₹{effective_vwap:,.1f}) and session floor with RVOL {rvol_val:.1f}x. "
            f"Holding strictly below ₹{sl_price:,.1f}. NO CHASE below ₹{no_chase_lvl:,.1f}."
        )

    rr_ratio = round(abs(t1_price - ltp) / max(0.01, risk_pts), 1)
    rr_str = f"1:{rr_ratio:.1f}"

    # Conviction scoring (65 - 96)
    confidence_score = 70
    if rvol_val >= 1.5:
        confidence_score += 8
    elif rvol_val >= 1.3:
        confidence_score += 5
    if is_tight_coil:
        confidence_score += 6
    if stage == "IGNITED":
        confidence_score += 5
    if is_heavyweight or is_index:
        confidence_score += 4
    if rr_ratio >= 2.0:
        confidence_score += 3

    has_flow = False
    obv_div = None
    dmi_verdict = None

    if df_5m is not None and len(df_5m) >= 5:
        try:
            from analysis.obv import analyse_obv
            from analysis.dmi_filter import evaluate_triple_dmi

            obv_res = analyse_obv(df_5m, is_intraday=True)
            if obv_res:
                obv_div = obv_res.divergence
                if is_bull_thrust and (
                    obv_res.divergence in ("BULLISH_CONVERGENCE", "BULLISH_DIVERGENCE")
                    or obv_res.obv_slope_5bar > 0
                ):
                    confidence_score += 5
                    has_flow = True
                elif is_bear_flush and (
                    obv_res.divergence in ("BEARISH_CONVERGENCE", "BEARISH_DIVERGENCE")
                    or obv_res.obv_slope_5bar < 0
                ):
                    confidence_score += 5
                    has_flow = True

            dmi_res = evaluate_triple_dmi(df_5m, is_intraday=True)
            if dmi_res:
                dmi_verdict = dmi_res.verdict
                if is_bull_thrust and (
                    dmi_res.verdict == "TRIPLE_BULLISH_CONFIRMED" or dmi_res.plus_di >= 22.0
                ):
                    confidence_score += 5
                    has_flow = True
                elif is_bear_flush and (
                    dmi_res.verdict == "TRIPLE_BEARISH_CONFIRMED" or dmi_res.minus_di >= 22.0
                ):
                    confidence_score += 5
                    has_flow = True
        except Exception as e_flow:
            logger.debug(f"[AfternoonThrust] Flow analysis skipped: {e_flow}")

    # Vehicle selection: Afternoon theta decay protection
    is_pm_theta = curr_t >= dtime(13, 30)
    pref_vehicle = (
        "NAKED_OPTION"
        if (rvol_val >= 2.0 and stage == "IGNITED")
        else ("SPREAD_ONLY" if is_pm_theta else "NAKED_OPTION")
    )
    confidence_score = min(96, confidence_score)

    # Option resolution via Unified VIX-Aware Resolver
    from engine.position_sizer import get_lot_size
    from engine.option_resolver import resolve_option_contract

    stock_lot_size = get_lot_size(clean_sym)
    should_prefer_opt = is_index or (stock_lot_size > 1)

    # Institutional Gamma Asymmetry: For explosive afternoon breakouts (IGNITED or strong volume surge),
    # prioritize HIGH_GAMMA_ASYMMETRY (OTM+1 in the high-gamma sweet spot) to maximize percentage torque
    # and provide defined-risk multi-bagger asymmetry.
    target_tier = (
        "HIGH_GAMMA_ASYMMETRY"
        if (should_prefer_opt and (stage == "IGNITED" or rvol_val >= 1.8))
        else "ATM"
    )

    resolved_opt = resolve_option_contract(
        symbol=clean_sym,
        spot=ltp,
        direction=direction,
        underlying_sl=sl_price,
        underlying_target=t1_price,
        prefer_options=should_prefer_opt,
        strike_tier=target_tier,
    )

    has_opt = resolved_opt is not None and resolved_opt.entry_premium > 0
    opt_contract_sym = resolved_opt.contract_symbol if has_opt else None
    opt_ltp = resolved_opt.entry_premium if has_opt else None
    opt_sl = resolved_opt.sl_premium if has_opt else None
    opt_t1 = resolved_opt.t1_premium if has_opt else None
    opt_t2 = resolved_opt.t2_premium if has_opt else None
    opt_runner = resolved_opt.t3_premium if has_opt else None
    opt_strike = resolved_opt.strike if has_opt else None
    opt_type = resolved_opt.option_type if has_opt else ("CE" if is_bull_thrust else "PE")
    lot_sz = resolved_opt.lot_size if has_opt else 1
    resolved_exp = resolved_opt.expiry if has_opt else None
    opt_no_chase = round(opt_ltp * 1.04, 2) if has_opt else None

    resolved_no_chase = round(opt_no_chase if has_opt else no_chase_lvl, 2)
    action_str = f"BUY {opt_type}" if has_opt else ("BUY" if is_bull_thrust else "SELL_SHORT")
    rec_entry = f"₹{opt_ltp:,.2f}" if has_opt else f"₹{ltp:,.1f}"
    rec_sl = f"₹{opt_sl:,.1f}" if has_opt else f"₹{sl_price:,.1f}"
    rec_t1 = f"₹{opt_t1:,.1f}" if has_opt else f"₹{t1_price:,.1f}"

    exec_trig = getattr(resolved_opt, "execution_trigger", None) if has_opt else None
    conf_rule = getattr(resolved_opt, "confirmation_rule", None) if has_opt else None
    exec_notes = getattr(resolved_opt, "execution_notes", None) if has_opt else None

    eff_rvol = float(rvol) if (rvol is not None and float(rvol) > 0) else 0.0
    if eff_rvol <= 0 and col_v and len(df_today) >= 4:
        try:
            v_arr = df_today[col_v].astype(float).to_numpy()
            cur_v = float(v_arr[-1])
            base_v = v_arr[:-1]
            if cur_v <= 0 and float(v_arr[-2]) > 0:
                cur_v = float(v_arr[-2])
                base_v = v_arr[:-2]
            pos_base = [float(x) for x in base_v if float(x) > 0]
            if pos_base and cur_v > 0:
                eff_rvol = round(cur_v / float(np.mean(pos_base)), 2)
        except Exception:
            eff_rvol = 0.0

    act_plan: dict[str, Any] = {
        "action": action_str,
        "contract": opt_contract_sym if has_opt else clean_sym,
        "instrument": opt_contract_sym if has_opt else clean_sym,
        "instrument_type": "OPTION" if has_opt else "EQUITY",
        "recommended_entry": rec_entry,
        "stop_loss": rec_sl,
        "target": rec_t1,
        "target_1": rec_t1,
        "target_2": f"₹{opt_t2:,.1f}" if (has_opt and opt_t2) else f"₹{t2_price:,.1f}",
        "target_3": f"₹{opt_runner:,.1f}" if (has_opt and opt_runner) else f"₹{t3_price:,.1f}",
        "runner_target": f"₹{opt_runner:,.1f}" if (has_opt and opt_runner) else f"₹{t3_price:,.1f}",
        "entry_type": "BREAKOUT_MOMENTUM" if stage == "IGNITED" else "LIMIT_ON_PULLBACK",
        "execution_trigger": exec_trig
        or (f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if has_opt else f"BREAK_{direction}"),
        "confirmation_rule": conf_rule
        or ("1_MIN_CANDLE_CLOSE_MANDATORY" if has_opt else "STANDARD_CONFIRMATION"),
        "execution_notes": exec_notes
        or (
            f"Confirm 1-minute candle close above ₹{opt_ltp:,.1f} before entering to eliminate fake-out wicks."
            if has_opt
            else "Wait for candle confirmation."
        ),
        "no_chase_boundary": f"₹{resolved_no_chase:,.1f}",
        "risk_reward": rr_str,
        "asymmetric_rr": f"1:{max(2.5, rr_ratio):.1f}",
        "underlying_symbol": clean_sym,
        "underlying_spot": f"₹{ltp:,.1f}",
        "underlying_sl": f"₹{sl_price:,.1f}",
        "spot_invalidation_anchor": f"₹{sl_price:,.1f}",
        "tactical_sl": rec_sl if has_opt else None,
        "structural_spot_sl": f"₹{sl_price:,.1f}" if has_opt else None,
        "disaster_stop_floor": f"₹{round(opt_ltp * 0.68, 2):,.2f}" if has_opt else None,
        "underlying_target": f"₹{t1_price:,.1f}",
        "underlying_target_2": f"₹{t2_price:,.1f}",
        "underlying_target_3": f"₹{t3_price:,.1f}",
        "when_to_buy": (
            f"Enter {opt_contract_sym} on confirmed 1-min candle close above ₹{opt_ltp:,.1f} as spot confirms breakout "
            f"{'above' if is_bull_thrust else 'below'} ₹{session_high if is_bull_thrust else session_low:,.1f} with VWAP hold."
            if has_opt
            else f"Enter {'LONG' if is_bull_thrust else 'SHORT'} as spot sustains momentum."
        ),
        "when_to_wait": f"DO NOT CHASE beyond ₹{resolved_no_chase:,.1f}. Wait for retest or cancel.",
        "profit_rule": "Scale 50% at T1 (+2.0R), move SL to Breakeven (+0.2%), risk drops to ₹0.00. Trail remainder on 5m 20-EMA.",
    }

    if has_opt:
        act_plan["option_type"] = opt_type
        act_plan["strike"] = opt_strike
        act_plan["option_plan"] = {
            "contract_symbol": opt_contract_sym,
            "strike": opt_strike,
            "option_type": opt_type,
            "entry_premium": opt_ltp,
            "sl_premium": opt_sl,
            "t1_premium": opt_t1,
            "t2_premium": opt_t2,
            "t3_premium": opt_runner,
            "no_chase_boundary": opt_no_chase,
            "lot_size": lot_sz,
            "expiry": resolved_exp,
            "expiry_date": resolved_exp,
        }
        if resolved_opt and resolved_opt.spread_details:
            act_plan["hedged_spread"] = resolved_opt.spread_details
            act_plan["strategy_type"] = resolved_opt.strategy_type

    alert_seg = (
        "FNO_INDEX"
        if is_index
        else ("FNO_STOCK" if (has_opt or lot_sz > 1 or stock_lot_size > 1) else "EQUITY")
    )
    phase_slot = get_session_phase_slot(now_dt)

    at_signals = ["AFTERNOON_THRUST", "VWAP_BREAKOUT" if is_bull_thrust else "VWAP_BREAKDOWN"]
    if is_tight_coil:
        at_signals.append("TIGHT_MIDDAY_COIL")
    if has_flow:
        at_signals.append("INSTITUTIONAL_FLOW_ALIGNED")

    metrics_dict: dict[str, Any] = {
        "setup": "AFTERNOON_THRUST",
        "signals": at_signals,
        "roc_momentum": roc_metric.to_dict() if roc_metric else None,
        "thrust_direction": direction,
        "session_phase": phase_slot,
        "cpr": cpr_gate.cpr_data if cpr_gate else {},
        "cpr_type": cpr_gate.cpr_type if cpr_gate else "NORMAL",
        "is_narrow_cpr": cpr_gate.is_narrow if cpr_gate else False,
        "is_wide_cpr": cpr_gate.is_wide if cpr_gate else False,
        "is_tight_midday_coil": is_tight_coil,
        "rvol": rvol_val,
        "session_high": session_high,
        "session_low": session_low,
        "midday_high": midday_high,
        "midday_low": midday_low,
        "no_chase_boundary": opt_no_chase if has_opt else resolved_no_chase,
        "spot_no_chase_boundary": resolved_no_chase,
        "target_1": opt_t1 if has_opt else t1_price,
        "target_2": opt_t2 if has_opt else t2_price,
        "target_3": opt_runner if has_opt else t3_price,
        "spot_invalidation_anchor": sl_price,
        "underlying_sl": sl_price,
        "underlying_symbol": clean_sym,
        "underlying_spot": ltp,
        "vwap": effective_vwap,
        "has_flow": has_flow,
        "obv_regime": obv_div,
        "dmi_triple_verdict": dmi_verdict,
        "chop_14": round(float(at_chop), 2) if at_chop is not None else None,
        "ema20_slope_atr": round(at_slope_atr, 4) if has_at_fb else None,
        "normalized_roc": round(at_norm_roc, 4) if has_at_fb else None,
        "feature_bus": dict(at_feats) if has_at_fb else {},
    }

    if has_opt and resolved_opt:
        metrics_dict["strategy_type"] = resolved_opt.strategy_type
        metrics_dict["vix_regime"] = resolved_opt.vix_regime
        metrics_dict["india_vix"] = resolved_opt.vix_value
        metrics_dict["execution_style_mandate"] = resolved_opt.execution_style_mandate
        if resolved_opt.spread_details:
            metrics_dict["hedged_spread"] = resolved_opt.spread_details

    is_live_opt = bool(opt_ltp and opt_ltp > 0.0)
    is_test = (os.environ.get("CHANAKYA_TESTING") == "1") or ("PYTEST_CURRENT_TEST" in os.environ)
    env_str = "TEST" if is_test else ("LIVE" if is_live_opt or ltp > 0 else "PAPER")

    return AutoAlert(
        alert_id=generate_alert_id(
            clean_sym,
            "AFTERNOON_THRUST",
            variant=f"{direction.lower()[:4]}-{phase_slot}",
        ),
        alert_type="AFTERNOON_THRUST",
        stage=stage,
        symbol=clean_sym,
        exchange="BFO"
        if clean_sym in ("SENSEX", "BANKEX")
        else ("NFO" if (is_index or has_opt) else "NSE"),
        direction=direction,
        headline=headline,
        summary=summary,
        ltp=opt_ltp if has_opt else ltp,
        trigger_level=opt_ltp if has_opt else ltp,
        target_level=opt_t1 if has_opt else t1_price,
        stop_loss=opt_sl if has_opt else sl_price,
        no_chase_boundary=opt_no_chase if has_opt else resolved_no_chase,
        spot_no_chase_boundary=resolved_no_chase if has_opt else None,
        strike=opt_strike if has_opt else None,
        option_type=opt_type if has_opt else None,
        contract_symbol=opt_contract_sym if has_opt else None,
        expiry_date=resolved_exp if has_opt else None,
        underlying_spot=ltp,
        option_premium=opt_ltp if has_opt else None,
        market_status="OPEN",
        is_live=is_live_opt if has_opt else True,
        environment=env_str,
        confidence=confidence_score,
        segment=alert_seg,
        preferred_vehicle=pref_vehicle,
        actionable_plan=act_plan,
        metrics=metrics_dict,
    )
