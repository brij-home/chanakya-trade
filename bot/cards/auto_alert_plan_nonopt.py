"""
bot/cards/auto_alert_plan_nonopt.py — MCX, CDS, Crypto & Equity non-option trade plan formatter.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _aa_render_non_option_plan(state: Any) -> Optional[str]:
    alert = state.alert
    act = state.act
    act_raw = state.act_raw
    actionable_plan = state.actionable_plan
    clean_wait = state.clean_wait
    comparator = state.comparator
    entry = state.entry
    entry_p = state.entry_p
    get_lot_size = state.get_lot_size
    has_letters = state.has_letters
    inst = state.inst
    inst_u = state.inst_u
    is_crypto_alert = state.is_crypto_alert
    lot_beside_p = state.lot_beside_p
    lot_rr_str = state.lot_rr_str
    lot_str = state.lot_str
    ls = state.ls
    m_t = state.m_t
    max_loss = state.max_loss
    no_chase_inline = state.no_chase_inline
    no_chase_val = state.no_chase_val
    now_dt = state.now_dt
    plan_str = state.plan_str
    rr = state.rr
    sl = state.sl
    t1_disp = state.t1_disp
    t1_num = state.t1_num
    t1_raw = state.t1_raw
    t2_disp = state.t2_disp
    t3_disp = state.t3_disp
    tgt2 = state.tgt2
    tgt2_str = state.tgt2_str
    tgt3 = state.tgt3
    tgt3_str = state.tgt3_str
    wait_rule = state.wait_rule
    wait_str = state.wait_str
    if (
        getattr(alert, "exchange", "") == "MCX"
        or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
    ):
        from market.options import format_readable_option_symbol

        pref_vehicle = actionable_plan.get("preferred_vehicle")
        is_opt_first = (
            pref_vehicle == "DEFINED_RISK_OPTION"
            or getattr(alert, "derivative_type", "") == "OPT"
            or "CE" in actionable_plan.get("action", "")
            or "PE" in actionable_plan.get("action", "")
        )

        act_raw = str(actionable_plan.get("action", "BUY_FUTURES"))
        if act_raw in ("SELL_SHORT_FUTURES", "SELL_SHORT"):
            act = "SHORT FUT"
        elif act_raw in ("BUY_FUTURES", "BUY_FUT"):
            act = "BUY FUT"
        else:
            act = act_raw

        inst = actionable_plan.get("contract", f"MCX:{alert.symbol}")
        # Clean display name for contract if not already formatted
        if ("CE" in inst or "PE" in inst) and "(" not in inst:
            inst = format_readable_option_symbol(inst)
        elif not is_opt_first:
            # Strip redundant exchange prefix for futures contract display (e.g. MCX:NATURALGAS -> NATURALGAS)
            inst = re.sub(r"^MCX:", "", inst, flags=re.IGNORECASE)

        # Deduplicate option type from action verb if contract already specifies it
        # e.g., act="BUY_CE", inst="CRUDEOIL 8750 CE (16 Oct)" -> act="BUY"
        inst_u = inst.upper()
        if any(tok in inst_u for tok in (" CE", " PE", "CE", "PE")) and any(
            tok in act.upper() for tok in ("_CE", "_PE", " CE", " PE")
        ):
            act = re.sub(r"[_\s]*(?:CE|PE)\b", "", act, flags=re.IGNORECASE).strip()
            act = re.sub(r"\s+", " ", act)

        entry = actionable_plan.get("entry_range", f"₹{alert.ltp:,.1f}")
        entry_mcx_num = None
        if getattr(alert, "ltp", None) and float(alert.ltp) > 0:
            entry_mcx_num = float(alert.ltp)
        else:
            m_nums = re.findall(r"[\d,]+(?:\.\d+)?", str(entry))
            if len(m_nums) >= 2:
                try:
                    entry_mcx_num = (
                        float(m_nums[0].replace(",", "")) + float(m_nums[1].replace(",", ""))
                    ) / 2.0
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )
            elif len(m_nums) == 1:
                try:
                    entry_mcx_num = float(m_nums[0].replace(",", ""))
                except Exception as e_suppressed:
                    logger.debug(
                        f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                    )

        sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0):,.1f}")
        sl_mcx_num = None
        m_sl = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(sl))
        if m_sl:
            try:
                sl_mcx_num = float(m_sl.group(1).replace(",", ""))
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        lot = actionable_plan.get("lot_size", "")
        lot_num = None
        if lot:
            try:
                lot_num = float(lot)
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        is_short_mcx = not is_opt_first and (
            str(act).startswith("SELL")
            or str(act).startswith("SHORT")
            or str(getattr(alert, "direction", "")).upper() in ("BEARISH", "SHORT")
        )

        sl_pts = abs(sl_mcx_num - entry_mcx_num) if (sl_mcx_num and entry_mcx_num) else 0.0
        sl_diff_sign = "+" if is_short_mcx else "-"
        t_diff_sign = "-" if is_short_mcx else "+"

        sl_meta = ""
        if sl_pts > 0:
            if lot_num:
                sl_cash = round(sl_pts * lot_num, 0)
                sl_meta = f" ({sl_diff_sign}{sl_pts:,.1f} pts | Risk: ₹{sl_cash:,.0f}/lot)"
            else:
                sl_meta = f" ({sl_diff_sign}{sl_pts:,.1f} pts)"

        t1_disp, t2_disp, t3_disp = templates_facade()._resolve_monotonic_display_targets(
            actionable_plan=actionable_plan,
            alert=alert,
            entry_val=entry_mcx_num,
            is_short=is_short_mcx,
            currency_symbol="₹",
        )
        tgt1 = (
            t1_disp
            or actionable_plan.get("target_1")
            or actionable_plan.get("target")
            or f"₹{getattr(alert, 'target_level', 0):,.1f}"
        )
        tgt2 = t2_disp
        tgt3 = t3_disp or actionable_plan.get("target_3") or actionable_plan.get("runner")

        def _format_mcx_target_meta(t_str: str) -> str:
            if not t_str or not entry_mcx_num:
                return ""
            m_t = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(t_str))
            if not m_t:
                return ""
            try:
                t_val = float(m_t.group(1).replace(",", ""))
                d_pts = abs(t_val - entry_mcx_num)
                if d_pts <= 0.01:
                    return ""
                rr_val = round(d_pts / sl_pts, 1) if sl_pts > 0 else None
                rr_txt = f" | {rr_val:.1f}R" if rr_val else ""
                return f" ({t_diff_sign}{d_pts:,.1f} pts{rr_txt})"
            except Exception:
                return ""

        tgt1_meta = _format_mcx_target_meta(tgt1)
        tgt2_meta = _format_mcx_target_meta(tgt2) if tgt2 else ""
        tgt3_meta = _format_mcx_target_meta(tgt3) if tgt3 else ""

        rr = actionable_plan.get("risk_reward", "1:2.4")
        lot_beside_p = f" (Lot: {lot})" if lot else ""
        lot_str = f" | Lot: {lot}" if lot else ""
        lot_rr_str = lot_str if not lot_beside_p else ""
        tgt2_str = (
            f" | <b>T2:</b> <code>{tgt2}</code>{tgt2_meta}" if (tgt2 and tgt2 != tgt1) else ""
        )
        tgt3_str = (
            f" | <b>T3 (Runner):</b> <code>{tgt3}</code>{tgt3_meta}"
            if (tgt3 and tgt3 not in (tgt1, tgt2))
            else ""
        )
        rule = actionable_plan.get("profit_rule", "Book 50% at T1, trail stop to cost.")
        confluence = actionable_plan.get("setup_confluence")

        sniper_plan = actionable_plan.get("sniper_plan") or (
            alert.metrics.get("sniper_plan")
            if isinstance(getattr(alert, "metrics", None), dict)
            else None
        )
        sniper_str = ""
        if sniper_plan and isinstance(sniper_plan, dict):
            ote_z = (
                sniper_plan.get("optimal_entry_zone")
                or f"₹{sniper_plan.get('entry_zone_min', 0):,.1f} – ₹{sniper_plan.get('entry_zone_max', 0):,.1f}"
            )
            ts = sniper_plan.get("time_stop_minutes", 25)
            sniper_str = f"\n🎯 <b>Sniper OTE Bracket:</b> <code>{ote_z}</code> (Time-Stop: {ts}m)"

        if confluence:
            if sniper_str:
                # Deduplicate Sniper OTE if separate sniper bracket line is rendered
                confluence = re.sub(r"\s*\+\s*Sniper OTE[^+]+", "", confluence, flags=re.IGNORECASE)
                confluence = re.sub(
                    r"Sniper OTE[^+]+\+\s*", "", confluence, flags=re.IGNORECASE
                ).strip()
            # Deduplicate candlestick jargon
            if "Shooting Star" in confluence and "Bearish Pin Bar" in confluence:
                confluence = confluence.replace(
                    "Shooting Star / Rejection Wick + Confirmed: Bearish Pin Bar",
                    "Confirmed: Bearish Pin Bar / Rejection Wick",
                )
        confluence_str = f"\n🔬 <b>Confluence:</b> <i>{confluence}</i>" if confluence else ""

        # Late session clock warning for MCX (post 22:45 IST until broker MIS square-off at 23:15 IST)
        mcx_clock_warn = ""
        now_dt = datetime.now(IST)
        t_hour, t_min = now_dt.hour, now_dt.minute
        ts_raw = getattr(alert, "triggered_at", None) or getattr(alert, "created_at", None)
        if ts_raw:
            try:
                m_t = re.search(r"(\d{2}):(\d{2})(?::\d{2})?", str(ts_raw))
                if m_t:
                    t_hour, t_min = int(m_t.group(1)), int(m_t.group(2))
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

        if (t_hour == 22 and t_min >= 45) or (t_hour == 23 and t_min < 15):
            mins_to_mis = max(1, (23 * 60 + 15) - (t_hour * 60 + t_min))
            mcx_clock_warn = f"\n• ⚠️ <b>LATE-SESSION CLOCK OVERRUN:</b> <i><{mins_to_mis}m to broker MIS auto square-off (23:15 IST). Carry risk via defined-risk options only (NRML). Avoid fresh naked intraday futures.</i>"
        elif t_hour == 23 and t_min >= 15:
            mcx_clock_warn = "\n• ⚠️ <b>POST-MIS SESSION:</b> <i>Broker MIS intraday square-off elapsed (23:15 IST). NRML carry only.</i>"

        max_loss = actionable_plan.get("max_loss_capped")
        capped_risk_str = (
            f"\n🛡️ <b>Capped Max Risk:</b> ₹{max_loss:,.0f} per lot (Zero overnight gap risk)"
            if max_loss
            else ""
        )

        fut_ref = actionable_plan.get("futures_reference")
        fut_ref_str = ""
        if fut_ref and isinstance(fut_ref, dict):
            fut_sym = fut_ref.get("contract", f"MCX:{alert.symbol}")
            fut_p = fut_ref.get("entry", 0.0)
            fut_sl = fut_ref.get("stop_loss", 0.0)
            fut_ref_str = (
                f"\n📍 <b>Underlying Anchor:</b> <code>{fut_sym}</code> @ ₹{fut_p:,.1f} "
                f"(Invalidation: ₹{fut_sl:,.1f})"
            )

        no_chase_val = getattr(alert, "no_chase_boundary", None)
        no_chase_inline = ""
        if no_chase_val and float(no_chase_val) > 0:
            comparator = templates_facade().get_no_chase_comparator(alert, actionable_plan, act)
            no_chase_inline = (
                f" | 🛑 <b>No-Chase:</b> <i>{comparator} ₹{float(no_chase_val):,.1f}</i>"
            )

        wait_rule = actionable_plan.get("when_to_wait")
        wait_str = ""
        if wait_rule:
            if no_chase_inline and (
                "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
            ):
                clean_wait = re.sub(
                    r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                    "",
                    wait_rule,
                    flags=re.IGNORECASE,
                ).strip()
                has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
            else:
                wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"

        mini_alt = actionable_plan.get("mini_alternative")
        mini_str = ""
        if mini_alt and isinstance(mini_alt, dict):
            m_sym = str(mini_alt.get("symbol", "")).replace("MCX:", "")
            m_desc = mini_alt.get("description", "")
            m_lot = mini_alt.get("lot_size", "")
            u_sym = str(mini_alt.get("micro_symbol", "")).replace("MCX:", "")
            u_str = (
                f" / <code>{u_sym}</code> ({mini_alt.get('micro_lot_size', 1)} kg)" if u_sym else ""
            )
            mini_str = (
                f"\n🔹 <b>Retail Sizing:</b> <code>{m_sym}</code> ({m_desc} · Lot: {m_lot}){u_str}"
            )

        if is_opt_first:
            plan_str = (
                f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}\n"
                f"• <b>SL:</b> <code>{sl}</code>{sl_meta}\n"
                f"• <b>T1:</b> <code>{tgt1}</code>{tgt1_meta}{tgt2_str}{tgt3_str}\n"
                f"• <b>R:R:</b> <b>{rr}</b>{lot_rr_str}{no_chase_inline}"
                f"{capped_risk_str}"
                f"{confluence_str}"
                f"{fut_ref_str}"
                f"{mini_str}"
                f"{sniper_str}\n"
                f"• <b>Playbook:</b> <i>{rule}</i>"
                f"{wait_str}"
                f"{mcx_clock_warn}"
            )
        else:
            opt_alt = actionable_plan.get("option_alternative")
            opt_str = ""
            if opt_alt and isinstance(opt_alt, dict):
                raw_c = opt_alt.get("contract", "")
                readable_c = opt_alt.get("readable_contract") or format_readable_option_symbol(
                    raw_c,
                    strike=opt_alt.get("strike"),
                    option_type=opt_alt.get("option_type"),
                )
                alt_label = "Option Alternative"
                if actionable_plan.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY" or (
                    isinstance(getattr(alert, "metrics", None), dict)
                    and alert.metrics.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY"
                ):
                    alt_label = "Option Alternative (Naked Leg · Spread Recommended)"
                opt_str = (
                    f"\n🎯 <b>{alt_label}:</b> BUY <b>{readable_c}</b> @ ₹{opt_alt.get('ltp', 0):,.1f} "
                    f"(SL: ₹{opt_alt.get('stop_loss', 0):,.1f} | Tgt: ₹{opt_alt.get('target_1', 0):,.1f})"
                )
            plan_str = (
                f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}\n"
                f"• <b>SL:</b> <code>{sl}</code>{sl_meta}\n"
                f"• <b>T1:</b> <code>{tgt1}</code>{tgt1_meta}{tgt2_str}{tgt3_str}\n"
                f"• <b>R:R:</b> <b>{rr}</b>{lot_rr_str}{no_chase_inline}"
                f"{confluence_str}"
                f"{mini_str}"
                f"{sniper_str}\n"
                f"• <b>Playbook:</b> <i>{rule}</i>"
                f"{wait_str}"
                f"{opt_str}"
                f"{mcx_clock_warn}"
            )
    elif (
        getattr(alert, "exchange", "") == "CDS"
        or getattr(alert, "alert_type", "") == "CURRENCY_BREAKOUT"
    ):
        act = actionable_plan.get("action", "BUY_FUTURES").replace("_", " ")
        inst = actionable_plan.get("contract", f"CDS:{alert.symbol}")
        entry = actionable_plan.get("entry_range", f"₹{alert.ltp:.4f}")
        entry_cds_num = None
        m_cds = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(entry))
        if m_cds:
            try:
                entry_cds_num = float(m_cds.group(1).replace(",", ""))
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )
        is_short_cds = str(act).startswith("SELL") or str(
            getattr(alert, "direction", "")
        ).upper() in ("BEARISH", "SHORT")
        t1_disp, t2_disp, t3_disp = templates_facade()._resolve_monotonic_display_targets(
            actionable_plan=actionable_plan,
            alert=alert,
            entry_val=entry_cds_num,
            is_short=is_short_cds,
            currency_symbol="₹",
        )
        tgt1 = (
            t1_disp
            or actionable_plan.get("target_1")
            or actionable_plan.get("target")
            or f"₹{getattr(alert, 'target_level', 0):.4f}"
        )
        tgt2 = t2_disp
        tgt3 = t3_disp or actionable_plan.get("target_3") or actionable_plan.get("runner")
        sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0):.4f}")
        rr = actionable_plan.get("risk_reward", "1:2.2")
        lot = actionable_plan.get("lot_size", 1000)
        lot_beside_p = f" (Lot: {lot})" if lot else ""
        tgt2_str = f" | <b>T2:</b> <code>{tgt2}</code>" if (tgt2 and tgt2 != tgt1) else ""
        tgt3_str = (
            f" | <b>T3 (Runner):</b> <code>{tgt3}</code>"
            if (tgt3 and tgt3 not in (tgt1, tgt2))
            else ""
        )
        rule = actionable_plan.get("profit_rule", "Scale 50% at T1, move SL to entry.")
        no_chase_val = getattr(alert, "no_chase_boundary", None)
        no_chase_inline = ""
        if no_chase_val and float(no_chase_val) > 0:
            comparator = templates_facade().get_no_chase_comparator(alert, actionable_plan, act)
            no_chase_inline = (
                f" | 🛑 <b>No-Chase:</b> <i>{comparator} ₹{float(no_chase_val):.4f}</i>"
            )
        wait_rule = actionable_plan.get("when_to_wait")
        wait_str = ""
        if wait_rule:
            if no_chase_inline and (
                "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
            ):
                clean_wait = re.sub(
                    r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                    "",
                    wait_rule,
                    flags=re.IGNORECASE,
                ).strip()
                has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
            else:
                wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"
        plan_str = (
            f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>{lot_beside_p}\n"
            f"• <b>SL:</b> <code>{sl}</code>\n"
            f"• <b>T1:</b> <code>{tgt1}</code>{tgt2_str}{tgt3_str}\n"
            f"• <b>R:R:</b> <b>{rr}</b> | Lot: {lot}{no_chase_inline}\n"
            f"• <b>Playbook:</b> <i>{rule}</i>"
            f"{wait_str}"
        )
    elif is_crypto_alert:
        act = actionable_plan.get("action", "BUY_SPOT / LONG").replace("_", " ")
        raw_inst = getattr(alert, "symbol", "BTCUSDT")
        inst = re.sub(r"^CRYPTO:", "", raw_inst, flags=re.IGNORECASE)
        ltp = float(getattr(alert, "ltp", 0.0) or 0.0)
        entry = actionable_plan.get("entry_range", f"${ltp:,.2f}")
        is_short_crypto = str(act).startswith("SHORT") or str(act).startswith("SELL")
        t1_disp, t2_disp, t3_disp = templates_facade()._resolve_monotonic_display_targets(
            actionable_plan=actionable_plan,
            alert=alert,
            entry_val=ltp,
            is_short=is_short_crypto,
            currency_symbol="$",
        )
        tgt1 = t1_disp or f"${float(getattr(alert, 'target_level', 0.0) or 0.0):,.2f}"
        tgt2 = t2_disp
        tgt3 = t3_disp or actionable_plan.get("target_3") or actionable_plan.get("runner", "")
        sl = actionable_plan.get(
            "stop_loss", f"${float(getattr(alert, 'stop_loss', 0.0) or 0.0):,.2f}"
        )
        rr = actionable_plan.get("risk_reward", "1:2.5")
        tgt2_str = f" | <b>T2:</b> <code>{tgt2}</code>" if (tgt2 and tgt2 != tgt1) else ""
        tgt3_str = (
            f" | <b>T3 Runner:</b> <code>{tgt3}</code>"
            if (tgt3 and tgt3 not in (tgt1, tgt2))
            else ""
        )
        rule = actionable_plan.get("profit_rule", "Scale 50% at T1, trail stop on 20-EMA.")
        confluence = actionable_plan.get("setup_confluence") or "SMC Order Block + FVG Reclaim"
        no_chase_val = getattr(alert, "no_chase_boundary", None)
        no_chase_inline = ""
        if no_chase_val and float(no_chase_val) > 0:
            comparator = templates_facade().get_no_chase_comparator(alert, actionable_plan, act)
            no_chase_inline = (
                f" | 🛑 <b>No-Chase:</b> <i>{comparator} ${float(no_chase_val):,.2f}</i>"
            )
        wait_rule = actionable_plan.get("when_to_wait")
        wait_str = ""
        if wait_rule:
            if no_chase_inline and (
                "DO NOT CHASE" in wait_rule.upper() or "NO CHASE" in wait_rule.upper()
            ):
                clean_wait = re.sub(
                    r"^(?:DO NOT CHASE|NO CHASE).*?(?:\.(?!\d)|$)\s*",
                    "",
                    wait_rule,
                    flags=re.IGNORECASE,
                ).strip()
                has_letters = bool(re.search(r"[a-zA-Z]", clean_wait))
                wait_str = f"\n• <b>Discipline:</b> <i>{clean_wait}</i>" if has_letters else ""
            else:
                wait_str = f"\n• <b>Discipline:</b> <i>{wait_rule}</i>"
        plan_str = (
            f"• <b>Action:</b> {act} <b>{inst}</b> @ <code>{entry}</code>\n"
            f"• <b>SL:</b> <code>{sl}</code>{no_chase_inline}\n"
            f"• <b>T1:</b> <code>{tgt1}</code>{tgt2_str}{tgt3_str}\n"
            f"• <b>R:R:</b> <b>{rr}</b> | 24x7 Continuous Liquidity\n"
            f"• <b>Structure:</b> <i>{confluence}</i>\n"
            f"• <b>Playbook:</b> <i>{rule}</i>"
            f"{wait_str}"
        )
    else:
        # Equity / Index Trade Plan
        try:
            from engine.trade_plan import TradePlan, calculate_trade_plan

            tp = None
            stored_tp = actionable_plan.get("trade_plan") if actionable_plan else None
            if stored_tp and isinstance(stored_tp, dict):
                try:
                    tp = TradePlan(**stored_tp)
                except Exception:
                    from types import SimpleNamespace

                    d_tp = dict(stored_tp)
                    entry_p = float(d_tp.get("entry_price", alert.ltp or 0.0))
                    sl_p = float(
                        d_tp.get("invalidation_stop", getattr(alert, "stop_loss", 0.0) or 0.0)
                    )
                    t1_p = float(d_tp.get("target_1", getattr(alert, "target_level", 0.0) or 0.0))
                    t2_p = float(d_tp.get("target_2", t1_p))
                    stop_dist = float(d_tp.get("stop_distance_pts", abs(entry_p - sl_p)))
                    t1_dist = float(d_tp.get("t1_distance_pts", abs(t1_p - entry_p)))
                    t2_dist = float(d_tp.get("t2_distance_pts", abs(t2_p - entry_p)))
                    rr1 = float(d_tp.get("rr_t1", round(t1_dist / max(0.01, stop_dist), 2)))
                    rr2 = float(d_tp.get("rr_t2", round(t2_dist / max(0.01, stop_dist), 2)))
                    tp = SimpleNamespace(
                        direction=(
                            "LONG"
                            if str(d_tp.get("direction", alert.direction)).upper()
                            in ("LONG", "BULLISH", "BUY")
                            else "SHORT"
                        ),
                        entry_price=entry_p,
                        invalidation_stop=sl_p,
                        stop_distance_pts=stop_dist,
                        target_1=t1_p,
                        t1_distance_pts=t1_dist,
                        rr_t1=rr1,
                        target_2=t2_p,
                        t2_distance_pts=t2_dist,
                        rr_t2=rr2,
                        is_asymmetry_viable=bool(d_tp.get("is_asymmetry_viable", True)),
                        asymmetry_verdict=str(d_tp.get("asymmetry_verdict", "ACCEPTABLE")),
                        session_overrun_risk=bool(d_tp.get("session_overrun_risk", False)),
                        session_clock_note=str(d_tp.get("session_clock_note", "")),
                    )

            if (
                not tp
                and actionable_plan
                and (actionable_plan.get("recommended_entry") or actionable_plan.get("entry_range"))
                and actionable_plan.get("stop_loss")
                and (actionable_plan.get("target_1") or actionable_plan.get("target"))
            ):
                from types import SimpleNamespace
                import re as _re

                entry_raw = (
                    actionable_plan.get("recommended_entry")
                    or actionable_plan.get("entry_range")
                    or alert.ltp
                )
                sl_raw = actionable_plan.get("stop_loss") or getattr(alert, "stop_loss", 0.0)
                t1_raw = (
                    actionable_plan.get("target_1")
                    or actionable_plan.get("target")
                    or getattr(alert, "target_level", 0.0)
                )
                t2_raw = actionable_plan.get("target_2") or t1_raw

                def _extract_p(v, default):
                    if v is None:
                        return float(default)
                    m = _re.search(r"[\d,]+(?:\.\d+)?", str(v))
                    return float(m.group(0).replace(",", "")) if m else float(default)

                e_num = _extract_p(entry_raw, alert.ltp or 0.0)
                s_num = _extract_p(sl_raw, 0.0)
                t1_num = _extract_p(t1_raw, 0.0)
                t2_num = _extract_p(t2_raw, t1_num)
                stop_d = abs(e_num - s_num)
                t1_d = abs(t1_num - e_num)
                t2_d = abs(t2_num - e_num)
                rr1_calc = round(t1_d / max(0.01, stop_d), 2)
                rr2_calc = round(t2_d / max(0.01, stop_d), 2)
                p_dir = (
                    "LONG"
                    if str(actionable_plan.get("action", alert.direction)).upper()
                    in ("LONG", "BULLISH", "BUY")
                    else "SHORT"
                )
                asym_v_raw = actionable_plan.get("asymmetry_verdict") or (
                    alert.metrics.get("asymmetry_verdict")
                    if isinstance(getattr(alert, "metrics", None), dict)
                    else None
                )
                is_asym_v_raw = actionable_plan.get("is_asymmetry_viable")
                if is_asym_v_raw is None and isinstance(getattr(alert, "metrics", None), dict):
                    is_asym_v_raw = alert.metrics.get("is_asymmetry_viable")
                if is_asym_v_raw is None:
                    is_asym_v_raw = bool(rr2_calc >= 1.8)

                tp = SimpleNamespace(
                    direction=p_dir,
                    entry_price=e_num,
                    invalidation_stop=s_num,
                    stop_distance_pts=stop_d,
                    target_1=t1_num,
                    t1_distance_pts=t1_d,
                    rr_t1=rr1_calc,
                    target_2=t2_num,
                    t2_distance_pts=t2_d,
                    rr_t2=rr2_calc,
                    is_asymmetry_viable=bool(is_asym_v_raw),
                    asymmetry_verdict=str(
                        asym_v_raw or ("ACCEPTABLE" if is_asym_v_raw else "POOR_ASYMMETRY_REJECTED")
                    ),
                    session_overrun_risk=False,
                    session_clock_note="",
                )

            if not tp:
                clean_spot = 0.0
                raw_spot = getattr(alert, "underlying_spot", None) or getattr(alert, "ltp", None)
                if raw_spot is not None:
                    try:
                        import re as _re

                        m_sp = _re.search(r"[\d,]+(?:\.\d+)?", str(raw_spot))
                        if m_sp:
                            clean_spot = float(m_sp.group(0).replace(",", ""))
                    except Exception:
                        clean_spot = 0.0

                tp = calculate_trade_plan(
                    alert.symbol,
                    direction=getattr(alert, "direction", "BULLISH"),
                    spot=clean_spot,
                    timeframe=getattr(alert, "time_horizon", "INTRADAY"),
                    exchange=getattr(alert, "exchange", "NSE"),
                    has_active_blast=(getattr(alert, "alert_type", "") == "GAMMA_BLAST"),
                )

            if tp and tp.invalidation_stop > 0:
                asym_icon = "✅" if tp.is_asymmetry_viable else "⚠️"
                action = "BUY" if tp.direction == "LONG" else "SELL"
                sl_diff_sign = "-" if tp.direction == "LONG" else "+"
                t_diff_sign = "+" if tp.direction == "LONG" else "-"
                overrun_warn = (
                    f" (⚠️ <i>{tp.session_clock_note}</i>)" if tp.session_overrun_risk else ""
                )

                no_chase_val = getattr(alert, "no_chase_boundary", None)
                no_chase_inline = ""
                if no_chase_val and float(no_chase_val) > 0:
                    comparator = templates_facade().get_no_chase_comparator(
                        alert, actionable_plan, action
                    )
                    no_chase_inline = (
                        f" | 🛑 <b>No-Chase:</b> <i>{comparator} ₹{float(no_chase_val):,.1f}</i>"
                    )

                runner_pts = round(
                    tp.entry_price + (tp.stop_distance_pts * 4.0)
                    if tp.direction == "LONG"
                    else tp.entry_price - (tp.stop_distance_pts * 4.0),
                    1,
                )
                runner_eq_str = (
                    f" | <b>T3 (Runner):</b> <code>₹{runner_pts:,.1f}</code> (<b>+4.0R</b>)"
                    if runner_pts > 0
                    else ""
                )

                eq_lot = getattr(alert, "lot_size", None)
                if not eq_lot:
                    try:
                        from engine.position_sizer import get_lot_size

                        ls = get_lot_size(getattr(alert, "symbol", ""))
                        if ls and ls > 1:
                            eq_lot = ls
                    except Exception:
                        eq_lot = None
                lot_beside_p = f" (Lot: {eq_lot})" if eq_lot else ""

                asym_labels = {
                    "OPPOSING_ZONE_COLLISION_REJECTED": "Capped by Overhead Supply",
                    "POOR_ASYMMETRY_REJECTED": "Sub-optimal R:R (<1.8R)",
                    "INVALID_GEOMETRY_REJECTED": "Invalid Geometry",
                    "EXCELLENT_ASYMMETRY": "High Asymmetry",
                    "ACCEPTABLE": "Viable Asymmetry",
                }
                asym_desc = asym_labels.get(
                    tp.asymmetry_verdict,
                    tp.asymmetry_verdict.replace("_", " ").title() if tp.asymmetry_verdict else "",
                )
                asym_verdict_str = f" ({asym_desc})" if asym_desc else ""

                plan_str = (
                    f"• <b>Action:</b> {action} @ <code>₹{tp.entry_price:,.1f}</code>{lot_beside_p}\n"
                    f"• <b>SL:</b> <code>₹{tp.invalidation_stop:,.1f}</code> ({sl_diff_sign}{tp.stop_distance_pts:,.1f} pts)\n"
                    f"• <b>T1:</b> <code>₹{tp.target_1:,.1f}</code> ({t_diff_sign}{tp.t1_distance_pts:,.1f} pts | <b>{tp.rr_t1:.1f}R</b>)\n"
                    f"• <b>T2:</b> <code>₹{tp.target_2:,.1f}</code> ({t_diff_sign}{tp.t2_distance_pts:,.1f} pts | <b>{tp.rr_t2:.1f}R</b>){runner_eq_str}{overrun_warn}\n"
                    f"• <b>R:R:</b> {asym_icon} <b>{tp.rr_t2:.1f}R{asym_verdict_str}</b>{no_chase_inline}"
                )
        except Exception as e_suppressed:
            logger.debug(f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}")

        if not plan_str and actionable_plan:
            action = actionable_plan.get("action", "BUY")
            entry = actionable_plan.get("recommended_entry") or actionable_plan.get(
                "entry_range", f"₹{alert.ltp}"
            )
            target = actionable_plan.get("target", f"₹{getattr(alert, 'target_level', 0)}")
            sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0)}")
            plan_str = f"• <b>Action:</b> {action} @ <code>{entry}</code>\n• <b>T1:</b> <code>{target}</code> | 🛑 <b>SL:</b> <code>{sl}</code>"
    if "actionable_plan" in locals():
        state.actionable_plan = locals()["actionable_plan"]
    if "get_lot_size" in locals():
        state.get_lot_size = locals()["get_lot_size"]
    if "inst" in locals():
        state.inst = locals()["inst"]
    if "ls" in locals():
        state.ls = locals()["ls"]
    if "plan_str" in locals():
        state.plan_str = locals()["plan_str"]
    return None
