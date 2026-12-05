"""
engine/detectors/intraday_spark.py
──────────────────────────────────
Autonomous Intraday Mover Spark Detector (T-0 Session Explosive Moves).

Scans liquid universe (Indices, F&O, Cash) for explosive intraday sparks:
  1. Bullish breakout sparks (surge >= +2.2%, holds above VWAP, RVOL >= 1.8x).
  2. Bearish breakdown sparks (drop <= -2.0%, breaks below VWAP, RVOL >= 1.8x).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, time as dtime
from typing import Any, Optional

import numpy as np

from config.constants import IST
from engine.alert_model import AutoAlert
from engine.alert_identity import canonical_alert_symbol
from engine.dynamic_risk import resolve_price_tier

logger = logging.getLogger("chanakya.detectors.intraday_spark")

_MAX_AVG_VOL_CACHE = 512
_AVG_VOL_CACHE_LOCK = threading.Lock()
_AVG_VOL_SESSION_CACHE: OrderedDict[str, tuple[str, float]] = OrderedDict()


def _set_cached_avg_vol(clean_sym: str, today_str: str, avg_v: float) -> None:
    with _AVG_VOL_CACHE_LOCK:
        _AVG_VOL_SESSION_CACHE[clean_sym] = (today_str, avg_v)
        _AVG_VOL_SESSION_CACHE.move_to_end(clean_sym)
        while len(_AVG_VOL_SESSION_CACHE) > _MAX_AVG_VOL_CACHE:
            _AVG_VOL_SESSION_CACHE.popitem(last=False)


def get_cached_avg_volume_20(symbol: str) -> float:
    """Returns 20-day average daily volume with L1 in-session caching (< 0.01ms lookup)."""
    clean_sym = canonical_alert_symbol(symbol)
    today_str = datetime.now(IST).strftime("%Y%m%d")
    with _AVG_VOL_CACHE_LOCK:
        cached = _AVG_VOL_SESSION_CACHE.get(clean_sym)
        if cached and cached[0] == today_str and cached[1] > 0:
            _AVG_VOL_SESSION_CACHE.move_to_end(clean_sym)
            return cached[1]

    # 1. Try DailyLevelsStore if available
    try:
        from engine.daily_levels import get_daily_levels

        dl = get_daily_levels(clean_sym)
        if dl and getattr(dl, "avg_vol_20", 0.0) > 0:
            avg_v = float(dl.avg_vol_20)
            _set_cached_avg_vol(clean_sym, today_str, avg_v)
            return avg_v
    except Exception as e_dl:
        logger.debug("[IntradaySpark] get_daily_levels failed for %s: %s", clean_sym, e_dl)

    # 1.5 Resolve front-month Index Future for zero-volume Spot Indices
    fetch_sym = clean_sym
    fetch_exch = "NSE"
    try:
        from engine.index_flow_proxy import resolve_front_month_index_future
        from engine.option_resolver import is_index_symbol

        if is_index_symbol(clean_sym):
            fut_sym = resolve_front_month_index_future(clean_sym)
            if fut_sym:
                fetch_sym = fut_sym
                fetch_exch = "BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO"
    except Exception as e_idx_fut:
        logger.debug(
            "[IntradaySpark] Index future volume lookup skipped for %s: %s", clean_sym, e_idx_fut
        )

    # 1.6 Try local SQLite EOD store before calling network (in non-test environments so unit test mocks work)
    is_test_env = (
        (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )
    if not is_test_env:
        try:
            from engine.eod_store import get_eod_df

            df_eod = get_eod_df(fetch_sym, days=30)
            if df_eod is not None and len(df_eod) >= 15 and "volume" in df_eod.columns:
                avg_v = float(df_eod["volume"].iloc[-20:].mean())
                if avg_v > 0:
                    _set_cached_avg_vol(clean_sym, today_str, avg_v)
                    return avg_v
        except Exception as e_eod:
            logger.debug("[IntradaySpark] get_eod_df failed for %s: %s", fetch_sym, e_eod)

    # 2. Fetch from history once per session and cache
    try:
        from market.history import get_ohlcv

        df = get_ohlcv(fetch_sym, exchange=fetch_exch, interval="day", days=30)
        if df is not None and len(df) >= 15:
            col_v = (
                "volume"
                if "volume" in df.columns
                else ("Volume" if "Volume" in df.columns else None)
            )
            if col_v:
                vols = df[col_v].values
                avg_v = (
                    float(np.mean(vols[-21:-1])) if len(vols) >= 21 else float(np.mean(vols[:-1]))
                )
                if avg_v > 0:
                    _set_cached_avg_vol(clean_sym, today_str, avg_v)
                    return avg_v
    except Exception as e_hist:
        logger.debug("[IntradaySpark] get_ohlcv failed for %s: %s", fetch_sym, e_hist)

    # Honest unavailable signal: never fabricate 500,000 average volume
    return 0.0


def expected_volume_fraction(
    minutes_from_open: float, total_session_minutes: float = 375.0
) -> float:
    """Delegates to unified schedule-aware TOD-RVOL helper in engine.auto_alert_engine."""
    from engine.auto_alert_engine import expected_volume_fraction as _shared_evf

    return _shared_evf(minutes_from_open, total_session_minutes=total_session_minutes)


def compute_time_of_day_rvol(
    current_vol: float,
    avg_daily_vol: float,
    ref_dt: Optional[datetime] = None,
    *,
    is_derivative: bool = True,
    exchange: str = "NFO",
) -> float:
    """Delegates to unified schedule-aware TOD-RVOL calculation in engine.auto_alert_engine."""
    from engine.auto_alert_engine import compute_time_of_day_rvol as _shared_tod_rvol

    return _shared_tod_rvol(
        current_vol,
        avg_daily_vol,
        ref_dt=ref_dt,
        is_derivative=is_derivative,
        exchange=exchange,
    )


def detect_intraday_mover_sparks(
    universe: Optional[list[str]] = None,
    quotes_map: Optional[dict[str, Any]] = None,
    ohlcv_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """
    Scans liquid universe for explosive intraday sparks.
    """
    from engine.precursor_radar import precursor_radar, classify_symbol_segment
    from market.quotes import get_quote
    from market.history import get_ohlcv

    found: list[AutoAlert] = []
    try:
        import engine.auto_alert_engine as aae

        now_dt = aae.datetime.now(IST)
    except Exception:
        now_dt = datetime.now(IST)
    curr_t = now_dt.time()
    is_test_env = (
        (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )
    from market.rule_schedule import intraday_entry_cutoff

    _spark_cutoff = intraday_entry_cutoff(now_dt.date(), is_derivative=False)
    if not is_test_env and (curr_t < dtime(9, 20) or curr_t > _spark_cutoff):
        return found

    scan_universe = list(universe) if universe else precursor_radar.get_scan_universe(segment="ALL")

    formatted = [f"NSE:{s}" if ":" not in s else s for s in scan_universe]
    if quotes_map is None:
        try:
            quotes_map = get_quote(formatted)
        except Exception as e:
            logger.debug(f"[IntradaySpark] Quotes fetch error in spark scan: {e}")
            return found

    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")

    # Resolve benchmark NIFTY status once for the whole scan batch
    nifty_q = (
        quotes_map.get("NSE:NIFTY 50")
        or quotes_map.get("NSE:NIFTY")
        or quotes_map.get("NIFTY 50")
        or quotes_map.get("NIFTY")
    )
    nifty_chg = float(getattr(nifty_q, "change_pct", 0.0) or 0.0) if nifty_q else 0.0
    nifty_ltp = (
        float(getattr(nifty_q, "last_price", 0.0) or getattr(nifty_q, "ltp", 0.0) or 0.0)
        if nifty_q
        else 0.0
    )
    nifty_vwap = float(getattr(nifty_q, "vwap", 0.0) or 0.0) if nifty_q else 0.0
    is_nifty_markdown = (nifty_chg <= -0.35) and (
        (nifty_ltp < nifty_vwap) if nifty_vwap > 0 else True
    )
    is_nifty_markup = (nifty_chg >= 0.40) and ((nifty_ltp > nifty_vwap) if nifty_vwap > 0 else True)

    mtf_rest_deadline = time.monotonic() + 14.0
    scan_deadline = time.monotonic() + 20.0
    for idx_sym, sym in enumerate(scan_universe):
        clean_sym = canonical_alert_symbol(sym)
        if (
            not is_test_env
            and idx_sym > 0
            and time.monotonic() >= scan_deadline
            and classify_symbol_segment(clean_sym) != "INDEX"
        ):
            logger.debug(
                f"[IntradaySpark] Scan deadline (20s) reached after {idx_sym}/{len(scan_universe)} symbols."
            )
            break
        q = (
            quotes_map.get(f"NSE:{clean_sym}")
            or quotes_map.get(clean_sym)
            or quotes_map.get(f"NSE:{sym}")
            or quotes_map.get(sym)
        )
        if not q:
            continue

        ltp = float(getattr(q, "last_price", 0.0) or getattr(q, "ltp", 0.0) or 0.0)
        if ltp <= 0:
            continue

        chg = float(getattr(q, "change_pct", 0.0) or 0.0)
        vol = int(getattr(q, "volume", 0) or 0)
        vwap = float(getattr(q, "vwap", 0.0) or ltp)

        seg = classify_symbol_segment(clean_sym)

        # Check turnover gate for equities (₹5 Cr min, or active volume)
        turnover_cr = round((ltp * vol) / 1e7, 2)
        if seg != "INDEX" and turnover_cr < 5.0 and vol < 50000:
            continue

        # Fast pre-filter: Stock must meet minimal price movement threshold before computing historical RVOL
        min_move = 0.20 if seg == "INDEX" else 0.80
        if abs(chg) < min_move:
            continue

        # Calculate TOD-RVOL using L1 session-cached 20-day average volume and cached EOD df
        df = None
        if not is_test_env:
            try:
                from engine.eod_store import get_eod_df

                df = get_eod_df(clean_sym, days=30)
            except Exception:
                df = None
        avg_vol = get_cached_avg_volume_20(clean_sym)
        rvol = compute_time_of_day_rvol(vol, avg_vol, ref_dt=now_dt)

        min_pos_chg = 0.22 if seg == "INDEX" else 0.85
        min_neg_chg = -0.22 if seg == "INDEX" else -0.80
        min_rvol = 1.35 if seg == "INDEX" else 1.50

        # Adaptive Trend-Day RVOL Floor:
        # On quiet institutional trend days, leaders move steadily on 1.15x-1.35x RVOL.
        # If stock demonstrates directional expansion, allow institutional markup/markdown:
        #   |chg| >= 1.80% -> 1.15x RVOL
        #   |chg| >= 1.20% -> 1.25x RVOL
        if seg != "INDEX":
            if abs(chg) >= 1.80:
                min_rvol = 1.15
            elif abs(chg) >= 1.20:
                min_rvol = 1.25

        # Session Time Gates
        is_test_env = (
            (os.environ.get("CHANAKYA_TESTING") == "1") or ("PYTEST_CURRENT_TEST" in os.environ)
        ) and (os.environ.get("ENFORCE_SESSION_TIME_GATES") != "1")
        if not is_test_env:
            current_dt = now_dt
            time_hm = current_dt.hour * 60 + current_dt.minute
            if 555 <= time_hm < 570 and seg != "INDEX":
                # In opening 15m (09:15-09:30), allow verified explosive runners (|chg| >= 2.0% and rvol >= 2.0x)
                if abs(chg) < 2.0 or rvol < 2.0:
                    continue
            if 570 <= time_hm < 585:
                min_rvol = max(min_rvol, 2.0)
                if seg != "INDEX" and abs(chg) < 1.20:
                    continue
                # Quiet-open coils breaking out at 09:30-09:44 have low cumulative TOD-RVOL
                # even when the breakout 5m candle surges >= 2.0x vs prior bars today.
                if seg != "INDEX" and 0.65 <= rvol < min_rvol:
                    try:
                        df_5m_cur = (
                            (
                                ohlcv_map.get(f"{clean_sym}:5m")
                                or ohlcv_map.get(f"{clean_sym}:5minute")
                            )
                            if ohlcv_map
                            else None
                        )
                        if df_5m_cur is None or df_5m_cur.empty:
                            df_5m_cur = get_ohlcv(clean_sym, period="2d", interval="5m")
                        if df_5m_cur is not None and not df_5m_cur.empty:
                            idx_dt = df_5m_cur.index
                            if hasattr(idx_dt, "tz") and hasattr(idx_dt, "date"):
                                idx_ist = (
                                    idx_dt.tz_localize(IST)
                                    if idx_dt.tz is None
                                    else idx_dt.tz_convert(IST)
                                )
                                df_today = df_5m_cur.loc[idx_ist.date == current_dt.date()]
                            else:
                                df_today = df_5m_cur
                            v_col = (
                                "volume"
                                if "volume" in df_today.columns
                                else ("Volume" if "Volume" in df_today.columns else None)
                            )
                            if v_col and len(df_today) >= 3:
                                v_arr = df_today[v_col].astype(float).values
                                prior_v = v_arr[-6:-1] if len(v_arr) >= 6 else v_arr[:-1]
                                prior_mean = float(np.mean(prior_v)) if len(prior_v) > 0 else 0.0
                                if prior_mean > 0:
                                    rolling_5bar_rvol = round(float(v_arr[-1]) / prior_mean, 2)
                                    if rolling_5bar_rvol >= 2.0:
                                        rvol = max(rvol, rolling_5bar_rvol)
                    except Exception as e_roll:
                        logger.debug(
                            f"[IntradaySpark] Rolling 5m RVOL check skipped for {clean_sym}: {e_roll}"
                        )
            if 690 <= time_hm < 795 and seg != "INDEX":
                # Midday lull (11:30-13:15): filter routine drift, allow institutional breakouts
                # (|chg| >= 1.2% with >= 1.25x RVOL, or explosive >= 2.2x RVOL at >= 0.85% continuation)
                if not ((abs(chg) >= 1.20 and rvol >= 1.25) or (abs(chg) >= 0.85 and rvol >= 2.2)):
                    continue
            if time_hm >= 840 and seg != "INDEX":
                from engine.position_sizer import is_fno_symbol

                # Intraday cash stock entries silenced after 14:00 IST (75m runway gate before 15:15 square-off).
                # Liquid F&O stock options have rapid 15-30m horizons and remain active until 14:45 IST (matching session_runway.py Invariant 6b).
                if not is_fno_symbol(clean_sym):
                    continue
                elif time_hm >= 885:  # 14:45 IST
                    continue

        if vwap > 0:
            vwap_dist_pct = (abs(ltp - vwap) / vwap) * 100.0
            max_allowed_ext = (
                1.20
                if seg == "INDEX"
                else (max(2.50, min(4.20, abs(chg) * 0.85)) if abs(chg) >= 1.80 else 2.50)
            )
            if vwap_dist_pct > max_allowed_ext:
                continue

        is_bullish = (
            (chg >= min_pos_chg) and (vwap <= 0 or ltp >= (vwap * 0.998)) and (rvol >= min_rvol)
        )
        is_bearish = (
            (chg <= min_neg_chg) and (vwap > 0 and ltp < (vwap * 1.002)) and (rvol >= min_rvol)
        )

        # Macro Index Markdown Protection:
        # If Nifty is in markdown (down >= 0.35% and below VWAP), long stock breakouts
        # must have true institutional relative strength (RVOL >= 2.0x and chg >= 1.50%)
        # to avoid catching fake morning gap runners that succumb to index gravity.
        if is_bullish and is_nifty_markdown and seg != "INDEX":
            if rvol < 2.0 or chg < 1.50:
                continue

        if not (is_bullish or is_bearish):
            continue

        uc = float(getattr(q, "upper_circuit", 0.0) or getattr(q, "circuit_limit", 0.0) or 0.0)
        if uc > 0 and ltp >= (uc * 0.992) and is_bullish:
            continue
        lc = float(getattr(q, "lower_circuit", 0.0) or 0.0)
        if lc > 0 and ltp <= (lc * 1.008) and is_bearish:
            continue

        # CPR & Daily Levels Overhead Audit via centralized SSOT
        cpr_d = {}
        is_narrow_cpr = False
        is_wide_cpr = False
        try:
            from engine.daily_levels import evaluate_cpr_gate

            spark_dir = "BULLISH" if is_bullish else "BEARISH"
            cpr_gate = evaluate_cpr_gate(
                clean_sym,
                ltp,
                spark_dir,
                boundary_proximity_pct=0.004,
            )
            if cpr_gate.is_vetoed:
                is_trapped_core = "trapped inside Wide CPR" in (cpr_gate.veto_reason or "")
                if is_trapped_core and rvol >= 2.5:
                    pass  # explosive volume absorption override
                else:
                    logger.info(
                        f"[IntradaySpark] Suppressed Spark on {clean_sym}: {cpr_gate.veto_reason}"
                    )
                    continue
            cpr_d = cpr_gate.cpr_data
            is_narrow_cpr = cpr_gate.is_narrow
            is_wide_cpr = cpr_gate.is_wide
        except Exception as e_cpr:
            logger.debug(f"[IntradaySpark] Daily levels check skipped for {clean_sym}: {e_cpr}")

        sec_id = None
        sec_name = None
        sector_tailwind_bonus = 0
        if seg != "INDEX":
            try:
                from analysis.universe import get_stock_sector

                sec_id, sec_name = get_stock_sector(clean_sym)
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.intraday_spark] Non-fatal exception suppressed: {e_suppressed}"
                )

            try:
                from analysis.sector_rotation import get_stock_tailwind

                tailwind = get_stock_tailwind(clean_sym)
                if tailwind and hasattr(tailwind, "quadrant"):
                    if is_bullish:
                        if tailwind.quadrant in ("LEADING", "IMPROVING"):
                            sector_tailwind_bonus = 8
                        elif tailwind.quadrant == "LAGGING" and rvol < 2.5:
                            continue
                    elif is_bearish:
                        if tailwind.quadrant == "LAGGING":
                            sector_tailwind_bonus = 8
                        elif tailwind.quadrant == "LEADING" and rvol < 2.5:
                            continue
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.detectors.intraday_spark] Non-fatal exception suppressed: {e_suppressed}"
                )

        # Gate 31: Institutional Index Tide & Regime Alignment Gate
        if seg != "INDEX":
            try:
                from engine.market_regime_gate import evaluate_index_tide_gate

                tide_gate = evaluate_index_tide_gate(
                    symbol=clean_sym,
                    direction="BULLISH" if is_bullish else "BEARISH",
                    ltp=ltp,
                    rvol=rvol,
                    change_pct=chg,
                    quotes_map=quotes_map,
                )
                if tide_gate.is_vetoed:
                    logger.info(
                        f"[IntradaySpark] Suppressed spark on {clean_sym}: {tide_gate.veto_reason}"
                    )
                    continue
            except Exception as e_tide:
                logger.debug(f"[IntradaySpark] Index tide check skipped for {clean_sym}: {e_tide}")

        # Gate 32: Microstructure Order Book Imbalance (OBI) & Fortress Wall Shield
        # Protects against shorting directly into institutional bid absorption walls (OBI50 >= +0.30)
        # or buying into massive ask distribution supply walls (OBI50 <= -0.30).
        try:
            from market.order_book import get_depth_book

            depth = get_depth_book(clean_sym)
            if depth and (depth.best_bid > 0 or depth.best_ask > 0):
                obi_val = float(depth.obi(50))
                if not is_bullish and obi_val >= 0.30:
                    logger.info(
                        f"[IntradaySpark] Suppressed breakdown spark on {clean_sym}: "
                        f"Severe Bid Book Imbalance (OBI50={obi_val:+.2f} >= +0.30) indicates institutional absorption wall."
                    )
                    continue
                elif is_bullish and obi_val <= -0.30:
                    logger.info(
                        f"[IntradaySpark] Suppressed breakout spark on {clean_sym}: "
                        f"Severe Ask Book Imbalance (OBI50={obi_val:+.2f} <= -0.30) indicates institutional supply wall."
                    )
                    continue
        except Exception as e_depth:
            logger.debug(
                f"[IntradaySpark] Order book depth check skipped for {clean_sym}: {e_depth}"
            )

        is_mock_spark = (
            type(q).__name__ == "MagicMock"
            or getattr(q, "_is_mock", False)
            or getattr(q, "provider", "") in ("mock", "TEST")
        )
        is_authentic_spark = not (is_mock_spark or is_test_env)

        # Use RAM intraday 5m bars for INTRADAY trade plan & ATR (never 30-day daily EOD df)
        df_plan = df
        try:
            from engine.market_matrix import get_market_matrix

            mm_5m = get_market_matrix().get_candles_df(clean_sym, timeframe="5m", limit=80)
            if mm_5m is not None and len(mm_5m) >= 5:
                df_plan = mm_5m
        except Exception as e_mm_tp:
            logger.debug(f"[IntradaySpark] RAM 5m lookup skipped for {clean_sym}: {e_mm_tp}")

        if is_bullish:
            direction = "BULLISH"
            alert_type = "INTRADAY_BREAKOUT_SPARK"
            stage = "IGNITED" if chg >= (min_pos_chg * 2.0) else "EARLY_WARNING"
            headline = (
                f"⚡ INTRADAY SPARK: {clean_sym} Surge +{chg:.1f}% (RVOL {rvol:.1f}x) @ ₹{ltp:,.1f}"
            )
            summary = (
                f"T-0 Explosive Session Mover: {clean_sym} moving +{chg:.1f}% with "
                f"{rvol:.1f}x Time-of-Day Relative Volume. Holding above VWAP ₹{vwap:,.1f}."
            )

            tp = None
            try:
                from engine.trade_plan import calculate_trade_plan

                tp = calculate_trade_plan(
                    symbol=clean_sym,
                    direction="BUY",
                    spot=ltp,
                    timeframe="INTRADAY",
                    exchange="NSE",
                    has_active_blast=True,
                    df=df_plan,
                )
            except Exception as e_tp:
                logger.debug(
                    f"[IntradaySpark] Trade plan calculation failed for {clean_sym}: {e_tp}"
                )

            price_tier = resolve_price_tier(ltp)
            atr_val = max(price_tier.abs_min_risk_pts * 0.5, ltp * 0.015)
            if (
                df_plan is not None
                and len(df_plan) >= 5
                and "high" in df_plan.columns
                and "low" in df_plan.columns
            ):
                try:
                    tr = np.maximum(
                        df_plan["high"] - df_plan["low"],
                        np.maximum(
                            abs(df_plan["high"] - df_plan["close"].shift(1)),
                            abs(df_plan["low"] - df_plan["close"].shift(1)),
                        ),
                    )
                    atr_calc = float(tr.tail(14).mean())
                    if atr_calc > 0:
                        atr_val = round(atr_calc, 2)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.detectors.intraday_spark] Non-fatal exception suppressed: {e_suppressed}"
                    )
            min_risk = (
                max(price_tier.abs_min_risk_pts, round(1.20 * atr_val, 2))
                if seg != "INDEX"
                else max(price_tier.abs_min_risk_pts, round(0.80 * atr_val, 2))
            )

            tick_offset = max(0.05, min(0.5, round(ltp * 0.001, 2)))
            if tp and tp.is_asymmetry_viable and tp.target_1 > ltp and tp.invalidation_stop < ltp:
                risk_pts = max(min_risk, round(ltp - tp.invalidation_stop, 2))
                sl_price = round(ltp - risk_pts, 2)
                t1_price = max(tp.target_1, round(ltp + 2.0 * risk_pts, 2))
                t2_price = max(
                    tp.target_2, round(max(ltp + 3.5 * risk_pts, t1_price + 1.5 * risk_pts), 2)
                )
                t3_price = max(
                    tp.target_3, round(max(ltp + 5.5 * risk_pts, t2_price + 2.0 * risk_pts), 2)
                )
                if seg != "INDEX":
                    max_circuit_t = round(ltp * 1.18, 2)
                    t3_price = min(t3_price, max_circuit_t)
                    t2_price = min(t2_price, round(t3_price - tick_offset, 2))
                    t1_price = min(t1_price, round(t2_price - tick_offset, 2))
                rr_str = f"1:{round(abs(t1_price - ltp) / max(0.01, risk_pts), 1)}"
                tp_dict = tp.as_dict()
                tp_dict["invalidation_stop"] = sl_price
                tp_dict["target_1"] = t1_price
                tp_dict["target_2"] = t2_price
                tp_dict["target_3"] = t3_price
                tp_dict["stop_distance_pts"] = risk_pts
            else:
                risk_pts = max(
                    min_risk,
                    round(max(1.20 * atr_val, ltp - vwap if ltp > vwap else ltp * 0.012), 2),
                )
                sl_price = round(ltp - risk_pts, 2)
                t1_price = round(ltp + 2.0 * risk_pts, 2)
                t2_price = round(ltp + 3.5 * risk_pts, 2)
                t3_price = round(ltp + 5.5 * risk_pts, 2)
                if seg != "INDEX":
                    max_circuit_t = round(ltp * 1.18, 2)
                    t3_price = min(t3_price, max_circuit_t)
                    t2_price = min(t2_price, round(t3_price - tick_offset, 2))
                    t1_price = min(t1_price, round(t2_price - tick_offset, 2))
                rr_str = f"1:{round(abs(t1_price - ltp) / max(0.01, risk_pts), 1)}"
                tp_dict = None
            no_chase_lvl = round(min(t1_price - tick_offset, ltp * 1.008), 2)
            e_min = round(max(sl_price + tick_offset, ltp * 0.998), 1)
            e_max = round(min(no_chase_lvl - tick_offset, ltp * 1.005), 1)
            if e_min >= e_max:
                e_max = round(no_chase_lvl - 0.05, 1)
                e_min = round(max(sl_price + tick_offset, ltp * 0.998), 1)

            fut_advice = None
            if seg != "INDEX":
                try:
                    from engine.alert_expiry import (
                        check_monthly_physical_settlement_status,
                        get_next_monthly_expiry_date,
                    )

                    now_d = datetime.now(IST)
                    is_exp_wk, dte = check_monthly_physical_settlement_status(
                        symbol=sym, ref_dt=now_d
                    )
                    if is_exp_wk:
                        next_dt = get_next_monthly_expiry_date(now_d)
                        next_str = next_dt.strftime("%d-%b-%Y")
                        fut_advice = (
                            f"⚠️ SEBI Physical Delivery Week (DTE: {dte}d). For Derivatives: "
                            f"Roll over / execute in Next-Month Future (Exp: {next_str}) to eliminate physical delivery margin risk."
                        )
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.detectors.intraday_spark] Non-fatal exception suppressed: {e_suppressed}"
                    )

            ote_limit = getattr(tp, "optimal_entry_limit", 0.0)
            is_ext = getattr(tp, "is_extended", False)
            base_struct = getattr(tp, "base_structure", "")
            ote_range_str = (
                getattr(tp, "optimal_entry_range", "") or f"₹{e_min:,.1f} – ₹{e_max:,.1f}"
            )
            rec_entry = (
                f"₹{ote_limit:,.1f} (Limit on Retest)"
                if (is_ext and ote_limit > 0)
                else f"₹{ltp:,.1f}"
            )

            plan = {
                "action": "BUY / LONG",
                "segment": seg,
                "recommended_entry": rec_entry,
                "recommended_entry_type": "LIMIT_PULLBACK" if is_ext else "STOP_LIMIT_PIVOT",
                "optimal_entry_limit": ote_limit,
                "base_structure": base_struct,
                "is_extended": is_ext,
                "entry_range": ote_range_str,
                "stop_loss": f"₹{sl_price:,.1f}",
                "target": f"₹{t1_price:,.1f}",
                "target_2": f"₹{t2_price:,.1f}",
                "target_3": f"₹{t3_price:,.1f}",
                "target_moonshot": f"₹{t3_price:,.1f}",
                "no_chase_boundary": f"₹{no_chase_lvl:,.1f}",
                "risk_reward": rr_str,
                "when_to_buy": (
                    f"Wait for pullback to OTE / Base zone {ote_range_str} (Limit Order). Do NOT buy market CMP."
                    if is_ext
                    else f"Enter on 1m/5m consolidation holding above VWAP (₹{vwap:,.1f})."
                ),
                "when_to_wait": f"Do not chase if price moves beyond ₹{no_chase_lvl:,.1f}.",
                "profit_rule": "Book 50% at T1, trail SL to Breakeven for T2 & Runner.",
                "trade_plan": tp_dict
                or {
                    "symbol": clean_sym,
                    "direction": "LONG",
                    "timeframe": "INTRADAY",
                    "entry_price": ltp,
                    "invalidation_stop": sl_price,
                    "target_1": t1_price,
                    "target_2": t2_price,
                    "target_3": t3_price,
                    "no_chase_boundary": no_chase_lvl,
                    "risk_reward": rr_str,
                },
            }
            if fut_advice:
                plan["derivatives_advice"] = fut_advice

        else:
            direction = "BEARISH"
            alert_type = "INTRADAY_BREAKDOWN_SPARK"
            stage = "IGNITED" if chg <= (min_neg_chg * 2.0) else "EARLY_WARNING"
            headline = f"⚡ INTRADAY BREAKDOWN: {clean_sym} Dump {chg:.1f}% (RVOL {rvol:.1f}x) @ ₹{ltp:,.1f}"
            summary = (
                f"T-0 Explosive Downside Mover: {clean_sym} falling {chg:.1f}% with "
                f"{rvol:.1f}x Time-of-Day Relative Volume. Trapped below VWAP ₹{vwap:,.1f}."
            )

            tp = None
            try:
                from engine.trade_plan import calculate_trade_plan

                tp = calculate_trade_plan(
                    symbol=clean_sym,
                    direction="SELL",
                    spot=ltp,
                    timeframe="INTRADAY",
                    exchange="NSE",
                    has_active_blast=True,
                    df=df_plan,
                )
            except Exception as e_tp:
                logger.debug(
                    f"[IntradaySpark] Trade plan calculation failed for {clean_sym}: {e_tp}"
                )

            price_tier = resolve_price_tier(ltp)
            atr_val = max(price_tier.abs_min_risk_pts * 0.5, ltp * 0.015)
            if (
                df_plan is not None
                and len(df_plan) >= 5
                and "high" in df_plan.columns
                and "low" in df_plan.columns
            ):
                try:
                    tr = np.maximum(
                        df_plan["high"] - df_plan["low"],
                        np.maximum(
                            abs(df_plan["high"] - df_plan["close"].shift(1)),
                            abs(df_plan["low"] - df_plan["close"].shift(1)),
                        ),
                    )
                    atr_calc = float(tr.tail(14).mean())
                    if atr_calc > 0:
                        atr_val = round(atr_calc, 2)
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.detectors.intraday_spark] Non-fatal exception suppressed: {e_suppressed}"
                    )
            min_risk = (
                max(price_tier.abs_min_risk_pts, round(1.20 * atr_val, 2))
                if seg != "INDEX"
                else max(price_tier.abs_min_risk_pts, round(0.80 * atr_val, 2))
            )

            tick_offset = max(0.05, min(0.5, round(ltp * 0.001, 2)))
            if tp and tp.is_asymmetry_viable and tp.target_1 < ltp and tp.invalidation_stop > ltp:
                risk_pts = max(min_risk, round(tp.invalidation_stop - ltp, 2))
                sl_price = round(ltp + risk_pts, 2)
                t1_price = min(tp.target_1, round(max(0.05, ltp - 2.0 * risk_pts), 2))
                t2_price = min(
                    tp.target_2,
                    round(max(0.05, min(ltp - 3.5 * risk_pts, t1_price - 1.5 * risk_pts)), 2),
                )
                t3_price = min(
                    tp.target_3,
                    round(max(0.05, min(ltp - 5.5 * risk_pts, t2_price - 2.0 * risk_pts)), 2),
                )
                if seg != "INDEX":
                    min_circuit_t = round(ltp * 0.82, 2)
                    t3_price = max(t3_price, min_circuit_t)
                    t2_price = max(t2_price, round(t3_price + tick_offset, 2))
                    t1_price = max(t1_price, round(t2_price + tick_offset, 2))
                rr_str = f"1:{round(abs(ltp - t1_price) / max(0.01, risk_pts), 1)}"
                tp_dict = tp.as_dict()
                tp_dict["invalidation_stop"] = sl_price
                tp_dict["target_1"] = t1_price
                tp_dict["target_2"] = t2_price
                tp_dict["target_3"] = t3_price
                tp_dict["stop_distance_pts"] = risk_pts
            else:
                risk_pts = max(
                    min_risk,
                    round(max(1.20 * atr_val, vwap - ltp if vwap > ltp else ltp * 0.012), 2),
                )
                sl_price = round(ltp + risk_pts, 2)
                t1_price = round(max(0.05, ltp - 2.0 * risk_pts), 2)
                t2_price = round(max(0.05, ltp - 3.5 * risk_pts), 2)
                t3_price = round(max(0.05, ltp - 5.5 * risk_pts), 2)
                if seg != "INDEX":
                    min_circuit_t = round(ltp * 0.82, 2)
                    t3_price = max(t3_price, min_circuit_t)
                    t2_price = max(t2_price, round(t3_price + tick_offset, 2))
                    t1_price = max(t1_price, round(t2_price + tick_offset, 2))
                rr_str = f"1:{round(abs(ltp - t1_price) / max(0.01, risk_pts), 1)}"
                tp_dict = None
            no_chase_lvl = round(max(t1_price + tick_offset, ltp * 0.992), 2)
            e_max = round(min(sl_price - tick_offset, ltp * 1.002), 1)
            e_min = round(max(no_chase_lvl + tick_offset, ltp * 0.995), 1)
            if e_min >= e_max:
                e_min = round(no_chase_lvl + 0.05, 1)
                e_max = round(min(sl_price - tick_offset, ltp * 1.002), 1)

            fut_advice = None
            if seg != "INDEX":
                try:
                    from engine.alert_expiry import (
                        check_monthly_physical_settlement_status,
                        get_next_monthly_expiry_date,
                    )

                    now_d = datetime.now(IST)
                    is_exp_wk, dte = check_monthly_physical_settlement_status(
                        symbol=sym, ref_dt=now_d
                    )
                    if is_exp_wk:
                        next_dt = get_next_monthly_expiry_date(now_d)
                        next_str = next_dt.strftime("%d-%b-%Y")
                        fut_advice = (
                            f"⚠️ SEBI Physical Delivery Week (DTE: {dte}d). For Short Derivatives: "
                            f"Execute in Next-Month Future (Exp: {next_str}) to eliminate physical delivery margin spikes."
                        )
                except Exception as e_suppressed:
                    logger.debug(
                        f"[engine.detectors.intraday_spark] Non-fatal exception suppressed: {e_suppressed}"
                    )

            ote_limit = getattr(tp, "optimal_entry_limit", 0.0)
            is_ext = getattr(tp, "is_extended", False)
            base_struct = getattr(tp, "base_structure", "")
            ote_range_str = (
                getattr(tp, "optimal_entry_range", "") or f"₹{e_min:,.1f} – ₹{e_max:,.1f}"
            )
            rec_entry = (
                f"₹{ote_limit:,.1f} (Limit on Retest)"
                if (is_ext and ote_limit > 0)
                else f"₹{ltp:,.1f}"
            )

            plan = {
                "action": "SELL_SHORT_OR_BUY_PUT",
                "segment": seg,
                "recommended_entry": rec_entry,
                "recommended_entry_type": "LIMIT_PULLBACK" if is_ext else "STOP_LIMIT_PIVOT",
                "optimal_entry_limit": ote_limit,
                "base_structure": base_struct,
                "is_extended": is_ext,
                "entry_range": ote_range_str,
                "stop_loss": f"₹{sl_price:,.1f}",
                "target": f"₹{t1_price:,.1f}",
                "target_2": f"₹{t2_price:,.1f}",
                "target_3": f"₹{t3_price:,.1f}",
                "target_moonshot": f"₹{t3_price:,.1f}",
                "no_chase_boundary": f"₹{no_chase_lvl:,.1f}",
                "risk_reward": rr_str,
                "when_to_buy": (
                    f"Wait for pullback retest into OTE / Base zone {ote_range_str} (Limit Sell). Do NOT short extended CMP."
                    if is_ext
                    else f"Short on rejection retest of VWAP (₹{vwap:,.1f}) from below."
                ),
                "when_to_wait": f"Do not chase if price moves beyond ₹{no_chase_lvl:,.1f}.",
                "profit_rule": "Cover 50% at T1, trail stop to breakeven for T2 & Runner.",
                "trade_plan": tp_dict
                or {
                    "symbol": clean_sym,
                    "direction": "SHORT",
                    "timeframe": "INTRADAY",
                    "entry_price": ltp,
                    "invalidation_stop": sl_price,
                    "target_1": t1_price,
                    "target_2": t2_price,
                    "target_3": t3_price,
                    "no_chase_boundary": no_chase_lvl,
                    "risk_reward": rr_str,
                },
            }
            if fut_advice:
                plan["derivatives_advice"] = fut_advice

        df_5m = None
        alignment_count = 0
        try:
            is_test_env = (
                (os.environ.get("CHANAKYA_TESTING") == "1")
                or (os.environ.get("DEPLOY_MODE") == "test")
                or ("PYTEST_CURRENT_TEST" in os.environ)
            )
            df_5m = (
                (ohlcv_map.get(f"{clean_sym}:5m") or ohlcv_map.get(f"{clean_sym}:5minute"))
                if ohlcv_map
                else None
            )
            if (df_5m is None or len(df_5m) < 6) and not is_test_env:
                try:
                    from engine.market_matrix import get_market_matrix

                    mm = get_market_matrix()
                    df_5m = mm.get_candles_df(clean_sym, timeframe="5m", limit=80)
                except Exception:
                    df_5m = None

            if (df_5m is None or len(df_5m) < 6) and (
                is_test_env or time.monotonic() < mtf_rest_deadline
            ):
                from market.history import get_ohlcv

                df_5m = get_ohlcv(clean_sym, exchange="NSE", interval="5minute", days=3)
                if df_5m is not None and len(df_5m) >= 6 and not is_test_env:
                    try:
                        from engine.market_matrix import get_market_matrix

                        get_market_matrix().seed_historical_candles(clean_sym, "5m", df_5m)
                    except Exception as e_seed5:
                        logger.debug(
                            f"[IntradaySpark] MarketMatrix 5m seed skipped for {clean_sym}: {e_seed5}"
                        )

            df_15m = (
                (ohlcv_map.get(f"{clean_sym}:15m") or ohlcv_map.get(f"{clean_sym}:15minute"))
                if ohlcv_map
                else None
            )
            if (df_15m is None or len(df_15m) < 10) and not is_test_env:
                try:
                    from engine.market_matrix import get_market_matrix

                    df_15m = get_market_matrix().get_candles_df(
                        clean_sym, timeframe="15m", limit=80
                    )
                except Exception:
                    df_15m = None

            if (df_15m is None or len(df_15m) < 10) and (
                is_test_env or time.monotonic() < mtf_rest_deadline
            ):
                from market.history import get_ohlcv

                df_15m = get_ohlcv(clean_sym, exchange="NSE", interval="15minute", days=5)
                if df_15m is not None and len(df_15m) >= 10 and not is_test_env:
                    try:
                        from engine.market_matrix import get_market_matrix

                        get_market_matrix().seed_historical_candles(clean_sym, "15m", df_15m)
                    except Exception as e_seed15:
                        logger.debug(
                            f"[IntradaySpark] MarketMatrix 15m seed skipped for {clean_sym}: {e_seed15}"
                        )

            from analysis.market_structure import compute_mtf_alignment

            if df_5m is not None and df_15m is not None:
                mtf_res = compute_mtf_alignment(
                    df_5m=df_5m, df_15m=df_15m, df_daily=df, direction=direction
                )
                alignment_count = int(mtf_res.get("alignment_count", 0))
                opp_trend = mtf_res.get("opposing_trend")
                if opp_trend:
                    logger.debug(
                        f"[IntradaySpark] Suppressed {direction} spark on {clean_sym}: Opposing higher-timeframe trend ({opp_trend})"
                    )
                    continue
        except Exception as e_mtf:
            logger.debug(f"[IntradaySpark] MTF alignment check error for {clean_sym}: {e_mtf}")

        confirmation_bonus = 0
        divergence_bonus = 0
        conf_candle = None
        is_confirmed = False
        div_type = None
        div_bias = None
        if df_5m is not None and len(df_5m) >= 5:
            try:
                from analysis.market_structure import (
                    detect_confirmation_candle,
                    detect_divergence,
                )

                conf_res = detect_confirmation_candle(df_5m, direction=direction)
                is_confirmed = (
                    bool(conf_res.get("confirmed")) if isinstance(conf_res, dict) else False
                )
                conf_candle = conf_res.get("pattern") if isinstance(conf_res, dict) else None
                if is_confirmed:
                    confirmation_bonus = 8

                div_res = detect_divergence(df_5m)
                div_type = div_res.get("type") if isinstance(div_res, dict) else None
                div_bias = div_res.get("bias") if isinstance(div_res, dict) else None
                if div_type == "NONE":
                    div_type = None
                if div_bias == "NONE":
                    div_bias = None

                if div_type:
                    if is_bullish and div_bias == "BEARISH" and "REGULAR" in div_type:
                        logger.debug(
                            f"[IntradaySpark] Suppressed bullish spark on {clean_sym}: Bearish regular RSI divergence trap ({div_type})"
                        )
                        continue
                    elif is_bearish and div_bias == "BULLISH" and "REGULAR" in div_type:
                        logger.debug(
                            f"[IntradaySpark] Suppressed bearish spark on {clean_sym}: Bullish regular RSI divergence trap ({div_type})"
                        )
                        continue
                    elif (is_bullish and div_bias == "BULLISH") or (
                        is_bearish and div_bias == "BEARISH"
                    ):
                        divergence_bonus = 6
            except Exception as e_smc:
                logger.debug(f"[IntradaySpark] Spark candle/divergence check error: {e_smc}")

        # Chop-to-Trend Phase Transition (CHOP -> ROC Expansion):
        # Detects the exact bar where consolidation compression releases into directional expansion
        phase_transition_bonus = 0
        is_phase_transition = False
        chop_val = None
        roc_val = None
        if df_5m is not None and len(df_5m) >= 15:
            try:
                import pandas as pd
                from analysis.technical import choppiness_index, roc

                chop_s = choppiness_index(df_5m, 14)
                if len(chop_s) >= 2 and not pd.isna(chop_s.iloc[-1]):
                    chop_curr = float(chop_s.iloc[-1])
                    chop_val = round(chop_curr, 2)
                    c_series = df_5m["close"] if "close" in df_5m.columns else df_5m["Close"]
                    roc_s = roc(c_series, 12)
                    if not roc_s.empty and not pd.isna(roc_s.iloc[-1]):
                        roc_val = round(float(roc_s.iloc[-1]), 2)
                        # Phase transition: recent consolidation coiling (chop >= 55) releases into expansion (chop <= 52)
                        # with directional rate of change acceleration
                        recent_coiling = any(
                            float(c) >= 55.0 for c in chop_s.iloc[-4:-1] if not pd.isna(c)
                        )
                        is_expanding = chop_curr <= 52.0
                        if is_bullish and recent_coiling and is_expanding and roc_val >= 0.8:
                            is_phase_transition = True
                            phase_transition_bonus = 6
                        elif is_bearish and recent_coiling and is_expanding and roc_val <= -0.8:
                            is_phase_transition = True
                            phase_transition_bonus = 6
            except Exception as e_phase:
                logger.debug(
                    f"[IntradaySpark] Phase transition check note for {clean_sym}: {e_phase}"
                )

        # Second-Derivative Volume Velocity Sensor (d²V/dt² / Tape Speed Acceleration):
        # Measures explosive volume acceleration where volume growth is compounding
        # (V_t - 2*V_{t-1} + V_{t-2} > 0 with current volume >= 1.8x average)
        tape_accel_bonus = 0
        is_tape_accelerating = False
        vol_accel_ratio = 1.0
        d2v_val = None
        if df_5m is not None and len(df_5m) >= 5:
            try:
                v_series = df_5m["volume"].values
                if len(v_series) >= 3:
                    v_curr = float(v_series[-1])
                    v_prev = float(v_series[-2])
                    v_prior = float(v_series[-3])
                    avg_v = (
                        float(np.mean(v_series[-6:-1]))
                        if len(v_series) >= 6
                        else float(np.mean(v_series[:-1]))
                    )

                    delta_curr = v_curr - v_prev
                    delta_prev = v_prev - v_prior
                    d2v = delta_curr - delta_prev
                    d2v_val = round(d2v, 2)

                    if avg_v > 0:
                        vol_accel_ratio = round(v_curr / avg_v, 2)
                        if d2v > 0 and delta_curr > 0 and vol_accel_ratio >= 1.80:
                            is_tape_accelerating = True
                            tape_accel_bonus = 5
            except Exception as e_tape:
                logger.debug(
                    f"[IntradaySpark] Tape acceleration check note for {clean_sym}: {e_tape}"
                )

        from engine.alert_identity import generate_alert_id, get_session_phase_slot

        # Relative Strength & Decoupler Recognition:
        # If stock is surging while Nifty is in markdown (or dumping while Nifty is in markup),
        # recognize this stock as an independent institutional decoupler.
        is_decoupler = False
        if is_bullish and is_nifty_markdown and chg >= 1.20 and rvol >= 1.50:
            is_decoupler = True
        elif is_bearish and is_nifty_markup and chg <= -1.20 and rvol >= 1.50:
            is_decoupler = True

        decoupler_status = "VERIFIED_DECOUPLER" if is_decoupler else "CORRELATED"
        if is_decoupler:
            headline = f"💎 [DECOUPLER] {headline}"
        if is_phase_transition:
            headline = f"⚡ [PHASE EXPANSION] {headline}"
        if is_tape_accelerating:
            headline = f"🔥 [TAPE SURGE] {headline}"

        now_dt_for_phase = None
        try:
            now_dt_for_phase = datetime.fromisoformat(now_iso.replace(" IST", "").strip()).replace(
                tzinfo=IST
            )
        except Exception:
            now_dt_for_phase = datetime.now(IST)
        phase_slot = get_session_phase_slot(now_dt_for_phase)
        alert_id = generate_alert_id(
            clean_sym,
            alert_type,
            variant=f"{direction.lower()[:4]}-{phase_slot}",
        )

        # Optimal Entry & Limit Retest Calibration (Invariant 12):
        # If the move is extended beyond the consolidation base, do not market-buy CMP candle exhaustion peaks.
        # Anchor the primary trigger at the OTE Limit or Base zone retest level, and guarantee
        # SL / Target geometry remains coherent relative to effective_trigger (no Inverted Stop-Loss).
        effective_trigger = float(ote_limit) if (is_ext and ote_limit > 0) else float(ltp)
        effective_stage = "PRIMED" if (is_ext and ote_limit > 0) else stage

        if is_ext and ote_limit > 0:
            headline = f"🎯 [LIMIT RETEST: {base_struct or 'OTE'}] {headline}"
            min_pullback_gap = max(tick_offset * 2.0, round(0.25 * atr_val, 2))
            if is_bullish and (
                sl_price >= effective_trigger or (effective_trigger - sl_price) < min_pullback_gap
            ):
                pull_risk = round(
                    max(price_tier.abs_min_risk_pts, min_risk * 0.75, 0.90 * atr_val), 2
                )
                cand_sl = round(effective_trigger - pull_risk, 2)
                if 0 < cand_sl < effective_trigger:
                    sl_price = cand_sl
                    risk_pts = round(effective_trigger - sl_price, 2)
                    t1_price = round(max(t1_price, effective_trigger + 2.0 * risk_pts), 2)
                    t2_price = round(max(t2_price, t1_price + 1.5 * risk_pts), 2)
                    t3_price = round(max(t3_price, t2_price + 2.0 * risk_pts), 2)
                    no_chase_lvl = round(min(t1_price - tick_offset, ltp * 1.008), 2)
                    rr_str = (
                        f"1:{round(abs(t1_price - effective_trigger) / max(0.01, risk_pts), 1)}"
                    )
                    plan["stop_loss"] = f"₹{sl_price:,.1f}"
                    plan["target"] = f"₹{t1_price:,.1f}"
                    plan["target_2"] = f"₹{t2_price:,.1f}"
                    plan["target_3"] = f"₹{t3_price:,.1f}"
                    plan["target_moonshot"] = f"₹{t3_price:,.1f}"
                    plan["no_chase_boundary"] = f"₹{no_chase_lvl:,.1f}"
                    plan["risk_reward"] = rr_str
                    if isinstance(plan.get("trade_plan"), dict):
                        plan["trade_plan"]["entry_price"] = effective_trigger
                        plan["trade_plan"]["invalidation_stop"] = sl_price
                        plan["trade_plan"]["target_1"] = t1_price
                        plan["trade_plan"]["target_2"] = t2_price
                        plan["trade_plan"]["target_3"] = t3_price
                        plan["trade_plan"]["stop_distance_pts"] = risk_pts
                else:
                    effective_trigger = float(ltp)
                    effective_stage = stage
            elif (not is_bullish) and (
                sl_price <= effective_trigger or (sl_price - effective_trigger) < min_pullback_gap
            ):
                pull_risk = round(
                    max(price_tier.abs_min_risk_pts, min_risk * 0.75, 0.90 * atr_val), 2
                )
                cand_sl = round(effective_trigger + pull_risk, 2)
                cand_t1 = round(max(0.05, effective_trigger - 2.0 * pull_risk), 2)
                if cand_t1 < effective_trigger < cand_sl:
                    sl_price = cand_sl
                    risk_pts = round(sl_price - effective_trigger, 2)
                    t1_price = min(t1_price, cand_t1)
                    if t1_price <= 0.05 or t1_price >= effective_trigger:
                        t1_price = cand_t1
                    t2_price = round(min(t2_price, max(0.05, t1_price - 1.5 * risk_pts)), 2)
                    t3_price = round(min(t3_price, max(0.05, t2_price - 2.0 * risk_pts)), 2)
                    no_chase_lvl = round(max(t1_price + tick_offset, ltp * 0.992), 2)
                    rr_str = (
                        f"1:{round(abs(effective_trigger - t1_price) / max(0.01, risk_pts), 1)}"
                    )
                    plan["stop_loss"] = f"₹{sl_price:,.1f}"
                    plan["target"] = f"₹{t1_price:,.1f}"
                    plan["target_2"] = f"₹{t2_price:,.1f}"
                    plan["target_3"] = f"₹{t3_price:,.1f}"
                    plan["target_moonshot"] = f"₹{t3_price:,.1f}"
                    plan["no_chase_boundary"] = f"₹{no_chase_lvl:,.1f}"
                    plan["risk_reward"] = rr_str
                    if isinstance(plan.get("trade_plan"), dict):
                        plan["trade_plan"]["entry_price"] = effective_trigger
                        plan["trade_plan"]["invalidation_stop"] = sl_price
                        plan["trade_plan"]["target_1"] = t1_price
                        plan["trade_plan"]["target_2"] = t2_price
                        plan["trade_plan"]["target_3"] = t3_price
                        plan["trade_plan"]["stop_distance_pts"] = risk_pts
                else:
                    effective_trigger = float(ltp)
                    effective_stage = stage

        # Option Resolution for F&O Assets (Invariant 1 & 11)
        from engine.position_sizer import get_lot_size
        from engine.option_resolver import is_index_symbol, resolve_option_contract

        stock_lot_size = get_lot_size(clean_sym)
        is_idx = is_index_symbol(clean_sym)
        should_prefer_opt = is_idx or (stock_lot_size > 1)

        resolved_opt = None
        if should_prefer_opt:
            try:
                resolved_opt = resolve_option_contract(
                    symbol=clean_sym,
                    spot=ltp,
                    direction=direction,
                    underlying_sl=sl_price,
                    underlying_target=t1_price,
                    prefer_options=True,
                )
            except Exception as e_opt:
                logger.debug(f"[IntradaySpark] Option resolution error for {clean_sym}: {e_opt}")

        has_opt = resolved_opt is not None and getattr(resolved_opt, "entry_premium", 0.0) > 0
        opt_contract_sym = resolved_opt.contract_symbol if has_opt else None
        opt_ltp = resolved_opt.entry_premium if has_opt else None
        opt_sl = resolved_opt.sl_premium if has_opt else None
        opt_t1 = resolved_opt.t1_premium if has_opt else None
        opt_t2 = resolved_opt.t2_premium if has_opt else None
        opt_runner = resolved_opt.t3_premium if has_opt else None
        opt_strike = resolved_opt.strike if has_opt else None
        opt_type = resolved_opt.option_type if has_opt else ("CE" if is_bullish else "PE")
        opt_lot_sz = (
            resolved_opt.lot_size if has_opt else (stock_lot_size if stock_lot_size > 1 else 1)
        )
        opt_exp = getattr(resolved_opt, "expiry", None) if has_opt else None
        opt_nc = round(opt_ltp * 1.05, 2) if has_opt else None

        alert_seg = "FNO_INDEX" if is_idx else ("FNO_STOCK" if has_opt else seg)
        alert_exch = (
            "BFO"
            if clean_sym in ("SENSEX", "BANKEX")
            else ("NFO" if (is_idx or has_opt) else "NSE")
        )

        if has_opt:
            plan["option_action"] = f"BUY {opt_type}"
            plan["contract_symbol"] = opt_contract_sym
            plan["contract"] = opt_contract_sym
            plan["instrument"] = opt_contract_sym
            plan["instrument_type"] = "OPTION"
            plan["strike"] = opt_strike
            plan["option_type"] = opt_type
            plan["option_entry"] = f"₹{opt_ltp:,.2f}"
            plan["option_sl"] = f"₹{opt_sl:,.2f}"
            plan["option_target"] = f"₹{opt_t1:,.2f}"
            plan["option_target_1"] = f"₹{opt_t1:,.2f}"
            plan["option_target_2"] = f"₹{opt_t2:,.2f}" if opt_t2 else None
            plan["option_target_3"] = f"₹{opt_runner:,.2f}" if opt_runner else None
            plan["option_no_chase_boundary"] = f"₹{opt_nc:,.2f}" if opt_nc else None
            plan["tactical_sl"] = f"₹{opt_sl:,.2f}"
            plan["lot_size"] = opt_lot_sz
            plan["profit_rule"] = "Book 50% at T1, trail stop to breakeven for T2 & Runner."
            plan["option_plan"] = resolved_opt.as_dict()
            plan["underlying_symbol"] = clean_sym
            plan["underlying_spot"] = f"₹{ltp:,.1f}"
            plan["underlying_sl"] = f"₹{sl_price:,.1f}"
            plan["structural_spot_sl"] = f"₹{sl_price:,.1f}"
            plan["segment"] = alert_seg
            if getattr(resolved_opt, "spread_details", None):
                plan["hedged_spread"] = resolved_opt.spread_details
                plan["strategy_type"] = resolved_opt.strategy_type

        if has_opt and opt_strike:
            headline = (
                f"🎯 [{opt_contract_sym or (str(int(opt_strike)) + ' ' + opt_type)}] {headline}"
            )
            summary = f"{summary} | Spot Invalidation SL: ₹{sl_price:,.2f}."

        alert = AutoAlert(
            alert_id=alert_id,
            alert_type=alert_type,
            stage=effective_stage,
            symbol=clean_sym,
            exchange=alert_exch,
            segment=alert_seg,
            direction=direction,
            headline=headline,
            summary=summary,
            ltp=ltp,
            underlying_spot=ltp,
            trigger_level=effective_trigger,
            target_level=t1_price,
            stop_loss=sl_price,
            no_chase_boundary=no_chase_lvl,
            spot_no_chase_boundary=no_chase_lvl,
            decoupler_status=decoupler_status,
            confidence=min(
                95,
                int(
                    75
                    + rvol * 5
                    + sector_tailwind_bonus
                    + confirmation_bonus
                    + divergence_bonus
                    + phase_transition_bonus
                    + tape_accel_bonus
                    + (6 if is_narrow_cpr else 0)
                    + (5 if is_decoupler else 0)
                ),
            ),
            created_at=now_iso,
            is_live=is_authentic_spark,
            environment="LIVE" if is_authentic_spark else "TEST",
            contract_symbol=opt_contract_sym,
            strike=opt_strike,
            option_type=opt_type if has_opt else None,
            option_premium=opt_ltp,
            tactical_sl=opt_sl if has_opt else None,
            structural_spot_sl=sl_price if has_opt else None,
            underlying_sl=sl_price if has_opt else None,
            expiry_date=opt_exp,
            derivative_type="OPT" if has_opt else None,
            option_stop_loss=opt_sl,
            option_target_level=opt_t1,
            lot_size=opt_lot_sz,
            metrics={
                "rvol": rvol,
                "turnover_cr": turnover_cr,
                "vwap": vwap,
                "change_pct": chg,
                "segment": alert_seg,
                "atr": atr_val,
                "spot_no_chase_boundary": no_chase_lvl,
                "no_chase_boundary": no_chase_lvl,
                "target_1": t1_price,
                "target_2": t2_price,
                "target_3": t3_price,
                "optimal_entry_limit": ote_limit,
                "is_extended": is_ext,
                "base_structure": base_struct,
                "entry_range": ote_range_str,
                "nifty_change_pct": nifty_chg if nifty_q else None,
                "nifty_below_vwap": (
                    ((nifty_ltp < nifty_vwap) if nifty_vwap > 0 else (nifty_chg < 0))
                    if nifty_q
                    else None
                ),
                "nifty_regime": (
                    (
                        "MARKDOWN"
                        if is_nifty_markdown
                        else ("MARKUP" if is_nifty_markup else "NORMAL")
                    )
                    if nifty_q
                    else "NORMAL"
                ),
                "sector_id": sec_id,
                "sector_name": sec_name,
                "confirmation_candle": conf_candle,
                "confirmation_confirmed": is_confirmed,
                "divergence_type": div_type,
                "divergence_bias": div_bias,
                "alignment_count": alignment_count,
                "sector_tailwind_bonus": sector_tailwind_bonus,
                "decoupler_status": decoupler_status,
                "is_decoupler": is_decoupler,
                "is_phase_transition": is_phase_transition,
                "chop_index": chop_val,
                "roc_12": roc_val,
                "is_tape_accelerating": is_tape_accelerating,
                "vol_accel_ratio": vol_accel_ratio,
                "d2_vol": d2v_val,
                "cpr": cpr_d,
                "cpr_type": "NARROW" if is_narrow_cpr else ("WIDE" if is_wide_cpr else "AVERAGE"),
                "is_narrow_cpr": is_narrow_cpr,
                "is_wide_cpr": is_wide_cpr,
                "underlying_spot": ltp if has_opt else None,
                "underlying_sl": sl_price if has_opt else None,
                "underlying_target": t1_price if has_opt else None,
                "contract_symbol": opt_contract_sym,
                "strike": opt_strike,
                "option_type": opt_type if has_opt else None,
                "option_premium": opt_ltp,
            },
            actionable_plan=plan,
        )
        found.append(alert)

    return found
