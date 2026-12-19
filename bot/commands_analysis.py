"""
bot/commands_analysis.py
────────────────────────
Telegram analysis, brief, radar, EOD, flows, earnings, events, and macro commands.
Extracted cleanly from ``bot/telegram_bot.py`` (re-exported there for compatibility).
Delegates shared delivery/state helpers through ``bot.telegram_bot`` so monkeypatches
and runtime state remain single-source-of-truth with zero circular imports.
"""

from __future__ import annotations

import asyncio
import logging
import os

from engine.alert_view_models.formatting import wrap_expandable_blockquote


def _tb():
    from bot import telegram_bot

    return telegram_bot


logger = logging.getLogger("chanakya.telegram")


async def cmd_analyze(update, context) -> None:
    """Handle /analyze SYMBOL — full multi-agent analysis, same as CLI."""
    if not context.args:
        await update.message.reply_text("Usage: /analyze RELIANCE")
        return

    symbol = context.args[0].upper()
    await update.message.reply_text(
        f"🔍 Running full analysis on {symbol}...\n"
        f"(7 analysts + debate + synthesis — takes 3-4 min)"
    )

    def _run_analysis() -> tuple:
        """Synchronous full pipeline — run in executor to avoid blocking event loop."""
        _tb()._suppress_output.active = True
        # Log to file — stdout and logging are both suppressed on this thread
        import tempfile
        import pathlib

        _logfile = pathlib.Path(tempfile.gettempdir()) / "tg_analyze.log"

        def _log(msg):  # noqa: E731
            with open(_logfile, "a") as f:
                f.write(f"{msg}\n")

        try:
            _log(f"Starting analysis for {symbol}")
            from agent.tools import build_registry
            from agent.multi_agent import MultiAgentAnalyzer, compute_scorecard
            from agent.core import get_provider

            os.environ["_CLI_BATCH_MODE"] = "1"
            registry = build_registry()
            _log("Registry built")
            provider = get_provider()
            _log(f"Provider: {provider}")
            analyzer = MultiAgentAnalyzer(registry, provider, verbose=False)

            # Run all 7 analysts
            reports = []
            for i, a in enumerate(analyzer.analysts):
                try:
                    _log(f"Analyst {i + 1}/{len(analyzer.analysts)}: {a.__class__.__name__}")
                    reports.append(a.analyze(symbol))
                except Exception as ex:
                    _log(f"Analyst {a.__class__.__name__} failed: {ex}")

            _log(f"Got {len(reports)} reports, computing scorecard")
            scorecard = compute_scorecard(reports)

            verdict_emoji = {"BULLISH": "🟢", "BEARISH": "🔴", "NEUTRAL": "🟡"}
            analyst_lines = []
            for r in reports:
                if not r.error:
                    e = verdict_emoji.get(r.verdict, "⚪")
                    analyst_lines.append(f"{e} {r.analyst}: {r.verdict} ({r.confidence}%)")

            # Run debate + synthesis
            _log("Running debate")
            debate = analyzer._run_debate(symbol, "NSE", reports)
            _log("Running synthesis")
            synthesis = analyzer._run_synthesis(symbol, "NSE", reports, debate)
            _log("Pipeline complete")

            # ── Message 1: analyst scorecard ─────────────────────
            score_emoji = verdict_emoji.get(scorecard.verdict, "🟡")
            msg1_head = (
                f"📊 {symbol} — Full Analysis\n\n"
                f"{score_emoji} Scorecard: {scorecard.verdict} ({scorecard.weighted_total:+.1f})\n"
                f"Agreement: {scorecard.agreement:.0f}%"
            )
            if scorecard.conflicts:
                msg1_head += f"\nConflicts: {', '.join(scorecard.conflicts)}"
            msg1_html = _tb()._md_to_html(msg1_head)
            if analyst_lines:
                analyst_block = wrap_expandable_blockquote(
                    _tb()._md_to_html("\n".join(analyst_lines))
                )
                msg1 = f"{msg1_html}\n{analyst_block}"[:4000]
            else:
                msg1 = msg1_html[:4000]

            # ── Message 2: debate ─────────────────────────────────
            msg2 = ""
            if debate:
                debate_head = ["🥊 Bull vs Bear Debate"]
                if debate.winner:
                    win_e = "🟢" if debate.winner == "BULL" else "🔴"
                    debate_head.append(f"Verdict: {win_e} {debate.winner} prevailed")
                debate_details: list[str] = []
                if debate.bull_argument:
                    debate_details.append(
                        f"🟢 BULL (Round 1)\n{debate.bull_argument.strip()[:800]}"
                    )
                if debate.bear_argument:
                    debate_details.append(
                        f"🔴 BEAR (Round 1)\n{debate.bear_argument.strip()[:800]}"
                    )
                if debate.bull_rebuttal:
                    debate_details.append(
                        f"🟢 BULL (Rebuttal)\n{debate.bull_rebuttal.strip()[:600]}"
                    )
                if debate.bear_rebuttal:
                    debate_details.append(
                        f"🔴 BEAR (Rebuttal)\n{debate.bear_rebuttal.strip()[:600]}"
                    )
                if debate.facilitator:
                    debate_details.append(f"🎙 Facilitator\n{debate.facilitator.strip()[:600]}")
                head_html = _tb()._md_to_html("\n".join(debate_head))
                if debate_details:
                    details_html = wrap_expandable_blockquote(
                        _tb()._md_to_html("\n\n".join(debate_details))
                    )
                    msg2 = f"{head_html}\n{details_html}"[:4000]
                else:
                    msg2 = head_html[:4000]

            # ── Message 3: synthesis ──────────────────────────────
            synth_text = (synthesis or "").strip()[:3600]
            if synth_text:
                synth_lines = synth_text.splitlines()
                if len(synth_lines) > 4:
                    lead = _tb()._md_to_html("\n".join(synth_lines[:3]))
                    rest = wrap_expandable_blockquote(_tb()._md_to_html("\n".join(synth_lines[3:])))
                    msg3 = f"🧠 <b>Synthesis</b>\n\n{lead}\n{rest}"[:4000]
                else:
                    msg3 = _tb()._md_to_html(f"🧠 Synthesis\n\n{synth_text}")[:4000]
            else:
                msg3 = ""

            os.environ.pop("_CLI_BATCH_MODE", None)
            _log(f"Returning msgs: {len(msg1)} / {len(msg2)} / {len(msg3)} chars")
            return msg1, msg2, msg3

        except Exception as e:
            os.environ.pop("_CLI_BATCH_MODE", None)
            import traceback

            _log(f"FAILED: {e}\n{traceback.format_exc()}")
            return f"Analysis failed: {e}", "", ""
        finally:
            _tb()._suppress_output.active = False

    try:
        loop = asyncio.get_running_loop()
        result = await asyncio.wait_for(
            loop.run_in_executor(None, _run_analysis),
            timeout=300,  # 5 minute hard timeout
        )
        msg1, msg2, msg3 = (
            result if isinstance(result, tuple) and len(result) == 3 else (str(result), "", "")
        )
        # Telegram limit is 4096 chars per message (HTML already prepared above).
        if msg1:
            await update.message.reply_text(msg1[:4000], parse_mode="HTML")
        if msg2:
            await update.message.reply_text(msg2[:4000], parse_mode="HTML")
        if msg3:
            await update.message.reply_text(msg3[:4000], parse_mode="HTML")
        if not msg1:
            await update.message.reply_text("Analysis completed but produced no output.")
    except asyncio.TimeoutError:
        await update.message.reply_text("⏱ Analysis timed out after 5 minutes. Try again later.")
    except Exception as e:
        err = str(e)[:500]
        await update.message.reply_text(f"Analysis failed: {err}")


