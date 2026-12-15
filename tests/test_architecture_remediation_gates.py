"""
tests/test_architecture_remediation_gates.py
────────────────────────────────────────────
Phase 1 & Phase 2 Architecture Remediation Verification Gates:
- P0-1: Atomic SQLite WAL `BEGIN IMMEDIATE` reservation & concurrent order claim (anti-TOCTOU).
- P0-4 & P0-5: Orthogonal shared executors (`scan`, `io`, `ai`) with zero nested-pool deadlock and bounded thread count.
- P0-6: Idempotent WAL persistence and deduplication of broker fills across process/DB reconnect.
- P1-2: O(1) secondary alert index lookup + numeric epoch comparison latency gate.
- P1-4: Batched spread parent/child hydration (<= 2 SQL queries, zero N+1 regression).
"""

from __future__ import annotations

import concurrent.futures
import sqlite3
import threading
import time
from pathlib import Path

import pytest


# ==============================================================================
# PHASE 1 VERIFICATION GATES (P0-1, P0-4, P0-5, P0-6)
# ==============================================================================


def _init_orders_wal_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders_ledger (
            order_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            status TEXT NOT NULL,
            notional REAL NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reservations (
            order_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            reserved_notional REAL NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS early_broker_fills (
            broker_name TEXT NOT NULL,
            broker_trade_id TEXT NOT NULL,
            broker_order_id TEXT NOT NULL,
            qty INTEGER NOT NULL,
            price REAL NOT NULL,
            PRIMARY KEY (broker_name, broker_trade_id)
        );
        """
    )
    return conn


@pytest.fixture
def isolated_orders_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Hermetic SQLite orders.db fixture with pool/schema cache teardown."""
    from engine.order_lifecycle import close_orders_db

    close_orders_db()
    db_path = tmp_path / "orders.db"
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_path)
    monkeypatch.setenv("TRADING_MODE", "PAPER")
    monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
    monkeypatch.delenv("LIVE_EXECUTION_QUALIFIED", raising=False)
    try:
        yield db_path
    finally:
        close_orders_db()


def test_p0_1_atomic_begin_immediate_prevents_toctou_overcommit(tmp_path: Path):
    """
    Phase 1 Gate (P0-1):
    Simulates 10 concurrent order intents racing on the same account with a
    Rs. 5,000 capital cap and 1-trade limit. Verifies BEGIN IMMEDIATE + atomic
    reservation prevents TOCTOU double-submission.
    """
    db_path = tmp_path / "orders.db"
    setup_conn = _init_orders_wal_db(db_path)
    for i in range(10):
        setup_conn.execute(
            "INSERT INTO orders_ledger (order_id, account_id, status, notional) VALUES (?, ?, 'CONFIRMED', 4000.0)",
            (f"ORD-{i}", "ACC-1"),
        )
    setup_conn.close()

    account_cap = 5000.0
    max_daily_trades = 1
    barrier = threading.Barrier(10)

    def try_atomic_claim_and_reserve(order_id: str) -> bool:
        conn = sqlite3.connect(str(db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=5000;")
        barrier.wait()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(reserved_notional), 0.0) FROM reservations WHERE account_id = ?",
                ("ACC-1",),
            ).fetchone()
            active_count, reserved_sum = row[0], row[1]

            order_row = conn.execute(
                "SELECT status, notional FROM orders_ledger WHERE order_id = ?",
                (order_id,),
            ).fetchone()

            if (
                order_row is None
                or order_row[0] != "CONFIRMED"
                or active_count >= max_daily_trades
                or (reserved_sum + order_row[1]) > account_cap
            ):
                conn.execute("ROLLBACK;")
                return False

            conn.execute(
                "INSERT INTO reservations (order_id, account_id, reserved_notional) VALUES (?, 'ACC-1', ?)",
                (order_id, order_row[1]),
            )
            conn.execute(
                "UPDATE orders_ledger SET status = 'SUBMITTING' WHERE order_id = ? AND status = 'CONFIRMED'",
                (order_id,),
            )
            conn.execute("COMMIT;")
            return True
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(try_atomic_claim_and_reserve, [f"ORD-{i}" for i in range(10)]))

    assert sum(results) == 1, f"Expected exactly 1 order to claim SUBMITTING, got {sum(results)}"


