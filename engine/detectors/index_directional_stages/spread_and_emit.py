"""
engine/detectors/index_directional_stages/spread_and_emit.py
──────────────────────────────────────────────────────────────
Stage 6 of unified CE/PE index setup detection:
- Defined-risk hedged spread construction (`BULL_CALL_SPREAD` / `BEAR_PUT_SPREAD`)
- OTE, No-Chase, ADR runway, 0DTE theta/pin traps & Dual-Blueprint assembly
- Emits canonical `AutoAlert` with parity metrics & `actionable_plan`
"""

from __future__ import annotations

import logging
import math
from datetime import time as dtime
from typing import Any, Optional

from engine.alert_identity import generate_alert_id, get_session_phase_slot
from engine.alert_model import AutoAlert
from engine.detectors.index_directional_risk import build_delta_translated_spot_trigger
from engine.detectors.index_directional_spec import DirectionSpec, DirectionalEvalState
from engine.detectors.index_option_common import (
    compute_structural_sniper_anchors,
    has_sufficient_adr_runway,
)
from market.instruments import format_strike

logger = logging.getLogger(__name__)


def _build_hedged_spread(spec: DirectionSpec, st: DirectionalEvalState) -> dict[str, Any] | None:
    """Build Bull Call Spread (CE) or Bear Put Spread (PE) and determine mandatory vs optional routing."""
    clean_sym = st.clean_sym
    spot = st.spot
    strike = st.extra["strike"]
    opt_ltp = st.extra["opt_ltp"]
    contract_sym = st.extra["contract_sym"]
    exp_date = st.extra["exp_date"]
    exp_type = st.extra["exp_type"]
    vel_score = st.extra["vel_score"]
    vel_regime = st.extra["vel_regime"]
    is_low_vix = bool(
        (st.vix_val is not None and float(st.vix_val) > 0.0 and float(st.vix_val) < 13.0)
        or st.extra.get("is_low_vix_range")
    )
    is_explosive = bool(
        st.is_institutional_thrust
        or vel_score >= 75
        or any(
            s in st.signals
            for s in (
                ("DAY_HIGH_BREAKOUT" if spec.is_bullish else "DAY_LOW_BREAKDOWN"),
                ("CAMARILLA_H5_EXPANSION" if spec.is_bullish else "CAMARILLA_L5_EXPANSION"),
                ("CAMARILLA_H4_BREAKOUT" if spec.is_bullish else "CAMARILLA_L4_BREAKDOWN"),
            )
        )
        or vel_regime == "LEADER_EXPANSION"
    )
    is_chop_regime = bool(
        not is_explosive
        and (
            (
                dtime(11, 30) <= st.now_dt.time() <= dtime(14, 0)
                and vel_score < 65
                and not any(s in spec.coiling_signals for s in st.signals)
            )
            or is_low_vix
            or vel_regime == "CHOP_PINNED"
            or vel_score < 55
        )
    )

    dte = 7
    try:
        from engine.alert_expiry import get_expiry_metadata

        exp_meta = get_expiry_metadata(exp_date, exp_type, clean_sym, contract_sym)
        if exp_meta and "dte" in exp_meta:
            dte = max(0, int(exp_meta["dte"]))
    except Exception as e_exp:
        logger.debug("%s DTE metadata lookup skipped: %s", spec.log_tag, e_exp)

    width_tbl = {
        ("BANKNIFTY", "BANKEX"): (100.0, 300.0, 500.0, 400.0),
        ("SENSEX",): (100.0, 400.0, 700.0, 600.0),
        ("MIDCPNIFTY",): (25.0, 75.0, 125.0, 100.0),
        ("NIFTY", "FINNIFTY"): (50.0, 100.0, 200.0, 150.0),
    }
    step, w_chop, w_exp, w_trend = 50.0, 100.0, 200.0, 150.0
    for keys, vals in width_tbl.items():
        if clean_sym in keys:
            step, w_chop, w_exp, w_trend = vals
            break
    min_width = w_chop if is_chop_regime else (w_exp if is_explosive else w_trend)
    regime_label = (
        "CHOP / RANGE DEFENSE"
        if is_chop_regime
        else ("HIGH-VELOCITY MOMENTUM / THRUST" if is_explosive else "TREND CONTINUATION")
    )
    if dte >= 8:
        dte_scale = max(1.0, min(2.5, math.sqrt(dte / 5.0)))
        min_width = float(math.ceil((min_width * dte_scale) / max(1.0, step)) * step)
    regime_note = f"{regime_label} ({int(min_width)} pt width)"

    from engine.options_hedging import get_0dte_intraday_phase
    from market.options import compute_chain_gex, compute_options_iv_skew
    from engine.options_backtest import bs_delta

    zero_dte_phase = get_0dte_intraday_phase(
        clean_sym, now_dt=st.now_dt, contract_symbol=contract_sym, expiry_date=exp_date, dte=dte
    )
    iv_skew = compute_options_iv_skew(st.chain, spot, clean_sym)
    gex_data = compute_chain_gex(st.chain, spot, underlying=clean_sym, lot_size=st.lot_sz)
    st.gex_data = gex_data

    opt_iv = st.extra["opt_iv"]
    live_iv_frac = (opt_iv / 100.0) if (opt_iv and opt_iv > 0) else None
    iv_val = live_iv_frac or max(0.10, (st.vix_val / 100.0) if st.vix_val else 0.14)
    opt_delta = st.extra["opt_delta"]
    long_delta = (
        opt_delta
        if opt_delta is not None
        else bs_delta(spot, strike, dte, iv_val, spec.option_type)
    )

    sign = spec.sign
    otm_target = (
        max(strike + min_width, (round(spot / step) * step) + step)
        if spec.is_bullish
        else min(strike - min_width, (round(spot / step) * step) - step)
    )
    target_short_delta = 0.28 * sign
    otm_cand = None
    if st.chain:
        if spec.is_bullish:
            pref = [
                c
                for c in st.chain
                if getattr(c, "option_type", "") == "CE"
                and getattr(c, "strike", 0.0) >= max(strike + min_width * 0.75, spot + step * 0.25)
                and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
            ]
            fb = [
                c
                for c in st.chain
                if getattr(c, "option_type", "") == "CE"
                and getattr(c, "strike", 0.0) > max(strike, spot)
                and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
            ]
        else:
            pref = [
                c
                for c in st.chain
                if getattr(c, "option_type", "") == "PE"
                and getattr(c, "strike", 0.0) <= min(strike - min_width * 0.75, spot - step * 0.25)
                and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
            ]
            fb = [
                c
                for c in st.chain
                if getattr(c, "option_type", "") == "PE"
                and getattr(c, "strike", 0.0) < min(strike, spot)
                and float(getattr(c, "last_price", 0.0) or 0.0) > 0.0
            ]

        if pref:
            d_viable = [
                c
                for c in pref
                if abs(
                    long_delta
                    - bs_delta(
                        spot, float(getattr(c, "strike", 0.0)), dte, iv_val, spec.option_type
                    )
                )
                >= 0.12
            ]
            if d_viable:
                pref = d_viable
            opp_wall_cap = (
                float(
                    (gex_data.get("call_wall") if gex_data else 0.0) or st.max_call_oi_strike or 0.0
                )
                if spec.is_bullish
                else float(
                    (gex_data.get("put_wall") if gex_data else 0.0) or st.max_put_oi_strike or 0.0
                )
            )
            pref.sort(
                key=lambda c: (
                    abs(
                        bs_delta(
                            spot, float(getattr(c, "strike", 0.0)), dte, iv_val, spec.option_type
                        )
                        - target_short_delta
                    )
                    * 2.0
                    + (
                        abs((float(getattr(c, "last_price", 0.0)) / max(1.0, opt_ltp)) - 0.45)
                        if opt_ltp > 0
                        else 0.0
                    )
                    + abs(float(getattr(c, "strike", 0.0)) - otm_target) / max(1.0, step) * 0.1
                    + (
                        0.45
                        if (
                            opp_wall_cap > 0
                            and (
                                (
                                    spec.is_bullish
                                    and opp_wall_cap >= strike + step
                                    and float(getattr(c, "strike", 0.0)) > opp_wall_cap
                                )
                                or (
                                    (not spec.is_bullish)
                                    and opp_wall_cap <= strike - step
                                    and float(getattr(c, "strike", 0.0)) < opp_wall_cap
                                )
                            )
                        )
                        else 0.0
                    )
                )
            )
            otm_cand = pref[0]
        elif fb:
            fb.sort(key=lambda c: abs(getattr(c, "strike", 0.0) - otm_target))
            otm_cand = fb[0]

    sell_strike = otm_target
    sell_prem = 0.0
    short_quoted = False
    if otm_cand:
        c_s = float(getattr(otm_cand, "strike", 0.0) or 0.0)
        c_b = float(getattr(otm_cand, "bid", 0.0) or 0.0)
        c_l = float(getattr(otm_cand, "last_price", 0.0) or 0.0)
        c_p = c_b if c_b > 0 else c_l
        if ((c_s > strike) if spec.is_bullish else (c_s < strike)) and c_p > 0.0:
            sell_strike, sell_prem, short_quoted = c_s, c_p, True

    actual_width = max(0.0, (sell_strike - strike) * sign)
    short_delta = bs_delta(spot, sell_strike, dte, iv_val, spec.option_type)
    net_spread_delta = round(long_delta - short_delta, 2)

    now_time = st.now_dt.time()
    is_midday = (dtime(11, 15) <= now_time <= dtime(13, 15)) or (
        (dtime(11, 30) <= now_time <= dtime(14, 0)) and vel_score < 70
    )
    is_term_close = (
        (now_time >= dtime(14, 45)) and not st.ignore_time_gate and not st.is_test_runner
    )
    net_gex = gex_data.get("net_gex", 0.0) if gex_data else 0.0
    gex_regime = gex_data.get("gamma_regime", "NEUTRAL") if gex_data else "NEUTRAL"
    gex_flip = gex_data.get("gex_flip_strike", 0.0) if gex_data else 0.0
    gex_pin_ok = (
        bool(
            gex_regime == "POSITIVE_GAMMA_PIN"
            and net_gex > 0
            and float(gex_data.get("call_gex", 0.0) or 0.0) > 0.0
            and float(gex_data.get("put_gex", 0.0) or 0.0) > 0.0
            and int(gex_data.get("contracts_analyzed", 0) or 0) >= 2
        )
        if gex_data
        else False
    )
    is_0dte = st.is_0dte_today or (exp_date and exp_date == st.now_dt.strftime("%Y-%m-%d"))
    is_0dte_midday = bool(is_0dte and dtime(11, 30) <= now_time < dtime(13, 30))
    is_0dte_late = bool(is_0dte and now_time >= dtime(13, 30))
    is_gex_pin_active = gex_pin_ok and (
        abs(spot - gex_flip) / max(1.0, spot) < 0.0075
        or abs(spot - strike) / max(1.0, spot) < 0.0075
    )

    mandate_aft = bool(st.extra.get("mandate_spread_afternoon"))
    is_high_iv = bool(st.extra.get("is_high_iv_risk"))
    is_wide_risk = bool(st.extra.get("is_wide_spot_risk"))
    spread_pct = float(st.extra.get("bid_ask_spread_pct", 0.0))
    is_wall_coll = bool(st.extra.get("is_wall_collision"))

    mandate_reason = "Defined Risk / Theta & Wall Defense"
    if mandate_aft:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = "Defined Risk / Late-Day Theta Defense"
        guidance = f"🚀 AFTERNOON TREND EXPANSION: Execute defined-risk {spec.spread_title} only to eliminate late-day theta decay."
    elif st.vix_regime_info.mandate_spread or is_low_vix:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = (
            "Defined Risk / Low-VIX Theta Defense"
            if is_low_vix
            else "Defined Risk / High-VIX IV Defense"
        )
        guidance = (
            f"⚠️ LOW-VIX REGIME (India VIX {st.vix_val:.1f} < 13.0): Execute defined-risk {spec.spread_title} only."
            if is_low_vix
            else f"⚠️ {st.vix_regime_info.description}"
        )
    elif is_high_iv:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = "Defined Risk / High-VIX IV Defense"
        guidance = f"⚠️ HIGH-VIX REGIME (India VIX {st.vix_val:.1f} >= 17.5): Execute defined-risk {spec.spread_title} or Deep ITM only."
    elif is_0dte_late:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = "Defined Risk / 0DTE Theta Collapse Defense"
        guidance = (
            f"⚠️ 0DTE LATE SESSION THETA COLLAPSE: Execute defined-risk {spec.spread_title} only."
        )
    elif is_0dte_midday:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = "Defined Risk / 0DTE Midday Theta Defense"
        guidance = f"⚠️ 0DTE MIDDAY THETA TRAP: Execute defined-risk {spec.spread_title} only."
    elif is_gex_pin_active:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = "Defined Risk / Positive Gamma Pin Defense"
        guidance = f"⚠️ POSITIVE DEALER GAMMA PIN (Net GEX +₹{net_gex / 1e7:,.1f} Cr): {spec.spread_title} required."
    elif is_wide_risk:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = f"Defined Risk / Wide Spot Stop ({st.extra['actual_spot_risk']:.0f} pts)"
        guidance = f"🛡️ WIDE STRUCTURAL SPOT RISK ({st.extra['actual_spot_risk']:.1f} pts): Execute defined-risk {spec.spread_title}."
    elif spread_pct > 2.5:
        pref_veh = "SPREAD_ONLY"
        mandate_reason = "Defined Risk / Wide Bid-Ask Defense"
        guidance = f"⚠️ WIDE BID-ASK SPREAD ({spread_pct:.1f}%): Execute defined-risk {spec.spread_title} only using strict limit orders."
    elif is_midday:
        pref_veh = "HEDGED_SPREAD"
        mandate_reason = "Defined Risk / Midday Chop Defense"
        guidance = f"⚠️ MIDDAY CHOP WINDOW: Execute {spec.spread_title} to avoid theta decay."
    elif gex_regime == "NEGATIVE_GAMMA_ACCELERATION" and (
        (spot >= gex_flip) if spec.is_bullish else (spot <= gex_flip)
    ):
        pref_veh = "NAKED_OPTION_OR_SPREAD"
        guidance = (
            f"🚀 NEGATIVE DEALER GAMMA ACCELERATION: pro-trend hedging fuels {spec.cascade_verb}."
        )
    else:
        pref_veh = "NAKED_OPTION_OR_SPREAD"
        guidance = f"High Momentum: Fast scalpers can trade Naked {spec.option_type}; for defined risk, trade {spec.spread_title}."

    if is_wall_coll and mandate_reason == "Defined Risk / Theta & Wall Defense":
        mandate_reason = "Defined Risk / Opposing OI Wall Defense"

    is_spread_mandated = bool(
        mandate_aft
        or st.vix_regime_info.mandate_spread
        or is_low_vix
        or is_high_iv
        or is_0dte_midday
        or is_0dte_late
        or is_wall_coll
        or is_gex_pin_active
        or is_wide_risk
        or (spread_pct > 2.5)
    )

    hedge_plan = None
    valid_spread_dir = (sell_strike > strike) if spec.is_bullish else (sell_strike < strike)
    if short_quoted and opt_ltp > 0 and sell_prem > 0 and valid_spread_dir:
        net_debit = round(opt_ltp - sell_prem, 2)
        s_width = round((sell_strike - strike) * sign, 2)
        if 0.0 < net_debit < s_width:
            max_loss = round(net_debit * st.lot_sz, 2)
            max_profit = round((s_width - net_debit) * st.lot_sz, 2)
            be_spot = round(strike + (net_debit * sign), 2)
            rr_sp = round(max_profit / max_loss, 2) if max_loss > 0 else 0.0
            eff_regime_label = (
                "WIDE STRUCTURE SPREAD"
                if actual_width > w_exp
                else (
                    "TREND CONTINUATION"
                    if (is_chop_regime and actual_width > w_trend)
                    else regime_label
                )
            )
            bk_70_val = round(net_debit + 0.70 * (actual_width - net_debit), 2)
            sp_sl_val = round(net_debit * 0.50, 2)
            spot_ref_note = (
                f"or if Spot touches ₹{sell_strike:,.0f}"
                if dte <= 1
                else f"Expiry Pin: Spot ₹{sell_strike:,.0f}"
            )
            hedge_plan = {
                "strategy": spec.spread_strategy_name,
                "sentiment": spec.direction,
                "preferred_vehicle": pref_veh if not is_spread_mandated else "SPREAD_ONLY",
                "mandate_reason": mandate_reason,
                "dte": dte,
                "description": f"Buy {format_strike(strike)} {spec.option_type} & Sell {format_strike(sell_strike)} {spec.option_type} (Defined Risk / Capped Loss)",
                "buy_leg": f"BUY {clean_sym} {format_strike(strike)} {spec.option_type} @ ₹{opt_ltp:,.1f}",
                "sell_leg": f"SELL {clean_sym} {format_strike(sell_strike)} {spec.option_type} @ ₹{sell_prem:,.1f}",
                "net_debit_per_share": net_debit,
                "net_debit_total": max_loss,
                "max_loss": max_loss,
                "max_profit": max_profit,
                "breakeven_spot": be_spot,
                "risk_reward": f"1:{rr_sp:.1f}",
                "lot_size": st.lot_sz,
                "strike_width": actual_width,
                "entry_spot": spot,
                "buy_strike": strike,
                "sell_strike": sell_strike,
                "short_strike": sell_strike,
                "long_delta": round(long_delta, 2),
                "short_delta": round(short_delta, 2),
                "net_spread_delta": net_spread_delta,
                "net_delta": net_spread_delta,
                "adaptive_regime": f"{eff_regime_label} ({int(actual_width)} pt width)"
                if actual_width > 0
                else regime_note,
                "greeks": {
                    "long_delta": round(long_delta, 2),
                    "short_delta": round(short_delta, 2),
                    "net_delta": net_spread_delta,
                },
                "booking_target_70": bk_70_val,
                "spread_stop_loss": sp_sl_val,
                "booking_rule": (
                    f"Book 70%–80% Max Profit (Net Spread value ₹{bk_70_val:,.1f}; {spot_ref_note}). "
                    f"Stop loss below ₹{sp_sl_val:,.1f} spread value."
                ),
                "margin_benefit_note": "SEBI Hedged Margin: ~70% margin reduction when executing both legs simultaneously.",
                "peace_of_mind_benefit": "Zero Theta Bleed — short OTM leg finances time decay. Maximum risk strictly capped.",
                "execution_guidance": guidance,
                "legs": [
                    {
                        "side": "BUY",
                        "strike": strike,
                        "option_type": spec.option_type,
                        "premium": opt_ltp,
                        "lots": 1,
                        "qty": st.lot_sz,
                    },
                    {
                        "side": "SELL",
                        "strike": sell_strike,
                        "option_type": spec.option_type,
                        "premium": sell_prem,
                        "lots": 1,
                        "qty": st.lot_sz,
                    },
                ],
            }

    if is_spread_mandated and not hedge_plan:
        return None
    if is_term_close and not is_spread_mandated:
        return None

    wall_gex = st.get_or_eval_wall(
        direction=spec.direction,
        max_ce_oi_change=int(st.extra.get("max_ce_oi_change", 0) or 0) if spec.is_bullish else 0,
        max_pe_oi_change=0 if spec.is_bullish else int(st.extra.get("max_pe_oi_change", 0) or 0),
        gex_regime=gex_regime,
        curr_time=now_time,
    )
    if wall_gex["is_wall_collision"]:
        is_wall_coll = True
        if wall_gex["should_veto"] and not hedge_plan and not st.is_test_runner:
            return None

    dl = st.extra.get("dl")
    adr_daily = float(getattr(dl, "atr_14", 0.0) or 0.0) if dl else 0.0
    adr_ok, _ = has_sufficient_adr_runway(
        direction=spec.direction,
        spot=spot,
        atr_daily=adr_daily,
        day_high=st.day_high,
        day_low=st.day_low,
        spot_sl_pts=abs(spot - float(st.extra["underlying_spot_sl"] or spot)),
        is_explosive=st.is_explosive_momentum,
        is_squeeze_or_unwind=bool(st.extra.get("is_squeeze_unwind")),
    )
    if not adr_ok and not hedge_plan and not st.is_test_runner:
        return None
    if (
        is_low_vix or is_0dte_midday or is_0dte_late or (is_wall_coll and not st.is_test_runner)
    ) and not hedge_plan:
        return None

    return {
        "hedge_plan": hedge_plan,
        "is_spread_mandated": is_spread_mandated,
        "is_chop_regime": is_chop_regime,
        "is_0dte_midday": is_0dte_midday,
        "is_wall_collision": is_wall_coll,
        "zero_dte_phase": zero_dte_phase,
        "iv_skew": iv_skew,
        "gex_data": gex_data,
        "actual_width": actual_width,
        "regime_note": regime_note,
    }


