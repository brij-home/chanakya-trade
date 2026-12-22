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

import pandas as pd


from config.constants import IST, NSE_INDEX_OPTION_ROOTS
from engine.alert_identity import generate_alert_id, canonical_alert_symbol
from engine.alert_model import AutoAlert
from engine.defined_risk_spreads import build_defined_risk_spread
from market.instruments import get_fno_lot_size
from analysis.dmi_filter import compute_adx

logger = logging.getLogger(__name__)


def _extract_contract_attr(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _compute_trinity_0dte_neutral_context(
    *,
    ctx: Any,
    symbol: str,
    ltp: float,
    vix: float,
    chain_contracts: list[Any],
    dte_val: int,
    now_dt: datetime,
    ignore_time_gate: bool,
) -> Optional[AutoAlert]:
    """
    Evaluate verified 0DTE morning theta trinity (`S3_0DTE_GEX_FLY` & `S4_0DTE_CONDOR_COMB`):
      - Active strictly on `DTE == 0` between `10:15` and `10:35 IST` (after 60m Initial Balance).
      - Priority 1 (`S3_0DTE_GEX_FLY`, all 5 indices): `Net GEX > 0`, `IB inside [PDL, PDH]`,
        `IB width <= 0.85%`, `VRP > 0` -> ATM Iron Butterfly (`0.12d` wings, SL 30% / TP 38%).
      - Priority 2 (`S4_0DTE_CONDOR_COMB`, NSE indices only): `S3` inactive & `VRP > 0`
        -> Iron Condor (`0.20d` short / `0.06d` wing, SL 45% / TP 60%).
    """
    if not getattr(ctx, "is_index", False) or dte_val != 0:
        return None
    curr_t = now_dt.time()
    if not ignore_time_gate and not (
        datetime.strptime("10:15", "%H:%M").time()
        <= curr_t
        <= datetime.strptime("10:35", "%H:%M").time()
    ):
        return None

    from engine.gg4_trace import record_gg4_decision_trace

    def _trace_trinity(
        sleeve_label: str,
        reason: str,
        *,
        vrp_val: Optional[float] = None,
        gex_val: Optional[float] = None,
    ) -> None:
        record_gg4_decision_trace(
            sleeve=sleeve_label,
            underlying=symbol,
            dte_trading=0,
            vrp=vrp_val,
            net_gex=gex_val,
            skip_reason=reason,
            direction="NEUTRAL",
            spot=ltp,
            now_dt=now_dt,
        )

    candles_5m = getattr(ctx, "candles_5m", None)
    candles_daily = getattr(ctx, "candles_daily", None)
    if candles_5m is None or len(candles_5m) < 12:
        _trace_trinity("S3_0DTE_GEX_FLY", "IB_5M_BARS_UNAVAILABLE")
        return None

    from market.ohlcv_utils import ensure_tz_naive_index, isolate_session_bars
    from engine.daily_levels import calculate_initial_balance, daily_levels_store
    from alpha.vrp import compute_realized_vol_20d

    df_today = isolate_session_bars(
        candles_5m, ref_dt=now_dt, tz_convert="Asia/Kolkata", fallback_to_input=False
    )
    if df_today is None or len(df_today) < 12:
        _trace_trinity("S3_0DTE_GEX_FLY", "IB_SESSION_BARS_UNAVAILABLE")
        return None

    ib = calculate_initial_balance(
        df_5m=df_today,
        session_date=str(now_dt.date()),
        current_spot=ltp,
    )
    if ib.extension_status == "UNAVAILABLE" or ib.ib_range_pts <= 0:
        _trace_trinity("S3_0DTE_GEX_FLY", "IB_UNAVAILABLE")
        return None

    # Resolve prior day [PDL, PDH] & RV20 strictly causally (prior sessions only)
    pdh, pdl = 0.0, 0.0
    rv20: Optional[float] = None
    if candles_daily is not None and len(candles_daily) >= 2:
        try:
            daily_clean = ensure_tz_naive_index(candles_daily, tz_convert="Asia/Kolkata")
            prior_mask = pd.to_datetime(daily_clean.index).date < now_dt.date()
            df_prior = daily_clean.loc[prior_mask]
            if len(df_prior) >= 1:
                col_h = "high" if "high" in df_prior.columns else "High"
                col_l = "low" if "low" in df_prior.columns else "Low"
                pdh = float(df_prior[col_h].iloc[-1] or 0.0)
                pdl = float(df_prior[col_l].iloc[-1] or 0.0)
            if len(df_prior) >= 21:
                rv20 = compute_realized_vol_20d(df_prior)
        except Exception as exc_daily:
            logger.debug(
                "[DefinedRiskNeutral] Daily prior resolution skipped for %s: %s", symbol, exc_daily
            )

    if pdh <= 0 or pdl <= 0:
        dl = daily_levels_store.get_levels(
            symbol, session_date=str(now_dt.date()), compute_if_missing=False
        )
        if dl is not None:
            pdh = float(getattr(dl, "pdh", 0.0) or 0.0)
            pdl = float(getattr(dl, "pdl", 0.0) or 0.0)

    # Compute Net GEX & median ATM IV from option chain cleanly
    ivs: list[float] = []
    net_gex = 0.0
    has_gex = False
    for c in chain_contracts:
        iv_c = _extract_contract_attr(c, "iv")
        if iv_c is not None and float(iv_c) > 0:
            raw_iv = float(iv_c)
            ivs.append(raw_iv * 100.0 if raw_iv < 1.5 else raw_iv)
        gam = _extract_contract_attr(c, "gamma")
        oi = _extract_contract_attr(c, "oi")
        ot = str(_extract_contract_attr(c, "option_type", "") or "").upper()
        if (
            gam is not None
            and oi is not None
            and float(gam) > 0
            and float(oi) > 0
            and ot in ("CE", "PE")
        ):
            has_gex = True
            signed = 1.0 if ot == "CE" else -1.0
            net_gex += signed * 0.5 * float(gam) * (ltp**2) * float(oi) / 1e7

    if not has_gex:
        try:
            from analysis.gex import get_gex_analysis

            gex_res = get_gex_analysis(symbol)
            if isinstance(gex_res, dict) and gex_res.get("status") == "ok":
                has_gex = True
                net_gex = float(gex_res.get("net_gex", gex_res.get("total_net_gex", 0.0)) or 0.0)
        except Exception as exc_gex:
            logger.debug(
                "[DefinedRiskNeutral] GEX fallback lookup skipped for %s: %s", symbol, exc_gex
            )

    from alpha.vrp import extract_atm_iv

    eff_atm_iv = extract_atm_iv(chain_contracts, ltp, fallback_iv=float(vix))
    if eff_atm_iv is None:
        eff_atm_iv = float(sorted(ivs)[len(ivs) // 2]) if ivs else float(vix)
    vrp_val_tr: Optional[float] = round(eff_atm_iv - float(rv20), 4) if rv20 is not None else None
    vrp_pos = bool(rv20 is not None and eff_atm_iv > float(rv20))
    if rv20 is None:
        # Fail closed cleanly unless explicit VRP override supplied on context
        vrp_override = (getattr(ctx, "extra_metrics", None) or {}).get("vrp")
        vrp_pos = bool(vrp_override is not None and float(vrp_override) > 0.0)
        if vrp_override is not None:
            vrp_val_tr = float(vrp_override)
    if not vrp_pos:
        logger.debug(
            "[DefinedRiskNeutral] 0DTE Trinity skipped %s: VRP <= 0 (iv=%.2f, rv20=%s)",
            symbol,
            eff_atm_iv,
            rv20,
        )
        _trace_trinity(
            "S3_0DTE_GEX_FLY",
            f"VRP_NON_POSITIVE:{vrp_val_tr:.2f}" if vrp_val_tr is not None else "VRP_UNAVAILABLE",
            vrp_val=vrp_val_tr,
            gex_val=net_gex if has_gex else None,
        )
        return None

    ib_inside_pd = bool(pdh > 0 and pdl > 0 and ib.ib_high <= pdh and ib.ib_low >= pdl)
    is_s3_fly = bool(has_gex and net_gex > 0.0 and ib_inside_pd and ib.ib_range_pct <= 0.85)
    is_nse_index = symbol in NSE_INDEX_OPTION_ROOTS
    if not is_s3_fly and not is_nse_index:
        # Blind OOS showed far-OTM SENSEX Iron Condor (S4) lacks net edge vs BFO spreads; allow S3 GEX Fly only on SENSEX.
        _trace_trinity(
            "S3_0DTE_GEX_FLY",
            f"S3_INACTIVE_S4_DISABLED_BFO:ib_inside_pd={ib_inside_pd},ib_pct={ib.ib_range_pct:.2f},net_gex={net_gex:.2f}",
            vrp_val=vrp_val_tr,
            gex_val=net_gex if has_gex else None,
        )
        return None

    from engine.defined_risk_spreads import (
        enrich_chain_bbo_from_quotes,
        schedule_wing_ws_subscriptions,
        verify_spread_l2_quotes,
    )

    _exp_s34 = None
    if chain_contracts:
        _c0 = chain_contracts[0]
        _exp_s34 = getattr(_c0, "expiry", None) or (
            _c0.get("expiry") if isinstance(_c0, dict) else None
        )
    lot_size = get_fno_lot_size(symbol, expiry_date=_exp_s34)
    iv_dec = max(0.10, min(0.45, eff_atm_iv / 100.0))
    sleeve_name = "S3_0DTE_GEX_FLY" if is_s3_fly else "S4_0DTE_CONDOR_COMB"
    strat_choice = "IRON_FLY" if is_s3_fly else "IRON_CONDOR"
    num_lots = 2 if is_s3_fly else 3
    wing_delta_candidates = (0.12,) if is_s3_fly else (0.06, 0.09, 0.12, 0.15)

    spread = None
    selected_wing_delta = wing_delta_candidates[0]
    last_fail_kind = "SPREAD_BUILD_FAILED"
    last_fail_reason = ""
    working_chain = chain_contracts
    for cand_wd in wing_delta_candidates:
        cand_spread = build_defined_risk_spread(
            underlying=symbol,
            spot_price=ltp,
            strategy=strat_choice,
            iv=iv_dec,
            dte=0,
            lot_size=lot_size,
            num_lots=num_lots,
            short_delta=None if is_s3_fly else 0.20,
            wing_delta=cand_wd,
            chain_contracts=working_chain if working_chain else None,
        )
        if (
            not cand_spread.legs
            or cand_spread.net_debit_or_credit >= 0
            or cand_spread.max_profit <= 0
            or cand_spread.max_loss <= 0
        ):
            last_fail_kind = "SPREAD_BUILD_FAILED"
            last_fail_reason = ""
            continue
        if cand_spread.pricing_provenance == "LIVE_CHAIN" and not cand_spread.buy_wings_l2_clean:
            if all(float(l.premium or 0.0) >= 4.0 for l in cand_spread.legs):
                enriched_chain = enrich_chain_bbo_from_quotes(cand_spread, working_chain)
                if enriched_chain is not working_chain:
                    working_chain = enriched_chain
                    cand_spread = build_defined_risk_spread(
                        underlying=symbol,
                        spot_price=ltp,
                        strategy=strat_choice,
                        iv=iv_dec,
                        dte=0,
                        lot_size=lot_size,
                        num_lots=num_lots,
                        short_delta=None if is_s3_fly else 0.20,
                        wing_delta=cand_wd,
                        chain_contracts=working_chain if working_chain else None,
                    )
        if cand_spread.pricing_provenance != "LIVE_CHAIN" or not cand_spread.buy_wings_l2_clean:
            last_fail_kind = "BUY_WINGS_L2_UNCLEAN"
            last_fail_reason = str(cand_spread.pricing_provenance)
            continue
        all_clean, clean_reason = verify_spread_l2_quotes(
            cand_spread,
            working_chain,
            legs_filter="ALL",
            max_spread_pct=0.12,
            min_leg_premium=4.0,
        )
        if not all_clean:
            last_fail_kind = "L2_QUOTES_UNCLEAN"
            last_fail_reason = str(clean_reason)
            continue
        spread = cand_spread
        selected_wing_delta = cand_wd
        break

    if spread is None:
        if last_fail_kind == "BUY_WINGS_L2_UNCLEAN":
            logger.debug(
                "[DefinedRiskNeutral] %s skipped %s: BUY wings lack clean L2/chain quotes (%s).",
                sleeve_name,
                symbol,
                last_fail_reason,
            )
            trace_reason = f"BUY_WINGS_L2_UNCLEAN:{last_fail_reason}"
        elif last_fail_kind == "L2_QUOTES_UNCLEAN":
            logger.debug(
                "[DefinedRiskNeutral] %s rejected %s: %s",
                sleeve_name,
                symbol,
                last_fail_reason,
            )
            trace_reason = f"L2_QUOTES_UNCLEAN:{last_fail_reason}"
        else:
            trace_reason = "SPREAD_BUILD_FAILED"
        _trace_trinity(
            sleeve_name,
            trace_reason,
            vrp_val=vrp_val_tr,
            gex_val=net_gex if has_gex else None,
        )
        return None

    eff_qty = max(1, lot_size * num_lots)
    net_credit_tot = abs(float(spread.net_debit_or_credit))
    net_credit_pts = net_credit_tot / eff_qty
    tp_frac = 0.38 if is_s3_fly else 0.60
    sl_frac = 0.30 if is_s3_fly else 0.45
    lower_be = spread.breakeven_points[0] if spread.breakeven_points else (ltp - net_credit_pts)
    upper_be = (
        spread.breakeven_points[1] if len(spread.breakeven_points) > 1 else (ltp + net_credit_pts)
    )

    put_legs = [l for l in spread.legs if l.option_type == "PE"]
    call_legs = [l for l in spread.legs if l.option_type == "CE"]
    short_put = next((l for l in put_legs if l.side == "SELL"), None)
    long_put = next((l for l in put_legs if l.side == "BUY"), None)
    short_call = next((l for l in call_legs if l.side == "SELL"), None)
    long_call = next((l for l in call_legs if l.side == "BUY"), None)
    if not (short_put and long_put and short_call and long_call):
        return None
    schedule_wing_ws_subscriptions(spread)

    spread_dict = spread.to_dict()
    spread_dict["spread_name"] = (
        "0DTE Positive-GEX Iron Fly" if is_s3_fly else "0DTE Post-IB Iron Condor"
    )
    spread_dict["short_put_strike"] = short_put.strike
    spread_dict["long_put_strike"] = long_put.strike
    spread_dict["short_call_strike"] = short_call.strike
    spread_dict["long_call_strike"] = long_call.strike
    spread_dict["tp_credit_frac"] = tp_frac
    spread_dict["sl_credit_frac"] = sl_frac
    spread_dict["wing_delta"] = selected_wing_delta
    spread_dict["golden_goose_sleeve"] = sleeve_name

    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    vrp_pts = round(eff_atm_iv - float(rv20), 2) if rv20 is not None else None
    tag_icon = "🦋" if is_s3_fly else "🛡"
    headline = (
        f"{tag_icon} {sleeve_name}: {symbol} @ ₹{ltp:,.1f} | "
        f"{'ATM Fly' if is_s3_fly else 'Condor'} [₹{short_put.strike:,.0f}–₹{short_call.strike:,.0f}] "
        f"(Credit ₹{net_credit_tot:,.0f})"
    )
    summary = (
        f"Verified 0DTE Trinity {sleeve_name} ({num_lots}L): IB {ib.ib_range_pct:.2f}% "
        f"{'inside PD & Positive GEX' if is_s3_fly else 'NSE Post-IB Range'}, VRP {vrp_pts or '+'} pts. "
        f"Collects ₹{net_credit_tot:,.0f} ({net_credit_pts:.1f} pts/unit); TP {int(tp_frac * 100)}% / SL {int(sl_frac * 100)}% credit."
    )

    alert = AutoAlert(
        alert_id=generate_alert_id(
            symbol, "DEFINED_RISK_NEUTRAL", variant="fly" if is_s3_fly else "s4-condor"
        ),
        alert_type="DEFINED_RISK_NEUTRAL",
        stage="ACTIONABLE",
        symbol=symbol,
        exchange=ctx.exchange,
        segment="FNO_INDEX",
        direction="NEUTRAL",
        derivative_type="SPREAD",
        preferred_vehicle="DEFINED_RISK_SPREAD",
        time_horizon="INTRADAY",
        headline=headline,
        summary=summary,
        ltp=ltp,
        underlying_spot=ltp,
        trigger_level=ltp,
        target_level=round(net_credit_pts * (1.0 - tp_frac), 2),
        stop_loss=round(net_credit_pts * (1.0 + sl_frac), 2),
        lot_size=eff_qty,
        metrics={
            "strategy": strat_choice,
            "golden_goose_sleeve": sleeve_name,
            "calibration_tier": "GOLDEN_GOOSE_VERIFIED",
            "conviction_tier": "APEX_CONFLUENCE",
            "dte": 0,
            "vix": round(vix, 2),
            "iv_atm": round(eff_atm_iv, 2),
            "rv20": round(float(rv20), 2) if rv20 is not None else None,
            "vrp": vrp_pts,
            "net_gex_positive": bool(net_gex > 0.0) if has_gex else None,
            "ib_range_pct": round(ib.ib_range_pct, 3),
            "ib_inside_pd": ib_inside_pd,
            "lot_size": eff_qty,
            "short_put_strike": short_put.strike,
            "long_put_strike": long_put.strike,
            "short_call_strike": short_call.strike,
            "long_call_strike": long_call.strike,
            "net_credit": round(net_credit_tot, 2),
            "max_profit": round(spread.max_profit, 2),
            "max_loss": round(spread.max_loss, 2),
            "risk_reward_ratio": round(spread.risk_reward_ratio, 2),
            "tp_credit_frac": tp_frac,
            "sl_credit_frac": sl_frac,
            "squareoff_time": "14:55",
            "breakeven_lower": round(lower_be, 2),
            "breakeven_upper": round(upper_be, 2),
            "hedged_spread": spread_dict,
        },
        actionable_plan={
            "action": f"EXECUTE_{strat_choice}",
            "preferred_vehicle": "DEFINED_RISK_SPREAD",
            "golden_goose_sleeve": sleeve_name,
            "hedged_spread": spread_dict,
            "structure": (
                f"BUY {long_put.strike:.0f} PE | SELL {short_put.strike:.0f} PE | "
                f"SELL {short_call.strike:.0f} CE | BUY {long_call.strike:.0f} CE"
            ),
            "entry_price": round(net_credit_pts, 2),
            "stop_loss": round(net_credit_pts * (1.0 + sl_frac), 2),
            "target_1": round(net_credit_pts * (1.0 - tp_frac), 2),
            "tp_credit_frac": tp_frac,
            "sl_credit_frac": sl_frac,
            "squareoff_time": "14:55",
            "breakevens": f"₹{lower_be:,.1f} – ₹{upper_be:,.1f}",
            "no_chase_boundary": round(upper_be, 2),
        },
        no_chase_boundary=round(upper_be, 2),
        confidence=86 if is_s3_fly else 84,
        created_at=now_iso,
    )
    alert.hedged_spread = spread_dict
    return alert


def detect_defined_risk_neutral(
    ctx: Any,  # DetectionContext duck-typed to avoid circular imports
    *,
    ref_time: Optional[datetime] = None,
    ignore_time_gate: bool = False,
    trinity_only: bool = False,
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

    now_dt = ref_time or getattr(ctx, "timestamp", None) or datetime.now(IST)
    if hasattr(now_dt, "tzinfo") and now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=IST)

    raw_chain = ctx.option_chain
    chain_contracts_fast = (
        raw_chain.contracts
        if hasattr(raw_chain, "contracts")
        else (raw_chain if isinstance(raw_chain, list) else [])
    )
    dte_0dte = None
    try:
        if chain_contracts_fast:
            exp0 = getattr(chain_contracts_fast[0], "expiry", None) or (
                chain_contracts_fast[0].get("expiry")
                if isinstance(chain_contracts_fast[0], dict)
                else None
            )
            if exp0:
                from engine.alert_expiry import _parse_expiry_date

                ed0 = _parse_expiry_date(exp0)
                if ed0:
                    dte_0dte = max(0, (ed0 - now_dt.date()).days)
        if (
            dte_0dte is None
            and getattr(ctx, "is_index", False)
            and getattr(ctx, "candles_5m", None) is not None
        ):
            from market.calendar import get_nearest_weekly_expiry

            n_exp0 = get_nearest_weekly_expiry(
                symbol, ref_date=now_dt.date(), ref_time=now_dt.time()
            )
            if n_exp0:
                dte_0dte = max(0, (n_exp0 - now_dt.date()).days)
    except Exception as exc_dte0:
        logger.debug("[DefinedRiskNeutral] 0DTE resolution skipped for %s: %s", symbol, exc_dte0)
        dte_0dte = None

    if (
        dte_0dte == 0
        and getattr(ctx, "is_index", False)
        and getattr(ctx, "candles_5m", None) is not None
    ):
        trinity_alert = _compute_trinity_0dte_neutral_context(
            ctx=ctx,
            symbol=symbol,
            ltp=ltp,
            vix=vix,
            chain_contracts=chain_contracts_fast,
            dte_val=0,
            now_dt=now_dt,
            ignore_time_gate=ignore_time_gate,
        )
        if trinity_alert is not None:
            return trinity_alert
        in_trinity_win = ignore_time_gate or (
            datetime.strptime("10:15", "%H:%M").time()
            <= now_dt.time()
            <= datetime.strptime("10:35", "%H:%M").time()
        )
        if in_trinity_win:
            return None
    if trinity_only:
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
            if dmi_status in (
                "WEAK_OR_CHOPPY",
                "WEAK_MOMENTUM_BELOW_25",
                "CHOP_WHIPSAW",
                "NEUTRAL",
            ):
                is_flow_choppy = True
            if avwap_status in ("COMPRESSION_INSIDE", "NEUTRAL"):
                is_flow_choppy = True
        except Exception as e_flow_neutral:
            logger.debug("Flow neutral analysis non-fatal: %s", e_flow_neutral)

    # 5. Central Pivot Range (CPR) & Value Area Mean-Reversion Geometry
    is_inside_cpr = False
    is_inside_camarilla = False
    try:
        from engine.daily_levels import daily_levels_store

        dl = daily_levels_store.get_levels(symbol, compute_if_missing=False)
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
            from market.ohlcv_utils import isolate_session_bars

            c_df = isolate_session_bars(
                candles, ref_dt=now_dt, tz_convert="Asia/Kolkata", fallback_to_latest_date=True
            )
            if c_df is None or len(c_df) < 2:
                c_df = candles
            vols = c_df["volume"].values if "volume" in c_df.columns else c_df["Volume"].values
            highs = c_df["high"].values if "high" in c_df.columns else c_df["High"].values
            lows = c_df["low"].values if "low" in c_df.columns else c_df["Low"].values
            closes = c_df["close"].values if "close" in c_df.columns else c_df["Close"].values
            tot_v = float(vols.sum())
            if tot_v > 0:
                tp_arr = (highs + lows + closes) / 3.0
                spot_vwap = round(float((tp_arr * vols).sum() / tot_v), 2)
        except Exception as exc_vwap:
            logger.debug("[DefinedRiskNeutral] Spot VWAP calc skipped for %s: %s", symbol, exc_vwap)
            spot_vwap = 0.0

    # Require at least 2 confirming range-bound signals (or index in low VIX <= 16.5 with narrow range)
    if evidence_score < 2 and not (ctx.is_index and vix <= 16.5 and is_narrow_day):
        return None

    # Dynamic contract DTE & effective-dated expiry resolution
    dte_val = 7
    exp_str_lot = None
    try:
        raw_chain = ctx.option_chain
        chain_contracts = (
            raw_chain.contracts
            if hasattr(raw_chain, "contracts")
            else (raw_chain if isinstance(raw_chain, list) else [])
        )
        if chain_contracts:
            exp_str_lot = getattr(chain_contracts[0], "expiry", None)
            if exp_str_lot:
                from engine.alert_expiry import _parse_expiry_date

                exp_d = _parse_expiry_date(exp_str_lot)
                if exp_d:
                    dte_val = max(0, (exp_d - now_dt.date()).days)
        if dte_val == 7:
            from market.calendar import get_nearest_weekly_expiry

            n_exp = get_nearest_weekly_expiry(
                symbol, ref_date=now_dt.date(), ref_time=now_dt.time()
            )
            if n_exp:
                dte_val = max(0, (n_exp - now_dt.date()).days)
                if not exp_str_lot:
                    exp_str_lot = n_exp.isoformat()
    except Exception as e_dte:
        logger.debug(f"[DefinedRiskNeutral] Error resolving dynamic DTE for {symbol}: {e_dte}")
        dte_val = 7

    # Construct Iron Condor strategy with effective-dated lot size
    lot_size = get_fno_lot_size(symbol, expiry_date=exp_str_lot)
    iv = max(0.10, min(0.35, vix / 100.0))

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
        target_level=round(t1_profit / eff_lot, 2),
        stop_loss=round(spread.max_loss / eff_lot, 2),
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
