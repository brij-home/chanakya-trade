"""
engine/pipeline/gates/liquidity_and_mtf.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging
from datetime import time as dtime

from config.constants import (
    IST,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_liquidity_and_mtf_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 liquidity_and_mtf validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    alert_dt = ctx.alert_dt
    ask_val = ctx.ask_val
    atype = ctx.atype
    b = ctx.b
    bid_val = ctx.bid_val
    clean_sym = ctx.clean_sym
    clean_ts = ctx.clean_ts
    direction = ctx.direction
    flags = ctx.flags
    is_option_premium_levels = ctx.is_option_premium_levels
    is_pullback = ctx.is_pullback
    is_pullback_attr = ctx.is_pullback_attr
    is_spread = ctx.is_spread
    is_test_runner = ctx.is_test_runner
    is_thrust = ctx.is_thrust
    k = ctx.k
    ltp = ctx.ltp
    metrics_dict = ctx.metrics_dict
    raw_ts = ctx.raw_ts
    spread_pct = ctx.spread_pct
    # 8. Climax / Overbought Exhaustion Filter:
    # Prevent buying the top of a parabolic blow-off or shorting the very bottom of a capitulation
    rsi_val = None
    if isinstance(metrics_dict, dict):
        for k in ("rsi", "rsi_14", "rsi_5m", "rsi_15m"):
            if metrics_dict.get(k) is not None:
                try:
                    rsi_val = float(metrics_dict[k])
                    break
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
    if rsi_val is None and hasattr(alert, "rsi") and alert.rsi is not None:
        try:
            rsi_val = float(alert.rsi)
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")

    if rsi_val is None and not is_option_premium_levels and not is_test_runner:
        try:
            from market.history import get_ohlcv
            from analysis.technical import rsi

            df_rsi = get_ohlcv(clean_sym, days=2, interval="5minute")
            if df_rsi is not None and len(df_rsi) >= 15:
                c_s = df_rsi["close"] if "close" in df_rsi.columns else df_rsi["Close"]
                rsi_s = rsi(c_s, period=14).dropna()
                if len(rsi_s) > 0:
                    rsi_val = float(rsi_s.iloc[-1])
        except Exception as _e_rsi:
            logger.debug(f"[AlertScrutiny] On-the-fly RSI check fallback bypassed: {_e_rsi}")

    if rsi_val is not None and rsi_val > 0:
        is_put_option = (
            atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
            and getattr(alert, "option_type", "") == "PE"
        ) or direction in ("BEARISH", "SHORT", "SELL")
        is_call_option = (
            atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
            and getattr(alert, "option_type", "") == "CE"
        ) or direction in ("BULLISH", "LONG", "BUY")

        tf_str = str(
            getattr(alert, "timeframe", "")
            or (metrics_dict.get("timeframe") if isinstance(metrics_dict, dict) else "")
            or ""
        ).lower()
        is_intraday = tf_str in ("5m", "15m", "intraday", "1m", "3m") or atype in (
            "OPTIONS_MOMENTUM",
            "INTRADAY_SPARK",
            "GAMMA_BLAST",
            "SQUEEZE_BREAKOUT",
            "SQUEEZE_BREAKDOWN",
        )
        is_momentum_breakout = atype in (
            "OPTIONS_MOMENTUM",
            "OPENING_DRIVE_IGNITION",
            "INTRADAY_BREAKDOWN_SPARK",
            "INTRADAY_BREAKOUT_SPARK",
            "INDEX_PUT_SETUP",
            "INDEX_CALL_SETUP",
        )
        rsi_overbought = 82.0 if is_momentum_breakout else (74.0 if is_intraday else 78.0)
        rsi_oversold = 18.0 if is_momentum_breakout else (24.0 if is_intraday else 22.0)

        _plan_8 = getattr(alert, "actionable_plan", None)
        _pb_mandated_8 = bool(
            (
                isinstance(_plan_8, dict)
                and str(_plan_8.get("entry_mode", "") or "").upper() == "LIMIT_ON_PULLBACK"
            )
            or str(getattr(alert, "entry_type", "") or "").upper() == "LIMIT_ON_PULLBACK"
        )

        # Long equity / Call option: reject when RSI exceeds threshold
        if is_call_option and not is_put_option and not _pb_mandated_8:
            if rsi_val > rsi_overbought:
                return (
                    False,
                    f"Climax Exhaustion: {'Intraday ' if is_intraday else ''}RSI ({rsi_val:.1f}) > {rsi_overbought:.0f} entering parabolic blow-off top; wait for pullback to 20-EMA/VWAP",
                    flags,
                )
        # Short equity / Put option (underlying): reject when underlying RSI breaches oversold floor
        elif is_put_option and not is_call_option and not _pb_mandated_8:
            if rsi_val < rsi_oversold:
                return (
                    False,
                    f"Oversold Exhaustion: {'Intraday ' if is_intraday else ''}RSI ({rsi_val:.1f}) < {rsi_oversold:.0f} entering capitulation floor; wait for relief bounce before shorting",
                    flags,
                )

    # 9. Mean Reversion Extension Filter (Price extended from 20-EMA):
    if isinstance(metrics_dict, dict) and not is_option_premium_levels:
        _plan_9 = getattr(alert, "actionable_plan", None)
        _pb_mandated_9 = bool(
            (
                isinstance(_plan_9, dict)
                and str(_plan_9.get("entry_mode", "") or "").upper() == "LIMIT_ON_PULLBACK"
            )
            or str(getattr(alert, "entry_type", "") or "").upper() == "LIMIT_ON_PULLBACK"
        )
        ema20 = metrics_dict.get("ema20") or metrics_dict.get("ema_20")
        atr_val = metrics_dict.get("atr")
        if ema20 and atr_val and not _pb_mandated_9:
            try:
                ema20_f = float(ema20)
                atr_f = float(atr_val)
                if ema20_f > 0 and atr_f > 0:
                    dist_from_ema = abs(ltp - ema20_f)
                    tf_str = str(
                        getattr(alert, "timeframe", "") or metrics_dict.get("timeframe") or ""
                    ).lower()
                    is_intraday_ema = tf_str in (
                        "5m",
                        "15m",
                        "intraday",
                        "1m",
                        "3m",
                    ) or atype in ("INTRADAY_SPARK", "SQUEEZE_BREAKOUT", "SQUEEZE_BREAKDOWN")
                    max_atr_mult = 2.2 if is_intraday_ema else 3.5
                    if dist_from_ema > (max_atr_mult * atr_f):
                        return (
                            False,
                            f"Mean Reversion Risk: Extended {dist_from_ema / atr_f:.1f}x ATR from 20-EMA (₹{ema20_f:,.1f}) without structural base",
                            flags,
                        )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )

    # 10. Multi-Timeframe (15m) Trend Alignment Gate:
    # Reject 5m counter-trend scalps if higher timeframe (15m) is in conflicting structural markdown/markup,
    # UNLESS an opening drive breakdown/breakout is actively confirmed by price action.
    mtf_15m_trend = None
    has_opening_breakdown = False
    has_opening_breakout = False
    if isinstance(metrics_dict, dict):
        mtf_15m_trend = metrics_dict.get("mtf_15m_trend") or metrics_dict.get("trend_15m")
        has_opening_breakdown = bool(metrics_dict.get("has_opening_breakdown"))
        has_opening_breakout = bool(metrics_dict.get("has_opening_breakout"))
    if mtf_15m_trend:
        mtf_upper = str(mtf_15m_trend).upper()
        if (
            direction in ("BULLISH", "LONG", "BUY")
            and any(k in mtf_upper for k in ("BEAR", "DOWN", "MARKDOWN"))
            and not has_opening_breakout
        ):
            return (
                False,
                f"MTF Confluence Failure: 5m Bullish trigger conflicting with 15m structural markdown ({mtf_upper})",
                flags,
            )
        elif (
            direction in ("BEARISH", "SHORT", "SELL")
            and any(k in mtf_upper for k in ("BULL", "UP", "MARKUP"))
            and not has_opening_breakdown
        ):
            return (
                False,
                f"MTF Confluence Failure: 5m Bearish trigger conflicting with 15m structural markup ({mtf_upper})",
                flags,
            )

    # 11. Institutional Liquidity & Bid-Ask Spread Gate:
    # Wide-spread instruments trigger immediate execution drag and slippage hazard
    bid_val = None
    ask_val = None
    if isinstance(metrics_dict, dict):
        if "bid" in metrics_dict and metrics_dict["bid"] is not None:
            bid_val = metrics_dict["bid"]
        elif "best_bid" in metrics_dict and metrics_dict["best_bid"] is not None:
            bid_val = metrics_dict["best_bid"]

        if "ask" in metrics_dict and metrics_dict["ask"] is not None:
            ask_val = metrics_dict["ask"]
        elif "best_ask" in metrics_dict and metrics_dict["best_ask"] is not None:
            ask_val = metrics_dict["best_ask"]
    if bid_val is None and hasattr(alert, "bid"):
        bid_val = getattr(alert, "bid", None)
    if ask_val is None and hasattr(alert, "ask"):
        ask_val = getattr(alert, "ask", None)

    if bid_val is not None and ask_val is not None:
        try:
            b = float(bid_val)
            a = float(ask_val)
            if a > 0 and b <= 0:
                flags["spread_valid"] = False
                return (
                    False,
                    f"Zero Bid Liquidity Veto: Contract has 0.00 bid with active ask (₹{a:,.2f}). Complete absence of exit liquidity.",
                    flags,
                )
            if a > b > 0 and ltp > 0:
                mid_p = (a + b) / 2.0
                spread_pct = (a - b) / mid_p if mid_p > 0 else (a - b) / ltp
                is_idx_opt = clean_sym in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                if is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST"):
                    # Unified Bid-Ask spread limits aligned across Resolver & Gates 6b/11/26
                    max_spread = 0.025 if is_idx_opt else 0.045
                else:
                    max_spread = 0.015
                if spread_pct > max_spread:
                    flags["spread_valid"] = False
                    if not is_idx_opt and (
                        is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
                    ):
                        flags["downgrade_to_cash"] = True
                    return (
                        False,
                        f"Slippage Hazard Veto: Bid-Ask Spread ({spread_pct * 100:.2f}%) exceeds institutional threshold ({max_spread * 100:.1f}%) [Bid: Rs.{b:,.2f}, Ask: Rs.{a:,.2f}]",
                        flags,
                    )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}")
    flags["spread_valid"] = True

    # 12. Stock Option Illiquidity Gate:
    # Single-stock options frequently suffer from dry order books and wide bid-ask slippage.
    # Enforce intelligent, time-aware liquidity thresholds and unit normalization:
    if is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST"):
        is_index_option = clean_sym in (
            "NIFTY",
            "BANKNIFTY",
            "FINNIFTY",
            "MIDCPNIFTY",
            "SENSEX",
            "BANKEX",
        )
        exch_str = str(
            getattr(alert, "exchange", "")
            or (alert.get("exchange") if isinstance(alert, dict) else "")
        ).upper()
        seg_str = str(
            getattr(alert, "segment", "")
            or (alert.get("segment") if isinstance(alert, dict) else "")
        ).upper()
        is_commodity_or_currency = exch_str in ("MCX", "CDS") or seg_str in (
            "COMMODITY",
            "CURRENCY",
        )

        if not is_index_option and not is_commodity_or_currency:
            opt_oi = None
            opt_vol = None
            if isinstance(metrics_dict, dict):
                opt_oi = metrics_dict.get("oi") or metrics_dict.get("open_interest")
                opt_vol = metrics_dict.get("volume") or metrics_dict.get("vol")
            if opt_oi is None and hasattr(alert, "oi"):
                opt_oi = getattr(alert, "oi", None)
            if opt_vol is None and hasattr(alert, "volume"):
                opt_vol = getattr(alert, "volume", None)

            try:
                # Resolve contract lot size to distinguish contracts vs shares
                lot_sz = getattr(alert, "lot_size", None)
                if not lot_sz or lot_sz <= 0:
                    try:
                        from engine.position_sizer import get_lot_size

                        lot_sz = get_lot_size(clean_sym)
                    except Exception:
                        lot_sz = 1
                lot_sz = lot_sz or 1

                # 1. Open Interest severe dead-contract check
                contracts_oi = None
                if opt_oi is not None:
                    oi_f = float(opt_oi)
                    # If OI exceeds 2.5x lot size and lot size > 1, it was reported in shares
                    contracts_oi = (
                        (oi_f / lot_sz) if (lot_sz > 1 and oi_f > (lot_sz * 2.5)) else oi_f
                    )
                    if contracts_oi < 50:
                        flags["liquidity_valid"] = False
                        return (
                            False,
                            f"Stock Option Illiquidity Trap: Strike Open Interest ({contracts_oi:,.0f}) < 50 contracts (Severe liquidity risk)",
                            flags,
                        )

                # 2. Time-Aware Volume Floor
                if opt_vol is not None:
                    vol_f = float(opt_vol)
                    contracts_vol = (
                        (vol_f / lot_sz) if (lot_sz > 1 and vol_f > (lot_sz * 2.5)) else vol_f
                    )

                    # Determine session time
                    alert_dt = None
                    raw_ts = (
                        getattr(alert, "created_at", None)
                        or getattr(alert, "timestamp", None)
                        or (
                            alert.get("created_at") or alert.get("timestamp")
                            if isinstance(alert, dict)
                            else None
                        )
                    )
                    if raw_ts:
                        try:
                            if isinstance(raw_ts, scrutiny_facade().datetime):
                                alert_dt = raw_ts
                            elif isinstance(raw_ts, str):
                                clean_ts = raw_ts.replace(" IST", "").strip()
                                try:
                                    alert_dt = scrutiny_facade().datetime.strptime(
                                        clean_ts, "%Y-%m-%d %H:%M:%S"
                                    )
                                except ValueError:
                                    alert_dt = scrutiny_facade().datetime.fromisoformat(
                                        clean_ts.replace("Z", "+00:00")
                                    )
                        except Exception as e_suppressed:
                            logger.debug(
                                f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                            )
                    if not alert_dt:
                        alert_dt = scrutiny_facade().datetime.now(IST)
                    elif alert_dt.tzinfo is None:
                        alert_dt = alert_dt.replace(tzinfo=IST)
                    else:
                        alert_dt = alert_dt.astimezone(IST)

                    curr_t = alert_dt.time()

                    # Dynamic volume ramp-up thresholds:
                    # 09:15 - 09:45 IST: market opening 30 mins, volume accumulating (min 15 contracts)
                    # 09:45 - 10:30 IST: morning trend formation (min 30 contracts)
                    # 10:30+ IST: standard session institutional baseline (min 50 contracts)
                    if dtime(9, 15) <= curr_t < dtime(9, 45):
                        min_vol = 15
                    elif dtime(9, 45) <= curr_t < dtime(10, 30):
                        min_vol = 30
                    else:
                        min_vol = 50

                    if contracts_vol < min_vol:
                        flags["liquidity_valid"] = False
                        return (
                            False,
                            f"Stock Option Illiquidity Trap: Strike Daily Volume ({contracts_vol:,.0f}) < {min_vol} contracts (Illiquid execution trap)",
                            flags,
                        )

                # 3. Priority 3: Institutional Open Interest Floor (OI >= 1,000 contracts, 100 for verified decouplers)
                is_decoupler = bool(
                    flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
                    or (
                        isinstance(metrics_dict, dict)
                        and metrics_dict.get("decoupler_status") == "VERIFIED_DECOUPLER"
                    )
                )
                min_contracts_oi = 100 if is_decoupler else 1000
                if contracts_oi is not None and contracts_oi < min_contracts_oi:
                    flags["liquidity_valid"] = False
                    flags["downgrade_to_cash"] = True
                    return (
                        False,
                        f"Stock Option Illiquidity Trap: Strike Open Interest ({contracts_oi:,.0f}) < {min_contracts_oi:,} contracts (Institutional liquidity threshold not met; mandate Cash/Futures)",
                        flags,
                    )
            except (ValueError, TypeError) as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
    flags["liquidity_valid"] = True

    # 12b. Implied Volatility (IV) Percentile / Vega Crush Guard (Priority 4)
    # Option buyers into extreme IV Percentile (> 75%) face severe vega/theta crush
    # even with favorable directional movement.
    # Never conflate raw IV% with IV Percentile / IV Rank
    ivp_val = None
    if isinstance(metrics_dict, dict):
        ivp_val = (
            metrics_dict.get("iv_percentile")
            if metrics_dict.get("iv_percentile") is not None
            else (
                metrics_dict.get("iv_rank")
                if metrics_dict.get("iv_rank") is not None
                else metrics_dict.get("ivp")
            )
        )
    if ivp_val is None and hasattr(alert, "iv_percentile"):
        ivp_val = getattr(alert, "iv_percentile", None)

    if ivp_val is not None:
        try:
            ivp_float = float(ivp_val)
            flags["iv_percentile"] = ivp_float
            if ivp_float > 75.0 and (
                is_option_premium_levels or atype in ("OPTIONS_MOMENTUM", "GAMMA_BLAST")
            ):
                action_plan = getattr(alert, "actionable_plan", {}) or {}
                is_spread = bool(
                    (
                        isinstance(action_plan, dict)
                        and action_plan.get("strategy_type")
                        in ("VERTICAL_SPREAD", "SPREAD", "BULL_CALL_SPREAD", "BEAR_PUT_SPREAD")
                    )
                    or (isinstance(metrics_dict, dict) and metrics_dict.get("spread_structure"))
                )
                if not is_spread:
                    flags["iv_crush_hazard"] = True
                    flags["risk_within_bounds"] = False
                    return (
                        False,
                        f"IV Crush Hazard Veto: Contract IV Percentile ({ivp_float:.1f}%) > 75.0%. "
                        f"Naked option buying into elevated volatility faces severe vega/theta crush. "
                        f"Mandate Defined-Risk Vertical Spread.",
                        flags,
                    )
        except (ValueError, TypeError) as e_suppressed:
            logger.debug(f"[engine.alert_scrutiny] Non-fatal IV check error: {e_suppressed}")

    # 13. Midday Lunch Lull RVOL Expansion Filter (11:30 - 13:15 IST):
    # Breakouts attempted during midday lull without institutional volume frequently collapse into fakeouts.
    if atype in (
        "SQUEEZE_BREAKOUT",
        "BREAKOUT",
        "INTRADAY_MOVER_IGNITED",
        "VOLUME_EXPANSION",
        "INTRADAY_SPARK",
        "SPARK",
    ):
        alert_dt = None
        raw_ts = (
            getattr(alert, "created_at", None)
            or getattr(alert, "timestamp", None)
            or (
                alert.get("created_at") or alert.get("timestamp")
                if isinstance(alert, dict)
                else None
            )
        )
        if raw_ts:
            try:
                if isinstance(raw_ts, scrutiny_facade().datetime):
                    alert_dt = raw_ts
                elif isinstance(raw_ts, str):
                    clean_ts = raw_ts.replace(" IST", "").strip()
                    try:
                        alert_dt = scrutiny_facade().datetime.strptime(
                            clean_ts, "%Y-%m-%d %H:%M:%S"
                        )
                    except ValueError:
                        alert_dt = scrutiny_facade().datetime.fromisoformat(
                            clean_ts.replace("Z", "+00:00")
                        )
            except Exception as e_suppressed:
                logger.debug(
                    f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                )
        if not alert_dt:
            alert_dt = scrutiny_facade().datetime.now(IST)
        elif alert_dt.tzinfo is None:
            alert_dt = alert_dt.replace(tzinfo=IST)
        else:
            alert_dt = alert_dt.astimezone(IST)

        curr_time = alert_dt.time()

        if dtime(11, 30) <= curr_time <= dtime(13, 15):
            rvol = None
            if isinstance(metrics_dict, dict):
                rvol = (
                    metrics_dict.get("rvol")
                    or metrics_dict.get("rvol_20d")
                    or metrics_dict.get("volume_ratio")
                )
            if rvol is None and hasattr(alert, "rvol"):
                rvol = getattr(alert, "rvol", None)
            if rvol is not None:
                try:
                    rvol_f = float(rvol)
                    is_pullback_attr = getattr(alert, "is_pullback_or_absorption", False)
                    is_climax_adapted = bool(
                        isinstance(metrics_dict, dict)
                        and metrics_dict.get("climax_adapted_to_pullback")
                    )
                    if is_climax_adapted:
                        is_pullback = False
                    elif is_pullback_attr is True or (
                        isinstance(is_pullback_attr, bool) and is_pullback_attr
                    ):
                        is_pullback = True
                    else:
                        try:
                            from engine.alert_model import is_pullback_or_absorption_setup

                            is_pullback = is_pullback_or_absorption_setup(alert)
                        except Exception:
                            is_pullback = False

                    if is_pullback:
                        # Pullback / Retest / Absorption setups: Volume contraction is expected & healthy (supply exhaustion).
                        # Only veto if volume is abnormally heavy (RVOL >= 2.2x without reversal thrust),
                        # which signals aggressive institutional distribution / support failure.
                        is_thrust = bool(
                            (metrics_dict or {}).get("is_institutional_thrust")
                            or (metrics_dict or {}).get("institutional_thrust")
                        )
                        if rvol_f >= 2.2 and not is_thrust:
                            flags["midday_rvol_valid"] = False
                            return (
                                False,
                                f"Midday Distribution Hazard: Retest on {clean_sym} accompanied by heavy dumping volume (RVOL {rvol_f:.2f}x >= 2.2x). Support failure risk elevated.",
                                flags,
                            )
                    else:
                        # Breakout setups during lunch lull (11:30-13:15 IST):
                        # Indian markets naturally compress volume during lunch; 1.30x-1.50x during midday
                        # represents a strong abnormal volume expansion relative to the midday baseline.
                        has_order_flow = bool(
                            (metrics_dict or {}).get("cvd_aligned")
                            or (metrics_dict or {}).get("order_flow_bullish")
                            or (metrics_dict or {}).get("order_flow_bearish")
                            or (float((metrics_dict or {}).get("tbt_imbalance", 0.0) or 0.0) >= 1.5)
                        )
                        is_hedged_spread = bool(
                            getattr(alert, "hedged_spread", None)
                            or getattr(alert, "derivative_type", "") == "SPREAD"
                            or (getattr(alert, "actionable_plan", {}) or {})
                            .get("strategy", "")
                            .endswith("SPREAD")
                        )
                        min_midday_rvol = (
                            1.30
                            if (
                                has_order_flow
                                or is_hedged_spread
                                or getattr(alert, "confidence", 0) >= 82
                            )
                            else 1.50
                        )
                        if rvol_f > 0 and rvol_f < min_midday_rvol:
                            flags["midday_rvol_valid"] = False
                            return (
                                False,
                                f"Midday False Breakout Trap: Breakout attempted during lunch lull (11:30-13:15 IST) with low relative volume (RVOL {rvol_f:.2f}x < {min_midday_rvol:.2f}x). Mandate institutional volume expansion.",
                                flags,
                            )
                except (ValueError, TypeError) as e_suppressed:
                    logger.debug(
                        f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                    )
    flags["midday_rvol_valid"] = True
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "b" in locals():
        ctx.b = locals()["b"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "clean_ts" in locals():
        ctx.clean_ts = locals()["clean_ts"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "exch_str" in locals():
        ctx.exch_str = locals()["exch_str"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_hedged_spread" in locals():
        ctx.is_hedged_spread = locals()["is_hedged_spread"]
    if "is_option_premium_levels" in locals():
        ctx.is_option_premium_levels = locals()["is_option_premium_levels"]
    if "is_spread" in locals():
        ctx.is_spread = locals()["is_spread"]
    if "is_test_runner" in locals():
        ctx.is_test_runner = locals()["is_test_runner"]
    if "is_thrust" in locals():
        ctx.is_thrust = locals()["is_thrust"]
    if "ltp" in locals():
        ctx.ltp = locals()["ltp"]
    if "metrics_dict" in locals():
        ctx.metrics_dict = locals()["metrics_dict"]
    if "opt_vol" in locals():
        ctx.opt_vol = locals()["opt_vol"]
    if "seg_str" in locals():
        ctx.seg_str = locals()["seg_str"]
    return True, "", flags
