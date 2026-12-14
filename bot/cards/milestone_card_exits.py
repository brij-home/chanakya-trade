"""
bot/cards/milestone_card_exits.py — Stop-loss, trailing exit, invalidation, and session exit milestone cards.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from config.constants import IST

logger = logging.getLogger("bot.alert_templates")
from bot.cards.milestone_card_state import (
    build_milestone_details,
    build_milestone_orig_plan,
)


def _render_milestone_exits(state: Any) -> Optional[str]:
    cmp_label = state.cmp_label
    color_icon = state.color_icon
    contract_title = state.contract_title
    cs = state.cs
    d = state.d
    env_tag = state.env_tag
    footer_line = state.footer_line
    is_fno = state.is_fno
    opt_spec_line = state.opt_spec_line
    update_prefix = state.update_prefix

    if d.milestone_type in (
        "TIME_STOP_EXIT",
        "TIME_STOP_SCRATCH",
        "EXPIRED",
        "TIME_EXPIRED",
        "STAGNATION_SCRATCH",
        "SCRATCH",
    ):
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if (
            d.pnl_pts is not None
            and d.pnl_pct is not None
            and (d.pnl_pts != 0.0 or d.pnl_pct != 0.0)
        ):
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · ⏱️ <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        inv_text = str(d.invalidation_reason or d.rationale or "").lower()
        is_untriggered = (
            "did not trigger" in inv_text
            or "setup did not trigger" in inv_text
            or d.milestone_type in ("EXPIRED", "TIME_EXPIRED")
        )

        if is_untriggered:
            header_title = f"⏱️ <b>{env_tag} {update_prefix}SETUP EXPIRED (TIME-STOP)</b>"
            sub_title = (
                f"⏳ <b>{color_icon} {contract_title} ({d.alert_type}) — MOMENTUM WINDOW LAPSED</b>"
            )
            action_desc = "CANCEL ORDER / DO NOT ENTER (SETUP DID NOT TRIGGER)"
            reason_text = (
                d.invalidation_reason
                or d.rationale
                or "Setup did not trigger within momentum window."
            )
        else:
            header_title = f"⏱️ <b>{env_tag} {update_prefix}VELOCITY TIME-STOP EXIT</b>"
            sub_title = (
                f"🚨 <b>{color_icon} {contract_title} ({d.alert_type}) — STAGNATION TIME-STOP</b>"
            )
            action_desc = (
                "EXIT AT CMP (EARLY CUT · HALT THETA DECAY)"
                if (d.pnl_pct is not None and d.pnl_pct <= -3.5)
                else "EXIT AT CMP / SCRATCH POSITION (HALT THETA DECAY)"
            )
            reason_text = (
                d.invalidation_reason
                or d.rationale
                or "Trade stagnant for >=20m without momentum expansion"
            )

        details_block = build_milestone_details(f"⏳ <b>Reason:</b> {reason_text}", orig_plan_line)
        return (
            f"{header_title}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"{sub_title}\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{action_desc}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type in ("SETUP_DISQUALIFIED", "DISQUALIFIED"):
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )

        details_block = build_milestone_details(
            f"🛑 <b>Reason:</b> {d.invalidation_reason or d.rationale or 'Setup anchor breached prior to trigger. Trade was never entered.'}",
            orig_plan_line,
        )
        return (
            f"🛑 <b>{env_tag} {update_prefix}SETUP DISQUALIFIED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚠️ <b>{color_icon} {contract_title} ({d.alert_type})</b> — <b>Trigger Cancelled</b>\n"
            f"{opt_spec_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>CANCEL PENDING TRIGGER · REMOVE FROM RADAR (NO FILL / ZERO RISK)</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type == "INVALIDATED":
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · 🏁 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"
        cmp_line = (
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            if (d.ltp is not None and d.ltp > 0)
            else ""
        )

        details_block = build_milestone_details(
            f"🛑 <b>Reason:</b> {d.invalidation_reason or d.rationale or 'Stop-loss or invalidation floor breached'}",
            orig_plan_line,
        )
        return (
            f"⚠️ <b>{env_tag} {update_prefix}VIEW INVALIDATED</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} ({d.alert_type})</b> is <b>NO LONGER VALID</b>!\n"
            f"{opt_spec_line}"
            f"{cmp_line}"
            f"⚡ <b>DECISIVE ACTION:</b> <code>CANCEL PENDING ORDERS & CLOSE POSITIONS</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type in ("SESSION_CLOSE_EXIT", "SESSION_EXPIRED", "SESSION_CLOSE"):
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · 🌙 <b>Session P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        from market.rule_schedule import intraday_squareoff_cutoff

        _eod_sq_t = intraday_squareoff_cutoff(
            datetime.now(IST).date(),
            is_derivative=bool(
                getattr(d, "is_option", False)
                or getattr(d, "is_future", False)
                or str(getattr(d, "exchange", "") or "").upper() in ("NFO", "BFO")
            ),
        )
        _default_eod_reason = (
            f"Intraday session expired ({_eod_sq_t.strftime('%H:%M')} IST cutoff reached)"
        )
        details_block = build_milestone_details(
            f"⏳ <b>Reason:</b> {d.invalidation_reason or d.rationale or _default_eod_reason}",
            orig_plan_line,
        )
        return (
            f"🌙 <b>{env_tag} {update_prefix}INTRADAY SESSION CLOSE EXIT</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏁 <b>{color_icon} {contract_title} ({d.alert_type}) — EOD SQUARE-OFF</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>INTRADAY SESSION CLOSED · SQUARE OFF ALL OPEN RUNNERS</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type in (
        "RUNNER_EXIT",
        "PROFIT_SECURED",
        "BREAKEVEN_EXIT",
        "TRAILING_STOP_EXIT",
    ):
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )
        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            move_str = f" · 🏁 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        is_runner_leg_profit = bool(d.pnl_pts is not None and d.pnl_pts > 0)
        is_t1_done = getattr(d, "is_t1_achieved", False)
        is_protection_floor_exit = (
            "PROTECTION TRIGGERED" in str(d.invalidation_reason or d.rationale or "").upper()
        )
        # Clarify Runner-leg vs Exit P&L when T1 was banked earlier and residual leg exited negative
        if (not is_runner_leg_profit) and d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            pnl_lbl = "Runner Leg P&L" if is_t1_done else "Exit P&L"
            move_str = f" · 🏁 <b>{pnl_lbl}:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}/pt ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        # Honest Runner P&L Badge: badge and action copy must reflect actual pnl_pts and real T1 milestone.
        # NEVER display T1 PROFIT BANKED / PROFIT SECURED when T1 was never hit or pnl_pts <= 0.
        if is_runner_leg_profit:
            title_badge = "RUNNER CLOSED (PROFIT SECURED)"
            decisive_act = "CLOSE REMAINING RUNNER POSITION (PROFIT LOCKED)"
        elif is_t1_done:
            # T1 was achieved earlier (T1 profit already banked), but runner leg exited at
            # scratch or a small loss — NEVER say "PROFIT SECURED" for this scenario.
            title_badge = "RUNNER CLOSED (T1 PROFIT BANKED · RUNNER STOP HIT)"
            decisive_act = (
                "CLOSE REMAINING RUNNER (T1 SECURED · RUNNER EXIT: SCRATCH / CAPITAL GIVEN BACK)"
            )
        elif is_protection_floor_exit or d.milestone_type == "BREAKEVEN_EXIT":
            title_badge = "PROTECTION STOP HIT (CAPITAL PRESERVED)"
            decisive_act = "CLOSE POSITION (PROTECTION FLOOR HIT · INITIAL SL AVOIDED)"
        else:
            title_badge = "RUNNER CLOSED (CAPITAL PRESERVED)"
            decisive_act = "CLOSE REMAINING RUNNER POSITION (BREAKEVEN / CAPITAL PROTECTED)"

        sub_title = (
            f"{color_icon} {contract_title} — Protection Stop Hit (Trade Completed)"
            if (
                not is_runner_leg_profit
                and not is_t1_done
                and (is_protection_floor_exit or d.milestone_type == "BREAKEVEN_EXIT")
            )
            else f"{color_icon} {contract_title} — Trailing Stop Hit (Trade Completed)"
        )
        ms_history = (
            "Target 1 was achieved. Initial SL was never breached."
            if is_t1_done
            else (
                "Setup de-risked early (T0.5/BE); closed at protection floor before initial SL."
                if (is_protection_floor_exit or d.milestone_type == "BREAKEVEN_EXIT")
                else "Trailing stop protected trade. Initial SL was never breached."
            )
        )
        # Truthful exit reason: never fabricate 'profit secured' for negative runner pnl.
        pnl_note = (
            f"Runner exit P&L: {'+' if (d.pnl_pts or 0) >= 0 else ''}{cs}{d.pnl_pts:,.2f}."
            if d.pnl_pts is not None
            else ""
        )
        default_exit_reason = (
            "Trailing runner stop triggered; profit locked."
            if is_runner_leg_profit
            else (
                "Trailing runner stop hit at scratch/breakeven. " + pnl_note
                if is_t1_done
                else "Trailing stop breached; capital protected. " + pnl_note
            )
        )
        details_block = build_milestone_details(
            f"🛡️ <b>Exit Reason:</b> {d.invalidation_reason or d.rationale or default_exit_reason}",
            f"🔒 <b>Milestone History:</b> {ms_history}",
            orig_plan_line,
        )
        return (
            f"🏁 <b>{env_tag} {update_prefix}{title_badge}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🏆 <b>{sub_title}</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    if d.milestone_type in (
        "IN_FLIGHT_WARNING",
        "DANGER_ZONE",
        "THETA_STAGNATION",
        "THETA_STAGNATION_SCRATCH",
        "0DTE_AFTERNOON_THETA_CLIFF",
        "0DTE_INTRADAY_DECAY",
        "VWAP_BAND_BREAKDOWN",
    ):
        orig_plan_line = build_milestone_orig_plan(
            d,
            cs,
            is_fno,
            entry_p=d.entry_price,
            entry_r=d.entry_range,
            init_sl=d.initial_sl,
            lot=d.lot_size,
        )

        move_str = ""
        if d.pnl_pts is not None and d.pnl_pct is not None:
            sign = "+" if d.pnl_pts >= 0 else ""
            r_str = f" | {sign}{d.r_multiple}R" if d.r_multiple is not None else ""
            unit_sfx = "/pt" if is_fno else ""
            move_str = f" · 📉 <b>P&L:</b> <b>{sign}{cs}{d.pnl_pts:,.2f}{unit_sfx} ({sign}{d.pnl_pct:.1f}%{r_str})</b>"

        m_type_upper = d.milestone_type.upper()
        diag_upper = str(d.rationale or "").upper()
        is_scratch = (
            "SCRATCH" in m_type_upper
            or "SCRATCH" in diag_upper
            or m_type_upper == "THETA_STAGNATION_SCRATCH"
        )
        is_vwap = "VWAP" in m_type_upper or "VWAP" in diag_upper
        is_cliff = "CLIFF" in m_type_upper or "CLIFF" in diag_upper
        is_0dte = is_cliff or "0DTE" in m_type_upper or "0DTE" in diag_upper
        is_theta = is_0dte or "THETA" in m_type_upper or "THETA" in diag_upper

        if is_scratch:
            header_icon = "🛑"
            title_tag = "0DTE THETA STAGNATION SCRATCH"
            default_act = "BAILOUT / SCRATCH OPTION AT MARKET (ZERO MOMENTUM EXIT)"
        elif is_vwap:
            header_icon = "🌊"
            title_tag = "VWAP BAND WARNING"
            default_act = "SCRATCH POSITION AT MARKET OR TIGHTEN STOP TO VWAP BAND"
        elif is_cliff:
            header_icon = "⏳"
            title_tag = "0DTE THETA CLIFF WARNING"
            default_act = "EXIT 0DTE OPTION IMMEDIATELY TO AVOID PIN-RISK DECAY"
        elif is_theta:
            header_icon = "⏳"
            title_tag = "THETA DECAY WARNING"
            default_act = "EXIT / SCRATCH STAGNANT OPTION BEFORE FURTHER DECAY"
        else:
            header_icon = "⚠️"
            title_tag = "IN-FLIGHT DANGER WARNING"
            default_act = "SCRATCH POSITION AT MARKET OR TIGHTEN STOP"

        diag = d.rationale or d.invalidation_reason or "Risk budget eroding near stop-loss"
        decisive_act = d.decisive_action or default_act
        if (
            d.pnl_pct is not None
            and d.pnl_pct <= -3.5
            and "SCRATCH" in str(decisive_act).upper()
            and "THETA" not in m_type_upper
        ):
            decisive_act = "EXIT AT CMP (EARLY CUT · STAGNATION)"

        hedge_sec = ""
        # In-flight hedge defense ONLY applies to theta-decay stagnation, NEVER to VWAP breakdowns or danger zones
        if (
            not is_vwap
            and "VWAP" not in m_type_upper
            and d.hedge_plan
            and isinstance(d.hedge_plan, dict)
        ):
            prem_est = float(d.hedge_plan.get("short_premium_est", 0.0) or 0.0)
            net_r = float(
                d.hedge_plan.get("net_risk_pts", d.hedge_plan.get("max_risk_pts", 0.0)) or 0.0
            )
            # Strict Zero-Price & Integrity Guard: NEVER render bogus zero-rupee prices
            if prem_est > 0.05 and net_r > 0.0:
                raw_short = (
                    d.hedge_plan.get("short_symbol")
                    or f"{d.hedge_plan.get('short_strike', '')} {d.hedge_plan.get('short_option_type', '')}"
                ).strip()
                # Clean float formatting (e.g. 22750.0 -> 22750)
                short_s = re.sub(r"\b(\d+)\.0\b", r"\1", raw_short)
                theta_red = float(d.hedge_plan.get("theta_reduction_pct", 75.0) or 75.0)
                guidance = (
                    d.hedge_plan.get("guidance")
                    or "Neutralizes decay & keeps trade alive for afternoon breakout."
                )
                hedge_sec = (
                    f"\n🛡️ <b>HEDGE DEFENSE (Shift to Spread):</b>\n"
                    f"• <b>Sell:</b> <code>{short_s}</code> @ ~{cs}{prem_est:,.1f}\n"
                    f"• <b>Theta Decay Reduced:</b> -{theta_red:.0f}% | <b>Risk Frozen:</b> {cs}{net_r:,.1f}\n"
                    f"• <b>Guidance:</b> {guidance}"
                )

        details_block = build_milestone_details(
            f"⚠️ <b>Diagnosis:</b> {diag}",
            hedge_sec,
            orig_plan_line,
        )
        return (
            f"{header_icon} <b>{env_tag} {update_prefix}{title_tag}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🚨 <b>{color_icon} {contract_title} ({d.alert_type}) — ACTION REQUIRED</b>\n"
            f"{opt_spec_line}"
            f"💰 <b>{cmp_label}:</b> {cs}{d.ltp:,.2f}{move_str}\n"
            f"⚡ <b>DECISIVE ACTION:</b> <code>{decisive_act}</code>"
            f"{details_block}"
            f"{footer_line}"
        )

    # Determine if this trade's target is downward (short/sell)
    # If target_1 and entry_price are available, check if target_1 < entry_price
    # Otherwise check alert direction and instrument type
    is_downward_target = False
    if d.target_1 and d.entry_price:
        is_downward_target = d.target_1 < d.entry_price
    elif str(d.direction).upper() in ("BEARISH", "SHORT", "SELL"):
        # Put buyers have target above entry price (buying premium), so only non-options are downward
        is_downward_target = not getattr(d, "option_type", None) and not (
            "PE" in str(d.contract or "") or "CE" in str(d.contract or "")
        )

    # Invariant Guard: Defense-in-depth physical price reach validation.
    # Prevent rendering false target achievements if market price has not reached target level.
    if (
        d.milestone_type == "TARGET_1"
        and d.target_1
        and d.ltp > 0
        and not getattr(d, "is_t1_achieved", False)
    ):
        if (not is_downward_target and d.ltp < d.target_1 * 0.998) or (
            is_downward_target and d.ltp > d.target_1 * 1.002
        ):
            logger.warning(
                f"[AlertTemplates] Defensively re-routing false TARGET_1 render to TARGET_0_5 for {d.symbol}: "
                f"LTP={d.ltp} vs T1={d.target_1} (downward={is_downward_target})."
            )
            d.milestone_type = "TARGET_0_5"
    elif d.milestone_type == "TARGET_2" and d.target_2 and d.ltp > 0:
        is_t2_downward = (
            (d.target_2 < d.entry_price) if (d.target_2 and d.entry_price) else is_downward_target
        )
        if (not is_t2_downward and d.ltp < d.target_2 * 0.998) or (
            is_t2_downward and d.ltp > d.target_2 * 1.002
        ):
            logger.warning(
                f"[AlertTemplates] Defensively re-routing false TARGET_2 render to TARGET_1 for {d.symbol}: "
                f"LTP={d.ltp} vs T2={d.target_2} (downward={is_t2_downward})."
            )
            d.milestone_type = "TARGET_1"
    if "cmp_label" in locals():
        state.cmp_label = locals()["cmp_label"]
    if "color_icon" in locals():
        state.color_icon = locals()["color_icon"]
    if "contract_title" in locals():
        state.contract_title = locals()["contract_title"]
    if "cs" in locals():
        state.cs = locals()["cs"]
    if "d" in locals():
        state.d = locals()["d"]
    if "decisive_act" in locals():
        state.decisive_act = locals()["decisive_act"]
    if "details_block" in locals():
        state.details_block = locals()["details_block"]
    if "diag" in locals():
        state.diag = locals()["diag"]
    if "env_tag" in locals():
        state.env_tag = locals()["env_tag"]
    if "footer_line" in locals():
        state.footer_line = locals()["footer_line"]
    if "is_fno" in locals():
        state.is_fno = locals()["is_fno"]
    if "move_str" in locals():
        state.move_str = locals()["move_str"]
    if "opt_spec_line" in locals():
        state.opt_spec_line = locals()["opt_spec_line"]
    if "orig_plan_line" in locals():
        state.orig_plan_line = locals()["orig_plan_line"]
    if "r_str" in locals():
        state.r_str = locals()["r_str"]
    if "sign" in locals():
        state.sign = locals()["sign"]
    if "sub_title" in locals():
        state.sub_title = locals()["sub_title"]
    if "title_badge" in locals():
        state.title_badge = locals()["title_badge"]
    if "update_prefix" in locals():
        state.update_prefix = locals()["update_prefix"]
    return None
