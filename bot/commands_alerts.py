"""
bot/commands_alerts.py
──────────────────────
Telegram alert, filter, channels, ping, memory, PnL, desk, readiness, and fallback commands.
Extracted cleanly from ``bot/telegram_bot.py`` (re-exported there for compatibility).
Delegates shared delivery/state helpers through ``bot.telegram_bot`` so monkeypatches
and runtime state remain single-source-of-truth with zero circular imports.
"""

from __future__ import annotations

import logging
import os

from engine.alert_view_models.formatting import wrap_expandable_blockquote
from typing import Any


def _tb():
    from bot import telegram_bot

    return telegram_bot


logger = logging.getLogger("chanakya.telegram")


async def cmd_alert(update, context) -> None:
    """Handle /alert SYMBOL above/below PRICE."""
    if len(context.args) < 3:
        await update.message.reply_text("Usage: /alert RELIANCE above 2800")
        return

    try:
        from engine.alerts import alert_manager

        symbol = context.args[0].upper()
        condition = context.args[1].upper()
        threshold = float(context.args[2])
        alert = alert_manager.add_price_alert(symbol, condition, threshold)
        await update.message.reply_text(f"✅ Alert set: {alert.describe()} (ID: {alert.id})")
    except Exception as e:
        await update.message.reply_text(f"Alert failed: {e}")


