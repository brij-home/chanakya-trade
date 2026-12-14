"""
engine/pipeline/gates/orderflow_and_adr.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging

from config.constants import (
    IST,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_orderflow_and_adr_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 orderflow_and_adr validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    _is_idx_flag = ctx._is_idx_flag
    _msg = ctx._msg
    _ok = ctx._ok
    atype = ctx.atype
    b = ctx.b
    clean_sym = ctx.clean_sym
    dh = ctx.dh
    direction = ctx.direction
    dl = ctx.dl
    flags = ctx.flags
    is_commodity_or_curr = ctx.is_commodity_or_curr
    is_index = ctx.is_index
    is_intentional_bear_breakdown = ctx.is_intentional_bear_breakdown
    is_intentional_bull_breakout = ctx.is_intentional_bull_breakout
    is_non_equity_desk = ctx.is_non_equity_desk
    is_option_premium_levels = ctx.is_option_premium_levels
    is_spread = ctx.is_spread
    ltp = ctx.ltp
    metrics_dict = ctx.metrics_dict
    plan_dict = ctx.plan_dict
    risk_pts = ctx.risk_pts
    s = ctx.s
    sym = ctx.sym
    t1 = ctx.t1
    underlying_idx = ctx.underlying_idx
    # 15. 3-Bar Parabolic Velocity / Climax Acceleration Gate (Anti-FOMO):
    # Disallow market chasing at the absolute tip of a vertical 3-bar blow-off
    move_3b = None
    if isinstance(metrics_dict, dict):
        move_3b = metrics_dict.get("move_3b_atr")
        if move_3b is None:
            move_3b = metrics_dict.get("climax_velocity_atr")
    if move_3b is None:
        fb_det = (getattr(alert, "details", {}) or {}).get("feature_bus")
        if isinstance(fb_det, dict):
            move_3b = fb_det.get("move_3b_atr")
    if move_3b is None and hasattr(alert, "move_3b_atr"):
        move_3b = getattr(alert, "move_3b_atr", None)

    plan_dict = getattr(alert, "actionable_plan", None)
    is_pullback_mandated = (
        isinstance(plan_dict, dict)
        and str(plan_dict.get("entry_mode", "") or "").upper() == "LIMIT_ON_PULLBACK"
    )

    if move_3b is not None and not is_pullback_mandated:
        try:
            m_val = abs(float(move_3b))
            if m_val > 2.0:
                flags["velocity_sustainable"] = False
                return (
                    False,
                    f"Parabolic Velocity Climax: Asset expanded {m_val:.1f}x ATR over last 3 bars without consolidation. Disallow market chase; mandate limit order on 20-EMA/VWAP pullback.",
                    flags,
                )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
    flags["velocity_sustainable"] = True

    # 16. Intraday Sector Relative Performance / Breadth Sanity Gate:
    # When a stock triggers a bullish signal, but its parent sector is experiencing an intraday dump
    # (intraday_sector_rs <= -1.0% vs NIFTY), individual equity breakouts face severe sector drag.
    # Conversely, when an alert triggers a short/put breakdown, but the parent sector is exploding higher
    # (intraday_sector_rs >= +1.2% vs NIFTY), shorting faces high squeeze risk.
    if not is_index and not is_commodity_or_curr:
        sec_rs = None
        if isinstance(metrics_dict, dict):
            sec_rs = (
                metrics_dict.get("intraday_sector_rs")
                or metrics_dict.get("sector_rs")
                or metrics_dict.get("sector_relative_strength_intraday")
            )
            if sec_rs is None and "sector_tailwind" in metrics_dict:
                st = metrics_dict["sector_tailwind"]
                if isinstance(st, dict):
                    sec_rs = st.get("intraday_rs")
                elif hasattr(st, "intraday_rs"):
                    sec_rs = getattr(st, "intraday_rs", None)

        if sec_rs is None and hasattr(alert, "intraday_sector_rs"):
            sec_rs = getattr(alert, "intraday_sector_rs", None)

        if sec_rs is not None:
            try:
                sec_rs_f = float(sec_rs)
                opt_type = str(
                    getattr(alert, "option_type", "")
                    or (alert.get("option_type", "") if isinstance(alert, dict) else "")
                ).upper()
                is_put_opt = atype == "OPTIONS_MOMENTUM" and opt_type == "PE"
                is_call_opt = atype == "OPTIONS_MOMENTUM" and opt_type == "CE"

                # Bullish equity / Call option into severe sector liquidation:
                if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                    if sec_rs_f <= -1.0:
                        flags["sector_aligned"] = False
                        return (
                            False,
                            f"Intraday Sector Drag Veto: Parent sector lagging NIFTY by {abs(sec_rs_f):.2f}% intraday (institutional sector liquidation). Disallow long breakout into heavy sector drag.",
                            flags,
                        )
                # Bearish equity / Put option into surging sector momentum:
                elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
                    if sec_rs_f >= 1.2:
                        flags["sector_aligned"] = False
                        return (
                            False,
                            f"Intraday Sector Tailwind Veto: Parent sector outperforming NIFTY by +{sec_rs_f:.2f}% intraday (strong institutional bid). Disallow short breakdown into surging sector tailwinds.",
                            flags,
                        )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
    flags["sector_aligned"] = True

    # 17. Order Book Level-2 Depth Imbalance Gate:
    # Detects order book spoofing and skewed supply/demand overhangs before breakout ignition.
    depth_data = None
    if isinstance(metrics_dict, dict):
        depth_data = metrics_dict.get("depth") or metrics_dict.get("order_book")
    if depth_data is None and hasattr(alert, "depth"):
        depth_data = getattr(alert, "depth", None)

    total_buy_qty = 0.0
    total_sell_qty = 0.0

    if isinstance(depth_data, dict):
        buys = depth_data.get("buy") or depth_data.get("bids") or []
        sells = depth_data.get("sell") or depth_data.get("asks") or []
        if isinstance(buys, list) and isinstance(sells, list):
            total_buy_qty = sum(
                float(b.get("quantity", 0) or b.get("qty", 0)) for b in buys if isinstance(b, dict)
            )
            total_sell_qty = sum(
                float(s.get("quantity", 0) or s.get("qty", 0)) for s in sells if isinstance(s, dict)
            )

    if total_buy_qty <= 0 and isinstance(metrics_dict, dict):
        try:
            total_buy_qty = float(
                metrics_dict.get("total_buy_qty")
                or metrics_dict.get("buy_quantity")
                or metrics_dict.get("total_buy_quantity")
                or 0.0
            )
            total_sell_qty = float(
                metrics_dict.get("total_sell_qty")
                or metrics_dict.get("sell_quantity")
                or metrics_dict.get("total_sell_quantity")
                or 0.0
            )
        except (ValueError, TypeError):
            total_buy_qty = 0.0
            total_sell_qty = 0.0

    if total_buy_qty > 0 and total_sell_qty > 0:
        is_call = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
        is_put = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"

        # Long breakout into extreme overhead supply wall:
        if (direction in ("BULLISH", "LONG", "BUY") or is_call) and not is_put:
            if total_sell_qty > (2.2 * total_buy_qty):
                flags["depth_imbalance_valid"] = False
                return (
                    False,
                    f"Order Book Depth Imbalance Trap: Top sell limit orders ({total_sell_qty:,.0f}) outnumber buy bids ({total_buy_qty:,.0f}) by {(total_sell_qty / total_buy_qty):.1f}x. Disallow long breakout into heavy overhead supply overhang.",
                    flags,
                )
        # Short breakdown into heavy bid absorption wall:
        elif (direction in ("BEARISH", "SHORT", "SELL") or is_put) and not is_call:
            if total_buy_qty > (2.2 * total_sell_qty):
                flags["depth_imbalance_valid"] = False
                return (
                    False,
                    f"Order Book Depth Imbalance Trap: Top buy bids ({total_buy_qty:,.0f}) outnumber sell offers ({total_sell_qty:,.0f}) by {(total_buy_qty / total_sell_qty):.1f}x. Disallow short breakdown into strong institutional bid absorption.",
                    flags,
                )
    flags["depth_imbalance_valid"] = True

    # 18. Developing Volume Profile (d-POC / Value Area) Acceptance Gate:
    # Guarantees that intraday breakouts are holding above the day's heaviest volume node (d-POC)
    # and not trapped below the developing Value Area Low (d-VAL).
    d_poc = None
    d_val = None
    d_vah = None
    if isinstance(metrics_dict, dict):
        d_poc = (
            metrics_dict.get("d_poc")
            or metrics_dict.get("developing_poc")
            or metrics_dict.get("poc")
        )
        d_val = (
            metrics_dict.get("d_val")
            or metrics_dict.get("developing_val")
            or metrics_dict.get("val")
        )
        d_vah = (
            metrics_dict.get("d_vah")
            or metrics_dict.get("developing_vah")
            or metrics_dict.get("vah")
        )

    if d_poc is not None and d_val is not None and d_vah is not None:
        try:
            dp = float(d_poc)
            dv = float(d_val)
            dh = float(d_vah)
            if dp > 0 and dv > 0 and dh > 0 and ltp > 0:
                is_call_opt = (
                    atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
                )
                is_put_opt = (
                    atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"
                )

                if not is_option_premium_levels:
                    # Long setup: price must not be trading below Value Area Low without a structural base
                    if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                        if ltp < (dv * 0.995):
                            flags["poc_acceptance_valid"] = False
                            return (
                                False,
                                f"Developing Value Area Rejection: Price (₹{ltp:,.1f}) is trading below intraday Value Area Low (₹{dv:,.1f}). Mandate price acceptance back inside value area before long entry.",
                                flags,
                            )
                    # Short setup: price must not be trading above Value Area High
                    elif (
                        direction in ("BEARISH", "SHORT", "SELL") or is_put_opt
                    ) and not is_call_opt:
                        if ltp > (dh * 1.005):
                            flags["poc_acceptance_valid"] = False
                            return (
                                False,
                                f"Developing Value Area Rejection: Price (₹{ltp:,.1f}) is trading above intraday Value Area High (₹{dh:,.1f}). Mandate price acceptance below value area before short entry.",
                                flags,
                            )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    # Auction Market Theory: Developing POC Directional Migration Check
    # Spot indices lack genuine exchange cash volume (volume=0); do not hard-veto
    # index option entries purely from zero-volume spot proxy POC stagnation.
    _poc_has_real_vol = bool(
        not (clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS or underlying_idx)
        or (isinstance(metrics_dict, dict) and metrics_dict.get("has_real_volume"))
    )
    poc_mig = None
    if isinstance(metrics_dict, dict):
        poc_mig = (
            metrics_dict.get("poc_migration")
            or metrics_dict.get("developing_poc_migration")
            or (metrics_dict.get("volume_profile") or {}).get("poc_migration")
        )
    if _poc_has_real_vol and poc_mig and isinstance(poc_mig, str):
        poc_mig_upper = poc_mig.upper()
        flags["poc_migration"] = poc_mig_upper
        is_call_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
        is_put_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"
        if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
            if poc_mig_upper in ("DESCENDING", "STAGNANT_LOW"):
                flags["poc_acceptance_valid"] = False
                return (
                    False,
                    f"Developing POC Stagnation Veto: Price pushing to highs, but developing Point of Control (d-POC) is {poc_mig_upper}. "
                    f"Auction Market Theory indicates lack of institutional value migration. High false breakout risk.",
                    flags,
                )
        elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
            if poc_mig_upper in ("ASCENDING", "STAGNANT_HIGH"):
                flags["poc_acceptance_valid"] = False
                return (
                    False,
                    f"Developing POC Stagnation Veto: Price breaking down to lows, but developing Point of Control (d-POC) is {poc_mig_upper}. "
                    f"Auction Market Theory indicates lack of institutional value migration lower. High bear trap risk.",
                    flags,
                )
    flags["poc_acceptance_valid"] = True

    # 19. Momentum Divergence Exhaustion Trap Gate:
    # Prevents long entries on regular bearish divergence (price high on exhausted momentum)
    # and short entries on regular bullish divergence (price low on exhausted momentum / Wyckoff spring).
    div_type_val = None
    div_bias_val = None
    if isinstance(metrics_dict, dict):
        div_type_val = metrics_dict.get("divergence_type") or metrics_dict.get("divergence")
        div_bias_val = metrics_dict.get("divergence_bias")
    if not div_type_val and hasattr(alert, "divergence_type"):
        div_type_val = getattr(alert, "divergence_type", None)

    if div_type_val and isinstance(div_type_val, str):
        div_upper = div_type_val.upper()
        is_call_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "CE"
        is_put_opt = atype == "OPTIONS_MOMENTUM" and getattr(alert, "option_type", "") == "PE"

        # Long setup into Bearish Regular Divergence
        if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
            if "BEARISH_REGULAR" in div_upper or (
                div_bias_val == "BEARISH" and "REGULAR" in div_upper
            ):
                flags["divergence_sanity_valid"] = False
                return (
                    False,
                    f"Momentum Divergence Exhaustion Trap: Bearish regular RSI divergence detected ({div_type_val}). Disallow long entry into momentum exhaustion.",
                    flags,
                )
        # Short setup into Bullish Regular Divergence
        elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
            if "BULLISH_REGULAR" in div_upper or (
                div_bias_val == "BULLISH" and "REGULAR" in div_upper
            ):
                flags["divergence_sanity_valid"] = False
                return (
                    False,
                    f"Momentum Divergence Exhaustion Trap: Bullish regular RSI divergence detected ({div_type_val}). Disallow short entry into Wyckoff spring / momentum absorption.",
                    flags,
                )
    flags["divergence_sanity_valid"] = True

    # 19b. Institutional Order Flow Cumulative Volume Delta (CVD) Absorption Gate:
    # Prevents buying when passive institutional limit sellers are absorbing aggressive buyers (Bearish Exhaustion),
    # and prevents shorting when passive institutional limit buyers are absorbing sellers (Bullish Absorption).
    cvd_div = None
    if isinstance(metrics_dict, dict):
        cvd_div = (
            metrics_dict.get("cvd_divergence")
            or (metrics_dict.get("order_flow") or {}).get("cvd_divergence")
            or (metrics_dict.get("volume_profile") or {}).get("cvd_divergence")
        )
    if not cvd_div and hasattr(alert, "cvd_divergence"):
        cvd_div = getattr(alert, "cvd_divergence", None)

    if cvd_div and isinstance(cvd_div, str):
        cvd_upper = cvd_div.upper()
        is_call_opt = (
            atype in ("OPTIONS_MOMENTUM", "INDEX_CALL_SETUP")
            or getattr(alert, "option_type", "") == "CE"
        )
        is_put_opt = (
            atype in ("OPTIONS_MOMENTUM", "INDEX_PUT_SETUP")
            or getattr(alert, "option_type", "") == "PE"
        )

        # Long breakout into Bearish Exhaustion / Limit Sell Absorption
        if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
            if "BEARISH_EXHAUSTION" in cvd_upper or "SELL_ABSORPTION" in cvd_upper:
                flags["cvd_flow_valid"] = False
                return (
                    False,
                    f"Order Flow CVD Exhaustion Veto: {clean_sym} printing Bearish CVD Divergence ({cvd_div}). "
                    f"Aggressive buyers are being absorbed by passive institutional limit asks at the highs. "
                    f"Breakout is an institutional distribution trap.",
                    flags,
                )
        # Short breakdown into Bullish Absorption / Limit Buy Accumulation
        elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
            if "BULLISH_ABSORPTION" in cvd_upper or "BUY_ABSORPTION" in cvd_upper:
                flags["cvd_flow_valid"] = False
                return (
                    False,
                    f"Order Flow CVD Absorption Veto: {clean_sym} printing Bullish CVD Divergence ({cvd_div}). "
                    f"Aggressive sellers are being absorbed by passive institutional limit bids at the lows. "
                    f"Breakdown is a bear trap / Wyckoff spring accumulation.",
                    flags,
                )

    # Also check CVD Delta Aggression Ratio if present
    cvd_ratio_val = None
    if isinstance(metrics_dict, dict):
        cvd_ratio_val = metrics_dict.get("cvd_ratio") or metrics_dict.get("cvd_divergence_ratio")
    if cvd_ratio_val is not None:
        try:
            c_ratio = float(cvd_ratio_val)
            flags["cvd_ratio"] = c_ratio
            is_call_opt = (
                atype in ("OPTIONS_MOMENTUM", "INDEX_CALL_SETUP")
                or getattr(alert, "option_type", "") == "CE"
            )
            is_put_opt = (
                atype in ("OPTIONS_MOMENTUM", "INDEX_PUT_SETUP")
                or getattr(alert, "option_type", "") == "PE"
            )
            if (direction in ("BULLISH", "LONG", "BUY") or is_call_opt) and not is_put_opt:
                if 0 < c_ratio < 0.50:
                    flags["cvd_flow_valid"] = False
                    return (
                        False,
                        f"Order Flow CVD Exhaustion Veto: Seller volume delta outpaces buyers (CVD Ratio {c_ratio:.2f}x < 0.50x). "
                        f"Disallow long breakout into aggressive institutional selling pressure.",
                        flags,
                    )
            elif (direction in ("BEARISH", "SHORT", "SELL") or is_put_opt) and not is_call_opt:
                if 0 < c_ratio < 0.50:
                    flags["cvd_flow_valid"] = False
                    return (
                        False,
                        f"Order Flow CVD Absorption Veto: Buyer volume delta outpaces sellers (CVD Ratio {c_ratio:.2f}x < 0.50x). "
                        f"Disallow short breakdown into aggressive institutional buying accumulation.",
                        flags,
                    )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
    flags["cvd_flow_valid"] = True

    # 20. ADR (Average Daily Range) Exhaustion Gate:
    # Prevent buying the high of the day when asset has already exhausted >= 80% of its ADR/ATR,
    # or shorting the low of the day when >= 80% of ADR is exhausted.
    adr_val = (
        metrics_dict.get("adr")
        or metrics_dict.get("atr")
        or getattr(alert, "adr", None)
        or getattr(alert, "atr", None)
    )
    dh = float(metrics_dict.get("day_high") or getattr(alert, "day_high", 0.0) or 0.0)
    dl = float(metrics_dict.get("day_low") or getattr(alert, "day_low", 0.0) or 0.0)
    consumed_pct = metrics_dict.get("adr_consumed_pct")
    if consumed_pct is None and adr_val and dh > dl > 0:
        try:
            adr_f = float(adr_val)
            if adr_f > 0:
                consumed_pct = round(((dh - dl) / adr_f) * 100.0, 1)
        except (ValueError, TypeError):
            consumed_pct = None

    if consumed_pct is not None:
        try:
            c_pct = float(consumed_pct)
            if c_pct >= 80.0 and ltp > 0:
                # Long setup buying near day high
                if (
                    direction in ("BULLISH", "LONG", "BUY")
                    or getattr(alert, "option_type", "") == "CE"
                ) and dh > 0:
                    if (dh - ltp) / ltp <= 0.005:  # within 0.5% of day high
                        if not (is_intentional_bull_breakout or is_spread):
                            flags["adr_exhaustion_valid"] = False
                            return (
                                False,
                                f"ADR Exhaustion Trap: Asset has consumed {c_pct:.1f}% of its 14-day Average Daily Range (₹{float(adr_val):,.1f}); entry at day's high lacks expansion runway for Target 1.",
                                flags,
                            )
                # Short setup shorting near day low
                elif (
                    direction in ("BEARISH", "SHORT", "SELL")
                    or getattr(alert, "option_type", "") == "PE"
                ) and dl > 0:
                    if (ltp - dl) / ltp <= 0.005:  # within 0.5% of day low
                        if not (is_intentional_bear_breakdown or is_spread):
                            flags["adr_exhaustion_valid"] = False
                            return (
                                False,
                                f"ADR Exhaustion Trap: Asset has consumed {c_pct:.1f}% of its 14-day Average Daily Range (₹{float(adr_val):,.1f}); entry at day's low lacks expansion runway for Target 1.",
                                flags,
                            )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
    flags["adr_exhaustion_valid"] = True

    # 21–26. Circuit Limit, Breadth, Sector RRG, Physical Settlement, L2/L3 & Spread Gates
    _ok, _msg, flags = scrutiny_facade().validate_circuit_limit_headroom_gate(
        alert=alert,
        metrics_dict=metrics_dict,
        direction=direction,
        ltp=ltp,
        t1=t1,
        risk_pts=risk_pts,
        is_option_premium_levels=is_option_premium_levels,
        flags=flags,
    )
    if not _ok:
        return False, _msg, flags

    _ok, _msg, flags = scrutiny_facade().validate_market_breadth_alignment_gate(
        alert=alert,
        metrics_dict=metrics_dict,
        sym=sym,
        direction=direction,
        ltp=ltp,
        is_non_equity_desk=is_non_equity_desk,
        flags=flags,
    )
    if not _ok:
        return False, _msg, flags

    _ok, _msg, flags = scrutiny_facade().validate_sector_rrg_alignment_gate(
        alert=alert,
        metrics_dict=metrics_dict,
        sym=sym,
        clean_sym=clean_sym,
        direction=direction,
        is_non_equity_desk=is_non_equity_desk,
        is_index_sym=_is_idx_flag,
        flags=flags,
    )
    if not _ok:
        return False, _msg, flags

    # 24–26. Physical Settlement, Institutional L2/L3 Resting Wall & Spread Friction Gates
    _ok, _msg, flags = scrutiny_facade().validate_physical_settlement_gate(
        alert=alert,
        metrics_dict=metrics_dict,
        sym=sym,
        is_non_equity_desk=is_non_equity_desk,
        is_index_sym=_is_idx_flag,
        flags=flags,
    )
    if not _ok:
        return False, _msg, flags

    _ok, _msg, flags = scrutiny_facade().validate_l2_l3_resting_wall_gate(
        alert=alert,
        metrics_dict=metrics_dict,
        clean_sym=clean_sym,
        sym=sym,
        direction=direction,
        ltp=ltp,
        t1=t1,
        is_non_equity_desk=is_non_equity_desk,
        flags=flags,
        now_time=scrutiny_facade().datetime.now(IST).time(),
    )
    if not _ok:
        return False, _msg, flags

    _ok, _msg, flags = scrutiny_facade().validate_option_spread_friction_gate(
        alert=alert,
        metrics_dict=metrics_dict,
        flags=flags,
    )
    if not _ok:
        return False, _msg, flags
    if "_msg" in locals():
        ctx._msg = locals()["_msg"]
    if "_ok" in locals():
        ctx._ok = locals()["_ok"]
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "dl" in locals():
        ctx.dl = locals()["dl"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_option_premium_levels" in locals():
        ctx.is_option_premium_levels = locals()["is_option_premium_levels"]
    if "ltp" in locals():
        ctx.ltp = locals()["ltp"]
    if "s" in locals():
        ctx.s = locals()["s"]
    if "t1" in locals():
        ctx.t1 = locals()["t1"]
    if "underlying_idx" in locals():
        ctx.underlying_idx = locals()["underlying_idx"]
    return True, "", flags
