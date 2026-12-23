"""
engine/detectors/index_directional_chain.py — Options chain selection, Greeks/DTE, LTF refinement & open resolution.
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dtime
from typing import Any, Literal, Optional

from config.constants import IST

Direction = Literal["BULLISH", "BEARISH"]
logger = logging.getLogger(__name__)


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
    active_expiries = sorted(
        list(set(str(getattr(c, "expiry", "") or "") for c in chain if getattr(c, "expiry", None)))
    )
    try:
        from engine.position_sizer import get_lot_size

        lot_sz = (
            get_lot_size(underlying, expiry_date=active_expiries[0] if active_expiries else None)
            or 1
        )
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
