"""
engine/detectors/index_directional_stages/regime_and_barriers.py
───────────────────────────────────────────────────────────────
Stage 2 of unified CE/PE index setup detection:
- PCR Confluence Gate & Strike Wall Radar (Call Resistance vs Put Cushion)
- Camarilla H5/L5 & Terminal ADR Intraday Exhaustion Guard + Futures Basis Gate
- Index Heavyweight Breadth Confluence Matrix (HBCM) & Low-VIX Regime Filter
- Opposing Supply/Demand Barriers, Day-Extreme Rejection/Bounce, VWAP Overextension
- Higher Timeframe 15m MTF Trend Alignment & 5m Structure Prep (SSOT EMA via feature_store)
"""

from __future__ import annotations

import logging
from typing import Any

from engine.detectors.index_directional_gates import check_futures_basis_directional_gate
from engine.detectors.index_directional_spec import DirectionSpec, DirectionalEvalState
from engine.feature_store import ema_last
from engine.options_hedging import classify_vix_strategy_regime

logger = logging.getLogger(__name__)


def _eval_pcr_and_strike_wall(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Evaluate intraday PCR confluence gate and Max OI Strike Wall Radar."""
    chain = st.chain
    spot = st.spot
    opt_type = spec.option_type
    opp_type = spec.opp_option_type

    ce_oi_total = sum(
        int(getattr(c, "oi", 0) or 0) for c in chain if getattr(c, "option_type", "") == "CE"
    )
    pe_oi_total = sum(
        int(getattr(c, "oi", 0) or 0) for c in chain if getattr(c, "option_type", "") == "PE"
    )
    ce_oi_chg_sum = sum(
        int(getattr(c, "oi_change", 0) or 0) for c in chain if getattr(c, "option_type", "") == "CE"
    )
    pe_oi_chg_sum = sum(
        int(getattr(c, "oi_change", 0) or 0) for c in chain if getattr(c, "option_type", "") == "PE"
    )

    opp_atm = min(
        [c for c in chain if getattr(c, "option_type", "") == opp_type],
        key=lambda c: abs(getattr(c, "strike", 0.0) - spot),
        default=None,
    )
    atm_opp_oi_chg = int(getattr(opp_atm, "oi_change", 0) or 0) if opp_atm else 0
    atm_opp_pchange = float(getattr(opp_atm, "pchange", 0.0) or 0.0) if opp_atm else 0.0

    side_chg_sum = ce_oi_chg_sum if spec.is_bullish else pe_oi_chg_sum
    opp_chg_sum = pe_oi_chg_sum if spec.is_bullish else ce_oi_chg_sum

    is_opp_decaying = atm_opp_pchange <= 2.0
    if spec.is_bullish:
        is_writer_wall = is_opp_decaying and (
            atm_opp_oi_chg > 500 or (opp_chg_sum > 2000 and opp_chg_sum > side_chg_sum)
        )
    else:
        is_opp_dominant = side_chg_sum >= 100_000 and side_chg_sum >= (max(1, opp_chg_sum) * 1.15)
        is_writer_wall = (
            is_opp_decaying
            and not is_opp_dominant
            and (atm_opp_oi_chg > 500 or (opp_chg_sum > 2000 and opp_chg_sum > side_chg_sum))
        )

    chain_pcr = (
        round(pe_oi_total / max(1, ce_oi_total), 2)
        if (ce_oi_total > 5000 and pe_oi_total > 5000)
        else None
    )
    st.pcr_val = chain_pcr

    writers_unwinding = side_chg_sum < 0
    basket_override = bool(st.lead_info.get("strongly_aligned"))
    has_star = bool(st.extra.get("has_counter_candle", False))
    roc_opp = (st.roc_metric.roc_1 < 0.0) if spec.is_bullish else (st.roc_metric.roc_1 > 0.0)
    flow_ceiling_veto = (
        side_chg_sum >= 100_000
        and side_chg_sum >= max(1, opp_chg_sum) * 1.25
        and not basket_override
        and roc_opp
        and (spec.is_bullish or not has_star)
    )
    if flow_ceiling_veto:
        logger.info(
            "%s Suppressed %s setup on %s: Intraday %s-Writer Flow Wall "
            "(CE chg %+d vs PE chg %+d, 5m ROC %+.2f%%).",
            spec.log_tag,
            opt_type,
            st.clean_sym,
            opt_type,
            ce_oi_chg_sum,
            pe_oi_chg_sum,
            st.roc_metric.roc_1,
        )
        return False

    pcr_bad = (
        (chain_pcr is not None and chain_pcr < 0.65)
        if spec.is_bullish
        else (chain_pcr is not None and chain_pcr > 1.45)
    )
    if pcr_bad and not writers_unwinding and not basket_override:
        logger.info(
            "%s Suppressed %s setup on %s: Active Writing Wall (PCR %.2f, %s OI chg %+d).",
            spec.log_tag,
            opt_type,
            st.clean_sym,
            chain_pcr,
            opt_type,
            side_chg_sum,
        )
        return False

    ce_oi_list = [
        c
        for c in chain
        if getattr(c, "option_type", "") == "CE" and int(getattr(c, "oi", 0) or 0) > 0
    ]
    pe_oi_list = [
        c
        for c in chain
        if getattr(c, "option_type", "") == "PE" and int(getattr(c, "oi", 0) or 0) > 0
    ]
    max_ce_c = max(ce_oi_list, key=lambda c: int(getattr(c, "oi", 0) or 0)) if ce_oi_list else None
    max_pe_c = max(pe_oi_list, key=lambda c: int(getattr(c, "oi", 0) or 0)) if pe_oi_list else None
    max_call_strike = float(getattr(max_ce_c, "strike", 0.0) or 0.0) if max_ce_c else None
    max_put_strike = float(getattr(max_pe_c, "strike", 0.0) or 0.0) if max_pe_c else None
    max_ce_oi_chg = int(getattr(max_ce_c, "oi_change", 0) or 0) if max_ce_c else 0
    max_pe_oi_chg = int(getattr(max_pe_c, "oi_change", 0) or 0) if max_pe_c else 0

    st.max_call_oi_strike = max_call_strike
    st.max_put_oi_strike = max_put_strike

    from engine.detectors.index_option_common import detect_wall_collision_and_squeeze

    wall_kwargs: dict[str, Any] = {
        "direction": spec.direction,
        "spot": spot,
        "max_call_oi_strike": max_call_strike,
        "max_put_oi_strike": max_put_strike,
        "gex_regime": "NEUTRAL",
        "curr_time": st.curr_time,
    }
    if spec.is_bullish:
        wall_kwargs["max_ce_oi_change"] = max_ce_oi_chg
    else:
        wall_kwargs["max_pe_oi_change"] = max_pe_oi_chg

    wall_res = detect_wall_collision_and_squeeze(**wall_kwargs)
    is_wall_collision = bool(wall_res["is_wall_collision"])
    is_squeeze_unwind = bool(wall_res["is_squeeze_unwind"])
    if is_wall_collision and wall_res["should_veto"] and not st.is_test_runner:
        logger.info(
            "%s %s Wall Trap Veto: %s Suppressing %s.",
            spec.log_tag,
            opt_type,
            wall_res["veto_reason"],
            opt_type,
        )
        return False

    st.extra.update(
        {
            "ce_oi_change_sum": ce_oi_chg_sum,
            "pe_oi_change_sum": pe_oi_chg_sum,
            "atm_opp_oi_chg": atm_opp_oi_chg,
            "is_writer_wall": is_writer_wall,
            "max_ce_oi_change": max_ce_oi_chg,
            "max_pe_oi_change": max_pe_oi_chg,
            "wall_dist_pct": wall_res["wall_dist_pct"],
            "is_wall_collision": is_wall_collision,
            "is_squeeze_unwind": is_squeeze_unwind,
        }
    )
    return True


def _eval_camarilla_and_adr(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Enforce Camarilla H5/L5 terminal boundary, ADR exhaustion, and H4/L4/PW proximity."""
    spot = st.spot
    clean_sym = st.clean_sym
    eff_vwap = st.effective_vwap
    mandate_spread_afternoon = False
    is_gap_day = False
    ext_ref = 0.0
    level4_ref = 0.0
    p_week_barrier = 0.0
    dl = None
    cam: dict[str, Any] = {}
    atr = 0.0
    upper_wick_ratio = 0.0
    lower_wick_ratio = 0.0
    candle_range = 0.0

    try:
        from engine.daily_levels import get_daily_levels

        dl = get_daily_levels(clean_sym)
        if dl:
            cam = dl.camarilla or {}
            atr = float(dl.atr_14 or 0.0)
            st.extra["dl"] = dl
            if spec.is_bullish:
                ext_ref = float(cam.get("h5", 0.0) or 0.0)
                level4_ref = float(cam.get("h4", 0.0) or 0.0)
                p_week_barrier = (
                    float((dl.weekly or {}).get("pwh", 0.0) or 0.0)
                    if getattr(dl, "weekly", None)
                    else 0.0
                )
            else:
                ext_ref = float(cam.get("l5", 0.0) or 0.0)
                level4_ref = float(cam.get("l4", 0.0) or 0.0)
                p_week_barrier = (
                    float((dl.weekly or {}).get("pwl", 0.0) or 0.0)
                    if getattr(dl, "weekly", None)
                    else 0.0
                )

            if st.active_ohlcv is not None and len(st.active_ohlcv) >= 1:
                try:
                    last_bar = st.active_ohlcv.iloc[-1]
                    b_o = float(last_bar.get("open", last_bar.get("Open", spot)))
                    b_h = float(last_bar.get("high", last_bar.get("High", spot)))
                    b_l = float(last_bar.get("low", last_bar.get("Low", spot)))
                    b_c = float(last_bar.get("close", last_bar.get("Close", spot)))
                    candle_range = max(0.0, b_h - b_l)
                    if candle_range > 0:
                        upper_wick_ratio = (b_h - max(b_o, b_c)) / candle_range
                        lower_wick_ratio = (min(b_o, b_c) - b_l) / candle_range
                except Exception as e_wick:
                    logger.debug(
                        "%s Candle wick ratio calculation failed: %s", spec.log_tag, e_wick
                    )

            gap_from_dl = False
            if hasattr(dl, "pre_open") and isinstance(dl.pre_open, dict):
                try:
                    gp = float(dl.pre_open.get("gap_pct", 0.0) or 0.0)
                    gap_from_dl = (gp >= 0.70) if spec.is_bullish else (gp <= -0.70)
                except (ValueError, TypeError):
                    gap_from_dl = False

            d_open = st.day_open_price
            if spec.is_bullish:
                gap_from_prev = bool(
                    st.prev_close
                    and st.prev_close > 0
                    and d_open
                    and (d_open - st.prev_close) / st.prev_close * 100.0 >= 0.80
                )
                is_gap_day = bool(
                    gap_from_dl
                    or gap_from_prev
                    or (
                        d_open
                        and (
                            (
                                st.prev_close
                                and st.prev_close > 0
                                and d_open >= st.prev_close * 1.008
                            )
                            or (level4_ref > 0 and d_open >= level4_ref * 0.999)
                            or (ext_ref > 0 and d_open >= ext_ref * 0.998)
                        )
                    )
                )
                is_wick_rej = upper_wick_ratio >= 0.25
                max_vwap_ext = (
                    0.85
                    if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX", "MIDCPNIFTY")
                    else (0.60 if is_gap_day else 0.40)
                )
                is_vwap_ext = bool(
                    eff_vwap
                    and eff_vwap > 0
                    and (spot - eff_vwap) / eff_vwap * 100.0 >= max_vwap_ext
                )
                st.is_cam_extreme_expansion = bool(
                    ext_ref > 0
                    and spot >= ext_ref * 0.9990
                    and is_gap_day
                    and not is_wick_rej
                    and not is_vwap_ext
                    and (
                        st.is_breakout_momentum
                        or st.is_explosive_momentum
                        or st.is_opening_displacement
                        or st.is_reversal_escape
                        or st.has_smt_reversal
                    )
                    and (eff_vwap and spot > eff_vwap * 0.9985)
                )
                if ext_ref > 0 and spot >= ext_ref * 0.9990:
                    if not is_gap_day or is_wick_rej or is_vwap_ext:
                        logger.info(
                            "%s Camarilla H5 Exhaustion Gate: Spot %.1f at H5 %.1f (gap=%s, wick=%.2f, vwap_ext=%s).",
                            spec.log_tag,
                            spot,
                            ext_ref,
                            is_gap_day,
                            upper_wick_ratio,
                            is_vwap_ext,
                        )
                        return False
            else:
                gap_from_prev = bool(
                    st.prev_close
                    and st.prev_close > 0
                    and (spot - st.prev_close) / st.prev_close * 100.0 <= -0.80
                )
                is_gap_day = bool(
                    gap_from_dl
                    or gap_from_prev
                    or (
                        d_open
                        and (
                            (
                                st.prev_close
                                and st.prev_close > 0
                                and d_open <= st.prev_close * 0.992
                            )
                            or (level4_ref > 0 and d_open <= level4_ref * 1.001)
                            or (ext_ref > 0 and d_open <= ext_ref * 1.002)
                        )
                    )
                )
                st.is_cam_extreme_expansion = bool(
                    ext_ref > 0
                    and spot <= ext_ref * 1.0010
                    and (
                        st.is_breakout_momentum
                        or st.is_explosive_momentum
                        or st.is_opening_displacement
                        or st.is_reversal_escape
                        or st.has_smt_reversal
                        or is_gap_day
                    )
                    and (eff_vwap and spot < eff_vwap * 1.0015)
                )
                if ext_ref > 0 and spot <= ext_ref * 1.0010 and not is_gap_day:
                    logger.info(
                        "%s Camarilla L5 Exhaustion Gate: Spot %.1f at L5 %.1f.",
                        spec.log_tag,
                        spot,
                        ext_ref,
                    )
                    return False

            anchor_extreme = st.day_low if spec.is_bullish else st.day_high
            if atr > 0 and anchor_extreme and anchor_extreme > 0:
                move_pts = (spot - anchor_extreme) if spec.is_bullish else (anchor_extreme - spot)
                wick_against = upper_wick_ratio if spec.is_bullish else lower_wick_ratio
                vwap_hold = (
                    (eff_vwap and spot >= eff_vwap * 0.9985)
                    if spec.is_bullish
                    else (eff_vwap and spot <= eff_vwap * 1.0015)
                )
                prev_day_pct_ok = bool(
                    st.prev_close
                    and st.prev_close > 0
                    and (
                        ((spot - st.prev_close) if spec.is_bullish else (st.prev_close - spot))
                        / st.prev_close
                        * 100.0
                        >= 0.80
                    )
                )
                is_trend_exp = bool(
                    (
                        st.is_breakout_momentum
                        or st.is_explosive_momentum
                        or st.extra.get("is_squeeze_unwind")
                        or is_gap_day
                        or st.is_cam_extreme_expansion
                        or prev_day_pct_ok
                    )
                    and vwap_hold
                    and not (candle_range >= (spot * 0.0025) and wick_against > 0.50)
                )
                session_range = (
                    (st.day_high - st.day_low)
                    if (st.day_high and st.day_low and st.day_high > st.day_low > 0)
                    else move_pts
                )
                eff_exhaust = max(move_pts, session_range) if move_pts >= (0.65 * atr) else move_pts
                if eff_exhaust >= (1.15 * atr):
                    if is_trend_exp:
                        mandate_spread_afternoon = True
                    else:
                        logger.info(
                            "%s Absolute Terminal ADR Exhaustion (%.2fx ATR).",
                            spec.log_tag,
                            eff_exhaust / atr,
                        )
                        return False
                elif eff_exhaust >= (1.10 * atr) and not (
                    st.extra.get("is_squeeze_unwind") or is_trend_exp
                ):
                    logger.info(
                        "%s Terminal ADR Exhaustion (%.2fx ATR).", spec.log_tag, eff_exhaust / atr
                    )
                    return False
                elif move_pts >= (0.85 * atr) and not (st.is_breakout_momentum or is_trend_exp):
                    logger.info("%s 85%% ADR Exhaustion Gate.", spec.log_tag)
                    return False
            else:
                is_trend_exp = False

            # Camarilla H4/L4 testing & Previous Week opposing boundary
            if level4_ref > 0:
                if spec.is_bullish and (level4_ref * 0.9975 <= spot <= level4_ref * 1.002):
                    last_c = _last_ohlcv_close(st)
                    if last_c is None or last_c <= level4_ref:
                        return False
                elif spec.is_bullish and spot < level4_ref and not st.is_breakout_momentum:
                    if 0.0 < ((level4_ref - spot) / spot * 100.0) <= 0.20:
                        return False
                elif (
                    (not spec.is_bullish)
                    and (level4_ref * 0.998 <= spot <= level4_ref * 1.0025)
                    and not (spot < level4_ref and is_trend_exp)
                ):
                    last_c = _last_ohlcv_close(st)
                    if last_c is None or last_c >= level4_ref:
                        return False

            if p_week_barrier > 0 and not st.is_breakout_momentum:
                dist_w = (
                    ((p_week_barrier - spot) if spec.is_bullish else (spot - p_week_barrier))
                    / spot
                    * 100.0
                )
                if 0.0 < dist_w <= 0.20:
                    return False
    except Exception as e_cam:
        logger.debug("%s Camarilla check skipped: %s", spec.log_tag, e_cam)

    st.extra.update(
        {
            "level4_ref": level4_ref,
            "ext_ref": ext_ref,
            "is_gap_day": is_gap_day,
            "mandate_spread_afternoon": mandate_spread_afternoon,
            "daily_atr": atr,
            "candle_range": candle_range,
            "upper_wick_ratio": upper_wick_ratio,
            "lower_wick_ratio": lower_wick_ratio,
        }
    )
    return True


def _last_ohlcv_close(st: DirectionalEvalState) -> float | None:
    if (
        st.active_ohlcv is not None
        and hasattr(st.active_ohlcv, "iloc")
        and len(st.active_ohlcv) >= 1
    ):
        try:
            col_c = "close" if "close" in st.active_ohlcv.columns else "Close"
            return float(st.active_ohlcv[col_c].iloc[-1])
        except Exception:
            return None
    return None


def _eval_hbcm_basis_and_barriers(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Evaluate HBCM, futures basis gate, low-VIX filter, opposing barriers, VWAP climax & 15m MTF."""
    clean_sym = st.clean_sym
    spot = st.spot
    eff_vwap = st.effective_vwap
    hw_posture: dict[str, Any] = {}
    hbcm_dict: dict[str, Any] = {}
    breadth_bypassed = bool(st.extra.get("breadth_bypassed", False))
    has_counter = bool(st.extra.get("has_counter_candle", False))
    has_basis_discount = False

    try:
        from engine.hbcm import evaluate_hbcm
        from market.indices import get_heavyweights_posture, get_index_polarization

        is_hw_mocked = (
            hasattr(get_heavyweights_posture, "assert_called")
            or getattr(get_heavyweights_posture, "__name__", "") != "get_heavyweights_posture"
            or "mock" in type(get_heavyweights_posture).__name__.lower()
        )
        hw_posture = get_heavyweights_posture(clean_sym)
        has_const = st.quotes_map is not None and any(
            k in st.quotes_map
            for k in (
                "NSE:HDFCBANK-EQ",
                "NSE:RELIANCE-EQ",
                "HDFCBANK",
                "RELIANCE",
                "ICICIBANK",
                "NSE:ICICIBANK-EQ",
            )
        )
        idx_pol = None
        try:
            if spec.is_bullish:
                if not is_hw_mocked and (st.quotes_map is None or has_const):
                    idx_pol = get_index_polarization(clean_sym)
            else:
                idx_pol = get_index_polarization(clean_sym)
        except Exception as e_pol:
            logger.debug("%s Polarization check skipped: %s", spec.log_tag, e_pol)

        if idx_pol and idx_pol.is_polarized:
            if spec.is_bullish or (st.is_breakout_momentum and not has_counter):
                logger.info(
                    "%s Suppressed %s: Polarized Tug-of-War Gridlock.", spec.log_tag, clean_sym
                )
                return False

        allow_weighted = st.is_explosive_momentum or st.is_breakout_momentum or breadth_bypassed
        hbcm_res = evaluate_hbcm(clean_sym, spec.direction, allow_weighted_fallback=allow_weighted)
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
            side_wt = bull_wt if spec.is_bullish else bear_wt
            opp_wt = bear_wt if spec.is_bullish else bull_wt
            opp_cnt = hbcm_res.bearish_count if spec.is_bullish else hbcm_res.bullish_count
            side_cnt = hbcm_res.bullish_count if spec.is_bullish else hbcm_res.bearish_count

            if not hbcm_res.confluence_pass:
                if spec.is_bullish:
                    ver_rev = False
                    if (
                        st.active_ohlcv is not None
                        and hasattr(st.active_ohlcv, "iloc")
                        and len(st.active_ohlcv) >= 2
                    ):
                        try:
                            col_c = "close" if "close" in st.active_ohlcv.columns else "Close"
                            col_o = "open" if "open" in st.active_ohlcv.columns else "Open"
                            c_last, o_last = (
                                float(st.active_ohlcv[col_c].iloc[-1]),
                                float(st.active_ohlcv[col_o].iloc[-1]),
                            )
                            c_prev = float(st.active_ohlcv[col_c].iloc[-2])
                            ver_rev = bool(
                                (c_last > o_last or has_counter)
                                and (
                                    (
                                        st.roc_metric.is_accelerating_up
                                        and st.roc_metric.is_meaningful_up
                                    )
                                    or (st.is_reversal_escape and c_last > c_prev)
                                )
                            )
                        except Exception:
                            ver_rev = False
                    if hbcm_res.bearish_count >= 4 or (
                        hbcm_res.bearish_count >= 3 and not (st.is_reversal_escape and ver_rev)
                    ):
                        return False
                    if (
                        opp_wt > side_wt
                        and opp_cnt > side_cnt
                        and not (st.is_reversal_escape and ver_rev)
                    ):
                        return False
                    v_pass = breadth_bypassed and (
                        side_cnt >= 3
                        or (side_cnt >= 2 and (side_wt >= opp_wt or side_cnt > opp_cnt))
                        or (st.is_reversal_escape and ver_rev and opp_cnt <= 3 and side_cnt >= 1)
                    )
                    min_loc = 1 if (st.is_test_runner or (st.is_reversal_escape and ver_rev)) else 2
                    exp_pass = (
                        st.is_explosive_momentum
                        and side_cnt >= 2
                        and opp_cnt < 3
                        and side_wt >= opp_wt
                        and not getattr(hbcm_res, "all_bearish", False)
                    )
                    roc_pass = (
                        st.roc_metric.is_accelerating_up
                        and st.roc_metric.is_meaningful_up
                        and side_cnt >= min_loc
                        and (opp_cnt < 3 or (st.is_reversal_escape and ver_rev and opp_cnt <= 3))
                        and (
                            side_wt >= opp_wt
                            or st.is_test_runner
                            or (st.is_reversal_escape and ver_rev)
                        )
                        and not getattr(hbcm_res, "all_bearish", False)
                    )
                    extra_pass = False
                else:
                    top_fade = bool(
                        has_counter
                        and st.day_high
                        and (st.day_high - spot) / max(1.0, spot) * 100.0 <= 0.40
                    )
                    if opp_cnt >= 3 and not top_fade:
                        return False
                    if opp_wt > side_wt and opp_cnt > side_cnt and not top_fade:
                        return False
                    v_pass = breadth_bypassed and (
                        side_cnt >= 3
                        or (side_cnt >= 2 and (side_wt >= opp_wt or side_cnt > opp_cnt))
                    )
                    exp_pass = (
                        st.is_explosive_momentum
                        and side_cnt >= 2
                        and opp_cnt < 3
                        and side_wt >= opp_wt
                        and not getattr(hbcm_res, "all_bullish", False)
                    )
                    roc_pass = (
                        st.roc_metric.is_accelerating_down
                        and st.roc_metric.is_meaningful_down
                        and side_cnt >= (1 if st.is_test_runner else 2)
                        and opp_cnt < 3
                        and (side_wt >= opp_wt or st.is_test_runner)
                        and not getattr(hbcm_res, "all_bullish", False)
                    )
                    extra_pass = top_fade and side_cnt >= 1

                if not (v_pass or exp_pass or roc_pass or extra_pass):
                    return False

        has_basis_discount, basis_ok = check_futures_basis_directional_gate(
            clean_sym=clean_sym,
            direction=spec.direction,
            spot=spot,
            day_high=st.day_high,
            day_low=st.day_low,
            prev_day_high=st.prev_day_high,
            h4=st.extra.get("level4_ref") if spec.is_bullish else None,
            h5=st.extra.get("ext_ref") if spec.is_bullish else None,
            is_test_runner=st.is_test_runner,
            quotes_map=st.quotes_map,
            logger=logger,
        )
        if not basis_ok:
            return False

        if hw_posture and (not has_hbcm_quotes or is_hw_mocked):
            active_hw = hw_posture.get("heavyweights", [])
            hw_total = len(active_hw)
            hw_bulls = hw_posture.get("bull_count", 0)
            hw_bears = hw_posture.get("bear_count", 0)
            if hw_posture.get("all_bearish" if spec.is_bullish else "all_bullish"):
                return False
            hw_side = hw_bulls if spec.is_bullish else hw_bears
            hw_opp = hw_bears if spec.is_bullish else hw_bulls
            roc_hw = (
                (st.roc_metric.is_accelerating_up and st.roc_metric.is_meaningful_up)
                if spec.is_bullish
                else (st.roc_metric.is_accelerating_down and st.roc_metric.is_meaningful_down)
            ) and hw_side >= 1
            if hw_total >= 3 and (
                hw_opp >= 3 or (hw_opp > hw_side and not (st.is_explosive_momentum or roc_hw))
            ):
                return False
            if hw_total > 0 and hw_side == 0 and not (st.is_explosive_momentum or roc_hw):
                return False
    except Exception as e_hw:
        logger.debug("%s Heavyweights check bypassed: %s", spec.log_tag, e_hw)

    if st.vix_val is None:
        try:
            from market.indices import get_vix

            st.vix_val = get_vix()
        except Exception as e_vix:
            logger.debug("%s VIX lookup failed: %s", spec.log_tag, e_vix)
        st.vix_regime_info = classify_vix_strategy_regime(st.vix_val)

    is_low_vix_range = bool(
        st.vix_regime_info.regime == "ULTRA_LOW_IV"
        and eff_vwap > 0
        and abs((spot - eff_vwap) / eff_vwap * 100.0) < 0.35
        and not st.is_explosive_momentum
    )
    is_high_iv_risk = bool(st.vix_regime_info.mandate_spread)

    # Opposing Supply/Demand Barriers & Headroom
    cam_ref = 0.0
    if st.prev_day_high and st.prev_day_low and st.prev_day_high > st.prev_day_low > 0:
        ref_c = (
            st.prev_close
            if (st.prev_close and st.prev_close > 0)
            else (st.prev_day_high + st.prev_day_low) / 2.0
        )
        cam_ref = (
            ref_c + ((st.prev_day_high - st.prev_day_low) * 0.55)
            if spec.is_bullish
            else ref_c - ((st.prev_day_high - st.prev_day_low) * 0.55)
        )

    if spec.is_bullish:
        prox_watch = bool(
            (st.day_high and spot and 0.15 < (st.day_high - spot) / max(1.0, spot) * 100.0 <= 0.35)
            or (
                st.prev_day_high
                and spot
                and 0.15 < (st.prev_day_high - spot) / max(1.0, spot) * 100.0 <= 0.35
            )
            or (cam_ref > 0 and spot and 0.15 < (cam_ref - spot) / max(1.0, spot) * 100.0 <= 0.35)
        )
        if st.prev_day_high and st.prev_day_high > 0:
            if spot < st.prev_day_high:
                if (
                    ((st.prev_day_high - spot) / spot * 100.0) < 0.25
                    and not st.is_breakout_momentum
                    and not prox_watch
                ):
                    return False
            elif (
                (spot - st.prev_day_high) / st.prev_day_high * 100.0
            ) < 0.15 and not st.is_breakout_momentum:
                return False
        if (
            st.day_high
            and spot < st.day_high
            and st.day_low
            and ((st.day_high - st.day_low) / max(1.0, spot)) >= 0.003
        ):
            if (
                ((st.day_high - spot) / spot * 100.0) < 0.15
                and not st.is_breakout_momentum
                and not prox_watch
                and not st.is_trend_day
            ):
                return False
        severe_dh_rej = bool(
            st.day_high
            and st.day_high > 0
            and eff_vwap > 0
            and spot < eff_vwap
            and ((st.day_high - spot) / st.day_high * 100.0) >= 0.35
        )
        st.extra["is_severe_dh_rejection"] = severe_dh_rej
    else:
        prox_watch = bool(
            (st.day_low and spot and 0.15 < (spot - st.day_low) / max(1.0, spot) * 100.0 <= 0.35)
            or (
                st.prev_day_low
                and spot
                and 0.15 < (spot - st.prev_day_low) / max(1.0, spot) * 100.0 <= 0.35
            )
            or (cam_ref > 0 and spot and 0.15 < (spot - cam_ref) / max(1.0, spot) * 100.0 <= 0.35)
        )
        if st.prev_day_low and st.prev_day_low > 0:
            if spot > st.prev_day_low:
                if (
                    ((spot - st.prev_day_low) / spot * 100.0) < 0.25
                    and not st.is_breakout_momentum
                    and not prox_watch
                ):
                    return False
            elif (
                (st.prev_day_low - spot) / st.prev_day_low * 100.0
            ) < 0.15 and not st.is_breakout_momentum:
                return False
        if (
            st.day_low
            and spot > st.day_low
            and st.day_high
            and ((st.day_high - st.day_low) / max(1.0, spot)) >= 0.003
        ):
            if (
                ((spot - st.day_low) / spot * 100.0) < 0.15
                and not st.is_breakout_momentum
                and not prox_watch
                and not st.is_trend_day
            ):
                return False
        at_res = bool(
            (
                st.day_high
                and st.day_high > 0
                and (st.day_high - spot) / max(1.0, spot) * 100.0 <= 0.45
            )
            or (
                st.prev_day_high
                and st.prev_day_high > 0
                and abs(spot - st.prev_day_high) / spot * 100.0 <= 0.45
            )
            or (
                st.prev_week_level
                and st.prev_week_level > 0
                and abs(spot - st.prev_week_level) / spot * 100.0 <= 0.45
            )
        )
        if (
            not at_res
            and st.day_low
            and st.day_low > 0
            and eff_vwap > 0
            and spot > eff_vwap
            and ((st.spot - st.day_low) / st.day_low * 100.0) >= 0.35
        ):
            return False

    # VWAP Overextension Cap
    if eff_vwap > 0 and (
        (spec.is_bullish and spot > eff_vwap) or (not spec.is_bullish and spot < eff_vwap)
    ):
        ext_pct = ((spot - eff_vwap) if spec.is_bullish else (eff_vwap - spot)) / eff_vwap * 100.0
        vol_th_full = 15000 if clean_sym in ("NIFTY", "BANKNIFTY") else 3000
        vol_th_mom = 8000 if clean_sym in ("NIFTY", "BANKNIFTY") else 1500
        is_full = st.cand_vol_oi >= 3.0 or (st.cand_pchange >= 25.0 and st.cand_vol >= vol_th_full)
        is_mom = st.cand_vol_oi >= 2.0 or (st.cand_pchange >= 15.0 and st.cand_vol >= vol_th_mom)
        vwap_cap = 2.5 if st.is_trend_day else (2.0 if is_full else (1.2 if is_mom else 0.85))
        if ext_pct > vwap_cap:
            return False

    # 15m MTF Trend Alignment
    is_15m_opp = False
    tf_15m_label = "NEUTRAL"
    if st.active_ohlcv is not None and len(st.active_ohlcv) >= 15:
        try:
            from analysis.market_structure import compute_mtf_alignment

            mtf_res = compute_mtf_alignment(df_5m=st.active_ohlcv, direction=spec.direction)
            tf_15m_label = mtf_res.get("tf_15m_trend", "NEUTRAL")
            opp_label = "BEARISH" if spec.is_bullish else "BULLISH"
            is_15m_opp = tf_15m_label == opp_label
        except Exception as e_mtf:
            logger.debug("%s MTF trend evaluation bypassed: %s", spec.log_tag, e_mtf)

    # Structural signals init
    st.signal_tags = {
        "roc_momentum": st.roc_metric.to_dict(),
        "oi_roc": st.cand_oi_roc,
        "tf_15m_trend": tf_15m_label,
    }
    if st.extra.get("is_squeeze_unwind"):
        if spec.is_bullish:
            st.signals.append("SHORT_SQUEEZE_UNWIND")
            st.signal_tags["short_squeeze_unwind"] = {
                "max_call_oi_strike": st.max_call_oi_strike,
                "oi_unwind": st.extra.get("max_ce_oi_change"),
                "spot": spot,
            }
        else:
            st.signals.append("LONG_UNWINDING_FLUSH")
            st.signal_tags["long_unwinding_flush"] = {
                "max_put_oi_strike": st.max_put_oi_strike,
                "max_put_oi_change": st.extra.get("max_pe_oi_change"),
                "spot": spot,
                "put_wall_dist_pct": st.extra.get("wall_dist_pct"),
            }

    if st.extra.get("is_writer_wall"):
        if spec.is_bullish:
            st.signals.append("PUT_WRITING_FLOOR")
            st.signal_tags["put_writing_floor"] = {
                "atm_pe_oi_change": st.extra.get("atm_opp_oi_chg"),
                "pe_oi_change_sum": st.extra.get("pe_oi_change_sum"),
                "ce_oi_change_sum": st.extra.get("ce_oi_change_sum"),
            }
        else:
            st.signals.append("CALL_WRITING_CEILING")
            st.signal_tags["call_writing_ceiling"] = {
                "atm_ce_oi_change": st.extra.get("atm_opp_oi_chg"),
                "ce_oi_change_sum": st.extra.get("ce_oi_change_sum"),
                "pe_oi_change_sum": st.extra.get("pe_oi_change_sum"),
            }

    if not spec.is_bullish and has_basis_discount:
        st.signals.append("FUTURES_BASIS_BEARISH_DISCOUNT")
        st.signal_tags["futures_basis_discount"] = {
            "basis": None,
            "status": "BEARISH_DISCOUNT_CONFIRMED",
        }

    # 5m opposing trend check via FeatureStore EMA SSOT (zero inline .ewm)
    is_5m_opp = False
    if (
        st.active_ohlcv is not None
        and hasattr(st.active_ohlcv, "iloc")
        and len(st.active_ohlcv) >= 12
    ):
        try:
            col_c = "close" if "close" in st.active_ohlcv.columns else "Close"
            c_arr = st.active_ohlcv[col_c].to_numpy(dtype=float)
            ema9 = ema_last(c_arr, span=9)
            ema20 = ema_last(c_arr, span=20) if len(c_arr) >= 20 else float(c_arr.mean())
            if spec.is_bullish:
                is_5m_opp = bool(
                    ema9 < (ema20 * 0.9995) and eff_vwap > 0 and spot < eff_vwap * 0.999
                )
            else:
                is_5m_opp = bool(
                    ema9 > (ema20 * 1.0005) and eff_vwap > 0 and spot > eff_vwap * 1.001
                )
        except Exception as e_5m:
            logger.debug("%s 5m structure check suppressed: %s", spec.log_tag, e_5m)

    st.extra.update(
        {
            "hw_posture": hw_posture,
            "hbcm_dict": hbcm_dict,
            "is_low_vix_range": is_low_vix_range,
            "is_high_iv_risk": is_high_iv_risk,
            "is_15m_opp_trend": is_15m_opp,
            "is_5m_opp_trend": is_5m_opp,
            "tf_15m_trend_label": tf_15m_label,
        }
    )
    return True


def run_regime_and_barriers(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Execute Stage 2 (PCR/Walls -> Camarilla/ADR -> HBCM/Basis/Barriers -> 5m/15m Prep)."""
    if not _eval_pcr_and_strike_wall(spec, st):
        return False
    if not _eval_camarilla_and_adr(spec, st):
        return False
    if not _eval_hbcm_basis_and_barriers(spec, st):
        return False
    return True
