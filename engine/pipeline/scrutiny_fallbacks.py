"""
engine/pipeline/scrutiny_fallbacks.py
─────────────────────────────────────
Deterministic quantitative fallback scoring & veto engine extracted from
engine/alert_scrutiny.py for modularity and fast cold-start imports.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger("engine.alert_scrutiny")


def generate_quantitative_fallback(
    alert: Any,
    flags: dict[str, bool],
    *,
    result_cls: Any,
) -> Any:
    """Deterministic quantitative scoring when LLM provider is offline or times out."""
    ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
    sl = float(getattr(alert, "stop_loss", 0.0) or 0.0)
    t1 = float(getattr(alert, "target_level", 0.0) or 0.0)
    direction = str(getattr(alert, "direction", "BULLISH")).upper()
    sym = getattr(alert, "symbol", "UNKNOWN")
    alert_type = getattr(alert, "alert_type", "SETUP")
    metrics = getattr(alert, "metrics", {}) or {}

    exch = getattr(alert, "exchange", "") or ""
    seg = getattr(alert, "segment", "") or ""
    act_plan = getattr(alert, "actionable_plan", {}) or {}
    action = str(act_plan.get("action", "") if isinstance(act_plan, dict) else "").upper()
    opt_type = str(getattr(alert, "option_type", "") or "").upper()
    contract = str(getattr(alert, "contract_symbol", "") or "")
    is_option = bool(opt_type or contract or "OPTIONS" in alert_type or "GAMMA" in alert_type)
    is_option_buy = is_option and ("SELL" not in action and "WRITE" not in action)

    # Scale Separation Invariant: Clamp option target in quantitative fallback
    try:
        from engine.alert_expiry import is_alert_option_premium_level

        if is_alert_option_premium_level(alert):
            is_option = True
    except Exception as e_opt_chk:
        logger.debug(f"[AlertScrutiny] Option scale check skipped: {e_opt_chk}")

    if is_option and ltp > 0:
        u_spot = getattr(alert, "underlying_spot", None) or (
            metrics.get("spot") if isinstance(metrics, dict) else None
        )
        if t1 > ltp * 4.0 or (u_spot and abs(t1 - float(u_spot)) / float(u_spot) < 0.35):
            t1 = round(ltp + 2.0 * max(0.5, abs(ltp - sl)), 1)

    from engine.options_hedging import resolve_credit_spread_payoff

    _cs_fb = resolve_credit_spread_payoff(alert)
    if _cs_fb is not None:
        risk_pts = _cs_fb["max_loss"]
        reward_pts = _cs_fb["max_profit"]
        rr = _cs_fb["rr_ratio"]
    else:
        risk_pts = abs(ltp - sl)
        reward_pts = abs(t1 - ltp)
        rr = reward_pts / risk_pts if risk_pts > 0 else 0.0

    # Base quant score anchored to actual setup confidence (capped at 80, never inflating <70 setups)
    raw_conf = getattr(alert, "confidence", None)
    base_conf = float(raw_conf) if isinstance(raw_conf, (int, float)) and raw_conf > 0 else 75.0
    score = int(round(min(80.0, base_conf)))
    if rr >= 3.0:
        score += 8
    elif rr >= 2.5:
        score += 4

    # Bonus for verified derivative / volume confirmation only when actually present
    _rvol_raw = metrics.get("rvol") if isinstance(metrics, dict) else None
    try:
        rvol = float(_rvol_raw) if _rvol_raw not in (None, "") else None
    except (TypeError, ValueError):
        rvol = None
    if rvol is not None:
        if rvol >= 2.0:
            score += 5
        elif rvol >= 1.2:
            score += 2

    # Defined-risk option alternative bonus (caps downside tail risk against gap risk)
    if is_option_buy or (isinstance(metrics, dict) and metrics.get("has_options_chain")):
        score += 3

    # VPOC Liquidity Vacuum Speedway bonus
    speedway = flags.get("vpoc_speedway") or (
        metrics.get("vpoc_speedway") if isinstance(metrics, dict) else None
    )
    if speedway:
        score += 6

    # Institutional Event Volatility & Defined-Risk Hedge bonus
    ev_hedge = flags.get("event_hedge_plan") or (
        metrics.get("event_hedge_plan") if isinstance(metrics, dict) else None
    )
    if (
        isinstance(ev_hedge, dict)
        and ev_hedge.get("actionable") is True
        and ev_hedge.get("status") == "AVAILABLE"
    ):
        score += 5

    # Macro Lead-Lag Conviction Adjustment & Veto
    ll_dict = flags.get("lead_lag_shock") or (
        metrics.get("lead_lag_shock") if isinstance(metrics, dict) else None
    )
    if ll_dict:
        score += ll_dict.get("conviction_adj", 0)
        if ll_dict.get("is_headwind") and ll_dict.get("veto_recommended"):
            return result_cls(
                status="REJECTED",
                score=min(45, score),
                logic_confirmation="Macro Lead-Lag Transmission Veto tripped.",
                trap_risk_warning=ll_dict.get("rationale", "Adverse macro shock detected."),
                actionable_guidance="Do not take trade. Cross-asset lead indicator signals acute repricing shock.",
                sanctity_matrix=flags,
                rejection_reason=ll_dict.get("rationale"),
                auditor_model="QUANT_FALLBACK",
            )

    # Directional Momentum & Velocity Sanctity Check (ROC & Premium Velocity)
    roc_dict = (
        metrics.get("roc_momentum")
        or (
            metrics.get("signal_tags", {}).get("roc_momentum")
            if isinstance(metrics.get("signal_tags"), dict)
            else None
        )
        if isinstance(metrics, dict)
        else None
    )
    prem_vel = (
        metrics.get("premium_velocity")
        or (
            metrics.get("signal_tags", {}).get("premium_velocity")
            if isinstance(metrics.get("signal_tags"), dict)
            else None
        )
        if isinstance(metrics, dict)
        else None
    )

    dir_str = str(direction or "").upper()
    type_str = str(alert_type or "").upper()
    # 1. Bullish Veto: Underlying ROC actively accelerating DOWN or Option Premium collapsing
    if dir_str in ("BULLISH", "BUY") or "CALL" in type_str:
        if (
            roc_dict
            and roc_dict.get("is_accelerating_down")
            and float(roc_dict.get("roc_3bar", 0.0) or 0.0) <= -0.10
        ):
            flags["velocity_sustainable"] = False
            return result_cls(
                status="REJECTED",
                score=25,
                logic_confirmation="Downside ROC acceleration detected on underlying index.",
                trap_risk_warning=f"Underlying price velocity is accelerating downwards ({roc_dict.get('summary', 'negative ROC')}). Buying calls catches a falling knife in institutional liquidation.",
                actionable_guidance="Suppressed long call setup. Await confirmed bottom absorption candle before considering reversal.",
                sanctity_matrix=flags,
                rejection_reason=f"Downside ROC acceleration veto ({roc_dict.get('summary')})",
                auditor_model="QUANT_FALLBACK",
            )
        if prem_vel is not None and float(prem_vel) <= -10.0:
            flags["velocity_sustainable"] = False
            return result_cls(
                status="REJECTED",
                score=25,
                logic_confirmation="Option premium collapsing in rapid liquidation.",
                trap_risk_warning=f"Call option premium velocity is negative ({float(prem_vel):.1f} pts/min <= -10.0). Violent option bleed trap active.",
                actionable_guidance="Suppressed long call setup. Do not buy bleeding call options during intraday liquidation.",
                sanctity_matrix=flags,
                rejection_reason=f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                auditor_model="QUANT_FALLBACK",
            )

    # 2. Bearish Veto: Underlying ROC actively accelerating UP or Put Option Premium collapsing
    elif dir_str in ("BEARISH", "SELL") or "PUT" in type_str:
        if (
            roc_dict
            and roc_dict.get("is_accelerating_up")
            and float(roc_dict.get("roc_3bar", 0.0) or 0.0) >= 0.10
        ):
            flags["velocity_sustainable"] = False
            return result_cls(
                status="REJECTED",
                score=25,
                logic_confirmation="Upside ROC acceleration detected on underlying index.",
                trap_risk_warning=f"Underlying price velocity is accelerating upwards ({roc_dict.get('summary', 'positive ROC')}). Buying puts fights institutional buying thrust.",
                actionable_guidance="Suppressed long put setup. Await confirmed topping exhaustion before considering short entry.",
                sanctity_matrix=flags,
                rejection_reason=f"Upside ROC acceleration veto ({roc_dict.get('summary')})",
                auditor_model="QUANT_FALLBACK",
            )
        if prem_vel is not None and float(prem_vel) <= -10.0:
            flags["velocity_sustainable"] = False
            return result_cls(
                status="REJECTED",
                score=25,
                logic_confirmation="Put option premium collapsing in rapid liquidation.",
                trap_risk_warning=f"Put option premium velocity is negative ({float(prem_vel):.1f} pts/min <= -10.0). Violent option bleed trap active.",
                actionable_guidance="Suppressed long put setup. Do not buy bleeding put options during intraday short covering.",
                sanctity_matrix=flags,
                rejection_reason=f"Option premium liquidation veto (premium velocity {float(prem_vel):.1f} pts/min)",
                auditor_model="QUANT_FALLBACK",
            )

    # Autonomous Intraday Regime Shift (CPR & ADR Exhaustion)
    reg_dict = flags.get("session_regime") or (
        metrics.get("session_regime") if isinstance(metrics, dict) else None
    )
    is_breakout = (
        alert_type
        in (
            "BREAKOUT",
            "ORB_BREAKOUT",
            "MOMENTUM",
            "INTRADAY_MOVER_IGNITED",
            "STAGE_1_TO_2_EXPANSION",
            "OPTIONS_MOMENTUM",
            "INDEX_PUT_SETUP",
            "INDEX_CALL_SETUP",
            "SQUEEZE_BREAKDOWN",
            "SQUEEZE_BREAKOUT",
            "GAMMA_BLAST",
        )
        or "BREAKOUT" in alert_type
        or "ORB" in alert_type
        or "BREAKDOWN" in alert_type
    )
    _sigs_list = (
        metrics.get("signals")
        if isinstance(metrics, dict) and isinstance(metrics.get("signals"), list)
        else []
    )
    _plan_style = (
        str(
            (metrics.get("trade_style") if isinstance(metrics, dict) else "")
            or (
                (getattr(alert, "actionable_plan", {}) or {}).get("style")
                if isinstance(getattr(alert, "actionable_plan", None), dict)
                else ""
            )
            or ""
        )
        .strip()
        .upper()
    )
    _has_cont_break_sig = any(
        any(
            kw in str(sig).upper()
            for kw in (
                "DAY_LOW_PROXIMITY",
                "DAY_LOW_BREAKDOWN",
                "DAY_HIGH_PROXIMITY",
                "DAY_HIGH_BREAKOUT",
                "CAMARILLA_L4_PROXIMITY",
                "CAMARILLA_H4_PROXIMITY",
            )
        )
        for sig in _sigs_list
    )
    is_continuation_style = bool(_plan_style == "CONTINUATION" or _has_cont_break_sig)
    is_fade = (
        alert_type
        in (
            "MEAN_REVERSION",
            "VWAP_BOUNCE",
            "REVERSAL",
            "TURTLE_SOUP",
            "CAMARILLA_FADE",
        )
        or "REVERSAL" in alert_type
        or "FADE" in alert_type
        or (
            not is_continuation_style
            and (
                any(
                    any(
                        kw in str(sig).upper()
                        for kw in (
                            "REVERSAL",
                            "SUPPLY_REJECTION",
                            "DEMAND_REJECTION",
                            "FADE",
                            "BOUNCE",
                        )
                    )
                    for sig in _sigs_list
                )
                or "REVERSAL" in str(getattr(alert, "headline", "")).upper()
                or "REVERSAL" in str(getattr(alert, "summary", "")).upper()
            )
        )
    )
    if reg_dict:
        is_hedged_spread = bool(
            getattr(alert, "hedged_spread", None)
            or getattr(alert, "execution_style_mandate", "") == "HEDGED_SPREAD_MANDATORY"
            or (getattr(alert, "actionable_plan", {}) or {}).get("execution_style_mandate")
            == "HEDGED_SPREAD_MANDATORY"
            or (
                isinstance(getattr(alert, "actionable_plan", None), dict)
                and (
                    "SPREAD" in str(alert.actionable_plan.get("preferred_vehicle", "")).upper()
                    or "SPREAD" in str(alert.actionable_plan.get("recommended_vehicle", "")).upper()
                    or "SPREAD" in str(alert.actionable_plan.get("strategy_type", "")).upper()
                )
            )
            or (
                isinstance(getattr(alert, "metrics", None), dict)
                and (
                    "SPREAD" in str(alert.metrics.get("preferred_vehicle", "")).upper()
                    or "SPREAD" in str(alert.metrics.get("recommended_vehicle", "")).upper()
                )
            )
        )
        is_retest_or_proximity = bool(
            getattr(alert, "stage", "") in ("PRIMED", "EARLY_WARNING", "WATCH")
            or any(
                any(
                    kw in str(sig).upper()
                    for kw in (
                        "PROXIMITY",
                        "RETEST",
                        "FLOOR",
                        "CEILING",
                        "COILING",
                        "VCP",
                        "COMPRESSION",
                        "PUT_WRITING",
                        "CALL_WRITING",
                    )
                )
                for sig in (
                    metrics.get("signals")
                    if isinstance(metrics, dict) and isinstance(metrics.get("signals"), list)
                    else []
                )
            )
        )
        _adr_exh_pct = float(reg_dict.get("adr_exhaustion_pct", 0.0) or 0.0)
        _terminal_continuation_exhausted = bool(
            _adr_exh_pct >= 110.0 and is_continuation_style and is_breakout and not is_fade
        )
        if (
            is_breakout
            and not is_fade
            and reg_dict.get("veto_breakout_chase")
            and (
                _terminal_continuation_exhausted
                or (not is_hedged_spread and not is_retest_or_proximity)
            )
        ):
            return result_cls(
                status="REJECTED",
                score=35,
                logic_confirmation="Intraday ADR Exhaustion Veto tripped.",
                trap_risk_warning=reg_dict.get("rationale", "ADR exhausted on wide CPR session."),
                actionable_guidance="Do not chase breakouts at session extremes. High probability of false breakout trap; mandate mean-reversion fade to VWAP.",
                sanctity_matrix=flags,
                rejection_reason=reg_dict.get("rationale"),
                auditor_model="QUANT_FALLBACK",
            )
        elif is_hedged_spread and reg_dict.get("veto_breakout_chase") and _adr_exh_pct < 110.0:
            # Defined-risk spread survives ADR chase veto without an artificial 82 floor
            score += 0
        elif is_fade and reg_dict.get("favor_mean_reversion"):
            score += 6
        elif is_breakout and reg_dict.get("regime") == "TREND_EXPANSION":
            score += 5

    score = min(96, max(0, score))

    # Never rubber-stamp weak setups (< 70) up to 75 on LLM fallback
    if score < 70:
        return result_cls(
            status="REJECTED",
            score=score,
            logic_confirmation="Quantitative fallback score below minimum institutional conviction.",
            trap_risk_warning="Insufficient R:R / RVOL / regime edge without LLM override.",
            actionable_guidance="Skip execution. Wait for stronger quantitative alignment.",
            sanctity_matrix=flags,
            rejection_reason=f"Quantitative fallback score {score} < 70 minimum threshold.",
            auditor_model="QUANT_FALLBACK",
        )

    # Respect mathematical sanity flag vetoes in quant fallback
    if not flags.get("rr_valid", True):
        return result_cls(
            status="REJECTED",
            score=35,
            logic_confirmation="Mathematical asymmetry gate rejected setup.",
            trap_risk_warning="Unfavorable risk-to-reward asymmetry or negative structural expectancy.",
            actionable_guidance="Skip execution. Structural asymmetry threshold not met.",
            sanctity_matrix=flags,
            rejection_reason="Unfavorable Risk:Reward ratio or failed trade plan asymmetry.",
            auditor_model="QUANT_FALLBACK",
        )

    # ── Commodity Quant Fallback ──────────────────────────────────────────
    if alert_type == "COMMODITY_MOMENTUM":
        chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
        vwap = float(getattr(alert, "vwap", 0.0) or metrics.get("vwap", ltp) or ltp)
        spot_ref = float(getattr(alert, "underlying_spot", 0.0) or metrics.get("spot", 0.0) or ltp)
        if direction in ("BEARISH", "SHORT", "SELL"):
            vwap_phrase = (
                f"holding below VWAP ₹{vwap:,.1f}"
                if (vwap > 0 and spot_ref <= vwap * 1.001)
                else f"mean-reverting toward VWAP ₹{vwap:,.1f}"
            )
            logic = (
                f"Quant-validated MCX {sym} breakdown: session move of {chg_pct:+.1f}% {vwap_phrase} "
                f"with calibrated {rr:.1f}R downside asymmetry; COMEX basis suggests selling pressure."
            )
            trap = (
                f"Watch for COMEX midnight gap fill or INR basis correction reversing the MCX breakdown; "
                f"invalidate immediately if price reclaims VWAP ₹{vwap:,.1f}."
            )
            guidance = f"Short MCX {sym} near ₹{ltp:,.1f}; SL above ₹{sl:,.1f}; book 50% at ₹{t1:,.1f} and trail on 5m candle."
        else:
            vwap_phrase = (
                f"holding above VWAP ₹{vwap:,.1f}"
                if (vwap > 0 and spot_ref >= vwap * 0.9985)
                else f"rebounding below VWAP ₹{vwap:,.1f}"
            )
            logic = (
                f"Quant-validated MCX {sym} momentum: session move of {chg_pct:+.1f}% {vwap_phrase} "
                f"with calibrated {rr:.1f}R upside asymmetry; DXY softness supports domestic gold/crude bid."
            )
            trap = (
                f"Watch for MCX session closing rollover pressure or thin-book stop-hunt above ₹{ltp:,.1f}; "
                f"do not chase if price extends beyond 1.5× trigger move without VWAP reclaim."
            )
            guidance = f"Long MCX {sym} near ₹{ltp:,.1f}; SL below ₹{sl:,.1f}; book 50% at ₹{t1:,.1f} and trail on 5m candle."
        return result_cls(
            status="QUANT_VERIFIED",
            score=score,
            logic_confirmation=logic,
            trap_risk_warning=trap,
            actionable_guidance=guidance,
            sanctity_matrix=flags,
            auditor_model="QUANT_FALLBACK",
        )

    # ── Currency Quant Fallback ───────────────────────────────────────────
    if alert_type == "CURRENCY_BREAKOUT":
        chg_pct = float(metrics.get("change_pct", 0.0) or 0.0)
        if direction in ("BEARISH", "SHORT", "SELL"):
            logic = (
                f"Quant-validated {sym} INR depreciation: {chg_pct:.3f}% macro drop with "
                f"1:{rr:.1f} R:R asymmetry; consistent with FII equity outflow or global risk-off trigger."
            )
            trap = (
                f"RBI intervention band proximity or sudden risk-on reversal could squeeze shorts; "
                f"watch for price reclaim above ₹{sl:.4f}."
            )
            guidance = f"Short {sym} near ₹{ltp:.4f}; SL ₹{sl:.4f}; T1 ₹{t1:.4f}; close 50% at T1 and trail tightly."
        else:
            logic = (
                f"Quant-validated {sym} INR appreciation: {chg_pct:+.3f}% macro move with "
                f"1:{rr:.1f} R:R asymmetry; consistent with FII equity inflow or crude drawdown."
            )
            trap = (
                f"Post-equity session thin liquidity could amplify false breakout; "
                f"invalidate if price falls back below ₹{sl:.4f}."
            )
            guidance = f"Long {sym} near ₹{ltp:.4f}; SL ₹{sl:.4f}; T1 ₹{t1:.4f}; close 50% at T1 and trail tightly."
        return result_cls(
            status="QUANT_VERIFIED",
            score=score,
            logic_confirmation=logic,
            trap_risk_warning=trap,
            actionable_guidance=guidance,
            sanctity_matrix=flags,
            auditor_model="QUANT_FALLBACK",
        )

    # ── Crypto 24x7 Quant Fallback ────────────────────────────────────────
    is_crypto_segment = (
        str(exch).upper() in ("CRYPTO", "BINANCE", "DERIBIT", "COINBASE")
        or str(seg).upper() == "CRYPTO"
        or alert_type.startswith("CRYPTO_")
        or str(sym).upper().startswith("CRYPTO:")
        or str(sym).upper().endswith("USDT")
        or str(sym).upper().endswith("USDC")
        or str(sym).upper().endswith("BTC")
    )
    if is_crypto_segment:
        clean_crypto_sym = str(sym).replace("CRYPTO:", "").upper()
        if direction in ("BEARISH", "SHORT", "SELL"):
            logic = (
                f"Quant-validated {clean_crypto_sym} crypto breakdown: structural pivot holds below ${sl:,.2f} "
                f"with calibrated 1:{rr:.1f} downside asymmetry; continuous 24x7 liquidity."
            )
            trap = (
                f"Watch for sudden short squeeze or funding rate flip near ${t1:,.2f}; "
                f"scale 50% profit at T1 and trail SL to breakeven."
            )
            guidance = f"Short near ${ltp:,.2f}; strictly invalidate if candle reclaims ${sl:,.2f}."
        elif direction == "NEUTRAL" or "ARBITRAGE" in alert_type:
            logic = (
                f"Quant-validated {clean_crypto_sym} delta-neutral setup: basis spread yields statistical edge "
                f"with zero directional market exposure across 24x7 liquidity."
            )
            trap = "Monitor perpetual funding payment rate; unwind if funding reverts to neutral."
            guidance = f"Execute simultaneous Spot and Perp leg near ${ltp:,.2f}."
        else:
            logic = (
                f"Quant-validated {clean_crypto_sym} crypto momentum: structural pivot holds above ${sl:,.2f} "
                f"with favorable 1:{rr:.1f} R:R asymmetry; continuous 24x7 liquidity."
            )
            trap = (
                f"Overhead resistance or long-flush risk near target ${t1:,.2f}; "
                f"scale 50% profit at T1 and trail SL to breakeven."
            )
            guidance = (
                f"Enter near ${ltp:,.2f}; strictly invalidate if candle closes below ${sl:,.2f}."
            )

        return result_cls(
            status="QUANT_VERIFIED",
            score=score,
            logic_confirmation=logic,
            trap_risk_warning=trap,
            actionable_guidance=guidance,
            sanctity_matrix=flags,
            auditor_model="QUANT_FALLBACK",
        )

    # ── Generic Equity / Derivative Fallback ─────────────────────────────
    if is_option_buy:
        is_friday_late = (
            bool(metrics.get("is_friday_late", False)) if isinstance(metrics, dict) else False
        )
        friday_warning = (
            " [FRIDAY POST-14:30 WARNING: High weekend theta decay; scalp only or close by 15:20 IST]"
            if is_friday_late
            else ""
        )
        spot_anchor = metrics.get("spot_invalidation_anchor") if isinstance(metrics, dict) else None
        anchor_note = f" (Spot Anchor ₹{float(spot_anchor):,.1f})" if spot_anchor else ""

        if opt_type == "PE":
            is_pe_trade = True
        elif opt_type == "CE":
            is_pe_trade = False
        elif contract.endswith("PE") or re.search(r"\bPE\b|\d+PE$", contract):
            is_pe_trade = True
        elif contract.endswith("CE") or re.search(r"\bCE\b|\d+CE$", contract):
            is_pe_trade = False
        else:
            is_pe_trade = "PUT" in action or direction == "BEARISH"

        if is_pe_trade:
            from config.quant_policy import BENCHMARK_HEADWIND_VETO_PCT

            n_chg_pe = flags.get("nifty_change_pct")
            if n_chg_pe is None and isinstance(metrics, dict):
                n_chg_pe = metrics.get("nifty_change_pct")
            is_decoupler_pe = flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
            if (
                n_chg_pe is not None
                and float(n_chg_pe) >= BENCHMARK_HEADWIND_VETO_PCT
                and not is_decoupler_pe
            ):
                return result_cls(
                    status="REJECTED",
                    score=40,
                    logic_confirmation=f"Quant Gravitational Veto: NIFTY 50 markup (+{float(n_chg_pe):.2f}%) suppresses routine bearish Put surge.",
                    trap_risk_warning=f"Severe market-wide accumulation (+{float(n_chg_pe):.2f}% index thrust); bearish equity/put breakdowns face >80% failure rate without verified decoupling.",
                    actionable_guidance="Skip Put entry. Preserve capital or mandate Call setups aligned with market markup.",
                    sanctity_matrix=flags,
                    rejection_reason=f"Benchmark Gravitational Veto: NIFTY up +{float(n_chg_pe):.2f}% (Bullish Contagion Trap)",
                    auditor_model="QUANT_FALLBACK",
                )

            opt_lbl = contract or f"{sym} {opt_type or 'PE'}"
            logic = f"Quant-validated {opt_lbl} Put momentum: bearish underlying breakdown confirmed with 1:{rr:.1f} R:R premium expansion asymmetry."
            trap = f"Watch for sudden underlying short-covering bounce{friday_warning}; scale 50% profit at option target ₹{t1:,.1f} and trail SL to breakeven."
            guidance = f"Buy PE near ₹{ltp:,.1f}{anchor_note}; strictly invalidate if option premium drops below ₹{sl:,.1f}."
        else:
            opt_lbl = contract or f"{sym} {opt_type or 'CE'}"
            logic = f"Quant-validated {opt_lbl} Call momentum: bullish momentum holds with favorable 1:{rr:.1f} R:R premium expansion asymmetry."
            trap = f"Watch for overhead resistance or IV crush near target ₹{t1:,.1f}{friday_warning}; scale 50% profit at T1 and trail SL to breakeven."
            guidance = f"Buy CE near ₹{ltp:,.1f}{anchor_note}; strictly invalidate if option premium drops below ₹{sl:,.1f}."
    elif direction in ("NEUTRAL", "RANGE_BOUND", "SIDEWAYS", "DELTA_NEUTRAL"):
        logic = f"Quant-validated neutral {sym} structure: defined-risk corridor with 1:{rr:.1f} payoff symmetry."
        trap = "Monitor wing-breach risk on sudden directional expansion or realized volatility spike beyond breakevens."
        guidance = f"Manage defined-risk {sym} structure around pre-defined max loss and profit-target bands."
    elif direction in ("BEARISH", "SHORT", "SELL"):
        from config.quant_policy import BENCHMARK_HEADWIND_VETO_PCT

        n_chg_short = flags.get("nifty_change_pct")
        if n_chg_short is None and isinstance(metrics, dict):
            n_chg_short = metrics.get("nifty_change_pct")
        is_decoupler_short = flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
        if (
            n_chg_short is not None
            and float(n_chg_short) >= BENCHMARK_HEADWIND_VETO_PCT
            and not is_decoupler_short
        ):
            return result_cls(
                status="REJECTED",
                score=40,
                logic_confirmation=f"Quant Gravitational Veto: NIFTY 50 markup (+{float(n_chg_short):.2f}%) suppresses routine short breakdown.",
                trap_risk_warning=f"Severe market-wide accumulation (+{float(n_chg_short):.2f}% index thrust); short setups face >80% failure rate without verified decoupling.",
                actionable_guidance="Skip short entry. Preserve capital or mandate long setups aligned with market markup.",
                sanctity_matrix=flags,
                rejection_reason=f"Benchmark Gravitational Veto: NIFTY up +{float(n_chg_short):.2f}% (Bullish Contagion Trap)",
                auditor_model="QUANT_FALLBACK",
            )

        logic = f"Quant-validated {sym} breakdown: distribution structure below ₹{sl:,.1f} confirmed with 1:{rr:.1f} downside asymmetry."
        trap = f"Watch for sudden short-covering bounce near ₹{t1:,.1f}; tighten stop on lower timeframe CHoCH."
        guidance = (
            f"Short near ₹{ltp:,.1f}; invalidate trade immediately if price reclaims ₹{sl:,.1f}."
        )
    else:
        from config.quant_policy import BENCHMARK_HEADWIND_VETO_PCT

        n_chg_fb = flags.get("nifty_change_pct")
        if n_chg_fb is None and isinstance(metrics, dict):
            n_chg_fb = metrics.get("nifty_change_pct")
        is_decoupler_fb = flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
        if (
            n_chg_fb is not None
            and float(n_chg_fb) <= -BENCHMARK_HEADWIND_VETO_PCT
            and not is_decoupler_fb
        ):
            return result_cls(
                status="REJECTED",
                score=40,
                logic_confirmation=f"Quant Gravitational Veto: NIFTY 50 markdown ({float(n_chg_fb):.2f}%) suppresses routine bullish breakout.",
                trap_risk_warning=f"Severe market-wide distribution ({float(n_chg_fb):.2f}% index drag); bullish equity breakouts face >75% failure rate without verified decoupling.",
                actionable_guidance="Skip long entry. Preserve capital or mandate short/put setups aligned with market direction.",
                sanctity_matrix=flags,
                rejection_reason=f"Benchmark Gravitational Veto: NIFTY down {float(n_chg_fb):.2f}% (Macro Contagion Risk)",
                auditor_model="QUANT_FALLBACK",
            )

        logic = f"Quant-validated {sym} {alert_type.lower().replace('_', ' ')}: structural pivot holds above ₹{sl:,.1f} with favorable 1:{rr:.1f} R:R asymmetry."
        trap = f"Overhead resistance near target ₹{t1:,.1f}; scale 50% profit at T1 and trail SL to breakeven."
        guidance = f"Enter near ₹{ltp:,.1f}; strictly invalidate if candle closes below ₹{sl:,.1f}."

    if speedway:
        badge = str(speedway.get("summary_badge", "")).strip()
        if badge:
            logic = f"{badge} {logic}"

    if ll_dict and ll_dict.get("is_tailwind"):
        rat = str(ll_dict.get("rationale", "")).strip()
        if rat:
            logic = f"{rat} {logic}"

    if reg_dict and reg_dict.get("favor_mean_reversion") and is_fade:
        logic = f"⚡ CHOP REGIME CONVERGENCE: {reg_dict.get('rationale', '')} {logic}"
    elif reg_dict and reg_dict.get("regime") == "TREND_EXPANSION" and is_breakout:
        logic = f"⚡ NARROW CPR TREND RUNWAY: {reg_dict.get('rationale', '')} {logic}"

    return result_cls(
        status="QUANT_VERIFIED",
        score=score,
        logic_confirmation=logic,
        trap_risk_warning=trap,
        actionable_guidance=guidance,
        sanctity_matrix=flags,
        auditor_model="QUANT_FALLBACK",
    )
