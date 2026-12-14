"""
bot/cards/milestone_card_state.py — Shared MilestoneRenderState and plan/roll line builders.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Optional

from market.instruments import format_strike
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


@dataclass
class MilestoneRenderState:
    data: Any
    in_market: bool = True
    compact_reply: bool = False
    cmp_label: Any = None
    color_icon: Any = None
    compute_display_cost_be: Any = None
    contract_title: Any = None
    cs: Any = None
    d: Any = None
    decisive_act: Any = None
    details_block: Any = None
    diag: Any = None
    env_tag: Any = None
    footer_line: Any = None
    is_crypto: Any = None
    is_fno: Any = None
    move_str: Any = None
    opt_spec_line: Any = None
    orig_plan_line: Any = None
    r_str: Any = None
    sign: Any = None
    sub_title: Any = None
    title_badge: Any = None
    update_prefix: Any = None


def build_milestone_orig_plan(
    d: Any,
    cs: str,
    is_fno: bool,
    entry_p: Optional[float],
    entry_r: Optional[str],
    init_sl: Optional[float],
    t0_5: Optional[float] = None,
    t1: Optional[float] = None,
    t2: Optional[float] = None,
    tgt: Optional[float] = None,
    lot: Optional[int] = None,
    spread_net_debit: Optional[float] = None,
) -> str:
    parts = []
    lot_tag = f" (Lot: {lot})" if (is_fno and lot and lot > 1) else ""
    if spread_net_debit and spread_net_debit > 0 and entry_p and entry_p > 0:
        parts.append(
            f"Spread Debit: {cs}{spread_net_debit:,.2f} (Long Leg: {cs}{entry_p:,.2f}){lot_tag}"
        )
    elif spread_net_debit and spread_net_debit > 0:
        parts.append(f"Spread Debit: {cs}{spread_net_debit:,.2f}{lot_tag}")
    elif entry_p:
        parts.append(f"Entry: {cs}{entry_p:,.2f}{lot_tag}")
    elif entry_r:
        parts.append(f"Entry: {entry_r}{lot_tag}")
    if init_sl:
        parts.append(f"SL: {cs}{init_sl:,.2f}")
    # Default to alert-level targets if not explicitly passed and not a spread
    if not spread_net_debit:
        if t0_5 is None and getattr(d, "target_0_5", None):
            t0_5 = d.target_0_5
        if t1 is None and getattr(d, "target_1", None):
            t1 = d.target_1
        if t2 is None and getattr(d, "target_2", None):
            t2 = d.target_2

    if t0_5:
        parts.append(f"T0.5: {cs}{t0_5:,.2f}")
    if t1:
        parts.append(f"T1: {cs}{t1:,.2f}")
    if t2:
        parts.append(f"T2: {cs}{t2:,.2f}")
    if tgt and not (t1 or t2):
        parts.append(f"Target: {cs}{tgt:,.2f}")
    if is_fno and lot and not (entry_p or entry_r or spread_net_debit):
        parts.append(f"Lot: {lot}")
    return f"\n🎯 <b>Original Plan:</b> {' | '.join(parts)}" if parts else ""


def build_milestone_strike_roll_line(rec: Optional[dict[str, Any]]) -> str:
    if not rec or not isinstance(rec, dict):
        return ""
    cur_strike = rec.get("current_strike")
    rec_strike = rec.get("recommended_strike")
    rec_contract = rec.get("recommended_contract")
    action = str(rec.get("action", "ROLL")).upper()
    act_verb = "Roll Down" if "DOWN" in action else "Roll Up" if "UP" in action else "Roll"
    pnl_pct = rec.get("pnl_pct")
    pnl_str = f"Lock +{pnl_pct:.0f}% ITM Gains · " if pnl_pct else ""
    if rec_contract:
        target_disp = templates_facade().format_contract_display(str(rec_contract))
    else:
        target_disp = f"{format_strike(rec_strike)}" if rec_strike else "ATM strike"
    cur_disp = f"{format_strike(cur_strike)}" if cur_strike else "current strike"
    base_line = f"\n🔄 <b>STRIKE ROLL:</b> Book <code>{cur_disp}</code> &amp; {act_verb} to <code>{target_disp}</code> ({pnl_str}Reset Gamma Leverage)"

    # Institutional financial enrichment
    details = []
    locked_pts = rec.get("locked_profit_pts")
    if locked_pts and locked_pts > 0:
        details.append(f"Banked: <b>+₹{locked_pts:,.1f}/sh</b>")
    reinvest = rec.get("reinvest_capital_pts")
    rec_prem = rec.get("recommended_premium")
    if reinvest and reinvest > 0:
        prem_note = (
            f" (Est ~₹{rec_prem:,.1f})"
            if rec_prem and rec_prem > 0 and abs(float(rec_prem) - float(reinvest)) >= 0.5
            else ""
        )
        details.append(f"Reinvest: <b>~₹{reinvest:,.1f}/sh{prem_note}</b>")
    if rec.get("risk_free_guarantee"):
        details.append("<b>🛡️ 100% Risk-Free Revolve</b>")
    if rec.get("target_delta"):
        details.append(f"Target Δ: <b>~{rec.get('target_delta'):.2f}</b>")

    if details:
        base_line += f"\n   ↳ {' · '.join(details)}"
    return base_line


def build_milestone_free_roll_line(rec: Optional[dict[str, Any]]) -> str:
    if not rec or not isinstance(rec, dict) or not rec.get("eligible"):
        return ""
    short_strike = rec.get("short_strike_candidate")
    short_opt = rec.get("option_type") or ""
    short_label = f"{format_strike(short_strike)} {short_opt}".strip() if short_strike else ""
    short_prem = float(rec.get("estimated_credit_collected", 0.0) or 0.0)
    locked_pts = float(rec.get("net_locked_profit_pts", 0.0) or 0.0)
    rec_text = rec.get("recommendation", "")
    is_zero_risk = bool(rec.get("is_guaranteed_profit", locked_pts >= 0.0))
    if is_zero_risk:
        cash_txt = f"Net Credit: <b>+₹{locked_pts:,.1f}/sh locked</b> (Zero Downside Risk)"
    else:
        cash_txt = f"Remaining Max Risk: <b>₹{abs(locked_pts):,.1f}/sh</b> (De-Risked Spread)"
    return (
        f"\n⚡ <b>FREE-ROLL CONVERSION ADVISORY:</b>\n"
        f"   ↳ Sell <code>{short_label}</code> @ ~₹{short_prem:,.1f} | {cash_txt}\n"
        f"   ↳ <i>{rec_text}</i>"
    )


def build_milestone_spread_roll_line(rec: Optional[dict[str, Any]]) -> str:
    if not rec or not isinstance(rec, dict) or rec.get("action") == "MAINTAIN_CURRENT_SPREAD":
        return ""
    act = rec.get("action", "")
    rec_text = rec.get("recommendation", "")
    if act == "BUY_BACK_SHORT_LEG_80_PCT_DECAY":
        return f"\n🛡️ <b>SHORT LEG 80% PROFIT HARVESTED:</b>\n   ↳ <i>{rec_text}</i>"
    elif act == "ROLL_SHORT_STRIKE_OTM":
        return f"\n🔄 <b>SHORT STRIKE CEILING ROLL ADVISORY:</b>\n   ↳ <i>{rec_text}</i>"
    return ""


def build_milestone_details(*parts: str) -> str:
    """Collapse secondary milestone context (rationale, roll advisories, original plan)."""
    wrapped = templates_facade().wrap_expandable_blockquote(list(parts))
    return f"\n{wrapped}" if wrapped else ""
