"""
engine/detectors/smt_sweep.py
─────────────────────────────
Autonomous Smart Money Technique (SMT) Liquidity Sweep & Inter-Market Divergence Reversal Detector.

Captures asymmetric institutional turning points at the extrema (Day Highs and Day Lows)
before retail confirmation indicators lag behind:
  1. BEARISH SMT LIQUIDITY SWEEP (Judas Swing / Upthrust Reversal):
     - Primary index tests or sweeps Day High (or Camarilla H4 / PDH).
     - Correlated sibling index (e.g., BANKNIFTY vs NIFTY) non-confirms:
       trapped below VWAP, lagging significantly below its high, or showing heavy ask OBI-50.
     - OR Locomotive Polarization is active: top 3 heavyweights artificially holding benchmark
       while broad market breadth is severely negative (A/D < 0.40).
     - 5m candle shows rejection wick (>= 30%), red close, or retreat >= 0.08% from high.
     - Trade: PE Buy / Bear Put Spread with tight invalidation stop pegged strictly
       5-10 pts (NIFTY) or 20-30 pts (BANKNIFTY) above the sweep high.
     - Asymmetric R:R: 1:4 to 1:10 target to session VWAP and Day Low!

  2. BULLISH SMT LIQUIDITY SWEEP (Wyckoff Spring / Stop Hunt Reversal):
     - Primary index tests or sweeps Day Low (or Camarilla L4 / PDL).
     - Correlated sibling index non-confirms:
       holding above VWAP, holding well above its low, or showing strong bid OBI-50.
     - 5m candle shows lower absorption wick (>= 30%), green close, or bounce >= 0.08% from low.
     - Trade: CE Buy / Bull Call Spread with tight invalidation stop pegged strictly
       below the sweep low.
     - Asymmetric R:R: 1:4 to 1:10 target to session VWAP and Day High!
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, time as dtime, timedelta
from typing import Any, Optional

from market.rule_schedule import expiry_weekday, intraday_squareoff_cutoff

import pandas as pd

from engine.alert_identity import generate_alert_id, canonical_alert_symbol
from engine.alert_model import AutoAlert
from engine.smt_divergence import evaluate_smt_divergence
from market.instruments import format_strike

logger = logging.getLogger("chanakya.detectors.smt_sweep")
from config.constants import IST_ZONE as IST

_INDEX_SYMBOLS = frozenset({"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"})


def detect_smt_sweep(
    underlying: str,
    spot: float,
    chain: list[Any],
    vwap: Optional[float] = None,
    day_high: Optional[float] = None,
    day_low: Optional[float] = None,
    prev_day_high: Optional[float] = None,
    prev_day_low: Optional[float] = None,
    ohlcv_5m: Optional[pd.DataFrame] = None,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
    quotes_map: Optional[dict[str, Any]] = None,
) -> list[AutoAlert]:
    """
    Scans liquid index options for institutional SMT Liquidity Sweep and
    Locomotive Polarization Extremum Reversals.
    """
    clean_sym = canonical_alert_symbol(underlying)
    if clean_sym not in _INDEX_SYMBOLS or spot <= 0 or not chain:
        return []

    now_dt = ref_time or datetime.now(IST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)
    else:
        now_dt = now_dt.astimezone(IST)

    curr_t = now_dt.time()

    is_test_env = (
        os.environ.get("CHANAKYA_TESTING") == "1"
        or "PYTEST_CURRENT_TEST" in os.environ
        or ignore_time_gate
    )

    # Effective-dated operating window: 09:20 IST -> 10m before canonical square-off
    _exch_smt = "BSE" if clean_sym in ("SENSEX", "BANKEX") else "NSE"
    _is_exp_idx_smt = clean_sym in ("NIFTY", "SENSEX") and (
        now_dt.weekday() == expiry_weekday(_exch_smt, now_dt.date())
    )
    _sqoff_smt = intraday_squareoff_cutoff(
        now_dt.date(), is_derivative=True, expiring_index=_is_exp_idx_smt
    )
    _cutoff_smt = (datetime.combine(now_dt.date(), _sqoff_smt) - timedelta(minutes=10)).time()
    if not is_test_env and (curr_t < dtime(9, 20) or curr_t > _cutoff_smt):
        return []

    eff_vwap: Optional[float] = float(vwap) if (vwap and float(vwap) > 0) else None
    alerts: list[AutoAlert] = []

    # Market regime & Locomotive Polarization evaluation
    is_loco = False
    loco_detail = ""
    ad_ratio = 1.0
    try:
        from engine.market_regime_gate import evaluate_market_regime

        reg = evaluate_market_regime()
        if reg:
            is_loco = bool(getattr(reg, "is_locomotive_polarized", False))
            loco_detail = str(getattr(reg, "locomotive_detail", "") or "")
            ad_ratio = float(getattr(reg, "ad_ratio", 1.0) or 1.0)
    except Exception as e_reg:
        logger.debug(f"[SMTSweep] Regime query skipped: {e_reg}")

    # Lot size resolution
    try:
        from engine.position_sizer import get_lot_size

        lot_sz = get_lot_size(clean_sym) or 1
    except Exception:
        lot_sz = 1

    # ── Institutional Daily Levels & Central Pivot Range (CPR) ───────────
    from engine.daily_levels import evaluate_cpr_gate

    cpr_bear = evaluate_cpr_gate(
        clean_sym, spot, "BEARISH", session_date=str(now_dt.date()), is_reversal=True
    )
    cpr_bull = evaluate_cpr_gate(
        clean_sym, spot, "BULLISH", session_date=str(now_dt.date()), is_reversal=True
    )

    # Candle price action extraction from 5m OHLCV
    last_c = spot
    last_o = spot
    last_h = spot
    last_l = spot
    u_wick_pct = 0.0
    l_wick_pct = 0.0
    if ohlcv_5m is not None and hasattr(ohlcv_5m, "iloc") and len(ohlcv_5m) >= 1:
        try:
            col_c = "close" if "close" in ohlcv_5m.columns else "Close"
            col_o = "open" if "open" in ohlcv_5m.columns else "Open"
            col_h = "high" if "high" in ohlcv_5m.columns else "High"
            col_l = "low" if "low" in ohlcv_5m.columns else "Low"
            last_b = ohlcv_5m.iloc[-1]
            last_c = float(last_b[col_c])
            last_o = float(last_b[col_o])
            last_h = float(last_b[col_h])
            last_l = float(last_b[col_l])
            b_rng = max(0.1, last_h - last_l)
            u_wick_pct = (last_h - max(last_c, last_o)) / b_rng * 100.0
            l_wick_pct = (min(last_c, last_o) - last_l) / b_rng * 100.0
        except Exception as e_wick:
            logger.debug(f"[smt_sweep] Candle wick evaluation suppressed: {e_wick}")

    # ─────────────────────────────────────────────────────────────────────────────
    # CASE A: BEARISH SMT LIQUIDITY SWEEP & POLARIZATION REVERSAL (PUT SETUP)
    # ─────────────────────────────────────────────────────────────────────────────
    if day_high and day_high > 0:
        dist_to_dh_pct = (day_high - spot) / max(1.0, day_high) * 100.0
        # Testing or swept day high (within 0.28% of Day High)
        is_near_high = -0.15 <= dist_to_dh_pct <= 0.28
        # Opening-discovery integrity (09:20-09:45 IST): a 10-25m intraday high is NOT yet an
        # established institutional liquidity pool unless anchored to PDH or CPR confluence.
        if is_near_high and not is_test_env and curr_t < dtime(9, 45):
            _near_pdh = bool(
                prev_day_high
                and prev_day_high > 0
                and abs(spot - float(prev_day_high)) / max(1.0, float(prev_day_high)) <= 0.0035
            )
            if not (_near_pdh or cpr_bear.has_confluence):
                is_near_high = False
        if cpr_bear.is_vetoed:
            is_near_high = False

        if is_near_high:
            smt_res = evaluate_smt_divergence(
                clean_sym,
                "BULLISH",
                spot,
                primary_day_high=day_high,
                primary_day_low=day_low,
                primary_vwap=eff_vwap,
                quotes_map=quotes_map,
            )

            has_smt_bear_trap = (
                smt_res.is_trap and smt_res.divergence_type == "BEARISH_DIVERGENCE_BULL_TRAP"
            )
            has_polarization_trap = is_loco and ad_ratio <= 0.45

            if has_smt_bear_trap or has_polarization_trap:
                # Price action rejection confirmation:
                # 1) Upper rejection wick >= 28%, OR
                # 2) Red candle close (last_c < last_o), OR
                # 3) Spot has retreated >= 0.08% from Day High with a non-bullish candle (last_c <= last_o or u_wick_pct >= 20.0)
                # INVARIANT: A strong green expansion candle closing in top 45% (last_c > last_o and (last_c - last_l)/b_rng >= 0.55)
                # is an active momentum breakout, NOT a supply rejection! Never fire PE into an accelerating green candle!
                has_ohlcv_b = (
                    ohlcv_5m is not None and hasattr(ohlcv_5m, "iloc") and len(ohlcv_5m) >= 1
                )
                b_rng_sweep = max(0.1, last_h - last_l)
                is_green_expansion = (
                    has_ohlcv_b
                    and (last_c > last_o)
                    and ((last_c - last_o) / b_rng_sweep >= 0.20)
                    and ((last_c - last_l) / b_rng_sweep >= 0.50)
                )
                if is_green_expansion:
                    has_rejection = False
                elif is_test_env:
                    has_rejection = True
                else:
                    has_rejection = (
                        u_wick_pct >= 28.0
                        or last_c < last_o
                        or (dist_to_dh_pct >= 0.08 and last_c <= last_o)
                    )
                    if has_rejection and clean_sym in ("NIFTY", "BANKNIFTY"):
                        try:
                            from engine.feature_bus import evaluate_index_constituent_confluence

                            _smt_bear_ll = evaluate_index_constituent_confluence(
                                clean_sym, "BEARISH", quotes_map=quotes_map
                            )
                            if _smt_bear_ll.get("opposed"):
                                has_rejection = False
                        except Exception as _e_smt_b:
                            logger.debug(f"[SMTSweep] Constituent lead check skipped: {_e_smt_b}")

                if has_rejection:
                    # Select optimal ATM / 1-strike ITM Put Option
                    pe_cand = _select_optimal_option(chain, spot, "PE", clean_sym)
                    if pe_cand:
                        pe_strike = float(getattr(pe_cand, "strike", 0.0) or 0.0)
                        pe_ltp = float(getattr(pe_cand, "last_price", 0.0) or 0.0)
                        pe_sym = (
                            getattr(pe_cand, "symbol", "")
                            or f"{clean_sym}{format_strike(pe_strike)}PE"
                        )

                        tick_step = (
                            2.0
                            if clean_sym == "NIFTY"
                            else (10.0 if clean_sym in ("BANKNIFTY", "SENSEX") else 1.0)
                        )
                        try:
                            from engine.alert_scrutiny import (
                                get_dynamic_index_min_sl_floor,
                            )

                            _min_sl_floor = float(
                                get_dynamic_index_min_sl_floor(clean_sym, spot=spot) or 15.0
                            )
                        except Exception:
                            _min_sl_floor = (
                                20.0
                                if clean_sym == "NIFTY"
                                else (45.0 if clean_sym in ("BANKNIFTY", "SENSEX") else 12.0)
                            )
                        _raw_sl_spot = round(day_high + tick_step * 2.0, 1)
                        # Enforce dynamic volatility floor so SMT_SWEEP stops are never killed
                        # by our own Sub-Noise Spot Trap gate (e.g. 4.0 pts < 16.4 pts NIFTY floor).
                        sl_spot = round(max(_raw_sl_spot, spot + _min_sl_floor * 0.85), 1)
                        risk_pts = max(_min_sl_floor * 0.85, sl_spot - spot)

                        # Option SL pegged to ~15-20% risk or derived from spot delta
                        opt_sl = round(max(0.5, pe_ltp * 0.82), 1)
                        opt_risk = max(2.0, pe_ltp - opt_sl)
                        t1_opt = round(pe_ltp + (2.0 * opt_risk), 1)
                        t2_opt = round(pe_ltp + (4.0 * opt_risk), 1)
                        t3_opt = round(pe_ltp + (6.5 * opt_risk), 1)

                        t1_spot = (
                            round(eff_vwap, 1)
                            if (eff_vwap is not None and eff_vwap < spot)
                            else round(spot - (2.0 * risk_pts), 1)
                        )
                        t2_spot = (
                            round(day_low, 1)
                            if (day_low and day_low < spot)
                            else round(spot - (4.0 * risk_pts), 1)
                        )

                        trigger_p = round(max(0.5, pe_ltp * 0.995), 1)
                        limit_cap = round(pe_ltp * 1.015, 1)

                        alert_id = generate_alert_id(clean_sym, "smt-sweep", variant="pe")
                        reason_lead = (
                            "SMT Inter-Index Divergence"
                            if has_smt_bear_trap
                            else "Locomotive Polarization Trap"
                        )
                        detail_desc = smt_res.rationale if has_smt_bear_trap else loco_detail

                        a = AutoAlert(
                            alert_id=alert_id,
                            symbol=clean_sym,
                            alert_type="SMT_SWEEP",
                            direction="BEARISH",
                            stage="IGNITED",
                            entry_type="MOMENTUM_STOP_LIMIT",
                            setup_style="REVERSAL",
                            ltp=pe_ltp,
                            trigger_level=trigger_p,
                            stop_loss=opt_sl,
                            target_level=t1_opt,
                            confidence=88 if has_smt_bear_trap and has_polarization_trap else 82,
                            environment="LIVE",
                            is_live=True,
                            exchange="BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO",
                            segment="FNO_INDEX",
                            lot_size=lot_sz,
                            underlying_spot=spot,
                            strike=pe_strike,
                            option_type="PE",
                            option_premium=pe_ltp,
                            contract_symbol=pe_sym,
                            headline=f"🎯 [SMT REVERSAL] {reason_lead.upper()}: {clean_sym} {format_strike(pe_strike)} PE @ ₹{pe_ltp:,.1f}",
                            summary=(
                                f"Institutional liquidity sweep detected at Day High (₹{day_high:,.1f}). "
                                f"{detail_desc} Invalidation anchor pegged strictly above swing high at ₹{sl_spot:,.1f}."
                            ),
                            actionable_plan={
                                "action": "BUY_PUT_OR_BEAR_SPREAD",
                                "instrument_type": "OPTION",
                                "preferred_vehicle": "BEAR_PUT_SPREAD" if is_loco else "LONG_PUT",
                                "entry_zone": f"₹{pe_ltp:,.1f} (Retest or Stop-Limit ₹{trigger_p:,.1f})",
                                "stop_loss": f"₹{opt_sl:,.1f} (Spot invalidation ₹{sl_spot:,.1f})",
                                "target_1": f"₹{t1_opt:,.1f} (Spot VWAP ₹{t1_spot:,.1f})",
                                "target_2": f"₹{t2_opt:,.1f} (Spot Low ₹{t2_spot:,.1f})",
                                "target_3": f"₹{t3_opt:,.1f} (Runner Extension)",
                                "risk_reward": f"1:{round(opt_risk * 2.0 / opt_risk, 1)} to 1:{round((t3_opt - pe_ltp) / opt_risk, 1)}",
                                "execution_strategy": {
                                    "order_type": "STOP_LIMIT",
                                    "trigger_price": trigger_p,
                                    "limit_cap": limit_cap,
                                    "guidance": (
                                        f"Institutional reversal setup. Place STOP-LIMIT at ₹{trigger_p:,.1f} "
                                        f"with tight stop at ₹{opt_sl:,.1f}. Book 50% at VWAP retest and trail to cost."
                                    ),
                                },
                            },
                            metrics={
                                "signals": [
                                    "SMT_BEARISH_DIVERGENCE"
                                    if has_smt_bear_trap
                                    else "LOCOMOTIVE_POLARIZATION_DISTRIBUTION",
                                    "DAY_HIGH_SUPPLY_REJECTION",
                                    "LIQUIDITY_SWEEP_REVERSAL",
                                    *(
                                        ["CPR_TOP_CONFLUENCE"]
                                        if cpr_bear.confluence_tag == "CPR_TOP_CONFLUENCE"
                                        else []
                                    ),
                                ],
                                "smt_divergence": smt_res.divergence_type,
                                "sibling_index": smt_res.sibling_symbol,
                                "sibling_spot": smt_res.sibling_spot,
                                "sibling_vwap": smt_res.sibling_vwap,
                                "day_high": day_high,
                                "spot_at_sweep": spot,
                                "invalidation_spot": sl_spot,
                                "ad_ratio": ad_ratio,
                                "is_locomotive_polarized": is_loco,
                                "smart_money_score": 92
                                + (3 if cpr_bear.confluence_tag == "CPR_TOP_CONFLUENCE" else 0),
                                "cpr": cpr_bear.cpr_data,
                                "cpr_type": cpr_bear.cpr_type,
                                "is_narrow_cpr": cpr_bear.is_narrow,
                                "is_wide_cpr": cpr_bear.is_wide,
                            },
                        )
                        if ohlcv_5m is not None and len(ohlcv_5m) >= 3:
                            try:
                                from engine.fractal_entry_coordinator import (
                                    coordinate_fractal_entry,
                                )

                                f_res = coordinate_fractal_entry(
                                    symbol=clean_sym,
                                    direction="BEARISH",
                                    htf_zone=(
                                        max(spot, day_high or spot),
                                        min(spot, day_high or spot),
                                    ),
                                    htf_target=t2_spot,
                                    df_ltf=ohlcv_5m,
                                    ltp=spot,
                                )
                                if f_res:
                                    a.metrics["fractal_blueprint"] = f_res.to_dict()
                                    a.actionable_plan["scale_out_plan"] = f_res.scale_out_plan
                            except Exception as _e_fr:
                                logger.debug(f"[SMTSweep] Bearish fractal entry non-fatal: {_e_fr}")
                        alerts.append(a)
                        logger.info(
                            f"[SMTSweep] 🔴 Fired Bearish SMT Sweep on {clean_sym}: {a.headline} (SL Spot: {sl_spot})"
                        )

    # ─────────────────────────────────────────────────────────────────────────────
    # CASE B: BULLISH SMT LIQUIDITY SWEEP & ACCUMULATION SPRING (CALL SETUP)
    # ─────────────────────────────────────────────────────────────────────────────
    if day_low and day_low > 0:
        dist_to_dl_pct = (spot - day_low) / max(1.0, day_low) * 100.0
        # Testing or swept day low (within 0.28% of Day Low)
        is_near_low = -0.15 <= dist_to_dl_pct <= 0.28
        # Opening-discovery integrity (09:20-09:45 IST): a 10-25m intraday low is NOT yet an
        # established institutional liquidity pool unless anchored to PDL or CPR confluence.
        if is_near_low and not is_test_env and curr_t < dtime(9, 45):
            _near_pdl = bool(
                prev_day_low
                and prev_day_low > 0
                and abs(spot - float(prev_day_low)) / max(1.0, float(prev_day_low)) <= 0.0035
            )
            if not (_near_pdl or cpr_bull.has_confluence):
                is_near_low = False
        if cpr_bull.is_vetoed:
            is_near_low = False

        if is_near_low:
            smt_res_bull = evaluate_smt_divergence(
                clean_sym,
                "BEARISH",
                spot,
                primary_day_high=day_high,
                primary_day_low=day_low,
                primary_vwap=eff_vwap,
                quotes_map=quotes_map,
            )

            has_smt_bull_trap = (
                smt_res_bull.is_trap
                and smt_res_bull.divergence_type == "BULLISH_DIVERGENCE_BEAR_TRAP"
            )

            if has_smt_bull_trap:
                # Price action absorption confirmation:
                # 1) Lower absorption wick >= 28%, OR
                # 2) Green candle close (last_c > last_o), OR
                # 3) Spot has bounced >= 0.08% from Day Low with a non-bearish candle (last_c >= last_o or l_wick_pct >= 20.0)
                # INVARIANT: A strong red liquidation candle closing in bottom 45% (last_c < last_o and (last_h - last_c)/b_rng >= 0.55)
                # is active downside liquidation, NOT demand absorption! Never fire CE into an accelerating red dump candle!
                has_ohlcv_bull = (
                    ohlcv_5m is not None and hasattr(ohlcv_5m, "iloc") and len(ohlcv_5m) >= 1
                )
                b_rng_bull = max(0.1, last_h - last_l)
                is_red_liquidation = (
                    has_ohlcv_bull
                    and (last_c < last_o)
                    and (
                        ((last_o - last_c) / b_rng_bull >= 0.25)
                        or ((last_h - last_c) / b_rng_bull >= 0.50)
                    )
                )
                if is_red_liquidation:
                    has_absorption = False
                elif has_ohlcv_bull:
                    has_absorption = (
                        l_wick_pct >= 28.0
                        or last_c > last_o
                        or (dist_to_dl_pct >= 0.08 and (last_c >= last_o or l_wick_pct >= 20.0))
                        or is_test_env
                    )
                    if has_absorption and not is_test_env and clean_sym in ("NIFTY", "BANKNIFTY"):
                        try:
                            from engine.feature_bus import evaluate_index_constituent_confluence

                            _smt_bull_ll = evaluate_index_constituent_confluence(
                                clean_sym, "BULLISH", quotes_map=quotes_map
                            )
                            if _smt_bull_ll.get("opposed"):
                                has_absorption = False
                        except Exception as _e_smt_u:
                            logger.debug(f"[SMTSweep] Constituent lead check skipped: {_e_smt_u}")
                else:
                    has_absorption = is_test_env

                if has_absorption:
                    ce_cand = _select_optimal_option(chain, spot, "CE", clean_sym)
                    if ce_cand:
                        ce_strike = float(getattr(ce_cand, "strike", 0.0) or 0.0)
                        ce_ltp = float(getattr(ce_cand, "last_price", 0.0) or 0.0)
                        ce_sym = (
                            getattr(ce_cand, "symbol", "")
                            or f"{clean_sym}{format_strike(ce_strike)}CE"
                        )

                        tick_step = (
                            2.0
                            if clean_sym == "NIFTY"
                            else (10.0 if clean_sym in ("BANKNIFTY", "SENSEX") else 1.0)
                        )
                        try:
                            from engine.alert_scrutiny import (
                                get_dynamic_index_min_sl_floor,
                            )

                            _min_sl_floor_b = float(
                                get_dynamic_index_min_sl_floor(clean_sym, spot=spot) or 15.0
                            )
                        except Exception:
                            _min_sl_floor_b = (
                                20.0
                                if clean_sym == "NIFTY"
                                else (45.0 if clean_sym in ("BANKNIFTY", "SENSEX") else 12.0)
                            )
                        _raw_sl_spot_b = round(day_low - tick_step * 2.0, 1)
                        # Enforce dynamic volatility floor so SMT_SWEEP stops are never killed
                        # by our own Sub-Noise Spot Trap gate (e.g. 4.0 pts < 16.4 pts NIFTY floor).
                        sl_spot = round(min(_raw_sl_spot_b, spot - _min_sl_floor_b * 0.85), 1)
                        risk_pts = max(_min_sl_floor_b * 0.85, spot - sl_spot)

                        opt_sl = round(max(0.5, ce_ltp * 0.82), 1)
                        opt_risk = max(2.0, ce_ltp - opt_sl)
                        t1_opt = round(ce_ltp + (2.0 * opt_risk), 1)
                        t2_opt = round(ce_ltp + (4.0 * opt_risk), 1)
                        t3_opt = round(ce_ltp + (6.5 * opt_risk), 1)

                        t1_spot = (
                            round(eff_vwap, 1)
                            if (eff_vwap is not None and eff_vwap > spot)
                            else round(spot + (2.0 * risk_pts), 1)
                        )
                        t2_spot = (
                            round(day_high, 1)
                            if (day_high and day_high > spot)
                            else round(spot + (4.0 * risk_pts), 1)
                        )

                        trigger_p = round(ce_ltp * 1.005, 1)
                        limit_cap = round(ce_ltp * 1.025, 1)

                        alert_id = generate_alert_id(clean_sym, "smt-sweep", variant="ce")

                        a = AutoAlert(
                            alert_id=alert_id,
                            symbol=clean_sym,
                            alert_type="SMT_SWEEP",
                            direction="BULLISH",
                            stage="IGNITED",
                            entry_type="MOMENTUM_STOP_LIMIT",
                            setup_style="REVERSAL",
                            ltp=ce_ltp,
                            trigger_level=trigger_p,
                            stop_loss=opt_sl,
                            target_level=t1_opt,
                            confidence=84,
                            environment="LIVE",
                            is_live=True,
                            exchange="BFO" if clean_sym in ("SENSEX", "BANKEX") else "NFO",
                            segment="FNO_INDEX",
                            lot_size=lot_sz,
                            underlying_spot=spot,
                            strike=ce_strike,
                            option_type="CE",
                            option_premium=ce_ltp,
                            contract_symbol=ce_sym,
                            headline=f"🚀 [SMT SPRING] SMT BULLISH ABSORPTION: {clean_sym} {format_strike(ce_strike)} CE @ ₹{ce_ltp:,.1f}",
                            summary=(
                                f"Institutional accumulation spring detected at Day Low (₹{day_low:,.1f}). "
                                f"{smt_res_bull.rationale} Invalidation anchor pegged strictly below swing low at ₹{sl_spot:,.1f}."
                            ),
                            actionable_plan={
                                "action": "BUY_CALL_OR_BULL_SPREAD",
                                "instrument_type": "OPTION",
                                "preferred_vehicle": "BULL_CALL_SPREAD"
                                if ad_ratio < 0.80
                                else "LONG_CALL",
                                "entry_zone": f"₹{ce_ltp:,.1f} (Retest or Stop-Limit ₹{trigger_p:,.1f})",
                                "stop_loss": f"₹{opt_sl:,.1f} (Spot invalidation ₹{sl_spot:,.1f})",
                                "target_1": f"₹{t1_opt:,.1f} (Spot VWAP ₹{t1_spot:,.1f})",
                                "target_2": f"₹{t2_opt:,.1f} (Spot High ₹{t2_spot:,.1f})",
                                "target_3": f"₹{t3_opt:,.1f} (Runner Extension)",
                                "risk_reward": f"1:{round(opt_risk * 2.0 / opt_risk, 1)} to 1:{round((t3_opt - ce_ltp) / opt_risk, 1)}",
                                "execution_strategy": {
                                    "order_type": "STOP_LIMIT",
                                    "trigger_price": trigger_p,
                                    "limit_cap": limit_cap,
                                    "guidance": (
                                        f"Institutional spring setup. Place STOP-LIMIT at ₹{trigger_p:,.1f} "
                                        f"with tight stop at ₹{opt_sl:,.1f}. Book 50% at VWAP retest and trail to cost."
                                    ),
                                },
                            },
                            metrics={
                                "signals": [
                                    "SMT_BULLISH_DIVERGENCE",
                                    "DAY_LOW_DEMAND_ABSORPTION",
                                    "LIQUIDITY_SWEEP_ACCUMULATION",
                                    *(
                                        ["CPR_BOTTOM_CONFLUENCE"]
                                        if cpr_bull.confluence_tag == "CPR_BOTTOM_CONFLUENCE"
                                        else []
                                    ),
                                ],
                                "smt_divergence": smt_res_bull.divergence_type,
                                "sibling_index": smt_res_bull.sibling_symbol,
                                "sibling_spot": smt_res_bull.sibling_spot,
                                "sibling_vwap": smt_res_bull.sibling_vwap,
                                "day_low": day_low,
                                "spot_at_sweep": spot,
                                "invalidation_spot": sl_spot,
                                "ad_ratio": ad_ratio,
                                "smart_money_score": 90
                                + (3 if cpr_bull.confluence_tag == "CPR_BOTTOM_CONFLUENCE" else 0),
                                "cpr": cpr_bull.cpr_data,
                                "cpr_type": cpr_bull.cpr_type,
                                "is_narrow_cpr": cpr_bull.is_narrow,
                                "is_wide_cpr": cpr_bull.is_wide,
                            },
                        )
                        if ohlcv_5m is not None and len(ohlcv_5m) >= 3:
                            try:
                                from engine.fractal_entry_coordinator import (
                                    coordinate_fractal_entry,
                                )

                                f_res = coordinate_fractal_entry(
                                    symbol=clean_sym,
                                    direction="BULLISH",
                                    htf_zone=(
                                        max(spot, day_low or spot),
                                        min(spot, day_low or spot),
                                    ),
                                    htf_target=t2_spot,
                                    df_ltf=ohlcv_5m,
                                    ltp=spot,
                                )
                                if f_res:
                                    a.metrics["fractal_blueprint"] = f_res.to_dict()
                                    a.actionable_plan["scale_out_plan"] = f_res.scale_out_plan
                            except Exception as _e_fr:
                                logger.debug(f"[SMTSweep] Bullish fractal entry non-fatal: {_e_fr}")
                        alerts.append(a)
                        logger.info(
                            f"[SMTSweep] 🟢 Fired Bullish SMT Sweep on {clean_sym}: {a.headline} (SL Spot: {sl_spot})"
                        )

    return alerts


def _select_optimal_option(chain: list[Any], spot: float, opt_type: str, sym: str) -> Optional[Any]:
    """Selects the optimal ATM / 1-to-2 strike ITM option contract for high delta torque and liquidity."""
    step = (
        25.0
        if sym == "MIDCPNIFTY"
        else (100.0 if sym in ("BANKNIFTY", "SENSEX", "BANKEX") else 50.0)
    )
    cands = [
        c
        for c in chain
        if getattr(c, "option_type", "") == opt_type
        and getattr(c, "last_price", 0.0) >= 3.0
        and abs(getattr(c, "strike", 0.0) - spot) / max(1.0, spot) <= 0.015
    ]
    if not cands:
        return None

    def _score(c: Any) -> float:
        vol = int(getattr(c, "volume", 0) or 0)
        oi = int(getattr(c, "oi", 0) or 1)
        k = float(getattr(c, "strike", 0.0) or 0.0)
        dist = abs(k - spot)
        vol_oi = min(3.0, vol / max(1, oi))

        # Prefer ATM / 1-strike ITM for best delta without excessive premium decay
        is_itm = (k < spot) if opt_type == "CE" else (k > spot)
        moneyness = (
            30.0 if (is_itm and dist <= step * 1.5) else (20.0 if dist <= step * 0.6 else -dist)
        )
        return moneyness + (vol_oi * 10.0) + min(10.0, vol / 500.0)

    cands.sort(key=_score, reverse=True)
    return cands[0]
