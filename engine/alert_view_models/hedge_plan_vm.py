"""
engine/alert_view_models/hedge_plan_vm.py — Monotonic target clamping, spread leg formatting, and hedge plan resolution.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from market.instruments import format_strike

logger = logging.getLogger("bot.alert_templates")
from engine.alert_view_models.formatting import format_contract_display


def _resolve_monotonic_display_targets(
    actionable_plan: dict[str, Any],
    alert: Any = None,
    entry_val: Optional[float] = None,
    is_short: bool = False,
    currency_symbol: str = "₹",
) -> tuple[str, str, str]:
    """
    Guarantees strictly monotonic target display formatting:
      - Long / Option Buying: T1 < T2 < T3 (Runner)
      - Short: T1 > T2 > T3 (Runner)
    Pulls candidate targets from actionable_plan, alert, and option_plan,
    deduplicates, sorts monotonically, and returns (t1_str, t2_str, t3_str).
    Eliminates display inversions caused by key ambiguity or runner target aliases.
    """
    candidates: list[float] = []
    ap = actionable_plan if isinstance(actionable_plan, dict) else {}
    opt_p = ap.get("option_plan") if isinstance(ap.get("option_plan"), dict) else {}

    # Target sources grouped per tier slot (prevents conflicting T2 aliases from pushing T3 out)
    t1_slot = [
        ap.get("target_1"),
        opt_p.get("t1_premium"),
        opt_p.get("target_1"),
        ap.get("target"),
        getattr(alert, "target_level", None),
    ]
    t2_slot = [ap.get("target_2"), opt_p.get("t2_premium"), opt_p.get("target_2")]
    t3_slot = [
        ap.get("target_3"),
        ap.get("target_moonshot"),
        ap.get("runner_target"),
        opt_p.get("t3_premium"),
        opt_p.get("target_3"),
    ]

    is_opt = (
        "OPTION" in str(ap.get("instrument_type", "")).upper()
        or any(k in str(ap.get("contract", "")).upper() for k in ("CE", "PE"))
        or (alert and getattr(alert, "option_type", None))
        or str(getattr(alert, "segment", "")).upper() in ("NFO", "FNO_STOCK", "FNO_INDEX")
    )
    s_val = None
    if is_opt and entry_val and entry_val > 0:
        u_spot = getattr(alert, "underlying_spot", None) or ap.get("underlying_spot")
        if u_spot:
            try:
                s_val = float(str(u_spot).replace("₹", "").replace(",", ""))
            except Exception as e_spot:
                logger.debug(
                    f"[alert_templates] Ignore non-numeric underlying_spot '{u_spot}': {e_spot}"
                )

    def _is_valid_target(val: float) -> bool:
        if val <= 0:
            return False
        if entry_val and entry_val > 0:
            if not is_short and val < entry_val * 0.999:
                return False
            if is_short and val > entry_val * 1.001:
                return False
            if is_opt:
                if val > entry_val * 6.0:
                    return False
                if s_val is not None and abs(val - s_val) / s_val < 0.35:
                    return False
        return True

    for slot in (t1_slot, t2_slot, t3_slot):
        for s in slot:
            if s is None:
                continue
            try:
                m = re.findall(r"[\d,]+(?:\.\d+)?", str(s))
                if m:
                    val = float(m[0].replace(",", ""))
                    if _is_valid_target(val) and not any(abs(val - c) < 0.05 for c in candidates):
                        candidates.append(val)
                        break
            except Exception as e_suppressed:
                logger.debug(
                    f"[bot.alert_templates] Non-fatal exception suppressed: {e_suppressed}"
                )

    if not candidates:
        return ("", "", "")

    # Monotonic sort: ascending for longs / option buyers, descending for shorts
    candidates.sort(reverse=is_short)

    # Determine decimal places based on price magnitude or segment
    seg = (getattr(alert, "segment", "") or ap.get("segment", "") or "").upper()
    if currency_symbol == "$" or "CRYPTO" in seg:
        dec = 2
    elif seg == "CDS":
        dec = 4
    elif candidates[0] < 100:
        dec = 2
    else:
        dec = 1

    t1_str = f"{currency_symbol}{candidates[0]:,.{dec}f}"
    # Preserve percentage suffix or raw display string if specified in trade plan
    raw_t1_str = str(opt_p.get("target_1") or ap.get("target_1") or ap.get("target") or "")
    if "(" in raw_t1_str and "%" in raw_t1_str:
        m_suffix = re.search(r"(\s*\([+-]?\d+%\))", raw_t1_str)
        if m_suffix:
            m_num = re.findall(r"[\d,]+(?:\.\d+)?", raw_t1_str)
            if m_num and abs(float(m_num[0].replace(",", "")) - candidates[0]) < 0.05:
                prefix_clean = raw_t1_str.split("(")[0].strip()
                t1_str = f"{prefix_clean} {m_suffix.group(1).strip()}"

    t2_str = f"{currency_symbol}{candidates[1]:,.{dec}f}" if len(candidates) >= 2 else ""
    if len(candidates) >= 3:
        t3_str = f"{currency_symbol}{candidates[2]:,.{dec}f}"
    elif len(candidates) == 2 and entry_val and entry_val > 0:
        c0, c1 = candidates[0], candidates[1]
        diff = abs(c1 - c0)
        if diff > 0.05:
            calc_runner = round(c1 + diff if not is_short else c1 - diff, dec)
            if calc_runner > 0:
                t3_str = f"{currency_symbol}{calc_runner:,.{dec}f}"
            else:
                t3_str = ""
        else:
            t3_str = ""
    else:
        t3_str = ""

    return (t1_str, t2_str, t3_str)


def humanize_decisive_action(action: Optional[str]) -> str:
    """
    Translates raw internal enum identifiers and snake_case strings into
    institutional, crystal-clear, actionable trader directives.
    Never exposes raw enums (e.g. SCALE_50_PCT_LOCK_BREAKEVEN) to traders.
    """
    if not action:
        return ""
    act = str(action).strip()

    action_map = {
        "SCALE_50_PCT_LOCK_BREAKEVEN": "SCALE 50% LONG LEG & MOVE SL TO BREAKEVEN (FREE-ROLL)",
        "SCALE_50_PCT": "SCALE 50% OF POSITION & MOVE SL TO BREAKEVEN",
        "BOOK_SPREAD_70_PCT": "CLOSE BOTH LEGS AT MARKET (LOCK 70% PROFIT)",
        "CLOSE_SPREAD_OR_ROLL": "CLOSE SPREAD OR ROLL SHORT LEG HIGHER",
        "SCRATCH_SPREAD_AT_MARKET": "EXIT BOTH LEGS AT MARKET (CAPITAL DEFENSE)",
        "BOOK_50_TRAIL_BREAKEVEN": "BOOK 50% PROFIT & TRAIL SL TO BREAKEVEN",
        "TRAIL_DYNAMIC_ATR": "TRAIL STOP USING DYNAMIC 1.5x ATR",
        "BOOK_FULL_PROFIT_NO_TRAIL": "BOOK FULL PROFIT (EXIT ALL)",
        "DO_NOT_TRAIL_HOLD_STOP": "HOLD CURRENT STOP (DO NOT TIGHTEN)",
        "CANCEL_PENDING_ORDERS_CLOSE_POSITIONS": "CANCEL PENDING ORDERS & CLOSE POSITIONS",
        "TIME_STOP_SCRATCH": "EXIT POSITION AT MARKET (TIME STAGNATION)",
        "TIME_STOP_PROFIT_PRESERVE": "CLOSE AT MARKET (LOCK ACCRUED GAIN BEFORE THETA CLIFF)",
        "TIME_STOP_EXIT": "CLOSE AT MARKET (TIME STOP TRIGGERED)",
        "RUNNER_CLOSED": "CLOSE REMAINING RUNNER POSITION",
        "HOLD_RUNNER_DYNAMIC_TRAIL": "HOLD RUNNER POSITION (DYNAMIC 1.5x ATR TRAIL)",
        "T1_ACHIEVED": "TARGET 1 ACHIEVED · SCALE 50% & SL TO BREAKEVEN",
        "T2_ACHIEVED": "TARGET 2 ACHIEVED · RUNNER EXPANSION ACTIVE",
        "CONVERT_TO_FREE_ROLL": "FREE-ROLL WING LOCK · SELL OTM LEG TO SECURE ZERO DOWNSIDE",
        "CONVERT_NAKED_TO_SPREAD": "CONVERT NAKED OPTION TO DEFINED-RISK SPREAD",
        "SHORT_LEG_PROFIT_TAKE": "SHORT LEG DECAYED 80% · BUY BACK TO UNLOCK UNLIMITED RUNNER",
        "SHORT_LEG_ROLL_DEFENSE": "DELTA WALL DEFENSE · ROLL SHORT STRIKE HIGHER OTM",
        "EXIT_ALL": "EXIT ALL POSITIONS AT MARKET",
    }

    if act in action_map:
        return action_map[act]

    # Clean up any UPPERCASE_SNAKE_CASE enum strings e.g. "SOME_CUSTOM_DECISION"
    if "_" in act and " " not in act and act == act.upper():
        clean = act.replace("_", " ")
        clean = re.sub(r"\bPCT\b", "%", clean)
        return clean

    return act


def format_runway_progress_bar(
    milestone_type: str,
    ltp: float,
    entry_price: Optional[float] = None,
    target_0_5: Optional[float] = None,
    target_1: Optional[float] = None,
    target_2: Optional[float] = None,
    target_moonshot: Optional[float] = None,
    cs: str = "₹",
    trail_status: Optional[str] = None,
) -> str:
    """
    Renders an institutional ASCII/Unicode progress runway meter for trade milestones.
    Instant mobile visual clarity: displays where the trade sits within the target ladder.
    """
    m_type = str(milestone_type).upper()
    if m_type == "TARGET_0_5":
        bar = "▰▰▰▱▱▱▱▱▱▱"
        next_tgt = f"T1 (<code>{cs}{target_1:,.2f}</code>)" if target_1 else "T1"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] 30%</code> · Scale 1 Hit → Next: {next_tgt}\n"
    elif m_type == "TARGET_1":
        prog = 0.50
        if target_2 and target_1 and ltp > target_1 and target_2 > target_1:
            prog = min(0.79, 0.50 + 0.30 * ((ltp - target_1) / (target_2 - target_1)))
        filled = int(round(prog * 10))
        bar = "▰" * filled + "▱" * (10 - filled)
        next_tgt = f"T2 (<code>{cs}{target_2:,.2f}</code>)" if target_2 else "T2 Runner"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] {int(prog * 100)}%</code> · T1 Reached → Next: {next_tgt}\n"
    elif m_type == "TARGET_2":
        prog = 0.80
        if target_moonshot and target_2 and ltp > target_2 and target_moonshot > target_2:
            prog = min(0.95, 0.80 + 0.15 * ((ltp - target_2) / (target_moonshot - target_2)))
        filled = int(round(prog * 10))
        bar = "▰" * filled + "▱" * (10 - filled)
        next_tgt = (
            f"Runner (<code>{cs}{target_moonshot:,.2f}</code>)"
            if target_moonshot
            else "Runner Expansion"
        )
        return f"• 📊 <b>Runway:</b> <code>[{bar}] {int(prog * 100)}%</code> · T2 Reached → Next: {next_tgt}\n"
    elif m_type == "FINAL_TARGET":
        bar = "▰▰▰▰▰▰▰▰▰▰"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] 100%</code> · All Targets Achieved 🏆\n"
    elif m_type == "TRAIL_RATCHET":
        bar = "▰▰▰▰▰▰▱▱▱▱"
        status_sfx = trail_status or "Profit Protected 🛡️"
        return f"• 📊 <b>Runway:</b> <code>[{bar}] Active Trail</code> · {status_sfx}\n"
    return ""


def _format_spread_leg_str(leg: Any, underlying_sym: str = "") -> str:
    """Formats a spread leg entry (dict or pre-formatted string) cleanly for Telegram HTML."""
    if not isinstance(leg, dict):
        return str(leg or "")
    inst = leg.get("instrument")
    if not inst:
        sym = str(leg.get("symbol") or underlying_sym or "").strip()
        sym = re.sub(r"^(?:NSE|BSE|NFO|BFO|MCX):", "", sym, flags=re.IGNORECASE)
        strk = leg.get("strike")
        opt_t = str(leg.get("option_type") or "").upper()
        if strk and opt_t and str(int(float(strk))) not in sym:
            inst = f"{sym} {format_strike(strk)} {opt_t}".strip()
        else:
            inst = format_contract_display(sym) if sym else ""
    side = str(leg.get("side") or "").upper()
    prem = float(leg.get("premium") or 0.0)
    prefix = f"{side} " if side and not inst.upper().startswith(side) else ""
    prem_sfx = f" @ ₹{prem:,.1f}" if prem > 0 else ""
    return f"{prefix}{inst}{prem_sfx}".strip()


def _resolve_renderable_hedge_plan(
    actionable_plan: dict[str, Any], alert: Any
) -> Optional[dict[str, Any]]:
    """
    Returns an authoritative hedge_plan dict for Telegram rendering, seamlessly adapting
    defined-risk `hedged_spread` payloads (e.g. from quality_gate / defined_risk_spreads)
    when `hedge_plan` is absent.
    """
    ap = actionable_plan if isinstance(actionable_plan, dict) else {}
    m = getattr(alert, "metrics", None)
    m_dict = m if isinstance(m, dict) else {}

    hp = ap.get("hedge_plan") or m_dict.get("hedge_plan")
    if isinstance(hp, dict) and (
        hp.get("legs")
        or (hp.get("buy_leg") and hp.get("sell_leg"))
        or hp.get("description")
        or hp.get("strategy")
    ):
        _hp_deb = float(
            hp.get("net_debit_per_share", 0.0) or hp.get("net_debit_per_unit", 0.0) or 0.0
        )
        _hp_mp = float(hp.get("max_profit", 0.0) or 0.0)
        if _hp_deb > 0 and _hp_mp <= 0:
            return None
        return hp

    hs = ap.get("hedged_spread") or m_dict.get("hedged_spread")
    if not isinstance(hs, dict):
        return None
    _hs_deb = float(hs.get("net_debit_per_unit", 0.0) or hs.get("net_cashflow", 0.0) or 0.0)
    if _hs_deb > 0 and float(hs.get("max_profit", 0.0) or 0.0) <= 0:
        return None
    legs = hs.get("legs")
    if not (isinstance(legs, list) and len(legs) >= 2) and not hs.get("strategy_name"):
        return None

    und = str(getattr(alert, "symbol", "") or hs.get("underlying", "") or "")
    buy_d = next(
        (
            l
            for l in (legs or [])
            if isinstance(l, dict) and str(l.get("side", "")).upper() == "BUY"
        ),
        None,
    )
    sell_d = next(
        (
            l
            for l in (legs or [])
            if isinstance(l, dict) and str(l.get("side", "")).upper() == "SELL"
        ),
        None,
    )
    if buy_d is None and isinstance(legs, list) and len(legs) >= 1:
        buy_d = legs[0]
    if sell_d is None and isinstance(legs, list) and len(legs) >= 2:
        sell_d = legs[1]

    buy_leg_s = _format_spread_leg_str(buy_d, und) if buy_d is not None else ""
    sell_leg_s = _format_spread_leg_str(sell_d, und) if sell_d is not None else ""

    lot_sz = int(hs.get("lot_size") or getattr(alert, "lot_size", 0) or 1)
    net_deb = float(hs.get("net_debit_per_unit") or hs.get("net_debit_per_share") or 0.0)
    if net_deb <= 0 and float(hs.get("net_cashflow") or 0.0) > 0:
        cf = float(hs["net_cashflow"])
        net_deb = (
            cf / max(1, lot_sz)
            if (lot_sz > 1 and cf > 500 and float(hs.get("max_loss") or 0.0) == cf)
            else cf
        )

    b_strk = float(buy_d.get("strike", 0.0) or 0.0) if isinstance(buy_d, dict) else 0.0
    s_strk = float(sell_d.get("strike", 0.0) or 0.0) if isinstance(sell_d, dict) else 0.0
    width = abs(b_strk - s_strk) if (b_strk > 0 and s_strk > 0) else 0.0
    max_l = float(hs.get("max_loss") or round(net_deb * max(1, lot_sz), 0))
    max_p = float(
        hs.get("max_profit")
        or (round(max(0.0, (width - net_deb) * max(1, lot_sz)), 0) if width > 0 else 0.0)
    )
    rr_val = hs.get("risk_reward_ratio")
    rr_str = (
        f"1:{float(rr_val):.1f}"
        if rr_val
        else (f"1:{round(max_p / max(1.0, max_l), 1)}" if max_l > 0 and max_p > 0 else "1:1.5")
    )
    bk_70 = (
        round(net_deb + 0.70 * max(0.0, width - net_deb), 1)
        if (width > 0 and net_deb > 0)
        else round(net_deb * 1.4, 1)
    )
    sl_50 = round(net_deb * 0.50, 1) if net_deb > 0 else 0.0

    exec_mand = ap.get("execution_style_mandate") or m_dict.get("execution_style_mandate")
    pref_v = (
        hs.get("preferred_vehicle")
        or ap.get("preferred_vehicle")
        or getattr(alert, "preferred_vehicle", "")
    )
    if exec_mand == "HEDGED_SPREAD_MANDATORY":
        pref_v = "SPREAD_ONLY"

    b_prem = float(buy_d.get("premium", 0.0) or 0.0) if isinstance(buy_d, dict) else 0.0
    s_prem = float(sell_d.get("premium", 0.0) or 0.0) if isinstance(sell_d, dict) else 0.0
    opt_t_hp = str(
        (buy_d.get("option_type") if isinstance(buy_d, dict) else None)
        or getattr(alert, "option_type", "CE")
        or "CE"
    ).upper()
    spot_hp = float(
        hs.get("spot_price")
        or getattr(alert, "underlying_spot", 0.0)
        or ap.get("underlying_spot", 0.0)
        or 0.0
    )
    dte_hp = int((buy_d.get("dte") if isinstance(buy_d, dict) else None) or 7)
    long_d_hp = short_d_hp = net_d_hp = None
    if spot_hp > 0 and b_strk > 0 and s_strk > 0:
        try:
            from engine.options_backtest import bs_delta, bs_iv

            eff_dte_hp = max(1, dte_hp)
            iv_hp = bs_iv(b_prem, spot_hp, b_strk, eff_dte_hp, opt_t_hp) if b_prem > 0 else None
            eff_iv_hp = float(iv_hp) if (iv_hp is not None and 0.08 <= iv_hp <= 2.5) else 0.15
            s_iv_hp = bs_iv(s_prem, spot_hp, s_strk, eff_dte_hp, opt_t_hp) if s_prem > 0 else None
            eff_s_iv_hp = (
                float(s_iv_hp) if (s_iv_hp is not None and 0.08 <= s_iv_hp <= 2.5) else eff_iv_hp
            )
            long_d_hp = round(float(bs_delta(spot_hp, b_strk, eff_dte_hp, eff_iv_hp, opt_t_hp)), 2)
            short_d_hp = round(
                float(bs_delta(spot_hp, s_strk, eff_dte_hp, eff_s_iv_hp, opt_t_hp)), 2
            )
            net_d_hp = round(long_d_hp - short_d_hp, 2)
        except Exception:
            long_d_hp = short_d_hp = net_d_hp = None

    debit_frac_hp = (net_deb / width) if (width > 0 and net_deb > 0) else 0.0
    rr_num_hp = (max_p / max(1.0, max_l)) if (max_l > 0 and max_p > 0) else 1.5
    is_scalp_hp = bool(
        "SCALP" in str(getattr(alert, "time_horizon", "") or "").upper()
        or "MICRO_SCALP" in str(getattr(alert, "alert_type", "") or "").upper()
    )
    min_delta_hp = 0.22 if is_scalp_hp else 0.15
    low_delta_hp = bool(net_deb > 0 and net_d_hp is not None and abs(net_d_hp) < min_delta_hp)
    zero_runway_hp = bool(
        spot_hp > 0
        and s_strk > 0
        and (
            (opt_t_hp == "PE" and s_strk >= spot_hp * 0.9985)
            or (opt_t_hp == "CE" and s_strk <= spot_hp * 1.0015)
        )
    )
    is_poor_rr_hp = bool(
        (net_deb > 0 and rr_num_hp < 1.0)
        or (is_scalp_hp and low_delta_hp)
        or zero_runway_hp
        or (
            dte_hp >= 10
            and net_deb > 0
            and (debit_frac_hp > 0.48 or rr_num_hp < 1.1 or low_delta_hp)
        )
    )
    debit_warn_hp = None
    if is_poor_rr_hp:
        delta_txt = f", Net Delta {net_d_hp:+.2f}" if net_d_hp is not None else ""
        debit_warn_hp = (
            f"⚠️ ILL-CONDITIONED SPREAD (1:{rr_num_hp:.1f} max R:R{delta_txt}, {dte_hp} DTE): "
            "Spread target is unrealistic intraday; prefer wider wing or 50% size Naked Option with strict SL."
        )
        if pref_v == "SPREAD_ONLY":
            pref_v = "NAKED_OPTION_OR_SPREAD"

    is_credit_hp = net_deb <= 0 and float(hs.get("net_cashflow") or 0.0) < 0
    margin_note_hp = (
        "SEBI Hedged Margin: ~70% SPAN margin reduction vs naked short option."
        if is_credit_hp
        else "SEBI Hedged Margin (Defined-Risk Debit Spread): Max loss capped at Net Debit (short leg reduces cash outlay vs naked buy)."
    )

    return {
        "strategy": hs.get("strategy_name") or hs.get("strategy") or "DEFINED_RISK_SPREAD",
        "preferred_vehicle": pref_v,
        "buy_leg": buy_leg_s,
        "sell_leg": sell_leg_s,
        "legs": legs or [],
        "long_delta": long_d_hp,
        "short_delta": short_d_hp,
        "net_spread_delta": net_d_hp,
        "net_debit_per_share": round(net_deb, 2),
        "max_loss": max_l,
        "max_profit": max_p,
        "risk_reward": rr_str,
        "booking_target_70": bk_70,
        "spread_stop_loss": sl_50,
        "short_strike": s_strk,
        "is_poor_rr": is_poor_rr_hp,
        "debit_rr_warning": debit_warn_hp,
        "margin_benefit_note": margin_note_hp,
        "adaptive_regime": hs.get("thesis") or "",
    }
