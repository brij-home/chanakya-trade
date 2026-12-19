"""
bot/commands_scanners.py
────────────────────────
Telegram conviction, scan, movers, precursors, dryup, recalibrate, squeeze, asymmetric, and quantradar commands.
Extracted cleanly from ``bot/telegram_bot.py`` (re-exported there for compatibility).
Delegates shared delivery/state helpers through ``bot.telegram_bot`` so monkeypatches
and runtime state remain single-source-of-truth with zero circular imports.
"""

from __future__ import annotations

import asyncio
import logging

from engine.alert_view_models.formatting import wrap_expandable_blockquote


def _tb():
    from bot import telegram_bot

    return telegram_bot


logger = logging.getLogger("chanakya.telegram")


async def cmd_conviction(update, context) -> None:
    """Handle /conviction [SYMBOL] — 12-Factor Orthogonal Conviction Score."""
    symbol = context.args[0].upper() if context.args else "NIFTY"
    try:
        from engine.conviction_score import get_conviction_score
        from market.quotes import get_quote

        # Get spot price
        quotes = get_quote([f"NSE:{symbol}"])
        q = quotes.get(f"NSE:{symbol}")
        spot = float(q.last_price) if q and q.last_price else 0.0

        conviction = get_conviction_score(underlying=symbol, spot=spot)

        verdict_icon = {
            "MAX_CONVICTION": "🔥",
            "HIGH": "✅",
            "MODERATE": "⚠️",
            "WAIT": "🛑",
        }.get(conviction.verdict, "⚪")

        # Group factors by axis
        axis_scores: dict[str, list] = {}
        for f in conviction.factors:
            axis_scores.setdefault(f.axis, []).append(f)

        axis_icons = {
            "INSTITUTIONAL": "🏛️",
            "MACRO": "🌐",
            "OPTIONS": "⚡",
            "PRICE": "📊",
            "TIMING": "⏱️",
        }

        axis_summary = []
        for ax in ["INSTITUTIONAL", "MACRO", "OPTIONS", "PRICE", "TIMING"]:
            f_list = axis_scores.get(ax, [])
            if f_list:
                avg_score = sum(f.score for f in f_list) / len(f_list)
                icon = axis_icons.get(ax, "🔹")
                axis_summary.append(f"  {icon} {ax.title()}: <code>{avg_score:.1f}/10</code>")

        lines = [
            f"🎯 <b>{symbol} — 12-Factor Conviction Score</b>\n",
            f"Score: <b>{conviction.total_score}/100</b> ({verdict_icon} <b>{conviction.verdict}</b>)",
            f"Sizing: <b>{conviction.recommended_position_size}</b>",
            f"Factors: 🟢 {conviction.bullish_count}▲ | 🔴 {conviction.bearish_count}▼ | ⚪ {conviction.unavailable_count}—\n",
        ]

        if conviction.veto and conviction.veto.vetoed:
            lines.append(f"⛔ <b>VETO ACTIVE:</b> {conviction.veto.reason}\n")

        lines.append("<blockquote expandable><b>5-Axis Orthogonal Breakdown:</b>")
        lines.extend(axis_summary)

        # Highlight decisive factors
        sorted_factors = sorted(conviction.factors, key=lambda x: abs(x.score - 5), reverse=True)
        top_factors = sorted_factors[:4]
        lines.append("\n<b>Top Decisive Drivers:</b>")
        for f in top_factors:
            s_icon = "🟢" if f.signal == "BULLISH" else "🔴" if f.signal == "BEARISH" else "⚪"
            detail_clip = (f.detail[:75] + "...") if len(f.detail) > 75 else f.detail
            lines.append(f"  {s_icon} <b>{f.label}</b> (<code>{f.score}/10</code>): {detail_clip}")
        lines.append("</blockquote>")

        # Real Data-Driven Trade Plan (R:R & ETA)
        if conviction.trade_plan:
            tp = conviction.trade_plan
            asym_icon = "✅" if tp.is_asymmetry_viable else "⚠️"
            lines.append("\n<b>📐 Trade Plan (Zero Guesswork):</b>")
            lines.append(
                f"  • Direction: <b>{tp.direction}</b> @ <code>₹{tp.entry_price:,.1f}</code>"
            )
            lines.append(
                f"  • Invalidation (SL): <code>₹{tp.invalidation_stop:,.1f}</code> (-{tp.stop_distance_pts:,.1f} pts)"
            )
            lines.append(
                f"  • Target 1: <code>₹{tp.target_1:,.1f}</code> (+{tp.t1_distance_pts:,.1f} pts | <b>{tp.rr_t1}:1 R:R</b>) · ⏱️ {tp.eta_t1_str}"
            )
            lines.append(
                f"  • Target 2: <code>₹{tp.target_2:,.1f}</code> (+{tp.t2_distance_pts:,.1f} pts | <b>{tp.rr_t2}:1 R:R</b>) · ⏱️ {tp.eta_t2_str}"
            )
            lines.append(f"  • Expectancy: {asym_icon} <b>{tp.asymmetry_verdict}</b>")

            plan_notes: list[str] = []
            if tp.sl_rationale:
                plan_notes.append(f"• <b>SL Rationale:</b> <i>{tp.sl_rationale}</i>")
            if tp.t1_rationale:
                plan_notes.append(f"• <b>T1 Rationale:</b> <i>{tp.t1_rationale}</i>")
            if tp.t2_rationale:
                plan_notes.append(f"• <b>T2 Rationale:</b> <i>{tp.t2_rationale}</i>")
            if tp.structure_advice:
                plan_notes.append(f"• <b>Structure:</b> <i>{tp.structure_advice}</i>")
            if tp.session_clock_note:
                plan_notes.append(f"• <b>Clock:</b> <i>{tp.session_clock_note}</i>")
            if plan_notes:
                lines.append(wrap_expandable_blockquote(plan_notes))

        lines.append(f"\n<i>Calibrated as of: {conviction.as_of}</i>")
        await update.message.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Conviction scoring failed: {e}")


