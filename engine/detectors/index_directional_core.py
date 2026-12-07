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

from config.constants import IST, NSE_INDEX_OPTION_ROOTS
from market.rule_schedule import (
    intraday_squareoff_cutoff,
    is_expiring_index_contract,
)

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
                if _has_fortress_ask:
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
                if obi_50_val >= _eff_obi_limit:
                    logger.info(
                        f"{tag} TBT OBI Buyer Dominance Veto: 50-depth OBI on {fut_sym} is {obi_50_val:+.2f} "
                        f"(>= +{_eff_obi_limit:.2f}). Institutional bid wall absorbing sellers; suppressing put setup."
                    )
                    return obi_50_val, False
                if _has_fortress_bid:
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


def _safe_contract_spread_pct(contract: Any) -> tuple[float, float, float]:
    """Return `(bid, ask, spread_pct)` safely from quote attributes."""
    bid = float(getattr(contract, "best_bid", 0.0) or getattr(contract, "bid", 0.0) or 0.0)
    ask = float(getattr(contract, "best_ask", 0.0) or getattr(contract, "ask", 0.0) or 0.0)
    lp = float(getattr(contract, "last_price", 0.0) or getattr(contract, "ltp", 0.0) or 0.0)
    mid = ((bid + ask) / 2.0) if (bid > 0 and ask > 0) else lp
    if bid > 0 and ask > bid and mid > 0:
        return bid, ask, round(((ask - bid) / mid) * 100.0, 3)
    return bid, ask, 0.0


def compute_index_contract_precision_adjustment(
    contract: Any,
    *,
    spot: float = 0.0,
    clean_sym: str = "",
    now_dt: Optional[datetime] = None,
) -> float:
    """Adjust option strike score for Delta sweet-spot [0.50, 0.65], weekly DTE, and bid-ask spread."""
    bonus = 0.0

    # 1. Delta alignment: [0.50, 0.65] captures ATM/ITM-1 gamma torque without deep-OTM theta rot
    raw_delta = getattr(contract, "delta", None)
    if raw_delta is not None:
        try:
            abs_d = abs(float(raw_delta))
            if 0.0 < abs_d <= 1.0:
                if 0.50 <= abs_d <= 0.65:
                    bonus += 20.0
                else:
                    bonus -= min(25.0, abs(abs_d - 0.575) * 45.0)
        except (TypeError, ValueError) as e_suppressed:
            logger.debug(f"[index_directional_core] Non-fatal exception suppressed: {e_suppressed}")

    # 2. Weekly expiry priority (1-7 DTE beats stagnant 15-35 DTE contracts when liquid)
    exp_raw = getattr(contract, "expiry", None) or getattr(contract, "expiry_date", None)
    if exp_raw:
        try:
            exp_d = datetime.strptime(str(exp_raw)[:10], "%Y-%m-%d").date()
            ref_d = (now_dt or datetime.now(IST)).date()
            dte = max(0, (exp_d - ref_d).days)
            if 1 <= dte <= 7:
                bonus += 16.0
            elif dte == 0:
                bonus += 6.0
            elif dte >= 15:
                bonus -= min(24.0, (dte - 10) * 1.1)
        except Exception as e_suppressed:
            logger.debug(f"[index_directional_core] Non-fatal exception suppressed: {e_suppressed}")

    # 3. Spread friction penalty / tight book reward
    bid, ask, spread_pct = _safe_contract_spread_pct(contract)
    if spread_pct > 2.2:
        bonus -= min(40.0, spread_pct * 6.0)
    elif spread_pct > 0.8:
        bonus -= (spread_pct - 0.8) * 5.0
    elif bid > 0 and ask > bid and spread_pct <= 0.6:
        bonus += 6.0

    return round(bonus, 2)


def score_index_option_contract_quality(
    contract: Any,
    *,
    spot: float,
    clean_sym: str = "",
    now_dt: Optional[datetime] = None,
) -> float:
    """Rank index option contracts by ATM/ITM-1 moneyness, liquidity, weekly DTE, Delta, and spread."""
    c_strk = float(getattr(contract, "strike", 0.0) or 0.0)
    c_v = int(getattr(contract, "volume", 0) or 0)
    c_o = int(getattr(contract, "oi", 0) or 1)
    opt_t = str(getattr(contract, "option_type", "") or "").upper()
    dist_pct = abs(c_strk - spot) / max(1.0, spot)
    v_oi = c_v / max(1, c_o)

    # Slight ITM-1 bias when volume is equal (Delta ~0.55 resists gamma-theta squeeze better than OTM)
    itm_offset = (spot - c_strk) if opt_t == "CE" else (c_strk - spot)
    itm_bonus = 8.0 if 0.0 <= itm_offset <= (spot * 0.008) else 0.0

    liq_score = min(12.0, v_oi * 4.0) + min(10.0, c_v / 25000.0)
    adj = compute_index_contract_precision_adjustment(
        contract, spot=spot, clean_sym=clean_sym, now_dt=now_dt
    )
    return round(itm_bonus + liq_score - (dist_pct * 800.0) + adj, 3)


