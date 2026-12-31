"""
engine/pipeline/scrutiny_validators.py
──────────────────────────────────────
Pure deterministic Tier-1 scrutiny validators extracted from `engine/alert_scrutiny.py`.

Each validator evaluates one cohesive domain (TBT 50-depth & L2 depth, circuit
headroom, A/D market breadth, sector RRG, SEBI physical settlement expiry week,
L2/L3 resting wall & spoof traps, option bid-ask spread friction, and Apr-2026
statutory friction net expectancy) without changing monkeypatch seams or error
strings expected by downstream safety suites.
"""

from __future__ import annotations

from datetime import datetime, time as dtime
import logging
import os
import re
from typing import Any, Optional

from config.constants import (
    DEFINED_RISK_SPREAD_ALERT_TYPES,
    FNO_INDEX_ROOTS,
    IST,
    OptionSide,
    MULTI_SESSION_HORIZONS,
    is_bearish_direction,
    is_bullish_direction,
)

logger = logging.getLogger("engine.alert_scrutiny")


def validate_physical_settlement_gate(
    *,
    alert: Any,
    metrics_dict: dict[str, Any],
    sym: str,
    is_non_equity_desk: bool,
    is_index_sym: bool,
    flags: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 24: Prohibit current-month single-stock options during SEBI physical settlement week."""
    if not is_non_equity_desk and not is_index_sym:
        try:
            csym = getattr(alert, "contract_symbol", "") or metrics_dict.get("contract_symbol", "")
            opt_type = getattr(alert, "option_type", "") or metrics_dict.get("option_type", "")
            is_stock_opt = bool(
                opt_type in (OptionSide.CE, OptionSide.PE)
                or (
                    csym
                    and (str(csym).endswith(OptionSide.CE) or str(csym).endswith(OptionSide.PE))
                )
            )
            if is_stock_opt:
                from engine.alert_expiry import is_monthly_physical_expiry_week

                contract_exp = getattr(alert, "expiry_date", "") or metrics_dict.get(
                    "expiry_date", ""
                )
                if contract_exp and is_monthly_physical_expiry_week(str(contract_exp), symbol=sym):
                    is_next_month = bool(
                        metrics_dict.get("is_next_month_routed")
                        or metrics_dict.get("rollover_series") == "NEXT_MONTH"
                        or metrics_dict.get("rollover_protected") is True
                    )
                    if not is_next_month:
                        flags["physical_expiry_valid"] = False
                        return (
                            False,
                            f"SEBI Physical Delivery Expiry Week Veto: Single-stock option {csym or sym} "
                            f"belongs to current-month settlement week ({contract_exp}). "
                            f"Trading current-month stock options during settlement week is prohibited due to "
                            f"elevated delivery margin and expiry risk. "
                            f"Route exclusively to Next-Month contract.",
                            flags,
                        )
        except Exception as e_pexp:
            logger.debug(f"[Scrutiny] Physical expiry gate bypassed: {e_pexp}")
    flags["physical_expiry_valid"] = True
    return True, "", flags


def validate_l2_l3_resting_wall_gate(
    *,
    alert: Any,
    metrics_dict: dict[str, Any],
    clean_sym: str,
    sym: str,
    direction: str,
    ltp: float,
    t1: float,
    is_non_equity_desk: bool,
    flags: dict[str, Any],
    now_time: Optional[dtime] = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 25: Audit L2/L3 spoofing traps, immovable fortress walls, and adaptive OBI-50."""
    l3_data = None
    if isinstance(metrics_dict, dict):
        l3_data = metrics_dict.get("l3_microstructure") or metrics_dict.get("order_book_audit")
    if not l3_data and hasattr(alert, "extra_metrics") and isinstance(alert.extra_metrics, dict):
        l3_data = alert.extra_metrics.get("l3_microstructure") or alert.extra_metrics.get(
            "order_book_audit"
        )

    if not l3_data and not is_non_equity_desk:
        try:
            from market.fyers_tbt_manager import fyers_tbt_manager

            for _cand in (clean_sym, sym):
                if not _cand:
                    continue
                _d_pub = fyers_tbt_manager.get_50_depth(_cand, allow_rest_fallback=False)
                if isinstance(_d_pub, dict) and _d_pub.get("status") not in (None, "UNAVAILABLE"):
                    l3_data = _d_pub
                    break
        except Exception as e:
            logger.debug(f"[AlertScrutiny] Depth cache lookup suppressed: {e}")

    if l3_data and isinstance(l3_data, dict):
        opt_side = getattr(alert, "option_type", "")
        is_call_side = is_bullish_direction(direction, opt_side)
        is_put_side = is_bearish_direction(direction, opt_side)

        fleeing_bid = bool(l3_data.get("fleeing_bid_wall_detected"))
        fleeing_ask = bool(l3_data.get("fleeing_ask_wall_detected"))
        spoof_msg = l3_data.get("spoof_trap_warning")

        if is_call_side and (fleeing_bid or (spoof_msg and "BID_SPOOF" in spoof_msg)):
            flags["order_book_sanctity_valid"] = False
            return (
                False,
                "Order Book Spoof Trap: Resting institutional bid floor abruptly fled as price approached. "
                "Disallow long entry into an artificial liquidity rugpull.",
                flags,
            )
        elif is_put_side and (fleeing_ask or (spoof_msg and "ASK_SPOOF" in spoof_msg)):
            flags["order_book_sanctity_valid"] = False
            return (
                False,
                "Order Book Spoof Trap: Resting institutional ask ceiling abruptly fled as price approached. "
                "Disallow short entry into an artificial bear trap.",
                flags,
            )

        fortress_ask = bool(l3_data.get("fortress_ask_wall_confirmed"))
        fortress_bid = bool(l3_data.get("fortress_bid_wall_confirmed"))
        ask_walls = l3_data.get("ask_walls", [])
        bid_walls = l3_data.get("bid_walls", [])

        if is_call_side and fortress_ask:
            near_ask_walls = [
                w
                for w in ask_walls
                if ltp > 0
                and (w.get("strength") in ("FORTRESS", "STRONG"))
                and (float(w.get("price", 0)) <= max(t1, ltp * 1.025))
                and (float(w.get("price", 0)) >= ltp)
            ]
            if near_ask_walls:
                w_obj = near_ask_walls[0]
                flags["order_book_sanctity_valid"] = False
                return (
                    False,
                    f"Institutional Fortress Ask Wall Veto: Immovable resting ask wall holding at ₹{w_obj.get('price')} "
                    f"({w_obj.get('qty', 0):,} contracts, {w_obj.get('book_share_pct', 0)}% book share) "
                    f"caps upside before Target 1 (₹{t1:,.2f}).",
                    flags,
                )

        elif is_put_side and fortress_bid:
            near_bid_walls = [
                w
                for w in bid_walls
                if ltp > 0
                and (w.get("strength") in ("FORTRESS", "STRONG"))
                and (float(w.get("price", 0)) >= min(t1, ltp * 0.975))
                and (float(w.get("price", 0)) <= ltp)
            ]
            if near_bid_walls:
                w_obj = near_bid_walls[0]
                flags["order_book_sanctity_valid"] = False
                return (
                    False,
                    f"Institutional Fortress Bid Floor Veto: Immovable resting bid floor holding at ₹{w_obj.get('price')} "
                    f"({w_obj.get('qty', 0):,} contracts, {w_obj.get('book_share_pct', 0)}% book share) "
                    f"blocks downside before Target 1 (₹{t1:,.2f}).",
                    flags,
                )

        obi_val = l3_data.get("obi_50")
        if obi_val is None:
            obi_val = l3_data.get("obi")
        if obi_val is not None:
            try:
                obi_f = float(obi_val)
                flags["l3_obi_50"] = obi_f

                base_threshold = 0.45
                time_mult = 1.0
                try:
                    now_ist = now_time if now_time is not None else datetime.now(IST).time()
                    if (now_ist.hour == 9 and now_ist.minute >= 15) or (
                        now_ist.hour == 9 and now_ist.minute <= 45
                    ):
                        time_mult = 1.20
                    elif (
                        (now_ist.hour == 11 and now_ist.minute >= 30)
                        or (now_ist.hour == 12)
                        or (now_ist.hour == 13 and now_ist.minute <= 30)
                    ):
                        time_mult = 0.80
                    elif (now_ist.hour == 14 and now_ist.minute >= 30) or (
                        now_ist.hour == 15 and now_ist.minute <= 30
                    ):
                        time_mult = 1.10
                except Exception as e_time:
                    logger.debug(f"[AlertScrutiny] OBI time multiplier fallback: {e_time}")
                    time_mult = 1.0

                vix_mult = 1.0
                try:
                    from config.quant_policy import VIX_COMPRESSED_MAX
                    from market.indices import get_vix

                    vix_val = get_vix()
                    if vix_val and vix_val >= 20.0:
                        vix_mult = 1.20
                    elif vix_val and vix_val <= VIX_COMPRESSED_MAX:
                        vix_mult = 0.85
                except Exception as e_vix:
                    logger.debug(f"[AlertScrutiny] OBI VIX multiplier fallback: {e_vix}")
                    vix_mult = 1.0

                adaptive_threshold = round(
                    min(0.60, max(0.30, base_threshold * time_mult * vix_mult)), 2
                )
                flags["l3_adaptive_threshold"] = adaptive_threshold

                if is_call_side and obi_f <= -adaptive_threshold:
                    flags["order_book_sanctity_valid"] = False
                    return (
                        False,
                        f"Order Book Imbalance Veto: Severe ask supply overhead (OBI-50: {obi_f:+.2f} vs adaptive limit -{adaptive_threshold:.2f}). "
                        f"Total visible ask depth heavily overwhelms bids by >2.5x.",
                        flags,
                    )
                elif is_put_side and obi_f >= +adaptive_threshold:
                    flags["order_book_sanctity_valid"] = False
                    return (
                        False,
                        f"Order Book Imbalance Veto: Heavy bid demand support (OBI-50: {obi_f:+.2f} vs adaptive limit +{adaptive_threshold:.2f}). "
                        f"Total visible bid depth heavily absorbs selling by >2.5x.",
                        flags,
                    )
            except (ValueError, TypeError) as e:
                logger.debug(f"[AlertScrutiny] OBI parsing suppressed: {e}")

    flags["order_book_sanctity_valid"] = True
    return True, "", flags


def validate_option_spread_friction_gate(
    *,
    alert: Any,
    metrics_dict: dict[str, Any],
    flags: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 26: Reject illiquid option contracts with punitive bid-ask spreads."""
    is_opt_contract = (
        getattr(alert, "option_type", "") in ("CE", "PE")
        or getattr(alert, "segment", "") in ("OPT", "OPTIONS", "FNO_OPTIONS")
        or (
            getattr(alert, "contract_symbol", "")
            and (
                "CE" in getattr(alert, "contract_symbol", "")
                or "PE" in getattr(alert, "contract_symbol", "")
            )
        )
    )
    if is_opt_contract:
        try:
            opt_sym = getattr(alert, "contract_symbol", None) or getattr(alert, "symbol", "")
            opt_book = None
            from market.order_book import get_depth_book

            if opt_sym:
                clean_opt = str(opt_sym).split(":")[-1].strip().upper()
                opt_book = get_depth_book(opt_sym)
                if (
                    not (opt_book and (opt_book.best_bid > 0 or opt_book.best_ask > 0))
                    and clean_opt != opt_sym
                ):
                    opt_book = get_depth_book(clean_opt)

            bid_p = 0.0
            ask_p = 0.0
            if opt_book and opt_book.best_bid > 0 and opt_book.best_ask > 0:
                bid_p = opt_book.best_bid
                ask_p = opt_book.best_ask
            elif isinstance(metrics_dict, dict):
                bid_p = float(metrics_dict.get("bid") or metrics_dict.get("best_bid") or 0.0)
                ask_p = float(metrics_dict.get("ask") or metrics_dict.get("best_ask") or 0.0)

            plan_obj = getattr(alert, "actionable_plan", {}) or {}
            if (bid_p <= 0 or ask_p <= 0) and isinstance(plan_obj, dict):
                opt_p = plan_obj.get("option_plan")
                if isinstance(opt_p, dict):
                    bid_p = float(opt_p.get("bid") or 0.0)
                    ask_p = float(opt_p.get("ask") or 0.0)
                    raw_spr = opt_p.get("bid_ask_spread_pct")
                    if raw_spr is None:
                        raw_spr = opt_p.get("spread_pct")
                    if raw_spr is not None:
                        try:
                            # Field is explicitly percentage units (*_pct): never multiply 0.8% by 100 into 80%!
                            raw_spr_f = float(raw_spr)
                            flags["option_spread_pct"] = round(raw_spr_f, 2)
                        except (ValueError, TypeError) as e_spr:
                            logger.debug(f"[alert_scrutiny] Raw spread conversion error: {e_spr}")

            if bid_p > 0 and ask_p > 0 and ask_p >= bid_p:
                mid_p = (bid_p + ask_p) / 2.0
                spread_val = ask_p - bid_p
                spread_pct = (spread_val / mid_p) * 100.0 if mid_p > 0 else 0.0
                flags["option_spread_pct"] = round(spread_pct, 2)
                flags["option_bid"] = bid_p
                flags["option_ask"] = ask_p

            is_index_opt = any(idx in str(opt_sym).upper() for idx in FNO_INDEX_ROOTS)
            max_allowed_spread = 2.5 if is_index_opt else 4.5

            chk_spread = flags.get("option_spread_pct")
            if chk_spread is not None and chk_spread > max_allowed_spread:
                flags["option_spread_friction_valid"] = False
                return (
                    False,
                    f"Option Bid-Ask Spread Friction Veto: Spread of {chk_spread:.1f}% "
                    f"exceeds maximum allowable threshold ({max_allowed_spread:.1f}% for {'Index' if is_index_opt else 'Stock'} options). "
                    f"Punitive execution slippage destroys setup edge.",
                    flags,
                )
        except Exception as e_opt_spread:
            logger.debug(f"[Scrutiny] Option spread friction check error: {e_opt_spread}")

    flags["option_spread_friction_valid"] = True
    return True, "", flags


def validate_statutory_friction_expectancy(
    *,
    alert: Any,
    metrics_dict: dict[str, Any],
    clean_sym: str,
    atype: str,
    direction: str,
    time_horizon: str,
    entry_anchor: float,
    t1: float,
    sl: float,
    is_option_premium_levels: bool,
    is_futures: bool,
    is_swing_setup: bool,
    flags: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 4c-v: Enforce positive post-tax net expectancy after Indian statutory charges."""
    try:
        from engine.charges import calculate_net_expectancy
        from market.instruments import get_fno_lot_size

        is_spread_setup = (
            getattr(alert, "derivative_type", "") == "SPREAD"
            or atype in DEFINED_RISK_SPREAD_ALERT_TYPES
            or "SPREAD" in atype
        )

        if is_spread_setup:
            num_legs = (
                4
                if (
                    "CONDOR" in str(getattr(alert, "headline", "")).upper()
                    or "CONDOR"
                    in str(
                        (getattr(alert, "actionable_plan", None) or {}).get("action", "")
                    ).upper()
                    or (metrics_dict or {}).get("strategy") == "IRON_CONDOR"
                )
                else 2
            )
            spread_lot = (
                get_fno_lot_size(clean_sym, expiry_date=getattr(alert, "expiry_date", None))
                or getattr(alert, "lot_size", 1)
                or 1
            )
            spread_friction = float(num_legs * 50.0)

            max_profit = float((metrics_dict or {}).get("max_profit", 0.0) or 0.0)
            max_loss = float((metrics_dict or {}).get("max_loss", 0.0) or 0.0)
            spread_rr = float((metrics_dict or {}).get("risk_reward_ratio", 0.0) or 0.0)
            if spread_rr <= 0.0:
                plan_rr_str = str(
                    (getattr(alert, "actionable_plan", None) or {}).get("risk_reward", "")
                )
                m_rr_match = re.findall(r"[\d.]+", plan_rr_str)
                if m_rr_match:
                    spread_rr = float(m_rr_match[-1])

            if max_profit <= 0.0:
                if (
                    entry_anchor > 0
                    and t1 > 0
                    and sl > 0
                    and t1 != entry_anchor
                    and sl != entry_anchor
                ):
                    gross_profit = abs(t1 - entry_anchor) * spread_lot
                    gross_loss = abs(entry_anchor - sl) * spread_lot
                else:
                    net_cred = float(
                        (metrics_dict or {}).get("net_credit", 0.0)
                        or (getattr(alert, "actionable_plan", None) or {}).get("entry_price", 0.0)
                        or 30.0
                    )
                    gross_profit = net_cred * spread_lot
                    gross_loss = (
                        (gross_profit / spread_rr) if spread_rr > 0 else (gross_profit * 1.5)
                    )
            else:
                gross_profit = max_profit
                gross_loss = max_loss if max_loss > 0 else (gross_profit / max(0.5, spread_rr))

            net_reward = gross_profit - spread_friction
            net_risk = gross_loss + spread_friction
            net_rr = (net_reward / net_risk) if net_risk > 0 else 0.0
            friction_drag = (spread_friction / max(1.0, gross_profit)) * 100.0

            net_exp = {
                "gross_reward": gross_profit,
                "gross_risk": gross_loss,
                "net_reward": net_reward,
                "net_risk": net_risk,
                "net_rr": net_rr,
                "friction_drag_pct": friction_drag,
                "total_friction": spread_friction,
            }
            flags["friction_net_expectancy"] = net_exp

            is_neutral_credit_spread = bool(
                str(getattr(alert, "direction", "") or "").upper() == "NEUTRAL"
                or atype in DEFINED_RISK_SPREAD_ALERT_TYPES
                or "CONDOR" in str(getattr(alert, "headline", "")).upper()
                or "CREDIT" in str((metrics_dict or {}).get("strategy", "")).upper()
                or (metrics_dict or {}).get("strategy") == "IRON_CONDOR"
            )
            min_spread_rr = 0.25 if is_neutral_credit_spread else 0.8
            if net_exp["net_reward"] <= 0.0 or (
                net_exp["net_rr"] < min_spread_rr and not is_swing_setup
            ):
                flags["friction_valid"] = False
                return (
                    False,
                    f"Statutory Friction Veto: Multi-leg spread post-tax net reward (₹{net_exp['net_reward']:.2f}) or net R:R (1:{net_exp['net_rr']:.2f}) fails minimum viable expectancy ({net_exp['friction_drag_pct']:.1f}% friction drag).",
                    flags,
                )
            flags["friction_valid"] = True
            return True, "", flags

        if (
            clean_sym in FNO_INDEX_ROOTS
            and not is_option_premium_levels
            and not is_futures
            and not getattr(alert, "contract_symbol", None)
        ):
            flags["friction_valid"] = True
            flags["friction_note"] = "INDEX_SPOT_UNCONTRACTED"
            return True, "", flags

        eval_qty = 1
        _lot_candidates = [
            getattr(alert, "contract_symbol", None),
            getattr(alert, "underlying", None),
            clean_sym,
        ]
        _explicit_lot = int(getattr(alert, "lot_size", 0) or 0) or int(
            (metrics_dict or {}).get("lot_size") or 0
        )
        if is_option_premium_levels or is_futures:
            eval_seg = "OPTIONS" if is_option_premium_levels else "FUTURES"
            resolved_lot = _explicit_lot if _explicit_lot > 1 else 0
            if resolved_lot <= 1:
                for _cand in _lot_candidates:
                    if not _cand:
                        continue
                    _l = get_fno_lot_size(
                        str(_cand), expiry_date=getattr(alert, "expiry_date", None)
                    )
                    if _l and _l > 1:
                        resolved_lot = _l
                        break
            eval_qty = max(1, int(resolved_lot or 1))
        else:
            eval_seg = (
                "EQUITY_INTRADAY"
                if time_horizon in ("INTRADAY", "SCALP", "INTRADAY_SCALP_ONLY")
                else "EQUITY_DELIVERY"
            )
            eval_qty = max(1, int(50000.0 / entry_anchor)) if entry_anchor > 0 else 1

        eval_side = (
            "BUY" if (is_option_premium_levels or is_bullish_direction(direction)) else "SELL"
        )

        spread_bps = 0.0005
        if isinstance(metrics_dict, dict) and "spread_bps" in metrics_dict:
            try:
                spread_bps = max(0.0002, float(metrics_dict["spread_bps"]) / 10000.0)
            except (ValueError, TypeError):
                spread_bps = 0.0005

        net_exp = calculate_net_expectancy(
            entry_price=entry_anchor,
            target_price=t1,
            stop_price=sl,
            quantity=eval_qty,
            segment=eval_seg,
            entry_side=eval_side,
            half_spread_pct=spread_bps,
        )
        flags["friction_net_expectancy"] = net_exp

        if net_exp["net_reward"] <= 0.0 or (net_exp["net_rr"] < 0.8 and not is_swing_setup):
            flags["friction_valid"] = False
            return (
                False,
                f"Statutory Friction Veto: Post-tax net reward (₹{net_exp['net_reward']:.2f}) or net R:R (1:{net_exp['net_rr']:.2f}) fails minimum viable expectancy after Indian statutory charges and slippage ({net_exp['friction_drag_pct']:.1f}% friction drag).",
                flags,
            )
        flags["friction_valid"] = True
    except Exception as e_fric:
        logger.debug(f"[AlertScrutiny] Friction net expectancy check note: {e_fric}")
        flags["friction_valid"] = True

    return True, "", flags


def validate_tbt_and_l2_depth_gate(
    *,
    alert: Any,
    clean_sym: str,
    is_index_sym: bool,
    is_bull_setup: bool,
    is_bear_setup: bool,
    flags: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 7d: Institutional TBT 50-depth & L2 5-depth order book liquidity/trap validation."""
    try:
        from market.fyers_tbt_manager import (
            FyersTbtManager,
            fyers_tbt_manager,
            resolve_tradable_tbt_symbol,
        )

        if getattr(fyers_tbt_manager, "is_connected", False):
            tbt_mgr = fyers_tbt_manager
        else:
            try:
                tbt_mgr = FyersTbtManager()
            except Exception as e_mgr:
                logger.debug(f"[AlertScrutiny] TBT manager init fallback: {e_mgr}")
                tbt_mgr = fyers_tbt_manager

        depth = None
        obi_limit_buy = -0.20 if is_index_sym else -0.35
        obi_limit_sell = 0.20 if is_index_sym else 0.35

        tradable_sym = resolve_tradable_tbt_symbol(alert.symbol) or resolve_tradable_tbt_symbol(
            clean_sym
        )
        contract_sym = getattr(alert, "contract_symbol", None) or getattr(
            alert, "option_symbol", None
        )

        depth_sym_used = None
        if tbt_mgr and getattr(tbt_mgr, "is_connected", False):
            for sym_cand in (tradable_sym, contract_sym, alert.symbol, clean_sym):
                if sym_cand and not depth:
                    d = tbt_mgr.get_50_depth(sym_cand)
                    if d and d.get("status") not in ("UNAVAILABLE", None):
                        depth = d
                        depth_sym_used = str(sym_cand).upper()
                        break

            if not depth and tbt_mgr:
                prom_sym = tradable_sym or contract_sym or getattr(alert, "symbol", None)
                if prom_sym:
                    try:
                        tbt_mgr.promote_jit_scout(
                            prom_sym,
                            duration_sec=120.0,
                            reason=str(getattr(alert, "alert_type", "SCRUTINY_FINALIST")),
                        )
                    except Exception as _prom_err:
                        logger.debug(f"[AlertScrutiny] JIT TBT promotion exception: {_prom_err}")

        if depth and depth.get("status") != "UNAVAILABLE":
            obi_50 = float(depth.get("obi_50", 0.0) or 0.0)
            ltp_d = float(depth.get("ltp", 0.0) or 0.0)
            depth_status = str(depth.get("status") or "ACTIVE").upper()
            depth_transport = str(depth.get("transport") or "").upper()
            is_5l_depth = (
                depth_status in ("DATA_SOCKET_5L", "L2_FALLBACK")
                or depth_transport == "DATA_SOCKET_5L"
                or int(depth.get("depth_levels") or 0) == 5
            )
            obi_label = "OBI-5" if is_5l_depth else "OBI-50"
            book_label = "5-depth DataSocket book" if is_5l_depth else "50-depth book"
            is_opt_contract_book = bool(
                depth_sym_used
                and (
                    depth_sym_used.endswith(("CE", "PE"))
                    or (contract_sym and depth_sym_used == str(contract_sym).upper())
                )
            )
            eff_obi_limit_buy = (
                -0.50
                if (is_5l_depth and is_opt_contract_book)
                else (-0.35 if is_5l_depth else obi_limit_buy)
            )
            eff_obi_limit_sell = (
                0.50
                if (is_5l_depth and is_opt_contract_book)
                else (0.35 if is_5l_depth else obi_limit_sell)
            )
            eff_bull_depth = (is_bull_setup and not is_bear_setup) or is_opt_contract_book
            eff_bear_depth = (is_bear_setup and not is_bull_setup) and not is_opt_contract_book
            if hasattr(alert, "metrics") and isinstance(alert.metrics, dict):
                alert.metrics["tbt_depth_audit"] = {
                    "obi_50": obi_50,
                    "obi_5": obi_50 if is_5l_depth else None,
                    "depth_levels": 5 if is_5l_depth else 50,
                    "depth_capability": "L2_5_DEPTH_ONLY" if is_5l_depth else "TBT_50_DEPTH",
                    "transport": depth_transport or depth_status,
                    "density_score": float(depth.get("density_score", 0.0) or 0.0),
                    "fortress_ask": bool(depth.get("fortress_ask_wall_confirmed")),
                    "fortress_bid": bool(depth.get("fortress_bid_wall_confirmed")),
                    "spoof_warning": depth.get("spoof_trap_warning"),
                    "tbt_status": depth.get("status", "ACTIVE"),
                }
            if eff_bull_depth:
                spoof_msg = depth.get("spoof_trap_warning")
                spoof_msg_u = str(spoof_msg or "").upper()
                if depth.get("fleeing_bid_wall_detected") or spoof_msg_u.startswith("BID_SPOOF"):
                    flags["spoof_rugpull_detected"] = True
                    return (
                        False,
                        f"TBT L3 Spoof Rugpull Veto: {spoof_msg or 'Resting buy wall fled as price approached (deceptive liquidity).'}",
                        flags,
                    )
                if depth.get("fortress_ask_wall_confirmed"):
                    _fortress_obi_limit = -0.15 if is_5l_depth else -0.10
                    if obi_50 <= _fortress_obi_limit:
                        flags["fortress_ask_wall"] = True
                        return (
                            False,
                            f"TBT L3 Fortress Ask Wall Veto: Confirmed immovable institutional ask wall blocking upside ({obi_label}: {obi_50:+.2f} <= {_fortress_obi_limit:+.2f}).",
                            flags,
                        )
                    flags["fortress_ask_wall_advisory"] = True
                    if hasattr(alert, "metrics") and isinstance(alert.metrics, dict):
                        alert.metrics.setdefault("tbt_depth_audit", {})["fortress_ask_advisory"] = (
                            True
                        )
                if obi_50 <= eff_obi_limit_buy:
                    flags["adverse_tbt_imbalance"] = True
                    return (
                        False,
                        f"TBT Order Book Imbalance Veto: Severe ask pressure overhead ({obi_label}: {obi_50:+.2f} <= {eff_obi_limit_buy:+.2f}). Heavy institutional supply on {book_label}.",
                        flags,
                    )
                ask_walls = depth.get("ask_walls", [])
                if ask_walls and ltp_d > 0:
                    closest_wall = ask_walls[0]["price"]
                    wall_headroom_pct = ((closest_wall - ltp_d) / ltp_d) * 100.0
                    if 0.0 < wall_headroom_pct <= 0.20:
                        wall_qty = ask_walls[0]["qty"]
                        flags["trap_immediate_resistance"] = True
                        return (
                            False,
                            f"TBT Iceberg Wall Veto: Massive resting ask wall ({wall_qty:,} contracts at ₹{closest_wall:,.1f}, only {wall_headroom_pct:.2f}% headroom). High rejection risk.",
                            flags,
                        )
            elif eff_bear_depth:
                spoof_msg = depth.get("spoof_trap_warning")
                spoof_msg_u = str(spoof_msg or "").upper()
                if depth.get("fleeing_ask_wall_detected") or spoof_msg_u.startswith("ASK_SPOOF"):
                    flags["spoof_rugpull_detected"] = True
                    return (
                        False,
                        f"TBT L3 Spoof Rugpull Veto: {spoof_msg or 'Resting ask wall fled as price approached (deceptive liquidity).'}",
                        flags,
                    )
                if depth.get("fortress_bid_wall_confirmed"):
                    _fortress_obi_limit = 0.15 if is_5l_depth else 0.10
                    if obi_50 >= _fortress_obi_limit:
                        flags["fortress_bid_wall"] = True
                        return (
                            False,
                            f"TBT L3 Fortress Bid Wall Veto: Confirmed immovable institutional bid wall blocking downside ({obi_label}: {obi_50:+.2f} >= {_fortress_obi_limit:+.2f}).",
                            flags,
                        )
                    flags["fortress_bid_wall_advisory"] = True
                    if hasattr(alert, "metrics") and isinstance(alert.metrics, dict):
                        alert.metrics.setdefault("tbt_depth_audit", {})["fortress_bid_advisory"] = (
                            True
                        )
                if obi_50 >= eff_obi_limit_sell:
                    flags["adverse_tbt_imbalance"] = True
                    return (
                        False,
                        f"TBT Order Book Imbalance Veto: Severe bid absorption beneath ({obi_label}: {obi_50:+.2f} >= {eff_obi_limit_sell:+.2f}). Heavy institutional demand on {book_label}.",
                        flags,
                    )
                bid_walls = depth.get("bid_walls", [])
                if bid_walls and ltp_d > 0:
                    closest_wall = bid_walls[0]["price"]
                    wall_headroom_pct = ((ltp_d - closest_wall) / ltp_d) * 100.0
                    if 0.0 < wall_headroom_pct <= 0.20:
                        wall_qty = bid_walls[0]["qty"]
                        flags["trap_immediate_support"] = True
                        return (
                            False,
                            f"TBT Iceberg Wall Veto: Massive resting bid wall ({wall_qty:,} contracts at ₹{closest_wall:,.1f}, only {wall_headroom_pct:.2f}% headroom). High bounce risk.",
                            flags,
                        )
        else:
            try:
                from market.order_book import get_depth_book

                book_sym = tradable_sym or clean_sym
                book = get_depth_book(book_sym)
                if book and book.total_bid_qty > 0 and book.total_ask_qty > 0:
                    obi_5 = book.obi(5)
                    _is_opt_l2 = str(book_sym or "").upper().endswith(("CE", "PE"))
                    _l2_bull = (is_bull_setup and not is_bear_setup) or _is_opt_l2
                    _l2_bear = (is_bear_setup and not is_bull_setup) and not _is_opt_l2
                    l2_limit_buy = -0.22 if is_index_sym else -0.35
                    l2_limit_sell = 0.22 if is_index_sym else 0.35
                    if (_l2_bull and obi_5 <= l2_limit_buy) or (
                        _l2_bear and obi_5 >= l2_limit_sell
                    ):
                        flags["adverse_l2_imbalance"] = True
                        flags["l2_obi_5"] = round(float(obi_5), 3)
                        if hasattr(alert, "metrics") and isinstance(alert.metrics, dict):
                            alert.metrics["l2_depth_advisory"] = {
                                "symbol": book_sym,
                                "obi_5": round(float(obi_5), 3),
                                "is_option_book": _is_opt_l2,
                            }
                        if not is_index_sym and not _is_opt_l2:
                            if _l2_bull and obi_5 <= -0.75:
                                return (
                                    False,
                                    f"L2 Order Book Imbalance Veto: Heavy ask dominance on 5-depth book (OBI-5: {obi_5:+.2f} <= -0.75).",
                                    flags,
                                )
                            elif _l2_bear and obi_5 >= 0.75:
                                return (
                                    False,
                                    f"L2 Order Book Imbalance Veto: Heavy bid dominance on 5-depth book (OBI-5: {obi_5:+.2f} >= +0.75).",
                                    flags,
                                )
            except Exception as e_l2:
                logger.debug(f"[AlertScrutiny] L2 fallback depth check skipped: {e_l2}")
    except Exception as e:
        logger.debug(f"[AlertScrutiny] TBT depth microstructure evaluation passed through: {e}")
    return True, "", flags


def validate_circuit_limit_headroom_gate(
    *,
    alert: Any,
    metrics_dict: dict[str, Any],
    direction: str,
    ltp: float,
    t1: float,
    risk_pts: float,
    is_option_premium_levels: bool,
    flags: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 21: Prevent targets/room truncated by upper or lower exchange circuit bands."""
    uc_raw = metrics_dict.get("upper_circuit")
    if uc_raw is None:
        alert_uc = getattr(alert, "upper_circuit", None)
        if isinstance(alert_uc, (int, float, str)):
            uc_raw = alert_uc
    try:
        upper_circuit = float(uc_raw or 0.0)
    except (ValueError, TypeError):
        upper_circuit = 0.0

    lc_raw = metrics_dict.get("lower_circuit")
    if lc_raw is None:
        alert_lc = getattr(alert, "lower_circuit", None)
        if isinstance(alert_lc, (int, float, str)):
            lc_raw = alert_lc
    try:
        lower_circuit = float(lc_raw or 0.0)
    except (ValueError, TypeError):
        lower_circuit = 0.0

    if not is_option_premium_levels and ltp > 0:
        if is_bullish_direction(direction) and upper_circuit > 0:
            if t1 > upper_circuit:
                flags["circuit_headroom_valid"] = False
                return (
                    False,
                    f"Circuit Ceiling Veto: Target 1 (₹{t1:,.2f}) exceeds Upper Circuit (₹{upper_circuit:,.2f}); target is mathematically unreachable within current session price band.",
                    flags,
                )
            if upper_circuit > ltp:
                uc_headroom_pts = upper_circuit - ltp
                uc_headroom_pct = (uc_headroom_pts / ltp) * 100.0
                if uc_headroom_pts < (1.25 * risk_pts) or uc_headroom_pct < 0.8:
                    flags["circuit_headroom_valid"] = False
                    return (
                        False,
                        f"Insufficient Circuit Headroom: Spot ₹{ltp:,.2f} is within {uc_headroom_pct:.2f}% of Upper Circuit (₹{upper_circuit:,.2f}); risk-reward ratio is truncated by exchange price band.",
                        flags,
                    )
        elif is_bearish_direction(direction) and lower_circuit > 0:
            if t1 < lower_circuit:
                flags["circuit_headroom_valid"] = False
                return (
                    False,
                    f"Circuit Floor Veto: Target 1 (₹{t1:,.2f}) is below Lower Circuit (₹{lower_circuit:,.2f}); target is mathematically unreachable within current session price band.",
                    flags,
                )
            if lower_circuit < ltp:
                lc_headroom_pts = ltp - lower_circuit
                lc_headroom_pct = (lc_headroom_pts / ltp) * 100.0
                if lc_headroom_pts < (1.25 * risk_pts) or lc_headroom_pct < 0.8:
                    flags["circuit_headroom_valid"] = False
                    return (
                        False,
                        f"Insufficient Circuit Headroom: Spot ₹{ltp:,.2f} is within {lc_headroom_pct:.2f}% of Lower Circuit (₹{lower_circuit:,.2f}); risk-reward ratio is truncated by exchange price band.",
                        flags,
                    )
    flags["circuit_headroom_valid"] = True
    return True, "", flags


def validate_market_breadth_alignment_gate(
    *,
    alert: Any,
    metrics_dict: dict[str, Any],
    sym: str,
    direction: str,
    ltp: float,
    is_non_equity_desk: bool,
    flags: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 22: Enforce Advance/Decline market breadth macro tide alignment."""
    is_test_runner = (
        ("PYTEST_CURRENT_TEST" in os.environ)
        or (os.environ.get("CHANAKYA_TESTING") == "1")
        or (os.environ.get("DEPLOY_MODE") == "test")
    )
    enforce_breadth = (not is_non_equity_desk) and (
        not is_test_runner
        or (os.environ.get("ENFORCE_TEST_BREADTH") == "1")
        or ("market_breadth" in metrics_dict)
        or ("enforce_breadth" in metrics_dict)
    )
    if is_non_equity_desk:
        flags["market_breadth_valid"] = True
    if enforce_breadth:
        try:
            from market.sentiment import get_market_breadth

            mb = get_market_breadth()
            if mb and mb.verdict != "UNAVAILABLE" and getattr(mb, "ad_ratio", 0.0) > 0:
                is_index_sym = (
                    sym in FNO_INDEX_ROOTS or getattr(alert, "segment", "") == "FNO_INDEX"
                )
                opt_side = getattr(alert, "option_type", "")
                is_call_side = is_bullish_direction(direction, opt_side)
                is_put_side = is_bearish_direction(direction, opt_side)
                _alert_hz = (getattr(alert, "time_horizon", "INTRADAY") or "INTRADAY").upper()
                is_multi_session = _alert_hz in MULTI_SESSION_HORIZONS

                if (
                    (mb.verdict == "BROAD_DECLINE" and mb.ad_ratio <= 0.75)
                    or mb.ad_ratio <= 0.65
                    or (mb.declines >= 1.5 * max(1, mb.advances))
                ):
                    u_spot_ref = float(
                        getattr(alert, "underlying_spot", 0.0)
                        or (
                            metrics_dict.get("spot", 0.0) if isinstance(metrics_dict, dict) else 0.0
                        )
                        or ltp
                        or 0.0
                    )
                    if is_call_side:
                        has_bull_order_flow = bool(
                            (metrics_dict.get("order_flow_bullish") is True)
                            or (metrics_dict.get("cvd_aligned") is True)
                            or (float(metrics_dict.get("tbt_imbalance", 0.0) or 0.0) >= 1.5)
                            or (metrics_dict.get("is_institutional_thrust") is True)
                        )
                        has_price_momentum = bool(
                            (
                                float(
                                    metrics_dict.get("rvol", 0.0)
                                    or metrics_dict.get("rvol_val", 0.0)
                                    or metrics_dict.get("bar_rvol", 0.0)
                                    or metrics_dict.get("tod_rvol", 0.0)
                                    or 0.0
                                )
                                >= 1.5
                            )
                            or (metrics_dict.get("day_high_breakout") is True)
                            or (
                                getattr(alert, "alert_type", "")
                                in (
                                    "INITIAL_BALANCE_BREAKOUT",
                                    "INTRADAY_BREAKOUT_SPARK",
                                    "OPTIONS_MOMENTUM",
                                )
                            )
                            or (
                                getattr(alert, "strategy", "")
                                in (
                                    "INITIAL_BALANCE_BREAKOUT",
                                    "INTRADAY_BREAKOUT_SPARK",
                                    "OPTIONS_MOMENTUM",
                                )
                            )
                            or (float(metrics_dict.get("day_change_pct", 0.0) or 0.0) >= 0.80)
                        )
                        is_equity_decoupled = bool(
                            not is_index_sym
                            and (
                                (metrics_dict.get("is_decoupler") is True)
                                or (float(metrics_dict.get("sector_rs", 0.0) or 0.0) >= 1.5)
                                or is_multi_session
                                or has_bull_order_flow
                                or has_price_momentum
                            )
                        )
                        hbcm_meta_mb = (
                            metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None
                        )
                        hbcm_allows_ce = True
                        if (
                            isinstance(hbcm_meta_mb, dict)
                            and hbcm_meta_mb.get("total_heavyweights", 0) > 0
                        ):
                            hbcm_allows_ce = (hbcm_meta_mb.get("bullish_count", 0) >= 2) and (
                                hbcm_meta_mb.get("bearish_count", 0) <= 2
                            )
                        prev_close_ref = float(
                            metrics_dict.get("prev_close", 0.0)
                            or getattr(alert, "prev_close", 0.0)
                            or 0.0
                        )
                        is_gap_or_trend_expansion = bool(
                            prev_close_ref > 0
                            and (u_spot_ref - prev_close_ref) / prev_close_ref * 100 >= 0.40
                        ) or bool(has_bull_order_flow)
                        _vwap_ref_mb = float(
                            metrics_dict.get("vwap", 0.0) or getattr(alert, "vwap", 0.0) or 0.0
                        )
                        _leader_override_mb = bool(
                            is_index_sym
                            and (
                                flags.get("hbcm_leader_reduced_size")
                                or (
                                    isinstance(hbcm_meta_mb, dict)
                                    and hbcm_meta_mb.get("bullish_count", 0) >= 2
                                    and hbcm_meta_mb.get("bearish_count", 0) <= 1
                                    and _vwap_ref_mb > 0
                                    and u_spot_ref >= _vwap_ref_mb * 1.0015
                                )
                            )
                        )
                        is_index_reversal = bool(
                            is_index_sym
                            and (
                                _leader_override_mb
                                or (
                                    hbcm_allows_ce
                                    and (
                                        (
                                            metrics_dict.get("day_low")
                                            and (u_spot_ref - float(metrics_dict["day_low"]))
                                            / max(1.0, float(metrics_dict["day_low"]))
                                            * 100
                                            >= 0.40
                                        )
                                        or is_gap_or_trend_expansion
                                    )
                                )
                            )
                        )
                        if _leader_override_mb:
                            flags["breadth_countertrend_spread_required"] = True
                        if not (is_equity_decoupled or is_index_reversal):
                            flags["market_breadth_valid"] = False
                            return (
                                False,
                                f"Market Breadth Liquidation Veto: Broad market is in severe decline "
                                f"(Adv: {mb.advances} / Dec: {mb.declines}, A/D ratio: {mb.ad_ratio:.2f}, verdict: {mb.verdict}). "
                                f"Disallow Call / Bullish setups into widespread institutional market liquidation without constituent breakout.",
                                flags,
                            )

                elif (
                    mb.verdict == "BROAD_RALLY"
                    or mb.ad_ratio >= 1.50
                    or (mb.advances >= 1.5 * max(1, mb.declines))
                ):
                    u_spot_ref = float(
                        getattr(alert, "underlying_spot", 0.0)
                        or (
                            metrics_dict.get("spot", 0.0) if isinstance(metrics_dict, dict) else 0.0
                        )
                        or ltp
                        or 0.0
                    )
                    if is_put_side:
                        has_bear_order_flow = bool(
                            (metrics_dict.get("order_flow_bearish") is True)
                            or (metrics_dict.get("cvd_aligned") is True)
                            or (
                                "tbt_imbalance" in metrics_dict
                                and float(metrics_dict.get("tbt_imbalance", 0.0) or 0.0) > 0
                                and float(metrics_dict.get("tbt_imbalance", 0.0) or 0.0) <= 0.65
                            )
                            or (metrics_dict.get("is_institutional_thrust") is True)
                        )
                        has_price_breakdown = bool(
                            (
                                float(
                                    metrics_dict.get("rvol", 0.0)
                                    or metrics_dict.get("rvol_val", 0.0)
                                    or metrics_dict.get("bar_rvol", 0.0)
                                    or metrics_dict.get("tod_rvol", 0.0)
                                    or 0.0
                                )
                                >= 1.5
                            )
                            or (metrics_dict.get("day_low_breakdown") is True)
                            or (
                                getattr(alert, "alert_type", "")
                                in (
                                    "INITIAL_BALANCE_BREAKDOWN",
                                    "INTRADAY_BREAKDOWN_SPARK",
                                    "OPTIONS_MOMENTUM",
                                )
                            )
                            or (
                                getattr(alert, "strategy", "")
                                in (
                                    "INITIAL_BALANCE_BREAKDOWN",
                                    "INTRADAY_BREAKDOWN_SPARK",
                                    "OPTIONS_MOMENTUM",
                                )
                            )
                            or (float(metrics_dict.get("day_change_pct", 0.0) or 0.0) <= -0.80)
                        )
                        is_equity_decoupled = bool(
                            not is_index_sym
                            and (
                                (metrics_dict.get("is_decoupler") is True)
                                or (float(metrics_dict.get("sector_rs", 0.0) or 0.0) <= -1.5)
                                or is_multi_session
                                or has_bear_order_flow
                                or has_price_breakdown
                            )
                        )
                        hbcm_meta_mb = (
                            metrics_dict.get("hbcm") if isinstance(metrics_dict, dict) else None
                        )
                        hbcm_allows_pe = True
                        if (
                            isinstance(hbcm_meta_mb, dict)
                            and hbcm_meta_mb.get("total_heavyweights", 0) > 0
                        ):
                            hbcm_allows_pe = (hbcm_meta_mb.get("bearish_count", 0) >= 2) and (
                                hbcm_meta_mb.get("bullish_count", 0) <= 2
                            )
                        prev_close_ref = float(
                            metrics_dict.get("prev_close", 0.0)
                            or getattr(alert, "prev_close", 0.0)
                            or 0.0
                        )
                        day_high_ref = float(
                            metrics_dict.get("day_high", 0.0)
                            or getattr(alert, "day_high", 0.0)
                            or 0.0
                        )
                        u_vwap_ref = float(
                            metrics_dict.get("underlying_vwap", 0.0)
                            or metrics_dict.get("vwap", 0.0)
                            or getattr(alert, "underlying_vwap", 0.0)
                            or 0.0
                        )
                        is_below_vwap = bool(u_vwap_ref > 0 and u_spot_ref < u_vwap_ref * 0.999)
                        is_retreat_from_high = bool(
                            day_high_ref > 0
                            and (day_high_ref - u_spot_ref) / day_high_ref * 100 >= 0.35
                        )
                        is_intraday_liq = bool(
                            getattr(mb, "intraday_verdict", "") == "INTRADAY_LIQUIDATION"
                            or (
                                getattr(mb, "vwap_ratio", 1.0) > 0
                                and getattr(mb, "vwap_ratio", 1.0) <= 0.65
                            )
                        )
                        is_gap_down_or_breakdown = (
                            bool(
                                prev_close_ref > 0
                                and (prev_close_ref - u_spot_ref) / prev_close_ref * 100 >= 0.40
                            )
                            or bool(has_bear_order_flow)
                            or is_below_vwap
                            or is_retreat_from_high
                        )
                        is_index_breakdown = bool(
                            is_index_sym
                            and hbcm_allows_pe
                            and (
                                is_retreat_from_high
                                or is_below_vwap
                                or is_gap_down_or_breakdown
                                or is_intraday_liq
                            )
                        )
                        if not (is_equity_decoupled or is_index_breakdown or is_intraday_liq):
                            flags["market_breadth_valid"] = False
                            return (
                                False,
                                f"Market Breadth Rally Veto: Broad market is in strong rally "
                                f"(Adv: {mb.advances} / Dec: {mb.declines}, A/D ratio: {mb.ad_ratio:.2f}, verdict: {mb.verdict}). "
                                f"Disallow Put / Bearish setups into widespread institutional market buying without constituent breakdown.",
                                flags,
                            )
        except Exception as e_br:
            logger.debug(f"[Scrutiny] Market breadth gate evaluation bypassed: {e_br}")
    flags["market_breadth_valid"] = True
    return True, "", flags


def validate_sector_rrg_alignment_gate(
    *,
    alert: Any,
    metrics_dict: dict[str, Any],
    sym: str,
    clean_sym: str,
    direction: str,
    is_non_equity_desk: bool,
    is_index_sym: bool,
    flags: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """Gate 23: Reject bottom-up equities aligned against severe sector RRG momentum."""
    if not is_non_equity_desk:
        try:
            target_stock = clean_sym if clean_sym else sym
            is_idx_eff = is_index_sym or getattr(alert, "segment", "") == "FNO_INDEX"
            if not is_idx_eff and target_stock:
                from analysis.sector_rotation import get_stock_tailwind

                tw = get_stock_tailwind(target_stock)
                if tw and getattr(tw, "status", "") != "UNAVAILABLE":
                    opt_side = getattr(alert, "option_type", "")
                    is_call_side = is_bullish_direction(direction, opt_side)
                    is_put_side = is_bearish_direction(direction, opt_side)
                    _sec_rs_val = float(metrics_dict.get("sector_rs", 0.0) or 0.0)
                    is_decoupled = bool(
                        metrics_dict.get("is_decoupler") is True
                        or flags.get("decoupler_status") == "VERIFIED_DECOUPLER"
                        or (
                            _sec_rs_val >= 1.5
                            if is_call_side
                            else (_sec_rs_val <= -1.5 if is_put_side else False)
                        )
                    )
                    if (
                        is_call_side
                        and tw.quadrant == "LAGGING"
                        and tw.rs_momentum < 98.0
                        and not is_decoupled
                    ):
                        if (
                            tw.intraday_alignment == "INTRADAY_BEARISH_DIVERGENCE"
                            or tw.intraday_rs <= -1.0
                        ):
                            flags["sector_rrg_valid"] = False
                            return (
                                False,
                                f"Sector RRG Headwind Veto: Parent sector {tw.sector} is in RRG LAGGING quadrant "
                                f"(RS-Ratio: {tw.rs_ratio:.1f}, RS-Momentum: {tw.rs_momentum:.1f}) with intraday bearish divergence. "
                                f"Disallow bottom-up Call/Long setups against institutional sector liquidation.",
                                flags,
                            )
                    elif (
                        is_put_side
                        and tw.quadrant == "LEADING"
                        and tw.rs_momentum > 102.0
                        and not is_decoupled
                    ):
                        if (
                            tw.intraday_alignment == "INTRADAY_BULLISH_DIVERGENCE"
                            or tw.intraday_rs >= 1.0
                        ):
                            flags["sector_rrg_valid"] = False
                            return (
                                False,
                                f"Sector RRG Tailwind Veto: Parent sector {tw.sector} is in RRG LEADING quadrant "
                                f"(RS-Ratio: {tw.rs_ratio:.1f}, RS-Momentum: {tw.rs_momentum:.1f}) with intraday bullish divergence. "
                                f"Disallow bottom-up Put/Short setups against institutional sector accumulation.",
                                flags,
                            )
        except Exception as e_rrg:
            logger.debug(f"[Scrutiny] Sector RRG gate evaluation bypassed: {e_rrg}")
    flags["sector_rrg_valid"] = True
    return True, "", flags
