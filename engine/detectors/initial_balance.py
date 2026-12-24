# -*- coding: utf-8 -*-
"""
engine/detectors/initial_balance.py
───────────────────────────────────
Dalton Market Profile Initial Balance (IB) & Swing Failure Pattern (SFP) Detector.

Scans liquid indices and Tier-1 F&O leaders for:
  1. Swing Failure Patterns (SFP / 2B Reversals):
     - Spot sweeps above IB High (<= +0.45%) but fails to accept, closing back inside IB.
       Generates high-expectancy Bearish fade back to IB Midpoint and IB Low.
     - Spot sweeps below IB Low (<= -0.45%) but fails to accept, closing back inside IB.
       Generates high-expectancy Bullish fade back to IB Midpoint and IB High.
  2. Trend Day Breakout Expansion:
     - When Initial Balance is narrow (< 0.65x 14-ATR baseline), range expansion outside IB
       confirms institutional trend one-time framing.

Strictly adheres to all 38 institutional invariants (deterministic alert IDs, pure provenance,
actionable blueprints, no-chase boundaries, fail-closed safety).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any, Optional

import pandas as pd

from engine.alert_identity import canonical_alert_symbol, generate_alert_id, get_session_phase_slot
from engine.alert_model import AutoAlert
from engine.alert_expiry import classify_expiry_type
from engine.daily_levels import calculate_initial_balance
from market.instruments import format_strike
from market.ohlcv_utils import ensure_tz_naive_index, isolate_session_bars

from config.constants import FNO_INDEX_ROOTS, IST_ZONE as IST

logger = logging.getLogger("chanakya.detectors.initial_balance")

_INDEX_SYMBOLS = FNO_INDEX_ROOTS


def _resolve_extended_ib_targets(
    spot: float,
    ib_data: Any,
    *,
    is_bull: bool,
    target_1: float,
    target_2: float,
    risk_pts: float = 0.0,
    min_rr: float = 1.35,
) -> Optional[tuple[float, float]]:
    """Advance IB extension targets monotonically ahead of *spot* (meeting min_rr when risk_pts > 0), or return None if over-extended."""

    def _meets_rr(cand_t1: float) -> bool:
        if (is_bull and cand_t1 <= spot) or ((not is_bull) and cand_t1 >= spot):
            return False
        if risk_pts <= 0:
            return True
        reward = (cand_t1 - spot) if is_bull else (spot - cand_t1)
        return (reward / risk_pts) >= min_rr

    if _meets_rr(target_1):
        return target_1, target_2

    ib_range = float(getattr(ib_data, "ib_range_pts", 0.0) or 0.0)
    is_trend = getattr(ib_data, "day_archetype", "") == "TREND_DAY"
    if ib_range <= 0.0:
        return None

    anchor = float(ib_data.ib_high if is_bull else ib_data.ib_low)
    sign = 1.0 if is_bull else -1.0
    max_mult = 2.00 if is_trend else 1.00
    for mult in (1.00, 1.50, 2.00):
        if mult > max_mult:
            break
        cand_t1 = round(anchor + sign * mult * ib_range, 2)
        if _meets_rr(cand_t1):
            cand_t2 = round(anchor + sign * (mult + 0.50) * ib_range, 2)
            return cand_t1, cand_t2

    # If spot is ahead of target_1 (still monotonic) or IB extensions sit inside < min_rr of IB midpoint SL,
    # project structural R-multiple targets only if price has not already cleared max extension.
    max_cap_px = round(anchor + sign * max_mult * ib_range, 2)
    already_past_max = (is_bull and spot >= max_cap_px) or ((not is_bull) and spot <= max_cap_px)
    if already_past_max or risk_pts <= 0:
        return None
    proj_t1 = round(spot + sign * max(ib_range * 0.50, risk_pts * 1.50), 2)
    proj_t2 = round(spot + sign * max(ib_range * 1.00, risk_pts * 2.50), 2)
    return proj_t1, proj_t2


def _compute_amt_value_context(
    df_5m: pd.DataFrame,
    spot: float,
    *,
    ref_dt: datetime,
    prior_vah: Optional[float] = None,
    prior_val: Optional[float] = None,
    df_daily: Optional[pd.DataFrame] = None,
) -> dict[str, Any]:
    """Compute developing POC migration, Value Area relationship, and Virgin POC proximity."""
    from analysis.auction_market_profile import evaluate_value_area_relationship
    from analysis.volume_profile import compute_developing_poc_migration, compute_volume_profile
    from analysis.vpoc_speedway import find_virgin_pocs

    ctx: dict[str, Any] = {
        "poc_migration": None,
        "developing_poc": None,
        "developing_vah": None,
        "developing_val": None,
        "value_area_relationship": None,
        "nearest_virgin_poc": None,
        "virgin_poc_distance_pct": None,
        "virgin_poc_source": None,
    }
    today_df = isolate_session_bars(
        df_5m, ref_dt=ref_dt, fallback_to_latest_date=True, fallback_to_input=True
    )
    if today_df is not None and len(today_df) >= 4:
        try:
            mig = compute_developing_poc_migration(today_df)
            ctx["poc_migration"] = mig.get("poc_migration")
            ctx["developing_poc"] = mig.get("developing_poc")
            ctx["developing_vah"] = mig.get("developing_vah")
            ctx["developing_val"] = mig.get("developing_val")
        except Exception as exc:
            logger.debug(f"[InitialBalance] POC migration skipped: {exc}")

    # Resolve prior session VA either from caller or prior date slice inside multi-day df_5m
    p_vah = float(prior_vah or 0.0)
    p_val = float(prior_val or 0.0)
    if (p_vah <= 0 or p_val <= 0) and isinstance(df_5m.index, pd.DatetimeIndex):
        norm_5m = ensure_tz_naive_index(df_5m, tz_convert="Asia/Kolkata")
        unique_dates = sorted({d.date() for d in norm_5m.index})
        if len(unique_dates) >= 2:
            prev_df = norm_5m[norm_5m.index.date == unique_dates[-2]]
            if len(prev_df) >= 4:
                try:
                    _, p_vah_calc, p_val_calc, _ = compute_volume_profile(prev_df)
                    p_vah = float(p_vah_calc or 0.0)
                    p_val = float(p_val_calc or 0.0)
                except Exception as exc:
                    logger.debug(f"[InitialBalance] Prior VA derivation skipped: {exc}")

    t_vah = float(ctx.get("developing_vah") or 0.0)
    t_val = float(ctx.get("developing_val") or 0.0)
    if t_vah > t_val > 0 and p_vah > p_val > 0:
        ctx["value_area_relationship"] = evaluate_value_area_relationship(
            t_vah, t_val, p_vah, p_val
        )

    # Virgin POC proximity (using intraday modal POC when multi-day df_5m is supplied)
    daily_for_vpoc = df_daily
    if daily_for_vpoc is None and isinstance(df_5m.index, pd.DatetimeIndex):
        norm_5m = ensure_tz_naive_index(df_5m, tz_convert="Asia/Kolkata")
        cols = {str(c).lower(): c for c in norm_5m.columns}
        if {"high", "low", "close"}.issubset(cols):
            agg: dict[str, tuple[str, str]] = {
                "high": (cols["high"], "max"),
                "low": (cols["low"], "min"),
                "close": (cols["close"], "last"),
            }
            if "volume" in cols:
                agg["volume"] = (cols["volume"], "sum")
            daily_syn = norm_5m.groupby(norm_5m.index.normalize()).agg(**agg)
            if "volume" not in daily_syn.columns:
                daily_syn["volume"] = 1.0
            if len(daily_syn) >= 3:
                daily_for_vpoc = daily_syn

    if daily_for_vpoc is not None and len(daily_for_vpoc) >= 3:
        try:
            vpocs = find_virgin_pocs(daily_for_vpoc, current_ltp=spot, intraday_df=df_5m)
            if vpocs:
                nearest = vpocs[0]
                ctx["nearest_virgin_poc"] = float(nearest["price"])
                ctx["virgin_poc_distance_pct"] = float(nearest["distance_pct"])
                ctx["virgin_poc_source"] = str(nearest.get("poc_source") or "DAILY_PROXY")
        except Exception as exc:
            logger.debug(f"[InitialBalance] VPOC proximity lookup skipped: {exc}")
    return ctx


_S2_PM_PB_INDICES = FNO_INDEX_ROOTS - frozenset({"MIDCPNIFTY", "BANKEX"})


def _is_test_env() -> bool:
    return (
        (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
        or ("PYTEST_CURRENT_TEST" in os.environ)
    )


def _evaluate_s2_pm_pullback_credit(
    *,
    clean_sym: str,
    spot: float,
    df_5m: pd.DataFrame,
    ib_data: Any,
    chain: Optional[list[Any]],
    df_daily: Optional[pd.DataFrame],
    now_dt: datetime,
    ignore_time_gate: bool,
    slot: str,
) -> Optional[AutoAlert]:
    """
    Verified Blind-OOS / All-Cohort Sleeve S2 (`S2_PM_PB_CR`):
      - Liquid large-cap index (`NIFTY`, `BANKNIFTY`, `FINNIFTY`, `SENSEX`; excludes `MIDCPNIFTY`).
      - Window `11:45–14:15 IST`, strictly `DTE in {0, 2, 3, 4}` (excludes `DTE=1` & zero-theta `DTE=5`).
      - `VRP > 0` (`IV_ATM > RV20`).
      - Pullback bar touching 5m EMA20 aligned with VWAP & outside 60m Initial Balance ->
        `BULL_PUT_SPREAD` / `BEAR_CALL_SPREAD` (`0.22d` short / `0.08d` wing, `min credit/width >= 0.16`,
        `60%` TP / `0.90x` SL).
    """
    if clean_sym not in _S2_PM_PB_INDICES:
        return None
    curr_t = now_dt.time()
    if not ignore_time_gate and not (
        datetime.strptime("11:45", "%H:%M").time()
        <= curr_t
        <= datetime.strptime("14:15", "%H:%M").time()
    ):
        return None

    from engine.gg4_trace import record_gg4_decision_trace
    from market.calendar import get_trading_dte

    exch_cal = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
    dte_val: Optional[int] = None
    vrp_trace: Optional[float] = None

    def _trace_s2(reason: str, *, direction_hint: str = "NEUTRAL") -> None:
        record_gg4_decision_trace(
            sleeve="S2_PM_PB_CR",
            underlying=clean_sym,
            dte_trading=dte_val,
            vrp=vrp_trace,
            skip_reason=reason,
            direction=direction_hint,
            spot=spot,
            now_dt=now_dt,
        )

    if ib_data is None or getattr(ib_data, "ib_range_pts", 0.0) <= 0:
        _trace_s2("IB_UNAVAILABLE")
        return None

    df_today = isolate_session_bars(
        df_5m,
        ref_dt=now_dt,
        tz_convert="Asia/Kolkata",
        fallback_to_input=False,
    )
    if df_today is None or len(df_today) < 13:
        _trace_s2("INSUFFICIENT_5M_BARS")
        return None

    # Resolve trading DTE cleanly via market.calendar and enforce strictly DTE in {0, 2, 3, 4}
    from engine.detection_context import coerce_chain_records

    chain_list = coerce_chain_records(chain)
    if chain is not None and not chain_list:
        _trace_s2("EMPTY_OPTION_CHAIN")
        return None
    exp_date_str: Optional[str] = None
    ivs: list[float] = []
    if chain_list:
        for c in chain_list:
            c_iv = c.get("iv") if isinstance(c, dict) else getattr(c, "iv", None)
            if c_iv is not None and float(c_iv) > 0:
                raw_iv = float(c_iv)
                ivs.append(raw_iv * 100.0 if raw_iv < 1.5 else raw_iv)
        exp0 = (
            chain_list[0].get("expiry")
            if isinstance(chain_list[0], dict)
            else getattr(chain_list[0], "expiry", None)
        )
        if exp0:
            from engine.alert_expiry import _parse_expiry_date

            ed = _parse_expiry_date(exp0)
            if ed is not None:
                dte_val = get_trading_dte(now_dt.date(), ed, exchange=exch_cal)
                exp_date_str = ed.isoformat()
    if dte_val is None:
        try:
            from market.calendar import get_nearest_weekly_expiry

            ed = get_nearest_weekly_expiry(
                clean_sym, ref_date=now_dt.date(), ref_time=now_dt.time()
            )
            if ed is not None:
                dte_val = get_trading_dte(now_dt.date(), ed, exchange=exch_cal)
                exp_date_str = ed.isoformat()
        except Exception as exc_dte:
            logger.debug("[InitialBalance] S2 DTE lookup skipped for %s: %s", clean_sym, exc_dte)
            dte_val = None
    if dte_val not in (0, 2, 3, 4):
        if dte_val is None or dte_val <= 5:
            _trace_s2(f"TRADING_DTE_EXCLUDED:{dte_val}")
        return None

    # Strictly causal VRP > 0 check using prior daily bars vs ATM IV / VIX
    from alpha.vrp import extract_atm_iv

    eff_iv: Optional[float] = extract_atm_iv(chain_list, spot, expiry_date=exp_date_str)
    if eff_iv is None and ivs:
        eff_iv = float(sorted(ivs)[len(ivs) // 2])
    if eff_iv is None:
        try:
            from market.indices import get_vix

            v = get_vix()
            if v is not None and float(v) > 0:
                eff_iv = float(v)
        except Exception as exc_vix:
            logger.debug("[InitialBalance] S2 VIX fallback skipped for %s: %s", clean_sym, exc_vix)
            eff_iv = None
    rv20: Optional[float] = None
    if df_daily is not None and len(df_daily) >= 22:
        try:
            from alpha.vrp import compute_realized_vol_20d
            from market.ohlcv_utils import ensure_tz_naive_index

            daily_clean = ensure_tz_naive_index(df_daily, tz_convert="Asia/Kolkata")
            df_prior = daily_clean.loc[pd.to_datetime(daily_clean.index).date < now_dt.date()]
            if len(df_prior) >= 21:
                rv20 = compute_realized_vol_20d(df_prior)
        except Exception as exc_rv:
            logger.debug("[InitialBalance] S2 RV20 calc skipped for %s: %s", clean_sym, exc_rv)
            rv20 = None
    if eff_iv is not None and rv20 is not None:
        vrp_trace = round(eff_iv - float(rv20), 4)
    if eff_iv is None or rv20 is None or eff_iv <= float(rv20):
        from alpha.vrp import recommend_vrp_vehicle

        vrp_adv = recommend_vrp_vehicle(
            vrp_trace,
            is_monthly_only=(clean_sym not in ("NIFTY", "SENSEX")),
        )
        debit_twin_tag = (
            "|SHADOW_TWIN:S2_PM_PB_DR" if vrp_adv.get("bias") == "DEBIT_OR_CONVEX_FAVORED" else ""
        )
        _trace_s2(
            f"VRP_NON_POSITIVE:{vrp_trace:.2f}{debit_twin_tag}"
            if vrp_trace is not None
            else f"VRP_UNAVAILABLE:iv={eff_iv},rv20={rv20}"
        )
        if vrp_adv.get("bias") == "DEBIT_OR_CONVEX_FAVORED" and exp_date_str:
            from engine.detectors.s2_debit_twin import evaluate_s2_pm_pb_dr_shadow

            return evaluate_s2_pm_pb_dr_shadow(
                clean_sym=clean_sym,
                spot=spot,
                df_today=df_today,
                ib_data=ib_data,
                chain_list=chain_list,
                eff_iv=eff_iv,
                rv20=rv20,
                dte_val=int(dte_val),
                exp_date_str=exp_date_str,
                now_dt=now_dt,
                slot=slot,
            )
        return None

    col_o = "open" if "open" in df_today.columns else "Open"
    col_h = "high" if "high" in df_today.columns else "High"
    col_l = "low" if "low" in df_today.columns else "Low"
    col_c = "close" if "close" in df_today.columns else "Close"
    col_v = (
        "volume"
        if "volume" in df_today.columns
        else ("Volume" if "Volume" in df_today.columns else None)
    )

    closes = df_today[col_c].astype(float).to_numpy()
    opens = df_today[col_o].astype(float).to_numpy()
    highs = df_today[col_h].astype(float).to_numpy()
    lows = df_today[col_l].astype(float).to_numpy()
    if len(closes) < 6:
        _trace_s2("INSUFFICIENT_5M_BARS")
        return None
    vols = (
        df_today[col_v].astype(float).clip(lower=1.0).to_numpy() if col_v else [1.0] * len(closes)
    )
    from engine.feature_store import ema_values

    ema20 = ema_values(closes, span=20)
    ema_cur = float(ema20[-1])
    ema_prev3 = float(ema20[-4] if len(ema20) >= 4 else ema20[0])

    import numpy as np

    tp_np = (highs + lows + closes) / 3.0
    v_np = np.asarray(vols, dtype=float)
    vwap_cur = float(np.sum(tp_np * v_np) / max(1.0, float(np.sum(v_np))))
    o_cur, h_cur, l_cur, c_cur = (
        float(opens[-1]),
        float(highs[-1]),
        float(lows[-1]),
        float(spot or closes[-1]),
    )

    is_bull = bool(
        c_cur > ema_cur > vwap_cur
        and c_cur > float(ib_data.ib_high)
        and l_cur <= ema_cur
        and c_cur > o_cur
        and ema_cur > ema_prev3
    )
    is_bear = bool(
        c_cur < ema_cur < vwap_cur
        and c_cur < float(ib_data.ib_low)
        and h_cur >= ema_cur
        and c_cur < o_cur
        and ema_cur < ema_prev3
    )
    if not is_bull and not is_bear:
        _trace_s2("NO_EMA20_PULLBACK_OUTSIDE_IB")
        return None

    direction = "BULLISH" if is_bull else "BEARISH"
    opt_type = "PE" if is_bull else "CE"
    strat_name = "BULL_PUT_SPREAD" if is_bull else "BEAR_CALL_SPREAD"

    from engine.position_sizer import get_lot_size
    from engine.defined_risk_spreads import (
        build_defined_risk_spread,
        schedule_wing_ws_subscriptions,
        verify_spread_l2_quotes,
    )

    lot_sz = max(1, int(get_lot_size(clean_sym, expiry_date=exp_date_str) or 1))
    num_lots = 3
    spread = None
    credit_tot = 0.0
    credit_per_unit = 0.0
    last_fail_reason = "SPREAD_NOT_CREDIT"
    for cand_wd in (0.08, 0.10, 0.12):
        cand_spread = build_defined_risk_spread(
            underlying=clean_sym,
            spot_price=c_cur,
            strategy=strat_name,
            iv=max(0.10, min(0.45, eff_iv / 100.0)),
            dte=int(dte_val),
            lot_size=lot_sz,
            num_lots=num_lots,
            expiry_date=exp_date_str,
            short_delta=0.22,
            wing_delta=cand_wd,
            chain_contracts=chain_list if chain_list else None,
        )
        if len(cand_spread.legs) < 2 or cand_spread.net_debit_or_credit >= 0:
            last_fail_reason = "SPREAD_NOT_CREDIT"
            continue
        if cand_spread.pricing_provenance != "LIVE_CHAIN" or cand_spread.quoted_legs_count < 2:
            last_fail_reason = f"SPREAD_NOT_LIVE_CHAIN:{cand_spread.pricing_provenance}"
            continue
        quotes_clean, l2_reason = verify_spread_l2_quotes(
            cand_spread, chain_list, legs_filter="ALL"
        )
        if not quotes_clean:
            last_fail_reason = f"L2_QUOTES_UNCLEAN:{l2_reason}"
            continue
        cand_qty = max(1, lot_sz * num_lots)
        cand_ctot = abs(float(cand_spread.net_debit_or_credit))
        cand_cpu = cand_ctot / cand_qty
        cand_width = abs(float(cand_spread.legs[0].strike) - float(cand_spread.legs[1].strike))
        min_ratio = (
            0.12 if (int(dte_val) == 0 and cand_width <= max(100.0, c_cur * 0.002)) else 0.16
        )
        if (
            cand_cpu < 7.0
            or cand_width <= cand_cpu + 10.0
            or (cand_cpu / max(1.0, cand_width)) < min_ratio
        ):
            last_fail_reason = "CREDIT_OR_WIDTH_BELOW_MIN"
            continue
        spread = cand_spread
        credit_tot = cand_ctot
        credit_per_unit = cand_cpu
        break

    if spread is None:
        _trace_s2(last_fail_reason, direction_hint=direction)
        return None
    schedule_wing_ws_subscriptions(spread)
    eff_qty = max(1, lot_sz * num_lots)

    from config.quant_policy import S2_SL_CREDIT_MULT

    sl_credit_mult = S2_SL_CREDIT_MULT
    tp_credit_frac = 0.60
    sl_prem = round(credit_per_unit * (1.0 + sl_credit_mult), 2)
    tp_prem = round(credit_per_unit * (1.0 - tp_credit_frac), 2)
    spot_sl = (
        round(min(vwap_cur, ema_cur * 0.997, c_cur * 0.996), 2)
        if is_bull
        else round(max(vwap_cur, ema_cur * 1.003, c_cur * 1.004), 2)
    )
    spot_t1 = round(
        c_cur + (abs(c_cur - float(ib_data.ib_midpoint)) * (1.5 if is_bull else -1.5)), 2
    )
    no_chase_spot = round(c_cur + (abs(c_cur - ema_cur) * (0.35 if is_bull else -0.35)), 2)
    short_leg = next((l for l in spread.legs if l.side == "SELL"), spread.legs[0])

    spread_dict = spread.to_dict()
    spread_dict["tp_credit_frac"] = tp_credit_frac
    spread_dict["sl_credit_mult"] = sl_credit_mult
    spread_dict["golden_goose_sleeve"] = "S2_PM_PB_CR"

    vrp_val = round(eff_iv - float(rv20), 2)
    headline = (
        f"🛡 [S2 PM PULLBACK CREDIT] {clean_sym} {strat_name} @ {short_leg.strike:.0f} {opt_type} "
        f"(Credit ₹{credit_tot:,.0f})"
    )
    summary = (
        f"Verified S2_PM_PB_CR ({num_lots}L, DTE={dte_val}, VRP=+{vrp_val:.1f}pts): Spot holding "
        f"{'above' if is_bull else 'below'} 5m EMA20 (₹{ema_cur:,.1f}) & VWAP (₹{vwap_cur:,.1f}) after IB breakout. "
        f"Collects ₹{credit_per_unit:.1f}/unit; TP 60% credit / SL {sl_credit_mult:.2f}x credit."
    )
    is_test_env = _is_test_env()
    alert = AutoAlert(
        alert_id=generate_alert_id(
            clean_sym,
            "INITIAL_BALANCE_BREAKOUT",
            variant=f"pm_pb_cr_{direction.lower()[:4]}_{slot}",
        ),
        alert_type="INITIAL_BALANCE_BREAKOUT",
        stage="IGNITED",
        symbol=clean_sym,
        exchange="BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO",
        direction=direction,
        derivative_type="SPREAD",
        preferred_vehicle="DEFINED_RISK_SPREAD",
        headline=headline,
        summary=summary,
        ltp=c_cur,
        trigger_level=c_cur,
        target_level=spot_t1,
        stop_loss=spot_sl,
        no_chase_boundary=no_chase_spot,
        strike=float(short_leg.strike),
        option_type=opt_type,
        contract_symbol=short_leg.symbol,
        expiry_date=exp_date_str,
        expiry_type=classify_expiry_type(exp_date_str, clean_sym) if exp_date_str else "WEEKLY",
        segment="FNO_INDEX",
        lot_size=eff_qty,
        option_premium=round(credit_per_unit, 2),
        underlying_spot=c_cur,
        confidence=85,
        created_at=now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=not is_test_env,
        environment="TEST" if is_test_env else "LIVE",
        actionable_plan={
            "action": f"EXECUTE_{strat_name}",
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "strategy": strat_name,
            "golden_goose_sleeve": "S2_PM_PB_CR",
            "hedged_spread": spread_dict,
            "entry_price": round(credit_per_unit, 2),
            "stop_loss": sl_prem,
            "target_1": tp_prem,
            "tp_credit_frac": tp_credit_frac,
            "sl_credit_mult": sl_credit_mult,
            "spot_stop_loss": spot_sl,
            "spot_target_1": spot_t1,
            "no_chase_boundary": no_chase_spot,
            "risk_reward": f"1:{spread.risk_reward_ratio:.2f}",
        },
        metrics={
            "strategy": strat_name,
            "golden_goose_sleeve": "S2_PM_PB_CR",
            "calibration_tier": "GOLDEN_GOOSE_VERIFIED",
            "conviction_tier": "APEX_CONFLUENCE",
            "dte": int(dte_val),
            "iv_atm": round(eff_iv, 2),
            "rv20": round(float(rv20), 2),
            "vrp": vrp_val,
            "ema20": round(ema_cur, 2),
            "vwap": round(vwap_cur, 2),
            "ib_high": ib_data.ib_high,
            "ib_low": ib_data.ib_low,
            "ib_range_pct": ib_data.ib_range_pct,
            "net_credit": round(credit_tot, 2),
            "tp_credit_frac": tp_credit_frac,
            "sl_credit_mult": sl_credit_mult,
            "lot_size": eff_qty,
            "hedged_spread": spread_dict,
        },
    )
    alert.hedged_spread = spread_dict
    return alert


def detect_initial_balance_setups(
    symbol: str,
    spot: float,
    df_5m: Optional[pd.DataFrame] = None,
    chain: Optional[list[Any]] = None,
    atr_14: Optional[float] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
    prior_vah: Optional[float] = None,
    prior_val: Optional[float] = None,
    df_daily: Optional[pd.DataFrame] = None,
) -> list[AutoAlert]:
    """
    Scans for Market Profile Initial Balance setups:
      - SFP Reversals (highest R:R mean-reversion fades)
      - Confirmed Trend Day Expansions

    Returns AutoAlert objects ready for ingestion into AutoAlertEngine.
    """
    clean_sym = canonical_alert_symbol(symbol)
    if spot <= 0 or df_5m is None or len(df_5m) < 6:
        return []

    now_dt = ref_time or datetime.now(IST)
    if hasattr(now_dt, "tzinfo") and now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)

    is_test_env = _is_test_env() or ignore_time_gate

    # Time gate: IB completes at 10:15 IST
    if not is_test_env and now_dt.time() < datetime.strptime("10:15", "%H:%M").time():
        return []

    ib_data = calculate_initial_balance(
        df_5m=df_5m,
        session_date=str(now_dt.date()),
        atr_14=atr_14,
        current_spot=spot,
    )

    if ib_data.extension_status == "UNAVAILABLE":
        return []

    # Market Dynamics Governor: Dynamic Regime & Strategy Vehicle Alignment
    calib = None
    try:
        from engine.market_dynamics_governor import get_market_dynamics_governor

        calib = get_market_dynamics_governor().get_calibration(
            clean_sym,
            strategy="INITIAL_BALANCE",
            as_of_time=now_dt,
        )
    except Exception as e_gov:
        logger.debug(f"[InitialBalance] Governor calibration query suppressed: {e_gov}")

    alerts: list[AutoAlert] = []
    slot = get_session_phase_slot(now_dt)

    # Verified PM Pullback Credit Vertical (`S2_PM_PB_CR`, 11:45–14:15 IST, DTE in {0,2,3,4}, VRP > 0)
    s2_alert = _evaluate_s2_pm_pullback_credit(
        clean_sym=clean_sym,
        spot=spot,
        df_5m=df_5m,
        ib_data=ib_data,
        chain=chain,
        df_daily=df_daily,
        now_dt=now_dt,
        ignore_time_gate=ignore_time_gate,
        slot=slot,
    )
    if s2_alert is not None:
        alerts.append(s2_alert)

    # ── 1. Swing Failure Pattern (SFP) Reversals ───────────────────────
    if ib_data.extension_status == "IBH_SWING_FAILURE":
        # Bearish SFP Fade: Target 1 at IB Midpoint, Target 2 at IB Low
        direction = "BEARISH"
        opt_type = "PE"
        invalidation_sl = round(
            max(ib_data.ib_high * 1.0025, spot + 0.5 * (ib_data.ib_high - spot)), 2
        )
        risk_pts = max(1.0, invalidation_sl - spot)
        target_1 = ib_data.ib_midpoint
        target_2 = ib_data.ib_low
        reward_pts = max(1.0, spot - target_1)
        rr_ratio = round(reward_pts / risk_pts, 2)
        no_chase = round(spot - (reward_pts * 0.20), 2)

        headline = f"🔴 MARKET PROFILE SFP: {clean_sym} Fakeout above IB High (₹{ib_data.ib_high:,.1f}) → Fade to POC"
        summary = (
            f"Dalton Market Profile Bearish SFP on {clean_sym}: Spot swept above IB High ₹{ib_data.ib_high:,.1f} "
            f"but failed to accept, rejecting back into balance. Archetype: {ib_data.day_archetype}. "
            f"Fade Short @ ₹{spot:,.1f} | SL: ₹{invalidation_sl:,.1f} | T1 (Midpoint): ₹{target_1:,.1f} | T2 (IB Low): ₹{target_2:,.1f} (R:R 1:{rr_ratio:.1f})."
        )
        variant = f"sfp_bear_{slot}"

    elif ib_data.extension_status == "IBL_SWING_FAILURE":
        # Bullish SFP Fade: Target 1 at IB Midpoint, Target 2 at IB High
        direction = "BULLISH"
        opt_type = "CE"
        invalidation_sl = round(
            min(ib_data.ib_low * 0.9975, spot - 0.5 * (spot - ib_data.ib_low)), 2
        )
        risk_pts = max(1.0, spot - invalidation_sl)
        target_1 = ib_data.ib_midpoint
        target_2 = ib_data.ib_high
        reward_pts = max(1.0, target_1 - spot)
        rr_ratio = round(reward_pts / risk_pts, 2)
        no_chase = round(spot + (reward_pts * 0.20), 2)

        headline = f"🟢 MARKET PROFILE SFP: {clean_sym} Bear Trap below IB Low (₹{ib_data.ib_low:,.1f}) → Fade to POC"
        summary = (
            f"Dalton Market Profile Bullish SFP on {clean_sym}: Spot swept below IB Low ₹{ib_data.ib_low:,.1f} "
            f"but failed to accept, bouncing back into balance. Archetype: {ib_data.day_archetype}. "
            f"Fade Long @ ₹{spot:,.1f} | SL: ₹{invalidation_sl:,.1f} | T1 (Midpoint): ₹{target_1:,.1f} | T2 (IB High): ₹{target_2:,.1f} (R:R 1:{rr_ratio:.1f})."
        )
        variant = f"sfp_bull_{slot}"

    # ── 2. Inside Balance Boundary Reversals (Normal / Variation Days) ──
    elif ib_data.extension_status == "INSIDE_IB":
        # On a confirmed TREND_DAY, fading the boundary inside IB is strictly prohibited
        if ib_data.day_archetype == "TREND_DAY":
            logger.debug(
                f"[InitialBalance] Boundary fades vetoed on {clean_sym} due to TREND_DAY archetype"
            )
            return alerts

        col_c = "close" if "close" in df_5m.columns else "Close"
        col_h = "high" if "high" in df_5m.columns else "High"
        col_l = "low" if "low" in df_5m.columns else "Low"
        col_v = (
            "volume"
            if "volume" in df_5m.columns
            else ("Volume" if "Volume" in df_5m.columns else None)
        )

        if col_v and df_5m[col_v].sum() > 0:
            typical = (df_5m[col_h] + df_5m[col_l] + df_5m[col_c]) / 3.0
            intraday_vwap = float((typical * df_5m[col_v]).sum() / max(1.0, df_5m[col_v].sum()))
        else:
            intraday_vwap = float(df_5m[col_c].mean())

        # Negative / Positive momentum checks across recent 3 bars
        is_falling = False
        is_rising = False
        if len(df_5m) >= 3:
            is_falling = bool(df_5m[col_c].iloc[-1] < df_5m[col_c].iloc[-2] < df_5m[col_c].iloc[-3])
            is_rising = bool(df_5m[col_c].iloc[-1] > df_5m[col_c].iloc[-2] > df_5m[col_c].iloc[-3])

        # Responsive activity at range boundaries: fade extremes towards POC equilibrium
        boundary_zone = max(1.0, ib_data.ib_range_pts * 0.15)
        near_ib_high = spot >= (ib_data.ib_high - boundary_zone)
        near_ib_low = spot <= (ib_data.ib_low + boundary_zone)

        if near_ib_high:
            # Trend alignment guard: if price is surging above VWAP or breaking above IB High,
            # do not fade into runaway buying; let it break out instead
            if spot > intraday_vwap and (is_rising or spot >= ib_data.ib_high):
                logger.debug(
                    f"[InitialBalance] Counter-trend fade high suppressed on {clean_sym}: surging above VWAP"
                )
                return alerts

            direction = "BEARISH"
            opt_type = "PE"
            invalidation_sl = round(
                max(
                    ib_data.ib_high * 1.0025, spot + 0.35 * (ib_data.ib_high - ib_data.ib_midpoint)
                ),
                2,
            )
            risk_pts = max(1.0, invalidation_sl - spot)
            target_1 = ib_data.ib_midpoint
            target_2 = ib_data.ib_low
            reward_pts = max(1.0, spot - target_1)
            rr_ratio = round(reward_pts / risk_pts, 2)
            no_chase = round(spot - (reward_pts * 0.20), 2)

            headline = f"🔴 MARKET PROFILE FADE: {clean_sym} Testing IB High Resistance (₹{ib_data.ib_high:,.1f}) → Fade to POC"
            summary = (
                f"Dalton Market Profile Range Fade on {clean_sym}: Price testing Initial Balance upper boundary "
                f"(₹{ib_data.ib_high:,.1f}) in {ib_data.day_archetype}. Responsive sellers favored. "
                f"Fade Short @ ₹{spot:,.1f} | SL: ₹{invalidation_sl:,.1f} | T1 (Midpoint): ₹{target_1:,.1f} | T2 (IB Low): ₹{target_2:,.1f} (R:R 1:{rr_ratio:.1f})."
            )
            variant = f"ib_fade_high_{slot}"

        elif near_ib_low:
            # Trend alignment guard: if price is dumping below VWAP or breaking below IB Low,
            # responsive buying is trapped. Do NOT catch falling knife with Call bounce.
            if spot < intraday_vwap and (is_falling or spot <= ib_data.ib_low):
                # If spot has reached or slipped below IB low under VWAP liquidation,
                # convert to IB Range Breakdown (PE)
                if spot <= ib_data.ib_low:
                    direction = "BEARISH"
                    opt_type = "PE"
                    invalidation_sl = round(ib_data.ib_midpoint, 2)
                    risk_pts = max(1.0, invalidation_sl - spot)
                    target_1 = round(ib_data.ib_low - (0.50 * ib_data.ib_range_pts), 2)
                    target_2 = round(ib_data.ib_low - (1.00 * ib_data.ib_range_pts), 2)
                    adv_bear = _resolve_extended_ib_targets(
                        spot,
                        ib_data,
                        is_bull=False,
                        target_1=target_1,
                        target_2=target_2,
                        risk_pts=risk_pts,
                    )
                    if adv_bear is None:
                        logger.debug(
                            f"[InitialBalance] {clean_sym} bearish IB breakdown already extended past targets ({spot:.2f} <= {target_1:.2f}); skipping."
                        )
                        return alerts
                    target_1, target_2 = adv_bear
                    reward_pts = spot - target_1
                    rr_ratio = round(reward_pts / risk_pts, 2)
                    no_chase = round(spot - (risk_pts * 0.35), 2)
                    headline = f"⚡ INITIAL BALANCE BREAKDOWN PRESSURE: {clean_sym} Pressing IB Low (₹{ib_data.ib_low:,.1f}) Below VWAP"
                    summary = (
                        f"Dalton Profile Breakdown Pressure on {clean_sym}: Spot (₹{spot:,.1f}) pressing IB Low (₹{ib_data.ib_low:,.1f}) "
                        f"below VWAP (₹{intraday_vwap:,.1f}). Responsive buyers failed; liquidation cascade active. "
                        f"Short @ ₹{spot:,.1f} | SL: ₹{invalidation_sl:,.1f} | T1 (1.5x IB): ₹{target_1:,.1f} | T2 (2.0x IB): ₹{target_2:,.1f}."
                    )
                    variant = f"trend_bear_{slot}"
                else:
                    logger.debug(
                        f"[InitialBalance] Counter-trend bounce suppressed on {clean_sym}: dumping below VWAP"
                    )
                    return alerts
            else:
                direction = "BULLISH"
                opt_type = "CE"
                invalidation_sl = round(
                    min(
                        ib_data.ib_low * 0.9975,
                        spot - 0.35 * (ib_data.ib_midpoint - ib_data.ib_low),
                    ),
                    2,
                )
                risk_pts = max(1.0, spot - invalidation_sl)
                target_1 = ib_data.ib_midpoint
                target_2 = ib_data.ib_high
                reward_pts = max(1.0, target_1 - spot)
                rr_ratio = round(reward_pts / risk_pts, 2)
                no_chase = round(spot + (reward_pts * 0.20), 2)

                headline = f"🟢 MARKET PROFILE BOUNCE: {clean_sym} Testing IB Low Support (₹{ib_data.ib_low:,.1f}) → Bounce to POC"
                summary = (
                    f"Dalton Market Profile Range Bounce on {clean_sym}: Price testing Initial Balance lower boundary "
                    f"(₹{ib_data.ib_low:,.1f}) in {ib_data.day_archetype}. Responsive buyers favored. "
                    f"Bounce Long @ ₹{spot:,.1f} | SL: ₹{invalidation_sl:,.1f} | T1 (Midpoint): ₹{target_1:,.1f} | T2 (IB High): ₹{target_2:,.1f} (R:R 1:{rr_ratio:.1f})."
                )
                variant = f"ib_bounce_low_{slot}"
        else:
            # Interior balance chop: no statistical location edge in the center of the range
            return alerts

    # ── 3. Confirmed Directional Range Expansion ──────────────────────
    elif ib_data.extension_status in (
        "IBH_EXPANSION",
        "IBL_EXPANSION",
    ) and ib_data.day_archetype in ("TREND_DAY", "NORMAL_VARIATION_DAY"):
        if not is_test_env and calib is not None and not calib.is_breakout_allowed:
            logger.debug(
                f"[InitialBalance] Range expansion on {clean_sym} vetoed by Governor: {calib.rationale}"
            )
            return alerts

        if ib_data.extension_status == "IBH_EXPANSION":
            direction = "BULLISH"
            opt_type = "CE"
            invalidation_sl = round(ib_data.ib_midpoint, 2)
            risk_pts = max(1.0, spot - invalidation_sl)
            target_1 = ib_data.extension_target_1
            target_2 = ib_data.extension_target_2
            adv_bull = _resolve_extended_ib_targets(
                spot,
                ib_data,
                is_bull=True,
                target_1=target_1,
                target_2=target_2,
                risk_pts=risk_pts,
            )
            if adv_bull is None:
                logger.debug(
                    f"[InitialBalance] {clean_sym} IBH_EXPANSION already beyond targets ({spot:.2f} >= {target_1:.2f}); skipping inverted breakout."
                )
                return alerts
            target_1, target_2 = adv_bull
            reward_pts = target_1 - spot
            rr_ratio = round(reward_pts / risk_pts, 2)
            max_chase_pts = (
                max(1.0, spot * (calib.max_chase_pct / 100.0))
                if calib is not None
                else risk_pts * 0.35
            )
            no_chase = round(spot + max_chase_pts, 2)

            is_trend = ib_data.day_archetype == "TREND_DAY"
            headline = (
                f"🚀 TREND DAY EXPANSION: {clean_sym} Accepted above IB High (₹{ib_data.ib_high:,.1f})"
                if is_trend
                else f"🎯 RANGE EXTENSION: {clean_sym} Accepted above IB High (₹{ib_data.ib_high:,.1f})"
            )
            summary = (
                f"Dalton {ib_data.day_archetype.replace('_', ' ').title()} Breakout on {clean_sym}: Initial Balance confirmed directional extension. "
                f"Long @ ₹{spot:,.1f} | SL: ₹{invalidation_sl:,.1f} | T1 (1.5x IB): ₹{target_1:,.1f} | T2 (2.0x IB): ₹{target_2:,.1f}."
            )
            variant = f"trend_bull_{slot}"
        else:
            direction = "BEARISH"
            opt_type = "PE"
            invalidation_sl = round(ib_data.ib_midpoint, 2)
            risk_pts = max(1.0, invalidation_sl - spot)
            target_1 = ib_data.extension_target_1
            target_2 = ib_data.extension_target_2
            adv_bear = _resolve_extended_ib_targets(
                spot,
                ib_data,
                is_bull=False,
                target_1=target_1,
                target_2=target_2,
                risk_pts=risk_pts,
            )
            if adv_bear is None:
                logger.debug(
                    f"[InitialBalance] {clean_sym} IBL_EXPANSION already beyond targets ({spot:.2f} <= {target_1:.2f}); skipping inverted breakout."
                )
                return alerts
            target_1, target_2 = adv_bear
            reward_pts = spot - target_1
            rr_ratio = round(reward_pts / risk_pts, 2)
            max_chase_pts = (
                max(1.0, spot * (calib.max_chase_pct / 100.0))
                if calib is not None
                else risk_pts * 0.35
            )
            no_chase = round(spot - max_chase_pts, 2)

            is_trend = ib_data.day_archetype == "TREND_DAY"
            headline = (
                f"⚡ TREND DAY BREAKDOWN: {clean_sym} Accepted below IB Low (₹{ib_data.ib_low:,.1f})"
                if is_trend
                else f"🎯 RANGE EXTENSION BREAKDOWN: {clean_sym} Accepted below IB Low (₹{ib_data.ib_low:,.1f})"
            )
            summary = (
                f"Dalton {ib_data.day_archetype.replace('_', ' ').title()} Breakdown on {clean_sym}: Initial Balance confirmed directional extension. "
                f"Short @ ₹{spot:,.1f} | SL: ₹{invalidation_sl:,.1f} | T1 (1.5x IB): ₹{target_1:,.1f} | T2 (2.0x IB): ₹{target_2:,.1f}."
            )
            variant = f"trend_bear_{slot}"
    else:
        return alerts

    # Strike selection & options pricing if chain available
    strike = spot
    contract_sym = None
    opt_prem = None
    opt_t1 = None
    opt_sl = None
    opt_lot = 1
    exp_date = None

    from engine.detection_context import coerce_chain_records

    chain_records = coerce_chain_records(chain)
    if chain_records:

        def _c_get(c: Any, field: str, default: Any = None) -> Any:
            return c.get(field, default) if isinstance(c, dict) else getattr(c, field, default)

        matching = [
            c for c in chain_records if str(_c_get(c, "option_type", "") or "").upper() == opt_type
        ]
        if matching:
            # Pick ATM strike
            matching.sort(key=lambda c: abs(float(_c_get(c, "strike", 0.0) or 0.0) - spot))
            best = matching[0]
            strike = float(_c_get(best, "strike", 0.0) or spot)
            opt_prem = float(_c_get(best, "last_price", 0.0) or 0.0)
            contract_sym = (
                _c_get(best, "symbol", f"{clean_sym}{format_strike(strike)}{opt_type}")
                or f"{clean_sym}{format_strike(strike)}{opt_type}"
            )
            exp_date = _c_get(best, "expiry", None)
            from engine.position_sizer import get_lot_size

            opt_lot = get_lot_size(clean_sym)
            if opt_prem > 0:
                opt_sl = round(opt_prem * 0.72, 2)
                opt_t1 = round(opt_prem * 1.48, 2)
    else:
        # Honest empty/unavailable chain: emit spot-anchored watch/stalk setup without fake option premiums
        from engine.position_sizer import get_lot_size, is_fno_symbol
        from market.instruments import is_derivative_eligible
        from market.options import get_atm_strike

        if (
            clean_sym in _INDEX_SYMBOLS
            or is_fno_symbol(clean_sym)
            or is_derivative_eligible(clean_sym)
        ):
            strike = get_atm_strike(clean_sym, spot)
            opt_lot = get_lot_size(clean_sym)

    vol_prof = None
    try:
        from engine.daily_levels import compute_institutional_volume_profile

        min_rvol = calib.min_required_rvol if calib else 1.4
        vol_prof = compute_institutional_volume_profile(
            df_5m, required_rvol=min_rvol, direction=direction
        )
    except Exception as e_vol:
        logger.debug(f"[InitialBalance] Volume profile computation suppressed: {e_vol}")

    amt_ctx = _compute_amt_value_context(
        df_5m,
        spot,
        ref_dt=now_dt,
        prior_vah=prior_vah,
        prior_val=prior_val,
        df_daily=df_daily,
    )

    confidence = 88 if ("sfp" in variant or "fade" in variant or "bounce" in variant) else 82
    if calib is not None:
        if (
            "sfp" in variant or "fade" in variant or "bounce" in variant
        ) and calib.is_mean_reversion_favored:
            confidence = min(94, confidence + 4)
        elif "trend" in variant and calib.mandate == "POUNCE_MOMENTUM":
            confidence = min(92, confidence + 4)

    atype = (
        "INITIAL_BALANCE_SFP"
        if "sfp" in variant
        else (
            "INITIAL_BALANCE_FADE"
            if ("fade" in variant or "bounce" in variant)
            else "INITIAL_BALANCE_BREAKOUT"
        )
    )
    strat_name = (
        "SFP_POC_FADE"
        if "sfp" in variant
        else (
            "IB_BOUNDARY_REVERSAL"
            if ("fade" in variant or "bounce" in variant)
            else "TREND_DAY_EXPANSION"
        )
    )

    # Final directional monotonicity safety invariant (prevent Inverted Target vetoes downstream)
    if (direction == "BULLISH" and target_1 <= spot) or (
        direction == "BEARISH" and target_1 >= spot
    ):
        logger.debug(
            f"[InitialBalance] Suppressing {clean_sym} {atype}: non-monotonic target ({target_1:.2f} vs spot {spot:.2f})."
        )
        return alerts

    alert_id = generate_alert_id(
        clean_sym,
        atype,
        variant=variant,
    )

    actionable_plan = {
        "entry_zone": f"₹{opt_prem:,.1f}" if contract_sym else f"₹{spot:,.1f}",
        "invalidation_stop_loss": opt_sl if contract_sym else invalidation_sl,
        "target_1": opt_t1 if contract_sym else target_1,
        "target_2": round(opt_prem * 2.0, 2) if contract_sym else target_2,
        "underlying_spot": f"₹{spot:,.1f}",
        "spot_stop_loss": invalidation_sl,
        "spot_target_1": target_1,
        "spot_target_2": target_2,
        "no_chase_boundary": no_chase,
        "risk_reward": f"1:{rr_ratio:.1f}",
        "strategy": strat_name,
        "recommended_structure": calib.preferred_vehicle if calib else "NAKED_OPTION_BUY",
        "volatility_regime": calib.volatility_regime if calib else "NORMAL_VIX",
        "value_area_relationship": amt_ctx.get("value_area_relationship"),
        "poc_migration": amt_ctx.get("poc_migration"),
        "nearest_virgin_poc": amt_ctx.get("nearest_virgin_poc"),
        "option_chain_status": "AVAILABLE" if contract_sym else "UNAVAILABLE",
        "execution_ready": bool(contract_sym),
        "is_watch_only": not bool(contract_sym),
    }

    alert = AutoAlert(
        alert_id=alert_id,
        alert_type=atype,
        stage="IGNITED" if contract_sym else "STALK",
        symbol=clean_sym,
        exchange="BFO"
        if clean_sym in ("SENSEX", "BANKEX")
        else (
            "MCX"
            if clean_sym in ("CRUDEOIL", "GOLD")
            else ("NFO" if (clean_sym in _INDEX_SYMBOLS or contract_sym) else "NSE")
        ),
        direction=direction,
        headline=headline,
        summary=summary,
        ltp=opt_prem or spot,
        trigger_level=opt_prem or spot,
        target_level=opt_t1 or target_1,
        stop_loss=opt_sl or invalidation_sl,
        no_chase_boundary=no_chase,
        strike=strike,
        option_type=opt_type,
        contract_symbol=contract_sym,
        expiry_date=exp_date,
        expiry_type=classify_expiry_type(exp_date, clean_sym) if exp_date else "WEEKLY",
        segment="FNO_INDEX"
        if clean_sym in _INDEX_SYMBOLS
        else ("FNO_STOCK" if contract_sym else "EQUITY"),
        lot_size=opt_lot,
        option_premium=opt_prem,
        underlying_spot=spot,
        confidence=confidence,
        created_at=now_dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        is_live=not is_test_env,
        environment="TEST" if is_test_env else "LIVE",
        actionable_plan=actionable_plan,
        metrics={
            "ib_high": ib_data.ib_high,
            "ib_low": ib_data.ib_low,
            "ib_midpoint": ib_data.ib_midpoint,
            "ib_range_pts": ib_data.ib_range_pts,
            "ib_range_pct": ib_data.ib_range_pct,
            "day_archetype": ib_data.day_archetype,
            "extension_status": ib_data.extension_status,
            "relative_ib_ratio": ib_data.relative_ib_ratio,
            "risk_reward": f"1:{rr_ratio:.1f}",
            "spot_entry": spot,
            "spot_sl": invalidation_sl,
            "spot_t1": target_1,
            "spot_t2": target_2,
            "fade_recommendation": ib_data.fade_recommendation,
            "recommended_structure": calib.preferred_vehicle if calib else "NAKED_OPTION_BUY",
            "volatility_regime": calib.volatility_regime if calib else "NORMAL_VIX",
            "market_phase": calib.phase if calib else "UNKNOWN",
            "bar_rvol": vol_prof.bar_rvol if vol_prof else None,
            "tod_rvol": vol_prof.tod_rvol if vol_prof else None,
            "cvd_divergence": vol_prof.cvd_divergence if vol_prof else None,
            "volume_surge_confirmed": bool(vol_prof.volume_surge_confirmed) if vol_prof else False,
            "value_area_relationship": amt_ctx.get("value_area_relationship"),
            "poc_migration": amt_ctx.get("poc_migration"),
            "developing_poc": amt_ctx.get("developing_poc"),
            "nearest_virgin_poc": amt_ctx.get("nearest_virgin_poc"),
            "virgin_poc_distance_pct": amt_ctx.get("virgin_poc_distance_pct"),
            "virgin_poc_source": amt_ctx.get("virgin_poc_source"),
            "option_chain_status": "AVAILABLE" if contract_sym else "UNAVAILABLE",
        },
    )

    alerts.append(alert)
    return alerts