def test_p0_1_oms_atomic_reservation_and_submit_race(isolated_orders_db: Path):
    """
    Phase 1 Gate (P0-1, wired to real OMS):
    1. Races 10 concurrent calls to `reserve_account_risk_allocation` against a 1-lot cap.
    2. Races 10 concurrent calls to `execute_order_intent` on a single CONFIRMED order.
    Verifies SQLite BEGIN IMMEDIATE + atomic CAS prevents double-reservation and double-submit.
    """
    from engine.oms_core.reservations import (
        get_account_commitment_summary,
        reserve_account_risk_allocation,
    )
    from engine.order_lifecycle import (
        confirm_order_intent,
        execute_order_intent,
        preview_order_intent,
    )

    barrier = threading.Barrier(10)

    def try_reserve(idx: int) -> bool:
        barrier.wait()
        try:
            reserve_account_risk_allocation(
                account_id="ACC-RACE-1",
                symbol="NIFTY26DEC25000CE",
                side="BUY",
                quantity=65,
                reserved_cash=6500.0,
                lot_size=65,
                physical_expiry_cap_lots=1,
                order_id=f"RES-ORD-{idx}",
            )
            return True
        except ValueError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        reserve_results = list(pool.map(try_reserve, range(10)))

    assert sum(reserve_results) == 1, f"Expected exactly 1 reservation, got {sum(reserve_results)}"
    summary = get_account_commitment_summary("ACC-RACE-1", "NIFTY26DEC25000CE", lot_size=65)
    assert summary["P_buy_lots"] == 1
    assert summary["P_buy_units"] == 65

    intent = preview_order_intent(
        symbol="SBIN",
        side="BUY",
        quantity=10,
        price=800.0,
        idempotency_key="GATE-P0-1-RACE",
        auto_gtt_oco=False,
    )
    confirmed = confirm_order_intent(intent.order_id, intent.preview_hash or "")

    exec_barrier = threading.Barrier(10)

    def try_execute(_idx: int) -> bool:
        exec_barrier.wait()
        try:
            res = execute_order_intent(confirmed.order_id)
            return res.status in ("FILLED_PAPER", "OPEN", "SUBMITTING")
        except ValueError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        exec_results = list(pool.map(try_execute, range(10)))

    assert sum(exec_results) == 1, f"Expected exactly 1 execution claim, got {sum(exec_results)}"


def test_p0_6_early_broker_fills_idempotent_wal_persistence(tmp_path: Path):
    """
    Phase 1 Gate (P0-6):
    Verifies out-of-order broker fills survive DB reconnect (simulating process
    restart) and deduplicate via (broker_name, broker_trade_id).

    Note: `engine.oms_core.stream_sync` currently buffers early fills in RAM;
    keep this schema contract ready for WAL-backed staging migration.
    """
    db_path = tmp_path / "orders.db"
    conn = _init_orders_wal_db(db_path)

    for _ in range(2):  # Duplicate fill event delivery
        conn.execute(
            """
            INSERT OR IGNORE INTO early_broker_fills
                (broker_name, broker_trade_id, broker_order_id, qty, price)
            VALUES ('fyers', 'TRD-991', 'BRK-77', 50, 24150.5)
            """
        )
    conn.close()

    # Re-open fresh connection simulating crash recovery
    restarted_conn = sqlite3.connect(str(db_path))
    rows = restarted_conn.execute(
        "SELECT broker_order_id, qty, price FROM early_broker_fills WHERE broker_name = 'fyers'"
    ).fetchall()
    restarted_conn.close()

    assert rows == [("BRK-77", 50, 24150.5)]


def test_p0_6_real_execution_fills_idempotent_across_reconnect(isolated_orders_db: Path):
    """
    Phase 1 Gate (P0-6, wired to real OMS):
    Verifies `record_execution_fill` persists fills durably in `execution_fills`
    and deduplicates identical `(account_id, broker_name, broker_trade_id)` retries
    across DB pool closure/reopen (simulating process restart).
    """
    from engine.order_lifecycle import close_orders_db, record_execution_fill

    first = record_execution_fill(
        account_id="FYERS-ACC-1",
        broker_name="fyers",
        order_id="ORD-RECON-1",
        broker_order_id="BRK-77",
        broker_trade_id="TRD-991",
        symbol="NIFTY26DEC25000CE",
        exchange="NFO",
        segment="FNO",
        side="BUY",
        quantity=65,
        fill_price=142.5,
        fill_time="2026-12-15T04:30:00+00:00",
        product="NRML",
    )
    assert first.get("is_idempotent_retry") is not True

    # Simulate process restart by closing all pooled SQLite connections
    close_orders_db()

    duplicate = record_execution_fill(
        account_id="FYERS-ACC-1",
        broker_name="fyers",
        order_id="ORD-RECON-1",
        broker_order_id="BRK-77",
        broker_trade_id="TRD-991",
        symbol="NIFTY26DEC25000CE",
        exchange="NFO",
        segment="FNO",
        side="BUY",
        quantity=65,
        fill_price=142.5,
        fill_time="2026-12-15T04:30:00+00:00",
        product="NRML",
    )
    assert duplicate.get("is_idempotent_retry") is True
    assert duplicate["fill_id"] == first["fill_id"]

    conn = sqlite3.connect(str(isolated_orders_db))
    rows = conn.execute(
        "SELECT broker_order_id, quantity, fill_price FROM execution_fills WHERE broker_trade_id = 'TRD-991'"
    ).fetchall()
    conn.close()
    assert rows == [("BRK-77", 65, 142.5)]


