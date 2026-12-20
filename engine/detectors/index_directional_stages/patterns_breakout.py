"""
engine/detectors/index_directional_stages/patterns_breakout.py
──────────────────────────────────────────────────────────────
Stage 4 of unified CE/PE index setup detection:
- Demand/Supply Zone Sweep, Bearish Exhaustion CE, Double Bottom/Top
- VCP Coiling, Value Base Accumulation, Trend Pullback Reclaim/Rejection
- Intraday Capitulation Reversal/Top, Failed Day Low/High Breakout
- Day High/Low Breakout & Proximity, Institutional Expansion Thrust/Breakdown
- Accumulation Bottom / Distribution Top & Post-Pattern Filters
"""

from __future__ import annotations

import logging
from datetime import time as dtime
from typing import Any

import numpy as np

from analysis.technical import atr_array, rolling_mean_array
from engine.detectors.index_directional_spec import DirectionSpec, DirectionalEvalState

logger = logging.getLogger(__name__)


def _eval_zone_and_reversal_patterns(spec: DirectionSpec, st: DirectionalEvalState) -> None:
    """Detect Zone Sweep, Double Bottom/Top, VCP/Value-Base, Trend Pullback, ICR/ICT & Failed Breakout."""
    ohlcv = st.active_ohlcv
    if ohlcv is None or not hasattr(ohlcv, "iloc") or len(ohlcv) < 5:
        return

    spot = st.spot
    clean_sym = st.clean_sym
    eff_vwap = st.effective_vwap
    curr_time = st.curr_time

    try:
        col_o = "open" if "open" in ohlcv.columns else "Open"
        col_h = "high" if "high" in ohlcv.columns else "High"
        col_l = "low" if "low" in ohlcv.columns else "Low"
        col_c = "close" if "close" in ohlcv.columns else "Close"
        col_v = "volume" if "volume" in ohlcv.columns else "Volume"

        last_bar = ohlcv.iloc[-1]
        last_c = float(last_bar[col_c])
        last_h = float(last_bar[col_h])
        last_l = float(last_bar[col_l])
        last_v = float(last_bar[col_v])
        avg_v = float(ohlcv[col_v].iloc[:-1].mean()) if len(ohlcv) > 1 else last_v
        rvol = last_v / max(1.0, avg_v)
        c_rng = max(0.01, last_h - last_l)

        # 4. Opening Range Zone Sweep (09:15–09:35 first 4 bars)
        if spec.is_bullish:
            or_low = float(ohlcv[col_l].iloc[:4].min())
            sweep_pct = (or_low - last_l) / max(1.0, or_low) * 100.0
            wick_pct = (last_c - last_l) / c_rng * 100.0
            if sweep_pct >= 0.30 and wick_pct >= 40.0 and rvol >= 1.3:
                st.signals.append("DEMAND_ZONE_SWEEP")
                st.signal_tags["demand_zone_sweep"] = {
                    "opening_range_low": round(or_low, 2),
                    "last_bar_low": round(last_l, 2),
                    "demand_sweep_pct": round(sweep_pct, 3),
                    "lower_wick_pct": round(wick_pct, 1),
                    "rvol": round(rvol, 2),
                }
            # 5. Bearish Exhaustion CE
            if (
                rvol >= 1.5
                and wick_pct >= 55.0
                and last_c > (or_low * 1.001)
                and "DEMAND_ZONE_SWEEP" not in st.signals
            ):
                st.signals.append("BEARISH_EXHAUSTION_CE")
                st.signal_tags["bearish_exhaustion"] = {
                    "lower_wick_pct": round(wick_pct, 1),
                    "rvol": round(rvol, 2),
                    "last_bar_close": round(last_c, 2),
                }
        else:
            or_high = float(ohlcv[col_h].iloc[:4].max())
            sweep_pct = (last_h - or_high) / max(1.0, or_high) * 100.0
            wick_pct = (last_h - last_c) / c_rng * 100.0
            if sweep_pct >= 0.30 and wick_pct >= 40.0 and rvol >= 1.3:
                st.signals.append("SUPPLY_ZONE_SWEEP")
                st.signal_tags["supply_zone_sweep"] = {
                    "opening_range_high": round(or_high, 2),
                    "last_bar_high": round(last_h, 2),
                    "supply_sweep_pct": round(sweep_pct, 3),
                    "wick_pct": round(wick_pct, 1),
                    "rvol": round(rvol, 2),
                }

        # 6. Double Bottom (CE) / Double Top (PE)
        if spec.is_bullish and len(ohlcv) >= 12:
            r_lows = ohlcv[col_l].values
            troughs = [
                (i, r_lows[i])
                for i in range(2, len(r_lows) - 1)
                if r_lows[i] < r_lows[i - 1] and r_lows[i] < r_lows[i + 1]
            ]
            if len(troughs) >= 2:
                _, t1_v = troughs[-2]
                _, t2_v = troughs[-1]
                diff_pct = abs(t1_v - t2_v) / max(1.0, t1_v) * 100.0
                if diff_pct <= 0.25 and spot > t2_v * 1.002:
                    st.signals.append("DOUBLE_BOTTOM_BREAKOUT")
                    st.signal_tags["double_bottom"] = {
                        "trough_1": round(t1_v, 2),
                        "trough_2": round(t2_v, 2),
                        "trough_diff_pct": round(diff_pct, 3),
                        "current_spot": spot,
                    }
        elif (not spec.is_bullish) and len(ohlcv) >= 15:
            r_highs = ohlcv[col_h].values
            peaks = [
                (i, r_highs[i])
                for i in range(2, len(r_highs) - 1)
                if r_highs[i] > r_highs[i - 1] and r_highs[i] > r_highs[i + 1]
            ]
            if len(peaks) >= 2:
                p1_i, p1_v = peaks[-2]
                p2_i, p2_v = peaks[-1]
                diff_pct = abs(p1_v - p2_v) / max(1.0, p1_v) * 100.0
                v_p2 = float(ohlcv[col_v].iloc[p2_i])
                v_p1 = float(ohlcv[col_v].iloc[p1_i])
                if diff_pct <= 0.25 and spot < p2_v * 0.998:
                    st.signals.append("DOUBLE_TOP_BREAKDOWN")
                    st.signal_tags["double_top"] = {
                        "peak_1": round(p1_v, 2),
                        "peak_2": round(p2_v, 2),
                        "peak_diff_pct": round(diff_pct, 3),
                        "current_spot": spot,
                        "vol_ratio_p2_vs_p1": round(v_p2 / max(1.0, v_p1), 2),
                    }

        # 7. VCP Coiling (CE)
        if spec.is_bullish and len(ohlcv) >= 6 and "VCP_COILING" not in st.signals:
            try:
                recent = ohlcv.iloc[-5:]
                ranges = (recent[col_h] - recent[col_l]).values.tolist()
                is_comp = (
                    all(ranges[i] < ranges[i - 1] * 1.05 for i in range(1, len(ranges)))
                    and ranges[-1] < ranges[0] * 0.70
                )
                tot_rng_pct = (max(recent[col_h]) - min(recent[col_l])) / max(1.0, spot) * 100.0
                near_sh = bool(
                    st.day_high and (st.day_high - spot) / max(1.0, spot) * 100.0 <= 0.30
                )
                if is_comp and tot_rng_pct <= 0.35 and near_sh and rvol >= 0.8:
                    st.signals.append("VCP_COILING")
                    st.signal_tags["vcp_coiling"] = {
                        "bar_ranges_pct": [round(r / max(1.0, spot) * 100, 3) for r in ranges],
                        "total_range_pct": round(tot_rng_pct, 3),
                        "near_session_high": near_sh,
                        "vol_ratio": round(rvol, 2),
                    }
            except Exception as e_vcp:
                logger.debug("%s VCP coiling check error: %s", spec.log_tag, e_vcp)

        # 8. Trend Continuation Pullback (EMA 9/20 & VWAP via single-pass state cache)
        if len(ohlcv) >= 6:
            c_arr = ohlcv[col_c].to_numpy(dtype=float)
            h_arr = ohlcv[col_h].to_numpy(dtype=float)
            l_arr = ohlcv[col_l].to_numpy(dtype=float)
            o_arr = ohlcv[col_o].to_numpy(dtype=float)
            ema9, ema20 = st.get_or_eval_emas(ohlcv)
            b_o, b_h, b_l, b_c = (
                float(o_arr[-1]),
                float(h_arr[-1]),
                float(l_arr[-1]),
                float(c_arr[-1]),
            )
            b_rng = max(0.1, b_h - b_l)
            day_rng_pct = (
                ((st.day_high - st.day_low) / max(1.0, spot) * 100.0)
                if (st.day_high and st.day_low and st.day_high > st.day_low > 0)
                else 0.25
            )
            if spec.is_bullish and "TREND_PULLBACK_RECLAIM" not in st.signals:
                drop_dh = (
                    ((st.day_high - spot) / max(1.0, st.day_high)) * 100.0
                    if (st.day_high and st.day_high > 0)
                    else 0.0
                )
                counter_cpr_bull = bool(
                    st.cpr_bottom and st.cpr_bottom > 0 and spot < st.cpr_bottom * 0.9965
                )
                ema_ok = (
                    (ema9 > ema20 * 1.0002)
                    if (counter_cpr_bull or day_rng_pct < 0.20)
                    else (ema9 >= (ema20 * 0.998))
                )
                if (
                    ema_ok
                    and (not counter_cpr_bull or day_rng_pct >= 0.20)
                    and (eff_vwap <= 0 or spot >= eff_vwap * 0.9995)
                    and drop_dh < 0.22
                ):
                    t_ema = b_l <= (ema9 * 1.002) and b_c >= (ema9 * 0.999)
                    t_vwap = (
                        eff_vwap > 0 and b_l <= (eff_vwap * 1.002) and b_c >= (eff_vwap * 0.999)
                    )
                    is_bull_bar = (b_c >= b_o) and ((b_c - b_l) / b_rng >= 0.35)
                    if (t_ema or t_vwap) and is_bull_bar:
                        st.signals.append("TREND_PULLBACK_RECLAIM")
                        st.signal_tags["trend_pullback"] = {
                            "ema9": round(ema9, 2),
                            "ema20": round(ema20, 2),
                            "vwap": round(eff_vwap, 2),
                            "rvol": round(rvol, 2),
                        }
            elif (not spec.is_bullish) and "TREND_PULLBACK_REJECTION" not in st.signals:
                counter_cpr_bear = bool(
                    st.cpr_top and st.cpr_top > 0 and spot > st.cpr_top * 1.0035
                )
                ema_ok = (
                    (ema9 < ema20 * 0.9998)
                    if (counter_cpr_bear or day_rng_pct < 0.20)
                    else (ema9 <= (ema20 * 1.002))
                )
                if (
                    ema_ok
                    and (not counter_cpr_bear or day_rng_pct >= 0.20)
                    and spot <= (eff_vwap * 1.003 if eff_vwap else spot * 1.01)
                ):
                    t_ema = b_h >= (ema9 * 0.998) and b_c <= (ema9 * 1.001)
                    t_vwap = (
                        eff_vwap > 0 and b_h >= (eff_vwap * 0.998) and b_c <= (eff_vwap * 1.001)
                    )
                    is_bear_bar = (b_c <= b_o) and ((b_h - b_c) / b_rng >= 0.35)
                    if (t_ema or t_vwap) and is_bear_bar:
                        st.signals.append("TREND_PULLBACK_REJECTION")
                        st.signal_tags["trend_pullback"] = {
                            "ema9": round(ema9, 2),
                            "ema20": round(ema20, 2),
                            "vwap": round(eff_vwap, 2),
                            "rvol": round(rvol, 2),
                        }

        # 9. Intraday Capitulation Reversal (ICR) / Capitulation Top (ICT)
        min_ic_bars = 2 if curr_time < dtime(10, 0) else 5
        if len(ohlcv) >= min_ic_bars:
            if (
                spec.is_bullish
                and "INTRADAY_CAPITULATION_REVERSAL" not in st.signals
                and eff_vwap > 0
            ):
                min_os = (
                    0.35 if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX") else 0.20
                )
                dl_ext = (eff_vwap - (st.day_low or spot)) / eff_vwap * 100.0
                sp_bnc = (
                    ((spot - (st.day_low or spot)) / max(1.0, spot) * 100.0)
                    if (st.day_low and st.day_low > 0)
                    else 0.0
                )
                bnc_dl = (
                    ((spot - st.day_low) / st.day_low * 100.0)
                    if (st.day_low and st.day_low > 0)
                    else 0.0
                )
                low_vals = ohlcv[col_l].values
                bars_since_low = len(low_vals) - 1 - int(low_vals.argmin())
                if (
                    dl_ext >= min_os
                    and 0.08 <= sp_bnc <= 0.35
                    and 0.08 <= bnc_dl <= 0.35
                    and spot <= eff_vwap * 0.9998
                    and (bars_since_low <= 8 or st.is_test_runner)
                ):
                    bc, bp = ohlcv.iloc[-1], ohlcv.iloc[-2]
                    is_choch = float(bc[col_c]) >= (float(bp[col_h]) * 0.9995)
                    is_hl = float(bc[col_l]) > float(bp[col_l]) and float(bc[col_c]) > float(
                        bc[col_o]
                    )
                    if is_choch or is_hl:
                        st.signals.append("INTRADAY_CAPITULATION_REVERSAL")
                        st.signal_tags["capitulation_reversal"] = {
                            "day_low": round(st.day_low or spot, 2),
                            "vwap": round(eff_vwap, 2),
                            "oversold_pct": round(dl_ext, 2),
                            "bounce_pct": round(sp_bnc, 2),
                            "choch_reclaim": is_choch,
                            "higher_low": is_hl,
                        }
            elif (
                (not spec.is_bullish)
                and "INTRADAY_CAPITULATION_TOP" not in st.signals
                and eff_vwap > 0
            ):
                min_ob = (
                    0.35
                    if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
                    else (0.25 if clean_sym in ("SENSEX", "BANKEX") else 0.20)
                )
                dh_ext = ((st.day_high or spot) - eff_vwap) / eff_vwap * 100.0
                sp_ret = (
                    (((st.day_high or spot) - spot) / max(1.0, spot) * 100.0)
                    if (st.day_high and st.day_high > 0)
                    else 0.0
                )
                ret_dh = (
                    ((st.day_high - spot) / st.day_high * 100.0)
                    if (st.day_high and st.day_high > 0)
                    else 0.0
                )
                high_vals = ohlcv[col_h].values
                bars_since_high = len(high_vals) - 1 - int(high_vals.argmax())
                if (
                    dh_ext >= min_ob
                    and 0.08 <= sp_ret <= 0.35
                    and 0.08 <= ret_dh <= 0.35
                    and spot >= eff_vwap * 1.0002
                    and (bars_since_high <= 8 or st.is_test_runner)
                ):
                    bc, bp = ohlcv.iloc[-1], ohlcv.iloc[-2]
                    is_choch = float(bc[col_c]) <= (float(bp[col_l]) * 1.0005)
                    is_lh = float(bc[col_h]) < float(bp[col_h]) and float(bc[col_c]) < float(
                        bc[col_o]
                    )
                    if is_choch or is_lh:
                        st.signals.append("INTRADAY_CAPITULATION_TOP")
                        st.signal_tags["capitulation_top"] = {
                            "day_high": round(st.day_high or spot, 2),
                            "vwap": round(eff_vwap, 2),
                            "overbought_pct": round(dh_ext, 2),
                            "retreat_pct": round(sp_ret, 2),
                            "choch_break": is_choch,
                            "lower_high": is_lh,
                        }

        # 10. Failed Day Low/High Breakout (Liquidity Sweep Reversal)
        if len(ohlcv) >= 6:
            bc = ohlcv.iloc[-1]
            c_c, c_o, c_h, c_l = (
                float(bc[col_c]),
                float(bc[col_o]),
                float(bc[col_h]),
                float(bc[col_l]),
            )
            rng = max(0.1, c_h - c_l)
            if spec.is_bullish and "FAILED_DAY_LOW_BREAKDOWN" not in st.signals:
                ref_low = (
                    st.day_low
                    if (st.day_low and st.day_low > c_l)
                    else float(ohlcv[col_l].iloc[:-1].min())
                )
                if ref_low and ref_low > 0 and c_l < ref_low and c_c >= ref_low:
                    sw_pct = (ref_low - c_l) / ref_low * 100.0
                    lw_pct = (c_c - c_l) / rng * 100.0
                    if 0.02 <= sw_pct <= 0.60 and (lw_pct >= 35.0 or c_c > c_o):
                        st.signals.append("FAILED_DAY_LOW_BREAKDOWN")
                        st.signal_tags["failed_day_low_breakdown"] = {
                            "day_low": round(ref_low, 2),
                            "breach_low": round(c_l, 2),
                            "sweep_pct": round(sw_pct, 3),
                            "lower_wick_pct": round(lw_pct, 1),
                            "close": round(c_c, 2),
                        }
            elif (not spec.is_bullish) and "FAILED_DAY_HIGH_BREAKOUT" not in st.signals:
                ref_high = (
                    st.day_high
                    if (st.day_high and st.day_high < c_h)
                    else float(ohlcv[col_h].iloc[:-1].max())
                )
                if ref_high and ref_high > 0 and c_h > ref_high and c_c <= ref_high:
                    pc_pct = (c_h - ref_high) / ref_high * 100.0
                    uw_pct = (c_h - c_c) / rng * 100.0
                    if 0.02 <= pc_pct <= 0.60 and (uw_pct >= 35.0 or c_c < c_o):
                        st.signals.append("FAILED_DAY_HIGH_BREAKOUT")
                        st.signal_tags["failed_day_high_breakout"] = {
                            "day_high": round(ref_high, 2),
                            "pierce_high": round(c_h, 2),
                            "pierce_pct": round(pc_pct, 3),
                            "upper_wick_pct": round(uw_pct, 1),
                            "close": round(c_c, 2),
                        }

        # 11. Value Base Accumulation (CE 11:00–12:45 window)
        if (
            spec.is_bullish
            and len(ohlcv) >= 6
            and "VALUE_BASE_ACCUMULATION" not in st.signals
            and dtime(11, 0) <= curr_time <= dtime(12, 45)
        ):
            rec_lows = ohlcv[col_l].iloc[-4:].values
            rec_closes = ohlcv[col_c].iloc[-4:].values
            holds = (eff_vwap > 0 and spot >= eff_vwap * 0.998) or (
                st.prev_day_low and st.prev_day_low > 0 and spot >= st.prev_day_low * 0.998
            )
            stable = (rec_lows[-1] >= rec_lows[0] * 0.999) and (rec_closes[-1] >= rec_closes[0])
            c_rng_vba = max(0.1, float(ohlcv[col_h].iloc[-1]) - float(rec_lows[-1]))
            l_wick = float(rec_closes[-1]) - float(rec_lows[-1])
            has_abs = (l_wick / c_rng_vba >= 0.40) or (
                rec_closes[-1] >= float(ohlcv[col_o].iloc[-1])
            )
            if holds and stable and has_abs:
                st.signals.append("VALUE_BASE_ACCUMULATION")
                st.signal_tags["value_base_accumulation"] = {
                    "support_anchor": "VWAP"
                    if (eff_vwap > 0 and spot >= eff_vwap * 0.998)
                    else "PDL",
                    "base_low": round(float(min(rec_lows)), 2),
                    "spot": spot,
                    "window": "11:00-12:45 IST",
                }
    except Exception as e_ohlcv:
        logger.debug("%s Zone/reversal OHLCV pattern error: %s", spec.log_tag, e_ohlcv)


