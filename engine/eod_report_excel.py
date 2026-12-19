"""
engine/eod_report_excel.py
──────────────────────────
Multi-tab institutional Excel workbook (.xlsx) renderer for ``EODReport``.
Orchestrates ``eod_report_excel_styles.py`` and ``eod_report_excel_summary.py`` (Tab 1)
and builds Tabs 2–6 (Telegram Trades, Trading Journal, Strategy Efficacy, Forensic RCA,
Tomorrow Playbook) plus column auto-width sizing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from engine.eod_report_excel_styles import build_excel_styles
from engine.eod_report_excel_summary import build_executive_summary_sheet


def render_eod_excel(self: Any, file_path: str | Path) -> Path:
    """Generate the multi-tab EOD Excel workbook and return its output Path."""
    import openpyxl
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    styles = build_excel_styles()
    FONT_TITLE = styles["FONT_TITLE"]
    FONT_SECTION = styles["FONT_SECTION"]
    FONT_HEADER = styles["FONT_HEADER"]
    FONT_DATA = styles["FONT_DATA"]
    FONT_DATA_BOLD = styles["FONT_DATA_BOLD"]
    FONT_MUTED = styles["FONT_MUTED"]
    FONT_WIN = styles["FONT_WIN"]
    FONT_LOSS = styles["FONT_LOSS"]
    FONT_AMBER = styles["FONT_AMBER"]
    FONT_SKY = styles["FONT_SKY"]
    FILL_TITLE = styles["FILL_TITLE"]
    FILL_SECTION = styles["FILL_SECTION"]
    FILL_HEADER = styles["FILL_HEADER"]
    FILL_ZEBRA = styles["FILL_ZEBRA"]
    FILL_WHITE = styles["FILL_WHITE"]
    FILL_WIN = styles["FILL_WIN"]
    FILL_LOSS = styles["FILL_LOSS"]
    FILL_AMBER = styles["FILL_AMBER"]
    FILL_SKY = styles["FILL_SKY"]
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

    build_executive_summary_sheet(wb, self, styles)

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