async def cmd_deepanalyze(update, context) -> None:
    """Handle /deepanalyze SYMBOL — full LLM deep analysis (11 calls)."""
    if not context.args:
        await update.message.reply_text("Usage: /deepanalyze RELIANCE")
        return

    symbol = context.args[0].upper()
    await update.message.reply_text(
        f"🔬 Running deep analysis on {symbol}...\n"
        f"(11 LLM calls — every analyst uses AI — takes 7-10 min)"
    )

    def _run_deep() -> tuple:
        _tb()._suppress_output.active = True
        import tempfile
        import pathlib

        _logfile = pathlib.Path(tempfile.gettempdir()) / "tg_deepanalyze.log"

        def _log(msg):
            with open(_logfile, "a") as f:
                f.write(f"{msg}\n")

        try:
            _log(f"Starting deep analysis for {symbol}")
            from agent.tools import build_registry
            from agent.deep_agent import DeepAnalyzer
            from agent.core import get_provider

            os.environ["_CLI_BATCH_MODE"] = "1"
            registry = build_registry()
            provider = get_provider()
            deep = DeepAnalyzer(registry, provider, verbose=False)

            # Run the full pipeline — returns a text report
            full_report = deep.analyze(symbol)
            _log(f"Deep analysis complete, report length: {len(full_report or '')}")

            if not full_report:
                return "Deep analysis produced no output.", "", ""

            # Split into 3 telegram-friendly messages
            # Message 1: analyst scorecard section
            # Message 2: debate section
            # Message 3: synthesis section
            parts = full_report.split("=" * 60)

            msg1 = f"🔬 {symbol} — Deep Analysis (Full LLM)\n\n"
            msg2 = ""
            msg3 = ""

            # Parse sections from the report
            for i, part in enumerate(parts):
                stripped = part.strip()
                if stripped.startswith("LLM ANALYST REPORTS"):
                    if i + 1 < len(parts):
                        body = parts[i + 1].strip()[:3500]
                        msg1 = (
                            f"🔬 <b>{symbol} — Deep Analysis (Full LLM)</b>\n\n"
                            + wrap_expandable_blockquote(_tb()._md_to_html(body))
                        )[:4000]
                elif stripped.startswith("BULL/BEAR DEBATE"):
                    if i + 1 < len(parts):
                        body = parts[i + 1].strip()[:3500]
                        msg2 = (
                            "🥊 <b>Deep Debate</b>\n\n"
                            + wrap_expandable_blockquote(_tb()._md_to_html(body))
                        )[:4000]
                elif stripped.startswith("FUND MANAGER SYNTHESIS"):
                    if i + 1 < len(parts):
                        body = parts[i + 1].strip()[:3500]
                        body_lines = body.splitlines()
                        if len(body_lines) > 4:
                            lead = _tb()._md_to_html("\n".join(body_lines[:3]))
                            rest = wrap_expandable_blockquote(
                                _tb()._md_to_html("\n".join(body_lines[3:]))
                            )
                            msg3 = f"🧠 <b>Deep Synthesis</b>\n\n{lead}\n{rest}"[:4000]
                        else:
                            msg3 = f"🧠 <b>Deep Synthesis</b>\n\n{_tb()._md_to_html(body)}"[:4000]

            # Fallback: if parsing didn't split well, send as chunks
            if not msg1 or msg1 == f"🔬 {symbol} — Deep Analysis (Full LLM)\n\n":
                msg1 = _tb()._md_to_html(full_report[:3800])
                msg2 = (
                    wrap_expandable_blockquote(_tb()._md_to_html(full_report[3800:7400]))
                    if len(full_report) > 3800
                    else ""
                )
                msg3 = (
                    wrap_expandable_blockquote(_tb()._md_to_html(full_report[7400:11000]))
                    if len(full_report) > 7400
                    else ""
                )

            os.environ.pop("_CLI_BATCH_MODE", None)
            return msg1, msg2, msg3

        except Exception as e:
            os.environ.pop("_CLI_BATCH_MODE", None)
            import traceback

            _log(f"FAILED: {e}\n{traceback.format_exc()}")
            return f"Deep analysis failed: {e}", "", ""
        finally:
            _tb()._suppress_output.active = False

    try:
        loop = asyncio.get_running_loop()
        result = await asyncio.wait_for(
            loop.run_in_executor(None, _run_deep),
            timeout=600,  # 10 minute timeout for deep analysis
        )
        msg1, msg2, msg3 = (
            result if isinstance(result, tuple) and len(result) == 3 else (str(result), "", "")
        )
        if msg1:
            await update.message.reply_text(msg1[:4000], parse_mode="HTML")
        if msg2:
            await update.message.reply_text(msg2[:4000], parse_mode="HTML")
        if msg3:
            await update.message.reply_text(msg3[:4000], parse_mode="HTML")
        if not msg1:
            await update.message.reply_text("Deep analysis completed but produced no output.")
    except asyncio.TimeoutError:
        await update.message.reply_text("⏱ Deep analysis timed out after 10 minutes.")
    except Exception as e:
        err = str(e)[:500]
        await update.message.reply_text(f"Deep analysis failed: {err}")