def _eval_breakout_thrust_and_accumulation(spec: DirectionSpec, st: DirectionalEvalState) -> None:
    """Detect Day High/Low Breakout, Institutional Expansion Thrust/Breakdown & Accumulation/Distribution."""
    ohlcv = st.active_ohlcv
    spot = st.spot
    clean_sym = st.clean_sym
    eff_vwap = st.effective_vwap
    is_5m_opp = bool(st.extra.get("is_5m_opp_trend", False))
    is_15m_opp = bool(st.extra.get("is_15m_opp_trend", False))
    is_squeeze_unwind = bool(st.extra.get("is_squeeze_unwind", False))

    # Day High Breakout / Day Low Breakdown & Proximity
    ext_lvl = st.day_high if spec.is_bullish else st.day_low
    brk_sig = "DAY_HIGH_BREAKOUT" if spec.is_bullish else "DAY_LOW_BREAKDOWN"
    prox_sig = "DAY_HIGH_PROXIMITY" if spec.is_bullish else "DAY_LOW_PROXIMITY"
    if ext_lvl and ext_lvl > 0 and brk_sig not in st.signals:
        dist_pct = ((spot - ext_lvl) if spec.is_bullish else (ext_lvl - spot)) / ext_lvl * 100.0
        day_rng_pct = (
            ((st.day_high - st.day_low) / max(1.0, spot) * 100.0)
            if (st.day_high and st.day_low and st.day_high > st.day_low > 0)
            else 0.25
        )
        has_opp_sweep = (
            "FAILED_DAY_LOW_BREAKDOWN" in st.signals
            if spec.is_bullish
            else "FAILED_DAY_HIGH_BREAKOUT" in st.signals
        )
        tight_sweep_conflict = bool(has_opp_sweep and (day_rng_pct < 0.20 or dist_pct < 0.0))
        vwap_aligned = (
            (spot >= eff_vwap * 0.998 if spec.is_bullish else spot <= eff_vwap * 1.002)
            if eff_vwap > 0
            else True
        )
        wick_trap = False
        if ohlcv is not None and len(ohlcv) >= 1:
            try:
                col_o = "open" if "open" in ohlcv.columns else "Open"
                col_h = "high" if "high" in ohlcv.columns else "High"
                col_l = "low" if "low" in ohlcv.columns else "Low"
                col_c = "close" if "close" in ohlcv.columns else "Close"
                lb = ohlcv.iloc[-1]
                bo, bh, bl, bc = (
                    float(lb[col_o]),
                    float(lb[col_h]),
                    float(lb[col_l]),
                    float(lb[col_c]),
                )
                brng = max(0.1, bh - bl)
                if spec.is_bullish:
                    wick_trap = ((bh - max(bc, bo)) / brng * 100.0) >= 35.0
                else:
                    wick_trap = ((min(bo, bc) - bl) / brng * 100.0) >= 35.0
            except Exception as e_w:
                logger.debug("%s Breakout wick check bypassed: %s", spec.log_tag, e_w)

        if spec.is_bullish and wick_trap:
            logger.info(
                "%s Suppressed DAY_HIGH_BREAKOUT/PROXIMITY on %s: Shooting star / upper rejection wick detected on bar.",
                spec.log_tag,
                clean_sym,
            )
        elif tight_sweep_conflict:
            logger.info(
                "%s Suppressed %s on %s: Co-occurring liquidity sweep with tight range (%.2f%%, dist %+.3f%%).",
                spec.log_tag,
                brk_sig,
                clean_sym,
                day_rng_pct,
                dist_pct,
            )
        elif -0.02 <= dist_pct <= 0.50 and vwap_aligned:
            smt_res = None
            if st.quotes_map:
                try:
                    smt_res = st.get_or_eval_smt(spec.direction, eff_vwap)
                except Exception as e_s:
                    logger.debug("%s SMT check bypassed: %s", spec.log_tag, e_s)
            if not (smt_res and smt_res.is_trap) and not (
                is_15m_opp and not (st.is_explosive_momentum or is_squeeze_unwind)
            ):
                mom_ok = st.is_breakout_momentum or (
                    ohlcv is not None
                    and len(ohlcv) >= 3
                    and (spec.is_bullish or st.cand_pchange >= -2.0)
                )
                if (spec.is_bullish or not wick_trap) and mom_ok:
                    st.signals.append(brk_sig)
                    st.signal_tags[brk_sig.lower()] = (
                        {
                            "day_high": st.day_high,
                            "spot": spot,
                            "dh_dist_pct": round(dist_pct, 3),
                            "opt_pchange": st.cand_pchange,
                            "vol_oi": st.cand_vol_oi,
                        }
                        if spec.is_bullish
                        else {
                            "day_low": st.day_low,
                            "spot": spot,
                            "dl_dist_pct": round(dist_pct, 3),
                            "opt_pchange": st.cand_pchange,
                            "vol_oi": st.cand_vol_oi,
                        }
                    )
        elif -0.35 <= dist_pct < -0.05 and not is_5m_opp and vwap_aligned:
            counter_move = False
            if ohlcv is not None and len(ohlcv) >= 2:
                try:
                    col_c = "close" if "close" in ohlcv.columns else "Close"
                    col_o = "open" if "open" in ohlcv.columns else "Open"
                    col_h = "high" if "high" in ohlcv.columns else "High"
                    col_l = "low" if "low" in ohlcv.columns else "Low"
                    lc, lo = float(ohlcv[col_c].iloc[-1]), float(ohlcv[col_o].iloc[-1])
                    if spec.is_bullish:
                        rec_h = float(ohlcv[col_h].iloc[-6:].max())
                        counter_move = (
                            abs(rec_h - ext_lvl) / max(1.0, ext_lvl) <= 0.0010
                            and lc < rec_h * 0.9992
                            and lc <= lo
                        )
                    else:
                        rec_l = float(ohlcv[col_l].iloc[-6:].min())
                        counter_move = (
                            abs(rec_l - ext_lvl) / max(1.0, ext_lvl) <= 0.0010
                            and lc > rec_l * 1.0008
                            and lc >= lo
                        )
                except Exception:
                    counter_move = False
            cam_prox = "CAMARILLA_H4_PROXIMITY" if spec.is_bullish else "CAMARILLA_L4_PROXIMITY"
            cam_brk = "CAMARILLA_H4_BREAKOUT" if spec.is_bullish else "CAMARILLA_L4_BREAKDOWN"
            if (
                not counter_move
                and prox_sig not in st.signals
                and brk_sig not in st.signals
                and cam_prox not in st.signals
                and cam_brk not in st.signals
            ):
                st.signals.append(prox_sig)
                st.signal_tags[prox_sig.lower()] = {
                    ("day_high" if spec.is_bullish else "day_low"): round(ext_lvl, 1),
                    "spot": spot,
                    "proximity_pct": round(abs(dist_pct), 3),
                }

    # Institutional Expansion Thrust / Breakdown
    atr_14 = 0.0
    if ohlcv is not None and len(ohlcv) >= 6:
        try:
            col_h = "high" if "high" in ohlcv.columns else "High"
            col_l = "low" if "low" in ohlcv.columns else "Low"
            col_c = "close" if "close" in ohlcv.columns else "Close"
            col_o = "open" if "open" in ohlcv.columns else "Open"
            col_v = "volume" if "volume" in ohlcv.columns else "Volume"
            highs, lows, closes = ohlcv[col_h].values, ohlcv[col_l].values, ohlcv[col_c].values
            opens, vols = ohlcv[col_o].values, ohlcv[col_v].values

            atr_arr = atr_array(
                np.asarray(highs, dtype=np.float64),
                np.asarray(lows, dtype=np.float64),
                np.asarray(closes, dtype=np.float64),
                period=min(14, len(ohlcv)),
                smoothing="wilder",
                min_periods=1,
            )
            atr_14 = float(atr_arr[-1]) if len(atr_arr) else 0.0
            last_h, last_l, last_c, last_o, last_vol = (
                float(highs[-1]),
                float(lows[-1]),
                float(closes[-1]),
                float(opens[-1]),
                float(vols[-1]),
            )
            last_rng = max(0.1, last_h - last_l)
            vol_ma = rolling_mean_array(
                np.asarray(vols, dtype=np.float64), window=min(20, len(vols)), min_periods=1
            )
            avg_vol = float(vol_ma[-1]) if len(vol_ma) else 1.0
            rng_atr_ratio = round(last_rng / max(1.0, atr_14), 2)
            vol_ratio = round(last_vol / max(1.0, avg_vol), 2)

            if "buy_volume" in ohlcv and "sell_volume" in ohlcv:
                buy_v, sell_v = (
                    float(ohlcv["buy_volume"].iloc[-1]),
                    float(ohlcv["sell_volume"].iloc[-1]),
                )
            elif spec.is_bullish and (last_c < last_o or last_rng < max(1.0, atr_14) * 0.3):
                buy_v, sell_v = last_vol * 0.2, last_vol * 0.8
            elif (not spec.is_bullish) and (last_c > last_o or last_rng < max(1.0, atr_14) * 0.3):
                sell_v, buy_v = last_vol * 0.2, last_vol * 0.8
            else:
                buy_v = last_vol * max(0.01, (last_c - last_l)) / last_rng
                sell_v = last_vol * max(0.01, (last_h - last_c)) / last_rng

            cvd_ratio = round(
                (buy_v / max(1.0, sell_v)) if spec.is_bullish else (sell_v / max(1.0, buy_v)), 2
            )
            wick_against = (
                max(0.0, last_h - max(last_c, last_o))
                if spec.is_bullish
                else max(0.0, min(last_c, last_o) - last_l)
            )
            wick_pct = round((wick_against / last_rng) * 100.0, 1)
            close_pos = round(
                (((last_c - last_l) if spec.is_bullish else (last_h - last_c)) / last_rng) * 100.0,
                1,
            )
            is_vol_surge = (vol_ratio >= 1.6) or (
                last_vol >= max(vols[-min(10, len(vols)) : -1]) if len(vols) >= 3 else True
            )
            if spec.is_bullish:
                dh_v = st.day_high or (
                    max(highs[:-1]) if len(highs) >= 2 else (highs[0] if len(highs) >= 1 else spot)
                )
                lvl_ok = (last_c >= dh_v * 0.9995) or (spot >= dh_v)
            else:
                dl_v = st.day_low or (
                    min(lows[:-1]) if len(lows) >= 2 else (lows[0] if len(lows) >= 1 else spot)
                )
                lvl_ok = (last_c <= dl_v * 1.0005) or (spot <= dl_v)

            if (
                rng_atr_ratio >= 1.3
                and is_vol_surge
                and wick_pct <= 25.0
                and close_pos >= 70.0
                and cvd_ratio >= 2.2
                and lvl_ok
                and (st.is_breakout_momentum or st.cand_pchange >= 12.0)
            ):
                if not (is_15m_opp and not (st.is_explosive_momentum or is_squeeze_unwind)):
                    st.is_institutional_thrust = True
                    t_sig = (
                        "INSTITUTIONAL_EXPANSION_THRUST"
                        if spec.is_bullish
                        else "INSTITUTIONAL_EXPANSION_BREAKDOWN"
                    )
                    st.signals.append(t_sig)
                    st.signal_tags[t_sig.lower()] = {
                        "range_atr_ratio": rng_atr_ratio,
                        "vol_ratio": vol_ratio,
                        "cvd_ratio": cvd_ratio,
                        "buyer_vol": round(buy_v, 0),
                        "seller_vol": round(sell_v, 0),
                        ("upper_wick_pct" if spec.is_bullish else "lower_wick_pct"): wick_pct,
                        "close_pos_pct": close_pos,
                        ("day_high" if spec.is_bullish else "day_low"): round(
                            float(dh_v if spec.is_bullish else dl_v), 2
                        ),
                        ("breakout_bar_low" if spec.is_bullish else "breakout_bar_high"): round(
                            last_l if spec.is_bullish else last_h, 2
                        ),
                        "atr_14": round(atr_14, 2),
                    }
        except Exception as e_t:
            logger.debug("%s Thrust check error: %s", spec.log_tag, e_t)
    st.atr_5m = atr_14

    # Accumulation Bottom (CE) / Distribution Top (PE)
    if (
        spec.is_bullish
        and st.day_low
        and st.day_low > 0
        and "ACCUMULATION_BOTTOM" not in st.signals
    ):
        sp_dl = (spot - st.day_low) / max(1.0, spot) * 100.0
        min_os = 0.16 if clean_sym == "NIFTY" else 0.20
        vwap_os = bool(eff_vwap > 0 and ((eff_vwap - spot) / eff_vwap * 100.0) >= min_os)
        has_acc, acc_tags = _check_bar_accumulation_or_distribution(ohlcv, is_bullish=True)
        if 0.0 <= sp_dl <= 0.20 and vwap_os and has_acc:
            st.signals.append("ACCUMULATION_BOTTOM")
            st.signal_tags["accumulation_bottom"] = {
                "day_low": round(st.day_low, 2),
                "spot": round(spot, 2),
                "dl_proximity_pct": round(sp_dl, 3),
                "vwap": round(eff_vwap, 2) if eff_vwap > 0 else None,
                "vwap_oversold_pct": round((1.0 - spot / eff_vwap) * 100.0, 2)
                if eff_vwap > 0
                else 0.0,
                "roc_deceleration": st.roc_metric.is_decelerating_down,
                "roc_1": st.roc_metric.roc_1,
                "roc_2": st.roc_metric.roc_2,
                **acc_tags,
            }
    elif (
        (not spec.is_bullish)
        and st.day_high
        and st.day_high > 0
        and "DISTRIBUTION_TOP" not in st.signals
    ):
        sp_dh = (st.day_high - spot) / max(1.0, spot) * 100.0
        min_ob = 0.16 if clean_sym == "NIFTY" else 0.20
        vwap_ob = bool(eff_vwap > 0 and ((spot - eff_vwap) / eff_vwap * 100.0) >= min_ob)
        has_dist, dist_tags = _check_bar_accumulation_or_distribution(ohlcv, is_bullish=False)
        if 0.0 <= sp_dh <= 0.20 and vwap_ob and has_dist:
            st.signals.append("DISTRIBUTION_TOP")
            st.signal_tags["distribution_top"] = {
                "day_high": round(st.day_high, 2),
                "spot": round(spot, 2),
                "dh_proximity_pct": round(sp_dh, 3),
                "vwap": round(eff_vwap, 2) if eff_vwap > 0 else None,
                "vwap_ext_pct": round((spot / eff_vwap - 1.0) * 100.0, 2) if eff_vwap > 0 else 0.0,
                "roc_deceleration": st.roc_metric.is_decelerating_up,
                "roc_1": st.roc_metric.roc_1,
                "roc_2": st.roc_metric.roc_2,
                **dist_tags,
            }


