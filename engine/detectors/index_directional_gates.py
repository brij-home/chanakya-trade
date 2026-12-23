"""
engine/detectors/index_directional_gates.py — Macro/microstructure pre-gates and 5m/1m confirmation gates.
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime, timedelta
from typing import Any, Literal, Optional

from config.constants import IST
from market.rule_schedule import intraday_squareoff_cutoff, is_expiring_index_contract

Direction = Literal["BULLISH", "BEARISH"]
logger = logging.getLogger(__name__)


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
    if clean_sym not in ("NIFTY", "BANKNIFTY", "SENSEX", "MIDCPNIFTY"):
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
    is_expiring_idx = is_expiring_index_contract(clean_sym, now_dt.date())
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
    df_today_5m = None
    if ohlcv_5m is not None:
        try:
            if hasattr(ohlcv_5m, "index") and hasattr(ohlcv_5m.index, "strftime"):
                from market.ohlcv_utils import isolate_session_bars

                filtered = isolate_session_bars(
                    ohlcv_5m,
                    ref_dt=now_dt,
                    tz_convert="Asia/Kolkata",
                    fallback_to_input=False,
                )
                if filtered is not None and len(filtered) >= 1:
                    if (
                        not is_test_runner
                        and exch_sched in ("NSE", "BSE")
                        and hasattr(filtered.index, "time")
                    ):
                        cont_mask = filtered.index.time >= dtime(9, 15)
                        if bool(cont_mask.any()):
                            filtered = filtered.loc[cont_mask]
                    df_today_5m = filtered
                elif is_test_runner or ignore_time_gate:
                    df_today_5m = ohlcv_5m
            elif hasattr(ohlcv_5m, "iloc"):
                df_today_5m = ohlcv_5m
        except Exception:
            df_today_5m = ohlcv_5m

    if (
        df_today_5m is None
        and ohlcv_5m is not None
        and hasattr(ohlcv_5m, "index")
        and hasattr(ohlcv_5m.index, "strftime")
        and not is_test_runner
        and not ignore_time_gate
    ):
        try:
            from market.calendar import is_market_open

            if is_market_open(exchange=exch_sched):
                logger.warning(
                    f"{tag} No current-session 5m bars available yet for {clean_sym}; "
                    "refusing cross-session fallback to prevent stale-bar trap signals."
                )
                return df_today_5m, ohlcv_5m.iloc[0:0], False
        except Exception as exc_cal:
            logger.debug(
                f"{tag} Session calendar freshness check skipped for {clean_sym}: {exc_cal}"
            )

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
                    now_dt.replace(tzinfo=None)
                    if hasattr(now_dt, "replace")
                    else datetime.now(IST).replace(tzinfo=None)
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
            _density = float(tbt_depth.get("density_score", 0.5) or 0.0)
            _has_fortress_ask = bool(tbt_depth.get("fortress_ask_wall_confirmed"))
            _has_fortress_bid = bool(tbt_depth.get("fortress_bid_wall_confirmed"))
            _eff_obi_limit = (
                0.28 if (_density < 0.15 and not (_has_fortress_ask or _has_fortress_bid)) else 0.20
            )
            if is_bull:
                if obi_50_val <= -_eff_obi_limit:
                    logger.info(
                        f"{tag} TBT OBI Seller Dominance Veto: 50-depth OBI on {fut_sym} is {obi_50_val:+.2f} "
                        f"(<= -{_eff_obi_limit:.2f}). Institutional ask wall absorbing buyers; suppressing call setup."
                    )
                    return obi_50_val, False
                if _has_fortress_ask and obi_50_val <= -0.10:
                    logger.info(
                        f"{tag} TBT Fortress Ask Wall Veto: Immovable sell wall corroborated by negative OBI ({obi_50_val:+.2f}) on {fut_sym}. Suppressing call."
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
                if obi_50_val >= _eff_obi_limit:
                    logger.info(
                        f"{tag} TBT OBI Buyer Dominance Veto: 50-depth OBI on {fut_sym} is {obi_50_val:+.2f} "
                        f"(>= +{_eff_obi_limit:.2f}). Institutional bid wall absorbing sellers; suppressing put setup."
                    )
                    return obi_50_val, False
                if _has_fortress_bid and obi_50_val >= 0.10:
                    logger.info(
                        f"{tag} TBT Fortress Bid Wall Veto: Immovable buy wall corroborated by positive OBI ({obi_50_val:+.2f}) on {fut_sym}. Suppressing put."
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
            l2_book = None
            l2_candidates = [
                cand
                for cand in (
                    fut_sym,
                    f"BFO:{clean_sym}" if clean_sym in ("SENSEX", "BANKEX") else f"NFO:{clean_sym}",
                    f"BSE:{clean_sym}" if clean_sym in ("SENSEX", "BANKEX") else f"NSE:{clean_sym}",
                    clean_sym,
                )
                if cand
            ]
            for cand_sym in l2_candidates:
                l2_book = get_depth_book(cand_sym)
                if l2_book and l2_book.total_bid_qty > 0 and l2_book.total_ask_qty > 0:
                    break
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


def confirm_1m_close_for_breakout_ignition(
    alert: Any,
    cur_ltp: float,
    trigger: float,
) -> tuple[bool, str]:
    """Verify closed `1m` bar confirmation before igniting breakout option watches when live 1m bars exist."""
    entry_type = str(getattr(alert, "entry_type", "") or "").upper()
    if entry_type == "LIMIT_ON_PULLBACK":
        return True, "PULLBACK_LIMIT_MODE"

    plan = getattr(alert, "actionable_plan", None) or {}
    if not isinstance(plan, dict):
        return True, "NO_PLAN"

    conf_rule = str(plan.get("confirmation_rule") or "").upper()
    exec_trig = str(plan.get("execution_trigger") or "").upper()
    requires_1m = bool(
        conf_rule == "1_MIN_CANDLE_CLOSE_MANDATORY"
        or "1M_CLOSE" in exec_trig
        or "SPOT_ABOVE_" in exec_trig
        or "SPOT_BELOW_" in exec_trig
    )
    if not requires_1m:
        return True, "NOT_REQUIRED"

    # Runaway protection: if option already blasted >= +3.0% beyond trigger, allow fast fill
    if trigger > 0 and cur_ltp >= trigger * 1.030:
        return True, "RUNAWAY_BREAKOUT_OVERRIDE"

    try:
        import re
        from engine.market_matrix import get_market_matrix

        mm = get_market_matrix()
        now_ist = datetime.now(IST)

        def _latest_closed_close(df_bars: Any) -> Optional[float]:
            if df_bars is None or getattr(df_bars, "empty", True) or len(df_bars) < 2:
                return None
            c_col = "close" if "close" in df_bars.columns else "Close"
            last_idx = df_bars.index[-1]
            bar_dt = last_idx.to_pydatetime() if hasattr(last_idx, "to_pydatetime") else last_idx
            if getattr(bar_dt, "tzinfo", None) is not None:
                bar_dt = bar_dt.astimezone(IST).replace(tzinfo=None)
            now_naive = now_ist.replace(tzinfo=None)
            # Reject stale cached bars older than 15 minutes
            if hasattr(bar_dt, "hour") and abs((now_naive - bar_dt).total_seconds()) > 900.0:
                return None
            is_forming_now = hasattr(bar_dt, "replace") and bar_dt.replace(
                second=0, microsecond=0
            ) == now_naive.replace(second=0, microsecond=0)
            ref_row = (
                df_bars.iloc[-2] if (is_forming_now and len(df_bars) >= 2) else df_bars.iloc[-1]
            )
            return float(ref_row[c_col])

        m_spot = re.search(r"SPOT_(ABOVE|BELOW)_([0-9,]+(?:\.[0-9]+)?)", exec_trig)
        if m_spot:
            side_op = m_spot.group(1)
            spot_pivot = float(m_spot.group(2).replace(",", ""))
            base_sym = str(getattr(alert, "symbol", "") or "").split(":")[-1].strip().upper()
            df_spot_1m = mm.get_candles_df(base_sym, timeframe="1m", limit=6)
            closed_spot = _latest_closed_close(df_spot_1m)
            if closed_spot is not None and spot_pivot > 0:
                if side_op == "ABOVE" and closed_spot < spot_pivot:
                    return (
                        False,
                        f"AWAITING_1M_SPOT_CLOSE_ABOVE_{spot_pivot:.1f}_NOW_{closed_spot:.1f}",
                    )
                if side_op == "BELOW" and closed_spot > spot_pivot:
                    return (
                        False,
                        f"AWAITING_1M_SPOT_CLOSE_BELOW_{spot_pivot:.1f}_NOW_{closed_spot:.1f}",
                    )
                return True, f"CONFIRMED_1M_SPOT_CLOSE_{closed_spot:.1f}"

        contract_sym = str(getattr(alert, "contract_symbol", "") or "").strip()
        if contract_sym:
            df_opt_1m = mm.get_candles_df(contract_sym, timeframe="1m", limit=6)
            closed_opt = _latest_closed_close(df_opt_1m)
            if closed_opt is not None and trigger > 0:
                if closed_opt < (trigger * 0.998):
                    return False, f"AWAITING_1M_OPT_CLOSE_ABOVE_{trigger:.1f}_NOW_{closed_opt:.1f}"
                return True, f"CONFIRMED_1M_OPT_CLOSE_{closed_opt:.1f}"
    except Exception as e_suppressed:
        logger.debug(f"[index_directional_core] Non-fatal exception suppressed: {e_suppressed}")

    return True, "NO_FRESH_1M_BARS_FALLBACK"


def check_cross_index_divergence_guard(
    *,
    clean_sym: str,
    direction: str,
) -> dict[str, Any]:
    """Compare twin benchmark index posture in RAM MarketMatrix to flag isolated head-fakes."""
    twin_map = {
        "NIFTY": "BANKNIFTY",
        "BANKNIFTY": "NIFTY",
        "SENSEX": "NIFTY",
        "MIDCPNIFTY": "NIFTY",
        "FINNIFTY": "BANKNIFTY",
    }
    sym_u = str(clean_sym or "").upper().strip()
    twin = twin_map.get(sym_u, "")
    if not twin:
        return {"status": "UNAVAILABLE", "divergent": False, "conf_delta": 0}

    try:
        from engine.market_matrix import get_market_matrix

        mm = get_market_matrix()
        twin_df = mm.get_candles_df(twin, timeframe="5m", limit=20)
        if twin_df is None or getattr(twin_df, "empty", True) or len(twin_df) < 4:
            return {
                "status": "UNAVAILABLE",
                "twin_symbol": twin,
                "divergent": False,
                "conf_delta": 0,
            }

        c_col = "close" if "close" in twin_df.columns else "Close"
        h_col = "high" if "high" in twin_df.columns else "High"
        l_col = "low" if "low" in twin_df.columns else "Low"
        closes = twin_df[c_col].astype(float)
        tp_s = (twin_df[h_col].astype(float) + twin_df[l_col].astype(float) + closes) / 3.0
        twin_vwap = float(tp_s.mean() or 0.0)
        twin_last = float(closes.iloc[-1] or 0.0)
        twin_prev = float(closes.iloc[-4] or twin_last)
        twin_slope = twin_last - twin_prev
        is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")

        if twin_vwap > 0 and twin_last > 0:
            if is_bull and twin_last < (twin_vwap * 0.9985) and twin_slope < 0:
                return {
                    "status": "DIVERGENT_BEARISH_TWIN",
                    "twin_symbol": twin,
                    "divergent": True,
                    "conf_delta": -6,
                    "reason": f"{twin} trading below session proxy VWAP ({twin_last:.1f} < {twin_vwap:.1f}) and sloping down.",
                }
            if (not is_bull) and twin_last > (twin_vwap * 1.0015) and twin_slope > 0:
                return {
                    "status": "DIVERGENT_BULLISH_TWIN",
                    "twin_symbol": twin,
                    "divergent": True,
                    "conf_delta": -6,
                    "reason": f"{twin} trading above session proxy VWAP ({twin_last:.1f} > {twin_vwap:.1f}) and sloping up.",
                }
        return {"status": "ALIGNED", "twin_symbol": twin, "divergent": False, "conf_delta": 0}
    except Exception:
        return {"status": "UNAVAILABLE", "twin_symbol": twin, "divergent": False, "conf_delta": 0}


def get_cached_screener_alignment(
    *,
    clean_sym: str,
    direction: str,
    contract_sym: str = "",
) -> dict[str, Any]:
    """Read cached Fyers Screener v3 context (0 REST) to score OI bias & hot option contracts."""
    try:
        from market.fyers_screener_funnel import get_cached_screener_symbol_context

        ctx = get_cached_screener_symbol_context(clean_sym)
    except Exception:
        return {"provenance": "UNAVAILABLE", "conf_delta": 0, "hot_contract_match": False}

    if not isinstance(ctx, dict) or ctx.get("provenance") == "UNAVAILABLE":
        return {"provenance": "UNAVAILABLE", "conf_delta": 0, "hot_contract_match": False}

    fut_bias = str(ctx.get("fut_oi_bias") or "").upper()
    opt_flow = str(ctx.get("opt_flow_bias") or "").upper()
    dir_up = str(direction or "").upper()
    is_bull = dir_up in ("BULLISH", "BUY", "LONG")
    is_bear = dir_up in ("BEARISH", "SELL", "SHORT")
    if not is_bull and not is_bear:
        return {
            "provenance": ctx.get("provenance"),
            "conf_delta": 0,
            "fut_oi_bias": fut_bias or None,
            "opt_flow_bias": opt_flow or None,
            "hot_contract_match": False,
            "matched_screens": ctx.get("matched_screens", []),
        }
    conf_delta = 0

    if fut_bias:
        if is_bull:
            if fut_bias in ("LONG_BUILDUP", "SHORT_COVERING"):
                conf_delta += 3
            elif fut_bias == "SHORT_BUILDUP":
                conf_delta -= 4
        elif is_bear:
            if fut_bias in ("SHORT_BUILDUP", "LONG_UNWINDING"):
                conf_delta += 3
            elif fut_bias == "LONG_BUILDUP":
                conf_delta -= 4

    if (
        is_bull
        and opt_flow
        in (
            "SHORT_COVERING",
            "CALL_SHORT_COV",
            "CALL_LONG_BUILDUP",
            "PUT_WRITING_FLOOR",
            "PUT_WRITING_SUPPORT",
            "BULL_PCR_SUPPORT",
            "CALL_OPEN_DRIVE",
        )
    ) or (
        is_bear
        and opt_flow
        in (
            "PUT_SHORT_COV",
            "LONG_UNWINDING",
            "PUT_LONG_BUILDUP",
            "CALL_WRITING_WALL",
            "CALL_WRITING_CAP",
            "BEAR_PCR_CAP",
            "PUT_OPEN_DRIVE",
        )
    ):
        conf_delta += 2

    hot_list = [str(x or "").upper() for x in (ctx.get("hot_contracts") or [])]
    c_upper = str(contract_sym or "").upper()
    c_short = c_upper.split(":")[-1]
    hot_match = bool(c_short and any(c_short == h.split(":")[-1] or c_short in h for h in hot_list))
    if hot_match:
        conf_delta += 2

    conf_delta = max(-4, min(5, conf_delta))
    return {
        "provenance": ctx.get("provenance"),
        "conf_delta": conf_delta,
        "fut_oi_bias": fut_bias or None,
        "opt_flow_bias": opt_flow or None,
        "hot_contract_match": hot_match,
        "matched_screens": ctx.get("matched_screens", []),
    }
