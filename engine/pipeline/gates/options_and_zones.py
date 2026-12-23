"""
engine/pipeline/gates/options_and_zones.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging

from config.constants import (
    FNO_INDEX_ROOTS,
    IST,
    is_bearish_direction,
    is_bullish_direction,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_options_and_zones_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 options_and_zones validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    atype = ctx.atype
    call_wall = ctx.call_wall
    clean_sym = ctx.clean_sym
    direction = ctx.direction
    exp_date_str = ctx.exp_date_str
    flags = ctx.flags
    has_opt_marker = ctx.has_opt_marker
    is_breakout_type = ctx.is_breakout_type
    is_index_sym = ctx.is_index_sym
    is_option_premium_levels = ctx.is_option_premium_levels
    is_spread = ctx.is_spread
    ltp = ctx.ltp
    pdh = ctx.pdh
    pdl = ctx.pdl
    put_wall = ctx.put_wall
    rvol_val = ctx.rvol_val
    s = ctx.s
    sym = ctx.sym
    u_spot = ctx.u_spot
    u_vwap = ctx.u_vwap
    underlying_idx = ctx.underlying_idx
    # 6. Index Options Deep OTM Trap Gate:
    # Reject illiquid, high-theta lottery strikes > 1.2% away from spot on index options
    strike_val = getattr(alert, "strike", None) or (
        alert.get("strike", None) if isinstance(alert, dict) else None
    )
    metrics_dict = getattr(alert, "metrics", {}) or (
        alert.get("metrics", {}) if isinstance(alert, dict) else {}
    )
    spot_val = (metrics_dict.get("spot") if isinstance(metrics_dict, dict) else None) or getattr(
        alert, "underlying_spot", None
    )
    if (
        clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
        and strike_val
        and spot_val
    ):
        try:
            stk = float(strike_val)
            spt = float(spot_val)
            if spt > 0:
                dist_pct = abs(stk - spt) / spt
                if dist_pct > 0.012:
                    return (
                        False,
                        f"Deep OTM Index Option: Strike {stk:,.0f} is {dist_pct * 100:.2f}% away from spot {spt:,.1f} (>1.2% theta decay trap)",
                        flags,
                    )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
    # 6b. Order Book Bid-Ask Spread & Exit Liquidity Gate:
    # Veto illiquid contracts with wide bid-ask spread (> 2.5% for index, > 4.5% for stock options)
    # or contracts with zero bid (total lack of exit liquidity).
    if is_option_premium_levels and isinstance(metrics_dict, dict):
        spread_pct = metrics_dict.get("bid_ask_spread_pct")
        bid_val = (
            metrics_dict.get("bid")
            if metrics_dict.get("bid") is not None
            else metrics_dict.get("best_bid")
        )
        ask_val = (
            metrics_dict.get("ask")
            if metrics_dict.get("ask") is not None
            else metrics_dict.get("best_ask")
        )
        if spread_pct is None and bid_val is not None and ask_val is not None:
            try:
                b_f, a_f = float(bid_val), float(ask_val)
                if a_f > 0 and b_f >= 0:
                    mid_f = (a_f + b_f) / 2.0
                    spread_pct = round(((a_f - b_f) / mid_f) * 100.0, 2) if mid_f > 0 else 0.0
                    if b_f == 0:
                        return (
                            False,
                            f"Zero Bid Liquidity Veto: Contract has Ask ₹{a_f:,.2f} but ₹0.00 Bid. Complete lack of exit liquidity.",
                            flags,
                        )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        if spread_pct is not None:
            max_spr = 2.5 if is_index_sym else 4.5
            if spread_pct > max_spr:
                flags["spread_valid"] = False
                if not is_index_sym:
                    flags["downgrade_to_cash"] = True
                return (
                    False,
                    f"Illiquid Order Book Veto: Bid-Ask spread ({spread_pct:.1f}%) exceeds maximum slippage tolerance ({max_spr:.1f}%).",
                    flags,
                )

    # 6c. 0DTE Expiry-Day Afternoon Theta Cliff & Pin Risk Gate:
    # On same-day expiry contracts (0 DTE):
    # 1. Post-13:30 IST: Naked Out-of-the-Money (OTM) options face rapid theta decay.
    #    Unless structured as a defined-risk spread (credit/debit spread) or deep ITM/ATM, veto.
    # 2. Post-14:15 IST: Striking near large Open Interest straddle walls faces pinning, where
    #    market makers pin the underlying and premiums collapse to 0.
    if is_option_premium_levels or has_opt_marker:
        try:
            from engine.alert_expiry import is_0dte_expiry

            exp_date_str = getattr(alert, "expiry_date", "") or (
                metrics_dict.get("expiry_date") if isinstance(metrics_dict, dict) else ""
            )
            now_ist = scrutiny_facade().datetime.now(IST)

            if exp_date_str and is_0dte_expiry(str(exp_date_str), ref_dt=now_ist):
                hhmm = now_ist.hour * 100 + now_ist.minute
                plan_dict = getattr(alert, "actionable_plan", {}) or {}
                has_spread = bool(isinstance(plan_dict, dict) and plan_dict.get("hedged_spread"))

                # Post 13:30 IST naked OTM check
                if hhmm >= 1330 and not has_spread:
                    opt_t = getattr(alert, "option_type", "")
                    stk_val = float(getattr(alert, "strike", 0.0) or 0.0)
                    spot_p = float(spot_val or 0.0)
                    if stk_val > 0 and spot_p > 0:
                        is_otm = (opt_t == "CE" and stk_val > spot_p * 1.004) or (
                            opt_t == "PE" and stk_val < spot_p * 0.996
                        )
                        if is_otm:
                            return (
                                False,
                                f"0DTE Afternoon Theta Cliff Veto: Naked OTM {opt_t} ({stk_val:,.0f} vs spot {spot_p:,.1f}) post-13:30 IST faces rapid theta collapse. Requires defined-risk spread or next weekly expiry.",
                                flags,
                            )

                # Post 14:15 IST pin risk check
                if hhmm >= 1415 and not has_spread:
                    oi_wall = (
                        float(
                            metrics_dict.get("oi_wall_strike", 0.0)
                            or metrics_dict.get("max_oi_strike", 0.0)
                            or 0.0
                        )
                        if isinstance(metrics_dict, dict)
                        else 0.0
                    )
                    if oi_wall > 0 and spot_val > 0:
                        dist_to_wall_pct = (abs(spot_val - oi_wall) / spot_val) * 100.0
                        if dist_to_wall_pct <= 0.25:
                            return (
                                False,
                                f"0DTE Expiry Pin Risk Veto: Spot {spot_val:,.1f} is pinned at major OI Wall {oi_wall:,.0f} (within {dist_to_wall_pct:.2f}%). Terminal pinning decay active.",
                                flags,
                            )
        except Exception as e:
            logger.debug(f"[AlertScrutiny] 0DTE gate check evaluation skipped: {e}")

    # 7. Closed-Loop Learning Engine Lockout:
    # Reject signals on assets that failed twice or are under active post-mortem lockout
    try:
        from engine.learning_engine import (
            is_alert_exempt_from_symbol_lockout,
            pattern_learning_engine,
        )

        if not is_alert_exempt_from_symbol_lockout(alert):
            is_locked, lock_reason = pattern_learning_engine.is_symbol_locked_out(
                clean_sym, direction=direction, ltp=ltp
            )
            if is_locked:
                return (
                    False,
                    f"Learning Engine Lockout Active: {lock_reason}",
                    flags,
                )
    except Exception as e_suppressed:
        logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    # 7b. Opposing Major Zone Collision Gate (Truncated Headroom):
    # Prevent buying right beneath a major overhead supply zone (PDH/Day High) or shorting right above major demand (PDL/Day Low)
    ref_spot = float(
        spot_val
        or (getattr(alert, "strike", 0.0) if is_option_premium_levels else 0.0)
        or (ltp if not is_option_premium_levels else 0.0)
    )
    if ref_spot > 0:
        is_bull_setup = direction in ("BULLISH", "LONG", "BUY") or (
            has_opt_marker and getattr(alert, "option_type", "") == "CE"
        )
        is_bear_setup = direction in ("BEARISH", "SHORT", "SELL") or (
            has_opt_marker and getattr(alert, "option_type", "") == "PE"
        )

        # Check if this alert is an intentional breakout/breakdown setup with volume/momentum
        signals_list = metrics_dict.get("signals", []) if isinstance(metrics_dict, dict) else []
        headline_str = (getattr(alert, "headline", "") or "").upper()
        _rv_oz = (
            metrics_dict.get("rvol")
            if (isinstance(metrics_dict, dict) and metrics_dict.get("rvol") is not None)
            else getattr(alert, "rvol", None)
        )
        rvol_val = float(_rv_oz) if _rv_oz not in (None, "") else 0.0
        opt_pchange = float(
            (
                metrics_dict.get("ce_pchange")
                or metrics_dict.get("pe_pchange")
                or metrics_dict.get("change_pct")
                or 0.0
            )
            if isinstance(metrics_dict, dict)
            else 0.0
        )
        has_breakout_momentum = (
            rvol_val >= 1.2
            or abs(opt_pchange) >= 8.0
            or float(
                (metrics_dict.get("vol_oi_ratio") or 0.0) if isinstance(metrics_dict, dict) else 0.0
            )
            >= 1.2
        )

        is_intentional_bull_breakout = (
            alert.alert_type
            in (
                "ORB_BREAKOUT",
                "SQUEEZE_BREAKOUT",
                "INDEX_CALL_SETUP",
                "OPTIONS_MOMENTUM",
            )
            or any(
                s
                in (
                    "DAY_HIGH_BREAKOUT",
                    "ORB_BREAKOUT",
                    "VCP_COILING",
                    "DOUBLE_BOTTOM_BREAKOUT",
                    "VWAP_BREAKOUT",
                    "CAMARILLA_H4_BREAKOUT",
                    "CAMARILLA_H5_EXPANSION",
                    "INSTITUTIONAL_EXPANSION_BREAKOUT",
                    "RANGE_EXPANSION_THRUST",
                    "INITIAL_BALANCE_HIGH_EXPANSION",
                    "GAP_GO_EXPANSION",
                    "OPENING_DRIVE",
                    "PUT_WRITING_FLOOR",
                    "DAY_HIGH_PROXIMITY",
                )
                for s in signals_list
            )
            or any(
                k in headline_str
                for k in (
                    "DAY HIGH BREAKOUT",
                    "ORB-15 BREAKOUT",
                    "VWAP BREAKOUT",
                    "CAMARILLA H4",
                    "CAMARILLA H5",
                    "EXPANSION THRUST",
                    "INITIAL BALANCE",
                    "PUT WRITING FLOOR",
                    "CALL SETUP",
                )
            )
        )
        is_intentional_bear_breakdown = (
            alert.alert_type
            in (
                "ORB_BREAKDOWN",
                "SQUEEZE_BREAKDOWN",
                "INDEX_PUT_SETUP",
                "OPTIONS_MOMENTUM",
            )
            or any(
                s
                in (
                    "DAY_LOW_BREAKDOWN",
                    "ORB_BREAKDOWN",
                    "DOUBLE_TOP_BREAKDOWN",
                    "VWAP_BREAKDOWN",
                    "CAMARILLA_L4_BREAKDOWN",
                    "CAMARILLA_L5_EXPANSION",
                    "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                    "RANGE_EXPANSION_FLUSH",
                    "INITIAL_BALANCE_LOW_EXPANSION",
                    "GAP_GO_BREAKDOWN",
                    "CALL_WRITING_CEILING",
                    "DAY_LOW_PROXIMITY",
                )
                for s in signals_list
            )
            or any(
                k in headline_str
                for k in (
                    "DAY LOW BREAKDOWN",
                    "ORB-15 BREAKDOWN",
                    "VWAP BREAKDOWN",
                    "CAMARILLA L4",
                    "CAMARILLA L5",
                    "EXPANSION FLUSH",
                    "CALL WRITING CEILING",
                    "PUT SETUP",
                )
            )
        )

        actionable_plan = getattr(alert, "actionable_plan", {}) or {}
        is_spread = (
            actionable_plan.get("instrument_type") == "OPTION_SPREAD"
            or bool(metrics_dict.get("hedge_plan"))
            or "SPREAD" in (getattr(alert, "headline", "") or "").upper()
            or "SPREAD" in str(actionable_plan.get("preferred_vehicle") or "").upper()
            or "SPREAD" in str(actionable_plan.get("recommended_vehicle") or "").upper()
            or "SPREAD" in str(metrics_dict.get("preferred_vehicle") or "").upper()
        )

        if is_bull_setup and not is_bear_setup:
            overhead_barriers: list[tuple[float, str]] = []
            pdh = float(metrics_dict.get("prev_day_high") or 0.0)
            pwh = float(metrics_dict.get("prev_week_high") or 0.0)
            dh = float(metrics_dict.get("day_high") or 0.0)
            dl = float(metrics_dict.get("day_low") or 0.0)
            call_wall = float(metrics_dict.get("max_call_oi_strike") or 0.0)
            if dh > ref_spot and dl > 0 and ((dh - dl) / ref_spot) >= 0.0025:
                overhead_barriers.append((dh, "Day High"))
            if pdh > ref_spot:
                overhead_barriers.append((pdh, "Previous Day High (PDH)"))
            if pwh > ref_spot:
                overhead_barriers.append((pwh, "Previous Week High (PWH)"))
            if (
                call_wall > ref_spot
                and not is_spread
                and not metrics_dict.get("is_short_squeeze_unwind")
            ):
                overhead_barriers.append((call_wall, "Max Call OI Wall"))

            for barrier_lvl, barrier_name in overhead_barriers:
                # Breakout setups testing or coiled right beneath Day High / PDH / PWH are intentional breakouts
                if (is_intentional_bull_breakout or is_spread) and (
                    barrier_name
                    in ("Day High", "Previous Day High (PDH)", "Previous Week High (PWH)")
                    or has_breakout_momentum
                ):
                    continue
                headroom_pts = barrier_lvl - ref_spot
                headroom_pct = (headroom_pts / ref_spot) * 100.0
                if 0.0 < headroom_pct < 0.15:
                    flags["obstacle_runway_clear"] = False
                    flags["trap_immediate_resistance"] = True
                    return (
                        False,
                        f"Opposing Supply Collision: Spot (₹{ref_spot:,.1f}) is right beneath {barrier_name} (₹{barrier_lvl:,.1f}, only {headroom_pts:.1f} pts / {headroom_pct:.2f}% headroom); avoid buying into resistance",
                        flags,
                    )
        elif is_bear_setup and not is_bull_setup:
            underneath_barriers: list[tuple[float, str]] = []
            pdl = float(metrics_dict.get("prev_day_low") or 0.0)
            pwl = float(metrics_dict.get("prev_week_low") or 0.0)
            dh = float(metrics_dict.get("day_high") or 0.0)
            dl = float(metrics_dict.get("day_low") or 0.0)
            put_wall = float(metrics_dict.get("max_put_oi_strike") or 0.0)
            if dl > 0 and dl < ref_spot and dh > 0 and ((dh - dl) / ref_spot) >= 0.0025:
                underneath_barriers.append((dl, "Day Low"))
            if pdl > 0 and pdl < ref_spot:
                underneath_barriers.append((pdl, "Previous Day Low (PDL)"))
            if pwl > 0 and pwl < ref_spot:
                underneath_barriers.append((pwl, "Previous Week Low (PWL)"))
            if (
                put_wall > 0
                and put_wall < ref_spot
                and not is_spread
                and not metrics_dict.get("is_long_unwinding_flush")
            ):
                underneath_barriers.append((put_wall, "Max Put OI Wall"))

            for barrier_lvl, barrier_name in underneath_barriers:
                # Breakdown setups testing or coiled right above Day Low / PDL / PWL are intentional breakdowns
                if (is_intentional_bear_breakdown or is_spread) and (
                    barrier_name in ("Day Low", "Previous Day Low (PDL)", "Previous Week Low (PWL)")
                    or has_breakout_momentum
                ):
                    continue
                headroom_pts = ref_spot - barrier_lvl
                headroom_pct = (headroom_pts / ref_spot) * 100.0
                if 0.0 < headroom_pct < 0.15:
                    flags["obstacle_runway_clear"] = False
                    flags["trap_immediate_support"] = True
                    return (
                        False,
                        f"Opposing Demand Collision: Spot (₹{ref_spot:,.1f}) is right above {barrier_name} (₹{barrier_lvl:,.1f}, only {headroom_pts:.1f} pts / {headroom_pct:.2f}% headroom); avoid shorting into support",
                        flags,
                    )

    # 7c. VWAP Overextension & Climax Exhaustion Gate:
    # Disqualify setups where price has moved too far from session VWAP without a base
    spot_vwap_pct = None
    if isinstance(metrics_dict, dict) and metrics_dict.get("spot_to_vwap_pct") is not None:
        try:
            spot_vwap_pct = float(metrics_dict["spot_to_vwap_pct"])
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
    if spot_vwap_pct is None:
        m_vwap = float((metrics_dict.get("vwap") if isinstance(metrics_dict, dict) else 0.0) or 0.0)
        if ref_spot > 0 and m_vwap > 0:
            spot_vwap_pct = round(((ref_spot - m_vwap) / m_vwap) * 100.0, 2)

    if spot_vwap_pct is not None:
        is_idx = clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS
        max_ext = 0.65 if is_idx else 1.40
        if is_idx:
            # Dynamic ATR & Trend Scaling for Indices:
            # On high-conviction trend days (A/D <= 0.45, locomotive polarization, SMT sweep, or institutional thrust),
            # spot legitimately expands 1.0% to 1.6% from VWAP. Scale max_ext adaptively.
            is_trend_expansion = bool(
                (
                    metrics_dict.get("is_institutional_thrust")
                    if isinstance(metrics_dict, dict)
                    else False
                )
                or (
                    metrics_dict.get("is_locomotive_polarized")
                    if isinstance(metrics_dict, dict)
                    else False
                )
                or (
                    float(flags.get("ad_ratio", 1.0) or 1.0) <= 0.45
                    and (
                        direction in ("BEARISH", "SHORT", "SELL")
                        or getattr(alert, "option_type", "") == "PE"
                    )
                )
                or (
                    float(flags.get("ad_ratio", 1.0) or 1.0) >= 2.22
                    and (
                        direction in ("BULLISH", "LONG", "BUY")
                        or getattr(alert, "option_type", "") == "CE"
                    )
                )
                or getattr(alert, "entry_type", "") == "MOMENTUM_STOP_LIMIT"
                or getattr(alert, "alert_type", "") == "SMT_SWEEP"
            )
            if is_trend_expansion:
                max_ext = 1.60 if clean_sym in ("BANKNIFTY", "SENSEX", "MIDCPNIFTY") else 1.25
        else:
            # Dynamic scaling for Equities:
            # For INTRADAY_BREAKOUT_SPARK, ASYMMETRIC_OPPORTUNITY, or high-RVOL momentum breakout,
            # a stock surging +2% to +5% on volume will naturally trade 1.8% to 3.5% above VWAP.
            atype = str(getattr(alert, "alert_type", "") or "")
            rvol_val = float(
                getattr(alert, "rvol", 1.0)
                or (metrics_dict.get("rvol") if isinstance(metrics_dict, dict) else 1.0)
                or 1.0
            )
            if (
                atype in ("INTRADAY_BREAKOUT_SPARK", "ASYMMETRIC_OPPORTUNITY", "OPTIONS_MOMENTUM")
                or rvol_val >= 1.8
            ):
                max_ext = 3.50 if rvol_val >= 2.0 else 2.50

        _plan_7c = getattr(alert, "actionable_plan", None)
        _pb_mandated_7c = bool(
            (
                isinstance(_plan_7c, dict)
                and str(_plan_7c.get("entry_mode", "") or "").upper() == "LIMIT_ON_PULLBACK"
            )
            or str(getattr(alert, "entry_type", "") or "").upper() == "LIMIT_ON_PULLBACK"
        )
        if (
            not _pb_mandated_7c
            and (
                direction in ("BULLISH", "LONG", "BUY") or getattr(alert, "option_type", "") == "CE"
            )
            and spot_vwap_pct > max_ext
        ):
            return (
                False,
                f"Climax Exhaustion: Spot is extended +{spot_vwap_pct:.2f}% above VWAP (>{max_ext:.2f}% threshold); wait for pullback to VWAP/20-EMA",
                flags,
            )
        elif (
            not _pb_mandated_7c
            and (
                direction in ("BEARISH", "SHORT", "SELL")
                or getattr(alert, "option_type", "") == "PE"
            )
            and spot_vwap_pct < -max_ext
        ):
            return (
                False,
                f"Capitulation Exhaustion: Spot is extended {spot_vwap_pct:.2f}% below VWAP (<-{max_ext:.2f}% threshold); wait for relief bounce",
                flags,
            )

    # 7d. Institutional TBT 50-Depth Microstructure & L2 Order Book Gate

    _is_idx_flag = bool(
        sym in FNO_INDEX_ROOTS
        or clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS
        or any(idx in sym for idx in FNO_INDEX_ROOTS)
        or any(idx in clean_sym for idx in FNO_INDEX_ROOTS)
    )
    _opt_side_7d = getattr(alert, "option_type", "")
    _ok, _msg, flags = scrutiny_facade().validate_tbt_and_l2_depth_gate(
        alert=alert,
        clean_sym=clean_sym,
        is_index_sym=_is_idx_flag,
        is_bull_setup=is_bullish_direction(direction, _opt_side_7d),
        is_bear_setup=is_bearish_direction(direction, _opt_side_7d),
        flags=flags,
    )
    if not _ok:
        return False, _msg, flags

    # 7e. Institutional SMT Inter-Index Non-Confirmation Gate:
    # Vetoes index breakout/breakdown setups when sibling index displays severe SMT non-confirmation.
    target_idx_smt = (
        clean_sym if clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS else underlying_idx
    )
    if target_idx_smt and target_idx_smt in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    ):
        is_breakout_type = any(
            b in atype
            for b in ("BREAKOUT", "BREAKDOWN", "DRIVE", "EXPANSION", "THRUST", "MOMENTUM")
        )
        if is_breakout_type:
            try:
                from engine.smt_divergence import evaluate_smt_divergence

                u_spot = float(
                    getattr(alert, "underlying_spot", 0.0)
                    or (metrics_dict.get("spot") if isinstance(metrics_dict, dict) else 0.0)
                    or ltp
                )
                u_vwap = float(
                    (metrics_dict.get("vwap") if isinstance(metrics_dict, dict) else 0.0)
                    or getattr(alert, "vwap", 0.0)
                    or 0.0
                )
                u_high = float(
                    metrics_dict.get("day_high", 0.0) if isinstance(metrics_dict, dict) else 0.0
                )
                u_low = float(
                    metrics_dict.get("day_low", 0.0) if isinstance(metrics_dict, dict) else 0.0
                )

                smt_res = evaluate_smt_divergence(
                    target_idx_smt,
                    direction,
                    primary_spot=u_spot,
                    primary_day_high=u_high,
                    primary_day_low=u_low,
                    primary_vwap=u_vwap,
                )
                if smt_res and smt_res.is_trap:
                    flags["smt_divergence_trap"] = True
                    return (
                        False,
                        smt_res.rationale,
                        flags,
                    )
            except Exception as e_smt:
                logger.debug(f"[AlertScrutiny] SMT divergence check bypassed: {e_smt}")
    if "_is_idx_flag" in locals():
        ctx._is_idx_flag = locals()["_is_idx_flag"]
    if "_msg" in locals():
        ctx._msg = locals()["_msg"]
    if "_ok" in locals():
        ctx._ok = locals()["_ok"]
    if "ask_val" in locals():
        ctx.ask_val = locals()["ask_val"]
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "b" in locals():
        ctx.b = locals()["b"]
    if "bid_val" in locals():
        ctx.bid_val = locals()["bid_val"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "dh" in locals():
        ctx.dh = locals()["dh"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "dl" in locals():
        ctx.dl = locals()["dl"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_breakout_type" in locals():
        ctx.is_breakout_type = locals()["is_breakout_type"]
    if "is_index_sym" in locals():
        ctx.is_index_sym = locals()["is_index_sym"]
    if "is_intentional_bear_breakdown" in locals():
        ctx.is_intentional_bear_breakdown = locals()["is_intentional_bear_breakdown"]
    if "is_intentional_bull_breakout" in locals():
        ctx.is_intentional_bull_breakout = locals()["is_intentional_bull_breakout"]
    if "is_option_premium_levels" in locals():
        ctx.is_option_premium_levels = locals()["is_option_premium_levels"]
    if "is_spread" in locals():
        ctx.is_spread = locals()["is_spread"]
    if "k" in locals():
        ctx.k = locals()["k"]
    if "ltp" in locals():
        ctx.ltp = locals()["ltp"]
    if "metrics_dict" in locals():
        ctx.metrics_dict = locals()["metrics_dict"]
    if "plan_dict" in locals():
        ctx.plan_dict = locals()["plan_dict"]
    if "rvol_val" in locals():
        ctx.rvol_val = locals()["rvol_val"]
    if "s" in locals():
        ctx.s = locals()["s"]
    if "spread_pct" in locals():
        ctx.spread_pct = locals()["spread_pct"]
    if "sym" in locals():
        ctx.sym = locals()["sym"]
    if "underlying_idx" in locals():
        ctx.underlying_idx = locals()["underlying_idx"]
    return True, "", flags
