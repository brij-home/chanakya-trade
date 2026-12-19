"""
tests/test_wave10b_telegram_split.py
────────────────────────────────────
Wave 10b verification:
1. All 3 extracted Telegram command modules are < 800L.
2. Importing any command module FIRST (cold process order) succeeds with zero circular import.
3. All extracted commands are re-exported identically on bot.telegram_bot.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys


def test_wave10b_command_modules_under_800_lines():
    for rel in (
        "bot/commands_analysis.py",
        "bot/commands_alerts.py",
        "bot/commands_scanners.py",
    ):
        n = len(pathlib.Path(rel).read_text(encoding="utf-8").splitlines())
        assert n < 800, f"{rel} exceeded 800 lines: {n}"


def test_wave10b_reexports_match_identically():
    import bot.commands_alerts as cal
    import bot.commands_analysis as ca
    import bot.commands_scanners as cs
    import bot.telegram_bot as tb

    assert tb.cmd_analyze is ca.cmd_analyze
    assert tb.cmd_deepanalyze is ca.cmd_deepanalyze
    assert tb.cmd_eod is ca.cmd_eod
    assert tb.cmd_alert is cal.cmd_alert
    assert tb.cmd_alerts is cal.cmd_alerts
    assert tb.cmd_filter is cal.cmd_filter
    assert tb.cmd_desk is cal.cmd_desk
    assert tb.cmd_readiness is cal.cmd_readiness
    assert tb.cmd_unknown is cal.cmd_unknown
    assert tb.cmd_conviction is cs.cmd_conviction
    assert tb.cmd_scan is cs.cmd_scan
    assert tb.cmd_dryup is cs.cmd_dryup
    assert tb.cmd_quantradar is cs.cmd_quantradar


def test_wave10b_cold_import_order_no_circular_error():
    for mod in ("bot.commands_analysis", "bot.commands_alerts", "bot.commands_scanners"):
        res = subprocess.run(
            [sys.executable, "-c", f"import {mod}; import bot.telegram_bot"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert res.returncode == 0, f"Cold import failed for {mod}: {res.stderr}"
