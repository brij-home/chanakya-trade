"""engine/detectors/unified_sweep.py — Unified Liquidity Sweep & Trap Reversal Core (SSOT).

Consolidates duplicate sweep logic previously split between ``turtle_soup.py`` and
``liquidity_sweep.py`` into a single parameterized detector core with Wilder EWM ATR,
strict Bull/Bear symmetry, TBT/CVD order-flow checks, Camarilla boundary guards, and
valid fractal entry coordination.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable, Literal, Optional

import pandas as pd

from analysis.technical import compute_atr_value
from config.constants import IST_ZONE as IST
from engine.alert_identity import canonical_alert_symbol, generate_alert_id
from engine.alert_model import ActionableBlueprint, AutoAlert
from engine.option_resolver import is_index_symbol, resolve_option_contract
from market.rule_schedule import intraday_squareoff_cutoff

logger = logging.getLogger("chanakya.detectors.unified_sweep")


@dataclass(frozen=True)
class SweepModeSpec:
    alert_type: Literal["TURTLE_SOUP_SWEEP", "PREDATOR_SWEEP"]
    min_bars: int
    min_sweep_depth: float
    max_sweep_depth: float
    min_wick_ratio: float
    bear_vwap_ext_cap: float
    bull_vwap_ext_cap: float
    use_governor: bool
    use_camarilla: bool
    use_smt: bool
    use_vsa_obv: bool
    use_cvd: bool


TURTLE_SOUP_SPEC = SweepModeSpec(
    alert_type="TURTLE_SOUP_SWEEP",
    min_bars=15,
    min_sweep_depth=0.0,
    max_sweep_depth=0.0075,
    min_wick_ratio=0.35,
    bear_vwap_ext_cap=1.010,
    bull_vwap_ext_cap=0.985,
    use_governor=True,
    use_camarilla=True,
    use_smt=True,
    use_vsa_obv=False,
    use_cvd=False,
)

PREDATOR_SWEEP_SPEC = SweepModeSpec(
    alert_type="PREDATOR_SWEEP",
    min_bars=10,
    min_sweep_depth=0.0005,
    max_sweep_depth=0.010,
    min_wick_ratio=0.30,
    bear_vwap_ext_cap=1.010,
    bull_vwap_ext_cap=0.990,
    use_governor=False,
    use_camarilla=False,
    use_smt=False,
    use_vsa_obv=True,
    use_cvd=True,
)


def calc_wilder_atr(df: pd.DataFrame, period: int = 14) -> float:
    """Compute canonical Wilder EWM ATR via ``analysis.technical`` SSOT."""
    val = compute_atr_value(df, period=period, smoothing="wilder", default=0.0)
    return float(val) if val is not None else 0.0


def detect_unified_liquidity_sweep(
    symbol: str,
    df: pd.DataFrame,
    *,
    mode: Literal["TURTLE_SOUP_SWEEP", "PREDATOR_SWEEP"] = "TURTLE_SOUP_SWEEP",
    ltp: Optional[float] = None,
    vwap: Optional[float] = None,
    exchange: str = "NSE",
    rvol: float = 1.0,
    obi_50: Optional[float] = None,
    session_date: Optional[date] = None,
    time_horizon: str = "INTRADAY",
    pdh: Optional[float] = None,
    pdl: Optional[float] = None,
    change_pct: Optional[float] = None,
    atr_fn: Optional[Callable[[pd.DataFrame, int], float]] = None,
    option_resolver_fn: Optional[Callable[..., Any]] = None,
    obi_hint_fn: Optional[Callable[[str], Optional[float]]] = None,
) -> Optional[AutoAlert]:
    """Unified fail-closed liquidity sweep detector parameterized by ``SweepModeSpec``."""
    spec = TURTLE_SOUP_SPEC if mode == "TURTLE_SOUP_SWEEP" else PREDATOR_SWEEP_SPEC
    if df is None or len(df) < spec.min_bars:
        return None

    clean_sym = canonical_alert_symbol(symbol)
    cols = {c.lower(): c for c in df.columns}
    if not all(k in cols for k in ("open", "high", "low", "close")):
        return None

    o_s = df[cols["open"]]
    h_s = df[cols["high"]]
    l_s = df[cols["low"]]
    c_s = df[cols["close"]]

    curr_ltp = float(ltp if ltp is not None and ltp > 0 else c_s.iloc[-1])
    if curr_ltp <= 0:
        return None

    atr_solver = atr_fn or calc_wilder_atr
    atr = float(atr_solver(df, 14) or 0.0)
    if atr <= 0:
        atr = curr_ltp * (0.012 if spec.alert_type == "TURTLE_SOUP_SWEEP" else 0.01)

    lookback = min(20, len(df) - 2)
    ref_high = (
        float(pdh) if (pdh is not None and pdh > 0) else float(h_s.iloc[-(lookback + 2) : -2].max())
    )
    ref_low = (
        float(pdl) if (pdl is not None and pdl > 0) else float(l_s.iloc[-(lookback + 2) : -2].min())
    )
    if ref_high <= ref_low or ref_low <= 0:
        return None

    eval_bars = [len(df) - 1, len(df) - 2] if len(df) >= 2 else [len(df) - 1]
    sweep_type: Optional[str] = None
    sweep_level: float = 0.0
    sweep_wick_ext: float = 0.0
    sweep_wick_ratio: float = 0.0

    for idx in eval_bars:
        b_o = float(o_s.iloc[idx])
        b_h = float(h_s.iloc[idx])
        b_l = float(l_s.iloc[idx])
        b_c = float(c_s.iloc[idx])
        b_range = b_h - b_l
        if b_range <= 0:
            continue

        if b_h > ref_high and b_c < ref_high:
            sweep_depth = (b_h - ref_high) / ref_high
            upper_shadow = (b_h - max(b_o, b_c)) / b_range
            if (
                spec.min_sweep_depth <= sweep_depth <= spec.max_sweep_depth
                and upper_shadow >= spec.min_wick_ratio
                and curr_ltp <= ref_high
            ):
                sweep_type = (
                    "BEARISH_UPTHRUST"
                    if spec.alert_type == "TURTLE_SOUP_SWEEP"
                    else "BEARISH_PREDATOR_UPTHRUST"
                )
                sweep_level = ref_high
                sweep_wick_ext = b_h
                sweep_wick_ratio = upper_shadow
                break

        if b_l < ref_low and b_c > ref_low:
            sweep_depth = (ref_low - b_l) / ref_low
            lower_shadow = (min(b_o, b_c) - b_l) / b_range
            if (
                spec.min_sweep_depth <= sweep_depth <= spec.max_sweep_depth
                and lower_shadow >= spec.min_wick_ratio
                and curr_ltp >= ref_low
            ):
                sweep_type = (
                    "BULLISH_SPRING"
                    if spec.alert_type == "TURTLE_SOUP_SWEEP"
                    else "BULLISH_PREDATOR_SPRING"
                )
                sweep_level = ref_low
                sweep_wick_ext = b_l
                sweep_wick_ratio = lower_shadow
                break

    if not sweep_type:
        return None

    data_date = df.index[-1].date() if (hasattr(df.index, "date") and len(df.index) > 0) else None
    sess_date = session_date or data_date or datetime.now(IST).date()
    is_bullish = sweep_type.startswith("BULLISH_")
    direction = "BULLISH" if is_bullish else "BEARISH"

    # Symmetric Trend Day & VWAP Alignment Guard
    session_open_move_pct = 0.0
    if len(o_s) > 0 and float(o_s.iloc[0]) > 0:
        session_open_move_pct = (curr_ltp - float(o_s.iloc[0])) / float(o_s.iloc[0]) * 100.0
    eff_chg = change_pct if change_pct is not None else session_open_move_pct
    effective_vwap = vwap if (vwap and vwap > 0) else None
    if effective_vwap:
        if is_bullish:
            if (curr_ltp < effective_vwap * 0.998 and eff_chg <= -0.80) or (
                curr_ltp < effective_vwap * spec.bull_vwap_ext_cap
            ):
                return None
        else:
            if (curr_ltp > effective_vwap * 1.002 and eff_chg >= 0.80) or (
                curr_ltp > effective_vwap * spec.bear_vwap_ext_cap
            ):
                return None

    # Order book confirmation
    effective_obi = obi_50
    if effective_obi is None and obi_hint_fn is not None:
        effective_obi = obi_hint_fn(clean_sym)

    try:
        from market.fyers_tbt_manager import (
            FyersTbtManager,
            fyers_tbt_manager,
            resolve_tradable_tbt_symbol,
        )

        mgr = (
            fyers_tbt_manager
            if getattr(fyers_tbt_manager, "is_connected", False)
            else FyersTbtManager()
        )
        tradable = resolve_tradable_tbt_symbol(clean_sym)
        depth = mgr.get_50_depth(tradable or clean_sym)
        if depth and depth.get("status") not in ("UNAVAILABLE", None):
            obi_val = float(depth.get("obi_50", 0.0) or 0.0)
            if effective_obi is None:
                effective_obi = obi_val
            if spec.alert_type == "TURTLE_SOUP_SWEEP":
                fortress_bid = bool(depth.get("fortress_bid_wall_confirmed", False))
                fortress_ask = bool(depth.get("fortress_ask_wall_confirmed", False))
                if is_bullish and (obi_val <= -0.20 or fortress_ask):
                    return None
                if not is_bullish and (obi_val >= 0.20 or fortress_bid):
                    return None
    except Exception as exc_tbt:
        logger.debug("[%s] TBT check non-fatal: %s", spec.alert_type, exc_tbt)

    if effective_obi is not None and spec.alert_type == "PREDATOR_SWEEP":
        if is_bullish and effective_obi < -0.30:
            return None
        if not is_bullish and effective_obi > 0.30:
            return None

    cvd_div = None
    if spec.use_cvd:
        try:
            from analysis.order_flow import analyze_order_flow

            of_res = analyze_order_flow(clean_sym, timeframe="5m", allow_rest_depth=False)
            if of_res and hasattr(of_res, "cvd_divergence"):
                cvd_div = of_res.cvd_divergence
                if (
                    is_bullish
                    and cvd_div == "AGGRESSIVE_SELLING"
                    and (effective_obi is None or effective_obi <= 0)
                ) or (
                    not is_bullish
                    and cvd_div == "AGGRESSIVE_BUYING"
                    and (effective_obi is None or effective_obi >= 0)
                ):
                    return None
        except Exception as exc_cvd:
            logger.debug("[PREDATOR_SWEEP] CVD check non-fatal: %s", exc_cvd)

    if spec.use_camarilla:
        try:
            from engine.daily_levels import get_daily_levels

            dl = get_daily_levels(clean_sym, session_date=str(sess_date))
            if dl and dl.camarilla:
                cam = dl.camarilla
                cam_l4 = float(cam.get("l4", 0.0) or 0.0)
                cam_h4 = float(cam.get("h4", 0.0) or 0.0)
                if cam_h4 > 0 and abs(curr_ltp - cam_h4) / max(1.0, curr_ltp) <= 0.05:
                    if (
                        is_bullish
                        and cam_l4 > 0
                        and curr_ltp < cam_l4
                        and abs(curr_ltp - cam_l4) / cam_l4 <= 0.02
                    ):
                        return None
                    if (
                        not is_bullish
                        and cam_h4 > 0
                        and curr_ltp > cam_h4
                        and abs(curr_ltp - cam_h4) / cam_h4 <= 0.02
                        and sweep_wick_ratio < 0.25
                    ):
                        return None
        except Exception as exc_cam:
            logger.debug("[TURTLE_SOUP_SWEEP] Camarilla guard non-fatal: %s", exc_cam)

    calib = None
    if spec.use_governor:
        try:
            from engine.market_dynamics_governor import get_market_dynamics_governor

            now_ist = datetime.now(IST)
            ref_time = now_ist.time()
            if (
                len(df.index) > 0
                and hasattr(df.index[-1], "time")
                and data_date is not None
                and data_date != now_ist.date()
                and (df.index[-1].hour != 0 or df.index[-1].minute != 0)
            ):
                ref_time = df.index[-1].time()
            as_of = datetime.combine(sess_date, ref_time).replace(tzinfo=IST)
            calib = get_market_dynamics_governor().get_calibration(
                clean_sym, strategy="TURTLE_SOUP", as_of_time=as_of
            )
        except Exception as exc_calib:
            logger.debug("[TURTLE_SOUP_SWEEP] Governor lookup suppressed: %s", exc_calib)

    t1_rr = calib.target_1_rr if calib else 2.0
    t2_rr = calib.target_2_rr if calib else 3.5
    runner_rr = t2_rr + 2.0

    min_risk_floor = max(0.70 * atr, curr_ltp * 0.008)
    sl_buffer = max(0.35 * atr, curr_ltp * 0.004)
    sign = 1.0 if is_bullish else -1.0
    raw_stop = round(sweep_wick_ext - sign * sl_buffer, 2)
    entry_price = round(curr_ltp, 2)
    risk = max(sign * (entry_price - raw_stop), min_risk_floor)
    stop_loss = round(entry_price - sign * risk, 2)
    target_1 = round(entry_price + sign * (t1_rr * risk), 2)
    target_2 = round(entry_price + sign * (t2_rr * risk), 2)
    runner_target = round(entry_price + sign * (runner_rr * risk), 2)
    max_chase_pts = (
        max(curr_ltp * (calib.max_chase_pct / 100.0), 0.20 * risk)
        if calib is not None
        else 0.35 * risk
    )
    no_chase = round(entry_price + sign * max_chase_pts, 2)
    action_verb = "BUY" if is_bullish else "SELL"
    rr_ratio = round(abs(target_1 - entry_price) / risk, 2)

    if spec.alert_type == "TURTLE_SOUP_SWEEP":
        headline = (
            f"🐢 [TURTLE SOUP] {'Bullish Spring' if is_bullish else 'Bearish Upthrust'} Reversal: "
            f"{clean_sym} swept {'low' if is_bullish else 'high'} ₹{sweep_level:,.2f}"
        )
        summary = (
            f"{'Bear Trap' if is_bullish else 'Bull Trap'} Neutralized! {clean_sym} swept "
            f"swing {'low' if is_bullish else 'high'} ₹{sweep_level:,.2f} "
            f"{'down' if is_bullish else 'up'} to ₹{sweep_wick_ext:,.2f} before rejection. "
            f"Enter {'Long' if is_bullish else 'Short/Put'} near ₹{entry_price:,.2f}."
        )
    else:
        headline = (
            f"🦅 [PREDATOR SWEEP] {'Bullish Bear-Trap' if is_bullish else 'Bearish Bull-Trap'} "
            f"Absorption: {clean_sym} swept {'low' if is_bullish else 'high'} ₹{sweep_level:,.2f}"
        )
        summary = (
            f"Institutional {'Bear-Trap' if is_bullish else 'Bull-Trap'} Reversal! "
            f"{clean_sym} swept liquidity {'low' if is_bullish else 'high'} ₹{sweep_level:,.2f} "
            f"{'down' if is_bullish else 'up'} to ₹{sweep_wick_ext:,.2f} with absorption rejection. "
            f"Enter {'Long' if is_bullish else 'Short/Put'} near ₹{entry_price:,.2f}."
        )

    smt_confirmed = False
    smt_sibling = None
    if spec.use_smt and is_index_symbol(clean_sym):
        try:
            from engine.smt_divergence import evaluate_smt_divergence

            smt_eval = evaluate_smt_divergence(
                primary_symbol=clean_sym,
                direction=direction,
                primary_spot=curr_ltp,
                primary_day_high=ref_high,
                primary_day_low=ref_low,
                primary_vwap=vwap,
            )
            if smt_eval and smt_eval.has_divergence:
                smt_confirmed = True
                smt_sibling = smt_eval.sibling_symbol
                headline += f" | ⚡ SMT Confirmed ({smt_sibling})"
                summary += (
                    f" SMT inter-market divergence confirmed against {smt_sibling} "
                    f"({smt_eval.rationale})."
                )
        except Exception as exc_smt:
            logger.debug("[TURTLE_SOUP_SWEEP] SMT divergence check skipped: %s", exc_smt)

    opt_fn = option_resolver_fn or resolve_option_contract
    contract_symbol = None
    strike = None
    option_type = None
    expiry_date_str = None
    resolved_opt = None
    stock_lot = 1
    try:
        from engine.position_sizer import get_lot_size

        stock_lot = int(get_lot_size(clean_sym) or 1)
        if is_index_symbol(clean_sym) or stock_lot > 1:
            resolved_opt = opt_fn(
                symbol=clean_sym,
                spot=curr_ltp,
                direction=direction,
                underlying_sl=stop_loss,
                underlying_target=target_1,
                strike_tier="ATM",
                prefer_options=True,
            )
            if resolved_opt and getattr(resolved_opt, "contract_symbol", None):
                contract_symbol = resolved_opt.contract_symbol
                strike = resolved_opt.strike
                option_type = "CE" if is_bullish else "PE"
                expiry_date_str = getattr(
                    resolved_opt, "expiry", getattr(resolved_opt, "expiry_date", None)
                )
    except Exception as exc_opt:
        logger.debug("[%s] Option resolution skipped: %s", spec.alert_type, exc_opt)

    has_opt = bool(resolved_opt and getattr(resolved_opt, "entry_premium", 0) > 0)
    opt_entry = getattr(resolved_opt, "entry_premium", 0.0) if has_opt else 0.0
    opt_sl = getattr(resolved_opt, "sl_premium", 0.0) if has_opt else 0.0
    opt_t1 = getattr(resolved_opt, "t1_premium", 0.0) if has_opt else 0.0
    opt_t2 = getattr(resolved_opt, "t2_premium", 0.0) if has_opt else 0.0
    opt_t3 = (
        getattr(resolved_opt, "t3_premium", 0.0) if has_opt else (opt_t2 * 1.25 if opt_t2 else 0.0)
    )
    opt_nc = round(opt_entry * 1.05, 2) if has_opt else 0.0
    eff_lot_size = (
        int(getattr(resolved_opt, "lot_size", 0) or 0)
        if has_opt
        else (stock_lot if stock_lot > 1 else 1)
    )
    if eff_lot_size <= 1 and (has_opt or is_index_symbol(clean_sym) or stock_lot > 1):
        eff_lot_size = stock_lot if stock_lot > 1 else 1

    opt_plan_dict = (
        resolved_opt.as_dict()
        if has_opt and hasattr(resolved_opt, "as_dict")
        else (
            {
                "contract_symbol": contract_symbol,
                "strike": strike,
                "option_type": option_type,
                "expiry_date": expiry_date_str,
                "entry_premium": opt_entry,
                "sl_premium": opt_sl,
                "t1_premium": opt_t1,
                "t2_premium": opt_t2,
                "t3_premium": opt_t3,
                "lot_size": eff_lot_size,
            }
            if has_opt
            else None
        )
    )

    seg_val = (
        "FNO_INDEX"
        if is_index_symbol(clean_sym)
        else ("FNO_STOCK" if (contract_symbol or stock_lot > 1) else "EQUITY")
    )
    blueprint = ActionableBlueprint(
        action=("BUY_CALL" if is_bullish else "BUY_PUT") if has_opt else action_verb,
        entry_range=(
            f"₹{opt_entry * 0.98:,.2f} – ₹{opt_entry * 1.02:,.2f}"
            if has_opt
            else f"₹{entry_price * 0.998:,.2f} – ₹{entry_price * 1.002:,.2f}"
        ),
        trigger_level=opt_entry if has_opt else entry_price,
        invalidation_stop=opt_sl if has_opt else stop_loss,
        target_1=opt_t1 if has_opt else target_1,
        target_2=opt_t2 if has_opt else target_2,
        runner_target=opt_t3 if has_opt else runner_target,
        risk_reward=(
            f"1:{round((opt_t1 - opt_entry) / max(0.5, opt_entry - opt_sl), 1)}"
            if has_opt
            else f"1:{rr_ratio:.1f}"
        ),
        no_chase_boundary=opt_nc if has_opt else no_chase,
        execution_style="LIMIT_ON_PULLBACK",
        lot_size=eff_lot_size,
        when_to_buy=(
            f"Limit order at OTE pullback near ₹{opt_entry:,.2f} ({contract_symbol})."
            if has_opt
            else f"Limit order at OTE pullback near ₹{entry_price:,.2f} after structural trap rejection."
        ),
        when_to_wait=(
            f"Do not chase if premium exceeds ₹{opt_nc:,.2f}."
            if has_opt
            else f"Do not chase if spot moves beyond ₹{no_chase:,.2f}."
        ),
        profit_rule="Scale 40% at Target 1 & SL to Cost; cover 40% at Target 2 & trail runner.",
        segment=seg_val,
        contract=contract_symbol,
        strike=strike,
        option_type=option_type,
        expiry_date=expiry_date_str,
        tactical_sl=f"₹{opt_sl:,.2f}" if has_opt else None,
        structural_spot_sl=f"₹{stop_loss:,.2f} Spot Invalidation" if has_opt else None,
        extra_details=(
            {
                "instrument_type": "OPTION",
                "option_entry": f"₹{opt_entry:,.2f}",
                "option_sl": f"₹{opt_sl:,.2f}",
                "option_target_1": f"₹{opt_t1:,.2f}",
                "option_target_2": f"₹{opt_t2:,.2f}",
                "option_runner_target": f"₹{opt_t3:,.2f}",
                "option_no_chase_boundary": f"₹{opt_nc:,.2f}",
                "option_plan": opt_plan_dict,
                "underlying_spot": f"₹{curr_ltp:,.2f}",
                "underlying_sl": f"₹{stop_loss:,.2f}",
                "underlying_target": f"₹{target_1:,.2f}",
                "spot_entry_range": f"₹{entry_price * 0.998:,.2f} – ₹{entry_price * 1.002:,.2f}",
                "spot_stop_loss": stop_loss,
                "spot_target_1": target_1,
                "spot_target_2": target_2,
                "structural_spot_sl": stop_loss,
            }
            if has_opt
            else {}
        ),
    )

    has_flow = False
    vsa_sig = None
    obv_div = None
    conf_val = (89 if smt_confirmed else 82) if spec.alert_type == "TURTLE_SOUP_SWEEP" else 86
    if calib and calib.is_mean_reversion_favored:
        conf_val = min(94, conf_val + 4)

    if spec.use_vsa_obv and len(df) >= 5:
        try:
            from analysis.obv import analyse_obv
            from analysis.vsa import analyse_vsa

            vsa_res = analyse_vsa(df, is_intraday=(time_horizon == "INTRADAY"))
            if vsa_res:
                vsa_sig = vsa_res.signal
                if (
                    is_bullish
                    and vsa_sig
                    in (
                        "STOPPING_VOLUME",
                        "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
                        "ABSORPTION_BREAKOUT",
                    )
                ) or (
                    not is_bullish
                    and vsa_sig
                    in ("SELLING_CLIMAX", "EFFORT_VS_RESULT_BEARISH_CLIMAX", "NO_DEMAND")
                ):
                    conf_val += 5
                    has_flow = True

            obv_res = analyse_obv(df, is_intraday=(time_horizon == "INTRADAY"))
            if obv_res:
                obv_div = obv_res.divergence
                if (
                    is_bullish
                    and (
                        obv_res.divergence in ("BULLISH_CONVERGENCE", "BULLISH_DIVERGENCE")
                        or obv_res.obv_slope_5bar > 0
                    )
                ) or (
                    not is_bullish
                    and (
                        obv_res.divergence in ("BEARISH_CONVERGENCE", "BEARISH_DIVERGENCE")
                        or obv_res.obv_slope_5bar < 0
                    )
                ):
                    conf_val += 4
                    has_flow = True
        except Exception as exc_flow:
            logger.debug("[%s] Flow analysis skipped: %s", spec.alert_type, exc_flow)

    conf_val = min(96, conf_val)

    # Canonical Fractal Entry Coordination (fixes stale liquidity_sweep signature bug)
    try:
        from engine.fractal_entry_coordinator import coordinate_fractal_entry

        fractal_res = coordinate_fractal_entry(
            symbol=clean_sym,
            htf_zone_high=max(sweep_level, sweep_wick_ext),
            htf_zone_low=min(sweep_level, sweep_wick_ext),
            direction=direction,
            df_ltf=df,
            primary_rvol=rvol,
        )
        if fractal_res:
            blueprint.extra_details["fractal_blueprint"] = fractal_res.to_dict()
            blueprint.extra_details["scale_out_plan"] = fractal_res.scale_out_plan
            blueprint.execution_style = fractal_res.limit_entry_style
    except Exception as exc_frac:
        logger.debug("[%s] Fractal entry skipped: %s", spec.alert_type, exc_frac)

    th_upper = (time_horizon or "INTRADAY").upper()
    if th_upper in ("SCALP", "FAST_SCALP", "INTRADAY_SCALP_ONLY"):
        horizon_val, eta_desc, style_val = "SCALP", "15–45m Scalp", "SCALP_REVERSAL"
    elif th_upper in ("SWING_SHORT", "SWING"):
        horizon_val, eta_desc, style_val = "SWING_SHORT", "2–5 Trading Days", "SWING_REVERSAL"
    elif th_upper == "SWING_MID":
        horizon_val, eta_desc, style_val = "SWING_MID", "1–4 Weeks", "SWING_REVERSAL"
    else:
        horizon_val, style_val = "INTRADAY", "INTRADAY_REVERSAL"
        if exchange == "MCX":
            eta_desc = "Today 23:15 IST"
        else:
            sqoff = intraday_squareoff_cutoff(sess_date, is_derivative=(exchange in ("NFO", "BFO")))
            eta_desc = f"Today {sqoff.strftime('%H:%M')} IST"

    variant = "spring" if is_bullish else "upthrust"
    alert_id = generate_alert_id(
        clean_sym, spec.alert_type, session_date=sess_date, variant=variant
    )
    act_plan = blueprint.to_dict()
    confluences = [
        f"Liquidity Sweep of {'Prior Low' if is_bullish else 'Prior High'} ₹{sweep_level:,.2f} "
        f"({sweep_wick_ratio * 100:.0f}% rejection wick)"
    ]
    if smt_confirmed and smt_sibling:
        confluences.append(f"SMT Inter-Market Divergence ({smt_sibling})")

    exch_out = (
        "BFO"
        if clean_sym in ("SENSEX", "BANKEX")
        else (
            "NFO"
            if (
                spec.alert_type == "PREDATOR_SWEEP"
                and (is_index_symbol(clean_sym) or contract_symbol)
            )
            else exchange
        )
    )

    return AutoAlert(
        alert_id=alert_id,
        alert_type=spec.alert_type,
        stage="IGNITED",
        symbol=clean_sym,
        exchange=exch_out,
        segment=seg_val,
        direction=direction,
        headline=headline,
        summary=summary,
        ltp=opt_entry if has_opt else curr_ltp,
        trigger_level=opt_entry if has_opt else entry_price,
        target_level=opt_t1 if has_opt else target_1,
        stop_loss=opt_sl if has_opt else stop_loss,
        strike=strike,
        option_type=option_type,
        contract_symbol=contract_symbol,
        expiry_date=expiry_date_str,
        derivative_type="OPT" if has_opt else None,
        option_premium=opt_entry if has_opt else None,
        option_stop_loss=opt_sl if has_opt else None,
        option_target_level=opt_t1 if has_opt else None,
        tactical_sl=opt_sl if has_opt else None,
        structural_spot_sl=stop_loss if has_opt else None,
        underlying_sl=stop_loss if has_opt else None,
        underlying_spot=curr_ltp,
        lot_size=eff_lot_size,
        confidence=conf_val,
        preferred_vehicle=(
            "NAKED_OPTION" if (is_index_symbol(clean_sym) or contract_symbol) else "EQUITY"
        ),
        time_horizon=horizon_val,
        eta_label=eta_desc,
        setup_style=style_val,
        entry_type="LIMIT_ON_PULLBACK",
        no_chase_boundary=opt_nc if has_opt else no_chase,
        actionable_plan=act_plan,
        metrics={
            "sweep_type": sweep_type,
            "swept_level": sweep_level,
            "sweep_level": sweep_level,
            "sweep_wick_ext": sweep_wick_ext,
            "atr": round(atr, 2),
            "rvol": round(rvol, 2),
            "rr_ratio": rr_ratio,
            "risk_reward_ratio": rr_ratio,
            "risk_pts": round(risk, 2),
            "target_1_pts": round(abs(target_1 - entry_price), 2),
            "vwap": vwap,
            "obi_50": round(effective_obi, 3) if effective_obi is not None else None,
            "cvd_divergence": cvd_div,
            "has_flow": has_flow,
            "vsa_signal": vsa_sig,
            "obv_regime": obv_div,
            "lot_size": eff_lot_size,
            "underlying_spot": curr_ltp,
            "spot_stop_loss": stop_loss,
            "spot_target_1": target_1,
            "spot_target_2": target_2,
            "confluence_factors": confluences,
            "smt_confirmed": smt_confirmed,
            "smt_sibling": smt_sibling,
            "fractal_blueprint": act_plan.get("fractal_blueprint"),
            "recommended_structure": (
                calib.preferred_vehicle
                if calib
                else ("DEBIT_SPREAD" if is_index_symbol(clean_sym) else "NAKED_OPTION_BUY")
            ),
            "volatility_regime": calib.volatility_regime if calib else "NORMAL_VIX",
            "market_phase": calib.phase if calib else "UNKNOWN",
        },
    )
