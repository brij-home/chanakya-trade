"""
engine/detectors/liquidity_inversion.py
───────────────────────────────────────
Autonomous Liquidity Inversion & "Trap the Trappers" Detector.

Captures explosive trend-continuation moves when counter-trend participants
(sellers in an uptrend, or bottom-fishers in a downtrend) get trapped:

1. Bear Trap Short-Squeeze (Bullish Inversion):
   - Asset is trading with bullish relative strength (Spot > VWAP, Change >= +0.70%).
   - Price attempted an intraday pullback or swept an overhead level, but sell-side
     momentum was completely absorbed by institutional buying above VWAP.
   - Trapped short-sellers who sold the "resistance" are forced to buy to cover,
     triggering an explosive short-squeeze breakout.
   - Actionable Plan: Limit Buy on VWAP / OTE retest, SL below absorption floor.

2. Bull Trap Long-Liquidation (Bearish Inversion):
   - Asset is trading with bearish relative weakness (Spot < VWAP, Change <= -0.70%).
   - Price attempted an intraday bounce, but buy-side momentum was rejected below VWAP.
   - Trapped longs are forced to liquidate, triggering aggressive downside continuation.
   - Actionable Plan: Limit Sell on VWAP / OTE retest, SL above rejection ceiling.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime
from typing import Optional

import pandas as pd

from config.constants import IST
from engine.alert_identity import generate_alert_id, canonical_alert_symbol
from engine.alert_model import AutoAlert
from engine.pullback_level_resolver import resolve_pullback_entry
from engine.option_resolver import is_index_symbol

logger = logging.getLogger("chanakya.detectors.liquidity_inversion")


def detect_liquidity_inversion(
    symbol: str,
    df: Optional[pd.DataFrame],
    ltp: float,
    vwap: Optional[float] = None,
    change_pct: Optional[float] = None,
    rvol: Optional[float] = None,
    failed_sweep_type: Optional[str] = None,
    now_dt: Optional[datetime] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    ignore_time_gate: bool = False,
) -> Optional[AutoAlert]:
    """
    Evaluates market microstructure for failed counter-trend sweeps and trapped liquidity.
    Transforms rejected counter-trend vetoes into high-conviction continuation alpha.
    """
    if ltp <= 0:
        return None

    clean_sym = canonical_alert_symbol(symbol)
    ref_dt = now_dt or datetime.now(IST)
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=IST)
    else:
        ref_dt = ref_dt.astimezone(IST)

    curr_t = ref_dt.time()
    is_test_env = (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or os.environ.get("DEPLOY_MODE") == "test"
        or "PYTEST_CURRENT_TEST" in os.environ
        or ignore_time_gate
    )
    if not is_test_env:
        from market.rule_schedule import intraday_entry_cutoff

        _li_cutoff = intraday_entry_cutoff(ref_dt.date(), is_derivative=True)
        if curr_t < datetime.strptime("09:20", "%H:%M").time() or curr_t > _li_cutoff:
            return None

    effective_vwap = vwap if (vwap and vwap > 0) else None

    # Determine session directional posture (derive real RVOL when omitted; zero fake 1.20 default)
    eff_chg = change_pct if change_pct is not None else 0.0
    rvol_val: Optional[float] = float(rvol) if (rvol is not None and rvol > 0) else None
    if rvol_val is None and df is not None and len(df) >= 3:
        _v_col = (
            "volume" if "volume" in df.columns else ("Volume" if "Volume" in df.columns else None)
        )
        if _v_col:
            _vols = df[_v_col].astype(float)
            _avg_v = float(_vols.iloc[:-1].mean())
            _cur_v = float(_vols.iloc[-1])
            if _avg_v > 0 and _cur_v > 0:
                rvol_val = round(_cur_v / _avg_v, 2)
    if rvol_val is None or rvol_val < 0.85:
        return None

    # Early-session vertical blowoff & VWAP over-extension guard (symmetric Bull & Bear).
    # Prevents chasing post-gap climax tops/bottoms (e.g. +5%+ moves in the opening 30m).
    if curr_t < dtime(9, 45) and abs(eff_chg) >= 4.75:
        logger.info(
            f"[LiquidityInversion] Suppressed early blowoff on {clean_sym}: "
            f"move {eff_chg:+.2f}% already extended before 09:45 IST."
        )
        return None
    if effective_vwap and effective_vwap > 0:
        vwap_ext_pct = abs(ltp - effective_vwap) / effective_vwap * 100.0
        max_vwap_ext = 2.25 if curr_t < dtime(10, 0) else 3.25
        if vwap_ext_pct > max_vwap_ext:
            logger.info(
                f"[LiquidityInversion] Suppressed stretched entry on {clean_sym}: "
                f"spot ₹{ltp:,.1f} is {vwap_ext_pct:.2f}% from VWAP ₹{effective_vwap:,.1f} (> {max_vwap_ext:.2f}%)."
            )
            return None

    is_bull_trap_short_squeeze = False
    is_bear_trap_long_liquidation = False

    work_df = df
    if (
        failed_sweep_type is None
        and work_df is not None
        and isinstance(work_df.index, pd.DatetimeIndex)
    ):
        from market.ohlcv_utils import isolate_session_bars

        work_df = isolate_session_bars(
            work_df,
            ref_dt=ref_dt,
            fallback_to_latest_date=False,
            fallback_to_input=False,
        )

    # 1. Bear Trap Short Squeeze Scenario (Failed Counter-Trend Fade in Uptrend)
    # Stock is strong (holding above VWAP, up >= 0.70%), and a bearish sweep/pullback was absorbed
    if effective_vwap and ltp >= effective_vwap * 1.001 and eff_chg >= 0.70:
        if failed_sweep_type in ("BEARISH_UPTHRUST", "BEARISH_SWEEP", "UPTHRUST_FAILURE"):
            is_bull_trap_short_squeeze = True
        elif work_df is not None and len(work_df) >= 3:
            col_o = (
                "open"
                if "open" in work_df.columns
                else ("Open" if "Open" in work_df.columns else None)
            )
            col_h = "high" if "high" in work_df.columns else "High"
            col_l = "low" if "low" in work_df.columns else "Low"
            col_c = "close" if "close" in work_df.columns else "Close"
            recent_bars = work_df.tail(3)
            highest_w = float(recent_bars[col_h].max())
            lowest_w = float(recent_bars[col_l].min())
            has_absorption = False
            for idx_b in range(len(recent_bars)):
                b_row = recent_bars.iloc[idx_b]
                b_h = float(b_row[col_h])
                b_l = float(b_row[col_l])
                b_c = float(b_row[col_c])
                b_o = float(b_row[col_o]) if col_o else b_c
                rng = b_h - b_l
                if rng > 0 and b_l < b_o and b_c >= b_l + 0.55 * rng and b_c >= effective_vwap:
                    has_absorption = True
                    break
                if (
                    idx_b > 0
                    and b_l < float(recent_bars.iloc[idx_b - 1][col_l])
                    and b_c >= effective_vwap
                ):
                    has_absorption = True
                    break
            if (
                has_absorption
                and highest_w > lowest_w
                and ltp >= (lowest_w + 0.65 * (highest_w - lowest_w))
            ):
                is_bull_trap_short_squeeze = True

    # 2. Bull Trap Long Liquidation Scenario (Failed Counter-Trend Bounce in Downtrend)
    # Stock is weak (submerged below VWAP, down <= -0.70%), and a bullish bounce failed
    elif effective_vwap and ltp <= effective_vwap * 0.999 and eff_chg <= -0.70:
        if failed_sweep_type in ("BULLISH_SPRING", "BULLISH_SWEEP", "SPRING_FAILURE"):
            is_bear_trap_long_liquidation = True
        elif work_df is not None and len(work_df) >= 3:
            col_o = (
                "open"
                if "open" in work_df.columns
                else ("Open" if "Open" in work_df.columns else None)
            )
            col_h = "high" if "high" in work_df.columns else "High"
            col_l = "low" if "low" in work_df.columns else "Low"
            col_c = "close" if "close" in work_df.columns else "Close"
            recent_bars = work_df.tail(3)
            highest_w = float(recent_bars[col_h].max())
            lowest_w = float(recent_bars[col_l].min())
            has_rejection = False
            for idx_b in range(len(recent_bars)):
                b_row = recent_bars.iloc[idx_b]
                b_h = float(b_row[col_h])
                b_l = float(b_row[col_l])
                b_c = float(b_row[col_c])
                b_o = float(b_row[col_o]) if col_o else b_c
                rng = b_h - b_l
                if rng > 0 and b_h > b_o and b_c <= b_h - 0.55 * rng and b_c <= effective_vwap:
                    has_rejection = True
                    break
                if (
                    idx_b > 0
                    and b_h > float(recent_bars.iloc[idx_b - 1][col_h])
                    and b_c <= effective_vwap
                ):
                    has_rejection = True
                    break
            if (
                has_rejection
                and highest_w > lowest_w
                and ltp <= (lowest_w + 0.35 * (highest_w - lowest_w))
            ):
                is_bear_trap_long_liquidation = True

    if not (is_bull_trap_short_squeeze or is_bear_trap_long_liquidation):
        return None

    direction = "BULLISH" if is_bull_trap_short_squeeze else "BEARISH"

    # Compute Pullback-to-Value plan (strictly require listed contract when resolving options)
    plan = resolve_pullback_entry(
        symbol=clean_sym,
        direction=direction,
        spot=ltp,
        vwap=effective_vwap or ltp,
        day_high=day_high,
        day_low=day_low,
        prefer_options=True,
        df_5m=work_df if (work_df is not None and len(work_df) >= 12) else None,
        require_listed_contract=True,
    )

    variant = "BEAR_TRAP_SQUEEZE" if is_bull_trap_short_squeeze else "BULL_TRAP_LIQUIDATION"
    alert_id = generate_alert_id(clean_sym, "LIQUIDITY_INVERSION", variant=variant.lower())

    vwap_dist_pct = (
        round(((ltp - effective_vwap) / effective_vwap) * 100.0, 2)
        if effective_vwap and effective_vwap > 0
        else None
    )
    vwap_tag = (
        f"Day {eff_chg:+.1f}%, {vwap_dist_pct:+.1f}% vs VWAP"
        if vwap_dist_pct is not None
        else f"Day {eff_chg:+.1f}%"
    )

    if is_bull_trap_short_squeeze:
        headline = f"⚡ [LIQUIDITY INVERSION] {clean_sym} Bear Trap Short Squeeze ({vwap_tag})"
        summary = (
            f"Trapped Bears on {clean_sym}: Sellers attempted to fade highs, but sell-side momentum "
            f"was completely absorbed above VWAP ₹{effective_vwap or ltp:,.1f}. "
            f"Short covering provides asymmetric continuation fuel. "
            f"{plan.actionable_summary}"
        )
    else:
        headline = f"🚨 [LIQUIDITY INVERSION] {clean_sym} Bull Trap Long Liquidation ({vwap_tag})"
        summary = (
            f"Trapped Longs on {clean_sym}: Counter-trend bounce rejected below VWAP ₹{effective_vwap or ltp:,.1f}. "
            f"Forced long liquidation provides aggressive downside momentum. "
            f"{plan.actionable_summary}"
        )

    is_idx = is_index_symbol(clean_sym)
    opt_type = "CE" if is_bull_trap_short_squeeze else "PE"
    has_opt = bool(plan.opt_symbol and plan.opt_entry_limit)
    awaiting_pullback = (is_bull_trap_short_squeeze and ltp > plan.entry_zone_max) or (
        is_bear_trap_long_liquidation and ltp < plan.entry_zone_min
    )
    alert_stage = "PRIMED" if awaiting_pullback else "IGNITED"
    if awaiting_pullback:
        headline = f"[PRIMED WAIT-PULLBACK] {headline}"

    conf_score = 78
    if failed_sweep_type:
        conf_score += 4
    if rvol_val >= 2.0:
        conf_score += 4
    if plan.metadata.get("structural_quality") == "STRUCTURAL_SMC_VP":
        conf_score += 3
    conf_score = min(88, conf_score)

    from config.constants import BSE_INDEX_OPTION_ROOTS

    _exch_li = (
        ("BFO" if clean_sym in BSE_INDEX_OPTION_ROOTS else "NFO") if (is_idx or has_opt) else "NSE"
    )
    alert = AutoAlert(
        alert_id=alert_id,
        alert_type="LIQUIDITY_INVERSION",
        stage=alert_stage,
        symbol=clean_sym,
        exchange=_exch_li,
        direction=direction,
        headline=headline,
        summary=summary,
        ltp=plan.opt_entry_limit if has_opt else ltp,
        trigger_level=plan.opt_entry_limit if has_opt else plan.entry_zone_mid,
        target_level=plan.opt_t1 if (has_opt and plan.opt_t1) else plan.target_1,
        stop_loss=plan.opt_sl if (has_opt and plan.opt_sl) else plan.stop_loss,
        underlying_spot=ltp,
        underlying_sl=plan.stop_loss,
        structural_spot_sl=plan.stop_loss,
        no_chase_boundary=(
            round(plan.opt_entry_limit * 1.04, 2) if has_opt else plan.no_chase_price
        ),
        spot_no_chase_boundary=plan.no_chase_price,
        contract_symbol=plan.opt_symbol if has_opt else None,
        option_type=opt_type if has_opt else None,
        confidence=conf_score,
        metrics={
            "variant": variant,
            "vwap": effective_vwap,
            "vwap_dist_pct": vwap_dist_pct,
            "change_pct": eff_chg,
            "rvol": rvol_val,
            "entry_zone_min": plan.entry_zone_min,
            "entry_zone_max": plan.entry_zone_max,
            "entry_zone_mid": plan.entry_zone_mid,
            "risk_pts": plan.risk_pts,
            "no_chase_price": plan.no_chase_price,
            "spot_invalidation_anchor": plan.stop_loss,
            "underlying_sl": plan.stop_loss,
            "opt_t2": plan.opt_t2,
        },
    )
    alert.actionable_plan = {
        "entry_type": "PULLBACK_LIMIT_ZONE",
        "is_watch_only": awaiting_pullback,
        "entry_range": (
            f"₹{plan.opt_entry_limit * 0.98:,.2f} - ₹{plan.opt_entry_limit * 1.02:,.2f}"
            if has_opt
            else f"₹{plan.entry_zone_min:,.1f} - ₹{plan.entry_zone_max:,.1f}"
        ),
        "entry_mid": plan.opt_entry_limit if has_opt else plan.entry_zone_mid,
        "stop_loss": plan.opt_sl if (has_opt and plan.opt_sl) else plan.stop_loss,
        "risk_pts": (
            round(abs(plan.opt_entry_limit - plan.opt_sl), 2)
            if has_opt and plan.opt_sl
            else plan.risk_pts
        ),
        "target_1": plan.opt_t1 if (has_opt and plan.opt_t1) else plan.target_1,
        "target_2": plan.opt_t2 if (has_opt and plan.opt_t2) else plan.target_2,
        "target_3": plan.target_3,
        "underlying_spot": f"₹{ltp:,.1f}",
        "underlying_sl": f"₹{plan.stop_loss:,.1f}",
        "spot_invalidation_anchor": f"₹{plan.stop_loss:,.1f}",
        "spot_stop_loss": plan.stop_loss,
        "spot_target_1": plan.target_1,
        "rr_t1": f"+{plan.rr_t1}R",
        "rr_t2": f"+{plan.rr_t2}R",
        "no_chase": plan.no_chase_price,
        "no_chase_boundary": (
            f"₹{round(plan.opt_entry_limit * 1.04, 2):,.1f}"
            if has_opt
            else f"₹{plan.no_chase_price:,.1f}"
        ),
        "spot_no_chase_boundary": f"₹{plan.no_chase_price:,.1f}",
        "option_contract": plan.opt_symbol if has_opt else None,
        "option_limit": plan.opt_entry_limit if has_opt else None,
        "option_sl": plan.opt_sl if has_opt else None,
        "option_t1": plan.opt_t1 if has_opt else None,
    }
    return alert
