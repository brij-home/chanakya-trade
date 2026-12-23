"""
tests/test_phase1_concurrency_hardening.py
─────────────────────────────────────────
Deterministic concurrency, race-condition, deadlock, async-SSE, and calendar
regression tests covering Phase 1 hardening fixes:

  - F-01: Monotonic order status transitions prevent slow/timed-out REST
          place_order() responses from regressing an OrderSocket FILLED order
          back to OPEN or UNKNOWN_FREEZE.
  - F-02: Multi-threaded sync_execution_orders() releases its Step-1 DB pool
          connection before external broker calls and fill ingestion, avoiding
          SQLiteConnectionPool(max_conns=5) self-deadlock under 8+ workers.
  - F-03: SSEEventBus thread-safety under concurrent publish_sync() calls with
          and without a running event loop + concurrent subscribe() replay.
  - F-04: Fyers failed_ts TOCTOU protection preserves concurrently refreshed
          tokens/TOKEN_FILE; Flattrade concurrent is_authenticated() triggers at
          most one login and _subscriptions mutations remain thread-safe;
          symbol_to_hsmtoken restores requests.post/get cleanly under races.
  - F-12: MCX seasonal US-DST close schedule (23:30 IST summer / 23:55 IST winter)
          reflected accurately in both mcx_close() and is_market_open("MCX").
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import sqlite3
import threading
from datetime import date, datetime, time, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")


def _setup_live_order_test_env(monkeypatch, db_path, account_id: str, cash: float = 500_000.0):
    from engine.order_lifecycle import set_ledger_cash_baseline

    monkeypatch.setenv("TRADING_MODE", "EXECUTE")
    monkeypatch.setenv("ALLOW_LIVE_TRADING", "1")
    monkeypatch.setenv("LIVE_EXECUTION_QUALIFIED", "1")
    monkeypatch.setenv("BROKER_ACCOUNT_ID", account_id)
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_path)
    monkeypatch.setattr("engine.modes.assert_live_execution_allowed", lambda: None)
    monkeypatch.setattr("engine.pilot_safety.assert_pilot_execution_allowed", lambda **kw: None)

    class _PassPretrade:
        is_eligible = True
        blocking_reasons: list[str] = []

    monkeypatch.setattr("engine.pretrade.validate_pretrade", lambda **kw: _PassPretrade())
    set_ledger_cash_baseline(account_id, cash, actor="PHASE1_TEST")


def _mock_quote(symbol: str = "NSE:TCS", ltp: float = 2500.0):
    from brokers.base import Quote

    return Quote(
        symbol=symbol,
        last_price=ltp,
        open=ltp,
        high=ltp,
        low=ltp,
        close=ltp,
        volume=5000,
        provider="test",
        source="REST",
        data_state="LIVE",
    )


def test_phase1_f01_ordersocket_fill_beats_slow_timeout_without_unknown_freeze(
    tmp_path, monkeypatch
):
    """F-01: Timeout on slow REST place_order must NOT overwrite OrderSocket FILLED -> UNKNOWN_FREEZE."""
    from engine.order_lifecycle import (
        _get_orders_db,
        apply_fyers_stream_order_update,
        confirm_order_intent,
        execute_order_intent,
        preview_order_intent,
    )

    db_path = tmp_path / "f01_timeout_orders.db"
    account_id = "ACC_F01_TIMEOUT"
    _setup_live_order_test_env(monkeypatch, db_path, account_id)

    entered_place_order = threading.Event()
    release_place_order = threading.Event()

    class _SlowTimeoutBroker:
        def __init__(self, acc: str):
            self.account_id = acc

        def get_funds(self):
            return {"available_cash": 400_000.0}

        def place_order(self, req):
            entered_place_order.set()
            assert release_place_order.wait(timeout=5.0), "Barrier timed out in test"
            raise TimeoutError("Simulated slow broker REST timeout after WS fill")

    broker = _SlowTimeoutBroker(account_id)
    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: broker)
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    monkeypatch.setattr(
        "market.quotes.get_quote", lambda instruments: {instruments[0]: _mock_quote()}
    )

    order = preview_order_intent(
        symbol="TCS",
        side="BUY",
        quantity=10,
        price=2500.0,
        idempotency_key="IDEMP-F01-TIMEOUT",
    )
    confirm_order_intent(order.order_id, preview_hash=order.preview_hash)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(execute_order_intent, order.order_id)
        assert entered_place_order.wait(timeout=5.0), "place_order did not start in time"

        # While REST call is in-flight/stalled, OrderSocket delivers authoritative FILLED update
        ws_res = apply_fyers_stream_order_update(
            {
                "orders": {
                    "id": "BRK-F01-TIMEOUT-1",
                    "orderTag": order.order_id,
                    "status": 2,
                    "filledQty": 10,
                    "tradedPrice": 2499.5,
                    "clientId": account_id,
                }
            }
        )
        assert ws_res["updated"] is True
        assert ws_res["status"] == "FILLED"

        # Now let the slow REST thread time out
        release_place_order.set()
        final_order = fut.result(timeout=5.0)

    assert final_order.status == "FILLED"
    with _get_orders_db() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT status, broker_order_id FROM orders_ledger WHERE order_id = ?",
            (order.order_id,),
        ).fetchone()
        assert row["status"] == "FILLED"
        assert row["broker_order_id"] == "BRK-F01-TIMEOUT-1"
        freeze_cnt = conn.execute(
            "SELECT COUNT(*) FROM orders_ledger WHERE status = 'UNKNOWN_FREEZE'"
        ).fetchone()[0]
        assert freeze_cnt == 0


def test_phase1_f01_ordersocket_fill_not_regressed_by_slow_open_rest_response(
    tmp_path, monkeypatch
):
    """F-01: Delayed REST OPEN reply must NOT regress an OrderSocket FILLED order back to OPEN."""
    from engine.order_lifecycle import (
        _get_orders_db,
        apply_fyers_stream_order_update,
        confirm_order_intent,
        execute_order_intent,
        preview_order_intent,
    )

    db_path = tmp_path / "f01_open_orders.db"
    account_id = "ACC_F01_OPEN"
    _setup_live_order_test_env(monkeypatch, db_path, account_id)

    entered_place_order = threading.Event()
    release_place_order = threading.Event()

    class _MockRes:
        order_id = "BRK-F01-OPEN-1"
        status = "OPEN"
        filled_quantity = 0
        average_price = 0.0
        trades: list[dict] = []

    class _SlowOpenBroker:
        def __init__(self, acc: str):
            self.account_id = acc

        def get_funds(self):
            return {"available_cash": 400_000.0}

        def place_order(self, req):
            entered_place_order.set()
            assert release_place_order.wait(timeout=5.0), "Barrier timed out in test"
            return _MockRes()

    broker = _SlowOpenBroker(account_id)
    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: broker)
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")
    monkeypatch.setattr(
        "market.quotes.get_quote", lambda instruments: {instruments[0]: _mock_quote()}
    )

    order = preview_order_intent(
        symbol="TCS",
        side="BUY",
        quantity=10,
        price=2500.0,
        idempotency_key="IDEMP-F01-OPEN",
    )
    confirm_order_intent(order.order_id, preview_hash=order.preview_hash)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(execute_order_intent, order.order_id)
        assert entered_place_order.wait(timeout=5.0)

        ws_res = apply_fyers_stream_order_update(
            {
                "orders": {
                    "id": "BRK-F01-OPEN-1",
                    "orderTag": order.order_id,
                    "status": 2,
                    "filledQty": 10,
                    "tradedPrice": 2500.0,
                    "clientId": account_id,
                }
            }
        )
        assert ws_res["updated"] is True
        assert ws_res["status"] == "FILLED"

        release_place_order.set()
        final_order = fut.result(timeout=5.0)

    assert final_order.status == "FILLED"
    with _get_orders_db() as conn:
        row = conn.execute(
            "SELECT status, broker_order_id FROM orders_ledger WHERE order_id = ?",
            (order.order_id,),
        ).fetchone()
        assert tuple(row) == ("FILLED", "BRK-F01-OPEN-1")


def test_phase1_f02_concurrent_sync_execution_orders_no_pool_deadlock(tmp_path, monkeypatch):
    """F-02: 8 concurrent sync_execution_orders() (> max_conns=5) complete without pool deadlock."""
    from engine.order_lifecycle import (
        _get_orders_db,
        _init_orders_db,
        set_ledger_cash_baseline,
        sync_execution_orders,
    )

    db_path = tmp_path / "f02_pool_orders.db"
    monkeypatch.setattr("engine.order_lifecycle._get_db_path", lambda: db_path)

    account_id = "ACC_F02_POOL"
    set_ledger_cash_baseline(account_id, 1_000_000.0, actor="PHASE1_TEST")
    _init_orders_db()

    now_iso = datetime.now(timezone.utc).isoformat()
    with _get_orders_db() as conn:
        for i in range(1, 5):
            conn.execute(
                """
                INSERT INTO orders_ledger (
                    order_id, idempotency_key, symbol, exchange, segment, side,
                    quantity, price, order_type, product, status, mode,
                    broker_order_id, account_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"ORD-POOL-{i}",
                    f"IDEMP-POOL-{i}",
                    "INFY",
                    "NSE",
                    "EQUITY_INTRADAY",
                    "BUY",
                    10,
                    1500.0,
                    "LIMIT",
                    "MIS",
                    "OPEN",
                    "EXECUTE",
                    f"BRK-POOL-{i}",
                    account_id,
                    now_iso,
                    now_iso,
                ),
            )
        conn.commit()

    # Force all 8 worker threads to reach Step 2 simultaneously; if Step 1 still held
    # a connection from the max_conns=5 pool, 3 workers would fail to enter get_orders().
    workers = 8
    arrivals_lock = threading.Lock()
    arrivals = 0
    all_in_step2 = threading.Event()
    trade_time = datetime.now(timezone.utc).isoformat()

    class _SyncOrder:
        def __init__(self, idx: int):
            self.order_id = f"BRK-POOL-{idx}"
            self.status = "COMPLETE"
            self.filled_quantity = 10
            self.average_price = 1500.0
            self.trades = [
                {
                    "trade_id": f"2026120600001{idx}",
                    "quantity": 10,
                    "price": 1500.0,
                    "trade_time": trade_time,
                }
            ]

    class _ConcurrentBroker:
        account_id = "ACC_F02_POOL"

        def get_orders(self):
            nonlocal arrivals
            with arrivals_lock:
                arrivals += 1
                if arrivals >= workers:
                    all_in_step2.set()
            assert all_in_step2.wait(timeout=15.0), "Workers blocked before entering Step 2"
            return [_SyncOrder(i) for i in range(1, 5)]

    monkeypatch.setattr("brokers.session.get_execution_broker", lambda: _ConcurrentBroker())
    monkeypatch.setattr("brokers.session.get_execution_broker_key", lambda: "fyers")

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(sync_execution_orders) for _ in range(workers)]
        # Allow headroom for transient CI runner CPU pauses (matches SQLiteConnectionPool timeout=30s).
        results = [f.result(timeout=30.0) for f in futures]

    assert len(results) == workers
    with _get_orders_db() as conn:
        filled_cnt = conn.execute(
            "SELECT COUNT(*) FROM orders_ledger WHERE status = 'FILLED'"
        ).fetchone()[0]
        fills_cnt = conn.execute("SELECT COUNT(*) FROM execution_fills").fetchone()[0]
        assert filled_cnt == 4
        assert fills_cnt == 4


