"""
tests/test_wave11_zero_naive_clocks_and_archive.py
──────────────────────────────────────────────────
Wave 11 regression guard:
1. Zero timezone-naive current-clock calls across all 12 core production packages
   (disabled broker adapters excluded).
2. All 13 zero-reference Sep/Oct one-off scripts are quarantined under tools/archive/
   and no longer clutter scripts/.
"""

from __future__ import annotations

import pathlib
import re

DISABLED_BROKERS = {
    "shoonya.py",
    "zerodha.py",
    "angelone.py",
    "upstox.py",
    "dhan.py",
    "groww.py",
    "stoxkart.py",
    "kotak.py",
    "mstock.py",
}

CORE_DIRS = (
    "agent",
    "analysis",
    "app",
    "bot",
    "brokers",
    "config",
    "data",
    "engine",
    "market",
    "research",
    "storage",
    "web",
)

ARCHIVED_SCRIPTS = (
    "cross_reference_alerts.py",
    "diagnose_missed_movers.py",
    "inspect_today_alerts.py",
    "inspect_today_alerts_fixed.py",
    "market_moves_today.py",
    "remediate_crypto_alerts.py",
    "remediate_horizon_and_offmarket_alerts.py",
    "remediate_live_alert_market_status.py",
    "remediate_no_chase_boundaries.py",
    "remediate_session_20261027.py",
    "scripts_remediate_today_alerts.py",
    "remediate_today_completed_alerts.py",
    "remediate_today_scale_contamination.py",
)


def test_wave11_zero_naive_clocks_across_core():
    rx = re.compile(r"datetime\.now\s*\(\s*\)")
    offenders: list[str] = []
    for d in CORE_DIRS:
        root = pathlib.Path(d)
        if not root.exists():
            continue
        for f in root.rglob("*.py"):
            if "__pycache__" in f.parts or f.name in DISABLED_BROKERS:
                continue
            for i, line in enumerate(
                f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
            ):
                if rx.search(line):
                    offenders.append(f"{f}:{i}: {line.strip()[:90]}")
    assert not offenders, "Timezone-naive clock calls found:\n" + "\n".join(offenders)


def test_wave11_obsolete_scripts_quarantined():
    for name in ARCHIVED_SCRIPTS:
        orig_name = (
            "remediate_today_alerts.py" if name == "scripts_remediate_today_alerts.py" else name
        )
        assert not (pathlib.Path("scripts") / orig_name).exists(), f"Still in scripts/: {orig_name}"
        assert (pathlib.Path("tools/archive") / name).exists(), (
            f"Missing from tools/archive/: {name}"
        )
