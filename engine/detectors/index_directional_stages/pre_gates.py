"""
engine/detectors/index_directional_stages/pre_gates.py
──────────────────────────────────────────────────────
Stage 1 of unified CE/PE index setup detection:
- Session open & V-bottom/V-top/gap-day/weekly-level escape (now symmetric CE/PE)
- Breadth gate, 09:25 IST stabilization, effective expiry-day entry cutoff
- 5m OHLCV isolation, ROC velocity veto (with absorption/star candle guard)
- Order-flow CVD divergence veto (with symmetric reversal escape guard)
- TBT OBI-50 gate & option contract collection/moneyness scoring
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime
from typing import Any

from config.constants import IST
from engine.detectors.index_directional_chain import (
    compute_index_contract_precision_adjustment,
    prepare_directional_index_chain,
    resolve_index_session_open_price,
)
from engine.detectors.index_directional_gates import (
    check_constituent_lead_alignment,
    check_effective_option_entry_cutoff,
    check_opening_stabilization_gate,
    check_tbt_obi_directional_gate,
    isolate_and_validate_today_5m_ohlcv,
)
from engine.detectors.index_directional_spec import DirectionSpec, DirectionalEvalState

logger = logging.getLogger(__name__)


def _eval_breadth_and_escape(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Resolve session open, V-reversal/gap/weekly escape flags, and breadth gate."""
    st.is_test_runner = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
    )
    st.day_open_price = resolve_index_session_open_price(
        underlying=st.underlying,
        clean_sym=st.clean_sym,
        quotes_map=st.quotes_map,
        ohlcv_5m=st.ohlcv_5m,
        ref_time=st.ref_time,
    )
    st.now_dt = st.ref_time or datetime.now(IST)
    if st.now_dt.tzinfo is None:
        st.now_dt = st.now_dt.replace(tzinfo=IST)
    else:
        st.now_dt = st.now_dt.astimezone(IST)
    st.now_iso = st.now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    st.curr_time = st.now_dt.time()

    spot = st.spot
    d_open = st.day_open_price
    if spec.is_bullish:
        st.spot_open_escape = bool(d_open and d_open > 0 and spot > d_open * 1.005)
        excursion = (
            ((spot - st.day_low) / max(1.0, st.day_low) * 100.0)
            if (st.day_low and st.day_low > 0 and spot > st.day_low)
            else 0.0
        )
    else:
        st.spot_open_escape = bool(d_open and d_open > 0 and spot < d_open * 0.995)
        excursion = (
            ((st.day_high - spot) / max(1.0, st.day_high) * 100.0)
            if (st.day_high and st.day_high > 0)
            else 0.0
        )
    st.excursion_pct = excursion
    min_excursion = (
        0.20 if st.clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX") else 0.15
    )
    eff_vwap = st.vwap if (st.vwap and st.vwap > 0) else spot

    if spec.is_bullish:
        st.is_reversal_escape = bool(
            st.day_low
            and st.day_low > 0
            and excursion >= min_excursion
            and (st.vwap is None or st.vwap <= 0 or spot >= st.vwap * 0.9940 or excursion >= 0.20)
        )
    else:
        st.is_reversal_escape = bool(
            st.day_high
            and st.day_high > 0
            and excursion >= min_excursion
            and eff_vwap > 0
            and (st.day_high - eff_vwap) / eff_vwap * 100.0 >= 0.15
        )

    if st.quotes_map:
        try:
            smt_res = st.get_or_eval_smt(spec.direction, st.vwap if spec.is_bullish else eff_vwap)
            if smt_res and (
                smt_res.divergence_type in (spec.smt_trap_type, "CONFIRMED_HARMONY")
                or smt_res.is_trap
            ):
                st.has_smt_reversal = True
        except Exception as e_smt:
            logger.debug(
                "%s SMT divergence check skipped for %s: %s", spec.log_tag, st.clean_sym, e_smt
            )

    is_gap_down_bear_regime = bool(
        st.prev_close and st.prev_close > 0 and spot < st.prev_close * 0.996
    )
    is_gap_up_bull_regime = bool(
        st.prev_close and st.prev_close > 0 and spot > st.prev_close * 1.004
    )
    if spec.is_bullish:
        pdl_reclaimed = bool(
            st.prev_day_low
            and st.prev_day_low > 0
            and st.day_low
            and st.day_low <= st.prev_day_low * 1.002
            and spot > st.day_low * 1.001
            and (not is_gap_down_bear_regime or spot >= st.prev_day_low)
        )
        pwl_reclaimed = bool(
            st.prev_week_level
            and st.prev_week_level > 0
            and st.day_low
            and st.day_low <= st.prev_week_level * 1.002
            and spot > st.day_low * 1.001
            and (not is_gap_down_bear_regime or spot >= st.prev_week_level)
        )
        # In a gap-down regime (spot <= -0.4% vs prev_close), session VWAP resets near the
        # gap-down open; do not bypass broad-market breadth vetoes on a tiny 0.10%-0.15% wiggle.
        vwap_excursion_rev = (
            (excursion >= 0.35 and (st.curr_time >= dtime(9, 30) or st.is_test_runner))
            if is_gap_down_bear_regime
            else (
                (st.is_reversal_escape)
                or (st.vwap and st.vwap > 0 and spot >= st.vwap and excursion >= 0.10)
            )
        )
        struct_rev = bool(
            st.has_smt_reversal
            or pdl_reclaimed
            or pwl_reclaimed
            or vwap_excursion_rev
            or (
                st.vwap
                and st.vwap > 0
                and spot >= (st.vwap * 1.0015)
                and st.prev_close
                and st.prev_close > 0
                and ((spot - st.prev_close) / st.prev_close * 100.0 >= 0.20)
            )
        )
    else:
        pdh_rejected = bool(
            st.prev_day_high
            and st.prev_day_high > 0
            and st.day_high
            and st.day_high >= st.prev_day_high * 0.998
            and spot < st.day_high * 0.999
            and (not is_gap_up_bull_regime or spot <= st.prev_day_high)
        )
        pwh_rejected = bool(
            st.prev_week_level
            and st.prev_week_level > 0
            and st.day_high
            and st.day_high >= st.prev_week_level * 0.998
            and spot < st.day_high * 0.999
            and (not is_gap_up_bull_regime or spot <= st.prev_week_level)
        )
        vwap_excursion_rev_pe = (
            (excursion >= 0.35 and (st.curr_time >= dtime(9, 30) or st.is_test_runner))
            if is_gap_up_bull_regime
            else (
                (st.is_reversal_escape)
                or (st.vwap and st.vwap > 0 and spot <= st.vwap and excursion >= 0.10)
            )
        )
        struct_rev = bool(
            st.has_smt_reversal
            or pdh_rejected
            or pwh_rejected
            or vwap_excursion_rev_pe
            or (
                st.vwap
                and st.vwap > 0
                and spot <= (st.vwap * 0.9985)
                and st.prev_close
                and st.prev_close > 0
                and ((st.prev_close - spot) / st.prev_close * 100.0 >= 0.20)
            )
        )

    breadth_bypassed = st.spot_open_escape or struct_rev
    st.extra["breadth_bypassed"] = breadth_bypassed

    if not st.is_test_runner or os.environ.get("ENFORCE_TEST_BREADTH") == "1":
        if not breadth_bypassed:
            try:
                from market.sentiment import get_market_breadth

                mb = get_market_breadth()
                if mb and mb.verdict != "UNAVAILABLE" and getattr(mb, "ad_ratio", 0.0) > 0:
                    if spec.is_bullish:
                        bad_breadth = (
                            mb.verdict == spec.breadth_veto_verdict
                            or mb.ad_ratio < 0.60
                            or (mb.declines >= 2.0 * max(1, mb.advances))
                        )
                    else:
                        bad_breadth = (
                            mb.verdict == spec.breadth_veto_verdict
                            or mb.ad_ratio > 1.67
                            or (mb.advances >= 2.0 * max(1, mb.declines))
                        )
                    if bad_breadth:
                        logger.info(
                            "%s Suppressed %s setup on %s: Market Breadth %s active "
                            "(Adv: %s / Dec: %s, A/D %.2f). Disallow %s setups in %s.",
                            spec.log_tag,
                            spec.option_type,
                            st.clean_sym,
                            spec.breadth_veto_label,
                            mb.advances,
                            mb.declines,
                            mb.ad_ratio,
                            spec.option_type.lower(),
                            spec.breadth_tide_note,
                        )
                        return False
            except Exception as e_mb:
                logger.debug("%s Breadth check bypassed: %s", spec.log_tag, e_mb)
    return True


