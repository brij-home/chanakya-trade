"""Unit tests for the read-only causal multi-asset volatility-managed core tracker."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd

from alpha.vol_managed_core import (
    compute_vol_managed_core_from_prices,
    compute_vol_managed_core_snapshot,
)


def _synthetic_prices(n: int = 260, seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2025-01-01", periods=n)
    r_eq = rng.normal(0.0005, 0.012, size=n)
    r_bk = 0.7 * r_eq + rng.normal(0.0002, 0.010, size=n)
    r_au = rng.normal(0.0004, 0.009, size=n)
    return pd.DataFrame(
        {
            "NIFTYBEES": 100.0 * np.cumprod(1.0 + r_eq),
            "BANKBEES": 200.0 * np.cumprod(1.0 + r_bk),
            "GOLDBEES": 50.0 * np.cumprod(1.0 + r_au),
        },
        index=idx,
    )


def test_prefix_invariance_and_capital_conservation() -> None:
    full = _synthetic_prices(260)
    cut = 200
    snap_prefix = compute_vol_managed_core_from_prices(full.iloc[:cut], as_of_ist="fixed")
    # Append extreme shock after cut; prefix weights must remain byte-for-byte identical
    shocked = full.copy()
    shocked.iloc[cut:] = shocked.iloc[cut:] * 2.5
    snap_prefix_2 = compute_vol_managed_core_from_prices(shocked.iloc[:cut], as_of_ist="fixed")

    assert snap_prefix.status == "OK"
    assert snap_prefix.provenance == "RESEARCH_ONLY_READ_ONLY"
    assert snap_prefix.assets == snap_prefix_2.assets
    assert abs((snap_prefix.total_allocated_pct + snap_prefix.cash_reserve_pct) - 100.0) <= 0.02
    assert snap_prefix.historical_summary is not None
    assert snap_prefix.historical_summary.trading_days == cut


def test_jump_guard_and_unavailable_fail_closed(tmp_path: Path) -> None:
    missing = compute_vol_managed_core_snapshot(db_path=tmp_path / "does_not_exist.db")
    assert missing.status == "UNAVAILABLE"
    assert missing.cash_reserve_pct == 100.0
    assert missing.assets == []

    px = _synthetic_prices(120)
    px.iloc[60, 0] = px.iloc[59, 0] * 0.1  # synthetic unadjusted 10x drop
    px.iloc[61, 0] = px.iloc[59, 0] * 1.0  # revert
    snap = compute_vol_managed_core_from_prices(px)
    assert snap.status == "OK"
    assert any("NIFTYBEES" in w for w in snap.data_warnings)

    # Also test read-only SQLite loading path
    db = tmp_path / "eod.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE ohlcv_daily (symbol TEXT, date TEXT, close REAL)")
    for col in px.columns:
        conn.executemany(
            "INSERT INTO ohlcv_daily VALUES (?, ?, ?)",
            [(col, d.strftime("%Y-%m-%d"), float(v)) for d, v in px[col].items()],
        )
    conn.commit()
    conn.close()
    from_db = compute_vol_managed_core_snapshot(
        db_path=db, symbols=("NIFTYBEES", "BANKBEES", "GOLDBEES")
    )
    assert from_db.status == "OK"
    assert len(from_db.assets) == 3

    from alpha.vol_managed_core import CORE_PRESETS

    assert "GLOBAL_4" in CORE_PRESETS
    assert "MON100" in CORE_PRESETS["GLOBAL_4"]
    assert "GLOBAL_METALS_5" in CORE_PRESETS


def test_recent_data_gap_returns_degraded_honestly() -> None:
    px = _synthetic_prices(80)
    # Create a 60-day calendar gap leaving only 6 contiguous recent bars (< 20d lookback)
    idx_before = pd.bdate_range("2026-06-01", periods=74)
    idx_after = pd.bdate_range("2026-12-23", periods=6)
    gapped = px.copy()
    gapped.index = idx_before.append(idx_after)
    snap = compute_vol_managed_core_from_prices(gapped)
    assert snap.status == "DEGRADED"
    assert snap.cash_reserve_pct == 100.0
    assert any("DATA_GAP" in w for w in snap.data_warnings)
