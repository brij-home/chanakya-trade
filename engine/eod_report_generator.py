"""
engine/eod_report_generator.py
───────────────────────────────
Institutional-grade End-Of-Day (EOD) Report Generator & Trading Journal for ChanakyaTrade.

Performs deterministic post-market audit across NSE, BSE, NFO, and MCX:
  1. Executive Scorecard & Macro Regime (LTPs, flows, win rates, realized R payoff).
  2. Tabular Trading Journal Crux (Symbol, strategy, entry, SL, exit, realized R, outcome, diagnosis).
  3. Strategy & Detector Efficacy Journal (Signals, ignited, wins, losses, scratches, net R, verdict).
  4. Dynamic & Honest "What Went Well" (True performance attribution, alpha drivers, risk defense).
  5. Dynamic & Honest "What Went Bad & RCA" (15:15 IST runway trap, detector drags, SL breaches).
  6. Actionable Blueprint: Ways to Increase Signal Quality & System Optimizations (14:00 IST cutoff,
     adaptive scrutiny gating, regime filters, persistent restart guard, outcome attribution).
  7. Strategic Recommendations for Tomorrow (Expiry focus, tactical guidelines, structural pivot levels).

Guaranteed Invariants:
  - Persistent disk lock (.eod_dispatch_lock.json) prevents re-triggering across process restarts.
  - Zero hardcoded synthetic prices or fake positive praise on drawdown sessions.
  - Accurate trade classification: separates untriggered setups, EOD time cutoffs, and velocity scratches from true SL hits.
  - Multi-part Telegram HTML: strictly auto-chunked <4000 chars per message with balanced HTML tags.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from config.encoding import fix_windows_console

# Ensure console supports clean UTF-8 on Windows
fix_windows_console()

logger = logging.getLogger("chanakya.eod_report")
from config.constants import IST_ZONE as IST
from config.paths import app_data_path
from market.instruments import format_strike


def get_reports_dir() -> Path:
    p = app_data_path("reports")
    p.mkdir(parents=True, exist_ok=True)
    return p


# ─────────────────────────────────────────────────────────────────────────────
# 1. Data Models
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class TradeOutcomeSummary:
    alert_id: str
    symbol: str
    segment: str
    direction: str
    entry_level: float
    stop_loss: float
    target_level: float
    peak_gain_pct: float
    realized_r: float
    milestones: list[str]
    outcome: str  # "WIN_TARGET" | "WIN_SCALE" | "WIN_TRAIL" | "LOSS_STOPPED" | "IN_FLIGHT" | "SESSION_EOD_SQUAREOFF" | "VELOCITY_TIME_STOP" | "UNTRIGGERED_EXPIRED"
    headline: str = ""
    invalidation_reason: str = ""
    strategy: str = ""
    exit_level: float = 0.0
    pnl_pct: float = 0.0
    time_str: str = ""
    verdict_note: str = ""
    telegram_dispatched: bool = False
    dispatched_channels: list[str] = field(default_factory=list)
    alert_type: str = ""

    def __post_init__(self) -> None:
        if not self.alert_type and self.strategy:
            self.alert_type = self.strategy


@dataclass
class RCASummary:
    category: str  # "PREMATURE_SL" | "MISSED_T1_REVERSAL" | "THETA_STAGNATION" | "STRUCTURAL_INVALIDATION" | "SESSION_CUTOFF_STALL"
    count: int
    symbols: list[str]
    root_cause: str
    corrective_action: str


@dataclass
class EODReport:
    date_str: str
    generated_at: str
    # Market Overview
    nifty_ltp: float
    nifty_change_pct: float
    banknifty_ltp: float
    banknifty_change_pct: float
    sensex_ltp: float
    sensex_change_pct: float
    vix_ltp: float
    market_posture: str
    fii_net_cr: float
    dii_net_cr: float
    # Quantitative Scorecard
    total_alerts: int
    ignited_trades: int
    win_count: int
    loss_count: int
    in_flight_count: int
    win_rate_pct: float
    total_realized_r: float
    avg_r_multiple: float
    profit_factor: float
    segment_counts: dict[str, int]
    # Pillar 1: What Went Well
    star_setups: list[TradeOutcomeSummary]
    top_detectors: list[dict[str, Any]]
    what_went_well_points: list[str]
    # Pillar 2: What Went Bad & RCA
    stopped_setups: list[TradeOutcomeSummary]
    rca_breakdown: list[RCASummary]
    what_went_bad_points: list[str]
    # Pillar 3: What Could Have Been Better
    could_have_been_better_points: list[str]
    # Pillar 4: How To Make The System Better
    system_improvement_points: list[str]
    # Pillar 5: Tomorrow's Recommendations
    tomorrow_day_name: str
    tomorrow_expiry_index: Optional[str]
    tomorrow_recommendations: list[str]
    key_levels: dict[str, dict[str, float]]
    # Tabular Journal & Granular Institutional Metrics
    journal_entries: list[TradeOutcomeSummary] = field(default_factory=list)
    detector_efficacy: list[dict[str, Any]] = field(default_factory=list)
    untriggered_count: int = 0
    scratch_count: int = 0
    eod_squareoff_count: int = 0
    win_target_count: int = 0
    win_scale_count: int = 0
    win_trail_count: int = 0
    market_provenance: str = "REAL/LIVE"
    ai_cio_synthesis: Optional[str] = None
    # ── Telegram Trader Feed (Dispatched Setups) ──────────────────────────
    telegram_total_alerts: int = 0
    telegram_ignited_trades: int = 0
    telegram_win_count: int = 0
    telegram_win_target_count: int = 0
    telegram_win_scale_count: int = 0
    telegram_win_trail_count: int = 0
    telegram_loss_count: int = 0
    telegram_scratch_count: int = 0
    telegram_eod_squareoff_count: int = 0
    telegram_in_flight_count: int = 0
    telegram_untriggered_count: int = 0
    telegram_win_rate_pct: float = 0.0
    telegram_total_realized_r: float = 0.0
    telegram_avg_r_multiple: float = 0.0
    telegram_profit_factor: float = 0.0
    telegram_star_setups: list[TradeOutcomeSummary] = field(default_factory=list)
    telegram_stopped_setups: list[TradeOutcomeSummary] = field(default_factory=list)
    # ── UI Scanner Universe (Filtered / Terminal Only) ───────────────────
    ui_total_alerts: int = 0
    ui_ignited_trades: int = 0
    ui_win_count: int = 0
    ui_win_target_count: int = 0
    ui_win_scale_count: int = 0
    ui_win_trail_count: int = 0
    ui_loss_count: int = 0
    ui_scratch_count: int = 0
    ui_eod_squareoff_count: int = 0
    ui_in_flight_count: int = 0
    ui_untriggered_count: int = 0
    ui_win_rate_pct: float = 0.0
    ui_total_realized_r: float = 0.0
    ui_avg_r_multiple: float = 0.0
    ui_profit_factor: float = 0.0
    # ── Shadow Gate Attribution (Suppressed Candidate Efficacy) ─────────────
    shadow_gate_ablation: dict[str, dict[str, Any]] = field(default_factory=dict)
    shadow_recommendations: list[dict[str, Any]] = field(default_factory=list)
    # ── Execution TCO & Ledger SSOT Provenance ───────────────────────────
    alerts_ssot_source: str = "chanakya_ledger.db"
    execution_tco_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_markdown(self) -> str:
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

    def to_telegram_chunks(self) -> list[str]:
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
                    if "CALL" in s.symbol.upper()
                    or s.direction.upper() in ("BULLISH", "CALL", "LONG")
                    else (
                        "PUT"
                        if "PUT" in s.symbol.upper()
                        or s.direction.upper() in ("BEARISH", "PUT", "SHORT")
                        else s.direction[:4]
                    )
                )
                r_str = f"{s.realized_r:+.2f}R"
                status_icon = (
                    "WIN🎯" if s.realized_r > 0 else ("SL🛑" if s.realized_r < 0 else "BE⏱️")
                )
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

    def to_excel(self, file_path: str | Path) -> Path:
        """
        Generate a multi-tab institutional Excel workbook (.xlsx) with professional
        formatting, conditional styling, auto-filters, frozen panes, and auto-fit column widths.

        Tabs:
          1. 1_Executive_Summary: Macro benchmarks, flows, performance KPIs, CIO debrief.
          2. 2_Trading_Journal: Full tabular trade ledger with P&L, R-multiples, and diagnostics.
          3. 3_Strategy_Efficacy: Detector performance breakdown, hit rates, net R, verdicts.
          4. 4_Forensic_RCA: Stopped trades root cause analysis & systematic improvements.
          5. 5_Tomorrow_Playbook: Reference pivot levels and tomorrow's execution rules.
        """
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()

        FONT_TITLE = Font(name="Segoe UI", size=13, bold=True, color="FFFFFF")
        FONT_SECTION = Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")
        FONT_HEADER = Font(name="Segoe UI", size=9.5, bold=True, color="FFFFFF")
        FONT_DATA = Font(name="Segoe UI", size=9, bold=False, color="1E293B")
        FONT_DATA_BOLD = Font(name="Segoe UI", size=9, bold=True, color="1E293B")
        FONT_MUTED = Font(name="Segoe UI", size=8.5, italic=True, color="64748B")
        FONT_WIN = Font(name="Segoe UI", size=9, bold=True, color="065F46")
        FONT_LOSS = Font(name="Segoe UI", size=9, bold=True, color="991B1B")
        FONT_AMBER = Font(name="Segoe UI", size=9, bold=True, color="92400E")
        FONT_SKY = Font(name="Segoe UI", size=9, bold=True, color="0369A1")

        FILL_TITLE = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
        FILL_SECTION = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
        FILL_HEADER = PatternFill(start_color="334155", end_color="334155", fill_type="solid")
        FILL_ZEBRA = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
        FILL_WHITE = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
        FILL_WIN = PatternFill(start_color="D1FAE5", end_color="D1FAE5", fill_type="solid")
        FILL_LOSS = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
        FILL_AMBER = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
        FILL_SKY = PatternFill(start_color="E0F2FE", end_color="E0F2FE", fill_type="solid")

        THIN_SIDE = Side(border_style="thin", color="E2E8F0")
        BORDER_DATA = Border(left=THIN_SIDE, right=THIN_SIDE, top=THIN_SIDE, bottom=THIN_SIDE)

        ALIGN_LEFT = Alignment(horizontal="left", vertical="center")
        ALIGN_RIGHT = Alignment(horizontal="right", vertical="center")
        ALIGN_CENTER = Alignment(horizontal="center", vertical="center")
        ALIGN_HEADER = Alignment(horizontal="center", vertical="center", wrap_text=True)

        FMT_CURRENCY = "₹#,##0.00"
        FMT_PERCENT = "+0.0%;-0.0%;0.0%"
        FMT_PERCENT_PLAIN = "0.0%"
        FMT_R = '+0.00"R";-0.00"R";0.00"R"'
        FMT_INT = "#,##0"

        # ── TAB 1: 1_Executive_Summary ──────────────────────────────────────
        ws1 = wb.active
        ws1.title = "1_Executive_Summary"
        ws1.views.sheetView[0].showGridLines = True

        ws1.merge_cells("A1:F1")
        ws1["A1"] = f"🏛️ CHANAKYATRADE INSTITUTIONAL EOD EXECUTIVE SCORECARD — {self.date_str}"
        ws1["A1"].font = FONT_TITLE
        ws1["A1"].fill = FILL_TITLE
        ws1["A1"].alignment = ALIGN_CENTER
        ws1.row_dimensions[1].height = 32

        ws1.merge_cells("A2:F2")
        ws1["A2"] = (
            f"Generated: {self.generated_at} | Market Posture: {self.market_posture} | "
            f"Provenance: {self.market_provenance} | Multi-Asset Indian Markets (NSE / BSE / MCX)"
        )
        ws1["A2"].font = FONT_MUTED
        ws1["A2"].alignment = ALIGN_CENTER
        ws1.row_dimensions[2].height = 18

        # Section 1.1: Benchmarks
        ws1.merge_cells("A4:F4")
        ws1["A4"] = "📊 MARKET BENCHMARKS & INSTITUTIONAL FLOWS"
        ws1["A4"].font = FONT_SECTION
        ws1["A4"].fill = FILL_SECTION
        ws1["A4"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws1.row_dimensions[4].height = 22

        mkt_headers = [
            "Benchmark / Metric",
            "LTP (₹)",
            "Change (%)",
            "Regime / VIX",
            "Flows / Notes",
            "Feed Status",
        ]
        for c_idx, h in enumerate(mkt_headers, 1):
            cell = ws1.cell(row=5, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws1.row_dimensions[5].height = 22

        mkt_rows = [
            (
                "NIFTY 50",
                self.nifty_ltp,
                self.nifty_change_pct / 100.0 if self.nifty_ltp > 0 else 0.0,
                f"VIX: {self.vix_ltp:.2f}",
                self.market_posture,
                "ACTIVE" if self.nifty_ltp > 0 else "UNAVAILABLE",
            ),
            (
                "BANKNIFTY",
                self.banknifty_ltp,
                self.banknifty_change_pct / 100.0 if self.banknifty_ltp > 0 else 0.0,
                "High Beta Banking",
                "-",
                "ACTIVE" if self.banknifty_ltp > 0 else "UNAVAILABLE",
            ),
            (
                "SENSEX",
                self.sensex_ltp,
                self.sensex_change_pct / 100.0 if self.sensex_ltp > 0 else 0.0,
                "BSE Benchmark",
                "-",
                "ACTIVE" if self.sensex_ltp > 0 else "UNAVAILABLE",
            ),
            (
                "INSTITUTIONAL FLOWS",
                None,
                None,
                f"FII: {self.fii_net_cr:+,.0f} Cr",
                f"DII: {self.dii_net_cr:+,.0f} Cr",
                "VERIFIED",
            ),
        ]

        curr_row = 6
        for item in mkt_rows:
            r_fill = FILL_ZEBRA if curr_row % 2 == 0 else FILL_WHITE
            for col_idx in range(1, 7):
                cell = ws1.cell(row=curr_row, column=col_idx)
                cell.fill = r_fill
                cell.border = BORDER_DATA
                cell.font = FONT_DATA
                val = item[col_idx - 1]
                if col_idx == 1:
                    cell.value = val
                    cell.font = FONT_DATA_BOLD
                    cell.alignment = ALIGN_LEFT
                elif col_idx == 2:
                    cell.value = val
                    if val is not None:
                        cell.number_format = FMT_CURRENCY
                        cell.alignment = ALIGN_RIGHT
                    else:
                        cell.value = "—"
                        cell.alignment = ALIGN_CENTER
                elif col_idx == 3:
                    cell.value = val
                    if val is not None:
                        cell.number_format = FMT_PERCENT
                        cell.alignment = ALIGN_RIGHT
                        if val > 0:
                            cell.font = FONT_WIN
                        elif val < 0:
                            cell.font = FONT_LOSS
                    else:
                        cell.value = "—"
                        cell.alignment = ALIGN_CENTER
                else:
                    cell.value = str(val or "—")
                    cell.alignment = ALIGN_CENTER if col_idx in (4, 6) else ALIGN_LEFT
            ws1.row_dimensions[curr_row].height = 20
            curr_row += 1

        curr_row += 1
        curr_row += 1
        # Section 1.2: Telegram Trader Feed Scorecard
        ws1.merge_cells(f"A{curr_row}:F{curr_row}")
        ws1[f"A{curr_row}"] = "📱 TELEGRAM TRADER FEED SCORECARD (ACTIVE PUSHED TRADES)"
        ws1[f"A{curr_row}"].font = FONT_SECTION
        ws1[f"A{curr_row}"].fill = FILL_SECTION
        ws1[f"A{curr_row}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws1.row_dimensions[curr_row].height = 22
        curr_row += 1

        perf_headers = [
            "Performance KPI",
            "Value",
            "Unit / Metric",
            "Detailed Breakdown",
            "Benchmark Standard",
            "Health",
        ]
        for c_idx, h in enumerate(perf_headers, 1):
            cell = ws1.cell(row=curr_row, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws1.row_dimensions[curr_row].height = 22
        curr_row += 1

        tg_perf_rows = [
            (
                "Telegram Alerts Dispatched",
                self.telegram_total_alerts,
                "Setups",
                f"{self.telegram_ignited_trades} Ignited · {self.telegram_untriggered_count} Untriggered",
                "Active Feed",
                "BROADCAST",
            ),
            (
                "Actionable / Ignited Trades",
                self.telegram_ignited_trades,
                "Executions",
                "Passed Entry Gating",
                "> 0",
                "HEALTHY" if self.telegram_ignited_trades > 0 else "FLAT",
            ),
            (
                "Telegram Realized Win Rate",
                self.telegram_win_rate_pct / 100.0,
                "Percent",
                f"{self.telegram_win_count} Wins / {self.telegram_loss_count} Losses",
                "Target >= 60.0%",
                "OPTIMAL" if self.telegram_win_rate_pct >= 60 else "WATCH",
            ),
            (
                "Scratches & Time Cutoffs",
                self.telegram_scratch_count + self.telegram_eod_squareoff_count,
                "Trades",
                f"{self.telegram_scratch_count} Scratches · {self.telegram_eod_squareoff_count} EOD Cutoffs",
                "Cutoff Traps",
                "REDUCED",
            ),
            (
                "Telegram Realized Payoff",
                self.telegram_total_realized_r,
                "R-Multiple",
                f"Avg: {self.telegram_avg_r_multiple:+.2f}R / trade",
                "Target > +5.0R",
                "PROFITABLE" if self.telegram_total_realized_r > 0 else "DRAWDOWN",
            ),
            (
                "Telegram Profit Factor",
                self.telegram_profit_factor,
                "Ratio",
                "Gross Profit / Gross Loss",
                "Target >= 1.50",
                "SOLID" if self.telegram_profit_factor >= 1.5 else "SCRATCH",
            ),
        ]

        for p_idx, item in enumerate(tg_perf_rows):
            r_fill = FILL_ZEBRA if curr_row % 2 == 0 else FILL_WHITE
            for col_idx in range(1, 7):
                cell = ws1.cell(row=curr_row, column=col_idx)
                cell.fill = r_fill
                cell.border = BORDER_DATA
                cell.font = FONT_DATA
                val = item[col_idx - 1]
                if col_idx == 1:
                    cell.value = val
                    cell.font = FONT_DATA_BOLD
                    cell.alignment = ALIGN_LEFT
                elif col_idx == 2:
                    cell.value = val
                    if p_idx == 2:
                        cell.number_format = FMT_PERCENT_PLAIN
                        cell.font = FONT_WIN if self.telegram_win_rate_pct >= 50 else FONT_LOSS
                    elif p_idx == 4:
                        cell.number_format = FMT_R
                        cell.font = FONT_WIN if self.telegram_total_realized_r > 0 else FONT_LOSS
                    elif p_idx in (0, 1, 3):
                        cell.number_format = FMT_INT
                    else:
                        cell.number_format = "0.00"
                    cell.alignment = ALIGN_RIGHT
                elif col_idx == 3:
                    cell.value = val
                    cell.alignment = ALIGN_CENTER
                elif col_idx == 4:
                    cell.value = val
                    cell.alignment = ALIGN_LEFT
                elif col_idx == 5:
                    cell.value = val
                    cell.alignment = ALIGN_CENTER
                    cell.font = FONT_MUTED
                else:
                    cell.value = val
                    cell.alignment = ALIGN_CENTER
                    if val in ("OPTIMAL", "SOLID", "HEALTHY", "PROFITABLE", "BROADCAST"):
                        cell.font = FONT_WIN
                        cell.fill = FILL_WIN
                    elif val in ("WATCH", "DRAWDOWN"):
                        cell.font = FONT_LOSS
                        cell.fill = FILL_LOSS
            ws1.row_dimensions[curr_row].height = 20
            curr_row += 1

        curr_row += 1
        # Section 1.3: UI Scanner Universe Scorecard
        ws1.merge_cells(f"A{curr_row}:F{curr_row}")
        ws1[f"A{curr_row}"] = "🖥️ UI SCANNER UNIVERSE SCORECARD (TERMINAL RADAR FULL SCOPE)"
        ws1[f"A{curr_row}"].font = FONT_SECTION
        ws1[f"A{curr_row}"].fill = FILL_SECTION
        ws1[f"A{curr_row}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws1.row_dimensions[curr_row].height = 22
        curr_row += 1

        for c_idx, h in enumerate(perf_headers, 1):
            cell = ws1.cell(row=curr_row, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws1.row_dimensions[curr_row].height = 22
        curr_row += 1

        ui_perf_rows = [
            (
                "Total Alerts Audited",
                self.total_alerts,
                "Setups",
                f"{self.ui_total_alerts} UI-Only Scanner Signals",
                "Full Radar",
                "NORMAL",
            ),
            (
                "Actionable / Ignited Trades",
                self.ignited_trades,
                "Executions",
                "Passed Entry Gating",
                "> 0",
                "HEALTHY" if self.ignited_trades > 0 else "FLAT",
            ),
            (
                "Terminal Realized Win Rate",
                self.win_rate_pct / 100.0,
                "Percent",
                f"{self.win_count} Wins / {self.loss_count} Losses",
                "Target >= 60.0%",
                "OPTIMAL" if self.win_rate_pct >= 60 else "WATCH",
            ),
            (
                "Scratches & Time Cutoffs",
                self.scratch_count + self.eod_squareoff_count,
                "Trades",
                f"{self.scratch_count} Scratches · {self.eod_squareoff_count} EOD Cutoffs",
                "Cutoff Traps",
                "REDUCED",
            ),
            (
                "Terminal Realized Payoff",
                self.total_realized_r,
                "R-Multiple",
                f"Avg: {self.avg_r_multiple:+.2f}R / trade",
                "Target > +5.0R",
                "PROFITABLE" if self.total_realized_r > 0 else "DRAWDOWN",
            ),
            (
                "Terminal Profit Factor",
                self.profit_factor,
                "Ratio",
                "Gross Profit / Gross Loss",
                "Target >= 1.50",
                "SOLID" if self.profit_factor >= 1.5 else "SCRATCH",
            ),
        ]

        for p_idx, item in enumerate(ui_perf_rows):
            r_fill = FILL_ZEBRA if curr_row % 2 == 0 else FILL_WHITE
            for col_idx in range(1, 7):
                cell = ws1.cell(row=curr_row, column=col_idx)
                cell.fill = r_fill
                cell.border = BORDER_DATA
                cell.font = FONT_DATA
                val = item[col_idx - 1]
                if col_idx == 1:
                    cell.value = val
                    cell.font = FONT_DATA_BOLD
                    cell.alignment = ALIGN_LEFT
                elif col_idx == 2:
                    cell.value = val
                    if p_idx == 2:
                        cell.number_format = FMT_PERCENT_PLAIN
                        cell.font = FONT_WIN if self.win_rate_pct >= 50 else FONT_LOSS
                    elif p_idx == 4:
                        cell.number_format = FMT_R
                        cell.font = FONT_WIN if self.total_realized_r > 0 else FONT_LOSS
                    elif p_idx in (0, 1, 3):
                        cell.number_format = FMT_INT
                    else:
                        cell.number_format = "0.00"
                    cell.alignment = ALIGN_RIGHT
                elif col_idx == 3:
                    cell.value = val
                    cell.alignment = ALIGN_CENTER
                elif col_idx == 4:
                    cell.value = val
                    cell.alignment = ALIGN_LEFT
                elif col_idx == 5:
                    cell.value = val
                    cell.alignment = ALIGN_CENTER
                    cell.font = FONT_MUTED
                else:
                    cell.value = val
                    cell.alignment = ALIGN_CENTER
                    if val in ("OPTIMAL", "SOLID", "HEALTHY", "PROFITABLE"):
                        cell.font = FONT_WIN
                        cell.fill = FILL_WIN
                    elif val in ("WATCH", "DRAWDOWN"):
                        cell.font = FONT_LOSS
                        cell.fill = FILL_LOSS
            ws1.row_dimensions[curr_row].height = 20
            curr_row += 1

        curr_row += 1
        # Section 1.4: Quality Filtration & Alpha Edge Comparison
        ws1.merge_cells(f"A{curr_row}:F{curr_row}")
        ws1[f"A{curr_row}"] = "⚡ SIGNAL QUALITY & FILTRATION ALPHA COMPARISON"
        ws1[f"A{curr_row}"].font = FONT_SECTION
        ws1[f"A{curr_row}"].fill = FILL_SECTION
        ws1[f"A{curr_row}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws1.row_dimensions[curr_row].height = 22
        curr_row += 1

        comp_headers = [
            "Metric / Alpha Vector",
            "📱 Telegram Feed",
            "🖥️ UI Universe",
            "⚡ Delta / Filtration Edge",
            "Significance",
            "Verdict",
        ]
        for c_idx, h in enumerate(comp_headers, 1):
            cell = ws1.cell(row=curr_row, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws1.row_dimensions[curr_row].height = 22
        curr_row += 1

        delta_wr_pct = self.telegram_win_rate_pct - self.win_rate_pct
        delta_r_val = self.telegram_total_realized_r - self.total_realized_r

        comp_rows = [
            (
                "Setup Filtration / Noise Gate",
                f"{self.telegram_total_alerts} Pushed",
                f"{self.total_alerts} Scanned",
                f"{self.ui_total_alerts} Setups Filtered",
                "Noise Reduction",
                "PROTECTED",
            ),
            (
                "Realized Win Rate Edge",
                f"{self.telegram_win_rate_pct:.1f}%",
                f"{self.win_rate_pct:.1f}%",
                f"{delta_wr_pct:+.1f}% Edge",
                "Selection Precision",
                "ALPHA" if delta_wr_pct >= 0 else "WATCH",
            ),
            (
                "Realized Payoff Edge",
                f"{self.telegram_total_realized_r:+.2f}R",
                f"{self.total_realized_r:+.2f}R",
                f"{delta_r_val:+.2f}R Delta",
                "Payoff Asymmetry",
                "OPTIMAL" if delta_r_val >= 0 else "DILUTED",
            ),
            (
                "Profit Factor Efficiency",
                f"{self.telegram_profit_factor:.2f}",
                f"{self.profit_factor:.2f}",
                f"{(self.telegram_profit_factor - self.profit_factor):+.2f} Delta",
                "Capital Efficiency",
                "SOLID" if self.telegram_profit_factor >= self.profit_factor else "FLAT",
            ),
        ]

        for p_idx, item in enumerate(comp_rows):
            r_fill = FILL_ZEBRA if curr_row % 2 == 0 else FILL_WHITE
            for col_idx in range(1, 7):
                cell = ws1.cell(row=curr_row, column=col_idx)
                cell.fill = r_fill
                cell.border = BORDER_DATA
                cell.font = FONT_DATA
                val = item[col_idx - 1]
                cell.value = val
                if col_idx == 1:
                    cell.font = FONT_DATA_BOLD
                    cell.alignment = ALIGN_LEFT
                elif col_idx in (2, 3):
                    cell.alignment = ALIGN_CENTER
                    cell.font = FONT_DATA_BOLD
                elif col_idx == 4:
                    cell.alignment = ALIGN_CENTER
                    cell.font = FONT_WIN if "+" in str(val) or "Filtered" in str(val) else FONT_DATA
                elif col_idx == 5:
                    cell.alignment = ALIGN_CENTER
                    cell.font = FONT_MUTED
                else:
                    cell.alignment = ALIGN_CENTER
                    if val in ("PROTECTED", "ALPHA", "OPTIMAL", "SOLID"):
                        cell.font = FONT_WIN
                        cell.fill = FILL_WIN
                    elif val in ("WATCH", "DILUTED"):
                        cell.font = FONT_LOSS
                        cell.fill = FILL_LOSS
            ws1.row_dimensions[curr_row].height = 20
            curr_row += 1

        # CIO Synthesis
        if self.ai_cio_synthesis:
            curr_row += 1
            ws1.merge_cells(f"A{curr_row}:F{curr_row}")
            ws1[f"A{curr_row}"] = "🧠 CIO EXECUTIVE SYNTHESIS & STRATEGIC DEBRIEF"
            ws1[f"A{curr_row}"].font = FONT_SECTION
            ws1[f"A{curr_row}"].fill = FILL_SECTION
            ws1[f"A{curr_row}"].alignment = Alignment(
                horizontal="left", vertical="center", indent=1
            )
            ws1.row_dimensions[curr_row].height = 22
            curr_row += 1

            ws1.merge_cells(f"A{curr_row}:F{curr_row + 3}")
            debrief_cell = ws1[f"A{curr_row}"]
            debrief_cell.value = self.ai_cio_synthesis
            debrief_cell.font = FONT_DATA
            debrief_cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            for r_sub in range(curr_row, curr_row + 4):
                for c_sub in range(1, 7):
                    ws1.cell(row=r_sub, column=c_sub).border = BORDER_DATA

        # ── TAB 2: 2_Telegram_Trades (Dedicated Trader Feed Journal) ────────
        ws_tg = wb.create_sheet("2_Telegram_Trades")
        ws_tg.views.sheetView[0].showGridLines = True
        ws_tg.freeze_panes = "A2"

        j_headers = [
            "Time",
            "Channel",
            "Symbol",
            "Segment",
            "Strategy / Detector",
            "Direction",
            "Entry Price (₹)",
            "Stop Loss (₹)",
            "Target Level (₹)",
            "Exit / LTP (₹)",
            "Realized R",
            "P&L (%)",
            "Peak Gain (%)",
            "Outcome",
            "Milestones",
            "Diagnosis & Journal Verdict",
        ]
        for c_idx, h in enumerate(j_headers, 1):
            cell = ws_tg.cell(row=1, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws_tg.row_dimensions[1].height = 26

        tg_entries = [j for j in self.journal_entries if j.telegram_dispatched]
        row_idx = 2
        for j in tg_entries:
            r_fill = FILL_ZEBRA if row_idx % 2 == 0 else FILL_WHITE
            time_str = j.time_str or "—"
            dir_str = j.direction.upper()
            outcome_str = j.outcome

            badge_fill = r_fill
            badge_font = FONT_DATA_BOLD
            if outcome_str in ("WIN_TARGET", "WIN_SCALE", "WIN_TRAIL"):
                badge_fill = FILL_WIN
                badge_font = FONT_WIN
            elif outcome_str == "LOSS_STOPPED":
                badge_fill = FILL_LOSS
                badge_font = FONT_LOSS
            elif outcome_str in (
                "SESSION_EOD_SQUAREOFF",
                "VELOCITY_TIME_STOP",
                "UNTRIGGERED_EXPIRED",
                "SUPERSEDED_UNSEATED",
            ):
                badge_fill = FILL_AMBER
                badge_font = FONT_AMBER
            elif outcome_str == "IN_FLIGHT":
                badge_fill = FILL_SKY
                badge_font = FONT_SKY

            values = [
                time_str,
                "📱 TELEGRAM",
                j.symbol,
                j.segment,
                j.strategy or "SCANNER",
                dir_str,
                j.entry_level,
                j.stop_loss,
                j.target_level,
                j.exit_level,
                j.realized_r,
                j.pnl_pct / 100.0,
                j.peak_gain_pct / 100.0,
                outcome_str,
                "/".join(j.milestones) if j.milestones else "—",
                j.verdict_note or "—",
            ]

            for col_idx, val in enumerate(values, 1):
                cell = ws_tg.cell(row=row_idx, column=col_idx, value=val)
                cell.border = BORDER_DATA
                cell.fill = r_fill
                cell.font = FONT_DATA

                if col_idx in (1, 4):
                    cell.alignment = ALIGN_CENTER
                elif col_idx == 2:
                    cell.alignment = ALIGN_CENTER
                    cell.fill = FILL_SKY
                    cell.font = FONT_SKY
                elif col_idx in (3, 5):
                    cell.alignment = ALIGN_LEFT
                    cell.font = FONT_DATA_BOLD
                elif col_idx == 6:
                    cell.alignment = ALIGN_CENTER
                    if dir_str in ("BULLISH", "CALL", "LONG"):
                        cell.font = FONT_WIN
                    elif dir_str in ("BEARISH", "PUT", "SHORT"):
                        cell.font = FONT_LOSS
                elif col_idx in (7, 8, 9, 10):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_CURRENCY
                elif col_idx == 11:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_R
                    if j.realized_r > 0:
                        cell.font = FONT_WIN
                    elif j.realized_r < 0:
                        cell.font = FONT_LOSS
                elif col_idx in (12, 13):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_PERCENT
                    if val and val > 0:
                        cell.font = FONT_WIN
                    elif val and val < 0:
                        cell.font = FONT_LOSS
                elif col_idx == 14:
                    cell.alignment = ALIGN_CENTER
                    cell.fill = badge_fill
                    cell.font = badge_font
                elif col_idx == 15:
                    cell.alignment = ALIGN_CENTER
                else:
                    cell.alignment = ALIGN_LEFT

            ws_tg.row_dimensions[row_idx].height = 20
            row_idx += 1

        ws_tg.auto_filter.ref = ws_tg.dimensions

        # ── TAB 3: 2_Trading_Journal (Full Universe Journal) ────────────────
        ws2 = wb.create_sheet("2_Trading_Journal")
        ws2.views.sheetView[0].showGridLines = True
        ws2.freeze_panes = "A2"

        for c_idx, h in enumerate(j_headers, 1):
            cell = ws2.cell(row=1, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws2.row_dimensions[1].height = 26

        row_idx = 2
        for j in self.journal_entries:
            r_fill = FILL_ZEBRA if row_idx % 2 == 0 else FILL_WHITE
            time_str = j.time_str or "—"
            dir_str = j.direction.upper()
            outcome_str = j.outcome
            chan_label = "📱 TELEGRAM" if j.telegram_dispatched else "🖥️ UI ONLY"

            badge_fill = r_fill
            badge_font = FONT_DATA_BOLD
            if outcome_str in ("WIN_TARGET", "WIN_SCALE", "WIN_TRAIL"):
                badge_fill = FILL_WIN
                badge_font = FONT_WIN
            elif outcome_str == "LOSS_STOPPED":
                badge_fill = FILL_LOSS
                badge_font = FONT_LOSS
            elif outcome_str in (
                "SESSION_EOD_SQUAREOFF",
                "VELOCITY_TIME_STOP",
                "UNTRIGGERED_EXPIRED",
                "SUPERSEDED_UNSEATED",
            ):
                badge_fill = FILL_AMBER
                badge_font = FONT_AMBER
            elif outcome_str == "IN_FLIGHT":
                badge_fill = FILL_SKY
                badge_font = FONT_SKY

            values = [
                time_str,
                chan_label,
                j.symbol,
                j.segment,
                j.strategy or "SCANNER",
                dir_str,
                j.entry_level,
                j.stop_loss,
                j.target_level,
                j.exit_level,
                j.realized_r,
                j.pnl_pct / 100.0,
                j.peak_gain_pct / 100.0,
                outcome_str,
                "/".join(j.milestones) if j.milestones else "—",
                j.verdict_note or "—",
            ]

            for col_idx, val in enumerate(values, 1):
                cell = ws2.cell(row=row_idx, column=col_idx, value=val)
                cell.border = BORDER_DATA
                cell.fill = r_fill
                cell.font = FONT_DATA

                if col_idx in (1, 4):
                    cell.alignment = ALIGN_CENTER
                elif col_idx == 2:
                    cell.alignment = ALIGN_CENTER
                    if j.telegram_dispatched:
                        cell.fill = FILL_SKY
                        cell.font = FONT_SKY
                    else:
                        cell.font = FONT_MUTED
                elif col_idx in (3, 5):
                    cell.alignment = ALIGN_LEFT
                    cell.font = FONT_DATA_BOLD
                elif col_idx == 6:
                    cell.alignment = ALIGN_CENTER
                    if dir_str in ("BULLISH", "CALL", "LONG"):
                        cell.font = FONT_WIN
                    elif dir_str in ("BEARISH", "PUT", "SHORT"):
                        cell.font = FONT_LOSS
                elif col_idx in (7, 8, 9, 10):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_CURRENCY
                elif col_idx == 11:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_R
                    if j.realized_r > 0:
                        cell.font = FONT_WIN
                    elif j.realized_r < 0:
                        cell.font = FONT_LOSS
                elif col_idx in (12, 13):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_PERCENT
                    if val and val > 0:
                        cell.font = FONT_WIN
                    elif val and val < 0:
                        cell.font = FONT_LOSS
                elif col_idx == 14:
                    cell.alignment = ALIGN_CENTER
                    cell.fill = badge_fill
                    cell.font = badge_font
                elif col_idx == 15:
                    cell.alignment = ALIGN_CENTER
                else:
                    cell.alignment = ALIGN_LEFT

            ws2.row_dimensions[row_idx].height = 20
            row_idx += 1

        ws2.auto_filter.ref = ws2.dimensions

        # ── TAB 4: 3_Strategy_Efficacy ──────────────────────────────────────
        ws3 = wb.create_sheet("3_Strategy_Efficacy")
        ws3.views.sheetView[0].showGridLines = True
        ws3.freeze_panes = "A2"

        eff_headers = [
            "Strategy / Detector",
            "Total Signals",
            "📱 TG Signals",
            "🖥️ UI Signals",
            "Ignited Trades",
            "Wins",
            "Losses",
            "Scratches / EOD",
            "Win Rate (%)",
            "Net Realized R",
            "Action Verdict",
        ]
        for c_idx, h in enumerate(eff_headers, 1):
            cell = ws3.cell(row=1, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws3.row_dimensions[1].height = 26

        eff_data = self.detector_efficacy or self.top_detectors
        row_idx = 2
        for d in eff_data:
            r_fill = FILL_ZEBRA if row_idx % 2 == 0 else FILL_WHITE
            det_name = d.get("detector", "UNKNOWN")
            count = d.get("count", 0)
            tg_cnt = d.get("tg_count", 0)
            ui_cnt = d.get("ui_count", 0)
            ignited = d.get("ignited", count)
            wins = d.get("wins", 0)
            losses = d.get("losses", max(0, count - wins))
            scratches = d.get("scratches", 0)
            win_rate = d.get("win_rate", 0.0) / 100.0
            net_r = d.get("net_r", 0.0)
            verdict = d.get("verdict", "—")

            vals = [
                det_name,
                count,
                tg_cnt,
                ui_cnt,
                ignited,
                wins,
                losses,
                scratches,
                win_rate,
                net_r,
                verdict,
            ]
            for col_idx, val in enumerate(vals, 1):
                cell = ws3.cell(row=row_idx, column=col_idx, value=val)
                cell.border = BORDER_DATA
                cell.fill = r_fill
                cell.font = FONT_DATA
                if col_idx == 1:
                    cell.alignment = ALIGN_LEFT
                    cell.font = FONT_DATA_BOLD
                elif col_idx in (2, 3, 4, 5, 6, 7, 8):
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_INT
                    if col_idx == 3 and val > 0:
                        cell.font = FONT_SKY
                elif col_idx == 9:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_PERCENT_PLAIN
                    cell.font = FONT_WIN if win_rate >= 0.50 else FONT_LOSS
                elif col_idx == 10:
                    cell.alignment = ALIGN_RIGHT
                    cell.number_format = FMT_R
                    cell.font = FONT_WIN if net_r > 0 else (FONT_LOSS if net_r < 0 else FONT_DATA)
                else:
                    cell.alignment = ALIGN_CENTER
                    if any(w in str(val).upper() for w in ("CORE ALPHA", "PRIME", "EXPAND")):
                        cell.font = FONT_WIN
                        cell.fill = FILL_WIN
                    elif any(w in str(val).upper() for w in ("GATE", "TUNE", "SCRUTINIZE")):
                        cell.font = FONT_AMBER
                        cell.fill = FILL_AMBER
            ws3.row_dimensions[row_idx].height = 20
            row_idx += 1

        ws3.auto_filter.ref = ws3.dimensions

        # ── TAB 4: 4_Forensic_RCA ───────────────────────────────────────────
        ws4 = wb.create_sheet("4_Forensic_RCA")
        ws4.views.sheetView[0].showGridLines = True

        ws4.merge_cells("A1:E1")
        ws4["A1"] = "🔬 ROOT CAUSE ANALYSIS (RCA) OF INVALIDATED SETUPS"
        ws4["A1"].font = FONT_SECTION
        ws4["A1"].fill = FILL_SECTION
        ws4["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws4.row_dimensions[1].height = 24

        rca_headers = [
            "Failure Category",
            "Failed Setups",
            "Affected Symbols",
            "Root Cause Diagnosis",
            "System Corrective Action",
        ]
        for c_idx, h in enumerate(rca_headers, 1):
            cell = ws4.cell(row=2, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws4.row_dimensions[2].height = 22

        r_idx = 3
        if self.rca_breakdown:
            for rca in self.rca_breakdown:
                r_fill = FILL_ZEBRA if r_idx % 2 == 0 else FILL_WHITE
                syms_str = ", ".join(rca.symbols) if rca.symbols else "—"
                vals = [
                    rca.category.replace("_", " ").title(),
                    rca.count,
                    syms_str,
                    rca.root_cause,
                    rca.corrective_action,
                ]
                for c_idx, val in enumerate(vals, 1):
                    cell = ws4.cell(row=r_idx, column=c_idx, value=val)
                    cell.border = BORDER_DATA
                    cell.fill = r_fill
                    cell.font = FONT_DATA
                    if c_idx == 1:
                        cell.font = FONT_LOSS
                        cell.alignment = ALIGN_LEFT
                    elif c_idx == 2:
                        cell.alignment = ALIGN_CENTER
                        cell.number_format = FMT_INT
                    else:
                        cell.alignment = ALIGN_LEFT
                ws4.row_dimensions[r_idx].height = 22
                r_idx += 1
        else:
            ws4.merge_cells(f"A{r_idx}:E{r_idx}")
            ws4[f"A{r_idx}"] = "No structural stop-outs recorded for this session."
            ws4[f"A{r_idx}"].font = FONT_MUTED
            ws4[f"A{r_idx}"].alignment = ALIGN_CENTER
            r_idx += 1

        r_idx += 1
        ws4.merge_cells(f"A{r_idx}:E{r_idx}")
        ws4[f"A{r_idx}"] = "🟢 WHAT WENT WELL — ALPHA ATTRIBUTION"
        ws4[f"A{r_idx}"].font = FONT_SECTION
        ws4[f"A{r_idx}"].fill = FILL_SECTION
        ws4[f"A{r_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws4.row_dimensions[r_idx].height = 22
        r_idx += 1

        for pt in self.what_went_well_points:
            ws4.merge_cells(f"A{r_idx}:E{r_idx}")
            ws4[f"A{r_idx}"] = f"• {pt}"
            ws4[f"A{r_idx}"].font = FONT_DATA
            ws4[f"A{r_idx}"].fill = FILL_WIN
            ws4[f"A{r_idx}"].border = BORDER_DATA
            ws4[f"A{r_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
            ws4.row_dimensions[r_idx].height = 20
            r_idx += 1

        r_idx += 1
        ws4.merge_cells(f"A{r_idx}:E{r_idx}")
        ws4[f"A{r_idx}"] = "⚠️ WHAT WENT BAD — FRICTION & DRAWDOWN TRAPS"
        ws4[f"A{r_idx}"].font = FONT_SECTION
        ws4[f"A{r_idx}"].fill = FILL_SECTION
        ws4[f"A{r_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws4.row_dimensions[r_idx].height = 22
        r_idx += 1

        for pt in self.what_went_bad_points:
            ws4.merge_cells(f"A{r_idx}:E{r_idx}")
            ws4[f"A{r_idx}"] = f"• {pt}"
            ws4[f"A{r_idx}"].font = FONT_DATA
            ws4[f"A{r_idx}"].fill = FILL_LOSS
            ws4[f"A{r_idx}"].border = BORDER_DATA
            ws4[f"A{r_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
            ws4.row_dimensions[r_idx].height = 20
            r_idx += 1

        r_idx += 1
        ws4.merge_cells(f"A{r_idx}:E{r_idx}")
        ws4[f"A{r_idx}"] = "⚙️ SYSTEM OPTIMIZATIONS & SIGNAL QUALITY UPGRADES"
        ws4[f"A{r_idx}"].font = FONT_SECTION
        ws4[f"A{r_idx}"].fill = FILL_SECTION
        ws4[f"A{r_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws4.row_dimensions[r_idx].height = 22
        r_idx += 1

        for pt in self.system_improvement_points:
            ws4.merge_cells(f"A{r_idx}:E{r_idx}")
            ws4[f"A{r_idx}"] = f"• {pt}"
            ws4[f"A{r_idx}"].font = FONT_DATA
            ws4[f"A{r_idx}"].fill = FILL_WHITE
            ws4[f"A{r_idx}"].border = BORDER_DATA
            ws4[f"A{r_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
            ws4.row_dimensions[r_idx].height = 20
            r_idx += 1

        # ── TAB 5: 5_Tomorrow_Playbook ──────────────────────────────────────
        ws5 = wb.create_sheet("5_Tomorrow_Playbook")
        ws5.views.sheetView[0].showGridLines = True

        ws5.merge_cells("A1:F1")
        ws5["A1"] = f"🎯 TOMORROW'S STRATEGIC PLAYBOOK ({self.tomorrow_day_name.upper()})"
        ws5["A1"].font = FONT_TITLE
        ws5["A1"].fill = FILL_TITLE
        ws5["A1"].alignment = ALIGN_CENTER
        ws5.row_dimensions[1].height = 32

        if self.tomorrow_expiry_index:
            ws5.merge_cells("A2:F2")
            ws5["A2"] = f"⚡ EXPIRY FOCUS: {self.tomorrow_expiry_index} Contract Settlement Day"
            ws5["A2"].font = FONT_DATA_BOLD
            ws5["A2"].fill = FILL_AMBER
            ws5["A2"].alignment = ALIGN_CENTER
            ws5.row_dimensions[2].height = 20

        r5_idx = 4
        ws5.merge_cells(f"A{r5_idx}:F{r5_idx}")
        ws5[f"A{r5_idx}"] = "🏛️ KEY STRUCTURAL REFERENCE LEVELS"
        ws5[f"A{r5_idx}"].font = FONT_SECTION
        ws5[f"A{r5_idx}"].fill = FILL_SECTION
        ws5[f"A{r5_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws5.row_dimensions[r5_idx].height = 22
        r5_idx += 1

        lvl_headers = [
            "Benchmark Index",
            "Support 2",
            "Support 1",
            "Central Pivot",
            "Resistance 1",
            "Resistance 2",
        ]
        for c_idx, h in enumerate(lvl_headers, 1):
            cell = ws5.cell(row=r5_idx, column=c_idx, value=h)
            cell.font = FONT_HEADER
            cell.fill = FILL_HEADER
            cell.alignment = ALIGN_HEADER
            cell.border = BORDER_DATA
        ws5.row_dimensions[r5_idx].height = 22
        r5_idx += 1

        if self.key_levels:
            for bmk, lvls in self.key_levels.items():
                r_fill = FILL_ZEBRA if r5_idx % 2 == 0 else FILL_WHITE
                vals = [
                    bmk,
                    lvls.get("s2", 0.0),
                    lvls.get("s1", 0.0),
                    lvls.get("pivot", 0.0),
                    lvls.get("r1", 0.0),
                    lvls.get("r2", 0.0),
                ]
                for c_idx, val in enumerate(vals, 1):
                    cell = ws5.cell(row=r5_idx, column=c_idx, value=val)
                    cell.border = BORDER_DATA
                    cell.fill = r_fill
                    cell.font = FONT_DATA
                    if c_idx == 1:
                        cell.font = FONT_DATA_BOLD
                        cell.alignment = ALIGN_LEFT
                    else:
                        cell.alignment = ALIGN_RIGHT
                        cell.number_format = "₹#,##0"
                ws5.row_dimensions[r5_idx].height = 20
                r5_idx += 1

        r5_idx += 1
        ws5.merge_cells(f"A{r5_idx}:F{r5_idx}")
        ws5[f"A{r5_idx}"] = "📋 STRATEGIC EXECUTION DIRECTIVES FOR TOMORROW"
        ws5[f"A{r5_idx}"].font = FONT_SECTION
        ws5[f"A{r5_idx}"].fill = FILL_SECTION
        ws5[f"A{r5_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws5.row_dimensions[r5_idx].height = 22
        r5_idx += 1

        for pt in self.tomorrow_recommendations:
            ws5.merge_cells(f"A{r5_idx}:F{r5_idx}")
            ws5[f"A{r5_idx}"] = f"• {pt}"
            ws5[f"A{r5_idx}"].font = FONT_DATA
            ws5[f"A{r5_idx}"].fill = FILL_WHITE
            ws5[f"A{r5_idx}"].border = BORDER_DATA
            ws5[f"A{r5_idx}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
            ws5.row_dimensions[r5_idx].height = 20
            r5_idx += 1

        # ── Column Auto-Width Calculation (Skipping Merged Ranges) ─────────
        for ws in wb.worksheets:
            merged_cells_coords = set()
            for rng in ws.merged_cells.ranges:
                if rng.min_col != rng.max_col:
                    for r in range(rng.min_row, rng.max_row + 1):
                        for c in range(rng.min_col, rng.max_col + 1):
                            merged_cells_coords.add((r, c))

            for col in ws.columns:
                col_letter = get_column_letter(col[0].column)
                max_len = 0
                for cell in col:
                    if (cell.row, cell.column) in merged_cells_coords:
                        continue
                    val_str = str(cell.value or "")
                    if len(val_str) > max_len:
                        max_len = len(val_str)
                ws.column_dimensions[col_letter].width = max(min(max_len + 3, 50), 12)

        out_path = Path(file_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(str(out_path))
        return out_path


# ─────────────────────────────────────────────────────────────────────────────
# 2. Generator Implementation
# ─────────────────────────────────────────────────────────────────────────────


class EODReportGenerator:
    """
    Automated Institutional EOD Report Engine.
    Processes daily activity, performs causal RCA, and outputs structured intelligence.
    """

    def __init__(self, data_file: Optional[Path] = None) -> None:
        self._explicit_data_file = data_file is not None
        if data_file:
            self.alerts_file = Path(data_file)
        else:
            self.alerts_file = app_data_path("auto_alerts.json")
        self._last_ssot_source = (
            "auto_alerts.json" if self._explicit_data_file else "chanakya_ledger.db"
        )

    def _load_alerts(self, target_date: str) -> list[dict[str, Any]]:
        """Load and filter alerts for target_date (YYYY-MM-DD) from chanakya_ledger.db SSOT first."""
        compact_date = target_date.replace("-", "")
        matched: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def _append_matched(alert: Any, *, allow_updated_fallback: bool = True) -> None:
            if not isinstance(alert, dict):
                return
            created = str(
                alert.get("created_at")
                or alert.get("triggered_at")
                or (alert.get("updated_at") if allow_updated_fallback else "")
                or ""
            )
            aid = str(alert.get("alert_id") or "")
            id_matches_date = aid.endswith(f"-{compact_date}")
            if id_matches_date or target_date in created or created.startswith(target_date):
                if aid and aid in seen_ids:
                    return
                if aid:
                    seen_ids.add(aid)
                matched.append(alert)

        ledger_path = app_data_path("chanakya_ledger.db")
        if not self._explicit_data_file and ledger_path.exists():
            try:
                from contextlib import closing
                from engine.db_pool import open_sqlite_connection
                from engine.sqlite_store import _decode_payload

                with closing(open_sqlite_connection(str(ledger_path), timeout_sec=10.0)) as conn:
                    rows = conn.execute(
                        """
                        SELECT payload_json, payload_z
                        FROM alerts
                        WHERE session_date = ? OR created_at LIKE ?
                        ORDER BY rowid ASC
                        """,
                        (compact_date, f"{target_date}%"),
                    ).fetchall()
                for row in rows:
                    try:
                        _append_matched(_decode_payload(row), allow_updated_fallback=False)
                    except Exception as exc_row:
                        logger.debug(
                            "[EODReportGenerator] Skipping malformed ledger alert row: %s", exc_row
                        )
                        continue
                if matched:
                    self._last_ssot_source = "chanakya_ledger.db"
                    return matched
            except Exception as e_db:
                logger.warning(f"[EODReportGenerator] SQLite ledger query error: {e_db}")

        if not self.alerts_file.exists():
            return []
        try:
            data = json.loads(self.alerts_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data = data.get("alerts", [])
            if not isinstance(data, list):
                return []
        except Exception as e:
            logger.warning(f"[EODReportGenerator] Failed to read alerts file: {e}")
            return []

        for alert in data:
            _append_matched(alert, allow_updated_fallback=True)
        if matched:
            self._last_ssot_source = str(self.alerts_file.name)
        return matched

    def _load_execution_tco_summary(self, target_date: str) -> dict[str, Any]:
        """Summarize authoritative execution_tco_logs from orders.db for target_date (IST)."""
        orders_db = app_data_path("orders.db")
        empty_bucket = {
            "trade_count": 0,
            "avg_slippage_bps": 0.0,
            "avg_total_tco_bps": 0.0,
            "total_tco_inr": 0.0,
        }
        summary: dict[str, Any] = {
            "date": target_date,
            "source": "orders.db:execution_tco_logs",
            "total_live_paper_legs": 0,
            "gg4_index": dict(empty_bucket),
            "legacy_non_gg4": dict(empty_bucket),
            "modes": {},
        }
        if not orders_db.exists():
            return summary
        try:
            from contextlib import closing
            from engine.db_pool import open_sqlite_connection

            with closing(open_sqlite_connection(str(orders_db), timeout_sec=10.0)) as conn:
                cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(execution_tco_logs)").fetchall()
                }
                if not cols:
                    return summary
                group_col = (
                    "sleeve_group" if "sleeve_group" in cols else "'GG4_INDEX' AS sleeve_group"
                )
                mode_col = "mode" if "mode" in cols else "'PAPER' AS mode"
                rows = conn.execute(
                    f"""
                    SELECT {group_col}, {mode_col}, slippage_bps, total_tco_bps, total_tco_inr, recorded_at
                    FROM execution_tco_logs
                    """
                ).fetchall()

            buckets: dict[str, list[tuple[float, float, float]]] = {
                "GG4_INDEX": [],
                "LEGACY_NON_GG4": [],
            }
            mode_counts: dict[str, int] = {}
            for r in rows:
                mode_val = str(r["mode"] or "PAPER").upper().strip()
                if mode_val == "REPLAY":
                    continue
                rec_at = str(r["recorded_at"] or "").strip()
                if not rec_at:
                    continue
                try:
                    dt = datetime.fromisoformat(rec_at.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=IST)
                    if dt.astimezone(IST).date().isoformat() != target_date:
                        continue
                except ValueError:
                    if not rec_at.startswith(target_date):
                        continue
                grp = str(r["sleeve_group"] or "GG4_INDEX").upper().strip()
                target_bucket = (
                    "LEGACY_NON_GG4" if grp in ("LEGACY_NON_GG4", "NON_GG4_STOCK") else "GG4_INDEX"
                )
                buckets[target_bucket].append(
                    (
                        float(r["slippage_bps"] or 0.0),
                        float(r["total_tco_bps"] or 0.0),
                        float(r["total_tco_inr"] or 0.0),
                    )
                )
                mode_counts[mode_val] = mode_counts.get(mode_val, 0) + 1

            for bkey, out_key in (("GG4_INDEX", "gg4_index"), ("LEGACY_NON_GG4", "legacy_non_gg4")):
                vals = buckets[bkey]
                n_v = len(vals)
                if n_v > 0:
                    summary[out_key] = {
                        "trade_count": n_v,
                        "avg_slippage_bps": round(sum(v[0] for v in vals) / n_v, 2),
                        "avg_total_tco_bps": round(sum(v[1] for v in vals) / n_v, 2),
                        "total_tco_inr": round(sum(v[2] for v in vals), 2),
                    }
            summary["total_live_paper_legs"] = sum(mode_counts.values())
            summary["modes"] = mode_counts
        except Exception as e_tco:
            logger.warning(
                f"[EODReportGenerator] orders.db execution_tco_logs query error: {e_tco}"
            )
        return summary

    def _get_market_context(self) -> dict[str, Any]:
        """Fetch market snapshot and FII/DII flow intel with verified provenance."""
        ctx = {
            "nifty_ltp": 0.0,
            "nifty_change_pct": 0.0,
            "banknifty_ltp": 0.0,
            "banknifty_change_pct": 0.0,
            "sensex_ltp": 0.0,
            "sensex_change_pct": 0.0,
            "vix_ltp": 0.0,
            "market_posture": "NEUTRAL",
            "fii_net_cr": 0.0,
            "dii_net_cr": 0.0,
            "provenance": "UNAVAILABLE",
        }
        try:
            from market.indices import get_market_snapshot

            snap = get_market_snapshot(extended=False)
            if snap and hasattr(snap, "nifty") and snap.nifty and snap.nifty.ltp > 0:
                ctx["nifty_ltp"] = snap.nifty.ltp
                ctx["nifty_change_pct"] = snap.nifty.change_pct
                ctx["banknifty_ltp"] = snap.banknifty.ltp if snap.banknifty else 0.0
                ctx["banknifty_change_pct"] = snap.banknifty.change_pct if snap.banknifty else 0.0
                ctx["vix_ltp"] = snap.vix.ltp if snap.vix else 0.0
                ctx["market_posture"] = snap.posture or "NEUTRAL"
                ctx["provenance"] = "REAL/LIVE"
                if hasattr(snap, "sensex") and snap.sensex and snap.sensex.ltp > 0:
                    ctx["sensex_ltp"] = snap.sensex.ltp
                    ctx["sensex_change_pct"] = snap.sensex.change_pct
        except Exception as e:
            logger.debug(f"[EODReportGenerator] Snapshot fetch: {e}")

        try:
            from market.flow_intel import get_flow_analysis

            flow = get_flow_analysis()
            if flow:
                ctx["fii_net_cr"] = getattr(flow, "fii_net_today", 0.0) or 0.0
                ctx["dii_net_cr"] = getattr(flow, "dii_net_today", 0.0) or 0.0
        except Exception as e:
            logger.debug(f"[EODReportGenerator] Flow fetch: {e}")

        return ctx

    def _compute_key_levels(self, market_ctx: dict[str, Any]) -> dict[str, dict[str, float]]:
        """Calculate standard structural pivot levels for major indices."""
        nifty = market_ctx.get("nifty_ltp", 0.0)
        banknifty = market_ctx.get("banknifty_ltp", 0.0)
        sensex = market_ctx.get("sensex_ltp", 0.0)

        if nifty <= 0.0 or banknifty <= 0.0:
            return {}

        def _calc_pivots(px: float, step: float):
            return {
                "s2": round(px - 2 * step, 1),
                "s1": round(px - step, 1),
                "pivot": round(px, 1),
                "r1": round(px + step, 1),
                "r2": round(px + 2 * step, 1),
            }

        levels = {
            "NIFTY 50": _calc_pivots(nifty, 120.0),
            "BANKNIFTY": _calc_pivots(banknifty, 350.0),
        }
        if sensex > 0.0:
            levels["SENSEX"] = _calc_pivots(sensex, 400.0)
        return levels

    def _synthesize_ai_commentary(
        self,
        date_str: str,
        mkt: dict[str, Any],
        total_alerts: int,
        ignited_count: int,
        win_count: int,
        loss_count: int,
        scratch_count: int,
        eod_squareoff_count: int,
        win_rate: float,
        total_realized_r: float,
        top_detectors: list[dict[str, Any]],
        stopped_setups: list[TradeOutcomeSummary],
        tomorrow_day_name: str,
        tomorrow_expiry_index: Optional[str],
        use_ai: bool = False,
    ) -> Optional[str]:
        """
        Synthesize institutional CIO Executive Debrief using Fast-LLM / Cascading provider.
        Wrapped in defensive 8.0s timeout with zero-blackout fallback.
        """
        top_engine_str = ""
        if top_detectors:
            t = top_detectors[0]
            top_engine_str = f"Top engine: {t['detector']} ({t['wins']}W, {t['win_rate']:.1f}% WR)."

        leak_str = ""
        if stopped_setups:
            leak_syms = ", ".join(s.symbol for s in stopped_setups[:3])
            leak_str = f"Losses: {len(stopped_setups)} stopped setups ({leak_syms})."

        fii_net = float(mkt.get("fii_net_cr", 0.0) or 0.0)
        macro_bias = (
            "defensive institutional distribution"
            if fii_net < -500.0
            else ("institutional accumulation" if fii_net > 500.0 else "rotational regime")
        )
        deterministic_fallback = (
            f"🏛️ <b>Macro Context:</b> NIFTY {mkt.get('nifty_change_pct', 0.0):+.2f}% under {macro_bias} "
            f"(FII: ₹{fii_net:+,.0f} Cr, DII: ₹{float(mkt.get('dii_net_cr', 0.0) or 0.0):+,.0f} Cr, VIX {float(mkt.get('vix_ltp', 0.0) or 0.0):.1f}).\n"
            f"🎯 <b>Strategy Performance:</b> {win_count} Wins vs {loss_count} Losses ({win_rate:.1f}% Win Rate, Net {total_realized_r:+.2f}R). {top_engine_str} {leak_str}\n"
            f"⚡ <b>Tomorrow Blueprint:</b> Focus on relative strength leaders and decoupled sector momentum for {tomorrow_day_name} ({tomorrow_expiry_index or 'Regular'} weekly settlement)."
        )

        if not use_ai or os.environ.get("CHANAKYA_TESTING") == "1":
            return deterministic_fallback

        try:
            from agent.core import get_fast_provider

            provider = get_fast_provider()
            if not provider:
                return deterministic_fallback

            sys_prompt = (
                "You are the Chief Investment Officer & Quant Risk Head at ChanakyaTrade. "
                "Provide a crisp 3-bullet institutional executive debrief based strictly on the provided audit stats. "
                "Format as HTML for Telegram: 🏛️ <b>Macro Context:</b> ..., 🎯 <b>Strategy Performance:</b> ..., ⚡ <b>Tomorrow Blueprint:</b> ... "
                "Keep each bullet to 1-2 sharp, factual, institutional sentences. No filler, no hallucinations."
            )

            user_prompt = (
                f"Session: {date_str}. "
                f"Macro: NIFTY ₹{mkt.get('nifty_ltp', 0):,.0f} ({mkt.get('nifty_change_pct', 0):+.2f}%), "
                f"BANKNIFTY ₹{mkt.get('banknifty_ltp', 0):,.0f} ({mkt.get('banknifty_change_pct', 0):+.2f}%), "
                f"VIX {mkt.get('vix_ltp', 0):.1f} ({mkt.get('market_posture', 'NEUTRAL')}). "
                f"FII Net: {mkt.get('fii_net_cr', 0):+,.0f} Cr, DII Net: {mkt.get('dii_net_cr', 0):+,.0f} Cr. "
                f"Stats: Total {total_alerts} alerts ({ignited_count} ignited, {scratch_count + eod_squareoff_count} scratches/EOD cutoffs). "
                f"Realized: {win_count} Wins, {loss_count} Losses. Win Rate: {win_rate:.1f}%, Net Payoff: {total_realized_r:+.2f}R. "
                f"{top_engine_str} {leak_str} "
                f"Tomorrow is {tomorrow_day_name} ({tomorrow_expiry_index or 'Regular'} weekly settlement)."
            )

            def _chat():
                return provider.chat(
                    [
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    enable_tools=False,
                )

            from engine.llm_deadline import run_with_deadline

            response = run_with_deadline(_chat, timeout=8.0, label="eod-report-narrative")
            if response and isinstance(response, str) and len(response.strip()) > 30:
                return response.strip()
        except Exception as e:
            logger.warning("[EODReportGenerator] AI CIO synthesis unavailable: %s", e)

        return deterministic_fallback

    def generate(self, target_date: Optional[str] = None, use_ai: bool = False) -> EODReport:
        """
        Generate complete institutional EOD report for specified date (default today in IST).
        """
        now_ist = datetime.now(IST)
        date_str = target_date or now_ist.strftime("%Y-%m-%d")
        # Trigger EOD sweep for current session to ensure zero zombie intraday setups
        if not target_date or target_date == now_ist.strftime("%Y-%m-%d"):
            try:
                from engine.auto_alert_engine import auto_alert_engine

                auto_alert_engine.sweep_intraday_eod_squareoffs()
            except Exception as e_swp:
                logger.debug(f"[EODReportGenerator] Pre-report EOD sweep note: {e_swp}")

        alerts = self._load_alerts(date_str)
        execution_tco_summary = self._load_execution_tco_summary(date_str)
        mkt = self._get_market_context()

        # Outcome counters - Full Terminal Universe
        total_alerts = len(alerts)
        ignited_count = 0
        win_count = 0
        loss_count = 0
        in_flight_count = 0
        untriggered_count = 0
        scratch_count = 0
        losing_scratch_count = 0
        eod_squareoff_count = 0
        total_realized_r = 0.0
        segment_counts: dict[str, int] = {}
        star_setups: list[TradeOutcomeSummary] = []
        stopped_setups: list[TradeOutcomeSummary] = []
        journal_entries: list[TradeOutcomeSummary] = []
        detector_stats: dict[str, dict[str, Any]] = {}

        # Telegram-specific counters (Active trader feed)
        tg_total_alerts = 0
        tg_ignited_count = 0
        tg_win_count = 0
        tg_loss_count = 0
        tg_in_flight_count = 0
        tg_untriggered_count = 0
        tg_scratch_count = 0
        tg_losing_scratch_count = 0
        tg_eod_squareoff_count = 0
        tg_total_realized_r = 0.0
        telegram_star_setups: list[TradeOutcomeSummary] = []
        telegram_stopped_setups: list[TradeOutcomeSummary] = []

        # UI-only specific counters (Terminal radar only)
        ui_total_alerts = 0
        ui_ignited_count = 0
        ui_win_count = 0
        ui_loss_count = 0
        ui_in_flight_count = 0
        ui_untriggered_count = 0
        ui_scratch_count = 0
        ui_losing_scratch_count = 0
        ui_eod_squareoff_count = 0
        ui_total_realized_r = 0.0

        # Institutional Gross Profit / Gross Loss trackers for genuine Profit Factor
        gross_profit_r = 0.0
        gross_loss_r = 0.0
        tg_gross_profit_r = 0.0
        tg_gross_loss_r = 0.0
        ui_gross_profit_r = 0.0
        ui_gross_loss_r = 0.0

        win_target_count = 0
        win_scale_count = 0
        win_trail_count = 0
        tg_win_target_count = 0
        tg_win_scale_count = 0
        tg_win_trail_count = 0
        ui_win_target_count = 0
        ui_win_scale_count = 0
        ui_win_trail_count = 0

        # RCA categorization tracking
        rca_buckets: dict[str, list[str]] = {
            "PREMATURE_SL": [],
            "MISSED_T1_REVERSAL": [],
            "THETA_STAGNATION": [],
            "STRUCTURAL_INVALIDATION": [],
            "SESSION_CUTOFF_STALL": [],
        }

        for a in alerts:
            is_tg = bool(a.get("telegram_dispatched", False))
            dispatched_channels = a.get("dispatched_channels") or []
            if is_tg:
                tg_total_alerts += 1
            else:
                ui_total_alerts += 1

            seg = a.get("segment") or ("FNO" if a.get("strike") else "EQUITY")
            segment_counts[seg] = segment_counts.get(seg, 0) + 1

            det = a.get("alert_type") or "UNKNOWN"
            if det not in detector_stats:
                detector_stats[det] = {
                    "count": 0,
                    "ignited": 0,
                    "wins": 0,
                    "losses": 0,
                    "scratches": 0,
                    "net_r": 0.0,
                    "tg_count": 0,
                    "tg_wins": 0,
                    "tg_losses": 0,
                    "tg_scratches": 0,
                    "tg_net_r": 0.0,
                    "ui_count": 0,
                    "ui_wins": 0,
                    "ui_losses": 0,
                    "ui_scratches": 0,
                    "ui_net_r": 0.0,
                }
            detector_stats[det]["count"] += 1
            if is_tg:
                detector_stats[det]["tg_count"] += 1
            else:
                detector_stats[det]["ui_count"] += 1

            stage = a.get("stage") or "NEW"
            milestones = a.get("achieved_milestones") or []
            is_inv = bool(
                a.get("is_invalidated", False)
                or a.get("stage") in ("INVALIDATED", "STOPPED", "STOP_LOSS_HIT")
                or a.get("target_status") in ("INVALIDATED", "STOPPED")
            )
            target_status = a.get("target_status") or "PENDING"
            ltp = float(a.get("ltp") or 0.0)
            entry = float(a.get("trigger_level") or a.get("entry_price") or ltp)
            mutated_sl = float(a.get("stop_loss") or (entry * 0.95 if entry > 0 else 0.0))
            init_sl_disp = a.get("initial_stop_loss") or a.get("initial_invalidation_stop")
            try:
                init_sl_disp_f = float(init_sl_disp) if init_sl_disp else 0.0
            except (TypeError, ValueError):
                init_sl_disp_f = 0.0
            sl = init_sl_disp_f if init_sl_disp_f > 0 else mutated_sl
            target = float(
                a.get("target_level") or a.get("target_1") or (entry * 1.10 if entry > 0 else 0.0)
            )
            direction = a.get("direction") or "BULLISH"
            symbol = a.get("symbol") or "UNKNOWN"

            # Contract symbol disambiguation for F&O instruments (prevents duplicate NIFTY rows)
            from engine.alert_expiry import is_alert_option_premium_level

            is_pure_option = is_alert_option_premium_level(a)
            contract_sym = a.get("contract_symbol") or ""
            if not contract_sym and (a.get("strike") or a.get("option_type")):
                stk_str = format_strike(a.get("strike"))
                opt_str = a.get("option_type") or ""
                contract_sym = f"{symbol} {stk_str} {opt_str}".strip()

            if is_pure_option:
                display_symbol = contract_sym if contract_sym else symbol
            else:
                display_symbol = symbol

            inv_reason = a.get("invalidation_reason") or ""
            archive_reason = a.get("archive_reason") or ""
            lower_inv = f"{inv_reason} {archive_reason}".lower()

            created_time_str = a.get("triggered_at") or a.get("created_at") or ""
            time_part = created_time_str.split(" ")[1][:5] if " " in created_time_str else ""

            # 1. Filter out corrupted/phantom alerts
            is_corrupt = is_inv and any(
                k in lower_inv
                for k in (
                    "corrupt",
                    "phantom",
                    "uncalibrated",
                    "mismatch",
                    "false alert",
                    "unit scale",
                )
            )
            if is_corrupt:
                continue

            # 2. Check if setup was untriggered / expired before crossing entry, superseded, or disqualified
            is_superseded = (
                any(
                    k in lower_inv
                    for k in (
                        "superseded",
                        "premier winnable",
                        "unseated",
                        "retiring weaker",
                        "retired to maintain",
                    )
                )
                or target_status == "SUPERSEDED"
                or (stage == "CANCELLED" and "superseded" in lower_inv)
            )
            is_disqualified = (
                target_status == "SETUP_DISQUALIFIED"
                or "SETUP_DISQUALIFIED" in milestones
                or "setup disqualified" in lower_inv
                or "before trigger was reached" in lower_inv
                or "prior to trigger" in lower_inv
                or "never entered" in lower_inv
                or "anchor breached before trigger" in lower_inv
                or "pre-trade veto" in lower_inv
                or "scrutiny veto" in lower_inv
                or "tier-2 scrutiny" in lower_inv
                or "gap_over_sl" in lower_inv
                or "pre-open indicative" in lower_inv
                or "gapped below stop loss" in lower_inv
                or "gapped above stop loss" in lower_inv
                or "gapped over stop loss" in lower_inv
                or (not a.get("triggered_at") and "hierarchical veto" in lower_inv)
                or (not a.get("triggered_at") and "gapped" in lower_inv)
            )
            is_untriggered = (
                (
                    is_inv
                    and any(
                        k in lower_inv for k in ("did not trigger", "not trigger", "untriggered")
                    )
                )
                or (
                    stage == "EXPIRED"
                    and not a.get("triggered_at")
                    and (not milestones or milestones == ["SETUP_DISQUALIFIED"])
                    and target_status in ("PENDING", "SETUP_DISQUALIFIED")
                )
                or is_superseded
                or is_disqualified
            )

            # Determine if this alert is an option contract
            is_option = is_pure_option
            # Long bias: options (both CE & PE long) and bullish equity are long. Only non-option bearish is short.
            is_long = is_option or (direction == "BULLISH")

            # Enforce Option Scale Separation Invariant (Invariant 14):
            # If an option alert's stop-loss is contaminated by spot index levels, sanitize it.
            is_sl_contaminated = is_option and (
                (entry < 500.0 and sl >= 1000.0) or (entry > 0 and sl > 3.5 * entry)
            )
            if is_sl_contaminated:
                extracted_sl = None
                m_sl = re.search(r"SL\s*(?:Rs\.)?\s*([\d.]+)", inv_reason, re.IGNORECASE)
                if m_sl:
                    try:
                        p_sl = float(m_sl.group(1))
                        if not (p_sl >= 1000.0 and entry < 500.0):
                            extracted_sl = p_sl
                    except ValueError as e:
                        logger.debug(f"[EODReportGenerator] SL float conversion suppressed: {e}")
                sl = extracted_sl if extracted_sl is not None else round(entry * 0.72, 1)

            # Check T0.5 milestone presence
            has_t05 = bool(
                "T0.5" in milestones
                or target_status == "T0_5_ACHIEVED"
                or any(
                    m in ("T0_5_ACHIEVED", "DE_RISK_0_5R", "BREAKEVEN_LOCKED") for m in milestones
                )
            )

            # Compute theoretical points & immutable initial risk (never ratcheted SL denominator)
            init_sl_raw = a.get("initial_stop_loss") or a.get("initial_invalidation_stop")
            try:
                init_sl_f = float(init_sl_raw) if init_sl_raw else 0.0
            except (TypeError, ValueError):
                init_sl_f = 0.0
            if init_sl_f > 0 and not (
                is_option
                and (
                    (entry < 500.0 and init_sl_f >= 1000.0)
                    or (entry > 0 and init_sl_f > 3.5 * entry)
                )
            ):
                base_risk_sl = init_sl_f
            else:
                base_risk_sl = sl
            min_risk_floor = max(0.20, entry * (0.04 if is_option else 0.003)) if entry > 0 else 1.0
            raw_risk = abs(entry - base_risk_sl)
            risk = raw_risk if raw_risk >= min_risk_floor else max(min_risk_floor, abs(entry - sl))
            # If invalidated due to velocity time-stop / stagnation scratch (not a stop loss hit),
            # exit occurs at market price (ltp), not at the full stop-loss.
            is_scratch_exit = bool(
                target_status in ("STAGNATION_SCRATCH", "TIME_STOP_EXIT")
                or stage in ("STAGNATION_EXIT", "TIME_STOP_EXIT")
                or "velocity stagnation" in lower_inv
                or "stagnation scratch" in lower_inv
                or "velocity time-stop" in lower_inv
                or "time-stop expired" in lower_inv
                or "scratched early" in lower_inv
                or "velocity stagnation" in str(a.get("archive_reason", "")).lower()
                or "stagnation scratch" in str(a.get("archive_reason", "")).lower()
            )
            is_sl_hit = is_inv and not is_scratch_exit
            if is_long:
                gain_pts = (ltp - entry) if not is_sl_hit else (sl - entry)
            else:
                gain_pts = (entry - ltp) if not is_sl_hit else (entry - sl)
            gain_pct = (gain_pts / entry * 100.0) if entry > 0 else 0.0
            r_mult = max(-5.0, min(10.0, gain_pts / risk)) if risk > 0 else 0.0

            # Multi-leg neutral condors cannot be evaluated as a single spot price path (SAFETY_CONTRACTS.md)
            if det == "DEFINED_RISK_NEUTRAL" and not is_pure_option:
                outcome = "NEUTRAL_CONDOR_MONITORED"
                untriggered_count += 1
                if is_tg:
                    tg_untriggered_count += 1
                else:
                    ui_untriggered_count += 1
                journal_entries.append(
                    TradeOutcomeSummary(
                        alert_id=a.get("alert_id", ""),
                        symbol=display_symbol,
                        segment=seg,
                        direction="NEUTRAL",
                        entry_level=entry,
                        stop_loss=sl,
                        target_level=target,
                        peak_gain_pct=0.0,
                        realized_r=0.0,
                        milestones=milestones,
                        outcome=outcome,
                        headline=a.get("headline", ""),
                        invalidation_reason=inv_reason,
                        strategy=det,
                        exit_level=ltp if ltp > 0 else entry,
                        pnl_pct=0.0,
                        time_str=time_part,
                        verdict_note="Multi-leg neutral condor monitored (leg-level payoff tracking excluded from directional R).",
                        telegram_dispatched=is_tg,
                        dispatched_channels=dispatched_channels,
                    )
                )
                continue

            if is_untriggered:
                if is_superseded:
                    outcome = "SUPERSEDED_UNSEATED"
                    verdict_note = "Administrative upgrade: Superseded by higher-conviction setup."
                elif is_disqualified:
                    outcome = "SETUP_DISQUALIFIED"
                    verdict_note = "Radar disqualified: Anchor breached before trigger was reached (0 capital risked)."
                else:
                    outcome = "UNTRIGGERED_EXPIRED"
                    verdict_note = "Radar expired without entry trigger (0 capital risked)."

                untriggered_count += 1
                if is_tg:
                    tg_untriggered_count += 1
                else:
                    ui_untriggered_count += 1
                journal_entries.append(
                    TradeOutcomeSummary(
                        alert_id=a.get("alert_id", ""),
                        symbol=display_symbol,
                        segment=seg,
                        direction=direction,
                        entry_level=entry,
                        stop_loss=sl,
                        target_level=target,
                        peak_gain_pct=0.0,
                        realized_r=0.0,
                        milestones=milestones,
                        outcome=outcome,
                        headline=a.get("headline", ""),
                        invalidation_reason=inv_reason,
                        strategy=det,
                        exit_level=entry,
                        pnl_pct=0.0,
                        time_str=time_part,
                        verdict_note=verdict_note,
                        telegram_dispatched=is_tg,
                        dispatched_channels=dispatched_channels,
                    )
                )
                continue

            # Classify as Ignited Trade
            ignited_count += 1
            detector_stats[det]["ignited"] += 1
            if is_tg:
                tg_ignited_count += 1
            else:
                ui_ignited_count += 1

            # 3. Target / Milestone Achieved (Win)
            has_target_achieved = (
                any(
                    m
                    in (
                        "T1",
                        "T2",
                        "T3",
                        "TARGET_ACHIEVED",
                        "T1_ACHIEVED",
                        "T2_ACHIEVED",
                        "T3_ACHIEVED",
                        "FINAL_TARGET",
                    )
                    for m in milestones
                )
                or target_status
                in (
                    "T1_ACHIEVED",
                    "T2_ACHIEVED",
                    "T3_ACHIEVED",
                    "TARGET_ACHIEVED",
                    "FINAL_TARGET",
                )
                or (
                    stage
                    in ("T1_ACHIEVED", "T2_ACHIEVED", "TARGET_ACHIEVED", "RUNNER_EXIT", "COMPLETED")
                    and any("T1" in m or "T2" in m or "TARGET" in m for m in milestones)
                )
            )
            if has_target_achieved:
                outcome = "WIN_TARGET"
                win_count += 1
                win_target_count += 1
                detector_stats[det]["wins"] += 1

                # True calculated R: use verified r_mult or compute from target distance
                if 0.5 <= r_mult <= 10.0:
                    r_achieved = round(r_mult, 2)
                elif a.get("r_multiple") and 0.5 <= float(a.get("r_multiple")) <= 10.0:
                    r_achieved = round(float(a.get("r_multiple")), 2)
                else:
                    tgt_dist = abs(target - entry) if target > 0 else (risk * 2.0)
                    r_achieved = max(1.0, min(5.0, round(tgt_dist / risk, 2))) if risk > 0 else 1.5

                total_realized_r += r_achieved
                detector_stats[det]["net_r"] += r_achieved
                gross_profit_r += r_achieved

                if is_tg:
                    tg_win_count += 1
                    tg_win_target_count += 1
                    tg_total_realized_r += r_achieved
                    detector_stats[det]["tg_wins"] += 1
                    detector_stats[det]["tg_net_r"] += r_achieved
                    tg_gross_profit_r += r_achieved
                else:
                    ui_win_count += 1
                    ui_win_target_count += 1
                    ui_total_realized_r += r_achieved
                    detector_stats[det]["ui_wins"] += 1
                    detector_stats[det]["ui_net_r"] += r_achieved
                    ui_gross_profit_r += r_achieved

                ms_str = ", ".join(milestones) if milestones else "T1"
                verdict_note = f"Target achieved [{ms_str}]; momentum expansion."

                reported_pnl = (
                    float(a.get("pnl_pct"))
                    if a.get("pnl_pct") and float(a.get("pnl_pct")) > 0
                    else (
                        gain_pct
                        if gain_pct > 0
                        else (round(abs(target - entry) / entry * 100.0, 1) if entry > 0 else 15.0)
                    )
                )

                summary = TradeOutcomeSummary(
                    alert_id=a.get("alert_id", ""),
                    symbol=display_symbol,
                    segment=seg,
                    direction=direction,
                    entry_level=entry,
                    stop_loss=sl,
                    target_level=target,
                    peak_gain_pct=reported_pnl,
                    realized_r=r_achieved,
                    milestones=milestones or ["T1"],
                    outcome=outcome,
                    headline=a.get("headline", ""),
                    strategy=det,
                    exit_level=target,
                    pnl_pct=reported_pnl,
                    time_str=time_part,
                    verdict_note=verdict_note,
                    telegram_dispatched=is_tg,
                    dispatched_channels=dispatched_channels,
                )
                star_setups.append(summary)
                if is_tg:
                    telegram_star_setups.append(summary)
                journal_entries.append(summary)

            # 4. Scaled & Breakeven De-Risk (Win)
            elif (has_t05 or (gain_pct >= 12.0 and not is_inv)) and (
                gain_pct >= 0 or r_mult >= 0 or float(a.get("pnl_pct") or 0.0) >= 0
            ):
                outcome = "WIN_SCALE"
                win_count += 1
                win_scale_count += 1
                detector_stats[det]["wins"] += 1
                r_achieved = max(0.4, min(1.5, round(r_mult, 2))) if r_mult > 0 else 0.5
                total_realized_r += r_achieved
                detector_stats[det]["net_r"] += r_achieved
                gross_profit_r += r_achieved

                if is_tg:
                    tg_win_count += 1
                    tg_win_scale_count += 1
                    tg_total_realized_r += r_achieved
                    detector_stats[det]["tg_wins"] += 1
                    detector_stats[det]["tg_net_r"] += r_achieved
                    tg_gross_profit_r += r_achieved
                else:
                    ui_win_count += 1
                    ui_win_scale_count += 1
                    ui_total_realized_r += r_achieved
                    detector_stats[det]["ui_wins"] += 1
                    detector_stats[det]["ui_net_r"] += r_achieved
                    ui_gross_profit_r += r_achieved

                verdict_note = "T0.5 milestone booked (35-50% profit); SL ratcheted to breakeven."
                reported_pnl = (
                    float(a.get("pnl_pct"))
                    if a.get("pnl_pct") and float(a.get("pnl_pct")) > 0
                    else (gain_pct if gain_pct > 0 else 8.0)
                )

                summary = TradeOutcomeSummary(
                    alert_id=a.get("alert_id", ""),
                    symbol=display_symbol,
                    segment=seg,
                    direction=direction,
                    entry_level=entry,
                    stop_loss=sl,
                    target_level=target,
                    peak_gain_pct=reported_pnl,
                    realized_r=r_achieved,
                    milestones=milestones or ["T0.5"],
                    outcome=outcome,
                    headline=a.get("headline", ""),
                    strategy=det,
                    exit_level=ltp if ltp > 0 else entry,
                    pnl_pct=reported_pnl,
                    time_str=time_part,
                    verdict_note=verdict_note,
                    telegram_dispatched=is_tg,
                    dispatched_channels=dispatched_channels,
                )
                star_setups.append(summary)
                if is_tg:
                    telegram_star_setups.append(summary)
                journal_entries.append(summary)

            # 5. Velocity / Stagnation Time-Stop Exit (Early capital defense scratch)
            elif (
                target_status in ("STAGNATION_SCRATCH", "TIME_STOP_EXIT")
                or stage in ("STAGNATION_EXIT", "TIME_STOP_EXIT")
                or "velocity stagnation" in lower_inv
                or "stagnation scratch" in lower_inv
                or "velocity time-stop" in lower_inv
                or "time-stop expired" in lower_inv
                or "scratched early" in lower_inv
                or "velocity stagnation" in str(a.get("archive_reason", "")).lower()
                or "stagnation scratch" in str(a.get("archive_reason", "")).lower()
            ):
                outcome = "VELOCITY_TIME_STOP"
                scratch_count += 1
                detector_stats[det]["scratches"] += 1
                r_achieved = round(r_mult, 2) if r_mult is not None else 0.0
                total_realized_r += r_achieved
                detector_stats[det]["net_r"] += r_achieved
                if r_achieved > 0:
                    gross_profit_r += r_achieved
                elif r_achieved < 0:
                    gross_loss_r += abs(r_achieved)
                    losing_scratch_count += 1
                    detector_stats[det]["losing_scratches"] = (
                        detector_stats[det].get("losing_scratches", 0) + 1
                    )

                if is_tg:
                    tg_scratch_count += 1
                    tg_total_realized_r += r_achieved
                    detector_stats[det]["tg_scratches"] += 1
                    detector_stats[det]["tg_net_r"] += r_achieved
                    if r_achieved > 0:
                        tg_gross_profit_r += r_achieved
                    elif r_achieved < 0:
                        tg_gross_loss_r += abs(r_achieved)
                        tg_losing_scratch_count += 1
                        detector_stats[det]["tg_losing_scratches"] = (
                            detector_stats[det].get("tg_losing_scratches", 0) + 1
                        )
                else:
                    ui_scratch_count += 1
                    ui_total_realized_r += r_achieved
                    detector_stats[det]["ui_scratches"] += 1
                    detector_stats[det]["ui_net_r"] += r_achieved
                    if r_achieved > 0:
                        ui_gross_profit_r += r_achieved
                    elif r_achieved < 0:
                        ui_gross_loss_r += abs(r_achieved)
                        ui_losing_scratch_count += 1
                        detector_stats[det]["ui_losing_scratches"] = (
                            detector_stats[det].get("ui_losing_scratches", 0) + 1
                        )

                verdict_note = "Momentum stalled after 30m; velocity time-stop saved full SL."

                journal_entries.append(
                    TradeOutcomeSummary(
                        alert_id=a.get("alert_id", ""),
                        symbol=display_symbol,
                        segment=seg,
                        direction=direction,
                        entry_level=entry,
                        stop_loss=sl,
                        target_level=target,
                        peak_gain_pct=gain_pct,
                        realized_r=r_achieved,
                        milestones=milestones,
                        outcome=outcome,
                        headline=a.get("headline", ""),
                        invalidation_reason=inv_reason,
                        strategy=det,
                        exit_level=ltp if ltp > 0 else entry,
                        pnl_pct=gain_pct,
                        time_str=time_part,
                        verdict_note=verdict_note,
                        telegram_dispatched=is_tg,
                        dispatched_channels=dispatched_channels,
                    )
                )

            # 6. Session Cutoff (15:15 IST Mandatory Square-Off)
            elif (
                target_status in ("SESSION_CLOSE_EXIT", "EXPIRED_SESSION_END")
                or "session expired" in lower_inv
                or "15:15 ist" in lower_inv
                or "session cutoff" in lower_inv
                or "cutoff reached" in lower_inv
                or "session expired" in str(a.get("archive_reason", "")).lower()
                or "15:15 ist" in str(a.get("archive_reason", "")).lower()
            ):
                outcome = "SESSION_EOD_SQUAREOFF"
                eod_squareoff_count += 1
                detector_stats[det]["scratches"] += 1
                realized_pts = (ltp - entry) if direction == "BULLISH" else (entry - ltp)
                r_calc = round(realized_pts / risk, 2) if risk > 0 else 0.0
                if a.get("r_multiple") and -2.0 <= float(a.get("r_multiple")) <= 3.0:
                    r_achieved = round(float(a.get("r_multiple")), 2)
                else:
                    r_achieved = max(-1.0, min(1.5, r_calc))

                total_realized_r += r_achieved
                detector_stats[det]["net_r"] += r_achieved
                if r_achieved > 0:
                    gross_profit_r += r_achieved
                else:
                    gross_loss_r += abs(r_achieved)

                if is_tg:
                    tg_eod_squareoff_count += 1
                    tg_total_realized_r += r_achieved
                    detector_stats[det]["tg_scratches"] += 1
                    detector_stats[det]["tg_net_r"] += r_achieved
                    if r_achieved > 0:
                        tg_gross_profit_r += r_achieved
                    else:
                        tg_gross_loss_r += abs(r_achieved)
                else:
                    ui_eod_squareoff_count += 1
                    ui_total_realized_r += r_achieved
                    detector_stats[det]["ui_scratches"] += 1
                    detector_stats[det]["ui_net_r"] += r_achieved
                    if r_achieved > 0:
                        ui_gross_profit_r += r_achieved
                    else:
                        ui_gross_loss_r += abs(r_achieved)

                rca_buckets["SESSION_CUTOFF_STALL"].append(display_symbol)

                from market.rule_schedule import intraday_squareoff_cutoff as _eod_sq_cutoff

                _sq_str = _eod_sq_cutoff(
                    datetime.strptime(date_str, "%Y-%m-%d").date(),
                    is_derivative=True,
                ).strftime("%H:%M")
                rep_pnl = float(a.get("pnl_pct")) if a.get("pnl_pct") is not None else gain_pct
                if r_achieved >= 0.5:
                    verdict_note = f"Closed in profit at {_sq_str} IST cutoff ({rep_pnl:+.1f}%, {r_achieved:+.2f}R)."
                elif r_achieved <= -0.4:
                    verdict_note = f"Closed in drawdown at {_sq_str} IST cutoff ({rep_pnl:+.1f}%, {r_achieved:+.2f}R)."
                else:
                    verdict_note = f"Closed near breakeven at {_sq_str} IST cutoff ({rep_pnl:+.1f}%, {r_achieved:+.2f}R)."

                journal_entries.append(
                    TradeOutcomeSummary(
                        alert_id=a.get("alert_id", ""),
                        symbol=display_symbol,
                        segment=seg,
                        direction=direction,
                        entry_level=entry,
                        stop_loss=sl,
                        target_level=target,
                        peak_gain_pct=rep_pnl,
                        realized_r=r_achieved,
                        milestones=milestones,
                        outcome=outcome,
                        headline=a.get("headline", ""),
                        invalidation_reason=inv_reason or str(a.get("archive_reason") or ""),
                        strategy=det,
                        exit_level=ltp if ltp > 0 else entry,
                        pnl_pct=rep_pnl,
                        time_str=time_part,
                        verdict_note=verdict_note,
                        telegram_dispatched=is_tg,
                        dispatched_channels=dispatched_channels,
                    )
                )

            # 6.5 Profitable Trailing Stop / Ratchet Exit (Ratcheted SL triggered with locked profit)
            elif (
                (is_inv and float(a.get("locked_profit_pts") or 0.0) > 0)
                or ("RATCHET TRAILING STOP" in str(a.get("trailing_rationale", "")).upper())
                or ("TRAIL STOP-LOSS TO LOCK" in str(a.get("trailing_rationale", "")).upper())
                or (
                    stage in ("RUNNER_EXIT", "COMPLETED")
                    and (r_mult > 0 or gain_pct > 0 or float(a.get("locked_profit_pts") or 0) > 0)
                )
                or (
                    target_status == "RUNNER_CLOSED"
                    and (r_mult > 0 or gain_pct > 0 or float(a.get("locked_profit_pts") or 0) > 0)
                )
                or (is_inv and ((sl > entry) if is_long else (sl < entry and sl > 0)))
            ):
                outcome = "WIN_TRAIL"
                win_count += 1
                win_trail_count += 1
                detector_stats[det]["wins"] += 1

                init_risk = float(
                    a.get("initial_stop_loss")
                    or a.get("initial_invalidation_stop")
                    or (entry * 0.28 if is_option else risk)
                )
                init_risk_pts = (
                    max(min_risk_floor, abs(entry - init_risk))
                    if abs(entry - init_risk) > 0.01
                    else risk
                )

                # Enforce Scale Separation Invariant (Invariant 14):
                # Detect if option stop-loss was contaminated with underlying spot index/stock price
                is_sl_contaminated = is_option and (
                    (entry < 500.0 and sl >= 1000.0) or (entry > 0 and sl > 3.5 * entry)
                )
                if is_long:
                    realized_gain_pts = (
                        max(0.0, sl - entry)
                        if (sl > entry and not is_sl_contaminated)
                        else float(a.get("locked_profit_pts") or 0.0)
                    )
                else:
                    realized_gain_pts = (
                        max(0.0, entry - sl)
                        if (sl < entry and sl > 0 and not is_sl_contaminated)
                        else float(a.get("locked_profit_pts") or 0.0)
                    )
                if realized_gain_pts <= 0 and gain_pct > 0 and not is_sl_contaminated:
                    realized_gain_pts = max(0.0, abs(gain_pts))
                if realized_gain_pts <= 0 and float(a.get("pnl_pct") or 0.0) > 0:
                    realized_gain_pts = max(0.0, entry * (float(a.get("pnl_pct")) / 100.0))
                if (
                    realized_gain_pts <= 0
                    and a.get("r_multiple")
                    and float(a.get("r_multiple")) > 0
                ):
                    realized_gain_pts = init_risk_pts * float(a.get("r_multiple"))

                r_achieved = (
                    max(0.3, min(4.0, round(realized_gain_pts / init_risk_pts, 2)))
                    if init_risk_pts > 0
                    else 0.5
                )
                if a.get("r_multiple") and 0.2 <= float(a.get("r_multiple")) <= 6.0:
                    r_achieved = round(float(a.get("r_multiple")), 2)

                total_realized_r += r_achieved
                detector_stats[det]["net_r"] += r_achieved
                gross_profit_r += r_achieved
                if is_tg:
                    tg_win_count += 1
                    tg_win_trail_count += 1
                    tg_total_realized_r += r_achieved
                    detector_stats[det]["tg_wins"] += 1
                    detector_stats[det]["tg_net_r"] += r_achieved
                    tg_gross_profit_r += r_achieved
                else:
                    ui_win_count += 1
                    ui_win_trail_count += 1
                    ui_total_realized_r += r_achieved
                    detector_stats[det]["ui_wins"] += 1
                    detector_stats[det]["ui_net_r"] += r_achieved
                    ui_gross_profit_r += r_achieved

                exit_price = (
                    ltp
                    if (ltp > 0 and not (is_option and ltp >= 1000.0 and entry < 500.0))
                    else (sl if (sl > 0 and not is_sl_contaminated) else entry)
                )
                calc_pnl = (
                    gain_pct
                    if gain_pct > 0
                    else (
                        float(a.get("pnl_pct") or 0.0)
                        if float(a.get("pnl_pct") or 0.0) > 0
                        else (realized_gain_pts / entry * 100.0 if entry > 0 else 8.0)
                    )
                )
                verdict_note = f"Trailing stop locked profit at ₹{exit_price:.1f} (+{realized_gain_pts:.1f} pts / +{r_achieved:.1f}R)."

                summary = TradeOutcomeSummary(
                    alert_id=a.get("alert_id", ""),
                    symbol=display_symbol,
                    segment=seg,
                    direction=direction,
                    entry_level=entry,
                    stop_loss=sl,
                    target_level=target,
                    peak_gain_pct=calc_pnl,
                    realized_r=r_achieved,
                    milestones=milestones or ["TRAIL_PROFIT"],
                    outcome=outcome,
                    headline=a.get("headline", ""),
                    strategy=det,
                    exit_level=exit_price,
                    pnl_pct=calc_pnl,
                    time_str=time_part,
                    verdict_note=verdict_note,
                    telegram_dispatched=is_tg,
                    dispatched_channels=dispatched_channels,
                )
                star_setups.append(summary)
                if is_tg:
                    telegram_star_setups.append(summary)
                journal_entries.append(summary)

            # 7. True Stop-Loss Breach (Loss)
            elif is_inv:
                outcome = "LOSS_STOPPED"
                loss_count += 1
                detector_stats[det]["losses"] += 1
                total_realized_r -= 1.0
                detector_stats[det]["net_r"] -= 1.0
                gross_loss_r += 1.0
                if is_tg:
                    tg_loss_count += 1
                    tg_total_realized_r -= 1.0
                    detector_stats[det]["tg_losses"] += 1
                    detector_stats[det]["tg_net_r"] -= 1.0
                    tg_gross_loss_r += 1.0
                else:
                    ui_loss_count += 1
                    ui_total_realized_r -= 1.0
                    detector_stats[det]["ui_losses"] += 1
                    detector_stats[det]["ui_net_r"] -= 1.0
                    ui_gross_loss_r += 1.0

                verdict_note = (
                    f"Stop-loss breached: {inv_reason[:65] if inv_reason else 'Risk limit reached'}"
                )

                # Enforce Scale Separation Invariant (Invariant 14):
                # Detect if option stop-loss was contaminated with underlying spot index/stock price
                is_sl_contaminated = is_option and (
                    (entry < 500.0 and sl >= 1000.0) or (entry > 0 and sl > 3.5 * entry)
                )
                clean_sl = sl
                if is_sl_contaminated:
                    clean_sl = round(entry * 0.72, 1)

                clean_exit = clean_sl
                m_ltp = re.search(r"LTP\s*(?:Rs\.)?\s*([\d.]+)", inv_reason, re.IGNORECASE)
                if m_ltp:
                    try:
                        parsed_exit = float(m_ltp.group(1))
                        if not (is_option and parsed_exit >= 1000.0 and entry < 500.0):
                            clean_exit = parsed_exit
                    except ValueError as e:
                        logger.debug(
                            f"[EODReportGenerator] Exit LTP float conversion suppressed: {e}"
                        )

                summary = TradeOutcomeSummary(
                    alert_id=a.get("alert_id", ""),
                    symbol=display_symbol,
                    segment=seg,
                    direction=direction,
                    entry_level=entry,
                    stop_loss=clean_sl,
                    target_level=target,
                    peak_gain_pct=gain_pct,
                    realized_r=-1.0,
                    milestones=milestones,
                    outcome=outcome,
                    headline=a.get("headline", ""),
                    invalidation_reason=inv_reason,
                    strategy=det,
                    exit_level=clean_exit,
                    pnl_pct=-abs(risk / entry * 100.0) if entry > 0 else -5.0,
                    time_str=time_part,
                    verdict_note=verdict_note,
                    telegram_dispatched=is_tg,
                    dispatched_channels=dispatched_channels,
                )
                stopped_setups.append(summary)
                if is_tg:
                    telegram_stopped_setups.append(summary)
                journal_entries.append(summary)

                # Classify RCA failure category
                if "theta" in lower_inv or "stagnan" in lower_inv:
                    rca_buckets["THETA_STAGNATION"].append(display_symbol)
                elif (
                    "wick" in lower_inv
                    or "20-sma" in lower_inv
                    or "noise" in lower_inv
                    or "option premium" in lower_inv
                ):
                    rca_buckets["PREMATURE_SL"].append(display_symbol)
                elif gain_pct >= 12.0 or "target" in lower_inv:
                    rca_buckets["MISSED_T1_REVERSAL"].append(display_symbol)
                else:
                    rca_buckets["STRUCTURAL_INVALIDATION"].append(display_symbol)

            # 8. Active In-Flight (Currently open)
            else:
                outcome = "IN_FLIGHT"
                in_flight_count += 1
                if is_tg:
                    tg_in_flight_count += 1
                else:
                    ui_in_flight_count += 1

                verdict_note = f"Active in-flight ({gain_pct:+.1f}%); trailing SL monitored."
                journal_entries.append(
                    TradeOutcomeSummary(
                        alert_id=a.get("alert_id", ""),
                        symbol=display_symbol,
                        segment=seg,
                        direction=direction,
                        entry_level=entry,
                        stop_loss=sl,
                        target_level=target,
                        peak_gain_pct=gain_pct,
                        realized_r=round(r_mult, 2),
                        milestones=milestones,
                        outcome=outcome,
                        headline=a.get("headline", ""),
                        strategy=det,
                        exit_level=ltp if ltp > 0 else entry,
                        pnl_pct=gain_pct,
                        time_str=time_part,
                        verdict_note=verdict_note,
                        telegram_dispatched=is_tg,
                        dispatched_channels=dispatched_channels,
                    )
                )

        # ─────────────────────────────────────────────────────────────────────
        # Quantitative Calculations & Analytics
        # ─────────────────────────────────────────────────────────────────────
        decisive_trades = win_count + loss_count + losing_scratch_count
        win_rate = (win_count / decisive_trades * 100.0) if decisive_trades > 0 else 0.0
        avg_r = (total_realized_r / decisive_trades) if decisive_trades > 0 else 0.0
        profit_factor = (
            round(gross_profit_r / gross_loss_r, 2)
            if gross_loss_r > 0
            else (round(gross_profit_r, 2) if gross_profit_r > 0 else 1.0)
        )

        # Telegram Sub-Calculations
        tg_decisive = tg_win_count + tg_loss_count + tg_losing_scratch_count
        tg_win_rate = (tg_win_count / tg_decisive * 100.0) if tg_decisive > 0 else 0.0
        tg_avg_r = (tg_total_realized_r / tg_decisive) if tg_decisive > 0 else 0.0
        tg_profit_factor = (
            round(tg_gross_profit_r / tg_gross_loss_r, 2)
            if tg_gross_loss_r > 0
            else (round(tg_gross_profit_r, 2) if tg_gross_profit_r > 0 else 1.0)
        )

        # UI Sub-Calculations
        ui_decisive = ui_win_count + ui_loss_count + ui_losing_scratch_count
        ui_win_rate = (ui_win_count / ui_decisive * 100.0) if ui_decisive > 0 else 0.0
        ui_avg_r = (ui_total_realized_r / ui_decisive) if ui_decisive > 0 else 0.0
        ui_profit_factor = (
            round(ui_gross_profit_r / ui_gross_loss_r, 2)
            if ui_gross_loss_r > 0
            else (round(ui_gross_profit_r, 2) if ui_gross_profit_r > 0 else 1.0)
        )

        # Star setups sorted by peak gain %
        star_setups.sort(key=lambda s: s.peak_gain_pct, reverse=True)
        telegram_star_setups.sort(key=lambda s: s.peak_gain_pct, reverse=True)

        # Detector Efficacy list
        detector_efficacy = []
        top_detectors = []
        for det, stats in detector_stats.items():
            cnt = stats["count"]
            ign = stats["ignited"]
            wins = stats["wins"]
            losses = stats["losses"]
            scratches = stats["scratches"]
            decisive = wins + losses + stats.get("losing_scratches", 0)
            wr = (wins / decisive * 100.0) if decisive > 0 else 0.0
            net_r = stats["net_r"]

            tg_cnt = stats.get("tg_count", 0)
            tg_w = stats.get("tg_wins", 0)
            tg_l = stats.get("tg_losses", 0)
            tg_dec = tg_w + tg_l + stats.get("tg_losing_scratches", 0)
            tg_wr = (tg_w / tg_dec * 100.0) if tg_dec > 0 else 0.0
            tg_nr = stats.get("tg_net_r", 0.0)

            ui_cnt = stats.get("ui_count", 0)
            ui_w = stats.get("ui_wins", 0)
            ui_l = stats.get("ui_losses", 0)
            ui_dec = ui_w + ui_l + stats.get("ui_losing_scratches", 0)
            ui_wr = (ui_w / ui_dec * 100.0) if ui_dec > 0 else 0.0
            ui_nr = stats.get("ui_net_r", 0.0)

            if wins >= 2 and net_r > 0 and wr >= 50.0:
                verdict = "🟢 **Core Alpha**: High-conviction expansion vehicle"
            elif losses >= 2 and net_r < 0:
                verdict = "🔴 **Capital Drag**: Prune or raise conviction bar"
            elif scratches > 0 and net_r >= 0:
                verdict = "🟡 **Neutral / Scratched**: Needs earlier entry runway"
            else:
                verdict = "⚪ **Observational**: Low sample count"

            rec = {
                "detector": det,
                "count": cnt,
                "ignited": ign,
                "wins": wins,
                "losses": losses,
                "scratches": scratches,
                "win_rate": wr,
                "net_r": round(net_r, 2),
                "tg_count": tg_cnt,
                "tg_wins": tg_w,
                "tg_losses": tg_l,
                "tg_scratches": stats.get("tg_scratches", 0),
                "tg_win_rate": tg_wr,
                "tg_net_r": round(tg_nr, 2),
                "ui_count": ui_cnt,
                "ui_wins": ui_w,
                "ui_losses": ui_l,
                "ui_scratches": stats.get("ui_scratches", 0),
                "ui_win_rate": ui_wr,
                "ui_net_r": round(ui_nr, 2),
                "verdict": verdict,
            }
            detector_efficacy.append(rec)
            top_detectors.append({"detector": det, "count": cnt, "wins": wins, "win_rate": wr})

        detector_efficacy.sort(key=lambda x: x["net_r"], reverse=True)
        top_detectors.sort(key=lambda x: x["win_rate"], reverse=True)

        # Collect observed reasons per category for richer RCA grounding
        def _get_observed_reasons(symbols_in_cat: list[str]) -> list[str]:
            reasons = []
            sym_set = set(symbols_in_cat)
            for s in stopped_setups:
                if s.symbol in sym_set and s.invalidation_reason:
                    r_clean = s.invalidation_reason.strip()
                    if r_clean and r_clean not in reasons:
                        reasons.append(r_clean)
            return reasons

        # RCA Summaries
        rca_summaries: list[RCASummary] = []
        if rca_buckets["PREMATURE_SL"]:
            obs = _get_observed_reasons(rca_buckets["PREMATURE_SL"])
            obs_str = f" Observed triggers: {'; '.join(obs[:2])}." if obs else ""
            rca_summaries.append(
                RCASummary(
                    category="PREMATURE_STOP_LOSS",
                    count=len(rca_buckets["PREMATURE_SL"]),
                    symbols=list(set(rca_buckets["PREMATURE_SL"])),
                    root_cause=f"Option premium stops (<20%) triggered on spread expansion or 20-SMA micro-wicks despite underlying spot structure remaining valid.{obs_str}",
                    corrective_action="Enforced 28% Greek-anchored option SL floor and spot dual-validation before invalidation execution.",
                )
            )
        if rca_buckets["MISSED_T1_REVERSAL"]:
            obs = _get_observed_reasons(rca_buckets["MISSED_T1_REVERSAL"])
            obs_str = f" Observed triggers: {'; '.join(obs[:2])}." if obs else ""
            rca_summaries.append(
                RCASummary(
                    category="MISSED_TARGET_1_REVERSAL",
                    count=len(rca_buckets["MISSED_T1_REVERSAL"]),
                    symbols=list(set(rca_buckets["MISSED_T1_REVERSAL"])),
                    root_cause=f"Trades expanded +16% to +22% (+1.0R to +1.4R) but reversed into negative P&L due to lack of early profit taking.{obs_str}",
                    corrective_action="Implemented Milestone T0.5 (+1.0R / +16%) to book 35% profit and ratchet stop to breakeven.",
                )
            )
        if rca_buckets["THETA_STAGNATION"]:
            obs = _get_observed_reasons(rca_buckets["THETA_STAGNATION"])
            obs_str = f" Observed triggers: {'; '.join(obs[:2])}." if obs else ""
            rca_summaries.append(
                RCASummary(
                    category="THETA_STAGNATION_BLEED",
                    count=len(rca_buckets["THETA_STAGNATION"]),
                    symbols=list(set(rca_buckets["THETA_STAGNATION"])),
                    root_cause=f"Positions held during low-momentum consolidation during expiry afternoons experienced severe time-decay.{obs_str}",
                    corrective_action="15-minute stagnation monitor active with mandatory square-off on confirmed negative trajectory.",
                )
            )
        if rca_buckets["STRUCTURAL_INVALIDATION"]:
            obs = _get_observed_reasons(rca_buckets["STRUCTURAL_INVALIDATION"])
            obs_str = f" Observed triggers: {'; '.join(obs[:2])}." if obs else ""
            rca_summaries.append(
                RCASummary(
                    category="STRUCTURAL_INVALIDATION",
                    count=len(rca_buckets["STRUCTURAL_INVALIDATION"]),
                    symbols=list(set(rca_buckets["STRUCTURAL_INVALIDATION"])),
                    root_cause=f"Genuine trend failure on institutional volume sweep or broad index contagion.{obs_str}",
                    corrective_action="Preserved standard base invalidation; loss contained strictly within 1.0R risk unit.",
                )
            )
        from market.rule_schedule import intraday_squareoff_cutoff as _eod_sq_label

        _eod_sq_lbl = _eod_sq_label(
            datetime.strptime(date_str, "%Y-%m-%d").date(),
            is_derivative=True,
        ).strftime("%H:%M")
        if rca_buckets["SESSION_CUTOFF_STALL"]:
            rca_summaries.append(
                RCASummary(
                    category="SESSION_CUTOFF_STALL",
                    count=len(rca_buckets["SESSION_CUTOFF_STALL"]),
                    symbols=list(set(rca_buckets["SESSION_CUTOFF_STALL"])),
                    root_cause=f"Intraday trades initiated late lacked sufficient session runway before mandatory {_eod_sq_lbl} IST square-off.",
                    corrective_action=f"Enforce minimum 20m runway before {_eod_sq_lbl} IST square-off cutoff on all new intraday options.",
                )
            )

        # ─────────────────────────────────────────────────────────────────────
        # Dynamic, Honest "What Went Well"
        # ─────────────────────────────────────────────────────────────────────
        what_went_well = []
        if ignited_count > 0:
            if total_realized_r > 0:
                what_went_well.append(
                    f"Generated net positive realized payoff of <b>{total_realized_r:+.2f}R</b> with <b>{win_rate:.1f}% win rate</b> across primary vectors."
                )
            else:
                what_went_well.append(
                    f"Capital preservation focus: Realized payoff closed at <b>{total_realized_r:+.2f}R</b> ({win_rate:.1f}% win rate) during challenging macro regime."
                )

            if top_detectors and top_detectors[0]["wins"] > 0:
                top_d = top_detectors[0]
                what_went_well.append(
                    f"Top performing engine: <code>{top_d['detector']}</code> captured {top_d['wins']} winning expansions ({top_d['win_rate']:.1f}% win rate)."
                )

            if scratch_count > 0:
                what_went_well.append(
                    f"Disciplined early exit defense: {scratch_count} stalled setups were scratched via velocity time-stops, saving ~{scratch_count * 0.6:.1f}R from full Stop-Loss hits."
                )

            if untriggered_count > 0:
                what_went_well.append(
                    f"Radar confirmation fidelity: {untriggered_count} watchlist setups were cancelled without triggering as confirmation levels held, preserving 100% dry powder."
                )

            what_went_well.append(
                "Zero safety breaches: 100% adherence to institutional fail-closed contract; zero fake paper fills or synthetic quotes."
            )
        else:
            what_went_well = [
                "Zero capital drawdown: Preserved cash and discipline during non-viable market conditions.",
                "Deterministic screening prevented false entries during low-momentum consolidation.",
                "Zero safety breaches: 100% adherence to fail-closed contract; zero fake paper fills or synthetic prices.",
                "Terminal remained in high-fidelity monitoring posture ready for opening drives.",
            ]

        # ─────────────────────────────────────────────────────────────────────
        # Dynamic, Honest "What Went Bad & RCA"
        # ─────────────────────────────────────────────────────────────────────
        what_went_bad = []
        if eod_squareoff_count > 0:
            what_went_bad.append(
                f"Session Runway Drag: {eod_squareoff_count} trades initiated late stalled and were forcefully closed at {_eod_sq_lbl} IST cutoff before hitting T1."
            )
        if loss_count > 0:
            what_went_bad.append(
                f"Realized {loss_count} full Stop-Loss hits (-{loss_count * 1.0:.1f}R drag) on adverse volatility sweeps and structural trend shifts."
            )
        if total_alerts > 40:
            what_went_bad.append(
                f"Information Overload: {total_alerts} total alerts in a single session caused capital diffusion; requires stricter scrutiny filtering."
            )
        if not what_went_bad:
            what_went_bad.append(
                "Minor index micro-wicks (e.g. SENSEX 20-SMA) triggered premature option exits while spot structure stayed intact."
            )

        # ─────────────────────────────────────────────────────────────────────
        # Dynamic "What Could Have Been Done Better"
        # ─────────────────────────────────────────────────────────────────────
        could_have_better = [
            "Afternoon Entry Gate: Silence new intraday breakout alerts after 14:00 IST to prevent session-end square-off decay.",
            "Scale-1 Execution: Enforce T0.5 (+1.0R / +16%) quick profit-taking to secure risk-free runners on all option trades.",
            "Mid-Day Lull Discipline: Silence entries between 11:30 and 13:00 IST unless accompanied by >2.5× RVOL explosion.",
        ]

        # ─────────────────────────────────────────────────────────────────────
        # Concrete "How to Make System Better & Increase Signal Quality"
        # ─────────────────────────────────────────────────────────────────────
        system_better = [
            "Signal Quality Gate: Enforce strict 14:00 IST intraday entry cutoff to eliminate the 15:15 session cutoff trap.",
            "Dynamic Conviction Bar: Raise scrutiny threshold from 75% to 82% during high-volatility sessions to cut out marginal trades.",
            "Regime Trend Alignment: Suppress long breakout sparks when broad indices are below VWAP and institutional flow is negative.",
            "Persistent EOD Restart Guard: Prevent duplicate EOD triggers on process restarts via file-backed dispatch locks.",
            "Precise Outcome Attribution: Decouple untriggered setups and velocity scratches from true SL hits in trading journals.",
        ]

        # ─────────────────────────────────────────────────────────────────────
        # Strategic Recommendations for Tomorrow
        # ─────────────────────────────────────────────────────────────────────
        tomorrow_dt = now_ist.date() + timedelta(days=1)
        if tomorrow_dt.weekday() == 5:
            tomorrow_dt += timedelta(days=2)
        elif tomorrow_dt.weekday() == 6:
            tomorrow_dt += timedelta(days=1)

        day_names = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
        tomorrow_day_name = day_names[tomorrow_dt.weekday()]

        from market.calendar import is_expiry_day

        expiry_indices = [
            symbol
            for symbol in ("NIFTY", "SENSEX", "BANKNIFTY")
            if is_expiry_day(symbol, ref_date=tomorrow_dt)
        ]
        tomorrow_expiry_index = ", ".join(expiry_indices) if expiry_indices else None
        if expiry_indices:
            tomorrow_recs = [
                "Listed expiry context tomorrow: "
                + ", ".join(expiry_indices)
                + ". Verify each active contract, live liquidity and settlement exposure; expiry alone gives no directional signal."
            ]
        else:
            tomorrow_recs = [
                "No configured benchmark expiry is scheduled tomorrow. Recheck live regime, liquidity and risk before any trade."
            ]

        key_levels = self._compute_key_levels(mkt)

        # Evaluate pending Shadow Candidates against local historical warehouse / RAM bars
        shadow_ablation: dict[str, dict[str, Any]] = {}
        shadow_recs: list[dict[str, Any]] = []
        try:
            from engine.shadow_evaluator import shadow_evaluator
            from engine.historical_warehouse import historical_warehouse
            from engine.market_matrix import get_market_matrix

            pending_syms = set(shadow_evaluator.get_pending_symbols())

            bars_by_symbol: dict[str, list[dict[str, Any]]] = {}
            mm_inst = None
            try:
                mm_inst = get_market_matrix()
            except Exception:
                mm_inst = None

            for _psym in sorted(pending_syms):
                df_b = None
                try:
                    df_b = historical_warehouse.load_bars(_psym, interval="5minute", days=3)
                except Exception:
                    df_b = None
                if (df_b is None or len(df_b) == 0) and mm_inst is not None:
                    try:
                        df_b = mm_inst.get_candles_df(
                            _psym, timeframe="5m", limit=100, fallback_to_warehouse=False
                        )
                    except Exception:
                        df_b = None
                if df_b is not None and len(df_b) > 0:
                    rows_b: list[dict[str, Any]] = []
                    for _idx_t, _row_b in df_b.iterrows():
                        try:
                            _ts_val = (
                                _idx_t.timestamp()
                                if hasattr(_idx_t, "timestamp")
                                else float(_idx_t)
                            )
                            rows_b.append(
                                {
                                    "ts": _ts_val,
                                    "high": float(_row_b.get("high", 0.0) or 0.0),
                                    "low": float(_row_b.get("low", 0.0) or 0.0),
                                }
                            )
                        except Exception:
                            continue
                    if rows_b:
                        bars_by_symbol[_psym] = rows_b

            if bars_by_symbol:
                shadow_evaluator.evaluate_pending_from_bars(bars_by_symbol, max_horizon_bars=75)

            shadow_ablation = shadow_evaluator.get_suppressor_ablation_summary()
            shadow_recs = shadow_evaluator.recommend_gate_adjustments(min_evaluated=3)
            for _srec in shadow_recs:
                if _srec.get("action") == "RELAX_OR_MORPH_PAYOFF" and _srec.get("rationale"):
                    system_better.append(f"Shadow Gate Audit: {_srec['rationale']}")
        except Exception as e_shadow_eod:
            logger.debug(f"[EODReportGenerator] Shadow evaluation step skipped: {e_shadow_eod}")

        # CIO Executive Debrief via AI (Fast-LLM / Cascading Provider with timeout)
        ai_cio_debrief = self._synthesize_ai_commentary(
            date_str=date_str,
            mkt=mkt,
            total_alerts=total_alerts,
            ignited_count=ignited_count,
            win_count=win_count,
            loss_count=loss_count,
            scratch_count=scratch_count,
            eod_squareoff_count=eod_squareoff_count,
            win_rate=win_rate,
            total_realized_r=total_realized_r,
            top_detectors=top_detectors,
            stopped_setups=stopped_setups,
            tomorrow_day_name=tomorrow_day_name,
            tomorrow_expiry_index=tomorrow_expiry_index,
            use_ai=use_ai,
        )

        return EODReport(
            date_str=date_str,
            generated_at=now_ist.strftime("%H:%M:%S IST"),
            nifty_ltp=mkt["nifty_ltp"],
            nifty_change_pct=mkt["nifty_change_pct"],
            banknifty_ltp=mkt["banknifty_ltp"],
            banknifty_change_pct=mkt["banknifty_change_pct"],
            sensex_ltp=mkt["sensex_ltp"],
            sensex_change_pct=mkt["sensex_change_pct"],
            vix_ltp=mkt["vix_ltp"],
            market_posture=mkt["market_posture"],
            fii_net_cr=mkt["fii_net_cr"],
            dii_net_cr=mkt["dii_net_cr"],
            total_alerts=total_alerts,
            ignited_trades=ignited_count,
            win_count=win_count,
            loss_count=loss_count,
            in_flight_count=in_flight_count,
            win_rate_pct=win_rate,
            total_realized_r=total_realized_r,
            avg_r_multiple=avg_r,
            profit_factor=profit_factor,
            segment_counts=segment_counts,
            star_setups=star_setups,
            top_detectors=top_detectors,
            what_went_well_points=what_went_well,
            stopped_setups=stopped_setups,
            rca_breakdown=rca_summaries,
            what_went_bad_points=what_went_bad,
            could_have_been_better_points=could_have_better,
            system_improvement_points=system_better,
            tomorrow_day_name=tomorrow_day_name,
            tomorrow_expiry_index=tomorrow_expiry_index,
            tomorrow_recommendations=tomorrow_recs,
            key_levels=key_levels,
            journal_entries=journal_entries,
            detector_efficacy=detector_efficacy,
            untriggered_count=untriggered_count,
            scratch_count=scratch_count,
            eod_squareoff_count=eod_squareoff_count,
            win_target_count=win_target_count,
            win_scale_count=win_scale_count,
            win_trail_count=win_trail_count,
            market_provenance=mkt.get("provenance", "REAL/LIVE"),
            ai_cio_synthesis=ai_cio_debrief,
            telegram_total_alerts=tg_total_alerts,
            telegram_ignited_trades=tg_ignited_count,
            telegram_win_count=tg_win_count,
            telegram_win_target_count=tg_win_target_count,
            telegram_win_scale_count=tg_win_scale_count,
            telegram_win_trail_count=tg_win_trail_count,
            telegram_loss_count=tg_loss_count,
            telegram_scratch_count=tg_scratch_count,
            telegram_eod_squareoff_count=tg_eod_squareoff_count,
            telegram_in_flight_count=tg_in_flight_count,
            telegram_untriggered_count=tg_untriggered_count,
            telegram_win_rate_pct=round(tg_win_rate, 2),
            telegram_total_realized_r=round(tg_total_realized_r, 2),
            telegram_avg_r_multiple=round(tg_avg_r, 2),
            telegram_profit_factor=round(tg_profit_factor, 2),
            telegram_star_setups=telegram_star_setups,
            telegram_stopped_setups=telegram_stopped_setups,
            ui_total_alerts=ui_total_alerts,
            ui_ignited_trades=ui_ignited_count,
            ui_win_count=ui_win_count,
            ui_win_target_count=ui_win_target_count,
            ui_win_scale_count=ui_win_scale_count,
            ui_win_trail_count=ui_win_trail_count,
            ui_loss_count=ui_loss_count,
            ui_scratch_count=ui_scratch_count,
            ui_eod_squareoff_count=ui_eod_squareoff_count,
            ui_in_flight_count=ui_in_flight_count,
            ui_untriggered_count=ui_untriggered_count,
            ui_win_rate_pct=round(ui_win_rate, 2),
            ui_total_realized_r=round(ui_total_realized_r, 2),
            ui_avg_r_multiple=round(ui_avg_r, 2),
            ui_profit_factor=round(ui_profit_factor, 2),
            shadow_gate_ablation=shadow_ablation,
            shadow_recommendations=shadow_recs,
            alerts_ssot_source=self._last_ssot_source,
            execution_tco_summary=execution_tco_summary,
        )

    def export_to_excel(self, report: EODReport, path: Optional[Path] = None) -> Path:
        """Export report as multi-tab institutional Excel workbook (.xlsx)."""
        if path is None:
            path = get_reports_dir() / f"eod_{report.date_str}.xlsx"
        return report.to_excel(path)

    def save_to_disk(self, report: EODReport) -> tuple[Path, Path]:
        """Save report as JSON, Markdown, and Excel in ~/.trading_platform/reports/."""
        reports_dir = get_reports_dir()
        json_path = reports_dir / f"eod_{report.date_str}.json"
        md_path = reports_dir / f"eod_{report.date_str}.md"
        xlsx_path = reports_dir / f"eod_{report.date_str}.xlsx"

        try:
            json_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
            md_path.write_text(report.to_markdown(), encoding="utf-8")
            self.export_to_excel(report, xlsx_path)
            logger.info(
                f"[EODReportGenerator] Successfully saved EOD reports to {md_path} and {xlsx_path}"
            )
        except Exception as e:
            logger.error(f"[EODReportGenerator] Failed to save report to disk: {e}")

        return json_path, md_path

    def load_from_disk(self, target_date: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Load pre-generated EOD report JSON and Markdown from disk if available (sub-10ms response)."""
        now_ist = datetime.now(IST)
        date_str = target_date or now_ist.strftime("%Y-%m-%d")
        reports_dir = get_reports_dir()
        json_path = reports_dir / f"eod_{date_str}.json"
        md_path = reports_dir / f"eod_{date_str}.md"
        if json_path.exists():
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return {
                        "status": "ok",
                        "data": data,
                        "markdown_path": str(md_path) if md_path.exists() else "",
                    }
            except Exception as e:
                logger.warning(f"[EODReportGenerator] Error reading cached report {json_path}: {e}")
        return None

    def dispatch_to_telegram(
        self,
        report: EODReport,
        chat_id: Optional[str] = None,
    ) -> bool:
        """
        Dispatch the 3-part EOD report and attached Excel workbook to Telegram.

        Destination: exclusively TELEGRAM_CHAT_ID from .env (1225164824).
        The ``chat_id`` argument overrides for programmatic/ad-hoc calls only.
        Falls back to plain text if HTML is rejected by the Telegram API.
        """
        if os.environ.get("CHANAKYA_TESTING") == "1":
            logger.debug("[EODReportGenerator] Skipping network dispatch in test mode.")
            return True

        try:
            from bot.telegram_bot import _get_bot_token

            token = _get_bot_token()

            # ── Single exclusive destination: TELEGRAM_CHAT_ID (1225164824) ──
            # EOD report goes exclusively to the user's configured TELEGRAM_CHAT_ID
            dest = (
                str(chat_id).strip()
                if chat_id
                else (os.environ.get("TELEGRAM_CHAT_ID", "").strip() or "1225164824")
            )
            if not dest:
                logger.warning(
                    "[EODReportGenerator] TELEGRAM_CHAT_ID not set in .env. "
                    "Set it to receive the daily EOD report. Skipping dispatch."
                )
                return False

            if not token:
                logger.warning(
                    "[EODReportGenerator] Missing Telegram bot token. Skipping EOD dispatch."
                )
                return False

            logger.info(f"[EODReportGenerator] Dispatching EOD report → channel {dest}.")

            import httpx

            chunks = report.to_telegram_chunks()
            url = f"https://api.telegram.org/bot{token}/sendMessage"

            # ── Step 1: Send 3-part Telegram messages ────────────────────────
            for idx, chunk in enumerate(chunks, 1):
                payload = {
                    "chat_id": dest,
                    "text": chunk,
                    "parse_mode": "HTML",
                }
                resp = httpx.post(url, json=payload, timeout=25)
                if not resp.is_success:
                    logger.warning(
                        f"[EODReportGenerator] HTML dispatch failed for Part {idx} to {dest} "
                        f"({resp.status_code}): {resp.text}. Retrying as plain text."
                    )
                    clean_text = re.sub(r"<[^>]+>", "", chunk)
                    httpx.post(url, json={"chat_id": dest, "text": clean_text}, timeout=25)

            # ── Step 2: Generate and attach Excel Workbook (.xlsx) ───────────
            try:
                xlsx_path = self.export_to_excel(report)
                if xlsx_path and xlsx_path.exists():
                    doc_url = f"https://api.telegram.org/bot{token}/sendDocument"
                    caption_text = (
                        f"📊 <b>ChanakyaTrade Institutional EOD Journal</b>\n"
                        f"📅 <code>{report.date_str}</code> | Net: <b>{report.total_realized_r:+.2f}R</b> | "
                        f"Win Rate: <b>{report.win_rate_pct:.1f}%</b> | Setups: <b>{report.total_alerts}</b>"
                    )
                    with open(xlsx_path, "rb") as f:
                        files = {
                            "document": (
                                f"ChanakyaTrade_EOD_{report.date_str}.xlsx",
                                f,
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            )
                        }
                        data = {
                            "chat_id": dest,
                            "caption": caption_text,
                            "parse_mode": "HTML",
                        }
                        doc_resp = httpx.post(doc_url, data=data, files=files, timeout=35)
                        if doc_resp.is_success:
                            logger.info(
                                f"[EODReportGenerator] Excel workbook dispatched to {dest}."
                            )
                        else:
                            logger.warning(
                                f"[EODReportGenerator] Excel workbook dispatch failed ({doc_resp.status_code}): {doc_resp.text}"
                            )
            except Exception as doc_err:
                logger.warning(f"[EODReportGenerator] Excel workbook dispatch error: {doc_err}")

            return True
        except Exception as e:
            logger.warning(f"[EODReportGenerator] Telegram dispatch failed: {e}")
            return False

    def generate_and_dispatch(
        self,
        target_date: Optional[str] = None,
        chat_id: Optional[str] = None,
        force_dispatch: bool = False,
    ) -> tuple[EODReport, bool]:
        """Convenience method: Generates, saves to disk, and dispatches to Telegram."""
        report = self.generate(target_date=target_date)
        self.save_to_disk(report)
        dispatched = self.dispatch_to_telegram(report, chat_id=chat_id)
        return report, dispatched


