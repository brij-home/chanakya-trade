"""
engine/alert_view_models/desktop_vm.py
────────────────────────────────────
Server-authoritative AlertViewModel (`alert.vm`) for Desktop UI, SSE, and API consumers.
Eliminates split-brain frontend guessing of `is_derivative`, `is_option_sell`,
`payoff_direction`, execution levels, target-hit flags, effective-dated lot sizes,
auditor badges, and depth provenance.
"""

from __future__ import annotations

from datetime import datetime
import logging
import math
import re
from typing import Any, Optional

from config.constants import IST

logger = logging.getLogger("engine.alert_view_models.desktop_vm")

_SPOT_RADAR_TYPES: frozenset[str] = frozenset(
    {
        "LEVEL_ARMED_TRIGGER",
        "PRE_INFLECTION_DRYUP",
        "ASYMMETRIC_OPPORTUNITY",
        "SQUEEZE_BREAKOUT",
        "SQUEEZE_BREAKDOWN",
        "PATTERN_COILING",
        "MOMENTUM_ACCELERATION",
        "POCKET_PIVOT",
        "PRECURSOR_RADAR",
        "SMC_SWEEP",
        "CIRCUIT_WARNING",
        "COMMODITY_MOMENTUM",
        "TURTLE_SOUP_SHORT",
        "TURTLE_SOUP_PLUS_ONE_LONG",
        "TURTLE_SOUP_SWEEP",
        "CRYPTO_SQUEEZE",
        "CRYPTO_MOMENTUM",
    }
)
_PRE_TRIGGER_STAGES: frozenset[str] = frozenset(
    {"EARLY_WARNING", "STALK", "PRIMED", "PENDING", "ACTIONABLE"}
)
_TERMINAL_STAGES: frozenset[str] = frozenset(
    {
        "INVALIDATED",
        "SETUP_DISQUALIFIED",
        "EXPIRED",
        "SESSION_CLOSE_EXIT",
        "SUPERSEDED",
        "TIME_STOP_EXIT",
        "COMPLETED",
        "TARGET_ACHIEVED",
        "RUNNER_EXIT",
        "SL_HIT",
        "ARCHIVED",
    }
)
_CREDIT_STRATEGIES: frozenset[str] = frozenset(
    {
        "IRON_CONDOR",
        "IRON_FLY",
        "SHORT_STRANGLE",
        "SHORT_STRADDLE",
        "BULL_PUT_SPREAD",
        "BEAR_CALL_SPREAD",
        "DEFINED_RISK_NEUTRAL",
        "ASYMMETRIC_IRON_CONDOR",
    }
)
_DEBIT_STRATEGIES: frozenset[str] = frozenset({"BULL_CALL_SPREAD", "BEAR_PUT_SPREAD"})


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    m = re.search(r"[-+]?[\d,]+(?:\.\d+)?", str(val))
    if not m:
        return None
    try:
        f = float(m.group(0).replace(",", ""))
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _pos(val: Any) -> Optional[float]:
    f = _num(val)
    return f if (f is not None and f > 0) else None


def _clean_symbol(raw: Any) -> str:
    return re.sub(
        r"^(NSE|BSE|NFO|BFO|MCX|CDS|CRYPTO|BINANCE|DERIBIT):",
        "",
        str(raw or "").strip().upper(),
    )


