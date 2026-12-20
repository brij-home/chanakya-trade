"""
engine/detectors/mtf_ote_stoch_payload.py
───────────────────────────────────────────
Option chain contract selection, net-of-cost calibration, and dual-coordinate
AutoAlert payload construction for `mtf_ote_stoch_scalp`.
"""

from __future__ import annotations

import logging
import threading
from datetime import date, datetime
from typing import Any, Optional

from analysis.mtf_ote_stoch import MTFOTEStochEvaluation
from engine.alert_identity import generate_alert_id
from engine.alert_model import ActionableBlueprint, AutoAlert
from engine.detectors.index_directional_core import (
    resolve_contract_greeks_and_dte,
    score_index_option_contract_quality,
)
from engine.detectors.index_option_common import calibrate_index_option_risk_and_targets
from engine.executable_risk_reward import calculate_net_executable_rr
from engine.option_resolver import build_spot_anchored_option_overlay, is_index_symbol
from engine.position_sizer import get_lot_size
from market.instruments import get_fno_lot_size

logger = logging.getLogger("chanakya.detectors.mtf_ote_stoch_payload")

_SESSION_OI_LOCK = threading.Lock()
_SESSION_BASELINE_OI: dict[tuple[str, str], int] = {}


def trim_session_baseline_oi(*, keep_session_date: Optional[str] = None) -> int:
    """Prune stale session baseline OI entries and register with memory guard (returns evicted count)."""
    from config.constants import IST

    cur_sess = str(keep_session_date or datetime.now(IST).strftime("%Y%m%d"))[:10]
    with _SESSION_OI_LOCK:
        stale_keys = [k for k in _SESSION_BASELINE_OI if k[0] != cur_sess]
        for k in stale_keys:
            _SESSION_BASELINE_OI.pop(k, None)
        evicted = len(stale_keys)
        if not evicted and len(_SESSION_BASELINE_OI) > 2500:
            drop_n = len(_SESSION_BASELINE_OI) - 2500
            for k in list(_SESSION_BASELINE_OI.keys())[:drop_n]:
                _SESSION_BASELINE_OI.pop(k, None)
                evicted += 1
        return evicted


try:
    from engine.memory_guard import register_trim_callback as _reg_trim_cb

    _reg_trim_cb(trim_session_baseline_oi)
except Exception as _exc_reg_oi:
    logger.debug("[mtf_ote_stoch_payload] Memory guard registration skipped: %s", _exc_reg_oi)


def _resolve_effective_oi_change(contract: Any, session_date: Optional[str]) -> int:
    """Return exchange oi_change if provided, else derive intraday ΔOI from session baseline OI."""
    raw_oi = int(getattr(contract, "oi", 0) or 0)
    raw_chg = int(getattr(contract, "oi_change", 0) or getattr(contract, "change_in_oi", 0) or 0)
    from config.constants import IST

    sess = str(session_date or datetime.now(IST).strftime("%Y%m%d"))[:10]
    sym = str(getattr(contract, "symbol", "") or "").upper().split(":")[-1].strip()
    if raw_chg != 0:
        if raw_oi > 0 and sym:
            with _SESSION_OI_LOCK:
                if (sess, sym) not in _SESSION_BASELINE_OI:
                    if len(_SESSION_BASELINE_OI) > 5000:
                        _SESSION_BASELINE_OI.clear()
                    _SESSION_BASELINE_OI[(sess, sym)] = max(0, raw_oi - raw_chg)
        return raw_chg
    if raw_oi <= 0 or not sym:
        return 0
    key = (sess, sym)
    with _SESSION_OI_LOCK:
        if len(_SESSION_BASELINE_OI) > 5000:
            _SESSION_BASELINE_OI.clear()
        base = _SESSION_BASELINE_OI.get(key)
        if base is None:
            _SESSION_BASELINE_OI[key] = raw_oi
            return 0
        return raw_oi - base