def test_phase1_f03_publish_sync_without_running_loop_and_replay():
    """F-03: publish_sync without a running event loop records replay thread-safely without gaps."""
    from web.sse import SSEEventBus

    bus = SSEEventBus()
    threads = 4
    per_thread = 20
    total = threads * per_thread
    barrier = threading.Barrier(threads)

    def _pub(tid: int):
        barrier.wait(timeout=5.0)
        for n in range(per_thread):
            bus.publish_sync("alerts", {"thread": tid, "n": n})

    with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as pool:
        futs = [pool.submit(_pub, tid) for tid in range(threads)]
        for f in futs:
            f.result(timeout=5.0)

    async def _collect_replay():
        gen = bus.subscribe("alerts", last_event_id=0)
        collected: list[tuple[int, dict]] = []
        try:
            for _ in range(total):
                raw = await asyncio.wait_for(anext(gen), timeout=2.0)
                lines = [ln for ln in raw.strip().splitlines() if ln]
                ev_id = int(lines[0].split("id:", 1)[1].strip())
                payload = json.loads(lines[1].split("data:", 1)[1].strip())
                collected.append((ev_id, payload))
        finally:
            await gen.aclose()
        return collected

    events = asyncio.run(_collect_replay())
    assert [eid for eid, _ in events] == list(range(1, total + 1))


