"""engine/detectors/gamma_blast_side.py — Unified Parameterized CE/PE Gamma Blast Evaluator.

Eliminates the mirrored ~900-line CE/PE duplication inside ``gamma_blast.py`` while
guaranteeing strict directional symmetry and preserving every patch hook, conviction rule,
and liquidity/physical-delivery safeguard.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, time as _dtime
from typing import Any, Callable, Literal, Optional

from config.constants import FNO_INDEX_ROOTS
from engine.alert_expiry import classify_expiry_type
from engine.alert_identity import generate_alert_id
from engine.alert_model import AutoAlert
from market.instruments import format_strike

logger = logging.getLogger(__name__)


def _sort_side_contracts(
    contracts: list[Any],
    *,
    is_index: bool,
    spot: float,
    clean_sym: str,
    now_dt: datetime,
) -> None:
    """Sort candidate strikes in-place by institutional liquidity/delta quality."""
    if is_index:
        from engine.detectors.index_directional_core import score_index_option_contract_quality
        from market.fyers_screener_funnel import get_cached_screener_symbol_context

        hot_set = {
            str(h or "").upper().split(":")[-1]
            for h in (get_cached_screener_symbol_context(clean_sym).get("hot_contracts") or [])
        }
        contracts.sort(
            key=lambda c_cand: (
                score_index_option_contract_quality(
                    c_cand, spot=spot, clean_sym=clean_sym, now_dt=now_dt
                )
                + (
                    10.0
                    if str(getattr(c_cand, "symbol", "") or "").upper().split(":")[-1] in hot_set
                    else 0.0
                )
            ),
            reverse=True,
        )
    else:
        contracts.sort(
            key=lambda c_cand: (
                abs(float(getattr(c_cand, "strike", 0.0) or 0.0) - spot),
                -int(getattr(c_cand, "volume", 0) or 0),
            )
        )


def _min_liquidity_thresholds(
    *, is_index: bool, is_opening_drive: bool, clean_sym: str, lot_sz: int
) -> tuple[int, int, int, int, int]:
    """Return (min_strike_oi, min_abs_oi_change, min_volume, min_exp_oi_chg, min_turnover_vol)."""
    if not is_index and lot_sz > 1:
        return (
            150 if is_opening_drive else 100,
            30 if is_opening_drive else 20,
            120 if is_opening_drive else 50,
            80 * lot_sz,
            150 * lot_sz,
        )
    if clean_sym in ("SENSEX", "BANKEX"):
        return (
            500 if is_opening_drive else 800,
            60 if is_opening_drive else 100,
            400 if is_opening_drive else 1000,
            300,
            1200,
        )
    if clean_sym == "MIDCPNIFTY":
        return (
            1000 if is_opening_drive else 2000,
            60 if is_opening_drive else 120,
            600 if is_opening_drive else 1500,
            400,
            2500,
        )
    if clean_sym == "FINNIFTY":
        return (
            3000 if is_opening_drive else 5000,
            300 if is_opening_drive else 600,
            1200 if is_opening_drive else 3000,
            2000,
            5000,
        )
    return (
        8000 if is_opening_drive else 12000,
        1200 if is_opening_drive else 2500,
        2500 if is_opening_drive else 8000,
        8000,
        12000,
    )


def evaluate_gamma_side(
    side: Literal["CE", "PE"],
    *,
    contracts: list[Any],
    underlying: str,
    clean_sym: str,
    spot: float,
    effective_vwap: float,
    day_high: Optional[float],
    day_low: Optional[float],
    prev_day_high: Optional[float],
    prev_day_low: Optional[float],
    now_dt: datetime,
    now_iso: str,
    phase_slot: str,
    is_opening_drive: bool,
    is_test_env: bool,
    is_index: bool,
    lot_sz: int,
    opt_exchange: str,
    vix_val: Optional[float],
    is_high_iv_risk: bool,
    high_vix_tag: str,
    net_gex: float,
    gamma_regime: str,
    gex_flip_strike: float,
    is_acceleration_zone: bool,
    pdl_sweep_active: bool,
    pdh_sweep_active: bool,
    near_pdl: bool,
    near_pdh: bool,
    near_wall_suppressed: bool,
    cpr_data: dict[str, Any],
    cpr_gate: Any,
    is_narrow_cpr: bool,
    is_wide_cpr: bool,
    max_side_oi_strike: float,
    max_side_oi_val: int,
    max_side_oi_chg: int,
    quotes_map: Optional[dict[str, Any]],
    snapshot_cache: Any,
    conviction_fn: Callable[..., int],
    resolve_ltp_fn: Callable[..., float],
    time_fn: Callable[[], float] = time.time,
) -> list[AutoAlert]:
    """Evaluate either CE (bullish) or PE (bearish) option contracts with strict symmetry."""
    is_ce = side == "CE"
    direction = "BULLISH" if is_ce else "BEARISH"
    tp_dir = "BUY" if is_ce else "SELL"
    opt_name = "Call" if is_ce else "Put"
    wall_role = "resistance" if is_ce else "support"
    tag = f"[GammaBlast {side}]"
    own_sweep = pdl_sweep_active if is_ce else pdh_sweep_active
    own_near_boost = near_pdl if is_ce else near_pdh
    own_boost_lvl = prev_day_low if is_ce else prev_day_high
    opp_wall_lvl = prev_day_high if is_ce else prev_day_low
    opp_wall_lbl = "PDH" if is_ce else "PDL"

    _sort_side_contracts(
        contracts, is_index=is_index, spot=spot, clean_sym=clean_sym, now_dt=now_dt
    )
    alerts: list[AutoAlert] = []
    max_otm = 0.8 if is_index else 1.5
    max_itm = 0.25 if is_index else 0.8

    for c in contracts:
        strike = getattr(c, "strike", 0.0)
        strike_diff_pct = ((strike - spot) / spot) * 100.0
        # Signed OTM distance: >0 means OTM for both CE and PE
        otm_pct = strike_diff_pct if is_ce else -strike_diff_pct
        if not (-max_itm <= otm_pct <= max_otm):
            continue

        oi = getattr(c, "oi", 0)
        oi_change = getattr(c, "oi_change", 0)
        volume = getattr(c, "volume", 0)
        opt_ltp = getattr(c, "last_price", 0.0)
        contract_sym = getattr(c, "symbol", f"{underlying}{format_strike(strike)}{side}")

        if not is_index and lot_sz > 1:
            c_oi = (oi / lot_sz) if oi > lot_sz * 2.5 else oi
            c_vol = (volume / lot_sz) if volume > lot_sz * 2.5 else volume
            c_oi_chg = (
                (abs(oi_change) / lot_sz) if abs(oi_change) > lot_sz * 2.5 else abs(oi_change)
            )
        else:
            c_oi = oi
            c_vol = volume
            c_oi_chg = abs(oi_change)

        min_strike_oi, min_abs_oi_change, min_volume, min_exp_oi_chg, min_turnover_vol = (
            _min_liquidity_thresholds(
                is_index=is_index,
                is_opening_drive=is_opening_drive,
                clean_sym=clean_sym,
                lot_sz=lot_sz,
            )
        )

        # Momentum volume relaxation (09:25-09:45 IST)
        pchange_pre = float(getattr(c, "pchange", 0.0) or 0.0)
        oi_change_pre = int(getattr(c, "oi_change", 0) or 0)
        t_cur = now_dt.time()
        if (
            is_index
            and not is_opening_drive
            and _dtime(9, 25) <= t_cur <= _dtime(9, 45)
            and pchange_pre >= 10.0
            and oi_change_pre != 0
            and min_volume > 5000
        ):
            min_volume = 5000

        if c_oi < min_strike_oi or c_vol < min_volume:
            continue

        vol_oi_ratio = round(volume / max(1, oi), 2)
        oi_chg_pct = (
            round((oi_change / max(1, oi - oi_change)) * 100.0, 1) if (oi - oi_change) > 0 else 0.0
        )
        pchange = pchange_pre
        exp_date = getattr(c, "expiry", "") or None
        is_phys_week = False
        if exp_date:
            try:
                exp_str = str(exp_date).split("T")[0].strip()
                exp_dt = None
                for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y"):
                    try:
                        exp_dt = datetime.strptime(exp_str, fmt).date()
                        break
                    except ValueError:
                        continue
                if exp_dt:
                    dte_days = (exp_dt - now_dt.date()).days
                    max_gamma_dte = (
                        8 if (is_index and clean_sym == "NIFTY") else (12 if is_index else 45)
                    )
                    if dte_days > max_gamma_dte:
                        continue
                    if not is_test_env and dte_days == 0 and now_dt.hour >= 13:
                        is_hero_unwind = (
                            oi_change < 0 and abs(oi_chg_pct) >= 15.0 and vol_oi_ratio >= 2.0
                        )
                        if otm_pct > 0.05 and not (is_hero_unwind and otm_pct <= 0.35):
                            continue
                    if not is_test_env and is_index and dte_days <= 2 and otm_pct > 0.25:
                        logger.debug(
                            f"{tag} Rejected {contract_sym}: Far OTM ({strike_diff_pct:.2f}%) "
                            f"on near-expiry contract ({dte_days} DTE) — delta/theta decay trap."
                        )
                        continue
            except Exception as exc_exp:
                logger.debug(f"{tag} Expiry parse note: {exc_exp}")

            if not is_index:
                try:
                    from engine.alert_expiry import is_monthly_physical_expiry_week

                    is_phys_week = is_monthly_physical_expiry_week(
                        str(exp_date), symbol=clean_sym, ref_dt=now_dt
                    )
                except Exception:
                    is_phys_week = False

        if is_phys_week and not is_index:
            logger.debug(
                f"{tag} Strictly vetoed {contract_sym}: Near-month stock option in SEBI physical delivery expiry week"
            )
            continue

        now_ts = time_fn()
        c_key = f"{underlying}_{format_strike(strike)}_{side}"
        prior_snap = snapshot_cache.get(c_key)
        snapshot_cache[c_key] = (now_ts, oi, volume)

        short_term_unwind = False
        if prior_snap:
            p_ts, p_oi, _ = prior_snap
            dt_sec = max(1.0, now_ts - p_ts)
            if dt_sec <= 300.0:
                unwind_rate = ((oi - p_oi) / dt_sec) * 60.0
                if (is_index and unwind_rate <= -1000) or (not is_index and unwind_rate <= -50):
                    short_term_unwind = True

        has_gamma_pchange = pchange >= 12.0 and volume >= (4000 if is_index else 200)
        is_high_volume_expansion = (
            vol_oi_ratio >= 1.8 and volume >= (8000 if is_index else 500) and pchange >= 4.5
        )
        if (
            c_oi_chg > 0
            and c_oi_chg < min_abs_oi_change
            and not has_gamma_pchange
            and not is_high_volume_expansion
            and not short_term_unwind
        ):
            continue
        if (
            c_oi_chg == 0
            and not short_term_unwind
            and not has_gamma_pchange
            and not is_high_volume_expansion
        ):
            continue

        # Institutional Writer Defense Gate (OTM expanding OI)
        if is_index and otm_pct > 0.15 and oi_change > 0:
            logger.debug(
                f"{tag} Rejected {contract_sym}: OTM {opt_name} ({strike_diff_pct:+.2f}%) with expanding OI "
                f"(ΔOI: +{oi_change:,}) represents institutional {wall_role} writing."
            )
            continue

        # Single-Stock F&O Writer Defense Gate
        if not is_index and oi_change > 0:
            wrong_vwap_side = (spot < effective_vwap) if is_ce else (spot > effective_vwap)
            if wrong_vwap_side:
                logger.debug(
                    f"{tag} Rejected {contract_sym}: Stock {clean_sym} on wrong side of VWAP "
                    f"with expanding {opt_name} OI (ΔOI: +{oi_change:,})."
                )
                continue
            no_vwap_break = (
                (spot < effective_vwap * 1.002) if is_ce else (spot > effective_vwap * 0.998)
            )
            if otm_pct > 0.35 and no_vwap_break:
                logger.debug(
                    f"{tag} Rejected {contract_sym}: Stock {clean_sym} OTM {opt_name} "
                    f"without VWAP breakout momentum represents {wall_role} writing."
                )
                continue

        is_oi_shedding = (
            oi_change < 0
            and (oi_chg_pct <= -6.0 or abs(oi_change) >= (8000 if is_opening_drive else 15000))
        ) or short_term_unwind
        is_gamma_expansion = (
            (
                oi_change > 0
                and abs(oi_change) >= min_exp_oi_chg
                and vol_oi_ratio >= (0.75 if is_opening_drive else 0.90)
                and (pchange >= 4.0 or is_high_volume_expansion)
            )
            or (pchange >= 12.0 and volume >= (min_volume if is_index else (60 * lot_sz)))
            or is_high_volume_expansion
        )
        is_high_turnover = (
            vol_oi_ratio >= (0.80 if is_opening_drive else 1.4) or volume >= min_turnover_vol
        )

        # Strict VWAP alignment + symmetric opening-drive sweep guard
        _sweep_vwap_allowed = (not is_index) or (now_dt.hour > 9 or now_dt.minute >= 45)
        if is_ce:
            spot_vwap_ok = spot >= (effective_vwap * (1.0 if is_index else 0.998))
            if own_sweep and not spot_vwap_ok and _sweep_vwap_allowed:
                spot_vwap_ok = True
        else:
            spot_vwap_ok = spot <= (effective_vwap * (1.0 if is_index else 1.002))
            if own_sweep and not spot_vwap_ok and _sweep_vwap_allowed:
                spot_vwap_ok = True

        # VWAP overextension filter (dynamic cap on momentum/flush)
        ext_pct = (
            ((spot - effective_vwap) if is_ce else (effective_vwap - spot)) / effective_vwap * 100.0
            if effective_vwap > 0
            else 0.0
        )
        is_full_flush = vol_oi_ratio >= 3.0 or (
            pchange >= 25.0 and volume >= (15000 if is_index else 400)
        )
        is_momentum = vol_oi_ratio >= 2.0 or (
            pchange >= 15.0 and volume >= (8000 if is_index else 200)
        )
        ext_cap = 2.0 if is_full_flush else (1.2 if is_momentum else 0.65)
        if ext_pct > ext_cap:
            logger.debug(f"{tag} Rejected {contract_sym}: Extended {ext_pct:.2f}% > cap {ext_cap}%")
            continue

        if near_wall_suppressed:
            logger.debug(
                f"{tag} Suppressed {contract_sym}: Spot ₹{spot:,.1f} within 0.25% of {opp_wall_lbl} "
                f"₹{(opp_wall_lvl or 0.0):,.1f}"
            )
            continue

        if not is_test_env and cpr_gate and cpr_gate.is_vetoed:
            logger.debug(f"{tag} Suppressed {contract_sym}: {cpr_gate.veto_reason}.")
            continue

        # Unified Day High/Low collision check (consistent order on both CE and PE)
        if day_high and day_low and ((day_high - day_low) / max(1.0, spot)) >= 0.003:
            approaching_extreme = (spot < day_high) if is_ce else (spot > day_low)
            dist_ext_pct = (
                ((day_high - spot) if is_ce else (spot - day_low)) / spot * 100.0
                if approaching_extreme
                else 999.0
            )
            if approaching_extreme and dist_ext_pct < 0.15:
                is_pm_press = (
                    now_dt.hour >= 13
                    and (is_oi_shedding or short_term_unwind or vol_oi_ratio >= 1.20)
                    and spot_vwap_ok
                )
                if not (
                    is_high_volume_expansion or pchange >= 8.0 or vol_oi_ratio >= 1.5 or is_pm_press
                ):
                    continue

        if is_index:
            try:
                from engine.daily_levels import get_daily_levels

                dl = get_daily_levels(clean_sym)
                if dl and dl.camarilla:
                    if is_ce:
                        h4 = float(dl.camarilla.get("h4", 0.0) or 0.0)
                        if h4 > 0 and (h4 * 0.9975) <= spot <= (h4 * 1.002):
                            continue
                    else:
                        l4 = float(dl.camarilla.get("l4", 0.0) or 0.0)
                        if l4 > 0 and (l4 * 0.998) <= spot <= (l4 * 1.0025):
                            continue
            except Exception as exc_dl:
                logger.debug(f"{tag} Camarilla check skipped for {contract_sym}: {exc_dl}")
            try:
                from market.fyers_tbt_manager import fyers_tbt_manager, resolve_tradable_tbt_symbol

                fut_sym = resolve_tradable_tbt_symbol(clean_sym)
                tbt_depth = (
                    fyers_tbt_manager.get_50_depth(fut_sym)
                    if getattr(fyers_tbt_manager, "is_connected", False)
                    else None
                )
                if tbt_depth and tbt_depth.get("status") not in ("UNAVAILABLE", None):
                    obi_50 = float(tbt_depth.get("obi_50", 0.0) or 0.0)
                    opp_wall_flag = (
                        "fortress_ask_wall_confirmed" if is_ce else "fortress_bid_wall_confirmed"
                    )
                    if (is_ce and obi_50 <= -0.20) or (not is_ce and obi_50 >= 0.20):
                        continue
                    if tbt_depth.get(opp_wall_flag):
                        continue
            except Exception as exc_tbt:
                logger.debug(f"{tag} TBT depth check skipped for {contract_sym}: {exc_tbt}")

        # Major OI Wall interaction
        is_wall_breakout = False
        if max_side_oi_strike > 0 and max_side_oi_val > 0:
            dist_wall_pct = (
                ((max_side_oi_strike - spot) if is_ce else (spot - max_side_oi_strike))
                / spot
                * 100.0
            )
            if -0.10 <= dist_wall_pct <= 0.35:
                if max_side_oi_chg >= 0 and vol_oi_ratio < 2.0 and not own_sweep:
                    continue
                if max_side_oi_chg < 0:
                    is_wall_breakout = True

        # Bid-Ask Spread & Liquidity Gate
        from market.options import audit_option_liquidity

        liq_audit = audit_option_liquidity(c, underlying=underlying, lot_size=lot_sz)
        spread_pct = liq_audit.get("bid_ask_spread_pct")
        max_allowed_spread = 1.8 if is_index else 3.0
        if spread_pct is not None and spread_pct > max_allowed_spread:
            is_explosive_turnover = vol_oi_ratio >= 2.5 and volume >= (
                20000 if is_index else (300 * lot_sz)
            )
            is_ignited_unwind = vol_oi_ratio >= 1.8 and oi_change < 0 and abs(oi_chg_pct) >= 15.0
            if not (is_explosive_turnover or is_ignited_unwind or own_sweep):
                continue

        if not ((is_oi_shedding or is_gamma_expansion) and is_high_turnover and spot_vwap_ok):
            continue

        is_ignited = (
            (vol_oi_ratio >= 2.0 and oi_chg_pct <= -15.0)
            or (
                is_opening_drive
                and (
                    (vol_oi_ratio >= 1.2 and oi_change < 0)
                    or (vol_oi_ratio >= 1.5 and pchange >= 8.0)
                    or volume >= (25000 if is_index else (300 * lot_sz))
                )
            )
            or (pchange >= 18.0 and volume >= (12000 if is_index else (200 * lot_sz)))
        )
        stage = "IGNITED" if is_ignited else "EARLY_WARNING"
        exp_type = classify_expiry_type(exp_date, underlying)
        confidence: Optional[int] = None

        try:
            from engine.position_sizer import get_lot_size
            from engine.trade_plan import (
                calculate_option_execution_plan,
                calculate_trade_plan,
                get_market_status,
            )

            tp = calculate_trade_plan(
                symbol=underlying,
                direction=tp_dir,
                spot=spot,
                timeframe="INTRADAY",
                exchange=opt_exchange,
                has_active_blast=True,
            )
            smc_bypass = (vol_oi_ratio >= 1.5) or is_oi_shedding or own_sweep
            if tp and not tp.is_asymmetry_viable and not smc_bypass:
                continue
            if tp and not tp.is_asymmetry_viable and smc_bypass:
                tp.is_asymmetry_viable = True
                tp.asymmetry_verdict = "SMC_MOMENTUM_OVERRIDE"
                tp.asymmetry_note = "SMC Gamma Bypass: Momentum expansion override"

            confidence = conviction_fn(
                is_index=is_index,
                vol_oi_ratio=vol_oi_ratio,
                oi_change=oi_change,
                oi_chg_pct=oi_chg_pct,
                pchange=pchange,
                volume=volume,
                c_vol=c_vol,
                stage=stage,
                strike_diff_pct=strike_diff_pct,
                sweep_active=own_sweep,
                tp=tp,
                spread_pct=spread_pct,
                is_wall_breakout=is_wall_breakout,
                is_physical_week=is_phys_week,
                gamma_regime=gamma_regime,
                is_acceleration_zone=is_acceleration_zone,
                is_narrow_cpr=is_narrow_cpr,
            )
            if own_near_boost and is_index:
                confidence = min(98, confidence + 6)
                logger.debug(
                    f"{tag} +6 conviction boost for {contract_sym}: near ₹{(own_boost_lvl or 0.0):,.1f}"
                )

            mkt_status = get_market_status(opt_exchange)
            lot_sz = get_lot_size(underlying, expiry_date=exp_date)
            opt_plan = (
                calculate_option_execution_plan(
                    trade_plan=tp,
                    option_type=side,
                    strike=strike,
                    expiry=exp_date or "",
                    option_ltp=opt_ltp,
                    lot_size=lot_sz,
                    contract_symbol=contract_sym,
                )
                if opt_ltp > 0 and exp_date
                else None
            )
            target_premium = opt_plan["t1_premium"] if opt_plan else round(opt_ltp * 1.25, 1)
            t2_premium = opt_plan.get("t2_premium") if opt_plan else round(opt_ltp * 1.45, 1)
            t3_premium = opt_plan.get("t3_premium") if opt_plan else round(opt_ltp * 1.75, 1)
            sl_premium = opt_plan["sl_premium"] if opt_plan else round(max(0.05, opt_ltp * 0.85), 1)
            if opt_plan and opt_plan.get("option_rr"):
                rr_str = opt_plan["option_rr"]
            elif opt_plan and opt_plan.get("t1_premium") and opt_plan.get("sl_premium"):
                _raw_rr_val = (opt_plan["t1_premium"] - opt_ltp) / max(
                    0.05, opt_ltp - opt_plan["sl_premium"]
                )
                rr_str = f"1:{round(max(0.0, _raw_rr_val), 2)}"
            elif tp:
                rr_str = f"1:{tp.rr_t1}"
            else:
                rr_str = "1:1.7"
            t1_pct_str = (
                f"+{opt_plan['t1_pct']:.1f}%" if (opt_plan and opt_plan.get("t1_pct")) else "+25%"
            )
            tp_dict = tp.as_dict()
        except Exception as exc_tp:
            logger.debug(f"{tag} Dynamic trade plan failed, checking live option quote: {exc_tp}")
            if not opt_ltp or opt_ltp <= 0.0:
                opt_ltp = resolve_ltp_fn(contract_sym, quotes_map=quotes_map)
            if not opt_ltp or opt_ltp <= 0.0:
                continue
            tp = None
            tp_dict = None
            opt_plan = None
            mkt_status = {"status": "SESSION_CLOSED", "label": "🌙 SESSION CLOSED"}
            from engine.detectors.index_option_common import calibrate_index_option_risk_and_targets

            cal = calibrate_index_option_risk_and_targets(
                clean_sym=underlying,
                opt_ltp=opt_ltp,
                sl_premium=round(max(0.05, opt_ltp * 0.85), 1),
                t0_5_premium=round(opt_ltp * 1.18, 1),
                t1_premium=round(opt_ltp * 1.32, 1),
                t2_premium=round(opt_ltp * 1.55, 1),
                t3_premium=round(opt_ltp * 1.85, 1),
                opt_delta=0.50,
                vix_val=vix_val,
                atr_5m=0.0,
                lot_sz=lot_sz,
                exchange=opt_exchange,
            )
            sl_premium = cal["sl_premium"]
            target_premium = cal["t1_premium"]
            t2_premium = cal["t2_premium"]
            t3_premium = cal["t3_premium"]
            rr_str = cal["rr_str"]
            t1_pct_str = f"+{round(((target_premium - opt_ltp) / max(0.1, opt_ltp)) * 100)}%"
            confidence = confidence if confidence is not None else 70

        friction_pts = (
            round(max(1.0, min(5.0, opt_ltp * 0.015 + 0.8)), 1)
            if is_index
            else round(max(0.5, opt_ltp * 0.025), 1)
        )
        risk_nom = max(0.5, opt_ltp - sl_premium) if opt_ltp > 0 else 1.0
        reward_nom = max(0.5, target_premium - opt_ltp) if opt_ltp > 0 else 1.0
        net_rr = (
            f"1:{round(max(0.1, reward_nom - friction_pts) / max(0.1, risk_nom + friction_pts), 2)}"
        )
        max_loss_inr = round(risk_nom * lot_sz, 0)

        headline = (
            f"⚡ {opt_name.upper()} GAMMA BLAST {stage.replace('_', ' ')}: "
            f"{underlying} {format_strike(strike)} {side}"
            + (" [SEBI PHYSICAL SETTLEMENT WEEK]" if is_phys_week else "")
        )
        if oi_change < 0 and abs(oi_chg_pct) > 0.05:
            verb = "shedding" if is_ce else "capitulating"
            oi_desc = f"{opt_name} writers {verb} {abs(oi_chg_pct):.1f}% OI (ΔOI: {oi_change:,}). "
        elif oi_change > 0 and abs(oi_chg_pct) > 0.05:
            oi_desc = f"{opt_name} volume surging with fresh accumulation (ΔOI: +{oi_change:,}). "
        else:
            oi_desc = f"Institutional {opt_name} turnover surge ({volume:,} contracts traded). "

        vwap_diff = spot - effective_vwap
        if is_ce:
            vwap_text = (
                f"holding VWAP (+{vwap_diff:.1f} pts)"
                if vwap_diff >= 0
                else f"below VWAP ({vwap_diff:.1f} pts)"
            )
            tail = (
                "Explosive short-covering underway!"
                if is_ignited
                else "Early-warning coiling before gamma surge!"
            )
        else:
            vwap_text = (
                f"below VWAP ({vwap_diff:.1f} pts)"
                if vwap_diff <= 0
                else f"above VWAP (+{vwap_diff:.1f} pts)"
            )
            tail = (
                "Aggressive long put / short spot momentum!"
                if is_ignited
                else "Early-warning coiling before put gamma surge!"
            )
        summary = f"{oi_desc}Vol/OI turnover {vol_oi_ratio}x. Spot ₹{spot:,.1f} {vwap_text}. {tail}"

        is_authentic_opt = bool(opt_ltp and opt_ltp > 0.0)
        alert_env = "LIVE" if is_authentic_opt else "TEST"

        # Hard post-option-conversion R:R gate: never emit sub-1.25:1 option setups
        # even when smc_bypass overrides spot-level asymmetry.
        if (
            is_authentic_opt
            and opt_ltp > 0.0
            and sl_premium is not None
            and target_premium is not None
        ):
            _opt_risk_chk = opt_ltp - float(sl_premium)
            _opt_rew_chk = float(target_premium) - opt_ltp
            _opt_rr_chk = (_opt_rew_chk / _opt_risk_chk) if _opt_risk_chk > 0.05 else 0.0
            if _opt_rr_chk < 1.25:
                logger.info(
                    f"{tag} Sub-minimum option R:R veto for {contract_sym}: "
                    f"entry=₹{opt_ltp:.2f} sl=₹{float(sl_premium):.2f} t1=₹{float(target_premium):.2f} "
                    f"(R:R 1:{_opt_rr_chk:.2f} < 1:1.25)"
                )
                continue

        runner_strike_info = None
        otm_cands = [
            c_cand
            for c_cand in contracts
            if (
                getattr(c_cand, "strike", 0.0) > strike
                if is_ce
                else getattr(c_cand, "strike", 0.0) < strike
            )
        ]
        if otm_cands:
            otm_cands.sort(key=lambda x: getattr(x, "strike", 0.0), reverse=not is_ce)
            rc = otm_cands[0]
            rs = getattr(rc, "strike", 0.0)
            runner_strike_info = {
                "strike": rs,
                "option_type": side,
                "ltp": getattr(rc, "last_price", 0.0),
                "symbol": getattr(rc, "symbol", f"{underlying}{format_strike(rs)}{side}"),
            }

        entry_min = round(max(0.5, opt_ltp * 0.94), 1) if opt_ltp > 0 else spot
        entry_max = round(opt_ltp * 1.02, 1) if opt_ltp > 0 else spot
        entry_range = f"₹{entry_min:,.1f} – ₹{entry_max:,.1f}"
        no_chase = (
            round(opt_ltp * 1.04, 1)
            if (opt_ltp and opt_ltp > 0)
            else round(spot * (1.004 if is_ce else 0.996), 1)
        )
        profit_rule_base = (
            f"Book 50% at T1 (₹{target_premium:,.2f}), move SL to Cost, let remainder ride to T2 (₹{t2_premium:,.2f})."
            if t2_premium
            else f"Book 50% at T1 (₹{target_premium:,.2f}), move SL to Cost."
        )

        eff_vix = vix_val
        if not (eff_vix and float(eff_vix) > 0):
            try:
                from engine.market_regime_gate import get_cached_regime

                reg = get_cached_regime()
                if reg and getattr(reg, "vix", None) and float(reg.vix) > 0:
                    eff_vix = float(reg.vix)
            except Exception:
                eff_vix = None

        from analysis.dmi_filter import compute_vix_regime_scalar

        dyn_spot_risk = max(5.0, round(spot * 0.0020 * compute_vix_regime_scalar(eff_vix), 1))
        structural_spot_sl = (
            float(getattr(tp, "invalidation_stop", 0.0) or 0.0)
            if tp and getattr(tp, "invalidation_stop", None)
            else round(spot - dyn_spot_risk if is_ce else spot + dyn_spot_risk, 1)
        )

        from engine.detectors.index_directional_core import (
            build_delta_translated_spot_trigger,
            refine_index_fractal_entry,
        )

        eff_delta = abs(float(getattr(c, "delta", 0.0) or 0.50)) or 0.50
        eff_gamma = float(getattr(c, "gamma", 0.0) or 0.0)
        eff_ask = float(getattr(c, "best_ask", 0.0) or getattr(c, "ask", 0.0) or 0.0)
        htf_tgt = (
            (day_high if (day_high and day_high > spot) else prev_day_high)
            if is_ce
            else (day_low if (day_low and day_low < spot) else prev_day_low)
        )
        fractal = refine_index_fractal_entry(
            clean_sym=clean_sym,
            direction=direction,
            spot=spot,
            underlying_spot_sl=structural_spot_sl,
            htf_target=htf_tgt,
            dynamic_spot_sl_floor=dyn_spot_risk * 0.75,
            opt_ltp=opt_ltp,
            eff_delta=eff_delta,
            opt_gamma=eff_gamma,
            logger=logger,
        )
        if fractal.get("refined_spot_sl", 0.0) > 0:
            structural_spot_sl = fractal["refined_spot_sl"]

        eff_entry_type = "MOMENTUM_BREAKOUT" if is_ce else "MOMENTUM_BREAKDOWN"
        eff_ttl = 0
        eff_trigger = (
            round(eff_ask, 1)
            if (eff_ask > 0 and opt_ltp > 0 and eff_ask <= opt_ltp * 1.03)
            else (opt_ltp if (opt_ltp and opt_ltp > 0) else strike)
        )
        if (
            is_index
            and stage == "IGNITED"
            and fractal.get("pullback_recommended")
            and float(fractal.get("extension_atr") or 0.0) > 0.65
            and float(fractal.get("limit_opt_entry") or 0.0)
            > (float(sl_premium or 0.0) + max(3.0, (opt_ltp or 0.0) * 0.05))
        ):
            pb = round(float(fractal["limit_opt_entry"]), 1)
            pb_risk = max(3.0, round(pb - float(sl_premium or 0.0), 1))
            target_premium = round(pb + (pb_risk * 2.0), 1)
            t2_premium = round(pb + (pb_risk * 3.5), 1)
            t3_premium = round(pb + (pb_risk * 5.5), 1)
            stage = "PRIMED"
            eff_entry_type = "LIMIT_ON_PULLBACK"
            eff_trigger = pb
            eff_ttl = 900
            net_rr = f"1:{round(max(0.1, (target_premium - pb) - friction_pts) / max(0.1, pb_risk + friction_pts), 2)}"
            max_loss_inr = round(pb_risk * lot_sz, 0)
        elif is_index and stage == "EARLY_WARNING" and opt_ltp and opt_ltp > 0:
            pivot = float((day_high if is_ce else day_low) or effective_vwap or 0.0)
            trig, _, _ = build_delta_translated_spot_trigger(
                spot=spot,
                spot_pivot=pivot,
                direction=direction,
                opt_ltp=opt_ltp,
                ask=eff_ask,
                eff_delta=eff_delta,
                opt_gamma=eff_gamma,
            )
            if trig > 0:
                eff_trigger = trig

        opt_risk = abs(float(opt_ltp) - float(sl_premium)) if (opt_ltp and sl_premium) else 0.0
        disaster_stop = (
            round(max(0.5, opt_ltp - max(opt_ltp * 0.35, opt_risk * 1.5)), 1) if opt_ltp else None
        )
        is_pm_expiry = bool(
            exp_date and now_dt.hour >= 13 and str(exp_date)[:10] == now_dt.strftime("%Y-%m-%d")
        )
        metrics_payload: dict[str, Any] = {
            "structural_spot_sl": structural_spot_sl,
            "underlying_sl": structural_spot_sl,
            "spot_invalidation_anchor": structural_spot_sl,
            "tactical_sl": sl_premium,
            "strike": strike,
            "oi": oi,
            "oi_change": oi_change,
            "oi_change_pct": oi_chg_pct,
            "volume": volume,
            "vol_oi_ratio": vol_oi_ratio,
            "rvol": None,
            "liquidity": liq_audit,
            "is_volume_expansion": is_high_volume_expansion,
            "spot": spot,
            "vwap": effective_vwap,
            "spot_to_vwap_pct": round(((spot - effective_vwap) / effective_vwap) * 100, 2),
            "lot_size": lot_sz,
            "runner_strike": runner_strike_info["strike"] if runner_strike_info else None,
            "runner_symbol": runner_strike_info["symbol"] if runner_strike_info else None,
            "runner_ltp": runner_strike_info["ltp"] if runner_strike_info else None,
            "runner_strike_info": runner_strike_info,
            "pdl_sweep": pdl_sweep_active,
            "pdh_sweep": pdh_sweep_active,
            "fractal_blueprint": fractal.get("fractal_blueprint"),
            "fractal_entry_type": fractal.get("entry_type"),
            "has_micro_sweep": fractal.get("has_micro_sweep"),
            "has_micro_choch": fractal.get("has_micro_choch"),
            "day_high": day_high,
            "day_low": day_low,
            "prev_day_low": prev_day_low,
            "prev_day_high": prev_day_high,
            "near_pdl": near_pdl,
            "near_pdh": near_pdh,
            "wall_breakout": is_wall_breakout,
            "physical_settlement_week": is_phys_week,
            "physical_settlement_warning": (
                "Physical settlement risk is elevated near listed stock expiry. Verify current exchange margin and do not carry without required account-level protection."
                if is_phys_week
                else None
            ),
            "india_vix": eff_vix,
            "is_high_iv_risk": is_high_iv_risk,
            "friction_pts": friction_pts,
            "net_risk_reward": net_rr,
            "max_loss_rupees": max_loss_inr,
            "net_gex": net_gex,
            "gamma_regime": gamma_regime,
            "gex_flip_strike": gex_flip_strike,
            "is_acceleration_zone": is_acceleration_zone,
            "cpr": cpr_data,
            "cpr_type": "NARROW" if is_narrow_cpr else ("WIDE" if is_wide_cpr else "AVERAGE"),
            "is_narrow_cpr": is_narrow_cpr,
            "is_wide_cpr": is_wide_cpr,
        }
        if not is_ce:
            metrics_payload["choch"] = pdh_sweep_active

        stop_lim_op = ">" if is_ce else "<"
        stop_lim_desc = "above range high" if is_ce else "below range low"
        stop_lim_act = "breakout" if is_ce else "breakdown"
        coil_verb = "buy" if is_ce else "sell/buy"

        alerts.append(
            AutoAlert(
                alert_id=generate_alert_id(
                    underlying,
                    "GAMMA_BLAST",
                    variant=f"{side.lower()}-{format_strike(strike).replace('.', 'p')}-{phase_slot}",
                ),
                alert_type="GAMMA_BLAST",
                stage=stage,
                symbol=clean_sym,
                exchange=opt_exchange,
                direction=direction,
                headline=headline,
                summary=f"{summary} | OTE Entry: {entry_range} | No Chase > ₹{no_chase}{high_vix_tag}",
                ltp=opt_ltp or spot,
                trigger_level=eff_trigger,
                entry_type=eff_entry_type,
                ttl_seconds=eff_ttl,
                target_level=target_premium,
                stop_loss=sl_premium,
                tactical_sl=sl_premium,
                structural_spot_sl=structural_spot_sl,
                underlying_sl=structural_spot_sl,
                disaster_stop_floor=disaster_stop,
                no_chase_boundary=no_chase,
                strike=strike,
                option_type=side,
                contract_symbol=contract_sym,
                expiry_date=exp_date,
                expiry_type=exp_type,
                underlying_spot=spot,
                option_premium=opt_ltp or None,
                market_status=mkt_status["status"],
                is_live=is_authentic_opt,
                environment=alert_env,
                liquidity_status=liq_audit["liquidity_status"],
                bid_ask_spread_pct=liq_audit["bid_ask_spread_pct"],
                segment="FNO_INDEX" if underlying in FNO_INDEX_ROOTS else "FNO_STOCK",
                metrics=metrics_payload,
                actionable_plan={
                    "action": f"BUY {side}",
                    "contract": contract_sym,
                    "preferred_vehicle": (
                        "DEEP_ITM_OR_SPREAD"
                        if (is_high_iv_risk or is_pm_expiry)
                        else "NAKED_OPTION_OR_SPREAD"
                    ),
                    "iv_crush_defense": (
                        f"HIGH_VIX_IV_CRUSH_WARNING: India VIX {eff_vix:.1f} >= 18.0. Elevated IV crush risk on OTM/ATM longs. Prefer Deep ITM (Delta >= 0.65), Bull/Bear Vertical Spreads, or Futures."
                        if (is_high_iv_risk and eff_vix)
                        else None
                    ),
                    "instrument": contract_sym,
                    "instrument_type": "OPTION",
                    "strike": strike,
                    "option_type": side,
                    "expiry_date": exp_date,
                    "expiry_type": exp_type,
                    "underlying_spot": f"₹{spot:,.1f}",
                    "recommended_entry": (
                        f"LIMIT @ {entry_range} (OTE Pullback) or STOP-LIMIT {stop_lim_op} ₹{no_chase:,.1f}"
                        if not is_ignited
                        else (
                            f"₹{opt_ltp:,.2f} (OTE Pullback: {entry_range})"
                            if opt_ltp
                            else "Market"
                        )
                    ),
                    "entry_range": entry_range,
                    "no_chase": f"DO NOT CHASE above ₹{no_chase}",
                    "target_0_5": (
                        f"₹{opt_plan['t0_5_premium']:,.2f}"
                        if (opt_plan and opt_plan.get("t0_5_premium"))
                        else None
                    ),
                    "target_1": f"₹{target_premium:,.2f}",
                    "target": f"₹{target_premium:,.2f} ({t1_pct_str})",
                    "target_2": (
                        f"₹{t2_premium:,.2f}"
                        if t2_premium
                        else f"₹{round(target_premium * 1.6, 2):,.2f}"
                    ),
                    "target_3": (
                        f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}"
                    ),
                    "runner_target": (
                        f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}"
                    ),
                    "target_moonshot": (
                        f"₹{t3_premium:,.2f}"
                        if t3_premium
                        else f"₹{round(target_premium * 2.5, 2):,.2f}"
                    ),
                    "stop_loss": f"₹{sl_premium:,.2f}",
                    "tactical_sl": sl_premium,
                    "structural_spot_sl": structural_spot_sl,
                    "spot_invalidation_anchor": structural_spot_sl,
                    "underlying_sl": structural_spot_sl,
                    "execution_trigger": (
                        f"ABOVE_₹{opt_ltp:,.1f}_ON_1M_CLOSE" if opt_ltp else "ON_TRIGGER"
                    ),
                    "confirmation_rule": "1_MIN_CANDLE_CLOSE_MANDATORY",
                    "execution_notes": (
                        f"COILING DISCIPLINE: Consolidation pre-breakout. Do NOT {coil_verb} market at CMP. "
                        f"Stage LIMIT order in OTE zone ({entry_range}) on pullback retest, "
                        f"or STOP-LIMIT {stop_lim_desc} (₹{no_chase:,.1f}) on {stop_lim_act}."
                        if not is_ignited
                        else (
                            f"Wait for confirmed 1-min candle close above ₹{opt_ltp:,.1f} before market entry. "
                            "Do not buy on unconfirmed spike wick."
                            if opt_ltp
                            else "Wait for candle confirmation."
                        )
                    ),
                    "risk_reward": rr_str,
                    "net_risk_reward": net_rr,
                    "max_loss_capped": max_loss_inr,
                    "profit_rule": (
                        f"⚠️ INTRADAY SCALP ONLY (SEBI Physical Settlement Week - Mandatory square-off before 15:00 IST). {profit_rule_base}"
                        if is_phys_week
                        else profit_rule_base
                    ),
                    "trade_plan": tp_dict,
                    "option_plan": opt_plan,
                    "runner_strike": runner_strike_info,
                    "market_status": mkt_status,
                    "lot_size": lot_sz,
                },
                lot_size=lot_sz,
                confidence=confidence,
                preferred_vehicle=(
                    "DEEP_ITM_OR_SPREAD" if (is_high_iv_risk or is_pm_expiry) else "NAKED_OPTION"
                ),
                created_at=now_iso,
            )
        )
    return alerts
