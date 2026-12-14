"""
bot/cards/auto_alert_plan_options_a.py — Option plan trade card geometry & entry setup (Part 1).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from market.instruments import format_strike
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _aa_render_option_plan_a(state: Any) -> Optional[str]:
    alert = state.alert
    actionable_plan = state.actionable_plan
    is_primed = state.is_primed
    m_e = state.m_e
    act_raw = str(actionable_plan.get("action", "BUY"))
    act = (
        act_raw.replace("_MOMENTUM", "")
        .replace("BUY_CALL", "BUY CE")
        .replace("BUY_PUT", "BUY PE")
        .replace("_", " ")
        .strip()
    )
    opt_type_hint = getattr(alert, "option_type", None) or actionable_plan.get("option_type", "")
    raw_contract = actionable_plan.get("contract") or getattr(alert, "contract_symbol", None)
    inst = templates_facade().format_contract_display(
        raw_contract
        or (
            f"{alert.symbol} {format_strike(getattr(alert, 'strike', 0))} {opt_type_hint}".strip()
            if getattr(alert, "strike", None)
            else alert.symbol
        )
    )
    # Deduplicate option type from action verb if contract display already has it
    # e.g., act="BUY PE", inst="BSE 3200 PE" -> act="BUY", inst="BSE 3200 PE"
    inst_u = inst.upper()
    if any(tok in inst_u for tok in (" CE", " PE", "CE", "PE")) and any(
        tok in act.upper() for tok in (" CE", " PE")
    ):
        act = re.sub(r"\b(CE|PE)\b", "", act, flags=re.IGNORECASE).strip()
        act = re.sub(r"\s+", " ", act)
    if "SPREAD" in inst_u and "SPREAD" in act.upper():
        act = re.sub(
            r"\b(?:BEAR|BULL)?\s*(?:PUT|CALL)?\s*SPREAD\b", "", act, flags=re.IGNORECASE
        ).strip()
        act = "BUY" if not act else act

    # If action is labelled as SPREAD but a hedge plan box is rendered below,
    # the primary top ticket represents the single option contract (Naked Leg).
    # Normalize action verb to BUY, resolve instrument to the single contract,
    # and attach a clear reference to the attached Defined-Risk Spread below.
    spread_ref_inline = ""
    resolved_hp = templates_facade()._resolve_renderable_hedge_plan(actionable_plan, alert)
    has_hedge_box = bool(resolved_hp)
    pref_veh = actionable_plan.get("preferred_vehicle") or getattr(alert, "preferred_vehicle", "")
    exec_mandate_chk = actionable_plan.get("execution_style_mandate") or (
        alert.metrics.get("execution_style_mandate")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if has_hedge_box:
        if "SPREAD" in act.upper():
            act = "BUY"
        if "SPREAD" in inst.upper() or "/" in inst:
            naked_sym = getattr(alert, "contract_symbol", None)
            if not naked_sym or "SPREAD" in str(naked_sym).upper():
                strk = format_strike(getattr(alert, "strike", 0))
                if strk and opt_type_hint:
                    naked_sym = f"{alert.symbol} {strk} {opt_type_hint}"
            if naked_sym and "SPREAD" not in str(naked_sym).upper():
                inst = templates_facade().format_contract_display(naked_sym)
                inst_u = inst.upper()
        pref_veh = resolved_hp.get("preferred_vehicle", "") if isinstance(resolved_hp, dict) else ""
        if not pref_veh:
            pref_veh = actionable_plan.get("preferred_vehicle") or getattr(
                alert, "preferred_vehicle", ""
            )
        if exec_mandate_chk == "HEDGED_SPREAD_MANDATORY" or (
            getattr(alert, "preferred_vehicle", "") == "SPREAD_ONLY"
        ):
            if not (isinstance(resolved_hp, dict) and resolved_hp.get("is_poor_rr")):
                pref_veh = "SPREAD_ONLY"
        if isinstance(resolved_hp, dict) and resolved_hp.get("is_poor_rr"):
            if pref_veh == "SPREAD_ONLY":
                pref_veh = "NAKED_OPTION_OR_SPREAD"
        if pref_veh == "SPREAD_ONLY" and not is_primed:
            act = "EXECUTE HEDGED SPREAD"
            spread_ref_inline = " <b>[🛡️ HEDGED SPREAD MANDATED 👇 — DO NOT BUY NAKED]</b>"
        elif is_primed:
            act = "📡 RADAR WATCH"
            spread_ref_inline = " <b>[⚠️ WATCHLIST RADAR — DO NOT ENTER PREMATURELY]</b>"
        elif pref_veh in ("HEDGED_SPREAD", "RATIO_SPREAD_1X2"):
            spread_ref_inline = " <i>(Hedged Spread Preferred 👇)</i> [Naked Leg]"
        else:
            spread_ref_inline = " <i>(or Hedged Spread below 👇)</i> [Naked Leg]"
    elif is_primed:
        act = "📡 RADAR WATCH"
        spread_ref_inline = " <b>[⚠️ WATCHLIST RADAR — DO NOT ENTER PREMATURELY]</b>"
    elif exec_mandate_chk == "HEDGED_SPREAD_MANDATORY":
        act = "EXECUTE HEDGED SPREAD"
        spread_ref_inline = " <b>[🛡️ HEDGED SPREAD MANDATED — CONVERT TO VERTICAL OR 50% SIZE]</b>"
    elif "SPREAD" in act.upper() and any(tok in inst_u for tok in (" CE", " PE", "CE", "PE")):
        act = "BUY"

    entry = (
        actionable_plan.get("recommended_entry")
        or actionable_plan.get("entry_range")
        or f"₹{alert.ltp:.1f}"
    )
    # Extract clean limit range if entry contains embedded pullback note (e.g. "₹4.65 (OTE Pullback: ₹4.4 – ₹4.7)")
    m_ote = re.search(r"\(OTE Pullback:\s*([^)]+)\)", str(entry), flags=re.IGNORECASE)
    if m_ote:
        entry = m_ote.group(1).strip()

    sl = actionable_plan.get("stop_loss", f"₹{getattr(alert, 'stop_loss', 0):.1f}")

    # Spot-leakage defense: if entry or SL is in underlying spot units, rescue from option_plan
    opt_p = actionable_plan.get("option_plan") or {}
    spot_val = float(
        getattr(alert, "underlying_spot", 0)
        or (actionable_plan.get("option_plan") or {}).get("spot")
        or 0
    )
    if spot_val <= 0 and getattr(alert, "ltp", 0) > 0 and getattr(alert, "strike", 0):
        if abs(alert.ltp - alert.strike) / alert.strike < 0.25:
            spot_val = float(alert.ltp)

    try:
        m_e_val = float(re.findall(r"[\d,]+(?:\.\d+)?", str(entry))[0].replace(",", ""))
    except Exception:
        m_e_val = 0.0

    is_entry_spot = bool(spot_val > 0 and m_e_val > (spot_val * 0.35))
    if is_entry_spot:
        prem_entry = (opt_p.get("entry_premium") if isinstance(opt_p, dict) else None) or getattr(
            alert, "option_premium", None
        )
        sl_prem = (
            (opt_p.get("sl_premium") or opt_p.get("stop_loss")) if isinstance(opt_p, dict) else None
        )
        # If option_plan is missing or lacks premiums, dynamically resolve via option_resolver
        if (not prem_entry or float(prem_entry) <= 0) and spot_val > 0:
            try:
                from engine.option_resolver import resolve_option_contract
                from engine.alert_identity import canonical_alert_symbol

                clean_s = canonical_alert_symbol(getattr(alert, "symbol", ""))
                dyn_sl = None
                try:
                    m_s_raw = re.findall(r"[\d,]+(?:\.\d+)?", str(sl))
                    if m_s_raw:
                        dyn_sl = float(m_s_raw[0].replace(",", ""))
                except Exception:
                    dyn_sl = None
                res = resolve_option_contract(
                    symbol=clean_s,
                    spot=spot_val,
                    direction=getattr(alert, "direction", "BULLISH"),
                    underlying_sl=dyn_sl,
                    strike_tier="ATM",
                )
                if res and getattr(res, "entry_premium", 0) > 0:
                    prem_entry = res.entry_premium
                    sl_prem = res.sl_premium
                    if isinstance(opt_p, dict):
                        opt_p.update(res.as_dict())
            except Exception as e_dyn:
                logger.debug(f"[bot.alert_templates] Dynamic option rescue non-fatal: {e_dyn}")

        if prem_entry and float(prem_entry) > 0:
            p_e = float(prem_entry)
            entry = f"₹{p_e:,.2f}"
        if sl_prem and float(sl_prem) > 0:
            sl = f"₹{float(sl_prem):,.2f}"

    # Resolve numerical entry value for monotonicity, Risk/lot, and R:R.
    # For OTE bracket strings like "₹745.0 – ₹787.7", anchor on live/plan premium inside the
    # bracket (or bracket midpoint) rather than the extreme bottom edge which inflates R:R.
    entry_val = None
    try:
        _e_nums = [
            float(x.replace(",", "")) for x in re.findall(r"₹?\s*([\d,]+(?:\.\d+)?)", str(entry))
        ]
        if len(_e_nums) >= 2:
            lo_e, hi_e = min(_e_nums[0], _e_nums[1]), max(_e_nums[0], _e_nums[1])
            _trig_e = float(getattr(alert, "trigger_level", None) or 0.0)
            if _trig_e > 0 and lo_e <= _trig_e <= hi_e:
                entry_val = _trig_e
            else:
                _anchor_e = float(
                    getattr(alert, "option_premium", None)
                    or _trig_e
                    or getattr(alert, "ltp", 0.0)
                    or 0.0
                )
                if lo_e * 0.98 <= _anchor_e <= hi_e * 1.02:
                    entry_val = _anchor_e
                else:
                    entry_val = round((lo_e + hi_e) / 2.0, 2)
        elif len(_e_nums) == 1:
            entry_val = _e_nums[0]
    except Exception:
        entry_val = None

    # Strictly Monotonic Target Resolution (Enforces T1 < T2 for option buys)
    t1_disp, t2_disp, t3_disp = templates_facade()._resolve_monotonic_display_targets(
        actionable_plan=actionable_plan,
        alert=alert,
        entry_val=entry_val,
        is_short=False,
        currency_symbol="₹",
    )
    tgt = (
        t1_disp
        or actionable_plan.get("target_1")
        or actionable_plan.get("target")
        or f"₹{getattr(alert, 'target_level', 0):.1f}"
    )
    tgt2 = t2_disp
    tgt3 = (
        t3_disp
        or actionable_plan.get("target_3")
        or actionable_plan.get("runner")
        or actionable_plan.get("runner_target")
    )

    # Dynamic mathematical R:R calculation from levels (reuse range-aware entry_val)
    calc_rr = None
    try:
        ve = entry_val
        if ve is None:
            m_e = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(entry))
            ve = float(m_e.group(1).replace(",", "")) if m_e else None
        m_s = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(sl))
        m_t = re.search(r"₹?\s*([\d,]+(?:\.\d+)?)", str(tgt))
        if ve and m_s and m_t:
            vs = float(m_s.group(1).replace(",", ""))
            vt = float(m_t.group(1).replace(",", ""))
            risk_amt = abs(ve - vs)
            reward_amt = abs(vt - ve)
            if risk_amt > 0.01:
                calc_rr = f"1:{round(reward_amt / risk_amt, 1)}"
    except Exception:
        calc_rr = None

    rr = calc_rr or actionable_plan.get("risk_reward", "1:3.0")

    ev_val = None
    if isinstance(getattr(alert, "metrics", None), dict):
        ev_val = alert.metrics.get("expected_value_r")
        if ev_val is None and isinstance(alert.metrics.get("predatory_pipeline"), dict):
            ev_val = alert.metrics["predatory_pipeline"].get("expected_value_r")
    if ev_val is None and isinstance(actionable_plan, dict):
        ev_val = actionable_plan.get("expected_value_r")
    ev_str = ""
    if ev_val is not None:
        from engine.alert_view_model import format_signed_ev_r

        ev_fmt = format_signed_ev_r(ev_val)
        if ev_fmt:
            ev_str = f" | 🧠 <b>EV:</b> <b>{ev_fmt}</b>"

    opt_cmp = getattr(alert, "option_premium", None)
    if opt_cmp is None and isinstance(opt_p, dict):
        opt_cmp = opt_p.get("entry_premium")
    # Validate Scale Separation Invariant: opt_cmp MUST NOT be the spot price
    if opt_cmp is not None and spot_val > 0 and opt_cmp >= (spot_val * 0.35):
        opt_cmp = None
    if opt_cmp is None:
        cand_ltp = getattr(alert, "ltp", None)
        if (
            cand_ltp is not None
            and (spot_val <= 0 or cand_ltp < (spot_val * 0.35))
            and (entry_val is None or cand_ltp < max(500.0, entry_val * 4.0))
        ):
            opt_cmp = cand_ltp

    opt_cmp_match = (
        entry_val is not None and opt_cmp is not None and abs(opt_cmp - entry_val) <= 0.25
    )
    opt_cmp_str = (
        f" (Opt CMP: ₹{opt_cmp:,.2f})"
        if (
            opt_cmp
            and opt_cmp > 0
            and "Option Premium" not in str(entry)
            and f"₹{opt_cmp:.1f}" not in str(entry)
            and f"₹{opt_cmp:,.2f}" not in str(entry)
            and not opt_cmp_match
        )
        else ""
    )
    spot_ref = (
        f" (Spot: ₹{float(str(alert.underlying_spot).replace('₹', '').replace(',', '')):,.2f})"
        if getattr(alert, "underlying_spot", None)
        else ""
    )
    exp_date = (
        getattr(alert, "expiry_date", None)
        or actionable_plan.get("expiry")
        or getattr(alert, "expiry", None)
    )
    exp_type = getattr(alert, "expiry_type", None) or actionable_plan.get("expiry_type")
    dte = getattr(alert, "dte", None) or actionable_plan.get("dte")
    exp_info = templates_facade().resolve_expiry_cycle(
        contract=raw_contract or inst,
        expiry_date=exp_date,
        expiry_type=exp_type,
        dte=dte,
        underlying=getattr(alert, "symbol", "NIFTY"),
    )
    exp_line = f"• <b>Expiry:</b> ⏳ {exp_info['badge']}\n" if exp_info.get("badge") else ""
    tgt2_str = f" | <b>T2:</b> <code>{tgt2}</code>" if (tgt2 and tgt2 != tgt) else ""
    tgt3_str = (
        f" | <b>T3 (Runner):</b> <code>{tgt3}</code>" if (tgt3 and tgt3 not in (tgt, tgt2)) else ""
    )
    wait_rule = actionable_plan.get("when_to_wait")
    friday_warn = actionable_plan.get("friday_weekend_warning")
    warn_str = f"\n• {friday_warn}" if friday_warn else ""

    # Late session clock warning (between canonical square-off cutoff and segment close)
    if "act" in locals():
        state.act = locals()["act"]
    if "act_raw" in locals():
        state.act_raw = locals()["act_raw"]
    if "actionable_plan" in locals():
        state.actionable_plan = locals()["actionable_plan"]
    if "cand_ltp" in locals():
        state.cand_ltp = locals()["cand_ltp"]
    if "canonical_alert_symbol" in locals():
        state.canonical_alert_symbol = locals()["canonical_alert_symbol"]
    if "entry" in locals():
        state.entry = locals()["entry"]
    if "entry_val" in locals():
        state.entry_val = locals()["entry_val"]
    if "ev_str" in locals():
        state.ev_str = locals()["ev_str"]
    if "exp_date" in locals():
        state.exp_date = locals()["exp_date"]
    if "exp_line" in locals():
        state.exp_line = locals()["exp_line"]
    if "has_hedge_box" in locals():
        state.has_hedge_box = locals()["has_hedge_box"]
    if "inst" in locals():
        state.inst = locals()["inst"]
    if "inst_u" in locals():
        state.inst_u = locals()["inst_u"]
    if "is_primed" in locals():
        state.is_primed = locals()["is_primed"]
    if "m_t" in locals():
        state.m_t = locals()["m_t"]
    if "opt_cmp" in locals():
        state.opt_cmp = locals()["opt_cmp"]
    if "opt_cmp_str" in locals():
        state.opt_cmp_str = locals()["opt_cmp_str"]
    if "pref_veh" in locals():
        state.pref_veh = locals()["pref_veh"]
    if "raw_contract" in locals():
        state.raw_contract = locals()["raw_contract"]
    if "resolved_hp" in locals():
        state.resolved_hp = locals()["resolved_hp"]
    if "rr" in locals():
        state.rr = locals()["rr"]
    if "sl" in locals():
        state.sl = locals()["sl"]
    if "spot_ref" in locals():
        state.spot_ref = locals()["spot_ref"]
    if "spread_ref_inline" in locals():
        state.spread_ref_inline = locals()["spread_ref_inline"]
    if "t1_disp" in locals():
        state.t1_disp = locals()["t1_disp"]
    if "t2_disp" in locals():
        state.t2_disp = locals()["t2_disp"]
    if "t3_disp" in locals():
        state.t3_disp = locals()["t3_disp"]
    if "tgt" in locals():
        state.tgt = locals()["tgt"]
    if "tgt2" in locals():
        state.tgt2 = locals()["tgt2"]
    if "tgt2_str" in locals():
        state.tgt2_str = locals()["tgt2_str"]
    if "tgt3" in locals():
        state.tgt3 = locals()["tgt3"]
    if "tgt3_str" in locals():
        state.tgt3_str = locals()["tgt3_str"]
    if "vt" in locals():
        state.vt = locals()["vt"]
    if "wait_rule" in locals():
        state.wait_rule = locals()["wait_rule"]
    if "warn_str" in locals():
        state.warn_str = locals()["warn_str"]
    return None