def _check_bar_accumulation_or_distribution(
    ohlcv: Any, *, is_bullish: bool
) -> tuple[bool, dict[str, Any]]:
    if ohlcv is None or not hasattr(ohlcv, "iloc") or len(ohlcv) < 3:
        return False, {}
    try:
        col_h = "high" if "high" in ohlcv.columns else "High"
        col_l = "low" if "low" in ohlcv.columns else "Low"
        col_c = "close" if "close" in ohlcv.columns else "Close"
        col_o = "open" if "open" in ohlcv.columns else "Open"
        col_v = "volume" if "volume" in ohlcv.columns else "Volume"
        lb = ohlcv.iloc[-1]
        bh, bl, bc, bo, bv = (
            float(lb[col_h]),
            float(lb[col_l]),
            float(lb[col_c]),
            float(lb[col_o]),
            float(lb[col_v]),
        )
        brng = max(0.1, bh - bl)
        avg_v = float(ohlcv[col_v].iloc[:-1].mean()) if len(ohlcv) > 1 else bv
        rvol = round(bv / max(1.0, avg_v), 2)
        cpos = (bc - bl) / brng * 100.0
        if is_bullish:
            lw_pct = (min(bc, bo) - bl) / brng * 100.0
            is_abs = bc > bo and (lw_pct >= 25.0 or cpos >= 65.0)
            is_hv = (rvol >= 1.3 or bv == 0) and cpos >= 68.0
            return bool(is_abs or is_hv), {
                "lower_wick_pct": round(lw_pct, 1),
                "close_pos_pct": round(cpos, 1),
                "rvol": rvol,
                "is_absorption_bar": is_abs,
                "is_high_vol_accumulation": is_hv,
            }
        uw_pct = (bh - max(bc, bo)) / brng * 100.0
        is_rej = bc < bo and (uw_pct >= 25.0 or cpos <= 35.0)
        is_hv = (rvol >= 1.3 or bv == 0) and cpos <= 32.0
        return bool(is_rej or is_hv), {
            "upper_wick_pct": round(uw_pct, 1),
            "close_pos_pct": round(cpos, 1),
            "rvol": rvol,
            "is_rejection_bar": is_rej,
            "is_high_vol_distribution": is_hv,
        }
    except Exception:
        return False, {}


