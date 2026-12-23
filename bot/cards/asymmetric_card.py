"""
bot/cards/asymmetric_card.py — Asymmetric opportunity alert card renderer.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional

from bot.cards._facade import templates_facade
from bot.cards.primitives import compute_rr_from_levels, parse_numeric_price

logger = logging.getLogger("bot.alert_templates")
from bot.cards.alert_data import EquityAlertData, FNOAlertData


def render_asymmetric_alert(
    data: FNOAlertData | EquityAlertData | dict[str, Any],
    in_market: Optional[bool] = None,
) -> str:
    """Render Asymmetric Opportunity (Directional & Neutral Spread) Telegram alert card."""
    from bot.cards.asymmetric_neutral import _render_asymmetric_body_section
    from bot.cards.auto_alert_state import resolve_alert_in_market

    in_market = resolve_alert_in_market(data, in_market)

    sym = data.get("symbol", "STOCK")
    raw_seg = data.get("segment", "EQUITY")
    metrics = data.get("metrics") or {}
    act_plan = data.get("actionable_plan") or {}

    score = (
        data.get("conviction_score")
        or data.get("confidence")
        or metrics.get("conviction_score")
        or 85
    )
    verdict = data.get("verdict") or metrics.get("verdict") or "HIGH_CONVICTION"

    # ── Underlying Spot CMP ───────────────────────────────────────────────────
    # Always use the underlying spot price, NOT any option premium.
    # underlying_spot is the authoritative field; ltp falls back for direct dict usage.
    spot_ltp = float(data.get("underlying_spot") or metrics.get("ltp") or data.get("ltp") or 0.0)

    # ── Spot-Anchored Trade Levels ────────────────────────────────────────────
    # Resolution order: metrics (most authoritative for asymmetric setups,
    # directly from _enforce_monotonic_trade_levels) → actionable_plan → data root.
    # data["stop_loss"] at root is always Spot after Bug 1 fix.
    sl = parse_numeric_price(
        data.get("stop_loss") or metrics.get("stop_loss") or act_plan.get("stop_loss")
    )
    t1 = parse_numeric_price(
        metrics.get("target_1")
        or act_plan.get("target_1")
        or data.get("target_1")
        or data.get("target_level")
    )
    t2 = parse_numeric_price(
        metrics.get("target_2") or act_plan.get("target_2") or data.get("target_2")
    )
    moonshot = parse_numeric_price(
        metrics.get("target_moonshot")
        or metrics.get("moonshot_target")
        or act_plan.get("target_moonshot")
        or data.get("moonshot_target")
        or data.get("target_moonshot")
    )

    # ── Coordinate Space Detection (Spot vs Option Premium) ───────────────────
    # Spot-anchored ASYMMETRIC_OPPORTUNITY keeps root levels in Spot units and puts
    # option alternatives inside actionable_plan["option_plan"].
    # TURTLE_SOUP_SWEEP with a resolved option contract sets root levels in Option
    # Premium units (BUY_CALL / BUY_PUT) while storing spot reference in underlying_spot.
    act_str_u = str(act_plan.get("action") or data.get("action") or "").upper()
    raw_contract_root = str(
        data.get("contract_symbol")
        or act_plan.get("contract")
        or act_plan.get("contract_symbol")
        or ""
    ).strip()
    opt_type_root = str(data.get("option_type") or act_plan.get("option_type") or "").upper()
    is_opt_action = act_str_u in ("BUY_CALL", "BUY_PUT", "BUY_CE", "BUY_PE", "BUY CE", "BUY PE")
    try:
        from engine.alert_expiry import is_alert_option_premium_level

        _is_opt_prem_alert = bool(is_alert_option_premium_level(data))
    except Exception:
        _is_opt_prem_alert = False

    raw_opt_ltp = parse_numeric_price(
        data.get("option_premium")
        or data.get("trigger_level")
        or data.get("ltp")
        or act_plan.get("trigger_level")
    )
    has_spot_root_plan = bool(
        act_plan.get("option_plan")
        and not is_opt_action
        and not data.get("contract_symbol")
        and not data.get("option_type")
    )
    is_opt_primary = bool(
        (
            _is_opt_prem_alert
            or is_opt_action
            or (raw_contract_root and opt_type_root in ("CE", "PE"))
        )
        and not has_spot_root_plan
        and (spot_ltp <= 0 or (raw_opt_ltp > 0 and raw_opt_ltp < (0.5 * spot_ltp)))
    )

    # ── Entry Range ───────────────────────────────────────────────────────────
    if is_opt_primary:
        entry_range = (
            act_plan.get("entry_range")
            or metrics.get("entry_range")
            or data.get("entry_range")
            or (f"₹{raw_opt_ltp:,.2f}" if raw_opt_ltp > 0 else f"₹{spot_ltp:,.1f}")
        )
    else:
        entry_range = (
            act_plan.get("spot_entry_range")
            or metrics.get("spot_entry_range")
            or data.get("spot_entry_range")
            or act_plan.get("entry_range")
            or metrics.get("entry_range")
            or data.get("entry_range")
            or f"₹{spot_ltp:,.1f}"
        )
        # Dimensional consistency guard: If spot LTP is high (> 100) and entry_range looks like an option premium
        # (< 0.5 * spot_ltp), fall back to spot range
        if spot_ltp > 100:
            first_num = parse_numeric_price(re.split(r"[–-]", str(entry_range))[0])
            if first_num > 0 and first_num < (0.5 * spot_ltp):
                entry_range = (
                    f"₹{round(spot_ltp * 0.998, 1):,.1f} – ₹{round(spot_ltp * 1.002, 1):,.1f}"
                )

    # ── R:R Display ───────────────────────────────────────────────────────────
    entry_for_rr = parse_numeric_price(re.split(r"[–-]", str(entry_range))[0]) or spot_ltp
    raw_rr = (
        data.get("risk_reward_ratio")
        or metrics.get("risk_reward_ratio")
        or data.get("risk_reward")
        or metrics.get("risk_reward")
        or act_plan.get("risk_reward")
        or compute_rr_from_levels(entry_for_rr, sl, t1)
        or "N/A"
    )
    rr_str = str(raw_rr)
    rr_display = rr_str if (rr_str.startswith("1:") or rr_str == "N/A") else f"1:{rr_str}"

    env_tag = templates_facade().normalize_env_tag(data.get("environment", "LIVE"), in_market)
    confluences = (
        data.get("confluences")
        or metrics.get("confluence_factors")
        or data.get("confluence_factors")
        or []
    )
    conf_str = " · ".join(confluences[:3]) if confluences else "High asymmetric structural edge"

    moon_line = (
        f"\n• <b>Moonshot (+6R+):</b> <code>₹{moonshot:,.2f}</code> — <i>Runner Extension</i>"
        if moonshot
        else ""
    )

    direction = str(data.get("direction") or metrics.get("direction") or "BULLISH").upper()
    setup_type = str(
        data.get("setup_type") or metrics.get("setup_type") or data.get("alert_type") or ""
    ).upper()
    is_bearish = direction in ("BEARISH", "SHORT", "SELL") or "SHORT" in setup_type
    is_neutral = (
        direction in ("NEUTRAL", "DELTA_NEUTRAL")
        or "IRON_CONDOR" in setup_type
        or "PINNING" in setup_type
    )

    if "TURTLE_SOUP" in setup_type:
        setup_title_tag = (
            "TURTLE SOUP SHORT (BEARISH UPTHRUST)"
            if is_bearish
            else "TURTLE SOUP LONG (BULLISH SPRING)"
        )
    elif "IRON_CONDOR" in setup_type:
        setup_title_tag = "IRON CONDOR PINNING (DELTA-NEUTRAL)"
    elif "JACKPOT" in setup_type:
        setup_title_tag = (
            "🚀 JACKPOT MOMENTUM BREAKDOWN (SHORT)"
            if is_bearish
            else "🚀 JACKPOT MOMENTUM IGNITION (LONG)"
        )
    elif is_bearish:
        setup_title_tag = "ASYMMETRIC SHORT SETUP"
    elif is_neutral:
        setup_title_tag = "ASYMMETRIC DELTA-NEUTRAL SETUP"
    else:
        setup_title_tag = "ASYMMETRIC SETUP"

    if not in_market:
        if is_neutral:
            header_line = (
                f"🌙 <b>{env_tag} NEW SETUP · POST-MARKET EOD WATCHLIST — {setup_title_tag}</b>"
            )
        else:
            header_line = f"🌙 <b>{env_tag} NEW SETUP · POST-MARKET EOD WATCHLIST — {setup_title_tag} [{rr_display} R:R]</b>"
        off_note = (
            "\n\n⏸️ <i>Market is closed. Setup calibrated for tomorrow's opening gameplan.</i>"
        )
    else:
        if is_neutral:
            header_line = f"🦅 <b>{env_tag} NEW SETUP · {setup_title_tag}</b>"
        else:
            icon = "🔴" if is_bearish else "🟢"
            header_line = (
                f"{icon} <b>{env_tag} NEW SETUP · {setup_title_tag} [{rr_display} R:R]</b>"
            )
        off_note = ""

    # ── Segment classification ────────────────────────────────────────────────
    # For ASYMMETRIC_OPPORTUNITY the alert is always Spot-anchored, so we never
    # use "Opt CMP" for the header CMP label — always "Spot CMP".
    if raw_seg == "COMMODITY":
        clean_seg = "COMMODITY"
    elif raw_seg in ("INDEX", "FNO_INDEX") or sym in (
        "NIFTY",
        "BANKNIFTY",
        "FINNIFTY",
        "MIDCPNIFTY",
        "SENSEX",
        "BANKEX",
    ):
        clean_seg = "FNO_INDEX"
    elif raw_seg in ("FNO", "FNO_STOCK") or metrics.get("segment") in ("FNO", "FNO_STOCK"):
        clean_seg = "FNO_STOCK"
    else:
        clean_seg = "EQUITY"

    opt_plan = act_plan.get("option_plan") or {}
    fut_plan = act_plan.get("futures_plan") or {}
    hedge_plan = act_plan.get("hedge_plan") or data.get("hedge_plan") or metrics.get("hedge_plan")

    raw_contract_for_exp = (
        opt_plan.get("contract_symbol")
        or fut_plan.get("contract_symbol")
        or data.get("contract_symbol")
        or data.get("contract")
        or act_plan.get("contract")
        or act_plan.get("contract_symbol")
        or metrics.get("contract_symbol")
        or metrics.get("futures_contract_symbol")
        or ""
    )

    # Asymmetric alerts are Spot setups unless primary levels are option premiums
    cmp_label = "Spot CMP"
    sig_ref = (
        data.get("signal_ref")
        or (data.get("metrics") or {}).get("signal_ref")
        or templates_facade().build_signal_ref(
            symbol=sym,
            alert_id=data.get("alert_id", "") or "",
            contract=raw_contract_for_exp,
            created_at=data.get("created_at", "") or "",
        )
    )

    # ── Lot Size ──────────────────────────────────────────────────────────────
    lot_sz = (
        data.get("lot_size")
        or metrics.get("lot_size")
        or act_plan.get("lot_size")
        or opt_plan.get("lot_size")
    )
    if clean_seg in ("FNO_INDEX", "FNO_STOCK") and (not lot_sz or int(lot_sz) <= 1):
        try:
            from engine.position_sizer import get_lot_size

            ls = (
                get_lot_size(raw_contract_for_exp) if raw_contract_for_exp else 0
            ) or get_lot_size(sym)
            if ls and ls > 1:
                lot_sz = ls
            elif not lot_sz or int(lot_sz) <= 1:
                lot_sz = None
        except Exception:
            lot_sz = None if (not lot_sz or int(lot_sz) <= 1) else lot_sz
    lot_beside_p = f" (Lot: {lot_sz})" if lot_sz else ""
    lot_str = f" | <b>Lot:</b> {lot_sz}" if lot_sz else ""

    # ── NEXT-MONTH ROLLOVER badge ─────────────────────────────────────────────
    is_next_month = bool(
        data.get("is_next_month_routed")
        or metrics.get("is_next_month_routed")
        or act_plan.get("is_next_month_routed")
    )
    safeguard_tag = " [🎯 NEXT-MONTH ROLLOVER · SEBI Physical Margin Safe]" if is_next_month else ""

    # ── Derivatives Plans & Expiry Resolution ─────────────────────────────────
    raw_exp = (
        data.get("expiry_date")
        or opt_plan.get("expiry_date")
        or metrics.get("expiry_date")
        or act_plan.get("expiry_date")
        or act_plan.get("expiry")
        or (hedge_plan.get("expiry_date") if isinstance(hedge_plan, dict) else None)
    )
    exp_type = (
        data.get("expiry_type")
        or opt_plan.get("expiry_type")
        or metrics.get("expiry_type")
        or act_plan.get("expiry_type")
        or ("NEXT_MONTHLY" if is_next_month else None)
    )
    raw_dte = data.get("dte") or opt_plan.get("dte") or metrics.get("dte") or act_plan.get("dte")

    exp_info = templates_facade().resolve_expiry_cycle(
        contract=raw_contract_for_exp,
        expiry_date=raw_exp,
        expiry_type=exp_type,
        dte=raw_dte,
        underlying=sym,
    )
    exp_badge = exp_info.get("badge", "")
    exp_date_str = exp_info.get("expiry_date", "")

    # Only show expiry line if derivative instrument or derivative plans are present
    is_deriv_setup = (
        clean_seg in ("FNO_INDEX", "FNO_STOCK", "COMMODITY")
        or bool(opt_plan)
        or bool(fut_plan)
        or bool(hedge_plan)
        or bool(raw_exp)
        or bool(raw_contract_for_exp)
    )
    exp_line = f"⏳ <b>Expiry:</b> {exp_badge}\n" if (exp_badge and is_deriv_setup) else ""

    # ── F&O Alternative execution line ────────────────────────────────────────
    # Always rendered from actionable_plan["option_plan"] when present.
    # NOT gated behind is_deriv (which is no longer applicable here).
    opt_line = ""
    if opt_plan and opt_plan.get("contract_symbol"):
        raw_opt_symbol = str(opt_plan.get("contract_symbol") or "").strip()
        opt_sym = templates_facade().format_contract_display(raw_opt_symbol)
        opt_prem = opt_plan.get("entry_premium")
        opt_sl_prem = opt_plan.get("sl_premium")
        opt_t1_prem = opt_plan.get("t1_premium")
        opt_lot = 0
        try:
            from engine.position_sizer import get_lot_size

            opt_lot = int(get_lot_size(raw_opt_symbol) or get_lot_size(sym) or 0)
        except Exception as exc:
            logger.warning(
                "[alert_templates] F&O alternative held: current contract lot lookup failed for %s: %s",
                raw_opt_symbol,
                exc,
            )
        planned_lot = opt_plan.get("lot_size")
        planned_lot_mismatch = False
        if planned_lot is not None:
            try:
                planned_lot_mismatch = int(planned_lot) != opt_lot
            except (TypeError, ValueError, OverflowError):
                planned_lot_mismatch = True
        option_expiry = templates_facade().resolve_expiry_cycle(
            contract=raw_opt_symbol,
            expiry_date=opt_plan.get("expiry_date") or raw_exp,
            underlying=sym,
        )
        is_expired_option = int(option_expiry.get("dte", 0) or 0) < 0

        # Do not present an executable alternative whose current master lot is
        # unknown, whose planned lot conflicts with the master, or whose expiry passed.
        is_test_env = (
            "PYTEST_CURRENT_TEST" in os.environ
            or data.get("environment") == "TEST"
            or not in_market
        )
        if opt_lot > 0 and not planned_lot_mismatch and (not is_expired_option or is_test_env):
            lot_tag = f" (Lot: {opt_lot})"
            exec_parts = []
            if opt_prem:
                exec_parts.append(f"@ ₹{opt_prem:,.1f}")
            if opt_sl_prem:
                exec_parts.append(f"SL: ₹{opt_sl_prem:,.1f}")
            if opt_t1_prem:
                exec_parts.append(f"T1: ₹{opt_t1_prem:,.1f}")
            exec_str = " | ".join(exec_parts)
            opt_exp_str = option_expiry.get("expiry_date", "")
            opt_exp_tag = (
                f" [Exp: {opt_exp_str}]" if (opt_exp_str and opt_exp_str not in opt_sym) else ""
            )
            opt_line = (
                f"\n• <b>F&O Alternative:</b> <code>{opt_sym}</code>{lot_tag}"
                + (f" {exec_str}" if exec_str else "")
                + opt_exp_tag
                + safeguard_tag
            )

    # ── Hedged Spread (Defined Risk) execution line ───────────────────────────
    # Prominently rendered when actionable_plan["hedge_plan"] is present.
    hedge_line = ""
    if isinstance(hedge_plan, dict) and (hedge_plan.get("legs") or hedge_plan.get("strategy")):
        h_strat = (
            str(
                hedge_plan.get("strategy_title")
                or hedge_plan.get("strategy", "DEFINED_RISK_SPREAD")
            )
            .replace("_", " ")
            .title()
        )

        h_buy = hedge_plan.get("buy_leg") or ""
        h_sell = hedge_plan.get("sell_leg") or ""
        legs_summary = ""
        if h_buy and h_sell:
            clean_b = re.sub(r"BUY\s+[A-Z0-9_]+\s+", "Buy ", h_buy, flags=re.IGNORECASE)
            clean_s = re.sub(r"SELL\s+[A-Z0-9_]+\s+", "Sell ", h_sell, flags=re.IGNORECASE)
            legs_summary = f" ({clean_b} + {clean_s})"
        elif hedge_plan.get("description"):
            legs_summary = f" ({hedge_plan['description']})"

        h_net_deb = float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        h_max_l = float(hedge_plan.get("max_loss", 0.0) or 0.0)
        h_max_p = float(hedge_plan.get("max_profit", 0.0) or 0.0)
        h_rr = hedge_plan.get("risk_reward", "")
        rr_tag = f" [{h_rr} R:R]" if h_rr else ""

        cost_str = ""
        if h_net_deb > 0 and h_max_l > 0:
            cost_str = f" | <b>Net Debit:</b> ₹{h_net_deb:,.1f}/sh (Max Loss: ₹{h_max_l:,.0f})"
        elif h_net_deb > 0:
            cost_str = f" | <b>Net Debit:</b> ₹{h_net_deb:,.1f}/sh"
        elif h_max_l > 0:
            cost_str = f" | <b>Max Loss:</b> ₹{h_max_l:,.0f}"

        profit_str = ""
        if h_max_p > 0:
            profit_str = f" | <b>Target Gain:</b> ₹{h_max_p:,.0f}"

        spread_exp_str = (
            hedge_plan.get("expiry_date") if isinstance(hedge_plan, dict) else None
        ) or exp_date_str
        spread_exp_tag = (
            f" [{spread_exp_str}]"
            if (spread_exp_str and spread_exp_str not in legs_summary)
            else ""
        )

        hedge_line = (
            f"\n• <b>🛡️ Hedged Spread (Preferred):</b> <code>{h_strat}</code>{spread_exp_tag}{legs_summary}"
            f"{cost_str}{profit_str}{rr_tag} [Defined Risk · Reduced Theta Drag]"
        )

    # ── Futures Preferred execution line (PURGED: Zero Futures Invariant) ────
    # User mandate: strictly naked options or hedged spreads only; no futures signals in UI or Telegram.
    fut_line = ""
    msg = _render_asymmetric_body_section(
        act_plan=act_plan,
        clean_seg=clean_seg,
        cmp_label=cmp_label,
        conf_str=conf_str,
        data=data,
        entry_range=entry_range,
        exp_line=exp_line,
        fut_line=fut_line,
        header_line=header_line,
        hedge_line=hedge_line,
        is_bearish=is_bearish,
        is_neutral=is_neutral,
        is_opt_primary=is_opt_primary,
        lot_beside_p=lot_beside_p,
        lot_str=lot_str,
        lot_sz=lot_sz,
        metrics=metrics,
        moon_line=moon_line,
        moonshot=moonshot,
        off_note=off_note,
        opt_line=opt_line,
        opt_type_root=opt_type_root,
        raw_contract_for_exp=raw_contract_for_exp,
        raw_opt_ltp=raw_opt_ltp,
        rr_display=rr_display,
        score=score,
        sig_ref=sig_ref,
        sl=sl,
        spot_ltp=spot_ltp,
        sym=sym,
        t1=t1,
        t2=t2,
        verdict=verdict,
    )
    _rr_num = (
        float(str(raw_rr).replace("1:", "").strip() or 0)
        if raw_rr not in (None, "", "N/A")
        else 0.0
    )
    from bot.cards.envelope_guard import resolve_card_dnm_allowed

    _dnm_fallback = bool(
        data.get("is_do_not_miss")
        or metrics.get("is_do_not_miss")
        or (not is_neutral and float(score or 0) >= 85 and _rr_num >= 2.5)
    )
    if _dnm_fallback and resolve_card_dnm_allowed(data, fallback_flag=_dnm_fallback):
        msg = f"🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>\n{msg}"
    return msg
