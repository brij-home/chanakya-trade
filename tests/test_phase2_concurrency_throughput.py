"""
tests/test_phase2_concurrency_throughput.py
───────────────────────────────────────────
Deterministic concurrency, lock-ordering, pool-isolation, and event-loop
responsiveness tests covering Phase 2 hardening fixes:

  - F-05: Split DATA vs TX waiter heaps in UnifiedFyersRateGate (DATA cooldowns
          never stall ORDER / TX_AUX fast-paths); disk writes never hold `_lock`;
          FyersCircuitBreaker enforces a single in-flight HALF_OPEN probe per
          plane with same-thread re-entry and releases `_lock` before calling RateGate.
  - F-06 & F-11: SQLiteAlertStore serves concurrent WAL reads without taking
          `self._lock`; SQLiteConnectionPool runs `_create_connection()` outside
          `self._lock` and resets uncommitted `in_transaction` on return.
  - F-07: Blocking sync work inside FastAPI `async def` endpoints runs in
          worker threads (`asyncio.to_thread`) without stalling sibling coroutines.
  - F-04 (carry-over): `FyersAPI._handle_auth_failure()` drops
          `_GLOBAL_FYERS_AUTH_LOCK` before tearing down streaming sockets.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from types import SimpleNamespace

from engine.alert_model import AutoAlert


def test_phase2_f05_rategate_split_heaps_and_lock_free_disk_writes(tmp_path, monkeypatch):
    """F-05: 62s DATA cooldown + DATA waiters never block ORDER/TX_AUX; quota I/O runs outside _lock."""
    from market.fyers_rate_gate import FyersCallCategory, UnifiedFyersRateGate

    gate = UnifiedFyersRateGate(max_per_sec=10.0, max_per_min=500.0)
    gate._quota_file = tmp_path / "phase2_quota.json"

    orig_write = gate._write_daily_quota_snapshot
    disk_lock_was_held: list[bool] = []

    def _spy_write(q_file, payload):
        # `_lock` must NOT be held when persisting quota snapshots to disk
        acq = gate._lock.acquire(blocking=False)
        try:
            disk_lock_was_held.append(not acq)
        finally:
            if acq:
                gate._lock.release()
        return orig_write(q_file, payload)

    monkeypatch.setattr(gate, "_write_daily_quota_snapshot", _spy_write)

    # Engage 62s DATA cooldown (writes quota snapshot on strike)
    gate.notify_rate_limited(cooldown_sec=62.0, bucket="DATA")
    assert disk_lock_was_held and disk_lock_was_held[-1] is False

    # Park 2 HISTORICAL threads inside the DATA waiter heap
    entered_hist = threading.Event()
    hist_results: list[bool] = []

    def _hist_waiter():
        entered_hist.set()
        hist_results.append(gate.acquire(category=FyersCallCategory.HISTORICAL, timeout=0.25))

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_hist_waiter) for _ in range(2)]
        assert entered_hist.wait(timeout=2.0)
        t0 = time.perf_counter()
        # TX ORDER and TX_AUX must fast-path immediately despite active DATA cooldown
        assert gate.acquire(category=FyersCallCategory.ORDER, timeout=0.2) is True
        assert gate.acquire(category=FyersCallCategory.TX_AUX, timeout=0.2) is True
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.25
        for f in futs:
            f.result(timeout=2.0)

    assert all(r is False for r in hist_results)

    gate.flush_quota()
    assert disk_lock_was_held[-1] is False


def test_phase2_f05_circuit_breaker_half_open_single_probe_and_no_lock_nesting(monkeypatch):
    """F-05: HALF_OPEN admits 1 concurrent probe (with same-thread re-entry) & no lock nesting."""
    from market.fyers_circuit_breaker import CircuitPlane, CircuitState, FyersCircuitBreaker
    from market.fyers_rate_gate import get_fyers_rate_gate

    cb = FyersCircuitBreaker(cooldown_sec=60.0)
    gate = get_fyers_rate_gate()

    cb_locked_during_gate: list[bool] = []

    def _spy_notify(**kwargs):
        acq = cb._lock.acquire(blocking=False)
        try:
            cb_locked_during_gate.append(not acq)
        finally:
            if acq:
                cb._lock.release()

    monkeypatch.setattr(gate, "notify_rate_limited", _spy_notify)

    cb.record_failure(
        status_code=429,
        error_message="Rate limit hit",
        plane=CircuitPlane.DATA_QUOTES,
    )
    assert cb_locked_during_gate == [False]
    assert cb.is_tripped(CircuitPlane.DATA_QUOTES) is True

    # Expire cooldown deterministically -> OPEN transitions to HALF_OPEN on evaluation
    with cb._lock:
        cb._planes[CircuitPlane.DATA_QUOTES]["tripped_at"] = time.time() - 120.0

    # Passive read-only state & diagnostics checks must NOT consume probe permit
    assert cb.get_diagnostics()["planes"][CircuitPlane.DATA_QUOTES.value]["state"] == (
        CircuitState.HALF_OPEN.value
    )
    assert cb.is_tripped(CircuitPlane.DATA_QUOTES, consume_probe=False) is False

    workers = 8
    barrier = threading.Barrier(workers)
    outcomes: list[tuple[int, bool, bool]] = []
    outcomes_lock = threading.Lock()

    def _probe_racer(idx: int):
        barrier.wait(timeout=5.0)
        first = cb.is_tripped(CircuitPlane.DATA_QUOTES)
        second = cb.is_tripped(CircuitPlane.DATA_QUOTES)  # re-entrant check by same thread
        with outcomes_lock:
            outcomes.append((idx, first, second))

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(_probe_racer, i) for i in range(workers)]:
            f.result(timeout=5.0)

    admitted = [o for o in outcomes if o[1] is False]
    blocked = [o for o in outcomes if o[1] is True]
    assert len(admitted) == 1, f"Expected strictly 1 HALF_OPEN probe winner, got {outcomes}"
    assert len(blocked) == workers - 1
    # Winner thread must be allowed to re-enter on the same thread (quotes.py -> fyers.py)
    assert admitted[0][2] is False

    # Probe success resets plane to CLOSED so sibling callers resume cleanly
    cb.record_success(CircuitPlane.DATA_QUOTES)
    assert cb.is_tripped(CircuitPlane.DATA_QUOTES) is False


def test_phase2_f06_f11_sqlite_alert_store_concurrent_wal_reads_and_db_pool(tmp_path):
    """F-06 & F-11: AlertStore reads bypass `_lock`; pool creates outside `_lock` & rolls back."""
    from engine.db_pool import SQLiteConnectionPool
    from engine.sqlite_store import SQLiteAlertStore

    db_file = tmp_path / "phase2_wal_store.db"
    store = SQLiteAlertStore(db_path=db_file)
    try:
        alert = AutoAlert(
            alert_id="aa-phase2-nifty-20261206",
            symbol="NIFTY",
            exchange="NFO",
            segment="FNO_INDEX",
            alert_type="BREAKOUT_RETEST",
            stage="CONFIRMED",
            direction="BULLISH",
            headline="NIFTY Phase 2 Pool Check",
            summary="WAL concurrent read test.",
            ltp=24500.0,
            trigger_level=24480.0,
            target_level=24650.0,
            stop_loss=24400.0,
            confidence=82.0,
        )
        store.save_alert(alert)

        # Hold store._lock deliberately on main thread while worker threads perform reads
        with store._lock:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                f_one = [pool.submit(store.get_alert, "aa-phase2-nifty-20261206") for _ in range(3)]
                f_many = [pool.submit(store.get_alerts, symbol="NIFTY") for _ in range(3)]
                for f in f_one:
                    got = f.result(timeout=3.0)
                    assert got is not None and got["symbol"] == "NIFTY"
                for f in f_many:
                    rows = f.result(timeout=3.0)
                    assert len(rows) == 1
    finally:
        store.close()

    # Check SQLiteConnectionPool lock decoupling + uncommitted transaction cleanup
    pool_db = SQLiteConnectionPool(str(tmp_path / "phase2_pool_only.db"), max_conns=3, timeout=5.0)
    try:
        orig_create = pool_db._create_connection
        create_held_lock: list[bool] = []

        def _spy_create():
            acq = pool_db._lock.acquire(blocking=False)
            try:
                create_held_lock.append(not acq)
            finally:
                if acq:
                    pool_db._lock.release()
            return orig_create()

        pool_db._create_connection = _spy_create  # type: ignore[method-assign]

        with pool_db.acquire() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS demo (id INTEGER PRIMARY KEY)")
            conn.execute("BEGIN")
            conn.execute("INSERT INTO demo (id) VALUES (42)")
            assert conn.in_transaction is True
        # Normal exit without commit must have rolled back `in_transaction` automatically
        assert create_held_lock == [False]
        with pool_db.acquire() as conn2:
            assert conn2.in_transaction is False
            cnt = conn2.execute("SELECT COUNT(*) FROM demo").fetchone()[0]
            assert cnt == 0
    finally:
        pool_db.close()


def test_phase2_f07_async_routes_do_not_stall_event_loop(monkeypatch):
    """F-07: Heavy sync handlers offloaded via to_thread yield cleanly to concurrent coroutines."""
    from web.api import get_system_graduation_scorecard, get_system_telemetry_red
    from web.routers.intelligence_api import Security360Request, skill_security_360
    from web.routers.market_data import post_fyers_tbt_subscribe_endpoint
    from web.routers.orders_api import RiskPreflightRequest, api_risk_preflight

    def _assert_yields_event_loop(coro_factory):
        entered = threading.Event()
        release = threading.Event()

        async def _runner():
            task = asyncio.create_task(coro_factory(entered, release))
            # Poll in async loop until worker thread starts blocking work
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.005)
            assert entered.is_set(), "Worker thread never started inside async endpoint"
            # Proves event loop remained unblocked while sync call waited on `release`
            release.set()
            return await asyncio.wait_for(task, timeout=3.0)

        return asyncio.run(_runner())

    # 1. skill_security_360
    def _fake_sec360(symbol: str):
        return SimpleNamespace(to_dict=lambda: {"symbol": symbol, "_status": "OK"})

    monkeypatch.setattr(
        "engine.security_360.build_security_360_dossier",
        lambda symbol="RELIANCE": (
            _assert_yields_wait_hook[0].set(),
            _assert_yields_wait_hook[1].wait(3.0),
            _fake_sec360(symbol),
        )[-1],
    )
    _assert_yields_wait_hook: list[threading.Event] = []

    def _run_sec(entered: threading.Event, release: threading.Event):
        _assert_yields_wait_hook[:] = [entered, release]
        return skill_security_360(req=Security360Request(symbol="INFY"))

    sec_res = _assert_yields_event_loop(_run_sec)
    assert sec_res["data"]["symbol"] == "INFY"

    # 2. api_risk_preflight
    from engine.risk_limits import risk_limits

    monkeypatch.setattr(
        risk_limits,
        "evaluate_preflight",
        lambda **kw: (
            _assert_yields_wait_hook[0].set(),
            _assert_yields_wait_hook[1].wait(3.0),
            SimpleNamespace(to_dict=lambda: {"approved": True, "symbol": kw["symbol"]}),
        )[-1],
    )

    def _run_preflight(entered: threading.Event, release: threading.Event):
        _assert_yields_wait_hook[:] = [entered, release]
        return api_risk_preflight(
            RiskPreflightRequest(symbol="TCS", action="BUY", quantity=10, price=3500.0)
        )

    pre_res = _assert_yields_event_loop(_run_preflight)
    assert b'"approved":true' in pre_res.body.lower()

    # 3. post_fyers_tbt_subscribe_endpoint
    from market.fyers_tbt_manager import fyers_tbt_manager

    monkeypatch.setattr(
        fyers_tbt_manager,
        "subscribe",
        lambda syms: (_assert_yields_wait_hook[0].set(), _assert_yields_wait_hook[1].wait(3.0)),
    )

    def _run_tbt(entered: threading.Event, release: threading.Event):
        _assert_yields_wait_hook[:] = [entered, release]
        return post_fyers_tbt_subscribe_endpoint({"symbol": "NSE:RELIANCE-EQ"})

    tbt_res = _assert_yields_event_loop(_run_tbt)
    assert tbt_res["status"] == "ok"

    # 4. get_system_graduation_scorecard
    monkeypatch.setattr(
        "engine.graduation_gate.evaluate_live_graduation_scorecard",
        lambda **kw: (
            _assert_yields_wait_hook[0].set(),
            _assert_yields_wait_hook[1].wait(3.0),
            SimpleNamespace(to_dict=lambda: {"ready": False}),
        )[-1],
    )

    def _run_grad(entered: threading.Event, release: threading.Event):
        _assert_yields_wait_hook[:] = [entered, release]
        return get_system_graduation_scorecard(account_id="ACC1")

    grad_res = _assert_yields_event_loop(_run_grad)
    assert grad_res == {"ready": False}

    # 5. get_system_telemetry_red
    monkeypatch.setattr(
        "config.runtime_profile.get_memory_pressure_snapshot",
        lambda: (
            _assert_yields_wait_hook[0].set(),
            _assert_yields_wait_hook[1].wait(3.0),
            {"process_rss_mb": 128.0, "runtime_profile": {"mode": "LIVE"}},
        )[-1],
    )

    def _run_red(entered: threading.Event, release: threading.Event):
        _assert_yields_wait_hook[:] = [entered, release]
        return get_system_telemetry_red()

    red_res = _assert_yields_event_loop(_run_red)
    assert red_res["runtime_profile"] == {"mode": "LIVE"}


def test_phase2_f04_fyers_handle_auth_failure_releases_lock_before_stream_stop(
    tmp_path, monkeypatch
):
    """F-04 carry-over: socket teardown on unrecoverable auth failure runs outside auth lock."""
    from brokers import fyers as fyers_mod
    from market.fyers_order_stream import fyers_order_stream
    from market.fyers_tbt_manager import fyers_tbt_manager
    from market.websocket import ws_manager

    token_file = tmp_path / "fyers_lock_test.json"
    monkeypatch.setattr(fyers_mod, "TOKEN_FILE", token_file)

    api = fyers_mod.FyersAPI(
        app_id="APP-100",
        secret_key="secret",
        fy_id="",
        totp_secret="",
        pin="",
    )

    lock_free_in_stops: list[bool] = []

    def _check_other_thread_can_acquire():
        # Attempt lock acquisition from a brand new thread (RLock allows same thread!)
        result: list[bool] = []

        def _probe():
            acq = fyers_mod._GLOBAL_FYERS_AUTH_LOCK.acquire(blocking=False)
            try:
                result.append(acq)
            finally:
                if acq:
                    fyers_mod._GLOBAL_FYERS_AUTH_LOCK.release()

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=2.0)
        lock_free_in_stops.append(bool(result and result[0]))

    monkeypatch.setattr(fyers_order_stream, "stop", _check_other_thread_can_acquire)
    monkeypatch.setattr(ws_manager, "stop", _check_other_thread_can_acquire)
    monkeypatch.setattr(fyers_tbt_manager, "stop", _check_other_thread_can_acquire)

    ok = api._handle_auth_failure()
    assert ok is False
    assert lock_free_in_stops == [True, True, True]