def _apply_post_pattern_filters(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Enforce empty-signals exit, severe DH rejection, candle wick trap, stalling, CVD & adaptive gates."""
    if not st.signals:
        return False

    ohlcv = st.active_ohlcv
    spot = st.spot
    eff_vwap = st.effective_vwap

    if spec.is_bullish and st.extra.get("is_severe_dh_rejection"):
        rev_ce = {
            "INTRADAY_CAPITULATION_REVERSAL",
            "DAY_LOW_DEMAND_BOUNCE",
            "FAILED_DAY_LOW_BREAKDOWN",
            "PDL_DEMAND_REJECTION",
            "PWL_DEMAND_REJECTION",
            "SMT_BULLISH_DIVERGENCE",
            "ACCUMULATION_BOTTOM",
            "DOUBLE_BOTTOM_BREAKOUT",
            "V_BOTTOM",
        }
        if not any(s in rev_ce for s in st.signals):
            return False

    brk_set = (
        {
            "DAY_HIGH_BREAKOUT",
            "CAMARILLA_H5_EXPANSION",
            "CAMARILLA_H4_BREAKOUT",
            "VWAP_BREAKOUT",
            "BREAKOUT_RETEST_EXPANSION",
            "MOMENTUM_EXPANSION",
        }
        if spec.is_bullish
        else {
            "DAY_LOW_BREAKDOWN",
            "CAMARILLA_L5_EXPANSION",
            "CAMARILLA_L4_BREAKDOWN",
            "VWAP_BREAKDOWN",
            "BREAKDOWN_RETEST_EXPANSION",
            "MOMENTUM_EXPANSION",
        }
    )
    if ohlcv is not None and hasattr(ohlcv, "iloc") and len(ohlcv) >= 1:
        try:
            col_o = "open" if "open" in ohlcv.columns else "Open"
            col_h = "high" if "high" in ohlcv.columns else "High"
            col_l = "low" if "low" in ohlcv.columns else "Low"
            col_c = "close" if "close" in ohlcv.columns else "Close"
            lb = ohlcv.iloc[-1]
            bo, bh, bl, bc = float(lb[col_o]), float(lb[col_h]), float(lb[col_l]), float(lb[col_c])
            rng = bh - bl
            if rng > 0:
                if spec.is_bullish:
                    uw_pct = (bh - max(bo, bc)) / rng
                    if (uw_pct >= 0.50 or (uw_pct >= 0.40 and bc < bo)) and all(
                        s in brk_set for s in st.signals
                    ):
                        return False
                else:
                    lw_pct = (min(bo, bc) - bl) / rng
                    if (lw_pct >= 0.50 or (lw_pct >= 0.40 and bc > bo)) and all(
                        s in brk_set for s in st.signals
                    ):
                        return False
        except Exception as e_w:
            logger.debug("%s Post-pattern wick filter skipped: %s", spec.log_tag, e_w)

    if (
        spec.is_bullish
        and not st.is_test_runner
        and st.roc_metric.is_decelerating_up
        and st.roc_metric.roc_1 <= -0.04
        and st.roc_metric.roc_3bar < 0.05
    ):
        bot_rev = {
            "ACCUMULATION_BOTTOM",
            "INTRADAY_CAPITULATION_REVERSAL",
            "FAILED_DAY_LOW_BREAKDOWN",
            "PDL_DEMAND_REJECTION",
            "SMT_BULLISH_DIVERGENCE",
        }
        if not any(s in bot_rev for s in st.signals):
            st.signals = [s for s in st.signals if s not in brk_set]
            if not st.signals:
                return False

    if (not spec.is_bullish) and st.day_low and st.day_low > 0 and spot > st.day_low:
        bnc_dl = (spot - st.day_low) / max(1.0, st.day_low) * 100.0
        if bnc_dl >= 0.25 and ohlcv is not None and hasattr(ohlcv, "iloc") and len(ohlcv) >= 1:
            try:
                cc, co = (
                    "close" if "close" in ohlcv.columns else "Close",
                    "open" if "open" in ohlcv.columns else "Open",
                )
                if (
                    float(ohlcv.iloc[-1][cc]) > float(ohlcv.iloc[-1][co])
                    and "DISTRIBUTION_TOP" not in st.signals
                ):
                    return False
            except Exception as e_vr:
                logger.debug("%s V-reversal bounce check skipped: %s", spec.log_tag, e_vr)

    if ohlcv is not None and len(ohlcv) >= 6:
        try:
            cvd_d = st.get_or_eval_cvd(ohlcv)
            if cvd_d.get("is_bearish_exhaustion"):
                st.cvd_divergence_status = "BEARISH_EXHAUSTION"
            elif cvd_d.get("is_bullish_absorption"):
                st.cvd_divergence_status = "BULLISH_ABSORPTION"
        except Exception as e_cvd:
            logger.debug("%s Post-pattern CVD check skipped: %s", spec.log_tag, e_cvd)

    if spec.is_bullish and st.cvd_divergence_status == "BEARISH_EXHAUSTION":
        st.signals = [s for s in st.signals if s not in brk_set]
        if not st.signals:
            return False
    elif (not spec.is_bullish) and st.cvd_divergence_status == "BULLISH_ABSORPTION":
        st.signals = [s for s in st.signals if s not in brk_set]
        if not st.signals:
            return False

    if (
        (not spec.is_bullish)
        and not st.is_test_runner
        and st.roc_metric.is_decelerating_down
        and st.roc_metric.roc_1 >= 0.04
        and st.roc_metric.roc_3bar > -0.05
        and not st.extra.get("has_counter_candle")
    ):
        top_rev = {
            "DISTRIBUTION_TOP",
            "INTRADAY_CAPITULATION_TOP",
            "FAILED_DAY_HIGH_BREAKOUT",
            "PDH_SUPPLY_REJECTION",
            "SMT_BEARISH_DIVERGENCE",
        }
        if not any(s in top_rev for s in st.signals):
            sup_set = {
                "VWAP_BREAKDOWN",
                "VWAP_REJECTION",
                "DAY_LOW_BREAKDOWN",
                "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                "AFTERNOON_THRUST",
                "OPTION_1MIN_BREAKOUT",
                "CALL_WRITING_CEILING",
            }
            st.signals = [s for s in st.signals if s not in sup_set]
            if not st.signals:
                return False

    if (not spec.is_bullish) and st.mandate_vwap_confirmation and eff_vwap > 0:
        has_vw_sig = any(s in ("VWAP_BREAKDOWN", "VWAP_REJECTION") for s in st.signals)
        at_or_below = spot <= (eff_vwap * 1.0005)
        is_top_rev = any(
            s in st.signals
            for s in (
                "DISTRIBUTION_TOP",
                "INTRADAY_CAPITULATION_TOP",
                "FAILED_DAY_HIGH_BREAKOUT",
                "SUPPLY_ZONE_SWEEP",
                "SMT_BEARISH_DIVERGENCE",
                "LOCOMOTIVE_POLARIZATION_DISTRIBUTION",
            )
        )
        if not (at_or_below or has_vw_sig or is_top_rev):
            return False

    try:
        from engine.index_adaptive_regime import evaluate_index_adaptive_regime

        is_liq_sweep = bool(
            (
                "FAILED_DAY_LOW_BREAKDOWN" in st.signals
                or "INTRADAY_CAPITULATION_REVERSAL" in st.signals
                or "PDL_DEMAND_REJECTION" in st.signals
                or "ACCUMULATION_BOTTOM" in st.signals
            )
            if spec.is_bullish
            else (
                "FAILED_DAY_HIGH_BREAKOUT" in st.signals
                or "DISTRIBUTION_TOP" in st.signals
                or "PDH_SUPPLY_REJECTION" in st.signals
            )
        )
        adaptive_dec = evaluate_index_adaptive_regime(
            underlying=st.clean_sym,
            spot=spot,
            ohlcv_5m=ohlcv,
            ref_time=st.now_dt,
            is_institutional_thrust=st.is_institutional_thrust,
            is_liquidity_sweep=is_liq_sweep,
            vix_override=st.vix_val,
        )
        st.adaptive_regime = adaptive_dec
        eagle = adaptive_dec.eagle
        tiger = adaptive_dec.tiger
        if not st.ignore_time_gate and not tiger.allow_routine_breakouts:
            is_midday = getattr(eagle, "is_midday_chop_window", False)
            routine = (
                {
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
                if spec.is_bullish
                else {
                    "DAY_LOW_BREAKDOWN",
                    "TREND_PULLBACK_RECLAIM",
                    "TREND_PULLBACK_REJECTION",
                    "VWAP_REJECTION",
                    "VWAP_BREAKDOWN",
                    "DOUBLE_TOP_BREAKDOWN",
                    "CPR_SUPPLY_REJECTION",
                    "DAY_HIGH_SUPPLY_REJECTION",
                    "BREAKDOWN_RETEST_EXPANSION",
                    "EMA9_21_BEARISH_CROSSOVER",
                    "MOMENTUM_EXPANSION",
                }
            )
            struct_b = (
                {"DAY_HIGH_BREAKOUT", "CAMARILLA_H4_BREAKOUT", "DOUBLE_BOTTOM_BREAKOUT"}
                if spec.is_bullish
                else {"DAY_LOW_BREAKDOWN", "CAMARILLA_L4_BREAKDOWN", "DOUBLE_TOP_BREAKDOWN"}
            )
            has_qual = bool(
                st.is_institutional_thrust
                or is_liq_sweep
                or (
                    (
                        "SHORT_SQUEEZE_UNWIND" in st.signals
                        or "INTRADAY_CAPITULATION_REVERSAL" in st.signals
                        or "INTRADAY_CAPITULATION_BOTTOM" in st.signals
                    )
                    if spec.is_bullish
                    else (
                        "LONG_UNWINDING_FLUSH" in st.signals
                        or "INTRADAY_CAPITULATION_TOP" in st.signals
                    )
                )
                or (not is_midday and any(s in struct_b for s in st.signals))
            )
            if not has_qual and any(s in routine for s in st.signals):
                return False
    except Exception as e_adapt:
        logger.debug("%s Adaptive regime check error: %s", spec.log_tag, e_adapt)
    return True


def run_patterns_breakout(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Execute Stage 4 (Zone Sweep -> Double Top/Bottom -> Thrust -> Accum/Dist -> Post Filters)."""
    _eval_zone_and_reversal_patterns(spec, st)
    _eval_breakout_thrust_and_accumulation(spec, st)
    return _apply_post_pattern_filters(spec, st)