async def cmd_brief(update, context) -> None:
    """Handle /brief — market snapshot."""
    try:
        from market.indices import get_market_snapshot

        snap = get_market_snapshot()
        nifty = snap.nifty
        vix = snap.vix

        n_emoji = "📈" if nifty.change_pct >= 0 else "📉"
        await update.message.reply_text(
            f"🇮🇳 Market Brief\n\n"
            f"{n_emoji} NIFTY: {nifty.ltp:,.0f} ({nifty.change_pct:+.2f}%)\n"
            f"{'📈' if snap.banknifty.change_pct >= 0 else '📉'} BANKNIFTY: {snap.banknifty.ltp:,.0f} ({snap.banknifty.change_pct:+.2f}%)\n"
            f"⚡ VIX: {vix.ltp:.1f}\n"
            f"\nPosture: {snap.posture}\n{snap.posture_reason}"
        )
    except Exception as e:
        await update.message.reply_text(f"Brief failed: {e}")


async def cmd_strike_radar(update, context) -> None:
    """Handle /strikes or /battleplan — 09:10 IST Pre-Market Index Strike Radar."""
    try:
        from market.indices import get_premarket_battle_plan, format_premarket_strike_radar

        loop = asyncio.get_running_loop()

        def _get():
            plan = get_premarket_battle_plan(
                ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]
            )
            return format_premarket_strike_radar(plan)

        text = await loop.run_in_executor(None, _get)
        await update.message.reply_text(text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Strike radar failed: {e}")


async def cmd_orb_radar(update, context) -> None:
    """Handle /orb — 09:18 IST Opening Range Breakout (ORB) Radar."""
    try:
        from market.indices import get_opening_range_battle_plan, format_opening_range_radar

        loop = asyncio.get_running_loop()

        def _get():
            plan = get_opening_range_battle_plan(
                ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"]
            )
            return format_opening_range_radar(plan)

        text = await loop.run_in_executor(None, _get)
        await update.message.reply_text(text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Opening range radar failed: {e}")


async def cmd_eod(update, context) -> None:
    """Handle /eod [date] — daily institutional post-market audit & strategic report + Excel workbook."""
    target_date = context.args[0].strip() if (context.args and len(context.args) > 0) else None
    prompt_date = target_date or "today"
    await update.message.reply_text(
        f"⏳ Generating Institutional EOD Report for {prompt_date}... Please wait."
    )
    try:
        loop = asyncio.get_running_loop()

        def _run_eod():
            from engine.eod_report_generator import EODReportGenerator, get_reports_dir

            gen = EODReportGenerator()
            rep = gen.generate(target_date)
            gen.save_to_disk(rep)
            xlsx_path = get_reports_dir() / f"eod_{rep.date_str}.xlsx"
            return rep.to_telegram_chunks(), xlsx_path, rep.date_str

        result = await loop.run_in_executor(None, _run_eod)
        chunks, xlsx_path, rep_date = (
            result
            if isinstance(result, tuple) and len(result) == 3
            else (result, None, prompt_date)
        )
        for chunk in chunks:
            try:
                await update.message.reply_text(chunk, parse_mode="HTML")
            except Exception:
                import re as _re

                clean = _re.sub(r"<[^>]+>", "", chunk)
                await update.message.reply_text(clean)

        if xlsx_path and xlsx_path.exists() and hasattr(update.message, "reply_document"):
            try:
                with open(xlsx_path, "rb") as f_xlsx:
                    await update.message.reply_document(
                        document=f_xlsx,
                        filename=xlsx_path.name,
                        caption=f"📊 ChanakyaTrade EOD Workbook ({rep_date})",
                    )
            except Exception as e_doc:
                logger.debug(f"[TelegramBot] EOD Excel attachment skipped: {e_doc}")
    except Exception as e:
        await update.message.reply_text(f"❌ Failed to generate EOD report: {e}")


async def cmd_flows(update, context) -> None:
    """Handle /flows — FII/DII intelligence."""
    try:
        from market.flow_intel import get_flow_analysis

        a = get_flow_analysis()
        fii_icon = "🟢" if a.fii_net_today >= 0 else "🔴"
        dii_icon = "🟢" if a.dii_net_today >= 0 else "🔴"
        sig_icon = (
            "🟢" if "BULL" in a.signal.upper() else ("🔴" if "BEAR" in a.signal.upper() else "🟡")
        )

        lines = [
            "💰 <b>Institutional Flows (FII/DII)</b>\n",
            f"• <b>FII Today:</b> {fii_icon} <code>{a.fii_net_today:+,.0f} Cr</code> (Streak: <code>{a.fii_streak}d</code>)",
            f"• <b>DII Today:</b> {dii_icon} <code>{a.dii_net_today:+,.0f} Cr</code>",
            f"• <b>FII 5-Day:</b> <code>{a.fii_5d_net:+,.0f} Cr</code>",
        ]
        if a.divergence:
            lines.append(f"• ⚠️ <b>Divergence:</b> <code>{a.divergence_type}</code>")

        lines.append(
            f"\n<b>Bias:</b> {sig_icon} <b>{a.signal}</b> · Conviction: <code>{a.confidence}%</code>"
        )
        if a.signal_reason:
            lines.append(f"<blockquote expandable><b>Intel:</b> {a.signal_reason}</blockquote>")

        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Flow data failed: {e}")


async def cmd_earnings(update, context) -> None:
    """Handle /earnings."""
    try:
        from market.earnings import get_earnings_calendar, _current_quarter

        syms = [a.upper() for a in context.args] if context.args else None
        calendar = get_earnings_calendar(syms)

        if not calendar:
            await update.message.reply_text("No upcoming earnings found.")
            return

        lines = [f"📅 Earnings — {_current_quarter()}\n"]
        for e in calendar[:10]:
            move = f" (±{e.avg_move:.1f}%)" if e.avg_move else ""
            lines.append(f"  {e.symbol}: {e.result_date}{move}")

        await update.message.reply_text("\n".join(lines))
    except Exception as e:
        await update.message.reply_text(f"Earnings failed: {e}")


async def cmd_events(update, context) -> None:
    """Handle /events."""
    try:
        from engine.event_strategies import get_event_strategies

        strategies = get_event_strategies(days_ahead=7)

        if not strategies:
            await update.message.reply_text("No events in next 7 days.")
            return

        lines = ["📆 Event Strategies (7 days)\n"]
        for s in strategies:
            risk_emoji = {"LOW": "🟢", "MEDIUM": "🟡", "HIGH": "🔴"}.get(s.risk_level, "⚪")
            lines.append(f"{risk_emoji} {s.event} (in {s.days_away}d)")
            lines.append(f"   {s.strategy[:80]}")

        await update.message.reply_text("\n".join(lines))
    except Exception as e:
        await update.message.reply_text(f"Events failed: {e}")


async def cmd_macro(update, context) -> None:
    """Handle /macro."""
    try:
        from market.macro import get_macro_snapshot

        snap = get_macro_snapshot()
        lines = ["🌍 <b>Global Macro Dashboard</b>\n"]
        if snap.usdinr:
            chg_str = f" ({snap.usdinr_change:+.2f}%)" if snap.usdinr_change else ""
            icon = (
                "🔴"
                if (snap.usdinr_change or 0) > 0.1
                else ("🟢" if (snap.usdinr_change or 0) < -0.1 else "⚪")
            )
            lines.append(
                f"• <b>USD/INR:</b> <code>₹{snap.usdinr:.2f}</code> {icon}<code>{chg_str}</code>"
            )
        if snap.crude_oil:
            chg_str = f" ({snap.crude_change:+.1f}%)" if snap.crude_change else ""
            icon = (
                "🔴"
                if (snap.crude_change or 0) > 1.0
                else ("🟢" if (snap.crude_change or 0) < -1.0 else "⚪")
            )
            lines.append(
                f"• <b>Brent Crude:</b> <code>${snap.crude_oil:.1f}/bbl</code> {icon}<code>{chg_str}</code>"
            )
        if snap.gold:
            chg_str = f" ({snap.gold_change:+.1f}%)" if snap.gold_change else ""
            lines.append(f"• <b>Gold:</b> <code>${snap.gold:.0f}/oz</code> <code>{chg_str}</code>")
        if snap.us_10y:
            lines.append(f"• <b>US 10Y Yield:</b> <code>{snap.us_10y:.2f}%</code>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Macro failed: {e}")