def test_phase1_f03_concurrent_cross_thread_publish_sync_and_subscribe_replay():
    """F-03: Concurrent background publish_sync into an active async subscriber delivers exact sequence."""
    from web.sse import SSEEventBus

    bus = SSEEventBus()
    seed_count = 15
    live_count = 60
    for i in range(seed_count):
        bus.publish_sync("trades", {"phase": "seed", "i": i})

    async def _run():
        gen = bus.subscribe("trades", last_event_id=0)
        seen_ids: list[int] = []

        def _background_publish():
            for j in range(live_count):
                bus.publish_sync("trades", {"phase": "live", "j": j})

        loop = asyncio.get_running_loop()
        pub_future = loop.run_in_executor(None, _background_publish)
        try:
            expected_total = seed_count + live_count
            while len(seen_ids) < expected_total:
                raw = await asyncio.wait_for(anext(gen), timeout=3.0)
                first_line = raw.strip().splitlines()[0]
                seen_ids.append(int(first_line.split("id:", 1)[1].strip()))
            await pub_future
        finally:
            await gen.aclose()
        return seen_ids

    ids = asyncio.run(_run())
    assert ids == list(range(1, seed_count + live_count + 1))


def test_phase1_f04_fyers_failed_ts_captured_before_sdk_call(tmp_path, monkeypatch):
    """F-04: Stale -16 rejection returning after concurrent token refresh keeps TOKEN_FILE and new token."""
    from brokers import fyers as fyers_mod
    from market.fyers_circuit_breaker import CircuitPlane, get_fyers_circuit_breaker

    token_file = tmp_path / "fyers.json"
    monkeypatch.setattr(fyers_mod, "TOKEN_FILE", token_file)
    token_file.write_text(
        json.dumps({"access_token": "OLD_TOKEN", "ts": 1000.0}),
        encoding="utf-8",
    )

    api = fyers_mod.FyersAPI(
        app_id="APP-100",
        secret_key="secret",
        fy_id="USER123",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        pin="1234",
    )
    api._access_token = "OLD_TOKEN"
    api._token_ts = 1000.0

    # Ensure rate gate / breaker allow this deterministic check without sleep
    cb = get_fyers_circuit_breaker()
    cb.reset()
    monkeypatch.setattr(fyers_mod._fyers_rate_limiter, "acquire", lambda **kw: True)
    monkeypatch.setattr(api, "_is_token_expired", lambda ts=None: False)
    monkeypatch.setattr(api, "is_authenticated", lambda: True)

    entered_sdk = threading.Event()
    refreshed_token = threading.Event()
    calls = {"n": 0}

    class _FakeSdk:
        def __init__(self, tok: str):
            self.tok = tok

        def get_profile(self):
            calls["n"] += 1
            if calls["n"] == 1:
                entered_sdk.set()
                assert refreshed_token.wait(timeout=5.0)
                return {"s": "error", "code": -16, "message": "Token expired"}
            return {
                "s": "ok",
                "data": {"fy_id": "USER123", "name": "Test User", "email_id": "t@example.com"},
            }

    monkeypatch.setattr(api, "_get_fyers", lambda: _FakeSdk(api._access_token))

    login_calls = {"n": 0}

    def _unexpected_login(*a, **kw):
        login_calls["n"] += 1
        return True

    monkeypatch.setattr(api, "complete_login", _unexpected_login)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(api.get_profile)
        assert entered_sdk.wait(timeout=5.0)

        # Sibling thread refreshes token while thread 1 is inside slow fyers.get_profile()
        api._access_token = "NEW_FRESH_TOKEN"
        api._token_ts = 2000.0
        token_file.write_text(
            json.dumps({"access_token": "NEW_FRESH_TOKEN", "ts": 2000.0}),
            encoding="utf-8",
        )
        refreshed_token.set()

        profile = fut.result(timeout=5.0)

    assert profile.user_id == "USER123"
    assert api._access_token == "NEW_FRESH_TOKEN"
    assert api._token_ts == 2000.0
    assert token_file.exists(), "Concurrent refreshed TOKEN_FILE must never be unlinked!"
    assert json.loads(token_file.read_text(encoding="utf-8"))["access_token"] == "NEW_FRESH_TOKEN"
    assert login_calls["n"] == 0
    assert not cb.is_tripped(CircuitPlane.EXECUTION)


