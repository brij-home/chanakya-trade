"""
bot/cards/auto_alert_badges.py — Hedge boxes, regime banners, free-roll notes & headline scrub.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from market.instruments import format_strike
from bot.cards._facade import templates_facade
from bot.cards.primitives import dedupe_headline_option_verb

logger = logging.getLogger("bot.alert_templates")


def _aa_render_badges_and_headline(state: Any) -> Optional[str]:
    alert = state.alert
    actionable_plan = state.actionable_plan
    canonical_alert_symbol = state.canonical_alert_symbol
    free_roll_data = state.free_roll_data
    is_crypto = state.is_crypto
    plan_str = state.plan_str
    pref_veh = state.pref_veh
    sl_val = state.sl_val
    _hp_chk = templates_facade()._resolve_renderable_hedge_plan(actionable_plan, alert)
    _has_hedge_box = bool(
        isinstance(_hp_chk, dict)
        and (
            _hp_chk.get("legs")
            or (_hp_chk.get("buy_leg") and _hp_chk.get("sell_leg"))
            or _hp_chk.get("description")
            or _hp_chk.get("strategy")
        )
    )
    _pre_action_meta: list[str] = []

    # ── Execution Regime Banner (Market Favors Naked vs Dynamic Spread) ──
    pref_veh_banner = (
        (_hp_chk.get("preferred_vehicle") if isinstance(_hp_chk, dict) else None)
        or actionable_plan.get("preferred_vehicle")
        or getattr(alert, "preferred_vehicle", None)
    )
    if isinstance(_hp_chk, dict) and _hp_chk.get("is_poor_rr") and pref_veh_banner == "SPREAD_ONLY":
        pref_veh_banner = "NAKED_OPTION_OR_SPREAD"
    rv = actionable_plan.get("regime_verdict") or (
        alert.metrics.get("regime_verdict")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if pref_veh_banner == "SPREAD_ONLY":
        m_reason = (
            _hp_chk.get("mandate_reason") if isinstance(_hp_chk, dict) else None
        ) or "Defined Risk / Reduced Theta Drag"
        verdict_line = f"🛡️ <b>EXECUTION REGIME:</b> <code>HEDGED SPREAD MANDATED</code> <i>({m_reason} · DO NOT BUY NAKED)</i>\n"
        plan_str = (verdict_line + plan_str) if plan_str else verdict_line.strip()
    elif rv:
        verdict_line = (
            "⚡ <b>EXECUTION REGIME:</b> <code>MARKET FAVORS NAKED</code> <i>(High Gamma Convexity)</i>\n"
            if rv == "MARKET_FAVORS_NAKED"
            else "🛡️ <b>EXECUTION REGIME:</b> <code>DYNAMIC SPREAD RECOMMENDED</code> <i>(Defined Risk / Reduced Theta Drag)</i>\n"
        )
        plan_str = (verdict_line + plan_str) if plan_str else verdict_line.strip()

    # ── Manual-Alert Capital & Friction Economics Badge (SSOT: alert_economics) ──
    _eco = (
        alert.metrics.get("alert_economics")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if isinstance(_eco, dict) and _eco.get("recommended_vehicle"):
        _eco_veh = str(_eco.get("recommended_vehicle"))
        _eco_cap_l = float(_eco.get("capital_inr") or 0.0) / 100_000.0
        _eco_lot = int(_eco.get("lot_size") or 0)
        _eco_1r = float(_eco.get("one_r_budget_inr") or 0.0)
        _eco_fr_pct = float(_eco.get("friction_to_stop_ratio") or 0.0) * 100.0
        _eco_tar = str(_eco.get("broker_tariff") or "STANDARD")
        _eco_exit = str(_eco.get("exit_policy") or "FIXED_2R_NO_SCALE")
        _eco_exit_short = "1L -1R/+2R" if _eco_exit == "FIXED_2R_NO_SCALE" else _eco_exit
        _eco_badge = (
            "[STALK]"
            if _eco_veh == "STALK_PULLBACK"
            else ("[SKIP]" if _eco.get("viable") is False else "[PLAN]")
        )
        eco_line = (
            f"<b>{_eco_badge} ₹{_eco_cap_l:.1f}L:</b> <code>{_eco_veh}</code> · "
            f"Lot <code>{_eco_lot}</code> · 1R <code>₹{_eco_1r:,.0f}</code> · "
            f"Cost <code>{_eco_fr_pct:.1f}%</code> SL ({_eco_tar}) · <code>{_eco_exit_short}</code>"
        )
        if _has_hedge_box:
            _pre_action_meta.append(eco_line)
        else:
            plan_str = (f"{eco_line}\n" + plan_str) if plan_str else eco_line

    # 0DTE Intraday Phase Tag
    z_phase = actionable_plan.get("zero_dte_phase") or (
        alert.metrics.get("zero_dte_phase")
        if isinstance(getattr(alert, "metrics", None), dict)
        else None
    )
    if isinstance(z_phase, dict) and z_phase.get("is_0dte"):
        phase_name = str(z_phase.get("phase", "")).replace("_", " ")
        t_bias = str(z_phase.get("tactical_bias", ""))
        phase_line = f"⏱️ <b>0DTE PHASE:</b> <code>{phase_name}</code> <i>({t_bias})</i>"
        if _has_hedge_box:
            _pre_action_meta.append(phase_line)
        else:
            plan_str = (f"{phase_line}\n" + plan_str) if plan_str else phase_line

    # Real-Time Options IV Skew Tag
    iv_sk = actionable_plan.get("iv_skew") or (
        alert.metrics.get("iv_skew") if isinstance(getattr(alert, "metrics", None), dict) else None
    )
    if isinstance(iv_sk, dict) and iv_sk.get("status") == "ACTIVE":
        sk_regime = str(iv_sk.get("regime", "")).replace("_", " ")
        atm_sk = float(iv_sk.get("atm_skew", 0.0) or 0.0)
        skew_line = (
            f"📊 <b>IV SKEW:</b> <code>{sk_regime}</code> <i>(Call-Put Skew: {atm_sk:+.1f}%)</i>"
        )
        if _has_hedge_box:
            _pre_action_meta.append(skew_line)
        else:
            plan_str = (f"{skew_line}\n" + plan_str) if plan_str else skew_line

    hedge_plan = templates_facade()._resolve_renderable_hedge_plan(actionable_plan, alert)
    _hp_net_deb = (
        float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        if isinstance(hedge_plan, dict)
        else 0.0
    )
    _hp_max_p = (
        float(hedge_plan.get("max_profit", 0.0) or 0.0) if isinstance(hedge_plan, dict) else 0.0
    )
    has_hedge_legs = bool(
        isinstance(hedge_plan, dict)
        and not (_hp_net_deb > 0 and _hp_max_p <= 0)
        and (
            hedge_plan.get("legs")
            or (hedge_plan.get("buy_leg") and hedge_plan.get("sell_leg"))
            or hedge_plan.get("description")
            or hedge_plan.get("strategy")
        )
    )
    if (
        isinstance(hedge_plan, dict)
        and has_hedge_legs
        and "DEFINED-RISK HEDGE SPREAD" not in (plan_str or "")
    ):
        strat = str(hedge_plan.get("strategy", "DEFINED_RISK_SPREAD")).replace("_", " ").title()
        buy_leg = hedge_plan.get("buy_leg", "")
        sell_leg = hedge_plan.get("sell_leg", "")
        und_sym_hp = str(getattr(alert, "symbol", "") or "")
        if isinstance(buy_leg, dict):
            buy_leg = templates_facade()._format_spread_leg_str(buy_leg, und_sym_hp)
        if isinstance(sell_leg, dict):
            sell_leg = templates_facade()._format_spread_leg_str(sell_leg, und_sym_hp)
        if not buy_leg and hedge_plan.get("legs") and len(hedge_plan["legs"]) >= 2:
            buy_leg = templates_facade()._format_spread_leg_str(hedge_plan["legs"][0], und_sym_hp)
            sell_leg = templates_facade()._format_spread_leg_str(hedge_plan["legs"][1], und_sym_hp)
        elif not buy_leg and hedge_plan.get("description"):
            buy_leg = hedge_plan["description"]
        net_deb = float(hedge_plan.get("net_debit_per_share", 0.0) or 0.0)
        # Ensure Strategy label matches the actual debit spread legs (never label BUY CE + SELL CE as Bull Put Credit Spread)
        _buy_u = str(buy_leg).upper()
        _sell_u = str(sell_leg).upper()
        if net_deb > 0:
            if (" CE" in _buy_u and " CE" in _sell_u) and "PUT" in strat.upper():
                strat = "Bull Call Spread"
            elif (" PE" in _buy_u and " PE" in _sell_u) and "CALL" in strat.upper():
                strat = "Bear Put Spread"
        max_l = float(hedge_plan.get("max_loss", 0.0) or 0.0)
        max_p = float(hedge_plan.get("max_profit", 0.0) or 0.0)
        rr_h = hedge_plan.get("risk_reward", "")
        bk_70 = float(hedge_plan.get("booking_target_70", 0.0) or 0.0)
        sl_val = float(hedge_plan.get("spread_stop_loss", 0.0) or 0.0)
        sh_strike = float(hedge_plan.get("short_strike", 0.0) or 0.0)
        pref_veh = hedge_plan.get("preferred_vehicle", "")
        chop_banner = ""
        if pref_veh == "RATIO_SPREAD_1X2":
            chop_banner = " ⚡ <i>(Zero-Downside 1x2 Ratio: Preferred)</i>"
        elif pref_veh == "HEDGED_SPREAD":
            chop_banner = " ⚠️ <i>(Midday Chop Defense: Preferred)</i>"

        hp_dte = int(hedge_plan.get("dte", 0) or 0)
        if sh_strike > 0 and hp_dte > 1:
            target_str = f"<code>₹{bk_70:,.1f} spread value</code> (Expiry Pin: <code>Spot ₹{sh_strike:,.0f}</code>)"
        elif sh_strike > 0:
            target_str = (
                f"<code>₹{bk_70:,.1f} spread value</code> or <code>Spot ₹{sh_strike:,.0f}</code>"
            )
        else:
            target_str = f"<code>₹{bk_70:,.1f} spread value</code>"

        ratio_sp = hedge_plan.get("ratio_spread_1x2")
        ratio_str = ""
        if (
            isinstance(ratio_sp, dict)
            and ratio_sp.get("description")
            and pref_veh != "SPREAD_ONLY"
            and pref_veh_banner != "SPREAD_ONLY"
        ):
            r_desc = ratio_sp["description"]
            r_rr = ratio_sp.get("risk_reward", "")
            r_gain = float(ratio_sp.get("sweet_spot_gain", 0.0) or 0.0)
            is_put_ratio = (
                "PUT" in str(ratio_sp.get("strategy", "")).upper()
                or str(ratio_sp.get("sentiment", "")).upper() == "BEARISH"
                or " PE" in str(r_desc).upper()
            )
            r_be = float(
                (ratio_sp.get("lower_breakeven") if is_put_ratio else None)
                or ratio_sp.get("upper_breakeven", 0.0)
                or 0.0
            )
            be_label = "Lower Breakeven" if is_put_ratio else "Upper Breakeven"
            ratio_str = (
                f"\n• ⚡ <b>1x2 Ratio Zero-Cost Alternative:</b> <code>{r_desc}</code> ({r_rr})\n"
                f"  └ <i>Sweet Spot Max Gain: ₹{r_gain:,.0f} | {be_label}: ₹{r_be:,.0f}</i>"
            )

        exp_rec = hedge_plan.get("expiry_recommendation")
        exp_rec_str = ""
        if isinstance(exp_rec, dict) and exp_rec.get("warning"):
            exp_rec_str = f"\n• {exp_rec['warning']}"

        warn_notes = []
        if hedge_plan.get("debit_rr_warning"):
            warn_notes.append(f"• {hedge_plan['debit_rr_warning']}")
        if hedge_plan.get("stock_sector_warning"):
            warn_notes.append(f"• {hedge_plan['stock_sector_warning']}")
        if hedge_plan.get("counter_trend_warning"):
            warn_notes.append(f"• {hedge_plan['counter_trend_warning']}")
        if hedge_plan.get("combo_execution_note"):
            warn_notes.append(f"• 🎯 <b>Execution:</b> <i>{hedge_plan['combo_execution_note']}</i>")

        warn_block = ("\n" + "\n".join(warn_notes)) if warn_notes else ""

        greeks_str = ""
        net_delta = hedge_plan.get("net_spread_delta") or hedge_plan.get("net_delta")
        long_delta = hedge_plan.get("long_delta")
        short_delta = hedge_plan.get("short_delta")
        if net_delta is not None and long_delta is not None and short_delta is not None:
            sign = "+" if net_delta > 0 else ""
            greeks_str = f"\n• <b>Greeks:</b> Net Delta <code>{sign}{net_delta:.2f}</code> (Long: {long_delta:.2f} | Short: {short_delta:.2f})"

        adapt_note = hedge_plan.get("adaptive_regime")
        adapt_str = f" · <i>{adapt_note}</i>" if adapt_note else ""

        margin_benefit_str = hedge_plan.get("margin_benefit_note") or (
            "SEBI Hedged Margin: ~70% SPAN margin reduction vs naked short option."
            if net_deb <= 0
            else "SEBI Hedged Margin (Defined-Risk Debit Spread): Max loss capped at Net Debit (short leg reduces cash outlay vs naked buy)."
        )

        _is_spread_only_box = bool(
            pref_veh_banner == "SPREAD_ONLY" and not hedge_plan.get("is_poor_rr")
        )
        if _is_spread_only_box:
            hedge_box = (
                f"🛡️ <b>DEFINED-RISK HEDGE SPREAD{chop_banner}</b>\n"
                f"• <b>Strategy:</b> <code>{strat}</code> ({rr_h}){adapt_str}"
                f"{greeks_str}\n"
                f"• <b>Payoff Cap:</b> Max Loss <code>₹{max_l:,.0f}</code> | Max Profit <code>₹{max_p:,.0f}</code>"
                f"{ratio_str}"
                f"{exp_rec_str}"
                f"{warn_block}\n"
                f"💡 <i>{margin_benefit_str}</i>"
            )
        else:
            hedge_box = (
                f"🛡️ <b>DEFINED-RISK HEDGE SPREAD{chop_banner}</b>\n"
                f"• <b>Strategy:</b> <code>{strat}</code> ({rr_h}){adapt_str}\n"
                f"• <b>Leg 1 (Long):</b> <code>{buy_leg}</code>\n"
                f"• <b>Leg 2 (Short):</b> <code>{sell_leg}</code>"
                f"{greeks_str}\n"
                f"• <b>Net Debit / Max Loss:</b> <code>₹{net_deb:,.1f}/sh (₹{max_l:,.0f} total)</code>\n"
                f"• <b>Max Profit Potential:</b> <code>₹{max_p:,.0f}</code>\n"
                f"• <b>Booking Target (70%):</b> {target_str}\n"
                f"• <b>Spread SL:</b> <code>₹{sl_val:,.1f}</code> (50% net debit)"
                f"{ratio_str}"
                f"{exp_rec_str}"
                f"{warn_block}\n"
                f"💡 <i>{margin_benefit_str}</i>"
            )
    else:
        hedge_box = ""

    # Execution style mandate note (when defined-risk spread or risk haircut is required)
    has_opt_vehicle = bool(
        getattr(alert, "option_type", None)
        or getattr(alert, "strike", None)
        or getattr(alert, "segment", "") in ("FNO", "NFO", "BFO")
        or getattr(alert, "alert_type", "") in ("GAMMA_BLAST", "OPTIONS_MOMENTUM")
        or "PE" in str(getattr(alert, "contract_symbol", "")).upper()
        or "CE" in str(getattr(alert, "contract_symbol", "")).upper()
        or (actionable_plan.get("instrument_type") == "OPTION")
        or actionable_plan.get("option_alternative")
        or actionable_plan.get("option_plan")
    )
    is_spot_asset = is_crypto or (not has_opt_vehicle)
    mandate_box = ""
    if actionable_plan.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY" or (
        isinstance(getattr(alert, "metrics", None), dict)
        and alert.metrics.get("execution_style_mandate") == "HEDGED_SPREAD_MANDATORY"
    ):
        mandate_note = (
            actionable_plan.get("sector_concurrency_warning")
            or actionable_plan.get("trap_warning")
            or "Defined-risk vertical spread required to monetize resistance & neutralize theta decay."
        )
        if is_spot_asset:
            if "RISK MANDATE:" not in (plan_str or "") and "MANDATE:" not in (plan_str or ""):
                mandate_box = f"🛡️ <b>RISK MANDATE: 50% POSITION SIZING HAIRCUT</b>\n• <i>{mandate_note} Size at 50% risk.</i>"
        else:
            if (
                "DEFINED-RISK HEDGE SPREAD" not in (plan_str or "")
                and not hedge_box
                and "MANDATE:" not in (plan_str or "")
            ):
                from engine.alert_identity import canonical_alert_symbol

                _sym_fb = canonical_alert_symbol(getattr(alert, "symbol", "") or "")
                _is_liq_idx = _sym_fb in (
                    "NIFTY",
                    "BANKNIFTY",
                    "FINNIFTY",
                    "MIDCPNIFTY",
                    "SENSEX",
                    "BANKEX",
                )
                spread_guidance = (
                    (
                        "\n• ⚠️ <i>Convert naked leg to vertical spread (sell 1–2 steps OTM wing) or size at 50% risk.</i>"
                        if _is_liq_idx
                        else "\n• ⚠️ <i>Automated spread legs unavailable on illiquid strikes. Convert naked leg to vertical spread (sell OTM wing) or size at 50% risk.</i>"
                    )
                    if not has_hedge_legs
                    else ""
                )
                mandate_box = f"🛡️ <b>EXECUTION MANDATE: DEFINED-RISK SPREAD REQUIRED</b>\n• <i>{mandate_note}</i>{spread_guidance}"
    elif actionable_plan.get("execution_style_mandate") == "SIZE_HAIRCUT_50PCT" or (
        isinstance(getattr(alert, "metrics", None), dict)
        and alert.metrics.get("execution_style_mandate") == "SIZE_HAIRCUT_50PCT"
    ):
        mandate_note = (
            actionable_plan.get("risk_mandate_note")
            or actionable_plan.get("sector_concurrency_warning")
            or "Position concentration limit reached. Size at 50% capital risk."
        )
        if "RISK MANDATE:" not in (plan_str or "") and "MANDATE:" not in (plan_str or ""):
            mandate_box = (
                f"🛡️ <b>RISK MANDATE: 50% POSITION SIZING HAIRCUT</b>\n• <i>{mandate_note}</i>"
            )
    else:
        mandate_box = ""

    # Free-roll execution protocol (+2R Scale 50% & Zero-Risk Runner)
    free_roll_data = actionable_plan.get("free_roll_plan") or (
        isinstance(actionable_plan.get("option_plan"), dict)
        and actionable_plan["option_plan"].get("free_roll_plan")
    )
    fr_str = ""
    if (
        isinstance(free_roll_data, dict)
        and free_roll_data.get("status") == "ELIGIBLE"
        and pref_veh_banner != "SPREAD_ONLY"
    ):
        proto = free_roll_data.get("protocol_summary")
        if proto:
            fr_str = f"• 💎 <b>Free-Roll Protocol:</b> <i>{proto}</i>"

    now_ts_str = (
        getattr(alert, "triggered_at", None)
        or getattr(alert, "created_at", "")
        or datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    )

    raw_headline = (
        getattr(alert, "headline", None)
        or (alert.get("headline") if isinstance(alert, dict) else None)
        or (alert.get("symbol", "") if isinstance(alert, dict) else getattr(alert, "symbol", ""))
    )
    clean_hl = templates_facade().strip_provenance_and_icons(raw_headline)
    if pref_veh_banner == "SPREAD_ONLY":
        clean_hl = re.sub(
            r"^\s*(?:🛡️\s*)?\[HEDGED\s+SPREAD\s+MANDATE\]\s*",
            "",
            clean_hl,
            flags=re.IGNORECASE,
        ).strip()
    clean_hl = re.sub(r"\b(?:NSE|BSE):([A-Za-z0-9_&]+)", r"\1", clean_hl)

    # Reformat any raw broker contract token embedded in the headline.
    # e.g. "OPTIONS MOMENTUM: HAL202609294800PE @ ₹54.2" → "OPTIONS MOMENTUM: HAL 4800 PE @ ₹54.2"
    def _replace_contract_token(m: re.Match) -> str:
        return templates_facade().format_contract_display(m.group(0))

    clean_hl = re.sub(
        r"(?:[A-Z0-9_&]{2,})(?:\d{8}|\d{2}[A-Z]{3}|\d{2}[1-9OND]\d{2})\d+(?:\.\d+)?(?:CE|PE)",
        _replace_contract_token,
        clean_hl,
    )

    # Shorten verbose sector names and archetypes in headline badges:
    # e.g. [AUTOMOBILES & MOBILITY] → [AUTO], [🏆 AUTOMOBILES & MOBILITY #1/5] → [🏆 AUTO #1/5]
    # e.g. [Weinstein Stage 1→2 Markup Expansion] → [WEINSTEIN 1→2]
    def _shorten_bracket_sector(m: re.Match) -> str:
        content = m.group(1).strip()
        m_trophy = re.match(r"^(🏆\s*)(.+?)(\s*#\d+/\d+)$", content)
        if m_trophy:
            prefix, sec_part, suffix = m_trophy.groups()
            short_s = (
                templates_facade()
                .shorten_sector_name(sec_part, symbol=getattr(alert, "symbol", ""))
                .upper()
                or sec_part
            )
            return f"[{prefix}{short_s}{suffix}]"

        archetype_short_map = {
            "WEINSTEIN STAGE 1→2 MARKUP EXPANSION": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 1->2 MARKUP EXPANSION": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 1→2 MARKUP": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 1-2 MARKUP": "WEINSTEIN 1→2",
            "WEINSTEIN STAGE 2 MARKUP": "WEINSTEIN 2",
            "STAGE 1→2 MARKUP EXPANSION": "STAGE 1→2",
            "STAGE 1->2 MARKUP EXPANSION": "STAGE 1→2",
            "STAGE_1_TO_2_EXPANSION": "STAGE 1→2",
            "VCP VOLATILITY PIVOT BREAKOUT": "VCP PIVOT",
            "VCP COMPRESSION": "VCP PIVOT",
            "VCP PIVOT BREAKOUT": "VCP PIVOT",
            "VCP_PIVOT_BREAKOUT": "VCP PIVOT",
            "TTM SQUEEZE VOLATILITY EXPLOSION": "TTM SQUEEZE",
            "TTM SQUEEZE": "TTM SQUEEZE",
            "TTM_SQUEEZE_EXPLOSION": "TTM SQUEEZE",
            "SMART MONEY LIQUIDITY SWEEP & CHOCH": "SMC SPRING",
            "SMART MONEY LIQUIDITY SWEEP": "SMC SPRING",
            "SMC_SPRING_SWEEP": "SMC SPRING",
            "RRG SECTOR MOMENTUM LEADING ROTATION": "RRG ROTATION",
            "RRG_SECTOR_ROTATION": "RRG ROTATION",
            "CENTURY COMPOUNDER": "COMPOUNDER",
            "MINERVINI SEPA": "MINERVINI",
            "WEINSTEIN": "WEINSTEIN 1→2",
        }
        u_content = content.upper()
        for k, v in archetype_short_map.items():
            if k in u_content or u_content == k:
                return f"[{v}]"

        short_s = (
            templates_facade()
            .shorten_sector_name(content, symbol=getattr(alert, "symbol", ""))
            .upper()
        )
        known_shorts = {v.upper() for v in templates_facade().SHORT_SECTOR_MAP.values()} | {
            "HOTELS",
            "RETAIL",
            "CONSUMER",
        }
        if short_s and short_s != u_content and short_s in known_shorts:
            return f"[{short_s}]"
        return m.group(0)

    clean_hl = re.sub(r"\[([^\]]+)\]", _shorten_bracket_sector, clean_hl)

    # Deduplicate redundant sector badges if leader trophy is present:
    # e.g. "OPTIONS MOMENTUM [AUTO] (PUT SURGE): ... [🏆 AUTO #1/5]" → "OPTIONS MOMENTUM (PUT SURGE): ... [🏆 AUTO #1/5]"
    m_leader = re.search(r"\[🏆\s*([A-Z0-9_&]+)\s*#\d+/\d+\]", clean_hl)
    if m_leader:
        sec_slug = m_leader.group(1)
        clean_hl = re.sub(rf"\s*\[{re.escape(sec_slug)}\]", "", clean_hl)

    # Strip redundant detector strategy prefixes (e.g. OPTIONS MOMENTUM, OPTIONS PUT SURGE, GAMMA BLAST)
    # from the front of the ticker line so Symbol & Strike lead cleanly:
    # e.g. "OPTIONS MOMENTUM [AUTO] ⚡️ DECOUPLER: BOSCHLTD 51000 CE @ ₹1,100.0 (Lot: 25) (Vol/OI 7.34x)"
    #   → "BOSCHLTD 51000 CE @ ₹1,100.0 (Lot: 25) · [AUTO] ⚡ DECOUPLER (Vol/OI 7.34x)"
    # e.g. "OPTIONS MOMENTUM: MIDCPNIFTY 13700 CE @ ₹241.7 (Lot: 120) (Vol/OI 6.15x)"
    #   → "MIDCPNIFTY 13700 CE @ ₹241.7 (Lot: 120) (Vol/OI 6.15x)"
    # e.g. "OPTIONS MOMENTUM (PUT SURGE): CONCOR 485 PE @ ₹7.2"
    #   → "CONCOR 485 PE @ ₹7.2"
    m_pfx = re.match(
        r"^(?:[🟢🔴🟡⚡🎯🏆🛑⚠️🚨💎🌙🛢️💱🪙🛡️]\s*)*"
        r"(OPTIONS\s+MOMENTUM|GAMMA\s+BLAST|OPTIONS\s+(?:PUT|CALL)\s+SURGE|ORB-15\s+(?:BREAKOUT|BREAKDOWN)|SQUEEZE\s+(?:BREAKOUT|BREAKDOWN|COILING|EXPANSION)|PRE-BLAST\s+COILING|INDEX\s+(?:CALL|PUT)\s+SETUP)"
        r"((?:\s*\[[^\]]+\]|\s*⚡️?\s*[A-Z_]+|\s*\([^)]+\))*)"
        r"\s*:\s*"
        r"(?:(?:NSE|BSE|NFO|MCX|CDS|BFO):)?"
        r"(.+)$",
        clean_hl,
        re.IGNORECASE,
    )
    if m_pfx:
        extra_badges = m_pfx.group(2).strip()
        rest_hl = m_pfx.group(3).strip()
        extra_badges = re.sub(
            r"\((?:PUT|CALL)\s+SURGE\)", "", extra_badges, flags=re.IGNORECASE
        ).strip()
        if extra_badges and extra_badges not in rest_hl:
            m_voi = re.search(r"(\s*\(Vol/OI[^)]+\))", rest_hl, flags=re.IGNORECASE)
            if m_voi:
                rest_hl = (
                    rest_hl[: m_voi.start()].strip()
                    + f" · {extra_badges} "
                    + rest_hl[m_voi.start() :].strip()
                )
            else:
                rest_hl = f"{rest_hl} · {extra_badges}"
        clean_hl = rest_hl.strip()

    clean_hl = dedupe_headline_option_verb(clean_hl)

    if (
        not clean_hl
        or len(clean_hl.strip()) <= 3
        or clean_hl.strip().lower() in ("h", "test", "dummy")
    ):
        strike_val = getattr(alert, "strike", None)
        opt_type_val = getattr(alert, "option_type", "") or ""
        sym_val = getattr(alert, "symbol", "ALERT")
        if strike_val and opt_type_val:
            clean_hl = f"{sym_val} {format_strike(strike_val)} {opt_type_val} · Momentum Surge"
        else:
            clean_hl = f"{sym_val} · {getattr(alert, 'alert_type', 'BREAKOUT').replace('_', ' ')}"

    # Clean summary to serve as rationale AFTER the execution levels
    raw_summary = getattr(alert, "summary", "") or ""
    clean_summary = raw_summary
    state._pre_action_meta = _pre_action_meta
    state.actionable_plan = actionable_plan
    state.clean_hl = clean_hl
    state.clean_summary = clean_summary
    state.fr_str = fr_str
    state.hedge_box = hedge_box
    state.is_crypto = is_crypto
    state.mandate_box = mandate_box
    state.now_ts_str = now_ts_str
    state.opt_type_val = getattr(alert, "option_type", "") or ""
    state.plan_str = plan_str
    return None