def build_alert_view_model(alert: Any, *, now_ist: Optional[datetime] = None) -> dict[str, Any]:
    """Build canonical, JSON-safe server-authoritative view model for an AutoAlert."""
    ref_dt = now_ist or datetime.now(IST)
    metrics = _get(alert, "metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    plan = _get(alert, "actionable_plan")
    plan = plan if isinstance(plan, dict) else {}
    trade_plan = plan.get("trade_plan") if isinstance(plan.get("trade_plan"), dict) else {}
    opt_plan = plan.get("option_plan") if isinstance(plan.get("option_plan"), dict) else {}
    spread = (
        _get(alert, "hedged_spread")
        or plan.get("hedged_spread")
        or metrics.get("hedged_spread")
        or opt_plan.get("hedged_spread")
        or trade_plan.get("hedged_spread")
    )
    spread = spread if isinstance(spread, dict) else {}

    atype = str(_get(alert, "alert_type", "") or "").upper().strip()
    exch = str(_get(alert, "exchange", "") or "").upper().strip()
    seg = str(_get(alert, "segment", "") or "").upper().strip()
    sym = _clean_symbol(_get(alert, "symbol", ""))
    dir_u = str(_get(alert, "direction", "") or metrics.get("direction") or "").upper().strip()
    stage_u = str(_get(alert, "stage", "") or "").upper().strip()
    tgt_status = str(_get(alert, "target_status", "") or "").upper().strip()
    csym = str(_get(alert, "contract_symbol", "") or opt_plan.get("contract_symbol") or "").strip()
    csym_u = csym.upper()
    opt_type = str(_get(alert, "option_type", "") or opt_plan.get("option_type") or "").upper()
    if opt_type not in ("CE", "PE"):
        opt_type = "CE" if csym_u.endswith("CE") else ("PE" if csym_u.endswith("PE") else "")
    strike = _pos(_get(alert, "strike") or opt_plan.get("strike") or plan.get("strike"))
    deriv_type = str(_get(alert, "derivative_type", "") or "").upper()
    strat_u = str(
        spread.get("strategy_name")
        or metrics.get("strategy")
        or plan.get("options_recommended_structure")
        or plan.get("action")
        or ""
    ).upper()
    flow_u = str(spread.get("flow_type") or "").upper()

    is_crypto = exch in ("CRYPTO", "BINANCE", "DERIBIT") or seg == "CRYPTO" or sym.endswith("USDT")
    is_mcx = exch == "MCX" or seg in ("MCX", "COMMODITY")
    is_cds = exch == "CDS" or seg in ("CDS", "CURRENCY")
    is_future = bool(
        deriv_type == "FUT" or atype == "FUTURES" or "FUT" in csym_u or sym.endswith("FUT")
    )
    is_neutral_spread = bool(
        (
            atype in ("DEFINED_RISK_NEUTRAL", "IRON_CONDOR_PINNING")
            or strat_u in _CREDIT_STRATEGIES
            or flow_u == "NET_CREDIT"
            or (deriv_type == "SPREAD" and dir_u == "NEUTRAL")
        )
        and strat_u not in _DEBIT_STRATEGIES
        and flow_u != "NET_DEBIT"
    )
    is_debit_spread = bool(
        not is_neutral_spread
        and (strat_u in _DEBIT_STRATEGIES or flow_u == "NET_DEBIT")
        and (
            atype == "INDEX_POSITIONAL_SPREAD"
            or deriv_type == "SPREAD"
            or str(plan.get("instrument_type") or "").upper() == "OPTION_SPREAD"
            or bool(spread.get("legs"))
        )
    )
    has_option_contract = bool(
        (csym_u.endswith("CE") or csym_u.endswith("PE"))
        or (
            opt_type in ("CE", "PE") and (strike is not None or _pos(opt_plan.get("entry_premium")))
        )
        or str(plan.get("instrument_type") or "").upper() == "OPTION"
        or atype in ("OPTIONS_MOMENTUM", "OPTION_WRITE")
        or (atype == "GAMMA_BLAST" and opt_type in ("CE", "PE"))
    )

    is_spot_setup = bool(
        not is_future
        and not has_option_contract
        and not is_neutral_spread
        and not is_debit_spread
        and atype in _SPOT_RADAR_TYPES
    )
    is_derivative = bool(
        not is_spot_setup
        and (is_future or has_option_contract or is_neutral_spread or is_debit_spread)
    )

    # Single authoritative option-seller / payoff classifier
    is_option_sell = False
    if is_neutral_spread:
        is_option_sell = True
    elif has_option_contract and not is_debit_spread:
        try:
            from engine.alert_expiry import is_option_seller

            is_option_sell = bool(is_option_seller(alert))
        except Exception as exc_sell:
            logger.debug(f"[DesktopVM] is_option_seller fallback: {exc_sell}")
            is_option_sell = atype == "OPTION_WRITE"

    is_bear = dir_u in ("BEAR", "BEARISH", "SELL", "SHORT")

    if is_neutral_spread:
        payoff_direction = "CORRIDOR"
        is_upward = False
        inst_class = "CREDIT_SPREAD"
    elif is_debit_spread:
        payoff_direction = "UP"
        is_upward = True
        inst_class = "DEBIT_SPREAD"
    elif has_option_contract:
        is_upward = not is_option_sell
        payoff_direction = "UP" if is_upward else "DOWN"
        inst_class = "OPTION_SELL" if is_option_sell else "OPTION_BUY"
    elif is_future:
        is_upward = not is_bear
        payoff_direction = "UP" if is_upward else "DOWN"
        inst_class = "FUTURE"
    elif is_crypto:
        is_upward = not is_bear
        payoff_direction = "UP" if is_upward else "DOWN"
        inst_class = "CRYPTO"
    elif is_mcx:
        is_upward = not is_bear
        payoff_direction = "UP" if is_upward else "DOWN"
        inst_class = "COMMODITY"
    elif is_cds:
        is_upward = not is_bear
        payoff_direction = "UP" if is_upward else "DOWN"
        inst_class = "CURRENCY"
    else:
        is_upward = not is_bear
        payoff_direction = "UP" if is_upward else "DOWN"
        inst_class = "INDEX_SPOT" if seg == "FNO_INDEX" else "EQUITY_SPOT"

    spot_val = _pos(
        _get(alert, "underlying_spot") or metrics.get("spot") or metrics.get("underlying_spot")
    )
    raw_ltp = _pos(_get(alert, "ltp"))
    raw_opt_prem = _pos(_get(alert, "option_premium"))
    if (
        has_option_contract
        and raw_opt_prem
        and spot_val
        and abs(raw_opt_prem - spot_val) / spot_val < 0.05
    ):
        raw_opt_prem = None

    # Resolve levels strictly in the alert's own price domain (never spot-scale on options)
    def _is_spot_scale(v: Optional[float]) -> bool:
        if v is None or v <= 0 or not has_option_contract or is_neutral_spread:
            return False
        if spot_val and spot_val > 0 and abs(v - spot_val) / spot_val < 0.35:
            return True
        if ("NIFTY" in sym or "SENSEX" in sym or "BANKEX" in sym) and v > 3000:
            return True
        return False

    if is_neutral_spread:
        entry = _pos(
            spread.get("net_credit_per_unit")
            or plan.get("entry_price")
            or metrics.get("net_credit")
        )
        sl = _pos(plan.get("stop_loss") or _get(alert, "stop_loss"))
        t1 = _pos(plan.get("target_1")) or (round(entry * 0.5, 2) if entry else None)
        t2 = _pos(plan.get("target_2")) or (round(entry * 0.2, 2) if entry else None)
        t3 = 0.0 if entry is not None else None
        current_px = entry
    elif is_debit_spread:
        entry = _pos(spread.get("net_debit_per_unit") or opt_plan.get("entry_premium"))
        sl = _pos(opt_plan.get("sl_premium")) or (round(entry * 0.5, 2) if entry else None)
        t1 = _pos(opt_plan.get("t1_premium"))
        t2 = _pos(opt_plan.get("t2_premium"))
        t3 = _pos(opt_plan.get("t3_premium"))
        current_px = entry
    elif has_option_contract:
        entry = next(
            (
                v
                for v in (
                    _pos(opt_plan.get("entry_premium")),
                    _pos(_get(alert, "initial_entry_premium")),
                    _pos(_get(alert, "trigger_level")),
                    raw_opt_prem,
                    raw_ltp,
                )
                if v and not _is_spot_scale(v)
            ),
            None,
        )
        sl = next(
            (
                v
                for v in (
                    _pos(opt_plan.get("sl_premium")),
                    _pos(_get(alert, "option_stop_loss")),
                    _pos(_get(alert, "stop_loss")),
                )
                if v and not _is_spot_scale(v)
            ),
            None,
        )
        t1 = next(
            (
                v
                for v in (
                    _pos(opt_plan.get("t1_premium")),
                    _pos(_get(alert, "option_target_level")),
                    _pos(_get(alert, "target_level")),
                    _pos(plan.get("target_1")),
                )
                if v and not _is_spot_scale(v)
            ),
            None,
        )
        t2 = next(
            (
                v
                for v in (
                    _pos(opt_plan.get("t2_premium")),
                    _pos(plan.get("target_2")),
                    _pos(metrics.get("target_2")),
                )
                if v and not _is_spot_scale(v)
            ),
            None,
        )
        t3 = next(
            (
                v
                for v in (
                    _pos(opt_plan.get("t3_premium")),
                    _pos(plan.get("target_3")),
                    _pos(metrics.get("target_3")),
                )
                if v and not _is_spot_scale(v)
            ),
            None,
        )
        current_px = (
            raw_opt_prem
            if raw_opt_prem is not None
            else (raw_ltp if (raw_ltp and not _is_spot_scale(raw_ltp)) else entry)
        )
    else:
        entry = _pos(
            _get(alert, "trigger_level")
            or trade_plan.get("entry_price")
            or plan.get("entry_price")
            or raw_ltp
            or spot_val
        )
        sl = _pos(
            _get(alert, "stop_loss")
            or _get(alert, "tactical_sl")
            or trade_plan.get("invalidation_stop")
            or plan.get("stop_loss")
        )
        t1 = _pos(
            _get(alert, "target_level")
            or metrics.get("target_1")
            or trade_plan.get("target_1")
            or plan.get("target_1")
        )
        t2 = _pos(metrics.get("target_2") or trade_plan.get("target_2") or plan.get("target_2"))
        t3 = _pos(metrics.get("target_3") or trade_plan.get("target_3") or plan.get("target_3"))
        current_px = (
            raw_ltp if raw_ltp is not None else (spot_val if spot_val is not None else entry)
        )

    init_sl_cand = next(
        (
            v
            for v in (
                _pos(opt_plan.get("initial_sl_premium")),
                _pos(plan.get("initial_invalidation_stop")),
                _pos(_get(alert, "initial_stop_loss")),
            )
            if v and not _is_spot_scale(v)
        ),
        None,
    )
    is_trailed_in_profit = bool(
        not is_neutral_spread and entry and sl and ((sl >= entry) if is_upward else (sl <= entry))
    )
    # Use initial stop-loss for risk% and R:R when SL has already been trailed in profit
    risk_sl = sl
    if is_trailed_in_profit and init_sl_cand and entry:
        if (is_upward and init_sl_cand < entry) or ((not is_upward) and init_sl_cand > entry):
            risk_sl = init_sl_cand
        else:
            risk_sl = None

    from engine.options_hedging import resolve_credit_spread_payoff

    _cs_vm = resolve_credit_spread_payoff(alert) if is_neutral_spread else None
    if _cs_vm is not None:
        sl_risk_pct = _cs_vm["wing_risk_pct"]
        t1_rr = _cs_vm["rr_ratio"]
    else:
        sl_risk_pct = (
            round(abs(entry - risk_sl) / entry * 100.0, 2)
            if (entry and risk_sl and entry > 0)
            else None
        )
        t1_rr = (
            round(abs(t1 - entry) / abs(entry - risk_sl), 2)
            if (entry and risk_sl and t1 and abs(entry - risk_sl) > 0)
            else None
        )
    locked_r = (
        round(
            ((sl - entry) if is_upward else (entry - sl)) / abs(entry - risk_sl),
            2,
        )
        if (is_trailed_in_profit and entry and sl and risk_sl and abs(entry - risk_sl) > 0)
        else None
    )

    nc_raw = _pos(
        opt_plan.get("no_chase_boundary")
        or _get(alert, "no_chase_boundary")
        or plan.get("no_chase_boundary")
    )
    spot_nc = _pos(
        _get(alert, "spot_no_chase_boundary")
        or metrics.get("spot_no_chase_boundary")
        or plan.get("spot_no_chase_boundary")
    )
    if has_option_contract and nc_raw and _is_spot_scale(nc_raw):
        if spot_nc is None:
            spot_nc = nc_raw
        nc_raw = None

    # Effective-dated lot size (Jan 2027+ SENSEX=25 & 35 NSE stocks)
    expiry_date = str(_get(alert, "expiry_date") or opt_plan.get("expiry_date") or "")[:10] or None
    leg_exp_mismatch = False
    spread_legs = spread.get("legs") if isinstance(spread.get("legs"), list) else []
    if spread_legs and expiry_date:
        leg_exps = {
            str(lg.get("expiry") or "")[:10]
            for lg in spread_legs
            if isinstance(lg, dict) and lg.get("expiry")
        }
        if leg_exps and expiry_date not in leg_exps:
            leg_exp_mismatch = True

    lot_size: Optional[int] = None
    if is_derivative:
        raw_lot = _num(
            _get(alert, "lot_size")
            or opt_plan.get("lot_size")
            or spread.get("lot_size")
            or plan.get("lot_size")
        )
        if raw_lot and raw_lot > 1:
            lot_size = int(raw_lot)
        else:
            try:
                from market.instruments import get_fno_lot_size

                eff_lot = int(get_fno_lot_size(csym or sym, expiry_date=expiry_date) or 0)
                if eff_lot > 1:
                    lot_size = eff_lot
            except Exception as exc_lot:
                logger.debug(f"[DesktopVM] Lot lookup fallback for {sym}: {exc_lot}")

    # Effective-dated intraday cutoff via market/rule_schedule.py
    cutoff_ist = "24X7"
    if not is_crypto:
        if is_mcx:
            cutoff_ist = "23:15"
        else:
            try:
                from market.rule_schedule import (
                    intraday_squareoff_cutoff,
                    is_expiring_index_contract,
                )

                exp_d = datetime.strptime(expiry_date, "%Y-%m-%d").date() if expiry_date else None
                is_exp_idx = bool(
                    is_derivative
                    and is_expiring_index_contract(csym or sym, ref_dt.date(), expiry_date=exp_d)
                )
                cutoff_ist = intraday_squareoff_cutoff(
                    ref_dt.date(), is_derivative=is_derivative, expiring_index=is_exp_idx
                ).strftime("%H:%M")
            except Exception as exc_cut:
                logger.debug(f"[DesktopVM] Cutoff lookup fallback: {exc_cut}")
                cutoff_ist = "15:15"

    # Truthful auditor badge
    scr = metrics.get("scrutiny") if isinstance(metrics.get("scrutiny"), dict) else {}
    aud_model = str(scr.get("auditor_model") or "").upper() or None
    aud_status = str(scr.get("status") or "").upper() or None
    if not scr:
        aud_badge = "PENDING"
    elif aud_status == "APPROVED" and aud_model and "FALLBACK" not in aud_model:
        aud_badge = "AI"
    else:
        aud_badge = "QNT"

    # Depth provenance & single canonical imbalance
    tbt_audit = (
        metrics.get("tbt_depth_audit") if isinstance(metrics.get("tbt_depth_audit"), dict) else {}
    )
    tbt_live = str(tbt_audit.get("tbt_status") or "").upper() == "LIVE"
    tbt_verified = bool(metrics.get("tbt_verified") or tbt_live)
    if tbt_live and tbt_audit.get("obi_50") is not None:
        depth_source = "TBT_50"
        depth_imb = round(float(tbt_audit["obi_50"]), 4)
    elif _get(alert, "order_book_depth_imbalance") is not None:
        depth_source = "L2_5"
        depth_imb = round(float(_get(alert, "order_book_depth_imbalance")), 4)
    else:
        depth_source = "NONE"
        depth_imb = None

    # Pre-trigger / milestone hit flags aligned with payoff_direction
    is_triggered = bool(
        _get(alert, "triggered_at") or (stage_u and stage_u not in _PRE_TRIGGER_STAGES)
    )
    is_pre_trigger = not is_triggered and stage_u in _PRE_TRIGGER_STAGES
    is_terminal = (
        stage_u in _TERMINAL_STAGES
        or bool(_get(alert, "is_archived"))
        or bool(_get(alert, "is_invalidated"))
    )
    milestones = _get(alert, "achieved_milestones") or []
    ms_set = (
        {str(x).upper() for x in milestones}
        if isinstance(milestones, (list, tuple, set))
        else set()
    )

    if is_terminal:
        is_t3_hit = (
            stage_u in ("TARGET_ACHIEVED", "COMPLETED")
            or tgt_status == "TARGET_ACHIEVED"
            or "T3_ACHIEVED" in ms_set
        )
        is_t2_hit = (
            is_t3_hit
            or stage_u == "T2_ACHIEVED"
            or tgt_status == "T2_ACHIEVED"
            or "T2_ACHIEVED" in ms_set
        )
        is_t1_hit = (
            is_t2_hit
            or stage_u == "T1_ACHIEVED"
            or tgt_status == "T1_ACHIEVED"
            or "T1_ACHIEVED" in ms_set
        )
        is_sl_hit = stage_u == "SL_HIT" or tgt_status == "SL_HIT"
    elif is_pre_trigger or current_px is None or is_neutral_spread:
        is_sl_hit = False
        is_t1_hit = False
        is_t2_hit = False
        is_t3_hit = False
    else:
        is_sl_hit = bool(
            stage_u == "SL_HIT"
            or (sl is not None and (current_px <= sl if is_upward else current_px >= sl))
        )
        is_t3_hit = bool(
            not is_sl_hit
            and (
                tgt_status == "TARGET_ACHIEVED"
                or (t3 is not None and (current_px >= t3 if is_upward else current_px <= t3))
            )
        )
        is_t2_hit = bool(
            not is_sl_hit
            and (
                is_t3_hit
                or tgt_status == "T2_ACHIEVED"
                or (t2 is not None and (current_px >= t2 if is_upward else current_px <= t2))
            )
        )
        is_t1_hit = bool(
            not is_sl_hit
            and (
                is_t2_hit
                or tgt_status == "T1_ACHIEVED"
                or (t1 is not None and (current_px >= t1 if is_upward else current_px <= t1))
            )
        )

    warnings: list[str] = []
    if leg_exp_mismatch:
        warnings.append("LEG_EXPIRY_MISMATCH")
    if exch in ("NFO", "BFO") and not is_derivative:
        warnings.append("UNCONTRACTED_FNO_EXCHANGE")
    if aud_model and "FALLBACK" in aud_model:
        warnings.append("QUANT_FALLBACK_NO_LLM")
    if tbt_live and metrics.get("tbt_verified") is False:
        warnings.append("TBT_VERIFIED_FLAG_STALE")

    return {
        "schema_version": 1,
        "instrument_class": inst_class,
        "is_derivative": is_derivative,
        "is_option_sell": is_option_sell,
        "is_neutral_spread": is_neutral_spread,
        "is_debit_spread": is_debit_spread,
        "payoff_direction": payoff_direction,
        "is_upward_payoff": is_upward,
        "entry": entry,
        "sl": sl,
        "initial_stop_loss": init_sl_cand,
        "is_trailed_in_profit": is_trailed_in_profit,
        "locked_r": locked_r,
        "t1": t1,
        "t2": t2,
        "t3": t3,
        "sl_risk_pct": sl_risk_pct,
        "t1_rr": t1_rr,
        "no_chase_boundary": nc_raw,
        "spot_no_chase_boundary": spot_nc,
        "current_price": current_px,
        "underlying_spot": spot_val,
        "lot_size": lot_size,
        "expiry_date": expiry_date,
        "leg_expiry_mismatch": leg_exp_mismatch,
        "intraday_cutoff_ist": cutoff_ist,
        "auditor_badge": aud_badge,
        "auditor_model": aud_model,
        "auditor_status": aud_status,
        "auditor_fallback_reason": scr.get("fallback_reason"),
        "depth_source": depth_source,
        "depth_imbalance": depth_imb,
        "tbt_verified": tbt_verified,
        "spread_pct": _num(_get(alert, "bid_ask_spread_pct")),
        "contract_spread_pct": _num(metrics.get("contract_spread_pct")),
        "underlying_spread_pct": _num(metrics.get("underlying_spread_pct")),
        "is_pre_trigger": is_pre_trigger,
        "is_sl_hit": is_sl_hit,
        "is_t1_hit": is_t1_hit,
        "is_t2_hit": is_t2_hit,
        "is_t3_hit": is_t3_hit,
        "data_warnings": warnings,
    }