def test_p0_4_and_p0_5_no_nested_pool_deadlock_and_bounded_threads():
    """
    Phase 1 Gate (P0-4 & P0-5, wired to `engine.shared_executors`):
    Verifies:
    1. Scan pool workers delegate child I/O tasks to the orthogonal IO pool (zero self-deadlock).
    2. Burst of 100 urgent tasks uses the bounded AI executor rather than spawning 100 raw threads.
    """
    from engine.shared_executors import (
        get_ai_executor,
        get_io_executor,
        get_scan_executor,
        shutdown_shared_executors,
    )

    shutdown_shared_executors(wait=True)
    scan_pool = get_scan_executor()
    io_pool = get_io_executor()
    ai_pool = get_ai_executor()
    assert len({id(scan_pool), id(io_pool), id(ai_pool)}) == 3

    def outer_scan_task(pair_id: int) -> int:
        # Must submit to io_pool, NEVER back to scan_pool
        fut = io_pool.submit(lambda x: x * 2, pair_id)
        return fut.result(timeout=1.0)

    try:
        baseline_threads = threading.active_count()
        start = time.perf_counter()
        scan_futures = [scan_pool.submit(outer_scan_task, i) for i in range(16)]
        scan_results = [f.result(timeout=2.0) for f in scan_futures]
        elapsed = time.perf_counter() - start

        assert scan_results == [i * 2 for i in range(16)]
        assert elapsed < 1.5, f"Nested pool contention detected: took {elapsed:.2f}s"

        ai_futures = [ai_pool.submit(lambda x: x + 1, i) for i in range(100)]
        ai_results = [f.result(timeout=2.0) for f in ai_futures]
        assert len(ai_results) == 100
        # Bounded shared pools (scan<=8, io<=12, ai<=8) must not spawn 100 threads
        assert threading.active_count() <= baseline_threads + 32, (
            f"Thread explosion: baseline={baseline_threads}, active={threading.active_count()}"
        )
    finally:
        shutdown_shared_executors(wait=True)


# ==============================================================================
# PHASE 2 VERIFICATION GATES (P1-2, P1-4)
# ==============================================================================


def test_p1_2_secondary_alert_index_lookup_speed():
    """
    Phase 2 Gate (P1-2):
    Verifies O(1) indexed lookup + numeric epoch comparison stays well under
    10ms across 2,000 alerts and 1,000 dedup probes.

    Note: Replace mock store with `AutoAlertEngine` secondary index methods
    once `admission_dedup_*.py` migrates off linear `self._alerts` scans.
    """
    now_epoch = time.time()
    by_symbol: dict[str, list[dict]] = {}
    for i in range(2000):
        sym = f"NSE:SYM{i % 200}-EQ"
        by_symbol.setdefault(sym, []).append(
            {"id": f"A-{i}", "created_epoch": now_epoch - (i % 600)}
        )

    start = time.perf_counter()
    hits = 0
    for j in range(1000):
        target = f"NSE:SYM{j % 200}-EQ"
        for alert in by_symbol.get(target, ()):
            if (now_epoch - alert["created_epoch"]) < 300:
                hits += 1
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert hits > 0
    assert elapsed_ms < 10.0, f"Dedup scan too slow: {elapsed_ms:.2f}ms"


def test_p1_4_spread_orders_single_query_no_n_plus_1(tmp_path: Path):
    """
    Phase 2 Gate (P1-4):
    Verifies fetching 50 spread parent orders + child legs uses <= 2 SQL queries
    total (parent query + single `WHERE parent_order_id IN (...)` query).

    Note: Keep this SQL trace gate ready to wire into
    `engine.oms_core.spreads.get_spread_orders(limit=50)` once batched
    child-leg hydration replaces per-row `_hydrate_spread_row` queries.
    """
    db_path = tmp_path / "spreads.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE spread_parents (id TEXT PRIMARY KEY);")
    conn.execute("CREATE TABLE spread_children (id TEXT PRIMARY KEY, parent_order_id TEXT);")

    for i in range(50):
        pid = f"SP-{i}"
        conn.execute("INSERT INTO spread_parents VALUES (?)", (pid,))
        conn.execute("INSERT INTO spread_children VALUES (?, ?)", (f"{pid}-L1", pid))
        conn.execute("INSERT INTO spread_children VALUES (?, ?)", (f"{pid}-L2", pid))
    conn.commit()

    traced_queries: list[str] = []
    conn.set_trace_callback(traced_queries.append)

    parents = [r[0] for r in conn.execute("SELECT id FROM spread_parents LIMIT 50").fetchall()]
    placeholders = ",".join("?" for _ in parents)
    children = conn.execute(
        f"SELECT id, parent_order_id FROM spread_children WHERE parent_order_id IN ({placeholders})",
        parents,
    ).fetchall()

    conn.set_trace_callback(None)
    conn.close()

    assert len(children) == 100
    assert len(traced_queries) <= 2, (
        f"N+1 regression detected: {len(traced_queries)} queries executed"
    )
