"""
bot/cards/auto_alert_greeks.py — Options Greeks, OI/RVOL metrics, confidence, ETA & order-flow telemetry.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from config.constants import IST
from market.instruments import format_strike
from bot.cards._facade import templates_facade

logger = logging.getLogger("bot.alert_templates")


def _aa_render_greeks_and_metrics(state: Any) -> Optional[str]:
    alert = state.alert
    actionable_plan = state.actionable_plan
    cand_ltp = state.cand_ltp
    clean_hl = state.clean_hl
    get_lot_size = state.get_lot_size
    inst = state.inst
    inst_contract = state.inst_contract
    intraday_squareoff_cutoff = state.intraday_squareoff_cutoff
    is_crypto = state.is_crypto
    is_options_alert = state.is_options_alert
    lot_sz = state.lot_sz
    ls = state.ls
    opt_cmp = state.opt_cmp
    opt_tok = state.opt_tok
    plan_str = state.plan_str
    spot_ref = state.spot_ref
    if is_options_alert:
        opt_cmp = getattr(alert, "option_premium", None)
        if opt_cmp is None and isinstance(actionable_plan.get("option_plan"), dict):
            opt_cmp = actionable_plan["option_plan"].get("entry_premium")
        spot_ref = float(getattr(alert, "underlying_spot", 0) or 0)
        if opt_cmp is not None and spot_ref > 0 and opt_cmp >= (spot_ref * 0.35):
            opt_cmp = None
        if opt_cmp is None:
            cand_ltp = getattr(alert, "ltp", None)
            if cand_ltp is not None and (spot_ref <= 0 or cand_ltp < (spot_ref * 0.35)):
                opt_cmp = cand_ltp

        # Sanitize clean_hl for options alerts: strip underlying spot SL and R:R from headline,
        # and convert spot-scale "@ ₹<spot>" tokens into explicit "(Spot: ₹<spot>)" so spot
        # prices never masquerade as option premiums beside the contract badge.
        if clean_hl:
            clean_hl = re.sub(r"\|\s*SL\s*₹?[\d,.]+", "", clean_hl)
            clean_hl = re.sub(r"\|\s*R:R\s*[\d.:]+", "", clean_hl)
            clean_hl = re.sub(r"\bat\s+(₹[\d,.]+(?:–|-|—)₹[\d,.]+)", r"(Spot: \1)", clean_hl)
            m_at_hl = re.search(r"@\s*₹?\s*([\d,]+(?:\.\d+)?)", clean_hl)
            if m_at_hl:
                try:
                    at_px = float(m_at_hl.group(1).replace(",", ""))
                    is_spot_at_px = (spot_ref > 0 and at_px >= (spot_ref * 0.35)) or (
                        opt_cmp and opt_cmp > 0 and at_px > (opt_cmp * 3.0)
                    )
                    if is_spot_at_px:
                        clean_hl = re.sub(
                            r"@\s*(₹\s*[\d,]+(?:\.\d+)?)",
                            lambda m: (
                                ""
                                if (plan_str and "(Spot:" in plan_str)
                                else f"(Spot: {m.group(1).strip()})"
                            ),
                            clean_hl,
                            count=1,
                        )
                except (ValueError, TypeError) as e_hl_px:
                    logger.debug(
                        f"[bot.alert_templates] Headline spot-check parse skipped: {e_hl_px}"
                    )
            clean_hl = re.sub(r"\s+", " ", clean_hl).strip(" |·-")

        # Check if clean_hl already mentions entry or CMP price to avoid confusing duplicates
        hl_price = None
        try:
            m = re.search(r"@\s*₹?\s*([\d,]+(?:\.\d+)?)", clean_hl)
            if m:
                hl_price = float(m.group(1).replace(",", ""))
        except Exception:
            hl_price = None

        has_matching_hl_price = (
            hl_price is not None and opt_cmp is not None and abs(opt_cmp - hl_price) <= 0.25
        )
        has_opt_cmp_in_plan = bool(plan_str and "(Opt CMP:" in plan_str)
        opt_bar = (
            f" | Opt CMP: <b>₹{opt_cmp:,.2f}</b>"
            if (
                opt_cmp
                and opt_cmp > 0
                and f"₹{opt_cmp:.1f}" not in clean_hl
                and f"₹{opt_cmp:,.2f}" not in clean_hl
                and not has_matching_hl_price
                and "@ ₹" not in clean_hl
                and not has_opt_cmp_in_plan
            )
            else ""
        )
        # Suppress Spot bar in headline if Spot is already detailed in the Action plan line
        has_spot_in_plan = bool(plan_str and "(Spot:" in plan_str)
        spot_bar = (
            f" · Spot: <b>₹{float(str(alert.underlying_spot).replace('₹', '').replace(',', '')):,.2f}</b>"
            if (
                getattr(alert, "underlying_spot", None)
                and "Spot:" not in clean_hl
                and not has_spot_in_plan
            )
            else ""
        )
        # Ensure clean_hl includes full display contract if strike is missing
        if (
            (inst is not None)
            and inst
            and (
                inst not in clean_hl
                and (
                    not getattr(alert, "strike", None)
                    or format_strike(alert.strike) not in clean_hl
                )
            )
        ):
            if clean_hl in ("BUY PE", "BUY CE", "BUY_PE", "BUY_CE"):
                clean_hl = f"BUY {inst}"
            elif clean_hl and clean_hl != alert.symbol and "·" not in clean_hl:
                clean_hl = f"{inst} · {clean_hl}"
            else:
                clean_hl = inst

        # Deduplicate redundant CE/PE tokens if present in clean_hl
        for opt_tok in ("CE", "PE"):
            if re.search(
                rf"\b(?:BUY|SELL)[_\s]+{opt_tok}\b.*?\b{opt_tok}\b", clean_hl, flags=re.IGNORECASE
            ):
                clean_hl = re.sub(
                    rf"\b(BUY|SELL)[_\s]+{opt_tok}\s*[·\-]?\s*",
                    r"\1 ",
                    clean_hl,
                    flags=re.IGNORECASE,
                )
                clean_hl = re.sub(r"\s+", " ", clean_hl).strip()
            if re.search(
                rf"\b{opt_tok}\b.*?[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b",
                clean_hl,
                flags=re.IGNORECASE,
            ):
                clean_hl = re.sub(
                    rf"\s*[·\-]\s*(?:BUY|SELL)[_\s]+{opt_tok}\b", "", clean_hl, flags=re.IGNORECASE
                ).strip()

        hl_lot_sz = (
            getattr(alert, "lot_size", None)
            or (actionable_plan.get("lot_size") if isinstance(actionable_plan, dict) else None)
            or (lot_sz if (lot_sz is not None) else None)
        )
        if not hl_lot_sz:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(getattr(alert, "symbol", "") or inst_contract)
                if ls and ls > 1:
                    hl_lot_sz = ls
            except Exception:
                hl_lot_sz = None

        clean_hl = templates_facade().format_signal_badge_and_lot(
            clean_hl,
            symbol=getattr(alert, "symbol", ""),
            lot_size=hl_lot_sz,
            direction=getattr(alert, "direction", ""),
        )
        hl_line = f"<b>{clean_hl}</b>{spot_bar}{opt_bar}" if clean_hl else f"<b>{alert.symbol}</b>"
    else:
        is_curr = (
            getattr(alert, "exchange", "") == "CDS"
            or getattr(alert, "segment", "") == "CURRENCY"
            or getattr(alert, "alert_type", "") in ("CURRENCY_BREAKOUT", "CURRENCY_BREAKDOWN")
        )
        is_comm = (
            getattr(alert, "exchange", "") == "MCX"
            or getattr(alert, "segment", "") == "COMMODITY"
            or getattr(alert, "alert_type", "") == "COMMODITY_MOMENTUM"
        )
        if is_crypto:
            # Check if clean_hl already mentions the spot/entry price to prevent redundant duplicate:
            # e.g. "BTCUSDT Demand Order Block Reclaim @ $84,893.89 · Spot CMP: $84,893.89"
            already_has_price = False
            if alert.ltp and alert.ltp > 0:
                p_int = f"{int(alert.ltp):,}"
                p_2f = f"{alert.ltp:,.2f}"
                p_1f = f"{alert.ltp:,.1f}"
                if (
                    "CMP:" in clean_hl
                    or "@ $" in clean_hl
                    or f"${p_2f}" in clean_hl
                    or f"${p_1f}" in clean_hl
                    or f"${p_int}" in clean_hl
                ):
                    already_has_price = True
            spot_bar = (
                f" · Spot CMP: <b>${alert.ltp:,.2f}</b>"
                if (alert.ltp and not already_has_price)
                else ""
            )
        elif is_curr:
            # Currency pair CMP with 4 decimal places
            spot_bar = (
                f" · Pair CMP: <b>₹{alert.ltp:.4f}</b>"
                if (alert.ltp and f"₹{alert.ltp:.4f}" not in clean_hl and "CMP:" not in clean_hl)
                else ""
            )
        elif is_comm:
            spot_bar = (
                f" · CMP: <b>₹{alert.ltp:,.2f}</b>"
                if (
                    alert.ltp
                    and f"₹{alert.ltp:,.2f}" not in clean_hl
                    and f"₹{alert.ltp:,.1f}" not in clean_hl
                    and "CMP:" not in clean_hl
                )
                else ""
            )
        else:
            spot_bar = (
                f" · Spot CMP: <b>₹{alert.ltp:,.2f}</b>"
                if (
                    alert.ltp
                    and f"₹{alert.ltp}" not in clean_hl
                    and f"₹{alert.ltp:,.1f}" not in clean_hl
                    and f"₹{alert.ltp:,.2f}" not in clean_hl
                    and "Spot CMP:" not in clean_hl
                )
                else ""
            )

        eq_lot_sz = getattr(alert, "lot_size", None) or (
            actionable_plan.get("lot_size") if isinstance(actionable_plan, dict) else None
        )
        if not eq_lot_sz:
            try:
                from engine.position_sizer import get_lot_size

                ls = get_lot_size(getattr(alert, "symbol", "") or inst_contract)
                if ls and ls > 1:
                    eq_lot_sz = ls
            except Exception:
                eq_lot_sz = None

        clean_hl = templates_facade().format_signal_badge_and_lot(
            clean_hl,
            symbol=getattr(alert, "symbol", ""),
            lot_size=eq_lot_sz,
            direction=getattr(alert, "direction", ""),
        )
        hl_line = f"<b>{clean_hl}</b>{spot_bar}" if clean_hl else f"<b>{alert.symbol}</b>"

    # Compact horizon / ETA / style / confidence — goes at the bottom as a light footer tag
    horizon_val = getattr(alert, "time_horizon", None) or "INTRADAY"
    setup_style_val = getattr(alert, "setup_style", None) or "MOMENTUM_BREAKOUT"
    horizon_icons = {
        "SCALP": "⚡ SCALP (15–45m)",
        "INTRADAY_SCALP_ONLY": "⚡ SCALP (15–45m)",
        "INTRADAY": "⏱️ INTRADAY",
        "SWING_SHORT": "⚡ 2-5D SHORT SWING",
        "SWING_MID": "📈 1-4W MID SWING",
        "POSITIONAL": "🏛️ LONG POSITIONAL",
        "LONG_TERM": "🏛️ LONG POSITIONAL",
        "MULTIBAGGER": "🚀 MULTIBAGGER",
        "ROLLING_24H": "🪙 24H ROLLING",
    }
    horizon_display = horizon_icons.get(horizon_val, f"⏱️ {horizon_val}")
    eta_val = getattr(alert, "eta_label", None)
    from market.instruments import COMMODITY_SYMBOLS

    _sym_clean_eta = (
        str(getattr(alert, "symbol", "") or "")
        .replace("MCX:", "")
        .replace("NSE:", "")
        .strip()
        .upper()
    )
    _ex_eta = str(getattr(alert, "exchange", "") or "NSE").upper()
    _seg_eta = str(getattr(alert, "segment", "") or "").upper()
    is_mcx_eta = _ex_eta == "MCX" or _seg_eta == "COMMODITY" or _sym_clean_eta in COMMODITY_SYMBOLS
    if (
        not eta_val
        or (is_crypto and "15:15" in str(eta_val))
        or (is_mcx_eta and "15:15" in str(eta_val))
    ):
        if is_crypto:
            eta_val = "24h Rolling"
        else:
            from market.rule_schedule import intraday_squareoff_cutoff

            th_u = str(horizon_val).upper()
            ex_u = _ex_eta
            is_deriv_eta = bool(
                ex_u in ("NFO", "BFO")
                or getattr(alert, "contract_symbol", None)
                or getattr(alert, "strike", None)
            )
            sq_eta_str = intraday_squareoff_cutoff(
                datetime.now(IST).date(), is_derivative=is_deriv_eta
            ).strftime("%H:%M")
            if th_u in ("SCALP", "INTRADAY_SCALP_ONLY"):
                eta_val = "15–45m Scalp"
            elif th_u == "INTRADAY":
                eta_val = "Today 23:15 IST" if is_mcx_eta else f"Today by {sq_eta_str} IST"
            elif th_u == "SWING_SHORT":
                eta_val = "2–5 Sessions"
            elif th_u == "SWING_MID":
                eta_val = "1–4 Weeks"
            elif th_u in ("LONG_TERM", "POSITIONAL"):
                eta_val = "1–6 Months"
            elif th_u == "MULTIBAGGER":
                eta_val = "6–24 Months"
            elif th_u == "ROLLING_24H":
                eta_val = "24h Rolling"
            else:
                eta_val = f"Today {sq_eta_str} IST"

    conf_val = None
    metrics_dict = getattr(alert, "metrics", None)
    if isinstance(metrics_dict, dict):
        conf_val = metrics_dict.get("inflection_score") or metrics_dict.get("conviction_score")
    if conf_val is None:
        conf_val = getattr(alert, "confidence", None)
    if conf_val is None and isinstance(metrics_dict, dict):
        conf_val = metrics_dict.get("confidence")
    if conf_val is not None:
        try:
            c_flt = float(conf_val)
            if 0.0 < c_flt <= 1.0:
                conf_val = int(round(c_flt * 100))
            else:
                conf_val = int(round(c_flt))
        except (ValueError, TypeError) as e_conf:
            logger.debug(f"[AlertTemplates] Confidence parse exception: {e_conf}")
    tier_tag = ""
    m_dict = (
        getattr(alert, "metrics", None) if isinstance(getattr(alert, "metrics", None), dict) else {}
    )
    c_tier = m_dict.get("conviction_tier") or (
        actionable_plan.get("conviction_tier") if isinstance(actionable_plan, dict) else None
    )
    if c_tier == "APEX_CONFLUENCE" or getattr(alert, "is_apex_confluence", False):
        tier_tag = " [💎 APEX]"
    elif c_tier == "HIGH_CONVICTION":
        tier_tag = " [⚡ HIGH]"
    elif c_tier == "DEFINED_RISK_ONLY":
        tier_tag = " [🛡️ SPREAD]"
    conf_badge = f" | 🧠 <b>Confidence:</b> <b>{conf_val or 85}%</b>{tier_tag}"
    style_short = setup_style_val.replace("_", " ")
    if is_crypto:
        horizon_line = (
            f"• <b>Horizon:</b> 🪙 24h Rolling | <b>Style:</b> <i>{style_short}</i>{conf_badge}"
        )
    else:
        horizon_line = f"• <b>Horizon:</b> {horizon_display} | 🎯 <b>ETA:</b> <b>{eta_val}</b> | <b>Style:</b> <i>{style_short}</i>{conf_badge}"

    # Order flow / broker depth provenance
    order_flow = getattr(alert, "order_flow_signals", None) or {}
    live_broker = order_flow.get("live_broker_connected", False)
    provenance = order_flow.get("provenance", "")
    obi = order_flow.get("obi_ratio", 0.0)

    # Check segment coverage for connected broker
    from brokers.session import get_data_broker_key

    active_broker_key = (get_data_broker_key() or "").lower()
    exch_upper = str(getattr(alert, "exchange", "") or "").upper()
    is_non_equity_segment = exch_upper in ("MCX", "CDS", "CRYPTO", "BINANCE")
    is_broker_unsupported_segment = is_non_equity_segment and active_broker_key in (
        "mstock",
        "groww",
    )

    if (live_broker and not is_broker_unsupported_segment) or provenance in (
        "LIVE_BROKER_L2",
        "LIVE_BROKER_REST",
        "LIVE_BROKER_FEED",
        "REAL_FEED",
        "LIVE_QUOTE",
    ):
        if obi and abs(float(obi)) > 0:
            depth_badge = f"🟢 <i>L2 Depth (OBI: {obi:+.2f})</i>"
        else:
            depth_badge = "🟢 <i>LIVE BROKER FEED</i>"
    elif is_non_equity_segment and is_broker_unsupported_segment:
        depth_badge = (
            "⚠️ <i>DELAYED FEED (yfinance)</i>"
            if exch_upper in ("MCX", "CDS")
            else "⚡ <i>CRYPTO TICK STREAM</i>"
        )
    elif provenance in ("SYNTHETIC_L1", "SYNTHETIC", "MOCK") or (
        getattr(alert, "environment", "") in ("TEST", "SIMULATION")
    ):
        depth_badge = "⚠️ <i>SYNTHETIC L1</i>"
    elif getattr(alert, "is_live", True) and getattr(alert, "environment", "LIVE") == "LIVE":
        depth_badge = "🟢 <i>LIVE BROKER FEED</i>"
    else:
        depth_badge = f"ℹ️ <i>{provenance or 'MARKET FEED'}</i>"

    # ── Compact sector + key metrics (single line) ─────────────────────────────
    sector_line_str = ""
    signals_line_str = ""
    if "actionable_plan" in locals():
        state.actionable_plan = locals()["actionable_plan"]
    if "c_tier" in locals():
        state.c_tier = locals()["c_tier"]
    if "clean_hl" in locals():
        state.clean_hl = locals()["clean_hl"]
    if "depth_badge" in locals():
        state.depth_badge = locals()["depth_badge"]
    if "hl_line" in locals():
        state.hl_line = locals()["hl_line"]
    if "horizon_line" in locals():
        state.horizon_line = locals()["horizon_line"]
    if "plan_str" in locals():
        state.plan_str = locals()["plan_str"]
    if "sector_line_str" in locals():
        state.sector_line_str = locals()["sector_line_str"]
    if "signals_line_str" in locals():
        state.signals_line_str = locals()["signals_line_str"]
    return None