def test_phase1_f04_flattrade_concurrent_auth_and_subscriptions(tmp_path, monkeypatch):
    """F-04: Concurrent Flattrade is_authenticated() triggers <=1 login and _subscriptions stays safe."""
    from brokers import flattrade
    from brokers.flattrade import FlattradeAPI

    monkeypatch.setattr(flattrade, "TOKEN_FILE", tmp_path / "flattrade.json")
    flattrade._reset_auth_backoff()

    broker = FlattradeAPI(
        user_id="FT100",
        password="pwd",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        api_key="FT_API_KEY",
        api_secret="FT_API_SECRET",
    )

    login_calls = 0
    login_lock = threading.Lock()
    workers = 8
    start_barrier = threading.Barrier(workers)

    def _single_login(*args, **kwargs):
        nonlocal login_calls
        with login_lock:
            login_calls += 1
        broker._token = "FT_SESSION_TOKEN"
        broker._token_date = flattrade._today_ist()
        return True

    monkeypatch.setattr(broker, "complete_login", _single_login)

    def _auth_worker():
        start_barrier.wait(timeout=5.0)
        return broker.is_authenticated()

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = [
            f.result(timeout=5.0) for f in [pool.submit(_auth_worker) for _ in range(workers)]
        ]

    assert all(outcomes)
    assert login_calls == 1

    # Also test concurrent subscribe/unsubscribe + snapshot iteration on _subscriptions
    broker._ws = SimpleNamespace(send=lambda *a, **k: None)
    monkeypatch.setattr(
        broker,
        "_resolve_instrument",
        lambda sym: {"exch": "NSE", "token": sym.split(":")[-1], "tsym": sym},
    )

    def _sub_worker(idx: int):
        syms = [f"NSE:TOK_{idx}_{j}" for j in range(15)]
        broker.subscribe(syms)
        with broker._sub_lock:
            _ = sorted(broker._subscriptions)
        broker.unsubscribe(syms[:5])

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for f in [pool.submit(_sub_worker, i) for i in range(6)]:
            f.result(timeout=5.0)

    with broker._sub_lock:
        assert len(broker._subscriptions) == 6 * 10


