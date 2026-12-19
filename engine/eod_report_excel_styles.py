"""
engine/eod_report_excel_styles.py
─────────────────────────────────
Shared OpenPyXL visual style bundle for the multi-tab EOD Excel journal.
Single source of truth imported by ``eod_report_excel_summary.py`` and ``eod_report_excel.py``.
"""

from __future__ import annotations

from typing import Any


def build_excel_styles() -> dict[str, Any]:
    """Build and return canonical OpenPyXL fonts, fills, borders, alignments, and number formats."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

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

    return {
        "FONT_TITLE": FONT_TITLE,
        "FONT_SECTION": FONT_SECTION,
        "FONT_HEADER": FONT_HEADER,
        "FONT_DATA": FONT_DATA,
        "FONT_DATA_BOLD": FONT_DATA_BOLD,
        "FONT_MUTED": FONT_MUTED,
        "FONT_WIN": FONT_WIN,
        "FONT_LOSS": FONT_LOSS,
        "FONT_AMBER": FONT_AMBER,
        "FONT_SKY": FONT_SKY,
        "FILL_TITLE": FILL_TITLE,
        "FILL_SECTION": FILL_SECTION,
        "FILL_HEADER": FILL_HEADER,
        "FILL_ZEBRA": FILL_ZEBRA,
        "FILL_WHITE": FILL_WHITE,
        "FILL_WIN": FILL_WIN,
        "FILL_LOSS": FILL_LOSS,
        "FILL_AMBER": FILL_AMBER,
        "FILL_SKY": FILL_SKY,
        "THIN_SIDE": THIN_SIDE,
        "BORDER_DATA": BORDER_DATA,
        "ALIGN_LEFT": ALIGN_LEFT,
        "ALIGN_RIGHT": ALIGN_RIGHT,
        "ALIGN_CENTER": ALIGN_CENTER,
        "ALIGN_HEADER": ALIGN_HEADER,
        "FMT_CURRENCY": FMT_CURRENCY,
        "FMT_PERCENT": FMT_PERCENT,
        "FMT_PERCENT_PLAIN": FMT_PERCENT_PLAIN,
        "FMT_R": FMT_R,
        "FMT_INT": FMT_INT,
    }