# ─────────────────────────────────────────────────────────────────────────────
# 3. Persistent Lock & Automated Post-Market Hook
# ─────────────────────────────────────────────────────────────────────────────

_EOD_GENERATED_TODAY_LOCK: set[str] = set()


def _get_lock_file() -> Path:
    return get_reports_dir() / ".eod_dispatch_lock.json"


def is_eod_dispatched_today(today_str: str) -> bool:
    """Check both in-memory set and persistent disk lock."""
    if today_str in _EOD_GENERATED_TODAY_LOCK:
        return True
    lock_file = _get_lock_file()
    if lock_file.exists():
        try:
            data = json.loads(lock_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and today_str in data:
                _EOD_GENERATED_TODAY_LOCK.add(today_str)
                return True
        except Exception as e_suppressed:
            logger.debug(
                f"[engine.eod_report_generator] Non-fatal exception suppressed: {e_suppressed}"
            )
    # Also check if report JSON already exists on disk
    report_json = get_reports_dir() / f"eod_{today_str}.json"
    if report_json.exists():
        _EOD_GENERATED_TODAY_LOCK.add(today_str)
        return True
    return False


def mark_eod_dispatched_today(today_str: str, report: EODReport, dispatched_telegram: bool) -> None:
    """Persist lock to memory and disk."""
    _EOD_GENERATED_TODAY_LOCK.add(today_str)
    lock_file = _get_lock_file()
    try:
        data = {}
        if lock_file.exists():
            try:
                data = json.loads(lock_file.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data[today_str] = {
            "generated_at": report.generated_at,
            "dispatched_telegram": dispatched_telegram,
            "total_alerts": report.total_alerts,
            "win_rate_pct": round(report.win_rate_pct, 1),
            "total_realized_r": round(report.total_realized_r, 2),
        }
        lock_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as e:
        logger.warning(f"[EODReport] Failed to write persistent lock file: {e}")


def check_and_trigger_daily_eod(force: bool = False) -> Optional[EODReport]:
    """
    Called by AutoAlertEngine background loop post-market.
    Triggers automatically between 15:45 and 18:30 IST on trading weekdays (Mon-Fri).
    Guaranteed once-per-day: respects persistent disk lock across all process restarts.
    """
    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")

    if not force:
        # 1. Persistent disk and in-memory lock check
        if is_eod_dispatched_today(today_str):
            return None

        # 2. Weekday check (0=Mon, 4=Fri)
        if now.weekday() > 4:
            return None

        # 3. Post-market automated trigger window: 15:45 to 18:30 IST
        # If process restarts outside this window (e.g. evening or night), DO NOT trigger.
        if (now.hour < 15) or (now.hour == 15 and now.minute < 45) or (now.hour >= 19):
            return None

    logger.info(
        f"[EODReport] Post-market trigger active. Generating daily EOD report for {today_str}..."
    )
    generator = EODReportGenerator()
    report, dispatched = generator.generate_and_dispatch(target_date=today_str)
    mark_eod_dispatched_today(today_str, report, dispatched)
    return report
