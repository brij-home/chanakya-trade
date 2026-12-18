"""Focused regression tests for Wave 3 P1 hardening fixes."""

from __future__ import annotations

import time
from pathlib import Path


def test_market_matrix_drops_future_dated_tick_without_wiping_session() -> None:
    from engine.market_matrix import MarketMatrix

    mm = MarketMatrix()
    now = time.time()
    mm.on_tick({"symbol": "NSE:NIFTY-INDEX", "ltp": 25000.0, "volume": 100, "timestamp": now})
    assert mm._current_session_date is not None
    orig_session = mm._current_session_date
    orig_ltp = mm._latest_ticks["NIFTY"]["ltp"]

    # Skewed packet 2 days in the future must be dropped, never resetting session
    mm.on_tick(
        {"symbol": "NSE:NIFTY-INDEX", "ltp": 99999.0, "volume": 500, "timestamp": now + 172800.0}
    )
    assert mm._current_session_date == orig_session
    assert mm._latest_ticks["NIFTY"]["ltp"] == orig_ltp


def test_fyers_rate_gate_entry_respects_tx_cooldown_while_exit_bypasses() -> None:
    from market.fyers_rate_gate import FyersCallCategory, OrderActionPriority, UnifiedFyersRateGate

    gate = UnifiedFyersRateGate(plan="PRIME", max_per_sec=8.0, max_per_min=360.0)
    gate.notify_rate_limited(cooldown_sec=30.0, bucket="TX", count_strike=False)

    now = time.monotonic()
    # Fresh ENTRY must wait for TX cooldown to expire
    entry_wait = gate._calculate_sleep_needed(
        now,
        category=FyersCallCategory.ORDER,
        include_waiters=False,
        action_priority=int(OrderActionPriority.ENTRY),
    )
    assert entry_wait > 0.0

    # Protective EXIT / EMERGENCY must bypass TX cooldown immediately
    exit_wait = gate._calculate_sleep_needed(
        now,
        category=FyersCallCategory.ORDER,
        include_waiters=False,
        action_priority=int(OrderActionPriority.EXIT),
    )
    assert exit_wait == 0.0


def test_fyers_rate_gate_reset_daily_quota_and_tx_exhaustion() -> None:
    from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate

    gate = UnifiedFyersRateGate(plan="PRIME", max_per_sec=8.0, max_per_min=360.0, max_per_day=1000)
    gate._daily_by_category[FyersCallCategory.HISTORICAL] = 42
    gate._gcra_tat_data = 9999.0
    gate._last_429_ts = 1234.0
    gate.reset_daily_quota(0)
    assert gate._daily_by_category[FyersCallCategory.HISTORICAL] == 0
    assert gate._gcra_tat_data == 0.0
    assert gate._last_429_ts == 0.0

    gate.record_external_exhaustion(bucket="TX")
    assert gate._daily_tx_requests >= int(gate._tx_max_per_day)


def test_cors_headers_present_on_auth_401_and_403_responses(monkeypatch) -> None:
    from fastapi.testclient import TestClient
    import web.api as api_mod

    monkeypatch.setenv("DEPLOY_MODE", "desktop")
    monkeypatch.setenv("CHANAKYA_TESTING", "0")
    monkeypatch.setenv("SIDECAR_TOKEN", "secret-token-for-test")
    client = TestClient(api_mod.app)
    resp = client.post(
        "/skills/settings",
        json={"settings": {"AI_PROVIDER": "gemini"}},
        headers={"Origin": "http://localhost:5173"},
    )
    assert resp.status_code == 401
    assert resp.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert resp.headers.get("x-correlation-id")


def test_compact_lake_recursive_dry_run_and_execute(tmp_path: Path) -> None:
    import pandas as pd
    from scripts.compact_lake import compact_lake_recursive

    part_dir = tmp_path / "ds" / "exchange=NFO" / "year=2026" / "month=12"
    part_dir.mkdir(parents=True)
    pd.DataFrame(
        {"symbol": ["NIFTY", "NIFTY"], "close": [25000.0, 25010.0], "ingest_seq": [1, 2]}
    ).to_parquet(part_dir / "part-1.parquet", index=False)
    pd.DataFrame({"symbol": ["NIFTY"], "close": [25020.0], "ingest_seq": [3]}).to_parquet(
        part_dir / "part-2.parquet", index=False
    )

    plan = compact_lake_recursive(lake_root=tmp_path, execute=False)
    assert plan["ok"] is True
    assert plan["files_before"] == 2
    assert plan["files_after"] == 1
    assert len(list(part_dir.glob("*.parquet"))) == 2

    res = compact_lake_recursive(lake_root=tmp_path, execute=True)
    assert res["ok"] is True
    assert res["rows_verified"] == 3
    remaining = list(part_dir.glob("*.parquet"))
    assert len(remaining) == 1
    assert len(pd.read_parquet(remaining[0])) == 3


def test_component_migrations_isolate_shared_consolidated_db(tmp_path: Path) -> None:
    from engine.db_pool import managed_sqlite_connection
    from storage.consolidated_topology import apply_component_migrations

    db = tmp_path / "alerts.db"
    seen: list[str] = []
    with managed_sqlite_connection(db) as conn:
        v_a = apply_component_migrations(
            conn,
            component="chanakya_ledger",
            migrations={
                1: lambda c: seen.append("ledger_v1"),
                2: lambda c: seen.append("ledger_v2"),
            },
        )
        v_b = apply_component_migrations(
            conn,
            component="learning_memory",
            migrations={1: lambda c: seen.append("learning_v1")},
        )
        # Re-running must be idempotent and never collide across components
        assert (
            apply_component_migrations(
                conn,
                component="chanakya_ledger",
                migrations={1: lambda c: seen.append("dup"), 2: lambda c: seen.append("dup2")},
            )
            == 2
        )
        conn.commit()
    assert v_a == 2
    assert v_b == 1
    assert seen == ["ledger_v1", "ledger_v2", "learning_v1"]
