"""
bot/cards/milestone_card_early.py — Milestone coercion and compact-reply setup stage.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _render_milestone_early(state: Any) -> Optional[str]:
    data = state.data
    in_market = state.in_market
    compact_reply = state.compact_reply
    if isinstance(data, dict):
        _raw_contract = str(data.get("contract") or data.get("contract_symbol") or "").upper()
        _is_opt_event = bool(
            data.get("option_type") in ("CE", "PE")
            or any(k in _raw_contract for k in (" CE", " PE", "CE", "PE"))
            or "OPTION" in str(data.get("alert_type", "")).upper()
        )
        _entry_p = data.get("entry_price")
        _init_sl = data.get("initial_sl") or data.get("stop_loss")
        _curr_ltp = float(data.get("ltp", 0.0))
        if _is_opt_event:
            _opt_prem = float(
                data.get("initial_entry_premium") or data.get("option_premium") or 0.0
            )
            if _opt_prem > 0:
                if _entry_p is None or float(_entry_p or 0.0) > 2.5 * _opt_prem:
                    _entry_p = _opt_prem
                if _curr_ltp > 2.5 * _opt_prem:
                    _curr_ltp = _opt_prem
            _opt_sl_cand = data.get("option_stop_loss") or (data.get("actionable_plan") or {}).get(
                "option_sl"
            )
            if _opt_sl_cand:
                try:
                    _opt_sl_f = float(str(_opt_sl_cand).replace("₹", "").replace(",", "").strip())
                    if _opt_sl_f > 0 and (
                        _init_sl is None or float(_init_sl or 0.0) > 2.5 * _opt_sl_f
                    ):
                        _init_sl = _opt_sl_f
                except (ValueError, TypeError) as e_conv:
                    logger.debug(f"[alert_templates] Option SL parse error: {e_conv}")

        d = templates_facade().MilestoneAlertData(
            milestone_type=data.get("milestone_type", "TARGET_1"),
            symbol=data.get("symbol", "UNKNOWN"),
            alert_type=data.get("alert_type", "SETUP").replace("_", " "),
            ltp=_curr_ltp,
            target_level=data.get("target_level"),
            trailing_stop=data.get("trailing_stop"),
            locked_profit_pts=data.get("locked_profit_pts"),
            locked_profit_pct=data.get("locked_profit_pct"),
            decisive_action=data.get("decisive_action", ""),
            rationale=data.get("rationale") or data.get("trailing_rationale"),
            invalidation_reason=data.get("invalidation_reason"),
            should_trail=data.get("should_trail", True),
            environment=data.get("environment", "LIVE"),
            in_market=in_market,
            timestamp=data.get("timestamp", ""),
            signal_id=data.get("signal_id"),
            contract=data.get("contract") or data.get("contract_symbol"),
            call_time=data.get("call_time") or data.get("created_at"),
            entry_price=_entry_p,
            entry_range=data.get("entry_range"),
            initial_sl=_init_sl,
            target_0_5=data.get("target_0_5"),
            target_1=data.get("target_1"),
            target_2=data.get("target_2"),
            target_moonshot=data.get("target_moonshot"),
            pnl_pts=data.get("pnl_pts"),
            pnl_pct=data.get("pnl_pct"),
            r_multiple=data.get("r_multiple"),
            direction=data.get("direction", "BULLISH"),
            segment=data.get("segment"),
            exchange=data.get("exchange"),
            lot_size=data.get("lot_size"),
            strike_roll_recommendation=data.get("strike_roll_recommendation"),
            free_roll_plan=data.get("free_roll_plan"),
            roll_plan=data.get("roll_plan"),
            update_number=data.get("update_number"),
            is_t1_achieved=bool(data.get("is_t1_achieved", False)),
        )
    else:
        d = data

    up_num = getattr(d, "update_number", None)
    if up_num is None:
        type_order_map = {
            "TARGET_0_5": 1,
            "TARGET_1": 1,
            "TARGET_2": 2,
            "FINAL_TARGET": 3,
            "TRAIL_RATCHET": 1,
            "RUNNER_EXIT": 2,
            "PROFIT_SECURED": 2,
            "BREAKEVEN_EXIT": 2,
            "SESSION_CLOSE_EXIT": 2,
            "SESSION_EXPIRED": 2,
            "SUPERSEDED": 2,
            "TIME_STOP_SCRATCH": 1,
            "TIME_STOP_EXIT": 1,
            "INVALIDATED": 1,
            "SETUP_DISQUALIFIED": 1,
            "DISQUALIFIED": 1,
            "IN_FLIGHT_WARNING": 1,
            "SPREAD_FREE_ROLL": 1,
            "SPREAD_PROFIT_70": 1,
            "SPREAD_SHORT_STRIKE_TOUCH": 1,
            "SPREAD_STOP_LOSS": 1,
        }
        up_num = type_order_map.get(str(d.milestone_type).upper(), 1)
    update_prefix = f"UPDATE #{up_num} · " if up_num else "UPDATE · "

    if compact_reply and str(d.milestone_type).upper() in (
        "TARGET_0_5",
        "TARGET_1",
        "TARGET_2",
        "TRAIL_RATCHET",
        "FINAL_TARGET",
    ):
        from bot.cards.milestone_reply import format_compact_milestone_reply
        from engine.alert_view_model import compute_display_cost_be

        _, elapsed_fmt = templates_facade()._format_call_time_and_elapsed(d.call_time, d.timestamp)
        is_opt_c = bool(
            getattr(d, "option_type", None)
            or "CE" in str(d.contract or "").upper()
            or "PE" in str(d.contract or "").upper()
        )
        cbe = (
            compute_display_cost_be(
                d.entry_price,
                lot_size=int(getattr(d, "lot_size", 0) or 0),
                exchange=str(getattr(d, "exchange", "NFO") or "NFO"),
                is_option=is_opt_c,
                is_bullish=bool(getattr(d, "is_payoff_bullish", True)),
            )
            if d.entry_price
            else None
        )
        return format_compact_milestone_reply(
            milestone_label=str(d.milestone_type).replace("_", " "),
            contract_title=templates_facade().format_contract_display(d.contract or d.symbol),
            ltp=float(d.ltp or 0.0),
            r_multiple=d.r_multiple,
            pnl_pts=d.pnl_pts,
            cost_be=cbe if str(d.milestone_type).upper() in ("TARGET_1", "TRAIL_RATCHET") else None,
            action_text=str(d.decisive_action or ""),
            elapsed_txt=elapsed_fmt.strip(" ()"),
        )

    env_tag = templates_facade().normalize_env_tag(d.environment, d.in_market)
    contract_title = templates_facade().format_contract_display(d.contract or d.symbol)
    if d.symbol and d.symbol not in contract_title:
        contract_title = f"{d.symbol} {contract_title}"

    contract_upper = str(d.contract or "").upper()
    symbol_upper = str(d.symbol or "").upper()
    if contract_upper.endswith("PE") or re.search(r"\bPE\b|\d+PE$", contract_upper):
        is_pe = True
    elif contract_upper.endswith("CE") or re.search(r"\bCE\b|\d+CE$", contract_upper):
        is_pe = False
    elif symbol_upper.endswith("PE") or re.search(r"\bPE\b|\d+PE$", symbol_upper):
        is_pe = True
    elif symbol_upper.endswith("CE") or re.search(r"\bCE\b|\d+CE$", symbol_upper):
        is_pe = False
    else:
        is_pe = str(d.direction).upper() in ("BEARISH", "SHORT", "SELL")
    color_icon = "🔴" if is_pe else "🟢"

    comps = templates_facade().parse_contract_components(
        contract=d.contract or "", underlying=d.symbol
    )
    is_option = bool(
        comps["is_option"]
        or (d.contract and any(k in d.contract.upper() for k in (" CE", " PE", "CE", "PE")))
        or "OPTION" in (d.alert_type or "").upper()
        or "GAMMA" in (d.alert_type or "").upper()
    )
    is_futures = bool(comps["is_futures"] or (d.contract and "FUT" in d.contract.upper()))
    _d_seg = str(getattr(d, "segment", None) or "").upper()
    _d_exch = str(getattr(d, "exchange", None) or "").upper()
    is_fno = bool(
        is_option
        or is_futures
        or _d_seg in ("FNO", "NFO", "BFO", "FNO_INDEX", "FNO_STOCK", "MCX", "COMMODITY")
        or _d_exch in ("NFO", "BFO", "MCX")
        or (d.symbol and any(k in d.symbol.upper() for k in ("CE", "PE", "FUT")))
    )
    cmp_label = "Opt CMP" if is_option else "Spot CMP"

    is_crypto = bool(
        getattr(d, "segment", "") == "CRYPTO"
        or "CRYPTO" in str(getattr(d, "alert_type", "")).upper()
        or str(getattr(d, "contract", "")).upper().startswith("CRYPTO:")
        or str(getattr(d, "symbol", "")).upper().startswith("CRYPTO:")
        or str(getattr(d, "symbol", "")).upper().endswith("USDT")
        or str(getattr(d, "symbol", "")).upper().endswith("USDC")
        or str(getattr(d, "symbol", "")).upper().endswith("BTC")
        or getattr(d, "exchange", "") in ("CRYPTO", "BINANCE", "DERIBIT", "COINBASE")
    )
    cs = "$" if is_crypto else "₹"
    if is_crypto:
        if d.rationale:
            d.rationale = d.rationale.replace("₹", "$")
        if d.decisive_action:
            d.decisive_action = d.decisive_action.replace("₹", "$")
        if d.invalidation_reason:
            d.invalidation_reason = d.invalidation_reason.replace("₹", "$")

    opt_spec_line = ""
    if comps["is_option"] and comps["strike_str"]:
        exp_badge_str = (
            f" | <b>Expiry:</b> ⏳ {comps['expiry_badge']}" if comps["expiry_badge"] else ""
        )
        opt_spec_line = f"• <b>Underlying:</b> {comps['underlying']} | <b>Strike:</b> {comps['strike_display']}{exp_badge_str}\n"

    call_time_fmt, elapsed_fmt = templates_facade()._format_call_time_and_elapsed(
        d.call_time, d.timestamp
    )
    call_time_part = (
        f" · 📞 <b>Call Given:</b> {call_time_fmt}{elapsed_fmt}" if call_time_fmt else ""
    )
    ref_line = (
        f"🏷️ <b>Ref:</b> <code>{getattr(d, 'signal_id', None)}</code>{call_time_part}"
        if getattr(d, "signal_id", None)
        else (f"📞 <b>Call Given:</b> {call_time_fmt}{elapsed_fmt}" if call_time_fmt else "")
    )
    footer_line = f"\n{ref_line}" if ref_line else ""
    if "cmp_label" in locals():
        state.cmp_label = locals()["cmp_label"]
    if "color_icon" in locals():
        state.color_icon = locals()["color_icon"]
    if "compute_display_cost_be" in locals():
        state.compute_display_cost_be = locals()["compute_display_cost_be"]
    if "contract_title" in locals():
        state.contract_title = locals()["contract_title"]
    if "cs" in locals():
        state.cs = locals()["cs"]
    if "d" in locals():
        state.d = locals()["d"]
    if "env_tag" in locals():
        state.env_tag = locals()["env_tag"]
    if "footer_line" in locals():
        state.footer_line = locals()["footer_line"]
    if "is_crypto" in locals():
        state.is_crypto = locals()["is_crypto"]
    if "is_fno" in locals():
        state.is_fno = locals()["is_fno"]
    if "opt_spec_line" in locals():
        state.opt_spec_line = locals()["opt_spec_line"]
    if "update_prefix" in locals():
        state.update_prefix = locals()["update_prefix"]
    return None
