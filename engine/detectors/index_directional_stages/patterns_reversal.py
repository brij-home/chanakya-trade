"""
engine/detectors/index_directional_stages/patterns_reversal.py
──────────────────────────────────────────────────────────────
Stage 3 of unified CE/PE index setup detection:
- Central Pivot Range (CPR) & Camarilla H4/H5 / L4/L5 Expansion, Breakout & Proximity
- SMT Inter-Index Divergence & Locomotive Polarization Reversal
- PDH / PDL, PWH / PWL, Day High / Day Low Rejection & Demand Bounce
- VWAP Reclaim / Rejection & VWAP Breakout / Breakdown Regime Shift
"""

from __future__ import annotations

import logging
from datetime import time as dtime
from typing import Any

from engine.detectors.index_directional_spec import DirectionSpec, DirectionalEvalState

logger = logging.getLogger(__name__)


def _read_last_ohlcv_bar(ohlcv: Any) -> tuple[float, float, float, float] | None:
    if ohlcv is None or not hasattr(ohlcv, "iloc") or len(ohlcv) < 1:
        return None
    try:
        col_o = "open" if "open" in ohlcv.columns else "Open"
        col_h = "high" if "high" in ohlcv.columns else "High"
        col_l = "low" if "low" in ohlcv.columns else "Low"
        col_c = "close" if "close" in ohlcv.columns else "Close"
        b = ohlcv.iloc[-1]
        return float(b[col_o]), float(b[col_h]), float(b[col_l]), float(b[col_c])
    except Exception:
        return None


