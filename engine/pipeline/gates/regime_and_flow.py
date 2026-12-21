"""
engine/pipeline/gates/regime_and_flow.py — Deterministic Tier-1 scrutiny gate module.
"""

from __future__ import annotations

import logging
import math
from datetime import time as dtime

from config.constants import (
    IST,
)
from engine.pipeline.gates._facade import scrutiny_facade
from engine.pipeline.gates.context import Tier1Context

logger = logging.getLogger("engine.alert_scrutiny")


def run_regime_and_flow_gates(ctx: Tier1Context) -> tuple[bool, str, dict[str, bool]]:
    """Run deterministic Tier-1 regime_and_flow validation gates."""
    self = ctx.auditor
    alert = ctx.alert
    _is_neutral_spread = ctx._is_neutral_spread
    alert_time = ctx.alert_time
    atype = ctx.atype
    clean_sym = ctx.clean_sym
    clean_ts = ctx.clean_ts
    direction = ctx.direction
    flags = ctx.flags
    is_option_premium_levels = ctx.is_option_premium_levels
    is_test_runner = ctx.is_test_runner
    ltp = ctx.ltp
    metrics = ctx.metrics
    metrics_d = ctx.metrics_d
    u_spot = ctx.u_spot
    underlying_idx = ctx.underlying_idx
    # 3c. Dynamic Market Regime Eligibility Gate
    try:
        from analysis.regime_governor import (
            classify_market_regime,
            is_detector_eligible_for_regime,
        )

        metrics_d_vix = getattr(alert, "metrics", {}) or {}
        vix_input = None
        if isinstance(metrics_d_vix, dict):
            vix_input = metrics_d_vix.get("vix") or metrics_d_vix.get("india_vix")
        if (
            vix_input is None
            and hasattr(alert, "_live_quote_snapshot")
            and isinstance(alert._live_quote_snapshot, dict)
        ):
            vix_input = alert._live_quote_snapshot.get("vix")

        regime = (
            classify_market_regime(vix=vix_input)
            if vix_input is not None
            else classify_market_regime()
        )
        # Missing RVOL is unknown evidence, never a neutral 1.0x assumption.
        rvol_val = 0.0
        metrics_d = getattr(alert, "metrics", {}) or {}
        has_sweep = False
        if isinstance(metrics_d, dict):
            rvol_raw = metrics_d.get("rvol")
            if rvol_raw is None:
                rvol_raw = metrics_d.get("rvol_val")
            rvol_val = float(rvol_raw) if rvol_raw is not None else 0.0
            signals = metrics_d.get("signals") or []
            smc_structural_signals = {
                "PDL_DEMAND_REJECTION",
                "PDH_SUPPLY_REJECTION",
                "DAY_HIGH_SUPPLY_REJECTION",
                "DAY_LOW_DEMAND_BOUNCE",
                "INTRADAY_CAPITULATION_TOP",
                "INTRADAY_CAPITULATION_BOTTOM",
                "DOUBLE_TOP_BREAKDOWN",
                "DOUBLE_BOTTOM_BREAKOUT",
                "VWAP_BREAKDOWN",
                "VWAP_RECLAIM",
                "VWAP_REJECTION",
                "VWAP_BOUNCE",
                "DAY_LOW_BREAKDOWN",
                "DAY_HIGH_BREAKOUT",
                "INSTITUTIONAL_EXPANSION_BREAKDOWN",
                "INSTITUTIONAL_EXPANSION_BREAKOUT",
                "TREND_PULLBACK_REJECTION",
                "TREND_PULLBACK_BOUNCE",
                "BEARISH_OB_CONFLUENCE",
                "BULLISH_OB_CONFLUENCE",
                "SUPPLY_ZONE_SWEEP",
                "DEMAND_ZONE_SWEEP",
                "TURTLE_SOUP_SWEEP",
                "SMC_SWEEP",
                "SMC_OB_RETEST",
            }
            has_sweep = bool(
                metrics_d.get("pdl_sweep")
                or metrics_d.get("pdh_sweep")
                or metrics_d.get("is_institutional_thrust")
                or any(s in smc_structural_signals for s in signals)
            )
            has_flow = bool(
                metrics_d.get("obv_divergence")
                in (
                    "BULLISH_DIVERGENCE",
                    "BEARISH_DIVERGENCE",
                    "BULLISH_CONVERGENCE",
                    "BEARISH_CONVERGENCE",
                )
                or metrics_d.get("dmi_triple_verdict")
                in (
                    "TRIPLE_BULLISH_CONFIRMED",
                    "TRIPLE_BEARISH_CONFIRMED",
                    "BULLISH_ESTABLISHED",
                    "BEARISH_ESTABLISHED",
                )
                or metrics_d.get("vsa_signal")
                in (
                    "ABSORPTION_BREAKOUT",
                    "STOPPING_VOLUME",
                    "EFFORT_VS_RESULT_BULLISH_ABSORPTION",
                )
            )
        is_elig, supp_reason = is_detector_eligible_for_regime(
            atype,
            regime,
            rvol=rvol_val,
            has_structural_sweep=has_sweep,
            direction=str(getattr(alert, "direction", "") or "").upper(),
            has_flow_confirmation=has_flow,
            symbol=clean_sym,
        )
        if not is_elig:
            if is_test_runner and getattr(regime, "regime", "") == "UNAVAILABLE":
                pass
            else:
                flags["risk_within_bounds"] = False
                return False, supp_reason, flags
    except Exception as e_rg:
        logger.debug(f"[AlertScrutiny] Regime check error: {e_rg}")

    # 3c-1. Tom Williams VSA Climax & False Breakout Sanity Gate
    act_plan = getattr(alert, "actionable_plan", {}) or {}
    is_spread = bool(
        (
            isinstance(act_plan, dict)
            and (
                act_plan.get("instrument_type") == "OPTION_SPREAD"
                or "SPREAD" in str(act_plan.get("action", "")).upper()
            )
        )
        or bool(metrics_d.get("hedge_plan"))
        or "SPREAD" in str(getattr(alert, "headline", "")).upper()
        or "SPREAD" in str(getattr(alert, "derivative_type", "")).upper()
    )
    vsa_sig = str(metrics_d.get("vsa_signal") or "").upper()
    if vsa_sig:
        u_spot = float(
            alert.underlying_spot or alert.trigger_level or alert.entry_price or alert.ltp or 0.0
        )
        u_vwap = float(metrics_d.get("vwap") or getattr(alert, "vwap", 0.0) or 0.0)
        is_breakout_type = atype in (
            "DOUBLE_BOTTOM_BREAKOUT",
            "DOUBLE_TOP_BREAKDOWN",
            "INSTITUTIONAL_EXPANSION_THRUST",
            "CAMARILLA_H4_BREAKOUT",
            "CAMARILLA_L4_BREAKDOWN",
            "DAY_HIGH_BREAKOUT",
            "DAY_LOW_BREAKDOWN",
            "ORB_BREAKOUT",
            "ORB_BREAKDOWN",
            "OPENING_DRIVE_IGNITION",
            "TREND_DAY_CONTINUATION",
            "STAGE_1_TO_2_EXPANSION",
        )
        if direction == "BULLISH" and vsa_sig in ("EFFORT_NO_RESULT_BEARISH", "NO_DEMAND"):
            if is_spread:
                logger.info(
                    f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: defined-risk hedged spread"
                )
            elif is_breakout_type and u_spot > 0 and u_vwap > 0 and u_spot >= u_vwap:
                logger.info(
                    f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: confirmed breakout trading above VWAP ({u_spot:.1f} >= {u_vwap:.1f})"
                )
            else:
                return (
                    False,
                    f"VSA Distribution Trap Veto: Bullish setup printed during {vsa_sig} (Smart money distributing into retail buying)",
                    flags,
                )
        elif direction == "BEARISH" and vsa_sig in ("STOPPING_VOLUME", "NO_SUPPLY"):
            if is_spread:
                logger.info(
                    f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: defined-risk hedged spread"
                )
            elif is_breakout_type and u_spot > 0 and u_vwap > 0 and u_spot <= u_vwap:
                logger.info(
                    f"[AlertScrutiny] {alert.alert_id} permitted despite {vsa_sig}: confirmed breakdown trading below VWAP ({u_spot:.1f} <= {u_vwap:.1f})"
                )
            else:
                return (
                    False,
                    f"VSA Absorption Spring Veto: Bearish setup printed during {vsa_sig} (Institutional limit orders absorbing selling)",
                    flags,
                )

    # 3d. Index Benchmark Intraday VWAP Direction Sanity Gate
    # Prevent taking Bullish setups when spot is trapped below VWAP, or Bearish setups when spot is riding above VWAP
    target_idx_vwap = (
        clean_sym
        if clean_sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX")
        else underlying_idx
    )
    if target_idx_vwap in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
        metrics_d = getattr(alert, "metrics", {}) or {}
        u_spot = float(
            getattr(alert, "underlying_spot", 0.0)
            or (metrics_d.get("spot") if isinstance(metrics_d, dict) else 0.0)
            or 0.0
        )
        u_vwap = float(
            (metrics_d.get("vwap") if isinstance(metrics_d, dict) else 0.0)
            or (getattr(alert, "vwap", 0.0) or 0.0)
        )
        if u_spot > 0 and u_vwap > 0:
            is_rev = bool(
                isinstance(metrics_d, dict)
                and (
                    metrics_d.get("pdl_sweep")
                    or metrics_d.get("pdh_sweep")
                    or metrics_d.get("choch")
                    or metrics_d.get("mss")
                    or metrics_d.get("v_bottom")
                    or metrics_d.get("v_top")
                    or any(
                        any(
                            kw in str(sig).upper()
                            for kw in (
                                "REVERSAL",
                                "ABSORPTION",
                                "SUPPLY_REJECTION",
                                "DEMAND_BOUNCE",
                                "CAPITULATION",
                                "V_BOTTOM",
                                "V_TOP",
                                "BEAR_TRAP",
                                "BULL_TRAP",
                            )
                        )
                        for sig in (metrics_d.get("signals") or [])
                    )
                    or any(
                        kw in str(getattr(alert, "headline", "")).upper()
                        for kw in (
                            "REVERSAL",
                            "ABSORPTION",
                            "SUPPLY REJECTION",
                            "DEMAND BOUNCE",
                            "CAPITULATION",
                            "V-BOTTOM",
                            "V-TOP",
                            "BEAR TRAP",
                            "BULL TRAP",
                        )
                    )
                    or any(
                        kw in str(getattr(alert, "summary", "")).upper()
                        for kw in (
                            "REVERSAL",
                            "ABSORPTION",
                            "SUPPLY REJECTION",
                            "DEMAND BOUNCE",
                            "CAPITULATION",
                            "V-BOTTOM",
                            "V-TOP",
                            "BEAR TRAP",
                            "BULL TRAP",
                        )
                    )
                )
            )
            if not is_rev:
                _fb_m = (
                    (getattr(alert, "details", {}) or {}).get("feature_bus")
                    if not isinstance(alert, dict)
                    else {}
                ) or {}
                _m_3d = metrics if isinstance(metrics, dict) else {}
                _v_slp = float(_m_3d.get("vwap_slope_atr") or _fb_m.get("vwap_slope_atr") or 0.0)
                _n_roc = float(_m_3d.get("normalized_roc") or _fb_m.get("normalized_roc") or 0.0)
                _p_d = getattr(alert, "actionable_plan", None)
                _is_pb_entry = bool(
                    isinstance(_p_d, dict)
                    and str(_p_d.get("entry_mode", "") or "").upper() == "LIMIT_ON_PULLBACK"
                )
                if _is_pb_entry:
                    is_rev = True
                elif direction in ("BULLISH", "LONG", "BUY") and _v_slp >= 0.08 and _n_roc >= 0.35:
                    is_rev = True
                elif (
                    direction in ("BEARISH", "SHORT", "SELL")
                    and _v_slp <= -0.08
                    and _n_roc <= -0.35
                ):
                    is_rev = True
            if direction in ("BULLISH", "LONG", "BUY") and u_spot < u_vwap and not is_rev:
                flags["level_coherence"] = False
                return (
                    False,
                    f"Anti-Trend VWAP Trap: Bullish index signal while spot (₹{u_spot:,.1f}) is trapped below intraday VWAP (₹{u_vwap:,.1f}) without structural reversal.",
                    flags,
                )
            elif direction in ("BEARISH", "SHORT", "SELL") and u_spot > u_vwap and not is_rev:
                flags["level_coherence"] = False
                return (
                    False,
                    f"Anti-Trend VWAP Trap: Bearish index signal while spot (₹{u_spot:,.1f}) is trading above intraday VWAP (₹{u_vwap:,.1f}) without structural rejection.",
                    flags,
                )

    flags["risk_within_bounds"] = True

    # 3d-2. Institutional CVD & Order Book Absorption Trap Shield
    # Eliminates bull traps into passive institutional distribution and bear traps into passive accumulation
    metrics_d = getattr(alert, "metrics", {}) or {}
    if isinstance(metrics_d, dict):
        cvd_bias = str(metrics_d.get("cvd_bias") or metrics_d.get("cvd_divergence") or "").upper()
        # Separate bid/ask quantity ratio (>1x) from bounded [-1, +1] OBI
        _raw_ratio = metrics_d.get("bid_ask_ratio") or metrics_d.get("depth_ratio")
        _raw_obi = (
            metrics_d.get("obi_50")
            if metrics_d.get("obi_50") is not None
            else (
                metrics_d.get("depth_imbalance")
                if metrics_d.get("depth_imbalance") is not None
                else metrics_d.get("order_book_depth_imbalance")
            )
        )
        depth_ratio = float(_raw_ratio) if _raw_ratio is not None else 1.0
        obi_val = (
            float(_raw_obi) if (_raw_obi is not None and -1.0 <= float(_raw_obi) <= 1.0) else None
        )
        if _raw_ratio is None and _raw_obi is not None and abs(float(_raw_obi)) > 1.0:
            depth_ratio = float(_raw_obi)
        depth_skew = str(metrics_d.get("depth_skew") or "").upper()

        is_breakout_type = any(
            kw in atype for kw in ("BREAKOUT", "ORB", "SPARK", "IGNITION", "EXPANSION", "MOMENTUM")
        )

        if is_breakout_type:
            # Bull Trap: Price breaking out up, but CVD indicates distribution or massive ask overhang
            if direction in ("BULLISH", "LONG", "BUY"):
                if cvd_bias in (
                    "BEARISH_ABSORPTION",
                    "BEARISH_DIVERGENCE",
                    "PASSIVE_DISTRIBUTION",
                ):
                    flags["order_book_sanctity_valid"] = False
                    flags["cvd_flow_valid"] = False
                    return (
                        False,
                        f"Order Flow CVD Exhaustion Veto / Bull Trap Veto: Passive institutional distribution / CVD divergence detected at resistance on {clean_sym} ({cvd_bias}).",
                        flags,
                    )
                if (depth_ratio > 3.0 and depth_skew == "SELLER_HEAVY") or (
                    obi_val is not None and obi_val <= -0.50
                ):
                    flags["order_book_sanctity_valid"] = False
                    return (
                        False,
                        f"Order Book Wall Trap: Massive ask depth overhang (ratio={depth_ratio:.1f}x, obi={obi_val}) at breakout resistance on {clean_sym}.",
                        flags,
                    )
            # Bear Trap: Price breaking down, but CVD indicates accumulation or massive bid floor
            elif direction in ("BEARISH", "SHORT", "SELL"):
                if cvd_bias in (
                    "BULLISH_ABSORPTION",
                    "BULLISH_DIVERGENCE",
                    "PASSIVE_ACCUMULATION",
                ):
                    flags["order_book_sanctity_valid"] = False
                    flags["cvd_flow_valid"] = False
                    return (
                        False,
                        f"Order Flow CVD Absorption Veto: Passive institutional accumulation / CVD divergence detected at support on {clean_sym} ({cvd_bias}). Aggressive sellers are being absorbed by passive institutional limit bids at the lows.",
                        flags,
                    )
                if (depth_ratio > 3.0 and depth_skew == "BUYER_HEAVY") or (
                    obi_val is not None and obi_val >= 0.50
                ):
                    flags["order_book_sanctity_valid"] = False
                    return (
                        False,
                        f"Order Book Floor Trap: Massive bid depth floor (ratio={depth_ratio:.1f}x, obi={obi_val}) at breakdown support on {clean_sym}.",
                        flags,
                    )

    # 3d-3. Cross-Asset Macro Transmission & Sector Catalyst Gate
    # Rejects single-stock setups fighting severe macro transmission headwinds
    # (e.g. Long Paints/Aviation when Brent Crude is spiking, or Long equities when India VIX is suffering a shock)
    try:
        brent_chg = None
        vix_chg = None
        if isinstance(metrics_d, dict):
            if "brent_change_pct" in metrics_d:
                brent_chg = float(metrics_d["brent_change_pct"])
            if "vix_change_pct" in metrics_d:
                vix_chg = float(metrics_d["vix_change_pct"])

        if (brent_chg is None or vix_chg is None) and not is_test_runner:
            try:
                from market.global_macro import get_global_macro_snapshot

                macro_rep = get_global_macro_snapshot(use_cache=True)
                if macro_rep and macro_rep.items:
                    if brent_chg is None and "brent" in macro_rep.items:
                        brent_chg = float(macro_rep.items["brent"].change_pct)
                    if vix_chg is None and "india_vix" in macro_rep.items:
                        vix_chg = float(macro_rep.items["india_vix"].change_pct)
            except Exception as e_m_fetch:
                logger.debug(f"[AlertScrutiny] Macro fetch skipped: {e_m_fetch}")

        is_bull = (
            direction in ("BULLISH", "LONG", "BUY") or getattr(alert, "option_type", "") == "CE"
        )
        is_bear = (
            direction in ("BEARISH", "SHORT", "SELL") or getattr(alert, "option_type", "") == "PE"
        )

        # 1. Brent Crude Transmission
        if brent_chg is not None:
            crude_consumers = (
                "ASIANPAINT",
                "BERGEPAINT",
                "KANSAINER",
                "INDIGO",
                "SPICEJET",
                "BPCL",
                "IOC",
                "HPCL",
            )
            crude_producers = ("ONGC", "OIL")

            if is_bull and clean_sym in crude_consumers and brent_chg >= 1.50:
                flags["macro_headwind_trap"] = True
                return (
                    False,
                    f"Macro Headwind Veto: Long setup in {clean_sym} rejected. Brent Crude spike (+{brent_chg:.1f}%) imposes severe input cost & margin compression.",
                    flags,
                )
            elif is_bear and clean_sym in crude_producers and brent_chg >= 2.0:
                flags["macro_headwind_trap"] = True
                return (
                    False,
                    f"Macro Tailwind Veto: Short setup in {clean_sym} rejected. Brent Crude surge (+{brent_chg:.1f}%) provides strong realization tailwind.",
                    flags,
                )

        # 2. India VIX Volatility Shock Gate
        if vix_chg is not None and vix_chg >= 5.0:
            is_pure_breakout = any(kw in atype for kw in ("BREAKOUT", "ORB", "IGNITION"))
            if is_pure_breakout and not is_option_premium_levels:
                conf_val = int(getattr(alert, "confidence", 0) or 0)
                if conf_val < 85:
                    flags["vix_shock_veto"] = True
                    return (
                        False,
                        f"Volatility Shock Veto: India VIX spike (+{vix_chg:.1f}%) triggers breakout whipsaw risk. Setup requires conviction >= 85 (current: {conf_val}).",
                        flags,
                    )
    except Exception as e_macro:
        logger.debug(f"[AlertScrutiny] Macro transmission check note: {e_macro}")

    # 3e. Universal Falcon & Cheetah Single-Stock Equity Adaptive Regime Gate
    # Eliminates consolidation false breakouts and whipsaw traps in cash equities & stock options
    metrics_d = getattr(alert, "metrics", {}) or {}
    target_eval_sym = None
    target_eval_spot = ltp

    _is_neutral_spread = bool(
        direction in ("NEUTRAL", "IRON_CONDOR")
        or getattr(alert, "derivative_type", "") == "SPREAD"
        or atype
        in (
            "DEFINED_RISK_NEUTRAL",
            "IRON_CONDOR",
            "CREDIT_SPREAD",
            "CREDIT_VERTICAL_SPREAD",
        )
        or "IRON_CONDOR"
        in str((metrics or {}).get("strategy", "") if isinstance(metrics, dict) else "").upper()
    )
    if (
        not is_option_premium_levels
        and not _is_neutral_spread
        and clean_sym not in scrutiny_facade().COMMODITY_MIN_SL_FLOORS
        and clean_sym not in scrutiny_facade().INDEX_MIN_SL_FLOORS
    ):
        target_eval_sym = clean_sym
        target_eval_spot = ltp
    elif is_option_premium_levels or atype == "OPTIONS_MOMENTUM":
        try:
            from engine.synthetic_sl import extract_underlying_symbol

            cand_und = extract_underlying_symbol(alert)
            if (
                cand_und
                and cand_und not in scrutiny_facade().COMMODITY_MIN_SL_FLOORS
                and cand_und not in scrutiny_facade().INDEX_MIN_SL_FLOORS
            ):
                target_eval_sym = cand_und
                target_eval_spot = float(
                    (metrics_d or {}).get("underlying_ltp")
                    or (metrics_d or {}).get("spot")
                    or (metrics_d or {}).get("underlying_spot")
                    or 0.0
                )
        except Exception:
            target_eval_sym = None

    if target_eval_sym:
        is_breakout_candidate = (
            atype
            in (
                "BREAKOUT",
                "ORB_BREAKOUT",
                "SQUEEZE_BREAKOUT",
                "INTRADAY_EQUITY",
                "MOMENTUM",
                "STAGE_1_TO_2_EXPANSION",
                "PATTERN_COILING",
                "SWING_INFLECTION",
                "INTRADAY_MOVER_IGNITED",
                "INTRADAY_MOVER_SPARK",
                "VOLUME_EXPANSION",
                "SPARK",
                "OPTIONS_MOMENTUM",
            )
            or "BREAKOUT" in atype
            or "ORB" in atype
            or "MOMENTUM" in atype
        )
        if is_breakout_candidate:
            try:
                from engine.equity_adaptive_regime import evaluate_equity_adaptive_regime

                ref_dt = None
                if getattr(alert, "created_at", None):
                    try:
                        clean_ts = str(alert.created_at).replace(" IST", "").strip()
                        ref_dt = (
                            scrutiny_facade().datetime.fromisoformat(clean_ts).replace(tzinfo=IST)
                        )
                    except Exception as e_suppressed:
                        logger.debug(
                            f"[engine.alert_scrutiny] Non-fatal exception suppressed: {e_suppressed}"
                        )

                decision = evaluate_equity_adaptive_regime(
                    symbol=target_eval_sym,
                    spot=target_eval_spot,
                    ref_time=ref_dt,
                    metrics=metrics_d if isinstance(metrics_d, dict) else None,
                )

                cheetah = decision.cheetah
                falcon = decision.falcon
                flags["cheetah_mandate"] = cheetah.mandate
                flags["falcon_environment"] = falcon.overall_environment

                if cheetah.mandate == "CHEETAH_STALKING_PRESERVE_CAPITAL":
                    rvol_val = float(
                        (metrics_d or {}).get("rvol", 0.0)
                        or (metrics_d or {}).get("rvol_val", 0.0)
                        or (metrics_d or {}).get("tod_rvol", 0.0)
                        or getattr(alert, "rvol", 0.0)
                        or 1.0
                    )
                    is_thrust = bool(
                        (metrics_d or {}).get("is_institutional_thrust")
                        or (metrics_d or {}).get("institutional_thrust")
                    )
                    has_sweep = bool(
                        (metrics_d or {}).get("pdl_sweep")
                        or (metrics_d or {}).get("pdh_sweep")
                        or (metrics_d or {}).get("turtle_soup")
                    )
                    is_pullback_attr = getattr(alert, "is_pullback_or_absorption", False)
                    is_pullback = is_pullback_attr is True or (
                        isinstance(is_pullback_attr, bool) and is_pullback_attr
                    )
                    if not is_pullback:
                        try:
                            from engine.alert_model import is_pullback_or_absorption_setup

                            is_pullback = is_pullback_or_absorption_setup(alert)
                        except Exception:
                            is_pullback = False

                    if (
                        rvol_val < cheetah.min_required_rvol
                        and not is_thrust
                        and not has_sweep
                        and not is_pullback
                    ):
                        flags["equity_regime_valid"] = False
                        item_lbl = (
                            f"Underlying stock {target_eval_sym}"
                            if target_eval_sym != clean_sym
                            else clean_sym
                        )
                        return (
                            False,
                            f"Falcon Chop Trap Veto: {item_lbl} in severe consolidation chop "
                            f"(CHOP {falcon.chop_index:.1f} >= 61.8 or ADX {falcon.adx_14:.1f} < 20.0). "
                            f"Routine breakouts have high failure rate; preserve capital. "
                            f"Mandate institutional thrust (RVOL {rvol_val:.2f}x < {cheetah.min_required_rvol:.1f}x) "
                            f"or spring reclaim.",
                            flags,
                        )
                flags["equity_regime_valid"] = True
            except Exception as e_eq_regime:
                logger.debug(
                    f"[AlertScrutiny] Equity adaptive regime check bypassed: {e_eq_regime}"
                )
                flags["equity_regime_valid"] = True

    # 3f. Mandatory Non-Zero RVOL Invariant Gate (Flaw 5)
    # Every directional breakout/thrust setup MUST have verified positive relative volume. Zero/null is prohibited.
    is_options_momentum = atype == "OPTIONS_MOMENTUM"
    if is_options_momentum:
        # This detector uses contract-level turnover, not underlying RVOL. Require
        # actual option-chain volume and OI evidence; never infer either from prose,
        # a test runner, or a missing-data default.
        option_volume = (metrics_d or {}).get("volume")
        option_oi = (metrics_d or {}).get("oi")
        try:
            option_volume = float(option_volume)
            option_oi = float(option_oi)
        except (TypeError, ValueError):
            option_volume = option_oi = 0.0
        if (
            not math.isfinite(option_volume)
            or not math.isfinite(option_oi)
            or option_volume <= 0.0
            or option_oi <= 0.0
        ):
            flags["option_volume_valid"] = False
            return (
                False,
                f"Unverified Option Turnover Veto: {clean_sym} options momentum lacks positive contract volume and OI evidence.",
                flags,
            )
        flags["option_volume_valid"] = True

    is_breakout_type = atype in (
        "BREAKOUT",
        "ORB_BREAKOUT",
        "OPENING_RANGE_BREAKOUT",
        "SQUEEZE_BREAKOUT",
        "AFTERNOON_THRUST",
        "OPENING_DRIVE",
    )
    if is_breakout_type and (
        str((metrics_d or {}).get("golden_goose_sleeve") or "").upper().strip() != "S1_0DTE_BO_EMA"
    ):
        rvol_raw = (metrics_d or {}).get("rvol")
        rvol_m = float(
            rvol_raw
            if rvol_raw is not None
            else ((metrics_d or {}).get("tod_rvol") or getattr(alert, "rvol", None) or 0.0)
        )
        if rvol_m <= 0.0:
            flags["rvol_valid"] = False
            return (
                False,
                f"Unverified Volume Veto: {clean_sym} directional breakout setup lacks verified positive relative volume (RVOL={rvol_m}). Silent defaulting is prohibited.",
                flags,
            )
        flags["rvol_valid"] = True

    # 3g. Pre-Entry Velocity & Stagnation Immunity Gate (Flaw 7)
    # Eliminates setups destined to stall before trade entry
    if is_breakout_type:
        adr_consumed = float((metrics_d or {}).get("adr_consumed_pct", 0.0) or 0.0)
        is_opening_type = atype.startswith("ORB") or atype.startswith("OPENING_DRIVE")
        is_pm = atype in ("AFTERNOON_THRUST", "AFTERNOON_IGNITION", "POWER_HOUR_THRUST") or (
            not is_opening_type and alert_time is not None and alert_time >= dtime(13, 0)
        )
        is_tight_coil = bool((metrics_d or {}).get("is_tight_midday_coil"))
        max_adr_allowed = 120.0 if (is_pm or is_tight_coil) else 65.0

        if adr_consumed > max_adr_allowed:
            flags["stagnation_immunity_valid"] = False
            return (
                False,
                f"Stagnation Fuel Exhaustion Veto: {clean_sym} daily range is {adr_consumed:.1f}% consumed (> {max_adr_allowed:.0f}% limit). High stagnation risk.",
                flags,
            )

        is_choked = (metrics_d or {}).get("is_runway_choked")
        if is_choked is True:
            obs_mult = float((metrics_d or {}).get("obstacle_runway_atr_multiple", 0.0) or 0.0)
            flags["stagnation_immunity_valid"] = False
            return (
                False,
                f"Obstacle Runway Veto: {clean_sym} entry is choked by immediate structural roadblock ({obs_mult:.2f}x ATR < 1.5x ATR). Setup will stall into resistance.",
                flags,
            )
        flags["stagnation_immunity_valid"] = True
    # Unified Adaptive Loop Advisory (read-only SSOT: regime hysteresis, soft probs, contextual CB & skew)
    try:
        from engine.contextual_cb import evaluate_contextual_confidence
        from engine.orthogonal_scoring import compute_skew_aware_wing_bias
        from engine.unified_regime_state import update_unified_regime_state

        _m_d = metrics_d if isinstance(metrics_d, dict) else {}
        _u_snap = update_unified_regime_state(
            clean_sym,
            day_archetype=_m_d.get("day_archetype"),
            cpr_type=_m_d.get("cpr_type"),
            adx_14=_m_d.get("adx_14") or _m_d.get("adx"),
            chop_index=_m_d.get("chop_14") or _m_d.get("choppiness_index"),
            adr_exhaustion_pct=_m_d.get("adr_consumed_pct"),
            net_gex_regime=str(_m_d.get("net_gex_regime") or "UNAVAILABLE"),
            live_vix=_m_d.get("india_vix") or _m_d.get("vix"),
            bocpd_break=bool(_m_d.get("bocpd_break", False)),
            event_shield_active=bool(_m_d.get("event_shield_active", False)),
        )
        _dte_raw = _m_d.get("dte") if _m_d.get("dte") is not None else _m_d.get("dte_days")
        if _dte_raw is None:
            _exp_raw = (
                getattr(alert, "expiry_date", None) or _m_d.get("expiry_date") or _m_d.get("expiry")
            )
            if _exp_raw:
                try:
                    from datetime import date as _date_cls, datetime as _dt_cls
                    from config.constants import IST as _IST_CB

                    _exp_d = _date_cls.fromisoformat(str(_exp_raw).strip()[:10])
                    _dte_raw = max(0, (_exp_d - _dt_cls.now(_IST_CB).date()).days)
                except (ValueError, TypeError):
                    _dte_raw = None
        _cb_ctx = evaluate_contextual_confidence(
            alert_type=atype,
            regime=_u_snap.state,
            dte=int(_dte_raw) if _dte_raw is not None else None,
        )
        if isinstance(alert.metrics, dict):
            alert.metrics["unified_regime"] = _u_snap.to_dict()
            alert.metrics["contextual_cb"] = _cb_ctx.to_dict()
            alert.metrics["skew_wing_bias"] = compute_skew_aware_wing_bias(_m_d.get("iv_skew_25d"))
    except Exception as _exc_adapt:
        logger.debug("[regime_and_flow] Adaptive advisory skipped: %s", _exc_adapt)
    if "act_plan" in locals():
        ctx.act_plan = locals()["act_plan"]
    if "alert_time" in locals():
        ctx.alert_time = locals()["alert_time"]
    if "atype" in locals():
        ctx.atype = locals()["atype"]
    if "clean_sym" in locals():
        ctx.clean_sym = locals()["clean_sym"]
    if "clean_ts" in locals():
        ctx.clean_ts = locals()["clean_ts"]
    if "direction" in locals():
        ctx.direction = locals()["direction"]
    if "flags" in locals():
        ctx.flags = locals()["flags"]
    if "is_breakout_type" in locals():
        ctx.is_breakout_type = locals()["is_breakout_type"]
    if "is_bull" in locals():
        ctx.is_bull = locals()["is_bull"]
    if "is_option_premium_levels" in locals():
        ctx.is_option_premium_levels = locals()["is_option_premium_levels"]
    if "is_pullback" in locals():
        ctx.is_pullback = locals()["is_pullback"]
    if "is_pullback_attr" in locals():
        ctx.is_pullback_attr = locals()["is_pullback_attr"]
    if "is_spread" in locals():
        ctx.is_spread = locals()["is_spread"]
    if "is_test_runner" in locals():
        ctx.is_test_runner = locals()["is_test_runner"]
    if "is_thrust" in locals():
        ctx.is_thrust = locals()["is_thrust"]
    if "ltp" in locals():
        ctx.ltp = locals()["ltp"]
    if "metrics" in locals():
        ctx.metrics = locals()["metrics"]
    if "metrics_d" in locals():
        ctx.metrics_d = locals()["metrics_d"]
    if "rvol_val" in locals():
        ctx.rvol_val = locals()["rvol_val"]
    if "s" in locals():
        ctx.s = locals()["s"]
    if "sig" in locals():
        ctx.sig = locals()["sig"]
    if "u_spot" in locals():
        ctx.u_spot = locals()["u_spot"]
    if "u_vwap" in locals():
        ctx.u_vwap = locals()["u_vwap"]
    if "underlying_idx" in locals():
        ctx.underlying_idx = locals()["underlying_idx"]
    return True, "", flags
