"""
engine/eod_report_excel_summary.py
──────────────────────────────────
Tab 1 (1_Executive_Summary) builder for the multi-tab EOD Excel journal.
Extracted cleanly from ``engine/eod_report_generator.py``.
"""

from __future__ import annotations

from typing import Any


def build_executive_summary_sheet(wb: Any, self: Any, styles: dict[str, Any]) -> None:
    """Populate Tab 1 (1_Executive_Summary) inside the given OpenPyXL workbook."""
    from openpyxl.styles import Alignment

    FONT_TITLE = styles["FONT_TITLE"]
    FONT_SECTION = styles["FONT_SECTION"]
    FONT_HEADER = styles["FONT_HEADER"]
    FONT_DATA = styles["FONT_DATA"]
    FONT_DATA_BOLD = styles["FONT_DATA_BOLD"]
    FONT_MUTED = styles["FONT_MUTED"]
    FONT_WIN = styles["FONT_WIN"]
    FONT_LOSS = styles["FONT_LOSS"]
    FILL_TITLE = styles["FILL_TITLE"]
    FILL_SECTION = styles["FILL_SECTION"]
    FILL_HEADER = styles["FILL_HEADER"]
    FILL_ZEBRA = styles["FILL_ZEBRA"]
    FILL_WHITE = styles["FILL_WHITE"]
    FILL_WIN = styles["FILL_WIN"]
    FILL_LOSS = styles["FILL_LOSS"]
    BORDER_DATA = styles["BORDER_DATA"]
    ALIGN_LEFT = styles["ALIGN_LEFT"]
    ALIGN_RIGHT = styles["ALIGN_RIGHT"]
    ALIGN_CENTER = styles["ALIGN_CENTER"]
    ALIGN_HEADER = styles["ALIGN_HEADER"]
    FMT_CURRENCY = styles["FMT_CURRENCY"]
    FMT_PERCENT = styles["FMT_PERCENT"]
    FMT_PERCENT_PLAIN = styles["FMT_PERCENT_PLAIN"]
    FMT_R = styles["FMT_R"]
    FMT_INT = styles["FMT_INT"]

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
        ws1[f"A{curr_row}"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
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
