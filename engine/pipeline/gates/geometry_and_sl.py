"""
engine/pipeline/gates/geometry_and_sl.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from config.constants import (
    MIN_OPTION_PREMIUM_SL_PCT,
    MIN_OPTION_PREMIUM_SL_PTS,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_geometry_and_sl_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 geometry_and_sl validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    clean_sym = ctx.clean_sym
    direction = ctx.direction
    flags = ctx.flags
    is_index_sym = ctx.is_index_sym
    is_test_runner = ctx.is_test_runner
    ltp = ctx.ltp
    metrics_d = ctx.metrics_d
    raw_atype = ctx.raw_atype
    sl = ctx.sl
    t1 = ctx.t1
    underlying_idx = ctx.underlying_idx
    # 1.5. Dynamic Market Dynamics Governor & Physical Delivery Quarantine
    try:
        from engine.market_dynamics_governor import get_market_dynamics_governor

        gov = get_market_dynamics_governor()
        cpr_t = metrics_d.get("cpr_type")
        adr_p = metrics_d.get("adr_exhaustion_pct")
        calib = gov.get_calibration(
            clean_sym,
            strategy=raw_atype,
            cpr_type=cpr_t,
            adr_exhaustion_pct=adr_p,
        )
        # SEBI Expiry Week Physical Delivery Quarantine for Single-Stock Options
        if calib.stock_options_quarantined and not is_index_sym:
            is_opt = bool(
                getattr(alert, "contract_symbol", None)
                or getattr(alert, "option_type", None)
                or getattr(alert, "derivative_type", "") == "OPT"
            )
            if is_opt:
                from engine.alert_expiry import is_monthly_physical_expiry_week

                is_routed_next = bool(
                    (metrics_d or {}).get("is_next_month_routed")
                    or (metrics_d or {}).get("rollover_series") == "NEXT_MONTH"
                    or (metrics_d or {}).get("rollover_protected") is True
                    or (getattr(alert, "actionable_plan", {}) or {}).get("is_next_month_routed")
                )
                exp_date_str = (
                    getattr(alert, "expiry_date", None)
                    or (metrics_d or {}).get("expiry")
                    or (getattr(alert, "actionable_plan", {}) or {}).get("expiry")
                )
                # Far-Month / Next-Month rollover protected options bypass physical delivery quarantine
                in_delivery_risk = False
                if exp_date_str:
                    in_delivery_risk = is_monthly_physical_expiry_week(exp_date_str, clean_sym)
                elif not is_routed_next:
                    in_delivery_risk = True

                if in_delivery_risk:
                    flags["stock_options_quarantined"] = True
                    return (
                        False,
                        f"SEBI Expiry Week Physical Delivery Quarantine: Single-stock option buying for {clean_sym} ({exp_date_str or 'current month'}) is frozen to prevent physical settlement delivery risk. Use Futures or Far-Month.",
                        flags,
                    )
        metrics_d["dynamic_calibration"] = calib.to_dict()
    except Exception as _e_gov:
        logger.debug(f"[AlertScrutiny] Market dynamics evaluation non-fatal: {_e_gov}")

    atype = str(getattr(alert, "alert_type", "") or "")
    has_opt_marker = bool(
        getattr(alert, "contract_symbol", None)
        or getattr(alert, "option_type", None)
        or getattr(alert, "strike", None)
    )
    try:
        from engine.alert_expiry import is_alert_option_premium_level

        is_option_premium_levels = is_alert_option_premium_level(alert)
    except Exception:
        is_option_premium_levels = bool(
            atype in ("OPTIONS_MOMENTUM", "OPTION_WRITE", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
            or (getattr(alert, "option_type", None) in ("CE", "PE") and ltp < 1000)
        )

    # Session Runway & Dynamic Cutoff Perimeter Gate
    if not is_test_runner:
        try:
            from engine.session_runway import is_session_runway_sufficient

            metrics_d = getattr(alert, "metrics", {}) or {}
            seg = str(
                getattr(alert, "segment", "") or (metrics_d or {}).get("segment", "") or ""
            ).upper()
            exch = str(getattr(alert, "exchange", "") or "").upper()
            if (
                seg in ("COMMODITY", "MCX")
                or exch == "MCX"
                or atype in ("COMMODITY_MOMENTUM", "COMMODITY_BREAKOUT")
            ):
                asset_cls = "COMMODITY"
            elif seg in ("CURRENCY", "CDS") or exch == "CDS" or atype in ("CURRENCY_BREAKOUT",):
                asset_cls = "CURRENCY"
            elif (
                seg in ("CRYPTO", "CRYPTO_MAJORS")
                or exch in ("CRYPTO", "BINANCE", "DERIBIT")
                or atype.startswith("CRYPTO")
            ):
                asset_cls = "CRYPTO"
            elif is_option_premium_levels or has_opt_marker:
                asset_cls = "OPTIONS"
            elif clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS or underlying_idx:
                asset_cls = "INDEX"
            else:
                asset_cls = "EQUITY"

            is_0d = bool(isinstance(metrics_d, dict) and metrics_d.get("is_0dte"))
            th = str(getattr(alert, "time_horizon", "") or "")
            runway_ok, runway_reason = is_session_runway_sufficient(
                alert_type=atype,
                asset_class=asset_cls,
                is_0dte=is_0d,
                time_horizon=th,
            )
            if not runway_ok:
                flags["risk_within_bounds"] = False
                return False, runway_reason, flags
        except Exception as e_runway:
            logger.debug(f"[AlertScrutiny] Session runway check error: {e_runway}")

    # 2. Geometric Level Coherence & Universal Scale Separation
    entry_anchor = float(
        getattr(alert, "trigger_level", None) or getattr(alert, "entry_price", None) or 0.0
    )
    if entry_anchor <= 0.0:
        entry_anchor = ltp

    if is_option_premium_levels and entry_anchor > 0:
        u_spot = getattr(alert, "underlying_spot", None)
        if t1 > entry_anchor * 4.0 or (u_spot and abs(t1 - float(u_spot)) / float(u_spot) < 0.35):
            # Discard contaminated spot target on option alert and synthesize in option space
            opt_risk = max(0.5, abs(entry_anchor - sl))
            t1 = round(entry_anchor + 2.0 * opt_risk, 1)

    plan_d = getattr(alert, "actionable_plan", None) or {}
    if not isinstance(plan_d, dict):
        plan_d = {}
    pref_veh = str(
        plan_d.get("preferred_vehicle")
        or getattr(alert, "preferred_vehicle", None)
        or (metrics_d.get("preferred_vehicle") if isinstance(metrics_d, dict) else None)
        or ""
    ).upper()
    inst_type = str(
        plan_d.get("instrument_type") or getattr(alert, "instrument_type", None) or ""
    ).upper()
    hp_primary = plan_d.get("hedge_plan") or (
        metrics_d.get("hedge_plan") if isinstance(metrics_d, dict) else None
    )
    is_explicit_spread_vehicle = bool(
        getattr(alert, "derivative_type", "") == "SPREAD"
        or atype == "DEFINED_RISK_NEUTRAL"
        or "SPREAD" in atype
        or inst_type == "OPTION_SPREAD"
        or pref_veh == "SPREAD_ONLY"
    )
    hp_d = (
        hp_primary
        if hp_primary is not None
        else (plan_d.get("hedged_spread") if is_explicit_spread_vehicle else None)
    )
    is_defined_risk_spread = bool(
        isinstance(hp_d, dict)
        and not hp_d.get("is_poor_rr")
        and (
            is_explicit_spread_vehicle
            or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
        )
    )

    if (not is_defined_risk_spread) and (
        is_option_premium_levels or direction in ("BULLISH", "LONG", "BUY")
    ):
        # For equity long OR long option premium (Call or Put buyer):
        if sl >= entry_anchor:
            return (
                False,
                f"Inverted Stop-Loss: SL (Rs.{sl:,.2f}) >= Entry (Rs.{entry_anchor:,.2f})",
                flags,
            )
        if t1 <= entry_anchor:
            return (
                False,
                f"Inverted Target: Target (Rs.{t1:,.2f}) <= Entry (Rs.{entry_anchor:,.2f})",
                flags,
            )
        if is_option_premium_levels and ltp > 0:
            _e_type = str(getattr(alert, "entry_type", "") or "").upper()
            if sl >= ltp:
                return (
                    False,
                    f"Incoherent Option Stop-Loss: SL (Rs.{sl:,.2f}) >= CMP (Rs.{ltp:,.2f})",
                    flags,
                )
            if _e_type != "LIMIT_ON_PULLBACK" and t1 <= ltp:
                return (
                    False,
                    f"Incoherent Option Target: T1 (Rs.{t1:,.2f}) <= CMP (Rs.{ltp:,.2f})",
                    flags,
                )
        risk_pts = entry_anchor - sl
        reward_pts = t1 - entry_anchor

    elif (not is_defined_risk_spread) and direction in ("BEARISH", "SHORT", "SELL"):
        # For cash equity short or futures short:
        if sl <= entry_anchor:
            return (
                False,
                f"Inverted Bearish Stop-Loss: SL (Rs.{sl:,.2f}) <= Entry (Rs.{entry_anchor:,.2f})",
                flags,
            )
        if t1 >= entry_anchor:
            return (
                False,
                f"Inverted Bearish Target: Target (Rs.{t1:,.2f}) >= Entry (Rs.{entry_anchor:,.2f})",
                flags,
            )
        risk_pts = sl - entry_anchor
        reward_pts = entry_anchor - t1
    elif (
        is_defined_risk_spread
        or getattr(alert, "derivative_type", "") == "SPREAD"
        or atype == "DEFINED_RISK_NEUTRAL"
        or "SPREAD" in atype
    ):
        spread_rr = float(
            (metrics_d or {}).get("risk_reward_ratio", 0.0)
            or ((hp_d or {}).get("risk_reward_ratio", 0.0) if isinstance(hp_d, dict) else 0.0)
            or 0.0
        )
        if spread_rr <= 0.0:
            plan_rr = str(
                (hp_d.get("risk_reward") if isinstance(hp_d, dict) else "")
                or plan_d.get("risk_reward", "")
            )
            m_rr = re.findall(r"[\d.]+", plan_rr)
            if m_rr:
                spread_rr = float(m_rr[-1])
        if spread_rr > 0:
            risk_pts = 100.0
            reward_pts = 100.0 * spread_rr
        else:
            risk_pts = abs(entry_anchor - sl)
            reward_pts = abs(t1 - entry_anchor)
    else:
        # NEUTRAL or non-directional (e.g. straddle range)
        risk_pts = abs(entry_anchor - sl)
        reward_pts = abs(t1 - entry_anchor)

    flags["level_coherence"] = True

    # 3. Maximum Risk Boundary Check
    # Options allow up to 45% defined risk stop; cash equities/futures capped at max_intraday_risk_pct (8%)
    # Multibaggers & long-term compounders ride out multi-quarter corrections with wide structural trailing floors (up to 30%)
    # For OPTIONS_MOMENTUM, enforce disciplined risk stop (capped at 32% max to align with trade_plan 30% drawdown ceiling)
    time_horizon = str(getattr(alert, "time_horizon", "") or "").upper()
    if is_defined_risk_spread:
        net_debit_sp = (
            float((hp_d or {}).get("net_debit_per_share", 0.0) or 0.0)
            if isinstance(hp_d, dict)
            else 0.0
        )
        sp_sl = (
            float((hp_d or {}).get("spread_stop_loss", 0.0) or 0.0)
            if isinstance(hp_d, dict)
            else 0.0
        )
        sl_credit_frac = float(
            (metrics_d.get("sl_credit_frac") if isinstance(metrics_d, dict) else 0.0)
            or plan_d.get("sl_credit_frac")
            or 0.0
        )
        has_credit_condor_units = bool(
            atype == "DEFINED_RISK_NEUTRAL"
            and isinstance(metrics_d, dict)
            and float(metrics_d.get("max_loss", 0.0) or 0.0) > 0.0
            and float(metrics_d.get("net_credit", 0.0) or 0.0) > 0.0
            and entry_anchor > 0.0
            and sl > 0.0
            and sl < entry_anchor
        )
        max_risk = 55.0
        if net_debit_sp > 0.0 and sp_sl > 0.0 and sp_sl < net_debit_sp:
            risk_pct = ((net_debit_sp - sp_sl) / net_debit_sp) * 100.0
        elif sl_credit_frac > 0.0:
            risk_pct = sl_credit_frac * 100.0
        elif has_credit_condor_units:
            # Credit condors store trigger_level=spot and stop_loss=spread max loss/unit;
            # never subtract option points from underlying spot (which yields ~99.99%).
            risk_pct = (sl / entry_anchor) * 100.0
        else:
            # Never reuse synthetic `risk_pts = 100.0` (R:R placeholder) as a point loss.
            actual_risk_pts = abs(entry_anchor - sl) if sl > 0 else 0.0
            risk_pct = (actual_risk_pts / entry_anchor) * 100.0 if entry_anchor > 0 else 0.0
    elif (
        is_option_premium_levels
        or getattr(alert, "derivative_type", "") == "SPREAD"
        or atype == "DEFINED_RISK_NEUTRAL"
    ):
        max_risk = (
            32.0
            if atype == "OPTIONS_MOMENTUM"
            else (25.0 if time_horizon in ("SCALP", "INTRADAY_SCALP_ONLY") else 45.0)
        )
        risk_pct = (risk_pts / entry_anchor) * 100.0 if entry_anchor > 0 else 0.0
    elif time_horizon in ("MULTIBAGGER", "LONG_TERM") or atype in (
        "STAGE_1_TO_2_EXPANSION",
        "MULTIBAGGER",
        "SUPERPERFORMER",
    ):
        max_risk = 30.0
        risk_pct = (risk_pts / entry_anchor) * 100.0 if entry_anchor > 0 else 0.0
    elif time_horizon in ("SWING_SHORT", "SWING_MID", "SWING", "POSITIONAL"):
        max_risk = 14.0
        risk_pct = (risk_pts / entry_anchor) * 100.0 if entry_anchor > 0 else 0.0
    elif time_horizon in ("SCALP", "INTRADAY_SCALP_ONLY"):
        max_risk = 3.5
        risk_pct = (risk_pts / entry_anchor) * 100.0 if entry_anchor > 0 else 0.0
    else:
        max_risk = self.max_intraday_risk_pct
        risk_pct = (risk_pts / entry_anchor) * 100.0 if entry_anchor > 0 else 0.0
    if risk_pct > max_risk:
        return (
            False,
            f"Excessive stop-loss risk distance ({risk_pct:.2f}% > {max_risk}%)",
            flags,
        )

    # 3b. Institutional Minimum Stop-Loss Volatility Floor Gate
    # Specific structural floors for MCX Commodities, Indian Benchmark Indices, and Equities
    # to eliminate SUB_NOISE_WHIPSAW and SUB_ATR_NOISE_WHIPSAW stop-outs.
    if clean_sym in scrutiny_facade().COMMODITY_MIN_SL_FLOORS and not is_option_premium_levels:
        min_floor = scrutiny_facade().COMMODITY_MIN_SL_FLOORS[clean_sym]
        if risk_pts < (min_floor * 0.95):  # 5% precision tolerance
            flags["risk_within_bounds"] = False
            return (
                False,
                f"Sub-ATR Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < minimum structural volatility floor ({min_floor:.1f} pts). Mandate wider stop or defined-risk options.",
                flags,
            )

    metrics = (
        (getattr(alert, "metrics", {}) or {})
        if not isinstance(alert, dict)
        else (alert.get("metrics") or {})
    )

    def _resolve_live_vix(m: Any) -> Optional[float]:
        if isinstance(m, dict):
            v = float(m.get("india_vix") or m.get("vix") or 0.0)
            if v > 0:
                return v
        try:
            from engine.market_regime_gate import get_cached_regime

            reg = get_cached_regime()
            if reg and getattr(reg, "vix", None) and float(reg.vix) > 0:
                return float(reg.vix)
        except Exception as e_reg_vix:
            logger.debug(f"[AlertScrutiny] Cached regime VIX lookup skipped: {e_reg_vix}")
        return None

    _is_neutral_spread = bool(
        direction in ("NEUTRAL", "IRON_CONDOR")
        or getattr(alert, "derivative_type", "") == "SPREAD"
        or (isinstance(alert, dict) and alert.get("derivative_type") == "SPREAD")
        or atype
        in (
            "DEFINED_RISK_NEUTRAL",
            "IRON_CONDOR",
            "CREDIT_SPREAD",
            "CREDIT_VERTICAL_SPREAD",
            "INDEX_POSITIONAL_SPREAD",
        )
        or "SPREAD" in atype
        or "IRON_CONDOR"
        in str((metrics or {}).get("strategy", "") if isinstance(metrics, dict) else "").upper()
    )

    if (
        clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS
        and not is_option_premium_levels
        and not _is_neutral_spread
    ):
        idx_vix = _resolve_live_vix(metrics)
        if idx_vix is None:
            flags["vix_unavailable"] = True
        idx_atr, idx_atr_tf = scrutiny_facade()._resolve_intraday_index_atr(
            alert, metrics, spot_val=ltp
        )
        dynamic_idx_floor = scrutiny_facade().get_dynamic_index_min_sl_floor(
            clean_sym,
            spot=ltp,
            atr_14=idx_atr,
            vix=idx_vix,
            atr_timeframe=idx_atr_tf,
        )
        if risk_pts < (dynamic_idx_floor * 0.95):
            flags["risk_within_bounds"] = False
            return (
                False,
                f"Sub-Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < minimum institutional volatility floor ({dynamic_idx_floor:.1f} pts). Mandate wider structural stop.",
                flags,
            )

    # For index option setups: verify that the structural spot anchor is not pinned inside normal candle noise
    if (
        is_option_premium_levels
        and not _is_neutral_spread
        and (clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS or underlying_idx)
    ):
        spot_anchor = float(
            getattr(alert, "structural_spot_sl", 0.0)
            or (metrics.get("spot_invalidation_anchor") if isinstance(metrics, dict) else 0.0)
            or 0.0
        )
        und_spot = float(
            getattr(alert, "underlying_spot", 0.0)
            or (metrics.get("spot") if isinstance(metrics, dict) else 0.0)
            or 0.0
        )
        if spot_anchor > 0 and und_spot > 0:
            spot_risk = abs(und_spot - spot_anchor)
            target_sym = (
                clean_sym if clean_sym in scrutiny_facade().INDEX_MIN_SL_FLOORS else underlying_idx
            )
            idx_vix = _resolve_live_vix(metrics)
            if idx_vix is None:
                flags["vix_unavailable"] = True
            idx_atr, idx_atr_tf = scrutiny_facade()._resolve_intraday_index_atr(
                alert, metrics, spot_val=und_spot
            )
            dynamic_spot_floor = scrutiny_facade().get_dynamic_index_min_sl_floor(
                target_sym or "NIFTY",
                spot=und_spot,
                atr_14=idx_atr,
                vix=idx_vix,
                atr_timeframe=idx_atr_tf,
            )
            if spot_risk < (dynamic_spot_floor * 0.70):
                flags["risk_within_bounds"] = False
                return (
                    False,
                    f"Sub-Noise Spot Trap: {target_sym} structural spot SL distance ({spot_risk:.1f} pts) < minimum dynamic volatility floor ({dynamic_spot_floor:.1f} pts). Stop is inside candle noise.",
                    flags,
                )
    if (
        not is_option_premium_levels
        and not _is_neutral_spread
        and clean_sym not in scrutiny_facade().COMMODITY_MIN_SL_FLOORS
        and clean_sym not in scrutiny_facade().INDEX_MIN_SL_FLOORS
    ):
        eq_atr = 0.0
        if isinstance(metrics, dict):
            eq_atr = float(metrics.get("atr") or metrics.get("atr_14") or 0.0)
        if eq_atr <= 0 and ltp > 0:
            eq_atr = round(ltp * 0.015, 2)

        # Institutional Minimum Stop-Loss Volatility Floor:
        # Multi-session swing setups and stage expansions require at least 1.20x Daily ATR to survive ordinary inter-day Brownian noise.
        # Intraday setups prioritize Lower Timeframe (5m/15m) ATR floor (1.10x 5m ATR) when present, falling back to 0.70x Daily ATR.
        min_floor_pts = float((metrics or {}).get("min_noise_sl_pts") or 0.0)
        is_swing_setup = time_horizon in (
            "POSITIONAL",
            "MULTIBAGGER",
            "LONG_TERM",
        ) or atype in (
            "STAGE_1_TO_2_EXPANSION",
            "MULTIBAGGER",
            "RRG_SECTOR_ROTATION",
        )

        lower_tf_atr = float((metrics or {}).get("atr_5m") or (metrics or {}).get("atr_15m") or 0.0)
        if lower_tf_atr > 0 and not is_swing_setup:
            effective_floor = max(1.20 * lower_tf_atr, min_floor_pts, ltp * 0.0025)
            if risk_pts < (effective_floor * 0.95):
                flags["risk_within_bounds"] = False
                return (
                    False,
                    f"Sub-ATR Equity Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < 1.20x 5m ATR volatility floor ({effective_floor:.1f} pts). Mandate wider structural stop beyond 5m swing.",
                    flags,
                )
        else:
            min_floor_mult = 1.20 if is_swing_setup else 0.70
            effective_floor = max(min_floor_mult * eq_atr, min_floor_pts)
            if eq_atr > 0 and risk_pts < (effective_floor * 0.95):
                flags["risk_within_bounds"] = False
                return (
                    False,
                    f"Sub-ATR Equity Noise Trap: {clean_sym} stop-loss ({risk_pts:.1f} pts) < {min_floor_mult:.2f}x ATR volatility floor ({effective_floor:.1f} pts). Mandate wider structural stop or higher timeframe.",
                    flags,
                )

    if is_option_premium_levels:
        # Institutional Minimum Option Premium Volatility Floor:
        # Indian equity and index options experience bid-ask spread friction and intraday delta/gamma ticks.
        # Stop loss distance narrower than max(MIN_OPTION_PREMIUM_SL_PTS, MIN_OPTION_PREMIUM_SL_PCT of premium)
        # leads to high-frequency whipsaw stop-outs (RCA: 46% of daily postmortems).
        pts_floor = (
            MIN_OPTION_PREMIUM_SL_PTS
            if entry_anchor >= 25.0
            else max(1.0, round(entry_anchor * 0.08, 1))
        )
        opt_min_floor = max(pts_floor, round(entry_anchor * MIN_OPTION_PREMIUM_SL_PCT, 1))

        # Dynamic Volatility Floor for Options (Check 5m ATR and Index spread noise floors)
        opt_atr = float(
            (metrics or {}).get("opt_atr_5m") or (metrics or {}).get("option_atr") or 0.0
        )
        if opt_atr <= 0 and (metrics or {}).get("atr_5m"):
            # If only underlying spot ATR is provided, translate to option premium space via ATM delta (0.50)
            spot_atr = float((metrics or {}).get("atr_5m") or 0.0)
            opt_atr = spot_atr * 0.50

        if opt_atr > 0:
            # Cap the ATR-derived option floor at 35% of option entry premium to prevent impossible stops
            opt_min_floor = max(opt_min_floor, min(opt_atr * 0.70, entry_anchor * 0.35))
        elif is_index_sym:
            idx_name = underlying_idx or clean_sym
            min_idx_opt_floor = (
                35.0 if "SENSEX" in idx_name else (25.0 if "BANKNIFTY" in idx_name else 12.0)
            )
            if entry_anchor >= 80.0:
                opt_min_floor = max(opt_min_floor, min_idx_opt_floor)

        is_scalp = (
            atype in ("INDEX_MICRO_SCALP", "FNO_STOCK_MICRO_SCALP")
            or getattr(alert, "time_horizon", "") == "SCALP"
            or bool((metrics or {}).get("pullback_staged"))
        )
        if is_scalp:
            idx_name = underlying_idx or clean_sym
            scalp_floor = (
                18.0 if "SENSEX" in idx_name else (12.0 if "BANKNIFTY" in idx_name else 6.0)
            )
            opt_min_floor = min(opt_min_floor, scalp_floor)

        if risk_pts < (opt_min_floor * 0.95):  # 5% precision tolerance
            # If a hedged spread is mandated or attached, spread risk is defined by net debit
            is_spread_mandate = bool(
                getattr(alert, "hedged_spread", None)
                or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
                or (getattr(alert, "actionable_plan", {}) or {}).get("execution_style_mandate")
                == "HEDGED_SPREAD_MANDATORY"
                or (
                    isinstance(getattr(alert, "actionable_plan", None), dict)
                    and "SPREAD" in str(alert.actionable_plan.get("preferred_vehicle", "")).upper()
                )
            )
            if is_spread_mandate:
                flags["risk_within_bounds"] = True
            else:
                flags["risk_within_bounds"] = False
                return (
                    False,
                    f"Sub-ATR Option Noise Trap: Premium risk {risk_pts:.1f} pts is below volatility noise floor {opt_min_floor:.1f} pts",
                    flags,
                )

    if risk_pct < 0.10:
        return (
            False,
            f"Impossibly tight stop-loss ({risk_pct:.2f}% < 0.10% tick noise threshold)",
            flags,
        )
    if "_is_neutral_spread" in locals():
        ctx._is_neutral_spread = locals()["_is_neutral_spread"]
    ctx.is_defined_risk_spread = is_defined_risk_spread
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "entry_anchor" in locals():
        ctx.entry_anchor = locals()["entry_anchor"]
    if "exp_date_str" in locals():
        ctx.exp_date_str = locals()["exp_date_str"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "has_opt_marker" in locals():
        ctx.has_opt_marker = locals()["has_opt_marker"]
    if "is_index_sym" in locals():
        ctx.is_index_sym = locals()["is_index_sym"]
    if "is_option_premium_levels" in locals():
        ctx.is_option_premium_levels = locals()["is_option_premium_levels"]
    if "is_test_runner" in locals():
        ctx.is_test_runner = locals()["is_test_runner"]
    if "ltp" in locals():
        ctx.ltp = locals()["ltp"]
    if "metrics" in locals():
        ctx.metrics = locals()["metrics"]
    if "metrics_d" in locals():
        ctx.metrics_d = locals()["metrics_d"]
    if "opt_risk" in locals():
        ctx.opt_risk = locals()["opt_risk"]
    if "reward_pts" in locals():
        ctx.reward_pts = locals()["reward_pts"]
    if "risk_pts" in locals():
        ctx.risk_pts = locals()["risk_pts"]
    if "sl" in locals():
        ctx.sl = locals()["sl"]
    if "t1" in locals():
        ctx.t1 = locals()["t1"]
    if "time_horizon" in locals():
        ctx.time_horizon = locals()["time_horizon"]
    if "u_spot" in locals():
        ctx.u_spot = locals()["u_spot"]
    if "underlying_idx" in locals():
        ctx.underlying_idx = locals()["underlying_idx"]
    return True, "", flags
