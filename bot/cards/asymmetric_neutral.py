"""
bot/cards/asymmetric_neutral.py — Multi-directional spread & option-primary rendering branch for asymmetric alerts.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from market.instruments import format_strike
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


from bot.cards.primitives import format_compact_targets_line, parse_numeric_price


def _render_asymmetric_body_section(
    act_plan: Any,
    clean_seg: Any,
    cmp_label: Any,
    conf_str: Any,
    data: Any,
    entry_range: Any,
    exp_line: Any,
    fut_line: Any,
    header_line: Any,
    hedge_line: Any,
    is_bearish: Any,
    is_neutral: Any,
    is_opt_primary: Any,
    lot_beside_p: Any,
    lot_str: Any,
    lot_sz: Any,
    metrics: Any,
    moon_line: Any,
    moonshot: Any,
    off_note: Any,
    opt_line: Any,
    opt_type_root: Any,
    raw_contract_for_exp: Any,
    raw_opt_ltp: Any,
    rr_display: Any,
    score: Any,
    sig_ref: Any,
    sl: Any,
    spot_ltp: Any,
    sym: Any,
    t1: Any,
    t2: Any,
    verdict: Any,
) -> str:
    msg = ""
    if is_neutral:
        metrics_dict = data.get("metrics") or {}
        act_p = data.get("actionable_plan") or {}
        nested_m = (
            metrics_dict.get("metrics") if isinstance(metrics_dict.get("metrics"), dict) else {}
        )

        spe = float(
            data.get("short_pe")
            or metrics_dict.get("short_pe")
            or act_p.get("short_pe")
            or nested_m.get("short_pe")
            or data.get("short_put_strike")
            or metrics_dict.get("short_put_strike")
            or 0.0
        )
        sce = float(
            data.get("short_ce")
            or metrics_dict.get("short_ce")
            or act_p.get("short_ce")
            or nested_m.get("short_ce")
            or data.get("short_call_strike")
            or metrics_dict.get("short_call_strike")
            or 0.0
        )
        lpe = float(
            data.get("long_pe")
            or metrics_dict.get("long_pe")
            or act_p.get("long_pe")
            or nested_m.get("long_pe")
            or data.get("long_put_strike")
            or metrics_dict.get("long_put_strike")
            or 0.0
        )
        lce = float(
            data.get("long_ce")
            or metrics_dict.get("long_ce")
            or act_p.get("long_ce")
            or nested_m.get("long_ce")
            or data.get("long_call_strike")
            or metrics_dict.get("long_call_strike")
            or 0.0
        )
        net_credit = float(
            data.get("net_credit")
            or metrics_dict.get("net_credit")
            or act_p.get("net_credit")
            or nested_m.get("net_credit")
            or 0.0
        )
        max_risk = float(
            data.get("max_risk")
            or metrics_dict.get("max_risk")
            or act_p.get("max_risk")
            or nested_m.get("max_risk")
            or 0.0
        )

        corridor_low = float(
            data.get("corridor_low")
            or metrics_dict.get("corridor_low")
            or act_p.get("corridor_low")
            or nested_m.get("corridor_low")
            or (min(spe, sce) if (spe > 0 and sce > 0) else 0.0)
        )
        corridor_high = float(
            data.get("corridor_high")
            or metrics_dict.get("corridor_high")
            or act_p.get("corridor_high")
            or nested_m.get("corridor_high")
            or (max(spe, sce) if (spe > 0 and sce > 0) else 0.0)
        )

        corridor_line = ""
        if corridor_low > 0 and corridor_high > 0:
            corridor_line = f"• <b>Corridor Pin Zone:</b> <code>₹{corridor_low:,.2f} – ₹{corridor_high:,.2f}</code>\n"

        wings_lines = []
        if spe > 0 and sce > 0:
            wings_lines.append(
                f"• <b>Short Wing (Sell):</b> <code>{spe:,.0f} PE + {sce:,.0f} CE</code>"
            )
        if lpe > 0 and lce > 0:
            wings_lines.append(
                f"• <b>Hedge Wing (Buy):</b> <code>{lpe:,.0f} PE + {lce:,.0f} CE</code>"
            )
        if net_credit > 0:
            credit_str = f"• <b>Net Credit Harvest:</b> <code>+₹{net_credit:,.2f}/lot</code>"
            if max_risk > 0:
                credit_str += f" | <b>Max Risk:</b> ₹{max_risk:,.2f}/lot (Defined Risk)"
            wings_lines.append(credit_str)
        wings_block = ("\n" + "\n".join(wings_lines)) if wings_lines else ""

        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: SELL IRON CONDOR (DELTA-NEUTRAL)</b> @ Spot ₹{spot_ltp:,.2f}{lot_beside_p}\n"
            f"{corridor_line.rstrip()}"
            f"{wings_block}\n"
            f"💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code>"
        )
    elif is_opt_primary:
        opt_display = (
            templates_facade().format_contract_display(raw_contract_for_exp)
            if raw_contract_for_exp
            else (
                f"{sym} {format_strike(data.get('strike') or act_plan.get('strike'))} {opt_type_root}".strip()
                if (data.get("strike") or act_plan.get("strike")) and opt_type_root
                else f"{sym} {opt_type_root}".strip()
            )
        )
        opt_cmp_val = raw_opt_ltp
        if opt_cmp_val <= 0:
            opt_cmp_val = parse_numeric_price(re.split(r"[–-]", str(entry_range))[0])
        opt_cmp_tag = (
            f" · Opt CMP: <b>₹{opt_cmp_val:,.2f}</b>"
            if (opt_cmp_val > 0 and f"₹{opt_cmp_val:,.2f}" not in str(entry_range))
            else ""
        )
        opt_risk = round(abs(opt_cmp_val - sl), 2) if (opt_cmp_val > 0 and sl > 0) else 0.0
        lot_risk_str = (
            f" | ₹{opt_risk * int(lot_sz):,.0f}/lot"
            if (lot_sz and int(lot_sz) > 1 and opt_risk > 0)
            else ""
        )
        spot_sl_ref = parse_numeric_price(
            data.get("structural_spot_sl")
            or data.get("underlying_sl")
            or act_plan.get("structural_spot_sl")
            or act_plan.get("underlying_sl")
            or act_plan.get("spot_stop_loss")
            or metrics.get("spot_stop_loss")
        )
        spot_sl_line = (
            f"\n• <b>Structural SL (Spot):</b> <code>₹{spot_sl_ref:,.2f}</code>"
            if spot_sl_ref > 0
            else ""
        )
        no_chase_opt = parse_numeric_price(
            data.get("no_chase_boundary")
            or act_plan.get("no_chase_boundary")
            or act_plan.get("option_no_chase_boundary")
        )
        no_chase_inline = (
            f" | 🛑 <b>No-Chase:</b> <i>above ₹{no_chase_opt:,.2f}</i>"
            if (no_chase_opt > 0 and (opt_cmp_val <= 0 or no_chase_opt < opt_cmp_val * 3.0))
            else ""
        )
        targets_opt_line = format_compact_targets_line(
            f"₹{t1:,.2f}",
            f"₹{t2:,.2f}" if (t2 > 0 and t2 > t1) else None,
            f"₹{moonshot:,.2f}" if (moonshot > 0 and moonshot > max(t1, t2)) else None,
            t1_label="T1 (+2R)",
            t2_label="T2 (+4R)",
            t3_label="Moonshot (+6R+)",
            t1_meta=" — <i>Scale 40% & SL to Cost</i>",
        )
        lot_rr_str = "" if lot_beside_p else lot_str
        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b>{opt_cmp_tag} · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: BUY {opt_display}</b> @ <code>{entry_range}</code>{lot_beside_p}\n"
            f"• <b>SL (Option):</b> <code>₹{sl:,.2f}</code> (Risk: ₹{opt_risk:,.2f}{lot_risk_str})"
            f"{spot_sl_line}\n"
            f"{targets_opt_line}\n"
            f"• <b>R:R:</b> <b>{rr_display}</b>{lot_rr_str}{no_chase_inline}{hedge_line}{fut_line}\n"
            f"<blockquote expandable>💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
        )
    elif is_bearish:
        if spot_ltp > 100 and sl > 0 and sl < (0.35 * spot_ltp):
            spot_sl_fb = parse_numeric_price(
                act_plan.get("spot_stop_loss")
                or metrics.get("spot_stop_loss")
                or act_plan.get("underlying_sl")
                or data.get("structural_spot_sl")
            )
            if spot_sl_fb > (0.5 * spot_ltp):
                sl = spot_sl_fb
        targets_bear_line = format_compact_targets_line(
            f"₹{t1:,.2f}",
            f"₹{t2:,.2f}" if t2 > 0 else None,
            f"₹{moonshot:,.2f}" if moonshot > 0 else None,
            t1_label="T1 (Downside)",
            t2_label="T2 (Downside)",
            t3_label="Moonshot (+6R+)",
            t1_meta=" — <i>Cover 40% & SL to Cost</i>",
        )
        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: SHORT (SELL)</b> @ <code>{entry_range}</code>{lot_beside_p}\n"
            f"• <b>SL (Above High):</b> <code>₹{sl:,.2f}</code> (Risk: ₹{abs(sl - spot_ltp):,.2f})\n"
            f"{targets_bear_line}\n"
            f"• <b>R:R:</b> <b>{rr_display}</b>{lot_str}{hedge_line}{fut_line}{opt_line}\n"
            f"<blockquote expandable>💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
        )
    else:
        if spot_ltp > 100 and sl > 0 and sl < (0.35 * spot_ltp):
            spot_sl_fb = parse_numeric_price(
                act_plan.get("spot_stop_loss")
                or metrics.get("spot_stop_loss")
                or act_plan.get("underlying_sl")
                or data.get("structural_spot_sl")
            )
            if spot_sl_fb > (0.5 * spot_ltp):
                sl = spot_sl_fb
        base_struct = (
            act_plan.get("base_structure")
            or metrics.get("base_structure")
            or data.get("base_structure")
            or ""
        )
        is_ext = bool(
            act_plan.get("is_extended") or metrics.get("is_extended") or data.get("is_extended")
        )
        ext_pct = float(
            act_plan.get("extension_pct")
            or metrics.get("extension_pct")
            or data.get("extension_pct")
            or 0.0
        )
        struct_tag = f" [{base_struct.replace('_', ' ')}]" if base_struct else ""
        ext_warning = (
            f"⚠️ <i>CMP is extended from base (+{ext_pct:.1f}%). Place Limit Order in entry zone — Do NOT Market Buy.</i>\n"
            if is_ext
            else ""
        )
        act_verb_disp = "BUY (Limit Retest)" if is_ext else "BUY"

        targets_bull_line = format_compact_targets_line(
            f"₹{t1:,.2f}",
            f"₹{t2:,.2f}" if t2 > 0 else None,
            f"₹{moonshot:,.2f}" if moonshot > 0 else None,
            t1_label="T1 (+2R)",
            t2_label="T2 (+4R)",
            t3_label="Moonshot (+6R+)",
            t1_meta=" — <i>Scale 40% & SL to Cost</i>",
        )
        msg = (
            f"{header_line}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{sym} [{clean_seg}]</b> · {cmp_label}: <b>₹{spot_ltp:,.2f}</b> · 🧠 <b>Score: {score}/100</b> ({verdict})\n"
            f"{exp_line}"
            f"🎯 <b>Action: {act_verb_disp}</b> @ <code>{entry_range}</code>{lot_beside_p}{struct_tag}\n"
            f"{ext_warning}"
            f"• <b>SL:</b> <code>₹{sl:,.2f}</code> (Risk: ₹{abs(spot_ltp - sl):,.2f})\n"
            f"{targets_bull_line}\n"
            f"• <b>R:R:</b> <b>{rr_display}</b>{lot_str}{hedge_line}{fut_line}{opt_line}\n"
            f"<blockquote expandable>💡 <b>Reason:</b> {conf_str}"
            f"{off_note}\n"
            f"🏷️ <b>Ref:</b> <code>{sig_ref}</code></blockquote>"
        )
    return msg