async def cmd_scan(update, context) -> None:
    """Handle /scan [UNIVERSE] or /radar — scans high-liquidity universe for breakout/gamma setups."""
    universe = context.args[0].lower() if context.args else "most_liquid_today"
    await update.message.reply_text(
        f"🔍 <b>Scanning '{universe.upper()}' for Breakouts & Gamma Surges...</b>\n"
        f"<i>Evaluating TTM squeeze coiling, volume expansion, options OI liquidation, and structural R:R...</i>",
        parse_mode="HTML",
    )

    def _run_scan() -> str:
        from analysis.universe import resolve_dynamic_universe, THEMATIC_PRESETS
        from analysis.execution_gate import evaluate_execution_gate
        from engine.trade_plan import calculate_trade_plan
        from market.quotes import get_quote

        symbols, desc = resolve_dynamic_universe(universe, max_stocks=15)
        if not symbols:
            symbols = THEMATIC_PRESETS.get("most_liquid_today", {}).get("symbols", [])[:15]

        quotes = get_quote([f"NSE:{s}" for s in symbols])

        candidates = []
        for s in symbols:
            try:
                q = quotes.get(f"NSE:{s}")
                if not q or not q.last_price or q.last_price <= 0:
                    continue
                gate = evaluate_execution_gate(s)
                tp = calculate_trade_plan(s, direction=gate.trade_bias, spot=q.last_price)
                candidates.append((s, q, gate, tp))
            except Exception:
                continue

        if not candidates:
            return "No valid candidates returned from scan."

        # Sort: READY first, then by tactical score descending, then by R:R
        candidates.sort(
            key=lambda x: (
                1
                if x[2].execution_status == "READY"
                else (0.5 if x[2].execution_status == "STALK" else 0),
                x[2].tactical_score,
                x[3].rr_t1 if x[3] else 0,
            ),
            reverse=True,
        )

        lines = [
            f"⚡ <b>Market Radar — {universe.upper()}</b>\n",
            f"<i>Universe: {desc}</i>\n",
        ]

        top_picks = candidates[:5]
        extra_details: list[str] = []
        for i, (sym, q, gate, tp) in enumerate(top_picks, 1):
            st_badge = (
                "🚀 READY"
                if gate.execution_status == "READY"
                else ("🎯 STALK" if gate.execution_status == "STALK" else "👀 WATCH")
            )
            chg_sign = "+" if (q.change_pct or 0) >= 0 else ""
            lvl_summary = ""
            if tp and tp.invalidation_stop > 0:
                lvl_summary = f" | SL <code>₹{tp.invalidation_stop:,.1f}</code> · T1 <code>₹{tp.target_1:,.1f}</code> ({tp.rr_t1}:1)"
            lines.append(
                f"<b>{i}. {sym}</b> · ₹{q.last_price:,.1f} ({chg_sign}{q.change_pct or 0:.2f}%) · <b>{st_badge}</b>{lvl_summary}"
            )
            detail_parts = [
                f"<b>{i}. {sym}:</b> Strat {gate.strategic_score}/100 | Tact {gate.tactical_score}/100 | RVOL {gate.rvol:.1f}x"
            ]
            if tp and tp.invalidation_stop > 0:
                sl_sign = "-" if tp.direction == "LONG" else "+"
                detail_parts.append(
                    f"   SL Dist: {sl_sign}{tp.stop_distance_pts:,.1f} pts | ETA: {tp.eta_t1_str} | Flow: <i>{gate.options_oi_regime}</i>"
                )
            extra_details.extend(detail_parts)

        if extra_details:
            lines.append("")
            lines.append(wrap_expandable_blockquote(extra_details))

        lines.append(
            "\n<i>Use /conviction [SYMBOL] for 12-factor deep audit and exact invalidation levels.</i>"
        )
        return "\n".join(lines)

    try:
        loop = asyncio.get_running_loop()
        res_text = await asyncio.wait_for(
            loop.run_in_executor(None, _run_scan),
            timeout=60,
        )
        await update.message.reply_text(res_text, parse_mode="HTML")
    except asyncio.TimeoutError:
        await update.message.reply_text("⏱ Scan timed out. Try a smaller universe or single stock.")
    except Exception as e:
        await update.message.reply_text(f"Scan failed: {e}")


