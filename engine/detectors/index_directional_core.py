"""
engine/detectors/index_directional_core.py
──────────────────────────────────────────
Shared Bidirectional Index Options Setup Core (CE / PE Symmetry SSOT).

Extracts shared opening-buffer, constituent-lead, effective-dated entry cutoff,
5m OHLCV session-isolation & freshness checks, TBT 50-depth / L2 OBI vetoes,
institutional futures basis divergence checks, ATM liquidity-filtered chain
collection, and exchange/Black-Scholes Greeks resolution used identically by
`index_call_setup.py` and `index_put_setup.py`.
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime, timedelta
from typing import Any, Literal, Optional
from zoneinfo import ZoneInfo

from market.rule_schedule import expiry_weekday, intraday_squareoff_cutoff

IST = ZoneInfo("Asia/Kolkata")
Direction = Literal["BULLISH", "BEARISH"]


def check_opening_stabilization_gate(
    *,
    clean_sym: str,
    direction: Direction,
    spot: float,
    vwap: Optional[float],
    day_open_price: Optional[float],
    prev_day_high: Optional[float],
    prev_day_low: Optional[float],
    prev_close: Optional[float],
    spot_open_escape: bool,
    curr_time: dtime,
    ignore_time_gate: bool,
    is_test_runner: bool,
    ref_time: Optional[datetime],
    logger: logging.Logger,
) -> tuple[bool, Optional[str]]:
    """Enforce 09:25 IST stabilization window (relaxed to 09:18 IST on ORD escape).

    Returns `(is_opening_displacement, veto_reason_or_None)`.
    """
    if direction == "BULLISH":
        tag = "[IndexCallSetup]"
        side = "CE"
        level_slice = bool(prev_day_high and prev_day_high > 0 and spot > prev_day_high * 1.002)
        gap_pct_ok = bool(
            prev_close and prev_close > 0 and (spot - prev_close) / prev_close * 100.0 >= 0.50
        )
        vwap_aligned = bool(vwap and vwap > 0 and spot >= vwap * 0.9995)
        open_aligned = bool(day_open_price and spot >= day_open_price * 0.9990)
    else:
        tag = "[IndexPutSetup]"
        side = "PE"
        level_slice = bool(prev_day_low and prev_day_low > 0 and spot < prev_day_low * 0.998)
        gap_pct_ok = bool(
            prev_close and prev_close > 0 and (prev_close - spot) / prev_close * 100.0 >= 0.50
        )
        vwap_aligned = bool(vwap and vwap > 0 and spot <= vwap * 1.0005)
        open_aligned = bool(day_open_price and spot <= day_open_price * 1.0010)

    is_opening_displacement = bool(
        (level_slice or gap_pct_ok) and (spot_open_escape or vwap_aligned or open_aligned)
    )
    is_opening_buffer = (
        (curr_time < dtime(9, 18) if is_opening_displacement else curr_time < dtime(9, 25))
        and not ignore_time_gate
        and (not is_test_runner or ref_time is not None)
    )
    if is_opening_buffer:
        cutoff_str = "09:18" if is_opening_displacement else "09:25"
        msg = (
            f"{tag} Suppressed {side} setup on {clean_sym} at {curr_time.strftime('%H:%M:%S')}: "
            f"Opening auction stabilization window active (until {cutoff_str} IST)."
        )
        logger.info(msg)
        return is_opening_displacement, msg
    return is_opening_displacement, None


def check_constituent_lead_alignment(
    *,
    clean_sym: str,
    direction: Direction,
    is_test_runner: bool,
    quotes_map: Optional[dict[str, Any]],
    logger: logging.Logger,
) -> tuple[dict[str, Any], Optional[str]]:
    """Evaluate read-only index constituent lead/lag posture and veto strongly opposing bias."""
    lead_res: dict[str, Any] = {}
    if clean_sym not in ("NIFTY", "BANKNIFTY"):
        return lead_res, None

    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"
    side = "CE" if is_bull else "PE"
    try:
        from engine.feature_bus import evaluate_index_constituent_confluence

        lead_res = evaluate_index_constituent_confluence(
            clean_sym, direction, quotes_map=quotes_map
        )
        if not is_test_runner and lead_res.get("opposed"):
            opp_label = "strongly bearish" if is_bull else "strongly bullish"
            pct_key = "bearish_vwap_weight_pct" if is_bull else "bullish_vwap_weight_pct"
            vwap_rel = "< VWAP" if is_bull else "> VWAP"
            msg = (
                f"{tag} Suppressed {side} setup on {clean_sym}: Heavyweight constituents "
                f"{opp_label} ({lead_res.get('weighted_impulse_pct', 0.0):+.2f}%, "
                f"{lead_res.get(pct_key, 0.0):.0f}% {vwap_rel})."
            )
            logger.info(msg)
            return lead_res, msg
    except Exception as exc_lead:
        logger.debug(f"{tag} Constituent lead check skipped: {exc_lead}")
    return lead_res, None


def check_effective_option_entry_cutoff(
    *,
    clean_sym: str,
    direction: Direction,
    now_dt: datetime,
    curr_time: dtime,
    ignore_time_gate: bool,
    is_test_runner: bool,
    logger: logging.Logger,
) -> tuple[str, Optional[str]]:
    """Return `(exchange_code, veto_reason)` using `market.rule_schedule` cutoffs."""
    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"
    side = "CE" if is_bull else "PE"

    exch_sched = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
    is_expiring_idx = clean_sym in ("NIFTY", "SENSEX") and (
        now_dt.weekday() == expiry_weekday(exch_sched, now_dt.date())
    )
    sqoff_t = intraday_squareoff_cutoff(
        now_dt.date(), is_derivative=True, expiring_index=is_expiring_idx
    )
    entry_cutoff_t = (datetime.combine(now_dt.date(), sqoff_t) - timedelta(minutes=10)).time()
    if (curr_time > entry_cutoff_t) and not ignore_time_gate and not is_test_runner:
        msg = (
            f"{tag} Suppressed {side} setup on {clean_sym} at {curr_time.strftime('%H:%M:%S')}: "
            f"Intraday option entry cutoff passed ({entry_cutoff_t.strftime('%H:%M')} IST). "
            f"Inadequate session runway before {sqoff_t.strftime('%H:%M')} IST auto-square-off."
        )
        logger.info(msg)
        return exch_sched, msg
    return exch_sched, None


def isolate_and_validate_today_5m_ohlcv(
    *,
    ohlcv_5m: Any,
    now_dt: datetime,
    exch_sched: str,
    clean_sym: str,
    direction: Direction,
    is_test_runner: bool,
    ignore_time_gate: bool,
    logger: logging.Logger,
) -> tuple[Any, Any, bool]:
    """Isolate current IST session 5m bars and reject stale (>15m) live OHLCV feeds.

    Returns `(df_today_5m, active_ohlcv, is_fresh)`.
    """
    tag = "[IndexCallSetup]" if direction == "BULLISH" else "[IndexPutSetup]"
    trap_label = "false breakout traps" if direction == "BULLISH" else "false breakdown traps"
    today_str = now_dt.strftime("%Y-%m-%d")
    df_today_5m = None
    if ohlcv_5m is not None:
        try:
            if hasattr(ohlcv_5m, "index") and hasattr(ohlcv_5m.index, "strftime"):
                filtered = ohlcv_5m[ohlcv_5m.index.strftime("%Y-%m-%d") == today_str]
                if len(filtered) >= 1:
                    df_today_5m = filtered
                elif is_test_runner or ignore_time_gate:
                    df_today_5m = ohlcv_5m
            elif hasattr(ohlcv_5m, "iloc"):
                df_today_5m = ohlcv_5m
        except Exception:
            df_today_5m = ohlcv_5m

    active_ohlcv = df_today_5m if df_today_5m is not None else ohlcv_5m
    if active_ohlcv is not None and len(active_ohlcv) >= 1 and not is_test_runner:
        try:
            from market.calendar import is_market_open

            if is_market_open(exchange=exch_sched):
                last_bar_dt = active_ohlcv.index[-1]
                if hasattr(last_bar_dt, "to_pydatetime"):
                    last_bar_dt = last_bar_dt.to_pydatetime()
                if getattr(last_bar_dt, "tzinfo", None) is not None:
                    last_bar_dt = last_bar_dt.astimezone(IST).replace(tzinfo=None)
                now_loc = (
                    now_dt.replace(tzinfo=None) if hasattr(now_dt, "replace") else datetime.now()
                )
                age_minutes = (now_loc - last_bar_dt).total_seconds() / 60.0
                if age_minutes > 15.0:
                    logger.warning(
                        f"{tag} Stale 5m OHLCV detected for {clean_sym}: "
                        f"Latest bar is from {last_bar_dt.strftime('%H:%M:%S')} ({age_minutes:.1f}m ago vs {now_loc.strftime('%H:%M:%S')}). "
                        f"Aborting scan to prevent {trap_label} (Rule 10/11)."
                    )
                    return df_today_5m, active_ohlcv, False
        except Exception as e_fresh:
            logger.debug(f"{tag} Bar freshness guard check: {e_fresh}")
    return df_today_5m, active_ohlcv, True


def check_tbt_obi_directional_gate(
    *,
    clean_sym: str,
    direction: Direction,
    logger: logging.Logger,
) -> tuple[Optional[float], bool]:
    """Check 50-depth TBT and L2 order book imbalance & fortress/spoof walls symmetrically."""
    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"
    obi_50_val: Optional[float] = None
    try:
        from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol
        from market.order_book import get_depth_book

        fut_sym = resolve_tradable_tbt_symbol(clean_sym)
        tbt_depth = (
            fyers_tbt_manager.get_50_depth(fut_sym)
            if getattr(fyers_tbt_manager, "is_connected", False)
            else None
        )
        if tbt_depth and tbt_depth.get("status") not in ("UNAVAILABLE", None):
            obi_50_val = float(tbt_depth.get("obi_50", 0.0) or 0.0)
            if is_bull:
                if obi_50_val <= -0.20:
                    logger.info(
                        f"{tag} TBT OBI Seller Dominance Veto: 50-depth OBI on {fut_sym} is {obi_50_val:+.2f} "
                        f"(<= -0.20). Institutional ask wall absorbing buyers; suppressing call setup."
                    )
                    return obi_50_val, False
                if tbt_depth.get("fortress_ask_wall_confirmed"):
                    logger.info(
                        f"{tag} TBT Fortress Ask Wall Veto: Immovable sell wall detected on {fut_sym}. Suppressing call."
                    )
                    return obi_50_val, False
                if tbt_depth.get("fleeing_bid_wall_detected") or "BID_SPOOF" in str(
                    tbt_depth.get("spoof_trap_warning") or ""
                ):
                    logger.info(
                        f"{tag} TBT Bid Spoof Rugpull Veto on {fut_sym}: "
                        f"{tbt_depth.get('spoof_trap_warning') or 'fleeing bid wall'}. Suppressing bull trap."
                    )
                    return obi_50_val, False
            else:
                if obi_50_val >= 0.20:
                    logger.info(
                        f"{tag} TBT OBI Buyer Dominance Veto: 50-depth OBI on {fut_sym} is {obi_50_val:+.2f} "
                        f"(>= +0.20). Institutional bid wall absorbing sellers; suppressing put setup."
                    )
                    return obi_50_val, False
                if tbt_depth.get("fortress_bid_wall_confirmed"):
                    logger.info(
                        f"{tag} TBT Fortress Bid Wall Veto: Immovable buy wall detected on {fut_sym}. Suppressing put."
                    )
                    return obi_50_val, False
                if tbt_depth.get("fleeing_ask_wall_detected") or "ASK_SPOOF" in str(
                    tbt_depth.get("spoof_trap_warning") or ""
                ):
                    logger.info(
                        f"{tag} TBT Ask Spoof Veto on {fut_sym}: "
                        f"{tbt_depth.get('spoof_trap_warning') or 'fleeing ask wall'}. Suppressing bear trap."
                    )
                    return obi_50_val, False
        else:
            l2_book = get_depth_book(fut_sym or clean_sym)
            if l2_book and l2_book.total_bid_qty > 0 and l2_book.total_ask_qty > 0:
                obi_5_val = l2_book.obi(5)
                if is_bull and obi_5_val <= -0.22:
                    logger.info(
                        f"{tag} L2 Order Book Imbalance Veto: Heavy ask dominance (OBI-5: {obi_5_val:+.2f} <= -0.22). "
                        f"Suppressing call setup into resting asks."
                    )
                    return obi_50_val, False
                if (not is_bull) and obi_5_val >= 0.22:
                    logger.info(
                        f"{tag} L2 Order Book Imbalance Veto: Heavy bid dominance (OBI-5: {obi_5_val:+.2f} >= +0.22). "
                        f"Suppressing put setup into resting bids."
                    )
                    return obi_50_val, False
    except Exception as e_tbt:
        logger.debug(f"{tag} TBT/OBI depth check notice: {e_tbt}")
    return obi_50_val, True


def prepare_directional_index_chain(
    *,
    underlying: str,
    clean_sym: str,
    spot: float,
    chain: list[Any],
    opt_type: Literal["CE", "PE"],
    curr_time: dtime,
    now_dt: datetime,
    logger: logging.Logger,
) -> dict[str, Any]:
    """Resolve lot size, liquidity thresholds, ATM-band options, step width, 0DTE flag, and VIX regime."""
    tag = "[IndexCallSetup]" if opt_type == "CE" else "[IndexPutSetup]"
    try:
        from engine.position_sizer import get_lot_size

        lot_sz = get_lot_size(underlying) or 1
    except Exception:
        lot_sz = 1

    if clean_sym in ("SENSEX", "BANKEX"):
        min_oi, min_vol = 300, 300
    elif clean_sym == "MIDCPNIFTY":
        min_oi, min_vol = 800, 400
    elif clean_sym == "FINNIFTY":
        min_oi, min_vol = 2000, 800
    else:
        min_oi, min_vol = 5000, 1000

    session_minute = (curr_time.hour * 60 + curr_time.minute) - (9 * 60 + 15)
    if session_minute <= 20:
        min_oi = max(50, int(min_oi * 0.40))
        min_vol = max(50, int(min_vol * 0.40))
    elif session_minute <= 30:
        min_oi = max(100, int(min_oi * 0.60))
        min_vol = max(100, int(min_vol * 0.60))

    active_expiries = sorted(
        list(set(str(getattr(c, "expiry", "") or "") for c in chain if getattr(c, "expiry", None)))
    )
    nearest_exp = None
    filtered_chain = chain
    if active_expiries:
        nearest_exp = active_expiries[0]
        chain_nearest = [c for c in chain if str(getattr(c, "expiry", "") or "") == nearest_exp]
        if chain_nearest:
            filtered_chain = chain_nearest

    min_contract_prem = 2.0 if clean_sym in ("MIDCPNIFTY", "FINNIFTY") else 3.5
    contracts = [
        c
        for c in filtered_chain
        if getattr(c, "option_type", "") == opt_type
        and abs(getattr(c, "strike", 0.0) - spot) / max(1.0, spot) <= 0.018
        and getattr(c, "last_price", 0.0) >= min_contract_prem
        and getattr(c, "volume", 0) >= min_vol
        and getattr(c, "oi", 0) >= min_oi
    ]

    step_val = (
        25.0
        if clean_sym == "MIDCPNIFTY"
        else (100.0 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else 50.0)
    )

    from engine.options_hedging import classify_vix_strategy_regime, get_0dte_intraday_phase

    is_0dte_today = bool(
        nearest_exp
        and get_0dte_intraday_phase(clean_sym, now_dt=now_dt, expiry_date=nearest_exp).get(
            "is_0dte"
        )
    )
    vix_val = None
    try:
        from market.indices import get_vix

        vix_val = get_vix()
    except Exception as e_vix:
        logger.debug(f"{tag} VIX lookup failed: {e_vix}")
    vix_regime_info = classify_vix_strategy_regime(vix_val)

    return {
        "lot_sz": lot_sz,
        "min_oi": min_oi,
        "min_vol": min_vol,
        "chain": filtered_chain,
        "nearest_exp": nearest_exp,
        "contracts": contracts,
        "step_val": step_val,
        "is_0dte_today": is_0dte_today,
        "vix_val": vix_val,
        "vix_regime_info": vix_regime_info,
    }


def check_futures_basis_directional_gate(
    *,
    clean_sym: str,
    direction: Direction,
    spot: float,
    day_high: Optional[float],
    day_low: Optional[float],
    prev_day_high: Optional[float],
    h4: Optional[float],
    h5: Optional[float],
    is_test_runner: bool,
    quotes_map: Optional[dict[str, Any]],
    logger: logging.Logger,
) -> tuple[bool, bool]:
    """Return `(has_futures_basis_discount, allowed)` for directional futures-basis filter."""
    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"
    has_discount = False
    try:
        from market.indices import get_index_futures_snapshot

        has_fut_quotes = quotes_map is not None and any("FUT" in str(k) for k in quotes_map)
        is_mocked_fut = getattr(get_index_futures_snapshot, "__module__", "") != "market.indices"
        if (not is_test_runner and quotes_map is None) or has_fut_quotes or is_mocked_fut:
            fut_snap = get_index_futures_snapshot(clean_sym)
        else:
            fut_snap = None
        if fut_snap and fut_snap.get("status") in ("REAL_LIVE", "DEGRADED_CACHED"):
            fut_basis = fut_snap.get("basis")
            min_discount_cutoff = -25.0 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else -10.0
            max_premium_cutoff = 35.0 if clean_sym in ("BANKNIFTY", "SENSEX", "BANKEX") else 15.0
            if is_bull:
                if fut_basis is not None and fut_basis < min_discount_cutoff:
                    near_res = (
                        (day_high and spot and (day_high - spot) / max(1.0, spot) * 100.0 <= 0.35)
                        or (h5 and spot >= (h5 * 0.998))
                        or (h4 and spot >= (h4 * 0.998))
                        or (
                            prev_day_high
                            and spot
                            and (prev_day_high - spot) / max(1.0, spot) * 100.0 <= 0.35
                        )
                    )
                    if near_res:
                        logger.info(
                            f"{tag} Suppressed CE on {clean_sym}: Bearish Futures Basis Divergence "
                            f"(Basis {fut_basis:+.1f} pts < {min_discount_cutoff:.1f} pts vs spot ₹{spot:,.1f}). "
                            f"Institutional futures selling discount invalidates long call breakout."
                        )
                        return False, False
            else:
                if fut_basis is not None and fut_basis < min_discount_cutoff:
                    has_discount = True
                    logger.info(
                        f"{tag} Confirmed Bearish Futures Basis Divergence on {clean_sym} "
                        f"(Basis {fut_basis:+.1f} pts < {min_discount_cutoff:.1f} pts vs spot ₹{spot:,.1f}). "
                        f"Institutional futures selling confirms put thesis."
                    )
                elif fut_basis is not None and fut_basis > max_premium_cutoff:
                    if day_low and spot and (spot - day_low) / max(1.0, spot) * 100.0 <= 0.35:
                        logger.info(
                            f"{tag} Suppressed PE breakdown on {clean_sym}: Bullish Futures Premium Divergence "
                            f"(Basis {fut_basis:+.1f} pts > +{max_premium_cutoff:.1f} pts vs spot ₹{spot:,.1f}). "
                            f"Smart money buying futures at premium prevents breakdown chase."
                        )
                        return False, False
    except Exception as e_basis:
        logger.debug(f"{tag} Futures basis check notice: {e_basis}")
    return has_discount, True


def resolve_contract_greeks_and_dte(
    *,
    contract: Any,
    spot: float,
    strike: float,
    opt_ltp: float,
    opt_type: Literal["CE", "PE"],
    exp_date: Any,
    now_dt: Optional[datetime],
    caller_tag: str,
    logger: logging.Logger,
) -> tuple[Optional[float], Optional[float], Optional[float], int, bool]:
    """Compute DTE, 0DTE flag, and Delta/Gamma/IV (preferring live exchange Greeks)."""
    opt_delta = None
    opt_gamma = None
    opt_iv = None
    is_0dte = False
    dte_days = 1
    if exp_date:
        try:
            exp_d = datetime.strptime(str(exp_date)[:10], "%Y-%m-%d").date()
            today_d = (now_dt or datetime.now(IST)).date()
            dte_days = max(0, (exp_d - today_d).days)
            is_0dte = dte_days == 0
        except Exception as e_suppressed:
            logger.debug(f"[{caller_tag}] Non-fatal exception suppressed: {e_suppressed}")

    if getattr(contract, "delta", None) is not None and getattr(contract, "delta", 0.0) != 0.0:
        opt_delta = round(float(contract.delta), 4)
        opt_gamma = round(float(getattr(contract, "gamma", 0.0) or 0.0), 6)
        opt_iv = round(float(getattr(contract, "iv", 0.0) or 0.0), 2)
    elif opt_ltp > 0 and exp_date:
        try:
            from analysis.options import compute_greeks

            g = compute_greeks(spot, strike, str(exp_date)[:10], opt_type, opt_ltp, as_of=now_dt)
            if g and getattr(g, "delta", None) is not None:
                opt_delta = round(float(g.delta), 4)
                opt_gamma = round(float(g.gamma), 6)
                opt_iv = round(float(g.iv_pct), 2)
        except Exception as e_suppressed:
            logger.debug(f"[{caller_tag}] Non-fatal exception suppressed: {e_suppressed}")

    return opt_delta, opt_gamma, opt_iv, dte_days, is_0dte