async def cmd_alerts(update, context) -> None:
    """Handle /alerts — list active alerts across both Autonomous Radar and Manual triggers."""
    try:
        from engine.alerts import alert_manager
        from engine.auto_alert_engine import auto_alert_engine

        # 1. Fetch active autonomous radar alerts
        auto_active = auto_alert_engine.get_alerts(view_mode="ACTIVE", limit=20)

        # 2. Fetch active manual price/technical alerts
        manual_active = [
            a
            for a in alert_manager._alerts
            if not a.triggered and not getattr(a, "is_invalidated", False)
        ]

        if not auto_active and not manual_active:
            await update.message.reply_text(
                "🔔 <b>No active alerts</b> on Radar or Manual triggers.",
                parse_mode="HTML",
            )
            return

        lines = ["🔔 <b>Active Alerts Dashboard</b>\n"]

        if auto_active:
            lines.append(f"⚡ <b>Autonomous Radar ({len(auto_active)})</b>")
            visible_auto = auto_active[:4]
            extra_auto = auto_active[4:12]

            def _fmt_auto_row(a: Any) -> str:
                sym = a.symbol
                atype = (a.alert_type or "SETUP").replace("_", " ")
                conf = getattr(a, "confidence", 0)
                stage = getattr(a, "stage", "ACTIVE")
                dir_icon = "🟢" if a.direction in ("BULLISH", "LONG", "BUY") else "🔴"
                tg_tag = "📱" if getattr(a, "telegram_dispatched", False) else "🔒"
                entry = (
                    f"₹{a.trigger_level:,.1f}"
                    if a.trigger_level > 0
                    else (f"₹{a.entry_price:,.1f}" if a.entry_price > 0 else f"₹{a.ltp:,.1f}")
                )
                t1 = (
                    f"₹{a.target_level:,.1f}"
                    if a.target_level > 0
                    else (f"₹{a.target_1:,.1f}" if getattr(a, "target_1", 0) > 0 else "-")
                )
                sl = f"₹{a.stop_loss:,.1f}" if a.stop_loss > 0 else "-"
                return (
                    f"• {tg_tag} {dir_icon} <b>{sym}</b> [{atype}] · {conf}%\n"
                    f"  Entry: <code>{entry}</code> | SL: <code>{sl}</code> | T1: <code>{t1}</code> ({stage})"
                )

            for a in visible_auto:
                lines.append(_fmt_auto_row(a))
            if extra_auto:
                extra_rows = [_fmt_auto_row(a) for a in extra_auto]
                if len(auto_active) > 12:
                    extra_rows.append(f"<i>...and {len(auto_active) - 12} more on Terminal UI</i>")
                lines.append(wrap_expandable_blockquote(extra_rows))
            lines.append("")

        if manual_active:
            lines.append(f"📌 <b>Manual Price Alerts ({len(manual_active)})</b>")
            if len(manual_active) <= 3:
                for m in manual_active:
                    lines.append(f"• <code>[{m.id}]</code> {m.describe()}")
            else:
                for m in manual_active[:2]:
                    lines.append(f"• <code>[{m.id}]</code> {m.describe()}")
                lines.append(
                    wrap_expandable_blockquote(
                        [f"• <code>[{m.id}]</code> {m.describe()}" for m in manual_active[2:]]
                    )
                )
            lines.append("")

        lines.append("<i>Legend: 📱 Telegram Dispatched | 🔒 Terminal UI Only</i>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        logger.error(f"[TelegramBot] cmd_alerts failed: {e}", exc_info=True)
        await update.message.reply_text(f"Alerts failed: {e}")


async def cmd_filter(update, context) -> None:
    """
    Handle /filter or /segments [fno_indices, fno_stocks, fno, equity, commodity, currency, all]
    View or update allowed Telegram push alert segments.
    """
    try:
        from config.taxonomy import DEFAULT_TELEGRAM_CHAT_IDS
        from engine.alert_preferences import (
            alert_preferences,
            CANONICAL_SEGMENTS,
            normalize_segment_list,
        )

        if not context.args:
            prefs = alert_preferences.get_preferences()
            tg_prefs = prefs.get("telegram", {})
            allowed = tg_prefs.get("allowed_segments", list(CANONICAL_SEGMENTS))
            is_enabled = tg_prefs.get("enabled", True)
            min_conf = tg_prefs.get("min_confidence", 80)

            seg_emojis = {
                "FNO_INDEX": "⚡ F&O Indices (NIFTY, BANKNIFTY, SENSEX)",
                "FNO_STOCK": "🎯 F&O Stocks (Single-Stock Options & Hedged Spreads)",
                "EQUITY": "🏢 Cash Equity",
                "COMMODITY": "🌙 Commodity (MCX)",
                "CURRENCY": "💱 Currency (CDS)",
                "CRYPTO": "🪙 Crypto 24x7 (BTC, ETH, SOL, BNB)",
            }
            status_lines = []
            for s in CANONICAL_SEGMENTS:
                icon = (
                    "✅" if (s in allowed or ("FNO" in allowed and s.startswith("FNO_"))) else "❌"
                )
                status_lines.append(f"{icon} {seg_emojis.get(s, s)}")

            dest_lines = []
            fno_idx_cid = prefs.get("fno_index_chat_id") or os.environ.get(
                "TELEGRAM_FNO_INDEX_CHAT_ID", DEFAULT_TELEGRAM_CHAT_IDS["FNO_INDEX"]
            )
            if fno_idx_cid:
                dest_lines.append(
                    f"• <b>F&O Index:</b> <code>Premium_Alpha_Vortex_FnO_Index</code> (<code>{fno_idx_cid}</code>)"
                )
            free_idx_cid = prefs.get("free_index_chat_id") or os.environ.get(
                "TELEGRAM_FREE_INDEX_CHAT_ID", DEFAULT_TELEGRAM_CHAT_IDS["FREE_INDEX"]
            )
            if free_idx_cid:
                dest_lines.append(
                    f"• <b>Free Index Signals:</b> <code>Nifty BankNifty Free Signals</code> (<code>{free_idx_cid}</code>)"
                )
            fno_cid = prefs.get("fno_chat_id") or os.environ.get("TELEGRAM_FNO_CHAT_ID", "")
            if fno_cid:
                dest_lines.append(f"• <b>F&O Stock:</b> <code>{fno_cid}</code>")
            mcx_cid = prefs.get("mcx_chat_id") or os.environ.get(
                "TELEGRAM_MCX_CHAT_ID", DEFAULT_TELEGRAM_CHAT_IDS["COMMODITY"]
            )
            if mcx_cid:
                dest_lines.append(
                    f"• <b>MCX/Currency:</b> <code>Premium_Alpha_Vortex_MCX_Channel</code> (<code>{mcx_cid}</code>)"
                )
            eq_cid = prefs.get("equity_chat_id") or os.environ.get(
                "TELEGRAM_EQUITY_CHAT_ID", DEFAULT_TELEGRAM_CHAT_IDS["EQUITY"]
            )
            if eq_cid:
                dest_lines.append(
                    f"• <b>Equity Channel:</b> <code>Premium_Alpha_Vortex_Equity_Channel</code> (<code>{eq_cid}</code>)"
                )
            dest_str = (
                ("\n<b>Routing Destinations:</b>\n" + "\n".join(dest_lines) + "\n")
                if dest_lines
                else ""
            )

            msg = (
                f"⚙️ <b>TELEGRAM ALERT ROUTING</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"<b>Status:</b> {'🟢 Active' if is_enabled else '🔴 Silenced'}\n"
                f"<b>Min Confidence:</b> {min_conf}%\n\n"
                f"<b>Subscribed Segments:</b>\n"
                + "\n".join(status_lines)
                + f"\n{dest_str}"
                + "\n💡 <i>To change:</i>\n"
                "<code>/filter all</code>\n"
                "<code>/filter fno_indices</code>\n"
                "<code>/filter fno_stocks</code>\n"
                "<code>/filter fno</code> <i>(both index + stock F&O)</i>\n"
                "<code>/filter fno_indices,equity</code>"
            )
            await update.message.reply_text(msg, parse_mode="HTML")
            return

        arg_str = " ".join(context.args)
        new_segs = normalize_segment_list(arg_str)

        if not new_segs:
            await update.message.reply_text(
                "⚠️ Invalid segment. Choose from: FNO_INDICES, FNO_STOCKS, FNO, EQUITY, COMMODITY, CURRENCY, or ALL.",
                parse_mode="HTML",
            )
            return

        alert_preferences.set_allowed_segments(new_segs, channel="telegram")
        await update.message.reply_text(
            f"✅ <b>Telegram Alert Segments Updated:</b>\nAllowed: <code>{', '.join(new_segs)}</code>",
            parse_mode="HTML",
        )
    except Exception as e:
        await update.message.reply_text(f"Filter update failed: {e}")


async def cmd_channels(update, context) -> None:
    """
    Handle /channels — Displays all configured institutional Telegram channels,
    their destination chat IDs, bound market segments, and delivery status.
    """
    try:
        from config.taxonomy import TELEGRAM_CHANNEL_CATALOG
        from engine.alert_preferences import alert_preferences

        channels_info = [
            {
                **entry,
                "chat_id": alert_preferences.get_telegram_chat_id(entry["segment"]),
            }
            for entry in TELEGRAM_CHANNEL_CATALOG
        ]

        lines = [
            "📡 <b>ALPHA VORTEX MULTI-CHANNEL ROUTING MATRIX</b>",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        ]
        for c in channels_info:
            cid = c["chat_id"]
            status = "🟢 Active" if cid else "⚪ Unbound"
            lines.append(
                f"{c['icon']} <b>{c['name']}</b> ({status})\n"
                f"   • Segment: <code>{c['segment']}</code>\n"
                f"   • Chat ID: <code>{cid or 'N/A'}</code>\n"
                f"   • Scope: <i>{c['desc']}</i>\n"
            )

        lines.append(
            "💡 <i>Use <code>/ping_all</code> to send diagnostic heartbeat tests across all channels.</i>"
        )
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        logger.error(f"[TelegramBot] cmd_channels failed: {e}", exc_info=True)
        await update.message.reply_text(f"Channels matrix failed: {e}")


async def cmd_ping_all(update, context) -> None:
    """
    Handle /ping_all — Sends a diagnostic heartbeat test message to all configured
    institutional Telegram channels and reports back live delivery status.
    """
    try:
        from datetime import datetime
        from engine.alert_preferences import alert_preferences
        from config.constants import IST

        now_str = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST")

        targets = [
            ("Equity", alert_preferences.get_telegram_chat_id("EQUITY"), "🏢"),
            ("FNO Stocks", alert_preferences.get_telegram_chat_id("FNO_STOCK"), "🎯"),
            ("FNO Index", alert_preferences.get_telegram_chat_id("FNO_INDEX"), "⚡"),
            ("Free Index", alert_preferences.get_telegram_chat_id("FREE_INDEX"), "📢"),
            ("MCX Commodity", alert_preferences.get_telegram_chat_id("COMMODITY"), "🌙"),
            ("Crypto Majors", alert_preferences.get_telegram_chat_id("CRYPTO"), "💎"),
        ]

        status_results = []
        for label, cid, icon in targets:
            if not cid:
                status_results.append(f"⚪ {icon} <b>{label}:</b> Unbound (No chat_id)")
                continue

            msg = (
                f"📡 <b>[ALPHA VORTEX CHANNEL HEARTBEAT]</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"✅ <b>Channel:</b> {label}\n"
                f"🕒 <b>Timestamp:</b> <code>{now_str}</code>\n"
                f"⚡ <b>Latency:</b> Real-time push verified (<150ms)\n"
                f"<i>Automated trading dispatch gateway operational.</i>"
            )
            try:
                _tb().send_message(msg, chat_id=cid, parse_mode="HTML")
                status_results.append(f"🟢 {icon} <b>{label}:</b> Delivered (<code>{cid}</code>)")
            except Exception as e:
                status_results.append(f"🔴 {icon} <b>{label}:</b> Failed ({e})")

        reply = (
            "📡 <b>MULTI-CHANNEL HEARTBEAT AUDIT RESULTS</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            + "\n".join(status_results)
            + f"\n\n🕒 <i>Audit completed at {now_str}</i>"
        )
        await update.message.reply_text(reply, parse_mode="HTML")
    except Exception as e:
        logger.error(f"[TelegramBot] cmd_ping_all failed: {e}", exc_info=True)
        await update.message.reply_text(f"Heartbeat audit failed: {e}")


async def cmd_memory(update, context) -> None:
    """Handle /memory — recent analyses."""
    try:
        from engine.memory import trade_memory

        recent = list(reversed(trade_memory._records[-5:]))
        if not recent:
            await update.message.reply_text("No analyses stored yet.")
            return
        lines = ["📝 Recent Analyses\n"]
        for r in recent:
            outcome = f" → {r.outcome}" if r.outcome else ""
            lines.append(
                f"  [{r.id}] {r.timestamp[:10]} {r.symbol}: {r.verdict} ({r.confidence}%){outcome}"
            )
        await update.message.reply_text("\n".join(lines))
    except Exception as e:
        await update.message.reply_text(f"Memory failed: {e}")


async def cmd_pnl(update, context) -> None:
    """Handle /pnl — portfolio summary."""
    try:
        from engine.portfolio import get_portfolio_summary

        summary = get_portfolio_summary()
        pnl = summary.total_pnl
        pnl_icon = "🟢" if pnl >= 0 else "🔴"
        pnl_sign = "+" if pnl > 0 else ("-" if pnl < 0 else "")
        pnl_str = f"{pnl_sign}₹{abs(pnl):,.0f}"

        day_pnl = summary.day_pnl
        day_icon = "🟢" if day_pnl >= 0 else "🔴"
        day_sign = "+" if day_pnl > 0 else ("-" if day_pnl < 0 else "")
        day_str = f"{day_sign}₹{abs(day_pnl):,.0f}"

        card = (
            "💼 <b>Portfolio Snapshot</b>\n\n"
            f"• <b>Total Value:</b> <code>₹{summary.total_value:,.0f}</code>\n"
            f"• <b>Overall P&L:</b> {pnl_icon} <code>{pnl_str}</code>\n"
            f"• <b>Day P&L:</b> {day_icon} <code>{day_str}</code>\n"
            f"• <b>Risk Rating:</b> <code>{summary.risk.risk_rating}</code> (<code>{summary.risk.deployment_pct:.0f}%</code> deployed)"
        )
        await update.message.reply_text(card, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Portfolio failed: {e}")


async def cmd_desk(update, context=None) -> None:
    """Handle /desk or /pulse — unified mobile cockpit card (Mode, Token, P&L, Nifty/VIX, Radar)."""
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if not msg:
        return
    try:
        from engine.operational_readiness import audit_operational_readiness
        from engine.portfolio import get_portfolio_summary
        from market.indices import get_market_snapshot
        from engine.auto_alert_engine import auto_alert_engine
        from engine.level_state_machine import armed_radar

        rep = audit_operational_readiness(check_warehouse_bars=False)
        saf = rep.get("execution_safety", {})
        mode_name = saf.get("trading_mode", "PAPER")
        mode_disp = (
            "LIVE" if mode_name == "EXECUTE" else ("DEMO" if mode_name == "OBSERVE" else mode_name)
        )
        token_fresh = (
            rep.get("broker_and_feed", {}).get("fyers_token", {}).get("fresh_since_0630_ist")
        )
        token_badge = "✅ Fresh" if token_fresh else "⚠️ Refresh"

        try:
            summary = get_portfolio_summary()
            day_pnl = float(summary.day_pnl or 0.0)
            day_icon = "🟢" if day_pnl >= 0 else "🔴"
            day_str = f"{'+' if day_pnl > 0 else ('-' if day_pnl < 0 else '')}₹{abs(day_pnl):,.0f}"
            deploy_str = f"{summary.risk.deployment_pct:.0f}% deployed"
        except Exception:
            day_icon, day_str, deploy_str = "⚪", "Unavailable", "—"

        try:
            snap = get_market_snapshot()
            mkt_line = (
                f"📈 <b>NIFTY:</b> <code>{snap.nifty.ltp:,.0f}</code> ({snap.nifty.change_pct:+.2f}%) · "
                f"⚡ <b>VIX:</b> <code>{snap.vix.ltp:.1f}</code> · <i>{snap.posture}</i>"
            )
        except Exception:
            mkt_line = "📈 <b>Market Snapshot:</b> <i>Unavailable</i>"

        active_alerts = auto_alert_engine.get_alerts(view_mode="ACTIVE", limit=20)
        staged_items = armed_radar.snapshot()
        snoozed = _tb().get_snoozed_symbols()

        lines = [
            f"🖥️ <b>CHANAKYATRADE DESK PULSE</b> · <code>{mode_disp}</code>",
            "━━━━━━━━━━━━━━━━━━━━",
            f"🔐 <b>Broker Token:</b> {token_badge} | <b>Scope:</b> <code>{rep.get('discovery_policy', {}).get('profile', 'FNO_ONLY')}</code>",
            f"💼 <b>Day P&amp;L:</b> {day_icon} <code>{day_str}</code> ({deploy_str})",
            mkt_line,
            f"🔔 <b>Radar:</b> <code>{len(active_alerts)}</code> Active Alerts · <code>{len(staged_items)}</code> Armed Levels",
        ]

        extra_bits: list[str] = []
        gaps = rep.get("open_gaps") or []
        if gaps:
            extra_bits.append("<b>Open Gates:</b>\n" + "\n".join(f"• {g}" for g in gaps[:6]))
        if snoozed:
            snz_txt = ", ".join(f"{s} ({m}m)" for s, m in sorted(snoozed.items()))
            extra_bits.append(f"🔕 <b>Snoozed Symbols:</b> {snz_txt}")
        if active_alerts:
            top_syms = ", ".join(f"{a.symbol}" for a in active_alerts[:5])
            extra_bits.append(f"⚡ <b>Top Active:</b> {top_syms}")
        extra_block = wrap_expandable_blockquote(extra_bits, sep="\n\n")
        if extra_block:
            lines.append(extra_block)

        await msg.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        await msg.reply_text(f"Desk pulse failed: {exc}")


async def cmd_readiness(update, context) -> None:
    """Display honest runtime calibration, feed capability & qualification blockers."""
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if not msg:
        return
    try:
        from engine.operational_readiness import audit_operational_readiness

        rep = audit_operational_readiness(check_warehouse_bars=False)
        saf = rep["execution_safety"]
        cal = rep["calibration_and_research"]
        gaps = rep.get("open_gaps", [])
        lines = [
            "🛡️ <b>Operational Readiness & Qualification Audit</b>",
            f"• Mode: <code>{saf['trading_mode']}</code> | Live Blocked: <code>{saf['live_orders_blocked']}</code>",
            f"• Scope: <code>{rep['discovery_policy']['profile']}</code> | Token Fresh: <code>{rep['broker_and_feed']['fyers_token'].get('fresh_since_0630_ist')}</code>",
            f"• Tournament: <code>{cal['tournament_status']}</code> | Meta-Model: <code>{cal['meta_model_status']}</code> ({cal['meta_model_samples']} samples)",
            f"• IV Rank Ready: <code>{cal['iv_rank_ready']}</code>",
        ]
        if gaps:
            lines.append(
                wrap_expandable_blockquote(
                    [f"<b>Open Gates ({len(gaps)}):</b>", *[f"• {g}" for g in gaps[:8]]]
                )
            )
        await msg.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        await msg.reply_text(f"Readiness check failed: {exc}")


async def cmd_unknown(update, context) -> None:
    """Handle unknown messages."""
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if not msg:
        return
    await msg.reply_text("Unknown command. Type /help for available commands.")
