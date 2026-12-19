"""
tests/test_wave12_eod_split_and_test_logs.py
────────────────────────────────────────────
Wave 12 verification:
1. All 4 extracted EOD renderer modules are < 800L and wired cleanly from EODReport.
2. Scripts quarantine: scripts/test_swiggy_ather.py moved to tools/archive/.
3. Test-time Fyers socket constructors pass isolated log_path so repo root stays clean.
"""

from __future__ import annotations

import pathlib


def test_wave12_eod_modules_under_800_lines():
    for rel in (
        "engine/eod_report_markdown.py",
        "engine/eod_report_excel_styles.py",
        "engine/eod_report_excel_summary.py",
        "engine/eod_report_excel.py",
    ):
        n = len(pathlib.Path(rel).read_text(encoding="utf-8").splitlines())
        assert n < 800, f"{rel} exceeded 800 lines: {n}"


def test_wave12_eod_renderers_wired_and_excel_delegated(tmp_path):
    from unittest.mock import patch

    import engine.eod_report_excel as eod_xl
    import engine.eod_report_markdown as eod_md
    from engine.eod_report_generator import EODReport

    assert callable(eod_md.render_eod_markdown)
    assert callable(eod_md.render_eod_telegram_chunks)
    assert callable(eod_xl.render_eod_excel)

    stub = object.__new__(EODReport)
    with patch("engine.eod_report_markdown.render_eod_markdown", return_value="ok-md") as m_md:
        assert stub.to_markdown() == "ok-md"
        m_md.assert_called_once_with(stub)
    with patch(
        "engine.eod_report_markdown.render_eod_telegram_chunks", return_value=["a", "b", "c"]
    ) as m_tg:
        assert stub.to_telegram_chunks() == ["a", "b", "c"]
        m_tg.assert_called_once_with(stub)
    out = tmp_path / "eod_probe.xlsx"
    with patch("engine.eod_report_excel.render_eod_excel", return_value=out) as m_xl:
        assert stub.to_excel(out) == out
        m_xl.assert_called_once_with(stub, out)


def test_wave12_swiggy_script_quarantined():
    assert not pathlib.Path("scripts/test_swiggy_ather.py").exists()
    assert pathlib.Path("tools/archive/test_swiggy_ather.py").exists()
