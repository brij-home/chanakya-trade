"""
bot/cards/auto_alert_header.py — Header, test banner, and alert-plan mode classification.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional


from config.taxonomy import classify_instrument_profile

logger = logging.getLogger("bot.alert_templates")


def _aa_prepare_header(state: Any) -> Optional[str]:
    alert = state.alert
    in_market = state.in_market
    env_tag = state.env_tag
    is_crypto = state.is_crypto
    is_primed = state.is_primed
    is_test = state.is_test
    profile = classify_instrument_profile(alert)
    veh_tag = f" · [{profile.vehicle_badge}]"
    asset_veh_tag = f" · [{profile.asset_badge} · {profile.vehicle_badge}]"
    if is_test:
        tg_header = f"🧪 <b>{env_tag} NEW SETUP · TEST SETUP</b>"
    elif is_crypto:
        tg_header = "🪙 <b>[CRYPTO 24x7] NEW SETUP · ALPHA VORTEX</b>"
    elif not in_market:
        tg_header = f"🌙 <b>{env_tag} NEW SETUP · NEW EOD WATCHLIST{asset_veh_tag}</b>"
    else:
        if (
            getattr(alert, "exchange", "") == "MCX"
            or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
        ):
            mcx_veh = profile.vehicle_badge
            tg_header = f"🛢️ <b>{env_tag} NEW SETUP · MCX MOMENTUM · [MCX {mcx_veh}]</b>"
        elif (
            getattr(alert, "exchange", "") == "CDS"
            or getattr(alert, "alert_type", "") == "CURRENCY_BREAKOUT"
        ):
            cds_veh = profile.vehicle_badge
            tg_header = f"💱 <b>{env_tag} NEW SETUP · CURRENCY BREAKOUT · [CDS {cds_veh}]</b>"
        elif getattr(alert, "alert_type", "") == "PRE_INFLECTION_DRYUP":
            tg_header = f"🤫 <b>{env_tag} NEW SETUP · PRE-INFLECTION DRY-UP (ANTI-FOMO)</b>"
        elif (
            getattr(alert, "alert_type", "")
            in (
                "GAMMA_BLAST",
                "OPTIONS_MOMENTUM",
                "INDEX_CALL_SETUP",
                "INDEX_PUT_SETUP",
            )
            or getattr(alert, "option_type", None)
            or getattr(alert, "strike", None)
        ):
            opt_type = (getattr(alert, "option_type", "") or "").upper()
            contract = str(getattr(alert, "contract_symbol", "") or "").upper()
            direction = (getattr(alert, "direction", "") or "").upper()
            # Strict CE/PE determination: option_type > contract_symbol suffix > direction
            # This prevents a CE alert from ever receiving a PUT label
            if opt_type == "PE":
                is_put = True
            elif opt_type == "CE":
                is_put = False
            elif contract.endswith("PE") or re.search(r"\bPE\b|\d+PE$", contract):
                is_put = True
            elif contract.endswith("CE") or re.search(r"\bCE\b|\d+CE$", contract):
                is_put = False
            else:
                is_put = direction in ("BEARISH", "SHORT", "SELL")

            # FIX: alert_type-specific header takes STRICT PRIORITY over generic PUT/CE labels.
            # Prevents OPENING_DRIVE_IGNITION CE from being labelled "OPTIONS PUT SURGE".
            alert_type_val = getattr(alert, "alert_type", "")
            th_val = (getattr(alert, "time_horizon", "") or "").upper()
            if alert_type_val == "MTF_OTE_STOCH_SCALP":
                opt_tag = (
                    f"MTF OTE STOCH SCALP ({'PUT' if is_put else 'CALL'}) [1m/3m/5m SNIPER ⚡]"
                )
            elif alert_type_val in (
                "INDEX_MICRO_SCALP",
                "FNO_STOCK_MICRO_SCALP",
                "MICRO_SCALP",
            ) or th_val in (
                "SCALP",
                "INTRADAY_SCALP_ONLY",
            ):
                opt_tag = (
                    f"INDEX MICRO-SCALP ({'PUT' if is_put else 'CALL'}) [FAST SCALP ⚡ 15–45m]"
                )
            elif alert_type_val in ("OPENING_DRIVE", "OPENING_DRIVE_IGNITION"):
                opt_tag = "OPENING DRIVE BREAKDOWN" if is_put else "OPENING DRIVE IGNITION"
            elif alert_type_val == "AFTERNOON_THRUST":
                opt_tag = "AFTERNOON FLUSH" if is_put else "AFTERNOON THRUST"
            elif alert_type_val == "GAMMA_BLAST":
                opt_tag = "GAMMA BLAST (PUT)" if is_put else "GAMMA BLAST"
            elif alert_type_val == "OPTIONS_MOMENTUM":
                opt_tag = "OPTIONS PUT SURGE" if is_put else "OPTIONS BREAKOUT"
            elif alert_type_val in ("INDEX_PUT_SETUP", "INDEX_CALL_SETUP"):
                opt_tag = "INDEX PUT SETUP" if is_put else "INDEX CALL SETUP"
            elif th_val == "SWING_SHORT":
                opt_tag = f"OPTIONS {'PUT' if is_put else 'CALL'} SURGE [SHORT SWING ⚡ 2–5D]"
            elif th_val == "SWING_MID":
                opt_tag = f"OPTIONS {'PUT' if is_put else 'CALL'} SURGE [MID SWING 📈 1–4W]"
            else:
                # Generic options alert: label strictly by CE/PE, never assume PUT for CE
                opt_tag = "OPTIONS PUT SURGE" if is_put else "OPTIONS BREAKOUT"

            is_primed = (
                getattr(alert, "stage", "") == "PRIMED"
                or "PRIMED" in str(getattr(alert, "headline", "")).upper()
            )
            is_early_w = getattr(alert, "stage", "") == "EARLY_WARNING"
            if is_primed:
                from bot.cards.watch_primed import format_watch_only_banner

                icon = "⚡"
                watch_line = format_watch_only_banner(
                    spot_trigger=getattr(alert, "trigger_spot", None)
                    or ((getattr(alert, "metrics", {}) or {}).get("spot_trigger")),
                )
                tg_header = (
                    f"{icon} <b>{env_tag} ADVANCE CALL · {opt_tag} [STAGE PRIMED]</b>\n{watch_line}"
                )
            elif is_early_w:
                from bot.cards.watch_primed import format_watch_only_banner

                icon = "⚡"
                tg_header = (
                    f"{icon} <b>{env_tag} RADAR · {opt_tag} (COILING)</b>\n"
                    f"{format_watch_only_banner()}"
                )
            else:
                icon = "🔴" if is_put else "🟢"
                spread_sfx = veh_tag if profile.is_spread else ""
                tg_header = f"{icon} <b>{env_tag} NEW SETUP · {opt_tag}{spread_sfx}</b>"
        elif getattr(alert, "stage", "") == "EARLY_WARNING" or getattr(alert, "alert_type", "") in (
            "PATTERN_COILING",
            "CIRCUIT_WARNING",
        ):
            tg_header = f"⚡ <b>{env_tag} RADAR · EARLY WARNING (COILING){asset_veh_tag}</b>"
        elif (
            getattr(alert, "alert_type", "") == "SQUEEZE_BREAKOUT"
            and getattr(alert, "stage", "") != "IGNITED"
        ):
            tg_header = f"⚡ <b>{env_tag} RADAR · SQUEEZE COILING{asset_veh_tag}</b>"
        elif getattr(alert, "time_horizon", "") == "MULTIBAGGER" or getattr(
            alert, "alert_type", ""
        ) in (
            "MULTIBAGGER",
            "STAGE_1_TO_2_EXPANSION",
        ):
            tg_header = f"🚀 <b>{env_tag} NEW SETUP · MULTIBAGGER ALPHA (6–24M){asset_veh_tag}</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() == "POSITIONAL":
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"🏛️ <b>{env_tag} NEW SETUP · POSITIONAL BREAKOUT (1–6M){ignited_suffix}{asset_veh_tag}</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() == "SWING_SHORT":
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"⚡ <b>{env_tag} NEW SETUP · SHORT SWING (2–5 SESSIONS){ignited_suffix}{asset_veh_tag}</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() == "SWING_MID":
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"📈 <b>{env_tag} NEW SETUP · MID SWING (1–4 WEEKS){ignited_suffix}{asset_veh_tag}</b>"
        elif (getattr(alert, "time_horizon", "") or "").upper() in (
            "SCALP",
            "INTRADAY_SCALP_ONLY",
        ):
            ignited_suffix = (
                " · BREAKOUT IGNITED" if getattr(alert, "stage", "") == "IGNITED" else ""
            )
            tg_header = f"⚡ <b>{env_tag} NEW SETUP · MICRO-SCALP (15–45m){ignited_suffix}{asset_veh_tag}</b>"
        elif getattr(alert, "stage", "") == "IGNITED":
            is_bear = (
                (getattr(alert, "direction", "") or "").upper() in ("BEARISH", "SHORT", "SELL")
                or "BREAKDOWN" in str(getattr(alert, "alert_type", "")).upper()
                or "SHORT" in str(getattr(alert, "headline", "")).upper()
            )
            icon = "🔴" if is_bear else "🟢"
            tg_header = f"{icon} <b>{env_tag} NEW SETUP · BREAKOUT IGNITED{asset_veh_tag}</b>"
        elif getattr(alert, "alert_type", "") == "EXECUTION_READY":
            is_bear = (
                (getattr(alert, "direction", "") or "").upper() in ("BEARISH", "SHORT", "SELL")
                or "BREAKDOWN" in str(getattr(alert, "alert_type", "")).upper()
                or "SHORT" in str(getattr(alert, "headline", "")).upper()
            )
            icon = "🔴" if is_bear else "🟢"
            tg_header = f"{icon} <b>{env_tag} NEW SETUP · EXECUTION READINESS{asset_veh_tag}</b>"
        else:
            is_bear = (
                (getattr(alert, "direction", "") or "").upper() in ("BEARISH", "SHORT", "SELL")
                or "BREAKDOWN" in str(getattr(alert, "alert_type", "")).upper()
                or "SHORT" in str(getattr(alert, "headline", "")).upper()
            )
            icon = "🔴" if is_bear else "🟢"
            tg_header = f"{icon} <b>{env_tag} NEW SETUP · BREAKOUT IGNITED{asset_veh_tag}</b>"

    is_crypto_alert = is_crypto
    off_note = (
        "\n\n⏸️ <i>Market is closed. Setup calibrated for tomorrow's opening gameplan.</i>"
        if not in_market and not is_test and not is_crypto_alert
        else ""
    )

    actionable_plan = getattr(alert, "actionable_plan", {}) or {}
    plan_str = ""
    sector_line_str = ""
    signals_line_str = ""

    # Options Contract Plan
    is_option_plan = bool(
        getattr(alert, "option_type", None)
        or (getattr(alert, "strike", None) and float(alert.strike or 0) > 0)
        or getattr(alert, "alert_type", "")
        in ("GAMMA_BLAST", "OPTIONS_MOMENTUM", "INDEX_CALL_SETUP", "INDEX_PUT_SETUP")
        or actionable_plan.get("option_type")
        or (actionable_plan.get("strike") and float(actionable_plan.get("strike") or 0) > 0)
        or actionable_plan.get("instrument_type") in ("OPTION", "OPTION_SPREAD", "SPREAD")
        or (
            actionable_plan.get("contract")
            and any(
                x in str(actionable_plan.get("contract")).upper()
                for x in (" CE", " PE", "CE", "PE", "SPREAD")
            )
        )
        or (
            getattr(alert, "contract_symbol", None)
            and any(x in str(alert.contract_symbol).upper() for x in ("CE", "PE", "SPREAD"))
        )
        or actionable_plan.get("option_plan")
        or actionable_plan.get("hedged_spread")
        or actionable_plan.get("hedge_plan")
        or str(actionable_plan.get("action", "")).upper()
        in (
            "BUY_CALL",
            "BUY_PUT",
            "SELL_CALL",
            "SELL_PUT",
            "BUY CE",
            "BUY PE",
            "BEAR PUT SPREAD",
            "BULL CALL SPREAD",
        )
    )
    is_mcx = bool(
        getattr(alert, "exchange", "") == "MCX"
        or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
    )
    is_mcx_commodity_flow = bool(is_mcx and not profile.is_spread)
    state.actionable_plan = actionable_plan
    state.is_crypto = is_crypto
    state.is_crypto_alert = is_crypto_alert
    state.is_mcx_commodity_flow = is_mcx_commodity_flow
    state.is_option_plan = is_option_plan
    state.is_primed = is_primed
    state.off_note = off_note
    state.plan_str = plan_str
    state.sector_line_str = sector_line_str
    state.signals_line_str = signals_line_str
    state.tg_header = tg_header
    return None
