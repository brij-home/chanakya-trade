"""
tests/test_wave13_scripts_ssot_and_alert_split.py
─────────────────────────────────────────────────
Wave 13 verification:
1. All 13 active scripts delegate UTF-8 setup to config.encoding.fix_windows_console()
   and IST timezone to config.constants.IST_ZONE (zero duplicate reconfigure/ZoneInfo).
2. engine.alert_trailing_helpers and engine.alert_decay_evaluator are extracted cleanly,
   re-exported identically on engine.alert_evaluator, and safe under cold import order.
3. evaluate_alert_progress alias remains wired to evaluate_alert_targets_and_trailing.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys


ACTIVE_SCRIPTS = (
    "scripts/backfill_expired_option_tape.py",
    "scripts/calibrate_fyers_historical_models.py",
    "scripts/calibrate_gg4_oos.py",
    "scripts/cleanup.py",
    "scripts/fix_mojibake.py",
    "scripts/print_failures.py",
    "scripts/remediate_corrupted_alerts.py",
    "scripts/service.py",
    "scripts/shift_left_check.py",
    "scripts/validate_all.py",
    "scripts/validate_daily.py",
    "scripts/validate_fyers.py",
    "scripts/verify_live_telemetry_flow.py",
)


def test_wave13_scripts_use_encoding_and_tz_ssot():
    rx = re.compile(
        r"timedelta\s*\(\s*hours\s*=\s*5\s*,\s*minutes\s*=\s*30\s*\)|"
        r'ZoneInfo\s*\(\s*["\']Asia/Kolkata["\']\s*\)|'
        r"\.reconfigure\s*\(\s*encoding"
    )
    offenders: list[str] = []
    for rel in ACTIVE_SCRIPTS:
        txt = pathlib.Path(rel).read_text(encoding="utf-8", errors="ignore")
        for i, line in enumerate(txt.splitlines(), 1):
            if rx.search(line):
                offenders.append(f"{rel}:{i}: {line.strip()}")
    assert not offenders, "Duplicate encoding/TZ logic left in scripts/:\n" + "\n".join(offenders)


def test_wave13_alert_evaluator_reexports_and_cold_imports():
    import engine.alert_decay_evaluator as ad
    import engine.alert_evaluator as ae
    import engine.alert_trailing_helpers as ath

    assert ae._resolve_cost_aware_breakeven_stop is ath._resolve_cost_aware_breakeven_stop
    assert ae.calculate_strike_roll_recommendation is ath.calculate_strike_roll_recommendation
    assert ae.resolve_iceberg_trailing_anchor is ath.resolve_iceberg_trailing_anchor
    assert ae._resolve_live_exchange_hl is ath._resolve_live_exchange_hl
    assert ae.InFlightWarningEvaluation is ad.InFlightWarningEvaluation
    assert ae.evaluate_alert_in_flight_decay is ad.evaluate_alert_in_flight_decay
    assert ae.evaluate_alert_progress is ae.evaluate_alert_targets_and_trailing

    for mod in ("engine.alert_trailing_helpers", "engine.alert_decay_evaluator"):
        res = subprocess.run(
            [sys.executable, "-c", f"import {mod}; import engine.alert_evaluator"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert res.returncode == 0, f"Cold import failed for {mod}: {res.stderr}"