async def cmd_movers(update, context) -> None:
    """Handle /movers [fno|cash|index] — Daily Top 10 Gainers & Losers forensic autopsy report."""
    arg = context.args[0].upper() if context.args else "ALL"
    if arg in ("FNO", "F&O"):
        segment = "FNO"
        seg_label = "F&O DERIVATIVES"
    elif arg in ("CASH", "NON_FNO", "EQUITY"):
        segment = "NON_FNO"
        seg_label = "NON-F&O CASH"
    elif arg in ("INDEX", "INDICES"):
        segment = "INDEX"
        seg_label = "INDICES"
    else:
        segment = None
        seg_label = "ALL UNIVERSES"

    await update.message.reply_text(
        f"🔬 <b>Running Top Movers Forensic Autopsy [{seg_label}]...</b>\n"
        "<i>Analyzing 5-dimensional causal drivers, control group contrast, and trap filters...</i>",
        parse_mode="HTML",
    )

    def _run_autopsy_summary() -> str:
        from engine.mover_autopsy import mover_autopsy_engine

        autopsy = mover_autopsy_engine.get_latest_autopsy()
        if not autopsy:
            autopsy = mover_autopsy_engine.run_daily_autopsy(segment=segment)

        if not autopsy:
            return f"No mover autopsy report available for {seg_label}."

        lines = [
            f"🔬 <b>DAILY MOVER FORENSIC AUTOPSY [{seg_label}] — {autopsy.date}</b>\n"
            f"<i>Market Regime: <b>{autopsy.market_regime}</b> | Traps Filtered: <b>{autopsy.traps_filtered}</b></i>\n",
            "🚀 <b>TOP GAINERS (Causal Breakdown):</b>",
        ]

        # Filter by segment if specified
        all_gainers = autopsy.gainers
        all_losers = autopsy.losers
        if segment:
            all_gainers = [
                g for g in all_gainers if g.segment == segment or (segment == "FNO" and g.is_fo)
            ]
            all_losers = [
                l for l in all_losers if l.segment == segment or (segment == "FNO" and l.is_fo)
            ]

        valid_gainers = [g for g in all_gainers if not g.is_trap][:5]
        gainer_details: list[str] = []
        for g in valid_gainers:
            clean_arch = g.archetype.replace("ARCHETYPE_", "").replace("_", " ").title()
            factors_short = (
                "; ".join(g.deciding_factors[:2]) if g.deciding_factors else "Momentum expansion"
            )
            lines.append(
                f"• <b>{g.symbol} [{g.segment}]</b>: <b>+{g.change_pct:.1f}%</b> (RVOL: {g.rvol:.1f}x) · <i>{clean_arch}</i>"
            )
            gainer_details.append(f"• <b>{g.symbol}:</b> {factors_short}")

        lines.append("\n🩸 <b>TOP LOSERS:</b>")
        valid_losers = [l for l in all_losers if not l.is_trap][:3]
        for l in valid_losers:
            lines.append(
                f"• <b>{l.symbol} [{l.segment}]</b>: <b>{l.change_pct:.1f}%</b> (RVOL: {l.rvol:.1f}x) | <i>{l.derivative_verdict}</i>"
            )

        forensic_extra: list[str] = []
        if gainer_details:
            forensic_extra.append("<b>Causal Drivers (Gainers):</b>")
            forensic_extra.extend(gainer_details)
        if autopsy.top_predictive_precursors:
            forensic_extra.append("\n🧠 <b>Top Statistical Precursors:</b>")
            for p in autopsy.top_predictive_precursors[:3]:
                forensic_extra.append(f"• {p}")

        traps = [m for m in (autopsy.gainers + autopsy.losers) if m.is_trap]
        if traps:
            forensic_extra.append(f"\n🛡️ <b>Traps Filtered Out ({len(traps)}):</b>")
            for t in traps[:2]:
                forensic_extra.append(
                    f"• <b>{t.symbol}</b> ({t.change_pct:+.1f}%): <i>{t.trap_reason}</i>"
                )
        if forensic_extra:
            lines.append("")
            lines.append(wrap_expandable_blockquote(forensic_extra))

        return "\n".join(lines)

    try:
        loop = asyncio.get_running_loop()
        res_text = await asyncio.wait_for(
            loop.run_in_executor(None, _run_autopsy_summary),
            timeout=45,
        )
        await update.message.reply_text(res_text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Autopsy failed: {e}")


async def cmd_precursors(update, context) -> None:
    """Handle /precursors [fno|cash|index] — Scans for tomorrow's high-conviction coiling setups."""
    arg = context.args[0].upper() if context.args else "ALL"
    if arg in ("FNO", "F&O"):
        segment = "FNO"
        seg_label = "F&O DERIVATIVES"
    elif arg in ("CASH", "NON_FNO", "EQUITY"):
        segment = "NON_FNO"
        seg_label = "NON-F&O CASH"
    elif arg in ("INDEX", "INDICES"):
        segment = "INDEX"
        seg_label = "INDICES"
    else:
        segment = None
        seg_label = "ALL UNIVERSES"

    await update.message.reply_text(
        f"⚡ <b>Scanning Pre-Ignition Radar Setups [{seg_label}]...</b>\n"
        "<i>Searching for volume dry-up, squeeze coiling, and institutional order block anchors...</i>",
        parse_mode="HTML",
    )

    def _run_precursors_summary() -> str:
        from engine.precursor_radar import precursor_radar

        candidates = precursor_radar.scan_precursors(segment=segment, top_n=5)
        if not candidates:
            return (
                f"🛡️ <b>No qualified pre-breakout setups in {seg_label} right now.</b>\n"
                "All scanned candidates failed minimum 75/100 conviction or were penalized below VWAP.\n"
                "<i>Disciplined quants wait for the market to come to them.</i>"
            )

        lines = [
            f"⚡ <b>PRECURSOR RADAR [{seg_label}] — {len(candidates)} SETUPS</b>\n"
            f"<i>Candidates exhibiting pre-move DNA before explosive breakouts:</i>\n",
        ]

        from bot.alert_templates import shorten_sector_name

        precursor_details: list[str] = []
        for c in candidates:
            icon = "🔥" if c.conviction_score >= 85 else "✅"
            factors_brief = "; ".join(c.matched_factors[:2])
            sec_disp = shorten_sector_name(c.sector_name) or c.sector_name
            lines.append(
                f"{icon} <b>{c.symbol} [{c.segment}]</b> · 🧠 <b>{c.conviction_score}/100</b> | LTP ₹{c.ltp:,.2f}\n"
                f"  🎯 <code>{c.entry_range}</code> | SL <code>₹{c.stop_loss:,.2f}</code> | T1 <code>₹{c.target_1:,.2f}</code> ({c.risk_reward})"
            )
            precursor_details.append(
                f"• <b>{c.symbol}</b> ({sec_disp} · {c.rrg_quadrant}): {factors_brief} — <i>{c.when_to_wait}</i>"
            )
        if precursor_details:
            lines.append("")
            lines.append(
                wrap_expandable_blockquote(
                    ["<b>Pre-Move DNA &amp; Execution Rules:</b>", *precursor_details]
                )
            )

        return "\n".join(lines)

    try:
        loop = asyncio.get_running_loop()
        res_text = await asyncio.wait_for(
            loop.run_in_executor(None, _run_precursors_summary),
            timeout=45,
        )
        await update.message.reply_text(res_text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Precursor scan failed: {e}")


async def cmd_dryup(update, context) -> None:
    """Handle /dryup [fno|all|symbol] — Scans for Pre-Inflection Volume Dry-Up & Fair-Value Accumulation (Anti-FOMO)."""
    arg = context.args[0].upper() if context.args else "FNO"

    await update.message.reply_text(
        f"🤫 <b>Scanning Pre-Inflection Dry-Up Radar [{arg}]...</b>\n"
        "<i>Searching for volume dry-up (seller exhaustion ≤ 40%), daily range coiling (≤ 1.5%), and fair-value accumulation zones...</i>",
        parse_mode="HTML",
    )

    def _run_dryup_scan() -> str:
        from engine.detectors.pre_inflection_dryup import detect_pre_inflection_dryup
        from market.history import get_ohlcv
        from analysis.universe import resolve_dynamic_universe

        if arg in ("ALL", "TOTAL"):
            symbols, _ = resolve_dynamic_universe("auto_market_aware", max_stocks=50)
        elif arg in ("CASH", "NON_FNO"):
            symbols, _ = resolve_dynamic_universe("multibagger_hunters", max_stocks=40)
        elif len(arg) > 2 and not arg.startswith(("-", "/")):
            # Single symbol lookup
            symbols = [arg]
        else:
            # Default: Liquid F&O core
            symbols, _ = resolve_dynamic_universe("fno_universe", max_stocks=45)

        candidates = []
        for sym in symbols:
            try:
                clean_sym = sym.upper().replace(".NS", "").replace("NSE:", "").strip()
                df = get_ohlcv(clean_sym, exchange="NSE", interval="day", days=60)
                if df is None or len(df) < 25:
                    continue
                ltp = float(df["close"].iloc[-1])
                alt = detect_pre_inflection_dryup(clean_sym, df, ltp)
                if alt:
                    candidates.append(alt)
            except Exception as e_sym:
                logger.debug(f"[telegram_bot.cmd_dryup] Scan failed for {sym}: {e_sym}")

        if not candidates:
            return (
                f"🛡️ <b>No Pre-Inflection Dry-Up Setups Found [{arg}].</b>\n"
                "All scanned candidates failed seller exhaustion volume dry-up (≤ 40% of 50-SMA) or range compression (≤ 1.5%).\n"
                "<i>Remember: The best traders wait for quiet accumulation bases before expansion.</i>"
            )

        # Sort by confidence descending
        candidates.sort(key=lambda a: getattr(a, "confidence", 0), reverse=True)
        top_candidates = candidates[:6]

        lines = [
            f"🤫 <b>PRE-INFLECTION DRY-UP RADAR [{arg}] — {len(top_candidates)} SETUPS</b>\n"
            f"<i>Quiet institutional accumulation bases detected ON OR BEFORE ignition:</i>\n",
        ]

        dryup_details: list[str] = []
        for a in top_candidates:
            p = a.actionable_plan or {}
            m = a.metrics or {}
            vol_pct = int(round(float(m.get("vol_dryup_ratio", 0.40)) * 100))
            range_pct = float(m.get("avg_range_pct", 1.2))
            fv_name = m.get("fair_value_source", "Fair Value POC")
            fv_price = float(m.get("fair_value", a.trigger_level or a.ltp))
            no_chase = (
                p.get("do_not_chase_above")
                or f"₹{float(m.get('no_chase_limit', a.ltp * 1.02)):,.1f}"
            )
            rr_str = p.get("risk_reward", "1:4.0")
            entry_rng = p.get("entry_range", f"₹{a.ltp * 0.992:,.1f} – ₹{a.ltp * 1.008:,.1f}")

            icon = "🔥" if a.confidence >= 90 else "🤫"
            lines.append(
                f"{icon} <b>{a.symbol}</b> · 🧠 <b>{a.confidence}/100</b> | LTP ₹{a.ltp:,.2f}\n"
                f"  🎯 <code>{entry_rng}</code> | SL <code>₹{a.stop_loss:,.2f}</code> | T1 <code>{p.get('target_1', f'₹{a.target_level:,.2f}')}</code> ({rr_str})"
            )
            dryup_details.append(
                f"• <b>{a.symbol}:</b> Volume Dry-Up: <code>{vol_pct}%</code> of 50-SMA | Range <code>{range_pct:.1f}%</code> | Anchor ₹{fv_price:,.2f} ({fv_name}) | T2 <code>{p.get('target_2', '—')}</code> | Anti-FOMO Boundary: {no_chase}"
            )
        if dryup_details:
            lines.append("")
            lines.append(
                wrap_expandable_blockquote(
                    ["<b>Dry-Up Diagnostics &amp; Anti-FOMO Bounds:</b>", *dryup_details]
                )
            )

        return "\n".join(lines)

    try:
        loop = asyncio.get_running_loop()
        res_text = await asyncio.wait_for(
            loop.run_in_executor(None, _run_dryup_scan),
            timeout=45,
        )
        await update.message.reply_text(res_text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Dry-up scan failed: {e}")


async def cmd_recalibrate(update, context) -> None:
    """Handle /recalibrate — Triggers 95-day historical model calibration in background."""
    from engine.calibration_runner import calibration_runner

    force = bool(context.args and context.args[0].lower() in ("force", "true", "1"))
    started, msg = calibration_runner.trigger_calibration_async(force=force)

    if started:
        await update.message.reply_text(
            "⚙️ <b>Walk-Forward Model Calibration Started</b>\n\n"
            f"<i>{msg}</i>\n"
            "• Syncing 90-day 1m & 5m bars for NIFTY, BANKNIFTY, FINNIFTY, MIDCPNIFTY, SENSEX\n"
            "• Fitting 75-slot Time-of-Day (TOD) Volume Accumulation U-Curves\n"
            "• Calibrating CPR geometry percentiles (p25, p50, p75) & ADR distributions\n"
            "• Scanning 219 F&O stocks for active TTM Squeeze compression\n\n"
            "<i>Use /squeeze to inspect updated results upon completion.</i>",
            parse_mode="HTML",
        )
    else:
        st = calibration_runner.get_status()
        await update.message.reply_text(
            f"⚠️ <b>Calibration Busy / Already Running</b>\n\n"
            f"Current state: <code>{st.state}</code> (started at: {st.started_at or 'recently'})\n"
            f"Last run: <code>{st.last_run or 'N/A'}</code>\n"
            "<i>Please wait for the current cycle to complete.</i>",
            parse_mode="HTML",
        )


async def cmd_squeeze(update, context) -> None:
    """Handle /squeeze or /coilers [top_n] — Displays top compressed F&O setups coiling for explosive breakout."""
    top_n = 8
    if context.args:
        try:
            top_n = min(20, max(1, int(context.args[0])))
        except ValueError:
            top_n = 8

    await update.message.reply_text(
        "🗜️ <b>Fetching Calibrated TTM Squeeze Coilers...</b>\n"
        "<i>Scanning Bollinger Bands compression inside Keltner Channels across 219 F&O stocks...</i>",
        parse_mode="HTML",
    )

    def _get_squeeze_summary() -> str:
        import json
        from config.paths import app_data_path

        cal_path = app_data_path("calibration", "index_calibration.json")
        if not cal_path.exists():
            return "⚠️ <b>Calibration data not found.</b> Run <code>scripts/calibrate_fyers_historical_models.py</code> first."
        try:
            with open(cal_path, "r", encoding="utf-8") as f:
                cal_data = json.load(f)
            squeezes = cal_data.get("fno_coiling_squeezes", [])
            if not squeezes:
                return "🛡️ <b>No active coiling squeezes detected across F&O stocks.</b>"

            top_coilers = squeezes[:top_n]
            lines = [
                f"🗜️ <b>TOP COILING SQUEEZE RADAR — {len(top_coilers)} SETUPS</b>",
                "<i>Stocks coiled in high compression primed for volatility expansion:</i>\n",
            ]
            squeeze_extra: list[str] = []
            for idx, c in enumerate(top_coilers, 1):
                sym = c.get("symbol", "")
                bars = c.get("bars", 0)
                momentum = c.get("momentum", "COILING")
                adr = c.get("adr_pct", 0.0)
                atr_5m = c.get("atr_5m_pts", 0.0)
                icon = "🔥" if bars >= 25 else "⚡"
                row = f"{icon} <b>{idx}. {sym}</b> — <b>{bars}b</b> | <code>{momentum}</code> | ADR {adr:.2f}% | 5m ATR ₹{atr_5m:.2f}"
                if idx <= 4:
                    lines.append(row)
                else:
                    squeeze_extra.append(row)
            if squeeze_extra:
                lines.append(wrap_expandable_blockquote(squeeze_extra))
            lines.append(
                "\n<i>Execution Rule: Wait for opening volume surge (RVOL ≥ 1.5x) or ORB break before entry.</i>"
            )
            return "\n".join(lines)
        except Exception as e:
            return f"❌ Error loading squeeze data: {e}"

    try:
        loop = asyncio.get_running_loop()
        res_text = await asyncio.wait_for(
            loop.run_in_executor(None, _get_squeeze_summary),
            timeout=20,
        )
        await update.message.reply_text(res_text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Squeeze query failed: {e}")


async def cmd_asymmetric(update, context) -> None:
    """Handle /asymmetric [type] — Scans for low risk : big reward asymmetric opportunities (1:3+ R:R)."""
    filter_arg = context.args[0].upper() if context.args else "ALL"

    await update.message.reply_text(
        "🎯 <b>Scanning Asymmetric High-Reward Setups (1:3+ R:R)...</b>\n"
        "<i>Searching for Pocket Pivots, F&O Ban Squeezes, Rubber Band 200-EMA dips, and 0DTE Gamma breakouts...</i>",
        parse_mode="HTML",
    )

    def _run_asymmetric_summary() -> str:
        from engine.asymmetric_radar import asymmetric_radar

        opps = asymmetric_radar.scan_opportunities(force_refresh=True)
        if filter_arg != "ALL":
            opps = [
                o
                for o in opps
                if filter_arg in o.setup_type.upper()
                or filter_arg in o.segment.upper()
                or filter_arg in o.symbol.upper()
            ]

        if not opps:
            return (
                "🛡️ <b>No qualified asymmetric setups right now.</b>\n"
                "All candidates failed the strict 1:3.0 R:R minimum or 80+ conviction gate.\n"
                "<i>Remember: Capital preservation is priority #1. Wait for high-asymmetry setups.</i>"
            )

        lines = [
            f"🎯 <b>ASYMMETRIC RADAR — {len(opps)} HIGH R:R SETUPS</b>\n"
            f"<i>Strictly filtered for Minimum 1:3.0 Risk:Reward & Pre-Ignition Edge:</i>\n",
        ]

        asym_details: list[str] = []
        for o in opps[:5]:
            setup_icon = {
                "POCKET_PIVOT": "🚀",
                "FNO_BAN_SQUEEZE": "🔥",
                "RUBBER_BAND_200EMA": "🧲",
                "EXPIRY_0DTE_GAMMA": "⚡",
                "TURTLE_SOUP_SHORT": "🐢",
                "TURTLE_SOUP_SWEEP": "🐢",
                "TURTLE_SOUP_PLUS_ONE_LONG": "🐢",
                "IRON_CONDOR_PINNING": "🦅",
                "COMMODITY": "⛏️",
            }.get(o.setup_type, "🎯")

            conf_short = (
                "; ".join(o.confluences[:2]) if o.confluences else "High structural asymmetry"
            )
            dir_tag = (
                " [🔻 SHORT]"
                if o.direction == "BEARISH"
                else " [🦅 DELTA-NEUTRAL]"
                if o.direction == "NEUTRAL"
                else " [▲ LONG]"
            )

            if o.direction == "NEUTRAL" or o.setup_type == "IRON_CONDOR_PINNING":
                m = getattr(o, "metrics", {}) or {}
                spe = m.get("short_pe", o.stop_loss)
                sce = m.get("short_ce", o.target_1)
                levels_line = (
                    f"  🎯 <b>Corridor:</b> <code>₹{spe:,.1f} – ₹{sce:,.1f}</code> (Pin Zone)"
                )
            else:
                levels_line = f"  🎯 <code>{o.entry_range}</code> | SL <code>₹{o.stop_loss:,.2f}</code> | T1 <code>₹{o.target_1:,.2f}</code> | Moon <code>₹{o.moonshot_target:,.2f}</code>"

            lines.append(
                f"{setup_icon} <b>{o.symbol} [{o.segment}]</b>{dir_tag} · 🧠 <b>{o.conviction_score}/100</b> | <b>1:{o.risk_reward_ratio:.1f} R:R</b>\n"
                f"{levels_line}"
            )
            asym_details.append(
                f"• <b>{o.symbol} ({o.setup_type.replace('_', ' ')}):</b> {conf_short} | ⚠️ <i>{o.no_chase_rule}</i>"
            )

        if asym_details:
            lines.append("")
            lines.append(
                wrap_expandable_blockquote(
                    ["<b>Setup Confluences &amp; No-Chase Rules:</b>", *asym_details]
                )
            )

        return "\n".join(lines)

    try:
        loop = asyncio.get_running_loop()
        res_text = await asyncio.wait_for(
            loop.run_in_executor(None, _run_asymmetric_summary),
            timeout=45,
        )
        await update.message.reply_text(res_text, parse_mode="HTML")
    except Exception as e:
        await update.message.reply_text(f"Asymmetric scan failed: {e}")


async def cmd_quantradar(update, context) -> None:
    """Display causal WATCH -> ARMED -> TRIGGERED staging radar snapshot."""
    msg = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if not msg:
        return
    try:
        from engine.level_state_machine import armed_radar

        items = armed_radar.snapshot()
        if not items:
            await msg.reply_text(
                "🎯 <b>Quant Armed Radar:</b> No active staged levels right now.", parse_mode="HTML"
            )
            return
        lines = [f"🎯 <b>Quant Armed Radar ({len(items)} staged)</b>"]
        for it in items[:12]:
            lines.append(
                f"• <b>{it['symbol']}</b> [{it['stage']}] {it['direction']} @ {it['anchor_name']} "
                f"({it['anchor_price']}) | {it['distance_atr']} ATR"
            )
        await msg.reply_text("\n".join(lines), parse_mode="HTML")
    except Exception as exc:
        await msg.reply_text(f"Quant radar check failed: {exc}")