def test_phase1_f04_fyers_sdk_hardening_requests_patch_lock(monkeypatch):
    """F-04: Concurrent symbol_to_hsmtoken calls keep requests.post/get uncorrupted."""
    from market import fyers_sdk_hardening
    from market.fyers_rate_gate import get_fyers_rate_gate

    orig_post = requests.post
    orig_get = requests.get

    class _FakeSymConv:
        def symbol_to_hsmtoken(self, symbols):
            # Inside _REQUESTS_PATCH_LOCK, timeout wrappers are installed cleanly
            assert callable(requests.post)
            assert callable(requests.get)
            assert requests.post is not orig_post
            assert requests.get is not orig_get
            return ({s: f"HSM:{s}" for s in symbols}, [], False, "")

    fake_data_ws = SimpleNamespace(SymbolConversion=_FakeSymConv)
    monkeypatch.setattr(fyers_sdk_hardening, "_load_sdk_exch_seg_dict", lambda: {})
    monkeypatch.setattr("market.symbol_master.get_symbol_info", lambda sym: None)
    monkeypatch.setattr(get_fyers_rate_gate(), "acquire", lambda *a, **k: True)
    fyers_sdk_hardening._patch_symbol_conversion_sdk(fake_data_ws)

    conv = fake_data_ws.SymbolConversion()
    workers = 8
    barrier = threading.Barrier(workers)

    def _run_conv(i: int):
        barrier.wait(timeout=5.0)
        for _ in range(10):
            res = conv.symbol_to_hsmtoken([f"NSE:SYM{i}-EQ"])
            assert res[0] == {f"NSE:SYM{i}-EQ": f"HSM:NSE:SYM{i}-EQ"}

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(_run_conv, i) for i in range(workers)]:
            f.result(timeout=5.0)

    assert requests.post is orig_post
    assert requests.get is orig_get


