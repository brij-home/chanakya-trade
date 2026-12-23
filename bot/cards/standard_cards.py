"""
bot/cards/standard_cards.py — F&O, Equity, Precursor, Strike-Clock, Price, and In-Flight Warning card renderers.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")
from bot.cards.alert_data import EquityAlertData, FNOAlertData


def render_fno_alert(
    data: FNOAlertData | dict[str, Any],
    underlying: str = "NIFTY",
    spot: float = 0.0,
    conviction_score: Optional[dict[str, Any]] = None,
    in_market: bool = True,
) -> str:
    """
    Renders a high-density, institutional-grade F&O Gamma Blast / Options Squeeze alert.
    Fits in a single mobile screen (10–12 lines) with zero duplication.
    """
    if isinstance(data, dict):
        d = templates_facade().FNOAlertData.from_dict(
            data,
            underlying=underlying,
            spot=spot,
            conviction_score=conviction_score,
            in_market=in_market,
        )
    else:
        d = data

    env_tag = templates_facade().normalize_env_tag(d.environment, d.in_market)
    is_call = d.option_type == "CE" or "CE" in d.contract
    icon = "🟢" if is_call else "🔴"

    # Clean display contract: "HAL 4800 PE" not "HAL202609294800PE"
    display_contract = templates_facade().format_contract_display(d.contract)
    action_label = d.action_title or f"BUY {display_contract}"
    if action_label.upper() in ("BUY PE", "BUY CE", "BUY_PE", "BUY_CE"):
        action_label = f"BUY {display_contract}"
    else:
        from bot.cards.primitives import dedupe_option_action_and_contract

        action_label = dedupe_option_action_and_contract(action_label, display_contract)
    from engine.alert_view_model import compute_display_cost_be

    be_price = (
        compute_display_cost_be(
            d.premium,
            lot_size=int(d.lot_size or 0),
            exchange="BFO" if "SENSEX" in str(d.underlying or "").upper() else "NFO",
            is_option=True,
            is_bullish=bool(getattr(d, "is_payoff_bullish", True)),
        )
        if d.premium
        else 0.0
    )
    be_str = f" (Cost: ₹{be_price:,.2f})" if be_price else ""

    # Expiry contract & cycle resolution
    exp_badge = d.expiry_badge
    if not exp_badge:
        exp_info = templates_facade().resolve_expiry_cycle(
            contract=d.contract,
            expiry_date=d.expiry_date,
            expiry_type=d.expiry_type,
            dte=d.dte,
            underlying=d.underlying,
        )
        exp_badge = exp_info.get("badge", "")
    exp_line = f"⏳ <b>Expiry:</b> {exp_badge}\n" if exp_badge else ""

    # Conviction line
    conv_badge = ""
    if d.conviction_score and isinstance(d.conviction_score, dict):
        cs_total = d.conviction_score.get("total_score", d.score)
        cs_verdict = d.conviction_score.get("verdict", "HIGH")
        cs_pos = d.conviction_score.get("recommended_position_size", "")
        pos_str = f" · ⚡ {cs_pos} Size" if cs_pos else ""
        conv_badge = f"\n🧠 <b>Conviction:</b> <b>{cs_total}/100</b> ({cs_verdict}){pos_str}"
    else:
        conv_badge = f"\n🧠 <b>Score:</b> <b>{d.score}/100</b>"

    no_chase_str = (
        f" · 🚫 <b>DO NOT CHASE:</b> Above <code>{d.no_chase_limit}</code>"
        if d.no_chase_limit
        else ""
    )
    spot_part = f"Spot: <b>₹{d.spot:,.2f}</b>" if d.spot else ""
    opt_cmp_part = f"Opt CMP: <b>₹{d.premium:,.2f}</b>" if d.premium else ""
    if spot_part and opt_cmp_part:
        price_bar = f" · {spot_part} | {opt_cmp_part}"
    elif spot_part:
        price_bar = f" · {spot_part}"
    elif opt_cmp_part:
        price_bar = f" · {opt_cmp_part}"
    else:
        price_bar = ""
    sig_ref = (
        getattr(d, "signal_ref", None)
        or (d.get("signal_ref") if isinstance(d, dict) else None)
        or templates_facade().build_signal_ref(
            symbol=d.underlying or d.contract, contract=d.contract
        )
    )

    try:
        rr_match = re.search(r"[\d.]+$", str(d.risk_reward))
        rr_num = float(rr_match.group(0)) if rr_match else 2.5
    except Exception:
        rr_num = 2.5
    rr_raw = str(d.risk_reward or "1:3.2").strip()
    rr_clean = re.sub(r"\s*R:?R\s*$", "", rr_raw, flags=re.IGNORECASE).strip()
    rr_display = f"{rr_clean} R:R"
    t1_r_label = "1.8R" if rr_num >= 3.0 else "1.5R"
    t2_r_label = "3.2R" if rr_num >= 3.0 else "2.5R"

    opt_cmp_entry = f" (Opt CMP: ₹{d.premium:,.2f})" if d.premium else ""
    lot_beside_p = f" (Lot: {d.lot_size})" if d.lot_size else ""
    lot_str = f" | <b>Lot:</b> {d.lot_size}" if d.lot_size else ""
    lot_rr_str = lot_str if not lot_beside_p else ""
    lot_num = int(d.lot_size) if (d.lot_size and str(d.lot_size).isdigit()) else 0
    opt_risk_pts = max(0.0, d.premium - d.stop_loss) if (d.premium and d.stop_loss) else 0.0
    risk_inr_str = (
        f" · [Risk: ₹{opt_risk_pts * lot_num:,.0f}/lot]"
        if (opt_risk_pts > 0 and lot_num > 0)
        else ""
    )

    fno_hedge_line = ""
    if (
        d.hedge_plan
        and isinstance(d.hedge_plan, dict)
        and (d.hedge_plan.get("legs") or d.hedge_plan.get("strategy"))
    ):
        fh_strat = (
            str(
                d.hedge_plan.get("strategy_title")
                or d.hedge_plan.get("strategy", "DEFINED_RISK_SPREAD")
            )
            .replace("_", " ")
            .title()
        )
        fh_buy = d.hedge_plan.get("buy_leg") or ""
        fh_sell = d.hedge_plan.get("sell_leg") or ""
        legs_txt = ""
        if fh_buy and fh_sell:
            clean_b = re.sub(r"BUY\s+[A-Z0-9_]+\s+", "Buy ", fh_buy, flags=re.IGNORECASE)
            clean_s = re.sub(r"SELL\s+[A-Z0-9_]+\s+", "Sell ", fh_sell, flags=re.IGNORECASE)
            legs_txt = f" ({clean_b} + {clean_s})"
        elif d.hedge_plan.get("description"):
            legs_txt = f" ({d.hedge_plan['description']})"
        fh_net = float(d.hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        fh_max_l = float(d.hedge_plan.get("max_loss", 0.0) or 0.0)
        cost_txt = (
            f" | <b>Net Debit:</b> ₹{fh_net:,.1f}/sh (Max Loss: ₹{fh_max_l:,.0f})"
            if fh_net > 0
            else ""
        )
        fno_exp_date = d.hedge_plan.get("expiry_date") or exp_info.get("expiry_date", "")
        fno_exp_tag = (
            f" [{fno_exp_date}]" if (fno_exp_date and fno_exp_date not in legs_txt) else ""
        )
        fno_hedge_line = f"\n• <b>🛡️ Hedged Spread (Preferred):</b> <code>{fh_strat}</code>{fno_exp_tag}{legs_txt}{cost_txt} [Hedged Spread · Defined Risk Payoff]"

    flow_badges = []
    if d.obv_divergence and str(d.obv_divergence).upper() not in (
        "NONE",
        "NO_DIVERGENCE",
        "NEUTRAL",
    ):
        flow_badges.append(f"OBV: {str(d.obv_divergence).replace('_', ' ').title()}")
    if d.dmi_triple_verdict and str(d.dmi_triple_verdict).upper() not in (
        "NONE",
        "WEAK_OR_CHOPPY",
        "NEUTRAL",
    ):
        flow_badges.append(f"Triple-DMI: {str(d.dmi_triple_verdict).replace('_', ' ').title()}")
    if d.vsa_signal and str(d.vsa_signal).upper() not in ("NONE", "NEUTRAL"):
        flow_badges.append(f"VSA: {str(d.vsa_signal).replace('_', ' ').title()}")
    if d.avwap_bias and str(d.avwap_bias).upper() not in ("NONE", "NEUTRAL"):
        flow_badges.append(f"AVWAP: {str(d.avwap_bias).replace('_', ' ').title()}")
    flow_line = f"• 📊 <b>Flow:</b> {' · '.join(flow_badges)}\n" if flow_badges else ""

    if d.spot_invalidation_anchor:
        from bot.cards.option_setup import format_disaster_floor_tag

        disaster_str = format_disaster_floor_tag(
            d.premium,
            d.disaster_stop_floor,
            fallback_pct=-32,
            decimals=2,
        )
        sl_line = (
            f"• <b>🛑 Safe SL (Tactical):</b> <code>₹{d.stop_loss:,.2f}</code> <i>(1m close — filters freak wicks)</i>\n"
            f"• <b>🏛️ Structural SL (Spot):</b> <code>₹{d.spot_invalidation_anchor:,.1f} Spot breach</code><i>{disaster_str}</i>{risk_inr_str}\n"
        )
    else:
        sl_line = (
            f"• <b>SL:</b> <code>₹{d.stop_loss:,.2f}</code> ({d.stop_loss_pct}){risk_inr_str}\n"
        )

    from bot.cards.primitives import format_compact_targets_line

    t3_val = (
        f"₹{round(d.target_2 + (d.target_2 - d.target_1), 2):,.2f}"
        if (d.target_1 and d.target_2 and d.target_2 > d.target_1)
        else None
    )
    targets_fno_line = format_compact_targets_line(
        f"₹{d.target_1:,.2f}",
        f"₹{d.target_2:,.2f}" if d.target_2 else None,
        t3_val,
        t1_label=f"T1 ({t1_r_label})",
        t2_label=f"T2 ({t2_r_label})",
        t1_meta=f" ({d.target_1_pct}) — <i>Scale 50% & SL to Cost{be_str}</i>",
        t2_meta=f" ({d.target_2_pct})",
    )
    msg = (
        f"{icon} <b>{env_tag} NEW SETUP · GAMMA BLAST SURGE</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{icon} <b>{display_contract}</b> @ <code>₹{d.premium:,.2f}</code>{lot_beside_p}{price_bar}\n"
        f"{exp_line}"
        f"🎯 <b>Action:</b> <b>{action_label}</b>\n"
        f"• <b>Entry Zone:</b> <code>{d.entry_range}</code>{opt_cmp_entry}\n"
        f"{sl_line}"
        f"{targets_fno_line}\n"
        + f"• <b>R:R:</b> <b>{rr_display}</b>{lot_rr_str}{no_chase_str}{fno_hedge_line}\n"
        + flow_line
        + f"<blockquote expandable>💡 <b>Reason:</b> {d.trigger_reason} · {d.vol_oi:.1f}x Vol/OI (Imbalance: {d.imbalance:.1f}x)\n"
        f"📋 <b>Playbook:</b> <i>{d.profit_rule}</i>"
        f"{conv_badge}\n"
        f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
    )
    if getattr(d, "is_do_not_miss", False):
        from bot.cards.envelope_guard import resolve_card_dnm_allowed

        if resolve_card_dnm_allowed(data, fallback_flag=True):
            msg = f"🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>\n{msg}"
    return msg


def render_equity_alert(data: EquityAlertData | dict[str, Any], in_market: bool = True) -> str:
    """
    Renders an institutional-grade Equity execution readiness / breakout alert.
    Crisp, articulated, decisive with 1-click sizing command.
    """
    if isinstance(data, dict):
        d = templates_facade().EquityAlertData.from_dict(data, in_market=in_market)
    else:
        d = data

    env_tag = templates_facade().normalize_env_tag(d.environment, d.in_market)
    is_bear = str(d.action).upper() in ("SELL", "SHORT") or "SHORT" in str(d.setup_title).upper()
    icon = "🔴" if is_bear else "🟢"
    status_badge = (
        f"{icon} <b>{env_tag} NEW SETUP · READY TO EXECUTE</b>"
        if d.status == "READY"
        else f"🎯 <b>{env_tag} NEW SETUP · STALK ON RETEST</b>"
    )

    t2_str = (
        f"\n• <b>T2 (3.5R):</b> <code>₹{d.target_2:,.2f}</code> (+{d.t2_pct:.1f}%) — <i>Trail 20-EMA</i>"
        if d.target_2
        else ""
    )
    moon_str = (
        f"\n• <b>Moonshot (+6R+):</b> <code>₹{d.target_moonshot:,.2f}</code> — <i>Runner</i>"
        if d.target_moonshot
        else ""
    )

    no_chase_str = (
        f"\n🚫 <b>DO NOT CHASE:</b> Above <code>{d.no_chase_limit}</code>"
        if d.no_chase_limit
        else ""
    )
    cat_str = " · ".join(d.catalysts[:2]) if d.catalysts else "Confirmed Institutional Structure"

    sig_ref = (
        getattr(d, "signal_ref", None)
        or (d.get("signal_ref") if isinstance(d, dict) else None)
        or templates_facade().build_signal_ref(
            symbol=d.symbol, alert_id=getattr(d, "alert_id", "") or ""
        )
    )

    lot_sz = getattr(d, "lot_size", None)
    if not lot_sz:
        try:
            from engine.position_sizer import get_lot_size

            ls = get_lot_size(d.symbol)
            if ls and ls > 1:
                lot_sz = ls
        except Exception:
            lot_sz = None
    lot_beside_p = f" (Lot: {lot_sz})" if lot_sz else ""

    sec_disp = templates_facade().shorten_sector_name(d.sector) or d.sector
    msg = (
        f"{status_badge}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>{d.symbol}</b> ({d.sector_icon} {sec_disp}) · Spot CMP: <b>₹{d.ltp:,.2f}</b>\n"
        f"<i>{d.setup_title}</i>\n"
        f"🎯 <b>Action:</b> <b>{d.action}</b> @ <code>{d.entry_range}</code>{lot_beside_p}\n"
        f"• <b>SL:</b> <code>₹{d.stop_loss:,.2f}</code> (-{d.risk_pct:.1f}%)\n"
        f"• <b>T1 (2R):</b> <code>₹{d.target_1:,.2f}</code> (+{d.t1_pct:.1f}%) — <i>Scale 50% & SL to Breakeven</i>"
        f"{t2_str}{moon_str}\n"
        f"• <b>R:R:</b> <b>1:{d.risk_reward:.1f}</b>{no_chase_str}\n"
        f"<blockquote expandable>📊 <b>Scores:</b> Strategic: <b>{d.strategic_score}/100</b> | Live Tactical: <b>{d.tactical_score}/100</b> · RVOL: <b>{d.rvol:.1f}x</b>\n"
        f"💡 <b>Reason:</b> {cat_str}\n"
        f"⚡ <b>Quick Size:</b> <code>{d.quick_command}</code>\n"
        f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
    )
    if getattr(d, "is_do_not_miss", False):
        from bot.cards.envelope_guard import resolve_card_dnm_allowed

        if resolve_card_dnm_allowed(data, fallback_flag=True):
            msg = f"🌟 <b>DO NOT MISS SETUP · APEX ASYMMETRY</b>\n{msg}"
    return msg


def render_precursor_alert(data: dict[str, Any], in_market: bool = True) -> str:
    """
    Renders a Precursor Radar alert (coiling, volume dry-up, squeeze before ignition).
    Guarantees <12 lines, decisive execution boundaries, and zero conversational filler.
    """
    sym = data.get("symbol", "STOCK")
    seg = data.get("segment", "FNO")
    score = data.get("conviction_score", 80)
    verdict = data.get("verdict", "HIGH_CONVICTION")
    ltp = float(data.get("ltp", 0.0))
    entry_range = data.get("entry_range", f"₹{ltp:,.1f}")
    sl = float(data.get("stop_loss", 0.0))
    t1 = float(data.get("target_1", 0.0))
    t2 = float(data.get("target_2", 0.0))
    from bot.cards.primitives import compute_rr_from_levels, format_compact_targets_line

    rr = data.get("risk_reward") or compute_rr_from_levels(ltp, sl, t1) or "N/A"

    sym_upper = str(sym).upper()
    is_bear = (
        str(data.get("direction", "")).upper() in ("BEARISH", "SHORT", "SELL")
        or "SHORT" in str(data.get("setup_title", "")).upper()
        or bool(re.search(r"\bPE\b|\d+PE$", sym_upper))
    )
    dir_icon = "🔴" if is_bear else "🟢"
    act_verb = "SELL" if is_bear else "BUY"

    raw_factors = data.get("matched_factors", ["Pre-ignition volume dry-up & squeeze coiling"])
    factors_str = " · ".join(raw_factors[:3]) if raw_factors else "Pre-ignition coiling setup"

    when_wait = data.get("when_to_wait", "")
    no_chase_match = re.search(r"₹([\d,]+(?:\.\d+)?)", when_wait)
    no_chase = (
        f"Above <code>₹{no_chase_match.group(1)}</code>"
        if no_chase_match
        else "DO NOT CHASE if gaps > 1.8%"
    )

    env_tag = templates_facade().normalize_env_tag(data.get("environment", "LIVE"), in_market)
    if not in_market:
        header_line = f"🌙 <b>{env_tag} NEW SETUP · POST-MARKET EOD WATCHLIST [{seg}]</b>"
        off_note = (
            "\n\n⏸️ <i>Market is closed. Setup calibrated for tomorrow's opening gameplan.</i>"
        )
    else:
        header_line = f"{dir_icon} <b>{env_tag} NEW SETUP · PRECURSOR RADAR [{seg}]</b>"
        off_note = ""

    is_opt = bool(
        data.get("option_type") in ("CE", "PE")
        or (
            data.get("contract")
            and any(k in str(data.get("contract")).upper() for k in (" CE", " PE", "CE", "PE"))
        )
    )
    cmp_label = "Opt CMP" if is_opt else "Spot CMP"
    sig_ref = (
        data.get("signal_ref")
        or (data.get("metrics") or {}).get("signal_ref")
        or templates_facade().build_signal_ref(
            symbol=sym,
            alert_id=data.get("alert_id", "") or "",
            created_at=data.get("created_at", "") or "",
        )
    )

    lot_sz = data.get("lot_size") or (data.get("actionable_plan") or {}).get("lot_size")
    if not lot_sz and seg == "FNO":
        try:
            from engine.position_sizer import get_lot_size

            ls = get_lot_size(sym)
            if ls and ls > 1:
                lot_sz = ls
        except Exception:
            lot_sz = None
    lot_beside_p = f" (Lot: {lot_sz})" if lot_sz else ""
    lot_str = f" | <b>Lot:</b> {lot_sz}" if (lot_sz and not lot_beside_p) else ""

    msg = (
        f"{header_line}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>{sym} [{seg}]</b> · {cmp_label}: <b>₹{ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
        f"🎯 <b>Action: {act_verb}</b> @ <code>{entry_range}</code>{lot_beside_p}\n"
        f"• <b>SL:</b> <code>₹{sl:,.2f}</code>\n"
        + format_compact_targets_line(
            f"₹{t1:,.2f}",
            f"₹{t2:,.2f}" if t2 else None,
            t1_label="T1 (1.5R)",
            t2_label="T2 (2.5R)",
            t1_meta=" — <i>Scale 50% & SL to Cost</i>",
        )
        + "\n"
        f"• <b>R:R:</b> <b>{rr}</b>{lot_str}\n"
        f"🚫 <b>{no_chase}</b>\n"
        f"<blockquote expandable>💡 <b>Reason:</b> {factors_str}"
        f"{off_note}\n"
        f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
    )
    return msg


def render_primed_strike_clock_alert(data: dict[str, Any] | Any, in_market: bool = True) -> str:
    """
    Renders a Predator Strike Clock Heads-Up alert when an asset enters within ±0.35%
    of its sniper trigger level (STAGE_PRIMED). Gives traders a decisive 30-60s pre-ignition window.
    """
    if hasattr(data, "to_dict"):
        d = data.to_dict()
    elif isinstance(data, dict):
        d = data
    else:
        d = getattr(data, "__dict__", {})

    sym = d.get("symbol", "STOCK")
    seg = d.get("segment") or "EQUITY"
    ltp = float(d.get("ltp") or 0.0)
    trigger = float(d.get("trigger_level") or d.get("entry_price") or 0.0)
    sl = float(d.get("stop_loss") or 0.0)
    t1 = float(d.get("target_level") or d.get("target_1") or 0.0)
    t2 = float(d.get("target_2") or 0.0)
    direction = str(d.get("direction", "BULLISH")).upper()
    is_bear = direction in ("BEARISH", "SHORT", "SELL")
    dir_icon = "🔴" if is_bear else "🟢"
    dir_str = "BREAKDOWN" if is_bear else "BREAKOUT"
    conf = d.get("confidence", 85)

    dist_pct = (abs(ltp - trigger) / trigger * 100.0) if trigger > 0 else 0.0
    raw_plan = d.get("actionable_plan")
    plan = raw_plan if isinstance(raw_plan, dict) else {}
    opt_plan = plan.get("option_plan") if isinstance(plan.get("option_plan"), dict) else {}
    from bot.cards.primitives import compute_rr_from_levels

    rr = plan.get("risk_reward") or compute_rr_from_levels(trigger, sl, t1) or "N/A"

    env_tag = templates_facade().normalize_env_tag(d.get("environment", "LIVE"), in_market)
    header = f"🎯 <b>{env_tag} ADVANCE CALL · PREDATOR STRIKE CLOCK (T-60s) [{seg}]</b>"

    lines = [
        header,
        "━━━━━━━━━━━━━━━━━━━━",
        f"{dir_icon} <b>{sym}</b> · Spot: <b>₹{ltp:,.2f}</b> (<b>{dist_pct:.2f}%</b> to Trigger) · 🧠 <b>{conf}%</b>",
        f"⚡ <b>PRE-STAGE BRACKET [{dir_str}]:</b>",
        f"  • <b>Trigger:</b> <code>₹{trigger:,.2f}</code>",
        f"  • <b>Stop-Loss:</b> <code>₹{sl:,.2f}</code>",
        f"  • <b>Target 1:</b> <code>₹{t1:,.2f}</code> (+2R · Scale 50% & SL to BE)",
    ]
    if t2 > 0:
        lines.append(f"  • <b>Target 2:</b> <code>₹{t2:,.2f}</code> (+4R Runner)")
    lines.append(f"  • <b>R:R:</b> <b>{rr}</b>")

    vehicle_lines: list[str] = []
    spread = plan.get("hedged_spread") or plan.get("hedge_plan")
    if spread and isinstance(spread, dict):
        sp_strat = spread.get("strategy", "DEFINED-RISK SPREAD")
        buy_l = spread.get("buy_leg", {})
        sell_l = spread.get("sell_leg", {})
        debit = spread.get("net_debit_per_share") or spread.get("net_debit")
        max_p = spread.get("max_profit_per_share") or spread.get("max_profit")
        vehicle_lines.append(f"🛡️ <b>Spread Vehicle:</b> <code>{sp_strat}</code>")
        if buy_l and sell_l:
            vehicle_lines.append(f"   Buy: {buy_l.get('symbol')} | Sell: {sell_l.get('symbol')}")
        if debit:
            debit_txt = f"₹{float(debit):,.1f}" if isinstance(debit, (int, float)) else str(debit)
            max_p_txt = (
                f"₹{float(max_p):,.1f}"
                if isinstance(max_p, (int, float))
                else str(max_p)
                if max_p
                else ""
            )
            p_str = f" | Max Profit: {max_p_txt}" if max_p_txt else ""
            vehicle_lines.append(f"   Net Debit: {debit_txt}{p_str}")
    elif opt_plan:
        cs = opt_plan.get("contract_symbol")
        ep = opt_plan.get("entry_premium")
        sp = opt_plan.get("sl_premium")
        lot = opt_plan.get("lot_size")
        lot_txt = f" (Lot: {lot})" if lot else ""
        vehicle_lines.append(f"🎫 <b>Option Vehicle{lot_txt}:</b> <code>{cs}</code>")
        if ep and sp:
            vehicle_lines.append(f"   Est. Prem: ₹{ep:,.1f} | SL Prem: ₹{sp:,.1f}")

    no_chase = d.get("no_chase_boundary") or plan.get("no_chase_boundary")
    if no_chase:
        nc_val = f"₹{float(no_chase):,.2f}" if isinstance(no_chase, (int, float)) else str(no_chase)
        lines.append(f"🚫 <b>No-Chase Boundary:</b> <code>{nc_val}</code>")

    if vehicle_lines:
        lines.append(templates_facade().wrap_expandable_blockquote(vehicle_lines))

    lines.append(
        "🎯 <b>PREDATOR ACTION:</b> Ticket pre-drafted. Stand by to fire upon trigger breach!"
    )
    return "\n".join(lines)


def render_price_alert(
    symbol: str,
    condition_desc: str,
    ltp: Optional[float] = None,
    environment: str = "LIVE",
    in_market: bool = True,
) -> str:
    """Renders a simple user-configured price or technical indicator alert."""
    env_tag = templates_facade().normalize_env_tag(environment, in_market)
    ltp_str = f" · LTP: <b>₹{ltp:,.2f}</b>" if ltp is not None else ""
    return (
        f"🟢 <b>{env_tag} UPDATE · PRICE ALERT TRIGGERED</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🔔 <b>{symbol}</b>: {condition_desc}{ltp_str}"
    )


def render_in_flight_warning_alert(alert: Any, in_market: bool = True) -> str:
    """
    Renders a high-priority In-Flight Warning / Theta Decay alert for Telegram.
    Provides proactive risk coaching (scratch at breakeven or tighten stop)
    before an active position turns into a maximum loss.
    """
    diag = (
        getattr(alert, "in_flight_warning_reason", "")
        or getattr(alert, "stagnation_bailout_reason", "")
        or getattr(alert, "summary", "")
    )
    diag_upper = str(diag).upper()
    stage_upper = str(getattr(alert, "stage", "")).upper()
    if (
        stage_upper == "THETA_STAGNATION_SCRATCH"
        or "SCRATCH" in diag_upper
        or getattr(alert, "theta_scratch_recommended", False)
    ):
        m_type = "THETA_STAGNATION_SCRATCH"
    elif "VWAP" in diag_upper:
        m_type = "VWAP_BAND_BREAKDOWN"
    elif "CLIFF" in diag_upper or ("0DTE" in diag_upper and "AFTERNOON" in diag_upper):
        m_type = "0DTE_AFTERNOON_THETA_CLIFF"
    elif "0DTE" in diag_upper:
        m_type = "0DTE_INTRADAY_DECAY"
    elif "THETA" in diag_upper:
        m_type = "THETA_STAGNATION"
    else:
        m_type = "IN_FLIGHT_WARNING"
    data = templates_facade().MilestoneAlertData.from_alert(alert, m_type, in_market=in_market)
    return templates_facade().render_milestone_alert(data, in_market=in_market)
