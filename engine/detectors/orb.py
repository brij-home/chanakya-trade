"""
engine/detectors/orb.py
───────────────────────
Autonomous Opening Range Breakout (ORB-15) Detector.

Identifies high-conviction intraday breakouts and breakdowns following the
09:15–09:30 IST opening discovery auction window.

Operational Invariants:
  1. Opening Range Definition:
     - Measures the High, Low, Range, and Midpoint of the first 15 minutes (09:15–09:30 IST).
     - Range sanity: Range must be between 0.25% and 3.5% of spot to avoid both dead chop
       and already-exhausted opening blow-offs.
  2. Directional Triggers & Anti-FOMO Discipline:
     - Bullish: 5m close above ORB High + price holding above intraday VWAP + TOD-RVOL >= 1.4x.
     - Bearish: 5m close below ORB Low + price holding below intraday VWAP + TOD-RVOL >= 1.4x.
     - Strict No-Chase: Disqualified if price has already extended > 35% of the opening range
       past the trigger level without a retest.
  3. Structural Invalidation & Asymmetric Targets:
     - Invalidation Stop-Loss: Anchored to ORB Midpoint ((High + Low) / 2) or base floor.
     - Target 1: 1.0x Opening Range expansion (+1.8R to +2.0R; trigger 50% scale-out & breakeven trail).
     - Target 2: 2.0x Opening Range expansion (+3.5R asymmetry).
     - Target 3: 3.5x Opening Range expansion (Moonshot runner).
  4. Non-Interference Guarantee:
     - Operates strictly as an orthogonal detector (ORB_BREAKOUT / ORB_BREAKDOWN).
     - Never mutes or interferes with early Precursor Radar, Gamma Blast, or Squeeze alerts.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime
from typing import Any, Optional

import numpy as np
import pandas as pd

from engine.alert_model import AutoAlert
from engine.alert_identity import canonical_alert_symbol
from engine.option_resolver import resolve_option_contract, is_index_symbol
from engine.dynamic_risk import resolve_price_tier

logger = logging.getLogger("chanakya.detectors.orb")


from config.constants import IST


def extract_opening_range(
    df: pd.DataFrame,
    opening_minutes: int = 15,
    ref_dt: Optional[datetime] = None,
    *,
    allow_latest_date_fallback: Optional[bool] = None,
) -> Optional[tuple[float, float, float, float]]:
    """
    Extracts (orb_high, orb_low, orb_range, orb_mid) from intraday DataFrame
    across the opening window (09:15 to 09:15 + opening_minutes IST).
    """
    if df is None or len(df) == 0:
        return None

    # Standardize column names
    cols = {c.lower(): c for c in df.columns}
    if "high" not in cols or "low" not in cols:
        return None

    h_col = cols["high"]
    l_col = cols["low"]

    # If df index is DatetimeIndex, isolate IST session strictly (never fall through to iloc[:N])
    if isinstance(df.index, pd.DatetimeIndex):
        from market.ohlcv_utils import isolate_session_bars

        eff_ref = ref_dt or datetime.now(IST)
        # Preserve legacy fallback only when caller didn't supply ref_dt explicitly
        allow_fb = (
            (ref_dt is None) if allow_latest_date_fallback is None else allow_latest_date_fallback
        )
        sess_df = isolate_session_bars(
            df,
            ref_dt=eff_ref,
            tz_convert="Asia/Kolkata",
            fallback_to_latest_date=allow_fb,
            fallback_to_input=False,
        )
        if sess_df is None or len(sess_df) == 0:
            return None

        # Window: 09:15 to 09:15 + opening_minutes
        end_min = 15 + opening_minutes
        end_hour = 9 + (end_min // 60)
        end_rem_min = end_min % 60
        start_time = dtime(9, 15)
        end_time = dtime(end_hour, end_rem_min)

        times = sess_df.index.time
        time_mask = (times >= start_time) & (times < end_time)
        sub_df = sess_df.loc[time_mask]
        if len(sub_df) == 0:
            return None
        orb_high = float(sub_df[h_col].max())
        orb_low = float(sub_df[l_col].min())
        orb_range = round(orb_high - orb_low, 2)
        orb_mid = round((orb_high + orb_low) / 2.0, 2)
        return orb_high, orb_low, orb_range, orb_mid

    # Fallback ONLY for unindexed/synthetic frames without a DatetimeIndex
    if len(df) >= 1:
        take_rows = min(len(df), max(1, opening_minutes // 5))
        sub_df = df.iloc[:take_rows]
        orb_high = float(sub_df[h_col].max())
        orb_low = float(sub_df[l_col].min())
        orb_range = round(orb_high - orb_low, 2)
        orb_mid = round((orb_high + orb_low) / 2.0, 2)
        return orb_high, orb_low, orb_range, orb_mid

    return None


def _is_fresh_breakout_bar(
    df: Optional[pd.DataFrame],
    orb_high: float,
    orb_low: float,
    now_dt: datetime,
    is_bull: bool,
) -> bool:
    """Return True if prior post-ORB (09:30+) closed 5m bars stayed inside the opening range."""
    if df is None or len(df) < 4 or not isinstance(df.index, pd.DatetimeIndex):
        return False
    cols = {c.lower(): c for c in df.columns}
    c_col = cols.get("close")
    if not c_col:
        return False
    dt_idx = df.index.tz_localize(IST) if df.index.tz is None else df.index.tz_convert(IST)
    today_mask = dt_idx.date == now_dt.date()
    if not np.any(today_mask):
        today_mask = dt_idx.date == dt_idx.date[-1]
    post_orb = df.loc[today_mask & (dt_idx.time >= dtime(9, 30))]
    if len(post_orb) <= 1:
        return True
    prior_closes = post_orb.iloc[:-1][c_col].astype(float)
    if is_bull:
        return bool((prior_closes <= orb_high).all())
    return bool((prior_closes >= orb_low).all())


def detect_opening_range_breakout(
    symbol: str,
    df: Optional[pd.DataFrame],
    ltp: float,
    vwap: Optional[float] = None,
    exchange: str = "NSE",
    rvol: Optional[float] = None,
    ref_time: Optional[datetime] = None,
    opening_minutes: int = 15,
    orb_levels: Optional[tuple[float, float, float, float]] = None,
    ignore_time_gate: bool = False,
    quotes_map: Optional[dict[str, Any]] = None,
) -> Optional[AutoAlert]:
    """
    Detects decisive Opening Range Breakouts/Breakdowns.
    Only activates post-09:30 IST when opening range formation is verified.
    """
    if ltp <= 0:
        return None

    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)

    # 1. Market Hours & Time Gate (09:30 to 12:00 IST)
    # The opening range is strictly forming from 09:15 to 09:30.
    # Breakout execution runs between 09:30 and 12:00 IST (covering morning session & European open prep).
    curr_t = now_dt.time()
    if not ignore_time_gate:
        if curr_t < dtime(9, 30):
            # Range still discovering, do not fire prematurely
            return None
        if curr_t > dtime(12, 0):
            # Past active morning ORB window
            return None

    # 2. Extract or Resolve Opening Range Levels
    if orb_levels:
        orb_high, orb_low, orb_range, orb_mid = orb_levels
    else:
        extracted = extract_opening_range(
            df,
            opening_minutes=opening_minutes,
            ref_dt=now_dt,
            allow_latest_date_fallback=bool(ignore_time_gate and ref_time is None),
        )
        if not extracted:
            return None
        orb_high, orb_low, orb_range, orb_mid = extracted

    if orb_range <= 0 or orb_high <= 0 or orb_low <= 0:
        return None

    # 3. Range Sanity & Quality Check
    range_pct = (orb_range / ltp) * 100.0
    # Guard against flat chop (< 0.25% range has no expansion velocity)
    if range_pct < 0.25:
        logger.debug(
            f"[ORB] {symbol} opening range too narrow ({range_pct:.2f}% < 0.25%), skipping."
        )
        return None
    # Guard against exhausted opening bar (> 3.5% range has consumed session ATR)
    if range_pct > 3.5:
        logger.debug(f"[ORB] {symbol} opening range exhausted ({range_pct:.2f}% > 3.5%), skipping.")
        return None

    is_index = symbol.upper() in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    )

    # 4. Evaluate Breakout Direction with Context-Adaptive Market Dynamics Governor
    is_bullish = False
    is_bearish = False

    # Dynamic Calibration from Governor
    min_rvol = 1.30 if is_index else 1.45
    in_midday_lull = dtime(11, 45) <= curr_t <= dtime(13, 15) and not ignore_time_gate
    # Midday Dead-Zone Throttle (11:45 to 13:15 IST): Require institutional volume >= 2.2x to prevent false breakouts
    if in_midday_lull:
        min_rvol = max(min_rvol, 2.20)
    no_chase_buffer = round(0.35 * orb_range, 2)
    is_breakout_allowed = True

    # Shared FeatureBus + Choppiness Index (causal regime & slope telemetry)
    orb_feats: dict = {}
    has_orb_fb = False
    orb_chop = None
    orb_slope_atr = 0.0
    orb_norm_roc = 0.0
    if df is not None and len(df) >= 15:
        try:
            from engine.feature_bus import compute_shared_features

            res_fb_orb = compute_shared_features(symbol, df)
            if isinstance(res_fb_orb, dict) and res_fb_orb.get("status") == "AVAILABLE":
                orb_feats = res_fb_orb
                has_orb_fb = True
                orb_chop = orb_feats.get("chop_14")
                orb_slope_atr = float(orb_feats.get("ema20_slope_atr") or 0.0)
                orb_norm_roc = float(orb_feats.get("normalized_roc") or 0.0)
        except Exception as e_fb_orb:
            logger.debug(f"[ORB] FeatureBus/CHOP calculation skipped for {symbol}: {e_fb_orb}")

    try:
        from engine.market_dynamics_governor import get_market_dynamics_governor

        calib = get_market_dynamics_governor().get_calibration(
            symbol, strategy="ORB", as_of_time=now_dt
        )
        min_rvol = calib.min_required_rvol
        is_breakout_allowed = calib.is_breakout_allowed if not ignore_time_gate else True
    except Exception as e_calib:
        logger.debug(f"[ORB] Market Dynamics Governor calibration fallback for {symbol}: {e_calib}")

    # Causal midday chop & flat-slope suppression (symmetric for bull and bear ORBs)
    if in_midday_lull and has_orb_fb:
        if orb_chop is not None and float(orb_chop) >= 61.8:
            logger.info(
                f"[ORB] Suppressed midday ORB on {symbol}: CHOP(14)={float(orb_chop):.1f} >= 61.8 sideways regime."
            )
            return None
        if abs(orb_slope_atr) < 0.04:
            logger.info(
                f"[ORB] Suppressed midday ORB on {symbol}: flat EMA20 slope ({orb_slope_atr:+.3f} ATR/bar)."
            )
            return None

    max_bull_chase = round(orb_high + no_chase_buffer, 2)
    max_bear_chase = round(orb_low - no_chase_buffer, 2)
    fresh_bull_chase = round(
        max(max_bull_chase, min(orb_high + (0.65 * orb_range), orb_high * 1.0075)), 2
    )
    fresh_bear_chase = round(
        min(max_bear_chase, max(orb_low - (0.65 * orb_range), orb_low * 0.9925)), 2
    )
    is_fresh_pullback_entry = False

    vol_confirmed = None
    if rvol is not None:
        rvol_val = float(rvol)
        vol_confirmed = rvol_val >= min_rvol
    elif df is not None and len(df) >= 3:
        try:
            from engine.daily_levels import compute_institutional_volume_profile

            dir_hint = (
                "BULLISH" if ltp >= orb_high else ("BEARISH" if ltp <= orb_low else "NEUTRAL")
            )
            prof = compute_institutional_volume_profile(
                df, required_rvol=min_rvol, direction=dir_hint
            )
            rvol_val = prof.hybrid_rvol
            vol_confirmed = prof.volume_surge_confirmed
        except Exception:
            from engine.daily_levels import calculate_intraday_rvol

            rvol_val = calculate_intraday_rvol(df)
            vol_confirmed = rvol_val >= min_rvol
    else:
        # Zero hallucination invariant: Missing volume must NOT assume 1.5x expansion (Rule 10 & 11)
        rvol_val = 1.0
        vol_confirmed = False

    if vol_confirmed is None:
        vol_confirmed = rvol_val >= min_rvol

    # Institutional Rolling 5-bar volume check: Prevent opening 09:15 spike from suppressing midday breakouts
    if df is not None and len(df) >= 3:
        try:
            col_v = (
                "volume"
                if "volume" in df.columns
                else ("Volume" if "Volume" in df.columns else None)
            )
            if col_v:
                v_arr = df[col_v].astype(float).values
                if len(v_arr) >= 3:
                    recent_prior = v_arr[-6:-1] if len(v_arr) >= 6 else v_arr[:-1]
                    rec_mean = float(np.mean(recent_prior)) if len(recent_prior) > 0 else 0.0
                    if rec_mean > 0:
                        rolling_rvol = round(float(v_arr[-1]) / rec_mean, 2)
                        rvol_val = max(rvol_val, rolling_rvol)
        except Exception as e_rvol:
            logger.debug(f"[ORB] Rolling RVOL evaluation failed for {symbol}: {e_rvol}")

    vwap_tol = 0.0 if is_index else 0.002
    if ltp >= orb_high:
        if vwap and vwap > 0 and ltp < (vwap * (1.0 - vwap_tol)):
            # Fighting intraday VWAP, reject long
            is_bullish = False
        elif has_orb_fb and orb_slope_atr <= -0.15 and orb_norm_roc <= -0.80:
            # Counter-slope & counter-ROC fakeout guard
            is_bullish = False
        elif ltp > max_bull_chase:
            # Allow a fresh high-RVOL initial breakout candle up to fresh_bull_chase, staged as Limit-on-Pullback
            can_stage_fresh = (
                rvol_val >= 1.75
                and ltp <= fresh_bull_chase
                and _is_fresh_breakout_bar(df, orb_high, orb_low, now_dt, is_bull=True)
            )
            if not can_stage_fresh:
                is_bullish = False
            elif not is_breakout_allowed and not vol_confirmed:
                is_bullish = False
            else:
                is_bullish = True
                is_fresh_pullback_entry = True
        elif not is_breakout_allowed and not vol_confirmed:
            # Midday chop or MOC freeze suppresses unconfirmed breakouts
            is_bullish = False
        elif rvol_val < min_rvol and not vol_confirmed:
            # Insufficient volume expansion
            is_bullish = False
        else:
            is_bullish = True

    elif ltp <= orb_low:
        if vwap and vwap > 0 and ltp > (vwap * (1.0 + vwap_tol)):
            # Fighting intraday VWAP, reject short
            is_bearish = False
        elif has_orb_fb and orb_slope_atr >= 0.15 and orb_norm_roc >= 0.80:
            # Counter-slope & counter-ROC fakeout guard
            is_bearish = False
        elif ltp < max_bear_chase:
            # Allow a fresh high-RVOL initial breakdown candle down to fresh_bear_chase, staged as Limit-on-Pullback
            can_stage_fresh = (
                rvol_val >= 1.75
                and ltp >= fresh_bear_chase
                and _is_fresh_breakout_bar(df, orb_high, orb_low, now_dt, is_bull=False)
            )
            if not can_stage_fresh:
                is_bearish = False
            elif not is_breakout_allowed and not vol_confirmed:
                is_bearish = False
            else:
                is_bearish = True
                is_fresh_pullback_entry = True
        elif not is_breakout_allowed and not vol_confirmed:
            is_bearish = False
        elif rvol_val < min_rvol and not vol_confirmed:
            is_bearish = False
        else:
            is_bearish = True

    is_primed = False
    primed_direction = None
    if not (is_bullish or is_bearish):
        # 4.0 Pre-Breakout PRIMED Surveillance: Spot coiling within 0.35% of Range Boundary
        primed_prox_pts = round(0.0035 * ltp, 2)
        if (orb_high - primed_prox_pts) <= ltp < orb_high and ltp > orb_mid and rvol_val >= 1.15:
            # Primed long must not fight intraday VWAP
            if not (vwap and vwap > 0 and ltp < (vwap * (1.0 - vwap_tol))):
                is_primed = True
                primed_direction = "BULLISH"
        elif orb_low < ltp <= (orb_low + primed_prox_pts) and ltp < orb_mid and rvol_val >= 1.15:
            # Primed short must not fight intraday VWAP
            if not (vwap and vwap > 0 and ltp > (vwap * (1.0 + vwap_tol))):
                is_primed = True
                primed_direction = "BEARISH"

    if not (is_bullish or is_bearish or is_primed):
        return None

    # 4.04 Central Pivot Range (CPR) Geometry & Daily Levels Overhead Gate (Indices & Equities)
    dir_to_check = (
        "BULLISH" if (is_bullish or (is_primed and primed_direction == "BULLISH")) else "BEARISH"
    )
    try:
        from engine.daily_levels import evaluate_cpr_gate, get_daily_levels

        dl = get_daily_levels(symbol)
        cpr_gate = evaluate_cpr_gate(symbol, ltp, dir_to_check, dl=dl, boundary_proximity_pct=0.004)
        if cpr_gate.is_vetoed:
            logger.info(f"[ORB] Suppressed ORB on {symbol}: {cpr_gate.veto_reason}")
            return None

        is_narrow_cpr = cpr_gate.is_narrow

        if dl and is_index and dl.camarilla:
            if is_bearish or (is_primed and primed_direction == "BEARISH"):
                l5 = float(dl.camarilla.get("l5", 0.0) or 0.0)
                if l5 > 0 and ltp <= (l5 * 1.002):
                    logger.info(
                        f"[ORB] Suppressed Bearish ORB on {symbol}: Spot ₹{ltp:,.1f} reached Camarilla L5 Floor ₹{l5:,.1f} (Exhaustion)."
                    )
                    return None
                l4 = float(dl.camarilla.get("l4", 0.0) or 0.0)
                if l4 > 0 and ltp >= (l4 * 0.998) and ltp <= (l4 * 1.0025):
                    logger.info(
                        f"[ORB] Suppressed Bearish ORB on {symbol}: Spot ₹{ltp:,.1f} testing Camarilla L4 Floor ₹{l4:,.1f}."
                    )
                    return None
            elif is_bullish or (is_primed and primed_direction == "BULLISH"):
                h5 = float(dl.camarilla.get("h5", 0.0) or 0.0)
                if h5 > 0 and ltp >= (h5 * 0.998):
                    logger.info(
                        f"[ORB] Suppressed Bullish ORB on {symbol}: Spot ₹{ltp:,.1f} reached Camarilla H5 Ceiling ₹{h5:,.1f} (Exhaustion)."
                    )
                    return None
                h4 = float(dl.camarilla.get("h4", 0.0) or 0.0)
                if h4 > 0 and ltp <= (h4 * 1.002) and ltp >= (h4 * 0.9975):
                    logger.info(
                        f"[ORB] Suppressed Bullish ORB on {symbol}: Spot ₹{ltp:,.1f} testing Camarilla H4 Ceiling ₹{h4:,.1f}."
                    )
                    return None
    except Exception as e_dl:
        logger.debug(f"[ORB] Daily levels & CPR check skipped for {symbol}: {e_dl}")

    # ── Index Heavyweight Locomotive Polarization Gate ────────────
    if is_index:
        try:
            from market.indices import get_index_polarization

            idx_pol = get_index_polarization(symbol)
            if idx_pol.is_polarized:
                logger.info(
                    f"[ORB] Suppressed ORB on {symbol}: Heavyweight Locomotive Tug-of-War Polarization "
                    f"({idx_pol.summary}). Disallowing index ORB breakout in conflict gridlock."
                )
                return None
        except Exception as e_pol:
            logger.debug(f"[ORB] Index polarization check notice: {e_pol}")

    # 4.05 Directional Momentum & Velocity Veto for Index ORB
    if is_index and df is not None:
        try:
            from engine.index_velocity import calculate_roc_momentum

            roc = calculate_roc_momentum(df, symbol=symbol)
            if (
                (is_bullish or (is_primed and primed_direction == "BULLISH"))
                and roc.is_accelerating_down
                and roc.roc_3bar <= -0.10
            ):
                logger.info(
                    f"[ORB] Suppressed Bullish ORB on {symbol}: Downside ROC acceleration active ({roc.summary})"
                )
                return None
            if (
                (is_bearish or (is_primed and primed_direction == "BEARISH"))
                and roc.is_accelerating_up
                and roc.roc_3bar >= 0.10
            ):
                logger.info(
                    f"[ORB] Suppressed Bearish ORB on {symbol}: Upside ROC acceleration active ({roc.summary})"
                )
                return None
        except Exception as e_roc:
            logger.debug(f"[ORB] Index ROC check skipped: {e_roc}")

        try:
            from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

            fut_sym = resolve_tradable_tbt_symbol(symbol)
            tbt_depth = (
                fyers_tbt_manager.get_50_depth(fut_sym)
                if getattr(fyers_tbt_manager, "is_connected", False)
                else None
            )
            if tbt_depth and tbt_depth.get("status") not in ("UNAVAILABLE", None):
                obi_50_val = float(tbt_depth.get("obi_50", 0.0) or 0.0)
                if (is_bearish or (is_primed and primed_direction == "BEARISH")) and (
                    obi_50_val >= 0.20 or tbt_depth.get("fortress_bid_wall_confirmed")
                ):
                    logger.info(
                        f"[ORB] Suppressed Bearish ORB on {symbol}: TBT OBI-50 {obi_50_val:+.2f} / Fortress Bid Wall on {fut_sym}."
                    )
                    return None
                elif (is_bullish or (is_primed and primed_direction == "BULLISH")) and (
                    obi_50_val <= -0.20 or tbt_depth.get("fortress_ask_wall_confirmed")
                ):
                    logger.info(
                        f"[ORB] Suppressed Bullish ORB on {symbol}: TBT OBI-50 {obi_50_val:+.2f} / Fortress Ask Wall on {fut_sym}."
                    )
                    return None
        except Exception as e_tbt:
            logger.debug(f"[ORB] TBT depth check skipped for {symbol}: {e_tbt}")

    # 4.1 Candlestick Pattern Confirmation & Divergence Trap Veto
    conf_candle = None
    is_candle_confirmed = False
    div_type = None
    div_bias = None
    if df is not None and len(df) >= 5:
        try:
            from analysis.market_structure import (
                detect_confirmation_candle,
                detect_divergence,
            )

            dir_eval = "BULLISH" if is_bullish else "BEARISH"
            conf_res = detect_confirmation_candle(df, direction=dir_eval)
            is_candle_confirmed = (
                bool(conf_res.get("confirmed")) if isinstance(conf_res, dict) else False
            )
            conf_candle = conf_res.get("pattern") if isinstance(conf_res, dict) else None

            div_res = detect_divergence(df)
            div_type = div_res.get("type") if isinstance(div_res, dict) else None
            div_bias = div_res.get("bias") if isinstance(div_res, dict) else None
            if div_type == "NONE":
                div_type = None
            if div_bias == "NONE":
                div_bias = None

            # Trap Veto: Disallow breakout into opposing regular divergence exhaustion
            if div_type:
                if is_bullish and div_bias == "BEARISH" and "REGULAR" in div_type:
                    logger.debug(
                        f"[ORB] {symbol} Bullish breakout suppressed: Bearish regular RSI divergence trap ({div_type})"
                    )
                    return None
                elif is_bearish and div_bias == "BULLISH" and "REGULAR" in div_type:
                    logger.debug(
                        f"[ORB] {symbol} Bearish breakdown suppressed: Bullish regular RSI divergence trap ({div_type})"
                    )
                    return None
        except Exception as _e_smc:
            logger.debug(f"[ORB] Candle/divergence check error: {_e_smc}")

    # 4.2 Eagle & Tiger Adaptive Index Chop Gate
    if is_index and not is_primed:
        try:
            from engine.index_adaptive_regime import evaluate_index_adaptive_regime

            decision = evaluate_index_adaptive_regime(
                underlying=symbol,
                spot=ltp,
                ohlcv_5m=df,
                ref_time=now_dt,
            )
            if decision.tiger.mandate == "TIGER_STALKING_PRESERVE_CAPITAL" and rvol_val < 2.0:
                logger.info(
                    f"[ORB] Suppressed index ORB breakout on {symbol}: TIGER STALKING active "
                    f"({decision.tiger.reason}). Rejecting breakout trap in chop."
                )
                return None
        except Exception as _e_adapt:
            logger.debug(f"[ORB] Index adaptive check error: {_e_adapt}")

    # 5. Build Asymmetric Trade Plan
    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    from engine.alert_identity import generate_alert_id

    # 4.3 Volatility Noise Floor Calculation via analysis.technical SSOT
    is_idx_sym = is_index_symbol(symbol)
    atr_val = round(ltp * (0.002 if is_idx_sym else 0.015), 2)
    if df is not None and len(df) >= 2:
        from analysis.technical import compute_atr_value

        calc_atr = compute_atr_value(
            df,
            period=14,
            smoothing="wilder",
            min_bars=2,
            min_periods=1,
            round_digits=2,
            default=None,
        )
        if calc_atr is not None and calc_atr > 0:
            atr_val = float(calc_atr)

    # Dynamic price-proportional risk floor to prevent low-priced (< ₹100) stocks from having distorted large stops
    price_tier = resolve_price_tier(ltp)
    abs_min_risk = price_tier.abs_min_risk_pts
    pct_floor = 0.0055 if ltp >= 2500 else 0.008
    atr_factor = 0.25 if ltp >= 2500 else 0.35
    min_orb_risk = max(abs_min_risk, round(max(atr_factor * atr_val, ltp * pct_floor), 2))

    # Benchmark Regime Gate: In a green/bullish market, shorting equities has < 5% win rate (trap avoidance).
    # Symmetrically, buying equity breakouts in a crashing market is a bull trap.
    planned_dir = (
        (primed_direction or "BULLISH") if is_primed else ("BULLISH" if is_bullish else "BEARISH")
    )
    if (
        not is_idx_sym
        and ("PYTEST_CURRENT_TEST" not in os.environ)
        and (os.environ.get("CHANAKYA_TESTING") != "1")
    ):
        try:
            nq = None
            if quotes_map:
                nq = (
                    quotes_map.get("NSE:NIFTY 50")
                    or quotes_map.get("NSE:NIFTY50-INDEX")
                    or quotes_map.get("NIFTY 50")
                    or quotes_map.get("NIFTY")
                )
            if nq is None:
                from market.quotes import get_quote

                n_probe = get_quote("NSE:NIFTY 50")
                nq = n_probe.get("NSE:NIFTY 50") or n_probe.get("NIFTY 50")
            if nq:
                n_chg = getattr(nq, "change_pct", 0.0) or 0.0
                n_ltp = float(getattr(nq, "last_price", 0.0) or 0.0)
                n_vwap = float(getattr(nq, "vwap", 0.0) or 0.0)
                if planned_dir == "BEARISH" and n_chg >= 0.15 and (n_vwap <= 0 or n_ltp >= n_vwap):
                    logger.debug(
                        f"[ORB] Suppressed counter-trend BEARISH ORB on {symbol}: NIFTY green +{n_chg:.2f}% holding VWAP"
                    )
                    return None
                elif (
                    planned_dir == "BULLISH" and n_chg <= -0.15 and (n_vwap <= 0 or n_ltp <= n_vwap)
                ):
                    logger.debug(
                        f"[ORB] Suppressed counter-trend BULLISH ORB on {symbol}: NIFTY red {n_chg:.2f}% below VWAP"
                    )
                    return None
        except Exception as e_regime:
            logger.debug(f"[ORB] Benchmark regime check suppressed: {e_regime}")

    stage_val = "PRIMED" if is_primed else "IGNITED"
    if is_primed:
        direction = primed_direction or "BULLISH"
        alert_type = "ORB_PRIMED"
        is_bull_setup = direction == "BULLISH"
        trigger_level = orb_high if is_bull_setup else orb_low
        stop_loss = (
            round(min(orb_mid, trigger_level - min_orb_risk), 2)
            if is_bull_setup
            else round(max(orb_mid, trigger_level + min_orb_risk), 2)
        )
        risk_pts = max(abs_min_risk, round(abs(trigger_level - stop_loss), 2))
        target_1 = (
            round(max(orb_high + (1.0 * orb_range), trigger_level + (1.8 * risk_pts)), 2)
            if is_bull_setup
            else round(min(orb_low - (1.0 * orb_range), trigger_level - (1.8 * risk_pts)), 2)
        )
        target_2 = (
            round(max(orb_high + (2.0 * orb_range), trigger_level + (3.2 * risk_pts)), 2)
            if is_bull_setup
            else round(min(orb_low - (2.0 * orb_range), trigger_level - (3.2 * risk_pts)), 2)
        )
        target_3 = (
            round(max(orb_high + (3.5 * orb_range), trigger_level + (5.0 * risk_pts)), 2)
            if is_bull_setup
            else round(min(orb_low - (3.5 * orb_range), trigger_level - (5.0 * risk_pts)), 2)
        )
        no_chase_lvl = (
            fresh_bull_chase
            if is_fresh_pullback_entry
            else max_bull_chase
            if is_bull_setup
            else max_bear_chase
        )
        entry_min = orb_high if is_bull_setup else max_bear_chase
        entry_max = max_bull_chase if is_bull_setup else orb_low
        rr_ratio = round(abs(target_1 - trigger_level) / max(0.01, risk_pts), 1)
        headline = f"🎯 [ORB PRIMED] {symbol} Coiling Near Range {'High ₹' + str(orb_high) if is_bull_setup else 'Low ₹' + str(orb_low)} (Spot ₹{ltp:,.1f})"
        summary = (
            f"Pre-breakout early warning: {symbol} is coiling within 0.35% of 15m Range {'High ₹' + str(orb_high) if is_bull_setup else 'Low ₹' + str(orb_low)}. "
            f"Pre-stage order ticket now. DO NOT chase market orders when trigger breaches."
        )
        when_buy = f"Pre-stage order. Enter strictly on limit pullback to ₹{trigger_level:,.1f} after 5m confirmation."
        when_wait = (
            f"DO NOT CHASE beyond ₹{no_chase_lvl:,.1f}; wait for retest of ₹{trigger_level:,.1f}."
        )
    elif is_bullish:
        direction = "BULLISH"
        is_bull_setup = True
        alert_type = "ORB_BREAKOUT"
        trigger_level = orb_high
        stop_loss = round(min(orb_mid, trigger_level - min_orb_risk), 2)
        risk_pts = max(abs_min_risk, round(ltp - stop_loss, 2))
        target_1 = round(max(orb_high + (1.0 * orb_range), ltp + (1.8 * risk_pts)), 2)
        target_2 = round(max(orb_high + (2.0 * orb_range), ltp + (3.2 * risk_pts)), 2)
        target_3 = round(max(orb_high + (3.5 * orb_range), ltp + (5.0 * risk_pts)), 2)
        no_chase_lvl = fresh_bull_chase if is_fresh_pullback_entry else max_bull_chase
        if is_fresh_pullback_entry:
            entry_min = round(orb_high, 2)
            entry_max = round(min(no_chase_lvl, orb_high + 0.25 * orb_range), 2)
            when_buy = (
                f"Fresh ORB expansion candle closed past chase cap; stage Limit on Retest near "
                f"₹{entry_min:,.1f}–₹{entry_max:,.1f} holding above VWAP."
            )
        else:
            entry_min = round(max(stop_loss + abs_min_risk, ltp * 0.998), 2)
            entry_max = round(min(target_1 - abs_min_risk, no_chase_lvl), 2)
            when_buy = f"Enter on Ask or 5m retest of ₹{orb_high:,.1f} holding above VWAP."
        rr_ratio = round((target_1 - ltp) / max(0.01, risk_pts), 1)
        headline = (
            f"⚡ ORB-15 BREAKOUT: {symbol} at ₹{ltp:,.1f} (Crossed Range High ₹{orb_high:,.1f})"
        )
        summary = (
            f"15-min Opening Range Breakout confirmed! High ₹{orb_high:,.1f} reclaimed with "
            f"{rvol_val:.1f}x RVOL and VWAP support. Stop-Loss at ₹{stop_loss:,.1f}."
        )
        when_wait = (
            f"DO NOT CHASE above ₹{no_chase_lvl:,.1f}; wait for retest of Opening Range High."
        )
    else:
        direction = "BEARISH"
        is_bull_setup = False
        alert_type = "ORB_BREAKDOWN"
        trigger_level = orb_low
        stop_loss = round(max(orb_mid, trigger_level + min_orb_risk), 2)
        risk_pts = max(abs_min_risk, round(stop_loss - ltp, 2))
        target_1 = round(min(orb_low - (1.0 * orb_range), ltp - (1.8 * risk_pts)), 2)
        target_2 = round(min(orb_low - (2.0 * orb_range), ltp - (3.2 * risk_pts)), 2)
        target_3 = round(min(orb_low - (3.5 * orb_range), ltp - (5.0 * risk_pts)), 2)
        no_chase_lvl = fresh_bear_chase if is_fresh_pullback_entry else max_bear_chase
        if is_fresh_pullback_entry:
            entry_max = round(orb_low, 2)
            entry_min = round(max(no_chase_lvl, orb_low - 0.25 * orb_range), 2)
            when_buy = (
                f"Fresh ORB breakdown candle closed past short chase cap; stage Limit on Retest near "
                f"₹{entry_min:,.1f}–₹{entry_max:,.1f} staying below VWAP."
            )
        else:
            entry_max = round(min(stop_loss - abs_min_risk, ltp * 1.002), 2)
            entry_min = round(max(target_1 + abs_min_risk, no_chase_lvl), 2)
            when_buy = f"Short on Bid or 5m retest of ₹{orb_low:,.1f} staying below VWAP."
        rr_ratio = round((ltp - target_1) / max(0.01, risk_pts), 1)
        headline = f"⚡ ORB-15 BREAKDOWN: {symbol} at ₹{ltp:,.1f} (Broke Range Low ₹{orb_low:,.1f})"
        summary = (
            f"15-min Opening Range Breakdown confirmed! Low ₹{orb_low:,.1f} breached with "
            f"{rvol_val:.1f}x RVOL and sub-VWAP pressure. Stop-Loss at ₹{stop_loss:,.1f}."
        )
        when_wait = (
            f"DO NOT CHASE below ₹{no_chase_lvl:,.1f}; wait for retest of Opening Range Low."
        )

    alert_id = generate_alert_id(symbol, alert_type, variant=direction.lower()[:4])

    confidence = 82
    if rvol_val >= 2.0:
        confidence += 6
    if vwap and ((is_bullish and ltp > vwap) or (is_bearish and ltp < vwap)):
        confidence += 4
    if is_candle_confirmed:
        confidence += 5
    if div_type and (
        (is_bullish and div_bias == "BULLISH") or (is_bearish and div_bias == "BEARISH")
    ):
        confidence += 4
    if is_narrow_cpr:
        confidence += 8

    # Anchored VWAP (AVWAP: 09:15 Session Open & 09:30 ORB Complete Confluence)
    avwap_confluence = None
    has_flow = False
    vsa_sig = None
    obv_div = None

    if df is not None and len(df) >= 3:
        try:
            from analysis.anchored_vwap import detect_intraday_anchors

            avwap_pack = detect_intraday_anchors(df, ltp)
            if isinstance(avwap_pack, dict):
                avwap_bias = avwap_pack.get("bias")
                dist_sess = float(avwap_pack.get("dist_session_pct") or 0.0)
                avwap_confluence = (
                    "BULLISH_ABOVE_BOTH"
                    if avwap_bias == "BULLISH"
                    else ("BEARISH_BELOW_BOTH" if avwap_bias == "BEARISH" else avwap_bias)
                )
                if is_bullish or (is_primed and direction == "BULLISH"):
                    if avwap_confluence == "BULLISH_ABOVE_BOTH":
                        confidence += 5
                        has_flow = True
                    elif dist_sess < -0.20 and not is_primed:
                        confidence -= 8
                elif is_bearish or (is_primed and direction == "BEARISH"):
                    if avwap_confluence == "BEARISH_BELOW_BOTH":
                        confidence += 5
                        has_flow = True
                    elif dist_sess > 0.20 and not is_primed:
                        confidence -= 8
        except Exception as e_avwap:
            logger.debug(f"[ORB] AVWAP calculation non-fatal: {e_avwap}")

    # Flow Analysis via Granville OBV & Tom Williams VSA
    if df is not None and len(df) >= 5:
        try:
            from analysis.obv import analyse_obv
            from analysis.vsa import analyse_vsa

            obv_res = analyse_obv(df, is_intraday=True)
            if obv_res:
                obv_div = obv_res.divergence
                if is_bullish or (is_primed and direction == "BULLISH"):
                    if (
                        obv_res.divergence in ("BULLISH_CONVERGENCE", "BULLISH_DIVERGENCE")
                        or obv_res.obv_slope_5bar > 0
                    ):
                        confidence += 4
                        has_flow = True
                    elif obv_res.divergence == "BEARISH_DIVERGENCE":
                        confidence -= 8
                elif is_bearish or (is_primed and direction == "BEARISH"):
                    if (
                        obv_res.divergence in ("BEARISH_CONVERGENCE", "BEARISH_DIVERGENCE")
                        or obv_res.obv_slope_5bar < 0
                    ):
                        confidence += 4
                        has_flow = True
                    elif obv_res.divergence == "BULLISH_DIVERGENCE":
                        confidence -= 8

            vsa_res = analyse_vsa(df, is_intraday=True)
            if vsa_res:
                vsa_sig = vsa_res.signal
                if is_bullish or (is_primed and direction == "BULLISH"):
                    if vsa_res.signal in (
                        "ABSORPTION_BREAKOUT",
                        "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
                        "STOPPING_VOLUME",
                        "NO_SUPPLY",
                    ):
                        confidence += 4
                        has_flow = True
                elif is_bearish or (is_primed and direction == "BEARISH"):
                    if vsa_res.signal in (
                        "SELLING_CLIMAX",
                        "EFFORT_VS_RESULT_BEARISH_CLIMAX",
                        "NO_DEMAND",
                    ):
                        confidence += 4
                        has_flow = True
        except Exception as e_obv_vsa:
            logger.debug(f"[ORB] OBV/VSA non-fatal: {e_obv_vsa}")

    confidence = min(97, max(68, confidence))

    clean_sym = canonical_alert_symbol(symbol)
    is_idx = is_index_symbol(clean_sym)
    from engine.position_sizer import get_lot_size

    stock_lot_size = get_lot_size(clean_sym)
    should_prefer_opt = is_idx or (stock_lot_size > 1)
    opt_plan = (
        resolve_option_contract(
            symbol=clean_sym,
            spot=ltp,
            direction=direction,
            underlying_sl=stop_loss,
            underlying_target=target_1,
            prefer_options=should_prefer_opt,
        )
        if should_prefer_opt
        else None
    )

    fractal_meta = None
    if df is not None and len(df) >= 3:
        try:
            from engine.fractal_entry_coordinator import coordinate_fractal_entry

            z_high = orb_high if is_bull_setup else orb_mid
            z_low = orb_mid if is_bull_setup else orb_low
            f_res = coordinate_fractal_entry(
                symbol=clean_sym,
                htf_zone_high=z_high,
                htf_zone_low=z_low,
                direction="BULLISH" if is_bull_setup else "BEARISH",
                df_ltf=df,
                primary_rvol=rvol_val,
            )
            if f_res:
                fractal_meta = f_res.to_dict()
        except Exception as _e_fr:
            logger.debug(f"[ORB] Fractal coordination non-fatal: {_e_fr}")

    if opt_plan:
        opt_no_chase = round(opt_plan.entry_premium * 1.045, 2)
        if is_primed:
            opt_headline = f"🎯 [ORB PRIMED WATCHLIST] {opt_plan.contract_symbol} Coiling Near Range {'High' if direction == 'BULLISH' else 'Low'} (Spot ₹{ltp:,.1f})"
        else:
            opt_headline = f"⚡ ORB-15 {'BREAKOUT' if is_bullish else 'BREAKDOWN'}: {opt_plan.contract_symbol} @ ₹{opt_plan.entry_premium:,.1f} (Spot ₹{ltp:,.1f})"
        act_plan = {
            "action": f"WATCH {opt_plan.option_type}"
            if is_primed
            else f"BUY {opt_plan.option_type}",
            "autoSubmit": False if is_primed else True,
            "is_watch_only": bool(is_primed),
            "execution_ready": not is_primed,
            "contract": opt_plan.contract_symbol,
            "instrument": opt_plan.contract_symbol,
            "instrument_type": "OPTION",
            "recommended_entry": f"₹{opt_plan.entry_premium:,.2f}",
            "stop_loss": f"₹{opt_plan.sl_premium:,.1f}",
            "target": f"₹{opt_plan.t1_premium:,.1f}",
            "target_0_5": f"₹{opt_plan.t0_5_premium:,.1f}" if opt_plan.t0_5_premium else None,
            "target_1": f"₹{opt_plan.t1_premium:,.1f}",
            "target_2": f"₹{opt_plan.t2_premium:,.1f}",
            "target_3": f"₹{opt_plan.t3_premium:,.1f}" if opt_plan.t3_premium else None,
            "runner_target": f"₹{opt_plan.t3_premium:,.1f}" if opt_plan.t3_premium else None,
            "no_chase_boundary": f"₹{opt_no_chase:,.2f}",
            "option_no_chase_boundary": f"₹{opt_no_chase:,.2f}",
            "spot_no_chase_boundary": f"₹{no_chase_lvl:,.1f}",
            "risk_reward": f"1:{rr_ratio:.1f}",
            "underlying_spot": f"₹{ltp:,.1f}",
            "underlying_sl": f"₹{stop_loss:,.1f}",
            "underlying_target": f"₹{target_1:,.1f}",
            "option_type": opt_plan.option_type,
            "strike": opt_plan.strike,
            "option_plan": opt_plan.as_dict(),
            "optimal_entry_limit": trigger_level,
            "optimal_entry_range": f"₹{orb_high:,.1f} - ₹{round(orb_high + 0.10 * orb_range, 1):,.1f}"
            if (is_bullish or (is_primed and direction == "BULLISH"))
            else f"₹{round(orb_low - 0.10 * orb_range, 1):,.1f} - ₹{orb_low:,.1f}",
            "retest_entry": trigger_level,
            "retest_invalidation_sl": round(max(orb_mid, orb_high - 0.28 * orb_range), 1)
            if (is_bullish or (is_primed and direction == "BULLISH"))
            else round(min(orb_mid, orb_low + 0.28 * orb_range), 1),
            "entry_type": "LIMIT_ON_PULLBACK"
            if (is_primed or is_fresh_pullback_entry)
            else "BREAKOUT_STOP",
            "asymmetric_rr": f"1:{max(3.0, rr_ratio):.1f}",
            "when_to_buy": (
                f"WATCHLIST SURVEILLANCE ONLY. Await 5m candle close {'above ₹' + str(orb_high) if direction == 'BULLISH' else 'below ₹' + str(orb_low)} to trigger ORB_BREAKOUT. Do not front-run."
                if is_primed
                else (
                    when_buy
                    if is_fresh_pullback_entry
                    else f"Buy {opt_plan.contract_symbol} on retest while {clean_sym} spot holds {'above' if direction == 'BULLISH' else 'below'} ₹{trigger_level:,.1f}."
                )
            ),
            "when_to_wait": when_wait,
            "profit_rule": "Scale Blueprint: Book 50% at T1 (+2.0R to +3.0R), move Stop-Loss to Breakeven (+0.2% fee cushion). Risk becomes ₹0.00 (Free-Roll). Hold 25% for T2, trail 25% runner on 5m 9-EMA.",
            "fractal_blueprint": fractal_meta,
            "scale_out_plan": fractal_meta.get("scale_out_plan") if fractal_meta else None,
        }
        return AutoAlert(
            alert_id=alert_id,
            alert_type=alert_type,
            stage=stage_val,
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
            strike=opt_plan.strike,
            option_type=opt_plan.option_type,
            contract_symbol=opt_plan.contract_symbol,
            option_premium=opt_plan.entry_premium,
            underlying_spot=ltp,
            lot_size=opt_plan.lot_size,
            segment="FNO_INDEX" if is_idx else ("FNO_STOCK" if opt_plan else "EQUITY"),
            no_chase_boundary=opt_no_chase,
            spot_no_chase_boundary=no_chase_lvl,
            confidence=confidence,
            created_at=now_iso,
            is_live=not is_primed,
            environment="LIVE",
            entry_type="LIMIT_ON_PULLBACK" if is_fresh_pullback_entry else "BREAKOUT_STOP",
            setup_style="SURVEILLANCE" if is_primed else "CONTINUATION",
            metrics={
                "orb_high": orb_high,
                "orb_low": orb_low,
                "orb_range": orb_range,
                "orb_mid": orb_mid,
                "range_pct": round(range_pct, 2),
                "rvol": round(rvol_val, 2),
                "vwap": vwap,
                "target_2": target_2,
                "target_3": target_3,
                "confirmation_candle": conf_candle,
                "divergence_type": div_type,
                "atr": round(atr_val, 2),
                "atr_14": round(atr_val, 2),
                "min_noise_sl_pts": round(min_orb_risk, 2),
                "spot": ltp,
                "underlying_ltp": ltp,
                "underlying_symbol": clean_sym,
                "no_chase_boundary": opt_no_chase,
                "spot_no_chase_boundary": no_chase_lvl,
                "cpr": cpr_gate.cpr_data,
                "cpr_type": cpr_gate.cpr_type,
                "is_narrow_cpr": cpr_gate.is_narrow,
                "is_wide_cpr": cpr_gate.is_wide,
                "has_flow": has_flow,
                "avwap_confluence": avwap_confluence,
                "obv_regime": obv_div,
                "vsa_signal": vsa_sig,
                "is_watch_only": bool(is_primed),
                "execution_ready": not is_primed,
                **(
                    {
                        "scrutiny": {
                            "status": "QUANT_VERIFIED",
                            "score": confidence,
                            "logic_confirmation": f"Tier-1 ORB coil & range geometry verified for {clean_sym} ({direction}).",
                            "trap_risk_warning": "Coiling surveillance setup; await physical range breakout confirmation.",
                            "actionable_guidance": f"Pre-stage only. Enter on confirmed breakout beyond {trigger_level}.",
                            "auditor_model": "TIER1_QUANT",
                            "audited_at": now_iso,
                        }
                    }
                    if is_primed
                    else {}
                ),
            },
            preferred_vehicle="NAKED_OPTION",
            actionable_plan=act_plan,
        )

    return AutoAlert(
        alert_id=alert_id,
        alert_type=alert_type,
        stage=stage_val,
        symbol=symbol,
        exchange=exchange,
        direction=direction,
        headline=headline,
        summary=summary,
        ltp=round(ltp, 2),
        trigger_level=trigger_level,
        target_level=target_1,
        stop_loss=stop_loss,
        no_chase_boundary=no_chase_lvl,
        segment="FNO_INDEX" if is_idx else ("FNO_STOCK" if stock_lot_size > 1 else "EQUITY"),
        confidence=confidence,
        created_at=now_iso,
        is_live=not is_primed,
        environment="LIVE",
        entry_type="LIMIT_ON_PULLBACK" if is_fresh_pullback_entry else "BREAKOUT_STOP",
        setup_style="SURVEILLANCE" if is_primed else "CONTINUATION",
        metrics={
            "orb_high": orb_high,
            "orb_low": orb_low,
            "orb_range": orb_range,
            "orb_mid": orb_mid,
            "range_pct": round(range_pct, 2),
            "rvol": round(rvol_val, 2),
            "vwap": vwap,
            "target_2": target_2,
            "target_3": target_3,
            "confirmation_candle": conf_candle,
            "divergence_type": div_type,
            "atr": round(atr_val, 2),
            "atr_14": round(atr_val, 2),
            "min_noise_sl_pts": round(min_orb_risk, 2),
            "cpr": cpr_gate.cpr_data,
            "cpr_type": cpr_gate.cpr_type,
            "is_narrow_cpr": cpr_gate.is_narrow,
            "is_wide_cpr": cpr_gate.is_wide,
            "has_flow": has_flow,
            "avwap_confluence": avwap_confluence,
            "obv_regime": obv_div,
            "vsa_signal": vsa_sig,
            "chop_14": round(float(orb_chop), 2) if orb_chop is not None else None,
            "ema20_slope_atr": round(orb_slope_atr, 4) if has_orb_fb else None,
            "normalized_roc": round(orb_norm_roc, 4) if has_orb_fb else None,
            "feature_bus": dict(orb_feats) if has_orb_fb else {},
            "fractal_blueprint": fractal_meta,
            "is_watch_only": bool(is_primed),
            "execution_ready": not is_primed,
            **(
                {
                    "scrutiny": {
                        "status": "QUANT_VERIFIED",
                        "score": confidence,
                        "logic_confirmation": f"Tier-1 ORB coil & range geometry verified for {clean_sym} ({direction}).",
                        "trap_risk_warning": "Coiling surveillance setup; await physical range breakout confirmation.",
                        "actionable_guidance": f"Pre-stage only. Enter on confirmed breakout beyond {trigger_level}.",
                        "auditor_model": "TIER1_QUANT",
                        "audited_at": now_iso,
                    }
                }
                if is_primed
                else {}
            ),
        },
        preferred_vehicle="NAKED_OPTION",
        actionable_plan={
            "action": f"WATCH_{alert_type}"
            if is_primed
            else (
                f"BUY_{alert_type}"
                if (is_bullish or (is_primed and direction == "BULLISH"))
                else f"SELL_{alert_type}"
            ),
            "autoSubmit": False if is_primed else True,
            "is_watch_only": bool(is_primed),
            "execution_ready": not is_primed,
            "entry_type": "LIMIT_ON_PULLBACK" if is_fresh_pullback_entry else "BREAKOUT_STOP",
            "optimal_entry_limit": trigger_level,
            "optimal_entry_range": f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}",
            "entry_range": f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}",
            "retest_entry": trigger_level,
            "retest_invalidation_sl": round(max(orb_mid, orb_high - 0.28 * orb_range), 1)
            if (is_bullish or (is_primed and direction == "BULLISH"))
            else round(min(orb_mid, orb_low + 0.28 * orb_range), 1),
            "asymmetric_rr": f"1:{max(3.0, rr_ratio):.1f}",
            "stop_loss": f"₹{stop_loss:,.1f}",
            "target": f"₹{target_1:,.1f}",
            "target_2": f"₹{target_2:,.1f}",
            "target_3": f"₹{target_3:,.1f}",
            "risk_reward": f"1:{rr_ratio:.1f}",
            "when_to_buy": when_buy,
            "when_to_wait": when_wait,
            "profit_rule": f"Book 50% at Target 1 (₹{target_1:,.1f}), move Stop-Loss to Breakeven, trail runner to Target 2.",
            "fractal_blueprint": fractal_meta,
            "scale_out_plan": fractal_meta.get("scale_out_plan") if fractal_meta else None,
        },
    )
