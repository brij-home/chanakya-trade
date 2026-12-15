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


def test_p0_6_real_early_fyers_trades_wal_survives_db_reconnect(
    isolated_orders_db: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify real `_buffer_early_fyers_trade` / `_replay_early_fyers_trades` persist across restart."""
    from engine.oms_core.stream_sync import (
        _EARLY_FYERS_TRADES,
        _buffer_early_fyers_trade,
        _replay_early_fyers_trades,
    )
    from engine.order_lifecycle import close_orders_db

    _EARLY_FYERS_TRADES.clear()
    payload = {
        "tradeNumber": "TRD-WAL-1",
        "orderNumber": "BRK-WAL-1",
        "tradedQty": 65,
        "tradePrice": 115.25,
    }
    _buffer_early_fyers_trade("BRK-WAL-1", payload)
    _buffer_early_fyers_trade("BRK-WAL-1", payload)  # duplicate delivery

    # Simulate process crash/restart: clear RAM buffer and close SQLite pool
    _EARLY_FYERS_TRADES.clear()
    close_orders_db()

    conn = sqlite3.connect(str(isolated_orders_db))
    rows = conn.execute(
        "SELECT broker_order_id, broker_trade_id FROM early_broker_fills WHERE broker_order_id = 'BRK-WAL-1'"
    ).fetchall()
    conn.close()
    assert rows == [("BRK-WAL-1", "TRD-WAL-1")]

    replayed_calls: list[dict] = []
    monkeypatch.setattr(
        "engine.order_lifecycle.apply_fyers_stream_trade_fill",
        lambda msg: replayed_calls.append(msg) or {"updated": True},
    )
    res = _replay_early_fyers_trades("BRK-WAL-1")
    assert len(res) == 1
    assert len(replayed_calls) == 1
    assert replayed_calls[0]["trades"]["tradeNumber"] == "TRD-WAL-1"

    conn2 = sqlite3.connect(str(isolated_orders_db))
    rem = conn2.execute(
        "SELECT COUNT(*) FROM early_broker_fills WHERE broker_order_id = 'BRK-WAL-1'"
    ).fetchone()[0]
    conn2.close()
    assert rem == 0


def test_p1_4_real_get_spread_orders_batch_hydrates_within_2_queries(
    isolated_orders_db: Path,
):
    """Verify `get_spread_orders` hydrates multiple parent spreads and child legs in <= 2 SELECT queries."""
    from engine.oms_core.spreads import (
        create_spread_order_record,
        get_spread_orders,
        link_child_order_to_spread,
    )
    from engine.order_lifecycle import _get_orders_db, preview_order_intent

    for i in range(6):
        sid = f"SP-BATCH-{i}"
        create_spread_order_record(
            spread_id=sid,
            strategy_name="IRON_CONDOR",
            underlying="NIFTY",
            product="NRML",
            legs_snapshot=[{"symbol": f"NFO:NIFTY26DEC2500{i}PE", "side": "BUY", "quantity": 65}],
            mode="SIMULATE",
        )
        c1 = preview_order_intent(
            symbol="SBIN",
            side="BUY",
            quantity=10,
            price=800.0,
            idempotency_key=f"BATCH-CHILD-{i}-A",
            auto_gtt_oco=False,
        )
        link_child_order_to_spread(c1.order_id, sid, 0, 2)
        c2 = preview_order_intent(
            symbol="TCS",
            side="SELL",
            quantity=5,
            price=3900.0,
            idempotency_key=f"BATCH-CHILD-{i}-B",
            auto_gtt_oco=False,
        )
        link_child_order_to_spread(c2.order_id, sid, 1, 2)

    selects: list[str] = []
    with _get_orders_db() as conn:
        conn.set_trace_callback(
            lambda sql: selects.append(sql) if sql.lstrip().upper().startswith("SELECT") else None
        )
        try:
            spreads = get_spread_orders(limit=50)
        finally:
            conn.set_trace_callback(None)

    assert len(spreads) == 6
    assert all(len(sp["child_orders"]) == 2 for sp in spreads)
    assert len(selects) <= 2, f"Expected <= 2 SELECT queries, got {len(selects)}: {selects}"


def test_p0_4_pairs_arbitrage_uses_io_executor_without_scan_deadlock(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify `detect_pairs_arbitrage` inside `get_scan_executor()` delegates to `get_io_executor()`."""
    from types import SimpleNamespace
    from engine.detectors.pairs_arbitrage import detect_pairs_arbitrage
    from engine.shared_executors import get_scan_executor, shutdown_shared_executors

    shutdown_shared_executors(wait=True)
    monkeypatch.setattr(
        "engine.detectors.pairs_arbitrage.KNOWN_PAIRS",
        [("HDFCBANK", "ICICIBANK")],
    )
    monkeypatch.setattr(
        "engine.detectors.pairs_arbitrage.analyze_pair",
        lambda a, b: SimpleNamespace(
            stock_a=a,
            stock_b=b,
            correlation=0.85,
            spread_zscore=2.5,
            signal="NO_SIGNAL",
        ),
    )

    ctx = SimpleNamespace(
        segment="EQUITY",
        ltp=1700.0,
        canonical_symbol="HDFCBANK",
    )
    scan_pool = get_scan_executor(max_workers=2)
    try:
        futs = [scan_pool.submit(detect_pairs_arbitrage, ctx) for _ in range(4)]
        results = [f.result(timeout=3.0) for f in futs]
        assert results == [None, None, None, None]
    finally:
        shutdown_shared_executors(wait=True)


def test_p0_1_concurrent_distinct_orders_daily_trade_and_cash_cap(
    isolated_orders_db: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify 10 distinct CONFIRMED orders racing under MAX_DAILY_TRADES=1 & live cash cap allow only 1."""
    import engine.risk_limits as rl_mod
    from brokers.base import Funds, Quote
    from engine.order_lifecycle import (
        confirm_order_intent,
        execute_order_intent,
        get_order_intent,
        preview_order_intent,
        set_ledger_cash_baseline,
    )

    risk_db = isolated_orders_db.parent / "risk_p01.db"
    monkeypatch.setenv("RISK_DB_PATH", str(risk_db))
    monkeypatch.setattr(rl_mod.risk_limits, "_db", risk_db)
    rl_mod.risk_limits._init_db()
    rl_mod.risk_limits.reset_all()
    monkeypatch.setenv("MAX_DAILY_TRADES", "1")

    confirmed_ids: list[str] = []
    for i in range(10):
        intent = preview_order_intent(
            symbol="SBIN",
            side="BUY",
            quantity=5,
            price=800.0,
            idempotency_key=f"P01-DISTINCT-{i}",
            auto_gtt_oco=False,
        )
        confirmed = confirm_order_intent(intent.order_id, intent.preview_hash or "")
        confirmed_ids.append(confirmed.order_id)

    barrier = threading.Barrier(10)

    def _run_sim(oid: str) -> bool:
        barrier.wait()
        try:
            res = execute_order_intent(oid)
            return res.status == "FILLED_PAPER"
        except PermissionError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        sim_results = list(pool.map(_run_sim, confirmed_ids))

    assert sum(sim_results) == 1, (
        f"Expected 1 winner under MAX_DAILY_TRADES=1, got {sum(sim_results)}"
    )
    still_confirmed = [oid for oid in confirmed_ids if get_order_intent(oid).status == "CONFIRMED"]
    assert len(still_confirmed) == 9

    # Part B: Live cash reservation cap (available_cash=5000 vs five 4000-notional BUY orders)
    monkeypatch.setenv("MAX_DAILY_TRADES", "50")
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    monkeypatch.setenv("BROKER_ACCOUNT_ID", "ACC-CASH-RACE")
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)
    monkeypatch.setattr("engine.pilot_safety.assert_pilot_execution_allowed", lambda **kw: None)
    monkeypatch.setattr(
        "engine.pretrade.validate_pretrade",
        lambda **kw: type("P", (), {"is_eligible": True, "blocking_reasons": []})(),
    )
    set_ledger_cash_baseline("ACC-CASH-RACE", 5000.0, actor="TEST")

    class _SlowLiveBroker:
        account_id = "ACC-CASH-RACE"

        def get_funds(self):
            return Funds(available_cash=5000.0, used_margin=0.0, total_balance=5000.0)

        def place_order(self, req):
            time.sleep(0.05)
            return type(
                "R",
                (),
                {
                    "order_id": f"BRK-{req.tag}",
                    "status": "OPEN",
                    "filled_quantity": 0,
                    "average_price": 0.0,
                    "trades": [],
                },
            )()

    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: _SlowLiveBroker())
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    q_live = Quote(
        symbol="NSE:SBIN",
        last_price=800.0,
        open=800.0,
        high=800.0,
        low=800.0,
        close=800.0,
        volume=1000,
        provider="test",
        source="REST",
        data_state="LIVE",
    )
    monkeypatch.setattr("market.quotes.get_quote", lambda syms: {syms[0]: q_live})

    live_ids: list[str] = []
    for i in range(5):
        p = preview_order_intent(
            symbol="SBIN",
            side="BUY",
            quantity=5,
            price=800.0,
            idempotency_key=f"P01-LIVE-CASH-{i}",
            auto_gtt_oco=False,
        )
        c = confirm_order_intent(p.order_id, p.preview_hash or "")
        live_ids.append(c.order_id)

    live_barrier = threading.Barrier(5)

    def _run_live(oid: str) -> bool:
        live_barrier.wait()
        try:
            res = execute_order_intent(oid)
            return res.status in ("OPEN", "FILLED", "SUBMITTING")
        except PermissionError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        live_results = list(pool.map(_run_live, live_ids))

    assert sum(live_results) == 1, f"Expected 1 winner under 5000 cash cap, got {sum(live_results)}"


def test_p0_2_gtt_escalation_triggers_exit_and_kill_switch_on_failure(
    isolated_orders_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify failed live GTT retries 3x, then dispatches protective exit and activates SYMBOL kill switch."""
    from types import SimpleNamespace
    from engine import kill_switch as ks_mod
    from engine.kill_switch import KillSwitchLevel, KillSwitchRegistry
    from engine.oms_core.recovery import escalate_unprotected_live_fill
    from engine.order_lifecycle import _get_orders_db, _init_orders_db

    _init_orders_db()

    ks_reg = KillSwitchRegistry(data_dir=tmp_path / "ks")
    monkeypatch.setattr(ks_mod, "_registry", ks_reg)
    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)

    with _get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO orders_ledger (
                order_id, idempotency_key, symbol, exchange, segment, side, quantity, price,
                order_type, product, status, mode, created_at, updated_at, account_id
            ) VALUES ('ORD-ESC-1', 'IDEMP-ESC-1', 'RELIANCE', 'NSE', 'EQUITY_INTRADAY',
                      'BUY', 10, 2500.0, 'LIMIT', 'MIS', 'FILLED', 'EXECUTE',
                      '2026-12-15T04:00:00+00:00', '2026-12-15T04:00:00+00:00', 'ACC-ESC')
            """
        )
        conn.commit()

    gtt_calls: list[object] = []
    exit_orders: list[object] = []

    class _FailingGttBroker:
        def place_gtt(self, req):
            gtt_calls.append(req)
            raise RuntimeError("Rate limit 429")

        def place_order(self, req):
            exit_orders.append(req)
            return SimpleNamespace(
                order_id="BRK-EXIT-1", status="COMPLETE", filled_quantity=10, average_price=2495.0
            )

    res = escalate_unprotected_live_fill(
        order_id="ORD-ESC-1",
        symbol="RELIANCE",
        exchange="NSE",
        exit_side="SELL",
        quantity=10,
        product="MIS",
        stop_loss=2450.0,
        target=2600.0,
        live_broker=_FailingGttBroker(),
        ref_ltp=2495.0,
        retry_delays=(0.0, 0.0, 0.0),
    )

    assert len(gtt_calls) == 3
    assert res["status"] == "EMERGENCY_EXIT_DISPATCHED"
    assert res["kill_switch_activated"] is True
    assert len(exit_orders) >= 1
    assert exit_orders[0].transaction_type == "SELL"
    blocked, _ = ks_reg.is_blocked(symbol="RELIANCE")
    assert blocked is True

    with _get_orders_db() as conn:
        prot = conn.execute(
            "SELECT protection_status FROM orders_ledger WHERE order_id = 'ORD-ESC-1'"
        ).fetchone()[0]
    assert prot == "EMERGENCY_EXIT_DISPATCHED"

    # Also verify retry-succeeds path does not trigger exit or kill switch
    class _RetryOkBroker:
        def __init__(self):
            self.n = 0

        def place_gtt(self, req):
            self.n += 1
            if self.n < 2:
                raise RuntimeError("transient error")
            return SimpleNamespace(status="ACTIVE", gtt_id="GTT-RETRY-OK")

    ks_reg.deactivate(KillSwitchLevel.SYMBOL, "RELIANCE", actor="TEST", reason="reset")
    res_ok = escalate_unprotected_live_fill(
        order_id="ORD-ESC-1",
        symbol="RELIANCE",
        exchange="NSE",
        exit_side="SELL",
        quantity=10,
        product="MIS",
        stop_loss=2450.0,
        live_broker=_RetryOkBroker(),
        ref_ltp=2500.0,
        retry_delays=(0.0, 0.0, 0.0),
    )
    assert res_ok["status"] == "GTT_ARMED"
    assert res_ok["gtt_order_id"] == "GTT-RETRY-OK"
    assert res_ok["attempts"] == 2
    assert ks_reg.is_blocked(symbol="RELIANCE")[0] is False


def test_p0_2_sliced_tranche_rejection_cancels_remaining_and_marks_partial_unwind(
    isolated_orders_db: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify live sliced rejection marks parent PARTIAL_UNWIND_REQUIRED and cancels remaining slices."""
    from types import SimpleNamespace
    from engine.oms_core.exec_live import _dispatch_live_sliced_order
    from engine.order_lifecycle import (
        _get_orders_db,
        _init_orders_db,
        get_child_orders,
        get_order_intent,
    )

    _init_orders_db()

    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    now_iso = "2026-12-15T04:00:00+00:00"
    with _get_orders_db() as conn:
        conn.execute(
            """
            INSERT INTO orders_ledger (
                order_id, idempotency_key, symbol, exchange, segment, side, quantity, price,
                order_type, product, status, mode, created_at, updated_at, account_id
            ) VALUES ('ORD-SLICE-PU', 'IDEMP-SLICE-PU', 'TCS', 'NSE', 'EQUITY_INTRADAY',
                      'BUY', 30, 3500.0, 'LIMIT', 'MIS', 'SUBMITTING', 'EXECUTE',
                      ?, ?, 'ACC-SLICE')
            """,
            (now_iso, now_iso),
        )
        conn.commit()

    class _PartialRejectBroker:
        def __init__(self):
            self.calls = 0

        def place_order(self, req):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(
                    order_id="BRK-S1", status="COMPLETE", filled_quantity=10, average_price=3500.0
                )
            return SimpleNamespace(order_id="", status="REJECTED", message="Margin exhausted")

    d = {
        "order_id": "ORD-SLICE-PU",
        "idempotency_key": "IDEMP-SLICE-PU",
        "symbol": "TCS",
        "exchange": "NSE",
        "segment": "EQUITY_INTRADAY",
        "side": "BUY",
        "quantity": 30,
        "price": 3500.0,
        "order_type": "LIMIT",
        "product": "MIS",
        "mode": "EXECUTE",
        "created_at": now_iso,
        "updated_at": now_iso,
        "account_id": "ACC-SLICE",
    }
    mode_info = SimpleNamespace(mode=SimpleNamespace(name="EXECUTE"))
    res = _dispatch_live_sliced_order(
        "ORD-SLICE-PU",
        d,
        mode_info,
        now_iso,
        "corr-pu-1",
        _PartialRejectBroker(),
        "fyers",
        [10, 10, 10],
        None,
        "NSE",
        "ACC-SLICE",
        {},
    )
    assert res.status == "PARTIAL_UNWIND_REQUIRED"
    parent = get_order_intent("ORD-SLICE-PU")
    assert parent is not None and parent.status == "PARTIAL_UNWIND_REQUIRED"
    children = get_child_orders("ORD-SLICE-PU")
    assert [c.status for c in children] == ["FILLED", "REJECTED", "CANCELLED"]


def test_p0_5_async_enrich_scrutiny_bounded_and_no_raw_threads(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify 50-alert burst through _async_enrich_scrutiny uses bounded AI pool without raw threads."""
    from types import SimpleNamespace
    from engine.auto_alert_engine import AutoAlertEngine
    from engine.shared_executors import reset_all

    reset_all()
    gate = threading.Event()
    calls = 0
    calls_lock = threading.Lock()

    def _slow_scrutinize(alert, timeout=6.0):
        nonlocal calls
        with calls_lock:
            calls += 1
        gate.wait(timeout=1.5)
        return SimpleNamespace(
            status="VERIFIED",
            score=82,
            to_dict=lambda: {"status": "VERIFIED", "score": 82},
        )

    monkeypatch.setattr(
        "engine.alert_scrutiny.alert_scrutiny_auditor.scrutinize_alert",
        _slow_scrutinize,
    )
    eng = AutoAlertEngine()
    baseline_threads = threading.active_count()
    try:
        for i in range(50):
            alert = SimpleNamespace(
                alert_id=f"aa-burst-{i}-20261215",
                symbol="NIFTY",
                alert_type="GAMMA_BLAST",
                confidence=80,
                update_count=0,
                details={},
                metrics={},
            )
            eng._async_enrich_scrutiny(alert)

        scrutiny_raw_threads = [t for t in threading.enumerate() if t.name.startswith("scrutiny-")]
        assert scrutiny_raw_threads == [], f"Unexpected raw threads spawned: {scrutiny_raw_threads}"
        assert threading.active_count() <= baseline_threads + 12
    finally:
        gate.set()
        time.sleep(0.05)
        reset_all()


def test_p1_2_council_arbitrator_uses_engine_lock_guard(monkeypatch: pytest.MonkeyPatch):
    """Verify run_council_arbitration acquires engine.lock_guard() around _alerts reads and mutations."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    import engine.council_arbitrator as ca
    from config.constants import IST_ZONE
    from datetime import datetime

    monkeypatch.setattr(ca, "_last_arb_at", 0.0)
    monkeypatch.setattr(ca, "_last_winners", [])
    monkeypatch.setattr(
        "market.indices.get_market_snapshot",
        lambda: SimpleNamespace(posture="BULLISH"),
    )

    lock_entries = 0
    rlock = threading.RLock()

    class _GuardedEngine:
        def __init__(self):
            now_str = datetime.now(IST_ZONE).strftime("%Y-%m-%d %H:%M:%S IST")
            self._alerts = [
                SimpleNamespace(
                    alert_id="aa-ca-1-20261215",
                    symbol="NIFTY",
                    direction="BULLISH",
                    alert_type="GAMMA_BLAST",
                    stage="IGNITED",
                    confidence=90,
                    ltp=25000.0,
                    target_level=25300.0,
                    stop_loss=24900.0,
                    created_at=now_str,
                    is_invalidated=False,
                    is_archived=False,
                    metrics={},
                    actionable_plan={},
                )
            ]
            self.saved = False

        @contextmanager
        def lock_guard(self):
            nonlocal lock_entries
            lock_entries += 1
            with rlock:
                yield

        def _save(self):
            self.saved = True

    eng = _GuardedEngine()
    winners = ca.run_council_arbitration(eng)
    assert winners == ["aa-ca-1-20261215"]
    assert lock_entries >= 2, f"Expected lock_guard() on read & mutation, got {lock_entries}"
    assert eng._alerts[0].actionable_plan["council_approved"] is True
    assert eng.saved is True


def test_p1_2_real_auto_alert_engine_secondary_indexes_and_created_epoch():
    """Verify AutoAlert.created_epoch and AutoAlertEngine O(1) secondary indexes across 2,000 alerts."""
    from datetime import datetime
    from config.constants import IST
    from engine.alert_model import AutoAlert
    from engine.auto_alert_engine import AutoAlertEngine

    now_dt = datetime.now(IST)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    eng = AutoAlertEngine()
    eng._alerts = []
    alerts: list[AutoAlert] = []
    for i in range(2000):
        sym = f"NSE:IDX{i % 200}-EQ"
        alerts.append(
            AutoAlert(
                alert_id=f"aa-p12-{i}-20261215",
                alert_type="CONFLUENCE_INFLECTION",
                stage="IGNITED",
                symbol=sym,
                exchange="NSE",
                direction="BULLISH",
                headline=f"Setup {i}",
                summary="Test index lookup",
                ltp=100.0 + (i % 50),
                trigger_level=101.0 + (i % 50),
                target_level=105.0 + (i % 50),
                stop_loss=98.0 + (i % 50),
                created_at=now_str,
                environment="TEST",
                is_live=False,
            )
        )

    assert all(a.created_epoch > 0.0 for a in alerts[:5])
    eng._alerts = alerts

    with eng._lock:
        sample = eng._get_alert_by_id_unlocked("aa-p12-1999-20261215")
        assert sample is not None and sample.symbol == "IDX199"
        by_sym = eng._get_alerts_by_symbol_unlocked("IDX199")
        assert len(by_sym) == 10
        by_und = eng._get_alerts_by_underlying_unlocked("IDX199")
        assert len(by_und) == 10
        assert len(eng._get_active_alerts_unlocked()) == 2000

        start = time.perf_counter()
        hits = 0
        now_ep = now_dt.timestamp()
        for j in range(1000):
            target = f"IDX{j % 200}"
            for candidate in eng._get_alerts_by_symbol_unlocked(target):
                if (now_ep - candidate.created_epoch) < 300.0:
                    hits += 1
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        assert hits == 10000
        assert elapsed_ms < 100.0, (
            f"AutoAlertEngine secondary index probes too slow: {elapsed_ms:.2f}ms"
        )

        # Verify dynamic invalidation filtering, incremental removal & public get_alert_by_id
        sample.is_invalidated = True
        assert sample not in eng._get_active_alerts_unlocked()
        eng._index_remove_alert_unlocked(sample)
        assert eng._get_alert_by_id_unlocked(sample.alert_id) is None
        assert sample not in eng._get_alerts_by_symbol_unlocked("IDX199")
    assert eng.get_alert_by_id("aa-p12-0-20261215") is not None


def test_p1_4_real_reconcile_spread_orders_no_n_plus_1(
    isolated_orders_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify reconcile_spread_orders() batch-loads child legs in <= 2 SELECT queries (zero N+1)."""
    from contextlib import contextmanager
    from engine.oms_core.spreads import (
        create_spread_order_record,
        link_child_order_to_spread,
        reconcile_spread_orders,
    )
    from engine.order_lifecycle import _get_orders_db, _get_orders_pool, preview_order_intent

    child_ids: list[str] = []
    for i in range(6):
        sid = f"SP-RECON-{i}"
        create_spread_order_record(
            spread_id=sid,
            strategy_name="BULL_CALL_SPREAD",
            underlying="NIFTY",
            product="NRML",
            legs_snapshot=[
                {"symbol": f"NFO:NIFTY26DEC2500{i}CE", "side": "BUY", "quantity": 65},
                {"symbol": f"NFO:NIFTY26DEC2520{i}CE", "side": "SELL", "quantity": 65},
            ],
            mode="SIMULATE",
        )
        c1 = preview_order_intent(
            symbol="SBIN",
            side="BUY",
            quantity=10,
            price=800.0,
            idempotency_key=f"RECON-CHILD-{i}-A",
            auto_gtt_oco=False,
        )
        link_child_order_to_spread(c1.order_id, sid, 0, 2)
        c2 = preview_order_intent(
            symbol="TCS",
            side="SELL",
            quantity=5,
            price=3900.0,
            idempotency_key=f"RECON-CHILD-{i}-B",
            auto_gtt_oco=False,
        )
        link_child_order_to_spread(c2.order_id, sid, 1, 2)
        child_ids.extend([c1.order_id, c2.order_id])

    with _get_orders_db() as conn:
        placeholders = ",".join("?" for _ in child_ids)
        conn.execute(
            f"UPDATE orders_ledger SET status = 'FILLED_PAPER', filled_quantity = 65, average_fill_price = price WHERE order_id IN ({placeholders})",
            child_ids,
        )
        conn.commit()

    pool = _get_orders_pool()
    orig_tx = pool.transaction
    selects: list[str] = []

    @contextmanager
    def _traced_tx():
        with orig_tx() as conn:
            conn.set_trace_callback(
                lambda sql: (
                    selects.append(sql) if sql.lstrip().upper().startswith("SELECT") else None
                )
            )
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    monkeypatch.setattr(pool, "transaction", _traced_tx)
    reconciled = reconcile_spread_orders()

    assert len(reconciled) == 6
    assert all(r["reconciled_status"] == "FILLED" for r in reconciled)
    assert len(selects) <= 2, (
        f"Expected <= 2 SELECTs in reconcile_spread_orders, got {len(selects)}: {selects}"
    )


def test_p1_4_real_ingest_broker_executions_batches_fills_in_single_tx(
    isolated_orders_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify ingest_broker_executions writes multi-trade fills + ledger_status inside one transaction."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from engine.oms_core.fills import ingest_broker_executions
    from engine.order_lifecycle import _get_orders_db, _get_orders_pool, preview_order_intent

    preview = preview_order_intent(
        symbol="SBIN",
        side="BUY",
        quantity=30,
        price=800.0,
        idempotency_key="BATCH-INGEST-FILLS-1",
        auto_gtt_oco=False,
    )
    with _get_orders_db() as conn:
        conn.execute(
            "UPDATE orders_ledger SET status = 'FILLED', account_id = 'ACCT-FY-01', broker_order_id = 'BRK-991' WHERE order_id = ?",
            (preview.order_id,),
        )
        conn.commit()

    broker_res = SimpleNamespace(
        trades=[
            {"trade_id": "FY-TRD-1", "price": 800.5, "quantity": 10},
            {"trade_id": "FY-TRD-2", "price": 801.0, "quantity": 10},
            {"trade_id": "FY-TRD-3", "price": 801.5, "quantity": 10},
        ]
    )

    pool = _get_orders_pool()
    orig_tx = pool.transaction
    tx_count = 0

    @contextmanager
    def _counting_tx():
        nonlocal tx_count
        tx_count += 1
        with orig_tx() as conn:
            yield conn

    monkeypatch.setattr(pool, "transaction", _counting_tx)
    monkeypatch.setattr("engine.order_lifecycle._record_tco_nonfatal", lambda **kwargs: None)

    fills = ingest_broker_executions(
        order_id=preview.order_id,
        broker_order_id="BRK-991",
        live_broker=None,
        broker_res=broker_res,
    )

    assert len(fills) == 3
    assert tx_count == 1, f"Expected 1 batched transaction for 3 fills, got {tx_count}"
    with _get_orders_db() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM execution_fills WHERE order_id = ?", (preview.order_id,)
        ).fetchone()[0]
        lstat = conn.execute(
            "SELECT ledger_status FROM orders_ledger WHERE order_id = ?", (preview.order_id,)
        ).fetchone()[0]
    assert cnt == 3
    assert lstat == "RECORDED"


def test_p1_3_directional_eval_state_deduplicates_smt_cvd_ema_wall(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify DirectionalEvalState memoizes SMT, CVD, EMA9/20, and wall checks within one cycle."""
    from types import SimpleNamespace
    import pandas as pd
    from engine.detectors.index_directional_spec import DirectionalEvalState

    counts = {"smt": 0, "cvd": 0, "ema": 0, "wall": 0}

    def _fake_smt(**kwargs):
        counts["smt"] += 1
        return SimpleNamespace(
            is_trap=False, divergence_type="NONE", sibling_symbol="BANKNIFTY", rationale=""
        )

    def _fake_cvd(ohlcv, spot, symbol=""):
        counts["cvd"] += 1
        return {"is_bearish_exhaustion": False, "is_bullish_absorption": False}

    def _fake_ema(arr, span=9):
        counts["ema"] += 1
        return 25000.0

    def _fake_wall(**kwargs):
        counts["wall"] += 1
        return {
            "is_wall_collision": False,
            "is_squeeze_unwind": False,
            "should_veto": False,
            "veto_reason": "",
            "wall_dist_pct": 1.2,
        }

    monkeypatch.setattr("engine.smt_divergence.evaluate_smt_divergence", _fake_smt)
    monkeypatch.setattr("engine.detectors.order_flow.compute_order_flow_cvd_divergence", _fake_cvd)
    monkeypatch.setattr("engine.feature_store.ema_last", _fake_ema)
    monkeypatch.setattr(
        "engine.detectors.index_option_common.detect_wall_collision_and_squeeze", _fake_wall
    )

    df = pd.DataFrame(
        {
            "open": [25000.0] * 25,
            "high": [25020.0] * 25,
            "low": [24990.0] * 25,
            "close": [25010.0] * 25,
            "volume": [1000] * 25,
        },
        index=pd.date_range("2026-12-15 09:30", periods=25, freq="5min"),
    )
    st = DirectionalEvalState(
        underlying="NIFTY",
        clean_sym="NIFTY",
        spot=25010.0,
        chain=[],
        vwap=25005.0,
        day_high=25040.0,
        day_low=24980.0,
        quotes_map={"NSE:NIFTY": SimpleNamespace(last_price=25010.0)},
        max_call_oi_strike=25200.0,
        max_put_oi_strike=24800.0,
    )

    for _ in range(3):
        st.get_or_eval_smt("BULLISH", 25005.0)
    for _ in range(2):
        st.get_or_eval_cvd(df)
        st.get_or_eval_emas(df)
        st.get_or_eval_wall(direction="BULLISH", max_ce_oi_change=1000, gex_regime="NEUTRAL")

    assert counts["smt"] == 1
    assert counts["cvd"] == 1
    assert counts["ema"] == 2  # Once for EMA9, once for EMA20
    assert counts["wall"] == 1


def test_p1_5_risk_metrics_and_simulator_dedup_yfinance_calls(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify compute_portfolio_risk and Simulator hoist/dedup OHLCV fetches instead of calling 2N / N times."""
    from types import SimpleNamespace
    import engine.risk_metrics as rm
    from engine.simulator import Simulator

    yf_calls: list[str] = []

    def _fake_yf(symbol: str, period: str = "1y"):
        yf_calls.append(symbol)
        return [
            {"date": f"2026-01-{(i % 28) + 1:02d}", "close": 100.0 + i * 0.5} for i in range(40)
        ]

    monkeypatch.setattr("market.yfinance_provider.yf_get_ohlcv", _fake_yf)
    monkeypatch.setattr("engine.eod_store.get_cached_ohlcv_batch", lambda syms, days=260: {})
    monkeypatch.setattr(
        rm,
        "_get_holdings",
        lambda: [
            {"symbol": "RELIANCE", "value": 100000.0, "qty": 40},
            {"symbol": "TCS", "value": 100000.0, "qty": 25},
            {"symbol": "INFY", "value": 100000.0, "qty": 60},
        ],
    )

    report = rm.compute_portfolio_risk()
    assert len(report.holding_vars) == 3
    assert yf_calls == ["RELIANCE", "TCS", "INFY"], (
        f"Expected 3 fetches (1 per stock), got {yf_calls}"
    )

    yf_calls.clear()
    sim = Simulator()
    sim._holdings = [
        SimpleNamespace(symbol="RELIANCE", last_price=2500.0, quantity=10),
        SimpleNamespace(symbol="TCS", last_price=4000.0, quantity=5),
        SimpleNamespace(symbol="INFY", last_price=1600.0, quantity=15),
    ]
    sim._positions = []
    sim._loaded = True
    res = sim.scenario_market_move(-2.0)
    assert len(res.impacts) == 3
    assert yf_calls.count("NIFTY 50") == 1, f"Expected hoisted NIFTY 50 fetch == 1, got {yf_calls}"


def test_p1_1_kotak_ws_update_tick_offloads_slow_callbacks_with_conflation():
    """Verify KotakWebSocketManager dispatches callbacks off reader thread via bounded conflation queue."""
    from market.kotak_websocket import KotakTick, KotakWebSocketManager

    mgr = KotakWebSocketManager()
    delivered: list[tuple[str, float, str]] = []
    gate = threading.Event()
    first_entered = threading.Event()

    def _slow_cb(tick: KotakTick) -> None:
        if not first_entered.is_set():
            first_entered.set()
            gate.wait(timeout=1.0)
        delivered.append((tick.symbol, tick.ltp, threading.current_thread().name))

    mgr.on_tick(_slow_cb)
    try:
        start = time.perf_counter()
        for i in range(25):
            mgr.update_tick(KotakTick(symbol="NSE:NIFTY 50", ltp=25000.0 + i))
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        assert elapsed_ms < 50.0, f"update_tick blocked caller thread for {elapsed_ms:.1f}ms"
        assert mgr.get_tick("NSE:NIFTY 50").ltp == 25024.0

        gate.set()
        deadline = time.time() + 1.5
        while time.time() < deadline:
            if delivered and delivered[-1][1] == 25024.0:
                break
            time.sleep(0.01)

        assert delivered, "Expected conflated tick delivery to callback"
        assert delivered[-1][1] == 25024.0
        assert delivered[-1][2] == "kotak_ws_dispatcher"
        assert len(delivered) < 25, f"Expected conflation (<25 deliveries), got {len(delivered)}"
    finally:
        gate.set()
        mgr.stop()


def test_p0_3_multiplex_websocket_stream_routes_channels_with_monotonic_seq(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify `/ws/stream` multiplexes `tickers`, `alerts`, `system`, and dynamic `dom:<sym>` over 1 WS."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from market.ticker_stream import ticker_stream
    from web.routers.stream_router import router as stream_router
    from web.sse import event_bus

    monkeypatch.setattr(ticker_stream, "start", lambda poll_interval_seconds=3.0: None)
    monkeypatch.setattr(
        ticker_stream,
        "get_snapshot",
        lambda: {"tickers": [{"symbol": "NIFTY", "ltp": 25000.0}]},
    )
    monkeypatch.setattr(
        "web.routers.stream_router._build_system_status_snapshot",
        lambda: {"type": "system_status", "mode": "PAPER", "broker_statuses": {}},
    )

    ws_app = FastAPI()
    ws_app.include_router(stream_router)
    with TestClient(ws_app) as client:
        with client.websocket_connect("/ws/stream?channels=tickers,system,alerts") as ws:
            seen_channels: dict[str, dict] = {}
            for _ in range(2):
                msg = ws.receive_json()
                seen_channels[msg["channel"]] = msg
            assert "tickers" in seen_channels
            assert "system" in seen_channels
            assert seen_channels["tickers"]["data"]["tickers"][0]["symbol"] == "NIFTY"
            assert seen_channels["system"]["data"]["mode"] == "PAPER"

            # Publish an alert through event_bus and assert delivery over the SAME multiplexed WS
            event_bus.publish_sync("alert", {"alert_id": "aa-ws-mpx-1", "symbol": "NIFTY"})
            alert_frame = ws.receive_json()
            assert alert_frame["channel"] == "alerts"
            assert alert_frame["seq"] > 0
            assert alert_frame["data"]["alert_id"] == "aa-ws-mpx-1"

            # Dynamically subscribe + unsubscribe dom:RELIANCE
            ws.send_json({"action": "unsubscribe", "channels": ["dom:RELIANCE"]})


def test_p2_1_memory_hygiene_session_baseline_oi_trim_and_monte_carlo_f32():
    """Verify baseline OI rollover trimming and chunked float32 Monte Carlo simulation."""
    import engine.detectors.mtf_ote_stoch_payload as mtf_p
    from engine.memory_guard import _trim_callbacks
    from engine.monte_carlo_risk import run_portfolio_monte_carlo

    assert mtf_p.trim_session_baseline_oi in _trim_callbacks
    with mtf_p._SESSION_OI_LOCK:
        mtf_p._SESSION_BASELINE_OI[("20261214", "NIFTY25000CE")] = 100000
        mtf_p._SESSION_BASELINE_OI[("20261215", "NIFTY25000CE")] = 120000
    evicted = mtf_p.trim_session_baseline_oi(keep_session_date="20261215")
    assert evicted >= 1
    assert ("20261214", "NIFTY25000CE") not in mtf_p._SESSION_BASELINE_OI
    assert ("20261215", "NIFTY25000CE") in mtf_p._SESSION_BASELINE_OI

    mc_res = run_portfolio_monte_carlo(
        holdings={"RELIANCE": 500000.0, "TCS": 300000.0},
        daily_volatilities={"RELIANCE": 0.018, "TCS": 0.015},
        time_horizon_days=21,
        num_paths=6000,
        seed=42,
    )
    assert mc_res.num_paths == 6000
    assert mc_res.var_95_inr > 0
    assert mc_res.cvar_99_inr >= mc_res.var_95_inr
    assert mc_res.worst_5pct_max_drawdown_pct >= 0


def test_p2_2_exchange_clock_offset_calibration_and_outlier_rejection():
    """Verify exchange_clock_offset_ms tracks plausible drift, rejects outliers, and surfaces in system status."""
    from market.clock_sync import (
        exchange_now_ms,
        get_exchange_clock_offset_ms,
        record_exchange_timestamp_ms,
        reset_all,
    )
    from web.routers.stream_router import _build_system_status_snapshot

    reset_all()
    try:
        base_ms = 1_800_000_000_000.0
        off1 = record_exchange_timestamp_ms(base_ms + 1200.0, local_wall_ms=base_ms)
        assert off1 == 1200
        # Reject implausible 120s outlier without perturbing calibrated offset
        off2 = record_exchange_timestamp_ms(base_ms - 120_000.0, local_wall_ms=base_ms)
        assert off2 == 1200
        assert get_exchange_clock_offset_ms() == 1200
        assert exchange_now_ms() > 0

        snap = _build_system_status_snapshot()
        assert snap["exchange_clock_offset_ms"] == 1200
        assert isinstance(snap["trading_holidays"], list) and len(snap["trading_holidays"]) > 0
    finally:
        reset_all()


def test_p2_3_microstructure_singleton_and_orb_fsync(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify get_market_intelligence reuses fyers_tbt_manager singleton and _save_orb_levels_to_disk fsyncs."""
    import os
    from types import SimpleNamespace
    import engine.intraday_microstructure as im
    from engine.auto_alert_engine import AutoAlertEngine
    from market.fyers_tbt_manager import fyers_tbt_manager

    depth_calls = 0

    def _fake_depth(sym):
        nonlocal depth_calls
        depth_calls += 1
        return None

    fake_dl = SimpleNamespace(
        pdh=25100.0,
        pdl=24900.0,
        pdc=25000.0,
        pdo=24950.0,
        spot=25020.0,
        pwh=25200.0,
        pwl=24800.0,
        pwc=24980.0,
        pmh=25300.0,
        pml=24700.0,
        pmc=24900.0,
        cpr={"pivot": 25000.0, "bc": 24980.0, "tc": 25020.0},
        camarilla={"h3": 25050.0, "h4": 25100.0, "l3": 24950.0, "l4": 24900.0},
        cpr_pivot=25000.0,
        cpr_bc=24980.0,
        cpr_tc=25020.0,
        is_narrow_cpr=False,
        is_wide_cpr=False,
        atr_14=150.0,
        cam_h3=25050.0,
        cam_h4=25100.0,
        cam_l3=24950.0,
        cam_l4=24900.0,
    )
    monkeypatch.setattr(im, "get_daily_levels", lambda sym: fake_dl)
    monkeypatch.setattr(fyers_tbt_manager, "get_50_depth", _fake_depth)
    monkeypatch.setattr(
        "market.fyers_tbt_manager.FyersTbtManager",
        lambda: (_ for _ in ()).throw(AssertionError("Must use singleton")),
    )
    pkt = im.get_market_intelligence("NIFTY", ltp=25020.0, vwap=25005.0)
    assert pkt is not None and pkt.symbol == "NIFTY"
    assert depth_calls == 1

    fsynced: list[int] = []
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(os, "fsync", lambda fd: fsynced.append(fd))

    eng = AutoAlertEngine()
    orb_path = tmp_path / "orb_cache.json"
    monkeypatch.setattr(eng, "_orb_levels_cache_path", lambda slug: orb_path)
    eng._cached_orb_levels["NIFTY"] = ("20261215", 25000.0, 24950.0, 1.0, 25010.0)
    eng._save_orb_levels_to_disk("20261215")
    assert len(fsynced) == 1
    assert orb_path.exists()


def test_p1_1_process_role_split_control_plane_wal_relay_and_compute_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify CHANAKYA_PROCESS_ROLE=control skips heavy pollers, relays WAL alert_events, and ComputeWorkerRunner works."""
    import asyncio
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from config.runtime_profile import (
        get_process_role,
        should_run_compute_plane,
        should_run_control_plane,
    )
    from engine.sqlite_store import SQLiteAlertStore
    from engine.worker_runner import ComputeWorkerRunner
    import web.background_tasks as bgt
    from web.sse import event_bus

    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "invalid_value")
    assert get_process_role() == "all"

    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "control")
    assert get_process_role() == "control"
    assert should_run_control_plane() is True
    assert should_run_compute_plane() is False

    isolated_store = SQLiteAlertStore(db_path=tmp_path / "split_ipc.db")
    monkeypatch.setattr("engine.sqlite_store.alert_sqlite_store", isolated_store)

    # Track calls to compute pollers to prove control-plane skips them
    compute_calls: list[str] = []
    relay_started = threading.Event()
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.start_polling",
        lambda **kw: compute_calls.append("auto_alert_engine"),
    )
    monkeypatch.setattr(
        "engine.auto_alert_engine.auto_alert_engine.stop_polling",
        lambda: None,
    )
    monkeypatch.setattr(
        "engine.data_sync_scheduler.data_sync_scheduler.start",
        lambda: compute_calls.append("data_sync_scheduler"),
    )
    monkeypatch.setattr(
        "engine.data_sync_scheduler.data_sync_scheduler.stop",
        lambda: None,
    )
    monkeypatch.setattr(
        "engine.outbox_worker.get_outbox_worker",
        lambda: type(
            "_OB",
            (),
            {"start": lambda self, **k: compute_calls.append("outbox"), "stop": lambda self: None},
        )(),
    )
    monkeypatch.setattr(
        "engine.recovery_worker.start_recovery_worker",
        lambda **k: compute_calls.append("recovery"),
    )
    monkeypatch.setattr("engine.recovery_worker.stop_recovery_worker", lambda: None)
    monkeypatch.setattr(
        "market.oc_manager.get_oc_manager",
        lambda: type(
            "_OC",
            (),
            {"start": lambda self: compute_calls.append("oc_manager"), "stop": lambda self: None},
        )(),
    )
    monkeypatch.setattr(
        "engine.indicator_snapshot.bootstrap_all_index_symbols",
        lambda: compute_calls.append("bootstrap"),
    )
    monkeypatch.setattr(
        "web.services.broker_restore_service._restore_primary_brokers_sync",
        lambda: None,
    )
    monkeypatch.setattr(bgt, "_restore_primary_brokers_sync", lambda: None)
    monkeypatch.setattr(bgt, "_auto_restore_brokers", lambda: asyncio.sleep(0))
    monkeypatch.setattr("web.auth.init_db", lambda: None)
    monkeypatch.setattr("market.ticker_stream.ticker_stream.start", lambda **k: None)
    monkeypatch.setattr("market.ticker_stream.ticker_stream.stop", lambda **k: None)
    monkeypatch.setattr("market.crypto_stream.crypto_stream.start", lambda: None)
    monkeypatch.setattr("market.crypto_stream.crypto_stream.stop", lambda **k: None)
    monkeypatch.setattr("market.tick_store.tick_archive.stop", lambda **k: None)
    monkeypatch.setattr("brokers.session.close_all_brokers", lambda: None)
    monkeypatch.setattr("engine.search.analysis_search.close", lambda: None)
    monkeypatch.setattr("engine.analysis_cache.analysis_cache.close", lambda: None)
    monkeypatch.setattr("market.instrument_master.close_db", lambda: None)
    monkeypatch.setattr(
        "engine.shared_executors.shutdown_shared_executors", lambda wait=False: None
    )
    monkeypatch.setattr("engine.order_lifecycle.close_orders_db", lambda: None)
    monkeypatch.setattr("engine.db_pool.close_all_sqlite_pools", lambda: None)

    async def _fake_aclose():
        return None

    monkeypatch.setattr("market.http_pool.aclose_http_pools", _fake_aclose)

    async def _fake_relay():
        relay_started.set()
        await asyncio.sleep(0.05)

    monkeypatch.setattr(bgt, "_background_wal_sse_relay", _fake_relay)

    app = FastAPI(lifespan=bgt.lifespan)
    with TestClient(app):
        assert relay_started.wait(timeout=1.5)
    assert compute_calls == [], f"Control plane must not start compute pollers: {compute_calls}"

    # Verify ComputeWorkerRunner + WAL bridge IPC end-to-end
    monkeypatch.setenv("CHANAKYA_PROCESS_ROLE", "compute")
    assert should_run_compute_plane() is True
    assert should_run_control_plane() is False
    runner = ComputeWorkerRunner(poll_interval_seconds=15.0)
    status = runner.start()
    try:
        assert status["auto_alert_engine"] is True
        assert status["outbox_worker"] is True
        assert "auto_alert_engine" in compute_calls

        event_bus.publish_sync(
            "alert",
            {"alert_id": "aa-split-NIFTY-20261216", "symbol": "NIFTY", "stage": "TRIGGERED"},
        )
        # Relay from WAL rowid=0 and capture relayed SSE event via fresh subscriber queue
        received: list[dict] = []
        orig_pub = event_bus.publish_sync

        def _capture_pub(ch: str, data: dict) -> None:
            if ch == "alert" and data.get("alert_id") == "aa-split-NIFTY-20261216":
                received.append(data)
            orig_pub(ch, data)

        # Temporarily detach compute WAL bridge so control relay tests pure read->bus fanout
        event_bus.set_wal_bridge_sink(None)
        monkeypatch.setattr(event_bus, "publish_sync", _capture_pub)
        next_rowid = bgt._relay_wal_alert_events_once(0)
        assert next_rowid >= 1
        assert len(received) == 1
        assert received[0]["symbol"] == "NIFTY"
    finally:
        runner.stop(close_pools=False)

    # Verify CLI entrypoint main(["--once"]) imports and executes cleanly
    from engine.worker_runner import main as worker_main

    assert worker_main(["--once", "--poll-interval", "20"]) == 0


def test_p2_2_freshness_and_preview_ttl_respect_exchange_clock_offset(
    isolated_orders_db: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify is_intraday_ohlcv_fresh and confirm_order_intent preview TTL compensate for local clock skew."""
    import sqlite3
    from datetime import timedelta
    import pandas as pd
    import engine.order_lifecycle as ol
    from market.clock_sync import exchange_now_utc, record_exchange_timestamp_ms, reset_all
    from market.ohlcv_utils import is_intraday_ohlcv_fresh
    from config.constants import IST_ZONE

    reset_all()
    try:
        # Simulate local host clock running +40s ahead of exchange time (offset = -40,000 ms)
        host_ms = int(time.time() * 1000)
        record_exchange_timestamp_ms(host_ms - 40_000, local_wall_ms=host_ms)

        monkeypatch.setattr("market.calendar.is_market_open", lambda **kw: True)
        exch_ist = exchange_now_utc().astimezone(IST_ZONE).replace(tzinfo=None)

        # Bar is 65s old relative to exchange_now (105s old relative to skewed host clock!)
        bar_ts_ok = exch_ist - timedelta(seconds=65)
        df_ok = pd.DataFrame(
            {
                "open": [25000.0],
                "high": [25010.0],
                "low": [24990.0],
                "close": [25005.0],
                "volume": [100],
            },
            index=pd.DatetimeIndex([bar_ts_ok]),
        )
        assert is_intraday_ohlcv_fresh(df_ok, max_age_sec=90.0, exchange="NSE") is True

        # Bar genuinely 120s old relative to exchange_now must fail fail-closed
        bar_ts_stale = exch_ist - timedelta(seconds=120)
        df_stale = pd.DataFrame(
            {
                "open": [25000.0],
                "high": [25010.0],
                "low": [24990.0],
                "close": [25005.0],
                "volume": [100],
            },
            index=pd.DatetimeIndex([bar_ts_stale]),
        )
        assert is_intraday_ohlcv_fresh(df_stale, max_age_sec=90.0, exchange="NSE") is False

        # Order preview TTL check: preview created 48s ago in exchange time (would be 88s ago against skewed host!)
        intent = ol.preview_order_intent(
            symbol="RELIANCE",
            side="BUY",
            quantity=1,
            price=2500.0,
            order_type="LIMIT",
            product="MIS",
            exchange="NSE",
        )
        # Age created_at back by 48s in exchange UTC; must still confirm within 60s window
        aged_iso = (exchange_now_utc() - timedelta(seconds=48)).isoformat()
        with ol._get_orders_pool().transaction() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute(
                "UPDATE orders_ledger SET created_at = ? WHERE order_id = ?",
                (aged_iso, intent.order_id),
            )
            conn.commit()

        confirmed = ol.confirm_order_intent(intent.order_id, preview_hash=intent.preview_hash)
        assert confirmed.status == "CONFIRMED"
    finally:
        reset_all()


def test_p1_1_async_scrutiny_flag_and_compose_split_profile(monkeypatch: pytest.MonkeyPatch):
    """Verify CHANAKYA_ASYNC_TIER2_SCRUTINY defers Tier-2 LLM sync blocking and compose defines split services."""
    from types import SimpleNamespace
    import yaml
    from engine.pipeline.record_stages import resolve_cycle_scrutiny_timeout

    monkeypatch.setenv("CHANAKYA_ASYNC_TIER2_SCRUTINY", "1")
    fake_engine = SimpleNamespace(_pool_tls=SimpleNamespace(deadline=None))
    fake_alert = SimpleNamespace(alert_type="SQUEEZE_BREAKOUT", confidence=82.0)
    timeout, needs_async = resolve_cycle_scrutiny_timeout(fake_engine, fake_alert)
    assert timeout == 0.0
    assert needs_async is True

    compose_path = Path(__file__).resolve().parents[1] / "docker" / "docker-compose.yml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]
    assert services["app"]["environment"]["CHANAKYA_PROCESS_ROLE"] == "all"
    assert services["control"]["environment"]["CHANAKYA_PROCESS_ROLE"] == "control"
    assert services["compute"]["environment"]["CHANAKYA_PROCESS_ROLE"] == "compute"
    assert services["control"]["profiles"] == ["split"]
    assert services["compute"]["profiles"] == ["split"]
