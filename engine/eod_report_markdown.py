"""
engine/eod_report_markdown.py
─────────────────────────────
Markdown and chunked Telegram HTML renderers for ``EODReport``.
Extracted cleanly from ``engine/eod_report_generator.py`` (delegated from ``EODReport``).
"""

from __future__ import annotations

import html
from typing import Any


def render_eod_markdown(self: Any) -> str:
    """Render complete institutional Bloomberg-density Markdown report with Trading Journal."""
    lines = [
        f"# 🏛️ CHANAKYATRADE INSTITUTIONAL EOD REPORT — {self.date_str}",
        f"> Generated at: {self.generated_at} | Provenance: {self.market_provenance} | Focus: Multi-Asset Indian Markets (NSE / BSE / MCX)",
        "",
        "---",
        "",
        "## 1. 📊 Executive Scorecard & Market Regime",
        "",
        "### Macro Snapshot & Flow Intel",
        f"- **NIFTY 50:** ₹{self.nifty_ltp:,.2f} ({self.nifty_change_pct:+.2f}%)",
        f"- **BANKNIFTY:** ₹{self.banknifty_ltp:,.2f} ({self.banknifty_change_pct:+.2f}%)",
        f"- **SENSEX:** ₹{self.sensex_ltp:,.2f} ({self.sensex_change_pct:+.2f}%)",
        f"- **India VIX:** {self.vix_ltp:.2f} | **Posture:** `{self.market_posture}`",
        f"- **Institutional Flows:** FII: {self.fii_net_cr:+,.1f} Cr | DII: {self.dii_net_cr:+,.1f} Cr",
        "",
        "### Alert Performance & Execution Crux",
        f"- **Total Setups Audited:** {self.total_alerts}",
        f"- **Ignited / Actionable Trades:** {self.ignited_trades} (Watchlist Untriggered: {self.untriggered_count})",
        f"- **Realized Win Rate:** **{self.win_rate_pct:.1f}%** ({self.win_count} Wins / {self.loss_count} Losses / {self.scratch_count + self.eod_squareoff_count} Scratches & Cutoffs / {self.in_flight_count} In-Flight)",
        f"- **Total Realized Payoff:** **{self.total_realized_r:+.2f}R** (Avg: {self.avg_r_multiple:+.2f}R / decisive trade)",
        f"- **Profit Factor:** {self.profit_factor:.2f}",
        "",
        "| Segment | Count |",
        "| :--- | :--- |",
    ]
    for seg, count in self.segment_counts.items():
        lines.append(f"| {seg} | {count} |")

    # Section 1.2: Executive Summary (Telegram Trader Feed vs UI Scanner Universe)
    delta_wr = self.telegram_win_rate_pct - self.win_rate_pct
    delta_r = self.telegram_total_realized_r - self.total_realized_r
    delta_wr_str = f"**{delta_wr:+.1f}% Edge**" if delta_wr != 0 else "Parity"
    delta_r_str = f"**{delta_r:+.2f}R Delta**" if delta_r != 0 else "Parity"

    lines.extend(
        [
            "",
            "### 📱 Executive Summary: Telegram Trader Feed vs 🖥️ UI Scanner Universe",
            "",
            "> 💡 **Institutional Context:** Traders actively execute trades pushed to Telegram channels. The UI Scanner covers the full multi-asset radar. Comparing both reveals the signal filtration efficiency of the conviction gate.",
            "",
            "| Performance KPI | 📱 Telegram Trader Feed (Pushed) | 🖥️ UI Scanner Universe (All) | ⚡ Filtration / Alpha Delta |",
            "| :--- | :---: | :---: | :--- |",
            f"| **Total Setups Audited** | **{self.telegram_total_alerts}** | **{self.total_alerts}** | {self.ui_total_alerts} UI setups filtered out |",
            f"| **Ignited / Actionable Trades** | {self.telegram_ignited_trades} | {self.ignited_trades} | High conviction entry gates applied |",
            f"| **Realized Wins (Total)** | **{self.telegram_win_count}** | **{self.win_count}** | Target hits, Scaled BE & Trailed Profits |",
            f"| ↳ *Target Hits (T1/T2)* | {self.telegram_win_target_count} | {self.win_target_count} | Clean momentum expansion |",
            f"| ↳ *Scaled Breakeven (T0.5)* | {self.telegram_win_scale_count} | {self.win_scale_count} | Partial de-risk & SL to Cost |",
            f"| ↳ *Ratcheted Trail Profit* | {self.telegram_win_trail_count} | {self.win_trail_count} | Trailing stop locked gains |",
            f"| **Realized Losses** | {self.telegram_loss_count} | {self.loss_count} | True stop-loss breaches |",
            f"| **Scratches & EOD Cutoffs** | {self.telegram_scratch_count + self.telegram_eod_squareoff_count} | {self.scratch_count + self.eod_squareoff_count} | Velocity & 15:15 IST cutoff defenses |",
            f"| **Untriggered / Expired** | {self.telegram_untriggered_count} | {self.untriggered_count} | 0 capital risked |",
            f"| **Realized Win Rate** | **{self.telegram_win_rate_pct:.1f}%** | **{self.win_rate_pct:.1f}%** | {delta_wr_str} |",
            f"| **Total Realized Payoff** | **{self.telegram_total_realized_r:+.2f}R** | **{self.total_realized_r:+.2f}R** | {delta_r_str} |",
            f"| **Average R / Trade** | **{self.telegram_avg_r_multiple:+.2f}R** | **{self.avg_r_multiple:+.2f}R** | Risk-adjusted expectancy |",
            f"| **Profit Factor** | **{self.telegram_profit_factor:.2f}** | **{self.profit_factor:.2f}** | Gross Profit / Gross Loss ratio |",
        ]
    )

    if (
        self.execution_tco_summary
        and int(self.execution_tco_summary.get("total_live_paper_legs", 0)) > 0
    ):
        tco_s = self.execution_tco_summary
        gg4 = tco_s.get("gg4_index", {})
        leg = tco_s.get("legacy_non_gg4", {})
        lines.extend(
            [
                "",
                "### ⚖️ Execution TCO Ledger (`orders.db` SSOT)",
                f"- **GG4 Index Legs (`PAPER`/`LIVE`):** {gg4.get('trade_count', 0)} | Avg Slippage: {gg4.get('avg_slippage_bps', 0.0):.2f} bps | Avg TCO: {gg4.get('avg_total_tco_bps', 0.0):.2f} bps | Total TCO: ₹{gg4.get('total_tco_inr', 0.0):,.2f}",
                f"- **Legacy / Non-GG4 Legs (`PAPER`/`LIVE`):** {leg.get('trade_count', 0)} | Avg Slippage: {leg.get('avg_slippage_bps', 0.0):.2f} bps | Avg TCO: {leg.get('avg_total_tco_bps', 0.0):.2f} bps | Total TCO: ₹{leg.get('total_tco_inr', 0.0):,.2f}",
            ]
        )

    if self.ai_cio_synthesis:
        lines.extend(
            [
                "",
                "### 🧠 CIO Executive Synthesis & Quantitative Debrief",
                f"{self.ai_cio_synthesis}",
            ]
        )

    # ─────────────────────────────────────────────────────────────────────
    # Section 2: Tabular Trading Journal
    # ─────────────────────────────────────────────────────────────────────
    lines.extend(
        [
            "",
            "---",
            "",
            "## 2. 📓 Institutional Trading Journal (Crux Recap)",
            "",
            "Complete audit of setups, execution levels, R:R realized, and post-trade diagnosis:",
            "",
            "| Time | Channel | Symbol | Segment | Strategy | Dir | Entry | SL | Target | Exit / LTP | Realized R | P&L % | Status | Diagnosis & Journal Note |",
            "| :---: | :---: | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |",
        ]
    )
    if self.journal_entries:
        for j in self.journal_entries:
            time_disp = j.time_str or "—"
            chan_badge = "📱 TELEGRAM" if j.telegram_dispatched else "🖥️ UI ONLY"
            dir_icon = "🟢 LONG" if j.direction.upper() == "BULLISH" else "🔴 SHORT"
            status_badge = {
                "WIN_TARGET": "🎯 TARGET_HIT",
                "WIN_SCALE": "⚡ SCALED_BE",
                "WIN_TRAIL": "🛡️ TRAIL_PROFIT",
                "LOSS_STOPPED": "🛑 STOP_HIT",
                "SESSION_EOD_SQUAREOFF": "⏰ EOD_SQUAREOFF",
                "VELOCITY_TIME_STOP": "⏱️ TIME_STOP",
                "UNTRIGGERED_EXPIRED": "🚫 UNTRIGGERED",
                "SUPERSEDED_UNSEATED": "👑 SUPERSEDED",
                "IN_FLIGHT": "⏳ IN_FLIGHT",
            }.get(j.outcome, j.outcome)

            note = j.verdict_note.replace("|", "/") if j.verdict_note else "—"
            lines.append(
                f"| {time_disp} | `{chan_badge}` | **{j.symbol}** | {j.segment} | `{j.strategy or 'SCANNER'}` | "
                f"{dir_icon} | ₹{j.entry_level:,.2f} | ₹{j.stop_loss:,.2f} | ₹{j.target_level:,.2f} | "
                f"₹{j.exit_level:,.2f} | **{j.realized_r:+.2f}R** | {j.pnl_pct:+.1f}% | `{status_badge}` | {note} |"
            )
    else:
        lines.append(
            "| — | — | No active signals logged for this session. | — | — | — | — | — | — | — | — | — | — | — |"
        )

    # ─────────────────────────────────────────────────────────────────────
    # Section 3: Strategy & Detector Efficacy Journal
    # ─────────────────────────────────────────────────────────────────────
    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. 🎯 Strategy & Detector Efficacy Journal",
            "",
            "Audit of detector efficacy to isolate alpha-generating strategies from capital drags:",
            "",
            "| Strategy / Detector | Total Signals | Ignited | Wins | Losses | Scratches/EOD | Win Rate | Net Realized R | Action Verdict |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
        ]
    )
    if self.detector_efficacy:
        for d in self.detector_efficacy:
            lines.append(
                f"| `{d['detector']}` | {d['count']} | {d['ignited']} | {d['wins']} | {d['losses']} | "
                f"{d.get('scratches', 0)} | **{d['win_rate']:.1f}%** | **{d.get('net_r', 0.0):+.2f}R** | {d.get('verdict', '—')} |"
            )
    elif self.top_detectors:
        for d in self.top_detectors:
            lines.append(
                f"| `{d['detector']}` | {d['count']} | {d['count']} | {d['wins']} | "
                f"{d['count'] - d['wins']} | 0 | **{d['win_rate']:.1f}%** | — | — |"
            )

    # ─────────────────────────────────────────────────────────────────────
    # Section 4: What Went Well
    # ─────────────────────────────────────────────────────────────────────
    lines.extend(
        [
            "",
            "---",
            "",
            "## 4. 🟢 What Went Well",
            "",
        ]
    )
    for p in self.what_went_well_points:
        lines.append(f"- {p}")

    if self.star_setups:
        lines.extend(
            [
                "",
                "### 🌟 Star Winning Setups",
                "",
                "| Symbol | Segment | Dir | Entry | Target | Peak Gain | R:R Realized | Milestones |",
                "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for s in self.star_setups[:8]:
            ms = ", ".join(s.milestones) if s.milestones else "T1"
            lines.append(
                f"| **{s.symbol}** | {s.segment} | {s.direction} | ₹{s.entry_level:,.2f} | "
                f"₹{s.target_level:,.2f} | **+{s.peak_gain_pct:.1f}%** | **{s.realized_r:+.2f}R** | `{ms}` |"
            )

    # ─────────────────────────────────────────────────────────────────────
    # Section 5: What Went Bad & RCA
    # ─────────────────────────────────────────────────────────────────────
    lines.extend(
        [
            "",
            "---",
            "",
            "## 5. ⚠️ What Went Bad & Root Cause Analysis (RCA)",
            "",
        ]
    )
    for p in self.what_went_bad_points:
        lines.append(f"- {p}")

    if self.rca_breakdown:
        lines.extend(
            [
                "",
                "### 🔬 Root Cause Decomposition",
                "",
            ]
        )
        for rca in self.rca_breakdown:
            syms = ", ".join(rca.symbols[:4]) if rca.symbols else "N/A"
            lines.extend(
                [
                    f"#### 🔴 {rca.category.replace('_', ' ').title()} ({rca.count} setups: {syms})",
                    f"- **Root Cause:** {rca.root_cause}",
                    f"- **Systemic Fix:** {rca.corrective_action}",
                    "",
                ]
            )

    # ─────────────────────────────────────────────────────────────────────
    # Section 6: What Could Have Been Done Better
    # ─────────────────────────────────────────────────────────────────────
    lines.extend(
        [
            "---",
            "",
            "## 6. 💡 What Could Have Been Done Better",
            "",
        ]
    )
    for p in self.could_have_been_better_points:
        lines.append(f"- {p}")

    # ─────────────────────────────────────────────────────────────────────
    # Section 7: How to Make the System Better
    # ─────────────────────────────────────────────────────────────────────
    lines.extend(
        [
            "",
            "---",
            "",
            "## 7. 🛠️ How to Make the System Better (Algorithmic & Pipeline Upgrades)",
            "",
        ]
    )
    for p in self.system_improvement_points:
        lines.append(f"- {p}")

    if self.shadow_gate_ablation:
        lines.extend(
            [
                "",
                "### 🔍 Shadow Suppression & Gate Efficacy Attribution",
                "",
                "| Blocking Gate | Suppressed | Evaluated | Avoided Adverse | Missed Favorable | Precision % | Net R Saved |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for gate_k, st in sorted(
            self.shadow_gate_ablation.items(),
            key=lambda kv: int((kv[1] or {}).get("total_suppressed", 0) or 0),
            reverse=True,
        ):
            prec_v = st.get("gate_precision_pct")
            prec_s = f"{float(prec_v):.1f}%" if prec_v is not None else "N/A"
            net_rs = float(st.get("net_r_saved", 0.0) or 0.0)
            lines.append(
                f"| `{gate_k}` | {int(st.get('total_suppressed', 0) or 0)} | "
                f"{int(st.get('evaluated_count', 0) or 0)} | "
                f"{int(st.get('avoided_adverse_moves', 0) or 0)} | "
                f"{int(st.get('missed_favorable_moves', 0) or 0)} | "
                f"{prec_s} | {net_rs:+.2f}R |"
            )
        for rec in self.shadow_recommendations:
            rationale = rec.get("rationale")
            if rationale:
                lines.append(f"- **Gate Action (`{rec.get('gate', 'GATE')}`):** {rationale}")

    # ─────────────────────────────────────────────────────────────────────
    # Section 8: Strategic Recommendations for Tomorrow
    # ─────────────────────────────────────────────────────────────────────
    lines.extend(
        [
            "",
            "---",
            "",
            f"## 8. 🎯 Strategic Recommendations for Tomorrow ({self.tomorrow_day_name})",
            "",
        ]
    )
    if self.tomorrow_expiry_index:
        lines.append(
            f"> ⚡ **EXPIRY FOCUS:** **{self.tomorrow_expiry_index}** weekly contract settlement tomorrow."
        )
        lines.append("")

    for p in self.tomorrow_recommendations:
        lines.append(f"- {p}")

    if self.key_levels:
        lines.extend(
            [
                "",
                "### Key Structural Reference Levels",
                "",
                "| Benchmark | Support 2 | Support 1 | Pivot | Resistance 1 | Resistance 2 |",
                "| :--- | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for k, v in self.key_levels.items():
            lines.append(
                f"| **{k}** | ₹{v.get('s2', 0):,.0f} | ₹{v.get('s1', 0):,.0f} | "
                f"₹{v.get('pivot', 0):,.0f} | ₹{v.get('r1', 0):,.0f} | ₹{v.get('r2', 0):,.0f} |"
            )

    lines.extend(
        [
            "",
            "---",
            "🏁 *ChanakyaTrade Quant Terminal — Deterministic Precision & Institutional Guardrails*",
        ]
    )
    return "\n".join(lines)


def render_eod_telegram_chunks(self: Any) -> list[str]:
    """
    Render 3 Telegram-optimized HTML messages strictly within the 4000-character boundary.
    Balanced tags and clean institutional typography.
    """
    # Part 1: Scorecard (Telegram vs UI) + Trading Journal Crux + What Went Well
    p1_lines = [
        "🏛️ <b>CHANAKYATRADE INSTITUTIONAL EOD REPORT</b>",
        f"📅 <b>Session Date:</b> {self.date_str} | <b>Time:</b> {self.generated_at}",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "",
        "📱 <b>1. TELEGRAM TRADER FEED (Active Pushed Trades)</b>",
        f"• <b>Alerts Dispatched:</b> {self.telegram_total_alerts} ({self.telegram_ignited_trades} Ignited · {self.telegram_untriggered_count} Untriggered)",
        f"• <b>Realized Win Rate:</b> <b>{self.telegram_win_rate_pct:.1f}%</b> ({self.telegram_win_count}W / {self.telegram_loss_count}L / {self.telegram_scratch_count + self.telegram_eod_squareoff_count} Scratches)",
        f"• <b>Realized Payoff:</b> <b>{self.telegram_total_realized_r:+.2f}R</b> (Avg: {self.telegram_avg_r_multiple:+.2f}R / trade)",
        f"• <b>Profit Factor:</b> <b>{self.telegram_profit_factor:.2f}</b>",
        "",
        "🖥️ <b>2. UI SCANNER RADAR (Terminal Full Universe)</b>",
        f"• <b>Signals Scanned:</b> {self.total_alerts} ({self.ui_total_alerts} UI Radar Only)",
        f"• <b>Terminal Win Rate:</b> {self.win_rate_pct:.1f}% ({self.win_count}W / {self.loss_count}L / {self.scratch_count + self.eod_squareoff_count} Scratches)",
        f"• <b>Terminal Net Payoff:</b> {self.total_realized_r:+.2f}R | Profit Factor: {self.profit_factor:.2f}",
        f"• <b>Macro Snapshot:</b> NIFTY ₹{self.nifty_ltp:,.1f} ({self.nifty_change_pct:+.2f}%) | VIX {self.vix_ltp:.1f}",
        f"• <b>FII / DII Net:</b> FII {self.fii_net_cr:+,.0f} Cr | DII {self.dii_net_cr:+,.0f} Cr",
    ]
    from bot.alert_templates import wrap_expandable_blockquote

    p1_details: list[str] = []
    if self.ai_cio_synthesis:
        p1_details.append(f"🧠 <b>CIO Executive Debrief:</b>\n{self.ai_cio_synthesis}")
    p1_lines.extend(
        [
            "",
            "📓 <b>Trading Journal Crux (Key Setups):</b>",
        ]
    )
    # Build ASCII Table for Top Setups (Winners + Stops, prioritizing Telegram setups)
    tg_stars = [s for s in self.star_setups if s.telegram_dispatched]
    tg_stops = [s for s in self.stopped_setups if s.telegram_dispatched]
    key_samples = (tg_stars[:3] if tg_stars else self.star_setups[:3]) + (
        tg_stops[:2] if tg_stops else self.stopped_setups[:2]
    )
    if key_samples:
        table_lines = ["<pre>"]
        table_lines.append(f"{'SYMBOL':<13} {'DIR':<4} {'R-MULT':>7} {'STAT'}")
        table_lines.append("─" * 33)
        for s in key_samples:
            sym_clean = s.symbol.replace(" ", "")[:13]
            dir_abbr = (
                "CALL"
                if "CALL" in s.symbol.upper() or s.direction.upper() in ("BULLISH", "CALL", "LONG")
                else (
                    "PUT"
                    if "PUT" in s.symbol.upper()
                    or s.direction.upper() in ("BEARISH", "PUT", "SHORT")
                    else s.direction[:4]
                )
            )
            r_str = f"{s.realized_r:+.2f}R"
            status_icon = "WIN🎯" if s.realized_r > 0 else ("SL🛑" if s.realized_r < 0 else "BE⏱️")
            table_lines.append(f"{sym_clean:<13} {dir_abbr:<4} {r_str:>7} {status_icon}")
        table_lines.append("</pre>")
        p1_lines.extend(table_lines)

    setup_bullets: list[str] = []
    if self.star_setups:
        for s in self.star_setups[:5]:
            ms = "/".join(s.milestones) if s.milestones else "T1"
            chan_tag = "📱TG" if s.telegram_dispatched else "🖥️UI"
            setup_bullets.append(
                f"• 🟢 <b>[{chan_tag}] {html.escape(s.symbol)}</b> ({s.direction[:4]} · {s.segment}): ₹{s.entry_level:,.1f} ➔ "
                f"<b>+{s.peak_gain_pct:.1f}%</b> (<b>{s.realized_r:+.2f}R</b>) [<code>{ms}</code>]"
            )
    if self.stopped_setups:
        for s in self.stopped_setups[:3]:
            chan_tag = "📱TG" if s.telegram_dispatched else "🖥️UI"
            setup_bullets.append(
                f"• 🔴 <b>[{chan_tag}] {html.escape(s.symbol)}</b> ({s.direction[:4]} · {s.segment}): ₹{s.entry_level:,.1f} ➔ "
                f"<b>{s.realized_r:+.2f}R</b> [<code>SL HIT</code>]"
            )
    if setup_bullets:
        p1_details.append("📋 <b>Setup Details:</b>\n" + "\n".join(setup_bullets))

    if self.what_went_well_points:
        well_lines = ["🟢 <b>What Went Well:</b>"] + [
            f"• {pt}" for pt in self.what_went_well_points[:3]
        ]
        p1_details.append("\n".join(well_lines))

    if p1_details:
        p1_lines.append("")
        p1_lines.append(wrap_expandable_blockquote(p1_details, sep="\n\n"))

    part1 = "\n".join(p1_lines)

    # Part 2: Strategy/Detector Efficacy + What Went Bad & Forensic RCA
    p2_lines = [
        "🎯 <b>2. STRATEGY EFFICACY & FORENSIC RCA</b>",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "",
        "📊 <b>Detector Performance Efficacy:</b>",
    ]
    if self.detector_efficacy:
        for d in self.detector_efficacy[:6]:
            p2_lines.append(
                f"• <code>{d['detector']}</code>: {d['wins']}W / {d['losses']}L / {d.get('scratches', 0)}S "
                f"➔ <b>{d['win_rate']:.1f}%</b> ({d.get('net_r', 0.0):+.2f}R)"
            )
    elif self.top_detectors:
        for d in self.top_detectors[:5]:
            p2_lines.append(
                f"• <code>{d['detector']}</code>: {d['count']} signals ➔ <b>{d['win_rate']:.1f}% WR</b>"
            )

    p2_details: list[str] = []
    if self.what_went_bad_points:
        bad_lines = ["⚠️ <b>What Went Bad:</b>"] + [
            f"• {pt}" for pt in self.what_went_bad_points[:3]
        ]
        p2_details.append("\n".join(bad_lines))

    if self.rca_breakdown:
        rca_lines = ["🔬 <b>Root Cause Analysis (RCA):</b>"]
        for rca in self.rca_breakdown[:4]:
            syms = ", ".join(rca.symbols[:3]) if rca.symbols else "N/A"
            cat_title = rca.category.replace("_", " ").title()
            rca_lines.extend(
                [
                    f"🔴 <b>{html.escape(cat_title)} ({rca.count} setups: {html.escape(syms)}):</b>",
                    f"  <i>Cause:</i> {html.escape(rca.root_cause)}",
                    f"  <i>Fix:</i> {html.escape(rca.corrective_action)}",
                ]
            )
        p2_details.append("\n".join(rca_lines))

    if p2_details:
        p2_lines.append("")
        p2_lines.append(wrap_expandable_blockquote(p2_details, sep="\n\n"))

    part2 = "\n".join(p2_lines)

    # Part 3: Signal Quality Upgrades, System Optimizations & Tomorrow's Blueprint
    p3_lines = [
        "🛠️ <b>3. SIGNAL QUALITY UPGRADES & TOMORROW'S BLUEPRINT</b>",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
        "",
        f"🎯 <b>Recommendations for Tomorrow ({html.escape(self.tomorrow_day_name)}):</b>",
    ]
    if self.tomorrow_expiry_index:
        p3_lines.append(
            f"• ⚡ <b>Expiry Focus:</b> <b>{html.escape(self.tomorrow_expiry_index)}</b> Weekly Settlement."
        )

    for pt in self.tomorrow_recommendations[:3]:
        p3_lines.append(f"• {pt}")

    p3_details: list[str] = []
    if self.could_have_been_better_points:
        p3_details.append(
            "💡 <b>Execution Alpha & What Could Have Been Better:</b>\n"
            + "\n".join(f"• {pt}" for pt in self.could_have_been_better_points[:3])
        )
    if self.system_improvement_points:
        p3_details.append(
            "⚙️ <b>Concrete Signal Quality & System Optimizations:</b>\n"
            + "\n".join(f"• {pt}" for pt in self.system_improvement_points[:4])
        )
    if p3_details:
        p3_lines.append("")
        p3_lines.append(wrap_expandable_blockquote(p3_details, sep="\n\n"))

    p3_lines.extend(
        [
            "",
            "📎 <i>Detailed Multi-Tab Excel Journal (.xlsx) attached below.</i>",
            "",
            "🏁 <i>ChanakyaTrade Institutional Terminal — Fail-Closed Safety & Precision</i>",
        ]
    )
    part3 = "\n".join(p3_lines)

    return [part1, part2, part3]
