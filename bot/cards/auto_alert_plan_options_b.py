"""
bot/cards/auto_alert_plan_options_b.py — Option plan sizing, spread leg structure, and risk envelope (Part 2).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _aa_render_option_plan_b(state: Any) -> Optional[str]:
    alert = state.alert
    in_market = state.in_market
    act = state.act
    actionable_plan = state.actionable_plan
    entry = state.entry
    entry_val = state.entry_val
    ev_str = state.ev_str
    exp_date = state.exp_date
    exp_line = state.exp_line
    has_hedge_box = state.has_hedge_box
    inst = state.inst
    is_option_plan = state.is_option_plan
    is_primed = state.is_primed
    opt_cmp = state.opt_cmp
    opt_cmp_str = state.opt_cmp_str
    pref_veh = state.pref_veh
    raw_contract = state.raw_contract
    resolved_hp = state.resolved_hp
    rr = state.rr
    sl = state.sl
    spot_ref = state.spot_ref
    spread_ref_inline = state.spread_ref_inline
    tgt = state.tgt
    tgt2 = state.tgt2
    tgt2_str = state.tgt2_str
    tgt3_str = state.tgt3_str
    wait_rule = state.wait_rule
    warn_str = state.warn_str
    now_dt = datetime.now(IST)
    session_clock_warn = ""
    ex_clock = str(getattr(alert, "exchange", "NSE") or "NSE").upper()
    if in_market and ex_clock in ("NSE", "BSE", "NFO", "BFO"):
        from market.rule_schedule import (
            cash_continuous_close,
            derivative_close,
            intraday_squareoff_cutoff,
        )

        is_deriv_clock = bool(ex_clock in ("NFO", "BFO") or exp_date)
        sq_clock_t = intraday_squareoff_cutoff(now_dt.date(), is_derivative=is_deriv_clock)
        close_clock_t = (
            derivative_close(now_dt.date())
            if is_deriv_clock
            else cash_continuous_close(now_dt.date(), cas_eligible=False)
        )
        if sq_clock_t <= now_dt.time() < close_clock_t:
            mins_left = max(
                1,
                int(
                    (
                        datetime.combine(now_dt.date(), close_clock_t)
                        - datetime.combine(now_dt.date(), now_dt.time())
                    ).total_seconds()
                    // 60
                ),
            )
            session_clock_warn = f"\n• ⚠️ <i>Market closes in {mins_left}m. Intraday MIS closed — Overnight Hold (NRML) or Next-Session Gameplan.</i>"

    lot_sz = (
        getattr(alert, "lot_size", None)
        or actionable_plan.get("lot_size")
        or (
            alert.metrics.get("lot_size")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
    )
    if not lot_sz or int(lot_sz) <= 1:
        try:
            from engine.position_sizer import get_lot_size

            ls = (get_lot_size(raw_contract) if raw_contract else 0) or get_lot_size(
                getattr(alert, "symbol", "") or inst
            )
            if ls and ls > 1:
                lot_sz = ls
        except Exception:
            lot_sz = None
    has_lot_in_hl = bool(
        re.search(
            r"\(\s*Lot:?\s*\d+\s*\)",
            str(getattr(alert, "headline", "") or ""),
            flags=re.IGNORECASE,
        )
        or (lot_sz and int(lot_sz) > 1)
    )
    lot_beside_p = "" if has_lot_in_hl else (f" (Lot: {lot_sz})" if lot_sz else "")
    lot_str = f" | <b>Lot:</b> {lot_sz}" if (lot_sz and not has_lot_in_hl) else ""
    max_loss = (
        actionable_plan.get("max_loss_capped")
        or actionable_plan.get("max_loss_rupees")
        or (
            alert.metrics.get("max_loss_rupees")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
    )
    # Align [Risk: ₹.../lot] with the actual SL distance or spread max loss (never display stale mismatches)
    if not max_loss or float(max_loss) <= 0:
        max_loss = None
    if entry_val and entry_val > 0 and lot_sz:
        try:
            m_sl_val = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(sl))
            if m_sl_val:
                sl_num = float(m_sl_val.group(1).replace(",", ""))
                ref_e = (
                    float(
                        getattr(alert, "option_premium", None)
                        or getattr(alert, "ltp", 0)
                        or entry_val
                    )
                    if is_option_plan and entry_val < sl_num * 1.01
                    else entry_val
                )
                pts_risk = abs(ref_e - sl_num)
                if is_option_plan and act.upper().startswith(("BUY", "EXECUTE")):
                    pts_risk = min(ref_e, pts_risk)
                if pts_risk > 0:
                    computed_lot_risk = round(pts_risk * int(lot_sz), 0)
                    _hp_risk = (
                        resolved_hp
                        or actionable_plan.get("hedge_plan")
                        or (
                            alert.metrics.get("hedge_plan")
                            if isinstance(getattr(alert, "metrics", None), dict)
                            else None
                        )
                    )
                    _pref_veh_risk = (
                        (_hp_risk.get("preferred_vehicle") if isinstance(_hp_risk, dict) else None)
                        or pref_veh
                        or actionable_plan.get("preferred_vehicle")
                        or getattr(alert, "preferred_vehicle", None)
                    )
                    if (
                        _pref_veh_risk == "SPREAD_ONLY"
                        and isinstance(_hp_risk, dict)
                        and _hp_risk.get("max_loss")
                        and not _hp_risk.get("is_poor_rr")
                    ):
                        max_loss = float(_hp_risk["max_loss"])
                    elif (not max_loss) or abs(float(max_loss) - computed_lot_risk) > 5.0:
                        max_loss = computed_lot_risk
        except Exception as e_suppressed:
            logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")
    max_loss_str = (
        f" · [Risk: ₹{float(max_loss):,.0f}/lot]" if max_loss and float(max_loss) > 0 else ""
    )

    spot_anchor = (
        actionable_plan.get("spot_invalidation_anchor")
        or (
            alert.metrics.get("spot_invalidation_anchor")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
        or getattr(alert, "structural_spot_sl", None)
        or actionable_plan.get("underlying_sl")
    )
    disaster_stop = getattr(alert, "disaster_stop_floor", None)
    if not disaster_stop and entry_val and entry_val > 0:
        disaster_stop = round(entry_val * 0.68, 2)

    if spot_anchor and str(spot_anchor) not in str(sl):
        try:
            spot_anchor_num = float(
                re.findall(r"[\d,]+(?:\.\d+)?", str(spot_anchor))[0].replace(",", "")
            )
            spot_anchor_fmt = f"₹{spot_anchor_num:,.1f}"
        except Exception:
            spot_anchor_fmt = str(spot_anchor)
            if not spot_anchor_fmt.startswith("₹") and not spot_anchor_fmt.startswith("$"):
                spot_anchor_fmt = f"₹{spot_anchor_fmt}"
        from bot.cards.option_setup import format_disaster_floor_tag

        disaster_str = format_disaster_floor_tag(
            entry_val,
            disaster_stop,
            fallback_pct=-32,
            decimals=1,
        )
        sl_line = (
            f"• <b>🛑 Safe SL (Tactical):</b> <code>{sl}</code> <i>(1m close — filters freak wicks)</i>\n"
            f"• <b>🏛️ Structural SL (Spot):</b> <code>{spot_anchor_fmt}</code><i>{disaster_str}</i>{max_loss_str}\n"
        )
    else:
        sl_line = f"• <b>SL:</b> <code>{sl}</code>{max_loss_str}\n"

    free_roll_data = actionable_plan.get("free_roll_plan") or (
        isinstance(actionable_plan.get("option_plan"), dict)
        and actionable_plan["option_plan"].get("free_roll_plan")
    )
    has_eligible_free_roll = bool(
        isinstance(free_roll_data, dict)
        and free_roll_data.get("status") == "ELIGIBLE"
        and free_roll_data.get("protocol_summary")
    )
    profit_rule = actionable_plan.get("profit_rule")
    if profit_rule and isinstance(profit_rule, str):
        is_short_opt_write = str(actionable_plan.get("action", "")).upper() in (
            "SELL_CALL",
            "SELL_PUT",
            "SELL CE",
            "SELL PE",
            "OPTION_WRITE",
            "SHORT_STRADDLE",
            "SHORT_STRANGLE",
            "IRON_CONDOR",
            "CREDIT_SPREAD",
        )
        if is_option_plan and not is_short_opt_write:
            profit_rule = re.sub(r"\bCover\b", "Book", profit_rule)
        if tgt and "Target 1" in profit_rule:
            profit_rule = re.sub(r"Target\s*1\s*\([^)]+\)", f"Target 1 ({tgt})", profit_rule)
        if tgt2 and "Target 2" in profit_rule:
            profit_rule = re.sub(r"Target\s*2\s*\([^)]+\)", f"Target 2 ({tgt2})", profit_rule)
    # Suppress duplicate Playbook line when Free-Roll Protocol is active
    rule_str = (
        f"\n• <b>Playbook:</b> <i>{profit_rule}</i>"
        if (profit_rule and not has_eligible_free_roll)
        else ""
    )

    no_chase_val = getattr(alert, "no_chase_boundary", None)
    if is_option_plan and entry_val and entry_val > 0:
        if wait_rule and (no_chase_val is None or float(no_chase_val) > entry_val * 3.0):
            m_wait = re.search(
                r"(?:DO NOT CHASE|NO CHASE).*?₹\s*([\d,]+(?:\.\d+)?)",
                str(wait_rule),
                re.IGNORECASE,
            )
            if m_wait:
                cand = float(m_wait.group(1).replace(",", ""))
                if cand < entry_val * 3.0:
                    no_chase_val = cand
        elif not no_chase_val or float(no_chase_val) > entry_val * 3.0:
            no_chase_val = round(entry_val * 1.05, 1)

    no_chase_inline = ""
    if no_chase_val and float(no_chase_val) > 0:
        comparator = templates_facade().get_no_chase_comparator(alert, actionable_plan, act)
        nc_num = float(no_chase_val)
        # Enforce directional boundary coherence: a BUY no-chase ceiling must never sit <= entry,
        # and a SELL no-chase floor must never sit >= entry.
        if entry_val and entry_val > 0:
            if comparator == "above" and nc_num <= entry_val:
                rebound_nc = None
                if wait_rule:
                    m_w2 = re.search(
                        r"(?:DO NOT CHASE|NO CHASE).*?₹\s*([\d,]+(?:\.\d+)?)",
                        str(wait_rule),
                        re.IGNORECASE,
                    )
                    if m_w2:
                        cand_w2 = float(m_w2.group(1).replace(",", ""))
                        if entry_val < cand_w2 < entry_val * 3.0:
                            rebound_nc = cand_w2
                nc_num = rebound_nc if rebound_nc is not None else round(entry_val * 1.05, 1)
            elif comparator == "below" and nc_num >= entry_val:
                nc_num = round(entry_val * 0.95, 1)
        no_chase_label = (
            "Spot No-Chase"
            if (is_option_plan and entry_val and nc_num > entry_val * 3.0)
            else "No-Chase"
        )
        no_chase_inline = f" | 🛑 <b>{no_chase_label}:</b> <i>{comparator} ₹{nc_num:,.1f}</i>"

    wait_str = ""
    if wait_rule:
        if no_chase_inline and (
            "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
        ):
            # Strip initial "Do not chase..." sentence without breaking on currency/percentage decimals like ₹13.0 or 1.5%
            clean_wait = re.sub(
                r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                "",
                wait_rule,
                flags=re.IGNORECASE,
            ).strip()
            # Sanitize: if clean_wait is empty or contains no letters (e.g. "0.", ".", "0"), suppress it
            has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
            wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
        else:
            wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"

    lot_rr_str = lot_str if not (lot_beside_p or ev_str) else ""

    primed_order_str = ""
    sl_lim_trig = actionable_plan.get("sl_limit_trigger")
    sl_lim_px = actionable_plan.get("sl_limit_price")
    is_primed_watch = (
        getattr(alert, "stage", "") == "PRIMED"
        or "PRIMED" in str(getattr(alert, "headline", "")).upper()
    )
    is_prox_breakout_watch = bool(
        is_primed_watch
        and (
            bool(actionable_plan.get("is_watch_only", False))
            or "PROXIMITY" in str(getattr(alert, "headline", "")).upper()
            or str(getattr(alert, "entry_type", "") or "").upper()
            in ("SPOT_BREAKDOWN_WATCH", "SPOT_BREAKOUT_WATCH")
        )
    )
    if is_primed_watch and sl_lim_trig and sl_lim_px:
        primed_order_str = (
            f"• ⚡ <b>Broker Pre-Order:</b> <code>BUY SL-LIMIT @ Trigger: {sl_lim_trig} | Limit: {sl_lim_px}</code>\n"
            f"  └ <i>Stage pending order in broker now. Auto-fills on trigger breach with zero manual latency!</i>\n"
        )
        if is_prox_breakout_watch:
            # Avoid contradicting SL-LIMIT Trigger with a simultaneous pullback OTE buy range in Action & Discipline
            entry = f"{sl_lim_trig} <i>(On Trigger Breach)</i>"
            if opt_cmp and opt_cmp > 0:
                opt_cmp_str = f" (Opt CMP: ₹{opt_cmp:,.2f})"
            if wait_str and ("LIMIT order in OTE" in wait_str or "pullback" in wait_str.lower()):
                wait_str = ""

    fric_badge = actionable_plan.get("execution_friction_badge") or (
        alert.metrics.get("execution_friction_badge")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    fric_str = ""

    is_spread_only_exec = bool(
        has_hedge_box
        and pref_veh == "SPREAD_ONLY"
        and not is_primed
        and isinstance(resolved_hp, dict)
        and float(resolved_hp.get("net_debit_per_share", 0.0) or 0.0) > 0
        and not resolved_hp.get("is_poor_rr")
    )
    if is_spread_only_exec:
        _sp_deb = float(resolved_hp.get("net_debit_per_share", 0.0) or 0.0)
        _sp_sl = float(resolved_hp.get("spread_stop_loss", 0.0) or 0.0) or round(_sp_deb * 0.50, 1)
        _sp_max_l = float(resolved_hp.get("max_loss", 0.0) or 0.0) or (
            round(_sp_deb * int(lot_sz), 0) if lot_sz else 0.0
        )
        _sp_max_p = float(resolved_hp.get("max_profit", 0.0) or 0.0)
        _sp_bk70 = float(resolved_hp.get("booking_target_70", 0.0) or 0.0)
        if _sp_bk70 <= 0 and _sp_max_p > 0 and lot_sz:
            _sp_bk70 = round(_sp_deb + 0.70 * (_sp_max_p / max(1, int(lot_sz))), 1)
        _sp_sh_strk = float(resolved_hp.get("short_strike", 0.0) or 0.0)
        _sp_rr = str(resolved_hp.get("risk_reward") or rr)
        _sp_nc = round(_sp_deb * 1.08, 1)
        _sp_risk_str = f" · [Risk: ₹{_sp_max_l:,.0f}/lot]" if _sp_max_l > 0 else max_loss_str
        _sp_entry_disp = f"Net Debit ₹{_sp_deb:,.1f}"
        _sp_opt_cmp_disp = f" (Leg 1 CMP: ₹{opt_cmp:,.2f})" if (opt_cmp and opt_cmp > 0) else ""
        if spot_anchor:
            _sp_sl_line = (
                f"• <b>🛑 Safe SL (Spread):</b> <code>₹{_sp_sl:,.1f}</code> <i>(50% net debit — closes both legs)</i>\n"
                f"• <b>🏛️ Structural SL (Spot):</b> <code>{spot_anchor_fmt}</code>{_sp_risk_str}\n"
            )
        else:
            _sp_sl_line = f"• <b>🛑 Safe SL (Spread):</b> <code>₹{_sp_sl:,.1f}</code> <i>(50% net debit)</i>{_sp_risk_str}\n"
        _sp_tgt_line = (
            f"• <b>🎯 Spread Target (70% Max Gain):</b> <code>₹{_sp_bk70:,.1f} spread value</code>"
            + (f" <i>(or Spot ₹{_sp_sh_strk:,.0f})</i>\n" if _sp_sh_strk > 0 else "\n")
            if _sp_bk70 > 0
            else f"• <b>T1:</b> <code>{tgt}</code>{tgt2_str}{tgt3_str}\n"
        )
        _sp_nc_inline = f" | 🛑 <b>No-Chase:</b> <i>above ₹{_sp_nc:,.1f} net debit</i>"
        _sp_tgt_note = (
            f"Book 70%–80% profit near ₹{_sp_bk70:,.1f} spread value; " if _sp_bk70 > 0 else ""
        )
        _sp_rule_str = (
            f"\n• <b>Playbook:</b> <i>Execute both legs together (atomic limit @ ₹{_sp_deb:,.1f} net debit). "
            f"{_sp_tgt_note}exit both legs if spread drops to ₹{_sp_sl:,.1f}.</i>"
        )
        _sp_wait_str = f"\n• <b>Discipline:</b> <i>If net debit widens above ₹{_sp_nc:,.1f}, wait for spread pullback into ₹{_sp_deb:,.1f} zone.</i>"
        plan_str = (
            f"{exp_line}"
            f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{_sp_entry_disp}</code>{lot_beside_p}{_sp_opt_cmp_disp}{spot_ref}{spread_ref_inline}\n"
            f"{primed_order_str}"
            f"{_sp_sl_line}"
            f"{_sp_tgt_line}"
            f"• <b>R:R:</b> <b>{_sp_rr}</b>{ev_str}{lot_rr_str}{_sp_nc_inline}"
            f"{_sp_rule_str}"
            f"{_sp_wait_str}"
            f"{fric_str}"
            f"{warn_str}"
            f"{session_clock_warn}"
        )
    else:
        plan_str = (
            f"{exp_line}"
            f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}{opt_cmp_str}{spot_ref}{spread_ref_inline}\n"
            f"{primed_order_str}"
            f"{sl_line}"
            f"• <b>T1:</b> <code>{tgt}</code>{tgt2_str}{tgt3_str}\n"
            f"• <b>R:R:</b> <b>{rr}</b>{ev_str}{lot_rr_str}{no_chase_inline}"
            f"{rule_str}"
            f"{wait_str}"
            f"{fric_str}"
            f"{warn_str}"
            f"{session_clock_warn}"
        )
    if "act" in locals():
        state.act = locals()["act"]
    if "actionable_plan" in locals():
        state.actionable_plan = locals()["actionable_plan"]
    if "clean_wait" in locals():
        state.clean_wait = locals()["clean_wait"]
    if "comparator" in locals():
        state.comparator = locals()["comparator"]
    if "entry" in locals():
        state.entry = locals()["entry"]
    if "free_roll_data" in locals():
        state.free_roll_data = locals()["free_roll_data"]
    if "get_lot_size" in locals():
        state.get_lot_size = locals()["get_lot_size"]
    if "has_letters" in locals():
        state.has_letters = locals()["has_letters"]
    if "inst" in locals():
        state.inst = locals()["inst"]
    if "intraday_squareoff_cutoff" in locals():
        state.intraday_squareoff_cutoff = locals()["intraday_squareoff_cutoff"]
    if "is_spread_only_exec" in locals():
        state.is_spread_only_exec = locals()["is_spread_only_exec"]
    if "lot_beside_p" in locals():
        state.lot_beside_p = locals()["lot_beside_p"]
    if "lot_rr_str" in locals():
        state.lot_rr_str = locals()["lot_rr_str"]
    if "lot_str" in locals():
        state.lot_str = locals()["lot_str"]
    if "lot_sz" in locals():
        state.lot_sz = locals()["lot_sz"]
    if "ls" in locals():
        state.ls = locals()["ls"]
    if "max_loss" in locals():
        state.max_loss = locals()["max_loss"]
    if "no_chase_inline" in locals():
        state.no_chase_inline = locals()["no_chase_inline"]
    if "no_chase_val" in locals():
        state.no_chase_val = locals()["no_chase_val"]
    if "now_dt" in locals():
        state.now_dt = locals()["now_dt"]
    if "opt_cmp" in locals():
        state.opt_cmp = locals()["opt_cmp"]
    if "plan_str" in locals():
        state.plan_str = locals()["plan_str"]
    if "pref_veh" in locals():
        state.pref_veh = locals()["pref_veh"]
    if "rr" in locals():
        state.rr = locals()["rr"]
    if "sl" in locals():
        state.sl = locals()["sl"]
    if "spot_ref" in locals():
        state.spot_ref = locals()["spot_ref"]
    if "tgt2" in locals():
        state.tgt2 = locals()["tgt2"]
    if "tgt2_str" in locals():
        state.tgt2_str = locals()["tgt2_str"]
    if "tgt3_str" in locals():
        state.tgt3_str = locals()["tgt3_str"]
    if "wait_rule" in locals():
        state.wait_rule = locals()["wait_rule"]
    if "wait_str" in locals():
        state.wait_str = locals()["wait_str"]
    return None