def _eval_cpr_and_camarilla(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Evaluate CPR trap veto, Camarilla L5/H5/L4/H4 signals, and CPR bounce/rejection."""
    cpr_data: dict[str, Any] = {}
    is_narrow_cpr = False
    is_wide_cpr = False
    cpr_top = 0.0
    cpr_bottom = 0.0
    cpr_pivot = 0.0
    cpr_width_pct = 0.0
    mandate_spread_afternoon = bool(st.extra.get("mandate_spread_afternoon", False))
    spot = st.spot
    clean_sym = st.clean_sym
    eff_vwap = st.effective_vwap
    is_5m_opp = bool(st.extra.get("is_5m_opp_trend", False))

    if st.prev_day_high and st.prev_day_low and st.prev_day_high > st.prev_day_low > 0:
        from engine.daily_levels import compute_daily_levels_from_prices, evaluate_cpr_gate

        ref_c = (
            st.prev_close
            if (st.prev_close and st.prev_close > 0)
            else (st.prev_day_high + st.prev_day_low) / 2.0
        )
        dl = compute_daily_levels_from_prices(clean_sym, st.prev_day_high, st.prev_day_low, ref_c)
        st.extra["dl"] = dl
        cpr_gate = evaluate_cpr_gate(
            clean_sym, spot, spec.direction, dl=dl, boundary_proximity_pct=0.0035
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

        if spec.is_bullish:
            gap_dl_late = False
            if getattr(dl, "pre_open", None) and isinstance(dl.pre_open, dict):
                try:
                    gap_dl_late = float(dl.pre_open.get("gap_pct", 0.0) or 0.0) >= 0.70
                except (ValueError, TypeError):
                    gap_dl_late = False
            d_open = st.day_open_price
            gap_pc_late = bool(
                st.prev_close
                and st.prev_close > 0
                and d_open
                and (d_open - st.prev_close) / st.prev_close * 100.0 >= 0.80
            )
            is_gap_late = bool(
                gap_dl_late
                or gap_pc_late
                or (
                    d_open
                    and (
                        (st.prev_close and st.prev_close > 0 and d_open >= st.prev_close * 1.008)
                        or (cam_h4 > 0 and d_open >= cam_h4 * 0.999)
                        or (cam_h5 > 0 and d_open >= cam_h5 * 0.998)
                    )
                )
            )
            max_vwap_h5 = (
                0.85
                if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX", "MIDCPNIFTY")
                else (0.60 if is_gap_late else 0.40)
            )
            if cam_h5 > 0 and spot >= cam_h5 * 0.9990:
                if not is_gap_late or (
                    eff_vwap and (spot - eff_vwap) / eff_vwap * 100.0 >= max_vwap_h5
                ):
                    return False
            if (
                st.curr_time >= dtime(13, 30)
                and st.day_low
                and st.day_low > 0
                and cam_range > 0
                and (spot - st.day_low) >= (1.25 * cam_range)
                and not st.is_test_runner
            ):
                if (
                    st.is_cam_extreme_expansion
                    or st.is_breakout_momentum
                    or st.is_explosive_momentum
                ):
                    mandate_spread_afternoon = True
                else:
                    return False

        if not st.is_test_runner and cpr_gate.is_vetoed:
            logger.info("%s Suppressed: %s.", spec.log_tag, cpr_gate.veto_reason)
            return False

        is_narrow_cpr = cpr_gate.is_narrow
        is_wide_cpr = cpr_gate.is_wide
        cpr_data = {
            "pivot": round(cpr_pivot, 1),
            "tc": round(cpr_top, 1),
            "bc": round(cpr_bottom, 1),
            "width_pct": round(cpr_width_pct, 3),
            "is_narrow": is_narrow_cpr,
            "is_wide": is_wide_cpr,
            "cam_h3": round(cam_h3, 1),
            "cam_h4": round(cam_h4, 1),
            "cam_l3": round(cam_l3, 1),
            "cam_l4": round(cam_l4, 1),
        }
        if spec.is_bullish:
            cpr_data["cam_h5"] = round(cam_h5, 1)
        else:
            cpr_data["cam_l5"] = round(cam_l5, 1)
        st.signal_tags["cpr_data"] = cpr_data

        bar = _read_last_ohlcv_bar(st.active_ohlcv)
        if spec.is_bullish:
            if (
                cam_h5 > 0
                and spot >= cam_h5 * 0.9990
                and (
                    st.is_cam_extreme_expansion
                    or st.is_breakout_momentum
                    or st.is_explosive_momentum
                )
            ):
                st.signals.append("CAMARILLA_H5_EXPANSION")
                st.signal_tags["camarilla_h5_expansion"] = {
                    "cam_h5": round(cam_h5, 1),
                    "expansion_pct": round((spot - cam_h5) / cam_h5 * 100.0, 3),
                    "is_narrow_cpr": is_narrow_cpr,
                }
            elif (
                cam_h4 > 0
                and spot >= cam_h4
                and (spot - cam_h4) / cam_h4 * 100.0 <= 0.65
                and st.is_breakout_momentum
            ):
                valid_h4 = True
                if bar is not None:
                    b_o, b_h, b_l, b_c = bar
                    b_rng = max(0.1, b_h - b_l)
                    u_wick_pct = (b_h - max(b_c, b_o)) / b_rng * 100.0
                    is_star = (u_wick_pct >= 35.0) or (b_c < b_o and (b_h - b_c) / b_rng >= 0.50)
                    valid_h4 = (not is_star) and (b_c >= cam_h4 * 0.9995)
                if valid_h4:
                    st.signals.append("CAMARILLA_H4_BREAKOUT")
                    st.signal_tags["camarilla_h4_breakout"] = {
                        "cam_h4": round(cam_h4, 1),
                        "breakout_pct": round((spot - cam_h4) / cam_h4 * 100.0, 3),
                        "is_narrow_cpr": is_narrow_cpr,
                    }
            elif (
                cam_h4 > 0
                and spot < cam_h4
                and (cam_h4 - spot) / cam_h4 * 100.0 <= 0.35
                and not is_5m_opp
            ):
                if eff_vwap <= 0 or spot >= eff_vwap * 0.998:
                    valid_prox = True
                    if bar is not None:
                        b_o, b_h, b_l, b_c = bar
                        b_rng = max(0.1, b_h - b_l)
                        if ((b_h - max(b_c, b_o)) / b_rng * 100.0) >= 40.0 and b_c < b_o:
                            valid_prox = False
                    if valid_prox:
                        st.signals.append("CAMARILLA_H4_PROXIMITY")
                        st.signal_tags["camarilla_h4_proximity"] = {
                            "cam_h4": round(cam_h4, 1),
                            "proximity_pct": round((cam_h4 - spot) / cam_h4 * 100.0, 3),
                            "is_narrow_cpr": is_narrow_cpr,
                        }

            # CPR Demand Bounce
            cpr_top_prox = abs(spot - cpr_top) / max(1.0, cpr_top) * 100.0
            drop_dh_pct = (
                ((st.day_high - spot) / max(1.0, st.day_high)) * 100.0
                if (st.day_high and st.day_high > 0)
                else 0.0
            )
            is_dead_cat = (eff_vwap > 0 and spot <= eff_vwap * 0.9995) and drop_dh_pct >= 0.25
            if spot >= cpr_top and cpr_top_prox <= 0.25 and not is_5m_opp and not is_dead_cat:
                valid_cpr = True
                if bar is not None:
                    b_o, b_h, b_l, b_c = bar
                    b_rng = max(0.1, b_h - b_l)
                    l_wick_pct = (min(b_c, b_o) - b_l) / b_rng * 100.0
                    is_declining = b_c < b_o and (b_h - b_c) / b_rng >= 0.60
                    has_bounce = (l_wick_pct >= 35.0) or (b_c > b_o and (b_c - b_l) / b_rng >= 0.40)
                    valid_cpr = (not is_declining) and has_bounce
                if valid_cpr:
                    st.signals.append("CPR_DEMAND_BOUNCE")
                    st.signal_tags["cpr_demand_bounce"] = {
                        "cpr_top": round(cpr_top, 1),
                        "proximity_pct": round(cpr_top_prox, 3),
                        "is_narrow_cpr": is_narrow_cpr,
                    }
        else:
            if (
                cam_l5 > 0
                and spot <= cam_l5 * 1.0010
                and (
                    st.is_cam_extreme_expansion
                    or st.is_breakout_momentum
                    or st.is_explosive_momentum
                )
            ):
                st.signals.append("CAMARILLA_L5_EXPANSION")
                st.signal_tags["camarilla_l5_expansion"] = {
                    "cam_l5": round(cam_l5, 1),
                    "expansion_pct": round((cam_l5 - spot) / cam_l5 * 100.0, 3),
                    "is_narrow_cpr": is_narrow_cpr,
                }
            elif (
                cam_l4 > 0
                and spot <= cam_l4
                and (cam_l4 - spot) / cam_l4 * 100.0 <= 0.65
                and st.is_breakout_momentum
            ):
                valid_l4 = True
                if bar is not None:
                    b_o, b_h, b_l, b_c = bar
                    b_rng = max(0.1, b_h - b_l)
                    l_wick_pct = (min(b_c, b_o) - b_l) / b_rng * 100.0
                    is_hammer = (l_wick_pct >= 35.0) or (b_c > b_o and (b_c - b_l) / b_rng >= 0.50)
                    valid_l4 = (not is_hammer) and (b_c <= cam_l4 * 1.0005)
                if valid_l4:
                    st.signals.append("CAMARILLA_L4_BREAKDOWN")
                    st.signal_tags["camarilla_l4_breakdown"] = {
                        "cam_l4": round(cam_l4, 1),
                        "breakdown_pct": round((cam_l4 - spot) / cam_l4 * 100.0, 3),
                        "is_narrow_cpr": is_narrow_cpr,
                    }
            elif (
                cam_l4 > 0
                and spot > cam_l4
                and (spot - cam_l4) / cam_l4 * 100.0 <= 0.35
                and not is_5m_opp
            ):
                if eff_vwap <= 0 or spot <= eff_vwap * 1.002:
                    valid_prox = True
                    if bar is not None:
                        b_o, b_h, b_l, b_c = bar
                        b_rng = max(0.1, b_h - b_l)
                        if ((min(b_c, b_o) - b_l) / b_rng * 100.0) >= 40.0 and b_c > b_o:
                            valid_prox = False
                    if valid_prox:
                        st.signals.append("CAMARILLA_L4_PROXIMITY")
                        st.signal_tags["camarilla_l4_proximity"] = {
                            "cam_l4": round(cam_l4, 1),
                            "proximity_pct": round((spot - cam_l4) / cam_l4 * 100.0, 3),
                            "is_narrow_cpr": is_narrow_cpr,
                        }

            # CPR Supply Rejection
            cpr_btm_prox = abs(spot - cpr_bottom) / max(1.0, cpr_bottom) * 100.0
            if spot <= cpr_bottom and cpr_btm_prox <= 0.25 and not is_5m_opp:
                valid_cpr = True
                if bar is not None:
                    b_o, b_h, b_l, b_c = bar
                    b_rng = max(0.1, b_h - b_l)
                    u_wick_pct = (b_h - max(b_c, b_o)) / b_rng * 100.0
                    is_adv_green = b_c > b_o and (b_c - b_l) / b_rng >= 0.60
                    has_rej = (u_wick_pct >= 35.0) or (b_c < b_o and (b_h - b_c) / b_rng >= 0.40)
                    valid_cpr = (not is_adv_green) and has_rej
                if valid_cpr:
                    st.signals.append("CPR_SUPPLY_REJECTION")
                    st.signal_tags["cpr_supply_rejection"] = {
                        "cpr_bottom": round(cpr_bottom, 1),
                        "proximity_pct": round(cpr_btm_prox, 3),
                        "is_narrow_cpr": is_narrow_cpr,
                    }

    st.cpr_top = cpr_top
    st.cpr_bottom = cpr_bottom
    st.cpr_pivot = cpr_pivot
    st.is_narrow_cpr = is_narrow_cpr
    st.is_wide_cpr = is_wide_cpr
    st.extra["mandate_spread_afternoon"] = mandate_spread_afternoon
    return True


def _eval_smt_pd_pw_day_extreme(spec: DirectionSpec, st: DirectionalEvalState) -> None:
    """Detect SMT divergence, PDH/PDL, PWH/PWL, and Day Low/High bounce/rejection."""
    spot = st.spot
    clean_sym = st.clean_sym
    eff_vwap = st.effective_vwap
    is_5m_opp = bool(st.extra.get("is_5m_opp_trend", False))

    # 0. SMT Divergence + Locomotive Polarization
    anchor_lvl = st.day_low if spec.is_bullish else st.day_high
    if anchor_lvl and anchor_lvl > 0:
        prox = abs(spot - anchor_lvl) / max(1.0, anchor_lvl) * 100.0
        if prox <= 0.35:
            try:
                from engine.smt_divergence import evaluate_smt_divergence

                smt_res = evaluate_smt_divergence(
                    clean_sym,
                    spec.direction,
                    spot,
                    primary_day_high=st.day_high,
                    primary_day_low=st.day_low,
                    primary_vwap=eff_vwap,
                    quotes_map=st.quotes_map,
                )
                if smt_res and smt_res.is_trap and smt_res.divergence_type == spec.smt_trap_type:
                    sig_name = (
                        "SMT_BULLISH_DIVERGENCE" if spec.is_bullish else "SMT_BEARISH_DIVERGENCE"
                    )
                    st.signals.append(sig_name)
                    tag_k = (
                        "smt_bullish_divergence" if spec.is_bullish else "smt_bearish_divergence"
                    )
                    st.signal_tags[tag_k] = {
                        "sibling_index": smt_res.sibling_symbol,
                        "rationale": smt_res.rationale,
                        ("day_low" if spec.is_bullish else "day_high"): anchor_lvl,
                        "spot": spot,
                    }
            except Exception as e_smt:
                logger.debug("%s SMT extreme check skipped: %s", spec.log_tag, e_smt)

            if not spec.is_bullish:
                try:
                    from engine.market_regime_gate import evaluate_market_regime

                    mrg = evaluate_market_regime()
                    if (
                        mrg
                        and getattr(mrg, "is_locomotive_polarized", False)
                        and getattr(mrg, "ad_ratio", 1.0) <= 0.45
                    ):
                        st.signals.append("LOCOMOTIVE_POLARIZATION_DISTRIBUTION")
                        st.signal_tags["locomotive_polarization_distribution"] = {
                            "locomotive_detail": getattr(mrg, "locomotive_detail", ""),
                            "ad_ratio": getattr(mrg, "ad_ratio", 1.0),
                            "day_high": st.day_high,
                            "spot": spot,
                        }
                except Exception as e_loco:
                    logger.debug("%s Loco check skipped: %s", spec.log_tag, e_loco)

    # 1. PDL Demand Rejection / PDH Supply Rejection
    pd_lvl = st.prev_day_low if spec.is_bullish else st.prev_day_high
    pd_sig = "PDL_DEMAND_REJECTION" if spec.is_bullish else "PDH_SUPPLY_REJECTION"
    pd_tag = "pdl_demand_rejection" if spec.is_bullish else "pdh_supply_rejection"
    if pd_lvl and pd_lvl > 0:
        if spec.is_bullish:
            pd_prox = (pd_lvl - (st.day_low or spot)) / pd_lvl * 100.0
            excur = (spot - (st.day_low or spot)) / max(1.0, spot) * 100.0 if st.day_low else 0.0
        else:
            pd_prox = ((st.day_high or spot) - pd_lvl) / pd_lvl * 100.0
            excur = ((st.day_high or spot) - spot) / max(1.0, spot) * 100.0 if st.day_high else 0.0
        dist_pd = abs(spot - pd_lvl) / pd_lvl * 100.0
        if -0.1 <= pd_prox <= 0.5 and 0.10 <= excur <= 0.45 and dist_pd <= 0.45:
            st.signals.append(pd_sig)
            st.signal_tags[pd_tag] = (
                {
                    "prev_day_low": pd_lvl,
                    "day_low": st.day_low,
                    "pdl_proximity_pct": round(pd_prox, 3),
                    "bounce_pct": round(excur, 3),
                    "spot_dist_pct": round(dist_pd, 3),
                }
                if spec.is_bullish
                else {
                    "prev_day_high": pd_lvl,
                    "day_high": st.day_high,
                    "pdh_proximity_pct": round(pd_prox, 3),
                    "retreat_pct": round(excur, 3),
                    "spot_dist_pct": round(dist_pd, 3),
                }
            )

    # 2. PWL Demand / PWH Supply Rejection
    pw_lvl = st.prev_week_level
    if pw_lvl and pw_lvl > 0 and pd_sig not in st.signals:
        if spec.is_bullish:
            pw_prox = (pw_lvl - (st.day_low or spot)) / pw_lvl * 100.0
            excur = (spot - (st.day_low or spot)) / max(1.0, spot) * 100.0 if st.day_low else 0.0
        else:
            pw_prox = ((st.day_high or spot) - pw_lvl) / pw_lvl * 100.0
            excur = ((st.day_high or spot) - spot) / max(1.0, spot) * 100.0 if st.day_high else 0.0
        dist_pw = abs(spot - pw_lvl) / pw_lvl * 100.0
        if -0.15 <= pw_prox <= 0.4 and 0.12 <= excur <= 0.45 and dist_pw <= 0.45:
            st.signals.append(pd_sig)
            st.signal_tags[pd_tag] = (
                {
                    "level_type": "PWL",
                    "prev_week_low": pw_lvl,
                    "day_low": st.day_low,
                    "pwl_proximity_pct": round(pw_prox, 3),
                    "bounce_pct": round(excur, 3),
                    "spot_dist_pct": round(dist_pw, 3),
                }
                if spec.is_bullish
                else {
                    "level_type": "PWH",
                    "prev_week_high": pw_lvl,
                    "day_high": st.day_high,
                    "pwh_proximity_pct": round(pw_prox, 3),
                    "retreat_pct": round(excur, 3),
                    "spot_dist_pct": round(dist_pw, 3),
                }
            )

    # 2b. Day Low Demand Bounce / Day High Supply Rejection
    bar = _read_last_ohlcv_bar(st.active_ohlcv)
    opt_receptive = (st.cand_pchange >= -8.0) or (st.cand_vol_oi >= 1.2) or st.is_breakout_momentum
    if spec.is_bullish and st.day_low and st.day_low > 0 and pd_sig not in st.signals:
        dl_bounce_pct = (spot - st.day_low) / max(1.0, st.day_low) * 100.0
        is_below_vwap = bool(eff_vwap > 0 and spot <= eff_vwap * 0.9995)
        has_bounce = True
        if bar is not None:
            b_o, b_h, b_l, b_c = bar
            b_rng = max(0.1, b_h - b_l)
            l_wick = (min(b_c, b_o) - b_l) / b_rng * 100.0
            has_bounce = (l_wick >= 38.0) or (b_c > b_o and (b_c - b_l) / b_rng >= 0.50)
        drop_dh = (
            ((st.day_high - spot) / max(1.0, st.day_high)) * 100.0
            if (st.day_high and st.day_high > 0)
            else 0.0
        )
        dead_cat = is_below_vwap and drop_dh >= 0.85
        if is_below_vwap:
            ok_last_bar = bar is not None and bar[3] > bar[0]
            valid_dl = (
                not dead_cat
                and (0.18 <= dl_bounce_pct <= 0.60)
                and (has_bounce or opt_receptive)
                and (not is_5m_opp or st.cand_vol_oi >= 1.2 or ok_last_bar)
            )
        else:
            valid_dl = (0.10 <= dl_bounce_pct <= 0.50) and opt_receptive
        if valid_dl:
            st.signals.append("DAY_LOW_DEMAND_BOUNCE")
            st.signal_tags["day_low_demand_bounce"] = {
                "day_low": st.day_low,
                "spot": spot,
                "dl_bounce_pct": round(dl_bounce_pct, 3),
            }
    elif (not spec.is_bullish) and st.day_high and st.day_high > 0 and pd_sig not in st.signals:
        dh_retreat_pct = (st.day_high - spot) / max(1.0, st.day_high) * 100.0
        is_above_vwap = bool(eff_vwap > 0 and spot >= eff_vwap * 1.0005)
        has_rej = True
        if bar is not None:
            b_o, b_h, b_l, b_c = bar
            b_rng = max(0.1, b_h - b_l)
            u_wick = (b_h - max(b_c, b_o)) / b_rng * 100.0
            has_rej = (u_wick >= 38.0) or (b_c < b_o and (b_h - b_c) / b_rng >= 0.50)
        if is_above_vwap:
            valid_dh = (
                (0.10 <= dh_retreat_pct <= 0.60)
                and has_rej
                and opt_receptive
                and (not is_5m_opp or st.cand_vol_oi >= 2.0)
            )
        else:
            valid_dh = (0.10 <= dh_retreat_pct <= 0.50) and opt_receptive
        if valid_dh:
            st.signals.append("DAY_HIGH_SUPPLY_REJECTION")
            st.signal_tags["day_high_supply_rejection"] = {
                "day_high": st.day_high,
                "spot": spot,
                "dh_retreat_pct": round(dh_retreat_pct, 3),
            }


def _eval_vwap_flip_signals(spec: DirectionSpec, st: DirectionalEvalState) -> None:
    """Detect VWAP Reclaim/Rejection and VWAP Breakout/Breakdown regime flips."""
    spot = st.spot
    eff_vwap = st.effective_vwap
    clean_sym = st.clean_sym
    if eff_vwap <= 0:
        return

    bar = _read_last_ohlcv_bar(st.active_ohlcv)
    max_env = 0.25 if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "BANKEX") else 0.18
    vwap_bo_cap = (
        0.75
        if clean_sym in ("SENSEX", "BANKEX")
        else (0.55 if clean_sym in ("BANKNIFTY", "FINNIFTY", "MIDCPNIFTY") else 0.45)
    )
    is_opening_buffer = bool(st.extra.get("is_opening_buffer", False))

    if spec.is_bullish and spot > eff_vwap:
        reclaim_pct = (spot - eff_vwap) / eff_vwap * 100.0
        dl_vs_vwap = (eff_vwap - (st.day_low or spot)) / eff_vwap * 100.0 if st.day_low else 0.0
        recent_flush = False
        if (
            st.active_ohlcv is not None
            and hasattr(st.active_ohlcv, "iloc")
            and len(st.active_ohlcv) >= 2
        ):
            try:
                col_c = "close" if "close" in st.active_ohlcv.columns else "Close"
                col_o = "open" if "open" in st.active_ohlcv.columns else "Open"
                col_h = "high" if "high" in st.active_ohlcv.columns else "High"
                lb, pb = st.active_ohlcv.iloc[-1], st.active_ohlcv.iloc[-2]
                if float(lb[col_c]) < float(lb[col_o]) or float(lb[col_h]) < float(pb[col_h]):
                    recent_flush = True
            except Exception as e_f:
                logger.debug("%s Flush check skipped: %s", spec.log_tag, e_f)
        flush_dh = (
            ((st.day_high - spot) / max(1.0, st.day_high) * 100.0)
            if (st.day_high and st.day_high > 0 and spot < st.day_high)
            else 0.0
        )
        desc_flush = (
            flush_dh >= 0.15
            and recent_flush
            and ((st.day_high - spot) > (spot - (st.day_low or spot)))
        )
        has_reclaim = True
        if bar is not None:
            b_o, b_h, b_l, b_c = bar
            b_rng = max(0.1, b_h - b_l)
            u_wick_pct = (b_h - max(b_c, b_o)) / b_rng * 100.0
            has_reclaim = (b_c >= eff_vwap * 0.9995) and (u_wick_pct <= 40.0)
        if (
            dl_vs_vwap >= -0.1
            and (0.03 <= reclaim_pct <= max_env)
            and not desc_flush
            and has_reclaim
        ):
            st.signals.append("VWAP_RECLAIM")
            st.signal_tags["vwap_reclaim"] = {
                "vwap": eff_vwap,
                "spot": spot,
                "vwap_reclaim_pct": round(reclaim_pct, 3),
                "day_low": st.day_low,
                "day_low_vs_vwap_pct": round(dl_vs_vwap, 3),
            }

        if "VWAP_BREAKOUT" not in st.signals and not is_opening_buffer:
            bo_pct = (spot - eff_vwap) / eff_vwap * 100.0
            has_bo_bar = True
            if bar is not None:
                b_o, b_h, b_l, b_c = bar
                b_rng = max(0.1, b_h - b_l)
                has_bo_bar = (b_c >= eff_vwap * 0.9995) and (
                    b_c >= b_o or (b_c - b_l) / b_rng >= 0.35
                )
            mom_rec = st.cand_vol_oi >= 1.1 or st.cand_pchange >= 8.0 or st.is_breakout_momentum
            if 0.04 <= bo_pct <= vwap_bo_cap and dl_vs_vwap >= 0.08 and has_bo_bar and mom_rec:
                st.signals.append("VWAP_BREAKOUT")
                st.signal_tags["vwap_breakout"] = {
                    "vwap": eff_vwap,
                    "spot": spot,
                    "vwap_bo_pct": round(bo_pct, 3),
                    "day_low": st.day_low,
                    "day_low_vs_vwap_pct": round(dl_vs_vwap, 3),
                    "vol_oi": st.cand_vol_oi,
                    "opt_pchange": st.cand_pchange,
                }
    elif (not spec.is_bullish) and spot < eff_vwap:
        fail_pct = (eff_vwap - spot) / eff_vwap * 100.0
        dh_vs_vwap = ((st.day_high or spot) - eff_vwap) / eff_vwap * 100.0 if st.day_high else 0.0
        bounce_dl = (
            ((spot - st.day_low) / max(1.0, st.day_low) * 100.0)
            if (st.day_low and st.day_low > 0 and spot > st.day_low)
            else 0.0
        )
        asc_bounce = bounce_dl >= 0.15 and bounce_dl >= fail_pct
        is_c_bear = True
        if bar is not None:
            b_o, b_h, b_l, b_c = bar
            b_rng = max(0.1, b_h - b_l)
            if b_c > b_o and (b_h - b_c) / b_rng < 0.25:
                is_c_bear = False
        if dh_vs_vwap >= -0.1 and (0.03 <= fail_pct <= max_env) and not asc_bounce and is_c_bear:
            st.signals.append("VWAP_REJECTION")
            st.signal_tags["vwap_rejection"] = {
                "vwap": eff_vwap,
                "spot": spot,
                "vwap_fail_pct": round(fail_pct, 3),
                "day_high": st.day_high,
                "day_high_vs_vwap_pct": round(dh_vs_vwap, 3),
            }

        if "VWAP_BREAKDOWN" not in st.signals and not is_opening_buffer:
            bd_pct = (eff_vwap - spot) / eff_vwap * 100.0
            has_bd_bar = True
            if bar is not None:
                b_o, b_h, b_l, b_c = bar
                b_rng = max(0.1, b_h - b_l)
                has_bd_bar = (b_c <= eff_vwap * 0.9998) and (
                    b_c <= b_o or (b_h - b_c) / b_rng >= 0.45
                )
            mom_rec = st.cand_vol_oi >= 1.1 or st.cand_pchange >= 8.0 or st.is_breakout_momentum
            if 0.04 <= bd_pct <= vwap_bo_cap and dh_vs_vwap >= 0.08 and has_bd_bar and mom_rec:
                st.signals.append("VWAP_BREAKDOWN")
                st.signal_tags["vwap_breakdown"] = {
                    "vwap": eff_vwap,
                    "spot": spot,
                    "vwap_bd_pct": round(bd_pct, 3),
                    "day_high": st.day_high,
                    "day_high_vs_vwap_pct": round(dh_vs_vwap, 3),
                    "vol_oi": st.cand_vol_oi,
                    "opt_pchange": st.cand_pchange,
                }


def run_patterns_reversal(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Execute Stage 3 (CPR/Camarilla, SMT/PD/PW/Day-Extreme, VWAP Flip patterns)."""
    st.extra["is_opening_buffer"] = bool(
        (st.curr_time < dtime(9, 18) if st.is_opening_displacement else st.curr_time < dtime(9, 25))
        and not st.ignore_time_gate
        and (not st.is_test_runner or st.ref_time is not None)
    )
    if not _eval_cpr_and_camarilla(spec, st):
        return False
    _eval_smt_pd_pw_day_extreme(spec, st)
    _eval_vwap_flip_signals(spec, st)
    return True