def run_spread_and_emit(spec: DirectionSpec, st: DirectionalEvalState) -> bool:
    """Execute Stage 6 (Spread Construction, OTE/VPIN Enrichment, Dual-Blueprint & AutoAlert)."""
    sp_res = _build_hedged_spread(spec, st)
    if sp_res is None:
        return False

    hedge_plan = sp_res["hedge_plan"]
    is_spread_mandated = sp_res["is_spread_mandated"]
    clean_sym = st.clean_sym
    spot = st.spot
    strike = st.extra["strike"]
    opt_ltp = st.extra["opt_ltp"]
    contract_sym = st.extra["contract_sym"]
    opt_type = spec.option_type
    sl_prem = st.extra["sl_premium"]
    t0_5_prem = st.extra["t0_5_premium"]
    t1_prem = st.extra["t1_premium"]
    t2_prem = st.extra["t2_premium"]
    t3_prem = st.extra["t3_premium"]
    rr_str = st.extra["rr_str"]
    net_rr_str = st.extra["net_rr_str"]
    max_loss_rupees = st.extra["max_loss_rupees"]
    t1_pct = st.extra["t1_pct"]
    eff_vwap = st.effective_vwap
    signals = st.signals
    signal_tags = st.signal_tags
    stage = st.stage
    underlying_spot_sl = st.extra["underlying_spot_sl"]
    effective_atr_5m = st.extra["effective_atr_5m"]
    headline = st.extra["headline"]
    summary = st.extra["summary"]
    fractal_info = st.extra["fractal_info"]
    is_limit_pb = st.extra["is_limit_pullback"]
    eff_entry_type = st.extra["effective_entry_type"]
    eff_trig_opt = st.extra["effective_trigger_opt"]
    best = st.extra["best"]

    act_verb = (
        ("BULL CALL SPREAD" if spec.is_bullish else "BEAR PUT SPREAD")
        if (is_spread_mandated and hedge_plan)
        else spec.opt_action
    )
    target_inst = (
        f"{clean_sym} {format_strike(strike)}/{format_strike(hedge_plan['sell_strike'])} {spec.spread_title}"
        if (is_spread_mandated and hedge_plan)
        else contract_sym
    )

    sniper_plan = None
    if opt_ltp > 0:
        try:
            from engine.index_adaptive_regime import compute_sniper_execution_plan

            s_trig, s_inv, s_t1 = compute_structural_sniper_anchors(
                direction=spec.direction,
                spot=spot,
                spot_sl=underlying_spot_sl,
                atr_5m=effective_atr_5m,
                day_high=st.day_high,
                day_low=st.day_low,
                effective_vwap=eff_vwap,
            )
            sniper_plan = compute_sniper_execution_plan(
                symbol=clean_sym,
                direction=spec.direction,
                spot=spot,
                trigger_level=s_trig,
                invalidation_level=s_inv,
                target_1=s_t1,
                opt_ltp=opt_ltp,
                setup_name=signals[0],
                lot_size=st.lot_sz,
            )
        except Exception as e_sn:
            logger.debug("%s Sniper plan error: %s", spec.log_tag, e_sn)

    entry_min = round(max(0.5, opt_ltp * 0.96), 1) if opt_ltp > 0 else spot
    entry_max = round(opt_ltp * 1.015, 1) if opt_ltp > 0 else spot
    entry_range_str = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"
    no_chase_lvl = (
        round(opt_ltp * 1.035, 1)
        if opt_ltp > 0
        else round(spot * (1.003 if spec.is_bullish else 0.997), 1)
    )

    pb_plan = None
    vpin_val: Optional[float] = None
    vpin_reg: Optional[str] = None
    poc_mig: Optional[str] = None
    try:
        from engine.pullback_level_resolver import resolve_pullback_entry

        pb_plan = resolve_pullback_entry(
            symbol=clean_sym,
            direction=spec.direction,
            spot=spot,
            vwap=eff_vwap,
            day_high=st.day_high,
            day_low=st.day_low,
            prefer_options=True,
            df_5m=st.active_ohlcv,
            gex_context={"call_wall": st.max_call_oi_strike, "put_wall": st.max_put_oi_strike},
        )
    except Exception as e_pb:
        logger.debug("%s Pullback enrichment skipped: %s", spec.log_tag, e_pb)

    if st.active_ohlcv is not None and len(st.active_ohlcv) >= 6:
        try:
            flow_df = st.active_ohlcv
            if "volume" not in flow_df.columns or float(flow_df["volume"].astype(float).sum()) <= 0:
                from engine.index_flow_proxy import resolve_index_flow_dataframe

                aug_f, _, _ = resolve_index_flow_dataframe(
                    clean_sym, flow_df, timeframe="5m", allow_rest_futures=False
                )
                if aug_f is not None:
                    flow_df = aug_f
            if "volume" in flow_df.columns and float(flow_df["volume"].astype(float).sum()) > 0:
                from analysis.order_flow import compute_vpin
                from analysis.volume_profile import compute_developing_poc_migration

                vp = compute_vpin(clean_sym, flow_df)
                if vp is not None:
                    vpin_val = round(float(getattr(vp, "vpin", 0.0) or 0.0), 4)
                    vpin_reg = str(getattr(vp, "toxicity_regime", "") or "")
                pm = compute_developing_poc_migration(flow_df)
                if isinstance(pm, dict) and pm.get("poc_migration"):
                    poc_mig = str(pm["poc_migration"])
        except Exception as e_vp:
            logger.debug("%s VPIN/POC check skipped: %s", spec.log_tag, e_vp)

    eagle = getattr(st.adaptive_regime, "eagle", None) if st.adaptive_regime else None
    tiger = getattr(st.adaptive_regime, "tiger", None) if st.adaptive_regime else None
    if is_spread_mandated:
        annotated_hl = f"🛡️ [HEDGED SPREAD MANDATE] {headline}"
    elif tiger and tiger.mandate == "MOMENTUM_EXPANSION":
        annotated_hl = f"🚀 [TIGER POUNCE] {headline}"
    elif tiger and tiger.mandate == "TURTLE_SOUP_RANGE_FADE":
        annotated_hl = f"⚡ [TURTLE SOUP FADE] {headline}"
    else:
        annotated_hl = headline

    brk_check = (
        (
            "DAY_HIGH_BREAKOUT",
            "CAMARILLA_H4_BREAKOUT",
            "VWAP_BREAKOUT",
            "BREAKOUT_RETEST_EXPANSION",
            "MOMENTUM_EXPANSION",
        )
        if spec.is_bullish
        else (
            "DAY_LOW_BREAKDOWN",
            "CAMARILLA_L4_BREAKDOWN",
            "VWAP_BREAKDOWN",
            "BREAKDOWN_RETEST_EXPANSION",
            "MOMENTUM_EXPANSION",
        )
    )
    is_breakout_type = bool(
        st.is_breakout_momentum
        or st.is_institutional_thrust
        or any(s in signals for s in brk_check)
    )

    spot_pivot = 0.0
    cam_p_sig = "CAMARILLA_H4_PROXIMITY" if spec.is_bullish else "CAMARILLA_L4_PROXIMITY"
    day_p_sig = "DAY_HIGH_PROXIMITY" if spec.is_bullish else "DAY_LOW_PROXIMITY"
    if cam_p_sig in signals:
        spot_pivot = float(
            signal_tags.get(cam_p_sig.lower(), {}).get("pivot_level")
            or (st.day_high if spec.is_bullish else st.day_low)
            or 0.0
        )
    elif day_p_sig in signals:
        spot_pivot = float((st.day_high if spec.is_bullish else st.day_low) or 0.0)
    ask_p = float(getattr(best, "best_ask", 0.0) or getattr(best, "ask", 0.0) or 0.0)
    if is_limit_pb:
        p_sl_trig, p_sl_px = eff_trig_opt, eff_trig_opt
        prox_exec = f"LIMIT_ON_PULLBACK_₹{eff_trig_opt:,.1f}"
    else:
        p_sl_trig, p_sl_px, prox_exec = build_delta_translated_spot_trigger(
            spot=spot,
            spot_pivot=spot_pivot,
            direction=spec.direction,
            opt_ltp=opt_ltp,
            ask=ask_p,
            eff_delta=st.extra["eff_delta"],
            opt_gamma=st.extra["opt_gamma"] or 0.0,
        )
        if stage == "PRIMED" and p_sl_trig > 0:
            eff_trig_opt = p_sl_trig
    # Ensure breakout triggers never sit strictly above the no-chase ceiling (prevents guaranteed self-veto on ignition)
    if opt_ltp > 0 and eff_trig_opt > 0 and not is_limit_pb and eff_trig_opt > opt_ltp:
        no_chase_lvl = round(max(opt_ltp, eff_trig_opt) * 1.035, 1)

    pb_sigs = (
        ("PDL_DEMAND_REJECTION", "CPR_DEMAND_BOUNCE", "TREND_PULLBACK_RECLAIM", "DEMAND_ZONE_SWEEP")
        if spec.is_bullish
        else (
            "PDH_SUPPLY_REJECTION",
            "CPR_SUPPLY_REJECTION",
            "TREND_PULLBACK_REJECTION",
            "SUPPLY_ZONE_SWEEP",
        )
    )
    if "VALUE_BASE_ACCUMULATION" in signals:
        exec_trig_str, conf_rule = f"LIMIT_IN_OTE_ZONE_₹{entry_range_str}", "LIMIT_ON_PULLBACK_OTE"
        exec_notes = f"Value Base Accumulation: Place LIMIT order in OTE zone ({entry_range_str}). Stop at ₹{sl_prem:,.1f}."
    elif any(s in signals for s in pb_sigs):
        exec_trig_str, conf_rule = f"LIMIT_ON_PULLBACK_₹{entry_range_str}", "LIMIT_ON_PULLBACK_OTE"
        exec_notes = f"Pullback/Rejection Execution: Enter in OTE zone ({entry_range_str}). Stop at ₹{sl_prem:,.1f}."
    elif cam_p_sig in signals or day_p_sig in signals:
        lvl_k = (
            "cam_h4"
            if (spec.is_bullish and cam_p_sig in signals)
            else (
                "cam_l4" if cam_p_sig in signals else ("day_high" if spec.is_bullish else "day_low")
            )
        )
        t_key = cam_p_sig.lower() if cam_p_sig in signals else day_p_sig.lower()
        lvl = signal_tags.get(t_key, {}).get(lvl_k, spot)
        exec_trig_str = f"BUY_ON_{t_key.upper()}_₹{lvl:,.1f}"
        conf_rule = (
            "BREACH_OR_1M_CLOSE_ABOVE_LEVEL"
            if spec.is_bullish
            else "BREACH_OR_1M_CLOSE_BELOW_LEVEL"
        )
        exec_notes = f"⚡ Pre-Move Proximity: Stage BUY SL-LIMIT (Trigger ₹{p_sl_trig:,.1f}, Limit ₹{p_sl_px:,.1f}). Stop at ₹{sl_prem:,.1f}."
    elif is_breakout_type:
        exec_trig_str = f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if opt_ltp else "ON_BREAKOUT_CLOSE"
        conf_rule = "1_MIN_CANDLE_CLOSE_MANDATORY"
        exec_notes = (
            f"Wait for 1-minute candle close confirmation above ₹{opt_ltp:,.1f}."
            if opt_ltp
            else "Wait for candle confirmation."
        )
    else:
        exec_trig_str = f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if opt_ltp else "ON_TRIGGER"
        conf_rule = "1_MIN_CANDLE_CLOSE_MANDATORY"
        exec_notes = f"Enter on confirmation above ₹{opt_ltp:,.1f}."

    is_penny_trap = bool(
        sp_res["zero_dte_phase"].get("is_0dte")
        and opt_ltp < (35.0 if clean_sym == "NIFTY" else 80.0)
    )
    regime_verdict = (
        "MARKET_FAVORS_NAKED"
        if (st.is_explosive_momentum or st.extra["vel_score"] >= 70)
        and not (
            sp_res["is_chop_regime"]
            or sp_res["is_0dte_midday"]
            or st.extra.get("is_high_iv_risk")
            or is_penny_trap
        )
        else "HEDGE_RECOMMENDED"
    )
    route_a = {
        "route": "ROUTE_A_NAKED",
        "title": "Route A: Naked High Convexity",
        "contract": contract_sym,
        "strike": strike,
        "option_type": opt_type,
        "recommended_entry": opt_ltp,
        "entry_range": entry_range_str,
        "stop_loss": sl_prem,
        "target_1": t1_prem,
        "target_2": t2_prem,
        "target_moonshot": t3_prem,
        "risk_reward": rr_str,
        "max_loss_rupees": max_loss_rupees,
        "convexity": "100% Uncapped Gamma Acceleration",
        "is_favored": bool(regime_verdict == "MARKET_FAVORS_NAKED"),
        "execution_guidance": "High Convexity: Fast scalpers execute Naked with strict 1R stop loss.",
    }
    route_b = {
        "route": "ROUTE_B_SPREAD",
        "title": "Route B: Dynamic Adaptive Spread",
        "strategy": (hedge_plan or {}).get("strategy", spec.spread_strategy_name),
        "description": (hedge_plan or {}).get("description", ""),
        "buy_leg": (hedge_plan or {}).get("buy_leg", ""),
        "sell_leg": (hedge_plan or {}).get("sell_leg", ""),
        "strike_width": (hedge_plan or {}).get("strike_width", sp_res["actual_width"]),
        "adaptive_regime": (hedge_plan or {}).get("adaptive_regime", sp_res["regime_note"]),
        "net_debit_per_share": (hedge_plan or {}).get("net_debit_per_share", 0.0),
        "max_loss_rupees": (hedge_plan or {}).get("max_loss", 0.0),
        "max_profit_rupees": (hedge_plan or {}).get("max_profit", 0.0),
        "risk_reward": (hedge_plan or {}).get("risk_reward", ""),
        "is_favored": bool(regime_verdict != "MARKET_FAVORS_NAKED"),
        "execution_guidance": "Defined Risk Defense: Execute Hedged Spread to eliminate theta bleed.",
    }

    rvol_val = next(
        (
            float(signal_tags.get(k, {}).get("rvol"))
            for k in (
                "trend_pullback",
                "demand_zone_sweep",
                "supply_zone_sweep",
                "double_bottom_bounce",
                "double_top_breakdown",
            )
            if signal_tags.get(k, {}).get("rvol")
        ),
        None,
    )
    gex_data = sp_res["gex_data"]
    pdl_sw = spec.is_bullish and (
        "PDL_DEMAND_REJECTION" in signals
        or (
            "FAILED_DAY_LOW_BREAKDOWN" in signals
            and bool(
                st.prev_day_low
                and st.day_low
                and st.day_low <= st.prev_day_low * 1.001
                and spot >= st.prev_day_low * 0.999
            )
        )
    )
    pdh_sw = (not spec.is_bullish) and (
        "PDH_SUPPLY_REJECTION" in signals
        or (
            "FAILED_DAY_HIGH_BREAKOUT" in signals
            and bool(
                st.prev_day_high
                and st.day_high
                and st.day_high >= st.prev_day_high * 0.999
                and spot <= st.prev_day_high * 1.001
            )
        )
    )
    day_low_sw = spec.is_bullish and any(
        s in ("FAILED_DAY_LOW_BREAKDOWN", "DEMAND_ZONE_SWEEP") for s in signals
    )
    day_high_sw = (not spec.is_bullish) and any(
        s in ("FAILED_DAY_HIGH_BREAKOUT", "SUPPLY_ZONE_SWEEP") for s in signals
    )
    sweep_sigs = (
        (
            "PDL_DEMAND_REJECTION",
            "FAILED_DAY_LOW_BREAKDOWN",
            "DEMAND_ZONE_SWEEP",
            "INTRADAY_CAPITULATION_REVERSAL",
        )
        if spec.is_bullish
        else (
            "PDH_SUPPLY_REJECTION",
            "FAILED_DAY_HIGH_BREAKOUT",
            "SUPPLY_ZONE_SWEEP",
            "INTRADAY_CAPITULATION_TOP",
        )
    )
    thrust_k = (
        "institutional_expansion_thrust" if spec.is_bullish else "institutional_expansion_breakdown"
    )
    thrust_det = signal_tags.get(thrust_k, {})

    reversal_style_sigs = {
        "FAILED_DAY_LOW_BREAKDOWN",
        "FAILED_DAY_HIGH_BREAKOUT",
        "INTRADAY_CAPITULATION_REVERSAL",
        "INTRADAY_CAPITULATION_TOP",
        "PDL_DEMAND_REJECTION",
        "PDH_SUPPLY_REJECTION",
        "DAY_LOW_DEMAND_BOUNCE",
        "DAY_HIGH_SUPPLY_REJECTION",
        "ACCUMULATION_BOTTOM",
        "DISTRIBUTION_TOP",
        "DEMAND_ZONE_SWEEP",
        "SUPPLY_ZONE_SWEEP",
        "SMT_BULLISH_DIVERGENCE",
        "SMT_BEARISH_DIVERGENCE",
    }
    counter_cpr_style = (
        (st.cpr_bottom > 0 and spot < st.cpr_bottom * 0.997)
        if spec.is_bullish
        else (st.cpr_top > 0 and spot > st.cpr_top * 1.003)
    )
    resolved_setup_style = (
        "REVERSAL"
        if (any(s in reversal_style_sigs for s in signals) or counter_cpr_style)
        else "CONTINUATION"
    )

    alert = AutoAlert(
        alert_id=generate_alert_id(
            clean_sym,
            spec.alert_type,
            variant=f"{spec.variant_prefix}-{format_strike(strike).replace('.', 'p')}-{get_session_phase_slot(st.now_dt)}",
        ),
        alert_type=spec.alert_type,
        stage=stage,
        symbol=clean_sym,
        exchange=st.opt_exchange,
        direction=spec.direction,
        setup_style=resolved_setup_style,
        headline=annotated_hl,
        summary=f"{summary} | OTE: {entry_range_str} | No Chase > ₹{no_chase_lvl:,.1f} | Rule: 50% @ T1 -> SL to BE",
        ltp=opt_ltp or spot,
        trigger_level=eff_trig_opt,
        entry_type=eff_entry_type,
        ttl_seconds=900 if is_limit_pb else 0,
        target_level=t1_prem,
        stop_loss=sl_prem,
        no_chase_boundary=no_chase_lvl,
        strike=strike,
        option_type=opt_type,
        contract_symbol=contract_sym,
        expiry_date=st.extra["exp_date"],
        expiry_type=st.extra["exp_type"],
        underlying_spot=spot,
        option_premium=opt_ltp or None,
        market_status=st.mkt_status.get("status", "SESSION_OPEN"),
        is_live=st.is_authentic,
        environment=st.alert_env,
        liquidity_status=st.extra["liquidity_status"],
        bid_ask_spread_pct=st.extra["bid_ask_spread_pct"],
        segment="FNO_INDEX",
        lot_size=st.lot_sz,
        confidence=st.extra["confidence"],
        created_at=st.now_iso,
        metrics={
            "strike": strike,
            "delta": st.extra["opt_delta"],
            "gamma": st.extra["opt_gamma"],
            "iv": st.extra["opt_iv"],
            "dte": st.extra["dte_days"],
            "is_0dte": st.extra["is_0dte"],
            "oi": st.extra["oi"],
            "oi_change": st.extra["oi_change"],
            "volume": st.extra["volume"],
            "vol_oi_ratio": st.extra["vol_oi_ratio"],
            "rvol": rvol_val,
            "spot": spot,
            "vwap": eff_vwap,
            "spot_to_vwap_pct": round(((spot - eff_vwap) / max(1.0, eff_vwap)) * 100, 2),
            "lot_size": st.lot_sz,
            "liquidity": st.extra["liq_audit"],
            "liquidity_status": st.extra["liquidity_status"],
            "bid_ask_spread_pct": st.extra["bid_ask_spread_pct"],
            "execution_friction_badge": st.extra["execution_friction_badge"],
            "gex_call_wall": gex_data.get("call_wall") if gex_data else None,
            "gex_put_wall": gex_data.get("put_wall") if gex_data else None,
            "zero_gamma_level": gex_data.get("gex_flip_strike") if gex_data else None,
            "gamma_regime": gex_data.get("gamma_regime") if gex_data else "NEUTRAL",
            "net_gex": gex_data.get("net_gex") if gex_data else 0.0,
            "signals": signals,
            "signal_tags": signal_tags,
            "hedge_plan": hedge_plan,
            "choch": bool(fractal_info.get("has_micro_choch"))
            or any(s in spec.choch_signals for s in signals),
            "mss": any(s in spec.choch_signals for s in signals),
            "pdl_sweep": pdl_sw,
            "pdh_sweep": pdh_sw,
            "day_low_sweep": day_low_sw,
            "day_high_sweep": day_high_sw,
            "has_structural_sweep": bool(fractal_info.get("has_micro_sweep"))
            or any(s in sweep_sigs for s in signals),
            "day_high": st.day_high,
            "day_low": st.day_low,
            "prev_day_high": st.prev_day_high,
            "prev_day_low": st.prev_day_low,
            "pcr": st.pcr_val,
            "heavyweights_posture": st.extra.get("hw_posture", {}).get("summary", "UNAVAILABLE"),
            "hbcm": st.extra.get("hbcm_dict", {}),
            "max_call_oi_strike": st.max_call_oi_strike,
            "max_put_oi_strike": st.max_put_oi_strike,
            "call_wall_dist_pct": st.extra.get("wall_dist_pct") if spec.is_bullish else None,
            "put_wall_dist_pct": st.extra.get("wall_dist_pct") if not spec.is_bullish else None,
            "is_call_wall_collision": sp_res["is_wall_collision"] if spec.is_bullish else False,
            "is_put_wall_collision": sp_res["is_wall_collision"] if not spec.is_bullish else False,
            "is_short_squeeze_unwind": bool(st.extra.get("is_squeeze_unwind"))
            if spec.is_bullish
            else False,
            "is_long_unwinding_flush": bool(st.extra.get("is_squeeze_unwind"))
            if not spec.is_bullish
            else False,
            "cpr": signal_tags.get("cpr_data", {}),
            "cpr_data": signal_tags.get("cpr_data", {}),
            "cpr_type": "NARROW" if st.is_narrow_cpr else ("WIDE" if st.is_wide_cpr else "AVERAGE"),
            "is_narrow_cpr": st.is_narrow_cpr,
            "is_wide_cpr": st.is_wide_cpr,
            "roc_momentum": st.roc_metric.to_dict(),
            "premium_velocity": round(st.extra["prem_vel"], 2),
            "oi_roc": st.cand_oi_roc,
            "obv_divergence": st.extra["obv_div_val"],
            "dmi_triple_verdict": st.extra["dmi_model_val"],
            "vsa_signal": st.extra["vsa_signal_val"],
            "avwap_bias": st.extra["avwap_bias_val"],
            "cvd_divergence": st.cvd_divergence_status,
            "cvd_ratio": thrust_det.get("cvd_ratio", 1.0),
            "obi_50": round(st.obi_50_val, 3) if st.obi_50_val is not None else None,
            "spot_invalidation_anchor": underlying_spot_sl,
            "underlying_sl": underlying_spot_sl,
            "structural_spot_sl": underlying_spot_sl,
            "underlying_symbol": clean_sym,
            "detector": spec.alert_type,
            "is_institutional_thrust": st.is_institutional_thrust,
            "thrust_details": thrust_det,
            "breakout_bar_low": thrust_det.get("breakout_bar_low"),
            "breakout_bar_high": thrust_det.get("breakout_bar_high"),
            "india_vix": st.vix_val,
            "is_high_iv_risk": st.extra.get("is_high_iv_risk", False),
            "friction_pts": st.extra["friction_pts"],
            "net_risk_reward": net_rr_str,
            "max_loss_rupees": max_loss_rupees,
            "target_0_5_premium": t0_5_prem,
            "target_1_premium": t1_prem,
            "target_2_premium": t2_prem,
            "target_3_premium": t3_prem,
            "stop_loss_premium": sl_prem,
            "entry_premium": opt_ltp,
            "eagle_regime": eagle.to_dict() if eagle else None,
            "tiger_mandate": tiger.to_dict() if tiger else None,
            "sniper_plan": sniper_plan.to_dict() if sniper_plan else None,
            "limit_entry_zone": f"₹{pb_plan.entry_zone_min:,.1f} - ₹{pb_plan.entry_zone_max:,.1f}"
            if pb_plan
            else entry_range_str,
            "limit_entry_mid": pb_plan.entry_zone_mid if pb_plan else None,
            "vpin": vpin_val,
            "vpin_regime": vpin_reg,
            "developing_poc_migration": poc_mig,
            "structural_ote_anchors": pb_plan.metadata.get("anchor_tags", [])
            if pb_plan and isinstance(pb_plan.metadata, dict)
            else [],
            "gex_headroom_status": pb_plan.metadata.get("gex_headroom_status")
            if pb_plan and isinstance(pb_plan.metadata, dict)
            else None,
            "regime_verdict": regime_verdict,
            "route_a_naked": route_a,
            "route_b_spread": route_b,
            "zero_dte_phase": sp_res["zero_dte_phase"],
            "iv_skew": sp_res["iv_skew"],
            "delta_source": "CHAIN_GREEK"
            if st.extra["has_qualified_delta"]
            else "ESTIMATED_FALLBACK",
            "is_wide_spot_risk": st.extra["is_wide_spot_risk"],
            "fractal_blueprint": fractal_info.get("fractal_blueprint"),
            "fractal_entry_type": fractal_info.get("entry_type"),
            "has_micro_sweep": fractal_info.get("has_micro_sweep"),
            "has_micro_choch": fractal_info.get("has_micro_choch"),
            "fractal_limit_opt_entry": fractal_info.get("limit_opt_entry"),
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
            "limit_entry_zone": f"₹{pb_plan.entry_zone_min:,.1f} - ₹{pb_plan.entry_zone_max:,.1f}"
            if pb_plan
            else entry_range_str,
            "limit_entry_mid": pb_plan.entry_zone_mid if pb_plan else None,
            "vpin": vpin_val,
            "vpin_regime": vpin_reg,
            "developing_poc_migration": poc_mig,
            "structural_ote_anchors": pb_plan.metadata.get("anchor_tags", [])
            if pb_plan and isinstance(pb_plan.metadata, dict)
            else [],
            "gex_headroom_status": pb_plan.metadata.get("gex_headroom_status")
            if pb_plan and isinstance(pb_plan.metadata, dict)
            else None,
            "eagle_summary": eagle.summary if eagle else None,
            "tiger_guidance": tiger.action_guidance if tiger else None,
            "fractal_blueprint": fractal_info.get("fractal_blueprint"),
            "fractal_limit_opt_entry": fractal_info.get("limit_opt_entry"),
            "instrument_type": "OPTION_SPREAD" if is_spread_mandated else "OPTION",
            "preferred_vehicle": hedge_plan.get(
                "preferred_vehicle", "SPREAD_ONLY" if is_spread_mandated else "NAKED_OPTION"
            )
            if hedge_plan
            else ("DEEP_ITM_OR_SPREAD" if st.extra.get("is_high_iv_risk") else "NAKED_OPTION"),
            "autoSubmit": False if stage == "PRIMED" else True,
            "is_watch_only": True if stage == "PRIMED" else False,
            "execution_ready": False if stage == "PRIMED" else True,
            "execution_friction_badge": st.extra["execution_friction_badge"],
            "liquidity_status": st.extra["liquidity_status"],
            "bid_ask_spread_pct": st.extra["bid_ask_spread_pct"],
            "broker_order_type": "BUY LIMIT"
            if is_limit_pb
            else ("BUY SL-LIMIT" if stage == "PRIMED" else "LIMIT_OR_MARKET"),
            "sl_limit_trigger": f"₹{p_sl_trig:,.1f}"
            if (stage == "PRIMED" and p_sl_trig > 0)
            else None,
            "sl_limit_price": f"₹{p_sl_px:,.1f}" if (stage == "PRIMED" and p_sl_px > 0) else None,
            "iv_crush_defense": f"HIGH_VIX_IV_CRUSH_WARNING: India VIX {st.vix_val:.1f} >= 18.0. Prefer Deep ITM or {spec.spread_title}."
            if st.extra.get("is_high_iv_risk")
            else None,
            "strike": strike,
            "option_type": opt_type,
            "expiry_date": st.extra["exp_date"],
            "expiry_type": st.extra["exp_type"],
            "underlying_spot": f"₹{spot:,.1f}",
            "recommended_entry": f"LIMIT PULLBACK @ ₹{eff_trig_opt:,.1f} (CMP ₹{opt_ltp:,.1f} extended +{fractal_info.get('extension_atr', 0.0):.2f} ATR)"
            if is_limit_pb
            else (f"₹{opt_ltp:,.2f} (OTE Pullback: {entry_range_str})" if opt_ltp else "Market"),
            "entry_range": entry_range_str,
            "no_chase": f"DO NOT CHASE above ₹{no_chase_lvl:,.1f}",
            "impulse_trigger_level": round(eff_trig_opt, 2)
            if (is_limit_pb or (stage == "PRIMED" and p_sl_trig > 0))
            else (round(opt_ltp * 1.01, 2) if opt_ltp > 0 else spot),
            "execution_trigger": prox_exec
            if ((is_limit_pb or stage == "PRIMED") and prox_exec)
            else exec_trig_str,
            "confirmation_rule": "LIMIT_ON_PULLBACK_OTE" if is_limit_pb else conf_rule,
            "execution_notes": exec_notes,
            "target_0_5": f"₹{t0_5_prem:,.2f}" if t0_5_prem else None,
            "target_1": f"₹{t1_prem:,.2f}",
            "target": f"₹{t1_prem:,.2f} (+{t1_pct:.0f}%)",
            "target_2": f"₹{t2_prem:,.2f}",
            "target_3": f"₹{t3_prem:,.2f}",
            "target_moonshot": f"₹{t3_prem:,.2f}",
            "stop_loss": f"₹{sl_prem:,.2f}",
            "risk_reward": rr_str,
            "net_risk_reward": net_rr_str,
            "friction_pts": st.extra["friction_pts"],
            "max_loss_rupees": max_loss_rupees,
            "max_loss_capped": max_loss_rupees,
            "profit_rule": (
                f"Scale Blueprint: At T0.5 (₹{t0_5_prem:,.1f}) scale 35-50% & move SL to Cost (+0.25R). At T1 (₹{t1_prem:,.1f}) book to 75% & trail SL +0.50R."
                if t0_5_prem
                else f"Scale Blueprint: Book 50% at T1 (₹{t1_prem:,.1f}) & SL to Cost. Book 25% at T2 (₹{t2_prem:,.1f})."
            ),
            "when_to_wait": f"DO NOT CHASE above ₹{no_chase_lvl:,.1f}. If > ₹{no_chase_lvl:,.1f}, place LIMIT in OTE zone ({entry_range_str}).",
            "execution_protocol": {
                "ote_limit_zone": entry_range_str,
                "no_chase_boundary": f"₹{no_chase_lvl:,.1f}",
                "rule": "Never chase market orders if price > No Chase.",
                "t0_5_scale": "Scale 35-50% off + Move SL to Cost (+0.25R floor)",
                "t1_scale": "Scale to 75% off + Trail SL to +0.50R floor",
                "t2_scale": "Scale runner to moonshot target",
                "runner_trail": "Trailing via 5m 9-EMA close",
            },
            "fast_scalp": (
                st.extra["opt_plan"].get("fast_scalp")
                if (st.extra["opt_plan"] and st.extra["opt_plan"].get("fast_scalp"))
                else {
                    "scalp_target_premium": round(opt_ltp * 1.18, 2),
                    "scalp_target_pct": 18.0,
                    "scalp_target_eta": "10m–15m",
                    "scalp_profit_rule": f"Book 70% at ₹{round(opt_ltp * 1.18, 2):,.2f} (+18%), move SL to Cost.",
                    "time_stop_mins": 20,
                    "time_stop_rule": "If active 20m with < +5% gain, exit at CMP/Scratch.",
                }
            ),
            "hedge_plan": hedge_plan,
            "velocity_regime": st.extra["vel_regime"],
            "velocity_score": st.extra["vel_score"],
            "structural_signals": signals,
            "market_status": st.mkt_status,
            "lot_size": st.lot_sz,
            "option_plan": {
                "contract_symbol": contract_sym,
                "strike": strike,
                "option_type": opt_type,
                "expiry_date": st.extra["exp_date"],
                "entry_premium": opt_ltp,
                "sl_premium": sl_prem,
                "t1_premium": t1_prem,
                "t2_premium": t2_prem,
                "t3_premium": t3_prem,
                "lot_size": st.lot_sz,
            },
            "regime_verdict": regime_verdict,
            "route_a_naked": route_a,
            "route_b_spread": route_b,
            "zero_dte_phase": sp_res["zero_dte_phase"],
            "iv_skew": sp_res["iv_skew"],
            "delta_source": "CHAIN_GREEK"
            if st.extra["has_qualified_delta"]
            else "ESTIMATED_FALLBACK",
            "is_wide_spot_risk": st.extra["is_wide_spot_risk"],
            "fractal_entry_type": fractal_info.get("entry_type"),
            "has_micro_sweep": fractal_info.get("has_micro_sweep"),
            "has_micro_choch": fractal_info.get("has_micro_choch"),
        },
    )
    alert.structural_spot_sl = underlying_spot_sl
    st.result_alerts = [alert]
    return True
