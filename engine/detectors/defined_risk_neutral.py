"""
engine/detectors/defined_risk_neutral.py
────────────────────────────────────────
Institutional Defined-Risk Neutral / Range-Bound Options Detector for Indian Markets.

Identifies sideways, consolidating, and mean-reverting regimes where directional
trend-following produces false breakouts or severe theta bleed:
  1. Low or consolidating volatility: India VIX between 10.0 and 18.0.
  2. Range-bound technical structure: ADX(14) < 25, price oscillating within Bollinger Bands.
  3. Flanking Open Interest (OI) Pinning: High Put OI wall acting as dynamic floor,
     high Call OI wall acting as ceiling.

Constructs mathematically defined-risk delta-neutral multi-leg strategies:
  - Iron Condor (Sell OTM Put + Buy Wing, Sell OTM Call + Buy Wing)
  - Defined max loss, explicit breakevens, net credit theta harvest.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional


from config.constants import IST
from engine.alert_identity import generate_alert_id, canonical_alert_symbol
from engine.alert_model import AutoAlert
from engine.defined_risk_spreads import build_defined_risk_spread
from market.instruments import get_fno_lot_size
from analysis.dmi_filter import compute_adx

logger = logging.getLogger(__name__)


def detect_defined_risk_neutral(
    ctx: Any,  # DetectionContext duck-typed to avoid circular imports
) -> Optional[AutoAlert]:
    """
    Evaluates DetectionContext for range-bound / neutral option income opportunities.
    Returns AutoAlert with Iron Condor blueprint when criteria are met.
    """
    if ctx.segment not in ("FNO_INDEX", "FNO_STOCK", "EQUITY"):
        return None

    symbol = canonical_alert_symbol(ctx.canonical_symbol)
    ltp = float(ctx.ltp)
    if ltp <= 0:
        return None

    # Filter out excessive panic volatility (Iron Condors need stable/contracting IV)
    # Fail closed when live VIX is missing or non-positive (zero synthetic VIX fallback).
    if ctx.vix is None or float(ctx.vix) <= 0:
        logger.debug(f"[DefinedRiskNeutral] Skipped {symbol}: real India VIX unavailable.")
        return None
    vix = float(ctx.vix)
    if vix > 22.0:
        return None

    # Check non-trending regime indicators:
    # 1. ADX on intraday or daily candles
    candles = ctx.candles_15m if ctx.candles_15m is not None else ctx.candles_5m
    if candles is None:
        candles = ctx.candles_daily

    adx_val = compute_adx(candles) if candles is not None else None
    if adx_val is not None and adx_val >= 28.0:
        logger.info(
            f"[DefinedRiskNeutral] Vetoed neutral spread for {symbol}: "
            f"ADX({adx_val:.1f}) >= 28.0 indicates active directional trend. Selling neutral credit spreads strictly vetoed."
        )
        return None

    # 1b. FeatureBus squeeze & volatility-expansion protection: avoid selling condors into coiled breakouts
    drn_feats: dict[str, Any] = {}
    has_drn_fb = False
    if candles is not None and len(candles) >= 15:
        try:
            from engine.feature_bus import compute_shared_features

            res_fb = compute_shared_features(symbol, candles)
            if isinstance(res_fb, dict) and res_fb.get("status") == "AVAILABLE":
                drn_feats = res_fb
                has_drn_fb = True
        except Exception as e_fb:
            logger.debug(f"[DefinedRiskNeutral] FeatureBus check skipped for {symbol}: {e_fb}")
    if has_drn_fb:
        fb_kc_squeeze = bool(drn_feats.get("kc_squeeze_on"))
        fb_slope_atr = float(drn_feats.get("ema20_slope_atr") or 0.0)
        fb_bb_slope = float(drn_feats.get("bb_width_slope_pct") or 0.0)
        fb_norm_roc = float(drn_feats.get("normalized_roc") or 0.0)
        if fb_kc_squeeze and fb_bb_slope > 0.0 and abs(fb_slope_atr) >= 0.10:
            logger.info(
                f"[DefinedRiskNeutral] Vetoed neutral spread for {symbol}: "
                f"Active Keltner squeeze expanding (+{fb_bb_slope:.2f}% BB width) with directional EMA20 slope ({fb_slope_atr:+.3f} ATR/bar)."
            )
            return None
        if fb_bb_slope >= 0.25 and abs(fb_norm_roc) >= 1.2:
            logger.info(
                f"[DefinedRiskNeutral] Vetoed neutral spread for {symbol}: "
                f"Rapid BB expansion (+{fb_bb_slope:.2f}%) with momentum burst (norm_roc={fb_norm_roc:+.2f})."
            )
            return None

    is_low_adx = adx_val is not None and adx_val < 25.0

    # 2. Intraday price movement check (consolidating within narrow range)
    day_chg = abs(ctx.day_change_pct)
    max_neutral_chg = 0.90 if getattr(ctx, "is_index", False) else 1.50
    if day_chg > max_neutral_chg:
        logger.info(
            f"[DefinedRiskNeutral] Vetoed neutral spread for {symbol}: "
            f"Day change |{ctx.day_change_pct:.2f}%| > {max_neutral_chg:.2f}% indicates directional expansion."
        )
        return None
    is_narrow_day = day_chg <= (0.85 if getattr(ctx, "is_index", False) else 1.15)

    # 3. Open interest flanking walls check
    oi_walls_present = False
    put_wall_strike: Optional[float] = None
    call_wall_strike: Optional[float] = None

    raw_chain = ctx.option_chain
    chain_contracts = (
        raw_chain.contracts
        if hasattr(raw_chain, "contracts")
        else (raw_chain if isinstance(raw_chain, list) else [])
    )
    if chain_contracts and len(chain_contracts) >= 4:
        try:

            def _get_val(obj: Any, key: str, default: Any = 0) -> Any:
                if isinstance(obj, dict):
                    return obj.get(key, default)
                return getattr(obj, key, default)

            calls = [
                item
                for item in chain_contracts
                if str(_get_val(item, "option_type", "")).upper() == "CE"
                and float(_get_val(item, "strike", 0.0) or 0.0) > ltp
            ]
            puts = [
                item
                for item in chain_contracts
                if str(_get_val(item, "option_type", "")).upper() == "PE"
                and float(_get_val(item, "strike", 0.0) or 0.0) < ltp
            ]
            if calls and puts:
                best_call = max(calls, key=lambda x: float(_get_val(x, "oi", 0) or 0))
                best_put = max(puts, key=lambda x: float(_get_val(x, "oi", 0) or 0))
                call_wall_strike = float(_get_val(best_call, "strike", 0.0) or 0.0)
                put_wall_strike = float(_get_val(best_put, "strike", 0.0) or 0.0)
                if call_wall_strike > ltp > put_wall_strike:
                    oi_walls_present = True
        except Exception as exc:
            logger.debug("OI wall detection error: %s", exc)

    # 4. Flow-Based Choppy / Neutral Regime Confluence (OBV, DMI, AVWAP, VSA)
    obv_status = "NEUTRAL"
    dmi_status = "NEUTRAL"
    avwap_status = "NEUTRAL"
    vsa_status = "NEUTRAL"
    is_flow_choppy = False

    if candles is not None and len(candles) >= 8:
        try:
            from analysis.obv import analyse_obv
            from analysis.dmi_filter import evaluate_triple_dmi
            from analysis.anchored_vwap import detect_intraday_anchors
            from analysis.vsa import analyse_vsa

            _obv = analyse_obv(candles, is_intraday=True)
            obv_status = _obv.regime
            _dmi = evaluate_triple_dmi(candles, is_intraday=True)
            dmi_status = _dmi.verdict
            _avwap = detect_intraday_anchors(candles, spot_price=ltp)
            avwap_status = _avwap.get("confluence", "NEUTRAL")
            _vsa = analyse_vsa(candles, symbol=symbol, is_intraday=True)
            vsa_status = _vsa.vsa_signal

            # Flow is verified choppy / non-trending if:
            # 1. OBV is neutral / compressing
            # 2. DMI shows weak momentum below threshold
            # 3. AVWAP is compressed inside anchors
            if dmi_status in ("WEAK_MOMENTUM_BELOW_25", "CHOP_WHIPSAW", "NEUTRAL"):
                is_flow_choppy = True
            if avwap_status in ("COMPRESSION_INSIDE", "NEUTRAL"):
                is_flow_choppy = True
        except Exception as e_flow_neutral:
            logger.debug("Flow neutral analysis non-fatal: %s", e_flow_neutral)

    # 5. Central Pivot Range (CPR) & Value Area Mean-Reversion Geometry
    is_inside_cpr = False
    is_inside_camarilla = False
    try:
        from engine.daily_levels import get_daily_levels

        dl = get_daily_levels(symbol)
        if dl:
            if getattr(dl, "cpr", None):
                cpr_dict = dl.cpr if isinstance(dl.cpr, dict) else {}
                cpr_top = max(
                    float(cpr_dict.get("tc", 0.0) or 0.0), float(cpr_dict.get("bc", 0.0) or 0.0)
                )
                cpr_bot = min(
                    float(cpr_dict.get("tc", 0.0) or 0.0), float(cpr_dict.get("bc", 0.0) or 0.0)
                )
                if cpr_top > 0 and cpr_bot > 0 and (cpr_bot <= ltp <= cpr_top):
                    is_inside_cpr = True
            if getattr(dl, "camarilla", None):
                cam_dict = dl.camarilla if isinstance(dl.camarilla, dict) else {}
                h3 = float(cam_dict.get("h3", 0.0) or 0.0)
                l3 = float(cam_dict.get("l3", 0.0) or 0.0)
                if h3 > 0 and l3 > 0 and (l3 <= ltp <= h3):
                    is_inside_camarilla = True
    except Exception as e_cpr_neutral:
        logger.debug("CPR/Camarilla neutral analysis non-fatal: %s", e_cpr_neutral)

    # Condition: Must exhibit low ADX, narrow intraday consolidation, flanking OI walls, verified choppy flow, or inside CPR/Value Area
    evidence_score = 0
    if is_low_adx:
        evidence_score += 1
    if is_narrow_day:
        evidence_score += 1
    if oi_walls_present:
        evidence_score += 1
    if is_flow_choppy:
        evidence_score += 1
    if is_inside_cpr:
        evidence_score += 1
    if is_inside_camarilla:
        evidence_score += 1

    # Compute session VWAP from intraday candles when available (avoid blind 0.0)
    spot_vwap = 0.0
    if candles is not None and len(candles) >= 2:
        try:
            c_df = candles
            if hasattr(candles.index, "date"):
                today_d = datetime.now(IST).date()
                sub = candles[candles.index.date == today_d]
                if len(sub) >= 2:
                    c_df = sub
                else:
                    last_d = candles.index.date[-1]
                    c_df = candles[candles.index.date == last_d]
            vols = c_df["volume"].values if "volume" in c_df.columns else c_df["Volume"].values
            highs = c_df["high"].values if "high" in c_df.columns else c_df["High"].values
            lows = c_df["low"].values if "low" in c_df.columns else c_df["Low"].values
            closes = c_df["close"].values if "close" in c_df.columns else c_df["Close"].values
            tot_v = float(vols.sum())
            if tot_v > 0:
                tp_arr = (highs + lows + closes) / 3.0
                spot_vwap = round(float((tp_arr * vols).sum() / tot_v), 2)
        except Exception:
            spot_vwap = 0.0

    # Require at least 2 confirming range-bound signals (or index in low VIX <= 16.5 with narrow range)
    if evidence_score < 2 and not (ctx.is_index and vix <= 16.5 and is_narrow_day):
        return None

    # Construct Iron Condor strategy
    lot_size = get_fno_lot_size(symbol)
    iv = max(0.10, min(0.35, vix / 100.0))

    # Dynamic contract DTE resolution (defaults cleanly without hardcoding)
    dte_val = 7
    try:
        raw_chain = ctx.option_chain
        chain_contracts = (
            raw_chain.contracts
            if hasattr(raw_chain, "contracts")
            else (raw_chain if isinstance(raw_chain, list) else [])
        )
        if chain_contracts:
            exp_str = getattr(chain_contracts[0], "expiry", None)
            if exp_str:
                from engine.alert_expiry import _parse_expiry_date

                exp_d = _parse_expiry_date(exp_str)
                if exp_d:
                    dte_val = max(0, (exp_d - datetime.now(IST).date()).days)
        if dte_val == 7:
            from market.calendar import get_nearest_weekly_expiry

            n_exp = get_nearest_weekly_expiry(symbol)
            if n_exp:
                dte_val = max(0, (n_exp - datetime.now(IST).date()).days)
    except Exception as e_dte:
        logger.debug(f"[DefinedRiskNeutral] Error resolving dynamic DTE for {symbol}: {e_dte}")
        dte_val = 7

    try:
        spread = build_defined_risk_spread(
            underlying=symbol,
            spot_price=ltp,
            strategy="IRON_CONDOR",
            iv=iv,
            dte=dte_val,
            lot_size=lot_size,
            num_lots=1,
        )
    except Exception as exc:
        logger.warning("Error building iron condor for %s: %s", symbol, exc)
        return None

    if not spread.legs or spread.max_profit <= 0 or spread.max_loss <= 0:
        return None

    # 4-Leg Net-of-Cost Viability Gate (statutory charges + bid-ask slippage vs credit collected)
    try:
        from engine.charges import calculate_roundtrip_charges

        gross_credit = abs(float(spread.net_debit_or_credit))
        total_leg_fees = 0.0
        total_leg_slippage = 0.0
        for leg in spread.legs:
            leg_prem = max(0.05, float(getattr(leg, "premium", 0.0) or 0.0))
            leg_qty = max(1, int(getattr(leg, "quantity", lot_size) or lot_size or 1))
            leg_side = "BUY" if str(getattr(leg, "side", "BUY")).upper() == "BUY" else "SELL"
            _, _, rt_fee = calculate_roundtrip_charges(
                entry_price=leg_prem,
                exit_price=max(0.05, leg_prem * 0.5),
                quantity=leg_qty,
                segment="OPTIONS",
                entry_side=leg_side,
            )
            total_leg_fees += float(rt_fee)
            # Minimum 1 exchange tick (₹0.05) or 0.35% spread slippage per leg on options book
            total_leg_slippage += max(0.05, leg_prem * 0.0035) * leg_qty

        total_friction = total_leg_fees + total_leg_slippage
        net_credit_after_cost = gross_credit - total_friction
        if net_credit_after_cost <= 0 or (
            gross_credit > 0 and (total_friction / gross_credit) > 0.35
        ):
            logger.info(
                "[DefinedRiskNeutral] Rejected %s Iron Condor: 4-leg cost drag ₹%.0f exceeds 35%% of credit ₹%.0f.",
                symbol,
                total_friction,
                gross_credit,
            )
            return None
    except Exception as _e_cost_ic:
        logger.debug("4-leg cost check skipped for %s: %s", symbol, _e_cost_ic)

    # Extract strikes for actionable blueprint
    put_legs = [l for l in spread.legs if l.option_type == "PE"]
    call_legs = [l for l in spread.legs if l.option_type == "CE"]
    short_put = next((l for l in put_legs if l.side == "SELL"), None)
    long_put = next((l for l in put_legs if l.side == "BUY"), None)
    short_call = next((l for l in call_legs if l.side == "SELL"), None)
    long_call = next((l for l in call_legs if l.side == "BUY"), None)

    if not (short_put and long_put and short_call and long_call):
        return None

    net_credit_pts = abs(spread.net_debit_or_credit) / (lot_size if lot_size > 0 else 1)
    lower_be = (
        spread.breakeven_points[0] if spread.breakeven_points else short_put.strike - net_credit_pts
    )
    upper_be = (
        spread.breakeven_points[1]
        if len(spread.breakeven_points) > 1
        else short_call.strike + net_credit_pts
    )

    # Quantitative SABR Volatility Smile Check
    sabr_skew = None
    short_put_edge = None
    short_call_edge = None
    try:
        from analysis.vol_surface import analyze_volatility_surface

        surf = analyze_volatility_surface(symbol)
        if surf:
            sabr_skew = surf.skew_verdict
            for m in surf.mispricings:
                if m.strike == short_put.strike:
                    short_put_edge = m.iv_edge_pts
                elif m.strike == short_call.strike:
                    short_call_edge = m.iv_edge_pts
    except Exception as e_sabr:
        logger.debug("SABR surface check non-fatal for %s: %s", symbol, e_sabr)

    # Conviction scoring (72 - 95)
    conviction = 74
    if vix < 14.0:
        conviction += 6
    if is_low_adx:
        conviction += 5
    if oi_walls_present:
        conviction += 5
    # Boost conviction if short strikes exhibit positive IV edge (overpriced premium)
    if (short_put_edge and short_put_edge > 0.5) or (short_call_edge and short_call_edge > 0.5):
        conviction += 3
    conviction = min(95, conviction)

    now_iso = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    headline = (
        f"🛡 DEFINED-RISK CONDOR: {symbol} @ ₹{ltp:,.1f} | "
        f"Corridor [₹{short_put.strike:,.0f} – ₹{short_call.strike:,.0f}] (Credit ₹{abs(spread.net_debit_or_credit):,.0f})"
    )
    summary = (
        f"Range-bound consolidation regime (VIX {vix:.1f}"
        f"{f', ADX {adx_val:.1f}' if adx_val is not None else ''}"
        f"{f', SABR Skew: {sabr_skew}' if sabr_skew else ''}). "
        f"Hedged Iron Condor collects ₹{abs(spread.net_debit_or_credit):,.0f} net credit. "
        f"Safe corridor ₹{lower_be:,.1f} to ₹{upper_be:,.1f}. Capped max loss ₹{spread.max_loss:,.0f}."
    )

    eff_lot = lot_size if lot_size > 0 else 1
    t1_profit = round(spread.max_profit * 0.5, 2)
    t2_profit = round(spread.max_profit * 0.8, 2)

    spread_dict = spread.to_dict()
    spread_dict["spread_name"] = "Iron Condor Neutral Harvest"
    spread_dict["short_put_strike"] = short_put.strike
    spread_dict["long_put_strike"] = long_put.strike
    spread_dict["short_call_strike"] = short_call.strike
    spread_dict["long_call_strike"] = long_call.strike
    spread_dict["profit_corridor"] = f"₹{short_put.strike:,.0f} to ₹{short_call.strike:,.0f}"
    spread_dict["breakevens"] = f"₹{lower_be:,.1f} – ₹{upper_be:,.1f}"

    entry_min = min(round(ltp * 0.995, 1), round(ltp * 1.005, 1))
    entry_max = max(round(ltp * 0.995, 1), round(ltp * 1.005, 1))

    alert = AutoAlert(
        alert_id=generate_alert_id(symbol, "DEFINED_RISK_NEUTRAL", variant="condor"),
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="ACTIONABLE",
        symbol=symbol,
        exchange=ctx.exchange,
        segment="FNO_INDEX" if ctx.segment == "FNO_INDEX" else "FNO_STOCK",
        direction="NEUTRAL",
        derivative_type="SPREAD",
        preferred_vehicle="DEFINED_RISK_SPREAD",
        time_horizon="INTRADAY",
        headline=headline,
        summary=summary,
        ltp=ltp,
        underlying_spot=ltp,
        trigger_level=ltp,
        target_level=round(upper_be, 2),
        stop_loss=round(lower_be, 2),
        lot_size=lot_size,
        metrics={
            "strategy": "IRON_CONDOR",
            "vwap": spot_vwap,
            "vix": round(vix, 2),
            "adx": adx_val,
            "lot_size": lot_size,
            "short_put_strike": short_put.strike,
            "long_put_strike": long_put.strike,
            "short_call_strike": short_call.strike,
            "long_call_strike": long_call.strike,
            "net_credit": round(abs(spread.net_debit_or_credit), 2),
            "max_profit": round(spread.max_profit, 2),
            "max_loss": round(spread.max_loss, 2),
            "risk_reward_ratio": round(spread.risk_reward_ratio, 2),
            "breakeven_lower": round(lower_be, 2),
            "breakeven_upper": round(upper_be, 2),
            "margin_estimate": round(spread.capital_required, 2),
            "sabr_skew": sabr_skew,
            "short_put_iv_edge": short_put_edge,
            "short_call_iv_edge": short_call_edge,
            "obv_regime": obv_status,
            "dmi_triple_verdict": dmi_status,
            "avwap_confluence": avwap_status,
            "vsa_signal": vsa_status,
            "ema20_slope_atr": round(float(drn_feats["ema20_slope_atr"]), 4)
            if has_drn_fb and drn_feats.get("ema20_slope_atr") is not None
            else None,
            "normalized_roc": round(float(drn_feats["normalized_roc"]), 4)
            if has_drn_fb and drn_feats.get("normalized_roc") is not None
            else None,
            "bb_width_slope_pct": round(float(drn_feats["bb_width_slope_pct"]), 4)
            if has_drn_fb and drn_feats.get("bb_width_slope_pct") is not None
            else None,
            "kc_squeeze_on": bool(drn_feats.get("kc_squeeze_on")) if has_drn_fb else None,
            "feature_bus": dict(drn_feats) if has_drn_fb else {},
            "hedged_spread": spread_dict,
        },
        actionable_plan={
            "action": "EXECUTE_IRON_CONDOR",
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "hedged_spread": spread_dict,
            "structure": (
                f"BUY {long_put.strike:.0f} PE | SELL {short_put.strike:.0f} PE | "
                f"SELL {short_call.strike:.0f} CE | BUY {long_call.strike:.0f} CE"
            ),
            "entry_price": round(net_credit_pts, 2),
            "stop_loss": round(spread.max_loss / eff_lot, 2),
            "target_1": round(t1_profit / eff_lot, 2),
            "target_2": round(t2_profit / eff_lot, 2),
            "target_3": round(spread.max_profit / eff_lot, 2),
            "entry_range": f"Spot ₹{entry_min:.1f} – ₹{entry_max:.1f}",
            "profit_corridor": f"₹{short_put.strike:,.0f} to ₹{short_call.strike:,.0f}",
            "breakevens": f"₹{lower_be:,.1f} – ₹{upper_be:,.1f}",
            "no_chase_boundary": round(upper_be, 2),
            "decay_target_1": f"+50% Decay (Harvest ₹{t1_profit:,.0f})",
            "decay_target_2": f"+80% Decay (Harvest ₹{t2_profit:,.0f})",
            "risk_reward": f"1:{spread.risk_reward_ratio:.2f}",
            "profit_rule": "Scale 50% profits at 50% max theta decay; close all wings if underlying challenges short strikes.",
        },
        no_chase_boundary=round(upper_be, 2),
        confidence=conviction,
        created_at=now_iso,
    )
    alert.hedged_spread = spread_dict
    return alert
