"""
bot/cards/milestone_card_targets.py — Target, trail ratchet, spread milestones & orchestrator.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")
from bot.cards.milestone_card_state import (
    MilestoneRenderState,
    build_milestone_details,
    build_milestone_free_roll_line,
    build_milestone_orig_plan,
    build_milestone_spread_roll_line,
    build_milestone_strike_roll_line,
)
from bot.cards.milestone_data import MilestoneAlertData


def _render_milestone_targets(state: Any) -> Optional[str]:
    cmp_label = state.cmp_label
    color_icon = state.color_icon
    compute_display_cost_be = state.compute_display_cost_be
    contract_title = state.contract_title
    cs = state.cs
    d = state.d
    decisive_act = state.decisive_act
    details_block = state.details_block
    diag = state.diag
    env_tag = state.env_tag
    footer_line = state.footer_line
    is_crypto = state.is_crypto
    is_fno = state.is_fno
    move_str = state.move_str
    opt_spec_line = state.opt_spec_line
    orig_plan_line = state.orig_plan_line
    r_str = state.r_str
    sign = state.sign
    sub_title = state.sub_title
    title_badge = state.title_badge
    update_prefix = state.update_prefix
    if d.milestone_type == "TARGET_0_5":
        if d.trailing_stop is not None:
            ts_val = d.trailing_stop
        elif d.entry_price:
            is_buyer = not (
                (d.alert_type and "WRITE" in d.alert_type.upper())
                or (str(d.direction).upper() in ("SHORT", "SELL", "BEARISH") and not is_fno)
            )
            from engine.alert_view_model import compute_display_cost_be

            ts_val = (
                compute_display_cost_be(
                    d.entry_price,
                    lot_size=int(getattr(d, "lot_size", 0) or 0),
                    exchange="BFO" if "SENSEX" in str(d.symbol or "").upper() else "NFO",
                    is_option=bool(is_fno),
                    is_bullish=True,
                )
                if is_buyer
                else round(d.entry_price * 0.998, 2)
            )
        else:
            ts_val = d.ltp * 0.998

        t0_5_disp = d.target_0_5 or d.target_level or d.ltp
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t0_5=t0_5_disp,
            t1=d.target_1,
            t2=d.target_2,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        t1_runner_note = f" FOR T1 ({cs}{d.target_1:,.2f})" if getattr(d, "target_1", None) else ""
        runway_str = templates_facade().format_runway_progress_bar(
            "TARGET_0_5",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=t0_5_disp,
            target_1=getattr(d, "target_1", None),
            target_2=getattr(d, "target_2", None),
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
        )

        details_block = build_milestone_details(orig_plan_line)
        return (
            f"🎯 <b>{env_tag} {update_prefix}TARGET 0.5 HIT (SCALE 1)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — DE-RISK SCALE HIT</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>Scale 1:</b> {cs}{t0_5_disp:,.2f}{move_str}\n"
            f"{runway_str}"
            f"🛡️ <b>Trail Stop:</b> <code>{cs}{ts_val:,.2f}</code> (Breakeven Cost Locked — 100% Risk-Free)\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>SCALE 35% PARTIAL PROFIT NOW & HOLD RUNNER{t1_runner_note}</code> <i>(If 1 lot: Breakeven Locked)</i>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "TARGET_1":
        if d.trailing_stop is not None:
            ts_val = d.trailing_stop
        elif d.entry_price:
            is_buyer = not (
                (d.alert_type and "WRITE" in d.alert_type.upper())
                or (str(d.direction).upper() in ("SHORT", "SELL", "BEARISH") and not is_fno)
            )
            from engine.alert_view_model import compute_display_cost_be

            ts_val = (
                compute_display_cost_be(
                    d.entry_price,
                    lot_size=int(getattr(d, "lot_size", 0) or 0),
                    exchange="BFO" if "SENSEX" in str(d.symbol or "").upper() else "NFO",
                    is_option=bool(is_fno),
                    is_bullish=True,
                )
                if is_buyer
                else round(d.entry_price * 0.998, 2)
            )
        else:
            ts_val = d.ltp * 0.998
        lock_pct = f" (+{d.locked_profit_pct:.1f}% Breakeven Lock)" if d.locked_profit_pct else ""

        t1_disp = d.target_1 or d.target_level or d.ltp
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t1=t1_disp,
            t2=d.target_2,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        t2_runner_note = f" (T2: {cs}{d.target_2:,.2f})" if d.target_2 else ""

        spot_trail_note = ""
        tr_spot = getattr(d, "trailing_spot_sl", None) or getattr(
            d, "spot_invalidation_anchor", None
        )
        if tr_spot:
            spot_trail_note = f" | 🏛️ <b>Spot Trail:</b> <code>{tr_spot}</code>"

        is_spread_only_t1 = (
            getattr(d, "preferred_vehicle", "") == "SPREAD_ONLY"
            or getattr(d, "execution_style_mandate", None) == "HEDGED_SPREAD_MANDATORY"
        )
        roll_line = build_milestone_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        free_roll_line = (
            ""
            if is_spread_only_t1
            else build_milestone_free_roll_line(getattr(d, "free_roll_plan", None))
        )
        spread_roll_line = build_milestone_spread_roll_line(getattr(d, "roll_plan", None))
        runway_str = templates_facade().format_runway_progress_bar(
            "TARGET_1",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=getattr(d, "target_0_5", None),
            target_1=t1_disp,
            target_2=getattr(d, "target_2", None),
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
        )
        cheetah_line = (
            "🛡️ <b>SPREAD MANAGEMENT:</b> <code>T1 REACHED · BOOK PARTIAL VERTICAL SPREAD OR TRAIL TOWARD SHORT WING</code>\n"
            if is_spread_only_t1
            else f"🐆 <b>CHEETAH EXECUTION:</b> <code>FREE-ROLL ACTIVE · STOP RATCHETED TO {cs}{ts_val:,.2f} · ZERO DOWNSIDE RISK</code>\n"
        )

        details_block = build_milestone_details(
            roll_line, free_roll_line, spread_roll_line, orig_plan_line
        )
        return (
            f"🎯 <b>{env_tag} {update_prefix}TARGET 1 HIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — TARGET 1 ACHIEVED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>T1:</b> {cs}{t1_disp:,.2f}{move_str}\n"
            f"{runway_str}"
            f"🛡️ <b>Trail Stop:</b> <code>{cs}{ts_val:,.2f}</code>{lock_pct} (100% risk-free){spot_trail_note}\n"
            f"{cheetah_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>BOOK 50% PROFIT NOW & HOLD RUNNER{t2_runner_note}</code> <i>(If 1 lot: Trail SL to Cost)</i>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "TARGET_2":
        t2_disp = d.target_2 or d.target_level or d.ltp
        ts_val = d.trailing_stop or d.target_1 or d.entry_price or (d.ltp * 0.95)
        lock_pct = f" (+{d.locked_profit_pct:.1f}% locked)" if d.locked_profit_pct else ""

        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t1=d.target_1,
            t2=t2_disp,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        t3_runner_note = (
            f" FOR T3 ({cs}{d.target_moonshot:,.2f})"
            if getattr(d, "target_moonshot", None)
            else " FOR FINAL TARGET"
        )
        roll_line = build_milestone_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        runway_str = templates_facade().format_runway_progress_bar(
            "TARGET_2",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=getattr(d, "target_0_5", None),
            target_1=getattr(d, "target_1", None),
            target_2=t2_disp,
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
        )

        details_block = build_milestone_details(roll_line, orig_plan_line)
        return (
            f"🎯 <b>{env_tag} {update_prefix}TARGET 2 HIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — TARGET 2 ACHIEVED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>T2:</b> {cs}{t2_disp:,.2f}{move_str}\n"
            f"{runway_str}"
            f"🛡️ <b>Trail Stop:</b> <code>{cs}{ts_val:,.2f}</code>{lock_pct} (T1 Locked)\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>TRAIL STOP-LOSS TO T1 ({cs}{ts_val:,.2f}) & HOLD RUNNER{t3_runner_note}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "FINAL_TARGET":
        raw_tgt = d.target_2 or d.target_1 or d.target_level or d.ltp
        if is_fno and d.entry_price and d.entry_price > 0 and raw_tgt > d.entry_price * 10:
            tgt_val = d.target_1 or d.target_level or d.ltp
            if tgt_val > d.entry_price * 10:
                tgt_val = d.ltp
        else:
            tgt_val = raw_tgt

        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            t1=d.target_1,
            t2=d.target_2 or (tgt_val if (d.target_1 and tgt_val != d.target_1) else None),
            tgt=tgt_val if not (d.target_1 or d.target_2) else None,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 📈 <b>Move:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        roll_line = build_milestone_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        runway_str = templates_facade().format_runway_progress_bar(
            "FINAL_TARGET",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=d.target_0_5,
            target_1=d.target_1,
            target_2=d.target_2,
            target_moonshot=tgt_val,
            cs=cs,
        )

        details_block = build_milestone_details(roll_line, orig_plan_line)
        if d.should_trail:
            ts_val = d.trailing_stop or d.ltp
            lock_str = (
                f" (+{d.locked_profit_pct:.1f}% locked)"
                if d.locked_profit_pct and d.locked_profit_pct > 0
                else ""
            )
            tgt_cmp_label = (
                "T2"
                if (d.target_2 and abs(tgt_val - d.target_2) < 0.01)
                else (
                    "T1"
                    if (d.target_1 and abs(tgt_val - d.target_1) < 0.01)
                    else ("Final Target" if not d.target_1 else "Target")
                )
            )
            return (
                f"🚀 <b>{env_tag} {update_prefix}RUNNER EXTENSION</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — INSTITUTIONAL RUNAWAY</b>\n"
                f"{opt_spec_line}"
                f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>{tgt_cmp_label}:</b> {cs}{tgt_val:,.2f}{move_str}\n"
                f"{runway_str}"
                f"🛡️ <b>Chandelier Trail SL:</b> <code>{cs}{ts_val:,.2f}</code>{lock_str}\n"
                f"⚡ <b>DECISIVE ACTION:</b> <code>LET RUNNER RIDE (TRAIL SL)</code>"
                f"{details_block}"
                f"{footer_line}"
            )
        return (
            f"🏁 <b>{env_tag} {update_prefix}FINAL TARGET ACHIEVED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} ({d.alert_type}) — FINAL TARGET REACHED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} | <b>Final Target:</b> {cs}{tgt_val:,.2f}{move_str}\n"
            f"{runway_str}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>CLOSE ALL POSITIONS (BOOK FULL PROFIT)</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "TRAIL_RATCHET":
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )

        is_buyer_payoff = getattr(
            d,
            "is_payoff_bullish",
            not (
                (d.alert_type and "WRITE" in d.alert_type.upper())
                or (str(d.direction).upper() in ("SHORT", "SELL", "BEARISH") and not is_fno)
            ),
        )
        unit_str = "" if is_crypto else (" pts" if is_fno else "/sh")

        lock_str = ""
        _trail_runway_status = "Profit Protected 🛡️"
        if d.locked_profit_pts and d.locked_profit_pts > 0:
            lock_pts = f"+{cs}{d.locked_profit_pts:,.2f}{unit_str}"
            lock_pct = f" (+{d.locked_profit_pct:.1f}% locked)" if d.locked_profit_pct else ""
            lock_str = f"🔒 <b>Guaranteed Profit:</b> {lock_pts}{lock_pct}\n"
        elif d.trailing_stop and d.entry_price and d.entry_price > 0:
            is_past_entry = (
                d.trailing_stop > d.entry_price
                if is_buyer_payoff
                else d.trailing_stop < d.entry_price
            )
            is_at_entry = abs(d.trailing_stop - d.entry_price) <= 0.05

            if is_past_entry and not is_at_entry:
                pts_locked = (
                    d.trailing_stop - d.entry_price
                    if is_buyer_payoff
                    else d.entry_price - d.trailing_stop
                )
                pct_locked = (pts_locked / d.entry_price) * 100.0
                lock_str = f"🔒 <b>Guaranteed Profit:</b> +{cs}{pts_locked:,.2f}{unit_str} (+{pct_locked:.1f}% locked)\n"
            elif is_at_entry:
                _trail_runway_status = "Breakeven Locked 🛡️"
                lock_str = f"🛡️ <b>Breakeven Locked:</b> <code>{cs}{d.trailing_stop:,.2f}</code> (100% Risk-Free)\n"
            else:
                # Trailing stop is tightened, but still on the loss side of entry -> Downside risk is compressed!
                _trail_runway_status = "Risk Compressed (SL Tightened) 🛡️"
                risk_rem_pts = (
                    d.entry_price - d.trailing_stop
                    if is_buyer_payoff
                    else d.trailing_stop - d.entry_price
                )
                risk_rem_pct = (risk_rem_pts / d.entry_price) * 100.0
                lock_str = f"🛡️ <b>Downside Risk Capped:</b> {cs}{risk_rem_pts:,.2f}{unit_str} (-{risk_rem_pct:.1f}% max remaining risk)\n"

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = (
                f" · 📈 <b>Move:</b> {sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})"
            )

        # Dynamic Risk Compression Detection
        title_badge = "TRAILING STOP RATCHET"
        sub_title = f"{color_icon} {contract_title} Trailing Stop Ratcheted Higher!"
        if d.rationale and "BREAKEVEN" in d.rationale.upper():
            title_badge = "BREAKEVEN LOCKED (100% RISK-FREE)"
            sub_title = f"{color_icon} {contract_title} Breakeven Locked — Free Trade!"
        elif d.rationale and (
            "DE-RISK" in d.rationale.upper()
            or "COMPRESS" in d.rationale.upper()
            or "SWEEP" in d.rationale.upper()
        ):
            title_badge = "RISK COMPRESSED (SL TIGHTENED)"
            sub_title = f"{color_icon} {contract_title} Downside Risk Compressed!"

        diag_line = f"💡 <b>Rationale:</b> {d.rationale}\n" if d.rationale else ""
        roll_line = build_milestone_strike_roll_line(getattr(d, "strike_roll_recommendation", None))
        runway_str = templates_facade().format_runway_progress_bar(
            "TRAIL_RATCHET",
            ltp=d.ltp,
            entry_price=d.entry_price,
            target_0_5=getattr(d, "target_0_5", None),
            target_1=getattr(d, "target_1", None),
            target_2=getattr(d, "target_2", None),
            target_moonshot=getattr(d, "target_moonshot", None),
            cs=cs,
            trail_status=_trail_runway_status,
        )

        spot_tr_note = (
            f" | 🏛️ <b>Spot Trail:</b> <code>{d.trailing_spot_sl}</code>"
            if d.trailing_spot_sl
            else ""
        )

        details_block = build_milestone_details(diag_line, roll_line, orig_plan_line)
        return (
            f"📈 <b>{env_tag} {update_prefix}{title_badge}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🛡️ <b>{sub_title}</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f} · <b>New SL:</b> <code>{cs}{d.trailing_stop or 0:,.2f}</code>{spot_tr_note}{move_str}\n"
            f"{runway_str}"
            f"{lock_str}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>UPDATE SL ORDER TO {cs}{d.trailing_stop or 0:,.2f}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type in ("SPREAD_FREE_ROLL", "FREE_ROLL_UNLOCKED"):
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📈 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = templates_facade().humanize_decisive_action(
            d.decisive_action or "SCALE 50% LONG LEG (RUNNER IS 100% RISK-FREE)"
        )
        diag = (
            d.rationale
            or "Net spread value expanded by >= 45%. Trimming 50% long leg covers 100% initial debit."
        )

        spread_val = getattr(d, "spread_net_value", None) or d.ltp
        details_block = build_milestone_details(f"💡 <b>Milestone:</b> {diag}", orig_plan_line)
        return (
            f"🛡️ <b>{env_tag} {update_prefix}SPREAD FREE-ROLL UNLOCKED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} — 100% RISK-FREE SPREAD</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>Spread Net Value:</b> {cs}{spread_val:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type in ("SPREAD_PROFIT_70", "SPREAD_PROFIT_TARGET"):
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📈 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = templates_facade().humanize_decisive_action(
            d.decisive_action or "CLOSE BOTH LEGS AT MARKET (LOCK 70% GAIN)"
        )
        diag = (
            d.rationale
            or "70% of maximum spread potential captured; avoid holding for residual 30% tail risk."
        )

        spread_val = getattr(d, "spread_net_value", None) or d.ltp
        details_block = build_milestone_details(f"💡 <b>Diagnosis:</b> {diag}", orig_plan_line)
        return (
            f"🎯 <b>{env_tag} {update_prefix}SPREAD 70% PROFIT TARGET CAPTURED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} — DEFINED-RISK SPREAD TARGET</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>Spread Net Value:</b> {cs}{spread_val:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "SPREAD_SHORT_STRIKE_TOUCH":
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📈 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = templates_facade().humanize_decisive_action(
            d.decisive_action or "CLOSE SPREAD OR ROLL SHORT LEG HIGHER"
        )
        diag = (
            d.rationale
            or f"Spot reached short strike wall ({cs}{d.target_level or 0:,.0f}). Spread delta flattened to ~0."
        )

        spread_val = getattr(d, "spread_net_value", None)
        spot_val = getattr(d, "underlying_spot", None)
        if spot_val and spot_val > 0:
            val_info = f"💰 <b>Spot:</b> {cs}{spot_val:,.1f}"
            if spread_val is not None:
                val_info += f" · <b>Spread Net Value:</b> {cs}{spread_val:,.2f}"
            val_info += f"{move_str}\n"
        else:
            spread_val_final = spread_val if spread_val is not None else d.ltp
            val_info = f"💰 <b>Spread Net Value:</b> {cs}{spread_val_final:,.2f}{move_str}\n"

        details_block = build_milestone_details(f"💡 <b>Diagnosis:</b> {diag}", orig_plan_line)
        return (
            f"⚠️ <b>{env_tag} {update_prefix}SPREAD SHORT STRIKE PIN WALL</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} — PIN WALL REACHED</b>\n"
            f"{opt_spec_line}"
            f"{val_info}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "SPREAD_STOP_LOSS":
        spread_debit = getattr(d, "spread_entry_debit", None)
        if not spread_debit and isinstance(d.hedge_plan, dict):
            spread_debit = d.hedge_plan.get("net_debit_per_share") or d.hedge_plan.get("net_debit")
        if not spread_debit:
            m_ent = re.search(r"\(Entry:\s*₹?([\d,]+(?:\.\d+)?)\)", d.rationale or "")
            if m_ent:
                try:
                    spread_debit = float(m_ent.group(1).replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
            spread_net_debit=spread_debit,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            move_str = f" · 📉 <b>Spread P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%)</b>"

        decisive_act = templates_facade().humanize_decisive_action(
            d.decisive_action or "SCRATCH / EXIT SPREAD AT MARKET"
        )
        diag = d.rationale or "50% net debit capital eroded; underlying thesis invalidated."

        spread_val = getattr(d, "spread_net_value", None) or d.ltp
        details_block = build_milestone_details(f"🛑 <b>Diagnosis:</b> {diag}", orig_plan_line)
        return (
            f"🛑 <b>{env_tag} {update_prefix}SPREAD RISK MITIGATION EXIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} — 50% DEBIT EROSION</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>Spread Net Value:</b> {cs}{spread_val:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "CONVERT_TO_FREE_ROLL":
        act_p = getattr(d, "actionable_plan", None) or {}
        fr_plan = (
            getattr(d, "free_roll_plan", None)
            or (act_p.get("free_roll_plan") if isinstance(act_p, dict) else None)
            or (
                getattr(d, "hedge_plan", None)
                if isinstance(getattr(d, "hedge_plan", None), dict)
                else None
            )
            or {}
        )
        short_k = fr_plan.get("short_strike_candidate")
        short_opt = fr_plan.get("option_type") or ""
        est_cred = float(fr_plan.get("estimated_credit_collected") or 0.0)
        net_locked = float(
            fr_plan.get("net_locked_profit_pts")
            if fr_plan.get("net_locked_profit_pts") is not None
            else (d.locked_profit_pts or 0.0)
        )
        max_payoff = float(fr_plan.get("max_upside_profit_pts") or 0.0)
        is_zero_risk = bool(fr_plan.get("is_guaranteed_profit", net_locked >= 0.0))

        title_badge = (
            "FREE-ROLL WING LOCK (ZERO DOWNSIDE)"
            if is_zero_risk
            else "WING CONVERSION (DE-RISKED SPREAD)"
        )
        sub_label = "Zero-Downside Spread Unlock" if is_zero_risk else "Defined-Risk Spread Hedge"
        decisive_act = (
            f"SELL {short_k:,.0f} {short_opt} @ ~₹{est_cred:,.1f} (CONVERT NAKED LEG TO SPREAD)"
            if short_k and est_cred > 0
            else templates_facade().humanize_decisive_action(
                d.decisive_action or "CONVERT_TO_FREE_ROLL"
            )
        )
        payoff_line = (
            f"🛡️ <b>Risk Profile:</b> Net credit locked <b>+₹{net_locked:,.1f}/sh</b> · Zero downside risk · Max payoff: <b>₹{max_payoff:,.1f}/sh</b>\n"
            if is_zero_risk
            else f"🛡️ <b>Risk Profile:</b> Remaining debit risk <b>₹{abs(net_locked):,.1f}/sh</b> · Max payoff: <b>₹{max_payoff:,.1f}/sh</b>\n"
        )
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        diag_line = f"💡 <b>Wing Thesis:</b> {d.rationale}\n" if d.rationale else ""
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = (
                f" | {sign}{d.r_multiple:.1f}R"
                if getattr(d, "r_multiple", None) is not None
                else ""
            )
            move_str = f" · 📈 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"
        details_block = build_milestone_details(diag_line, orig_plan_line)
        return (
            f"🛡️ <b>{env_tag} {update_prefix}{title_badge}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{color_icon} {contract_title} — {sub_label}</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"{payoff_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    # Fallback
    return f"🔔 <b>{env_tag} {update_prefix}{d.symbol}</b>: Milestone reached · {cmp_label}: {cs}{d.ltp:,.2f}{footer_line}"


def render_milestone_alert(
    data: MilestoneAlertData | dict[str, Any],
    in_market: bool = True,
    *,
    compact_reply: bool = False,
) -> str:
    """Render concise HTML-formatted Telegram update card for target/stop/exit milestones."""
    from bot.cards.milestone_card_early import _render_milestone_early
    from bot.cards.milestone_card_exits import _render_milestone_exits

    st = MilestoneRenderState(data=data, in_market=in_market, compact_reply=compact_reply)
    res = _render_milestone_early(st)
    if res is not None:
        return res
    res = _render_milestone_exits(st)
    if res is not None:
        return res
    res = _render_milestone_targets(st)
    return str(res or "")
