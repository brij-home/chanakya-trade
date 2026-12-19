"""
tests/test_wave10_ssot_zero_dunder_import.py
─────────────────────────────────────────────
Wave 10 regression guard:
1. Zero dynamic dunder-import calls across all core production packages.
2. engine.detection_context fails closed on malformed freshness timestamps.
3. research.accelerated_replay derives lot sizes from market.instruments SSOT (no stale 75/65).
4. data.fyers_expired_ingestor & engine.strategy_condition_monitor use config.constants.IST_ZONE.
5. ToolRegistry registers alpha/quant/market tool groups cleanly.
"""

from __future__ import annotations

import pathlib
import re


def test_wave10_zero_dunder_imports_in_core_packages():
    rx = re.compile(r"__import__\s*\(")
    core_dirs = (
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
    offenders: list[str] = []
    for d in core_dirs:
        root = pathlib.Path(d)
        if not root.exists():
            continue
        for f in root.rglob("*.py"):
            if "__pycache__" in f.parts:
                continue
            txt = f.read_text(encoding="utf-8", errors="ignore")
            for i, line in enumerate(txt.splitlines(), 1):
                if rx.search(line):
                    offenders.append(f"{f}:{i}: {line.strip()[:80]}")
    assert not offenders, "Found dynamic dunder-import calls:\n" + "\n".join(offenders)


def test_wave10_accelerated_replay_uses_canonical_lots_and_ist_zone():
    from market.instruments import STANDARD_LOT_SIZES
    import research.accelerated_replay as ar

    for sym in ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "BANKEX"):
        assert ar.DEFAULT_REPLAY_LOT_SIZES[sym] == STANDARD_LOT_SIZES[sym]

    src = pathlib.Path("research/accelerated_replay.py").read_text(encoding="utf-8")
    assert "get_fno_lot_size(und, expiry_date=exp_d)" in src
    assert 'ZoneInfo("Asia/Kolkata")' not in src

    ing_src = pathlib.Path("data/fyers_expired_ingestor.py").read_text(encoding="utf-8")
    assert 'ZoneInfo("Asia/Kolkata")' not in ing_src


def test_wave10_detection_context_freshness_fails_closed():
    import pandas as pd
    from unittest.mock import patch

    from engine.detection_context import build_detection_context

    bad_df = pd.DataFrame({"close": [100.0]}, index=["not-a-timestamp"])
    ctx = build_detection_context("NIFTY", ltp=25000.0, exchange="NSE", candles_5m=bad_df)
    with patch("market.calendar.is_market_open", return_value=True):
        assert ctx.is_intraday_feed_fresh is False


def test_wave10_agent_tool_groups_register_cleanly():
    from agent.tool_groups_alpha import register_alpha_tools
    from agent.tool_groups_market import register_market_tools
    from agent.tool_groups_quant import register_quant_tools
    from agent.tools import ToolRegistry

    reg = ToolRegistry()
    register_alpha_tools(reg)
    register_quant_tools(reg)
    register_market_tools(reg)
    names = set(reg._tools.keys())
    for expected in (
        "calculate_position_size",
        "analyze_market_structure",
        "audit_forensics",
        "get_sector_rotation_matrix",
        "get_macro_snapshot",
        "get_iv_rank",
    ):
        assert expected in names, f"Missing registered tool: {expected}"