def test_phase1_f12_mcx_seasonal_us_dst_close_and_calendar_open(monkeypatch):
    """F-12: MCX close tracks US DST (23:30 IST) vs US Standard Time winter (23:55 IST)."""
    from market.calendar import is_market_open
    from market.rule_schedule import mcx_close

    # Summer US DST (2nd Sun Mar -> 1st Sun Nov)
    assert mcx_close(date(2026, 9, 14)) == time(23, 30)
    assert mcx_close(date(2026, 10, 6)) == time(23, 30)

    # Transition day: 1st Sunday of Nov 2026 = Nov 1, 2026 -> winter closes at 23:55 IST
    assert mcx_close(date(2026, 11, 1)) == time(23, 55)
    assert mcx_close(date(2026, 12, 4)) == time(23, 55)

    # Transition in March 2027: Saturday Mar 13 still winter; 2nd Sun Mar 14 returns to 23:30 IST
    assert mcx_close(date(2027, 3, 13)) == time(23, 55)
    assert mcx_close(date(2027, 3, 14)) == time(23, 30)

    with patch("market.calendar.is_trading_day", return_value=True):
        # Winter Friday Dec 4, 2026: inclusive close boundary is 23:55 IST
        assert is_market_open("MCX", datetime(2026, 12, 4, 23, 45, tzinfo=IST)) is True
        assert is_market_open("MCX", datetime(2026, 12, 4, 23, 55, tzinfo=IST)) is True
        assert is_market_open("MCX", datetime(2026, 12, 4, 23, 56, tzinfo=IST)) is False

        # Summer Tuesday Oct 6, 2026: closed after 23:30 IST US-DST boundary
        assert is_market_open("MCX", datetime(2026, 10, 6, 23, 25, tzinfo=IST)) is True
        assert is_market_open("MCX", datetime(2026, 10, 6, 23, 35, tzinfo=IST)) is False