def extract_option_walls(
    chain: Optional[list[Any]],
    spot: float,
    gex_regime: str = "NEUTRAL",
    session_date: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Extract nearest Call/Put OI walls from a live option chain."""
    if not chain or spot <= 0:
        return None
    try:
        calls = [
            c
            for c in chain
            if str(getattr(c, "option_type", "") or "").upper() == "CE"
            and float(getattr(c, "strike", 0.0) or 0.0) > spot
        ]
        puts = [
            c
            for c in chain
            if str(getattr(c, "option_type", "") or "").upper() == "PE"
            and float(getattr(c, "strike", 0.0) or 0.0) < spot
        ]
        out: dict[str, Any] = {"gex_regime": gex_regime}
        if len(calls) >= 3:
            top_c = max(calls, key=lambda c: int(getattr(c, "oi", 0) or 0))
            if int(getattr(top_c, "oi", 0) or 0) > 0:
                out["max_call_oi_strike"] = float(getattr(top_c, "strike", 0.0) or 0.0)
                out["max_ce_oi_change"] = _resolve_effective_oi_change(top_c, session_date)
        if len(puts) >= 3:
            top_p = max(puts, key=lambda c: int(getattr(c, "oi", 0) or 0))
            if int(getattr(top_p, "oi", 0) or 0) > 0:
                out["max_put_oi_strike"] = float(getattr(top_p, "strike", 0.0) or 0.0)
                out["max_pe_oi_change"] = _resolve_effective_oi_change(top_p, session_date)
        return out
    except Exception as exc_wall:
        logger.debug("[mtf_ote_stoch_payload] Option wall parse skipped: %s", exc_wall)
        return None


def _select_liquid_option_from_chain(
    *,
    clean_sym: str,
    spot: float,
    direction: str,
    chain: list[Any],
    now_dt: datetime,
) -> Optional[Any]:
    opt_type = "CE" if direction == "BULLISH" else "PE"
    min_vol = 200 if clean_sym in ("MIDCPNIFTY", "FINNIFTY", "SENSEX", "BANKEX") else 500
    min_oi = 400 if clean_sym in ("MIDCPNIFTY", "FINNIFTY", "SENSEX", "BANKEX") else 1000
    curr_t = now_dt.time()
    session_min = (curr_t.hour * 60 + curr_t.minute) - (9 * 60 + 15)
    if session_min <= 20:
        min_vol = max(50, int(min_vol * 0.25))
        min_oi = max(100, int(min_oi * 0.25))

    candidates = [
        c
        for c in chain
        if str(getattr(c, "option_type", "") or "").upper() == opt_type
        and abs(float(getattr(c, "strike", 0.0) or 0.0) - spot) / max(1.0, spot) <= 0.015
        and float(getattr(c, "last_price", 0.0) or 0.0) >= 5.0
        and int(getattr(c, "volume", 0) or 0) >= min_vol
        and int(getattr(c, "oi", 0) or 0) >= min_oi
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda c: score_index_option_contract_quality(
            c, spot=spot, clean_sym=clean_sym, now_dt=now_dt
        ),
        reverse=True,
    )
    return candidates[0]


def build_option_overlay_from_chain(
    *,
    clean_sym: str,
    opt_exchange: str,
    spot: float,
    ev: MTFOTEStochEvaluation,
    chain: list[Any],
    vix_val: Optional[float],
    now_dt: datetime,
) -> Optional[dict[str, Any]]:
    """Map spot structural plan onto a live chain contract and verify net executable R:R."""
    contract = _select_liquid_option_from_chain(
        clean_sym=clean_sym, spot=spot, direction=ev.direction, chain=chain, now_dt=now_dt
    )
    if contract is None:
        return None

    c_sym = str(getattr(contract, "symbol", "") or "")
    c_strk = float(getattr(contract, "strike", 0.0) or 0.0)
    c_opt = str(getattr(contract, "option_type", "") or "").upper()
    c_ltp = float(getattr(contract, "last_price", 0.0) or 0.0)
    c_exp = getattr(contract, "expiry", None) or getattr(contract, "expiry_date", None)
    bid = float(getattr(contract, "best_bid", 0.0) or getattr(contract, "bid", 0.0) or 0.0)
    ask = float(getattr(contract, "best_ask", 0.0) or getattr(contract, "ask", 0.0) or 0.0)
    if c_ltp <= 0 or not c_sym:
        return None

    if bid > 0 and ask > bid:
        mid = (bid + ask) / 2.0
        if mid > 0 and ((ask - bid) / mid) * 100.0 > 2.2:
            return None

    opt_delta, opt_gamma, opt_iv, dte_days, is_0dte = resolve_contract_greeks_and_dte(
        contract=contract,
        spot=spot,
        strike=c_strk,
        opt_ltp=c_ltp,
        opt_type="CE" if c_opt == "CE" else "PE",
        exp_date=c_exp,
        now_dt=now_dt,
        caller_tag="mtf_ote_stoch_scalp",
        logger=logger,
    )
    eff_delta = max(
        0.35,
        min(0.85, abs(float(opt_delta)) if (opt_delta and abs(float(opt_delta)) > 0) else 0.55),
    )
    entry_anchor = round(max(c_ltp, ask) if (ask > 0 and ask <= c_ltp * 1.03) else c_ltp, 1)
    implied_opt_risk = round(ev.spot_risk_pts * eff_delta, 1)
    scalp_min_risk = max(3.0, round(entry_anchor * 0.08, 1))
    scalp_max_risk = max(scalp_min_risk + 1.0, round(entry_anchor * 0.22, 1))
    opt_risk_raw = round(max(scalp_min_risk, min(scalp_max_risk, implied_opt_risk)), 1)
    raw_sl = round(max(0.5, entry_anchor - opt_risk_raw), 1)
    exp_date_obj: Optional[date] = None
    if c_exp:
        try:
            exp_date_obj = date.fromisoformat(str(c_exp)[:10])
        except ValueError as exc_exp:
            logger.debug("[mtf_ote_stoch_payload] Expiry parse fallback for %s: %s", c_exp, exc_exp)
    lot_sz = get_fno_lot_size(clean_sym, expiry_date=exp_date_obj) or get_lot_size(clean_sym) or 1

    cal = calibrate_index_option_risk_and_targets(
        clean_sym=clean_sym,
        opt_ltp=entry_anchor,
        sl_premium=raw_sl,
        t0_5_premium=round(entry_anchor + opt_risk_raw * 1.35, 1),
        t1_premium=round(entry_anchor + opt_risk_raw * 2.0, 1),
        t2_premium=round(entry_anchor + opt_risk_raw * 3.5, 1),
        t3_premium=round(entry_anchor + opt_risk_raw * 5.0, 1),
        opt_delta=eff_delta,
        vix_val=vix_val,
        atr_5m=ev.atr_1m,
        lot_sz=lot_sz,
        exchange=opt_exchange,
        bid=bid if bid > 0 else None,
        ask=ask if ask > 0 else None,
        preserve_raw_risk=True,
    )
    if not cal.get("passes_net_rr", False):
        logger.info(
            "[mtf_ote_stoch_payload] Rejected %s (%s): Net executable R:R %s below 1.50.",
            c_sym,
            ev.direction,
            cal.get("net_rr_str"),
        )
        return None

    from config.quant_policy import compute_spread_mandate_spot_limit

    spot_ref = float(getattr(ev, "trigger_spot", 0.0) or 0.0)
    wide_idx_limit = compute_spread_mandate_spot_limit(spot_ref, live_vix=vix_val)
    if wide_idx_limit is None and spot_ref > 0:
        wide_idx_limit = round(spot_ref * 0.0025, 2)
    elevated_vix = vix_val is not None and vix_val >= 19.0
    wide_prem_risk = (implied_opt_risk / max(1.0, entry_anchor)) > 0.28
    pref_vehicle = (
        "SPREAD_ONLY"
        if (
            elevated_vix
            or (
                is_index_symbol(clean_sym)
                and wide_idx_limit is not None
                and ev.spot_risk_pts > wide_idx_limit
            )
            or wide_prem_risk
        )
        else "DEFINED_RISK_OPTION"
    )

    return {
        "contract_symbol": c_sym,
        "strike": c_strk,
        "option_type": c_opt,
        "expiry": str(c_exp) if c_exp else None,
        "lot_size": lot_sz,
        "entry_premium": entry_anchor,
        "sl_premium": cal["sl_premium"],
        "t1_premium": cal["t1_premium"],
        "t2_premium": cal["t2_premium"],
        "t3_premium": cal["t3_premium"],
        "net_rr_str": cal["net_rr_str"],
        "net_rr_float": cal["net_rr_float"],
        "delta": opt_delta,
        "gamma": opt_gamma,
        "iv": opt_iv,
        "dte_days": dte_days,
        "is_0dte": is_0dte,
        "preferred_vehicle": pref_vehicle,
        "bid": round(bid, 2) if bid > 0 else None,
        "ask": round(ask, 2) if ask > 0 else None,
        "spread_pct": round(((ask - bid) / ((bid + ask) / 2.0)) * 100.0, 2)
        if (bid > 0 and ask > bid)
        else None,
    }


def build_mtf_ote_stoch_alert(
    *,
    clean_sym: str,
    exch_u: str,
    opt_exchange: str,
    spot: float,
    vwap: Optional[float],
    ev: MTFOTEStochEvaluation,
    opt_overlay: Optional[dict[str, Any]],
    resolved_opt: Any,
    live_vix: Optional[float],
    now_dt: datetime,
    is_test: bool,
) -> AutoAlert:
    """Build deterministic AutoAlert with strict option vs spot scale separation."""
    is_idx = is_index_symbol(clean_sym)
    stock_lot = get_lot_size(clean_sym) or 1
    is_bull = ev.direction == "BULLISH"
    dir_slug = "bull" if is_bull else "bear"
    mode_slug = "neutral-range" if ev.setup_mode == "NEUTRAL_RANGE_EXTREME" else "ote"
    alert_id = generate_alert_id(
        clean_sym,
        "MTF_OTE_STOCH_SCALP",
        session_date=now_dt.date(),
        variant=f"{dir_slug}-{mode_slug}",
    )
    now_iso = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    segment = "FNO_INDEX" if is_idx else ("FNO_STOCK" if stock_lot > 1 else "EQUITY")

    sig_list = [ev.setup_mode, ev.price_action_trigger, *list(ev.anchor_tags)]
    if ev.setup_mode in ("OTE_DEMAND_RETEST", "NEUTRAL_RANGE_EXTREME") and is_bull:
        sig_list.append("PDL_DEMAND_REJECTION")
    elif ev.setup_mode in ("OTE_SUPPLY_RETEST", "NEUTRAL_RANGE_EXTREME") and not is_bull:
        sig_list.append("PDH_SUPPLY_REJECTION")
    if ev.hidden_divergence:
        sig_list.append(ev.hidden_divergence)

    metrics: dict[str, Any] = {
        "strategy": "MTF_OTE_STOCH_SCALP",
        "setup_mode": ev.setup_mode,
        "capture_profile": ev.capture_profile,
        "market_regime": ev.market_regime,
        "htf_regime": ev.htf_regime,
        "spot": spot,
        "vwap": vwap,
        "atr_1m": ev.atr_1m,
        "atr_5m": ev.atr_5m,
        "atr_timeframe": "5m",
        "stoch_k_1m": ev.stoch_k_1m,
        "stoch_d_1m": ev.stoch_d_1m,
        "rsi_1m": ev.rsi_1m,
        "adx_5m": ev.adx_5m,
        "chop_5m": ev.chop_5m,
        "retrace_fib": ev.retrace_fib,
        "pullback_vol_ratio": ev.pullback_vol_ratio,
        "hidden_divergence": ev.hidden_divergence,
        "price_action_trigger": ev.price_action_trigger,
        "anchor_tags": list(ev.anchor_tags),
        "signals": sig_list,
        "is_institutional_thrust": ev.capture_profile == "MTF_TREND_EXPANSION",
        "is_pullback": True,
        "target_1": ev.target_1,
        "target_2": ev.target_2,
        "runner_target": ev.runner_target,
        "rr_t1": ev.rr_t1,
        "rr_t2": ev.rr_t2,
        "nearest_barrier_label": ev.nearest_barrier_label,
        "nearest_barrier_price": ev.nearest_barrier_price,
        "runway_pts": ev.runway_pts,
        "runway_rr": ev.runway_rr,
        "no_chase_boundary": ev.no_chase_boundary,
        "india_vix": live_vix,
    }

    contract_sym = strike_val = opt_type_val = opt_prem_val = None
    alert_ltp, alert_trigger, alert_sl, alert_target = spot, spot, ev.stop_loss, ev.target_1
    alert_no_chase, alert_exch = ev.no_chase_boundary, exch_u
    alert_deriv_type = "FUTURES" if stock_lot > 1 else "EQUITY"
    tactical_sl_val = ev.stop_loss
    pref_vehicle = "DEFINED_RISK_OPTION" if (is_idx or stock_lot > 1) else "EQUITY"
    final_lot = stock_lot

    if opt_overlay is not None:
        contract_sym = opt_overlay["contract_symbol"]
        strike_val = opt_overlay["strike"]
        opt_type_val = opt_overlay["option_type"]
        opt_prem_val = opt_overlay["entry_premium"]
        tactical_sl_val = opt_overlay["sl_premium"]
        pref_vehicle = opt_overlay["preferred_vehicle"]
        final_lot = opt_overlay["lot_size"]
        opt_risk_pts = max(0.5, round(opt_prem_val - tactical_sl_val, 1))
        opt_no_chase = round(opt_prem_val + 0.35 * opt_risk_pts, 1)
        alert_ltp, alert_trigger, alert_sl = opt_prem_val, opt_prem_val, tactical_sl_val
        alert_target, alert_no_chase = opt_overlay["t1_premium"], opt_no_chase
        alert_exch, alert_deriv_type = opt_exchange, "OPTION"
        metrics.update(
            {
                "option_contract": contract_sym,
                "option_entry": opt_prem_val,
                "option_sl": tactical_sl_val,
                "option_t1": opt_overlay["t1_premium"],
                "option_t2": opt_overlay["t2_premium"],
                "option_t3": opt_overlay["t3_premium"],
                "spot_stop_loss": ev.stop_loss,
                "spot_target_1": ev.target_1,
                "spot_target_2": ev.target_2,
                "spot_invalidation_anchor": ev.stop_loss,
                "net_executable_rr": opt_overlay["net_rr_float"],
                "net_risk_reward": opt_overlay["net_rr_str"],
                "delta": opt_overlay["delta"],
                "iv": opt_overlay["iv"],
                "dte_days": opt_overlay["dte_days"],
                "is_0dte": opt_overlay["is_0dte"],
                "best_bid": opt_overlay.get("bid"),
                "best_ask": opt_overlay.get("ask"),
                "bid_ask_spread_pct": opt_overlay["spread_pct"],
            }
        )
        act_plan = ActionableBlueprint(
            action=f"BUY {opt_type_val}",
            entry_range=f"₹{opt_prem_val:,.1f} – ₹{opt_no_chase:,.1f} (Spot ₹{spot:,.2f})",
            trigger_level=opt_prem_val,
            invalidation_stop=tactical_sl_val,
            target_1=opt_overlay["t1_premium"],
            target_2=opt_overlay["t2_premium"],
            runner_target=opt_overlay["t3_premium"],
            risk_reward=opt_overlay["net_rr_str"],
            no_chase_boundary=opt_no_chase,
            execution_style="LIMIT_ON_PULLBACK",
            lot_size=final_lot,
            tactical_sl=f"₹{tactical_sl_val:,.1f} (Option SL)",
            structural_spot_sl=f"{clean_sym} ₹{ev.stop_loss:,.2f} Spot SL",
            dual_invalidation={
                "tactical_option_sl": tactical_sl_val,
                "structural_spot_sl": ev.stop_loss,
                "underlying_sl": ev.stop_loss,
            },
            when_to_buy=(
                f"Enter {contract_sym} near ₹{opt_prem_val:,.1f} on 1m {ev.price_action_trigger} "
                f"(StochRSI {ev.stoch_k_1m:.1f}/{ev.stoch_d_1m:.1f}, Spot ₹{spot:,.2f})."
            ),
            when_to_wait=f"DO NOT CHASE option above ₹{opt_no_chase:,.1f}.",
            profit_rule=(
                f"Step SL to -0.35R at +1.0R; scale 35% at +1.35R & lock SL to cost; "
                f"scale 40% at T1 (₹{opt_overlay['t1_premium']:,.1f}) & trail runner via 1m 9-EMA."
            ),
            segment=segment,
            contract=contract_sym,
            strike=strike_val,
            option_type=opt_type_val,
            expiry_date=opt_overlay["expiry"],
            bid_ask_spread_pct=opt_overlay["spread_pct"],
            extra_details={
                "option_plan": opt_overlay,
                "net_risk_reward": opt_overlay["net_rr_str"],
            },
        ).to_dict()
        headline = (
            f"{'🟢' if is_bull else '🔴'} MTF OTE StochRSI ({ev.setup_mode}): "
            f"{contract_sym} @ ₹{opt_prem_val:,.1f} | Spot ₹{spot:,.2f} | Net R:R {opt_overlay['net_rr_str']}"
        )
    elif resolved_opt is not None and getattr(resolved_opt, "entry_premium", 0) > 0:
        opt_m, overlay_plan = build_spot_anchored_option_overlay(
            resolved_opt,
            clean_sym=clean_sym,
            spot=spot,
            spot_sl=ev.stop_loss,
            spot_target=ev.target_1,
        )
        metrics.update(opt_m)
        act_plan = overlay_plan or {}
        headline = (
            f"{'🟢' if is_bull else '🔴'} MTF OTE StochRSI ({ev.setup_mode}): "
            f"{resolved_opt.contract_symbol} @ ₹{resolved_opt.entry_premium:,.1f} | Spot ₹{spot:,.2f} (1:{ev.rr_t1:.1f})"
        )
    else:
        rr_net = calculate_net_executable_rr(
            symbol=clean_sym,
            direction=ev.direction,
            entry_price=spot,
            stop_loss=ev.stop_loss,
            target_price=ev.target_1,
            quantity=max(1, stock_lot),
            segment="FUTURES" if stock_lot > 1 else "EQUITY_INTRADAY",
            exchange=exch_u,
        )
        net_rr_val = getattr(rr_net, "executable_indicative_rr_raw", None)
        if net_rr_val is not None:
            metrics["net_executable_rr"] = round(float(net_rr_val), 2)
        act_plan = ActionableBlueprint(
            action="BUY" if is_bull else "SELL",
            entry_range=f"₹{min(spot, ev.no_chase_boundary):,.2f} – ₹{max(spot, ev.no_chase_boundary):,.2f}",
            trigger_level=spot,
            invalidation_stop=ev.stop_loss,
            target_1=ev.target_1,
            target_2=ev.target_2,
            runner_target=ev.runner_target,
            risk_reward=f"1:{ev.rr_t1:.1f}",
            no_chase_boundary=ev.no_chase_boundary,
            execution_style="LIMIT_ON_PULLBACK",
            lot_size=final_lot,
            structural_spot_sl=f"{clean_sym} ₹{ev.stop_loss:,.2f}",
            when_to_buy=(
                f"Enter on {ev.price_action_trigger} with 1m StochRSI ({ev.stoch_k_1m:.1f}/{ev.stoch_d_1m:.1f}) "
                f"turning inside {ev.retrace_fib:.2f} Fib zone."
            ),
            when_to_wait=f"DO NOT CHASE beyond ₹{ev.no_chase_boundary:,.2f}.",
            profit_rule="Scale 50% at T1 (+2R) & shift SL to cost; scale 25% at T2; trail runner.",
            segment=segment,
        ).to_dict()
        headline = (
            f"{'🟢' if is_bull else '🔴'} MTF OTE StochRSI ({ev.setup_mode}): "
            f"{clean_sym} {'LONG' if is_bull else 'SHORT'} @ ₹{spot:,.2f} | SL ₹{ev.stop_loss:,.2f} | T1 ₹{ev.target_1:,.2f}"
        )

    return AutoAlert(
        alert_id=alert_id,
        alert_type="MTF_OTE_STOCH_SCALP",
        stage="CONFIRMED",
        symbol=clean_sym,
        exchange=alert_exch,
        direction=ev.direction,
        derivative_type=alert_deriv_type,
        headline=headline,
        summary=ev.summary,
        ltp=alert_ltp,
        underlying_spot=spot,
        trigger_level=alert_trigger,
        stop_loss=alert_sl,
        initial_stop_loss=alert_sl,
        target_level=alert_target,
        no_chase_boundary=alert_no_chase,
        confidence=ev.confidence,
        created_at=now_iso,
        is_live=not is_test,
        environment="TEST" if is_test else "LIVE",
        contract_symbol=contract_sym,
        strike=strike_val,
        option_type=opt_type_val,
        option_premium=opt_prem_val,
        tactical_sl=tactical_sl_val,
        structural_spot_sl=ev.stop_loss,
        lot_size=final_lot,
        segment=segment,
        time_horizon="SCALP"
        if (opt_overlay is not None or ev.setup_mode == "NEUTRAL_RANGE_EXTREME")
        else "INTRADAY",
        entry_type="LIMIT_ON_PULLBACK",
        preferred_vehicle=pref_vehicle,
        bid_ask_spread_pct=(
            float(opt_overlay["spread_pct"])
            if (opt_overlay is not None and opt_overlay.get("spread_pct") is not None)
            else None
        ),
        metrics=metrics,
        actionable_plan=act_plan,
    )