def _eval_timing_roc_and_cvd(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Enforce 09:25 IST buffer, expiry entry cutoff, constituent lead, ROC & CVD gates."""
    is_open_disp, open_veto = check_opening_stabilization_gate(
        clean_sym=st.clean_sym,
        direction=spec.direction,
        spot=st.spot,
        vwap=st.vwap,
        day_open_price=st.day_open_price,
        prev_day_high=st.prev_day_high,
        prev_day_low=st.prev_day_low,
        prev_close=st.prev_close,
        spot_open_escape=st.spot_open_escape,
        curr_time=st.curr_time,
        ignore_time_gate=st.ignore_time_gate,
        is_test_runner=st.is_test_runner,
        ref_time=st.ref_time,
        logger=logger,
    )
    if open_veto is not None:
        return False
    st.is_opening_displacement = is_open_disp

    lead_res, lead_veto = check_constituent_lead_alignment(
        clean_sym=st.clean_sym,
        direction=spec.direction,
        is_test_runner=st.is_test_runner,
        quotes_map=st.quotes_map,
        logger=logger,
    )
    if lead_veto is not None:
        return False
    st.lead_info = lead_res

    exch_sched, cutoff_veto = check_effective_option_entry_cutoff(
        clean_sym=st.clean_sym,
        direction=spec.direction,
        now_dt=st.now_dt,
        curr_time=st.curr_time,
        ignore_time_gate=st.ignore_time_gate,
        is_test_runner=st.is_test_runner,
        logger=logger,
    )
    if cutoff_veto is not None:
        return False

    _df_today_5m, active_ohlcv, is_fresh_ohlcv = isolate_and_validate_today_5m_ohlcv(
        ohlcv_5m=st.ohlcv_5m,
        now_dt=st.now_dt,
        exch_sched=exch_sched,
        clean_sym=st.clean_sym,
        direction=spec.direction,
        is_test_runner=st.is_test_runner,
        ignore_time_gate=st.ignore_time_gate,
        logger=logger,
    )
    if not is_fresh_ohlcv:
        return False
    st.active_ohlcv = active_ohlcv

    from engine.index_velocity import calculate_roc_momentum

    if st.active_ohlcv is not None and len(st.active_ohlcv) >= 4:
        st.roc_metric = calculate_roc_momentum(st.active_ohlcv, symbol=st.clean_sym)
    else:
        st.roc_metric = calculate_roc_momentum(None, symbol=st.clean_sym)

    has_counter_candle = False
    if (
        st.active_ohlcv is not None
        and hasattr(st.active_ohlcv, "iloc")
        and len(st.active_ohlcv) >= 1
    ):
        try:
            col_c = "close" if "close" in st.active_ohlcv.columns else "Close"
            col_o = "open" if "open" in st.active_ohlcv.columns else "Open"
            col_h = "high" if "high" in st.active_ohlcv.columns else "High"
            col_l = "low" if "low" in st.active_ohlcv.columns else "Low"
            last_bar = st.active_ohlcv.iloc[-1]
            lb_c, lb_o = float(last_bar[col_c]), float(last_bar[col_o])
            lb_h, lb_l = float(last_bar[col_h]), float(last_bar[col_l])
            lb_rng = max(0.1, lb_h - lb_l)
            if spec.is_bullish:
                has_counter_candle = bool(lb_c > lb_o and (lb_c - lb_l) / lb_rng >= 0.60)
            else:
                has_counter_candle = bool(lb_c < lb_o and (lb_c - lb_l) / lb_rng <= 0.40)
        except Exception as e_bar:
            logger.debug("%s Candle reversal check bypassed: %s", spec.log_tag, e_bar)
    st.extra["has_counter_candle"] = has_counter_candle

    opposing_roc_veto = (
        (st.roc_metric.is_accelerating_down and st.roc_metric.roc_3bar <= -0.10)
        if spec.is_bullish
        else (st.roc_metric.is_accelerating_up and st.roc_metric.roc_3bar >= 0.10)
    )
    if opposing_roc_veto and not has_counter_candle:
        logger.info(
            "%s Suppressed %s setup on %s: Opposing ROC acceleration active (%s).",
            spec.log_tag,
            spec.option_type,
            st.clean_sym,
            st.roc_metric.summary,
        )
        return False

    try:
        if st.active_ohlcv is not None and len(st.active_ohlcv) >= 6 and not st.is_reversal_escape:
            of_div = st.get_or_eval_cvd(st.active_ohlcv)
            veto_key = "is_bearish_exhaustion" if spec.is_bullish else "is_bullish_absorption"
            if of_div.get(veto_key):
                logger.info(
                    "%s CVD Veto (%s) on %s (ratio %sx).",
                    spec.log_tag,
                    veto_key,
                    st.clean_sym,
                    of_div.get("cvd_divergence_ratio"),
                )
                return False
    except Exception as e_cvd:
        logger.debug("%s CVD gate notice: %s", spec.log_tag, e_cvd)

    obi_val, obi_ok = check_tbt_obi_directional_gate(
        clean_sym=st.clean_sym, direction=spec.direction, logger=logger
    )
    if not obi_ok:
        return False
    st.obi_50_val = obi_val
    return True


def _collect_and_score_contracts(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Filter ATM option chain band, rank by moneyness + 0DTE/IV scoring, resolve momentum."""
    st.is_bse = st.clean_sym in ("SENSEX", "BANKEX")
    st.opt_exchange = "BFO" if st.is_bse else "NFO"
    st.effective_vwap = st.vwap if (st.vwap and st.vwap > 0) else st.spot

    prep = prepare_directional_index_chain(
        underlying=st.underlying,
        clean_sym=st.clean_sym,
        spot=st.spot,
        chain=st.chain,
        opt_type=spec.option_type,
        curr_time=st.curr_time,
        now_dt=st.now_dt,
        logger=logger,
    )
    contracts = prep["contracts"]
    if not contracts:
        return False

    st.lot_sz = prep["lot_sz"]
    st.min_oi = prep["min_oi"]
    st.min_vol = prep["min_vol"]
    st.chain = prep["chain"]
    st.nearest_exp = prep["nearest_exp"]
    st.step_val = prep["step_val"]
    st.is_0dte_today = prep["is_0dte_today"]
    st.vix_val = prep["vix_val"]
    st.vix_regime_info = prep["vix_regime_info"]

    spot = st.spot
    step_val = st.step_val
    clean_sym = st.clean_sym
    curr_time = st.curr_time
    sign = spec.sign
    is_0dte = st.is_0dte_today
    vix_regime = st.vix_regime_info

    def _contract_score(c: Any) -> float:
        lp = float(getattr(c, "last_price", 0.0) or 0.0)
        vol = int(getattr(c, "volume", 0) or 0)
        oi = int(getattr(c, "oi", 0) or 1)
        vol_oi = min(4.0, vol / max(1, oi))
        c_strike = float(getattr(c, "strike", 0.0) or 0.0)
        # signed_dist < 0 for ITM (CE: K < S, PE: K > S); > 0 for OTM (CE: K > S, PE: K < S)
        signed_dist = (c_strike - spot) * sign
        dist_pts = abs(c_strike - spot)
        dist_pct = dist_pts / max(1.0, spot)

        moneyness_bonus = 0.0
        is_morning = curr_time < dtime(10, 30)
        if is_morning:
            if signed_dist < 0 and dist_pts <= (step_val * 2.1):
                moneyness_bonus = 35.0
            elif dist_pts <= (step_val * 0.65):
                moneyness_bonus = 25.0
            elif (
                signed_dist > 0
                and dist_pts <= (step_val * 1.15)
                and lp >= (25.0 if clean_sym == "NIFTY" else 60.0)
            ):
                moneyness_bonus = 22.0
            elif signed_dist > 0:
                moneyness_bonus = -((dist_pts / max(1.0, step_val)) * 18.0)
        else:
            if signed_dist < 0 and dist_pts <= (step_val * 1.35):
                moneyness_bonus = 30.0
            elif dist_pts <= (step_val * 0.55):
                moneyness_bonus = 25.0
            elif (
                signed_dist > 0
                and dist_pts <= (step_val * 1.15)
                and lp >= (25.0 if clean_sym == "NIFTY" else 60.0)
                and curr_time < dtime(13, 0)
            ):
                moneyness_bonus = 15.0
            elif signed_dist > 0:
                moneyness_bonus = -((dist_pts / max(1.0, step_val)) * 25.0)

        if clean_sym in ("SENSEX", "BANKEX"):
            ideal_prem = 250.0
        elif clean_sym in ("MIDCPNIFTY", "FINNIFTY"):
            ideal_prem = 45.0
        else:
            ideal_prem = 100.0 if clean_sym == "NIFTY" else 240.0
        prem_dist = abs(lp - ideal_prem) / ideal_prem if lp > 0 else 2.0

        if vix_regime.regime == "ULTRA_LOW_IV" and signed_dist < 0 and dist_pts <= (step_val * 2.2):
            moneyness_bonus += 18.0

        penny_trap_penalty = 0.0
        if is_0dte and signed_dist > 0:
            min_floor = 35.0 if clean_sym == "NIFTY" else 80.0
            if lp < min_floor:
                penny_trap_penalty = 150.0
            if curr_time >= dtime(13, 0):
                penny_trap_penalty += 300.0

        precision_adj = compute_index_contract_precision_adjustment(
            c, spot=spot, clean_sym=clean_sym, now_dt=st.now_dt
        )
        return (
            moneyness_bonus
            + (vol_oi * 10.0)
            + min(10.0, vol / 500.0)
            - (dist_pct * 600.0)
            - (prem_dist * 5.0)
            - penny_trap_penalty
            + precision_adj
        )

    contracts.sort(key=_contract_score, reverse=True)
    st.contracts = contracts
    best = contracts[0]
    st.cand_pchange = float(getattr(best, "pchange", 0.0) or 0.0)
    st.cand_vol = int(getattr(best, "volume", 0) or 0)
    st.cand_oi = int(getattr(best, "oi", 0) or 0)
    st.cand_vol_oi = round(st.cand_vol / max(1, st.cand_oi), 2)
    st.cand_oi_change = int(getattr(best, "oi_change", 0) or 0)
    st.cand_oi_roc = (
        round((st.cand_oi_change / max(1, st.cand_oi - st.cand_oi_change)) * 100.0, 1)
        if st.cand_oi > st.cand_oi_change and st.cand_oi_change > 0
        else 0.0
    )

    prev_close = st.prev_close
    d_open = st.day_open_price
    if spec.is_bullish:
        st.is_trend_day = bool(
            (prev_close and prev_close > 0 and (spot - prev_close) / prev_close * 100.0 >= 0.50)
            or (d_open and d_open > 0 and (spot - d_open) / d_open * 100.0 >= 0.35)
            or st.spot_open_escape
        )
        vwap_ok = spot > st.effective_vwap
    else:
        st.is_trend_day = bool(
            (prev_close and prev_close > 0 and (prev_close - spot) / prev_close * 100.0 >= 0.50)
            or (d_open and d_open > 0 and (d_open - spot) / d_open * 100.0 >= 0.35)
            or st.spot_open_escape
        )
        vwap_ok = st.effective_vwap <= 0 or spot < st.effective_vwap

    st.is_breakout_momentum = bool(
        vwap_ok
        and (
            (st.cand_pchange >= 10.0 and st.cand_vol >= st.min_vol)
            or (st.cand_pchange >= 10.0 and st.cand_vol_oi >= 0.35 and st.cand_vol >= st.min_vol)
            or (st.cand_pchange >= 10.0 and st.cand_vol >= int(st.min_vol * 1.5))
            or (bool(st.lead_info.get("aligned")) and st.cand_vol >= int(st.min_vol * 0.8))
            or st.is_opening_displacement
            or st.spot_open_escape
            or st.is_trend_day
        )
    )
    st.is_explosive_momentum = bool(
        vwap_ok
        and (
            (st.cand_vol_oi >= 1.0 and st.cand_vol >= st.min_vol * 2)
            or (st.cand_pchange >= 20.0 and st.cand_vol >= st.min_vol)
        )
    )
    return True


def run_pre_gates(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Execute Stage 1 (Breadth/Escape -> Timing/ROC/CVD/OBI -> Chain Contract Scoring)."""
    if not _eval_breadth_and_escape(spec, st):
        return False
    if not _eval_timing_roc_and_cvd(spec, st):
        return False
    if not _collect_and_score_contracts(spec, st):
        return False
    return True