def compute_coherent_option_risk(
    *,
    clean_sym: str,
    direction: str,
    spot: float,
    opt_ltp: float,
    bid: float,
    ask: float,
    opt_delta: Optional[float],
    ohlcv_1m: Any,
    ohlcv_5m: Any,
    vwap: Optional[float],
    day_high: Optional[float],
    day_low: Optional[float],
    lot_sz: int,
    opt_exchange: str,
    pct_risk: float,
    min_risk: float,
    now_dt: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compute L2-ask entry anchor and VIX x |Delta| x ATR x Spot-Structure coherent scalp SL/targets."""
    from engine.detectors.index_option_common import calibrate_index_option_risk_and_targets

    # Anchor option entry on liquid best_ask when quoted reasonably close to LTP
    entry_anchor = round(float(opt_ltp or 0.0), 1)
    if ask and ask > 0 and opt_ltp > 0 and ask <= (opt_ltp * 1.03):
        entry_anchor = round(max(float(opt_ltp), float(ask)), 1)

    eff_delta = abs(float(opt_delta)) if (opt_delta and abs(float(opt_delta)) > 0) else 0.58
    eff_delta = max(0.35, min(0.85, eff_delta))

    # Extract true intraday ATR (5m preferred, else 1m scaled by sqrt(5))
    atr_5m = 0.0
    for df_cand, scale in ((ohlcv_5m, 1.0), (ohlcv_1m, 2.236)):
        if df_cand is not None and not getattr(df_cand, "empty", True) and len(df_cand) >= 2:
            try:
                h_col = "high" if "high" in df_cand.columns else "High"
                l_col = "low" if "low" in df_cand.columns else "Low"
                rng = (df_cand[h_col].astype(float) - df_cand[l_col].astype(float)).tail(14)
                val = float(rng.mean() or 0.0) * scale
                if val > 0:
                    atr_5m = round(val, 2)
                    break
            except Exception:
                continue

    vix_val: Optional[float] = None
    try:
        import os

        if not (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("CHANAKYA_TESTING") == "1"):
            from market.quotes import get_vix

            _v = get_vix()
            if _v and float(_v) > 0:
                vix_val = float(_v)
    except Exception:
        vix_val = None

    # Compute coherent spot structure risk translated to option points via |Delta|
    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    spot_risk_pts = 0.0
    for df_s in (ohlcv_5m, ohlcv_1m):
        if df_s is not None and not getattr(df_s, "empty", True) and len(df_s) >= 2:
            try:
                if is_bull:
                    l_col = "low" if "low" in df_s.columns else "Low"
                    swing_lvl = float(df_s[l_col].tail(4).min())
                    spot_risk_pts = max(0.0, spot - swing_lvl)
                else:
                    h_col = "high" if "high" in df_s.columns else "High"
                    swing_lvl = float(df_s[h_col].tail(4).max())
                    spot_risk_pts = max(0.0, swing_lvl - spot)
                if atr_5m > 0:
                    spot_risk_pts = min(max(spot_risk_pts, atr_5m * 0.60), atr_5m * 2.0)
                break
            except Exception:
                spot_risk_pts = 0.0

    if spot_risk_pts <= 0 and vwap and vwap > 0 and spot > 0:
        vwap_dist = (spot - float(vwap)) if is_bull else (float(vwap) - spot)
        if vwap_dist > 0:
            spot_risk_pts = min(vwap_dist + (atr_5m * 0.25), max(12.0, spot * 0.0022))

    # Bound coherent delta-translated SL so noisy ticks don't clip good trades
    idx_risk_cap = 26.0 if clean_sym in ("NIFTY", "FINNIFTY", "MIDCPNIFTY") else 68.0
    max_risk_pts = max(min_risk, min(round(entry_anchor * 0.20, 1), idx_risk_cap))
    delta_opt_risk = round(spot_risk_pts * eff_delta, 1) if spot_risk_pts > 0 else 0.0
    raw_floor_pts = max(min_risk, round(entry_anchor * pct_risk, 1))
    coherent_risk_pts = min(max_risk_pts, max(raw_floor_pts, delta_opt_risk))

    raw_sl = round(max(1.0, entry_anchor - coherent_risk_pts), 1)
    cal_scalp = calibrate_index_option_risk_and_targets(
        clean_sym=clean_sym,
        opt_ltp=entry_anchor,
        sl_premium=raw_sl,
        t0_5_premium=round(entry_anchor + (coherent_risk_pts * 0.90), 1),
        t1_premium=round(entry_anchor + (coherent_risk_pts * 2.0), 1),
        t2_premium=round(entry_anchor + (coherent_risk_pts * 3.5), 1),
        t3_premium=round(entry_anchor + (coherent_risk_pts * 5.5), 1),
        opt_delta=eff_delta,
        vix_val=vix_val,
        atr_5m=atr_5m,
        lot_sz=lot_sz,
        exchange=opt_exchange,
        bid=bid if bid > 0 else None,
        ask=ask if ask > 0 else None,
        default_risk_pct=pct_risk,
        preserve_raw_risk=bool(atr_5m <= 0),
    )
    return {
        "entry_anchor": entry_anchor,
        "atr_5m": atr_5m,
        "vix_val": vix_val,
        "eff_delta": eff_delta,
        "spot_risk_pts": round(spot_risk_pts, 1),
        "coherent_risk_pts": coherent_risk_pts,
        "cal_scalp": cal_scalp,
    }


def build_delta_translated_spot_trigger(
    *,
    spot: float,
    spot_pivot: float,
    direction: str,
    opt_ltp: float,
    ask: float = 0.0,
    eff_delta: float = 0.5,
    opt_gamma: float = 0.0,
) -> tuple[float, float, str]:
    """Translate an underlying spot pivot distance into an option BUY SL-LIMIT trigger via Delta+Gamma."""
    base_px = float(
        ask if (ask and ask > 0 and opt_ltp > 0 and ask <= opt_ltp * 1.03) else (opt_ltp or 0.0)
    )
    if base_px <= 0:
        return 0.0, 0.0, "ON_TRIGGER"

    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    dx = (
        ((spot_pivot - spot) if is_bull else (spot - spot_pivot))
        if (spot_pivot and spot_pivot > 0 and spot > 0)
        else 0.0
    )
    abs_d = max(0.30, min(0.85, abs(float(eff_delta or 0.5))))
    gamma_v = max(0.0, float(opt_gamma or 0.0))

    if dx > 0:
        move_opt = (abs_d * dx) + (0.5 * gamma_v * (dx**2)) + max(0.5, base_px * 0.004)
        min_trig = round(base_px * 1.004, 1)
        max_trig = round(base_px * 1.08, 1)
        trig = round(min(max_trig, max(min_trig, base_px + move_opt)), 1)
        side_word = "ABOVE" if is_bull else "BELOW"
        exec_str = f"SPOT_{side_word}_{spot_pivot:,.1f}_OPT_ABOVE_₹{trig:,.1f}"
    else:
        trig = round(max(base_px * 1.008, base_px + 0.5), 1)
        exec_str = f"ABOVE_₹{trig:,.1f}_ON_1M_CLOSE"

    lim_px = round(trig * 1.012, 1)
    return trig, lim_px, exec_str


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
    is_bull = str(direction or "").upper() in ("BULLISH", "BUY", "LONG")
    conf_delta = 0

    if fut_bias:
        if is_bull:
            if fut_bias in ("LONG_BUILDUP", "SHORT_COVERING"):
                conf_delta += 3
            elif fut_bias == "SHORT_BUILDUP":
                conf_delta -= 4
        else:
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
        not is_bull
        and opt_flow
        in (
            "SHORT_COVERING",
            "PUT_SHORT_COV",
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


def _prefer_1m_ltf_bars(
    *,
    clean_sym: str,
    df_ltf: Optional[Any],
    spot: float,
    logger: Optional[logging.Logger] = None,
) -> tuple[Optional[Any], str]:
    """Prefer fresh `1m` LTF bars from MarketMatrix when available and consistent with `spot`."""
    try:
        if df_ltf is not None and not getattr(df_ltf, "empty", True) and len(df_ltf) >= 5:
            if hasattr(df_ltf.index, "to_series"):
                dt_med = df_ltf.index.to_series().diff().dropna().dt.total_seconds().median()
                if dt_med and float(dt_med) <= 90.0:
                    return df_ltf, "1m"
        from engine.market_matrix import get_market_matrix

        mm = get_market_matrix()
        cached_1m = mm.get_candles_df(clean_sym, timeframe="1m", limit=40)
        if cached_1m is not None and not getattr(cached_1m, "empty", True) and len(cached_1m) >= 12:
            c_col = "close" if "close" in cached_1m.columns else "Close"
            last_close = float(cached_1m[c_col].iloc[-1] or 0.0)
            spot_ok = spot <= 0 or (
                last_close > 0 and abs(last_close - spot) / max(1.0, spot) <= 0.015
            )
            fresh_ok = True
            if (
                df_ltf is not None
                and not getattr(df_ltf, "empty", True)
                and hasattr(df_ltf.index, "max")
                and hasattr(cached_1m.index, "max")
            ):
                try:
                    t_ltf = df_ltf.index[-1]
                    t_1m = cached_1m.index[-1]
                    if hasattr(t_ltf, "tzinfo") and t_ltf.tzinfo is not None:
                        t_ltf = t_ltf.replace(tzinfo=None)
                    if hasattr(t_1m, "tzinfo") and t_1m.tzinfo is not None:
                        t_1m = t_1m.replace(tzinfo=None)
                    if abs((t_ltf - t_1m).total_seconds()) > 900.0:
                        fresh_ok = False
                except Exception:
                    fresh_ok = True
            if spot_ok and fresh_ok:
                return cached_1m, "1m"
    except Exception as e_1m:
        if logger:
            logger.debug(f"[FractalEntry] 1m LTF preference lookup skipped for {clean_sym}: {e_1m}")
    return df_ltf, "5m"


def refine_index_fractal_entry(
    *,
    clean_sym: str,
    direction: Direction,
    spot: float,
    underlying_spot_sl: float,
    htf_target: Optional[float] = None,
    htf_zone: Optional[tuple[float, float]] = None,
    df_ltf: Optional[Any] = None,
    atr_5m: float = 0.0,
    dynamic_spot_sl_floor: float = 0.0,
    opt_ltp: float = 0.0,
    eff_delta: float = 0.5,
    opt_gamma: float = 0.0,
    logger: Optional[logging.Logger] = None,
) -> dict[str, Any]:
    """Refine index spot invalidation and LTF pull-back limit levels via `coordinate_fractal_entry`."""
    refined_sl = round(float(underlying_spot_sl), 1) if underlying_spot_sl else 0.0
    fallback = {
        "refined_spot_sl": refined_sl,
        "fractal_blueprint": None,
        "has_micro_sweep": False,
        "has_micro_choch": False,
        "entry_type": "STANDARD",
        "is_confirmed": False,
        "limit_opt_entry": round(float(opt_ltp), 1) if opt_ltp > 0 else 0.0,
    }
    if spot <= 0:
        return fallback

    ltf_bars, ltf_tf_used = _prefer_1m_ltf_bars(
        clean_sym=clean_sym, df_ltf=df_ltf, spot=spot, logger=logger
    )
    if ltf_bars is None or getattr(ltf_bars, "empty", True) or len(ltf_bars) < 5:
        import os

        is_test_runner = bool(
            os.environ.get("CHANAKYA_TESTING") == "1"
            or os.environ.get("DEPLOY_MODE") == "test"
            or "PYTEST_CURRENT_TEST" in os.environ
        )
        if not is_test_runner:
            try:
                from engine.market_matrix import get_market_matrix

                mm = get_market_matrix()
                cached_5m = mm.get_candles_df(clean_sym, timeframe="5m", limit=40)
                if cached_5m is not None and len(cached_5m) >= 5:
                    ltf_bars = cached_5m
            except Exception as exc_mm:
                if logger:
                    logger.debug(
                        f"[IndexFractal] Matrix cache read skipped for {clean_sym}: {exc_mm}"
                    )

    band = max(spot * 0.0018, (atr_5m * 0.8) if atr_5m > 0 else spot * 0.0018)
    is_bull = direction == "BULLISH"
    if htf_zone is not None:
        zone_pair = (float(max(htf_zone)), float(min(htf_zone)))
    elif is_bull:
        zone_pair = (spot + band * 0.25, max(1.0, spot - band))
    else:
        zone_pair = (spot + band, max(1.0, spot - band * 0.25))

    risk_span = max(band, abs(spot - refined_sl) if refined_sl > 0 else band)
    if htf_target is not None and (
        (is_bull and float(htf_target) > spot) or ((not is_bull) and float(htf_target) < spot)
    ):
        target_spot = float(htf_target)
    else:
        target_spot = spot + (risk_span * 2.5 if is_bull else -risk_span * 2.5)

    try:
        from engine.fractal_entry_coordinator import coordinate_fractal_entry

        bp = coordinate_fractal_entry(
            symbol=clean_sym,
            direction=direction,
            htf_zone=zone_pair,
            htf_target=target_spot,
            df_ltf=ltf_bars,
            ltp=spot,
            atr_ltf=atr_5m if atr_5m > 0 else None,
        )
    except Exception as exc_fr:
        if logger:
            logger.debug(f"[IndexFractal] Coordinator skipped for {clean_sym}: {exc_fr}")
        return fallback

    has_bars = ltf_bars is not None and not getattr(ltf_bars, "empty", True) and len(ltf_bars) >= 5
    min_floor = max(float(dynamic_spot_sl_floor or 0.0), spot * 0.0012)
    if has_bars and bp.is_confirmed and bp.stop_loss > 0:
        if is_bull:
            max_safe_sl = spot - min_floor
            if (refined_sl <= 0 or bp.stop_loss > refined_sl) and bp.stop_loss <= max_safe_sl:
                refined_sl = round(bp.stop_loss, 1)
        else:
            min_safe_sl = spot + min_floor
            if (refined_sl <= 0 or bp.stop_loss < refined_sl) and bp.stop_loss >= min_safe_sl:
                refined_sl = round(bp.stop_loss, 1)

    spot_pullback = max(0.0, (spot - bp.entry_price) if is_bull else (bp.entry_price - spot))
    eff_atr_ref = float(atr_5m or 0.0)
    if (
        eff_atr_ref <= 0
        and ltf_bars is not None
        and not getattr(ltf_bars, "empty", True)
        and len(ltf_bars) >= 5
    ):
        try:
            _h_c = "high" if "high" in ltf_bars.columns else "High"
            _l_c = "low" if "low" in ltf_bars.columns else "Low"
            _rng = (ltf_bars[_h_c].astype(float) - ltf_bars[_l_c].astype(float)).tail(14)
            _mean_rng = float(_rng.mean() or 0.0)
            eff_atr_ref = (_mean_rng * 2.236) if ltf_tf_used == "1m" else _mean_rng
        except Exception:
            eff_atr_ref = 0.0
    extension_atr = round(spot_pullback / eff_atr_ref, 3) if eff_atr_ref > 0 else 0.0

    abs_delta = max(0.25, min(0.95, abs(float(eff_delta or 0.5))))
    gamma_val = max(0.0, float(opt_gamma or 0.0))
    limit_opt = float(opt_ltp or 0.0)
    if limit_opt > 0 and spot_pullback > 0:
        # Second-order Delta-Gamma option translation: pullback slightly lowers long option Delta
        delta_gamma_pullback = max(
            spot_pullback * max(0.25, abs_delta * 0.70),
            (abs_delta * spot_pullback) - (0.5 * gamma_val * (spot_pullback**2)),
        )
        opt_pullback = min(limit_opt * 0.22, delta_gamma_pullback)
        limit_opt = round(max(1.0, limit_opt - opt_pullback), 1)

    discount_pct = (
        ((float(opt_ltp or 0.0) - limit_opt) / float(opt_ltp or 1.0))
        if (opt_ltp and opt_ltp > 0)
        else 0.0
    )
    pullback_recommended = bool(
        bp.is_confirmed
        and bp.entry_type in ("LIMIT_FVG_50", "LIMIT_OTE")
        and opt_ltp > 0
        and limit_opt > 1.0
        and limit_opt < opt_ltp
        and extension_atr > 0.45
        and discount_pct >= 0.04
    )

    return {
        "refined_spot_sl": refined_sl,
        "fractal_blueprint": bp.to_dict(),
        "has_micro_sweep": bool(bp.has_micro_sweep),
        "has_micro_choch": bool(bp.has_micro_choch),
        "entry_type": bp.entry_type,
        "is_confirmed": bool(bp.is_confirmed),
        "limit_opt_entry": limit_opt,
        "extension_atr": extension_atr,
        "pullback_recommended": pullback_recommended,
        "ltf_timeframe": ltf_tf_used,
    }


def resolve_index_session_open_price(
    underlying: str,
    clean_sym: str,
    quotes_map: Optional[dict[str, Any]] = None,
    ohlcv_5m: Optional[Any] = None,
    ref_time: Optional[datetime] = None,
) -> Optional[float]:
    """Resolve current session opening spot price symmetrically from quotes_map or 5m OHLCV."""
    day_open_price: Optional[float] = None
    if quotes_map:
        if clean_sym == "BANKNIFTY":
            possible_keys: tuple[str, ...] = (
                clean_sym,
                f"NSE:{clean_sym}",
                "NSE:NIFTYBANK-INDEX",
                "NSE:NIFTY BANK",
                "NIFTY BANK",
                underlying,
            )
        elif clean_sym == "NIFTY":
            possible_keys = (
                clean_sym,
                f"NSE:{clean_sym}",
                "NSE:NIFTY50-INDEX",
                "NSE:NIFTY 50",
                "NIFTY 50",
                underlying,
            )
        elif clean_sym in ("SENSEX", "BANKEX"):
            possible_keys = (
                clean_sym,
                f"BSE:{clean_sym}",
                f"BSE:{clean_sym}-INDEX",
                f"NSE:{clean_sym}",
                underlying,
            )
        else:
            possible_keys = (clean_sym, f"NSE:{clean_sym}", underlying)

        for key in possible_keys:
            if key in quotes_map:
                q_obj = quotes_map[key]
                q_open = getattr(q_obj, "open", 0.0) or getattr(q_obj, "day_open", 0.0) or 0.0
                if q_open and float(q_open) > 0:
                    day_open_price = float(q_open)
                    break

    if day_open_price is None and ohlcv_5m is not None:
        try:
            col_o = "open" if "open" in ohlcv_5m.columns else "Open"
            now_dt_ref = ref_time or datetime.now(IST)
            today_str = now_dt_ref.strftime("%Y-%m-%d")
            if hasattr(ohlcv_5m, "index") and hasattr(ohlcv_5m.index, "strftime"):
                today_bars = ohlcv_5m[ohlcv_5m.index.strftime("%Y-%m-%d") == today_str]
                if len(today_bars) >= 1:
                    day_open_price = float(today_bars[col_o].iloc[0])
            if day_open_price is None and hasattr(ohlcv_5m, "iloc") and len(ohlcv_5m) >= 1:
                day_open_price = float(ohlcv_5m[col_o].iloc[-1])
        except Exception as exc_open:
            logger.debug(
                "[index_directional_core] Session open fallback note for %s: %s",
                clean_sym,
                exc_open,
            )

    return day_open_price


def evaluate_institutional_flow_confluence(
    *,
    active_ohlcv: Any,
    clean_sym: str,
    spot: float,
    direction: Direction,
    curr_time: dtime,
    logger: logging.Logger,
) -> tuple[str, str, str, str, int, int]:
    """Evaluate symmetric OBV, Triple-DMI, VSA & AVWAP confluence for CE/PE index setups.

    Returns `(vsa_signal_val, avwap_bias_val, obv_div_val, dmi_model_val, conf_bonus, flow_penalty)`.
    """
    vsa_signal_val = "NEUTRAL"
    avwap_bias_val = "NEUTRAL"
    obv_div_val = "NONE"
    dmi_model_val = "NEUTRAL"
    conf_bonus = 0
    flow_penalty = 0

    min_flow_bars = 5 if direction == "BULLISH" else (2 if curr_time <= dtime(9, 45) else 5)
    if active_ohlcv is None or len(active_ohlcv) < min_flow_bars:
        return vsa_signal_val, avwap_bias_val, obv_div_val, dmi_model_val, conf_bonus, flow_penalty

    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"
    try:
        from analysis.anchored_vwap import detect_intraday_anchors
        from analysis.dmi_filter import evaluate_triple_dmi
        from analysis.obv import analyse_obv
        from analysis.vsa import analyse_vsa

        _obv = analyse_obv(active_ohlcv, is_intraday=True)
        obv_div_val = _obv.divergence
        aligned_obv = (
            ("BULLISH_DIVERGENCE", "BULLISH_CONVERGENCE")
            if is_bull
            else ("BEARISH_DIVERGENCE", "BEARISH_CONVERGENCE")
        )
        opposing_obv = "BEARISH_DIVERGENCE" if is_bull else "BULLISH_DIVERGENCE"
        if _obv.divergence in aligned_obv:
            conf_bonus += 6
        elif _obv.divergence == opposing_obv:
            flow_penalty += 10

        _dmi = evaluate_triple_dmi(active_ohlcv, is_intraday=True)
        dmi_model_val = _dmi.verdict
        aligned_dmi = (
            ("TRIPLE_BULLISH_CONFIRMED", "BULLISH_ESTABLISHED")
            if is_bull
            else ("TRIPLE_BEARISH_CONFIRMED", "BEARISH_ESTABLISHED")
        )
        opposing_dmi = "TRIPLE_BEARISH_CONFIRMED" if is_bull else "TRIPLE_BULLISH_CONFIRMED"
        if _dmi.verdict in aligned_dmi:
            conf_bonus += 6
        elif _dmi.verdict == opposing_dmi:
            flow_penalty += 10

        _vsa = analyse_vsa(active_ohlcv, symbol=clean_sym, is_intraday=True)
        vsa_signal_val = _vsa.vsa_signal
        if _vsa.bias == direction:
            conf_bonus += min(8, max(4, _vsa.conviction_modifier))
        elif _vsa.is_fake_breakout_risk:
            flow_penalty += 8

        _avwap = detect_intraday_anchors(active_ohlcv, spot_price=spot)
        avwap_bias_val = _avwap.get("bias", "NEUTRAL")
        if avwap_bias_val == direction:
            conf_bonus += 5
    except Exception as e_flow:
        logger.debug(f"{tag} Flow analysis skipped: {e_flow}")

    return vsa_signal_val, avwap_bias_val, obv_div_val, dmi_model_val, conf_bonus, flow_penalty


def dampen_choppy_directional_confidence(
    *,
    confidence: int,
    signals: list[str],
    eagle_regime: Any,
    direction: Direction,
    curr_time: dtime,
    is_institutional_thrust: bool,
) -> int:
    """Apply symmetric balanced/chop regime confidence cap unless fade/thrust exempt."""
    is_range_boundary_fade = any(
        s in signals
        for s in (
            "DISTRIBUTION_TOP",
            "ACCUMULATION_BOTTOM",
            "LONG_UNWINDING_FLUSH",
            "SHORT_SQUEEZE_UNWIND",
            "SUPPLY_ZONE_SWEEP",
            "DEMAND_ZONE_SWEEP",
            "INTRADAY_CAPITULATION_REVERSAL",
            "FAILED_DAY_HIGH_BREAKOUT",
            "FAILED_DAY_LOW_BREAKDOWN",
        )
    )
    thrust_tag = (
        "INSTITUTIONAL_EXPANSION_THRUST"
        if direction == "BULLISH"
        else "INSTITUTIONAL_EXPANSION_BREAKDOWN"
    )
    opening_exempt = direction == "BEARISH" and curr_time <= dtime(9, 45) and len(signals) >= 3
    if (
        eagle_regime is not None
        and not is_range_boundary_fade
        and not is_institutional_thrust
        and thrust_tag not in signals
        and not opening_exempt
    ):
        adx_val = float(getattr(eagle_regime, "adx_14", 0.0) or 0.0)
        low_adx = (adx_val < 22.0) if direction == "BULLISH" else (0 < adx_val < 22.0)
        if (
            eagle_regime.chop_index >= 50.0
            or eagle_regime.overall_environment in ("WHIPSAW_CHOP_TRAP", "BALANCED_RANGE")
            or low_adx
        ):
            confidence = min(78, max(50, confidence - 10))
    return confidence


def audit_directional_option_liquidity_and_friction(
    *,
    best_contract: Any,
    underlying: str,
    clean_sym: str,
    direction: Direction,
    lot_sz: int,
    opt_ltp: float,
    t1_premium: float,
    sl_premium: float,
    is_test_runner: bool,
    logger: logging.Logger,
) -> tuple[dict[str, Any], float, str, Optional[str], Optional[str]]:
    """Run unified option liquidity + Apr-2026 friction viability check for CE/PE index setups.

    Returns `(liq_audit, bid_ask_spread_pct, liquidity_status, friction_badge, veto_reason)`.
    """
    side_label = "call" if direction == "BULLISH" else "put"
    try:
        from market.options import audit_option_liquidity

        liq_audit = audit_option_liquidity(best_contract, underlying=underlying, lot_size=lot_sz)
    except Exception as e_liq:
        logger.debug(f"[{clean_sym}] Option liquidity audit fallback: {e_liq}")
        liq_audit = {"liquidity_status": "UNKNOWN", "bid_ask_spread_pct": 0.0}

    bid_ask_spread_pct = (
        float(liq_audit.get("bid_ask_spread_pct"))
        if liq_audit.get("bid_ask_spread_pct") is not None
        else 0.0
    )
    liquidity_status = str(liq_audit.get("liquidity_status") or "UNKNOWN")

    if not is_test_runner and (
        liquidity_status == "ILLIQUID"
        or (liq_audit.get("bid_ask_spread_pct") is not None and bid_ask_spread_pct > 6.0)
    ):
        msg = (
            f"[{clean_sym}] Index {side_label} setup rejected due to illiquid option contract: "
            f"status={liquidity_status}, spread={bid_ask_spread_pct:.1f}%"
        )
        logger.warning(msg)
        return liq_audit, bid_ask_spread_pct, liquidity_status, None, msg

    if not is_test_runner and opt_ltp > 0 and t1_premium > opt_ltp and 0 < sl_premium < opt_ltp:
        try:
            from engine.option_target_calibration import evaluate_option_friction_viability

            _bid = float(
                getattr(best_contract, "best_bid", 0.0) or getattr(best_contract, "bid", 0.0) or 0.0
            )
            _ask = float(
                getattr(best_contract, "best_ask", 0.0) or getattr(best_contract, "ask", 0.0) or 0.0
            )
            _fric = evaluate_option_friction_viability(
                entry_price=opt_ltp,
                target_1=t1_premium,
                stop_loss=sl_premium,
                quantity=lot_sz,
                bid=_bid,
                ask=_ask,
                segment="OPTIONS",
                max_spread_pct=5.5,
                max_friction_drag_pct=28.0,
                min_net_rr=1.05,
            )
            if not _fric["viable"]:
                msg = (
                    f"[{clean_sym}] Index {side_label} setup rejected pre-creation on friction/spread: "
                    f"{_fric['reason']}"
                )
                logger.info(msg)
                return liq_audit, bid_ask_spread_pct, liquidity_status, None, msg
        except Exception as _e_fric:
            logger.debug(f"[{clean_sym}] Index {side_label} friction check skipped: {_e_fric}")

    execution_friction_badge = (
        f"⚠️ WIDE SPREAD ({bid_ask_spread_pct:.1f}%) — STRICT LIMIT ONLY"
        if bid_ask_spread_pct > 2.5
        else None
    )
    return liq_audit, bid_ask_spread_pct, liquidity_status, execution_friction_badge, None


def compute_synthetic_spot_anchored_stop(
    *,
    clean_sym: str,
    direction: Direction,
    spot: float,
    strike: float,
    opt_ltp: float,
    opt_delta: Optional[float],
    opt_gamma: Optional[float],
    calc_risk: float,
    vix_val: Optional[float],
    atr_14_local: float,
    daily_levels: Any,
    day_low: Optional[float],
    day_high: Optional[float],
    prev_day_low: Optional[float],
    prev_day_high: Optional[float],
    effective_vwap: float,
    signals: list[str],
    active_ohlcv: Any,
    curr_time: dtime,
    lot_sz: int,
    opt_exchange: str,
    best_contract: Any,
    stage: str,
    has_prox_cue: bool,
    is_institutional_thrust: bool,
    logger: logging.Logger,
) -> dict[str, Any]:
    """Compute symmetric spot-anchored structural SL, fractal pullback & delta-harmonized option targets."""
    from engine.detectors.index_option_common import calibrate_index_option_risk_and_targets

    is_bull = direction == "BULLISH"
    tag = "[IndexCallSetup]" if is_bull else "[IndexPutSetup]"

    has_qualified_delta = bool(
        opt_delta and (float(opt_delta) > 0 if is_bull else float(opt_delta) != 0)
    )
    eff_delta = abs(float(opt_delta)) if has_qualified_delta else 0.50
    spot_risk_pts = round(calc_risk / max(0.20, eff_delta), 1)

    if not (vix_val and float(vix_val) > 0):
        try:
            from engine.market_regime_gate import get_cached_regime

            _reg_v = get_cached_regime()
            if _reg_v and getattr(_reg_v, "vix", None) and float(_reg_v.vix) > 0:
                vix_val = float(_reg_v.vix)
        except Exception as e_vix:
            logger.debug(f"{tag} Regime VIX fallback: {e_vix}")
            vix_val = None
    vix_scalar = (
        max(0.75, min(2.0, (float(vix_val) / 15.0) ** 0.5))
        if (vix_val and float(vix_val) > 0)
        else 1.0
    )
    effective_atr_5m = atr_14_local if (atr_14_local and atr_14_local > 0) else 0.0
    if effective_atr_5m <= 0 and daily_levels and getattr(daily_levels, "atr_14", None):
        effective_atr_5m = float(daily_levels.atr_14) * 0.12

    if effective_atr_5m > 0:
        dynamic_spot_sl_floor = round(max(effective_atr_5m * 0.85 * vix_scalar, spot * 0.0015), 1)
        dynamic_buffer = round(max(effective_atr_5m * 0.25, spot * 0.0008), 1)
    else:
        dynamic_spot_sl_floor = round(spot * 0.0018 * vix_scalar, 1)
        dynamic_buffer = round(spot * 0.0010, 1)

    effective_spot_risk = max(spot_risk_pts, dynamic_spot_sl_floor)
    max_allowable_spot_risk = max(effective_spot_risk * 1.6, spot * 0.005)

    if is_bull:
        underlying_spot_sl = round(spot - effective_spot_risk, 1)
        if day_low and day_low > 0 and day_low < spot:
            buffered_dl = round(day_low - dynamic_buffer, 1)
            if (spot - buffered_dl) <= max_allowable_spot_risk:
                underlying_spot_sl = min(buffered_dl, round(spot - dynamic_spot_sl_floor, 1))
            else:
                local_swing_l = spot - effective_spot_risk
                if (
                    active_ohlcv is not None
                    and hasattr(active_ohlcv, "iloc")
                    and len(active_ohlcv) >= 3
                ):
                    try:
                        col_l = "low" if "low" in active_ohlcv.columns else "Low"
                        local_swing_l = float(active_ohlcv[col_l].iloc[-4:].min()) - dynamic_buffer
                    except Exception as e_swing:
                        logger.debug(f"{tag} Local swing calculation fallback: {e_swing}")
                underlying_spot_sl = round(
                    max(
                        spot - max_allowable_spot_risk,
                        min(local_swing_l, spot - dynamic_spot_sl_floor),
                    ),
                    1,
                )
        if (
            0 < effective_vwap < spot
            and "VWAP_BREAKOUT" in signals
            and not any(
                s in signals
                for s in ("ACCUMULATION_BOTTOM", "FAILED_DAY_LOW_BREAKDOWN", "PDL_DEMAND_REJECTION")
            )
        ):
            vwap_sl_floor = round(
                min(spot - dynamic_spot_sl_floor, effective_vwap - dynamic_buffer), 1
            )
            underlying_spot_sl = max(underlying_spot_sl, vwap_sl_floor)
        htf_target = day_high if (day_high and day_high > spot) else prev_day_high
    else:
        underlying_spot_sl = round(spot + effective_spot_risk, 1)
        if day_high and day_high > 0 and day_high > spot:
            buffered_dh = round(day_high + dynamic_buffer, 1)
            if (buffered_dh - spot) <= max_allowable_spot_risk:
                underlying_spot_sl = max(buffered_dh, round(spot + dynamic_spot_sl_floor, 1))
            else:
                local_swing_h = spot + effective_spot_risk
                if (
                    active_ohlcv is not None
                    and hasattr(active_ohlcv, "iloc")
                    and len(active_ohlcv) >= 3
                ):
                    try:
                        col_h = "high" if "high" in active_ohlcv.columns else "High"
                        local_swing_h = float(active_ohlcv[col_h].iloc[-4:].max()) + dynamic_buffer
                    except Exception as e_swing:
                        logger.debug(f"{tag} Local swing calculation fallback: {e_swing}")
                underlying_spot_sl = round(
                    min(
                        spot + max_allowable_spot_risk,
                        max(local_swing_h, spot + dynamic_spot_sl_floor),
                    ),
                    1,
                )
        if (
            effective_vwap > spot
            and "VWAP_BREAKDOWN" in signals
            and not any(
                s in signals
                for s in ("DISTRIBUTION_TOP", "FAILED_DAY_HIGH_BREAKOUT", "PDH_SUPPLY_REJECTION")
            )
        ):
            vwap_sl_cap = round(
                max(spot + dynamic_spot_sl_floor, effective_vwap + dynamic_buffer), 1
            )
            underlying_spot_sl = min(underlying_spot_sl, vwap_sl_cap)
        htf_target = day_low if (day_low and day_low < spot) else prev_day_low

    fractal_info = refine_index_fractal_entry(
        clean_sym=clean_sym,
        direction=direction,
        spot=spot,
        underlying_spot_sl=underlying_spot_sl,
        htf_target=htf_target,
        df_ltf=active_ohlcv,
        atr_5m=effective_atr_5m,
        dynamic_spot_sl_floor=dynamic_spot_sl_floor,
        opt_ltp=opt_ltp,
        eff_delta=eff_delta,
        opt_gamma=opt_gamma or 0.0,
        logger=logger,
    )
    if fractal_info.get("refined_spot_sl", 0.0) > 0:
        underlying_spot_sl = fractal_info["refined_spot_sl"]

    actual_spot_risk = max(
        1.0, (spot - underlying_spot_sl) if is_bull else (underlying_spot_sl - spot)
    )
    delta_derived_opt_risk = round(actual_spot_risk * eff_delta, 1)

    max_naked_spot_distance = (
        55.0 if clean_sym in (NSE_INDEX_OPTION_ROOTS - {"BANKNIFTY"}) else 125.0
    )
    is_wide_spot_risk = bool(
        actual_spot_risk > max_naked_spot_distance or delta_derived_opt_risk > (opt_ltp * 0.28)
    )

    afternoon_scale = 0.75 if curr_time >= dtime(14, 0) else 1.0
    max_opt_risk = min(
        max(2.0, round(opt_ltp * 0.25, 1)),
        round(max(calc_risk, delta_derived_opt_risk) * afternoon_scale, 1),
    )
    min_opt_risk = min(max_opt_risk, max(3.0, round(opt_ltp * 0.08, 1)))
    eff_opt_risk = (
        max(min_opt_risk, delta_derived_opt_risk)
        if is_wide_spot_risk
        else max(min_opt_risk, min(delta_derived_opt_risk, max_opt_risk))
    )
    cal_final = calibrate_index_option_risk_and_targets(
        clean_sym=clean_sym,
        opt_ltp=opt_ltp,
        sl_premium=round(max(0.5, opt_ltp - eff_opt_risk), 1),
        t0_5_premium=round(opt_ltp + (eff_opt_risk * 1.15), 1),
        t1_premium=round(opt_ltp + (eff_opt_risk * 2.0), 1),
        t2_premium=round(opt_ltp + (eff_opt_risk * 3.5), 1),
        t3_premium=round(opt_ltp + (eff_opt_risk * 5.5), 1),
        opt_delta=eff_delta,
        vix_val=vix_val,
        atr_5m=effective_atr_5m,
        lot_sz=lot_sz,
        exchange=opt_exchange,
        bid=getattr(best_contract, "bid", None),
        ask=getattr(best_contract, "ask", None),
        preserve_raw_risk=True,
    )
    sl_premium = cal_final["sl_premium"]
    calc_risk_out = cal_final["calc_risk"]
    t0_5_premium = cal_final["t0_5_premium"]
    t1_premium = cal_final["t1_premium"]
    t2_premium = cal_final["t2_premium"]
    t3_premium = cal_final["t3_premium"]
    rr_str = cal_final["rr_str"]
    net_rr_str = cal_final["net_rr_str"]
    max_loss_rupees = round(max(0.1, opt_ltp - sl_premium) * lot_sz, 0)
    t1_pct = round(((t1_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else 20.0
    sl_pct = round(((sl_premium - opt_ltp) / max(0.1, opt_ltp)) * 100, 1) if opt_ltp > 0 else -12.0

    ext_atr = float(fractal_info.get("extension_atr") or 0.0)
    is_limit_pullback = bool(
        stage == "IGNITED"
        and not has_prox_cue
        and fractal_info.get("pullback_recommended")
        and (not is_institutional_thrust or ext_atr > 0.65)
        and float(fractal_info.get("limit_opt_entry") or 0.0)
        > (sl_premium + max(3.0, opt_ltp * 0.05))
    )
    effective_entry_type = "MOMENTUM_BREAKOUT" if is_bull else "MOMENTUM_BREAKDOWN"
    effective_trigger_opt = opt_ltp if (opt_ltp and opt_ltp > 0) else strike
    out_stage = stage
    if is_limit_pullback:
        pb_entry = round(float(fractal_info["limit_opt_entry"]), 1)
        pb_risk = max(3.0, round(pb_entry - sl_premium, 1))
        t0_5_premium = round(pb_entry + (pb_risk * 1.15), 1)
        t1_premium = round(pb_entry + (pb_risk * 2.0), 1)
        t2_premium = round(pb_entry + (pb_risk * 3.5), 1)
        t3_premium = round(pb_entry + (pb_risk * 5.5), 1)
        calc_risk_out = pb_risk
        out_stage = "PRIMED"
        effective_entry_type = "LIMIT_ON_PULLBACK"
        effective_trigger_opt = pb_entry
        max_loss_rupees = round(max(0.1, pb_entry - sl_premium) * lot_sz, 0)
        t1_pct = round(((t1_premium - pb_entry) / max(0.1, pb_entry)) * 100, 1)
        sl_pct = round(((sl_premium - pb_entry) / max(0.1, pb_entry)) * 100, 1)

    return {
        "fractal_info": fractal_info,
        "has_qualified_delta": has_qualified_delta,
        "vix_val": vix_val,
        "eff_delta": eff_delta,
        "effective_atr_5m": effective_atr_5m,
        "dynamic_spot_sl_floor": dynamic_spot_sl_floor,
        "dynamic_buffer": dynamic_buffer,
        "underlying_spot_sl": underlying_spot_sl,
        "actual_spot_risk": actual_spot_risk,
        "delta_derived_opt_risk": delta_derived_opt_risk,
        "is_wide_spot_risk": is_wide_spot_risk,
        "sl_premium": sl_premium,
        "calc_risk": calc_risk_out,
        "t0_5_premium": t0_5_premium,
        "t1_premium": t1_premium,
        "t2_premium": t2_premium,
        "t3_premium": t3_premium,
        "rr_str": rr_str,
        "net_rr_str": net_rr_str,
        "max_loss_rupees": max_loss_rupees,
        "t1_pct": t1_pct,
        "sl_pct": sl_pct,
        "stage": out_stage,
        "is_limit_pullback": is_limit_pullback,
        "effective_entry_type": effective_entry_type,
        "effective_trigger_opt": effective_trigger_opt,
    }
